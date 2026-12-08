/** Immutable PAPER execution evidence imported by the owner from Statistics.
 * NEVER turn these facts into SIMULATION events, fills, Robot decisions or PnL.
 * This is a strict local display-only adapter. Uploaded JSON is not signed.
 */
import type { ReplayCandle, ReplayDocument } from "./replayModel";
import type { RobotTradeMarker } from "../chart/robotTradeMarkers";
import { isReplayUsdtSymbol } from "./runSetup";
import { DEFAULT_DRAWING_STYLE, fibonacciPrices, type DrawingObject } from "../chart/drawingModel";
import { timeToDrawingLogical } from "./replayDrawingCoordinates";
import { projectArchivedBoundary } from "../chart/archivedBoundaryDrawings";
import { nativeBoundaryAnchorCount } from "../chart/nativeBoundaryKinds";

export type RobotExitAction = "WEDGE_PARTIAL" | "CATAPULT_FULL" | "CATAPULT_REMAINDER";

export type PaperAllocation = {
  execution_id: string;
  order_id: string;
  order_side: "Buy" | "Sell";
  execution_price: string;
  allocated_quantity: string;
  allocated_fee: string;
  occurred_at_ms: number;
  allocation_role: "OPEN" | "REVERSAL_OPEN" | "INCREASE" | "REDUCE" | "CLOSE";
  controller: "ROBOT" | "MANUAL";
  robot_exit_action?: RobotExitAction;
  robot_partial_reason?: "PLUS_TWO_R" | "IMPULSE_FADE";
};

export type D2DecisionObservation = {
  decision_event_id: string;
  kind: "STRATEGY" | "RISK" | "SETUP_OUTCOME";
  previous_state: string | null;
  next_state: string;
  reason_code: string;
  controller: "ROBOT" | "MANUAL" | "EXTERNAL" | "NONE";
  origin: "ROBOT" | "TERMINAL_MANUAL" | "EXTERNAL";
  occurred_at_ms: number;
};
export type OriginalBoundary = {
  boundary_id: string;
  kind: "ray" | "segment" | "horizontal" | "horizontal-ray" | "fibonacci";
  anchors: { bar_open_time_ms: number; price: number }[];
};
export type PaperOriginalGeometry = {
  signal_id: string;
  sent_at_ms: number;
  sha256: string;
  boundaries: OriginalBoundary[];
};

export type PaperD2Context =
  | {
    status: "EXACT_D2_LINK";
    geometry_status: "NOT_EXPORTED" | "ORIGINAL_ARCHIVE_HASH_VERIFIED";
    original_geometry?: PaperOriginalGeometry;
    decision_scope: "D2_OBSERVATIONS_NOT_ROBOT_RUNTIME_LOG";
    setup: {
      setup_instance_id: string; setup_id: string; symbol: string;
      direction: "LONG" | "SHORT"; timeframe: string; pattern: string;
      strategy_version: string; entry_mode: string;
      origin: "ROBOT" | "TERMINAL_MANUAL"; created_at_ms: number;
      has_feature_snapshot_ref: boolean;
    };
    decisions: D2DecisionObservation[];
  }
  | {
    status: "D2_STORE_ABSENT" | "EVIDENCE_UNAVAILABLE" |
      "NO_EXACT_EPISODE_LINK" | "CONFLICTING_D2_LINK" |
      "INCOMPLETE_D2_DECISIONS";
    geometry_status: "NOT_EXPORTED";
    decision_scope: "D2_OBSERVATIONS_NOT_ROBOT_RUNTIME_LOG";
  };

export type PaperCandidateGeometry = {
  pattern: string;
  timeframe: string;
  original_timeframe?: string;
  signal_time_ms: number;
  geometry: PaperOriginalGeometry;
};

export type PaperBoxPlanGeometry = {
  source_candidate_id: string;
  robot_candidate_id: string;
  source_snapshot_sha256: string;
  decision_time_ms: number;
  a_time_ms: number;
  b_time_ms: number;
  anchors: { a_price: string; b_price: string };
  fibonacci: { f1: string; f1618: string; f2618: string };
  limit_prices: string[];
  original_geometry?: PaperOriginalGeometry;
};

export type GeometryRevisionObservation = {
  revision: number;
  event_time_ms: number;
  source_trade_id: string;
  reason: "CONTROL_CONTACT" | "OUTER_ENVELOPE";
  previous_extreme: string;
  trigger_price: string;
  previous_boundary: OriginalBoundary;
  current_boundary: OriginalBoundary;
};

export type PaperCampaignContext = {
  campaign_id: string;
  candidate_id: string;
  attempt_index: number;
  signal_time_ms: number;
  signal_pattern: string;
  signal_timeframe: string;
  exit_reason: "STOP" | "TAKE";
  exit_execution_id: string;
  exit_trigger_price?: string;
  recorded_attempts: number;
  campaign_terminal_state: "PROVEN" | "UNPROVEN";
};

export type PaperBreakevenStop = {
  action_id: string;
  partial_execution_id: string;
  occurred_at_ms: number;
  previous_stop: string;
  stop_price: string;
};

export type PaperSufficientStop = {
  kind: "NO_CHANGE";
  partial_execution_id: string;
  occurred_at_ms: number;
  stop_price: string;
};

export type PaperEpisodeFacts = {
  schema: "BYBITSCANNER_CLOSED_EPISODE_FACTS_V1";
  namespace: "PAPER_READ_ONLY";
  account_id: "paper";
  owner: "ROBOT" | "MANUAL";
  cohort: "ROBOT" | "MANUAL" | "ROBOT_MANUAL_CLOSE" | "JOINT_MANAGEMENT";
  source_revision: number;
  trade_episode_id: string;
  symbol: string;
  side: "LONG" | "SHORT";
  opened_at_ms: number;
  closed_at_ms: number;
  realized_price_pnl_usdt: string;
  known_execution_fees_usdt: string;
  pnl_usdt: string;
  execution_allocations: PaperAllocation[];
  setup_context?: PaperD2Context;
  candidate_geometry?: PaperCandidateGeometry;
  box_plan_geometry?: PaperBoxPlanGeometry;
  geometry_revisions?: GeometryRevisionObservation[];
  campaign_context?: PaperCampaignContext;
  robot_breakeven_stop?: PaperBreakevenStop;
  robot_breakeven_stop_unchanged?: PaperSufficientStop;
};

/** Keep the proven partial → STOP amendment → terminal close order when
 * exchange timestamps tie. Other rows keep their original sorted slots. */
export function orderPaperTimeline<T extends { id: string; timeMs: number; executionId?: string }>(
  rows: T[], facts: Pick<PaperEpisodeFacts, "robot_breakeven_stop" | "robot_breakeven_stop_unchanged" | "closed_at_ms" | "execution_allocations">,
): T[] {
  const ordered = [...rows].sort((a, b) => a.timeMs - b.timeMs || a.id.localeCompare(b.id));
  const stop = facts.robot_breakeven_stop ?? facts.robot_breakeven_stop_unchanged;
  if (!stop || stop.occurred_at_ms !== facts.closed_at_ms) return ordered;
  const stopId = "action_id" in stop ? "stop:" + stop.action_id
    : "stop:unchanged:" + stop.partial_execution_id;
  if (!ordered.some(row => row.id === stopId && row.timeMs === stop.occurred_at_ms) ||
      !ordered.some(row => row.executionId === stop.partial_execution_id && row.timeMs <= stop.occurred_at_ms))
    return ordered;
  const closeIds = new Set(facts.execution_allocations
    .filter(row => row.allocation_role === "CLOSE" && row.occurred_at_ms === stop.occurred_at_ms)
    .map(row => row.execution_id));
  const rank = (row: T): number => {
    if (row.timeMs !== stop.occurred_at_ms) return -1;
    if (row.executionId === stop.partial_execution_id) return 0;
    if (row.id === stopId) return 1;
    if (row.executionId !== undefined && closeIds.has(row.executionId)) return 2;
    return -1;
  };
  const linked = ordered.filter(row => rank(row) >= 0).sort((a, b) => rank(a) - rank(b));
  let next = 0;
  return ordered.map(row => rank(row) >= 0 ? linked[next++] : row);
}

