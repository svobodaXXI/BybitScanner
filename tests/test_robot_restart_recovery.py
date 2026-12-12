from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from robot_restart_recovery import (
    EXPIRED_AT_APEX,
    RECONCILIATION_REQUIRED,
    RESUME_OPEN_POSITION,
    RESUME_WAITING,
    ROBOT_RUNNING,
    ROBOT_STOPPED,
    initial_robot_mode,
    reconcile_restart,
)
from robot_trade_store import create_trade_record, close_trade_record, load_trade_record, RobotTradeStoreError
from robot_state_machine import initialize_state, process_closed_candle


def _snapshot():
    return {
        "symbol": "TESTUSDT",
        "pattern": "Falling Wedge",
        "geometry": {
            "upper_line": {"slope": -1.0, "intercept": 200.0},
            "lower_line": {"slope": -0.5, "intercept": 145.0},
            "apex": {"index": 110, "price": 90.0, "valid_intersection": True},
            "current_index": 100,
        },
    }


def _candidate_with_state(candidate_id="candidate-1"):
    candidate = {
        "candidate_id": candidate_id,
        "status": "APPROVED",
        "timeframe": "1",
        "symbol": "TESTUSDT",
        "signal_snapshot": _snapshot(),
    }
    state, _ = initialize_state(candidate)
    candidate["robot_state"] = {**state, "revision": 1}
    return candidate


