import { useCallback, useEffect, useMemo, useReducer, useRef, useState } from "react";
import { ChartPanel } from "../components/ChartPanel";
import { DomPanel } from "../components/DomPanel";
import { ModePanel, type WorkspaceMode } from "../components/ModePanel";
import { scopedProjection, useModeAccountSelection } from "../accountWorkspace/modeAccountSelection";
import { TapePanel } from "../components/TapePanel";
import { WorkspaceHeader } from "../components/WorkspaceHeader";
import {
  accountWorkspaceStore,
  useAccountWorkspace,
} from "../accountWorkspace/accountWorkspaceStore";
import {
  DOM_ROW_HEIGHT_REM,
  DOM_VISIBLE_ROWS,
  type DomViewportGeometry,
  recommendedLadderCenter,
} from "../marketData/domProjection";
import { BYBIT_INTERVAL_BY_TIMEFRAME, type ChartTimeframe } from "../marketData/timeframes";
import { marketDataStore } from "../marketData/marketDataStore";
import { setMarketSymbol, setMarketTimeframe, useMarketData } from "../marketData/useMarketData";
import { marketApiRoutes } from "../marketData/apiRoutes";
import {
  requestWorkspaceActivation,
  matchesNavigationSnapshot, navigationTimingText, type WorkspaceNavigationTiming,
  type WorkspaceSemanticFailure,
  matchesColdLaunchSnapshot, coldLaunchTimingText, type ColdLaunchTiming,
  LOGIN_TIMING_KEY, recentLoginTimingText,
} from "../marketData/workspaceSwitch";
import { TelegramMiniAppBridge } from "../telegram/TelegramMiniAppBridge";
import { parseSignalWorkspaceLink, type SignalWorkspaceLink } from "../geometryFeedback/signalDeepLink";
import { appendRetrospectiveCandles, verifiedPrecedingCandles, projectVerifiedSignalOverlay, selectSignalOverlayForAccount, linkedSignalOverlayEligible, projectReviewSignalGeometry, restoreSavedSignalCorrection, type RetrospectiveOhlc } from "../geometryFeedback/signalChartBridge";
import type { OwnerChartDraftV3, OwnerSignalDraft } from "../geometryFeedback/ownerSignalDraft";
import { isEditorReviewPattern, matchesStoredGeometryReview, type GeometryReviewDraft, type TimestampDrawing } from "../geometryFeedback/geometryReviewDraft";
import type { Candle } from "../contracts/marketData";
import type { LiveMarketCommandRequest, PaperOpenPosition } from "../contracts/trading";
import { createLiveMarketAction } from "../orders/liveMarketCommand";
import type { RobotTradeMarker } from "../chart/robotTradeMarkers";
import { editorEpisodeTradeMarkers } from "../replay/paperEpisodeFacts";
import { useMainExecutionHistory } from "../accountWorkspace/manualMainReadProjection";
import { parseRobotPositionOrigin, type RobotPositionOrigin } from "../autopilot/robotPositionOrigin";
import { useRobotSignalGeometry } from "../autopilot/useRobotSignalGeometry";
import { RobotExecutionJournal } from "../components/RobotExecutionJournal";
import type { DrawingObject } from "../chart/drawingModel";
import {
  createLimitDraft,
  type LimitDraftAction,
  EMPTY_LIMIT_DRAFT_STATE,
  limitDraftReducer,
  normalizeLimitDraftPrice,
} from "../orders/limitDraft";
import {
  type LimitInteractionIntent,
  limitDraftVolumeUsdt,
  sideDraftVolumesValid,
} from "../orders/limitInteractionCore";
import { PaperLimitDraftSubmitController } from "../orders/limitDraftSubmission";
import { LiveLimitDraftSubmitController } from "../orders/liveLimitDraftSubmission";
import {
  LiveLimitOrderMutationController,
  PaperLimitOrderMutationController,
} from "../orders/limitOrderMutationSubmission";
import {
  DomLimitPlacementController,
  normalizedPaperLimitCreatePrice,
  type PaperLimitCreateIntent,
} from "../orders/paperLimitCreate";
import { projectPaperLimitOrders } from "../orders/paperLimitProjection";
import { projectLiveLimitOrders } from "../orders/liveLimitCommand";
import { isValidSelectedVolume, updateSelectedVolume } from "../orders/selectedVolume";
import {
  authoritativeStopPrice,
  authoritativeTakePrice,
  paperStateNeedsPolling,
  shouldClearStopDraft,
  stopDraftReducer,
} from "../orders/stopDraft";
import {
  loadStopPreset,
  loadTakePreset,
  protectionPercentFromPrice,
  saveStopPreset,
  saveTakePreset,
  shouldCloseStopSettings,
  stopPriceFromPercent,
  takePriceFromPercent,
} from "../orders/stopPreset";
import { PaperProtectionMutationController } from "../orders/paperProtectionMutationSubmission";
import { LiveProtectionMutationController } from "../orders/liveProtectionMutationSubmission";
import { projectLiveProtectionPosition } from "../orders/liveProtectionProjection";
import {
  isSignalTakeProposalHandled,
  markSignalTakeProposalHandled,
  readScannerSignalContext,
  shouldClearSignalTakeProposal,
  signalTakeProposalPrice,
} from "../orders/signalTakeProposal";
import {
  domSelectionRequiresMarket,
  executePaperMarketCommand,
} from "../orders/paperMarketCommand";
import {
  paperTradingStore,
  usePaperTrading,
} from "../paperTrading/paperTradingStore";

const sameProtectionPrice = (left: string | null, right: string | null) => {
  if (left === null || right === null) return left === right;
  const a = Number(left);
  const b = Number(right);
  return Number.isFinite(a) && Number.isFinite(b) && a === b;
};

