/** Read-only contract for SIMULATION event logs, independent of PAPER and order APIs. */
import syntheticDmiFixture from "./syntheticDmiFixture.json";
import { isReplayUsdtSymbol } from "./runSetup";
import { DEFAULT_DRAWING_STYLE, fibonacciPrices, type DrawingObject } from "../chart/drawingModel";
import { timeToDrawingLogical } from "./replayDrawingCoordinates";
export type ReplayKind =
  "CANDLE_CLOSED" | "WEDGE_ACCEPTED" | "WEDGE_BREAKOUT" | "WEDGE_RETEST" |
  "BOX_ACCEPTED" | "ENTRY_SIGNAL" | "ENTRY_FILLED" | "EXIT_FILLED";
export type ReplayBoxGeometry = {
  formation_id: string; timeframe: "1m" | "5m";
  a_time_ms: number; b_time_ms: number;
  a_price: number; b_price: number; f1: number; f1618: number; f2618: number;
};
export type ReplayCandle = {
  start_ms: number;
  end_ms: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
};
/** Display resolution of revealed candle prices, NOT exchange tick-size authority.
 * Candle numbers have no guaranteed trailing zeros or instrument metadata.
 * Use the native price format, not execution VWAP precision or trading rules.
 */
export function replayPricePrecision(candles: readonly ReplayCandle[]): number {
  let precision = 2;
  for (const candle of candles) {
    for (const price of [candle.open, candle.high, candle.low, candle.close]) {
      if (!Number.isFinite(price) || price <= 0) continue;
      const [mantissa, exponent = "0"] = price.toString().split("e");
      precision = Math.max(precision, (mantissa.split(".")[1]?.length ?? 0) - Number(exponent));
    }
  }
  return Math.min(12, precision);
}
/** True closed H1 OHLCV bars aggregated from twelve contiguous public Bybit M5 bars.
 * Partial H1 hours and gaps are never painted: the 12th M5 close is required.
 * This is candle aggregation, not changing the chart's visual zoom.
 */
export function completeHourlyCandles(fiveMinuteBars: ReplayCandle[]): ReplayCandle[] {
  const hourMs = 3_600_000;
  const fiveMs = 300_000;
  const result: ReplayCandle[] = [];
  for (let i = 0; i + 11 < fiveMinuteBars.length; i++) {
    const first = fiveMinuteBars[i];
    if (first.start_ms % hourMs !== 0) continue;
    const group = fiveMinuteBars.slice(i, i + 12);
    if (!group.every((bar, j) =>
      bar.start_ms === first.start_ms + j * fiveMs &&
      bar.end_ms === first.start_ms + (j + 1) * fiveMs)) continue;
    result.push({
      start_ms: first.start_ms,
      end_ms: first.start_ms + hourMs,
      open: first.open,
      high: Math.max(...group.map(bar => bar.high)),
      low: Math.min(...group.map(bar => bar.low)),
      close: group[11].close,
      volume: group.reduce((sum, bar) => sum + bar.volume, 0),
    });
    i += 11;
  }
  return result;
}

export type ReplayEvent = {
  source: "SIMULATION";
  simulation_run_id: string;
  sequence: number;
  kind: ReplayKind;
  time_ms: number;
  candle?: ReplayCandle;
  dmi?: ReplayDmiPoint;
  box_geometry?: ReplayBoxGeometry;
  trade_id?: string;
  candidate_id?: string;
  pattern?: "Falling Wedge" | "Rising Wedge";
  net_usdt?: string;
  pnl_percent?: string;
  side?: "LONG" | "SHORT";
  price?: number;
  stop?: number;
  take?: number;
  reason?: string;
};
export type ReplayGeometry = {
  kind: "MAIN_1H" | "TARGET_1H" | "REFERENCE_5M";
  side: "BULL" | "BEAR";
  available_at_ms: number;
  from_ms: number;
  to_ms: number;
  from_price: number;
  to_price: number;
  trend_version: number;
  classification: "UNVALIDATED_GEOMETRY_ONLY";
};
/** A completed M5 whose OPEN crossed the previously known active blue reference. */
export type ReplayReferenceRetirement = {
  kind: "REFERENCE_5M_OPEN_BREAK";
  time_ms: number;
  open_ms: number;
  blue_available_at_ms: number;
  trend_version: number;
};
/** Confirmed second MAIN_1H touch: purple structural invalidation level, NOT a signal. */
export type ReplayPriorLevel = {
  side: "BULL" | "BEAR";
  at_ms: number;
  price: number;
  available_at_ms: number;
  trend_version: number;
  /** End of this version's reign, known only after another qualifying trend appears. */
  superseded_at_ms?: number;
};
/** A closed H1 candle beyond the prior, followed by the next H1 OPEN beyond it. */
export type ReplayPriorBreak = {
  kind: "PRIOR_CLOSE_NEXT_OPEN";
  confirmed_at_ms: number;
  previous_side: "BULL" | "BEAR";
  new_side: "BULL" | "BEAR";
  prior_price: number;
  trend_version: number;
  prior_at_ms: number;
  hourly_close_ms: number;
  next_hour_open_ms: number;
};
export type ReplayObservation = {
  kind: "MAIN_1H_TOUCH" | "MAIN_1H_REACTION";
  side: "BULL" | "BEAR";
  time_ms: number; // Released only when the M5 observation candle closes.
  touch_time_ms?: number; // Required for a follow-through after a prior touch.
  price: number;
  line_price: number;
  trend_version: number;
  classification: "UNVALIDATED_GEOMETRY_ONLY";
};
export type H017BlueRiskPreview = {
  source: "SIMULATION";
  kind: "BLUE_5M_OPEN";
  classification: "UNVALIDATED_GEOMETRY_ONLY";
  time_ms: number; // Released only after this 5m candle closes.
  open_ms: number;
  trend_version: number;
  blue_available_at_ms: number;
  side: "LONG" | "SHORT";
  entry_price: number;
  blue_price: number;
  target_price: number;
  risk_status: "RISK_PASS" | "RISK_BELOW_1R";
  stop_price?: number;
  quantity?: number;
};
export type ReplayDmiCrossing = {
  time_ms: number;
  side: "PLUS" | "MINUS";
  direction: "UP" | "DOWN";
  comparator: "OPPOSITE_DI" | "ADX" | "LEVEL_20";
};
export type ReplayDmiPoint = {
  time_ms: number; // Close time, never the opening time of an unfinished candle.
  plus_di: number | null;
  minus_di: number | null;
  adx: number | null;
  crossings?: ReplayDmiCrossing[]; // Legacy snapshots without crossings are allowed.
};
export type ReplayDmi = {
  source: "SIMULATION";
  timeframe: "5m";
  di_length: number;
  adx_smoothing: number;
  points: ReplayDmiPoint[];
};
/** Local research observations from ORIGINAL native detectors on closed public M5.
 * Not executable Scanner approvals, Robot decisions, orders or fills.
 */
export type PublicScannerObservation = {
  strategy: "WEDGE_RISING" | "WEDGE_FALLING" | "IKIGAI_BOX";
  timeframe: "5m";
  pattern: "Falling Wedge" | "Rising Wedge" | "Ikigai Box";
  signal_id: string;
  available_at_ms: number;
  source_candle_start_ms: number;
  close_price: number;
  status: "FILTER_APPROVED" | "FILTER_REJECTED" | "CONFIRMED_STRUCTURE_ONLY";
  reason: string;
  score?: number;
  side?: "LONG" | "SHORT";
  box_start_ms?: number;
  box_end_ms?: number;
  box_low?: number;
  box_high?: number;
};
export type PublicScannerResearch = {
  scope: "PUBLIC_M5_OBSERVATIONS_NO_ROBOT_EXECUTION";
  detectors: PublicScannerObservation["strategy"][];
  configuration: "RESEARCH_HUNTER_SCORE50_NATIVE_WEDGE_AND_BOX";
};
export type ReplayDocument = {
  source: "SIMULATION";
  simulation_run_id: string;
  events: ReplayEvent[];
  demo?: boolean;
  mode?: "MARKET_ONLY" | "STRATEGY";
  /** Audit provenance: direct public kline GET vs official trade-derived closed M5. */
  market_data_source?: "BYBIT_PUBLIC_KLINE" | "BYBIT_OFFICIAL_PUBLIC_TRADES_DERIVED_5M";
  symbol?: string;
  timeframe?: "5m";
  geometry?: ReplayGeometry[];
  /** Immutable confirmed purple H1 levels from the causal Python kernel. */
  hourly_prior_updates?: ReplayPriorLevel[];
  /** Python-confirmed close-beyond / next-hour OPEN breaks, never inferred from a wick. */
  hourly_prior_breaks?: ReplayPriorBreak[];
  reference_5m_retirements?: ReplayReferenceRetirement[];
  observations?: ReplayObservation[];
  h017_blue_risk_previews?: H017BlueRiskPreview[];
  geometry_warmup_hours?: number;
  /** Closed H1 evidence before the visible replay; never counted as playhead candles. */
  context_1h?: ReplayCandle[];
  dmi_5m?: ReplayDmi;
  scanner_research?: PublicScannerResearch;
  scanner_observations?: PublicScannerObservation[];
};
/** Counterfactual first-touch observations; NEVER simulated fills or trade results. */
export type H017FirstTouch = "TARGET_FIRST" | "STOP_FIRST" | "BOTH_SAME_M5" | "UNRESOLVED";
export type H017CandidateStudyRow = {
  candidate_time_ms: number;
  open_ms: number;
  side: "LONG" | "SHORT";
  /** Crossings known on the last CLOSED M5 immediately before the opening. */
  crossings_at_open: ReplayDmiCrossing[] | null;
  first_touch: H017FirstTouch;
  resolved_at_ms?: number;
};
export type VisibleReplay = {
  candles: ReplayCandle[];
  signals: ReplayEvent[];
  fills: ReplayEvent[];
  exits: ReplayEvent[];
  lastTimeMs: number | null;
};

function record(value: unknown): Record<string, unknown> {
  if (value === null || typeof value !== "object" || Array.isArray(value)) {
    throw new Error("Ожидается объект JSON");
  }
  return value as Record<string, unknown>;
}
function safeNumber(value: unknown, label: string): number {
  const n = typeof value === "string" && value.trim() ? Number(value) : value;
  if (typeof n !== "number" || !Number.isFinite(n)) {
    throw new Error("Неверное числовое поле: " + label);
  }
  return n;
}
function parseOptionalNumber(value: unknown, label: string): number | undefined {
  return value === undefined ? undefined : safeNumber(value, label);
}
function positiveInteger(value: unknown, label: string): number {
  const n = safeNumber(value, label);
  if (!Number.isSafeInteger(n) || n < 0) throw new Error("Неверный timestamp/порядок: " + label);
  return n;
}
const kinds = new Set<ReplayKind>([
  "CANDLE_CLOSED", "WEDGE_ACCEPTED", "WEDGE_BREAKOUT",
  "WEDGE_RETEST", "BOX_ACCEPTED", "ENTRY_SIGNAL", "ENTRY_FILLED", "EXIT_FILLED",
]);

