# CR-PALANTIR-SYNC-001 — Автосинхронизация

Status: OWNER_APPROVED_IMPLEMENTATION_PENDING_VERIFICATION (2027-01-01).

Owner outcome: obtain PC Git synchronization evidence through existing GitHub Palantir channel #1653 without manual PowerShell, including while Robot is stopped. Part of «Единый контур управления», supporting «Контур-эталон».

## Stages
1. Contract: explicit PC audience, signed operation and request identity, expiry, durable receipt, mandatory HPKE recipient for inventory. Existing diagnostic authorization must not confer mutation authority. Unknown operation fails closed.
2. Inventory: bounded read-only Git evidence for trusted configured repository, HEAD, stable tracking ref, worktree identities, dirty counts, branch divergence and stash identities. No arbitrary commands, no file contents, credentials or remote URLs. Use bounded pagination with immutable snapshot identity and explicit truncation; never represent partial evidence as complete. No dependency on running PAPER backend.
3. Prepare: separately authorized fetch of configured origin and allowlisted refs, with observed revision and explicit failure result. No merge, checkout, reset, clean, stash mutation or release. Do not enable until independent mutation authority and replay/crash semantics are verified.
4. Integration: reuse existing signed issuer, transport, journal and sealed response; targeted negative tests for wrong audience, missing recipient, unknown operation, replay, oversized results, dirty worktrees and unavailable Git. Verify existing diagnostic operations remain unchanged.
5. Draft PR and targeted CI; separate owner approval for merge, installation and host acceptance.

## Reuse First
Salt (Apache-2.0), salt/client/__init__.py: run_job/run_job_async and gather_job_info use job identity and target addressing. Flux source-controller (Apache-2.0), internal/controller/gitrepository_controller.go: reconcileSource/reconcileArtifact, observed generation and artifact revision. Adopt concepts, not copied code. Inspect upstream regression tests before implementing respective boundaries.

## Non-goals
No trading/runtime changes, VPS, arbitrary shell, merge or installation. PAPER pause, MIRROR OFF, LIVE prohibited. No automatic deletion or cleanup of owner work. Future Robot and release operations require their own explicit authorization and canonical owners. This CR is not implementation or acceptance evidence.


## Owner data preservation — blocking acceptance

Owner direction: no catastrophic overwrite of repositories or local projects.
Inventory is observational only; preparation may fetch only explicitly approved
refs into an isolated staging namespace, with no pruning, automatic maintenance,
submodule recursion, tag updates or changes to checked-out branches. No arbitrary
shell commands, reset, clean, forced checkout/push, rebase, stash mutation,
worktree removal, branch deletion or garbage collection. No automatic integration
or release authority is granted by a diagnostic or preparation request.

Use the explicit local PAPER owner binding, validate origin and canonical Git
common directory, reject ambiguous identity and unsafe configuration. Do not
follow request-supplied paths or executable configuration. Treat local Git
filters, hooks, external helpers and concurrent writers as trust boundaries.
A status command is not sufficient evidence of absence of side effects.

Before preparation, prove preservation of local refs, stash, worktree registry,
indexes, tracked modifications, untracked and ignored owner files, including
other linked worktrees. Serialize authorized operations; reject concurrent
changes or unproven observations. Never repair uncertainty by resetting or
restoring over owner files. A backup does not authorize destructive operations.
Report cached remote revisions as cached, not current remote truth.

Acceptance requires isolated real Git fixtures with dirty tracked files,
untracked and ignored files, unpublished commits, linked worktrees, stash,
foreign origin/path, rewritten remote history, concurrent changes, interrupted
operations/replay, and unsafe Git configuration. Compare protected state before
and after; prove rejection paths do not mutate it. Stage-specific tests must
pass before any deployment or mutation authorization.

