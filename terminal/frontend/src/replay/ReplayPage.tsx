import {
  CandlestickSeries, ColorType, CrosshairMode, LineSeries, LineStyle, createChart,
  type IChartApi, type ISeriesApi, type Logical, type UTCTimestamp,
} from "lightweight-charts";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  replayPricePrecision, completeHourlyCandles, nextClosedCandleCursor, parseReplayDocument, syntheticReplay, simulationActionJournal, visibleReplay, visibleGeometry, visibleGeometryHistory, visibleEarlyGeometry, earlyGeometryTimeline, visibleEarlyGeometryTimeline, visiblePriorLevels, visiblePriorBreaks, visibleDmi, visibleObservations,
  visibleH017BlueRiskPreviews, studyH017BlueCandidates, visibleH017CandidateStudy,
  type ReplayDocument, type ReplayEvent, type PublicScannerObservation,
} from "./replayModel";
import { visibleSimulationBoxFibonacci, simulationBoxActionLabel } from "./replayModel";
import { visibleExecutionMarkers } from "./executionMarkers";
import { paintFilledTradeTriangle } from "../chart/robotTradeMarkers";
import {
  matchPaperFactsToMarket, parsePaperEpisodeFacts, revealedPaperMarkers, visibleGeometryRevisions, visiblePaperExecutionCounts, visibleBoxPlan, visibleBoxPlanTimeline, visiblePaperFibonacci, visiblePaperBoundaryDrawings, visiblePaperCampaignContext, paperEvidenceCursor, orderPaperTimeline,
  type PaperEpisodeFacts, type PaperOverlay,
} from "./paperEpisodeFacts";
import { appendBoundaryPath, frozenLinePriceAt } from "../chart/drawingGeometry";
import { verifiedEpisodeHistoryWindow } from "./paperEpisodeWindow";
import { DrawingOverlay } from "../chart/DrawingOverlay";
import { drawingTools, DrawingToolIcon } from "../chart/drawingToolCatalog";
import type { DrawingObject, DrawingTool } from "../chart/drawingModel";
import { chartLogicalAtTime, drawingLogicalToTime, timeAtChartLogical, timeToDrawingLogical } from "./replayDrawingCoordinates";
import { RunSetupPanel } from "./RunSetupPanel";
import { streamPublicM5 } from "./streamPublicM5";
import { validateInclusiveWindow, makeWedgeRunRequest, formatRunCoordinates, formatRunDuration, onlyWedges, type RunSelection } from "./runSetup";
type WedgeRunRequest = ReturnType<typeof makeWedgeRunRequest>;

// Immutable evidence time, including original milliseconds. This represents
// recorded source timestamps, NOT an inferred order of events within one ms.
function evidenceTimestampUtc(timeMs: number): string {
  const stamp = new Date(timeMs);
  return stamp.toLocaleString("ru-RU", {
    timeZone: "UTC", day: "2-digit", month: "2-digit", year: "numeric",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
  }) + " (" + String(stamp.getUTCMilliseconds()).padStart(3, "0") + ") UTC";
}
import "./replay.css";

const PLAYER_PATHS = {
  play: "M7 4L20 12L7 20Z",
  pause: "M6 4h4v16H6zM14 4h4v16h-4z",
  backward: "M12 5L4 12L12 19ZM21 5L13 12L21 19Z",
  forward: "M3 5L11 12L3 19ZM12 5L20 12L12 19Z",
  beginning: "M4 4v16M20 5L11 12L20 19ZM11 5L2 12L11 19Z",
} as const;
function PlayerIcon({ name }: { name: keyof typeof PLAYER_PATHS }) {
  return <svg className="replay-player-icon" viewBox="0 0 24 24"
    data-player-icon={name} aria-hidden="true" focusable="false">
    <path d={PLAYER_PATHS[name]} />
  </svg>;
}
function displayPaperPnl(value: string): string {
  const amount = Number(value);
  return Number.isFinite(amount)
    ? amount.toLocaleString("ru-RU", { minimumFractionDigits: 2, maximumFractionDigits: 4 })
    : "—";
}

