"""Verified, opt-in frozen MIRROR/L-shape/Wedge/Box reentry facts.

Only a caller in canonical Robot Admission may turn the pure evidence into
an attempt reservation. No second order or financial journal is introduced.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
import hashlib
import json
from typing import Mapping, Any

import robot_l_shape
import robot_state_machine
from robot_entry_flow_evidence import (
    CandidateBoundFlowEvidence, PatternImpulseTimingResearch,
    observe_post_breakout_impulse_timing,
)
from scanner_geometry_cursor import CURSOR_VERSION
from terminal.application.robot_reentry_thesis import verified_same_thesis
from terminal.application.robot_admission import RobotReentryAdmissionRequest
from terminal.application.robot_portfolio import RO_USDT
from terminal.domain.models import TradingAccountId, Symbol
from terminal.persistence.sqlite_store import SQLiteStore, PersistenceError


# Conservative adverse execution allowance ON TOP of the already charged
# two-sided PAPER maker/taker fee; this is a risk reservation, not fill PnL.
REENTRY_ADVERSE_SLIPPAGE_FRACTION = Decimal("0.002")
CAMPAIGN_MAX_TRADES = 3


class ReentryProposalRejected(PersistenceError):
    """Existing refusal with a stable, audit-only classification."""

    def __init__(self, reason_code: str, message: str):
        super().__init__(message)
        self.reason_code = reason_code


@dataclass(frozen=True, slots=True)
class ProvenPatternEntry:
    pattern: str
    direction: str
    confirmed_at_ms: int
    risk_reservation_usdt: Decimal


def proven_pattern_entry(
    snapshot: Mapping[str, Any], *,
    now_ms: int,
) -> ProvenPatternEntry | None:
    """Only existing, independently confirmed closed pattern evidence counts."""
    if type(now_ms) is not int or now_ms < 0:
        return None
    if not isinstance(snapshot, Mapping):
        return None
    pattern = str(snapshot.get("pattern", "")).strip()
    # Versioned double reversal can inform a host Wedge/Box/L-shape/MIRROR,
    # but must never create a new independent STOP reentry campaign.
    if pattern in robot_l_shape.DOUBLE_PATTERNS:
        return None
    if pattern == "IKIGAI_BOX":
        # This is the immutable *canonical Box plan*, never a mutable scanner
        # observation. The source reader verifies its hash and BOX_PLAN_ONLY
        # state; the owning admission validates it again before handoff.
        identity, plan = snapshot.get("identity"), snapshot.get("plan")
        if not isinstance(identity, Mapping) or not isinstance(plan, Mapping):
            return None
        timeframe = str(identity.get("timeframe", ""))
        if not timeframe.isdecimal() or int(timeframe) not in (1, 5):
            return None
        interval = int(timeframe) * 60_000
        decision = snapshot.get("decision_time_ms")
        direction = str(identity.get("direction", ""))
        if (type(decision) is not int or decision <= 0
                or decision % interval != 0
                or direction not in {"LONG", "SHORT"}
                or plan.get("direction") != direction
                or snapshot.get("environment") != "PAPER"
                or snapshot.get("execution_authorized") is not False
                or snapshot.get("contract_version") != 1
                or snapshot.get("attempt") != 1
                or decision + interval > now_ms):
            return None
        try:
            full = plan["full_position"]
            risk_full = Decimal(str(full["net_stop_loss"]))
            risk_partial = Decimal(str(plan["partial_fill_loss_upper_bound"]))
            qty = Decimal(str(full["quantity"]))
            avg = Decimal(str(full["average_entry"]))
            minimum_rr = Decimal(str(plan["minimum_partial_fill_rr"]))
            if (not all(v.is_finite() and v > 0 for v in (
                risk_full, risk_partial, qty, avg, minimum_rr
            )) or risk_partial < risk_full):
                return None
            # Box net_stop_loss already accounts for planned fees. Reserve
            # additional adverse slippage on the frozen entire position,
            # not a flat 250-USDT RO which can understate multi-grid risk.
            risk = risk_partial + qty * avg * REENTRY_ADVERSE_SLIPPAGE_FRACTION
            if not risk.is_finite():
                return None
            return ProvenPatternEntry(
                pattern=pattern, direction=direction,
                confirmed_at_ms=decision + interval,
                risk_reservation_usdt=risk,
            )
        except (KeyError, ValueError, TypeError, ArithmeticError):
            return None
    if pattern in {"Falling Wedge", "Rising Wedge"}:
        # The frozen 1m Scanner cursor identifies an actual source candle;
        # the Wedge Robot owns later breakout/retest/entry and STOP/TAKE.
        # Never use an envelope arrival timestamp as candle confirmation.
        cursor = snapshot.get("scanner_geometry_cursor")
        source_tf = str(snapshot.get("scanner_source_timeframe") or "1")
        if source_tf not in {"1", "5"}:
            return None
        geometry = snapshot.get("robot_geometry") if source_tf == "5" else (
            snapshot.get("robot_geometry") or snapshot.get("geometry")
        )
        if not isinstance(cursor, Mapping) or not isinstance(geometry, Mapping):
            return None
        if source_tf == "5" and (
            geometry.get("robot_coordinate_timeframe") != "1"
            or geometry.get("scanner_source_timeframe") != "5"
            or snapshot.get("robot_handoff_ready") is not True
        ):
            return None
        stamp = cursor.get("source_candle_time_ms")
        index = cursor.get("geometry_index")
        source_interval_ms = int(source_tf) * 60_000
        if (cursor.get("version") != CURSOR_VERSION or cursor.get("timeframe") != "1"
                or type(stamp) is not int or stamp <= 0 or stamp % source_interval_ms != 0
                or type(index) is not int or index < 0
                or geometry.get("current_index") != index):
            return None
        # The M1 projection is anchored at the opening of the native
        # Scanner candle. It does not shorten that candle's confirmation.
        confirmation = stamp + source_interval_ms
        if confirmation > now_ms:
            return None
        try:
            robot_state_machine.initialize_state({
                "candidate_id": "reentry-wedge-proof",
                "status": "APPROVED", "timeframe": "1",
                "signal_snapshot": dict(snapshot),
            })
        except (ValueError, TypeError, robot_state_machine.RobotStateMachineError):
            return None
        return ProvenPatternEntry(
            pattern=pattern,
            direction="LONG" if pattern == "Falling Wedge" else "SHORT",
            confirmed_at_ms=confirmation,
            risk_reservation_usdt=Decimal(RO_USDT) * (
                Decimal("0.015") + Decimal("2") * robot_l_shape.PAPER_ROBOT_FEE_RATE
                + REENTRY_ADVERSE_SLIPPAGE_FRACTION
            ),
        )
    if snapshot.get("robot_handoff_ready") is not True:
        return None
    if not robot_l_shape.is_l_shape_snapshot(snapshot):
        return None
    try:
        terms = robot_l_shape.frozen_terms(snapshot)
        # Both double-extremum variants require the Scanner's exact CLOSED
        # neckline BODY close, confirmed in the original source timeframe.
        # initialize_state rejects mismatched direction, candle identity,
        # neckline, entry close, or formation; an old signal may not be
        # reclassified as a fresh attempt.
        if pattern in robot_l_shape.DOUBLE_PATTERNS:
            robot_l_shape.initialize_state({
                "candidate_id": "reentry-neckline-proof", "status": "APPROVED",
                "signal_snapshot": dict(snapshot),
            })
            confirmation = snapshot["neckline_entry"]["confirmation"]
            confirmed_at = int(confirmation["close_time_ms"])
        # For MIRROR, initialize_state verifies that the NEXT candle closed
        # exactly one source-TF later with a supported Nison formation.
        elif robot_l_shape.is_mirror_snapshot(snapshot):
            robot_l_shape.initialize_state({
                "candidate_id": "reentry-proof", "status": "APPROVED",
                "signal_snapshot": dict(snapshot),
            })
            confirmation = snapshot["mirror_entry"]["confirmation"]
            confirmed_at = int(confirmation["close_time_ms"])
        else:
            # L-shape's breakout_time_ms identifies the open of the frozen
            # breakout candle, confirmed only after its complete TF duration.
            confirmed_at = terms.breakout_time_ms + int(terms.source_timeframe) * 60_000
        if confirmed_at > now_ms or confirmed_at <= 0:
            return None
        entry = terms.reference
        stop = terms.stop
        # RO=250 USDT per canonical Robot capital unit; reserve the maximum
        # planned geometric stop loss plus fees and adverse fill allowance.
        base = Decimal(RO_USDT)
        # Shared non-Box Robot admission enforces its 1.5% maximum STOP
        # distance. Reserve that worst permitted geometry rather than the
        # unbuffered MIRROR STOP (the actual Robot adds one instrument tick).
        distance = max(abs(entry - stop) / entry, Decimal("0.015"))
        risk = base * (
            distance + Decimal("2") * robot_l_shape.PAPER_ROBOT_FEE_RATE
            + REENTRY_ADVERSE_SLIPPAGE_FRACTION
        )
        if not risk.is_finite() or risk <= 0:
            return None
        return ProvenPatternEntry(
            pattern=str(snapshot["pattern"]), direction=terms.direction,
            confirmed_at_ms=confirmed_at, risk_reservation_usdt=risk,
        )
    except (ValueError, TypeError, KeyError, robot_l_shape.RobotLShapeError):
        return None


def observe_post_stop_campaign_renewal(
    proposal: RobotReentryAdmissionRequest | None,
    record: Any,
    evidence: CandidateBoundFlowEvidence | None,
    *,
    previous_stop_at_ms: int,
    breakout_known_at_ms: int,
    decision_ms: int,
) -> PatternImpulseTimingResearch | None:
    """Research a renewed impulse on an EXISTING, canonically linked STOP retry.

    The trusted Robot Admission transaction must independently establish the
    STOP execution, FLAT, no obligations, same-thesis lineage and risk budget.
    This read-only overlay never grants admission, creates a candidate/order,
    or alters the canonical retry; its output is non-executable by definition.
    The previous and current FULL M1 flow windows must be wholly post-STOP
    AND post new-pattern confirmation. A post-STOP print alone is not enough.
    """
    if (not isinstance(proposal, RobotReentryAdmissionRequest)
            or not isinstance(proposal.previous_stop_exec_id, str)
            or not proposal.previous_stop_exec_id
            or proposal.original_risk_budget_usdt is not None
            or proposal.strategy_confirmation_proven is not True
            or not isinstance(proposal.campaign_id, str)
            or not proposal.campaign_id
            or type(proposal.confirmed_at_ms) is not int
            or type(previous_stop_at_ms) is not int
            or previous_stop_at_ms <= 0
            or proposal.confirmed_at_ms <= previous_stop_at_ms
            or type(breakout_known_at_ms) is not int
            or breakout_known_at_ms < proposal.confirmed_at_ms):
        return None

    research = observe_post_breakout_impulse_timing(
        record, evidence,
        breakout_known_at_ms=breakout_known_at_ms,
        decision_ms=decision_ms,
    )
    if research is None or research.direction != proposal.direction:
        return None
    if research.outcome != "IMPULSE_ENTRY_RESEARCH":
        return research
    # The certified transition contains TWO complete closed M1 windows.
    # Reject a pre-STOP/pre-pattern first minute even if the second accelerates.
    if (not isinstance(evidence, CandidateBoundFlowEvidence)
            or evidence.closed_at_ms - 120_000 < max(
                previous_stop_at_ms, proposal.confirmed_at_ms,
            )):
        return replace(
            research, outcome="WAIT_SOURCE",
            reason="RENEWED_FLOW_WINDOWS_NOT_POST_STOP_AND_PATTERN",
        )
    return replace(
        research, outcome="REENTRY_IMPULSE_RESEARCH",
        reason="CANONICAL_STOP_RETRY_WITH_NEW_CAUSAL_TAKER_WAVE",
    )


def automatic_reentry_proposal(
    store: SQLiteStore, account: TradingAccountId, *,
    candidate_id: str,
    symbol: Symbol,
    snapshot: Mapping[str, Any],
    now_ms: int,
) -> RobotReentryAdmissionRequest | None:
    """Select one unambiguous existing STOP campaign, or register a first.

    This opt-in adapter is only called INSIDE the existing Robot admission
    transaction, after normal PAPER_AUTO policy ALLOW. It does not use
    symbol-only matching: both direction and the uniquely outstanding
    *durable* stopped campaign must agree; multiple campaigns fail closed.
    An older TAKE, cancellation or unresolved attempt never grants a retry.
    """
    if not store.in_robot_admission_transaction():
        raise PersistenceError("automatic reentry requires Robot admission transaction")
    evidence = proven_pattern_entry(snapshot, now_ms=now_ms)
    if evidence is None:
        return None
    return _campaign_proposal_from_proven_entry(
        store, account, candidate_id=candidate_id, symbol=symbol,
        snapshot=snapshot, evidence=evidence, now_ms=now_ms)


def read_reserved_native_stop_retry(
    store: SQLiteStore, account: TradingAccountId, *, record,
    flow_start_ms: int, flow_end_ms: int, now_ms: int,
) -> Decimal | None:
    """Re-attest a previously admitted native fixed-direction STOP retry, without reserving again.

    Only the original campaign's canonical closed STOP proof and remaining
    budget count. A new pattern plus a later complete native flow window may
    time the existing attempt; neither can mint a replacement campaign.
    Called solely inside the existing serialized Admission transaction.
    """
    if not store.in_robot_admission_transaction():
        raise PersistenceError("native retry requires Robot admission transaction")
    try:
        if (account.value != "paper" or record.trading_account_id != account
                or record.status != "APPROVED"
                or record.signal_snapshot.get("pattern") not in (
                    "L-shape", "Falling Wedge", "Rising Wedge", "MIRROR", "IKIGAI_BOX")
                or store.get_robot_candidate(record.candidate_id) != record
                or any(type(stamp) is not int for stamp in (
                    flow_start_ms, flow_end_ms, now_ms, record.approved_at_ms, record.updated_at_ms))):
            return None
        evidence = proven_pattern_entry(record.signal_snapshot, now_ms=now_ms)
        if (evidence is None or evidence.direction != record.robot_state.get("direction")
                or not evidence.confirmed_at_ms <= record.approved_at_ms <= record.updated_at_ms
                       < flow_start_ms < flow_end_ms <= now_ms):
            return None
        attempt = store._connection.execute(
            """SELECT * FROM robot_reentry_attempts
               WHERE trading_account_id=? AND candidate_id=?""",
            (account.value, record.candidate_id),
        ).fetchone()
        if (attempt is None or attempt["attempt_index"] not in (2, 3)
                or not attempt["previous_stop_exec_id"]
                or not evidence.confirmed_at_ms <= attempt["reserved_at_ms"] < flow_start_ms):
            return None
        campaign = store._connection.execute(
            """SELECT * FROM robot_reentry_campaigns
               WHERE trading_account_id=? AND campaign_id=?""",
            (account.value, attempt["campaign_id"]),
        ).fetchone()
        if (campaign is None or campaign["symbol"] != record.symbol.value
                or campaign["direction"] != evidence.direction):
            return None
        rows = store._connection.execute(
            """SELECT * FROM robot_reentry_attempts
               WHERE trading_account_id=? AND campaign_id=? ORDER BY attempt_index""",
            (account.value, attempt["campaign_id"]),
        ).fetchall()
        if (len(rows) != attempt["attempt_index"]
                or any(row["attempt_index"] != i + 1 for i, row in enumerate(rows))
                or rows[-1]["candidate_id"] != record.candidate_id):
            return None
        # Reuse the canonical settled financial/STOP evidence validator used
        # by reserve_robot_stop_reentry. No alternate risk or exit policy.
        spent, exit_ms, stop_exec, contains_catapult = (
            store._prove_closed_reentry_campaign_spend(account, campaign, rows[:-1]))
        if (contains_catapult or exit_ms is None or stop_exec != attempt["previous_stop_exec_id"]
                or not exit_ms < evidence.confirmed_at_ms < flow_start_ms):
            return None
        parent = store.get_robot_candidate(rows[-2]["candidate_id"])
        if (parent is None or parent.trading_account_id != account or parent.symbol != record.symbol
                or not verified_same_thesis(
                    previous_candidate_id=parent.candidate_id,
                    previous_snapshot_sha256=parent.snapshot_sha256,
                    previous_snapshot=parent.signal_snapshot,
                    new_snapshot=record.signal_snapshot,
                    direction=evidence.direction)):
            return None
        risk = store.get_robot_reentry_attempt_risk(account, record.candidate_id)
        budget = Decimal(campaign["original_risk_budget_usdt"])
        if (risk is None or not budget.is_finite() or not 0 < risk <= budget
                or spent + risk > budget):
            return None
        return risk
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, PersistenceError):
        return None


def triangle_first_impulse_campaign_proposal(
    store: SQLiteStore, account: TradingAccountId, *, record, receipt, intent,
    ready_version: int, now_ms: int,
) -> RobotReentryAdmissionRequest | None:
    """Select a directional campaign only after a fresh Triangle impulse.

    A retry requires a newly closed M5 formation after the settled STOP,
    then a new exact native wave after the targeting revision. Direction is
    provided only by that wave, not by the candle or frozen geometry.
    """
    from robot_entry_limit import triangle_impulse_intent_matches_source

    if not store.in_robot_admission_transaction():
        raise PersistenceError("Triangle impulse requires Robot admission transaction")
    if account.value != "paper":
        return None
    try:
        pattern = record.signal_snapshot["pattern"]
        if (record.trading_account_id != account or record.status != "APPROVED"
                or pattern not in robot_state_machine.TRIANGLE_PATTERNS
                or receipt.absorption.direction not in robot_state_machine.triangle_pattern_directions(pattern)
                or type(now_ms) is not int
                or not intent["decision_ms"] <= now_ms <= intent["expires_at_ms"]
                or not triangle_impulse_intent_matches_source(
                    intent, record, receipt, ready_version=ready_version)):
            return None
        # Same conservative one-RO reservation as the approved non-Box policy.
        evidence = ProvenPatternEntry(
            pattern=pattern, direction=receipt.absorption.direction,
            confirmed_at_ms=receipt.available_at_ms,
            risk_reservation_usdt=Decimal(RO_USDT) * (
                Decimal("0.015") + Decimal("2") * robot_l_shape.PAPER_ROBOT_FEE_RATE
                + REENTRY_ADVERSE_SLIPPAGE_FRACTION),
        )
        source_close = record.signal_snapshot["scanner_source_candle_time_ms"] + 300_000
        if not (source_close <= record.approved_at_ms <= record.updated_at_ms
                < receipt.start_ms < receipt.end_ms <= receipt.available_at_ms <= now_ms):
            return None
        return _campaign_proposal_from_proven_entry(
            store, account, candidate_id=record.candidate_id, symbol=record.symbol,
            snapshot=record.signal_snapshot, evidence=evidence, now_ms=now_ms,
            post_stop_confirmed_at_ms=source_close,
        )
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
        return None


def head_shoulders_first_impulse_campaign_proposal(
    store: SQLiteStore, account: TradingAccountId, *, record, receipt, intent,
    ready_version: int, now_ms: int,
) -> RobotReentryAdmissionRequest | None:
    """Same first-attempt budget and lineage checks, no unproven STOP retry."""
    from robot_entry_limit import head_shoulders_impulse_intent_matches_source

    if not store.in_robot_admission_transaction():
        raise PersistenceError("H&S impulse requires Robot admission transaction")
    if account.value != "paper":
        return None
    try:
        pattern = record.signal_snapshot["pattern"]
        direction = {"Head and Shoulders": "SHORT",
                     "Inverse Head and Shoulders": "LONG"}.get(pattern)
        if (record.trading_account_id != account or record.status != "APPROVED"
                or direction is None or receipt.absorption.direction != direction
                or type(now_ms) is not int
                or not intent["decision_ms"] <= now_ms <= intent["expires_at_ms"]
                or not head_shoulders_impulse_intent_matches_source(
                    intent, record, receipt, ready_version=ready_version)):
            return None
        source_close = record.signal_snapshot["scanner_source_candle_time_ms"] + 300_000
        if not (source_close <= record.approved_at_ms <= record.updated_at_ms
                < receipt.start_ms < receipt.end_ms <= receipt.available_at_ms <= now_ms):
            return None
        evidence = ProvenPatternEntry(
            pattern=pattern, direction=direction, confirmed_at_ms=receipt.available_at_ms,
            risk_reservation_usdt=Decimal(RO_USDT) * (
                Decimal("0.015") + Decimal("2") * robot_l_shape.PAPER_ROBOT_FEE_RATE
                + REENTRY_ADVERSE_SLIPPAGE_FRACTION),
        )
        proposal = _campaign_proposal_from_proven_entry(
            store, account, candidate_id=record.candidate_id, symbol=record.symbol,
            snapshot=record.signal_snapshot, evidence=evidence, now_ms=now_ms,
            post_stop_confirmed_at_ms=source_close,
        )
        # H&S reentry lineage is not established yet. Never mint a new
        # campaign after STOP or consume a retry through this first-entry path.
        return proposal if proposal is not None and proposal.previous_stop_exec_id is None else None
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
        return None


def _campaign_proposal_from_proven_entry(
    store: SQLiteStore, account: TradingAccountId, *, candidate_id: str,
    symbol: Symbol, snapshot: Mapping[str, Any], evidence: ProvenPatternEntry,
    now_ms: int, post_stop_confirmed_at_ms: int | None = None,
) -> RobotReentryAdmissionRequest | None:
    """One existing canonical lineage/budget selection for every trusted adapter."""
    if not store.in_robot_admission_transaction():
        raise PersistenceError("automatic reentry requires Robot admission transaction")
    if not candidate_id:
        return None
    declared_symbol = (snapshot.get("identity") or {}).get("symbol") if (
        evidence.pattern == "IKIGAI_BOX" and isinstance(snapshot.get("identity"), Mapping)
    ) else snapshot.get("symbol")
    if symbol.value != str(declared_symbol):
        return None
    matches = store._connection.execute(
        """SELECT campaign_id, frozen_thesis_sha256 FROM robot_reentry_campaigns
           WHERE trading_account_id=? AND symbol=? AND direction=?
           ORDER BY created_at_ms DESC""",
        (account.value, symbol.value, evidence.direction),
    ).fetchall()
    # A reservation is not an executed trade. A fresh independent thesis
    # requires proof of ALL prior initial-only retirements: never-submitted
    # or exact cancelled zero-fill orders with fully explained symbol history.
    # Preserve every old row; never bypass the actual STOP retry budget.
    if matches and store.prove_never_submitted_initial_reservations(
        account, symbol, confirmed_at_ms=evidence.confirmed_at_ms, now_ms=now_ms,
        allow_proven_cancelled=True,
    ):
        matches = []
    # Only the latest campaign is eligible. Older campaigns can exist after
    # independently completed TAKE closures; they are historical Diary rows.
    if matches:
        parent = matches[0]
        rows = store._connection.execute(
            """SELECT a.candidate_id, a.attempt_index,
                      t.trade_id, t.exit_reason, t.exit_time_ms, o.exec_id
               FROM robot_reentry_attempts a
               LEFT JOIN robot_trades t ON t.candidate_id=a.candidate_id
                                      AND t.trading_account_id=a.trading_account_id
               LEFT JOIN paper_protection_obligations o ON o.trade_id=t.trade_id
               WHERE a.trading_account_id=? AND a.campaign_id=?
               ORDER BY a.attempt_index""",
            (account.value, parent["campaign_id"]),
        ).fetchall()
        if not rows:
            raise ReentryProposalRejected("CAMPAIGN_ORIGIN_MISSING", "campaign has no original attempt")
        last = rows[-1]
        # Audit-only split of the existing refusal. Missing trade history
        # is not evidence that a reservation never submitted or filled.
        if last["trade_id"] is None:
            raise ReentryProposalRejected("LAST_ATTEMPT_TRADE_UNPROVEN", "last attempt has no durable trade")
        if last["exit_time_ms"] is None:
            raise ReentryProposalRejected("LAST_TRADE_UNCLOSED", "last durable trade has no proven close")
        if evidence.confirmed_at_ms <= int(last["exit_time_ms"]):
            raise ReentryProposalRejected("CONFIRMATION_NOT_POST_CLOSE", "new pattern was not confirmed after previous close")
        if last["exit_reason"] == "STOP":
            confirmation = (evidence.confirmed_at_ms if post_stop_confirmed_at_ms is None
                            else post_stop_confirmed_at_ms)
            if confirmation <= int(last["exit_time_ms"]):
                raise ReentryProposalRejected("CONFIRMATION_NOT_POST_CLOSE",
                                              "new frozen formation was not confirmed after STOP")
            if last["exec_id"] is None:
                raise ReentryProposalRejected("STOP_EXECUTION_UNPROVEN", "STOP protection execution not proven")
            previous = store.get_robot_candidate(last["candidate_id"])
            if (previous is None
                    or previous.trading_account_id != account
                    or previous.symbol != symbol
                    or not verified_same_thesis(
                        previous_candidate_id=previous.candidate_id,
                        previous_snapshot_sha256=previous.snapshot_sha256,
                        previous_snapshot=previous.signal_snapshot,
                        new_snapshot=snapshot,
                        direction=evidence.direction,
                    )):
                raise ReentryProposalRejected("FROZEN_LINEAGE_UNPROVEN", "cross-pattern frozen thesis lineage unproven")
            if len(rows) >= CAMPAIGN_MAX_TRADES:
                raise ReentryProposalRejected("CAMPAIGN_ATTEMPTS_EXHAUSTED", "STOP reentry campaign exhausted")
            return RobotReentryAdmissionRequest(
                campaign_id=parent["campaign_id"], direction=evidence.direction,
                frozen_thesis_sha256=parent["frozen_thesis_sha256"],
                reserved_risk_usdt=evidence.risk_reservation_usdt,
                previous_stop_exec_id=last["exec_id"],
                confirmed_at_ms=confirmation,
                strategy_confirmation_proven=True,
            )
        # A verified TAKE closes the old directional campaign; a later new
        # formation starts a NEW independently frozen thesis and risk budget.
        if last["exit_reason"] != "TAKE":
            raise ReentryProposalRejected("PRIOR_EXIT_NOT_ELIGIBLE", "previous campaign is not safely terminal")
    # Prevent even a *historical* unlinked STOP from being silently turned
    # into a brand-new budget merely because the most recent campaign took
    # profit. The latest actual executed trade must be the terminal TAKE of
    # that campaign; when no campaign exists, a STOP requires a canonical
    # migration/lineage proof rather than resetting attempts.
    newest_trade = store._connection.execute(
        """SELECT candidate_id, exit_reason, exit_time_ms
           FROM robot_trades
           WHERE trading_account_id=? AND symbol=? AND direction=?
           ORDER BY COALESCE(exit_time_ms, entry_time_ms) DESC LIMIT 1""",
        (account.value, symbol.value, evidence.direction),
    ).fetchone()
    if newest_trade is not None:
        if newest_trade["exit_time_ms"] is None:
            raise ReentryProposalRejected("PRIOR_TRADE_UNRESOLVED", "unresolved Robot trade blocks new campaign")
        if matches:
            terminal = rows[-1]
            if (newest_trade["candidate_id"] != terminal["candidate_id"]
                    or newest_trade["exit_reason"] != "TAKE"):
                raise ReentryProposalRejected("UNLINKED_TRADE_AFTER_CAMPAIGN", "unlinked trade after campaign requires lineage proof")
        elif newest_trade["exit_reason"] != "TAKE":
            # A pre-v26/unlinked trade has no durable campaign identity.  Only
            # an authoritative TAKE proves that the old idea ended without a
            # STOP retry budget to preserve.  MANUAL/TAKEOVER/emergency exits
            # (and any future terminal reason) are ambiguous for automatic
            # lineage and must never mint a fresh three-attempt budget.
            raise ReentryProposalRejected(
                "UNLINKED_PRIOR_TRADE",
                "unlinked prior trade requires canonical TAKE or lineage proof"
            )
    # New independent idea only when the last campaign closed at TAKE or no
    # unlinked STOP exists. Freeze the budget for all three allowed attempts.
    origin = json.dumps(
        [account.value, symbol.value, evidence.direction, candidate_id],
        separators=(",", ":"), ensure_ascii=False,
    )
    digest = hashlib.sha256(origin.encode("utf-8")).hexdigest()
    return RobotReentryAdmissionRequest(
        campaign_id="reentry-" + digest,
        direction=evidence.direction,
        frozen_thesis_sha256=digest,
        reserved_risk_usdt=evidence.risk_reservation_usdt,
        original_risk_budget_usdt=evidence.risk_reservation_usdt * CAMPAIGN_MAX_TRADES,
        strategy_confirmation_proven=True,
    )
