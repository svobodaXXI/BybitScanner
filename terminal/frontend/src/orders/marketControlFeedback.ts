import type { AccountWorkspaceProjection } from "../accountWorkspace/accountWorkspaceStore";
import { isValidSelectedVolume } from "./selectedVolume";

/** Display only: never used to grant authority or enable a trading control. */
export function marketControlFeedback(
  paperAllowed: boolean,
  liveAllowed: boolean,
  projection: AccountWorkspaceProjection | null,
): string | null {
  if (paperAllowed || liveAllowed) return null;
  if (!projection) return "BUY/SELL: состояние выбранного счёта не подтверждено";
  if (projection.provider === "BYBIT" && projection.read_only)
    return "BUY/SELL: MAIN доступен только для чтения";
  if (projection.status !== "READY")
    return "BUY/SELL: выбранный счёт не готов";
  if (projection.provider === "BYBIT" && projection.capabilities?.market !== true)
    return "BUY/SELL: разрешение Market для MAIN не подтверждено";
  return "BUY/SELL: торговый доступ временно не подтверждён";
}

export function marketAmountFeedback(amount: string): string | null {
  return isValidSelectedVolume(amount) ? null : "Введите положительный объём в USDT";
}