/** Reject foreign account/report data or any chronology violation; never rewrite input. */
export function parseReplayDocument(
  input: unknown,
  // Only the streaming transport supplies previously validated admissions.
  // Standalone imports still start from an empty campaign set.
  priorBoxCampaigns: ReadonlyMap<string, "LONG" | "SHORT"> = new Map(),
): ReplayDocument {
  const object = record(input);
  if (object.source !== "SIMULATION") throw new Error("Разрешены только данные SIMULATION");
  const id = object.simulation_run_id;
  if (typeof id !== "string" || !/^[a-zA-Z0-9_-]{1,100}$/.test(id)) {
    throw new Error("Неизвестный идентификатор SIMULATION");
  }
  const mode = object.mode;
  if (mode !== undefined && mode !== "MARKET_ONLY" && mode !== "STRATEGY") {
    throw new Error("Неизвестный режим воспроизведения");
  }
  if (mode === "MARKET_ONLY" && (
    (object.market_data_source !== "BYBIT_PUBLIC_KLINE" &&
     object.market_data_source !== "BYBIT_OFFICIAL_PUBLIC_TRADES_DERIVED_5M") ||
    typeof object.symbol !== "string" ||
    !/^[A-Z0-9]{3,30}$/.test(object.symbol) ||
    object.timeframe !== "5m" || object.demo === true
  )) {
    throw new Error("Неверная идентичность реальной рыночной истории");
  }
  const verifiedStrategy = mode === "STRATEGY" &&
    object.market_data_source !== undefined;
  if (verifiedStrategy && (
    object.demo === true ||
    object.market_data_source !== "BYBIT_OFFICIAL_PUBLIC_TRADES_DERIVED_5M" ||
    typeof object.symbol !== "string" ||
    !isReplayUsdtSymbol(object.symbol) ||
    object.timeframe !== "5m"
  )) {
    throw new Error("Торговый прогон без подтверждённой рыночной идентичности");
  }
  if (!Array.isArray(object.events) || !object.events.length || object.events.length > 100_000) {
    throw new Error("Ожидается от 1 до 100000 событий");
  }
  let previousTime = -1;
  let previousCandleEnd = -1;
  const boxCampaigns = new Map(priorBoxCampaigns);
  const events: ReplayEvent[] = object.events.map((raw, index) => {
    const e = record(raw);
    if (e.source !== "SIMULATION" || e.simulation_run_id !== id) {
      throw new Error("Событие принадлежит другому источнику или прогону");
    }
    const sequence = positiveInteger(e.sequence, "sequence");
    if (sequence !== index + 1 || !kinds.has(e.kind as ReplayKind)) {
      throw new Error("Неверная последовательность событий");
    }
    const time_ms = positiveInteger(e.time_ms, "time_ms");
    if (time_ms < previousTime) throw new Error("История событий идёт назад");
    previousTime = time_ms;
    const kind = e.kind as ReplayKind;
    if (mode === "MARKET_ONLY" && kind !== "CANDLE_CLOSED") {
      throw new Error("Рыночный архив не должен содержать сделок или сигналов");
    }
    let candle: ReplayCandle | undefined;
    if (kind === "CANDLE_CLOSED") {
      const c = record(e.candle);
      candle = {
        start_ms: positiveInteger(c.start_ms, "candle.start_ms"),
        end_ms: positiveInteger(c.end_ms, "candle.end_ms"),
        open: safeNumber(c.open, "open"),
        high: safeNumber(c.high, "high"),
        low: safeNumber(c.low, "low"),
        close: safeNumber(c.close, "close"),
        volume: safeNumber(c.volume, "volume"),
      };
      if (
        candle.end_ms !== time_ms || candle.start_ms >= candle.end_ms ||
        candle.start_ms < previousCandleEnd ||
        candle.low <= 0 || candle.volume < 0 ||
        candle.low > Math.min(candle.open, candle.close) ||
        candle.high < Math.max(candle.open, candle.close)
      ) {
        throw new Error("Неверная или перекрывающаяся закрытая свеча");
      }
      previousCandleEnd = candle.end_ms;
    } else if (e.candle !== undefined) {
      throw new Error("Будущая OHLC в событии исполнения недопустима");
    }
    let dmi: ReplayDmiPoint | undefined;
    if (e.dmi !== undefined) {
      if (kind !== "CANDLE_CLOSED" || mode !== "STRATEGY" || object.demo === true)
        throw new Error("Недостоверный ADX в торговом событии");
      const point = record(e.dmi);
      if (point.time_ms !== time_ms) throw new Error("ADX доступен раньше закрытия M5");
      const parseValue = (value: unknown): number | null => {
        if (value === null) return null;
        const n = safeNumber(value, "DMI");
        if (n < 0 || n > 100) throw new Error("DMI вне диапазона");
        return n;
      };
      const plus_di = parseValue(point.plus_di);
      const minus_di = parseValue(point.minus_di);
      const adx = parseValue(point.adx);
      if ((plus_di === null) !== (minus_di === null) ||
          (adx !== null && plus_di === null))
        throw new Error("Неверная последовательность DMI");
      dmi = { time_ms, plus_di, minus_di, adx };
    }
    const side = e.side;
    if (side !== undefined && side !== "LONG" && side !== "SHORT") {
      throw new Error("Неверная сторона сделки");
    }
    const trade_id = e.trade_id;
    if (trade_id !== undefined &&
      (typeof trade_id !== "string" || !trade_id.startsWith("SIMULATION:" + id + ":"))) {
      throw new Error("Идентификатор сделки чужого контура");
    }
    if (e.reason !== undefined && typeof e.reason !== "string") {
      throw new Error("Неверная причина выхода");
    }
    const isWedge = kind === "WEDGE_ACCEPTED" ||
      kind === "WEDGE_BREAKOUT" || kind === "WEDGE_RETEST";
    const candidate_id = e.candidate_id;
    const pattern = e.pattern;
    if (isWedge ? (
      mode !== "STRATEGY" || typeof candidate_id !== "string" ||
      !/^SIMWEDGE_[0-9a-f]{32}$/.test(candidate_id) ||
      (pattern !== "Falling Wedge" && pattern !== "Rising Wedge") ||
      e.trade_id !== undefined
    ) : candidate_id !== undefined || pattern !== undefined)
      throw new Error("Недостоверное событие Robot по клину");
    let box_geometry: ReplayBoxGeometry | undefined;
    if (kind === "BOX_ACCEPTED") {
      const g = record(e.box_geometry);
      const tf = g.timeframe;
      if (!verifiedStrategy || (tf !== "1m" && tf !== "5m") ||
          (side !== "LONG" && side !== "SHORT") || typeof trade_id !== "string" ||
          !trade_id.startsWith("SIMULATION:" + id + ":IKIGAI_BOX:") ||
          trade_id.length <= ("SIMULATION:" + id + ":IKIGAI_BOX:").length ||
          boxCampaigns.has(trade_id))
        throw new Error("Недостоверная кампания Box");
      const a = positiveInteger(g.a_time_ms, "box.a_time_ms");
      const b = positiveInteger(g.b_time_ms, "box.b_time_ms");
      const period = tf === "1m" ? 60000 : 300000;
      const ap = safeNumber(g.a_price, "box.a_price"), bp = safeNumber(g.b_price, "box.b_price");
      const f1 = safeNumber(g.f1, "box.f1"), f1618 = safeNumber(g.f1618, "box.f1618");
      const f2618 = safeNumber(g.f2618, "box.f2618");
      const levels = new Map([[1, f1], [1.618, f1618], [2.618, f2618]]);
      if (a >= b || a % period || b % period || time_ms % period || b + period > time_ms ||
          ap <= 0 || bp <= 0 || (side === "LONG" ? ap <= bp : ap >= bp) ||
          g.formation_id !== `${tf}:${side}:${a}:${b}` ||
          !fibonacciPrices(ap, bp).every(({level, price}) => {
            const expected = levels.get(level);
            return expected === undefined || Math.abs(price - expected) <=
              1e-8 * Math.max(Math.abs(price), Math.abs(expected));
          }))
        throw new Error("Недостоверные исходные опоры Box");
      boxCampaigns.set(trade_id, side);
      box_geometry = { formation_id: g.formation_id as string, timeframe: tf,
        a_time_ms: a, b_time_ms: b, a_price: ap, b_price: bp, f1, f1618, f2618 };
    } else if (e.box_geometry !== undefined) throw new Error("Геометрия Box вне исходного события");
    if (typeof trade_id === "string" &&
        trade_id.startsWith("SIMULATION:" + id + ":IKIGAI_BOX:") &&
        (kind === "ENTRY_SIGNAL" || kind === "ENTRY_FILLED" || kind === "EXIT_FILLED")) {
      const acceptedSide = boxCampaigns.get(trade_id);
      if (acceptedSide === undefined || side !== acceptedSide)
        throw new Error("Исполнение Box без подтверждённой кампании");
    }
    const net_usdt = e.net_usdt;
    const pnl_percent = e.pnl_percent;
    if (net_usdt !== undefined || pnl_percent !== undefined) {
      const decimal = /^[+-]?(?:0|[1-9]\d*)(?:\.\d+)?$/;
      if (kind !== "EXIT_FILLED" ||
          typeof net_usdt !== "string" || typeof pnl_percent !== "string" ||
          !decimal.test(net_usdt) || !decimal.test(pnl_percent) ||
          !Number.isFinite(Number(net_usdt)) || !Number.isFinite(Number(pnl_percent)))
        throw new Error("Недостоверный финансовый результат виртуального выхода");
    }
    return {
      source: "SIMULATION", simulation_run_id: id, kind, sequence, time_ms,
      ...(candle ? { candle } : {}),
      ...(dmi ? { dmi } : {}),
      ...(box_geometry ? { box_geometry } : {}),
      ...(side ? { side } : {}),
      ...(trade_id ? { trade_id } : {}),
      ...(isWedge ? { candidate_id: candidate_id as string,
        pattern: pattern as "Falling Wedge" | "Rising Wedge" } : {}),
      ...(net_usdt !== undefined ? { net_usdt: net_usdt as string,
        pnl_percent: pnl_percent as string } : {}),
      ...(e.reason !== undefined ? { reason: e.reason } : {}),
      ...(e.price !== undefined ? { price: parseOptionalNumber(e.price, "price") } : {}),
      ...(e.stop !== undefined ? { stop: parseOptionalNumber(e.stop, "stop") } : {}),
      ...(e.take !== undefined ? { take: parseOptionalNumber(e.take, "take") } : {}),
    };
  });
  const geometry_warmup_hours = object.geometry_warmup_hours === undefined
    ? undefined : positiveInteger(object.geometry_warmup_hours, "geometry_warmup_hours");
  if (geometry_warmup_hours !== undefined && (mode !== "MARKET_ONLY" || geometry_warmup_hours > 72)) {
    throw new Error("Неверная предыстория геометрии");
  }
  // Strictly CLOSED H1 context preceding the first displayed M5, never
  // arbitrary extra market events and never a future look-ahead source.
  let context_1h: ReplayCandle[] | undefined;
  if (object.context_1h !== undefined) {
    if (mode !== "MARKET_ONLY" || !Array.isArray(object.context_1h) ||
        object.context_1h.length > 72 ||
        geometry_warmup_hours === undefined ||
        object.context_1h.length > geometry_warmup_hours) {
      throw new Error("Недостоверная часовая предыстория");
    }
    const firstVisible = events.find(event => event.kind === "CANDLE_CLOSED")?.candle?.start_ms;
    if (firstVisible === undefined) throw new Error("Нет начальной рыночной свечи");
    let priorEnd = -1;
    context_1h = object.context_1h.map(raw => {
      const item = record(raw);
      const bar = {
        start_ms: positiveInteger(item.start_ms, "context H1 start"),
        end_ms: positiveInteger(item.end_ms, "context H1 end"),
        open: safeNumber(item.open, "context H1 open"),
        high: safeNumber(item.high, "context H1 high"),
        low: safeNumber(item.low, "context H1 low"),
        close: safeNumber(item.close, "context H1 close"),
        volume: safeNumber(item.volume, "context H1 volume"),
      };
      if (bar.start_ms % 3_600_000 !== 0 ||
          bar.end_ms !== bar.start_ms + 3_600_000 ||
          (priorEnd >= 0 && bar.start_ms !== priorEnd) ||
          bar.start_ms < firstVisible - 72 * 3_600_000 ||
          bar.end_ms > firstVisible ||
          bar.low <= 0 || bar.volume < 0 ||
          bar.low > Math.min(bar.open, bar.close) ||
          bar.high < Math.max(bar.open, bar.close)) {
        throw new Error("Часовая предыстория содержит будущую или неполную свечу");
      }
      priorEnd = bar.end_ms;
      return bar;
    });
  }
  // Geometry is a separate, read-only candidate layer, not order events.
  // Reject any line whose anchors or publication time lie beyond the archive.
  let geometry: ReplayGeometry[] | undefined;
  if (object.geometry !== undefined) {
    if (mode !== "MARKET_ONLY" || !Array.isArray(object.geometry) || object.geometry.length > 100_000) {
      throw new Error("Геометрия разрешена только для рынка SIMULATION");
    }
    let previousAvailable = -1;
    geometry = object.geometry.map((raw) => {
      const item = record(raw);
      const kind = item.kind;
      if (kind !== "MAIN_1H" && kind !== "TARGET_1H" && kind !== "REFERENCE_5M") {
        throw new Error("Неверный вид трендовой линии");
      }
      const side = item.side;
      if (side !== "BULL" && side !== "BEAR" ||
          item.classification !== "UNVALIDATED_GEOMETRY_ONLY") {
        throw new Error("Нельзя выдавать непроверенную геометрию за торговый сигнал");
      }
      const available_at_ms = positiveInteger(item.available_at_ms, "available_at_ms");
      const from_ms = positiveInteger(item.from_ms, "from_ms");
      const to_ms = positiveInteger(item.to_ms, "to_ms");
      const trend_version = positiveInteger(item.trend_version, "trend_version");
      const from_price = safeNumber(item.from_price, "from_price");
      const to_price = safeNumber(item.to_price, "to_price");
      if (
        available_at_ms < previousAvailable ||
        from_ms >= to_ms || to_ms >= available_at_ms ||
        available_at_ms > previousTime ||
        trend_version > available_at_ms ||
        from_price <= 0 || to_price <= 0
      ) {
        throw new Error("Трендовая линия использует неизвестное будущее");
      }
      previousAvailable = available_at_ms;
      return {
        kind, side, available_at_ms, from_ms, to_ms, from_price, to_price,
        trend_version, classification: "UNVALIDATED_GEOMETRY_ONLY" as const,
      };
    });
  }
  // A confirmed purple prior is a separate immutable causal event. It must
  // match a real previously published H1 main-line wick and a closed M5 time.
  // Old saved archives without it still use the legacy reconstruction below.
  let hourly_prior_updates: ReplayPriorLevel[] | undefined;
  if (object.hourly_prior_updates !== undefined) {
    if (mode !== "MARKET_ONLY" || !Array.isArray(object.hourly_prior_updates) ||
        object.hourly_prior_updates.length > 10_000 || !geometry) {
      throw new Error("Недостоверная история фиолетового приора");
    }
    const completedTimes = new Set(events.filter(event =>
      event.kind === "CANDLE_CLOSED").map(event => event.time_ms));
    let lastAvailable = -1;
    const knownAnchors = geometry.filter(line => line.kind === "MAIN_1H");
    hourly_prior_updates = object.hourly_prior_updates.map(raw => {
      const item = record(raw);
      const side = item.side;
      const at_ms = positiveInteger(item.at_ms, "prior at_ms");
      const available_at_ms = positiveInteger(item.available_at_ms, "prior available_at_ms");
      const trend_version = positiveInteger(item.trend_version, "prior trend_version");
      const price = safeNumber(item.price, "prior price");
      if (item.kind !== "H1_PRIOR_CONFIRMED" ||
          item.classification !== "UNVALIDATED_GEOMETRY_ONLY" ||
          (side !== "BULL" && side !== "BEAR") || price <= 0 ||
          at_ms >= available_at_ms || !completedTimes.has(available_at_ms) ||
          available_at_ms <= lastAvailable ||
          trend_version > available_at_ms ||
          !knownAnchors.some(line => line.side === side &&
            line.to_ms === at_ms && line.to_price === price &&
            line.available_at_ms <= available_at_ms)) {
        throw new Error("Приор не подтверждён закрытой свечой и H1-опорой");
      }
      lastAvailable = available_at_ms;
      return { side, at_ms, available_at_ms, price, trend_version };
    });
  }
  // The Python kernel is the authority for H1 reversal. The importer
  // independently validates each claimed break against the frozen purple
  // prior, a COMPLETE closed H1, and the first observed next-hour M5 OPEN.
  // An explicit empty array means no breaks, not a license to guess them.
  let hourly_prior_breaks: ReplayPriorBreak[] | undefined;
  if (object.hourly_prior_breaks !== undefined) {
    if (mode !== "MARKET_ONLY" || !Array.isArray(object.hourly_prior_breaks) ||
        object.hourly_prior_breaks.length > 10_000 ||
        hourly_prior_updates === undefined || !geometry) {
      throw new Error("Недостоверная история слома H1-приора");
    }
    const byOpen = new Map(events.filter(e => e.kind === "CANDLE_CLOSED")
      .map(e => [e.candle!.start_ms, e.candle!] as const));
    const hours = [...(context_1h ?? []), ...completeHourlyCandles(
      events.filter(e => e.kind === "CANDLE_CLOSED").map(e => e.candle!),
    )];
    const byHourStart = new Map(hours.map(hour => [hour.start_ms, hour]));
    let lastBreakAt = -1;
    const brokenMovements = new Set<string>();
    hourly_prior_breaks = object.hourly_prior_breaks.map(raw => {
      const item = record(raw);
      const confirmed_at_ms = positiveInteger(item.confirmed_at_ms, "H1 break confirmed");
      const hourly_close_ms = positiveInteger(item.hourly_close_ms, "H1 close");
      const next_hour_open_ms = positiveInteger(item.next_hour_open_ms, "next H1 open");
      const prior_at_ms = positiveInteger(item.prior_at_ms, "prior wick");
      const trend_version = positiveInteger(item.trend_version, "prior version");
      const prior_price = safeNumber(item.prior_price, "prior break price");
      const previous_side = item.previous_side;
      const new_side = item.new_side;
      const bar = byOpen.get(next_hour_open_ms);
      const previous = byHourStart.get(hourly_close_ms - 3_600_000);
      const frozen = hourly_prior_updates!.filter(level =>
        level.available_at_ms <= hourly_close_ms - 3_600_000).at(-1);
      const parent = geometry!.find(line =>
        line.kind === "MAIN_1H" &&
        line.trend_version === trend_version &&
        line.to_ms === prior_at_ms && line.to_price === prior_price &&
        line.side === previous_side && line.available_at_ms <= hourly_close_ms);
      const movement = parent
        ? `${parent.side}:${parent.from_ms}:${parent.from_price}` : "";
      if (item.kind !== "PRIOR_CLOSE_NEXT_OPEN" ||
          (previous_side !== "BULL" && previous_side !== "BEAR") ||
          new_side !== (previous_side === "BULL" ? "BEAR" : "BULL") ||
          prior_price <= 0 || hourly_close_ms % 3_600_000 !== 0 ||
          next_hour_open_ms !== hourly_close_ms ||
          confirmed_at_ms !== next_hour_open_ms + 300_000 ||
          confirmed_at_ms <= lastBreakAt || !bar ||
          bar.end_ms !== confirmed_at_ms || !previous ||
          previous.end_ms !== hourly_close_ms || !frozen || !parent ||
          frozen.at_ms !== prior_at_ms || frozen.price !== prior_price ||
          frozen.trend_version !== trend_version ||
          frozen.side !== previous_side ||
          !(previous_side === "BULL"
            ? previous.close < prior_price && bar.open < prior_price
            : previous.close > prior_price && bar.open > prior_price) ||
          brokenMovements.has(movement)) {
        throw new Error("Слом H1 не подтверждён закрытием и следующим OPEN");
      }
      lastBreakAt = confirmed_at_ms;
      brokenMovements.add(movement);
      return { kind: "PRIOR_CLOSE_NEXT_OPEN" as const, confirmed_at_ms,
        previous_side, new_side: new_side as ReplayPriorBreak["new_side"],
        prior_price, prior_at_ms, trend_version, hourly_close_ms, next_hour_open_ms };
    });
  }
  // M5 retirement is a separate causal event, never a ghost line or signal.
  // Validate it against the ACTUAL previously known line and candle OPEN.
  let reference_5m_retirements: ReplayReferenceRetirement[] | undefined;
  if (object.reference_5m_retirements !== undefined) {
    if (mode !== "MARKET_ONLY" || !Array.isArray(object.reference_5m_retirements) ||
        object.reference_5m_retirements.length > 100_000 || !geometry) {
      throw new Error("Недостоверный архив отмен синих M5");
    }
    const byStart = new Map(events.filter(e => e.kind === "CANDLE_CLOSED")
      .map(e => [e.candle!.start_ms, e.candle!] as const));
    let previousTime = -1;
    const seen = new Set<string>();
    reference_5m_retirements = object.reference_5m_retirements.map(raw => {
      const item = record(raw);
      const time_ms = positiveInteger(item.time_ms, "blue retirement time");
      const open_ms = positiveInteger(item.open_ms, "blue retirement open");
      const blue_available_at_ms = positiveInteger(item.blue_available_at_ms, "blue available");
      const trend_version = positiveInteger(item.trend_version, "blue trend version");
      const bar = byStart.get(open_ms);
      const matches = geometry!.filter(line =>
        line.kind === "REFERENCE_5M" &&
        line.available_at_ms === blue_available_at_ms &&
        line.trend_version === trend_version &&
        line.available_at_ms <= open_ms);
      const line = matches.at(-1);
      const key = `${blue_available_at_ms}:${trend_version}`;
      if (item.kind !== "REFERENCE_5M_OPEN_BREAK" ||
          !bar || bar.end_ms !== time_ms || bar.end_ms - open_ms !== 300_000 ||
          time_ms <= previousTime || time_ms > events.at(-1)!.time_ms ||
          !line || seen.has(key)) {
        throw new Error("Несогласованная M5 отмена или будущая свеча");
      }
      const level = line.from_price + (line.to_price - line.from_price) *
        (open_ms - line.from_ms) / (line.to_ms - line.from_ms);
      const crossed = line.side === "BULL" ? bar.open > level : bar.open < level;
      if (!crossed) throw new Error("Синяя M5 отменена без открытия за линией");
      previousTime = time_ms;
      seen.add(key);
      return { kind: "REFERENCE_5M_OPEN_BREAK" as const,
        time_ms, open_ms, blue_available_at_ms, trend_version };
    });
  }
  // H-017: evaluate known blue-line OPENs, but never turn previews into fills.
  let h017_blue_risk_previews: H017BlueRiskPreview[] | undefined;
  if (object.h017_blue_risk_previews !== undefined) {
    if (mode !== "MARKET_ONLY" || !Array.isArray(object.h017_blue_risk_previews) ||
        object.h017_blue_risk_previews.length > 100_000) {
      throw new Error("H-017 допускается только для рыночной SIMULATION");
    }
    const closedByStart = new Map(events.filter(e => e.kind === "CANDLE_CLOSED")
      .map(e => [e.candle!.start_ms, e.candle!] as const));
    const active = new Map<ReplayGeometry["kind"], ReplayGeometry>();
    let lineIndex = 0;
    let previousOpen = -1;
    const projected = (line: ReplayGeometry, at: number) =>
      line.from_price + (line.to_price - line.from_price) *
        (at - line.from_ms) / (line.to_ms - line.from_ms);
    const closeEnough = (x: number, y: number) =>
      Math.abs(x - y) <= (1 + Math.abs(y)) * 1e-9; // Decimal -> JS tolerance, not a market filter
    h017_blue_risk_previews = object.h017_blue_risk_previews.map(raw => {
      const item = record(raw);
      const open_ms = positiveInteger(item.open_ms, "H-017 open_ms");
      const time_ms = positiveInteger(item.time_ms, "H-017 time_ms");
      const trend_version = positiveInteger(item.trend_version, "H-017 trend_version");
      const blue_available_at_ms = positiveInteger(item.blue_available_at_ms, "H-017 blue available");
      const entry_price = safeNumber(item.entry_price, "H-017 entry");
      const blue_price = safeNumber(item.blue_price, "H-017 reference");
      const target_price = safeNumber(item.target_price, "H-017 target");
      const side = item.side;
      const risk_status = item.risk_status;
      const candle = closedByStart.get(open_ms);
      if (item.source !== "SIMULATION" || item.kind !== "BLUE_5M_OPEN" ||
          item.classification !== "UNVALIDATED_GEOMETRY_ONLY" ||
          (side !== "LONG" && side !== "SHORT") ||
          (risk_status !== "RISK_PASS" && risk_status !== "RISK_BELOW_1R") ||
          !candle || candle.end_ms !== time_ms || open_ms <= previousOpen ||
          time_ms > previousTime || entry_price <= 0 || blue_price <= 0 ||
          target_price <= 0 || blue_available_at_ms > open_ms || trend_version > open_ms ||
          !closeEnough(entry_price, candle.open) || item.trade_id !== undefined) {
        throw new Error("Недостоверный H-017 кандидат или будущая свеча");
      }
      previousOpen = open_ms;
      while (geometry && lineIndex < geometry.length &&
          geometry[lineIndex].available_at_ms <= open_ms) {
        const line = geometry[lineIndex++];
        active.set(line.kind, line);
      }
      const blue = active.get("REFERENCE_5M");
      const main = active.get("MAIN_1H");
      const target = active.get("TARGET_1H");
      const trendSide = side === "LONG" ? "BULL" : "BEAR";
      if (!blue || !main || !target || blue.side !== trendSide ||
          main.side !== trendSide || target.side !== trendSide ||
          main.trend_version !== trend_version ||
          target.trend_version !== trend_version ||
          blue.trend_version !== trend_version ||
          !closeEnough(projected(blue, open_ms), blue_price) ||
          !closeEnough(projected(target, open_ms), target_price) ||
          (side === "LONG" ? entry_price <= blue_price : entry_price >= blue_price)) {
        throw new Error("Кандидат H-017 не соответствует известной геометрии");
      }
      const reward = side === "LONG" ? target_price - entry_price : entry_price - target_price;
      const risk = entry_price * 0.007;
      const qualifies = reward + 1e-9 * (1 + entry_price) >= risk;
      if ((risk_status === "RISK_PASS") !== qualifies) {
        throw new Error("Неверная проверка H-017 по 1:1");
      }
      if (risk_status === "RISK_PASS") {
        const stop_price = safeNumber(item.stop_price, "H-017 stop");
        const quantity = safeNumber(item.quantity, "H-017 quantity");
        const fixedStop = entry_price * (side === "LONG" ? 0.993 : 1.007);
        if (!closeEnough(stop_price, fixedStop) || quantity <= 0 ||
            quantity > 10 / entry_price + 1e-9) {
          throw new Error("Неверная проверка H-017 0,7% или 10 USDT");
        }
        return { source: "SIMULATION", kind: "BLUE_5M_OPEN",
          classification: "UNVALIDATED_GEOMETRY_ONLY" as const,
          time_ms, open_ms, trend_version, blue_available_at_ms, side,
          entry_price, blue_price, target_price, risk_status, stop_price, quantity };
      }
      if (item.stop_price !== undefined || item.quantity !== undefined) {
        throw new Error("Отклонённый H-017 кандидат не может быть исполнением");
      }
      return { source: "SIMULATION", kind: "BLUE_5M_OPEN",
        classification: "UNVALIDATED_GEOMETRY_ONLY" as const,
        time_ms, open_ms, trend_version, blue_available_at_ms, side,
        entry_price, blue_price, target_price, risk_status };
    });
  }
  // Separate research-only OHLC touch/reaction observations; NEVER trade events.
  let observations: ReplayObservation[] | undefined;
  if (object.observations !== undefined) {
    if (mode !== "MARKET_ONLY" || !Array.isArray(object.observations) ||
        object.observations.length > 100_000) {
      throw new Error("Наблюдения трендовой разрешены только в рыночной SIMULATION");
    }
    const closedBars = new Map(events.filter(e => e.kind === "CANDLE_CLOSED")
      .map(e => [e.time_ms, e.candle!] as const));
    let lastTime = -1;
    let geometryIndex = 0;
    let activeMain: ReplayGeometry | undefined;
    const touches = new Set<string>();
    // Each observation must refer to the currently visible, frozen 1H line.
    // Streaming merge is O(candles + lines + observations), not quadratic.
    const projected = (line: ReplayGeometry, at_ms: number) =>
      line.from_price + (line.to_price - line.from_price) *
        (at_ms - line.from_ms) / (line.to_ms - line.from_ms);
    observations = object.observations.map(item => {
      const observation = record(item);
      const kind = observation.kind;
      const side = observation.side;
      const time_ms = positiveInteger(observation.time_ms, "observation.time_ms");
      const trend_version = positiveInteger(observation.trend_version, "trend_version");
      const price = safeNumber(observation.price, "observation.price");
      const line_price = safeNumber(observation.line_price, "line_price");
      if ((kind !== "MAIN_1H_TOUCH" && kind !== "MAIN_1H_REACTION") ||
          (side !== "BULL" && side !== "BEAR") ||
          observation.classification !== "UNVALIDATED_GEOMETRY_ONLY" ||
          !closedBars.has(time_ms) || time_ms < lastTime ||
          trend_version > time_ms - 300_000 || price <= 0 || line_price <= 0) {
        throw new Error("Недостоверное или будущее наблюдение линии");
      }
      while (geometry && geometryIndex < geometry.length &&
          geometry[geometryIndex].available_at_ms <= time_ms) {
        const line = geometry[geometryIndex++];
        if (line.kind === "MAIN_1H") activeMain = line;
      }
      const bar = closedBars.get(time_ms)!;
      if (!activeMain || activeMain.trend_version !== trend_version ||
          activeMain.side !== side || activeMain.trend_version > bar.start_ms ||
          bar.end_ms - bar.start_ms !== 300_000) {
        throw new Error("Наблюдение не связано с известной часовой линией 1–3");
      }
      const atOpen = projected(activeMain, bar.start_ms);
      const atClose = projected(activeMain, bar.end_ms);
      // Decimal-to-JS serialization tolerance, NOT a market/entry threshold.
      if (price !== bar.close ||
          Math.abs(line_price - atClose) > (1 + Math.abs(atClose)) * 1e-9) {
        throw new Error("Наблюдение не совпадает с закрытой свечой или трендовой");
      }
      lastTime = time_ms;
      const key = (stamp: number) => `${stamp}:${trend_version}:${side}`;
      if (kind === "MAIN_1H_TOUCH") {
        if (observation.touch_time_ms !== undefined) throw new Error("Касание содержит чужое время");
        if (bar.low > Math.min(atOpen, atClose) || bar.high < Math.max(atOpen, atClose) ||
            (side === "BULL" ? bar.close < atClose : bar.close > atClose)) {
          throw new Error("Касание не подтверждается OHLC и часовой трендовой");
        }
        touches.add(key(time_ms));
        return { kind, side, time_ms, price, line_price, trend_version,
          classification: "UNVALIDATED_GEOMETRY_ONLY" as const };
      }
      const touch_time_ms = positiveInteger(observation.touch_time_ms, "touch_time_ms");
      if (touch_time_ms !== bar.start_ms || !touches.has(key(touch_time_ms))) {
        throw new Error("Реакция без предыдущего подтверждённого касания");
      }
      const prior = closedBars.get(touch_time_ms);
      if (!prior || !(side === "BULL" ? bar.close > prior.close && bar.close > atClose :
          bar.close < prior.close && bar.close < atClose)) {
        throw new Error("Движение от трендовой не подтверждается закрытыми свечами");
      }
      return { kind, side, time_ms, touch_time_ms, price, line_price, trend_version,
        classification: "UNVALIDATED_GEOMETRY_ONLY" as const };
    });
  }
  // Wilder DMI is a read-only series aligned 1:1 with fully closed
  // market candles. An old JSON archive without DMI remains readable.
  let dmi_5m: ReplayDmi | undefined;
  if (object.dmi_5m !== undefined) {
    if (mode !== "MARKET_ONLY" && !(mode === "STRATEGY" && object.demo === true)) {
      throw new Error("ADX разрешён только для локальной истории и демо SIMULATION");
    }
    const rawDmi = record(object.dmi_5m);
    const closedEvents = events.filter((event) => event.kind === "CANDLE_CLOSED");
    if (rawDmi.source !== "SIMULATION" || rawDmi.timeframe !== "5m" ||
        !Array.isArray(rawDmi.points) || rawDmi.points.length !== closedEvents.length) {
      throw new Error("ADX не совпадает с последовательностью закрытых свечей");
    }
    const di_length = positiveInteger(rawDmi.di_length, "di_length");
    const adx_smoothing = positiveInteger(rawDmi.adx_smoothing, "adx_smoothing");
    if (di_length < 2 || di_length > 200 || adx_smoothing < 2 || adx_smoothing > 200) {
      throw new Error("Неверные периоды ADX");
    }
    const parseDmiNumber = (value: unknown, field: string): number | null => {
      if (value === null) return null;
      const number = safeNumber(value, field);
      if (number < 0 || number > 100) throw new Error("ADX / DI вне диапазона 0–100");
      return number;
    };
    const points: ReplayDmiPoint[] = rawDmi.points.map((point, index) => {
      const raw = record(point);
      const time_ms = positiveInteger(raw.time_ms, "DMI time_ms");
      if (time_ms !== closedEvents[index].time_ms) {
        throw new Error("ADX использует незакрытую, будущую или чужую свечу");
      }
      const plus_di = parseDmiNumber(raw.plus_di, "+DI");
      const minus_di = parseDmiNumber(raw.minus_di, "-DI");
      const adx = parseDmiNumber(raw.adx, "ADX");
      if ((plus_di === null) !== (minus_di === null) ||
          (index < di_length) !== (plus_di === null) ||
          (index < di_length + adx_smoothing - 1) !== (adx === null)) {
        throw new Error("ADX нарушает последовательность прогрева Wilder");
      }
      return { time_ms, plus_di, minus_di, adx };
    });
    // Check claimed crossings against the numeric closed-candle series.
    // They corroborate geometry; they are never entries, fills, or vetoes.
    const verifiedPoints: ReplayDmiPoint[] = points.map((point, index) => {
      const raw = record((rawDmi.points as unknown[])[index]);
      if (raw.crossings === undefined) return point; // Older archive format.
      if (!Array.isArray(raw.crossings) || raw.crossings.length > 6) {
        throw new Error("Недостоверные пересечения ADX/DMI");
      }
      const expected: ReplayDmiCrossing[] = [];
      const prev = points[index - 1];
      if (prev) {
        for (const side of ["PLUS", "MINUS"] as const) {
          const before = side === "PLUS" ? prev.plus_di : prev.minus_di;
          const after = side === "PLUS" ? point.plus_di : point.minus_di;
          if (before === null || after === null) continue;
          const comparators: Array<[ReplayDmiCrossing["comparator"], number | null, number | null]> = [
            ["OPPOSITE_DI", side === "PLUS" ? prev.minus_di : prev.plus_di,
              side === "PLUS" ? point.minus_di : point.plus_di],
            ["LEVEL_20", 20, 20],
            ["ADX", prev.adx, point.adx],
          ];
          for (const [comparator, beforeRef, afterRef] of comparators) {
            if (beforeRef === null || afterRef === null) continue;
            const direction = before <= beforeRef && after > afterRef ? "UP" :
              before >= beforeRef && after < afterRef ? "DOWN" : null;
            if (direction) expected.push({ time_ms: point.time_ms, side, direction, comparator });
          }
        }
      }
      const crossings: ReplayDmiCrossing[] = raw.crossings.map(value => {
        const item = record(value);
        if ((item.side !== "PLUS" && item.side !== "MINUS") ||
            (item.direction !== "UP" && item.direction !== "DOWN") ||
            (item.comparator !== "OPPOSITE_DI" && item.comparator !== "ADX" &&
              item.comparator !== "LEVEL_20")) {
          throw new Error("Недостоверные пересечения ADX/DMI");
        }
        return {
          time_ms: positiveInteger(item.time_ms, "crossing.time_ms"),
          side: item.side, direction: item.direction, comparator: item.comparator,
        };
      });
      if (crossings.length !== expected.length ||
          crossings.some((cross, i) => cross.time_ms !== expected[i].time_ms ||
            cross.side !== expected[i].side ||
            cross.direction !== expected[i].direction ||
            cross.comparator !== expected[i].comparator)) {
        throw new Error("Пересечение ADX/DMI не совпадает с закрытыми значениями");
      }
      return { ...point, crossings };
    });
    dmi_5m = { source: "SIMULATION", timeframe: "5m", di_length, adx_smoothing, points: verifiedPoints };
  }
  let scanner_research: PublicScannerResearch | undefined;
  let scanner_observations: PublicScannerObservation[] | undefined;
  if (object.scanner_research !== undefined || object.scanner_observations !== undefined) {
    if (mode !== "MARKET_ONLY" || object.demo === true ||
        object.market_data_source !== "BYBIT_PUBLIC_KLINE" ||
        !Array.isArray(object.scanner_observations) ||
        object.scanner_observations.length > 512 || events.length > 288)
      throw new Error("Неверный источник исследовательского Scanner");
    const settings = record(object.scanner_research);
    const choices = settings.detectors;
    const supported = ["WEDGE_RISING", "WEDGE_FALLING", "IKIGAI_BOX"];
    if (settings.scope !== "PUBLIC_M5_OBSERVATIONS_NO_ROBOT_EXECUTION" ||
        settings.configuration !== "RESEARCH_HUNTER_SCORE50_NATIVE_WEDGE_AND_BOX" ||
        !Array.isArray(choices) || choices.length === 0 || choices.length > 3 ||
        new Set(choices).size !== choices.length ||
        choices.some(choice => !supported.includes(choice as string)))
      throw new Error("Неподтверждённый выбор локального детектора");
    const detectors = choices as PublicScannerObservation["strategy"][];
    const sourceBars = new Map(events.filter(e => e.kind === "CANDLE_CLOSED")
      .map(e => [e.candle!.start_ms, e.candle!] as const));
    const observed = new Set<string>();
    let lastAvailable = -1;
    scanner_observations = object.scanner_observations.map(raw => {
      const o = record(raw);
      const strategy = o.strategy as PublicScannerObservation["strategy"];
      const at = positiveInteger(o.available_at_ms, "scanner.available_at_ms");
      const sourceStart = positiveInteger(o.source_candle_start_ms, "scanner.source_candle");
      const bar = sourceBars.get(sourceStart);
      const price = safeNumber(o.close_price, "scanner.close_price");
      if (!detectors.includes(strategy) || o.timeframe !== "5m" ||
          !bar || bar.end_ms !== at || at < lastAvailable ||
          price !== bar.close || price <= 0 ||
          typeof o.signal_id !== "string" || o.signal_id.length > 150 ||
          typeof o.reason !== "string" || o.reason.length > 240)
        throw new Error("Scanner observation не соответствует закрытой M5");
      lastAvailable = at;
      const key = strategy + ":" + o.signal_id;
      if (observed.has(key)) throw new Error("Дубликат Scanner observation");
      observed.add(key);
      if (strategy === "IKIGAI_BOX") {
        const begin = positiveInteger(o.box_start_ms, "box.start_ms");
        const end = positiveInteger(o.box_end_ms, "box.end_ms");
        const low = safeNumber(o.box_low, "box.low");
        const high = safeNumber(o.box_high, "box.high");
        if (o.pattern !== "Ikigai Box" || o.status !== "CONFIRMED_STRUCTURE_ONLY" ||
            !/^5m:(LONG|SHORT):[0-9]+:[0-9]+$/.test(o.signal_id) ||
            (o.side !== "LONG" && o.side !== "SHORT") ||
            !sourceBars.has(begin) || !sourceBars.has(end) || begin > end ||
            end >= at || low <= 0 || high < low || o.score !== undefined)
          throw new Error("Неверная подтверждённая Box-геометрия");
        return { strategy, timeframe: "5m" as const, pattern: "Ikigai Box" as const,
          signal_id: o.signal_id, available_at_ms: at, source_candle_start_ms: sourceStart,
          close_price: price, status: "CONFIRMED_STRUCTURE_ONLY" as const,
          reason: o.reason, side: o.side, box_start_ms: begin, box_end_ms: end,
          box_low: low, box_high: high };
      }
      const expectedPattern = strategy === "WEDGE_FALLING" ? "Falling Wedge" : "Rising Wedge";
      const score = safeNumber(o.score, "wedge.score");
      if (o.pattern !== expectedPattern ||
          o.status !== "FILTER_APPROVED" && o.status !== "FILTER_REJECTED" ||
          !/^[0-9]+:[0-9]+$/.test(o.signal_id) ||
          !(score >= 0 && score <= 100) ||
          o.side !== undefined || o.box_start_ms !== undefined ||
          o.box_end_ms !== undefined || o.box_low !== undefined ||
          o.box_high !== undefined)
        throw new Error("Неверное исходное наблюдение клина");
      return { strategy, timeframe: "5m" as const, pattern: expectedPattern,
        signal_id: o.signal_id, available_at_ms: at, source_candle_start_ms: sourceStart,
        close_price: price, status: o.status, reason: o.reason, score };
    });
    scanner_research = { scope: "PUBLIC_M5_OBSERVATIONS_NO_ROBOT_EXECUTION",
      detectors, configuration: "RESEARCH_HUNTER_SCORE50_NATIVE_WEDGE_AND_BOX" };
  }
  return {
    source: "SIMULATION", simulation_run_id: id, events, demo: object.demo === true,
    ...(mode ? { mode } : {}),
    ...(mode === "MARKET_ONLY" || verifiedStrategy ? {
      symbol: object.symbol as string,
      timeframe: "5m" as const,
      market_data_source: object.market_data_source as
        "BYBIT_PUBLIC_KLINE" | "BYBIT_OFFICIAL_PUBLIC_TRADES_DERIVED_5M",
    } : {}),
    ...(geometry ? { geometry } : {}),
    ...(hourly_prior_updates ? { hourly_prior_updates } : {}),
    ...(hourly_prior_breaks ? { hourly_prior_breaks } : {}),
    ...(reference_5m_retirements ? { reference_5m_retirements } : {}),
    ...(observations ? { observations } : {}),
    ...(h017_blue_risk_previews ? { h017_blue_risk_previews } : {}),
    ...(geometry_warmup_hours !== undefined ? { geometry_warmup_hours } : {}),
    ...(context_1h ? { context_1h } : {}),
    ...(dmi_5m ? { dmi_5m } : {}),
    ...(scanner_research ? { scanner_research, scanner_observations } : {}),
  };
}

