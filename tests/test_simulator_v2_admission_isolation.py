import unittest
from unittest.mock import Mock, patch

from terminal.domain.models import TradingAccountId
from terminal.application.robot_admission import (
    _admit_scanner_candidate,
    _admit_box_plan_candidate,
    admit_robot_candidate,
    RobotAdmissionRejected,
)
from terminal.application.robot_autopilot_shadow import (
    SOURCE_BOX_PLAN,
    admit_arrived_auto_candidate,
)


class AdmissionIsolationTests(unittest.TestCase):
    def test_invalid_simulation_contexts(self):
        inactive = Mock()
        inactive.in_robot_admission_transaction.return_value = False
        active = Mock()
        active.in_robot_admission_transaction.return_value = True

        cases = (
            ("simulation:", active, lambda: 1000),
            ("foreign:test", active, lambda: 1000),
            ("simulation:test", None, lambda: 1000),
            ("simulation:test", inactive, lambda: 1000),
            ("simulation:test", active, None),
        )
        for value, store, clock in cases:
            with self.subTest(account=value, store=store, clock=clock):
                account = TradingAccountId(value)
                with patch("terminal.application.robot_admission.SQLiteStore.open") as opened:
                    with self.assertRaisesRegex(RobotAdmissionRejected, "Invalid SIMULATION"):
                        _admit_scanner_candidate(
                            "test", candidate={},
                            trading_account_id=account,
                            transaction_store=store,
                            mark_legacy_approved=False,
                            clock_ms=clock,
                        )
                    with self.assertRaisesRegex(RobotAdmissionRejected, "Invalid SIMULATION"):
                        _admit_box_plan_candidate(
                            "bp-test", database_path=None,
                            trading_account_id=account,
                            transaction_store=store,
                            clock_ms=clock,
                        )
                    opened.assert_not_called()

    def test_simulation_cannot_approve_legacy_source(self):
        store = Mock()
        store.in_robot_admission_transaction.return_value = True
        with self.assertRaisesRegex(RobotAdmissionRejected, "Invalid SIMULATION"):
            _admit_scanner_candidate(
                "test", candidate={},
                trading_account_id=TradingAccountId("simulation:test"),
                transaction_store=store,
                clock_ms=lambda: 1000,
                mark_legacy_approved=True,
            )

