import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import {
  CandlestickSeries, ColorType, CrosshairMode, createChart,
  type IChartApi, type ISeriesApi, type Time, type UTCTimestamp, type LogicalRange,
} from "lightweight-charts";
import { editorMoscowCrosshairTime, editorMoscowTickMark } from "../chart/editorMoscowTime";
import { DrawingOverlay } from "../chart/DrawingOverlay";
import type { DrawingObject } from "../chart/drawingModel";
import { projectArchivedBoundary, type ArchivedBoundary } from "../chart/archivedBoundaryDrawings";
import { nativeBoundaryAnchorCount } from "../chart/nativeBoundaryKinds";
import { tradeTrianglePoints, tradeMarkerPaint } from "../chart/robotTradeMarkers";
import { parseSignalWorkspaceLink } from "../geometryFeedback/signalDeepLink";
import type { ChartTimeframe } from "../marketData/timeframes";
import { parsePaperEpisodeFacts } from "../replay/paperEpisodeFacts";

/** Read-only historical evidence in the TERMINAL Statistics view.
 * This component must NEVER import geometry feedback/review drawings.
 */
type Bar = { open_time_ms: number; open: number; high: number; low: number; close: number };
type Anchor = { bar_open_time_ms: number; price: number };
type Boundary = ArchivedBoundary & { anchors: Anchor[] };
type FrozenSignal = { signal_id: string; symbol: string; timeframe: string; bars: Bar[]; boundaries: Boundary[] };
type OriginalEvidence = { snapshot: FrozenSignal; revision: string; intervalMs: number };

export type TradeExecutionPoint = { at: number; price: number; orderSide: "Buy" | "Sell" };
type EpisodeMarketScope = {
  episodeId: string; accountId: string; owner: "ROBOT" | "MANUAL"; revision: number;
};
export type OriginalSignalChartProps = {
  candidateId: string | null;
  symbol: string;
  timeframe: string | null;
  pattern: string | null;
  side: "LONG" | "SHORT";
  openedAtMs: number;
  closedAtMs: number;
  executions: readonly TradeExecutionPoint[];
  marketScope?: EpisodeMarketScope;
  episodeOriginal?: OriginalEvidence | null;
};

function frameMs(frame: string): number | null {
  const key = frame.trim().toUpperCase();
  const aliases: Record<string, number> = {
    "1": 60_000, M1: 60_000, "1M": 60_000,
    "5": 300_000, M5: 300_000, "5M": 300_000,
    "15": 900_000, M15: 900_000, "15M": 900_000,
    "60": 3_600_000, H1: 3_600_000, "1H": 3_600_000,
    "240": 14_400_000, H4: 14_400_000, "4H": 14_400_000,
    D: 86_400_000, D1: 86_400_000, "1D": 86_400_000,
  };
  return aliases[key] ?? null;
}

function asBar(value: unknown): Bar | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const row = value as Record<string, unknown>;
  const time = row.open_time_ms;
  if (typeof time !== "number" || !Number.isSafeInteger(time) || time < 0) return null;
  const fields = [row.open, row.high, row.low, row.close];
  if (fields.some(x => typeof x !== "number" || !Number.isFinite(x) || x <= 0)) return null;
  const [open, high, low, close] = fields as number[];
  if (high < Math.max(open, close) || low > Math.min(open, close) || low > high) return null;
  return { open_time_ms: time, open, high, low, close };
}

/** Keep only the immutable snapshot; discard latest_review unconditionally. */
export function parseOriginalTradeSignal(
  value: unknown,
  identity: Pick<OriginalSignalChartProps, "candidateId" | "symbol" | "timeframe" | "pattern" | "openedAtMs">,
): OriginalEvidence | null {
  if (!identity.candidateId || !/^[A-Za-z0-9_.:-]{1,128}$/.test(identity.candidateId)
      || !identity.timeframe || !identity.pattern || !value || typeof value !== "object") return null;
  const response = value as Record<string, unknown>;
  if (response.ok !== true || typeof response.snapshot_revision !== "string"
      || !/^[a-f0-9]{64}$/.test(response.snapshot_revision)
      || !response.snapshot || typeof response.snapshot !== "object") return null;
  if (response.original_pattern != null && response.original_pattern !== identity.pattern) return null;
  const source = response.snapshot as Record<string, unknown>;
  const intervalMs = frameMs(String(source.timeframe ?? ""));
  if (source.signal_id !== identity.candidateId || source.symbol !== identity.symbol
      || !intervalMs || intervalMs !== frameMs(identity.timeframe)
      || !Array.isArray(source.bars) || source.bars.length < 2 || source.bars.length > 2000
      || !Array.isArray(source.boundaries) || !source.boundaries.length
      || source.boundaries.length > 16) return null;
  const bars: Bar[] = [];
  for (const item of source.bars) {
    const bar = asBar(item);
    if (!bar || bar.open_time_ms % intervalMs !== 0
        || (bars.length && bar.open_time_ms <= bars[bars.length - 1].open_time_ms)) return null;
    bars.push(bar);
  }
  // Original source was known before the Robot entry. Reject retrospective snapshots.
  if (bars[bars.length - 1].open_time_ms + intervalMs > identity.openedAtMs) return null;
  const sourceTimes = new Set(bars.map(bar => bar.open_time_ms));
  const seenIds = new Set<string>();
  const boundaries: Boundary[] = [];
  for (const raw of source.boundaries) {
    if (!raw || typeof raw !== "object") return null;
    const row = raw as Record<string, unknown>;
    const id = row.boundary_id, kind = row.kind;
    const count = nativeBoundaryAnchorCount(kind);
    if (typeof id !== "string" || !id || id.length > 128 || seenIds.has(id)
        || count === undefined
        || !Array.isArray(row.anchors) || row.anchors.length !== count) return null;
    const anchors: Anchor[] = [];
    for (const item of row.anchors) {
      if (!item || typeof item !== "object") return null;
      const anchor = item as Record<string, unknown>;
      const at = anchor.bar_open_time_ms, price = anchor.price;
      if (typeof at !== "number" || !sourceTimes.has(at)
          || (anchors.length && at <= anchors[anchors.length - 1].bar_open_time_ms)
          || typeof price !== "number" || !Number.isFinite(price) || price <= 0) return null;
      anchors.push({ bar_open_time_ms: at, price });
    }
    seenIds.add(id);
    boundaries.push({ boundary_id: id, kind: kind as Boundary["kind"], anchors });
  }
  return {
    snapshot: { signal_id: identity.candidateId, symbol: identity.symbol,
      timeframe: String(source.timeframe), bars, boundaries },
    revision: response.snapshot_revision, intervalMs,
  };
}

