import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { App } from "./App";
import { setMarketSymbol, setMarketTimeframe } from "../marketData/useMarketData";

const marketFixture = vi.hoisted(() => ({
  candles: [] as Array<{ time: string; open: number; high: number; low: number; close: number }>,
}));
afterEach(() => {
  window.history.replaceState({}, "", "/");
  marketFixture.candles = [];
  vi.unstubAllGlobals();
});

vi.mock("../components/AccountMenu", () => ({ AccountMenu: () => null }));
vi.mock("../components/DomPanel", () => ({
  DomPanel: ({ fastLimitActive, onFastLimitPriceSelect, ownOrders, ownOrdersReadOnly, ownOrdersAccountLabel }: { fastLimitActive?: boolean; onFastLimitPriceSelect?: (price: string) => void; ownOrders?: readonly { id: string }[]; ownOrdersReadOnly?: boolean; ownOrdersAccountLabel?: string }) =>
    <div data-testid="dom-panel"><span data-testid="dom-order-ids">{ownOrders?.map((order) => order.id).join(",") || "none"}</span><span data-testid="dom-order-access">{ownOrdersAccountLabel}:{String(ownOrdersReadOnly)}</span><button type="button" disabled={!fastLimitActive}
      onClick={() => onFastLimitPriceSelect?.("98")}>Choose DOM price</button><button type="button" disabled={!fastLimitActive}
      onClick={() => onFastLimitPriceSelect?.("102")}>Choose crossing DOM price</button></div>,
}));
vi.mock("../components/ModePanel", () => ({
  ModePanel: ({ mode, onModeChange, onFastLimitHoldChange, liveLimitAllowed, liveMarketGesture }: { mode: "TERMINAL" | "AUTOPILOT" | "EDITOR"; onModeChange: (mode: "TERMINAL" | "AUTOPILOT" | "EDITOR") => void; onFastLimitHoldChange?: (intent: { side: "Buy"; volumeUsdt: string }) => void; liveLimitAllowed?: boolean; liveMarketGesture?: { symbol: string; side: string; volume: { amount: string } } | null }) => (
    <div><span data-testid="active-workspace-mode">{mode}</span>
      <button onClick={() => onModeChange("TERMINAL")} type="button">Open Terminal</button>
      <button onClick={() => onModeChange("AUTOPILOT")} type="button">Open Autopilot</button>
      <button onClick={() => onModeChange("EDITOR")} type="button">Open Editor</button>
      <button disabled={!liveLimitAllowed} onClick={() => onFastLimitHoldChange?.({ side: "Buy", volumeUsdt: "10" })} type="button">Hold MAIN buy</button>
      {liveMarketGesture && <span data-testid="market-gesture">{liveMarketGesture.side} {liveMarketGesture.symbol} {liveMarketGesture.volume.amount}</span>}
    </div>
  ),
}));
vi.mock("../components/TapePanel", async (importOriginal) => {
  const { TapePanel } = await importOriginal<typeof import("../components/TapePanel")>();
  return {
    TapePanel: (props: Parameters<typeof TapePanel>[0]) => (
      <div data-testid="tape-panel"><TapePanel {...props} /></div>
    ),
  };
});
vi.mock("../components/WorkspaceHeader", () => ({
  WorkspaceHeader: ({ onSymbolSelect }: { onSymbolSelect: (symbol: string) => void }) => (
    <div data-testid="chart-workspace-controls">
      <button onClick={() => onSymbolSelect("ETHUSDT")} type="button">Select ETHUSDT</button>
    </div>
  ),
}));
vi.mock("../telegram/TelegramMiniAppBridge", () => ({
  TelegramMiniAppBridge: () => null,
}));
vi.mock("../components/ChartPanel", () => ({
  ChartPanel: ({ activeLimitOrders, workspaceControls, referenceDrawings, pendingLimitDraft, onPendingLimitConfirm, fastLimitActive, onFastLimitPriceSelect, authoritativeStopPrice, authoritativeTakePrice, protectionReadOnly, limitReadOnly }: { limitReadOnly?: boolean; authoritativeStopPrice?: string | null; authoritativeTakePrice?: string | null; protectionReadOnly?: boolean; activeLimitOrders: unknown[]; workspaceControls: unknown; referenceDrawings: readonly unknown[]; pendingLimitDraft?: { draftId: string; origin: string; price: string } | null; onPendingLimitConfirm?: (id: string) => void; fastLimitActive?: boolean; onFastLimitPriceSelect?: (price: string) => void }) => (
    <div data-testid="chart-region">
      {workspaceControls as ReactNode}
      <span data-testid="active-limit-count">{activeLimitOrders.length}</span>
      <span data-testid="limit-read-only">{String(limitReadOnly)}</span>
      <span data-testid="chart-stop">{authoritativeStopPrice ?? "none"}</span>
      <span data-testid="chart-take">{authoritativeTakePrice ?? "none"}</span>
      <span data-testid="protection-read-only">{String(protectionReadOnly)}</span>
      <span data-testid="source-line-count">{referenceDrawings.length}</span>
      <button type="button" disabled={!fastLimitActive} onClick={() => onFastLimitPriceSelect?.("102")}>Choose crossing chart price</button>
      {pendingLimitDraft && <button type="button" onClick={() => onPendingLimitConfirm?.(pendingLimitDraft.draftId)}>{`Confirm ${pendingLimitDraft.origin} ${pendingLimitDraft.price}`}</button>}
    </div>
  ),
}));
vi.mock("../marketData/useMarketData", () => ({
  setMarketSymbol: vi.fn(),
  setMarketTimeframe: vi.fn(),
  useMarketData: () => ({
    book: {
      symbol: "BTCUSDT",
      health: "READY",
      bids: [{ price: 99, size: 1 }],
      asks: [{ price: 101, size: 1 }],
    },
    candles: marketFixture.candles,
    trades: [],
    ownOrders: [],
    tickSize: 0.5,
  }),
}));

