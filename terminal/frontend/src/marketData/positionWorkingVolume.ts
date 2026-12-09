/** Display-only values; never used for admission or order sizing. */
export function readWorkingVolume(value: unknown): number | null {
  if (typeof value !== "string" && typeof value !== "number") return null;
  if (typeof value === "string" && !value.trim()) return null;
  const numeric = Number(value);
  return Number.isFinite(numeric) && numeric >= 0 ? numeric : null;
}

/** Entry notional of the remaining open MAIN quantity, independent of mark. */
export function mainPositionEntryNotional(position: Record<string, unknown>): number | null {
  const size = Math.abs(Number(position.size));
  const price = readWorkingVolume(position.average_entry);
  if (!Number.isFinite(size) || size <= 0 || price === null || price <= 0) return null;
  const value = size * price;
  return Number.isFinite(value) && value > 0 ? value : null;
}

/** MAIN UI swords use the same entry notional as the displayed USDT amount. */
export function mainEntryWorkingVolume(position: Record<string, unknown>, oneWvUsdt: unknown): number | null {
  const entry = mainPositionEntryNotional(position);
  const unit = readWorkingVolume(oneWvUsdt);
  if (entry === null || unit === null || unit <= 0) return null;
  const value = entry / unit;
  return Number.isFinite(value) ? value : null;
}

export function mainPositionWorkingVolume(
  position: Record<string, unknown>, oneWvUsdt: unknown,
): number | null {
  if (position.engaged_wv !== undefined) return readWorkingVolume(position.engaged_wv);
  const unit = readWorkingVolume(oneWvUsdt);
  const quantity = readWorkingVolume(position.size);
  const mark = readWorkingVolume(position.mark_price);
  const average = readWorkingVolume(position.average_entry);
  const reference = mark !== null && mark > 0 ? mark : average;
  if (unit === null || unit <= 0 || quantity === null || quantity <= 0 ||
      reference === null || reference <= 0) return null;
  const value = quantity * reference / unit;
  return Number.isFinite(value) ? value : null;
}

export function totalWorkingVolumes(values: readonly (number | null)[]): number | null {
  let total = 0;
  for (const value of values) {
    if (value === null) return null;
    total += value;
  }
  return Number.isFinite(total) ? total : null;
}

export function formatWorkingVolume(value: number | null): string {
  return value === null ? "—" : value.toFixed(1);
}

export function workingVolumeTotalClass(value: number | null): string {
  return value === null ? "working-volume-total" :
    value >= 20 ? "working-volume-total is-high" : "working-volume-total is-normal";
}