/** Consume the exact episode-to-archive proof already validated by Machine Time.
 * MIRROR retains its separate breakout lineage; never search by ticker/time. */
export function parseExactTradeOriginal(
  input: unknown, identity: OriginalSignalChartProps,
): OriginalEvidence | null {
  if (!identity.pattern || !identity.candidateId || !identity.marketScope) return null;
  try {
    const facts = parsePaperEpisodeFacts(input);
    const proof = facts.candidate_geometry;
    const scope = identity.marketScope;
    if (!proof || proof.pattern !== identity.pattern ||
        frameMs(proof.timeframe) !== frameMs(identity.timeframe ?? "") ||
        facts.account_id !== scope.accountId || facts.owner !== scope.owner ||
        facts.source_revision !== scope.revision || facts.trade_episode_id !== scope.episodeId ||
        facts.symbol !== identity.symbol || facts.side !== identity.side ||
        facts.opened_at_ms !== identity.openedAtMs || facts.closed_at_ms !== identity.closedAtMs)
      return null;
    const mirror = identity.pattern === "MIRROR";
    type ArchiveProof = {
      verified_signal?: { candidate_id?: string }; geometry?: { snapshot?: unknown };
    };
    const source = input as { mirror_original_geometry?: ArchiveProof; candidate_geometry?: ArchiveProof };
    const raw = mirror ? source.mirror_original_geometry : source.candidate_geometry;
    if (raw?.verified_signal?.candidate_id !== identity.candidateId
        || (mirror ? !proof.original_timeframe : proof.original_timeframe !== undefined
          || proof.geometry.signal_id !== identity.candidateId)) return null;
    return parseOriginalTradeSignal({
      ok: true, snapshot_revision: proof.geometry.sha256, snapshot: raw.geometry?.snapshot,
    }, { candidateId: proof.geometry.signal_id, symbol: identity.symbol,
      timeframe: mirror ? proof.original_timeframe! : proof.timeframe,
      pattern: identity.pattern, openedAtMs: identity.openedAtMs });
  } catch {
    return null; // Optional archive proof must not hide factual executions.
  }
}

/** The existing Editor API returns ALL candles since the immutable source,
 * not a page. Verify its overlap against already displayed history and append
 * only the new, consecutive 20-candle increment.
 */
export function parseOriginalTradeContinuation(
  raw: unknown, original: OriginalEvidence, lastRequestedMs: number,
  displayed: readonly Bar[] = original.snapshot.bars,
): Bar[] | null {
  if (!raw || typeof raw !== "object") return null;
  const payload = raw as Record<string, unknown>;
  if (payload.ok !== true || payload.signal_id !== original.snapshot.signal_id
      || payload.source_revision !== original.revision
      || !Array.isArray(payload.bars) || !payload.bars.length || payload.bars.length > 1000) return null;
  const source = original.snapshot.bars;
  const lastSource = source[source.length - 1].open_time_ms;
  const elapsed = lastRequestedMs - lastSource;
  if (!Number.isSafeInteger(lastRequestedMs) || lastRequestedMs < lastSource
      || elapsed % original.intervalMs !== 0
      || displayed.length !== source.length + elapsed / original.intervalMs) return null;
  const sameBar = (a: Bar, b: Bar) => a.open_time_ms === b.open_time_ms
    && a.open === b.open && a.high === b.high && a.low === b.low && a.close === b.close;
  if (!source.every((bar, index) => sameBar(bar, displayed[index]))) return null;
  const prior = displayed.slice(source.length);
  const bars: Bar[] = [];
  for (const item of payload.bars) {
    const bar = asBar(item);
    if (!bar || bar.open_time_ms !== lastSource + (bars.length + 1) * original.intervalMs) return null;
    bars.push(bar);
  }
  if (payload.as_of_ms !== bars[bars.length - 1].open_time_ms
      || bars.length <= prior.length || bars.length - prior.length > 20
      || !prior.every((bar, index) => sameBar(bar, bars[index]))) return null;
  return bars.slice(prior.length);
}

/** Secondary timeframe uses genuine Bybit OHLC; never subdivide source M5 to fake M1. */
export function parseOriginalTradeTimeframe(
  raw: unknown, original: OriginalEvidence, interval: string, afterMs: number,
): Bar[] | null {
  if (!raw || typeof raw !== "object" || !frameMs(interval)) return null;
  const payload = raw as Record<string, unknown>;
  const period = frameMs(interval)!;
  if (payload.ok !== true || payload.signal_id !== original.snapshot.signal_id
      || payload.source_revision !== original.revision || payload.interval !== interval
      || !Array.isArray(payload.bars) || !payload.bars.length || payload.bars.length > 20
      || !Number.isSafeInteger(afterMs) || afterMs < 0 || afterMs % period !== 0) return null;
  const bars: Bar[] = [];
  for (const item of payload.bars) {
    const bar = asBar(item);
    if (!bar || bar.open_time_ms !== afterMs + (bars.length + 1) * period) return null;
    bars.push(bar);
  }
  return payload.as_of_ms === bars[bars.length - 1].open_time_ms ? bars : null;
}

const TIMEFRAMES = [
  { id: "D", label: "D1" }, { id: "240", label: "H4" },
  { id: "60", label: "H1" }, { id: "15", label: "M15" },
  { id: "5", label: "M5" }, { id: "1", label: "M1" },
] as const;
function timeframeLabel(frame: string): string {
  return TIMEFRAMES.find(option => frameMs(option.id) === frameMs(frame))?.label ?? frame;
}

const utc = (ms: number) => Math.floor(ms / 1000) as UTCTimestamp;

/** Shared locked primitives on genuine loaded native candle times.
 * Project the same frozen boundaries on genuine displayed candle times.
 */
export function visibleOriginalBoundaryDrawings(
  boundaries: readonly Boundary[], bars: readonly Bar[],
): DrawingObject[] {
  const times = bars.map(bar => bar.open_time_ms);
  return boundaries.flatMap(boundary => {
    const drawing = projectArchivedBoundary(boundary, times, time => time,
      "diary-original:" + boundary.boundary_id);
    // Retain the previous Statistics positive-price guard.
    return drawing && drawing.anchors.every(anchor => anchor.price > 0) ? [drawing] : [];
  });
}