/** Describe only recorded Box actions. An individual fill does not prove
 * position opening, complete closure, or a retest. Shared by UI and export. */
export function simulationBoxActionLabel(event: ReplayEvent): string | undefined {
  const prefix = "SIMULATION:" + event.simulation_run_id + ":IKIGAI_BOX";
  if (event.trade_id !== prefix && !event.trade_id?.startsWith(prefix + ":"))
    return undefined;
  switch (event.kind) {
    case "BOX_ACCEPTED": return "Принята кампания Ikigai Box · исходные анкеры A/B";
    case "ENTRY_SIGNAL": return "Выставлен LIMIT сетки Box";
    case "ENTRY_FILLED": return "Исполнена заявка входа Box";
    case "EXIT_FILLED":
      return "Исполнена заявка выхода Box (" +
        (event.reason === "STOP" ? "STOP" : event.reason === "TAKE" ? "TAKE" : "выход") + ")";
    default: return undefined;
  }
}

/** Full immutable SIMULATION action report; playback cursor never deletes history.
 * Export only actions present in the source events. No fabricated orders, fees,
 * quantities, fills, positions, or PnL are inferred from price candles.
 */
export function simulationActionJournal(document: ReplayDocument) {
  const actions = document.events.filter(event => event.kind !== "CANDLE_CLOSED").map(event => ({
    event_id: `${event.simulation_run_id}:${event.sequence}`,
    simulation_run_id: event.simulation_run_id,
    sequence: event.sequence,
    time_ms: event.time_ms,
    kind: event.kind,
    ...(document.symbol ? { symbol: document.symbol } : {}),
    ...(event.trade_id ? { trade_id: event.trade_id } : {}),
    ...(event.box_geometry ? { box_geometry: event.box_geometry } : {}),
    ...(event.candidate_id ? { candidate_id: event.candidate_id, pattern: event.pattern } : {}),
    ...(event.net_usdt !== undefined ? { net_usdt: event.net_usdt, pnl_percent: event.pnl_percent } : {}),
    ...(event.side ? { side: event.side } : {}),
    ...(event.price !== undefined ? { price: event.price } : {}),
    ...(event.stop !== undefined ? { stop: event.stop } : {}),
    ...(event.take !== undefined ? { take: event.take } : {}),
    ...(event.reason ? { reason: event.reason } : {}),
    comment: simulationBoxActionLabel(event) ?? (event.kind === "BOX_ACCEPTED" ? "Принята кампания Ikigai Box · исходные анкеры A/B" :
      event.kind === "WEDGE_ACCEPTED" ? `Принят кандидат: ${event.pattern ?? ""}` :
      event.kind === "WEDGE_BREAKOUT" ? "Пробой обнаружен. Ожидается ретест" :
      event.kind === "WEDGE_RETEST" ? "Ретест подтверждён" :
      event.kind === "ENTRY_SIGNAL" ? `LIMIT по ретесту ${event.side ?? ""}` :
      event.kind === "ENTRY_FILLED" ? `Вход ${event.side ?? ""}` :
      `Выход ${event.reason ?? ""}`),
  }));
  return {
    source: "SIMULATION" as const,
    simulation_run_id: document.simulation_run_id,
    report_kind: "RECORDED_ACTIONS_ONLY" as const,
    actions,
  };
}

