import { useMemo } from "react";
import { createPortal } from "react-dom";
import type { AccountWorkspaceProjection } from "../accountWorkspace/accountWorkspaceStore";
import { formatPositionPnlPercent, positionPnlPercentFromEntryNotional } from "../marketData/positionPnl";
import { baseAssetFromSymbol } from "../marketData/symbol";
import { formatWorkingVolume, mainPositionWorkingVolume, mainPositionEntryNotional, mainEntryWorkingVolume, totalWorkingVolumes, workingVolumeTotalClass } from "../marketData/positionWorkingVolume";

const text = (value: unknown) => typeof value === "string" && value ? value : "—";
const side = (value: unknown) => {
  const normalized = text(value).toUpperCase();
  return normalized === "LONG" || normalized === "SHORT" ? normalized : "—";
};
// Match the main position badge: absent or invalid PnL is not zero.
const readPnl = (value: unknown): number | null => {
  if (typeof value !== "string" || !value.trim()) return null;
  const numeric = Number(value);
  return Number.isFinite(numeric) ? numeric : null;
};
const pnlTone = (numeric: number | null) =>
  numeric !== null && numeric > 0 ? "profit" : numeric !== null && numeric < 0 ? "loss" : "";

const formatUsdt = (value: unknown) => {
  const numeric = Number(value);
  if (!Number.isFinite(numeric)) return "—";
  if (numeric !== 0 && Math.abs(numeric) < 0.01) {
    return numeric.toFixed(6).replace(/(\.\d*?[1-9])0+$|\.0+$/, "$1");
  }
  return numeric.toFixed(2);
};

const formatPrice = (value: unknown) => {
  const raw = text(value);
  const numeric = Number(raw);
  return Number.isFinite(numeric) ? raw : "—";
};

const positionValue = (position: Record<string, unknown>) => {
  const value = Math.abs(Number(position.size) * Number(position.mark_price));
  return Number.isFinite(value) ? value : 0;
};

export function LiveAccountInventory({
  projection, activeAccountName, activeSymbol, onClose, onNavigate,
}: {
  projection: AccountWorkspaceProjection | null;
  activeAccountName: string;
  activeSymbol: string;
  onClose: () => void;
  onNavigate: (symbol: string) => void;
}) {
  const positions = useMemo(() => {
    if (!projection) return [];
    return projection.positions
      .map((position, originalIndex) => ({ position, originalIndex }))
      .sort((left, right) => {
        const leftActive = text(left.position.symbol) === activeSymbol;
        const rightActive = text(right.position.symbol) === activeSymbol;
        if (leftActive !== rightActive) return leftActive ? -1 : 1;
        const valueDifference = positionValue(right.position) - positionValue(left.position);
        return valueDifference || left.originalIndex - right.originalIndex;
      });
  }, [activeSymbol, projection]);
  const activePositionPinned = positions.length > 1 && text(positions[0]?.position.symbol) === activeSymbol;
  const mainEntryAmounts = projection?.environment === "MAINNET";
  const displayedValues = positions.map(({ position }) =>
    mainEntryAmounts ? mainPositionEntryNotional(position) : positionValue(position));
  const totalPositionValue = totalWorkingVolumes(displayedValues);
  const engagedValues = positions.map(({ position }) =>
    mainEntryAmounts ? mainEntryWorkingVolume(position, projection?.one_wv_usdt)
      : mainPositionWorkingVolume(position, projection?.one_wv_usdt));
  const totalEngagedWv = totalWorkingVolumes(engagedValues);
  const accountState = projection
    ? [projection.environment === "MAINNET" ? "MAIN" : projection.environment,
        projection.status === "READY" && !projection.read_only ? "READY"
          : projection.read_only && ["READY", "READ_ONLY"].includes(projection.status) ? "READ ONLY"
          : projection.status].join(" · ")
    : null;
  return createPortal(
    <div className="live-positions-surface" data-testid="live-positions-surface" role="presentation">
      <section aria-label="Открытые позиции" role="dialog">
        <header>
          <button aria-label="Назад к графику" onClick={onClose} type="button">‹</button>
          <div><h2>Открытые позиции</h2><span>{activeAccountName || projection?.account_id || "Активный счёт"}{accountState ? <> · <span aria-label="Состояние счёта">{accountState}</span></> : null}</span></div>
        </header>
        {projection ? <div className="live-positions-summary" aria-label="Сводка активного счёта">
          <span>Wallet<strong>{formatUsdt(projection.wallet_balance_usdt)}</strong></span>
          <span>Equity<strong>{formatUsdt(projection.total_equity_usdt)}</strong></span>
          <span><b className={workingVolumeTotalClass(totalEngagedWv)} aria-label="Всего рабочих объёмов">⚔ {formatWorkingVolume(totalEngagedWv)}</b><strong>{totalPositionValue === null ? "—" : formatUsdt(totalPositionValue)} USDT</strong></span>
        </div> : null}
        <div className="live-positions-scroll">
          {!projection ? <p role="status">Позиции временно недоступны</p>
            : positions.length === 0 ? <p role="status">Нет открытых позиций</p>
              : positions.map(({ position, originalIndex }, index) => {
                const symbol = text(position.symbol);
                const normalizedSide = side(position.side);
                const pnl = readPnl(position.unrealized_pnl);
                const percent = pnl === null ? null : positionPnlPercentFromEntryNotional(
                  pnl, Number(position.size), Number(position.average_entry),
                );
                const value = displayedValues[index];
                const navigate = () => symbol !== "—" && onNavigate(symbol);
                return <article
                  className={`live-position-row ${normalizedSide.toLowerCase()} ${symbol === activeSymbol ? "active-symbol" : ""} ${index === 0 && activePositionPinned ? "active-separated" : ""}`}
                  key={`${projection.account_id}:${projection.session_generation}:${symbol}:${originalIndex}`}
                >
                  <button aria-label={`Открыть ${symbol} в Trading Workspace`}
                    className="live-position-select" onClick={navigate} type="button" />
                  <span className="live-position-primary"><strong>{symbol}</strong><b>{normalizedSide}</b></span>
                  <span className={`live-position-pnl ${pnlTone(pnl)}`}>
                    <strong>{pnl === null ? "—" : formatUsdt(pnl)} USDT</strong>
                    <small>{percent === null ? "—" : formatPositionPnlPercent(percent)}</small>
                  </span>
                  <span className="live-position-details">
                    Объём {text(position.size)} {baseAssetFromSymbol(symbol)}
                    {value === null ? " · — USDT" : value > 0 ? ` · ${formatUsdt(value)} USDT` : ""}
                    {` · ⚔ ${formatWorkingVolume(engagedValues[index])}`}
                  </span>
                  <span className="live-position-mark">
                    <span>Цена {formatPrice(position.average_entry)}</span>
                    {text(position.mark_price) !== "—" ? <span>Mark {formatPrice(position.mark_price)}</span> : null}
                  </span>
                </article>;
              })}
        </div>
      </section>
    </div>, document.body,
  );
}
