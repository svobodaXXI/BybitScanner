# CR-UNIFIED-CAUSAL-MARKET-WINDOW-001

## Owner authorization

2026-12-22: unify duplicated causal market-window validation
between Robot and simulator while preserving existing semantics.
Any change to causal semantics requires separate owner approval.

## Stage 1

Centralize the causal book baseline predicate in the existing
sustained_absorption module.

Robot and historical simulator use the same predicate.
Existing baseline selection policies, rejection statuses,
source continuity checks and end witnesses remain unchanged.

## Invariants

Preserve the 20-second evidence window, Admission, strategy
thresholds, risk, STOP/TAKE and fail-closed behavior.

No merge, runtime mutation, VPS, LIVE or MIRROR.

## Verification

- Existing targeted regression: 96 tests, 61 subtests passed.
- Boundary regression: 41 tests, 22 subtests passed.

## Remaining work

Investigate remaining duplicated validation and the causal
availability barrier. Do not change temporal semantics
without separate authorization.