const noDrawingAction = () => {};

/** Read-only overlay never receives editable objects or commits. */
/** Same lightweight-charts engine / Moscow axis as Terminal, but without orders or drawing tools. */
function InteractiveTradeChart({ original, bars, frame, executions, side, showGeometry = true,
  chartLabel, marketScope, historyViewport, onHistoryEdge, historyNavigation,
  timeframeNavigation, historyStatus }: {
  original: OriginalEvidence | null; bars: readonly Bar[]; frame: string;
  executions: readonly TradeExecutionPoint[]; side: OriginalSignalChartProps["side"];
  showGeometry?: boolean; chartLabel?: string; marketScope?: EpisodeMarketScope;
  historyViewport?: { current: HistoryRange };
  onHistoryEdge?: (direction: HistoryDirection) => void;
  timeframeNavigation?: ReactNode;
  historyStatus?: string;
  historyNavigation?: {
    canEarlier: boolean; canLater: boolean;
    navigate: (direction: HistoryDirection) => void;
    message: string;
  };
}) {
  const hasBars = bars.length > 0;
  const host = useRef<HTMLDivElement>(null);
  const api = useRef<IChartApi | null>(null);
  const series = useRef<ISeriesApi<"Candlestick", Time> | null>(null);
  const previousFrame = useRef<string | null>(null);
  const focusedExecutions = useRef(false);
  const updatingHistory = useRef(false);
  const historyGestureUntil = useRef(0);
  const historyView = useRef({ historyViewport, onHistoryEdge, count: bars.length, frame });
  historyView.current = { historyViewport, onHistoryEdge, count: bars.length, frame };
  const [markerCount, setMarkerCount] = useState(0);
  const referenceDrawings = useMemo(() => showGeometry && original
    ? visibleOriginalBoundaryDrawings(original.snapshot.boundaries, bars) : [],
    [original, bars, showGeometry]);
  const [fullscreen, setFullscreen] = useState(false);
  const closeButton = useRef<HTMLButtonElement>(null);
  const fillMarkers = useRef<Array<{
    time: UTCTimestamp; price: number; side: "Buy" | "Sell";
  }>>([]);
  const [triangles, setTriangles] = useState<Array<{
    x: number; y: number; side: "Buy" | "Sell";
  }>>([]);

  const refreshTriangles = () => {
    const chart = api.current, candles = series.current;
    if (!chart || !candles) return;
    setTriangles(fillMarkers.current.flatMap(fill => {
      const x = chart.timeScale().timeToCoordinate(fill.time);
      const y = candles.priceToCoordinate(fill.price);
      return x === null || y === null || !Number.isFinite(x) || !Number.isFinite(y)
        ? [] : [{ x, y, side: fill.side }];
    }));
  };

  useEffect(() => {
    if (!fullscreen) return;
    closeButton.current?.focus();
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") setFullscreen(false);
    };
    window.addEventListener("keydown", closeOnEscape);
    return () => window.removeEventListener("keydown", closeOnEscape);
  }, [fullscreen]);

  useEffect(() => {
    if (!host.current) return;
    const chart = createChart(host.current, {
      autoSize: true,
      layout: {
        background: { type: ColorType.Solid, color: "#10151b" },
        textColor: "#aab9c7", attributionLogo: false,
      },
      localization: { locale: "ru-RU", timeFormatter: editorMoscowCrosshairTime },
      grid: {
        vertLines: { color: "#202830" }, horzLines: { color: "#202830" },
      },
      crosshair: { mode: CrosshairMode.Normal },
      timeScale: {
        timeVisible: true, secondsVisible: false, rightOffset: 5,
        tickMarkFormatter: editorMoscowTickMark,
      },
      handleScroll: {
        mouseWheel: true, pressedMouseMove: true,
        horzTouchDrag: true, vertTouchDrag: false,
      },
      handleScale: {
        axisPressedMouseMove: true, mouseWheel: true, pinch: true,
      },
    });
    api.current = chart;
    series.current = chart.addSeries(CandlestickSeries, {
      upColor: "#5ac7aa", downColor: "#f0747d",
      wickUpColor: "#5ac7aa", wickDownColor: "#f0747d",
      borderVisible: false,
    });
    const onViewportChange = (range: LogicalRange | null) => {
      refreshTriangles();
      const state = historyView.current;
      if (!state.historyViewport || updatingHistory.current || !state.count
          || Date.now() > historyGestureUntil.current) return;
      const visible = chart.timeScale().getVisibleRange?.();
      if (visible && typeof visible.from === "number" && typeof visible.to === "number"
          && visible.from < visible.to) {
        state.historyViewport.current = {
          fromMs: visible.from * 1000, toMs: visible.to * 1000,
        };
      }
      const logical = range ?? chart.timeScale().getVisibleLogicalRange();
      // Load before the library clamps a drag to the loaded edge. A fresh
      // gesture is required for each request (including after a failed page).
      if (!logical) return;
      const edge = logical.from <= 4 ? "earlier"
        : logical.to >= state.count - 5 ? "later" : null;
      if (edge) {
        historyGestureUntil.current = 0;
        state.onHistoryEdge?.(edge);
      }
    };
    chart.timeScale().subscribeVisibleLogicalRangeChange(onViewportChange);
    chart.subscribeCrosshairMove(refreshTriangles);
    const resize = typeof ResizeObserver === "undefined" ? null
      : new ResizeObserver(refreshTriangles);
    if (host.current) resize?.observe(host.current);
    return () => {
      resize?.disconnect();
      chart.unsubscribeCrosshairMove(refreshTriangles);
      chart.timeScale().unsubscribeVisibleLogicalRangeChange(onViewportChange);
      series.current = null;
      api.current = null;
      previousFrame.current = null;
      focusedExecutions.current = false;
      chart.remove();
    };
  }, [fullscreen, hasBars]);

  useEffect(() => {
    const chart = api.current, candles = series.current;
    if (!bars.length) {
      fillMarkers.current = [];
      setTriangles([]);
      setMarkerCount(0);
      return;
    }
    if (!chart || !candles) return;
    const sameFrame = previousFrame.current === frame;
    if (!sameFrame) focusedExecutions.current = false;
    const viewport = sameFrame ? chart.timeScale().getVisibleLogicalRange() : null;
    updatingHistory.current = true;
    historyGestureUntil.current = 0;
    candles.setData(bars.map(bar => ({
      time: utc(bar.open_time_ms),
      open: bar.open, high: bar.high, low: bar.low, close: bar.close,
    })));
    const candleTimes = new Set(bars.map(bar => bar.open_time_ms));
    const period = frameMs(frame)!;
    const markers: typeof fillMarkers.current = [];
    for (const fill of executions) {
      const candle = Math.floor(fill.at / period) * period;
      if (!candleTimes.has(candle) || !Number.isFinite(fill.price) || fill.price <= 0 ||
          (fill.orderSide !== "Buy" && fill.orderSide !== "Sell")) continue;
      markers.push({ time: utc(candle), price: fill.price, side: fill.orderSide });
    }
    fillMarkers.current = markers;
    const found = markers.length;
    setMarkerCount(found);
    // Focus a proven trade only after its actual execution candles are loaded.
    // Never invent bars, and preserve subsequent owner panning/zoom.
    if (historyViewport) {
      const desired = historyViewport.current;
      const from = Math.max(bars[0].open_time_ms, Math.floor(desired.fromMs / period) * period);
      const to = Math.min(bars[bars.length - 1].open_time_ms, Math.floor(desired.toMs / period) * period);
      if (from < to) chart.timeScale().setVisibleRange({ from: utc(from), to: utc(to) });
      else if (from === to && bars.length > 1) {
        const left = Math.max(bars[0].open_time_ms, from - period);
        const right = Math.min(bars[bars.length - 1].open_time_ms, to + period);
        chart.timeScale().setVisibleRange({ from: utc(left), to: utc(right) });
      } else chart.timeScale().fitContent();
    } else if (fullscreen) {
      chart.timeScale().fitContent();
    } else if (executions.length > 0 && found === executions.length && !focusedExecutions.current) {
      const firstFill = Math.floor(Math.min(...executions.map(fill => fill.at)) / period) * period;
      const lastFill = Math.floor(Math.max(...executions.map(fill => fill.at)) / period) * period;
      const from = Math.max(bars[0].open_time_ms, firstFill - 8 * period);
      const to = Math.min(bars[bars.length - 1].open_time_ms, lastFill + 8 * period);
      if (from < to) chart.timeScale().setVisibleRange({ from: utc(from), to: utc(to) });
      else chart.timeScale().fitContent();
      focusedExecutions.current = true;
    } else if (viewport) {
      chart.timeScale().setVisibleLogicalRange(viewport);
    } else {
      const visible = bars.slice(-Math.min(bars.length, 80));
      if (visible.length >= 2) chart.timeScale().setVisibleRange({
        from: utc(visible[0].open_time_ms), to: utc(visible[visible.length - 1].open_time_ms),
      });
      else chart.timeScale().fitContent();
    }
    previousFrame.current = frame;
    updatingHistory.current = false;
    refreshTriangles();
  }, [original, bars, frame, executions, side, showGeometry, fullscreen, historyViewport]);

  const sourceFrame = original && ({
    "1": "1m", "5": "5m", "15": "15m", "60": "1h", "D": "1d",
  } as Record<string, ChartTimeframe>)[original.snapshot.timeframe];
  const proposedEditorHref = original && sourceFrame
    ? "?" + new URLSearchParams({
      mode: "EDITOR", symbol: original.snapshot.symbol,
      timeframe: sourceFrame, signal_id: original.snapshot.signal_id,
      ...(marketScope?.accountId === "paper" && marketScope.owner === "ROBOT"
        ? { episode_id: marketScope.episodeId, episode_revision: String(marketScope.revision) }
        : {}),
    }).toString()
    : null;
  const editorHref = proposedEditorHref && parseSignalWorkspaceLink(proposedEditorHref)
    ? proposedEditorHref : null;
  const chartBody = (
    <div className="diary-original-signal-plot">
      {hasBars && historyNavigation && <div className="diary-trade-chart-controls" role="group" aria-label="История свечей">
        <button type="button" disabled={!historyNavigation.canEarlier}
          onClick={() => historyNavigation.navigate("earlier")}>Показать предыдущие свечи</button>
        <button type="button" disabled={!historyNavigation.canLater}
          onClick={() => historyNavigation.navigate("later")}>Показать следующие свечи</button>
        <small>Загружено: {bars.length} свечей · {editorMoscowCrosshairTime(utc(bars[0].open_time_ms))}
          {" — "}{editorMoscowCrosshairTime(utc(bars[bars.length - 1].open_time_ms))}</small>
        {historyNavigation.message && <small role="status">{historyNavigation.message}</small>}
      </div>}
      {timeframeNavigation}
      {hasBars && <>
      <div className="diary-trade-chart-host">
        <div ref={host} className="diary-interactive-trade-chart" role="application"
          onWheelCapture={() => { historyGestureUntil.current = Date.now() + 1000; }}
          onPointerDownCapture={() => { historyGestureUntil.current = Date.now() + 1000; }}
          onTouchStartCapture={() => { historyGestureUntil.current = Date.now() + 1000; }}
          onTouchMoveCapture={() => { historyGestureUntil.current = Date.now() + 1000; }}
          onPointerMoveCapture={event => {
            if (event.buttons || event.pointerType === "touch")
              historyGestureUntil.current = Date.now() + 1000;
          }}
          aria-label={chartLabel ?? "Интерактивный свечной график сделки"} />
        {referenceDrawings.length > 0 && (
          <div className="diary-archive-drawing-layer" aria-hidden="true">
            <DrawingOverlay drawings={[]} referenceDrawings={referenceDrawings}
              selectedId={null} tool="crosshair" magnet={false} candles={[]}
              priceScaleWidth={api.current?.priceScale("right").width() ?? 64}
              coordinates={{
                logicalToX: time => api.current?.timeScale().timeToCoordinate(utc(time)) ?? null,
                priceToY: price => series.current?.priceToCoordinate(price) ?? null,
                xToLogical: () => null, yToPrice: () => null,
              }}
              priceFormatter={price => String(Number(price.toPrecision(10)))}
              onCommit={noDrawingAction} onSelect={noDrawingAction}
              onDrawingGesture={noDrawingAction} onDrawingComplete={noDrawingAction} />
          </div>
        )}
        <svg className="diary-chart-triangle-overlay" aria-label="Треугольные маркеры исполнений"
          role="img" aria-hidden="true">
          {triangles.map((mark, index) => <polygon key={index}
            points={tradeTrianglePoints(mark.x, mark.y, mark.side)}
            {...tradeMarkerPaint(mark.side, true)} />)}
        </svg>
      </div>
      {showGeometry && referenceDrawings.length === 0 && <small role="status">
        Исходная геометрия недоступна на загруженных свечах; линии не дорисовываются.
      </small>}
      <div className="diary-trade-chart-controls">
        <div className="diary-trade-chart-actions">
          {!fullscreen && <button type="button" onClick={() => setFullscreen(true)}>
            Весь график
          </button>}
          {editorHref && <a href={editorHref} target="_blank" rel="noopener noreferrer">
            Открыть в Редакторе
          </a>}
        </div>
        <small>Исполнения: {markerCount}/{executions.length}</small>
      </div>
      </>}
      {historyStatus && <p className="diary-finrez-basis" role="status">{historyStatus}</p>}
    </div>
  );
  return fullscreen ? createPortal(
    <div className="diary-chart-fullscreen" role="dialog" aria-modal="true"
      aria-label="Полноэкранный график сделки">
      <header>
        <strong>{chartLabel ?? "График сделки"}</strong>
        <button ref={closeButton} type="button" aria-label="Закрыть полноэкранный график"
          onClick={() => setFullscreen(false)}>×</button>
      </header>
      {chartBody}
    </div>, document.body,
  ) : chartBody;
}

