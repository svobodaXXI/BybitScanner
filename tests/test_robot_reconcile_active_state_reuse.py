"""Reconcile must reuse the active-candidate projection instead of
re-reading it per covered symbol.

The per-symbol ownership check inside ``robot_reconcile`` used to call
``active_robot_owner_candidate_ids`` for every covered symbol, and that
helper re-read and re-parsed the whole APPROVED/OPEN candidate set each
time. With broad Robot coverage the owner thread stayed busy behind queued
STOP/TAKE events long enough to overflow the bounded protection ingress
during continuity-fence recovery. The projection is now loaded once per
reconcile pass and reused; ownership semantics are unchanged.
"""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from terminal.application.robot_admission import active_robot_owner_candidate_ids
from terminal.api.models import (
    ClientActionId, LimitCommandRequest, PaperStopMutationRequest,
    VolumeRequest, VolumeUnit, TimeInForce,
)
from terminal.domain.models import (
    Category, OrderSide, PositionKey, Symbol, TradingAccountId,
)
from terminal.runtime.closed_candle_cache import CachedClosedCandleProvider
from terminal.runtime.paper_http_server import SerializedPaperRuntime
from terminal.runtime.paper_runtime import RobotPaperActionExecutor
from tests.test_robot_breakout_monitor import T0_MS
from tests.test_terminal_paper_runtime import (
    StaticBookProvider, _runtime as make_paper_runtime,
)

SYMBOLS = [f"R{i:02d}USDT" for i in range(6)]
CANDLE = {"time_ms": T0_MS + 60_000, "high": 100.0, "low": 99.0, "close": 100.0}
NOTIONAL = Decimal("300")


def _build(path: Path):
    runtime = make_paper_runtime(path)
    runtime.book_provider = StaticBookProvider()
    runtime._streamed_book = lambda symbol: StaticBookProvider().get_book(symbol)
    runtime._robot_command_dispatcher = lambda operation: operation(runtime)
    executor = RobotPaperActionExecutor(runtime)
    account = TradingAccountId("paper")
    for symbol in SYMBOLS:
        runtime._create_limit(LimitCommandRequest(
            ClientActionId(f"lim-{symbol}"), symbol, OrderSide.BUY,
            VolumeRequest(VolumeUnit.USDT, NOTIONAL),
            Decimal("64250.5"), Decimal("64250.5"), TimeInForce.GTC,
        ), runtime._robot_context)
        assert runtime.robot_match_symbol(symbol) == 1, symbol
        executor.create_stop(PaperStopMutationRequest(
            ClientActionId(f"stop-{symbol}"), symbol, Decimal("64000")))
        executor.create_take(PaperStopMutationRequest(
            ClientActionId(f"take-{symbol}"), symbol, Decimal("64600")))
        runtime.store.create_robot_candidate(
            candidate_id=f"candidate-{symbol}", trading_account_id=account,
            symbol=Symbol(symbol), status="APPROVED",
            signal_snapshot={"symbol": symbol, "pattern": "Falling Wedge"},
            approved_at_ms=1000, updated_at_ms=1000,
        )
        entry_projection = runtime.store.get_position_projection(
            PositionKey(account, Category.LINEAR, Symbol(symbol), 0))
        runtime.store.create_robot_trade(
            trade_id=f"trade-{symbol}", trading_account_id=account,
            candidate_id=f"candidate-{symbol}", symbol=Symbol(symbol),
            direction="LONG", pattern="Falling Wedge", source_timeframe="1",
            signal_time_ms=900, entry_time_ms=1500, entry_path="LIMIT",
            actual_wv=Decimal("0.8"), average_entry=Decimal("64250.5"),
            stop_price=Decimal("64000"), take_price=Decimal("64600"),
            entry_quantity=entry_projection.quantity.value,
            entry_position_version=entry_projection.version,
            created_at_ms=1500,
        )
        runtime.store.save_robot_candidate_state(
            f"candidate-{symbol}", status="OPEN", robot_state={"phase": "OPEN"},
            expected_revision=0, updated_at_ms=1501,
        )
    runtime.store.update_robot_runtime_state(
        account, mode="ROBOT_RUNNING",
        recovery_status="RECONCILIATION_REQUIRED", reason=None,
        expected_version=runtime.store.get_robot_runtime_state(account).version,
        updated_at_ms=int(time.time() * 1000),
    )
    return runtime


