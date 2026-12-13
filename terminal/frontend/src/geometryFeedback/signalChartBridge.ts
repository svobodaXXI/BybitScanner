import type { Candle } from "../contracts/marketData";
import type { DrawingObject } from "../chart/drawingModel";
import { isValidCachedEditorDraft, serializeReviewDrawings, type TimestampDrawing } from "./geometryReviewDraft";

const expectedAnchorCount = (type: DrawingObject["type"]) =>
  ["horizontal", "horizontal-ray", "vertical"].includes(type) ? 1 : 2;

/**
 * Project immutable Scanner candle-time geometry onto the frozen chart window.
 * Never round, clamp, interpolate missing candles or use live market indices.
 */
export function projectSignalGeometry(
  source: readonly TimestampDrawing[],
  frozenCandles: readonly Candle[],
): { referenceDrawings: DrawingObject[]; editableDrawings: DrawingObject[] } {
  if (!frozenCandles.length) throw new Error("Frozen candle window is empty");
  const lookup = new Map<number, number>();
  let previous = -1;
  frozenCandles.forEach((candle, logical) => {
    const time = Date.parse(candle.time);
    if (!Number.isSafeInteger(time) || time < 0 || time <= previous)
      throw new Error("Invalid or unordered frozen candle timestamps");
    lookup.set(time, logical);
    previous = time;
  });

  const ids = new Set<string>();
  const referenceDrawings = source.map((boundary): DrawingObject => {
    if (!boundary.id || ids.has(boundary.id)) throw new Error("Duplicate or empty boundary ID");
    ids.add(boundary.id);
    if (boundary.anchors.length !== expectedAnchorCount(boundary.type))
      throw new Error("Incomplete source boundary");
    const anchors = boundary.anchors.map((anchor) => {
      const logical = lookup.get(anchor.bar_open_time_ms);
      if (logical === undefined) throw new Error("Source pivot candle absent from frozen window");
      if (!Number.isFinite(anchor.price) || anchor.price <= 0)
        throw new Error("Invalid source pivot price");
      return { logical, price: anchor.price };
    });
    if (anchors.length === 2 && anchors[0].logical >= anchors[1].logical)
      throw new Error("Source boundary pivots must advance in frozen candle time");
    return {
      id: boundary.id,
      type: boundary.type,
      anchors,
      style: { color: "#8195aa", lineWidth: 1.5 },
      locked: true,
      hidden: false,
    };
  });

  // Fresh objects and anchor arrays: editing must not modify reference geometry.
  const editableDrawings = referenceDrawings.map((drawing) => ({
    ...drawing,
    id: `editable:${drawing.id}`,
    anchors: drawing.anchors.map((anchor) => ({ ...anchor })),
    style: { color: "#e0b45b", lineWidth: 1.5 },
    locked: false,
  }));
  return { referenceDrawings, editableDrawings };
}

/** Review-only representation of a native directional triangle level.
 * The source snapshot, actual first anchor and candle cutoff remain immutable.
 * Legacy stored one-anchor corrections keep their original representation.
 */
export function projectReviewSignalGeometry(
  source: readonly TimestampDrawing[],
  sourceCandles: readonly Candle[],
  legacyIds: readonly string[] = [],
): { referenceDrawings: DrawingObject[]; editableDrawings: DrawingObject[] } {
  const raw = projectSignalGeometry(source, sourceCandles);
  const last = sourceCandles.length - 1;
  const converted = new Set<string>();
  const referenceDrawings = raw.referenceDrawings.map((line) => {
    const opposite = line.id === "upper" ? "lower" : line.id === "lower" ? "upper" : null;
    if (line.type !== "horizontal-ray" || legacyIds.includes(line.id) ||
        opposite === null || raw.referenceDrawings.length !== 2 ||
        !raw.referenceDrawings.some((other) => other.id === opposite && other.type === "ray") ||
        line.anchors[0].logical >= last) return line;
    converted.add(line.id);
    return { ...line, type: "ray" as const, reviewOnlySecondAnchor: true as const,
      anchors: [line.anchors[0], { logical: last, price: line.anchors[0].price }] };
  });
  const editableDrawings = raw.editableDrawings.map((line) => converted.has(line.id.slice("editable:".length))
    ? { ...line, type: "ray" as const,
      anchors: [line.anchors[0], { logical: last, price: line.anchors[0].price }] }
    : line);
  return { referenceDrawings, editableDrawings };
}


