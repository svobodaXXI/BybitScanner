# CR-NATIVE-SOURCE-ROTATION-001 — Bounded fair native-source rotation in the PAPER flow-observer pool

<!-- CHANGE_REQUEST_METADATA_BEGIN -->
```json
{
  "schema_version": "1.0",
  "id": "CR-NATIVE-SOURCE-ROTATION-001",
  "title": "Bounded fair native-source rotation: retain past warm-up only actionable/near-entry hosts, rotate all others by a monotonic fairness queue, queue strictly precedes tape-activity rank within the rotating tier",
  "governance_type": "DESIGN_TO_IMPLEMENTATION_CHANGE_REQUEST",
  "status": "OWNER_APPROVED_IMPLEMENTED_LOCAL_UNPUBLISHED",
  "revision": "1.0",
  "lifecycle_stage": "IMPLEMENT",
  "objective": "Implement the owner ChangeRequest from https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7931122611 (owner diagnostic: APPROVED=NATIVE_SELECTED=289, 150 candidates older than 24h, zero entries). Native PAPER flow-only sources (flow_only_capacity=8) were monopolized: any incumbent with merely active tape kept activity_rank=0 past the warm-up turn and held its slot indefinitely, so the rotating cohort never reached long-waiting APPROVED candidates. After this change: (1) only proven actionable (native trigger) or near-entry (IKIGAI_BOX with BOX_ENTRY_READY phase) hosts are retained past warm-up; (2) every other warmed lease rotates out after the warm-up turn and rejoins the fairness queue at the back; (3) the queue is a strictly monotonic per-candidate turn counter stamped at selection and at release, eliminating same-millisecond timestamp ties that candidate_id sort order resolved into a stable 50/50/33.33/33.33/33.33 share split; (4) within tier=2 the queue position strictly precedes activity_rank; the early-sparse mechanism (tier-1 live recheck of a sparse warm host and one early slot for a positively active unwatched peer) and the warm-up turn are preserved; (5) bounded waiting is verified under constantly rotating activity hints.",
  "non_goals": [
    "Any change to the 20s/5s evidence window, Admission, strategy thresholds, risk, STOP/TAKE or refusal-capture gates",
    "Any change to selector/Admission side (read_native_monitor_selection, select_native_monitor_candidates); near_entry selector wiring stays as is",
    "WS subscribe/unsubscribe transport, hub flow_only capacity accounting, pinned handoff and open-management paths",
    "Runtime start/stop, PAPER/VPS/LIVE/MIRROR operations, merge or publication",
    "XP or acceptance claims; owner acceptance remains pending and separate"
  ],
  "approved_scope": [
    "terminal/market_data/pattern_flow_observer.py: _sync_native_pool rank() — tier 0 retains actionable or near-entry (box) incumbents; tier 1 warm-up turn unchanged including missed_warm_turn; tier 2 sorts by (tier, monotonic turn stamp, activity_rank) so the fairness queue precedes tape activity and ties are impossible",
    "terminal/market_data/pattern_flow_observer.py: new _native_pool_turn dict + _native_turn_counter with _next_native_turn(); stamped at cohort selection and at lease release; pruned with _native_pool_served by approved candidate ids; cleared in close()",
    "terminal/market_data/pattern_flow_observer.py: _native_pool_served keeps wall-clock semantics only for the existing missed_warm_turn inspection rule",
    "tests/test_robot_pattern_flow_observer.py: shared _native_pool_fixture plus five regression tests — mere-activity rotation after warm-up, actionable retention, isolated near-entry Box retention (host explicitly not actionable), multi-cycle no-starvation with mixed activity (120 passes, shares within 44..52 of equal 48), bounded waiting under constantly rotating activity hints (100 passes, per-candidate max gap <= 10 passes, shares within 42..58)"
  ],
  "prohibited_scope": [
    "Relaxing chronology, coverage, freshness, admission, causal-check or trading thresholds to manufacture entries",
    "Giving tape activity priority over the fairness queue within the rotating tier",
    "Removing the warm-up turn or the early-sparse live-recheck exception",
    "Editing trading core, ledger, Simulator settlement, Diary/Replay or VPS/release surfaces",
    "Manual SQL, runtime mutation, LIVE paths"
  ],
  "authoritative_references": [
    "AGENTS.md",
    "https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7931122611 (owner ChangeRequest and Kimi local-execution handoff)",
    "DOCUMENTS/ASSISTANT_RULES/80-development.md",
    "DOCUMENTS/GITHUB_FIRST_WORKFLOW.md"
  ],
  "context_scope_paths": [
    "terminal/market_data/pattern_flow_observer.py",
    "terminal/market_data/hub.py (read-only context: flow_only_capacity, subscribe/release_flow_only)",
    "terminal/runtime/paper_http_server.py (read-only context: flow_only_capacity=8, bind_native_monitor_selection)"
  ],
  "context_test_paths": [
    "tests/test_robot_pattern_flow_observer.py"
  ]
}
```
<!-- CHANGE_REQUEST_METADATA_END -->

