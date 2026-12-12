# BybitScanner — Quest Reward Ledger

Status: ACTIVE  
Policy: APPEND-ONLY REWARD AUTHORITY  
Introduced: 2026-09-27

Purpose: make XP, achievements and loot auditable instead of relying on chat
memory or a single mutable total in `QUEST_STATE.md`.

## Rules

1. Every XP/achievement/loot change is appended here when its verified outcome
   is established.
2. Each entry records the outcome, evidence, XP before, delta, XP after,
   achievements and reusable loot.
3. `QUEST_STATE.md` is only the current projection of this ledger.
4. A chat message containing a different XP total is treated as a
   reconciliation request, not sufficient authority to silently rewrite the
   score. Reconcile against this ledger and the underlying outcome evidence.
5. Owner corrections can repair a factual ledger error, but the correction is
   itself recorded; history is not silently rewritten.
6. Commits, test counts, hours, documentation volume and planning do not earn
   XP by themselves.
7. Achievements may award 0 XP. XP is awarded only when the separately defined
   outcome threshold is met.
8. When a quest/boss/raid completion changes XP, achievements or loot, updating
   this ledger and `QUEST_STATE.md` is part of Definition of Done, not a
   follow-up documentation task.
9. Assistants must never claim a new total/level/achievement as canonical
   until the corresponding ledger entry exists.

## Migration baseline

Historical reward events before this ledger were not consistently itemized.
Do not invent a retroactive decomposition.

### REWARD-BASELINE-20260927

- Date: 2026-09-27
- Type: baseline migration
- Outcome: owner-confirmed canonical score carried into the append-only ledger
- Evidence: owner reconciliation during the 2026-09-27 campaign session;
  earlier `QUEST_STATE.md` projection was proven stale
- XP before: not reconstructed
- XP delta: not reconstructed
- **Canonical XP after migration: 140**
- Level: **2 — Охотник за пивотами**
- Achievement changes: none assigned by this baseline entry
- Loot: append-only reward accounting authority
- Note: this is not a new reward and must not be counted again

### ACH-CONTEXT-20260927

- Date: 2026-09-27
- Type: achievement
- Outcome: a new BybitScanner chat recovered repository authority, active
  project context and visible Russian game mode without the owner manually
  reconstructing the handoff
- Evidence: owner-observed new-chat bootstrap acceptance on 2026-09-27
- XP before: 140
- XP delta: 0
- XP after: 140
- Achievement opened: **«Контекст не потерян»**
- Loot: verified repository-driven game bootstrap

## Reward reconciliation — 2026-09-27

The migration baseline above was written before several later verified outcomes
landed on the same day. The entries below restore those missed rewards from
repository/runtime evidence. They are outcome-based; PR count, commit count,
test count and documentation do not earn XP by themselves.

### REWARD-TELEGRAM-MENU-20260927

- Date: 2026-09-27
- Type: quest stage
- Outcome: permanent owner Telegram Menu control surface repaired after
  owner messages/callbacks while preserving the state-aware Scanner action
- Evidence: merged PR #271, merge commit
  `e0afeee776e274b617cae3fa48641d84953779dd`
- XP before: 140
- XP delta: +25
- XP after: 165
- Achievement changes: none
- Loot: reusable owner-menu reassert path

### REWARD-SHARED-PATTERN-HANDOFF-20260927

- Date: 2026-09-27
- Type: quest stage
- Outcome: Wedge and L-shape durable Scanner candidates now cross one shared
  Pattern -> Robot pre-admission boundary without a second execution engine
- Evidence: merged PR #274, merge commit
  `878d18d8a25d71c8b20c832549d53e892563f0f3`
- XP before: 165
- XP delta: +25
- XP after: 190
- Achievement opened: **«Новый монстр, старый движок»**
- Loot: shared `pattern_robot_integration.py` handoff boundary

### REWARD-BOX-TRUTHFUL-AFFORDANCE-20260927

- Date: 2026-09-27
- Type: quest stage
- Outcome: non-executable Ikigai Box signals no longer expose a misleading
  `🤖 Робот` action; unsupported Box execution remains fail-closed
- Evidence: merged PR #275, merge commit
  `03d19cb82b52741d38ec053ab09d66c820f5ac3f`
- XP before: 190
- XP delta: +25
- XP after: 215
- Achievement changes: none
- Loot: truthful capability-bound Telegram action contract

### REWARD-INGRESS-OVERFLOW-EVIDENCE-20260927

- Date: 2026-09-27
- Type: reconnaissance
- Outcome: a future protection `ingress_overflow` preserves current ingress
  metrics and lifecycle role in the fail-closed log, reducing postmortem
  uncertainty without changing recovery/trading semantics
