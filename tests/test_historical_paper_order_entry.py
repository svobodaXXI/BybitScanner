"""PAPER/SIMULATION limit entry parity through the actual shared durable path."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from uuid import UUID

from terminal.api.models import (
    ClientActionId, CommandResultStatus, LimitCommandRequest, TimeInForce,
    VolumeRequest, VolumeUnit,
)
from terminal.application.command_identity import CommandIdentityFactory
from terminal.application.paper_context import PaperCommandContextProvider
from terminal.application.paper_order_entry import create_account_limit
from terminal.application.pretrade_guard import MutationGate, PreTradeGuard
from terminal.domain.models import Category, OrderSide, Symbol, TradingAccountId
from terminal.exchange.events import InstrumentSnapshot
from terminal.persistence.sqlite_store import DuplicateIdentity, PersistenceError, SQLiteStore


D = Decimal


def instrument():
    return InstrumentSnapshot(
        category=Category.LINEAR, symbol="BTCUSDT", contract_type="LinearPerpetual",
        status="Trading", base_coin="BTC", quote_coin="USDT", settle_coin="USDT",
        min_price=D("1"), max_price=D("1000000"), tick_size=D("0.1"),
        min_order_quantity=D("0.001"), max_order_quantity=D("10"),
        max_market_order_quantity=D("5"), quantity_step=D("0.001"),
        min_notional_value=D("5"),
    )


def guard(enabled=True):
    return PreTradeGuard(
        gate=MutationGate(enabled),
        identity_factory=CommandIdentityFactory(lambda: UUID(int=1)),
    )


class SharedPaperOrderEntryTests(unittest.TestCase):
    def exercise(self, name, side, volume):
        account = TradingAccountId(name)
        with tempfile.TemporaryDirectory() as temp:
            store = SQLiteStore.open(
                Path(temp) / "paper.sqlite3", allow_simulation_box_accounts=name.startswith("simulation:"),
            )
            try:
                store.initialize_paper_account(account, D("5000"), updated_at_ms=1)
                store.initialize_robot_runtime_state(account, updated_at_ms=1)
                ctx = PaperCommandContextProvider(store, account, instrument())
                request = LimitCommandRequest(
                    ClientActionId("shared-entry"), "BTCUSDT", side, volume,
                    D("64250"), D("64250"), TimeInForce.GTC,
                )
                def create(req=request, *, enabled=True):
                    return create_account_limit(
                        store=store, guard=guard(enabled), account_id=account,
                        paper_account_id=account, request=req, context_provider=ctx,
                        robot_entry=True, admission_transaction=True, created_at_ms=1234,
                    )
                self.assertEqual(ctx.context_for("btcusdt").one_wv_usdt, D("250"))
                with self.assertRaises(PersistenceError):
                    create()
                self.assertEqual(store.load_active_paper_limits_for_account(account), ())
                with store.robot_admission_transaction():
                    blocked = create(enabled=False)
                    self.assertIs(blocked.status, CommandResultStatus.BLOCKED)
                    self.assertEqual(store.get_paper_state_revision(account, Symbol("BTCUSDT")), 0)
                    entered = create()
                    duplicate = create()
                    self.assertEqual(entered.status, CommandResultStatus.COMPLETED)
                    self.assertEqual(entered.reason_code, "created")
                    self.assertEqual(entered.order_id, duplicate.order_id)
                    self.assertEqual(duplicate.reason_code, "duplicate_action")
                with self.assertRaises(DuplicateIdentity):
                    with store.robot_admission_transaction():
                        create(replace(request, side=OrderSide.SELL if side is OrderSide.BUY else OrderSide.BUY))
                durable = store.get_robot_paper_limit_by_create_action(
                    account, Symbol("BTCUSDT"), "shared-entry")
                self.assertIsNotNone(durable)
                self.assertEqual(durable.trading_account_id, account)
                self.assertEqual(store.get_paper_state_revision(account, Symbol("BTCUSDT")), 1)
                self.assertEqual(store.load_active_robot_entry_orders(account),
                                 {entered.order_id: (Symbol("BTCUSDT"), 1)})
                return replace(durable, trading_account_id=TradingAccountId("comparison"))
            finally:
                store.close()

    def test_paper_and_simulation_have_equal_durable_entry_and_replay(self):
        for side in (OrderSide.BUY, OrderSide.SELL):
            for volume in (VolumeRequest(VolumeUnit.USDT, D("321")),
                           VolumeRequest(VolumeUnit.WORKING_VOLUME, D("1"))):
                with self.subTest(side=side, volume=volume):
                    paper = self.exercise("paper", side, volume)
                    simulation = self.exercise("simulation:parity", side, volume)
                    self.assertEqual(paper, simulation)
                    self.assertEqual(paper.quantity, D("0.004") if volume.unit == VolumeUnit.USDT else D("0.003"))
                    self.assertEqual(paper.price, D("64250"))
                    self.assertEqual(paper.created_at_ms, 1234)

    def test_shared_fill_arithmetic_preserves_partial_close_and_flip(self):
        from terminal.application.fill_math import _average_after_fill, _realized_pnl
        self.assertEqual(_average_after_fill(D("3"), D("100"), D("-1"), D("110"), D("2")), D("100"))
        self.assertEqual(_realized_pnl(D("3"), D("100"), D("-1"), D("110")), D("10"))
        self.assertEqual(_average_after_fill(D("3"), D("100"), D("-4"), D("110"), D("-1")), D("110"))
        self.assertEqual(_realized_pnl(D("3"), D("100"), D("-4"), D("110")), D("30"))
        self.assertEqual(_realized_pnl(D("-3"), D("100"), D("1"), D("90")), D("10"))
        self.assertIsNone(_average_after_fill(D("3"), D("100"), D("-3"), D("110"), D("0")))

    def test_risk_loss_math_preserves_fail_closed_stop(self):
        from terminal.application.account_risk_facts import position_worst_case_loss_usdt as loss
        inputs = dict(direction="LONG", quantity="2", entry_price="100", stop_price="90", fee_rate="0.001")
        self.assertEqual(loss(**inputs), D("20.38"))
        self.assertIsNone(loss(**dict(inputs, stop_price="110")))
        self.assertIsNone(loss(**dict(inputs, quantity=True)))

    def test_import_requires_no_composition_root_or_concrete_adapter(self):
        code = """
import sys
from terminal.application.paper_order_entry import create_account_limit
from terminal.application.paper_context import PaperCommandContextProvider
from terminal.application.paper_account_risk import read_account_facts, read_account_commitments
from terminal.application.paper_daily_equity import paper_daily_equity_facts_in_transaction
assert callable(read_account_facts) and callable(read_account_commitments)
assert callable(paper_daily_equity_facts_in_transaction)
assert callable(create_account_limit)
assert callable(PaperCommandContextProvider)
assert not any(n == 'terminal.runtime' or n.startswith('terminal.runtime.') or
               n.startswith('terminal.exchange.bybit_') or n == 'terminal.persistence.credential_store'
               for n in sys.modules)
"""
        result = subprocess.run(
            [sys.executable, "-S", "-B", "-c", code],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))


if __name__ == "__main__":
    unittest.main()
