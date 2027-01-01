# CR-PALANTIR-WINDOWS-001 — Native PAPER entry diagnostics on Windows

<!-- CHANGE_REQUEST_METADATA_BEGIN -->
```json
{
  "schema_version": "1.0",
  "id": "CR-PALANTIR-WINDOWS-001",
  "title": "Windows Palantir adapter over existing authenticated GitHub diagnostics",
  "governance_type": "DESIGN_TO_IMPLEMENTATION_CHANGE_REQUEST",
  "status": "OWNER_APPROVED_IMPLEMENTATION_PENDING_VERIFICATION",
  "revision": "1.0",
  "lifecycle_stage": "IMPLEMENT",
  "objective": "Enable a separately authorized Windows responder to read the current native PAPER entry diagnostic snapshot through existing signed request/response transport, with explicit runtime identity and durable replay protection.",
  "approved_scope": ["tools/windows_palantir.py", "tools/github_diagnostic_journal.py", "tools/github_diagnostic_protocol.py", "tools/github_diagnostic_issuer.py", "tests/test_windows_palantir.py", ".github/workflows/palantir-contract-ci.yml"],
  "non_goals": ["No VPS runtime, trading code, SQL access to the trading database, or unrelated Palantir query expansion", "No merge, local installation, activation, trusted issuer configuration or secret provisioning"],
  "prohibited_scope": ["Runtime start/stop, PAPER/LIVE/MIRROR or Admission mutations", "Unverified source identity or reuse of the VPS audience", "Publication of raw reasons, DB identities, paths, credentials or market/user identifiers"],
  "authoritative_references": ["AGENTS.md", "DOCUMENTS/GITHUB_FIRST_WORKFLOW.md", "Owner approval in chat 2026-12-28: Windows adapter, existing signed GitHub channel, focused tests and separate PR; no merge/installation/trading/VPS changes"],
  "context_scope_paths": ["tools/github_diagnostic_transport.py", "tools/github_status_reporter.py", "robot_entry_limit.py"],
  "context_test_paths": ["tests/test_github_diagnostic_protocol.py", "tests/test_windows_palantir.py"]
}
```
<!-- CHANGE_REQUEST_METADATA_END -->

## Boundary