export type PaperMarker = {
  time_ms: number;
  candle_start_ms: number;
  price: number;
  order_side: "Buy" | "Sell";
  execution_id: string;
};
export type PaperOverlay =
  | { status: "WAIT_MARKET"; reason: string; markers: [] }
  | { status: "MATCHED"; reason: ""; markers: PaperMarker[] };

function object(value: unknown): Record<string, unknown> {
  if (value === null || typeof value !== "object" || Array.isArray(value))
    throw new Error("Неверный JSON фактов PAPER");
  return value as Record<string, unknown>;
}
function decimal(value: unknown, label: string, positive = false): string {
  if (typeof value !== "string" || value.length > 100 ||
      !/^[+-]?(?:(?:[0-9]+(?:\.[0-9]*)?)|(?:\.[0-9]+))(?:[eE][+-]?[0-9]+)?$/.test(value)
      || !Number.isFinite(Number(value)) || (positive && Number(value) <= 0))
    throw new Error("Некорректное числовое поле: " + label);
  return value; // Never round actual exchange prices, quantities or fees.
}
function time(value: unknown, label: string): number {
  if (!Number.isSafeInteger(value) || (value as number) < 0)
    throw new Error("Некорректное время: " + label);
  return value as number;
}
function id(value: unknown, label: string): string {
  if (typeof value !== "string" || value.length > 300 || !value.trim())
    throw new Error("Неизвестный идентификатор: " + label);
  return value;
}

const D2_REASON = "D2_OBSERVATIONS_NOT_ROBOT_RUNTIME_LOG";
const D2_UNPROVEN = new Set([
  "D2_STORE_ABSENT", "EVIDENCE_UNAVAILABLE", "NO_EXACT_EPISODE_LINK",
  "CONFLICTING_D2_LINK", "INCOMPLETE_D2_DECISIONS",
]);

function d2Text(value: unknown, label: string): string {
  const raw = id(value, label);
  if (raw.length > 256) throw new Error("Слишком длинное поле D2: " + label);
  return raw;
}

function parseOriginalGeometry(
  raw: unknown, setup: { setup_id: string; symbol: string; timeframe: string },
  openedAt: number, linkageBasis = "D2_SETUP_ID_EQUALS_ARCHIVED_CANDIDATE_ID",
): PaperOriginalGeometry {
  const record = object(raw);
  if (record.schema !== "BYBITSCANNER_ARCHIVED_SIGNAL_GEOMETRY_V1"
      || record.source !== "ORIGINAL_TELEGRAM_SIGNAL_ARCHIVE"
      || record.linkage_basis !== linkageBasis
      || record.integrity !== "LOCAL_ARCHIVE_HASH_ONLY_NOT_CRYPTOGRAPHIC_PROOF"
      || record.signal_id !== setup.setup_id
      || typeof record.sha256 !== "string" || !/^[a-f0-9]{64}$/.test(record.sha256))
    throw new Error("Архивная геометрия не соответствует доказанному сигналу");
  const sentAt = time(record.sent_at_ms, "source sent");
  if (sentAt > openedAt) throw new Error("Исходный сигнал появился после исполнения");
  const snapshot = object(record.snapshot);
  if (snapshot.schema_version !== 1 || snapshot.signal_id !== setup.setup_id
      || snapshot.symbol !== setup.symbol || String(snapshot.timeframe) !== setup.timeframe
      || !Array.isArray(snapshot.bars) || snapshot.bars.length < 2
      || snapshot.bars.length > 2000 || !Array.isArray(snapshot.boundaries)
      || !snapshot.boundaries.length || snapshot.boundaries.length > 16)
    throw new Error("Невалидная идентичность исходного окна геометрии");
  const barTimes = new Set<number>();
  let previous = -1;
  for (const rawBar of snapshot.bars) {
    const bar = object(rawBar);
    const stamp = time(bar.open_time_ms, "source candle");
    const vals = [bar.open, bar.high, bar.low, bar.close];
    if (stamp <= previous || stamp > sentAt ||
        vals.some(v => typeof v !== "number" || !Number.isFinite(v) || v <= 0) ||
        (bar.high as number) < (bar.low as number) ||
        (bar.open as number) < (bar.low as number) ||
        (bar.open as number) > (bar.high as number) ||
        (bar.close as number) < (bar.low as number) ||
        (bar.close as number) > (bar.high as number))
      throw new Error("Повреждённые свечи архивного оригинала");
    previous = stamp;
    barTimes.add(stamp);
  }
  const ids = new Set<string>();
  const boundaries: OriginalBoundary[] = [];
  for (const rawLine of snapshot.boundaries) {
    const line = object(rawLine);
    const boundaryId = id(line.boundary_id, "boundary_id");
    const need = nativeBoundaryAnchorCount(line.kind);
    if (boundaryId.length > 128 || ids.has(boundaryId) || !need ||
        !Array.isArray(line.anchors) || line.anchors.length !== need)
      throw new Error("Неизвестная граница архивного оригинала");
    ids.add(boundaryId);
    let prev = -1;
    const anchors = line.anchors.map((rawAnchor: unknown) => {
      const a = object(rawAnchor);
      const at = time(a.bar_open_time_ms, "boundary anchor");
      if (!barTimes.has(at) || at <= prev || typeof a.price !== "number" ||
          !Number.isFinite(a.price) || a.price <= 0)
        throw new Error("Граница не подтверждена исходной свечой");
      prev = at;
      return { bar_open_time_ms: at, price: a.price };
    });
    boundaries.push({
      boundary_id: boundaryId,
      kind: line.kind as OriginalBoundary["kind"],
      anchors,
    });
  }
  return {
    signal_id: setup.setup_id, sent_at_ms: sentAt,
    sha256: record.sha256, boundaries,
  };
}

