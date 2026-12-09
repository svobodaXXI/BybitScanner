"""MIRROR PAPER readiness: fail-closed R0 on unprovable obligations, explicit enablement, no LIVE path."""

from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
import unittest

import mirror_retest_robot as mirror
from terminal.domain.models import OrderId, OrderSide, Symbol
from tests import test_mirror_robot_box_cycle as cycle
from tests.test_mirror_robot_box_cycle import ACCOUNT_ID, NOW

OK_GATE = {"enabled": True, "data_available": True, "latched": False, "baseline_equity_usdt": "5000",
           "current_adjusted_equity_usdt": "5000", "block_pct": "-10"}          # headroom 500 USDT


class MirrorUnknownObligationTests(unittest.TestCase):
    """The R0 path is the real runtime one (``build_runtime_policy`` -> ``read_account_facts`` -> account limit);
    only the daily gate is pinned open, so the obligations alone decide. Harness: the MIRROR cycle fixture."""

    def setUp(self):
        self.h = cycle.MirrorBoxCycleTests("test_no_campaign_means_a_plain_box_attempt")
        self.h.setUp()
        self.addCleanup(self.h.doCleanups)
        h = self.h

        def real_policy():
            real = mirror.build_runtime_policy(database_path=h.db, account_id=ACCOUNT_ID,
                                               quantity_step=lambda symbol: Decimal("0.1"),
                                               daily_marks=lambda: ({}, 5000), environ={mirror.ENV_FLAG: "1"})
            return replace(real, candles=h.candles)

        h.policy = real_policy
        gate = patch("terminal.application.robot_autopilot_shadow._daily_loss_gate", lambda *a, **k: dict(OK_GATE))
        gate.start()
        self.addCleanup(gate.stop)

    def pending_entry(self, pattern, symbol="OTHERUSDT"):
        snapshot = ({"pattern": pattern, "symbol": symbol, "timeframe": "5"} if pattern != "L-shape" else
                    {"pattern": "L-shape", "symbol": symbol, "timeframe": "5", "l_shape": {"direction": "LONG"}})
        record, _ = self.h.store.create_robot_candidate(
            candidate_id=f"pending-{pattern}", trading_account_id=ACCOUNT_ID, symbol=Symbol(symbol),
            status="APPROVED", signal_snapshot=snapshot, approved_at_ms=2_000, updated_at_ms=2_000)
        self.h.store.create_paper_limit(
            client_action_id=f"pending-{pattern}-limit", request_fingerprint=f"fp-{pattern}",
            order_id=OrderId(f"pending-{pattern}-order"), order_link_id=f"pending-{pattern}-link",
            trading_account_id=ACCOUNT_ID, symbol=Symbol(symbol), side=OrderSide.BUY, price=Decimal("1"),
            quantity=Decimal("10"), created_at_ms=2_001)
        return record

    def decide(self, candidate):
        monitor = self.h.monitor()
        return monitor._mirror_attachment(self.h.store.get_robot_candidate(candidate.candidate_id))

    def test_proven_obligations_give_r0_and_attach(self):
        self.h.add_wedge()
        source, candidate = self.h.add_box()
        decision = self.decide(candidate)
        self.assertEqual(decision["decision"], mirror.ATTACHED, decision)
        self.assertEqual(Decimal(decision["r0_usdt"]), Decimal("57.51976"))   # min(500, 0.5 x potential)

    def test_pending_wedge_entry_defers_until_account_risk_is_known(self):
        self.h.add_wedge()
        self.pending_entry("Falling Wedge")
        source, candidate = self.h.add_box()
        decision = self.decide(candidate)
        self.assertEqual((decision["decision"], decision["reason"]),
                         (mirror.DEFERRED, "r0_wait:obligation_unknown"))

    def test_pending_l_shape_entry_defers_until_account_risk_is_known(self):
        self.h.add_wedge()
        self.pending_entry("L-shape")
        source, candidate = self.h.add_box()
        decision = self.decide(candidate)
        self.assertEqual((decision["decision"], decision["reason"]),
                         (mirror.DEFERRED, "r0_wait:obligation_unknown"))

    def test_unknown_obligation_never_creates_a_plain_box_order(self):
        self.h.add_wedge()
        self.pending_entry("Falling Wedge")
        source, candidate = self.h.add_box()
        monitor = self.h.monitor()
        for _ in range(4):
            monitor.tick()
        record = self.h.store.get_robot_candidate(candidate.candidate_id)
        self.assertEqual(record.status, "APPROVED")
        self.assertNotIn("mirror", record.robot_state.get("execution") or {})
        self.assertEqual(self.h.store.load_box_order_ownership(source.candidate_id), ())
        self.assertEqual(self.h.market_submissions, [])

    def test_pending_nonbox_limit_cancellation_allows_same_candidate_to_attach(self):
        self.h.add_wedge()
        self.pending_entry("Falling Wedge")
        source, candidate = self.h.add_box()
        monitor = self.h.monitor()
        self.assertEqual(monitor.tick(), ())
        self.assertNotIn("mirror", self.h.execution(candidate))
        self.assertEqual(self.h.store.load_box_order_ownership(source.candidate_id), ())

        limit, cancelled = self.h.store.cancel_paper_limit(
            client_action_id="cancel-pending-wedge", request_fingerprint="cancel-pending-wedge",
            order_id=OrderId("pending-Falling Wedge-order"),
            trading_account_id=ACCOUNT_ID, updated_at_ms=NOW,
        )
        self.assertTrue(cancelled)
        self.assertEqual(limit.status, "cancelled")
        self.assertEqual(monitor.tick(), (candidate.candidate_id,))
        record = self.h.store.get_robot_candidate(candidate.candidate_id)
        self.assertEqual(record.status, "APPROVED")
        self.assertEqual(record.robot_state["execution"]["mirror"]["decision"], mirror.ATTACHED)
        self.assertEqual(self.h.store.load_box_order_ownership(source.candidate_id), ())

    def test_r0_retries_after_00_msk_equity_baseline_becomes_provable(self):
        self.h.add_wedge()
        source, candidate = self.h.add_box()
        gate = {**OK_GATE, "data_available": False, "latched": None,
                "baseline_equity_usdt": None, "current_adjusted_equity_usdt": None}
        with patch("terminal.application.robot_autopilot_shadow._daily_loss_gate", lambda *a, **k: dict(gate)):
            monitor = self.h.monitor()
            for _ in range(3):
                self.assertEqual(monitor.tick(), ())
            record = self.h.store.get_robot_candidate(candidate.candidate_id)
            self.assertEqual(record.status, "APPROVED")
            self.assertNotIn("mirror", record.robot_state.get("execution") or {})
            self.assertEqual(self.h.store.load_box_order_ownership(source.candidate_id), ())

            gate.update(OK_GATE)
            self.assertEqual(monitor.tick(), (candidate.candidate_id,))
            mirror_record = self.h.store.get_robot_candidate(candidate.candidate_id).robot_state["execution"]["mirror"]
            self.assertEqual(mirror_record["decision"], mirror.ATTACHED)
            self.assertEqual(Decimal(mirror_record["r0_usdt"]), Decimal("57.51976"))

    def test_known_daily_loss_latch_blocks_instead_of_waiting(self):
        self.h.add_wedge()
        source, candidate = self.h.add_box()
        gate = {**OK_GATE, "latched": True}
        with patch("terminal.application.robot_autopilot_shadow._daily_loss_gate", lambda *a, **k: dict(gate)):
            monitor = self.h.monitor()
            self.assertEqual(monitor.tick(), (candidate.candidate_id,))
        record = self.h.store.get_robot_candidate(candidate.candidate_id)
        self.assertEqual(record.status, "INVALIDATED")
        self.assertEqual(record.robot_state["execution"]["mirror"]["decision"], mirror.BLOCKED)
        self.assertEqual(record.robot_state["execution"]["mirror"]["reason"], "r0_denied:daily_loss_latched")
        self.assertEqual(self.h.store.load_box_order_ownership(source.candidate_id), ())

    def test_proven_account_headroom_exhaustion_still_blocks(self):
        self.h.add_wedge()
        source, candidate = self.h.add_box()
        gate = {**OK_GATE, "current_adjusted_equity_usdt": "4500"}
        with patch("terminal.application.robot_autopilot_shadow._daily_loss_gate", lambda *a, **k: dict(gate)):
            monitor = self.h.monitor()
            self.assertEqual(monitor.tick(), (candidate.candidate_id,))
        record = self.h.store.get_robot_candidate(candidate.candidate_id)
        self.assertEqual(record.status, "INVALIDATED")
        self.assertEqual(record.robot_state["execution"]["mirror"]["reason"],
                         "r0_denied:daily_loss_headroom_exhausted")
        self.assertEqual(self.h.store.load_box_order_ownership(source.candidate_id), ())

    def test_plain_box_with_unknown_obligations_and_no_campaign_trades_unchanged(self):
        self.pending_entry("Falling Wedge")                                   # no MIRROR Wedge on the Box symbol
        source, candidate = self.h.add_box()
        monitor = self.h.monitor()
        for _ in range(4):
            monitor.tick()
        record = self.h.store.get_robot_candidate(candidate.candidate_id)
        self.assertEqual(record.robot_state["execution"]["mirror"]["decision"], mirror.NOT_ATTACHED)
        exit1 = next(o for o in self.h.store.load_box_order_ownership(source.candidate_id)
                     if o.role == "EXIT" and o.slot == 1)
        order = self.h.store.get_paper_limit(exit1.order_id.value, ACCOUNT_ID)
        self.assertEqual((order.price, order.quantity), (Decimal("99.2"), Decimal("2")))   # full Box TAKE