class ReconcileActiveStateReuseTests(unittest.TestCase):
    def test_reconcile_reads_active_states_once_not_per_symbol(self):
        with tempfile.TemporaryDirectory() as temp, patch(
            "terminal.application.robot_portfolio.CAP_RO", 500,
        ):
            owner = SerializedPaperRuntime(
                lambda: _build(Path(temp) / "paper.sqlite3"),
            )
            try:
                owner.warm_robot_closed_candles()

                def install_counter(runtime):
                    store = runtime.store
                    original = store.load_active_robot_candidate_states
                    counter = {"loads": 0}

                    def counted(*args, **kwargs):
                        counter["loads"] += 1
                        return original(*args, **kwargs)

                    store.load_active_robot_candidate_states = counted
                    return counter

                counter = owner.call(install_counter)
                result = owner.call(
                    lambda runtime: runtime.robot_reconcile(), timeout=120,
                )
                self.assertTrue(result.success, result.reason)
                self.assertEqual(result.recovery_status, "PAUSED")
                # One projection read for the reconcile pass itself (plus the
                # orphan scan and the pending-entry sync). A per-symbol read
                # would add len(SYMBOLS) more parses per pass.
                self.assertLessEqual(counter["loads"], 4)
            finally:
                owner.close()

    def test_duplicate_owner_on_one_symbol_still_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp, patch(
            "terminal.application.robot_portfolio.CAP_RO", 500,
        ):
            owner = SerializedPaperRuntime(
                lambda: _build(Path(temp) / "paper.sqlite3"),
            )
            try:
                owner.warm_robot_closed_candles()

                def add_second_owner(runtime):
                    runtime.store.create_robot_candidate(
                        candidate_id="candidate-duplicate",
                        trading_account_id=TradingAccountId("paper"),
                        symbol=Symbol(SYMBOLS[0]), status="APPROVED",
                        signal_snapshot={
                            "symbol": SYMBOLS[0], "pattern": "Rising Wedge",
                        },
                        approved_at_ms=1000, updated_at_ms=1000,
                    )
                    runtime.store.create_robot_trade(
                        trade_id="trade-duplicate",
                        trading_account_id=TradingAccountId("paper"),
                        candidate_id="candidate-duplicate",
                        symbol=Symbol(SYMBOLS[0]), direction="LONG",
                        pattern="Rising Wedge", source_timeframe="1",
                        signal_time_ms=900, entry_time_ms=1500, entry_path="LIMIT",
                        actual_wv=Decimal("0.8"), average_entry=Decimal("64250.5"),
                        stop_price=Decimal("64000"), take_price=Decimal("64600"),
                        entry_quantity=Decimal("0.004"),
                        entry_position_version=1, created_at_ms=1500,
                    )

                owner.call(add_second_owner)
                result = owner.call(
                    lambda runtime: runtime.robot_reconcile(), timeout=120,
                )
                self.assertFalse(result.success)
                self.assertEqual(result.recovery_status, "RECONCILIATION_REQUIRED")
                self.assertIn(
                    "DUPLICATE_ROBOT_OWNER",
                    result.reason or "",
                )
            finally:
                owner.close()