function parseD2Context(
  source: unknown, symbol: string, side: "LONG" | "SHORT",
  openingController: "ROBOT" | "MANUAL", openedAt: number,
): PaperD2Context {
  const row = object(source);
  if (row.source !== "TRADING_DIARY_D2"
      || !["NOT_EXPORTED", "ORIGINAL_ARCHIVE_HASH_VERIFIED"].includes(row.geometry_status as string)
      || row.decision_scope !== D2_REASON)
    throw new Error("Неизвестное происхождение D2-связи");
  if (D2_UNPROVEN.has(row.status as string)) {
    if (row.setup !== undefined || row.decisions !== undefined ||
        row.original_geometry !== undefined || row.geometry_status !== "NOT_EXPORTED")
      throw new Error("Недоказанная D2-связь содержит вымышленные события");
    return {
      status: row.status as Exclude<PaperD2Context["status"], "EXACT_D2_LINK">,
      geometry_status: "NOT_EXPORTED", decision_scope: D2_REASON,
    };
  }
  if (row.status !== "EXACT_D2_LINK" ||
      row.consistency !== "INDEPENDENT_READ_SNAPSHOT_NOT_ATOMIC_WITH_PAPER")
    throw new Error("Неизвестная согласованность D2-снимка");
  const setup = object(row.setup);
  const expectedOrigin: "ROBOT" | "TERMINAL_MANUAL" =
    openingController === "ROBOT" ? "ROBOT" : "TERMINAL_MANUAL";
  if (setup.symbol !== symbol || setup.direction !== side ||
      setup.origin !== expectedOrigin || typeof setup.has_feature_snapshot_ref !== "boolean"
      || !Array.isArray(row.decisions) || row.decisions.length < 2 ||
      row.decisions.length > 1000)
    throw new Error("D2 setup не соответствует фактической сделке");
  time(setup.created_at_ms, "setup.created_at_ms");
  time(row.linked_at_ms, "linked_at_ms");
  const details = {
    setup_instance_id: d2Text(setup.setup_instance_id, "setup_instance_id"),
    setup_id: d2Text(setup.setup_id, "setup_id"),
    symbol, direction: side,
    timeframe: d2Text(setup.timeframe, "timeframe"),
    pattern: d2Text(setup.pattern, "pattern"),
    strategy_version: d2Text(setup.strategy_version, "strategy_version"),
    entry_mode: d2Text(setup.entry_mode, "entry_mode"),
    origin: expectedOrigin,
    created_at_ms: setup.created_at_ms as number,
    has_feature_snapshot_ref: setup.has_feature_snapshot_ref as boolean,
  };
  d2Text(row.order_plan_id, "order_plan_id");
  const events: D2DecisionObservation[] = [];
  let lastTime = -1;
  let lastId = "";
  const unique = new Set<string>();
  for (const raw of row.decisions) {
    const e = object(raw);
    const decisionId = d2Text(e.decision_event_id, "decision_event_id");
    const stamp = time(e.occurred_at_ms, "decision.occurred_at_ms");
    if (!["STRATEGY", "RISK", "SETUP_OUTCOME"].includes(e.kind as string) ||
        !["ROBOT", "MANUAL", "NONE", "EXTERNAL"].includes(e.controller as string) ||
        !["ROBOT", "TERMINAL_MANUAL", "EXTERNAL"].includes(e.origin as string) ||
        (e.previous_state !== null && typeof e.previous_state !== "string") ||
        stamp < details.created_at_ms || stamp < lastTime ||
        (stamp === lastTime && decisionId <= lastId) || unique.has(decisionId))
      throw new Error("Недостоверная хронология решений D2");
    unique.add(decisionId); lastTime = stamp; lastId = decisionId;
    events.push({
      decision_event_id: decisionId,
      kind: e.kind as D2DecisionObservation["kind"],
      previous_state: e.previous_state === null ? null : d2Text(e.previous_state, "previous_state"),
      next_state: d2Text(e.next_state, "next_state"),
      reason_code: d2Text(e.reason_code, "reason_code"),
      controller: e.controller as D2DecisionObservation["controller"],
      origin: e.origin as D2DecisionObservation["origin"],
      occurred_at_ms: stamp,
    });
  }
  if (!events.some(e => e.kind === "STRATEGY") ||
      !events.some(e => e.kind === "RISK"))
    throw new Error("Отсутствуют доказанные решения стратегии и риска");
  if (row.geometry_status === "NOT_EXPORTED" && row.original_geometry !== undefined)
    throw new Error("Недоказанная архивная геометрия");
  const original = row.geometry_status === "ORIGINAL_ARCHIVE_HASH_VERIFIED"
    ? parseOriginalGeometry(row.original_geometry, details, openedAt) : undefined;
  return {
    status: "EXACT_D2_LINK",
    geometry_status: original ? "ORIGINAL_ARCHIVE_HASH_VERIFIED" : "NOT_EXPORTED",
    ...(original ? { original_geometry: original } : {}),
    decision_scope: D2_REASON, setup: details, decisions: events,
  };
}

function parseCandidateGeometry(
  source: unknown, facts: Record<string, unknown>, opened: number,
  d2: PaperD2Context | undefined, mirrorOriginal = false,
): PaperCandidateGeometry {
  const record = object(source);
  const proof = object(record.verified_signal);
  if (facts.owner !== "ROBOT" || facts.cohort !== "ROBOT" ||
      !d2 || !["D2_STORE_ABSENT", "NO_EXACT_EPISODE_LINK"].includes(d2.status) ||
      proof.status !== "PROVEN" || proof.trade_episode_id !== facts.trade_episode_id ||
      proof.source_revision !== facts.source_revision ||
      proof.provenance !== "DURABLE_ROBOT_TRADE_METADATA_NOT_ORIGINAL_GEOMETRY" ||
      !["EXACT_WEDGE_CANDIDATE_ENTRY_ORDER_EXECUTION_EPISODE",
        "EXACT_ROBOT_CANDIDATE_ENTRY_ORDER_EXECUTION_EPISODE"].includes(proof.evidence_scope as string))
    throw new Error("Архив не связан с точной сделкой Робота");
  const candidate = d2Text(proof.candidate_id, "candidate_id");
  const pattern = d2Text(proof.pattern, "pattern");
  const timeframe = d2Text(proof.source_timeframe, "source_timeframe");
  const signalTime = time(record.signal_time_ms, "signal_time_ms");
  if (mirrorOriginal) {
    const lineage = object(record.mirror_lineage);
    const archive = object(record.geometry);
    const frozen = object(archive.snapshot);
    const origin = object(frozen.mirror_origin);
    const levelId = d2Text(lineage.level_id, "mirror level");
    const levelTf = d2Text(lineage.level_timeframe, "mirror level timeframe");
    const entryTf = d2Text(lineage.entry_timeframe, "mirror entry timeframe");
    const durations: Record<string, number> = {"1": 60_000, "5": 300_000,
      "15": 900_000, "60": 3_600_000, "240": 14_400_000};
    const confirmationOpen = time(lineage.confirmation_open_ms, "mirror confirmation open");
    const confirmationClose = time(lineage.confirmation_close_ms, "mirror confirmation close");
    const archiveId = d2Text(archive.signal_id, "mirror archive id");
    if (pattern !== "MIRROR" ||
        proof.evidence_scope !== "EXACT_ROBOT_CANDIDATE_ENTRY_ORDER_EXECUTION_EPISODE" ||
        !/^[a-f0-9]{64}$/.test(String(lineage.candidate_snapshot_sha256)) ||
        !/^lvl-[a-f0-9]{24}$/.test(levelId) ||
        !/^mirror-origin:[a-f0-9]{24}$/.test(archiveId) || archiveId === candidate ||
        !Object.hasOwn(durations, levelTf) || !Object.hasOwn(durations, entryTf) ||
        ![entryTf, entryTf + "m"].includes(timeframe) ||
        signalTime <= 0 || signalTime > confirmationOpen ||
        confirmationClose - confirmationOpen !== durations[entryTf] ||
        confirmationClose > opened ||
        origin.level_id !== levelId || origin.retest_confirmed !== false ||
        !["swing_zone", "pattern_boundary"].includes(String(origin.source)) ||
        (origin.source === "swing_zone" ? origin.pattern !== null :
          typeof origin.pattern !== "string" || !origin.pattern))
      throw new Error("Не доказана связь оригинального уровня MIRROR со сделкой");
    const geometry = parseOriginalGeometry(record.geometry, {
      setup_id: archiveId, symbol: facts.symbol as string, timeframe: levelTf,
    }, opened, "EXACT_MIRROR_FROZEN_ENTRY_BREAKOUT_ARCHIVE");
    const bars = frozen.bars as unknown[];
    const boundary = geometry.boundaries.find(b => b.boundary_id === levelId);
    if (signalTime > geometry.sent_at_ms ||
        time(object(bars[bars.length - 1]).open_time_ms, "mirror breakout candle") +
          durations[levelTf] !== signalTime ||
        !boundary || !["ray", "horizontal-ray"].includes(boundary.kind) ||
        (origin.source === "swing_zone" && boundary.kind !== "horizontal-ray"))
      throw new Error("Неверная геометрия исходного уровня MIRROR");
    return { pattern, timeframe, original_timeframe: levelTf,
      signal_time_ms: signalTime, geometry };
  }
  const geometry = parseOriginalGeometry(record.geometry, {
    setup_id: candidate, symbol: facts.symbol as string, timeframe,
  }, opened, "EXACT_ROBOT_CANDIDATE_ENTRY_ORDER_EXECUTION_EPISODE");
  if (signalTime > geometry.sent_at_ms)
    throw new Error("Время сигнала противоречит исходному архиву");
  return { pattern, timeframe, signal_time_ms: signalTime, geometry };
}