it("owns ticker and timeframe inside the chart region without a separate top strip", () => {
  vi.stubGlobal("fetch", vi.fn(async () => ({ ok: false })));
  render(<App />);
  expect(screen.getByTestId("chart-region")).toContainElement(
    screen.getByTestId("chart-workspace-controls"),
  );
  expect(document.querySelector(".workspace-header")).toBeNull();
});

it("removes a fully filled PAPER Limit after authoritative refresh", async () => {
  let requestCount = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url === "/api/instruments") {
      return { ok: true, json: async () => ({ instruments: [{ symbol: "BTCUSDT" }] }) };
    }
    if (url === "/api/workspace/account?symbol=BTCUSDT") {
      return { ok: true, json: async () => ({
        ok: true,
        account_id: "paper",
        provider: "PAPER",
        environment: "PAPER",
        status: "READY",
        session_generation: 1,
        projection_generation: 1,
        read_only: false,
        wallet_balance_usdt: "5000",
        total_equity_usdt: "5000",
        available_balance_usdt: "5000",
        positions: [],
        orders: [],
        paper_state: null,
      }) };
    }
    requestCount += 1;
    return {
      ok: true,
      json: async () => ({
        ok: true,
        state_revision: requestCount,
        account_id: "paper",
        symbol: "BTCUSDT",
        active_limit_orders: requestCount === 1 ? [{ order_id: "limit-1" }] : [],
      }),
    };
  }));

  render(<App />);

  await waitFor(() => {
    expect(screen.getByTestId("active-limit-count")).toHaveTextContent("1");
  });
  await waitFor(() => {
    expect(screen.getByTestId("active-limit-count")).toHaveTextContent("0");
  }, { timeout: 3000 });
});