- Evidence: merged PR #278, merge commit
  `188e68b92ead15475031c717706e1546b70bcaae`
- XP before: 215
- XP delta: +10
- XP after: 225
- Achievement changes: none
- Loot: reusable overflow postmortem evidence snapshot

### REWARD-DUAL-TIMEFRAME-CONTRACT-20260927

- Date: 2026-09-27
- Type: reconnaissance
- Outcome: existing Scanner behavior is now regression-proven to process each
  symbol in strict 5m -> 1m order and keep Wedge signal state independent by
  symbol x timeframe x pattern x formation
- Evidence: merged PR #279, merge commit
  `0037b9218900001d2f8a6e9f4ad44b7230ef0d4a`
- XP before: 225
- XP delta: +10
- XP after: 235
- Achievement changes: none; this focused contract proof is not the full
  owner-run acceptance required for «Оба этажа зачищены»
- Loot: dual-timeframe regression contract in Robot PAPER acceptance

### REWARD-DESKTOP-RUNTIME-COMPOSITION-20260927

- Date: 2026-09-27
- Type: big quest
- Outcome: canonical desktop PAPER Robot start/stop composition is complete and
  owner-verified end-to-end; safe-stop now reaches the repository module,
  returns exit code 0 and persists `ROBOT_STOPPED / ROBOT_STOPPED` while
  intentionally leaving backend/Telegram alive
- Evidence: merged PR #276
  (`0f72355eca73be2981d5e406614467fe7e27c7ff`), launcher fix PR #280
  (`adcd44e1580a1f7648abb79c20a84c6980859660`), Robot PAPER acceptance #218
  SUCCESS, and owner real-run safe-stop evidence
- XP before: 235
- XP delta: +50
- XP after: 285
- Level after: **3 — Следопыт клиньев**
- Achievement opened: **«Малый патч — большая добыча»**
- Loot: canonical desktop start/stop surface + known safe-stop recovery path

### REWARD-RECONCILIATION-NOTE-20260927

- Date: 2026-09-27
- Type: accounting correction
- Outcome: reward ledger caught up with verified post-baseline outcomes
- Evidence: repository history and the runtime evidence referenced above
- XP before: 285
- XP delta: 0
- **Canonical XP after reconciliation: 285**
- Level: **3 — Следопыт клиньев**
- Note: AIGENSYN PR #270 predates the 140-XP migration baseline and is not
  counted again; open draft PR #267 (position-card presentation) is not
  reward-eligible until its required acceptance/merge boundary is satisfied.

### REWARD-FAST-STATISTICS-20261126