type MarketEvidence = { frame: string; bars: Bar[]; complete: boolean };
type HistoryRange = { fromMs: number; toMs: number };
type HistoryDirection = "earlier" | "later";
const MARKET_PAGE_LIMIT = 500;
const MARKET_DISPLAY_LIMIT = 2000;
const HISTORY_MARGIN_MS = 2 * 60 * 60_000;

/** One absolute viewport, with only native candle rounding on frame changes.
 * A broad zoom cannot cause an unbounded M1 request: load a centered page
 * and keep the remaining history navigable in either direction. */
export function planEpisodeHistoryPage(
  range: HistoryRange, frame: string, nowMs: number, buffer = true,
): HistoryRange | null {
  const period = frameMs(frame);
  if (!period || !Number.isSafeInteger(range.fromMs) || !Number.isSafeInteger(range.toMs)
      || range.fromMs > range.toMs) return null;
  const lastClosed = (Math.floor(nowMs / period) - 1) * period;
  let first = Math.max(0, Math.floor(range.fromMs / period) * period);
  let last = Math.min(lastClosed, Math.floor(range.toMs / period) * period);
  if (last < first) return null;
  const count = (last - first) / period + 1;
  if (count > MARKET_PAGE_LIMIT) {
    // Stay around the selected absolute viewport center when zooming to M1.
    first += Math.floor((count - MARKET_PAGE_LIMIT) / 2) * period;
    last = first + (MARKET_PAGE_LIMIT - 1) * period;
  } else {
    // Visible time and loaded history are different. A native buffer lets
    // the owner pan immediately without changing the common absolute zoom.
    const target = buffer ? Math.min(MARKET_PAGE_LIMIT, Math.max(64, count + 32))
      : Math.max(8, count);
    first = Math.max(0, first - Math.floor((target - count) / 2) * period);
    last = Math.min(lastClosed, Math.max(last, first + (target - 1) * period));
    first = Math.max(0, Math.min(first, last - (target - 1) * period));
  }
  return { fromMs: first, toMs: last };
}