/** One completed M5 is one replay frame, regardless of journal row count.
 *
 * Include any events on that candle's close time (including a next-bar
 * opening action at the same timestamp); never expose a later timestamp
 * until the following candle frame. Shared by Play and Step forward.
 */
export function nextClosedCandleCursor(events: readonly ReplayEvent[], cursor: number): number {
  const length = events.length;
  const current = Math.max(0, Math.min(length, Math.floor(cursor)));
  let index = current;
  while (index < length && events[index].kind !== "CANDLE_CLOSED") index++;
  // While streaming, an action after the last received closed candle
  // belongs to an unseen future M1/M5. Do not reveal it on the chart.
  if (index === length) return current;
  const closedAt = events[index].time_ms;
  index++;
  while (index < length && events[index].time_ms === closedAt) index++;
  return index;
}

/** The UI receives ONLY the prefix requested by the virtual-time playhead. */
export function visibleReplay(events: readonly ReplayEvent[], cursor: number): VisibleReplay {
  const shown = events.slice(0, Math.max(0, Math.min(Math.floor(cursor), events.length)));
  const candles: ReplayCandle[] = [];
  const signals: ReplayEvent[] = [];
  const fills: ReplayEvent[] = [];
  const exits: ReplayEvent[] = [];
  for (const event of shown) {
    if (event.kind === "CANDLE_CLOSED" && event.candle) candles.push(event.candle);
    if (event.kind === "ENTRY_SIGNAL") signals.push(event);
    if (event.kind === "ENTRY_FILLED") fills.push(event);
    if (event.kind === "EXIT_FILLED") exits.push(event);
  }
  return {
    candles, signals, fills, exits,
    lastTimeMs: shown.length ? shown[shown.length - 1].time_ms : null,
  };
}

