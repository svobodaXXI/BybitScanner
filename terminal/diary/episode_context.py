"""Optional read-only, exact-ID D2 context for a selected PAPER trade episode.

No guessed signal matches by symbol/time. D2 and exact Robot candidate
lineage are independent proofs; neither substitutes for the other. D2 events are research decision observations, NOT the
complete Robot runtime journal. Feature/risk snapshot references are NOT
signal geometry. Never create, migrate or write a D2/PAPER database here.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from .decision_models import DecisionEventKind, SetupInstanceId
from .decision_store import DiaryDecisionStore, DiaryLinkageError, SCHEMA_VERSION
from .models import TradeEpisodeId


def _unproven(status: str) -> dict[str, object]:
    return {
        "status": status,
        "source": "TRADING_DIARY_D2",
        "geometry_status": "NOT_EXPORTED",
        "decision_scope": "D2_OBSERVATIONS_NOT_ROBOT_RUNTIME_LOG",
    }


def _read_exact_d2_context(store: DiaryDecisionStore, *, trade_episode_id: str,
                           account_id: str, symbol: str, side: str,
                           opening_controller: str) -> dict[str, object]:
    """Shared strict typed D2 validator for single and batch read-only paths."""
    link = store.get_trade_episode_link(TradeEpisodeId(trade_episode_id))
    if link is None:
        return _unproven("NO_EXACT_EPISODE_LINK")
    setup = store.get_setup_instance(link.setup_instance_id)
    plan = store.get_order_plan(link.order_plan_id)
    if (setup is None or plan is None
            or plan.setup_instance_id != link.setup_instance_id
            or plan.trading_account_id.value != account_id
            or setup.symbol.value != symbol or plan.symbol.value != symbol
            or setup.direction.value.upper() != side or plan.side.value.upper() != side
            or setup.origin.value.upper() != (
                "ROBOT" if opening_controller == "ROBOT" else "TERMINAL_MANUAL"
            )
            or not (setup.created_at_ms <= plan.created_at_ms <= link.linked_at_ms)):
        return _unproven("CONFLICTING_D2_LINK")
    events = store.load_decision_events(setup.setup_instance_id)
    if not 2 <= len(events) <= 1000:
        return _unproven("INCOMPLETE_D2_DECISIONS")
    for event in events:
        DiaryDecisionStore._validate_event_against_setup(event, setup)
        if event.occurred_at_ms < setup.created_at_ms:
            return _unproven("CONFLICTING_D2_LINK")
    event_by_id = {event.decision_event_id: event for event in events}
    strategy = event_by_id.get(plan.strategy_decision_event_id)
    risk = event_by_id.get(plan.risk_decision_event_id)
    if (strategy is None or risk is None or
            strategy.kind is not DecisionEventKind.STRATEGY or
            risk.kind is not DecisionEventKind.RISK or
            strategy.occurred_at_ms > risk.occurred_at_ms or
            risk.occurred_at_ms > plan.created_at_ms):
        return _unproven("CONFLICTING_D2_LINK")
    text_values = [
        setup.setup_instance_id.value, setup.setup_id, setup.pattern,
        setup.timeframe, setup.entry_mode, setup.strategy_version,
        *(e.reason_code for e in events),
        *(e.previous_state or "" for e in events),
        *(e.next_state for e in events),
    ]
    if any(len(value) > 256 for value in text_values):
        return _unproven("EVIDENCE_UNAVAILABLE")

    return {
        "status": "EXACT_D2_LINK",
        "source": "TRADING_DIARY_D2",
        "consistency": "INDEPENDENT_READ_SNAPSHOT_NOT_ATOMIC_WITH_PAPER",
        "geometry_status": "NOT_EXPORTED",
        "decision_scope": "D2_OBSERVATIONS_NOT_ROBOT_RUNTIME_LOG",
        "setup": {
            "setup_instance_id": setup.setup_instance_id.value,
            "setup_id": setup.setup_id,
            "symbol": setup.symbol.value,
            "direction": setup.direction.value.upper(),
            "timeframe": setup.timeframe,
            "pattern": setup.pattern,
            "strategy_version": setup.strategy_version,
            "entry_mode": setup.entry_mode,
            "origin": setup.origin.value.upper(),
            "created_at_ms": setup.created_at_ms,
            "has_feature_snapshot_ref": any(e.feature_snapshot_ref for e in events),
        },
        "order_plan_id": plan.order_plan_id.value,
        "linked_at_ms": link.linked_at_ms,
        "decisions": [
            {
                "decision_event_id": e.decision_event_id.value,
                "kind": e.kind.value,
                "previous_state": e.previous_state,
                "next_state": e.next_state,
                "reason_code": e.reason_code,
                "controller": e.controller.value.upper(),
                "origin": e.origin.value.upper(),
                "occurred_at_ms": e.occurred_at_ms,
            }
            for e in events
        ],
    }

def project_episode_d2_context_read_only(
    db_path: str | Path | None, *, trade_episode_id: str,
    account_id: str, symbol: str, side: str, opening_controller: str,
) -> dict[str, object]:
    """Read a pre-existing D2 link using SQLite read-only and an atomic D2 view.

    This independent D2 snapshot is NOT atomic with the PAPER executions
    snapshot; returned identities must match the selected episode explicitly.
    """
    if account_id != "paper" or side not in {"LONG", "SHORT"}:
        raise ValueError("unsupported_d2_episode_scope")
    if opening_controller not in {"ROBOT", "MANUAL"}:
        raise ValueError("unproven_opening_controller")
    if db_path is None:
        return _unproven("D2_STORE_ABSENT")
    path = Path(db_path)
    if not path.exists():
        return _unproven("D2_STORE_ABSENT")
    if not path.is_file():
        return _unproven("EVIDENCE_UNAVAILABLE")
    try:
        # The regular DiaryDecisionStore.open() initializes schemas and enters
        # a writer transaction. It is intentionally NOT used for this GET.
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            connection.execute("BEGIN")
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version != SCHEMA_VERSION:
                return _unproven("EVIDENCE_UNAVAILABLE")
            # Reuse the canonical D2 typed readers. Do NOT call their writer open.
            store = DiaryDecisionStore(connection, path)
            return _read_exact_d2_context(
                store, trade_episode_id=trade_episode_id, account_id=account_id,
                symbol=symbol, side=side, opening_controller=opening_controller,
            )
    except (sqlite3.Error, OSError, ValueError, TypeError, DiaryLinkageError):
        # An optional observational store must not turn corrupt evidence into
        # apparently proven context, nor suppress proven execution facts.
        return _unproven("EVIDENCE_UNAVAILABLE")



def project_episode_d2_contexts_read_only(
    db_path: str | Path | None, *,
    episodes: tuple[tuple[str, str, str, str, int], ...],
) -> dict[str, dict[str, object]]:
    """One read-only D2 snapshot for exact-ID episode labels, never a ticker/time join.

    Input rows: (episode_id, symbol, side, opening_controller, opened_at_ms).
    The caller must have validated each row against the authorized PAPER
    source snapshot. Missing/corrupt D2 means *no labels*, not guessed ones.
    """
    if not episodes or db_path is None:
        return {}
    if len(episodes) > 25000:
        return {}  # Bound request work without truncating/mislabeling the list.
    path = Path(db_path)
    if not path.is_file() or path.is_symlink():
        return {}
    result: dict[str, dict[str, object]] = {}
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            connection.execute("BEGIN")
            if int(connection.execute("PRAGMA user_version").fetchone()[0]) != SCHEMA_VERSION:
                return {}
            store = DiaryDecisionStore(connection, path)
            seen: set[str] = set()
            for episode_id, symbol, side, controller, opened_at_ms in episodes:
                if (not isinstance(episode_id, str) or not episode_id
                        or episode_id in seen or not isinstance(symbol, str)
                        or side not in {"LONG", "SHORT"}
                        or controller not in {"ROBOT", "MANUAL"}
                        or type(opened_at_ms) is not int or opened_at_ms < 0):
                    return {}
                seen.add(episode_id)
                context = _read_exact_d2_context(
                    store, trade_episode_id=episode_id, account_id="paper",
                    symbol=symbol, side=side, opening_controller=controller,
                )
                setup = context.get("setup")
                if (context.get("status") == "EXACT_D2_LINK"
                        and isinstance(setup, dict)
                        and type(setup.get("created_at_ms")) is int
                        and setup["created_at_ms"] <= opened_at_ms):
                    # Index consumers need only labels and provenance, not
                    # potentially large per-decision histories or geometry.
                    result[episode_id] = {
                        key: context[key] for key in (
                            "status", "source", "consistency", "decision_scope", "setup"
                        )
                    }
    except (sqlite3.Error, OSError, ValueError, TypeError, DiaryLinkageError):
        return {}
    return result


def attach_verified_original_geometry(
    setup_context: dict[str, object], *, symbol: str, opened_at_ms: int,
) -> dict[str, object]:
    """Optionally attach an EXACT archived detector snapshot, never refitted rays.

    D2 setup_id is accepted as the archived candidate id ONLY when the
    immutable Telegram source record independently agrees on that exact id,
    symbol, timeframe and pattern. Archive hashes prove intact source bytes,
    not causality of Robot decisions or a cryptographic signature.
    """
    if setup_context.get("status") != "EXACT_D2_LINK":
        return setup_context
    setup = setup_context.get("setup")
    if not isinstance(setup, dict) or setup.get("origin") != "ROBOT":
        return setup_context
    candidate_id = setup.get("setup_id")
    if (not isinstance(candidate_id, str) or not candidate_id
            or len(candidate_id) > 128
            or type(opened_at_ms) is not int or opened_at_ms <= 0):
        return setup_context

    if setup.get("symbol") != symbol:
        return setup_context
    original = _verified_archive_geometry(
        candidate_id=candidate_id, symbol=symbol, timeframe=setup.get("timeframe"),
        pattern=setup.get("pattern"), opened_at_ms=opened_at_ms,
        linkage_basis="D2_SETUP_ID_EQUALS_ARCHIVED_CANDIDATE_ID",
    )
    if original is None:
        return setup_context
    return {**setup_context, "geometry_status": "ORIGINAL_ARCHIVE_HASH_VERIFIED",
            "original_geometry": original}


def _verified_archive_geometry(*, candidate_id, symbol, timeframe, pattern,
                               opened_at_ms, linkage_basis, signal_time_ms=None):
    if (not isinstance(candidate_id, str) or not 1 <= len(candidate_id) <= 128
            or not isinstance(timeframe, str) or not timeframe
            or not isinstance(pattern, str) or not pattern
            or type(opened_at_ms) is not int or opened_at_ms <= 0):
        return None
    # Reuse archive's existing original-image and canonical geometry checks.
    # Both only read files and never access live price, Robot, PAPER or MAIN.
    from signal_archive import load_frozen_signal_geometry, load_original_signal
    from signal_geometry_snapshot import validate_snapshot

    meta = load_original_signal([candidate_id])
    if meta is None:
        return None
    if (meta.get("candidate_id") != candidate_id
            or meta.get("symbol") != symbol
            or meta.get("timeframe") != timeframe
            or meta.get("pattern") != pattern):
        return None
    sent_ms = meta.get("sent_at_ms")
    if (type(sent_ms) is not int or sent_ms < 0 or sent_ms > opened_at_ms
            or (signal_time_ms is not None and not 0 <= signal_time_ms <= sent_ms)):
        return None

    frozen = load_frozen_signal_geometry(candidate_id)
    if frozen is None:
        return None
    try:
        _, digest = validate_snapshot(
            frozen, candidate_id=candidate_id,
            symbol=symbol, timeframe=timeframe,
        )
    except (ValueError, TypeError, KeyError):
        return None
    if digest != meta.get("geometry_sha256"):
        return None
    bars = frozen.get("bars")
    if (not isinstance(bars, list) or not bars
            or type(bars[-1].get("open_time_ms")) is not int
            or bars[-1]["open_time_ms"] > sent_ms):
        return None

    # Export observational geometry as-is. Do not mix with corrected owner
    # geometry, simulated Scanner lines, nor inferred decision chronology.
    return {
        "schema": "BYBITSCANNER_ARCHIVED_SIGNAL_GEOMETRY_V1",
        "source": "ORIGINAL_TELEGRAM_SIGNAL_ARCHIVE",
        "linkage_basis": linkage_basis,
        "integrity": "LOCAL_ARCHIVE_HASH_ONLY_NOT_CRYPTOGRAPHIC_PROOF",
        "signal_id": candidate_id,
        "sent_at_ms": sent_ms,
        "sha256": digest,
        "snapshot": frozen,
    }


def resolve_standalone_mirror_original(candidate_snapshot, *, symbol, side,
                                       entry_timeframe, opened_at_ms):
    """Resolve the exact breakout card from already hash-verified Robot terms.

    The breakout card may precede the later entry confirmation and have a
    different timeframe. This helper proves the archive, not episode ownership;
    its caller must separately establish the exact candidate/episode identity.
    """
    from mirror_levels.levels import level_identity, timeframe_ms
    from mirror_scanner import mirror_source_token

    try:
        if (candidate_snapshot["pattern"] != "MIRROR"
                or candidate_snapshot["symbol"] != symbol
                or candidate_snapshot["timeframe"] != entry_timeframe
                or type(opened_at_ms) is not int):
            return None
        terms = candidate_snapshot["mirror_entry"]
        level_id, level_tf = terms["level_id"], terms["level_timeframe"]
        source, pattern = terms["level_source"], terms["level_pattern"]
        level_side = terms["level_side"]
        confirmation = terms["confirmation"]
        breakout_close = terms["level_breakout_close_ms"]
        confirmation_open = confirmation["open_time_ms"]
        confirmation_close = confirmation["close_time_ms"]
        if (not isinstance(level_id, str)
                or not isinstance(level_tf, str)
                or level_side not in {"upper", "lower"}
                or side != ("SHORT" if level_side == "upper" else "LONG")
                or terms["direction"] != side
                or terms["level_breakout_direction"] != (
                    "UP" if level_side == "upper" else "DOWN")
                or source not in {"swing_zone", "pattern_boundary"}
                or (source == "swing_zone" and pattern is not None)
                or (source == "pattern_boundary" and (
                    not isinstance(pattern, str) or not pattern))
                or terms["source_timeframe"] != entry_timeframe
                or confirmation["timeframe"] != entry_timeframe
                or any(type(t) is not int for t in
                       (breakout_close, confirmation_open, confirmation_close))
                or not 0 < breakout_close <= confirmation_open < confirmation_close <= opened_at_ms
                or confirmation_close - confirmation_open != timeframe_ms(entry_timeframe)
                or terms["breakout_time_ms"] != confirmation_open):
            return None
        breakout_open = breakout_close - timeframe_ms(level_tf)
        if breakout_open < 0:
            return None
        archive_id = "mirror-origin:" + mirror_source_token(
            symbol, level_tf, level_id, "breakout", breakout_open,
        )
        original = _verified_archive_geometry(
            candidate_id=archive_id, symbol=symbol, timeframe=level_tf,
            pattern=pattern or "MIRROR", opened_at_ms=opened_at_ms,
            signal_time_ms=breakout_close,
            linkage_basis="EXACT_MIRROR_FROZEN_ENTRY_BREAKOUT_ARCHIVE",
        )
        if original is None:
            return None
        frozen = original["snapshot"]
        if (frozen["bars"][-1]["open_time_ms"] != breakout_open
                or frozen.get("mirror_origin") != {
                    "level_id": level_id, "source": source, "pattern": pattern,
                    "retest_confirmed": False,
                }):
            return None
        boundaries = [line for line in frozen["boundaries"]
                      if line["boundary_id"] == level_id]
        if len(boundaries) != 1 or boundaries[0]["kind"] not in {"ray", "horizontal-ray"}:
            return None
        anchors = [(a["bar_open_time_ms"], a["price"])
                   for a in boundaries[0]["anchors"]]
        if (source == "swing_zone" and boundaries[0]["kind"] != "horizontal-ray"
                or level_identity(symbol=symbol, timeframe=level_tf,
                                  source=source, pattern=pattern, side=level_side,
                                  anchors=anchors) != level_id):
            return None
        return original
    except (KeyError, TypeError, ValueError, AttributeError, ArithmeticError, IndexError):
        return None


def _exact_candidate_proof(snapshot, projection, d2_context):
    """Independent observational archive proof, never a D2 setup or decisions.

    The caller has already authorized and projected this exact closed episode
    from the same PAPER snapshot. Only autonomous Robot episodes qualify.
    An actual conflicting or unreadable D2 link is not treated as absent.
    """
    from .wedge_lineage import attach_verified_wedge_signals
    from .robot_pattern_lineage import attach_verified_robot_pattern_signals

    if (d2_context.get("status") not in {"D2_STORE_ABSENT", "NO_EXACT_EPISODE_LINK"}
            or projection.get("account_id") != "paper"
            or projection.get("owner") != "ROBOT" or projection.get("cohort") != "ROBOT"
            or projection.get("source_revision") != getattr(snapshot, "source_revision", None)
            or getattr(snapshot, "wedge_evidence", None) is None):
        return None
    row = {**projection, "execution_count": len(projection["execution_allocations"])}
    report = {"account_id": "paper", "owner": "ROBOT",
              "source_revision": snapshot.source_revision, "closed_episodes": [row]}
    report = attach_verified_wedge_signals(snapshot, report)
    report = attach_verified_robot_pattern_signals(snapshot, report)
    proof = report["closed_episodes"][0].get("verified_signal")
    if (not isinstance(proof, dict) or proof.get("status") != "PROVEN"
            or proof.get("trade_episode_id") != projection["trade_episode_id"]
            or proof.get("source_revision") != snapshot.source_revision
            or proof.get("evidence_scope") not in {
                "EXACT_WEDGE_CANDIDATE_ENTRY_ORDER_EXECUTION_EPISODE",
                "EXACT_ROBOT_CANDIDATE_ENTRY_ORDER_EXECUTION_EPISODE"}):
        return None
    return proof


def project_exact_box_plan_geometry(snapshot, projection, d2_context):
    """Read-only planned anchors/grid, NOT an original Telegram archive."""
    evidence = getattr(snapshot, "wedge_evidence", None)
    if not isinstance(evidence, dict) or not evidence.get("box_handoffs"):
        return None
    proof = _exact_candidate_proof(snapshot, projection, d2_context)
    if proof is None or proof.get("pattern") != "IKIGAI_BOX":
        return None
    links = [link for link in evidence["box_handoffs"]
             if link.get("robot_candidate_id") == proof.get("candidate_id")]
    if len(links) != 1:
        return None
    link = links[0]
    frozen = link.get("frozen_plan")
    if not isinstance(frozen, dict):
        return None
    identity = frozen["identity"]
    if (identity["symbol"] != projection["symbol"]
            or identity["direction"] != projection["side"]
            or identity["timeframe"] not in {"1", "5"}
            or proof["source_timeframe"] not in {
                identity["timeframe"], identity["timeframe"] + "m"}
            or frozen["decision_time_ms"] > projection["opened_at_ms"]):
        return None
    plan = {
        "schema": "BYBITSCANNER_FROZEN_BOX_PLAN_GEOMETRY_V1",
        "source": "VERIFIED_DURABLE_BOX_PLAN_NOT_ORIGINAL_ARCHIVE",
        "trade_episode_id": projection["trade_episode_id"],
        "source_revision": snapshot.source_revision,
        "source_candidate_id": link["source_candidate_id"],
        "robot_candidate_id": link["robot_candidate_id"],
        "symbol": identity["symbol"], "side": identity["direction"],
        "timeframe": identity["timeframe"], **{
            key: frozen[key] for key in (
                "source_snapshot_sha256", "decision_time_ms", "anchors",
                "fibonacci", "limit_prices",
            )
        },
        "a_time_ms": identity["a_time_ms"], "b_time_ms": identity["b_time_ms"],
    }
    original = _verified_box_original_geometry(
        evidence, plan, opened_at_ms=projection["opened_at_ms"],
    )
    if original is not None:
        plan["original_geometry"] = original
    return plan


def _verified_box_original_geometry(evidence, plan, *, opened_at_ms):
    """Resolve the historical image-only Box handle to one intact source.

    The abbreviated Telegram handle must be unique among all PAPER candidates,
    not merely the subset that has executed. Match the original archive using
    the existing bounded identical-image/text lookup; then compare the native
    anchors and decision candle to the already verified durable plan.
    """
    from terminal.application.robot_admission import box_plan_admission_handle
    from signal_archive import load_original_signal, find_unique_legacy_frozen_source_id
    from signal_geometry_snapshot import validate_box_plan_original

    try:
        source = plan["source_candidate_id"]
        handle = box_plan_admission_handle(source)
        matches = [
            row["candidate_id"] for row in evidence["candidates"]
            if row.get("trading_account_id") == "paper"
            and isinstance(row.get("candidate_id"), str)
            and row["candidate_id"].startswith("box-plan-" + handle.removeprefix("bp-"))
        ]
        if matches != [source]:
            return None
        card = load_original_signal([handle])
        if (card is None or card.get("candidate_id") != handle
                or card.get("symbol") != plan["symbol"]
                or card.get("timeframe") != plan["timeframe"]
                or card.get("pattern") != "Ikigai Box"
                or type(card.get("sent_at_ms")) is not int
                or not plan["decision_time_ms"] <= card["sent_at_ms"] <= opened_at_ms):
            return None
        source_id = find_unique_legacy_frozen_source_id(card)
        if source_id is None:
            return None
        original = _verified_archive_geometry(
            candidate_id=source_id, symbol=plan["symbol"], timeframe=plan["timeframe"],
            pattern="Ikigai Box", opened_at_ms=card["sent_at_ms"],
            signal_time_ms=plan["decision_time_ms"],
            linkage_basis="EXACT_BOX_PLAN_HANDLE_ORIGINAL_ARCHIVE",
        )
        if original is None or not validate_box_plan_original(
            plan, original, opened_at_ms=opened_at_ms,
        ):
            return None
        return original
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def project_exact_candidate_archive_geometry(snapshot, projection, d2_context):
    """Exact archived signal only; no fabricated geometry or D2 link."""
    proof = _exact_candidate_proof(snapshot, projection, d2_context)
    if proof is None:
        return None
    candidate_id = proof.get("candidate_id")
    trades = [t for t in snapshot.wedge_evidence["trades"]
              if t.get("trading_account_id") == "paper"
              and t.get("candidate_id") == candidate_id]
    if len(trades) != 1:
        return None
    trade = trades[0]
    signal_time_ms = trade.get("signal_time_ms")
    if (type(signal_time_ms) is not int or signal_time_ms < 0
            or trade.get("symbol") != projection["symbol"]
            or trade.get("direction") != projection["side"]
            or trade.get("pattern") != proof.get("pattern")
            or trade.get("source_timeframe") != proof.get("source_timeframe")):
        return None
    geometry = _verified_archive_geometry(
        candidate_id=candidate_id, symbol=projection["symbol"],
        timeframe=proof.get("source_timeframe"), pattern=proof.get("pattern"),
        opened_at_ms=projection["opened_at_ms"], signal_time_ms=signal_time_ms,
        linkage_basis="EXACT_ROBOT_CANDIDATE_ENTRY_ORDER_EXECUTION_EPISODE",
    )
    if geometry is None:
        return None
    return {"verified_signal": proof, "signal_time_ms": signal_time_ms,
            "geometry": geometry}


def project_exact_mirror_original_geometry(snapshot, projection, d2_context):
    """Separate optional proof: the breakout archive is not the entry candidate.

    The caller exports this under a new optional field so an older importer
    never mistakes a different archive ID/timeframe for the entry candidate.
    """
    proof = _exact_candidate_proof(snapshot, projection, d2_context)
    if proof is None or proof.get("pattern") != "MIRROR":
        return None
    evidence = snapshot.wedge_evidence
    matches = [
        row for row in evidence.get("mirror_candidate_snapshots", ())
        if row.get("candidate_id") == proof.get("candidate_id")
    ]
    if len(matches) != 1 or matches[0].get("symbol") != projection["symbol"]:
        return None
    record = matches[0]
    frozen = record["signal_snapshot"]
    entry_tf = frozen.get("timeframe")
    if (not isinstance(entry_tf, str) or proof.get("source_timeframe") not in
            {entry_tf, entry_tf + "m"}):
        return None
    original = resolve_standalone_mirror_original(
        frozen, symbol=projection["symbol"], side=projection["side"],
        entry_timeframe=entry_tf, opened_at_ms=projection["opened_at_ms"],
    )
    if original is None:
        return None
    terms = frozen["mirror_entry"]
    return {
        "verified_signal": proof,
        "signal_time_ms": terms["level_breakout_close_ms"],
        "geometry": original,
        "mirror_lineage": {
            "candidate_snapshot_sha256": record["snapshot_sha256"],
            "level_id": terms["level_id"],
            "level_timeframe": terms["level_timeframe"],
            "entry_timeframe": entry_tf,
            "confirmation_open_ms": terms["confirmation"]["open_time_ms"],
            "confirmation_close_ms": terms["confirmation"]["close_time_ms"],
        },
    }


def project_wedge_revision_history(database_path, projection):
    """Expose recorded geometry events on the existing exact episode facts path.

    This is observational geometry, not a D2 strategy decision, simulated
    fill, or inferred Robot lifecycle action. Missing/invalid evidence never
    suppresses the independently verified execution facts.
    """
    if (projection.get("account_id") != "paper"
            or projection.get("owner") != "ROBOT"
            or projection.get("cohort") != "ROBOT"):
        return None
    original = (projection.get("candidate_geometry") or {}).get("geometry")
    if original is None:
        original = (projection.get("setup_context") or {}).get("original_geometry")
    return project_source_wedge_revisions(
        database_path, original, symbol=projection.get("symbol"),
        side=projection.get("side"), through_ms=projection.get("closed_at_ms"),
    )


def project_source_wedge_revisions(database_path, original, *, symbol, side, through_ms):
    """Same observational history for exact archive and authorized owner chart."""
    from geometry.wedge_revision_journal import load_revisions
    from decimal import Decimal
    import sqlite3

    try:
        if not isinstance(original, dict) or type(through_ms) is not int:
            return None
        source = original["snapshot"]
        candidate_id, digest = original["signal_id"], original["sha256"]
        if (source["signal_id"] != candidate_id
                or source["symbol"] != symbol):
            return None
        interval = {"1": 60000, "5": 300000}.get(source["timeframe"])
        family = {"LONG": "falling", "SHORT": "rising"}.get(side)
        if interval is None or family is None:
            return None
        seed = {"candidate_id": candidate_id, "source_geometry_sha256": digest}
        records = load_revisions(database_path, seed)
        if not records:
            return None
        strict = "upper" if family == "falling" else "lower"
        opposite = "lower" if strict == "upper" else "upper"
        boundaries = {b["boundary_id"]: b for b in source["boundaries"]}
        if any(boundaries[side]["kind"] != "ray" for side in (strict, opposite)):
            return None
        first_bar = source["bars"][0]["open_time_ms"]

        def anchors(line):
            a, b = line["anchor_index"], line["second_index"]
            p, q = Decimal(str(line["anchor_price"])), Decimal(str(line["second_price"]))
            if (type(a) is not int or type(b) is not int or not 0 <= a < b
                    or not p.is_finite() or not q.is_finite() or min(p,q) <= 0):
                raise ValueError("invalid revision anchors")
            return [{"bar_open_time_ms": first_bar+i*interval, "price": float(price)}
                    for i,price in ((a,p),(b,q))]

        previous = boundaries[strict]["anchors"]
        opposite_anchors = boundaries[opposite]["anchors"]
        prior_ms = -1
        previous_control = None
        events = []
        for n, record in enumerate(records, 1):
            at = record["event_time_ms"]
            if (record["revision"] != n or record["event"] != "Паттерн перестроен"
                    or record["candidate_id"] != candidate_id
                    or record["source_geometry_sha256"] != digest
                    or record["symbol"] != symbol
                    or record["family"] != family or record["timeframe_ms"] != interval
                    or type(at) is not int or at < prior_ms
                    or record["episode_start_ms"] != first_bar+record["episode_start"]*interval
                    or anchors(record["previous_strict_line"]) != previous
                    or anchors(record["opposite_line"]) != opposite_anchors
                    or (previous_control is not None
                        and record["previous_control_anchor"] != previous_control)):
                return None
            current = anchors(record["strict_line"])
            if current == previous or current[0] != previous[0] or current[-1]["bar_open_time_ms"] >= at:
                return None
            if at > through_ms:
                break
            events.append({
                **record,
                "previous_boundary": {"boundary_id": strict, "kind": "ray", "anchors": previous},
                "current_boundary": {"boundary_id": strict, "kind": "ray", "anchors": current},
            })
            previous, prior_ms = current, at
            previous_control = record["control_anchor"]
        if not events:
            return None
        return {"schema": "BYBITSCANNER_WEDGE_GEOMETRY_REVISIONS_V1",
                "source": "ROBOT_OBSERVED_PUBLIC_TRADES",
                "coverage": "LOCAL_OBSERVATION_NOT_COMPLETE_EXCHANGE_TAPE",
                "candidate_id": candidate_id, "source_geometry_sha256": digest,
                "events": events}
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError, ArithmeticError):
        return None
