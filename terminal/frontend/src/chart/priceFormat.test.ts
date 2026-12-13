import { describe, expect, it } from "vitest";
import { chartPriceFormat, historicalChartPriceFormat } from "./priceFormat";

describe("authoritative chart tick size", () => {
  it("configures native ONGUSDT precision and minimum move", () => {
    const format = chartPriceFormat(0.00001);
    expect(format).toMatchObject({
      type: "custom",
      precision: 5,
      minMove: 0.00001,
    });
    expect(format?.formatter(0.169)).toBe("0.16900");
  });

  it("supports non-power-of-ten tick sizes", () => {
    const format = chartPriceFormat(0.25);
    expect(format).toMatchObject({
      type: "custom",
      precision: 2,
      minMove: 0.25,
    });
    expect(format?.formatter(64_000.5)).toBe("64000.50");
  });

  it("compacts only prices with at least two leading fractional zeros", () => {
    expect(chartPriceFormat(0.00001)?.formatter(0.11203)).toBe("0.11203");
    expect(chartPriceFormat(0.00001)?.formatter(0.01234)).toBe("0.01234");
    expect(chartPriceFormat(0.000001)?.formatter(0.003367)).toBe("(2)3367");
    expect(chartPriceFormat(0.0000001)?.formatter(0.0003367)).toBe("(3)3367");
    expect(chartPriceFormat(0.00000001)?.formatter(0.00003367)).toBe("(4)3367");
  });
});

describe("historical display precision without exchange tick metadata", () => {
  it("uses observed decimal places, including scientific notation", () => {
    const format = historicalChartPriceFormat([{ open: 1e-8, high: 1.24e-8, low: 1e-8, close: 1.2e-8 }]);
    expect(format).toMatchObject({ precision: 10, minMove: 1e-10 });
    expect(format?.formatter(1.24e-8)).toBe("(7)124");
  });
  it("keeps the existing two-decimal minimum and rejects absent evidence", () => {
    expect(historicalChartPriceFormat([{ open: 100, high: 101, low: 99, close: 100 }]))
      .toMatchObject({ precision: 2, minMove: 0.01 });
    expect(historicalChartPriceFormat([])).toBeNull();
    expect(historicalChartPriceFormat([{ open: NaN, high: Infinity, low: -1, close: 0 }])).toBeNull();
  });
});