export function parseGeometryRevisions(
  raw: unknown, original: PaperOriginalGeometry | undefined, side: unknown, closed: number,
): GeometryRevisionObservation[] {
  const payload = object(raw);
  if (!original || payload.schema !== "BYBITSCANNER_WEDGE_GEOMETRY_REVISIONS_V1" ||
      payload.source !== "ROBOT_OBSERVED_PUBLIC_TRADES" ||
      payload.coverage !== "LOCAL_OBSERVATION_NOT_COMPLETE_EXCHANGE_TAPE" ||
      payload.candidate_id !== original.signal_id || payload.source_geometry_sha256 !== original.sha256 ||
      !Array.isArray(payload.events) || !payload.events.length || payload.events.length > 2000)
    throw new Error("Не подтверждена история перестроений");
  const strict = side === "LONG" ? "upper" : "lower";
  let previous = original.boundaries.find(b => b.boundary_id === strict && b.kind === "ray");
  let lastTime = original.sent_at_ms;
  const ids = new Set<string>();
  const equal = (a: OriginalBoundary, b: OriginalBoundary) =>
    a.anchors.every((v, i) => v.bar_open_time_ms === b.anchors[i]?.bar_open_time_ms &&
                              v.price === b.anchors[i]?.price);
  function boundary(raw: unknown, at: number): OriginalBoundary {
    const b = object(raw);
    if (b.boundary_id !== strict || b.kind !== "ray" ||
        !Array.isArray(b.anchors) || b.anchors.length !== 2)
      throw new Error("Некорректная строгая граница");
    const anchors = b.anchors.map((v: unknown) => {
      const a = object(v), stamp = time(a.bar_open_time_ms, "revision anchor");
      if (stamp >= at || typeof a.price !== "number" || !Number.isFinite(a.price) || a.price <= 0)
        throw new Error("Недопустимая точка перестроения");
      return { bar_open_time_ms: stamp, price: a.price };
    });
    if (anchors[0].bar_open_time_ms >= anchors[1].bar_open_time_ms ||
        (side === "LONG" ? anchors[0].price <= anchors[1].price : anchors[0].price >= anchors[1].price))
      throw new Error("Нарушено направление строгой границы");
    return { boundary_id: strict, kind: "ray", anchors };
  }
  return payload.events.map((rawEvent: unknown, i: number) => {
    const e = object(rawEvent);
    const at = time(e.event_time_ms, "revision timestamp");
    const tradeId = id(e.source_trade_id, "revision trade");
    const prior = decimal(e.previous_extreme, "previous extreme", true);
    const price = decimal(e.trigger_price, "trigger", true);
    const old = boundary(e.previous_boundary, at), current = boundary(e.current_boundary, at);
    if (!previous || e.revision !== i+1 || e.event !== "Паттерн перестроен" ||
        e.candidate_id !== original.signal_id || e.source_geometry_sha256 !== original.sha256 ||
        e.family !== (side === "LONG" ? "falling" : "rising") ||
        at < lastTime || at > closed || ids.has(tradeId) || !equal(old, previous) || equal(old,current) ||
        old.anchors[0].bar_open_time_ms !== current.anchors[0].bar_open_time_ms ||
        old.anchors[0].price !== current.anchors[0].price ||
        (e.reason !== "CONTROL_CONTACT" && e.reason !== "OUTER_ENVELOPE") ||
        (side === "LONG" ? Number(price) >= Number(prior) : Number(price) <= Number(prior)))
      throw new Error("Нарушена история перестроений");
    previous = current; lastTime = at; ids.add(tradeId);
    return { revision: i+1, event_time_ms: at, source_trade_id: tradeId,
      reason: e.reason, previous_extreme: prior, trigger_price: price,
      previous_boundary: old, current_boundary: current };
  });
}

export function visibleGeometryRevisions(facts: PaperEpisodeFacts | null, at: number | null) {
  return at === null ? [] : (facts?.geometry_revisions ?? []).filter(e => e.event_time_ms <= at);
}

function parseBoxPlanGeometry(raw: unknown, facts: Record<string, unknown>, opened: number,
  d2: PaperD2Context | undefined): PaperBoxPlanGeometry {
  const row = object(raw);
  if (row.schema !== "BYBITSCANNER_FROZEN_BOX_PLAN_GEOMETRY_V1" ||
      row.source !== "VERIFIED_DURABLE_BOX_PLAN_NOT_ORIGINAL_ARCHIVE" ||
      facts.owner !== "ROBOT" || facts.cohort !== "ROBOT" ||
      !d2 || !["D2_STORE_ABSENT", "NO_EXACT_EPISODE_LINK"].includes(d2.status) ||
      row.trade_episode_id !== facts.trade_episode_id || row.source_revision !== facts.source_revision ||
      row.symbol !== facts.symbol || row.side !== facts.side ||
      !["1", "5"].includes(row.timeframe as string) ||
      typeof row.source_candidate_id !== "string" || !/^box-plan-[a-f0-9]{64}$/.test(row.source_candidate_id) ||
      row.robot_candidate_id !== row.source_candidate_id.replace(/^box-plan-/, "box-robot-") ||
      typeof row.source_snapshot_sha256 !== "string" || !/^[a-f0-9]{64}$/.test(row.source_snapshot_sha256))
    throw new Error("Неподтверждённый план Box");
  const a = time(row.a_time_ms, "A"), b = time(row.b_time_ms, "B");
  const decision = time(row.decision_time_ms, "decision_time_ms");
  if (!(a < b && b <= decision && decision <= opened)) throw new Error("Хронология Box");
  const anchors = object(row.anchors), fib = object(row.fibonacci);
  if (!Array.isArray(row.limit_prices) || row.limit_prices.length !== 4)
    throw new Error("Неполная сетка Box");
  const result = {
    source_candidate_id: row.source_candidate_id,
    robot_candidate_id: row.source_candidate_id.replace(/^box-plan-/, "box-robot-"),
    source_snapshot_sha256: row.source_snapshot_sha256,
    decision_time_ms: decision, a_time_ms: a, b_time_ms: b,
    anchors: { a_price: decimal(anchors.a_price, "A", true), b_price: decimal(anchors.b_price, "B", true) },
    fibonacci: { f1: decimal(fib.f1, "F1", true), f1618: decimal(fib.f1618, "F1.618", true),
      f2618: decimal(fib.f2618, "F2.618", true) },
    limit_prices: row.limit_prices.map((value, i) => decimal(value, "P" + (i + 1), true)),
  };
  if (result.anchors.b_price !== result.fibonacci.f1) throw new Error("Несогласованные уровни Box");
  let original: PaperOriginalGeometry | undefined;
  if (row.original_geometry !== undefined) {
    try {
      const rawOriginal = object(row.original_geometry);
      const signal = rawOriginal.signal_id;
      if (typeof signal !== "string" || !/^source-original:[a-f0-9]{24}$/.test(signal))
        throw new Error("Неизвестный исходный ID Box");
      const parsed = parseOriginalGeometry(rawOriginal, {
        setup_id: signal, symbol: facts.symbol as string, timeframe: row.timeframe as string,
      }, opened, "EXACT_BOX_PLAN_HANDLE_ORIGINAL_ARCHIVE");
      const bars = object(rawOriginal.snapshot).bars as unknown[];
      const boundary = parsed.boundaries[0];
      if (parsed.sent_at_ms < decision || object(bars[bars.length - 1]).open_time_ms !== decision ||
          parsed.boundaries.length !== 1 || boundary.kind !== "fibonacci" ||
          boundary.boundary_id !== "box_fibonacci" ||
          boundary.anchors[0].bar_open_time_ms !== a ||
          boundary.anchors[1].bar_open_time_ms !== b ||
          boundary.anchors[0].price !== Number(result.anchors.a_price) ||
          boundary.anchors[1].price !== Number(result.anchors.b_price))
        throw new Error("Архив Box не совпадает с доказанным планом");
      original = parsed;
    } catch { /* Keep verified plan and fills, never show an inconsistent archive. */ }
  }
  return { ...result, ...(original ? { original_geometry: original } : {}) };
}

