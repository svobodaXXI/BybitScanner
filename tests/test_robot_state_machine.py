from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from robot_candidate_store import (
    RobotCandidateStateConflict,
    approve_candidate,
    create_signal_snapshot,
    load_candidate,
    save_robot_state,
)
from robot_state_machine import (
    EVENT_BREAKOUT,
    EVENT_EXPIRED_AT_APEX,
    EVENT_IGNORED_STALE,
    EVENT_NO_TRANSITION,
    EVENT_RESUMED_WITHOUT_REPLAY,
    EVENT_RETEST,
    PHASE_EXPIRED_AT_APEX,
    PHASE_RETEST_DETECTED,
    PHASE_WAITING_BREAKOUT,
    PHASE_WAITING_RETEST,
    RobotStateMachineError,
    boundary_price,
    initialize_state,
    process_closed_candle,
    resume_without_replay,
)


def _snapshot(pattern="Falling Wedge", *, current_index=100, apex_index=110):
    return {
        "symbol": "TESTUSDT",
        "pattern": pattern,
        "geometry": {
            "upper_line": {"slope": -1.0, "intercept": 200.0},
            "lower_line": {"slope": -0.5, "intercept": 145.0},
            "apex": {
                "index": apex_index,
                "price": 90.0,
                "valid_intersection": True,
            },
            "current_index": current_index,
        },
    }


def _candidate(pattern="Falling Wedge", *, current_index=100, apex_index=110):
    return {
        "status": "APPROVED",
        "timeframe": "1",
        "signal_snapshot": _snapshot(
            pattern,
            current_index=current_index,
            apex_index=apex_index,
        ),
    }


def _candle(index, *, high, low, close):
    return {
        "timeframe": "1",
        "closed": True,
        "geometry_index": index,
        "high": high,
        "low": low,
        "close": close,
    }


