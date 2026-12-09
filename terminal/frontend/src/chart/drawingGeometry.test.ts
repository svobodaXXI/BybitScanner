import { describe, expect, it } from "vitest";
import { appendBoundaryPath, frozenLinePriceAt, nearestOhlcAnchor, rayEndPoint } from "./drawingGeometry";

describe("OHLC magnet for Editor anchors", () => {
  const candles = [
    { open: 100, high: 110, low: 90, close: 102 },
    { open: 95, high: 120, low: 90, close: 95 },
    { open: 111, high: 112, low: 105, close: 107 },
  ];
  const x = (logical: number) => logical * 30;
  const y = (price: number) => 300 - price * 2;

  it("snaps a finger near the first upper wick to exact original OHLC and candle", () => {
    // Finger center 17px below the wick is outside the old 14px radius.
    expect(nearestOhlcAnchor({ logical: 1.08, price: 111.5 }, candles, x, y, 26))
      .toEqual({ logical: 1, price: 120 });
  });

  it("respects real horizontal distance instead of the rounded candle index", () => {
    const nearNext = { logical: 1.8, price: 120 };
    // The second bar is horizontally > 14px away, despite its matching high.
    expect(nearestOhlcAnchor(nearNext, candles, x, y, 14)).toEqual(nearNext);
  });

  it("keeps freehand position unchanged outside the touch radius", () => {
    const away = { logical: 0.2, price: 150 };
    expect(nearestOhlcAnchor(away, candles, x, y, 26)).toEqual(away);
  });
});

describe("ray geometry", () => {
  it("starts at the origin and extends only forward through direction", () => {
    expect(
      rayEndPoint({ x: 20, y: 30 }, { x: 40, y: 40 }, { width: 100, height: 100 }),
    ).toEqual({ x: 100, y: 70 });
    expect(
      rayEndPoint({ x: 80, y: 60 }, { x: 60, y: 50 }, { width: 100, height: 100 }),
    ).toEqual({ x: 0, y: 20 });
  });
});

describe("shared frozen chart boundary primitive", () => {
  it("uses the frozen UTC anchors for interpolation and extrapolation at M5 and H1 times", () => {
    const start = 1_790_000_000_000;
    const hour = 3_600_000;
    expect(frozenLinePriceAt(start, 120, start + hour, 96, start + 300_000)).toBe(118);
    expect(frozenLinePriceAt(start, 120, start + hour, 96, start + 2 * hour)).toBe(72);
    expect(frozenLinePriceAt(start, 96, start + hour, 120, start - 300_000)).toBe(94);
  });

  it("appends the same segment or forward ray without changing the caller's path/style", () => {
    const calls: number[][] = [];
    const context = {
      moveTo: (x: number, y: number) => { calls.push([x, y]); },
      lineTo: (x: number, y: number) => { calls.push([x, y]); },
    };
    const a = { x: 20, y: 30 }, b = { x: 40, y: 40 };
    appendBoundaryPath(context, a, b);
    appendBoundaryPath(context, a, b, { width: 100, height: 100 });
    // The caller supplies the clipped retired endpoint; it must not become a ray.
    appendBoundaryPath(context, a, { x: 48, y: 44 });
    expect(calls).toEqual([[20, 30], [40, 40], [20, 30], [100, 70], [20, 30], [48, 44]]);
  });
});