export function visibleBoxPlan(facts: PaperEpisodeFacts | null, overlay: PaperOverlay, at: number | null) {
  const plan = facts?.box_plan_geometry;
  return overlay.status === "MATCHED" && plan && at !== null && at >= plan.decision_time_ms
    ? plan : undefined;
}

/** The scanner's decision_time_ms is the as-of candle's open time,
 * not a wall-clock calculation or approval timestamp. The episode proves
 * the frozen plan by first fill; do not reveal a runtime decision earlier. */
export function visibleBoxPlanTimeline(facts: PaperEpisodeFacts | null, overlay: PaperOverlay, at: number | null) {
  const plan = visibleBoxPlan(facts, overlay, at);
  if (!plan || !facts || at === null || at < facts.opened_at_ms) return [];
  return [{
    id: "box-plan:" + plan.source_candidate_id,
    timeMs: facts.opened_at_ms,
    category: "PAPER · замороженный торговый план",
    summary: "План Ikigai Box подтверждён к первому входу · не решение Admission",
    details: "Исходная свеча плана: " + new Date(plan.decision_time_ms).toISOString() +
      " · время расчёта неизвестно · A " + plan.anchors.a_price + " · B " + plan.anchors.b_price +
      " · плановые P1–P4: " + plan.limit_prices.join(" / ") +
      " · выставление заявок не подтверждается этим событием",
    provenance: "source_candidate_id " + plan.source_candidate_id +
      " · robot_candidate_id " + plan.robot_candidate_id +
      " · source_snapshot_sha256 " + plan.source_snapshot_sha256,
  }];
}

/** Adapt immutable native Fibonacci anchors to the existing drawing tool.
 * Historical plan fallback is explicitly not an original signal. Verify its
 * three recorded levels against the shared visual model before drawing it.
 * Never use a later candle or an editable drawing as a source of evidence.
 */
export function visiblePaperFibonacci(
  facts: PaperEpisodeFacts | null, overlay: PaperOverlay, at: number | null,
): DrawingObject[] {
  if (!facts || overlay.status !== "MATCHED" || at === null) return [];
  const original = facts.candidate_geometry?.geometry ??
    (facts.setup_context?.status === "EXACT_D2_LINK" ? facts.setup_context.original_geometry : undefined) ??
    facts.box_plan_geometry?.original_geometry;
  const drawing = (id: string, anchors: OriginalBoundary["anchors"]): DrawingObject => ({
    id, type: "fibonacci", locked: true, hidden: false,
    anchors: anchors.map(a => ({ logical: timeToDrawingLogical(a.bar_open_time_ms), price: a.price })),
    style: { ...DEFAULT_DRAWING_STYLE }, referenceStroke: "solid", referenceExtendRight: true,
  });
  if (original) return at < original.sent_at_ms ? [] : original.boundaries
    .filter(b => b.kind === "fibonacci" && b.anchors[1].bar_open_time_ms <= at)
    .map(b => drawing("paper-original:" + b.boundary_id, b.anchors));
  const plan = visibleBoxPlan(facts, overlay, at);
  if (!plan) return [];
  const first = Number(plan.anchors.a_price), second = Number(plan.anchors.b_price);
  const recorded = new Map([[1, Number(plan.fibonacci.f1)],
    [1.618, Number(plan.fibonacci.f1618)], [2.618, Number(plan.fibonacci.f2618)]]);
  if (!fibonacciPrices(first, second).every(({level, price}) => {
    const expected = recorded.get(level);
    return expected === undefined || (Number.isFinite(price) && Number.isFinite(expected)
      && Math.abs(price - expected) <= 1e-8 * Math.max(Math.abs(price), Math.abs(expected)));
  })) return [];
  return [drawing("paper-saved-box-plan", [
    {bar_open_time_ms: plan.a_time_ms, price: first},
    {bar_open_time_ms: plan.b_time_ms, price: second},
  ])];
}

/** Project native original lines into the shared read-only DrawingOverlay.
 * Only revealed bars supply display coordinates. UTC equations retain the
 * immutable source anchors even when the selected timeframe/window differs.
 * A previous wedge revision remains dashed; current strict boundary is solid.
 * Fibonacci and planned entry levels retain their existing separate adapters.
 */
export function visiblePaperBoundaryDrawings(
  facts: PaperEpisodeFacts | null, overlay: PaperOverlay, at: number | null,
  candles: readonly ReplayCandle[],
): DrawingObject[] {
  if (!facts || overlay.status !== "MATCHED" || at === null) return [];
  const original = facts.candidate_geometry?.geometry ??
    (facts.setup_context?.status === "EXACT_D2_LINK" ? facts.setup_context.original_geometry : undefined);
  if (!original || at < original.sent_at_ms) return [];
  const times = candles.filter(bar => bar.end_ms <= at).map(bar => bar.start_ms);
  if (times.length < 2) return [];
  const latest = visibleGeometryRevisions(facts, at).at(-1);
  const boundaries = original.boundaries.map(boundary => ({
    boundary: latest && boundary.boundary_id === latest.current_boundary.boundary_id
      ? latest.current_boundary : boundary,
    current: !!latest && boundary.boundary_id === latest.current_boundary.boundary_id,
    previous: false,
  }));
  if (latest) boundaries.push({ boundary: latest.previous_boundary, current: false, previous: true });
  return boundaries.flatMap(({ boundary, current, previous }): DrawingObject[] => {
    if (boundary.kind === "fibonacci") return [];
    if (boundary.anchors.at(-1)!.bar_open_time_ms > at) return [];
    const drawing = projectArchivedBoundary(boundary, times, timeToDrawingLogical,
      "paper-original:" + boundary.boundary_id + (previous ? ":previous" : ""),
      current ? "solid" : "dashed");
    return drawing ? [drawing] : [];
  });
}

