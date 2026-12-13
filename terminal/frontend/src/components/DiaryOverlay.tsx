import { useCallback, useEffect, useMemo, useRef, useState, type ComponentProps, type ReactNode } from "react";
import { marketApiRoutes } from "../marketData/apiRoutes";
import { AccountMenu } from "./AccountMenu";
import { OriginalEpisodeSignalChart, parseExactTradeOriginal, type TradeExecutionPoint } from "./OriginalEpisodeSignalChart";
import "./DiaryOverlay.css";

export type DiarySection = "FINREZ" | "PATTERNS" | "DEALS" | "TRADES" | "SETUPS" | "STATISTICS" | "MIRROR";
export type DiaryAccountMenuProps = Pick<ComponentProps<typeof AccountMenu>,
  "workspaceProjection" | "mode" | "selectedAccountId" | "otherWorkspaceAccountId" | "onSelectAccount" | "modeAccountError">;
type FinrezPeriod = "DAY" | "WEEK" | "MONTH" | "YEAR" | "ALL" | "CUSTOM";
type FinrezDateRange = { from: string; to: string };

function moscowToday(): string {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Europe/Moscow", year: "numeric", month: "2-digit", day: "2-digit",
  }).formatToParts(new Date());
  const part = (type: string) => parts.find(value => value.type === type)?.value ?? "";
  return `${part("year")}-${part("month")}-${part("day")}`;
}
type FinrezPnlFilter = "ALL" | "PROFIT" | "LOSS";
type FinrezSideFilter = "ALL" | "LONG" | "SHORT";
const NO_VERIFIED_PATTERN_FILTER = "__NO_VERIFIED_PATTERN__";
type DiaryFilter = "ALL" | "OPEN" | "CLOSED" | "ATTENTION";
type SetupFilter = "ALL" | "ATTENTION";

type TradeDetails = {
  identity: {
    trade_episode_id: string;
    symbol: string;
    side: "LONG" | "SHORT";
    environment: "PAPER" | "LIVE" | "HISTORICAL_REPLAY";
    controller_origin: string | null;
  };
  decision: {
    controller_origin: string | null;
    setup_id: string | null;
    strategy: string | null;
    decision_reason: string | null;
  };
  risk: {
    initial_risk: string | null;
    stop: string | null;
    take_profit: string | null;
  };
  orders_executions: Array<{
    execution_id: string;
    role: string;
    quantity: string;
    fee: string;
    occurred_at_ms: number;
  }>;
  management: {
    opening_price: string;
    average_entry: string;
    open_quantity: string;
  };
  outcome: {
    status: "OPEN" | "CLOSED";
    realized_price_pnl: string;
    execution_fees: string;
    net_pnl: string | null;
    readiness: "OPEN" | "CLOSED_INCOMPLETE" | "CLOSED_READY";
    missing_reasons: string[];
  };
  automatic_factors: null;
  notes: null;
};

type DiaryTrade = {
  trade_episode_id: string;
  symbol: string;
  side: "LONG" | "SHORT";
  environment: "PAPER" | "LIVE" | "HISTORICAL_REPLAY";
  controller_origin: string | null;
  opened_at_ms: number;
  closed_at_ms: number | null;
  opening_price: string;
  average_entry: string;
  exit_price: string | null;
  open_quantity: string;
  pnl: string | null;
  holding_duration_ms: number;
  readiness: "OPEN" | "CLOSED_INCOMPLETE" | "CLOSED_READY";
  needs_attention: boolean;
  missing_reasons: string[];
  details: TradeDetails;
};

type DiarySetup = {
  setup_instance_id: string;
  setup_id: string;
  symbol: string;
  timeframe: string;
  pattern: string;
  direction: "LONG" | "SHORT";
  strategy_version: string;
  hypothesis_id: string | null;
  entry_mode: string;
  origin: string;
  created_at_ms: number;
  status: string;
  decision_state: string | null;
  reason_code: string | null;
  controller: string | null;
  latest_decision_at_ms: number | null;
  trade_episode_ids: string[];
  needs_attention: boolean;
  missing_evidence: string[];
};

type MirrorLevelRow = {
  symbol: string;
  timeframe: string;
  level_id: string;
  status: string;
  lifecycle: string;
  candidate: boolean | null;
  freshness: string | null;
  rejection_reason: string | null;
  breakout: { direction: string; campaign_direction: string; open_time_ms: number; open: number; close: number } | null;
  breakout_evidence: { kind: string; body_atr: number | null } | null;
  level_label: string;
  mirror_origin_label?: string | null;
  mirror_role_label?: string | null;
  level_geometry_text: string;
  first_retest_text: string;
  imbalance_text: string;
  sources_text: string;
  parent_patterns: Array<{ pattern: string; formation_id: string | null }>;
  robot: { mode: string; risk_reason: string; paper_admission: string; paper_blockers: string[] } | null;
};

type MirrorLevelsResponse = {
  ok: boolean;
  levels: MirrorLevelRow[];
  counts: Record<string, number>;
  paper_admission: string;
  paper_blockers: string[];
};

type FactorCoverage = {
  eligible_closed: number;
  observed: number;
  coverage_ratio: string;
};

type DiaryStatistics = {
  sample: {
    total: number;
    eligible_closed_ready: number;
    excluded_open: number;
    excluded_incomplete: number;
  };
  pnl: {
    net_pnl: string | null;
    average_net_pnl: string | null;
    wins: number;
    losses: number;
    breakeven: number;
    win_rate: string | null;
    average_win: string | null;
    average_loss: string | null;
    payoff_ratio: string | null;
    profit_factor: string | null;
  };
  holding: {
    average_duration_ms: string | null;
  };
  coverage: {
    pnl_ready_ratio: string;
    post_trade_factors: Record<string, FactorCoverage>;
  };
};

type ClosedEpisodeLocator = {
  trade_episode_id: string;
  symbol: string;
  side: "LONG" | "SHORT";
  opened_at_ms: number;
  closed_at_ms: number;
  pnl_usdt: string;
  /** Optional exact execution-notional denominator, not leverage or margin ROI. */
  pnl_pct?: string;
  pnl_pct_basis?: "KNOWN_COST_PNL_OVER_EXECUTED_ENTRY_NOTIONAL";
  entry_notional_usdt?: string;
  execution_count: number;
  cohort: "ROBOT" | "MANUAL" | "ROBOT_MANUAL_CLOSE" | "JOINT_MANAGEMENT";
  replay_evidence: "EPISODE_INDEX_ONLY";
  opening_controller?: "ROBOT" | "MANUAL";
  setup_context?: unknown;
  verified_signal?: unknown;
};

type VerifiedEpisodePattern = (
  | (VerifiedEpisodeSetup & { source: "D2" })
  | { source: "WEDGE"; pattern: string; timeframe: string; candidateId: string }
  | { source: "ROBOT_ENTRY"; pattern: string; timeframe: string; candidateId: string }
) & { mirrorOriginLabel?: string; mirrorRoleLabel?: string; mirrorBoundaryTypeLabel?: string };

type FinrezTicker = { symbol: string; pnl_usdt: string; trade_count: number };
type FinrezResponse = {
  ok: boolean;
  account_id: string;
  owner: "MANUAL" | "ROBOT";
  period: FinrezPeriod;
  period_start_ms: number;
  period_end_ms?: number;
  date_from?: string;
  date_to?: string;
  as_of_ms: number;
  source_revision: number;
  source: "PAPER_EXECUTIONS_ATTRIBUTED";
  pnl_basis: "REALIZED_PRICE_MINUS_EXECUTION_FEES";
  tickers: FinrezTicker[];
  closed_episodes?: ClosedEpisodeLocator[];
  manual_interventions: FinrezTicker[];
  joint_management: FinrezTicker[];
  attribution_coverage: {
    status: "COMPLETE" | "PARTIAL";
    excluded_unattributed_episode_count: number;
    excluded_unattributed_execution_count: number;
  };
};

type DiaryTradesResponse = {
  ok: boolean;
  active_account_id: string;
  session_generation: number;
  environment: DiaryTrade["environment"];
  trades: DiaryTrade[];
};

type DiarySetupsResponse = {
  ok: boolean;
  source: "TRADING_DIARY_D2";
  setups: DiarySetup[];
};

export type DiaryStatisticsScope = {
  accountId: string;
  owner: "MANUAL" | "ROBOT";
};

type DiaryStatisticsResponse = {
  ok: boolean;
  account_id: string;
  owner: "MANUAL" | "ROBOT";
  source_revision: number;
  statistics: DiaryStatistics;
};

const tradeFilters: ReadonlyArray<{ id: DiaryFilter; label: string }> = [
  { id: "ALL", label: "Все" },
  { id: "OPEN", label: "Открытые" },
  { id: "CLOSED", label: "Закрытые" },
  { id: "ATTENTION", label: "Требуют внимания" },
];

const setupFilters: ReadonlyArray<{ id: SetupFilter; label: string }> = [
  { id: "ALL", label: "Все" },
  { id: "ATTENTION", label: "Требуют внимания" },
];

function formatDate(value: number | null): string {
  if (value === null) return "—";
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return "—";
  return new Intl.DateTimeFormat("ru-RU", {
    day: "2-digit",
    month: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  }).format(date);
}

function formatDuration(value: number): string {
  if (!Number.isFinite(value) || value < 0) return "—";
  const minutes = Math.floor(value / 60_000);
  if (minutes < 60) return `${minutes}м`;
  const hours = Math.floor(minutes / 60);
  const remainder = minutes % 60;
  if (hours < 24) return remainder ? `${hours}ч ${remainder}м` : `${hours}ч`;
  const days = Math.floor(hours / 24);
  return `${days}д ${hours % 24}ч`;
}

function formatRatio(value: string | null): string {
  if (value === null) return "—";
  const numeric = Number(value);
  if (!Number.isFinite(numeric)) return value;
  return new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 1 }).format(numeric * 100) + "%";
}

function formatDurationValue(value: string | null): string {
  if (value === null) return "—";
  return formatDuration(Number(value));
}

function sideLabel(side: "LONG" | "SHORT"): string {
  return side === "LONG" ? "ЛОНГ" : "ШОРТ";
}

function readinessLabel(trade: DiaryTrade): string {
  if (trade.readiness === "OPEN") return "ОТКРЫТА";
  if (trade.readiness === "CLOSED_READY") return "ГОТОВО";
  return "Нужны данные";
}

function matchesTradeFilter(trade: DiaryTrade, filter: DiaryFilter): boolean {
  if (filter === "OPEN") return trade.closed_at_ms === null;
  if (filter === "CLOSED") return trade.closed_at_ms !== null;
  if (filter === "ATTENTION") return trade.needs_attention;
  return true;
}


/** Display-only rounding. Immutable source strings remain untouched. */
export function displayTradePnl(value: string | null | undefined): string {
  if (value === null || value === undefined) return "—";
  const numeric = Number(value);
  if (!value.trim() || !Number.isFinite(numeric)) return "—";
  return new Intl.NumberFormat("ru-RU", {
    minimumFractionDigits: 2, maximumFractionDigits: 2,
  }).format(numeric);
}

/** Returns verified source-bound percent only; unknown/mismatched basis stays missing. */
function verifiedEntryNotionalReturn(deal: ClosedEpisodeLocator): string | null {
  if (deal.pnl_pct_basis !== "KNOWN_COST_PNL_OVER_EXECUTED_ENTRY_NOTIONAL"
    || typeof deal.pnl_pct !== "string" || !deal.pnl_pct.trim()
    || typeof deal.entry_notional_usdt !== "string" || !deal.entry_notional_usdt.trim()) return null;
  const pct = Number(deal.pnl_pct);
  const entryNotional = Number(deal.entry_notional_usdt);
  const pnl = Number(deal.pnl_usdt);
  if (!Number.isFinite(pct) || !Number.isFinite(entryNotional)
    || !Number.isFinite(pnl) || entryNotional <= 0) return null;
  const expected = (pnl / entryNotional) * 100;
  if (!Number.isFinite(expected)
    || Math.abs(expected - pct) > Math.max(1e-7, Math.abs(expected) * 1e-9)) return null;
  return (pct > 0 ? "+" : "") + displayTradePnl(deal.pnl_pct) + "%";
}

const ENTRY_RETURN_EXPLANATION =
  "PnL после известных комиссий / сумма номиналов фактических входов × 100. Не ROI на маржу, без учёта плеча и неизвестных внешних затрат.";

/** One authenticated owner click authorizes one exact closed PAPER episode.
 * The paired device later fetches JSON with its separate token; the browser
 * never sends PAPER data, a private DB path or a device credential.
 */
async function queueScopedEpisodeFacts(episodeId: string, owner: "ROBOT" | "MANUAL",
  revision: number, onNotice: (message: string) => void): Promise<void> {
  if (!/^te_[a-f0-9]{24}$/.test(episodeId) ||
      !Number.isSafeInteger(revision) || revision < 1)
    throw new Error("Неверная идентичность закрытой сделки");
  const response = await fetch("/api/diary/simulator-bridge/request", {
    method: "POST", credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      episode_id: episodeId, owner, source_revision: revision,
    }),
  });
  if (response.status === 409) throw new Error("Статистика изменилась. Обновите список сделок и повторите открытие.");
  if (!response.ok) throw new Error("Нет сопряжённого Симулятора для передачи JSON");
  const raw: unknown = await response.json();
  if (!raw || typeof raw !== "object") throw new Error("Нет подтверждения запроса");
  const receipt = raw as Record<string, unknown>;
  if (receipt.ok !== true || receipt.state !== "QUEUED" ||
      typeof receipt.request_id !== "string" || !/^[a-f0-9]{32}$/.test(receipt.request_id))
    throw new Error("Неверное подтверждение передачи");
  onNotice("Запрос подтверждённых исполнений передан локальному адаптеру. ID: " + episodeId);
  for (let i = 0; i < 12; i++) {
    if (i) await new Promise<void>(resolve => window.setTimeout(resolve, 1000));
    const check = await fetch("/api/diary/simulator-bridge/status", {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ request_id: receipt.request_id }),
    });
    if (!check.ok) throw new Error("Статус передачи недоступен");
    const status: unknown = await check.json();
    if (!status || typeof status !== "object") throw new Error("Неверный статус передачи");
    const result = status as Record<string, unknown>;
    if (result.ok !== true || result.request_id !== receipt.request_id ||
        !["QUEUED", "DELIVERED", "LAUNCHED", "FAILED", "EXPIRED"].includes(String(result.state)))
      throw new Error("Неверное подтверждение Симулятора");
    if (result.state === "LAUNCHED") {
      onNotice("Локальный адаптер сохранил JSON исполнений и запросил открытие сделки. " +
        "Полный журнал решений Робота не подтверждён. ID: " + episodeId);
      return;
    }
    if (result.state === "FAILED" || result.state === "EXPIRED")
      throw new Error("Адаптер не подтвердил получение JSON сделки");
  }
  throw new Error("Подтверждение синхронизации не получено");
}

