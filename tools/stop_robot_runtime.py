"""Canonical owner runtime shutdown for the PAPER prototype.

One orchestrator behind every owner stop surface:

* ``all``     — Scanner STOPPED -> Robot canonical safe-stop -> Telegram worker
                graceful shutdown -> PAPER backend graceful shutdown (always last).
* ``scanner`` — Scanner STOPPED; the shared runtime is shut down only when the
                durable Robot is already fully STOPPED and no protection coverage
                remains, otherwise backend/Telegram stay alive for the Robot.

Ownership is proven by the exact PAPER DB identity before any mutation, and
processes are only asked to exit through their own identity-checked localhost
shutdown endpoints. Nothing is killed by name, port or PID. No LIVE mutation.

Usage: python -m tools.stop_robot_runtime [all|scanner] [--notify-chat CHAT_ID]
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import os
from pathlib import Path
import sqlite3
import traceback
import subprocess
import sys
import time
from typing import Callable, ContextManager, Iterator, Mapping

import requests

from urllib.parse import urlsplit

from terminal.application.robot_control import (
    RobotControlRejected, _INTERRUPTED_STOP_SYNC_REASON,
    complete_interrupted_stop_after_sync_failure,
    pause_robot, stop_robot,
)
from tools.legacy_runtime_process import (
    BACKEND, TELEGRAM, LegacyOwnerUnproven, legacy_fallback_supported, probe_listener_pids,
    resolve_legacy_chain, terminate_exact_pids,
)
from tools.runtime_intent import PROJECT_ROOT, expected_database_identity

SCOPE_ALL = "all"
SCOPE_SCANNER = "scanner"
SCOPES = (SCOPE_ALL, SCOPE_SCANNER)

DEFAULT_BACKEND_URL = "http://127.0.0.1:8765"
DEFAULT_TELEGRAM_PORT = "8766"
EXIT_WAIT_S = 60.0
POLL_INTERVAL_S = 0.5
PROBE_TIMEOUT_S = 5.0
MUTATION_TIMEOUT_S = 15.0
LEGACY_WRITER_BARRIER_TIMEOUT_S = 5.0
LEGACY_HEALTH_REPROOF_WAIT_S = 30.0
NATURAL_ROBOT_DRAIN_WAIT_S = 10.0
SCANNER_WORKER_DRAIN_WAIT_S = 15.0

ROBOT_STOPPED_PAIR = ("ROBOT_STOPPED", "ROBOT_STOPPED")
STOPPED_REQUIRED = ("ROBOT_STOPPED", "RECONCILIATION_REQUIRED")
ROBOT_STOPPABLE = {("ROBOT_RUNNING", "READY"), ("ROBOT_RUNNING", "PAUSED")}

ABSENT = "absent"
PRESENT = "present"


class SafeStopError(RuntimeError):
    """A shutdown precondition could not be proven; nothing further is changed."""


class InitialOwnerHealthUnavailable(SafeStopError):
    """A live listener has no proven health/ownership; read-only re-probe is possible."""


class ReconcileDurablyUnresolved(SafeStopError):
    """Exact 409/REQUIRED rejection, not a timeout or uncertain mutation."""


class Unreachable(Exception):
    """No HTTP response: nothing is serving the endpoint."""


@dataclass(frozen=True)
class ShutdownResult:
    scope: str
    ok: bool
    message: str
    steps: tuple[str, ...] = field(default_factory=tuple)
    runtime_stopped: bool = False


def _http_get(url: str, timeout: float) -> tuple[int, object]:
    try:
        response = requests.get(url, timeout=timeout, allow_redirects=False)
    except requests.RequestException as exc:
        raise Unreachable(str(exc)) from exc
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, None


def _http_post(url: str, payload: Mapping[str, object], timeout: float) -> tuple[int, object]:
    response = requests.post(url, json=dict(payload), timeout=timeout, allow_redirects=False)
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, None


def _post_robot_json(url: str, payload: dict) -> dict:
    try:
        response = requests.post(url, json=payload, timeout=MUTATION_TIMEOUT_S, allow_redirects=False)
    except Exception as exc:
        raise RobotControlRejected(f"Robot backend request failed: {exc}") from exc
    try:
        body = response.json()
    except Exception:
        body = {}
    if response.status_code != 200 or not isinstance(body, dict) or body.get("ok") is not True:
        reason = body.get("error") if isinstance(body, dict) else None
        raise RobotControlRejected(str(reason or f"Robot backend HTTP {response.status_code}"))
    return body


def _database_path(root: Path, env: Mapping[str, str]) -> Path:
    path = Path(env.get("BYBITSCANNER_PAPER_DB") or "paper_runtime.sqlite3")
    return path if path.is_absolute() else root / path


def read_robot_state(database_path: Path) -> tuple[str, str] | None:
    """Durable Robot (mode, recovery_status), read-only; never creates or migrates the DB."""
    if not database_path.exists():
        return None
    try:
        connection = sqlite3.connect(database_path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            row = connection.execute(
                "SELECT mode, recovery_status FROM robot_runtime_state WHERE trading_account_id = ?",
                ("paper",),
            ).fetchone()
        finally:
            connection.close()
    except sqlite3.Error as exc:
        raise SafeStopError("durable Robot state is unreadable") from exc
    return None if row is None else (str(row[0]), str(row[1]))


def read_robot_runtime_epoch(database_path: Path) -> tuple[str, str, str | None, int, int] | None:
    """Full durable Robot epoch (mode, recovery_status, reason, version, updated_at_ms).

    Read-only; never creates or migrates the DB. Used to bind the interrupted
    STOP recovery to the exact epoch written by ``stop_robot``.
    """
    if not database_path.exists():
        return None
    try:
        connection = sqlite3.connect(database_path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            row = connection.execute(
                "SELECT mode, recovery_status, reason, version, updated_at_ms "
                "FROM robot_runtime_state WHERE trading_account_id = ?",
                ("paper",),
            ).fetchone()
        finally:
            connection.close()
    except sqlite3.Error as exc:
        raise SafeStopError("durable Robot epoch is unreadable") from exc
    return None if row is None else (str(row[0]), str(row[1]), row[2], int(row[3]), int(row[4]))


def read_open_robot_ownership(database_path: Path) -> bool:
    """Read-only proof that a Robot trade or OPEN candidate still owns work.

    An absent, unreadable, or inconsistent ledger is never interpreted as drained.
    This does not attest FLAT or pending order quiescence; canonical stop and
    backend shutdown retain those separate gates.
    """
    if not database_path.exists():
        raise SafeStopError("Robot ownership evidence is unavailable")
    try:
        connection = sqlite3.connect(database_path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            # Both ledgers must come from one durable read snapshot: an
            # in-flight candidate->trade transition must not disappear between
            # separate autocommit SELECT statements.
            connection.execute("BEGIN")
            for table, condition in (
                ("robot_trades", "exit_time_ms IS NULL"),
                ("robot_candidates",
                 "status IS NULL OR status NOT IN "
                 "('BOX_PLAN_ONLY','APPROVED','CLOSED','EXPIRED','INVALIDATED')"),
            ):
                row = connection.execute(
                    f"SELECT 1 FROM {table} WHERE trading_account_id=? AND ({condition}) LIMIT 1",
                    ("paper",),
                ).fetchone()
                if row is not None:
                    return True
            return False
        finally:
            connection.close()
    except sqlite3.Error as exc:
        raise SafeStopError("Robot ownership evidence is unreadable") from exc


def _assert_legacy_paper_quiescence(connection: sqlite3.Connection) -> None:
    # Full runtime shutdown must not orphan even non-Robot PAPER exposure:
    # Backend owns its STOP/TAKE protection. Preserve open positions in place
    # and refuse termination until they close naturally. Never liquidate them.
    #
    # APPROVED alone is not live ownership: canonical stop_robot() may
    # leave an inert APPROVED row after proving no working entry LIMIT.
    # Any non-flat position blocks regardless of its Robot candidate origin;
    # an APPROVED candidate on that symbol remains specifically ambiguous.
    # Exceptional shutdown may bypass a saturated owner queue, but cannot
    # bypass the durable admission freeze. A still-enabled PAPER_AUTO can
    # enqueue fresh work as soon as the SQLite writer reservation ends.
    modes = connection.execute(
        "SELECT mode FROM robot_autopilot_state WHERE trading_account_id='paper'"
    ).fetchall()
    if len(modes) != 1 or modes[0][0] != "OFF":
        raise SafeStopError("legacy PAPER shutdown blocked: Autopilot OFF unproven")
    # Reject unknown ownership statuses before interpreting any candidate as
    # inert. SQL IN/NOT IN otherwise silently excludes NULL.
    unknown_candidate = connection.execute(
        """SELECT 1 FROM robot_candidates WHERE trading_account_id='paper'
           AND (status IS NULL OR status NOT IN
                ('BOX_PLAN_ONLY','APPROVED','OPEN','CLOSED','EXPIRED','INVALIDATED'))
           LIMIT 1"""
    ).fetchone()
    if unknown_candidate is not None:
        raise SafeStopError("legacy PAPER shutdown blocked by unknown Robot candidate status")
    active_candidates = connection.execute(
        """SELECT symbol, status FROM robot_candidates
           WHERE trading_account_id='paper' AND status IN ('APPROVED', 'OPEN')"""
    ).fetchall()
    open_candidate_symbols = {
        str(symbol).strip().upper()
        for symbol, status in active_candidates
        if str(status) == "OPEN"
    }
    approved_candidate_symbols = {
        str(symbol).strip().upper()
        for symbol, status in active_candidates
        if str(status) == "APPROVED"
    }

    open_trade_rows = connection.execute(
        """SELECT symbol FROM robot_trades
           WHERE trading_account_id='paper' AND exit_time_ms IS NULL"""
    ).fetchall()
    open_trade_symbols = {
        str(row[0]).strip().upper() for row in open_trade_rows
    }

    active_limits = int(connection.execute(
        """SELECT COUNT(*) FROM paper_limit_orders
           WHERE trading_account_id='paper'
             AND (status IS NULL OR status NOT IN ('filled', 'cancelled'))"""
    ).fetchone()[0])
    positions = connection.execute(
        """SELECT symbol, side, quantity, sync_state FROM position_projections
           WHERE trading_account_id='paper'"""
    ).fetchall()
    unresolved_obligations = int(connection.execute(
        """SELECT COUNT(*) FROM paper_protection_obligations
           WHERE trading_account_id='paper'
             AND (status IS NULL OR status!='RESOLVED')"""
    ).fetchone()[0])
    # The exceptional legacy lifecycle is no bypass for in-flight or
    # ambiguous PAPER commands and reconciliation checkpoints. Match the
    # canonical owner's terminal-state contract; absent tables fail closed.
    unfinished_commands = int(connection.execute(
        """SELECT COUNT(*) FROM trading_commands WHERE trading_account_id='paper'
           AND (current_state IS NULL OR current_state NOT IN
                ('filled','cancelled','amended','rejected','failed','owner_attested_closed'))"""
    ).fetchone()[0])
    unfinished_checkpoints = int(connection.execute(
        """SELECT COUNT(*) FROM reconciliation_checkpoints
           WHERE trading_account_id='paper' AND completed_at_ms IS NULL"""
    ).fetchone()[0])

    non_flat_symbols: set[str] = set()
    for symbol, side, raw_quantity, sync_state in positions:
        quantity = Decimal(str(raw_quantity))
        if not quantity.is_finite() or quantity < 0:
            raise InvalidOperation
        # An internally inconsistent net projection cannot prove that a
        # legacy backend has no Robot-owned exposure. Preserve genuine
        # non-Robot Long/Short positions across shutdown; do not flatten them.
        if (
            side not in ("Flat", "Long", "Short")
            or (side == "Flat") != (quantity == 0)
            or sync_state not in ("synced", "synchronized")
        ):
            raise SafeStopError(
                "legacy PAPER shutdown blocked by inconsistent position projection"
            )
        if side != "Flat":
            normalized = str(symbol).strip().upper()
            if not normalized:
                raise ValueError("blank PAPER position symbol")
            non_flat_symbols.add(normalized)

    ambiguous_approved_exposure = sorted(
        non_flat_symbols & approved_candidate_symbols
    )

    if open_candidate_symbols:
        raise SafeStopError(
            "legacy PAPER shutdown blocked by OPEN Robot candidates: "
            + ",".join(sorted(open_candidate_symbols))
        )
    if open_trade_symbols:
        raise SafeStopError(
            "legacy PAPER shutdown blocked by open Robot trades: "
            + ",".join(sorted(open_trade_symbols))
        )
    if active_limits:
        raise SafeStopError("legacy PAPER shutdown blocked by working PAPER limits")
    if ambiguous_approved_exposure:
        raise SafeStopError(
            "legacy PAPER shutdown blocked by pending Robot exposure: "
            + ",".join(ambiguous_approved_exposure)
        )
    # The legacy exact-process fallback has no owner-side protection seal.
    # Do not terminate a Backend still protecting manual/non-Robot exposure.
    if non_flat_symbols:
        raise SafeStopError(
            "legacy PAPER shutdown blocked by protected PAPER exposure: "
            + ",".join(sorted(non_flat_symbols))
        )
    if unresolved_obligations:
        raise SafeStopError("legacy PAPER shutdown blocked by unresolved protection obligations")
    if unfinished_commands:
        raise SafeStopError("legacy PAPER shutdown blocked by unfinished PAPER commands")
    if unfinished_checkpoints:
        raise SafeStopError("legacy PAPER shutdown blocked by unfinished reconciliation checkpoints")


def prove_legacy_paper_quiescence(database_path: Path) -> None:
    """Read-only snapshot proof that an old PAPER backend owns no durable Robot work."""
    if not database_path.exists():
        raise SafeStopError("legacy PAPER database is unavailable")
    try:
        connection = sqlite3.connect(database_path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            connection.execute("BEGIN")
            _assert_legacy_paper_quiescence(connection)
        finally:
            connection.close()
    except SafeStopError:
        raise
    except (sqlite3.Error, InvalidOperation, TypeError, ValueError) as exc:
        raise SafeStopError("legacy PAPER durable shutdown evidence is unreadable") from exc


@contextmanager
def hold_legacy_paper_quiescence(database_path: Path) -> Iterator[None]:
    """Freeze PAPER SQLite writers after proving quiescence; never edit durable state.

    BEGIN IMMEDIATE takes SQLite's writer reservation before the final legacy
    process proof. query_only is then enabled before any project query so this
    helper cannot modify rows itself. If another writer is active, acquisition
    waits only a bounded interval for the current transaction to finish; an
    unresolved writer still fails closed.
    """
    if not database_path.exists():
        raise SafeStopError("legacy PAPER database is unavailable")
    connection = None
    try:
        connection = sqlite3.connect(
            database_path.resolve().as_uri() + "?mode=rw", uri=True,
            timeout=LEGACY_WRITER_BARRIER_TIMEOUT_S,
        )
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("PRAGMA query_only=ON")
        _assert_legacy_paper_quiescence(connection)
    except SafeStopError:
        if connection is not None:
            connection.close()
        raise
    except (sqlite3.Error, InvalidOperation, TypeError, ValueError) as exc:
        if connection is not None:
            connection.close()
        raise SafeStopError("legacy PAPER durable shutdown barrier is unavailable") from exc
    try:
        yield
    finally:
        try:
            connection.rollback()
        finally:
            connection.close()


@dataclass(frozen=True)
class LegacyBackendProof:
    process_instance_id: str
    build_sha: str


class RuntimeShutdown:
    def __init__(
        self,
        *,
        root: Path = PROJECT_ROOT,
        env: Mapping[str, str] | None = None,
        get: Callable[[str, float], tuple[int, object]] = _http_get,
        post: Callable[[str, Mapping[str, object], float], tuple[int, object]] = _http_post,
        robot_state: Callable[[], tuple[str, str] | None] | None = None,
        robot_epoch: Callable[[], tuple[str, str, str | None, int, int] | None] | None = None,
        open_robot_ownership: Callable[[], bool] | None = None,
        stop_robot_fn: Callable[[], object] | None = None,
        pause_robot_fn: Callable[[], object] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        legacy_resolver: Callable[[str, str, int, Path], tuple[int, ...]] = resolve_legacy_chain,
        listener_probe: Callable[[str, int], tuple[int, ...]] = probe_listener_pids,
        legacy_terminator: Callable[[tuple[int, ...]], None] = terminate_exact_pids,
        legacy_paper_quiescence: Callable[[], None] | None = None,
        legacy_paper_guard: Callable[[], ContextManager[None]] | None = None,
        complete_interrupted_stop_fn: Callable[[tuple], object] | None = None,
        progress: Callable[[str], None] | None = None,
        dual_orphan_handoff: Callable[[], str] | None = None,
        proven_one_flat_orphan_handoff: Callable[[], str] | None = None,
        take_closed_approved_handoff: Callable[[], str] | None = None,
        legacy_supported: bool | None = None,
    ) -> None:
        env = dict(os.environ if env is None else env)
        # The exact-PID legacy fallbacks (and the SQLite writer barrier that precedes them) exist on
        # Windows only. Elsewhere every path that would need them fails closed (issue #627).
        self._legacy_supported = legacy_fallback_supported() if legacy_supported is None else legacy_supported
        database_path = _database_path(root, env)
        self._root = root
        self._expected = expected_database_identity(root, env)
        self._backend = (env.get("BYBITSCANNER_PAPER_BACKEND_URL") or DEFAULT_BACKEND_URL).rstrip("/")
        port = env.get("BYBITSCANNER_TELEGRAM_MONITORING_PORT") or DEFAULT_TELEGRAM_PORT
        self._telegram = f"http://127.0.0.1:{port}"
        self._legacy_resolver = legacy_resolver
        self._listener_probe = listener_probe
        self._legacy_terminator = legacy_terminator
        self._legacy_paper_quiescence = (
            legacy_paper_quiescence
            or (lambda: prove_legacy_paper_quiescence(database_path))
        )
        self._legacy_paper_guard = (
            legacy_paper_guard
            or (lambda: hold_legacy_paper_quiescence(database_path))
        )
        self._complete_interrupted_stop = (
            complete_interrupted_stop_fn
            or (lambda epoch: complete_interrupted_stop_after_sync_failure(
                expected_epoch=epoch, database_path=database_path,
            ))
        )
        self._get = get
        self._post = post
        self._robot_state = robot_state or (lambda: read_robot_state(database_path))
        self._robot_epoch = robot_epoch or (lambda: read_robot_runtime_epoch(database_path))
        self._open_robot_ownership = open_robot_ownership or (
            lambda: read_open_robot_ownership(database_path)
        )
        self._stop_robot = stop_robot_fn or (lambda: stop_robot(
            http_post=_post_robot_json, database_path=database_path, backend_url=self._backend,
        ))
        self._pause_robot = pause_robot_fn or (lambda: pause_robot(
            http_post=_post_robot_json, database_path=database_path, backend_url=self._backend,
        ))
        self._sleep = sleep
        self._monotonic = monotonic
        self._progress = progress or (lambda _message: None)
        # Preserve the existing one-shot exceptional callback slot. Normal
        # STOP never gets one, and two competing handoffs cannot be selected.
        if sum(
            candidate is not None for candidate in (
                dual_orphan_handoff, proven_one_flat_orphan_handoff,
                take_closed_approved_handoff,
            )
        ) > 1:
            raise SafeStopError("ambiguous_protected_flat_handoff")
        self._take_closed_approved_handoff = take_closed_approved_handoff
        self._dual_orphan_handoff = (
            dual_orphan_handoff or proven_one_flat_orphan_handoff
            or take_closed_approved_handoff
        )

    def _mark(self, message: str) -> None:
        try:
            self._progress(message)
        except Exception:
            # Diagnostics must never make safe shutdown less safe.
            pass

    def run(
        self, scope: str, *, before_mutation: Callable[[], bool] | None = None,
    ) -> ShutdownResult:
        """Optional release fence: seal intent only after read-only identity probes."""
        if scope not in SCOPES:
            return ShutdownResult(scope, False, f"unknown shutdown scope {scope!r}")
        steps: list[str] = []
        try:
            return self._run(scope, steps, before_mutation=before_mutation)
        except (SafeStopError, RobotControlRejected) as exc:
            return ShutdownResult(scope, False, f"STOP BLOCKED: {exc}", tuple(steps))

    def _require_known_drain_owner_identity(self, expected_build_sha: str) -> None:
        """Read-only exact PAPER owner identity shared by continuation phases."""
        if self._probe_backend() != PRESENT:
            raise SafeStopError("known drain: original PAPER Backend is absent")
        try:
            status, health = self._get(
                self._backend + "/api/health", PROBE_TIMEOUT_S,
            )
        except Unreachable as exc:
            raise SafeStopError("known drain: exact running build unavailable") from exc
        if (status != 200 or not isinstance(health, dict)
                or health.get("ok") is not True
                or health.get("component") != "paper_backend"
                or health.get("mode") != "paper"
                or health.get("paper_live_safe") is not True
                or health.get("database_identity") != self._expected
                or not isinstance(health.get("process_instance_id"), str)
                or not health["process_instance_id"]
                or health.get("build_sha") != expected_build_sha
                or not isinstance(expected_build_sha, str)
                or len(expected_build_sha) != 40):
            raise SafeStopError("known drain: running SHA differs from pinned installed build")
        self._probe_telegram()  # When present, must match the same PAPER DB.

    def require_known_natural_drain_ready(self, expected_build_sha: str) -> None:
        """Read-only gate for a durably proved previous PAUSED drain refusal."""
        self._require_known_drain_owner_identity(expected_build_sha)
        self._require_scanner_stopped()
        self._require_autopilot_off()
        if self._robot_state() != ("ROBOT_RUNNING", "PAUSED"):
            raise SafeStopError("known drain: Robot no longer PAUSED")
        if self._open_robot_ownership():
            raise SafeStopError("known drain: OPEN Robot ownership remains")
        if not self._protection_quiescent():
            raise SafeStopError("known drain: protection/exposure still active or unproven")

    def require_known_unsealed_shutdown_ready(
        self, expected_build_sha: str, expected_instance: str,
    ) -> None:
        """Read-only final-phase gate for a separately proved unsealed refusal."""
        self._require_known_drain_owner_identity(expected_build_sha)
        status, health = self._get(self._backend + "/api/health", PROBE_TIMEOUT_S)
        if (status != 200 or not isinstance(health, dict)
                or not expected_instance
                or health.get("process_instance_id") != expected_instance
                or health.get("build_sha") != expected_build_sha
                or health.get("database_identity") != self._expected
                or health.get("paper_live_safe") is not True):
            raise SafeStopError("unsealed shutdown: exact owner changed")
        self._require_scanner_stopped()
        self._require_autopilot_off()
        if self._robot_state() != ROBOT_STOPPED_PAIR:
            raise SafeStopError("unsealed shutdown: Robot no longer STOPPED")
        if self._open_robot_ownership() or not self._protection_quiescent():
            raise SafeStopError("unsealed shutdown: ownership or protection not quiescent")
        self._legacy_paper_quiescence()

    def continue_known_unsealed_shutdown(
        self, expected_build_sha: str, expected_instance: str,
    ) -> ShutdownResult:
        """Complete only Backend/Telegram after the coordinator seals one attempt.

        No OFF, Scanner STOP, Robot STOP, reconciliation, arm retirement, or
        legacy process handoff. The canonical Backend endpoint still proves
        durable and in-process quiescence atomically before sealing.
        """
        steps: list[str] = []
        try:
            self.require_known_unsealed_shutdown_ready(expected_build_sha, expected_instance)
            telegram = self._probe_telegram()
            self.require_known_unsealed_shutdown_ready(expected_build_sha, expected_instance)
            if self._legacy_supported:
                raise SafeStopError("unsealed shutdown: requires canonical VPS endpoint")
            steps.append(self._shutdown(
                self._backend + "/api/runtime/shutdown", self._backend + "/api/health",
                "PAPER backend", BACKEND, "backend",
            ))
            if telegram == PRESENT:
                steps.append(self._shutdown(
                    self._telegram + "/shutdown", self._telegram + "/health",
                    "Telegram monitoring", TELEGRAM, "telegram",
                ))
            return ShutdownResult(SCOPE_ALL, True, "Runtime STOPPED.", tuple(steps),
                                  runtime_stopped=True)
        except (SafeStopError, RobotControlRejected) as exc:
            return ShutdownResult(SCOPE_ALL, False, f"STOP CONTINUATION BLOCKED: {exc}",
                                  tuple(steps))

    def require_interrupted_stop_resume_ready(
        self, expected_build_sha: str,
        expected_epoch: tuple[str, str, str | None, int, int],
    ) -> str:
        """Prove the live owner and exact lost-sync STOP epoch without mutation."""
        self._require_known_drain_owner_identity(expected_build_sha)
        status, health = self._get(self._backend + "/api/health", PROBE_TIMEOUT_S)
        process_instance = health.get("process_instance_id") if isinstance(health, dict) else None
        if (status != 200 or not isinstance(process_instance, str)
                or not process_instance.strip()
                or not isinstance(expected_epoch, tuple) or len(expected_epoch) != 5
                or expected_epoch[:2] != ("ROBOT_STOPPED", "RECONCILIATION_REQUIRED")
                or self._robot_state() != expected_epoch[:2]):
            raise SafeStopError("interrupted stop: exact owner or durable epoch changed")
        self._require_scanner_stopped()
        self._require_autopilot_off()
        if self._open_robot_ownership() or not self._protection_quiescent():
            raise SafeStopError("interrupted stop: ownership or protection not quiescent")
        self._legacy_paper_quiescence()
        return process_instance

    def continue_interrupted_stop_after_sync_failure(
        self, expected_build_sha: str, expected_instance: str,
        expected_epoch: tuple[str, str, str | None, int, int],
    ) -> ShutdownResult:
        """Seal the proven durable STOP, then run only final shutdown phases.

        The earlier synchronize-pending-entries POST is never sent again.
        The caller must fsync its one-shot continuation receipt before entry.
        """
        try:
            instance = self.require_interrupted_stop_resume_ready(
                expected_build_sha, expected_epoch,
            )
            if instance != expected_instance:
                raise SafeStopError("interrupted stop: original process instance changed")
            self._complete_interrupted_stop(expected_epoch)
            if self._robot_state() != ROBOT_STOPPED_PAIR:
                raise SafeStopError("interrupted stop: durable completion unproven")
            # Reuse the canonical exact-owner Backend/Telegram finalizer. It
            # contains no Robot STOP or pending-entry synchronization call.
            return self.continue_known_unsealed_shutdown(
                expected_build_sha, expected_instance,
            )
        except (SafeStopError, RobotControlRejected) as exc:
            return ShutdownResult(
                SCOPE_ALL, False, f"STOP CONTINUATION BLOCKED: {exc}",
            )

    def pause_frozen_ready_for_drain(self, expected_build_sha: str) -> None:
        """Canonical PAUSE of the exact READY owner after admission freeze.

        The release coordinator must already hold its lifecycle lock, seal the
        one-shot continuation and prove durable FLAT ownership. No STOP, trade
        close or reconciliation is authorized here. An uncertain PAUSE is
        never replayed; the caller must retain the invocation fence.
        """
        self._require_known_drain_owner_identity(expected_build_sha)
        self._require_scanner_stopped()
        self._require_autopilot_off()
        if self._robot_state() != ("ROBOT_RUNNING", "READY"):
            raise SafeStopError("known drain: frozen Robot no longer READY")
        if self._open_robot_ownership():
            raise SafeStopError("known drain: OPEN Robot ownership remains")
        self._pause_robot()
        self.require_known_natural_drain_ready(expected_build_sha)

    def continue_known_natural_drain(self, expected_build_sha: str) -> ShutdownResult:
        """Complete only the remaining, guarded phases; no freeze/PAUSE replay.

        The caller MUST first verify a protected per-target known-refusal
        receipt, exact installed release and a once-only continuation marker.
        The same canonical _run enforces all final Robot/protection/Backend
        shutdown gates rather than introducing a second stop implementation.
        """
        steps: list[str] = []
        try:
            self.require_known_natural_drain_ready(expected_build_sha)
            return self._run(SCOPE_ALL, steps, known_drain_continuation=expected_build_sha)
        except (SafeStopError, RobotControlRejected) as exc:
            return ShutdownResult(SCOPE_ALL, False, f"STOP CONTINUATION BLOCKED: {exc}", tuple(steps))

    def freeze_ingress_for_required_recovery(self) -> tuple[str, ...]:
        """Freeze new PAPER admissions only; retain Robot, protection and Backend.

        This is the first internal phase of an explicitly authorized one-action
        start/recovery, not a complete stop. Reuse canonical OFF/STOP transitions
        and their existing no-replay/identity checks.
        """
        steps: list[str] = []
        if self._probe_backend() != PRESENT:
            raise SafeStopError("PAPER Backend absent; recovery not attempted")
        self._probe_telegram()  # if present, must match this PAPER DB
        if self._freeze_autopilot():
            steps.append("autopilot:off")
        if self._stop_scanner():
            steps.append("scanner:stop")
        self._require_autopilot_off()
        self._require_scanner_stopped()
        return tuple(steps)

    def _run(self, scope: str, steps: list[str], *,
             known_drain_continuation: str | None = None,
             before_mutation: Callable[[], bool] | None = None) -> ShutdownResult:
        # Only the initial read-only identity phase may be retried. A temporarily
        # unreachable live listener is never interpreted as an absent owner.
        # Ordinary STOP surfaces and previously sealed continuations retain
        # their existing behavior; a release may re-probe this boundary once.
        def initial_probe(probe: Callable[[], str], label: str) -> str:
            try:
                return probe()
            except InitialOwnerHealthUnavailable:
                if before_mutation is None:
                    raise
                self._mark(f"{label}: one read-only identity re-probe before STOP intent")
                self._sleep(POLL_INTERVAL_S)
                observed = probe()
                if observed != PRESENT:
                    raise SafeStopError(f"{label}: live owner disappeared during identity re-probe")
                return observed

        # Both identities are proven before the first mutation of anything.
        self._mark("probing PAPER backend identity")
        backend = initial_probe(self._probe_backend, "PAPER backend")
        self._mark(f"PAPER backend: {backend}")
        self._mark("probing Telegram monitoring identity")
        telegram = initial_probe(self._probe_telegram, "Telegram monitoring")
        self._mark(f"Telegram monitoring: {telegram}")

        if known_drain_continuation is not None:
            # Recheck the exact PAUSED/no-exposure boundary immediately before
            # the canonical phase engine. No new PAUSE or admission freeze is
            # issued if the host no longer has the proven paused ownership.
            self.require_known_natural_drain_ready(known_drain_continuation)

        legacy_starved = (
            self._legacy_supported
            and backend == PRESENT
            and scope == SCOPE_ALL
            and self._robot_state() == ROBOT_STOPPED_PAIR
            and self._legacy_owner_queue_starved()
        )
        # The initial Autopilot GET is observation, not a STOP mutation.
        # Do not poison a release's one-shot fence on a failed read.
        initial_mode = None
        if (before_mutation is not None and backend == PRESENT
                and scope == SCOPE_ALL and not legacy_starved):
            initial_mode = self._read_autopilot_mode()
        # A missing Backend cannot reconcile or stop a running Robot. This
        # is a read-only refusal, not an irreversible STOP attempt. Preserve
        # the later state recheck for races and all existing shutdown gates.
        if before_mutation is not None and backend == ABSENT and scope == SCOPE_ALL:
            state = self._robot_state()
            if state not in (ROBOT_STOPPED_PAIR, None):
                raise SafeStopError(
                    f"Robot is {state} but the PAPER backend is unavailable to stop it"
                )

        # Seal before the first possible mutation, including legacy shutdown.
        if before_mutation is not None and before_mutation() is not True:
            raise SafeStopError("release STOP intent unproven; no runtime mutation")

        if legacy_starved:
            self._mark("using proven legacy starvation shutdown path")
            return self._shutdown_starved_legacy_runtime(telegram, steps)

        if backend == PRESENT:
            if scope == SCOPE_ALL:
                self._mark("freezing Autopilot before Scanner/Robot shutdown")
                frozen = (self._freeze_autopilot() if initial_mode is None
                          else self._freeze_autopilot(initial_mode=initial_mode))
                if frozen:
                    steps.append("autopilot:off")
            self._mark("requesting Scanner STOPPED")
            if self._stop_scanner():
                steps.append("scanner:stop")
            self._mark("Scanner STOPPED confirmed")
            if scope == SCOPE_ALL:
                # Revalidate after Scanner STOP: another controller may have
                # re-enabled PAPER_AUTO while the stop was in flight.
                self._require_autopilot_off()
                # A concurrent owner may restart Scanner after STOP's own
                # acknowledgement. Fence Robot mutations at this boundary,
                # not only at the final Backend shutdown preflight.
                self._require_scanner_stopped()
                state = self._robot_state()
                if (state == ("ROBOT_RUNNING", "RECONCILIATION_REQUIRED")
                        and self._take_closed_approved_handoff is not None):
                    # The old Backend cannot account an already TAKE-closed
                    # legacy APPROVED owner. An explicit owner-approved
                    # immutable FLAT proof is required before bypassing the
                    # old reconcile that is known to fail this exact shape.
                    # The callback re-proves under SQLite writer reservation.
                    return self._finish_dual_orphan_handoff(telegram, steps)
                if state == ("ROBOT_RUNNING", "RECONCILIATION_REQUIRED"):
                    self._mark("requesting Robot reconciliation")
                    try:
                        self._reconcile_robot()
                    except ReconcileDurablyUnresolved:
                        if self._dual_orphan_handoff is None:
                            raise
                        return self._finish_dual_orphan_handoff(telegram, steps)
                    self._mark("Robot reconciliation confirmed")
                    steps.append("robot:reconcile")
                    state = self._robot_state()
                    if state not in ROBOT_STOPPABLE:
                        raise SafeStopError(
                            "Robot reconcile did not establish a legal stoppable state; runtime kept alive"
                        )
                if known_drain_continuation is not None and state != ("ROBOT_RUNNING", "PAUSED"):
                    raise SafeStopError("known drain: Robot state changed before STOP")
                if state in ROBOT_STOPPABLE:
                    if known_drain_continuation is not None and self._open_robot_ownership():
                        raise SafeStopError("known drain: Robot ownership reopened before STOP")
                    self._mark("requesting Robot STOPPED")
                    try:
                        self._stop_robot()
                    except RobotControlRejected as exc:
                        # OPEN ownership permits admission freeze, not shutdown
                        # or any forced liquidation of protected PAPER positions.
                        known_open = (
                            str(exc).startswith("stop_robot is rejected while OPEN Robot trades remain:")
                            or str(exc).startswith(
                                "stop_robot is rejected while a Robot-owned position is open;"
                            )
                        )
                        if not known_open or state not in ROBOT_STOPPABLE:
                            raise
                        if state == ("ROBOT_RUNNING", "READY"):
                            self._pause_robot()
                            steps.append("robot:pause")
                        # A previous bounded attempt may already have PAUSED
                        # admission. Resuming must not issue an illegal second
                        # pause or reinterpret an unknown stop result as success.
                        if self._robot_state() != ("ROBOT_RUNNING", "PAUSED"):
                            raise SafeStopError(
                                "Robot PAUSED postcondition unproven; backend retained for protection"
                            )
                        # An explicit rejection is a known, non-ambiguous outcome.
                        # Allow a bounded natural STOP/TAKE drain in the same
                        # operation, keeping Backend/protection alive throughout.
                        # Never issue Market, cancel protection or replay an
                        # uncertain mutation. A second stop is legal only after
                        # read-only durable OPEN ownership has disappeared.
                        self._mark("waiting for natural Robot trade drain")
                        deadline = self._monotonic() + NATURAL_ROBOT_DRAIN_WAIT_S
                        while True:
                            if self._robot_state() != ("ROBOT_RUNNING", "PAUSED"):
                                raise SafeStopError(
                                    "Robot PAUSED ownership changed during drain; backend retained"
                                )
                            self._require_scanner_stopped()
                            self._require_autopilot_off()
                            if not self._open_robot_ownership():
                                break
                            if self._monotonic() >= deadline:
                                # A legacy Flat/OPEN Robot ledger can never drain
                                # naturally: no position remains to hit STOP/TAKE.
                                # Only an explicitly opted-in, incident-scoped
                                # immutable proof may take this alternate route.
                                # The proof itself blocks any real exposure,
                                # active candidates, LIMIT or unhealthy coverage.
                                if self._dual_orphan_handoff is not None:
                                    return self._finish_dual_orphan_handoff(
                                        telegram, steps,
                                        expected_robot_state=("ROBOT_RUNNING", "PAUSED"),
                                    )
                                raise SafeStopError(
                                    "Robot PAUSED with OPEN trade: natural drain incomplete; "
                                    "backend retained for STOP/TAKE protection"
                                ) from exc
                            self._sleep(min(POLL_INTERVAL_S, deadline - self._monotonic()))
                        self._mark("natural Robot ownership drain confirmed; requesting Robot STOPPED")
                        self._stop_robot()
                    steps.append("robot:stop")
                    self._mark("Robot STOPPED confirmed")
                elif state == STOPPED_REQUIRED:
                    # Canonical recovery of a proven interrupted STOP: only the
                    # exact lost-synchronize epoch, with the backend itself
                    # re-confirming pending-entry safety before the durable
                    # completion. Any other REQUIRED reason still fails closed.
                    self._mark("recovering interrupted Robot STOP after synchronize timeout")
                    self._recover_interrupted_stop()
                    steps.append("robot:interrupted-stop-completed")
                    state = self._robot_state()
                    if state != ROBOT_STOPPED_PAIR:
                        raise SafeStopError(
                            "interrupted stop completion unproven; runtime kept alive"
                        )
                elif state != ROBOT_STOPPED_PAIR:
                    raise SafeStopError(f"Robot state {state} requires the PAPER backend; runtime kept alive")

        state = self._robot_state()
        if state is None and backend == PRESENT:
            # A live backend always initializes the durable Robot row; absence is unproven.
            raise SafeStopError("durable Robot state is unavailable; runtime kept alive")
        if state not in (ROBOT_STOPPED_PAIR, None):
            if scope == SCOPE_SCANNER:
                # A competing owner may have restarted Scanner after its
                # STOP acknowledgement. Do not report a false stopped state.
                self._require_scanner_stopped()
                return ShutdownResult(
                    scope, True, f"Scanner STOPPED; Robot {state[0]}/{state[1]} keeps the runtime alive.",
                    tuple(steps),
                )
            raise SafeStopError(f"Robot is {state} but the PAPER backend is unavailable to stop it")

        if backend == PRESENT:
            self._mark("checking Robot protection quiescence")
        if backend == PRESENT and not self._protection_quiescent():
            if scope == SCOPE_SCANNER:
                self._require_scanner_stopped()
                return ShutdownResult(
                    scope, True, "Scanner STOPPED; Robot protection coverage keeps the runtime alive.",
                    tuple(steps),
                )
            # A stopped Robot can still share the PAPER backend with protected
            # non-Robot exposure. Wait for natural STOP/TAKE only when the
            # coverage explicitly reports EXPOSURE; never retire its coverage.
            drained = self._wait_for_natural_exposure_drain()
            if not (drained and self._protection_quiescent()):
                self._mark("retiring stale entry protection coverage")
                legacy_proof = self._retire_entry_coverage()
                if legacy_proof is None:
                    steps.append("protection:retire-entry-arms")
                    if not self._protection_quiescent():
                        raise SafeStopError("Robot protection coverage is still active; runtime kept alive")
                else:
                    steps.append("protection:legacy-entry-proof")
                    # The old backend has no monitor idle guard. Freeze SQLite writers
                    # before the final process proof so an already in-flight pre-stop
                    # tick cannot create a durable LIMIT between proof and termination.
                    # Read-only HTTP proof must precede BEGIN IMMEDIATE:
                    # legacy health and protection handlers may need the same
                    # SQLite writer slot. Do not call them under the barrier.
                    backend_chain = self._prove_legacy_entry_backend_chain(legacy_proof)
                    # Recheck live protection after PID-chain resolution but
                    # before taking SQLite's writer slot.
                    self._require_temporary_entry_arm_shape()
                    with self._legacy_paper_guard():
                        self._terminate_legacy_entry_backend(legacy_proof, backend_chain)
                        steps.append("backend:legacy-terminate")
                    # One-shot termination is complete. Backend cleanup may
                    # need SQLite's writer slot before the listener disappears.
                    # No further durable-state-dependent action is retried.
                    self._wait_legacy_listener_gone()
                    self._wait_gone(self._backend + "/api/health", "PAPER backend")
                    # Preserve operator control until the backend is proven
                    # gone. Never terminate Telegram first on a failed proof
                    # or an ambiguous legacy backend termination.
                    if telegram == PRESENT:
                        steps.append(self._shutdown(
                            self._telegram + "/shutdown", self._telegram + "/health",
                            "Telegram monitoring", TELEGRAM, "telegram",
                        ))
                    return ShutdownResult(
                        scope, True, "Runtime STOPPED.", tuple(steps), runtime_stopped=True,
                    )

        # The PAPER backend may still reject a shutdown on fresh durable work
        # even after earlier Robot/protection preflight. Keep Telegram alive for
        # owner control and diagnosis until backend exit has been confirmed.
        # This also supports retry after a partial stop (backend absent).
        if backend == PRESENT:
            # Final Scanner re-proof applies to both scopes. The scanner-only
            # path can also reach Backend shutdown when Robot is STOPPED.
            self._require_scanner_stopped()
            if scope == SCOPE_ALL:
                # Another controller may have enabled PAPER_AUTO while
                # Robot/protection were drained.
                self._require_autopilot_off()
            self._mark("shutting down PAPER backend")
            steps.append(self._shutdown(
                self._backend + "/api/runtime/shutdown", self._backend + "/api/health",
                "PAPER backend", BACKEND, "backend",
            ))
        if telegram == PRESENT:
            steps.append(self._shutdown(
                self._telegram + "/shutdown", self._telegram + "/health", "Telegram monitoring",
                TELEGRAM, "telegram",
            ))
        return ShutdownResult(scope, True, "Runtime STOPPED.", tuple(steps), runtime_stopped=True)

    def _listener_pids(self, base_url: str, label: str) -> tuple[int, ...]:
        location = urlsplit(base_url)
        host = location.hostname or ""
        port = location.port or 0
        try:
            return tuple(self._listener_probe(host, port))
        except LegacyOwnerUnproven as exc:
            raise SafeStopError(
                f"{label} health is unreachable and listener state cannot be proven; runtime kept alive"
            ) from exc

    def _probe_backend(self) -> str:
        try:
            status, health = self._get(self._backend + "/api/health", PROBE_TIMEOUT_S)
        except Unreachable:
            listeners = self._listener_pids(self._backend, "PAPER backend")
            if not listeners:
                return ABSENT
            self._mark(
                "PAPER backend health unavailable but listener is alive: "
                + ",".join(str(pid) for pid in listeners)
            )
            location = urlsplit(self._backend)
            try:
                chain = tuple(self._legacy_resolver(
                    BACKEND, location.hostname or "", location.port or 0, self._root,
                ))
            except LegacyOwnerUnproven as exc:
                raise InitialOwnerHealthUnavailable(
                    "PAPER backend listener is alive but exact ownership cannot be proven; "
                    "runtime kept alive"
                ) from exc
            self._mark(f"PAPER backend exact listener chain: {chain}")
            # Read-only health is safe to retry. A live proven listener must
            # never be collapsed into ABSENT merely because its serialized
            # owner queue delayed /api/health.
            self._legacy_backend_attribution()
            try:
                final_chain = tuple(self._legacy_resolver(
                    BACKEND, location.hostname or "", location.port or 0, self._root,
                ))
            except LegacyOwnerUnproven as exc:
                raise SafeStopError(
                    "PAPER backend ownership changed during identity recovery; runtime kept alive"
                ) from exc
            if final_chain != chain:
                raise SafeStopError(
                    "PAPER backend process chain changed during identity recovery; runtime kept alive"
                )
            return PRESENT
        if (
            status == 200 and isinstance(health, dict) and health.get("ok") is True
            and health.get("component") == "paper_backend" and health.get("mode") == "paper"
            and health.get("database_identity") == self._expected
        ):
            return PRESENT
        raise SafeStopError("PAPER backend identity does not match the configured PAPER DB")

    def _probe_telegram(self) -> str:
        try:
            _status, health = self._get(self._telegram + "/health", PROBE_TIMEOUT_S)
        except Unreachable:
            listeners = self._listener_pids(self._telegram, "Telegram monitoring")
            if not listeners:
                return ABSENT
            location = urlsplit(self._telegram)
            try:
                chain = tuple(self._legacy_resolver(
                    TELEGRAM, location.hostname or "", location.port or 0, self._root,
                ))
            except LegacyOwnerUnproven as exc:
                raise InitialOwnerHealthUnavailable(
                    "Telegram listener is alive but exact ownership cannot be proven; runtime kept alive"
                ) from exc
            raise InitialOwnerHealthUnavailable(
                f"Telegram listener is alive at proven chain {chain} but health is unavailable; "
                "runtime kept alive"
            )
        if (
            isinstance(health, dict) and health.get("component") == "telegram_monitoring"
            and health.get("database_identity") == self._expected
        ):
            return PRESENT
        raise SafeStopError("Telegram monitoring identity does not match the configured PAPER DB")

    def _read_autopilot_mode(self) -> str:
        try:
            status, body = self._get(self._backend + "/api/robot/autopilot", PROBE_TIMEOUT_S)
        except Exception as exc:
            raise SafeStopError(
                "Autopilot state unavailable; runtime kept alive"
            ) from exc
        if (
            status != 200 or not isinstance(body, dict)
            or body.get("ok") is not True
            or body.get("trading_account_id") != {"value": "paper"}
            or body.get("mode") not in ("OFF", "SHADOW", "PAPER_AUTO")
        ):
            raise SafeStopError("Autopilot state unproven; runtime kept alive")
        return body["mode"]

    def _freeze_autopilot(self, *, initial_mode: str | None = None) -> bool:
        """Close PAPER_AUTO entry decisions first; never retry an unknown POST."""
        url = self._backend + "/api/robot/autopilot"
        # A previously OFF observation may have drifted while sealing the
        # release intent. Preserve the original fresh OFF check before Scanner.
        mode = (self._read_autopilot_mode()
                if initial_mode in (None, "OFF") else initial_mode)
        if mode == "OFF":
            return False
        try:
            status, body = self._post(url, {"mode": "OFF"}, MUTATION_TIMEOUT_S)
        except Exception as exc:
            raise SafeStopError(
                "Autopilot OFF outcome unknown; not retried; runtime kept alive"
            ) from exc
        if (status != 200 or not isinstance(body, dict)
                or body.get("ok") is not True
                or body.get("trading_account_id") != {"value": "paper"}
                or body.get("mode") != "OFF"):
            raise SafeStopError(
                "Autopilot OFF rejected or unconfirmed; runtime kept alive"
            )
        try:
            observed = self._read_autopilot_mode()
        except SafeStopError as exc:
            raise SafeStopError(
                "Autopilot OFF postcondition unavailable; runtime kept alive"
            ) from exc
        if observed != "OFF":
            raise SafeStopError(
                "Autopilot OFF postcondition unproven; runtime kept alive"
            )
        return True

    def _require_autopilot_off(self) -> None:
        """Read-only proof after Scanner STOP; never mutate on drift."""
        try:
            status, body = self._get(self._backend + "/api/robot/autopilot", PROBE_TIMEOUT_S)
        except Exception as exc:
            raise SafeStopError("Autopilot OFF post-Scanner state unavailable; runtime kept alive") from exc
        if not (
            status == 200 and isinstance(body, dict) and body.get("ok") is True
            and body.get("trading_account_id") == {"value": "paper"}
            and body.get("mode") == "OFF"
        ):
            raise SafeStopError("Autopilot OFF post-Scanner state unproven; runtime kept alive")

    def _stop_scanner(self) -> bool:
        """One phase-aware STOP; no duplicate mutation when already stopped.

        Return whether STOP was issued. A proved STOPPED scanner is a
        successful no-op after a partial shutdown; any unknown state blocks.
        """
        try:
            status, body = self._get(
                self._backend + "/api/scanner/status", PROBE_TIMEOUT_S,
            )
        except Exception as exc:
            raise SafeStopError(
                "Scanner state unavailable before STOP; runtime kept alive"
            ) from exc
        if (status != 200 or not isinstance(body, dict)
                or body.get("ok") is not True):
            raise SafeStopError(
                "Scanner state unproven before STOP; runtime kept alive"
            )
        mode = body.get("mode")
        if mode == "SCANNER_STOPPED":
            return False
        # The Scanner owner accepts STOP from both RUNNING and PAUSED.
        # A prior owner pause must not paralyze the canonical full shutdown.
        if mode not in ("SCANNER_RUNNING", "SCANNER_PAUSED"):
            raise SafeStopError(
                "Scanner is not in a legal stoppable state; runtime kept alive"
            )

        try:
            status, body = self._post(
                self._backend + "/api/scanner/stop", {}, MUTATION_TIMEOUT_S,
            )
        except Exception as exc:
            raise SafeStopError("Scanner stop outcome is unknown; not retried") from exc
        if status != 200 or not isinstance(body, dict) or body.get("ok") is not True:
            raise SafeStopError("Scanner stop was rejected")
        # A successful command acknowledgement is not proof that Scanner
        # stopped. Never proceed to Robot/protection on stale state.
        self._require_scanner_stopped()
        return True

    def _recover_interrupted_stop(self) -> None:
        """Complete a proven STOP whose pending-entry response timed out.

        Legal only for the exact STOPPED/RECONCILIATION_REQUIRED epoch whose
        reason is ``_INTERRUPTED_STOP_SYNC_REASON`` -- the shape ``stop_robot``
        writes after committing its durable STOP while the canonical
        synchronize-pending-entries response was lost. The ambiguous original
        POST is never replayed as such; instead the canonical endpoint must
        itself re-confirm safety on this pass: an affirmative ``ok=true``
        response whose ``unresolved_candidate_ids`` and
        ``still_pending_protection`` fields are both present and exactly
        ``[]`` -- absence, null or a wrong type is unproven and blocks the
        recovery. Only that fresh proof permits
        the durable completion via ``complete_interrupted_stop_after_sync_failure``.
        Any other durable reason, owner, or synchronization outcome fails
        closed with the runtime kept alive.
        """
        epoch = self._robot_epoch()
        if (epoch is None or not isinstance(epoch, tuple) or len(epoch) != 5
                or epoch[:2] != STOPPED_REQUIRED):
            raise SafeStopError("interrupted stop recovery: durable epoch changed; runtime kept alive")
        if epoch[2] != _INTERRUPTED_STOP_SYNC_REASON:
            raise SafeStopError(
                f"Robot state {epoch[:2]} is not a proven interrupted stop; runtime kept alive"
            )
        self._require_scanner_stopped()
        self._require_autopilot_off()
        try:
            status, body = self._post(
                self._backend + "/api/robot/synchronize-pending-entries", {},
                MUTATION_TIMEOUT_S,
            )
        except Exception as exc:
            raise SafeStopError(
                "interrupted stop recovery: synchronize outcome unknown; "
                "not retried; runtime kept alive"
            ) from exc
        unresolved = body.get("unresolved_candidate_ids") if isinstance(body, dict) else None
        pending = body.get("still_pending_protection") if isinstance(body, dict) else None
        # Safety must be affirmatively proven by the backend response itself:
        # both evidence lists must be present and exactly empty. Absence, null
        # or a wrong type is an unproven shape and blocks the recovery.
        if (status != 200 or not isinstance(body, dict) or body.get("ok") is not True
                or not isinstance(unresolved, list) or unresolved
                or not isinstance(pending, list) or pending):
            raise SafeStopError(
                "interrupted stop recovery: synchronization did not prove pending-entry "
                "safety; runtime kept alive"
            )
        self._complete_interrupted_stop(epoch)

    def _reconcile_robot(self) -> None:
        # The backend owns evidence and recovery. Never retry an ambiguous mutation.
        try:
            status, body = self._post(self._backend + "/api/robot/reconcile", {}, MUTATION_TIMEOUT_S)
        except Exception as exc:
            raise SafeStopError(
                "Robot reconcile outcome is unknown; not retried; runtime kept alive"
            ) from exc
        if (
            status == 409 and isinstance(body, dict)
            and body.get("ok") is False and body.get("success") is False
            and body.get("recovery_status") == "RECONCILIATION_REQUIRED"
        ):
            raise ReconcileDurablyUnresolved(
                "Robot reconcile returned durable REQUIRED ownership; runtime kept alive"
            )
        if (
            status != 200 or not isinstance(body, dict)
            or body.get("ok") is not True or body.get("success") is not True
        ):
            raise SafeStopError(
                "Robot reconcile did not confirm success; not retried; runtime kept alive"
            )

    def _finish_dual_orphan_handoff(
        self, telegram: str, steps: list[str], *,
        expected_robot_state: tuple[str, str] = ("ROBOT_RUNNING", "RECONCILIATION_REQUIRED"),
    ) -> ShutdownResult:
        """One guarded fallback after durable REQUIRED or proven PAUSED drain exhaustion.

        The separately owner-authorized callback performs the final immutable
        dual-lot proof, exact PID/listener check and single protected SIGINT.
        Never perform this on HTTP 503, timeout, lost response or state drift.
        """
        if self._dual_orphan_handoff is None:
            raise SafeStopError("dual orphan handoff was not authorized")
        self._require_scanner_stopped()
        self._require_autopilot_off()
        if self._robot_state() != expected_robot_state:
            raise SafeStopError("Robot state changed before dual orphan handoff")
        self._mark("checking immutable Flat/OPEN evidence before one-shot handoff")
        try:
            result = self._dual_orphan_handoff()
        except Exception as exc:
            raise SafeStopError(
                "dual orphan handoff blocked or outcome unknown: "
                f"{type(exc).__name__}: {exc}; do not retry or deploy"
            ) from exc
        if result != "INTERRUPT_EXIT_OBSERVED: backend exit; restart not performed":
            raise SafeStopError(
                "dual orphan handoff backend exit unproven; not retried; no deploy"
            )
        steps.append(
            "backend:take-closed-approved-handoff"
            if self._take_closed_approved_handoff is not None
            else "backend:dual-orphan-handoff"
        )
        if telegram == PRESENT:
            steps.append(self._shutdown(
                self._telegram + "/shutdown", self._telegram + "/health",
                "Telegram monitoring", TELEGRAM, "telegram",
            ))
        return ShutdownResult(
            SCOPE_ALL, True, "Runtime STOPPED after protected exceptional FLAT handoff.",
            tuple(steps), runtime_stopped=True,
        )

    def _require_legacy_fallback(self, what: str) -> None:
        if not self._legacy_supported:
            raise SafeStopError(
                f"{what} has no graceful shutdown endpoint and the legacy process fallback is "
                "unavailable on this platform (Linux/systemd); nothing was terminated; runtime kept alive"
            )

    def _retire_entry_coverage(self) -> LegacyBackendProof | None:
        if self._robot_state() != ROBOT_STOPPED_PAIR:
            raise SafeStopError("Robot is not fully STOPPED; runtime kept alive")
        try:
            status, body = self._post(
                self._backend + "/api/runtime/retire-entry-coverage",
                {"database_identity": self._expected}, MUTATION_TIMEOUT_S,
            )
        except Exception as exc:
            raise SafeStopError("Entry coverage retirement outcome is unknown; not retried; runtime kept alive") from exc
        if status in (404, 501):
            self._require_legacy_fallback("PAPER backend entry-coverage retirement")
            return self._prove_legacy_entry_coverage()
        if status != 200 or not isinstance(body, dict) or body.get("ok") is not True:
            raise SafeStopError("Entry coverage retirement was not confirmed; runtime kept alive")
        protection = body.get("protection")
        if (
            not isinstance(protection, dict) or protection.get("healthy") is not True
            or protection.get("covered_symbols") != [] or protection.get("armed_symbols") != []
            or protection.get("unhealthy_symbols") != {}
        ):
            raise SafeStopError("Entry coverage is not proven quiescent; runtime kept alive")
        return None

    def _legacy_backend_attribution(self) -> LegacyBackendProof:
        # The legacy /api/health handler itself runs through the serialized
        # PAPER owner queue. During ingress saturation a read-only identity
        # re-proof can therefore time out or return paper_runtime_unavailable
        # even while the exact backend process is still alive. GET is safe to
        # retry; mutations remain strictly single-attempt.
        deadline = self._monotonic() + LEGACY_HEALTH_REPROOF_WAIT_S
        attempts = 0
        while True:
            attempts += 1
            remaining = deadline - self._monotonic()
            timeout = min(PROBE_TIMEOUT_S, max(0.1, remaining))
            transient = None
            try:
                status, health = self._get(self._backend + "/api/health", timeout)
            except Unreachable:
                transient = "transport unavailable"
                status, health = None, None
            else:
                if (
                    status == 200 and isinstance(health, dict) and health.get("ok") is True
                    and health.get("component") == "paper_backend" and health.get("mode") == "paper"
                    and health.get("database_identity") == self._expected
                ):
                    process_instance_id = health.get("process_instance_id")
                    build_sha = health.get("build_sha")
                    if not isinstance(process_instance_id, str) or not process_instance_id.strip():
                        raise SafeStopError("legacy PAPER backend process instance is unproven")
                    if not isinstance(build_sha, str):
                        raise SafeStopError("legacy PAPER backend build attribution is unproven")
                    return LegacyBackendProof(process_instance_id.strip(), build_sha.strip())
                if (
                    status == 503 and isinstance(health, dict)
                    and health.get("error") == "paper_runtime_unavailable"
                ):
                    transient = "serialized owner unavailable"
                else:
                    raise SafeStopError("legacy PAPER backend identity changed before termination")

            if self._monotonic() >= deadline:
                raise SafeStopError(
                    "legacy PAPER backend identity re-proof timed out while owner queue was overloaded"
                )
            self._mark(
                f"legacy backend identity re-proof delayed ({transient}); "
                f"retrying read-only probe attempt {attempts + 1}"
            )
            self._sleep(POLL_INTERVAL_S)

    def _require_scanner_stopped(self) -> None:
        # Modern Scanner commits STOPPED before its child-supervisor has fully
        # returned. Poll only the read-only worker observation off the PAPER
        # owner, and never advance Robot/Backend shutdown with a live child.
        # Legacy runtimes without this optional proof preserve their existing
        # shutdown semantics for upgrade compatibility.
        deadline = self._monotonic() + SCANNER_WORKER_DRAIN_WAIT_S
        while True:
            try:
                status, body = self._get(
                    self._backend + "/api/scanner/status", PROBE_TIMEOUT_S,
                )
            except Unreachable as exc:
                raise SafeStopError(
                    "Scanner state is unavailable from legacy PAPER backend"
                ) from exc
            if not (
                status == 200 and isinstance(body, dict) and body.get("ok") is True
                and body.get("mode") == "SCANNER_STOPPED"
            ):
                raise SafeStopError(
                    "Scanner is not proven STOPPED on legacy PAPER backend"
                )
            if "worker_quiescent" not in body:
                return  # Pre-upgrade backend; retain its existing proof.
            settled = body["worker_quiescent"]
            if settled is True:
                return
            if settled is not False:
                raise SafeStopError(
                    "Scanner worker quiescence evidence is malformed; backend retained"
                )
            if self._monotonic() >= deadline:
                raise SafeStopError(
                    "Scanner STOPPED but child is still active; backend retained"
                )
            self._sleep(min(POLL_INTERVAL_S, deadline - self._monotonic()))

    def _require_temporary_entry_arm_shape(self) -> dict[str, object]:
        try:
            status, health = self._get(
                self._backend + "/api/robot/protection-health", PROBE_TIMEOUT_S,
            )
        except Unreachable as exc:
            raise SafeStopError("Robot protection health is unavailable") from exc
        if status != 200 or not isinstance(health, dict):
            raise SafeStopError("legacy Robot protection shape is unavailable")
        covered = health.get("covered_symbols")
        armed = health.get("armed_symbols")
        roles = health.get("coverage_roles")
        unhealthy = health.get("unhealthy_symbols")
        healthy = health.get("healthy")
        if (
            not isinstance(covered, (list, tuple))
            or not isinstance(armed, (list, tuple))
            or not isinstance(roles, dict)
            or not isinstance(unhealthy, dict)
            or not isinstance(healthy, bool)
        ):
            raise SafeStopError("legacy Robot protection shape is unavailable")
        if (
            any(not isinstance(item, str) or not item.strip() for item in (*covered, *armed))
            or any(not isinstance(key, str) or not key.strip() for key in roles)
            or any(not isinstance(key, str) or not key.strip() for key in unhealthy)
            or any(not isinstance(value, str) or not value.strip() for value in unhealthy.values())
        ):
            raise SafeStopError("legacy Robot protection shape is malformed")
        covered_set = {item.strip().upper() for item in covered}
        armed_set = {item.strip().upper() for item in armed}
        normalized_roles = {
            str(key).strip().upper(): str(value).strip().upper()
            for key, value in roles.items()
        }
        normalized_unhealthy = {
            str(key).strip().upper(): str(value).strip().lower()
            for key, value in unhealthy.items()
        }
        if (
            not covered_set
            or len(covered_set) != len(covered)
            or len(armed_set) != len(armed)
            or covered_set != armed_set
            or set(normalized_roles) != covered_set
            or any(role != "ENTRY_PENDING" for role in normalized_roles.values())
        ):
            raise SafeStopError("remaining legacy protection is not stale temporary ENTRY_PENDING coverage")
        # A pre-retirement legacy backend can become unhealthy only because
        # market-data admission overflowed while these orphan temporary arms
        # were still subscribed. Once Scanner + Robot are STOPPED and the
        # durable quiescence proof confirms no candidate/order/exposure/
        # obligation exists, there is no trading ownership left for that lost
        # continuity to protect. Accept only this exact transient reason.
        if normalized_unhealthy:
            if (
                healthy is not False
                or not set(normalized_unhealthy).issubset(covered_set)
                or any(reason != "ingress_overflow" for reason in normalized_unhealthy.values())
            ):
                raise SafeStopError("legacy Robot protection unhealthy state is not shutdown-safe")
        elif healthy is not True:
            raise SafeStopError("legacy Robot protection health flag is inconsistent")
        return health

    def _require_legacy_owner_queue_starved(self) -> None:
        health = self._require_temporary_entry_arm_shape()
        if health.get("healthy") is not False:
            raise SafeStopError("legacy Robot protection is not in overflow recovery state")
        ingress = health.get("ingress")
        if not isinstance(ingress, dict):
            raise SafeStopError("legacy protection ingress diagnostics are unavailable")
        capacity = ingress.get("capacity")
        high_watermark = ingress.get("high_watermark")
        if (
            not isinstance(capacity, int) or isinstance(capacity, bool) or capacity <= 0
            or not isinstance(high_watermark, int) or isinstance(high_watermark, bool)
            or high_watermark < capacity
        ):
            raise SafeStopError("legacy protection ingress saturation is not proven")

    def _legacy_owner_queue_starved(self) -> bool:
        try:
            self._require_legacy_owner_queue_starved()
            return True
        except SafeStopError:
            return False

    def _resolve_legacy_backend_chain_without_scanner(
        self, proof: LegacyBackendProof,
    ) -> tuple[int, ...]:
        if self._robot_state() != ROBOT_STOPPED_PAIR:
            raise SafeStopError("Robot is not fully STOPPED; runtime kept alive")
        # Starvation is only the entry trigger for this migration path. Once
        # selected, the owner queue may recover while we are proving durable
        # quiescence and shutting Telegram down. Recovery must not invalidate
        # the shutdown; the stable invariant is the exact stale ENTRY_PENDING
        # coverage shape plus Robot/process/durable ownership, not continued
        # ingress overflow.
        self._require_temporary_entry_arm_shape()
        if self._legacy_backend_attribution() != proof:
            raise SafeStopError("legacy PAPER backend identity changed before termination")
        location = urlsplit(self._backend)
        try:
            chain = tuple(self._legacy_resolver(
                BACKEND, location.hostname or "", location.port or 0, self._root,
            ))
        except LegacyOwnerUnproven as exc:
            raise SafeStopError(
                f"PAPER backend legacy ownership could not be proven ({exc}); nothing was terminated"
            ) from exc
        if self._legacy_backend_attribution() != proof:
            raise SafeStopError("legacy PAPER backend identity changed during ownership proof")
        return chain

    def _local_legacy_backend_chain(self) -> tuple[int, ...]:
        """Resolve exact backend process/listener ownership without HTTP."""
        location = urlsplit(self._backend)
        try:
            return tuple(self._legacy_resolver(
                BACKEND, location.hostname or "", location.port or 0, self._root,
            ))
        except LegacyOwnerUnproven as exc:
            raise SafeStopError(
                f"PAPER backend legacy ownership could not be proven ({exc}); nothing was terminated"
            ) from exc

    def _wait_legacy_listener_gone(self) -> None:
        """Observe backend listener exit after releasing the writer barrier; no HTTP."""
        deadline = self._monotonic() + EXIT_WAIT_S
        while self._monotonic() < deadline:
            if not self._listener_pids(self._backend, "PAPER backend"):
                return
            self._sleep(POLL_INTERVAL_S)
        raise SafeStopError("PAPER backend listener remained active after legacy termination")

    def _shutdown_starved_legacy_runtime(
        self, telegram: str, steps: list[str],
    ) -> ShutdownResult:
        # Migration-only escape hatch for a pre-fix backend whose serialized
        # owner queue is saturated by stale ENTRY_PENDING protection work.
        # Do not enqueue Scanner control behind that backlog. Instead prove the
        # Robot is already durably STOPPED and that no candidate/order/exposure
        # or protection obligation exists, freeze SQLite writers, then terminate
        # only the exact proven backend process chain. A stale Scanner RUNNING/
        # PAUSED row is safe here: Scanner is in this backend process and fresh
        # ScannerControlRuntime startup already recovers stale process state to
        # SCANNER_STOPPED.
        self._mark("proving legacy backend identity")
        proof = self._legacy_backend_attribution()
        self._mark("proving durable PAPER quiescence")
        try:
            self._legacy_paper_quiescence()
        except SafeStopError:
            raise
        except Exception as exc:
            raise SafeStopError("legacy PAPER durable shutdown evidence is unavailable") from exc

        # Complete all HTTP snapshots while the backend can still acquire
        # its owner writer slot. Repeat local process-chain attestation under
        # the barrier without any HTTP or foreign DB writer dependency.
        backend_chain = self._resolve_legacy_backend_chain_without_scanner(proof)
        # Catch coverage drift after the first local owner-chain proof. Never
        # make this HTTP observation inside the SQLite writer barrier.
        self._require_temporary_entry_arm_shape()
        self._mark("acquiring bounded SQLite writer barrier")
        with self._legacy_paper_guard():
            self._mark("SQLite writer barrier acquired")
            steps.append("runtime:legacy-starvation-proof")
            if self._robot_state() != ROBOT_STOPPED_PAIR:
                raise SafeStopError("Robot changed while legacy shutdown barrier was held")
            final_chain = self._local_legacy_backend_chain()
            if final_chain != backend_chain:
                raise SafeStopError("legacy PAPER backend process chain changed; nothing was terminated")
            self._mark(f"terminating exact legacy backend chain: {final_chain}")
            try:
                self._legacy_terminator(final_chain)
            except Exception as exc:
                raise SafeStopError(
                    f"PAPER backend legacy termination failed: {type(exc).__name__}"
                ) from exc
            steps.append("backend:legacy-starvation-terminate")
        # Wait outside the writer reservation: backend exit may require writes.
        self._wait_legacy_listener_gone()
        self._wait_gone(self._backend + "/api/health", "PAPER backend")
        # The Telegram control plane must survive any failed/ambiguous backend
        # exit. Only stop it after the exact legacy backend is observed gone.
        if telegram == PRESENT:
            self._mark("shutting down Telegram monitoring after backend exit")
            steps.append(self._shutdown(
                self._telegram + "/shutdown", self._telegram + "/health",
                "Telegram monitoring", TELEGRAM, "telegram",
            ))
        return ShutdownResult(
            SCOPE_ALL, True, "Runtime STOPPED.", tuple(steps), runtime_stopped=True,
        )

    def _prove_legacy_entry_coverage(self) -> LegacyBackendProof:
        if self._robot_state() != ROBOT_STOPPED_PAIR:
            raise SafeStopError("Robot is not fully STOPPED; runtime kept alive")
        self._require_scanner_stopped()
        self._require_temporary_entry_arm_shape()
        try:
            self._legacy_paper_quiescence()
        except SafeStopError:
            raise
        except Exception as exc:
            raise SafeStopError("legacy PAPER durable shutdown evidence is unavailable") from exc
        return self._legacy_backend_attribution()

    def _prove_legacy_entry_backend_chain(
        self, proof: LegacyBackendProof,
    ) -> tuple[int, ...]:
        if self._robot_state() != ROBOT_STOPPED_PAIR:
            raise SafeStopError("Robot is not fully STOPPED; runtime kept alive")
        self._require_scanner_stopped()
        self._require_temporary_entry_arm_shape()
        if self._legacy_backend_attribution() != proof:
            raise SafeStopError("legacy PAPER backend identity changed before termination")
        location = urlsplit(self._backend)
        try:
            chain = tuple(self._legacy_resolver(
                BACKEND, location.hostname or "", location.port or 0, self._root,
            ))
        except LegacyOwnerUnproven as exc:
            raise SafeStopError(
                f"PAPER backend legacy ownership could not be proven ({exc}); nothing was terminated"
            ) from exc
        if self._legacy_backend_attribution() != proof:
            raise SafeStopError("legacy PAPER backend identity changed during ownership proof")
        return chain

    def _terminate_legacy_entry_backend(
        self, proof: LegacyBackendProof, expected_chain: tuple[int, ...],
    ) -> None:
        # SQLite writer reservation is held by the caller. Re-prove the
        # exact backend process chain, then terminate it before Telegram:
        # operator control must survive an unknown backend outcome.
        if self._robot_state() != ROBOT_STOPPED_PAIR:
            raise SafeStopError("Robot is not fully STOPPED; runtime kept alive")
        # Only locally observed durable Robot state and the exact owner
        # process/listener chain are admissible while SQLite writers are
        # frozen. HTTP health/protection reads here can deadlock the owner.
        location = urlsplit(self._backend)
        try:
            final_chain = tuple(self._legacy_resolver(
                BACKEND, location.hostname or "", location.port or 0, self._root,
            ))
        except LegacyOwnerUnproven as exc:
            raise SafeStopError(
                f"PAPER backend legacy ownership could not be re-proven ({exc}); nothing was terminated"
            ) from exc
        if final_chain != expected_chain:
            raise SafeStopError("legacy PAPER backend process chain changed; nothing was terminated")
        try:
            self._legacy_terminator(final_chain)
        except Exception as exc:
            raise SafeStopError(f"PAPER backend legacy termination failed: {type(exc).__name__}") from exc

    def _wait_for_natural_exposure_drain(self) -> bool:
        """Bounded protection-only drain for exposure after Robot STOPPED.

        Returns False if no explicit EXPOSURE coverage is reported; the existing
        retirement gate then handles stale entry arms. No order or protection
        mutation occurs during this wait.
        """
        def exposure_present() -> bool:
            try:
                status, health = self._get(
                    self._backend + "/api/robot/protection-health", PROBE_TIMEOUT_S,
                )
            except Unreachable as exc:
                raise SafeStopError("PAPER exposure coverage unavailable during drain") from exc
            if (
                status != 200 or not isinstance(health, dict)
                or not isinstance(health.get("coverage_roles"), dict)
            ):
                raise SafeStopError("PAPER exposure coverage unproven during drain")
            roles = health["coverage_roles"]
            if any(not isinstance(key, str) or not key.strip()
                   or not isinstance(value, str) for key, value in roles.items()):
                raise SafeStopError("PAPER exposure coverage malformed during drain")
            if not any(role == "EXPOSURE" for role in roles.values()):
                # Legacy ENTRY_PENDING overflow has its own exact proof/retire
                # gate. An unrelated unhealthy flag must not preempt it here.
                return False
            if health.get("healthy") is not True:
                raise SafeStopError("protected PAPER exposure unhealthy during drain")
            return True

        if not exposure_present():
            return False
        self._mark("waiting for protected PAPER exposure to drain naturally")
        deadline = self._monotonic() + NATURAL_ROBOT_DRAIN_WAIT_S
        while True:
            self._require_scanner_stopped()
            self._require_autopilot_off()
            if self._robot_state() != ROBOT_STOPPED_PAIR:
                raise SafeStopError("Robot STOPPED changed during protected PAPER drain")
            if not exposure_present():
                return True
            if self._monotonic() >= deadline:
                raise SafeStopError(
                    "protected PAPER exposure remains open; backend retained for STOP/TAKE"
                )
            self._sleep(min(POLL_INTERVAL_S, deadline - self._monotonic()))

    def _protection_quiescent(self) -> bool:
        try:
            status, health = self._get(self._backend + "/api/robot/protection-health", PROBE_TIMEOUT_S)
        except Unreachable as exc:
            raise SafeStopError("Robot protection health is unavailable") from exc
        # Each field is a separate view of the same protection ownership.
        # Empty covered/armed lists alone do not prove quiescence if the
        # canonical role map still reports EXPOSURE or ENTRY_PENDING.
        # A failed/malformed API payload is not positive shutdown evidence.
        return (
            status == 200 and isinstance(health, dict)
            and health.get("ok") is True and health.get("healthy") is True
            and health.get("covered_symbols") == []
            and health.get("armed_symbols") == []
            and health.get("coverage_roles") == {}
            and health.get("unhealthy_symbols") == {}
        )

    def _shutdown(self, shutdown_url: str, health_url: str, name: str, kind: str, step: str) -> str:
        try:
            status, body = self._post(shutdown_url, {"database_identity": self._expected}, MUTATION_TIMEOUT_S)
        except Exception as exc:
            raise SafeStopError(f"{name} shutdown outcome is unknown; not retried") from exc
        if status in (404, 501):
            # Identity was proven by health and the graceful endpoint is absent: legacy process.
            self._require_legacy_fallback(name)
            step = f"{step}:legacy-terminate"
            self._terminate_legacy(health_url, name, kind)
        elif status != 200 or not isinstance(body, dict) or body.get("ok") is not True:
            reason = body.get("error") if isinstance(body, dict) else None
            raise SafeStopError(f"{name} refused shutdown: {reason or status}")
        else:
            step = f"{step}:shutdown"
        self._wait_gone(health_url, name)
        return step

    def _terminate_legacy(self, health_url: str, name: str, kind: str) -> None:
        location = urlsplit(health_url)
        try:
            chain = self._legacy_resolver(kind, location.hostname or "", location.port or 0, self._root)
        except LegacyOwnerUnproven as exc:
            raise SafeStopError(
                f"{name} is a legacy process without a shutdown endpoint and its ownership "
                f"could not be proven ({exc}); that legacy process was not terminated"
            ) from exc
        try:
            self._legacy_terminator(tuple(chain))
        except Exception as exc:
            raise SafeStopError(f"{name} legacy termination failed: {type(exc).__name__}") from exc

    def _wait_gone(self, health_url: str, name: str) -> None:
        deadline = self._monotonic() + EXIT_WAIT_S
        while self._monotonic() < deadline:
            try:
                self._get(health_url, PROBE_TIMEOUT_S)
            except Unreachable:
                # A saturated owner queue can make /health unreachable while
                # the process and its protection listener are still alive.
                # Never report Runtime STOPPED until the exact port is gone.
                if not self._listener_pids(health_url, name):
                    return
            self._sleep(POLL_INTERVAL_S)
        raise SafeStopError(f"{name} did not exit within {int(EXIT_WAIT_S)} s")


def launch_detached(scope: str, *, notify_chat: object | None = None, root: Path = PROJECT_ROOT) -> None:
    """Run this helper as an independent, windowless process (Telegram self-shutdown handoff)."""
    if scope not in SCOPES:
        raise ValueError(f"unknown shutdown scope {scope!r}")
    argv = [sys.executable, "-m", "tools.stop_robot_runtime", scope]
    if notify_chat is not None:
        argv += ["--notify-chat", str(notify_chat)]
    detach: dict[str, object]
    if os.name == "nt":
        detach = {"creationflags": (
            getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )}
    else:
        # Own session: the helper must outlive the Telegram worker it may shut down. The Telegram
        # unit sets KillMode=process so systemd does not reap the helper together with the worker.
        detach = {"start_new_session": True}
    subprocess.Popen(
        argv, cwd=str(root),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        **detach,
    )


def owner_text(result: ShutdownResult) -> str:
    if not result.ok:
        return "⛔ Остановка не выполнена: " + result.message.removeprefix("STOP BLOCKED: ")
    if result.runtime_stopped:
        return "✅ Остановлено: сканер, робот, Telegram и backend."
    return "⏹ Сканер остановлен. Робот продолжает работу — runtime оставлен."


def _notify(chat_id: str, text: str) -> None:
    try:
        import config
        import telegram_bot

        telegram_bot.send_message(config.TELEGRAM_TOKEN, chat_id, text)
    except Exception as exc:
        print(f"[STOP NOTIFY ERROR] {type(exc).__name__}")


USAGE = ("usage: python -m tools.stop_robot_runtime [all|scanner] "
         "[--notify-chat CHAT_ID] [--env-file PATH] "
         "[--dual-orphan-handoff-20261103 (separate owner runtime authorization required)]")


def _environment(env_file: Path | None) -> dict[str, str]:
    """Process environment, plus ``KEY=VALUE`` lines of ``--env-file`` (the systemd EnvironmentFile).

    An operator shell does not carry the unit's environment; without it the PAPER DB path, and so
    the DB identity the backend reports, would not match and the stop would (correctly) be blocked.
    """
    env = dict(os.environ)
    if env_file is not None:
        from tools.vps_check import parse_env_file

        env.update(parse_env_file(env_file))
    return env


def build_dual_orphan_handoff(env: Mapping[str, str]) -> Callable[[], str]:
    """Incident-only callback shared with the one-command release coordinator.

    Construction is not runtime authority. Call only after the explicit
    owner-selected --dual-orphan-handoff-20261103 option. Existing immutable
    proof, expected old SHA, exact PID and one-shot pidfd semantics are unchanged.
    """
    from tools.flat_paper_recovery_transition import (
        ROOT as VPS_ROOT, _service_pid, execute_flat_handoff,
    )
    from tools.paper_two_orphan_proof import INCIDENT_BACKEND_SHA

    def handoff() -> str:
        return execute_flat_handoff(
            db_path=_database_path(VPS_ROOT, env),
            expected_identity=expected_database_identity(VPS_ROOT, env),
            expected_pid=_service_pid(),
            expected_build_sha=INCIDENT_BACKEND_SHA,
            execute=True, dual_orphan_incident_20261103=True,
        )

    return handoff


def build_proven_one_flat_orphan_handoff(
    env: Mapping[str, str], expected_old_sha: str,
) -> Callable[[], str]:
    """Reuse the incident handoff machinery, not a second STOP controller.

    The callback is admitted only by an explicitly authorized one-action
    EDITOR_ONLY update; fresh frozen ownership is proved inside the same
    SQLite writer barrier as the one-shot PID-pinned signal.
    """
    from tools.flat_paper_recovery_transition import (
        ROOT as VPS_ROOT, _service_pid, execute_flat_handoff,
    )

    def handoff() -> str:
        return execute_flat_handoff(
            db_path=_database_path(VPS_ROOT, env),
            expected_identity=expected_database_identity(VPS_ROOT, env),
            expected_pid=_service_pid(),
            expected_build_sha=expected_old_sha,
            execute=True,
            proven_one_flat_orphan=True,
        )

    return handoff


def build_take_closed_approved_handoff(
    env: Mapping[str, str], expected_old_sha: str, *, execute: bool = True,
) -> Callable[[], str]:
    """Use the existing protected exit owner; no additional controller.

    execute=False is a read-only preflight before the STOP one-shot fence.
    execute=True re-proves under BEGIN IMMEDIATE and signals only the exact
    attested PID/listener; an ambiguous outcome is never retried.
    """
    from tools.flat_paper_recovery_transition import (
        ROOT as VPS_ROOT, _service_pid, execute_flat_handoff,
    )

    def handoff() -> str:
        return execute_flat_handoff(
            db_path=_database_path(VPS_ROOT, env),
            expected_identity=expected_database_identity(VPS_ROOT, env),
            expected_pid=_service_pid(),
            expected_build_sha=expected_old_sha,
            execute=execute,
            take_closed_approved=True,
        )

    return handoff


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    notify_chat = None
    env_file = None
    if "--env-file" in args:
        index = args.index("--env-file")
        if index + 1 >= len(args):
            print(USAGE)
            return 64
        env_file = Path(args[index + 1])
        del args[index:index + 2]
    if "--notify-chat" in args:
        index = args.index("--notify-chat")
        if index + 1 >= len(args):
            print(USAGE)
            return 64
        notify_chat = args[index + 1]
        del args[index:index + 2]
    # Opt-in is an exceptional runtime action, not part of ordinary STOP.
    # Never enable this on scanner-only or infer consent from a development PR.
    dual_handoff = "--dual-orphan-handoff-20261103" in args
    if dual_handoff:
        args.remove("--dual-orphan-handoff-20261103")
    if len(args) > 1 or (dual_handoff and args and args[0] != SCOPE_ALL):
        print(USAGE)
        return 64
    def progress(message: str) -> None:
        print(f"[STOP] {message}", flush=True)

    try:
        progress(f"starting scope={args[0] if args else SCOPE_ALL}")
        env = _environment(env_file)
        handoff = build_dual_orphan_handoff(env) if dual_handoff else None

        from tools.windows_lifecycle import lifecycle_lock
        with lifecycle_lock(PROJECT_ROOT):
            result = RuntimeShutdown(
                env=env, progress=progress, dual_orphan_handoff=handoff,
            ).run(args[0] if args else SCOPE_ALL)
    except Exception as exc:
        print(f"[STOP CRASH] {type(exc).__name__}: {exc}", flush=True)
        print(traceback.format_exc(), end="", flush=True)
        return 2

    print(result.message, flush=True)
    print("steps=" + ",".join(result.steps), flush=True)
    if notify_chat is not None:
        _notify(notify_chat, owner_text(result))
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
