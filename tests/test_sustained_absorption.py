from dataclasses import replace
from decimal import Decimal as D
import unittest

from robot_entry_flow_evidence import TakerPrint
from terminal.market_data.passive_box_replay import (
    L200BookCursor, join_box_l200_certified_prints, observe_l200_window, replay_passive_box,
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


if __name__ == "__main__":
    unittest.main()
