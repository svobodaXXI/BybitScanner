"""Isolated Windows handoff: real store and writer lock, never a trading runtime."""
from contextlib import contextmanager, closing
from pathlib import Path
import os
import sqlite3
import subprocess
import sys

import pytest

from tests.test_legacy_flat_paper_recovery import PAPER, BLOCKER, historical_flat, store
from tools.flat_paper_recovery_gate import FlatRecoveryBlocked
from tools.legacy_runtime_process import ProcessInfo
from tools.runtime_intent import expected_database_identity
from tools.windows_flat_paper_handoff import (
    Owner, PinnedProcess, _handoff, _pin_owner, execute_windows_handoff,
)


class Pin:
    def __init__(self, path, *, exits=True):
        self.path = path
        self.exits = exits
        self.sent = 0

    def exited(self, timeout_ms=0):
        return bool(self.sent and self.exits)

    def terminate_once(self):
        # The actual original database is still fenced during termination.
        with closing(sqlite3.connect(self.path, timeout=0.01)) as writer:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                writer.execute("BEGIN IMMEDIATE")
        self.sent += 1


def case(store, *, execute=True, exits=True):
    path = store.path.resolve()
    identity = expected_database_identity(path.parent, {"BYBITSCANNER_PAPER_DB": str(path)})
    owner = Owner((ProcessInfo(1234, 123, "python.exe", "-m terminal.runtime.paper_http_server",
                               "C:/python.exe", 123456),))
    proc = Pin(path, exits=exits)

    @contextmanager
    def pin_owner(_owner):
        assert _owner == owner
        yield (proc,)

    def state(record, **fields):
        return dict(ok=True, mode=record.mode, version=record.version,
                    updated_at_ms=record.updated_at_ms, trading_account_id={"value": "paper"},
                    **fields)

    snapshots = {
        "backend": dict(ok=True, component="paper_backend", mode="paper", paper_live_safe=True,
                        database_identity=identity, process_instance_id="isolated-instance", build_sha=""),
        "scanner": state(store.get_scanner_runtime_state(PAPER), worker_quiescent=True),
        "autopilot": state(store.get_robot_autopilot_state(PAPER)),
        "robot": state(store.get_robot_runtime_state(PAPER), recovery_status="ROBOT_STOPPED"),
        "protection": dict(ok=True, healthy=True, covered_symbols=[], armed_symbols=[],
                           coverage_roles={}, unhealthy_symbols={}),
    }
    kwargs = dict(root=path.parent, path=path, expected_identity=identity, expected_pid=1234,
                  expected_start=123456, expected_instance="isolated-instance", expected_build="",
                  execute=execute, resolve=lambda _: owner, pin_owner=pin_owner,
                  snapshots=lambda: snapshots, inventory=lambda: (set(), set()))
    return kwargs, proc, snapshots