class HistoricalPaperAutoIsolationTests(unittest.TestCase):
    def test_isolated_auto_arrival_waits_without_authoritative_protection(self):
        import tempfile
        from decimal import Decimal
        from pathlib import Path
        from terminal.persistence.sqlite_store import SQLiteStore
        from terminal.application.robot_autopilot_shadow import prepare_arrival_portfolio
        from tests.test_box_plan_persistence import snapshot

        account = TradingAccountId("simulation:autopilot-parity")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "simulation.sqlite3"
            store = SQLiteStore.open(path, allow_simulation_box_accounts=True)
            try:
                store.initialize_paper_account(account, Decimal("5000"), updated_at_ms=1)
                runtime = store.initialize_robot_runtime_state(account, updated_at_ms=1000)
                store.update_robot_runtime_state(
                    account, mode="ROBOT_RUNNING", recovery_status="READY",
                    reason=None, expected_version=runtime.version,
                    updated_at_ms=1001,
                )
                autopilot = store.initialize_robot_autopilot_state(account, updated_at_ms=1000)
                store.update_robot_autopilot_state(
                    account, mode="PAPER_AUTO",
                    expected_version=autopilot.version, updated_at_ms=1001,
                )
                plan, _ = store.save_box_plan_only_for_account(
                    snapshot=snapshot(), trading_account_id=account,
                    created_at_ms=3001,
                )
                prepared = prepare_arrival_portfolio(
                    path, account, source=SOURCE_BOX_PLAN,
                    candidate_ref=plan.candidate_id, clock_ms=lambda: 5000,
                )
                self.assertIsNotNone(prepared)
                try:
                    decision = admit_arrived_auto_candidate(
                        store, account, source=SOURCE_BOX_PLAN,
                        candidate_ref=plan.candidate_id, clock_ms=lambda: 5000,
                        simulation_replay=True,
                        prepared_arrival=prepared,
                        protection_healthy=lambda: None,
                        candidate_fresh=lambda _symbol, _snapshot: True,
                    )
                finally:
                    prepared.close()
                self.assertEqual(decision.result.outcome, "WAIT")
                self.assertEqual(decision.result.reason_code, "PROTECTION_HEALTH_UNKNOWN")
                self.assertIsNone(decision.candidate)
                self.assertFalse(decision.candidate_created)
                self.assertEqual(store.count_robot_auto_decisions(account), 1)
                self.assertFalse(store.load_active_robot_candidates_for_symbol(
                    account, plan.symbol
                ))
            finally:
                store.close()


    def test_public_admission_rejects_non_box_or_nonisolated_replay(self):
        for account, candidate in (
            ("simulation:case", "scanner-id"),
            ("simulation:", "bp-00000000000000000000000000000000"),
            ("foreign:test", "bp-00000000000000000000000000000000"),
        ):
            with self.subTest(account=account, candidate=candidate):
                store = Mock()
                store._allow_simulation_box_accounts = True
                store._box_account_allowed.return_value = True
                store.in_robot_admission_transaction.return_value = True
                with patch("terminal.application.robot_admission.SQLiteStore.open") as opened:
                    with self.assertRaisesRegex(RobotAdmissionRejected, "isolated transaction"):
                        admit_robot_candidate(
                            candidate,
                            trading_account_id=TradingAccountId(account),
                            transaction_store=store,
                            clock_ms=lambda: 1000,
                            mark_legacy_approved=False,
                        )
                    opened.assert_not_called()

    def test_public_admission_replay_requires_private_store_and_no_legacy(self):
        store = Mock()
        store._allow_simulation_box_accounts = False
        store._box_account_allowed.return_value = True
        store.in_robot_admission_transaction.return_value = True
        account = TradingAccountId("simulation:case")
        with self.assertRaisesRegex(RobotAdmissionRejected, "isolated transaction"):
            admit_robot_candidate(
                "bp-" + "0" * 32,
                trading_account_id=account,
                transaction_store=store,
                clock_ms=lambda: 1000,
                mark_legacy_approved=False,
            )
        store._allow_simulation_box_accounts = True
        with self.assertRaisesRegex(RobotAdmissionRejected, "isolated transaction"):
            admit_robot_candidate(
                "bp-" + "0" * 32,
                trading_account_id=account,
                transaction_store=store,
                clock_ms=lambda: 1000,
                mark_legacy_approved=True,
            )

    def test_autopilot_rejects_unproven_simulation_before_any_state_read(self):
        store = Mock()
        store._allow_simulation_box_accounts = True
        store._box_account_allowed.return_value = True
        account = TradingAccountId("simulation:case")
        kwargs = dict(
            source=SOURCE_BOX_PLAN,
            candidate_ref="bp-" + "0" * 32,
            clock_ms=lambda: 1000,
            protection_healthy=lambda: True,
            candidate_fresh=lambda _symbol, _snapshot: True,
            prepared_arrival=object(),
        )
        with self.assertRaisesRegex(ValueError, "isolated historical"):
            admit_arrived_auto_candidate(store, account, **kwargs)
        store.get_robot_autopilot_state.assert_not_called()
        for missing in ("clock_ms", "protection_healthy", "candidate_fresh", "prepared_arrival"):
            with self.subTest(missing=missing):
                values = dict(kwargs, simulation_replay=True)
                values[missing] = None
                with self.assertRaisesRegex(ValueError, "isolated historical"):
                    admit_arrived_auto_candidate(store, account, **values)
        store.get_robot_autopilot_state.assert_not_called()

    def test_replay_flag_cannot_target_real_paper(self):
        store = Mock()
        with self.assertRaisesRegex(ValueError, "must never address"):
            admit_arrived_auto_candidate(
                store, TradingAccountId("paper"),
                source=SOURCE_BOX_PLAN, candidate_ref="unused",
                simulation_replay=True,
            )
        store.get_robot_autopilot_state.assert_not_called()