/** The filmstrip carries only a typed ID, never a claimed full replay. */
function requestSimulatorLocator(episodeId: string, onNotice: (message: string) => void,
  scope?: { owner: "ROBOT" | "MANUAL"; revision: number }) {
  if (!/^te_[0-9a-f]{24}$/.test(episodeId)) {
    onNotice("Нет подтверждённого ID формата te_… для локального Симулятора.");
    return;
  }
  if (scope) {
    void queueScopedEpisodeFacts(episodeId, scope.owner, scope.revision, onNotice)
      .catch((error: unknown) => onNotice(
        (error instanceof Error ? error.message : "JSON сделки не передан") +
        ". ID для ручного поиска: " + episodeId,
      ));
    return;
  }
  try {
    if (/\bWindows\b/i.test(navigator.userAgent)) {
      const link = document.createElement("a");
      link.href = "bybitscanner-simulator://open?episode=" + episodeId;
      link.rel = "noopener noreferrer";
      link.target = "_blank";
      document.body.appendChild(link);
      try { link.click(); } finally { link.remove(); }
      onNotice("Windows получила запрос открыть Симулятор по ID " + episodeId
        + ". Свечи и решения не переданы; результат запуска не подтверждён.");
    } else {
      const clipboard = navigator.clipboard;
      if (typeof clipboard?.writeText !== "function") {
        onNotice("Скопируйте ID вручную для Симулятора: " + episodeId);
      } else {
        void clipboard.writeText(episodeId).then(
          () => onNotice("ID сделки скопирован для Симулятора: " + episodeId),
          () => onNotice("Скопируйте ID вручную для Симулятора: " + episodeId),
        );
      }
    }
  } catch {
    onNotice("Не удалось передать ID автоматически. Скопируйте: " + episodeId);
  }
}

/** Same action placement and icons for every statistics account/owner scope. */
function TradeActionButtons({ onDetails, onReplay }: {
  onDetails: () => void;
  onReplay?: () => void;
}) {
  return (
    <div className="diary-trade-actions" role="group" aria-label="Действия со сделкой">
      <button type="button" className="diary-trade-icon" aria-label="Подробности сделки"
        title="Подробности сделки" onClick={onDetails}>
        <svg viewBox="0 0 24 24" aria-hidden="true">
          <circle cx="10.6" cy="10.6" r="6.6" /><path d="m15.5 15.5 5.2 5.2" />
        </svg>
      </button>
      <button type="button" className="diary-trade-icon"
        aria-label="Открыть сделку в Симуляторе" title={onReplay
          ? "Открыть локальный Симулятор по ID сделки"
          : "Для открытия по ID нужен подтверждённый PAPER episode te_…"}
        disabled={!onReplay} onClick={onReplay}>
        <svg className="diary-filmstrip-icon" viewBox="0 0 24 24" aria-hidden="true">
          <rect x="2.2" y="4" width="19.6" height="16" rx="1.5" />
          <path d="M2.2 8h19.6M2.2 16h19.6" />
          <rect x="5" y="5" width="2" height="2" rx=".35" />
          <rect x="11" y="5" width="2" height="2" rx=".35" />
          <rect x="17" y="5" width="2" height="2" rx=".35" />
          <rect x="5" y="17" width="2" height="2" rx=".35" />
          <rect x="11" y="17" width="2" height="2" rx=".35" />
          <rect x="17" y="17" width="2" height="2" rx=".35" />
        </svg>
      </button>
    </div>
  );
}


type VerifiedEpisodeSetup = {
  pattern: string;
  timeframe: string;
  setupId: string;
  strategyVersion: string;
};

/** D2 is a separate observational store, not a reconstructed Robot decision.
 * Never infer a pattern by ticker/time or from execution-only facts.
 */
function exactD2Setup(facts: Record<string, unknown>, deal: ClosedEpisodeLocator): VerifiedEpisodeSetup | null {
  const context = facts.setup_context;
  if (!context || typeof context !== "object") return null;
  const d2 = context as Record<string, unknown>;
  if (d2.status !== "EXACT_D2_LINK" || d2.source !== "TRADING_DIARY_D2"
    || d2.consistency !== "INDEPENDENT_READ_SNAPSHOT_NOT_ATOMIC_WITH_PAPER"
    || d2.decision_scope !== "D2_OBSERVATIONS_NOT_ROBOT_RUNTIME_LOG"
    || !d2.setup || typeof d2.setup !== "object") return null;
  const setup = d2.setup as Record<string, unknown>;
  const allocations = facts.execution_allocations;
  if (!Array.isArray(allocations) || allocations.length < 1) return null;
  const first = allocations[0];
  if (!first || typeof first !== "object") return null;
  const openingController = (first as Record<string, unknown>).controller;
  if (openingController !== "ROBOT" && openingController !== "MANUAL") return null;
  if (setup.origin !== (openingController === "ROBOT" ? "ROBOT" : "TERMINAL_MANUAL")
    || setup.symbol !== deal.symbol || setup.direction !== deal.side
    || typeof setup.created_at_ms !== "number" || !Number.isSafeInteger(setup.created_at_ms)
    || setup.created_at_ms < 0 || setup.created_at_ms > deal.opened_at_ms) return null;
  const fields = [setup.pattern, setup.timeframe, setup.setup_id, setup.strategy_version];
  if (fields.some((value) => typeof value !== "string" || !value.trim() || value.length > 256)) return null;
  return {
    pattern: setup.pattern as string, timeframe: setup.timeframe as string,
    setupId: setup.setup_id as string, strategyVersion: setup.strategy_version as string,
  };
}

/** Accept only separately attested exact-ID Robot candidate-to-entry proof.
 * Neither a ticker/time match nor source metadata alone proves this label.
 */
function verifiedRobotSignal(
  deal: ClosedEpisodeLocator, report: FinrezResponse,
): Extract<VerifiedEpisodePattern, { source: "WEDGE" | "ROBOT_ENTRY" }> | null {
  if (report.account_id !== "paper" || report.owner !== "ROBOT" || deal.cohort !== "ROBOT"
    || !/^te_[0-9a-f]{24}$/.test(deal.trade_episode_id)) return null;
  const value = deal.verified_signal;
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const signal = value as Record<string, unknown>;
  const wedge = signal.evidence_scope === "EXACT_WEDGE_CANDIDATE_ENTRY_ORDER_EXECUTION_EPISODE"
    && ["Falling Wedge", "Rising Wedge"].includes(String(signal.pattern));
  const other = signal.evidence_scope === "EXACT_ROBOT_CANDIDATE_ENTRY_ORDER_EXECUTION_EPISODE"
    && typeof signal.pattern === "string" && !!signal.pattern.trim()
    && signal.pattern.length <= 128
    && !["Falling Wedge", "Rising Wedge"].includes(signal.pattern);
  if (signal.status !== "PROVEN" || (!wedge && !other)
    || signal.provenance !== "DURABLE_ROBOT_TRADE_METADATA_NOT_ORIGINAL_GEOMETRY"
    || signal.trade_episode_id !== deal.trade_episode_id
    || signal.source_revision !== report.source_revision
    || typeof signal.candidate_id !== "string"
    || !signal.candidate_id.trim() || signal.candidate_id.length > 256
    || typeof signal.source_timeframe !== "string"
    || !signal.source_timeframe.trim() || signal.source_timeframe.length > 40) return null;
  return {
    source: wedge ? "WEDGE" : "ROBOT_ENTRY",
    pattern: signal.pattern as string,
    timeframe: signal.source_timeframe, candidateId: signal.candidate_id,
    ...(!wedge && typeof signal.mirror_origin_label === "string"
      && signal.mirror_origin_label.trim() && signal.mirror_origin_label.length <= 256
      ? { mirrorOriginLabel: signal.mirror_origin_label,
          ...(typeof signal.mirror_role_label === "string" && signal.mirror_role_label.length <= 256
            ? { mirrorRoleLabel: signal.mirror_role_label } : {}),
          ...((signal.mirror_boundary_type_label === "Горизонтальная граница" || signal.mirror_boundary_type_label === "Наклонная граница")
            ? { mirrorBoundaryTypeLabel: signal.mirror_boundary_type_label as string } : {}) }
      : {}),
  };
}

function withD2Pattern(setup: VerifiedEpisodeSetup, deal: ClosedEpisodeLocator, report: FinrezResponse): VerifiedEpisodePattern {
  const robot = verifiedRobotSignal(deal, report);
  return { ...setup, source: "D2",
    ...(robot?.pattern === setup.pattern && robot.mirrorOriginLabel
      ? { mirrorOriginLabel: robot.mirrorOriginLabel, mirrorRoleLabel: robot.mirrorRoleLabel,
          mirrorBoundaryTypeLabel: robot.mirrorBoundaryTypeLabel } : {}) };
}

/** Split only MIRROR host strategy; preserve other host strategy groups and exact PnL. */
function episodePatternLabel(pattern: VerifiedEpisodePattern): string {
  return pattern.pattern === "MIRROR"
    ? pattern.mirrorOriginLabel || "Источник не подтверждён" : pattern.pattern;
}
function episodePatternKey(pattern: VerifiedEpisodePattern): string {
  return pattern.pattern === "MIRROR"
    ? "MIRROR:" + episodePatternLabel(pattern) : pattern.pattern;
}

function verifiedIndexedPattern(deal: ClosedEpisodeLocator, report: FinrezResponse): VerifiedEpisodePattern | null {
  if (deal.opening_controller === "ROBOT" || deal.opening_controller === "MANUAL") {
    const setup = exactD2Setup({
      setup_context: deal.setup_context,
      execution_allocations: [{ controller: deal.opening_controller }],
    }, deal);
    if (setup) return withD2Pattern(setup, deal, report);
  }
  return verifiedRobotSignal(deal, report);
}



function Value({ value }: { value: string | null | undefined }) {
  return <span>{value ?? "—"}</span>;
}

/** Present only reviewed pairing failures; raw replies may contain device secrets. */
async function pairingFailureReason(response: Response): Promise<string> {
  let code: unknown = null;
  try {
    const payload: unknown = await response.json();
    if (payload && typeof payload === "object" && "error" in payload)
      code = (payload as { error: unknown }).error;
  } catch {
    // Gateway HTML or malformed JSON: retain HTTP status, never echo body.
  }
  if (response.status === 503 && code === "simulator_bridge_disabled")
    return "Мост сопряжения отключён на сервере (HTTP 503)";
  if (response.status === 503 && code === "simulator_pairing_device_not_configured")
    return "Это устройство не настроено на сервере (HTTP 503)";
  if (response.status === 403 && code === "simulator_bridge_unauthorized")
    return "Сервер отклонил авторизацию или источник Telegram Mini App (HTTP 403)";
  if (response.status === 400 && code === "invalid_simulator_bridge_request")
    return "Сервер отклонил формат запроса (HTTP 400)";
  return "Сервер отклонил сопряжение (HTTP " + response.status + ")";
}

/** Owner click routes only a typed ID: local Windows link or paired VPS relay.
 * Neither path transfers PAPER facts or implies a complete historical replay.
 */
