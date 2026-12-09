"""Atomic Robot STOP reentry lineage in the *existing* PAPER SQLite/Dairy.

No runtime, exchange or VPS is started. The same BEGIN IMMEDIATE Robot
admission transaction owns candidate+attempt; original trade/STOP evidence is
read from canonical robot_trades, executions and protection obligations.
"""
import sqlite3
from decimal import Decimal

import pytest

from terminal.diary.reentry import ReentryDiaryReader
from terminal.domain.models import Symbol, TradingAccountId
from terminal.persistence.sqlite_store import PersistenceError, SQLiteStore


ACCOUNT = TradingAccountId("paper")
THESIS = "f" * 64


@pytest.fixture
def prepared(tmp_path):
    path = tmp_path / "paper.sqlite3"
    store = SQLiteStore.open(path)
    state = store.initialize_robot_runtime_state(ACCOUNT, updated_at_ms=0)
    store.update_robot_runtime_state(
        ACCOUNT, mode="ROBOT_RUNNING", recovery_status="READY",
        reason=None, expected_version=state.version, updated_at_ms=1,
    )
    store.create_robot_candidate(
        candidate_id="first", trading_account_id=ACCOUNT,
        symbol=Symbol("LABUSDT"), status="APPROVED",
        signal_snapshot={
            "symbol": "LABUSDT", "pattern": "MIRROR",
            "robot_handoff_ready": True,
            "mirror_entry": {
                "direction": "LONG", "source_timeframe": "1",
                "level_id": "lvl-0123456789abcdef01234567",
                "level_timeframe": "1", "level_source": "swing_zone",
                "level_pattern": None, "level_side": "lower",
                "level_breakout_direction": "DOWN", "level_breakout_close_ms": 60_000,
                "breakout_time_ms": 60_000,
                "reference": "100", "stop": "99", "target": "110",
                "structural_stop": "99", "stop_kind": "STRUCTURAL",
                "potential_percent": "10", "reward_risk": "5",
                "confirmation": {
                    "close_time_ms": 120_000, "timeframe": "1",
                    "kind": "ENGULFING",
                },
            },
        },
        approved_at_ms=100, updated_at_ms=100,
    )
    with store.robot_admission_transaction():
        assert store.create_robot_reentry_campaign(
            account=ACCOUNT, campaign_id="thesis-lab-long",
            first_candidate_id="first", frozen_thesis_sha256=THESIS,
            direction="LONG", original_risk_budget_usdt=Decimal("10"),
            reserved_risk_usdt=Decimal("4"), reserved_at_ms=110,
        )
    with sqlite3.connect(path) as con:
        con.execute("UPDATE robot_candidates SET status='CLOSED', updated_at_ms=310 WHERE candidate_id='first'")
        con.execute(
            """INSERT INTO robot_trades (
               trade_id,trading_account_id,candidate_id,symbol,direction,
               pattern,source_timeframe,signal_time_ms,entry_time_ms,entry_path,
               actual_wv,average_entry,stop_price,take_price,
               exit_time_ms,exit_price,exit_reason,realized_pnl_usdt,
               realized_pnl_pct,fees_costs_usdt,version,created_at_ms,
               updated_at_ms,entry_quantity,entry_position_version
            ) VALUES ('trade-1','paper','first','LABUSDT','LONG',
              'MIRROR','1',120,180,'LIMIT','1','1','0.9','1.2',
              300,'0.9','STOP','-2','-2','0.5',2,180,310,'10',2)"""
        )
        con.execute(
            """INSERT INTO paper_protection_obligations (
              obligation_id,trade_id,trading_account_id,symbol,protection_version,
              winning_leg,trigger_price,observed_exit_price,observed_quantity,
              market_event_id,source_received_at_ms,latched_at_ms,order_id,
              exec_id,status,version,updated_at_ms
            ) VALUES ('obligation-1','trade-1','paper','LABUSDT',1,'STOP',
                      '0.9','0.9','10','tick-1',390,395,'stop-order-1',
                      'stop-exec-1','RESOLVED',1,400)"""
        )
        con.execute(
            """INSERT INTO executions (
               trading_account_id,category,exec_id,order_id,symbol,side,
               price,quantity,fee,exchange_timestamp_ms)
               VALUES ('paper','linear','stop-exec-1','stop-order-1',
                       'LABUSDT','Sell','0.9','10','0.1',300)"""
        )
        con.execute(
            """INSERT INTO position_projections (
              trading_account_id,category,symbol,position_idx,side,quantity,
              average_entry,realized_pnl,accumulated_fee,engaged_notional,
              sync_state,version,updated_at_ms)
              VALUES ('paper','linear','LABUSDT',0,'Flat','0',NULL,
                      '-2','0.5','0','synced',3,400)"""
        )
    store.create_robot_candidate(
        candidate_id="second", trading_account_id=ACCOUNT,
        symbol=Symbol("LABUSDT"), status="APPROVED",
        signal_snapshot={"pattern": "L-shape", "test": "second"},
        approved_at_ms=450, updated_at_ms=450,
    )
    try:
        yield store, path
    finally:
        store.close()


