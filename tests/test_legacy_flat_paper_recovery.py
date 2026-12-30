"""Bounded regression of the real owner store, with a temporary PAPER journal."""
from dataclasses import replace
from decimal import Decimal as D

import pytest

from terminal.domain.models import (
    Category, Execution, ExecutionDedupKey, ExecutionId, Notional, OrderId,
    OrderSide, PositionKey, PositionSide, Price, Quantity, Symbol, TradingAccountId,
)
from terminal.persistence.sqlite_store import PositionProjectionUpdate, SQLiteStore

PAPER = TradingAccountId("paper")
OTHER = TradingAccountId("other")
BLOCKER = "paper_position_not_flat_and_synced"


@pytest.fixture
def store(tmp_path):
    with SQLiteStore.open(tmp_path / "legacy.sqlite3") as owned:
        owned.initialize_robot_runtime_state(PAPER, updated_at_ms=1)
        owned.initialize_robot_autopilot_state(PAPER, updated_at_ms=1)
        owned.initialize_scanner_runtime_state(PAPER, updated_at_ms=1)
        yield owned


def historical_flat(store, symbol="BTCUSDT", account=PAPER, *, exit_qty="2",
                    close=True, engaged="0"):
    key = PositionKey(account, Category.LINEAR, Symbol(symbol), 0)
    for n, side, qty in [(1, OrderSide.BUY, "2"), (2, OrderSide.SELL, exit_qty)]:
        if n == 2 and not close:
            break
        fill = Execution(
            dedup_key=ExecutionDedupKey(account, Category.LINEAR, ExecutionId(f"{symbol}-{n}")),
            order_id=OrderId(f"{symbol}-order-{n}"), symbol=key.symbol, side=side,
            price=Price(D("10") if n == 1 else D("11")), quantity=Quantity(D(qty)),
            fee=D("0.01"), exchange_timestamp_ms=100*n,
        )
        store.apply_execution_once(fill, PositionProjectionUpdate(
            position_key=key, side=PositionSide.LONG if n == 1 else PositionSide.FLAT,
            quantity=Quantity(D("2") if n == 1 else D("0")),
            average_entry=Price(D("10")) if n == 1 else None,
            realized_pnl=D("0") if n == 1 else D("2"),
            accumulated_fee=D("0.01")*n,
            engaged_notional=Notional(D("20") if n == 1 else D(engaged)),
            sync_state="reconciliation_required", expected_version=None if n == 1 else 1,
            updated_at_ms=100*n,
        ))
    return key


def repair(store, account=PAPER):
    return store.reconcile_legacy_flat_paper_positions(account, updated_at_ms=500)


def test_legacy_flat_recovers_all_only_paper_and_is_idempotent(store):
    keys = [historical_flat(store), historical_flat(store, "ETHUSDT")]
    foreign = historical_flat(store, "BTCUSDT", OTHER)
    before = [store.get_position_projection(k) for k in keys]
    other = store.get_position_projection(foreign)
    journal = store.load_executions()
    assert store.paper_shutdown_blocker(PAPER) == BLOCKER
    assert repair(store, OTHER) == ()
    assert repair(store) == ("BTCUSDT", "ETHUSDT")
    assert store.paper_shutdown_blocker(PAPER) is None
    for key, original in zip(keys, before):
        assert store.get_position_projection(key) == replace(
            original, version=original.version+1, updated_at_ms=500, sync_state="synced")
        assert store.get_reconciliation_checkpoint(key) is None
    assert store.get_position_projection(foreign) == other
    assert store.load_executions() == journal
    assert repair(store) == ()
    assert store.get_position_projection(keys[0]).version == 3


@pytest.mark.parametrize("bad", ["net", "open", "engaged", "checkpoint", "future"])
def test_legacy_flat_refuses_entire_batch_if_any_evidence_unproven(store, bad):
    good = historical_flat(store)
    other = historical_flat(store, "ETHUSDT", exit_qty="1" if bad == "net" else "2",
                            close=bad != "open", engaged="1" if bad == "engaged" else "0")
    if bad == "checkpoint":
        store.begin_reconciliation(
            other, generation=1, exchange_snapshot_at_ms=250, exchange_sequence=None,
            started_at_ms=250, expected_version=None, updated_at_ms=250,
        )
    before = [store.get_position_projection(k) for k in (good, other)]
    journal = store.load_executions()
    assert store.reconcile_legacy_flat_paper_positions(
        PAPER, updated_at_ms=150 if bad == "future" else 500) == ()
    assert [store.get_position_projection(k) for k in (good, other)] == before
    assert store.load_executions() == journal
    assert store.paper_shutdown_blocker(PAPER) is not None


def test_legacy_recovery_refused_while_autopilot_not_off(store):
    key = historical_flat(store)
    original = store.get_position_projection(key)
    store.update_robot_autopilot_state(PAPER, mode="PAPER_AUTO", expected_version=1,
                                       updated_at_ms=300)
    assert repair(store) == ()
    assert store.get_position_projection(key) == original
    assert store.paper_shutdown_blocker(PAPER) == "autopilot_not_durably_off"


def test_legacy_flat_preserves_existing_box_baseline(store):
    from tests.test_box_plan_persistence import snapshot

    key = historical_flat(store)
    plan, _ = store.save_box_plan_only(snapshot=snapshot(), created_at_ms=3001)
    assert plan.symbol == key.symbol
    assert store.begin_box_attempt_ownership(plan.candidate_id)
    before = store.get_position_projection(key)
    assert repair(store) == ()
    assert store.get_position_projection(key) == before
    assert store.paper_shutdown_blocker(PAPER) == BLOCKER


def test_legacy_flat_version_gap_is_not_repaired(store):
    key = historical_flat(store)
    original = store.get_position_projection(key)
    # Model an unexplained historical projection revision through the same
    # fixture-level writer used by existing Box ownership regression tests.
    with store._transaction():
        store._write_projection(PositionProjectionUpdate(
            position_key=key, side=original.side, quantity=original.quantity,
            average_entry=original.average_entry, realized_pnl=original.realized_pnl,
            accumulated_fee=original.accumulated_fee, engaged_notional=original.engaged_notional,
            sync_state=original.sync_state, expected_version=original.version, updated_at_ms=300,
        ))
    before = store.get_position_projection(key)
    assert before.version == 3 and len(store.load_executions()) == 2
    assert repair(store) == ()
    assert store.get_position_projection(key) == before
