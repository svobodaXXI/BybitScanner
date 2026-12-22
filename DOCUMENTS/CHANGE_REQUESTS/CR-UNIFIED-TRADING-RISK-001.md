# CR-UNIFIED-TRADING-RISK-001

## Owner authorization

2026-12-22: unify the canonical trading-risk calculation for PAPER and
SIMULATION Box impulse entries with isolated fact sources.

Proven divergence: `research/simulator_v2/robot_sandbox.py::
_simulation_impulse_risk` returned the configured
`terms.maximum_loss_usdt` (an explicit research assumption) after a naive
balance check, instead of the production calculation
`terminal/application/ikigai_box_first_grid.py::
_box_impulse_account_limit_and_portfolio`.

## Goal

One canonical account-risk decision for both owners:
`mirror_retest_sidecar.read_account_facts` obligations +
`retest_account_risk.account_risk_limit`.

Only the daily-loss gate facts differ by owner and stay isolated:
PAPER reads the PAPER equity journal via `read_account_facts`;
SIMULATION builds the same-shaped gate facts from its own virtual
ledger snapshot (`paper_daily_equity.msk_day_start_ms`,
`PaperDailyEquityFacts`, `robot_autopilot.daily_loss_gate_facts`,
`robot_autopilot.daily_loss_gate_enabled`). Unavailable facts refuse
through the same `account_risk_limit`; nothing is fabricated.

The PAPER-only `robot_portfolio` collector is preserved untouched: it
hard-requires the PAPER account row, so SIMULATION's equivalent flat /
no-working-LIMIT proof stays its existing risk-reader isolation guard
plus the commit's `COMMIT_NONFLAT` / `COMMIT_EXISTING_LIMIT_OR_PROTECTION`
checks. No parallel risk algorithm is introduced: both owners run the
same obligations collector and the same limit function on their own
isolated facts.

## Invariants

Preserve Admission, strategic thresholds, STOP/TAKE, PAPER authorities
and the existing PAPER patch/adapter seam. The explicit SIMULATION
`terms.maximum_loss_usdt` remains a plan-level research bound enforced
by the planner, never an account-risk substitute. No repeated entries,
no merge, no runtime mutation, no VPS, no LIVE, no MIRROR.

## Stage 1

Extract the unchanged PAPER fact collection into
`_box_impulse_account_risk_inputs` (pure refactor, same behavior and
`(None, {})` refusal shape) and add the public
`simulation_box_impulse_account_limit_and_portfolio` composition; the
sandbox risk reader delegates to it with its own real gate facts.

## Verification

- Targeted: `tests/test_simulator_v2_robot_sandbox.py` — 12 passed
  (equivalence on identical facts including refusals, canonical account
  risk through the sandbox reader, unavailable-fact refusal).
- Existing: simulator_v2 suite — 230 passed, 2 skipped;
  `test_robot_portfolio.py` — 53 passed; `test_robot_pattern_flow_observer.py`
  — 106 passed; box lifecycle / historical execution / passive flow /
  retest_account_risk — 134 passed.
- Wide `box` sweep: 23 failures and 32 errors reproduce identically on
  the clean tree (pre-existing, unrelated).

## Remaining work

- Facade blocked in this environment: `task start` and `task finish`
  require an origin mirror of `monolith/p0-unified-trading-risk`, the
  branch is unpublished and the task forbids push. Local edits only;
  publish the branch, then run the protected `task start` / `task finish`
  transaction for the PASS receipt.