def reserve(store, **override):
    args = dict(
        account=ACCOUNT, campaign_id="thesis-lab-long",
        candidate_id="second", frozen_thesis_sha256=THESIS,
        direction="LONG", previous_stop_exec_id="stop-exec-1",
        confirmed_at_ms=420, reserved_risk_usdt=Decimal("4"),
        reserved_at_ms=460, strategy_confirmation_proven=True,
    )
    args.update(override)
    return store.reserve_robot_stop_reentry(**args)


def count(path):
    with sqlite3.connect(path) as con:
        return con.execute("SELECT count(*) FROM robot_reentry_attempts").fetchone()[0]


def test_new_pattern_reserves_once_and_diary_reuses_canonical_statistical_facts(prepared):
    store, path = prepared
    with store.robot_admission_transaction():
        assert reserve(store) is True
    with store.robot_admission_transaction():
        assert reserve(store) is False
    assert count(path) == 2
    diary = ReentryDiaryReader(path).load()[0]
    assert [a.candidate_id for a in diary.attempts] == ["first", "second"]
    assert diary.attempts[0].exit_reason == "STOP"
    assert diary.attempts[0].known_net_pnl_usdt == Decimal("-2.5")
    assert diary.attempts[1].status == "RESERVED_OR_UNFILLED"
    assert diary.known_net_pnl_usdt is None


def test_reservation_requires_existing_robot_admission_transaction(prepared):
    store, path = prepared
    with pytest.raises(PersistenceError, match="transaction"):
        reserve(store)
    assert count(path) == 1


@pytest.mark.parametrize("mutate", [
    {"previous_stop_exec_id": "fake-stop"},
    {"confirmed_at_ms": 300},
    {"strategy_confirmation_proven": False},
    {"frozen_thesis_sha256": "a" * 64},
    {"direction": "SHORT"},
    {"reserved_risk_usdt": Decimal("8")},
    {"reserved_risk_usdt": Decimal("NaN")},
])
def test_unproven_stop_frozen_thesis_risk_or_confirmation_blocks(prepared, mutate):
    store, path = prepared
    with pytest.raises(PersistenceError), store.robot_admission_transaction():
        reserve(store, **mutate)
    assert count(path) == 1


def test_rollback_protects_candidate_attempt_slot(prepared):
    store, path = prepared
    with pytest.raises(RuntimeError), store.robot_admission_transaction():
        assert reserve(store)
        raise RuntimeError("crash before commit")
    assert count(path) == 1
    with store.robot_admission_transaction():
        assert reserve(store)
    assert count(path) == 2