export function App() {
  const [launchSearch, setLaunchSearch] = useState(() => window.location.search);
  const launchLink = useMemo(() => parseSignalWorkspaceLink(launchSearch), [launchSearch]);
  useEffect(() => {
    // Telegram can resume an existing Mini App document with a new signal URL.
    // Observe URL changes; never infer a destination from an invalid link.
    const refreshLaunchSearch = () => {
      setLaunchSearch((current) => current === window.location.search ? current : window.location.search);
    };
    window.addEventListener("popstate", refreshLaunchSearch);
    window.addEventListener("pageshow", refreshLaunchSearch);
    window.addEventListener("focus", refreshLaunchSearch);
    document.addEventListener("visibilitychange", refreshLaunchSearch);
    // Telegram may reactivate a minimized Mini App without firing DOM focus/pageshow.
    // Re-read the URL, not an unverified Telegram payload or stale symbol.
    const webApp = window.Telegram?.WebApp;
    webApp?.onEvent?.("activated", refreshLaunchSearch);
    return () => {
      webApp?.offEvent?.("activated", refreshLaunchSearch);
      window.removeEventListener("popstate", refreshLaunchSearch);
      window.removeEventListener("pageshow", refreshLaunchSearch);
      window.removeEventListener("focus", refreshLaunchSearch);
      document.removeEventListener("visibilitychange", refreshLaunchSearch);
    };
  }, []);
  // Explicit Telegram mode determines the destination; signal identity only supplies context.
  const [mode, setMode] = useState<WorkspaceMode>(
    launchLink?.mode ?? "TERMINAL",
  );
  const [robotPositions, setRobotPositions] = useState<PaperOpenPosition[] | null>(null);
  const [robotMarkers, setRobotMarkers] = useState<{
    symbol: string; tradeId: string; markers: RobotTradeMarker[]; origin: RobotPositionOrigin | null;
  } | null>(null);
  const [loadedFrozenSignal, setFrozenSignal] = useState<{
    launch: SignalWorkspaceLink;
    candles: Candle[];
    sourceCandles: Candle[];
    sourceBoundaries: TimestampDrawing[];
    context: { asOfMs: number; barsSha256: string } | null;
    referenceDrawings: DrawingObject[];
    editableDrawings: DrawingObject[];
    signalId: string;
    originalPattern: string | null;
    mirrorOriginLabel: string | null;
    mirrorRoleLabel: string | null;
    snapshotRevision: string;
    barsSha256: string;
    savedReviewId: string | null;
    savedReviewLabel: GeometryReviewDraft["label"] | null;
    savedCorrectedPattern: GeometryReviewDraft["corrected_pattern"] | null;
    savedReviewNote: string | null;
  } | null>(null);
  // A render after navigation must never display the previous launch's source,
  // even before the new effect runs or if the new archive lookup fails.
  const frozenSignal = loadedFrozenSignal?.launch === launchLink ? loadedFrozenSignal : null;
  const [geometryReceipt, setGeometryReceipt] = useState<{
    launch: SignalWorkspaceLink; status: "unavailable" | "ready";
  } | null>(null);
  const frozenGeometryStatus = geometryReceipt?.launch === launchLink
    ? geometryReceipt.status : "loading";
  const [showCurrentEditorChart, setShowCurrentEditorChart] = useState(false);
  const [ownerChartCandles, setOwnerChartCandles] = useState<Candle[] | null>(null);
  const [ownerChartError, setOwnerChartError] = useState("");
  useEffect(() => {
    const link = launchLink;
    setShowCurrentEditorChart(false);
    setOwnerChartCandles(null);
    setOwnerChartError("");
    setFrozenSignal(null);
    setGeometryReceipt(null);
    if (!link || !link.signalId) return;
    const controller = new AbortController();
    const load = async () => {
      try {
        const response = await fetch(
          `/api/workspace/signal-geometry?signal_id=${encodeURIComponent(link.signalId!)}`,
          { signal: controller.signal, credentials: "same-origin" },
        );
        if (!response.ok) throw new Error("Source snapshot not found");
        const payload = await response.json();
        const snapshot = payload.snapshot;
        const expectedTimeframe = ({ "15s": "15s", "1m": "1", "5m": "5", "15m": "15", "1h": "60", "1d": "D" } as Record<string, string>)[link.timeframe];
        if (!payload.ok || !snapshot || snapshot.signal_id !== link.signalId ||
            snapshot.symbol !== link.symbol || String(snapshot.timeframe) !== expectedTimeframe)
          throw new Error("Source identity mismatch");
        if (!Array.isArray(snapshot.bars) || !Array.isArray(snapshot.boundaries))
          throw new Error("Incomplete immutable geometry");
        const candles: Candle[] = snapshot.bars.map((bar: {
          open_time_ms: number; open: number; high: number; low: number; close: number;
        }) => ({
          time: new Date(bar.open_time_ms).toISOString(),
          open: bar.open, high: bar.high, low: bar.low, close: bar.close,
        }));
        const boundaries: TimestampDrawing[] = snapshot.boundaries.map((line: {
          boundary_id: string; kind: "ray" | "segment" | "horizontal" | "horizontal-ray";
          anchors: { bar_open_time_ms: number; price: number }[];
        }) => ({ id: line.boundary_id, type: line.kind, anchors: line.anchors }));
        if (typeof payload.snapshot_revision !== "string" || !/^[0-9a-f]{64}$/i.test(payload.snapshot_revision)
            || typeof payload.bars_sha256 !== "string" || !/^[0-9a-f]{64}$/i.test(payload.bars_sha256))
          throw new Error("Frozen snapshot provenance is unavailable");
        const savedReview = payload.latest_review as {
          review_id?: string;
          retrospective_bars?: RetrospectiveOhlc[];
          submission?: {
            context_as_of_ms?: number;
            context_bars_sha256?: string;
            signal_id?: string; snapshot_revision?: string; bars_sha256?: string;
            label?: GeometryReviewDraft["label"]; note?: string;
            corrected_pattern?: string;
            corrected_boundaries?: Array<{
              boundary_id: string; kind: TimestampDrawing["type"]; anchors: TimestampDrawing["anchors"];
            }>;
          };
        } | null;
        const savedReviewLabel = savedReview?.submission?.label ?? null;
        const restoredPattern = savedReview?.submission?.corrected_pattern;
        if (savedReview && (
          typeof savedReview.review_id !== "string"
          || !/^[0-9a-f]{64}$/i.test(savedReview.review_id)
          || savedReview.submission?.signal_id !== link.signalId
          || savedReview.submission?.snapshot_revision !== payload.snapshot_revision
          || savedReview.submission?.bars_sha256 !== payload.bars_sha256
          || !["CONFIRMED", "GEOMETRY_CORRECTED", "PATTERN_CORRECTED", "FALSE_POSITIVE", "UNCERTAIN"].includes(savedReviewLabel ?? "")
          || (savedReview.submission?.corrected_pattern !== undefined
            && !isEditorReviewPattern(savedReview.submission.corrected_pattern))
          || (savedReviewLabel === "PATTERN_CORRECTED"
            && !isEditorReviewPattern(savedReview.submission?.corrected_pattern))
          || typeof savedReview.submission?.note !== "string"
          || savedReview.submission.note.length > 1024
        )) throw new Error("Saved review does not match source signal");
        const savedContext = savedReview?.submission?.context_as_of_ms !== undefined
          ? {
              asOfMs: savedReview.submission.context_as_of_ms,
              barsSha256: savedReview.submission.context_bars_sha256 ?? "",
            }
          : null;
        if ((savedContext && (!/^[0-9a-f]{64}$/i.test(savedContext.barsSha256) ||
              !Array.isArray(savedReview?.retrospective_bars))) ||
            (!savedContext && savedReview?.retrospective_bars))
          throw new Error("Invalid saved retrospective context");
        const reviewCandles = savedContext
          ? appendRetrospectiveCandles(
              candles, savedReview?.retrospective_bars ?? [],
              snapshot.timeframe, savedContext.asOfMs,
            )
          : candles;
        const legacyIds = savedReviewLabel === "GEOMETRY_CORRECTED" &&
          Array.isArray(savedReview?.submission?.corrected_boundaries)
          ? savedReview.submission.corrected_boundaries.filter((line) => line.kind === "horizontal-ray")
            .map((line) => line.boundary_id)
          : [];
        const projected = projectReviewSignalGeometry(boundaries, candles, legacyIds);
        let editableDrawings = projected.editableDrawings;
        if (savedReviewLabel === "GEOMETRY_CORRECTED") {
          if (!Array.isArray(savedReview?.submission?.corrected_boundaries))
            throw new Error("Saved correction does not match source signal");
          const reviewedLines: TimestampDrawing[] = savedReview.submission.corrected_boundaries.map((line) => ({
            id: line.boundary_id, type: line.kind, anchors: line.anchors,
          }));
          editableDrawings = restoreSavedSignalCorrection(
            projected.referenceDrawings, reviewedLines, reviewCandles,
          );
        }
        if (!controller.signal.aborted) {
          setFrozenSignal({
            launch: link,
            candles: reviewCandles, sourceCandles: candles,
            sourceBoundaries: boundaries, context: savedContext,
            ...projected, editableDrawings, signalId: link.signalId!,
            originalPattern: typeof payload.original_pattern === "string" && payload.original_pattern.trim()
              ? payload.original_pattern.trim() : null,
            mirrorOriginLabel: typeof payload.mirror_origin_label === "string" && payload.mirror_origin_label.trim()
              ? payload.mirror_origin_label : null,
            mirrorRoleLabel: typeof payload.mirror_role_label === "string" && payload.mirror_role_label.trim()
              ? payload.mirror_role_label : null,
            snapshotRevision: payload.snapshot_revision, barsSha256: payload.bars_sha256,
            savedReviewId: typeof savedReview?.review_id === "string" ? savedReview.review_id : null,
            savedReviewLabel,
            savedCorrectedPattern: isEditorReviewPattern(restoredPattern) ? restoredPattern : null,
            savedReviewNote: savedReview?.submission?.note ?? null,
          });
          setGeometryReceipt({ launch: link, status: "ready" });
        }
      } catch {
        // No live-candle refit or symbol-only fallback for missing source lines.
        if (!controller.signal.aborted) setGeometryReceipt({ launch: link, status: "unavailable" });
      }
    };
    void load();
    return () => controller.abort();
  }, [launchLink]);
  const [editorEpisodeReceipt, setEditorEpisodeReceipt] = useState<{
    launch: SignalWorkspaceLink; snapshotRevision: string; markers: RobotTradeMarker[] | null;
  } | null>(null);
  const editorEpisodeSnapshot = frozenSignal?.snapshotRevision;
  useEffect(() => {
    const link = launchLink;
    setEditorEpisodeReceipt(null);
    if (link?.mode !== "EDITOR" || !link.signalId || !link.episode || !editorEpisodeSnapshot) return;
    const controller = new AbortController();
    const { episodeId, revision } = link.episode;
    void (async () => {
      let markers: RobotTradeMarker[] | null = null;
      try {
        const response = await fetch(marketApiRoutes.diaryEpisodeFacts("paper", "ROBOT", episodeId, revision),
          { cache: "no-store", credentials: "same-origin", signal: controller.signal });
        if (response.ok) markers = editorEpisodeTradeMarkers(await response.json(), {
          episodeId, revision, symbol: link.symbol, signalId: link.signalId!,
          snapshotRevision: editorEpisodeSnapshot,
        });
      } catch { /* No inferred executions or fallback to the selected account. */ }
      if (!controller.signal.aborted)
        setEditorEpisodeReceipt({ launch: link, snapshotRevision: editorEpisodeSnapshot, markers });
    })();
    return () => controller.abort();
  }, [launchLink, editorEpisodeSnapshot]);
  const editorEpisode = editorEpisodeReceipt?.launch === launchLink &&
    editorEpisodeReceipt.snapshotRevision === editorEpisodeSnapshot ? editorEpisodeReceipt : null;
  const [accountOpen, setAccountOpen] = useState(false);
  const [marketSidePanelOpen, setMarketSidePanelOpen] = useState(true);
  const [domCompression, setDomCompression] = useState(3);
  const [domViewportGeometry, setDomViewportGeometry] = useState<DomViewportGeometry>({
    visibleRows: DOM_VISIBLE_ROWS,
    rowHeightPx: DOM_ROW_HEIGHT_REM * 16,
    viewportHeightPx: DOM_ROW_HEIGHT_REM * 16 * DOM_VISIBLE_ROWS,
  });
  const [timeframe, setTimeframe] = useState<ChartTimeframe>(launchLink?.timeframe ?? "5m");
  const [instruments, setInstruments] = useState<string[]>([]);
  const [workspaceSwitchError, setWorkspaceSwitchError] = useState<WorkspaceSemanticFailure | null>(null);
  const workspaceSwitchAttempt = useRef(0);
  const navigationTiming = useRef<WorkspaceNavigationTiming | null>(null);
  const [navigationTimingOutput, setNavigationTimingOutput] = useState<string | null>(null);
  const [coldLaunch] = useState<ColdLaunchTiming | null>(() => {
    if (!launchLink || launchLink.mode === "EDITOR") return null;
    const navigation = performance.getEntriesByType("navigation")[0] as PerformanceNavigationTiming | undefined;
    const bootAt = performance.now();
    let recentLogin: string | null = null;
    try {
      if (navigation?.type === "navigate")
        recentLogin = recentLoginTimingText(sessionStorage.getItem(LOGIN_TIMING_KEY), performance.timeOrigin);
    } catch { /* Optional diagnostics must not block launch. */ }
    return {
      recentLogin,
      symbol: launchLink.symbol, interval: BYBIT_INTERVAL_BY_TIMEFRAME[launchLink.timeframe],
      mode: launchLink.mode,
      bootAt,
      responseAt: navigation && navigation.responseStart > 0 && navigation.responseStart <= bootAt
        ? navigation.responseStart : null,
      activation: "pending",
    };
  });
  useEffect(() => {
    try { sessionStorage.removeItem(LOGIN_TIMING_KEY); } catch { /* Optional diagnostics. */ }
  }, []);
  const coldTiming = useRef(coldLaunch);
  const [coldOutput, setColdOutput] = useState<string | null>(() => coldLaunch ? coldLaunchTimingText(coldLaunch) : null);
  const [positionSide, setPositionSide] = useState<"Long" | "Short" | "Flat">("Flat");
  const [positionAverageEntry, setPositionAverageEntry] = useState<number | null>(null);
  const [selectedVolumes, setSelectedVolumes] = useState({ Buy: "", Sell: "" });
  const [limitSubmissionFeedback, setLimitSubmissionFeedback] = useState<string | null>(null);
  const selectedVolumeWorkspaceKey = useRef<string | null>(null);
  const [fastLimitIntent, setFastLimitIntent] = useState<(LimitInteractionIntent & { authorityKey: string }) | null>(null);
  const [liveMarketGesture, setLiveMarketGesture] = useState<LiveMarketCommandRequest | null>(null);
  const [limitDraftState, rawDispatchLimitDraft] = useReducer(
    limitDraftReducer,
    EMPTY_LIMIT_DRAFT_STATE,
  );
  const [stopDraft, dispatchStopDraft] = useReducer(stopDraftReducer, null);
  const [takeDraft, dispatchTakeDraft] = useReducer(stopDraftReducer, null);
  const [stopPresetPercent, setStopPresetPercent] = useState(loadStopPreset);
  const [takePresetPercent, setTakePresetPercent] = useState(loadTakePreset);
  const [scannerSignal] = useState(readScannerSignalContext);
  const [protectionSettings, setProtectionSettings] = useState<{
    leg: "STOP" | "TAKE"; symbol: string;
  } | null>(null);
  const limitSubmitController = useRef(new PaperLimitDraftSubmitController());
  const liveLimitSubmitController = useRef(new LiveLimitDraftSubmitController());
  const paperLimitOrderMutationController = useRef(new PaperLimitOrderMutationController());
  const liveLimitOrderMutationController = useRef(new LiveLimitOrderMutationController());
  const paperProtectionMutationController = useRef(new PaperProtectionMutationController());
  const liveProtectionMutationController = useRef(new LiveProtectionMutationController());
  const limitMutationAuthorityKey = useRef<string | null>(null);
  const protectionMutationAuthorityKey = useRef<string | null>(null);
  const domLimitController = useRef(new DomLimitPlacementController());
  const [ladderCenterPrice, setLadderCenterPrice] = useState<number | null>(
    null,
  );
  const market = useMarketData();
  const tradingSymbol = market.book.symbol;
  useEffect(() => {
    const timing = coldTiming.current;
    if (!timing || mode !== timing.mode || BYBIT_INTERVAL_BY_TIMEFRAME[timeframe] !== timing.interval
        || !matchesColdLaunchSnapshot(timing, market)) return;
    if (timing.snapshotAt === undefined) {
      timing.snapshotAt = performance.now();
      setColdOutput(coldLaunchTimingText(timing));
    }
    let secondFrame = 0;
    const firstFrame = requestAnimationFrame(() => {
      secondFrame = requestAnimationFrame(() => {
        if (coldTiming.current !== timing || !matchesColdLaunchSnapshot(timing, marketDataStore.getSnapshot())) return;
        coldTiming.current = null;
        const transport = marketDataStore.getNavigationTransportTiming?.();
        setColdOutput(coldLaunchTimingText(timing, performance.now()) + (transport ? ` · ${transport}` : ""));
      });
    });
    return () => { cancelAnimationFrame(firstFrame); cancelAnimationFrame(secondFrame); };
  }, [mode, timeframe, tradingSymbol, market.workspace?.generation, market.workspace?.interval, market.workspace?.state, market.source, market.candles.length > 0, coldOutput]);
  // Observe the already-accepted market snapshot, not an unvalidated socket event.
  useEffect(() => marketDataStore.subscribe(() => {
    const timing = navigationTiming.current;
    if (!timing || timing.snapshotAt !== undefined || !matchesNavigationSnapshot(timing, marketDataStore.getSnapshot())) return;
    timing.snapshotAt = performance.now();
    setNavigationTimingOutput(navigationTimingText(timing));
  }), []);
  useEffect(() => {
    const timing = navigationTiming.current;
    if (mode !== "TERMINAL" || !timing || timing.snapshotAt === undefined
        || !matchesNavigationSnapshot(timing, marketDataStore.getSnapshot())
        || tradingSymbol !== timing.symbol || market.workspace?.generation !== timing.ack?.generation
        || market.workspace?.interval !== timing.interval || BYBIT_INTERVAL_BY_TIMEFRAME[timeframe] !== timing.interval) return;
    // Two frame callbacks after React committed the matching chart props.
    // This is a frame opportunity, not a claim of physical screen paint.
    let secondFrame = 0;
    const firstFrame = requestAnimationFrame(() => {
      secondFrame = requestAnimationFrame(() => {
        if (navigationTiming.current !== timing) return;
        const transport = marketDataStore.getNavigationTransportTiming?.();
        const text = navigationTimingText(timing, performance.now()) + (transport ? ` · ${transport}` : "");
        navigationTiming.current = null;
        setNavigationTimingOutput(text);
      });
    });
    return () => { cancelAnimationFrame(firstFrame); cancelAnimationFrame(secondFrame); };
  }, [mode, timeframe, tradingSymbol, market.workspace?.generation, market.workspace?.interval, navigationTimingOutput]);
  // Keep verified Scanner source rays and saved Editor corrections in the
  // current-candle view of the SAME linked signal/symbol/timeframe. Never
  // reinterpret a source pivot using a nearby candle or another ticker.
  const currentSignalOverlay = useMemo(() => {
    if (!launchLink?.signalId || !frozenSignal
        || frozenSignal.signalId !== launchLink.signalId || tradingSymbol !== launchLink.symbol)
      return null;
    try {
      return projectVerifiedSignalOverlay(
        frozenSignal.sourceBoundaries, frozenSignal.candles,
        frozenSignal.editableDrawings, market.candles, frozenSignal.sourceCandles,
      );
    } catch {
      return null; // The current feed may not contain the archived pivot candles.
    }
  }, [launchLink, frozenSignal, tradingSymbol, timeframe, market.candles]);
  const editorCurrentOverlay = useMemo(() => {
    if (!launchLink?.signalId || !frozenSignal
        || frozenSignal.signalId !== launchLink.signalId || tradingSymbol !== launchLink.symbol)
      return null;
    if (!ownerChartCandles) return currentSignalOverlay;
    try {
      return projectVerifiedSignalOverlay(
        frozenSignal.sourceBoundaries, frozenSignal.candles,
        frozenSignal.editableDrawings, ownerChartCandles, frozenSignal.sourceCandles,
      );
    } catch {
      return null;
    }
  }, [launchLink, frozenSignal, tradingSymbol, timeframe, ownerChartCandles, currentSignalOverlay]);
  const { paperState, pendingActions } = usePaperTrading(tradingSymbol);
  const accountWorkspace = useAccountWorkspace(tradingSymbol);
  const modeAccountSelection = useModeAccountSelection();
  const selectedModeAccountId = mode === "AUTOPILOT"
    ? modeAccountSelection.preferences.AUTOPILOT : modeAccountSelection.preferences.TERMINAL;
  // Never use the process-global active account as authority for another mode.
  // MAIN is a separate READ-ONLY projection; all manual trading flags stay false.
  const accountProjection = mode === "EDITOR" ? accountWorkspace.projection
    : modeAccountSelection.ready && modeAccountSelection.pendingMode !== mode
      ? scopedProjection(mode, selectedModeAccountId,
          accountWorkspace.projection, modeAccountSelection.mainProjection)
      : null;
  // Keep account-specific geometry scoped. A verified immutable Box signal
  // is public market evidence; its read-only grid does not belong to an account.
  const terminalSignalDrawings = useMemo(() => {
    const eligible = linkedSignalOverlayEligible(launchLink?.mode, mode);
    if (!eligible || !currentSignalOverlay || accountWorkspace.switching ||
        !modeAccountSelection.ready || modeAccountSelection.pendingMode === mode ||
        !accountProjection?.account_id || !accountWorkspace.projection?.account_id)
      return null;
    return selectSignalOverlayForAccount(currentSignalOverlay,
      accountProjection.account_id === accountWorkspace.projection.account_id,
      mode === "TERMINAL" && timeframe === launchLink?.timeframe);
  }, [mode, launchLink, timeframe, currentSignalOverlay, accountWorkspace.switching,
      accountWorkspace.projection?.account_id, modeAccountSelection.ready,
      modeAccountSelection.pendingMode, accountProjection?.account_id]);
  const mutationsAllowed = !accountWorkspace.switching
    && accountProjection?.provider === "PAPER"
    && accountProjection.environment === "PAPER"
    && accountProjection.status === "READY";
  const liveMarketAllowed = !accountWorkspace.switching
    && accountProjection?.provider === "BYBIT"
    && accountProjection.environment === "MAINNET"
    && accountProjection.status === "READY"
    && accountProjection.read_only === false
    && accountProjection.capabilities?.market === true;
  const liveLimitAllowed = !accountWorkspace.switching
    && accountProjection?.provider === "BYBIT"
    && accountProjection.environment === "MAINNET"
    && accountProjection.status === "READY"
    && accountProjection.read_only === false
    && accountProjection.capabilities?.limit === true;
  const liveProtectionAllowed = !accountWorkspace.switching
    && accountProjection?.provider === "BYBIT"
    && accountProjection.environment === "MAINNET"
    && accountProjection.status === "READY"
    && accountProjection.read_only === false
    && accountProjection.capabilities?.stop === true
    && accountProjection.capabilities?.take === true;
  // A gesture or draft belongs to the exact terminal account, generation and symbol.
  // Never reinterpret an old MAIN confirmation as PAPER (or the reverse).
  const draftAuthorityKey = mode === "TERMINAL" && accountProjection
    && (mutationsAllowed || liveLimitAllowed)
    ? JSON.stringify([accountProjection.provider, accountProjection.account_id,
        accountProjection.session_generation, tradingSymbol])
    : null;
  const currentDraftAuthorityKey = useRef(draftAuthorityKey);
  currentDraftAuthorityKey.current = draftAuthorityKey;
  const dispatchLimitDraft = useCallback((action: LimitDraftAction) => {
    if (action.type === "begin") {
      if (!draftAuthorityKey || currentDraftAuthorityKey.current !== draftAuthorityKey
          || action.draft.symbol !== tradingSymbol) return;
      rawDispatchLimitDraft({ ...action, draft: { ...action.draft, authorityKey: draftAuthorityKey } });
    } else {
      rawDispatchLimitDraft(action);
    }
  }, [draftAuthorityKey, tradingSymbol]);
  useEffect(() => {
    setFastLimitIntent(null);
    setLiveMarketGesture(null);
    rawDispatchLimitDraft({ type: "dismiss-all" });
  }, [draftAuthorityKey]);
  const fastLimitActive = !!draftAuthorityKey
    && fastLimitIntent?.authorityKey === draftAuthorityKey;
  const liveAuthoritySnapshot = useRef({
    projection: accountProjection,
    limitAllowed: liveLimitAllowed,
    protectionAllowed: liveProtectionAllowed,
  });
  liveAuthoritySnapshot.current = {
    projection: accountProjection,
    limitAllowed: liveLimitAllowed,
    protectionAllowed: liveProtectionAllowed,
  };
  const currentLiveAuthority = useCallback(() => {
    const current = liveAuthoritySnapshot.current;
    return current.limitAllowed && current.projection ? {
      accountId: current.projection.account_id,
      sessionGeneration: current.projection.session_generation,
    } : null;
  }, []);
  const currentLiveProtectionAuthority = useCallback(() => {
    const current = liveAuthoritySnapshot.current;
    return current.protectionAllowed && current.projection ? {
      accountId: current.projection.account_id,
      sessionGeneration: current.projection.session_generation,
    } : null;
  }, []);
  useEffect(() => {
    const nextMutationAuthorityKey = liveLimitAllowed && accountProjection
      ? `LIVE:${accountProjection.account_id}:${accountProjection.session_generation}`
      : mutationsAllowed && accountProjection
        ? `PAPER:${accountProjection.account_id}:${accountProjection.session_generation}`
        : null;
    if (limitMutationAuthorityKey.current !== nextMutationAuthorityKey) {
      limitMutationAuthorityKey.current = nextMutationAuthorityKey;
      paperLimitOrderMutationController.current.clear();
      liveLimitOrderMutationController.current.clear();
    }
    const nextProtectionAuthorityKey = liveProtectionAllowed && accountProjection
      ? `LIVE:${accountProjection.account_id}:${accountProjection.session_generation}`
      : mutationsAllowed && accountProjection
        ? `PAPER:${accountProjection.account_id}:${accountProjection.session_generation}`
        : null;
    if (protectionMutationAuthorityKey.current !== nextProtectionAuthorityKey) {
      protectionMutationAuthorityKey.current = nextProtectionAuthorityKey;
      paperProtectionMutationController.current.clear();
      liveProtectionMutationController.current.clear();
    }
    paperTradingStore.setAccountSession(
      mutationsAllowed ? accountProjection.account_id : null,
      mutationsAllowed ? accountProjection.session_generation : null,
    );
  }, [
    accountProjection?.account_id,
    accountProjection?.session_generation,
    liveLimitAllowed,
    liveProtectionAllowed,
    mutationsAllowed,
  ]);
  const applyPaperStateForSession = paperTradingStore.captureApplyPaperState();
  const currentPaperState =
    mutationsAllowed && paperState?.symbol === tradingSymbol ? paperState : null;
  // A Robot trade association alone is not enough: verify the live PAPER
  // projection agrees before labelling any position or its protection as Robot.
  const robotPosition = mode === "AUTOPILOT" && accountProjection?.provider === "PAPER" &&
    accountProjection.environment === "PAPER" && currentPaperState?.ok
    ? robotPositions?.find((p) =>
        p.symbol === tradingSymbol && typeof p.robot_trade_id === "string" && p.robot_trade_id.length > 0 &&
        p.position_side === currentPaperState.position_side &&
        Number.isFinite(Number(p.position_quantity)) && Number(p.position_quantity) > 0 &&
        Number(p.position_quantity) === Number(currentPaperState.position_quantity),
      ) ?? null
    : null;
  // Read-only snapshot of EXACTLY the same TradeMarkers used by Telegram
  // position cards. Never infer Robot executions from OHLC or generic Diary.
  const activeRobotTradeId = robotPosition?.robot_trade_id ?? null;
  const robotGeometry = useRobotSignalGeometry({
    observing: mode === "AUTOPILOT" && robotPosition !== null,
    tradeId: activeRobotTradeId,
    symbol: tradingSymbol,
    markers: robotMarkers,
    timeframe,
    candles: market.candles,
  });
  useEffect(() => {
    setRobotMarkers(null);
    if (mode !== "AUTOPILOT" || !activeRobotTradeId || !robotPosition) return;
    const controller = new AbortController();
    const symbol = robotPosition.symbol, tradeId = activeRobotTradeId;
    let pending = false;

    const refreshMarkers = async () => {
      if (pending || controller.signal.aborted) return;
      pending = true;
      try {
        const response = await fetch(
          `/api/robot/position-markers?symbol=${encodeURIComponent(symbol)}&trade_id=${encodeURIComponent(tradeId)}`,
          { signal: controller.signal },
        );
        if (!response.ok) throw new Error("Robot marker projection unavailable");
        const result = await response.json() as {
          ok?: boolean; account_id?: string; source?: string; symbol?: string;
          trade_id?: string; markers?: RobotTradeMarker[]; origin?: unknown;
        };
        if (result.ok !== true || result.account_id !== "paper" ||
            result.source !== "robot_position_view.TradeMarker" ||
            result.symbol !== symbol || result.trade_id !== tradeId ||
            !Array.isArray(result.markers))
          throw new Error("Robot marker identity unproven");
        if (!controller.signal.aborted)
          setRobotMarkers({ symbol, tradeId, markers: result.markers, origin: parseRobotPositionOrigin(result.origin) });
      } catch {
        // Fail closed: stale entry/fill markers cannot masquerade as live facts.
        if (!controller.signal.aborted) setRobotMarkers(null);
      } finally {
        pending = false;
      }
    };
    void refreshMarkers();
    // Reuse the existing Robot read-only projection for new fills and
    // average-entry changes. No trading request or Telegram poller is added.
    const timer = window.setInterval(() => { void refreshMarkers(); }, 8_000);
    return () => {
      window.clearInterval(timer);
      controller.abort();
    };
  }, [mode, activeRobotTradeId, robotPosition?.symbol]);

  const mainChartAccountId = mode === "TERMINAL" && !accountWorkspace.switching
    && accountProjection?.provider === "BYBIT" && accountProjection.environment === "MAINNET"
    && ["READY", "READ_ONLY"].includes(accountProjection.status)
    ? accountProjection.account_id : null;
  const mainChartPosition = mainChartAccountId !== null
    ? projectLiveProtectionPosition(accountProjection, tradingSymbol) : null;
  const mainProtectionDisplayOnly = mainChartAccountId !== null && !liveProtectionAllowed;
  const mainLimitDisplayOnly = mainChartAccountId !== null && !liveLimitAllowed;
  const mainExecutionHistory = useMainExecutionHistory(mainChartAccountId, tradingSymbol);
  const liveProtectionPosition = liveProtectionAllowed
    ? projectLiveProtectionPosition(accountProjection, tradingSymbol)
    : null;
  const protectionPositionSide = currentPaperState?.ok
    ? currentPaperState.position_side
    : liveProtectionPosition?.side ?? "Flat";
  const protectionAverageEntry = currentPaperState?.ok
    ? currentPaperState.average_entry
    : liveProtectionPosition?.averageEntry ?? null;
  useEffect(() => {
    if (mutationsAllowed) return;
    dispatchStopDraft({ type: "clear" });
    dispatchTakeDraft({ type: "clear" });
    setProtectionSettings(null);
    setPositionSide("Flat");
    setPositionAverageEntry(null);
  }, [accountProjection?.account_id, accountProjection?.session_generation, mutationsAllowed]);
  useEffect(() => {
    const controller = new AbortController();
    void fetch(marketApiRoutes.instruments, { signal: controller.signal })
      .then((response) => response.ok ? response.json() : Promise.reject())
      .then((payload: { instruments?: Array<{ symbol?: string }> }) => {
        setInstruments((payload.instruments ?? []).flatMap((item) =>
          typeof item.symbol === "string" ? [item.symbol] : []));
      })
      .catch(() => {});
    return () => controller.abort();
  }, []);
  const switchWorkspaceSymbol = useCallback(async (nextSymbol: string, measureMainPosition = false, initialLaunch = false) => {
    const cold = initialLaunch ? coldTiming.current : null;
    if (!initialLaunch && coldTiming.current) {
      coldTiming.current = null;
      setColdOutput(null);
    }
    // Even a switch back to the currently visible symbol invalidates a pending
    // older request, whose delayed ACK must not select a stale signal.
    const attempt = ++workspaceSwitchAttempt.current;
    navigationTiming.current = null;
    setNavigationTimingOutput(null);
    if (nextSymbol === tradingSymbol) {
      if (cold) {
        cold.activation = "not-required";
        setColdOutput(coldLaunchTimingText(cold));
      }
      return;
    }
    const timing: WorkspaceNavigationTiming | null = measureMainPosition ? {
      symbol: nextSymbol.trim().toUpperCase(), interval: BYBIT_INTERVAL_BY_TIMEFRAME[timeframe],
      startedAt: performance.now(),
    } : null;
    if (timing) {
      navigationTiming.current = timing;
      setNavigationTimingOutput(navigationTimingText(timing));
    }
    if (cold) cold.requestAt = performance.now();
    const result = await requestWorkspaceActivation(nextSymbol, marketApiRoutes.workspaceSymbol);
    if (attempt !== workspaceSwitchAttempt.current) return;
    if (!result.ok) {
      if (cold && coldTiming.current === cold) {
        cold.activation = "failed";
        setColdOutput(coldLaunchTimingText(cold));
        coldTiming.current = null;
      }
      setWorkspaceSwitchError(result.error);
      if (timing && navigationTiming.current === timing) {
        navigationTiming.current = null;
        setNavigationTimingOutput(`${timing.symbol} · ошибка ACK через ${Math.round(performance.now() - timing.startedAt)} мс`);
      }
      return;
    }
    setWorkspaceSwitchError(null);
    setFastLimitIntent(null);
    rawDispatchLimitDraft({ type: "dismiss-all" });
    dispatchStopDraft({ type: "clear" });
    dispatchTakeDraft({ type: "clear" });
    setProtectionSettings(null);
    setLadderCenterPrice(null);
    setPositionSide("Flat");
    setPositionAverageEntry(null);
    if (timing && navigationTiming.current === timing) {
      timing.ack = { generation: result.generation, at: performance.now() };
      setNavigationTimingOutput(navigationTimingText(timing));
    }
    if (cold && coldTiming.current === cold) {
      cold.activation = "ack";
      cold.ackAt = performance.now();
      cold.generation = result.generation;
      setColdOutput(coldLaunchTimingText(cold));
    }
    setMarketSymbol(result.symbol, result.generation);
  }, [tradingSymbol, timeframe]);
  const lastAppliedLaunchSearch = useRef<string | null>(null);
  useEffect(() => {
    if (!launchLink || lastAppliedLaunchSearch.current === launchSearch) return;
    const initialLaunch = lastAppliedLaunchSearch.current === null
      && launchLink.symbol === coldTiming.current?.symbol
      && BYBIT_INTERVAL_BY_TIMEFRAME[launchLink.timeframe] === coldTiming.current?.interval;
    lastAppliedLaunchSearch.current = launchSearch;
    setMode(launchLink.mode);
    setTimeframe(launchLink.timeframe);
    setMarketTimeframe(launchLink.timeframe);
    void switchWorkspaceSymbol(launchLink.symbol, false, initialLaunch);
  }, [launchLink, launchSearch, switchWorkspaceSymbol]);
  useEffect(() => {
    const oneWvUsdt = accountProjection?.one_wv_usdt ?? currentPaperState?.one_wv_usdt ?? null;
    if (!accountProjection || !oneWvUsdt || !isValidSelectedVolume(oneWvUsdt)) return;
    // MAIN refresh_generation is snapshot freshness, not a new user sizing workspace.
    const workspaceKey = accountProjection.provider === "BYBIT"
      ? `MAIN:${accountProjection.account_id}:${tradingSymbol}`
      : `${accountProjection.account_id}:${accountProjection.session_generation}:${tradingSymbol}`;
    if (selectedVolumeWorkspaceKey.current === workspaceKey) return;
    selectedVolumeWorkspaceKey.current = workspaceKey;
    setSelectedVolumes({ Buy: oneWvUsdt, Sell: oneWvUsdt });
  }, [accountProjection, currentPaperState, tradingSymbol]);
  const activeLimitOrders = currentPaperState?.ok
    ? currentPaperState.active_limit_orders
    : liveLimitAllowed && accountProjection
      ? projectLiveLimitOrders(accountProjection.orders, tradingSymbol)
      : [];
  // Observation uses the verified selected MAIN projection; mutation inventory remains gated.
  const displayedLimitOrders = mainLimitDisplayOnly && accountProjection
    ? projectLiveLimitOrders(accountProjection.orders, tradingSymbol)
    : activeLimitOrders;
  const activeStopPrice = currentPaperState?.ok
    ? authoritativeStopPrice(currentPaperState)
    : liveProtectionPosition?.stopLoss ?? null;
  const activeTakePrice = currentPaperState?.ok
    ? authoritativeTakePrice(currentPaperState)
    : liveProtectionPosition?.takeProfit ?? null;
  const domOwnOrders = useMemo(
    () => projectPaperLimitOrders(displayedLimitOrders, tradingSymbol),
    [displayedLimitOrders, tradingSymbol],
  );
  const bestBid = market.book.bids[0]?.price;
  const bestAsk = market.book.asks[0]?.price;
  const sizingReferencePrice =
    bestBid !== undefined && bestAsk !== undefined
      ? String((bestBid + bestAsk) / 2)
      : "0";
  const liveMidPrice =
    bestBid !== undefined && bestAsk !== undefined
      ? (bestBid + bestAsk) / 2
      : null;

  useEffect(() => {
    if (market.book.health !== "READY") return;
    setLadderCenterPrice(
      (current) => current ?? recommendedLadderCenter(market.book),
    );
  }, [market.book]);

  const refreshPaperState = paperTradingStore.refresh;

  useEffect(() => {
    if (mode === "TERMINAL" || (mode === "AUTOPILOT" && mutationsAllowed))
      void refreshPaperState();
  }, [mode, mutationsAllowed, refreshPaperState]);

  useEffect(() => {
    if (mode !== "TERMINAL" && (mode !== "AUTOPILOT" || !mutationsAllowed)) return;

    if (!paperStateNeedsPolling(paperState)) return;
    const timer = window.setInterval(() => {
      void refreshPaperState();
    }, 2_000);

    return () => window.clearInterval(timer);
  }, [mode, mutationsAllowed, paperState, refreshPaperState]);

  useEffect(() => {
    const protectionUnavailable = !mutationsAllowed && !liveProtectionAllowed;
    const clearForLive = liveProtectionAllowed && liveProtectionPosition === null;
    if (
      shouldClearStopDraft(stopDraft, currentPaperState, tradingSymbol)
      || (stopDraft !== null && (
        stopDraft.symbol !== tradingSymbol || clearForLive || protectionUnavailable
      ))
    ) {
      dispatchStopDraft({ type: "clear" });
    }
    if (
      shouldClearStopDraft(takeDraft, currentPaperState, tradingSymbol)
      || (takeDraft !== null && (
        takeDraft.symbol !== tradingSymbol || clearForLive || protectionUnavailable
      ))
    ) {
      dispatchTakeDraft({ type: "clear" });
    }
    const closePaperSettings = shouldCloseStopSettings(
      protectionSettings?.symbol ?? null, currentPaperState, tradingSymbol,
    );
    const closeLiveSettings = liveProtectionAllowed
      && protectionSettings !== null
      && (protectionSettings.symbol !== tradingSymbol || liveProtectionPosition === null);
    const closeUnavailableSettings = protectionUnavailable && protectionSettings !== null;
    if (closePaperSettings || closeLiveSettings || closeUnavailableSettings) {
      setProtectionSettings(null);
    }
  }, [
    currentPaperState,
    liveProtectionAllowed,
    liveProtectionPosition,
    mutationsAllowed,
    protectionSettings,
    stopDraft,
    takeDraft,
    tradingSymbol,
  ]);

  useEffect(() => {
    if (!liveProtectionAllowed) return;
    if (stopDraft?.status === "submitting" && sameProtectionPrice(activeStopPrice, stopDraft.price)) {
      dispatchStopDraft({ type: "clear" });
    }
    if (takeDraft?.status === "submitting" && sameProtectionPrice(activeTakePrice, takeDraft.price)) {
      dispatchTakeDraft({ type: "clear" });
    }
  }, [activeStopPrice, activeTakePrice, liveProtectionAllowed, stopDraft, takeDraft]);

  useEffect(() => {
    if (takeDraft !== null || scannerSignal === null) return;
    const price = signalTakeProposalPrice({
      signal: scannerSignal,
      state: currentPaperState,
      activeTakePrice,
      presetPercent: takePresetPercent,
      tickSize: market.tickSize === null ? null : String(market.tickSize),
      workspaceSymbol: tradingSymbol,
      handled: isSignalTakeProposalHandled(scannerSignal.signalId),
    });
    if (price === null) return;
    dispatchTakeDraft({
      type: "begin-create",
      symbol: tradingSymbol,
      price,
      proposalSignalId: scannerSignal.signalId,
    });
  }, [activeTakePrice, currentPaperState, market.tickSize, scannerSignal, takeDraft, takePresetPercent, tradingSymbol]);

  useEffect(() => {
    if (
      currentPaperState?.ok && scannerSignal !== null && activeTakePrice !== null &&
      scannerSignal.symbol === tradingSymbol
    ) {
      markSignalTakeProposalHandled(scannerSignal.signalId);
    }
  }, [activeTakePrice, currentPaperState, scannerSignal, tradingSymbol]);

  useEffect(() => {
    if (!shouldClearSignalTakeProposal(
      takeDraft?.proposalSignalId, currentPaperState, tradingSymbol, activeTakePrice,
    )) return;
    dispatchTakeDraft({ type: "clear" });
  }, [activeTakePrice, currentPaperState, takeDraft?.proposalSignalId, tradingSymbol]);

  const dismissTakeDraft = useCallback(() => {
    if (takeDraft?.proposalSignalId) {
      markSignalTakeProposalHandled(takeDraft.proposalSignalId);
    }
    dispatchTakeDraft({ type: "clear" });
  }, [takeDraft]);

  useEffect(() => {
    if (!takeDraft?.proposalSignalId || takeDraft.status === "submitting") return;
    const dismissOutside = (event: PointerEvent) => {
      const target = event.target;
      if (target instanceof Element && target.closest('[data-protection-leg="TAKE"]')) return;
      markSignalTakeProposalHandled(takeDraft.proposalSignalId!);
      dispatchTakeDraft({ type: "clear" });
    };
    document.addEventListener("pointerdown", dismissOutside, true);
    return () => document.removeEventListener("pointerdown", dismissOutside, true);
  }, [takeDraft]);

  const changeTimeframe = (next: ChartTimeframe) => {
    navigationTiming.current = null;
    setNavigationTimingOutput(null);
    setTimeframe(next);
    setMarketTimeframe(next);
  };

  const createFastLimitDraft = useCallback(
    (price: string, origin: "chart-fast" | "dom-fast" = "chart-fast") => {
      if (!mutationsAllowed && !liveLimitAllowed) return;
      if (
        !fastLimitIntent || !draftAuthorityKey ||
        currentDraftAuthorityKey.current !== draftAuthorityKey ||
        fastLimitIntent.authorityKey !== draftAuthorityKey ||
        market.book.health !== "READY" ||
        market.tickSize === null ||
        !isValidSelectedVolume(fastLimitIntent.volumeUsdt)
      ) {
        return;
      }

      if (liveLimitAllowed && !mutationsAllowed) {
        // Use the same crossing-price classification as PAPER, but only
        // open the existing explicit MAIN Market confirmation.
        if (market.book.symbol !== tradingSymbol || !accountProjection ||
            bestBid === undefined || bestAsk === undefined ||
            !Number.isFinite(bestBid) || !Number.isFinite(bestAsk) ||
            bestBid <= 0 || bestAsk < bestBid) return;
        const normalizedPrice = normalizeLimitDraftPrice(
          price, String(market.tickSize), fastLimitIntent.side,
        );
        if (normalizedPrice === null) return;
        if (domSelectionRequiresMarket(fastLimitIntent.side, normalizedPrice, bestBid, bestAsk)) {
          if (!liveMarketAllowed) return;
          setLiveMarketGesture(createLiveMarketAction({
            accountId: accountProjection.account_id,
            sessionGeneration: accountProjection.session_generation,
            symbol: tradingSymbol, side: fastLimitIntent.side,
            amount: fastLimitIntent.volumeUsdt, sizingReferencePrice,
          }));
          return;
        }
      }

      dispatchLimitDraft({
        type: "begin",
        draft: createLimitDraft({
          draftId: `limit-draft-${tradingSymbol}-${fastLimitIntent.side.toLowerCase()}-${globalThis.crypto?.randomUUID?.() ?? Date.now()}`,
          symbol: tradingSymbol,
          side: fastLimitIntent.side,
          origin,
          volume: { unit: "usdt", amount: fastLimitIntent.volumeUsdt },
          sizingReferencePrice,
          price,
          authoritativeTickSize: String(market.tickSize),
        }),
      });
    },
    [
      accountProjection,
      bestAsk,
      bestBid,
      dispatchLimitDraft,
      draftAuthorityKey,
      fastLimitIntent,
      market.book.health,
      market.book.symbol,
      market.tickSize,
      mutationsAllowed,
      liveLimitAllowed,
      liveMarketAllowed,
      sizingReferencePrice,
      tradingSymbol,
    ],
  );

  const submitLimitDraft = useCallback((draftId?: string) => {
    if (!mutationsAllowed && !liveLimitAllowed) {
      setLimitSubmissionFeedback("Limit confirmation unavailable: account authority changed.");
      return;
    }
    const drafts =
      limitDraftState.drafts ??
      (limitDraftState.draft ? [limitDraftState.draft] : []);
    const draft = draftId
      ? drafts.find((candidate) => candidate.draftId === draftId) ?? null
      : limitDraftState.draft;
    if (!draft) {
      setLimitSubmissionFeedback("Limit confirmation unavailable: draft no longer exists.");
      return;
    }
    if (!draftAuthorityKey || currentDraftAuthorityKey.current !== draftAuthorityKey
        || draft.authorityKey !== draftAuthorityKey || draft.symbol !== tradingSymbol) {
      setLimitSubmissionFeedback("Limit confirmation unavailable: account or symbol changed.");
      return;
    }
    if (draft.status === "submitting" || draft.status === "ambiguous") return;
    const volumeUsdt = limitDraftVolumeUsdt(draft);
    if (!isValidSelectedVolume(volumeUsdt)) {
      setLimitSubmissionFeedback("Enter a positive USDT Limit volume before confirming.");
      return;
    }
    if (liveLimitAllowed) {
      const authority = currentLiveAuthority();
      const normalizedPrice = normalizeLimitDraftPrice(
        draft.price, draft.authoritativeTickSize, draft.side,
      );
      if (!authority || normalizedPrice === null) {
        setLimitSubmissionFeedback("Limit confirmation unavailable: refresh the account or correct the price.");
        return;
      }
      setLimitSubmissionFeedback(null);
      const attempt = liveLimitSubmitController.current.submit(draft, {
        dispatch: dispatchLimitDraft,
        currentAuthority: currentLiveAuthority,
        createClientActionId: () =>
          globalThis.crypto?.randomUUID?.() ?? `live-limit-${Date.now()}`,
        refreshActiveLive: modeAccountSelection.refreshMain,
      });
      return attempt.promise.then(() => undefined);
    }
    setLimitSubmissionFeedback(null);
    const attempt = limitSubmitController.current.submit(draft, {
      dispatch: dispatchLimitDraft,
      createClientActionId: () =>
        globalThis.crypto?.randomUUID?.() ?? `paper-limit-${Date.now()}`,
      applyPaperState: applyPaperStateForSession,
    });
    return paperTradingStore
      .runMutation(`CREATE_LIMIT:${attempt.clientActionId}`, () => attempt.promise)
      .then(() => undefined);
  }, [accountWorkspace, currentLiveAuthority, dispatchLimitDraft, draftAuthorityKey, limitDraftState.draft, limitDraftState.drafts, liveLimitAllowed, mutationsAllowed, tradingSymbol]);

  const submitDomLimit = useCallback(async (price: string) => {
    if (!draftAuthorityKey || currentDraftAuthorityKey.current !== draftAuthorityKey
        || fastLimitIntent?.authorityKey !== draftAuthorityKey) return;
    if (liveLimitAllowed) {
      // MAIN uses the shared explicit-confirmation gesture path.
      createFastLimitDraft(price, "dom-fast");
      return;
    }
    if (!mutationsAllowed) return;
    if (!fastLimitIntent || market.tickSize === null) return;
    const volumeUsdt = fastLimitIntent.volumeUsdt;
    if (!isValidSelectedVolume(volumeUsdt)) return;
    const intent: PaperLimitCreateIntent = {
      symbol: tradingSymbol,
      side: fastLimitIntent.side,
      volume: { unit: "usdt", amount: volumeUsdt },
      sizingReferencePrice,
      price,
      authoritativeTickSize: String(market.tickSize),
    };
    const normalizedPrice = normalizedPaperLimitCreatePrice(intent);
    if (normalizedPrice === null) return;
    if (
      bestBid === undefined ||
      bestAsk === undefined
    ) {
      return;
    }

    if (
      domSelectionRequiresMarket(
        fastLimitIntent.side,
        normalizedPrice,
        bestBid,
        bestAsk,
      )
    ) {
      const side = fastLimitIntent.side;
      await paperTradingStore.runMutation(`MARKET:${side}`, async () => {
        try {
          await executePaperMarketCommand(
            {
              client_action_id:
                globalThis.crypto?.randomUUID?.() ??
                `paper-dom-market-${side.toLowerCase()}-${Date.now()}`,
              symbol: tradingSymbol,
              side,
              volume: { unit: "usdt", amount: volumeUsdt },
              sizing_reference_price: sizingReferencePrice,
              slippage_type: "Percent",
              slippage_value: "0.5",
            },
            { applyPaperState: applyPaperStateForSession },
          );
        } catch {
          await paperTradingStore.refresh();
        }
      });
      return;
    }

    const attempt = domLimitController.current.submit(intent, {
      createClientActionId: () =>
        globalThis.crypto?.randomUUID?.() ?? `paper-dom-limit-${Date.now()}`,
      applyPaperState: applyPaperStateForSession,
    });
    const outcome = await paperTradingStore.runMutation(
      `CREATE_LIMIT:${attempt.clientActionId}`,
      () => attempt.promise,
    );
    if (outcome.certainty === "ambiguous") {
      await paperTradingStore.refresh();
    }
  }, [
    bestAsk,
    bestBid,
    createFastLimitDraft,
    draftAuthorityKey,
    fastLimitIntent,
    liveLimitAllowed,
    market.tickSize,
    mutationsAllowed,
    sizingReferencePrice,
    tradingSymbol,
  ]);

  const cancelPaperLimit = useCallback(async (orderId: string) => {
    if (!mutationsAllowed && !liveLimitAllowed) throw new Error("live_mutations_disabled");
    if (liveLimitAllowed) {
      const attempt = liveLimitOrderMutationController.current.cancel(
        { symbol: tradingSymbol, orderId },
        {
          currentAuthority: currentLiveAuthority,
          createClientActionId: () =>
            globalThis.crypto?.randomUUID?.() ?? `live-limit-cancel-${Date.now()}`,
          refreshActiveLive: modeAccountSelection.refreshMain,
        },
      );
      return attempt.promise;
    }
    const attempt = paperLimitOrderMutationController.current.cancel(
      { symbol: tradingSymbol, orderId },
      {
        createClientActionId: () => `paper-limit-cancel-${Date.now()}`,
        applyPaperState: applyPaperStateForSession,
        runMutation: paperTradingStore.runMutation,
        refreshPaper: paperTradingStore.refresh,
      },
    );
    return attempt.promise;
  }, [applyPaperStateForSession, currentLiveAuthority, liveLimitAllowed, mutationsAllowed, tradingSymbol]);

  const amendPaperLimit = useCallback(async (orderId: string, price: string) => {
    if (!mutationsAllowed && !liveLimitAllowed) throw new Error("live_mutations_disabled");
    if (liveLimitAllowed) {
      const attempt = liveLimitOrderMutationController.current.amend(
        { symbol: tradingSymbol, orderId, price },
        {
          currentAuthority: currentLiveAuthority,
          createClientActionId: () =>
            globalThis.crypto?.randomUUID?.() ?? `live-limit-amend-${Date.now()}`,
          refreshActiveLive: modeAccountSelection.refreshMain,
        },
      );
      const result = await attempt.promise;
      if (result?.status !== "accepted_pending" && result?.status !== "completed") {
        throw new Error(result?.reason_code ?? "stale_live_authority");
      }
      return;
    }
    const attempt = paperLimitOrderMutationController.current.amend(
      { symbol: tradingSymbol, orderId, price },
      {
        createClientActionId: () =>
          globalThis.crypto?.randomUUID?.() ?? `paper-limit-amend-${Date.now()}`,
        applyPaperState: applyPaperStateForSession,
        runMutation: paperTradingStore.runMutation,
        refreshPaper: paperTradingStore.refresh,
      },
    );
    await attempt.promise;
  }, [applyPaperStateForSession, currentLiveAuthority, liveLimitAllowed, mutationsAllowed, tradingSymbol]);

  const beginStopDraft = useCallback((): "drafted" | undefined => {
    if (
      (!mutationsAllowed && !liveProtectionAllowed)
      || protectionPositionSide === "Flat"
      || market.tickSize === null
    ) return;
    const referencePrice = sizingReferencePrice;
    if (activeStopPrice !== null) {
      const percent = protectionPercentFromPrice(
        "STOP",
        protectionPositionSide,
        referencePrice,
        activeStopPrice,
      );
      if (percent !== null) setStopPresetPercent(percent);
      dispatchStopDraft({
        type: "begin-edit",
        symbol: tradingSymbol,
        authoritativePrice: activeStopPrice,
      });
      return "drafted";
    }
    const price = stopPriceFromPercent(
      protectionPositionSide,
      referencePrice,
      stopPresetPercent,
      String(market.tickSize),
    );
    if (price === null) return;
    dispatchStopDraft({ type: "begin-create", symbol: tradingSymbol, price });
    return "drafted";
  }, [
    activeStopPrice,
    liveProtectionAllowed,
    market.tickSize,
    mutationsAllowed,
    protectionPositionSide,
    sizingReferencePrice,
    stopPresetPercent,
    tradingSymbol,
  ]);

  const applyStopSettings = useCallback(async (price: string, percent: string) => {
    if ((!mutationsAllowed && !liveProtectionAllowed) || protectionPositionSide === "Flat") return;
    setStopPresetPercent(percent);
    saveStopPreset(percent);
    if (activeStopPrice === null) {
      dispatchStopDraft({ type: "begin-create", symbol: tradingSymbol, price });
    } else {
      dispatchStopDraft({
        type: "begin-edit",
        symbol: tradingSymbol,
        authoritativePrice: activeStopPrice,
      });
      dispatchStopDraft({ type: "update-price", price });
    }
    dispatchStopDraft({ type: "submitting" });
    setProtectionSettings(null);

    if (liveProtectionAllowed) {
      try {
        const result = await liveProtectionMutationController.current.submit(
          {
            leg: "STOP",
            operation: activeStopPrice === null ? "CREATE" : "AMEND",
            symbol: tradingSymbol,
            triggerPrice: price,
            currentStopLoss: liveProtectionPosition?.stopLoss ?? null,
            currentTakeProfit: liveProtectionPosition?.takeProfit ?? null,
          },
          {
            currentAuthority: currentLiveProtectionAuthority,
            createClientActionId: () =>
              globalThis.crypto?.randomUUID?.() ?? `live-stop-${Date.now()}`,
            refreshActiveLive: modeAccountSelection.refreshMain,
          },
        );
        if (
          result !== null
          && result.status !== "accepted_pending"
          && result.status !== "completed"
          && result.status !== "unknown"
          && !result.reconciliation_required
        ) {
          dispatchStopDraft({ type: "restore-editing" });
        }
      } catch {
        await modeAccountSelection.refreshMain();
      }
      return;
    }

    try {
      const result = await paperProtectionMutationController.current.submit(
        {
          leg: "STOP",
          operation: activeStopPrice === null ? "CREATE" : "AMEND",
          symbol: tradingSymbol,
          triggerPrice: price,
        },
        {
          createClientActionId: () =>
            globalThis.crypto?.randomUUID?.() ?? `paper-stop-${Date.now()}`,
          applyPaperState: applyPaperStateForSession,
          runMutation: paperTradingStore.runMutation,
        },
      );
      if (authoritativeStopPrice(result.paper_state) !== null) {
        dispatchStopDraft({ type: "clear" });
      } else {
        dispatchStopDraft({ type: "restore-editing" });
      }
    } catch {
      dispatchStopDraft({ type: "restore-editing" });
      await paperTradingStore.refresh();
    }
  }, [
    activeStopPrice,
    currentLiveProtectionAuthority,
    liveProtectionAllowed,
    liveProtectionPosition,
    mutationsAllowed,
    protectionPositionSide,
    tradingSymbol,
  ]);

  const updateStopPreset = useCallback((percent: string) => {
    setStopPresetPercent(percent);
    saveStopPreset(percent);
    if (!stopDraft || protectionPositionSide === "Flat" || market.tickSize === null) return;
    const price = stopPriceFromPercent(
      protectionPositionSide,
      sizingReferencePrice,
      percent,
      String(market.tickSize),
    );
    if (price !== null) {
      dispatchStopDraft({ type: "update-price", price });
    }
  }, [
    market.tickSize,
    protectionPositionSide,
    sizingReferencePrice,
    stopDraft,
  ]);

  const beginTakeDraft = useCallback((): "drafted" | undefined => {
    if (
      (!mutationsAllowed && !liveProtectionAllowed)
      || protectionPositionSide === "Flat"
      || market.tickSize === null
    ) return;
    const referencePrice = sizingReferencePrice;
    if (activeTakePrice !== null) {
      const percent = protectionPercentFromPrice(
        "TAKE",
        protectionPositionSide,
        referencePrice,
        activeTakePrice,
      );
      if (percent !== null) setTakePresetPercent(percent);
      dispatchTakeDraft({
        type: "begin-edit",
        symbol: tradingSymbol,
        authoritativePrice: activeTakePrice,
      });
      return "drafted";
    }
    const price = takePriceFromPercent(
      protectionPositionSide,
      referencePrice,
      takePresetPercent,
      String(market.tickSize),
    );
    if (price === null) return;
    dispatchTakeDraft({ type: "begin-create", symbol: tradingSymbol, price });
    return "drafted";
  }, [
    activeTakePrice,
    liveProtectionAllowed,
    market.tickSize,
    mutationsAllowed,
    protectionPositionSide,
    sizingReferencePrice,
    takePresetPercent,
    tradingSymbol,
  ]);

  const applyTakeSettings = useCallback(async (price: string, percent: string) => {
    if ((!mutationsAllowed && !liveProtectionAllowed) || protectionPositionSide === "Flat") return;
    setTakePresetPercent(percent);
    saveTakePreset(percent);
    if (activeTakePrice === null) {
      dispatchTakeDraft({ type: "begin-create", symbol: tradingSymbol, price });
    } else {
      dispatchTakeDraft({
        type: "begin-edit", symbol: tradingSymbol,
        authoritativePrice: activeTakePrice,
      });
      dispatchTakeDraft({ type: "update-price", price });
    }
    dispatchTakeDraft({ type: "submitting" });
    setProtectionSettings(null);

    if (liveProtectionAllowed) {
      try {
        const result = await liveProtectionMutationController.current.submit(
          {
            leg: "TAKE",
            operation: activeTakePrice === null ? "CREATE" : "AMEND",
            symbol: tradingSymbol,
            triggerPrice: price,
            currentStopLoss: liveProtectionPosition?.stopLoss ?? null,
            currentTakeProfit: liveProtectionPosition?.takeProfit ?? null,
          },
          {
            currentAuthority: currentLiveProtectionAuthority,
            createClientActionId: () =>
              globalThis.crypto?.randomUUID?.() ?? `live-take-${Date.now()}`,
            refreshActiveLive: modeAccountSelection.refreshMain,
          },
        );
        if (
          result !== null
          && result.status !== "accepted_pending"
          && result.status !== "completed"
          && result.status !== "unknown"
          && !result.reconciliation_required
        ) {
          dispatchTakeDraft({ type: "restore-editing" });
        }
      } catch {
        await modeAccountSelection.refreshMain();
      }
      return;
    }

    try {
      const result = await paperProtectionMutationController.current.submit(
        {
          leg: "TAKE",
          operation: activeTakePrice === null ? "CREATE" : "AMEND",
          symbol: tradingSymbol,
          triggerPrice: price,
        },
        {
          createClientActionId: () =>
            globalThis.crypto?.randomUUID?.() ?? `paper-take-${Date.now()}`,
          applyPaperState: applyPaperStateForSession,
          runMutation: paperTradingStore.runMutation,
        },
      );
      if (authoritativeTakePrice(result.paper_state) !== null) {
        if (takeDraft?.proposalSignalId) {
          markSignalTakeProposalHandled(takeDraft.proposalSignalId);
        }
        dispatchTakeDraft({ type: "clear" });
      } else {
        dispatchTakeDraft({ type: "restore-editing" });
      }
    } catch {
      dispatchTakeDraft({ type: "restore-editing" });
      await paperTradingStore.refresh();
    }
  }, [
    activeTakePrice,
    currentLiveProtectionAuthority,
    liveProtectionAllowed,
    liveProtectionPosition,
    mutationsAllowed,
    protectionPositionSide,
    takeDraft,
    tradingSymbol,
  ]);

  const updateTakePreset = useCallback((percent: string) => {
    setTakePresetPercent(percent);
    saveTakePreset(percent);
    if (!takeDraft || protectionPositionSide === "Flat" || market.tickSize === null) return;
    const price = takePriceFromPercent(
      protectionPositionSide,
      sizingReferencePrice,
      percent,
      String(market.tickSize),
    );
    if (price !== null) dispatchTakeDraft({ type: "update-price", price });
  }, [market.tickSize, protectionPositionSide, sizingReferencePrice, takeDraft]);

  const beginStopEdit = useCallback(() => {
    if (activeStopPrice === null) return;
    dispatchStopDraft({
      type: "begin-edit",
      symbol: tradingSymbol,
      authoritativePrice: activeStopPrice,
    });
  }, [activeStopPrice, tradingSymbol]);

  const beginTakeEdit = useCallback(() => {
    if (activeTakePrice === null) return;
    dispatchTakeDraft({
      type: "begin-edit", symbol: tradingSymbol,
      authoritativePrice: activeTakePrice,
    });
  }, [activeTakePrice, tradingSymbol]);

  const updateStopDraftPrice = useCallback((rawPrice: string) => {
    if (!stopDraft || protectionPositionSide === "Flat" || market.tickSize === null) return;
    const closingSide = protectionPositionSide === "Long" ? "Sell" : "Buy";
    const normalized = normalizeLimitDraftPrice(
      rawPrice, String(market.tickSize), closingSide,
    );
    if (normalized !== null) {
      dispatchStopDraft({ type: "update-price", price: normalized });
      const percent = protectionPercentFromPrice(
        "STOP",
        protectionPositionSide,
        sizingReferencePrice,
        normalized,
      );
      if (percent !== null) setStopPresetPercent(percent);
    }
  }, [
    market.tickSize,
    protectionPositionSide,
    sizingReferencePrice,
    stopDraft,
  ]);

  const updateTakeDraftPrice = useCallback((rawPrice: string) => {
    if (!takeDraft || protectionPositionSide === "Flat" || market.tickSize === null) return;
    const closingSide = protectionPositionSide === "Long" ? "Sell" : "Buy";
    const normalized = normalizeLimitDraftPrice(rawPrice, String(market.tickSize), closingSide);
    if (normalized !== null) {
      dispatchTakeDraft({ type: "update-price", price: normalized });
      const percent = protectionPercentFromPrice(
        "TAKE",
        protectionPositionSide,
        sizingReferencePrice,
        normalized,
      );
      if (percent !== null) setTakePresetPercent(percent);
    }
  }, [market.tickSize, protectionPositionSide, sizingReferencePrice, takeDraft]);

  const confirmProtectionDraft = useCallback(async (leg: "STOP" | "TAKE") => {
    const draft = leg === "STOP" ? stopDraft : takeDraft;
    const dispatch = leg === "STOP" ? dispatchStopDraft : dispatchTakeDraft;
    if (
      !draft
      || draft.status === "submitting"
      || (!mutationsAllowed && !liveProtectionAllowed)
    ) return;
    dispatch({ type: "submitting" });
    if (liveProtectionAllowed) {
      try {
        const result = await liveProtectionMutationController.current.submit(
          {
            leg,
            operation: draft.mode === "CREATE" ? "CREATE" : "AMEND",
            symbol: tradingSymbol,
            triggerPrice: draft.price,
            currentStopLoss: liveProtectionPosition?.stopLoss ?? null,
            currentTakeProfit: liveProtectionPosition?.takeProfit ?? null,
          },
          {
            currentAuthority: currentLiveProtectionAuthority,
            createClientActionId: () =>
              globalThis.crypto?.randomUUID?.() ?? `live-${leg.toLowerCase()}-${Date.now()}`,
            refreshActiveLive: modeAccountSelection.refreshMain,
          },
        );
        if (
          result !== null
          && result.status !== "accepted_pending"
          && result.status !== "completed"
          && result.status !== "unknown"
          && !result.reconciliation_required
        ) {
          dispatch({ type: "restore-editing" });
        }
      } catch {
        await modeAccountSelection.refreshMain();
      }
      return;
    }
    try {
      const result = await paperProtectionMutationController.current.submit(
        {
          leg,
          operation: draft.mode === "CREATE" ? "CREATE" : "AMEND",
          symbol: tradingSymbol,
          triggerPrice: draft.price,
        },
        {
          createClientActionId: () =>
            globalThis.crypto?.randomUUID?.() ?? `paper-${leg.toLowerCase()}-${Date.now()}`,
          applyPaperState: applyPaperStateForSession,
          runMutation: paperTradingStore.runMutation,
        },
      );
      const authoritative = leg === "STOP"
        ? authoritativeStopPrice(result.paper_state)
        : authoritativeTakePrice(result.paper_state);
      if (authoritative !== null) {
        if (leg === "TAKE" && draft.proposalSignalId) {
          markSignalTakeProposalHandled(draft.proposalSignalId);
        }
        dispatch({ type: "clear" });
      } else {
        dispatch({ type: "restore-editing" });
      }
    } catch {
      dispatch({ type: "restore-editing" });
      await paperTradingStore.refresh();
    }
  }, [
    currentLiveProtectionAuthority,
    liveProtectionAllowed,
    liveProtectionPosition,
    mutationsAllowed,
    stopDraft,
    takeDraft,
    tradingSymbol,
  ]);

  const deleteProtection = useCallback(async (leg: "STOP" | "TAKE") => {
    if ((leg === "STOP" ? activeStopPrice : activeTakePrice) === null) return;
    if (!mutationsAllowed && !liveProtectionAllowed) return;
    if (liveProtectionAllowed) {
      try {
        await liveProtectionMutationController.current.submit(
          {
            leg,
            operation: "DELETE",
            symbol: tradingSymbol,
            currentStopLoss: liveProtectionPosition?.stopLoss ?? null,
            currentTakeProfit: liveProtectionPosition?.takeProfit ?? null,
          },
          {
            currentAuthority: currentLiveProtectionAuthority,
            createClientActionId: () =>
              globalThis.crypto?.randomUUID?.() ?? `live-${leg.toLowerCase()}-delete-${Date.now()}`,
            refreshActiveLive: modeAccountSelection.refreshMain,
          },
        );
      } catch {
        await modeAccountSelection.refreshMain();
      }
      return;
    }
    try {
      await paperProtectionMutationController.current.submit(
        {
          leg,
          operation: "DELETE",
          symbol: tradingSymbol,
        },
        {
          createClientActionId: () =>
            globalThis.crypto?.randomUUID?.() ?? `paper-${leg.toLowerCase()}-delete-${Date.now()}`,
          applyPaperState: applyPaperStateForSession,
          runMutation: paperTradingStore.runMutation,
        },
      );
    } catch {
      await paperTradingStore.refresh();
    }
  }, [
    activeStopPrice,
    activeTakePrice,
    currentLiveProtectionAuthority,
    liveProtectionAllowed,
    liveProtectionPosition,
    mutationsAllowed,
    tradingSymbol,
  ]);

  const submitOwnerChart = async (draft: OwnerChartDraftV3) => {
                const response = await fetch("/api/workspace/owner-unscanned-signal", {
                  method: "POST", credentials: "same-origin",
                  headers: { "Content-Type": "application/json" }, body: JSON.stringify(draft),
                });
                const result = await response.json();
                const record = result.proposal;
                if (!response.ok || result.ok !== true || typeof record?.proposal_id !== "string" ||
                    !/^[0-9a-f]{64}$/.test(record.proposal_id) ||
                    record?.source_kind !== "OWNER_CHART_UNVERIFIED" ||
                    record?.submission?.pattern !== draft.pattern ||
                    record?.submission?.formation_movement !== draft.formation_movement ||
                    record?.submission?.schema_version !== 3 ||
                    record?.submission?.idempotency_key !== draft.idempotency_key ||
                    record?.candidate_created !== false || record?.robot_candidate_id !== null ||
                    record?.assessment?.decision !== "AWAITING_OFFLINE_REPLAY")
                  throw new Error(result.error || "Сохранение примера не подтверждено");
                return { proposalId: record.proposal_id,
                  decision: record.assessment.decision, reason: record.assessment.reason };
              };

  const visibleLimitDrafts = (limitDraftState.drafts ??
    (limitDraftState.draft ? [limitDraftState.draft] : [])).filter(
      (draft) => !!draftAuthorityKey && draft.authorityKey === draftAuthorityKey,
    );
  const scopedLimitDraftState = {
    draft: visibleLimitDrafts.find((draft) => draft.draftId === limitDraftState.draft?.draftId) ?? null,
    drafts: visibleLimitDrafts,
  };

  return (
    <main className={`workspace-shell${mode === "EDITOR" ? " workspace-editor" : ""}`}>
      {workspaceSwitchError && (
        <output
          aria-live="polite"
          data-error-code={workspaceSwitchError.code}
          data-error-stage={workspaceSwitchError.stage}
          role="alert"
        >
          {workspaceSwitchError.message}
        </output>
      )}
      {coldOutput && (
        <output aria-live="polite" role="status" data-testid="cold-launch-timing">
          {coldOutput}
          <button type="button" aria-label="Скрыть замер запуска" onClick={() => {
            coldTiming.current = null;
            setColdOutput(null);
          }}>×</button>
        </output>
      )}
      {mode === "TERMINAL" && navigationTimingOutput && (
        <output aria-live="polite" role="status" data-testid="main-position-navigation-timing">
          {navigationTimingOutput}
          <button type="button" aria-label="Скрыть замер перехода" onClick={() => {
            navigationTiming.current = null;
            setNavigationTimingOutput(null);
          }}>×</button>
        </output>
      )}
      {limitSubmissionFeedback && (
        <output aria-live="polite" role="status">
          {limitSubmissionFeedback}
        </output>
      )}
      <TelegramMiniAppBridge />
      {mode === "EDITOR" && launchLink?.mode === "EDITOR" && !launchLink.signalId && (
        <output role="status" aria-live="polite">
          Исходный сигнал не указан в ссылке. Показаны текущие свечи без сохранённых линий паттерна.
        </output>
      )}
      {linkedSignalOverlayEligible(launchLink?.mode, mode)
        && (mode !== "AUTOPILOT" || !robotPosition) && launchLink?.signalId
        && tradingSymbol === launchLink.symbol && timeframe === launchLink.timeframe && (
          <output role="status" aria-live="polite">
            {terminalSignalDrawings
              ? `Исходная геометрия сигнала: ${frozenSignal?.originalPattern ?? launchLink.signalId}`
              : frozenGeometryStatus === "loading"
                ? "Загрузка исходной геометрии сигнала…"
                : "Линии исходного сигнала недоступны на текущих свечах; ордера не изменены."}
          </output>
        )}
      {mode === "AUTOPILOT" && activeRobotTradeId && robotGeometry.origin ? (
        <output role="status" aria-live="polite" aria-label="Геометрия сигнала выбранной сделки">
          {robotGeometry.drawings
            ? `Исходный сигнал робота: ${robotGeometry.origin.pattern ?? robotGeometry.origin.candidate_id}`
            : robotGeometry.status === "loading"
              ? "Загрузка исходной геометрии сделки…"
              : robotGeometry.status === "unavailable"
                ? "Исходная геометрия сделки отсутствует или не подтверждена."
                : "Линии исходного сигнала вне текущих свечей или таймфрейм не совпадает."}
        </output>
      ) : null}
      {mode === "EDITOR" && launchLink?.episode && (
        <output role="status" aria-live="polite">
          {editorEpisode?.markers ? "Подтверждены фактические исполнения PAPER: " + editorEpisode.markers.length
            : editorEpisode || frozenGeometryStatus === "unavailable"
              ? "Исполнения не подтверждены. Откройте сделку заново из Статистики."
              : "Проверяю связь исполнений с исходным сигналом…"}
        </output>
      )}
      {mode === "EDITOR" && showCurrentEditorChart && frozenSignal && (
        <div className="editor-current-chart-overlay" role="dialog"
          aria-modal="true" aria-label="Актуальный график">
          {market.book.symbol === (launchLink?.symbol ?? market.book.symbol)
            && market.candles.length > 0 ? (
            <ChartPanel
              key={`editor-current:${market.book.symbol}:${timeframe}:${ownerChartCandles ? "owner" : "view"}`}
              candles={ownerChartCandles ?? market.candles}
              tickSize={null}
              editorMode={ownerChartCandles !== null}
              ownerChartMode={ownerChartCandles !== null}
              referenceDrawings={editorCurrentOverlay ?? []}
              onSubmitOwnerChart={ownerChartCandles ? submitOwnerChart : undefined}
              symbol={market.book.symbol}
              timeframe={timeframe}
              readOnly={ownerChartCandles === null}
            />
          ) : (
            <output role="status">
              Актуальные свечи выбранного инструмента пока недоступны.
              Исторический сигнал сохранён без изменений.
            </output>
          )}
          <div className="editor-current-chart-toolbar">
            <strong>Актуальный график · {launchLink?.symbol ?? market.book.symbol} · {timeframe}</strong>
            {editorCurrentOverlay === null && <output role="status">
              Линии сигнала не показаны: его опорных свечей нет в текущей истории.
              Приблизительная разметка не создаётся.
            </output>}
            <button type="button" onClick={() => { setShowCurrentEditorChart(false); setOwnerChartCandles(null); setOwnerChartError(""); }}>
              Вернуться к сигналу
            </button>
            {!ownerChartCandles && <button type="button" onClick={() => {
              const periods: Record<string, number> = {
                "1": 60000, "1m": 60000, "5": 300000, "5m": 300000,
                "15": 900000, "15m": 900000, "60": 3600000, "1h": 3600000,
                "D": 86400000, "1d": 86400000,
              };
              const period = periods[timeframe];
              const now = Date.now();
              // Freeze the most recent contiguous CLOSED run. Earlier missing
              // candles must not block 20+ valid recent bars, and gaps may
              // never be silently bridged in a stored owner example.
              const closed = market.candles.filter(bar => {
                const at = Date.parse(bar.time);
                return period && Number.isSafeInteger(at) && at >= 0 &&
                  at % period === 0 && at + period <= now;
              });
              const recent: typeof closed = [];
              for (let i = closed.length - 1; i >= 0 && recent.length < 120; i--) {
                const current = closed[i];
                if (recent.length && Date.parse(recent[0].time) - Date.parse(current.time) !== period) break;
                recent.unshift(current);
              }
              if (recent.length < 20) {
                setOwnerChartError(`Для разметки нужно 20 непрерывных закрытых свечей; сейчас доступно ${recent.length}. Дождитесь загрузки полной истории.`);
                return;
              }
              setOwnerChartError("");
              setOwnerChartCandles(recent.map(bar => ({ ...bar })));
            }}>Разметить свой сигнал</button>}
            {ownerChartError && <output role="status">{ownerChartError}</output>}
          </div>
        </div>
      )}
      <section className="workspace-grid" aria-label="Trading workspace">
        <div
          className={`workspace-market-row ${mode !== "EDITOR" && marketSidePanelOpen ? "side-panel-open" : "side-panel-closed"}`}
        >
          {mode === "EDITOR" && launchLink?.signalId && !frozenSignal ? (
            <div role="status" aria-live="polite">
              {frozenGeometryStatus === "loading"
                ? "Загрузка сохранённых линий исходного сигнала…"
                : "Исходная геометрия недоступна. Текущие свечи не заменяют исходный сигнал."}
            </div>
          ) : (
          <ChartPanel
          key={mode === "EDITOR" && frozenSignal ? `frozen:${frozenSignal.signalId}:${frozenSignal.savedReviewId ?? "initial"}` : `${market.book.symbol}:${timeframe}:${mode}`}
          candles={mode === "EDITOR" && frozenSignal ? frozenSignal.candles : market.candles}
          editorMode={mode === "EDITOR"}
          onEditorNavigate={setMode}
          onShowCurrentEditorChart={mode === "EDITOR" && frozenSignal
            ? () => setShowCurrentEditorChart(true) : undefined}
          retrospectiveContext={mode === "EDITOR" ? frozenSignal?.context ?? null : null}
          onLoadPrecedingHistory={mode === "EDITOR" && frozenSignal && launchLink ? async (beforeMs, fromMs) => {
            const current = frozenSignal;
            const params = new URLSearchParams({
              signal_id: current.signalId, source_revision: current.snapshotRevision,
            });
            if (beforeMs !== undefined) params.set("before_ms", String(beforeMs));
            if (fromMs !== undefined) params.set("from_ms", String(fromMs));
            const response = await fetch(
              "/api/workspace/signal-geometry/preceding?" + params,
              { credentials: "same-origin" },
            );
            const data = await response.json();
            if (!response.ok || data.ok !== true ||
                data.signal_id !== current.signalId ||
                data.source_revision !== current.snapshotRevision ||
                data.symbol !== launchLink.symbol ||
                data.timeframe !== BYBIT_INTERVAL_BY_TIMEFRAME[launchLink.timeframe] ||
                (fromMs !== undefined && data.from_ms !== fromMs) ||
                !Array.isArray(data.bars) ||
                typeof data.bars_sha256 !== "string" ||
                !/^[0-9a-f]{64}$/.test(data.bars_sha256))
              throw new Error(data.error || "Нет подтверждённых предшествующих свечей");
            return {
              fromMs: data.from_ms, barsSha256: data.bars_sha256,
              candles: verifiedPrecedingCandles(
                current.candles, data.bars as RetrospectiveOhlc[], launchLink.timeframe, data.from_ms,
              ),
            };
          } : undefined}
          onExtendEditorHistory={mode === "EDITOR" && frozenSignal ? async (precedingCount = 0) => {
            const current = frozenSignal;
            const response = await fetch(
              `/api/workspace/signal-geometry/continuation?signal_id=${encodeURIComponent(current.signalId)}${current.context ? `&after_ms=${current.context.asOfMs}` : ""}`,
              { credentials: "same-origin" },
            );
            const data = await response.json();
            if (!response.ok || data.ok !== true ||
                data.signal_id !== current.signalId ||
                data.source_revision !== current.snapshotRevision ||
                !Array.isArray(data.bars) ||
                typeof data.bars_sha256 !== "string" ||
                !/^[0-9a-f]{64}$/i.test(data.bars_sha256))
              throw new Error(data.error || "Нет подтверждённых последующих свечей");
            const expanded = appendRetrospectiveCandles(
              current.sourceCandles, data.bars as RetrospectiveOhlc[],
              launchLink?.timeframe ?? timeframe, data.as_of_ms,
            );
            // Existing owner edits use stable logical indices: refuse a
            // changed historical prefix, never silently shift those anchors.
            if (expanded.length < current.candles.length ||
                expanded.slice(0, current.candles.length).some(
                  (bar, index) => JSON.stringify(bar) !== JSON.stringify(current.candles[index]),
                ))
              throw new Error("История свечей изменилась; текущая разметка сохранена");
            if (expanded.length === current.candles.length)
              throw new Error("Новых закрытых свечей пока нет");
            if (expanded.length + precedingCount > 2000)
              throw new Error("Достигнут предел исторического диапазона");
            setFrozenSignal((previous) =>
              previous?.launch === current.launch && previous.signalId === current.signalId &&
              previous.snapshotRevision === current.snapshotRevision
                ? { ...previous, candles: expanded, context: {
                    asOfMs: data.as_of_ms, barsSha256: data.bars_sha256,
                  } }
                : previous,
            );
          } : undefined}
          referenceDrawings={mode === "EDITOR"
            ? frozenSignal?.referenceDrawings ?? []
            : mode === "AUTOPILOT" ? (robotPosition
                ? robotGeometry.drawings ?? [] : terminalSignalDrawings ?? [])
              : mode === "TERMINAL" ? terminalSignalDrawings ?? [] : []}
          editableSeedDrawings={mode === "EDITOR" ? frozenSignal?.editableDrawings ?? [] : []}
          signalIdentity={mode === "EDITOR" ? frozenSignal?.signalId ?? null : null}
          originalPattern={mode === "EDITOR" ? frozenSignal?.originalPattern ?? null : null}
          originalMirrorOriginLabel={mode === "EDITOR" ? frozenSignal?.mirrorOriginLabel ?? null : null}
          originalMirrorRoleLabel={mode === "EDITOR" ? frozenSignal?.mirrorRoleLabel ?? null : null}
          snapshotRevision={mode === "EDITOR" ? frozenSignal?.snapshotRevision ?? null : null}
          barsSha256={mode === "EDITOR" ? frozenSignal?.barsSha256 ?? null : null}
          savedReviewId={mode === "EDITOR" ? frozenSignal?.savedReviewId ?? null : null}
          savedReviewLabel={mode === "EDITOR" ? frozenSignal?.savedReviewLabel ?? null : null}
          savedCorrectedPattern={mode === "EDITOR" ? frozenSignal?.savedCorrectedPattern ?? null : null}
          savedReviewNote={mode === "EDITOR" ? frozenSignal?.savedReviewNote ?? null : null}
          onSubmitOwnerChart={mode === "EDITOR" && frozenSignal ? submitOwnerChart : undefined}
          onSubmitOwnerSignal={mode === "EDITOR" && frozenSignal ? async (
            proposal: OwnerSignalDraft,
          ) => {
            if (proposal.signal_id !== frozenSignal.signalId ||
                proposal.snapshot_revision !== frozenSignal.snapshotRevision ||
                proposal.bars_sha256 !== frozenSignal.barsSha256)
              throw new Error("Исходный сигнал изменился");
            const response = await fetch("/api/workspace/owner-signal-proposal", {
              method: "POST", credentials: "same-origin",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(proposal),
            });
            const result = await response.json();
            const record = result.proposal;
            if (!response.ok || result.ok !== true ||
                typeof record?.proposal_id !== "string" ||
                !/^[0-9a-f]{64}$/.test(record.proposal_id) ||
                record?.submission?.signal_id !== proposal.signal_id ||
                record?.submission?.snapshot_revision !== proposal.snapshot_revision ||
                record?.submission?.bars_sha256 !== proposal.bars_sha256 ||
                record?.submission?.pattern !== proposal.pattern ||
                record?.submission?.idempotency_key !== proposal.idempotency_key ||
                record?.submission?.context_as_of_ms !== proposal.context_as_of_ms ||
                record?.submission?.context_bars_sha256 !== proposal.context_bars_sha256 ||
                record?.submission?.context_from_ms !== proposal.context_from_ms ||
                record?.submission?.context_prefix_sha256 !== proposal.context_prefix_sha256 ||
                record?.candidate_created !== false || record?.robot_candidate_id !== null ||
                typeof record?.assessment?.decision !== "string" ||
                typeof record?.assessment?.reason !== "string")
              throw new Error(result.error || "Нет подтверждённой оценки новой разметки");
            return {
              proposalId: record.proposal_id,
              decision: record.assessment.decision,
              reason: record.assessment.reason,
            };
          } : undefined}
          onSaveGeometryReview={mode === "EDITOR" && frozenSignal ? async (
            review: GeometryReviewDraft & { note: string; idempotency_key: string },
          ) => {
            if (review.signal_id !== frozenSignal.signalId
                || review.snapshot_revision !== frozenSignal.snapshotRevision
                || review.bars_sha256 !== frozenSignal.barsSha256)
              throw new Error("Несовпадение исходного сигнала");
            const verifiedReceipt = (record: { review_id?: unknown; submission?: unknown } | null | undefined) =>
              typeof record?.review_id === "string"
              && /^[0-9a-f]{64}$/.test(record.review_id)
              && matchesStoredGeometryReview(review, record.submission)
                ? { reviewId: record.review_id as string, label: review.label }
                : null;
            let failure: string | null = null;
            try {
              const response = await fetch("/api/workspace/geometry-feedback", {
                method: "POST", credentials: "same-origin",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(review),
              });
              const result = await response.json();
              if (response.ok && result.ok === true) {
                const receipt = verifiedReceipt(result.review);
                if (receipt) return receipt;
              }
              failure = result.error || "Сервер не подтвердил точное сохранение отзыва";
              // Definitive client errors are not transport ambiguity.
              if (response.status >= 400 && response.status < 500)
                throw new Error(failure ?? "Сервер отклонил сохранение");
            } catch (error) {
              failure = error instanceof Error ? error.message : "Нет ответа сервера";
              if (failure && failure !== "Failed to fetch" && failure !== "NetworkError when attempting to fetch resource."
                  && failure !== "Сервер не подтвердил точное сохранение отзыва"
                  && !/^(geometry_feedback_unavailable|Unexpected token|JSON)/.test(failure))
                throw error;
            }
            // A POST can commit durably before the browser loses its response.
            // Confirm exact identity and idempotency key; never infer success from HTTP alone.
            try {
              const response = await fetch(
                `/api/workspace/signal-geometry?signal_id=${encodeURIComponent(review.signal_id)}`,
                { credentials: "same-origin" },
              );
              if (response.ok) {
                const result = await response.json();
                const receipt = result.ok === true ? verifiedReceipt(result.latest_review) : null;
                if (receipt) return receipt;
              }
            } catch {
              // Unknown outcome must remain explicitly unconfirmed.
            }
            throw new Error(`${failure ?? "Нет подтверждения"}; запись не подтверждена, повторите сохранение`);
          } : undefined}
          tickSize={mode === "EDITOR" && frozenSignal ? null : market.tickSize}
          symbol={mode === "EDITOR" && frozenSignal ? launchLink?.symbol ?? market.book.symbol : market.book.symbol}
          timeframe={mode === "EDITOR" && frozenSignal ? launchLink?.timeframe ?? timeframe : timeframe}
          activeLimitOrders={
            mode === "TERMINAL" ? displayedLimitOrders :
            mode === "AUTOPILOT" && robotPosition && currentPaperState?.ok ? currentPaperState.active_limit_orders : []
          }
          pendingLimitDraft={scopedLimitDraftState.draft}
          liveLimitDrafts={accountProjection?.provider === "BYBIT"}
          pendingLimitDrafts={mode !== "TERMINAL" ? [] : visibleLimitDrafts}
          pendingLimitVolumeValid={{
            Buy: sideDraftVolumesValid(visibleLimitDrafts, "Buy", selectedVolumes.Buy),
            Sell: sideDraftVolumesValid(visibleLimitDrafts, "Sell", selectedVolumes.Sell),
          }}
          onPendingLimitSelect={(draftId) =>
            dispatchLimitDraft({ type: "select", draftId })
          }
          onPendingLimitDismiss={(draftId) =>
            dispatchLimitDraft({ type: "dismiss", draftId })
          }
          onPendingLimitDismissAll={() =>
            dispatchLimitDraft({ type: "dismiss-all" })
          }
          onPendingLimitPriceChange={(price, draftId) =>
            dispatchLimitDraft({ type: "update-price", price, draftId })
          }
          onPendingLimitConfirm={submitLimitDraft}
          fastLimitActive={fastLimitActive}
          onFastLimitPriceSelect={createFastLimitDraft}
          onActiveLimitAmend={draftAuthorityKey ? async (orderId, price) => {
            if (currentDraftAuthorityKey.current !== draftAuthorityKey) return;
            await amendPaperLimit(orderId, price);
          } : undefined}
          onActiveLimitCancel={draftAuthorityKey ? async (orderId) => {
            if (currentDraftAuthorityKey.current !== draftAuthorityKey) return null;
            return cancelPaperLimit(orderId);
          } : undefined}
          authoritativeStopPrice={mode === "TERMINAL" || (mode === "AUTOPILOT" && robotPosition)
            ? (mainProtectionDisplayOnly ? mainChartPosition?.stopLoss ?? null : activeStopPrice) : null}
          stopDraft={mode !== "TERMINAL" ? null : stopDraft}
          onStopDraftPriceChange={updateStopDraftPrice}
          onStopConfirm={() => {
            setProtectionSettings(null);
            return confirmProtectionDraft("STOP");
          }}
          onStopCancelDraft={() => {
            setProtectionSettings(null);
            dispatchStopDraft({ type: "clear" });
          }}
          onStopEdit={beginStopEdit}
          onStopDelete={() => deleteProtection("STOP")}
          authoritativeTakePrice={mode === "TERMINAL" || (mode === "AUTOPILOT" && robotPosition)
            ? (mainProtectionDisplayOnly ? mainChartPosition?.takeProfit ?? null : activeTakePrice) : null}
          takeDraft={mode !== "TERMINAL" ? null : takeDraft}
          onTakeDraftPriceChange={updateTakeDraftPrice}
          onTakeConfirm={() => {
            setProtectionSettings(null);
            return confirmProtectionDraft("TAKE");
          }}
          onTakeCancelDraft={() => {
            setProtectionSettings(null);
            dismissTakeDraft();
          }}
          onTakeEdit={beginTakeEdit}
          onTakeDelete={() => deleteProtection("TAKE")}
          averageEntryPrice={mainChartAccountId !== null ? mainChartPosition?.averageEntry ?? null
            : mode === "TERMINAL" && protectionPositionSide !== "Flat" || mode === "AUTOPILOT" && robotPosition ? protectionAverageEntry : null}
          editorTradeMarkers={mode === "EDITOR" && frozenSignal ? editorEpisode?.markers ?? [] : []}
          mainTradeMarkers={mainChartAccountId !== null ? mainExecutionHistory.markers : []}
          mainHistoryStatus={mainChartAccountId !== null ? mainExecutionHistory.status : undefined}
          readOnly={mode === "AUTOPILOT"}
          protectionReadOnly={mode === "AUTOPILOT" || mainProtectionDisplayOnly}
          limitReadOnly={draftAuthorityKey === null}
          limitEditAuthorityKey={draftAuthorityKey}
          positionFooter={mode === "AUTOPILOT" ? (
            <RobotExecutionJournal
              selectedTradeId={activeRobotTradeId}
              revisions={robotGeometry.revisions}
              markers={robotPosition && robotMarkers?.tradeId === activeRobotTradeId
                && robotMarkers.symbol === tradingSymbol ? robotMarkers.markers : null}
            />
          ) : undefined}
          robotTradeMarkers={mode === "AUTOPILOT" && robotPosition &&
            robotMarkers?.symbol === tradingSymbol &&
            robotMarkers.tradeId === robotPosition.robot_trade_id
              ? robotMarkers.markers : []}
          workspaceControls={(
            <WorkspaceHeader
              instruments={instruments}
              onSymbolSelect={switchWorkspaceSymbol}
              symbol={market.book.symbol}
              timeframe={timeframe}
              onTimeframeChange={changeTimeframe}
            />
          )}
          />
          )}
          {mode !== "EDITOR" && (
            <>
              <button
                aria-expanded={marketSidePanelOpen}
                aria-label={`${marketSidePanelOpen ? "Hide" : "Show"} DOM and Smart Tape`}
                className="market-side-panel-toggle"
                onClick={() => setMarketSidePanelOpen((open) => !open)}
                title={`${marketSidePanelOpen ? "Hide" : "Show"} DOM and Smart Tape`}
                type="button"
              >
                {marketSidePanelOpen ? "›" : "‹"}
              </button>
              <aside
                aria-hidden={!marketSidePanelOpen}
                className={`market-sidecar workspace-side-panel${marketSidePanelOpen ? "" : " is-hidden"}`}
                aria-label="Market depth and tape"
              >
                  <TapePanel
                    book={market.book}
                    centerPrice={ladderCenterPrice}
                    trades={market.trades}
                    positionSide={mode === "AUTOPILOT" ? robotPosition?.position_side ?? "Flat"
                      : mainChartAccountId !== null ? mainChartPosition?.side ?? "Flat"
                      : mutationsAllowed ? positionSide : "Flat"}
                    averageEntryPrice={mode === "AUTOPILOT" ? (robotPosition?.average_entry === null || !robotPosition ? null : Number(robotPosition.average_entry))
                      : mainChartAccountId !== null ? (mainChartPosition?.averageEntry != null ? Number(mainChartPosition.averageEntry) : null)
                      : mutationsAllowed ? positionAverageEntry : null}
                    currentPrice={liveMidPrice}
                    compression={domCompression}
                    viewportGeometry={domViewportGeometry}
                  />
                  <DomPanel
                    book={market.book}
                    centerPrice={ladderCenterPrice}
                    onCenterPriceChange={setLadderCenterPrice}
                    ownOrders={mode === "AUTOPILOT" && !robotPosition ? [] : domOwnOrders}
                    ownOrdersReadOnly={draftAuthorityKey === null}
                    ownOrdersAccountLabel={mainChartAccountId !== null ? "MAIN" : "PAPER"}
                    positionSummary={mode === "AUTOPILOT" ? robotPosition : null}
                    onOwnOrderCancel={(orderId) => {
                      if (!draftAuthorityKey || currentDraftAuthorityKey.current !== draftAuthorityKey) return;
                      void cancelPaperLimit(orderId).catch(() => {});
                    }}
                    compression={domCompression}
                    onCompressionChange={setDomCompression}
                    fastLimitActive={fastLimitActive}
                    onFastLimitPriceSelect={submitDomLimit}
                    onViewportGeometryChange={setDomViewportGeometry}
                  />
              </aside>
            </>
          )}
        </div>
        <ModePanel
          mode={mode}
          onModeChange={setMode}
          onRobotPositionsLoaded={setRobotPositions}
          robotLivePositions={robotPositions}
          verifiedRobotPosition={robotPosition}
          verifiedRobotOrigin={robotGeometry.origin}
          symbol={tradingSymbol}
          paperState={currentPaperState}
          activeLimitOrders={
            activeLimitOrders
          }
          onLimitCancel={cancelPaperLimit}
          refreshPaperState={refreshPaperState}
          applyPaperState={applyPaperStateForSession}
          pendingActions={pendingActions}
          runPaperMutation={paperTradingStore.runMutation}
          sizingReferencePrice={sizingReferencePrice}
          authoritativeTickSize={
            market.tickSize === null ? null : String(market.tickSize)
          }
          limitDraftState={scopedLimitDraftState}
          dispatchLimitDraft={dispatchLimitDraft}
          onLimitDraftConfirm={submitLimitDraft}
          onFastLimitHoldChange={(intent) =>
            setFastLimitIntent(intent && draftAuthorityKey
              && currentDraftAuthorityKey.current === draftAuthorityKey
              ? { ...intent, origin: "chart-fast", authorityKey: draftAuthorityKey } : null)
          }
          selectedVolumes={selectedVolumes}
          onSelectedVolumeChange={(side, value) => {
            setSelectedVolumes((current) => updateSelectedVolume(current, side, value));
            const popupDraft = visibleLimitDrafts.find(
              (draft) => draft.origin === "limits-popup" && draft.side === side,
            );
            if (popupDraft) {
              dispatchLimitDraft({
                type: "update-volume",
                draftId: popupDraft.draftId,
                volume: { unit: "usdt", amount: value },
              });
            }
          }}
          onPositionSideChange={setPositionSide}
          onPositionAverageEntryChange={setPositionAverageEntry}
          protectionPositionSide={protectionPositionSide}
          onStopTap={() => {
            const result = beginStopDraft();
            setProtectionSettings({ leg: "STOP", symbol: tradingSymbol });
            return result;
          }}
          onStopHold={() => {
            beginStopDraft();
            setProtectionSettings({ leg: "STOP", symbol: tradingSymbol });
          }}
          stopActive={activeStopPrice !== null}
          stopSettingsOpen={protectionSettings?.leg === "STOP" && protectionSettings.symbol === tradingSymbol}
          stopPresetPercent={stopPresetPercent}
          stopReferencePrice={sizingReferencePrice}
          onStopSettingsApply={applyStopSettings}
          onStopPresetChange={updateStopPreset}
          onStopSettingsClose={() => {
            setProtectionSettings(null);
            dispatchStopDraft({ type: "clear" });
          }}
          onTakeTap={() => {
            const result = beginTakeDraft();
            setProtectionSettings({ leg: "TAKE", symbol: tradingSymbol });
            return result;
          }}
          onTakeHold={() => {
            beginTakeDraft();
            setProtectionSettings({ leg: "TAKE", symbol: tradingSymbol });
          }}
          takeActive={activeTakePrice !== null}
          takeSettingsOpen={protectionSettings?.leg === "TAKE" && protectionSettings.symbol === tradingSymbol}
          takePresetPercent={takePresetPercent}
          takeReferencePrice={sizingReferencePrice}
          onTakeSettingsApply={applyTakeSettings}
          onTakePresetChange={updateTakePreset}
          onTakeSettingsClose={() => {
            setProtectionSettings(null);
            dismissTakeDraft();
          }}
          onWorkspaceSymbolSelect={(nextSymbol) => void switchWorkspaceSymbol(nextSymbol,
            mode === "TERMINAL" && accountProjection?.provider === "BYBIT" && accountProjection.environment === "MAINNET") }
          accountOpen={accountOpen}
          onAccountToggle={() => setAccountOpen((open) => !open)}
          accountWorkspaceProjection={accountProjection}
          refreshMain={modeAccountSelection.refreshMain}
          modeAccountId={selectedModeAccountId}
          otherWorkspaceAccountId={modeAccountSelection.ready
            ? modeAccountSelection.preferences[mode === "AUTOPILOT" ? "TERMINAL" : "AUTOPILOT"] : null}
          onModeAccountSelect={modeAccountSelection.selectAccount}
          modeAccountError={modeAccountSelection.error}
          mutationsAllowed={mutationsAllowed}
          liveMarketAllowed={liveMarketAllowed}
          liveMarketGesture={liveMarketGesture}
          liveLimitAllowed={liveLimitAllowed}
          liveProtectionAllowed={liveProtectionAllowed}
        />
      </section>
    </main>
  );
}
