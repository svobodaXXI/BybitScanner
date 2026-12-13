"""Durable Robot v0.1 restart recovery coordinator.

This application layer binds Terminal SQLite state to the existing pure
``robot_restart_recovery`` policy. Recovery is read/reconcile/persist only: it
never submits, retries, amends, cancels, or closes an exchange order.
"""

from __future__ import annotations

import robot_l_shape
from robot_state_machine import RobotStateMachineError, TRIANGLE_PATTERNS, HEAD_SHOULDERS_PATTERNS
from scanner_geometry_cursor import ScannerGeometryCursorError

from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Mapping

from robot_restart_recovery import (
    EXPIRED_AT_APEX,
    RECONCILIATION_REQUIRED,
    RESUME_WAITING,
    ROBOT_RUNNING,
    ROBOT_STOPPED,
    RestartDecision,
    RobotRestartError,
    reconcile_restart,
)
from scanner_geometry_cursor import default_scanner_geometry_cursor_provider
from terminal.domain.models import Category, PositionKey, PositionSide, TradingAccountId
from terminal.application.robot_trade_ledger import prove_wedge_partial_remainder
from terminal.persistence.sqlite_store import (
    ConcurrentUpdate,
    PersistenceError,
    RobotRuntimeStateRecord,
    SQLiteStore,
)

if TYPE_CHECKING:
    from terminal.exchange.events import InstrumentSnapshot

RECONCILING = "RECONCILING"
READY = "READY"
PAUSED = "PAUSED"
PAPER_CANDIDATE_QUARANTINED = "PAPER_CANDIDATE_QUARANTINED"


class RobotRecoveryError(RuntimeError):
    """Raised when durable Robot recovery cannot safely complete."""


@dataclass(frozen=True, slots=True)
class RobotRecoveryResult:
    runtime_state: RobotRuntimeStateRecord
    decisions: tuple[RestartDecision, ...]

    @property
    def admission_ready(self) -> bool:
        return (
            self.runtime_state.mode == ROBOT_RUNNING
            and self.runtime_state.recovery_status == READY
        )


