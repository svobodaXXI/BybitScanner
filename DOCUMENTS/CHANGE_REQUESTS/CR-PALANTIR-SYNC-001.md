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
