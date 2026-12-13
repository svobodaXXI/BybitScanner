import sys
import tempfile
import types
import unittest
from decimal import Decimal
from pathlib import Path

from robot_candidate_store import create_signal_snapshot, load_candidate
from terminal.application.robot_admission import (
    RobotAdmissionRejected,
    admit_robot_candidate,
    candidate_snapshot_sha256,
)
from terminal.domain.models import Symbol, TradingAccountId
from terminal.persistence.source_terminal_events import (
    SourceTerminalEvent, append_source_terminal_event, source_terminal_events_path,
)
from terminal.persistence.sqlite_store import SQLiteStore


class RobotAdmissionGateTests(unittest.TestCase):
    def _make_candidate(
        self, directory: Path, candidate_id: str = "candidate-1", pattern: str = "Falling Wedge",
        symbol: str = "ONGUSDT",
    ):
        return create_signal_snapshot(
            {
                "symbol": symbol,
                "pattern": pattern,
                "geometry": {
                    "current_index": 10,
                    "apex": {"index": 30},
                    "upper_line": {"slope": 0.1, "intercept": 10},
                    "lower_line": {"slope": -0.1, "intercept": 20},
                },
            },
            timeframe="1",
            store_dir=directory,
            candidate_id=candidate_id,
            created_at="2026-09-09T20:00:00+00:00",
        )

    @staticmethod
    def _ready_database(path: Path) -> None:
        store = SQLiteStore.open(path)
        try:
            runtime = store.initialize_robot_runtime_state(
                TradingAccountId("paper"), updated_at_ms=1000,
            )
            store.update_robot_runtime_state(
                TradingAccountId("paper"),
                mode="ROBOT_RUNNING",
                recovery_status="READY",
                reason=None,
                expected_version=runtime.version,
                updated_at_ms=1001,
            )
        finally:
            store.close()

    def test_boundary_commit_reports_first_reservation_refusal_without_writes(self):
        from unittest.mock import patch
        from terminal.application.triangle_impulse_entry import (
            commit_triangle_impulse_entry, commit_wedge_impulse_entry,
        )

        for pattern, commit in (
            ("Triangle Compression", commit_triangle_impulse_entry),
            ("Falling Wedge", commit_wedge_impulse_entry),
        ):
            with self.subTest(pattern=pattern), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "paper.sqlite3"
                self._ready_database(path)
                store = SQLiteStore.open(path)
                try:
                    account = TradingAccountId("paper")
                    candidate, _ = store.create_robot_candidate(
                        candidate_id="boundary", trading_account_id=account,
                        symbol=Symbol("ONGUSDT"), status="APPROVED",
                        signal_snapshot={"symbol": "ONGUSDT", "pattern": pattern},
                        approved_at_ms=1000, updated_at_ms=1000,
                    )
                    store.save_robot_candidate_state(
                        candidate.candidate_id, status="APPROVED",
                        robot_state={"phase": "WAITING_BREAKOUT"},
                        expected_revision=candidate.state_revision, updated_at_ms=1002,
                    )
                    before = store.get_robot_candidate(candidate.candidate_id)
                    runtime = store.get_robot_runtime_state(account)

                    def unexpected(*args):
                        self.fail("later source or order callback must not run")

                    with patch(
                        "terminal.application.triangle_impulse_entry._box_impulse_account_limit",
                        return_value=Decimal("10"),
                    ):
                        for initial, expected in (
                            ([], ["COMMIT_RESERVATION_READY_VERSION"]),
                            (["EARLIER"], ["EARLIER"]),
                        ):
                            with self.subTest(initial=initial):
                                result = commit(
                                    store, candidate_id=before.candidate_id,
                                    expected_revision=before.state_revision,
                                    expected_ready_version=runtime.version + 1,
                                    get_pinned_receipt=unexpected, get_book=lambda _: None,
                                    coverage_ready=unexpected, tick_size=Decimal("0.01"),
                                    daily_marks=None, clock_ms=lambda: 2000,
                                    create_entry=unexpected, rejection=initial,
                                )
                                self.assertIsNone(result)
                                self.assertEqual(initial, expected)
                        if pattern == "Triangle Compression":
                            reasons = []
                            result = commit(
                                store, candidate_id=before.candidate_id,
                                expected_revision=before.state_revision,
                                expected_ready_version=runtime.version,
                                get_pinned_receipt=unexpected, get_book=lambda _: None,
                                coverage_ready=lambda _: False, tick_size=Decimal("0.01"),
                                daily_marks=None, clock_ms=lambda: 2000,
                                create_entry=unexpected, rejection=reasons,
                            )
                            self.assertIsNone(result)
                            self.assertEqual(reasons, ["COMMIT_RESERVATION_COVERAGE"])
                    self.assertEqual(store.get_robot_candidate(before.candidate_id), before)
                    self.assertIsNone(store.get_robot_reentry_attempt_index(account, before.candidate_id))
                    self.assertFalse(store.load_active_paper_limits(account, before.symbol))
                    self.assertFalse(store.in_robot_admission_transaction())
                finally:
                    store.close()

    def test_deferred_entry_capital_reuses_same_transaction_portfolio_facts(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from terminal.application.robot_admission import _deferred_entry_capital_available

        record = SimpleNamespace(
            candidate_id="candidate", state_revision=7, symbol=Symbol("ONGUSDT"),
            robot_state={"entry_capital_stage": {"stage": "TARGETING_ONLY_V1"}},
        )
        facts = {
            "available": True, "open_exposure_usdt": "0", "reservations": [],
            "targeting_ideas": [{"candidate_id": record.candidate_id,
                                 "symbol": record.symbol.value}],
        }
        with patch(
                "terminal.application.robot_portfolio.entry_capital_available",
                side_effect=AssertionError("repeated portfolio collector")):
            self.assertTrue(_deferred_entry_capital_available(object(), record, facts))

    def test_archived_cake_short_scanner_handoff_to_durable_targeting(self):
        import json
        from unittest.mock import patch
        import pandas as pd
        import tests.test_telegram_delivery  # tracked-only Scanner import stubs
        from analyzer import core
        from pattern_robot_integration import is_robot_executable_signal
        from terminal.application.robot_portfolio import TARGETING_CAPITAL_STAGE
        from terminal.application.robot_reentry_thesis import frozen_corridor

        source = json.loads((Path(__file__).parent / "fixtures" / "l_shape_currency"
                             / "CAKEUSDT_5m_window.json").read_text(encoding="utf-8"))
        frame = pd.DataFrame(source["candles"]).iloc[:126].copy()
        frame["volume"] = float("nan")
        with patch.object(core, "MODE", "hunter"), patch.object(core, "MIN_SCORE", 60):
            result = core._ascending_result("CAKEUSDT", "5", frame, direction="SHORT")
        self.assertIsNotNone(result)
        self.assertEqual(result["pattern"], "Descending Triangle")
        self.assertTrue(result["signal"]["approved"])
        self.assertEqual(result["confirmation"]["direction"], "WAIT")
        self.assertFalse(result["confirmation"]["volume"])
        snapshot = {key: value for key, value in result.items()
                    if key != "_frozen_geometry_candles"}
        snapshot["symbol"] = "CAKEUSDT"
        self.assertTrue(is_robot_executable_signal(snapshot, timeframe="5"))
        self.assertIsNotNone(frozen_corridor(snapshot, triangle_direction="SHORT"))
        self.assertIsNone(frozen_corridor(snapshot, triangle_direction="LONG"))
        now = int(frame.iloc[-1]["time"]) + 300_000
        account = TradingAccountId("paper")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidates, db = root / "candidates", root / "paper.sqlite3"
            self._ready_database(db)
            envelope = create_signal_snapshot(snapshot, timeframe="5",
                                              store_dir=candidates, candidate_id="cake-short")
            record, created = admit_robot_candidate(
                "cake-short", database_path=db, store_dir=candidates, clock_ms=lambda: now)
            self.assertTrue(created)
            self.assertEqual(record.snapshot_sha256,
                             candidate_snapshot_sha256(envelope["signal_snapshot"]))
            self.assertEqual(record.status, "APPROVED")
            self.assertEqual(record.robot_state["phase"], "WAITING_BREAKOUT")
            self.assertIsNone(record.robot_state["direction"])
            self.assertEqual(record.robot_state["entry_capital_stage"]["stage"],
                             TARGETING_CAPITAL_STAGE)
            with SQLiteStore.open(db) as store:
                self.assertIsNone(store.get_robot_reentry_attempt_index(account, record.candidate_id))
                self.assertEqual(store.load_active_paper_limits(account, record.symbol), ())

    def test_ascending_native_m5_admission_is_targeting_only(self):
        self._check_flat_triangle_native_m5_admission_is_targeting_only(descending=False)

    def test_descending_native_m5_admission_is_targeting_only(self):
        self._check_flat_triangle_native_m5_admission_is_targeting_only(descending=True)

    def _check_flat_triangle_native_m5_admission_is_targeting_only(self, *, descending):
        from copy import deepcopy
        from pattern_robot_integration import is_robot_executable_signal
        from terminal.application.robot_portfolio import TARGETING_CAPITAL_STAGE
        from terminal.application.robot_reentry_thesis import frozen_corridor
        from tests.test_robot_state_machine import AscendingNativeTargetingTests

        candidate, _, now = AscendingNativeTargetingTests().fixture(descending=descending)
        snapshot = candidate["signal_snapshot"]
        account = TradingAccountId("paper")
        self.assertTrue(is_robot_executable_signal(snapshot, timeframe="5"))
        self.assertFalse(is_robot_executable_signal(snapshot, timeframe="1"))
        direction = "SHORT" if descending else "LONG"
        opposite = "LONG" if descending else "SHORT"
        self.assertIsNotNone(frozen_corridor(snapshot, triangle_direction=direction))
        self.assertIsNone(frozen_corridor(snapshot, triangle_direction=opposite))
        invalid = deepcopy(snapshot)
        invalid["geometry"]["pair_metrics"]["anchor_sequence"]["first_wave_single"] = False
        self.assertFalse(is_robot_executable_signal(invalid, timeframe="5"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidates, db = root / "candidates", root / "paper.sqlite3"
            self._ready_database(db)
            for identity in ("ascending", "duplicate", "stale"):
                create_signal_snapshot(snapshot, timeframe="5", store_dir=candidates,
                                       candidate_id=identity)
            with self.assertRaises(RobotAdmissionRejected):
                admit_robot_candidate("stale", database_path=db, store_dir=candidates,
                                      clock_ms=lambda: now + 45 * 60_000)
            record, created = admit_robot_candidate(
                "ascending", database_path=db, store_dir=candidates, clock_ms=lambda: now,
            )
            self.assertTrue(created)
            self.assertEqual(record.signal_snapshot["pattern"],
                                 "Descending Triangle" if descending else "Ascending Triangle")
            self.assertEqual(record.robot_state["phase"], "WAITING_BREAKOUT")
            self.assertIsNone(record.robot_state["direction"])
            self.assertEqual(record.robot_state["entry_capital_stage"]["stage"], TARGETING_CAPITAL_STAGE)
            with self.assertRaises(RobotAdmissionRejected):
                admit_robot_candidate("duplicate", database_path=db, store_dir=candidates,
                                      clock_ms=lambda: now)
            with SQLiteStore.open(db) as store:
                self.assertIsNone(store.get_robot_reentry_attempt_index(account, record.candidate_id))
                self.assertEqual(store.load_active_paper_limits(account, record.symbol), ())
                self.assertIsNone(store.get_robot_candidate("stale"))
                self.assertIsNone(store.get_robot_candidate("duplicate"))

    def test_terminal_emergency_quarantine_is_durable_and_symbol_scoped(self):
        """An INVALIDATED label alone cannot erase a still-unknown close."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidates = root / "candidates"
            db_path = root / "paper.sqlite3"
            self._ready_database(db_path)
            self._make_candidate(candidates, "new-ong")
            self._make_candidate(candidates, "peer-sol", symbol="SOLUSDT")
            account = TradingAccountId("paper")
            store = SQLiteStore.open(db_path)
            try:
                old, _ = store.create_robot_candidate(
                    candidate_id="old-unknown", trading_account_id=account,
                    symbol=Symbol("ONGUSDT"), status="APPROVED",
                    signal_snapshot={"symbol": "ONGUSDT", "pattern": "Falling Wedge",
                                     "source": "old"},
                    approved_at_ms=1000, updated_at_ms=1000,
                )
                store.save_robot_candidate_state(
                    old.candidate_id, status="INVALIDATED",
                    robot_state={"phase": "RETEST_DETECTED", "execution": {
                        "emergency_close_pending": True,
                        "emergency_close_intent": {"candidate_id": old.candidate_id},
                    }},
                    expected_revision=0, updated_at_ms=1001,
                )
                self.assertEqual(
                    store.robot_symbol_quarantine_candidate_ids(
                        account, Symbol("ONGUSDT"),
                    ), ("old-unknown",),
                )
                self.assertEqual(
                    store.robot_symbol_quarantine_candidate_ids(
                        account, Symbol("SOLUSDT"),
                    ), (),
                )
            finally:
                store.close()

            with self.assertRaisesRegex(RobotAdmissionRejected, "symbol quarantined"):
                admit_robot_candidate(
                    "new-ong", database_path=db_path, store_dir=candidates,
                    clock_ms=lambda: 2000,
                )
            peer, created = admit_robot_candidate(
                "peer-sol", database_path=db_path, store_dir=candidates,
                clock_ms=lambda: 2001,
            )
            self.assertTrue(created)
            self.assertEqual(peer.symbol, Symbol("SOLUSDT"))
            store = SQLiteStore.open(db_path)
            try:
                self.assertIsNone(store.get_robot_candidate("new-ong"))
                self.assertEqual(store.get_robot_candidate("old-unknown").status, "INVALIDATED")
            finally:
                store.close()

    def test_terminal_proven_emergency_close_does_not_permanently_quarantine_symbol(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._ready_database(root / "paper.sqlite3")
            store = SQLiteStore.open(root / "paper.sqlite3")
            try:
                account = TradingAccountId("paper")
                record, _ = store.create_robot_candidate(
                    candidate_id="proven-closed", trading_account_id=account,
                    symbol=Symbol("ONGUSDT"), status="APPROVED",
                    signal_snapshot={"symbol": "ONGUSDT", "pattern": "Falling Wedge"},
                    approved_at_ms=1000, updated_at_ms=1000,
                )
                store.save_robot_candidate_state(
                    record.candidate_id, status="INVALIDATED",
                    robot_state={"execution": {
                        "emergency_close_intent": {"candidate_id": record.candidate_id},
                        "emergency_close_outcome": "CLOSED_EMERGENCY_PROTECTION_FAILURE",
                    }},
                    expected_revision=0, updated_at_ms=1001,
                )
                self.assertEqual(
                    store.robot_symbol_quarantine_candidate_ids(
                        account, Symbol("ONGUSDT"),
                    ), (),
                )
            finally:
                store.close()

    def test_stopped_runtime_rejects_without_legacy_approval_or_sqlite_admission(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidate_dir = root / "candidates"
            db_path = root / "paper.sqlite3"
            self._make_candidate(candidate_dir)

            store = SQLiteStore.open(db_path)
            try:
                store.initialize_robot_runtime_state(
                    TradingAccountId("paper"), updated_at_ms=1000,
                )
            finally:
                store.close()

            with self.assertRaises(RobotAdmissionRejected):
                admit_robot_candidate(
                    "candidate-1",
                    database_path=db_path,
                    store_dir=candidate_dir,
                    clock_ms=lambda: 1002,
                )

            legacy = load_candidate("candidate-1", store_dir=candidate_dir)
            self.assertEqual(legacy["status"], "AVAILABLE")

            store = SQLiteStore.open(db_path)
            try:
                self.assertIsNone(store.get_robot_candidate("candidate-1"))
            finally:
                store.close()

    def test_unsupported_pattern_is_rejected_before_sqlite_admission(self):
        # config.py is local and may contain secrets; stub it only for this import and
        # restore the module registry immediately afterward (isolated runs have none).
        previous_config = sys.modules.get("config")
        config_stub = types.ModuleType("config")
        config_stub.TELEGRAM_TOKEN = "test-token"
        config_stub.TELEGRAM_CHAT_ID = "owner"
        config_stub.TELEGRAM_CHAT_IDS = ("owner",)
        config_stub.TELEGRAM_ENABLED = True
        config_stub.TELEGRAM_TEST_MODE = False
        config_stub.TIMEFRAME = "5"
        sys.modules["config"] = config_stub
        try:
            import telegram_review
        finally:
            if previous_config is None:
                sys.modules.pop("config", None)
            else:
                sys.modules["config"] = previous_config

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidate_dir = root / "candidates"
            db_path = root / "paper.sqlite3"
            self._make_candidate(candidate_dir, pattern="Triangle Compression")
            self._ready_database(db_path)

            with self.assertRaises(RobotAdmissionRejected) as raised:
                admit_robot_candidate(
                    "candidate-1",
                    database_path=db_path,
                    store_dir=candidate_dir,
                    clock_ms=lambda: 2000,
                )

            self.assertEqual(
                telegram_review._robot_admission_reason_text(raised.exception),
                "паттерн не поддерживается роботом",
            )
            self.assertEqual(
                load_candidate("candidate-1", store_dir=candidate_dir)["status"], "AVAILABLE",
            )
            store = SQLiteStore.open(db_path)
            try:
                self.assertIsNone(store.get_robot_candidate("candidate-1"))
            finally:
                store.close()

    def test_preexisting_double_extremum_candidate_never_passes_admission(self):
        from terminal.application.robot_admission import scanner_candidate_admission_error
        from unittest.mock import patch

        # Frozen snapshots from an older release may still claim Robot-ready.
        # Both manual and autopilot share this exact pure Admission fence.
        for pattern in ("Double Top", "Double Bottom"):
            for status in ("AVAILABLE", "APPROVED"):
                with self.subTest(pattern=pattern, status=status):
                    with tempfile.TemporaryDirectory() as tmp:
                        root = Path(tmp)
                        candidate_dir = root / "candidates"
                        db_path = root / "paper.sqlite3"
                        self._make_candidate(candidate_dir, pattern=pattern)
                        legacy = load_candidate("candidate-1", store_dir=candidate_dir)
                        legacy["status"] = status
                        legacy["signal_snapshot"]["robot_handoff_ready"] = True
                        legacy["signal_snapshot"]["neckline_entry"] = {
                            "direction": "SHORT", "source_timeframe": "1",
                        }
                        error = scanner_candidate_admission_error(legacy)
                        self.assertIn("auxiliary-only", error)
                        with patch("terminal.application.robot_admission.load_candidate", return_value=legacy):
                            with self.assertRaisesRegex(
                                RobotAdmissionRejected, "auxiliary-only",
                            ):
                                admit_robot_candidate(
                                    "candidate-1",
                                    database_path=db_path,
                                    store_dir=candidate_dir,
                                    clock_ms=lambda: 2000,
                                )
                        self.assertFalse(db_path.exists())

    def test_5m_candidate_without_projected_robot_geometry_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidate_dir = root / "candidates"
            db_path = root / "paper.sqlite3"
            create_signal_snapshot(
                {
                    "symbol": "ONGUSDT",
                    "pattern": "Falling Wedge",
                    "timeframe": "5",
                    "geometry": {
                        "current_index": 10,
                        "apex": {"index": 30},
                        "upper_line": {"slope": -1.0, "intercept": 20},
                        "lower_line": {"slope": -0.5, "intercept": 15},
                    },
                    "robot_handoff_ready": False,
                },
                timeframe="5",
                store_dir=candidate_dir,
                candidate_id="candidate-5m",
                created_at="2026-09-09T20:00:00+00:00",
            )
            self._ready_database(db_path)

            with self.assertRaisesRegex(
                RobotAdmissionRejected, "no proven Robot 1m handoff",
            ):
                admit_robot_candidate(
                    "candidate-5m",
                    database_path=db_path,
                    store_dir=candidate_dir,
                    clock_ms=lambda: 2000,
                )

            store = SQLiteStore.open(db_path)
            try:
                self.assertIsNone(store.get_robot_candidate("candidate-5m"))
            finally:
                store.close()

    def test_5m_candidate_with_projected_robot_geometry_is_admitted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidate_dir = root / "candidates"
            db_path = root / "paper.sqlite3"
            create_signal_snapshot(
                {
                    "symbol": "ONGUSDT",
                    "pattern": "Falling Wedge",
                    "timeframe": "5",
                    "geometry": {
                        "current_index": 10,
                        "apex": {"index": 30},
                        "upper_line": {"slope": -1.0, "intercept": 20},
                        "lower_line": {"slope": -0.5, "intercept": 15},
                    },
                    "robot_geometry": {
                        "current_index": 10,
                        "apex": {"index": 110.0},
                        "upper_line": {"slope": -0.2, "intercept": 12.0},
                        "lower_line": {"slope": -0.1, "intercept": 11.0},
                    },
                    "scanner_geometry_cursor": {
                        "version": "1.0",
                        "timeframe": "1",
                        "geometry_index": 10,
                        "source_candle_time_ms": 1_000_000,
                    },
                    "robot_handoff_ready": True,
                    "scanner_source_timeframe": "5",
                },
                timeframe="5",
                store_dir=candidate_dir,
                candidate_id="candidate-5m",
                created_at="2026-09-09T20:00:00+00:00",
            )
            self._ready_database(db_path)

            record, created = admit_robot_candidate(
                "candidate-5m",
                database_path=db_path,
                store_dir=candidate_dir,
                clock_ms=lambda: 2000,
            )

            self.assertTrue(created)
            self.assertEqual(record.status, "APPROVED")
            self.assertEqual(
                record.signal_snapshot["scanner_source_timeframe"], "5",
            )
            self.assertEqual(
                record.signal_snapshot["robot_geometry"]["apex"]["index"],
                110.0,
            )

    def test_l_shape_5m_admission_persists_restart_safe_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidate_dir = root / "candidates"
            db_path = root / "paper.sqlite3"
            create_signal_snapshot(
                {
                    "symbol": "ONGUSDT",
                    "pattern": "L-shape",
                    "timeframe": "5",
                    "scanner_source_timeframe": "5",
                    "robot_handoff_ready": True,
                    "l_shape": {
                        "direction": "LONG",
                        "source_timeframe": "5",
                        "breakout_time_ms": 1_000_000,
                        "extreme_time_ms": 900_000,
                        "reference": 100,
                        "target": 110,
                        "stop": 96,
                        "stop_kind": "STRUCTURAL",
                        "structural_stop": 96,
                        "potential_percent": 10,
                        "reward_risk": 2.5,
                    },
                },
                timeframe="5",
                store_dir=candidate_dir,
                candidate_id="candidate-lshape",
                created_at="2026-09-25T20:00:00+00:00",
            )
            self._ready_database(db_path)

            record, created = admit_robot_candidate(
                "candidate-lshape",
                database_path=db_path,
                store_dir=candidate_dir,
                clock_ms=lambda: 2000,
            )

            self.assertTrue(created)
            self.assertEqual(record.status, "APPROVED")
            self.assertEqual(record.robot_state["phase"], "L_SHAPE_WAITING_RETEST")
            self.assertEqual(record.robot_state["direction"], "LONG")
            self.assertEqual(
                load_candidate("candidate-lshape", store_dir=candidate_dir)["status"],
                "APPROVED",
            )

    def test_l_shape_other_timeframe_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidate_dir = root / "candidates"
            db_path = root / "paper.sqlite3"
            create_signal_snapshot(
                {
                    "symbol": "ONGUSDT",
                    "pattern": "L-shape",
                    "timeframe": "15",
                    "scanner_source_timeframe": "15",
                    "robot_handoff_ready": True,
                    "l_shape": {
                        "direction": "LONG",
                        "source_timeframe": "15",
                        "breakout_time_ms": 1_000_000,
                        "extreme_time_ms": 900_000,
                        "reference": 100,
                        "target": 110,
                        "stop": 96,
                        "stop_kind": "STRUCTURAL",
                        "structural_stop": 96,
                        "potential_percent": 10,
                        "reward_risk": 2.5,
                    },
                },
                timeframe="15",
                store_dir=candidate_dir,
                candidate_id="candidate-lshape-15m",
                created_at="2026-09-25T20:00:00+00:00",
            )
            self._ready_database(db_path)

            with self.assertRaisesRegex(
                RobotAdmissionRejected, "only 1m or 5m",
            ):
                admit_robot_candidate(
                    "candidate-lshape-15m",
                    database_path=db_path,
                    store_dir=candidate_dir,
                    clock_ms=lambda: 2000,
                )

            store = SQLiteStore.open(db_path)
            try:
                self.assertIsNone(store.get_robot_candidate("candidate-lshape-15m"))
            finally:
                store.close()

    def test_ready_runtime_admits_and_marks_legacy_approved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidate_dir = root / "candidates"
            db_path = root / "paper.sqlite3"
            self._make_candidate(candidate_dir)
            self._ready_database(db_path)

            record, created = admit_robot_candidate(
                "candidate-1",
                approval={"source": "telegram_robot_button", "message_id": 100},
                database_path=db_path,
                store_dir=candidate_dir,
                clock_ms=lambda: 2000,
            )

            self.assertTrue(created)
            self.assertEqual(record.candidate_id, "candidate-1")
            self.assertEqual(record.trading_account_id, TradingAccountId("paper"))
            self.assertEqual(record.status, "APPROVED")
            self.assertEqual(load_candidate("candidate-1", store_dir=candidate_dir)["status"], "APPROVED")

    def test_proven_source_terminal_snapshot_is_never_admitted_manually(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidate_dir = root / "candidates"
            db_path = root / "paper.sqlite3"
            envelope = self._make_candidate(candidate_dir, "expired-1")
            self._make_candidate(candidate_dir, "live-1")
            self._ready_database(db_path)
            sidecar = source_terminal_events_path(db_path)
            append_source_terminal_event(sidecar, SourceTerminalEvent(
                trading_account_id="paper", candidate_ref="expired-1",
                snapshot_sha256=candidate_snapshot_sha256(envelope["signal_snapshot"]),
                source="SCANNER", terminal_status="EXPIRED",
                rule="WEDGE_EXPIRED_AT_APEX_NO_RETEST", rule_version="2",
                evidence_json="{}", observed_at_ms=1))

            def admit(ref):
                return admit_robot_candidate(ref, database_path=db_path, store_dir=candidate_dir,
                                             clock_ms=lambda: 2000)

            with self.assertRaisesRegex(RobotAdmissionRejected, "proven terminal"):
                admit("expired-1")
            store = SQLiteStore.open(db_path)
            try:
                self.assertIsNone(store.get_robot_candidate("expired-1"))  # nothing was created
            finally:
                store.close()
            self.assertEqual(load_candidate("expired-1", store_dir=candidate_dir)["status"], "AVAILABLE")

            self.assertTrue(admit("live-1")[1])  # another signal is unaffected

            sidecar.write_bytes(b"not a database")  # unreadable sidecar: no unsafe bypass
            self._make_candidate(candidate_dir, "later-1")
            with self.assertRaisesRegex(RobotAdmissionRejected, "unavailable"):
                admit("later-1")

    def test_repeat_admission_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidate_dir = root / "candidates"
            db_path = root / "paper.sqlite3"
            self._make_candidate(candidate_dir)
            self._ready_database(db_path)

            first, created = admit_robot_candidate(
                "candidate-1",
                database_path=db_path,
                store_dir=candidate_dir,
                clock_ms=lambda: 2000,
            )
            second, repeated_created = admit_robot_candidate(
                "candidate-1",
                database_path=db_path,
                store_dir=candidate_dir,
                clock_ms=lambda: 3000,
            )

            self.assertTrue(created)
            self.assertFalse(repeated_created)
            self.assertEqual(first, second)

    def test_existing_admission_is_returned_without_requiring_runtime_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidate_dir = root / "candidates"
            db_path = root / "paper.sqlite3"
            self._make_candidate(candidate_dir)
            self._ready_database(db_path)

            first, _ = admit_robot_candidate(
                "candidate-1",
                database_path=db_path,
                store_dir=candidate_dir,
                clock_ms=lambda: 2000,
            )

            store = SQLiteStore.open(db_path)
            try:
                runtime = store.get_robot_runtime_state(TradingAccountId("paper"))
                assert runtime is not None
                store.update_robot_runtime_state(
                    TradingAccountId("paper"),
                    mode="ROBOT_STOPPED",
                    recovery_status="ROBOT_STOPPED",
                    reason=None,
                    expected_version=runtime.version,
                    updated_at_ms=3000,
                )
            finally:
                store.close()

            second, created = admit_robot_candidate(
                "candidate-1",
                database_path=db_path,
                store_dir=candidate_dir,
                clock_ms=lambda: 4000,
            )

            self.assertFalse(created)
            self.assertEqual(first, second)

    def test_active_owner_on_symbol_advisory_rejects_new_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidate_dir = root / "candidates"
            db_path = root / "paper.sqlite3"
            self._make_candidate(candidate_dir, "owner")
            self._make_candidate(candidate_dir, "candidate-2")
            self._ready_database(db_path)

            store = SQLiteStore.open(db_path)
            try:
                owner_snapshot = load_candidate("owner", store_dir=candidate_dir)["signal_snapshot"]
                store.create_robot_candidate(
                    candidate_id="owner",
                    trading_account_id=TradingAccountId("paper"),
                    symbol=Symbol("ONGUSDT"),
                    status="APPROVED",
                    signal_snapshot=owner_snapshot,
                    approved_at_ms=1500,
                    updated_at_ms=1500,
                )
                store.create_robot_trade(
                    trade_id="robot-trade-owner",
                    trading_account_id=TradingAccountId("paper"),
                    candidate_id="owner",
                    symbol=Symbol("ONGUSDT"),
                    direction="LONG",
                    pattern="Falling Wedge",
                    source_timeframe="1",
                    signal_time_ms=1500,
                    entry_time_ms=1600,
                    entry_path="LIMIT",
                    actual_wv=Decimal("1"),
                    average_entry=Decimal("1"),
                    stop_price=Decimal("0.9"),
                    take_price=Decimal("1.2"),
                    entry_quantity=Decimal("1"),
                    entry_position_version=1,
                    created_at_ms=1600,
                )
            finally:
                store.close()

            with self.assertRaisesRegex(
                RobotAdmissionRejected, "active exposure owner: owner",
            ):
                admit_robot_candidate(
                    "candidate-2",
                    database_path=db_path,
                    store_dir=candidate_dir,
                    clock_ms=lambda: 2000,
                )

            self.assertEqual(
                load_candidate("candidate-2", store_dir=candidate_dir)["status"],
                "AVAILABLE",
            )
            store = SQLiteStore.open(db_path)
            try:
                self.assertIsNone(store.get_robot_candidate("candidate-2"))
            finally:
                store.close()


def _legacy_active_robot_owner_candidate_ids(store, account, symbol, *, excluding_candidate_id=None):
    """Verbatim copy of active_robot_owner_candidate_ids before the light read."""
    from collections.abc import Mapping

    owners = []
    for record in store.load_robot_candidates(account):
        if record.symbol != symbol or record.candidate_id == excluding_candidate_id:
            continue
        if record.status == "OPEN":
            owners.append(record.candidate_id)
            continue
        if record.status != "APPROVED" or not isinstance(record.robot_state, Mapping):
            continue
        execution = record.robot_state.get("execution")
        if not isinstance(execution, Mapping):
            continue
        order_id = execution.get("limit_order_id")
        if not isinstance(order_id, str) or not order_id.strip():
            continue
        order = store.get_paper_limit(order_id, account)
        if order is not None and order.filled_quantity > 0:
            owners.append(record.candidate_id)
    return tuple(sorted(set(owners)))


class ActiveRobotOwnerLightReadTests(unittest.TestCase):
    ACCOUNT = TradingAccountId("paper")

    def _candidate(self, store, candidate_id, symbol, *, state=None, final_status=None):
        store.create_robot_candidate(
            candidate_id=candidate_id, trading_account_id=self.ACCOUNT, symbol=Symbol(symbol),
            status="APPROVED", signal_snapshot={"symbol": symbol, "id": candidate_id},
            approved_at_ms=1000, updated_at_ms=1000,
        )
        revision = 0
        if state is not None:
            store.save_robot_candidate_state(
                candidate_id, status="APPROVED", robot_state=state,
                expected_revision=revision, updated_at_ms=1001,
            )
            revision += 1
        if final_status is not None:
            store.save_robot_candidate_state(
                candidate_id, status=final_status, robot_state=state or {},
                expected_revision=revision, updated_at_ms=1002,
            )

    def _trade(self, store, candidate_id, symbol):
        store.create_robot_trade(
            trade_id=f"trade-{candidate_id}", trading_account_id=self.ACCOUNT,
            candidate_id=candidate_id, symbol=Symbol(symbol), direction="LONG",
            pattern="Falling Wedge", source_timeframe="1", signal_time_ms=1500,
            entry_time_ms=1600, entry_path="LIMIT", actual_wv=Decimal("1"),
            average_entry=Decimal("1"), stop_price=Decimal("0.9"), take_price=Decimal("1.2"),
            entry_quantity=Decimal("1"), entry_position_version=1, created_at_ms=1600,
        )

    def test_owners_match_previous_full_read(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from terminal.application.robot_admission import active_robot_owner_candidate_ids

        filled = lambda order_id: {"execution": {"limit_order_id": order_id}}
        fills = {"lim-filled": Decimal("0.5"), "lim-unfilled": Decimal("0"),
                 "lim-other-symbol": Decimal("1"), "lim-expired": Decimal("1"),
                 "lim-invalidated": Decimal("1")}
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore.open(Path(tmp) / "paper.sqlite3")
            try:
                self._candidate(store, "open", "ONGUSDT")
                self._trade(store, "open", "ONGUSDT")                       # OPEN -> owner
                self._candidate(store, "approved-filled", "ONGUSDT", state=filled("lim-filled"))
                self._candidate(store, "approved-unfilled", "ONGUSDT", state=filled("lim-unfilled"))
                self._candidate(store, "approved-missing-order", "ONGUSDT", state=filled("lim-missing"))
                self._candidate(store, "approved-no-state", "ONGUSDT")
                self._candidate(store, "other-symbol", "ETHUSDT", state=filled("lim-other-symbol"))
                self._candidate(store, "expired", "ONGUSDT", state=filled("lim-expired"),
                                final_status="EXPIRED")
                self._candidate(store, "invalidated", "ONGUSDT", state=filled("lim-invalidated"),
                                final_status="INVALIDATED")
                self._candidate(store, "closed", "ONGUSDT")
                self._trade(store, "closed", "ONGUSDT")
                store.close_robot_trade(
                    "trade-closed", exit_time_ms=3000, exit_price=Decimal("1.1"),
                    exit_reason="TAKE", realized_pnl_usdt=Decimal("0.1"),
                    realized_pnl_pct=Decimal("10"), fees_costs_usdt=Decimal("0"),
                    updated_at_ms=3000,
                )
                self.assertEqual(store.get_robot_candidate("closed").status, "CLOSED")

                fake_limit = lambda order_id, account: (
                    SimpleNamespace(filled_quantity=fills[order_id]) if order_id in fills else None
                )
                with patch.object(store, "get_paper_limit", side_effect=fake_limit):
                    for symbol, excluding in (
                        ("ONGUSDT", None), ("ONGUSDT", "open"), ("ONGUSDT", "approved-filled"),
                        ("ETHUSDT", None), ("BTCUSDT", None),
                    ):
                        with self.subTest(symbol=symbol, excluding=excluding):
                            new = active_robot_owner_candidate_ids(
                                store, self.ACCOUNT, Symbol(symbol),
                                excluding_candidate_id=excluding,
                            )
                            old = _legacy_active_robot_owner_candidate_ids(
                                store, self.ACCOUNT, Symbol(symbol),
                                excluding_candidate_id=excluding,
                            )
                            self.assertEqual(new, old)
                    self.assertEqual(
                        active_robot_owner_candidate_ids(store, self.ACCOUNT, Symbol("ONGUSDT")),
                        ("approved-filled", "open"),
                    )
            finally:
                store.close()


class BoxPlanOwnerAdmissionTests(unittest.TestCase):
    """Owner 🤖 Робот tap on a frozen Ikigai Box plan (BOX_PLAN_ONLY source)."""

    def setUp(self):
        from tests.test_box_plan_persistence import snapshot

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "paper.sqlite3"
        self.candidates = Path(self.tmp.name) / "candidates"
        store = SQLiteStore.open(self.db)
        try:
            self.source, _ = store.save_box_plan_only(snapshot=snapshot(), created_at_ms=3001)
            store.initialize_robot_runtime_state(TradingAccountId("paper"), updated_at_ms=3001)
        finally:
            store.close()
        from terminal.application.robot_admission import box_plan_admission_handle

        self.handle = box_plan_admission_handle(self.source.candidate_id)

    def _set_runtime(self, mode, recovery_status):
        store = SQLiteStore.open(self.db)
        try:
            current = store.get_robot_runtime_state(TradingAccountId("paper"))
            store.update_robot_runtime_state(
                TradingAccountId("paper"), mode=mode, recovery_status=recovery_status,
                reason=None, expected_version=current.version,
                updated_at_ms=current.updated_at_ms + 1,
            )
        finally:
            store.close()

    def _rows(self):
        store = SQLiteStore.open(self.db)
        try:
            return {item.candidate_id: item for item in store.load_robot_candidates(TradingAccountId("paper"))}
        finally:
            store.close()

    def _admit(self, handle=None, now=5000):
        return admit_robot_candidate(
            handle or self.handle, database_path=self.db, store_dir=self.candidates,
            clock_ms=lambda: now,
        )

    def test_handle_fits_telegram_callback_and_names_the_exact_source(self):
        self.assertTrue(self.handle.startswith("bp-"))
        self.assertTrue(self.source.candidate_id.startswith("box-plan-" + self.handle[3:]))
        self.assertLessEqual(len(f"robot:approve:{self.handle}".encode("utf-8")), 64)

    def test_ready_owner_tap_hands_off_source_to_linked_entry_ready_candidate(self):
        self._set_runtime("ROBOT_RUNNING", "READY")
        record, changed = self._admit()
        self.assertTrue(changed)
        self.assertEqual(record.status, "APPROVED")
        self.assertEqual(record.robot_state["phase"], "BOX_ENTRY_READY")
        self.assertEqual(record.robot_state["pattern"], "IKIGAI_BOX")
        self.assertEqual(record.robot_state["source_box_candidate_id"], self.source.candidate_id)
        self.assertEqual(record.signal_snapshot["source_box_candidate_id"], self.source.candidate_id)
        rows = self._rows()
        self.assertEqual(rows[self.source.candidate_id].status, "BOX_PLAN_ONLY")
        self.assertEqual(rows[self.source.candidate_id].snapshot_sha256, self.source.snapshot_sha256)
        self.assertEqual(len(rows), 2)
        self.assertFalse(self.candidates.exists())  # no legacy JSON envelope for Box

    def test_duplicate_tap_is_idempotent_even_after_robot_leaves_ready(self):
        self._set_runtime("ROBOT_RUNNING", "READY")
        first, changed = self._admit()
        self.assertTrue(changed)
        self._set_runtime("ROBOT_RUNNING", "PAUSED")
        second, changed_again = self._admit(now=6000)
        self.assertFalse(changed_again)
        self.assertEqual(second.candidate_id, first.candidate_id)
        self.assertEqual(len(self._rows()), 2)

    def test_quarantined_symbol_blocks_new_box_handoff(self):
        self._set_runtime("ROBOT_RUNNING", "READY")
        account = TradingAccountId("paper")
        store = SQLiteStore.open(self.db)
        try:
            old, _ = store.create_robot_candidate(
                candidate_id="box-old-unknown", trading_account_id=account,
                symbol=self.source.symbol, status="APPROVED",
                signal_snapshot={"symbol": self.source.symbol.value,
                                 "pattern": "Falling Wedge", "source": "old"},
                approved_at_ms=3002, updated_at_ms=3002,
            )
            store.save_robot_candidate_state(
                old.candidate_id, status="INVALIDATED",
                robot_state={"execution": {"emergency_close_pending": True}},
                expected_revision=0, updated_at_ms=3003,
            )
        finally:
            store.close()
        with self.assertRaisesRegex(RobotAdmissionRejected, "symbol quarantined"):
            self._admit()
        self.assertEqual(self._rows()[self.source.candidate_id].status, "BOX_PLAN_ONLY")

    def test_not_ready_robot_fails_closed_and_leaves_source_immutable(self):
        for mode, status in (
            ("ROBOT_STOPPED", "ROBOT_STOPPED"),
            ("ROBOT_RUNNING", "PAUSED"),
            ("ROBOT_RUNNING", "RECONCILIATION_REQUIRED"),
        ):
            with self.subTest(mode=mode, status=status):
                if (mode, status) != ("ROBOT_STOPPED", "ROBOT_STOPPED"):
                    self._set_runtime(mode, status)
                with self.assertRaisesRegex(RobotAdmissionRejected, "not ready"):
                    self._admit()
                rows = self._rows()
                self.assertEqual(list(rows), [self.source.candidate_id])
                self.assertEqual(rows[self.source.candidate_id].status, "BOX_PLAN_ONLY")
                self.assertEqual(
                    rows[self.source.candidate_id].snapshot_sha256, self.source.snapshot_sha256,
                )
                if (mode, status) != ("ROBOT_STOPPED", "ROBOT_STOPPED"):
                    self._set_runtime("ROBOT_STOPPED", "ROBOT_STOPPED")

    def test_unknown_or_malformed_handles_fail_closed(self):
        self._set_runtime("ROBOT_RUNNING", "READY")
        for handle in ("bp-" + "0" * 40, "bp-" + self.handle[3:-1], "bp-" + self.handle[3:].upper(),
                       "bp-" + self.handle[3:] + "0"):
            with self.subTest(handle=handle):
                with self.assertRaisesRegex(RobotAdmissionRejected, "not admissible"):
                    self._admit(handle)
        self.assertEqual(list(self._rows()), [self.source.candidate_id])

    def test_full_source_id_still_cannot_bypass_through_the_json_path(self):
        self._set_runtime("ROBOT_RUNNING", "READY")
        create_signal_snapshot({"symbol": "BTCUSDT", "pattern": "Falling Wedge"},
                               timeframe="1", candidate_id=self.source.candidate_id,
                               store_dir=self.candidates)
        with self.assertRaisesRegex(RobotAdmissionRejected, "BOX_PLAN_ONLY"):
            self._admit(self.source.candidate_id)
        self.assertEqual(list(self._rows()), [self.source.candidate_id])


if __name__ == "__main__":
    unittest.main()
