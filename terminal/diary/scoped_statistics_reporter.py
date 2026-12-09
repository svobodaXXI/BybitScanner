"""Source-consistent PAPER Diary reporter; no trading/database mutations.

Reads one WAL-consistent snapshot of the existing execution/command ledgers and
writes only a distinct scoped Diary archive. This CLI is intentionally not
registered with the PAPER start/stop chain. The service/timer is opt-in only.
"""
from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from terminal.diary.models import DiaryEnvironment, TradeEpisode
from terminal.diary.reconstruction import TradeEpisodeReconstructor
from terminal.diary.scope_evidence import load_order_origins_from_connection
from terminal.diary.scoped_statistics_archive import (
    ScopedStatisticsArchive, StatisticsScopeError, _attributed_episodes,
)
from terminal.domain.models import Execution, ExecutionDedupKey, Origin
from terminal.persistence.sqlite_store import _execution_from_row, _robot_candidate_from_row, SchemaError


@dataclass(frozen=True)
class PaperSourceSnapshot:
    source_revision: int
    episodes: tuple[TradeEpisode, ...]
    origins: Mapping[ExecutionDedupKey, Origin]
    executions: tuple[Execution, ...] = ()
    campaign_evidence: Mapping[str, tuple[Mapping[str, object], ...]] | None = None
    wedge_evidence: Mapping[str, tuple[Mapping[str, object], ...]] | None = None
    robot_exit_actions: Mapping[ExecutionDedupKey, str] | None = None
    robot_be_stops: Mapping[ExecutionDedupKey, Mapping[str, object]] | None = None
    robot_partial_reasons: Mapping[ExecutionDedupKey, str] | None = None


def _verified_box_handoffs(rows):
    """Prove the existing immutable BOX_PLAN_ONLY -> Robot clone contract."""
    records = {}
    for row in rows:
        try:
            record = _robot_candidate_from_row(row)
        except (SchemaError, ValueError, TypeError, KeyError, ArithmeticError):
            continue
        records.setdefault(record.candidate_id, []).append(record)
    result = []
    for source_id, matches in records.items():
        if len(matches) != 1 or not source_id.startswith("box-plan-"):
            continue
        source = matches[0]
        if source.status != "BOX_PLAN_ONLY" or source.trading_account_id.value != "paper":
            continue
        robot_id = "box-robot-" + source_id.removeprefix("box-plan-")
        successors = records.get(robot_id, ())
        if len(successors) != 1:
            continue
        robot = successors[0]
        if (robot.status == "BOX_PLAN_ONLY"
                or robot.trading_account_id != source.trading_account_id
                or robot.symbol != source.symbol
                or robot.signal_snapshot != {
                    **source.signal_snapshot, "source_box_candidate_id": source_id,
                }):
            continue
        plan = source.signal_snapshot
        result.append({
            "source_candidate_id": source_id, "robot_candidate_id": robot_id,
            "frozen_plan": {
                "source_snapshot_sha256": source.snapshot_sha256,
                "identity": plan["identity"], "decision_time_ms": plan["decision_time_ms"],
                "anchors": plan["anchors"], "fibonacci": plan["fibonacci"],
                "limit_prices": plan["plan"]["limit_prices"],
            },
        })
    return tuple(result)


def _load_verified_box_handoffs(conn: sqlite3.Connection):
    """Same immutable Box handoff proof for all read-only Diary projections."""
    rows = conn.execute(
        """WITH source_ids AS (
               SELECT DISTINCT candidate_id FROM box_order_ownership
               WHERE trading_account_id=? AND role='ENTRY'
                 AND candidate_id GLOB 'box-plan-*'
           )
           SELECT * FROM robot_candidates
           WHERE trading_account_id=? AND candidate_id IN (
               SELECT candidate_id FROM source_ids
               UNION SELECT 'box-robot-' || substr(candidate_id, 10)
                     FROM source_ids
           )""", ("paper", "paper"),
    ).fetchall()
    return _verified_box_handoffs(rows)


def _load_verified_mirror_candidate_snapshots(conn: sqlite3.Connection):
    """Read immutable MIRROR terms from the same PAPER snapshot as fills."""
    rows = conn.execute(
        """SELECT c.* FROM robot_candidates c
           WHERE c.trading_account_id=? AND EXISTS (
               SELECT 1 FROM robot_trades t
               WHERE t.trading_account_id=c.trading_account_id
                 AND t.candidate_id=c.candidate_id AND t.pattern='MIRROR'
           )""", ("paper",),
    ).fetchall()
    result = []
    for row in rows:
        try:
            record = _robot_candidate_from_row(row)
        except (SchemaError, ValueError, TypeError, KeyError, ArithmeticError, IndexError):
            continue
        if (record.trading_account_id.value != "paper"
                or record.signal_snapshot.get("pattern") != "MIRROR"):
            continue
        result.append({
            "candidate_id": record.candidate_id,
            "symbol": record.symbol.value,
            "snapshot_sha256": record.snapshot_sha256,
            "signal_snapshot": record.signal_snapshot,
        })
    return tuple(result)