/**
 * Carry original Scanner rays and the owner's verified correction onto a chart
 * of the SAME signal/ticker even after the source pivots age out of its bars.
 * Reference geometry still comes exclusively from frozen UTC evidence.
 * For rays, derive two display-only points from the exact UTC price/time equation.
 * For Fibonacci, horizontal levels depend only on the two frozen prices; the
 * visible x-span is display-only, never a replacement for the original UTC pivots.
 * Do NOT move stored anchors, change trading signals, or persist projected points.
 *
 * The caller validates signal identity, symbol and account scope.
 */
export function projectVerifiedSignalOverlay(
  source: readonly TimestampDrawing[],
  signalCandles: readonly Candle[],
  reviewedDrawings: readonly DrawingObject[],
  chartCandles: readonly Candle[],
  sourceCandles: readonly Candle[] = signalCandles,
): DrawingObject[] {
  const legacyIds = reviewedDrawings.filter((line) => line.type === "horizontal-ray")
    .map((line) => line.id.slice("editable:".length));
  const frozenReference = projectReviewSignalGeometry(source, sourceCandles, legacyIds).referenceDrawings;
  if (!isValidCachedEditorDraft(reviewedDrawings, frozenReference, signalCandles))
    throw new Error("Unverified source/correction geometry");
  if (chartCandles.length < 2)
    throw new Error("Current chart needs two closed candles for a ray");

  const currentTimes = chartCandles.map((candle) => Date.parse(candle.time));
  if (currentTimes.some((time, index) =>
      !Number.isSafeInteger(time) || time < 0 ||
      (index > 0 && time <= currentTimes[index - 1])))
    throw new Error("Invalid current chart timestamps");
  const indexOfTime = new Map(currentTimes.map((time, index) => [time, index]));

  const visible = (boundaries: readonly TimestampDrawing[]): DrawingObject[] => {
    // All source anchors and topology are validated against the immutable
    // historical window before any current-chart extrapolation is considered.
    const exact = projectSignalGeometry(boundaries, signalCandles).referenceDrawings;
    return exact.map((drawing, index) => {
      const original = boundaries[index];
      const indices = original.anchors.map((anchor) => indexOfTime.get(anchor.bar_open_time_ms));
      if (drawing.type === "fibonacci") {
        const [a, b] = original.anchors;
        if (currentTimes[currentTimes.length - 1] < b.bar_open_time_ms)
          throw new Error("Source Fibonacci is not complete at the current chart time");
        // These are display coordinates only. The prices are always the exact
        // immutable source (or verified correction) prices, including descending grids.
        const first = indices[0] ?? currentTimes.findIndex((time) => time >= a.bar_open_time_ms);
        const last = indices[1] ?? currentTimes.length - 1;
        if (first < 0 || last < first)
          throw new Error("Source Fibonacci has no visible time span");
        return { ...drawing, referenceExtendRight: true, anchors: [
          { logical: first, price: a.price }, { logical: last, price: b.price },
        ] };
      }
      if (indices.every((at) => at !== undefined)) {
        return { ...drawing, anchors: drawing.anchors.map((anchor, i) => ({
          ...anchor, logical: indices[i]!,
        })) };
      }
      if (drawing.type === "horizontal") {
        return { ...drawing, anchors: [{ logical: 0, price: original.anchors[0].price }] };
      }
      if (drawing.type === "horizontal-ray") {
        const first = currentTimes.findIndex((time) => time >= original.anchors[0].bar_open_time_ms);
        if (first < 0) throw new Error("Source ray begins after the current chart");
        return { ...drawing, anchors: [{ logical: first, price: original.anchors[0].price }] };
      }
      if (drawing.type !== "ray") {
        // Historical finite segments and verticals must NOT be extended.
        throw new Error("Non-ray source pivot candle absent from current chart");
      }
      const [a, b] = original.anchors;
      const first = currentTimes.findIndex((time) => time >= b.bar_open_time_ms);
      if (first < 0 || first >= currentTimes.length - 1)
        throw new Error("Source ray has no two current candle times after its second pivot");
      const slope = (b.price - a.price) / (b.bar_open_time_ms - a.bar_open_time_ms);
      const prices = [currentTimes[first], currentTimes[first + 1]].map((time) =>
        a.price + slope * (time - a.bar_open_time_ms));
      if (prices.some((price) => !Number.isFinite(price) || price <= 0))
        throw new Error("Source ray cannot be projected to positive chart prices");
      return { ...drawing, anchors: [
        { logical: first, price: prices[0] }, { logical: first + 1, price: prices[1] },
      ] };
    });
  };

  const reference = visible(source);
  const corrected = visible(serializeReviewDrawings(reviewedDrawings, signalCandles));
  // Both layers are strictly read-only observations. The source remains dashed,
  // the owner's corrected version is solid, and both keep their original IDs.
  return [
    ...reference,
    ...corrected.map((line, index) => ({
      ...line,
      style: { ...reviewedDrawings[index].style },
      referenceStroke: "solid" as const,
      locked: true,
    })),
  ];
}


