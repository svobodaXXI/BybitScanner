"""Desktop bootstrap for one-action owner runtime intents (RUNTIME_INTENT_RECONCILER_PLAN.md §5.1).

Proves or prepares the canonical PAPER backend and Telegram worker for the
expected PAPER DB, then sends exactly one POST /api/runtime/intent. Robot and
Scanner transitions and their capability gates belong to that backend route;
this module only owns process bootstrap and dependency identity.

Usage: python -m tools.runtime_intent [ALL|SCANNER|ROBOT]
       python -m tools.runtime_intent --wait-backend   (readiness gate for dependent systemd units)

On Linux the backend and Telegram worker are owned by systemd units (deploy/systemd); the bootstrap
then waits for them and never spawns anything.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import time
from typing import Callable, Mapping
import urllib.error
import urllib.request
from urllib.parse import urlsplit

INTENTS = ("ALL", "SCANNER", "ROBOT")
DEFAULT_BACKEND_URL = "http://127.0.0.1:8765"
DEFAULT_TELEGRAM_PORT = "8766"
READY_TIMEOUT_S = 60.0
POLL_INTERVAL_S = 0.5
PROBE_TIMEOUT_S = 2.0
INTENT_TIMEOUT_S = 180.0

EXIT_OK = 0
EXIT_BOOTSTRAP_FAILED = 1
EXIT_BLOCKED = 2
EXIT_INTENT_ERROR = 3
EXIT_USAGE = 64

PROJECT_ROOT = Path(__file__).resolve().parents[1]

ABSENT = "absent"
STARTING = "starting"
READY = "ready"


OUTCOME_READY = "READY"
OUTCOME_BLOCKED = "BLOCKED"
OUTCOME_FAILED = "FAILED"
OUTCOME_ERROR = "ERROR"
OUTCOME_USAGE = "USAGE"

_EXIT_CODES = {
    OUTCOME_READY: EXIT_OK,
    OUTCOME_BLOCKED: EXIT_BLOCKED,
    OUTCOME_FAILED: EXIT_BOOTSTRAP_FAILED,
    OUTCOME_ERROR: EXIT_INTENT_ERROR,
    OUTCOME_USAGE: EXIT_USAGE,
}


@dataclass(frozen=True)
class BootstrapResult:
    intent: str
    outcome: str
    message: str
    changed: tuple[str, ...] = ()
    final: Mapping[str, str] = field(default_factory=dict)
    blocked_by: tuple[str, ...] = ()
    process_instance_id: str | None = None

    @property
    def ok(self) -> bool:
        return self.outcome == OUTCOME_READY

    @property
    def exit_code(self) -> int:
        return _EXIT_CODES[self.outcome]


class Unreachable(Exception):
    """No HTTP response at all: nothing is serving the endpoint (yet)."""


class Mismatch(Exception):
    """Something answered, but it is not the expected canonical dependency."""


class DependencyListenerStarting(Mismatch):
    """An existing dependency listener may still be initializing HTTP."""


class HttpResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.body = body

    def json(self):
        return json.loads(self.body.decode("utf-8"))


def http_get(url: str, timeout: float) -> HttpResponse:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return HttpResponse(response.status, response.read())
    except urllib.error.HTTPError as error:
        return HttpResponse(error.code, error.read())
    except OSError as error:
        raise Unreachable(str(error)) from error


def http_post_json(url: str, payload: Mapping[str, object], timeout: float) -> HttpResponse:
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return HttpResponse(response.status, response.read())
    except urllib.error.HTTPError as error:
        return HttpResponse(error.code, error.read())


# A backend this bootstrap creates is a PAPER runtime by construction: the global
# operator token and any LIVE gates of the parent environment must not reach it.
PAPER_SAFE_BACKEND_ENV = {
    "BYBITSCANNER_OPERATOR_TOKEN": "",
    "LIVE_MARKET_MUTATIONS_ENABLED": "false",
    "LIVE_MAINNET_AUTHORIZED": "false",
    "LIVE_MARKET_ACCEPTANCE_SINGLE_FLIGHT": "false",
    "LIVE_PARITY_MUTATIONS_ENABLED": "false",
    "LIVE_LIMIT_MUTATIONS_ENABLED": "false",
    "LIVE_MARKET_ACCEPTANCE_NOTIONAL_CEILING": "0",
    "LIVE_LIMIT_ACCEPTANCE_NOTIONAL_CEILING": "0",
    "LIVE_PARITY_MUTATION_SCOPE": "",
}


def paper_safe_backend_env(env: Mapping[str, str]) -> dict[str, str]:
    """Copy of ``env`` with every LIVE/operator input forced off; ``env`` is not mutated."""
    forced = {key.upper() for key in PAPER_SAFE_BACKEND_ENV}
    child = {key: value for key, value in env.items() if key.upper() not in forced}
    child.update(PAPER_SAFE_BACKEND_ENV)
    return child


TELEGRAM_EXCLUDED_CREDENTIALS = frozenset((
    "BYBITSCANNER_OPERATOR_TOKEN",
    "BYBITSCANNER_AUTOPILOT_OWNER_TOKEN",
    "BYBITSCANNER_SIGNAL_GEOMETRY_TOKEN",
))


def telegram_safe_env(env: Mapping[str, str]) -> dict[str, str]:
    """Do not pass unrelated operator credentials to the Telegram worker.

    Telegram handles external callbacks and may spawn child processes; it
    needs its own bot/Gateway/workspace configuration, not trading operator,
    Autopilot owner or geometry service credentials. Never log the values.
    """
    return {
        key: value for key, value in env.items()
        if key.upper() not in TELEGRAM_EXCLUDED_CREDENTIALS
    }


def spawn_console(argv: list[str], cwd: Path, env: Mapping[str, str] | None = None) -> None:
    """Start a dependency in its own visible console that closes when the child exits.

    Windows only. On Linux the PAPER backend and the Telegram worker are owned by
    their systemd units (``deploy/systemd``, issue #624); a second owner spawned
    here could race them, so the bootstrap fails closed and no intent is sent.
    """
    if os.name != "nt":
        raise OSError(
            "on Linux the PAPER backend and Telegram worker are owned by systemd "
            "(deploy/systemd); this bootstrap never spawns them"
        )
    subprocess.Popen(
        ["cmd.exe", "/c", *argv], cwd=str(cwd),
        env=None if env is None else dict(env),
        creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
    )


def backend_argv(root: Path) -> list[str]:
    return [str(root / "start_paper_backend.bat")]


def telegram_argv(root: Path, python: str) -> list[str]:
    return [python, str(root / "telegram_monitoring.py")]


def expected_database_identity(root: Path, env: Mapping[str, str]) -> str:
    """SQLiteStore.database_identity for the launcher's DB path, without opening SQLite."""
    path = Path(env.get("BYBITSCANNER_PAPER_DB") or "paper_runtime.sqlite3")
    if not path.is_absolute():
        path = root / path
    return hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()


def _json_or_none(response: HttpResponse):
    try:
        return response.json()
    except (ValueError, UnicodeDecodeError):
        return None



# Desktop errors must remain visible even if the shortcut's cmd window closes.
# Presentation only: no retry, no runtime state mutation, and no LIVE access.
_STARTUP_BLOCKER_TEXT = {
    "PAPER_LIVE_UNSAFE": "Изоляция PAPER от LIVE не подтверждена.",
    "SCANNER_ACCEPTANCE_NOT_READY": "Конфигурация полного прохода Scanner не готова.",
    "ROBOT_PROTECTION_UNHEALTHY": "Защита Robot неисправна или не подтверждена.",
    "ROBOT_STOPPED_RECONCILIATION_REQUIRED": "Robot остановлен, но требуется сверка.",
    "ROBOT_RECONCILIATION_REQUIRED": "Сверка Robot ещё не завершена.",
    "ROBOT_RECONCILIATION_FAILED": "Безопасная сверка Robot не удалась.",
    "ROBOT_START_FAILED": "Штатный запуск Robot завершился ошибкой.",
    "ROBOT_RESUME_FAILED": "Возобновление Robot завершилось ошибкой.",
    "ROBOT_NOT_CONVERGED": "Robot не достиг запрошенного состояния.",
    "ROBOT_STATE_UNKNOWN": "Состояние Robot не установлено.",
    "SCANNER_STATE_UNKNOWN": "Состояние Scanner не установлено.",
    "SCANNER_START_FAILED": "Запуск Scanner завершился ошибкой.",
    "SCANNER_RESUME_FAILED": "Возобновление Scanner завершилось ошибкой.",
    "SCANNER_NOT_RUNNING": "Scanner не перешёл в состояние RUNNING.",
}


def startup_issue_notice(result: BootstrapResult) -> str:
    """Bounded user-readable explanation of the existing failure result."""
    reason = "\n".join(
        f"- {code}: {_STARTUP_BLOCKER_TEXT.get(code, 'Защитная проверка не пройдена.')}"
        for code in result.blocked_by
    )
    if not reason:
        reason = result.message.replace("\x00", "").strip()[:650] or "Причина неизвестна."

    final = ", ".join(f"{key}={value}" for key, value in result.final.items()) or "неизвестно"
    changed = ", ".join(result.changed) or "нет подтверждённых"
    action = (
        "Исход команды неизвестен. Не повторяйте запуск вслепую: "
        "сначала проверьте состояние PAPER backend."
        if result.outcome == OUTCOME_ERROR else
        "Не обходите блокировку и не нажимайте «Запуск» повторно вслепую."
    )
    return (
        "BYBITSCANNER — ЗАПУСК НЕ ПОДТВЕРЖДЁН\n\n"
        f"Сценарий: {result.intent}\n"
        f"Результат: {result.outcome}\n"
        f"Причина:\n{reason}\n\n"
        f"Подтверждённые переходы: {changed}\n"
        f"Состояние компонентов: {final}\n\n"
        "Внимание: PAPER backend и Telegram могли уже запуститься, "
        "а Robot — частично изменить состояние. "
        "Это окно ничего не останавливает и не перезапускает.\n\n"
        f"{action}"
    )


def show_startup_issue_dialog(result: BootstrapResult) -> bool:
    """Show one foreground/topmost native Windows dialog; never raise or retry."""
    if os.name != "nt":
        return False
    try:
        import ctypes

        # MB_ICONERROR | MB_SETFOREGROUND | MB_TOPMOST.
        return bool(ctypes.windll.user32.MessageBoxW(
            None, startup_issue_notice(result),
            "BybitScanner — запуск заблокирован", 0x10 | 0x10000 | 0x40000,
        ))
    except Exception:
        return False


class RuntimeIntentBootstrap:
    def __init__(
        self,
        *,
        root: Path = PROJECT_ROOT,
        env: Mapping[str, str] | None = None,
        get: Callable[[str, float], HttpResponse] = http_get,
        post: Callable[[str, Mapping[str, object], float], HttpResponse] = http_post_json,
        spawn: Callable[[str, list[str], Path, Mapping[str, str] | None], None] | None = None,
        python: str = sys.executable,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        out: Callable[[str], None] = lambda line: print(line, flush=True),
        require_telegram: bool = True,
        systemd_managed: bool | None = None,
        listener_probe: Callable[[str, int], tuple[int, ...]] | None = None,
        expected_build_sha: str | None = None,
        diagnostic_start=None,
    ) -> None:
        if expected_build_sha is not None and not re.fullmatch(r"[0-9a-f]{40}", expected_build_sha):
            raise ValueError("invalid exact release SHA")
        self._diagnostic_start = diagnostic_start
        self._expected_build_sha = expected_build_sha
        self._release_instance = None
        self._require_telegram = require_telegram
        self._listener_probe = listener_probe
        # Linux (#627 contour): the backend and Telegram are started by their systemd units, so the
        # bootstrap only waits for them to prove READY and never spawns a second owner. An explicitly
        # injected ``spawn`` keeps the Windows console behaviour (used by tests on every platform).
        self._systemd_managed = (os.name != "nt" and spawn is None) if systemd_managed is None \
            else systemd_managed
        self._root = root
        self._env = dict(os.environ if env is None else env)
        self._get = get
        self._post = post
        self._spawn = spawn or (lambda _name, argv, cwd, env: spawn_console(argv, cwd, env))
        self._python = python
        self._sleep = sleep
        self._monotonic = monotonic
        self._out = out
        self._expected = expected_database_identity(root, self._env)
        self._backend = (
            self._env.get("BYBITSCANNER_PAPER_BACKEND_URL") or DEFAULT_BACKEND_URL
        ).rstrip("/")
        port = self._env.get("BYBITSCANNER_TELEGRAM_MONITORING_PORT") or DEFAULT_TELEGRAM_PORT
        self._telegram_health = f"http://127.0.0.1:{port}/health"

    def run(self, intent: str, *, desktop_notice: bool = False) -> int:
        result = self.execute(intent)
        self._out(result.message)
        if desktop_notice and not result.ok:
            # Only the desktop entrypoint can create a modal warning window.
            if not show_startup_issue_dialog(result):
                self._out("WARNING: startup warning window unavailable; start not confirmed.")
        return result.exit_code

    def execute(self, intent: str) -> BootstrapResult:
        if intent not in INTENTS:
            return BootstrapResult(
                intent, OUTCOME_USAGE,
                f"ERROR: unknown intent {intent!r}; expected one of {', '.join(INTENTS)}",
            )
        try:
            self._ensure(
                "PAPER backend", self._probe_backend, backend_argv(self._root),
                paper_safe_backend_env(self._env),
            )
            # A Telegram caller is itself the proven getUpdates owner; never probe/spawn over it.
            if self._require_telegram:
                self._ensure(
                    "Telegram monitoring", self._probe_telegram,
                    telegram_argv(self._root, self._python),
                    telegram_safe_env(self._env),
                )
        except (Mismatch, TimeoutError, OSError) as error:
            return BootstrapResult(
                intent, OUTCOME_FAILED, f"FAILED: {error}. Runtime intent {intent} was not sent.",
            )
        if self._expected_build_sha is not None:
            try:
                if self._probe_backend() != READY:
                    raise Mismatch("exact release owner no longer ready")
            except (Mismatch, OSError):
                return BootstrapResult(intent, OUTCOME_FAILED, "Exact release owner unproven; intent not sent.")
        result = self._send_intent(intent)
        if self._expected_build_sha is not None and result.ok:
            try:
                if self._probe_backend() != READY or (self._require_telegram and self._probe_telegram() != READY):
                    raise Mismatch("exact release owner no longer ready")
            except (Mismatch, OSError):
                return BootstrapResult(intent, OUTCOME_ERROR, "Exact release postcondition unproven; no retry.")
        if (self._diagnostic_start is not None and result.ok and intent in ("ALL", "ROBOT")
                and result.final.get("robot") == "READY"):
            try:
                self._diagnostic_start(out=self._out)
            except Exception:
                pass  # Diagnostics cannot change the confirmed trading result.
        return replace(result, process_instance_id=self._release_instance)

    def _ensure(
        self, name: str, probe: Callable[[], str], argv: list[str],
        child_env: Mapping[str, str] | None,
    ) -> None:
        listener_starting: DependencyListenerStarting | None = None

        def probe_during_startup() -> str:
            nonlocal listener_starting
            try:
                return probe()
            except DependencyListenerStarting as error:
                # The existing listener is not proof of health, but it is
                # sufficient reason not to spawn another dependency. Use the
                # same bounded readiness window as the normal cold start.
                if listener_starting is None:
                    self._out(f"Waiting for {name}: {error}")
                listener_starting = error
                return STARTING

        state = probe_during_startup()
        if state == READY:
            return
        if state == ABSENT:
            if self._systemd_managed:
                self._out(f"Waiting for {name} (started by its systemd unit)...")
            else:
                self._out(f"Starting {name}...")
                self._spawn(name, argv, self._root, child_env)
        deadline = self._monotonic() + READY_TIMEOUT_S
        while self._monotonic() < deadline:
            self._sleep(POLL_INTERVAL_S)
            if probe_during_startup() == READY:
                return
        owner = " (on Linux it is started by its systemd unit; nothing was spawned)" \
            if self._systemd_managed else ""
        detail = f"; observed during startup: {listener_starting}" if listener_starting else ""
        raise TimeoutError(f"{name} did not prove READY within {int(READY_TIMEOUT_S)} s{owner}{detail}")

    def wait_backend(self) -> int:
        """Readiness gate for dependent units: 0 once the canonical PAPER backend for the expected
        PAPER DB answers its health probe, 1 otherwise. Never spawns, never sends an intent."""
        deadline = self._monotonic() + READY_TIMEOUT_S
        while True:
            try:
                state = self._probe_backend()
            except DependencyListenerStarting:
                # systemd Type=simple can report started while the existing
                # listener has not yet exposed /api/health. Wait for the same
                # canonical Backend; never spawn/restart a second owner.
                state = STARTING
            except Mismatch as error:
                self._out(f"FAILED: {error}")
                return EXIT_BOOTSTRAP_FAILED
            if state == READY:
                break
            if self._monotonic() >= deadline:
                break
            self._sleep(POLL_INTERVAL_S)
        if state == READY:
            self._out("PAPER backend READY")
            return EXIT_OK
        self._out(f"FAILED: PAPER backend did not prove READY within {int(READY_TIMEOUT_S)} s")
        return EXIT_BOOTSTRAP_FAILED

    def _probe_backend(self) -> str:
        try:
            response = self._get(self._backend + "/api/health", PROBE_TIMEOUT_S)
        except Unreachable:
            # A saturated PAPER owner can time out on /health while still
            # owning the listener and SQLite. Never spawn a second backend
            # solely because HTTP is unreachable.
            from tools.legacy_runtime_process import LegacyOwnerUnproven, probe_listener_pids
            location = urlsplit(self._backend)
            try:
                probe = self._listener_probe or probe_listener_pids
                listeners = probe(location.hostname or "", location.port or 0)
            except (LegacyOwnerUnproven, ValueError) as exc:
                raise Mismatch("PAPER backend listener state cannot be proven; not starting another owner") from exc
            if listeners:
                raise DependencyListenerStarting("PAPER backend listener is alive but health is unavailable; not starting another owner")
            return ABSENT
        health = _json_or_none(response)
        if (
            response.status == 200
            and isinstance(health, dict)
            and health.get("ok") is True
            and health.get("component") == "paper_backend"
            and health.get("mode") == "paper"
            and health.get("database_identity") == self._expected
        ):
            if self._expected_build_sha is not None:
                instance = health.get("process_instance_id")
                if (health.get("build_sha") != self._expected_build_sha
                        or health.get("paper_live_safe") is not True
                        or not isinstance(instance, str) or not instance
                        or (self._release_instance is not None and instance != self._release_instance)):
                    raise Mismatch("exact PAPER release or process instance unproven")
                self._release_instance = instance
            return READY
        raise Mismatch(
            f"{self._backend} answered without proving the canonical PAPER backend "
            "for the expected PAPER DB"
        )

    def _probe_telegram(self) -> str:
        try:
            response = self._get(self._telegram_health, PROBE_TIMEOUT_S)
        except Unreachable:
            # HTTP timeout is not proof the getUpdates owner has exited.
            # Never start a duplicate Telegram polling worker over a live or
            # unprovable loopback listener.
            from tools.legacy_runtime_process import LegacyOwnerUnproven, probe_listener_pids
            location = urlsplit(self._telegram_health)
            try:
                probe = self._listener_probe or probe_listener_pids
                listeners = probe(location.hostname or "", location.port or 0)
            except (LegacyOwnerUnproven, ValueError) as exc:
                raise Mismatch("Telegram listener state cannot be proven; not starting another worker") from exc
            if listeners:
                raise DependencyListenerStarting("Telegram listener is alive but health is unavailable; not starting another worker")
            return ABSENT
        health = _json_or_none(response)
        if not isinstance(health, dict) or health.get("component") != "telegram_monitoring":
            raise Mismatch(f"{self._telegram_health} is not the Telegram monitoring worker")
        identity = health.get("database_identity")
        if health.get("status") == "ready" and response.status == 200:
            if identity == self._expected:
                return READY
            raise Mismatch("Telegram monitoring is READY for a different or unproven PAPER DB")
        if health.get("status") == "not_ready":
            if identity is not None and identity != self._expected:
                raise Mismatch("Telegram monitoring is starting for a different PAPER DB")
            return STARTING
        raise Mismatch(f"{self._telegram_health} answered with an unknown worker status")

    def _send_intent(self, intent: str) -> BootstrapResult:
        url = self._backend + "/api/runtime/intent"
        try:
            response = self._post(url, {"intent": intent}, INTENT_TIMEOUT_S)
        except Exception as error:
            return BootstrapResult(
                intent, OUTCOME_ERROR,
                f"ERROR: intent={intent} outcome unknown ({type(error).__name__}); "
                "not retried. Check the PAPER backend window.",
            )
        result = _json_or_none(response)
        if not (
            isinstance(result, dict)
            and result.get("intent") == intent
            and isinstance(result.get("ok"), bool)
            and isinstance(result.get("changed"), list)
            and isinstance(result.get("final"), dict)
            and isinstance(result.get("blocked_by"), list)
        ):
            return BootstrapResult(
                intent, OUTCOME_ERROR,
                f"ERROR: intent={intent} HTTP {response.status} without a runtime intent result",
            )
        changed_items = tuple(str(item) for item in result["changed"])
        blocked_by = tuple(str(item) for item in result["blocked_by"])
        final_map = {str(key): str(value) for key, value in result["final"].items()}
        final = " ".join(f"{key}={value}" for key, value in final_map.items())
        changed = ",".join(changed_items) or "none"
        if response.status == 200 and result["ok"] is True and not blocked_by:
            outcome = OUTCOME_READY
            message = f"READY: intent={intent} changed={changed} {final}".rstrip()
        elif response.status == 409 and result["ok"] is False and blocked_by:
            outcome = OUTCOME_BLOCKED
            message = (
                f"BLOCKED: intent={intent} blocked_by={','.join(blocked_by)} "
                f"changed={changed} {final}".rstrip()
            )
        else:
            return BootstrapResult(
                intent, OUTCOME_ERROR,
                f"ERROR: intent={intent} HTTP {response.status} with an inconsistent result",
            )
        return BootstrapResult(intent, outcome, message, changed_items, final_map, blocked_by)


def execute_runtime_intent(
    intent: str, *, require_telegram: bool, out: Callable[[str], None] | None = None,
    expected_build_sha: str | None = None,
) -> BootstrapResult:
    """Programmatic bootstrap + one intent POST; ``out`` receives progress lines only."""
    kwargs = {} if out is None else {"out": out}
    from tools.windows_palantir_control import report_after_start
    return RuntimeIntentBootstrap(require_telegram=require_telegram,
                                  diagnostic_start=report_after_start,
                                  expected_build_sha=expected_build_sha, **kwargs).execute(intent)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args == ["--wait-backend"]:
        return RuntimeIntentBootstrap(require_telegram=False).wait_backend()
    # VPS systemd owns Telegram independently. Its network outage must not block
    # the canonical Backend runtime intent or weaken any Robot safety gate.
    if args == ["--no-telegram", "ALL"]:
        if os.name == "nt":
            print("ERROR: --no-telegram is only supported on Linux VPS", flush=True)
            return EXIT_USAGE
        print("INFO: Telegram readiness not required for PAPER core; notifications unverified.", flush=True)
        return RuntimeIntentBootstrap(require_telegram=False).run("ALL")
    if len(args) > 1:
        print("usage: python -m tools.runtime_intent [ALL|SCANNER|ROBOT] | --wait-backend | --no-telegram ALL (Linux VPS)", flush=True)
        return EXIT_USAGE
    from tools.windows_lifecycle import LifecycleBusy, lifecycle_lock
    try:
        with lifecycle_lock(PROJECT_ROOT):
            from tools.windows_palantir_control import report_after_start
            return RuntimeIntentBootstrap(require_telegram=True, diagnostic_start=report_after_start).run(
                args[0] if args else "ALL", desktop_notice=True,
            )
    except LifecycleBusy:
        print("BLOCKED: another local lifecycle operation is active", flush=True)
        return EXIT_BLOCKED


if __name__ == "__main__":
    sys.exit(main())