## Implementation summary

- Root cause verified in code (not inferred from counts): `rank()` granted
  `activity_rank=0` to any incumbent with merely active tape for the whole
  `NATIVE_PROBE_TURN_MS` freshness window, and re-selection refreshed that
  window, so liquid incumbents held flow-only slots indefinitely while 150+
  older APPROVED candidates never rotated in.
- Confirmed secondary defect (multi-cycle simulation): per-pass wall-clock
  `served=now` stamps tie within one millisecond and the tie fell through to
  `candidate_id` sort order, producing a stable 50/50/33.33/33.33/33.33 share split
  instead of an equal 40% each across rotation cycles.
- Fix: monotonic `_native_pool_turn` counter (stamp at selection and at
  release, prune with `by_id`, clear in `close()`); tier-2 key is
  `(tier, turn, activity_rank)`, so the queue strictly precedes activity and
  exact ties are impossible. `activity_rank` is preserved only as the
  documented early-sparse tiebreak/expression.
- Retention contract: tier 0 = actionable (`_native_pool_actionable`) or
  near-entry (`box` flag = IKIGAI_BOX + BOX_ENTRY_READY); tier 1 = warm-up
  turn unchanged (incl. `missed_warm_turn` one-time proven-cursor revision);
  everything else rotates after warm-up to the back of the queue.

## Verification (local, Windows worktree C:\BybitScanner-P0-Causal)

- `python -m unittest tests.test_robot_pattern_flow_observer`: 104 tests,
  0 regressions. The same 35 pre-existing errors (`ModuleNotFoundError:
  requests` in unrelated e2e imports) exist on the clean baseline without
  this change.
- Independent verification run of the addressed suite: 107/107 passed in
  total (this CR's full target set, including the new rotation/bounded-
  waiting regressions).
- `python -m unittest tests.test_simulator_v2_passive_flow_replay`: 3/3 OK.
- New regression evidence: rotation of a mere-activity incumbent after
  warm-up; actionable host retained past warm-up; near-entry Box host
  retained past warm-up with `native_fixed_window_actionable` forced False
  (isolated from the actionable path); 120-pass mixed-activity simulation
  yields turns 48/48/48/48/48 per candidate (capacity 2, 5 candidates);
  100-pass constantly-rotating-hint simulation yields max per-candidate
  waiting gap of 5 passes (bound asserted <= 10).
- Measured pre-change baseline for the same 120-pass mixed-activity
  simulation: seat shares 60/60/40/40/40 out of 240 seats (BTC 60, ETH 60,
  XRP 40, ADA 40, SOL 40) — a stable limit cycle of roughly 50%/50%/25%/
  25%/25% instead of the equal 40% each; post-change: 48 each.
- Bounded waiting holds conditioned on rotating slots being available: the
  waiting bound applies to the cohort competing for the rotating seats
  (`flow_only_capacity` minus seats held by retained actionable/near-entry
  hosts). Seats held by retention do not rotate, so with all seats retained
  the queue has no rotating slot and waiting is governed by retention
  release, not by the round-robin clock. With at least one rotating slot
  free, every queued candidate's waiting time between turns is bounded by
  the round-robin cycle, independent of activity-hint patterns.

## Boundaries

No merge, publication, runtime start/stop, PAPER/VPS/LIVE/MIRROR mutation.
Publication and PR remain MONOLITH-owned per the owner handoff. Owner
acceptance is not claimed.