it.each([
  { tradingEnabled: true, status: "READY", side: "Long" },
  { tradingEnabled: false, status: "READY", side: "Short" },
  { tradingEnabled: false, status: "READ_ONLY", side: "Long" },
  { tradingEnabled: false, status: "READ_ONLY", side: "Flat" },
])("renders only selected MAIN orders and position on chart, DOM and tape; scoped observation remains visible (%o)", async ({ tradingEnabled, status, side }) => {
  const accountId = "bybit-chart";
  const order = (symbol: string, order_id: string, status = "open") => ({
    account_id: accountId, symbol, order_id, status, side: "Buy",
    order_type: "Limit", price: "99", quantity: "1",
  });
  const reply = (body: unknown, ok = true) => ({ ok, json: async () => body });
  const fetchMock = vi.fn(async (url: string, options?: RequestInit) => {
    if (url === "/api/manual-main/terminal-preference")
      return reply({ ok: true, account_id: accountId });
    if (url === "/api/accounts/mode-preferences")
      return reply({ ok: true, preferences: { TERMINAL: "paper", AUTOPILOT: "paper" } });
    if (url === "/api/manual-main/accounts")
      return reply({ ok: true, accounts: [{ id: accountId, provider: "BYBIT",
        environment: "MAINNET", status: "READY" }] });
    if (url === "/api/manual-main/accounts/" + accountId + "/refresh" && options?.method === "POST")
      return reply({ ok: true });
    if (url === "/api/manual-main/accounts/" + accountId + "/summary")
      return reply({ ok: true, summary: {
        account_id: accountId, environment: "MAINNET", status,
        refresh_generation: 1, trading_enabled: tradingEnabled, wallet_balance_usdt: "100",
        total_equity_usdt: "100", available_balance_usdt: "100", positions: [
          { account_id: accountId, symbol: "ETHUSDT", side: "Long", size: "1", average_entry: "200", stop_loss: "190", take_profit: "210" },
          ...(side === "Flat" ? [] : [{
            account_id: accountId, symbol: "BTCUSDT", side, size: "1",
            average_entry: side === "Short" ? "101" : "99",
            stop_loss: side === "Short" ? "103" : "98",
            take_profit: side === "Short" ? "98" : "103",
          }]),
        ],
        orders: [order("BTCUSDT", "active"), order("ETHUSDT", "other"),
          order("BTCUSDT", "closed", "cancelled")],
      } });
    return reply({}, false);
  });
  vi.stubGlobal("fetch", fetchMock);
  render(<App />);
  const assertMainChart = () => {
    expect(screen.getByTestId("chart-stop")).toHaveTextContent(side === "Flat" ? "none" : side === "Short" ? "103" : "98");
    expect(screen.getByTestId("chart-take")).toHaveTextContent(side === "Flat" ? "none" : side === "Short" ? "98" : "103");
    if (side === "Flat") {
      expect(screen.queryByLabelText("Open Long position")).toBeNull();
      expect(screen.queryByLabelText("Open Short position")).toBeNull();
    } else {
      expect(screen.getByLabelText(`Open ${side} position`)).toHaveTextContent(
        side === "Long" ? "↑+1.01%" : "↓+0.99%",
      );
    }
    expect(screen.getByTestId("protection-read-only")).toHaveTextContent(String(!tradingEnabled));
    expect(screen.getByTestId("active-limit-count")).toHaveTextContent("1");
    expect(screen.getByTestId("limit-read-only")).toHaveTextContent(String(!tradingEnabled));
    expect(screen.getByTestId("dom-order-ids")).toHaveTextContent(/^active$/);
    expect(screen.getByTestId("dom-order-access")).toHaveTextContent(`MAIN:${!tradingEnabled}`);
    if (!tradingEnabled) expect(screen.getByRole("button", { name: "Hold MAIN buy" })).toBeDisabled();
  };
  await waitFor(assertMainChart);
  fireEvent.click(screen.getByRole("button", { name: "Open Autopilot" }));
  expect(screen.getByTestId("active-limit-count")).toHaveTextContent("0");
  expect(screen.getByTestId("chart-stop")).toHaveTextContent("none");
  expect(screen.getByTestId("chart-take")).toHaveTextContent("none");
  expect(screen.getByTestId("dom-order-ids")).toHaveTextContent("none");
  expect(screen.queryByLabelText("Open Long position")).toBeNull();
  expect(screen.queryByLabelText("Open Short position")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Open Terminal" }));
  await waitFor(assertMainChart);
  expect(fetchMock.mock.calls.some(([url]) => url.includes("/trade/"))).toBe(false);
});

it("collapses and restores one DOM plus Smart Tape side panel", () => {
  vi.stubGlobal("fetch", vi.fn(async () => ({ ok: false })));
  render(<App />);

  const workspaceRow = screen
    .getByRole("button", { name: "Hide DOM and Smart Tape" })
    .closest(".workspace-market-row");
  const sidePanel = screen.getByLabelText("Market depth and tape", {
    selector: "aside",
  });
  expect(workspaceRow).toHaveClass("side-panel-open");
  expect(sidePanel).not.toHaveClass("is-hidden");
  expect(sidePanel.children[0]).toBe(screen.getByTestId("tape-panel"));
  expect(sidePanel.children[1]).toBe(screen.getByTestId("dom-panel"));
  const tapePanel = screen.getByTestId("tape-panel");
  const domPanel = screen.getByTestId("dom-panel");

  fireEvent.click(screen.getByRole("button", { name: "Hide DOM and Smart Tape" }));
  expect(workspaceRow).toHaveClass("side-panel-closed");
  expect(sidePanel).toHaveClass("is-hidden");

  fireEvent.click(screen.getByRole("button", { name: "Show DOM and Smart Tape" }));
  expect(workspaceRow).toHaveClass("side-panel-open");
  expect(sidePanel).not.toHaveClass("is-hidden");
  expect(screen.getByTestId("tape-panel")).toBe(tapePanel);
  expect(screen.getByTestId("dom-panel")).toBe(domPanel);
});

it("uses full chart width in Editor and keeps DOM plus Smart Tape in trading modes", () => {
  vi.stubGlobal("fetch", vi.fn(async () => ({ ok: false })));
  render(<App />);

  const row = screen.getByTestId("chart-region").closest(".workspace-market-row");
  expect(row).toHaveClass("side-panel-open");
  expect(screen.getByTestId("dom-panel")).toBeInTheDocument();
  expect(screen.getByTestId("tape-panel")).toBeInTheDocument();

  fireEvent.click(screen.getByRole("button", { name: "Open Editor" }));
  expect(row).toHaveClass("side-panel-closed");
  expect(screen.queryByLabelText("Market depth and tape", { selector: "aside" })).toBeNull();
  expect(screen.queryByTestId("dom-panel")).toBeNull();
  expect(screen.queryByTestId("tape-panel")).toBeNull();
  expect(screen.queryByRole("button", { name: /DOM and Smart Tape/ })).toBeNull();
  expect(screen.getByTestId("chart-region")).toBeInTheDocument();

  fireEvent.click(screen.getByRole("button", { name: "Open Autopilot" }));
  expect(row).toHaveClass("side-panel-open");
  expect(screen.getByTestId("dom-panel")).toBeInTheDocument();
  expect(screen.getByTestId("tape-panel")).toBeInTheDocument();

  fireEvent.click(screen.getByRole("button", { name: "Hide DOM and Smart Tape" }));
  expect(row).toHaveClass("side-panel-closed");
  fireEvent.click(screen.getByRole("button", { name: "Open Editor" }));
  fireEvent.click(screen.getByRole("button", { name: "Open Terminal" }));
  expect(row).toHaveClass("side-panel-closed");
  expect(screen.getByRole("button", { name: "Show DOM and Smart Tape" })).toBeInTheDocument();
});

it("changes the local symbol only after the backend authoritative switch succeeds", async () => {
  vi.mocked(setMarketSymbol).mockClear();
  let switchAttempts = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url === "/api/instruments") {
      return {
        ok: true,
        json: async () => ({ instruments: [
          { symbol: "BTCUSDT" },
          { symbol: "ETHUSDT" },
        ] }),
      };
    }
    if (url === "/api/workspace/symbol") {
      switchAttempts += 1;
      return switchAttempts === 1
        ? { ok: false, json: async () => ({
          ok: false,
          workspace_error: {
            code: "candidate_not_ready", stage: "candidate_readiness",
            requested_symbol: "ETHUSDT", active_symbol: "BTCUSDT",
            retryable: true, request_id: "switch-1", message: "Candidate is not ready",
          },
        }) }
        : { ok: true, json: async () => ({ ok: true, symbol: "ETHUSDT", generation: 8 }) };
    }
    return { ok: false, json: async () => ({}) };
  }));
  render(<App />);

  fireEvent.click(screen.getByRole("button", { name: "Select ETHUSDT" }));
  expect(setMarketSymbol).not.toHaveBeenCalled();
  await waitFor(() => expect(switchAttempts).toBe(1));
  expect(setMarketSymbol).not.toHaveBeenCalled();
  expect(screen.getByRole("alert")).toHaveAttribute("data-error-code", "candidate_not_ready");

  fireEvent.click(screen.getByRole("button", { name: "Select ETHUSDT" }));
  await waitFor(() => expect(setMarketSymbol).toHaveBeenCalledWith("ETHUSDT", 8));
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("reused Telegram Mini App reopens Autopilot with the new signal ticker and timeframe", async () => {
  window.history.replaceState({}, "", "/?mode=TERMINAL&symbol=BTCUSDT&timeframe=5m");
  vi.mocked(setMarketSymbol).mockClear();
  vi.mocked(setMarketTimeframe).mockClear();
  const posts: string[] = [];
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    if (url === "/api/workspace/symbol") {
      const body = JSON.parse(String(init?.body)) as { symbol: string };
      posts.push(body.symbol);
      return { ok: true, json: async () => ({
        ok: true, symbol: body.symbol, generation: 41,
      }) };
    }
    return { ok: false, json: async () => ({}) };
  });
  vi.stubGlobal("fetch", fetchMock);
  render(<App />);
  expect(screen.getByTestId("active-workspace-mode")).toHaveTextContent("TERMINAL");

  // Telegram may reuse a WebView: the URL changes without remounting React.
  window.history.replaceState({}, "", "/?mode=AUTOPILOT&symbol=COTIUSDT&timeframe=1m");
  fireEvent(window, new Event("pageshow"));
  await waitFor(() => expect(screen.getByTestId("active-workspace-mode")).toHaveTextContent("AUTOPILOT"));
  await waitFor(() => expect(setMarketSymbol).toHaveBeenCalledWith("COTIUSDT", 41));
  expect(setMarketTimeframe).toHaveBeenCalledWith("1m");
  expect(posts).toEqual(["COTIUSDT"]);
  expect(fetchMock.mock.calls.some(([url]) => url === "/api/market" || url === "/api/close-all")).toBe(false);
});

