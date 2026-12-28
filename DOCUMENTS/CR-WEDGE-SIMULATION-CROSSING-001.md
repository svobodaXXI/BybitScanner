# CR-WEDGE-SIMULATION-CROSSING-001

Owner authorized 2026-12-26.

Scope: SIMULATION Wedge only. No deployment or PAPER_AUTO activation.

The confirming book must follow the first directional crossing.
Subsequent outside prints may extend the same uninterrupted impulse.
A return inside resets the crossing. Executable quote source clocks
must still follow or equal the last outside print.

Preserve acceleration, exact receipt overlap, freshness, Admission,
risk, STOP/TAKE and all other pattern contracts.
PAPER retains the original strict chronology.

Reference scenario: AXISUSDT Rising Wedge, 2026-10-24 21:50 UTC.
Checkpoint: 5c6c4e5fc3ab162514ae4db84e7b9a3ad923eff1.
Validation pending: positive and negative chronology regressions,
unchanged PAPER contract and historical replay without monkeypatches.

## Verified checkpoint — 2026-12-26

Commit 6a824087: 42/42 sustained-absorption tests passed locally, including both Wedge directions at the equal-millisecond boundary and strict PAPER rejection. Historical AXISUSDT Rising Wedge replay without monkeypatches: 676004 events, APPROVED -> OPEN -> CLOSED; SELL 38 of 179 at 0.2793, remainder cancelled, TAKE BUY 38 at 0.2585082571428571500, net PnL 0.78175352581714258566 USDT. No remaining protection. Current instrument metadata used; historical metadata parity not established. Historical Falling Wedge, strictly later synthetic continuation, reset/freshness and remaining lifecycle regressions are pending. No PAPER acceptance or deployment.

## Historical supersession — 2026-12-28

The previous draft parity plan treated strict PAPER chronology as the reference for historical runs. The resulting changes and receipts are retained as evidence, not as the authority for future migration.

## Current owner direction — 2026-12-29

[CR-HISTORICAL-PAPER-ENTRY-PARITY-001](CHANGE_REQUESTS/CR-HISTORICAL-PAPER-ENTRY-PARITY-001.md) now owns the historical-to-PAPER architecture and baseline preservation. Do not automatically continue tightening the preserved historical chronology to match unproven PAPER behavior, or automatically revert the previous draft's changes. Compare pinned positive and negative evidence against actual causal/market invariants and independently establish a historical defect before changing it. No fabricated fill, relaxed risk/protection, or unconditional change to PAPER chronology; prior scope does not authorize implementation of a material new architecture or deployment.