function parseCampaignContext(
  raw: unknown, facts: Record<string, unknown>, allocations: readonly PaperAllocation[],
  opened: number, closed: number,
): PaperCampaignContext {
  const row = object(raw);
  const index = time(row.attempt_index, "attempt_index");
  const count = time(row.recorded_attempts, "recorded_attempts");
  const signalTime = time(row.signal_time_ms, "signal_time_ms");
  const terminal = row.campaign_terminal_state;
  const exit = row.exit_reason;
  const last = allocations[allocations.length - 1];
  if (facts.owner !== "ROBOT" || facts.cohort !== "ROBOT" ||
      row.schema !== "BYBITSCANNER_PAPER_EPISODE_CAMPAIGN_CONTEXT_V1" ||
      row.source !== "EXACT_ROBOT_CAMPAIGN_ENTRY_AND_RESOLVED_PROTECTION_EXIT" ||
      row.source_revision !== facts.source_revision ||
      row.trade_episode_id !== facts.trade_episode_id ||
      index < 1 || index > count || count > 3 || signalTime > opened ||
      (terminal !== "PROVEN" && terminal !== "UNPROVEN") ||
      (exit !== "STOP" && exit !== "TAKE") ||
      (terminal === "UNPROVEN" && (count === 3 || exit === "TAKE")) ||
      (exit === "TAKE" && index !== count) ||
      (terminal === "PROVEN" && exit === "STOP" && index === count && count !== 3) ||
      row.decisions_coverage !== "NOT_PROVIDED" ||
      allocations[0].allocation_role !== "OPEN" ||
      !allocations.slice(1, -1).every(a => a.allocation_role === "INCREASE") ||
      new Set(allocations.map(a => a.execution_id)).size !== allocations.length ||
      last.allocation_role !== "CLOSE" || last.controller !== "ROBOT" ||
      last.occurred_at_ms !== closed || row.exit_execution_id !== last.execution_id)
    throw new Error("Контекст кампании не соответствует исполнениям PAPER");
  let trigger: string | undefined;
  if (row.exit_trigger_price !== undefined) {
    try { trigger = decimal(row.exit_trigger_price, "exit_trigger_price", true); }
    catch { /* Optional trigger evidence must not hide a proven exit. */ }
  }
  return {
    ...(trigger !== undefined ? { exit_trigger_price: trigger } : {}),
    campaign_id: id(row.campaign_id, "campaign_id"),
    candidate_id: id(row.candidate_id, "candidate_id"),
    attempt_index: index, recorded_attempts: count,
    signal_time_ms: signalTime,
    signal_pattern: id(row.signal_pattern, "signal_pattern"),
    signal_timeframe: id(row.signal_timeframe, "signal_timeframe"),
    exit_reason: exit, exit_execution_id: last.execution_id,
    campaign_terminal_state: terminal,
  };
}