function ReplayChart({ document, cursor, paperOverlay, paperFacts, showTrendGeometry, showDebug, timeframe, drawings, selectedId,
  drawingTool, onDrawingsChange, onSelectDrawing, onDrawingGesture }: {
  document: ReplayDocument; cursor: number; paperOverlay: PaperOverlay;
  paperFacts: PaperEpisodeFacts | null;
  showTrendGeometry: boolean; showDebug: boolean; timeframe: "5m" | "1h";
  drawings: DrawingObject[]; selectedId: string | null; drawingTool: DrawingTool;
  onDrawingsChange: (next: DrawingObject[]) => void;
  onSelectDrawing: (id: string | null) => void;
  onDrawingGesture: () => void;
}) {
  const container = useRef<HTMLDivElement>(null);
  const chart = useRef<IChartApi | null>(null);
  const series = useRef<ISeriesApi<"Candlestick"> | null>(null);
  const executionCanvas = useRef<HTMLCanvasElement>(null);
  const [drawingViewport, setDrawingViewport] = useState(0);
  const [pricePaneHeight, setPricePaneHeight] = useState(0);
  const renderExecutions = useRef<() => void>(() => {});
   const indicators = useRef<Record<"PLUS" | "MINUS" | "ADX" | "LEVEL", ISeriesApi<"Line">> | null>(null);
  const shown = useMemo(() => visibleReplay(document.events, cursor), [document, cursor]);
  const displayCandles = useMemo(() => timeframe === "1h"
    ? completeHourlyCandles(shown.candles) : shown.candles, [shown.candles, timeframe]);
  const pricePrecision = useMemo(() => replayPricePrecision(shown.candles), [shown.candles]);
  const paperFibonacci = useMemo(() => visiblePaperFibonacci(
    paperFacts, paperOverlay, shown.lastTimeMs,
  ), [paperFacts, paperOverlay, shown.lastTimeMs]);
  const paperBoundaries = useMemo(() => visiblePaperBoundaryDrawings(
    paperFacts, paperOverlay, shown.lastTimeMs, displayCandles,
  ), [paperFacts, paperOverlay, shown.lastTimeMs, displayCandles]);
  const simulationBoxFibonacci = useMemo(() => visibleSimulationBoxFibonacci(document, cursor),
    [document, cursor]);
  const paperReferenceDrawings = useMemo(() => [...paperBoundaries, ...paperFibonacci, ...simulationBoxFibonacci],
    [paperBoundaries, paperFibonacci, simulationBoxFibonacci]);
  // Build a frozen visual-only record once per archive. Each already
  // revealed provisional line persists as drawn; rewinding masks its future.
  const earlyTimeline = useMemo(() => earlyGeometryTimeline(document), [document]);
  const earlyGeometry = useMemo(
    () => visibleEarlyGeometryTimeline(earlyTimeline, shown.lastTimeMs),
    [earlyTimeline, shown.lastTimeMs],
  );
  const observedDmi = useMemo(() => visibleDmi(document, shown.candles.length), [document, shown.candles.length]);
  // Only the final 5m DMI reading of each completed H1 is plotted on the H1 axis.
  const indicatorSamples = timeframe === "1h"
    ? displayCandles.map(hour => {
      const index = shown.candles.findIndex(bar => bar.end_ms === hour.end_ms);
      return index >= 0 ? observedDmi[index] : undefined;
    })
    : observedDmi;
  const observedTouches = useMemo(() =>
    showTrendGeometry ? visibleObservations(document, shown.lastTimeMs) : [],
    [document, shown.lastTimeMs, showTrendGeometry]);
  const blueRiskPreviews = useMemo(
    () => showTrendGeometry ? visibleH017BlueRiskPreviews(document, shown.lastTimeMs) : [],
    [document, shown.lastTimeMs, showTrendGeometry],
  );
  const priorBreaks = useMemo(
    () => showTrendGeometry ? visiblePriorBreaks(document, shown.lastTimeMs) : [],
    [document, shown.lastTimeMs, showTrendGeometry],
  );
  const latestDmi = observedDmi.at(-1);
  const dmiValue = (value: number | null | undefined) => value == null ? "—" : value.toFixed(1);

  useEffect(() => {
    if (!container.current) return;
    const api = createChart(container.current, {
      autoSize: true,
      layout: { background: { type: ColorType.Solid, color: "#121923" }, textColor: "#bcc8d8" },
      grid: { vertLines: { color: "#202d3d" }, horzLines: { color: "#202d3d" } },
      timeScale: { timeVisible: true, secondsVisible: false, rightOffset: 42 },
      // Free crosshair movement: no magnet snapping to candle body or wick extrema.
      crosshair: { mode: CrosshairMode.Normal },
    });
    const candles = api.addSeries(CandlestickSeries, {
      upColor: "#2fc596", downColor: "#ed6978", wickUpColor: "#2fc596",
      wickDownColor: "#ed6978", borderVisible: false,
    });
     // Lightweight Charts v5: a second pane shares the exact candle time axis
    // and crosshair. Unlike an overlay, ADX uses its own 0..100 value scale.
    const paneOptions = {
      lineWidth: 1 as const, priceLineVisible: false, lastValueVisible: false,
      crosshairMarkerVisible: false, title: "",
      priceFormat: { type: "price" as const, precision: 1, minMove: 0.1 },
    };
    const indicatorLines = {
      PLUS: api.addSeries(LineSeries, { ...paneOptions, color: "#25c776" }, 1),
      MINUS: api.addSeries(LineSeries, { ...paneOptions, color: "#f16a72" }, 1),
      ADX: api.addSeries(LineSeries, { ...paneOptions, color: "#60a5fa" }, 1),
      LEVEL: api.addSeries(LineSeries, {
        ...paneOptions, color: "#8595ab", lineWidth: 1,
        lineStyle: LineStyle.Dashed,
      }, 1),
    };
    api.panes()[1]?.setHeight(185);
    indicators.current = indicatorLines;
    chart.current = api;
    series.current = candles;
    // Repaint true-price execution triangles when chart scroll/zoom/resize moves.
    const refresh = () => renderExecutions.current();
    const refreshViewport = () => {
      refresh();
      const nextHeight = api.panes()[0]?.getHeight() ?? 0;
      setPricePaneHeight(current => current === nextHeight ? current : nextHeight);
      setDrawingViewport(current => current + 1);
    };
    api.timeScale().subscribeVisibleLogicalRangeChange(refreshViewport);
    api.subscribeCrosshairMove(refresh);
    const resize = new ResizeObserver(refreshViewport);
    resize.observe(container.current);
    refreshViewport();
    return () => {
      resize.disconnect();
      api.unsubscribeCrosshairMove(refresh);
      api.timeScale().unsubscribeVisibleLogicalRangeChange(refreshViewport);
      chart.current = null;
      series.current = null;
       indicators.current = null;
      api.remove();
    };
  }, []);

  useEffect(() => {
    series.current?.applyOptions({
      priceFormat: { type: "price", precision: pricePrecision, minMove: 10 ** -pricePrecision },
    });
  }, [pricePrecision]);

  useEffect(() => {
    const candleSeries = series.current;
    if (!candleSeries) return;
    candleSeries.setData(displayCandles.map((c) => ({
      time: (c.start_ms / 1000) as UTCTimestamp,
      open: c.open, high: c.high, low: c.low, close: c.close,
    })));
     const dmiSeries = indicators.current;
    if (dmiSeries) {
      const linePoints = (key: "plus_di" | "minus_di" | "adx") => {
        const values: { time: UTCTimestamp; value: number }[] = [];
        indicatorSamples.forEach((sample, index) => {
          const value = sample?.[key];
          if (value != null) {
            values.push({
              // Chart bar's X is its START, while the sample becomes known
              // only at the CLOSE. We reveal it only after that close event.
              time: (displayCandles[index].start_ms / 1000) as UTCTimestamp,
              value,
            });
          }
        });
        return values;
      };
      dmiSeries.PLUS.setData(linePoints("plus_di"));
      dmiSeries.MINUS.setData(linePoints("minus_di"));
      dmiSeries.ADX.setData(linePoints("adx"));
      const first = displayCandles[0];
      const last = displayCandles.at(-1);
      dmiSeries.LEVEL.setData(first && last ? [
        { time: (first.start_ms / 1000) as UTCTimestamp, value: 20 },
        ...(last.start_ms !== first.start_ms
          ? [{ time: (last.start_ms / 1000) as UTCTimestamp, value: 20 }]
          : []),
      ] : []);
    }
     // Match robot_position_chart.py's true-price filled triangles, not
    // Lightweight Charts' aboveBar/belowBar markers (which shift the Y).
    // The overlay is visual only, no API/Robot/PAPER connection.
    renderExecutions.current = () => {
      const canvas = executionCanvas.current;
      const api = chart.current;
      if (!canvas || !api) return;
      const ratio = window.devicePixelRatio || 1;
      const bounds = canvas.getBoundingClientRect();
      const width = bounds.width, height = bounds.height;
      if (canvas.width !== Math.round(width * ratio) ||
          canvas.height !== Math.round(height * ratio)) {
        canvas.width = Math.round(width * ratio);
        canvas.height = Math.round(height * ratio);
      }
      const context = canvas.getContext("2d");
      if (!context) return;
      context.setTransform(ratio, 0, 0, ratio, 0, 0);
      context.clearRect(0, 0, width, height);
      const paneHeight = api.panes()[0]?.getHeight() ?? height;
      const priceWidth = Math.min(width, api.timeScale().width());
      context.save();
      context.beginPath();
      context.rect(0, 0, priceWidth, paneHeight);
      context.clip();

      // Reuse the terminal's existing two-anchor ray projection. Source
      // anchors/time of knowledge come from the frozen causal geometry feed;
      // The shared boundary primitive extends rays to the price pane edge.
      // Never refit the line to the replayed price candles.
      const knownLines = showTrendGeometry ? visibleGeometry(document, shown.lastTimeMs) : [];
      const historicalLines = showTrendGeometry ? visibleGeometryHistory(document, shown.lastTimeMs) : [];
      // Both published and provisional history are immutable visual records:
      // a replaced slope cannot erase, relocate or backdate its predecessor.
      // Avoid double-painting an early guide with identical confirmed anchors.
      const confirmedKeys = new Set(historicalLines.map(line =>
        [line.kind, line.side, line.from_ms, line.to_ms, line.from_price, line.to_price].join(":")));
      const drawableLines = [...historicalLines, ...(showTrendGeometry ? earlyGeometry : []).filter(line =>
        !confirmedKeys.has([line.kind, line.side, line.from_ms, line.to_ms, line.from_price, line.to_price].join(":")))];
      const knownPriors = showTrendGeometry ? visiblePriorLevels(document, shown.lastTimeMs) : [];
      const brokenByVersion = new Map(priorBreaks.map(item => [item.trend_version, item]));
      let paintedGeometry = 0;
      for (const line of drawableLines) {
        // Line anchors can predate the requested playback window. Lightweight
        // Charts returns null for timestamps not present in loaded candles.
        // Project the original, frozen two-point slope (CausalLine.value_at)
        // onto two actual VISIBLE candle times, without any new fitting.
        const startingBar = displayCandles.find(bar => bar.start_ms >= line.from_ms);
        // An improved pivot/slope is NOT a break. Keep the former solid
        // version visible until the same movement's verified cancellation.
        const retiredAt = line.retired_at_ms;
        const endingBar = retiredAt !== undefined
          ? displayCandles.slice().reverse().find(bar => bar.start_ms < retiredAt)
          : displayCandles.at(-1);
        if (!startingBar || !endingBar || startingBar.start_ms >= endingBar.start_ms) continue;
        const priceAt = (at_ms: number) => frozenLinePriceAt(
          line.from_ms, line.from_price, line.to_ms, line.to_price, at_ms);
        const x1 = api.timeScale().timeToCoordinate((startingBar.start_ms / 1000) as UTCTimestamp);
        const x2 = api.timeScale().timeToCoordinate((endingBar.start_ms / 1000) as UTCTimestamp);
        const y1 = candleSeries.priceToCoordinate(priceAt(startingBar.start_ms));
        const y2 = candleSeries.priceToCoordinate(priceAt(endingBar.start_ms));
        if (x1 === null || x2 === null || y1 === null || y2 === null) continue;
        // Only a confirmed retirement ends the line. Add a short VISUAL
        // tail beyond that point; no arbitrary candle-based strategy rule.
        const tailPx = retiredAt === undefined ? 0 : Math.max(0, Math.min(8, priceWidth - x2));
        const end = retiredAt !== undefined
          ? { x: x2 + tailPx, y: y2 + (x2 > x1 ? (y2 - y1) * tailPx / (x2 - x1) : 0) }
          : { x: x2, y: y2 };
        context.beginPath();
        // Main H1 and reference M5 stay solid and fully opaque in the archive.
        // Dashed yellow exclusively identifies a TARGET_1H line.
        context.strokeStyle = line.kind === "REFERENCE_5M" ? "#57aaff" : "#f6dc59";
        context.lineWidth = 1;
        context.setLineDash(line.kind === "TARGET_1H" ? [6, 4] : []);
        appendBoundaryPath(context, { x: x1, y: y1 }, end,
          retiredAt === undefined ? { width: priceWidth, height: paneHeight } : undefined);
        context.stroke();
        paintedGeometry += 1;
      }
      context.setLineDash([]);
      // Separately labelled original saved PLAN geometry, never the Telegram
      // archive or reconstructed pattern boundaries. No pre-decision leak.
      const boxPlan = visibleBoxPlan(paperFacts, paperOverlay, shown.lastTimeMs);
      let paintedBoxPlan = 0;
      if (boxPlan && displayCandles.length >= 2) {
        const xAt = (at: number) => {
          const logical = chartLogicalAtTime(at, displayCandles);
          return logical === null ? null : api.timeScale().logicalToCoordinate(logical as Logical);
        };
        const xb = xAt(boxPlan.b_time_ms);
        context.strokeStyle = "#d08cf0";
        context.fillStyle = "#d08cf0";
        context.lineWidth = 1.25;
        context.font = "11px sans-serif";
        context.setLineDash([3, 4]);
        // These are the actual frozen planned entry prices, not Fibonacci
        // coefficients. Keep them separate from the native shared grid.
        const levels = boxPlan.limit_prices.map((price, i): [string, string] => ["P" + (i + 1), price]);
        if (xb !== null) for (const [label, price] of levels) {
          const y = candleSeries.priceToCoordinate(Number(price));
          if (y === null || xb >= priceWidth) continue;
          context.beginPath(); context.moveTo(Math.max(0, xb), y);
          context.lineTo(priceWidth, y); context.stroke();
          context.fillText(label, Math.max(0, priceWidth - 49), y - 3);
          paintedBoxPlan++;
        }
        context.setLineDash([]);
      }
      // Purple prior: second confirmed touch of the H1 main line, at its wick.
      // Old levels stop at the time of replacement; only the latest level
      // extends into the right-hand whitespace. No future version is shown.
      let paintedPriors = 0;
      for (const prior of knownPriors) {
        const startingBar = displayCandles.find(bar => bar.start_ms >= prior.at_ms);
        if (!startingBar) continue;
        const x1 = api.timeScale().timeToCoordinate((startingBar.start_ms / 1000) as UTCTimestamp);
        const y = candleSeries.priceToCoordinate(prior.price);
        const matchingBreak = brokenByVersion.get(prior.trend_version);
        const stoppedAt = Math.min(
          prior.superseded_at_ms ?? Infinity,
          matchingBreak?.confirmed_at_ms ?? Infinity,
        );
        const historical = Number.isFinite(stoppedAt);
        const x2 = historical
          ? api.timeScale().timeToCoordinate((
              (displayCandles.slice().reverse().find(bar => bar.start_ms < stoppedAt)?.start_ms ?? -1) / 1000
            ) as UTCTimestamp)
          : priceWidth;
        if (x1 === null || y === null || x2 === null || x2 <= x1) continue;
        context.beginPath();
        context.lineWidth = 1;
        context.strokeStyle = historical ? "rgba(177, 123, 239, 0.65)" : "#b17bef";
        context.setLineDash(historical ? [3, 4] : []);
        appendBoundaryPath(context, { x: x1, y }, { x: x2, y });
        context.stroke();
        paintedPriors += 1;
      }
      context.setLineDash([]);
      // Hollow marks are geometry observations, never entry/fill triangles.
      let paintedObservations = 0;
      for (const item of (showTrendGeometry && showDebug ? observedTouches : [])) {
        const x = api.timeScale().timeToCoordinate(((item.time_ms - 300_000) / 1000) as UTCTimestamp);
        const y = candleSeries.priceToCoordinate(
          item.kind === "MAIN_1H_TOUCH" ? item.line_price : item.price,
        );
        if (x === null || y === null || x < 0 || x > priceWidth || y < 0 || y > paneHeight) continue;
        context.beginPath();
        context.strokeStyle = item.kind === "MAIN_1H_TOUCH" ? "#f6dc59" : "#80caff";
        context.lineWidth = 1.5;
        if (item.kind === "MAIN_1H_TOUCH") {
          context.arc(x, y, 4, 0, Math.PI * 2);
        } else {
          context.moveTo(x, y - 5); context.lineTo(x + 5, y);
          context.lineTo(x, y + 5); context.lineTo(x - 5, y);
          context.closePath();
        }
        context.stroke();
        paintedObservations += 1;
      }
      // Hollow squares are H-017 blue-line risk previews, never fills.
      let paintedBlueRisk = 0;
      for (const item of (showTrendGeometry && showDebug ? blueRiskPreviews : [])) {
        const x = api.timeScale().timeToCoordinate((item.open_ms / 1000) as UTCTimestamp);
        const y = candleSeries.priceToCoordinate(item.entry_price);
        if (x === null || y === null || x < 0 || x > priceWidth || y < 0 || y > paneHeight) continue;
        context.beginPath();
        context.strokeStyle = item.risk_status === "RISK_PASS" ? "#25c776" : "#f1a46a";
        context.lineWidth = 1.5;
        context.rect(x - 4, y - 4, 8, 8);
        context.stroke();
        paintedBlueRisk++;
      }
      const fills = visibleExecutionMarkers(document.events.slice(0, cursor), shown.candles);
      let rendered = 0;
      for (const fill of fills) {
        const stamp = timeframe === "1h"
          ? Math.floor(fill.candle_start_ms / 3_600_000) * 3_600_000
          : fill.candle_start_ms;
        if (!displayCandles.some(bar => bar.start_ms === stamp)) continue;
        const x = api.timeScale().timeToCoordinate((stamp / 1000) as UTCTimestamp);
        const y = candleSeries.priceToCoordinate(fill.price);
        if (x === null || y === null || !Number.isFinite(x) || !Number.isFinite(y)
            || x < -7 || x > width + 7 || y < -7 || y > paneHeight + 7) {
          continue; // Never move an off-screen fill to a fictitious price.
        }
        paintFilledTradeTriangle(context, x, y, fill.side);
        rendered += 1;
      }
      // PAPER execution facts are a separate, read-only overlay. These are
      // original owner-imported execution prices, NOT SIMULATION fill events.
      // Only plot a factual fill once its independently closed M5 is revealed.
      let paintedPaper = 0;
      for (const fill of revealedPaperMarkers(paperOverlay, shown.candles)) {
        const stamp = timeframe === "1h"
          ? Math.floor(fill.candle_start_ms / 3_600_000) * 3_600_000
          : fill.candle_start_ms;
        if (!displayCandles.some(bar => bar.start_ms === stamp)) continue;
        const x = api.timeScale().timeToCoordinate((stamp / 1000) as UTCTimestamp);
        const y = candleSeries.priceToCoordinate(fill.price);
        if (x === null || y === null || !Number.isFinite(x) || !Number.isFinite(y) ||
            x < 0 || x > priceWidth || y < 0 || y > paneHeight) continue;
        // PAPER remains a distinct evidence stream; only the primitive is shared.
        paintFilledTradeTriangle(context, x, y, fill.order_side);
        paintedPaper++;
      }
      // A resolved exit proves only the winning trigger at closure, never
      // the historical interval during which the protective leg was active.
      const protection = visiblePaperCampaignContext(
        paperFacts, paperOverlay, shown.candles, shown.lastTimeMs,
      );
      if (protection.exitTriggerPrice && protection.exitReason) {
        const marker = revealedPaperMarkers(paperOverlay, shown.candles).find(
          fill => fill.execution_id === paperFacts?.campaign_context?.exit_execution_id,
        );
        if (marker) {
          const stamp = timeframe === "1h"
            ? Math.floor(marker.candle_start_ms / 3_600_000) * 3_600_000
            : marker.candle_start_ms;
          const x = api.timeScale().timeToCoordinate((stamp / 1000) as UTCTimestamp);
          const y = candleSeries.priceToCoordinate(Number(protection.exitTriggerPrice));
          if (displayCandles.some(bar => bar.start_ms === stamp)
              && x !== null && y !== null && Number.isFinite(x) && Number.isFinite(y)
              && x >= 0 && x <= priceWidth && y >= 0 && y <= paneHeight) {
            context.save();
            context.strokeStyle = context.fillStyle =
              protection.exitReason === "STOP" ? "#ef5350" : "#26a69a";
            context.lineWidth = 1.5;
            context.setLineDash([3, 3]);
            context.beginPath();
            context.moveTo(Math.max(0, x - 12), y);
            context.lineTo(Math.min(priceWidth, x + 12), y);
            context.stroke();
            context.setLineDash([]);
            context.font = "11px sans-serif";
            context.textAlign = x > priceWidth - 80 ? "right" : "left";
            context.fillText(protection.exitReason + " (уровень)",
              x > priceWidth - 80 ? x - 14 : x + 14, Math.max(11, y - 4));
            context.restore();
          }
        }
      }
      // Scanner research observations remain in the chronological journal only.
      // MARKET_ONLY contains no factual executions: never paint diamonds,
      // squares, or any other signal marker as if they were trade fills.
      context.restore();
      canvas.dataset.visibleScannerObservations = "0";
      canvas.dataset.visibleFills = String(rendered);
      canvas.dataset.visiblePaperFills = String(paintedPaper);
      canvas.dataset.visibleBoxPlanGeometry = String(paintedBoxPlan);
      canvas.dataset.visibleGeometry = String(knownLines.length);
      canvas.dataset.visibleEarlyGeometry = String(showTrendGeometry ? earlyGeometry.length : 0);
      canvas.dataset.visiblePriors = String(knownPriors.length);
      canvas.dataset.paintedPriors = String(paintedPriors);
      canvas.dataset.paintedGeometry = String(paintedGeometry);
      canvas.dataset.visibleObservations = String(paintedObservations);
      canvas.dataset.visibleBlueRisk = String(paintedBlueRisk);
    };
    renderExecutions.current();
    // Chart recalculates pixel coordinates after updating series/timescale.
    const redrawId = requestAnimationFrame(() => renderExecutions.current());
    return () => cancelAnimationFrame(redrawId);
  }, [shown, document, cursor, paperOverlay, paperFacts, observedDmi, observedTouches, blueRiskPreviews, priorBreaks, showTrendGeometry, showDebug, timeframe, displayCandles, earlyGeometry]);

  // The editable layer reuses the terminal's drawing tools, but stores its X
  // anchors in absolute UTC M5 slots rather than indices of the selected TF.
  // Both charts merely project that immutable timestamp; neither edits H-017.
  const drawingCoordinates = {
    logicalToX: (value: number) => {
      const logical = chartLogicalAtTime(drawingLogicalToTime(value), displayCandles);
      return logical === null ? null :
        chart.current?.timeScale().logicalToCoordinate(logical as Logical) ?? null;
    },
    xToLogical: (x: number) => {
      const logical = chart.current?.timeScale().coordinateToLogical(x);
      if (logical == null) return null;
      const time = timeAtChartLogical(logical, displayCandles);
      return time === null ? null : timeToDrawingLogical(time);
    },
    priceToY: (price: number) => series.current?.priceToCoordinate(price) ?? null,
    yToPrice: (y: number) => series.current?.coordinateToPrice(y) ?? null,
  };
  return (
    <div className="replay-chart-shell" data-chart-timeframe={timeframe}
      data-displayed-candles={displayCandles.length} data-drawing-viewport={drawingViewport}>
      <div className="replay-chart-frame">
        <div className="replay-chart" ref={container}
          aria-label="Свечной график и нижняя панель ADX DMI" />
        <canvas ref={executionCanvas} className="replay-execution-overlay"
          aria-hidden="true" data-visible-fills="0" data-visible-scanner-observations="0" data-visible-paper-fills="0" data-projected-original-geometry={paperBoundaries.length} data-visible-observations="0" data-visible-blue-risk="0" />
        {pricePaneHeight > 0 && displayCandles.length > 0 &&
          <div className={`replay-drawing-layer tool-${drawingTool}`} style={{ height: pricePaneHeight }}
            data-drawing-count={drawings.length} data-paper-fibonacci-count={paperFibonacci.length}
            data-simulation-box-fibonacci-count={simulationBoxFibonacci.length}>
            <DrawingOverlay drawings={drawings} referenceDrawings={paperReferenceDrawings}
              priceFormatter={price => price.toFixed(pricePrecision)} selectedId={selectedId} tool={drawingTool}
              magnet={false} candles={[]} coordinates={drawingCoordinates}
              onCommit={onDrawingsChange} onSelect={onSelectDrawing}
              onDrawingGesture={onDrawingGesture} onDrawingComplete={() => {}} />
          </div>}
      </div>
      <div className="replay-dmi-legend" role="group" aria-label="Индикатор ADX DMI">
        <strong>ADX/DMI {document.dmi_5m
          ? `(${document.dmi_5m.di_length}, ${document.dmi_5m.adx_smoothing})`
          : "(14, 14)"} · 5м</strong>
        <span className="replay-dmi-plus">+DI {dmiValue(latestDmi?.plus_di)}</span>
        <span className="replay-dmi-minus">−DI {dmiValue(latestDmi?.minus_di)}</span>
        <span className="replay-dmi-adx">ADX {dmiValue(latestDmi?.adx)}</span>
        <span className="replay-dmi-level">Уровень 20</span>
        {document.mode === "MARKET_ONLY" && !document.dmi_5m &&
          <span>Старый архив: расчёт ADX отсутствует</span>}
        {document.dmi_5m && latestDmi?.adx == null &&
          <span>Прогрев ADX: 28 закрытых свечей</span>}
      </div>
    </div>
  );
}

