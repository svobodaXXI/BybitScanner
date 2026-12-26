"""The local Palantir reader must only consume the existing Finrez route."""
import json
import unittest

from tools.palantir_local_replay_examples import (
    _FINREZ_URL, _MANUAL_FINREZ_URL, _MAX_BYTES, find_local_paper_replay_examples,
)


class _Response:
    status = 200

    def __init__(self, value):
        self.payload = value

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size):
        assert size == _MAX_BYTES + 1
        return self.payload


class _Opener:
    def __init__(self, response):
        self.response = response
        self.requested = []

    def open(self, url, *, timeout):
        self.requested.append((url, timeout))
        return self.response


class PalantirLocalReplayExamplesTests(unittest.TestCase):
    def test_consumes_only_existing_localhost_finrez_and_proves_pattern(self):
        report = {
            "ok": True, "account_id": "paper", "owner": "ROBOT",
            "source": "PAPER_EXECUTIONS_ATTRIBUTED",
            "pnl_basis": "REALIZED_PRICE_MINUS_EXECUTION_FEES",
            "source_revision": 5,
            "attribution_coverage": {"status": "COMPLETE"},
            "closed_episodes": [{
                "trade_episode_id": "te_" + "a" * 24,
                "symbol": "AXISUSDT", "cohort": "ROBOT",
                "opened_at_ms": 1000, "closed_at_ms": 12000,
                "pnl_usdt": "1.25", "verified_signal": {
                    "trade_episode_id": "te_" + "a" * 24,
                    "source_revision": 5,
                    "pattern": "Falling Wedge", "status": "PROVEN",
                },
            }],
        }
        opener = _Opener(_Response(json.dumps(report).encode()))
        result = find_local_paper_replay_examples(opener=opener)
        self.assertEqual(opener.requested, [(_FINREZ_URL, 3)])
        self.assertEqual(result["episodes"][0]["net_pnl_usdt"], "1.25")
        self.assertEqual(result["episodes"][0]["holding_ms"], 11000)

    def test_filters_arbitrary_patterns_and_manual_reader(self):
        report = {
            "ok": True, "account_id": "paper", "owner": "MANUAL",
            "source": "PAPER_EXECUTIONS_ATTRIBUTED",
            "pnl_basis": "REALIZED_PRICE_MINUS_EXECUTION_FEES",
            "source_revision": 5,
            "attribution_coverage": {"status": "COMPLETE"},
            "closed_episodes": [{
                "trade_episode_id": "te_" + "b" * 24,
                "symbol": "BTCUSDT", "cohort": "MANUAL",
                "opened_at_ms": 1000, "closed_at_ms": 12000,
                "pnl_usdt": "-1.0",
            }],
        }
        opener = _Opener(_Response(json.dumps(report).encode()))
        result = find_local_paper_replay_examples(
            opener=opener, owner="MANUAL", outcome="LOSS", pattern="UNKNOWN")
        self.assertEqual(opener.requested, [(_MANUAL_FINREZ_URL, 3)])
        self.assertEqual(len(result["episodes"]), 1)
        self.assertEqual(result["episodes"][0]["outcome"], "LOSS")
        with self.assertRaises(ValueError):
            find_local_paper_replay_examples(opener=opener, owner="SIMULATION")

    def test_does_not_interpret_missing_data_as_no_trades(self):
        for body in (b"", b"{}", b'{"ok":false}', b'{"ok":true}'):
            with self.subTest(body=body), self.assertRaises(ValueError):
                find_local_paper_replay_examples(opener=_Opener(_Response(body)))
        with self.assertRaises(ValueError):
            find_local_paper_replay_examples(opener=_Opener(_Response(b"x" * (_MAX_BYTES + 1))))


if __name__ == "__main__":
    unittest.main()