/** Own immutable facts only; no remote requests, persistence or exchange access. */
export function parsePaperEpisodeFacts(input: unknown): PaperEpisodeFacts {
  const f = object(input);
  if (f.ok !== true || f.schema !== "BYBITSCANNER_CLOSED_EPISODE_FACTS_V1"
      || f.namespace !== "PAPER_READ_ONLY" || f.source !== "PAPER_EXECUTIONS_ATTRIBUTED"
      || f.account_id !== "paper" || f.pnl_basis !== "REALIZED_PRICE_MINUS_EXECUTION_FEES"
      || f.replay_evidence !== "EXECUTION_FACTS_ONLY_NO_DECISIONS_OR_CANDLES")
    throw new Error("Файл не является экспортом фактов закрытой PAPER-сделки");
  if (f.owner !== "ROBOT" && f.owner !== "MANUAL")
    throw new Error("Неизвестный источник управления сделкой");
  const cohorts = f.owner === "ROBOT"
    ? ["ROBOT", "ROBOT_MANUAL_CLOSE", "JOINT_MANAGEMENT"]
    : ["MANUAL", "JOINT_MANAGEMENT"];
  if (!cohorts.includes(f.cohort as string))
    throw new Error("Категория управления не соответствует владельцу");
  if (typeof f.trade_episode_id !== "string" || !/^te_[a-f0-9]{24}$/.test(f.trade_episode_id))
    throw new Error("Недостоверный ID эпизода");
  if (!isReplayUsdtSymbol(f.symbol))
    throw new Error("Неверный тикер эпизода");
  if (f.side !== "LONG" && f.side !== "SHORT")
    throw new Error("Неизвестное направление эпизода");
  const opened = time(f.opened_at_ms, "opened_at_ms");
  const closed = time(f.closed_at_ms, "closed_at_ms");
  if (closed < opened || !Number.isSafeInteger(f.source_revision) || (f.source_revision as number) <= 0)
    throw new Error("Несогласованная версия или время эпизода");
  const realized = decimal(f.realized_price_pnl_usdt, "realized_price_pnl_usdt");
  const fees = decimal(f.known_execution_fees_usdt, "known_execution_fees_usdt");
  const pnl = decimal(f.pnl_usdt, "pnl_usdt");
  if (Math.abs((Number(realized) - Number(fees)) - Number(pnl)) >
      Math.max(1e-9, Math.abs(Number(pnl)) * 1e-10))
    throw new Error("PNL в выгрузке противоречит известным комиссиям");
  if (!Array.isArray(f.execution_allocations) || !f.execution_allocations.length ||
      f.execution_allocations.length > 10000)
    throw new Error("Нет ограниченного набора исходных исполнений");
  const openingSide = f.side === "LONG" ? "Buy" : "Sell";
  let previous = opened;
  const allocations: PaperAllocation[] = f.execution_allocations.map((raw, i) => {
    const item = object(raw);
    const role = item.allocation_role;
    if (!["OPEN", "REVERSAL_OPEN", "INCREASE", "REDUCE", "CLOSE"].includes(role as string)
        || !["Buy", "Sell"].includes(item.order_side as string)
        || !["ROBOT", "MANUAL"].includes(item.controller as string))
      throw new Error("Неизвестная роль исполнения или контроллер");
    const stamp = time(item.occurred_at_ms, "occurred_at_ms");
    if (stamp < opened || stamp > closed || stamp < previous)
      throw new Error("Хронология фактических исполнений нарушена");
    previous = stamp;
    const entering = role === "OPEN" || role === "REVERSAL_OPEN" || role === "INCREASE";
    if (item.order_side !== (entering ? openingSide : openingSide === "Buy" ? "Sell" : "Buy"))
      throw new Error("Сторона исполнения противоречит направлению сделки");
    return {
      execution_id: id(item.execution_id, "execution_id"),
      order_id: id(item.order_id, "order_id"),
      order_side: item.order_side as "Buy" | "Sell",
      execution_price: decimal(item.execution_price, "execution_price", true),
      allocated_quantity: decimal(item.allocated_quantity, "allocated_quantity", true),
      allocated_fee: decimal(item.allocated_fee, "allocated_fee"),
      occurred_at_ms: stamp,
      allocation_role: role as PaperAllocation["allocation_role"],
      controller: item.controller as "ROBOT" | "MANUAL",
    };
  });
  const first = allocations[0], last = allocations[allocations.length - 1];
  if (!["OPEN", "REVERSAL_OPEN"].includes(first.allocation_role) ||
      last.allocation_role !== "CLOSE" || first.occurred_at_ms !== opened ||
      last.occurred_at_ms !== closed)
    throw new Error("Эпизод не подтверждён как завершённый");
  // Match the canonical Diary classification in ticker_finrez.py. The owner
  // selects a report scope; it does not imply who opened a joint episode.
  const owners = new Set(allocations.map(a => a.controller));
  const mixed = owners.has("ROBOT") && owners.has("MANUAL");
  const assisted = mixed && first.controller === "ROBOT" && last.controller === "MANUAL"
    && allocations.every(a => a.controller === "ROBOT" ||
      a.allocation_role === "REDUCE" || a.allocation_role === "CLOSE");
  const joint = mixed && !assisted && allocations.length >= 2
    && allocations.slice(1, -1).every(a =>
      a.allocation_role === "INCREASE" || a.allocation_role === "REDUCE");
  if ((f.cohort === "ROBOT" && (owners.size !== 1 || !owners.has("ROBOT")))
      || (f.cohort === "MANUAL" && (owners.size !== 1 || !owners.has("MANUAL")))
      || (f.cohort === "ROBOT_MANUAL_CLOSE" && !assisted)
      || (f.cohort === "JOINT_MANAGEMENT" && !joint))
    throw new Error("Источник управления противоречит исполнениям");

  // Optional labels identify the same validated fills, never new decisions.
  // Discard the whole optional set on ambiguity; retain the immutable facts.
  if (f.owner === "ROBOT" && Array.isArray(f.robot_exit_actions)
      && f.robot_exit_actions.length <= allocations.length) {
    const labels = new Map<PaperAllocation, RobotExitAction>();
    const reasons = new Map<PaperAllocation, "PLUS_TWO_R" | "IMPULSE_FADE">();
    let valid = true;
    for (const raw of f.robot_exit_actions) {
      if (!raw || typeof raw !== "object" || Array.isArray(raw)) { valid = false; break; }
      const row = raw as Record<string, unknown>;
      const matches = allocations.filter(a => a.execution_id === row.execution_id);
      const item = matches[0];
      const action = row.action;
      if (matches.length !== 1 || item.order_id !== row.order_id || item.controller !== "ROBOT"
          || labels.has(item)
          || !((action === "WEDGE_PARTIAL" && item.allocation_role === "REDUCE")
               || ((action === "CATAPULT_FULL" || action === "CATAPULT_REMAINDER")
                   && item.allocation_role === "CLOSE"))) { valid = false; break; }
      labels.set(item, action as RobotExitAction);
      if (action === "WEDGE_PARTIAL" &&
          (row.partial_reason === "PLUS_TWO_R" || row.partial_reason === "IMPULSE_FADE"))
        reasons.set(item, row.partial_reason);
    }
    if (valid) for (const [item, label] of labels) {
      item.robot_exit_action = label;
      const reason = reasons.get(item);
      if (reason) item.robot_partial_reason = reason;
    }
  }

  let breakeven: PaperBreakevenStop | undefined;
  if (f.owner === "ROBOT" && f.cohort === "ROBOT" && f.robot_breakeven_stop !== undefined
      && f.robot_breakeven_stop_unchanged === undefined) {
    try {
      const row = object(f.robot_breakeven_stop);
      const actionId = id(row.action_id, "action_id");
      const partialId = id(row.partial_execution_id, "partial_execution_id");
      const stamp = time(row.occurred_at_ms, "occurred_at_ms");
      const previousStop = decimal(row.previous_stop, "previous_stop", true);
      const stopPrice = decimal(row.stop_price, "stop_price", true);
      const partials = allocations.filter(a => a.execution_id === partialId &&
        a.robot_exit_action === "WEDGE_PARTIAL");
      if (/^robot-be-stop-[a-f0-9]{32}$/.test(actionId) && partials.length === 1
          && stamp >= partials[0].occurred_at_ms && stamp <= closed
          && (f.side === "LONG" ? Number(stopPrice) > Number(previousStop)
                               : Number(stopPrice) < Number(previousStop))) {
        breakeven = { action_id: actionId, partial_execution_id: partialId,
          occurred_at_ms: stamp, previous_stop: previousStop, stop_price: stopPrice };
      }
    } catch { /* Missing or malformed optional proof never hides factual executions. */ }
  }

  let sufficient: PaperSufficientStop | undefined;
  if (f.owner === "ROBOT" && f.cohort === "ROBOT" && f.robot_breakeven_stop === undefined
      && f.robot_breakeven_stop_unchanged !== undefined) {
    try {
      const row = object(f.robot_breakeven_stop_unchanged);
      const partialId = id(row.partial_execution_id, "partial_execution_id");
      const stamp = time(row.occurred_at_ms, "occurred_at_ms");
      const stopPrice = decimal(row.stop_price, "stop_price", true);
      const partials = allocations.filter(a => a.execution_id === partialId &&
        a.robot_exit_action === "WEDGE_PARTIAL");
      if (row.kind === "NO_CHANGE" && Object.keys(row).length === 4 && partials.length === 1
          && stamp >= partials[0].occurred_at_ms && stamp <= closed) {
        sufficient = { kind: "NO_CHANGE", partial_execution_id: partialId,
          occurred_at_ms: stamp, stop_price: stopPrice };
      }
    } catch { /* Optional evidence never hides factual executions. */ }
  }

  const d2 = f.setup_context !== undefined
    ? parseD2Context(f.setup_context, f.symbol, f.side, first.controller, opened) : undefined;
  let candidate = f.candidate_geometry !== undefined
    ? parseCandidateGeometry(f.candidate_geometry, f, opened, d2) : undefined;
  if (!candidate && f.mirror_original_geometry !== undefined) {
    try { candidate = parseCandidateGeometry(f.mirror_original_geometry, f, opened, d2, true); }
    catch { /* Optional lineage cannot hide independently proven executions. */ }
  }
  let boxPlan: PaperBoxPlanGeometry | undefined;
  if (f.box_plan_geometry !== undefined && !candidate) {
    try { boxPlan = parseBoxPlanGeometry(f.box_plan_geometry, f, opened, d2); }
    catch { boxPlan = undefined; } // Never hide valid executions for optional geometry.
  }
  let revisions: GeometryRevisionObservation[] | undefined;
  if (f.geometry_revisions !== undefined && f.owner === "ROBOT" && f.cohort === "ROBOT") {
    // Optional malformed geometry must not hide verified executions.
    try {
      revisions = parseGeometryRevisions(f.geometry_revisions, candidate?.geometry ??
        (d2?.status === "EXACT_D2_LINK" ? d2.original_geometry : undefined), f.side, closed);
    } catch { revisions = undefined; }
  }
  let campaign: PaperCampaignContext | undefined;
  if (f.campaign_context !== undefined) {
    try { campaign = parseCampaignContext(f.campaign_context, f, allocations, opened, closed); }
    catch { campaign = undefined; } // Optional context cannot hide valid execution facts.
  }
  return {
    schema: "BYBITSCANNER_CLOSED_EPISODE_FACTS_V1", namespace: "PAPER_READ_ONLY",
    account_id: "paper", owner: f.owner, cohort: f.cohort as PaperEpisodeFacts["cohort"],
    source_revision: f.source_revision as number, trade_episode_id: f.trade_episode_id,
    symbol: f.symbol, side: f.side, opened_at_ms: opened, closed_at_ms: closed,
    realized_price_pnl_usdt: realized, known_execution_fees_usdt: fees,
    pnl_usdt: pnl, execution_allocations: allocations,
    ...(d2 ? { setup_context: d2 } : {}),
    ...(candidate ? { candidate_geometry: candidate } : {}),
    ...(boxPlan ? { box_plan_geometry: boxPlan } : {}),
    ...(revisions ? { geometry_revisions: revisions } : {}),
    ...(campaign ? { campaign_context: campaign } : {}),
    ...(breakeven ? { robot_breakeven_stop: breakeven } : {}),
    ...(sufficient ? { robot_breakeven_stop_unchanged: sufficient } : {}),
  };
}

