import unittest
from unittest.mock import Mock

from terminal.application import robot_admission as admission


class WedgeAdmissionAccountTest(unittest.TestCase):
    def args(self):
        return dict(
            candidate_id="test", expected_revision=1,
            expected_ready_version=1, get_pinned_receipt=Mock(),
            get_book=Mock(), coverage_ready=Mock(),
            tick_size=Mock(), clock_ms=Mock())

    def test_account_routing(self):
        for kwargs, expected in (
            ({}, admission.PAPER_ACCOUNT_ID),
            ({"account": admission.TradingAccountId("simulation:test")},
             admission.TradingAccountId("simulation:test")),
        ):
            with self.subTest(account=expected):
                store = Mock()
                store.in_robot_admission_transaction.return_value = True
                store.get_robot_runtime_state.return_value = None
                admission.read_wedge_impulse_reservation(
                    store, **kwargs, **self.args())
                store.get_robot_runtime_state.assert_called_once_with(expected)

    def test_invalid_accounts_rejected_before_store_access(self):
        for account in ("live", "simulation:", "unknown"):
            with self.subTest(account=account):
                store = Mock()
                with self.assertRaises(admission.RobotAdmissionRejected):
                    admission.read_wedge_impulse_reservation(
                        store, account=admission.TradingAccountId(account),
                        **self.args())
                self.assertEqual(store.mock_calls, [])

    def test_simulation_external_facts_rejected(self):
        store = Mock()
        with self.assertRaises(admission.RobotAdmissionRejected):
            admission.read_wedge_impulse_reservation(
                store, account=admission.TradingAccountId("simulation:test"),
                portfolio_facts=object(), **self.args())
        self.assertEqual(store.mock_calls, [])
