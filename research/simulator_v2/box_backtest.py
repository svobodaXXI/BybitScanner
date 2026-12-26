"""Verified archive runner for native Ikigai Box Scanner/Robot lifecycle."""
from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Callable, Iterable

from research.simulator_v2.cache import _checksum, _rows
from research.simulator_v2.history import HistoryChunk, MINUTE_MS
from research.simulator_v2.ikigai_observer import IkigaiScannerConfig
from research.simulator_v2.ikigai_plan_preview import BoxSimulationRiskTerms
from research.simulator_v2.report import ReplayReport, run_verified_chunks
from research.simulator_v2.passive_flow_replay import PassiveFlowReplay
from research.simulator_v2.historical_execution_flow import HistoricalExecutionFlowReplay
from research.simulator_v2.robot_sandbox import ConnectedSimulationRobot
from research.simulator_v2.box_visual_replay import BoxVisualReplay
from research.simulator_v2.box_historical_market import (
    HistoricalBoxSources, HistoricalBoxMarketWindow, load_pinned_box_market_window,
)
from research.simulator_v2.session import VirtualReplaySession
from research.simulator_v2.virtual_account import VirtualAccountSnapshot
from research.simulator_v2.trade_range import (
    TradeDayProof, _ordered_proofs, iter_pinned_trade_chunks,
)
from research.simulator_v2.wedge_backtest import _valid_window


def _count_take_exits(events, roles) -> int:
    return sum(
        (event.kind == "FILLED" and roles.get(event.order_id) == "EXIT")
        or (event.kind == "TAKE_FILLED" and roles.get(event.order_id) == "ENTRY")
        for event in events
    )


@dataclass(frozen=True)
class HistoricalBoxAdmission:
    """Pinned production times for one known Box formation in replay."""

    formation_id: str
    decision_time_ms: int
    approved_at_ms: int
    admission_m1_ms: int

    def __post_init__(self) -> None:
        if (
            not isinstance(self.formation_id, str) or not self.formation_id
            or type(self.decision_time_ms) is not int
            or type(self.approved_at_ms) is not int
            or type(self.admission_m1_ms) is not int
            or not 0 <= self.decision_time_ms <= self.approved_at_ms <= self.admission_m1_ms
            or self.admission_m1_ms % MINUTE_MS
        ):
            raise ValueError("invalid historical Box admission pin")


@dataclass(frozen=True)
class BoxBacktestResult:
    report: ReplayReport
    requested_start_ms: int
    requested_end_inclusive_ms: int
    scanner_box_observations: int
    admitted_box_candidates: int
    entry_fills: int
    stop_exits: int
    take_exits: int
    archive_proofs: tuple[TradeDayProof, ...] = ()
    replay_document: dict[str, object] | None = None
    namespace: str = "SIMULATION"
    historical_market: HistoricalBoxMarketWindow | None = None
    campaign_reports: tuple[dict[str, object], ...] = ()

    def to_payload(self) -> dict[str, object]:
        return {
            **self.report.to_payload(),
            "requested_start_ms": self.requested_start_ms,
            "requested_end_inclusive_ms": self.requested_end_inclusive_ms,
            "requested_minutes": (self.requested_end_inclusive_ms - self.requested_start_ms) // MINUTE_MS + 1,
            "scanner_box_observations": self.scanner_box_observations,
            "admitted_box_candidates": self.admitted_box_candidates,
            "box_entry_fills": self.entry_fills,
            "campaign_reports": list(self.campaign_reports),
            "stop_exits": self.stop_exits,
            "take_exits": self.take_exits,
            "archive_proofs": [
                proof.to_payload(symbol=self.report.symbol)
                for proof in self.archive_proofs
            ],
            **({"replay": self.replay_document}
               if self.replay_document is not None else {}),
            **({"historical_market": self.historical_market.provenance()}
               if self.historical_market is not None else {}),
            "execution_model": {
                "NATIVE_BOX_HISTORICAL_L2_EXECUTION_SIMULATION":
                    "SIMULATION_HISTORICAL_L2_EXECUTION_NOT_REAL_BYBIT_FILLS",
                "NATIVE_BOX_PASSIVE_OBSERVATION_SIMULATION":
                    "SIMULATION_PASSIVE_OBSERVATION_NO_EXECUTIONS",
                "ORIGINAL_IKIGAI_BOX_SCANNER_ROBOT_LOCAL_OHLC_SIMULATION":
                    "SIMULATION_OHLC_ONE_BOX_FILL_PER_CLOSED_M1_STOP_FIRST_"
                    "NOT_REAL_BYBIT_FILLS",
            }[self.report.scenario_type],
        }


