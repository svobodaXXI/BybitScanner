"""Read-only, first-entry SIMULATION portfolio risk; no admission or order."""
from decimal import Decimal

from retest_account_risk import account_risk_limit
from terminal.application.paper_daily_equity import compute_simulation_daily_equity
from terminal.application.robot_autopilot import daily_loss_gate_facts
from terminal.application.robot_portfolio import (
    collect_simulation_first_entry_portfolio_facts, paper_open_exposure_ready,
)


def read_simulation_first_wedge_risk(store, account, *, observed_source, now_ms):
    """Bind the original observed state to the current isolated ledger.

    Local CAS revision is independent of historical source revision. Only a
    pristine first-entry account is supported. A later trade needs its own
    fully bound commitment/fill/protection path, not this empty-ledger proof.
    """
    from research.simulator_v2.wedge_historical_market import _record

    source = _record(observed_source)
    if "candidate" not in observed_source or type(now_ms) is not int:
        raise ValueError("observed Wedge approval evidence required")
    current = store.get_robot_candidate(source.candidate_id)
    if (current is None or current.trading_account_id != account
            or current.status != "APPROVED" or current.symbol != source.symbol
            or current.signal_snapshot != source.signal_snapshot
            or current.snapshot_sha256 != source.snapshot_sha256
            or current.robot_state != source.robot_state
            or current.approved_at_ms != source.approved_at_ms
            or current.updated_at_ms != source.updated_at_ms
            or not source.updated_at_ms <= now_ms or current.state_revision != 1
            or store.get_robot_reentry_attempt_index(account, current.candidate_id) != 1
            or store.get_robot_reentry_attempt_risk(account, current.candidate_id)
                != Decimal(observed_source["reserved_risk"])):
        raise ValueError("isolated Wedge state/reservation mismatch")
    snapshots = []
    portfolio = collect_simulation_first_entry_portfolio_facts(
        store, account, _read_snapshot_out=snapshots)
    if not paper_open_exposure_ready(portfolio):
        return None, portfolio
    snapshot, = snapshots
    record = snapshot.paper_account
    equity = compute_simulation_daily_equity(
        {"trading_account_id": record.trading_account_id.value,
         "initial_deposit_usdt": record.initial_deposit_usdt,
         "equity_usdt": record.equity_usdt, "version": record.version,
         "updated_at_ms": record.updated_at_ms},
        snapshot.rows["executions"], snapshot.rows["position_projections"],
        trading_account_id=account.value, as_of_ms=now_ms, marks={}, max_mark_age_ms=0)
    gate = daily_loss_gate_facts(equity, store.load_robot_auto_decisions(account), enabled=True)
    # The shared collector has proved *all* account commands/orders/fills/
    # positions empty in this exact transaction; no committed worst-case loss.
    return account_risk_limit(daily_gate=gate, committed_worst_case_usdt=()), portfolio