def test_active_position_or_pending_limit_disallows_retry(prepared):
    store, path = prepared
    with sqlite3.connect(path) as con:
        con.execute("UPDATE position_projections SET side='Long',quantity='1' WHERE symbol='LABUSDT'")
    with pytest.raises(PersistenceError, match="FLAT"), store.robot_admission_transaction():
        reserve(store)
    with sqlite3.connect(path) as con:
        con.execute("UPDATE position_projections SET side='Flat',quantity='0' WHERE symbol='LABUSDT'")
        con.execute(
            """INSERT INTO paper_limit_orders (
               order_id,order_link_id,trading_account_id,symbol,side,price,
               quantity,filled_quantity,time_in_force,status,created_at_ms,updated_at_ms)
               VALUES ('pending','pending-link','paper','LABUSDT','Buy','1',
                       '1','0','GTC','open',410,410)"""
        )
    with pytest.raises(PersistenceError, match="exposure"), store.robot_admission_transaction():
        reserve(store)
    assert count(path) == 1


def test_pending_protection_command_blocks_new_entry(prepared):
    store, path = prepared
    with sqlite3.connect(path) as con:
        con.execute(
            """INSERT INTO protection_projections (
              trading_account_id,category,symbol,position_idx,status,
              take_profit,stop_loss,trailing_stop,pending_command_id,
              version,evidence_at_ms,updated_at_ms)
              VALUES ('paper','linear','LABUSDT',0,'pending',
                      NULL,NULL,NULL,'pending-protection',1,400,400)"""
        )
    with pytest.raises(PersistenceError, match="pending STOP/TAKE"), store.robot_admission_transaction():
        reserve(store)
    assert count(path) == 1


def test_missing_actual_fill_or_resolved_stop_never_reserves(prepared):
    store, path = prepared
    with sqlite3.connect(path) as con:
        con.execute("DELETE FROM executions WHERE exec_id='stop-exec-1'")
    with pytest.raises(PersistenceError, match="execution"), store.robot_admission_transaction():
        reserve(store)
    assert count(path) == 1


def test_missing_fee_never_grants_unlimited_retries(prepared):
    store, path = prepared
    with sqlite3.connect(path) as con:
        con.execute("UPDATE robot_trades SET fees_costs_usdt=NULL WHERE trade_id='trade-1'")
    with pytest.raises(PersistenceError, match="STOP"), store.robot_admission_transaction():
        reserve(store)
    assert count(path) == 1


def test_conflicting_original_reservation_is_not_silently_reset(prepared):
    store, path = prepared
    # Initial candidate is closed; future init must not silently overwrite it.
    with pytest.raises(PersistenceError), store.robot_admission_transaction():
        store.create_robot_reentry_campaign(
            account=ACCOUNT, campaign_id="thesis-lab-long",
            first_candidate_id="second", frozen_thesis_sha256=THESIS,
            direction="LONG", original_risk_budget_usdt=Decimal("10"),
            reserved_risk_usdt=Decimal("4"), reserved_at_ms=460,
        )
    assert count(path) == 1


def test_same_frozen_thesis_cannot_restart_as_new_campaign_to_reset_budget(prepared):
    store, path = prepared
    with pytest.raises(PersistenceError, match="already reserved"), store.robot_admission_transaction():
        store.create_robot_reentry_campaign(
            account=ACCOUNT, campaign_id="new-budget-reset",
            first_candidate_id="second", frozen_thesis_sha256=THESIS,
            direction="LONG", original_risk_budget_usdt=Decimal("1000"),
            reserved_risk_usdt=Decimal("1"), reserved_at_ms=460,
        )
    assert count(path) == 1