class RobotRestartRecoveryTests(unittest.TestCase):
    def test_box_entry_ready_resumes_without_wedge_geometry(self):
        candidate = {
            "candidate_id": "box-robot-1",
            "status": "APPROVED",
            "signal_snapshot": {"pattern": "IKIGAI_BOX"},
            "robot_state": {
                "state_version": "1.0",
                "phase": "BOX_ENTRY_READY",
                "pattern": "IKIGAI_BOX",
                "direction": "LONG",
            },
        }

        status, decisions = reconcile_restart(
            durable_mode="ROBOT_RUNNING",
            open_robot_positions=(),
            approved_candidates=(candidate,),
            latest_geometry_index_by_candidate={},
        )

        self.assertEqual(status, "ROBOT_RUNNING")
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0].status, RESUME_WAITING)
        self.assertEqual(decisions[0].candidate_id, "box-robot-1")
        self.assertEqual(decisions[0].reason, "BOX_ENTRY_READY")
        self.assertEqual(decisions[0].state, candidate["robot_state"])


    def test_first_run_defaults_to_stopped(self):
        self.assertEqual(initial_robot_mode(None), ROBOT_STOPPED)

    def test_stopped_with_surviving_position_requires_reconciliation(self):
        status, decisions = reconcile_restart(
            durable_mode=ROBOT_STOPPED,
            open_robot_positions=({"symbol": "TESTUSDT", "candidate_id": "candidate-1"},),
            approved_candidates=(),
            latest_geometry_index_by_candidate={},
        )
        self.assertEqual(status, RECONCILIATION_REQUIRED)
        self.assertEqual(decisions[0].status, RECONCILIATION_REQUIRED)

    def test_running_restores_open_position(self):
        status, decisions = reconcile_restart(
            durable_mode=ROBOT_RUNNING,
            open_robot_positions=({"symbol": "TESTUSDT", "candidate_id": "candidate-1"},),
            approved_candidates=(),
            latest_geometry_index_by_candidate={},
        )
        self.assertEqual(status, ROBOT_RUNNING)
        self.assertEqual(decisions[0].status, RESUME_OPEN_POSITION)

    def test_waiting_candidate_advances_cursor_without_replaying_breakout(self):
        candidate = _candidate_with_state()
        status, decisions = reconcile_restart(
            durable_mode=ROBOT_RUNNING,
            open_robot_positions=(),
            approved_candidates=(candidate,),
            latest_geometry_index_by_candidate={"candidate-1": 105},
        )
        self.assertEqual(status, ROBOT_RUNNING)
        decision = decisions[0]
        self.assertEqual(decision.status, RESUME_WAITING)
        self.assertEqual(decision.state["geometry_cursor"], 105)
        self.assertEqual(decision.state["phase"], "WAITING_BREAKOUT")

        missed_breakout = {
            "closed": True, "timeframe": "1", "geometry_index": 104,
            "high": 98, "low": 96, "close": 97,
        }
        replayed, event = process_closed_candle(candidate["signal_snapshot"], decision.state, missed_breakout)
        self.assertEqual(event, "IGNORED_STALE_CANDLE")
        self.assertEqual(replayed["phase"], "WAITING_BREAKOUT")

    def test_waiting_candidate_expires_if_downtime_reaches_apex(self):
        candidate = _candidate_with_state()
        status, decisions = reconcile_restart(
            durable_mode=ROBOT_RUNNING,
            open_robot_positions=(),
            approved_candidates=(candidate,),
            latest_geometry_index_by_candidate={"candidate-1": 110},
        )
        self.assertEqual(status, ROBOT_RUNNING)
        self.assertEqual(decisions[0].status, EXPIRED_AT_APEX)

    def test_early_impulse_pending_entry_never_expires_across_apex_on_restart(self):
        from robot_restart_recovery import RobotRestartError

        candidate = _candidate_with_state()
        state = dict(candidate["robot_state"])
        state.update(
            phase="WAITING_RETEST", breakout_index=102, geometry_cursor=104,
            retest_index=None,
            execution={
                "entry_mode": "IMPULSE_EARLY_LIMIT",
                "impulse_entry_intent": {
                    "client_action_id": "test-native-owner-action",
                    "trading_authorized": False,
                },
            },
        )
        candidate["robot_state"] = state
        with self.assertRaisesRegex(
            RobotRestartError, "uncertain impulse entry at apex",
        ):
            reconcile_restart(
                durable_mode=ROBOT_RUNNING,
                open_robot_positions=(),
                approved_candidates=(candidate,),
                latest_geometry_index_by_candidate={"candidate-1": 110},
            )
        # Before apex, the original candidate/intent remain unchanged.
        status, decisions = reconcile_restart(
            durable_mode=ROBOT_RUNNING,
            open_robot_positions=(),
            approved_candidates=(candidate,),
            latest_geometry_index_by_candidate={"candidate-1": 105},
        )
        self.assertEqual(status, ROBOT_RUNNING)
        self.assertEqual(decisions[0].status, RESUME_WAITING)
        self.assertEqual(
            decisions[0].state["execution"]["entry_mode"],
            "IMPULSE_EARLY_LIMIT",
        )

    def test_triangle_pending_entry_survives_apex_without_renewing_epoch(self):
        self._triangle_pending_entry_recovery("Triangle Compression")

    def test_ascending_pending_entry_survives_restart_long_only(self):
        self._triangle_pending_entry_recovery("Ascending Triangle")

    def test_descending_pending_entry_survives_restart_short_only(self):
        self._triangle_pending_entry_recovery("Descending Triangle")

    def _triangle_pending_entry_recovery(self, pattern):
        from robot_restart_recovery import RobotRestartError
        direction = "SHORT" if pattern == "Descending Triangle" else "LONG"
        candidate = _candidate_with_state()
        candidate["signal_snapshot"]["pattern"] = pattern
        candidate["robot_state"].update(
            phase="TRIANGLE_IMPULSE_ENTRY", pattern=pattern, direction=direction,
            execution={
                "entry_mode": "TRIANGLE_IMPULSE_LIMIT_V1", "entry_admission_version": 7,
                "limit_order_id": "paper-entry",
                "triangle_impulse_intent": {
                    "version": "TRIANGLE_IMPULSE_LIMIT_V1",
                    "candidate_id": "candidate-1", "direction": direction,
                    "order_id": "paper-entry", "client_action_id": "first-action",
                    "entry_admission_version": 7,
                },
            },
        )
        def recover():
            return reconcile_restart(
                durable_mode=ROBOT_RUNNING, open_robot_positions=(),
                approved_candidates=(candidate,), latest_geometry_index_by_candidate={})
        status, decisions = recover()
        self.assertEqual(status, ROBOT_RUNNING)
        self.assertEqual(decisions[0].status, RESUME_WAITING)
        self.assertEqual(decisions[0].state["phase"], "TRIANGLE_IMPULSE_ENTRY")
        self.assertEqual(decisions[0].state["execution"], candidate["robot_state"]["execution"])
        candidate["robot_state"]["execution"]["entry_admission_version"] = 8
        with self.assertRaisesRegex(RobotRestartError, "ownership is unproven"):
            recover()
        if pattern in ("Ascending Triangle", "Descending Triangle"):
            candidate["robot_state"]["execution"]["entry_admission_version"] = 7
            opposite = "SHORT" if direction == "LONG" else "LONG"
            candidate["robot_state"]["direction"] = opposite
            candidate["robot_state"]["execution"]["triangle_impulse_intent"]["direction"] = opposite
            with self.assertRaisesRegex(RobotRestartError, "ownership is unproven"):
                recover()

    def test_wedge_pending_entry_survives_restart_without_new_epoch_or_candle(self):
        from robot_restart_recovery import RobotRestartError
        for pattern, direction in (("Falling Wedge", "LONG"), ("Rising Wedge", "SHORT")):
            with self.subTest(pattern=pattern):
                candidate = _candidate_with_state()
                candidate["signal_snapshot"]["pattern"] = pattern
                candidate["robot_state"].update(
                    phase="WEDGE_IMPULSE_ENTRY", pattern=pattern, direction=direction,
                    execution={
                        "entry_mode": "WEDGE_IMPULSE_LIMIT_V1", "entry_admission_version": 7,
                        "limit_order_id": "paper-entry",
                        "wedge_impulse_intent": {
                            "version": "WEDGE_IMPULSE_LIMIT_V1",
                            "candidate_id": "candidate-1", "direction": direction,
                            "order_id": "paper-entry", "client_action_id": "first-action",
                            "entry_admission_version": 7,
                        },
                    },
                )
                def recover():
                    return reconcile_restart(
                        durable_mode=ROBOT_RUNNING, open_robot_positions=(),
                        approved_candidates=(candidate,), latest_geometry_index_by_candidate={})
                status, decisions = recover()
                self.assertEqual(status, ROBOT_RUNNING)
                self.assertEqual(decisions[0].status, RESUME_WAITING)
                self.assertEqual(decisions[0].state["phase"], "WEDGE_IMPULSE_ENTRY")
                self.assertEqual(decisions[0].state["execution"], candidate["robot_state"]["execution"])
                candidate["robot_state"]["execution"]["entry_admission_version"] = 8
                with self.assertRaisesRegex(RobotRestartError, "ownership is unproven"):
                    recover()
                candidate["robot_state"]["execution"]["entry_admission_version"] = 7
                candidate["robot_state"]["direction"] = "SHORT" if direction == "LONG" else "LONG"
                with self.assertRaisesRegex(RobotRestartError, "ownership is unproven"):
                    recover()

    def test_l_shape_pending_entry_restart_preserves_exact_order_and_epoch(self):
        from robot_restart_recovery import RobotRestartError
        from robot_l_shape import initialize_state as initialize_l_shape
        candidate = _candidate_with_state()
        candidate["signal_snapshot"] = {
            "pattern": "L-shape", "symbol": "TESTUSDT",
            "l_shape": {
                "direction": "LONG", "source_timeframe": "1",
                "breakout_time_ms": 60000,
                "reference": "101", "stop": "99", "structural_stop": "99",
                "target": "109", "stop_kind": "STRUCTURAL",
                "potential_percent": "7", "reward_risk": "4",
            },
        }
        state, _ = initialize_l_shape(candidate)
        candidate["robot_state"] = {
            **state, "phase": "L_SHAPE_IMPULSE_ENTRY", "execution": {
                "entry_mode": "L_SHAPE_IMPULSE_LIMIT_V1",
                "entry_admission_version": 7, "limit_order_id": "paper-entry",
                "l_shape_impulse_intent": {
                    "version": "L_SHAPE_IMPULSE_LIMIT_V1", "candidate_id": "candidate-1",
                    "direction": "LONG", "order_id": "paper-entry",
                    "client_action_id": "first-action", "entry_admission_version": 7,
                },
            },
        }
        def recover():
            return reconcile_restart(
                durable_mode=ROBOT_RUNNING, open_robot_positions=(),
                approved_candidates=(candidate,), latest_geometry_index_by_candidate={})
        status, decisions = recover()
        self.assertEqual(status, ROBOT_RUNNING)
        self.assertEqual(decisions[0].status, RESUME_WAITING)
        self.assertEqual(decisions[0].state, candidate["robot_state"])
        candidate["robot_state"]["execution"]["entry_admission_version"] = 8
        with self.assertRaisesRegex(RobotRestartError, "ownership is unproven"):
            recover()
        candidate["robot_state"]["execution"]["entry_admission_version"] = 7
        candidate["robot_state"]["direction"] = "SHORT"
        with self.assertRaisesRegex(RobotRestartError, "ownership is unproven"):
            recover()

    def test_mirror_pending_entry_restart_preserves_exact_order_and_epoch(self):
        from robot_restart_recovery import RobotRestartError
        from robot_l_shape import initialize_state as initialize_l_shape
        candidate = _candidate_with_state()
        candidate["signal_snapshot"] = {
            "pattern": "MIRROR", "symbol": "TESTUSDT",
            "mirror_entry": {
                "direction": "LONG", "source_timeframe": "1",
                "breakout_time_ms": 60000,
                "reference": "101", "stop": "99", "structural_stop": "99",
                "target": "109", "stop_kind": "STRUCTURAL",
                "potential_percent": "7", "reward_risk": "4", "level_id": "lvl-test", "level_source": "swing_zone",
                "level_pattern": None, "level_side": "lower", "level_breakout_direction": "DOWN",
                "confirmation": {"kind": "ENGULFING", "timeframe": "1", "close_time_ms": 120000},
            },
        }
        state, _ = initialize_l_shape(candidate)
        candidate["robot_state"] = {
            **state, "phase": "MIRROR_IMPULSE_ENTRY", "execution": {
                "entry_mode": "MIRROR_IMPULSE_LIMIT_V1",
                "entry_admission_version": 7, "limit_order_id": "paper-entry",
                "mirror_impulse_intent": {
                    "version": "MIRROR_IMPULSE_LIMIT_V1", "candidate_id": "candidate-1",
                    "direction": "LONG", "order_id": "paper-entry",
                    "client_action_id": "first-action", "entry_admission_version": 7,
                },
            },
        }
        def recover():
            return reconcile_restart(
                durable_mode=ROBOT_RUNNING, open_robot_positions=(),
                approved_candidates=(candidate,), latest_geometry_index_by_candidate={})
        status, decisions = recover()
        self.assertEqual(status, ROBOT_RUNNING)
        self.assertEqual(decisions[0].status, RESUME_WAITING)
        self.assertEqual(decisions[0].state, candidate["robot_state"])
        candidate["robot_state"]["execution"]["entry_admission_version"] = 8
        with self.assertRaisesRegex(RobotRestartError, "ownership is unproven"):
            recover()
        candidate["robot_state"]["execution"]["entry_admission_version"] = 7
        candidate["robot_state"]["direction"] = "SHORT"
        with self.assertRaisesRegex(RobotRestartError, "ownership is unproven"):
            recover()

    def test_same_symbol_candidates_use_independent_cursor_spaces(self):
        first = _candidate_with_state("candidate-1")
        second = _candidate_with_state("candidate-2")
        status, decisions = reconcile_restart(
            durable_mode=ROBOT_RUNNING,
            open_robot_positions=(),
            approved_candidates=(first, second),
            latest_geometry_index_by_candidate={"candidate-1": 103, "candidate-2": 107},
        )
        self.assertEqual(status, ROBOT_RUNNING)
        self.assertEqual([item.state["geometry_cursor"] for item in decisions], [103, 107])

    def test_trade_record_open_and_close_are_durable_and_close_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            created = create_trade_record(
                trade_id="trade-1", symbol="TESTUSDT", direction="LONG", pattern="Falling Wedge",
                source_timeframe="1", signal_time="2026-09-09T00:00:00Z", signal_snapshot_id="candidate-1",
                entry_time="2026-09-09T00:05:00Z", entry_path="LIMIT", actual_wv=Decimal("0.8"),
                average_entry=Decimal("100"), stop_price=Decimal("98"), take_price=Decimal("106"),
                store_dir=root,
            )
            self.assertEqual(created["actual_wv"], "0.8")
            self.assertIsNone(created["exit_time"])

            closed, changed = close_trade_record(
                "trade-1", exit_time="2026-09-09T01:00:00Z", exit_price=Decimal("106"),
                exit_reason="TAKE", realized_pnl_usdt=Decimal("12.5"), realized_pnl_pct=Decimal("6"),
                fees_costs_usdt=Decimal("0.4"), store_dir=root,
            )
            self.assertTrue(changed)
            self.assertEqual(closed["exit_reason"], "TAKE")
            replay, changed = close_trade_record(
                "trade-1", exit_time="2026-09-09T01:00:00Z", exit_price=Decimal("106"),
                exit_reason="TAKE", realized_pnl_usdt=Decimal("12.5"), realized_pnl_pct=Decimal("6"),
                fees_costs_usdt=Decimal("0.4"), store_dir=root,
            )
            self.assertFalse(changed)
            self.assertEqual(load_trade_record("trade-1", store_dir=root), replay)

    def test_trade_record_conflicting_second_close_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            create_trade_record(
                trade_id="trade-2", symbol="TESTUSDT", direction="SHORT", pattern="Rising Wedge",
                source_timeframe="1", signal_time="s", signal_snapshot_id="candidate-2", entry_time="e",
                entry_path="MIXED", actual_wv=Decimal("1"), average_entry=Decimal("100"),
                stop_price=Decimal("102"), take_price=Decimal("94"), store_dir=root,
            )
            close_trade_record(
                "trade-2", exit_time="x", exit_price=Decimal("94"), exit_reason="TAKE",
                realized_pnl_usdt=Decimal("10"), realized_pnl_pct=Decimal("6"), store_dir=root,
            )
            with self.assertRaisesRegex(RobotTradeStoreError, "different result"):
                close_trade_record(
                    "trade-2", exit_time="y", exit_price=Decimal("102"), exit_reason="STOP",
                    realized_pnl_usdt=Decimal("-4"), realized_pnl_pct=Decimal("-2"), store_dir=root,
                )


if __name__ == "__main__":
    unittest.main()
