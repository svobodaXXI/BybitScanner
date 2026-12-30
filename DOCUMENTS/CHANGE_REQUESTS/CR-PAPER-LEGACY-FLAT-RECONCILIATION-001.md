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