export function parseEpisodeHistoryPage(
  raw: unknown, props: OriginalSignalChartProps, frame: string, range: HistoryRange,
): MarketEvidence | null {
  return parseEpisodeMarketContext(raw, props, frame, range);
}

/** A public-market view is distinct from immutable source geometry. */
export function parseEpisodeMarketContext(
  raw: unknown, props: OriginalSignalChartProps, requestedFrame: string | null = null,
  range?: HistoryRange,
): MarketEvidence | null {
  const scope = props.marketScope;
  if (!scope || !raw || typeof raw !== "object") return null;
  const payload = raw as Record<string, unknown>;
  if (payload.ok !== true || payload.schema !== "BYBITSCANNER_CLOSED_EPISODE_MARKET_V1"
      || payload.market_source !== "BYBIT_PUBLIC_LINEAR_CLOSED_OHLC"
      || payload.account_id !== scope.accountId || payload.owner !== scope.owner
      || payload.trade_episode_id !== scope.episodeId || payload.source_revision !== scope.revision
      || payload.symbol !== props.symbol || payload.side !== props.side
      || payload.opened_at_ms !== props.openedAtMs || payload.closed_at_ms !== props.closedAtMs
      || typeof payload.interval !== "string"
      || !TIMEFRAMES.some(item => item.id === payload.interval)
      || (requestedFrame !== null && payload.interval !== requestedFrame)
      || !Array.isArray(payload.bars) || !payload.bars.length || payload.bars.length > 500) return null;
  const period = frameMs(payload.interval)!;
  const first = range?.fromMs ?? Math.max(0, Math.floor(props.openedAtMs / period) * period - 8 * period);
  const exitOpen = Math.floor(props.closedAtMs / period) * period;
  const end = range?.toMs ?? exitOpen + 8 * period;
  if (range && (requestedFrame === null || payload.range_from_ms !== first
      || payload.range_to_ms !== end || first % period !== 0 || end % period !== 0
      || first < 0 || end < first || (end - first) / period + 1 !== payload.bars.length))
    return null;
  const bars: Bar[] = [];
  for (const entry of payload.bars) {
    const bar = asBar(entry);
    if (!bar || bar.open_time_ms !== first + bars.length * period
        || bar.open_time_ms > end) return null;
    bars.push(bar);
  }
  const last = bars[bars.length - 1].open_time_ms;
  const complete = range ? first <= exitOpen && last >= exitOpen : last >= exitOpen;
  if (payload.last_open_ms !== last || payload.complete_through_close !== complete) return null;
  return { frame: payload.interval, bars, complete };
}

function episodeMarketUrl(scope: EpisodeMarketScope, requestedFrame: string | null = null,
  range?: HistoryRange): string {
  const params = new URLSearchParams({
    account_id: scope.accountId, owner: scope.owner,
    trade_episode_id: scope.episodeId, source_revision: String(scope.revision),
  });
  if (requestedFrame !== null) params.set("interval", requestedFrame);
  if (range) {
    params.set("from_ms", String(range.fromMs));
    params.set("to_ms", String(range.toMs));
  }
  return "/api/diary/episode-candles?" + params.toString();
}