def _campaign_reports(
    starts: list[tuple[str, VirtualAccountSnapshot]],
    final: VirtualAccountSnapshot,
) -> tuple[dict[str, object], ...]:
    """Project native one-symbol campaign boundaries from the existing account.

    Admissions occur only while flat and before any fill of the next campaign.
    No allocation of fees by estimated size, no second execution ledger.
    The final campaign may have residual exposure at the requested end.
    """
    if not starts:
        if final.applied_fills:
            raise ValueError("unattributed SIMULATION Box fills")
        return ()
    first = starts[0][1]
    if first.applied_fills or first.fees or first.realized_net_pnl:
        raise ValueError("Box fills precede first campaign admission")
    seen: set[str] = set()
    rows: list[dict[str, object]] = []
    for index, (candidate_id, start) in enumerate(starts):
        end = starts[index + 1][1] if index + 1 < len(starts) else final
        if (
            not candidate_id or candidate_id in seen
            or start.namespace != "SIMULATION" or end.namespace != "SIMULATION"
            or start.simulation_run_id != final.simulation_run_id
            or end.simulation_run_id != final.simulation_run_id
            or start.symbol != final.symbol or end.symbol != final.symbol
            or start.position_quantity or start.unrealized_pnl
            or end.as_of_ms < start.as_of_ms
            or end.applied_fills < start.applied_fills
            or end.fees < start.fees
        ):
            raise ValueError("invalid SIMULATION Box campaign accounting boundary")
        seen.add(candidate_id)
        fills = end.applied_fills - start.applied_fills
        fees = end.fees - start.fees
        realized = end.realized_net_pnl - start.realized_net_pnl
        unrealized = end.unrealized_pnl
        if not fills and (fees or realized or unrealized or end.position_quantity):
            raise ValueError("Box campaign economics without executions")
        rows.append({
            "source_candidate_id": candidate_id,
            "admitted_at_ms": start.as_of_ms,
            "accounted_through_ms": end.as_of_ms,
            "virtual_fills": fills,
            "position_status": (
                "NO_EXECUTIONS" if not fills else
                "OPEN_AT_END" if end.position_quantity else "FLAT"
            ),
            "final_position_quantity": str(end.position_quantity),
            "fees": str(fees),
            "realized_net_pnl": str(realized),
            "unrealized_pnl": str(unrealized),
            "total_net_pnl": str(realized + unrealized),
        })
    return tuple(rows)