class RobotStateMachineTests(unittest.TestCase):
    def test_falling_wedge_requires_close_above_frozen_upper_then_later_retest(self):
        candidate = _candidate()
        snapshot = candidate["signal_snapshot"]
        state, _ = initialize_state(candidate)

        self.assertEqual(state["phase"], PHASE_WAITING_BREAKOUT)
        self.assertEqual(boundary_price(snapshot, side="upper", geometry_index=101), 99.0)

        wick_only = _candle(101, high=101.0, low=97.0, close=98.5)
        state, event = process_closed_candle(snapshot, state, wick_only)
        self.assertEqual(event, EVENT_NO_TRANSITION)
        self.assertEqual(state["phase"], PHASE_WAITING_BREAKOUT)

        breakout = _candle(102, high=100.0, low=98.0, close=99.0)
        state, event = process_closed_candle(snapshot, state, breakout)
        self.assertEqual(event, EVENT_BREAKOUT)
        self.assertEqual(state["phase"], PHASE_WAITING_RETEST)
        self.assertEqual(state["breakout_index"], 102)

        no_retest = _candle(103, high=99.0, low=97.5, close=98.0)
        state, event = process_closed_candle(snapshot, state, no_retest)
        self.assertEqual(event, EVENT_NO_TRANSITION)

        deep_retest = _candle(104, high=98.0, low=94.0, close=95.0)
        state, event = process_closed_candle(snapshot, state, deep_retest)
        self.assertEqual(event, EVENT_RETEST)
        self.assertEqual(state["phase"], PHASE_RETEST_DETECTED)
        self.assertEqual(state["retest_index"], 104)

    def test_rising_wedge_requires_close_below_lower_and_retests_from_below(self):
        candidate = _candidate("Rising Wedge")
        snapshot = candidate["signal_snapshot"]
        state, _ = initialize_state(candidate)

        state, event = process_closed_candle(
            snapshot,
            state,
            _candle(101, high=96.0, low=93.0, close=95.0),
        )
        self.assertEqual(event, EVENT_NO_TRANSITION)

        state, event = process_closed_candle(
            snapshot,
            state,
            _candle(102, high=95.0, low=92.0, close=93.0),
        )
        self.assertEqual(event, EVENT_BREAKOUT)
        self.assertEqual(state["phase"], PHASE_WAITING_RETEST)

        state, event = process_closed_candle(
            snapshot,
            state,
            _candle(103, high=94.0, low=92.5, close=93.0),
        )
        self.assertEqual(event, EVENT_RETEST)
        self.assertEqual(state["phase"], PHASE_RETEST_DETECTED)

    def test_breakout_candle_cannot_also_become_retest(self):
        candidate = _candidate()
        snapshot = candidate["signal_snapshot"]
        state, _ = initialize_state(candidate)

        state, event = process_closed_candle(
            snapshot,
            state,
            _candle(101, high=102.0, low=95.0, close=100.0),
        )

        self.assertEqual(event, EVENT_BREAKOUT)
        self.assertEqual(state["phase"], PHASE_WAITING_RETEST)
        self.assertIsNone(state["retest_index"])

    def test_apex_is_fail_closed_before_new_breakout_or_retest(self):
        candidate = _candidate(apex_index=103)
        snapshot = candidate["signal_snapshot"]
        state, _ = initialize_state(candidate)

        state, event = process_closed_candle(
            snapshot,
            state,
            _candle(103, high=110.0, low=80.0, close=105.0),
        )

        self.assertEqual(event, EVENT_EXPIRED_AT_APEX)
        self.assertEqual(state["phase"], PHASE_EXPIRED_AT_APEX)
        self.assertIsNone(state["breakout_index"])

    def test_replayed_or_older_closed_candles_are_idempotently_ignored(self):
        candidate = _candidate()
        snapshot = candidate["signal_snapshot"]
        state, _ = initialize_state(candidate)

        state, event = process_closed_candle(
            snapshot,
            state,
            _candle(101, high=100.0, low=97.0, close=99.5),
        )
        self.assertEqual(event, EVENT_BREAKOUT)

        replayed = deepcopy(state)
        result, event = process_closed_candle(
            snapshot,
            state,
            _candle(101, high=200.0, low=1.0, close=1.0),
        )
        self.assertEqual(event, EVENT_IGNORED_STALE)
        self.assertEqual(result, replayed)

    def test_resume_advances_cursor_without_replaying_missed_breakout(self):
        candidate = _candidate(apex_index=120)
        snapshot = candidate["signal_snapshot"]
        state, _ = initialize_state(candidate)

        state, event = resume_without_replay(
            snapshot,
            state,
            latest_geometry_index=105,
        )
        self.assertEqual(event, EVENT_RESUMED_WITHOUT_REPLAY)
        self.assertEqual(state["phase"], PHASE_WAITING_BREAKOUT)
        self.assertEqual(state["geometry_cursor"], 105)

        state, event = process_closed_candle(
            snapshot,
            state,
            _candle(106, high=96.0, low=92.0, close=95.0),
        )
        self.assertEqual(event, EVENT_BREAKOUT)
        self.assertEqual(state["breakout_index"], 106)

    def test_resume_past_apex_expires_without_replay(self):
        candidate = _candidate(apex_index=105)
        snapshot = candidate["signal_snapshot"]
        state, _ = initialize_state(candidate)

        state, event = resume_without_replay(
            snapshot,
            state,
            latest_geometry_index=105,
        )
        self.assertEqual(event, EVENT_EXPIRED_AT_APEX)
        self.assertEqual(state["phase"], PHASE_EXPIRED_AT_APEX)

    def test_state_machine_fails_closed_on_wrong_timeframe_or_bad_geometry(self):
        candidate = _candidate()
        candidate["timeframe"] = "5"
        with self.assertRaisesRegex(RobotStateMachineError, "requires 1m"):
            initialize_state(candidate)

        candidate = _candidate()
        candidate["signal_snapshot"]["geometry"]["upper_line"].pop("slope")
        with self.assertRaisesRegex(RobotStateMachineError, "upper_line.slope"):
            initialize_state(candidate)

    def test_only_authoritative_closed_1m_candles_are_accepted(self):
        candidate = _candidate()
        snapshot = candidate["signal_snapshot"]
        state, _ = initialize_state(candidate)

        with self.assertRaisesRegex(RobotStateMachineError, "closed candles"):
            process_closed_candle(
                snapshot,
                state,
                {
                    "timeframe": "1",
                    "closed": False,
                    "geometry_index": 101,
                    "high": 101,
                    "low": 98,
                    "close": 100,
                },
            )

    def test_robot_state_persistence_preserves_snapshot_and_rejects_stale_writer(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store_dir = Path(temp_dir)
            original = _snapshot()
            create_signal_snapshot(
                original,
                timeframe="1",
                store_dir=store_dir,
                candidate_id="candidate-1",
                created_at="2026-09-09T00:00:00+00:00",
            )
            approved, changed = approve_candidate(
                "candidate-1",
                store_dir=store_dir,
                approved_at="2026-09-09T00:01:00+00:00",
                approval={"source": "telegram"},
            )
            self.assertTrue(changed)

            state, _ = initialize_state(approved)
            persisted = save_robot_state(
                "candidate-1",
                state,
                expected_revision=0,
                store_dir=store_dir,
            )
            self.assertEqual(persisted["robot_state"]["revision"], 1)
            self.assertEqual(persisted["signal_snapshot"], original)
            self.assertEqual(persisted["approval"], {"source": "telegram"})

            with self.assertRaisesRegex(RobotCandidateStateConflict, "revision mismatch"):
                save_robot_state(
                    "candidate-1",
                    state,
                    expected_revision=0,
                    store_dir=store_dir,
                )

            reloaded = load_candidate("candidate-1", store_dir=store_dir)
            self.assertEqual(reloaded["signal_snapshot"], original)
            self.assertEqual(reloaded["robot_state"]["revision"], 1)


class TriangleLifecycleTests(unittest.TestCase):
    def test_both_directions_require_closed_breakout_then_confirmed_retest(self):
        from robot_state_machine import is_supported_pattern
        self.assertFalse(is_supported_pattern("Triangle Compression"))
        for direction in ("LONG", "SHORT"):
            with self.subTest(direction=direction):
                candidate = _candidate("Triangle Compression")
                snapshot = candidate["signal_snapshot"]
                original = deepcopy(snapshot)
                state, _ = initialize_state(candidate, triangle_enabled=True)
                self.assertIsNone(state["direction"])
                state, event = process_closed_candle(snapshot, state,
                    _candle(101, high=101, low=93, close=96))
                self.assertEqual(event, EVENT_NO_TRANSITION)
                self.assertIsNone(state["direction"])
                close = 99 if direction == "LONG" else 93
                state, event = process_closed_candle(snapshot, state,
                    _candle(102, high=100, low=92, close=close))
                self.assertEqual(event, EVENT_BREAKOUT)
                self.assertEqual(state["direction"], direction)
                self.assertIsNone(state["retest_index"])
                opposite = 90 if direction == "LONG" else 100
                state, event = process_closed_candle(snapshot, state,
                    _candle(103, high=101, low=89, close=opposite))
                self.assertEqual(event, EVENT_NO_TRANSITION)
                self.assertEqual(state["direction"], direction)
                confirm = 97 if direction == "LONG" else 92
                state, event = process_closed_candle(snapshot, state,
                    _candle(104, high=98, low=91, close=confirm))
                self.assertEqual(event, EVENT_RETEST)
                self.assertEqual(state["retest_extreme"], 91 if direction == "LONG" else 98)
                self.assertEqual(state["retest_close"], confirm)
                self.assertEqual(snapshot, original)
                repeated, _ = process_closed_candle(snapshot, state,
                    _candle(105, high=100, low=89, close=95))
                self.assertEqual(repeated, state)

    def test_triangle_rejects_gaps_bad_ohlc_and_inconsistent_geometry(self):
        candidate = _candidate("Triangle Compression")
        snapshot = candidate["signal_snapshot"]
        state, _ = initialize_state(candidate, triangle_enabled=True)
        with self.assertRaisesRegex(RobotStateMachineError, "contiguous"):
            process_closed_candle(snapshot, state, _candle(102, high=101, low=93, close=99))
        with self.assertRaisesRegex(RobotStateMachineError, "OHLC"):
            process_closed_candle(snapshot, state, _candle(101, high=101, low=93, close=102))
        with self.assertRaisesRegex(RobotStateMachineError, "replay"):
            resume_without_replay(snapshot, state, latest_geometry_index=102)
        expired, event = resume_without_replay(snapshot, state, latest_geometry_index=110)
        self.assertEqual(event, EVENT_EXPIRED_AT_APEX)
        self.assertIsNone(expired["direction"])
        candidate["signal_snapshot"]["geometry"]["apex"]["index"] = 111
        with self.assertRaisesRegex(RobotStateMachineError, "apex differs"):
            initialize_state(candidate, triangle_enabled=True)

    def test_m5_handoff_skips_source_candle_constituents_and_rejects_tampering(self):
        from robot_state_machine import initialize_triangle_from_m5
        from scanner_geometry_cursor import (
            build_scanner_geometry_cursor_anchor, project_frozen_geometry_to_robot_1m,
            project_latest_geometry_index,
        )
        candidate = _candidate("Triangle Compression")
        candidate["timeframe"] = "5"
        snapshot = candidate["signal_snapshot"]
        source_ms = 1_800_000
        snapshot["scanner_source_timeframe"] = "5"
        snapshot["scanner_source_candle_time_ms"] = source_ms
        snapshot["robot_handoff_ready"] = True
        snapshot["robot_geometry"] = project_frozen_geometry_to_robot_1m(
            snapshot["geometry"], source_timeframe="5",
        )
        snapshot["scanner_geometry_cursor"] = build_scanner_geometry_cursor_anchor(
            geometry_index=100, source_candle_time_ms=source_ms, timeframe="1",
        )
        original = deepcopy(snapshot)
        from robot_state_machine import triangle_targeting_context
        context = triangle_targeting_context(snapshot, geometry_index=104)
        self.assertEqual(context.closed_at_ms, source_ms + 300_000)
        self.assertAlmostEqual(context.upper_boundary, 99.2)
        self.assertAlmostEqual(context.lower_boundary, 94.6)
        self.assertEqual(context.apex_index, 150)
        for invalid_index in (103, 150, 151):
            with self.assertRaisesRegex(RobotStateMachineError, "targeting cursor outside"):
                triangle_targeting_context(snapshot, geometry_index=invalid_index)
        state, _ = initialize_triangle_from_m5(candidate)
        self.assertEqual(state["geometry_cursor"], 104)
        self.assertIsNone(state["direction"])
        state, event = process_closed_candle(snapshot, state,
            _candle(104, high=105, low=95, close=104))
        self.assertEqual(event, EVENT_IGNORED_STALE)
        index = project_latest_geometry_index(
            snapshot, latest_closed_candle_time_ms=source_ms + 300_000,
        )
        self.assertEqual(index, 105)
        state, event = process_closed_candle(snapshot, state,
            _candle(index, high=101, low=94, close=100))
        self.assertEqual(event, EVENT_BREAKOUT)
        self.assertEqual(state["direction"], "LONG")
        self.assertEqual(snapshot, original)
        corrupted = deepcopy(state)
        corrupted["breakout_index"] = 101
        with self.assertRaisesRegex(RobotStateMachineError, "direction proof"):
            process_closed_candle(snapshot, corrupted,
                _candle(106, high=101, low=94, close=100))
        corrupted = deepcopy(state)
        corrupted["geometry_cursor"] = 100
        with self.assertRaisesRegex(RobotStateMachineError, "predates closed source"):
            process_closed_candle(snapshot, corrupted,
                _candle(106, high=101, low=94, close=100))
        snapshot["robot_geometry"]["upper_line"]["intercept"] += 1
        with self.assertRaisesRegex(RobotStateMachineError, "differs from source"):
            initialize_triangle_from_m5(candidate)
        with self.assertRaisesRegex(RobotStateMachineError, "differs from source"):
            triangle_targeting_context(snapshot, geometry_index=104)

    def test_triangle_flow_bounds_use_current_market_event_not_candle_close(self):
        from decimal import Decimal
        from types import SimpleNamespace
        from robot_state_machine import initialize_triangle_from_m5, triangle_flow_bounds
        from scanner_geometry_cursor import (
            build_scanner_geometry_cursor_anchor, project_frozen_geometry_to_robot_1m,
        )

        candidate = _candidate("Triangle Compression")
        snapshot = candidate["signal_snapshot"]
        source_ms = 1_800_000
        snapshot.update(scanner_source_timeframe="5",
                        scanner_source_candle_time_ms=source_ms, robot_handoff_ready=True)
        snapshot["robot_geometry"] = project_frozen_geometry_to_robot_1m(
            snapshot["geometry"], source_timeframe="5")
        snapshot["scanner_geometry_cursor"] = build_scanner_geometry_cursor_anchor(
            geometry_index=100, source_candle_time_ms=source_ms, timeframe="1")
        state, _ = initialize_triangle_from_m5(candidate)
        approved = source_ms + 300_000
        record = SimpleNamespace(
            status="APPROVED", trading_account_id=SimpleNamespace(value="paper"),
            symbol=SimpleNamespace(value=snapshot["symbol"]),
            approved_at_ms=approved, updated_at_ms=approved,
            signal_snapshot=snapshot, robot_state=state,
        )
        original = deepcopy(snapshot)
        self.assertIsNone(triangle_flow_bounds(record, approved - 1))
        for stamp, index in ((approved, 105), (approved + 59_999, 105),
                             (approved + 60_000, 106)):
            with self.subTest(stamp=stamp):
                self.assertEqual(triangle_flow_bounds(record, stamp), (
                    Decimal(str(boundary_price(snapshot, side="lower", geometry_index=index))),
                    Decimal(str(boundary_price(snapshot, side="upper", geometry_index=index))),
                ))
        self.assertIsNone(state["direction"])
        self.assertEqual(snapshot, original)
        self.assertIsNone(triangle_flow_bounds(record, source_ms + 50 * 60_000))
        record.updated_at_ms += 1
        self.assertIsNone(triangle_flow_bounds(record, approved))
        record.updated_at_ms = approved
        record.trading_account_id.value = "main"
        self.assertIsNone(triangle_flow_bounds(record, approved + 1))
        record.trading_account_id.value = "paper"
        snapshot["robot_geometry"]["upper_line"]["intercept"] += 1
        self.assertIsNone(triangle_flow_bounds(record, approved + 1))

    def test_pre_retest_impulse_protection_uses_latest_counted_opposite_touch(self):
        from decimal import Decimal as D
        from robot_protection import (
            preview_triangle_impulse_protection, triangle_latest_opposite_extreme,
            RobotProtectionError, post_fill_net_rr,
        )
        from scanner_geometry_cursor import (
            build_scanner_geometry_cursor_anchor, project_frozen_geometry_to_robot_1m,
        )

        snapshot = _snapshot("Triangle Compression")
        geometry = snapshot["geometry"]
        geometry["pair_metrics"] = {"reference_price": "96", "start_width": "10"}
        geometry["touches"] = {
            "lower_touch_points": [
                {"index": 99, "price": "98.5", "counted": True},
                {"index": 91, "price": "91", "counted": True},
                {"index": 100, "price": "90", "counted": False},
            ],
            "upper_touch_points": [
                {"index": 98, "price": "93.5", "counted": True},
                {"index": 90, "price": "105", "counted": True},
                {"index": 100, "price": "110", "counted": False},
            ],
        }
        def freeze():
            snapshot.update(scanner_source_timeframe="5",
                scanner_source_candle_time_ms=1_800_000, robot_handoff_ready=True,
                robot_geometry=project_frozen_geometry_to_robot_1m(geometry, source_timeframe="5"),
                scanner_geometry_cursor=build_scanner_geometry_cursor_anchor(
                    geometry_index=100, source_candle_time_ms=1_800_000, timeframe="1"))
        freeze()
        original = deepcopy(snapshot)
        for direction, entry, extreme, stop, take in (
            ("LONG", D("99"), D("98.5"), D("98.49"), D("105")),
            ("SHORT", D("93"), D("93.5"), D("93.51"), D("87")),
        ):
            with self.subTest(direction=direction):
                self.assertEqual(triangle_latest_opposite_extreme(snapshot, direction), extreme)
                args = dict(proposed_entry=entry, quantity=D("1"), tick_size=D("0.01"),
                            estimated_entry_fee=entry*D("0.0006"))
                preview = preview_triangle_impulse_protection(snapshot, direction, **args)
                self.assertEqual((preview.stop_price, preview.take_price), (stop, take))
                self.assertEqual(preview.net_rr, post_fill_net_rr(
                    direction, average_entry=entry, quantity=D("1"),
                    entry_fee=args["estimated_entry_fee"], stop_price=stop, take_price=take))
        self.assertEqual(snapshot, original)
        # Native cap remains in force when the latest confirmed low is far.
        geometry["touches"]["lower_touch_points"][0]["price"] = "94"
        freeze()
        result = preview_triangle_impulse_protection(
            snapshot, "LONG", proposed_entry=D("99"), quantity=D("1"),
            tick_size=D("0.01"), estimated_entry_fee=D("0.06"))
        self.assertEqual(result.stop_price, D("97.515"))
        geometry["touches"]["lower_touch_points"][0]["index"] = 101
        freeze()
        with self.assertRaises(RobotProtectionError):
            triangle_latest_opposite_extreme(snapshot, "LONG")
        geometry["touches"]["lower_touch_points"][0]["index"] = 99
        geometry["touches"]["lower_touch_points"].append(
            {"index": 99, "price": "95", "counted": True})
        freeze()
        with self.assertRaises(RobotProtectionError):
            triangle_latest_opposite_extreme(snapshot, "LONG")
        geometry["touches"]["lower_touch_points"] = []
        freeze()
        with self.assertRaises(RobotProtectionError):
            triangle_latest_opposite_extreme(snapshot, "LONG")

    def test_optional_protection_preview_reuses_native_prices_and_costs(self):
        from decimal import Decimal
        from unittest.mock import patch
        from robot_protection import (
            preview_triangle_retest_protection, RobotProtectionError, post_fill_net_rr,
        )

        for direction in ("LONG", "SHORT"):
            with self.subTest(direction=direction):
                candidate = _candidate("Triangle Compression")
                snapshot = candidate["signal_snapshot"]
                snapshot["geometry"]["pair_metrics"] = {
                    "reference_price": "96", "start_width": "10",
                }
                state, _ = initialize_state(candidate, triangle_enabled=True)
                entry = Decimal("99" if direction == "LONG" else "93")
                args = dict(proposed_entry=entry, quantity=Decimal("1"),
                            tick_size=Decimal("0.01"), estimated_entry_fee=Decimal("0.06"))
                with self.assertRaisesRegex(RobotProtectionError, "context is unavailable"):
                    preview_triangle_retest_protection(snapshot, state, **args)
                state, _ = process_closed_candle(snapshot, state,
                    _candle(101, high=101, low=92, close=100 if direction == "LONG" else 93))
                state, _ = process_closed_candle(snapshot, state,
                    _candle(102, high=101, low=91, close=99 if direction == "LONG" else 93))
                with patch.dict("os.environ", {"ROBOT_MIN_ENTRY_RR": "0"}):
                    preview = preview_triangle_retest_protection(snapshot, state, **args)
                self.assertEqual(preview.take_price, Decimal("105" if direction == "LONG" else "87"))
                self.assertEqual(preview.stop_price, Decimal("97.515" if direction == "LONG" else "94.395"))
                self.assertEqual(preview.min_net_rr, Decimal("1.5"))
                self.assertEqual(preview.net_rr, post_fill_net_rr(
                    direction, average_entry=entry, quantity=args["quantity"],
                    entry_fee=args["estimated_entry_fee"], stop_price=preview.stop_price,
                    take_price=preview.take_price,
                ))
                with patch.dict("os.environ", {"ROBOT_MIN_ENTRY_RR": "4"}):
                    self.assertEqual(preview_triangle_retest_protection(snapshot, state, **args).min_net_rr,
                                     Decimal("4"))
                with self.assertRaisesRegex(RobotProtectionError, "protection geometry"):
                    preview_triangle_retest_protection(snapshot, state,
                        **{**args, "proposed_entry": preview.take_price})
                snapshot["geometry"]["pair_metrics"]["start_width"] = "0"
                with self.assertRaises(RobotProtectionError):
                    preview_triangle_retest_protection(snapshot, state, **args)

    def test_legacy_triangle_initializer_remains_disabled(self):
        candidate = _candidate("Triangle Compression")
        with self.assertRaisesRegex(RobotStateMachineError, "unsupported Robot v0.1 pattern"):
            initialize_state(candidate)

    def test_triangle_direction_proof_cannot_be_flipped(self):
        candidate = _candidate("Triangle Compression")
        snapshot = candidate["signal_snapshot"]
        state, _ = initialize_state(candidate, triangle_enabled=True)
        state, event = process_closed_candle(snapshot, state,
            _candle(101, high=101, low=95, close=100))
        self.assertEqual(event, EVENT_BREAKOUT)
        state["direction"] = "SHORT"
        with self.assertRaisesRegex(RobotStateMachineError, "direction proof"):
            process_closed_candle(snapshot, state, _candle(102, high=100, low=92, close=93))



class AscendingNativeTargetingTests(unittest.TestCase):
    def fixture(self, *, descending=False):
        from scanner_geometry_cursor import (
            build_scanner_geometry_cursor_anchor, project_frozen_geometry_to_robot_1m,
        )
        from robot_state_machine import initialize_triangle_from_m5
        from types import SimpleNamespace
        candidate = _candidate("Descending Triangle" if descending else "Ascending Triangle")
        candidate["timeframe"] = "5"
        snapshot = candidate["signal_snapshot"]
        source_ms = 1_800_000
        native = snapshot["geometry"]
        native.update(
            geometry_family="ascending_triangle",
            upper_line={"slope": 0.0, "intercept": 110.0},
            lower_line={"slope": 1.0, "intercept": 0.0},
            apex={"index": 110.0, "price": 110.0, "valid_intersection": True},
            pair_metrics={"anchor_sequence": {
                "family": "ascending_triangle", "valid": True,
                "first_wave_single": True, "resistance": 110.0,
                "first_wave_height": 20.0,
                "first_wave_anchors": [{"index": 90, "price": 90.0},
                                       {"index": 92, "price": 110.0}],
            }},
        )
        if descending:
            native.update(
                geometry_family="descending_triangle",
                upper_line={"slope": -1.0, "intercept": 200.0},
                lower_line={"slope": 0.0, "intercept": 90.0},
                apex={"index": 110.0, "price": 90.0, "valid_intersection": True},
                pair_metrics={"anchor_sequence": {
                    "family": "descending_triangle", "valid": True,
                    "first_wave_single": True, "support": 90.0,
                    "first_wave_height": 20.0,
                    "first_wave_anchors": [{"index": 90, "price": 110.0},
                                           {"index": 92, "price": 90.0}],
                }},
            )
        snapshot.update(scanner_source_timeframe="5",
                        scanner_source_candle_time_ms=source_ms, robot_handoff_ready=True)
        snapshot["robot_geometry"] = project_frozen_geometry_to_robot_1m(
            native, source_timeframe="5")
        snapshot["scanner_geometry_cursor"] = build_scanner_geometry_cursor_anchor(
            geometry_index=100, source_candle_time_ms=source_ms, timeframe="1")
        state, _ = initialize_triangle_from_m5(candidate)
        approved = source_ms + 300_000
        record = SimpleNamespace(
            status="APPROVED", trading_account_id=SimpleNamespace(value="paper"),
            symbol=SimpleNamespace(value=snapshot["symbol"]),
            candidate_id="ascending", state_revision=1, snapshot_sha256="a"*64,
            approved_at_ms=approved, updated_at_ms=approved,
            signal_snapshot=snapshot, robot_state=state,
        )
        return candidate, record, approved

    def test_exact_native_identity_and_long_only_targeting(self):
        from decimal import Decimal
        from robot_state_machine import triangle_flow_bounds
        from terminal.market_data.passive_box_replay import triangle_recent_directions
        candidate, record, now = self.fixture()
        state = record.robot_state
        snapshot = record.signal_snapshot
        self.assertEqual(state["pattern"], "Ascending Triangle")
        self.assertEqual(state["geometry_cursor"], 104)
        self.assertIsNone(state["direction"])
        self.assertEqual(triangle_recent_directions(record, decision_ms=now), ("LONG",))
        self.assertEqual(triangle_flow_bounds(record, now), (Decimal("101.0"), Decimal("110.0")))
        self.assertEqual(triangle_recent_directions(record, decision_ms=now-1), ())
        self.assertEqual(triangle_recent_directions(record, decision_ms=now+45*60_000), ())
        state, event = process_closed_candle(snapshot, state,
                    _candle(105, high=102, low=95, close=96))
        self.assertEqual(event, EVENT_NO_TRANSITION)
        self.assertIsNone(state["direction"])
        state, event = process_closed_candle(snapshot, state,
                    _candle(106, high=112, low=105, close=111))
        self.assertEqual(event, EVENT_BREAKOUT)
        self.assertEqual(state["direction"], "LONG")
        record.robot_state = dict(state, direction="SHORT", breakout_close=90)
        self.assertEqual(triangle_recent_directions(record, decision_ms=now+120_000), ())
        with self.assertRaises(RobotStateMachineError):
            process_closed_candle(snapshot, record.robot_state,
                                  _candle(107, high=100, low=85, close=90))

    def test_descending_native_identity_and_short_only_targeting(self):
        from decimal import Decimal
        from robot_state_machine import triangle_flow_bounds, triangle_pattern_directions
        from terminal.market_data.passive_box_replay import triangle_recent_directions
        candidate, record, now = self.fixture(descending=True)
        state, snapshot = record.robot_state, record.signal_snapshot
        self.assertEqual(state["pattern"], "Descending Triangle")
        self.assertIsNone(state["direction"])
        self.assertEqual(triangle_pattern_directions("Triangle Compression"), ("LONG", "SHORT"))
        self.assertEqual(triangle_pattern_directions("MIRROR"), ())
        self.assertEqual(triangle_recent_directions(record, decision_ms=now), ("SHORT",))
        self.assertEqual(triangle_flow_bounds(record, now), (Decimal("90.0"), Decimal("99.0")))
        self.assertEqual(triangle_recent_directions(record, decision_ms=now-1), ())
        self.assertEqual(triangle_recent_directions(record, decision_ms=now+45*60_000), ())
        state, event = process_closed_candle(snapshot, state,
                    _candle(105, high=105, low=98, close=104))
        self.assertEqual(event, EVENT_NO_TRANSITION)
        self.assertIsNone(state["direction"])
        state, event = process_closed_candle(snapshot, state,
                    _candle(106, high=95, low=88, close=89))
        self.assertEqual(event, EVENT_BREAKOUT)
        self.assertEqual(state["direction"], "SHORT")
        record.robot_state = dict(state, direction="LONG", breakout_close=110)
        self.assertEqual(triangle_recent_directions(record, decision_ms=now+120_000), ())
        with self.assertRaises(RobotStateMachineError):
            process_closed_candle(snapshot, record.robot_state,
                                  _candle(107, high=115, low=100, close=110))

    def test_descending_rejects_relabel_invalid_support_and_wave(self):
        from robot_state_machine import initialize_triangle_from_m5
        from scanner_geometry_cursor import project_frozen_geometry_to_robot_1m
        for key in ("family", "height", "support", "upper", "projection"):
            candidate, _, _ = self.fixture(descending=True)
            snapshot = candidate["signal_snapshot"]
            native = snapshot["geometry"]
            seq = native["pair_metrics"]["anchor_sequence"]
            if key == "family":
                native["geometry_family"] = "ascending_triangle"
            elif key == "height":
                seq["first_wave_height"] = 21
            elif key == "support":
                seq["support"] = 91
            elif key == "upper":
                native["upper_line"]["slope"] = .1
            snapshot["robot_geometry"] = project_frozen_geometry_to_robot_1m(native, source_timeframe="5")
            if key == "projection":
                snapshot["robot_geometry"]["lower_line"]["intercept"] += 1
            with self.subTest(key=key), self.assertRaises(RobotStateMachineError):
                initialize_triangle_from_m5(candidate)

    def test_no_relabel_or_invented_wave_or_projection(self):
        from robot_state_machine import initialize_triangle_from_m5
        from scanner_geometry_cursor import project_frozen_geometry_to_robot_1m
        for key in ("family", "height", "upper", "projection"):
            candidate, _, _ = self.fixture()
            snapshot = candidate["signal_snapshot"]
            native = snapshot["geometry"]
            if key == "family":
                native["geometry_family"] = "triangle"
            elif key == "height":
                native["pair_metrics"]["anchor_sequence"]["first_wave_height"] = 21
            elif key == "upper":
                native["upper_line"]["slope"] = -.1
            if key != "projection":
                snapshot["robot_geometry"] = project_frozen_geometry_to_robot_1m(
                    native, source_timeframe="5")
            else:
                snapshot["robot_geometry"]["upper_line"]["intercept"] += 1
            with self.subTest(key=key), self.assertRaises(RobotStateMachineError):
                initialize_triangle_from_m5(candidate)


if __name__ == "__main__":
    unittest.main()
