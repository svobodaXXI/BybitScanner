"""Durable Robot v0.1 admission-gate operator control commands.

Implements ``start_robot()``, ``pause_robot()``, ``resume_robot()`` and
``stop_robot()`` exactly per
``DOCUMENTS/AUTOPILOT_ROBOT_V0_1_ROBOT_CONTROL_DECISION.md`` v1.2 Sections 1,
2, 5 and 6. Each function is a pure durable-state transition on
``robot_runtime_state`` and opens its own ``SQLiteStore`` connection against
the shared PAPER database, exactly like
``terminal.application.robot_admission.admit_robot_candidate`` — none of them
submit, retry, amend, cancel or close an order.

``close_all_now()`` (Section 4) is different: unlike the four commands above,
it must execute a real Market close through the live, already-running PAPER
backend process (``terminal.runtime.paper_http_server``), which a pure
``SQLiteStore`` write cannot reach — ``telegram_review.py`` and that backend
run as separate OS processes with no shared memory (see CR-ROBOT-CONTROL-001
revision 1.1). Legality is still validated the same way as the other four
commands (a direct durable-state read), but execution is bridged over that
backend's existing localhost REST API, reusing
``PaperRuntime.robot_close_all()`` on the server side — the same trust model
already accepted for its sibling ``/api/full-close``/``/api/close-all``
routes (bound to 127.0.0.1, gated by ``require_paper_mutations()``, no
additional operator-token authentication).

``close_all_now()`` deliberately takes its HTTP transport (``http_post``) as a
required parameter rather than importing ``requests`` itself:
``tests/test_terminal_execution_engine.py``'s
``test_no_mutation_or_network_api_is_exposed`` asserts that nothing under
``terminal/application/`` imports a network client, so the actual
``requests.post`` call is supplied by the caller (``telegram_review.py``,
which already depends on ``requests``) instead of living in this module.

``pause_robot()`` and ``stop_robot()`` (v1.3) also take ``http_post`` for the
same reason: live PAPER acceptance testing found that neither command
actually stopped a still-working Robot entry LIMIT from filling -- durable
admission closed immediately, but cancellation only happened on
``RobotBreakoutMonitor``'s own periodic tick (up to ``tick_interval_s``
later), during which a resting order could still fill and create new
exposure after PAUSE/STOP were asserted
(AUTOPILOT_ROBOT_V0_1_ROBOT_CONTROL_DECISION.md v1.3 Section 7). Both
commands now bridge, synchronously and after committing their durable
transition, to ``PaperRuntime.robot_synchronize_pending_entries()`` (same
localhost REST trust model as ``close_all_now()``) before reporting success.
If that bridge call fails or transport-rejects, or reports a candidate whose
working entry LIMIT could not be confirmed cancelled (``unresolved_candidate_ids``)
or whose real exposure could not be proven to have protection ownership this
pass (``still_pending_protection``), durable state is escalated to
``RECONCILIATION_REQUIRED`` and ``RobotControlRejected`` is raised -- neither
command silently reports clean success in that case.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Callable

from terminal.application.robot_recovery import (
    PAUSED,
    READY,
    RECONCILIATION_REQUIRED,
    ROBOT_RUNNING,
    ROBOT_STOPPED,
    RobotRecoveryCoordinator,
)
from terminal.api.models import ClientActionId
from terminal.domain.models import TradingAccountId
from terminal.persistence.sqlite_store import (
    PersistenceError,
    RobotRuntimeStateRecord,
    SQLiteStore,
)

PAPER_ACCOUNT_ID = TradingAccountId("paper")
DEFAULT_DATABASE_PATH = Path(
    os.environ.get("BYBITSCANNER_PAPER_DB", "paper_runtime.sqlite3")
)
DEFAULT_PAPER_BACKEND_URL = os.environ.get(
    "BYBITSCANNER_PAPER_BACKEND_URL", "http://127.0.0.1:8765"
)
# Canonical tools.stop_robot_runtime._post_robot_json wraps requests' read
# timeout in RobotControlRejected. An HTTP rejection or a different failed
# operation is NOT a lost synchronize response.
_INTERRUPTED_STOP_TIMEOUT_DETAIL = (
    "Robot backend request failed: HTTPConnectionPool(host='127.0.0.1', port=8765): "
    "Read timed out. (read timeout=15.0)"
)
_INTERRUPTED_STOP_SYNC_REASON = (
    "stop_robot could not confirm pending Robot entries were reconciled "
    "(PAPER backend rejected synchronize-pending-entries at "
    "http://127.0.0.1:8765/api/robot/synchronize-pending-entries): "
    + _INTERRUPTED_STOP_TIMEOUT_DETAIL
)


class RobotControlRejected(PersistenceError):
    """Raised when an operator control command is illegal from the current durable state."""


# One internal authority for Telegram and backend close-all legality.
# Keep these two states aligned with the existing Robot v0.1 control contract.
ROBOT_CLOSE_ALL_ALLOWED_STATES = frozenset({
    (ROBOT_RUNNING, READY),
    (ROBOT_RUNNING, PAUSED),
})


def robot_close_all_is_legal(mode: str, recovery_status: str) -> bool:
    """Pure state check shared by both ends of the existing close-all channel."""
    return (mode, recovery_status) in ROBOT_CLOSE_ALL_ALLOWED_STATES


def _clock(clock_ms: Callable[[], int] | None) -> Callable[[], int]:
    return clock_ms or (lambda: int(time.time() * 1000))


def _now_ms(clock_ms: Callable[[], int] | None) -> int:
    value = _clock(clock_ms)()
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise RobotControlRejected("Robot control clock returned invalid timestamp")
    return value


def _open_store(database_path: Path | str | None) -> SQLiteStore:
    resolved = Path(database_path) if database_path is not None else DEFAULT_DATABASE_PATH
    return SQLiteStore.open(resolved)


def get_robot_runtime_status(
    *, database_path: Path | str | None = None,
) -> RobotRuntimeStateRecord | None:
    """Read-only snapshot of the durable Robot admission-gate state.

    Performs no transition and never raises ``RobotControlRejected`` — for
    presentation code (e.g. rendering the Telegram control panel from live
    state) that needs to know current ``(mode, recovery_status)`` without
    attempting a command. Returns ``None`` only if the runtime row has never
    been initialized (no backend has started against this database yet).
    """
    store = _open_store(database_path)
    try:
        return store.get_robot_runtime_state(PAPER_ACCOUNT_ID)
    finally:
        store.close()


def start_robot(
    *, database_path: Path | str | None = None, clock_ms: Callable[[], int] | None = None,
) -> RobotRuntimeStateRecord:
    """``Запустить робота``. Legal only from durable ``ROBOT_STOPPED`` (Section 1).

    From any other durable state, including ``RECONCILIATION_REQUIRED``,
    rejected with an explicit error and no side effect on durable state.
    Delegates the actual reconciliation to
    ``RobotRecoveryCoordinator.start()``, which never revives a previously
    stopped/terminal candidate.
    """
    store = _open_store(database_path)
    try:
        return start_robot_in_store(
            store,
            coordinator_factory=lambda: RobotRecoveryCoordinator(
                store, PAPER_ACCOUNT_ID, clock_ms=_clock(clock_ms),
            ),
            clock_ms=clock_ms,
        )
    finally:
        store.close()


def start_robot_in_store(
    store: SQLiteStore,
    *,
    coordinator_factory: Callable[[], RobotRecoveryCoordinator],
    clock_ms: Callable[[], int] | None = None,
) -> RobotRuntimeStateRecord:
    """``start_robot()`` legality + transition on an already-open store.

    For the PAPER backend owner thread, which must reuse its own store and
    RobotRecoveryCoordinator instead of opening a second connection.
    """
    now = _now_ms(clock_ms)
    runtime = store.get_robot_runtime_state(PAPER_ACCOUNT_ID)
    if runtime is None:
        runtime = store.initialize_robot_runtime_state(PAPER_ACCOUNT_ID, updated_at_ms=now)
    # Legal only from the fully clean (ROBOT_STOPPED, ROBOT_STOPPED) pair.
    # (ROBOT_STOPPED, RECONCILIATION_REQUIRED) shares mode=ROBOT_STOPPED but
    # must still be rejected: recovering out of RECONCILIATION_REQUIRED is a
    # separate, unresolved problem that start_robot() must never shortcut.
    if runtime.mode != ROBOT_STOPPED or runtime.recovery_status != ROBOT_STOPPED:
        raise RobotControlRejected("start_robot is legal only from (ROBOT_STOPPED, ROBOT_STOPPED)")
    return coordinator_factory().start().runtime_state


def _escalate_to_reconciliation_required(
    *,
    database_path: Path | str | None,
    clock_ms: Callable[[], int] | None,
    reason: str,
) -> None:
    # Best-effort: the caller always raises RobotControlRejected regardless
    # of whether this escalation itself lands, so a failure here (e.g. a
    # concurrent writer already changed the row) never masks that primary
    # fail-closed signal. mode is preserved exactly as read -- this fires
    # from both pause_robot() (ROBOT_RUNNING) and stop_robot()
    # (ROBOT_STOPPED), and (ROBOT_STOPPED, RECONCILIATION_REQUIRED) is a
    # valid existing pair, same as (ROBOT_RUNNING, RECONCILIATION_REQUIRED).
    store = _open_store(database_path)
    try:
        runtime = store.get_robot_runtime_state(PAPER_ACCOUNT_ID)
        if runtime is None or runtime.recovery_status == RECONCILIATION_REQUIRED:
            return
        try:
            store.update_robot_runtime_state(
                PAPER_ACCOUNT_ID, mode=runtime.mode, recovery_status=RECONCILIATION_REQUIRED,
                reason=reason, expected_version=runtime.version, updated_at_ms=_now_ms(clock_ms),
            )
        except Exception:
            pass
    finally:
        store.close()


def _synchronize_pending_entries_or_escalate(
    *,
    command: str,
    http_post: Callable[[str, dict], dict],
    database_path: Path | str | None,
    clock_ms: Callable[[], int] | None,
    backend_url: str | None,
) -> dict:
    """Shared synchronous bridge for pause_robot()/stop_robot() (Section 7):
    called AFTER the durable transition already committed, to cancel every
    Robot-owned pending candidate's still-working entry LIMIT and finalize/
    protect any partial fill before the command reports success. Escalates
    to RECONCILIATION_REQUIRED and raises RobotControlRejected on any
    failure or unresolved candidate -- never lets ``command`` silently
    report clean success in that case.
    """
    url = f"{backend_url or DEFAULT_PAPER_BACKEND_URL}/api/robot/synchronize-pending-entries"
    try:
        result = http_post(url, {})
    except RobotControlRejected as exc:
        # The backend itself rejected the request (non-200/ok=false) -- this
        # is still a synchronization failure, not proof that escalation
        # already happened, so it must fail closed exactly like a transport
        # exception below rather than bypass escalation.
        _escalate_to_reconciliation_required(
            database_path=database_path, clock_ms=clock_ms,
            reason=f"{command} could not confirm pending Robot entries were reconciled "
            f"(PAPER backend rejected synchronize-pending-entries at {url}): {exc}",
        )
        raise
    except Exception as exc:
        _escalate_to_reconciliation_required(
            database_path=database_path, clock_ms=clock_ms,
            reason=f"{command} could not reach the PAPER backend at {url}: {exc}",
        )
        raise RobotControlRejected(
            f"{command} committed its durable transition, but could not confirm pending "
            f"Robot entries were reconciled (backend unreachable at {url}): {exc}"
        ) from exc

    unresolved = result.get("unresolved_candidate_ids") or []
    # A partial fill is real exposure the instant it exists. still_pending_protection
    # means this synchronous pass could not prove that exposure now has proven
    # Robot trade/protection ownership (e.g. _average_entry()/_finalize_trade()
    # could not complete this pass) -- treated exactly like an unresolved
    # cancellation: fail closed into RECONCILIATION_REQUIRED rather than report
    # a clean PAUSED/ROBOT_STOPPED success over unproven exposure.
    still_pending_protection = result.get("still_pending_protection") or []
    if unresolved or still_pending_protection:
        _escalate_to_reconciliation_required(
            database_path=database_path, clock_ms=clock_ms,
            reason=(
                f"{command} could not confirm cancellation for candidates: {unresolved}; "
                f"could not confirm protection ownership for candidates: {still_pending_protection}"
            ),
        )
        raise RobotControlRejected(
            f"{command} committed its durable transition, but reconciliation could not "
            f"prove safety for pending Robot candidate(s) -- unresolved cancellation="
            f"{unresolved}, unproven protection={still_pending_protection} -- escalated "
            "to RECONCILIATION_REQUIRED"
        )
    return result


def complete_interrupted_stop_after_sync_failure(
    *, expected_epoch: tuple[str, str, str | None, int, int],
    database_path: Path | str | None = None,
    clock_ms: Callable[[], int] | None = None,
) -> RobotRuntimeStateRecord:
    """Complete only a proven STOP whose pending-entry response was lost.

    The release coordinator owns the external one-shot receipt and exact old
    process proof.  This canonical durable transition accepts only the exact
    STOPPED/RECONCILIATION_REQUIRED epoch written by ``stop_robot`` after the
    canonical localhost synchronize endpoint became unreachable.  It performs
    no HTTP call and therefore cannot replay the ambiguous POST.
    """
    if (not isinstance(expected_epoch, tuple) or len(expected_epoch) != 5
            or expected_epoch[:2] != (ROBOT_STOPPED, RECONCILIATION_REQUIRED)):
        raise RobotControlRejected("interrupted stop epoch is not STOPPED/REQUIRED")
    mode, recovery, reason, version, updated_at_ms = expected_epoch
    if (reason != _INTERRUPTED_STOP_SYNC_REASON
            or type(version) is not int or version < 1
            or type(updated_at_ms) is not int or updated_at_ms < 0):
        raise RobotControlRejected("interrupted stop synchronize failure is unproven")
    store = _open_store(database_path)
    try:
        runtime = store.get_robot_runtime_state(PAPER_ACCOUNT_ID)
        if runtime is None or (
            runtime.mode, runtime.recovery_status, runtime.reason,
            runtime.version, runtime.updated_at_ms,
        ) != (mode, recovery, reason, version, updated_at_ms):
            raise RobotControlRejected("interrupted stop durable epoch changed")
        now = max(_now_ms(clock_ms), updated_at_ms + 1)
        try:
            completed = store.complete_interrupted_robot_stop(
                PAPER_ACCOUNT_ID, expected_reason=reason,
                expected_version=version, expected_updated_at_ms=updated_at_ms,
                updated_at_ms=now,
            )
        except (PersistenceError, ValueError) as exc:
            raise RobotControlRejected(str(exc)) from exc
        if (completed.mode, completed.recovery_status, completed.reason) != (
                ROBOT_STOPPED, ROBOT_STOPPED, None):
            raise RobotControlRejected("interrupted stop completion is unproven")
        return completed
    finally:
        store.close()


def pause_robot(
    *,
    http_post: Callable[[str, dict], dict],
    database_path: Path | str | None = None,
    clock_ms: Callable[[], int] | None = None,
    backend_url: str | None = None,
) -> RobotRuntimeStateRecord:
    """Legal only from ``(ROBOT_RUNNING, READY)`` (Section 2).

    Stops admission of new candidates immediately, then synchronously
    reconciles every pending Robot candidate's working entry LIMIT (Section
    7) before reporting success -- see module docstring. Never touches an
    already-open Robot position or its STOP/TAKE lifecycle.

    ``http_post(url, payload) -> dict`` performs the actual network call and
    is supplied by the caller -- see the module docstring for why this
    function never imports a network client itself.
    """
    store = _open_store(database_path)
    try:
        now = _now_ms(clock_ms)
        runtime = store.get_robot_runtime_state(PAPER_ACCOUNT_ID)
        if runtime is None:
            raise RobotControlRejected("Robot runtime state is unavailable")
        if runtime.mode != ROBOT_RUNNING or runtime.recovery_status != READY:
            raise RobotControlRejected("pause_robot is legal only from (ROBOT_RUNNING, READY)")
        result = store.update_robot_runtime_state(
            PAPER_ACCOUNT_ID, mode=ROBOT_RUNNING, recovery_status=PAUSED, reason=None,
            expected_version=runtime.version, updated_at_ms=now,
        )
    finally:
        store.close()

    _synchronize_pending_entries_or_escalate(
        command="pause_robot", http_post=http_post, database_path=database_path,
        clock_ms=clock_ms, backend_url=backend_url,
    )
    return result


def resume_robot(
    *, database_path: Path | str | None = None, clock_ms: Callable[[], int] | None = None,
) -> RobotRuntimeStateRecord:
    """Legal only from ``(ROBOT_RUNNING, PAUSED)`` (Section 6).

    Symmetric to ``start_robot()``: rejected with an explicit error from
    ``RECONCILIATION_REQUIRED`` and every other state, including
    ``ROBOT_STOPPED`` (this is not a substitute for ``start_robot()``).
    """
    store = _open_store(database_path)
    try:
        return resume_robot_in_store(store, clock_ms=clock_ms)
    finally:
        store.close()


def resume_robot_in_store(
    store: SQLiteStore, *, clock_ms: Callable[[], int] | None = None,
) -> RobotRuntimeStateRecord:
    """``resume_robot()`` legality + transition on an already-open store."""
    now = _now_ms(clock_ms)
    runtime = store.get_robot_runtime_state(PAPER_ACCOUNT_ID)
    if runtime is None or runtime.mode != ROBOT_RUNNING or runtime.recovery_status != PAUSED:
        raise RobotControlRejected("resume_robot is legal only from (ROBOT_RUNNING, PAUSED)")
    return store.update_robot_runtime_state(
        PAPER_ACCOUNT_ID, mode=ROBOT_RUNNING, recovery_status=READY, reason=None,
        expected_version=runtime.version, updated_at_ms=now,
    )


def close_all_now(
    *,
    http_post: Callable[[str, dict], dict],
    database_path: Path | str | None = None,
    clock_ms: Callable[[], int] | None = None,
    backend_url: str | None = None,
    client_action_id: str | None = None,
) -> dict:
    """Legal only from ``(ROBOT_RUNNING, READY)`` or ``(ROBOT_RUNNING, PAUSED)`` (Section 4).

    Rejected with an explicit error from ``RECONCILIATION_REQUIRED`` and
    every other state. Acts exclusively on Robot-owned open positions
    (``PaperRuntime.robot_close_all()`` on the server side, not the
    account-wide ``PaperRuntime.close_all()``). Does not by itself change
    admission mode on success or as a no-op; a close that cannot be
    authoritatively confirmed lands the runtime in
    ``(ROBOT_RUNNING, RECONCILIATION_REQUIRED)`` (handled server-side, inside
    the same request that attempted the close).

    ``http_post(url, payload) -> dict`` performs the actual network call and
    is supplied by the caller — see the module docstring for why this
    function never imports a network client itself. The optional action ID
    is a transport correlation hook: it does not change Robot command
    legality or close scope. By default, the existing clock-derived ID is used.
    """
    store = _open_store(database_path)
    try:
        now = _now_ms(clock_ms)
        runtime = store.get_robot_runtime_state(PAPER_ACCOUNT_ID)
        if runtime is None:
            raise RobotControlRejected("Robot runtime state is unavailable")
        if not robot_close_all_is_legal(runtime.mode, runtime.recovery_status):
            raise RobotControlRejected(
                "close_all_now is legal only from (ROBOT_RUNNING, READY) "
                "or (ROBOT_RUNNING, PAUSED)"
            )
    finally:
        store.close()

    url = f"{backend_url or DEFAULT_PAPER_BACKEND_URL}/api/robot/close-all-now"
    # Telegram supplies a stable opaque action id for redelivery of the SAME
    # confirmed callback. Other existing callers keep the time-based default.
    action_id = (
        f"robot-close-all-{now}"
        if client_action_id is None
        else ClientActionId(client_action_id).value
    )
    try:
        return http_post(url, {"client_action_id": action_id})
    except RobotControlRejected:
        raise
    except Exception as exc:
        raise RobotControlRejected(
            f"close_all_now could not reach the PAPER backend at {url}: {exc}"
        ) from exc


def reconcile_robot(
    *,
    http_post: Callable[[str, dict], dict],
    database_path: Path | str | None = None,
    clock_ms: Callable[[], int] | None = None,
    backend_url: str | None = None,
) -> dict:
    """Explicit evidence-based exit from RECONCILIATION_REQUIRED.

    Legal only from ``(ROBOT_RUNNING, RECONCILIATION_REQUIRED)``. The PAPER
    backend owns the reconciliation pass and may land only PAUSED on complete
    success; every unresolved ambiguity remains RECONCILIATION_REQUIRED.
    Workspace active-account selection is deliberately irrelevant.
    """
    store = _open_store(database_path)
    try:
        _now_ms(clock_ms)
        runtime = store.get_robot_runtime_state(PAPER_ACCOUNT_ID)
        if (
            runtime is None
            or runtime.mode != ROBOT_RUNNING
            or runtime.recovery_status != RECONCILIATION_REQUIRED
        ):
            raise RobotControlRejected(
                "reconcile_robot is legal only from "
                "(ROBOT_RUNNING, RECONCILIATION_REQUIRED)"
            )
    finally:
        store.close()

    url = f"{backend_url or DEFAULT_PAPER_BACKEND_URL}/api/robot/reconcile"
    try:
        result = http_post(url, {})
    except RobotControlRejected:
        raise
    except Exception as exc:
        raise RobotControlRejected(
            f"reconcile_robot could not reach the PAPER backend at {url}: {exc}"
        ) from exc
    if result.get("success") is not True:
        raise RobotControlRejected(
            str(result.get("reason") or "reconcile_robot did not complete safely")
        )
    return result


def request_maintenance_reconciliation(
    *,
    http_post: Callable[[str, dict], dict],
    database_path: Path | str | None = None,
    clock_ms: Callable[[], int] | None = None,
    backend_url: str | None = None,
) -> dict:
    """Operator-requested maintenance reconciliation while durably PAUSED.

    Legal from ``(ROBOT_RUNNING, PAUSED)``: performs exactly one explicit,
    validated durable transition into ``RECONCILIATION_REQUIRED`` (never
    ``READY`` -- admission must never open as a side effect of requesting
    maintenance), then delegates entirely to the existing ``reconcile_robot()``
    for the actual reconciliation pass. No new recovery, protection-dispatch,
    or evidence-matching logic is introduced here.

    Also idempotently legal from an already-in-progress
    ``(ROBOT_RUNNING, RECONCILIATION_REQUIRED)`` -- e.g. a retry after a prior
    call's ``reconcile_robot()`` step failed or could not be confirmed -- which
    skips straight to ``reconcile_robot()`` without a redundant transition or
    version conflict.

    Rejected from every other state, most importantly
    ``(ROBOT_RUNNING, READY)``: this command must never be usable, even by
    mistake, while admission is open.
    """
    store = _open_store(database_path)
    try:
        now = _now_ms(clock_ms)
        runtime = store.get_robot_runtime_state(PAPER_ACCOUNT_ID)
        if runtime is None or runtime.mode != ROBOT_RUNNING:
            raise RobotControlRejected(
                "request_maintenance_reconciliation is legal only from "
                "(ROBOT_RUNNING, PAUSED) or (ROBOT_RUNNING, RECONCILIATION_REQUIRED)"
            )
        if runtime.recovery_status == PAUSED:
            store.update_robot_runtime_state(
                PAPER_ACCOUNT_ID, mode=ROBOT_RUNNING, recovery_status=RECONCILIATION_REQUIRED,
                reason="operator-requested maintenance reconciliation",
                expected_version=runtime.version, updated_at_ms=now,
            )
        elif runtime.recovery_status != RECONCILIATION_REQUIRED:
            raise RobotControlRejected(
                "request_maintenance_reconciliation is legal only from "
                "(ROBOT_RUNNING, PAUSED) or (ROBOT_RUNNING, RECONCILIATION_REQUIRED)"
            )
    finally:
        store.close()

    return reconcile_robot(
        http_post=http_post, database_path=database_path, clock_ms=clock_ms,
        backend_url=backend_url,
    )


def stop_robot(
    *,
    http_post: Callable[[str, dict], dict],
    database_path: Path | str | None = None,
    clock_ms: Callable[[], int] | None = None,
    backend_url: str | None = None,
) -> RobotRuntimeStateRecord:
    """Legal only from ``(ROBOT_RUNNING, READY)`` or ``(ROBOT_RUNNING, PAUSED)`` (Section 5, v1.1).

    Rejected with an explicit error when a Robot-owned position is open
    (never itself initiates a close — call ``pause_robot()`` then
    ``close_all_now()`` first) or when durable state is
    ``RECONCILIATION_REQUIRED``.

    After committing durable ``ROBOT_STOPPED``, synchronously reconciles
    every pending Robot candidate (Section 7, module docstring): a
    still-working entry LIMIT is cancelled and a zero-exposure candidate is
    given its terminal ``INVALIDATED`` disposition immediately, before this
    call reports success -- never left for ``RobotBreakoutMonitor``'s own
    periodic tick to discover minutes later. A candidate that already has a
    partial fill is never invalidated (that would orphan real exposure with
    no ``robot_trade``/protection ownership record); it is finalized and
    protected for its actual filled quantity instead.

    ``http_post(url, payload) -> dict`` performs the actual network call and
    is supplied by the caller -- see the module docstring for why this
    function never imports a network client itself.
    """
    store = _open_store(database_path)
    try:
        now = _now_ms(clock_ms)
        runtime = store.get_robot_runtime_state(PAPER_ACCOUNT_ID)
        if runtime is None:
            raise RobotControlRejected("Robot runtime state is unavailable")
        if runtime.mode != ROBOT_RUNNING or runtime.recovery_status not in (READY, PAUSED):
            raise RobotControlRejected(
                "stop_robot is legal only from (ROBOT_RUNNING, READY) or (ROBOT_RUNNING, PAUSED)"
            )
        candidates = store.load_robot_candidates(PAPER_ACCOUNT_ID)
        # Candidate status is not trade ledger authority: a failed or partial
        # close may leave an OPEN trade even after its candidate is terminal.
        # Never commit STOPPED with unresolved durable ownership.
        open_trades = store.load_open_robot_trades(PAPER_ACCOUNT_ID)
        if open_trades:
            raise RobotControlRejected(
                "stop_robot is rejected while OPEN Robot trades remain: "
                + ",".join(sorted(trade.trade_id for trade in open_trades))
            )
        if any(item.status == "OPEN" for item in candidates):
            raise RobotControlRejected(
                "stop_robot is rejected while a Robot-owned position is open; "
                "call pause_robot() and then close_all_now() first"
            )
        result = store.update_robot_runtime_state(
            PAPER_ACCOUNT_ID, mode=ROBOT_STOPPED, recovery_status=ROBOT_STOPPED, reason=None,
            expected_version=runtime.version, updated_at_ms=now,
        )
    finally:
        store.close()

    _synchronize_pending_entries_or_escalate(
        command="stop_robot", http_post=http_post, database_path=database_path,
        clock_ms=clock_ms, backend_url=backend_url,
    )
    return result