- Date: 2026-11-26
- Type: quest stage
- Outcome: «Быстрая статистика» — owner confirmed Robot → Statistics → ALL → Deals opens in approximately 1–2 seconds in Telegram after the release.
- Evidence: [owner acceptance #1077](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7200551057); [PR #1373](https://github.com/svobodaXXI/BybitScanner/pull/1373), installed SHA `64a30dea74212a8cc768c723575c0c9f94d1514d`, [PAPER postcheck](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7200123812).
- XP before: 285
- XP delta: +25
- XP after: 310
- Level: **3 — Следопыт клиньев**
- Achievement changes: none
- Loot: request-local candidate-order index preserving exact evidence and ambiguity rejection; reusable per-stage latency diagnosis.
- Note: owner estimate, not instrumented post-release HTTP timing; no measured speedup ratio claimed. No duplicate reward for tests or deployment.



### REWARD-ROBOT-AUTOPILOT-20261129

- Date: 2026-11-29
- Type: quest stage
- Outcome: «Верный портал» — owner accepted Robot button opening Autopilot after stale auth bootstrap was diagnosed and isolated service recovery verified.
- Evidence: [root cause #1311](https://github.com/svobodaXXI/BybitScanner/issues/1311#issuecomment-7254423055), [host postcheck](https://github.com/svobodaXXI/BybitScanner/issues/1311#issuecomment-7254644614), [owner acceptance](https://github.com/svobodaXXI/BybitScanner/issues/1311#issuecomment-7254767108).
- XP before: 310
- XP delta: +25
- XP after: 335
- Level: **3 — Следопыт клиньев**
- Achievement changes: none
- Loot: ingress trace plus effective login byte comparison, isolated auth-sidecar recovery fast path.
- Note: accepted wrong-tab outcome only; no duplicate reward for prior frontend patches, CI, geometry, draft restoration or release prevention still awaiting verification.

### REWARD-EDITOR-CLEAN-CANVAS-20261130

- Date: 2026-11-30
- Type: quest stage
- Outcome: «Чистый холст» — owner confirmed clearing prior geometry when creating a new signal, chart panning and scaling work in Editor.
- Evidence: [owner acceptance #1455](https://github.com/svobodaXXI/BybitScanner/issues/1455#issuecomment-7279874465), [PR #1462](https://github.com/svobodaXXI/BybitScanner/pull/1462), [observed installed package](https://github.com/svobodaXXI/BybitScanner/issues/1212#issuecomment-7279267231).
- XP before: 335
- XP delta: +25
- XP after: 360
- Level: **3 — Следопыт клиньев**
- Achievement changes: none
- Loot: independent new-signal geometry view and existing chart pan/price-axis zoom interactions.
- Note: future ray anchor recapture and returning to previous correction drafts were not independently confirmed by this acceptance; no reward for CI, commits or deployment alone.

### REWARD-MACHINE-TIME-LYTE-20261210

- Date: 2026-12-10
- Type: quest stage
- Outcome: «Хроника Робота» — owner accepted штатное обновление «Машины времени», повторный запуск с ярлыка и воспроизведение реальной закрытой LYTEUSDT PAPER-сделки с корректной перемоткой.
- Evidence: [owner acceptance #796](https://github.com/svobodaXXI/BybitScanner/issues/796#issuecomment-7571481719), [visual evidence](https://github.com/svobodaXXI/BybitScanner/issues/796#issuecomment-7571423480), [rewind](https://github.com/svobodaXXI/BybitScanner/issues/796#issuecomment-7571457851), [desktop release](https://github.com/svobodaXXI/BybitScanner/releases/tag/desktop-86b785d35ace890fd8ff49d79d28d82709c7ecc0); #1673/#1677.
- XP before: 360
- XP delta: +25
- XP after: 385
- Level: **3 — Следопыт клиньев**
- Achievement changes: none
- Loot: verified local update/reopen and causal replay of a closed real PAPER episode with frozen plan provenance, exact fills and future-event masking.
- Note: one bounded accepted stage; original Admission and post-STOP history remain unknown; #1575 sequential virtual Box replay is not accepted. No reward for CI, commits, publication or repeated checks; no VPS or trading change.

### REWARD-BOX-SEPARATE-CAMPAIGNS-20261211

- Date: 2026-12-11
- Type: quest stage
- Outcome: «Раздельные кампании BOX» — owner accepted visual replay of separate virtual Box campaigns and correct restoration of frozen geometry during rewind on Windows v86b785d3.
- Evidence: [owner acceptance #796](https://github.com/svobodaXXI/BybitScanner/issues/796#issuecomment-7605590751), [forward](https://github.com/svobodaXXI/BybitScanner/issues/796#issuecomment-7605552963), [rewind](https://github.com/svobodaXXI/BybitScanner/issues/796#issuecomment-7605579046), [historical run](https://github.com/svobodaXXI/BybitScanner/issues/796#issuecomment-7589336913); #1575.
- XP before: 385
- XP delta: +25
- XP after: 410
- Level: **3 — Следопыт клиньев**
- Achievement changes: none
- Loot: verified historical three-campaign replay with independent immutable Fibonacci geometry and causal masking of future executions.
- Note: accepted visual import/rewind only; #1698/#1700 adapter fixes verified in separate historical process, not yet published in desktop package. Shortcut persistence, real PAPER execution, original Admission/post-STOP history and full #796 remain unproven. No duplicate reward for fixes, tests or release; no VPS or trading changes.

### REWARD-BOX-CAMPAIGN-ECONOMICS-20261211

- Date: 2026-12-11
- Type: quest stage
- Outcome: «Экономика кампаний BOX» — owner accepted separate net PnL and fees per native SIMULATION Box campaign with exact reconciliation to the existing virtual account.
- Evidence: [owner acceptance #796](https://github.com/svobodaXXI/BybitScanner/issues/796#issuecomment-7626609184), [historical run](https://github.com/svobodaXXI/BybitScanner/issues/796#issuecomment-7626503315), [PR #1716](https://github.com/svobodaXXI/BybitScanner/pull/1716), merged b78f529d229e78309e8dd0a729809168c9e93f56.
- XP before: 410
- XP delta: +25
- XP after: 435
- Level: **3 — Следопыт клиньев**
- Achievement changes: none
- Loot: exact native-account campaign financial projection (including no-execution/open-at-end cases); accepted historical XRPUSDT three-campaign reconciliation, 16 virtual fills, net +1.9940285 USDT, fees 0.35847150 USDT, zero residual.
- Note: distinct accepted financial-report outcome, not duplicate visual replay reward. Historical OHLC SIMULATION with explicit research risk assumptions; separate process with pinned module blobs, not installed desktop or PAPER acceptance. No claim of strategy profitability or full #796 closure. No reward for CI/merge or further publication; no VPS/runtime/trading changes.
