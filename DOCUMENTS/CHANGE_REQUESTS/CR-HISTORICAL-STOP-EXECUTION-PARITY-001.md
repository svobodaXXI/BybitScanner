# CR-HISTORICAL-STOP-EXECUTION-PARITY-001

Status: OWNER_AUTHORIZED / NOT_IMPLEMENTED
Owner decision: 2026-12-23.

## Contract
A triggered historical STOP remains a durable close obligation until proven execution. The 250 ms trigger-to-settlement interval is a diagnostic metric, not an execution deadline. Execute against causally available, trustworthy liquidity; retain strict event ordering, continuity, ownership, reduce-only, quantity, fee and execution evidence checks. Missing or unproven liquidity must not fabricate a fill. Do not silently discard the obligation or relax unrelated freshness gates.

Reuse the production Box owned-order cancellation mechanism in PAPER and historical simulation, preserving its identity, idempotency and terminal-state semantics. Cancellation requires proven ownership and execution evidence. Do not silently delete linked orders or permit reversal.

## Reference
NautilusTrader pinned revision ba631a1d3f74f5036b92d37a49bbe7fef2ad8def, crates/execution/src/matching_engine/engine.rs: trigger_stop_order, fill_market_order, cancel_order, cancel_contingent_orders, OCO handling. The inspected stop-market path delegates to market execution and has no fixed 250 ms settlement cutoff. Independently adapt the mechanism to existing BybitScanner contracts; no upstream code copying. Upstream LGPL-3.0. Reference regression tests for contingent cancellation remain to be checked.

## Acceptance
Verify RAREUSDT and DOLOUSDT using original archives and causal inputs; AXISUSDT regression. Test delayed valid liquidity, missing or discontinuous data, duplicate receipts, linked order cancellation, no reversal and correct aggregate STOP/TAKE settlement. Report actual settlement latency and any unresolved obligation. No outcome fitting. Prove shared trading logic and adapter boundaries before PAPER acceptance.

## Scope
Existing monolith/p0-historical-box-catchup branch and current multi-order execution workstream. No new branch, merge, runtime mutation, VPS, LIVE or MIRROR. PAPER activation requires separate authorization. This approval does not change production trading thresholds or authorize deployment.
