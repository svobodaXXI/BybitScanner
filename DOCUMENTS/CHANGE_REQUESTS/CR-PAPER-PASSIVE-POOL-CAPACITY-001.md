# CR-PAPER-PASSIVE-POOL-CAPACITY-001

Owner authorized 2026-12-30; implementation and targeted tests only, no merge or runtime mutation.

## Scope
Parameterize the existing PAPER flow hub capacity, default 8, explicit integer 1–32. Capture-only remains 1. Reject invalid enabled configuration. Preserve existing hub, rotation, freshness, Admission and protection semantics.

## Evidence and reuse
Existing MarketDataHub already accepts capacity and multiplexes topics. Local public-data experiment stepped through 8/16/32 subscriptions, observed ACKs and L200 frames, generation 1 and zero invalid frames in readable records. One output record was truncated; gap flags remained true. This is subscription feasibility, not proof of continuous flow or peak-load safety. LEAN multi-socket subscription management is an architectural reference; no donor code copied and no new transport required for this bounded change.

## Validation
Test default, explicit 16/32, invalid values and capture-only behavior; run existing hub and native rotation regression tests. Before separately authorized installation, verify freshness and continuity under representative active-symbol load. No trading thresholds, runtime permissions or acceptance criteria changed.