/** Only the latest already revealed native Box campaign. Rewind restores
 * the previous immutable grid; no PAPER overlay or future anchor is consulted. */
export function visibleSimulationBoxFibonacci(
  document: ReplayDocument, cursor: number,
): DrawingObject[] {
  if (document.mode !== "STRATEGY" || document.demo) return [];
  const event = document.events.slice(0, Math.max(0, Math.floor(cursor)))
    .reverse().find(e => e.kind === "BOX_ACCEPTED" && e.box_geometry);
  if (!event?.box_geometry || !event.trade_id) return [];
  const g = event.box_geometry;
  return [{ id: event.trade_id, type: "fibonacci", locked: true, hidden: false,
    anchors: [{logical: timeToDrawingLogical(g.a_time_ms), price: g.a_price},
      {logical: timeToDrawingLogical(g.b_time_ms), price: g.b_price}],
    style: { ...DEFAULT_DRAWING_STYLE }, referenceStroke: "solid", referenceExtendRight: true }];
}

/** Small explicit synthetic fixture; not a market backtest or owner's strategy. */
export function syntheticReplay(): ReplayDocument {
  const id = "SYNTHETIC_DEMO";
  const base = Date.UTC(2026, 10, 4, 0, 0);
  // Versioned synthetic fixture: enough closed bars for the 14/14 ADX warmup.
  // Its values are cross-checked against research.wilder_dmi in offline CI.
  const prices = [
    100, 101, 99, 102, 103, 104, 106, 107, 105, 104, 102, 101, 103, 105, 106, 105,
    103, 102, 100, 99, 101, 103, 105, 107, 109, 108, 107, 104, 101, 100, 99, 101,
    104, 107, 110, 112, 111, 109, 107, 105, 103, 106, 109, 112, 114, 113, 111, 108,
    106, 104, 103, 105, 108, 111, 115, 118, 116, 113, 110, 107, 108, 111, 114, 117,
  ];
  const events: Record<string, unknown>[] = [];
  const push = (kind: ReplayKind, time_ms: number, more: Record<string, unknown> = {}) => {
    events.push({ source: "SIMULATION", simulation_run_id: id, sequence: events.length + 1, kind, time_ms, ...more });
  };
  for (let i = 0; i < prices.length; i++) {
    const start = base + i * 300_000;
    const open = i ? prices[i - 1] : prices[0];
    const close = prices[i];
    if (i === 4) push("ENTRY_FILLED", start, {
      trade_id: "SIMULATION:" + id + ":1", side: "LONG", price: open, stop: 98, take: 108,
    });
    if (i === 8) push("EXIT_FILLED", start + 300_000, {
      trade_id: "SIMULATION:" + id + ":1", side: "LONG", price: 104, reason: "DEMO_EXIT",
    });
    push("CANDLE_CLOSED", start + 300_000, {
      candle: { start_ms: start, end_ms: start + 300_000, open, high: Math.max(open, close) + 1,
        low: Math.min(open, close) - 1, close, volume: 100 + i * 3 },
    });
    if (i === 3) push("ENTRY_SIGNAL", start + 300_000, {
      side: "LONG", price: close, stop: 98, take: 108,
    });
  }
  if (syntheticDmiFixture.values.length !== prices.length ||
      syntheticDmiFixture.di_length !== 14 || syntheticDmiFixture.adx_smoothing !== 14) {
    throw new Error("Несоответствие эталонного примера ADX");
  }
  const closedEvents = events.filter((e) => e.kind === "CANDLE_CLOSED");
  const dmi_5m = {
    source: "SIMULATION", timeframe: "5m",
    di_length: 14, adx_smoothing: 14,
    points: closedEvents.map((event, index) => ({
      time_ms: event.time_ms,
      plus_di: syntheticDmiFixture.values[index][0],
      minus_di: syntheticDmiFixture.values[index][1],
      adx: syntheticDmiFixture.values[index][2],
    })),
  };
  return parseReplayDocument({
    source: "SIMULATION", simulation_run_id: id, mode: "STRATEGY",
    events, demo: true, dmi_5m,
  });
}

