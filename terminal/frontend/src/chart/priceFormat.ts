export type ChartPriceFormat = {
  type: "custom";
  precision: number;
  minMove: number;
  formatter: (price: number) => string;
};

const compactSmallPrice = (price: number, precision: number) => {
  const formatted = price.toFixed(precision);
  const match = formatted.match(/^(-?)0\.(0{2,})([1-9]\d*)$/);
  return match ? `${match[1]}(${match[2].length})${match[3]}` : formatted;
};

export function chartPriceFormat(tickSize: number): ChartPriceFormat | null {
  if (!Number.isFinite(tickSize) || tickSize <= 0) return null;
  for (let precision = 0; precision <= 12; precision += 1) {
    const scaled = tickSize * 10 ** precision;
    if (Math.abs(scaled - Math.round(scaled)) < 1e-9) {
      return {
        type: "custom",
        precision,
        minMove: tickSize,
        formatter: (price: number) => compactSmallPrice(price, precision),
      };
    }
  }
  return null;
}

/** Display-only fallback for historical/read-only candles without a verified
 * instrument tick size. The decimal quantum is not an exchange/order tick.
 */
export function historicalChartPriceFormat(
  candles: readonly { open: number; high: number; low: number; close: number }[],
): ChartPriceFormat | null {
  let precision = 2;
  let found = false;
  for (const { open, high, low, close } of candles) {
    for (const price of [open, high, low, close]) {
      if (!Number.isFinite(price) || price <= 0) continue;
      found = true;
      const [mantissa, exponent = "0"] = price.toString().split("e");
      const places = (mantissa.split(".")[1]?.length ?? 0) - Number(exponent);
      precision = Math.min(12, Math.max(precision, places));
    }
  }
  return found ? {
    type: "custom",
    precision,
    minMove: 1 / 10 ** precision,
    formatter: (price) => compactSmallPrice(price, precision),
  } : null;
}
