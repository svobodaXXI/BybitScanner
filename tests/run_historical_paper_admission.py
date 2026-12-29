
from pathlib import Path
from tempfile import TemporaryDirectory
from decimal import Decimal as D
from dataclasses import replace, asdict
from time import perf_counter
from contextlib import redirect_stdout, nullcontext
import os
import requests
from research.simulator_v2.causal_ingress import CausalIngress
from research.simulator_v2.simulation_flow_hub import SimulationFlowHub
from research.simulator_v2.simulation_flow_driver import UnavailableHistoricalREST

from tests.historical_axis_source import (
    recover_axis_source, transfer_axis_snapshot, ExactSourceCloseEvidence,
)
from research.simulator_v2.robot_sandbox import ConnectedSimulationRobot
from research.simulator_v2.ikigai_plan_preview import BoxSimulationRiskTerms
from terminal.market_data.instrument_registry import InstrumentRegistry


def main(*, box=False):
    if os.environ.get("BYBITSCANNER_STOP_REENTRY_AUTO", "").strip() == "1":
        raise RuntimeError("Historical first-entry parity requires STOP retry opt-in OFF")

    # The offline option guard must run before importing the PAPER server
    # and its transport dependencies. The authorized replay still uses them.
    from tests.historical_paper_flow import (
        create_historical_paper_observer, bind_historical_paper_flow,
        historical_box_modeled_join,
    )
    from tests.historical_paper_admission import (
        historical_arrival_context, historical_runtime_clock,
        bind_historical_admission_health,
    )
    from tests.runtime_replay import (
        _make_runtime, _ReplayHub, _OfflineRecoverySession,
        _HistoricalBookProvider,
    )
    from terminal.runtime.paper_http_server import (
        SerializedPaperRuntime, RobotProtectionCoverageManager,
    )
    archive_root = Path(r"C:\BybitScanner-P0-Replay\historical-data")
    if box:
        from tests.historical_box_source import (
            SYMBOL, BOOK_SHA, TRADE_SHA, REPLAY_END, recover_box_source,
            stage_box_source, transfer_box_plan, iter_box_market_events,
        )
        source_kind = "BOX_PLAN"
        recover_source, iter_market_events = recover_box_source, iter_box_market_events
    else:
        from research.simulator_v2.axis_falling_wedge_replay import (
            SYMBOL, BOOK_SHA, TRADE_SHA, REPLAY_END, iter_axis_market_events,
        )
        source_kind = "SCANNER"
        recover_source, iter_market_events = recover_axis_source, iter_axis_market_events

    registry = InstrumentRegistry(requests.Session())
    registry.refresh()
    instrument = registry.get(SYMBOL)
    assert instrument is not None
    print("INSTRUMENT_IDENTITY", asdict(instrument), flush=True)

    terms = replace(
        BoxSimulationRiskTerms(
            D("0.000001") if box else D("0.0001"),
            D("18692") if box else D("996"), D("1"), D("1"),
            D("1000") if box else D("300"), D("300") if box else D("30"),
            D("0.0006"), D("0.0006"),
            D("0"), D("0"),
        ),
        tick_size=instrument.tick_size,
        quantity_step=instrument.quantity_step,
        minimum_quantity=instrument.min_order_quantity,
    )

    with TemporaryDirectory(prefix="historical-paper-") as temp:
        root = Path(temp)
        db = root / "paper.sqlite3"
        (root / "historical-scanner-candidates").mkdir()

        with open(os.devnull, "w") as quiet, redirect_stdout(quiet):
            session, observation, chunks = recover_source(
                archive_root, root / "cache",
            )

        with ConnectedSimulationRobot(
            session, tick_size=instrument.tick_size,
            terms=terms, instrument=instrument,
        ) as robot:
            robot.arm_historical_paper_auto()
            if box:
                source = stage_box_source(robot, observation)
                candidate_id, digest = source.candidate_id, source.snapshot_sha256
            else:
                candidate_id, digest = transfer_axis_snapshot(robot, observation, root)
                assert digest == (
                    "fca854f589c5b3df7daae85444f8d279"
                    "cc54e07c8acdbe810e192bf1dafb8b3f"
                )
            source_ref = candidate_id
            print("FROZEN_SOURCE", SYMBOL, candidate_id, digest,
                  observation.available_at_ms, flush=True)

            clock = lambda: session.virtual_time_ms
            evidence = ExactSourceCloseEvidence(
                session, observation, digest, clock,
                scanner=session.ikigai_scanner if box else session.wedge_scanner,
            )

            from terminal.application.paper_daily_equity import msk_day_start_ms

            admission_ms = clock()
            _, day_start_ms = msk_day_start_ms(admission_ms)
            runtime_now = [day_start_ms - 1]

            from terminal.application.robot_breakout_monitor import (
                DEFAULT_LATE_MARKET_MAX_BOOK_AGE_MS,
            )

            ingress = CausalIngress(SYMBOL)
            book_provider = _HistoricalBookProvider(
                ingress,
                max_age_ms=DEFAULT_LATE_MARKET_MAX_BOOK_AGE_MS,
            )

            with historical_runtime_clock(lambda: runtime_now[0]):
                owner = SerializedPaperRuntime(
                    lambda: _make_runtime(
                        db, instrument=instrument,
                        book_provider=book_provider,
                        box_impulse_paper_enabled=box,
                    )
                )
                coverage = None
                observer = None
                try:
                    hub = _ReplayHub()
                    coverage = RobotProtectionCoverageManager(
                        hub, owner, resync_interval_s=3600,
                        recovery_session=_OfflineRecoverySession(),
                    )
                    health = bind_historical_admission_health(
                        owner, coverage,
                    )

                    owner.call(lambda rt: rt.bind_robot_entry_coverage(
                        coverage.arm_entry_coverage,
                        coverage.release_entry_coverage,
                        box_impulse_ready=coverage.box_impulse_coverage_ready,
                    ))
                    flow_hub = SimulationFlowHub(ingress)
                    from research.simulator_v2.simulation_flow_driver import ModeledRecentREST
                    historical_rest = ModeledRecentREST(
                        ingress.symbol, ingress.clock_ms,
                    )
                    observer = create_historical_paper_observer(
                        flow_hub, db, historical_rest,
                        lambda: runtime_now[0], box_capture=box,
                    )
                    bind_historical_paper_flow(owner, observer)
                    def configure(rt):
                        assert rt.store.path.resolve() == db.resolve()
                        assert rt.store.is_owned_by_current_thread()
                        account = rt.store.get_paper_account(rt._paper_account_id)
                        assert account.initial_deposit_usdt == account.equity_usdt == D("5000")
                        rt.robot_catchup_evidence = evidence
                        started = rt.robot_start()
                        assert started.recovery_status == "READY"
                        assert started.updated_at_ms == clock()
                        assert rt.robot_admission_ready()
                        rt.set_autopilot_mode(
                            "PAPER_AUTO", confirm_paper_auto=True,
                        )
                        return started.updated_at_ms

                    runtime_now[0] = admission_ms
                    if box:
                        owner.call(lambda rt: transfer_box_plan(
                            rt, source, database_path=db, source_close_ms=admission_ms))
                    print("CAUSAL_READY", owner.call(configure), flush=True)
                    print("REPLAY_CONFIGURATION", {
                        "initial_balance": "5000", "end_exclusive_ms": REPLAY_END,
                        "stop_reentry_auto": False,
                    }, flush=True)

                    with historical_arrival_context(
                        root=root, database_path=db, clock_ms=clock,
                    ):
                        target = owner.call(
                            lambda rt: rt.autopilot_evidence_target(
                                source_kind, source_ref,
                            )
                        )
                        assert target is not None
                        print("SOURCE_RESOLVED", target[0])
                        print("PROTECTION_HEALTH", health())

                        from terminal.runtime import paper_runtime

                        runtime = owner.call(lambda rt: rt)
                        prepared = paper_runtime.prepare_arrival_portfolio(
                            db, runtime._paper_account_id,
                            source=source_kind, candidate_ref=source_ref,
                        )
                        assert prepared is not None
                        try:
                            marks = runtime._prepare_autopilot_daily_marks()
                            decision = owner.call(
                                lambda rt: rt.observe_autopilot_candidate(
                                    source_kind, source_ref,
                                    handover=True,
                                    daily_marks=marks,
                                    prepared_arrival=prepared,
                                )
                            )
                        finally:
                            prepared.close()
                        assert decision is not None, "Admission not evaluated"
                        if box and decision.result.outcome != "ALLOW":
                            print("BOX_ADMISSION_REFUSED", decision.result, flush=True)
                            return
                        assert decision.result.outcome == "ALLOW", decision.result
                        assert decision.candidate_created, "Candidate not created"
                        candidate_id = decision.candidate.candidate_id
                        attempt, reserved_risk = owner.call(lambda rt: (
                            rt.store.get_robot_reentry_attempt_index(rt._paper_account_id, candidate_id),
                            rt.store.get_robot_reentry_attempt_risk(rt._paper_account_id, candidate_id),
                        ))
                        if box:
                            # BOX with STOP retry OFF does not create a campaign
                            # reservation at arrival. Its atomic entry owns the
                            # normal account and frozen-plan risk checks.
                            assert attempt is None and reserved_risk is None
                            assert decision.candidate.status == "APPROVED"
                            assert decision.candidate.robot_state["phase"] == "BOX_ENTRY_READY"
                            assert decision.candidate.signal_snapshot["source_box_candidate_id"] == source_ref
                            print("BOX_FIRST_ATTEMPT_NO_RETRY_RESERVATION", candidate_id, flush=True)
                        else:
                            assert attempt == 1 and reserved_risk is not None and reserved_risk > 0
                            print("FIRST_ATTEMPT_RESERVED", attempt, reserved_risk, flush=True)

                        monitor = owner.call(
                            lambda rt: rt._robot_breakout_monitor
                        )
                        from unittest.mock import patch
                        with patch.object(monitor, "_run", return_value=None):
                            pass
                        assert not monitor._started
                        assert not monitor._stop.is_set()
                        monitor._thread._target = lambda: None
                        monitor.start()
                        assert monitor._started
                        try:
                            advanced = monitor.tick()
                        finally:
                            monitor._close_local_store()
                        print("HISTORICAL_MONITOR_TICK", advanced)

                        from terminal.market_data.pattern_flow_observer import read_active_pattern_candidates
                        from robot_state_machine import wedge_flow_bounds
                        for record in read_active_pattern_candidates(db):
                            print("BOX_SCOPE_WITNESS" if box else "WEDGE_SCOPE_WITNESS", {
                                "status": record.status,
                                "account": record.trading_account_id.value,
                                "approved_at_ms": record.approved_at_ms,
                                "updated_at_ms": record.updated_at_ms,
                                "decision_ms": runtime_now[0],
                                "state": record.robot_state,
                                "bounds": None if box else wedge_flow_bounds(record, runtime_now[0]),
                            })

                        events = iter_market_events(archive_root / SYMBOL)
                        delivered = 0
                        passes = 0
                        from research.simulator_v2.simulation_flow_driver import SimulationFlowDriver

                        class PaperFlowSchedule:
                            decide = SimulationFlowDriver.decide

                        schedule = PaperFlowSchedule()
                        schedule.ingress = ingress
                        schedule.observer = observer
                        schedule.rest = observer._rest
                        schedule.notifications = []
                        schedule.owner_outcomes = []
                        schedule._next_pass = None
                        schedule._last_pass_ms = None
                        schedule._trade_wakeup = False
                        try:
                            from research.simulator_v2.historical_execution_flow import HistoricalExecutionFlowReplay
                            replay = HistoricalExecutionFlowReplay(
                                events, end_ms=REPLAY_END - 1
                            )
                            def deliver_bucket(bucket):
                                nonlocal delivered
                                event_ms = bucket[0].tick // 10
                                for event in bucket:
                                    ingress.publish(event)
                                    historical_rest.observe(event)
                                    if event.channel == "TRADE":
                                        schedule._trade_wakeup = True
                                    if event_ms >= admission_ms:
                                        runtime_now[0] = ingress.clock_ms()
                                        if event.channel == "L2":
                                            context = hub.contexts.get(ingress.symbol)
                                            if context is not None:
                                                context.publish_historical_book(ingress)
                                                owner.call(lambda rt: None, timeout=30)
                                ingress.advance_decision_cut(event_ms + 1)
                                if event_ms < admission_ms:
                                    return False
                                runtime_now[0] = ingress.clock_ms()
                                delivered += len(bucket)
                                return True

                            def causal_wait(seconds):
                                delay_ms = round(seconds * 1000)
                                assert delay_ms > 0
                                target = ingress.clock_ms() + delay_ms
                                if target > replay.end_ms + 1:
                                    raise RuntimeError("Historical wait exceeds archive boundary")
                                while True:
                                    bucket = replay._take_bucket_before(target)
                                    if bucket is None:
                                        break
                                    deliver_bucket(bucket)
                                ingress._advance_empty_interval(target)
                                runtime_now[0] = ingress.clock_ms()

                            dispatch_method = ("_dispatch_box_impulse_entry_once" if box
                                               else "_dispatch_boundary_impulse_entry_once")
                            original_dispatch = getattr(runtime, dispatch_method)

                            def causal_dispatch(*args, **kwargs):
                                assert "wait" not in kwargs
                                assert "clock_ms" not in kwargs
                                return original_dispatch(
                                    *args, **kwargs,
                                    wait=causal_wait,
                                    clock_ms=ingress.clock_ms,
                                )

                            modeled_join_context = (
                                historical_box_modeled_join(
                                    observer, database_path=db, rest=historical_rest,
                                    candidate_id=candidate_id, source_ref=source_ref,
                                    snapshot_sha256=decision.candidate.snapshot_sha256,
                                ) if box else nullcontext({})
                            )
                            started_wall = last_progress = perf_counter()
                            with modeled_join_context as modeled_join_counts, patch.object(
                                runtime,
                                dispatch_method,
                                causal_dispatch,
                            ):
                                while True:
                                    bucket = replay._take_bucket_before(
                                        replay.end_ms + 1
                                    )
                                    if bucket is None:
                                        break
                                    if not deliver_bucket(bucket):
                                        continue
                                    result = schedule.decide()
                                    if result is not None:
                                        passes += 1
                                    wall = perf_counter()
                                    if wall - last_progress >= 15:
                                        print("REPLAY_PROGRESS", {
                                            "events": delivered, "passes": passes,
                                            "causal_ms": runtime_now[0],
                                            "wall_seconds": round(wall - started_wall, 1),
                                        }, flush=True)
                                        last_progress = wall
                        finally:
                            events.close()
                        assert delivered > 0
                        assert passes > 0
                        def ledger_witness(rt):
                            trade = rt.store.get_robot_trade(
                                f"robot-trade-{candidate_id}"
                            )
                            return {
                                "candidate": rt.store.get_robot_candidate(candidate_id),
                                "entry_orders": rt.store.load_active_robot_entry_orders(
                                    rt._paper_account_id
                                ),
                                "trade": trade,
                                "positions": rt.store.load_open_position_projections(
                                    rt._paper_account_id
                                ),
                                "protection": (
                                    rt.store.get_paper_protection_obligation_for_trade(
                                        trade.trade_id
                                    ) if trade is not None else None
                                ),
                            }

                        import json
                        from dataclasses import is_dataclass
                        from datetime import datetime

                        witness = owner.call(ledger_witness)
                        candidate = witness["candidate"]
                        witness["candidate"] = {
                            "candidate_id": candidate.candidate_id,
                            "status": candidate.status,
                            "robot_state": candidate.robot_state,
                        }
                        witness["stages"] = dict(observer._native_stage_counts)
                        witness["modeled_box_join"] = modeled_join_counts
                        witness["rest_requests"] = len(historical_rest.requests)
                        if box:
                            print("MODELED_BOX_JOIN_NOT_INDEPENDENT",
                                  modeled_join_counts, flush=True)
                        witness["configuration"] = {
                            "initial_balance": "5000",
                            "stop_reentry_auto": False,
                            "first_attempt_index": attempt,
                            "first_attempt_risk": str(reserved_risk) if reserved_risk is not None else None,
                            "trade_sha256": TRADE_SHA, "book_sha256": BOOK_SHA,
                            "end_exclusive_ms": REPLAY_END,
                            "instrument": asdict(instrument),
                            "external_rest": "MODELED_ARCHIVE",
                            "source_kind": source_kind,
                            "source_snapshot_sha256": digest,
                            "source_close_ms": admission_ms,
                        }
                        report = Path.home() / (
                            "historical-paper-witness-"
                            + datetime.now().strftime("%Y%m%d-%H%M%S")
                            + ".json"
                        )
                        with report.open("x", encoding="utf-8") as f:
                            json.dump(witness, f, indent=2,
                                      default=lambda x: asdict(x)
                                      if is_dataclass(x) else str(x))
                            f.flush()
                            os.fsync(f.fileno())
                        print("WITNESS_SAVED", report, flush=True)
                        print("STATUS", candidate.status, flush=True)
                        print("HISTORICAL_FLOW_WITNESS", {
                            "events": delivered,
                            "passes": passes,
                            "stages": dict(observer._native_stage_counts),
                        })
                        if decision is None:
                            print("ADMISSION_NOT_EVALUATED")
                        else:
                            print("HISTORICAL_PAPER_ADMISSION", {
                                "outcome": decision.result.outcome,
                                "reason": decision.result.reason_code,
                                "candidate_created": decision.candidate_created,
                            })
                finally:
                    try:
                        if coverage is not None:
                            coverage.close()
                    finally:
                        try:
                            if observer is not None:
                                observer.close()
                        finally:
                            owner.close()


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--box", action="store_true")
    main(box=parser.parse_args().box)
