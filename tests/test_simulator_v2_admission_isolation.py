import unittest
from unittest.mock import Mock, patch

from terminal.domain.models import TradingAccountId
from terminal.application.robot_admission import (
    _admit_scanner_candidate,
    _admit_box_plan_candidate,
    RobotAdmissionRejected,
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