def run_verified_box_chunks(
    session: VirtualReplaySession, chunks: Iterable[HistoryChunk], *,
    start_ms: int, end_inclusive_ms: int, terms: BoxSimulationRiskTerms,
    visual_recorder: BoxVisualReplay | None = None,
    historical_admissions: tuple[HistoricalBoxAdmission, ...] = (),
    passive_observer: Callable[[ConnectedSimulationRobot, object], None] | None = None,
    historical_execution: HistoricalExecutionFlowReplay | None = None,
) -> BoxBacktestResult:
    end_exclusive = _valid_window(start_ms, end_inclusive_ms)
    if session.ikigai_scanner is None:
        raise ValueError("native Ikigai Scanner is required")
    if (
        not isinstance(historical_admissions, tuple)
        or any(not isinstance(item, HistoricalBoxAdmission)
               for item in historical_admissions)
    ):
        raise TypeError("historical Box admissions must be a tuple of pins")
    pins = {item.formation_id: item for item in historical_admissions}
    if len(pins) != len(historical_admissions) or any(
        not start_ms <= item.admission_m1_ms < end_exclusive
        for item in historical_admissions
    ):
        raise ValueError("historical Box admission pins conflict with replay window")
    robot: ConnectedSimulationRobot | None = None
    admitted = 0
    consumed: set[str] = set()
    pending_pins = {}
    matched_pins: set[str] = set()
    campaign_starts: list[tuple[str, VirtualAccountSnapshot]] = []

    if passive_observer is not None and historical_execution is not None:
        raise ValueError("passive observation and historical execution are exclusive")
    incremental = (
        historical_execution
        if historical_execution is not None
        else passive_observer if isinstance(passive_observer, PassiveFlowReplay) else None
    )
    observed = passive_observer is not None or historical_execution is not None

    def before_close(active: VirtualReplaySession, boundary_ms: int) -> None:
        if incremental is not None and admitted:
            incremental.advance_before(boundary_ms)

    def on_close(active: VirtualReplaySession, candle) -> None:
        nonlocal robot, admitted
        if robot is not None and not observed:
            robot.after_committed_minute()
        fresh = [
            item for item in active.ikigai_scanner.observations
            if item.available_at_ms == candle.end_ms and item.formation_id not in consumed
        ]
        for observation in fresh:
            pin = pins.get(observation.formation_id)
            if pin is not None:
                if observation.available_at_ms > pin.admission_m1_ms:
                    raise ValueError("historical Box pin predates Scanner observation")
                pending_pins[observation.formation_id] = observation
        if candle.start_ms < start_ms or candle.end_ms >= end_exclusive:
            if visual_recorder is not None:
                visual_recorder.record(active, robot, candle)
            return
        observations = (
            [] if pins else fresh
        ) + [
            observation for formation_id, observation in pending_pins.items()
            if pins[formation_id].admission_m1_ms == candle.end_ms
        ]
        for observation in observations:
            consumed.add(observation.formation_id)
            pin = pins.get(observation.formation_id)
            if robot is not None and not robot.can_admit:
                # One native symbol owner at a time. A later signal is observed
                # but cannot stack onto an active Robot campaign.
                if pin is not None:
                    raise ValueError("historical Box admission blocked by active campaign")
                continue
            if robot is None:
                robot = ConnectedSimulationRobot(
                    active, tick_size=terms.tick_size, terms=terms,
                )
            before = active.account.snapshot(
                as_of_ms=candle.end_ms, mark_price=candle.close,
            )
            if before.position_quantity:
                raise ValueError("Box admission lacks flat accounting boundary")
            if observed and admitted:
                continue
            prepare = robot.prepare_candidate if observed else robot.admit
            prepare(
                observation,
                decision_time_ms=None if pin is None else pin.decision_time_ms,
                approved_at_ms=None if pin is None else pin.approved_at_ms,
            )
            if pin is not None:
                matched_pins.add(observation.formation_id)
                pending_pins.pop(observation.formation_id, None)
            candidate_id = robot.current_candidate_id
            if not candidate_id:
                raise ValueError("Box admission lacks source identity")
            campaign_starts.append((candidate_id, before))
            admitted += 1
            if incremental is not None:
                incremental.begin(robot, observation)
            elif passive_observer is not None:
                passive_observer(robot, observation)
            if visual_recorder is not None:
                visual_recorder.record_admitted_box(robot, observation)
        if visual_recorder is not None:
            visual_recorder.record(active, robot, candle)

    try:
        report = run_verified_chunks(
            session, chunks, on_committed_m1=on_close,
            before_committed_m1=before_close if incremental is not None else None,
        )
        if incremental is not None and admitted and not incremental.decisions:
            raise RuntimeError("no post-preparation observer pass")
        if matched_pins != set(pins):
            raise ValueError("historical Box admission pin was not reproduced")
        if report.last_closed_ms != end_exclusive:
            raise ValueError("verified market history does not reach chosen inclusive end")
        final = session.account.snapshot(
            as_of_ms=report.last_closed_ms,
            mark_price=session.last_committed_minute.close,
        )
        if passive_observer is not None and (
                final.applied_fills or final.position_quantity or session.exchange.events):
            raise RuntimeError("passive replay produced execution activity")
        campaign_reports = _campaign_reports(campaign_starts, final)
        events = session.exchange.events
        roles = robot.ownership_roles() if robot is not None else {}
        replay = visual_recorder.document(
            source_id=report.source_id, expected_fills=report.virtual_fills,
        ) if visual_recorder is not None else None
        return BoxBacktestResult(
            report=replace(
                report,
                scenario_type=(
                    "NATIVE_BOX_HISTORICAL_L2_EXECUTION_SIMULATION"
                    if historical_execution is not None else
                    "NATIVE_BOX_PASSIVE_OBSERVATION_SIMULATION"
                    if passive_observer is not None else
                    "ORIGINAL_IKIGAI_BOX_SCANNER_ROBOT_LOCAL_OHLC_SIMULATION"
                ),
            ),
            requested_start_ms=start_ms,
            requested_end_inclusive_ms=end_inclusive_ms,
            scanner_box_observations=sum(
                start_ms <= item.available_at_ms <= end_exclusive
                and (not pins or item.formation_id in pins)
                for item in session.ikigai_scanner.observations
            ),
            admitted_box_candidates=admitted,
            entry_fills=sum(
                event.kind == "FILLED" and roles.get(event.order_id) == "ENTRY"
                for event in events
            ),
            stop_exits=sum(event.kind == "STOP_FILLED" for event in events),
            take_exits=_count_take_exits(events, roles),
            replay_document=replay,
            campaign_reports=campaign_reports,
        )
    finally:
        try:
            if incremental is not None:
                incremental.close()
        finally:
            if robot is not None:
                robot.close()