it("reactivated Telegram Mini App applies the fresh signal without DOM focus or pageshow", async () => {
  window.history.replaceState({}, "", "/?mode=TERMINAL&symbol=ONGUSDT&timeframe=1m");
  vi.mocked(setMarketSymbol).mockClear();
  vi.mocked(setMarketTimeframe).mockClear();
  const listeners = new Map<string, () => void>();
  const onEvent = vi.fn((event: string, handler: () => void) => {
    listeners.set(event, handler);
  });
  const offEvent = vi.fn((event: string, handler: () => void) => {
    if (listeners.get(event) === handler) listeners.delete(event);
  });
  vi.stubGlobal("Telegram", { WebApp: { expand: vi.fn(), ready: vi.fn(), onEvent, offEvent } });
  const posts: string[] = [];
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    if (url === "/api/workspace/symbol") {
      const body = JSON.parse(String(init?.body)) as { symbol: string };
      posts.push(body.symbol);
      return { ok: true, json: async () => ({
        ok: true, symbol: body.symbol, generation: posts.length + 40,
      }) };
    }
    return { ok: false, json: async () => ({}) };
  });
  vi.stubGlobal("fetch", fetchMock);
  const { unmount } = render(<App />);
  expect(screen.getByTestId("active-workspace-mode")).toHaveTextContent("TERMINAL");
  await waitFor(() => expect(posts).toContain("ONGUSDT"));
  expect(onEvent).toHaveBeenCalledWith("activated", expect.any(Function));

  // Telegram can restore the same document without dispatching DOM navigation events.
  window.history.replaceState({}, "", "/?mode=AUTOPILOT&symbol=PIEVERSEUSDT&timeframe=5m");
  act(() => listeners.get("activated")?.());
  await waitFor(() => expect(screen.getByTestId("active-workspace-mode")).toHaveTextContent("AUTOPILOT"));
  await waitFor(() => expect(posts).toContain("PIEVERSEUSDT"));
  expect(setMarketTimeframe).toHaveBeenCalledWith("5m");
  expect(fetchMock.mock.calls.some(([url]) => url === "/api/market" || url === "/api/close-all")).toBe(false);

  // A subsequent Terminal button includes the signal identity, not an Autopilot request.
  window.history.replaceState({}, "", "/?mode=TERMINAL&symbol=PIEVERSEUSDT&timeframe=5m&signal_id=source-original%3Aabc");
  act(() => listeners.get("activated")?.());
  await waitFor(() => expect(screen.getByTestId("active-workspace-mode")).toHaveTextContent("TERMINAL"));
  expect(fetchMock.mock.calls.some(([url]) => url === "/api/market" || url === "/api/close-all")).toBe(false);

  unmount();
  expect(offEvent).toHaveBeenCalledWith("activated", expect.any(Function));
});

