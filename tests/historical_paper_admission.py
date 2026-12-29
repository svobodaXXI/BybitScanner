from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from terminal.runtime import paper_runtime


@contextmanager
def historical_arrival_context(*, root, database_path, clock_ms):
    root = Path(root).resolve(strict=True)
    database = Path(database_path).resolve(strict=True)
    candidates = root / "historical-scanner-candidates"

    if database.parent != root or database.name != "paper.sqlite3":
        raise ValueError("Isolated PAPER database required")
    if not root.name.startswith("historical-paper-"):
        raise ValueError("Historical test directory required")
    if candidates.is_symlink() or not candidates.is_dir():
        raise ValueError("Isolated Scanner source required")
    if not callable(clock_ms):
        raise ValueError("Causal clock required")

    prepare = paper_runtime.prepare_arrival_portfolio
    admit = paper_runtime.admit_arrived_auto_candidate

    def prepare_context(database_path, account, **kwargs):
        if Path(database_path).resolve() != database:
            raise ValueError("Foreign database")
        if account.value != "paper":
            raise ValueError("Foreign account")
        return prepare(
            database_path, account,
            candidate_store_dir=candidates,
            clock_ms=clock_ms, **kwargs)

    def admit_context(store, account, **kwargs):
        if store.path.resolve() != database:
            raise ValueError("Foreign database")
        if account.value != "paper":
            raise ValueError("Foreign account")
        if not store.is_owned_by_current_thread():
            raise ValueError("Admission outside serialized owner")
        return admit(
            store, account,
            candidate_store_dir=candidates,
            clock_ms=clock_ms, **kwargs)

    resolve = paper_runtime.resolve_autopilot_evidence_target

    def resolve_context(store, account, **kwargs):
        if store.path.resolve() != database:
            raise ValueError("Foreign database")
        if account.value != "paper":
            raise ValueError("Foreign account")
        if not store.is_owned_by_current_thread():
            raise ValueError("Resolution outside serialized owner")
        return resolve(
            store, account, candidate_store_dir=candidates, **kwargs)

    with patch.object(
        paper_runtime, "resolve_autopilot_evidence_target", resolve_context
    ), patch.object(
        paper_runtime, "prepare_arrival_portfolio", prepare_context
    ), patch.object(
        paper_runtime, "admit_arrived_auto_candidate", admit_context
    ):
        yield


def bind_historical_admission_health(owner, coverage):
    from terminal.runtime.paper_http_server import (
        make_autopilot_protection_health,
    )

    provider = make_autopilot_protection_health(coverage, owner)
    owner.call(
        lambda runtime: runtime.bind_autopilot_protection_health(provider)
    )
    return provider


@contextmanager
def historical_recovery_clock(clock_ms):
    if not callable(clock_ms):
        raise TypeError("Causal clock required")

    coordinator = paper_runtime.RobotRecoveryCoordinator

    def create(store, account, **kwargs):
        path = store.path.resolve()
        if (
            path.name != "paper.sqlite3"
            or not path.parent.name.startswith("historical-paper-")
            or account.value != "paper"
            or not store.is_owned_by_current_thread()
        ):
            raise ValueError("Foreign historical recovery owner")

        kwargs["clock_ms"] = clock_ms
        return coordinator(store, account, **kwargs)

    with patch.object(paper_runtime, "RobotRecoveryCoordinator", create):
        yield


@contextmanager
def historical_runtime_clock(clock_ms):
    if not callable(clock_ms):
        raise TypeError("Causal clock required")

    original = paper_runtime.time

    class ModuleClock:
        def time(self):
            value = clock_ms()
            if type(value) is not int or value < 0:
                raise ValueError("Invalid causal timestamp")
            return value / 1000

        def __getattr__(self, name):
            return getattr(original, name)

    with patch.object(paper_runtime, "time", ModuleClock()):
        yield
