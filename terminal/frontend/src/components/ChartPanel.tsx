import {
  CandlestickSeries,
  ColorType,
  CrosshairMode,
  createChart,
  type IChartApi,
  type IPriceLine,
  type ISeriesApi,
  LineStyle,
  type LogicalRange,
  type Time,
  type UTCTimestamp,
} from "lightweight-charts";
import { type ReactNode, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import {
  type DrawingCoordinates,
  DrawingOverlay,
} from "../chart/DrawingOverlay";
import { DrawingToolbar } from "../chart/DrawingToolbar";
import { DrawingClearConfirmation } from "../chart/DrawingClearConfirmation";
import {
  DrawingHistory,
  clearDrawingHistory,
  originalEditableDrawings,
  type DrawingObject,
  type DrawingTool,
  deserializeDrawings,
  serializeDrawings,
} from "../chart/drawingModel";
import { chartAxisTarget } from "../chart/axisHitTest";
import {
  activateTouchCrosshair,
  CROSSHAIR_HOLD_MS,
  moveTouchCrosshair,
  releaseTouchCrosshair,
  type TouchCrosshairState,
} from "../chart/crosshairInteraction";
import {
  DEFAULT_RIGHT_OFFSET_BARS,
  liveRightOffset,
  replaceSeriesDataPreservingViewport,
} from "../chart/followLatest";
import {
  beginDirectionalPinch,
  advanceDirectionalPinch,
  type DirectionalPinchState,
  scaleRangeAroundAnchor,
  translateLogicalRangeByPixels,
  translatePriceRangeByPixels,
} from "../chart/gestureMath";
import { chartPriceFormat, historicalChartPriceFormat } from "../chart/priceFormat";
import { editorMoscowCrosshairTime, editorMoscowTickMark } from "../chart/editorMoscowTime";
import { candleCloseStatus } from "../chart/candleCloseStatus";
import { createFrameBatcher } from "../chart/frameBatcher";
import type { Candle } from "../contracts/marketData";
import {
  visibleRobotTradeMarkers, tradeTrianglePoints, tradeMarkerPaint, type RobotTradeMarker,
} from "../chart/robotTradeMarkers";
import { serializeReviewDrawings, EDITOR_REVIEW_PATTERNS, buildEditorGeometryReview, buildGeometryReviewDraft, isEditorReviewPattern, recoverCachedEditorDraft, geometryReviewErrorMessage, type GeometryReviewDraft } from "../geometryFeedback/geometryReviewDraft";
import { initialSourceGeometryRange } from "../geometryFeedback/signalChartBridge";
import { OWNER_CHART_PATTERNS_V3, buildOwnerChartDraftV3, buildOwnerSignalDraft, type OwnerChartDraftV3, type OwnerChartPatternV3, type OwnerChartMovement, type OwnerWedgeSubtype, type OwnerSignalDraft } from "../geometryFeedback/ownerSignalDraft";
import type { MarketSide, PaperLimitOrder } from "../contracts/trading";
import type { LimitDraft } from "../orders/limitDraft";
import { normalizedLimitDraftPrice } from "../orders/limitDraft";
import { PendingLimitLine } from "../chart/PendingLimitLine";
import { StopLine } from "../chart/StopLine";
import type { StopDraft } from "../orders/stopDraft";
import {
  cancelVisibleLimitCandidates,
  confirmVisibleLimitCandidates,
  useActiveLimitEdit,
} from "../chart/activeLimitEdit";
import { TradingControlButton } from "../interactions/useTradingControlActivation";
import { normalizeLimitDraftPrice } from "../orders/limitDraft";

// Stable empty input: the viewport effect depends on referenceDrawings and
// updates renderTick. A fresh default array on every render would loop.
const EMPTY_REFERENCE_DRAWINGS: readonly DrawingObject[] = [];
const PRICE_SCALE_WIDTH_FALLBACK = 64,
  TIME_SCALE_HEIGHT = 30,
  BASE_TIME = 1_700_000_000;
const candleTime = (c: Candle, i: number): UTCTimestamp => {
  const parsed = Date.parse(c.time);
  return (
    Number.isFinite(parsed) ? Math.floor(parsed / 1000) : BASE_TIME + i * 300
  ) as UTCTimestamp;
};
type Series = ISeriesApi<"Candlestick", Time>;
type Gesture =
  | {
      type: "pinch";
      ids: [number, number];
      pinch: DirectionalPinchState;
      logical: number;
      price: number;
      xRange: LogicalRange;
      priceRange: { from: number; to: number };
    }
  | {
      type: "axis-y" | "axis-x";
      id: number;
      startX: number;
      startY: number;
      xRange: LogicalRange;
      priceRange: { from: number; to: number };
    }
  | {
      type: "plot-pan";
      id: number;
      startX: number;
      startY: number;
      xRange: LogicalRange;
      priceRange: { from: number; to: number };
    }
  | null;

export function ChartPanel({
  candles: baseCandles,
  tickSize,
  symbol = "BTCUSDT",
  timeframe = "5m",
  activeLimitOrders = [],
  pendingLimitDraft = null,
  pendingLimitDrafts,
  liveLimitDrafts = false,
  pendingLimitVolumeValid = { Buy: true, Sell: true },
  onPendingLimitSelect,
  onPendingLimitDismiss,
  onPendingLimitDismissAll,
  onPendingLimitPriceChange,
  onPendingLimitConfirm,
  fastLimitActive = false,
  onFastLimitPriceSelect,
  onActiveLimitAmend,
  onActiveLimitCancel,
  authoritativeStopPrice = null,
  stopDraft = null,
  onStopDraftPriceChange,
  onStopConfirm,
  onStopCancelDraft,
  onStopEdit,
  onStopDelete,
  authoritativeTakePrice = null,
  takeDraft = null,
  onTakeDraftPriceChange,
  onTakeConfirm,
  onTakeCancelDraft,
  onTakeEdit,
  onTakeDelete,
  averageEntryPrice = null,
  workspaceControls,
  positionFooter,
  readOnly = false,
  protectionReadOnly = readOnly,
  limitReadOnly = readOnly,
  limitEditAuthorityKey,
  robotTradeMarkers = [],
  mainTradeMarkers = [],
  editorTradeMarkers = [],
  mainHistoryStatus,
  editorMode = false,
  referenceDrawings = EMPTY_REFERENCE_DRAWINGS,
  editableSeedDrawings = [],
  signalIdentity = null,
  originalPattern = null,
  originalMirrorOriginLabel = null,
  originalMirrorRoleLabel = null,
  snapshotRevision = null,
  barsSha256 = null,
  savedReviewId = null,
  savedReviewLabel = null,
  savedCorrectedPattern = null,
  savedReviewNote = null,
  onSaveGeometryReview,
  onSubmitOwnerSignal,
  retrospectiveContext = null,
  onExtendEditorHistory,
  onLoadPrecedingHistory,
  onEditorNavigate,
  onShowCurrentEditorChart,
  ownerChartMode = false,
  onSubmitOwnerChart,
}: {
  candles: readonly Candle[];
  tickSize: number | null;
  symbol?: string;
  timeframe?: string;
  activeLimitOrders?: readonly PaperLimitOrder[];
  pendingLimitDraft?: LimitDraft | null;
  pendingLimitDrafts?: readonly LimitDraft[];
  liveLimitDrafts?: boolean;
  pendingLimitVolumeValid?: Readonly<Record<MarketSide, boolean>>;
  onPendingLimitSelect?: (draftId: string) => void;
  onPendingLimitDismiss?: (draftId: string) => void;
  onPendingLimitDismissAll?: () => void;
  onPendingLimitPriceChange?: (price: string, draftId?: string) => void;
  onPendingLimitConfirm?: (draftId?: string) => void | Promise<void>;
  fastLimitActive?: boolean;
  onFastLimitPriceSelect?: (price: string) => void;
  onActiveLimitAmend?: (orderId: string, price: string) => Promise<void>;
  onActiveLimitCancel?: (orderId: string) => Promise<unknown>;
  authoritativeStopPrice?: string | null;
  stopDraft?: StopDraft | null;
  onStopDraftPriceChange?: (price: string) => void;
  onStopConfirm?: () => void | Promise<void>;
  onStopCancelDraft?: () => void;
  onStopEdit?: () => void;
  onStopDelete?: () => void | Promise<void>;
  authoritativeTakePrice?: string | null;
  takeDraft?: StopDraft | null;
  onTakeDraftPriceChange?: (price: string) => void;
  onTakeConfirm?: () => void | Promise<void>;
  onTakeCancelDraft?: () => void;
  onTakeEdit?: () => void;
  onTakeDelete?: () => void | Promise<void>;
  averageEntryPrice?: string | null;
  workspaceControls?: ReactNode;
  positionFooter?: ReactNode;
  /** Robot observation: no active order or protection interactions. */
  readOnly?: boolean;
  /** Display verified protection without enabling edits or changing the chart mode. */
  protectionReadOnly?: boolean;
  /** Observe confirmed limits without permitting chart order interactions. */
  limitReadOnly?: boolean;
  limitEditAuthorityKey?: string | null;
  /** Confirmed Telegram card TradeMarkers. Never projected for manual/Editor. */
  robotTradeMarkers?: readonly RobotTradeMarker[];
  /** Account-scoped MAIN factual executions; display does not grant trading rights. */
  mainTradeMarkers?: readonly RobotTradeMarker[];
  /** Exact historical PAPER executions, supplied only for the loaded Editor signal. */
  editorTradeMarkers?: readonly RobotTradeMarker[];
  mainHistoryStatus?: "loading" | "ready" | "stale" | "unavailable";
  editorMode?: boolean;
  /** Read-only source geometry; only supplied from a verified signal snapshot. */
  referenceDrawings?: readonly DrawingObject[];
  editableSeedDrawings?: readonly DrawingObject[];
  signalIdentity?: string | null;
  originalPattern?: string | null;
  originalMirrorOriginLabel?: string | null;
  originalMirrorRoleLabel?: string | null;
  snapshotRevision?: string | null;
  barsSha256?: string | null;
  savedReviewId?: string | null;
  savedReviewLabel?: GeometryReviewDraft["label"] | null;
  savedCorrectedPattern?: GeometryReviewDraft["corrected_pattern"] | "Double Top/Bottom" | null;
  savedReviewNote?: string | null;
  onSaveGeometryReview?: (review: GeometryReviewDraft & { note: string; idempotency_key: string }) =>
    Promise<{ reviewId: string; label: GeometryReviewDraft["label"] }>;
  onSubmitOwnerSignal?: (proposal: OwnerSignalDraft) => Promise<{ proposalId: string; decision: string; reason: string }>;
  retrospectiveContext?: { asOfMs: number; barsSha256: string } | null;
  onExtendEditorHistory?: (precedingCount?: number) => Promise<void>;
  onLoadPrecedingHistory?: (beforeMs?: number, fromMs?: number) => Promise<{ fromMs: number; barsSha256: string; candles: Candle[] }>;
  onEditorNavigate?: (mode: "TERMINAL" | "AUTOPILOT") => void;
  onShowCurrentEditorChart?: () => void;
  ownerChartMode?: boolean;
  onSubmitOwnerChart?: (proposal: OwnerChartDraftV3) => Promise<{ proposalId: string; decision: string; reason: string }>;
}) {
  const [candleClockMs, setCandleClockMs] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setCandleClockMs(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, []);
  const hostRef = useRef<HTMLDivElement>(null),
    chartRef = useRef<IChartApi | null>(null),
    seriesRef = useRef<Series | null>(null);
  const averageEntryLineRef = useRef<IPriceLine | null>(null);
  const averageEntryLineSymbolRef = useRef<string | null>(null);
  const pointers = useRef(new Map<number, { x: number; y: number }>()),
    gesture = useRef<Gesture>(null);
  const touchCrosshair = useRef<{
    state: TouchCrosshairState;
    pointerId: number | null;
    last: { x: number; y: number } | null;
    timer: ReturnType<typeof setTimeout> | null;
  }>({ state: { mode: "IDLE" }, pointerId: null, last: null, timer: null });
  const followLatestRef = useRef(true);
  const initialSourceFrameApplied = useRef(false);
  const previousEditorBars = useRef<number | null>(null);
  const previousPrecedingCount = useRef(0);
  const panBatcherRef = useRef<ReturnType<typeof createFrameBatcher> | null>(null);
  const [renderTick, setRenderTick] = useState(0),
    [tool, setTool] = useState<DrawingTool>(ownerChartMode ? "crosshair" : "select"),
    [magnet, setMagnet] = useState(editorMode),
    [selectedId, setSelectedId] = useState<string | null>(null),
    [clearConfirmationOpen, setClearConfirmationOpen] = useState(false),
    [confirmAllPendingOpen, setConfirmAllPendingOpen] = useState(false),
    [dismissAllPendingOpen, setDismissAllPendingOpen] = useState(false);
  const [newSignalMode, setNewSignalMode] = useState(ownerChartMode);
  // A separate expanded view for owner proposals, not a rewrite of the
  // original review's candle indices, persisted evidence or drawing history.
  const [preceding, setPreceding] = useState<{ fromMs: number; barsSha256: string; candles: Candle[] } | null>(null);
  const precedingCount = newSignalMode ? preceding?.candles.length ?? 0 : 0;
  const candles = useMemo(() => newSignalMode && preceding
    ? [...preceding.candles, ...baseCandles] : baseCandles,
    [newSignalMode, preceding, baseCandles]);
  const historicalPriceCandles = tickSize === null && (editorMode || readOnly) ? candles : null;
  const displayPriceFormat = useMemo(() => tickSize !== null ? chartPriceFormat(tickSize)
    : historicalPriceCandles ? historicalChartPriceFormat(historicalPriceCandles) : null,
    [tickSize, historicalPriceCandles]);
  const [precedingStatus, setPrecedingStatus] = useState("");
  const expandedDraftKey = editorMode && signalIdentity && snapshotRevision && barsSha256
    ? JSON.stringify(["bybitscanner:expanded-owner-draft:v1", symbol, timeframe, signalIdentity,
        snapshotRevision, barsSha256, retrospectiveContext?.asOfMs ?? null,
        retrospectiveContext?.barsSha256 ?? null])
    : null;
  const legacyStorageKey = `bybitscanner:${newSignalMode ? "new-signal-drawings" : editorMode ? "editor-drawings" : "drawings"}:v1:${symbol}:${timeframe}${editorMode && signalIdentity ? `:${signalIdentity}${savedReviewId && !newSignalMode ? `:review-${savedReviewId}` : ""}` : ""}${editorMode && retrospectiveContext ? `:review-asof-${retrospectiveContext.asOfMs}` : ""}${newSignalMode && preceding ? `:preceding-${preceding.fromMs}-${preceding.barsSha256}` : ""}`;
  const storageKey = editorMode && !newSignalMode && referenceDrawings.some((line) => line.reviewOnlySecondAnchor)
    ? `${legacyStorageKey}:two-anchor-review` : legacyStorageKey;
  const historyRef = useRef(
    new DrawingHistory(
      (() => {
        // For a server-confirmed review, the verified frozen source and
        // reviewed rays are authoritative. Local drafts from an earlier session
        // must never override those immutable UTC anchors.
        // Unsaved initial Editor work and ordinary trading drawings retain
        // their existing local draft recovery behavior.
        if (!(editorMode && signalIdentity && savedReviewId)) {
          // Browser storage can throw SecurityError or QuotaExceededError
          // (private mode, managed devices, storage disabled). Optional local
          // drafts cannot prevent an authenticated frozen Editor opening.
          try {
            const stored = globalThis.localStorage?.getItem(storageKey) ??
              (storageKey !== legacyStorageKey ? globalThis.localStorage?.getItem(legacyStorageKey) : null);
            if (stored !== null && stored !== undefined) {
              const recovered = deserializeDrawings(stored);
              // Keep legacy drafts in their original key; only migrate a
              // verified equivalent horizontal ray into the new review key.
              if (!editorMode || !signalIdentity) return recovered;
              const valid = recoverCachedEditorDraft(recovered, referenceDrawings, candles);
              if (valid) return valid;
            }
          } catch {
            // Fall back to immutable Scanner/review seed; never refit live bars.
          }
        }
        return editableSeedDrawings.map((drawing) => ({
          ...drawing,
          anchors: drawing.anchors.map((anchor) => ({ ...anchor })),
          style: { ...drawing.style },
        }));
      })(),
    ),
  );
  const correctionHistoryRef = useRef(historyRef.current);
  const proposalHistoryRef = useRef(new DrawingHistory([]));
  const [drawings, setDrawings] = useState<DrawingObject[]>(historyRef.current.current);
  const [proposalPattern, setProposalPattern] = useState<OwnerChartPatternV3 | "">(ownerChartMode ? "" : "Wedge");
  const [proposalDirection, setProposalDirection] = useState<OwnerChartMovement | "">("");
  const [proposalWedgeSubtype, setProposalWedgeSubtype] = useState<OwnerWedgeSubtype | "">("");
  const [proposalNote, setProposalNote] = useState("");
  const [proposalPending, setProposalPending] = useState(false);
  const [proposalStatus, setProposalStatus] = useState("");
  const [extensionPending, setExtensionPending] = useState(false);
  const [, setExtensionStatus] = useState("");
  const proposalToken = useRef<{ content: string; key: string } | null>(null);
  const [correctPattern, setCorrectPattern] = useState<string>(
    savedCorrectedPattern && isEditorReviewPattern(savedCorrectedPattern)
      ? savedCorrectedPattern : originalPattern ?? "",
  );
  // Persisted review text belongs to the same immutable review ID as the
  // restored editable rays. A fresh editor must not silently erase the note.
  const [reviewNote, setReviewNote] = useState(savedReviewNote ?? "");
  const [reviewPending, setReviewPending] = useState(false);
  const [reviewStatus, setReviewStatus] = useState("");
  const [lastSavedReviewLabel, setLastSavedReviewLabel] = useState(savedReviewLabel);
  const reviewEditSequence = useRef(0);
  const [reviewDirty, setReviewDirty] = useState(() =>
    Boolean(editorMode && signalIdentity && (
      drawings.length !== editableSeedDrawings.length ||
      drawings.some((drawing) => {
        const source = editableSeedDrawings.find((seed) => seed.id === drawing.id);
        return !source || JSON.stringify(drawing.anchors) !== JSON.stringify(source.anchors);
      })
    )),
  );
  const markReviewEdited = useCallback(() => {
    if (!editorMode || !signalIdentity) return;
    reviewEditSequence.current += 1;
    setReviewDirty(true);
    setReviewStatus("");
  }, [editorMode, signalIdentity]);
  const previousReviewAsOf = useRef(retrospectiveContext?.asOfMs ?? null);
  useEffect(() => {
    const current = retrospectiveContext?.asOfMs ?? null;
    const previous = previousReviewAsOf.current;
    previousReviewAsOf.current = current;
    if (previous !== current && current !== null && !newSignalMode) markReviewEdited();
  }, [retrospectiveContext?.asOfMs, newSignalMode, markReviewEdited]);
  const submitToken = useRef<{ content: string; key: string } | null>(null);
  const saveCorrection = async (reject = false) => {
    if (newSignalMode) return;
    if (!editorMode || !signalIdentity || !snapshotRevision || !barsSha256 || !onSaveGeometryReview || reviewPending || extensionPending) return;
    try {
      const identity = {
        signalId: signalIdentity, snapshotRevision, barsSha256,
        frozenCandles: candles,
        contextAsOfMs: retrospectiveContext?.asOfMs,
        contextBarsSha256: retrospectiveContext?.barsSha256,
      };
      let draft: GeometryReviewDraft;
      if (reject) {
        if (!referenceDrawings.length) throw new Error("Исходная геометрия недоступна");
        // Rejection labels the immutable Scanner signal, not the local drawing
        // draft. Neither an alternative pattern nor repaired lines are needed.
        draft = buildGeometryReviewDraft({ ...identity, label: "FALSE_POSITIVE", drawings: [] });
      } else {
        if (!correctPattern.trim()) throw new Error("Выберите правильный паттерн");
        const patternChanged = correctPattern !== (originalPattern ?? "");
        if (patternChanged && !isEditorReviewPattern(correctPattern))
          throw new Error("Неподдерживаемый правильный паттерн");
        const geometryChanged = referenceDrawings.some((reference) => {
          const editable = drawings.find((line) => line.id === `editable:${reference.id}`);
          return !editable || JSON.stringify(reference.anchors) !== JSON.stringify(editable.anchors);
        });
        const label: GeometryReviewDraft["label"] = geometryChanged ? "GEOMETRY_CORRECTED"
          : patternChanged ? "PATTERN_CORRECTED"
            : lastSavedReviewLabel === "FALSE_POSITIVE" || lastSavedReviewLabel === "UNCERTAIN"
              ? lastSavedReviewLabel : "CONFIRMED";
        draft = buildEditorGeometryReview({
          ...identity, label, correctedPattern: patternChanged
            ? correctPattern as GeometryReviewDraft["corrected_pattern"] : undefined,
          referenceDrawings, editableDrawings: drawings,
        });
      }
      const note = reviewNote.trim();
      const content = JSON.stringify({ ...draft, note });
      if (submitToken.current?.content !== content) {
        const key = globalThis.crypto?.randomUUID?.() ?? `geometry-review-${Date.now()}-${Math.random().toString(36).slice(2)}`;
        submitToken.current = { content, key };
      }
      const submittedSequence = reviewEditSequence.current;
      setReviewPending(true);
      setReviewStatus(reject ? "Сохранение браковки…" : "Сохранение исправления…");
      await onSaveGeometryReview({
        ...draft, note, idempotency_key: submitToken.current.key,
      });
      setLastSavedReviewLabel(draft.label);
      if (submittedSequence === reviewEditSequence.current) {
        setReviewDirty(false);
        setReviewStatus(draft.label === "CONFIRMED" || draft.label === "FALSE_POSITIVE" ? "" : "Исправление сохранено");
      } else {
        setReviewDirty(true);
        setReviewStatus("");
      }
    } catch (error) {
      setReviewStatus(`Не удалось сохранить: ${geometryReviewErrorMessage(error)}`);
    } finally {
      setReviewPending(false);
    }
  };
  const commit = useCallback((next: DrawingObject[]) => {
    const previous = historyRef.current.current;
    const updated = historyRef.current.commit(next);
    if (updated === previous) return;
    setDrawings(updated);
    if (!newSignalMode) markReviewEdited();
    else setProposalStatus("");
  }, [newSignalMode, markReviewEdited]);

  const restoreOriginalGeometry = () => {
    if (!editorMode || !signalIdentity || newSignalMode || !referenceDrawings.length ||
        reviewPending || proposalPending) return;
    // Changes only this local drawing history. Saving requires a separate,
    // explicit owner action via "Передать исправление".
    commit(originalEditableDrawings(referenceDrawings));
    setSelectedId(null);
  };

  const showFrozenHistory = () => {
    const chart = chartRef.current;
    const range = initialSourceGeometryRange(referenceDrawings, candles.length);
    if (!chart || !range) return;
    followLatestRef.current = false;
    chart.timeScale().setVisibleLogicalRange(range);
    chart.priceScale("right").setAutoScale(true);
  };

  const loadPrecedingHistory = async () => {
    if (!newSignalMode || !onLoadPrecedingHistory || extensionPending || reviewPending || proposalPending) return;
    if (selectedId && !drawings.some((drawing) => drawing.id === selectedId)) {
      setPrecedingStatus("Завершите текущую разметку перед загрузкой свечей");
      return;
    }
    setExtensionPending(true);
    setPrecedingStatus("Загружаются предшествующие свечи…");
    try {
      const next = await onLoadPrecedingHistory(preceding?.fromMs);
      const old = preceding?.candles ?? [];
      const added = next.candles.length - old.length;
      if (added <= 0 || next.candles.length + baseCandles.length > 2000 ||
          old.some((bar, i) => JSON.stringify(bar) !== JSON.stringify(next.candles[added + i])))
        throw new Error("Предшествующая история изменилась; разметка сохранена");
      setDrawings(proposalHistoryRef.current.prependCandles(added));
      setSelectedId(null);
      gesture.current = null;
      panBatcherRef.current?.cancel();
      setPreceding(next);
      setPrecedingStatus("Предшествующие свечи добавлены: " + added);
      setProposalStatus("");
    } catch (error) {
      setPrecedingStatus("Не удалось загрузить свечи: " + (error instanceof Error ? error.message : "ошибка"));
    } finally {
      setExtensionPending(false);
    }
  };

  const switchSignalDrawingMode = async () => {
    if (reviewPending || proposalPending || extensionPending) return;
    if (newSignalMode) {
      proposalHistoryRef.current = historyRef.current;
      historyRef.current = correctionHistoryRef.current;
      setDrawings(historyRef.current.current);
      setNewSignalMode(false);
      setTool("select");
    } else {
      correctionHistoryRef.current = historyRef.current;
      if (!preceding && expandedDraftKey && onLoadPrecedingHistory) {
        let saved: string | null = null;
        try { saved = globalThis.localStorage?.getItem(expandedDraftKey) ?? null; } catch { /* optional cache */ }
        if (saved !== null) {
          setExtensionPending(true);
          setPrecedingStatus("Восстанавливается расширенный черновик…");
          try {
            const cached = JSON.parse(saved);
            if (!cached || !Number.isSafeInteger(cached.fromMs) || cached.fromMs < 0 ||
                typeof cached.barsSha256 !== "string" || !/^[0-9a-f]{64}$/.test(cached.barsSha256) ||
                !Array.isArray(cached.drawings) || cached.drawings.length > 8 ||
                !OWNER_CHART_PATTERNS_V3.includes(cached.pattern) ||
                !["", "UP", "DOWN"].includes(cached.direction) ||
                !["", "SLOWDOWN", "CORRECTION"].includes(cached.wedgeSubtype) ||
                typeof cached.note !== "string" || cached.note.length > 1024)
              throw new Error("Некорректный сохранённый черновик");
            const verified = await onLoadPrecedingHistory(undefined, cached.fromMs);
            const expanded = [...verified.candles, ...baseCandles];
            if (verified.fromMs !== cached.fromMs || verified.barsSha256 !== cached.barsSha256 ||
                expanded.length > 2000 ||
                cached.drawings.some((line: DrawingObject) =>
                  !["ray", "trend", "horizontal", "horizontal-ray", "vertical", "fibonacci", "ruler", "rectangle"].includes(line.type) ||
                  line.locked !== false || line.hidden !== false ||
                  typeof line.style?.color !== "string" || !Number.isFinite(line.style?.lineWidth) ||
                  line.style.lineWidth <= 0))
              throw new Error("История черновика не подтверждена");
            serializeReviewDrawings(cached.drawings, expanded);
            proposalHistoryRef.current = new DrawingHistory(cached.drawings);
            setProposalPattern(cached.pattern);
            setProposalDirection(cached.direction);
            setProposalWedgeSubtype(cached.wedgeSubtype);
            setProposalNote(cached.note);
            setPreceding(verified);
            setPrecedingStatus("Расширенный черновик восстановлен");
          } catch (error) {
            setPrecedingStatus("Не удалось восстановить черновик: " + (error instanceof Error ? error.message : "ошибка"));
            return; // Keep cached work intact; no fallback to different candle indices.
          } finally {
            setExtensionPending(false);
          }
          // Do not load legacy base-window drawings after exact-window recovery.
          historyRef.current = proposalHistoryRef.current;
          setDrawings(historyRef.current.current);
          setNewSignalMode(true);
          setTool("crosshair");
          setSelectedId(null);
          setClearConfirmationOpen(false);
          return;
        }
      }
      // Restore the owner's separate new-signal draft only from this exact
      // source signal, never from the original Scanner correction cache.
      if (proposalHistoryRef.current.current.length === 0 && !preceding) {
        try {
          const key = `bybitscanner:new-signal-drawings:v1:${symbol}:${timeframe}:${signalIdentity}`;
          const cached = deserializeDrawings(globalThis.localStorage?.getItem(key) ?? null);
          if (cached.length <= 2 && cached.every((line) =>
            line.type === "ray" && line.anchors.length === 2 &&
            !line.hidden && typeof line.id === "string" &&
            line.anchors.every((anchor) =>
              Number.isInteger(anchor.logical) && anchor.logical >= 0 &&
              anchor.logical < candles.length &&
              Number.isFinite(anchor.price) && anchor.price > 0) &&
            typeof line.style?.color === "string" && Number.isFinite(line.style?.lineWidth)
          )) proposalHistoryRef.current = new DrawingHistory(cached);
        } catch {
          // Optional browser cache must never prevent opening the Editor.
        }
      }
      historyRef.current = proposalHistoryRef.current;
      setDrawings(historyRef.current.current);
      setNewSignalMode(true);
      setTool("crosshair");
      showFrozenHistory();
    }
    setSelectedId(null);
    setClearConfirmationOpen(false);
  };
  const submitOwnerProposal = async () => {
    if (!newSignalMode || proposalPending || reviewPending || extensionPending ||
        (onSubmitOwnerChart ? !proposalPattern || !proposalDirection || (proposalPattern === "Wedge" && !proposalWedgeSubtype)
          : !onSubmitOwnerSignal || !signalIdentity || !snapshotRevision || !barsSha256 || !proposalDirection || proposalPattern !== "Wedge"))
      return;
    try {
      const content = JSON.stringify({ drawings, proposalPattern, proposalDirection, proposalWedgeSubtype, proposalNote, retrospectiveContext, preceding: preceding ? { fromMs: preceding.fromMs, barsSha256: preceding.barsSha256 } : null });
      if (proposalToken.current?.content !== content) {
        proposalToken.current = {
          content,
          key: globalThis.crypto?.randomUUID?.() ??
            `owner-proposal-${Date.now()}-${Math.random().toString(36).slice(2)}`,
        };
      }
      setProposalPending(true);
      setProposalStatus("Сохранение сигнала…");
      const receipt = onSubmitOwnerChart
        ? await onSubmitOwnerChart!(buildOwnerChartDraftV3({
            symbol, timeframe, pattern: proposalPattern as OwnerChartPatternV3,
            formationMovement: proposalDirection as OwnerChartMovement,
            ...(proposalPattern === "Wedge" ? { wedgeSubtype: proposalWedgeSubtype as OwnerWedgeSubtype } : {}),
            drawings, frozenCandles: candles,
            note: proposalNote.trim(), idempotencyKey: proposalToken.current.key,
          }))
        : await onSubmitOwnerSignal!(buildOwnerSignalDraft({
            signalId: signalIdentity!, snapshotRevision: snapshotRevision!,
            barsSha256: barsSha256!, pattern: (proposalDirection === "UP" ? "Rising Wedge" : "Falling Wedge") as OwnerSignalDraft["pattern"],
            drawings, frozenCandles: candles,
            note: proposalNote.trim(), idempotencyKey: proposalToken.current.key,
            contextAsOfMs: retrospectiveContext?.asOfMs,
            contextBarsSha256: retrospectiveContext?.barsSha256,
            precedingContext: preceding,
          }));
      if (onSubmitOwnerChart) {
        setProposalStatus(
          `Пример ${receipt.proposalId.slice(0, 12)} сохранён в «Мои сигналы». ` +
          "Ручная геометрия требует проверки на истории. " +
          "Scanner не обучался автоматически; торговый кандидат не создан.",
        );
        return;
      }
      const reasons: Record<string, string> = {
        ray_anchor_not_confirmed_pivot: "опорная точка не подтверждена Scanner",
        ray_pair_not_generated: "пара точек не формирует допустимую линию",
        ray_pair_filtered: "линия отклонена действующим фильтром",
        pivot_evaluation_budget_exceeded: "слишком много пивотов для быстрой проверки",
        robot_pattern_unsupported: "Robot не поддерживает этот паттерн",
        trusted_scanner_strategy_snapshot_required:
          "нужна дополнительная проверка стратегии, входа и защиты",
      };
      setProposalStatus(
        `Новый сигнал ${receipt.proposalId.slice(0, 12)} сохранён. ` +
        `${receipt.decision === "REJECTED" ? "Предварительно отклонён" : "Предварительная геометрия проверена"}: ` +
        `${reasons[receipt.reason] ?? "оценка требует дополнительной проверки"}. ` +
        "Торговый кандидат не создан.",
      );
    } catch (error) {
      setProposalStatus(`Не удалось сохранить: ${error instanceof Error ? error.message : "неизвестная ошибка"}`);
    } finally {
      setProposalPending(false);
    }
  };
  const applyFollowLatest = useCallback((next: boolean) => {
    followLatestRef.current = next;
  }, []);
  useEffect(() => {
    try {
      globalThis.localStorage?.setItem(storageKey, serializeDrawings(drawings));
    } catch {
      // Persisted review delivery is server-owned; a failed optional browser
      // drawing cache must not crash the Editor or alter feedback authority.
    }
  }, [drawings, storageKey]);
  useEffect(() => {
    if (!newSignalMode || !preceding || !expandedDraftKey) return;
    try {
      globalThis.localStorage?.setItem(expandedDraftKey, JSON.stringify({
        fromMs: preceding.fromMs, barsSha256: preceding.barsSha256, drawings,
        pattern: proposalPattern, direction: proposalDirection, wedgeSubtype: proposalWedgeSubtype,
        note: proposalNote,
      }));
    } catch { /* optional cache; server archive is independent */ }
  }, [newSignalMode, preceding, expandedDraftKey, drawings, proposalPattern, proposalDirection,
      proposalWedgeSubtype, proposalNote]);
  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    const css = getComputedStyle(document.documentElement),
      token = (name: string, fallback: string) =>
        css.getPropertyValue(name).trim() || fallback;
    const chart = createChart(host, {
      autoSize: true,
      localization: { locale: "ru-RU", timeFormatter: editorMoscowCrosshairTime },
      layout: {
        background: {
          type: ColorType.Solid,
          color: token("--chart-bg", "#10151b"),
        },
        textColor: token("--chart-text", "#8996a3"),
        fontSize: 9,
        attributionLogo: false,
      },
      grid: {
        vertLines: { color: token("--chart-grid", "#202830") },
        horzLines: { color: token("--chart-grid", "#202830") },
      },
      crosshair: {
        mode: CrosshairMode.Normal,
        vertLine: {
          color: "#8996a3",
          width: 1,
          labelBackgroundColor: "#394653",
        },
        horzLine: {
          color: "#8996a3",
          width: 1,
          labelBackgroundColor: "#394653",
        },
      },
      rightPriceScale: {
        visible: true,
        borderColor: "#303b47",
        autoScale: true,
        minimumWidth: 0,
      },
      timeScale: {
        tickMarkFormatter: editorMoscowTickMark,
        visible: true,
        borderColor: "#303b47",
        timeVisible: true,
        rightOffset: !editorMode && !readOnly ? 0 : DEFAULT_RIGHT_OFFSET_BARS,
        fixRightEdge: false,
      },
      handleScroll: {
        mouseWheel: false,
        pressedMouseMove: false,
        horzTouchDrag: false,
        vertTouchDrag: false,
      },
      handleScale: {
        mouseWheel: false,
        pinch: false,
        axisPressedMouseMove: false,
        axisDoubleClickReset: false,
      },
    });
    const series = chart.addSeries(CandlestickSeries, {
      upColor: token("--chart-bull", "#3bc639"),
      downColor: token("--chart-bear", "#cd0000"),
      borderVisible: false,
      wickUpColor: token("--chart-bull", "#3bc639"),
      wickDownColor: token("--chart-bear", "#cd0000"),
    });
    chartRef.current = chart;
    seriesRef.current = series;
    panBatcherRef.current = createFrameBatcher(
      requestAnimationFrame,
      cancelAnimationFrame,
    );
    const listener = () => {
      setRenderTick((v) => v + 1);
    };
    const timeScale = chart.timeScale();
    const manualLiveChart = !editorMode && !readOnly;
    let resizeFrame: number | null = null;
    const onSizeChange = () => {
      if (!followLatestRef.current) return;
      if (resizeFrame !== null) cancelAnimationFrame(resizeFrame);
      resizeFrame = requestAnimationFrame(() => {
        resizeFrame = null;
        if (followLatestRef.current && timeScale.getVisibleLogicalRange()) {
          timeScale.scrollToPosition(liveRightOffset(timeScale.width(), timeScale.options().barSpacing), false);
        }
      });
    };
    timeScale.subscribeVisibleLogicalRangeChange(listener);
    if (manualLiveChart) timeScale.subscribeSizeChange(onSizeChange);
    return () => {
      if (manualLiveChart) timeScale.unsubscribeSizeChange(onSizeChange);
      if (resizeFrame !== null) cancelAnimationFrame(resizeFrame);
      timeScale.unsubscribeVisibleLogicalRangeChange(listener);
      chart.remove();
      panBatcherRef.current?.cancel();
      panBatcherRef.current = null;
      chartRef.current = null;
      seriesRef.current = null;
      averageEntryLineRef.current = null;
      averageEntryLineSymbolRef.current = null;
    };
  }, []);
  useEffect(() => {
    const series = seriesRef.current;
    const timeScale = chartRef.current?.timeScale();
    if (!series || !timeScale) return;
    replaceSeriesDataPreservingViewport(
      candles.map((c, i) => ({
        time: candleTime(c, i),
        open: c.open,
        high: c.high,
        low: c.low,
        close: c.close,
      })),
      followLatestRef.current,
      series,
      timeScale,
      !editorMode && !readOnly && followLatestRef.current
        ? liveRightOffset(timeScale.width(), timeScale.options().barSpacing)
        : DEFAULT_RIGHT_OFFSET_BARS,
    );
    const previousCount = previousEditorBars.current;
    previousEditorBars.current = candles.length;
    const prefixChanged = previousPrecedingCount.current !== precedingCount;
    previousPrecedingCount.current = precedingCount;
    if (editorMode && signalIdentity && (!initialSourceFrameApplied.current || prefixChanged)) {
      const sourceRange = initialSourceGeometryRange(referenceDrawings, candles.length);
      if (sourceRange) {
        timeScale.setVisibleLogicalRange(sourceRange);
        followLatestRef.current = false;
        initialSourceFrameApplied.current = true;
      }
    }
    // An explicit "Add later candles" action should reveal the newly closed
    // market context instead of silently leaving it far right off-screen.
    if (editorMode && !prefixChanged && previousCount !== null && candles.length > previousCount &&
        initialSourceFrameApplied.current) {
      const range = timeScale.getVisibleLogicalRange();
      const span = range ? Math.max(25, range.to - range.from) : 70;
      const to = candles.length + 6;
      timeScale.setVisibleLogicalRange({ from: to - span, to });
    }
    setRenderTick((v) => v + 1);
  }, [candles, editorMode, readOnly, signalIdentity, referenceDrawings, precedingCount]);
  useEffect(() => {
    if (displayPriceFormat) seriesRef.current?.applyOptions({ priceFormat: displayPriceFormat });
  }, [displayPriceFormat]);
  useEffect(() => {
    const series = seriesRef.current;
    if (!series) return;
    const price = Number(averageEntryPrice);
    const valid = averageEntryPrice !== null && Number.isFinite(price) && price > 0;
    if (
      averageEntryLineRef.current !== null &&
      (!valid || averageEntryLineSymbolRef.current !== symbol)
    ) {
      series.removePriceLine(averageEntryLineRef.current);
      averageEntryLineRef.current = null;
      averageEntryLineSymbolRef.current = null;
    }
    if (!valid) return;
    if (averageEntryLineRef.current === null) {
      averageEntryLineRef.current = series.createPriceLine({
        price,
        color: "#d7dce2",
        lineWidth: 1,
        lineStyle: LineStyle.Solid,
        lineVisible: true,
        axisLabelVisible: true,
        title: "AVG",
        axisLabelColor: "#707780",
        axisLabelTextColor: "#f1f3f5",
      });
      averageEntryLineSymbolRef.current = symbol;
      return;
    }
    averageEntryLineRef.current.applyOptions({ price });
  }, [averageEntryPrice, symbol]);
  const drawingPriceFormatter = useMemo(() => {
    return displayPriceFormat?.formatter ?? ((price: number) => price.toFixed(4));
  }, [displayPriceFormat]);
  const coordinates = useMemo<DrawingCoordinates>(() => {
    void renderTick;
    return {
      logicalToX: (v) =>
        chartRef.current?.timeScale().logicalToCoordinate(v as never) ?? null,
      xToLogical: (v) =>
        chartRef.current?.timeScale().coordinateToLogical(v) ?? null,
      priceToY: (v) => seriesRef.current?.priceToCoordinate(v) ?? null,
      yToPrice: (v) => seriesRef.current?.coordinateToPrice(v) ?? null,
    };
  }, [renderTick]);
  const visibleRobotMarkers = useMemo(
    () => visibleRobotTradeMarkers(
      editorMode ? editorTradeMarkers : readOnly ? robotTradeMarkers : mainTradeMarkers, candles, timeframe),
    [editorMode, readOnly, editorTradeMarkers, robotTradeMarkers, mainTradeMarkers, candles, timeframe],
  );
  const robotMarkerShapes = visibleRobotMarkers.flatMap((marker, index) => {
    const x = coordinates.logicalToX(marker.logical);
    const y = coordinates.priceToY(marker.price);
    if (x === null || y === null || !Number.isFinite(x) || !Number.isFinite(y))
      return [];
    const points = tradeTrianglePoints(x, y, marker.side);
    return [<polygon
      key={`${marker.logical}:${marker.price}:${marker.side}:${index}`}
      points={points} {...tradeMarkerPaint(marker.side, marker.filled)}
    />];
  });
  const relative = (event: { clientX: number; clientY: number }) => {
    const r = hostRef.current?.getBoundingClientRect();
    return r ? { x: event.clientX - r.left, y: event.clientY - r.top } : null;
  };
  const targetsPendingLimitLine = (target: EventTarget | null) =>
    target instanceof Element &&
    target.closest("[data-pending-limit-line], [data-active-limit-line], [data-protection-line], [data-chart-control]") !== null;
  const clearCrosshairTimer = () => {
    if (touchCrosshair.current.timer) {
      clearTimeout(touchCrosshair.current.timer);
      touchCrosshair.current.timer = null;
    }
  };
  const updateCrosshair = (point: { x: number; y: number }) => {
    const chart = chartRef.current;
    const series = seriesRef.current;
    if (!chart || !series) return;
    const logical = chart.timeScale().coordinateToLogical(point.x);
    const price = series.coordinateToPrice(point.y);
    const index = logical === null
      ? -1
      : Math.max(0, Math.min(candles.length - 1, Math.round(logical)));
    if (price !== null && candles[index]) {
      chart.setCrosshairPosition(
        price,
        candleTime(candles[index], index),
        series,
      );
    }
  };
  useEffect(() => () => clearCrosshairTimer(), []);
  const beginPinch = () => {
    const chart = chartRef.current,
      series = seriesRef.current,
      values = [...pointers.current.entries()];
    if (!chart || !series || values.length !== 2) return;
    const [[id1, a], [id2, b]] = values,
      xRange = chart.timeScale().getVisibleLogicalRange(),
      priceRange = chart.priceScale("right").getVisibleRange(),
      logical = chart.timeScale().coordinateToLogical((a.x + b.x) / 2),
      price = series.coordinateToPrice((a.y + b.y) / 2);
    if (xRange && priceRange && logical !== null && price !== null)
      gesture.current = {
        type: "pinch",
        ids: [id1, id2],
        pinch: beginDirectionalPinch(b.x - a.x, b.y - a.y),
        logical,
        price,
        xRange,
        priceRange,
      };
  };
  const fastLimitPriceAtY = (y: number) => {
    const direct = seriesRef.current?.coordinateToPrice(y);
    if (direct !== null && direct !== undefined) return direct;
    const range = chartRef.current?.priceScale("right").getVisibleRange();
    const plotHeight = (hostRef.current?.clientHeight ?? 0) - TIME_SCALE_HEIGHT;
    if (!range || plotHeight <= 0) return null;
    const ratio = Math.max(0, Math.min(1, y / plotHeight));
    return range.to - ratio * (range.to - range.from);
  };
  const limitsObserveOnly = readOnly || limitReadOnly;
  const activeLimitEdit = useActiveLimitEdit({
    priceAtClientY: (clientY) => {
      const host = hostRef.current;
      if (!host) return null;
      const price = fastLimitPriceAtY(clientY - host.getBoundingClientRect().top);
      return price === null ? null : String(price);
    },
    normalizePrice: (price, side) =>
      normalizeLimitDraftPrice(price, tickSize === null ? null : String(tickSize), side),
    amend: async (orderId, price) => {
      if (limitsObserveOnly || !onActiveLimitAmend) throw new Error("active Limit amend unavailable");
      await onActiveLimitAmend(orderId, price);
    },
    cancelOrder: async (orderId) => {
      if (limitsObserveOnly || !onActiveLimitCancel) throw new Error("active Limit cancel unavailable");
      await onActiveLimitCancel(orderId);
    },
  });
  // A prior account/symbol or writable session must not leave a selected order
  // or batch confirmation behind when the same chart becomes read-only.
  useLayoutEffect(() => {
    activeLimitEdit.dismiss();
    setConfirmAllPendingOpen(false);
    setDismissAllPendingOpen(false);
  }, [limitsObserveOnly, limitEditAuthorityKey]);
  const onPointerDown = (event: React.PointerEvent) => {
    if (targetsPendingLimitLine(event.target)) return;

    const p = relative(event);
    if (!p) return;

    if (!limitsObserveOnly && fastLimitActive && onFastLimitPriceSelect) {
      const price = fastLimitPriceAtY(p.y);
      if (price !== null && price !== undefined) {
        event.preventDefault();
        onFastLimitPriceSelect(String(price));
        return;
      }
    }
    pointers.current.set(event.pointerId, p);
    event.currentTarget.setPointerCapture(event.pointerId);
    if (pointers.current.size === 2) {
      clearCrosshairTimer();
      // A queued single-finger pan must not overwrite the new pinch viewport.
      panBatcherRef.current?.cancel();
      touchCrosshair.current.state = { mode: "IDLE" };
      touchCrosshair.current.pointerId = null;
      touchCrosshair.current.last = null;
      gesture.current = null;
      beginPinch();
      return;
    }
    const chart = chartRef.current;
    if (!chart) return;
    const xr = chart.timeScale().getVisibleLogicalRange(),
      pr = chart.priceScale("right").getVisibleRange(),
      width = hostRef.current?.clientWidth ?? 0,
      height = hostRef.current?.clientHeight ?? 0;
    if (!xr || !pr) return;
    if (
      p.x >
      width - (chart.priceScale("right").width() || PRICE_SCALE_WIDTH_FALLBACK)
    )
      gesture.current = {
        type: "axis-y",
        id: event.pointerId,
        startX: p.x,
        startY: p.y,
        xRange: xr,
        priceRange: pr,
      };
    else if (p.y > height - TIME_SCALE_HEIGHT)
      gesture.current = {
        type: "axis-x",
        id: event.pointerId,
        startX: p.x,
        startY: p.y,
        xRange: xr,
        priceRange: pr,
      };
    else if (tool === "select" || (editorMode && tool === "crosshair")) {
      if (chart.timeScale().coordinateToLogical(p.x) !== null) {
        gesture.current = {
          type: "plot-pan",
          id: event.pointerId,
          startX: p.x,
          startY: p.y,
          xRange: xr,
          priceRange: pr,
        };
        if (event.pointerType === "touch") {
          if (touchCrosshair.current.state.mode === "PINNED") {
            chart.clearCrosshairPosition();
          }
          clearCrosshairTimer();
          touchCrosshair.current = {
            state: { mode: "PENDING", start: p },
            pointerId: event.pointerId,
            last: p,
            timer: setTimeout(() => {
              const current = touchCrosshair.current;
              current.state = activateTouchCrosshair(current.state);
              current.timer = null;
              if (current.state.mode === "INSPECTING" && current.last) {
                gesture.current = null;
                updateCrosshair(current.last);
              }
            }, CROSSHAIR_HOLD_MS),
          };
        }
      }
    }
  };
  const onPointerMove = (event: React.PointerEvent) => {
    if (targetsPendingLimitLine(event.target)) return;
    const p = relative(event),
      chart = chartRef.current;
    if (!p || !chart) return;
    if (tool === "select" && event.pointerType !== "touch") {
      updateCrosshair(p);
    }
    const touch = touchCrosshair.current;
    if (event.pointerType === "touch" && touch.pointerId === event.pointerId) {
      touch.last = p;
      const next = moveTouchCrosshair(touch.state, p);
      if (touch.state.mode === "PENDING" && next.mode === "PANNING") {
        clearCrosshairTimer();
      }
      touch.state = next;
      if (next.mode === "PENDING") return;
      if (next.mode === "INSPECTING") {
        updateCrosshair(p);
        event.preventDefault();
        return;
      }
    }
    if (!pointers.current.has(event.pointerId)) return;
    pointers.current.set(event.pointerId, p);
    const g = gesture.current;
    if (g?.type === "pinch") {
      const a = pointers.current.get(g.ids[0]),
        b = pointers.current.get(g.ids[1]);
      if (!a || !b) return;
      const d = advanceDirectionalPinch(g.pinch, b.x - a.x, b.y - a.y);
      g.pinch = d.state;
      if (d.axes === "X" || d.axes === "XY") {
        chart
          .timeScale()
          .setVisibleLogicalRange(
            scaleRangeAroundAnchor(
              g.xRange.from,
              g.xRange.to,
              g.logical,
              d.xScale,
            ),
          );
        applyFollowLatest(false);
      }
      if (d.axes === "Y" || d.axes === "XY") {
        chart.priceScale("right").setAutoScale(false);
        chart
          .priceScale("right")
          .setVisibleRange(
            scaleRangeAroundAnchor(
              g.priceRange.from,
              g.priceRange.to,
              g.price,
              d.yScale,
            ),
          );
      }
      event.preventDefault();
    } else if (g?.type === "axis-y" && g.id === event.pointerId) {
      const scale = Math.exp((g.startY - p.y) / 140),
        anchor = (g.priceRange.from + g.priceRange.to) / 2;
      chart.priceScale("right").setAutoScale(false);
      chart
        .priceScale("right")
        .setVisibleRange(
          scaleRangeAroundAnchor(
            g.priceRange.from,
            g.priceRange.to,
            anchor,
            scale,
          ),
        );
      event.preventDefault();
    } else if (g?.type === "axis-x" && g.id === event.pointerId) {
      const scale = Math.exp((p.x - g.startX) / 160),
        anchor = (g.xRange.from + g.xRange.to) / 2;
      chart
        .timeScale()
        .setVisibleLogicalRange(
          scaleRangeAroundAnchor(g.xRange.from, g.xRange.to, anchor, scale),
        );
      applyFollowLatest(false);
      event.preventDefault();
    } else if (g?.type === "plot-pan" && g.id === event.pointerId) {
      const plotWidth = Math.max(
        1,
        (hostRef.current?.clientWidth ?? 1)
          - (chart.priceScale("right").width() || PRICE_SCALE_WIDTH_FALLBACK),
      );
      const logicalRange = translateLogicalRangeByPixels(
        g.xRange,
        p.x - g.startX,
        plotWidth,
      );
      const deltaY = p.y - g.startY;
      panBatcherRef.current?.schedule(() => {
        chart.timeScale().setVisibleLogicalRange(logicalRange);
        if (deltaY !== 0) {
          chart.priceScale("right").setAutoScale(false);
          chart.priceScale("right").setVisibleRange(
            translatePriceRangeByPixels(
              g.priceRange,
              deltaY,
              Math.max(1, (hostRef.current?.clientHeight ?? 1) - TIME_SCALE_HEIGHT),
            ),
          );
        }
      });
      applyFollowLatest(false);
      event.preventDefault();
    }
  };
  const endPointer = (event: React.PointerEvent) => {
    if (targetsPendingLimitLine(event.target)) return;
    pointers.current.delete(event.pointerId);
    if (touchCrosshair.current.pointerId === event.pointerId) {
      clearCrosshairTimer();
      touchCrosshair.current.state = releaseTouchCrosshair(
        touchCrosshair.current.state,
      );
      touchCrosshair.current.pointerId = null;
      touchCrosshair.current.last = null;
    }
    gesture.current = null;
  };
  const onWheel = (event: React.WheelEvent) => {
    const chart = chartRef.current,
      series = seriesRef.current,
      p = relative(event);
    if (!chart || !series || !p) return;
    const factor = Math.exp(-event.deltaY * 0.0015);
    const host = hostRef.current;
    const priceAxis = editorMode && host && chartAxisTarget(
      p, host.clientWidth, host.clientHeight,
      chart.priceScale("right").width() || PRICE_SCALE_WIDTH_FALLBACK,
      TIME_SCALE_HEIGHT,
    ) === "PRICE";
    if (priceAxis) {
      const pr = chart.priceScale("right").getVisibleRange();
      const price = series.coordinateToPrice(p.y);
      if (pr && price !== null) {
        chart.priceScale("right").setAutoScale(false);
        chart.priceScale("right").setVisibleRange(
          scaleRangeAroundAnchor(pr.from, pr.to, price, factor),
        );
        event.preventDefault();
      }
      return;
    }
    const xr = chart.timeScale().getVisibleLogicalRange(),
      logical = chart.timeScale().coordinateToLogical(p.x);
    if (!xr || logical === null) return;
    chart
      .timeScale()
      .setVisibleLogicalRange(
        scaleRangeAroundAnchor(xr.from, xr.to, logical, factor),
      );
    applyFollowLatest(false);
    if (event.ctrlKey) {
      const pr = chart.priceScale("right").getVisibleRange(),
        price = series.coordinateToPrice(p.y);
      if (pr && price !== null) {
        chart.priceScale("right").setAutoScale(false);
        chart
          .priceScale("right")
          .setVisibleRange(
            scaleRangeAroundAnchor(pr.from, pr.to, price, factor),
          );
      }
    }
    event.preventDefault();
  };
  const resetAuto = () => {
      chartRef.current?.priceScale("right").setAutoScale(true);
    },
    resetHorizontalView = () => {
      const timeScale = chartRef.current?.timeScale();
      if (!timeScale) return;
      applyFollowLatest(true);
      if (!editorMode && !readOnly) {
        timeScale.scrollToPosition(liveRightOffset(timeScale.width(), timeScale.options().barSpacing), false);
      } else {
        timeScale.applyOptions({ rightOffset: DEFAULT_RIGHT_OFFSET_BARS });
        timeScale.scrollToRealTime();
      }
    };
  const visiblePendingLimitDrafts = limitsObserveOnly ? [] :
    (pendingLimitDrafts ?? (pendingLimitDraft ? [pendingLimitDraft] : []));
  const hasVisibleLimitCandidates = !limitsObserveOnly && (
    visiblePendingLimitDrafts.length > 0 || activeLimitEdit.activeCandidate !== null);
  const deleteSelected = useCallback(() => {
    if (selectedId) {
      commit(drawings.filter((d) => d.id !== selectedId));
      setSelectedId(null);
    }
  }, [commit, drawings, selectedId]);
  useEffect(() => {
    const key = (event: KeyboardEvent) => {
      // This listener is global: typing or deleting an owner review note (or
      // another workspace form value) must never delete a selected chart ray.
      const target = event.target;
      if (event.isComposing || (target instanceof Element && target.closest(
        "input, textarea, select, button, [contenteditable], [role='textbox'], [role='combobox']",
      ))) return;
      if (event.key === "Delete" || event.key === "Backspace") deleteSelected();
      if (event.key === "Escape") {
        setSelectedId(null);
        setTool("select");
      }
    };
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  }, [deleteSelected]);
  return (
    <section
      className={`chart-panel workspace-panel${positionFooter ? " has-position-footer" : ""}`}
      aria-label="Candlestick chart"
    >
      <div className="chart-content-row">
        {editorMode && (signalIdentity || ownerChartMode) && (
          <div className={`editor-correction-export${!ownerChartMode ? " editor-review-layout" : ""}`}>
            <div className="editor-review-topline">
              <nav className="editor-workspace-shortcuts" aria-label="Переход между вкладками">
                <button type="button" aria-label="Терминал" title="Терминал"
                  onClick={() => onEditorNavigate?.("TERMINAL")}>
                  <svg viewBox="0 0 24 24" aria-hidden="true">
                    <line x1="12" x2="12" y1="2" y2="22" />
                    <path d="M17 5H9.5a3.5 3.5 0 0 0 0 7h5a3.5 3.5 0 0 1 0 7H6" />
                  </svg>
                </button>
                <button type="button" aria-label="Робот" title="Робот"
                  onClick={() => onEditorNavigate?.("AUTOPILOT")}>
                  <svg viewBox="0 0 24 24" aria-hidden="true">
                    <rect x="4" y="7" width="16" height="13" rx="3" />
                    <path d="M12 7V3M9.5 3h5M4 12H2M20 12h2" />
                    <circle cx="9" cy="13" r="1" />
                    <circle cx="15" cy="13" r="1" />
                    <path d="M9 17h6" />
                  </svg>
                </button>
              </nav>
            </div>
            <div className="editor-review-fields">
            {newSignalMode && <strong className="editor-new-signal-title">Создать новый сигнал</strong>}
            {newSignalMode ? (
              <>
                <select aria-label="Тип нового сигнала" value={proposalPattern}
                  onChange={(event) => {
                    const pattern = event.target.value as OwnerChartPatternV3;
                    setProposalPattern(pattern);
                    setProposalWedgeSubtype("");
                    setProposalStatus("");
                    // Classification changes must not destroy the owner’s drawing draft.
                  }}>
                  <option value="" disabled>Выберите паттерн</option>
                  <option value="Wedge">Клин</option>
                  <option value="Ikigai Box">Коробка</option>
                  <option value="Triangle">Треугольник</option>
                  <option value="Broadening">Рупор</option>
                  <option value="Head and Shoulders">Голова и плечи</option>
                  <option value="G-Shaped">Г-образный паттерн</option>
                </select>
                <select aria-label="Направление движения графика" value={proposalDirection}
                  onChange={(event) => { setProposalDirection(event.target.value as OwnerChartMovement); setProposalStatus(""); }}>
                  <option value="" disabled>Направление движения</option>
                  <option value="UP">↑ Вверх</option>
                  <option value="DOWN">↓ Вниз</option>
                </select>
                {proposalPattern === "Wedge" && (
                  <select aria-label="Подтип клина" value={proposalWedgeSubtype}
                    onChange={(event) => { setProposalWedgeSubtype(event.target.value as OwnerWedgeSubtype); setProposalStatus(""); }}>
                    <option value="" disabled>Подтип клина</option>
                    <option value="SLOWDOWN">Замедление</option>
                    <option value="CORRECTION">Коррекционный</option>
                  </select>
                )}
                <input aria-label="Комментарий к новому сигналу"
                  placeholder="Комментарий (необязательно)" maxLength={1024}
                  value={proposalNote} onChange={(event) => { setProposalNote(event.target.value); setProposalStatus(""); }} />
                <button type="button"
                  className={proposalStatus.startsWith("Не удалось сохранить:") ? "editor-owner-signal-save-error" :
                    proposalStatus.startsWith("Пример ") ? "editor-owner-signal-save-success" : undefined}
                  disabled={proposalPending || extensionPending || (onSubmitOwnerChart
                    ? !proposalPattern || !proposalDirection || (proposalPattern === "Wedge" && !proposalWedgeSubtype)
                    : !onSubmitOwnerSignal || !proposalDirection || proposalPattern !== "Wedge")}
                  title={proposalStatus || undefined}
                  onClick={() => void submitOwnerProposal()}>
                  {proposalPending ? "Сохранение…" :
                    proposalStatus.startsWith("Не удалось сохранить:") ? "Ошибка сохранения — повторить" :
                    proposalStatus.startsWith("Пример ") ? "Пример сохранён в «Мои сигналы»" :
                    "Сохранить сигнал"}
                </button>
                {proposalStatus.startsWith("Не удалось сохранить:") && (
                  <output role="alert" aria-live="assertive" className="editor-owner-signal-error-detail">
                    {proposalStatus}
                  </output>
                )}
                {!ownerChartMode && <button type="button" className="editor-return-to-correction"
                  disabled={proposalPending || reviewPending || extensionPending} onClick={switchSignalDrawingMode}>
                  <span aria-hidden="true">←</span> Вернуться к исправлению
                </button>}
              </>
            ) : (
              <>
            <select id="editor-correct-pattern" aria-label="Правильный паттерн"
              value={correctPattern}
              onChange={(event) => { setCorrectPattern(event.target.value); markReviewEdited(); }}>
              {!originalPattern && <option value="" disabled>Выберите паттерн</option>}
              {originalPattern && !isEditorReviewPattern(originalPattern) && (
                <option value={originalPattern}>{originalMirrorOriginLabel ?? originalPattern} · исходный</option>
              )}
              {EDITOR_REVIEW_PATTERNS.map(({ value, label }) =>
                <option key={value} value={value}>{label}</option>
              )}
            </select>
            {savedCorrectedPattern && !isEditorReviewPattern(savedCorrectedPattern) && (
              <small aria-label="Ранее сохранённое исправление">
                Ранее сохранённый тип: {savedCorrectedPattern}
              </small>
            )}
            <input
              aria-label="Комментарий к исправлению"
              placeholder="Комментарий (необязательно)"
              maxLength={1024}
              value={reviewNote}
              onChange={(event) => { setReviewNote(event.target.value); markReviewEdited(); }}
            />
            <button type="button" disabled={extensionPending || reviewPending || !snapshotRevision || !barsSha256 || !onSaveGeometryReview}
              title={reviewStatus.startsWith("Не удалось сохранить:") ? reviewStatus : undefined}
              onClick={() => void saveCorrection()}>
              {reviewPending ? "Сохранение…" : reviewStatus.startsWith("Не удалось сохранить:") ? "Не удалось сохранить" : "Передать исправление"}
            </button>
            {lastSavedReviewLabel === "FALSE_POSITIVE" && (
              <output className="editor-review-success" role="status" aria-live="polite">
                Сигнал забракован
              </output>
            )}
            {reviewStatus.startsWith("Не удалось сохранить:") && (
              <output className="editor-owner-signal-error-detail" role="alert">{reviewStatus}</output>
            )}
            {reviewStatus === "Исправление сохранено" && !reviewDirty && (
              <output className="editor-review-success" role="status" aria-live="polite">
                Исправление сохранено
              </output>
            )}
              </>
            )}
            <small aria-label="Название исходного сигнала">{ownerChartMode ? "Мой сигнал · закрытые свечи, источник не проверен" : `Исходный сигнал: ${originalMirrorOriginLabel ?? originalPattern ?? "тип неизвестен"}${originalMirrorOriginLabel && originalMirrorRoleLabel ? " · " + originalMirrorRoleLabel : ""}`}</small>
            </div>
            {!ownerChartMode && (
              <div className="editor-bottom-actions">
                <button type="button" disabled={candles.length < 2}
                  onClick={showFrozenHistory}>Вся сохранённая история</button>
                {newSignalMode && onLoadPrecedingHistory && <button type="button"
                  disabled={extensionPending || proposalPending || reviewPending}
                  onClick={() => void loadPrecedingHistory()}>Показать предыдущие свечи</button>}
                <button type="button" disabled={extensionPending || reviewPending || proposalPending || !onExtendEditorHistory}
                  onClick={() => {
                    if (!onExtendEditorHistory || extensionPending || reviewPending || proposalPending) return;
                    setExtensionPending(true);
                    setExtensionStatus("Загружаются следующие закрытые свечи…");
                    void onExtendEditorHistory(preceding?.candles.length ?? 0)
                      .then(() => setExtensionStatus("Поздние свечи добавлены"))
                      .catch((error) => setExtensionStatus(
                        `Не удалось получить поздние свечи: ${error instanceof Error ? error.message : "ошибка"}`,
                      ))
                      .finally(() => setExtensionPending(false));
                  }}>
                  {extensionPending ? "Загрузка…" : "Показать следующие свечи"}
                </button>
                <button type="button" disabled={extensionPending || reviewPending || proposalPending
                    || !onShowCurrentEditorChart}
                  onClick={() => onShowCurrentEditorChart?.()}>
                  Актуальный график
                </button>
                {precedingStatus && <output role="status" aria-live="polite">{precedingStatus}</output>}
                {!newSignalMode && <button type="button" disabled={extensionPending || reviewPending || proposalPending}
                  aria-pressed={false} onClick={switchSignalDrawingMode}>
                  Создать новый сигнал
                </button>}
              </div>
            )}
            {!ownerChartMode && !newSignalMode && referenceDrawings.length > 0 && (
              <button type="button" className="editor-restore-original"
                disabled={reviewPending || proposalPending}
                onClick={restoreOriginalGeometry}>
                Вернуть исходную геометрию
              </button>
            )}
            {!ownerChartMode && !newSignalMode && signalIdentity && (
              <button type="button" className="editor-reject-signal"
                disabled={extensionPending || reviewPending || !snapshotRevision || !barsSha256 || !onSaveGeometryReview || !referenceDrawings.length}
                onClick={() => void saveCorrection(true)}>
                ❌ Ошибочный сигнал
              </button>
            )}
          </div>
        )}
        <DrawingToolbar
          activeTool={tool}
          magnet={magnet}
          selected={selectedId !== null}
          onTool={setTool}
          onMagnet={() => setMagnet((v) => !v)}
          canUndo={historyRef.current.canUndo()}
          onUndo={() => {
            const previous = drawings;
            const undone = historyRef.current.undo();
            if (undone !== previous) {
              setDrawings(undone);
              if (!newSignalMode) markReviewEdited();
            }
          }}
          onDelete={deleteSelected}
          onClear={() => {
            if (drawings.length) setClearConfirmationOpen(true);
          }}
        />
      <div
        className="chart-stage"
        role="application"
        aria-label="Interactive market chart"
        onPointerDownCapture={onPointerDown}
        onPointerMoveCapture={onPointerMove}
        onPointerUpCapture={endPointer}
        onPointerCancelCapture={endPointer}
        onLostPointerCapture={endPointer}
        onPointerLeave={() => {
          if (touchCrosshair.current.state.mode !== "PINNED") {
            chartRef.current?.clearCrosshairPosition();
          }
        }}
        onWheel={onWheel}
        onDoubleClick={(e) => {
          const p = relative(e);
          const chart = chartRef.current;
          const host = hostRef.current;
          if (!p || !chart || !host) return;
          const target = chartAxisTarget(
            p,
            host.clientWidth,
            host.clientHeight,
            chart.priceScale("right").width() || PRICE_SCALE_WIDTH_FALLBACK,
            TIME_SCALE_HEIGHT,
          );
          if (target === "TIME") resetHorizontalView();
          else if (target === "PRICE")
            resetAuto();
        }}
      >
        {workspaceControls}
        <div ref={hostRef} className="chart-engine" />
        {!editorMode && (() => {
          const last = candles[candles.length - 1];
          const status = candleCloseStatus(last?.time, timeframe, candleClockMs);
          if (status.status === "UNAVAILABLE") return null;
          const priceY = last ? coordinates.priceToY(last.close) : null;
          if (priceY === null || !Number.isFinite(priceY)) return null;
          const height = hostRef.current?.clientHeight ?? 0;
          if (priceY < 0 || priceY > height - TIME_SCALE_HEIGHT - 19) return null;
          return (
            <span className={"chart-candle-close" + (status.status === "STALE" ? " stale" : "")}
              aria-label={status.status === "STALE" ? "Свечи устарели" : "До закрытия свечи: " + status.label}
              style={{ top: priceY + 14, width: chartRef.current?.priceScale("right").width() || PRICE_SCALE_WIDTH_FALLBACK }}
              title={status.status === "STALE" ? "Актуальность потока свечей не подтверждена" : "Осталось до закрытия текущей свечи"}>
              {status.label}
            </span>
          );
        })()}
        {!editorMode && !readOnly && mainHistoryStatus && (
          <output aria-live="polite" style={{ position: "absolute", left: 4, bottom: 32,
            zIndex: 5, fontSize: 10, color: mainHistoryStatus === "unavailable" || mainHistoryStatus === "stale" ? "#ffdcaa" : "#8996a3",
            background: "var(--chart-bg)", pointerEvents: "none" }}>
            {mainHistoryStatus === "ready" ? "MAIN: исполнения за 7 суток"
              : mainHistoryStatus === "loading" ? "MAIN: загрузка исполнений…"
              : mainHistoryStatus === "stale" ? "MAIN: сохранённые исполнения, обновление недоступно" : "MAIN: исполнения недоступны"}
          </output>
        )}
        {editorMode && editorTradeMarkers.length > 0 && (
          <output aria-live="polite" style={{ position: "absolute", left: 4, bottom: 32,
            zIndex: 5, fontSize: 10, color: "#8996a3", background: "var(--chart-bg)", pointerEvents: "none" }}>
            Исполнения PAPER на загруженных свечах: {visibleRobotMarkers.length}/{editorTradeMarkers.length}.
            {visibleRobotMarkers.length < editorTradeMarkers.length ? " Добавьте следующие свечи." : ""}
          </output>
        )}
        {robotMarkerShapes.length > 0 ? (
          <svg className="robot-execution-marker-layer" aria-label={editorMode ? "Исторические исполнения PAPER" : readOnly ? "Маркеры исполнений робота" : "Маркеры исполнений MAIN"}
            aria-hidden="true" viewBox={`0 0 ${hostRef.current?.clientWidth ?? 1} ${hostRef.current?.clientHeight ?? 1}`}
            preserveAspectRatio="none">
            {robotMarkerShapes}
          </svg>
        ) : null}
        <DrawingOverlay
          key={precedingCount}
          drawings={drawings}
          referenceDrawings={editorMode && newSignalMode ? [] : referenceDrawings}
          selectedId={selectedId}
          tool={tool}
          magnet={magnet}
          candles={candles}
          candleAligned={editorMode && signalIdentity !== null}
          chronologicalOwnerFibonacci={editorMode && newSignalMode}
          priceScaleWidth={chartRef.current?.priceScale("right").width() || PRICE_SCALE_WIDTH_FALLBACK}
          coordinates={coordinates}
          priceFormatter={drawingPriceFormatter}
          onCommit={commit}
          onSelect={setSelectedId}
          onDrawingComplete={() => setTool("select")}
          onDrawingGesture={() => {
            gesture.current = null;
          }}
        />
        {(() => {
          const displayedDraft = protectionReadOnly ? null : stopDraft;
          const displayedPrice = displayedDraft?.price ?? authoritativeStopPrice;
          if (displayedPrice === null) return null;
          const numericPrice = Number(displayedPrice);
          if (!Number.isFinite(numericPrice)) return null;
          return (
            <StopLine
              price={displayedPrice}
              top={coordinates.priceToY(numericPrice)}
              rightOffset={
                chartRef.current?.priceScale("right").width() ||
                PRICE_SCALE_WIDTH_FALLBACK
              }
              mode={displayedDraft?.mode ?? "ACTIVE"}
              submitting={displayedDraft?.status === "submitting"}
              onDragClientY={(clientY) => {
                const host = hostRef.current;
                const series = seriesRef.current;
                if (!host || !series || !onStopDraftPriceChange) return;
                const price = series.coordinateToPrice(
                  clientY - host.getBoundingClientRect().top,
                );
                if (price !== null) onStopDraftPriceChange(String(price));
              }}
              onConfirm={() => void onStopConfirm?.()}
              onCancel={onStopCancelDraft}
              onEdit={onStopEdit}
              onDelete={() => void onStopDelete?.()}
              readOnly={protectionReadOnly || readOnly}
            />
          );
        })()}
        {(() => {
          const displayedDraft = protectionReadOnly ? null : takeDraft;
          const displayedPrice = displayedDraft?.price ?? authoritativeTakePrice;
          if (displayedPrice === null) return null;
          const numericPrice = Number(displayedPrice);
          if (!Number.isFinite(numericPrice)) return null;
          return (
            <StopLine
              leg="TAKE"
              price={displayedPrice}
              top={coordinates.priceToY(numericPrice)}
              rightOffset={
                chartRef.current?.priceScale("right").width() ||
                PRICE_SCALE_WIDTH_FALLBACK
              }
              mode={displayedDraft?.mode ?? "ACTIVE"}
              submitting={displayedDraft?.status === "submitting"}
              onDragClientY={(clientY) => {
                const host = hostRef.current;
                const series = seriesRef.current;
                if (!host || !series || !onTakeDraftPriceChange) return;
                const price = series.coordinateToPrice(
                  clientY - host.getBoundingClientRect().top,
                );
                if (price !== null) onTakeDraftPriceChange(String(price));
              }}
              onConfirm={() => void onTakeConfirm?.()}
              onCancel={onTakeCancelDraft}
              onEdit={onTakeEdit}
              onDelete={() => void onTakeDelete?.()}
              readOnly={protectionReadOnly || readOnly}
            />
          );
        })()}
        {activeLimitOrders.map((order) => {
          const editState = activeLimitEdit.state;
          const selected = !limitsObserveOnly && editState.mode !== "ACTIVE" && editState.orderId === order.order_id;
          const editing = selected && (
            editState.mode === "EDITING" ||
            editState.mode === "PENDING_CONFIRM" ||
            editState.mode === "AMENDING" ||
            (editState.mode === "CANCELLING" && editState.presentation === "EDIT")
          );
          const activeCancelVisible = selected && (
            editState.mode === "ACTIVE_CANCEL" ||
            (editState.mode === "CANCELLING" && editState.presentation === "ACTIVE")
          );
          const displayedPrice = editState.mode !== "ACTIVE" && editing
            ? editState.candidatePrice
            : order.price;
          const price = Number(displayedPrice);
          if (!Number.isFinite(price)) return null;

          const top = coordinates.priceToY(price);
          if (top === null) return null;

          return (
            <div
              key={order.order_id}
              className={`active-limit-line ${order.side.toLowerCase()} ${editing ? "editing" : ""}`}
              aria-label={`Active ${order.side} Limit at ${displayedPrice}`}
              data-active-limit-line
              data-active-limit-edit={order.order_id}
              onPointerDown={limitsObserveOnly ? undefined : (event) => activeLimitEdit.pointerDown(event, order)}
              onPointerMove={limitsObserveOnly ? undefined : activeLimitEdit.pointerMove}
              onPointerUp={limitsObserveOnly ? undefined : activeLimitEdit.pointerUp}
              onPointerCancel={limitsObserveOnly ? undefined : activeLimitEdit.pointerCancel}
              style={{
                top,
                right:
                  chartRef.current?.priceScale("right").width() ||
                  PRICE_SCALE_WIDTH_FALLBACK,
              }}
            >
              <span>{displayedPrice}</span>
              {!limitsObserveOnly && editing && (activeLimitEdit.state.mode === "PENDING_CONFIRM" || activeLimitEdit.state.mode === "AMENDING" || activeLimitEdit.state.mode === "CANCELLING") ? (
                <div className="active-limit-actions">
                  <TradingControlButton className="active-limit-confirm" aria-label={`Confirm amend ${order.order_id}`} onTap={() => void activeLimitEdit.confirm()} disabled={activeLimitEdit.state.mode !== "PENDING_CONFIRM"}>✓</TradingControlButton>
                  <TradingControlButton className="active-limit-dismiss" aria-label={`Cancel Limit ${order.order_id}`} onTap={() => void activeLimitEdit.cancel().catch(() => {})} disabled={activeLimitEdit.state.mode !== "PENDING_CONFIRM"}>×</TradingControlButton>
                </div>
              ) : null}
              {!limitsObserveOnly && activeCancelVisible ? (
                <div className="active-limit-actions">
                  <TradingControlButton className="active-limit-dismiss" aria-label={`Cancel Limit ${order.order_id}`} onTap={() => void activeLimitEdit.cancel().catch(() => {})} disabled={activeLimitEdit.state.mode !== "ACTIVE_CANCEL"}>×</TradingControlButton>
                </div>
              ) : null}
            </div>
          );
        })}
        {visiblePendingLimitDrafts.map((draft) => {
          const normalizedPrice = normalizedLimitDraftPrice(draft);
          if (normalizedPrice === null) return null;

          const top = coordinates.priceToY(Number(normalizedPrice));
          const selected = pendingLimitDraft?.draftId === draft.draftId;

          return (
            <PendingLimitLine
              key={draft.draftId}
              side={draft.side}
              price={normalizedPrice}
              top={top}
              rightOffset={
                chartRef.current?.priceScale("right").width() ||
                PRICE_SCALE_WIDTH_FALLBACK
              }
              selected={selected}
              controlsVisible
              popupLinked={draft.origin === "limits-popup"}
              onSelect={() => onPendingLimitSelect?.(draft.draftId)}
              onDismiss={() => onPendingLimitDismiss?.(draft.draftId)}
              onDragClientY={(clientY) => {
                const host = hostRef.current;
                const series = seriesRef.current;
                if (!host || !series || !onPendingLimitPriceChange) return;

                const price = series.coordinateToPrice(
                  clientY - host.getBoundingClientRect().top,
                );

                if (price !== null) {
                  onPendingLimitPriceChange(String(price), draft.draftId);
                }
              }}
              onConfirm={() => onPendingLimitConfirm?.(draft.draftId)}
              liveSubmitStatus={liveLimitDrafts && (draft.status === "submitting" || draft.status === "ambiguous")
                ? draft.status : undefined}
              rejectionReason={liveLimitDrafts && draft.status === "rejected"
                ? draft.rejectionReason : null}
              confirmDisabled={
                !pendingLimitVolumeValid[draft.side] ||
                draft.status === "submitting" ||
                draft.status === "ambiguous"
              }
            />
          );
        })}
        {hasVisibleLimitCandidates ? (
          <div className="pending-limit-batch-actions" data-active-limit-global-actions>
            <button
              type="button"
              className="pending-limit-batch-confirm"
              aria-label="Confirm all pending Limit drafts"
              onClick={() => setConfirmAllPendingOpen(true)}
            >
              {"\u2713"}
            </button>
            <button
              type="button"
              className="pending-limit-batch-dismiss"
              aria-label="Dismiss all pending Limit drafts"
              onClick={() => setDismissAllPendingOpen(true)}
            >
              &times;
            </button>
          </div>
        ) : null}

        {!limitsObserveOnly && confirmAllPendingOpen ? (
          <div
            className="pending-limit-batch-confirmation submit-all"
            data-active-limit-global-actions
            onClick={() => setConfirmAllPendingOpen(false)}
          >
            <div
              className="pending-limit-batch-confirmation-card"
              style={{
                position: "absolute",
                right: "calc(64px + 2.6rem)",
                bottom: "3.4rem",
              }}
              onClick={(event) => event.stopPropagation()}
            >
              <strong>Confirm all pending limits?</strong>
              <div>
                <button
                  type="button"
                  className="confirm-all"
                  onClick={async () => {
                    const draftIds = visiblePendingLimitDrafts.map(
                      (draft) => draft.draftId,
                    );
                    const activeCandidate = activeLimitEdit.activeCandidate;
                    setConfirmAllPendingOpen(false);
                    await confirmVisibleLimitCandidates({
                      draftIds,
                      activeCandidate,
                      confirmDraft: (draftId) => onPendingLimitConfirm?.(draftId),
                      confirmEditedActive: () => activeLimitEdit.confirm(),
                    });
                  }}
                >
                  CONFIRM ALL
                </button>
                <button
                  type="button"
                  className="neutral"
                  onClick={() => setConfirmAllPendingOpen(false)}
                >
                  CANCEL
                </button>
              </div>
            </div>
          </div>
        ) : null}

        {!limitsObserveOnly && dismissAllPendingOpen ? (
          <div
            className="pending-limit-batch-confirmation dismiss-all"
            data-active-limit-global-actions
            onClick={() => setDismissAllPendingOpen(false)}
          >
            <div
              className="pending-limit-batch-confirmation-card"
              onClick={(event) => event.stopPropagation()}
            >
              <strong>Delete all pending limits?</strong>
              <div>
                <button
                  type="button"
                  className="danger"
                  onClick={() => {
                    // Read current render state at confirmation, not when the dialog opens.
                    const dismissibleDrafts = visiblePendingLimitDrafts.filter(
                      (draft) => !liveLimitDrafts || (
                        draft.status !== "submitting" && draft.status !== "ambiguous"
                      ),
                    );
                    const draftIds = dismissibleDrafts.map(
                      (draft) => draft.draftId,
                    );
                    const activeCandidate = activeLimitEdit.activeCandidate;
                    setDismissAllPendingOpen(false);
                    void cancelVisibleLimitCandidates({
                      draftIds,
                      activeCandidate,
                      dismissDrafts: () => {
                        for (const draft of dismissibleDrafts) {
                          onPendingLimitDismiss?.(draft.draftId);
                        }
                      },
                      cancelEditedActive: () => activeLimitEdit.cancel(),
                    }).catch(() => {});
                  }}
                >
                  DELETE ALL
                </button>
                <button
                  type="button"
                  className="neutral"
                  onClick={() => setDismissAllPendingOpen(false)}
                >
                  KEEP
                </button>
              </div>
            </div>
          </div>
        ) : null}

        {clearConfirmationOpen ? (
          <DrawingClearConfirmation
            onCancel={() => setClearConfirmationOpen(false)}
            onConfirm={() => {
              setDrawings(clearDrawingHistory(historyRef.current));
              if (!newSignalMode) markReviewEdited();
              setSelectedId(null);
              setClearConfirmationOpen(false);
            }}
          />
        ) : null}
      </div>
      </div>
      {positionFooter}
    </section>
  );
}
