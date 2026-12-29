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

    with patch.object(
        paper_runtime, "prepare_arrival_portfolio", prepare_context
    ), patch.object(
        paper_runtime, "admit_arrived_auto_candidate", admit_context
    ):
        yield