def test_third_fresh_pattern_allowed_fourth_denied_without_new_budget(prepared):
    store, path = prepared
    with store.robot_admission_transaction():
        assert reserve(store)
    with sqlite3.connect(path) as con:
        con.execute("UPDATE robot_candidates SET status='CLOSED',updated_at_ms=610 WHERE candidate_id='second'")
        con.execute(
            """INSERT INTO robot_trades (
               trade_id,trading_account_id,candidate_id,symbol,direction,
               pattern,source_timeframe,signal_time_ms,entry_time_ms,entry_path,
               actual_wv,average_entry,stop_price,take_price,
               exit_time_ms,exit_price,exit_reason,realized_pnl_usdt,
               realized_pnl_pct,fees_costs_usdt,version,created_at_ms,
               updated_at_ms,entry_quantity,entry_position_version)
              VALUES ('trade-2','paper','second','LABUSDT','LONG',
                      'L-shape','1',420,470,'LIMIT','1','1','0.9','1.2',
                      600,'0.9','STOP','-1.5','-1.5','0.2',2,470,610,'10',4)"""
        )
        con.execute(
            """INSERT INTO paper_protection_obligations (
              obligation_id,trade_id,trading_account_id,symbol,protection_version,
              winning_leg,trigger_price,observed_exit_price,observed_quantity,
              market_event_id,source_received_at_ms,latched_at_ms,order_id,
              exec_id,status,version,updated_at_ms)
              VALUES ('obligation-2','trade-2','paper','LABUSDT',1,'STOP',
                      '0.9','0.9','10','tick-2',620,630,'stop-order-2',
                      'stop-exec-2','RESOLVED',1,640)"""
        )
        con.execute(
            """INSERT INTO executions (
               trading_account_id,category,exec_id,order_id,symbol,side,
               price,quantity,fee,exchange_timestamp_ms)
               VALUES ('paper','linear','stop-exec-2','stop-order-2',
                       'LABUSDT','Sell','0.9','10','0.1',600)"""
        )
    store.create_robot_candidate(
        candidate_id="third", trading_account_id=ACCOUNT,
        symbol=Symbol("LABUSDT"), status="APPROVED",
        signal_snapshot={"pattern": "Falling Wedge", "test": "third"},
        approved_at_ms=750, updated_at_ms=750,
    )
    with store.robot_admission_transaction():
        assert reserve(
            store, candidate_id="third", previous_stop_exec_id="stop-exec-2",
            confirmed_at_ms=700, reserved_at_ms=760,
            reserved_risk_usdt=Decimal("5"),
        )
    assert count(path) == 3
    store.create_robot_candidate(
        candidate_id="fourth", trading_account_id=ACCOUNT,
        symbol=Symbol("LABUSDT"), status="APPROVED",
        signal_snapshot={"pattern": "MIRROR", "test": "fourth"},
        approved_at_ms=850, updated_at_ms=850,
    )
    with pytest.raises(PersistenceError, match="maximum"), store.robot_admission_transaction():
        reserve(
            store, candidate_id="fourth", previous_stop_exec_id="stop-exec-3",
            confirmed_at_ms=800, reserved_at_ms=860,
            reserved_risk_usdt=Decimal("1"),
        )
    assert count(path) == 3


