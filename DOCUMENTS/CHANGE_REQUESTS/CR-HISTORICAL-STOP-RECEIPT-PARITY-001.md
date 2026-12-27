# CR-HISTORICAL-STOP-RECEIPT-PARITY-001 — Historical STOP Receipt Parity with the Common STOP Finalizer

<!-- CHANGE_REQUEST_METADATA_BEGIN -->
```json
{
  "schema_version": "1.0",
  "id": "CR-HISTORICAL-STOP-RECEIPT-PARITY-001",
  "title": "Historical STOP Receipt Parity with the Common STOP Finalizer",
  "status": "IMPLEMENTED_VERIFYING",
  "revision": "1.1",
  "lifecycle_stage": "VERIFY",
  "objective": "Connect the original L2 HistoricalStopSettlement evidence to the shared production STOP finalizer (finalize_box_protection_obligation) in research/simulator_v2/robot_sandbox.py, with full receipt parity to the existing historical TAKE path: original evidence is checked before any exit-ledger mutation, ownership and causality are preserved, and no second STOP engine is introduced.",
  "non_goals": [
    "Changes to STOP strategy, sizing, trigger semantics or LIVE behavior",
    "OHLC/minute-close STOP path (after_committed_minute) behavior",
    "Any publication, deployment or runtime control"
  ],
  "approved_scope": [
    "New _apply_historical_stop_fill in research/simulator_v2/robot_sandbox.py mirroring _apply_historical_take_fill, consuming exchange.last_historical_stop_settlement",
    "STOP_FILLED dispatch in after_historical_events with the _stop_fill receipt suffix",
    "Through test and negative tests in tests/test_simulator_v2_robot_sandbox.py"
  ],
  "prohibited_scope": [
    "LIVE behavior or mutation-gate changes",
    "Modifying virtual_exchange.py STOP settlement evidence production",
    "Bypassing or relaxing PAPER-only Box guards"
  ],
  "authoritative_references": [
    "AGENTS.md",
    "research/simulator_v2/robot_sandbox.py",
    "research/simulator_v2/virtual_exchange.py (HistoricalStopSettlement, STOP_FILLED event)",
    "terminal/application/box_protection_finalizer.py",
    "tests/test_simulator_v2_robot_sandbox.py"
  ],
  "approved_decisions": [
    "The historical STOP receipt is finalised through the same latch -> EXIT identity reservation -> DISPATCHING -> durable execution -> finalize_box_protection_obligation chain as TAKE, with winning_leg='STOP' and trigger_price from the original protection, not from the fill",
    "Original HistoricalStopSettlement fields (receipt, entry_order_id, trigger_at_ms, stop_price, book) are verified before any store mutation; refusal is fail-closed with a named reason",
    "Receipt fill price is the original L2 sweep result; stop_price parity is proven via the durable OPEN trade's stop_price (TRADE_STOP_PRICE refusal), not by forcing fill.price == stop_price",
    "Source clock parity is exactly trigger < book.available_at_ms == fill.virtual_time_ms <= trigger+250ms (TRIGGER_ORDER / BOOK_FILL_CLOCK / TRIGGER_WINDOW refusals), preserving the original source clocks in the latched obligation",
    "The armed protection owns STOP terms: refusal STOP_LOSS when protection.stop_loss disagrees with the original evidence stop_price",
    "Book causality (book.available_at_ms <= trigger_at_ms), run id, symbol, clock and position side/quantity parity mirror the TAKE refusals exactly"
  ],
  "acceptance_criteria": [
    "STOP_FILLED historical receipt reaches the common finalizer with winning_leg='STOP' and original evidence preserved (through test passes)",
    "Broken evidence (receipt, entry order id, trigger order/window, missing evidence), protection STOP mismatch and trade STOP mismatch are rejected before any exit-ledger mutation (negative tests pass)",
    "Integration test with a real SQLiteStore and the real finalize_box_protection_obligation (no execution mocks) proves the trade CLOSED at exit_reason STOP, FLAT position, cleared protection, and rejects a settlement outside trigger+250ms",
    "tests/test_simulator_v2_robot_sandbox.py and tests/test_simulator_v2_virtual_exchange.py pass under py -3.12"
  ]
}
```
<!-- CHANGE_REQUEST_METADATA_END -->

