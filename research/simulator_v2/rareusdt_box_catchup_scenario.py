"""Offline RAREUSDT autonomous BOX_CATCHUP replay; no PAPER or exchange authority.

One pinned production SHORT M5 Ikigai Box (A 2026-11-23T02:50Z / 0.012848,
B 03:20Z / 0.013186, owner decision 04:20Z, admission 04:29Z) is reproduced
through the common production contour: original 5m detector -> pinned
historical Admission -> native RobotBreakoutMonitor BOX_CATCHUP MARKET/LIMIT
classification -> shared VirtualExchange receipts -> adaptive protection and
STOP/TAKE. All fills, costs and PnL stay in the isolated SIMULATION account.
"""
import argparse
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
import json

from research.simulator_v2.box_backtest import (
    HistoricalBoxAdmission, run_cached_box_trade_range,
)
from research.simulator_v2 import robot_sandbox
from research.simulator_v2.trade_range import import_local_trade_range
from research.simulator_v2.ikigai_observer import IkigaiScannerConfig
from research.simulator_v2.ikigai_plan_preview import BoxSimulationRiskTerms

SYMBOL = "RAREUSDT"
DAY = date(2026, 11, 23)
TRADE_SHA = "cd06302720fb43032d87d363e6076c283af4103eb8729f672b2b9ae35c7e8f46"
BOOK_SHA = "48a9ae4fbe6de7b92002cf32084508973c4f770468020630e5637981f00d0629"
DAY_START_MS = 1795392000000          # 2026-11-23T00:00:00Z
LATEST_CLOSED_BOUNDARY_MS = 1795478400000  # 2026-11-24T00:00:00Z
END = LATEST_CLOSED_BOUNDARY_MS
A_MS = 1795402200000
B_MS = 1795404000000
DECISION_MS = 1795407600000
APPROVED_MS = 1795408126247
ADMISSION_M1_MS = 1795408140000
FORMATION_ID = f"5m:SHORT:{A_MS}:{B_MS}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive_dir", type=Path)
    args = parser.parse_args()
    root = args.archive_dir
    with TemporaryDirectory(prefix="rareusdt-box-catchup-") as directory:
        cache = Path(directory)
        proofs = import_local_trade_range(
            archive_dir=root, cache_dir=cache, symbol=SYMBOL,
            start_day=DAY, days=1,
            latest_closed_boundary_ms=LATEST_CLOSED_BOUNDARY_MS,
        )
        if len(proofs) != 1 or proofs[0].raw_archive_sha256 != TRADE_SHA:
            raise ValueError("unexpected trade archive identity")
        catchup_evidence = {}
        original_admit = robot_sandbox.ConnectedSimulationRobot.admit

        def admit_and_record(robot, observation, **kwargs):
            preview = original_admit(robot, observation, **kwargs)
            admitted = next(
                item for item in robot._store.load_robot_candidates(robot.account_id)
                if item.status == "APPROVED"
            )
            execution = (admitted.robot_state or {}).get("execution", {})
            catchup_evidence.update({
                "candidate_id": admitted.candidate_id,
                "limit_prices": [str(p) for p in preview.plan.limit_prices],
                "limit_quantities": [str(q) for q in preview.plan.limit_quantities],
                "take_price": str(preview.plan.take_price),
                "entry_mode": execution.get("entry_mode"),
                "box_catchup": execution.get("box_catchup"),
                "market_order_ids": execution.get("market_order_ids"),
                "box_first_fill_protection": execution.get("box_first_fill_protection"),
            })
            return preview

        robot_sandbox.ConnectedSimulationRobot.admit = admit_and_record
        try:
            result = run_cached_box_trade_range(
                cache_dir=cache, symbol=SYMBOL, proofs=proofs,
                latest_closed_boundary_ms=LATEST_CLOSED_BOUNDARY_MS,
                simulation_run_id="rareusdt-box-catchup", initial_balance=D("1000"),
                start_ms=DAY_START_MS, end_inclusive_ms=END - 60000,
                scanner_config=IkigaiScannerConfig(timeframes=("5m",)),
                terms=BoxSimulationRiskTerms(
                    D("0.000001"), D("18692"), D("1"), D("1"),
                    D("1000"), D("300"), D("0.0006"), D("0.0006"),
                    D("0"), D("0")),
                capture_replay=True,
                historical_admissions=(HistoricalBoxAdmission(
                    formation_id=FORMATION_ID,
                    decision_time_ms=DECISION_MS,
                    approved_at_ms=APPROVED_MS,
                    admission_m1_ms=ADMISSION_M1_MS,
                ),),
            )
        finally:
            robot_sandbox.ConnectedSimulationRobot.admit = original_admit
        if result.admitted_box_candidates != 1:
            raise RuntimeError("pinned historical admission was not reproduced")
        print(json.dumps({
            "namespace": "SIMULATION",
            "source_candidate_id": (
                result.campaign_reports[0]["source_candidate_id"]
                if result.campaign_reports else None
            ),
            "catchup_evidence": catchup_evidence,
            "result": result.to_payload(),
        }, default=str, sort_keys=True))


if __name__ == "__main__":
    main()
