import { describe, expect, it, vi } from "vitest";
import { requestWorkspaceActivation, matchesNavigationSnapshot, navigationTimingText, type WorkspaceNavigationTiming, matchesColdLaunchSnapshot, coldLaunchTimingText, recentLoginTimingText, type ColdLaunchTiming } from "./workspaceSwitch";
import type { MarketDataSnapshot } from "../contracts/marketData";

describe("transactional Workspace activation", () => {
  it("returns authoritative symbol and generation only from a valid ACK", async () => {
    const fetcher = vi.fn(async () => ({
      ok: true,
      json: async () => ({ ok: true, symbol: "ETHUSDT", generation: 8 }),
    })) as unknown as typeof fetch;
    await expect(requestWorkspaceActivation("ethusdt", "/switch", fetcher)).resolves.toEqual({
      ok: true, symbol: "ETHUSDT", generation: 8,
    });
  });

  it("preserves the backend structured semantic failure", async () => {
    const workspace_error = {
      code: "candidate_not_ready", stage: "candidate_readiness",
      requested_symbol: "ETHUSDT", active_symbol: "BTCUSDT",
      retryable: true, request_id: "switch-1", message: "Candidate is not ready",
    };
    const fetcher = vi.fn(async () => ({
      ok: false, json: async () => ({ ok: false, workspace_error }),
    })) as unknown as typeof fetch;
    await expect(requestWorkspaceActivation("ETHUSDT", "/switch", fetcher)).resolves.toEqual({
      ok: false, error: workspace_error,
    });
  });

  it("fails closed on a missing or mismatched generation ACK", async () => {
    for (const payload of [
      { ok: true, symbol: "ETHUSDT" },
      { ok: true, symbol: "BTCUSDT", generation: 8 },
    ]) {
      const fetcher = vi.fn(async () => ({
        ok: true, json: async () => payload,
      })) as unknown as typeof fetch;
      const result = await requestWorkspaceActivation("ETHUSDT", "/switch", fetcher);
      expect(result.ok).toBe(false);
      if (!result.ok) expect(result.error.stage).toBe("workspace_activation_ack");
    }
  });
});

describe("MAIN position navigation timing", () => {
  const timing: WorkspaceNavigationTiming = {
    symbol: "ETHUSDT", interval: "1", startedAt: 100, ack: { generation: 8, at: 1200 },
  };
  const snapshot: MarketDataSnapshot = {
    source: "LIVE_NORMALIZED",
    book: { symbol: "ETHUSDT", bids: [], asks: [], health: "READY", receivedAt: "", availableDepth: 0 },
    workspace: { symbol: "ETHUSDT", generation: 8, interval: "1", streamId: "stream", eventSequence: 1, state: "READY" },
    candles: [{ time: "2026-11-25T00:00:00Z", open: 1, high: 1, low: 1, close: 1 }],
    tickSize: 0.1, trades: [], ownOrders: [],
  };
  it("does not measure old-generation, wrong-interval or empty snapshots", () => {
    expect(matchesNavigationSnapshot(timing, snapshot)).toBe(true);
    expect(matchesNavigationSnapshot(timing, { ...snapshot, workspace: { ...snapshot.workspace!, generation: 7 } })).toBe(false);
    expect(matchesNavigationSnapshot(timing, { ...snapshot, workspace: { ...snapshot.workspace!, interval: "5" } })).toBe(false);
    expect(matchesNavigationSnapshot(timing, { ...snapshot, candles: [] })).toBe(false);
    expect(matchesNavigationSnapshot({ ...timing, ack: undefined }, snapshot)).toBe(false);
  });
  it("cold launch measures only ready, matching target data with a proven activation state", () => {
    const cold: ColdLaunchTiming = {
      symbol: "ETHUSDT", interval: "1", mode: "AUTOPILOT",
      bootAt: 600, responseAt: 100, activation: "ack",
      requestAt: 800, ackAt: 1200, generation: 8,
    };
    expect(matchesColdLaunchSnapshot(cold, snapshot)).toBe(true);
    expect(matchesColdLaunchSnapshot({ ...cold, activation: "pending" }, snapshot)).toBe(false);
    expect(matchesColdLaunchSnapshot({ ...cold, activation: "failed" }, snapshot)).toBe(false);
    expect(matchesColdLaunchSnapshot({ ...cold, activation: "not-required" }, snapshot)).toBe(true);
    expect(matchesColdLaunchSnapshot(cold, { ...snapshot, workspace: { ...snapshot.workspace!, generation: 7 } })).toBe(false);
    expect(matchesColdLaunchSnapshot(cold, { ...snapshot, workspace: { ...snapshot.workspace!, interval: "5" } })).toBe(false);
    expect(matchesColdLaunchSnapshot(cold, { ...snapshot, candles: [] })).toBe(false);
    expect(coldLaunchTimingText(cold)).toContain("ответ 100 мс · SPA +500 мс · ACK 400 мс");
    expect(coldLaunchTimingText({ ...cold, snapshotAt: 2000 }, 2100))
      .toContain("снимок 2000 мс · кадр +100 мс · всего от навигации 2100 мс");
    expect(coldLaunchTimingText({ ...cold, activation: "not-required", responseAt: null }))
      .toContain("SPA 600 мс · без смены тикера");
  });

  it("reports stages separately without equating ACK and chart readiness", () => {
    expect(navigationTimingText({ ...timing, ack: undefined })).toContain("ожидание ACK");
    expect(navigationTimingText(timing)).toContain("ACK 1100 мс · ожидание снимка");
    expect(navigationTimingText({ ...timing, snapshotAt: 21000 }, 21200))
      .toContain("ACK 1100 мс · снимок +19800 мс · кадр +200 мс · всего 21100 мс");
  });
});

describe("previous login timing", () => {
  const receipt = { response: 150, tls: 70, boot: 400, auth: 200, redirectAt: 1000000 };
  it("reports separate local login phases and unavailable TLS without inventing tap latency", () => {
    expect(recentLoginTimingText(JSON.stringify(receipt), 1000100))
      .toBe("пред. /login: ответ 150 мс, TLS 70 мс, boot +400 мс, auth 200 мс");
    expect(recentLoginTimingText(JSON.stringify({ ...receipt, tls: null }), 1000100))
      .toContain("TLS —");
    expect(recentLoginTimingText(JSON.stringify({ ...receipt, response: null, boot: null }), 1000100))
      .toContain("ответ — мс");
  });
  it("rejects stale, future, malformed or inconsistent diagnostics", () => {
    for (const raw of [null, "{", JSON.stringify({ ...receipt, auth: -1 }),
      JSON.stringify({ ...receipt, boot: null }), JSON.stringify({ ...receipt, tls: "70" })])
      expect(recentLoginTimingText(raw, 1000100)).toBeNull();
    expect(recentLoginTimingText(JSON.stringify(receipt), 999000)).toBeNull();
    expect(recentLoginTimingText(JSON.stringify(receipt), 1120001)).toBeNull();
  });
});
