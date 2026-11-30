import { describe, expect, it, vi } from "vitest";
import {
  TELEGRAM_BUY_COLOR, TELEGRAM_SELL_COLOR, visibleRobotTradeMarkers, tradeTrianglePoints,
  tradeTriangleVertices, paintFilledTradeTriangle, tradeMarkerPaint,
} from "./robotTradeMarkers";

const candles = [0, 300000, 600000].map((delta) => ({
  time: new Date(1800000000000 + delta).toISOString(),
  open: 1, high: 2, low: 0.5, close: 1.5,
}));

describe("Telegram Robot execution marker parity", () => {
  it("reuses the same price-centered triangle geometry for both chart views", () => {
    expect(tradeTrianglePoints(100, 50, "Buy")).toBe("100,42 93,56 107,56");
    expect(tradeTrianglePoints(100, 50, "Sell")).toBe("100,58 93,44 107,44");
  });

  it("paints the same vertices and filled style on Canvas as Terminal SVG", () => {
    for (const side of ["Buy", "Sell"] as const) {
      const ctx = {
        beginPath: vi.fn(), moveTo: vi.fn(), lineTo: vi.fn(),
        closePath: vi.fn(), fill: vi.fn(), stroke: vi.fn(),
        fillStyle: "", strokeStyle: "", lineWidth: 0,
      };
      const vertices = tradeTriangleVertices(100.25, 50.5, side);
      paintFilledTradeTriangle(ctx as unknown as CanvasRenderingContext2D, 100.25, 50.5, side);
      expect(tradeTrianglePoints(100.25, 50.5, side))
        .toBe(vertices.map(([x, y]) => `${x},${y}`).join(" "));
      expect(ctx.moveTo.mock.calls).toEqual([vertices[0]]);
      expect(ctx.lineTo.mock.calls).toEqual([vertices[1], vertices[2]]);
      expect(ctx.fillStyle).toBe(side === "Buy" ? TELEGRAM_BUY_COLOR : TELEGRAM_SELL_COLOR);
      expect(ctx.strokeStyle).toBe("#000000");
      expect(ctx.lineWidth).toBe(0.8);
      expect(ctx.beginPath).toHaveBeenCalledTimes(1);
      expect(ctx.closePath).toHaveBeenCalledTimes(1);
      expect(ctx.fill).toHaveBeenCalledTimes(1);
      expect(ctx.stroke).toHaveBeenCalledTimes(1);
    }
  });

  it("uses the shared filled and hollow style in each chart renderer", () => {
    expect(tradeMarkerPaint("Buy", true)).toEqual({ fill: "#00a152", stroke: "#000000", strokeWidth: 0.8 });
    expect(tradeMarkerPaint("Sell", true)).toEqual({ fill: "#d50000", stroke: "#000000", strokeWidth: 0.8 });
    expect(tradeMarkerPaint("Buy", false)).toEqual({ fill: "none", stroke: "#00a152", strokeWidth: 1.8 });
    expect(tradeMarkerPaint("Sell", false)).toEqual({ fill: "none", stroke: "#d50000", strokeWidth: 1.8 });
  });

  it("uses exact execution prices and candle times, with Buy up / Sell down and unfilled LIMIT", () => {
    const t = 1800000000000;
    const found = visibleRobotTradeMarkers([
      { time_ms: t + 42, price: "1.234", side: "Buy", filled: true },
      { time_ms: t + 300001, price: "1.222", side: "Sell", filled: true },
      { time_ms: t + 600001, price: "1.5", side: "Buy", filled: false },
    ], candles, "5m");
    expect(found).toEqual([
      { logical: 0, price: 1.234, side: "Buy", filled: true },
      { logical: 1, price: 1.222, side: "Sell", filled: true },
      { logical: 2, price: 1.5, side: "Buy", filled: false },
    ]);
    expect(TELEGRAM_BUY_COLOR).toBe("#00a152");
    expect(TELEGRAM_SELL_COLOR).toBe("#d50000");
  });

  it("supports seconds and daily candle intervals without projecting through gaps", () => {
    const t = 1800000000000;
    const bars = [0, 15000, 45000].map(delta => ({
      time: new Date(t + delta).toISOString(), open: 1, high: 2, low: 0.5, close: 1.5,
    }));
    const marker = { time_ms: t + 16000, price: "1.234", side: "Buy" as const, filled: true };
    expect(visibleRobotTradeMarkers([marker], bars, "15s")[0]?.logical).toBe(1);
    expect(visibleRobotTradeMarkers([{ ...marker, time_ms: t + 31000 }], bars, "15s")).toEqual([]);
    expect(visibleRobotTradeMarkers([{ ...marker, time_ms: t + 1000 }], bars.slice(0,1), "1d")[0]?.logical).toBe(0);
  });

  it("never moves executions outside real candles or substitutes OHLC prices", () => {
    const t = 1800000000000;
    expect(visibleRobotTradeMarkers([
      { time_ms: t - 1, price: "2", side: "Buy", filled: true },
      { time_ms: t + 900000, price: "2", side: "Sell", filled: true },
      { time_ms: t + 1, price: "-1", side: "Buy", filled: true },
      { time_ms: t + 1, price: "1.45", side: "Buy", filled: true },
    ], candles, "5m")).toEqual([{ logical: 0, price: 1.45, side: "Buy", filled: true }]);
    expect(visibleRobotTradeMarkers([
      { time_ms: t + 1, price: "1", side: "Buy", filled: true },
    ], candles.slice().reverse(), "5m")).toEqual([]);
    expect(visibleRobotTradeMarkers([], candles, "5m")).toEqual([]);
  });
});
