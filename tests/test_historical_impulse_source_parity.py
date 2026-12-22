"""CR-HISTORICAL-IMPULSE-SOURCE-PARITY-001: modeled REST serves kline from
proven HistoryChunk candles (forming minute cut off by virtual clock), and
modeled REST facts are never certified as independent exchange evidence —
both the certified_snapshot path and the join_box_l200_certified_prints path.
The native L2 (recent-trade) entry is untouched.
"""
import unittest
from types import SimpleNamespace

from research.historical_market_replay import Candle
from research.simulator_v2.history import HistoryChunk
from research.simulator_v2.simulation_flow_driver import ModeledRecentREST
from terminal.market_data.impulse_producer import certified_snapshot
from terminal.market_data.passive_box_replay import join_box_l200_certified_prints


def _chunk(symbol="BTCUSDT", times=(0, 60_000, 120_000)):
    candles = tuple(
        Candle(start_ms=t, interval_ms=60_000, open="100", high="102",
               low="99", close="101", volume="5")
        for t in times
    )
    return HistoryChunk(symbol=symbol, start_ms=times[0],
                        end_ms=times[-1] + 60_000,
                        source_id="test-source", candles=candles,
                        sha256="a" * 64)


def _kline_params(start, end, limit=1):
    return {"category": "linear", "symbol": "BTCUSDT", "interval": "1",
            "start": start, "end": end, "limit": limit}


class ModeledRecentKlineTests(unittest.TestCase):
    def test_serves_closed_m1_from_history_chunk_with_provenance(self):
        rest = ModeledRecentREST("BTCUSDT", lambda: 3 * 60_000 + 30_000,
                                 history=(_chunk(),))
        response = rest.get("https://api.bybit.com/v5/market/kline",
                            params=_kline_params(0, 60_001))
        payload = response.json()
        self.assertEqual(payload["simulation_provenance"],
                         "MODELED_ARCHIVE_PREFIX_NOT_INDEPENDENT")
        self.assertEqual(payload["result"]["symbol"], "BTCUSDT")
        self.assertEqual(payload["result"]["list"],
                         [["60000", "100", "102", "99", "101", "5", "0"]])

    def test_forming_minute_cut_off_by_virtual_clock(self):
        rest = ModeledRecentREST("BTCUSDT", lambda: 2 * 60_000 + 30_000,
                                 history=(_chunk(),))
        response = rest.get("https://api.bybit.com/v5/market/kline",
                            params=_kline_params(120_000, 179_999))
        self.assertEqual(response.json()["result"]["list"], [])

    def test_foreign_symbol_still_unavailable(self):
        rest = ModeledRecentREST("BTCUSDT", lambda: 3 * 60_000,
                                 history=(_chunk(),))
        with self.assertRaisesRegex(RuntimeError, "HISTORICAL_ENDPOINT_UNAVAILABLE"):
            rest.get("https://api.bybit.com/v5/market/kline",
                     params=_kline_params(0, 60_001, ) | {"symbol": "ETHUSDT"})

    def test_recent_trade_endpoint_unchanged(self):
        rest = ModeledRecentREST("BTCUSDT", lambda: 60_000)
        self.assertTrue(rest.get(
            "https://api.bybit.com/v5/market/recent-trade",
            params={"category": "linear", "symbol": "BTCUSDT", "limit": 10},
        ).json()["simulation_provenance"], "MODELED_ARCHIVE_PREFIX_NOT_INDEPENDENT")


class ModeledFactsNotCertifiedTests(unittest.TestCase):
    def test_certified_snapshot_rejects_modeled_rest_facts(self):
        modeled = {"retCode": 0,
                   "simulation_provenance": "MODELED_ARCHIVE_PREFIX_NOT_INDEPENDENT"}
        self.assertIsNone(certified_snapshot(
            {"symbol": "BTCUSDT", "generation": 1, "invalid_frames": 0,
             "order_authority": False, "continuity": "UNPROVEN",
             "prints": ()},
            modeled, modeled, modeled,
            closed_at_ms=120_000, decision_ms=125_000, source_only=True,
        ))

    def test_join_box_l200_rejects_modeled_rest_facts(self):
        modeled = {"simulation_provenance": "MODELED_ARCHIVE_PREFIX_NOT_INDEPENDENT"}
        self.assertIsNone(join_box_l200_certified_prints(
            SimpleNamespace(), {"tape": {}, "book_frames": ()}, None,
            modeled, modeled, modeled,
            closed_at_ms=120_000, decision_ms=125_000,
        ))


if __name__ == "__main__":
    unittest.main()