export function ReplayPage() {
  const [document, setDocument] = useState<ReplayDocument>(() => syntheticReplay());
  const [symbol, setSymbol] = useState("BTCUSDT");
  const [selectedStrategies, setSelectedStrategies] = useState<RunSelection>(onlyWedges);
  const showTrendGeometry = selectedStrategies.selected.includes("H1_TREND");
  const showSelectedWedges = selectedStrategies.selected.includes("WEDGE_RISING") ||
    selectedStrategies.selected.includes("WEDGE_FALLING");
  const onPasteSymbol = useCallback((nextSymbol: string) => {
    setSymbol(nextSymbol);
  }, []);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyFailed, setHistoryFailed] = useState(false);
  // This is the owner's requested UTC period, not the currently buffered frontier.
  const [requestedWindow, setRequestedWindow] = useState<ReturnType<typeof validateInclusiveWindow> | null>(null);
  // Only a verified terminal transport receipt can establish 100% loading.
  const [sourceComplete, setSourceComplete] = useState(false);
  const [cancelNativeId, setCancelNativeId] = useState(0);
  const historyRequest = useRef<AbortController | null>(null);
  // New owner-selected episode wins even if an older local read resolves later.
  const episodeLookupSequence = useRef(0);
  const bundledRequest = useRef<AbortController | null>(null);
  const [cursor, setCursor] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [rate, setRate] = useState(8);
  const [showDebug, setShowDebug] = useState(false);
  const [timeframe, setTimeframe] = useState<"5m" | "1h">("5m");
  const [drawingTool, setDrawingTool] = useState<DrawingTool>("crosshair");
  const [drawings, setDrawings] = useState<DrawingObject[]>([]);
  const [selectedDrawing, setSelectedDrawing] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [fileLabel, setFileLabel] = useState("Тикер и период не выбраны");
  // PAPER evidence is never inserted into document.events or VirtualAccount.
  const [paperFacts, setPaperFacts] = useState<PaperEpisodeFacts | null>(null);
  const [localEpisodeMessage, setLocalEpisodeMessage] = useState("");
  // Use the same bounded, CLOSED M5 context window as exact-ID lookup.
  // Source pattern is trusted only for an independently validated exact D2 link.
  const episodeDefaults = useMemo(() => {
    if (!paperFacts) return null;
    const { startMs, endExclusive } = verifiedEpisodeHistoryWindow(paperFacts, Date.now());
    if (endExclusive <= startMs) return null;
    return {
      trade_episode_id: paperFacts.trade_episode_id,
      symbol: paperFacts.symbol,
      start: new Date(startMs).toISOString().slice(0, 16),
      end: new Date(endExclusive - 60_000).toISOString().slice(0, 16),
      pattern: paperFacts.setup_context?.status === "EXACT_D2_LINK"
        ? paperFacts.setup_context.setup.pattern : paperFacts.candidate_geometry?.pattern ??
          (paperFacts.box_plan_geometry ? "IKIGAI_BOX" : null),
    };
  }, [paperFacts]);
  const paperOverlay = useMemo(
    () => matchPaperFactsToMarket(paperFacts, document), [paperFacts, document],
  );
  // The synthetic fixture is available only via the explicit Example button.
  const [simulationGraphPending, setSimulationGraphPending] = useState(true);
  const [runLoading, setRunLoading] = useState(false);
  const [desktopUpdate, setDesktopUpdate] = useState("idle");
  const [desktopSha, setDesktopSha] = useState<string | null>(null);
  const [pairCodeInput, setPairCodeInput] = useState("");
  const [pairDevice, setPairDevice] = useState<"owner-pc" | "owner-laptop">("owner-pc");
  const [pairBusy, setPairBusy] = useState(false);
  const [pairMessage, setPairMessage] = useState("");

  const [runWaitingSeconds, setRunWaitingSeconds] = useState(0);

  useEffect(() => {
    let active = true;
    void fetch("/local-replay/desktop-version", { cache: "no-store" })
      .then(response => response.ok ? response.json() as Promise<unknown> : null)
      .then(data => {
        if (!active || !data || typeof data !== "object" || !("sha" in data)) return;
        const sha = (data as { sha: unknown }).sha;
        if (typeof sha !== "string" || !/^[0-9a-f]{40}$/.test(sha)) return;
        setDesktopSha(sha);
        window.document.title = `Машина времени · v${sha.slice(0, 8)}`;
      })
      .catch(() => { /* A source checkout has no release identity. */ });
    return () => { active = false; };
  }, []);


  useEffect(() => {
    if (!runLoading) { setRunWaitingSeconds(0); return; }
    const since = Date.now();
    const ticker = window.setInterval(
      () => setRunWaitingSeconds(Math.floor((Date.now() - since) / 1000)), 1000,
    );
    return () => window.clearInterval(ticker);
  }, [runLoading]);
  const shown = useMemo(() => visibleReplay(document.events, cursor), [document, cursor]);
  const scannerObservations = useMemo(() =>
    document.mode === "MARKET_ONLY" && shown.lastTimeMs !== null
      ? (document.scanner_observations ?? []).filter(o =>
          selectedStrategies.selected.includes(o.strategy) &&
          o.available_at_ms <= shown.lastTimeMs!)
      : [], [document, shown.lastTimeMs, selectedStrategies]);
  const journal = useMemo(() => (document.demo ? [] : document.events.slice(0, cursor))
    .filter(event => event.kind !== "CANDLE_CLOSED").map(event => {
      const fmt = (value: string) => {
        const number = Number(value);
        return number > 0 ? "+" + number.toFixed(4) : number.toFixed(4);
      };
      const boxLabel = simulationBoxActionLabel(event);
      if (boxLabel !== undefined) {
        const result = event.kind === "EXIT_FILLED" && event.net_usdt !== undefined &&
          event.pnl_percent !== undefined
          ? ": " + fmt(event.net_usdt) + " USDT · " + fmt(event.pnl_percent) + "%"
          : event.kind === "EXIT_FILLED" ? " · результат недоступен" : "";
        return { sequence: event.sequence, time: event.time_ms, message: boxLabel + result };
      }
      let message: string;
      switch (event.kind) {
        case "BOX_ACCEPTED": message = "Принята кампания Ikigai Box · исходные анкеры A/B"; break;
        case "WEDGE_ACCEPTED":
          message = "Обнаружен паттерн: " + (event.pattern === "Rising Wedge"
            ? "восходящий клин" : "нисходящий клин") +
            ". Кандидат принят. Ожидается пробой"; break;
        case "WEDGE_BREAKOUT": message = "Пробой подтверждён. Ожидается ретест"; break;
        case "WEDGE_RETEST": message = "Ретест подтверждён"; break;
        case "ENTRY_SIGNAL": message = "Выставлен LIMIT после ретеста"; break;
        case "ENTRY_FILLED": message = "Позиция открыта, вход по ретесту"; break;
        case "EXIT_FILLED":
          message = "Позиция закрыта (" +
            (event.reason === "STOP" ? "STOP" : event.reason === "TAKE" ? "TAKE" : "выход") +
            ")" + (event.net_usdt !== undefined && event.pnl_percent !== undefined
              ? ": " + fmt(event.net_usdt) + " USDT · " + fmt(event.pnl_percent) + "%"
              : " · результат недоступен"); break;
        default: message = "Событие";
      }
      return { sequence: event.sequence, time: event.time_ms, message };
    }), [document.events, cursor]);
  const paperSetupContext = paperFacts?.setup_context;
  const paperSetupVisible = paperSetupContext?.status === "EXACT_D2_LINK" &&
    paperOverlay.status === "MATCHED" && shown.lastTimeMs !== null &&
    shown.lastTimeMs >= paperSetupContext.setup.created_at_ms;
  // D2 observations remain outside SIMULATION events/journal/PnL. Like
  // candles, a D2 decision cannot be seen until its timestamp is reached.
  const paperDecisionObservations = useMemo(() =>
    paperFacts?.setup_context?.status === "EXACT_D2_LINK" &&
    paperOverlay.status === "MATCHED" && shown.lastTimeMs !== null
      ? paperFacts.setup_context.decisions.filter(e => e.occurred_at_ms <= shown.lastTimeMs!)
      : [], [paperFacts, paperOverlay, shown.lastTimeMs]);

  const paperCampaignVisible = useMemo(() =>
    visiblePaperCampaignContext(paperFacts, paperOverlay, shown.candles, shown.lastTimeMs),
    [paperFacts, paperOverlay, shown.candles, shown.lastTimeMs]);

  // Do not mix actual PAPER executions or independent D2 observations
  // with virtual Scanner/Robot SIMULATION events. A factual fill becomes
  // visible only after its matching original M5 candle has closed.
  const paperTimeline = useMemo(() => {
    if (!paperFacts || paperOverlay.status !== "MATCHED" || shown.lastTimeMs === null)
      return [];
    const visibleExecutionIds = new Set(
      revealedPaperMarkers(paperOverlay, shown.candles).map(marker => marker.execution_id),
    );
    const roleName: Record<(typeof paperFacts.execution_allocations)[number]["allocation_role"], string> = {
      OPEN: "Открытие позиции", REVERSAL_OPEN: "Открытие после разворота",
      INCREASE: "Увеличение позиции", REDUCE: "Сокращение позиции",
      CLOSE: "Закрытие позиции",
    };
    const actionName = {
      WEDGE_PARTIAL: "Автоматическая частичная фиксация",
      CATAPULT_FULL: "Катапультирование",
      CATAPULT_REMAINDER: "Катапультирование остатка",
    } as const;
    const executions = paperFacts.execution_allocations
      .filter(item => visibleExecutionIds.has(item.execution_id))
      .map((item, index) => ({
        id: "paper:" + index + ":" + item.execution_id,
        executionId: item.execution_id,
        timeMs: item.occurred_at_ms,
        category: "PAPER · фактическое исполнение",
        summary: (item.robot_exit_action === "WEDGE_PARTIAL"
          ? item.robot_partial_reason === "PLUS_TWO_R" ? "Частичная фиксация по +2R"
            : item.robot_partial_reason === "IMPULSE_FADE" ? "Частичная фиксация при затухании импульса"
              : "Автоматическая частичная фиксация · причина неизвестна"
          : item.robot_exit_action ? actionName[item.robot_exit_action] : roleName[item.allocation_role]) + " · " + item.order_side +
          (item.allocation_role === "OPEN" && paperCampaignVisible.attemptIndex !== undefined
            ? " · попытка №" + paperCampaignVisible.attemptIndex : "") +
          (item.allocation_role === "CLOSE" && !item.robot_exit_action
            ? " · " + (paperCampaignVisible.exitReason
              ? paperCampaignVisible.exitReason + " (подтверждено исполнением защиты)" +
                (paperCampaignVisible.exitTriggerPrice
                  ? " · уровень " + paperCampaignVisible.exitTriggerPrice
                  : " · уровень неизвестен")
              : "причина STOP/TAKE не подтверждена") : ""),
        details: "Цена " + item.execution_price + " · количество " + item.allocated_quantity +
          " · комиссия " + item.allocated_fee + " USDT",
        provenance: "Контроллер " + item.controller + " · order_id " + item.order_id +
          " · execution_id " + item.execution_id,
      }));
    const observations = paperDecisionObservations.map(item => ({
      id: "d2:" + item.decision_event_id,
      timeMs: item.occurred_at_ms,
      category: "D2 · наблюдение (не runtime-журнал Robot)",
      summary: item.kind + " · " + (item.previous_state ?? "—") +
        " → " + item.next_state + " · " + item.reason_code,
      details: "Контроллер " + item.controller + " · источник " + item.origin,
      provenance: "decision_event_id " + item.decision_event_id,
    }));
    const revisions = visibleGeometryRevisions(paperFacts, shown.lastTimeMs).map(item => ({
      id: "geometry:" + item.revision + ":" + item.source_trade_id,
      timeMs: item.event_time_ms,
      category: "Robot · наблюдение геометрии",
      summary: "Паттерн перестроен · ревизия " + item.revision,
      details: "Экстремум " + item.previous_extreme + " → " + item.trigger_price +
        " · " + (item.reason === "CONTROL_CONTACT" ? "контрольный анкер" : "внешняя граница"),
      provenance: "publicTrade " + item.source_trade_id + " · локально наблюдавшийся поток",
    }));
    const signal = paperCampaignVisible.signal;
    const signalEvents = signal ? [{
      id: "campaign-signal:" + signal.candidate_id,
      timeMs: signal.signal_time_ms,
      category: "PAPER · сохранённые метаданные сигнала Robot",
      summary: signal.signal_pattern + " · " + signal.signal_timeframe,
      details: "Связь с исполненной попыткой · не исходная геометрия и не решение Admission",
      provenance: "candidate_id " + signal.candidate_id,
    }] : [];
    const stop = paperFacts.robot_breakeven_stop;
    const stopEvents = stop && stop.occurred_at_ms <= shown.lastTimeMs &&
      visibleExecutionIds.has(stop.partial_execution_id) ? [{
        id: "stop:" + stop.action_id,
        timeMs: stop.occurred_at_ms,
        category: "PAPER · подтверждённое изменение защиты",
        summary: "STOP перенесён в безубыток",
        details: "Уровень " + stop.previous_stop + " → " + stop.stop_price,
        provenance: "action_id " + stop.action_id + " · partial execution_id " + stop.partial_execution_id,
      }] : [];
    const sufficient = paperFacts.robot_breakeven_stop_unchanged;
    const sufficientEvents = sufficient && sufficient.occurred_at_ms <= shown.lastTimeMs &&
      visibleExecutionIds.has(sufficient.partial_execution_id) ? [{
        id: "stop:unchanged:" + sufficient.partial_execution_id,
        timeMs: sufficient.occurred_at_ms,
        category: "PAPER · подтверждённое решение по защите",
        summary: "STOP уже достаточен для безубытка — перенос не потребовался",
        details: "Уровень " + sufficient.stop_price + " · не факт итогового безубыточного выхода",
        provenance: "NO_CHANGE · partial execution_id " + sufficient.partial_execution_id,
      }] : [];
    return orderPaperTimeline([...visibleBoxPlanTimeline(paperFacts, paperOverlay, shown.lastTimeMs), ...signalEvents, ...executions, ...stopEvents, ...sufficientEvents, ...observations, ...revisions], paperFacts);
  }, [paperFacts, paperOverlay, shown.candles, shown.lastTimeMs, paperDecisionObservations, paperCampaignVisible]);

  const paperCounts = useMemo(() => visiblePaperExecutionCounts(paperFacts, paperOverlay, shown.candles),
    [paperFacts, paperOverlay, shown.candles]);
  const total = document.events.length;
  const progress = total > 0 ? Math.round(100 * cursor / total) : 0;
  const expectedM5 = useMemo(() => requestedWindow
    ? Math.max(0, Math.floor(requestedWindow.endExclusiveMs / 300_000) -
        Math.ceil(requestedWindow.startMs / 300_000))
    : 0, [requestedWindow]);
  // Count the contiguous, verified CLOSED M5 prefix, never the visible player cursor.
  // A missing candle cannot be silently counted as loaded.
  const loadedM5 = useMemo(() => {
    if (!requestedWindow || expectedM5 === 0) return 0;
    const closed = new Set(document.events.filter(event =>
      event.kind === "CANDLE_CLOSED" && event.candle &&
      event.candle.end_ms - event.candle.start_ms === 300_000 &&
      event.candle.start_ms >= requestedWindow.startMs &&
      event.candle.end_ms <= requestedWindow.endExclusiveMs
    ).map(event => event.candle!.start_ms));
    let count = 0;
    for (let start = Math.ceil(requestedWindow.startMs / 300_000) * 300_000;
         count < expectedM5 && closed.has(start); start += 300_000) count++;
    return count;
  }, [document.events, requestedWindow, expectedM5]);
  const loadPercent = expectedM5 === 0 ? 0 :
    sourceComplete && loadedM5 === expectedM5 ? 100 :
    Math.min(99, Math.floor(100 * loadedM5 / expectedM5));
  const loadTone = loadPercent < 50 ? "red" :
    loadPercent < 80 ? "orange" : loadPercent < 100 ? "yellow" : "green";
  const playbackComplete = !simulationGraphPending && !historyLoading && !runLoading &&
    !historyFailed && total > 0 && cursor >= total;
  const seekPoints = useMemo(() => {
    const result = [0];
    for (let i = 0; i < document.events.length; i++) {
      const closed = document.events[i];
      if (closed.kind !== "CANDLE_CLOSED") continue;
      let next = i + 1;
      while (next < document.events.length &&
             document.events[next].time_ms === closed.time_ms) next++;
      if (next > result[result.length - 1]) result.push(next);
      i = next - 1;
    }
    return result;
  }, [document.events]);
  const seekIndex = Math.max(0, seekPoints.indexOf(cursor));
  // Keep the seek rail proportional to the WHOLE requested UTC period,
  // not to whichever fraction the Scanner has verified so far.
  const seekMaximum = expectedM5 > 0 ? expectedM5 : Math.max(1, seekPoints.length - 1);
  const confirmedRunEnd = requestedWindow !== null && sourceComplete &&
    loadPercent === 100 && playbackComplete;
  const priorBreaks = useMemo(
    () => showTrendGeometry ? visiblePriorBreaks(document, shown.lastTimeMs) : [],
    [document, shown.lastTimeMs, showTrendGeometry],
  );
  const latestPriorBreak = priorBreaks.at(-1);
  const publishedGeometry = useMemo(
    () => showTrendGeometry ? visibleGeometry(document, shown.lastTimeMs) : [],
    [document, shown.lastTimeMs, showTrendGeometry],
  );
  const earlyGeometry = useMemo(
    () => showTrendGeometry ? visibleEarlyGeometry(document, shown.lastTimeMs) : [],
    [document, shown.lastTimeMs, showTrendGeometry],
  );
  const earlyMain = earlyGeometry.find(line => line.kind === "MAIN_1H");
  const earlyBlueCount = earlyGeometry.filter(line => line.kind === "REFERENCE_5M").length;
  const activeMain = publishedGeometry.find(line => line.kind === "MAIN_1H");
  const latestPrior = useMemo(
    () => showTrendGeometry ? visiblePriorLevels(document, shown.lastTimeMs).at(-1) : undefined,
    [document, shown.lastTimeMs, showTrendGeometry],
  );
  const oppositeMainConfirmed = latestPriorBreak !== undefined &&
    activeMain?.side === latestPriorBreak.new_side &&
    activeMain.available_at_ms >= latestPriorBreak.confirmed_at_ms;
  const priorAlreadyBroken = latestPrior !== undefined && priorBreaks.some(event =>
    event.previous_side === latestPrior.side &&
    event.prior_at_ms === latestPrior.at_ms &&
    event.prior_price === latestPrior.price &&
    event.trend_version === latestPrior.trend_version
  );
  const observedTouches = useMemo(() =>
    showTrendGeometry ? visibleObservations(document, shown.lastTimeMs) : [],
    [document, shown.lastTimeMs, showTrendGeometry]);
  const blueRiskPreviews = useMemo(
    () => showTrendGeometry ? visibleH017BlueRiskPreviews(document, shown.lastTimeMs) : [],
    [document, shown.lastTimeMs, showTrendGeometry],
  );
  const dmiCrossings = useMemo(
    () => visibleDmi(document, shown.candles.length).flatMap(point => point.crossings ?? []),
    [document, shown.candles.length],
  );
  const retrospectiveStudy = useMemo(
    () => showTrendGeometry ? studyH017BlueCandidates(document) : [],
    [document, showTrendGeometry]);
  const visibleStudy = useMemo(
    () => visibleH017CandidateStudy(retrospectiveStudy, shown.lastTimeMs),
    [retrospectiveStudy, shown.lastTimeMs],
  );
  const cohorts = (withCross: boolean) => visibleStudy.filter(row =>
    row.crossings_at_open !== null && (row.crossings_at_open.length > 0) === withCross);
  const countTouch = (rows: typeof visibleStudy, kind: typeof visibleStudy[number]["first_touch"]) =>
    rows.filter(row => row.first_touch === kind).length;
  const fileInput = useRef<HTMLInputElement>(null);
  const paperFileInput = useRef<HTMLInputElement>(null);

  const onSimulationStart = useCallback((request: WedgeRunRequest) => {
    // A new ticker/date must never inherit old candles or demonstration fills.
    bundledRequest.current?.abort(); bundledRequest.current = null;
    historyRequest.current?.abort(); historyRequest.current = null;
    setHistoryLoading(false);
    setSourceComplete(false);
    setRequestedWindow(validateInclusiveWindow(request.start_utc, request.end_utc_inclusive));
    setPlaying(false); setCursor(0);
    setError(null); setHistoryFailed(false);
    setDrawings([]); setSelectedDrawing(null); setDrawingTool("crosshair");
    setFileLabel(formatRunCoordinates(request.symbol, request.start_utc, request.end_utc_inclusive));
    setSimulationGraphPending(true);
    setRunLoading(false);
  }, []);

  const onHistoryPreparation = useCallback((ticker: string, start: string, end: string) => {
    bundledRequest.current?.abort(); bundledRequest.current = null;
    historyRequest.current?.abort(); historyRequest.current = null;
    setHistoryLoading(false);
    setSourceComplete(false);
    setRequestedWindow(validateInclusiveWindow(start, end));
    setPlaying(false); setCursor(0); setError(null); setHistoryFailed(false);
    setDrawings([]); setSelectedDrawing(null); setDrawingTool("crosshair");
    setFileLabel(formatRunCoordinates(ticker, start, end));
    setSimulationGraphPending(true);
    setRunLoading(false);
  }, []);

  const onSimulationAppend = useCallback((runId: string, events: ReplayEvent[]) => {
    setDocument(previous => previous.simulation_run_id === runId
      ? { ...previous, events: [...previous.events, ...events] }
      : previous);
  }, []);
  const onSimulationFailed = useCallback(() => {
    setSourceComplete(false);
    setPlaying(false);
    setSimulationGraphPending(true);
    setCursor(0);
  }, []);
  const onSimulationComplete = useCallback(() => setSourceComplete(true), []);
  const onSimulationReady = useCallback((replay: ReplayDocument) => {
    if (replay.mode !== "STRATEGY" || replay.demo || !replay.symbol) {
      throw new Error("Новый прогон не содержит проверенной истории");
    }
    setSymbol(replay.symbol);
    setDocument(replay);
    setCursor(0); setTimeframe("5m");
    // The owner-selected ticker and date range stay visible in Source.
    setSimulationGraphPending(false);
    setPlaying(false); // Apply prepares in background; owner controls playback.
  }, []);

  function syncImportedMarketSelection(parsed: ReplayDocument) {
    if (parsed.symbol) {
      setSymbol(parsed.symbol);
    }
  }

  // The audited GRASSUSDT archive is optional and read ONLY from loopback.
  // Source check is strict: no private/PAPER runs and no silent fallback on
  // invalid bundled data. Missing bundle (204) retains the standalone demo.
  useEffect(() => {
    const controller = new AbortController();
    bundledRequest.current = controller;
    void (async () => {
      try {
        const response = await fetch("/local-replay/bundled", {
          method: "GET", cache: "no-store", signal: controller.signal,
        });
        if (response.status === 204) return;
        if (!response.ok) throw new Error("Локальная история недоступна");
        const raw = await response.text();
        if (raw.length > 24 * 1024 * 1024) throw new Error("Архив больше 24 МБ");
        const parsed = parseReplayDocument(JSON.parse(raw) as unknown);
        if (parsed.mode !== "MARKET_ONLY" ||
            parsed.market_data_source !== "BYBIT_OFFICIAL_PUBLIC_TRADES_DERIVED_5M") {
          throw new Error("Неверный тип публичного архива");
        }
        if (controller.signal.aborted) return;
        setDocument(parsed);
        setRequestedWindow(null);
        setSourceComplete(true);
        setSimulationGraphPending(false);
        syncImportedMarketSelection(parsed);
        setPlaying(false); setCursor(0);
        setFileLabel("Проверенный публичный архив · GRASSUSDT");
        setError(null);
      } catch (e) {
        if (!controller.signal.aborted) {
          setError("Не удалось загрузить встроенный архив: " +
            (e instanceof Error ? e.message : "ошибка JSON"));
        }
      } finally {
        if (bundledRequest.current === controller) bundledRequest.current = null;
      }
    })();
    return () => {
      controller.abort();
      if (bundledRequest.current === controller) bundledRequest.current = null;
    };
  }, []);

  // Keep the requested candle cadence independent of network packet arrivals.
  // A batch may contain many verified bars, but each timer tick reveals ONE M5.
  // A stalled Scanner frontier costs no playback time: never catch up in a burst.
  const availableEvents = useRef(document.events);
  availableEvents.current = document.events;
  useEffect(() => {
    if (!playing) return;
    const timer = window.setInterval(() => {
      setCursor(current => nextClosedCandleCursor(availableEvents.current, current));
    }, Math.max(16, 1000 / rate));
    return () => window.clearInterval(timer);
  }, [playing, rate]);

  useEffect(() => {
    // Do not stop when playback reaches the still-growing verified frontier.
    if (cursor >= total && !runLoading && !historyLoading) setPlaying(false);
  }, [cursor, total, runLoading, historyLoading]);

  async function loadFile(file?: File) {
    if (!file) return;
    bundledRequest.current?.abort(); bundledRequest.current = null;
    historyRequest.current?.abort();
    historyRequest.current = null;
    setHistoryLoading(false);
    setCancelNativeId(id => id + 1);
    setPlaying(false);
    try {
      if (file.size > 24 * 1024 * 1024) throw new Error("Файл больше 24 МБ");
      const data: unknown = JSON.parse(await file.text());
      const parsed = parseReplayDocument(data);
      setDocument(parsed);
      setRequestedWindow(null);
      setSourceComplete(true);
      setSimulationGraphPending(false); setHistoryFailed(false);
      // Manual import also replaces the market selection, never leave stale
      // BTC/date controls beside an imported GRASSUSDT archive.
      if (parsed.mode === "MARKET_ONLY") syncImportedMarketSelection(parsed);
      setDrawings([]); setSelectedDrawing(null); setDrawingTool("crosshair");
      setCursor(0);
      setFileLabel(file.name);
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Не удалось прочитать файл");
    } finally {
      if (fileInput.current) fileInput.current.value = "";
    }
  }

  async function loadPaperFacts(file?: File) {
    if (!file) return;
    setPlaying(false);
    setPaperFacts(null); // Invalid replacement must not leave previous PAPER marks displayed.
    try {
      if (file.size > 4 * 1024 * 1024)
        throw new Error("JSON PAPER больше 4 МБ");
      const raw = await file.text();
      const imported = parsePaperEpisodeFacts(JSON.parse(raw) as unknown);
      // Import is an explicit owner file action and never calls VPS.
      const saved = await fetch("/local-replay/paper-episode/import", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Local-Paper-Import": "explicit-file" },
        body: raw,
      });
      if (!saved.ok) throw new Error(saved.status === 409
        ? "Локальная запись этого ID отличается: автоматическая перезапись запрещена"
        : "Локальное сохранение фактов сделки не подтвердилось");
      const receipt: unknown = await saved.json();
      if (!receipt || typeof receipt !== "object" ||
          (receipt as Record<string, unknown>).stored_locally !== true ||
          (receipt as Record<string, unknown>).trade_episode_id !== imported.trade_episode_id)
        throw new Error("Не совпало подтверждение локального импорта");
      setLocalEpisodeMessage("Сделка сохранена локально.");
      setPaperFacts(imported);
      setError(null);
      // Instant inspection only when the selected, independently verified
      // public M5 archive already covers every fact. Otherwise do not
      // substitute a candle, download private history or invent a chart.
      if (matchPaperFactsToMarket(imported, document).status === "MATCHED") {
        setCursor(document.events.length);
      } else {
        // A single closed episode may be only one entry in a longer Robot
        // signal campaign with STOP/reentries. Never auto-load a truncated
        // single-episode window as the complete trade replay.
        setLocalEpisodeMessage("Сделка сохранена. Для свечей вставьте её ID и нажмите «Применить». " +
          "Полная цепочка повторных входов ещё не подтверждена.");

      }
    } catch (e) {
      setError(e instanceof Error ? e.message : "Не удалось прочитать факты PAPER");
    } finally {
      if (paperFileInput.current) paperFileInput.current.value = "";
    }
  }

  async function lookupLocalEpisode(episodeId: string): Promise<void> {
    const lookup = ++episodeLookupSequence.current;
    // A new exact ID supersedes the old local market request, not its stored facts.
    historyRequest.current?.abort();
    historyRequest.current = null;
    setHistoryLoading(false);
    setPlaying(false);
    setPaperFacts(null);
    setLocalEpisodeMessage("");
    setError(null);
    try {
      const response = await fetch("/local-replay/paper-episode?trade_episode_id=" +
        encodeURIComponent(episodeId), { method: "GET", cache: "no-store" });
      if (lookup !== episodeLookupSequence.current) return;
      if (response.status === 404) {
        setError("Сделка " + episodeId + " отсутствует в локальной базе Симулятора. " +
          "Нужна синхронизация фактов сделок с VPS (либо импорт проверенного JSON).");
        return;
      }
      if (!response.ok) throw new Error("Локальная база не смогла подтвердить эту сделку");
      const parsed = parsePaperEpisodeFacts(await response.json() as unknown);
      if (lookup !== episodeLookupSequence.current) return;
      if (parsed.trade_episode_id !== episodeId)
        throw new Error("ID локальной записи не совпадает с запросом");
      setPaperFacts(parsed);
      setLocalEpisodeMessage("Сделка найдена локально.");
      // PUBLIC market history is fetched locally, never embedded in the PAPER
      // payload or loaded from a VPS candle archive. No Scanner/Robot runs.
      // Same source-bound and M5-closed period as the visible episode controls.
      // The archive may predate the Robot entry by more than one hour.
      const window = verifiedEpisodeHistoryWindow(parsed, Date.now());
      const { startMs, endExclusive, episodeEndExclusive } = window;
      if (endExclusive < episodeEndExclusive) {
        setError("Последняя свеча M5 со временем закрытия сделки ещё не закрылась. " +
          "Повторите загрузку после её закрытия; факты PAPER сохранены локально.");
        return;
      }
      if (endExclusive - startMs > 7 * 86_400_000 || endExclusive <= startMs) {
        setError("Исполнения загружены, но публичный интервал превышает 7 суток. " +
          "Выберите проверенную историю вручную; исходная цепочка Robot не реконструирована.");
        return;
      }
      if (window.originalAnchorsOutsideWindow) {
        setLocalEpisodeMessage("Сделка найдена, но исходные опоры старше предела публичной истории в 7 суток. " +
          "Исполнения сохраняются; исходные линии вне доступного периода не восстанавливаются.");
      }
      const utc = (ms: number) => new Date(ms).toISOString().slice(0, 16);
      await loadLocalHistory(parsed.symbol, utc(startMs), utc(endExclusive - 60_000), []);
    } catch (error) {
      if (lookup === episodeLookupSequence.current)
        setError(error instanceof Error ? error.message : "Не удалось найти локальную сделку");
    }
  }

  // Windows can reuse an existing browser tab: changing only #locator does
  // not remount React. Honor each exact ID without polling, reload or new transport.
  // No PAPER payload or arbitrary URL is ever accepted in the fragment.
  useEffect(() => {
    const onLocator = () => {
      const match = /^#locator=(te_[a-f0-9]{24})$/.exec(window.location.hash);
      if (match) void lookupLocalEpisode(match[1]);
    };
    window.addEventListener("hashchange", onLocator);
    onLocator();
    return () => {
      window.removeEventListener("hashchange", onLocator);
      episodeLookupSequence.current++;
    };
  }, []);

  async function loadLocalHistory(selectedSymbol: string, selectedStart: string, selectedEnd: string,
    choices: readonly string[]) {
    bundledRequest.current?.abort(); bundledRequest.current = null;
    historyRequest.current?.abort();
    const controller = new AbortController();
    historyRequest.current = controller;
    setHistoryLoading(true);
    setSourceComplete(false);
    setPlaying(false);
    setError(null); setHistoryFailed(false);
    let timeout: ReturnType<typeof setTimeout> | null = null;
    const armTimeout = (ms: number) => {
      if (timeout !== null) clearTimeout(timeout);
      timeout = setTimeout(() => controller.abort("Local M5 stalled"), ms);
    };
    try {
      const window = validateInclusiveWindow(selectedStart, selectedEnd);
      // Public data are M5: only completely enclosed, CLOSED five-minute bars
      // are displayed. Minutes outside M5 boundaries are not fabricated.
      const five = 300_000;
      const startMs = Math.ceil(window.startMs / five) * five;
      const endMs = Math.floor(window.endExclusiveMs / five) * five;
      if (endMs <= startMs || endMs - startMs > 7 * 86_400_000) {
        throw new Error("Публичная история M5: нужен хотя бы один полный интервал 5м, максимум 7 дней.");
      }
      const utcMinute = (ms: number) => new Date(ms).toISOString().slice(0, 16);
      const query = new URLSearchParams({
        symbol: selectedSymbol.trim().toUpperCase(),
        start: utcMinute(startMs), end: utcMinute(endMs),
      });
      const native = choices.filter(item =>
        item === "WEDGE_FALLING" || item === "WEDGE_RISING" || item === "IKIGAI_BOX");
      // Native pattern study supports at most one M5 day. Never mislabel a
      // multi-day MARKET_ONLY document as strategy-observation evidence.
      if (native.length > 0 && endMs - startMs <= 86_400_000)
        query.set("strategies", native.join(","));
      // Only the loopback Python viewer implements this research-only GET.
      // Never call /api: Vite's /api proxy belongs to the main PAPER backend.
      // Native M5 research is expensive. Reuse the same original observer
      // via NDJSON, advancing only after each closed bar's Scanner decision.
      // A public M5 observation is NEVER a virtual Robot fill or a trade.
      if (native.length && endMs - startMs <= 86_400_000) {
        let first = true;
        armTimeout(90_000);
        await streamPublicM5(query, controller.signal, imported => {
          if (historyRequest.current !== controller) return;
          armTimeout(120_000); // Bounded inactivity, not total study time.
          if (first) {
            first = false;
            setSimulationGraphPending(false);
            setDrawings([]); setSelectedDrawing(null); setDrawingTool("crosshair");
            setCursor(0);
            setFileLabel("Bybit · подтверждённые M5 · без сделок · Scanner исследует");
          }
          setDocument(imported);
        });
        if (first) throw new Error("Scanner не подтвердил ни одной закрытой M5");
        if (historyRequest.current === controller) {
          setSourceComplete(true);
          setFileLabel("Bybit · подтверждённые M5 · без сделок · Scanner завершил");
        }
      } else {
        armTimeout(90_000);
        const response = await fetch("/local-replay/history?" + query.toString(), {
          method: "GET", cache: "no-store", signal: controller.signal,
        });
        if (!response.ok) {
          if (response.status === 502)
            throw new Error("Публичный Bybit M5 недоступен (HTTP 502); ни свечи, ни сделки не выдуманы.");
          const reason = (await response.text()).slice(0, 260).trim();
          throw new Error(`Ошибка публичной истории HTTP ${response.status}: ${reason || "нет данных"}`);
        }
        const imported = parseReplayDocument(await response.json() as unknown);
        if (imported.mode !== "MARKET_ONLY")
          throw new Error("История не соответствует режиму MARKET_ONLY");
        if (historyRequest.current !== controller) return;
        setDocument(imported);
        setSourceComplete(true);
        setSimulationGraphPending(false);
        setDrawings([]); setSelectedDrawing(null); setDrawingTool("crosshair");
        setCursor(0);
        setFileLabel("Bybit · подтверждённые M5 · без сделок" +
          (native.length > 0 ? " · без исследования паттернов" : ""));
      }
    } catch (e) {
      if (historyRequest.current !== controller) return;
      setHistoryFailed(true);
      setSourceComplete(false);
      setPlaying(false);
      setError(controller.signal.aborted
        ? "Поток M5 не подтвердил следующую свечу в установленный срок. Уже проверенные свечи остаются частичным результатом."
        : e instanceof Error ? e.message : "Не удалось загрузить историю");
    } finally {
      if (timeout !== null) clearTimeout(timeout);
      if (historyRequest.current === controller) {
        setHistoryLoading(false);
        historyRequest.current = null;
      }
    }
  }

  async function requestDesktopUpdate(): Promise<void> {
    if (desktopUpdate !== "idle" && desktopUpdate !== "blocked") return;
    if (!window.confirm("Проверить и установить обновление локальной Машины времени? Данные прогона на диске сохраняются.")) return;
    setDesktopUpdate("checking");
    try {
      const response = await fetch("/local-replay/desktop-update", {
        method: "POST", headers: {
          "Content-Type": "application/json",
          "X-Local-Desktop-Update": "explicit-click",
        }, body: "{}",
      });
      if (response.status !== 202) {
        setDesktopUpdate("blocked");
        return;
      }
      let attempts = 0;
      const observe = async (): Promise<void> => {
        if (attempts++ > 120) {
          setDesktopUpdate("blocked");
          return;
        }
        try {
          const status = await fetch("/local-replay/desktop-update/status", { cache: "no-store" });
          if (status.ok) {
            const data: { status?: string } = await status.json();
            if (data.status === "blocked") { setDesktopUpdate("blocked"); return; }
            if (data.status === "restarting") {
              setDesktopUpdate("restarting");
            }
          }
        } catch { /* Existing server may be restarting after verified staging. */ }
        window.setTimeout(() => void observe(), 2000);
      };
      await observe();
    } catch {
      setDesktopUpdate("blocked");
    }
  }

  async function confirmOneTimePairing() {
    if (pairBusy || !/^[A-Z2-7]{24}$/.test(pairCodeInput)) return;
    setPairBusy(true);
    setPairMessage("");
    try {
      const response = await fetch("/local-replay/pair-claim", {
        method: "POST", cache: "no-store",
        headers: { "Content-Type": "application/json",
                   "X-Local-Pair-Code": "explicit-click" },
        body: JSON.stringify({ device_id: pairDevice, code: pairCodeInput }),
      });
      const result = await response.json() as { configuration_saved?: unknown };
      if (!response.ok || result.configuration_saved !== true) throw new Error("pair-not-confirmed");
      setPairCodeInput("");
      setPairMessage("Настройки подключения сохранены. Проверка доставки — при открытии сделки из Статистики.");
    } catch {
      setPairMessage("Сопряжение не подтверждено. Получите новый одноразовый код в Telegram.");
    } finally {
      setPairBusy(false);
    }
  }

  return (
    <main className="replay-shell">
      <header className="replay-header">
        <div>
          <div className="replay-title">
            <h1>Машина времени</h1>
            <span className="replay-build-version" title={desktopSha ?? "Идентификатор сборки недоступен"}
              aria-label={desktopSha ? `Версия ${desktopSha}` : "Версия не определена"}>
              {desktopSha ? `v${desktopSha.slice(0, 8)}` : "версия не определена"}
            </span>
          </div>
        </div>
        <div className="replay-desktop-update">
          <button type="button" disabled={desktopUpdate === "checking" || desktopUpdate === "restarting"}
            onClick={() => void requestDesktopUpdate()}>Обновление</button>
          {desktopUpdate === "checking" && <span role="status">Проверка релиза…</span>}
          {desktopUpdate === "blocked" && <span role="status">Обновление заблокировано; данные сохранены</span>}
          {desktopUpdate === "restarting" && <span role="status">Обновление установлено; перезапустите страницу после открытия новой версии</span>}
        </div>
      </header>

      {/\bWindows\b/i.test(navigator.userAgent) && (
        <details className="replay-device-pairing">
          <summary>Связать ПК с Telegram</summary>
          <label>Устройство
            <select aria-label="Устройство для сопряжения" value={pairDevice}
              onChange={e => setPairDevice(e.target.value as "owner-pc" | "owner-laptop")}>
              <option value="owner-pc">ПК</option>
              <option value="owner-laptop">Ноутбук</option>
            </select>
          </label>
          <label>Одноразовый код из Статистики Telegram
            <input aria-label="Одноразовый код из Telegram"
              autoComplete="off" spellCheck={false} maxLength={24}
              value={pairCodeInput}
              onChange={e => setPairCodeInput(e.target.value.trim().toUpperCase())} />
          </label>
          <button type="button" onClick={() => void confirmOneTimePairing()}
            disabled={pairBusy || !/^[A-Z2-7]{24}$/.test(pairCodeInput)}>
            {pairBusy ? "Проверяю…" : "Подключить"}
          </button>
          {pairMessage && <p role="status">{pairMessage}</p>}
        </details>
      )}

      <RunSetupPanel symbol={symbol} episode={episodeDefaults} onHistoryPreparation={onHistoryPreparation}
        onPasteSymbol={onPasteSymbol} onSimulationStart={onSimulationStart}
        onSimulationReady={onSimulationReady} onSimulationAppend={onSimulationAppend}
        onSimulationComplete={onSimulationComplete}
        onSimulationFailed={onSimulationFailed} onSimulationBusy={setRunLoading}
        cancelNativeId={cancelNativeId}
        showReport={!simulationGraphPending && !runLoading && !historyLoading && !historyFailed && cursor >= total}
        onPublicHistoryRequest={(ticker, from, to, choices) => void loadLocalHistory(ticker, from, to, choices)}
        publicHistoryLoading={historyLoading}
        onStrategySelectionChange={setSelectedStrategies}
        onEpisodeLookup={lookupLocalEpisode} />
      <section className="replay-controls" aria-label="Управление воспроизведением">
        <label className="replay-file">
          Загрузить JSON прогона
          <input ref={fileInput} type="file" accept=".json,application/json" disabled={runLoading}
            onChange={(e) => void loadFile(e.target.files?.[0])} />
        </label>
        <label className="replay-file">
          Импорт JSON сделки PAPER
          <input ref={paperFileInput} aria-label="Импорт JSON сделки PAPER"
            type="file" accept=".json,application/json" disabled={runLoading}
            onChange={(e) => void loadPaperFacts(e.target.files?.[0])} />
        </label>
        {paperFacts && <button type="button" onClick={() => setPaperFacts(null)}>
          Убрать факты PAPER
        </button>}
        <button type="button" onClick={() => {
          bundledRequest.current?.abort(); bundledRequest.current = null;
          historyRequest.current?.abort(); historyRequest.current = null;
          setHistoryLoading(false); setHistoryFailed(false);
          setCancelNativeId(id => id + 1);
          setPlaying(false); setCursor(0); setError(null);
          setDocument(syntheticReplay()); setSimulationGraphPending(false);
          setRequestedWindow(null); setSourceComplete(true);
          setFileLabel("Синтетический пример");
          setDrawings([]); setSelectedDrawing(null); setDrawingTool("crosshair");
        }}>Пример</button>
        <button type="button" aria-label="Скачать журнал SIMULATION JSON"
          disabled={simulationGraphPending} onClick={() => {
          const report = simulationActionJournal(document);
          const blob = new Blob([JSON.stringify(report, null, 2) + "\n"], { type: "application/json" });
          const url = URL.createObjectURL(blob);
          const anchor = window.document.createElement("a");
          anchor.href = url;
          anchor.download = "simulation-actions.json";
          window.document.body.appendChild(anchor);
          anchor.click();
          anchor.remove();
          // Browser owns this temporary object URL; no trade/network request.
          window.setTimeout(() => URL.revokeObjectURL(url), 0);
        }}>Журнал JSON ({simulationGraphPending ? 0 : simulationActionJournal(document).actions.length})</button>

      </section>

      {localEpisodeMessage && <p role="status" className="replay-note">{localEpisodeMessage}</p>}
      {error && <p role="alert" className="replay-error">{error}</p>}
      {paperFacts && <div className="replay-note" role="status" aria-label="PAPER факты сделки">
        <strong>{paperFacts.symbol} · {paperFacts.side}</strong>
        {" · "}{paperFacts.execution_allocations.length} исполнения
        {" · "}PnL: <strong>{displayPaperPnl(paperFacts.pnl_usdt)} USDT</strong>
        {" · "}{paperOverlay.status === "MATCHED" ? "Свечи M5 сопоставлены"
          : historyLoading ? "Загрузка свечей M5…" : "Нужны свечи M5"}
        <details>
          <summary>Подробности и ограничения</summary>
          <p>
        PAPER · {paperFacts.symbol} · {paperFacts.trade_episode_id}
        {" · "}{paperFacts.execution_allocations.length} фактических исполнений
        {" · "}{paperOverlay.status === "MATCHED"
          ? "Треугольники на закрытых свечах · цена оригинального исполнения"
          : paperOverlay.reason}
        {" · "}Gross PnL: {paperFacts.realized_price_pnl_usdt} USDT
        {" · "}Комиссии всего: {paperFacts.known_execution_fees_usdt} USDT
        {" · "}Net PnL: {paperFacts.pnl_usdt} USDT
        {" · "}Комиссии по исполнениям: {paperFacts.execution_allocations.slice(0, 8).map(item =>
          `${item.allocation_role} (${item.order_side}): ${item.allocated_fee} USDT`).join("; ")}
        {paperFacts.execution_allocations.length > 8
          ? `; ещё ${paperFacts.execution_allocations.length - 8} исполнений в исходном JSON` : ""}
        {" · "}{paperCampaignVisible.exitReason
          ? "Причина закрытия: " + paperCampaignVisible.exitReason + " (точное исполнение защиты)."
          : paperFacts.campaign_context
            ? "Причина закрытия будет показана при воспроизведении соответствующего исполнения."
            : "CLOSE не доказывает STOP или TAKE: причина закрытия не подтверждена."}
        {paperCampaignVisible.exitReason && paperFacts.campaign_context &&
          (" · Состояние на момент выгрузки: " +
            (paperFacts.campaign_context.campaign_terminal_state === "PROVEN"
              ? "завершённость кампании подтверждена"
              : "завершённость кампании не доказана") +
            ". Остальные попытки не воспроизводятся в этой сделке; история решений Robot не предоставлена.")}
        {" · "}JSON без криптографической подписи; не виртуальные сделки и не решения Robot.
        {paperFacts.box_plan_geometry && (paperFacts.box_plan_geometry.original_geometry
          ? " · Fibonacci: проверенный оригинал Telegram; P1–P4 — сохранённый план Box, не исполнения"
          : " · Fibonacci из проверенных A/B, P1–P4 — сохранённый план Box (не архив Telegram, не фактические исполнения). Если уровни противоречат анкерам, сетка не рисуется")}
        {paperSetupContext && (
          paperSetupContext.status !== "EXACT_D2_LINK"
            ? " · D2: нет подтверждённой связи с исходным setup" +
              (paperFacts?.candidate_geometry
                ? (shown.lastTimeMs !== null && shown.lastTimeMs >= paperFacts.candidate_geometry.geometry.sent_at_ms
                  ? " · лиловая пунктирная: архив исходного кандидата (без журнала решений D2)"
                  : " · архивная геометрия появится после времени исходного сигнала")
                : "")
            : paperSetupVisible
              ? ` · D2: ${paperSetupContext.setup.pattern} · ${paperSetupContext.setup.timeframe} · версия ${paperSetupContext.setup.strategy_version}` +
                (paperSetupContext.geometry_status !== "ORIGINAL_ARCHIVE_HASH_VERIFIED"
                  ? " · исходная геометрия не экспортирована"
                  : shown.lastTimeMs !== null &&
                    shown.lastTimeMs >= paperSetupContext.original_geometry!.sent_at_ms
                    ? " · лиловая пунктирная: архивная исходная геометрия (только наблюдение, неподписанный JSON)"
                    : " · архивная геометрия появится после времени исходного сигнала")
              : " · D2: исходный setup появится после его подтверждённого времени на графике"
        )}
      </p>
        </details>
      </div>}
      <section className="replay-meta" aria-label="Состояние симулятора">
        <div><span>Источник</span><strong>{paperFacts && document.mode === "MARKET_ONLY"
          ? fileLabel.replace("без сделок", "без виртуальных сделок") : fileLabel}</strong></div>
        <div><span>Время рынка</span><strong>{simulationGraphPending ? "До начала прогона" :
          shown.lastTimeMs === null ? "До первого события" :
          new Date(shown.lastTimeMs).toLocaleString("ru-RU", { timeZone: "UTC" }) + " UTC"}</strong></div>
        <div><span>Свечи / виртуальные входы / выходы</span>
          <strong>{simulationGraphPending ? "0 / 0 / 0" :
            `${shown.candles.length} / ${shown.fills.length} / ${shown.exits.length}`}</strong></div>
        {paperFacts && <div aria-label="Фактические исполнения PAPER"><span>Исполнения PAPER · входы / выходы</span>
          <strong>{paperOverlay.status !== "MATCHED" ? "Ожидание свечей M5" :
            simulationGraphPending ? "0 / 0" : `${paperCounts.entries} / ${paperCounts.exits}`}</strong></div>}
      </section>
      {!simulationGraphPending && <>
      <div className="replay-progress" role="progressbar" aria-valuemin={0} aria-valuemax={100}
        aria-valuenow={progress} aria-label="Прогресс воспроизведения">
        <div style={{ width: progress + "%" }} />
      </div>
      {document.mode === "MARKET_ONLY" && <p className="replay-note" role="status" aria-label="Статус выбранных стратегий">
        {paperFacts ? "РЕАЛЬНЫЕ СВЕЧИ BYBIT · БЕЗ ВИРТУАЛЬНЫХ СДЕЛОК:" : "РЕАЛЬНЫЕ СВЕЧИ BYBIT · БЕЗ СДЕЛОК:"}
        {" "}{document.market_data_source === "BYBIT_OFFICIAL_PUBLIC_TRADES_DERIVED_5M"
          ? "исторические сделки из официального публичного архива, агрегированные в закрытые 5m OHLCV"
          : "публичные свечи API Bybit"}
        {" "}{showTrendGeometry
          ? "Трендовые H1/M5 выбраны: жёлтые H1 и синие M5 — исследовательская геометрия, не торговые сигналы."
          : "Трендовые H1/M5 выключены: их линии и приор скрыты."}
        {" "}{document.scanner_research
          ? `Оригинальные локальные детекторы M5 проверены: ${document.scanner_observations?.filter(o => o.strategy.startsWith("WEDGE_")).length ?? 0} клиньев и ${document.scanner_observations?.filter(o => o.strategy === "IKIGAI_BOX").length ?? 0} Ikigai Box (включая отфильтрованные кандидаты). Наблюдения доступны в журнале по мере закрытия свечей; Robot здесь не торгует.`
          : showSelectedWedges
            ? "Клинья выбраны, но оригинальный Scanner ещё не запускался."
            : "Клинья не выбраны и в публичном M5-просмотре не искались."}
      </p>}
      {document.mode === "MARKET_ONLY" && document.scanner_research && <p
        className="replay-note" role="status" aria-label="Результат Scanner M5">
        Локальный Scanner по закрытым M5 · найдено и раскрыто к текущему моменту:
        {" "}{scannerObservations.length} из {document.scanner_observations?.length ?? 0}.
        {scannerObservations.length === 0
          ? " Пока нет подтверждённых наблюдений исходных детекторов."
          : " Подробности обнаружений и отказов доступны в журнале событий."}
        {" "}Исследовательский режим, без Robot/PnL и исполнения.
      </p>}
      <details className="replay-diagnostics">
        <summary>Диагностика</summary>
        <label><input type="checkbox" checked={showDebug} onChange={(e) => setShowDebug(e.target.checked)} /> Показать опорные маркеры</label>
      {document.mode === "MARKET_ONLY" && showTrendGeometry && cursor > 0 && <p className="replay-geometry-note"
        role="status" aria-label="Статус трендовой геометрии">
        {publishedGeometry.length
          ? "Геометрия: полная подтверждённая часовая пара 1–3 / 2–4; ранние синие M5-линии сохраняются в истории."
          : earlyMain
            ? `Геометрия: показана предварительная жёлтая H1 по трём подтверждённым экстремумам; полной пары 1–3 / 2–4 ещё нет. Ранних синих M5: ${earlyBlueCount}.`
            : "Геометрия: пока нет ни подтверждённой полной H1-пары, ни ранней линии по трём закрытым экстремумам."}
        {document.geometry_warmup_hours
          ? ` Предыстория для экстремумов: ${document.geometry_warmup_hours} ч.`
          : ""}
        {` Касаний 1–3: ${observedTouches.filter(item => item.kind === "MAIN_1H_TOUCH").length}; движений от линии: ${observedTouches.filter(item => item.kind === "MAIN_1H_REACTION").length}. Метки — наблюдения, не входы.`}
      </p>}
      {latestPriorBreak && <p className="replay-geometry-note"
        role="status" aria-label="Подтверждение слома приора H1">
        Слом приора H1: последняя часовая свеча закрылась за фиолетовым уровнем
        {" "}{latestPriorBreak.prior_price}, следующая открылась за ним.
        {" "}Новое направление: {latestPriorBreak.new_side === "BULL" ? "восходящее" : "нисходящее"}.
        {" "}{oppositeMainConfirmed
          ? "Противоположная жёлтая H1-линия подтверждена и отображается."
          : earlyMain?.side === latestPriorBreak.new_side
            ? "Предварительная противоположная жёлтая H1-линия показана по трём подтверждённым экстремумам; полной пары ещё нет."
            : "Противоположная жёлтая H1-линия ещё не подтверждена: ожидаются геометрические якоря."}
      </p>}
      {latestPrior && <p className="replay-geometry-note"
        role="status" aria-label="Приор H1">
        {priorAlreadyBroken ? "Исторический (сломанный) фиолетовый приор H1: " : "Фиолетовый приор H1: "}
        {latestPrior.price}
        {" · "}{latestPrior.side === "BULL" ? "LOW" : "HIGH"}
        {" · "}{priorAlreadyBroken
          ? "уровень уже сломан, остаётся только в истории."
          : "уровень второго подтверждённого касания трендовой."}{" "}Не торговый сигнал.
      </p>}
      {document.mode === "MARKET_ONLY" && showTrendGeometry && document.h017_blue_risk_previews && cursor > 0 &&
        <p className="replay-geometry-note" role="status" aria-label="H-017 риск синей M5">
          Синяя M5: открытий за линией {blueRiskPreviews.length}, из них риск ≥1:1 — {blueRiskPreviews.filter(x => x.risk_status === "RISK_PASS").length}. Квадраты — исследовательские оценки по депозиту 200 USDT, не сделки.
        </p>}
      {document.mode === "MARKET_ONLY" && showTrendGeometry && document.h017_blue_risk_previews && cursor > 0 &&
        <p className="replay-geometry-note" role="status" aria-label="H-017 сравнение DMI и исходов">
          H-017 · независимые сценарии касания фиксированных уровней для {visibleStudy.length} кандидатов ≥1R:
          {" "}цель раньше стопа {countTouch(visibleStudy, "TARGET_FIRST")},
          {" "}стоп раньше цели {countTouch(visibleStudy, "STOP_FIRST")},
          {" "}оба в одной M5 {countTouch(visibleStudy, "BOTH_SAME_M5")},
          {" "}ещё не определено {countTouch(visibleStudy, "UNRESOLVED")}.
          {" "}Пересечения DMI на последней ЗАКРЫТОЙ M5 до открытия:
          {" "}≥1 ({cohorts(true).length}): цель {countTouch(cohorts(true), "TARGET_FIRST")}, стоп {countTouch(cohorts(true), "STOP_FIRST")};
          {" "}0 ({cohorts(false).length}): цель {countTouch(cohorts(false), "TARGET_FIRST")}, стоп {countTouch(cohorts(false), "STOP_FIRST")};
          {" "}нет полного ADX/данных {visibleStudy.filter(row => row.crossings_at_open === null).length}.
          {" "}Без исполнения, без PnL; совпадение цели и стопа в одной свече не разрешается догадкой.
        </p>}
      {document.mode === "MARKET_ONLY" &&
        document.dmi_5m?.points.some(point => point.crossings !== undefined) && cursor > 0 &&
        <p className="replay-geometry-note" role="status" aria-label="Пересечения ADX/DMI">
          ADX/DMI · пересечений на закрытых M5: {dmiCrossings.length}.
          {dmiCrossings.length > 0 && ` Последнее: ${dmiCrossings.slice(-1)[0].side === "PLUS" ? "+DI" : "−DI"} ${dmiCrossings.slice(-1)[0].direction === "UP" ? "↑" : "↓"} ${dmiCrossings.slice(-1)[0].comparator === "OPPOSITE_DI" ? "противоположная DI" : dmiCrossings.slice(-1)[0].comparator === "ADX" ? "ADX" : "уровень 20"}.`}
          {" "}Пересечения — дополнительные аргументы, не входы и не обязательный фильтр.
        </p>}
      </details>
      {document.demo && <p className="replay-note">
        ДЕМО: синтетические свечи и условные события, не реальные сигналы стратегии и не результат Bybit.
      </p>}
      </>}
      <div className="replay-grid">
        <section className="replay-chart-panel">
          <div className="replay-timeframe-switch" role="group" aria-label="Таймфрейм графика">
            <strong className="replay-chart-symbol" aria-label="Тикер графика">
              {document.symbol?.replace(/USDT$/, "") || "—"}
            </strong>
            <button type="button" disabled title="Нет проверенной минутной истории в потоке графика">M1</button>
            <button type="button" disabled title="Нет исходной ленты сделок для 15-секундного графика">15с</button>
            <button type="button" aria-pressed={timeframe === "5m"}
              onClick={() => setTimeframe("5m")}>M5</button>
            <button type="button" aria-pressed={timeframe === "1h"}
              onClick={() => setTimeframe("1h")}>H1</button>
            <div className="replay-playback-controls" role="group" aria-label="Управление воспроизведением">
        <button type="button" className="replay-player-button" title="В начало"
          aria-label="В начало" disabled={simulationGraphPending}
          onClick={() => { setPlaying(false); setCursor(0); }}>
          <PlayerIcon name="beginning" />
        </button>
        <button type="button" className="replay-player-button"
          title={playbackComplete ? "Прогон завершён" : playing ? "Пауза" : "Пуск"}
          aria-label={playbackComplete ? "Прогон завершён" : playing ? "Пауза" : "Пуск"}
          disabled={simulationGraphPending || playbackComplete || (historyFailed && cursor >= total)}
          onClick={() => setPlaying(s => !s)}>
          <PlayerIcon name={playing ? "pause" : "play"} />
        </button>
        <button type="button" className="replay-player-button" title="Шаг назад"
          aria-label="Шаг назад" onClick={() => {
            setPlaying(false);
            setCursor(seekPoints[Math.max(0, seekIndex - 1)]);
          }} disabled={simulationGraphPending || shown.candles.length === 0}><PlayerIcon name="backward" /></button>
        <button type="button" className="replay-player-button" title="Шаг вперёд"
          aria-label="Шаг вперёд" onClick={() => {
            setPlaying(false);
            setCursor((current) => nextClosedCandleCursor(document.events, current));
          }} disabled={simulationGraphPending || cursor >= total}><PlayerIcon name="forward" /></button>
        <div className="replay-seek-progress">
          <input className="replay-seek" type="range" min={0} max={seekMaximum}
                  step={1} value={simulationGraphPending ? 0 : Math.min(seekIndex, seekMaximum)}
                  disabled={simulationGraphPending} aria-label="Перемотка воспроизведения"
                  onChange={e => {
                    setPlaying(false);
                    // A seek beyond the verified frontier must not invent candles.
                    const safe = Math.min(Number(e.target.value), seekPoints.length - 1);
                    setCursor(seekPoints[Math.max(0, safe)]);
                  }} />
          {requestedWindow && expectedM5 > 0 && (
            <span role="status" aria-label="Загрузка прогона"
              className="replay-load-status" data-tone={loadTone}>
              Прогон загружен на {loadPercent}%
            </span>
          )}
        </div>
        <label className="replay-rate">Скорость {rate} свечей/с
          <input type="range" min="1" max="60" value={rate} onChange={(e) => setRate(Number(e.target.value))} />
        </label>
            </div>
          </div>
          <div className="replay-drawing-tools" role="group" aria-label="Инструменты рисования">
            {drawingTools("replay").map(({ tool, label, icon }) => (
              <button type="button" key={tool} title={label} aria-label={label}
                aria-pressed={drawingTool === tool}
                onClick={() => { setDrawingTool(tool); setSelectedDrawing(null); }}>
                <DrawingToolIcon tool={icon} className="replay-tool-icon" />
              </button>
            ))}
            <button type="button" disabled={drawings.length === 0}
              onClick={() => {
                setPlaying(false);
                setDrawings(current => current.slice(0, -1));
                setSelectedDrawing(null);
              }} title="Отменить последнюю фигуру" aria-label="Отменить последнюю фигуру">
              <DrawingToolIcon tool="undo" className="replay-tool-icon" />
            </button>
            <button type="button" disabled={!selectedDrawing}
              onClick={() => {
                setDrawings(current => current.filter(d => d.id !== selectedDrawing));
                setSelectedDrawing(null);
              }} title="Удалить выбранное" aria-label="Удалить выбранное"><DrawingToolIcon tool="delete" className="replay-tool-icon" /></button>
            <span className="replay-drawing-count" aria-live="polite">Ручных линий: {drawings.length}</span>
          </div>
          {simulationGraphPending
            ? <div className="replay-chart-pending" aria-label="Пустой график до запуска">
                {runLoading ? `Проверяю первые M1: ${runWaitingSeconds} с. Затем свечи появятся постепенно.` :
                  "График нового прогона появится после нажатия ▶"}
              </div>
            : <ReplayChart document={document} cursor={cursor} paperOverlay={paperOverlay}
                paperFacts={paperFacts}
                showTrendGeometry={showTrendGeometry}
                showDebug={showDebug} timeframe={timeframe}
                drawings={drawings} selectedId={selectedDrawing} drawingTool={drawingTool}
                onDrawingsChange={setDrawings} onSelectDrawing={setSelectedDrawing}
                onDrawingGesture={() => setPlaying(false)} />}
        </section>
        <aside className="replay-events" aria-label="Журнал событий">
          <h2>Журнал событий</h2>
          <div className="replay-events-list" aria-live="off">
            {document.mode === "MARKET_ONLY" && document.scanner_research &&
              scannerObservations.map((item: PublicScannerObservation) => (
              <div className="replay-events-item" key={item.strategy + item.signal_id}>
                <strong>{item.pattern === "Ikigai Box"
                  ? "Ikigai Box" : item.pattern === "Falling Wedge" ? "Нисходящий клин" : "Восходящий клин"}</strong>
                <span>{new Date(item.available_at_ms).toLocaleTimeString("ru-RU", { timeZone: "UTC" })} UTC
                  {" · "}{item.status === "FILTER_APPROVED" ? "фильтр принят"
                    : item.status === "FILTER_REJECTED" ? "фильтр отказал" : "структура подтверждена"}
                  {" · "}{item.reason}
                </span>
              </div>))}
            {journal.length === 0 && document.mode !== "MARKET_ONLY" &&
              <p>Ожидаю события Scanner и Robot</p>}
            {paperTimeline.length > 0 && (
              <section aria-label="Хронология PAPER и D2" className="replay-d2-observations">
                <strong>Фактические исполнения PAPER, наблюдения D2 и геометрии · не полный журнал команд Robot</strong>
                {paperTimeline.map(item => {
                  const target = paperEvidenceCursor(document, paperOverlay, cursor, item.timeMs,
                    "executionId" in item && typeof item.executionId === "string" ? item.executionId : undefined);
                  return (
                    <div className="replay-events-item replay-evidence-event" key={item.id}>
                      <time>{evidenceTimestampUtc(item.timeMs)}</time>
                      <strong>{item.category}</strong>
                      <span>{item.summary}</span>
                      <span>{item.details}</span>
                      <span>{item.provenance}</span>
                      <button type="button" disabled={target === null || historyLoading || runLoading}
                        onClick={() => {
                          if (target === null) return;
                          setPlaying(false);
                          setTimeframe("5m");
                          setCursor(target);
                        }}>
                        К событию на M5
                      </button>
                    </div>
                  );
                })}
              </section>
            )}
            {journal.map(item => <div className="replay-events-item" key={item.sequence}>
              <time>{new Date(item.time).toLocaleString("ru-RU", {
                timeZone: "UTC", day: "2-digit", month: "2-digit",
                hour: "2-digit", minute: "2-digit",
              })} UTC</time>
              <span>{item.message}</span>
            </div>)}
            {confirmedRunEnd && requestedWindow && (
              <div className="replay-events-item replay-run-complete" role="status"
                aria-label="Завершение прогона">
                Прогон завершён · {shown.candles.length} свечей · {formatRunDuration(requestedWindow.minutes)}
              </div>
            )}
          </div>
        </aside>
      </div>
      <footer className="replay-footer">
        {simulationGraphPending ? "Ожидаю ▶ Пуск / проверенную историю нового прогона." :
          runLoading ? `${cursor} из ${total} подтверждённых событий · Scanner/Robot продолжают расчёт.` :
          `${cursor} из ${total} событий. Вход на следующем открытии не раскрывает будущую свечу.`}
        Только публичные GET-запросы к истории Bybit; без приватных API, торговли и записи в PAPER.
      </footer>
    </main>
  );
}
