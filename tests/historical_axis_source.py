from datetime import date
from decimal import Decimal
from pathlib import Path

from research.simulator_v2.axis_falling_wedge_replay import (
    SYMBOL, TARGET, DAY_END, TRADE_SHA, find_axis_observation,
)
from research.simulator_v2.trade_range import (
    import_local_trade_range, iter_pinned_trade_chunks,
)
from research.simulator_v2.session import VirtualReplaySession
from research.simulator_v2.wedge_observer import WedgeScannerConfig


def recover_axis_source(archive_root, cache):
    proofs = import_local_trade_range(
        archive_dir=Path(archive_root) / SYMBOL,
        cache_dir=Path(cache),
        symbol=SYMBOL,
        start_day=date(2026, 10, 27),
        days=2,
        latest_closed_boundary_ms=DAY_END,
    )
    if len(proofs) != 2 or proofs[1].raw_archive_sha256 != TRADE_SHA:
        raise ValueError("Pinned archive mismatch")

    chunks = tuple(iter_pinned_trade_chunks(
        cache_dir=Path(cache),
        symbol=SYMBOL,
        proofs=proofs,
        latest_closed_boundary_ms=DAY_END,
    ))
    session = VirtualReplaySession(
        simulation_run_id="axis-falling-wedge",
        symbol=SYMBOL,
        initial_balance=Decimal("1000"),
        execution_mode="HISTORICAL_L2",
        wedge_scanner_config=WedgeScannerConfig(
            window_bars=100, mode="hunter", min_score=0),
    )
    observation = find_axis_observation(session, chunks)
    if (
        observation.source_candle_start_ms != TARGET
        or observation.available_at_ms != session.virtual_time_ms
        or not observation.scanner_filter_approved
    ):
        raise ValueError("Historical Scanner evidence mismatch")

    return session, observation, chunks


def transfer_axis_snapshot(robot, observation, paper_root):
    from datetime import datetime, timezone
    from robot_candidate_store import create_signal_snapshot, load_candidate
    from terminal.application.robot_admission import candidate_snapshot_sha256

    root = Path(paper_root).resolve(strict=True)
    directory = root / "historical-scanner-candidates"
    if (
        not root.name.startswith("historical-paper-")
        or directory.is_symlink()
        or not directory.is_dir()
    ):
        raise ValueError("Isolated historical source required")

    envelope = robot.prepare_wedge_candidate(observation, source_only=True)
    snapshot = envelope["signal_snapshot"]
    digest = candidate_snapshot_sha256(snapshot)
    candidate_id = "simulation-scanner-" + digest
    target = directory / (candidate_id + ".json")
    if target.exists() or target.is_symlink():
        raise ValueError("Destination already exists")

    create_signal_snapshot(
        snapshot,
        timeframe="5",
        store_dir=directory,
        candidate_id=candidate_id,
        created_at=datetime.fromtimestamp(
            observation.available_at_ms / 1000, tz=timezone.utc
        ).isoformat(),
    )
    restored = load_candidate(candidate_id, store_dir=directory)
    if candidate_snapshot_sha256(restored["signal_snapshot"]) != digest:
        raise ValueError("Transferred snapshot mismatch")

    return candidate_id, digest


class ExactSourceCloseEvidence:
    def __init__(self, session, observation, digest, clock_ms, *, scanner=None):
        self.session = session
        self.observation = observation
        self.digest = digest
        self.clock_ms = clock_ms
        self.scanner = session.wedge_scanner if scanner is None else scanner

    def __call__(self, symbol, snapshot):
        from terminal.application.robot_admission import candidate_snapshot_sha256

        now = self.observation.available_at_ms
        minute = self.session.last_committed_minute

        if (
            symbol != self.observation.symbol
            or self.clock_ms() != now
            or self.session.virtual_time_ms != now
            or minute is None
            or minute.end_ms != now
            or self.observation not in self.scanner.observations
            or candidate_snapshot_sha256(snapshot) != self.digest
        ):
            raise ValueError("Unproven historical source close")

        return ()