/** Frame the whole retained frozen candle window as well as detector anchors.
 * The ordinary trading chart continues following the latest candle.
 */
export function initialSourceGeometryRange(
  referenceDrawings: readonly DrawingObject[],
  candleCount?: number,
): { from: number; to: number } | null {
  const logicals = referenceDrawings.flatMap((drawing) =>
    drawing.anchors.map((anchor) => anchor.logical));
  if (!logicals.length || logicals.some((value) => !Number.isFinite(value) || value < 0))
    return null;
  const earliest = Math.min(...logicals);
  const latest = Math.max(...logicals);
  const margin = Math.max(12, Math.ceil((latest - earliest) * 0.2));
  const sourceRange = { from: earliest - margin, to: latest + margin };
  if (candleCount === undefined) return sourceRange;
  if (!Number.isSafeInteger(candleCount) || candleCount < 2 || latest >= candleCount)
    return null;
  return { from: Math.min(-1, sourceRange.from),
    to: Math.max(candleCount - 1 + 6, sourceRange.to) };
}


/** Reopen the owner's exact frozen correction regardless of stored boundary order.
 * The store may reorder canonical boundaries; array-index matching incorrectly
 * rejects good reviews. Projection still fails closed on invalid UTC anchors,
 * duplicate IDs, malformed prices, or geometry not present in frozen candles.
 */
/** Explicit Robot source links reuse the same read-only projection. */
export function linkedSignalOverlayEligible(
  launchMode: "EDITOR" | "TERMINAL" | "AUTOPILOT" | undefined,
  mode: "EDITOR" | "TERMINAL" | "AUTOPILOT",
): boolean {
  return launchMode === "TERMINAL" ? mode === "TERMINAL" || mode === "AUTOPILOT"
    : launchMode === "EDITOR" ? mode === "TERMINAL"
    : launchMode === "AUTOPILOT" && mode === "AUTOPILOT";
}

/** Account-specific overlays stay scoped; only the verified immutable public Box
 * grid can be shown in the linked Terminal with another selected account. */