function SimulatorLaunchAction({ episodeId, allowLocalLaunch, owner = null, sourceRevision = null }: {
  episodeId: string; allowLocalLaunch: boolean;
  owner?: "ROBOT" | "MANUAL" | null; sourceRevision?: number | null;
}) {
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [pairingBusy, setPairingBusy] = useState(false);
  const [pairingCode, setPairingCode] = useState<string | null>(null);
  const [pairingNotice, setPairingNotice] = useState("");

  function copyEpisodeId() {
    // Copy only the visible identifier. No network request or protocol launch.
    try {
      if (typeof navigator.clipboard?.writeText !== "function") {
        setNotice("Копирование недоступно. Выделите ID вручную: " + episodeId);
        return;
      }
      void navigator.clipboard.writeText(episodeId).then(
        () => setNotice("ID сделки скопирован: " + episodeId),
        () => setNotice("Копирование недоступно. Выделите ID вручную: " + episodeId),
      );
    } catch {
      setNotice("Копирование недоступно. Выделите ID вручную: " + episodeId);
    }
  }

  async function preparePairing(deviceId: "owner-pc" | "owner-laptop") {
    if (pairingBusy || !allowLocalLaunch) return;
    setPairingBusy(true); setPairingCode(null); setPairingNotice("");
    let failure = "Нет ответа сервера (сеть или шлюз)";
    try {
      // Owner-authenticated HTTPS request, never an unauthenticated device
      // endpoint. Existing provisioned device slot; no new enrollment state.
      const response = await fetch("/api/diary/simulator-bridge/pair-code", {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ device_id: deviceId }),
      });
      if (!response.ok) {
        failure = await pairingFailureReason(response);
        throw new Error("pairing_rejected");
      }
      failure = "Ответ сервера не удалось прочитать (HTTP 200)";
      const raw: unknown = await response.json();
      const pair = raw as Record<string, unknown>;
      if (!raw || typeof raw !== "object" || pair.ok !== true
          || pair.device_id !== deviceId || typeof pair.code !== "string"
          || !/^[A-Z2-7]{24}$/.test(pair.code)
          || pair.expires_in_seconds !== 90) {
        failure = "Ответ сервера не прошёл проверку (HTTP 200)";
        throw new Error("pairing_invalid_response");
      }
      setPairingCode(pair.code);
      setPairingNotice("Введите одноразовый код в открытой «Машине времени» на этом ПК. Действует 90 секунд.");
      window.setTimeout(() => setPairingCode(current => current === pair.code ? null : current), 90_000);
    } catch {
      setPairingNotice("Подключение пока недоступно: " + failure
        + ". Запуск Симулятора и копирование ID остаются доступны.");
    } finally {
      setPairingBusy(false);
    }
  }

  async function requestLaunch() {
    if (busy) return;
    setBusy(true);
    if (allowLocalLaunch && owner && sourceRevision !== null &&
        /^te_[a-f0-9]{24}$/.test(episodeId)) {
      // Preserve the old one-click copy fallback when the paired device is offline.
      // Start clipboard access during the owner gesture, not after a network wait.
      let copied: Promise<boolean>;
      try {
        copied = navigator.clipboard?.writeText
          ? navigator.clipboard.writeText(episodeId).then(() => true, () => false)
          : Promise.resolve(false);
      } catch {
        copied = Promise.resolve(false);
      }
      try {
        await queueScopedEpisodeFacts(episodeId, owner, sourceRevision, setNotice);
        const suffix = await copied ? " Идентификатор скопирован." : "";
        if (suffix) setNotice(previous => previous + suffix);
      } catch (error) {
        const suffix = await copied ? " Идентификатор скопирован." : "";
        setNotice((error instanceof Error ? error.message : "JSON сделки не передан") +
          ". ID: " + episodeId + suffix);
      } finally {
        setBusy(false);
      }
      return;
    }
    // Clipboard permission belongs to the initial owner click, not an HTTP
    // response. Even when unavailable, display the exact ID for manual copy.
    let copied: Promise<boolean>;
    try {
      copied = typeof navigator.clipboard?.writeText === "function"
        ? navigator.clipboard.writeText(episodeId).then(() => true, () => false)
        : Promise.resolve(false);
    } catch {
      copied = Promise.resolve(false);
    }
    const allowed = allowLocalLaunch && /^te_[0-9a-f]{24}$/.test(episodeId);
    const onWindows = /\bWindows\b/i.test(navigator.userAgent);
    // Launch custom Windows URI synchronously in the actual click handler.
    // Awaiting clipboard permission first can lose browser user activation.
    let windowsError = false;
    if (allowed && onWindows) {
      try {
        const link = document.createElement("a");
        link.href = "bybitscanner-simulator://open?episode=" + episodeId;
        link.rel = "noopener noreferrer";
        link.target = "_blank";
        document.body.appendChild(link);
        try { link.click(); } finally { link.remove(); }
      } catch {
        windowsError = true;
      }
    }
    const suffix = (await copied)
      ? " Идентификатор скопирован."
      : " Автоматическое копирование ID недоступно.";
    try {
      if (allowed && onWindows) {
        setNotice((windowsError
          ? "Windows не смогла принять запрос открытия локальной утилиты."
          : "Запрос открытия утилиты отправлен Windows. Результат пока не подтверждён.") + suffix);
      } else if (allowed) {
        // Same-origin HTTPS owner UI. Nginx controls owner access; the relay
        // independently checks Origin. The paired PC supplies a separate
        // scoped token when it contacts the VPS (never given to this page).
        const response = await fetch("/api/diary/simulator-bridge/request", {
          method: "POST", credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ episode_id: episodeId }),
        });
        if (!response.ok) throw new Error("simulator_bridge_unavailable");
        const result: unknown = await response.json();
        const receipt = result as Record<string, unknown>;
        if (!result || typeof result !== "object" || receipt.ok !== true
          || receipt.state !== "QUEUED" || typeof receipt.request_id !== "string"
          || !/^[0-9a-f]{32}$/.test(receipt.request_id))
          throw new Error("invalid_simulator_bridge_receipt");
        setNotice("Запрос передан подключённому устройству. Проверяю подтверждение." + suffix);
        let state = "QUEUED";
        for (let attempt = 0; attempt < 8; attempt++) {
          // Check once immediately: an already connected adapter may have
          // acknowledged the job. Only subsequent checks need a delay.
          if (attempt > 0)
            await new Promise<void>((resolve) => window.setTimeout(resolve, 1000));
          const check = await fetch("/api/diary/simulator-bridge/status", {
            method: "POST", credentials: "same-origin",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ request_id: receipt.request_id }),
          });
          if (!check.ok) throw new Error("simulator_bridge_status_unavailable");
          const raw: unknown = await check.json();
          const status = raw as Record<string, unknown>;
          if (!raw || typeof raw !== "object" || status.ok !== true
            || status.request_id !== receipt.request_id
            || !["QUEUED", "DELIVERED", "LAUNCHED", "FAILED", "EXPIRED"].includes(String(status.state)))
            throw new Error("invalid_simulator_bridge_status");
          state = String(status.state);
          if (state === "LAUNCHED" || state === "FAILED" || state === "EXPIRED") break;
        }
        if (state === "LAUNCHED")
          setNotice("Локальная утилита подтвердила запрос открытия. Полная история ещё не передана." + suffix);
        else
          setNotice("Нет подтверждения открытия Симулятора на ПК или ноутбуке." + suffix);
      } else {
        setNotice("Автоматический запуск этой сделки недоступен." + suffix);
      }
    } catch {
      setNotice("Нет доступа к локальному Симулятору или адаптеру VPS." + suffix);
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="diary-simulator-launch">
      <button className="diary-detail-back" type="button" disabled={busy}
        onClick={() => void requestLaunch()}>
        {busy ? "Проверяю Симулятор…" : "Открыть в Симуляторе"}
      </button>
      <button className="diary-detail-back" type="button" onClick={copyEpisodeId}>
        Скопировать ID
      </button>
      {notice ? <p className="diary-finrez-coverage" role="status">{notice} ID: {episodeId}</p> : null}
      {allowLocalLaunch && /\bWindows\b/i.test(navigator.userAgent) ? (
        <div className="diary-simulator-pairing">
          <button type="button" className="diary-detail-back" disabled={pairingBusy}
            onClick={() => void preparePairing("owner-pc")}>Связать ПК</button>
          <button type="button" className="diary-detail-back" disabled={pairingBusy}
            onClick={() => void preparePairing("owner-laptop")}>Связать ноутбук</button>
          {pairingCode ? <code role="status" aria-label="Одноразовый код сопряжения">{pairingCode}</code> : null}
          {pairingNotice ? <p className="diary-finrez-coverage" role="status">{pairingNotice}</p> : null}
        </div>
      ) : null}
    </div>
  );
}

function TradeDetailsView({ trade, onBack }: { trade: DiaryTrade; onBack: () => void }) {
  const details = trade.details;
  return (
    <div className="diary-detail">
      <button className="diary-detail-back" onClick={onBack} type="button">← Сделки</button>

      <SimulatorLaunchAction episodeId={trade.trade_episode_id}
        allowLocalLaunch={trade.environment === "PAPER"} />
      <div className="diary-detail-title">
        <strong>{trade.symbol}</strong>
        <span className={`diary-trade-side ${trade.side.toLowerCase()}`}>{sideLabel(trade.side)}</span>
        <span>{trade.environment}</span>
        <span>{readinessLabel(trade)}</span>
      </div>

      <section className="diary-detail-section">
        <h3>Идентификация</h3>
        <dl>
          <div><dt>Эпизод сделки</dt><dd>{details.identity.trade_episode_id}</dd></div>
          <div><dt>Открыта</dt><dd>{formatDate(trade.opened_at_ms)}</dd></div>
          <div><dt>Закрыта</dt><dd>{formatDate(trade.closed_at_ms)}</dd></div>
          <div><dt>Контроллер / источник</dt><dd><Value value={details.identity.controller_origin} /></dd></div>
        </dl>
      </section>

      <section className="diary-detail-section">
        <h3>Решение</h3>
        <dl>
          <div><dt>Сетап</dt><dd><Value value={details.decision.setup_id} /></dd></div>
          <div><dt>Стратегия</dt><dd><Value value={details.decision.strategy} /></dd></div>
          <div><dt>Причина</dt><dd><Value value={details.decision.decision_reason} /></dd></div>
        </dl>
      </section>

      <section className="diary-detail-section">
        <h3>Риск</h3>
        <dl>
          <div><dt>Начальный риск</dt><dd><Value value={details.risk.initial_risk} /></dd></div>
          <div><dt>Стоп</dt><dd><Value value={details.risk.stop} /></dd></div>
          <div><dt>Тейк</dt><dd><Value value={details.risk.take_profit} /></dd></div>
        </dl>
      </section>

      <section className="diary-detail-section">
        <h3>Ордера / исполнения</h3>
        {details.orders_executions.length ? (
          <div className="diary-executions">
            {details.orders_executions.map((execution) => (
              <div key={`${execution.execution_id}:${execution.role}:${execution.occurred_at_ms}`}>
                <strong>{execution.role}</strong>
                <span>{execution.execution_id}</span>
                <span>{formatDate(execution.occurred_at_ms)}</span>
                <span>Количество {execution.quantity}</span>
                <span>Комиссия {execution.fee}</span>
              </div>
            ))}
          </div>
        ) : <p className="diary-missing">—</p>}
      </section>

      <section className="diary-detail-section">
        <h3>Ведение</h3>
        <dl>
          <div><dt>Цена открытия</dt><dd>{details.management.opening_price}</dd></div>
          <div><dt>Средняя цена входа</dt><dd>{details.management.average_entry}</dd></div>
          <div><dt>Открытый объём</dt><dd>{details.management.open_quantity}</dd></div>
        </dl>
      </section>

      <section className="diary-detail-section">
        <h3>Результат</h3>
        <dl>
          <div><dt>Статус</dt><dd>{details.outcome.status === "OPEN" ? "ОТКРЫТА" : "ЗАКРЫТА"}</dd></div>
          <div><dt>PnL по цене</dt><dd>{details.outcome.realized_price_pnl}</dd></div>
          <div><dt>Комиссии</dt><dd>{details.outcome.execution_fees}</dd></div>
          <div><dt>Чистый PnL</dt><dd><Value value={details.outcome.net_pnl} /></dd></div>
        </dl>
        {details.outcome.missing_reasons.length ? <small>{details.outcome.missing_reasons.join(", ")}</small> : null}
      </section>

      <section className="diary-detail-section">
        <h3>Автоматические факторы</h3>
        <p className="diary-missing">—</p>
      </section>

      <section className="diary-detail-section">
        <h3>Заметки / аннотации</h3>
        <p className="diary-missing">—</p>
      </section>
    </div>
  );
}

function SetupList({ setups }: { setups: DiarySetup[] }) {
  return (
    <div className="diary-setups-list">
      {setups.map((setup) => (
        <article className={`diary-setup-row ${setup.direction.toLowerCase()}`} key={setup.setup_instance_id}>
          <div className="diary-trade-heading">
            <strong>{setup.symbol}</strong>
            <span className="diary-trade-side">{sideLabel(setup.direction)}</span>
            <span>{setup.pattern}</span>
            <span>{setup.timeframe}</span>
            <span className={setup.needs_attention ? "attention" : ""}>{setup.status}</span>
          </div>

          <div className="diary-setup-metrics">
            <span>Создан {formatDate(setup.created_at_ms)}</span>
            <span>Режим входа {setup.entry_mode}</span>
            <span>Решение {setup.decision_state ?? "—"}</span>
            <span>Причина {setup.reason_code ?? "—"}</span>
          </div>

          <div className="diary-setup-metrics">
            <span>Сетап {setup.setup_id}</span>
            <span>Стратегия {setup.strategy_version}</span>
            <span>Контроллер {setup.controller ?? "—"}</span>
            <span>Сделка {setup.trade_episode_ids.length ? setup.trade_episode_ids.join(", ") : "—"}</span>
          </div>

          {setup.missing_evidence.length ? (
            <small className="diary-attention-detail">Не хватает данных: {setup.missing_evidence.join(", ")}</small>
          ) : null}
        </article>
      ))}
    </div>
  );
}

function MirrorList({ levels }: { levels: MirrorLevelRow[] }) {
  return (
    <div className="diary-setups-list">
      {levels.map((row) => (
        <article className={`diary-setup-row ${row.breakout?.campaign_direction?.toLowerCase() ?? ""}`} key={`${row.symbol}:${row.timeframe}:${row.level_id}`}>
          <div className="diary-trade-heading">
            <strong>{row.symbol}</strong>
            <span>{row.timeframe}m</span>
            <span className="diary-trade-side">{row.breakout ? `Пробой ${row.breakout.direction === "UP" ? "вверх" : "вниз"}` : "Ждёт пробоя"}</span>
            <span className={row.candidate ? "attention" : ""}>{row.candidate ? "КАНДИДАТ" : row.status}</span>
          </div>
          <div className="diary-setup-metrics">
            <strong>{row.mirror_origin_label || "Источник не подтверждён"}</strong>
            <span>Уровень {row.level_label}: {row.level_geometry_text}</span>
            {row.mirror_role_label ? <span>{row.mirror_role_label}</span> : null}
          </div>
          <div className="diary-setup-metrics">
            <span>Свеча пробоя {row.breakout ? `${formatDate(row.breakout.open_time_ms)} O ${row.breakout.open} C ${row.breakout.close}` : "—"}</span>
            <span>{row.breakout_evidence ? `${row.breakout_evidence.kind}${row.breakout_evidence.body_atr === null ? "" : ` ${row.breakout_evidence.body_atr.toFixed(2)} ATR`}` : "—"}</span>
          </div>
          <div className="diary-setup-metrics">
            <span>Ретест: {row.first_retest_text}</span>
            <span>Свежесть {row.freshness ?? "—"}</span>
            <span>Причина {row.rejection_reason ?? "—"}</span>
          </div>
          <div className="diary-setup-metrics">
            <span>FVG: {row.imbalance_text}</span>
          </div>
          <div className="diary-setup-metrics">
            <span>Связанные источники: {row.sources_text || "—"}</span>
            {row.parent_patterns.length ? <span>Связанные паттерны: {row.parent_patterns.map((parent) => parent.pattern).join(", ")}</span> : null}
          </div>
          {row.robot ? <small className="diary-attention-detail">Робот: {row.robot.mode}, PAPER {row.robot.paper_admission} ({row.robot.paper_blockers.join(", ")})</small> : null}
        </article>
      ))}
    </div>
  );
}

