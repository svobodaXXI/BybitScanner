# CR-HISTORICAL-L2-MULTI-ORDER-EXECUTION-001

Status: OWNER_AUTHORIZED / IMPLEMENTATION_IN_PROGRESS

## Objective
Extend the existing VirtualExchange with historical L2 multi-order
MARKET/LIMIT execution and aggregate STOP/TAKE protection.

## Constraints
Preserve production trading rules, Admission, risk, causality and
fail-closed behavior. No outcome fitting or parallel execution engine.
No merge, runtime, VPS, LIVE or MIRROR.

## Reference implementations
- NautilusTrader: matching engine and liquidity consumption.
- HftBacktest: partial fills and queue modeling.
- QuantConnect LEAN: execution reconciliation.

Verify source licenses before adapting code.

## Acceptance
Historical RAREUSDT replay, AXIS regression, causal execution,
no duplicate fills and correct aggregate protection.

## Current state
Interrupted implementation recovered from verified backup.
Multi-order L2 execution remains incomplete.