def run_cached_box_trade_range(
    *, cache_dir: Path, symbol: str, proofs: tuple[TradeDayProof, ...],
    latest_closed_boundary_ms: int, simulation_run_id: str,
    initial_balance: Decimal, start_ms: int, end_inclusive_ms: int,
    scanner_config: IkigaiScannerConfig, terms: BoxSimulationRiskTerms,
    taker_fee_rate: Decimal = Decimal("0.0006"),
    maker_fee_rate: Decimal = Decimal("0.0002"),
    capture_replay: bool = False,
    on_replay_events: Callable[[list[dict[str, object]]], None] | None = None,
    historical_sources: HistoricalBoxSources | None = None,
    historical_admissions: tuple[HistoricalBoxAdmission, ...] = (),
    passive_observer: Callable[[ConnectedSimulationRobot, object], None] | None = None,
    historical_execution: HistoricalExecutionFlowReplay | None = None,
    execution_mode: str = "OHLC_M1",
) -> BoxBacktestResult:
    end_exclusive = _valid_window(start_ms, end_inclusive_ms)
    _, archive_start, archive_end = _ordered_proofs(
        proofs, symbol=symbol,
        latest_closed_boundary_ms=latest_closed_boundary_ms,
    )
    if not (archive_start <= start_ms < end_exclusive <= archive_end):
        raise ValueError("selected minute window lies outside pinned trade days")
    if end_exclusive > latest_closed_boundary_ms:
        raise ValueError("selected end includes an unclosed M1")
    lookback_ms = scanner_config.window_bars * 5 * MINUTE_MS
    day_ms = 86_400_000
    warmup_start = max(archive_start, (start_ms - lookback_ms) // day_ms * day_ms)
    first_index = (warmup_start - archive_start) // day_ms
    last_index = (end_exclusive - archive_start + day_ms - 1) // day_ms
    selected = proofs[first_index:last_index]
    if not selected:
        raise ValueError("selected UTC range has no verified archive days")
    historical_market = None
    if historical_sources is not None:
        historical_market = load_pinned_box_market_window(
            sources=historical_sources, symbol=symbol, proofs=selected,
            start_ms=start_ms, end_ms=end_exclusive,
            latest_closed_boundary_ms=latest_closed_boundary_ms,
        )

    def chunks():
        for chunk in iter_pinned_trade_chunks(
            cache_dir=cache_dir, symbol=symbol, proofs=selected,
            latest_closed_boundary_ms=latest_closed_boundary_ms,
        ):
            if chunk.end_ms <= end_exclusive:
                yield chunk
                continue
            keep = (end_exclusive - chunk.start_ms) // MINUTE_MS
            candles = chunk.candles[:keep]
            yield HistoryChunk(
                symbol=chunk.symbol, start_ms=chunk.start_ms,
                end_ms=end_exclusive, source_id=chunk.source_id,
                candles=candles, sha256=_checksum(_rows(candles)),
            )
            break

    session = VirtualReplaySession(
        simulation_run_id=simulation_run_id, symbol=symbol,
        initial_balance=initial_balance,
        taker_fee_rate=taker_fee_rate, maker_fee_rate=maker_fee_rate,
        ikigai_scanner_config=scanner_config,
        execution_mode=execution_mode,
    )
    recorder = BoxVisualReplay(
        run_id=simulation_run_id, symbol=symbol,
        start_ms=start_ms, end_ms=end_exclusive,
        on_events=on_replay_events,
    ) if capture_replay else None
    return replace(
        run_verified_box_chunks(
            session, chunks(), start_ms=start_ms,
            end_inclusive_ms=end_inclusive_ms, terms=terms,
            visual_recorder=recorder,
            historical_admissions=historical_admissions,
            passive_observer=passive_observer,
            historical_execution=historical_execution,
        ),
        archive_proofs=selected,
        historical_market=historical_market,
    )