it.each(["TERMINAL", "AUTOPILOT"] as const)("opens a Telegram signal in explicit %s mode with immutable lines and live candles", async (mode) => {
  window.history.replaceState({}, "", `/?mode=${mode}&symbol=BTCUSDT&timeframe=5m&signal_id=source-original%3Aabc`);
  marketFixture.candles = [
    { time: "2026-10-19T00:00:00.000Z", open: 10, high: 12, low: 8, close: 11 },
    { time: "2026-10-19T00:05:00.000Z", open: 11, high: 14, low: 9, close: 13 },
  ];
  const fetchMock = vi.fn(async (url: string) => {
    if (url.startsWith("/api/workspace/signal-geometry?")) return { ok: true, json: async () => ({
      ok: true, snapshot_revision: "a".repeat(64), bars_sha256: "b".repeat(64),
      original_pattern: "Falling Wedge", latest_review: null,
      snapshot: { signal_id: "source-original:abc", symbol: "BTCUSDT", timeframe: "5",
        bars: marketFixture.candles.map((bar) => ({
          open_time_ms: Date.parse(bar.time), open: bar.open, high: bar.high, low: bar.low, close: bar.close,
        })),
        boundaries: [{ boundary_id: "lower-ray", kind: "ray", anchors: [
          { bar_open_time_ms: Date.parse(marketFixture.candles[0].time), price: 9 },
          { bar_open_time_ms: Date.parse(marketFixture.candles[1].time), price: 10 },
        ] }],
      },
    }) };
    if (url === "/api/workspace/symbol") return { ok: true, json: async () => ({
      ok: true, symbol: "BTCUSDT", generation: 7,
    }) };
    return { ok: false, json: async () => ({}) };
  });
  vi.stubGlobal("fetch", fetchMock);
  render(<App />);
  expect(screen.getByTestId("active-workspace-mode")).toHaveTextContent(mode);
  await waitFor(() => expect(screen.getByTestId("source-line-count")).toHaveTextContent("1"));
  expect(screen.getByText(/Исходная геометрия сигнала: Falling Wedge/)).toBeInTheDocument();
  expect(fetchMock.mock.calls.some(([url]) => url === "/api/market" || url === "/api/close-all")).toBe(false);
});

