"""Opt-in synthetic PAPER ingress contention probe, never a runtime launcher.

Run from repository root:
    python -m tools.benchmark_robot_reconcile_ingress

Uses the existing reconcile ownership regression fixture and temporary SQLite
stores. The flood submits no-op tasks through the real bounded ingress; it
measures owner contention, NOT actual market-data throughput or trading PnL.
No timing-based assertions or changes to production queue/portfolio limits.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from terminal.domain.models import TradingAccountId
from terminal.runtime.paper_http_server import (
    ProtectionIngressOverflow,
    RobotProtectionCoverageManager,
    SerializedPaperRuntime,
)
from tests import test_robot_reconcile_active_state_reuse as fixture


class _RecoverySession:
    def get(self, url, *, params, timeout):
        now = int(time.time() * 1000)
        data = {"retCode": 0, "result": {
            "s": params["symbol"], "b": [["64249.5", "10"]],
            "a": [["64250.5", "10"]], "ts": now, "cts": now - 1,
            "u": 10680001, "seq": 177600000001,
        }}
        return SimpleNamespace(
            raise_for_status=lambda: None, json=lambda: data,
        )


def _run(mode, symbols, events, interval_s):
    # CAP_RO is altered only in this test process to construct the workload.
    with tempfile.TemporaryDirectory() as temp, patch.object(
        fixture, "SYMBOLS", symbols
    ), patch("terminal.application.robot_portfolio.CAP_RO", 500):
        owner = SerializedPaperRuntime(
            lambda: fixture._build(Path(temp) / "paper.sqlite3")
        )
        manager = None
        try:
            owner.warm_robot_closed_candles()
            entered = threading.Event()
            timings = []
            processed = 0

            if mode == "recovery":
                initial = owner.call(lambda r: r.robot_reconcile(), timeout=120)
                if not initial.success or initial.recovery_status != "PAUSED":
                    raise RuntimeError(f"Fixture preparation failed: {initial}")
                manager = RobotProtectionCoverageManager(
                    SimpleNamespace(discard=lambda _: None), owner,
                    recovery_session=_RecoverySession(),
                )
                symbol = symbols[0]
                manager._covered[symbol] = SimpleNamespace(
                    reconnect_count=1,
                    remove_update_listener=lambda _: None,
                    remove_disconnect_listener=lambda _: None,
                )
                manager._roles[symbol] = "EXPOSURE"
                manager._mark_unhealthy(symbol, "ingress_overflow")
                fence = owner.call(
                    lambda r: r.robot_protection_continuity_loss()
                )
                if fence != (symbol, "ingress_overflow"):
                    raise RuntimeError(f"Durable fence not established: {fence}")

            def instrument(r):
                original = r.robot_reconcile

                def measured():
                    started = time.perf_counter()
                    entered.set()
                    try:
                        return original()
                    finally:
                        timings.append(
                            round((time.perf_counter() - started) * 1000, 3)
                        )

                r.robot_reconcile = measured

            owner.call(instrument)

            def count_event(_runtime):
                nonlocal processed
                processed += 1

            def flood():
                dropped = 0
                started = time.perf_counter()
                for index in range(events):
                    try:
                        owner.enqueue(
                            count_event, symbol=symbols[index % len(symbols)],
                            coverage_role="EXPOSURE",
                        )
                    except ProtectionIngressOverflow:
                        dropped += 1
                    time.sleep(interval_s)
                return dropped, time.perf_counter() - started

            outcome = None
            if mode == "control":
                overflowed, flood_s = flood()
            else:
                def run_reconcile():
                    return owner.call(lambda r: r.robot_reconcile(), timeout=120)

                def run_recovery():
                    return manager._recover_unhealthy_symbol(
                        symbol, "ingress_overflow"
                    )

                with ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(
                        run_reconcile if mode == "reconcile" else run_recovery
                    )
                    overflowed, flood_s = (
                        flood() if entered.wait(10) else (None, None)
                    )
                    outcome = future.result(timeout=120)

            owner.call(lambda r: None, timeout=120)
            state = owner.call(
                lambda r: r.store.get_robot_runtime_state(TradingAccountId("paper"))
            )
            metrics = owner.protection_ingress_metrics()
            if overflowed is not None and processed + overflowed != events:
                raise RuntimeError("Not all admitted probe tasks were drained")
            return {
                "mode": mode, "symbols": len(symbols), "events": events,
                "reconcile_ms": timings, "overflowed": overflowed,
                "processed": processed, "flood_s": flood_s,
                "success": getattr(outcome, "success", outcome),
                "recovery_status": state.recovery_status, "reason": state.reason,
                "high_watermark": metrics["high_watermark"],
                "pending_after": metrics["current_pending"],
                "max_queue_latency_ms": metrics["max_queue_latency_ms"],
                "slowest_task_ms": metrics.get("slowest_task_ms"),
            }
        finally:
            if manager is not None:
                manager.close()
            owner.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbols", type=int, default=120)
    parser.add_argument("--events", type=int, default=3000)
    parser.add_argument("--interval-ms", type=float, default=0.5)
    parser.add_argument("--mode", choices=("all", "control", "reconcile", "recovery"),
                        default="all")
    args = parser.parse_args()
    if not 1 <= args.symbols <= 120 or args.events < 1 or args.interval_ms < 0:
        parser.error("require 1..120 symbols, positive events and nonnegative interval")
    symbols = [f"L{i:03d}USDT" for i in range(args.symbols)]
    modes = ("control", "reconcile", "recovery") if args.mode == "all" else (args.mode,)
    for mode in modes:
        result = _run(mode, symbols, args.events, args.interval_ms / 1000)
        print(json.dumps(result, default=str), flush=True)


if __name__ == "__main__":
    main()