/** Editor consumes the same immutable execution evidence as replay.
 * The link is only a locator; both episode identity and the exact loaded
 * original snapshot digest must agree with the authenticated facts response.
 * Never transfer a guessed plan, a different episode, or MAIN/SIMULATION.
 */
export function editorEpisodeTradeMarkers(
  input: unknown, expected: {
    episodeId: string; revision: number; symbol: string; signalId: string; snapshotRevision: string;
  },
): RobotTradeMarker[] {
  const facts = parsePaperEpisodeFacts(input);
  const geometry = facts.candidate_geometry?.geometry ??
    (facts.setup_context?.status === "EXACT_D2_LINK" ? facts.setup_context.original_geometry : undefined) ??
    facts.box_plan_geometry?.original_geometry;
  if (facts.owner !== "ROBOT" || facts.cohort !== "ROBOT" ||
      facts.trade_episode_id !== expected.episodeId || facts.source_revision !== expected.revision ||
      facts.symbol !== expected.symbol || !geometry ||
      geometry.signal_id !== expected.signalId || geometry.sha256 !== expected.snapshotRevision)
    throw new Error("Исполнения не связаны с точным исходным сигналом");
  return facts.execution_allocations.map(a => ({
    time_ms: a.occurred_at_ms, price: a.execution_price, side: a.order_side, filled: true,
  }));
}

/** A timestamp is painted only on its original, independently CLOSED M5.
 * At an exact M5 boundary it belongs to the NEW bar, never the preceding one.
 * The exact exchange price is preserved; OHLC is never used as a substitute.
 */
function originalClosedCandle(candles: readonly ReplayCandle[], timeMs: number): ReplayCandle | null {
  let lo = 0, hi = candles.length - 1;
  while (lo < hi) {
    const mid = Math.floor((lo + hi) / 2);
    if (candles[mid].end_ms <= timeMs) lo = mid + 1;
    else hi = mid;
  }
  const bar = candles[lo];
  return bar && bar.start_ms <= timeMs && timeMs < bar.end_ms ? bar : null;
}

export function matchPaperFactsToMarket(
  facts: PaperEpisodeFacts | null, document: ReplayDocument,
): PaperOverlay {
  if (!facts) return { status: "WAIT_MARKET", reason: "Нет выбранной PAPER-сделки", markers: [] };
  if (document.demo || document.mode !== "MARKET_ONLY" ||
      !document.market_data_source || document.symbol !== facts.symbol)
    return {
      status: "WAIT_MARKET",
      reason: "Нужен отдельный публичный M5-архив " + facts.symbol + " за время сделки",
      markers: [],
    };
  const candles = document.events.filter(e => e.kind === "CANDLE_CLOSED" && !!e.candle)
    .map(e => e.candle as ReplayCandle);
  if (!candles.length) return { status: "WAIT_MARKET", reason: "Нет закрытых M5", markers: [] };
  const markers: PaperMarker[] = [];
  for (const item of facts.execution_allocations) {
    const bar = originalClosedCandle(candles, item.occurred_at_ms);
    if (!bar) return {
      status: "WAIT_MARKET",
      reason: "В архиве отсутствуют закрытые M5 для всех исполнений выбранной сделки",
      markers: [],
    };
    markers.push({
      time_ms: item.occurred_at_ms, candle_start_ms: bar.start_ms,
      price: Number(item.execution_price), order_side: item.order_side,
      execution_id: item.execution_id,
    });
  }
  return { status: "MATCHED", reason: "", markers };
}

export function revealedPaperMarkers(
  overlay: PaperOverlay, candles: readonly ReplayCandle[],
): PaperMarker[] {
  if (overlay.status !== "MATCHED") return [];
  const seen = new Set(candles.map(c => c.start_ms));
  return overlay.markers.filter(item => seen.has(item.candle_start_ms));
}

/** Seek only within the revealed verified public history. An execution at
 * the exact M5 boundary belongs to the new bar, not the preceding one.
 * Other already-visible observations may be inspected at their first
 * covering closed bar. Never move forward or interpolate missing candles.
 */
export function paperEvidenceCursor(
  document: ReplayDocument, overlay: PaperOverlay, currentCursor: number,
  timeMs: number, executionId?: string,
): number | null {
  if (document.demo || document.mode !== "MARKET_ONLY" ||
      !document.market_data_source || overlay.status !== "MATCHED" ||
      !Number.isSafeInteger(timeMs) || !Number.isSafeInteger(currentCursor))
    return null;
  const limit = Math.max(0, Math.min(currentCursor, document.events.length));
  const marker = executionId === undefined ? undefined
    : overlay.markers.find(item => item.execution_id === executionId && item.time_ms === timeMs);
  if (executionId !== undefined && !marker) return null;
  for (let i = 0; i < limit; i++) {
    const event = document.events[i], bar = event.candle;
    if (event.kind !== "CANDLE_CLOSED" || !bar) continue;
    const matches = marker
      ? bar.start_ms === marker.candle_start_ms && bar.start_ms <= timeMs && timeMs < bar.end_ms
      : bar.start_ms <= timeMs && timeMs <= bar.end_ms;
    if (!matches || event.time_ms < timeMs) continue;
    let next = i + 1;
    while (next < limit && document.events[next].time_ms === event.time_ms) next++;
    return next;
  }
  return null;
}

/** Count only revealed, source-proven PAPER allocations; never virtual fills. */
export function visiblePaperExecutionCounts(
  facts: PaperEpisodeFacts | null, overlay: PaperOverlay, candles: readonly ReplayCandle[],
): { entries: number; exits: number } {
  const visible = new Set(revealedPaperMarkers(overlay, candles).map(marker => marker.execution_id));
  let entries = 0, exits = 0;
  for (const item of facts?.execution_allocations ?? []) {
    if (!visible.has(item.execution_id)) continue;
    if (item.allocation_role === "OPEN" || item.allocation_role === "REVERSAL_OPEN" ||
        item.allocation_role === "INCREASE") entries++;
    else if (item.allocation_role === "REDUCE" || item.allocation_role === "CLOSE") exits++;
  }
  return { entries, exits };
}


/** Reveal campaign metadata only at the actual signal/fill time.
 * Attempt membership is visible from its first proven fill, not a guessed
 * reservation timestamp. The export's overall campaign state is retrospective
 * and is deliberately not returned as a causal event.
 */
export function visiblePaperCampaignContext(
  facts: PaperEpisodeFacts | null, overlay: PaperOverlay,
  candles: readonly ReplayCandle[], at: number | null,
): { signal?: Pick<PaperCampaignContext, "signal_time_ms" | "signal_pattern" | "signal_timeframe" | "candidate_id">;
     attemptIndex?: number; exitReason?: "STOP" | "TAKE"; exitTriggerPrice?: string } {
  const context = facts?.campaign_context;
  if (!facts || !context || overlay.status !== "MATCHED" || at === null) return {};
  const visible = new Set(revealedPaperMarkers(overlay, candles).map(marker => marker.execution_id));
  const result: ReturnType<typeof visiblePaperCampaignContext> = {};
  if (at >= context.signal_time_ms) result.signal = {
    signal_time_ms: context.signal_time_ms, signal_pattern: context.signal_pattern,
    signal_timeframe: context.signal_timeframe, candidate_id: context.candidate_id,
  };
  if (at >= facts.opened_at_ms && visible.has(facts.execution_allocations[0].execution_id))
    result.attemptIndex = context.attempt_index;
  if (at >= facts.closed_at_ms && visible.has(context.exit_execution_id)) {
    result.exitReason = context.exit_reason;
    if (context.exit_trigger_price !== undefined)
      result.exitTriggerPrice = context.exit_trigger_price;
  }
  return result;
}