class MirrorEnablementTests(unittest.TestCase):
    def test_only_the_exact_flag_enables_and_the_default_is_off(self):
        for env in ({}, {mirror.ENV_FLAG: ""}, {mirror.ENV_FLAG: "true"}, {mirror.ENV_FLAG: "1 "[:1] + "x"}):
            self.assertIsNone(mirror.build_runtime_policy(database_path="x", account_id=ACCOUNT_ID,
                                                          quantity_step=lambda s: Decimal("1"), environ=env))
        enabled_policy = mirror.build_runtime_policy(database_path="x", account_id=ACCOUNT_ID,
                                                     quantity_step=lambda s: Decimal("1"),
                                                     environ={mirror.ENV_FLAG: "1"})
        self.assertIsNotNone(enabled_policy)
        self.assertTrue(enabled_policy.candles._strict_availability)

    def test_runtime_reads_the_flag_from_its_own_environment(self):
        source = (Path(__file__).resolve().parents[1] / "terminal" / "runtime" / "paper_runtime.py").read_text(
            encoding="utf-8")
        call = source[source.index("mirror_policy=build_mirror_robot_policy("):]
        call = call[:call.index("),") + 2]
        self.assertNotIn("environ", call)                                     # os.environ at construction, no override
        self.assertIn("account_id=self._paper_account_id", call)

    def test_launcher_keeps_the_flag_but_forces_every_live_gate_off(self):
        from tools.runtime_intent import paper_safe_backend_env
        child = paper_safe_backend_env({mirror.ENV_FLAG: "1", "LIVE_MARKET_MUTATIONS_ENABLED": "true",
                                        "LIVE_MAINNET_AUTHORIZED": "true"})
        self.assertEqual(child[mirror.ENV_FLAG], "1")
        self.assertEqual(child["LIVE_MARKET_MUTATIONS_ENABLED"], "false")
        self.assertEqual(child["LIVE_MAINNET_AUTHORIZED"], "false")

    def test_mirror_has_no_live_execution_path(self):
        root = Path(__file__).resolve().parents[1]
        for name in ("mirror_retest_robot.py", "mirror_retest_live_sources.py"):
            text = (root / name).read_text(encoding="utf-8")
            for forbidden in ("live_execution", "live_market", "LiveMarket", "live_limit", "bybit_v5_mutation",
                              "OPERATOR_TOKEN", "/v5/order", "set_trading_stop", "LIVE_"):
                self.assertNotIn(forbidden, text, f"{name}: {forbidden}")

    def test_box_owned_orders_are_paper_only_by_construction(self):
        from terminal.domain.models import TradingAccountId
        harness = cycle.MirrorBoxCycleTests("test_no_campaign_means_a_plain_box_attempt")
        harness.setUp()
        try:
            source, _ = harness.add_box()
            with self.assertRaises(ValueError):
                harness.store.create_box_owned_paper_limit(
                    source.candidate_id, role="EXIT", slot=1, client_action_id="x", request_fingerprint="y",
                    order_id=OrderId("z"), order_link_id="z", trading_account_id=TradingAccountId("bybit-live"),
                    symbol=source.symbol, side=OrderSide.SELL, price=Decimal("1"), quantity=Decimal("1"),
                    created_at_ms=NOW)
        finally:
            harness.doCleanups()


