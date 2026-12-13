import fibonacciStyle from "./fibonacciStyle.json";

export const DRAWING_SCHEMA_VERSION = 1;
export const DEFAULT_DRAWING_STYLE = { color: fibonacciStyle.lineColor, lineWidth: fibonacciStyle.lineWidth } as const;
export const FIBONACCI_LEVELS: readonly number[] = Object.freeze(fibonacciStyle.levels);
export const FIBONACCI_BAND_COLORS: readonly string[] = Object.freeze(
  fibonacciStyle.bandRgb.map(rgb => `rgb(${rgb.join(" ")} / ${fibonacciStyle.bandOpacity.darkCanvas * 100}%)`),
);

export type DrawingTool =
  | "select"
  | "crosshair"
  | "trend"
  | "horizontal"
  | "ray"
  | "horizontal-ray"
  | "vertical"
  | "fibonacci"
  | "ruler"
  | "rectangle";
export type DrawingType = Exclude<DrawingTool, "select" | "crosshair">;
export interface DrawingAnchor {
  logical: number;
  price: number;
}
export interface DrawingObject {
  id: string;
  type: DrawingType;
  anchors: DrawingAnchor[];
  style: { color: string; lineWidth: number };
  locked: boolean;
  hidden: boolean;
  /** Only for read-only projected overlays; original Scanner reference stays dashed. */
  referenceStroke?: "solid" | "dashed";
  /** Price-only historical Fibonacci grid in a current-candle reference layer. */
  referenceExtendRight?: true;
  /** Editor baseline only: second handle represents a level, not a Scanner pivot. */
  reviewOnlySecondAnchor?: true;
}
export interface DrawingDocument {
  version: 1;
  drawings: DrawingObject[];
}

export const requiredAnchors = (type: DrawingType) =>
  type === "horizontal" || type === "horizontal-ray" || type === "vertical"
    ? 1
    : 2;
export const createDrawing = (
  type: DrawingType,
  anchor: DrawingAnchor,
): DrawingObject => ({
  id:
    globalThis.crypto?.randomUUID?.() ??
    `drawing-${Date.now()}-${Math.random()}`,
  type,
  anchors: [anchor],
  style: { ...DEFAULT_DRAWING_STYLE },
  locked: false,
  hidden: false,
});
export const moveAnchor = (
  drawing: DrawingObject,
  index: number,
  anchor: DrawingAnchor,
) => ({
  ...drawing,
  anchors: drawing.anchors.map((value, cursor) =>
    cursor === index ? anchor : value,
  ),
});
export const moveDrawing = (
  drawing: DrawingObject,
  logicalDelta: number,
  priceDelta: number,
) => ({
  ...drawing,
  anchors: drawing.anchors.map((anchor) => ({
    logical: anchor.logical + logicalDelta,
    price: anchor.price + priceDelta,
  })),
});
export const serializeDrawings = (drawings: DrawingObject[]) =>
  JSON.stringify({ version: DRAWING_SCHEMA_VERSION, drawings });
export function deserializeDrawings(value: string | null): DrawingObject[] {
  if (!value) return [];
  try {
    const parsed = JSON.parse(value) as DrawingDocument;
    return parsed.version === DRAWING_SCHEMA_VERSION &&
      Array.isArray(parsed.drawings)
      ? parsed.drawings
      : [];
  } catch {
    return [];
  }
}
export function fibonacciPrices(first: number, second: number) {
  return FIBONACCI_LEVELS.map((level) => ({
    level,
    price: first + (second - first) * level,
  }));
}
export function fibonacciBands(first: number, second: number) {
  const levels = fibonacciPrices(first, second);
  return levels.slice(0, -1).map((from, index) => ({
    from,
    to: levels[index + 1],
  }));
}
export const fibonacciLabel = (
  level: number,
  price: number,
  formatPrice: (value: number) => string,
) => `${level}  ${formatPrice(price)}`;
export function rulerMeasurement(
  origin: DrawingAnchor,
  destination: DrawingAnchor,
  candleSeconds = 300,
) {
  const priceDelta = destination.price - origin.price;
  const bars = Math.round(Math.abs(destination.logical - origin.logical));
  return {
    priceDelta,
    percentDelta: origin.price === 0 ? 0 : (priceDelta / origin.price) * 100,
    bars,
    elapsedSeconds: bars * candleSeconds,
  };
}

/** Reset only editable lines from the verified immutable Scanner reference. */
export function originalEditableDrawings(reference: readonly DrawingObject[]): DrawingObject[] {
  return reference.map((drawing) => ({
    ...drawing,
    id: `editable:${drawing.id}`,
    anchors: drawing.anchors.map((anchor) => ({ ...anchor })),
    style: { ...DEFAULT_DRAWING_STYLE },
    locked: false,
    hidden: false,
    referenceStroke: undefined,
  }));
}

const snapshotDrawings = (drawings: readonly DrawingObject[]): DrawingObject[] =>
  drawings.map((drawing) => ({
    ...drawing,
    anchors: drawing.anchors.map((anchor) => ({ ...anchor })),
    style: { ...drawing.style },
  }));

export class DrawingHistory {
  private past: DrawingObject[][] = [];
  private future: DrawingObject[][] = [];
  public current: DrawingObject[];
  constructor(initial: DrawingObject[] = []) {
    this.current = snapshotDrawings(initial);
  }
  /** Reindex the entire undo/redo history when candles are prepended. Prices
   * and the actual candle identities must remain unchanged. */
  prependCandles(count: number) {
    if (!Number.isSafeInteger(count) || count < 0) throw new Error("Invalid candle prefix");
    if (count === 0) return this.current;
    const shift = (drawings: DrawingObject[]) => drawings.map((drawing) => ({
      ...drawing,
      anchors: drawing.anchors.map((anchor) => ({ ...anchor, logical: anchor.logical + count })),
    }));
    this.past = this.past.map(shift);
    this.future = this.future.map(shift);
    this.current = shift(this.current);
    return this.current;
  }
  canUndo() { return this.past.length > 0; }
  commit(next: DrawingObject[]) {
    // One pointer gesture / completed drawing = one reversible step.
    // Ignore ineffective gestures rather than inserting phantom Undo steps.
    if (JSON.stringify(next) === JSON.stringify(this.current)) return this.current;
    this.past.push(snapshotDrawings(this.current));
    this.current = snapshotDrawings(next);
    this.future = [];
    return this.current;
  }
  undo() {
    const value = this.past.pop();
    if (!value) return this.current;
    this.future.push(snapshotDrawings(this.current));
    this.current = value;
    return this.current;
  }
  redo() {
    const value = this.future.pop();
    if (!value) return this.current;
    this.past.push(snapshotDrawings(this.current));
    this.current = value;
    return this.current;
  }
}

export function clearDrawingHistory(history: DrawingHistory): DrawingObject[] {
  return history.commit([]);
}