def load_paper_source_snapshot(
    db_path: str | Path, *, include_campaign_evidence: bool = False,
    include_wedge_evidence: bool = False,
    include_optional_campaign_evidence: bool = False,
) -> PaperSourceSnapshot:
    """Use ONE read-only transaction for fills, provenance and optional Robot lineage."""
    path = Path(db_path)
    if not path.is_absolute() or not path.is_file() or path.is_symlink():
        raise StatisticsScopeError("paper_source_db_required")
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    except sqlite3.Error as exc:
        raise StatisticsScopeError("paper_source_unavailable") from exc
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        # Even an empty source history needs durable proof of a real PAPER account.
        account = conn.execute(
            "SELECT 1 FROM paper_accounts WHERE trading_account_id='paper'",
        ).fetchone()
        if account is None:
            raise StatisticsScopeError("paper_account_not_proven")
        rows = conn.execute(
            """SELECT * FROM executions WHERE trading_account_id='paper'
               ORDER BY exchange_timestamp_ms, trading_account_id, category, exec_id""",
        ).fetchall()
        executions = tuple(_execution_from_row(row) for row in rows)
        exit_actions: dict[ExecutionDedupKey, str] = {}
        be_stops: dict[ExecutionDedupKey, dict] = {}
        partial_reasons: dict[ExecutionDedupKey, str] = {}
        origins = load_order_origins_from_connection(
            conn, account_id="paper", verified_exit_actions=exit_actions,
            verified_be_stops=be_stops if include_wedge_evidence else None,
            verified_partial_reasons=partial_reasons if include_wedge_evidence else None,
        )
        wedge_evidence = None
        if include_wedge_evidence:
            # Same SQLite read-only WAL snapshot as executions/origins/episodes.
            # Legacy stores without exact candidate-owned entry evidence remain
            # UNPROVEN; the reader never infers identity from symbol or time.
            wedge_queries = {
                "candidates": """SELECT trading_account_id,candidate_id,symbol,
                                        robot_state_json FROM robot_candidates
                                 WHERE trading_account_id=?""",
                "trades": """SELECT trading_account_id,candidate_id,trade_id,symbol,direction,
                                   pattern,source_timeframe,signal_time_ms,
                                   entry_time_ms,exit_time_ms,exit_reason,
                                   average_entry,entry_quantity,stop_price,take_price
                              FROM robot_trades WHERE trading_account_id=?""",
                "robot_entries": """SELECT trading_account_id,order_id,origin
                                   FROM robot_entry_orders WHERE trading_account_id=?""",
                "obligations": """SELECT trading_account_id,trade_id,status,
                                        winning_leg,exec_id,order_id
                                   FROM paper_protection_obligations WHERE trading_account_id=?""",
            }
            try:
                wedge_evidence = {
                    name: tuple(dict(row) for row in conn.execute(sql, ("paper",)).fetchall())
                    for name, sql in wedge_queries.items()
                }
                # An optional immutable MIRROR snapshot must not erase the
                # independently proven episode or legacy archive lineage.
                try:
                    wedge_evidence["mirror_candidate_snapshots"] = (
                        _load_verified_mirror_candidate_snapshots(conn)
                    )
                except sqlite3.Error:
                    pass
                # Optional durable entry ownership for Box MARKET/LIMIT paths.
                # Missing legacy tables cannot erase the independent Wedge proof.
                try:
                    wedge_evidence["box_entries"] = tuple(dict(row) for row in conn.execute(
                        """SELECT trading_account_id,candidate_id,order_id,role
                           FROM box_order_ownership WHERE trading_account_id=? AND role='ENTRY'""",
                        ("paper",),
                    ).fetchall())
                    # Only read the immutable plans that own ENTRY orders and
                    # their canonical Robot handoffs, in the SAME source snapshot.
                    wedge_evidence["box_handoffs"] = _load_verified_box_handoffs(conn)
                except sqlite3.Error:
                    pass
            except sqlite3.Error:
                # Wedge is strictly optional. Missing tables/columns or
                # unavailable supplementary rows cannot invalidate the
                # already-proven PAPER executions and controller attribution.
                # Never publish partial/empty lineage as authoritative.
                wedge_evidence = None
        campaign_evidence = None
        if include_campaign_evidence or include_optional_campaign_evidence:
            # Optional read-only projection. Missing tables mean UNKNOWN lineage,
            # never an empty authoritative campaign history. All joins share
            # the same WAL snapshot as immutable fills and controller origins.
            queries = {
                "campaigns": """SELECT trading_account_id,campaign_id,symbol,direction,
                                      first_candidate_id FROM robot_reentry_campaigns
                                 WHERE trading_account_id=?""",
                "attempts": """SELECT trading_account_id,campaign_id,attempt_index,
                                     candidate_id,previous_stop_exec_id FROM robot_reentry_attempts
                                WHERE trading_account_id=?""",
                "trades": """SELECT trading_account_id,candidate_id,trade_id,symbol,direction,
                                   pattern,source_timeframe,
                                   signal_time_ms,entry_time_ms,exit_time_ms,exit_reason
                              FROM robot_trades WHERE trading_account_id=?""",
                "entry_ownership": """SELECT trading_account_id,candidate_id,order_id,role
                                        FROM box_order_ownership WHERE trading_account_id=?""",
                "obligations": """SELECT trading_account_id,trade_id,status,winning_leg,exec_id,order_id,
                                        symbol,trigger_price
                                   FROM paper_protection_obligations WHERE trading_account_id=?""",
            }
            try:
                campaign_evidence = {
                    name: tuple(dict(row) for row in conn.execute(sql, ("paper",)).fetchall())
                    for name, sql in queries.items()
                }
            except sqlite3.Error:
                if include_campaign_evidence:
                    raise
                # Episode export may still contain valid immutable fills.
                campaign_evidence = None
            if campaign_evidence is not None:
                try:
                    if wedge_evidence is not None and "box_handoffs" in wedge_evidence:
                        campaign_evidence["box_handoffs"] = wedge_evidence["box_handoffs"]
                    else:
                        campaign_evidence["box_handoffs"] = _load_verified_box_handoffs(conn)
                except sqlite3.Error:
                    # Missing optional handoff evidence cannot prove a clone.
                    # Preserve direct durable Box ownership for legacy sources.
                    pass
        conn.rollback()
    except sqlite3.Error as exc:
        raise StatisticsScopeError("paper_source_unavailable") from exc
    finally:
        conn.close()
    if any(item.dedup_key.trading_account_id.value != "paper" for item in executions):
        raise StatisticsScopeError("cross_account_statistics_evidence")
    # The immutable execution set is append-only. Count is a monotonic,
    # crash-persistent source revision; repeat-with-changed-facts is a conflict
    # at the archive digest gate rather than a fabricated later revision.
    return PaperSourceSnapshot(
        source_revision=len(executions) + 1,
        episodes=TradeEpisodeReconstructor().reconstruct(
            executions, environment=DiaryEnvironment.PAPER,
        ),
        origins=origins,
        executions=executions,
        campaign_evidence=campaign_evidence,
        wedge_evidence=wedge_evidence,
        robot_exit_actions=exit_actions or None,
        robot_be_stops=be_stops or None,
        robot_partial_reasons=partial_reasons or None,
    )


