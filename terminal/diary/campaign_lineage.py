"""Fail-closed, read-only proof of Robot campaign -> Trading Diary episode lineage.

This projector is deliberately NOT a public replay endpoint. Its inputs must come
from one read-only PAPER SQLite snapshot together with the reconstructed Diary
episodes. In particular, an order controller, a symbol or matching timestamps
alone are never evidence of a campaign member. Durable Box entry ownership
and the existing exact non-Box Diary proof for MIRROR/L-shape are supported.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation

from terminal.diary.models import AllocationRole
from terminal.diary.scoped_statistics_reporter import PaperSourceSnapshot
from terminal.domain.models import Origin


class CampaignLineageUnproven(ValueError):
    """No complete, exact-ID mapping to immutable executions was established."""


def _deny(code: str) -> None:
    raise CampaignLineageUnproven(code)


def _one(rows: Sequence[Mapping[str, object]], code: str) -> Mapping[str, object]:
    if len(rows) != 1:
        _deny(code)
    return rows[0]


def prove_robot_campaign_episodes(
    snapshot: PaperSourceSnapshot, *, account_id: str,
    trade_episode_id: str, source_revision: int,
    campaign: Mapping[str, object],
    attempts: Sequence[Mapping[str, object]],
    trades: Sequence[Mapping[str, object]],
    entry_ownership: Sequence[Mapping[str, object]],
    obligations: Sequence[Mapping[str, object]],
    allow_observed_prefix: bool = False,
) -> dict[str, object]:
    """Prove a CLOSED campaign, or an explicitly nonterminal observed prefix.

    The default complete-campaign contract is unchanged. An observed prefix
    requires every recorded attempt to have its exact closed episode, not just
    the selected trade. Its schema does not attest campaign terminality.

    Does not fetch candles, invent historical decisions, infer a trade from ticker
    proximity, or change any PAPER/Robot state. The caller MUST load every
    argument from the same read-only database transaction. A missing or ambiguous
    join is a hard refusal, not a partial campaign.
    """
    if account_id != "paper" or not isinstance(trade_episode_id, str):
        _deny("campaign_paper_scope_required")
    if type(source_revision) is not int or source_revision != snapshot.source_revision:
        _deny("campaign_source_revision_changed")
    if (campaign.get("trading_account_id") != account_id
            or not isinstance(campaign.get("campaign_id"), str)
            or not campaign["campaign_id"]
            or campaign.get("direction") not in {"LONG", "SHORT"}
            or not isinstance(campaign.get("symbol"), str)):
        _deny("campaign_identity_unproven")
    if not attempts or len(attempts) > 3:
        _deny("campaign_attempts_unproven")

    ordered = sorted(attempts, key=lambda a: a.get("attempt_index", 0)
                     if type(a.get("attempt_index")) is int else -1)
    candidates: set[str] = set()
    for index, attempt in enumerate(ordered, 1):
        candidate = attempt.get("candidate_id")
        if (attempt.get("trading_account_id") != account_id
                or attempt.get("campaign_id") != campaign["campaign_id"]
                or type(attempt.get("attempt_index")) is not int
                or attempt["attempt_index"] != index
                or not isinstance(candidate, str) or not candidate
                or candidate in candidates):
            _deny("campaign_attempt_chain_unproven")
        candidates.add(candidate)
    if ordered[0]["candidate_id"] != campaign.get("first_candidate_id"):
        _deny("campaign_first_candidate_mismatch")
    if len(trades) != len(ordered):
        _deny("campaign_trade_count_mismatch")

    execution_by_id: dict[str, object] = {}
    for execution in snapshot.executions:
        if execution.dedup_key.trading_account_id.value != account_id:
            _deny("campaign_cross_account_execution")
        key = execution.dedup_key.exec_id.value
        if key in execution_by_id:
            _deny("campaign_duplicate_execution")
        execution_by_id[key] = execution

    mapped: list[dict[str, object]] = []
    seen_episodes: set[str] = set()
    previous_stop_exec: str | None = None
    previous_exit_at: int | None = None
    previous_winner: str | None = None
    used_native_entry = False

    for index, attempt in enumerate(ordered, 1):
        candidate = attempt["candidate_id"]
        trade = _one([t for t in trades if t.get("candidate_id") == candidate],
                     "campaign_trade_missing_or_ambiguous")
        if (trade.get("trading_account_id") != account_id
                or trade.get("symbol") != campaign["symbol"]
                or trade.get("direction") != campaign["direction"]
                or not isinstance(trade.get("trade_id"), str)
                or not trade["trade_id"]
                or not isinstance(trade.get("pattern"), str)
                or not 1 <= len(trade["pattern"]) <= 128
                or not isinstance(trade.get("source_timeframe"), str)
                or not 1 <= len(trade["source_timeframe"]) <= 20
                or type(trade.get("signal_time_ms")) is not int
                or type(trade.get("entry_time_ms")) is not int
                or type(trade.get("exit_time_ms")) is not int
                or not (0 <= trade["signal_time_ms"] <= trade["entry_time_ms"]
                        <= trade["exit_time_ms"])):
            _deny("campaign_robot_trade_unproven")
        if index > 1:
            if (previous_winner != "STOP"
                    or attempt.get("previous_stop_exec_id") != previous_stop_exec):
                _deny("campaign_stop_reentry_not_proven")
        elif attempt.get("previous_stop_exec_id") is not None:
            _deny("campaign_initial_attempt_has_stop")
        if previous_exit_at is not None and trade["entry_time_ms"] <= previous_exit_at:
            _deny("campaign_attempts_overlap")

        owned_orders = {
            row["order_id"] for row in entry_ownership
            if row.get("candidate_id") == candidate
            and row.get("trading_account_id") == account_id
            and row.get("role") == "ENTRY"
            and isinstance(row.get("order_id"), str)
        }
        if not owned_orders:
            _deny("campaign_exact_entry_ownership_missing")
        # Ownership conflicts must not disappear when selecting one campaign.
        owners = {}
        for row in entry_ownership:
            if (row.get("trading_account_id") == account_id and row.get("role") == "ENTRY"
                    and row.get("order_id") in owned_orders):
                owners.setdefault(row["order_id"], set()).add(row.get("candidate_id"))
        winner = _one([
            row for row in obligations
            if row.get("trade_id") == trade["trade_id"]
            and row.get("trading_account_id") == account_id
            and row.get("status") == "RESOLVED"
            and row.get("winning_leg") in {"STOP", "TAKE"}
        ], "campaign_resolved_exit_missing_or_ambiguous")
        exit_exec_id, exit_order_id = winner.get("exec_id"), winner.get("order_id")
        if not isinstance(exit_exec_id, str) or not isinstance(exit_order_id, str):
            _deny("campaign_exit_identity_missing")
        exit_execution = execution_by_id.get(exit_exec_id)
        if (exit_execution is None or exit_execution.order_id.value != exit_order_id
                or exit_execution.exchange_timestamp_ms != trade["exit_time_ms"]
                or trade.get("exit_reason") != winner["winning_leg"]):
            _deny("campaign_exit_execution_mismatch")
        eligible = []
        for episode in snapshot.episodes:
            if (episode.closed_at_ms is None or episode.position_key.trading_account_id.value != account_id
                    or episode.position_key.symbol.value != campaign["symbol"]
                    or episode.side.value.upper() != campaign["direction"]):
                continue
            alloc = episode.allocations
            if not alloc or alloc[-1].role is not AllocationRole.CLOSE:
                continue
            if alloc[-1].execution_key.exec_id.value != exit_exec_id:
                continue
            if not all(snapshot.origins.get(a.execution_key) is Origin.ROBOT for a in alloc):
                continue
            if any(a.role not in {AllocationRole.OPEN, AllocationRole.INCREASE, AllocationRole.CLOSE}
                   for a in alloc):
                continue
            open_allocations = alloc[:-1]
            if not open_allocations or open_allocations[0].role is not AllocationRole.OPEN:
                continue
            if any(a.role not in {AllocationRole.OPEN, AllocationRole.INCREASE}
                   or execution_by_id.get(a.execution_key.exec_id.value) is None
                   or owners.get(execution_by_id[a.execution_key.exec_id.value].order_id.value)
                      != {candidate}
                   for a in open_allocations):
                continue
            if (episode.closed_at_ms != exit_execution.exchange_timestamp_ms
                    or episode.opened_at_ms != trade["entry_time_ms"]):
                continue
            # A closing fill may reverse a position: the Diary then allocates
            # only part of that execution to this episode. Such a fill must
            # not certify a completed Robot STOP/TAKE campaign. Require exact
            # immutable quantity, fee and time for every allocation instead.
            if any(
                (execution_by_id.get(item.execution_key.exec_id.value) is None
                 or execution_by_id[item.execution_key.exec_id.value].quantity.value != item.quantity
                 or execution_by_id[item.execution_key.exec_id.value].fee != item.fee
                 or execution_by_id[item.execution_key.exec_id.value].exchange_timestamp_ms
                    != item.occurred_at_ms)
                for item in alloc
            ):
                continue
            eligible.append(episode)
        episode = _one(eligible, "campaign_episode_link_missing_or_ambiguous")
        actual_open_orders = {
            execution_by_id[a.execution_key.exec_id.value].order_id.value
            for a in episode.allocations
            if a.role in {AllocationRole.OPEN, AllocationRole.INCREASE}
        }
        used_native_entry = used_native_entry or any(
            row.get("candidate_id") == candidate
            and row.get("order_id") in actual_open_orders
            and row.get("proof") == "EXACT_DIARY_NATIVE_ENTRY"
            for row in entry_ownership
        )
        episode_id = episode.trade_episode_id.value
        if episode_id in seen_episodes:
            _deny("campaign_episode_reused")
        seen_episodes.add(episode_id)
        # Preserve full exact-Decimal execution provenance in the hashed
        # result; neither an aggregate PnL nor a ticker/time match is enough.
        allocations = []
        for allocation in episode.allocations:
            execution = execution_by_id[allocation.execution_key.exec_id.value]
            allocations.append({
                "execution_id": execution.dedup_key.exec_id.value,
                "order_id": execution.order_id.value,
                "order_side": execution.side.value,
                "execution_price": str(execution.price.value),
                "allocated_quantity": str(allocation.quantity),
                "allocated_fee": str(allocation.fee),
                "occurred_at_ms": allocation.occurred_at_ms,
                "allocation_role": allocation.role.value,
                "controller": "ROBOT",
            })
        mapped.append({
            "attempt_index": index,
            "candidate_id": candidate,
            "robot_trade_id": trade["trade_id"],
            "trade_episode_id": episode_id,
            "signal_time_ms": trade["signal_time_ms"],
            "signal_pattern": trade["pattern"],
            "signal_timeframe": trade["source_timeframe"],
            "signal_provenance": "DURABLE_ROBOT_TRADE_METADATA_NOT_ORIGINAL_GEOMETRY",
            "opened_at_ms": episode.opened_at_ms,
            "closed_at_ms": episode.closed_at_ms,
            "exit_reason": winner["winning_leg"],
            "exit_execution_id": exit_exec_id,
            "realized_price_pnl_usdt": str(episode.realized_price_pnl),
            "known_execution_fees_usdt": str(episode.execution_fees),
            "pnl_usdt": str(episode.realized_price_pnl - episode.execution_fees),
            "execution_allocations": allocations,
        })
        previous_stop_exec = exit_exec_id
        previous_winner = winner["winning_leg"]
        previous_exit_at = episode.closed_at_ms
    if trade_episode_id not in seen_episodes:
        _deny("campaign_requested_episode_not_linked")
    # A resolved STOP at attempts 1/2 does not prove that the campaign cannot
    # re-enter later. A TAKE or the durable three-attempt maximum is terminal.
    terminal = previous_winner == "TAKE" or len(ordered) == 3
    if not terminal and not allow_observed_prefix:
        _deny("campaign_terminal_state_unproven")
    if any(row.get("candidate_id") not in candidates for row in trades):
        _deny("campaign_foreign_trade")
    result: dict[str, object] = {
        "schema": ("BYBITSCANNER_PAPER_CAMPAIGN_LINEAGE_V1" if terminal else
                   "BYBITSCANNER_PAPER_CAMPAIGN_OBSERVED_PREFIX_V1"),
        "namespace": "PAPER_READ_ONLY",
        "account_id": account_id,
        "source_revision": source_revision,
        "campaign_id": campaign["campaign_id"],
        "symbol": campaign["symbol"],
        "direction": campaign["direction"],
        "trade_episodes": mapped,
        "evidence_scope": (
            "EXACT_ROBOT_CANDIDATE_ENTRY_AND_RESOLVED_PROTECTION_EXIT"
            if used_native_entry else "EXACT_ROBOT_CANDIDATE_BOX_ENTRY_AND_RESOLVED_PROTECTION_EXIT"
        ),
        "decisions_coverage": "NOT_PROVIDED",
        "market_candles_coverage": "NOT_PROVIDED",
    }
    if not terminal:
        result["campaign_terminal_state"] = "UNPROVEN"
        result["attempt_coverage"] = "ALL_RECORDED_ATTEMPTS_PROVEN_AT_SOURCE_REVISION"
    # SHA-256 detects a changed serialization. It is NOT origin authentication.
    result["source_sha256"] = hashlib.sha256(json.dumps(
        result, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    return result



def _campaign_entry_ownership(evidence: Mapping[str, Sequence[Mapping[str, object]]]):
    """Resolve plan-owned ENTRY rows only using the verified immutable handoff.

    Both candidate histories must be unambiguous in the same source snapshot.
    A raw plan identifier alone is never treated as proof of the Robot clone.
    """
    attempts = [a.get("candidate_id") for a in evidence["attempts"]
                if a.get("trading_account_id") == "paper"]
    trades = [t.get("candidate_id") for t in evidence["trades"]
              if t.get("trading_account_id") == "paper"]
    links = evidence.get("box_handoffs", ())
    aliases = {}
    for link in links:
        source = link.get("source_candidate_id")
        robot = link.get("robot_candidate_id")
        if (not isinstance(source, str) or not source.startswith("box-plan-")
                or robot != "box-robot-" + source.removeprefix("box-plan-")
                or sum(other.get("source_candidate_id") == source for other in links) != 1
                or sum(other.get("robot_candidate_id") == robot for other in links) != 1
                or source in attempts or source in trades
                or attempts.count(robot) != 1 or trades.count(robot) != 1):
            continue
        aliases[source] = robot
    return tuple(
        {**row, "candidate_id": aliases[row["candidate_id"]]}
        if (row.get("trading_account_id") == "paper" and row.get("role") == "ENTRY"
            and row.get("candidate_id") in aliases)
        else row
        for row in evidence["entry_ownership"]
    )


def _native_campaign_entries(snapshot: PaperSourceSnapshot, episodes):
    """Reuse the existing exact Diary proof on only the relevant closed episodes."""
    from terminal.diary.robot_pattern_lineage import attach_verified_robot_pattern_signals

    rows = [
        dict(trade_episode_id=e.trade_episode_id.value, cohort="ROBOT",
             symbol=e.position_key.symbol.value, side=e.side.value.upper(),
             opened_at_ms=e.opened_at_ms, closed_at_ms=e.closed_at_ms,
             execution_count=len(e.allocations),
             pnl_usdt=str(e.realized_price_pnl - e.execution_fees))
        for e in episodes
    ]
    report = attach_verified_robot_pattern_signals(snapshot, {
        "account_id": "paper", "owner": "ROBOT",
        "source_revision": snapshot.source_revision, "closed_episodes": rows,
    })
    proof_by_episode = {
        row["trade_episode_id"]: row["verified_signal"]["candidate_id"]
        for row in report["closed_episodes"]
        if row.get("verified_signal", {}).get("status") == "PROVEN"
        and row["verified_signal"].get("pattern") in {"MIRROR", "L-shape"}
    }
    fills = {item.dedup_key: item for item in snapshot.executions}
    return tuple(
        dict(trading_account_id="paper", candidate_id=proof_by_episode[e.trade_episode_id.value],
             order_id=fills[a.execution_key].order_id.value, role="ENTRY",
             proof="EXACT_DIARY_NATIVE_ENTRY")
        for e in episodes if e.trade_episode_id.value in proof_by_episode
        for a in e.allocations if a.role in {AllocationRole.OPEN, AllocationRole.INCREASE}
    )


def project_selected_paper_campaign(
    snapshot: PaperSourceSnapshot, *, account_id: str, owner: str,
    trade_episode_id: str, source_revision: int,
    allow_observed_prefix: bool = False,
) -> dict[str, object]:
    """Resolve a selected episode; default requires a proven closed campaign.

    Durable Box ownership and exact existing Diary MIRROR/L-shape entry proofs
    are supported. Missing campaign or other strategy provenance stays unavailable,
    rather than grouping all same-ticker episodes into one replay.
    """
    if account_id != "paper" or owner != "ROBOT":
        _deny("campaign_robot_paper_scope_required")
    if type(source_revision) is not int or source_revision != snapshot.source_revision:
        _deny("campaign_source_revision_changed")
    evidence = snapshot.campaign_evidence
    required = {"campaigns", "attempts", "trades", "entry_ownership", "obligations"}
    if evidence is None or not required <= set(evidence) <= required | {"box_handoffs"}:
        _deny("campaign_source_evidence_unavailable")
    entry_ownership = _campaign_entry_ownership(evidence)
    selected = _one(
        [episode for episode in snapshot.episodes
         if episode.trade_episode_id.value == trade_episode_id],
        "campaign_selected_episode_unavailable",
    )
    if selected.closed_at_ms is None:
        _deny("campaign_selected_episode_not_closed")
    entry_ownership += _native_campaign_entries(snapshot, [selected])
    # This exact entry order is the only identity key used to discover the
    # campaign. Symbol/timing proximity never creates membership.
    execution_by_id = {
        item.dedup_key.exec_id.value: item for item in snapshot.executions
        if item.dedup_key.trading_account_id.value == "paper"
    }
    opening_order_ids = {
        execution_by_id[allocation.execution_key.exec_id.value].order_id.value
        for allocation in selected.allocations
        if allocation.role in {AllocationRole.OPEN, AllocationRole.INCREASE}
        and allocation.execution_key.exec_id.value in execution_by_id
    }
    if not opening_order_ids:
        _deny("campaign_selected_entry_missing")
    candidates = {
        row["candidate_id"] for row in entry_ownership
        if row.get("trading_account_id") == "paper"
        and row.get("role") == "ENTRY"
        and row.get("order_id") in opening_order_ids
    }
    candidate = _one([{"id": x} for x in candidates],
                     "campaign_entry_candidate_missing_or_ambiguous")["id"]
    attempt = _one([
        row for row in evidence["attempts"] if row.get("candidate_id") == candidate
        and row.get("trading_account_id") == "paper"
    ], "campaign_selected_attempt_unproven")
    campaign = _one([
        row for row in evidence["campaigns"]
        if row.get("campaign_id") == attempt.get("campaign_id")
        and row.get("trading_account_id") == "paper"
    ], "campaign_selected_campaign_unproven")
    attempts = [
        row for row in evidence["attempts"]
        if row.get("campaign_id") == campaign["campaign_id"]
        and row.get("trading_account_id") == "paper"
    ]
    candidate_ids = {row.get("candidate_id") for row in attempts}
    trades = [
        row for row in evidence["trades"]
        if row.get("candidate_id") in candidate_ids
        and row.get("trading_account_id") == "paper"
    ]
    trade_ids = {row.get("trade_id") for row in trades}
    obligations = [
        row for row in evidence["obligations"]
        if row.get("trade_id") in trade_ids and row.get("trading_account_id") == "paper"
    ]
    # Identify other attempts by resolved exit execution, never symbol/time proximity.
    exit_ids = {row.get("exec_id") for row in obligations
                if row.get("status") == "RESOLVED" and row.get("winning_leg") in {"STOP", "TAKE"}}
    related = [
        e for e in snapshot.episodes
        if e.trade_episode_id.value != trade_episode_id and e.closed_at_ms is not None
        and e.position_key.trading_account_id.value == "paper"
        and e.allocations and e.allocations[-1].execution_key.exec_id.value in exit_ids
    ]
    entry_ownership += _native_campaign_entries(snapshot, related)
    return prove_robot_campaign_episodes(
        snapshot, account_id=account_id, trade_episode_id=trade_episode_id,
        source_revision=source_revision, campaign=campaign, attempts=attempts,
        trades=trades,
        entry_ownership=entry_ownership,
        obligations=obligations,
        allow_observed_prefix=allow_observed_prefix,
    )


def project_selected_campaign_context(snapshot: PaperSourceSnapshot, projection: Mapping[str, object]):
    """Optional exact selected-attempt metadata for the existing episode export.

    A prefix is not a final campaign total. Do not copy other episodes' fills
    into a single-episode export, infer reentry refusals, or hide valid fills
    when additional campaign proof is absent.
    """
    if (projection.get("account_id") != "paper" or projection.get("owner") != "ROBOT"
            or projection.get("cohort") != "ROBOT"
            or getattr(snapshot, "campaign_evidence", None) is None):
        return None
    try:
        campaign = project_selected_paper_campaign(
            snapshot, account_id="paper", owner="ROBOT",
            trade_episode_id=projection["trade_episode_id"],
            source_revision=projection["source_revision"],
            allow_observed_prefix=True,
        )
        selected = _one([
            row for row in campaign["trade_episodes"]
            if row["trade_episode_id"] == projection["trade_episode_id"]
        ], "campaign_requested_episode_not_linked")
    except CampaignLineageUnproven:
        return None
    if (campaign["symbol"] != projection.get("symbol")
            or campaign["direction"] != projection.get("side")
            or any(selected[key] != projection.get(key) for key in (
                "opened_at_ms", "closed_at_ms", "pnl_usdt", "execution_allocations",
                "realized_price_pnl_usdt", "known_execution_fees_usdt",
            ))):
        return None
    # Only the winning, resolved protection trigger is proven. Its price
    # is not the closing fill price or evidence of earlier active levels.
    trigger = {}
    matching = [
        row for row in snapshot.campaign_evidence["obligations"]
        if row.get("trading_account_id") == "paper"
        and row.get("trade_id") == selected["robot_trade_id"]
        and row.get("symbol") == campaign["symbol"]
        and row.get("status") == "RESOLVED"
        and row.get("winning_leg") == selected["exit_reason"]
        and row.get("exec_id") == selected["exit_execution_id"]
        and row.get("order_id") == selected["execution_allocations"][-1]["order_id"]
    ]
    if len(matching) == 1:
        price = matching[0].get("trigger_price")
        if isinstance(price, str) and 0 < len(price) <= 100:
            try:
                value = Decimal(price)
                if value.is_finite() and value > 0:
                    trigger["exit_trigger_price"] = price
            except InvalidOperation:
                pass
    return {
        **trigger,
        "schema": "BYBITSCANNER_PAPER_EPISODE_CAMPAIGN_CONTEXT_V1",
        "source": "EXACT_ROBOT_CAMPAIGN_ENTRY_AND_RESOLVED_PROTECTION_EXIT",
        "source_revision": campaign["source_revision"],
        "trade_episode_id": selected["trade_episode_id"],
        "campaign_id": campaign["campaign_id"],
        "candidate_id": selected["candidate_id"],
        "attempt_index": selected["attempt_index"],
        "signal_time_ms": selected["signal_time_ms"],
        "signal_pattern": selected["signal_pattern"],
        "signal_timeframe": selected["signal_timeframe"],
        "exit_reason": selected["exit_reason"],
        "exit_execution_id": selected["exit_execution_id"],
        "recorded_attempts": len(campaign["trade_episodes"]),
        "campaign_terminal_state": (
            "PROVEN" if campaign["schema"] == "BYBITSCANNER_PAPER_CAMPAIGN_LINEAGE_V1"
            else "UNPROVEN"
        ),
        "decisions_coverage": "NOT_PROVIDED",
    }
