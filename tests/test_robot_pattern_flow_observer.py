"""Passive same-candidate pattern flow observer: zero new Scanner/Robot actions."""
import json
import os
import tempfile
import unittest
from dataclasses import make_dataclass
from pathlib import Path
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from robot_entry_flow_evidence import (
    ExistingPatternEntryScope, existing_pattern_entry_scope,
    match_existing_pattern_flow,
)
from terminal.market_data.pattern_flow_observer import (
    PatternFlowObserver, pattern_flow_enabled, PATTERN_FLOW_PAPER_OPT_IN,
    impulse_early_paper_enabled, IMPULSE_EARLY_PAPER_OPT_IN,
    source_coverage_audit,
)
from tests.test_robot_pattern_flow_source import PatternFlowSourceTests


class _REST:
    verify = True

    def __init__(self, recent, previous, current):
        self.recent, self.previous, self.current = recent, previous, current
        self.requests = []

    def get(self, url, *, params, timeout, allow_redirects):
        self.requests.append((url, params))
        if url.endswith("/recent-trade"):
            response = self.recent
        elif params["start"] == PatternFlowSourceTests.CLOSE - 120_000:
            response = self.previous
        else:
            response = self.current
        return SimpleNamespace(
            status_code=200,
            raise_for_status=lambda: None,
            json=lambda: response,
        )

    def close(self):
        pass


class _Context:
    symbol = "BTCUSDT"
    generation = 0  # Hub context field is NOT the publicTrade observation generation
    trades_subscription_state = "SUBSCRIBED"
    trade_bootstrap_complete = True

    def __init__(self, observed):
        self.impulse_observation = SimpleNamespace(snapshot=lambda: observed)


def _candidate(direction="LONG", phase="RETEST_DETECTED"):
    return SimpleNamespace(
        candidate_id="pattern-1",
        state_revision=4,
        symbol=SimpleNamespace(value="BTCUSDT"),
        status="APPROVED",
        signal_snapshot={"pattern": "Falling Wedge"},
        robot_state={"direction": direction, "phase": phase},
    )