/** All scoped Statistics charts share a single absolute-time history path.
 * Archive evidence remains immutable; public OHLC is a separate market view. */
function EpisodeMarketHistory(props: OriginalSignalChartProps & { original: OriginalEvidence | null }) {
  const { marketScope, symbol, side, openedAtMs, closedAtMs, executions, original } = props;
  const initialFrame = TIMEFRAMES.find(option =>
    original && frameMs(option.id) === original.intervalMs)?.id ?? "5";
  const [frame, setFrame] = useState<string>(initialFrame);
  const viewport = useRef<HistoryRange>({
    fromMs: Math.max(0, openedAtMs - HISTORY_MARGIN_MS),
    toMs: closedAtMs + HISTORY_MARGIN_MS,
  });
  const [result, setResult] = useState<MarketEvidence | null>(null);
  const [loading, setLoading] = useState(true);
  const [message, setMessage] = useState("Загружаю свечи сделки…");
  const request = useRef<AbortController | null>(null);
  const generation = useRef(0);

  async function load(range: HistoryRange, selected: string, direction?: HistoryDirection,
    navigate = false, fallback?: HistoryRange) {
    if (!marketScope) return;
    if (direction && request.current) return;
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    const token = ++generation.current;
    const active = () => token === generation.current && !controller.signal.aborted;
    setLoading(true);
    setMessage("Загружаю свечи сделки…");
    try {
      let response = await fetch(episodeMarketUrl(marketScope, selected, range),
        { cache: "no-store", signal: controller.signal });
      // Some newly listed or discontinued symbols have no entire buffered
      // interval. Retry only the original bounded viewport, not invalid proof.
      if (active() && fallback && (response.status === 422 || response.status === 503)
          && (fallback.fromMs !== range.fromMs || fallback.toMs !== range.toMs)) {
        range = fallback;
        response = await fetch(episodeMarketUrl(marketScope, selected, range),
          { cache: "no-store", signal: controller.signal });
      }
      if (response.status === 409) {
        if (active()) setMessage("История обновилась — откройте Статистику заново.");
        return;
      }
      if (!response.ok) throw new Error("market_history_unavailable");
      const evidence = parseEpisodeHistoryPage(await response.json(), props, selected, range);
      if (!evidence) throw new Error("market_history_mismatch");
      if (!active()) return;
      if (direction) {
        // A page must join the currently displayed edge without any gap.
        const prior = result;
        if (!prior || prior.frame !== selected || !prior.bars.length)
          throw new Error("market_history_missing_prior");
        const step = frameMs(selected)!;
        const earlier = direction === "earlier";
        if (earlier
          ? evidence.bars[evidence.bars.length - 1].open_time_ms + step !== prior.bars[0].open_time_ms
          : prior.bars[prior.bars.length - 1].open_time_ms + step !== evidence.bars[0].open_time_ms)
          throw new Error("market_history_gap");
        const combined = earlier ? [...evidence.bars, ...prior.bars] : [...prior.bars, ...evidence.bars];
        const bars = earlier ? combined.slice(0, MARKET_DISPLAY_LIMIT) : combined.slice(-MARKET_DISPLAY_LIMIT);
        const exit = Math.floor(closedAtMs / step) * step;
        // An explicit history button must visibly move the viewport;
        // automatic prefetch keeps the user's current absolute view.
        if (navigate) {
          const width = Math.max(step, viewport.current.toMs - viewport.current.fromMs);
          viewport.current = earlier
            ? { fromMs: Math.max(range.fromMs, range.toMs - width), toMs: range.toMs }
            : { fromMs: range.fromMs, toMs: Math.min(range.toMs, range.fromMs + width) };
        }
        setResult({ frame: selected, bars, complete: bars[0].open_time_ms <= exit
          && bars[bars.length - 1].open_time_ms >= exit });
      } else setResult(evidence);
      setMessage("");
    } catch {
      if (active()) setMessage(direction
        ? "Дополнительные подтверждённые свечи недоступны; загруженная история сохранена."
        : "Подтверждённые рыночные свечи сделки недоступны.");
    } finally {
      if (active()) {
        request.current = null;
        setLoading(false);
      }
    }
  }

  useEffect(() => {
    const now = Date.now();
    const range = planEpisodeHistoryPage(viewport.current, frame, now);
    const fallback = planEpisodeHistoryPage(viewport.current, frame, now, false);
    setResult(null);
    if (range) void load(range, frame, undefined, false, fallback ?? undefined);
    else {
      setLoading(false);
      setMessage("Подтверждённые закрытые свечи выбранного таймфрейма пока недоступны.");
    }
    return () => { generation.current++; request.current?.abort(); request.current = null; };
  }, [frame, marketScope?.episodeId, marketScope?.accountId, marketScope?.owner,
      marketScope?.revision, symbol, side, openedAtMs, closedAtMs]);

  function selectFrame(next: string) {
    if (next === frame) return;
    generation.current++;
    request.current?.abort();
    request.current = null;
    setResult(null);
    setLoading(true);
    setFrame(next);
  }
  const period = frameMs(frame)!;
  // If public history is absent, show only the already verified original on
  // its own timeframe. Never relabel archived M5 candles as M1/H4/D1.
  const archived = !result && original?.intervalMs === period ? original.snapshot.bars : [];
  const candles = result?.frame === frame ? result.bars : archived;
  const lastClosed = (Math.floor(Date.now() / period) - 1) * period;
  const canEarlier = !!result && candles[0]?.open_time_ms > 0 && !loading;
  const canLater = !!result && candles[candles.length - 1]?.open_time_ms < lastClosed && !loading;
  function extend(direction: HistoryDirection, navigate = false) {
    if (direction === "earlier" ? !canEarlier : !canLater) return;
    const count = Math.max(40, Math.min(MARKET_PAGE_LIMIT,
      Math.ceil((viewport.current.toMs - viewport.current.fromMs) / period) + 1));
    const first = candles[0].open_time_ms, last = candles[candles.length - 1].open_time_ms;
    const range = direction === "earlier"
      ? { fromMs: Math.max(0, first - count * period), toMs: first - period }
      : { fromMs: last + period, toMs: Math.min(lastClosed, last + count * period) };
    if (range.fromMs <= range.toMs) void load(range, frame, direction, navigate);
  }

  const alternate = !!original && original.intervalMs !== period;
  return (
    <div className="diary-trade-panel" role="region" aria-label={original
      ? (alternate ? "Рыночный контекст " + timeframeLabel(frame) : "График исходного сигнала")
      : "Рыночный график закрытой сделки"}>
      {candles.length > 0 && <h4>{result ? "Свечи Bybit · " : "Неизменяемый архив · "}{timeframeLabel(frame)}</h4>}
      <InteractiveTradeChart original={original} bars={candles} frame={frame}
        executions={executions} side={side} marketScope={marketScope}
        historyViewport={viewport} onHistoryEdge={extend} showGeometry={!!original}
        timeframeNavigation={
          <div className="diary-trade-timeframes" role="group" aria-label="Таймфрейм сделки">
            {TIMEFRAMES.map(option => <button key={option.id} type="button"
              aria-pressed={frame === option.id} onClick={() => selectFrame(option.id)}>{option.label}</button>)}
          </div>
        }
        historyStatus={!result ? message : undefined}
        historyNavigation={result ? {
          canEarlier, canLater, navigate: direction => extend(direction, true), message,
        } : undefined}
        chartLabel={original ? (alternate ? "Рыночный контекст " + timeframeLabel(frame) : undefined)
          : "Рыночный свечной график сделки"} />
      {result && !result.complete && <small role="status">Свеча закрытия сделки вне загруженного диапазона.</small>}
      {result && (Math.floor(viewport.current.fromMs / period) * period < candles[0].open_time_ms
        || Math.floor(viewport.current.toMs / period) * period > candles[candles.length - 1].open_time_ms)
        && <small role="status">Загружена часть выбранного периода; продолжение доступно страницами.</small>}
    </div>
  );
}

