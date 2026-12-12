import { afterEach, describe, expect, it, vi } from "vitest";
import { BackendWorkspaceMarketDataStore, FIRST_SNAPSHOT_DEADLINE_MS, RECOVERY_SNAPSHOT_DEADLINE_MS, STREAM_SILENCE_DEADLINE_MS } from "./workspaceMarketDataStore";

class FakeSocket {
  onopen: (() => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onerror: (() => void) | null = null;
  onclose: (() => void) | null = null;
  closed = false;
  constructor(readonly url: string) {}
  close() { this.closed = true; }
  message(payload: unknown) { this.onmessage?.({ data: JSON.stringify(payload) } as MessageEvent); }
  disconnect() { this.onclose?.(); }
}

const snapshotEvent = () => ({
  stream_id: "stream-1", event_sequence: 1, event_timestamp: 1000,
  symbol: "ONGUSDT", workspace_generation: 4, kind: "workspace_snapshot", state: "READY",
  instrument: { symbol: "ONGUSDT", tick_size: "0.0001", quantity_step: "1" },
  book: {
    kind: "book_snapshot", state: "READY", projection_version: 2,
    source_timestamp: 1000, upstream_update_id: 5, upstream_sequence: 6,
    bids: [{ price: "0.1", size: "2" }], asks: [{ price: "0.2", size: "3" }],
  },
  trades: { kind: "trade_bootstrap", state: "READY", projection_version: 1, trades: [] },
  candles: {
    kind: "candle_bootstrap", state: "READY", interval: "5", projection_version: 1,
    candles: [{ startTime: 1000, open: "1", high: "1", low: "1", close: "1" }],
  },
});

afterEach(() => vi.useRealTimers());

describe("multiplexed Workspace market-data store", () => {
  it("resumes after disconnect and reconnects fresh on a sequence gap", () => {
    vi.useFakeTimers();
    const sockets: FakeSocket[] = [];
    const store = new BackendWorkspaceMarketDataStore((url) => {
      const socket = new FakeSocket(url);
      sockets.push(socket);
      return socket as unknown as WebSocket;
    });
    store.start();
    expect(sockets[0].url).toContain("/api/workspace/stream?symbol=ONGUSDT&interval=5");
    sockets[0].message(snapshotEvent());
    expect(store.getSnapshot().workspace?.eventSequence).toBe(1);

    sockets[0].disconnect();
    expect(store.getSnapshot().book.health).toBe("STALE");
    vi.advanceTimersByTime(1000);
    expect(sockets[1].url).toContain("stream_id=stream-1");
    expect(sockets[1].url).toContain("after_sequence=1");

    sockets[1].message({
      stream_id: "stream-1", event_sequence: 3, symbol: "ONGUSDT",
      workspace_generation: 4, kind: "health", state: "READY", component: "stream", payload: {},
    });
    expect(sockets[1].closed).toBe(true);
    expect(store.getSnapshot().workspace).toBeUndefined();
    expect(store.getSnapshot().book.health).toBe("DEGRADED");
    vi.advanceTimersByTime(1000);
    expect(sockets[2].url).not.toContain("stream_id=");
    store.dispose();
  });

  it("recovers a silently stalled established stream using accepted events only", () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "performance"] });
    const sockets: FakeSocket[] = [];
    const store = new BackendWorkspaceMarketDataStore((url) => {
      const socket = new FakeSocket(url);
      sockets.push(socket);
      return socket as unknown as WebSocket;
    });
    try {
      store.setSymbol("ONGUSDT", 4);
      store.start();
      sockets[0].message(snapshotEvent());
      const heartbeat = {
        stream_id: "stream-1", event_sequence: 2, symbol: "ONGUSDT",
        workspace_generation: 4, kind: "health", state: "READY",
        component: "stream", payload: { service_alive: true },
      };
      vi.advanceTimersByTime(10000);
      sockets[0].message(heartbeat);
      vi.advanceTimersByTime(10000);
      sockets[0].message({ ...heartbeat, event_sequence: 3 });
      vi.advanceTimersByTime(STREAM_SILENCE_DEADLINE_MS - 1);
      expect(sockets[0].closed).toBe(false);
      // Duplicate and old-generation messages cannot extend stream liveness.
      sockets[0].message({ ...heartbeat, event_sequence: 3 });
      sockets[0].message({ ...heartbeat, workspace_generation: 3, event_sequence: 4 });
      vi.advanceTimersByTime(1);
      expect(sockets[0].closed).toBe(true);
      expect(store.getSnapshot().workspace).toBeUndefined();
      expect(store.getSnapshot().book.health).toBe("DEGRADED");
      expect(store.getSnapshot().candles).toHaveLength(1);
      sockets[0].message({ ...heartbeat, event_sequence: 4 });
      expect(store.getSnapshot().workspace).toBeUndefined();
      vi.advanceTimersByTime(1000);
      expect(sockets[1].url).toContain("symbol=ONGUSDT&interval=5");
      expect(sockets[1].url).not.toContain("stream_id=");
      vi.advanceTimersByTime(RECOVERY_SNAPSHOT_DEADLINE_MS);
      expect(sockets[1].closed).toBe(true);
      expect(sockets).toHaveLength(3);
      sockets[2].message({ ...snapshotEvent(), stream_id: "wrong", workspace_generation: 3 });
      expect(store.getSnapshot().book.health).not.toBe("READY");
      sockets[2].message({ ...snapshotEvent(), stream_id: "fresh" });
      expect(store.getSnapshot().workspace).toMatchObject({ generation: 4, streamId: "fresh", interval: "5" });
      expect(store.getSnapshot().book.health).toBe("READY");
      vi.advanceTimersByTime(RECOVERY_SNAPSHOT_DEADLINE_MS * 2);
      expect(sockets).toHaveLength(3);
      store.dispose();
      vi.advanceTimersByTime(STREAM_SILENCE_DEADLINE_MS * 2);
      expect(sockets).toHaveLength(3);
    } finally { store.dispose(); }
  });

  it("keeps the old atomic view until a new symbol snapshot arrives", () => {
    const sockets: FakeSocket[] = [];
    const store = new BackendWorkspaceMarketDataStore((url) => {
      const socket = new FakeSocket(url);
      sockets.push(socket);
      return socket as unknown as WebSocket;
    });
    store.start();
    sockets[0].message(snapshotEvent());
    store.setSymbol("BTCUSDT");
    expect(store.getSnapshot().book.symbol).toBe("ONGUSDT");
    expect(sockets[1].url).toContain("symbol=BTCUSDT");
    expect(sockets[1].url).not.toContain("stream_id=");
    store.dispose();
  });

  it("allows only one fast reconnect before the new symbol's first snapshot", () => {
    vi.useFakeTimers();
    const sockets: FakeSocket[] = [];
    const store = new BackendWorkspaceMarketDataStore((url) => {
      const socket = new FakeSocket(url);
      sockets.push(socket);
      return socket as unknown as WebSocket;
    });
    store.start();
    sockets[0].message(snapshotEvent());
    store.setSymbol("BTCUSDT", 8);
    sockets[1].disconnect();
    vi.advanceTimersByTime(249);
    expect(sockets).toHaveLength(2);
    vi.advanceTimersByTime(1);
    expect(sockets).toHaveLength(3);
    expect(sockets[2].url).toContain("symbol=BTCUSDT");
    expect(sockets[2].url).not.toContain("stream_id=");
    expect(store.getSnapshot().book.symbol).toBe("ONGUSDT");
    sockets[2].disconnect();
    vi.advanceTimersByTime(999);
    expect(sockets).toHaveLength(3);
    vi.advanceTimersByTime(1);
    expect(sockets).toHaveLength(4);
    sockets[3].message({
      ...snapshotEvent(), symbol: "BTCUSDT", workspace_generation: 8,
      stream_id: "stream-btc",
    });
    expect(store.getSnapshot().book.symbol).toBe("BTCUSDT");
    sockets[3].disconnect();
    vi.advanceTimersByTime(999);
    expect(sockets).toHaveLength(4);
    vi.advanceTimersByTime(1);
    expect(sockets).toHaveLength(5);
    expect(sockets[4].url).toContain("stream_id=stream-btc");
    store.dispose();
  });

  it("recovers from repeated silent sockets at a slower cadence without accepting a stale snapshot", () => {
    vi.useFakeTimers();
    const sockets: FakeSocket[] = [];
    const store = new BackendWorkspaceMarketDataStore((url) => {
      const socket = new FakeSocket(url);
      sockets.push(socket);
      return socket as unknown as WebSocket;
    });
    store.start();
    sockets[0].message(snapshotEvent());
    store.setSymbol("BTCUSDT", 8);
    sockets[1].onopen?.();
    vi.advanceTimersByTime(FIRST_SNAPSHOT_DEADLINE_MS - 1);
    expect(sockets).toHaveLength(2);
    expect(store.getSnapshot().book.symbol).toBe("ONGUSDT");
    vi.advanceTimersByTime(1);
    expect(sockets).toHaveLength(3);
    expect(sockets[1].closed).toBe(true);
    expect(store.getSnapshot().book.health).toBe("STALE");
    const candidate = { ...snapshotEvent(), symbol: "BTCUSDT", workspace_generation: 8, stream_id: "new" };
    sockets[1].message(candidate);
    sockets[1].disconnect();
    expect(store.getSnapshot().book.symbol).toBe("ONGUSDT");
    // A replacement may be silent too. The slower watchdog cannot spin.
    vi.advanceTimersByTime(RECOVERY_SNAPSHOT_DEADLINE_MS - 1);
    expect(sockets).toHaveLength(3);
    vi.advanceTimersByTime(1);
    expect(sockets).toHaveLength(4);
    expect(sockets[2].closed).toBe(true);
    sockets[2].message(candidate);
    expect(store.getSnapshot().book.symbol).toBe("ONGUSDT");
    sockets[3].onopen?.();
    sockets[3].message({ ...candidate, workspace_generation: 7 });
    expect(store.getSnapshot().book.symbol).toBe("ONGUSDT");
    sockets[3].message(candidate);
    expect(store.getSnapshot().workspace).toMatchObject({ generation: 8, symbol: "BTCUSDT" });
    expect(store.getNavigationTransportTiming()).toContain("WS 3 попыток / 2 открытий / 0 закрытий / 1 отклонений / 2 тайм-аутов · до открытия 1, после открытия 1");
    vi.advanceTimersByTime(RECOVERY_SNAPSHOT_DEADLINE_MS * 2);
    expect(sockets).toHaveLength(4);
    store.dispose();
  });

  it("distinguishes a timeout before opening from data wait, without changing recovery", () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "performance"] });
    const sockets: FakeSocket[] = [];
    const store = new BackendWorkspaceMarketDataStore((url) => {
      const socket = new FakeSocket(url);
      sockets.push(socket);
      return socket as unknown as WebSocket;
    });
    store.start();
    sockets[0].message(snapshotEvent());
    store.setSymbol("BTCUSDT", 8);
    vi.advanceTimersByTime(FIRST_SNAPSHOT_DEADLINE_MS);
    expect(sockets).toHaveLength(3);
    sockets[1].onopen?.(); // Late callback from abandoned socket is ignored.
    vi.advanceTimersByTime(120);
    sockets[2].onopen?.();
    vi.advanceTimersByTime(80);
    sockets[2].message({ ...snapshotEvent(), symbol: "BTCUSDT", workspace_generation: 8, stream_id: "btc" });
    expect(store.getNavigationTransportTiming()).toContain("до открытия 1, после открытия 0 · успешный WS: открытие 120 мс, данные +80 мс");
    expect(store.getSnapshot().workspace?.generation).toBe(8);
    store.dispose();
    expect(store.getNavigationTransportTiming()).toBeNull();
  });

  it("cancels first-snapshot deadline on accepted snapshot, timeframe change and dispose", () => {
    vi.useFakeTimers();
    const sockets: FakeSocket[] = [];
    const store = new BackendWorkspaceMarketDataStore((url) => {
      const socket = new FakeSocket(url);
      sockets.push(socket);
      return socket as unknown as WebSocket;
    });
    store.start();
    sockets[0].message(snapshotEvent());
    store.setSymbol("BTCUSDT", 8);
    sockets[1].message({ ...snapshotEvent(), symbol: "BTCUSDT", workspace_generation: 8, stream_id: "btc" });
    vi.advanceTimersByTime(FIRST_SNAPSHOT_DEADLINE_MS * 2);
    expect(sockets).toHaveLength(2);
    store.setSymbol("ETHUSDT", 9);
    vi.advanceTimersByTime(FIRST_SNAPSHOT_DEADLINE_MS / 2);
    store.setTimeframe("1m");
    vi.advanceTimersByTime(FIRST_SNAPSHOT_DEADLINE_MS / 2);
    expect(sockets).toHaveLength(4);
    vi.advanceTimersByTime(FIRST_SNAPSHOT_DEADLINE_MS / 2);
    expect(sockets).toHaveLength(5);
    expect(sockets[4].url).toContain("symbol=ETHUSDT&interval=1");
    store.setSymbol("APRUSDT", 10);
    store.dispose();
    vi.advanceTimersByTime(RECOVERY_SNAPSHOT_DEADLINE_MS * 2);
    expect(sockets).toHaveLength(6);
  });

  it("recovers silent timeframe sockets and stops retrying after the matching snapshot", () => {
    vi.useFakeTimers();
    const sockets: FakeSocket[] = [];
    const store = new BackendWorkspaceMarketDataStore((url) => {
      const socket = new FakeSocket(url);
      sockets.push(socket);
      return socket as unknown as WebSocket;
    });
    store.setSymbol("ONGUSDT", 4);
    store.start();
    sockets[0].message(snapshotEvent());
    store.setTimeframe("1m");
    sockets[1].onopen?.();
    vi.advanceTimersByTime(FIRST_SNAPSHOT_DEADLINE_MS - 1);
    expect(sockets).toHaveLength(2);
    vi.advanceTimersByTime(1);
    expect(sockets).toHaveLength(3);
    expect(sockets[1].closed).toBe(true);
    expect(store.getSnapshot().workspace?.interval).toBe("5");
    expect(store.getSnapshot().book.health).toBe("STALE");
    const candidate = {
      ...snapshotEvent(), stream_id: "new-interval",
      candles: { ...snapshotEvent().candles, interval: "1" },
    };
    sockets[1].message(candidate);
    expect(store.getSnapshot().workspace?.interval).toBe("5");
    vi.advanceTimersByTime(RECOVERY_SNAPSHOT_DEADLINE_MS - 1);
    expect(sockets).toHaveLength(3);
    vi.advanceTimersByTime(1);
    expect(sockets).toHaveLength(4);
    expect(sockets[2].closed).toBe(true);
    expect(sockets[3].url).toContain("interval=1");
    expect(sockets[3].url).not.toContain("stream_id=");
    sockets[3].message({ ...candidate, workspace_generation: 3 });
    expect(store.getSnapshot().workspace?.interval).toBe("5");
    sockets[3].message(candidate);
    expect(store.getSnapshot().workspace?.interval).toBe("1");
    expect(store.getSnapshot().book.health).toBe("READY");
    expect(store.getNavigationTransportTiming()).toBeNull();
    vi.advanceTimersByTime(RECOVERY_SNAPSHOT_DEADLINE_MS * 2);
    expect(sockets).toHaveLength(4);
    store.dispose();
  });

  it("cannot promote a candidate snapshot with a generation other than its ACK", () => {
    const sockets: FakeSocket[] = [];
    const store = new BackendWorkspaceMarketDataStore((url) => {
      const socket = new FakeSocket(url);
      sockets.push(socket);
      return socket as unknown as WebSocket;
    });
    store.start();
    sockets[0].message(snapshotEvent());
    store.setSymbol("BTCUSDT", 8);
    const candidate = {
      ...snapshotEvent(), symbol: "BTCUSDT", stream_id: "stream-btc",
      book: { ...snapshotEvent().book },
    };
    sockets[1].message({ ...candidate, workspace_generation: 7 });
    expect(store.getSnapshot().book.symbol).toBe("ONGUSDT");
    expect(store.getSnapshot().workspace?.generation).toBe(4);
    sockets[1].message({ ...candidate, workspace_generation: 8 });
    expect(store.getSnapshot().book.symbol).toBe("BTCUSDT");
    expect(store.getSnapshot().workspace?.generation).toBe(8);
    store.dispose();
  });

  it("honors a new generation for the same symbol and rejects old-generation deltas", () => {
    vi.useFakeTimers();
    const sockets: FakeSocket[] = [];
    const store = new BackendWorkspaceMarketDataStore((url) => {
      const socket = new FakeSocket(url);
      sockets.push(socket);
      return socket as unknown as WebSocket;
    });
    store.setSymbol("ONGUSDT", 4);
    store.start();
    sockets[0].message(snapshotEvent());
    store.setSymbol("ONGUSDT", 4);
    expect(sockets).toHaveLength(1);
    store.setSymbol("ONGUSDT", 8);
    expect(sockets).toHaveLength(2);
    expect(sockets[0].closed).toBe(true);
    expect(sockets[1].url).not.toContain("stream_id=");
    sockets[1].message({ ...snapshotEvent(), stream_id: "stale" });
    sockets[1].message({
      stream_id: "stream-1", event_sequence: 2, symbol: "ONGUSDT",
      workspace_generation: 4, kind: "health", state: "DEGRADED",
      component: "book", payload: {},
    });
    expect(store.getSnapshot().workspace?.eventSequence).toBe(1);
    sockets[1].message({ ...snapshotEvent(), workspace_generation: 8, stream_id: "new" });
    expect(store.getSnapshot().workspace?.generation).toBe(8);
    vi.advanceTimersByTime(RECOVERY_SNAPSHOT_DEADLINE_MS * 2);
    expect(sockets).toHaveLength(2);
    store.dispose();
  });

  it("switches 5m to 1m and back only through complete atomic snapshots", () => {
    vi.useFakeTimers();
    const sockets: FakeSocket[] = [];
    const store = new BackendWorkspaceMarketDataStore((url) => {
      const socket = new FakeSocket(url);
      sockets.push(socket);
      return socket as unknown as WebSocket;
    });
    store.start();
    sockets[0].message(snapshotEvent());
    expect(store.getSnapshot().workspace).toMatchObject({
      interval: "5", generation: 4, eventSequence: 1, state: "READY",
    });
    expect(store.getSnapshot().book.health).toBe("READY");
    expect(store.getSnapshot().candles).toHaveLength(1);

    store.setTimeframe("1m");
    expect(sockets).toHaveLength(2);
    expect(sockets[0].closed).toBe(true);
    expect(sockets[1].url).toContain("interval=1");
    expect(sockets[1].url).not.toContain("stream_id=");
    expect(store.getSnapshot().workspace?.interval).toBe("5");
    sockets[0].message({
      stream_id: "stream-1", event_sequence: 2, symbol: "ONGUSDT",
      workspace_generation: 4, kind: "health", state: "DEGRADED",
      component: "book", payload: {},
    });
    expect(store.getSnapshot().book.health).toBe("READY");

    sockets[1].message({
      ...snapshotEvent(), stream_id: "stream-2", event_sequence: 1,
      candles: { ...snapshotEvent().candles, interval: "1" },
    });
    expect(store.getSnapshot().workspace).toMatchObject({
      streamId: "stream-2", interval: "1", generation: 4,
      eventSequence: 1, state: "READY",
    });
    expect(store.getSnapshot().book.health).toBe("READY");
    expect(store.getSnapshot().candles).toHaveLength(1);

    store.setTimeframe("5m");
    expect(sockets).toHaveLength(3);
    expect(sockets[1].closed).toBe(true);
    expect(sockets[2].url).toContain("interval=5");
    expect(sockets[2].url).not.toContain("stream_id=");
    sockets[2].message({ ...snapshotEvent(), stream_id: "stream-3" });
    expect(store.getSnapshot().workspace).toMatchObject({
      streamId: "stream-3", interval: "5", generation: 4,
      eventSequence: 1, state: "READY",
    });
    vi.advanceTimersByTime(RECOVERY_SNAPSHOT_DEADLINE_MS * 2);
    expect(sockets).toHaveLength(3);
    store.dispose();
  });
});