function StatisticsView({ statistics }: { statistics: DiaryStatistics }) {
  const mae = statistics.coverage.post_trade_factors["trade.mae_pct"];
  const mfe = statistics.coverage.post_trade_factors["trade.mfe_pct"];
  const capture = statistics.coverage.post_trade_factors["trade.exit_capture_ratio"];
  return (
    <div className="diary-detail">
      <section className="diary-detail-section">
        <h3>Выборка</h3>
        <dl>
          <div><dt>Всего сделок</dt><dd>{statistics.sample.total}</dd></div>
          <div><dt>Готовы для чистого PnL</dt><dd>{statistics.sample.eligible_closed_ready}</dd></div>
          <div><dt>Открытые</dt><dd>{statistics.sample.excluded_open}</dd></div>
          <div><dt>Закрытые с неполными данными</dt><dd>{statistics.sample.excluded_incomplete}</dd></div>
        </dl>
      </section>

      <section className="diary-detail-section">
        <h3>Результативность</h3>
        <dl>
          <div><dt>Чистый PnL</dt><dd><Value value={statistics.pnl.net_pnl} /></dd></div>
          <div><dt>Средний PnL на сделку</dt><dd><Value value={statistics.pnl.average_net_pnl} /></dd></div>
          <div><dt>Прибыльные / убыточные / в ноль</dt><dd>{statistics.pnl.wins} / {statistics.pnl.losses} / {statistics.pnl.breakeven}</dd></div>
          <div><dt>Доля прибыльных</dt><dd>{formatRatio(statistics.pnl.win_rate)}</dd></div>
          <div><dt>Средняя прибыль</dt><dd><Value value={statistics.pnl.average_win} /></dd></div>
          <div><dt>Средний убыток</dt><dd><Value value={statistics.pnl.average_loss} /></dd></div>
          <div><dt>Средняя прибыль / средний убыток</dt><dd><Value value={statistics.pnl.payoff_ratio} /></dd></div>
          <div><dt>Профит-фактор</dt><dd><Value value={statistics.pnl.profit_factor} /></dd></div>
        </dl>
      </section>

      <section className="diary-detail-section">
        <h3>Удержание позиции</h3>
        <dl>
          <div><dt>Среднее время в сделке</dt><dd>{formatDurationValue(statistics.holding.average_duration_ms)}</dd></div>
        </dl>
      </section>

      <section className="diary-detail-section">
        <h3>Полнота данных</h3>
        <dl>
          <div><dt>Готовность чистого PnL</dt><dd>{formatRatio(statistics.coverage.pnl_ready_ratio)}</dd></div>
          <div><dt>Покрытие MAE</dt><dd>{mae ? `${mae.observed}/${mae.eligible_closed} (${formatRatio(mae.coverage_ratio)})` : "—"}</dd></div>
          <div><dt>Покрытие MFE</dt><dd>{mfe ? `${mfe.observed}/${mfe.eligible_closed} (${formatRatio(mfe.coverage_ratio)})` : "—"}</dd></div>
          <div><dt>Покрытие качества выхода</dt><dd>{capture ? `${capture.observed}/${capture.eligible_closed} (${formatRatio(capture.coverage_ratio)})` : "—"}</dd></div>
        </dl>
      </section>
    </div>
  );
}

function validClosedEpisodes(report: FinrezResponse): boolean {
  if (!Array.isArray(report.closed_episodes)) return false;
  const seen = new Set<string>();
  const owners = report.owner === "ROBOT"
    ? ["ROBOT", "ROBOT_MANUAL_CLOSE", "JOINT_MANAGEMENT"]
    : ["MANUAL", "JOINT_MANAGEMENT"];
  return report.closed_episodes.every((deal) => {
    if (!deal || typeof deal.trade_episode_id !== "string" || !deal.trade_episode_id.trim()
      || seen.has(deal.trade_episode_id) || typeof deal.symbol !== "string"
      || !/^[A-Z0-9]{3,30}$/.test(deal.symbol)
      || !["LONG", "SHORT"].includes(deal.side)
      || !owners.includes(deal.cohort)
      || deal.replay_evidence !== "EPISODE_INDEX_ONLY"
      || !Number.isSafeInteger(deal.opened_at_ms) || deal.opened_at_ms < 0
      || !Number.isSafeInteger(deal.closed_at_ms) || deal.closed_at_ms < deal.opened_at_ms
      || deal.closed_at_ms < report.period_start_ms
      || deal.closed_at_ms > (report.period_end_ms ?? report.as_of_ms)
      || !Number.isSafeInteger(deal.execution_count) || deal.execution_count < 1
      || typeof deal.pnl_usdt !== "string" || !deal.pnl_usdt.trim()
      || !Number.isFinite(Number(deal.pnl_usdt))) return false;
    seen.add(deal.trade_episode_id);
    return true;
  });
}

const dealLabels: Record<ClosedEpisodeLocator["cohort"], string> = {
  ROBOT: "Робот",
  MANUAL: "Ручная сделка",
  ROBOT_MANUAL_CLOSE: "Робот · ручное закрытие",
  JOINT_MANAGEMENT: "Робот + ручное управление",
};

/** Compact label only; original verified pattern remains available in detail/title. */
function detailPatternLabel(pattern: string): string {
  if (pattern === "Rising Wedge") return "Восходящий клин";
  if (pattern === "Falling Wedge") return "Нисходящий клин";
  return pattern;
}

export function detailTimeframeLabel(timeframe: string): string {
  return ({ "1": "1M", M1: "1M", "1M": "1M", "5": "5M", M5: "5M", "5M": "5M",
    "15": "15M", M15: "15M", "15M": "15M",
    "60": "1H", H1: "1H", "1H": "1H",
    "240": "4H", H4: "4H", "4H": "4H",
    D: "1D", D1: "1D", "1D": "1D" } as Record<string, string>)[timeframe.toUpperCase()] ?? timeframe;
}

function compactDealPattern(pattern: string | null): string {
  if (pattern === "Falling Wedge") return "Клин ↘";
  if (pattern === "Rising Wedge") return "Клин ↗";
  return pattern ?? "не установлен";
}


/** Essential coverage stays visible; explanations expand only on demand. */
function CompactCoverage({ label, children }: { label: string; children: ReactNode }) {
  const [expanded, setExpanded] = useState(false);
  return (
    <div className="diary-finrez-coverage diary-compact-coverage">
      <button type="button" className="diary-coverage-toggle" aria-expanded={expanded}
        onClick={() => setExpanded(value => !value)}>
        <span>{label}</span>
        <svg viewBox="0 0 16 16" aria-hidden="true" className={expanded ? "expanded" : ""}>
          <path d="m4 6 4 4 4-4" fill="none" stroke="currentColor" strokeWidth="1.5" />
        </svg>
      </button>
      {expanded && <div className="diary-coverage-details">{children}</div>}
    </div>
  );
}

/** One accessible, proportional control for either pattern cards or closed deals. */
function OutcomeSplitBar({ kind, wins, losses, breakeven, filter, onFilter }: {
  kind: "deals" | "patterns"; wins: number; losses: number; breakeven: number;
  filter: FinrezPnlFilter; onFilter: (filter: FinrezPnlFilter) => void;
}) {
  const total = wins + losses + breakeven;
  const noun = kind === "deals" ? "сделок" : "паттернов";
  const plural = kind === "deals" ? "сделки" : "паттерны";
  const toggle = (next: FinrezPnlFilter) => onFilter(filter === next ? "ALL" : next);
  const pct = (count: number) => total > 0 ? count / total * 100 : 0;
  return (
    <div className="diary-outcome-distribution" role="group"
      aria-label={`Распределение результатов ${noun}`}>
      <div className="diary-outcome-track">
        <button type="button" className="diary-outcome-segment profit"
          aria-label={kind === "deals" ? "Прибыльные" : "Прибыльные паттерны"}
          title={`Прибыльных: ${wins}, ${pct(wins).toFixed(1)}%`}
          aria-pressed={filter === "PROFIT"} onClick={() => toggle("PROFIT")}
          disabled={wins === 0 && filter !== "PROFIT"}
          style={{ width: `${pct(wins)}%` }} />
        {breakeven > 0 ? <span className="diary-outcome-segment neutral"
          title={`В ноль: ${breakeven}, ${pct(breakeven).toFixed(1)}%`}
          style={{ width: `${pct(breakeven)}%` }} /> : null}
        <button type="button" className="diary-outcome-segment loss"
          aria-label={kind === "deals" ? "Убыточные" : "Убыточные паттерны"}
          title={`Убыточных: ${losses}, ${pct(losses).toFixed(1)}%`}
          aria-pressed={filter === "LOSS"} onClick={() => toggle("LOSS")}
          disabled={losses === 0 && filter !== "LOSS"}
          style={{ width: `${pct(losses)}%` }} />
      </div>
      <div className="diary-outcome-footer">
        <button type="button" className="diary-outcome-count profit"
          aria-label={`Показать прибыльные ${plural}`}
          aria-pressed={filter === "PROFIT"} disabled={wins === 0 && filter !== "PROFIT"}
          onClick={() => toggle("PROFIT")}>Прибыльных: {wins}</button>
        <button type="button" className="diary-outcome-total"
          aria-label={`Показать все ${plural}`}
          aria-pressed={filter === "ALL"}
          onClick={() => onFilter("ALL")}>Всего: {total}{breakeven > 0 ? ` · в ноль: ${breakeven}` : ""}</button>
        <button type="button" className="diary-outcome-count loss"
          aria-label={`Показать убыточные ${plural}`}
          aria-pressed={filter === "LOSS"} disabled={losses === 0 && filter !== "LOSS"}
          onClick={() => toggle("LOSS")}>Убыточных: {losses}</button>
      </div>
    </div>
  );
}

/** Exact sign; avoid Number underflow for tiny financial results. */
function verifiedPnlSign(value: string): -1 | 0 | 1 {
  const negative = value.trim().startsWith("-");
  const significantDigits = value.trim().replace(/^[+-]/, "").split(/[eE]/)[0].replace(/[^0-9]/g, "");
  if (!significantDigits.replace(/0/g, "")) return 0;
  return negative ? -1 : 1;
}