export function selectSignalOverlayForAccount(
  overlay: DrawingObject[],
  sameAccount: boolean,
  allowPublicBox: boolean,
): DrawingObject[] | null {
  if (sameAccount) return overlay;
  if (!allowPublicBox) return null;
  const source = overlay.filter((line) => line.id === "box_fibonacci" &&
    line.type === "fibonacci" && line.locked && line.referenceExtendRight === true && !line.hidden);
  return source.length === 1 ? source : null;
}

export function restoreSavedSignalCorrection(
  sourceReferences: readonly DrawingObject[],
  correctedBoundaries: readonly TimestampDrawing[],
  frozenCandles: readonly Candle[],
): DrawingObject[] {
  const saved = projectSignalGeometry(correctedBoundaries, frozenCandles).editableDrawings;
  if (saved.length !== sourceReferences.length || !sourceReferences.length)
    throw new Error("Saved correction topology does not match source lines");
  const byId = new Map(saved.map((drawing) => [drawing.id, drawing]));
  return sourceReferences.map((original) => {
    const editable = byId.get("editable:" + original.id);
    if (!editable || editable.type !== original.type)
      throw new Error("Saved correction topology does not match source lines");
    return editable;
  });
}


export type RetrospectiveOhlc = {
  open_time_ms: number; open: number; high: number; low: number; close: number;
};

const retrospectiveIntervals: Record<string, number> = {
  "1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000, "1d": 86_400_000,
  "1": 60_000, "5": 300_000, "15": 900_000, "60": 3_600_000, "D": 86_400_000,
};

function parseRetrospectiveWindow(bars: readonly RetrospectiveOhlc[], start: number, step: number): Candle[] {
  return bars.map((bar, index) => {
    if (!Number.isSafeInteger(bar.open_time_ms) || bar.open_time_ms < 0 ||
        bar.open_time_ms !== start + index * step) throw new Error("Пропуск свечи в истории");
    const values = [bar.open, bar.high, bar.low, bar.close];
    if (values.some((value) => typeof value !== "number" ||
        !Number.isFinite(value) || value <= 0) ||
        bar.high < Math.max(bar.open, bar.close) ||
        bar.low > Math.min(bar.open, bar.close))
      throw new Error("Некорректная историческая свеча");
    return { time: new Date(bar.open_time_ms).toISOString(),
      open: bar.open, high: bar.high, low: bar.low, close: bar.close };
  });
}

/** Return only the contiguous earlier candles; the source remains unchanged. */
export function verifiedPrecedingCandles(
  source: readonly Candle[], prefix: readonly RetrospectiveOhlc[],
  timeframe: string, fromMs: number,
): Candle[] {
  const step = retrospectiveIntervals[timeframe];
  const first = Date.parse(source[0]?.time ?? "");
  if (!source.length || !step || !Number.isSafeInteger(first) ||
      !Number.isSafeInteger(fromMs) || fromMs < 0 ||
      prefix.length < 1 || prefix.length > 1000 ||
      source.length + prefix.length > 2000 ||
      fromMs + prefix.length * step !== first)
    throw new Error("Некорректный диапазон предшествующих свечей");
  return parseRetrospectiveWindow(prefix, fromMs, step);
}

/** Add server-verified later closed candles without changing Scanner source.
 * This is a review-time view, NEVER a source-time replacement for a signal.
 */
export function appendRetrospectiveCandles(
  source: readonly Candle[],
  continuation: readonly RetrospectiveOhlc[],
  timeframe: string,
  asOfMs: number,
): Candle[] {
  const step = retrospectiveIntervals[timeframe];
  const originalEnd = Date.parse(source.at(-1)?.time ?? "");
  if (!source.length || !step || !Number.isSafeInteger(originalEnd) ||
      !Number.isSafeInteger(asOfMs) || continuation.length < 1 ||
      continuation.length > 1000 || source.length + continuation.length > 2000 ||
      asOfMs !== originalEnd + continuation.length * step)
    throw new Error("Некорректное продолжение исторических свечей");
  const added = parseRetrospectiveWindow(continuation, originalEnd + step, step);
  return [...source, ...added];
}
