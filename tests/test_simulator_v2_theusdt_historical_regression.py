
import json
import os
import subprocess
import sys
import unittest
from decimal import Decimal
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "historical-data" / "THEUSDT"


@unittest.skipUnless(
    all((DATA / name).is_file() for name in (
        "THEUSDT2026-11-29.csv.gz",
        "2026-11-29_THEUSDT_ob200.data.zip",
        "THEUSDT_kline_1m_2026-11-27_2026-11-30.csv",
    )),
    "Pinned THEUSDT historical archives unavailable locally",
)
class TheusdtHistoricalBoxRegressionTests(unittest.TestCase):
    def test_execution_only_four_entries_stop_and_flat_account(self):
        completed = subprocess.run(
            [
                sys.executable,
                "-m",
                "research.simulator_v2.theusdt_box_historical_regression",
                "--execution-only",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=300,
        )

        self.assertEqual(
            completed.returncode, 0,
            (completed.stdout + "\n" + completed.stderr)[-6000:],
        )

        lines = completed.stdout.splitlines()
        self.assertIn("EXECUTION_ONLY_NOT_PAPER_AUTO_PARITY", lines)
        self.assertIn("PRE_L2_TRADES_EXCLUDED 14", lines)
        self.assertTrue(any(
            line.startswith("OFFICIAL_M1_SHA256 ")
            for line in lines
        ))

        reports = [
            json.loads(line) for line in lines
            if line.startswith("{") and '"virtual_fills"' in line
        ]
        self.assertEqual(len(reports), 1)
        report = reports[0]

        self.assertEqual(report["namespace"], "SIMULATION")
        self.assertEqual(
            report["contour"],
            "HISTORICAL_L2_BOX_CATCHUP_NATIVE_EXECUTION",
        )
        self.assertEqual(
            report["m1_source"], "BYBIT_OFFICIAL_LOCAL_CSV"
        )

        self.assertTrue(
            report["durable_catchup_plan"]["box_ownership_ready"]
        )
        self.assertEqual(
            report["durable_catchup_plan"]["entry_mode"],
            "BOX_CATCHUP",
        )
        self.assertEqual(len(report["virtual_fills"]), 5)
        self.assertEqual(
            [x["side"] for x in report["virtual_fills"]],
            ["SELL", "SELL", "SELL", "SELL", "BUY"],
        )

        receipts = report["venue_receipts"]
        self.assertEqual(
            [x["kind"] for x in receipts],
            ["FILLED"] * 4 + ["STOP_FILLED"],
        )
        self.assertEqual(len(report["trades"]), 1)
        self.assertEqual(report["trades"][0]["exit_reason"], "STOP")
        self.assertEqual(
            Decimal(report["trades"][0]["entry_quantity"]),
            Decimal("3024"),
        )

        self.assertEqual(
            Decimal(report["final"]["position_quantity"]),
            Decimal("0"),
        )
        self.assertEqual(
            Decimal(report["final"]["realized_net_pnl"]),
            Decimal("-1.492622570000000000000000017"),
        )
        self.assertEqual(
            report["stop_settlement"]["latency_ms"], 16
        )
        self.assertEqual(
            report["remaining_orders"],
            {
                "robot_limits": 0,
                "robot_markets": 0,
                "robot_stop": False,
                "pending": False,
                "active_protection": False,
                "l2_stop_pending": False,
            },
        )


@unittest.skipUnless(
    os.environ.get("BYBITSCANNER_RUN_THEUSDT_AUTO_AUDIT") == "1"
    and all((DATA / name).is_file() for name in (
        "THEUSDT_kline_1m_2026-11-27_2026-11-30.csv",
        "THEUSDT2026-11-29.csv.gz",
        "2026-11-29_THEUSDT_ob200.data.zip",
    )),
    "Explicit archive-backed PAPER_AUTO audit opt-in required",
)
class TheusdtHistoricalAutoAdmissionAuditTests(unittest.TestCase):
    def test_scanner_arrivals_do_not_force_entry_or_forge_protection(self):
        completed = subprocess.run(
            [sys.executable, "-m",
             "research.simulator_v2.theusdt_box_historical_regression",
             "--auto-admission-audit"],
            cwd=ROOT, capture_output=True, text=True, timeout=300,
        )
        self.assertEqual(
            completed.returncode, 0,
            (completed.stdout + "\\n" + completed.stderr)[-6000:],
        )
        lines = completed.stdout.splitlines()
        self.assertIn("AUTO_ADMISSION_AUDIT_ONLY_NO_TRADE_PARITY", lines)
        reports = [
            json.loads(line) for line in lines
            if line.startswith("{") and '"auto_outcomes"' in line
        ]
        self.assertEqual(len(reports), 1)
        report = reports[0]
        self.assertEqual(report["contour"],
                         "HISTORICAL_SCANNER_TO_PAPER_AUTO_ADMISSION_AUDIT")
        self.assertTrue(report["not_trade_parity"])
        self.assertEqual(report["closed_m1"], 1980)
        self.assertEqual(report["protection_evidence"], "UNAVAILABLE")
        self.assertEqual(report["market_preflight"], "UNAVAILABLE")
        self.assertNotIn("ALLOW", report["auto_outcomes"])
        self.assertTrue(report["l2_is_not_protection_health"])
        self.assertTrue(report["l2_delivered_to_native_exchange"])
        self.assertTrue(report["native_protection_quote_policy_connected"])
        self.assertFalse(report["native_protection_owner_connected"])
        self.assertEqual(report["native_protection_close_port"], "UNAVAILABLE")
        self.assertEqual(report["native_protection_quote_policy_l2_deliveries"],
                         report["l2_bounded_simulation_venue_deliveries"])
        self.assertGreater(report["native_protection_quote_policy_l2_deliveries"], 0)
        self.assertGreater(report["l2_archive_frames_validated"], 0)
        self.assertIsInstance(report["first_l2_ms"], int)
        self.assertEqual(
            sum(report["l2_arrival_status_counts"].values()),
            sum(report["auto_outcomes"].values()),
        )
        self.assertEqual(
            report["l2_arrival_status_counts"],
            {"BEFORE_ARCHIVE_L2": 4, "L2_FRESH": 1},
        )
        self.assertEqual(
            len(report["l2_arrival_evidence"]),
            sum(report["auto_outcomes"].values()),
        )
        self.assertTrue(all(
            item["l2_age_ms"] is None or item["l2_age_ms"] >= 0
            for item in report["l2_arrival_evidence"]
        ))
        self.assertEqual(
            sum(report["auto_reason_codes"].values()),
            sum(report["auto_outcomes"].values()),
        )
        self.assertTrue(report["auto_reason_codes"])
        self.assertEqual(report["fills"], 0)
        self.assertEqual(report["venue_events"], 0)


class TheusdtPaperAutoParityGateTests(unittest.TestCase):
    def test_fixed_admission_replay_refuses_strategy_parity_by_default(self):
        completed = subprocess.run(
            [sys.executable, "-m",
             "research.simulator_v2.theusdt_box_historical_regression"],
            cwd=ROOT, capture_output=True, text=True, timeout=15,
        )
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn(
            "HISTORICAL_PAPER_AUTO_PARITY_UNPROVEN",
            completed.stdout + completed.stderr,
        )
        self.assertNotIn("EXECUTION_ONLY_NOT_PAPER_AUTO_PARITY",
                         completed.stdout + completed.stderr)


if __name__ == "__main__":
    unittest.main()
