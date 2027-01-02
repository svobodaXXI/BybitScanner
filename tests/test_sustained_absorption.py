from dataclasses import replace
from decimal import Decimal as D
import unittest

from robot_entry_flow_evidence import TakerPrint
from terminal.market_data.passive_box_replay import (
    L200BookCursor, join_box_l200_certified_prints, observe_l200_window, replay_passive_box,
    recent_box_window, join_box_recent_prints,
)
from terminal.market_data.sustained_absorption import (
    AvailablePrint, ReconstructedBook, observe_sustained_absorption,
)


def fixture(direction="LONG"):
    def book(uid, t, size, *, broken=False):
        side = ((D("100" if direction == "LONG" else "102"), D(size)),)
        if broken:
            side = ((D("99" if direction == "LONG" else "103"), D(size)),)
        other = ((D("102" if direction == "LONG" else "100"), D("10")),)
        bids, asks = (side, other) if direction == "LONG" else (other, side)
        return ReconstructedBook("BTCUSDT", 1, uid, t, t, bids, asks)
    times = (999, 1002, 1003, 1009, 1012, 1013, 1019)
    books = tuple(book(i, t, q) for i,(t,q) in enumerate(
        zip(times, ("10","6","10","10","6","10","10"))
    ))
    prints = tuple(AvailablePrint(TakerPrint(
        "BTCUSDT", str(i), t, "Sell" if direction == "LONG" else "Buy",
        D("100" if direction == "LONG" else "102"), D("4")
    ), 1, t) for i,t in enumerate((1001,1011)))
    return books, prints


def observe(books, prints, **kwargs):
    return observe_sustained_absorption(books, prints, **(
        dict(symbol="BTCUSDT", direction="LONG", generation=1, start_ms=1000,
             end_ms=1020, decision_ms=1020, window_ms=10, max_quote_age_ms=10,
             level_count=1) | kwargs
    ))


class SustainedAbsorptionTests(unittest.TestCase):
    def test_mirrored_recovery_never_grants_authority(self):
        for direction in ("LONG", "SHORT"):
            with self.subTest(direction=direction):
                result = observe(*fixture(direction), direction=direction)
                self.assertIsNotNone(result)
                self.assertTrue(result.repeated_recovery_observed)
                self.assertEqual(result.minimum_depth_fraction, D("0.6"))
                self.assertEqual([w.recovery_fraction for w in result.windows], [D(1),D(1)])
                self.assertFalse(result.adverse_quote_break)
                self.assertFalse(result.source_complete)
                self.assertFalse(result.trading_authorized)

    def test_churn_without_prints_is_not_recovery(self):
        books, _ = fixture()
        result = observe(books, ())
        self.assertFalse(result.repeated_recovery_observed)
        self.assertTrue(all(w.recovery_fraction is None for w in result.windows))

    def test_credit_not_reused_by_more_quote_revisions(self):
        books, prints = fixture()
        result = observe(books, prints[:1])
        self.assertEqual(result.windows[0].compatible_recovery_notional, D(400))
        self.assertEqual(result.windows[1].compatible_recovery_notional, D(0))
        self.assertFalse(result.repeated_recovery_observed)

    def test_quote_collapse_is_visible_even_after_recovery(self):
        books, prints = fixture()
        bad = replace(books[3], bids=((D(99),D(10)),))
        result = observe(books[:3]+(bad,)+books[4:], prints)
        self.assertTrue(result.adverse_quote_break)
        self.assertEqual(result.minimum_depth_notional, D(0))

    def test_equal_timestamp_preserves_pressure_but_no_credit(self):
        books, prints = fixture()
        tied = replace(prints[0], print=replace(prints[0].print,event_ms=1002),
                       available_at_ms=1002)
        result = observe(books, (tied, prints[1]))
        self.assertEqual(result.windows[0].opposing_notional, D(400))
        self.assertEqual(result.windows[0].compatible_recovery_notional, D(0))

    def test_sparse_opt_in_does_not_credit_stale_recovery(self):
        books, prints = fixture()
        result = observe(books, prints, max_quote_age_ms=2, allow_sparse_updates=True)
        self.assertIsNotNone(result)
        self.assertFalse(result.repeated_recovery_observed)
        # A real skipped update still fails closed.
        self.assertIsNone(observe(books[:2]+books[3:], prints,
                                  max_quote_age_ms=2, allow_sparse_updates=True))
        self.assertIsNone(observe(books, prints, max_quote_age_ms=0,
                                  allow_sparse_updates=True))

    def test_reject_gap_future_mixed_generation_or_duplicate(self):
        books, prints = fixture()
        for bad in (
            replace(books[2], update_id=9),
            replace(books[2], generation=2),
            replace(books[2], available_at_ms=1021),
            replace(books[2], bids=((D(103),D(10)),)),
        ):
            self.assertIsNone(observe(books[:2]+(bad,)+books[3:], prints))
        self.assertIsNone(observe(books, (prints[0],prints[0])))
        self.assertIsNone(observe(books, (replace(prints[0], generation=2),)))
        self.assertIsNone(observe(books, prints, max_quote_age_ms=1))
        self.assertIsNone(observe(books, prints, decision_ms=1019))



    def test_decision_time_baseline_matches_start_time_measurements(self):
        books, prints = fixture()
        late = replace(books[0], available_at_ms=1001)
        result = observe((late,) + books[1:], prints)
        self.assertIsNotNone(result)
        self.assertEqual(result.minimum_depth_fraction, D("0.6"))
        self.assertEqual([w.recovery_fraction for w in result.windows], [D(1), D(1)])
        self.assertFalse(result.adverse_quote_break)

    def test_baseline_received_after_decision_is_future_data(self):
        books, prints = fixture()
        late = replace(books[0], available_at_ms=1021)
        self.assertIsNone(observe((late,) + books[1:], prints))

    def test_late_baseline_keeps_gap_future_and_crossed_rejections(self):
        books, prints = fixture()
        late = replace(books[0], available_at_ms=1001)
        sequence = (late,) + books[1:]
        self.assertIsNone(observe(sequence[:2] + sequence[3:], prints))
        self.assertIsNone(observe(sequence, prints, decision_ms=1019))
        crossed = replace(sequence[2], bids=((D("103"), D("10")),))
        self.assertIsNone(observe(sequence[:2] + (crossed,) + sequence[3:], prints))

    def test_late_intermediate_pre_window_state_is_the_true_baseline(self):
        # The last pre-window exchange event defines the band even when its
        # receipt completes only by the decision; the earlier, deeper state
        # contributes neither depth nor recovery credit (no false attribution
        # of the pre-window depletion to the window).
        def book(uid, t, available, size):
            return ReconstructedBook("BTCUSDT", 1, uid, t, available,
                                     ((D("100"), D(size)),), ((D("102"), D("10")),))
        books = (
            book(0, 995, 996, "10"),
            book(1, 998, 1010, "6"),
            book(2, 1003, 1011, "6"),
            book(3, 1009, 1012, "10"),
            book(4, 1015, 1016, "10"),
        )
        prints = (AvailablePrint(TakerPrint(
            "BTCUSDT", "0", 1005, "Sell", D("100"), D("4")), 1, 1011),)
        result = observe(books, prints)
        self.assertIsNotNone(result)
        self.assertEqual(result.minimum_depth_fraction, D(1))
        self.assertEqual(result.windows[0].compatible_print_notional, D(400))
        self.assertEqual(result.windows[0].compatible_recovery_notional, D(0))
        self.assertEqual(result.windows[0].recovery_fraction, D(0))
        self.assertFalse(result.repeated_recovery_observed)
        self.assertFalse(result.adverse_quote_break)