def refresh_paper_scoped_statistics(
    *, paper_db_path: str | Path, archive_path: str | Path,
) -> dict[str, dict[str, object]]:
    """Materialize both MANUAL and ROBOT only from fully proven source evidence."""
    source, archive_file = Path(paper_db_path), Path(archive_path)
    if (not archive_file.is_absolute() or archive_file.name != "scoped_diary_statistics.sqlite3"
            or source.resolve() == archive_file.resolve()
            or source.resolve().parent == archive_file.resolve().parent
            or archive_file.is_symlink()):
        raise StatisticsScopeError("independent_statistics_database_required")
    snapshot = load_paper_source_snapshot(source)
    # Validate BOTH scopes before writing either report. Mixed/unknown ownership
    # leaves the prior archive unchanged; no silent partial attribution.
    for owner in ("MANUAL", "ROBOT"):
        _attributed_episodes("paper", owner, snapshot.episodes, snapshot.origins)
    # D5 factor updates have a separate revision lineage; do not silently
    # combine them into an executions-only source revision.
    unavailable_factors = archive_file.parent / "scoped_factors_unavailable.sqlite3"
    if unavailable_factors.exists():
        raise StatisticsScopeError("unversioned_factor_source_collision")
    archive = ScopedStatisticsArchive(archive_file)
    try:
        return {
            owner: archive.publish(
                account_id="paper", owner=owner,
                source_revision=snapshot.source_revision,
                episodes=snapshot.episodes,
                origin_evidence=snapshot.origins,
                factor_store_path=unavailable_factors,
            )
            for owner in ("MANUAL", "ROBOT")
        }
    finally:
        archive.close()


def main() -> None:
    db = os.environ.get("BYBITSCANNER_DIARY_SOURCE_DB", "").strip()
    archive = os.environ.get("BYBITSCANNER_DIARY_ARCHIVE_DB", "").strip()
    if not db or not archive:
        raise SystemExit("BLOCKED: explicit PAPER source and separate archive paths required")
    result = refresh_paper_scoped_statistics(
        paper_db_path=db, archive_path=archive,
    )
    # No account keys, paths, source fills, balances or trade payload in logs.
    print(
        "SCOPED_DIARY_REFRESH_OK",
        "revision=" + str(result["MANUAL"]["source_revision"]),
        "manual_total=" + str(result["MANUAL"]["statistics"]["sample"]["total"]),
        "robot_total=" + str(result["ROBOT"]["statistics"]["sample"]["total"]),
    )


if __name__ == "__main__":
    main()
