# CR-PAPER-LEGACY-FLAT-RECONCILIATION-001

Status: implementation authorized, not accepted or deployed.

## Evidence and scope
Canonical STOP refused paper_position_not_flat_and_synced although the PAPER account had no open positions or active OGN entries; 19 inspected historical projections were FLAT, reconciliation_required, journal-proven with no checkpoint. Do not change shutdown's flat-and-synced predicate or bypass protection, Admission, STOP, or LIVE boundaries.

## Reuse first
Reuse terminal.paper.box_ownership.legacy_flat_row_is_provably_clean, the owner SQLite transaction, existing projection CAS and canonical shutdown quiescence. NautilusTrader LGPL-3.0 positions reconciliation (crates/execution/src/reconciliation/positions.rs, check_position_match and tests for both-flat and mismatched quantity; live reconciliation coverage check) distinguishes authoritative agreement from absent evidence. Adapt the principle; copy no external source.

## Contract
Owner-side recovery during canonical full shutdown only after durable Robot/Scanner STOPPED, Autopilot OFF, drained worker, healthy empty protection and correct database identity. Require exact one-way linear PAPER scope, nonempty complete journal, zero signed net and exposure, no checkpoint/protection projection or Box baseline relying on original projection version. All durable shutdown checks other than the legacy label must already hold. Update using existing projection CAS only, same economics and journal, advance version. All-or-none, idempotent and fail-closed. No simulated exchange snapshot, fill, PnL modification, SQL maintenance or broader admission. Re-run the unchanged strict shutdown predicate before sealing. Existing running older binaries are not modified by this CR.

## Verification
Temporary full-schema SQLite regression: journal-proven FLAT, repeat, open/nonzero journal, unresolved obligation/checkpoint, foreign account, incomplete history and lifecycle fences; existing shutdown checks. Short targeted tests only. No merge, installation, runtime changes or VPS action.

## Windows exceptional owner handoff — 2026-12-30
Owner authorization covers implementation and isolated tests only. Old backend
cannot execute the new canonical repair, and its normal STOP refusal must not be
weakened. An isolated copy of the owner's historical database recovered 21
symbols and retained its journal; the earlier verification script had a stale
expected count (19) and did not finish its idempotence check. No operation on the
original database is authorized here.

Reuse `tools/flat_paper_recovery_transition.py` for pre-barrier HTTP observation,
SQLite writer reservation and scope separation; reuse the Windows exact launcher
chain from `tools/legacy_runtime_process.py` and the real owner-side
`reconcile_legacy_flat_paper_positions` and strict shutdown predicate. Reference:
psutil pinned release 7.0.0, commit
`ea5b55605f857affa4e65fa27eb80f4f2bfebd63`, BSD-3-Clause,
`psutil/__init__.py` (`_get_ident`, `_raise_if_pid_reused`) and
`psutil/tests/test_process.py` (`test_halfway_terminated_process`,
`test_kill`, `test_is_running`). Adapt the identity and exit-observation principle;
no external code or dependency. Microsoft Win32
[GetProcessTimes](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-getprocesstimes)
and [TerminateProcess](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-terminateprocess)
document the native handle and asynchronous exit contract. Retain the exact
handle for both termination and wait rather than re-resolving a PID.

Entry point: `python -m tools.windows_flat_paper_handoff` is precheck-only unless
`--execute --exclusive-maintenance` is explicitly supplied. Separately approved
future execution requires the owner to exclude competing starts, supervisor
restarts and manual trading throughout the transition. Canonical STOP must
already have stopped Robot and Scanner and retired coverage. Supply the actual
root, DB path and identity, expected listener PID and CIM creation FILETIME,
process-instance ID and expected runtime build SHA (or explicit legacy-unversioned
mode; this is not proof of the installed Git SHA). No hardcoded incident PIDs.
Confirm a single exact localhost backend + rooted launcher chain and no other
backend process; prove durable Robot/Scanner/Autopilot epochs against fresh
healthy empty protection evidence. Never call HTTP while holding the writer slot.

Reserve the source writer with BEGIN IMMEDIATE/query_only; copy via a separate
read-only connection to in-memory SQLite (no migrations/default insertion).
Require the exact legacy shutdown blocker, nonempty canonical recovery,
idempotence, unchanged execution journal and unchanged projection economics;
re-run strict canonical shutdown and legacy quiescence. Source rows are never
repaired here. Re-attest exact process chain and pinned handles under the same
reservation. Only the exact listener handle has terminate access; observe the
listener and Python redirector exiting and strict empty listener/backend
inventory before releasing the writer reservation. Do not terminate console
shells, Telegram, or any unrelated processes. Unknown exit is not success,
never retry or deploy; the mechanism does not launch a replacement or edit
working rows. The new owner must use the existing canonical repair and STOP
under separate release authority before later trading activation. No ordinary
STOP fallback, no LIVE, no VPS action, no merge or deployment in this scope.

Isolated proof: full schema temporary database, negative journal/ownership/epoch
cases, contention, one-shot unknown exit and actual Windows kernel process
handle test with two privately spawned non-trading sleeper children (only one
targeted). Existing Linux gate tests remain unchanged. Actual owner operating
acceptance remains separate.
