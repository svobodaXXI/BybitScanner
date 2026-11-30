import { DEFAULT_DRAWING_STYLE, type DrawingObject } from "./drawingModel";
import { frozenLinePriceAt } from "./drawingGeometry";

type ArchivedAnchor = { bar_open_time_ms: number; price: number };
export type ArchivedBoundary = {
  boundary_id: string;
  kind: "ray" | "segment" | "horizontal" | "horizontal-ray" | "fibonacci";
  anchors: readonly ArchivedAnchor[];
};

/** Display-only projection of already verified archive geometry. No candle
 * synthesis, refitting, source mutation, or transfer of trading authority.
 * The caller owns source identity, causal visibility and displayed bar times.
 */
export function projectArchivedBoundary(
  boundary: ArchivedBoundary, times: readonly number[], logicalAtTime: (time: number) => number,
  id: string, referenceStroke: "solid" | "dashed" = "dashed",
): DrawingObject | null {
  if (times.length < 2) return null;
  const first = boundary.anchors[0], last = boundary.anchors.at(-1);
  if (!first || !last) return null;
  const oldest = times[0], newest = times[times.length - 1];
  if (boundary.kind === "fibonacci") {
    // Both exact source anchors must be known in this display window.
    // Fibonacci levels, bands and labels come from DrawingOverlay.
    if (!times.includes(first.bar_open_time_ms) || !times.includes(last.bar_open_time_ms)) return null;
    return {
      id, type: "fibonacci", locked: true, hidden: false,
      anchors: boundary.anchors.map(a => ({ logical: logicalAtTime(a.bar_open_time_ms), price: a.price })),
      style: { ...DEFAULT_DRAWING_STYLE }, referenceStroke: "solid", referenceExtendRight: true,
    };
  }
  const start = boundary.kind === "horizontal" ? oldest : Math.max(oldest, first.bar_open_time_ms);
  const end = boundary.kind === "segment" ? Math.min(newest, last.bar_open_time_ms) : newest;
  const left = times.find(time => time >= start);
  const right = times.slice().reverse().find(time => time <= end);
  if (left === undefined || right === undefined || left >= right) return null;
  const priceAt = (time: number) => boundary.anchors.length === 1 ? first.price :
    frozenLinePriceAt(first.bar_open_time_ms, first.price, last.bar_open_time_ms, last.price, time);
  const anchors = (boundary.anchors.length === 1 ? [left] : [left, right])
    .map(time => ({ logical: logicalAtTime(time), price: priceAt(time) }));
  if (anchors.some(a => !Number.isFinite(a.price))) return null;
  return {
    id, type: boundary.kind === "segment" ? "trend" : boundary.kind,
    anchors, style: { color: "#d08cf0", lineWidth: 1.25 },
    locked: true, hidden: false, referenceStroke,
  };
}
