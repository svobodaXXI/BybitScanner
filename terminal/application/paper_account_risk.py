"""Read-only canonical PAPER/SIMULATION account risk facts, no sidecar or runtime."""
from __future__ import annotations

import os
from decimal import Decimal
from typing import Any, Callable, Mapping

from mirror_retest_observer import AccountFacts
from retest_account_risk import position_worst_case_loss_usdt
from terminal.application.paper_daily_equity import msk_day_start_ms
from terminal.application.robot_autopilot import daily_loss_gate_enabled
from terminal.domain.models import Symbol, TradingAccountId
from terminal.persistence.sqlite_store import SQLiteStore

PAPER_FEE_RATE = Decimal("0.0006")   # documented PAPER per-side fee (paper_runtime.py plan fee)


def read_account_facts(
    reader: SQLiteStore, account: TradingAccountId, *, now_ms: int,
    environ: Mapping[str, str] | None = None,
    daily_marks: Callable[[], tuple[Mapping[str, Any], int]] | None = None,
    _portfolio_snapshot=None,
    _risk_candidates=None,
    _active_limits=None,
) -> AccountFacts:
    """Daily-loss gate facts and committed worst-case losses; unknown parts stay None (-> WAIT).

    The gate is the PAPER_AUTO one (``robot_autopilot_shadow._daily_loss_gate``): with ``daily_marks`` (the
    runtime's fresh mark snapshot, ``PaperRuntime._prepare_autopilot_daily_marks``) open positions are valued
    exactly as Autopilot values them; without it they make the gate unavailable (-> WAIT).
    """

    from terminal.application.robot_autopilot_shadow import _daily_loss_gate

    # The audit partition depends only on the explicit clock, not on account equity.
    # The authoritative daily-loss gate below still replays the full journal once.
    if type(now_ms) is not int:
        raise ValueError("explicit integer as_of_ms and non-negative max_mark_age_ms are required")
    business_date, _ = msk_day_start_ms(now_ms)
    decisions = reader.load_robot_auto_decisions_for_admission(
        account, candidate_ref="", source_identity="", policy_version="",
        business_date_msk=str(business_date))
    gate = _daily_loss_gate(
        reader, account, now_ms=now_ms, decisions=decisions,
        enabled=daily_loss_gate_enabled(os.environ if environ is None else environ),
        daily_marks=daily_marks,
        **({"_portfolio_snapshot": _portfolio_snapshot}
           if _portfolio_snapshot is not None else {}))

    committed = read_account_commitments(
        reader, account, _portfolio_snapshot=_portfolio_snapshot,
        _risk_candidates=_risk_candidates, _active_limits=_active_limits)
    return AccountFacts(daily_gate=gate, committed_worst_case_usdt=committed)


def read_account_commitments(
    reader, account, *, _portfolio_snapshot=None,
    _risk_candidates=None, _active_limits=None,
):
    """Collect authoritative loss commitments independently of the daily gate."""
    committed: list[Any] = []
    if _portfolio_snapshot is not None and _portfolio_snapshot.account != account:
        raise ValueError("portfolio snapshot account mismatch")
    trade_rows = (reader.load_open_robot_trades(account) if _portfolio_snapshot is None
                  else _portfolio_snapshot.open_robot_trades)
    trades = {trade.symbol.value: trade for trade in trade_rows}
    for position in reader.load_open_position_projections(account):
        trade = trades.get(position.position_key.symbol.value)
        if trade is None:
            committed.append(None)          # exposure without Robot STOP terms: unknown
            continue
        committed.append(position_worst_case_loss_usdt(
            direction=trade.direction, quantity=trade.entry_quantity, entry_price=trade.average_entry,
            stop_price=trade.stop_price, fee_rate=PAPER_FEE_RATE))
    candidates = (reader.load_robot_candidates_by_status(account, ("APPROVED", "OPEN"))
                  if _risk_candidates is None else tuple(_risk_candidates))
    if any(candidate.trading_account_id != account
           or candidate.status not in {"APPROVED", "OPEN"} for candidate in candidates):
        raise ValueError("risk candidate snapshot is invalid")
    # Within the existing owner Admission snapshot, one authoritative
    # account-wide read replaces N symbol reads. No caller-supplied rows or
    # cached risk inputs; off-owner observation retains its original path.
    limits_by_symbol = None
    if _active_limits is not None:
        limits_by_symbol = {}
        for order in _active_limits:
            if order.trading_account_id != account:
                raise ValueError("active LIMIT snapshot account mismatch")
            limits_by_symbol.setdefault(order.symbol.value, []).append(order)
    elif candidates and reader.in_robot_admission_transaction():
        limits_by_symbol = {}
        for order in reader.load_active_paper_limits_for_account(account):
            limits_by_symbol.setdefault(order.symbol.value, []).append(order)
    for candidate in candidates:
        orders = (reader.load_active_paper_limits(account, Symbol(candidate.symbol.value))
                  if limits_by_symbol is None else limits_by_symbol.get(candidate.symbol.value, ()))
        if orders:
            # Box retains the existing conservative whole-grid bound.
            # Standalone native entry risk uses the same durable proof as
            # the entry account guard; any other obligation stays unknown.
            snapshot = candidate.signal_snapshot or {}
            if snapshot.get("pattern") == "IKIGAI_BOX":
                plan = snapshot.get("plan")
                loss = ((plan or {}).get("full_position") or {}).get("net_stop_loss")
                committed.append(Decimal(str(loss)) if loss is not None else None)
            else:
                from terminal.application.triangle_impulse_entry import native_pending_entry_loss
                committed.append(native_pending_entry_loss(reader, candidate, orders[0])
                                 if len(orders) == 1 else None)
    return committed