class OwnerPredicateSemanticsTests(unittest.TestCase):
    """records= must not change ownership semantics: OPEN is an owner,
    APPROVED with filled own entry LIMIT is an owner, APPROVED without any
    fill evidence is not."""

    def _runtime_with_three_candidates(self, temp: str):
        owner = SerializedPaperRuntime(
            lambda: _build(Path(temp) / "paper.sqlite3"),
        )
        return owner

    def test_records_path_matches_store_path_for_all_lifecycles(self):
        with tempfile.TemporaryDirectory() as temp, patch(
            "terminal.application.robot_portfolio.CAP_RO", 500,
        ):
            owner = self._runtime_with_three_candidates(temp)
            try:
                def seed_and_compare(runtime):
                    store = runtime.store
                    account = TradingAccountId("paper")
                    # OPEN candidate on its own symbol.
                    store.create_robot_candidate(
                        candidate_id="sem-open",
                        trading_account_id=account, symbol=Symbol("SEM1USDT"),
                        status="APPROVED",
                        signal_snapshot={"symbol": "SEM1USDT", "pattern": "Rising Wedge"},
                        approved_at_ms=1000, updated_at_ms=1000,
                    )
                    store.create_robot_trade(
                        trade_id="sem-open-trade", trading_account_id=account,
                        candidate_id="sem-open", symbol=Symbol("SEM1USDT"),
                        direction="LONG", pattern="Rising Wedge",
                        source_timeframe="1", signal_time_ms=900,
                        entry_time_ms=1500, entry_path="LIMIT",
                        actual_wv=Decimal("0.8"), average_entry=Decimal("1"),
                        stop_price=Decimal("0.9"), take_price=Decimal("1.1"),
                        entry_quantity=Decimal("1"), entry_position_version=1,
                        created_at_ms=1500,
                    )
                    # APPROVED candidate whose own entry LIMIT is filled.
                    store.create_robot_candidate(
                        candidate_id="sem-partial",
                        trading_account_id=account, symbol=Symbol("SEM2USDT"),
                        status="APPROVED",
                        signal_snapshot={"symbol": "SEM2USDT", "pattern": "Rising Wedge"},
                        approved_at_ms=1000, updated_at_ms=1000,
                    )
                    runtime._create_limit(LimitCommandRequest(
                        ClientActionId("sem-partial-action"), "SEM2USDT",
                        OrderSide.BUY,
                        VolumeRequest(VolumeUnit.USDT, Decimal("300")),
                        Decimal("64250.5"), Decimal("64250.5"), TimeInForce.GTC,
                    ), runtime._robot_context)
                    assert runtime.robot_match_symbol("SEM2USDT") == 1
                    executions = store.load_executions_for_symbol(
                        account, Symbol("SEM2USDT"),
                    )
                    assert len(executions) == 1
                    filled = store.get_paper_limit(
                        executions[0].order_id.value, account,
                    )
                    assert filled is not None and filled.filled_quantity > 0
                    current = store.get_robot_candidate("sem-partial")
                    store.save_robot_candidate_state(
                        "sem-partial", status="APPROVED",
                        robot_state={
                            "phase": "RETEST_DETECTED",
                            "execution": {
                                "limit_order_id": filled.order_id.value,
                            },
                        },
                        expected_revision=current.state_revision,
                        updated_at_ms=1500,
                    )
                    # APPROVED candidate with no execution evidence at all.
                    store.create_robot_candidate(
                        candidate_id="sem-unfilled",
                        trading_account_id=account, symbol=Symbol("SEM3USDT"),
                        status="APPROVED",
                        signal_snapshot={"symbol": "SEM3USDT", "pattern": "Rising Wedge"},
                        approved_at_ms=1000, updated_at_ms=1000,
                    )
                    records = store.load_active_robot_candidate_states(account)

                    def owners(symbol, *, use_records):
                        kwargs = {"records": records} if use_records else {}
                        return active_robot_owner_candidate_ids(
                            store, account, Symbol(symbol), **kwargs,
                        )

                    compared = {}
                    for symbol in (
                        "SEM1USDT", "SEM2USDT", "SEM3USDT", SYMBOLS[0],
                    ):
                        compared[symbol] = (
                            owners(symbol, use_records=False),
                            owners(symbol, use_records=True),
                        )
                    return compared

                compared = owner.call(seed_and_compare)
                for symbol, (via_store, via_records) in compared.items():
                    self.assertEqual(via_records, via_store, symbol)
                self.assertEqual(compared["SEM1USDT"][0], ("sem-open",))
                self.assertEqual(compared["SEM2USDT"][0], ("sem-partial",))
                self.assertEqual(compared["SEM3USDT"][0], ())
                self.assertEqual(
                    compared[SYMBOLS[0]][0], (f"candidate-{SYMBOLS[0]}",),
                )
            finally:
                owner.close()


if __name__ == "__main__":
    unittest.main()