def test_mixed_closed_attempt_costs_are_counted_but_catapult_does_not_authorize_retry(prepared):
    from unittest.mock import patch
    from terminal.application.robot_manual_close_proof import RobotManualCloseEvidence

    store, path = prepared
    with store.robot_admission_transaction():
        assert reserve(store)
    # Isolated budget-layer fixture. Exact real owner CATAPULT_FULL identity,
    # command, fees and fill are tested separately in the PAPER owner suite.
    store.create_robot_trade(
        trade_id="trade-2", trading_account_id=ACCOUNT,
        candidate_id="second", symbol=Symbol("LABUSDT"), direction="LONG",
        pattern="Falling Wedge", source_timeframe="1", signal_time_ms=420,
        entry_time_ms=470, entry_path="LIMIT", actual_wv=Decimal("1"),
        average_entry=Decimal("1"), stop_price=Decimal("0.8"),
        take_price=Decimal("1.2"), entry_quantity=Decimal("10"),
        entry_position_version=4, created_at_ms=470,
    )
    store.close_robot_trade(
        "trade-2", exit_time_ms=600, exit_price=Decimal("0.85"),
        exit_reason="CATAPULT_FULL", realized_pnl_usdt=Decimal("-1.5"),
        realized_pnl_pct=Decimal("-17"), fees_costs_usdt=Decimal("0.2"),
        updated_at_ms=610,
    )
    store.create_robot_candidate(
        candidate_id="third", trading_account_id=ACCOUNT,
        symbol=Symbol("LABUSDT"), status="APPROVED",
        signal_snapshot={"pattern": "Falling Wedge", "test": "third"},
        approved_at_ms=750, updated_at_ms=750,
    )
    with store.robot_admission_transaction():
        campaign = store._connection.execute(
            "SELECT * FROM robot_reentry_campaigns WHERE campaign_id=?",
            ("thesis-lab-long",),
        ).fetchone()
        rows = store._connection.execute(
            "SELECT * FROM robot_reentry_attempts WHERE campaign_id=? ORDER BY attempt_index",
            ("thesis-lab-long",),
        ).fetchall()
        with patch(
            "terminal.application.robot_manual_close_proof.load_historical_robot_catapult_close",
            return_value=None,
        ):
            with pytest.raises(PersistenceError, match="CATAPULT_FULL closure missing"):
                store._prove_closed_reentry_campaign_spend(ACCOUNT, campaign, rows)
        with patch(
            "terminal.application.robot_manual_close_proof.load_historical_robot_catapult_close",
            return_value=RobotManualCloseEvidence(
                600, Decimal("0.85"), Decimal("-1.5"), Decimal("-17"), Decimal("0.2"),
            ),
        ) as proof:
            # STOP 2 + 0.5; CATAPULT 1.5 + 0.2. Frozen budget stays 10.
            spent, exit_ms, last_stop, has_catapult = (
                store._prove_closed_reentry_campaign_spend(ACCOUNT, campaign, rows)
            )
            assert (spent, exit_ms, last_stop, has_catapult) == (
                Decimal("4.2"), 600, None, True,
            )
            assert Decimal(campaign["original_risk_budget_usdt"]) - spent == Decimal("5.8")
            proof.assert_called_once_with(store, "trade-2")
            with pytest.raises(PersistenceError, match="shared impulse admission"):
                reserve(store, candidate_id="third", confirmed_at_ms=700,
                        reserved_at_ms=760, reserved_risk_usdt=Decimal("1"))
    assert count(path) == 2


def test_restart_with_outstanding_retry_limit_preserves_slot_and_blocks_new_order(prepared):
    """Crash/reopen after attempt 2 approval never loses its pending LIMIT.

    The authoritative PAPER SQLite remains the only ledger. An outstanding
    limit cannot be treated as a STOP, a flat ready slot, or a new campaign.
    """
    store, path = prepared
    with store.robot_admission_transaction():
        assert reserve(store)
    # Simulated durable resting order, exactly the existing PAPER schema.
    with sqlite3.connect(path) as con:
        con.execute(
            """INSERT INTO paper_limit_orders
               (order_id,order_link_id,trading_account_id,symbol,side,price,
                quantity,filled_quantity,time_in_force,status,created_at_ms,updated_at_ms)
               VALUES ('retry-limit','retry-link','paper','LABUSDT','Buy','1',
                       '1','0','GTC','open',470,470)"""
        )
    # Closing the owner connection models a process failure while the order
    # is outstanding; the new owner must observe the same durable state.
    store.close()
    with SQLiteStore.open(path) as recovered:
        rows = recovered._connection.execute(
            "SELECT attempt_index,candidate_id FROM robot_reentry_attempts "
            "ORDER BY attempt_index"
        ).fetchall()
        assert [(r[0], r[1]) for r in rows] == [(1, "first"), (2, "second")]
        order = recovered._connection.execute(
            "SELECT status,filled_quantity FROM paper_limit_orders "
            "WHERE order_id='retry-limit'"
        ).fetchone()
        assert tuple(order) == ("open", "0")
        with recovered.robot_admission_transaction():
            assert reserve(recovered) is False  # idempotent: no new slot
        recovered.create_robot_candidate(
            candidate_id="third", trading_account_id=ACCOUNT,
            symbol=Symbol("LABUSDT"), status="APPROVED",
            signal_snapshot={"pattern": "L-shape", "test": "third"},
            approved_at_ms=570, updated_at_ms=570,
        )
        with pytest.raises(PersistenceError), recovered.robot_admission_transaction():
            reserve(
                recovered, candidate_id="third", reserved_at_ms=580,
                confirmed_at_ms=540,
            )
    assert count(path) == 2


