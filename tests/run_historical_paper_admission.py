
from pathlib import Path
from tempfile import TemporaryDirectory
from decimal import Decimal as D
from dataclasses import replace
from contextlib import redirect_stdout
import os
import requests

from tests.historical_axis_source import (
    recover_axis_source, transfer_axis_snapshot, ExactSourceCloseEvidence,
)
from tests.historical_paper_admission import (
    historical_arrival_context, historical_runtime_clock,
    bind_historical_admission_health,
)
from tests.runtime_replay import (
    _make_runtime, _ReplayHub, _OfflineRecoverySession,
)
from terminal.runtime.paper_http_server import (
    SerializedPaperRuntime, RobotProtectionCoverageManager,
)
from research.simulator_v2.robot_sandbox import ConnectedSimulationRobot
from research.simulator_v2.ikigai_plan_preview import BoxSimulationRiskTerms
from terminal.market_data.instrument_registry import InstrumentRegistry


def main():
    registry = InstrumentRegistry(requests.Session())
    registry.refresh()
    instrument = registry.get("AXISUSDT")
    assert instrument is not None

    terms = replace(
        BoxSimulationRiskTerms(
            D("0.0001"), D("996"), D("1"), D("1"),
            D("300"), D("30"), D("0.0006"), D("0.0006"),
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
            session, observation, chunks = recover_axis_source(
                r"C:\BybitScanner-P0-Replay\historical-data",
                root / "cache",
            )

        with ConnectedSimulationRobot(
            session, tick_size=instrument.tick_size,
            terms=terms, instrument=instrument,
        ) as robot:
            robot.arm_historical_paper_auto()
            candidate_id, digest = transfer_axis_snapshot(
                robot, observation, root,
            )
            assert digest == (
                "fca854f589c5b3df7daae85444f8d279"
                "cc54e07c8acdbe810e192bf1dafb8b3f"
            )

            clock = lambda: session.virtual_time_ms
            evidence = ExactSourceCloseEvidence(
                session, observation, digest, clock,
            )

            from terminal.application.paper_daily_equity import msk_day_start_ms

            admission_ms = clock()
            _, day_start_ms = msk_day_start_ms(admission_ms)
            runtime_now = [day_start_ms - 1]

            with historical_runtime_clock(lambda: runtime_now[0]):
                owner = SerializedPaperRuntime(
                    lambda: _make_runtime(db, instrument=instrument)
                )
                coverage = None
                try:
                    hub = _ReplayHub()
                    coverage = RobotProtectionCoverageManager(
                        hub, owner, resync_interval_s=3600,
                        recovery_session=_OfflineRecoverySession(),
                    )
                    health = bind_historical_admission_health(
                        owner, coverage,
                    )

                    def configure(rt):
                        assert rt.store.path.resolve() == db.resolve()
                        assert rt.store.is_owned_by_current_thread()
                        rt.robot_catchup_evidence = evidence
                        rt.bind_robot_command_dispatcher(owner.call)
                        started = rt.robot_start()
                        assert started.recovery_status == "READY"
                        assert started.updated_at_ms == clock()
                        assert rt.robot_admission_ready()
                        rt.set_autopilot_mode(
                            "PAPER_AUTO", confirm_paper_auto=True,
                        )
                        print("CAUSAL_READY", started.updated_at_ms)

                    runtime_now[0] = admission_ms
                    owner.call(configure)

                    with historical_arrival_context(
                        root=root, database_path=db, clock_ms=clock,
                    ):
                        target = owner.call(
                            lambda rt: rt.autopilot_evidence_target(
                                "SCANNER", candidate_id,
                            )
                        )
                        assert target is not None
                        print("SOURCE_RESOLVED", target[0])
                        print("PROTECTION_HEALTH", health())

                        from terminal.runtime import paper_runtime

                        runtime = owner.call(lambda rt: rt)
                        prepared = paper_runtime.prepare_arrival_portfolio(
                            db, runtime._paper_account_id,
                            source="SCANNER", candidate_ref=candidate_id,
                        )
                        assert prepared is not None
                        try:
                            marks = runtime._prepare_autopilot_daily_marks()
                            decision = owner.call(
                                lambda rt: rt.observe_autopilot_candidate(
                                    "SCANNER", candidate_id,
                                    handover=True,
                                    daily_marks=marks,
                                    prepared_arrival=prepared,
                                )
                            )
                        finally:
                            prepared.close()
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
                        owner.close()


if __name__ == "__main__":
    main()