/**
 * Purple prior at a confirmed H1 MAIN touch. An updated MAIN line is not
 * sufficient to move the level: after the newer touch, price must establish
 * a NEW directional extreme (lower LOW for BEAR, higher HIGH for BULL).
 * Until then the old purple level remains authoritative. All comparisons
 * use CLOSED M5 bars available at each line's confirmation timestamp.
 *
 * These are retrospective visual annotations ONLY, not entry signals.
 */
export function visiblePriorLevels(
  document: ReplayDocument, closedTimeMs: number | null,
): ReplayPriorLevel[] {
  if (document.mode !== "MARKET_ONLY" || closedTimeMs === null) return [];
  if (document.hourly_prior_updates !== undefined) {
    const result = document.hourly_prior_updates
      .filter(item => item.available_at_ms <= closedTimeMs)
      .map(item => ({ ...item }));
    for (let i = 0; i + 1 < result.length; i++) {
      result[i].superseded_at_ms = result[i + 1].available_at_ms;
    }
    return result;
  }
  // An M5 wick in a still-forming H1 cannot move an hourly prior. Build
  // full H1 candles only; a gap/partial hour supplies no evidence.
  const knownM5 = document.events.filter(event =>
    event.kind === "CANDLE_CLOSED" && event.time_ms <= closedTimeMs,
  ).map(event => event.candle!);
  const hours = [...(document.context_1h ?? []), ...completeHourlyCandles(knownM5)];
  const mainLines = (document.geometry ?? []).filter(line =>
    line.kind === "MAIN_1H" && line.available_at_ms <= closedTimeMs);
  const proposals: ReplayPriorLevel[] = [];
  let movement = "";
  let latestTouch = -1;
  const seenTouches = new Set<string>();
  for (const line of mainLines) {
    // The first wick is immutable throughout one movement. A different
    // first anchor or direction is a new movement, not an H1 revision.
    const identity = `${line.side}:${line.from_ms}:${line.from_price}`;
    if (identity !== movement) {
      movement = identity;
      latestTouch = line.to_ms;
      seenTouches.clear();
      proposals.push({
        side: line.side, at_ms: line.to_ms, price: line.to_price,
        available_at_ms: line.available_at_ms, trend_version: line.trend_version,
      });
      seenTouches.add(`${line.to_ms}:${line.to_price}`);
      continue;
    }
    // A revised slope at the SAME H1 touch cannot mint a fresh prior.
    const touchKey = `${line.to_ms}:${line.to_price}`;
    if (line.to_ms <= latestTouch || seenTouches.has(touchKey)) continue;
    latestTouch = line.to_ms;
    seenTouches.add(touchKey);
    // Compare the post-touch H1 extreme to the trend's prior H1 extreme.
    // Without complete archived history back to the movement's first
    // anchor, that comparison is not provable: retain the existing prior.
    if (!hours.length || hours[0].start_ms > line.from_ms) continue;
    const before = hours.filter(bar =>
      bar.start_ms >= line.from_ms && bar.start_ms < line.to_ms &&
      bar.end_ms <= line.available_at_ms);
    if (!before.length) continue;
    const oldExtreme = line.side === "BULL"
      ? Math.max(...before.map(bar => bar.high))
      : Math.min(...before.map(bar => bar.low));
    const confirmed = hours.find(bar =>
      bar.start_ms > line.to_ms &&
      (line.side === "BULL" ? bar.high > oldExtreme : bar.low < oldExtreme));
    if (!confirmed) continue;
    // A qualifying H1 can close AFTER the revised line was first known.
    // Record its own close as the publication time, never backdate it to
    // the touch, an M5 wick, or the geometry revision.
    const knownAt = Math.max(line.available_at_ms, confirmed.end_ms);
    if (knownAt > closedTimeMs) continue;
    proposals.push({
      side: line.side, at_ms: line.to_ms, price: line.to_price,
      available_at_ms: knownAt, trend_version: line.trend_version,
    });
  }
  // Deferred H1 confirmations may occur after newer geometry revisions.
  // Process by evidence time, retaining only directionally advanced touches.
  proposals.sort((a, b) =>
    a.available_at_ms - b.available_at_ms || a.at_ms - b.at_ms);
  const result: ReplayPriorLevel[] = [];
  for (const candidate of proposals) {
    const last = result.at(-1);
    if (last && last.side === candidate.side &&
        (candidate.at_ms <= last.at_ms ||
          (candidate.side === "BULL"
            ? candidate.price <= last.price : candidate.price >= last.price))) continue;
    if (last) last.superseded_at_ms = candidate.available_at_ms;
    result.push({ ...candidate });
  }
  return result;
}

/**
 * Evidence of the owner's close-beyond-prior / next-hour-open-beyond-prior
 * sequence. No wick-only violation, guessed threshold or unfinished H1 close.
 * The first fully closed M5 of the next H1 is the earliest replay observation
 * that exposes the new hour's actual OPEN. This is structural research only,
 * NEVER an entry/fill or licence to fabricate an opposite yellow line.
 */
