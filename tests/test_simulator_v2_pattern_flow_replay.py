"""Pinned pattern flow reuses production predicates without forging live receipts."""
from decimal import Decimal as D
import hashlib
from tempfile import TemporaryDirectory
import unittest

from research.simulator_v2.pattern_flow_replay import replay_pinned_pattern_flow
from tests.test_simulator_v2_trade_archive import write_archive


class HistoricalPatternFlowReplayTests(unittest.TestCase):
    def replay(self, rows, *, direction="SHORT"):
        with TemporaryDirectory() as directory:
            path = write_archive(
                directory, rows, filename="WUSDT1970-01-01.csv.gz",
            )
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            return replay_pinned_pattern_flow(
                trade_path=path, trade_sha256=digest,
                candidate_id="f0e284a5b28624787f7586c6",
                state_revision=1, symbol="WUSDT", direction=direction,
                start_ms=120_000, decision_ms=240_000,
            )

    @staticmethod
    def rows():
        return [
            {"timestamp": "120.100", "symbol": "WUSDT", "side": "Buy",
             "size": "10", "price": "100", "trdMatchID": "a"},
            {"timestamp": "179.900", "symbol": "WUSDT", "side": "Sell",
             "size": "1", "price": "101", "trdMatchID": "b"},
            {"timestamp": "180.100", "symbol": "WUSDT", "side": "Buy",
             "size": "1", "price": "101", "trdMatchID": "c"},
            {"timestamp": "239.900", "symbol": "WUSDT", "side": "Sell",
             "size": "20", "price": "99", "trdMatchID": "d"},
        ]

    def test_exact_short_wave_is_bound_but_never_live_authorized(self):
        result = self.replay(self.rows())
        self.assertEqual(result.status, "ARCHIVE_DIRECTION_CONFIRMED")
        self.assertTrue(result.transition.sell_wave_accelerating)
        self.assertEqual(result.first_prints, 2)
        self.assertEqual(result.second_prints, 2)
        self.assertFalse(result.live_receipt_proven)
        self.assertFalse(result.transport_generation_proven)
        self.assertFalse(result.trading_authorized)

    def test_missing_window_and_intramillisecond_order_stay_unknown(self):
        missing = self.replay(self.rows()[2:])
        self.assertEqual(missing.status, "ARCHIVE_FLOW_UNKNOWN")
        self.assertIsNone(missing.transition)

        tied = self.rows()
        tied[-1] = dict(tied[-1], timestamp="180.100", trdMatchID="d")
        tied.append(
            {"timestamp": "180.100", "symbol": "WUSDT", "side": "Sell",
             "size": "20", "price": "102", "trdMatchID": "e"}
        )
        ambiguous = self.replay(tied)
        self.assertEqual(ambiguous.status, "ARCHIVE_PRINT_ORDER_UNKNOWN")
        self.assertIsNone(ambiguous.transition)


if __name__ == "__main__":
    unittest.main()