class RobotRecoveryCoordinator:
    """Single durable owner of Robot restart recovery admission."""

    def __init__(
        self,
        store: SQLiteStore,
        trading_account_id: TradingAccountId,
        *,
        latest_geometry_index_provider: Callable[[str, Mapping[str, object]], int] | None = None,
        clock_ms: Callable[[], int],
        instrument_provider: Callable[[str], InstrumentSnapshot] | None = None,
    ) -> None:
        self._store = store
        self._account_id = trading_account_id
        self._latest_geometry_index_provider = (
            latest_geometry_index_provider or default_scanner_geometry_cursor_provider()
        )
        self._clock_ms = clock_ms
        self._instrument_provider = instrument_provider

    def recover(self) -> RobotRecoveryResult:
        now_ms = self._now_ms()
        runtime = self._store.initialize_robot_runtime_state(
            self._account_id, updated_at_ms=now_ms,
        )
        _candidates, open_positions, approved = self._load_candidate_sets()

        if runtime.mode == ROBOT_STOPPED:
            status, decisions = reconcile_restart(
                durable_mode=runtime.mode,
                open_robot_positions=open_positions,
                approved_candidates=(),
                latest_geometry_index_by_candidate={},
            )
            if status == RECONCILIATION_REQUIRED:
                runtime = self._set_runtime(
                    runtime,
                    mode=ROBOT_STOPPED,
                    recovery_status=RECONCILIATION_REQUIRED,
                    reason=decisions[0].reason if decisions else "restart reconciliation required",
                )
            return RobotRecoveryResult(runtime, decisions)

        if runtime.recovery_status == RECONCILIATION_REQUIRED:
            # A restart must never lift the reconciliation fence. Durable
            # RECONCILIATION_REQUIRED records evidence the runtime could not
            # prove -- stale Robot trades, ownership or protection ambiguity --
            # and reconcile_restart() does not re-examine any of it, so falling
            # through here would land on READY and reopen admission over the
            # very ambiguity that raised the fence. Only the explicit operator
            # path (reconcile_required() -> reconcile_robot) may clear it.
            # Persist nothing and advance no candidate state: the durable
            # reason must survive the restart exactly as written.
            return RobotRecoveryResult(runtime, ())

        was_paused = runtime.recovery_status == PAUSED
        return self._reconcile_running(runtime, open_positions, approved, was_paused=was_paused)

    def reconcile_required(self) -> RobotRecoveryResult:
        """Begin the explicit operator exit from RECONCILIATION_REQUIRED.

        Legal only from ``(ROBOT_RUNNING, RECONCILIATION_REQUIRED)``. Reuses
        the same pure restart policy/candidate recovery as ``recover()`` but
        intentionally leaves durable state at RECONCILING on policy success;
        the runtime reconciliation pass must still prove pending-entry,
        protection, ownership and stale-ledger evidence before it may publish
        PAUSED. Admission therefore never opens during the command.
        """
        runtime = self._store.get_robot_runtime_state(self._account_id)
        if (
            runtime is None
            or runtime.mode != ROBOT_RUNNING
            or runtime.recovery_status != RECONCILIATION_REQUIRED
        ):
            raise RobotRecoveryError(
                "reconcile_robot is legal only from "
                "(ROBOT_RUNNING, RECONCILIATION_REQUIRED)"
            )
        _candidates, open_positions, approved = self._load_candidate_sets()
        return self._reconcile_running(
            runtime, open_positions, approved, was_paused=True,
            hold_reconciling=True,
        )

    def start(self) -> RobotRecoveryResult:
        """Explicit operator start from durable ``ROBOT_STOPPED``.

        This is the ``Запустить робота`` action, distinct from ``recover()``:
        ``recover()`` never lifts ``ROBOT_STOPPED`` on its own (it must survive
        process/PC restart per
        AUTOPILOT_ROBOT_V0_1_RESTART_FROM_STOPPED_DECISION.md), while ``start()``
        is the one path that actively reconciles into ``ROBOT_RUNNING``. Callers
        (``terminal.application.robot_control.start_robot``) are responsible for
        rejecting the call outright when durable mode is not already
        ``ROBOT_STOPPED``; this method assumes that precondition already holds.
        Per that same decision, previously stopped/terminal candidates are never
        revived here: only candidates still ``APPROVED`` are reconciled, exactly
        as an ordinary running-mode restart would.
        """
        now_ms = self._now_ms()
        runtime = self._store.initialize_robot_runtime_state(
            self._account_id, updated_at_ms=now_ms,
        )
        _candidates, open_positions, approved = self._load_candidate_sets()
        return self._reconcile_running(runtime, open_positions, approved, was_paused=False)

    def _load_candidate_sets(self):
        # Recovery depends only on active APPROVED/OPEN candidates. Avoid
        # scanning and deserializing the full historical candidate table on
        # the serialized owner thread.
        candidates = self._store.load_robot_candidates_by_status(
            self._account_id, ("APPROVED", "OPEN"),
        )
        open_positions = tuple(
            {"candidate_id": item.candidate_id, "symbol": item.symbol.value}
            for item in candidates
            if item.status == "OPEN"
        )
        approved = tuple(item for item in candidates if item.status == "APPROVED")
        return candidates, open_positions, approved

    def _reconcile_running(
        self,
        runtime: RobotRuntimeStateRecord,
        open_positions: tuple[dict[str, object], ...],
        approved: tuple,
        *,
        was_paused: bool,
        hold_reconciling: bool = False,
    ) -> RobotRecoveryResult:
        runtime = self._set_runtime(
            runtime,
            mode=ROBOT_RUNNING,
            recovery_status=RECONCILING,
            reason=(
                "operator reconciliation in progress"
                if hold_reconciling else "restart recovery in progress"
            ),
        )
        try:
            if not hold_reconciling:
                self._validate_open_trade_integrity()
            # OPEN positions remain account-level authority. Candidate-only
            # replay failures are evaluated independently in PAPER; a broken
            # pre-execution candidate must not discard unrelated opportunities.
            status, position_decisions = reconcile_restart(
                durable_mode=ROBOT_RUNNING,
                open_robot_positions=open_positions,
                approved_candidates=(),
                latest_geometry_index_by_candidate={},
            )
            if status != ROBOT_RUNNING:
                raise RobotRecoveryError(f"unexpected restart status: {status}")
            decisions = list(position_decisions)
            for candidate in approved:
                staged_triangle = self._is_staged_triangle(candidate)
                staged_hs = self._is_staged_head_shoulders(candidate)
                if (staged_triangle or staged_hs) and (
                    not self._store.prove_approved_candidate_never_traded(candidate)
                    or self._store.get_robot_reentry_attempt_index(
                        self._account_id, candidate.candidate_id) is not None
                    or self._store.get_protection_projection(PositionKey(
                        self._account_id, Category.LINEAR, candidate.symbol, 0)) is not None
                ):
                    raise RobotRecoveryError("Triangle targeting has unproven execution lineage")
                try:
                    if staged_hs:
                        from robot_state_machine import initialize_head_shoulders_targeting
                        from terminal.application.robot_portfolio import TARGETING_CAPITAL_STAGE
                        canonical = initialize_head_shoulders_targeting(self._candidate_payload(candidate))
                        canonical["entry_capital_stage"] = {
                            "stage": TARGETING_CAPITAL_STAGE, "snapshot_sha256": candidate.snapshot_sha256}
                        current = dict(candidate.robot_state)
                        current.pop("revision", None)
                        if current != canonical or candidate.signal_snapshot.get("symbol") != candidate.symbol.value:
                            raise RobotRecoveryError("H&S staged targeting state is not canonical")
                        # Restart establishes no market freshness or entry authority.
                        decisions.append(RestartDecision(
                            RESUME_WAITING, candidate_id=candidate.candidate_id,
                            reason="HEAD_SHOULDERS_TARGETING_NO_REPLAY", state=current))
                        continue
                    if staged_triangle:
                        from robot_state_machine import (
                            initialize_triangle_from_m5, triangle_snapshot_live_at,
                            PHASE_EXPIRED_AT_APEX, EVENT_EXPIRED_AT_APEX,
                        )
                        canonical, _ = initialize_triangle_from_m5(self._candidate_payload(candidate))
                        current = dict(candidate.robot_state)
                        current.pop("revision", None)
                        # Validate the new admission-owned capital marker
                        # independently, then compare the entire geometry state.
                        comparable = dict(current)
                        if "entry_capital_stage" in comparable:
                            from terminal.application.robot_portfolio import TARGETING_CAPITAL_STAGE
                            marker = comparable.pop("entry_capital_stage")
                            if marker != {"stage": TARGETING_CAPITAL_STAGE,
                                          "snapshot_sha256": candidate.snapshot_sha256}:
                                raise RobotRecoveryError("Triangle targeting capital marker is invalid")
                        if comparable != canonical or candidate.signal_snapshot.get("symbol") != candidate.symbol.value:
                            raise RobotRecoveryError("Triangle staged targeting state is not canonical")
                        # A directionless targeting host never consumes missed
                        # candles. The next entry still requires fresh native flow.
                        live = triangle_snapshot_live_at(candidate.signal_snapshot, self._now_ms())
                        state = current if live else {
                            **current, "phase": PHASE_EXPIRED_AT_APEX,
                            "last_event": EVENT_EXPIRED_AT_APEX,
                        }
                        decisions.append(RestartDecision(
                            RESUME_WAITING if live else EXPIRED_AT_APEX,
                            candidate_id=candidate.candidate_id,
                            reason="TRIANGLE_TARGETING_NO_REPLAY" if live else EVENT_EXPIRED_AT_APEX,
                            state=state,
                        ))
                        continue
                    self._validate_pending_boundary_entry(candidate, hold_reconciling=hold_reconciling)
                    indices = self._latest_geometry_indices((candidate,))
                    candidate_status, candidate_decisions = reconcile_restart(
                        durable_mode=ROBOT_RUNNING,
                        open_robot_positions=(),
                        approved_candidates=(self._candidate_payload(candidate),),
                        latest_geometry_index_by_candidate=indices,
                    )
                    if candidate_status != ROBOT_RUNNING:
                        raise RobotRecoveryError("unexpected candidate restart status")
                    decisions.extend(candidate_decisions)
                except (
                    RobotRestartError, RobotStateMachineError,
                    robot_l_shape.RobotLShapeError, ScannerGeometryCursorError,
                    RobotRecoveryError,
                ) as exc:
                    # Missing market-data evidence is not proof of an invalid
                    # candidate. Do not terminalize a valid setup on a transient
                    # closed-candle outage.
                    if isinstance(exc, ScannerGeometryCursorError) and (
                        # A bad/absent candle timestamp is untrusted external
                        # evidence, NOT proof that the frozen candidate is bad.
                        # Keep recovery fenced until fresh evidence exists.
                        (
                            "evidence is unavailable" in str(exc)
                            or "latest closed candle" in str(exc)
                            or str(exc).startswith((
                                "Scanner closed 1m candle ",
                                "closed candle time ",
                            ))
                        )
                    ):
                        raise
                    if not self._candidate_is_inert(candidate):
                        raise
                    quarantined_state = dict(candidate.robot_state or {})
                    quarantined_state["paper_quarantine"] = {
                        "reason": "CANDIDATE_RECOVERY_INVALID",
                        "error_type": type(exc).__name__,
                        "at_ms": self._now_ms(),
                    }
                    decisions.append(RestartDecision(
                        PAPER_CANDIDATE_QUARANTINED,
                        candidate_id=candidate.candidate_id,
                        reason="isolated pre-execution PAPER candidate",
                        state=quarantined_state,
                    ))
            by_candidate = {item.candidate_id: item for item in approved}
            for decision in decisions:
                if decision.status not in {
                    RESUME_WAITING, EXPIRED_AT_APEX, PAPER_CANDIDATE_QUARANTINED,
                }:
                    continue
                if decision.candidate_id not in by_candidate or decision.state is None:
                    raise RobotRecoveryError("restart decision lacks durable candidate state")
                candidate = by_candidate[decision.candidate_id]
                # A no-op RESUME_WAITING decision must not mutate durable
                # identity or advance the CAS revision. In particular, an
                # explicit reconcile that later fails on orphan ownership
                # must not increment every inert APPROVED Box/L-shape row.
                # The planner removes its transient "revision" wrapper; do
                # the same when comparing, but preserve the original record.
                current_state = dict(candidate.robot_state or {})
                current_state.pop("revision", None)
                if (decision.status == RESUME_WAITING
                        and candidate.status == "APPROVED"
                        and current_state == dict(decision.state)):
                    continue
                self._store.save_robot_candidate_state(
                    candidate.candidate_id,
                    status=(
                        "INVALIDATED" if decision.status == PAPER_CANDIDATE_QUARANTINED
                        else "EXPIRED" if decision.status == EXPIRED_AT_APEX
                        else "APPROVED"
                    ),
                    robot_state=dict(decision.state),
                    expected_revision=candidate.state_revision,
                    updated_at_ms=self._now_ms(),
                )
            # An operator's pause is a durable admission decision (see
            # AUTOPILOT_ROBOT_V0_1_ROBOT_CONTROL_DECISION.md Section 2/6): a
            # restart must not silently resume admission on its own, so a
            # reconciliation that started PAUSED lands back on PAUSED, not READY.
            runtime = self._set_runtime(
                runtime,
                mode=ROBOT_RUNNING,
                recovery_status=(
                    RECONCILING if hold_reconciling
                    else PAUSED if was_paused else READY
                ),
                reason=(
                    "operator reconciliation awaiting runtime evidence"
                    if hold_reconciling else None
                ),
            )
            return RobotRecoveryResult(runtime, tuple(decisions))
        except Exception as exc:
            runtime = self._mark_reconciliation_required(runtime, exc)
            return RobotRecoveryResult(runtime, ())

    def admission_ready(self) -> bool:
        runtime = self._store.get_robot_runtime_state(self._account_id)
        return bool(
            runtime is not None
            and runtime.mode == ROBOT_RUNNING
            and runtime.recovery_status == READY
        )

    def _candidate_is_inert(self, candidate) -> bool:
        """Prove a failing PAPER candidate has no execution or exposure lineage.

        A candidate label alone is never evidence of zero risk. Existing
        canonical store reads decide whether the candidate can be locally
        invalidated; missing evidence raises and retains the global fence.
        """
        if self._account_id.value != "paper" or candidate.status != "APPROVED":
            return False
        # A persisted command intent can exist before an active limit or
        # position projection. Never quarantine a candidate that may still
        # have execution lineage just because the current account is FLAT.
        execution = (candidate.robot_state or {}).get("execution") or {}
        if not isinstance(execution, Mapping) or set(execution) - {
            "last_execution_error", "last_attempt_at_ms",
            "attempt_count", "paper_candidate_error",
        }:
            return False
        if self._store.get_robot_trade(f"robot-trade-{candidate.candidate_id}") is not None:
            return False
        symbol = candidate.symbol
        if self._store.get_open_robot_trade_for_symbol(self._account_id, symbol):
            return False
        if self._store.load_active_robot_entry_orders(self._account_id, symbol):
            return False
        if self._store.load_active_paper_limits(self._account_id, symbol):
            return False
        if any(
            command.trading_account_id == self._account_id and command.symbol == symbol
            for command in self._store.load_unfinished_commands()
        ):
            return False
        position = self._store.get_position_projection(
            PositionKey(self._account_id, Category.LINEAR, symbol, 0)
        )
        if position is not None and (
            position.side is not PositionSide.FLAT or position.quantity.value != 0
        ):
            return False
        if self._store.load_unresolved_paper_protection_obligations(self._account_id):
            return False
        return True

    def _validate_open_trade_integrity(self) -> None:
        """Prove durable OPEN Robot lifecycle state before reopening admission.

        Candidate labels are not position authority. A normal restart may
        publish READY only when every OPEN candidate has exactly one matching
        open Robot trade, the current net position still equals that trade's
        durable entry attestation, both protection legs exist, and no
        protection-close obligation is unresolved. Explicit maintenance
        reconciliation is intentionally exempt so it can repair stale state.
        """

        candidates = self._store.load_robot_candidates(self._account_id)
        open_candidates = tuple(item for item in candidates if item.status == "OPEN")
        open_trades = self._store.load_open_robot_trades(self._account_id)

        candidate_ids = {item.candidate_id for item in open_candidates}
        trade_candidate_ids = {item.candidate_id for item in open_trades}
        if candidate_ids != trade_candidate_ids or len(open_trades) != len(trade_candidate_ids):
            raise RobotRecoveryError(
                "Robot OPEN candidate/trade ownership is incomplete or ambiguous"
            )

        obligations = self._store.load_unresolved_paper_protection_obligations(
            self._account_id,
        )
        if obligations:
            raise RobotRecoveryError(
                "Robot restart has unresolved protection-close obligation(s)"
            )

        for candidate in open_candidates:
            trade = self._store.get_open_robot_trade_for_symbol(
                self._account_id, candidate.symbol,
            )
            if trade is None or trade.candidate_id != candidate.candidate_id:
                raise RobotRecoveryError(
                    f"Robot trade ownership is ambiguous for {candidate.symbol.value}"
                )
            if (
                trade.entry_quantity is None
                or trade.entry_quantity <= 0
                or trade.entry_position_version is None
            ):
                raise RobotRecoveryError(
                    f"Robot entry ownership attestation is missing for {candidate.symbol.value}"
                )

            position_key = PositionKey(
                self._account_id, Category.LINEAR, candidate.symbol, 0,
            )
            position = self._store.get_position_projection(position_key)
            expected_side = (
                PositionSide.LONG if trade.direction == "LONG"
                else PositionSide.SHORT if trade.direction == "SHORT"
                else None
            )
            execution = (candidate.robot_state or {}).get("execution") or {}
            catapult = execution.get("wedge_catapult_intent") if isinstance(execution, Mapping) else None
            if isinstance(catapult, Mapping) and catapult.get("version") in (2, 3):
                raise RobotRecoveryError(
                    f"Robot remainder catapult requires reconciliation for {candidate.symbol.value}"
                )
            if (isinstance(execution, Mapping)
                    and "wedge_be_partial_intent" in execution):
                prove_wedge_partial_remainder(
                    self._store, trade, position,
                    self._store.get_protection_projection(position_key),
                    tick_size=(self._instrument_provider(trade.symbol.value).tick_size
                               if self._instrument_provider is not None else None),
                )
                continue

            if (
                expected_side is None
                or position is None
                or position.side is not expected_side
                or position.quantity.value != trade.entry_quantity
                or position.version != trade.entry_position_version
                or position.average_entry is None
                or position.average_entry.value != trade.average_entry
            ):
                raise RobotRecoveryError(
                    f"Robot position attestation no longer matches {candidate.symbol.value}"
                )

            protection = self._store.get_protection_projection(position_key)
            if (
                protection is None
                or protection.stop_loss is None
                or protection.take_profit is None
            ):
                raise RobotRecoveryError(
                    f"Robot protection is incomplete for {candidate.symbol.value}"
                )

    def _validate_pending_boundary_entry(self, candidate, *, hold_reconciling):
        phase = (candidate.robot_state or {}).get("phase")
        if phase not in ("TRIANGLE_IMPULSE_ENTRY", "WEDGE_IMPULSE_ENTRY", "L_SHAPE_IMPULSE_ENTRY", "MIRROR_IMPULSE_ENTRY", "HEAD_SHOULDERS_IMPULSE_ENTRY"):
            return
        from terminal.application.triangle_impulse_entry import (
            triangle_owned_order_identity_valid, wedge_owned_order_identity_valid,
            l_shape_owned_order_identity_valid, mirror_owned_order_identity_valid,
            head_shoulders_owned_order_identity_valid,
        )

        wedge = phase == "WEDGE_IMPULSE_ENTRY"
        l_shape = phase == "L_SHAPE_IMPULSE_ENTRY"
        mirror = phase == "MIRROR_IMPULSE_ENTRY"
        head_shoulders = phase == "HEAD_SHOULDERS_IMPULSE_ENTRY"
        identity_valid = (head_shoulders_owned_order_identity_valid if head_shoulders else
                          mirror_owned_order_identity_valid if mirror else l_shape_owned_order_identity_valid if l_shape else
                          wedge_owned_order_identity_valid if wedge else triangle_owned_order_identity_valid)
        family = "H&S" if head_shoulders else "MIRROR" if mirror else "L-shape" if l_shape else "Wedge" if wedge else "Triangle"
        try:
            intent = candidate.robot_state["execution"]["head_shoulders_impulse_intent" if head_shoulders else
                "mirror_impulse_intent" if mirror else "l_shape_impulse_intent" if l_shape else
                "wedge_impulse_intent" if wedge else "triangle_impulse_intent"]
            order = self._store.get_robot_paper_limit_by_create_action(
                self._account_id, candidate.symbol, intent["client_action_id"])
            if order is None or not identity_valid(candidate, order):
                raise RobotRecoveryError(f"{family} pending entry ownership is unproven")
            if order.filled_quantity > 0:
                # A crash between fill and protection must never be treated
                # as a flat candidate or a new entry. Explicit reconciliation
                # runs the canonical pending-entry protection path.
                if not hold_reconciling:
                    raise RobotRecoveryError(f"{family} pending fill requires protection reconciliation")
                return
            position = self._store.get_position_projection(
                PositionKey(self._account_id, Category.LINEAR, candidate.symbol, 0))
            if (self._store.load_executions_for_order(self._account_id, order.order_id)
                    or (position is not None and
                        (position.side is not PositionSide.FLAT or position.quantity.value != 0))):
                raise RobotRecoveryError(f"{family} unfilled entry flat evidence is unproven")
        except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError) as exc:
            raise RobotRecoveryError(f"{family} pending entry ownership is unproven") from exc

    @staticmethod
    def _is_staged_triangle(candidate) -> bool:
        state = candidate.robot_state or {}
        return (
            candidate.signal_snapshot.get("pattern") in TRIANGLE_PATTERNS
            and state.get("phase") == "WAITING_BREAKOUT"
            and state.get("execution") in (None, {})
        )

    @staticmethod
    def _is_staged_head_shoulders(candidate) -> bool:
        state = candidate.robot_state or {}
        return (candidate.signal_snapshot.get("pattern") in HEAD_SHOULDERS_PATTERNS
                and state.get("phase") == "WAITING_BREAKOUT"
                and state.get("execution") in (None, {}))

    @staticmethod
    def _needs_geometry_evidence(candidate) -> bool:
        """True if recovery asks the geometry-index provider about this candidate."""
        return not (
            (
                candidate.signal_snapshot.get("pattern") == "IKIGAI_BOX"
                and isinstance(candidate.robot_state, Mapping)
                and candidate.robot_state.get("phase") == "BOX_ENTRY_READY"
            )
            or robot_l_shape.is_l_shape_snapshot(candidate.signal_snapshot)
            or RobotRecoveryCoordinator._is_staged_triangle(candidate)
            or RobotRecoveryCoordinator._is_staged_head_shoulders(candidate)
            or (candidate.robot_state or {}).get("phase") in (
                "TRIANGLE_IMPULSE_ENTRY", "WEDGE_IMPULSE_ENTRY", "L_SHAPE_IMPULSE_ENTRY", "MIRROR_IMPULSE_ENTRY", "HEAD_SHOULDERS_IMPULSE_ENTRY")
        )

    def symbols_needing_geometry_evidence(self) -> tuple[str, ...]:
        """Symbols whose latest closed candle a reconciliation pass would read."""
        _candidates, _open_positions, approved = self._load_candidate_sets()
        return tuple(sorted({
            item.symbol.value for item in approved if self._needs_geometry_evidence(item)
        }))

    def _latest_geometry_indices(self, approved) -> dict[str, int]:
        if not approved:
            return {}
        provider = self._latest_geometry_index_provider
        result: dict[str, int] = {}
        for candidate in approved:
            if not self._needs_geometry_evidence(candidate):
                continue
            value = provider(candidate.symbol.value, candidate.signal_snapshot)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise RobotRecoveryError(
                    f"invalid latest geometry index for candidate {candidate.candidate_id}"
                )
            result[candidate.candidate_id] = value
        return result

    @staticmethod
    def _candidate_payload(candidate) -> dict[str, object]:
        return {
            "candidate_id": candidate.candidate_id,
            "symbol": candidate.symbol.value,
            "status": candidate.status,
            "signal_snapshot": dict(candidate.signal_snapshot),
            "robot_state": dict(candidate.robot_state) if candidate.robot_state is not None else None,
        }

    def _mark_reconciliation_required(
        self, runtime: RobotRuntimeStateRecord, exc: Exception,
    ) -> RobotRuntimeStateRecord:
        reason = str(exc).strip() or type(exc).__name__
        try:
            return self._set_runtime(
                runtime,
                mode=ROBOT_RUNNING,
                recovery_status=RECONCILIATION_REQUIRED,
                reason=reason,
            )
        except (ConcurrentUpdate, PersistenceError) as mark_exc:
            raise RobotRecoveryError(
                "Robot recovery failed and durable fail-closed status could not be published"
            ) from mark_exc

    def _set_runtime(
        self,
        runtime: RobotRuntimeStateRecord,
        *,
        mode: str,
        recovery_status: str,
        reason: str | None,
    ) -> RobotRuntimeStateRecord:
        return self._store.update_robot_runtime_state(
            self._account_id,
            mode=mode,
            recovery_status=recovery_status,
            reason=reason,
            expected_version=runtime.version,
            updated_at_ms=self._now_ms(),
        )

    def _now_ms(self) -> int:
        value = self._clock_ms()
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise RobotRecoveryError("Robot recovery clock returned invalid timestamp")
        return value