export function visiblePriorBreaks(
  document: ReplayDocument, closedTimeMs: number | null,
): ReplayPriorBreak[] {
  if (document.mode !== "MARKET_ONLY" || closedTimeMs === null) return [];
  if (document.hourly_prior_breaks !== undefined) {
    return document.hourly_prior_breaks.filter(event =>
      event.confirmed_at_ms <= closedTimeMs);
  }
  const candles = document.events.filter(e => e.kind === "CANDLE_CLOSED").map(e => e.candle!);
  const result: ReplayPriorBreak[] = [];
  const emitted = new Set<string>();
  // Historical priors are immutable once published. Build them once rather
  // than recomputing the full candle/geometry history for every H1 boundary.
  const priors = visiblePriorLevels(document, closedTimeMs);
  let priorIndex = -1;
  const hourMs = 3_600_000, fiveMs = 300_000;
  for (let i = 12; i < candles.length; i++) {
    const next = candles[i];
    if (next.end_ms > closedTimeMs) break;
    if (next.start_ms % hourMs !== 0 || next.end_ms !== next.start_ms + fiveMs) continue;
    const first = candles[i - 12];
    if (first.start_ms !== next.start_ms - hourMs) continue;
    let completeHour = true;
    for (let j = 0; j < 12; j++) {
      const bar = candles[i - 12 + j];
      if (bar.start_ms !== first.start_ms + j * fiveMs ||
          bar.end_ms !== bar.start_ms + fiveMs) {
        completeHour = false;
        break;
      }
    }
    if (!completeHour) continue;
    const previousHourClose = candles[i - 1];
    // Freeze the prior at the START of the H1 that is about to close
    // beyond it. This matches the Python causal feed: a new high/low on
    // that H1 cannot retroactively move the level being broken.
    while (priorIndex + 1 < priors.length &&
           priors[priorIndex + 1].available_at_ms <= first.start_ms) {
      priorIndex++;
    }
    const prior = priorIndex >= 0 ? priors[priorIndex] : undefined;
    if (!prior) continue;
    const broken = prior.side === "BULL"
      ? previousHourClose.close < prior.price && next.open < prior.price
      : previousHourClose.close > prior.price && next.open > prior.price;
    if (!broken) continue;
    const key = [prior.side, prior.at_ms, prior.trend_version].join(":");
    if (emitted.has(key)) continue;
    emitted.add(key);
    result.push({
      kind: "PRIOR_CLOSE_NEXT_OPEN", confirmed_at_ms: next.end_ms,
      previous_side: prior.side, new_side: prior.side === "BULL" ? "BEAR" : "BULL",
      prior_price: prior.price, prior_at_ms: prior.at_ms,
      trend_version: prior.trend_version,
      hourly_close_ms: previousHourClose.end_ms, next_hour_open_ms: next.start_ms,
    });
  }
  return result;
}

/** Immutable versions retained for review after revisions and structural breaks. */
export type ReplayGeometryVersion = ReplayGeometry & {
  superseded_at_ms?: number;
  /** Confirmed cancellation, distinct from a new historical slope revision. */
  retired_at_ms?: number;
};

export function visibleGeometryHistory(
  document: ReplayDocument, closedTimeMs: number | null,
): ReplayGeometryVersion[] {
  if (document.mode !== "MARKET_ONLY" || closedTimeMs === null) return [];
  const versions: ReplayGeometryVersion[] = [];
  const latest = new Map<ReplayGeometry["kind"], number>();
  for (const line of document.geometry ?? []) {
    if (line.available_at_ms > closedTimeMs) break;
    if (line.kind === "MAIN_1H") {
      // H1 revisions invalidate children from the previous trend version,
      // even if the archive has no replacement TARGET/REFERENCE yet.
      for (const childKind of ["TARGET_1H", "REFERENCE_5M"] as const) {
        const childIndex = latest.get(childKind);
        if (childIndex !== undefined &&
            versions[childIndex].trend_version !== line.trend_version) {
          versions[childIndex].superseded_at_ms = line.available_at_ms;
          latest.delete(childKind);
        }
      }
    }
    const prev = latest.get(line.kind);
    if (prev !== undefined) versions[prev].superseded_at_ms = line.available_at_ms;
    latest.set(line.kind, versions.length);
    versions.push({ ...line });
  }
  // Publication of a revised slope changes the active VERSION, not the
  // underlying movement. Historical solid lines continue until a confirmed
  // break. Keep superseded_at_ms for chronology, but never use it as the
  // chart's cancellation time.
  const movementByVersion = new Map<number, string>();
  for (const line of versions) {
    if (line.kind === "MAIN_1H") {
      movementByVersion.set(
        line.trend_version, `${line.side}:${line.from_ms}:${line.from_price}`,
      );
    }
  }
  const movementBreaks = new Map<string, number>();
  for (const event of visiblePriorBreaks(document, closedTimeMs)) {
    const movement = movementByVersion.get(event.trend_version);
    if (movement !== undefined) {
      movementBreaks.set(movement,
        Math.min(movementBreaks.get(movement) ?? Infinity, event.confirmed_at_ms));
    }
  }
  const correctionKey = (line: ReplayGeometry) =>
    `${line.side}:${line.from_ms}:${line.from_price}`;
  const blueBreaks = new Map<string, number>();
  for (const event of document.reference_5m_retirements ?? []) {
    if (event.time_ms > closedTimeMs) break;
    const line = versions.find(candidate =>
      candidate.kind === "REFERENCE_5M" &&
      candidate.available_at_ms === event.blue_available_at_ms &&
      candidate.trend_version === event.trend_version);
    if (!line) continue;
    const key = correctionKey(line);
    blueBreaks.set(key, Math.min(blueBreaks.get(key) ?? Infinity, event.time_ms));
  }
  for (const version of versions) {
    const parentBreak = movementBreaks.get(movementByVersion.get(version.trend_version) ?? "");
    const correctionBreak = version.kind === "REFERENCE_5M"
      ? blueBreaks.get(correctionKey(version)) : undefined;
    const retired = Math.min(parentBreak ?? Infinity, correctionBreak ?? Infinity);
    if (Number.isFinite(retired)) {
      version.retired_at_ms = retired;
      version.superseded_at_ms = Math.min(version.superseded_at_ms ?? Infinity, retired);
    }
  }
  return versions;
}

/** Reveal ONLY candidate lines already confirmed at the virtual-time playhead. */
export function visibleGeometry(
  document: ReplayDocument, closedTimeMs: number | null,
): ReplayGeometry[] {
  if (closedTimeMs === null || !document.geometry) return [];
  const current = new Map<ReplayGeometry["kind"], ReplayGeometry>();
  for (const candidate of document.geometry) {
    if (candidate.available_at_ms > closedTimeMs) break;
    current.set(candidate.kind, candidate);
  }
  const main = current.get("MAIN_1H");
  // A broken trend is historical, never active while the research stream
  // waits for confirmed opposite 1--3/2--4 anchors.
  // An H1 break retires the WHOLE movement (shared original wick),
  // including versions published after the purple prior was first known.
  // A version-SHA-only comparison leaves a superseding yellow line active.
  if (main && visibleGeometryHistory(document, closedTimeMs).some(version =>
    version.kind === "MAIN_1H" &&
    version.trend_version === main.trend_version &&
    version.retired_at_ms !== undefined &&
    version.retired_at_ms <= closedTimeMs
  )) return [];
  for (const childKind of ["TARGET_1H", "REFERENCE_5M"] as const) {
    const child = current.get(childKind);
    if (child && (!main || child.trend_version !== main.trend_version)) {
      current.delete(childKind);
    }
  }
  const blue = current.get("REFERENCE_5M");
  if (blue && (document.reference_5m_retirements ?? []).some(event =>
      event.time_ms <= closedTimeMs &&
      event.blue_available_at_ms === blue.available_at_ms &&
      event.trend_version === blue.trend_version)) {
    current.delete("REFERENCE_5M");
  }
  return [...current.values()];
}

/** Early research overlays: a three-pivot H1 main can be displayed before a
 * four-pivot, converging 1-3 / 2-4 trend is confirmed. The blue M5 guide uses
 * the same already-closed three-pivot wick rule. Neither changes the archived
 * MAIN_1H, purple prior, risk, orders or trade records.
 *
 * Work only on a prefix of CLOSED bars, including the immutable prehistory
 * context. Never backdate an H1/M5 guide to its anchor time.
 */
type EarlyPivot = {
  kind: "HIGH" | "LOW"; index: number; at_ms: number;
  confirmed_at_ms: number; price: number;
};

function appendEarlyPivot(bars: readonly ReplayCandle[], pivots: EarlyPivot[]): void {
  const wing = 2;
  const index = bars.length - 1 - wing;
  if (index < wing) return;
  const center = bars[index];
  const neighbors = [...bars.slice(index - wing, index), ...bars.slice(index + 1, index + wing + 1)];
  const highest = neighbors.every(bar => center.high > bar.high);
  const lowest = neighbors.every(bar => center.low < bar.low);
  if (highest === lowest) return; // ambiguous outside/tied bar or neither
  const kind: EarlyPivot["kind"] = highest ? "HIGH" : "LOW";
  const price = highest ? center.high : center.low;
  const pivot = { kind, index, at_ms: center.start_ms,
    confirmed_at_ms: bars.at(-1)!.end_ms, price };
  const prior = pivots.at(-1);
  if (prior?.kind === kind) {
    if ((highest && price > prior.price) || (lowest && price < prior.price))
      pivots[pivots.length - 1] = pivot;
  } else pivots.push(pivot);
}

function wickTightEarlySlope(
  bars: readonly ReplayCandle[], first: EarlyPivot, second: EarlyPivot,
  side: "BULL" | "BEAR", available_at_ms: number, kind: ReplayGeometry["kind"],
): ReplayGeometry | null {
  if (first.index >= second.index || first.kind !== second.kind ||
      second.confirmed_at_ms > available_at_ms) return null;
  let best = second;
  let slope = (second.price - first.price) / (second.at_ms - first.at_ms);
  const upper = side === "BEAR" ? kind === "MAIN_1H" : kind === "REFERENCE_5M";
  for (let i = first.index + 1; i <= second.index; i++) {
    const bar = bars[i];
    if (!bar || bar.end_ms > available_at_ms) return null;
    const price = upper ? bar.high : bar.low;
    const trial = (price - first.price) / (bar.start_ms - first.at_ms);
    if (upper ? trial > slope : trial < slope) {
      slope = trial;
      best = { kind: first.kind, index: i, at_ms: bar.start_ms,
        confirmed_at_ms: bar.end_ms, price };
    }
  }
  if (side === "BULL" ? (kind === "MAIN_1H" ? slope <= 0 : slope >= 0)
      : (kind === "MAIN_1H" ? slope >= 0 : slope <= 0)) return null;
  for (let i = first.index + 1; i <= second.index; i++) {
    const bar = bars[i];
    const linePrice = first.price + slope * (bar.start_ms - first.at_ms);
    if (upper ? bar.high > linePrice + 1e-10 : bar.low < linePrice - 1e-10) return null;
  }
  return {
    kind, side, from_ms: first.at_ms, to_ms: best.at_ms,
    from_price: first.price, to_price: best.price, available_at_ms,
    trend_version: available_at_ms, classification: "UNVALIDATED_GEOMETRY_ONLY",
  };
}