function ClosedDealsView({ report, symbolFilter, patternFilter, pnlFilter, sideFilter, onPnlFilterChange, onClearSymbolFilter }: {
  report: FinrezResponse; symbolFilter: string; patternFilter: string;
  pnlFilter: FinrezPnlFilter; sideFilter: FinrezSideFilter;
  onPnlFilterChange: (filter: FinrezPnlFilter) => void; onClearSymbolFilter: () => void;
}) {
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const tickerQuery = symbolFilter.trim().toUpperCase();
  const [downloading, setDownloading] = useState(false);
  const [downloadError, setDownloadError] = useState("");
  const [verifiedExport, setVerifiedExport] = useState<{ episodeId: string; json: string } | null>(null);
  const [copyNotice, setCopyNotice] = useState("");
  const [showExportText, setShowExportText] = useState(false);
  const [filmNotice, setFilmNotice] = useState("");

  const [executionRecord, setExecutionRecord] = useState<{
    id: string; revision?: number; points: TradeExecutionPoint[];
    episodeOriginal?: ReturnType<typeof parseExactTradeOriginal>;
  }>({ id: "", points: [] });
  const currentExecutionRecord = executionRecord.id === selectedId &&
    executionRecord.revision === report.source_revision ? executionRecord : null;
  const executionPoints = currentExecutionRecord?.points ?? [];
  const episodeOriginal = currentExecutionRecord?.episodeOriginal ?? null;
  const [verifiedSetups, setVerifiedSetups] = useState<Record<string, VerifiedEpisodeSetup | null>>({});
  const indexedVerifiedSetups = useMemo(() => {
    const proven: Record<string, VerifiedEpisodeSetup> = {};
    for (const deal of report.closed_episodes ?? []) {
      if (deal.opening_controller !== "ROBOT" && deal.opening_controller !== "MANUAL") continue;
      const setup = exactD2Setup({
        setup_context: deal.setup_context,
        execution_allocations: [{ controller: deal.opening_controller }],
      }, deal);
      if (setup) proven[deal.trade_episode_id] = setup;
    }
    return proven;
  }, [report.closed_episodes]);
  const setupFor = (episodeId: string): VerifiedEpisodeSetup | null =>
    Object.prototype.hasOwnProperty.call(verifiedSetups, episodeId)
      ? verifiedSetups[episodeId] : indexedVerifiedSetups[episodeId] ?? null;
  const patternFor = (deal: ClosedEpisodeLocator): VerifiedEpisodePattern | null => {
    const d2 = setupFor(deal.trade_episode_id);
    return d2 ? withD2Pattern(d2, deal, report) : verifiedRobotSignal(deal, report);
  };
  const contextDeals = useMemo(() => (report.closed_episodes ?? []).filter((deal) => {
    if (!deal.symbol.includes(tickerQuery)) return false;
    if (sideFilter !== "ALL" && deal.side !== sideFilter) return false;
    const setup = Object.prototype.hasOwnProperty.call(verifiedSetups, deal.trade_episode_id)
      ? verifiedSetups[deal.trade_episode_id]
      : indexedVerifiedSetups[deal.trade_episode_id];
    const verified = setup ? withD2Pattern(setup, deal, report) : verifiedRobotSignal(deal, report);
    const pattern = verified ? episodePatternKey(verified) : null;
    if (patternFilter === NO_VERIFIED_PATTERN_FILTER) return pattern === null;
    if (patternFilter && pattern !== patternFilter) return false;
    return true;
  }), [report.closed_episodes, report.source_revision, report.owner, tickerQuery, patternFilter, sideFilter, verifiedSetups, indexedVerifiedSetups]);
  const wins = contextDeals.filter((deal) => verifiedPnlSign(deal.pnl_usdt) > 0).length;
  const losses = contextDeals.filter((deal) => verifiedPnlSign(deal.pnl_usdt) < 0).length;
  const breakeven = contextDeals.length - wins - losses;
  const deals = useMemo(() => contextDeals.filter((deal) => {
    const sign = verifiedPnlSign(deal.pnl_usdt);
    return pnlFilter === "ALL" || (pnlFilter === "PROFIT" ? sign > 0 : sign < 0);
  }).sort((a, b) => {
    if (pnlFilter === "ALL") return 0; // Preserve API ordering when no result filter is active.
    const aPnl = Number(a.pnl_usdt), bPnl = Number(b.pnl_usdt);
    if (aPnl < bPnl) return pnlFilter === "LOSS" ? -1 : 1;
    if (aPnl > bPnl) return pnlFilter === "LOSS" ? 1 : -1;
    return b.closed_at_ms - a.closed_at_ms || a.trade_episode_id.localeCompare(b.trade_episode_id);
  }), [contextDeals, pnlFilter]);
  const selected = deals.find((deal) => deal.trade_episode_id === selectedId);
  const selectedPattern = selected ? patternFor(selected) : null;
  useEffect(() => {
    const deal = report.closed_episodes?.find((entry) => entry.trade_episode_id === selectedId);
    setExecutionRecord({ id: "", points: [] });
    if (!deal) return;
    let active = true;
    void fetch(marketApiRoutes.diaryEpisodeFacts(
      report.account_id, report.owner, deal.trade_episode_id, report.source_revision,
    ), { cache: "no-store" })
      .then(async (response) => {
        if (!response.ok) return null;
        const value: unknown = await response.json();
        if (!value || typeof value !== "object") return null;
        const facts = value as Record<string, unknown>;
        if (facts.ok !== true || facts.schema !== "BYBITSCANNER_CLOSED_EPISODE_FACTS_V1"
          || facts.namespace !== "PAPER_READ_ONLY"
          || facts.source !== "PAPER_EXECUTIONS_ATTRIBUTED"
          || facts.account_id !== report.account_id || facts.owner !== report.owner
          || facts.trade_episode_id !== deal.trade_episode_id
          || facts.source_revision !== report.source_revision
          || facts.symbol !== deal.symbol || facts.side !== deal.side
          || facts.cohort !== deal.cohort
          || facts.opened_at_ms !== deal.opened_at_ms
          || facts.closed_at_ms !== deal.closed_at_ms
          || facts.pnl_usdt !== deal.pnl_usdt
          || facts.replay_evidence !== "EXECUTION_FACTS_ONLY_NO_DECISIONS_OR_CANDLES"
          || !Array.isArray(facts.execution_allocations)
          || facts.execution_allocations.length !== deal.execution_count
          || facts.execution_allocations.length > 5000) return null;
        const points: TradeExecutionPoint[] = [];
        for (const row of facts.execution_allocations) {
          if (!row || typeof row !== "object") return null;
          const entry = row as Record<string, unknown>;
          const price = Number(entry.execution_price);
          const at = entry.occurred_at_ms;
          if (typeof entry.execution_id !== "string" || !entry.execution_id ||
              typeof entry.execution_price !== "string" ||
              !Number.isFinite(price) || price <= 0 ||
              typeof at !== "number" || !Number.isSafeInteger(at) ||
              at < deal.opened_at_ms || at > deal.closed_at_ms) return null;
          const orderSide = entry.order_side;
          // A marker must come from the recorded order side, never its index.
          // Keep separately verified setup evidence even if markers are unproven.
          if (orderSide !== "Buy" && orderSide !== "Sell")
            return { points: [], setup: exactD2Setup(facts, deal), episodeOriginal: null };
          points.push({ price, at, orderSide });
        }
        const signal = verifiedRobotSignal(deal, report);
        const episodeOriginal = signal ? parseExactTradeOriginal(facts, {
          candidateId: signal.candidateId, symbol: deal.symbol, timeframe: signal.timeframe,
          pattern: signal.pattern, side: deal.side, openedAtMs: deal.opened_at_ms,
          closedAtMs: deal.closed_at_ms, executions: points,
          marketScope: { episodeId: deal.trade_episode_id, accountId: report.account_id,
            owner: report.owner, revision: report.source_revision },
        }) : null;
        return { points, setup: exactD2Setup(facts, deal), episodeOriginal };
      })
      .then((result) => {
        if (!active || !result) return;
        setExecutionRecord({ id: deal.trade_episode_id, revision: report.source_revision,
          points: result.points, episodeOriginal: result.episodeOriginal });
        setVerifiedSetups((prior) => ({
          ...prior, [deal.trade_episode_id]: result.setup,
        }));
      })
      .catch(() => { /* No synthetic market data on archive errors. */ });
    return () => { active = false; };
  }, [selectedId, report.account_id, report.owner, report.source_revision, report.closed_episodes]);


  async function downloadFacts(deal: ClosedEpisodeLocator) {
    if (downloading) return;
    setDownloading(true);
    setDownloadError("");
    setVerifiedExport(null);
    setCopyNotice("");
    setShowExportText(false);
    try {
      const response = await fetch(marketApiRoutes.diaryEpisodeFacts(
        report.account_id, report.owner, deal.trade_episode_id, report.source_revision,
      ), { cache: "no-store" });
      if (response.status === 409) throw new Error("История обновилась — откройте Статистику заново.");
      if (!response.ok) throw new Error("Фактические исполнения этой сделки недоступны.");
      const raw: unknown = await response.json();
      if (!raw || typeof raw !== "object") throw new Error("Неверный формат истории сделки.");
      const facts = raw as Record<string, unknown>;
      if (facts.ok !== true || facts.schema !== "BYBITSCANNER_CLOSED_EPISODE_FACTS_V1"
        || facts.namespace !== "PAPER_READ_ONLY" || facts.source !== "PAPER_EXECUTIONS_ATTRIBUTED"
        || facts.account_id !== report.account_id || facts.owner !== report.owner
        || facts.source_revision !== report.source_revision
        || facts.trade_episode_id !== deal.trade_episode_id
        || facts.symbol !== deal.symbol || facts.side !== deal.side || facts.cohort !== deal.cohort
        || facts.opened_at_ms !== deal.opened_at_ms || facts.closed_at_ms !== deal.closed_at_ms
        || facts.pnl_usdt !== deal.pnl_usdt
        || facts.replay_evidence !== "EXECUTION_FACTS_ONLY_NO_DECISIONS_OR_CANDLES"
        || !Array.isArray(facts.execution_allocations)
        || facts.execution_allocations.length !== deal.execution_count
        || facts.execution_allocations.some((item: unknown) =>
          !item || typeof item !== "object" || !("execution_id" in item)
          || typeof item.execution_id !== "string" || !("execution_price" in item)
          || typeof item.execution_price !== "string"
        )) throw new Error("История сделки не совпала с выбранным эпизодом.");

      const json = JSON.stringify(facts, null, 2) + "\n";
      setVerifiedExport({ episodeId: deal.trade_episode_id, json });
      const blob = new Blob([json], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      try {
        const anchor = document.createElement("a");
        anchor.href = url;
        anchor.download = `episode-${deal.trade_episode_id}.json`;
        document.body.appendChild(anchor);
        anchor.click();
        anchor.remove();
      } finally {
        window.setTimeout(() => URL.revokeObjectURL(url), 0);
      }
    } catch (error) {
      setDownloadError(error instanceof Error ? error.message : "Не удалось выгрузить сделку.");
    } finally {
      setDownloading(false);
    }
  }

  if (selected) {
    return (
      <div className="diary-detail" aria-label="Детали закрытой сделки">
        <button className="diary-detail-back" onClick={() => setSelectedId(null)} type="button">← К сделкам</button>
        <div className="diary-detail-title">
          <strong>{selected.symbol}</strong>
          <span>{sideLabel(selected.side)}</span>
          <span>{dealLabels[selected.cohort]}</span>
        </div>
        <section className="diary-detail-section">
          <h3>Исторический эпизод</h3>
          <dl>
            <div><dt>ID сделки</dt><dd>{selected.trade_episode_id}</dd></div>
            <div><dt>Открыта</dt><dd>{formatDate(selected.opened_at_ms)}</dd></div>
            <div><dt>Закрыта</dt><dd>{formatDate(selected.closed_at_ms)}</dd></div>
            <div><dt>Исполнений</dt><dd>{selected.execution_count}</dd></div>
            <div><dt>PnL после комиссий</dt><dd title={selected.pnl_usdt}>{formatFinrezPnl(selected.pnl_usdt)}</dd></div>
            <div><dt>PnL % от номинала входа</dt><dd title={ENTRY_RETURN_EXPLANATION}>
              {verifiedEntryNotionalReturn(selected) ?? "—"}
            </dd></div>
            {verifiedEntryNotionalReturn(selected) ? (
              <div><dt>Фактический номинал входов</dt><dd title={selected.entry_notional_usdt}>
                {displayTradePnl(selected.entry_notional_usdt)} USDT
              </dd></div>
            ) : null}
          </dl>
        </section>
        <section className="diary-detail-section diary-pattern-detail" aria-label="Связь сделки с паттерном">
          <h3>Сетап и паттерн</h3>
          {selectedPattern ? (
            <dl>
              <div><dt>Паттерн</dt><dd>{selectedPattern.pattern === "MIRROR"
                ? "Зеркальный уровень" : detailPatternLabel(episodePatternLabel(selectedPattern))}</dd></div>
              {selectedPattern.pattern === "MIRROR" ? (
                <div><dt>Тип паттерна</dt><dd>{selectedPattern.mirrorBoundaryTypeLabel || "Тип не подтверждён"}</dd></div>
              ) : null}
              {selectedPattern.pattern !== "MIRROR" && selectedPattern.mirrorOriginLabel ? (
                <div><dt>Источник MIRROR</dt><dd>{selectedPattern.mirrorOriginLabel}</dd></div>
              ) : null}
              {selectedPattern.pattern !== "MIRROR" && selectedPattern.mirrorRoleLabel ? (
                <div><dt>Роль уровня</dt><dd>{selectedPattern.mirrorRoleLabel}</dd></div>
              ) : null}
              <div><dt>Таймфрейм</dt><dd>{detailTimeframeLabel(selectedPattern.timeframe)}</dd></div>
              {selectedPattern.source === "D2" ? (
                <>
                  <div><dt>ID сетапа</dt><dd>{selectedPattern.setupId}</dd></div>
                  <div><dt>Версия стратегии</dt><dd>{selectedPattern.strategyVersion}</dd></div>
                </>
              ) : (
                <div><dt>ID кандидата Robot</dt><dd>{selectedPattern.candidateId}</dd></div>
              )}
            </dl>
          ) : <p className="diary-finrez-basis">Связь с паттерном по точному ID не подтверждена.</p>}
          <small>{selectedPattern?.source === "WEDGE" || selectedPattern?.source === "ROBOT_ENTRY"
            ? (episodeOriginal
              ? (selectedPattern.pattern === "MIRROR"
                ? "Источник: точная цепочка Robot candidate → entry order → execution → episode и проверенный архив пробоя MIRROR. Не D2, без журнала решений."
                : "Источник: точная цепочка Robot candidate → entry order → execution → episode и проверенный архив исходного сигнала. Не D2, без журнала решений.")
              : "Источник: точная цепочка Robot candidate → entry order → execution → episode. Не D2, без исходной геометрии и журнала решений.")
            : "Источник при наличии D2-связи: отдельные наблюдения Trading Diary D2, не полный журнал решений Робота."}</small>
        </section>
        <OriginalEpisodeSignalChart key={selected.trade_episode_id + ':' + report.source_revision}
          marketScope={{ episodeId: selected.trade_episode_id, accountId: report.account_id,
            owner: report.owner, revision: report.source_revision }}
          candidateId={verifiedRobotSignal(selected, report)?.candidateId ?? null}
          symbol={selected.symbol}
          timeframe={verifiedRobotSignal(selected, report)?.timeframe ?? null}
          pattern={verifiedRobotSignal(selected, report)?.pattern ?? null}
          side={selected.side} openedAtMs={selected.opened_at_ms}
          closedAtMs={selected.closed_at_ms} executions={executionPoints} episodeOriginal={episodeOriginal} />
        <SimulatorLaunchAction episodeId={selected.trade_episode_id}
          allowLocalLaunch={report.account_id === "paper"}
          owner={report.owner} sourceRevision={report.source_revision} />
        <button className="diary-detail-back" type="button" disabled={downloading}
          onClick={() => void downloadFacts(selected)}>
          {downloading ? "Выгружаю факты…" : "Скачать JSON исполнений"}
        </button>
        {downloadError ? <p className="diary-finrez-coverage" role="alert">{downloadError}</p> : null}
        {verifiedExport?.episodeId === selected.trade_episode_id ? (
          <div className="diary-detail-section">
            <p>Если Telegram не сохранил файл, скопируйте проверенный JSON сделки.</p>
            <button className="diary-detail-back" type="button" onClick={() => {
              setCopyNotice("");
              void (async () => {
                try {
                  if (!navigator.clipboard?.writeText) throw new Error("clipboard unavailable");
                  await navigator.clipboard.writeText(verifiedExport.json);
                  setCopyNotice("JSON скопирован в буфер обмена.");
                } catch {
                  setShowExportText(true);
                  setCopyNotice("Копирование недоступно. Выделите JSON ниже и скопируйте вручную.");
                }
              })();
            }}>Скопировать JSON</button>
            {copyNotice ? <p role="status">{copyNotice}</p> : null}
            {showExportText ? <textarea readOnly aria-label="Проверенный JSON сделки"
              value={verifiedExport.json} rows={8} style={{ width: "100%" }} /> : null}
          </div>
        ) : null}
        <p className="diary-finrez-basis" role="status">
          Это не воспроизведение. JSON содержит только реальные зарегистрированные исполнения. Свечи, решения робота
          и полное воспроизведение в локальном Симуляторе пока не подключены.
        </p>
      </div>
    );
  }
  return (
    <div className="diary-detail" aria-label="Закрытые сделки по эпизодам">
      {tickerQuery !== "" ? (
        <div className="diary-finrez-filter">
          <button type="button" className="diary-detail-back" onClick={onClearSymbolFilter}>
            {patternFilter ? "← Все тикеры" : "← Все сделки"}
          </button>
          <span>Сделки по {tickerQuery}</span>
        </div>
      ) : null}
      {report.attribution_coverage.status === "PARTIAL" ? (
        <CompactCoverage label="Не все сделки учтены">
          Исключено сделок: {report.attribution_coverage.excluded_unattributed_episode_count}.
          {" "}Не подтверждено, кто ими управлял.
        </CompactCoverage>
      ) : null}
      <OutcomeSplitBar kind="deals" wins={wins} losses={losses} breakeven={breakeven}
        filter={pnlFilter} onFilter={onPnlFilterChange} />
      {deals.length === 0 ? <p className="diary-state">
        {pnlFilter === "LOSS" ? "Нет убыточных сделок по выбранным фильтрам"
          : pnlFilter === "PROFIT" ? "Нет прибыльных сделок по выбранным фильтрам"
            : patternFilter || sideFilter !== "ALL" ? "По выбранным фильтрам сделок нет"
              : "Нет подтверждённых закрытых сделок за выбранный период"}
      </p> : (
        <div className="diary-trades-list">
          {deals.map((deal) => (
            <div className={`diary-trade-entry ${deal.side.toLowerCase()}`} key={deal.trade_episode_id}>
              <button className={`diary-trade-row diary-closed-deal-row ${deal.side.toLowerCase()} ${Number(deal.pnl_usdt) > 0 ? "pnl-positive" : Number(deal.pnl_usdt) < 0 ? "pnl-negative" : "pnl-flat"}`}
                type="button" onClick={() => setSelectedId(deal.trade_episode_id)}>
                <div className="diary-trade-heading">
                  <strong>{deal.symbol}</strong>
                  <span className="diary-deal-pattern"
                    title={patternFor(deal)?.source === "D2"
                      ? "Точная связь эпизода с наблюдательным сетапом Diary D2"
                      : patternFor(deal)?.source === "WEDGE" || patternFor(deal)?.source === "ROBOT_ENTRY"
                        ? "Подтверждённый паттерн по точным идентификаторам входа Robot, не D2"
                        : "Связь сделки с паттерном пока не подтверждена"}>
                    {compactDealPattern(patternFor(deal) ? episodePatternLabel(patternFor(deal)!) : null)}
                  </span>
                  <span className={`diary-trade-side ${deal.side.toLowerCase()}`}>{deal.side}</span>
                </div>
                <div className="diary-trade-meta">
                  <span>{dealLabels[deal.cohort]}</span>
                  <span>{formatDate(deal.opened_at_ms)} → {formatDate(deal.closed_at_ms)}</span>
                </div>
                <div className="diary-trade-metrics">
                  <span className={Number(deal.pnl_usdt) > 0 ? "profit" : Number(deal.pnl_usdt) < 0 ? "loss" : ""}
                    title={deal.pnl_usdt}>
                    PnL: {formatFinrezPnl(deal.pnl_usdt)}{" "}
                    <span title={verifiedEntryNotionalReturn(deal)
                      ? ENTRY_RETURN_EXPLANATION
                      : "Процент недоступен без подтверждённой базы расчёта"}>
                      ({verifiedEntryNotionalReturn(deal) ?? "—"})
                    </span>
                  </span>
                  <span>Исполнений: {deal.execution_count}</span>
                </div>
              </button>
              <TradeActionButtons onDetails={() => setSelectedId(deal.trade_episode_id)}
                onReplay={/^te_[0-9a-f]{24}$/.test(deal.trade_episode_id) && report.account_id === "paper"
                  ? () => requestSimulatorLocator(deal.trade_episode_id, setFilmNotice,
              { owner: report.owner, revision: report.source_revision }) : undefined} />
            </div>
          ))}
        </div>
      )}
      {filmNotice ? <p className="diary-finrez-coverage" role="status">{filmNotice}</p> : null}
      {downloadError ? <p className="diary-finrez-coverage" role="alert">{downloadError}</p> : null}
    </div>
  );
}

function formatFinrezPnl(value: string): string {
  // Presentation only: exact source PnL stays unchanged.
  const amount = Number(value);
  if (!Number.isFinite(amount)) return "—";
  if (amount === 0) return "0 USDT";
  const sign = amount > 0 ? "+" : "-";
  const magnitude = Math.abs(amount);
  // Never display a tiny nonzero loss/profit as zero after cent rounding.
  if (magnitude < 0.005) return `${sign}<0,01 USDT`;
  return `${sign}${new Intl.NumberFormat("ru-RU", {
    minimumFractionDigits: 2, maximumFractionDigits: 2,
  }).format(magnitude)} USDT`;
}

function FinrezTickerRow({ ticker, onSelectTicker }: {
  ticker: FinrezTicker; onSelectTicker: (symbol: string) => void;
}) {
  return (
    <div className="diary-finrez-row">
      <strong title={ticker.symbol}>{ticker.symbol}</strong>
      <span title={`${ticker.pnl_usdt} USDT`}
        className={Number(ticker.pnl_usdt) > 0 ? "profit" : Number(ticker.pnl_usdt) < 0 ? "loss" : ""}>
        {formatFinrezPnl(ticker.pnl_usdt)}
      </span>
      <button type="button" className="diary-finrez-list-button"
        aria-label={`Показать сделки по ${ticker.symbol}`}
        title="Показать отдельные сделки по тикеру"
        onClick={() => onSelectTicker(ticker.symbol)}>
        <svg viewBox="0 0 24 24" aria-hidden="true">
          <path d="M8 6h13M8 12h13M8 18h13M3.5 6h.01M3.5 12h.01M3.5 18h.01" />
        </svg>
      </button>
    </div>
  );
}


/** Exact decimal aggregation for presentation; original immutable PnL is unchanged. */
function sumVerifiedPnl(values: string[]): string | null {
  const parts = values.map((value) => {
    const match = /^([+-]?)(\d+)(?:\.(\d+))?(?:[eE]([+-]?\d+))?$/.exec(value.trim());
    if (!match) return null;
    const fraction = match[3] ?? "";
    const exponent = Number(match[4] ?? "0");
    if (!Number.isSafeInteger(exponent) || Math.abs(exponent) > 100
      || (match[2] + fraction).length > 100) return null;
    let scale = fraction.length - exponent;
    if (Math.abs(scale) > 100) return null;
    let coefficient = BigInt((match[1] === "-" ? "-" : "") + match[2] + fraction);
    if (scale < 0) {
      coefficient *= 10n ** BigInt(-scale);
      scale = 0;
    }
    return { coefficient, scale };
  });
  if (parts.some((part) => part === null)) return null;
  const parsed = parts as Array<{ coefficient: bigint; scale: number }>;
  const scale = parsed.reduce((max, part) => Math.max(max, part.scale), 0);
  const total = parsed.reduce((sum, part) =>
    sum + part.coefficient * 10n ** BigInt(scale - part.scale), 0n);
  const digits = (total < 0n ? -total : total).toString().padStart(scale + 1, "0");
  const integer = scale ? digits.slice(0, -scale) : digits;
  const fraction = scale ? digits.slice(-scale).replace(/0+$/, "") : "";
  return (total < 0n ? "-" : "") + integer + (fraction ? "." + fraction : "");
}


/** Sort financial totals without floating-point rounding or locale heuristics. */
function compareExactPnlDescending(left: string | null, right: string | null): number {
  if (left === null || right === null) return left === right ? 0 : left === null ? 1 : -1;
  const parse = (value: string) => {
    const [whole, fraction = ""] = value.split(".");
    return { units: BigInt(whole + fraction), scale: fraction.length };
  };
  const a = parse(left), b = parse(right);
  const scale = Math.max(a.scale, b.scale);
  const x = a.units * (10n ** BigInt(scale - a.scale));
  const y = b.units * (10n ** BigInt(scale - b.scale));
  return x === y ? 0 : x > y ? -1 : 1;
}

function PatternsView({ report, symbolFilter, onSelectPattern }: {
  report: FinrezResponse; symbolFilter: string;
  onSelectPattern: (pattern: string, result: FinrezPnlFilter) => void;
}) {
  const tickerQuery = symbolFilter.trim().toUpperCase();
  const [resultFilter, setResultFilter] = useState<FinrezPnlFilter>("ALL");
  const episodes = (report.closed_episodes ?? []).filter((deal) => deal.symbol.includes(tickerQuery));
  const groups = new Map<string, {
    pattern: string; filterKey: string; cohort: ClosedEpisodeLocator["cohort"]; deals: ClosedEpisodeLocator[];
    d2Count: number; wedgeCount: number; robotEntryCount: number;
  }>();
  let provenCount = 0;
  for (const deal of episodes) {
    const pattern = verifiedIndexedPattern(deal, report);
    if (!pattern) continue;
    provenCount += 1;
    const filterKey = episodePatternKey(pattern);
    const key = JSON.stringify([filterKey, deal.cohort]);
    const group = groups.get(key);
    if (group) {
      group.deals.push(deal);
      if (pattern.source === "D2") group.d2Count += 1;
      else if (pattern.source === "WEDGE") group.wedgeCount += 1;
      else group.robotEntryCount += 1;
    } else groups.set(key, {
      pattern: episodePatternLabel(pattern), filterKey, cohort: deal.cohort, deals: [deal],
      d2Count: pattern.source === "D2" ? 1 : 0,
      wedgeCount: pattern.source === "WEDGE" ? 1 : 0,
      robotEntryCount: pattern.source === "ROBOT_ENTRY" ? 1 : 0,
    });
  }
  const ranked = [...groups.values()].map((group) => ({
    ...group,
    pnl: sumVerifiedPnl(group.deals.map((deal) => deal.pnl_usdt)),
  })).sort((a, b) => compareExactPnlDescending(a.pnl, b.pnl)
    || a.pattern.localeCompare(b.pattern, "ru") || a.cohort.localeCompare(b.cohort));
  const wins = ranked.filter((row) => row.pnl !== null && verifiedPnlSign(row.pnl) > 0).length;
  const losses = ranked.filter((row) => row.pnl !== null && verifiedPnlSign(row.pnl) < 0).length;
  const breakeven = ranked.filter((row) => row.pnl !== null && verifiedPnlSign(row.pnl) === 0).length;
  const rows = ranked.filter((row) => row.pnl !== null && (
    resultFilter === "ALL" || (resultFilter === "PROFIT"
      ? verifiedPnlSign(row.pnl) > 0 : verifiedPnlSign(row.pnl) < 0)
  )).sort((a, b) => resultFilter === "LOSS"
    ? compareExactPnlDescending(b.pnl, a.pnl) : 0);
  // All: most profitable first. Red: worst proven net PnL first.
  return (
    <section className="diary-finrez" aria-label="Паттерны по подтверждённым сделкам">
      <OutcomeSplitBar kind="patterns" wins={wins} losses={losses} breakeven={breakeven}
        filter={resultFilter} onFilter={setResultFilter} />
      <CompactCoverage label={`Подтверждено: ${provenCount} из ${episodes.length} сделок`}>
        Здесь показаны только сделки с достоверно подтверждённым паттерном.
        Остальные сделки не считаются убыточными или нулевыми.
        {report.attribution_coverage.status === "PARTIAL"
          ? " Не все сделки включены в финансовый отчёт: происхождение части исполнений не подтверждено."
          : ""}
      </CompactCoverage>
      {rows.length === 0 ? <p className="diary-state">
        {ranked.length === 0 ? "Нет сделок с подтверждённым паттерном за выбранный период"
          : "Нет паттернов с выбранным финансовым результатом"}
      </p> : (
        <>
          <div className="diary-finrez-list">
            {rows.map((row) => {
              const wins = row.deals.filter((deal) => verifiedPnlSign(deal.pnl_usdt) > 0).length;
              const losses = row.deals.filter((deal) => verifiedPnlSign(deal.pnl_usdt) < 0).length;
              const sign = row.pnl === null ? 0 : verifiedPnlSign(row.pnl);
              return <button type="button"
                className="diary-finrez-row diary-finrez-row-action diary-pattern-card"
                key={JSON.stringify([row.filterKey, row.cohort])}
                aria-label={`Показать все сделки по паттерну ${row.pattern}`}
                title="Перейти к сделкам с подтверждённым паттерном"
                onClick={() => onSelectPattern(row.filterKey, resultFilter)}>
                <span className="diary-pattern-label">
                  <strong title={row.pattern}>{row.pattern}</strong>
                  <small>{dealLabels[row.cohort]} · сделок: {row.deals.length} · прибыльных: {wins} · убыточных: {losses} · D2: {row.d2Count} · Wedge: {row.wedgeCount} · Robot ID: {row.robotEntryCount}</small>
                </span>
                <span title={row.pnl === null ? "Точная сумма недоступна" : row.pnl + " USDT"}
                  className={sign > 0 ? "profit" : sign < 0 ? "loss" : ""}>
                  {row.pnl === null ? "—" : formatFinrezPnl(row.pnl)}
                </span>
                <span className="diary-pattern-drilldown" aria-hidden="true">›</span>
              </button>;
            })}
          </div>
        </>
      )}
    </section>
  );
}


type FinrezMoneyTotals = { profit: string; loss: string; net: string };

/** Split individual closed episode net PnL, never the netted ticker ranks.
 * Exact Robot/Manual cohort sums must reconcile with the existing ticker API.
 * Assisted and joint episodes are excluded, not counted in either scope.
 */
function verifiedFinrezMoneyTotals(report: FinrezResponse): FinrezMoneyTotals | null {
  if (!validClosedEpisodes(report)) return null;
  const episodes = (report.closed_episodes ?? []).filter((deal) => deal.cohort === report.owner);
  if (report.attribution_coverage.status === "PARTIAL" && episodes.length === 0) return null;
  const net = sumVerifiedPnl(episodes.map((deal) => deal.pnl_usdt));
  const tickerNet = sumVerifiedPnl(report.tickers.map((ticker) => ticker.pnl_usdt));
  if (net === null || tickerNet === null || net !== tickerNet) return null;
  // A matching grand total alone can conceal swapped or offsetting ticker PnL.
  // Reconcile each proved episode group to its own immutable API ticker row.
  const pnlBySymbol = new Map<string, string[]>();
  for (const deal of episodes) {
    const values = pnlBySymbol.get(deal.symbol) ?? [];
    values.push(deal.pnl_usdt);
    pnlBySymbol.set(deal.symbol, values);
  }
  if (pnlBySymbol.size !== report.tickers.length
    || report.tickers.some((ticker) => {
      const values = pnlBySymbol.get(ticker.symbol);
      return values === undefined || sumVerifiedPnl(values) !== sumVerifiedPnl([ticker.pnl_usdt]);
    })) return null;
  const profit = sumVerifiedPnl(episodes.filter((deal) => verifiedPnlSign(deal.pnl_usdt) > 0)
    .map((deal) => deal.pnl_usdt));
  const loss = sumVerifiedPnl(episodes.filter((deal) => verifiedPnlSign(deal.pnl_usdt) < 0)
    .map((deal) => deal.pnl_usdt.slice(1)));
  return profit === null || loss === null ? null : { profit, loss, net };
}

function FinrezMoneyBar({ report, filter, onFilter }: {
  report: FinrezResponse; filter: FinrezPnlFilter;
  onFilter: (next: FinrezPnlFilter) => void;
}) {
  const totals = verifiedFinrezMoneyTotals(report);
  if (totals === null) return <CompactCoverage label="Финансовая полоса недоступна">
    {report.tickers.length === 0
      ? "Нет подтверждённого результата за этот период."
      : "Суммы сделок и тикеров не удалось сверить."}
    {" "}Это не нулевой результат.
  </CompactCoverage>;
  const gross = Number(totals.profit) + Number(totals.loss);
  const profitPct = gross > 0 ? Number(totals.profit) / gross * 100 : 0;
  const lossPct = gross > 0 ? 100 - profitPct : 0;
  const toggle = (next: FinrezPnlFilter) => onFilter(filter === next ? "ALL" : next);
  const lossSigned = totals.loss === "0" ? "0" : "-" + totals.loss;
  return (
    <div className="diary-outcome-distribution diary-finrez-money" role="group"
      aria-label="Финрез: прибыль и убыток в USDT">
      <div className="diary-outcome-track">
        <button type="button" className="diary-outcome-segment profit"
          aria-label="Прибыль за период" aria-pressed={filter === "PROFIT"}
          disabled={totals.profit === "0" && filter !== "PROFIT"}
          title={`Прибыль за период: ${totals.profit} USDT · ${profitPct.toFixed(1)}%`}
          onClick={() => toggle("PROFIT")} style={{ width: `${profitPct}%` }} />
        <button type="button" className="diary-outcome-segment loss"
          aria-label="Убыток за период" aria-pressed={filter === "LOSS"}
          disabled={totals.loss === "0" && filter !== "LOSS"}
          title={`Убыток за период: ${lossSigned} USDT · ${lossPct.toFixed(1)}%`}
          onClick={() => toggle("LOSS")} style={{ width: `${lossPct}%` }} />
      </div>
      <div className="diary-outcome-footer">
        <button type="button" className="diary-outcome-count profit"
          aria-label="Показать прибыльные тикеры" aria-pressed={filter === "PROFIT"}
          disabled={totals.profit === "0" && filter !== "PROFIT"}
          onClick={() => toggle("PROFIT")}>
          Прибыль: {formatFinrezPnl(totals.profit)}
        </button>
        <button type="button" className="diary-outcome-total"
          aria-label="Показать все тикеры" aria-pressed={filter === "ALL"}
          onClick={() => onFilter("ALL")}>
          {report.attribution_coverage.status === "PARTIAL" ? "Частичный итог" : "Итог"}
          <strong className={verifiedPnlSign(totals.net) > 0 ? "profit"
            : verifiedPnlSign(totals.net) < 0 ? "loss" : ""}>
            {formatFinrezPnl(totals.net)}
          </strong>
        </button>
        <button type="button" className="diary-outcome-count loss"
          aria-label="Показать убыточные тикеры" aria-pressed={filter === "LOSS"}
          disabled={totals.loss === "0" && filter !== "LOSS"}
          onClick={() => toggle("LOSS")}>
          Убыток: {formatFinrezPnl(lossSigned)}
        </button>
      </div>
    </div>
  );
}

function FinrezView({ report, symbolFilter, onSelectTicker }: {
  report: FinrezResponse; symbolFilter: string; onSelectTicker: (symbol: string) => void;
}) {
  const tickerQuery = symbolFilter.trim().toUpperCase();
  const [resultFilter, setResultFilter] = useState<FinrezPnlFilter>("ALL");
  const matchesTicker = (ticker: FinrezTicker) => ticker.symbol.includes(tickerQuery);
  const visibleTickers = report.tickers.filter((ticker) => matchesTicker(ticker)
    && (resultFilter === "ALL" || (resultFilter === "PROFIT"
      ? verifiedPnlSign(ticker.pnl_usdt) > 0 : verifiedPnlSign(ticker.pnl_usdt) < 0)));
  return (
    <div className="diary-finrez" aria-label="Финансовый результат по тикерам">
      <FinrezMoneyBar report={report} filter={resultFilter} onFilter={setResultFilter} />
      <p className="diary-finrez-basis">
        {report.owner === "ROBOT" ? "Сделки робота" : "Ручные сделки"}
      </p>
      {report.attribution_coverage.status === "PARTIAL" ? (
        <CompactCoverage label="Не все сделки учтены">
          Исключено сделок: {report.attribution_coverage.excluded_unattributed_episode_count}
          {" "}({report.attribution_coverage.excluded_unattributed_execution_count} исполнений).
          {" "}Не подтверждено, кто ими управлял. Показанный PnL — только по проверенным сделкам.
        </CompactCoverage>
      ) : null}
      {visibleTickers.length === 0 ? (
        <p className="diary-state">
          {report.tickers.length > 0
            ? resultFilter !== "ALL"
              ? "Нет тикеров с выбранным результатом"
              : "По заданному тикеру результатов нет"
            : report.attribution_coverage.status === "PARTIAL"
              ? "Нет достоверно атрибутированных закрытых сделок этого типа за выбранный период"
              : report.period === "DAY"
                ? report.owner === "ROBOT"
                  ? "Сегодня с 00:00 МСК нет подтверждённых закрытых сделок Робота"
                  : "Сегодня с 00:00 МСК нет подтверждённых закрытых ручных сделок"
                : "Нет закрытых сделок этого типа за выбранный период"}
        </p>
      ) : (
        <div className="diary-finrez-list">
          {visibleTickers.map((ticker) => (
            <FinrezTickerRow key={ticker.symbol} ticker={ticker} onSelectTicker={onSelectTicker} />
          ))}
        </div>
      )}
      {report.manual_interventions.length > 0 ? (
        <section className="diary-finrez-interventions" aria-label="Ручные закрытия сделок робота">
          <h3>Робот · ручное вмешательство</h3>
          <p className="diary-finrez-basis">
            Результат сделок, открытых роботом и закрытых вручную, показан отдельно.
            В PnL полностью роботизированных сделок не включён.
          </p>
          <div className="diary-finrez-list">
            {report.manual_interventions.filter(matchesTicker).map((ticker) => (
            <FinrezTickerRow key={ticker.symbol} ticker={ticker} onSelectTicker={onSelectTicker} />
          ))}
          </div>
        </section>
      ) : null}
      {report.joint_management.length > 0 ? (
        <section className="diary-finrez-interventions" aria-label="Совместно управляемые сделки">
          <h3>Совместное управление · ROBOT + MANUAL</h3>
          <p className="diary-finrez-basis">
            Общий PnL позиции, увеличенной вручную после входа робота и закрытой роботом.
            Не входит в итоги ROBOT или MANUAL. Одинаковый результат показан в обоих разделах — не складывайте его дважды.
          </p>
          <div className="diary-finrez-list">
            {report.joint_management.filter(matchesTicker).map((ticker) => (
            <FinrezTickerRow key={ticker.symbol} ticker={ticker} onSelectTicker={onSelectTicker} />
          ))}
          </div>
        </section>
      ) : null}
    </div>
  );
}

export function DiaryOverlay({
  accountKey,
  onClose,
  initialSection = "TRADES",
  initialTradeEpisodeId = null,
  statisticsScope = null,
  accountMenu = null,
}: {
  accountKey: string;
  onClose: () => void;
  initialSection?: DiarySection;
  initialTradeEpisodeId?: string | null;
  statisticsScope?: DiaryStatisticsScope | null;
  accountMenu?: DiaryAccountMenuProps | null;
}) {
  const [section, setSection] = useState<DiarySection>(
    initialTradeEpisodeId === null ? initialSection : "TRADES",
  );
  const [trades, setTrades] = useState<DiaryTrade[]>([]);
  const [setups, setSetups] = useState<DiarySetup[]>([]);
  const [statistics, setStatistics] = useState<DiaryStatistics | null>(null);
  const [finrez, setFinrez] = useState<FinrezResponse | null>(null);
  const [finrezPeriod, setFinrezPeriod] = useState<FinrezPeriod>("DAY");
  const [finrezRange, setFinrezRange] = useState<FinrezDateRange | null>(null);
  const [calendarOpen, setCalendarOpen] = useState(false);
  const [dateDraft, setDateDraft] = useState<FinrezDateRange>({ from: "", to: "" });
  const today = moscowToday();
  const validDateDraft = /^\d{4}-\d{2}-\d{2}$/.test(dateDraft.from)
    && /^\d{4}-\d{2}-\d{2}$/.test(dateDraft.to)
    && dateDraft.from >= "1970-01-02" && dateDraft.to >= dateDraft.from && dateDraft.to <= today;
  const [finrezSymbolFilter, setFinrezSymbolFilter] = useState("");
  const [finrezPatternFilter, setFinrezPatternFilter] = useState("");
  const [finrezPnlFilter, setFinrezPnlFilter] = useState<FinrezPnlFilter>("ALL");
  const [finrezSideFilter, setFinrezSideFilter] = useState<FinrezSideFilter>("ALL");
  const [mirrorLevels, setMirrorLevels] = useState<MirrorLevelRow[]>([]);
  const [tradeFilter, setTradeFilter] = useState<DiaryFilter>("ALL");
  const [setupFilter, setSetupFilter] = useState<SetupFilter>("ALL");
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState(false);
  const [accountId, setAccountId] = useState("");
  const [accountMenuOpen, setAccountMenuOpen] = useState(false);
  const [selectedTradeId, setSelectedTradeId] = useState<string | null>(null);
  const [tradeFilmNotice, setTradeFilmNotice] = useState("");
  const [requestedTradeMissing, setRequestedTradeMissing] = useState(false);
  const initialTradeRequest = useRef<string | null>(initialTradeEpisodeId);
  const requestSequence = useRef(0);

  const refresh = useCallback(async () => {
    const token = ++requestSequence.current;
    const current = () => token === requestSequence.current;
    setLoading(true);
    setLoadError(false);
    if (section === "STATISTICS") setStatistics(null);
    if (section === "FINREZ" || section === "PATTERNS" || section === "DEALS") setFinrez(null);
    try {
      if (section === "FINREZ" || section === "PATTERNS" || section === "DEALS") {
        if (!statisticsScope) throw new Error("finrez scope required");
        const response = await fetch(marketApiRoutes.diaryTickerFinrez(
          statisticsScope.accountId, statisticsScope.owner, finrezPeriod,
          finrezPeriod === "CUSTOM" ? finrezRange ?? undefined : undefined,
        ));
        if (!response.ok) throw new Error("finrez report unavailable");
        const result = (await response.json()) as FinrezResponse;
        if (!current()) return;
        const seen = new Set<string>();
        if (!result.ok || result.account_id !== statisticsScope.accountId
          || result.owner !== statisticsScope.owner || result.period !== finrezPeriod
          || result.source !== "PAPER_EXECUTIONS_ATTRIBUTED"
          || result.pnl_basis !== "REALIZED_PRICE_MINUS_EXECUTION_FEES"
          || !Number.isSafeInteger(result.source_revision) || result.source_revision < 1
          || !Number.isSafeInteger(result.period_start_ms) || result.period_start_ms < 0
          || !Number.isSafeInteger(result.as_of_ms) || result.as_of_ms < result.period_start_ms
          || (finrezPeriod === "CUSTOM" && (!finrezRange
            || result.date_from !== finrezRange.from || result.date_to !== finrezRange.to
            || !Number.isSafeInteger(result.period_end_ms)
            || result.period_end_ms! < result.period_start_ms
            || result.period_end_ms! > result.as_of_ms || !validClosedEpisodes(result)))
          || (finrezPeriod !== "CUSTOM" && result.period_end_ms !== undefined)
          || !result.attribution_coverage
          || !["COMPLETE", "PARTIAL"].includes(result.attribution_coverage.status)
          || !Number.isSafeInteger(result.attribution_coverage.excluded_unattributed_episode_count)
          || result.attribution_coverage.excluded_unattributed_episode_count < 0
          || !Number.isSafeInteger(result.attribution_coverage.excluded_unattributed_execution_count)
          || result.attribution_coverage.excluded_unattributed_execution_count < 0
          || (result.attribution_coverage.status === "COMPLETE"
            && (result.attribution_coverage.excluded_unattributed_episode_count !== 0
              || result.attribution_coverage.excluded_unattributed_execution_count !== 0))
          || (result.attribution_coverage.status === "PARTIAL"
            && (result.attribution_coverage.excluded_unattributed_episode_count === 0
              || result.attribution_coverage.excluded_unattributed_execution_count === 0
              || result.attribution_coverage.excluded_unattributed_execution_count
                < result.attribution_coverage.excluded_unattributed_episode_count))
          || !Array.isArray(result.tickers) || result.tickers.some((row) => {
            if (typeof row.symbol !== "string" || !row.symbol || seen.has(row.symbol)
              || typeof row.pnl_usdt !== "string" || !row.pnl_usdt.trim()
              || !Number.isFinite(Number(row.pnl_usdt))
              || !Number.isSafeInteger(row.trade_count) || row.trade_count < 1) return true;
            seen.add(row.symbol);
            return false;
          })
          || !Array.isArray(result.manual_interventions)
          || (result.owner !== "ROBOT" && result.manual_interventions.length > 0)
          || result.manual_interventions.some((row, index) =>
            typeof row.symbol !== "string" || !row.symbol
            || result.manual_interventions.slice(0, index).some((item) => item.symbol === row.symbol)
            || typeof row.pnl_usdt !== "string" || !row.pnl_usdt.trim()
            || !Number.isFinite(Number(row.pnl_usdt))
            || !Number.isSafeInteger(row.trade_count) || row.trade_count < 1
          )
          || !Array.isArray(result.joint_management)
          || result.joint_management.some((row, index) =>
            typeof row.symbol !== "string" || !row.symbol
            || result.joint_management.slice(0, index).some((item) => item.symbol === row.symbol)
            || typeof row.pnl_usdt !== "string" || !row.pnl_usdt.trim()
            || !Number.isFinite(Number(row.pnl_usdt))
            || !Number.isSafeInteger(row.trade_count) || row.trade_count < 1
          ) || ((section === "DEALS" || section === "PATTERNS") && !validClosedEpisodes(result))) throw new Error("finrez scope/data mismatch");
        setRequestedTradeMissing(false);
        setFinrez(result);
        setAccountId(result.account_id);
      } else if (section === "TRADES") {
        const response = await fetch(marketApiRoutes.diaryTrades);
        if (!response.ok) throw new Error("diary request failed");
        const result = (await response.json()) as DiaryTradesResponse;
        if (!current()) return;
        if (!result.ok || !Array.isArray(result.trades)) throw new Error("diary response is invalid");
        if (statisticsScope && result.active_account_id !== statisticsScope.accountId) {
          throw new Error("diary account mismatch");
        }
        setTrades(result.trades);
        setAccountId(result.active_account_id);
        const requestedTradeId = initialTradeRequest.current;
        if (requestedTradeId !== null) {
          initialTradeRequest.current = null;
          const linkedTrade = result.trades.find((trade) => trade.trade_episode_id === requestedTradeId);
          setSelectedTradeId(linkedTrade?.trade_episode_id ?? null);
          setRequestedTradeMissing(linkedTrade === undefined);
        } else {
          setRequestedTradeMissing(false);
          setSelectedTradeId((value) => value && result.trades.some((trade) => trade.trade_episode_id === value) ? value : null);
        }
      } else if (section === "SETUPS") {
        const response = await fetch(marketApiRoutes.diarySetups);
        if (!response.ok) throw new Error("diary setups request failed");
        const result = (await response.json()) as DiarySetupsResponse;
        if (!current()) return;
        if (!result.ok || !Array.isArray(result.setups)) throw new Error("diary setups response is invalid");
        setRequestedTradeMissing(false);
        setSetups(result.setups);
      } else if (section === "MIRROR") {
        const response = await fetch(marketApiRoutes.scannerMirrorLevels);
        if (!response.ok) throw new Error("mirror levels request failed");
        const result = (await response.json()) as MirrorLevelsResponse;
        if (!current()) return;
        if (!result.ok || !Array.isArray(result.levels)) throw new Error("mirror levels response is invalid");
        setRequestedTradeMissing(false);
        setMirrorLevels(result.levels);
      } else {
        // No legacy global-statistics fallback: a missing account/owner is an
        // unavailable report, not permission to display unrelated PnL.
        if (!statisticsScope) throw new Error("diary scope required");
        const response = await fetch(marketApiRoutes.diaryScopedStatistics(
          statisticsScope.accountId, statisticsScope.owner,
        ));
        if (!response.ok) throw new Error("scoped statistics unavailable");
        const result = (await response.json()) as DiaryStatisticsResponse;
        if (!current()) return;
        if (!result.ok || result.account_id !== statisticsScope.accountId
          || result.owner !== statisticsScope.owner
          || !Number.isSafeInteger(result.source_revision) || result.source_revision < 1
          || !result.statistics) {
          throw new Error("diary statistics scope mismatch");
        }
        setRequestedTradeMissing(false);
        setStatistics(result.statistics);
        setAccountId(result.account_id);
      }
    } catch {
      if (current()) setLoadError(true);
    } finally {
      if (current()) setLoading(false);
    }
  }, [section, statisticsScope?.accountId, statisticsScope?.owner, finrezPeriod, finrezRange]);

  useEffect(() => {
    setStatistics(null);
    setFinrez(null);
    setTrades([]);
    setSelectedTradeId(null);
    setRequestedTradeMissing(false);
    setAccountId(statisticsScope?.accountId ?? "");
    void refresh();
    return () => { ++requestSequence.current; };
  }, [accountKey, refresh, statisticsScope?.accountId, statisticsScope?.owner]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        if (selectedTradeId !== null) setSelectedTradeId(null);
        else onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [onClose, selectedTradeId]);

  const visibleTrades = useMemo(() => trades.filter((trade) => matchesTradeFilter(trade, tradeFilter)), [tradeFilter, trades]);
  const visibleSetups = useMemo(() => setups.filter((setup) => setupFilter === "ALL" || setup.needs_attention), [setupFilter, setups]);
  const selectedTrade = useMemo(() => trades.find((trade) => trade.trade_episode_id === selectedTradeId) ?? null, [selectedTradeId, trades]);
  const finrezPatternOptions = useMemo(() => {
    const patterns = new Map<string, string>();
    for (const deal of finrez?.closed_episodes ?? []) {
      const pattern = finrez ? verifiedIndexedPattern(deal, finrez) : null;
      if (pattern) patterns.set(episodePatternKey(pattern), episodePatternLabel(pattern));
    }
    return [...patterns].sort((left, right) => left[1].localeCompare(right[1], "ru-RU"));
  }, [finrez]);

  return (
    <div className="diary-backdrop" role="presentation">
      <section className="diary-shell" role="dialog" aria-modal="true" aria-label="Статистика">
        <header className="diary-header">
          {accountMenu ? (
            <AccountMenu {...accountMenu} open={accountMenuOpen}
              onToggle={() => setAccountMenuOpen((open) => !open)} />
          ) : (
            <button className="diary-account-unavailable" type="button" disabled
              aria-label="Переключение счёта недоступно">
              Счёт: {statisticsScope?.accountId ?? accountId ?? "не выбран"}
            </button>
          )}
          <button aria-label="Закрыть статистику" onClick={onClose} type="button">×</button>
        </header>

        <div className="diary-context-heading">
          <p>{statisticsScope?.owner === "ROBOT" ? "Автопилот" : "Терминал"}</p>
          <h2>Статистика</h2>
        </div>

        <div className="diary-navigation">
          {(section === "FINREZ" || section === "PATTERNS" || section === "DEALS") ? (
            <nav className="diary-period-nav" aria-label="Период статистики">
              {([
                ["DAY", "День"], ["WEEK", "Неделя"],
                ["MONTH", "Месяц"], ["YEAR", "Год"], ["ALL", "Всё время"],
              ] as const).map(([period, label]) => (
                <button key={period} aria-pressed={finrezPeriod === period} type="button"
                  onClick={() => { setCalendarOpen(false); setFinrezPeriod(period); }}>{label}</button>
              ))}
              <button type="button" className="diary-calendar-button" aria-label="Выбрать период"
                title={finrezPeriod === "CUSTOM" && finrezRange
                  ? `${finrezRange.from} — ${finrezRange.to} (МСК)` : "Выбрать даты"}
                aria-pressed={finrezPeriod === "CUSTOM"} aria-expanded={calendarOpen}
                onClick={() => {
                  if (!calendarOpen) setDateDraft(finrezRange ?? { from: today, to: today });
                  setCalendarOpen(value => !value);
                }}>
                <svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.7">
                  <rect x="3" y="5" width="18" height="16" rx="2"/>
                  <path d="M7 3v4m10-4v4M3 10h18m-13 4h2m4 0h2m-8 3h2"/>
                </svg>
              </button>
            </nav>
          ) : null}
          {calendarOpen && (section === "FINREZ" || section === "PATTERNS" || section === "DEALS") && (
            <div className="diary-calendar-range" role="group" aria-label="Диапазон дат (МСК)">
              <label>От<input type="date" aria-label="Дата от" value={dateDraft.from}
                min="1970-01-02" max={dateDraft.to || today}
                onChange={event => setDateDraft(prior => ({ ...prior, from: event.target.value }))}/></label>
              <label>До<input type="date" aria-label="Дата до" value={dateDraft.to}
                min={dateDraft.from || "1970-01-02"} max={today}
                onChange={event => setDateDraft(prior => ({ ...prior, to: event.target.value }))}/></label>
              <button type="button" disabled={!validDateDraft} onClick={() => {
                if (!validDateDraft) return;
                setFinrezRange({ ...dateDraft });
                setFinrezPeriod("CUSTOM");
                setCalendarOpen(false);
              }}>Применить</button>
            </div>
          )}
          <nav className="diary-primary-nav" aria-label="Разделы статистики">
            <button aria-current={section === "FINREZ" || section === "STATISTICS" ? "page" : undefined} onClick={() => { setSelectedTradeId(null); setSection("FINREZ"); }} type="button">Финрез</button>
            <button aria-current={section === "PATTERNS" || section === "SETUPS" ? "page" : undefined} onClick={() => { setSelectedTradeId(null); setSection("PATTERNS"); }} type="button">Паттерны</button>
            <button aria-current={section === "DEALS" || section === "TRADES" ? "page" : undefined} onClick={() => { setSelectedTradeId(null); setSection("DEALS"); }} type="button">Сделки</button>
          </nav>
          {(section === "FINREZ" || section === "PATTERNS" || section === "DEALS") ? (
            <div className={`diary-ticker-search ${section === "DEALS" ? "diary-ticker-search-deals" : ""}`}>
              <input aria-label="Поиск по тикеру" type="search" placeholder="Поиск тикера"
                value={finrezSymbolFilter}
                onChange={(event) => setFinrezSymbolFilter(event.target.value.toUpperCase())} />
              {section === "DEALS" ? (
                <>
                  <select aria-label="Выбор паттерна" value={finrezPatternFilter}
                    onChange={(event) => setFinrezPatternFilter(event.target.value)}>
                    <option value="">Все паттерны</option>
                    {finrezPatternOptions.map(([key, label]) => (
                      <option key={key} value={key}>{label}</option>
                    ))}
                    <option value={NO_VERIFIED_PATTERN_FILTER}>Без подтверждённого паттерна</option>
                  </select>
                  <div className="diary-deal-filter-group diary-deal-side-filters" role="group" aria-label="Фильтр направления">
                    <button className="diary-deal-filter-button long" aria-pressed={finrezSideFilter === "LONG"}
                      type="button" onClick={() => setFinrezSideFilter((prior) => prior === "LONG" ? "ALL" : "LONG")}>
                      LONG
                    </button>
                    <button className="diary-deal-filter-button short" aria-pressed={finrezSideFilter === "SHORT"}
                      type="button" onClick={() => setFinrezSideFilter((prior) => prior === "SHORT" ? "ALL" : "SHORT")}>
                      SHORT
                    </button>
                  </div>
                </>
              ) : null}
            </div>
          ) : null}
          {!selectedTrade && (section === "TRADES" || section === "SETUPS") ? (
            <div className="diary-filter-bar" aria-label={section === "TRADES" ? "Фильтры сделок" : "Фильтры сетапов"}>
              {(section === "TRADES" ? tradeFilters : setupFilters).map((candidate) => {
                const pressed = section === "TRADES" ? tradeFilter === candidate.id : setupFilter === candidate.id;
                return (
                  <button aria-pressed={pressed} key={candidate.id}
                    onClick={() => section === "TRADES" ? setTradeFilter(candidate.id as DiaryFilter) : setSetupFilter(candidate.id as SetupFilter)}
                    type="button">{candidate.label}</button>
                );
              })}
            </div>
          ) : null}
        </div>

        <div className="diary-content">
          {loading ? <p className="diary-state">Загрузка...</p> : null}
          {!loading && loadError ? (
            <div className="diary-state">
              <p>Не удалось загрузить статистику выбранного счёта</p>
              <button onClick={() => void refresh()} type="button">Повторить</button>
            </div>
          ) : null}

          {!loading && !loadError && !selectedTrade && section === "FINREZ" && finrez ? <FinrezView report={finrez}
            symbolFilter={finrezSymbolFilter} onSelectTicker={(symbol) => {
              setFinrezSymbolFilter(symbol);
              setFinrezPatternFilter("");
              setFinrezPnlFilter("ALL");
              setFinrezSideFilter("ALL");
              setSection("DEALS");
            }} /> : null}
          {!loading && !loadError && !selectedTrade && section === "PATTERNS" && finrez ? (
            <PatternsView report={finrez} symbolFilter={finrezSymbolFilter}
              onSelectPattern={(pattern, result) => {
                setFinrezPatternFilter(pattern);
                setFinrezPnlFilter(result);
                setFinrezSideFilter("ALL");
                setSection("DEALS");
              }} />
          ) : null}
          {!loading && !loadError && !selectedTrade && section === "DEALS" && finrez ? (
            <ClosedDealsView key={`${finrez.account_id}:${finrez.owner}:${finrez.period}:${finrez.source_revision}:${finrezSymbolFilter}:${finrezPatternFilter}`}
              report={finrez} symbolFilter={finrezSymbolFilter} patternFilter={finrezPatternFilter}
              pnlFilter={finrezPnlFilter} sideFilter={finrezSideFilter}
              onPnlFilterChange={setFinrezPnlFilter}
              onClearSymbolFilter={() => setFinrezSymbolFilter("")} />
          ) : null}
          {!loading && !loadError && selectedTrade ? <TradeDetailsView trade={selectedTrade} onBack={() => { setRequestedTradeMissing(false); setSelectedTradeId(null); }} /> : null}
          {!loading && !loadError && requestedTradeMissing && section === "TRADES" ? <p className="diary-state">Сделка недоступна в текущем дневнике</p> : null}
          {!loading && !loadError && !requestedTradeMissing && !selectedTrade && section === "TRADES" && visibleTrades.length === 0 ? <p className="diary-state">Нет сделок в этом фильтре</p> : null}
          {!loading && !loadError && !selectedTrade && section === "SETUPS" && visibleSetups.length === 0 ? <p className="diary-state">Нет сетапов в этом фильтре</p> : null}

          {tradeFilmNotice && section === "TRADES" && !selectedTrade
            ? <p className="diary-finrez-coverage" role="status">{tradeFilmNotice}</p> : null}

          {!loading && !loadError && !requestedTradeMissing && !selectedTrade && section === "TRADES" && visibleTrades.length > 0 ? (
            <div className="diary-trades-list">
              {visibleTrades.map((trade) => (
                <div className={`diary-trade-entry ${trade.side.toLowerCase()}`} key={trade.trade_episode_id}>
                <button className={`diary-trade-row ${trade.side.toLowerCase()}`} onClick={() => setSelectedTradeId(trade.trade_episode_id)} type="button">
                  <div className="diary-trade-heading">
                    <strong>{trade.symbol}</strong>
                    <span className="diary-trade-side">{sideLabel(trade.side)}</span>
                    <span>{trade.environment}</span>
                    <span className={trade.needs_attention ? "attention" : ""}>{readinessLabel(trade)}</span>
                  </div>
                  <div className="diary-trade-times">
                    <span>{formatDate(trade.opened_at_ms)}</span>
                    <span>→</span>
                    <span>{trade.closed_at_ms === null ? "Открыта" : formatDate(trade.closed_at_ms)}</span>
                    <span>{formatDuration(trade.holding_duration_ms)}</span>
                  </div>
                  <div className="diary-trade-metrics">
                    <span>Вход {trade.average_entry || "—"}</span>
                    <span>{trade.closed_at_ms === null ? `Открыто ${trade.open_quantity}` : `Выход ${trade.exit_price ?? "—"}`}</span>
                    <span className={trade.pnl !== null && Number(trade.pnl) > 0 ? "profit" : trade.pnl !== null && Number(trade.pnl) < 0 ? "loss" : ""} title={trade.pnl ?? undefined}>PnL {displayTradePnl(trade.pnl)}</span>
                  </div>
                  {trade.controller_origin ? <small>Источник: {trade.controller_origin}</small> : null}
                </button>
                <TradeActionButtons onDetails={() => setSelectedTradeId(trade.trade_episode_id)}
                  onReplay={trade.environment === "PAPER" && /^te_[0-9a-f]{24}$/.test(trade.trade_episode_id)
                    ? () => requestSimulatorLocator(trade.trade_episode_id, setTradeFilmNotice) : undefined} />
                </div>
              ))}
            </div>
          ) : null}

          {!loading && !loadError && !selectedTrade && section === "SETUPS" && visibleSetups.length > 0 ? <SetupList setups={visibleSetups} /> : null}
          {!loading && !loadError && !selectedTrade && section === "STATISTICS" && statistics ? <StatisticsView statistics={statistics} /> : null}
          {!loading && !loadError && !selectedTrade && section === "MIRROR" && mirrorLevels.length === 0 ? <p className="diary-state">Нет MIRROR-уровней с пробоем</p> : null}
          {!loading && !loadError && !selectedTrade && section === "MIRROR" && mirrorLevels.length > 0 ? <MirrorList levels={mirrorLevels} /> : null}
        </div>
      </section>
    </div>
  );
}
