# CR-DECISION-TIME-CAUSAL-WINDOW-001

## Owner authorization

2026-12-22 (owner-approved): eliminate the requirement that the causal
book baseline be received by the start of the 20-second evidence window.
Receipt by the decision moment is sufficient. This is the separate
authorization referenced by CR-UNIFIED-CAUSAL-MARKET-WINDOW-001
("Do not change temporal semantics without separate authorization").

## Evidence of necessity

A real Bybit capture review found 13555 late baselines out of 33490
research windows: the last pre-window book state existed on the exchange
before the window start but reached the host after it. Under the previous
start-time receipt rule all 13555 windows were rejected or pushed onto the
earlier-cut fallback.

## Change

One shared mechanism in `terminal/market_data/sustained_absorption.py`:

- New predicate `decision_time_baseline(book, start_ms, decision_ms)`:
  the exchange event predates the window (`event_ms < start_ms`) and the
  host receipt predates the decision (`available_at_ms <= decision_ms`).
- `observe_sustained_absorption` selects the baseline with the existing
  `latest_pre_window_index` (last pre-window state by exchange event) and
  validates it with `decision_time_baseline`. The old requirements
  "baseline received by start" and "second state also pre-window" are
  removed. Event freshness (`start_ms - event_ms <= max_quote_age_ms`),
  consecutive update IDs, end witness freshness, per-state receipt bounds
  and all matching logic are unchanged.

Consistent consumers, no duplicated logic:

- `L200BookCursor.window` accepts the same decision-time baseline.
- The earlier-cut fallback (`previous_causal_start` and its window
  selection) is removed: under the new rule it is unreachable, because a
  pre-window state now always satisfies the baseline whenever one exists.
- `native_window_failure_detail` keeps its labels; "baseline late" now
  means unavailable even by the decision (future data), which the cursor
  rejects as `INVALID_RECEIPT`.
- Historical simulator adapters
  (`research/simulator_v2/box_historical_market.py`) already delegate
  baseline selection to the shared helper and observer, so they inherit
  the new selection without a forked implementation.

## Causal validity preserved

- Baseline information content is fixed by exchange event time strictly
  before the window; a late receipt cannot leak post-start market data
  into levels, initial depth, or matching.
- Trade matching, depletion and recovery credit keep strict event-time
  order, same-millisecond no-credit rule, once-only credit and stale
  credit clearing. A pre-window depletion witnessed only by a late
  receipt is attributed to the last pre-window state, not to the window.
- Future data (`available_at_ms > decision_ms`), update-ID gaps, crossed
  books and duplicate/mixed-generation frames still fail closed.

## Invariants

Preserve the 20-second evidence window, Admission, strategy thresholds,
risk, STOP/TAKE and fail-closed behavior. No merge, runtime mutation,
VPS, LIVE or MIRROR. No commit/push from the agent session.

## Verification

Targeted regressions in `tests/test_sustained_absorption.py`:
late baseline acceptance, future-data rejection, sequence-gap rejection,
no false recovery attribution from pre-window depletion, native window
acceptance at the nominal window, and failure-detail contract.
