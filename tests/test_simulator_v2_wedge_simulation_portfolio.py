"""First-entry-only shared equity/portfolio proof; no virtual or real orders."""
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from research.simulator_v2.wedge_historical_market import _record
from research.simulator_v2.wedge_simulation_portfolio import read_simulation_first_wedge_risk
from terminal.application.paper_daily_equity import (
    compute_paper_daily_equity, compute_simulation_daily_equity, msk_day_start_ms,
)
from terminal.application.robot_portfolio import (
    collect_portfolio_facts, collect_simulation_first_entry_portfolio_facts,
)
from terminal.application.robot_reentry_adapter import automatic_reentry_proposal
from terminal.domain.models import TradingAccountId
from terminal.persistence.sqlite_store import SQLiteStore
from tests import test_simulator_v2_wedge_historical_market as historical_tests
from terminal.application.robot_admission import candidate_snapshot_sha256


class FirstWedgeRiskTests(unittest.TestCase):
    def exercise(self, root, *, reject_paper=False, malformed_source=False):
        data = historical_tests.HistoricalWedgeTests().observed_fixture(root)["candidate"]
        # Shift the entire synthetic source to a day with a valid prior deposit.
        shift = 172800000
        c = data["candidate"]
        c["approved_at_ms"] += shift
        c["updated_at_ms"] += shift
        snapshot = c["signal_snapshot"]
        snapshot["scanner_source_candle_time_ms"] += shift
        snapshot["scanner_geometry_cursor"]["source_candle_time_ms"] += shift
        digest = candidate_snapshot_sha256(snapshot)
        c["snapshot_sha256"] = digest
        d = data["admission_decisions"][0]
        d["evaluated_at_ms"] += shift
        d["snapshot_sha256"] = digest
        d["source_identity"] = f'{c["candidate_id"]}:{digest}'
        source = _record(data)
        account = TradingAccountId("simulation:" + "a" * 32)
        paper = TradingAccountId("paper")
        with closing(SQLiteStore.open(root / "private.sqlite3")) as store:
            # Deposit is explicit research input prior to the modeled day.
            _, day_start = msk_day_start_ms(source.updated_at_ms)
            store.initialize_paper_account(account, Decimal("1000"), updated_at_ms=day_start - 1)
            runtime = store.initialize_robot_runtime_state(account, updated_at_ms=source.updated_at_ms)
            store.update_robot_runtime_state(
                account, mode="ROBOT_RUNNING", recovery_status="READY", reason=None,
                expected_version=runtime.version, updated_at_ms=source.updated_at_ms)
            candidate, _ = store.create_robot_candidate(
                candidate_id=source.candidate_id, trading_account_id=account,
                symbol=source.symbol, status="APPROVED", signal_snapshot=source.signal_snapshot,
                approved_at_ms=source.approved_at_ms, updated_at_ms=source.updated_at_ms)
            candidate = store.save_robot_candidate_state(
                candidate.candidate_id, status="APPROVED", robot_state=source.robot_state,
                expected_revision=candidate.state_revision, updated_at_ms=source.updated_at_ms)
            if reject_paper:
                store.initialize_paper_account(paper, Decimal("1000"), updated_at_ms=day_start - 1)
            with store.robot_admission_transaction():
                proposal = automatic_reentry_proposal(
                    store, account, candidate_id=candidate.candidate_id, symbol=candidate.symbol,
                    snapshot=candidate.signal_snapshot, now_ms=source.approved_at_ms)
                self.assertIsNotNone(proposal)
                store.create_robot_reentry_campaign(
                    account=account, campaign_id=proposal.campaign_id,
                    first_candidate_id=candidate.candidate_id,
                    frozen_thesis_sha256=proposal.frozen_thesis_sha256, direction=proposal.direction,
                    original_risk_budget_usdt=proposal.original_risk_budget_usdt,
                    reserved_risk_usdt=proposal.reserved_risk_usdt,
                    reserved_at_ms=source.updated_at_ms)
                self.assertFalse(collect_portfolio_facts(store, account)["available"])
                self.assertFalse(collect_simulation_first_entry_portfolio_facts(store, paper)["available"])
                with self.assertRaises(ValueError):
                    store.load_paper_portfolio_rows(account)
                if malformed_source:
                    with self.assertRaises(ValueError):
                        read_simulation_first_wedge_risk(
                            store, account, observed_source=data, now_ms=source.updated_at_ms - 1)
                    return
                risk, portfolio = read_simulation_first_wedge_risk(
                    store, account, observed_source=data, now_ms=source.updated_at_ms)
                if reject_paper:
                    self.assertIsNone(risk)
                    self.assertFalse(portfolio["available"])
                else:
                    self.assertTrue(portfolio["available"], portfolio)
                    self.assertEqual(portfolio["open_exposure_usdt"], "0")
                    self.assertEqual(risk.limit_usdt, Decimal("100"))
                    self.assertEqual(risk.committed_usdt, Decimal("0"))
                self.assertEqual(store.load_open_robot_trades(account), ())
                self.assertEqual(store.load_executions(), ())

    def test_isolated_risk_headroom(self):
        with TemporaryDirectory() as td:
            self.exercise(Path(td))

    def test_mixed_paper_database_refused(self):
        with TemporaryDirectory() as td:
            self.exercise(Path(td), reject_paper=True)

    def test_future_observed_state_refused(self):
        with TemporaryDirectory() as td:
            self.exercise(Path(td), malformed_source=True)

    def test_equity_account_kind_remains_disjoint(self):
        account = "simulation:" + "a" * 32
        args = dict(executions=(), projections=(), as_of_ms=100000000,
                    marks={}, max_mark_age_ms=0)
        row = dict(trading_account_id=account, initial_deposit_usdt="1000",
                   equity_usdt="1000", version=1, updated_at_ms=0)
        self.assertFalse(compute_paper_daily_equity(row, trading_account_id=account, **args).data_available)
        row["trading_account_id"] = "paper"
        self.assertFalse(compute_simulation_daily_equity(row, trading_account_id="paper", **args).data_available)
        self.assertTrue(compute_paper_daily_equity(row, trading_account_id="paper", **args).data_available)
