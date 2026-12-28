# CR-HISTORICAL-PAPER-ENTRY-PARITY-001

Status: OWNER AUTHORIZED for implementation in the draft PR on 2026-12-28 (owner continuation «э» following the parity-contract proposal). No runtime, merge, release, LIVE, VPS or MIRROR authority.

## Defect and evidence

Baseline e76ec0ef. Prior systemic source audit and archive receipts:
- [Shared and divergent paths](https://github.com/svobodaXXI/BybitScanner/pull/1848#issuecomment-8136427353).
- [Original Falling archive](https://github.com/svobodaXXI/BybitScanner/pull/1848#issuecomment-8136664082) and [independent quote-matcher check](https://github.com/svobodaXXI/BybitScanner/pull/1848#issuecomment-8136748973).
- Rising AXIS 2026-10-24 21:50 UTC: SIMULATION 38/179 SELL @0.2793 at decision; 49 following eligible quote checks, no conditional PAPER liquidity before original expiry. Historical positive is not a PAPER positive.
- Falling AXIS 2026-10-28 08:15 UTC: conditional 224 BUY @0.2232 +498ms; strict crossing passed; real owner, source continuity and independent REST not established.

## Proposed repair, ordered

1. Retain the current trading contract as authority. Supersede the SIMULATION-only relaxed first-print chronology in CR-WEDGE-SIMULATION-CROSSING-001 for parity runs: use strict confirming book after last outside print. Existing research-only results are not acceptance evidence.
2. Native Wedge/BOX historical entry must use the existing PAPER event/clock fences and canonical terminal.paper.matching.match_limit_order. Queue eligible received L2 events after the durable order decision/arm; no same-decision snapshot execution, no print-through inferred entry, no full-quantity-only fallback. Match the first eligible quote, partial remainder cancel through native ownership, retain exact original expiry and no synthetic liquidity. Reuse rather than write an alternative matcher. Keep risk, protection, price/geometry and source checks unchanged. Confirm BOX 1000ms freshness parity; no loosening of PAPER.
3. Drive the existing serialized PAPER owner on an isolated temporary database, through canonical Admission, dispatch, order and protection, with the same bounded archived market facts and explicit modeled external inputs and command timing. Never grant live source authority to an archive. Audit source selection, continuity, independent REST and multi-instrument portfolio separately; missing evidence remains unproven.
4. Acceptance: compare single exact order, timestamps, requested/filled quantity, price, cancellation/expiry, protection and terminal position across both paths; reproducible positive and negative cases, partial/cancel, delayed arm, stale source, STOP and TAKE, no unowned exposure. No trade if conditions cannot be met. Run addressed regression tests and full acceptance CI; original PC archives required for historical gate. No staged rollout until separate owner authorization and evidence.

## Reuse First

NautilusTrader LGPL-3.0, reference only (no copied source/dependencies): exchange.rs blob 6df3aefa26601d1ba7fca7d7e1eacdb91b1e249b generate_inflight_command / test_inflight_command_matches_settlement_scope; execution matching tests blob ebb2215dd88ce8d5a934518959c59dd331fa9717 test_l2_historical_book_order_lifecycle and test_l2_custom_book_limit_waits_for_replenishment. Reuse the timestamped command + common execution engine pattern, not upstream same-time execution/resting-remainder policies where they conflict with local PAPER.

## Current audit patch

Extends the existing historical Wedge preflight, not a second engine: actual immutable SIMULATION fill receipts versus first conditional canonical quote match, explicit divergence even when a historical order filled on a different quote. Modeled-only source and chronology flags unchanged. No production code change. This comparison alone is not full end-to-end parity.

## First implementation slice

Remove the SIMULATION-only relaxed chronology from the shared native precheck, exact Wedge receipt join and quote construction. Existing PAPER conditions are unchanged; both namespaces now require a confirming book strictly later than the last outside print. Existing two-direction regression now verifies same-millisecond rejection in both namespaces and keeps the valid receipt/source-clock negative cases. Full archive and integrated acceptance remain pending; this is not execution or end-to-end parity.

## Second implementation slice — Wedge quote-owner execution

For historical Wedge runs with the existing account quote owner enabled (the P0 archive parity route), do not call the legacy submission-snapshot fill. The venue arms a single order with its immutable expiry and a mandatory source/owner eligibility callback; subsequent original L2 invokes `terminal.paper.matching.match_limit_order` for full/partial fills, journals residual depth separately from the original protection quote, and requires native cancellation of a partial remainder before further execution. Public prints cannot settle an armed quote entry. The SIMULATION adapter retains its original modeled observer pin and reuses the native event/source validator with an explicit same-run SIMULATION account, ready epoch, owner continuity, and durable order identity. This is not a claim of independent REST or live coverage. Legacy non-quote-owner research remains out of parity scope; BOX alignment remains pending. Actual archive runs and integrated tests required before acceptance.

## BOX freshness wiring

The existing PAPER owner passes `DEFAULT_LATE_MARKET_MAX_BOOK_AGE_MS` (1000 ms) into the shared atomic BOX intent builder. The historical adapter incorrectly passed its modeled archive coverage limit of 2000 ms; it now passes the same PAPER constant. The separate modeled archive coverage check remains unchanged. A targeted adapter regression checks the actual commit policy argument and fail-closed pin release/no submission on rejection. This does not yet align BOX quote execution or demonstrate full historical/PAPER parity.