def test_restart_with_partially_filled_retry_blocks_new_attempt(prepared):
    """Partial entry after restart is exposure, never a fresh STOP attempt."""
    store, path = prepared
    with store.robot_admission_transaction():
        assert reserve(store)
    with sqlite3.connect(path) as con:
        con.execute(
            """INSERT INTO paper_limit_orders
               (order_id,order_link_id,trading_account_id,symbol,side,price,
                quantity,filled_quantity,time_in_force,status,created_at_ms,updated_at_ms)
               VALUES ('retry-partial','retry-partial-link','paper','LABUSDT',
                       'Buy','1','1','0.4','GTC','partially_filled',470,490)"""
        )
    store.close()
    with SQLiteStore.open(path) as recovered:
        with recovered.robot_admission_transaction():
            assert reserve(recovered) is False
        recovered.create_robot_candidate(
            candidate_id="third", trading_account_id=ACCOUNT,
            symbol=Symbol("LABUSDT"), status="APPROVED",
            signal_snapshot={"pattern": "L-shape", "test": "third"},
            approved_at_ms=570, updated_at_ms=570,
        )
        with pytest.raises(PersistenceError), recovered.robot_admission_transaction():
            reserve(
                recovered, candidate_id="third", reserved_at_ms=580,
                confirmed_at_ms=540,
            )
        assert recovered._connection.execute(
            "SELECT filled_quantity FROM paper_limit_orders "
            "WHERE order_id='retry-partial'"
        ).fetchone()[0] == "0.4"
    assert count(path) == 2


def test_p0_shutdown_rejects_flat_orphan_open_robot_trade_even_with_stopped_robot(prepared):
    """JASMY-like durable orphan: Flat projection != completed Robot ledger.

    The shutdown predicate reads an actual temporary canonical PAPER SQLite,
    not a mocked HTTP blocker or a fabricated exit. No runtime/market mutation.
    """
    store, path = prepared
    store.initialize_robot_autopilot_state(ACCOUNT, updated_at_ms=1)
    state = store.get_robot_runtime_state(ACCOUNT)
    store.update_robot_runtime_state(
        ACCOUNT, mode="ROBOT_STOPPED", recovery_status="ROBOT_STOPPED",
        reason=None, expected_version=state.version, updated_at_ms=500,
    )
    with sqlite3.connect(path) as connection:
        # The second unfilled APPROVED admission must not hide the orphan.
        connection.execute(
            "UPDATE robot_candidates SET status='INVALIDATED' "
            "WHERE candidate_id='second'"
        )
    assert store.paper_shutdown_blocker(ACCOUNT) is None

    with sqlite3.connect(path) as connection:
        # Represent a generic PAPER market close whose net position is still
        # authoritative FLAT, but without a proven Robot trade close.
        connection.execute(
            "UPDATE robot_trades SET exit_time_ms=NULL, exit_price=NULL, "
            "exit_reason=NULL, realized_pnl_usdt=NULL, "
            "realized_pnl_pct=NULL, fees_costs_usdt=NULL "
            "WHERE trade_id='trade-1'"
        )
    assert store.get_robot_trade("trade-1").exit_time_ms is None
    assert store.paper_shutdown_blocker(ACCOUNT) == "open_robot_trade"
    # The read-only shutdown predicate must not attempt reconciliation,
    # backfill fictitious economics, or mutate the existing STOP execution.
    assert store.get_robot_trade("trade-1").exit_time_ms is None
    assert store._connection.execute(
        "SELECT exec_id FROM executions WHERE exec_id='stop-exec-1'"
    ).fetchone()[0] == "stop-exec-1"
