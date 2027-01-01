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