class L200WindowTests(unittest.TestCase):
    def fixture(self):
        symbol = "BTCUSDT"
        topic = "orderbook.200.BTCUSDT"
        frames = []
        for i in range(22):
            t = 999 + i * 1000
            bids = (
                [[str(p), "10"] for p in range(100, 95, -1)] if i == 0
                else [["100", "6"]] if i in (1, 11)
                else [["100", "10"]] if i in (2, 12)
                else []
            )
            asks = [[str(p), "10"] for p in range(102, 107)] if i == 0 else []
            frames.append((t, {
                "topic": topic, "type": "snapshot" if i == 0 else "delta",
                "cts": t, "ts": t,
                "data": {"s": symbol, "u": 100 + i, "seq": 1000 + i,
                         "b": bids, "a": asks},
            }))
        prints = [
            {"sequence": i, "trade_id": str(i), "timestamp_ms": t,
             "received_at_ms": t, "side": "Sell", "price": "100", "quantity": "4"}
            for i, t in enumerate((1500, 11500))
        ]
        receipt = {
            "trade_generation": 1, "trade_interval_bracketed": True,
            "book_update_ids_contiguous": True,
            "public_trade_completeness": "UNPROVEN",
            "subscription_acks": {
                name: {"generation": 1, "received_at_ms": 500}
                for name in (topic, "publicTrade.BTCUSDT")
            },
        }
        return dict(symbol=symbol, direction="LONG", start=1000, end=21000,
                    decision=22000, known=100, receipt=receipt,
                    frames=tuple(frames), raw_prints=tuple(prints))

    def test_native_cursor_accepts_quiet_contiguous_updates_not_loss_or_delay(self):
        frames = self.fixture()["frames"]
        snapshot = frames[0]
        received, delta = frames[1]
        late = received + 2932
        quiet = (late, {**delta, "cts": late, "ts": late})
        cursor = L200BookCursor("BTCUSDT", 1, 100, epoch=1)
        self.assertTrue(cursor.advance((snapshot, quiet), decision=late))
        self.assertEqual(cursor.previous[0], delta["data"]["u"])
        self.assertFalse(cursor.advance((snapshot, quiet, (
            late + 1, {**delta, "cts": late + 1, "ts": late + 1,
                       "data": {**delta["data"], "u": delta["data"]["u"] + 2,
                                "seq": delta["data"]["seq"] + 2}},
        )), decision=late + 1))
        self.assertEqual(cursor.status, "BOOK_CONTINUITY_UNPROVEN")
        self.assertFalse(cursor.advance((snapshot, (late + 2001, quiet[1])),
                                        decision=late + 2001))
        self.assertEqual(cursor.status, "INVALID_RECEIPT")

    def test_sparse_native_window_keeps_boundary_freshness_and_no_stale_credit(self):
        args = self.fixture()
        frames = args["frames"]
        # Delay the first delta in the recovery sequence and remove the
        # intervening unchanged updates, preserving consecutive native IDs.
        sparse = []
        for i, (received, frame) in enumerate(frames):
            if i in (3, 4, 5):
                continue
            sparse.append((received, {
                **frame, "data": {**frame["data"], "u": 100 + len(sparse)},
            }))
        result = observe_l200_window(**(args | {"frames": tuple(sparse)}))
        self.assertEqual(result.status, "OBSERVED_UNATTESTED")
        self.assertFalse(result.observation.trading_authorized)
        # A stale starting quote remains insufficient.
        self.assertNotEqual(observe_l200_window(**(args | {
            "frames": tuple(sparse), "start": 4000, "end": 24000,
            "decision": 25000,
        })).status, "OBSERVED_UNATTESTED")

    def test_in_memory_and_archived_window_use_identical_reconstruction(self):
        args = self.fixture()
        result = observe_l200_window(**args)
        self.assertEqual(result.status, "OBSERVED_UNATTESTED")
        self.assertTrue(result.observation.repeated_recovery_observed)
        self.assertFalse(result.observation.source_complete)
        self.assertFalse(result.observation.trading_authorized)
        archive = {
            "schema": "PAPER_BOX_PASSIVE_L200_V1", "depth": 200,
            "source_complete": False, "trading_authorized": False,
            "symbol": args["symbol"], "direction": args["direction"],
            "start_ms": args["start"], "end_ms": args["end"],
            "captured_at_ms": args["decision"], "approved_at_ms": args["known"],
            "candidate_updated_at_ms": args["known"], "passive_receipt": args["receipt"],
            "book_frames": list(args["frames"]), "prints": list(args["raw_prints"]),
        }
        self.assertEqual(replay_passive_box(archive), result)
        archive["book_frames"] = args["frames"]
        self.assertEqual(replay_passive_box(archive).status, "INVALID_RECEIPT")

    def test_in_memory_window_rejects_missing_update_or_end_witness(self):
        args = self.fixture()
        frames = args["frames"]
        self.assertEqual(
            observe_l200_window(**(args | {"frames": frames[:2] + frames[3:]})).status,
            "BOOK_CONTINUITY_UNPROVEN",
        )
        self.assertEqual(
            observe_l200_window(**(args | {"frames": frames[:-1]})).status,
            "WINDOW_INCOMPLETE",
        )
        args["receipt"]["subscription_acks"]["publicTrade.BTCUSDT"]["generation"] = 2
        self.assertEqual(observe_l200_window(**args).status, "INVALID_RECEIPT")


    def joined_fixture(self, *, rolling=False):
        from types import SimpleNamespace
        from tests.test_robot_pattern_flow_source import PatternFlowSourceTests

        tape, recent, previous, current = PatternFlowSourceTests.fading_source()
        close = PatternFlowSourceTests.CLOSE
        args = self.fixture()
        shift = close - 21_000 if rolling else close - 60_000 - 900
        if rolling:
            tape["prints"] = tuple(
                replace(p, timestamp_ms=p.timestamp_ms + 40_000,
                        received_at_ms=p.received_at_ms + 40_000)
                if p.trade_id in ("c", "d") else p for p in tape["prints"]
            )
            for row in recent["result"]["list"]:
                if row["execId"] in ("c", "d"):
                    row["time"] = str(int(row["time"]) + 40_000)
        frames = tuple((received + shift, {
            **frame, "cts": frame["cts"] + shift, "ts": frame["ts"] + shift,
        }) for received, frame in args["frames"])
        receipt = args["receipt"]
        receipt["trade_generation"] = tape["generation"]
        receipt["trade_interval_bracketed"] = False
        for ack in receipt["subscription_acks"].values():
            ack["generation"] = tape["generation"]
            ack["received_at_ms"] += shift
        known = args["known"] + shift
        source_id = "box-plan-1"
        record = SimpleNamespace(
            candidate_id="box-robot-1", symbol=SimpleNamespace(value="BTCUSDT"),
            state_revision=4, status="APPROVED",
            trading_account_id=SimpleNamespace(value="paper"),
            approved_at_ms=known, updated_at_ms=known, snapshot_sha256="a" * 64,
            signal_snapshot={
                "pattern": "IKIGAI_BOX", "environment": "PAPER",
                "execution_authorized": False, "source_box_candidate_id": source_id,
                "identity": {"direction": "LONG", "symbol": "BTCUSDT"},
                "plan": {"direction": "LONG"},
            },
            robot_state={"phase": "BOX_ENTRY_READY", "direction": "LONG",
                         "source_box_candidate_id": source_id},
        )
        snapshot = {"tape": tape, "book_frames": frames,
                    "subscription_acks": receipt["subscription_acks"], "book_epoch": 1}
        return record, snapshot, receipt, recent, previous, current, close

    def test_exact_l200_interval_uses_certified_tape_without_entry_direction(self):
        record, snapshot, receipt, recent, previous, current, close = self.joined_fixture()
        result = join_box_l200_certified_prints(
            record, snapshot, receipt, recent, previous, current,
            closed_at_ms=close, decision_ms=close + 5_000,
        )
        self.assertIsNotNone(result)
        self.assertEqual(result.absorption.candidate_id, record.candidate_id)
        self.assertEqual(result.absorption.state_revision, record.state_revision)
        self.assertEqual(result.absorption.snapshot_sha256, record.snapshot_sha256)
        self.assertEqual(result.absorption.generation, snapshot["tape"]["generation"])
        self.assertFalse(result.print_transition.buy_wave_accelerating)
        self.assertEqual(len(result.print_facts_sha256), 64)
        self.assertFalse(result.source_complete)
        self.assertFalse(result.trading_authorized)

    def test_join_rejects_bad_parity_generation_or_outside_certified_interval(self):
        record, snapshot, receipt, recent, previous, current, close = self.joined_fixture()

        def join(snap=snapshot, proof=receipt):
            return join_box_l200_certified_prints(
                record, snap, proof, recent, previous, current,
                closed_at_ms=close, decision_ms=close + 5_000,
            )

        self.assertIsNone(join({**snapshot, "tape": {
            **snapshot["tape"], "prints": snapshot["tape"]["prints"][:-1],
        }}))
        self.assertIsNone(join(proof={**receipt, "trade_generation": 99}))
        shifted = tuple((received + 60_000, {
            **frame, "cts": frame["cts"] + 60_000, "ts": frame["ts"] + 60_000,
        }) for received, frame in snapshot["book_frames"])
        self.assertIsNone(join({**snapshot, "book_frames": shifted}))
        record.updated_at_ms = snapshot["book_frames"][0][0] + 1
        self.assertIsNone(join())

    def test_cursor_survives_raw_snapshot_eviction_only_with_native_continuity(self):
        args = self.fixture()
        initial = args["frames"][0]
        frames = (initial,) + tuple(
            (999 + i * 100, {
                "type": "delta", "topic": "orderbook.200.BTCUSDT",
                "cts": 999 + i * 100, "ts": 999 + i * 100,
                "data": {"s": "BTCUSDT", "u": 100 + i, "seq": 1000 + i,
                         "b": [], "a": []},
            }) for i in range(1, 1031)
        )
        cursor = L200BookCursor("BTCUSDT", 1, 100, epoch=1)
        self.assertTrue(cursor.advance(frames[:1000], decision=200_000))
        self.assertTrue(cursor.advance(frames[-1024:], decision=200_000))
        self.assertIs(cursor.anchor, initial)
        self.assertIs(cursor.last, frames[-1])
        self.assertEqual(len(cursor.states), 1024)
        end = frames[-1][0]
        status, states = cursor.window(start=end - 20_000, end=end, decision=200_000)
        self.assertEqual(status, "OBSERVED_UNATTESTED")
        self.assertTrue(states)
        self.assertEqual(states[-1].update_id, 1129)
        self.assertEqual(states[-1].bids, cursor.states[-1].bids)
        bad = (end + 200, {
            **frames[-1][1], "cts": end + 200, "ts": end + 200,
            "data": {**frames[-1][1]["data"], "u": 1132, "seq": 2032},
        })
        self.assertFalse(cursor.advance((bad,), decision=200_000))
        self.assertEqual(cursor.status, "BOOK_CONTINUITY_UNPROVEN")
        self.assertFalse(cursor.states)
        self.assertFalse(cursor.advance(frames[-20:], decision=200_000))
        self.assertEqual(cursor.status, "NO_BASELINE")

    def test_cursor_join_uses_latest_complete_interval_and_native_epoch(self):
        record, snapshot, receipt, recent, previous, current, close = self.joined_fixture(rolling=True)
        cursor = L200BookCursor("BTCUSDT", snapshot["tape"]["generation"],
                                record.updated_at_ms, epoch=snapshot["book_epoch"])
        self.assertTrue(cursor.advance(snapshot["book_frames"][:15], decision=close + 5000))
        self.assertTrue(cursor.advance(snapshot["book_frames"][10:], decision=close + 5000))
        detached = {**snapshot, "book_frames": snapshot["book_frames"][10:]}
        result = join_box_l200_certified_prints(
            record, detached, None, recent, previous, current,
            closed_at_ms=close, decision_ms=close + 5000, cursor=cursor,
        )
        self.assertIsNotNone(result)
        self.assertEqual(result.absorption.observation.windows[0].start_ms, close - 20_000)
        self.assertEqual(result.absorption.observation.windows[-1].end_ms, close)
        self.assertFalse(result.trading_authorized)
        self.assertIsNone(join_box_l200_certified_prints(
            record, {**detached, "book_epoch": 2}, None, recent, previous, current,
            closed_at_ms=close, decision_ms=close + 5000, cursor=cursor,
        ))

    def recent_fixture(self, *, day_offset=0):
        from terminal.market_data.impulse_observation import ObservedPrint
        record, _, _, _, _, _, _ = self.joined_fixture()
        args = self.fixture()
        # Entire 20s interval ends inside a still-open M1.
        shift = 1_820_000 + day_offset
        record.approved_at_ms = record.updated_at_ms = args["known"] + shift
        frames = tuple((received + shift, {
            **frame, "cts": frame["cts"] + shift, "ts": frame["ts"] + shift,
        }) for received, frame in args["frames"])
        start, end = args["start"] + shift, args["end"] + shift
        now = args["decision"] + shift
        prints = tuple(
            ObservedPrint(tid, stamp + shift, i + 1, side,
                          D(price), D(size), stamp + shift)
            for i, (tid, stamp, side, price, size) in enumerate((
                ("pre", 900, "Sell", "100", "1"),
                ("sell1", 1500, "Sell", "100", "4"),
                ("sell2", 11500, "Sell", "100", "4"),
                ("buy1", 18500, "Buy", "102", "10"),
                ("post", 21000, "Buy", "102", "1"),
            ))
        )
        acks = {topic: {**ack, "received_at_ms": ack["received_at_ms"] + shift}
                for topic, ack in args["receipt"]["subscription_acks"].items()}
        tape = {"symbol": record.symbol.value, "generation": 1,
                "invalid_frames": 0, "order_authority": False,
                "continuity": "UNPROVEN", "buffer_capacity": 1000, "prints": prints}
        snapshot = {"tape": tape, "book_frames": frames, "book_epoch": 1,
                    "subscription_acks": acks}
        recent = {"retCode": 0, "time": now - 100, "result": {
            "category": "linear", "list": [
                {"symbol": record.symbol.value, "execId": p.trade_id,
                 "time": str(p.timestamp_ms), "seq": str(p.sequence),
                 "side": p.side, "price": str(p.price), "size": str(p.quantity)}
                for p in prints
            ],
        }}
        cursor = L200BookCursor(record.symbol.value, 1, record.updated_at_ms, epoch=1)
        self.assertTrue(cursor.advance(frames, decision=now))
        return record, snapshot, cursor, recent, (start, end), now

    def test_recent_join_without_closed_m1_is_exact_but_non_authoritative(self):
        record, snapshot, cursor, recent, window, now = self.recent_fixture()
        self.assertNotEqual(window[1] % 60_000, 0)
        self.assertEqual(recent_box_window(record, snapshot, cursor, decision_ms=now), window)
        result = join_box_recent_prints(record, snapshot, cursor, recent,
                                        window=window, decision_ms=now)
        self.assertIsNotNone(result)
        self.assertEqual(result.matched_prints, 3)
        self.assertEqual((result.start_ms, result.end_ms), window)
        self.assertTrue(result.absorption.observation.repeated_recovery_observed)
        self.assertTrue(result.print_transition.buy_wave_accelerating)
        self.assertFalse(result.source_complete)
        self.assertFalse(result.trading_authorized)


    def test_historical_modeled_box_join_remains_isolated_and_non_authoritative(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        from research.simulator_v2.simulation_flow_driver import ModeledRecentREST
        from tests.historical_paper_flow import historical_box_modeled_join
        from terminal.market_data import pattern_flow_observer as flow

        record, snapshot, cursor, recent, window, now = self.recent_fixture()
        expected = join_box_recent_prints(record, snapshot, cursor, recent,
                                          window=window, decision_ms=now)
        self.assertIsNotNone(expected)
        modeled = dict(recent, simulation_provenance="MODELED_ARCHIVE_PREFIX_NOT_INDEPENDENT")
        kwargs = dict(window=window, decision_ms=now)
        self.assertIsNone(flow.join_box_recent_prints(record, snapshot, cursor, modeled, **kwargs))
        with TemporaryDirectory(prefix="historical-paper-") as folder:
            db = Path(folder) / "paper.sqlite3"
            db.touch()
            rest = ModeledRecentREST(record.symbol.value, lambda: now)
            observer = SimpleNamespace(
                _db_path=db, _flow_account=record.trading_account_id, _rest=rest,
                _started=False, _thread=SimpleNamespace(is_alive=lambda: False))
            with historical_box_modeled_join(
                    observer, database_path=db, rest=rest,
                    candidate_id=record.candidate_id, snapshot_sha256=record.snapshot_sha256,
                    source_ref=record.signal_snapshot["source_box_candidate_id"]) as counts:
                actual = flow.join_box_recent_prints(record, snapshot, cursor, modeled, **kwargs)
                self.assertEqual(actual, expected)
                self.assertFalse(actual.source_complete)
                self.assertFalse(actual.trading_authorized)
                foreign = SimpleNamespace(**vars(record))
                foreign.candidate_id = "foreign"
                self.assertIsNone(flow.join_box_recent_prints(foreign, snapshot, cursor, modeled, **kwargs))
                self.assertEqual(counts, {"attempts": 1, "production_provenance_refusals": 1,
                                          "modeled_overlap_receipts": 1})
        self.assertIsNone(flow.join_box_recent_prints(record, snapshot, cursor, modeled, **kwargs))

    def test_native_box_liquidity_hint_matches_exact_recent_join(self):
        from terminal.market_data.passive_box_replay import native_box_liquidity_hint

        for case, expected in (
                ("positive", "box_liquidity_ready"),
                ("adverse", "box_liquidity_adverse_quote_break"),
                ("no_recovery", "box_liquidity_no_repeated_recovery")):
            with self.subTest(case=case):
                record, snapshot, cursor, recent, window, now = self.recent_fixture()
                if case == "adverse":
                    frames = list(snapshot["book_frames"])
                    # Break below the entire frozen five-level bid band.
                    levels = ["100", "99", "98", "97", "96"]
                    collapse = [[p, "0"] for p in levels] + [["95", "10"]]
                    recover = [["95", "0"]] + [[p, "10"] for p in levels]
                    for i, bids in ((3, collapse), (4, recover)):
                        received, frame = frames[i]
                        frames[i] = (received, {**frame, "data": {**frame["data"], "b": bids}})
                    snapshot = {**snapshot, "book_frames": tuple(frames)}
                    cursor = L200BookCursor(record.symbol.value, 1, record.updated_at_ms, epoch=1)
                    self.assertTrue(cursor.advance(snapshot["book_frames"], decision=now))
                elif case == "no_recovery":
                    prints = tuple(replace(p, side="Buy") if p.trade_id == "sell2" else p
                                   for p in snapshot["tape"]["prints"])
                    snapshot = {**snapshot, "tape": {**snapshot["tape"], "prints": prints}}
                    for row in recent["result"]["list"]:
                        if row["execId"] == "sell2":
                            row["side"] = "Buy"
                self.assertEqual(recent_box_window(record, snapshot, cursor, decision_ms=now), window)
                before = (cursor.last, tuple(cursor.states))
                hint = native_box_liquidity_hint(
                    record, snapshot, cursor, window=window, decision_ms=now)
                self.assertEqual(hint, expected)
                self.assertEqual((cursor.last, tuple(cursor.states)), before)
                joined = join_box_recent_prints(
                    record, snapshot, cursor, recent, window=window, decision_ms=now)
                self.assertIsNotNone(joined)
                metric = joined.absorption.observation
                self.assertIs(metric.adverse_quote_break, case == "adverse")
                if case != "adverse":
                    self.assertIs(metric.repeated_recovery_observed, case == "positive")
                self.assertFalse(joined.source_complete)
                self.assertFalse(joined.trading_authorized)
                cursor.states.clear()
                self.assertIsNone(native_box_liquidity_hint(
                    record, snapshot, cursor, window=window, decision_ms=now))

    def test_native_recent_window_reports_first_rejection_without_changing_result(self):
        record, snapshot, cursor, _, window, now = self.recent_fixture()
        reasons = []
        def check(source, decision, expected, reason=None):
            reasons.clear()
            self.assertEqual(recent_box_window(record, source, cursor, decision_ms=decision,
                                               on_failure=reasons.append), expected)
            self.assertEqual(recent_box_window(record, source, cursor, decision_ms=decision),
                             expected)
            self.assertEqual(reasons, [] if reason is None else [reason])
        check(snapshot, now, window)
        tape = snapshot["tape"]
        def with_prints(prints):
            return {**snapshot, "tape": {**tape, "prints": prints}}
        prints = tape["prints"]
        check(with_prints(()), now, None, "window_empty_tape")
        check(with_prints(prints[1:]), now, None, "window_print_bracket")
        check(with_prints((prints[0], prints[1], prints[-1])), now, None,
              "window_print_halves")
        check(snapshot, now + 6000, None, "window_stale")
        cursor.states.clear()
        check(snapshot, now, None, "window_book_end_missing")

    def test_native_window_failure_detail_keeps_original_rejection(self):
        from terminal.market_data.passive_box_replay import native_window_failure_detail
        record, snapshot, cursor, _, window, now = self.recent_fixture()

        def refused(source, decision, reason, detail):
            reasons = []
            self.assertIsNone(recent_box_window(record, source, cursor,
                                               decision_ms=decision, on_failure=reasons.append))
            self.assertEqual(reasons, [reason])
            self.assertIsNone(recent_box_window(record, source, cursor, decision_ms=decision))
            self.assertEqual(native_window_failure_detail(
                source, cursor, decision_ms=decision, reason=reason), detail)

        self.assertEqual(recent_box_window(record, snapshot, cursor, decision_ms=now), window)
        stale_now = now + 6000
        refused(snapshot, stale_now, "window_stale", "detail_window_stale_both")
        tape = snapshot["tape"]
        fresh_print = replace(tape["prints"][-1], timestamp_ms=stale_now,
                              received_at_ms=stale_now)
        fresh_tape = {**snapshot, "tape": {**tape, "prints": (*tape["prints"][:-1], fresh_print)}}
        refused(fresh_tape, stale_now, "window_stale", "detail_window_stale_book")

        received, last = snapshot["book_frames"][-1]
        new_frame = {**last, "type": "delta", "cts": stale_now, "ts": stale_now,
                     "data": {**last["data"], "u": last["data"]["u"] + 1,
                              "seq": last["data"]["seq"] + 1, "b": [], "a": []}}
        frames = (*snapshot["book_frames"], (stale_now, new_frame))
        self.assertTrue(cursor.advance(frames, decision=stale_now))
        refused({**snapshot, "book_frames": frames}, stale_now,
                "window_stale", "detail_window_stale_tape")

        record, snapshot, cursor, _, window, now = self.late_baseline_fixture(preceding=False)
        # A pre-window state received after the start but by the decision now
        # satisfies the nominal window (CR-DECISION-TIME-CAUSAL-WINDOW-001).
        self.assertEqual(recent_box_window(record, snapshot, cursor, decision_ms=now), window)
        while cursor.states and cursor.states[0].event_ms < window[0]:
            cursor.states.popleft()
        refused(snapshot, now, "window_book_baseline_missing",
                "detail_window_baseline_history_evicted")

    def late_baseline_fixture(self, *, preceding=True):
        record, snapshot, _, recent, window, now = self.recent_fixture()
        received, first = snapshot["book_frames"][0]
        delayed = received + 2
        if preceding:
            # One genuine earlier snapshot, then a late (but valid) unchanged
            # update immediately before the nominal start. Native IDs stay
            # contiguous and neither price nor print facts are modified.
            initial = (received - 199, {
                **first, "cts": first["cts"] - 199, "ts": first["ts"] - 199,
                "data": {**first["data"], "u": first["data"]["u"] - 1,
                         "seq": first["data"]["seq"] - 1},
            })
            late = (delayed, {**first, "type": "delta",
                              "data": {**first["data"], "b": [], "a": []}})
            frames = (initial, late, *snapshot["book_frames"][1:])
        else:
            frames = ((delayed, first), *snapshot["book_frames"][1:])
        snapshot = {**snapshot, "book_frames": frames}
        cursor = L200BookCursor(record.symbol.value, 1, record.updated_at_ms, epoch=1)
        self.assertTrue(cursor.advance(frames, decision=now))
        return record, snapshot, cursor, recent, window, now

    def test_recent_window_accepts_decision_time_baseline_at_nominal_window(self):
        record, snapshot, cursor, recent, nominal, now = self.late_baseline_fixture()
        start, end = nominal
        # The late pre-window receipt no longer forces an earlier cut.
        self.assertEqual(cursor.window(start=start, end=end, decision=now)[0],
                         "OBSERVED_UNATTESTED")
        self.assertEqual(recent_box_window(record, snapshot, cursor, decision_ms=now),
                         nominal)
        joined = join_box_recent_prints(record, snapshot, cursor, recent,
                                        window=nominal, decision_ms=now)
        self.assertIsNotNone(joined)
        self.assertEqual(joined.matched_prints, 3)
        self.assertEqual((joined.start_ms, joined.end_ms), nominal)
        self.assertTrue(joined.absorption.observation.repeated_recovery_observed)
        self.assertTrue(joined.print_transition.buy_wave_accelerating)
        self.assertFalse(joined.trading_authorized)
        # No retry of a different window after independent evidence fails.
        self.assertIsNone(join_box_recent_prints(
            record, snapshot, cursor, recent, window=(start - 1, end - 1),
            decision_ms=now))

    def test_recent_window_requires_pre_window_state_and_fresh_decision(self):
        record, snapshot, cursor, _, nominal, now = self.late_baseline_fixture(preceding=False)
        # A receipt by the decision is sufficient at the nominal window.
        self.assertEqual(recent_box_window(record, snapshot, cursor, decision_ms=now),
                         nominal)
        # With no pre-window state the window stays unproven.
        while cursor.states and cursor.states[0].event_ms < nominal[0]:
            cursor.states.popleft()
        self.assertIsNone(recent_box_window(record, snapshot, cursor, decision_ms=now))
        # A stale decision keeps refusing regardless of baseline receipt.
        record, snapshot, cursor, _, nominal, now = self.late_baseline_fixture()
        self.assertIsNone(recent_box_window(
            record, snapshot, cursor, decision_ms=nominal[1] + 5001))

    def test_window_diagnostics_keep_rejection_contract_without_fallback(self):
        for preceding in (False, True):
            with self.subTest(preceding=preceding):
                record, snapshot, cursor, _, nominal, now = self.late_baseline_fixture(
                    preceding=preceding)
                failures, details = [], []
                result = recent_box_window(
                    record, snapshot, cursor, decision_ms=now,
                    on_failure=failures.append, on_detail=details.append)
                self.assertEqual(result, nominal)
                self.assertEqual(failures, [])
                self.assertEqual(details, [])
        # Without any pre-window state the refusal is reported exactly once.
        record, snapshot, cursor, _, nominal, now = self.late_baseline_fixture()
        while cursor.states and cursor.states[0].event_ms < nominal[0]:
            cursor.states.popleft()
        failures, details = [], []
        self.assertIsNone(recent_box_window(
            record, snapshot, cursor, decision_ms=now,
            on_failure=failures.append, on_detail=details.append))
        self.assertEqual(failures, ["window_book_baseline_missing"])
        self.assertEqual(details, [])

    def test_native_snapshot_before_ack_requires_actual_send_and_post_ack_window(self):
        from terminal.market_data.pattern_flow_observer import PatternFlowObserver

        record, snapshot, cursor, recent, window, now = self.recent_fixture()
        topic = "orderbook.200." + record.symbol.value
        anchor = cursor.anchor[0]
        ack = snapshot["subscription_acks"][topic]
        ack.update(request_id="f:actual", sent_at_ms=anchor - 100,
                   received_at_ms=anchor + 1)
        selected = record, 2, object()
        checkpoint = PatternFlowObserver._native_cursor_checkpoint(
            selected, snapshot, None, decision=now)
        self.assertIsNotNone(checkpoint)
        self.assertEqual(recent_box_window(record, snapshot, cursor, decision_ms=now), window)
        self.assertIsNotNone(join_box_recent_prints(
            record, snapshot, cursor, recent, window=window, decision_ms=now))

        original = dict(ack)
        for changes in (
            {"sent_at_ms": anchor + 1},
            {"generation": 2},
            {"received_at_ms": now + 1},
            {"request_id": "foreign"},
        ):
            ack.update(original | changes)
            self.assertIsNone(PatternFlowObserver._native_cursor_checkpoint(
                selected, snapshot, None, decision=now))
            self.assertIsNone(recent_box_window(record, snapshot, cursor, decision_ms=now))
        ack.update(original | {"received_at_ms": window[0] + 1})
        self.assertIsNotNone(PatternFlowObserver._native_cursor_checkpoint(
            selected, snapshot, None, decision=now))
        self.assertIsNone(recent_box_window(record, snapshot, cursor, decision_ms=now))
        ack.update(original)
        del ack["sent_at_ms"]
        self.assertIsNone(PatternFlowObserver._native_cursor_checkpoint(
            selected, snapshot, None, decision=now))

    def test_triangle_recent_join_uses_same_source_before_m1_breakout(self):
        from robot_state_machine import STATE_VERSION
        from terminal.market_data.passive_box_replay import (
            recent_triangle_window, join_triangle_recent_prints,
        )
        record, snapshot, cursor, recent, window, now = self.recent_fixture()
        box = join_box_recent_prints(record, snapshot, cursor, recent,
                                     window=window, decision_ms=now)
        self.assertIsNotNone(box)
        record.signal_snapshot = {"pattern": "Triangle Compression",
                                  "symbol": record.symbol.value}
        record.robot_state = {"pattern": "Triangle Compression",
                              "phase": "WAITING_BREAKOUT", "direction": None,
                              "state_version": STATE_VERSION}
        self.assertNotEqual(window[1] % 60_000, 0)
        for direction in ("LONG", "SHORT"):
            with self.subTest(direction=direction):
                self.assertEqual(recent_triangle_window(
                    record, snapshot, cursor, direction=direction, decision_ms=now,
                ), window)
                result = join_triangle_recent_prints(
                    record, snapshot, cursor, recent, direction=direction,
                    window=window, decision_ms=now,
                )
                self.assertIsNotNone(result)
                self.assertEqual(result.candidate_id, record.candidate_id)
                self.assertEqual(result.state_revision, record.state_revision)
                self.assertEqual(result.snapshot_sha256, record.snapshot_sha256)
                self.assertEqual(result.pattern, "Triangle Compression")
                self.assertEqual(result.absorption.direction, direction)
                self.assertEqual(result.book_epoch, cursor.epoch)
                self.assertEqual(result.print_facts_sha256, box.print_facts_sha256)
                self.assertEqual(result.print_transition, box.print_transition)
                self.assertFalse(result.source_complete)
                self.assertFalse(result.trading_authorized)
                if direction == "LONG":
                    self.assertEqual(result.absorption, box.absorption.observation)
        self.assertIsNone(record.robot_state["direction"])

    def test_l_shape_recent_join_reuses_exact_source_without_retest_candle(self):
        from robot_l_shape import initialize_state
        from terminal.market_data.passive_box_replay import (
            l_shape_recent_directions, recent_l_shape_window, join_l_shape_recent_prints,
        )
        record, snapshot, cursor, recent, window, now = self.recent_fixture()
        breakout = (record.approved_at_ms // 60_000 - 1) * 60_000
        for direction in ("LONG", "SHORT"):
            with self.subTest(direction=direction):
                long = direction == "LONG"
                record.signal_snapshot = {
                    "pattern": "L-shape", "symbol": record.symbol.value,
                    "l_shape": {
                        "direction": direction, "source_timeframe": "1",
                        "breakout_time_ms": breakout, "reference": "101",
                        "stop": "99" if long else "103",
                        "structural_stop": "99" if long else "103",
                        "target": "109" if long else "93",
                        "stop_kind": "STRUCTURAL", "potential_percent": "7",
                        "reward_risk": "4",
                    },
                }
                record.robot_state, _ = initialize_state({
                    "status": "APPROVED", "signal_snapshot": record.signal_snapshot,
                })
                self.assertIsNone(record.robot_state["retest_time_ms"])
                self.assertEqual(l_shape_recent_directions(record, decision_ms=now), (direction,))
                self.assertEqual(recent_l_shape_window(
                    record, snapshot, cursor, decision_ms=now), window)
                def join(stamp=now):
                    return join_l_shape_recent_prints(
                        record, snapshot, cursor, recent, window=window, decision_ms=stamp)
                result = join()
                self.assertIsNotNone(result)
                self.assertEqual(result.pattern, "L-shape")
                self.assertEqual(result.candidate_id, record.candidate_id)
                self.assertEqual(result.state_revision, record.state_revision)
                self.assertEqual(result.snapshot_sha256, record.snapshot_sha256)
                self.assertEqual(result.absorption.direction, direction)
                self.assertEqual(result.book_epoch, cursor.epoch)
                self.assertFalse(result.trading_authorized)
                self.assertIsNone(join(window[1] + 5001))
                record.robot_state["direction"] = "SHORT" if long else "LONG"
                self.assertIsNone(join())
                record.robot_state["direction"] = direction
                record.robot_state["execution"] = {"limit_order_id": "owned"}
                self.assertIsNone(join())
                record.robot_state.pop("execution")
                record.signal_snapshot["pattern"] = "MIRROR"
                self.assertIsNone(join())

    def test_mirror_recent_join_binds_original_confirmation_without_order_authority(self):
        from robot_l_shape import initialize_state
        from terminal.market_data.passive_box_replay import (
            mirror_recent_directions, recent_mirror_window, join_mirror_recent_prints,
            l_shape_recent_directions,
        )
        record, snapshot, cursor, recent, window, now = self.recent_fixture()
        breakout = (record.approved_at_ms // 60_000 - 1) * 60_000
        for direction in ("LONG", "SHORT"):
            with self.subTest(direction=direction):
                long = direction == "LONG"
                record.signal_snapshot = {
                    "pattern": "MIRROR", "symbol": record.symbol.value,
                    "mirror_entry": {
                        "direction": direction, "source_timeframe": "1",
                        "breakout_time_ms": breakout, "reference": "101",
                        "stop": "99" if long else "103",
                        "structural_stop": "99" if long else "103",
                        "target": "109" if long else "93",
                        "stop_kind": "STRUCTURAL", "potential_percent": "7",
                        "reward_risk": "4", "level_id": "lvl-test",
                        "level_source": "swing_zone", "level_pattern": None,
                        "level_side": "lower" if long else "upper",
                        "level_breakout_direction": "DOWN" if long else "UP",
                        "confirmation": {"kind": "ENGULFING", "timeframe": "1",
                                         "close_time_ms": breakout + 60_000},
                    },
                }
                record.robot_state, _ = initialize_state({
                    "status": "APPROVED", "signal_snapshot": record.signal_snapshot,
                })
                self.assertEqual(mirror_recent_directions(record, decision_ms=now), (direction,))
                self.assertEqual(l_shape_recent_directions(record, decision_ms=now), ())
                self.assertEqual(recent_mirror_window(
                    record, snapshot, cursor, decision_ms=now), window)

                def join(stamp=now):
                    return join_mirror_recent_prints(
                        record, snapshot, cursor, recent, window=window, decision_ms=stamp)

                result = join()
                self.assertIsNotNone(result)
                self.assertEqual((result.pattern, result.candidate_id, result.state_revision,
                                  result.snapshot_sha256, result.book_epoch),
                                 ("MIRROR", record.candidate_id, record.state_revision,
                                  record.snapshot_sha256, cursor.epoch))
                self.assertEqual(result.absorption.direction, direction)
                self.assertFalse(result.trading_authorized)
                self.assertIsNone(join(window[1] + 5001))
                state = record.robot_state
                for field, value in (
                    ("direction", "SHORT" if long else "LONG"),
                    ("retest_time_ms", breakout + 120_000),
                    ("execution", {"limit_order_id": "owned"}),
                ):
                    with self.subTest(field=field):
                        record.robot_state = {**state, field: value}
                        self.assertIsNone(join())
                record.robot_state = state
                terms = record.signal_snapshot["mirror_entry"]
                terms["level_side"] = "upper" if long else "lower"
                self.assertIsNone(join())
                terms["level_side"] = "lower" if long else "upper"
                terms["confirmation"]["kind"] = "UNKNOWN"
                self.assertIsNone(join())

    def test_l_shape_recent_quote_freezes_native_protection_without_retest(self):
        from dataclasses import replace
        from robot_entry_limit import (
            freeze_l_shape_impulse_intent, L_SHAPE_IMPULSE_LIMIT_MODE,
            RobotEntryLimitError,
        )
        from robot_l_shape import initialize_state
        from terminal.market_data.passive_box_replay import join_l_shape_recent_prints
        from terminal.market_data.models import NormalizedOrderBook, BookHealth, PriceLevel
        from terminal.domain.models import Symbol, Price, Quantity, OrderSide
        record, snapshot, cursor, recent, window, now = self.recent_fixture()
        record.signal_snapshot = {
            "pattern": "L-shape", "symbol": record.symbol.value,
            "l_shape": {
                "direction": "LONG", "source_timeframe": "1",
                "breakout_time_ms": (record.approved_at_ms // 60_000 - 1) * 60_000,
                "reference": "101", "stop": "99", "structural_stop": "99",
                "target": "109", "stop_kind": "STRUCTURAL",
                "potential_percent": "7", "reward_risk": "4",
            },
        }
        record.robot_state, _ = initialize_state({
            "status": "APPROVED", "signal_snapshot": record.signal_snapshot,
        })
        receipt = join_l_shape_recent_prints(
            record, snapshot, cursor, recent, window=window, decision_ms=now)
        self.assertIsNotNone(receipt)
        book = NormalizedOrderBook(
            symbol=Symbol(record.symbol.value),
            bids=(PriceLevel(Price(D("101.5")), Quantity(D("10"))),),
            asks=(PriceLevel(Price(D("102")), Quantity(D("10"))),),
            health=BookHealth.READY, received_at_ms=now, available_depth=1,
        )
        def freeze(source=receipt, current=book, stamp=now):
            return freeze_l_shape_impulse_intent(
                record, source, current, ready_version=2, tick_size=D("0.01"),
                now_ms=stamp)
        quote, intent = freeze()
        self.assertEqual(quote.request.side, OrderSide.BUY)
        self.assertEqual(quote.quoted_price, D("102"))
        self.assertEqual(quote.stop_price, D("100.47"))
        self.assertEqual(quote.take_price, D("109"))
        self.assertGreaterEqual(quote.planned_net_rr, D("2"))
        self.assertFalse(quote.trading_authorized)
        self.assertEqual(intent["version"], L_SHAPE_IMPULSE_LIMIT_MODE)
        self.assertEqual(intent["entry_admission_version"], 2)
        self.assertEqual(intent["expires_at_ms"], window[1] + 5000)
        self.assertEqual(freeze(), (quote, intent))
        self.assertIsNone(record.robot_state["retest_time_ms"])
        for bad_book in (
            replace(book, received_at_ms=window[1]-1),
            replace(book, bids=(PriceLevel(Price(D("101")), Quantity(D("10"))),)),
            replace(book, asks=(PriceLevel(Price(D("109")), Quantity(D("10"))),)),
        ):
            with self.assertRaises(RobotEntryLimitError):
                freeze(current=bad_book)
        with self.assertRaises(RobotEntryLimitError):
            freeze(source=replace(receipt, state_revision=receipt.state_revision+1))
        with self.assertRaises(RobotEntryLimitError):
            freeze(stamp=window[1]+5001)
        record.robot_state["execution"] = {"limit_order_id": "already-owned"}
        with self.assertRaises(RobotEntryLimitError):
            freeze()

    def test_mirror_recent_quote_preserves_buffered_formation_stop_and_costs(self):
        from dataclasses import replace
        from robot_entry_limit import (
            freeze_mirror_impulse_intent, mirror_impulse_intent_matches_source,
            MIRROR_IMPULSE_LIMIT_MODE, RobotEntryLimitError,
        )
        from robot_l_shape import initialize_state, net_reward_risk
        from mirror_retest_robot import STOP_SLIPPAGE_FRACTION
        from terminal.market_data.passive_box_replay import join_mirror_recent_prints
        from terminal.market_data.models import NormalizedOrderBook, BookHealth, PriceLevel
        from terminal.domain.models import Symbol, Price, Quantity
        record, snapshot, cursor, recent, window, now = self.recent_fixture()
        breakout = (record.approved_at_ms // 60_000 - 1) * 60_000
        record.signal_snapshot = {
            "pattern": "MIRROR", "symbol": record.symbol.value,
            "mirror_entry": {
                "direction": "LONG", "source_timeframe": "1",
                "breakout_time_ms": breakout, "reference": "101",
                "stop": "100.6", "structural_stop": "100.6", "target": "109",
                "stop_kind": "STRUCTURAL", "potential_percent": "7", "reward_risk": "4",
                "level_id": "lvl-test", "level_source": "swing_zone",
                "level_pattern": None, "level_side": "lower", "level_breakout_direction": "DOWN",
                "confirmation": {"kind": "ENGULFING", "timeframe": "1",
                                 "close_time_ms": breakout + 60_000},
            },
        }
        record.robot_state, _ = initialize_state({
            "status": "APPROVED", "signal_snapshot": record.signal_snapshot,
        })
        receipt = join_mirror_recent_prints(
            record, snapshot, cursor, recent, window=window, decision_ms=now)
        self.assertIsNotNone(receipt)
        book = NormalizedOrderBook(
            symbol=Symbol(record.symbol.value),
            bids=(PriceLevel(Price(D("101.5")), Quantity(D("10"))),),
            asks=(PriceLevel(Price(D("102")), Quantity(D("10"))),),
            health=BookHealth.READY, received_at_ms=now, available_depth=1,
        )
        def freeze(source=receipt, current=book, stamp=now):
            return freeze_mirror_impulse_intent(
                record, source, current, ready_version=2, tick_size=D("0.01"),
                now_ms=stamp)
        quote, intent = freeze()
        self.assertEqual(quote.stop_price, D("100.59"))
        self.assertEqual(quote.take_price, D("109"))
        self.assertEqual(quote.planned_net_rr, net_reward_risk(
            "LONG", entry_price=D("102"), stop_price=D("100.59"),
            target_price=D("109"), exit_slippage_fraction=STOP_SLIPPAGE_FRACTION))
        self.assertEqual(intent["version"], MIRROR_IMPULSE_LIMIT_MODE)
        self.assertFalse(quote.trading_authorized)
        self.assertTrue(mirror_impulse_intent_matches_source(intent, record, receipt, ready_version=2))
        self.assertFalse(mirror_impulse_intent_matches_source(
            {**intent, "stop_price": "100.8"}, record, receipt, ready_version=2))
        with self.assertRaises(RobotEntryLimitError):
            freeze(current=replace(book, asks=(PriceLevel(Price(D("103")), Quantity(D("10"))),)))
        with self.assertRaises(RobotEntryLimitError):
            freeze(stamp=window[1]+5001)

    def test_triangle_boundary_crossing_needs_directional_print_and_later_book(self):
        from robot_state_machine import STATE_VERSION
        from terminal.market_data.passive_box_replay import (
            join_triangle_recent_prints, native_boundary_window_actionable,
        )
        from copy import deepcopy
        record, snapshot, _, recent, window, now = self.recent_fixture()
        record.signal_snapshot = {"pattern": "Triangle Compression",
                                  "symbol": record.symbol.value}
        record.robot_state = {"pattern": "Triangle Compression",
                              "phase": "WAITING_BREAKOUT", "direction": None,
                              "state_version": STATE_VERSION}

        def precheck(source, direction, bounds):
            cursor = L200BookCursor(record.symbol.value, 1, record.updated_at_ms, epoch=1)
            self.assertTrue(cursor.advance(source["book_frames"], decision=now))
            return native_boundary_window_actionable(
                record, source, cursor, directions=(direction,), window=window,
                decision_ms=now, bounds_at_ms=bounds)

        def join(source, response, direction, bounds):
            cursor = L200BookCursor(record.symbol.value, 1, record.updated_at_ms, epoch=1)
            self.assertTrue(cursor.advance(source["book_frames"], decision=now))
            result = join_triangle_recent_prints(
                record, source, cursor, response, direction=direction,
                window=window, decision_ms=now, bounds_at_ms=bounds,
            )
            self.assertIsNotNone(result)
            return result.boundary_crossing

        bounds = lambda _: (D("99"), D("101"))
        self.assertIsNone(join(snapshot, recent, "LONG", bounds))
        self.assertFalse(precheck(snapshot, "LONG", bounds))
        frames = deepcopy(snapshot["book_frames"])
        # First new bid above 101 follows the directional buy print at 18.5s.
        frames[-3][1]["data"]["b"] = [["101.5", "10"]]
        source = {**snapshot, "book_frames": frames}
        crossing = join(source, recent, "LONG", bounds)
        self.assertTrue(precheck(source, "LONG", bounds))
        self.assertFalse(precheck(source, "SHORT", bounds))
        self.assertFalse(precheck(source, "LONG", lambda _: None))
        self.assertIsNotNone(crossing)
        self.assertEqual(crossing.boundary_at_end, D("101"))
        self.assertEqual(crossing.best_bid, D("101.5"))
        self.assertTrue(crossing.wave_accelerating)
        self.assertEqual(crossing.directional_outside_prints, 1)
        self.assertLess(crossing.inside_print_at_ms, crossing.outside_print_at_ms)
        self.assertLess(crossing.last_outside_print_at_ms, crossing.book_event_at_ms)
        self.assertIsNone(join(source, recent, "LONG", lambda _: None))
        self.assertIsNone(join(source, recent, "LONG",
                               lambda _: (D("90"), D("99"))))
        self.assertIsNone(join(source, recent, "LONG",
                               lambda stamp: bounds(stamp) if stamp < window[1]
                               else (D("99"), D("101.75"))))

        # Mirror every actual source fact; no alternate short-side logic.
        def mirror_price(price):
            return str(D("202") - D(price))

        mirrored_frames = []
        for stamp, frame in frames:
            data = frame["data"]
            mirrored_frames.append((stamp, {**frame, "data": {
                **data,
                "b": [[mirror_price(price), qty] for price, qty in data["a"]],
                "a": [[mirror_price(price), qty] for price, qty in data["b"]],
            }}))
        prints = tuple(replace(p, price=D(mirror_price(p.price)),
                               side="Sell" if p.side == "Buy" else "Buy")
                       for p in snapshot["tape"]["prints"])
        mirrored = {**snapshot, "book_frames": tuple(mirrored_frames),
                    "tape": {**snapshot["tape"], "prints": prints}}
        mirrored_response = deepcopy(recent)
        for row in mirrored_response["result"]["list"]:
            row["side"] = "Sell" if row["side"] == "Buy" else "Buy"
            row["price"] = mirror_price(row["price"])
        short = join(mirrored, mirrored_response, "SHORT",
                     lambda _: (D("101"), D("103")))
        self.assertIsNotNone(short)
        self.assertTrue(precheck(mirrored, "SHORT", lambda _: (D("101"), D("103"))))
        self.assertFalse(precheck(mirrored, "LONG", lambda _: (D("101"), D("103"))))
        self.assertEqual(short.best_ask, D("100.5"))
        self.assertEqual(short.outside_print_at_ms, crossing.outside_print_at_ms)
        self.assertTrue(short.wave_accelerating)

    def test_wedge_recent_crossing_uses_frozen_geometry_without_closed_breakout(self):
        from copy import deepcopy
        from robot_state_machine import initialize_state, wedge_flow_bounds
        from robot_entry_limit import build_wedge_impulse_limit_research, RobotEntryLimitError
        from terminal.domain.models import Symbol, Price, Quantity, OrderSide
        from terminal.market_data.models import NormalizedOrderBook, BookHealth, PriceLevel
        from scanner_geometry_cursor import (
            build_scanner_geometry_cursor_anchor, project_frozen_geometry_to_robot_1m,
        )
        from terminal.market_data.passive_box_replay import (
            recent_wedge_window, join_wedge_recent_prints, native_boundary_window_actionable,
        )
        record, snapshot, _, recent, window, now = self.recent_fixture()
        frames = deepcopy(snapshot["book_frames"])
        frames[-3][1]["data"]["b"] = [["101.5", "10"]]
        source = {**snapshot, "book_frames": frames}
        source_ms = 1_500_000

        for pattern, direction in (("Falling Wedge", "LONG"), ("Rising Wedge", "SHORT")):
            with self.subTest(pattern=pattern):
                long = direction == "LONG"
                # At the forming M1 index 105 (source M5 index 100),
                # the lines are 99/101 for LONG, 101/103 for SHORT.
                geometry = {
                    "current_index": 100,
                    "upper_line": {"slope": -2 if long else 1,
                                   "intercept": 303 if long else 2},
                    "lower_line": {"slope": -1 if long else 2,
                                   "intercept": 200 if long else -101},
                    "apex": {"index": 103, "price": 97 if long else 105,
                             "valid_intersection": True},
                    "pair_metrics": {"reference_price": "100" if long else "102",
                                     "start_width": "10"},
                    "touches": {
                        "lower_touch_points": [{"index": 99, "price": "99", "counted": True}],
                        "upper_touch_points": [{"index": 99, "price": "103", "counted": True}],
                    },
                }
                frozen = {
                    "pattern": pattern, "symbol": record.symbol.value,
                    "geometry": geometry, "scanner_source_timeframe": "5",
                    "scanner_source_candle_time_ms": source_ms, "robot_handoff_ready": True,
                    "robot_geometry": project_frozen_geometry_to_robot_1m(geometry, source_timeframe="5"),
                    "scanner_geometry_cursor": build_scanner_geometry_cursor_anchor(
                        geometry_index=100, source_candle_time_ms=source_ms, timeframe="1"),
                }
                record.signal_snapshot = frozen
                record.robot_state, _ = initialize_state({
                    "status": "APPROVED", "timeframe": "1", "signal_snapshot": frozen,
                })
                data, response = source, recent
                if not long:
                    def mirror(price):
                        return str(D("202") - D(price))
                    data = {**source, "book_frames": tuple(
                        (stamp, {**frame, "data": {**frame["data"],
                         "b": [[mirror(price), qty] for price, qty in frame["data"]["a"]],
                         "a": [[mirror(price), qty] for price, qty in frame["data"]["b"]]}})
                        for stamp, frame in frames
                    ), "tape": {**source["tape"], "prints": tuple(
                        replace(p, price=D(mirror(p.price)), side="Sell" if p.side == "Buy" else "Buy")
                        for p in source["tape"]["prints"]
                    )}}
                    response = deepcopy(recent)
                    for row in response["result"]["list"]:
                        row["side"] = "Sell" if row["side"] == "Buy" else "Buy"
                        row["price"] = mirror(row["price"])
                cursor = L200BookCursor(record.symbol.value, 1, record.updated_at_ms, epoch=1)
                self.assertTrue(cursor.advance(data["book_frames"], decision=now))
                self.assertEqual(wedge_flow_bounds(record, now),
                                 (D("99"), D("101")) if long else (D("101"), D("103")))
                self.assertEqual(recent_wedge_window(record, data, cursor, decision_ms=now), window)
                receipt = join_wedge_recent_prints(
                    record, data, cursor, response, window=window, decision_ms=now,
                )
                self.assertIsNotNone(receipt)
                self.assertEqual(receipt.absorption.direction, direction)
                self.assertEqual(receipt.pattern, pattern)

                from types import SimpleNamespace
                paper_account = record.trading_account_id
                paper_bounds = wedge_flow_bounds(record, now)
                try:
                    record.trading_account_id = SimpleNamespace(value="simulation:wedge-test")
                    self.assertIsNone(wedge_flow_bounds(record, now))
                    self.assertIsNone(wedge_flow_bounds(
                        record, now, account="simulation:other"))
                    self.assertEqual(wedge_flow_bounds(
                        record, now, account="simulation:wedge-test"), paper_bounds)
                    self.assertEqual(recent_wedge_window(
                        record, data, cursor, decision_ms=now,
                        account="simulation:wedge-test"), window)
                    simulated = join_wedge_recent_prints(
                        record, data, cursor, response,
                        window=window, decision_ms=now,
                        account="simulation:wedge-test")
                    self.assertEqual(simulated, receipt)

                    crossing = simulated.boundary_crossing
                    prints = data["tape"]["prints"]
                    stamp = crossing.book_event_at_ms
                    self.assertLess(stamp, window[1])
                    extra = replace(
                        prints[-2], trade_id="continuation",
                        timestamp_ms=stamp, received_at_ms=stamp,
                        sequence=prints[-1].sequence)
                    post = replace(prints[-1], sequence=extra.sequence + 1)
                    extended = (*prints[:-1], extra, post)
                    continued_data = {
                        **data, "tape": {**data["tape"], "prints": extended}}
                    continued_response = deepcopy(response)
                    continued_response["result"]["list"] = [
                        {"symbol": record.symbol.value, "execId": p.trade_id,
                         "time": str(p.timestamp_ms), "seq": str(p.sequence),
                         "side": p.side, "price": str(p.price),
                         "size": str(p.quantity)}
                        for p in extended
                    ]
                    continued = join_wedge_recent_prints(
                        record, continued_data, cursor, continued_response,
                        window=window, decision_ms=now,
                        account="simulation:wedge-test")
                    self.assertIsNotNone(continued)
                    self.assertIsNone(continued.boundary_crossing)
                    bounds = lambda at: wedge_flow_bounds(
                        record, at, account=record.trading_account_id.value)
                    self.assertTrue(native_boundary_window_actionable(
                        record, data, cursor, directions=(direction,), window=window,
                        decision_ms=now, bounds_at_ms=bounds))
                    self.assertFalse(native_boundary_window_actionable(
                        record, continued_data, cursor, directions=(direction,), window=window,
                        decision_ms=now, bounds_at_ms=bounds))
                    record.trading_account_id = paper_account
                    strict = join_wedge_recent_prints(
                        record, continued_data, cursor, continued_response,
                        window=window, decision_ms=now)
                    self.assertIsNotNone(strict)
                    self.assertIsNone(strict.boundary_crossing)
                    self.assertFalse(native_boundary_window_actionable(
                        record, continued_data, cursor, directions=(direction,), window=window,
                        decision_ms=now, bounds_at_ms=bounds))
                    record.trading_account_id = SimpleNamespace(
                        value="simulation:wedge-test")

                    reset_print = replace(extra, price=D("100") if long else D("102"))
                    reset_data = {
                        **continued_data, "tape": {
                            **continued_data["tape"],
                            "prints": (*prints[:-1], reset_print, post)}}
                    reset_response = deepcopy(continued_response)
                    reset_response["result"]["list"][-2]["price"] = str(reset_print.price)
                    reset = join_wedge_recent_prints(
                        record, reset_data, cursor, reset_response,
                        window=window, decision_ms=now,
                        account="simulation:wedge-test")
                    self.assertTrue(reset is None or reset.boundary_crossing is None)

                    self.assertIsNone(join_wedge_recent_prints(
                        record, data, cursor, response,
                        window=window, decision_ms=now,
                        account="simulation:other"))
                    for forbidden in ("live", "mirror", "simulation:"):
                        record.trading_account_id = SimpleNamespace(value=forbidden)
                        self.assertIsNone(wedge_flow_bounds(
                            record, now, account=forbidden))
                finally:
                    record.trading_account_id = paper_account
                self.assertIsNone(wedge_flow_bounds(
                    record, now, account="simulation:wedge-test"))

                self.assertIsNotNone(receipt.boundary_crossing)
                self.assertTrue(receipt.boundary_crossing.wave_accelerating)
                self.assertFalse(receipt.trading_authorized)
                self.assertIsNone(record.robot_state["breakout_index"])
                book = NormalizedOrderBook(
                    symbol=Symbol(record.symbol.value),
                    bids=(PriceLevel(Price(D("101.5") if long else D("100")), Quantity(D("10"))),),
                    asks=(PriceLevel(Price(D("102") if long else D("100.5")), Quantity(D("10"))),),
                    health=BookHealth.READY, received_at_ms=now, available_depth=1,
                )
                quote = build_wedge_impulse_limit_research(
                    record, receipt, book, tick_size=D("0.01"), now_ms=now)
                crossing = receipt.boundary_crossing
                continued = replace(
                    receipt, boundary_crossing=replace(
                        crossing, last_outside_print_at_ms=crossing.book_event_at_ms))
                with self.assertRaises(RobotEntryLimitError):
                    build_wedge_impulse_limit_research(
                        record, continued, book, tick_size=D("0.01"), now_ms=now)
                try:
                    record.trading_account_id = SimpleNamespace(value="simulation:wedge-test")
                    with self.assertRaises(RobotEntryLimitError):
                        build_wedge_impulse_limit_research(
                            record, continued, book, tick_size=D("0.01"), now_ms=now,
                            account="simulation:wedge-test")
                    accepted = build_wedge_impulse_limit_research(
                        record, receipt, book, tick_size=D("0.01"), now_ms=now,
                        account="simulation:wedge-test")
                    self.assertEqual(accepted.request.side, quote.request.side)
                    last_print = crossing.last_outside_print_at_ms
                    fresh_book = replace(
                        book, source_event_at_ms=last_print,
                        source_matching_engine_cts_ms=last_print)
                    self.assertEqual(
                        build_wedge_impulse_limit_research(
                            record, receipt, fresh_book, tick_size=D("0.01"),
                            now_ms=now, account="simulation:wedge-test").request.side,
                        quote.request.side)
                    for clock in ("source_event_at_ms", "source_matching_engine_cts_ms"):
                        with self.subTest(stale_clock=clock):
                            with self.assertRaises(RobotEntryLimitError):
                                build_wedge_impulse_limit_research(
                                    record, receipt,
                                    replace(fresh_book, **{clock: last_print - 1}),
                                    tick_size=D("0.01"), now_ms=now,
                                    account="simulation:wedge-test")

                    premature = replace(
                        continued, boundary_crossing=replace(
                            continued.boundary_crossing,
                            book_event_at_ms=crossing.outside_print_at_ms))
                    with self.assertRaises(RobotEntryLimitError):
                        build_wedge_impulse_limit_research(
                            record, premature, book, tick_size=D("0.01"), now_ms=now,
                            account="simulation:wedge-test")
                finally:
                    record.trading_account_id = paper_account
                self.assertEqual(quote.request.side, OrderSide.BUY if long else OrderSide.SELL)
                self.assertEqual(quote.quoted_price, D("102") if long else D("100"))
                self.assertEqual(quote.stop_price, D("100.47") if long else D("101.5"))
                self.assertEqual(quote.take_price, D("109") if long else D("93"))
                self.assertGreaterEqual(quote.planned_net_rr, D("2"))
                self.assertFalse(quote.trading_authorized)
                inside = replace(book, bids=(PriceLevel(Price(D("101")), Quantity(D("10"))),),
                                 asks=(PriceLevel(Price(D("102")), Quantity(D("10"))),))
                with self.assertRaises(RobotEntryLimitError):
                    build_wedge_impulse_limit_research(
                        record, receipt, inside, tick_size=D("0.01"), now_ms=now)
                with self.assertRaises(RobotEntryLimitError):
                    build_wedge_impulse_limit_research(
                        record, receipt, book, tick_size=D("0.01"), now_ms=window[1]+5001)
                self.assertIsNone(join_wedge_recent_prints(
                    record, {**data, "book_epoch": 2}, cursor, response,
                    window=window, decision_ms=now,
                ))
                self.assertIsNone(wedge_flow_bounds(record, source_ms + 15 * 60_000))
                record.robot_state["execution"] = {"limit_order_id": "already-owned"}
                self.assertIsNone(recent_wedge_window(record, data, cursor, decision_ms=now))
                record.robot_state.pop("execution")
                record.robot_state["direction"] = "SHORT" if long else "LONG"
                self.assertIsNone(recent_wedge_window(record, data, cursor, decision_ms=now))

    def test_triangle_recent_join_rejects_unproven_scope_or_source(self):
        from robot_state_machine import STATE_VERSION
        from terminal.market_data.passive_box_replay import join_triangle_recent_prints
        record, snapshot, cursor, recent, window, now = self.recent_fixture()
        record.signal_snapshot = {"pattern": "Triangle Compression",
                                  "symbol": record.symbol.value}
        record.robot_state = {"pattern": "Triangle Compression",
                              "phase": "WAITING_BREAKOUT", "direction": None,
                              "state_version": STATE_VERSION}

        def join(source=snapshot, decision=now):
            return join_triangle_recent_prints(
                record, source, cursor, recent, direction="LONG",
                window=window, decision_ms=decision,
            )

        self.assertIsNotNone(join())
        self.assertIsNone(join({**snapshot, "book_epoch": cursor.epoch + 1}))
        self.assertIsNone(join(decision=window[1] + 5001))
        record.robot_state["execution"] = {"limit_order_id": "already-owned"}
        self.assertIsNone(join())
        record.robot_state.pop("execution")
        record.robot_state.update(phase="WAITING_RETEST", direction="SHORT")
        self.assertIsNone(join())
        record.robot_state.update(phase="WAITING_BREAKOUT", direction=None)
        record.updated_at_ms += 1
        self.assertIsNone(join())

    def test_recent_join_rejects_mismatch_missing_bracket_future_stale_and_epoch(self):
        from copy import deepcopy
        record, snapshot, cursor, recent, window, now = self.recent_fixture()

        def join(source=snapshot, response=recent, decision=now):
            return join_box_recent_prints(record, source, cursor, response,
                                          window=window, decision_ms=decision)

        for index in (0, 1, -1):
            changed = deepcopy(recent)
            changed["result"]["list"].pop(index)
            self.assertIsNone(join(response=changed))
        changed = deepcopy(recent)
        changed["result"]["list"][1]["size"] = "999"
        self.assertIsNone(join(response=changed))
        changed = deepcopy(recent)
        changed["result"]["list"][-1]["time"] = str(now + 1)
        self.assertIsNone(join(response=changed))
        self.assertIsNone(join(decision=window[1] + 5001))
        self.assertIsNone(join(source={**snapshot, "book_epoch": 2}))
        self.assertIsNone(join(source={**snapshot, "tape": {
            **snapshot["tape"], "prints": snapshot["tape"]["prints"][1:],
        }}))


    def impulse_entry_fixture(self, direction="LONG"):
        from pathlib import Path
        import tempfile
        from terminal.domain.models import Price, Quantity, Symbol
        from terminal.market_data.models import BookHealth, NormalizedOrderBook, PriceLevel
        from terminal.persistence.sqlite_store import SQLiteStore
        from tests.test_box_plan_persistence import snapshot

        candidate, detached, cursor, recent, window, now = self.recent_fixture()
        receipt = join_box_recent_prints(candidate, detached, cursor, recent,
                                         window=window, decision_ms=now)
        self.assertIsNotNone(receipt)
        data = snapshot()
        if direction == "SHORT":
            data["identity"]["direction"] = direction
            data["anchors"] = {"a_price": "87.05501618122977", "b_price": "100"}
            data["fibonacci"] = {"f1": "100", "f1618": "108", "f2618": "120.94498381877023"}
            data["plan"].update(direction=direction, frozen_f1618="108",
                limit_prices=["106", "106.8", "107.6", "108.4"],
                stop_price="110.4", take_price="100.8")
            data["plan"]["full_position"]["average_entry"] = "107.2"
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteStore.open(Path(directory) / "paper.sqlite3")
            try:
                source, _ = store.save_box_plan_only(snapshot=data, created_at_ms=3001)
                record, _ = store.handoff_box_plan_to_robot(
                    source.candidate_id, symbol=source.symbol,
                    expected_snapshot_sha256=source.snapshot_sha256,
                    approved_at_ms=candidate.approved_at_ms,
                )
            finally:
                store.close()
        metric = replace(receipt.absorption.observation, direction=direction)
        receipt = replace(receipt, absorption=replace(
            receipt.absorption, candidate_id=record.candidate_id,
            state_revision=record.state_revision, snapshot_sha256=record.snapshot_sha256,
            observation=metric,
        ))
        if direction == "SHORT":
            receipt = replace(receipt, print_transition=replace(
                receipt.print_transition, buy_wave_accelerating=False,
                sell_wave_accelerating=True,
            ))
        def level(price):
            return PriceLevel(Price(D(price)), Quantity(D("10")))
        book = NormalizedOrderBook(
            Symbol("BTCUSDT"),
            (level("92.39" if direction == "LONG" else "107.6"),),
            (level("92.4" if direction == "LONG" else "107.61"),),
            BookHealth.READY, now, 1,
        )
        return record, source, receipt, book, now

    def test_owner_approved_single_impulse_quote_reuses_box_stop_and_take(self):
        from terminal.application.ikigai_box_first_grid import (
            build_box_impulse_limit_intent, build_box_first_grid_specs,
        )
        for direction in ("LONG", "SHORT"):
            with self.subTest(direction=direction):
                record, source, receipt, book, now = self.impulse_entry_fixture(direction)
                args = dict(quantity=D("2"), qty_step=D("0.1"),
                            maximum_allowed_loss_usdt=D("10"),
                            now_ms=now, max_book_age_ms=1000)
                intent = build_box_impulse_limit_intent(record, source, receipt, book, **args)
                self.assertIsNotNone(intent)
                self.assertEqual(intent.order.slot, 1)
                self.assertEqual(intent.order.quantity, D("2"))
                self.assertEqual(intent.order.price, D("92.4" if direction == "LONG" else "107.6"))
                self.assertEqual(intent.order.side.value, "Buy" if direction == "LONG" else "Sell")
                self.assertEqual(intent.take_price, D("99.2" if direction == "LONG" else "100.8"))
                self.assertGreaterEqual(intent.net_rr, D("2"))
                self.assertEqual(intent.reserved_loss, D("5.6"))
                self.assertNotIn(intent.order.order_id, {
                    slot.order_id for slot in build_box_first_grid_specs(source, created_at_ms=now)
                })
                self.assertEqual(intent, build_box_impulse_limit_intent(
                    record, source, receipt, book, **args))
                self.assertLessEqual(intent.expires_at_ms, now + 1000)

    def test_single_impulse_quote_rejects_stale_conflicting_or_unfunded_entry(self):
        from terminal.application.ikigai_box_first_grid import build_box_impulse_limit_intent
        from terminal.domain.models import Price
        from terminal.market_data.models import BookHealth
        record, source, receipt, book, now = self.impulse_entry_fixture()
        args = dict(quantity=D("2"), qty_step=D("0.1"),
                    maximum_allowed_loss_usdt=D("10"), now_ms=now, max_book_age_ms=1000)
        def plan(candidate=record, evidence=receipt, quote=book, **overrides):
            return build_box_impulse_limit_intent(
                candidate, source, evidence, quote, **(args | overrides),
            )
        self.assertIsNone(plan(quantity=D("2.1")))
        self.assertIsNone(plan(quantity=D("1.01")))
        self.assertIsNone(plan(maximum_allowed_loss_usdt=D("5")))
        self.assertIsNone(plan(maximum_allowed_loss_usdt=None))
        self.assertIsNone(plan(now_ms=receipt.end_ms + 5001))
        self.assertIsNone(plan(quote=replace(book, health=BookHealth.STALE)))
        self.assertIsNone(plan(quote=replace(book, received_at_ms=now - 1001)))
        self.assertIsNone(plan(quote=replace(book, asks=(
            replace(book.asks[0], price=Price(D("94.01"))),))))
        self.assertIsNone(plan(candidate=replace(record, state_revision=record.state_revision + 1)))
        self.assertIsNone(plan(candidate=replace(record, robot_state={
            **record.robot_state, "execution": {"entry_mode": "BOX_CATCHUP"},
        })))
        rejection = []
        self.assertIsNone(plan(quote=replace(book, health=BookHealth.STALE), rejection=rejection))
        self.assertEqual(rejection, ["INTENT_BOOK_UNREADY"])
        rejection.clear()
        self.assertIsNone(plan(quote=replace(book, asks=(
            replace(book.asks[0], price=Price(D("94.01"))),)), rejection=rejection))
        self.assertEqual(rejection, ["INTENT_PRICE_OUTSIDE_GRID"])
        rejection.clear()
        self.assertIsNotNone(plan(rejection=rejection))
        self.assertEqual(rejection, [])
        rejection.clear()
        self.assertIsNone(plan(evidence=replace(
            receipt, print_transition=replace(
                receipt.print_transition, buy_wave_accelerating=False,
            ),
        ), rejection=rejection))
        self.assertEqual(rejection, ["INTENT_RECEIPT_PROOF_ACCELERATION"])
        rejection.clear()
        self.assertIsNone(plan(evidence=replace(
            receipt, absorption=replace(
                receipt.absorption, observation=replace(
                    receipt.absorption.observation, adverse_quote_break=True,
                ),
            ),
        ), rejection=rejection))
        self.assertEqual(
            rejection, ["INTENT_RECEIPT_PROOF_ADVERSE_QUOTE_BREAK"],
        )

    def test_single_impulse_take_uses_terminal_actual_fill_not_grid_slice(self):
        from types import SimpleNamespace
        from terminal.application.ikigai_box_first_grid import build_box_impulse_limit_intent
        from terminal.application.ikigai_box_catchup import (
            build_box_exit_specs, build_box_impulse_exit_spec,
        )
        for direction in ("LONG", "SHORT"):
            with self.subTest(direction=direction):
                record, source, receipt, book, now = self.impulse_entry_fixture(direction)
                intent = build_box_impulse_limit_intent(
                    record, source, receipt, book, quantity=D("1.5"), qty_step=D("0.1"),
                    maximum_allowed_loss_usdt=D("10"), now_ms=now, max_book_age_ms=1000,
                )
                self.assertIsNotNone(intent)
                order = SimpleNamespace(
                    trading_account_id=source.trading_account_id, symbol=source.symbol,
                    order_id=intent.order.order_id, side=intent.order.side,
                    quantity=intent.order.quantity, filled_quantity=D("0.7"),
                    status="partially_filled",
                )
                proof = SimpleNamespace(
                    candidate_id=source.candidate_id, entry_by_slot=(D("0.7"), D(0), D(0), D(0)),
                    exit_by_slot=(D(0),) * 4, entry_quantity=D("0.7"),
                    exit_quantity=D(0), remaining_quantity=D("0.7"),
                )
                def plan():
                    return build_box_impulse_exit_spec(source, proof, order, created_at_ms=now)
                self.assertIsNone(plan())
                order.status = "cancelled"
                spec = plan()
                self.assertIsNotNone(spec)
                self.assertEqual(spec.quantity, D("0.7"))
                self.assertEqual(spec.price, intent.take_price)
                self.assertEqual(spec.side.value, "Sell" if direction == "LONG" else "Buy")
                legacy, = build_box_exit_specs(source, slots=(1,), created_at_ms=now)
                self.assertEqual(spec.order_id, legacy.order_id)
                self.assertNotEqual(spec.request_fingerprint, legacy.request_fingerprint)
                self.assertEqual(spec, plan())
                order.filled_quantity = D("0.6")
                with self.assertRaises(ValueError):
                    plan()
                order.filled_quantity = D("0.7")
                order.status = "filled"
                with self.assertRaises(ValueError):
                    plan()
                order.status = "cancelled"
                proof.exit_by_slot = (D("0.1"), D(0), D(0), D(0))
                proof.exit_quantity = D("0.1")
                proof.remaining_quantity = D("0.6")
                self.assertIsNone(plan())
                proof.entry_by_slot = (D("0.7"), D("0.1"), D(0), D(0))
                with self.assertRaises(ValueError):
                    plan()

    def atomic_impulse_fixture(self):
        from pathlib import Path
        import tempfile
        from types import SimpleNamespace
        from terminal.persistence.sqlite_store import SQLiteStore

        record, source, receipt, book, now = self.impulse_entry_fixture()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = SQLiteStore.open(Path(directory.name) / "paper.sqlite3")
        self.addCleanup(store.close)
        account = record.trading_account_id
        store.initialize_paper_account(account, D("5000"), updated_at_ms=1)
        runtime = store.initialize_robot_runtime_state(account, updated_at_ms=1)
        runtime = store.update_robot_runtime_state(
            account, mode="ROBOT_RUNNING", recovery_status="READY", reason=None,
            expected_version=runtime.version, updated_at_ms=2,
        )
        saved, _ = store.save_box_plan_only(snapshot=source.signal_snapshot, created_at_ms=3001)
        linked, _ = store.handoff_box_plan_to_robot(
            saved.candidate_id, symbol=saved.symbol,
            expected_snapshot_sha256=saved.snapshot_sha256,
            approved_at_ms=record.approved_at_ms,
        )
        self.assertEqual(linked, record)
        facts = SimpleNamespace(
            daily_gate={"enabled": True, "latched": False, "data_available": True,
                        "baseline_equity_usdt": "5000", "current_adjusted_equity_usdt": "5000",
                        "block_pct": "-1"},
            committed_worst_case_usdt=(),
        )
        args = dict(candidate_id=record.candidate_id, expected_revision=record.state_revision,
                    expected_ready_version=runtime.version, get_receipt=lambda _: receipt,
                    get_book=lambda _: book, coverage_ready=lambda _: True,
                    daily_marks=None, clock_ms=lambda: now, max_book_age_ms=1000,
                    instrument=SimpleNamespace(
                        tick_size=D("0.01"), quantity_step=D("0.1"),
                        min_order_quantity=D("0.1"), max_order_quantity=D("10"),
                        min_price=D("1"), max_price=D("1000"), min_notional_value=D("5")))
        return store, record, source, facts, args

    def test_atomic_impulse_entry_commits_one_identity_and_risk_together(self):
        from unittest.mock import patch
        from terminal.application.ikigai_box_first_grid import (
            BOX_IMPULSE_LIMIT_MODE, commit_box_impulse_entry,
        )
        store, record, source, facts, args = self.atomic_impulse_fixture()
        with patch("terminal.application.paper_account_risk.read_account_facts", return_value=facts) as risk:
            result = commit_box_impulse_entry(store, **args)
            self.assertIsNotNone(result)
            self.assertEqual(risk.call_count, 1)
            execution = result.robot_state["execution"]
            self.assertEqual(execution["entry_mode"], BOX_IMPULSE_LIMIT_MODE)
            intent = execution["box_impulse_intent"]
            owners = store.load_box_order_ownership(source.candidate_id)
            self.assertEqual(len(owners), 1)
            self.assertEqual((owners[0].role, owners[0].slot), ("ENTRY", 1))
            self.assertEqual(owners[0].order_id.value, intent["order_id"])
            order = store.get_paper_limit(intent["order_id"], record.trading_account_id)
            self.assertEqual(order.quantity, D("2"))
            self.assertEqual(order.price, D("92.4"))
            self.assertEqual(D(intent["reserved_loss"]), D("5.6"))
            self.assertEqual(store.prove_box_owned_position(source.candidate_id).entry_quantity, 0)
            self.assertIsNone(commit_box_impulse_entry(store, **args))
            self.assertEqual(len(store.load_active_paper_limits(
                record.trading_account_id, record.symbol)), 1)

    def test_atomic_impulse_entry_rejects_risk_and_rolls_back_order_on_failure(self):
        from unittest.mock import patch
        from terminal.application.ikigai_box_first_grid import commit_box_impulse_entry
        from terminal.persistence.sqlite_store import PersistenceError
        store, record, source, facts, args = self.atomic_impulse_fixture()
        with patch("terminal.application.paper_account_risk.read_account_facts", return_value=facts):
            rejection = []
            self.assertIsNone(commit_box_impulse_entry(
                store, **(args | {"coverage_ready": lambda _: False}), rejection=rejection))
            self.assertEqual(rejection, ["COMMIT_COVERAGE_UNREADY"])
            rejection.clear()
            self.assertIsNone(commit_box_impulse_entry(
                store, **(args | {"expected_ready_version": args["expected_ready_version"] + 1})))
            facts.committed_worst_case_usdt = (D("49"),)
            self.assertIsNone(commit_box_impulse_entry(store, **args))
            facts.committed_worst_case_usdt = ()
            self.assertIsNone(commit_box_impulse_entry(
                store, **(args | {"get_receipt": lambda _: None}), rejection=rejection))
            self.assertEqual(rejection, ["INTENT_RECEIPT_MISSING"])
            with patch.object(store, "save_robot_candidate_state",
                              side_effect=PersistenceError("injected final state failure")):
                with self.assertRaises(PersistenceError):
                    commit_box_impulse_entry(store, **args)
            self.assertEqual(store.get_robot_candidate(record.candidate_id), record)
            self.assertEqual(store.load_box_order_ownership(source.candidate_id), ())
            self.assertEqual(store.load_active_paper_limits(
                record.trading_account_id, record.symbol), ())
            # A new transaction can commit normally: no orphan order, no
            # committed baseline or half-written risk intent.
            self.assertIsNotNone(commit_box_impulse_entry(store, **args))

    def test_committed_impulse_never_revives_after_expiry_or_ready_epoch_change(self):
        from unittest.mock import patch
        from terminal.application.ikigai_box_first_grid import (
            commit_box_impulse_entry, box_impulse_entry_window_valid,
            box_impulse_event_price_valid,
        )
        from terminal.domain.models import Price
        store, record, source, facts, args = self.atomic_impulse_fixture()
        with patch("terminal.application.paper_account_risk.read_account_facts", return_value=facts):
            committed = commit_box_impulse_entry(store, **args)
        self.assertIsNotNone(committed)
        intent = committed.robot_state["execution"]["box_impulse_intent"]
        order = store.get_paper_limit(intent["order_id"], record.trading_account_id)
        now, expiry = intent["decision_ms"], intent["expires_at_ms"]
        epoch = intent["entry_admission_version"]
        def valid(candidate=committed, entry=order, **kwargs):
            return box_impulse_entry_window_valid(candidate, entry, **(
                dict(ready_version=epoch, event_ms=now, now_ms=now) | kwargs))
        self.assertTrue(valid())
        self.assertTrue(valid(event_ms=expiry, now_ms=expiry))
        self.assertFalse(valid(event_ms=now - 1))
        self.assertFalse(valid(now_ms=expiry + 1))
        self.assertFalse(valid(event_ms=expiry + 1, now_ms=expiry + 1))
        self.assertFalse(valid(event_ms=None))
        self.assertFalse(valid(entry=replace(order, quantity=D("3"))))
        refreshed = replace(committed, robot_state={
            **committed.robot_state,
            "execution": {**committed.robot_state["execution"],
                          "entry_admission_version": epoch + 1},
        })
        self.assertFalse(valid(candidate=refreshed, ready_version=epoch + 1))
        book = args["get_book"](record.symbol.value)
        self.assertTrue(box_impulse_event_price_valid(committed, book))
        self.assertFalse(box_impulse_event_price_valid(committed, replace(
            book, bids=(replace(book.bids[0], price=Price(D("91.59"))),),
            asks=(replace(book.asks[0], price=Price(D("91.6"))),),
        )))
        self.assertFalse(box_impulse_event_price_valid(committed, None))

    def test_source_callback_routes_only_enabled_box_to_serialized_owner(self):
        import threading
        from types import SimpleNamespace
        from unittest.mock import patch
        from terminal.application.robot_breakout_monitor import RobotBreakoutMonitor
        from terminal.domain.models import Category
        from terminal.runtime.paper_runtime import PaperRuntime

        store, record, source, facts, args = self.atomic_impulse_fixture()
        receipt = args["get_receipt"](record)
        book = args["get_book"](record.symbol.value)
        clock = args["clock_ms"]()
        epoch = args["expected_ready_version"]
        effects = []
        pin = [False]
        observer = SimpleNamespace(
            get_box_recent=lambda _: receipt,
            pin_box_recent_for_entry=lambda _: pin.__setitem__(0, True) or True,
            get_pinned_box_recent=lambda _: receipt if pin[0] else None,
            release_box_entry_pin=lambda: pin.__setitem__(0, False),
        )
        instrument = SimpleNamespace(**vars(args["instrument"]),
                                     symbol=record.symbol.value,
                                     category=Category.LINEAR, status="Trading")
        owner = SimpleNamespace(
            store=store, _box_impulse_paper_enabled=True,
            _box_impulse_observer=observer, _box_impulse_coverage_ready=lambda _: True,
            _shadow_protection_health=lambda: True, _instrument_provider=lambda _: instrument,
            _streamed_book=lambda _: book,
        )
        owner._robot_commit_box_impulse_entry = lambda *a, **kw: (
            effects.append("owner") or PaperRuntime._robot_commit_box_impulse_entry(owner, *a, **kw))
        off_owner = SimpleNamespace(
            store=SimpleNamespace(is_owned_by_current_thread=lambda: False),
            _box_impulse_paper_enabled=True, _robot_command_dispatcher=lambda _: None,
            _box_impulse_observer=observer, _box_impulse_coverage_ready=lambda _: True,
            _prepare_autopilot_daily_marks=lambda: ({}, 5000),
            _arm_robot_entry_coverage=lambda _: effects.append("arm") or True,
            _release_robot_entry_coverage=lambda _: effects.append("release"),
            _streamed_book=lambda _: book,
            _dispatch_robot_command=lambda call: call(owner),
        )
        off_owner._dispatch_box_impulse_entry_once = lambda *a: (
            PaperRuntime._dispatch_box_impulse_entry_once(off_owner, *a))
        step = lambda candidate, epoch: PaperRuntime._dispatch_box_impulse_entry(
            off_owner, candidate, epoch)
        monitor = SimpleNamespace(
            _box_impulse_paper_enabled=False, _account_id=record.trading_account_id,
            _started=True, _stop=threading.Event(), _tick_lock=threading.Lock(),
            _action_executor=SimpleNamespace(box_impulse_entry=step),
        )
        notify = lambda: RobotBreakoutMonitor.on_box_impulse_observation(monitor, record, epoch)
        with patch("terminal.application.paper_account_risk.read_account_facts", return_value=facts), patch(
                "terminal.runtime.paper_runtime.time.time", return_value=(clock + 0.1) / 1000):
            self.assertFalse(notify())
            self.assertEqual(effects, [])
            monitor._box_impulse_paper_enabled = True
            with monitor._tick_lock:
                self.assertFalse(notify())
            self.assertEqual(effects, [])
            for adverse, recovered, accelerating, reason in (
                (True, False, False, "DISPATCH_ADVERSE_QUOTE_BREAK"),
                (False, False, True, "DISPATCH_NO_REPEATED_RECOVERY"),
                (False, True, False, "DISPATCH_NO_DIRECTIONAL_ACCELERATION"),
            ):
                metric = SimpleNamespace(direction="LONG", adverse_quote_break=adverse,
                                         repeated_recovery_observed=recovered)
                bad = SimpleNamespace(absorption=SimpleNamespace(observation=metric),
                                      print_transition=SimpleNamespace(buy_wave_accelerating=accelerating))
                observer.get_box_recent = lambda _: bad
                with self.assertLogs("terminal.runtime.paper_runtime", level="INFO") as logs:
                    self.assertFalse(notify())
                self.assertEqual(logs.output, [
                    "INFO:terminal.runtime.paper_runtime:ROBOT_BOX_ENTRY_REJECT reason=" + reason,
                ])
                self.assertEqual(effects, [])
                self.assertFalse(pin[0])
            observer.get_box_recent = lambda _: receipt
            owner._box_impulse_paper_enabled = False
            with self.assertLogs("terminal.runtime.paper_runtime", level="INFO") as logs:
                self.assertFalse(notify())
            self.assertEqual(logs.output, [
                "INFO:terminal.runtime.paper_runtime:ROBOT_BOX_ENTRY_REJECT reason=OWNER_GATE_OR_PROTECTION",
            ])
            self.assertEqual(effects, ["arm", "owner", "release"])
            self.assertFalse(pin[0])
            self.assertEqual(store.load_box_order_ownership(source.candidate_id), ())
            effects.clear()
            owner._box_impulse_paper_enabled = True
            self.assertTrue(notify())
            self.assertEqual(effects, ["arm", "owner"])
            self.assertTrue(pin[0])
            self.assertEqual(len(store.load_box_order_ownership(source.candidate_id)), 1)
            committed = store.get_robot_candidate(record.candidate_id)
            self.assertEqual(committed.robot_state["execution"]["entry_mode"],
                             "BOX_IMPULSE_LIMIT_V1")
            self.assertFalse(RobotBreakoutMonitor.on_box_impulse_observation(
                monitor, committed, epoch))



if __name__ == "__main__":
    unittest.main()


def test_shared_decision_time_baseline_accumulation():
    from types import SimpleNamespace
    from terminal.market_data.sustained_absorption import append_causal_window_state

    early = SimpleNamespace(event_ms=990, available_at_ms=995)
    late = SimpleNamespace(event_ms=999, available_at_ms=1005)
    inside = SimpleNamespace(event_ms=1010, available_at_ms=1011)
    states = []
    for book in (early, late, inside):
        append_causal_window_state(states, book, 1000, 1020)
    assert states == [late, inside]


def test_shared_decision_time_baseline_boundaries():
    from types import SimpleNamespace
    from terminal.market_data.sustained_absorption import decision_time_baseline

    for event in (999, 1000, 1001):
        for available in (999, 1000, 1001, 1020, 1021):
            book = SimpleNamespace(event_ms=event, available_at_ms=available)
            assert decision_time_baseline(book, 1000, 1020) == (
                event < 1000 and available <= 1020)
