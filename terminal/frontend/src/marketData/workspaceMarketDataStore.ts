import type { MarketDataSnapshot } from "../contracts/marketData";
import { createDemoMarketData } from "./demoFeed";
import type { MarketDataPort } from "./marketDataStore";
import { BYBIT_INTERVAL_BY_TIMEFRAME, type ChartTimeframe } from "./timeframes";
import { applyWorkspaceEvent, type WorkspaceProjectionState } from "./workspaceProjection";

type SocketFactory = (url: string) => WebSocket;

// One fast recovery, then a slower watchdog until an accepted snapshot.
// A silent replacement socket may never deliver onclose either.
export const FIRST_SNAPSHOT_DEADLINE_MS = 2000;
export const RECOVERY_SNAPSHOT_DEADLINE_MS = 10000;
// The server sends market events or an idle heartbeat every 10 seconds.
export const STREAM_SILENCE_DEADLINE_MS = 30000;
type NavigationTransport = {
  attempts: number; opens: number; closes: number; rejected: number; timeouts: number;
  handshakeTimeouts: number; snapshotTimeouts: number;
  acceptedHandshakeMs: number | null; acceptedDataMs: number | null;
};

const initialSnapshot = (): MarketDataSnapshot => ({
  ...createDemoMarketData(),
  book: {
    symbol: "ONGUSDT", bids: [], asks: [], health: "NOT_READY",
    receivedAt: "", availableDepth: 0,
  },
  candles: [],
  tickSize: null,
  trades: [],
  ownOrders: [],
});

const websocketUrl = (path: string): string => {
  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${protocol}//${window.location.host}${path}`;
};

const workspaceStreamPath = (
  symbol: string,
  interval: string,
  streamId?: string,
  afterSequence?: number,
): string => {
  const query = new URLSearchParams({ symbol, interval });
  if (streamId && afterSequence !== undefined) {
    query.set("stream_id", streamId);
    query.set("after_sequence", String(afterSequence));
  }
  return `/api/workspace/stream?${query}`;
};

export class BackendWorkspaceMarketDataStore implements MarketDataPort {
  private symbol = "ONGUSDT";
  private timeframe: ChartTimeframe = "5m";
  private expectedGeneration: number | null = null;
  private projection: WorkspaceProjectionState = { authority: null, snapshot: initialSnapshot() };
  private listeners = new Set<() => void>();
  private socket: WebSocket | null = null;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private started = false;
  private fastSwitchRetryAvailable = false;
  private firstSnapshotTimer: ReturnType<typeof setTimeout> | null = null;
  private streamSilenceTimer: ReturnType<typeof setTimeout> | null = null;
  private firstSnapshotRecoveryAvailable = false;
  private navigationTransport: NavigationTransport | null = null;
  private awaitingFirstSnapshot = false;

  constructor(private readonly socketFactory: SocketFactory = (url) => new WebSocket(url)) {}

  start = () => {
    if (this.started) return;
    this.started = true;
    this.connect(true);
  };