@pytest.mark.parametrize("execute", [False, True])
def test_real_legacy_journal_proof_never_mutates_source(store, execute):
    keys = [historical_flat(store), historical_flat(store, "ETHUSDT")]
    before = [store.get_position_projection(key) for key in keys]
    journal = store.load_executions()
    kwargs, proc, _ = case(store, execute=execute)
    result, symbols = _handoff(**kwargs)
    assert result == ("EXACT_OWNER_EXIT_OBSERVED" if execute else "PRECHECK_ONLY")
    assert symbols == ("BTCUSDT", "ETHUSDT")
    assert proc.sent == int(execute)
    assert [store.get_position_projection(key) for key in keys] == before
    assert store.load_executions() == journal
    assert store.paper_shutdown_blocker(PAPER) == BLOCKER
    # The source writer reservation is released even after a successful exit.
    with closing(sqlite3.connect(store.path, timeout=0.1)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.rollback()


@pytest.mark.parametrize("bad", ["open", "net", "engaged", "checkpoint", "box", "already_synced"])
def test_failed_owner_proof_never_signals(store, bad):
    key = historical_flat(store)
    if bad == "already_synced":
        assert store.reconcile_legacy_flat_paper_positions(PAPER, updated_at_ms=500)
    elif bad == "box":
        from tests.test_box_plan_persistence import snapshot
        plan, _ = store.save_box_plan_only(snapshot=snapshot(), created_at_ms=3001)
        assert store.begin_box_attempt_ownership(plan.candidate_id)
    else:
        other = historical_flat(store, "ETHUSDT", close=bad != "open",
                                exit_qty="1" if bad == "net" else "2",
                                engaged="1" if bad == "engaged" else "0")
        if bad == "checkpoint":
            store.begin_reconciliation(other, generation=1, exchange_snapshot_at_ms=250,
                                       exchange_sequence=None, started_at_ms=250,
                                       expected_version=None, updated_at_ms=250)
    original = store.get_position_projection(key)
    kwargs, proc, _ = case(store)
    with pytest.raises(FlatRecoveryBlocked):
        _handoff(**kwargs)
    assert proc.sent == 0
    assert store.get_position_projection(key) == original


@pytest.mark.parametrize("section,field,value", [
    ("backend", "paper_live_safe", False), ("backend", "mode", "live"),
    ("backend", "process_instance_id", "changed"), ("backend", "build_sha", None),
    ("backend", "database_identity", "wrong"),
    ("scanner", "worker_quiescent", False), ("scanner", "worker_quiescent", None),
    ("robot", "recovery_status", "RECONCILIATION_REQUIRED"),
    ("autopilot", "mode", "PAPER_AUTO"),
    ("scanner", "version", 2), ("robot", "version", 2), ("autopilot", "version", 2),
    ("protection", "armed_symbols", ["BTCUSDT"]),
    ("protection", "coverage_roles", {"BTCUSDT": "ENTRY_PENDING"}),
    ("protection", "unhealthy_symbols", {"BTCUSDT": "unknown"}),
    ("protection", "healthy", False),
])
def test_snapshot_or_epoch_drift_never_signals(store, section, field, value):
    historical_flat(store)
    kwargs, proc, snapshots = case(store)
    snapshots[section][field] = value
    with pytest.raises(FlatRecoveryBlocked):
        _handoff(**kwargs)
    assert proc.sent == 0


def test_paper_owner_changed_while_proof_held(store):
    historical_flat(store)
    kwargs, proc, _ = case(store)
    owner = kwargs["resolve"](None)
    different = Owner((ProcessInfo(1234, 123, "python.exe", "-m terminal.runtime.paper_http_server",
                                   "C:/python.exe", 123457),))
    resolutions = iter((owner, owner, different))
    kwargs["resolve"] = lambda _: next(resolutions)
    with pytest.raises(FlatRecoveryBlocked, match="owner_or_database_changed"):
        _handoff(**kwargs)
    assert proc.sent == 0


def test_locked_source_never_signals(store, monkeypatch):
    from tools import windows_flat_paper_handoff as handoff
    from tools.flat_paper_recovery_transition import _frozen_snapshot
    historical_flat(store)
    kwargs, proc, _ = case(store)

    @contextmanager
    def contention(path):
        with closing(sqlite3.connect(path, timeout=0.1)) as other:
            other.execute("BEGIN IMMEDIATE")
            try:
                with _frozen_snapshot(path) as held:
                    yield held
            finally:
                other.rollback()

    monkeypatch.setattr(handoff, "_frozen_snapshot", contention)
    with pytest.raises(FlatRecoveryBlocked, match="paper_writer_barrier_unavailable"):
        _handoff(**kwargs)
    assert proc.sent == 0


@pytest.mark.parametrize("exits,replacement", [(False, False), (True, True)])
def test_ambiguous_exit_never_retries_or_releases_success(store, exits, replacement):
    historical_flat(store)
    kwargs, proc, _ = case(store, exits=exits)
    if replacement:
        kwargs["inventory"] = lambda: ({9876}, {9876})
    assert _handoff(**kwargs)[0] == "OUTCOME_UNKNOWN"
    assert proc.sent == 1
    assert store.paper_shutdown_blocker(PAPER) == BLOCKER


@pytest.mark.skipif(os.name == "nt", reason="Non-Windows negative gate")
def test_public_entrypoint_refuses_non_windows():
    with pytest.raises(FlatRecoveryBlocked, match="windows_handoff_unavailable"):
        execute_windows_handoff()


@pytest.mark.skipif(os.name != "nt", reason="Real Windows kernel process handles")
def test_real_windows_handle_handoff_targets_only_isolated_child(store):
    # No HTTP server, no runtime, no network/market data. The real Win32
    # handle/creation-token/wait path is exercised through the actual DB gate.
    historical_flat(store)
    kwargs, _, _ = case(store)
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"]) as child, \
            subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"]) as unrelated:
        try:
            cim = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 f"(Get-CimInstance Win32_Process -Filter 'ProcessId = {child.pid}').CreationDate.ToFileTimeUtc()"],
                check=True, capture_output=True, text=True, timeout=15,
            )
            created = int(cim.stdout.strip())
            with closing(PinnedProcess(child.pid, terminate=False)) as pin:
                image = pin.image
                assert pin.created // 10 == created // 10
            owner = Owner((ProcessInfo(child.pid, os.getpid(), "python.exe", "isolated sleeper",
                                       image, created),))
            kwargs.update(expected_pid=child.pid, expected_start=created,
                          resolve=lambda _: owner, pin_owner=_pin_owner)
            # Changed creation token never gives the test child termination.
            wrong = Owner((ProcessInfo(child.pid, os.getpid(), "python.exe", "isolated sleeper",
                                       image, created + 10000000),))
            kwargs.update(expected_start=wrong.chain[0].created, resolve=lambda _: wrong)
            with pytest.raises(FlatRecoveryBlocked, match="windows_process_identity_changed"):
                _handoff(**kwargs)
            assert child.poll() is None
            kwargs.update(expected_start=created, resolve=lambda _: owner)
            assert _handoff(**kwargs)[0] == "EXACT_OWNER_EXIT_OBSERVED"
            assert child.wait(timeout=5) == 1
            assert unrelated.poll() is None
            assert store.paper_shutdown_blocker(PAPER) == BLOCKER
        finally:
            # Only subprocesses created by this isolated test, never a runtime.
            for process in (child, unrelated):
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)