The deployed Linux diagnostic journal depends on POSIX owner permissions and
`flock`; it cannot be used directly on Windows. The Windows adapter uses the
same signed wire, reservation, receipt and delivery state machine. Only the
disk primitives differ: a dedicated single-row SQLite receipt journal using
transactional reservation and EXTRA synchronous commits. It never opens the
Robot database. Reuse the standard Python SQLite interface and the existing
diagnostic transport (SQLite rollback journal durability: https://sqlite.org/pragma.html#pragma_synchronous); no secondary GitHub transport or trading data store.

Only the fixed `palantir_native_entry` operation may run on this adapter.
The reader uses health before/after the existing local snapshot API, pins the
PAPER build and database identity locally, and reports only bounded allowlisted
aggregate stage / typed quote-refusal counts, unrecognized counts, gaps,
unattributed count and evidence limitations. UNKNOWN is not a zero. The top
counts are not exhaustive; no unrecognized reason text is published.

## Provisioning and acceptance boundary (not authorized by this CR)

A separate PC audience, issuer public key and responder private key, restricted
GitHub credential and exact build/database pin must be provisioned by the
owner through the trusted mechanism; no keys are created or reused from VPS
by this code. The current trusted `diagnostic-issuer` branch is untouched.
A future reviewed update must select the PC audience and new operation without
altering the VPS target. The Python entrypoint is one-shot and defaults off;
a future separate owner-approved scheduler can invoke it. The state directory
and parent must be explicitly private and owned by the current user on local NTFS. Files may also be owned by SYSTEM or Administrators (already privileged and explicitly trusted); no other allowed ACL principals.
Initialization is explicit; missing/corrupt state never auto-initializes.

Acceptance requires actual Windows ACL/receipt tests in CI, existing signed
protocol compatibility and a separate authorized local setup and correlated
fresh signed reply from the intended running PC. No claim of operational
Palantir readiness or XP before that evidence.

## Reuse-first source review

- PowerShell OpenSSH portable, `contrib/win32/win32compat/w32-sshfileperm.c`,
  `check_secure_file_permission` (BSD-style two-clause notice in source):
  https://github.com/PowerShell/openssh-portable/blob/latestw_all/contrib/win32/win32compat/w32-sshfileperm.c
  and https://github.com/PowerShell/openssh-portable/blob/latestw_all/LICENCE .
  It recognizes current user, SYSTEM and Administrators as trusted owner/ACL
  principals. Our directory and allow-ACE policy is stricter; no code copied.
- OpenTelemetry Collector (Apache-2.0), `persistent_queue.go` and
  `persistent_queue_test.go`, specifically
  `TestPersistentQueueStartWithNonDispatched` and
  `TestPersistentQueue_ItemDispatchingFinish_ErrorHandling`:
  https://github.com/open-telemetry/opentelemetry-collector/tree/main/exporter/exporterhelper/internal/queue .
  Retain the existing BybitScanner receipt/ack logic; additionally exercise a
  real child-process exit after durable reservation and prove no re-observation
  and no fabricated delivery. No external collector or queue implementation added.

## Follow-up — owner-authorized background polling (2027-01-01)

Owner approval: implement Windows background start, protected token storage
and recovery from failures, prepare PR/tests; no merge, installation, or
trading runtime change. This follow-up adds the poller, registration helper,
focused tests and their existing CI route. The original implementation and
provisioning exclusions above remain the historical scope of #1850.

- Reuse the exact existing one-shot reader, identity pin, private journal,
  signature and delivery/replay handling. No automatic pin rotation, journal
  initialization, extra transport, credential authority, or runtime action.
- Reuse Windows Task Scheduler password logon under the same least-privileged
  current user. S4U cannot use network/encrypted files; do not use SYSTEM or a
  machine-wide DPAPI secret. Boot trigger (45 seconds) plus indefinite
  one-minute timer, IgnoreNew, two-minute execution limit: later ticks resume
  after a terminated/failed process. The interpreter is pythonw.exe; no GUI or
  console is needed during scheduled polling.
- Preserve the local existing public.json (audience, issuer_public,
  responder_public), runtime-pin.json (build_sha, database_identity),
  responder.dpapi and receipt journal. Confirm these shapes/ACLs on the real
  host; the runner refuses missing, corrupt or incompatible state. It verifies
  the decrypted seed against the existing responder public pin. Credential:
  existing repository-scoped Issues-only fine-grained PAT, saved once as
  current-user DPAPI ciphertext in github-token.dpapi; no plaintext file,
  command-line token, environment inheritance or automatic replacement.
- After separate installation authority, from the isolated agent checkout use
  the already verified compatible Python interpreter to run
  `python -m tools.windows_palantir_poller --state-root <private-state-root> --provision-token`
  once (secure console prompt), then
  `python -m tools.windows_palantir_poller --state-root <private-state-root> --check`.
  Run `tools/register_windows_palantir_task.ps1 -Python <python.exe> -StateRoot <private-state-root> -Register`
  only under separate activation authority, as the same Windows account; boot
  task registration needs the appropriate Windows rights and that account's
  real password, not a PIN. The OS scheduler stores its credential. No forced
  replacement of existing tasks; no automatic registration or start by PR/CI.
- Test the task definition in memory (no actual registration), DPAPI roundtrip
  and corruption in Windows CI, plus wrong pin, missing token, ACL rejection,
  protected exclusive token creation, and no secret in task XML. Acceptance
  still requires local task registration/readback, signed fresh correlated
  PC reply without manual poll, and a boot/recovery observation. Poll success
  or scheduler exit code does not prove trading readiness or even a fresh
  diagnostic reply. Runtime pin changes/expired credential will require
  separately authorized maintenance, not silent fallback.

Native reuse reference: Microsoft Task Scheduler
[logon type](https://learn.microsoft.com/windows/win32/taskschd/principal-logontype),
[IgnoreNew](https://learn.microsoft.com/windows/win32/taskschd/tasksettings-multipleinstances),
[DPAPI-backed SecureString](https://learn.microsoft.com/powershell/module/microsoft.powershell.security/convertfrom-securestring).
Use existing platform APIs and project ACL/journal code; no third-party
source or dependency copied. Linux/VPS scheduling unchanged.

## Follow-up — owner correction: demand-start, no Windows password (2027-01-01)

PR #1888 was installed in the isolated PC checkout; existing ACL/key/receipt
configuration observed, exact local PAPER release and both configured DB
paths matched health, pin updated with explicit owner approval, PAT stored
via DPAPI and configuration validation passed. Password-task registration
failed with Windows 0x8007052e (owner uses a PIN). **No task was registered**.
Owner supersedes boot/logon triggers: start diagnostic sidecar on demand with
Robot or explicit PAPER_AUTO; not just on Windows login. No password, no
SYSTEM, no new credential. The prior boot/password instructions above are
historical and superseded for the PC task.

- Replace the task with InteractiveToken / least privilege, no triggers,
  AllowStartOnDemand, IgnoreNew, unlimited execution time, bounded Windows
  process-crash restart (3 attempts, one minute delay). Same signed-in owner.
  It cannot run when that user is logged out or power is off. Do not start
  Robot on logon, boot or diagnostic recovery. Screen lock is not logoff.
- Task owns one pythonw worker; same run_once and durable signed diagnostic
  journal; serial 30-second delay between completed passes; a transport
  failure is retried in a later poll without new replay authority. After
  forced termination/power failure, subsequent explicitly requested Robot
  start resumes from the existing receipt journal; no promise of graceful
  delivery during shutdown. Local private atomic poller-status.json gives
  bounded POLLING/POLL_OK/POLL_FAILED time only, not trading readiness.
  Remote heartbeat/publication and UI display remain separate; no unsolicited
  GitHub publication added.
- Canonical demand/status entrypoint:
  `python -m tools.windows_palantir_control [--status]`. It verifies task
  owner, interactive principal, single action, no triggers and IgnoreNew.
  Start only when Ready, do not duplicate Running, no retry after unknown
  submission. TASK_START_REQUESTED is not an observed successful poll.
- Reuse the same helper after confirmed Robot/ALL intent via desktop,
  Telegram shared bootstrap and Windows release; after explicit successful
  start-robot or autopilot-paper-auto via local component CLI. No call on
  Scanner-only, stop, blocked/unknown trading result or Linux/VPS. Pure
  tests do not implicitly start a real local task: explicit callback wiring
  at production entrypoints. Failure of diagnostics never changes the
  existing trading result or opens protection/admission gates.
- After separately authorized installation, use previous protected
  configuration without re-entering the PAT: register the demand-only task
  with the existing helper (no password), then invoke the canonical demand
  entrypoint once for the already-running Robot without restarting it.
  Existing Task Scheduler tasks are never overwritten by the script.
  Future installed Robot release uses the same helper; verify actual fresh
  signed response, repeat demand without duplicate task, recovery and
  shutdown/restart separately. Existing user-only DPAPI and pin constraints
  stay unchanged; full bundle DB source is separate from task availability.

Reuse: Windows Task Scheduler
[interactive principal](https://learn.microsoft.com/windows/win32/taskschd/principal-logontype)
and [demand start](https://learn.microsoft.com/powershell/module/scheduledtasks/start-scheduledtask);
Syncthing [Windows background model](https://github.com/syncthing/docs/blob/main/users/autostart.rst)
and its monitor/child shutdown hazard (syncthing/syncthing#7042) justify one
worker under one supervisor; OpenTelemetry Collector
[exporterhelper persistent queue](https://github.com/open-telemetry/opentelemetry-collector/blob/main/exporter/exporterhelper/README.md)
and existing receipt crash tests justify leaving recovery to the existing
durable state machine, not copying a queue or creating a second process.
No donor source or dependency imported. No merge, installation, trading
logic changes or VPS changes in this PR.