## Change

`research/simulator_v2/robot_sandbox.py`:

- Added `ConnectedSimulationRobot._apply_historical_stop_fill`, the STOP twin of
  `_apply_historical_take_fill`. It reads the exchange's original
  `HistoricalStopSettlement` and, only after every parity check passes, latches
  a durable `winning_leg="STOP"` obligation, reserves the EXIT order identity,
  transitions TRIGGERED → DISPATCHING, applies the original receipt fill,
  proves execution durability and calls the shared
  `finalize_box_protection_obligation`.
- `after_historical_events` now accepts `STOP_FILLED` receipts (suffix
  `_stop_fill`, same entry-order ownership as TAKE) and dispatches them to the
  new method. The OHLC minute-close STOP path is untouched.

Fail-closed refusal reasons (checked before any mutation): EVIDENCE_MISSING,
EVIDENCE_RECEIPT, ENTRY_ORDER_ID, EVENT_KIND, FILL_ID, EVENT_CLOCK,
TRIGGER_ORDER (book not after trigger), BOOK_FILL_CLOCK (fill clock differs
from the settling book), TRIGGER_WINDOW (settlement beyond trigger+250ms),
FUTURE_FILL, RUN_ID, FILL_SYMBOL, BOOK_SYMBOL, POSITION_SIDE,
POSITION_QUANTITY, OPEN_TRADE, PROTECTION_MISSING, PROTECTION_STATUS,
PROTECTION_PENDING, STOP_LOSS (protection.stop_loss parity), TRADE_STOP_PRICE,
SOURCE_CANDIDATE.

Source clocks are preserved exactly in the latched obligation:
`source_event_at_ms = trigger_at_ms`, `source_received_at_ms`,
`source_sequence`, `source_update_id`, `source_matching_engine_cts_ms` from
the original settling book, and `market_event_id` keyed by the original entry
order and trigger time.

## Tests

- `tests/test_simulator_v2_robot_sandbox.py::
  test_historical_stop_uses_durable_exit_obligation_and_finalizer` — through
  STOP receipt test (exact latch arguments with the original trigger/book
  clocks, EXIT identity reservation, finalizer call) plus negative cases:
  broken receipt, wrong entry order id, book-not-after-trigger, settlement
  beyond trigger+250ms, missing evidence, protection STOP_LOSS mismatch and
  OPEN-trade STOP mismatch; every negative case asserts no latch and no fill
  application happened.
- `tests/test_simulator_v2_robot_sandbox.py::
  test_historical_stop_parity_hits_real_store_and_finalizer` — integration
  test with a real `SQLiteStore` (Box plan → handoff → attempt ownership →
  OPEN trade → ENTRY ownership and execution → confirmed protection) and the
  real `finalize_box_protection_obligation`, no execution mocks: the original
  L2 STOP receipt closes the trade (`exit_reason="STOP"`, exit price from the
  receipt), position goes FLAT, protection projection is cleared, exactly two
  durable executions exist; a re-played settlement outside trigger+250ms is
  rejected fail-closed.

## Evidence

- Verified 2026-12-23: `py -3.12 -m pytest tests/test_simulator_v2_robot_sandbox.py
  tests/test_simulator_v2_virtual_exchange.py` — 28 passed, 7 subtests passed.

## Out of scope performed

None. No publication, no runtime, no virtual_exchange.py changes.

## Superseding owner decision ? 2026-12-23

CR-HISTORICAL-STOP-EXECUTION-PARITY-001 supersedes all requirements above imposing a 250ms post-trigger settlement deadline or TRIGGER_WINDOW refusal. Those statements describe the former contract only. A latched STOP remains pending until proven causal execution. Settlement latency is diagnostic; independent pre-trigger book freshness, ownership, liquidity and causal evidence checks remain binding.