class ObserverTests(unittest.TestCase):
    def test_head_shoulders_native_one_neck_crossing(self):
        from fractions import Fraction
        from copy import deepcopy
        from geometry.head_shoulders import (
            build_head_shoulders_source, find_head_shoulders,
        )
        from tests.test_geometry_head_shoulders import synthetic
        from terminal.market_data import passive_box_replay as replay

        for direction in ("LONG", "SHORT"):
            for slope in (-.3, 0, .3):
                with self.subTest(direction=direction, slope=slope):
                    frame, _ = synthetic(direction, slope)
                    frame["time"] = [(1000+i)*300000 for i in range(len(frame))]
                    start = int(frame.iloc[53]["time"]) + 300000
                    end = start + 20000
                    geometry = find_head_shoulders(frame, 53, max_span=40)
                    source = build_head_shoulders_source(
                        "source-test", "TESTUSDT", "5", geometry, frame, now_ms=start)
                    query = replay.head_shoulders_boundary_query(source)
                    self.assertIsNotNone(query)
                    self.assertIsNone(query(start-1))
                    a, b = deepcopy(source["geometry_snapshot"]["boundaries"][0]["anchors"])
                    def exact(stamp):
                        return Fraction(str(a["price"])) + (
                            Fraction(str(b["price"]))-Fraction(str(a["price"]))) * Fraction(
                            stamp-a["bar_open_time_ms"],
                            b["bar_open_time_ms"]-a["bar_open_time_ms"])
                    self.assertEqual(query(end).price, exact(end))
                    self.assertEqual(query(end).direction, direction)
                    corrupted = deepcopy(source)
                    corrupted["geometry"]["head_height"] += 1
                    self.assertIsNone(replay.head_shoulders_boundary_query(corrupted))
                    # The prepared query owns an immutable detached ray.
                    source["geometry_snapshot"]["boundaries"][0]["anchors"][0]["price"] += 1
                    self.assertEqual(query(end).price, exact(end))
                    long = direction == "LONG"
                    side = "Buy" if long else "Sell"
                    opposite = "Sell" if long else "Buy"
                    sign = 1 if long else -1
                    mid = Decimal(int(query(start).price))
                    def trade(delta, price, side, qty):
                        stamp = start + delta
                        return SimpleNamespace(timestamp_ms=stamp, trade_id=str(stamp),
                                               side=side, price=price, quantity=Decimal(qty))
                    inside = trade(1000, mid-Decimal(2*sign), opposite, "1")
                    first = trade(11000, mid+Decimal(2*sign), side, "2")
                    last = trade(12000, mid+Decimal(3*sign), side, "3")
                    book = SimpleNamespace(
                        event_ms=start+19000, available_at_ms=start+19000,
                        bids=((mid+Decimal(4 if long else -5), Decimal(1)),),
                        asks=((mid+Decimal(5 if long else -4), Decimal(1)),))
                    record = _candidate(direction)
                    record.signal_snapshot = {"pattern": "Inverse Head and Shoulders" if long
                                              else "Head and Shoulders"}
                    def check(prints, states=(book,), bounds=query, side=direction):
                        snapshot = {"tape": {"prints": prints}}
                        cursor = SimpleNamespace(window=lambda **_: ("OBSERVED", states))
                        return replay.native_boundary_window_actionable(
                            record, snapshot, cursor, directions=(side,),
                            window=(start, end), decision_ms=end, bounds_at_ms=bounds)
                    self.assertTrue(check((inside, first, last)))
                    cursor = SimpleNamespace(window=lambda **_: ("OBSERVED", (book,)))
                    transition = SimpleNamespace(buy_wave_accelerating=long,
                                                 sell_wave_accelerating=not long)
                    result = replay._boundary_crossing_facts(
                        {"tape": {"prints": (inside, first, last)}}, cursor,
                        direction=direction, start=start, end=end, decision_ms=end,
                        transition=transition, bounds_at_ms=query)
                    self.assertEqual(result.boundary_at_end, exact(end))
                    self.assertEqual(result.directional_outside_prints, 2)
                    self.assertFalse(check((first, last)))
                    self.assertFalse(check((inside, first, last), states=()))
                    self.assertFalse(check((inside, first, last), side="SHORT" if long else "LONG"))
                    self.assertFalse(check((inside, first, last),
                                           bounds=lambda stamp: (None, Decimal(150))))
                    # Reclaim resets earlier crossing; no subsequent outside print.
                    reclaim = trade(15000, inside.price, opposite, "1")
                    self.assertFalse(check((inside, first, last, reclaim)))
                    # Wrong-side first outside print cannot be repaired by a later trade.
                    wrong = trade(11000, first.price, opposite, "2")
                    self.assertFalse(check((inside, wrong, last)))

    def test_head_shoulders_exact_recent_join_is_candidate_bound(self):
        from copy import deepcopy
        from fractions import Fraction
        from dataclasses import replace
        from geometry.head_shoulders import (
            build_head_shoulders_source, find_head_shoulders,
        )
        from tests.test_geometry_head_shoulders import synthetic
        from tests.test_sustained_absorption import L200WindowTests
        from robot_state_machine import STATE_VERSION
        from terminal.application.robot_admission import candidate_snapshot_sha256
        from terminal.market_data import passive_box_replay as replay
        from terminal.domain.models import Symbol, Price, Quantity, OrderSide, TradingAccountId
        from terminal.market_data.models import NormalizedOrderBook, BookHealth, PriceLevel
        from robot_entry_limit import (
            freeze_head_shoulders_impulse_intent, head_shoulders_impulse_intent_matches_source,
            RobotEntryLimitError,
        )
        import robot_protection

        for direction, slope in ((d, s) for d in ("LONG", "SHORT") for s in (-.3, 0, .3)):
            with self.subTest(direction=direction, slope=slope):
                record, snapshot, _, recent, window, now = L200WindowTests().recent_fixture(
                    day_offset=20000*86400000)
                # The shared low-level tape fixture uses SimpleNamespace
                # identities. The actual owner event compares domain Symbols.
                record.symbol = Symbol(record.symbol.value)
                record.trading_account_id = TradingAccountId("paper")
                frames = deepcopy(snapshot["book_frames"])
                frames[-3][1]["data"]["b"] = [["101.5", "10"]]
                snapshot["book_frames"] = frames
                if direction == "SHORT":
                    def mirror(price):
                        return str(Decimal(202)-Decimal(price))
                    snapshot["book_frames"] = tuple(
                        (stamp, {**frame, "data": {**frame["data"],
                         "b": [[mirror(price), qty] for price, qty in frame["data"]["a"]],
                         "a": [[mirror(price), qty] for price, qty in frame["data"]["b"]]}})
                        for stamp, frame in frames)
                    snapshot["tape"]["prints"] = tuple(
                        replace(p, price=Decimal(mirror(p.price)),
                                side="Sell" if p.side == "Buy" else "Buy")
                        for p in snapshot["tape"]["prints"])
                    for row in recent["result"]["list"]:
                        row["side"] = "Sell" if row["side"] == "Buy" else "Buy"
                        row["price"] = mirror(row["price"])

                frame, _ = synthetic(direction, slope)
                columns = ["open", "high", "low", "close"]
                frame[columns] = (frame[columns] - (49 + 34*slope)).round(8)
                last_source = record.approved_at_ms//300000*300000-300000
                frame["time"] = [last_source+(i-53)*300000 for i in range(len(frame))]
                geometry = find_head_shoulders(frame, 53, max_span=40)
                record.signal_snapshot = build_head_shoulders_source(
                    "source-test", record.symbol.value, "5", geometry, frame,
                    now_ms=record.approved_at_ms)
                self.assertIsNotNone(record.signal_snapshot)
                record.snapshot_sha256 = candidate_snapshot_sha256(record.signal_snapshot)
                record.robot_state = {"pattern": record.signal_snapshot["pattern"],
                                      "phase": "WAITING_BREAKOUT", "direction": None,
                                      "state_version": STATE_VERSION}

                def join(host=record, source=snapshot, response=recent):
                    cursor = replay.L200BookCursor(record.symbol.value, 1,
                                                   record.updated_at_ms, epoch=1)
                    self.assertTrue(cursor.advance(source["book_frames"], decision=now))
                    return replay.join_head_shoulders_recent_prints(
                        host, source, cursor, response, window=window, decision_ms=now)
                result = join()
                self.assertIsNotNone(result)
                self.assertEqual(result.candidate_id, record.candidate_id)
                self.assertEqual(result.state_revision, record.state_revision)
                self.assertEqual(result.snapshot_sha256, record.snapshot_sha256)
                self.assertEqual(result.generation, 1)
                self.assertEqual(result.book_epoch, 1)
                self.assertEqual(result.matched_prints, 3)
                self.assertEqual(result.absorption.direction, direction)
                a, b = record.signal_snapshot["geometry_snapshot"]["boundaries"][0]["anchors"]
                def exact(stamp):
                    return Fraction(str(a["price"])) + (
                        Fraction(str(b["price"]))-Fraction(str(a["price"]))) * Fraction(
                        stamp-a["bar_open_time_ms"], b["bar_open_time_ms"]-a["bar_open_time_ms"])
                self.assertEqual(result.boundary_crossing.boundary_at_end, exact(window[1]))
                self.assertTrue(result.boundary_crossing.wave_accelerating)
                self.assertFalse(result.source_complete)
                self.assertFalse(result.trading_authorized)

                long = direction == "LONG"
                book = NormalizedOrderBook(
                    symbol=Symbol(record.symbol.value),
                    bids=(PriceLevel(Price(Decimal("101.5") if long else Decimal("100")), Quantity(Decimal("10"))),),
                    asks=(PriceLevel(Price(Decimal("102") if long else Decimal("100.5")), Quantity(Decimal("10"))),),
                    health=BookHealth.READY, received_at_ms=now, available_depth=1)
                quote, intent = freeze_head_shoulders_impulse_intent(
                    record, result, book, ready_version=7, tick_size=Decimal(".01"), now_ms=now)
                stamp = result.boundary_crossing.outside_print_at_ms
                reference = exact(stamp)
                target = reference + (24 if long else -24)
                ref_decimal = Decimal(reference.numerator)/Decimal(reference.denominator)
                target_decimal = Decimal(target.numerator)/Decimal(target.denominator)
                self.assertEqual(intent["crossing_at_ms"], stamp)
                self.assertEqual(Decimal(intent["frozen_reference"]), ref_decimal)
                self.assertEqual(Decimal(intent["frozen_target"]), target_decimal)
                self.assertEqual(Decimal(intent["structural_extreme"]),
                                 Decimal(str(geometry["anchors"][-1]["price"])))
                self.assertEqual(quote.request.side, OrderSide.BUY if long else OrderSide.SELL)
                self.assertEqual(quote.stop_price, Decimal("100.47") if long else Decimal("101.5"))
                self.assertEqual(quote.take_price, robot_protection.frozen_take_90(
                    direction, frozen_signal_reference_price=ref_decimal,
                    frozen_scanner_target_price=target_decimal))
                self.assertGreaterEqual(quote.planned_net_rr, Decimal("1.5"))
                self.assertFalse(quote.trading_authorized)
                frozen = json.loads(json.dumps(intent))
                self.assertTrue(head_shoulders_impulse_intent_matches_source(
                    frozen, record, result, ready_version=7))
                for key, wrong in (("crossing_at_ms", stamp+1),
                                   ("frozen_reference", "1"), ("frozen_target", "1"),
                                   ("structural_extreme", "1"), ("take_price", "1")):
                    self.assertFalse(head_shoulders_impulse_intent_matches_source(
                        {**frozen, key: wrong}, record, result, ready_version=7))
                self.assertFalse(head_shoulders_impulse_intent_matches_source(
                    frozen, record, result, ready_version=8))

                # Exercise the existing native observer, one exact REST request
                # and the original source pin; no new subscription worker.
                snapshots = [snapshot]
                ctx = _Context(snapshot["tape"])
                rest = _REST(recent, None, None)
                pins, notifications = [], []
                hub = SimpleNamespace(
                    list_contexts=lambda: (ctx,),
                    subscribe_flow_only=lambda symbol: ctx,
                    release_flow_only=lambda symbol: None,
                    promote_flow_research_book=lambda context, rolling=False: True,
                    private_passive_wedge_snapshot=lambda context: snapshots[0],
                    retain_box_flow_for_promotion=lambda context, expires_at_ms:
                        pins.append((context, expires_at_ms)) or True,
                    release_box_flow_handoff=lambda context: pins.clear(),
                )
                observer = PatternFlowObserver(hub, rest, "unused", clock_ms=lambda: now,
                                               get_candidates=lambda: (record,))
                try:
                    with patch("terminal.market_data.pattern_flow_observer.read_head_shoulders_flow_hosts",
                               return_value=((record, 7),)):
                        observer.bind_head_shoulders_flow(
                            lambda host, epoch: notifications.append((host.candidate_id, epoch)))
                        observer.once()
                        self.assertTrue(observer.recent_once())
                        self.assertEqual(len(rest.requests), 1)
                        self.assertEqual(notifications, [(record.candidate_id, 7)])
                        self.assertTrue(observer.pin_head_shoulders_recent_for_entry(record))
                        self.assertIsNotNone(observer.get_pinned_head_shoulders_recent(record))
                        self.assertFalse(observer.pin_head_shoulders_recent_for_entry(record))
                        staged = deepcopy(record)
                        staged.state_revision += 1
                        staged.robot_state["direction"] = direction
                        staged.robot_state["execution"] = {
                            "entry_mode": intent["version"], "entry_admission_version": 7,
                            "head_shoulders_impulse_intent": intent}
                        self.assertTrue(observer.head_shoulders_impulse_source_current(
                            staged, ready_version=7))
                        self.assertEqual(staged.symbol, book.symbol)
                        self.assertTrue(observer.head_shoulders_impulse_event_valid(
                            staged, book, ready_version=7, now_ms=now))
                        self.assertFalse(observer.head_shoulders_impulse_event_valid(
                            staged, book, ready_version=8, now_ms=now))
                        self.assertFalse(observer.head_shoulders_impulse_event_valid(
                            staged, replace(book, symbol=Symbol("ETHUSDT")), ready_version=7, now_ms=now))
                        late = replace(snapshot["tape"]["prints"][-1], trade_id="hs-return",
                                       timestamp_ms=window[1]+1, received_at_ms=window[1]+1,
                                       price=Decimal("100") if long else Decimal("102"))
                        snapshots[0] = {**snapshot, "tape": {**snapshot["tape"],
                            "prints": snapshot["tape"]["prints"] + (late,)}}
                        self.assertFalse(observer.head_shoulders_impulse_source_current(
                            staged, ready_version=7))
                        observer.release_head_shoulders_entry_pin()
                        self.assertEqual(pins, [])
                finally:
                    observer.close()
                actual = quote.quoted_price + (Decimal(".10") if long else Decimal("-.10"))
                plan = robot_protection.build_protection_plan(
                    {"candidate_id": record.candidate_id, "status": "APPROVED",
                     "signal_snapshot": record.signal_snapshot}, {"direction": direction},
                    average_entry=actual, structural_extreme=Decimal(frozen["structural_extreme"]),
                    tick_size=Decimal(".01"), frozen_signal_reference_price=Decimal(frozen["frozen_reference"]),
                    frozen_scanner_target_price=Decimal(frozen["frozen_target"]))
                self.assertEqual(plan.take_price, quote.take_price)
                self.assertNotEqual(plan.stop_price, quote.stop_price)
                late = replace(book,
                    bids=(PriceLevel(Price(Decimal("125") if long else Decimal("76")), Quantity(Decimal("10"))),),
                    asks=(PriceLevel(Price(Decimal("126") if long else Decimal("77")), Quantity(Decimal("10"))),))
                with self.assertRaises(RobotEntryLimitError):
                    freeze_head_shoulders_impulse_intent(
                        record, result, late, ready_version=7, tick_size=Decimal(".01"), now_ms=now)

                corrupted = deepcopy(record)
                corrupted.signal_snapshot["geometry"]["head_height"] += 1
                self.assertIsNone(join(corrupted))
                corrupted.snapshot_sha256 = candidate_snapshot_sha256(corrupted.signal_snapshot)
                self.assertIsNone(join(corrupted))
                owned = deepcopy(record)
                owned.robot_state["execution"] = {"order": "already-owned"}
                self.assertIsNone(join(owned))
                wrong_direction = deepcopy(record)
                wrong_direction.robot_state["direction"] = direction
                self.assertIsNone(join(wrong_direction))
                before_source = deepcopy(record)
                before_source.approved_at_ms = last_source
                self.assertIsNone(join(before_source))
                unavailable = deepcopy(recent)
                unavailable["result"]["list"][1]["size"] = "999"
                self.assertIsNone(join(response=unavailable))

                # Real SQLite first reservation; the isolated test creates
                # targeting state only, not a production Scanner admission.
                from terminal.application.robot_admission import (
                    reserve_head_shoulders_first_impulse, RobotAdmissionRejected,
                )
                from terminal.persistence.sqlite_store import SQLiteStore
                from terminal.domain.models import TradingAccountId
                account = TradingAccountId("paper")
                with tempfile.TemporaryDirectory() as tmp:
                    store = SQLiteStore.open(Path(tmp) / "paper.sqlite3")
                    try:
                        runtime = store.initialize_robot_runtime_state(account, updated_at_ms=1)
                        runtime = store.update_robot_runtime_state(
                            account, mode="ROBOT_RUNNING", recovery_status="READY",
                            reason=None, expected_version=runtime.version, updated_at_ms=2)
                        stored, _ = store.create_robot_candidate(
                            candidate_id=record.candidate_id, trading_account_id=account,
                            symbol=Symbol(record.symbol.value), status="APPROVED",
                            signal_snapshot=record.signal_snapshot,
                            approved_at_ms=record.approved_at_ms, updated_at_ms=record.updated_at_ms)
                        stored = store.save_robot_candidate_state(
                            stored.candidate_id, status="APPROVED", robot_state=record.robot_state,
                            expected_revision=stored.state_revision, updated_at_ms=record.updated_at_ms)
                        proof = join(stored)
                        self.assertIsNotNone(proof)
                        def reserve(epoch=runtime.version, source=proof, coverage=True):
                            return reserve_head_shoulders_first_impulse(
                                store, candidate_id=stored.candidate_id,
                                expected_revision=stored.state_revision, expected_ready_version=epoch,
                                get_pinned_receipt=lambda _: source, get_book=lambda _: book,
                                coverage_ready=lambda _: coverage, tick_size=Decimal(".01"),
                                clock_ms=lambda: now)
                        def attempt():
                            return store.get_robot_reentry_attempt_index(account, stored.candidate_id)
                        with self.assertRaises(RobotAdmissionRejected):
                            reserve()
                        with store.robot_admission_transaction():
                            self.assertIsNone(reserve(epoch=runtime.version+1))
                            self.assertIsNone(reserve(source=None))
                            self.assertIsNone(reserve(coverage=False))
                            self.assertIsNone(attempt())
                        with self.assertRaisesRegex(RuntimeError, "abort H&S owner commit"):
                            with store.robot_admission_transaction():
                                selected = reserve()
                                self.assertIsNotNone(selected)
                                self.assertEqual(selected[2].direction, direction)
                                self.assertIsNone(selected[2].previous_stop_exec_id)
                                self.assertEqual(attempt(), 1)
                                self.assertEqual(store.get_robot_reentry_attempt_risk(
                                    account, stored.candidate_id), Decimal("4.55"))
                                self.assertIsNone(reserve())
                                raise RuntimeError("abort H&S owner commit")
                        self.assertIsNone(attempt())
                        self.assertEqual(store.get_robot_candidate(stored.candidate_id), stored)
                        self.assertFalse(store.load_active_paper_limits(account, stored.symbol))

                        from terminal.application.triangle_impulse_entry import (
                            commit_head_shoulders_impulse_entry, head_shoulders_owned_order_identity_valid,
                            head_shoulders_impulse_entry_window_valid, native_pending_entry_loss,
                        )
                        from terminal.api.models import CommandResultStatus
                        from terminal.domain.models import OrderId
                        calls = []
                        def commit(quantity=Decimal("1")):
                            def native_create(request):
                                calls.append(request)
                                order, created = store.create_paper_limit(
                                    client_action_id=request.client_action_id.value,
                                    request_fingerprint="hs-normalized-test-intent",
                                    order_id=OrderId("hs-native-entry"), order_link_id="hs-native-entry",
                                    trading_account_id=account, symbol=stored.symbol,
                                    side=request.side, price=request.limit_price, quantity=quantity,
                                    created_at_ms=now, robot_entry=True, admission_transaction=True)
                                self.assertTrue(created)
                                return SimpleNamespace(status=CommandResultStatus.COMPLETED,
                                                       order_id=order.order_id.value)
                            return commit_head_shoulders_impulse_entry(
                                store, candidate_id=stored.candidate_id,
                                expected_revision=stored.state_revision, expected_ready_version=runtime.version,
                                get_pinned_receipt=lambda _: proof, get_book=lambda _: book,
                                coverage_ready=lambda _: True, tick_size=Decimal(".01"),
                                daily_marks=lambda: {}, clock_ms=lambda: now, create_entry=native_create)
                        # Isolate the account-cap and actual normalized-size boundary.
                        # The real runtime limit guard and protection fill remain next.
                        with patch("terminal.application.triangle_impulse_entry._box_impulse_account_limit",
                                   return_value=Decimal("100")):
                            self.assertIsNone(commit(Decimal("100")))
                            self.assertIsNone(attempt())
                            self.assertEqual(store.get_robot_candidate(stored.candidate_id), stored)
                            self.assertFalse(store.load_active_paper_limits(account, stored.symbol))
                            committed = commit()
                            self.assertIsNotNone(committed)
                            self.assertEqual(attempt(), 1)
                            self.assertEqual(committed.robot_state["direction"], direction)
                            execution = committed.robot_state["execution"]
                            self.assertEqual(execution["limit_order_id"], "hs-native-entry")
                            native_order, = store.load_active_paper_limits(account, stored.symbol)
                            self.assertTrue(head_shoulders_owned_order_identity_valid(committed, native_order))
                            from robot_restart_recovery import reconcile_restart, RESUME_WAITING, RobotRestartError
                            payload = {"candidate_id": committed.candidate_id, "status": committed.status,
                                       "signal_snapshot": committed.signal_snapshot,
                                       "robot_state": committed.robot_state}
                            def recover(candidate=payload):
                                return reconcile_restart(
                                    durable_mode="ROBOT_RUNNING", open_robot_positions=(),
                                    approved_candidates=(candidate,), latest_geometry_index_by_candidate={})
                            mode, decisions = recover()
                            self.assertEqual(mode, "ROBOT_RUNNING")
                            self.assertEqual(decisions[0].status, RESUME_WAITING)
                            self.assertEqual(decisions[0].state, committed.robot_state)
                            bad = deepcopy(payload)
                            bad["robot_state"]["execution"]["head_shoulders_impulse_intent"]["order_id"] = "foreign"
                            with self.assertRaises(RobotRestartError):
                                recover(bad)
                            protection = robot_protection.build_head_shoulders_owned_protection_plan(
                                payload, committed.robot_state, average_entry=actual, tick_size=Decimal(".01"))
                            self.assertEqual(protection.take_price, quote.take_price)
                            self.assertTrue(robot_protection.stop_within_limit(
                                direction, entry_price=actual, stop_price=protection.stop_price))
                            bad = deepcopy(committed.robot_state)
                            bad["execution"]["head_shoulders_impulse_intent"]["frozen_target"] = "1"
                            with self.assertRaises(robot_protection.RobotProtectionError):
                                robot_protection.build_head_shoulders_owned_protection_plan(
                                    payload, bad, average_entry=actual, tick_size=Decimal(".01"))
                            self.assertEqual(native_pending_entry_loss(store, committed, native_order),
                                             Decimal(execution["head_shoulders_impulse_intent"]["reserved_loss"]))
                            def eligible(event=now, clock=now, epoch=runtime.version, order=native_order):
                                return head_shoulders_impulse_entry_window_valid(
                                    committed, order, ready_version=epoch, event_ms=event, now_ms=clock)
                            self.assertTrue(eligible())
                            self.assertFalse(eligible(epoch=runtime.version+1))
                            self.assertFalse(eligible(clock=window[1]+5001))
                            self.assertFalse(eligible(order=replace(native_order, filled_quantity=Decimal(".5"))))
                            self.assertFalse(eligible(order=replace(native_order, quantity=Decimal("2"))))
                            self.assertIsNone(commit())
                            self.assertEqual(len(calls), 2)
                    finally:
                        store.close()

    def test_native_acceleration_mask_uses_actual_halves_without_changing_gate(self):
        from terminal.market_data import passive_box_replay as replay

        record = _candidate()
        record.signal_snapshot = {"pattern": "Triangle Compression"}

        def trade(stamp, side, price, qty):
            return SimpleNamespace(timestamp_ms=stamp, trade_id=str(stamp),
                                   side=side, price=Decimal(price), quantity=Decimal(qty))

        cases = (
            ("LONG", (trade(1000, "Buy", "10", "1"), trade(11000, "Buy", "10", "2"),
                      trade(12000, "Buy", "12", "2")), 2, "saturated_only"),
            ("SHORT", (trade(1000, "Sell", "12", "1"), trade(11000, "Sell", "12", "2"),
                       trade(12000, "Sell", "10", "2")), 2, "saturated_only"),
            ("LONG", (trade(1000, "Sell", "10", "1"), trade(11000, "Buy", "12", "2")),
             8, "single_print"),
            ("LONG", (trade(1000, "Buy", "10", "2"), trade(11000, "Sell", "12", "1")),
             15, "flat_price"),
            ("LONG", (trade(1000, "Sell", "10", "1"), trade(11000, "Buy", "10", "2"),
                      trade(12000, "Buy", "12", "2")), 0, None),
        )
        for direction, prints, mask, detail in cases:
            with self.subTest(direction=direction, mask=mask):
                snapshot = {"tape": {"prints": prints}}
                long = direction == "LONG"
                book = SimpleNamespace(event_ms=19000, available_at_ms=19000,
                                       bids=((Decimal("12" if long else "7"), Decimal("1")),),
                                       asks=((Decimal("13" if long else "8"), Decimal("1")),))
                cursor = SimpleNamespace(window=lambda **_: ("OBSERVED", (book,)))
                kwargs = dict(directions=(direction,), window=(0, 20000), decision_ms=20000,
                              bounds_at_ms=lambda _: (Decimal("11" if not long else "9"),
                                                      Decimal("13" if not long else "11")))
                observed = []
                canonical = replay.native_boundary_window_actionable(record, snapshot, cursor, **kwargs)
                self.assertIs(canonical, mask == 0)
                self.assertIs(replay.native_boundary_window_actionable(
                    record, snapshot, cursor, **kwargs, on_acceleration=observed.append), canonical)
                prefix = "accel_triangle_" + direction.lower() + "_"
                self.assertIn(prefix + f"mask_{mask}", observed)
                if detail:
                    self.assertIn(prefix + detail, observed)
                if mask == 2:
                    self.assertIn(prefix + "fraction_only_local_crossing_book", observed)
                def broken_stage(_):
                    raise RuntimeError("diagnostic unavailable")
                self.assertIs(replay.native_boundary_window_actionable(
                    record, snapshot, cursor, **kwargs, on_acceleration=broken_stage), canonical)

    def test_native_fixed_acceleration_diagnostic_uses_same_window(self):
        from terminal.market_data import passive_box_replay as replay
        record = _candidate()
        record.signal_snapshot = {"pattern": "L-shape"}
        prints = tuple(SimpleNamespace(timestamp_ms=t, trade_id=str(t), side="Buy",
                                       price=Decimal(price), quantity=Decimal(qty))
                       for t, price, qty in ((1000, "10", "1"), (11000, "10", "2"),
                                             (12000, "12", "2")))
        snapshot = {"tape": {"prints": prints}}
        with patch.object(replay, "_l_shape_recent_scope", return_value=("BTCUSDT", "LONG")):
            stages = []
            kwargs = dict(window=(0, 20000), decision_ms=20000)
            self.assertFalse(replay.native_fixed_window_actionable(record, snapshot, **kwargs))
            self.assertFalse(replay.native_fixed_window_actionable(
                record, snapshot, **kwargs, on_acceleration=stages.append))
            self.assertEqual(stages, ["accel_l_shape_long_mask_2", "accel_l_shape_long_saturated_only"])

    def test_native_boundary_trigger_diagnostics_preserve_boolean(self):
        from terminal.market_data import passive_box_replay as replay

        record = _candidate()
        inside = SimpleNamespace(timestamp_ms=1000, price=Decimal("10"), side="Buy")
        outside = SimpleNamespace(timestamp_ms=2000, price=Decimal("12"), side="Buy")
        book = SimpleNamespace(event_ms=2500, available_at_ms=2500,
                               bids=((Decimal("12"), Decimal("1")),),
                               asks=((Decimal("13"), Decimal("1")),))
        fast = SimpleNamespace(buy_wave_accelerating=True, sell_wave_accelerating=False)
        flat = SimpleNamespace(buy_wave_accelerating=False, sell_wave_accelerating=False)
        bounds = lambda _: (Decimal("9"), Decimal("11"))
        cases = (
            (flat, (inside, outside), (book,), bounds, ("LONG",),
             False, "boundary_trigger_acceleration_absent"),
            (fast, (outside,), (book,), bounds, ("LONG",),
             False, "boundary_trigger_crossing_absent"),
            (fast, (inside, outside), (), bounds, ("LONG",),
             False, "boundary_trigger_book_unproven"),
            (fast, (inside, outside), (book,), lambda _: None, ("LONG",),
             False, "boundary_trigger_input_unproven"),
            (None, (inside, outside), (book,), bounds, ("LONG",),
             False, "boundary_trigger_input_unproven"),
            (fast, (inside, outside), (book,), bounds, ("SHORT", "LONG"),
             True, None),
        )
        for transition, prints, states, geometry, directions, expected, reason in cases:
            with self.subTest(reason=reason), patch.object(
                    replay, "_recent_print_transition", return_value=transition):
                snapshot = {"tape": {"prints": prints}}
                cursor = SimpleNamespace(window=lambda **_: ("OBSERVED", states))
                kwargs = dict(directions=directions, window=(0, 3000),
                              decision_ms=3000, bounds_at_ms=geometry)
                failures = []
                self.assertIs(replay.native_boundary_window_actionable(
                    record, snapshot, cursor, **kwargs), expected)
                self.assertIs(replay.native_boundary_window_actionable(
                    record, snapshot, cursor, **kwargs, on_failure=failures.append), expected)
                self.assertEqual(failures, [] if reason is None else [reason])

    def test_paper_native_flow_composition_preserves_capture_only_and_binds_capital_reader(self):
        import terminal.runtime.paper_http_server as server
        from terminal.application import robot_portfolio
        calls = []
        published = []
        rest = _REST({}, {}, {})
        def selection(path, records, **kwargs):
            calls.append((path, records))
            snapshot = SimpleNamespace(close=lambda: published.append("closed"))
            kwargs["on_prepared"](snapshot)
            published.append(snapshot)
            return ("approved",)
        with tempfile.TemporaryDirectory() as directory, patch.object(
                server, "create_bybit_rest_session", return_value=rest), patch.object(
                robot_portfolio, "read_native_monitor_selection",
                side_effect=selection):
            path = Path(directory) / "paper.sqlite3"
            for enabled in (False, True):
                hub = server._paper_flow_hub(SimpleNamespace(), enabled=enabled)
                self.assertEqual(hub.flow_only_capacity, 8 if enabled else 1)
                if not enabled:
                    self.assertIsNone(server._paper_flow_observer(
                        hub, path, enabled=False, wedge_capture=False, box_capture=False))
                with patch.dict(os.environ, {"BYBITSCANNER_NATIVE_REFUSAL_CAPTURE_PAPER": "1"}):
                    observer = server._paper_flow_observer(
                        hub, path, enabled=enabled, wedge_capture=True, box_capture=False)
                self.assertEqual(observer._native_refusal_path,
                                 path.with_suffix(".native-refusal.json") if enabled else None)
                try:
                    self.assertIs(observer._capture_only, not enabled)
                    if enabled:
                        records = (object(),)
                        self.assertEqual(observer._native_monitor_selector(records), ("approved",))
                        self.assertEqual(calls, [(path, records)])
                        snapshot = observer._prepared_native_portfolio
                        self.assertIs(snapshot, published[0])
                    else:
                        self.assertIsNone(observer._native_monitor_selector)
                        self.assertEqual(calls, [])
                finally:
                    observer.close()
                    if enabled:
                        self.assertEqual(published.count("closed"), 1)
                        observer._native_monitor_selector(records)
                        self.assertEqual(published.count("closed"), 2)
                        self.assertIsNone(observer._prepared_native_portfolio)

    def test_native_selector_reuses_only_unchanged_portfolio_witness(self):
        import sqlite3
        import threading
        import terminal.runtime.paper_http_server as server
        from terminal.application import robot_portfolio

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "paper.sqlite3"
            writer = sqlite3.connect(path)
            writer.execute("CREATE TABLE witness (value INTEGER)")
            writer.execute("INSERT INTO witness VALUES (1)")
            writer.commit()
            writer.close()
            calls, closed = [], []

            def selection(database_path, records, *, on_prepared):
                calls.append(tuple(records))
                connection = sqlite3.connect(path, isolation_level=None,
                                             check_same_thread=False)
                version = connection.execute("PRAGMA data_version").fetchone()[0]
                def close():
                    connection.close()
                    closed.append(True)
                on_prepared(SimpleNamespace(connection=connection,
                    version=version, lock=threading.RLock(), close=close))
                return ("approved",)

            with patch.object(server, "create_bybit_rest_session",
                              return_value=_REST({}, {}, {})), patch.object(
                    robot_portfolio, "read_native_monitor_selection", side_effect=selection):
                observer = server._paper_flow_observer(
                    server._paper_flow_hub(SimpleNamespace(), enabled=True),
                    path, enabled=True, wedge_capture=False, box_capture=False)
                try:
                    records = (object(),)
                    self.assertEqual(observer._native_monitor_selector(records), ("approved",))
                    self.assertEqual(observer._native_monitor_selector(records), ("approved",))
                    self.assertEqual(len(calls), 1)
                    writer = sqlite3.connect(path)
                    writer.execute("UPDATE witness SET value=2")
                    writer.commit()
                    writer.close()
                    self.assertEqual(observer._native_monitor_selector(records), ("approved",))
                    self.assertEqual(len(calls), 2)
                    self.assertEqual(len(closed), 1)
                finally:
                    observer.close()
                self.assertEqual(len(closed), 2)

    def test_native_refusal_capture_preserves_explicit_off(self):
        import terminal.runtime.paper_http_server as server
        with tempfile.TemporaryDirectory() as directory, patch.object(
                server, "create_bybit_rest_session", return_value=_REST({}, {}, {})), patch.dict(
                os.environ, {"BYBITSCANNER_NATIVE_REFUSAL_CAPTURE_PAPER": "0"}):
            observer = server._paper_flow_observer(
                SimpleNamespace(), Path(directory) / "paper.sqlite3", enabled=True,
                wedge_capture=False, box_capture=True)
            try:
                self.assertIsNone(observer._native_refusal_path)
                self.assertIsNotNone(observer._box_capture_path)
            finally:
                observer.close()

    def test_native_pool_preserves_open_management_without_protected_context(self):
        opened, entry = _candidate(phase="OPEN"), _candidate()
        opened.status = "OPEN"
        opened.candidate_id = "open"
        opened.symbol = SimpleNamespace(value="ETHUSDT")
        for record in (opened, entry):
            record.snapshot_sha256 = "a" * 64
            record.updated_at_ms = 180_000
        protected = []
        subscribed = []
        released = []
        hub = SimpleNamespace(
            flow_only_capacity=2,
            list_contexts=lambda: tuple(protected),
            subscribe_flow_only=lambda symbol: subscribed.append(symbol) or SimpleNamespace(symbol=symbol),
            release_flow_only=lambda symbol: released.append(symbol),
        )
        observer = PatternFlowObserver(
            hub, _REST({}, {}, {}), "unused", clock_ms=lambda: 240_000,
            get_candidates=lambda: (opened, entry),
        )
        observer.bind_native_monitor_selection(lambda candidates: (entry.candidate_id,))
        try:
            with patch.object(observer, "_boundary_scope", return_value=("LONG",)), patch.object(
                    observer, "_observe_selected_boundary", return_value=None) as native:
                assert observer._sync_native_pool((opened, entry), 240_000) is None
                assert subscribed == ["ETHUSDT", "BTCUSDT"]
                assert native.call_count == 1
                assert native.call_args.args[0] is entry
                protected.append(SimpleNamespace(symbol="ETHUSDT"))
                subscribed.clear()
                assert observer._sync_native_pool((opened, entry), 240_000) is None
                assert subscribed == ["BTCUSDT"]
                assert released == ["ETHUSDT"]
        finally:
            observer.close()


    def test_expired_box_pin_no_longer_blocks_boundary_handoff(self):
        from terminal.market_data.passive_box_replay import RECENT_BOX_MAX_AGE_MS

        clock = [240_000]
        old_context, new_context = object(), object()
        released, retained = [], []
        hub = SimpleNamespace(
            release_box_flow_handoff=released.append,
            retain_box_flow_for_promotion=lambda ctx, expires_at_ms:
                retained.append((ctx, expires_at_ms)) or True,
        )
        observer = PatternFlowObserver(
            hub, _REST({}, {}, {}), "unused",
            clock_ms=lambda: clock[0], get_candidates=lambda: (),
        )
        old = SimpleNamespace(end_ms=clock[0] - RECENT_BOX_MAX_AGE_MS)
        pin = (old, old_context)
        record = _candidate(phase="WAITING_BREAKOUT")
        try:
            # Successful or uncertain BOX dispatch retains the original
            # passive pin. At its exact deadline it must still be retained.
            observer._box_entry_pin = pin
            observer.once()
            self.assertIs(observer._box_entry_pin, pin)
            self.assertEqual(released, [])
            self.assertFalse(observer.pin_wedge_recent_for_entry(record))
            clock[0] += 1
            observer.once()
            self.assertIsNone(observer._box_entry_pin)
            self.assertEqual(released, [old_context])
            observer.once()
            self.assertEqual(released, [old_context])

            # A different host can now pin its own valid wave. No old
            # certificate is renewed and no protected order is touched.
            fresh = SimpleNamespace(
                pattern="Falling Wedge", end_ms=clock[0],
                boundary_crossing=SimpleNamespace(wave_accelerating=True),
            )
            observer._boundary_recent = ((fresh,), new_context)
            with patch.object(observer, "_boundary_receipts_current", return_value=(fresh,)):
                self.assertTrue(observer.pin_wedge_recent_for_entry(record))
            self.assertEqual(retained, [(new_context, clock[0] + RECENT_BOX_MAX_AGE_MS)])
            self.assertEqual(released, [old_context])
            observer.release_wedge_entry_pin()
            self.assertEqual(released, [old_context, new_context])
        finally:
            observer.close()

    def test_native_stage_summary_is_bounded_and_reports_cursor_rejection(self):
        clock = [240_000]
        observer = PatternFlowObserver(
            SimpleNamespace(), _REST({}, {}, {}), "unused",
            clock_ms=lambda: clock[0], get_candidates=lambda: (),
        )
        observer.bind_native_monitor_selection(lambda candidates: ())
        try:
            self.assertIsNone(observer._native_cursor_checkpoint(
                None, None, None, decision=clock[0], on_failure=observer._native_stage))
            with patch("terminal.market_data.pattern_flow_observer.LOGGER.info") as log:
                observer._log_native_stages(clock[0])
                observer._native_stage("window_unproven")
                observer._log_native_stages(clock[0] + 59_999)
                log.assert_not_called()
                observer._log_native_stages(clock[0] + 60_000)
                log.assert_called_once()
                self.assertEqual(json.loads(log.call_args.args[1]), {
                    "cursor_snapshot_unavailable": 1, "window_unproven": 1})
                self.assertEqual(observer._native_stage_counts, {})
        finally:
            observer.close()

    def test_native_stage_history_concurrent_read_and_diagnostic_failure(self):
        from concurrent.futures import ThreadPoolExecutor

        observer = PatternFlowObserver(
            SimpleNamespace(), _REST({}, {}, {}), "unused",
            clock_ms=lambda: 240_000, get_candidates=lambda: (),
        )
        observer.bind_native_monitor_selection(lambda candidates: ())
        try:
            with patch("terminal.market_data.pattern_flow_observer.LOGGER.info"):
                observer._log_native_stages(240_000)

                def read_history():
                    for _ in range(1000):
                        history = getattr(observer, "_native_stage_history", ())
                        self.assertLessEqual(len(history), 60)
                        for start, end, counts in history:
                            self.assertEqual(end - start, 60_000)
                            self.assertEqual(dict(counts)["window_unproven"], 1)

                with ThreadPoolExecutor(max_workers=2) as pool:
                    readers = [pool.submit(read_history) for _ in range(2)]
                    for index in range(80):
                        observer._native_stage("window_unproven", 1)
                        observer._log_native_stages(240_000 + (index + 1) * 60_000)
                    for reader in readers:
                        reader.result()

                observer._native_stage_history = None
                observer._native_stage("window_unproven", 1)
                observer._log_native_stages(240_000 + 81 * 60_000)
                self.assertEqual(observer._native_stage_counts, {})
        finally:
            observer.close()

    def test_native_stage_history_retains_last_sixty_immutable_intervals(self):
        observer = PatternFlowObserver(
            SimpleNamespace(), _REST({}, {}, {}), "unused",
            clock_ms=lambda: 240_000, get_candidates=lambda: (),
        )
        observer.bind_native_monitor_selection(lambda candidates: ())
        try:
            with patch("terminal.market_data.pattern_flow_observer.LOGGER.info"):
                observer._log_native_stages(240_000)
                for index in range(61):
                    observer._native_stage("window_unproven", index + 1)
                    observer._log_native_stages(240_000 + (index + 1) * 60_000)
                    if index == 0:
                        first = observer._native_stage_history
                history = observer._native_stage_history
                self.assertEqual(len(history), 60)
                self.assertEqual(history[0], (300_000, 360_000, (("window_unproven", 2),)))
                self.assertEqual(history[-1][2], (("window_unproven", 61),))
                self.assertEqual(first, ((240_000, 300_000, (("window_unproven", 1),)),))
                self.assertEqual(observer._native_stage_counts, {})
        finally:
            observer.close()

    def test_native_pool_recovers_unchanged_unproven_lease(self):
        from terminal.market_data.pattern_flow_observer import NATIVE_PROBE_TURN_MS
        first = _candidate()
        first.snapshot_sha256 = "a" * 64
        first.updated_at_ms = 180_000
        clock = [240_000]
        contexts = {}
        retired = []

        def subscribe(symbol):
            return contexts.setdefault(symbol, SimpleNamespace(symbol=symbol))

        def retire(context):
            retired.append(context)
            del contexts[context.symbol]
            return True

        hub = SimpleNamespace(
            flow_only_capacity=2, list_contexts=lambda: (),
            subscribe_flow_only=subscribe, retire_unproven_flow_only=retire,
            release_flow_only=lambda symbol: contexts.pop(symbol, None),
        )
        observer = PatternFlowObserver(
            hub, _REST({}, {}, {}), "unused", clock_ms=lambda: clock[0],
            get_candidates=lambda: (first,),
        )
        observer.bind_native_monitor_selection(lambda candidates: (first.candidate_id,))
        try:
            with patch.object(observer, "_boundary_scope", return_value=("LONG",)), patch.object(
                    observer, "_observe_selected_boundary", return_value=None):
                observer._sync_native_pool((first,), clock[0])
                original = contexts["BTCUSDT"]
                clock[0] += NATIVE_PROBE_TURN_MS - 1
                observer._sync_native_pool((first,), clock[0])
                self.assertEqual(retired, [])
                clock[0] += 1
                observer._sync_native_pool((first,), clock[0])
                self.assertEqual(retired, [original])
                self.assertIsNot(contexts["BTCUSDT"], original)
                self.assertEqual(observer._rest.requests, [])
        finally:
            observer.close()

    def test_late_l200_snapshot_retires_only_bad_lease_and_bounds_retry(self):
        from copy import deepcopy
        from tests.test_sustained_absorption import L200WindowTests

        fixture = L200WindowTests()
        host, source, _, _, _, now = fixture.recent_fixture()
        _, fresh, _, _, _, next_now = fixture.recent_fixture(day_offset=8000)
        first, peer = _candidate(), _candidate()
        peer.candidate_id = "peer"
        peer.symbol = SimpleNamespace(value="ETHUSDT")
        for record in (first, peer):
            record.updated_at_ms = host.updated_at_ms
            record.snapshot_sha256 = "a" * 64
        bad = deepcopy(source)
        _, frame = bad["book_frames"][0]
        bad["book_frames"] = ((frame["ts"] + 2001, frame), *bad["book_frames"][1:])
        healthy = deepcopy(source)
        healthy["tape"]["symbol"] = "ETHUSDT"
        healthy["subscription_acks"] = {
            key.replace("BTCUSDT", "ETHUSDT"): value
            for key, value in healthy["subscription_acks"].items()
        }
        for _, frame in healthy["book_frames"]:
            frame["topic"] = "orderbook.200.ETHUSDT"
            frame["data"]["s"] = "ETHUSDT"
        snapshots = {"BTCUSDT": bad, "ETHUSDT": healthy}
        contexts = {}
        retired = []
        clock = [now]

        def subscribe(symbol):
            return contexts.setdefault(symbol, SimpleNamespace(symbol=symbol))

        def retire(context):
            self.assertIs(contexts[context.symbol], context)
            retired.append(context)
            del contexts[context.symbol]
            return True

        hub = SimpleNamespace(
            flow_only_capacity=2, list_contexts=lambda: (),
            subscribe_flow_only=subscribe, retire_unproven_flow_only=retire,
            release_flow_only=lambda symbol: contexts.pop(symbol, None),
            private_passive_wedge_snapshot=lambda context: snapshots[context.symbol],
        )
        records = (first, peer)
        rest = _REST({}, {}, {})
        observer = PatternFlowObserver(
            hub, rest, "unused", clock_ms=lambda: clock[0],
            get_candidates=lambda: records,
        )
        observer.bind_native_monitor_selection(lambda _: tuple(r.candidate_id for r in records))
        try:
            with patch.object(observer, "_boundary_scope", return_value=("LONG",)), patch.object(
                    observer, "_observe_selected_boundary",
                    side_effect=lambda r, context: (r, 1, context)), patch(
                    "terminal.market_data.pattern_flow_observer.recent_wedge_window",
                    return_value=None):
                self.assertIsNone(observer._sync_native_pool(records, clock[0]))
                self.assertEqual([c.symbol for c in retired], ["BTCUSDT"])
                self.assertNotIn("BTCUSDT", observer._native_pool)
                self.assertEqual(observer._native_stage_counts["cursor_late_receipt"], 1)
                self.assertEqual(observer._native_stage_counts["retired_late_receipt"], 1)
                peer_context = contexts["ETHUSDT"]
                peer_cursor = observer._native_pool["ETHUSDT"][2][2]

                clock[0] = next_now
                # A second bad source cannot create a subscription retry storm.
                self.assertIsNone(observer._sync_native_pool(records, clock[0]))
                replacement = contexts["BTCUSDT"]
                self.assertIsNot(replacement, retired[0])
                self.assertEqual(len(retired), 1)
                self.assertIsNone(observer._native_pool["BTCUSDT"][2])

                # A genuine new epoch/snapshot restores the unchanged host.
                snapshots["BTCUSDT"] = {**fresh, "book_epoch": 2}
                self.assertIsNone(observer._sync_native_pool(records, clock[0]))
                self.assertIs(contexts["BTCUSDT"], replacement)
                self.assertIsNotNone(observer._native_pool["BTCUSDT"][2])
                self.assertIs(contexts["ETHUSDT"], peer_context)
                self.assertIs(observer._native_pool["ETHUSDT"][2][2], peer_cursor)
                self.assertEqual(len(retired), 1)
                self.assertEqual(rest.requests, [])
        finally:
            observer.close()

    def test_native_pool_idle_hosts_yield_to_unserved_candidate(self):
        from terminal.market_data.pattern_flow_observer import NATIVE_PROBE_TURN_MS
        records = []
        for index, symbol in enumerate(("BTCUSDT", "ETHUSDT", "XRPUSDT")):
            record = _candidate()
            record.candidate_id = str(index)
            record.symbol = SimpleNamespace(value=symbol)
            record.snapshot_sha256 = "a" * 64
            record.updated_at_ms = 180_000
            records.append(record)
        clock = [240_000]
        contexts = {}
        released = []

        def subscribe(symbol):
            return contexts.setdefault(symbol, SimpleNamespace(symbol=symbol))

        def release(symbol):
            released.append(symbol)
            contexts.pop(symbol, None)

        hub = SimpleNamespace(
            flow_only_capacity=2, list_contexts=lambda: (),
            subscribe_flow_only=subscribe, release_flow_only=release,
            retire_unproven_flow_only=lambda context: False,
        )
        observer = PatternFlowObserver(
            hub, _REST({}, {}, {}), "unused", clock_ms=lambda: clock[0],
            get_candidates=lambda: tuple(records),
        )
        observer.bind_native_monitor_selection(lambda candidates: tuple(r.candidate_id for r in candidates))
        try:
            with patch.object(observer, "_boundary_scope", return_value=("LONG",)), patch.object(
                    observer, "_observe_selected_boundary", return_value=None):
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertEqual(set(contexts), {"BTCUSDT", "ETHUSDT"})
                clock[0] += NATIVE_PROBE_TURN_MS - 1
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertEqual(released, [])
                retained = contexts["BTCUSDT"]
                observer._native_pool_actionable = {observer._native_pool["BTCUSDT"][0]}
                clock[0] += 1
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertEqual(set(contexts), {"BTCUSDT", "XRPUSDT"})
                self.assertIs(contexts["BTCUSDT"], retained)
                self.assertEqual(released, ["ETHUSDT"])
                self.assertEqual(observer._rest.requests, [])
        finally:
            observer.close()

    def test_native_pool_slow_pass_checks_proven_cursor_before_rotation(self):
        # A 19s pass cadence can skip the entire 20s..36s warm-up range.
        # The existing source may get one mature inspection, but cannot
        # monopolize the slot if its activity and trigger stay unproven.
        records = []
        for index, symbol in enumerate(("BTCUSDT", "ETHUSDT")):
            record = _candidate()
            record.candidate_id = str(index)
            record.symbol = SimpleNamespace(value=symbol)
            record.snapshot_sha256 = "a" * 64
            record.updated_at_ms = 180_000
            records.append(record)
        clock = [240_000]
        contexts = {}
        inspections = []

        def subscribe(symbol):
            return contexts.setdefault(symbol, SimpleNamespace(symbol=symbol))

        def window(record, *args, **kwargs):
            inspections.append((record.symbol.value, kwargs["decision_ms"]))
            return None

        hub = SimpleNamespace(
            flow_only_capacity=1, list_contexts=lambda: (),
            subscribe_flow_only=subscribe,
            release_flow_only=lambda symbol: contexts.pop(symbol, None),
            retire_unproven_flow_only=lambda context: False,
            private_passive_wedge_snapshot=lambda context: {},
        )
        observer = PatternFlowObserver(
            hub, _REST({}, {}, {}), "unused", clock_ms=lambda: clock[0],
            get_candidates=lambda: tuple(records))
        observer.bind_native_monitor_selection(lambda candidates: tuple(r.candidate_id for r in candidates))
        try:
            with patch.object(observer, "_boundary_scope", return_value=("LONG",)), patch.object(
                    observer, "_observe_selected_boundary", side_effect=lambda r, c: (r, 0, c)), patch.object(
                    observer, "_native_cursor_checkpoint",
                    side_effect=lambda lease, *a, **k: (None, lease[2], object())), patch.object(
                    observer, "_native_live_activity", return_value=None), patch(
                    "terminal.market_data.pattern_flow_observer.recent_wedge_window", side_effect=window):
                observer._sync_native_pool(tuple(records), clock[0])
                original = contexts["BTCUSDT"]
                for _ in range(2):
                    clock[0] += 19_000
                    observer._sync_native_pool(tuple(records), clock[0])
                self.assertIs(contexts["BTCUSDT"], original)
                self.assertEqual(inspections, [
                    ("BTCUSDT", 240_000), ("BTCUSDT", 259_000), ("BTCUSDT", 278_000)])
                clock[0] += 19_000
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertEqual(set(contexts), {"ETHUSDT"})
                self.assertEqual(inspections[-1], ("ETHUSDT", 297_000))
                self.assertEqual(observer._rest.requests, [])
        finally:
            observer.close()

    def test_native_idle_activity_probe_prioritizes_active_peer_without_evicting_warm_host(self):
        from terminal.market_data.pattern_flow_observer import NATIVE_PROBE_TURN_MS
        records = []
        for index, symbol in enumerate(("BTCUSDT", "ETHUSDT", "XRPUSDT", "ADAUSDT")):
            record = _candidate()
            record.candidate_id = str(index)
            record.symbol = SimpleNamespace(value=symbol)
            record.snapshot_sha256 = "a" * 64
            record.updated_at_ms = 180_000
            records.append(record)
        clock = [240_000]
        contexts = {}
        def subscribe(symbol):
            return contexts.setdefault(symbol, SimpleNamespace(symbol=symbol))
        hub = SimpleNamespace(
            flow_only_capacity=2, list_contexts=lambda: (),
            subscribe_flow_only=subscribe,
            release_flow_only=lambda symbol: contexts.pop(symbol, None),
            retire_unproven_flow_only=lambda context: False,
        )
        rest = _REST({}, {}, {})
        observer = PatternFlowObserver(
            hub, rest, "unused", clock_ms=lambda: clock[0],
            get_candidates=lambda: tuple(records),
        )
        observer.bind_native_monitor_selection(lambda candidates: tuple(r.candidate_id for r in candidates))

        def response(symbol, offsets):
            return {"retCode": 0, "time": clock[0], "result": {
                "category": "linear", "list": [
                    {"symbol": symbol, "time": str(clock[0] - age)} for age in offsets
                ],
            }}
        try:
            with patch.object(observer, "_boundary_scope", return_value=("LONG",)), patch.object(
                    observer, "_observe_selected_boundary", return_value=None):
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertEqual(set(contexts), {"BTCUSDT", "ETHUSDT"})
                first = contexts["BTCUSDT"]
                rest.recent = response("XRPUSDT", (114532,))
                observer._probe_native_activity()
                self.assertEqual(observer._native_activity["XRPUSDT"], (clock[0], False))
                observer._probe_native_activity()
                self.assertEqual(len(rest.requests), 1)
                clock[0] += 8000
                rest.recent = response("ADAUSDT", (21000, 15000, 1590))
                observer._probe_native_activity()
                self.assertEqual(observer._native_activity["ADAUSDT"], (clock[0], True))
                self.assertEqual(len(rest.requests), 2)
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertEqual(set(contexts), {"BTCUSDT", "ETHUSDT"})
                observer._native_pool_actionable = {observer._native_pool["BTCUSDT"][0]}
                clock[0] = 240_000 + NATIVE_PROBE_TURN_MS
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertEqual(set(contexts), {"BTCUSDT", "ADAUSDT"})
                self.assertIs(contexts["BTCUSDT"], first)
                self.assertEqual(len(rest.requests), 2)
        finally:
            observer.close()

    def test_native_live_activity_distinguishes_warm_sparse_and_unknown_prefix(self):
        from terminal.market_data.impulse_observation import ObservedPrint
        now = 240_000
        cursor = SimpleNamespace(symbol="BTCUSDT", generation=1)

        def sample(offsets, *, ack=210_000, invalid=0):
            return {
                "tape": {"symbol": cursor.symbol, "generation": 1,
                         "invalid_frames": invalid, "prints": tuple(
                             ObservedPrint(str(i), now-age, i, "Buy",
                                           Decimal("100"), Decimal("1"), now-age)
                             for i, age in enumerate(offsets))},
                "subscription_acks": {
                    topic: {"received_at_ms": ack} for topic in
                    ("orderbook.200.BTCUSDT", "publicTrade.BTCUSDT")},
            }

        hint = PatternFlowObserver._native_live_activity
        self.assertIs(hint(sample((21000, 15000, 1500)), cursor, now), True)
        self.assertIs(hint(sample((21000, 15000)), cursor, now), False)
        self.assertIs(hint(sample(()), cursor, now), False)
        self.assertIs(hint(sample((21000, 1500)), cursor, now), False)
        self.assertIsNone(hint(sample((15000, 1500)), cursor, now))
        self.assertIsNone(hint(sample((), ack=221000), cursor, now))
        self.assertIsNone(hint(sample((21000, 15000, 1500), invalid=1), cursor, now))
        self.assertIsNone(hint(sample((21000, 15000, -1)), cursor, now))

    def test_native_pool_renews_activity_from_live_tape_and_preserves_warmed_source(self):
        from terminal.market_data.impulse_observation import ObservedPrint
        from terminal.market_data.pattern_flow_observer import NATIVE_PROBE_TURN_MS
        records = []
        for index, symbol in enumerate(("BTCUSDT", "ETHUSDT", "XRPUSDT")):
            record = _candidate()
            record.candidate_id = str(index)
            record.symbol = SimpleNamespace(value=symbol)
            record.snapshot_sha256 = "a" * 64
            record.updated_at_ms = 180_000
            records.append(record)
        clock = [240_000]
        contexts = {}
        released = []

        def subscribe(symbol):
            return contexts.setdefault(symbol, SimpleNamespace(symbol=symbol))

        def release(symbol):
            released.append(symbol)
            contexts.pop(symbol, None)

        def detach(context):
            s = context.symbol
            offsets = (21000, 15000, 1500) if s == "BTCUSDT" else ()
            return {"tape": {"symbol": s, "generation": 1, "invalid_frames": 0,
                             "prints": tuple(ObservedPrint(
                                 str(i), clock[0]-age, i, "Buy", Decimal("100"),
                                 Decimal("1"), clock[0]-age)
                                 for i, age in enumerate(offsets))},
                    "subscription_acks": {topic: {"received_at_ms": 210_000}
                                          for topic in ("orderbook.200."+s, "publicTrade."+s)}}

        def checkpoint(lease, detached, cached, **kwargs):
            context = lease[2]
            return None, context, SimpleNamespace(symbol=context.symbol, generation=1)

        hub = SimpleNamespace(flow_only_capacity=2, list_contexts=lambda: (),
                              subscribe_flow_only=subscribe, release_flow_only=release,
                              private_passive_wedge_snapshot=detach)
        rest = _REST({}, {}, {})
        observer = PatternFlowObserver(
            hub, rest, "unused", clock_ms=lambda: clock[0],
            get_candidates=lambda: tuple(records))
        observer.bind_native_monitor_selection(lambda candidates: tuple(r.candidate_id for r in candidates))
        try:
            with patch.object(observer, "_boundary_scope", return_value=("LONG",)), patch.object(
                    observer, "_observe_selected_boundary",
                    side_effect=lambda r, c: (r, 0, c)), patch.object(
                    observer, "_native_cursor_checkpoint", side_effect=checkpoint), patch(
                    "terminal.market_data.pattern_flow_observer.recent_wedge_window", return_value=None):
                observer._sync_native_pool(tuple(records), clock[0])
                first = contexts["BTCUSDT"]
                self.assertEqual(observer._native_activity["BTCUSDT"], (clock[0], True))
                self.assertEqual(observer._native_activity["ETHUSDT"], (clock[0], False))
                clock[0] += NATIVE_PROBE_TURN_MS - 1
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertEqual(observer._native_activity["BTCUSDT"], (clock[0], True))
                self.assertEqual(released, [])
                clock[0] += 1
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertEqual(set(contexts), {"BTCUSDT", "XRPUSDT"})
                self.assertIs(contexts["BTCUSDT"], first)
                self.assertEqual(released, ["ETHUSDT"])
                self.assertEqual(rest.requests, [])
        finally:
            observer.close()

    def test_native_pool_early_sparse_yield_requires_live_proof_and_fresh_peer(self):
        from terminal.market_data.impulse_observation import ObservedPrint
        from terminal.market_data.pattern_flow_observer import RECENT_BOX_WINDOW_MS
        records = []
        for index, symbol in enumerate(("BTCUSDT", "ETHUSDT", "XRPUSDT", "ADAUSDT")):
            record = _candidate()
            record.candidate_id = str(index)
            record.symbol = SimpleNamespace(value=symbol)
            record.snapshot_sha256 = "a" * 64
            record.updated_at_ms = 180_000
            records.append(record)
        clock = [240_000]
        contexts = {}
        released = []
        active = set()

        def subscribe(symbol):
            return contexts.setdefault(symbol, SimpleNamespace(symbol=symbol))

        def release(symbol):
            released.append(symbol)
            contexts.pop(symbol, None)
            return True

        def detach(context):
            symbol = context.symbol
            offsets = (21000, 15000, 1500) if symbol in active else ()
            return {"tape": {"symbol": symbol, "generation": 1, "invalid_frames": 0,
                             "prints": tuple(ObservedPrint(
                                 str(i), clock[0]-age, i, "Buy", Decimal("100"),
                                 Decimal("1"), clock[0]-age)
                                 for i, age in enumerate(offsets))},
                    "subscription_acks": {topic: {"received_at_ms": 240_000}
                                          for topic in ("orderbook.200."+symbol,
                                                        "publicTrade."+symbol)}}

        def checkpoint(lease, detached, cached, **kwargs):
            context = lease[2]
            return None, context, SimpleNamespace(symbol=context.symbol, generation=1)

        hub = SimpleNamespace(flow_only_capacity=2, list_contexts=lambda: (),
                              subscribe_flow_only=subscribe, release_flow_only=release,
                              private_passive_wedge_snapshot=detach)
        rest = _REST({}, {}, {})
        observer = PatternFlowObserver(
            hub, rest, "unused", clock_ms=lambda: clock[0],
            get_candidates=lambda: tuple(records))
        observer.bind_native_monitor_selection(lambda candidates: tuple(r.candidate_id for r in candidates))
        try:
            with patch.object(observer, "_boundary_scope", return_value=("LONG",)), patch.object(
                    observer, "_observe_selected_boundary",
                    side_effect=lambda r, c: (r, 0, c)), patch.object(
                    observer, "_native_cursor_checkpoint", side_effect=checkpoint), patch(
                    "terminal.market_data.pattern_flow_observer.recent_wedge_window", return_value=None):
                observer._sync_native_pool(tuple(records), clock[0])
                original = contexts.copy()
                clock[0] += RECENT_BOX_WINDOW_MS + 4000
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertEqual(released, [])  # Unknown peers cannot evict.
                self.assertEqual(observer._native_activity["BTCUSDT"], (clock[0], False))
                self.assertEqual(observer._native_activity["ETHUSDT"], (clock[0], False))
                observer._native_activity["XRPUSDT"] = (clock[0], True)
                observer._native_pool_actionable = {observer._native_pool["BTCUSDT"][0]}
                active.add("ETHUSDT")  # Recovered after the last sparse hint.
                clock[0] += 1
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertEqual(released, [])  # Actionable and recovered both stay.
                active.clear()
                clock[0] += 1
                observer._sync_native_pool(tuple(records), clock[0])
                # Exactly one positive peer gets one early slot. The other
                # warm host stays instead of yielding to the unknown ADA.
                self.assertEqual(set(contexts), {"ETHUSDT", "XRPUSDT"})
                self.assertIs(contexts["ETHUSDT"], original["ETHUSDT"])
                self.assertEqual(released, ["BTCUSDT"])
                self.assertEqual(rest.requests, [])
        finally:
            observer.close()

    def _native_pool_fixture(self, symbols, *, capacity):
        from terminal.market_data.impulse_observation import ObservedPrint
        records = []
        for index, symbol in enumerate(symbols):
            record = _candidate()
            record.candidate_id = str(index)
            record.symbol = SimpleNamespace(value=symbol)
            record.snapshot_sha256 = "a" * 64
            record.updated_at_ms = 180_000
            records.append(record)
        clock = [240_000]
        contexts = {}
        released = []

        def subscribe(symbol):
            return contexts.setdefault(symbol, SimpleNamespace(symbol=symbol))

        def release(symbol):
            released.append(symbol)
            contexts.pop(symbol, None)
            return True

        def detach(context):
            symbol = context.symbol
            offsets = (21000, 15000, 1500) if symbol == symbols[0] else ()
            return {"tape": {"symbol": symbol, "generation": 1, "invalid_frames": 0,
                             "prints": tuple(ObservedPrint(
                                 str(i), clock[0]-age, i, "Buy", Decimal("100"),
                                 Decimal("1"), clock[0]-age)
                                 for i, age in enumerate(offsets))},
                    "subscription_acks": {topic: {"received_at_ms": 210_000}
                                          for topic in ("orderbook.200."+symbol,
                                                        "publicTrade."+symbol)}}

        def checkpoint(lease, detached, cached, **kwargs):
            context = lease[2]
            return None, context, SimpleNamespace(symbol=context.symbol, generation=1)

        hub = SimpleNamespace(flow_only_capacity=capacity, list_contexts=lambda: (),
                              subscribe_flow_only=subscribe, release_flow_only=release,
                              private_passive_wedge_snapshot=detach)
        rest = _REST({}, {}, {})
        observer = PatternFlowObserver(
            hub, rest, "unused", clock_ms=lambda: clock[0],
            get_candidates=lambda: tuple(records))
        observer.bind_native_monitor_selection(
            lambda candidates: tuple(r.candidate_id for r in candidates))
        patches = (
            patch.object(observer, "_boundary_scope", return_value=("LONG",)),
            patch.object(observer, "_observe_selected_boundary",
                         side_effect=lambda r, c: (r, 0, c)),
            patch.object(observer, "_native_cursor_checkpoint", side_effect=checkpoint),
            patch("terminal.market_data.pattern_flow_observer.recent_wedge_window",
                  return_value=None))
        return records, clock, contexts, released, observer, rest, patches

    def test_native_pool_early_sparse_rotation_pairs_one_peer_with_one_lease(self):
        from terminal.market_data.pattern_flow_observer import RECENT_BOX_WINDOW_MS
        symbols = ("BTCUSDT", "ETHUSDT", "XRPUSDT", "ADAUSDT", "SOLUSDT",
                   "DOGEUSDT", "AVAXUSDT", "LINKUSDT", "DOTUSDT", "LTCUSDT",
                   "NEARUSDT")
        for capacity in (2, 8):
            for positive_count in (1, 2):
                with self.subTest(capacity=capacity, positive_count=positive_count):
                    records, clock, contexts, released, observer, rest, patches = \
                        self._native_pool_fixture(symbols[:capacity + 3], capacity=capacity)
                    try:
                        with patches[0], patches[1], patches[2], patches[3], patch.object(
                                observer, "_native_live_activity", return_value=False):
                            observer._sync_native_pool(tuple(records), clock[0])
                            original = contexts.copy()
                            clock[0] += RECENT_BOX_WINDOW_MS + 4000
                            observer._sync_native_pool(tuple(records), clock[0])
                            self.assertEqual(released, [])
                            # Older unknown peer must not take an early seat.
                            positives = symbols[capacity + 1:capacity + 1 + positive_count]
                            for symbol in positives:
                                observer._native_activity[symbol] = (clock[0], True)
                            clock[0] += 1
                            observer._sync_native_pool(tuple(records), clock[0])
                            self.assertEqual(len(released), 1)
                            self.assertEqual(len(contexts), capacity)
                            self.assertEqual(set(contexts) - set(original), {positives[0]})
                            for symbol in set(original) - set(released):
                                self.assertIs(contexts[symbol], original[symbol])
                            self.assertEqual(rest.requests, [])
                    finally:
                        observer.close()

    def test_native_pool_early_sparse_does_not_evict_for_peer_with_ordinary_seat(self):
        from terminal.market_data.pattern_flow_observer import (
            NATIVE_PROBE_TURN_MS, RECENT_BOX_WINDOW_MS,
        )
        records, clock, contexts, released, observer, rest, patches = \
            self._native_pool_fixture(("BTCUSDT", "ETHUSDT", "XRPUSDT", "ADAUSDT"),
                                      capacity=2)
        try:
            with patches[0], patches[1], patches[2], patches[3], patch.object(
                    observer, "_native_live_activity", return_value=False):
                observer._sync_native_pool(tuple(records), clock[0])
                original = contexts.copy()
                clock[0] += RECENT_BOX_WINDOW_MS + 4000
                observer._sync_native_pool(tuple(records), clock[0])
                observer._native_pool_started["BTCUSDT"] = clock[0] - NATIVE_PROBE_TURN_MS
                observer._native_activity["XRPUSDT"] = (clock[0], True)
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertEqual(released, ["BTCUSDT"])
                self.assertEqual(set(contexts), {"ETHUSDT", "XRPUSDT"})
                self.assertIs(contexts["ETHUSDT"], original["ETHUSDT"])
                self.assertEqual(rest.requests, [])
        finally:
            observer.close()

    def test_native_pool_rotates_mere_activity_incumbent_after_warmup(self):
        # Owner CR 2026-12-22: tape activity alone must not retain a native
        # source past the warm-up turn; the fresh peer gets the slot. The
        # pre-existing missed_warm_turn rule may grant exactly one revision
        # of an already proven cursor; served refresh prevents a repeat.
        from terminal.market_data.pattern_flow_observer import NATIVE_PROBE_TURN_MS
        records, clock, contexts, released, observer, rest, patches = \
            self._native_pool_fixture(("BTCUSDT", "XRPUSDT"), capacity=1)
        try:
            with patches[0], patches[1], patches[2], patches[3]:
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertEqual(set(contexts), {"BTCUSDT"})
                self.assertEqual(observer._native_activity["BTCUSDT"], (clock[0], True))
                clock[0] += NATIVE_PROBE_TURN_MS
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertEqual(set(contexts), {"BTCUSDT"})
                self.assertEqual(released, [])
                clock[0] += 1
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertEqual(set(contexts), {"XRPUSDT"})
                self.assertEqual(released, ["BTCUSDT"])
                self.assertEqual(rest.requests, [])
        finally:
            observer.close()

    def test_native_pool_retains_actionable_host_past_warmup(self):
        from terminal.market_data.pattern_flow_observer import NATIVE_PROBE_TURN_MS
        records, clock, contexts, released, observer, rest, patches = \
            self._native_pool_fixture(("BTCUSDT", "XRPUSDT"), capacity=1)
        try:
            with patches[0], patches[1], patches[2], patches[3]:
                observer._sync_native_pool(tuple(records), clock[0])
                identity = observer._native_pool["BTCUSDT"][0]
                clock[0] += NATIVE_PROBE_TURN_MS
                # Exactly one pass: the recompute at the end of the next sync
                # clears this set again when no host proves actionable.
                observer._native_pool_actionable = {identity}
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertEqual(set(contexts), {"BTCUSDT"})
                self.assertEqual(released, [])
                self.assertEqual(rest.requests, [])
        finally:
            observer.close()

    def test_native_pool_retains_near_entry_box_host_past_warmup(self):
        # With another rotating seat available, near-entry Box retention
        # survives warm-up without any actionable trigger.
        from terminal.market_data.pattern_flow_observer import NATIVE_PROBE_TURN_MS
        records, clock, contexts, released, observer, rest, patches = \
            self._native_pool_fixture(("BTCUSDT", "XRPUSDT", "ETHUSDT"), capacity=2)
        box = records[0]
        box.signal_snapshot = {"pattern": "IKIGAI_BOX",
                               "source_box_candidate_id": "box-plan-1"}
        state = dict(box.robot_state)
        state["phase"] = "BOX_ENTRY_READY"
        box.robot_state = state
        capture_dir = tempfile.TemporaryDirectory()
        self.addCleanup(capture_dir.cleanup)
        observer._box_capture_path = Path(capture_dir.name) / "box.json"
        observer.bind_box_entry_callback(lambda *args, **kwargs: None)
        try:
            with patches[0], patches[1], patches[2], patches[3], patch.object(
                    observer, "_resolve_selected_box",
                    side_effect=lambda r, c: (r, 0, c)), patch(
                    "terminal.market_data.pattern_flow_observer.recent_box_window",
                    return_value=object()), patch(
                    "terminal.market_data.pattern_flow_observer.native_fixed_window_actionable",
                    return_value=False):
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertIn("BTCUSDT", contexts)
                self.assertNotIn(observer._native_pool["BTCUSDT"][0],
                                 observer._native_pool_actionable)
                clock[0] += NATIVE_PROBE_TURN_MS
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertIn("BTCUSDT", contexts)
                clock[0] += 1
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertEqual(set(contexts), {"BTCUSDT", "ETHUSDT"})
                self.assertNotIn("BTCUSDT", released)
                self.assertEqual(rest.requests, [])
        finally:
            observer.close()

    def test_native_pool_box_contention_reserves_a_rotating_seat(self):
        # The old policy held all eight Box sources indefinitely even when
        # none had a trigger. Exercise the real selection loop with a full
        # Box cohort, ten queued Wedges and one continuously actionable Box.
        from terminal.market_data.pattern_flow_observer import NATIVE_PROBE_TURN_MS
        flow = "terminal.market_data.pattern_flow_observer"
        boxes = tuple("BOX%dUSDT" % i for i in range(8))
        wedges = tuple("WEDGE%dUSDT" % i for i in range(10))
        records, clock, contexts, released, observer, rest, patches = \
            self._native_pool_fixture(boxes + wedges, capacity=8)
        for record in records[:8]:
            record.signal_snapshot = {"pattern": "IKIGAI_BOX"}
            record.robot_state = dict(record.robot_state, phase="BOX_ENTRY_READY")
        observer._box_capture_path = Path("unused-box.json")
        observer.bind_box_entry_callback(lambda *args, **kwargs: None)
        visited = set()
        try:
            with patches[0], patches[1], patches[2], patches[3], patch.object(
                    observer, "_resolve_selected_box",
                    side_effect=lambda r, c: (r, 0, c)), patch(
                    flow + ".recent_box_window", return_value=object()), patch(
                    flow + ".native_fixed_window_actionable", return_value=False):
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertEqual(set(contexts), set(boxes))
                # Simulate the single exact actionable identity at each
                # selection (the mocked detector itself remains false).
                identity = observer._native_pool[boxes[0]][0]
                clock[0] += 8000
                observer._native_pool_actionable = {identity}
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertEqual(set(contexts), set(boxes))  # warm-up intact
                for _ in range(100):
                    clock[0] += NATIVE_PROBE_TURN_MS
                    observer._native_pool_actionable = {identity}
                    observer._sync_native_pool(tuple(records), clock[0])
                    self.assertEqual(len(contexts), 8)
                    self.assertIn(boxes[0], contexts)
                    visited.update(contexts)
                self.assertTrue(set(wedges).issubset(visited), visited)
                self.assertNotIn(boxes[0], released)
                self.assertEqual(rest.requests, [])
        finally:
            observer.close()


    def test_native_box_liquidity_defers_only_proven_refusal_with_ready_peer(self):
        flow = "terminal.market_data.pattern_flow_observer"
        symbols = ("BTCUSDT", "ETHUSDT", "XRPUSDT")
        records, clock, contexts, released, observer, rest, patches = \
            self._native_pool_fixture(symbols, capacity=3)
        for record in records:
            record.signal_snapshot = {"pattern": "IKIGAI_BOX"}
            record.robot_state = dict(record.robot_state, phase="BOX_ENTRY_READY")
        observer._box_capture_path = Path("unused-box.json")
        observer.bind_box_entry_callback(lambda *args: None)
        hints = {
            symbols[0]: "box_liquidity_adverse_quote_break",
            symbols[1]: "box_liquidity_ready",
            symbols[2]: None,
        }

        def checkpoint(lease, detached, cached, **kwargs):
            record, epoch, context = lease
            identity = (record.candidate_id, record.state_revision,
                        record.snapshot_sha256, record.updated_at_ms, epoch)
            return identity, context, SimpleNamespace(symbol=context.symbol, generation=1)

        try:
            with patches[0], patches[1], patches[3], patch.object(
                    observer, "_resolve_selected_box", side_effect=lambda r, c: (r, 0, c)), patch.object(
                    observer, "_native_cursor_checkpoint", side_effect=checkpoint), patch(
                    flow + ".recent_box_window", return_value=(220000, 240000)), patch(
                    flow + ".native_fixed_window_actionable", return_value=True), patch(
                    flow + ".native_box_liquidity_hint",
                    side_effect=lambda record, *args, **kwargs: hints[record.symbol.value]):
                picked = []
                for _ in range(6):
                    selected = observer._sync_native_pool(tuple(records), clock[0])
                    picked.append(selected[0].symbol.value)
                    observer._native_pool_last = selected[0].candidate_id
                    clock[0] += 1
                self.assertEqual(picked.count(symbols[1]), 3)
                self.assertEqual(picked.count(symbols[2]), 3)
                self.assertNotIn(observer._native_pool[symbols[0]][0],
                                 observer._native_pool_actionable)
                self.assertEqual(released, [])
                self.assertEqual(rest.requests, [])
                # A formerly refused source is reconsidered immediately.
                hints[symbols[0]] = "box_liquidity_ready"
                picked = []
                for _ in range(6):
                    selected = observer._sync_native_pool(tuple(records), clock[0])
                    picked.append(selected[0].symbol.value)
                    observer._native_pool_last = selected[0].candidate_id
                    clock[0] += 1
                self.assertEqual(set(picked), set(symbols))
                # All-negative is not a permanent exclusion or new veto.
                hints.update({s: "box_liquidity_no_repeated_recovery" for s in symbols})
                selected = observer._sync_native_pool(tuple(records), clock[0])
                self.assertIsNotNone(selected)
                self.assertEqual(observer._native_pool_actionable, set())
                self.assertEqual(rest.requests, [])
                # The historical account never invokes the new PAPER hint.
                from terminal.domain.models import TradingAccountId
                with patch.object(observer, "_flow_account", TradingAccountId("simulation:test")), patch(
                        flow + ".native_box_liquidity_hint") as historical_hint:
                    selected = observer._sync_native_pool(tuple(records), clock[0])
                    self.assertIsNotNone(selected)
                    historical_hint.assert_not_called()
                    self.assertEqual(len(observer._native_pool_actionable), 3)
        finally:
            observer.close()

    def test_native_pool_never_reserves_a_seat_over_actionable_hosts(self):
        from terminal.market_data.pattern_flow_observer import NATIVE_PROBE_TURN_MS
        records, clock, contexts, released, observer, rest, patches = \
            self._native_pool_fixture(("BTCUSDT", "ETHUSDT", "XRPUSDT"), capacity=2)
        try:
            with patches[0], patches[1], patches[2], patches[3]:
                observer._sync_native_pool(tuple(records), clock[0])
                observer._native_pool_actionable = {
                    value[0] for value in observer._native_pool.values()}
                clock[0] += NATIVE_PROBE_TURN_MS
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertEqual(set(contexts), {"BTCUSDT", "ETHUSDT"})
                self.assertEqual(released, [])
                self.assertEqual(rest.requests, [])
        finally:
            observer.close()

    def test_native_pool_rotation_no_starvation_with_mixed_activity(self):
        # Owner CR 2026-12-22, multi-cycle check: across several rotation
        # cycles the fairness clock, not tape activity or candidate_id order,
        # must distribute native-source turns. BTC is permanently liquid;
        # sparse peers must receive equal bounded turns. Regression: equal
        # per-pass wall-clock stamps once resolved ties by candidate_id sort
        # order, locking a 50/50/25/25/25 share split instead of 40% each.
        flow = "terminal.market_data.pattern_flow_observer"
        symbols = ("BTCUSDT", "ETHUSDT", "XRPUSDT", "ADAUSDT", "SOLUSDT")
        records, clock, contexts, released, observer, rest, patches = \
            self._native_pool_fixture(symbols, capacity=2)
        turns = {symbol: 0 for symbol in symbols}
        try:
            with patches[0], patches[1], patches[2], patches[3], patch(
                    flow + ".NATIVE_PROBE_TURN_MS", 3600):
                for _ in range(120):
                    observer._sync_native_pool(tuple(records), clock[0])
                    for symbol in contexts:
                        turns[symbol] += 1
                    clock[0] += 1000
                shares = sorted(turns.values())
                self.assertGreaterEqual(shares[0], 44, turns)
                self.assertLessEqual(shares[-1], 52, turns)
                self.assertEqual(rest.requests, [])
        finally:
            observer.close()

    def test_native_pool_bounded_waiting_with_rotating_activity_hints(self):
        # Owner CR 2026-12-22: activity hints change every pass (a different
        # unwatched peer is "hot" each time, as idle REST probing reports).
        # The fairness queue must still bound every candidate's waiting time
        # between native-source turns; no hint pattern may reorder the queue.
        flow = "terminal.market_data.pattern_flow_observer"
        symbols = ("BTCUSDT", "ETHUSDT", "XRPUSDT", "ADAUSDT")
        records, clock, contexts, released, observer, rest, patches = \
            self._native_pool_fixture(symbols, capacity=2)
        turns = {symbol: 0 for symbol in symbols}
        last_seen = {symbol: None for symbol in symbols}
        max_gap = {symbol: 0 for symbol in symbols}
        try:
            with patches[0], patches[1], patches[2], patches[3], patch(
                    flow + ".NATIVE_PROBE_TURN_MS", 3600):
                for step in range(100):
                    hot = symbols[step % len(symbols)]
                    for symbol in symbols:
                        observer._native_activity[symbol] = (
                            clock[0], symbol == hot)
                    observer._sync_native_pool(tuple(records), clock[0])
                    for symbol in contexts:
                        turns[symbol] += 1
                        if last_seen[symbol] is not None:
                            max_gap[symbol] = max(
                                max_gap[symbol], step - last_seen[symbol])
                        last_seen[symbol] = step
                    clock[0] += 1000
                for symbol in symbols:
                    max_gap[symbol] = max(
                        max_gap[symbol], 99 - last_seen[symbol])
                shares = sorted(turns.values())
                self.assertGreaterEqual(shares[0], 42, turns)
                self.assertLessEqual(shares[-1], 58, turns)
                self.assertTrue(all(gap <= 10 for gap in max_gap.values()),
                                max_gap)
                self.assertEqual(rest.requests, [])
        finally:
            observer.close()

    def test_native_rest_activity_capped_prefix_is_not_sparse(self):
        now = 240_000
        symbol = "ADAUSDT"
        cases = (
            ("old_sparse", (114532,), False),
            ("bracketed_active", (21000, 15000, 1590), True),
            ("capped_recent_half_only", tuple(i * 9 for i in range(1, 1001)), None),
            ("capped_both_halves", tuple(i * 15 for i in range(1, 1001)), True),
            ("capped_stale", tuple(6000 + i * 13 for i in range(1, 1001)), False),
            ("capped_bracketed", tuple(i * 22 for i in range(1, 1001)), True),
            ("empty", (), False),
        )
        for name, ages, expected in cases:
            with self.subTest(case=name):
                rest = _REST({"retCode": 0, "time": now, "result": {
                    "category": "linear", "list": [
                        {"symbol": symbol, "time": str(now - age)} for age in ages
                    ],
                }}, {}, {})
                observer = PatternFlowObserver(
                    SimpleNamespace(), rest, "unused", clock_ms=lambda: now,
                    get_candidates=lambda: ())
                observer.bind_native_monitor_selection(lambda candidates: ())
                try:
                    observer._native_activity_candidates = (symbol,)
                    observer._probe_native_activity()
                    self.assertIs(observer._native_activity[symbol][1], expected)
                    self.assertEqual(len(rest.requests), 1)
                    self.assertEqual(rest.requests[0][1]["limit"], 1000)
                    observer._probe_native_activity()
                    self.assertEqual(len(rest.requests), 1)
                finally:
                    observer.close()

    def test_native_capped_rest_activity_yields_one_sparse_lease_only(self):
        from terminal.market_data.pattern_flow_observer import RECENT_BOX_WINDOW_MS
        symbols = ("BTCUSDT", "ETHUSDT", "XRPUSDT", "ADAUSDT")
        records, clock, contexts, released, observer, rest, patches = \
            self._native_pool_fixture(symbols, capacity=2)

        def response(symbol, step):
            return {"retCode": 0, "time": clock[0], "result": {
                "category": "linear", "list": [
                    {"symbol": symbol, "time": str(clock[0] - i * step)}
                    for i in range(1, 1001)
                ],
            }}

        try:
            with patches[0], patches[1], patches[2], patches[3]:
                observer._sync_native_pool(tuple(records), clock[0])
                original = contexts.copy()
                clock[0] += RECENT_BOX_WINDOW_MS + 4000
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertIs(observer._native_activity["BTCUSDT"][1], True)
                self.assertIs(observer._native_activity["ETHUSDT"][1], False)

                rest.recent = response("XRPUSDT", 9)
                observer._probe_native_activity()
                self.assertIsNone(observer._native_activity["XRPUSDT"][1])
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertEqual(released, [])
                self.assertEqual(set(contexts), set(original))

                clock[0] += 8000
                rest.recent = response("ADAUSDT", 15)
                observer._probe_native_activity()
                self.assertIs(observer._native_activity["ADAUSDT"][1], True)
                observer._sync_native_pool(tuple(records), clock[0])
                self.assertEqual(released, ["ETHUSDT"])
                self.assertEqual(set(contexts), {"BTCUSDT", "ADAUSDT"})
                self.assertIs(contexts["BTCUSDT"], original["BTCUSDT"])
                self.assertEqual(len(rest.requests), 2)
        finally:
            observer.close()

    def test_native_activity_invalid_response_is_unknown_and_probe_shares_cadence(self):
        clock = [240_000]
        rest = _REST({"retCode": 1}, {}, {})
        observer = PatternFlowObserver(SimpleNamespace(), rest, "unused",
                                       clock_ms=lambda: clock[0], get_candidates=lambda: ())
        observer.bind_native_monitor_selection(lambda candidates: ())
        try:
            observer._native_activity_candidates = ("ADAUSDT",)
            observer._last_recent_request_ms = clock[0] - 7999
            observer._probe_native_activity()
            self.assertEqual(rest.requests, [])
            clock[0] += 1
            observer._probe_native_activity()
            self.assertEqual(observer._native_activity["ADAUSDT"], (clock[0], None))
            self.assertEqual(len(rest.requests), 1)
            self.assertEqual(observer._last_recent_request_ms, clock[0])
        finally:
            observer.close()

    def test_native_print_wakeup_coalesces_and_retains_rest_cadence(self):
        # Virtual monotonic and wall clocks: same ingress burst, one pass
        # at the first bounded idle/REST slot rather than the next 8s poll.
        elapsed = [0.0]
        observer = PatternFlowObserver(
            SimpleNamespace(), _REST({}, {}, {}), "unused",
            clock_ms=lambda: 240_000 + int(elapsed[0] * 1000),
            get_candidates=lambda: (),
        )
        observer.bind_native_monitor_selection(lambda candidates: ())
        observer._native_wakeup_bound = True
        observer._hub.unbind_native_flow_wakeup = lambda event: None
        def wait(delay):
            elapsed[0] += delay
            return observer._stop.is_set()
        try:
            with patch("terminal.market_data.pattern_flow_observer.time.monotonic",
                       side_effect=lambda: elapsed[0]), patch.object(
                    observer._stop, "wait", side_effect=wait):
                for _ in range(100):
                    observer._native_wakeup.set()
                self.assertTrue(observer._wait_for_pass(8.0))
                self.assertEqual(elapsed[0], 1.0)
                self.assertFalse(observer._native_wakeup.is_set())
                self.assertEqual(observer._native_stage_counts["event_wakeup"], 1)
                observer._last_recent_request_ms = observer._clock()
                observer._native_wakeup.set()
                # A pending burst is not another REST budget. It cannot
                # accelerate the following pass before the 8s shared slot.
                self.assertTrue(observer._wait_for_pass(8.0))
                self.assertEqual(elapsed[0], 9.0)
                self.assertEqual(observer._native_stage_counts["event_wakeup"], 1)
                observer._native_wakeup.set()
                observer._stop.set()
                self.assertFalse(observer._wait_for_pass(8.0))
            self.assertEqual(observer._rest.requests, [])
        finally:
            observer.close()

    def test_native_wakeup_no_events_keeps_original_poll(self):
        observer = PatternFlowObserver(
            SimpleNamespace(unbind_native_flow_wakeup=lambda event: None),
            _REST({}, {}, {}), "unused", get_candidates=lambda: (),
        )
        observer.bind_native_monitor_selection(lambda candidates: ())
        observer._native_wakeup_bound = True
        try:
            with patch.object(observer._native_wakeup, "wait", return_value=False) as wait:
                self.assertTrue(observer._wait_for_pass(8.0))
                wait.assert_called_once_with(8.0)
            self.assertNotIn("event_wakeup", observer._native_stage_counts)
        finally:
            observer.close()

    def test_native_pool_cadence_excludes_work_without_catch_up_or_early_rest(self):
        clock = [180_000]
        observer = PatternFlowObserver(
            SimpleNamespace(list_contexts=lambda: ()), _REST({}, {}, {}),
            "unused", clock_ms=lambda: clock[0], get_candidates=lambda: (),
        )
        observer.bind_native_monitor_selection(lambda candidates: ())
        delays = []
        def wait(delay):
            delays.append(delay)
            return len(delays) == 3
        def work(*, include_recent):
            self.assertTrue(include_recent)
            if len(delays) == 1:
                observer._last_recent_request_ms = 181_000
                clock[0] = 183_000
            else:
                observer._last_recent_request_ms = 189_000
                clock[0] = 198_000
        try:
            with patch.object(observer._stop, "wait", side_effect=wait), patch.object(
                    observer, "once", side_effect=work), patch(
                    "terminal.market_data.pattern_flow_observer.time.monotonic",
                    side_effect=(0, 3, 9, 18)):
                observer._run()
            self.assertEqual(delays, [8.0, 6.0, 8.0])
            # An independently called legacy pass also obeys the shared
            # request interval in pool mode, before even reading contexts.
            clock[0] = 196_999
            with patch.object(observer._hub, "list_contexts", side_effect=AssertionError):
                self.assertEqual(observer._certify_closed_window((), 180_000, None), 0)
            self.assertEqual(observer._attempted, set())
            self.assertEqual(observer._rest.requests, [])
        finally:
            observer.close()

    def test_selected_native_pool_warms_independently_and_serves_ready_peer(self):
        self._selected_native_pool_ready_peer(competing_flat=False)

    def test_selected_native_pool_skips_complete_nonaccelerating_box_window(self):
        self._selected_native_pool_ready_peer(competing_flat=True)

    def test_native_pool_real_liquidity_discriminator_advances_qualified_join(self):
        # Same exact two windows, one REST turn. Disable only the hint to
        # reconstruct the previous scheduling behavior, not the owner gates.
        for use_hint in (False, True):
            with self.subTest(use_hint=use_hint):
                self._selected_native_pool_ready_peer(
                    competing_flat=False, both_ready=True, competing_adverse=True,
                    use_liquidity_hint=use_hint)

    def test_selected_native_pool_turn_advances_only_after_rest_attempt(self):
        self._selected_native_pool_ready_peer(competing_flat=False, both_ready=True)

    def test_selected_native_pool_accepts_receipts_arriving_during_detach(self):
        self._selected_native_pool_ready_peer(
            competing_flat=False, both_ready=True, clock_during_detach=True)

    def test_native_refusal_writer_failure_does_not_change_ready_peer(self):
        self._selected_native_pool_ready_peer(competing_flat=True, witness_io_failure=True)

    def test_native_refusal_omits_raw_book_without_losing_decision(self):
        with patch("terminal.market_data.pattern_flow_observer.NATIVE_REFUSAL_MAX_BOOK_FRAMES", 0):
            self._selected_native_pool_ready_peer(competing_flat=True, expect_raw_omitted=True)

    def _selected_native_pool_ready_peer(self, *, competing_flat, both_ready=False,
                                         clock_during_detach=False, witness_io_failure=False,
                                         expect_raw_omitted=False, competing_adverse=False,
                                         use_liquidity_hint=True):
        from copy import deepcopy
        from dataclasses import replace
        from terminal.market_data.passive_box_replay import (
            recent_box_window, native_fixed_window_actionable,
        )
        from tests.test_sustained_absorption import L200WindowTests

        fixture = L200WindowTests()
        first, source1, _, recent1, _, now = fixture.recent_fixture()
        later, raw2, _, recent2, window2, next_now = fixture.recent_fixture(
            day_offset=0 if competing_flat or both_ready else 8000)
        later.candidate_id = "box-robot-2"
        later.symbol = SimpleNamespace(value="ETHUSDT")
        later.signal_snapshot["identity"]["symbol"] = "ETHUSDT"
        later.snapshot_sha256 = "b" * 64
        source2 = deepcopy(raw2)
        source2["tape"]["symbol"] = "ETHUSDT"
        source2["subscription_acks"] = {key.replace("BTCUSDT", "ETHUSDT"): value
                                        for key, value in source2["subscription_acks"].items()}
        for _, frame in source2["book_frames"]:
            frame["topic"] = frame["topic"].replace("BTCUSDT", "ETHUSDT")
            frame["data"]["s"] = "ETHUSDT"
        for row in recent2["result"]["list"]:
            row["symbol"] = "ETHUSDT"
        if competing_adverse:
            # The exact adverse frozen bid-band break from the shared metric
            # regression. Preserve trade acceleration and the independent REST
            # tape. The final book recovers but the window remembers the break.
            frames = list(source2["book_frames"])
            levels = ["100", "99", "98", "97", "96"]
            collapse = [[p, "0"] for p in levels] + [["95", "10"]]
            recover = [["95", "0"]] + [[p, "10"] for p in levels]
            for i, bids in ((3, collapse), (4, recover)):
                received, frame = frames[i]
                frames[i] = (received, {**frame, "data": {**frame["data"], "b": bids}})
            source2["book_frames"] = tuple(frames)
        cold = {**source2, "book_frames": tuple(row for row in source2["book_frames"] if row[0] <= now),
                "tape": {**source2["tape"], "prints": tuple(p for p in source2["tape"]["prints"]
                                                         if p.received_at_ms <= now)}}
        self.assertTrue(cold["book_frames"])
        if competing_flat:
            # Complete, fresh, independently bracketable window, but no
            # price progression in the intended LONG direction.
            source2["tape"]["prints"] = tuple(
                replace(print_, price=Decimal("100")) for print_ in source2["tape"]["prints"])
            for row in recent2["result"]["list"]:
                row["price"] = "100"
            cold = source2
        elif both_ready:
            cold = source2
        else:
            self.assertLess(len(cold["book_frames"]), len(source2["book_frames"]))
        contexts = {symbol: SimpleNamespace(symbol=symbol) for symbol in ("BTCUSDT", "ETHUSDT")}
        snapshots = {"BTCUSDT": source1, "ETHUSDT": cold}
        leases, released, callbacks = set(), [], []
        clock = [now]
        if clock_during_detach:
            clock[0] = max(received for received, _ in source2["book_frames"]) - 1
            self.assertLess(clock[0], now)
        def detach(ctx):
            if clock_during_detach:
                # The first snapshot contains a receipt that arrived during
                # this pass, after the initial cohort decision timestamp.
                clock[0] = now
            return snapshots[ctx.symbol]
        def subscribe(symbol):
            leases.add(symbol)
            return contexts[symbol]
        def release(symbol):
            released.append(symbol)
            leases.discard(symbol)
        hub = SimpleNamespace(flow_only_capacity=2, subscribe_flow_only=subscribe,
            release_flow_only=release, promote_flow_research_book=lambda ctx, rolling=False: True,
            private_passive_wedge_snapshot=detach,
            retain_box_flow_for_promotion=lambda ctx, expires_at_ms: True,
            release_box_flow_handoff=lambda ctx: None,
            list_contexts=lambda: ())
        records = [later, first]  # colder source has first policy priority
        rest = _REST(recent2 if both_ready and not (competing_adverse and use_liquidity_hint)
                     else recent1, None, None)
        capture_dir = tempfile.TemporaryDirectory()
        self.addCleanup(capture_dir.cleanup)
        witness = Path(capture_dir.name) / "native-refusal.json"
        legacy = Path(capture_dir.name) / "box.json"
        legacy_slots = [legacy] + [legacy.with_name(f"box.{i:02d}.json") for i in range(1, 16)]
        for slot in legacy_slots:
            slot.write_bytes(b"existing private evidence")
        observer = PatternFlowObserver(hub, rest, "unused", clock_ms=lambda: clock[0],
            get_candidates=lambda: tuple(records), box_capture_path=legacy,
            native_refusal_capture_path=witness if competing_flat else None)
        observer.bind_box_entry_callback(lambda host, epoch: callbacks.append((host.candidate_id, epoch)))
        observer.bind_native_monitor_selection(lambda candidates: tuple(r.candidate_id for r in candidates))
        def hosts(_db, _now, *, candidate_id=None):
            return tuple((record, 2) for record in records if record.candidate_id == candidate_id)
        archive_turns = []
        def legacy_archive(*args):
            archive_turns.append((len(rest.requests), len(callbacks)))
            self.assertFalse(witness.exists(), "witness publication must follow the trade pass")
        from contextlib import nullcontext
        failure = (patch("terminal.market_data.pattern_flow_observer.os.replace",
                         side_effect=OSError("diagnostic disk failure"))
                   if witness_io_failure else nullcontext())
        old_choice = (patch("terminal.market_data.pattern_flow_observer.native_box_liquidity_hint",
                            return_value=None)
                      if competing_adverse and not use_liquidity_hint else nullcontext())
        try:
            with patch("terminal.market_data.pattern_flow_observer.read_box_capture_hosts", side_effect=hosts), patch.object(
                    observer, "_save_box_capture", side_effect=legacy_archive), failure, old_choice:
                if competing_adverse:
                    from terminal.market_data.passive_box_replay import native_box_liquidity_hint
                    self.assertEqual(observer.once(include_recent=True), 0)
                    chosen = first if use_liquidity_hint else later
                    skipped = later if use_liquidity_hint else first
                    self.assertEqual(callbacks, [(chosen.candidate_id, 2)])
                    self.assertEqual(len(rest.requests), 1)
                    self.assertEqual(rest.requests[0][1]["symbol"], chosen.symbol.value)
                    self.assertEqual(archive_turns, [(1, 1)])
                    self.assertEqual(released, [])
                    self.assertEqual(leases, {"BTCUSDT", "ETHUSDT"})
                    for record, source in ((first, source1), (later, source2)):
                        cursor = observer._native_pool[record.symbol.value][2][2]
                        window = recent_box_window(record, source, cursor, decision_ms=now)
                        self.assertIsNotNone(window)
                        self.assertTrue(native_fixed_window_actionable(
                            record, source, window=window, decision_ms=now))
                        self.assertEqual(native_box_liquidity_hint(
                            record, source, cursor, window=window, decision_ms=now),
                            "box_liquidity_ready" if record is first
                            else "box_liquidity_adverse_quote_break")
                    receipt = observer.get_box_recent(chosen)
                    self.assertIsNotNone(receipt)
                    self.assertIsNone(observer.get_box_recent(skipped))
                    self.assertIs(receipt.absorption.observation.adverse_quote_break,
                                  not use_liquidity_hint)
                    if use_liquidity_hint:
                        self.assertTrue(receipt.absorption.observation.repeated_recovery_observed)
                        self.assertTrue(receipt.print_transition.buy_wave_accelerating)
                    self.assertFalse(receipt.source_complete)
                    self.assertFalse(receipt.trading_authorized)
                    return
                if both_ready:
                    # Warming or a deferred native turn must not count as a
                    # REST attempt (for example when OPEN management wins).
                    for _ in range(2):
                        chosen = observer._sync_flow_probe(tuple(records))
                        self.assertEqual(chosen[0].candidate_id, later.candidate_id)
                    self.assertIsNone(observer._native_pool_last)
                    self.assertEqual(rest.requests, [])
                    self.assertEqual(archive_turns, [])
                    self.assertEqual(observer.once(include_recent=True), 0)
                    self.assertEqual(callbacks, [(later.candidate_id, 2)])
                    self.assertEqual(len(rest.requests), 1)
                    self.assertEqual(archive_turns, [(1, 1)],
                                     "archive must follow REST and owner notification")
                    self.assertEqual(rest.requests[0][1]["symbol"], "ETHUSDT")
                    self.assertEqual(observer._native_pool_last, later.candidate_id)
                    self.assertTrue(observer.pin_box_recent_for_entry(later))
                    pin = observer._box_entry_pin
                    # The pinned host may change revision or leave the selected
                    # cohort during promotion. Do not release its original source.
                    records[:] = [first]
                    identity, context, _ = observer._native_pool["BTCUSDT"]
                    observer._native_pool["BTCUSDT"] = identity, context, None
                    self.assertIsNone(observer._sync_flow_probe(tuple(records)))
                    self.assertIsNotNone(observer._native_pool["BTCUSDT"][2])
                    self.assertIs(observer._box_entry_pin, pin)
                    self.assertIsNotNone(observer.get_pinned_box_recent(later))
                    self.assertEqual(released, [])
                    self.assertEqual(len(rest.requests), 1)
                    self.assertEqual(callbacks, [(later.candidate_id, 2)])
                    observer.release_box_entry_pin()
                    records[:] = [later, first]
                    chosen = observer._sync_flow_probe(tuple(records))
                    self.assertEqual(chosen[0].candidate_id, first.candidate_id)
                    self.assertEqual(len(rest.requests), 1)
                    self.assertEqual(released, [])
                    return
                self.assertEqual(observer.once(include_recent=True), 0)
                self.assertEqual(callbacks, [(first.candidate_id, 2)])
                self.assertEqual(leases, {"BTCUSDT", "ETHUSDT"})
                self.assertEqual(released, [])
                self.assertEqual(len(rest.requests), 1)
                self.assertIsNotNone(observer.get_box_recent(first))
                self.assertIsNone(observer.get_box_recent(later))
                cursor = observer._native_pool["ETHUSDT"][2][2]
                if competing_flat:
                    # Prove the peer was skipped by the existing necessary
                    # impulse predicate, NOT because it lacked source data.
                    self.assertEqual(recent_box_window(later, source2, cursor, decision_ms=now), window2)
                    self.assertFalse(native_fixed_window_actionable(
                        later, source2, window=window2, decision_ms=now))
                    self.assertFalse(observer._native_refusal_due(now))
                    self.assertTrue(observer._native_refusal_due(now + 60_000))
                    self.assertIsNone(observer._native_refusal_pending)
                    self.assertEqual(archive_turns, [(1, 1)])
                    if witness_io_failure:
                        self.assertFalse(witness.exists())
                        self.assertEqual(set(Path(capture_dir.name).iterdir()), set(legacy_slots))
                    else:
                        receipt = json.loads(witness.read_text())
                        self.assertEqual(receipt["candidate_id"], later.candidate_id)
                        self.assertEqual(receipt["state_revision"], later.state_revision)
                        self.assertEqual(receipt["snapshot_sha256"], later.snapshot_sha256)
                        self.assertEqual(receipt["decision_ms"], now)
                        self.assertEqual((receipt["start_ms"], receipt["end_ms"]), window2)
                        self.assertEqual(receipt["reason"], "fixed_trigger_absent")
                        self.assertTrue(any("mask_" in label for label in receipt["diagnostic_labels"]))
                        self.assertEqual(receipt["authority"], "OBSERVATION_ONLY")
                        self.assertFalse(receipt["source_complete"])
                        self.assertFalse(receipt["trading_authorized"])
                        expected_prints = [p.trade_id for p in source2["tape"]["prints"]
                                           if window2[0] <= p.timestamp_ms < window2[1]]
                        self.assertEqual([p["trade_id"] for p in receipt["prints"]], expected_prints)
                        if expect_raw_omitted:
                            self.assertIsNone(receipt["raw_book_frames"])
                    for slot in legacy_slots:
                        self.assertEqual(slot.read_bytes(), b"existing private evidence")
                    self.assertEqual(rest.requests[0][1]["symbol"], "BTCUSDT")
                else:
                    snapshots["ETHUSDT"] = source2
                    clock[0] = next_now
                    rest.recent = recent2
                    self.assertEqual(observer.once(include_recent=True), 0)
                    self.assertEqual(callbacks, [(first.candidate_id, 2), (later.candidate_id, 2)])
                    self.assertEqual(len(rest.requests), 2)
                    self.assertEqual(rest.requests[-1][1]["symbol"], "ETHUSDT")
                    self.assertIs(observer._native_pool["ETHUSDT"][2][2], cursor)
                    self.assertEqual(released, [])
                    self.assertIsNotNone(observer.get_box_recent(later))
                    self.assertIsNone(observer.get_box_recent(first))
                records[:] = [later]
                observer.once()
                self.assertEqual(released, ["BTCUSDT"])
                self.assertEqual(leases, {"ETHUSDT"})
        finally:
            observer.close()
        self.assertEqual(leases, set())

    def test_capture_only_wedge_subscribes_without_robot_or_rest_evidence(self):
        """Independent Wedge diagnostic never certifies or changes admission."""
        requests = []
        context = SimpleNamespace(
            capture_book=True, book_frames=[],
            impulse_observation=SimpleNamespace(
                snapshot=lambda: {"prints": (), "invalid_frames": 0},
            ),
        )

        def subscribe(symbol, *, capture_book=False):
            requests.append(("subscribe", symbol, capture_book))
            return context

        hub = SimpleNamespace(
            subscribe_flow_only=subscribe,
            release_flow_only=lambda symbol: requests.append(("release", symbol)),
        )
        existing_open = _candidate(phase="OPEN")
        existing_open.status = "OPEN"
        existing_open.symbol = SimpleNamespace(value="ETHUSDT")
        other = _candidate(phase="BOX_ENTRY_READY")
        other.signal_snapshot = {"pattern": "IKIGAI_BOX"}
        other.symbol = SimpleNamespace(value="XRPUSDT")
        wedge = _candidate(phase="WAITING_BREAKOUT")
        wedge.updated_at_ms = 100_000
        wedge.snapshot_sha256 = "a" * 64
        candidates = [existing_open, other, wedge]
        rest = _REST(None, None, None)
        observer = PatternFlowObserver(
            hub, rest, "unused", clock_ms=lambda: 180_100,
            get_candidates=lambda: tuple(candidates),
            wedge_capture_path=Path("wedge-diagnostic-test.json"),
            capture_only=True,
        )
        try:
            self.assertEqual(observer.once(), 0)
            self.assertEqual(requests, [("subscribe", "BTCUSDT", True)])
            self.assertEqual(rest.requests, [])
            self.assertEqual(observer._receipts, {})
            self.assertEqual(observer._attempted, set())
            # Removing the sole eligible Wedge releases just our probe.
            candidates.clear()
            self.assertEqual(observer.once(), 0)
            self.assertEqual(requests[-1], ("release", "BTCUSDT"))
        finally:
            observer.close()

    def test_capture_only_rearms_book_for_new_same_symbol_host(self):
        """A later approved Wedge cannot inherit an earlier host's L2 lease."""
        calls = []

        def subscribe(symbol, *, capture_book=False):
            calls.append(("subscribe", symbol, capture_book))
            return SimpleNamespace(
                capture_book=True,
                book_frames=[],
                impulse_observation=SimpleNamespace(snapshot=lambda: {
                    "prints": (), "invalid_frames": 0,
                }),
            )

        hub = SimpleNamespace(
            subscribe_flow_only=subscribe,
            release_flow_only=lambda symbol: calls.append(("release", symbol)),
        )
        original = _candidate(phase="WAITING_BREAKOUT")
        original.updated_at_ms = 100_000
        original.snapshot_sha256 = "a" * 64
        candidates = [original]
        observer = PatternFlowObserver(
            hub, _REST(None, None, None), "unused",
            clock_ms=lambda: 180_100,
            get_candidates=lambda: tuple(candidates),
            wedge_capture_path=Path("unused-research-only.json"),
            capture_only=True,
        )
        try:
            self.assertEqual(observer.once(), 0)
            self.assertEqual(calls, [("subscribe", "BTCUSDT", True)])
            self.assertEqual(observer.once(), 0)
            self.assertNotIn(("release", "BTCUSDT"), calls)
            replacement = _candidate(phase="WAITING_BREAKOUT")
            replacement.candidate_id = "new-approved-wedge"
            replacement.updated_at_ms = 110_000
            replacement.snapshot_sha256 = "b" * 64
            candidates[:] = [replacement]
            self.assertEqual(observer.once(), 0)
            self.assertEqual(
                calls[-2:],
                [("release", "BTCUSDT"), ("subscribe", "BTCUSDT", True)],
            )
            self.assertEqual(observer._receipts, {})
        finally:
            observer.close()

    def test_capture_only_uses_existing_protected_ingress_and_rotates_host(self):
        """The full protected context never receives a second book owner."""
        calls = []
        protected = SimpleNamespace(symbol="BTCUSDT")  # no research book attrs
        views = []

        def begin(symbol):
            calls.append(("begin-protected", symbol))
            view = SimpleNamespace(
                capture_book=True, book_frames=[],
                impulse_observation=SimpleNamespace(snapshot=lambda: {
                    "prints": (), "invalid_frames": 0,
                }),
            )
            views.append(view)
            return view

        hub = SimpleNamespace(
            subscribe_flow_only=lambda symbol, *, capture_book=False: (
                calls.append(("reuse-full", symbol, capture_book)) or protected
            ),
            begin_protected_research_capture=begin,
            end_protected_research_capture=lambda symbol: calls.append(
                ("end-protected", symbol)
            ),
            release_flow_only=lambda symbol: calls.append(
                ("release-passive", symbol)
            ),
        )
        original = _candidate(phase="WAITING_BREAKOUT")
        original.updated_at_ms = 100_000
        original.snapshot_sha256 = "a" * 64
        candidates = [original]
        rest = _REST(None, None, None)
        observer = PatternFlowObserver(
            hub, rest, "unused", clock_ms=lambda: 180_100,
            get_candidates=lambda: tuple(candidates),
            wedge_capture_path=Path("unused-protected-capture.json"),
            capture_only=True,
        )
        try:
            self.assertEqual(observer.once(), 0)
            self.assertEqual(calls, [
                ("reuse-full", "BTCUSDT", True),
                ("begin-protected", "BTCUSDT"),
            ])
            self.assertEqual(len(views), 1)
            replacement = _candidate(phase="WAITING_BREAKOUT")
            replacement.candidate_id = "replacement-host"
            replacement.updated_at_ms = 110_000
            replacement.snapshot_sha256 = "b" * 64
            candidates[:] = [replacement]
            self.assertEqual(observer.once(), 0)
            self.assertEqual(calls[-4:], [
                ("end-protected", "BTCUSDT"),
                ("release-passive", "BTCUSDT"),
                ("reuse-full", "BTCUSDT", True),
                ("begin-protected", "BTCUSDT"),
            ])
            self.assertEqual(len(views), 2)
            self.assertEqual(rest.requests, [])
            self.assertEqual(observer._receipts, {})
            self.assertEqual(observer._attempted, set())
            self.assertFalse(hasattr(protected, "book_frames"))
        finally:
            observer.close()
        self.assertEqual(calls[-2:], [
            ("end-protected", "BTCUSDT"),
            ("release-passive", "BTCUSDT"),
        ])

    def test_wedge_capture_requires_postapproval_snapshot_and_exact_host(self):
        """A prior candidate's L2 snapshot may not become today's proof."""
        receipt = make_dataclass(
            "TestReceipt", [("received_at_ms", int), ("trade_id", str)],
        )(105_000, "print-1")
        frames = [
            (90_000, {"type": "snapshot", "topic": "orderbook.200.BTCUSDT"}),
            (110_000, {"type": "delta", "topic": "orderbook.200.BTCUSDT"}),
        ]
        context = SimpleNamespace(
            capture_book=True, book_frames=frames,
            impulse_observation=SimpleNamespace(snapshot=lambda: {
                "prints": (receipt,), "invalid_frames": 0, "generation": 0,
            }),
        )
        approved = _candidate(phase="WAITING_BREAKOUT")
        approved.updated_at_ms = 100_000
        approved.snapshot_sha256 = "a" * 64
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "private-book.json"
            observer = PatternFlowObserver(
                SimpleNamespace(), _REST(None, None, None), "unused",
                clock_ms=lambda: 120_000,
                get_candidates=lambda: (approved,),
                wedge_capture_path=destination, capture_only=True,
            )
            try:
                observer._save_wedge_capture(approved, context)
                self.assertFalse(destination.exists(), "old book snapshot rejected")
                # A new snapshot received after approval is eligible.
                frames[0] = (101_000, frames[0][1])
                observer._save_wedge_capture(approved, context)
                self.assertTrue(destination.exists())
                with destination.open(encoding="utf-8") as source:
                    body = json.load(source)
                self.assertEqual(
                    [entry[0] for entry in body["book_frames"]],
                    [101_000, 110_000],
                )
                self.assertEqual(body["candidate_id"], approved.candidate_id)
                self.assertFalse(body["source_complete"])
                self.assertFalse(body["trading_authorized"])
                destination.unlink()
                # A different immutable host snapshot with same id/revision
                # cannot borrow the original approved candidate's book.
                foreign = SimpleNamespace(**vars(approved))
                foreign.snapshot_sha256 = "b" * 64
                observer._save_wedge_capture(foreign, context)
                self.assertFalse(destination.exists(), "foreign snapshot rejected")
            finally:
                observer.close()

    def test_wedge_diagnostic_flag_alone_never_enables_robot_flow(self):
        with patch.dict(os.environ, {
            "BYBITSCANNER_WEDGE_CAPTURE_PAPER": "1",
            PATTERN_FLOW_PAPER_OPT_IN: "0",
            IMPULSE_EARLY_PAPER_OPT_IN: "1",
        }, clear=True):
            self.assertFalse(pattern_flow_enabled())
            self.assertFalse(impulse_early_paper_enabled())

    def test_renewed_stop_campaign_reads_only_current_cached_certificate(self):
        """One existing observer, zero network/DB queries or trading decisions."""
        from terminal.application.robot_admission import RobotReentryAdmissionRequest
        from tests.test_robot_pattern_flow_overlay import (
            PostBreakoutImpulsePriorityResearchTests, certificate,
        )

        host = PostBreakoutImpulsePriorityResearchTests._host()
        source_snapshot = {"generation": 0, "invalid_frames": 0}
        context = _Context(source_snapshot)
        rest = _REST(None, None, None)
        observer = PatternFlowObserver(
            SimpleNamespace(list_contexts=lambda: (context,)),
            rest, "unused",
            clock_ms=lambda: 180_100,
            get_candidates=lambda: (host,),
        )
        proposal = RobotReentryAdmissionRequest(
            campaign_id="verified-campaign-1", direction="LONG",
            frozen_thesis_sha256="a" * 64,
            reserved_risk_usdt=Decimal("3"),
            previous_stop_exec_id="durable-stop-exec-1",
            confirmed_at_ms=60_000,
            strategy_confirmation_proven=True,
        )
        try:
            # Same cache and generation that the ordinary entry observer uses.
            observer._receipts[host.candidate_id] = (
                certificate(), context.impulse_observation, 0,
            )
            decision = observer.reentry_research(
                host, proposal, previous_stop_at_ms=30_000,
            )
            self.assertEqual(decision.outcome, "REENTRY_IMPULSE_RESEARCH")
            self.assertFalse(decision.trading_authorized)
            # The post-STOP pattern can be confirmed, yet the first of the
            # two closed M1 flow windows can still precede that confirmation.
            from dataclasses import replace

            later = replace(proposal, confirmed_at_ms=120_000)
            self.assertEqual(
                observer.reentry_research(
                    host, later, previous_stop_at_ms=90_000,
                ).outcome, "WAIT_SOURCE",
            )
            # Reconnected market stream invalidates the exact cached receipt.
            source_snapshot["generation"] = 1
            self.assertEqual(
                observer.reentry_research(
                    host, proposal, previous_stop_at_ms=30_000,
                ).outcome, "WAIT_SOURCE",
            )
            self.assertEqual(rest.requests, [])
        finally:
            observer.close()

    def test_open_wedge_management_progress_across_minutes_with_native_ready(self):
        # Seven stable OPEN hosts exceed the six existing closed-M1 turns.
        # Test scheduling in isolation; exact source certification is covered
        # separately by the real fading-source and native entry regressions.
        clock = [PatternFlowSourceTests.CLOSE + 5_000]
        hosts, contexts = [], []
        for i in range(7):
            host = _candidate(phase="OPEN")
            host.status = "OPEN"
            host.candidate_id = f"open-{i}"
            host.symbol = SimpleNamespace(value=f"COIN{i}USDT")
            context = _Context({})
            context.symbol = host.symbol.value
            def snapshot():
                closed = clock[0] // 60_000 * 60_000
                return {"generation": 0, "invalid_frames": 0, "prints": (
                    SimpleNamespace(trade_id="previous", timestamp_ms=closed - 90_000),
                    SimpleNamespace(trade_id="current", timestamp_ms=closed - 30_000),
                )}
            context.impulse_observation = SimpleNamespace(snapshot=snapshot)
            hosts.append(host)
            contexts.append(context)
        native = _candidate()
        native.candidate_id = "native-ready"
        observer = PatternFlowObserver(
            SimpleNamespace(list_contexts=lambda: tuple(contexts)),
            _REST({}, {}, {}), "unused", clock_ms=lambda: clock[0],
            get_candidates=lambda: tuple(hosts) + (native,),
        )
        observer._boundary_selected = (native,)
        def native_turn():
            observer._last_recent_request_ms = clock[0]
            return 0
        try:
            with patch.object(observer, "_sync_flow_probe", return_value=None), patch.object(
                    observer, "recent_once", side_effect=native_turn) as native_pass, patch(
                    "terminal.market_data.pattern_flow_observer.certified_snapshot",
                    return_value=None):
                start = PatternFlowSourceTests.CLOSE
                for offset in (5_000, 13_000, 21_000, 29_000, 37_000, 45_000):
                    clock[0] = start + offset
                    observer.once(include_recent=True)
                first = [params["symbol"] for url, params in observer._rest.requests
                         if url.endswith("/recent-trade")]
                self.assertEqual(first, [host.symbol.value for host in hosts[:6]])
                self.assertEqual(len(observer._rest.requests), 18)
                clock[0] = start + 53_000
                observer.once(include_recent=True)
                native_pass.assert_called_once()
                clock[0] = start + 65_000
                observer.once(include_recent=True)
                self.assertEqual(observer._rest.requests[-3][1]["symbol"],
                                 hosts[6].symbol.value)
                self.assertEqual(len(observer._rest.requests), 21)
        finally:
            observer._boundary_selected = None
            observer.close()

    def test_open_wedge_certifies_source_only_fade_on_same_candidate(self):
        """Open trade gets completed source facts, not a fresh trade signal."""
        observed, recent, previous, current = PatternFlowSourceTests.fading_source()
        host = _candidate()
        host.status = "OPEN"
        # The real post-fill Robot persists phase OPEN, and legacy
        # trade fixtures need not persist a duplicated state.pattern.
        host.robot_state["phase"] = "OPEN"
        context = _Context(observed)
        rest = _REST(recent, previous, current)
        observer = PatternFlowObserver(
            SimpleNamespace(list_contexts=lambda: (context,)),
            rest, "unused",
            clock_ms=lambda: PatternFlowSourceTests.CLOSE + 5_000,
            get_candidates=lambda: (host,),
        )
        try:
            self.assertEqual(observer.once(), 1)
            evidence = observer.get(host)
            self.assertIsNotNone(evidence)
            self.assertEqual(evidence.candidate_id, host.candidate_id)
            self.assertEqual(evidence.state_revision, host.state_revision)
            self.assertEqual(evidence.direction, "LONG")
            self.assertTrue(evidence.source_complete)
            self.assertFalse(evidence.transition.buy_wave_accelerating)
            self.assertEqual(len(rest.requests), 3)
            host.status = "INVALIDATED"
            self.assertEqual(observer.once(), 0)
        finally:
            observer.close()

    def test_early_preview_observes_subminute_wave_without_entry_authority(self):
        from terminal.market_data.impulse_observation import PublicTradeObservation
        now = 1_800_030
        source = PublicTradeObservation("BTCUSDT")
        for i, (age, side, price, size) in enumerate((
            (27_000, "Sell", "100", "1"),
            (23_000, "Sell", "99", "1"),
            (14_000, "Buy", "99", "1"),
            (1_000, "Buy", "102", "3"),
        )):
            event_ms = now - age
            self.assertTrue(source.observe({
                "topic": "publicTrade.BTCUSDT",
                "data": [{
                    "i": f"early-{i}", "s": "BTCUSDT", "T": event_ms,
                    "seq": i + 1, "S": side, "p": price, "v": size,
                }],
            }, received_at_ms=event_ms + 25))
        context = _Context({})
        context.impulse_observation = source
        rest = _REST(None, None, None)
        observer = PatternFlowObserver(
            SimpleNamespace(list_contexts=lambda: (context,)), rest, "unused",
            clock_ms=lambda: now, get_candidates=lambda: (_candidate(),),
        )
        try:
            preview = observer.early_preview(_candidate())
            self.assertIsNotNone(preview)
            self.assertEqual(preview.candidate_id, "pattern-1")
            self.assertEqual(preview.state_revision, 4)
            self.assertEqual(preview.known_at_ms, now)
            self.assertEqual(preview.transport_generation, 0)
            self.assertEqual(preview.transition.known_at_ms, now)
            self.assertTrue(preview.transition.buy_wave_accelerating)
            self.assertTrue(preview.gap_or_truncation)
            self.assertEqual(len(preview.window_sha256), 64)
            self.assertFalse(preview.source_complete)
            self.assertFalse(preview.trading_authorized)
            self.assertEqual(rest.requests, [])
            self.assertFalse(match_existing_pattern_flow(
                ExistingPatternEntryScope(
                    "pattern-1", "BTCUSDT", "Falling Wedge", "LONG", 4,
                    "APPROVED", "RETEST_DETECTED",
                ), preview, now_ms=now,
            ))
            # No modification of the closed-M1 certified cache or entry gate.
            self.assertIsNone(observer.get(_candidate()))
            # Sub-minute flow is observable while an approved Wedge or
            # L-shape is still waiting; this never upgrades entry eligibility.
            for pattern, phase, direction, frozen in (
                ("Falling Wedge", "WAITING_BREAKOUT", "LONG",
                 {"pattern": "Falling Wedge"}),
                ("Falling Wedge", "WAITING_RETEST", "LONG",
                 {"pattern": "Falling Wedge"}),
                ("Rising Wedge", "WAITING_BREAKOUT", "SHORT",
                 {"pattern": "Rising Wedge"}),
                ("Rising Wedge", "WAITING_RETEST", "SHORT",
                 {"pattern": "Rising Wedge"}),
                ("L-shape", "L_SHAPE_WAITING_RETEST", "LONG",
                 {"pattern": "L-shape", "l_shape": {"direction": "LONG"}}),
            ):
                with self.subTest(pattern=pattern, phase=phase):
                    host = _candidate(direction=direction, phase=phase)
                    host.signal_snapshot = frozen
                    self.assertIsNone(existing_pattern_entry_scope(host))
                    early = observer.early_preview(host)
                    self.assertIsNotNone(early)
                    self.assertEqual((early.candidate_id, early.state_revision),
                                     ("pattern-1", 4))
                    self.assertEqual(early.direction, direction)
                    self.assertEqual(early.known_at_ms, now)
                    self.assertFalse(early.source_complete)
                    self.assertFalse(early.trading_authorized)
                    self.assertIsNone(observer.get(host))
                    self.assertFalse(match_existing_pattern_flow(
                        ExistingPatternEntryScope(
                            host.candidate_id, "BTCUSDT", pattern, direction,
                            host.state_revision, "APPROVED", phase,
                        ), early, now_ms=now,
                    ))
            self.assertEqual(rest.requests, [])
            source.mark_gap()
            self.assertIsNone(observer.early_preview(_candidate()))
        finally:
            observer.close()

    def test_early_preview_rejects_missing_receipts_stale_source_and_nonhost(self):
        from terminal.market_data.impulse_observation import PublicTradeObservation
        now = 1_800_030
        source = PublicTradeObservation("BTCUSDT")
        context = _Context({})
        context.impulse_observation = source
        clock = [now]
        observer = PatternFlowObserver(
            SimpleNamespace(list_contexts=lambda: (context,)),
            _REST(None, None, None), "unused",
            clock_ms=lambda: clock[0], get_candidates=lambda: (_candidate(),),
        )
        try:
            for i, age in enumerate((23_000, 1_000)):
                self.assertTrue(source.observe({
                    "topic": "publicTrade.BTCUSDT",
                    "data": [{
                        "i": f"early-{i}", "s": "BTCUSDT", "T": now - age,
                        "seq": i + 1, "S": "Buy", "p": "100", "v": "1",
                    }],
                }))  # receipt missing: event timestamp is not causal proof
            self.assertIsNone(observer.early_preview(_candidate()))
            source.mark_gap()
            for i, age in enumerate((23_000, 1_000)):
                event_ms = now - age
                self.assertTrue(source.observe({
                    "topic": "publicTrade.BTCUSDT",
                    "data": [{
                        "i": f"again-{i}", "s": "BTCUSDT", "T": event_ms,
                        "seq": i + 1, "S": "Buy", "p": "100", "v": "1",
                    }],
                }, received_at_ms=event_ms + 20))
            self.assertIsNotNone(observer.early_preview(_candidate()))
            for bad in (
                SimpleNamespace(**{**vars(_candidate()), "status": "OPEN"}),
                SimpleNamespace(**{**vars(_candidate()),
                    "signal_snapshot": {"pattern": "Double Top"}}),
                SimpleNamespace(**{**vars(_candidate()),
                    "robot_state": {"direction": "SHORT", "phase": "RETEST_DETECTED"}}),
                SimpleNamespace(**{**vars(_candidate()),
                    "robot_state": {"direction": "LONG", "phase": "EXPIRED_AT_APEX"}}),
                # Valid warm-up phase is still not enough without frozen
                # direction and exact supported host-pattern identity.
                _candidate(direction="SHORT", phase="WAITING_BREAKOUT"),
                SimpleNamespace(**{**vars(_candidate(phase="WAITING_RETEST")),
                    "signal_snapshot": {"pattern": "Rising Wedge"}}),
                SimpleNamespace(**{**vars(_candidate(phase="L_SHAPE_WAITING_RETEST")),
                    "signal_snapshot": {"pattern": "L-shape"}}),
                SimpleNamespace(**{**vars(_candidate(phase="L_SHAPE_WAITING_RETEST")),
                    "signal_snapshot": {"pattern": "L-shape",
                                        "l_shape": {"direction": "SHORT"}}}),
                SimpleNamespace(**{**vars(_candidate(phase="WAITING_RETEST")),
                    "signal_snapshot": {"pattern": "MIRROR",
                                        "mirror_entry": {"direction": "LONG"}}}),
            ):
                self.assertIsNone(observer.early_preview(bad))
            context.trade_bootstrap_complete = False
            self.assertIsNone(observer.early_preview(_candidate()))
            context.trade_bootstrap_complete = True
            clock[0] += 6_100
            self.assertIsNone(observer.early_preview(_candidate()))
        finally:
            observer.close()

    def test_coverage_audit_proves_missing_source_without_auto_subscribing(self):
        observed, recent, previous, current = PatternFlowSourceTests.source()
        now = PatternFlowSourceTests.CLOSE + 5_000
        # A valid canonical candidate with no publicTrade subscription is
        # UNKNOWN, not a certified flow or an invitation to subscribe.
        absent = _candidate()
        absent.symbol = SimpleNamespace(value="ETHUSDT")
        with_source = _candidate()
        result = source_coverage_audit(
            (absent, with_source), (_Context(observed),), now_ms=now,
        )
        counts = result["counts"]
        self.assertEqual(counts["approved_exact_scope"], 2)
        self.assertEqual(counts["missing_subscription"], 1)
        self.assertEqual(counts["window_present_needs_rest_parity"], 1)
        self.assertEqual(counts["buffer_at_limit"], 0)
        self.assertFalse(result["source_complete"])
        self.assertFalse(result["trading_authorized"])
        # No raw IDs, trade prints, symbol names or order authority leak.
        self.assertNotIn("BTCUSDT", str(result))
        self.assertNotIn("ETHUSDT", str(result))

    def test_capacity_and_unready_are_distinct_from_complete_source(self):
        observed, *_ = PatternFlowSourceTests.source()
        clock = PatternFlowSourceTests.CLOSE + 5_000
        first = source_coverage_audit(
            (_candidate(),), (_Context(observed),), now_ms=clock,
        )
        self.assertEqual(
            first["counts"]["window_present_needs_rest_parity"], 1,
        )
        # Buffer capacity can mask the previous closed minute; never
        # treat a full 512-print buffer as complete 2-minute history.
        from terminal.market_data.impulse_observation import ObservedPrint
        filled = dict(observed)
        filled["prints"] = tuple(
            ObservedPrint(
                f"trade-{i}", PatternFlowSourceTests.CLOSE - 30_000,
                i, "Buy", Decimal("100"), Decimal("1"),
            ) for i in range(512)
        )
        saturated = source_coverage_audit(
            (_candidate(),), (_Context(filled),), now_ms=clock,
        )
        self.assertEqual(saturated["counts"]["buffer_at_limit"], 1)
        self.assertEqual(saturated["counts"]["missing_two_closed_minutes"], 1)
        self.assertEqual(saturated["counts"]["window_present_needs_rest_parity"], 0)
        unready = _Context(observed)
        unready.trades_subscription_state = "CONNECTING"
        diagnostic = source_coverage_audit(
            (_candidate(),), (unready,), now_ms=clock,
        )
        self.assertEqual(diagnostic["counts"]["unready_subscription"], 1)
        self.assertEqual(diagnostic["counts"]["buffer_at_limit"], 0)

    def test_approved_pattern_warms_one_passive_trade_only_context(self):
        from terminal.market_data.hub import MarketDataHub
        from tests.test_terminal_market_data_hub import _Registry, _context
        observed, recent, previous, current = PatternFlowSourceTests.source()
        hub = MarketDataHub(_Registry(), _context,
                            connection_factory=lambda *_a, **_k: None)
        record = _candidate()
        observer = PatternFlowObserver(
            hub, _REST(recent, previous, current), "unused",
            clock_ms=lambda: PatternFlowSourceTests.CLOSE + 5_000,
            get_candidates=lambda: (record,),
        )
        try:
            self.assertEqual(observer.once(), 0)
            self.assertEqual(hub.list_contexts(), ())
            self.assertEqual(len(hub.list_flow_contexts()), 1)
            flow = hub.list_flow_contexts()[0]
            self.assertEqual(flow.symbol, "BTCUSDT")
            self.assertEqual(flow.impulse_observation.snapshot()["buffer_capacity"], 1000)
            self.assertFalse(flow.trade_bootstrap_complete)
            self.assertEqual(observer.source_coverage()["counts"]["unready_subscription"], 1)
        finally:
            observer.close()
            self.assertEqual(hub.list_flow_contexts(), ())
            hub.close()

    def test_wedge_and_l_shape_warm_before_retest_without_rest_or_orders(self):
        """Warm historical prints at canonical WAITING states, not just at entry."""
        from terminal.market_data.hub import MarketDataHub
        from tests.test_terminal_market_data_hub import _Registry, _context
        observed, recent, previous, current = PatternFlowSourceTests.source()
        phases = (
            ("Falling Wedge", "WAITING_BREAKOUT"),
            ("Rising Wedge", "WAITING_RETEST"),
            ("L-shape", "L_SHAPE_WAITING_RETEST"),
        )
        for pattern, phase in phases:
            with self.subTest(pattern=pattern, phase=phase):
                hub = MarketDataHub(_Registry(), _context,
                                    connection_factory=lambda *_a, **_k: None)
                record = _candidate(phase=phase)
                record.signal_snapshot = {"pattern": pattern}
                rest = _REST(recent, previous, current)
                observer = PatternFlowObserver(
                    hub, rest, "unused",
                    clock_ms=lambda: PatternFlowSourceTests.CLOSE + 5_000,
                    get_candidates=lambda: (record,),
                )
                try:
                    self.assertEqual(observer.once(), 0)
                    self.assertEqual(hub.list_contexts(), ())
                    self.assertEqual(len(hub.list_flow_contexts()), 1)
                    self.assertEqual(hub.list_flow_contexts()[0].symbol, "BTCUSDT")
                    self.assertEqual(rest.requests, [])
                    self.assertIsNone(observer.get(record))
                finally:
                    observer.close()
                    self.assertEqual(hub.list_flow_contexts(), ())
                    hub.close()

    def test_dual_opt_in_prioritizes_proven_early_wedge_without_displacing_open(self):
        """One passive lease must not be lost to lexical pre-breakout order."""
        from robot_entry_flow_evidence import canonical_host_breakout_known_at_ms

        now = PatternFlowSourceTests.CLOSE + 5_000
        early = _candidate(phase="WAITING_RETEST")
        early.candidate_id = "z-early"
        early.signal_snapshot = {
            "pattern": "Falling Wedge",
            "geometry": {
                "upper_line": {"slope": -1, "intercept": 200},
                "lower_line": {"slope": -0.5, "intercept": 145},
                "apex": {"index": 110, "valid_intersection": True},
                "current_index": 100,
            },
            "scanner_geometry_cursor": {
                "version": "1.0", "timeframe": "1",
                "geometry_index": 100,
                "source_candle_time_ms": PatternFlowSourceTests.CLOSE - 120_000,
            },
        }
        early.robot_state = {
            "state_version": "1.0", "pattern": "Falling Wedge",
            "phase": "WAITING_RETEST", "direction": "LONG",
            "geometry_cursor": 101, "breakout_index": 101,
            "retest_index": None,
        }
        self.assertEqual(canonical_host_breakout_known_at_ms(early),
                         PatternFlowSourceTests.CLOSE)
        warm = _candidate(phase="WAITING_BREAKOUT")
        warm.candidate_id = "a-warm"
        warm.symbol.value = "ETHUSDT"
        retest = _candidate()
        retest.candidate_id = "b-retest"
        retest.symbol.value = "SOLUSDT"
        opened = _candidate(phase="OPEN")
        opened.status = "OPEN"
        opened.candidate_id = "c-open"
        opened.symbol.value = "XRPUSDT"

        for flags, candidates, expected in (
            ({PATTERN_FLOW_PAPER_OPT_IN: "1"}, (warm, early, retest), "SOLUSDT"),
            ({PATTERN_FLOW_PAPER_OPT_IN: "1"}, (warm, early), "ETHUSDT"),
            ({PATTERN_FLOW_PAPER_OPT_IN: "1", IMPULSE_EARLY_PAPER_OPT_IN: "1"},
             (warm, early, retest), "BTCUSDT"),
            ({PATTERN_FLOW_PAPER_OPT_IN: "1", IMPULSE_EARLY_PAPER_OPT_IN: "1"},
             (warm, early, retest, opened), "XRPUSDT"),
        ):
            with self.subTest(flags=flags, expected=expected):
                calls = []
                def subscribe(symbol):
                    calls.append(("subscribe", symbol))
                    return object()
                hub = SimpleNamespace(
                    subscribe_flow_only=subscribe,
                    release_flow_only=lambda symbol: calls.append(("release", symbol)),
                )
                with patch.dict(os.environ, flags, clear=True):
                    observer = PatternFlowObserver(
                        hub, _REST(None, None, None), "unused",
                        clock_ms=lambda: now, get_candidates=lambda: candidates,
                    )
                try:
                    observer._sync_flow_probe(candidates)
                    self.assertEqual(calls, [("subscribe", expected)])
                    self.assertEqual(observer._receipts, {})
                finally:
                    observer.close()
                self.assertEqual(calls[-1], ("release", expected))

    def test_native_equal_priority_hosts_rotate_without_shortening_recent_window(self):
        from terminal.market_data.pattern_flow_observer import NATIVE_PROBE_TURN_MS
        now = [PatternFlowSourceTests.CLOSE + 5_000]
        first = _candidate(phase="WAITING_BREAKOUT")
        first.candidate_id = "a-wedge"
        second = _candidate(phase="L_SHAPE_WAITING_RETEST")
        second.candidate_id = "b-l-shape"
        second.signal_snapshot = {"pattern": "L-shape"}
        second.symbol.value = "ETHUSDT"
        third = _candidate(phase="RETEST_DETECTED")
        third.candidate_id = "c-mirror"
        third.signal_snapshot = {"pattern": "MIRROR"}
        third.symbol.value = "SOLUSDT"
        opened = _candidate(phase="OPEN")
        opened.status = "OPEN"
        opened.symbol.value = "XRPUSDT"
        calls = []
        context = object()
        def subscribe(symbol):
            calls.append(("subscribe", symbol))
            return context
        hub = SimpleNamespace(
            subscribe_flow_only=subscribe,
            release_flow_only=lambda symbol: calls.append(("release", symbol)),
        )
        candidates = (third, second, first)
        observer = PatternFlowObserver(hub, _REST(None, None, None), "unused",
                                       clock_ms=lambda: now[0], get_candidates=lambda: candidates)
        try:
            observer.bind_wedge_flow(lambda *_: False)
            observer.bind_l_shape_flow(lambda *_: False)
            observer.bind_mirror_flow(lambda *_: False)
            with patch.object(observer, "_boundary_scope",
                              side_effect=lambda r, _: ("LONG",) if r.status == "APPROVED" else ()), patch.object(
                    observer, "_observe_selected_boundary", return_value=None):
                observer._sync_flow_probe(candidates)
                self.assertEqual(observer._flow_probe_symbol, "BTCUSDT")
                now[0] += NATIVE_PROBE_TURN_MS - 1
                first.state_revision += 1
                observer._sync_flow_probe(tuple(reversed(candidates)))
                self.assertEqual(observer._flow_probe_symbol, "BTCUSDT")
                now[0] += 1
                observer._sync_flow_probe(candidates)
                self.assertEqual(observer._flow_probe_symbol, "ETHUSDT")
                now[0] += NATIVE_PROBE_TURN_MS
                observer._sync_flow_probe(candidates)
                self.assertEqual(observer._flow_probe_symbol, "SOLUSDT")
                # A pinned wave cannot lose its original retained context to rotation.
                receipt = SimpleNamespace(end_ms=now[0])
                observer._boundary_entry_pin = (third, ((receipt,), context))
                before = list(calls)
                observer._sync_flow_probe(candidates)
                self.assertEqual(calls, before)
                self.assertEqual(observer._flow_probe_symbol, "SOLUSDT")
                observer._boundary_entry_pin = None
                now[0] += NATIVE_PROBE_TURN_MS
                observer._sync_flow_probe(candidates)
                self.assertEqual(observer._flow_probe_symbol, "BTCUSDT")
                # Open-position fade observation keeps the existing priority.
                observer._sync_flow_probe(candidates + (opened,))
                self.assertEqual(observer._flow_probe_symbol, "XRPUSDT")
                # At most one passive subscription, even on priority changes.
                live = set()
                for action, symbol in calls:
                    if action == "subscribe":
                        live.add(symbol)
                    else:
                        live.remove(symbol)
                    self.assertLessEqual(len(live), 1)
        finally:
            observer._boundary_entry_pin = None
            observer.close()

    def test_unknown_or_terminal_patterns_never_warm_trade_subscription(self):
        from terminal.market_data.hub import MarketDataHub
        from tests.test_terminal_market_data_hub import _Registry, _context
        observed, recent, previous, current = PatternFlowSourceTests.source()
        for pattern, phase in (
            ("IMPULSE_FLOW", "WAITING_RETEST"),
            ("L-shape", "WAITING_RETEST"),
            ("Falling Wedge", "EXPIRED_AT_APEX"),
            ("IKIGAI_BOX", "BOX_PLAN_ONLY"),
            # Legacy APPROVED standalone DT/DB cannot consume a flow topic
            # after #1153 made both reversal patterns auxiliary-only.
            ("Double Top", "RETEST_DETECTED"),
            ("Double Bottom", "RETEST_DETECTED"),
        ):
            with self.subTest(pattern=pattern, phase=phase):
                hub = MarketDataHub(_Registry(), _context,
                                    connection_factory=lambda *_a, **_k: None)
                record = _candidate(phase=phase)
                record.signal_snapshot = {"pattern": pattern}
                rest = _REST(recent, previous, current)
                observer = PatternFlowObserver(
                    hub, rest, "unused",
                    clock_ms=lambda: PatternFlowSourceTests.CLOSE + 5_000,
                    get_candidates=lambda: (record,),
                )
                try:
                    self.assertEqual(observer.once(), 0)
                    self.assertEqual(hub.list_flow_contexts(), ())
                    self.assertEqual(rest.requests, [])
                finally:
                    observer.close()
                    hub.close()

    def test_opt_in_is_explicit_and_default_off(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(pattern_flow_enabled())
        for value in ("", "0", "true", "yes", "2"):
            with self.subTest(value=value):
                self.assertFalse(pattern_flow_enabled({PATTERN_FLOW_PAPER_OPT_IN: value}))
        self.assertTrue(pattern_flow_enabled({PATTERN_FLOW_PAPER_OPT_IN: "1"}))

    def test_early_entry_requires_two_independent_exact_paper_opt_ins(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(impulse_early_paper_enabled())
        self.assertFalse(impulse_early_paper_enabled({
            PATTERN_FLOW_PAPER_OPT_IN: "1",
        }))
        self.assertFalse(impulse_early_paper_enabled({
            IMPULSE_EARLY_PAPER_OPT_IN: "1",
        }))
        for value in ("", "0", "true", "yes", "2"):
            with self.subTest(value=value):
                self.assertFalse(impulse_early_paper_enabled({
                    PATTERN_FLOW_PAPER_OPT_IN: "1",
                    IMPULSE_EARLY_PAPER_OPT_IN: value,
                }))
                self.assertFalse(impulse_early_paper_enabled({
                    PATTERN_FLOW_PAPER_OPT_IN: value,
                    IMPULSE_EARLY_PAPER_OPT_IN: "1",
                }))
        self.assertTrue(impulse_early_paper_enabled({
            PATTERN_FLOW_PAPER_OPT_IN: "1",
            IMPULSE_EARLY_PAPER_OPT_IN: "1",
        }))

    def test_certified_tape_is_bound_to_existing_candidate_no_signal_or_order(self):
        observed, recent, previous, current = PatternFlowSourceTests.source()
        ctx = _Context(observed)
        rest = _REST(recent, previous, current)
        clock = lambda: PatternFlowSourceTests.CLOSE + 5_000
        observer = PatternFlowObserver(
            SimpleNamespace(list_contexts=lambda: (ctx,)), rest, "unused",
            clock_ms=clock, get_candidates=lambda: (_candidate(),),
        )
        self.assertEqual(observer.once(), 1)
        receipt = observer.get(_candidate())
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt.candidate_id, "pattern-1")
        self.assertEqual(len(rest.requests), 3)
        self.assertEqual(observer.once(), 0)
        self.assertEqual(len(rest.requests), 3)
        scope = ExistingPatternEntryScope(
            "pattern-1", "BTCUSDT", "Falling Wedge", "LONG", 4,
            "APPROVED", "RETEST_DETECTED",
        )
        self.assertTrue(match_existing_pattern_flow(scope, receipt, now_ms=clock()))
        observer.close()

    def test_recent_box_observer_reuses_selected_lease_without_waiting_for_m1(self):
        from tests.test_sustained_absorption import L200WindowTests

        record, detached, cursor, recent, window, now = L200WindowTests().recent_fixture()
        ctx = _Context(detached["tape"])
        snapshots = [detached]
        rest = _REST(recent, None, None)
        clock = [now]
        observer = PatternFlowObserver(
            SimpleNamespace(list_contexts=lambda: (ctx,),
                            private_passive_wedge_snapshot=lambda context: snapshots[0]),
            rest, "unused", clock_ms=lambda: clock[0],
            get_candidates=lambda: (record,), box_capture_path=Path("unused-box.json"),
        )
        try:
            with patch("terminal.market_data.pattern_flow_observer.read_box_capture_hosts",
                       return_value=((record, 2),)) as hosts:
                self.assertFalse(observer.recent_once())
                self.assertEqual(rest.requests, [])
                self.assertIsNotNone(observer._advance_box_cursor(
                    (record, 2, ctx), detached, decision=now))
                self.assertTrue(observer.recent_once())
                result = observer.get_box_recent(record)
                self.assertIsNotNone(result)
                self.assertEqual(result.end_ms, window[1])
                self.assertFalse(result.trading_authorized)
                self.assertEqual(len(rest.requests), 1)
                self.assertFalse(observer.recent_once())
                self.assertEqual(len(rest.requests), 1)
                snapshots[0] = {**detached, "book_epoch": detached["book_epoch"] + 1}
                self.assertIsNone(observer.get_box_recent(record))
                snapshots[0] = detached
                record.state_revision += 1
                self.assertIsNone(observer.get_box_recent(record))
                record.state_revision -= 1
                clock[0] = window[1] + 5001
                self.assertIsNone(observer.get_box_recent(record))
                clock[0] = now + 8000
                hosts.return_value = ()
                self.assertFalse(observer.recent_once())
                self.assertEqual(len(rest.requests), 1)
        finally:
            observer.close()

    def test_triangle_normal_paper_flow_binding_and_dispatch_cleanup(self):
        from unittest.mock import Mock, patch
        from terminal.runtime.paper_runtime import PaperRuntime
        from terminal.domain.models import Symbol, TradingAccountId
        from terminal.market_data.models import BookHealth
        from robot_state_machine import triangle_flow_bounds

        runtime = object.__new__(PaperRuntime)
        runtime._paper_account_id = TradingAccountId("paper")
        runtime._robot_command_dispatcher = None
        runtime._box_impulse_paper_enabled = False
        runtime._box_impulse_observer = None
        runtime._triangle_impulse_observer = None
        runtime._robot_breakout_monitor = Mock()
        observer = Mock()
        # This is the exact binding invoked by ordinary paper_http_server
        # composition when the existing shared flow is enabled, independent
        # of Box's separate strategy switch.
        runtime.bind_robot_pattern_flow_observer(
            observer.get, box_impulse_source_current=observer.box_impulse_source_current,
            box_impulse_observer=observer,
        )
        observer.bind_triangle_flow.assert_called_once_with(
            triangle_flow_bounds, runtime._robot_breakout_monitor.on_triangle_impulse_observation)
        observer.bind_wedge_flow.assert_called_once_with(
            runtime._robot_breakout_monitor.on_wedge_impulse_observation)
        runtime._robot_breakout_monitor.bind_wedge_native_first_entry.assert_called_once_with()
        observer.bind_l_shape_flow.assert_called_once_with(
            runtime._robot_breakout_monitor.on_l_shape_impulse_observation)
        runtime._robot_breakout_monitor.bind_l_shape_native_first_entry.assert_called_once_with()
        observer.bind_box_entry_callback.assert_not_called()
        self.assertIs(runtime._triangle_impulse_observer, observer)
        runtime.store = SimpleNamespace(is_owned_by_current_thread=lambda: False)
        runtime._robot_command_dispatcher = Mock()
        runtime._box_impulse_coverage_ready = Mock(return_value=True)
        runtime._shadow_protection_health = Mock(
            side_effect=lambda: runtime._shadow_protection_health.call_count > 1,
        )
        runtime._prepare_autopilot_daily_marks = Mock(return_value={})
        runtime._instrument_provider = Mock(return_value=object())
        runtime._arm_robot_entry_coverage = Mock(return_value=True)
        runtime._release_robot_entry_coverage = Mock()
        runtime._streamed_book = Mock(return_value=SimpleNamespace(health=BookHealth.READY))
        observer.pin_triangle_recent_for_entry.return_value = True
        observer.get_pinned_triangle_recent.return_value = SimpleNamespace(end_ms=1000)
        record = SimpleNamespace(symbol=Symbol("BTCUSDT"), trading_account_id=runtime._paper_account_id)
        with patch("terminal.runtime.paper_runtime.time.time", return_value=2):
            runtime._robot_command_dispatcher.return_value = None
            with self.assertLogs("terminal.runtime.paper_runtime", level="INFO") as logs:
                self.assertIsNone(runtime._dispatch_triangle_impulse_entry(record, 7))
            self.assertEqual(logs.output, [
                "INFO:terminal.runtime.paper_runtime:ROBOT_BOUNDARY_ENTRY_REJECT reason=OWNER_RESULT_NONE",
            ])
            observer.release_triangle_entry_pin.assert_called_once_with()
            runtime._release_robot_entry_coverage.assert_called_once_with("BTCUSDT")
            self.assertEqual(runtime._robot_command_dispatcher.call_count, 1)
            self.assertEqual(runtime._shadow_protection_health.call_count, 2)
            observer.release_triangle_entry_pin.reset_mock()
            runtime._release_robot_entry_coverage.reset_mock()
            committed = object()
            runtime._robot_command_dispatcher.return_value = committed
            self.assertIs(runtime._dispatch_triangle_impulse_entry(record, 7), committed)
            observer.release_triangle_entry_pin.assert_not_called()
            runtime._release_robot_entry_coverage.assert_not_called()
            # An ambiguous serialized-owner failure must not disarm a
            # potentially committed ENTRY or claim it was never created.
            runtime._robot_command_dispatcher.side_effect = RuntimeError("owner response lost")
            with self.assertRaisesRegex(RuntimeError, "owner response lost"):
                runtime._dispatch_triangle_impulse_entry(record, 7)
            observer.release_triangle_entry_pin.assert_not_called()
            runtime._release_robot_entry_coverage.assert_not_called()
            runtime._robot_command_dispatcher.side_effect = None
            observer.pin_triangle_recent_for_entry.return_value = False
            with self.assertLogs("terminal.runtime.paper_runtime", level="INFO") as logs:
                self.assertIsNone(runtime._dispatch_triangle_impulse_entry(record, 7))
            self.assertEqual(logs.output, [
                "INFO:terminal.runtime.paper_runtime:ROBOT_BOUNDARY_ENTRY_REJECT reason=DISPATCH_PIN_REFUSED",
            ])
            self.assertEqual(runtime._robot_command_dispatcher.call_count, 3)
            observer.pin_wedge_recent_for_entry.return_value = True
            observer.get_pinned_wedge_recent.return_value = SimpleNamespace(end_ms=1000)
            runtime._robot_command_dispatcher.return_value = None
            self.assertIsNone(runtime._dispatch_wedge_impulse_entry(record, 7))
            observer.release_wedge_entry_pin.assert_called_once_with()
            observer.release_triangle_entry_pin.assert_not_called()
            self.assertEqual(runtime._robot_command_dispatcher.call_count, 4)
            runtime._robot_command_dispatcher.return_value = committed
            self.assertIs(runtime._dispatch_wedge_impulse_entry(record, 7), committed)
            observer.release_wedge_entry_pin.assert_called_once_with()
            self.assertEqual(runtime._robot_command_dispatcher.call_count, 5)

            # A newly armed symbol is not owner-dispatched until the existing
            # protection-ingress health proof becomes true. Expiry remains
            # fail-closed instead of weakening that proof for a sparse feed.
            observer.pin_triangle_recent_for_entry.return_value = True
            runtime._shadow_protection_health.side_effect = lambda: False
            dispatched = runtime._robot_command_dispatcher.call_count
            deadline_clock = iter((2, 7))
            with patch("terminal.runtime.paper_runtime.time.time",
                       side_effect=lambda: next(deadline_clock, 7)), patch(
                    "terminal.runtime.paper_runtime.time.sleep"), self.assertLogs(
                        "terminal.runtime.paper_runtime", level="INFO") as logs:
                self.assertIsNone(runtime._dispatch_triangle_impulse_entry(record, 7))
            self.assertEqual(logs.output, [
                "INFO:terminal.runtime.paper_runtime:ROBOT_BOUNDARY_ENTRY_REJECT "
                "reason=DISPATCH_COVERAGE_DEADLINE",
            ])
            self.assertEqual(runtime._robot_command_dispatcher.call_count, dispatched)

    def test_boundary_commit_refusal_collects_reason_without_order_or_io(self):
        from contextlib import nullcontext
        from terminal.application.triangle_impulse_entry import commit_triangle_impulse_entry
        store = SimpleNamespace(
            in_robot_admission_transaction=lambda: False,
            robot_admission_transaction=nullcontext,
            get_robot_candidate=lambda _: None,
        )
        def forbidden(*_args, **_kwargs):
            self.fail("missing candidate must refuse before any other operation")
        rejection = []
        result = commit_triangle_impulse_entry(
            store, candidate_id="missing", expected_revision=1,
            expected_ready_version=1, get_pinned_receipt=forbidden,
            get_book=forbidden, coverage_ready=forbidden, tick_size=None,
            daily_marks=forbidden, clock_ms=forbidden, create_entry=forbidden,
            rejection=rejection,
        )
        self.assertIsNone(result)
        self.assertEqual(rejection, ["COMMIT_CANDIDATE_OR_REVISION"])

    def test_wedge_uses_same_selected_recent_lease_without_triangle_authority(self):
        from copy import deepcopy
        from robot_state_machine import initialize_state
        from scanner_geometry_cursor import (
            build_scanner_geometry_cursor_anchor, project_frozen_geometry_to_robot_1m,
        )
        from tests.test_sustained_absorption import L200WindowTests
        from terminal.domain.models import Symbol, TradingAccountId
        record, original, _, recent, window, now = L200WindowTests().recent_fixture()
        record.symbol = Symbol(record.symbol.value)
        record.trading_account_id = TradingAccountId("paper")
        geometry = {
            "current_index": 100,
            "upper_line": {"slope": -2, "intercept": 303},
            "lower_line": {"slope": -1, "intercept": 200},
            "apex": {"index": 103, "price": 97, "valid_intersection": True},
        }
        source_ms = 1_500_000
        record.signal_snapshot = {
            "pattern": "Falling Wedge", "symbol": record.symbol.value,
            "geometry": geometry, "scanner_source_timeframe": "5",
            "scanner_source_candle_time_ms": source_ms, "robot_handoff_ready": True,
            "robot_geometry": project_frozen_geometry_to_robot_1m(geometry, source_timeframe="5"),
            "scanner_geometry_cursor": build_scanner_geometry_cursor_anchor(
                geometry_index=100, source_candle_time_ms=source_ms, timeframe="1"),
        }
        record.robot_state, _ = initialize_state({
            "status": "APPROVED", "timeframe": "1", "signal_snapshot": record.signal_snapshot,
        })
        frames = deepcopy(original["book_frames"])
        frames[-3][1]["data"]["b"] = [["101.5", "10"]]
        detached = {**original, "book_frames": frames}
        snapshots = [detached]
        ctx = _Context(detached["tape"])
        calls, notifications, pins = [], [], []
        rest = _REST(recent, None, None)
        hub = SimpleNamespace(
            list_contexts=lambda: (ctx,),
            subscribe_flow_only=lambda symbol: calls.append(("subscribe", symbol)) or ctx,
            release_flow_only=lambda symbol: calls.append(("release", symbol)),
            promote_flow_research_book=lambda context, rolling=False:
                calls.append(("promote", context, rolling)) or True,
            private_passive_wedge_snapshot=lambda context: snapshots[0],
            retain_box_flow_for_promotion=lambda context, expires_at_ms:
                pins.append((context, expires_at_ms)) or True,
            release_box_flow_handoff=lambda context: pins.clear(),
        )
        observer = PatternFlowObserver(hub, rest, "unused", clock_ms=lambda: now,
                                       get_candidates=lambda: (record,))
        try:
            with patch("terminal.market_data.pattern_flow_observer.read_wedge_flow_hosts",
                       return_value=((record, 2),)):
                observer.bind_wedge_flow(lambda host, epoch: notifications.append((host.candidate_id, epoch)))
                self.assertEqual(observer.once(), 0)
                self.assertEqual(calls, [("subscribe", record.symbol.value), ("promote", ctx, True)])
                self.assertTrue(observer.recent_once())
                results = observer.get_wedge_recent(record)
                self.assertEqual(len(results), 1)
                self.assertEqual(results[0].pattern, "Falling Wedge")
                self.assertEqual(results[0].absorption.direction, "LONG")
                self.assertFalse(results[0].trading_authorized)
                self.assertEqual(notifications, [(record.candidate_id, 2)])
                self.assertEqual(len(rest.requests), 1)
                self.assertEqual(observer.get_triangle_recent(record), ())
                self.assertFalse(observer.pin_triangle_recent_for_entry(record))
                self.assertTrue(observer.pin_wedge_recent_for_entry(record))
                self.assertIs(observer.get_pinned_wedge_recent(record), results[0])
                self.assertFalse(observer.pin_wedge_recent_for_entry(record))
                self.assertIsNone(observer.get_pinned_triangle_recent(record))
                observer.release_triangle_entry_pin()
                self.assertEqual(pins, [(ctx, window[1]+5000)])
                self.assertIsNone(record.robot_state["breakout_index"])
                received, last = detached["book_frames"][-1]
                gap = {**last, "type": "delta",
                       "data": {**last["data"], "u": last["data"]["u"] + 2,
                                "seq": last["data"]["seq"] + 2}}
                snapshots[0] = {**detached, "book_frames":
                    detached["book_frames"] + ((received, gap),)}
                self.assertEqual(observer.get_wedge_recent(record), ())
                self.assertIsNone(observer.get_pinned_wedge_recent(record))
                observer.release_wedge_entry_pin()
                self.assertEqual(pins, [])
        finally:
            observer.close()

    def test_l_shape_uses_same_selected_recent_lease_without_retest(self):
        self._fixed_direction_selected_recent_lease(mirror=False)

    def test_mirror_uses_same_selected_recent_lease_without_new_candle(self):
        self._fixed_direction_selected_recent_lease(mirror=True)

    def _fixed_direction_selected_recent_lease(self, *, mirror):
        from robot_l_shape import initialize_state
        from tests.test_sustained_absorption import L200WindowTests
        from terminal.domain.models import Symbol, TradingAccountId
        record, detached, _, recent, window, now = L200WindowTests().recent_fixture()
        record.symbol = Symbol(record.symbol.value)
        record.trading_account_id = TradingAccountId("paper")
        record.signal_snapshot = {
            "pattern": "MIRROR" if mirror else "L-shape", "symbol": record.symbol.value,
            ("mirror_entry" if mirror else "l_shape"): {
                "direction": "LONG", "source_timeframe": "1",
                "breakout_time_ms": (record.approved_at_ms // 60_000 - 1) * 60_000,
                "reference": "101", "stop": "99", "structural_stop": "99",
                "target": "109", "stop_kind": "STRUCTURAL",
                "potential_percent": "7", "reward_risk": "4",
            },
        }
        if mirror:
            terms = record.signal_snapshot["mirror_entry"]
            terms.update(level_id="lvl-test", level_source="swing_zone",
                         level_pattern=None, level_side="lower", level_breakout_direction="DOWN",
                         confirmation={"kind": "ENGULFING", "timeframe": "1",
                                       "close_time_ms": terms["breakout_time_ms"] + 60_000})
        record.robot_state, _ = initialize_state({
            "status": "APPROVED", "signal_snapshot": record.signal_snapshot,
        })
        snapshots = [detached]
        ctx = _Context(detached["tape"])
        calls, notifications, pins = [], [], []
        rest = _REST(recent, None, None)
        hub = SimpleNamespace(
            list_contexts=lambda: (ctx,),
            subscribe_flow_only=lambda symbol: calls.append(("subscribe", symbol)) or ctx,
            release_flow_only=lambda symbol: calls.append(("release", symbol)),
            promote_flow_research_book=lambda context, rolling=False:
                calls.append(("promote", context, rolling)) or True,
            private_passive_wedge_snapshot=lambda context: snapshots[0],
            retain_box_flow_for_promotion=lambda context, expires_at_ms:
                pins.append((context, expires_at_ms)) or True,
            release_box_flow_handoff=lambda context: pins.clear(),
        )
        observer = PatternFlowObserver(hub, rest, "unused", clock_ms=lambda: now,
                                       get_candidates=lambda: (record,))
        try:
            family = "mirror" if mirror else "l_shape"
            get_recent = getattr(observer, "get_" + family + "_recent")
            pin_recent = getattr(observer, "pin_" + family + "_recent_for_entry")
            get_pinned = getattr(observer, "get_pinned_" + family + "_recent")
            release_pin = getattr(observer, "release_" + family + "_entry_pin")
            with patch("terminal.market_data.pattern_flow_observer.read_" + family + "_flow_hosts",
                       return_value=((record, 2),)):
                getattr(observer, "bind_" + family + "_flow")(
                    lambda host, epoch: notifications.append((host.candidate_id, epoch)))
                self.assertEqual(observer.once(), 0)
                self.assertEqual(calls, [("subscribe", record.symbol.value), ("promote", ctx, True)])
                self.assertTrue(observer.recent_once())
                results = get_recent(record)
                self.assertEqual(len(results), 1)
                self.assertEqual(results[0].pattern, "MIRROR" if mirror else "L-shape")
                self.assertTrue(results[0].print_transition.buy_wave_accelerating)
                self.assertIsNone(results[0].boundary_crossing)
                if mirror:
                    self.assertEqual(record.robot_state["retest_time_ms"],
                                     record.signal_snapshot["mirror_entry"]["confirmation"]["close_time_ms"])
                    self.assertEqual(observer.get_l_shape_recent(record), ())
                    self.assertFalse(observer.pin_l_shape_recent_for_entry(record))
                else:
                    self.assertIsNone(record.robot_state["retest_time_ms"])
                    self.assertEqual(observer.get_mirror_recent(record), ())
                    self.assertFalse(observer.pin_mirror_recent_for_entry(record))
                self.assertFalse(results[0].trading_authorized)
                self.assertEqual(notifications, [(record.candidate_id, 2)])
                self.assertEqual(len(rest.requests), 1)
                self.assertEqual(observer.get_wedge_recent(record), ())
                self.assertFalse(observer.pin_triangle_recent_for_entry(record))
                self.assertTrue(pin_recent(record))
                self.assertIs(get_pinned(record), results[0])
                self.assertFalse(pin_recent(record))
                observer.release_wedge_entry_pin()
                self.assertEqual(pins, [(ctx, window[1]+5000)])
                from dataclasses import replace
                tape = detached["tape"]
                snapshots[0] = {**detached, "tape": {**tape, "prints":
                    tape["prints"][:-1] + (replace(tape["prints"][-1],
                                                price=Decimal("101")),)}}
                self.assertEqual(get_recent(record), ())
                self.assertIsNone(get_pinned(record))
                release_pin()
                self.assertEqual(pins, [])
        finally:
            observer.close()

    def test_triangle_uses_selected_recent_lease_and_rejects_late_return(self):
        self._triangle_selected_recent_lease(ascending=False)

    def test_ascending_native_uses_same_lease_and_long_only_receipt(self):
        self._triangle_selected_recent_lease(ascending=True)

    def test_descending_native_uses_same_lease_and_short_only_receipt(self):
        self._triangle_selected_recent_lease(ascending=False, descending=True)

    def test_native_pool_routes_all_triangle_families_to_boundary_window(self):
        for ascending, descending in ((False, False), (True, False), (False, True)):
            with self.subTest(ascending=ascending, descending=descending):
                self._triangle_selected_recent_lease(
                    ascending=ascending, descending=descending, native_pool=True)

    def test_native_pool_retains_first_crossing_refusal(self):
        self._triangle_selected_recent_lease(
            ascending=True, native_pool=True, retain_crossing=True)

    def _triangle_selected_recent_lease(self, *, ascending, descending=False, native_pool=False,
                                        retain_crossing=False):
        from copy import deepcopy
        from dataclasses import replace
        from robot_state_machine import initialize_triangle_from_m5, triangle_flow_bounds
        from scanner_geometry_cursor import (
            build_scanner_geometry_cursor_anchor, project_frozen_geometry_to_robot_1m,
        )
        from tests.test_sustained_absorption import L200WindowTests

        record, original, _, recent, window, now = L200WindowTests().recent_fixture()
        from terminal.domain.models import Symbol, TradingAccountId
        record.symbol = Symbol(record.symbol.value)
        record.trading_account_id = TradingAccountId("paper")
        # Real frozen M5→M1 handoff: the source M5 closes at 1,800,000,
        # and the entire short-window observation occurs inside the first
        # subsequent still-open M1 (index 105). Bounds there are 99/101.
        geometry = {
            "current_index": 100,
            "upper_line": {"slope": -1.0, "intercept": 202.0},
            "lower_line": {"slope": 1.0, "intercept": -2.0},
            "apex": {"index": 102, "price": 100.0, "valid_intersection": True},
            "pair_metrics": {"reference_price": "100", "start_width": "10"},
            "touches": {
                "lower_touch_points": [{"index": 99, "price": "99", "counted": True}],
                "upper_touch_points": [{"index": 99, "price": "101", "counted": True}],
            },
        }
        if ascending:
            geometry.update(
                geometry_family="ascending_triangle",
                upper_line={"slope": 0.0, "intercept": 101.0},
                apex={"index": 103, "price": 101.0, "valid_intersection": True},
            )
            geometry["pair_metrics"]["anchor_sequence"] = {
                "family": "ascending_triangle", "valid": True,
                "first_wave_single": True, "resistance": 101.0,
                "first_wave_height": 10.0,
                "first_wave_anchors": [{"index": 90, "price": 91.0},
                                       {"index": 92, "price": 101.0}],
            }
        if descending:
            geometry.update(
                geometry_family="descending_triangle",
                upper_line={"slope": -1.0, "intercept": 204.0},
                lower_line={"slope": 0.0, "intercept": 101.0},
                apex={"index": 103, "price": 101.0, "valid_intersection": True},
            )
            geometry["pair_metrics"]["anchor_sequence"] = {
                "family": "descending_triangle", "valid": True,
                "first_wave_single": True, "support": 101.0,
                "first_wave_height": 10.0,
                "first_wave_anchors": [{"index": 90, "price": 111.0},
                                       {"index": 92, "price": 101.0}],
            }
            geometry["touches"] = {
                "lower_touch_points": [{"index": 99, "price": "101", "counted": True}],
                "upper_touch_points": [{"index": 99, "price": "103", "counted": True}],
            }
        pattern = ("Descending Triangle" if descending else
                   "Ascending Triangle" if ascending else "Triangle Compression")
        direction = "SHORT" if descending else "LONG"
        source_ms = 1_500_000
        record.signal_snapshot = {
            "pattern": pattern,
            "symbol": record.symbol.value,
            "geometry": geometry, "scanner_source_timeframe": "5",
            "scanner_source_candle_time_ms": source_ms, "robot_handoff_ready": True,
            "robot_geometry": project_frozen_geometry_to_robot_1m(geometry, source_timeframe="5"),
            "scanner_geometry_cursor": build_scanner_geometry_cursor_anchor(
                geometry_index=100, source_candle_time_ms=source_ms, timeframe="1"),
        }
        record.robot_state, _ = initialize_triangle_from_m5({
            "status": "APPROVED", "signal_snapshot": record.signal_snapshot,
        })
        self.assertIsNone(record.robot_state["direction"])
        self.assertEqual(triangle_flow_bounds(record, window[0]),
                         (Decimal("101"), Decimal("103")) if descending else
                         (Decimal("99"), Decimal("101")))
        frames = deepcopy(original["book_frames"])
        frames[-3][1]["data"]["b"] = [["101.5", "10"]]
        detached = {**original, "book_frames": frames}
        if descending:
            # Reflect every source fact, including the independent REST overlap.
            # The production short-side join and observer remain unmodified.
            def reflected_price(price):
                return str(Decimal("202") - Decimal(price))
            mirrored_frames = []
            for stamp, frame in frames:
                data = frame["data"]
                mirrored_frames.append((stamp, {**frame, "data": {**data,
                    "b": [[reflected_price(price), qty] for price, qty in data["a"]],
                    "a": [[reflected_price(price), qty] for price, qty in data["b"]],
                }}))
            prints = tuple(replace(p, price=Decimal(reflected_price(p.price)),
                                   side="Sell" if p.side == "Buy" else "Buy")
                           for p in detached["tape"]["prints"])
            detached = {**detached, "book_frames": tuple(mirrored_frames),
                        "tape": {**detached["tape"], "prints": prints}}
            recent = deepcopy(recent)
            for row in recent["result"]["list"]:
                row["price"] = reflected_price(row["price"])
                row["side"] = "Sell" if row["side"] == "Buy" else "Buy"
        snapshots = [detached]
        ctx = _Context(detached["tape"])
        calls, notifications, pins = [], [], []
        rest = _REST(recent, None, None)
        hub = SimpleNamespace(
            flow_only_capacity=1,
            list_contexts=lambda: (ctx,),
            subscribe_flow_only=lambda symbol: calls.append(("subscribe", symbol)) or ctx,
            release_flow_only=lambda symbol: calls.append(("release", symbol)),
            promote_flow_research_book=lambda context, rolling=False:
                calls.append(("promote", context, rolling)) or True,
            private_passive_wedge_snapshot=lambda context: snapshots[0],
            retain_box_flow_for_promotion=lambda context, expires_at_ms:
                pins.append((context, expires_at_ms)) or True,
            release_box_flow_handoff=lambda context: pins.clear(),
        )
        capture_dir = tempfile.TemporaryDirectory()
        self.addCleanup(capture_dir.cleanup)
        witness = Path(capture_dir.name) / "native-refusal.json"
        observer = PatternFlowObserver(hub, rest, "unused", clock_ms=lambda: now,
                                       get_candidates=lambda: (record,),
                                       native_refusal_capture_path=witness if native_pool else None)
        try:
            with patch("terminal.market_data.pattern_flow_observer.read_triangle_flow_hosts",
                       return_value=((record, 2),)) as hosts:
                self.assertEqual(observer.once(), 0)
                self.assertEqual(calls, [])
                self.assertEqual(rest.requests, [])
                observer.bind_triangle_flow(triangle_flow_bounds,
                                            lambda host, epoch: notifications.append((host.candidate_id, epoch)))
                if native_pool:
                    from terminal.market_data import pattern_flow_observer as flow
                    observer.bind_native_monitor_selection(lambda candidates: (record.candidate_id,))
                    # Real complete frozen L200/tape fixture. First remove price
                    # progression, preserving timestamps and ACK continuity.
                    tape = detached["tape"]
                    snapshots[0] = {**detached, "tape": {**tape, "prints": tuple(
                        replace(p, price=Decimal("101")) for p in tape["prints"])}}
                    with patch.object(flow, "native_fixed_window_actionable",
                                      side_effect=AssertionError("Triangle is not fixed-trigger")), patch.object(
                            flow, "recent_wedge_window",
                            side_effect=AssertionError("Triangle is not Wedge")), patch.object(
                            flow, "native_boundary_window_actionable",
                            wraps=flow.native_boundary_window_actionable) as boundary:
                        self.assertIsNone(observer._sync_flow_probe((record,)))
                        self.assertEqual(observer._native_stage_counts.get("window_ready"), 1)
                        self.assertEqual(observer._native_stage_counts.get("boundary_trigger_absent"), 1)
                        self.assertEqual(rest.requests, [])
                        self.assertEqual(notifications, [])
                        self.assertFalse(witness.exists())
                        if retain_crossing:
                            ordinary_pending = observer._native_refusal_pending
                            self.assertIsNotNone(ordinary_pending)
                            # Same native fixture, directional acceleration but
                            # all prints outside the frozen boundary. The first
                            # ordinary refusal already consumed its minute budget.
                            snapshots[0] = {**detached, "tape": {**tape, "prints": tuple(
                                replace(p, price=p.price + Decimal("3")) for p in tape["prints"])}}
                            self.assertIsNone(observer._sync_flow_probe((record,)))
                            self.assertEqual(observer._native_stage_counts.get(
                                "boundary_trigger_crossing_absent"), 1)
                            self.assertEqual(rest.requests, [])
                            self.assertEqual(notifications, [])
                            self.assertFalse(witness.exists())
                            observer._flush_native_refusal()
                            first = witness.read_bytes()
                            self.assertFalse(observer._native_refusal_due(now + 60_000))
                            self.assertFalse(observer._native_refusal_due(now + 60_000, crossing=True))
                            self.assertIsNone(observer._native_refusal_pending)
                        snapshots[0] = detached
                        selected = observer._sync_flow_probe((record,))
                        self.assertIsNotNone(selected)
                        self.assertEqual(selected[0], record)
                        self.assertEqual(observer._native_stage_counts.get("actionable"), 1)
                        self.assertEqual(boundary.call_count, 3 if retain_crossing else 2)
                        self.assertEqual(boundary.call_args.kwargs["directions"],
                                         observer._boundary_scope(record, now))
                        self.assertTrue(observer.recent_once())
                    observer._flush_native_refusal()
                    receipt = json.loads(witness.read_text())
                    self.assertEqual(receipt["candidate_id"], record.candidate_id)
                    self.assertEqual(receipt["pattern"], record.signal_snapshot["pattern"])
                    self.assertEqual(receipt["decision_ms"], now)
                    self.assertEqual(receipt["reason"], "boundary_trigger_absent")
                    self.assertIn("boundary_trigger_crossing_absent" if retain_crossing else
                                  "boundary_trigger_acceleration_absent", receipt["diagnostic_labels"])
                    self.assertEqual(receipt["directions"], list(observer._boundary_scope(record, now)))
                    if retain_crossing:
                        self.assertEqual(witness.read_bytes(), first)
                        self.assertTrue(all(Decimal(p["price"]) > 101 for p in receipt["prints"]))
                        self.assertFalse(receipt["trading_authorized"])
                        self.assertFalse(receipt["source_complete"])
                        # A restarted observer of the same installed build
                        # must not overwrite the retained crossing with a new
                        # ordinary pending observation.
                        restarted = PatternFlowObserver(
                            SimpleNamespace(), rest, "unused", clock_ms=lambda: now,
                            native_refusal_capture_path=witness)
                        try:
                            restarted._native_refusal_pending = ordinary_pending
                            restarted._flush_native_refusal()
                            self.assertEqual(witness.read_bytes(), first)
                            self.assertFalse(restarted._native_refusal_due(now + 60_000))
                            self.assertFalse(restarted._native_refusal_due(now + 60_000, crossing=True))
                        finally:
                            restarted.close()
                    else:
                        self.assertTrue(all(p["price"] == "101" for p in receipt["prints"]))
                    self.assertTrue(receipt["prints"])
                    self.assertEqual(observer._native_stage_counts.get("fixed_trigger_absent", 0), 0)
                    self.assertEqual(observer._native_stage_counts.get("pool_exception", 0), 0)
                else:
                    self.assertEqual(observer.once(), 0)
                    self.assertEqual(calls, [("subscribe", record.symbol.value), ("promote", ctx, True)])
                    self.assertTrue(observer.recent_once())
                results = observer.get_triangle_recent(record)
                self.assertEqual(len(results), 1)
                self.assertEqual(results[0].absorption.direction, direction)
                self.assertFalse(results[0].trading_authorized)
                self.assertEqual(notifications, [(record.candidate_id, 2)])
                self.assertEqual(len(rest.requests), 1)
                if native_pool:
                    return  # The existing tests below cover pin/owner execution.
                self.assertTrue(observer.pin_triangle_recent_for_entry(record))
                self.assertIs(observer.get_pinned_triangle_recent(record), results[0])
                self.assertFalse(observer.pin_triangle_recent_for_entry(record))
                self.assertEqual(pins, [(ctx, window[1]+5000)])
                # A later native gap, even if original window remains present,
                # must withdraw the same pinned impulse.
                received, last = detached["book_frames"][-1]
                gap = {**last, "type": "delta",
                       "data": {**last["data"], "u": last["data"]["u"] + 2,
                                "seq": last["data"]["seq"] + 2}}
                snapshots[0] = {**detached, "book_frames":
                    detached["book_frames"] + ((received, gap),)}
                failures = []
                self.assertEqual(observer._get_boundary_recent(record, on_failure=failures.append), ())
                self.assertEqual([item["reason"] for item in failures], ["L200_SEQUENCE_OR_ORDER"])
                self.assertEqual(failures[0]["u"], failures[0]["prior_u"] + 2)
                self.assertIsNone(observer.get_pinned_triangle_recent(record))
                snapshots[0] = detached
                if ascending or descending:
                    self.assertEqual(results[0].pattern, pattern)
                    self.assertEqual(record.robot_state["pattern"], pattern)
                    self.assertEqual(observer._boundary_scope(record, now), (direction,))
                    invalid = deepcopy(record)
                    invalid.robot_state["direction"] = "LONG" if descending else "SHORT"
                    self.assertEqual(observer.get_triangle_recent(invalid), ())
                    self.assertEqual(observer._boundary_scope(record, now+45*60_000), ())
                    self.assertIs(observer.get_pinned_triangle_recent(record), results[0])
                    late = replace(detached["tape"]["prints"][-1], trade_id="flat-triangle-return",
                                   timestamp_ms=window[1]+1, received_at_ms=window[1]+1,
                                   price=Decimal("102" if descending else "100"))
                    snapshots[0] = {**detached, "tape": {**detached["tape"],
                        "prints": detached["tape"]["prints"] + (late,)}}
                    failures = []
                    self.assertEqual(observer._get_boundary_recent(record, on_failure=failures.append), ())
                    self.assertEqual([item["reason"] for item in failures], ["LATER_PRINT_RETURN_OR_INVALID"])
                    self.assertEqual(failures[0]["print_ms"], late.timestamp_ms)
                    self.assertEqual(observer.get_triangle_recent(record), ())
                    self.assertIsNone(observer.get_pinned_triangle_recent(record))
                    observer.release_triangle_entry_pin()
                    self.assertEqual(pins, [])
                    return  # Shared Admission/owned execution integration is a separate gate.
                # Same real geometry + exact observed flow + independent
                # executable READY book, no candle-derived direction.
                from robot_entry_limit import (
                    build_triangle_impulse_limit_research, RobotEntryLimitError,
                )
                from terminal.domain.models import Price, Quantity, Symbol, OrderSide
                from terminal.market_data.models import BookHealth, NormalizedOrderBook, PriceLevel
                book = NormalizedOrderBook(
                    symbol=Symbol(record.symbol.value),
                    bids=(PriceLevel(Price(Decimal("101.5")), Quantity(Decimal("10"))),),
                    asks=(PriceLevel(Price(Decimal("102")), Quantity(Decimal("10"))),),
                    health=BookHealth.READY, received_at_ms=now, available_depth=1,
                )
                def quote(receipt=results[0], executable=book, clock=now):
                    return build_triangle_impulse_limit_research(
                        record, receipt, executable, tick_size=Decimal("0.01"), now_ms=clock)
                plan = quote()
                self.assertEqual(plan.request.side, OrderSide.BUY)
                self.assertEqual(plan.quoted_price, Decimal("102"))
                self.assertEqual(plan.stop_price, Decimal("100.47"))
                self.assertEqual(plan.take_price, Decimal("109"))
                self.assertFalse(plan.trading_authorized)
                self.assertIsNone(record.robot_state["direction"])
                self.assertEqual(plan.request.client_action_id, quote().request.client_action_id)
                from robot_entry_limit import (
                    freeze_triangle_impulse_intent, TRIANGLE_IMPULSE_LIMIT_MODE,
                )
                frozen_quote, intent = freeze_triangle_impulse_intent(
                    record, results[0], book, ready_version=2,
                    tick_size=Decimal("0.01"), now_ms=now)
                self.assertEqual(frozen_quote, plan)
                # Real canonical SQLite Admission: no candle-derived side,
                # no standalone transaction, reservation only at valid impulse.
                from terminal.application.robot_admission import (
                    reserve_triangle_first_impulse, RobotAdmissionRejected,
                )
                from terminal.persistence.sqlite_store import SQLiteStore
                from terminal.domain.models import TradingAccountId
                account = TradingAccountId("paper")
                with tempfile.TemporaryDirectory() as tmp:
                    store = SQLiteStore.open(Path(tmp) / "paper.sqlite3")
                    try:
                        runtime = store.initialize_robot_runtime_state(account, updated_at_ms=1)
                        runtime = store.update_robot_runtime_state(
                            account, mode="ROBOT_RUNNING", recovery_status="READY",
                            reason=None, expected_version=runtime.version, updated_at_ms=2)
                        stored, _ = store.create_robot_candidate(
                            candidate_id=record.candidate_id, trading_account_id=account,
                            symbol=Symbol(record.symbol.value), status="APPROVED",
                            signal_snapshot=record.signal_snapshot,
                            approved_at_ms=record.approved_at_ms, updated_at_ms=record.updated_at_ms)
                        stored = store.save_robot_candidate_state(
                            stored.candidate_id, status="APPROVED", robot_state=record.robot_state,
                            expected_revision=stored.state_revision, updated_at_ms=record.updated_at_ms)
                        proof = replace(results[0], state_revision=stored.state_revision,
                                        snapshot_sha256=stored.snapshot_sha256)
                        def reserve(epoch=runtime.version, source=proof, coverage=True):
                            return reserve_triangle_first_impulse(
                                store, candidate_id=stored.candidate_id,
                                expected_revision=stored.state_revision, expected_ready_version=epoch,
                                get_pinned_receipt=lambda _: source, get_book=lambda _: book,
                                coverage_ready=lambda _: coverage, tick_size=Decimal("0.01"),
                                clock_ms=lambda: now)
                        with self.assertRaises(RobotAdmissionRejected):
                            reserve()
                        with store.robot_admission_transaction():
                            self.assertIsNone(reserve(epoch=runtime.version+1))
                            self.assertIsNone(reserve(source=None))
                            self.assertIsNone(reserve(coverage=False))
                            self.assertIsNone(store.get_robot_reentry_attempt_index(account, stored.candidate_id))
                        # Force transaction rollback: no independent reservation
                        # can survive a failed intent/order commit.
                        with self.assertRaisesRegex(RuntimeError, "abort owner commit"):
                            with store.robot_admission_transaction():
                                selected = reserve()
                                self.assertIsNotNone(selected)
                                self.assertEqual(selected[2].direction, "LONG")
                                self.assertEqual(store.get_robot_reentry_attempt_index(account, stored.candidate_id), 1)
                                self.assertIsNotNone(store.get_robot_reentry_attempt_risk(account, stored.candidate_id))
                                self.assertIsNone(reserve())
                                raise RuntimeError("abort owner commit")
                        self.assertIsNone(store.get_robot_reentry_attempt_index(account, stored.candidate_id))
                        from terminal.application.triangle_impulse_entry import commit_triangle_impulse_entry
                        from terminal.api.models import CommandResultStatus
                        from terminal.domain.models import OrderId
                        from terminal.persistence.sqlite_store import PersistenceError
                        with self.assertRaises(PersistenceError):
                            store.create_paper_limit(
                                client_action_id="wrong", request_fingerprint="wrong",
                                order_id=OrderId("wrong"), order_link_id="wrong",
                                trading_account_id=account, symbol=stored.symbol,
                                side=OrderSide.BUY, price=Decimal("102"), quantity=Decimal("1"),
                                created_at_ms=now, robot_entry=True, admission_transaction=True)
                        calls = []
                        def commit(quantity=Decimal("1")):
                            def native_create(request):
                                calls.append(request)
                                order, created = store.create_paper_limit(
                                    client_action_id=request.client_action_id.value,
                                    request_fingerprint="normalized-test-intent",
                                    order_id=OrderId("triangle-native-entry"),
                                    order_link_id="triangle-native-entry",
                                    trading_account_id=account, symbol=stored.symbol,
                                    side=request.side, price=request.limit_price, quantity=quantity,
                                    created_at_ms=now, robot_entry=True, admission_transaction=True)
                                self.assertTrue(created)
                                return SimpleNamespace(status=CommandResultStatus.COMPLETED,
                                                       order_id=order.order_id.value)
                            return commit_triangle_impulse_entry(
                                store, candidate_id=stored.candidate_id,
                                expected_revision=stored.state_revision,
                                expected_ready_version=runtime.version,
                                get_pinned_receipt=lambda _: proof, get_book=lambda _: book,
                                coverage_ready=lambda _: True, tick_size=Decimal("0.01"),
                                daily_marks=lambda: {}, clock_ms=lambda: now, create_entry=native_create)
                        # A normalized size exceeding the real campaign budget
                        # rolls back both the native order and reservation.
                        with patch("terminal.application.triangle_impulse_entry._box_impulse_account_limit",
                                   return_value=Decimal("100")):
                            self.assertIsNone(commit(Decimal("100")))
                            self.assertIsNone(store.get_robot_reentry_attempt_index(account, stored.candidate_id))
                            self.assertEqual(store.load_active_paper_limits(account, stored.symbol), ())
                            self.assertEqual(store.get_robot_candidate(stored.candidate_id).state_revision,
                                             stored.state_revision)
                            committed_entry = commit()
                            self.assertIsNotNone(committed_entry)
                            execution = committed_entry.robot_state["execution"]
                            self.assertEqual(execution["limit_order_id"], "triangle-native-entry")
                            self.assertEqual(execution["entry_mode"], TRIANGLE_IMPULSE_LIMIT_MODE)
                            self.assertEqual(committed_entry.robot_state["direction"], "LONG")
                            self.assertIsNone(committed_entry.robot_state["breakout_index"])
                            self.assertEqual(store.get_robot_reentry_attempt_index(account, stored.candidate_id), 1)
                            self.assertEqual(len(store.load_active_paper_limits(account, stored.symbol)), 1)
                            from terminal.application.triangle_impulse_entry import (
                                triangle_owned_order_identity_valid, triangle_impulse_entry_window_valid,
                            )
                            native_order, = store.load_active_paper_limits(account, stored.symbol)
                            self.assertTrue(triangle_owned_order_identity_valid(committed_entry, native_order))
                            def eligible(event=now, clock=now, version=runtime.version, order=native_order):
                                return triangle_impulse_entry_window_valid(
                                    committed_entry, order, ready_version=version, event_ms=event, now_ms=clock)
                            self.assertTrue(eligible())
                            self.assertFalse(eligible(version=runtime.version+1))
                            self.assertFalse(eligible(event=now-1))
                            self.assertFalse(eligible(clock=window[1]+5001))
                            self.assertFalse(eligible(order=replace(native_order, filled_quantity=Decimal("0.5"))))
                            self.assertFalse(eligible(order=replace(native_order, quantity=Decimal("2"))))
                            self.assertIsNone(commit())
                            self.assertEqual(len(calls), 2)
                    finally:
                        store.close()
                committed = deepcopy(record)
                committed.state_revision += 1
                committed.updated_at_ms = now
                committed.robot_state["direction"] = "LONG"
                committed.robot_state["execution"] = {
                    "entry_mode": TRIANGLE_IMPULSE_LIMIT_MODE,
                    "entry_admission_version": 2, "triangle_impulse_intent": intent,
                }
                self.assertTrue(observer.triangle_impulse_source_current(committed, ready_version=2))
                self.assertTrue(observer.triangle_impulse_event_valid(committed, book, ready_version=2, now_ms=now))
                self.assertFalse(observer.triangle_impulse_event_valid(
                    committed, replace(book, bids=(PriceLevel(Price(Decimal("100")), Quantity(Decimal("10"))),)),
                    ready_version=2, now_ms=now))
                self.assertFalse(observer.triangle_impulse_event_valid(
                    committed, book, ready_version=3, now_ms=now))
                self.assertFalse(observer.triangle_impulse_source_current(committed, ready_version=3))
                for key, bad in (
                    ("stop_price", "99"), ("take_price", "110"), ("net_rr", "99"),
                    ("worst_loss_per_base_usdt", "0.01"), ("price", "103"),
                    ("generation", intent["generation"]+1),
                    ("expires_at_ms", intent["expires_at_ms"]+1),
                    ("client_action_id", "other-order"),
                ):
                    with self.subTest(key=key):
                        changed = deepcopy(committed)
                        changed.robot_state["execution"]["triangle_impulse_intent"][key] = bad
                        self.assertFalse(observer.triangle_impulse_source_current(changed, ready_version=2))
                self.assertFalse(observer.triangle_impulse_source_current(record, ready_version=2))
                with self.assertRaises(RobotEntryLimitError):
                    quote(replace(results[0], boundary_crossing=None))
                with self.assertRaises(RobotEntryLimitError):
                    quote(replace(results[0], state_revision=record.state_revision+1))
                with self.assertRaises(RobotEntryLimitError):
                    quote(executable=replace(book, bids=(
                        PriceLevel(Price(Decimal("100")), Quantity(Decimal("10"))),)))
                with self.assertRaises(RobotEntryLimitError):
                    quote(executable=replace(book, health=BookHealth.STALE))
                with self.assertRaises(RobotEntryLimitError):
                    quote(clock=window[1]+5001)
                with patch.dict(os.environ, {"ROBOT_MIN_ENTRY_RR": "10"}):
                    with self.assertRaises(RobotEntryLimitError):
                        quote()
                self.assertFalse(observer.recent_once())
                self.assertEqual(len(rest.requests), 1)
                snapshots[0] = {**detached, "book_epoch": 2}
                self.assertEqual(observer.get_triangle_recent(record), ())
                snapshots[0] = detached
                record.state_revision += 1
                self.assertEqual(observer.get_triangle_recent(record), ())
                record.state_revision -= 1
                late = replace(detached["tape"]["prints"][-1], trade_id="return",
                               timestamp_ms=window[1] + 1, received_at_ms=window[1] + 1,
                               price=Decimal("100"))
                snapshots[0] = {**detached, "tape": {**detached["tape"],
                    "prints": detached["tape"]["prints"] + (late,)}}
                self.assertEqual(observer.get_triangle_recent(record), ())
                self.assertIsNone(observer.get_pinned_triangle_recent(record))
                self.assertFalse(observer.triangle_impulse_source_current(committed, ready_version=2))
                observer.release_triangle_entry_pin()
                self.assertEqual(pins, [])
                self.assertFalse(observer.triangle_impulse_source_current(committed, ready_version=2))
                hosts.return_value = ()
                self.assertEqual(observer.once(), 0)
                self.assertEqual(observer.get_triangle_recent(record), ())
        finally:
            observer.close()

    def test_triangle_native_paper_entry_fill_protection_and_take(self):
        self._native_boundary_entry(wedge=False)

    def test_triangle_prepared_dispatch_fill_and_stale_refusal(self):
        self._native_boundary_entry(wedge=False, prepared_dispatch=True)
        self._native_boundary_entry(wedge=False, prepared_dispatch=True, stale_portfolio=True)

    def test_ascending_native_m5_admission_entry_fill_protection_and_take(self):
        self._native_boundary_entry(wedge=False, ascending=True)

    def test_descending_native_m5_admission_entry_fill_protection_and_take(self):
        # A distinct synthetic instrument: ordinary lot normalization alone
        # fits the existing reservation; no risk-budget or sizing override.
        self._native_boundary_entry(wedge=False, descending=True, descending_safe_lot=True)

    def test_ascending_scanner_produced_m5_entry_fill_protection_and_take(self):
        self._native_boundary_entry(wedge=False, ascending=True, scanner_produced=True)

    def test_descending_scanner_produced_m5_entry_fill_protection_and_take(self):
        self._native_boundary_entry(wedge=False, descending=True, descending_safe_lot=True,
                                    scanner_produced=True)

    def test_descending_native_m5_refuses_normalized_loss_above_reservation(self):
        # Preserve the original 0.001-step fixture and its exact refusal.
        self._native_boundary_entry(wedge=False, descending=True)

    def test_wedge_native_paper_entry_reuses_first_reservation(self):
        self._native_boundary_entry(wedge=True)

    def test_l_shape_native_paper_entry_reuses_first_reservation(self):
        self._native_boundary_entry(wedge=False, l_shape=True)

    def test_wedge_native_paper_entry_defers_ro_but_keeps_campaign(self):
        self._native_boundary_entry(wedge=True, defer_wedge=True)

    def test_archive_preflight_native_reservation_mode_is_explicit_and_scoped(self):
        from tests.historical_wedge_paper_preflight import run_archive_with_native_reservation

        key = "BYBITSCANNER_STOP_REENTRY_AUTO"
        with patch.dict(os.environ, {key: "0"}):
            self.assertEqual(run_archive_with_native_reservation(lambda: os.environ[key]), "1")
            self.assertEqual(os.environ[key], "0")
            def refuse():
                self.assertEqual(os.environ[key], "1")
                raise RuntimeError("isolated archive refused")
            with self.assertRaisesRegex(RuntimeError, "isolated archive refused"):
                run_archive_with_native_reservation(refuse)
            self.assertEqual(os.environ[key], "0")

    def test_archive_preflight_distinguishes_strict_paper_crossing_from_simulation(self):
        from tests.historical_wedge_paper_preflight import strict_paper_crossing_witness
        from terminal.market_data.passive_box_replay import BoundaryCrossingObservation

        for book_ms, expected in ((102, "SIMULATION_ONLY_CHRONOLOGY"),
                                  (103, "SIMULATION_ONLY_CHRONOLOGY"),
                                  (104, "STRICT_BOOK_AFTER_LAST_PRINT")):
            crossing = BoundaryCrossingObservation(
                99, 101, 103, 2, book_ms, 105, Decimal("100"),
                Decimal("101"), Decimal("102"), True,
            )
            observed = strict_paper_crossing_witness(SimpleNamespace(boundary_crossing=crossing))
            self.assertEqual(observed["status"], expected)
            self.assertEqual(observed["book_minus_last_print_ms"], book_ms - 103)
        self.assertEqual(strict_paper_crossing_witness(None)["status"], "UNPROVEN")

    def test_archive_bounded_entry_witness_preserves_original_depth_and_expiry(self):
        from tests.historical_wedge_paper_preflight import (
            append_bounded_quote, write_bounded_entry_witness,
        )
        from terminal.domain.models import Price, Quantity, Symbol
        from terminal.market_data.models import BookHealth, NormalizedOrderBook, PriceLevel

        def book(stamp):
            return NormalizedOrderBook(
                symbol=Symbol("AXISUSDT"), health=BookHealth.READY, received_at_ms=stamp,
                bids=(PriceLevel(Price(Decimal("0.2793")), Quantity(Decimal("38"))),),
                asks=(PriceLevel(Price(Decimal("0.2794")), Quantity(Decimal("123"))),),
                available_depth=1, source_generation=1, source_sequence=stamp,
                source_update_id=stamp, source_event_at_ms=stamp,
            )
        capture = {"intent": {"decision_ms": 100, "expires_at_ms": 110}, "quotes": []}
        with self.assertRaisesRegex(RuntimeError, "predates"):
            append_bounded_quote(capture, book(99))
        self.assertTrue(append_bounded_quote(capture, book(101)))
        self.assertTrue(append_bounded_quote(capture, book(110)))
        self.assertFalse(append_bounded_quote(capture, book(111)))
        with self.assertRaisesRegex(RuntimeError, "backwards"):
            append_bounded_quote(capture, book(109))
        self.assertEqual(len(capture["quotes"]), 2)
        self.assertEqual(capture["quotes"][0]["bids"], [["0.2793", "38"]])
        self.assertEqual(capture["quotes"][0]["asks"], [["0.2794", "123"]])
        self.assertEqual(capture["quotes"][0]["source_update_id"], 101)
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "witness.json"
            write_bounded_entry_witness(output, capture, [])
            decoded = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(decoded["intent"], capture["intent"])
            self.assertEqual(decoded["quotes"], capture["quotes"])
            self.assertEqual(decoded["source"], "MODELED_ARCHIVE_NOT_PAPER_AUTHORITY")
            self.assertEqual(decoded["exit_lifecycle"], "NOT_REPLAYED_TO_CLOSE")
            with self.assertRaises(FileExistsError):
                write_bounded_entry_witness(output, capture, [])

    def test_boundary_owner_refusal_preserves_exact_reason_and_scope(self):
        from terminal.application.robot_breakout_monitor import RobotBreakoutMonitor
        from terminal.domain.models import TradingAccountId
        from terminal.market_data.pattern_flow_observer import note_boundary_owner_refusal
        from terminal.runtime.paper_runtime import PaperRuntime

        observer = object.__new__(PatternFlowObserver)
        observer._native_monitor_selector = lambda *_: ()
        observer._native_stage_counts = {}
        original, unrelated = object(), object()

        def dispatch_once(record, ready_epoch, *, rejection, **kwargs):
            note_boundary_owner_refusal(unrelated, "DISPATCH_WRONG_CANDIDATE")
            rejection.append("COMMIT_RESERVATION_QUOTE_UNPROVEN")
            return None

        runtime = SimpleNamespace(_dispatch_boundary_impulse_entry_once=dispatch_once)
        def dispatch(record, epoch):
            return PaperRuntime._dispatch_boundary_impulse_entry(
                runtime, record, epoch, wedge=True) is not None

        observer._notify_boundary_owner(dispatch, original, 1)
        self.assertEqual(observer._native_stage_counts, {
            "boundary_owner_notified": 1,
            "boundary_owner_refused": 1,
            "boundary_reject_commit_reservation_quote_unproven": 1,
        })

        monitor = SimpleNamespace(_account_id=TradingAccountId("paper"), _started=False)
        observer._notify_boundary_owner(
            lambda host, epoch: RobotBreakoutMonitor._on_boundary_impulse_observation(
                monitor, host, epoch, wedge=True),
            original, 1)
        self.assertEqual(
            observer._native_stage_counts["boundary_reject_monitor_scope_or_stopped"], 1)

        # No previous reason, unrelated candidate, or successful callback
        # can fabricate a refusal for the next exact attempt.
        note_boundary_owner_refusal(original, "DISPATCH_OUTSIDE_CALLBACK")
        def successful(host, epoch):
            note_boundary_owner_refusal(host, "DISPATCH_STALE_REPORT")
            return True
        observer._notify_boundary_owner(successful, original, 1)
        observer._notify_boundary_owner(lambda *_: False, original, 1)
        self.assertEqual(observer._native_stage_counts["boundary_owner_committed"], 1)
        self.assertEqual(observer._native_stage_counts["boundary_reject_unproven"], 1)
        self.assertEqual(observer._native_stage_counts["boundary_owner_refused"], 3)
        self.assertNotIn("boundary_reject_dispatch_stale_report", observer._native_stage_counts)
        self.assertNotIn("boundary_reject_dispatch_wrong_candidate", observer._native_stage_counts)
        self.assertNotIn("boundary_reject_dispatch_outside_callback", observer._native_stage_counts)

    def test_wedge_prepared_dispatch_through_paper_owner_and_protection(self):
        self._native_boundary_entry(wedge=True, defer_wedge=True, prepared_dispatch=True)

    def test_wedge_prepared_dispatch_with_half_second_arm_and_fresh_quote(self):
        self._native_boundary_entry(wedge=True, defer_wedge=True, prepared_dispatch=True,
                                    dispatch_delay_ms=500)

    def test_wedge_prepared_dispatch_refuses_stale_book_after_arm(self):
        self._native_boundary_entry(wedge=True, defer_wedge=True, prepared_dispatch=True,
                                    dispatch_delay_ms=1001, dispatch_expect_refusal=True)

    def test_wedge_prepared_dispatch_refuses_after_coverage_delay(self):
        self._native_boundary_entry(wedge=True, defer_wedge=True, prepared_dispatch=True,
                                    dispatch_delay_ms=5001, dispatch_expect_refusal=True)

    def test_wedge_prepared_dispatch_refreshes_unrelated_committed_write(self):
        self._native_boundary_entry(wedge=True, defer_wedge=True, prepared_dispatch=True,
                                    unrelated_portfolio_write=True, partial_exit="STOP")

    def test_wedge_prepared_dispatch_refuses_second_stale_version(self):
        self._native_boundary_entry(wedge=True, defer_wedge=True, prepared_dispatch=True,
                                    dispatch_expect_refusal=True, unrelated_portfolio_write=True,
                                    portfolio_refresh_failure="stale")

    def test_wedge_prepared_dispatch_refuses_expired_refresh(self):
        self._native_boundary_entry(wedge=True, defer_wedge=True, prepared_dispatch=True,
                                    dispatch_expect_refusal=True, unrelated_portfolio_write=True,
                                    portfolio_refresh_failure="expired")

    def test_wedge_prepared_dispatch_unfilled_order_expires_without_late_fill(self):
        self._native_boundary_entry(wedge=True, defer_wedge=True, prepared_dispatch=True,
                                    no_liquidity_expiry=True)

    def test_wedge_prepared_dispatch_partial_entry_then_native_take(self):
        self._native_boundary_entry(wedge=True, defer_wedge=True, prepared_dispatch=True,
                                    partial_exit="TAKE")

    def test_wedge_prepared_dispatch_partial_entry_then_native_stop(self):
        self._native_boundary_entry(wedge=True, defer_wedge=True, prepared_dispatch=True,
                                    partial_exit="STOP")

    def test_rising_wedge_prepared_dispatch_through_paper_owner_and_protection(self):
        self._native_boundary_entry(wedge=True, descending=True, defer_wedge=True,
                                    prepared_dispatch=True, dispatch_delay_ms=500)

    def test_rising_wedge_prepared_dispatch_partial_entry_then_native_take(self):
        self._native_boundary_entry(wedge=True, descending=True, defer_wedge=True,
                                    prepared_dispatch=True, partial_exit="TAKE")

    def test_rising_wedge_prepared_dispatch_partial_entry_then_native_stop(self):
        self._native_boundary_entry(wedge=True, descending=True, defer_wedge=True,
                                    prepared_dispatch=True, partial_exit="STOP")

    def test_rising_wedge_prepared_dispatch_unfilled_order_expires_without_late_fill(self):
        self._native_boundary_entry(wedge=True, descending=True, defer_wedge=True,
                                    prepared_dispatch=True, no_liquidity_expiry=True)

    def test_mirror_native_paper_entry_reuses_campaign_and_structural_stop(self):
        self._native_boundary_entry(wedge=False, mirror=True)

    def test_mirror_native_target_before_fill_cannot_revive_order(self):
        self._native_boundary_entry(wedge=False, mirror=True, target_before_fill=True)

    def test_l_shape_native_stop_retry_fills_and_protects_existing_campaign(self):
        self._native_boundary_entry(wedge=False, l_shape=True, stop_retry=True)

    def test_wedge_native_stop_retry_fills_and_protects_existing_campaign(self):
        self._native_boundary_entry(wedge=True, stop_retry=True)

    def test_mirror_native_stop_retry_preserves_both_campaign_budgets(self):
        self._native_boundary_entry(wedge=False, mirror=True, stop_retry=True)

    def test_mirror_native_stop_retry_denies_loss_above_reserved_risk(self):
        self._native_boundary_entry(wedge=False, mirror=True, stop_retry=True,
                                    retry_over_budget=True)

    def test_triangle_native_stop_retry_fills_and_protects_existing_campaign(self):
        self._native_boundary_entry(wedge=False, stop_retry=True)

    def test_head_shoulders_native_paper_entry_fill_protection_and_take(self):
        for short in (False, True):
            with self.subTest(short=short):
                self._native_boundary_entry(wedge=False, head_shoulders=True, descending=short)

    def test_head_shoulders_native_terminal_retires_only_inert_targeting(self):
        for short in (False, True):
            with self.subTest(short=short):
                self._native_boundary_entry(wedge=False, head_shoulders=True,
                                            descending=short, hs_retire=True)

    def _native_boundary_entry(self, *, wedge, l_shape=False, defer_wedge=False,
                               mirror=False, target_before_fill=False, stop_retry=False,
                               retry_over_budget=False, ascending=False, descending=False,
                               descending_safe_lot=False, scanner_produced=False, head_shoulders=False,
                               hs_retire=False, prepared_dispatch=False, stale_portfolio=False,
                               dispatch_delay_ms=0, dispatch_expect_refusal=False,
                               no_liquidity_expiry=False, partial_exit=None,
                               unrelated_portfolio_write=False, portfolio_refresh_failure=None):
        """Actual owner, SQLite risk/guard, LIMIT matcher and protection; synthetic market only."""
        from copy import deepcopy
        from dataclasses import replace
        from robot_state_machine import initialize_triangle_from_m5, triangle_flow_bounds, initialize_state, wedge_flow_bounds
        from scanner_geometry_cursor import (
            build_scanner_geometry_cursor_anchor, project_frozen_geometry_to_robot_1m,
        )
        from terminal.application.robot_control import start_robot
        from terminal.domain.models import Category, PositionKey, Symbol, TradingAccountId
        from terminal.market_data.models import BookHealth, NormalizedOrderBook, PriceLevel
        from terminal.domain.models import Price, Quantity
        from terminal.runtime.paper_http_server import SerializedPaperRuntime, create_configured_paper_runtime
        from tests.test_robot_paper_acceptance import _instrument
        from tests.test_sustained_absorption import L200WindowTests

        triangle = not (wedge or l_shape or mirror or head_shoulders)
        compression = (ascending or descending) and not (head_shoulders or wedge)
        direction = "SHORT" if descending else "LONG"
        pattern = "Descending Triangle" if descending else "Ascending Triangle"
        # Account predates Moscow midnight; the real daily-loss gate stays on.
        offset = 20_000 * 86_400_000
        raw, detached, _, recent, window, now = L200WindowTests().recent_fixture(day_offset=offset)
        account, symbol = TradingAccountId("paper"), Symbol(raw.symbol.value)
        geometry = {
            "current_index": 100,
            "upper_line": {"slope": -1.0, "intercept": 202.0},
            "lower_line": {"slope": 1.0, "intercept": -2.0},
            "apex": {"index": 102, "price": 100.0, "valid_intersection": True},
            "pair_metrics": {"reference_price": "100", "start_width": "10"},
            "touches": {
                "lower_touch_points": [{"index": 99, "price": "99", "counted": True}],
                "upper_touch_points": [{"index": 99, "price": "101", "counted": True}],
            },
        }
        if wedge:
            geometry.update(
                upper_line={"slope": -2, "intercept": 303},
                lower_line={"slope": -1, "intercept": 200},
                apex={"index": 103, "price": 97, "valid_intersection": True})
            if descending:
                # Reflect the entire frozen Falling Wedge around price 101.
                geometry.update(
                    upper_line={"slope": 1, "intercept": 2},
                    lower_line={"slope": 2, "intercept": -101},
                    apex={"index": 103, "price": 105, "valid_intersection": True})
                geometry["pair_metrics"]["reference_price"] = "102"
                geometry["touches"] = {
                    "lower_touch_points": [{"index": 99, "price": "101", "counted": True}],
                    "upper_touch_points": [{"index": 99, "price": "103", "counted": True}],
                }
        if ascending:
            geometry.update(
                geometry_family="ascending_triangle",
                upper_line={"slope": 0.0, "intercept": 101.0, "anchor_index": 92},
                apex={"index": 103, "price": 101.0, "valid_intersection": True},
            )
            geometry["pair_metrics"]["anchor_sequence"] = {
                "family": "ascending_triangle", "valid": True,
                "first_wave_single": True, "resistance": 101.0,
                "first_wave_height": 10.0,
                "primary_anchor": 90, "secondary_anchor": 92,
                "first_wave_anchors": [{"index": 90, "price": 91.0, "type": "low"},
                                       {"index": 92, "price": 101.0, "type": "high"}],
            }
        if descending and not wedge:
            geometry.update(
                geometry_family="descending_triangle",
                upper_line={"slope": -1.0, "intercept": 204.0},
                lower_line={"slope": 0.0, "intercept": 101.0, "anchor_index": 92},
                apex={"index": 103, "price": 101.0, "valid_intersection": True},
            )
            geometry["pair_metrics"]["anchor_sequence"] = {
                "family": "descending_triangle", "valid": True,
                "first_wave_single": True, "support": 101.0,
                "first_wave_height": 10.0,
                "primary_anchor": 90, "secondary_anchor": 92,
                "first_wave_anchors": [{"index": 90, "price": 111.0, "type": "high"},
                                       {"index": 92, "price": 101.0, "type": "low"}],
            }
            geometry["touches"] = {
                "lower_touch_points": [{"index": 99, "price": "101", "counted": True}],
                "upper_touch_points": [{"index": 99, "price": "103", "counted": True}],
            }
        source_ms = offset + 1_500_000
        snapshot = {
            "pattern": (pattern if compression else
                        ("Rising Wedge" if descending else "Falling Wedge") if wedge else "Triangle Compression"),
            "symbol": symbol.value,
            "geometry": geometry, "scanner_source_timeframe": "5",
            "scanner_source_candle_time_ms": source_ms, "robot_handoff_ready": True,
            "robot_geometry": project_frozen_geometry_to_robot_1m(geometry, source_timeframe="5"),
            "scanner_geometry_cursor": build_scanner_geometry_cursor_anchor(
                geometry_index=100, source_candle_time_ms=source_ms, timeframe="1"),
        }
        expected_terms = (Decimal("101"), Decimal("91" if descending else "111"))
        if scanner_produced:
            # Use the same causal candle shape already tested by the geometry
            # suite. Translate the INPUT candles to the existing L2 fixture's
            # flat level; never modify the resulting geometry or handoff.
            import importlib.util
            import sys
            from types import ModuleType
            from tests.test_geometry_ascending_triangle import _candles

            # This PAPER-only suite deliberately has no local config.py.
            # Load the real Scanner module in an isolated namespace with
            # only its unused external I/O imports replaced. All detector,
            # scoring, confirmation and handoff functions remain real.
            def forbidden_io(*args, **kwargs):
                raise AssertionError("offline Scanner test attempted external I/O")

            config = ModuleType("config")
            config.TIMEFRAME, config.CANDLE_LIMIT = "5", 200
            config.MODE, config.MIN_SCORE = "hunter", 60
            candles = ModuleType("analyzer.candles")
            candles.load_candles = forbidden_io
            candles.load_scanner_candles = forbidden_io
            charts = ModuleType("analyzer.charts")
            charts.create_chart = forbidden_io
            reports = ModuleType("analyzer.reports")
            reports.create_report = forbidden_io
            spec = importlib.util.spec_from_file_location(
                "analyzer._offline_compression_core",
                Path(__file__).resolve().parents[1] / "analyzer" / "core.py",
            )
            core = importlib.util.module_from_spec(spec)
            with patch.dict(sys.modules, {"config": config, "analyzer.candles": candles,
                                           "analyzer.charts": charts, "analyzer.reports": reports}):
                spec.loader.exec_module(core)
            self.assertTrue(compression)
            frame = _candles().iloc[:206].copy()
            for column in ("open", "high", "low", "close"):
                frame[column] = (frame[column] - 9.1).round(8)
            if descending:
                old_high, old_low = frame.high.copy(), frame.low.copy()
                frame["open"] = 202 - frame.open
                frame["close"] = 202 - frame.close
                frame["high"] = 202 - old_low
                frame["low"] = 202 - old_high
            frame["time"] = [source_ms - (len(frame)-1-i)*300_000
                             for i in range(len(frame))]
            frame["volume"] = float("nan")
            with patch.object(core, "MODE", "hunter"), patch.object(core, "MIN_SCORE", 60):
                result = core._ascending_result(symbol.value, "5", frame, direction=direction)
            self.assertIsNotNone(result, "Scanner detector/confirmation refused closed M5 fixture")
            self.assertEqual(result["pattern"], pattern)
            self.assertTrue(result["signal"]["approved"], result["signal"])
            self.assertEqual(result["confirmation"]["direction"], "WAIT")
            self.assertTrue(result["robot_handoff_ready"])
            self.assertEqual(result["scanner_source_candle_time_ms"], source_ms)
            snapshot = {key: value for key, value in result.items()
                        if key != "_frozen_geometry_candles"}
            snapshot["symbol"] = symbol.value
            sequence = snapshot["geometry"]["pair_metrics"]["anchor_sequence"]
            first, second = sequence["first_wave_anchors"]
            height = abs(Decimal(str(first["price"])) - Decimal(str(second["price"])))
            level = Decimal(str(sequence["support" if descending else "resistance"]))
            self.assertEqual(level, Decimal("101"))
            expected_terms = (level, level - height if descending else level + height)
        if head_shoulders:
            from geometry.head_shoulders import build_head_shoulders_source, find_head_shoulders
            from tests.test_geometry_head_shoulders import synthetic
            from robot_state_machine import STATE_VERSION
            import pandas as pd
            frame, _ = synthetic(direction, 0)
            frame = pd.concat([frame.iloc[[0]]] * 24 + [frame.iloc[:54]], ignore_index=True)
            columns = ["open", "high", "low", "close"]
            frame[columns] = (frame[columns] - 49).round(8)
            source_ms = raw.approved_at_ms//300000*300000-300000
            frame["time"] = [source_ms+(i-len(frame)+1)*300000 for i in range(len(frame))]
            geometry = find_head_shoulders(frame, len(frame)-1, max_span=round(len(frame)*.6))
            snapshot = build_head_shoulders_source(
                "native-hs-test", symbol.value, "5", geometry, frame, now_ms=raw.approved_at_ms)
            self.assertIsNotNone(snapshot)
            snapshot["robot_handoff_ready"] = True
            from robot_state_machine import initialize_head_shoulders_targeting
            state = initialize_head_shoulders_targeting(
                {"status": "APPROVED", "signal_snapshot": snapshot})
        else:
            state, _ = (initialize_state({"status": "APPROVED", "timeframe": "1",
                                          "signal_snapshot": snapshot}) if wedge else
                        initialize_triangle_from_m5({"status": "APPROVED", "signal_snapshot": snapshot}))
        if l_shape or mirror:
            from robot_l_shape import initialize_state as initialize_l_shape
            snapshot = {
                "pattern": "MIRROR" if mirror else "L-shape", "symbol": symbol.value,
                "robot_handoff_ready": True, "scanner_source_timeframe": "1",
                ("mirror_entry" if mirror else "l_shape"): {
                    "direction": "LONG", "source_timeframe": "1",
                    "breakout_time_ms": (raw.approved_at_ms // 60_000 - 1) * 60_000,
                    "reference": "101", "stop": "99", "structural_stop": "99",
                    "target": "109", "stop_kind": "STRUCTURAL",
                    "potential_percent": "7", "reward_risk": "4",
                },
            }
            if mirror:
                terms = snapshot["mirror_entry"]
                terms.update(stop="100.6", structural_stop="100.6",
                             level_id="lvl-test", level_timeframe="1", level_source="swing_zone",
                             level_pattern=None, level_side="lower", level_breakout_direction="DOWN",
                             confirmation={"kind": "ENGULFING", "timeframe": "1",
                                           "close_time_ms": terms["breakout_time_ms"] + 60_000})
            if stop_retry and mirror:
                # Enough real reward for two attempts under the ordinary
                # MIRROR R0 gate; the test does not enable paper_test.
                terms["target"] = "120"
            state, _ = initialize_l_shape({"status": "APPROVED", "signal_snapshot": snapshot})
        frames = deepcopy(detached["book_frames"])
        frames[-3][1]["data"]["b"] = [["101.5", "10"]]
        detached = {**detached, "book_frames": frames}

        def reflected_price(price):
            return str(Decimal("202") - Decimal(price))

        if descending:
            # Mirror the synthetic L2 and publicTrade evidence, including REST
            # overlap; production receipt, Admission and execution stay real.
            mirrored_frames = []
            for stamp, frame in frames:
                data = frame["data"]
                mirrored_frames.append((stamp, {**frame, "data": {**data,
                    "b": [[reflected_price(price), qty] for price, qty in data["a"]],
                    "a": [[reflected_price(price), qty] for price, qty in data["b"]],
                }}))
            prints = tuple(replace(p, price=Decimal(reflected_price(p.price)),
                                   side="Sell" if p.side == "Buy" else "Buy")
                           for p in detached["tape"]["prints"])
            detached = {**detached, "book_frames": tuple(mirrored_frames),
                        "tape": {**detached["tape"], "prints": prints}}
            recent = deepcopy(recent)
            for row in recent["result"]["list"]:
                row["price"] = reflected_price(row["price"])
                row["side"] = "Sell" if row["side"] == "Buy" else "Buy"
        ctx = _Context(detached["tape"])
        hub = SimpleNamespace(
            list_contexts=lambda: (ctx,),
            subscribe_flow_only=lambda _: ctx,
            release_flow_only=lambda _: None,
            promote_flow_research_book=lambda context, rolling=False: True,
            private_passive_wedge_snapshot=lambda _: detached,
            retain_box_flow_for_promotion=lambda context, expires_at_ms: True,
            release_box_flow_handoff=lambda _: None,
        )
        clock = [offset - 4 * 3_600_000]
        def book(bid, ask, depth="1000"):
            if descending:
                bid, ask = reflected_price(ask), reflected_price(bid)
            return NormalizedOrderBook(
                symbol=symbol, health=BookHealth.READY, received_at_ms=clock[0],
                bids=(PriceLevel(Price(Decimal(bid)), Quantity(Decimal(depth))),),
                asks=(PriceLevel(Price(Decimal(ask)), Quantity(Decimal(depth))),),
                available_depth=1, source_generation=1,
                source_sequence=clock[0], source_update_id=clock[0],
                source_event_at_ms=clock[0],
            )
        current_book = [None]
        provider = SimpleNamespace(get_book=lambda _: current_book[0],
                                   get_current_book_update=lambda _: None)
        instrument = _instrument(symbol.value)
        if descending_safe_lot or head_shoulders:
            self.assertTrue(descending or head_shoulders)
            instrument = replace(instrument, quantity_step=Decimal("0.03"),
                                 min_order_quantity=Decimal("0.03"))
        with tempfile.TemporaryDirectory() as temp, patch("time.time", side_effect=lambda: clock[0] / 1000 + 0.0001), patch.dict(
                os.environ, {"BYBITSCANNER_PAPER_DAILY_LOSS_GATE": "ENABLED",
                             "ROBOT_MIN_ENTRY_RR": "1.5",
                             "BYBITSCANNER_MIRROR_STANDALONE_ROBOT": "1"}):
            db = Path(temp) / "paper.sqlite3"
            runtime = SerializedPaperRuntime(lambda: create_configured_paper_runtime(
                db, book_provider=provider, instrument_snapshot=instrument,
                instrument_provider=lambda _: instrument,
                robot_closed_candle_provider=lambda _: None,
                robot_latest_geometry_index_provider=lambda *_: (
                    snapshot["geometry"]["current_index"] + 5 if scanner_produced else 105),
            ))
            observer = None
            try:
                clock[0] = raw.approved_at_ms
                started = start_robot(database_path=db, clock_ms=lambda: clock[0])
                self.assertEqual((started.mode, started.recovery_status), ("ROBOT_RUNNING", "READY"))
                def stage(owner):
                    row, created = owner.store.create_robot_candidate(
                        candidate_id=raw.candidate_id, trading_account_id=account,
                        symbol=symbol, status="APPROVED", signal_snapshot=snapshot,
                        approved_at_ms=clock[0], updated_at_ms=clock[0])
                    self.assertTrue(created)
                    if not wedge and not l_shape and not mirror and not head_shoulders:
                        from terminal.application.robot_portfolio import TARGETING_CAPITAL_STAGE
                        state["entry_capital_stage"] = {
                            "stage": TARGETING_CAPITAL_STAGE, "snapshot_sha256": row.snapshot_sha256}
                    return owner.store.save_robot_candidate_state(
                        row.candidate_id, status="APPROVED", robot_state=state,
                        expected_revision=row.state_revision, updated_at_ms=clock[0])
                if compression or head_shoulders:
                    from robot_candidate_store import create_signal_snapshot
                    from terminal.application.robot_admission import admit_robot_candidate, RobotAdmissionRejected
                    from terminal.application.robot_portfolio import TARGETING_CAPITAL_STAGE
                    candidates = Path(temp) / "scanner-candidates"
                    identity = "descending-native-e2e" if descending else "ascending-native-e2e"
                    create_signal_snapshot(snapshot, timeframe="5", store_dir=candidates, candidate_id=identity)
                    create_signal_snapshot(snapshot, timeframe="5", store_dir=candidates, candidate_id="ascending-duplicate")
                    def admit(owner, candidate_id):
                        with owner.store.robot_admission_transaction():
                            return admit_robot_candidate(candidate_id, store_dir=candidates,
                                transaction_store=owner.store, mark_legacy_approved=False,
                                clock_ms=lambda: clock[0])
                    record, created = runtime.call(lambda owner: admit(owner, identity))
                    self.assertTrue(created)
                    self.assertEqual(record.signal_snapshot["pattern"], snapshot["pattern"])
                    self.assertEqual(record.robot_state["entry_capital_stage"]["stage"], TARGETING_CAPITAL_STAGE)
                    self.assertIsNone(runtime.call(lambda owner: owner.store.get_robot_reentry_attempt_index(
                        account, record.candidate_id)))
                    with self.assertRaises(RobotAdmissionRejected):
                        runtime.call(lambda owner: admit(owner, "ascending-duplicate"))
                else:
                    record = runtime.call(stage)
                from terminal.application.robot_portfolio import collect_portfolio_facts
                def occupied(owner):
                    facts = collect_portfolio_facts(owner.store, account, auto_decisions=())
                    self.assertTrue(facts["available"])
                    return facts["occupied_ro"]
                self.assertEqual(runtime.call(occupied), 1 if wedge or l_shape or mirror else 0)
                self.assertEqual(record.robot_state["direction"], direction if wedge or l_shape or mirror else None)
                if hs_retire:
                    from terminal.application.robot_breakout_monitor import RobotBreakoutMonitor
                    from geometry.head_shoulders import head_shoulders_neckline_price
                    clock[0] = snapshot["scanner_source_candle_time_ms"] + 600000
                    neck = head_shoulders_neckline_price(snapshot, clock[0])
                    def closed(price):
                        return ({"closed": True, "timeframe": "5",
                                 "time_ms": clock[0]-300000,
                                 "high": price+0.1, "low": price-0.1, "close": price},)
                    live = closed(neck + (1 if descending else -1))
                    terminal = closed(neck + (-1 if descending else 1))
                    def verify(owner):
                        evidence = [None]
                        def forbidden(*args):
                            raise AssertionError("inert targeting must not execute or use M1")
                        monitor = RobotBreakoutMonitor(
                            lambda: owner.store, account, get_closed_candle=forbidden,
                            get_head_shoulders_candles=lambda *_: evidence[0],
                            action_executor=SimpleNamespace(),
                            tick_size_provider=forbidden, clock_ms=lambda: clock[0],
                        )
                        for item in (None, (), live):
                            evidence[0] = item
                            self.assertEqual(monitor.tick(), ())
                            self.assertEqual(owner.store.get_robot_candidate(record.candidate_id), record)
                        # Changed revision and unproven lineage both preserve
                        # the current candidate, even with terminal candles.
                        self.assertFalse(monitor._advance_one(
                            replace(record, state_revision=record.state_revision+1),
                            hs_candles=terminal))
                        evidence[0] = terminal
                        with patch.object(owner.store, "prove_approved_candidate_never_traded",
                                          return_value=False):
                            self.assertEqual(monitor.tick(), ())
                        self.assertEqual(owner.store.get_robot_candidate(record.candidate_id), record)
                        self.assertEqual(monitor.tick(), (record.candidate_id,))
                        retired = owner.store.get_robot_candidate(record.candidate_id)
                        self.assertEqual(retired.status, "INVALIDATED")
                        self.assertEqual(retired.robot_state["execution"]["stopped_without_entry_reason"],
                                         "HEAD_SHOULDERS_FORMATION_TERMINAL")
                        self.assertEqual(owner.store.load_active_robot_candidates_for_symbol(account, symbol), ())
                        self.assertIsNone(owner.store.get_robot_reentry_attempt_index(account, record.candidate_id))
                        self.assertEqual(monitor.tick(), ())
                    runtime.call(verify)
                    return
                if not defer_wedge:
                    clock[0] = now
                    current_book[0] = book("101.5", "102")
                observer = PatternFlowObserver(hub, _REST(recent, None, None), db,
                    clock_ms=lambda: clock[0], get_candidates=lambda: (record,))
                def bind(owner):
                    owner.bind_robot_pattern_flow_observer(
                        observer.get, box_impulse_source_current=observer.box_impulse_source_current,
                        box_impulse_observer=observer)
                    if prepared_dispatch:
                        owner._robot_command_dispatcher = runtime.call
                    owner.bind_robot_entry_coverage(lambda _: True, lambda _: None,
                                                    box_impulse_ready=lambda _: True)
                    owner.bind_autopilot_protection_health(lambda: True)
                runtime.call(bind)
                if defer_wedge:
                    from terminal.application.robot_admission import candidate_snapshot_sha256
                    def stage_wedge(owner):
                        with owner.store.robot_admission_transaction():
                            owner.store.create_robot_reentry_campaign(
                                account=account, campaign_id="wedge-first-campaign",
                                first_candidate_id=record.candidate_id,
                                frozen_thesis_sha256=candidate_snapshot_sha256(snapshot),
                                direction=direction, original_risk_budget_usdt=Decimal("10"),
                                reserved_risk_usdt=Decimal("10"), reserved_at_ms=raw.approved_at_ms)
                        monitor = owner._robot_breakout_monitor
                        with patch.object(monitor, "_get_closed_candle", side_effect=AssertionError(
                                "native targeting must not read candles")):
                            self.assertIn(record.candidate_id, monitor.tick())
                        return owner.store.get_robot_candidate(record.candidate_id)
                    record = runtime.call(stage_wedge)
                    self.assertIn("entry_capital_stage", record.robot_state)
                    self.assertEqual(runtime.call(occupied), 0)
                    # Market proof must occur strictly after the new revision.
                    self.assertLess(record.updated_at_ms, window[0])
                    clock[0] = now
                    current_book[0] = book("101.5", "102")
                self.assertEqual(observer.once(), 0)
                self.assertTrue(observer.recent_once())
                if prepared_dispatch:
                    from terminal.application.robot_portfolio import read_native_monitor_selection
                    if unrelated_portfolio_write:
                        # Only this disposable test DB owns this unrelated table.
                        # Establish it BEFORE taking the real portfolio witness.
                        from contextlib import closing
                        with closing(__import__("sqlite3").connect(db)) as external, external:
                            external.execute("CREATE TABLE test_unrelated_write (value INTEGER)")
                            external.execute("INSERT INTO test_unrelated_write VALUES (1)")
                        def reservation_state(owner):
                            return (
                                owner.store.get_robot_reentry_attempt_index(account, record.candidate_id),
                                owner.store.get_robot_reentry_attempt_risk(account, record.candidate_id),
                            )
                        reservation_before = runtime.call(reservation_state)
                    read_native_monitor_selection(
                        db, (record,), on_prepared=lambda value: setattr(
                            observer, "_prepared_native_portfolio", value))
                    self.assertIsNotNone(observer._prepared_native_portfolio)
                    if stale_portfolio:
                        from contextlib import closing
                        with closing(__import__("sqlite3").connect(db)) as external, external:
                            external.execute("UPDATE robot_candidates SET updated_at_ms=updated_at_ms+1 "
                                             "WHERE candidate_id=?", (record.candidate_id,))
                if head_shoulders:
                    receipt, = observer.get_head_shoulders_recent(record)
                    self.assertEqual(receipt.absorption.direction, direction)
                    self.assertTrue(observer.pin_head_shoulders_recent_for_entry(record))
                    intent_key = "head_shoulders_impulse_intent"
                    def commit(owner, evidence=()):
                        return owner._robot_commit_head_shoulders_impulse_entry(
                            record, started.version, ({}, 5000), instrument, hs_candles=evidence)
                    self.assertIsNone(runtime.call(lambda owner: commit(owner, None)))
                    self.assertIsNone(runtime.call(lambda owner: owner.store.get_robot_reentry_attempt_index(
                        account, record.candidate_id)))
                    def verify_no_candle_entry(owner):
                        monitor = owner._robot_breakout_monitor
                        with patch.object(monitor, "_get_closed_candle",
                                          side_effect=AssertionError("H&S candle entry forbidden")):
                            self.assertFalse(monitor._advance_one(record))
                        self.assertEqual(owner.store.get_robot_candidate(record.candidate_id), record)
                    runtime.call(verify_no_candle_entry)
                    committed = runtime.call(commit)
                    self.assertIsNotNone(committed, "H&S real owner entry refused")
                    self.assertEqual(runtime.call(lambda owner: owner.store.get_robot_reentry_attempt_index(
                        account, record.candidate_id)), 1)
                    self.assertTrue(observer.head_shoulders_impulse_source_current(
                        committed, ready_version=started.version))
                    self.assertIsNone(runtime.call(commit))
                elif wedge or l_shape or mirror:
                    from terminal.application.robot_admission import candidate_snapshot_sha256
                    pin = (observer.pin_mirror_recent_for_entry if mirror else
                           observer.pin_l_shape_recent_for_entry if l_shape else observer.pin_wedge_recent_for_entry)
                    source_current = (observer.mirror_impulse_source_current if mirror else
                                      observer.l_shape_impulse_source_current if l_shape
                                      else observer.wedge_impulse_source_current)
                    event_valid = (observer.mirror_impulse_event_valid if mirror else
                                   observer.l_shape_impulse_event_valid if l_shape
                                   else observer.wedge_impulse_event_valid)
                    intent_key = ("mirror_impulse_intent" if mirror else
                                  "l_shape_impulse_intent" if l_shape else "wedge_impulse_intent")
                    self.assertTrue(pin(record))
                    if not l_shape and not mirror:
                        self.assertEqual(wedge_flow_bounds(record, window[0]),
                                         (Decimal("101"), Decimal("103")) if descending else
                                         (Decimal("99"), Decimal("101")))
                    prepared = None
                    def commit(owner):
                        if mirror:
                            return owner._robot_commit_mirror_impulse_entry(
                                record, started.version, ({}, 5000), instrument,
                                prepared_campaign=prepared)
                        call = (owner._robot_commit_l_shape_impulse_entry if l_shape
                                else owner._robot_commit_wedge_impulse_entry)
                        return call(record, started.version, ({}, 5000), instrument)
                    if not defer_wedge:
                        self.assertIsNone(runtime.call(commit))
                    def reserve(owner, risk):
                        with owner.store.robot_admission_transaction():
                            owner.store.create_robot_reentry_campaign(
                                account=account, campaign_id="native-first-campaign",
                                first_candidate_id=record.candidate_id,
                                frozen_thesis_sha256=candidate_snapshot_sha256(snapshot),
                                direction=direction, original_risk_budget_usdt=risk * 3 if stop_retry else risk,
                                reserved_risk_usdt=risk, reserved_at_ms=raw.approved_at_ms)
                    if not defer_wedge:
                        runtime.call(lambda owner: reserve(owner, Decimal("10")))
                    def verify_no_candle_entry(owner):
                        monitor = owner._robot_breakout_monitor
                        if l_shape or mirror:
                            # A real retest would previously have permitted a candle entry.
                            # The native path must not advance or revise the candidate.
                            candle = {"time_ms": clock[0], "low": "101", "high": "103"}
                            with patch.object(monitor, "_get_closed_candle", return_value=candle):
                                self.assertFalse(monitor._advance_one(record))
                        else:
                            with patch.object(monitor, "_get_closed_candle", side_effect=AssertionError(
                                    "first Wedge must not read a candle for entry")):
                                self.assertFalse(monitor._advance_one(record))
                                if defer_wedge:
                                    with patch.object(monitor, "_wedge_native_first_entry", False):
                                        self.assertTrue(monitor._wedge_first_targeting(record))
                                        self.assertFalse(monitor._advance_one(record))
                        self.assertEqual(owner.store.get_robot_candidate(record.candidate_id), record)
                        self.assertEqual(owner.store.load_active_paper_limits(account, symbol), ())
                    runtime.call(verify_no_candle_entry)
                    if mirror:
                        import mirror_retest_robot as policy
                        from geometry.naked_retest import Boundary
                        from robot_entry_limit import build_mirror_impulse_limit_research
                        from terminal.application.triangle_impulse_entry import prepare_mirror_impulse_campaign
                        from dataclasses import replace
                        def prepare(owner, *, active=True):
                            receipt = observer.get_pinned_mirror_recent(record)
                            quote = build_mirror_impulse_limit_research(
                                record, receipt, current_book[0], tick_size=instrument.tick_size, now_ms=clock[0])
                            volume = owner._robot_context.context_for(symbol.value).one_wv_usdt
                            mirror_policy = policy.MirrorRobotPolicy(
                                candles=None, account_risk_limit_usdt=lambda _: Decimal("100"),
                                quantity_step=lambda _: instrument.quantity_step,
                                one_wv_usdt=lambda: volume)
                            campaign = {
                                "campaign_id": "mirror-first-campaign", "campaign_direction": "LONG",
                                "boundary": Boundary.horizontal("lvl-test", float(snapshot["mirror_entry"]["target"]),
                                                                as_of_time_ms=raw.approved_at_ms),
                                "state": {"phase": policy.PHASE_CAMPAIGN_ACTIVE if active else policy.PHASE_RETEST_PROVEN},
                            }
                            prior = owner._robot_breakout_monitor._mirror_prior_attempts(
                                record, campaign, owner.store.load_robot_candidates_for_symbol(account, symbol))
                            return prepare_mirror_impulse_campaign(
                                owner.store, record, quote,
                                decide=lambda host, plan: policy.plan_standalone_attachment(
                                    mirror_policy, direction=plan.direction, entry_price=plan.quoted_price,
                                    stop_price=plan.stop_price, target_price=plan.take_price,
                                    campaign=campaign, prior_attempts=prior, now_ms=clock[0]))
                        self.assertIsNone(runtime.call(lambda owner: prepare(owner, active=False)))
                        self.assertIsNone(runtime.call(commit))  # risk reservation alone is insufficient
                        prepared = runtime.call(prepare)
                        self.assertIsNotNone(prepared, "MIRROR campaign policy refused exact quote")
                        original_prepared = prepared
                        prepared = replace(prepared, revision=record.state_revision + 1)
                        self.assertIsNone(runtime.call(commit))  # stale campaign must not submit
                        prepared = original_prepared
                    if wedge and prepared_dispatch:
                        # The historical driver calls its own commit adapter.
                        # Exercise the actual off-owner PAPER dispatch, real
                        # prepared portfolio witness, serialized command and
                        # original short deadline before the normal fill path.
                        observer.release_wedge_entry_pin()
                        owner = runtime.call(lambda current: current)
                        original_arm = owner._arm_robot_entry_coverage
                        released = []
                        original_release = owner._release_robot_entry_coverage

                        def delayed_arm(symbol):
                            result = original_arm(symbol)
                            if unrelated_portfolio_write:
                                self.assertTrue(result)
                                # An unrelated committed write changes SQLite's
                                # database-wide version, not the candidate or risk.
                                with closing(__import__("sqlite3").connect(db)) as external, external:
                                    changed = external.execute(
                                        "UPDATE test_unrelated_write SET value=2 WHERE value=1")
                                    self.assertEqual(changed.rowcount, 1)
                            clock[0] += dispatch_delay_ms
                            if dispatch_delay_ms and not dispatch_expect_refusal:
                                current_book[0] = book("101.5", "102")
                            return result

                        def release(symbol):
                            released.append(symbol)
                            return original_release(symbol)

                        stages = []
                        committed = None
                        from terminal.application import robot_portfolio
                        actual_reader = robot_portfolio.read_native_monitor_selection
                        refreshes = []
                        refresh_snapshots = []
                        def refresh(*args, **kwargs):
                            self.assertFalse(owner.store.is_owned_by_current_thread())
                            refreshes.append(clock[0])
                            publish = kwargs["on_prepared"]
                            def capture(snapshot):
                                if snapshot is not None:
                                    refresh_snapshots.append(snapshot)
                                publish(snapshot)
                            kwargs["on_prepared"] = capture
                            selected = actual_reader(*args, **kwargs)
                            if portfolio_refresh_failure == "stale":
                                with closing(__import__("sqlite3").connect(db)) as external, external:
                                    changed = external.execute(
                                        "UPDATE test_unrelated_write SET value=3 WHERE value=2")
                                    self.assertEqual(changed.rowcount, 1)
                            elif portfolio_refresh_failure == "expired":
                                clock[0] += 5001
                            else:
                                clock[0] += 200
                                current_book[0] = book("101.5", "102")
                            return selected
                        def dispatch(host, epoch):
                            nonlocal committed
                            committed = owner._dispatch_wedge_impulse_entry(host, epoch)
                            return committed is not None
                        with patch.object(owner, "_arm_robot_entry_coverage", side_effect=delayed_arm), patch.object(
                                owner, "_release_robot_entry_coverage", side_effect=release), patch.object(
                                observer, "_native_stage", side_effect=stages.append), patch.object(
                                robot_portfolio, "read_native_monitor_selection", side_effect=refresh):
                            observer._notify_boundary_owner(dispatch, record, started.version)
                        self.assertEqual(len(refreshes), 1 if unrelated_portfolio_write else 0)
                        self.assertEqual(len(refresh_snapshots), len(refreshes))
                        self.assertTrue(all(item.connection is None for item in refresh_snapshots))
                        if dispatch_expect_refusal:
                            self.assertEqual(stages[:2], ["boundary_owner_notified", "boundary_owner_refused"])
                            self.assertEqual(len(stages), 3)
                            self.assertTrue(stages[2].startswith("boundary_reject_"))
                            self.assertNotEqual(stages[2], "boundary_reject_unproven")
                            if unrelated_portfolio_write:
                                reason = ("boundary_reject_commit_prepared_portfolio_stale"
                                          if portfolio_refresh_failure == "stale"
                                          else "boundary_reject_dispatch_portfolio_refresh_window")
                                self.assertEqual(stages[2], reason)
                                self.assertEqual(runtime.call(reservation_state), reservation_before)
                            self.assertIsNone(committed)
                            self.assertEqual(released, [symbol.value])
                            self.assertIsNone(observer.get_pinned_wedge_recent(record))
                            self.assertEqual(runtime.call(lambda current:
                                current.store.get_robot_candidate(record.candidate_id)), record)
                            self.assertEqual(runtime.call(lambda current:
                                current.store.load_active_paper_limits(account, symbol)), ())
                            self.assertIsNone(runtime.call(lambda current:
                                current.store.get_open_robot_trade_for_symbol(account, symbol)))
                            return
                        self.assertEqual(released, [])
                    else:
                        committed = runtime.call(commit)
                    self.assertIsNotNone(committed, "native fixed-direction first-reservation entry refused")
                    intent = committed.robot_state["execution"][intent_key]
                    if unrelated_portfolio_write:
                        from terminal.market_data.passive_box_replay import RECENT_BOX_MAX_AGE_MS
                        self.assertEqual(intent["flow_end_ms"], window[1])
                        self.assertEqual(intent["expires_at_ms"], window[1] + RECENT_BOX_MAX_AGE_MS)
                    self.assertEqual(committed.robot_state["phase"],
                                     "MIRROR_IMPULSE_ENTRY" if mirror else
                                     "L_SHAPE_IMPULSE_ENTRY" if l_shape else "WEDGE_IMPULSE_ENTRY")
                    if mirror:
                        self.assertEqual(committed.robot_state["retest_time_ms"], record.robot_state["retest_time_ms"])
                        self.assertEqual(committed.robot_state["execution"]["mirror"]["campaign_id"],
                                         "mirror-first-campaign")
                        self.assertLessEqual(Decimal(intent["reserved_loss"]),
                                             Decimal(committed.robot_state["execution"]["mirror"]["worst_case_usdt"]))
                    else:
                        self.assertIsNone(committed.robot_state["retest_time_ms" if l_shape else "breakout_index"])
                    self.assertEqual(runtime.call(lambda owner: owner.store.get_robot_reentry_attempt_index(
                        account, record.candidate_id)), 1)
                    self.assertEqual(runtime.call(lambda owner: owner.store.get_robot_reentry_attempt_risk(
                        account, record.candidate_id)), Decimal("10"))
                    self.assertLessEqual(Decimal(intent["reserved_loss"]), Decimal("10"))
                    self.assertEqual(len(runtime.call(lambda owner: owner.store.load_active_paper_limits(
                        account, symbol))), 1)
                    self.assertIsNone(runtime.call(commit))
                    self.assertTrue(source_current(committed, ready_version=started.version))
                    self.assertFalse(source_current(committed, ready_version=started.version+1))
                    self.assertTrue(event_valid(
                        committed, current_book[0], ready_version=started.version, now_ms=clock[0]))
                    self.assertFalse(event_valid(
                        committed, book("99.9", "100"), ready_version=started.version, now_ms=clock[0]))
                    tampered = deepcopy(committed)
                    tampered.robot_state["execution"][intent_key]["stop_price"] = "99"
                    self.assertFalse(source_current(tampered, ready_version=started.version))
                else:
                    self.assertEqual(len(observer.get_triangle_recent(record)), 1)
                    if not prepared_dispatch:
                        self.assertTrue(observer.pin_triangle_recent_for_entry(record))
                    flow_bounds = triangle_flow_bounds(record, window[0])
                    if scanner_produced:
                        self.assertIsNotNone(flow_bounds)
                        lower, upper = flow_bounds
                        self.assertEqual(lower if descending else upper, expected_terms[0])
                        self.assertLess(lower, Decimal("102" if descending else "100"))
                        self.assertGreater(upper, Decimal("102" if descending else "100"))
                    else:
                        self.assertEqual(flow_bounds,
                                         (Decimal("101"), Decimal("103")) if descending else
                                         (Decimal("99"), Decimal("101")))
                    pin = observer.pin_triangle_recent_for_entry
                    source_current = observer.triangle_impulse_source_current
                    intent_key = "triangle_impulse_intent"
                    def commit(owner):
                        return owner._robot_commit_triangle_impulse_entry(
                            record, started.version, ({}, 5000), instrument)
                    def verify_no_candle_entry(owner):
                        with patch.object(owner._robot_breakout_monitor, "_get_closed_candle",
                                          side_effect=AssertionError("Triangle candle entry forbidden")):
                            self.assertFalse(owner._robot_breakout_monitor._advance_one(record))
                    if compression:
                        receipt, = observer.get_triangle_recent(record)
                        self.assertEqual(receipt.pattern, pattern)
                        self.assertEqual(receipt.absorption.direction, direction)
                        from robot_protection import (
                            RobotProtectionError, triangle_frozen_reference_target,
                            triangle_latest_opposite_extreme,
                        )
                        self.assertEqual(triangle_frozen_reference_target(record.signal_snapshot, direction),
                                         expected_terms)
                        with self.assertRaises(RobotProtectionError):
                            triangle_latest_opposite_extreme(record.signal_snapshot, "LONG" if descending else "SHORT")
                        invalid = deepcopy(record.signal_snapshot)
                        del invalid["geometry"]["pair_metrics"]["anchor_sequence"]["first_wave_anchors"]
                        with self.assertRaises(RobotProtectionError):
                            triangle_frozen_reference_target(invalid, direction)
                        runtime.call(verify_no_candle_entry)
                        self.assertIsNone(runtime.call(lambda owner: owner.store.get_robot_reentry_attempt_index(
                            account, record.candidate_id)))
                    if compression:
                        from robot_entry_limit import freeze_triangle_impulse_intent, RobotEntryLimitError

                        freeze_trace = []

                        def trace_freeze(*args, **kwargs):
                            try:
                                result = freeze_triangle_impulse_intent(*args, **kwargs)
                            except RobotEntryLimitError as exc:
                                cause = exc
                                while cause is not None:
                                    freeze_trace.append(f"{type(cause).__name__}: {cause}")
                                    cause = cause.__cause__
                                raise
                            freeze_trace.append("protected quote frozen")
                            return result

                        from terminal.application import triangle_impulse_entry, robot_reentry_adapter, robot_portfolio
                        reserve = triangle_impulse_entry.reserve_triangle_first_impulse
                        propose = robot_reentry_adapter.triangle_first_impulse_campaign_proposal

                        def trace_reserve(*args, **kwargs):
                            result = reserve(*args, **kwargs)
                            freeze_trace.append(f"reservation returned {result is not None}")
                            return result

                        def trace_propose(*args, **kwargs):
                            result = propose(*args, **kwargs)
                            freeze_trace.append(f"campaign proposal: {result is not None}")
                            return result

                        class TracedRollback(triangle_impulse_entry._RollbackEntry):
                            def __init__(self, message):
                                freeze_trace.append(f"rollback: {message}")
                                super().__init__(message)

                        # Observe actual owner decisions; no extra quote,
                        # clock, reserve, order or risk evaluation.
                        with patch("robot_entry_limit.freeze_triangle_impulse_intent", side_effect=trace_freeze), \
                             patch.object(triangle_impulse_entry, "reserve_triangle_first_impulse", side_effect=trace_reserve), \
                             patch.object(robot_reentry_adapter, "triangle_first_impulse_campaign_proposal", side_effect=trace_propose), \
                             patch.object(robot_portfolio, "entry_capital_available",
                                          side_effect=AssertionError("repeated portfolio collector")), \
                             patch.object(triangle_impulse_entry, "_RollbackEntry", TracedRollback):
                            committed = runtime.call(commit)
                        if descending and not descending_safe_lot:
                            self.assertIsNone(committed, freeze_trace)
                            self.assertEqual(freeze_trace, [
                                "protected quote frozen", "campaign proposal: True",
                                "reservation returned True",
                                "rollback: Triangle normalized risk or source no longer admissible",
                            ])
                            self.assertEqual(runtime.call(lambda owner: owner.store.get_robot_candidate(
                                record.candidate_id)), record)
                            self.assertEqual(runtime.call(lambda owner: owner.store.load_active_paper_limits(
                                account, symbol)), ())
                            self.assertFalse(runtime.call(lambda owner: owner.store.load_active_robot_entry_orders(
                                account, symbol)))
                            self.assertIsNone(runtime.call(lambda owner: owner.store.get_robot_reentry_attempt_index(
                                account, record.candidate_id)))
                            self.assertIsNone(runtime.call(lambda owner: owner.store.get_open_robot_trade_for_symbol(
                                account, symbol)))
                            self.assertEqual(runtime.call(occupied), 0)
                            self.assertEqual(runtime.call(lambda owner: owner.store.get_robot_runtime_state(
                                account)).recovery_status, "READY")
                            return
                        self.assertIsNotNone(
                            committed, f"native {pattern} entry refused; freeze trace={freeze_trace!r}")
                        if descending_safe_lot:
                            intent = committed.robot_state["execution"][intent_key]
                            self.assertEqual(Decimal(intent["price"]), Decimal("100"))
                            self.assertEqual(Decimal(intent["stop_price"]), Decimal("101.5"))
                            self.assertEqual(Decimal(intent["quantity"]), Decimal("2.49"))
                            self.assertEqual(Decimal(intent["maximum_allowed_loss"]), Decimal("4.55"))
                            self.assertEqual(Decimal(intent["reserved_loss"]), Decimal("4.534041"))
                            self.assertEqual(runtime.call(lambda owner: owner.store.get_robot_reentry_attempt_risk(
                                account, record.candidate_id)), Decimal("4.55"))
                    else:
                        if prepared_dispatch:
                            owner = runtime.call(lambda current: current)
                            with patch.object(owner, "_prepare_autopilot_daily_marks",
                                              return_value=({}, 5000)):
                                committed = owner._dispatch_triangle_impulse_entry(record, started.version)
                            if not stale_portfolio:
                                self.assertIsNotNone(committed)
                            if stale_portfolio:
                                self.assertIsNone(committed)
                                self.assertEqual(runtime.call(lambda current:
                                    current.store.load_active_paper_limits(account, symbol)), ())
                                self.assertIsNone(runtime.call(lambda current:
                                    current.store.get_robot_reentry_attempt_index(
                                        account, record.candidate_id)))
                                return
                        else:
                            committed = runtime.call(commit)
                        self.assertIsNotNone(committed, "native Triangle admission/entry refused")
                    if compression:
                        self.assertEqual(committed.signal_snapshot, record.signal_snapshot)
                        self.assertEqual(committed.robot_state["pattern"], pattern)
                        self.assertEqual(committed.robot_state["direction"], direction)
                        self.assertEqual(runtime.call(lambda owner: owner.store.get_robot_reentry_attempt_index(
                            account, record.candidate_id)), 1)
                        self.assertIsNone(runtime.call(commit))
                order_id = committed.robot_state["execution"]["limit_order_id"]
                if not mirror:
                    # An actual durable standalone LIMIT must be a bounded
                    # account obligation, not a global ban on other symbols.
                    from mirror_retest_sidecar import read_account_facts
                    from terminal.application.ikigai_box_first_grid import _box_impulse_account_limit
                    from terminal.application.triangle_impulse_entry import native_pending_entry_loss

                    def prove_pending(owner):
                        store = owner.store
                        with store.read_snapshot():
                            order = store.get_paper_limit(order_id, account)
                            loss = Decimal(committed.robot_state["execution"][intent_key]["reserved_loss"])
                            self.assertEqual(native_pending_entry_loss(store, committed, order), loss)
                            tampered = deepcopy(committed)
                            tampered.robot_state["execution"][intent_key]["reserved_loss"] = "0.01"
                            self.assertIsNone(native_pending_entry_loss(store, tampered, order))
                            marks = lambda: ({}, 5000)
                            facts = read_account_facts(store, account, now_ms=clock[0], daily_marks=marks)
                            self.assertIn(loss, facts.committed_worst_case_usdt)
                            self.assertGreater(_box_impulse_account_limit(
                                store, account, now_ms=clock[0], daily_marks=marks), 0)

                    runtime.call(prove_pending)
                self.assertEqual(runtime.call(occupied), 1)
                self.assertEqual(committed.robot_state["phase"],
                                 "MIRROR_IMPULSE_ENTRY" if mirror else "L_SHAPE_IMPULSE_ENTRY" if l_shape else
                                 "WEDGE_IMPULSE_ENTRY" if wedge else
                                 "HEAD_SHOULDERS_IMPULSE_ENTRY" if head_shoulders else "TRIANGLE_IMPULSE_ENTRY")
                if not mirror:
                    self.assertIsNone(committed.robot_state["retest_time_ms" if l_shape else "breakout_index"])
                self.assertEqual(runtime.call(lambda owner: owner.robot_protection_coverage_roles()),
                                 {symbol.value: "ENTRY_PENDING"})
                self.assertIsNone(runtime.call(lambda owner: owner.store.get_open_robot_trade_for_symbol(
                    account, symbol)))
                quote_witness = delayed_quote_witness = None
                if wedge and prepared_dispatch:
                    from tests.historical_wedge_paper_preflight import NextQuoteWitness
                    original_order = runtime.call(lambda owner:
                        owner.store.get_paper_limit(order_id, account))
                    quote_witness = NextQuoteWitness(record, committed, original_order, started.version)
                    delayed_quote_witness = NextQuoteWitness(
                        record, committed, original_order, started.version, additional_wait_ms=200)

                def event(event_id, bid, ask, depth="1000"):
                    clock[0] += 100
                    current_book[0] = book(bid, ask, depth)
                    if quote_witness is not None:
                        quote_witness.observe(current_book[0])
                        delayed_quote_witness.observe(current_book[0])
                    return runtime.call(lambda owner: owner.process_robot_market_event(
                        symbol.value, current_book[0], event_id=event_id, received_at_ms=clock[0]))
                if no_liquidity_expiry:
                    # Reproduce the *class* of the Rising archive refusal with
                    # synthetic quotes, through the real serialized PAPER owner.
                    # Never fabricate an archived quote or extend the frozen TTL.
                    intent = committed.robot_state["execution"][intent_key]
                    price = original_order.price
                    tick = instrument.tick_size
                    target = Decimal(intent["take_price"])
                    if descending:
                        price = Decimal(reflected_price(price))
                        target = Decimal(reflected_price(target))
                    self.assertLess(price + tick, target)
                    event("wedge-no-liquidity", str(price), str(price + tick))
                    self.assertEqual(quote_witness.report()["no_liquidity"], 1)
                    self.assertTrue(event_valid(
                        committed, current_book[0], ready_version=started.version,
                        now_ms=clock[0]))
                    pending = runtime.call(lambda owner: owner.store.get_paper_limit(order_id, account))
                    self.assertEqual(pending.status, "open")
                    self.assertEqual(pending.filled_quantity, 0)
                    # A formerly executable quote arriving after expiry cannot
                    # resurrect the order. The existing monitor owns retirement.
                    clock[0] = intent["expires_at_ms"]
                    event("wedge-marketable-after-deadline", "101.5", "102")
                    self.assertFalse(event_valid(
                        committed, current_book[0], ready_version=started.version,
                        now_ms=clock[0]))
                    # The normal monitor lives off the serialized owner and
                    # submits its cancel through RobotPaperActionExecutor.
                    # Calling it *inside* runtime.call would queue onto itself.
                    monitor = runtime.call(lambda owner: owner._robot_breakout_monitor)
                    try:
                        self.assertIn(record.candidate_id, monitor.tick())
                    finally:
                        monitor._close_local_store()
                    retired = runtime.call(lambda owner: owner.store.get_robot_candidate(record.candidate_id))
                    self.assertEqual(retired.status, "INVALIDATED")
                    self.assertEqual(retired.robot_state["execution"]["stopped_without_entry_reason"],
                                     "WEDGE_IMPULSE_ENTRY_TERMINAL_UNFILLED")
                    order = runtime.call(lambda owner: owner.store.get_paper_limit(order_id, account))
                    self.assertEqual(order.status, "cancelled")
                    self.assertEqual(order.filled_quantity, 0)
                    self.assertFalse(runtime.call(lambda owner:
                        owner.store.load_executions_for_order(account, order.order_id)))
                    self.assertEqual(runtime.call(lambda owner:
                        owner.store.load_active_paper_limits(account, symbol)), ())
                    self.assertIsNone(runtime.call(lambda owner:
                        owner.store.get_open_robot_trade_for_symbol(account, symbol)))
                    self.assertEqual(runtime.call(lambda owner: owner.store.get_robot_runtime_state(
                        account)).recovery_status, "READY")
                    return
                if target_before_fill:
                    event("mirror-target-before-fill", "109", "109.1")
                    event("mirror-return-after-target", "101.5", "102")
                    order = runtime.call(lambda owner: owner.store.get_paper_limit(order_id, account))
                    self.assertEqual(order.status, "cancelled")
                    self.assertEqual(order.filled_quantity, 0)
                    retired = runtime.call(lambda owner: owner.store.get_robot_candidate(record.candidate_id))
                    self.assertEqual(retired.status, "INVALIDATED")
                    self.assertEqual(retired.robot_state["invalidated_reason"], "MIRROR_FIRST_RETEST_BEFORE_FILL")
                    self.assertIsNone(runtime.call(lambda owner: owner.store.get_open_robot_trade_for_symbol(
                        account, symbol)))
                    return
                # A marketable quote inside the Triangle must not fill.
                event("triangle-inside", "99.9", "100")
                order = runtime.call(lambda owner: owner.store.get_paper_limit(order_id, account))
                self.assertEqual(order.filled_quantity, 0)
                if partial_exit is not None:
                    step = instrument.quantity_step
                    partial_quantity = (original_order.quantity / 2 // step) * step
                    self.assertGreaterEqual(partial_quantity, instrument.min_order_quantity)
                    self.assertLess(partial_quantity, original_order.quantity)
                    event("wedge-partial-fill", "101.5", "102", str(partial_quantity))
                else:
                    event("triangle-fill", "101.5", "102")
                trade = runtime.call(lambda owner: owner.store.get_open_robot_trade_for_symbol(account, symbol))
                self.assertIsNotNone(trade, "native ordered event did not finalize the Triangle fill")
                self.assertEqual(trade.candidate_id, record.candidate_id)
                self.assertEqual(trade.direction, direction)
                self.assertEqual(trade.entry_path, "LIMIT")
                self.assertGreater(trade.entry_quantity, 0)
                if partial_exit is not None:
                    order = runtime.call(lambda owner: owner.store.get_paper_limit(order_id, account))
                    self.assertEqual(order.status, "cancelled")
                    self.assertEqual(order.filled_quantity, partial_quantity)
                    self.assertEqual(trade.entry_quantity, partial_quantity)
                    self.assertEqual(runtime.call(lambda owner:
                        owner.store.load_active_paper_limits(account, symbol)), ())
                if quote_witness is not None:
                    report = quote_witness.report()
                    self.assertEqual(report["quotes"], 2)
                    self.assertEqual(report["fenced"], 1)
                    self.assertEqual(report["result"]["status"], "CONDITIONAL_MATCH")
                    self.assertEqual(Decimal(report["result"]["quantity"]), trade.entry_quantity)
                    self.assertEqual(Decimal(report["result"]["vwap"]), trade.average_entry)
                    delayed = delayed_quote_witness.report()
                    self.assertEqual(delayed["quotes"], 1)
                    self.assertEqual(delayed["fenced"], 0)
                    self.assertEqual(delayed["result"], report["result"])
                key = PositionKey(account, Category.LINEAR, symbol, 0)
                protection = runtime.call(lambda owner: owner.store.get_protection_projection(key))
                self.assertIsNotNone(protection)
                # The durable trade preserves raw strategy geometry; protection
                # must equal the exact executable ticks, as in Robot reconciliation.
                from terminal.application.normalization import normalize_limit_price
                from terminal.domain.models import OrderSide
                self.assertEqual(protection.status, "confirmed_active")
                self.assertIsNone(protection.pending_command_id)
                exit_side = OrderSide.BUY if descending else OrderSide.SELL
                self.assertEqual(protection.stop_loss, normalize_limit_price(
                    trade.stop_price, instrument.tick_size, exit_side))
                self.assertEqual(protection.take_profit, normalize_limit_price(
                    trade.take_price, instrument.tick_size, exit_side))
                if descending:
                    self.assertGreater(protection.stop_loss, trade.average_entry)
                    self.assertLess(protection.take_profit, trade.average_entry)
                else:
                    self.assertLess(protection.stop_loss, trade.average_entry)
                    self.assertGreater(protection.take_profit, trade.average_entry)
                if head_shoulders:
                    frozen_intent = committed.robot_state["execution"][intent_key]
                    self.assertEqual(trade.take_price, Decimal(frozen_intent["take_price"]))
                    self.assertLessEqual(Decimal(frozen_intent["reserved_loss"]), Decimal("4.55"))
                if compression:
                    frozen_intent = committed.robot_state["execution"][intent_key]
                    reference, geometric_target = expected_terms
                    self.assertEqual(Decimal(frozen_intent["take_price"]),
                                     reference + (geometric_target-reference)*Decimal("0.90"))
                    self.assertEqual(trade.take_price, Decimal(frozen_intent["take_price"]))
                if mirror:
                    self.assertEqual(trade.stop_price, Decimal("100.6") - instrument.tick_size)
                    self.assertEqual(trade.take_price, Decimal(snapshot["mirror_entry"]["target"]))
                self.assertEqual(runtime.call(lambda owner: owner.robot_protection_coverage_roles()),
                                 {symbol.value: "EXPOSURE"})
                self.assertEqual(runtime.call(lambda owner: owner.store.get_robot_candidate(
                    record.candidate_id)).status, "OPEN")
                if stop_retry:
                    # Actual first-attempt protected STOP, not inserted history.
                    stop = protection.stop_loss
                    event("native-first-stop", str(stop - instrument.tick_size), str(stop))
                    stopped = runtime.call(lambda owner: owner.store.get_robot_trade(trade.trade_id))
                    self.assertEqual(stopped.exit_reason, "STOP")
                    self.assertIsNotNone(stopped.exit_time_ms)
                    first_id, first_order_id = record.candidate_id, order_id
                    self.assertEqual(runtime.call(lambda owner: owner.store.get_robot_candidate(
                        first_id)).status, "CLOSED")
                    if mirror:
                        first_attachment = committed.robot_state["execution"]["mirror"]
                        observer.release_mirror_entry_pin()
                    elif wedge:
                        observer.release_wedge_entry_pin()
                    elif triangle:
                        observer.release_triangle_entry_pin()
                    else:
                        observer.release_l_shape_entry_pin()

                    # A second independent synthetic native window, strictly
                    # after a new frozen pattern confirmation and Admission.
                    # Wedge's M5 geometry anchor must itself postdate the STOP.
                    retry_shift = 600_000 if wedge or triangle else 120_000
                    raw2, detached, _, recent2, window2, now2 = L200WindowTests().recent_fixture(
                        day_offset=offset + retry_shift)
                    frames = deepcopy(detached["book_frames"])
                    frames[-3][1]["data"]["b"] = [["101.5", "10"]]
                    detached = {**detached, "book_frames": frames}
                    ctx = _Context(detached["tape"])
                    snapshot2 = deepcopy(snapshot)
                    if wedge or triangle:
                        snapshot2["scanner_source_candle_time_ms"] = source_ms + retry_shift
                        snapshot2["scanner_geometry_cursor"] = build_scanner_geometry_cursor_anchor(
                            geometry_index=100, source_candle_time_ms=source_ms + retry_shift,
                            timeframe="1")
                        payload = {"status": "APPROVED", "timeframe": "1", "signal_snapshot": snapshot2}
                        state2, _ = (initialize_triangle_from_m5(payload) if triangle else initialize_state(payload))
                    else:
                        terms2 = snapshot2["mirror_entry" if mirror else "l_shape"]
                        terms2["breakout_time_ms"] = (raw2.approved_at_ms // 60_000 - 1) * 60_000
                        if mirror:
                            terms2["confirmation"]["close_time_ms"] = terms2["breakout_time_ms"] + 60_000
                            # Independent new formation with a tighter structural
                            # stop, not a change to the original closed trade or
                            # the existing risk policy. The wider original stop
                            # is separately exercised by the denial case.
                            if not retry_over_budget:
                                terms2.update(stop="100.9", structural_stop="100.9")
                        state2, _ = initialize_l_shape({"status": "APPROVED", "signal_snapshot": snapshot2})
                    clock[0] = raw2.approved_at_ms
                    from terminal.application.robot_reentry_adapter import automatic_reentry_proposal
                    from terminal.application.robot_admission import _reserve_reentry_with_canonical_candidate
                    def admit_retry(owner):
                        store = owner.store
                        with store.robot_admission_transaction():
                            row, created = store.create_robot_candidate(
                                candidate_id=("native-mirror-retry" if mirror else
                                              "native-wedge-retry" if wedge else
                                              "native-triangle-retry" if triangle else "native-lshape-retry"),
                                trading_account_id=account,
                                symbol=symbol, status="APPROVED", signal_snapshot=snapshot2,
                                approved_at_ms=clock[0], updated_at_ms=clock[0])
                            self.assertTrue(created)
                            if triangle:
                                from terminal.application.robot_portfolio import TARGETING_CAPITAL_STAGE
                                state2["entry_capital_stage"] = {
                                    "stage": TARGETING_CAPITAL_STAGE, "snapshot_sha256": row.snapshot_sha256}
                            row = store.save_robot_candidate_state(
                                row.candidate_id, status="APPROVED", robot_state=state2,
                                expected_revision=row.state_revision, updated_at_ms=clock[0])
                            if triangle:
                                self.assertIsNone(row.robot_state["direction"])
                                self.assertIsNone(store.get_robot_reentry_attempt_index(account, row.candidate_id))
                                return row, None
                            proposal = automatic_reentry_proposal(
                                store, account, candidate_id=row.candidate_id, symbol=symbol,
                                snapshot=snapshot2, now_ms=clock[0])
                            self.assertIsNotNone(proposal)
                            self.assertEqual(proposal.campaign_id, "native-first-campaign")
                            self.assertTrue(proposal.previous_stop_exec_id)
                            self.assertGreater(proposal.confirmed_at_ms, stopped.exit_time_ms)
                            _reserve_reentry_with_canonical_candidate(store, row, proposal, now=clock[0])
                            return row, proposal.reserved_risk_usdt
                    record, retry_risk = runtime.call(admit_retry)
                    runtime.call(verify_no_candle_entry)
                    self.assertEqual(runtime.call(lambda owner: owner.store.get_robot_reentry_attempt_index(
                        account, record.candidate_id)), None if triangle else 2)
                    # No valid recent evidence yet, no retry order.
                    self.assertIsNone(runtime.call(commit))
                    if triangle:
                        self.assertIsNone(runtime.call(lambda owner: owner.store.get_robot_reentry_attempt_index(
                            account, record.candidate_id)))
                    observer._rest = _REST(recent2, None, None)
                    clock[0] = now2
                    current_book[0] = book("101.5", "102")
                    self.assertLess(record.updated_at_ms, window2[0])
                    self.assertEqual(observer.once(), 0)
                    self.assertTrue(observer.recent_once())
                    self.assertTrue(pin(record))
                    if mirror:
                        self.assertIsNone(runtime.call(commit))  # old attachment cannot authorize retry
                        self.assertIsNone(runtime.call(lambda owner: prepare(owner, active=False)))
                        prepared = runtime.call(prepare)
                        self.assertIsNotNone(prepared, "MIRROR retry R0 policy refused exact quote")
                        self.assertEqual(prepared.attachment["campaign_id"], first_attachment["campaign_id"])
                        self.assertEqual(prepared.attachment["r0_usdt"], first_attachment["r0_usdt"])
                        self.assertLessEqual(
                            Decimal(prepared.attachment["worst_case_usdt"]) +
                            max(Decimal(0), stopped.fees_costs_usdt - stopped.realized_pnl_usdt),
                            Decimal(prepared.attachment["budget_cap_usdt"]))
                        # Confirm the existing owner risk boundary explicitly.
                        # Use current 1 WV and the actual instrument step; a
                        # MIRROR R0 ALLOW is not an increase to reserved retry risk.
                        from terminal.application.normalization import floor_to_step
                        from terminal.application.robot_admission import read_mirror_impulse_reservation
                        def retry_quote(owner):
                            with owner.store.robot_admission_transaction():
                                return read_mirror_impulse_reservation(
                                    owner.store, candidate_id=record.candidate_id,
                                    expected_revision=record.state_revision,
                                    expected_ready_version=started.version,
                                    get_pinned_receipt=observer.get_pinned_mirror_recent,
                                    get_book=lambda _: current_book[0], coverage_ready=lambda _: True,
                                    tick_size=instrument.tick_size, clock_ms=lambda: clock[0])
                        exact = runtime.call(retry_quote)
                        self.assertIsNotNone(exact, "existing retry proof or quote refused")
                        quote, _, reserved = exact
                        self.assertEqual(reserved, retry_risk)
                        quantity = floor_to_step(
                            Decimal(prepared.attachment["one_wv_usdt"]) / quote.quoted_price,
                            instrument.quantity_step)
                        normalized_loss = quantity * (
                            quote.worst_loss_per_base_usdt + quote.stop_price * policy.STOP_SLIPPAGE_FRACTION)
                        if retry_over_budget:
                            self.assertGreater(normalized_loss, retry_risk)
                            self.assertIsNone(runtime.call(commit))
                            self.assertEqual(runtime.call(lambda owner: owner.store.load_active_paper_limits(
                                account, symbol)), ())
                            self.assertEqual(runtime.call(lambda owner: owner.store.get_robot_candidate(
                                record.candidate_id)), record)
                            self.assertEqual(runtime.call(lambda owner: owner.store.get_robot_reentry_attempt_index(
                                account, record.candidate_id)), 2)
                            self.assertEqual(runtime.call(lambda owner: owner.store.get_robot_reentry_attempt_risk(
                                account, record.candidate_id)), retry_risk)
                            return
                        self.assertLessEqual(normalized_loss, retry_risk)
                    committed = runtime.call(commit)
                    self.assertIsNotNone(committed, "native STOP retry refused after verified wave")
                    self.assertEqual(committed.robot_state["phase"],
                                     "MIRROR_IMPULSE_ENTRY" if mirror else
                                     "WEDGE_IMPULSE_ENTRY" if wedge else
                                     "TRIANGLE_IMPULSE_ENTRY" if triangle else "L_SHAPE_IMPULSE_ENTRY")
                    if triangle:
                        retry_risk = runtime.call(lambda owner: owner.store.get_robot_reentry_attempt_risk(
                            account, first_id))
                        self.assertEqual(committed.robot_state["direction"], "LONG")
                    intent = committed.robot_state["execution"][intent_key]
                    self.assertLessEqual(Decimal(intent["reserved_loss"]), retry_risk)
                    self.assertEqual(runtime.call(lambda owner: owner.store.get_robot_reentry_attempt_risk(
                        account, record.candidate_id)), retry_risk)
                    self.assertEqual(runtime.call(lambda owner: owner.store.get_robot_reentry_attempt_index(
                        account, record.candidate_id)), 2)
                    order_id = committed.robot_state["execution"]["limit_order_id"]
                    self.assertNotEqual(order_id, first_order_id)
                    self.assertIsNone(runtime.call(commit))
                    self.assertTrue(source_current(committed, ready_version=started.version))
                    event("native-retry-fill", "101.5", "102")
                    trade = runtime.call(lambda owner: owner.store.get_open_robot_trade_for_symbol(account, symbol))
                    self.assertIsNotNone(trade)
                    self.assertEqual(trade.candidate_id, record.candidate_id)
                    self.assertEqual(trade.entry_path, "LIMIT")
                    protection = runtime.call(lambda owner: owner.store.get_protection_projection(key))
                    self.assertIsNotNone(protection)
                    self.assertEqual(protection.status, "confirmed_active")
                    self.assertIsNone(protection.pending_command_id)
                    self.assertLess(protection.stop_loss, trade.average_entry)
                    self.assertGreater(protection.take_profit, trade.average_entry)
                    # Both attempts must remain in the original campaign.
                    self.assertEqual(len(runtime.call(lambda owner: owner.store.load_robot_reentry_campaign_trades(
                        account, record.candidate_id))), 2)
                # The same ordered production protection path executes the TAKE.
                # event() takes the original LONG-coordinate prices; mirror
                # the actual SHORT TAKE back before constructing the book.
                take = (Decimal(reflected_price(protection.take_profit))
                        if descending else protection.take_profit)
                if partial_exit == "STOP":
                    stop = (Decimal(reflected_price(protection.stop_loss))
                            if descending else protection.stop_loss)
                    event("wedge-partial-stop", str(stop - instrument.tick_size), str(stop))
                else:
                    event("triangle-take", str(take + instrument.tick_size),
                          str(take + 2 * instrument.tick_size))
                closed = runtime.call(lambda owner: owner.store.get_robot_trade(trade.trade_id))
                self.assertEqual(closed.exit_reason, "STOP" if partial_exit == "STOP" else "TAKE")
                self.assertIsNotNone(closed.exit_time_ms)
                position = runtime.call(lambda owner: owner.store.get_position_projection(key))
                self.assertEqual(position.side.value, "Flat")
                self.assertEqual(position.quantity.value, Decimal("0"))
                self.assertEqual(runtime.call(lambda owner: owner.store.load_active_paper_limits(
                    account, symbol)), ())
                self.assertEqual(runtime.call(lambda owner: owner.store.get_robot_runtime_state(
                    account)).recovery_status, "READY")
            finally:
                if observer is not None:
                    prepared_snapshot = getattr(observer, "_prepared_native_portfolio", None)
                    if prepared_snapshot is not None:
                        prepared_snapshot.close()
                    observer.close()
                runtime.close()

    def test_box_dispatch_causal_coverage_deadline(self):
        """Use the Wedge causal clock/wait seam without bypassing BOX gates."""
        from unittest.mock import Mock
        from terminal.market_data.passive_box_replay import RECENT_BOX_MAX_AGE_MS
        from terminal.market_data.models import BookHealth
        from terminal.domain.models import Symbol
        from terminal.runtime.paper_runtime import PaperRuntime

        start = 3001000
        record = SimpleNamespace(symbol=Symbol("AAVEUSDT"))
        metric = SimpleNamespace(
            direction="LONG", adverse_quote_break=False,
            repeated_recovery_observed=True)
        receipt = SimpleNamespace(
            end_ms=start, absorption=SimpleNamespace(observation=metric),
            print_transition=SimpleNamespace(buy_wave_accelerating=True))
        for coverage_delay in (40, None):
            with self.subTest(coverage_delay=coverage_delay):
                now = [start]
                observer = SimpleNamespace(
                    get_box_recent=Mock(return_value=receipt),
                    pin_box_recent_for_entry=Mock(return_value=True),
                    get_pinned_box_recent=Mock(return_value=receipt),
                    release_box_entry_pin=Mock())
                accepted = object()
                commit = Mock(return_value=accepted)
                runtime = SimpleNamespace(
                    _box_impulse_paper_enabled=True,
                    _box_impulse_observer=observer,
                    _box_impulse_coverage_ready=lambda _: (
                        coverage_delay is not None
                        and now[0] >= start + coverage_delay),
                    store=SimpleNamespace(is_owned_by_current_thread=lambda: False),
                    _robot_command_dispatcher=object(),
                    _prepare_autopilot_daily_marks=lambda: None,
                    _arm_robot_entry_coverage=lambda _: True,
                    _release_robot_entry_coverage=Mock(),
                    _streamed_book=lambda _: SimpleNamespace(health=BookHealth.READY),
                    _robot_commit_box_impulse_entry=commit)
                runtime._dispatch_robot_command = lambda operation: operation(runtime)

                def advance(seconds):
                    now[0] += round(seconds * 1000)

                rejection = []
                with patch("terminal.runtime.paper_runtime.time.time",
                           side_effect=AssertionError("wall clock forbidden")), patch(
                           "terminal.runtime.paper_runtime.time.sleep",
                           side_effect=AssertionError("wall sleep forbidden")):
                    result = PaperRuntime._dispatch_box_impulse_entry_once(
                        runtime, record, 1, rejection,
                        clock_ms=lambda: now[0], wait=advance)
                if coverage_delay is None:
                    self.assertIsNone(result)
                    self.assertEqual(rejection, ["DISPATCH_COVERAGE_DEADLINE"])
                    self.assertGreater(now[0], start + RECENT_BOX_MAX_AGE_MS)
                    commit.assert_not_called()
                    observer.release_box_entry_pin.assert_called_once()
                    runtime._release_robot_entry_coverage.assert_called_once_with("AAVEUSDT")
                else:
                    self.assertIs(result, accepted)
                    self.assertEqual(now[0], start + coverage_delay)
                    self.assertEqual(rejection, [])
                    commit.assert_called_once_with(record, 1, None, rejection=rejection)
                    observer.release_box_entry_pin.assert_not_called()
                    runtime._release_robot_entry_coverage.assert_not_called()

    def test_box_native_stop_retry_preserves_original_campaign_and_new_source(self):
        """Real isolated PAPER owner, STOP, canonical new plan/admission, fresh join, TAKE."""
        from copy import deepcopy
        from dataclasses import replace
        from terminal.application.robot_admission import (
            _admit_box_plan_candidate, box_plan_admission_handle,
        )
        from terminal.application.robot_reentry_adapter import automatic_reentry_proposal
        from terminal.domain.models import Category, PositionKey, Price, Quantity
        from terminal.market_data.passive_box_replay import join_box_recent_prints
        from terminal.runtime.paper_runtime import PaperRuntime
        from tests.test_terminal_paper_runtime import MutableBookProvider, _instrument, _set_admission
        from tests.test_sustained_absorption import L200WindowTests

        fixture = L200WindowTests()
        original, source, first_receipt, book, now = fixture.impulse_entry_fixture()
        account, symbol = original.trading_account_id, original.symbol
        clock = [now]
        instrument = replace(_instrument(), tick_size=Decimal("0.01"),
                             quantity_step=Decimal("0.1"), min_order_quantity=Decimal("0.1"))
        provider = MutableBookProvider(symbol.value, book)
        facts = SimpleNamespace(
            daily_gate={"enabled": True, "latched": False, "data_available": True,
                        "baseline_equity_usdt": "5000", "current_adjusted_equity_usdt": "5000",
                        "block_pct": "-1"},
            committed_worst_case_usdt=(),
        )
        with tempfile.TemporaryDirectory() as directory, patch(
                "time.time", side_effect=lambda: (clock[0] + 0.1) / 1000), patch(
                "terminal.application.paper_account_risk.read_account_facts", return_value=facts):
            runtime = PaperRuntime(
                Path(directory) / "paper.sqlite3", book_provider=provider,
                instrument_snapshot=instrument, instrument_provider=lambda _: instrument,
                box_impulse_paper_enabled=True,
            )
            try:
                _set_admission(runtime, mode="ROBOT_RUNNING", recovery_status="READY")
                store = runtime.store
                epoch = store.get_robot_runtime_state(account).version
                key = PositionKey(account, Category.LINEAR, symbol, 0)
                pinned = [None]
                runtime._box_impulse_observer = SimpleNamespace(get_pinned_box_recent=lambda _: pinned[0])
                runtime._box_impulse_coverage_ready = lambda _: True
                runtime._box_impulse_source_current = lambda _: True
                runtime._autopilot_protection_health = lambda: True

                def admit(data, approved):
                    saved, created = store.save_box_plan_only(
                        snapshot=data, created_at_ms=data["decision_time_ms"] + 300_000)
                    self.assertTrue(created)
                    with store.robot_admission_transaction():
                        proposal = automatic_reentry_proposal(
                            store, account, candidate_id=saved.candidate_id,
                            symbol=symbol, snapshot=saved.signal_snapshot, now_ms=approved)
                        self.assertIsNotNone(proposal)
                        record, created = _admit_box_plan_candidate(
                            box_plan_admission_handle(saved.candidate_id), database_path=None,
                            clock_ms=lambda: approved, transaction_store=store,
                            expected_snapshot_sha256=saved.snapshot_sha256, reentry=proposal)
                        self.assertTrue(created)
                    return record, proposal

                def bind(receipt, record):
                    return replace(receipt, absorption=replace(
                        receipt.absorption, candidate_id=record.candidate_id,
                        state_revision=record.state_revision, snapshot_sha256=record.snapshot_sha256))

                def commit(record):
                    return runtime._robot_commit_box_impulse_entry(record, epoch, ({}, 5000))

                def event(sequence, bid, ask):
                    clock[0] += 1
                    update = replace(
                        book, received_at_ms=clock[0], source_generation=0,
                        source_sequence=sequence, source_update_id=sequence,
                        source_event_at_ms=clock[0],
                        bids=(replace(book.bids[0], price=Price(Decimal(bid)), quantity=Quantity(Decimal("5"))),),
                        asks=(replace(book.asks[0], price=Price(Decimal(ask)), quantity=Quantity(Decimal("5"))),),
                    )
                    provider.set_book(symbol.value, update)
                    runtime.process_robot_market_event(
                        symbol.value, update, event_id=f"{symbol.value}:{sequence}",
                        received_at_ms=clock[0])

                data = deepcopy(source.signal_snapshot)
                data["identity"].update(a_time_ms=0, b_time_ms=300_000)
                data["decision_time_ms"] = 600_000
                first, first_proposal = admit(data, original.approved_at_ms)
                self.assertEqual(store.get_robot_reentry_attempt_index(account, first.candidate_id), 1)
                pinned[0] = bind(first_receipt, first)
                entry = commit(first)
                self.assertIsNotNone(entry)
                first_id = entry.robot_state["execution"]["box_impulse_intent"]["order_id"]
                event(1, "92.39", "92.4")
                trade = store.get_open_robot_trade_for_symbol(account, symbol)
                self.assertIsNotNone(trade)
                self.assertEqual(trade.candidate_id, first.candidate_id)
                self.assertEqual(trade.entry_quantity, Decimal("2"))
                stop = store.get_protection_projection(key).stop_loss
                event(2, str(stop - instrument.tick_size), str(stop))
                stopped = store.get_robot_trade(trade.trade_id)
                self.assertEqual(stopped.exit_reason, "STOP")
                self.assertEqual(store.get_robot_candidate(first.candidate_id).status, "CLOSED")
                self.assertEqual(store.get_position_projection(key).quantity.value, 0)

                raw, detached, cursor, recent, window, now2 = fixture.recent_fixture(day_offset=1_200_000)
                receipt = join_box_recent_prints(raw, detached, cursor, recent,
                                                 window=window, decision_ms=now2)
                self.assertIsNotNone(receipt)
                new_data = deepcopy(data)
                next_boundary = (stopped.exit_time_ms // 300_000 + 1) * 300_000
                new_data["identity"].update(a_time_ms=next_boundary, b_time_ms=next_boundary + 300_000)
                new_data["decision_time_ms"] = next_boundary + 300_000
                retry, proposal = admit(new_data, raw.approved_at_ms)
                self.assertNotEqual(first.candidate_id, retry.candidate_id)
                self.assertEqual(proposal.campaign_id, first_proposal.campaign_id)
                self.assertTrue(proposal.previous_stop_exec_id)
                self.assertGreater(proposal.confirmed_at_ms, stopped.exit_time_ms)
                self.assertEqual(store.get_robot_reentry_attempt_index(account, retry.candidate_id), 2)
                self.assertEqual(proposal.reserved_risk_usdt, first_proposal.reserved_risk_usdt)
                clock[0] = now2
                provider.set_book(symbol.value, replace(book, received_at_ms=now2))
                self.assertIsNone(commit(retry))  # stale old candidate receipt
                self.assertEqual(store.load_active_paper_limits(account, symbol), ())
                self.assertEqual(store.get_robot_candidate(retry.candidate_id), retry)
                self.assertLess(retry.updated_at_ms, receipt.start_ms)
                pinned[0] = bind(receipt, retry)
                entry2 = commit(retry)
                self.assertIsNotNone(entry2)
                intent = entry2.robot_state["execution"]["box_impulse_intent"]
                self.assertNotEqual(intent["order_id"], first_id)
                self.assertLessEqual(Decimal(intent["reserved_loss"]), proposal.reserved_risk_usdt)
                self.assertEqual(store.get_robot_reentry_attempt_index(account, retry.candidate_id), 2)
                self.assertIsNone(commit(retry))
                event(3, "92.39", "92.4")
                trade2 = store.get_open_robot_trade_for_symbol(account, symbol)
                self.assertIsNotNone(trade2)
                self.assertEqual(trade2.candidate_id, retry.candidate_id)
                protection = store.get_protection_projection(key)
                self.assertIsNotNone(protection)
                self.assertEqual(protection.status, "confirmed_active")
                self.assertIsNone(protection.pending_command_id)
                self.assertLess(protection.stop_loss, trade2.average_entry)
                take = Decimal(intent["take_price"])
                event(4, str(take), str(take + instrument.tick_size))
                self.assertEqual(store.get_robot_trade(trade2.trade_id).exit_reason, "TAKE")
                self.assertEqual(len(store.load_robot_reentry_campaign_trades(account, retry.candidate_id)), 2)
                self.assertEqual(store.get_robot_reentry_attempt_risk(account, retry.candidate_id),
                                 proposal.reserved_risk_usdt)
                self.assertEqual(store.get_position_projection(key).quantity.value, 0)
                self.assertEqual(store.load_active_paper_limits(account, symbol), ())
            finally:
                runtime.close()

    def test_native_box_never_enters_when_exit_quote_already_crosses_stop(self):
        """Actual isolated PAPER owner: same-book STOP fence at intent and fill."""
        from copy import deepcopy
        from dataclasses import replace
        from terminal.application.robot_admission import (
            _admit_box_plan_candidate, box_plan_admission_handle,
        )
        from terminal.application.robot_reentry_adapter import automatic_reentry_proposal
        from terminal.domain.models import Price
        from terminal.runtime.paper_runtime import PaperRuntime
        from tests.test_terminal_paper_runtime import MutableBookProvider, _instrument, _set_admission
        from tests.test_sustained_absorption import L200WindowTests

        for direction in ("LONG", "SHORT"):
            for stage in ("intent", "fill", "safe_fill", "tightened_fill"):
                with self.subTest(direction=direction, stage=stage):
                    original, source, receipt, book, now = L200WindowTests().impulse_entry_fixture(direction)
                    account, symbol = original.trading_account_id, original.symbol
                    clock = [now]
                    instrument = replace(_instrument(), tick_size=Decimal("0.01"),
                                         quantity_step=Decimal("0.1"), min_order_quantity=Decimal("0.1"))
                    import robot_protection
                    if stage == "tightened_fill":
                        bid, ask = (("93.19", "93.2") if direction == "LONG"
                                    else ("106.8", "106.81"))
                        book = replace(book,
                            bids=(replace(book.bids[0], price=Price(Decimal(bid))),),
                            asks=(replace(book.asks[0], price=Price(Decimal(ask))),))
                    entry_price = (book.asks[0].price.value if direction == "LONG"
                                   else book.bids[0].price.value)
                    stop = robot_protection.box_stop_for_actual_entry(
                        source.signal_snapshot, average_entry=entry_price)
                    if stage == "tightened_fill":
                        self.assertNotEqual(stop, Decimal(source.signal_snapshot["plan"]["stop_price"]))
                    exit_price = (stop + (instrument.tick_size if direction == "LONG" else -instrument.tick_size)
                                  if stage == "safe_fill" else stop)
                    crossed = replace(
                        book,
                        bids=(replace(book.bids[0], price=Price(exit_price)),) if direction == "LONG" else book.bids,
                        asks=(replace(book.asks[0], price=Price(exit_price)),) if direction == "SHORT" else book.asks,
                    )
                    provider = MutableBookProvider(symbol.value, crossed if stage == "intent" else book)
                    facts = SimpleNamespace(
                        daily_gate={"enabled": True, "latched": False, "data_available": True,
                                    "baseline_equity_usdt": "5000", "current_adjusted_equity_usdt": "5000",
                                    "block_pct": "-1"},
                        committed_worst_case_usdt=(),
                    )
                    with tempfile.TemporaryDirectory() as directory, patch(
                            "time.time", side_effect=lambda: (clock[0] + 0.1) / 1000), patch(
                            "terminal.application.paper_account_risk.read_account_facts", return_value=facts):
                        runtime = PaperRuntime(
                            Path(directory) / "paper.sqlite3", book_provider=provider,
                            instrument_snapshot=instrument, instrument_provider=lambda _: instrument,
                            box_impulse_paper_enabled=True,
                        )
                        try:
                            _set_admission(runtime, mode="ROBOT_RUNNING", recovery_status="READY")
                            store = runtime.store
                            epoch = store.get_robot_runtime_state(account).version
                            runtime._box_impulse_coverage_ready = lambda _: True
                            runtime._box_impulse_source_current = lambda _: True
                            runtime._autopilot_protection_health = lambda: True
                            data = deepcopy(source.signal_snapshot)
                            data["identity"].update(a_time_ms=0, b_time_ms=300_000)
                            data["decision_time_ms"] = 600_000
                            saved, created = store.save_box_plan_only(snapshot=data, created_at_ms=900_000)
                            self.assertTrue(created)
                            with store.robot_admission_transaction():
                                proposal = automatic_reentry_proposal(
                                    store, account, candidate_id=saved.candidate_id,
                                    symbol=symbol, snapshot=saved.signal_snapshot,
                                    now_ms=original.approved_at_ms)
                                self.assertIsNotNone(proposal)
                                record, created = _admit_box_plan_candidate(
                                    box_plan_admission_handle(saved.candidate_id), database_path=None,
                                    clock_ms=lambda: original.approved_at_ms, transaction_store=store,
                                    expected_snapshot_sha256=saved.snapshot_sha256, reentry=proposal)
                                self.assertTrue(created)
                            pinned = replace(receipt, absorption=replace(
                                receipt.absorption, candidate_id=record.candidate_id,
                                state_revision=record.state_revision, snapshot_sha256=record.snapshot_sha256))
                            runtime._box_impulse_observer = SimpleNamespace(
                                get_pinned_box_recent=lambda _: pinned)
                            entry = runtime._robot_commit_box_impulse_entry(record, epoch, ({}, 5000))
                            if stage == "intent":
                                self.assertIsNone(entry, "already-triggered STOP allowed entry intent")
                                self.assertEqual(store.load_active_paper_limits(account, symbol), ())
                                self.assertEqual(store.load_box_order_ownership(saved.candidate_id), ())
                            else:
                                self.assertIsNotNone(entry, "safe initial quote must admit entry")
                                intent = entry.robot_state["execution"]["box_impulse_intent"]
                                self.assertEqual(Decimal(intent["stop_price"]), stop)
                                clock[0] += 1
                                update = replace(
                                    crossed, received_at_ms=clock[0], source_generation=0,
                                    source_sequence=1, source_update_id=1,
                                    source_event_at_ms=clock[0],
                                )
                                provider.set_book(symbol.value, update)
                                runtime.process_robot_market_event(
                                    symbol.value, update, event_id=f"{symbol.value}:1",
                                    received_at_ms=clock[0])
                                order = store.get_paper_limit(intent["order_id"], account)
                                if stage == "safe_fill":
                                    self.assertEqual(order.filled_quantity, Decimal("2"))
                                    self.assertIsNotNone(store.get_open_robot_trade_for_symbol(account, symbol))
                                else:
                                    self.assertEqual(order.filled_quantity, 0,
                                                     "already-triggered STOP allowed owned LIMIT fill")
                                    self.assertEqual(store.load_executions_for_symbol(account, symbol), ())
                        finally:
                            runtime.close()

    def test_pinned_box_evidence_rejects_late_native_gap_and_changed_intent(self):
        from tests.test_sustained_absorption import L200WindowTests

        record, detached, cursor, recent, window, now = L200WindowTests().recent_fixture()
        ctx = _Context(detached["tape"])
        snapshots = [detached]
        rest = _REST(recent, None, None)
        clock = [now]
        pins = []
        hub = SimpleNamespace(
            list_contexts=lambda: (ctx,),
            private_passive_wedge_snapshot=lambda context: snapshots[0],
            retain_box_flow_for_promotion=lambda context, expires_at_ms:
                pins.append((context, expires_at_ms)) or True,
            release_box_flow_handoff=lambda context: pins.clear(),
        )
        observer = PatternFlowObserver(
            hub, rest, "unused", clock_ms=lambda: clock[0],
            get_candidates=lambda: (record,), box_capture_path=Path("unused-box.json"),
        )
        try:
            with patch("terminal.market_data.pattern_flow_observer.read_box_capture_hosts",
                       return_value=((record, 2),)):
                self.assertIsNotNone(observer._advance_box_cursor(
                    (record, 2, ctx), detached, decision=now))
                self.assertTrue(observer.recent_once())
                self.assertTrue(observer.pin_box_recent_for_entry(record))
                result = observer.get_pinned_box_recent(record)
                self.assertIsNotNone(result)
                self.assertEqual(pins, [(ctx, result.end_ms + 5000)])
                execution = {"entry_mode": "BOX_IMPULSE_LIMIT_V1",
                             "box_impulse_intent": {
                    "candidate_id": record.candidate_id,
                    "candidate_revision": record.state_revision,
                    "snapshot_sha256": record.snapshot_sha256,
                    "entry_admission_version": 2, "generation": result.absorption.generation,
                    "flow_end_ms": result.end_ms,
                    "print_facts_sha256": result.print_facts_sha256,
                    "decision_ms": now, "expires_at_ms": min(now + 1000, result.end_ms + 5000),
                }}
                committed = SimpleNamespace(**{
                    **vars(record), "state_revision": record.state_revision + 1,
                    "robot_state": {**record.robot_state, "execution": execution},
                })
                self.assertTrue(observer.box_impulse_source_current(committed))
                received, last = detached["book_frames"][-1]
                gap = {**last, "type": "delta",
                       "data": {**last["data"], "u": last["data"]["u"] + 2,
                                "seq": last["data"]["seq"] + 2}}
                snapshots[0] = {**detached, "book_frames":
                    detached["book_frames"] + ((received, gap),)}
                self.assertFalse(observer.box_impulse_source_current(committed))
                snapshots[0] = detached
                execution["box_impulse_intent"]["print_facts_sha256"] = "0" * 64
                self.assertFalse(observer.box_impulse_source_current(committed))
                execution["box_impulse_intent"]["print_facts_sha256"] = result.print_facts_sha256
                clock[0] = execution["box_impulse_intent"]["expires_at_ms"] + 1
                self.assertFalse(observer.box_impulse_source_current(committed))
                observer.release_box_entry_pin()
                self.assertEqual(pins, [])
        finally:
            observer.close()

    def test_liquidation_companion_is_opt_in_bound_and_immutable(self):
        from terminal.market_data.liquidation_observation import LiquidationObservation
        from terminal.market_data.pattern_flow_observer import BOX_LIQUIDATION_PAPER_OPT_IN
        from tests.test_sustained_absorption import L200WindowTests

        for mode in ("off", "events", "silence", "uncovered", "changed",
                     "entry", "host_changed_before_freeze", "source_changed_before_freeze"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                record, detached, _, recent, window, now = L200WindowTests().recent_fixture()
                start, end = window
                ctx = _Context(detached["tape"])
                requests, snapshots, releases = [], [], []
                callbacks = []
                host_current = True
                source_current = True
                rest = _REST(recent, None, None)
                legacy = Path(directory) / "box.json"
                legacy.write_text(json.dumps({
                    "schema": "PAPER_BOX_PASSIVE_L200_V1",
                    "candidate_id": record.candidate_id,
                }), encoding="utf-8")
                original = legacy.read_bytes()
                companion = legacy.with_name("box.liquidation.json")

                def snapshot(context, lease, *, start_ms, decision_ms):
                    nonlocal host_current, source_current
                    self.assertIs(context, ctx)
                    self.assertEqual((start_ms, decision_ms), window)
                    snapshots.append(lease)
                    if (not source_current or mode == "uncovered"
                            or (mode == "changed" and len(snapshots) > 1)):
                        return None
                    if mode == "host_changed_before_freeze":
                        host_current = False
                    if mode == "source_changed_before_freeze":
                        source_current = False
                    tape = LiquidationObservation(lease, start)
                    if mode in ("events", "changed", "entry",
                                "host_changed_before_freeze", "source_changed_before_freeze"):
                        self.assertTrue(tape.observe(lease, {
                            "topic": f"allLiquidation.{lease.symbol}",
                            "type": "snapshot", "ts": start + 500,
                            "data": [{"T": start + 400, "s": lease.symbol,
                                      "S": "Buy", "v": "1", "p": "100"}],
                        }, received_at_ms=start + 600))
                    return tape.snapshot(lease, start_ms=start, decision_ms=end,
                                         connected_through_ms=now)

                hub = SimpleNamespace(
                    list_contexts=lambda: (ctx,),
                    private_passive_wedge_snapshot=lambda context: (
                        detached if source_current else None),
                    promote_flow_research_book=lambda context, rolling: True,
                    begin_passive_liquidation_capture=lambda context, lease: requests.append(lease),
                    end_passive_liquidation_capture=lambda context, lease: releases.append(lease),
                    private_liquidation_snapshot=snapshot,
                )
                with patch.dict(os.environ, {
                    BOX_LIQUIDATION_PAPER_OPT_IN: "0" if mode == "off" else "1",
                }):
                    observer = PatternFlowObserver(
                        hub, rest, Path(directory) / "paper.db", clock_ms=lambda: now,
                        get_candidates=lambda: (record,), box_capture_path=legacy)
                def entry_callback(host, ready_epoch):
                    nonlocal host_current, source_current
                    self.assertEqual((host, ready_epoch), (record, 2))
                    # The time-sensitive owner callback must precede all
                    # archive discovery/writes. Simulate commit CAS and loss
                    # of the old passive lease during coverage promotion.
                    self.assertIsNone(observer._box_liquidation_archive_index)
                    self.assertFalse(companion.exists())
                    callbacks.append(host.candidate_id)
                    if mode == "entry":
                        host_current = False
                        source_current = False
                        return True
                    return False

                observer.bind_box_entry_callback(entry_callback)
                try:
                    with patch("terminal.market_data.pattern_flow_observer.read_box_capture_hosts",
                               side_effect=lambda *args, **kwargs: (
                                   ((record, 2),) if host_current else ())):
                        selected = observer._observe_selected_box(record, ctx)
                        self.assertIsNotNone(selected)
                        self.assertEqual(len(requests), 0 if mode == "off" else 1)
                        self.assertIsNotNone(observer._advance_box_cursor(
                            selected, detached, decision=now))
                        invalidated = mode in (
                            "host_changed_before_freeze", "source_changed_before_freeze")
                        self.assertEqual(observer.recent_once(), not invalidated)
                        self.assertEqual(callbacks, [] if invalidated else [record.candidate_id])
                        if mode in ("entry", "source_changed_before_freeze",
                                    "host_changed_before_freeze"):
                            self.assertIsNone(observer.get_box_recent(record))
                        else:
                            self.assertIsNotNone(observer.get_box_recent(record))
                        self.assertEqual(len(rest.requests), 1)
                        self.assertEqual(legacy.read_bytes(), original)
                        self.assertEqual(companion.exists(), mode in ("events", "silence", "entry"))
                        if companion.exists():
                            saved = json.loads(companion.read_text(encoding="utf-8"))
                            self.assertEqual(saved["schema"], "PAPER_BOX_LIQUIDATION_JOIN_V1")
                            self.assertEqual(saved["candidate_id"], record.candidate_id)
                            self.assertEqual(saved["ready_epoch"], 2)
                            self.assertEqual((saved["start_ms"], saved["end_ms"]), window)
                            self.assertEqual(saved["decision_ms"], now)
                            self.assertFalse(saved["source_complete"])
                            self.assertFalse(saved["trading_authorized"])
                            self.assertTrue(saved["book_bbo"])
                            self.assertTrue(saved["prints"])
                            evidence = saved["liquidation_window"]
                            self.assertEqual(evidence["status"],
                                "OBSERVED_EVENTS" if mode in ("events", "entry") else "UNKNOWN")
                            self.assertEqual(len(evidence["events"]), int(mode in ("events", "entry")))
                            self.assertEqual(saved["state_revision"], record.state_revision)
                            self.assertEqual(saved["snapshot_sha256"], record.snapshot_sha256)
                            self.assertEqual(evidence["lease"]["revision"], record.state_revision)
                            self.assertIsNone(observer._box_capture_target(
                                record, liquidation_join=True))
                        observer._stop_box_liquidations()
                        self.assertEqual(releases, requests)
                finally:
                    observer.close()

    def test_selected_box_joins_l200_even_without_legacy_direction_certificate(self):
        from tests.test_sustained_absorption import L200WindowTests

        record, detached, receipt, recent, previous, current, close = (
            L200WindowTests().joined_fixture(rolling=True)
        )
        ctx = _Context(detached["tape"])
        snapshots = [detached]
        rest = _REST(recent, previous, current)
        clock = [close + 5_000]
        observer = PatternFlowObserver(
            SimpleNamespace(list_contexts=lambda: (ctx,),
                            private_passive_wedge_snapshot=lambda context: snapshots[0]),
            rest, "unused", clock_ms=lambda: clock[0],
            get_candidates=lambda: (record,),
        )
        try:
            with patch.object(observer, "_sync_flow_probe", return_value=(record, 2, ctx)), \
                 patch("terminal.market_data.pattern_flow_observer.read_box_capture_hosts",
                       return_value=((record, 2),)):
                # No existing directional entry certificate: join remains advisory.
                self.assertEqual(observer.once(), 0)
                joined = observer.get_box_l200(record)
                self.assertIsNotNone(joined)
                self.assertFalse(joined.trading_authorized)
                self.assertIsNone(observer.get(record))
                self.assertEqual(len(rest.requests), 3)
                self.assertEqual(joined.absorption.observation.windows[-1].end_ms, close)
                snapshots[0] = {**detached, "book_frames": detached["book_frames"][10:]}
                self.assertIsNotNone(observer.get_box_l200(record))
                snapshots[0] = {**detached, "book_epoch": detached["book_epoch"] + 1}
                self.assertIsNone(observer.get_box_l200(record))
                snapshots[0] = detached
                original = record.state_revision
                record.state_revision += 1
                self.assertIsNone(observer.get_box_l200(record))
                record.state_revision = original
                snapshots[0] = {**detached, "tape": {
                    **detached["tape"], "prints": detached["tape"]["prints"][:-1],
                }}
                self.assertIsNone(observer.get_box_l200(record))
                snapshots[0] = {**detached, "tape": {
                    **detached["tape"], "generation": detached["tape"]["generation"] + 1,
                }}
                self.assertIsNone(observer.get_box_l200(record))
        finally:
            observer.close()

    def test_proven_wedge_breakout_certifies_early_before_original_retest(self):
        """Real source parity runs on a frozen host in WAITING_RETEST.

        Pure research timing uses already cached evidence, no second REST
        request, no order authority, and no fabricated Box breakout.
        """
        observed, recent, previous, current = PatternFlowSourceTests.source()
        host = _candidate(phase="WAITING_RETEST")
        host.signal_snapshot = {
            "pattern": "Falling Wedge",
            "geometry": {
                "upper_line": {"slope": -1, "intercept": 200},
                "lower_line": {"slope": -0.5, "intercept": 145},
                "apex": {"index": 110, "valid_intersection": True},
                "current_index": 100,
            },
            "scanner_geometry_cursor": {
                "version": "1.0", "timeframe": "1",
                "geometry_index": 100,
                "source_candle_time_ms": PatternFlowSourceTests.CLOSE - 120_000,
            },
        }
        host.robot_state = {
            "state_version": "1.0", "pattern": "Falling Wedge",
            "phase": "WAITING_RETEST", "direction": "LONG",
            "geometry_cursor": 101, "breakout_index": 101,
            "retest_index": None,
        }
        self.assertIsNone(existing_pattern_entry_scope(host))
        rest = _REST(recent, previous, current)
        ctx = _Context(observed)
        observer = PatternFlowObserver(
            SimpleNamespace(list_contexts=lambda: (ctx,)),
            rest, "unused",
            clock_ms=lambda: PatternFlowSourceTests.CLOSE + 5_000,
            get_candidates=lambda: (host,),
        )
        try:
            self.assertEqual(observer.once(), 1)
            receipt = observer.get(host)
            self.assertIsNotNone(receipt)
            self.assertEqual(receipt.source_kind, "BYBIT_TRIPLE_CLOSED_M1_CERTIFIED")
            decision = observer.research_timing(host)
            self.assertEqual(decision.outcome, "IMPULSE_ENTRY_RESEARCH")
            self.assertFalse(decision.trading_authorized)
            self.assertEqual(len(rest.requests), 3)
            # A missing/mutated frozen breakout must never reuse the receipt.
            host.robot_state["breakout_index"] = 100
            self.assertIsNone(observer.research_timing(host))
        finally:
            observer.close()

    def test_opt_in_certification_window_is_enabled_on_existing_candidate_only(self):
        from terminal.market_data.impulse_observation import PublicTradeObservation
        observed, recent, previous, current = PatternFlowSourceTests.source()
        real = PublicTradeObservation("BTCUSDT")
        # Observer must not create a subscriber or trade. Its read-only source
        # is already attached, so a real opt-in source can expand its buffer.
        context = _Context(observed)
        context.impulse_observation = real
        rest = _REST(recent, previous, current)
        observer = PatternFlowObserver(
            SimpleNamespace(list_contexts=lambda: (context,)), rest,
            "unused", clock_ms=lambda: PatternFlowSourceTests.CLOSE + 5_000,
            get_candidates=lambda: (_candidate(),),
        )
        self.assertEqual(real.snapshot()["buffer_capacity"], 512)
        self.assertEqual(observer.once(), 0)
        self.assertEqual(real.snapshot()["buffer_capacity"], 1000)
        self.assertEqual(real.snapshot()["observed_prints"], 0)
        self.assertEqual(rest.requests, [])
        observer.close()

    def test_source_rejection_reports_missing_windows_without_rest(self):
        observed, recent, previous, current = PatternFlowSourceTests.source()
        observed = dict(observed, prints=())
        rest = _REST(recent, previous, current)
        record = _candidate()
        observer = PatternFlowObserver(
            SimpleNamespace(list_contexts=lambda: (_Context(observed),)),
            rest, "unused",
            clock_ms=lambda: PatternFlowSourceTests.CLOSE + 5_000,
            get_candidates=lambda: (record,),
        )
        try:
            with self.assertLogs("terminal.market_data.pattern_flow_observer", level="WARNING") as logs:
                self.assertEqual(observer.once(), 0)
            self.assertIn("reason=TWO_CLOSED_MINUTES_MISSING", " ".join(logs.output))
            self.assertEqual(rest.requests, [])
            self.assertIsNone(observer.get(record))
            self.assertEqual(observer.once(), 0)
            self.assertEqual(rest.requests, [])
        finally:
            observer.close()

    def test_no_existing_candidate_or_no_subscription_means_zero_rest(self):
        observed, recent, previous, current = PatternFlowSourceTests.source()
        rest = _REST(recent, previous, current)
        observer = PatternFlowObserver(
            SimpleNamespace(list_contexts=lambda: (_Context(observed),)),
            rest, "unused", clock_ms=lambda: PatternFlowSourceTests.CLOSE + 5_000,
            get_candidates=lambda: (),
        )
        self.assertEqual(observer.once(), 0)
        self.assertEqual(rest.requests, [])
        observer.close()

        bad = _Context(observed)
        bad.trades_subscription_state = "DEGRADED"
        rest = _REST(recent, previous, current)
        observer = PatternFlowObserver(
            SimpleNamespace(list_contexts=lambda: (bad,)), rest, "unused",
            clock_ms=lambda: PatternFlowSourceTests.CLOSE + 5_000,
            get_candidates=lambda: (_candidate(),),
        )
        self.assertEqual(observer.once(), 0)
        self.assertEqual(rest.requests, [])
        observer.close()

    def test_observer_covers_all_existing_pattern_entry_families(self):
        observed, recent, previous, current = PatternFlowSourceTests.source()
        patterns = (
            ("L-shape", "LONG", "RETEST_DETECTED", "l_shape"),
            ("MIRROR", "LONG", "RETEST_DETECTED", "mirror_entry"),
            ("IKIGAI_BOX", "LONG", "BOX_ENTRY_READY", "identity"),
            ("Rising Wedge", "SHORT", "RETEST_DETECTED", None),
        )
        for pattern, direction, phase, terms_key in patterns:
            with self.subTest(pattern=pattern):
                record = _candidate(direction=direction, phase=phase)
                frozen = {"pattern": pattern}
                state = dict(record.robot_state)
                if terms_key:
                    frozen[terms_key] = {"direction": direction}
                if pattern == "IKIGAI_BOX":
                    frozen["source_box_candidate_id"] = "box-plan-1"
                    state["source_box_candidate_id"] = "box-plan-1"
                record = SimpleNamespace(
                    **{**vars(record), "signal_snapshot": frozen,
                       "robot_state": state}
                )
                rest = _REST(recent, previous, current)
                # The real Hub keeps a stable source object through every
                # list_contexts call. Do not synthesize a fresh observer for
                # each read: source-identity matching must reject replacements.
                context = _Context(observed)
                observer = PatternFlowObserver(
                    SimpleNamespace(list_contexts=lambda: (context,)),
                    rest, "unused",
                    clock_ms=lambda: PatternFlowSourceTests.CLOSE + 5_000,
                    get_candidates=lambda: (record,),
                )
                self.assertEqual(observer.once(), 1)
                proof = observer.get(record)
                self.assertIsNotNone(proof)
                self.assertEqual(proof.candidate_id, record.candidate_id)
                self.assertEqual(len(rest.requests), 3)
                observer.close()

    def test_cached_certificate_dies_on_reconnect_or_source_replacement(self):
        from terminal.market_data.impulse_observation import PublicTradeObservation
        observed, recent, previous, current = PatternFlowSourceTests.source()
        clock = lambda: PatternFlowSourceTests.CLOSE + 5_000
        live = PublicTradeObservation("BTCUSDT")
        live.enable_certification_buffer()
        # Test via a live observer source, so generation changes are observable.
        prints = observed["prints"]
        for item in prints:
            self.assertTrue(live.observe({
                "topic": "publicTrade.BTCUSDT", "data": [{
                    "i": item.trade_id, "s": "BTCUSDT", "T": item.timestamp_ms,
                    "seq": item.sequence, "S": item.side,
                    "p": str(item.price), "v": str(item.quantity),
                }],
            }, received_at_ms=item.received_at_ms))
        context = _Context(observed)
        context.impulse_observation = live
        hub = SimpleNamespace(list_contexts=lambda: (context,))
        observer = PatternFlowObserver(
            hub, _REST(recent, previous, current), "unused",
            clock_ms=clock, get_candidates=lambda: (_candidate(),),
        )
        try:
            self.assertEqual(observer.once(), 1)
            self.assertIsNotNone(observer.get(_candidate()))
            live.mark_gap()
            self.assertIsNone(observer.get(_candidate()))
            # Replacement with the same symbol and even the same generation
            # must not resurrect a certificate from the previous object.
            replacement = PublicTradeObservation("BTCUSDT")
            replacement.enable_certification_buffer()
            context.impulse_observation = replacement
            self.assertIsNone(observer.get(_candidate()))
        finally:
            observer.close()

    def test_warmed_ws_prints_certify_only_after_canonical_retest(self):
        from terminal.market_data.hub import MarketDataHub
        from tests.test_terminal_market_data_hub import _Registry, _context
        observed, recent, previous, current = PatternFlowSourceTests.source()
        hub = MarketDataHub(_Registry(), _context,
                            connection_factory=lambda *_a, **_k: None)
        candidate = _candidate(phase="WAITING_BREAKOUT")
        record = [candidate]
        rest = _REST(recent, previous, current)
        observer = PatternFlowObserver(
            hub, rest, "unused",
            clock_ms=lambda: PatternFlowSourceTests.CLOSE + 5_000,
            get_candidates=lambda: tuple(record),
        )
        try:
            self.assertEqual(observer.once(), 0)
            self.assertEqual(len(hub.list_flow_contexts()), 1)
            self.assertEqual(rest.requests, [])
            hub._dispatch({
                "op": "subscribe", "req_id": "flow:BTCUSDT", "success": True,
            })
            for item in observed["prints"]:
                raw = {
                    "topic": "publicTrade.BTCUSDT",
                    "data": [{
                        "i": item.trade_id, "s": "BTCUSDT",
                        "T": item.timestamp_ms, "seq": item.sequence,
                        "S": item.side, "p": str(item.price),
                        "v": str(item.quantity),
                    }],
                }
                with patch("terminal.market_data.hub.time.time",
                           return_value=item.received_at_ms / 1000):
                    hub._dispatch(raw)
            self.assertEqual(observer.once(), 0)
            self.assertEqual(rest.requests, [])
            record[0] = SimpleNamespace(
                **{**vars(candidate),
                   "state_revision": candidate.state_revision + 1,
                   "robot_state": {**candidate.robot_state,
                                   "phase": "RETEST_DETECTED"}}
            )
            self.assertEqual(observer.once(), 1)
            proof = observer.get(record[0])
            self.assertIsNotNone(proof)
            self.assertEqual(proof.candidate_id, candidate.candidate_id)
            self.assertEqual(proof.state_revision, candidate.state_revision + 1)
            self.assertEqual(len(rest.requests), 3)
            self.assertEqual(hub.list_contexts(), ())  # still no orderbook
            hub.list_flow_contexts()[0].impulse_observation.mark_gap()
            self.assertIsNone(observer.get(record[0]))
        finally:
            observer.close()
            hub.close()

    def test_stale_or_revised_evidence_not_accepted_for_entry(self):
        observed, recent, previous, current = PatternFlowSourceTests.source()
        ctx = _Context(observed)
        clock_time = [PatternFlowSourceTests.CLOSE + 5_000]
        observer = PatternFlowObserver(
            SimpleNamespace(list_contexts=lambda: (ctx,)),
            _REST(recent, previous, current), "unused",
            clock_ms=lambda: clock_time[0],
            get_candidates=lambda: (_candidate(),),
        )
        self.assertEqual(observer.once(), 1)
        evidence = observer.get(_candidate())
        scope = ExistingPatternEntryScope(
            "pattern-1", "BTCUSDT", "Falling Wedge", "LONG", 5,
            "APPROVED", "RETEST_DETECTED",
        )
        self.assertFalse(match_existing_pattern_flow(scope, evidence, now_ms=clock_time[0]))
        clock_time[0] = PatternFlowSourceTests.CLOSE + 120_001
        self.assertIsNone(observer.get(_candidate()))
        observer.close()



if __name__ == "__main__":
    unittest.main()


class NativeWindowTelemetryTests(__import__("unittest").TestCase):
    def test_bounded_failure_samples(self):
        from types import SimpleNamespace
        from terminal.market_data import pattern_flow_observer as module

        cls = next(
            obj for obj in vars(module).values()
            if isinstance(obj, type)
            and "_sample_native_window_failure" in vars(obj)
        )
        observer = SimpleNamespace(
            _native_monitor_selector=True,
            _native_pool_started={"BTCUSDT": 1000},
        )
        snapshot = {
            "tape": {"generation": 1, "prints": ()},
            "subscription_acks": {
                "publicTrade.BTCUSDT": {"received_at_ms": 1100},
                "orderbook.200.BTCUSDT": {"received_at_ms": 1200},
            },
        }
        sample = cls._sample_native_window_failure
        sample(observer, "BTCUSDT", {}, 3000, "window_malformed")
        for _ in range(32):
            sample(observer, "BTCUSDT", snapshot, 3000, "window_empty_tape")
        self.assertEqual(len(observer._native_window_samples), 16)
        row = observer._native_window_samples[0]
        self.assertEqual(row["print_count"], 0)
        self.assertIsNone(row["last_trade_ms"])
        self.assertEqual(row["trade_ack_ms"], 1100)
        self.assertEqual(row["lease_started_ms"], 1000)
        self.assertEqual(row["reason"], "window_empty_tape")

    def test_failure_samples_reset_on_minute_log(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from terminal.market_data import pattern_flow_observer as module

        cls = next(
            obj for obj in vars(module).values()
            if isinstance(obj, type)
            and "_sample_native_window_failure" in vars(obj)
        )
        observer = SimpleNamespace(
            _native_monitor_selector=True,
            _native_stage_log_ms=1000,
            _native_stage_counts={"window_unproven": 1},
            _native_window_samples=[{"symbol": "BTCUSDT"}],
        )
        with patch.object(module.LOGGER, "info") as log:
            cls._log_native_stages(observer, 60999)
            self.assertEqual(len(observer._native_window_samples), 1)
            log.assert_not_called()
            cls._log_native_stages(observer, 61000)
            self.assertEqual(observer._native_window_samples, [])
            self.assertEqual(observer._native_stage_counts, {})
            self.assertEqual(log.call_count, 2)