  dispose = () => {
    this.started = false;
    this.clearFirstSnapshotTimer();
    this.clearStreamSilenceTimer();
    this.firstSnapshotRecoveryAvailable = false;
    this.awaitingFirstSnapshot = false;
    this.navigationTransport = null;
    this.fastSwitchRetryAvailable = false;
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer);
    this.reconnectTimer = null;
    const socket = this.socket;
    this.socket = null;
    socket?.close();
  };

  getSnapshot = () => this.projection.snapshot;

  getNavigationTransportTiming = () => {
    const value = this.navigationTransport;
    if (!value) return null;
    const ms = (n: number | null) => n === null ? "—" : String(Math.round(Math.max(0, n)));
    return `WS ${value.attempts} попыток / ${value.opens} открытий / ${value.closes} закрытий / ${value.rejected} отклонений / ${value.timeouts} тайм-аутов`
      + ` · до открытия ${value.handshakeTimeouts}, после открытия ${value.snapshotTimeouts} · успешный WS: открытие ${ms(value.acceptedHandshakeMs)} мс, данные +${ms(value.acceptedDataMs)} мс`;
  };

  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  setTimeframe = (timeframe: ChartTimeframe) => {
    if (timeframe === this.timeframe) return;
    this.timeframe = timeframe;
    // The replacement interval socket can also stay silent indefinitely.
    // Reuse the bounded first-snapshot watchdog without symbol timing metrics.
    this.awaitingFirstSnapshot = true;
    this.firstSnapshotRecoveryAvailable = true;
    this.navigationTransport = null;
    this.fastSwitchRetryAvailable = false;
    this.replaceConnection(false);
  };

  setSymbol = (symbol: string, generation?: number) => {
    const normalized = symbol.trim().toUpperCase();
    const nextGeneration = Number.isInteger(generation) && Number(generation) > 0
      ? Number(generation) : null;
    if (!normalized || (normalized === this.symbol
      && (nextGeneration === null || nextGeneration === this.expectedGeneration))) return;
    this.symbol = normalized;
    this.expectedGeneration = nextGeneration;
    // The activation ACK can precede the selected interval's first snapshot.
    // Permit one faster retry, then return to the normal reconnect cadence.
    this.fastSwitchRetryAvailable = true;
    this.awaitingFirstSnapshot = true;
    this.firstSnapshotRecoveryAvailable = true;
    this.navigationTransport = { attempts: 0, opens: 0, closes: 0, rejected: 0, timeouts: 0,
      handshakeTimeouts: 0, snapshotTimeouts: 0, acceptedHandshakeMs: null, acceptedDataMs: null };
    this.replaceConnection(false);
  };

  private connect(allowResume: boolean) {
    if (!this.started) return;
    const symbol = this.symbol;
    const interval = BYBIT_INTERVAL_BY_TIMEFRAME[this.timeframe];
    const authority = allowResume
      && !this.awaitingFirstSnapshot
      && (this.expectedGeneration === null || this.projection.authority?.generation === this.expectedGeneration)
      && this.projection.authority?.symbol === symbol
      && this.projection.authority.interval === interval
      ? this.projection.authority
      : null;
    const path = workspaceStreamPath(
      symbol, interval,
      authority?.streamId,
      authority?.eventSequence,
    );
    const connectAt = performance.now();
    let openedAt: number | null = null;
    const socket = this.socketFactory(websocketUrl(path));
    this.socket = socket;
    const noteAcceptedEvent = this.watchStreamSilence(socket);
    if (this.awaitingFirstSnapshot && this.navigationTransport) this.navigationTransport.attempts++;
    socket.onopen = () => {
      if (this.socket === socket && this.awaitingFirstSnapshot && this.navigationTransport) {
        openedAt = performance.now();
        this.navigationTransport.opens++;
      }
    };
    if (this.awaitingFirstSnapshot) {
      const fastRecovery = this.firstSnapshotRecoveryAvailable;
      this.firstSnapshotTimer = setTimeout(() => {
        this.firstSnapshotTimer = null;
        if (this.socket !== socket || !this.awaitingFirstSnapshot) return;
        this.firstSnapshotRecoveryAvailable = false;
        this.fastSwitchRetryAvailable = false;
        if (this.navigationTransport) {
          this.navigationTransport.timeouts++;
          if (openedAt === null) this.navigationTransport.handshakeTimeouts++;
          else this.navigationTransport.snapshotTimeouts++;
        }
        this.markDisconnected();
        this.replaceConnection(false);
      }, fastRecovery ? FIRST_SNAPSHOT_DEADLINE_MS : RECOVERY_SNAPSHOT_DEADLINE_MS);
    }

    socket.onmessage = (message) => {
      if (this.socket !== socket || this.symbol !== symbol
        || BYBIT_INTERVAL_BY_TIMEFRAME[this.timeframe] !== interval) return;
      let event: unknown;
      try {
        event = JSON.parse(String(message.data));
      } catch {
        if (this.awaitingFirstSnapshot && this.navigationTransport) this.navigationTransport.rejected++;
        this.requireFreshSnapshot(socket);
        return;
      }
      const result = applyWorkspaceEvent(
        this.projection, event, symbol, interval, Date.now(), this.expectedGeneration,
      );
      // A same-symbol reactivation must not accept a delta from the old generation.
      if (result.decision === "APPLIED" && this.expectedGeneration !== null
        && result.state.authority?.generation !== this.expectedGeneration) {
        if (this.awaitingFirstSnapshot && this.navigationTransport) this.navigationTransport.rejected++;
        return;
      }
      if (result.decision !== "APPLIED" && this.awaitingFirstSnapshot && this.navigationTransport) this.navigationTransport.rejected++;
      if (result.decision === "RESNAPSHOT_REQUIRED") {
        this.requireFreshSnapshot(socket);
        return;
      }
      if (result.decision === "IGNORED_STALE") return;
      if (this.awaitingFirstSnapshot) {
        if (this.navigationTransport && openedAt !== null) {
          this.navigationTransport.acceptedHandshakeMs = openedAt - connectAt;
          this.navigationTransport.acceptedDataMs = performance.now() - openedAt;
        }
        this.clearFirstSnapshotTimer();
        this.awaitingFirstSnapshot = false;
        this.firstSnapshotRecoveryAvailable = false;
      }
      this.fastSwitchRetryAvailable = false;
      this.projection = result.state;
      noteAcceptedEvent();
      this.emit();
    };

    socket.onerror = () => socket.close();
    socket.onclose = () => {
      if (this.socket !== socket) return;
      this.socket = null;
      this.clearFirstSnapshotTimer();
      this.clearStreamSilenceTimer();
      if (this.awaitingFirstSnapshot && this.navigationTransport) this.navigationTransport.closes++;
      this.markDisconnected();
      const delayMs = this.fastSwitchRetryAvailable ? 250 : 1000;
      this.fastSwitchRetryAvailable = false;
      this.scheduleReconnect(true, delayMs);
    };
  }

  private requireFreshSnapshot(socket: WebSocket) {
    if (this.socket !== socket) return;
    this.clearFirstSnapshotTimer();
    this.clearStreamSilenceTimer();
    this.socket = null;
    socket.close();
    this.projection = {
      authority: null,
      snapshot: {
        ...this.projection.snapshot,
        book: { ...this.projection.snapshot.book, health: "DEGRADED" },
        workspace: undefined,
      },
    };
    this.emit();
    this.fastSwitchRetryAvailable = false;
    this.scheduleReconnect(false);
  }

  private clearFirstSnapshotTimer() {
    if (this.firstSnapshotTimer !== null) clearTimeout(this.firstSnapshotTimer);
    this.firstSnapshotTimer = null;
  }

  private watchStreamSilence(socket: WebSocket): () => void {
    let lastAcceptedAt = performance.now();
    const check = () => {
      if (this.socket !== socket) return;
      this.streamSilenceTimer = null;
      const remaining = STREAM_SILENCE_DEADLINE_MS - (performance.now() - lastAcceptedAt);
      if (remaining > 0) {
        this.streamSilenceTimer = setTimeout(check, Math.ceil(remaining));
        return;
      }
      // Do not resume a silently stalled stream or count recovery as navigation.
      // Reuse the fresh-snapshot path and its slower, bounded retry cadence.
      this.awaitingFirstSnapshot = true;
      this.firstSnapshotRecoveryAvailable = false;
      this.navigationTransport = null;
      this.requireFreshSnapshot(socket);
    };
    this.streamSilenceTimer = setTimeout(check, STREAM_SILENCE_DEADLINE_MS);
    return () => { lastAcceptedAt = performance.now(); };
  }

  private clearStreamSilenceTimer() {
    if (this.streamSilenceTimer !== null) clearTimeout(this.streamSilenceTimer);
    this.streamSilenceTimer = null;
  }

  private replaceConnection(allowResume: boolean) {
    this.clearFirstSnapshotTimer();
    this.clearStreamSilenceTimer();
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer);
    this.reconnectTimer = null;
    const socket = this.socket;
    this.socket = null;
    socket?.close();
    if (this.started) this.connect(allowResume);
  }

  private scheduleReconnect(allowResume: boolean, delayMs = 1000) {
    if (!this.started) return;
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer);
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      this.connect(allowResume);
    }, delayMs);
  }

  private markDisconnected() {
    this.projection = {
      ...this.projection,
      snapshot: {
        ...this.projection.snapshot,
        book: { ...this.projection.snapshot.book, health: "STALE" },
      },
    };
    this.emit();
  }

  private emit() {
    for (const listener of this.listeners) listener();
  }
}