# The existing MIRROR PAPER CI runs this module. Use the production matching
# and admission lookup paths, with a recording (non-trading) persistence sink.
class MirrorLiquidityObservationTests(unittest.TestCase):
    def fixture(self, direction="LONG"):
        from terminal.domain.models import Price, Quantity, TradingAccountId
        from terminal.market_data.models import BookHealth, NormalizedOrderBook, PriceLevel
        from terminal.persistence.sqlite_store import PaperLimitOrderRecord, RobotCandidateRecord

        d = Decimal
        account, symbol, oid = TradingAccountId("paper"), Symbol("TESTUSDT"), OrderId("order")
        side = OrderSide.BUY if direction == "LONG" else OrderSide.SELL
        plan = dict(mode="STANDALONE", decision="ATTACHED", campaign_direction=direction,
                    entry_price="100", stop_price="99" if direction == "LONG" else "101",
                    decided_at_ms=1000)
        candidate = RobotCandidateRecord(
            candidate_id="candidate", trading_account_id=account, symbol=symbol,
            status="APPROVED", signal_snapshot={"pattern": "MIRROR"},
            snapshot_sha256="a" * 64,
            robot_state={"phase": "RETEST_DETECTED", "execution": {
                "mirror": plan, "limit_order_id": oid.value, "entry_admission_version": 3}},
            state_revision=3, approved_at_ms=900, updated_at_ms=1000)
        order = PaperLimitOrderRecord(
            order_id=oid, order_link_id="link", trading_account_id=account, symbol=symbol,
            side=side, price=d("100"), quantity=d("2"), filled_quantity=d("0"),
            time_in_force="GTC", status="open", created_at_ms=1000, updated_at_ms=1000)
        def level(price):
            return PriceLevel(Price(d(price)), Quantity(d("1")))
        # Both books really match the LIMIT, partially, while the reverse
        # best quote sits exactly on the planned STOP.
        book = NormalizedOrderBook(
            symbol=symbol, bids=(level("99" if direction == "LONG" else "100"),),
            asks=(level("100" if direction == "LONG" else "101"),),
            health=BookHealth.READY, received_at_ms=1100, available_depth=1,
            source_generation=1, source_sequence=2, source_update_id=3,
            source_event_at_ms=1090, source_matching_engine_cts_ms=1080)
        return candidate, order, book

    def executor(self, events):
        from types import SimpleNamespace
        from terminal.paper.executor import PaperLimitExecutor
        from terminal.persistence.sqlite_store import ExecutionApplyResult

        def apply(event, **kwargs):
            events.append(event)
            return ExecutionApplyResult.APPLIED
        return PaperLimitExecutor(execution_engine=SimpleNamespace(apply_paper_limit_execution=apply),
                                  clock_ms=lambda: 1200)

    def test_liquidity_stop_equality_crosses_both_directions(self):
        from terminal.application.mirror_liquidity_observer import first_fill_receipt

        for direction in ("LONG", "SHORT"):
            with self.subTest(direction=direction):
                candidate, order, book = self.fixture(direction)
                events = []
                result = self.executor(events).execute(order=order, book=book, match_event_id="event")
                self.assertEqual(len(events), 1)
                receipt = first_fill_receipt(candidate, order, book, result, "event")
                self.assertEqual(receipt["classification"], "CROSS")
                self.assertEqual(receipt["exec_id"], events[0].exec_id.value)
                self.assertEqual(receipt["matched_qty"], "1")
                self.assertEqual(receipt["receipt_age_ms"], 100)

    def test_liquidity_room_unknown_and_unlinked_are_distinct(self):
        from terminal.application.mirror_liquidity_observer import first_fill_receipt
        from terminal.domain.models import Price

        c, o, b = self.fixture()
        b = replace(b, bids=(replace(b.bids[0], price=Price(Decimal("99.1"))),))
        r = self.executor([]).execute(order=o, book=b, match_event_id="event")
        self.assertEqual(first_fill_receipt(c, o, b, r, "event")["classification"], "ROOM")
        for unknown in (replace(b, source_generation=None), replace(b, received_at_ms=100)):
            self.assertEqual(first_fill_receipt(c, o, unknown, r, "event")["classification"], "UNKNOWN")
        self.assertIsNone(first_fill_receipt(c, replace(o, filled_quantity=Decimal("1")), b, r, "event"))
        self.assertIsNone(first_fill_receipt(replace(c, signal_snapshot={"pattern": "IKIGAI_BOX"}), o, b, r, "event"))
        c.robot_state["execution"]["limit_order_id"] = "other"
        self.assertIsNone(first_fill_receipt(c, o, b, r, "event"))

    def test_liquidity_owner_match_unchanged_on_disabled_enabled_full_or_failed_queue(self):
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace as NS
        import json
        from terminal.domain.models import Price
        from tests.test_robot_paper_acceptance import _instrument

        from terminal.runtime import paper_runtime

        baseline = None
        for enabled, failure in ((False, None), (True, None), (True, "full"), (True, "raise")):
            with self.subTest(enabled=enabled, failure=failure), TemporaryDirectory() as tmp:
                c, o, b = self.fixture()
                # This test measures diagnostic isolation on an eligible ROOM
                # match; separate tests assert CROSS and UNKNOWN never execute.
                b = replace(b, bids=(replace(b.bids[0], price=Price(Decimal("99.1"))),))
                events, writes = [], []

                def submit(write):
                    if failure == "raise":
                        raise RuntimeError("diagnostics unavailable")
                    if failure == "full":
                        return False
                    writes.append(write)
                    return True

                store = NS(
                    load_active_paper_limits=lambda *args: (o,),
                    robot_symbol_quarantine_candidate_ids=lambda *args: (),
                    load_active_robot_entry_orders=lambda *args: {o.order_id.value: (c.candidate_id, 3)},
                    load_active_robot_candidates_for_symbol=lambda *args: (c,),
                    get_position_projection=lambda *args: None,
                    get_robot_runtime_state=lambda *args: NS(mode="ROBOT_RUNNING", recovery_status="READY", version=3),
                )
                rt = NS(_account_id=o.trading_account_id, _paper_account_id=o.trading_account_id,
                        _mirror_liquidity_observation=enabled, _robot_incident_dir=Path(tmp),
                        store=store, _limit_executor=self.executor(events),
                        _instrument_provider=lambda symbol: _instrument(symbol),
                        _mirror_liquidity_diagnostic_submit=submit)
                cls = paper_runtime.PaperRuntime
                rt._robot_linked_entry_limits = lambda *a, **kw: cls._robot_linked_entry_limits(rt, *a, **kw)
                rt._robot_entry_limit_ids_fenced_by_admission = lambda *a, **kw: cls._robot_entry_limit_ids_fenced_by_admission(rt, *a, **kw)
                rt._observe_mirror_first_fill = lambda *a: cls._observe_mirror_first_fill(rt, *a)

                # Mock only the frozen terms parser for this deliberately minimal
                # receipt fixture. The full MIRROR lifecycle uses actual terms.
                with patch("terminal.runtime.paper_runtime.time.time", return_value=1.2), \
                     patch("terminal.application.mirror_liquidity_observer.robot_l_shape.frozen_terms",
                           return_value=NS(direction="LONG", stop=Decimal("99.1"))):
                    self.assertEqual(cls._match_limits_only(rt, o.symbol, b, "event"), 1)
                self.assertEqual(len(events), 1)
                if baseline is None:
                    baseline = events[0]
                self.assertEqual(events[0], baseline)
                self.assertEqual(len(writes), int(enabled and failure is None))
                self.assertEqual(list(Path(tmp).iterdir()), [])
                if writes:
                    writes[0]()
                    files = list((Path(tmp) / "liquidity_shield").glob("*.json"))
                    self.assertEqual(len(files), 1)
                    facts = json.loads(files[0].read_text(encoding="utf-8"))["facts"]
                    self.assertEqual(facts["exec_id"], baseline.exec_id.value)
                    self.assertEqual(facts["classification"], "ROOM")


    def test_prefill_wait_scope_and_ambiguous_box_entry(self):
        from types import SimpleNamespace as NS
        from terminal.runtime import paper_runtime as pr
        from terminal.domain.models import Price
        from tests.test_robot_paper_acceptance import _instrument

        for direction in ("LONG", "SHORT"):
            c, o, crossed = self.fixture(direction)
            stop = Decimal("99.1" if direction == "LONG" else "100.9")
            room = (replace(crossed, bids=(replace(crossed.bids[0], price=Price(Decimal("99.1"))),))
                    if direction == "LONG" else
                    replace(crossed, asks=(replace(crossed.asks[0], price=Price(Decimal("100.9"))),)))
            for case, book, quantity, pattern, duplicate, expected in (
                ("cross", crossed, "0", "MIRROR", False, 0),
                ("unknown", replace(room, source_sequence=None), "0", "MIRROR", False, 0),
                ("room", room, "0", "MIRROR", False, 1),
                ("mode_missing", room, "0", "MIRROR", False, 0),
                ("mode_unknown", room, "0", "MIRROR", False, 0),
                ("mode_malformed", room, "0", "MIRROR", False, 0),
                ("partial", crossed, "1", "MIRROR", False, 1),
                ("other", crossed, "0", "Falling Wedge", False, 1),
                ("ambiguous_box", room, "0", "MIRROR", True, 0),
            ):
                with self.subTest(direction=direction, case=case):
                    candidate = replace(c, signal_snapshot={"pattern": pattern})
                    if case.startswith("mode_"):
                        execution = dict(candidate.robot_state["execution"])
                        plan = dict(execution["mirror"])
                        if case == "mode_missing":
                            plan.pop("mode")
                        else:
                            plan["mode"] = ("UNRECOGNIZED" if case == "mode_unknown"
                                            else {"mode": "STANDALONE"})
                        execution["mirror"] = plan
                        candidate = replace(candidate, robot_state={
                            **candidate.robot_state, "execution": execution,
                        })
                    order = replace(o, filled_quantity=Decimal(quantity),
                                    status="open" if quantity == "0" else "partially_filled")
                    box = replace(c, candidate_id="box", signal_snapshot={"pattern": "IKIGAI_BOX"},
                                  robot_state={"phase": "BOX_ENTRY_READY", "execution": {
                                      "entry_admission_version": 3, "limit_order_ids": [o.order_id.value]}})
                    events, writes = [], []
                    store = NS(
                        load_active_paper_limits=lambda *args: (order,),
                        robot_symbol_quarantine_candidate_ids=lambda *args: (),
                        load_active_robot_entry_orders=lambda *args: {o.order_id.value: (c.candidate_id, 3)},
                        load_active_robot_candidates_for_symbol=lambda *args: (candidate, box) if duplicate else (candidate,),
                        get_position_projection=lambda *args: None,
                        get_robot_runtime_state=lambda *args: NS(mode="ROBOT_RUNNING", recovery_status="READY", version=3),
                    )
                    rt = NS(_account_id=o.trading_account_id, _paper_account_id=o.trading_account_id,
                            _mirror_liquidity_observation=False, _robot_incident_dir=Path("/unused"),
                            store=store, _limit_executor=self.executor(events),
                            _instrument_provider=lambda symbol: _instrument(symbol),
                            _mirror_liquidity_diagnostic_submit=lambda write: writes.append(write))
                    cls = pr.PaperRuntime
                    rt._robot_linked_entry_limits = lambda *a, **kw: cls._robot_linked_entry_limits(rt, *a, **kw)
                    rt._robot_entry_limit_ids_fenced_by_admission = lambda *a, **kw: cls._robot_entry_limit_ids_fenced_by_admission(rt, *a, **kw)
                    rt._observe_mirror_prefill_wait = lambda *a: cls._observe_mirror_prefill_wait(rt, *a)
                    with patch("terminal.runtime.paper_runtime.time.time", return_value=1.2), \
                         patch("terminal.application.mirror_liquidity_observer.robot_l_shape.frozen_terms",
                               return_value=NS(direction=direction, stop=stop)):
                        self.assertEqual(cls._match_limits_only(rt, o.symbol, book, "event"), expected)
                        self.assertEqual(len(events), expected)
                        if not expected:
                            self.assertEqual(cls._match_limits_only(rt, o.symbol, book, "event2"), 0)
                            self.assertEqual(len(writes), 1)
                        else:
                            self.assertFalse(writes)

    def test_saturated_research_writer_preserves_protection_diagnostic_capacity(self):
        from threading import Event
        from types import SimpleNamespace as NS
        from terminal.runtime import paper_runtime as pr

        # Use the actual default dispatch path and real bounded writers,
        # but never touch runtime globals outside the patch or write files.
        research = pr._BestEffortDiagnosticsWriter(limit=1)
        protection = pr._BestEffortDiagnosticsWriter(limit=1)
        entered, release, protected, written = Event(), Event(), Event(), Event()
        receipts = []
        self.addCleanup(release.set)

        def block_research():
            entered.set()
            release.wait(10)

        def record(**kwargs):
            receipts.append(kwargs)
            written.set()
            return True

        c, o, b = self.fixture()
        r = self.executor([]).execute(order=o, book=b, match_event_id="event")
        rt = NS(_robot_incident_dir=Path("/unused"))
        with patch.object(pr, "_MIRROR_LIQUIDITY_RESEARCH_WRITER", research), \
             patch.object(pr, "_DIAGNOSTICS_WRITER", protection), \
             patch.object(pr, "record_robot_incident", record):
            try:
                self.assertTrue(research.submit(block_research))
                self.assertTrue(entered.wait(2))
                # First receipt occupies the sole research slot; the next
                # drops. A protection diagnostic must still be admitted and
                # executed while the research consumer is blocked.
                pr.PaperRuntime._observe_mirror_first_fill(rt, c, o, b, r, "event")
                self.assertEqual(research._queue.qsize(), 1)
                pr.PaperRuntime._observe_mirror_first_fill(rt, c, o, b, r, "event")
                self.assertEqual(research.dropped, 1)
                self.assertEqual(receipts, [])
                self.assertIsNone(protection._thread)
                self.assertTrue(protection.submit(protected.set))
                self.assertTrue(protected.wait(2))
                self.assertEqual(protection.dropped, 0)
            finally:
                release.set()
            self.assertTrue(written.wait(2))
            self.assertEqual(len(receipts), 1)
            self.assertEqual(receipts[0]["facts"]["exec_id"], r.exec_id.value)


if __name__ == "__main__":
    unittest.main()