export function OriginalEpisodeSignalChart(props: OriginalSignalChartProps) {
  const { candidateId, symbol, timeframe, pattern, openedAtMs, closedAtMs, executions, side, episodeOriginal } = props;
  const [original, setOriginal] = useState<OriginalEvidence | null>(null);
  const [archiveUnavailable, setArchiveUnavailable] = useState(false);
  const [barsByFrame, setBarsByFrame] = useState<Record<string, Bar[]>>({});
  const [frame, setFrame] = useState("");
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState("");
  const activeRequest = useRef<AbortController | null>(null);

  useEffect(() => {
    activeRequest.current?.abort();
    setOriginal(null);
    setArchiveUnavailable(false);
    setBarsByFrame({});
    setFrame("");
    setLoading(false);
    if (!candidateId || !timeframe || !pattern) {
      setArchiveUnavailable(true);
      setMessage("Исходная геометрия недоступна: нет доказанной связи сделки с исходным сигналом Робота.");
      return;
    }
    const controller = new AbortController();
    activeRequest.current = controller;
    let active = true;
    setMessage("Проверяю архив первоначального сигнала…");
    void (async () => {
      try {
        let evidence = episodeOriginal ?? null;
        if (!evidence) {
          const response = await fetch("/api/workspace/signal-geometry?signal_id="
            + encodeURIComponent(candidateId), { cache: "no-store", signal: controller.signal });
          if (!response.ok) throw new Error("source_unavailable");
          evidence = parseOriginalTradeSignal(await response.json() as unknown, {
            candidateId, symbol, timeframe, pattern, openedAtMs,
          });
        }
        if (!evidence) throw new Error("source_mismatch");
        if (!active) return;
        setOriginal(evidence);
        if (props.marketScope) {
          setLoading(false);
          setMessage("");
          return;
        }
        setBarsByFrame({ [evidence.snapshot.timeframe]: evidence.snapshot.bars });
        setFrame(evidence.snapshot.timeframe);
        setLoading(true);
        setMessage("Подгружаю реальные закрытые свечи до завершения сделки…");
        const loaded = await loadThroughClose(evidence, evidence.snapshot.timeframe,
          evidence.snapshot.bars, evidence.snapshot.bars[evidence.snapshot.bars.length - 1].open_time_ms);
        if (!active) return;
        setBarsByFrame({ [evidence.snapshot.timeframe]: loaded.bars });
        setMessage(loaded.complete
          ? ""
          : "До завершения сделки загружена только часть проверенных свечей.");
        setLoading(false);
      } catch {
        if (active) {
          setLoading(false);
          setArchiveUnavailable(true);
          setMessage("Исходная геометрия недоступна или не совпадает с сигналом сделки.");
        }
      }
    })();
    return () => { active = false; activeRequest.current?.abort(); controller.abort(); };
  }, [candidateId, symbol, timeframe, pattern, openedAtMs, closedAtMs, episodeOriginal]);

  async function fetchTradeBars(
    evidence: OriginalEvidence, selected: string, afterMs: number,
    displayed: readonly Bar[] = evidence.snapshot.bars,
  ) {
    const controller = new AbortController();
    activeRequest.current = controller;
    const source = selected === evidence.snapshot.timeframe;
    const url = source
      ? "/api/workspace/signal-geometry/continuation?signal_id="
        + encodeURIComponent(evidence.snapshot.signal_id) + "&after_ms=" + afterMs
      : "/api/workspace/signal-geometry/candles?signal_id="
        + encodeURIComponent(evidence.snapshot.signal_id) + "&interval="
        + encodeURIComponent(selected) + "&after_ms=" + afterMs;
    const response = await fetch(url, { cache: "no-store", signal: controller.signal });
    if (!response.ok) throw new Error("verified_candles_unavailable");
    const raw: unknown = await response.json();
    const rows = source
      ? parseOriginalTradeContinuation(raw, evidence, afterMs, displayed)
      : parseOriginalTradeTimeframe(raw, evidence, selected, afterMs);
    if (!rows) throw new Error("invalid_verified_candles");
    return rows;
  }

  /** At most five authenticated, contiguous 20-candle pages per interaction.
   * Unavailable or inconsistent market history remains visible as a partial window.
   */
  async function loadThroughClose(
    evidence: OriginalEvidence, selected: string, initial: readonly Bar[], afterMs: number,
  ): Promise<{ bars: Bar[]; complete: boolean }> {
    const period = frameMs(selected)!;
    const target = Math.floor(closedAtMs / period) * period;
    let bars = [...initial];
    let last = bars.length ? bars[bars.length - 1].open_time_ms : afterMs;
    for (let page = 0; page < 5 && last < target && bars.length < 2000; page++) {
      try {
        const next = await fetchTradeBars(evidence, selected, last, bars);
        if (!next.length || bars.length + next.length > 2000) break;
        bars = [...bars, ...next];
        last = bars[bars.length - 1].open_time_ms;
      } catch {
        break; // Never fill gaps with interpolated or synthetic candles.
      }
    }
    return { bars, complete: last >= target };
  }

  async function selectFrame(next: string) {
    if (!original || loading || !frameMs(next) || next === frame) return;
    const previous = frame;
    setFrame(next);
    if (barsByFrame[next]) {
      setMessage("");
      return;
    }
    if (next === original.snapshot.timeframe) return;
    setLoading(true);
    setMessage("Загружаю проверенные свечи " + TIMEFRAMES.find(x => x.id === next)?.label + "…");
    const period = frameMs(next)!;
    // The former 20-candle page ended BEFORE the Robot entry: 0/2 executions.
    // Start eight genuine candles before entry, then advance only to the close.
    const firstAllowed = Math.max(0,
      Math.floor(original.snapshot.bars[0].open_time_ms / period) * period - 40 * period);
    const afterMs = Math.max(firstAllowed,
      Math.floor(openedAtMs / period) * period - 8 * period);
    try {
      // A long alternate-frame episode can already be returned as one
      // bounded, exact-scope market window. Use it only at the selected
      // timeframe; never substitute coarser OHLC or weaken the archive proof.
      let loaded: { bars: Bar[]; complete: boolean } | null = null;
      if (props.marketScope && Math.floor(closedAtMs / period) * period - afterMs > 100 * period) {
        const controller = new AbortController();
        activeRequest.current = controller;
        try {
          const response = await fetch(episodeMarketUrl(props.marketScope, next),
            { cache: "no-store", signal: controller.signal });
          if (response.ok) {
            const market = parseEpisodeMarketContext(await response.json(), props, next);
            if (market?.frame === next && market.complete)
              loaded = { bars: market.bars, complete: true };
          }
        } catch { /* Preserve the existing bounded verified-page fallback. */ }
        if (controller.signal.aborted) return;
      }
      loaded ??= await loadThroughClose(original, next, [], afterMs);
      if (!loaded.bars.length) throw new Error("verified_candles_unavailable");
      setBarsByFrame(prior => ({ ...prior, [next]: loaded.bars }));
      setMessage(loaded.complete
        ? ""
        : "До завершения сделки загружена только часть проверенных свечей.");
    } catch {
      setFrame(previous);
      setMessage("Для этого таймфрейма проверенные свечи пока недоступны.");
    } finally {
      setLoading(false);
    }
  }

  async function addMore() {
    if (!original || loading || !frame) return;
    const existing = barsByFrame[frame] ?? [];
    if (!existing.length || existing.length >= 2000) return;
    const last = existing[existing.length - 1].open_time_ms;
    const lastClosed = (Math.floor(Date.now() / frameMs(frame)!) - 1) * frameMs(frame)!;
    if (last >= lastClosed) {
      setMessage("Новых закрытых свечей пока нет.");
      return;
    }
    setLoading(true);
    setMessage("Загружаю следующие 20 закрытых свечей…");
    try {
      const rows = await fetchTradeBars(original, frame, last, existing);
      if (existing.length + rows.length > 2000) throw new Error("trade_chart_bar_limit");
      setBarsByFrame(prior => {
        const current = prior[frame] ?? [];
        if (!current.length || current[current.length - 1].open_time_ms !== last) return prior;
        return { ...prior, [frame]: [...current, ...rows] };
      });
      setMessage("");
    } catch {
      setMessage("Не удалось получить следующую подтверждённую порцию свечей.");
    } finally {
      setLoading(false);
    }
  }

  if (props.marketScope && (original || archiveUnavailable)) {
    const scope = props.marketScope;
    return <section className="diary-detail-section" aria-label="Исходный сигнал сделки">
      <h3>{original ? "Свечной график · исходный сигнал Робота" : "Свечной график сделки"}</h3>
      <EpisodeMarketHistory key={JSON.stringify([scope.accountId, scope.owner, scope.episodeId,
        scope.revision, symbol, side, openedAtMs, closedAtMs, original?.revision])}
        {...props} original={original} />
      {archiveUnavailable && message && <p className="diary-finrez-basis" aria-live="polite">{message}</p>}
    </section>;
  }
  const candles = barsByFrame[frame] ?? [];
  const period = frameMs(frame);
  const lastClosed = period ? (Math.floor(Date.now() / period) - 1) * period : 0;
  const canExtend = !!original && !!candles.length && !loading
    && candles.length < 2000 && candles[candles.length - 1].open_time_ms < lastClosed;
  const alternateFrame = !!original && !!frame && frameMs(frame) !== frameMs(original.snapshot.timeframe);
  return (
    <section className="diary-detail-section" aria-label="Исходный сигнал сделки">
      <h3>{archiveUnavailable && props.marketScope
        ? "Свечной график сделки" : "Свечной график · исходный сигнал Робота"}</h3>
       {original && (
        <div className="diary-trade-timeframes" role="group" aria-label="Таймфрейм сделки">
          {TIMEFRAMES.map(option => <button key={option.id} type="button"
            aria-pressed={frame === option.id} disabled={loading}
            onClick={() => void selectFrame(option.id)}>{option.label}</button>)}
        </div>
      )}
      {original && candles.length > 0 && (
        <div className="diary-trade-panel" role="region"
          aria-label={alternateFrame ? "Рыночный контекст " + timeframeLabel(frame) : "График исходного сигнала"}>
          {alternateFrame && <h4>Рыночный контекст · {timeframeLabel(frame)}</h4>}
          <InteractiveTradeChart original={original} bars={candles} frame={frame}
            executions={executions} side={side} marketScope={props.marketScope}
            showGeometry={true}
            chartLabel={alternateFrame ? "Рыночный контекст " + timeframeLabel(frame) : undefined} />
        </div>
      )}
      {original && (canExtend || loading) && (
        <button className="diary-detail-back" type="button" disabled={!canExtend}
          onClick={() => void addMore()}>
          {loading ? "Загрузка…" : "Показать следующие свечи"}
        </button>
      )}
      {message && <p className="diary-finrez-basis" aria-live="polite">{message}</p>}
    </section>
  );
}
