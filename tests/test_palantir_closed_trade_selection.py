"""Scope and provenance tests for the local Palantir closed-trade selector."""
import unittest

from terminal.diary.palantir_closed_trade_selection import (
    select_profitable_robot_replay_examples,
)


def report(rows):
    return {
        "account_id": "paper", "owner": "ROBOT",
        "source": "PAPER_EXECUTIONS_ATTRIBUTED",
        "pnl_basis": "REALIZED_PRICE_MINUS_EXECUTION_FEES",
        "source_revision": 9,
        "attribution_coverage": {"status": "PARTIAL"},
        "closed_episodes": rows,
    }


def row(episode_id, *, pattern="IKIGAI_BOX", pnl="2.5", cohort="ROBOT",
        verified=True, opened=100, closed=500):
    return {
        "trade_episode_id": episode_id, "symbol": "AXISUSDT",
        "cohort": cohort, "opened_at_ms": opened,
        "closed_at_ms": closed, "pnl_usdt": pnl,
        **({"verified_signal": {
            "status": "PROVEN", "pattern": pattern,
            "trade_episode_id": episode_id, "source_revision": 9,
        }} if verified else {}),
    }


class PalantirClosedTradeSelectionTests(unittest.TestCase):
    def test_selects_positive_proven_robot_episodes_by_net_profit(self):
        facts = report([
            row("box", pnl="3.0", opened=10, closed=900),
            row("wedge", pattern="Rising Wedge", pnl="4.0", opened=100, closed=500),
            row("fall", pattern="Falling Wedge", pnl="1.0"),
            row("loss", pnl="-0.1"),
            row("manual", pnl="99.0", cohort="MANUAL"),
            row("unknown", pnl="88.0", verified=False),
            row("other", pnl="100.0", pattern="L-shape"),
        ])
        result = select_profitable_robot_replay_examples(facts, limit=2)
        self.assertEqual([x["trade_episode_id"] for x in result["episodes"]],
                         ["wedge", "box"])
        self.assertTrue(result["truncated"])
        self.assertEqual(result["matches_in_report"], 3)
        self.assertEqual(result["episodes"][0]["exit_reason"], "UNKNOWN")
        self.assertFalse(result["market_history_proven"])
        self.assertEqual(result["attribution_coverage"], "PARTIAL")

    def test_fails_closed_for_wrong_source_and_account(self):
        base = report([row("good")])
        for changed in (
            {"account_id": "simulation:test"}, {"owner": "MANUAL"},
            {"source": "SIMULATED"}, {"source_revision": "9"},
            {"attribution_coverage": {}},
        ):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                select_profitable_robot_replay_examples({**base, **changed})
        for limit in (0, 26, True):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                select_profitable_robot_replay_examples(base, limit=limit)

    def test_no_inferred_take_or_unproven_duration(self):
        result = select_profitable_robot_replay_examples(report([
            row("zero", opened=100, closed=100),
            row("missing", pnl="NaN"),
            row("untested", pattern="Rising Wedge", verified=False),
            row("valid", pnl="0.001", opened=0, closed=200),
        ]))
        self.assertEqual([x["trade_episode_id"] for x in result["episodes"]], ["valid"])
        self.assertFalse(result["exit_reason_proven"])


if __name__ == "__main__":
    unittest.main()