/** A visibly earlier H1 yellow + M5 blue, explicitly NOT a fully confirmed 4-pivot trend. */
export function visibleEarlyGeometry(
  document: ReplayDocument, closedTimeMs: number | null,
): ReplayGeometryVersion[] {
  if (document.mode !== "MARKET_ONLY" || closedTimeMs === null) return [];
  const latestBreak = visiblePriorBreaks(document, closedTimeMs).at(-1);
  const confirmedMain = visibleGeometry(document, closedTimeMs).find(line => line.kind === "MAIN_1H");
  // After the fourth pivot confirms the yellow trend, preserve the earlier
  // M5 blue history from that movement. Do not duplicate the yellow preview.
  const firstConfirmed = confirmedMain && (document.geometry ?? []).find(line =>
    line.kind === "MAIN_1H" && line.side === confirmedMain.side &&
    line.available_at_ms <= closedTimeMs &&
    (!latestBreak || line.available_at_ms >= latestBreak.confirmed_at_ms));
  if (confirmedMain && !firstConfirmed) return [];
  const ceiling = firstConfirmed?.available_at_ms ?? closedTimeMs;
  const candles = document.events.filter(event =>
    event.kind === "CANDLE_CLOSED" && event.candle && event.time_ms <= ceiling &&
    (!firstConfirmed || event.time_ms < ceiling),
  ).map(event => event.candle!);
  const hours = [...(document.context_1h ?? []), ...completeHourlyCandles(candles)]
    .filter(bar => bar.end_ms <= ceiling && (!firstConfirmed || bar.end_ms < ceiling));
  const h1Pivots: EarlyPivot[] = [];
  const seenHours: ReplayCandle[] = [];
  for (const hour of hours) {
    if (seenHours.length && seenHours.at(-1)!.end_ms !== hour.start_ms) {
      seenHours.length = 0;
      h1Pivots.length = 0;
    }
    seenHours.push(hour);
    appendEarlyPivot(seenHours, h1Pivots);
  }
  const [a, b, c] = h1Pivots.slice(-3);
  if (!a || !b || !c || a.kind !== c.kind || b.kind === a.kind) return [];
  const side = a.kind === "LOW" && c.price > a.price ? "BULL"
    : a.kind === "HIGH" && c.price < a.price ? "BEAR" : null;
  if (!side) return [];
  if (confirmedMain && confirmedMain.side !== side) return [];
  if (latestBreak && (latestBreak.new_side !== side ||
      c.confirmed_at_ms <= latestBreak.confirmed_at_ms)) return [];
  const main = wickTightEarlySlope(seenHours, a, c, side,
    c.confirmed_at_ms, "MAIN_1H");
  if (!main) return [];
  // The initial yellow is published as soon as two comparable CLOSED H1 wicks
  // are confirmed; the TARGET_1H still waits for the fourth pivot.
  const output: ReplayGeometryVersion[] = [main];
  const m5Pivots: EarlyPivot[] = [];
  const seenM5: ReplayCandle[] = [];
  let blue: ReplayGeometryVersion | null = null;
  let brokenAt = -1;
  for (const bar of candles) {
    if (seenM5.length && seenM5.at(-1)!.end_ms !== bar.start_ms) {
      seenM5.length = 0;
      m5Pivots.length = 0;
      blue = null;
      brokenAt = bar.end_ms;
    }
    seenM5.push(bar);
    appendEarlyPivot(seenM5, m5Pivots);
    if (bar.end_ms < main.available_at_ms) continue;
    if (blue && bar.start_ms >= blue.available_at_ms) {
      const slope = (blue.to_price - blue.from_price) / (blue.to_ms - blue.from_ms);
      const value = blue.from_price + slope * (bar.start_ms - blue.from_ms);
      if (side === "BULL" ? bar.open > value : bar.open < value) {
        blue.retired_at_ms = bar.end_ms;
        blue = null;
        brokenAt = bar.end_ms;
      }
    }
    const [p, middle, q] = m5Pivots.slice(-3);
    if (!blue && p && middle && q &&
        p.at_ms > brokenAt &&
        (side === "BULL" ? (p.kind === "HIGH" && middle.kind === "LOW" &&
          q.kind === "HIGH" && q.price < p.price)
          : (p.kind === "LOW" && middle.kind === "HIGH" &&
            q.kind === "LOW" && q.price > p.price))) {
      blue = wickTightEarlySlope(seenM5, p, q, side,
        Math.max(main.available_at_ms, q.confirmed_at_ms), "REFERENCE_5M");
      if (blue) output.push(blue);
    }
  }
  return confirmedMain ? output.filter(line => line.kind === "REFERENCE_5M") : output;
}

/**
 * Frozen visual timeline of early (three-pivot) yellow/blue candidates.
 *
 * The live preview is intentionally recomputed from the current prefix and
 * may disappear when a fourth pivot confirms a different slope. Record each
 * FIRST publicly visible version instead, without changing strategy inputs.
 * A later revision is another historical object, not a relocation of the old
 * one. Retirement is stored separately and is masked until its own M5 close.
 *
 * Run once per imported local document (not once per animation frame).
 * This is an optional visual index, not a source of trading signals.
 */
export function earlyGeometryTimeline(document: ReplayDocument): ReplayGeometryVersion[] {
  if (document.mode !== "MARKET_ONLY") return [];
  const versions = new Map<string, ReplayGeometryVersion>();
  for (const event of document.events) {
    if (event.kind !== "CANDLE_CLOSED") continue;
    for (const line of visibleEarlyGeometry(document, event.time_ms)) {
      const key = [
        line.kind, line.side, line.from_ms, line.to_ms,
        line.from_price, line.to_price, line.available_at_ms,
      ].join(":");
      const existing = versions.get(key);
      if (!existing) {
        versions.set(key, {
          ...line,
          available_at_ms: Math.max(line.available_at_ms, event.time_ms),
        });
      } else if (line.retired_at_ms !== undefined) {
        existing.retired_at_ms = line.retired_at_ms;
      }
    }
  }
  return [...versions.values()].sort((a, b) =>
    a.available_at_ms - b.available_at_ms || a.from_ms - b.from_ms);
}

export function visibleEarlyGeometryTimeline(
  timeline: readonly ReplayGeometryVersion[], closedTimeMs: number | null,
): ReplayGeometryVersion[] {
  if (closedTimeMs === null) return [];
  return timeline.filter(line => line.available_at_ms <= closedTimeMs).map(line =>
    line.retired_at_ms !== undefined && line.retired_at_ms > closedTimeMs
      ? { ...line, retired_at_ms: undefined } : line);
}

/** Reveal only geometry observations whose M5 candle has actually closed. */
export function visibleObservations(
  document: ReplayDocument, closedTimeMs: number | null,
): ReplayObservation[] {
  if (document.mode !== "MARKET_ONLY" || !document.observations || closedTimeMs === null) {
    return [];
  }
  return document.observations.filter(item => item.time_ms <= closedTimeMs);
}

/** Only completed blue-open research previews, never trade signal/fill events. */
export function visibleH017BlueRiskPreviews(
  document: ReplayDocument, lastClosedMs: number | null,
): H017BlueRiskPreview[] {
  if (document.mode !== "MARKET_ONLY" || lastClosedMs === null) return [];
  return (document.h017_blue_risk_previews ?? []).filter(c => c.time_ms <= lastClosedMs);
}

/**
 * Study the first observed touch of FROZEN research target/stop prices.
 * This is not a trading exit rule: overlapping independent candidates count
 * independently, the within-candle order is UNKNOWN when both levels touch,
 * and fees/slippage/fills/PnL are deliberately excluded.
 *
 * Use the exact preceding closed M5 for DMI corroboration at candidate OPEN.
 * No near-neighbour window or directional veto is invented.
 */
export function studyH017BlueCandidates(document: ReplayDocument): H017CandidateStudyRow[] {
  if (document.mode !== "MARKET_ONLY" || !document.h017_blue_risk_previews) return [];
  const bars = document.events.filter(e => e.kind === "CANDLE_CLOSED").map(e => e.candle!);
  if (!bars.length) return [];
  const openIndex = new Map(bars.map((bar, index) => [bar.start_ms, index]));
  const dmiAtClose = new Map((document.dmi_5m?.points ?? []).map(p => [p.time_ms, p]));
  // Segment tree makes first-touch searches O(log N) per candidate, not O(N²).
  let capacity = 1;
  while (capacity < bars.length) capacity *= 2;
  const highs = new Float64Array(capacity * 2).fill(-Infinity);
  const lows = new Float64Array(capacity * 2).fill(Infinity);
  bars.forEach((bar, i) => { highs[capacity + i] = bar.high; lows[capacity + i] = bar.low; });
  for (let i = capacity - 1; i > 0; i--) {
    highs[i] = Math.max(highs[2 * i], highs[2 * i + 1]);
    lows[i] = Math.min(lows[2 * i], lows[2 * i + 1]);
  }
  const firstTouch = (
    node: number, left: number, right: number, since: number,
    side: "LONG" | "SHORT", stop: number, target: number,
  ): number => {
    if (right <= since || left >= bars.length) return -1;
    const mayHit = side === "LONG"
      ? highs[node] >= target || lows[node] <= stop
      : lows[node] <= target || highs[node] >= stop;
    if (!mayHit) return -1;
    if (right - left === 1) return left;
    const mid = (left + right) / 2;
    const earlier = firstTouch(node * 2, left, mid, since, side, stop, target);
    return earlier >= 0 ? earlier : firstTouch(node * 2 + 1, mid, right, since, side, stop, target);
  };
  return document.h017_blue_risk_previews
    .filter(p => p.risk_status === "RISK_PASS")
    .map(p => {
      const barIndex = openIndex.get(p.open_ms);
      if (barIndex === undefined || p.stop_price === undefined) {
        throw new Error("H-017 study requires a validated, frozen candidate");
      }
      const lastKnown = dmiAtClose.get(p.open_ms);
      const crossingEvidence = lastKnown?.adx != null && lastKnown.crossings !== undefined
        ? lastKnown.crossings : null;
      const found = firstTouch(1, 0, capacity, barIndex, p.side, p.stop_price, p.target_price);
      if (found < 0) return {
        candidate_time_ms: p.time_ms, open_ms: p.open_ms, side: p.side,
        crossings_at_open: crossingEvidence, first_touch: "UNRESOLVED" as const,
      };
      const bar = bars[found];
      const hitTarget = p.side === "LONG" ? bar.high >= p.target_price : bar.low <= p.target_price;
      const hitStop = p.side === "LONG" ? bar.low <= p.stop_price : bar.high >= p.stop_price;
      return {
        candidate_time_ms: p.time_ms, open_ms: p.open_ms, side: p.side,
        crossings_at_open: crossingEvidence,
        first_touch: hitTarget && hitStop ? "BOTH_SAME_M5" as const
          : hitTarget ? "TARGET_FIRST" as const : "STOP_FIRST" as const,
        resolved_at_ms: bar.end_ms,
      };
    });
}

/** Future OHLC outcomes are never revealed before their own candle closes. */
export function visibleH017CandidateStudy(
  study: readonly H017CandidateStudyRow[], lastClosedMs: number | null,
): H017CandidateStudyRow[] {
  if (lastClosedMs === null) return [];
  return study.filter(row => row.candidate_time_ms <= lastClosedMs).map(row =>
    row.resolved_at_ms !== undefined && row.resolved_at_ms > lastClosedMs
      ? { ...row, first_touch: "UNRESOLVED", resolved_at_ms: undefined }
      : row,
  );
}

/** All DMI samples are stamped only on fully committed M5 closes. */
export function visibleDmi(document: ReplayDocument, closedCandles: number): ReplayDmiPoint[] {
  const count = Math.max(0, Math.floor(closedCandles));
  if (document.mode === "STRATEGY" && !document.demo) {
    return document.events.filter(e => e.kind === "CANDLE_CLOSED")
      .slice(0, count).flatMap(e => e.dmi ? [e.dmi] : []);
  }
  if (!document.dmi_5m || (document.mode !== "MARKET_ONLY" && !document.demo)) return [];
  return document.dmi_5m.points.slice(0, Math.min(count, document.dmi_5m.points.length));
}
