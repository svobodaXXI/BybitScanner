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