Reuse references: Salt git state defaults (force_reset/force_checkout/force_clone
disabled, update_head option); Git fetch prefetch namespace and no-auto-maintenance;
Git merge fast-forward-only. Flux source reconciliation separates source revision
and artifact verification. These are design references, not evidence that our
implementation has passed the preservation tests.

## Owner-approved trust boundary (2027-01-01)

Read-only inventory is authorized for the trusted local repository only. It is not a sandbox for hostile Git configuration or concurrent adversarial writers. Detected ambiguity returns UNPROVEN; repeated observations are not atomic and cannot exclude ABA changes. Preparation of updates must use a separate isolated repository, not a namespace in the owner's working repository. The prohibition on overwriting or deleting local projects remains in force. This approval grants no merge, installation, runtime or trading authority.

## Stage 2 — isolated preparation (owner authorized implementation, 2027-01-01)

Use a persistent, dedicated service-owned bare repository with incremental object fetching and serialized preparation operations, never a linked worktree, shared clone, alternates or namespace in the owner repository. Enforce a hard storage limit before enabling fetch. Publish successful preparation only after exact revision and ancestry verification. Initial population on the owner PC requires completed branch and debt review, verified USB backup and separate execution authorization. Fixed canonical HTTPS origin and stable ref; exact requested SHA must match fetched revision. No checkout, hooks, tags, submodules, pruning, automatic maintenance or writes to owner Git state. Compare ancestry against an explicitly supplied observed baseline; missing or rewritten history fails closed. Bound process lifetime and storage; interruption must not publish a successful result. No automatic deletion of owner data. Reuse existing Palantir typed authorization and durable receipt before exposing a preparation operation; inventory authority is insufficient. Test with isolated real Git fixtures and compare protected owner state before/after. Implementation authorization is not host execution authority. Before first PC application, complete owner-ordered branch/debt review and verified USB backup (see #1077 comment 8279383572).


### Storage and local execution binding

The supported initial Windows storage backend is a privately provisioned, preallocated fixed .vhd image on local NTFS. The preparation worker does not create, attach, format or resize disks. Before fetching, independently verify the provider's fixed subtype, allocated and virtual sizes, backing file attributes and maximum bytes, exact attached disk number against the volume's single disk extent, and a private root and parent on the expected non-system volume. Revalidate under the volume-local lock before any Git operation. Reject dynamic/differencing/unknown storage, ambiguous ACLs/reparse paths, or any mismatch. Git temporary output stays on the bounded service volume; diagnostic credentials are not inherited by Git.

The poller is observational unless a separately owner-provisioned, ACL-checked prepare.json enables the typed preparation operation with a distinct pinned owner public key, service path, backing image, volume GUID and hard byte budget. Each request still requires independent owner signature, durable journal reservation, a currently observed owner baseline, and a verified storage boundary. No provisioning or enable file is created by the implementation. Initial owner-PC provisioning and execution remain gated by the earlier review and verified USB backup; no elevation, disk changes, owner repo updates, or runtime changes are granted by this CR.

## Stage 3 — safe application (owner authorized implementation, 2027-01-01)

Reuse the canonical Windows release owner in tools/windows_release.py and the common Windows lifecycle lock. No parallel installer. The proposed typed palantir_sync_apply operation is disabled by default, with separate protected opt-in configuration and independently pinned apply authority. Diagnostic and preparation signatures cannot grant application. Bind authorization to the exact trusted owner identity, observed baseline, target commit, successful preparation request ID/digest, audience, expiry and unique operation identity. Persist a local typed preparation success witness atomically with the durable sealed receipt; possession of an opaque encrypted response alone is not proof of success. Reserve execution durably before mutation; reject stale, failed, missing or mismatched preparation and replay.

Require the canonical stopped-runtime proof without invoking STOP or START, exact owner root and Git identity, clean stable checkout or authorized detached HEAD, unchanged baseline, proven ancestry, no dependency changes, safe Git configuration, adequate storage reserve, and the same verified prepared ref in the isolated store. Hold the preparation and lifecycle locks in a documented fixed order and revalidate at the mutation boundary. No request-supplied paths or shell. Use only independently verified local prepared objects; do not fetch network objects into the owner repository, share object directories, use alternates or change unrelated refs, FETCH_HEAD, stash or linked-worktree metadata. Preserve all unrelated tracked/untracked/ignored files and user projects. Reuse fast-forward-only and no-overwrite-ignore release protections; reject ambiguous local configuration, path collisions, concurrent changes and unsupported checkout state. No force, reset, clean, automatic stash, hooks, external handlers, pruning, tags, submodule recursion or automatic maintenance. Explicitly document intended writes to the selected owner checkout/ref/index/object store only. Do not claim whole-checkout atomicity on interruption: return UNPROVEN, block automatic retry and require review; never automatically roll back over user files.

Reuse First: consult canonical release tests in tests/test_windows_release.py and upstream Git v2.55.0 regression tests t/t7600-merge.sh (fast-forward), t/t5510-fetch.sh (empty refmap and no-write-fetch-head), and t/t2021-checkout-overwrite.sh (untracked/ignored collision protection). Verify the local import and release behavior with isolated real Git fixtures, including dirty/index/untracked/ignored owner data, detached and branch checkout, unrelated refs/stash/linked worktrees, stale receipt/ref and baseline, running or unproven runtime, interruption, replay and lock contention. Prove successful application only after exact postcondition and durable receipt; no release/runtime authority is inferred from preparation.

Owner authorized implementation in the current quest; PR and targeted tests only, without merge or host execution. Before first PC provisioning, population or application, complete owner-ordered branch and debt review and verified USB backup; then obtain separate execution authorization. No automatic STOP/START, runtime changes or user data deletion.


### Initial application boundary

The first implementation supports the canonical primary checkout (including detached HEAD), not application inside linked worktrees. Other linked worktrees, refs, stashes, FETCH_HEAD and user files are preserved. Normal canonical fast-forward writes the selected checkout/index/objects, its HEAD or stable branch and associated reflogs, and current checkout ORIG_HEAD. Unknown local Git configuration, external Git mappings, submodules, symbolic or hard-linked affected paths, sparse/assume-unchanged index, case-only renames and existing ignored target file or parent-directory collisions are refusal conditions. The owner import retains fetched packs instead of unpacking loose objects; the owner disk is not a hard-quota service volume. Conservative disk gate requires the configured free-space reserve plus the entire bounded service capacity and twice the expanded target tree; this may refuse a low-space PC. No automatic cleanup or resizing. Trust boundary excludes adversarial/concurrent external filesystem changes and does not guarantee atomic checkout.

Application requires separately owner-provisioned ACL-checked apply.json (version: 1, enabled: true, independently pinned owner_public, exact owner_root, min_free_bytes >= 512 MiB) in addition to the preparation binding and existing runtime pin. The signature binds owner_context (hash of canonical primary checkout path, physical identities and full preparation binding), prepare_request_id and SHA-256 prepare_digest of the exact signed preparation wire, same target/baseline/recipient/audience and operation TTL. The context hash is returned only inside the sealed PREPARED snapshot when the local witness is established. A fresh preparation is required; old sealed receipts lacking local success witnesses are insufficient. Runtime pin must match the baseline and canonical DB identity; no automatic pin update or worker restart. The worker acquires lifecycle lock then the same volume-local preparation lock. It reuses canonical stopped proof and release merge, importing only verified local objects with empty refmap/no FETCH_HEAD. No runtime commands.

A durable application reservation remains in place on every uncertain or interrupted execution, even if a new request ID is signed or normal retention expires. Only an authenticated exact local success receipt or a proven REFUSED_NO_MUTATION before owner import clears it automatically; the consumed operation ID is never retried. No automatic recovery or override route is provided; any review of an uncertain result requires separate owner authorization. No host configuration, keys, requests, storage, issuer branch activation or actual application is performed by this implementation.