it("retains exact immutable signal lines when leaving Editor for manual Terminal", async () => {
  window.history.replaceState({}, "", "/?mode=EDITOR&symbol=BTCUSDT&timeframe=5m&signal_id=source-original%3Aabc");
  marketFixture.candles = [
    { time: "2026-10-19T00:00:00.000Z", open: 10, high: 12, low: 8, close: 11 },
    { time: "2026-10-19T00:05:00.000Z", open: 11, high: 14, low: 9, close: 13 },
  ];
  const fetchMock = vi.fn(async (url: string) => {
    if (url.startsWith("/api/workspace/signal-geometry?")) return { ok: true, json: async () => ({
      ok: true, snapshot_revision: "a".repeat(64), bars_sha256: "b".repeat(64),
      original_pattern: "Falling Wedge", latest_review: null,
      snapshot: { signal_id: "source-original:abc", symbol: "BTCUSDT", timeframe: "5",
        bars: marketFixture.candles.map((bar) => ({
          open_time_ms: Date.parse(bar.time), open: bar.open, high: bar.high, low: bar.low, close: bar.close,
        })),
        boundaries: [{ boundary_id: "lower-ray", kind: "ray", anchors: [
          { bar_open_time_ms: Date.parse(marketFixture.candles[0].time), price: 9 },
          { bar_open_time_ms: Date.parse(marketFixture.candles[1].time), price: 10 },
        ] }],
      },
    }) };
    if (url === "/api/workspace/symbol") return { ok: true, json: async () => ({
      ok: true, symbol: "BTCUSDT", generation: 7,
    }) };
    return { ok: false, json: async () => ({}) };
  });
  vi.stubGlobal("fetch", fetchMock);
  render(<App />);
  expect(screen.getByTestId("active-workspace-mode")).toHaveTextContent("EDITOR");
  await waitFor(() => expect(screen.getByTestId("source-line-count")).toHaveTextContent("1"));
  fireEvent.click(screen.getByRole("button", { name: "Open Terminal" }));
  expect(screen.getByTestId("active-workspace-mode")).toHaveTextContent("TERMINAL");
  await waitFor(() => expect(screen.getByTestId("source-line-count")).toHaveTextContent("1"));
  expect(screen.getByText(/Исходная геометрия сигнала: Falling Wedge/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Open Autopilot" }));
  expect(screen.getByTestId("active-workspace-mode")).toHaveTextContent("AUTOPILOT");
  await waitFor(() => expect(screen.getByTestId("source-line-count")).toHaveTextContent("0"));
  expect(fetchMock.mock.calls.some(([url]) => url === "/api/market" || url === "/api/close-all")).toBe(false);
});


it("MAIN DOM creates a confirmed Limit only and discards it on workspace change", async () => {
  const accountId = "bybit-dom";
  const reply = (body: unknown, ok = true) => ({ ok, json: async () => body });
  const fetchMock = vi.fn(async (url: string, options?: RequestInit) => {
    if (url === "/api/manual-main/terminal-preference")
      return reply({ ok: true, account_id: accountId });
    if (url === "/api/accounts/mode-preferences")
      return reply({ ok: true, preferences: { TERMINAL: "paper", AUTOPILOT: "paper" } });
    if (url === "/api/manual-main/accounts")
      return reply({ ok: true, accounts: [{ id: accountId, provider: "BYBIT",
        environment: "MAINNET", status: "READY" }] });
    if (url === "/api/manual-main/accounts/" + accountId + "/refresh" && options?.method === "POST")
      return reply({ ok: true });
    if (url === "/api/manual-main/accounts/" + accountId + "/summary")
      return reply({ ok: true, summary: {
        account_id: accountId, environment: "MAINNET", status: "READY",
        refresh_generation: 1, trading_enabled: true, wallet_balance_usdt: "100",
        total_equity_usdt: "100", available_balance_usdt: "100", positions: [], orders: [],
      } });
    if (url === "/api/manual-main/trade/limit")
      return reply({ status: "rejected", reason_code: "test_only", command_id: null });
    return reply({}, false);
  });
  const tradeCalls = () => fetchMock.mock.calls.filter(([url]) => url.includes("/trade/"));
  vi.stubGlobal("fetch", fetchMock);
  render(<App />);
  const hold = screen.getByRole("button", { name: "Hold MAIN buy" });
  await waitFor(() => expect(hold).toBeEnabled());
  for (const gesture of ["Choose crossing DOM price", "Choose crossing chart price"]) {
    fireEvent.click(hold);
    fireEvent.click(screen.getByRole("button", { name: gesture }));
    expect(screen.getByTestId("market-gesture")).toHaveTextContent("Buy BTCUSDT 10");
    expect(screen.queryByRole("button", { name: /Confirm (dom|chart)-fast/ })).toBeNull();
    expect(tradeCalls()).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "Open Autopilot" }));
    expect(screen.queryByTestId("market-gesture")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Open Terminal" }));
    await waitFor(() => expect(hold).toBeEnabled());
    expect(screen.queryByTestId("market-gesture")).toBeNull();
  }
  fireEvent.click(hold);
  fireEvent.click(screen.getByRole("button", { name: "Choose DOM price" }));
  const confirm = screen.getByRole("button", { name: "Confirm dom-fast 98" });
  expect(tradeCalls()).toHaveLength(0);
  fireEvent.click(screen.getByRole("button", { name: "Open Autopilot" }));
  expect(screen.queryByRole("button", { name: "Confirm dom-fast 98" })).toBeNull();
  fireEvent.click(confirm);
  fireEvent.click(screen.getByRole("button", { name: "Open Terminal" }));
  await waitFor(() => expect(hold).toBeEnabled());
  expect(screen.queryByRole("button", { name: "Confirm dom-fast 98" })).toBeNull();
  expect(tradeCalls()).toHaveLength(0);
  fireEvent.click(hold);
  fireEvent.click(screen.getByRole("button", { name: "Choose DOM price" }));
  fireEvent.click(screen.getByRole("button", { name: "Confirm dom-fast 98" }));
  await waitFor(() => expect(tradeCalls()).toHaveLength(1));
  const [[url, options]] = tradeCalls();
  expect(url).toBe("/api/manual-main/trade/limit");
  expect(JSON.parse(String(options?.body))).toMatchObject({
    account_id: accountId, session_generation: 1, symbol: "BTCUSDT",
    side: "Buy", confirmed: true, volume: { unit: "usdt", amount: "10" },
  });
});
