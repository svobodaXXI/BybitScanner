"""Scope and filtering tests for all PAPER closed trade patterns and outcomes."""
import unittest

from terminal.diary.palantir_closed_trade_selection import (
    select_paper_closed_trades, select_profitable_robot_replay_examples,
)


def report(rows, owner="ROBOT"):
    return {
        "account_id": "paper", "owner": owner,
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
    def setUp(self):
        self.facts = report([
            row("box", pnl="3.0", opened=10, closed=900),
            row("wedge", pattern="Rising Wedge", pnl="4.0", closed=800),
            row("fall", pattern="Falling Wedge", pnl="1.0", closed=700),
            row("loss", pattern="Triangle Compression", pnl="-0.1", closed=600),
            row("flat", pattern="L-shape", pnl="0", closed=550),
            row("unknown", pnl="88.0", verified=False, closed=400),
            row("manual", pnl="99.0", cohort="MANUAL"),
            row("joint", pnl="90.0", cohort="JOINT_MANAGEMENT"),
        ])

    def test_default_includes_all_patterns_losses_and_unknown(self):
        result = select_paper_closed_trades(self.facts)
        self.assertEqual([x["trade_episode_id"] for x in result["episodes"]],
                         ["box", "wedge", "fall", "loss", "flat", "unknown"])
        self.assertEqual([x["outcome"] for x in result["episodes"]],
                         ["PROFIT", "PROFIT", "PROFIT", "LOSS", "BREAKEVEN", "PROFIT"])
        self.assertEqual(result["episodes"][-1]["pattern"], "UNKNOWN")
        self.assertFalse(result["episodes"][-1]["pattern_proven"])
        self.assertEqual(result["attribution_coverage"], "PARTIAL")
        self.assertFalse(result["exit_reason_proven"])

    def test_filters_any_pattern_and_outcome_without_allowlist(self):
        wedge = select_paper_closed_trades(self.facts, pattern="Rising Wedge")
        self.assertEqual([x["trade_episode_id"] for x in wedge["episodes"]], ["wedge"])
        loss = select_paper_closed_trades(self.facts, outcome="LOSS")
        self.assertEqual([x["trade_episode_id"] for x in loss["episodes"]], ["loss"])
        legacy = select_profitable_robot_replay_examples(self.facts, limit=3)
        self.assertEqual(legacy["matches_in_report"], 4)
        self.assertEqual(len(legacy["episodes"]), 3)
        self.assertTrue(legacy["truncated"])

    def test_manual_scope_is_not_robot_scope(self):
        data = report([row("manual", cohort="MANUAL"), row("robot")], owner="MANUAL")
        result = select_paper_closed_trades(data)
        self.assertEqual([x["trade_episode_id"] for x in result["episodes"]], ["manual"])
        with self.assertRaises(ValueError):
            select_profitable_robot_replay_examples(data)

    def test_fails_closed_for_wrong_source_and_account(self):
        for changed in (
            {"account_id": "simulation:test"}, {"owner": "SIMULATION"},
            {"source": "SIMULATED"}, {"source_revision": "9"},
            {"attribution_coverage": {}},
        ):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                select_paper_closed_trades({**self.facts, **changed})
        for limit in (0, 26, True):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                select_paper_closed_trades(self.facts, limit=limit)
        for kwargs in ({"outcome": "WIN"}, {"pattern": ""}, {"pattern": 12}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                select_paper_closed_trades(self.facts, **kwargs)

    def test_no_inferred_take_or_invalid_economics(self):
        result = select_paper_closed_trades(report([
            row("zero_duration", opened=100, closed=100),
            row("missing", pnl="NaN"),
            row("valid", pnl="-0.001", opened=0, closed=200),
        ]))
        self.assertEqual([x["trade_episode_id"] for x in result["episodes"]],
                         ["valid", "zero_duration"])
        self.assertEqual(result["episodes"][0]["exit_reason"], "UNKNOWN")
        self.assertFalse(result["market_history_proven"])


if __name__ == "__main__":
    unittest.main()
