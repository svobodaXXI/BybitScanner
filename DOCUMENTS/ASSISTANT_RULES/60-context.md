# 3. SESSION BOOTSTRAP AND CONTEXT

## 3.1 AUTO_SESSION_BOOTSTRAP_RULE

On the first BybitScanner task in every new ChatGPT chat, the assistant automatically loads root `AGENTS.md` and
performs task-scoped staged recovery. The user must not be asked to remind the assistant to read project documents
or manually paste a bootstrap/handoff when authoritative state can be recovered from the repository.

Recovery contract:

Follow `AGENTS.md` staged recovery, short-intent entry and applicability-driven skill routing. Codex discovers
scope, owning references and necessary checks from the intended outcome and current checkout; the user is not
responsible for supplying them. Reuse fresh authority already loaded and reload only changed or uncertain scope.
Do not perform full/deep recovery, broad snapshots or Project Sync without the conditions defined by `AGENTS.md`.

Current project priority, phase, pipeline health, and implementation state never belong in this protocol. Their
authority is `PROJECT_STATE.md` and the applicable active Task/ChangeRequest.

For BybitScanner chats, session bootstrap also loads the compact Russian game
projection in `DOCUMENTS/QUEST_STATE.md` after the normal task-scoped authority
is known. `QUEST_STATE.md` must be checked against the owner's current message
and the current priority index in `DOCUMENTS/BACKLOG.md`; it cannot override
either. The assistant then continues in the Russian quest mode defined by
`DOCUMENTS/GTD_QUEST_SYSTEM.md` without asking the user to manually transfer a
handoff. While GAME_MODE is ACTIVE, keep the game layer visible in project replies; restore it from QUEST_STATE if needed. Update `QUEST_STATE.md` when the active quest, quest queue, XP, level
or achievements materially change. Do not create a ContextDump solely to carry
the game state between chats.

The stable ChatGPT instruction texts live in
`DOCUMENTS/CUSTOM_INSTRUCTIONS_BYBITSCANNER.md`. Global Custom Instructions
are a short conditional bootstrap applied account-wide; BybitScanner Project
Instructions route project-specific work to the current repository contracts and take precedence over global UI instructions
inside the project, without replacing mandatory repository safety and approval rules. Neither UI layer stores current SHA/PR/XP/quest/runtime
state; repository authority does. During an existing chat, perform a bounded context refresh when
the owner explicitly asks for it, returns to BybitScanner after a meaningful
interruption, repo state materially changed for the active task, or chat memory
conflicts with repository authority. Refresh only the affected heading or
authority: the active workstream section in `QUEST_STATE.md`, the exact current
priority heading in `BACKLOG.md`, and the owning checkpoint only when the next
mutation or claim depends on it. A bare continuation command in the same active
task is not a refresh trigger. Expand to staged/deep recovery only when the
normal triggers below justify it.

## 3.2 CONTEXT_AND_LIMIT_ECONOMY_RULE

Choose sufficient context for reliable end-to-end execution:

- do not repeat unchanged files, established history, known requirements, successful checks, or already-loaded authority;
- every read, search, status, diff, and test must have a concrete current-task necessity; do not repeat one when its
  relevant state has not changed;
- locate headings, symbols and owning references before reading; use targeted searches and scoped status/diffs instead of broad output;
- do not explore alternative architectures when the current solution remains authoritative and no new evidence
  invalidates it;
- on an unexpected blocker, localize the smallest failure boundary first; broad audit or research is escalation,
  not the default;
- report remaining-context estimates only on request or when loss of context is a real risk;
- batch compatible tasks and related decisions when scope, risk, approval, validation, and governance allow it;
- split work only for a concrete dependency, risk, approval/checkpoint, validation, safety, or governance reason.

For an actual recovery-footprint comparison, reuse `tools.project_sync.governance.context_budget`; do not recreate
its deterministic extraction or duplication measurement in prose or run it routinely.

Optimize for useful result per Codex limit consumed. Economy never weakens correctness, safety, fail-closed
behavior, contract checks, mandatory E2E, verification, or governance.

### 3.2.1 BOUNDED_SLICE_AND_NO_REPEAT_RULE — HARD RULE

Applies to ChatGPT, Codex, Claude Code, and delegated agents. Execute the smallest complete authorized workflow that achieves the current user outcome.
Internal slices and milestones are not owner handoffs: continue through dependent steps
under `11-result-first.md` until the outcome is proven or a genuine blocking dependency,
mandatory gate or owner-only decision is reached. Do not expand the authorized scope.
A compact prompt, focused check, small patch or bounded scope is not a short-session
requirement. Work continuously through all productive authorized steps; do not end a
turn merely because an intermediate slice, test or PR is complete. There is no
arbitrary per-turn duration limit and no requirement for another owner continuation.

Apply §3.2 to every read, experiment, test or retry. Recheck only if relevant
code, inputs, environment, prior result, mandatory verification boundary or
observed failure changed; identify why existing evidence no longer suffices.
Use the smallest relevant focused check first. Do not invent tests for proven
unchanged behavior. Required safety, contract, harness, build and real-runtime
acceptance checks remain mandatory.

Do not loop through alternative thresholds, repeated reproductions, or new
research directions without new evidence. After two unsuccessful attempts at
the same hypothesis, stop that loop, record the narrowest known blocker and
the next specific missing evidence; escalate only when a distinct risk or
mandatory safety diagnosis justifies it. Elapsed time alone is not a stopping
condition. When progress stalls, reassess the evidence and stop the unproductive
loop, not the authorized task; take a distinct evidence-backed path if available.
Continue without requiring another owner prompt; pause only when the outcome is
proven or an actual blocking boundary leaves no authorized useful next action.
A previously authorized long-running scan/build/CI job with a clear purpose
may continue without repeated polling, redundant tests, or interrupting
unrelated processes. Do not claim completion for an unfinished step.

### 3.2.1a PROMPT BUDGET / NO TEST LOOPS — OWNER RULE 2026-09-23

Every ChatGPT-to-Codex/Claude Code prompt should be an outcome-oriented,
bounded end-to-end assignment (with detail appropriate to the task): state the desired outcome, actual delta, relevant
existing evidence, minimum necessary verification and genuine stopping boundary. Do not include redundant task recaps, broad research,
multiple optional investigations, full-suite requests, repeated tests of
unchanged behavior, or instructions to keep iterating until a vaguely defined
"perfect" result. Do not append a generic battery of checks to every prompt.

Apply §3.2.1: run each necessary focused check once after the relevant change;
rerun only a failing check after a targeted fix or a check invalidated by changed inputs. On a failed ordinary check, correct the proven
cause within scope and repeat only the invalidated check. For mandatory gate
failures, unknown material risk or unavailable evidence, use the applicable
STOP/HOLD/CONTINUE policy in `11-result-first.md`; preserve stricter harness
recovery limits and every approval boundary. Do not start another exploratory
branch without new evidence. Existing mandatory safety/contract/final gates
remain in force, but prefer consuming their recorded results rather than
duplicating them with additional ad hoc runs. A code task ends promptly after
its scoped deliverable and required proof; no agent-supervised real Scanner
pass or owner visual preview outside the full-pass-only policy.

Apply this rule to every delegated prompt. If more than minimum checks are
required for safety, state the concrete mandatory exception.

**Conceptual, outcome-bounded execution — OWNER RULE 2026-12-15.**
These principles apply to every BybitScanner chat, workstream and agent,
including independent work, delegated work and automated execution. MONOLITH
is the first observed case, not a scope restriction. Codex-specific budget
and delegation conditions below remain specific to authorized Codex tasks.
For substantial work, batch one coherent end-to-end engineering outcome,
not a sequence of isolated micro-fixes. Analyze the relevant product path
as a whole, reuse existing evidence, identify the first proven systemic
constraint, implement the minimum sufficient correction within authority,
and verify progression toward the actual product outcome. A short prompt
may authorize substantial work; neither duration nor quota consumption is
a deliverable.

**Breadth of thinking, narrowness of execution.** Before substantial
investigation, implementation or delegation, briefly compare plausible causes
across the whole product path by expected impact on the final outcome,
strength of evidence and cost to verify. Examine the single highest-value
hypothesis, directly or through an authorized executor; this limits execution
scope, not systemic reasoning. Do not turn the comparison
into a separate investigation or bureaucratic gate. Preserve agent autonomy
within the selected scope and budget. Evaluate the approach across subsequent
real assignments by verified outcome, elapsed work and resource cost;
one promising result does not establish methodological effectiveness.

Before substantial work or delegation, verify that decisive inputs are
accessible on the selected execution surface or make obtaining them part of
the bounded task. Do not require an exact historical input when a comparable
authorized alternative can answer the same decision.
For owner-requested Codex assignments only (see §7.0), set a task-specific
upper budget on active work and
remaining quota (when observable), and bound the number of new investigative
cases when relevant. For substantial assignments, default to at most 75
active minutes and 25% of remaining quota if observable; adjust to the task
or explicit owner direction. Stop earlier at the scoped result or a proven
blocker. If quota/time cannot be measured, use the bounded work scope and
report that limitation; never deliberately exhaust the five-hour quota.
For the current Robot resurrection assignment, at most three new real
episodes; that case count is not a universal requirement.

Do not pursue incidental infrastructure, diagnostics, documentation,
refactoring, research or optimization unless directly necessary to remove
the proven constraint on the assigned outcome. Do not patch speculation.
Return the proved cause, correction, minimal outcome evidence, changed
scope and one next necessary action, or the exact missing prerequisite.
Every workstream remains accountable for its assigned outcome, including
when any executor returns: consume its evidence and continue the same
critical path, not incidental findings. For a failed or negligible optimization, apply Result-first's
anti-drift test to the next decision: reassess the causal hypothesis and the
achievable impact on the full product boundary before choosing another local
optimization. Compare the remaining costs only on comparable measurements;
identify the decision-changing observation if the causal link is still unknown.
A local executor STOP does not prove an outcome blocker; exhaust authorized
safe alternatives without starting a new unrequested Codex assignment.
For P0 Robot resurrection this means actual autonomous protected PAPER entries, not merely RUNNING, passing tests or better telemetry;
simulation is engineering evidence only. Existing safety, ownership,
acceptance, merge and release authority remain unchanged. No new workflow,
mandatory test loop or report format is required.

Owner decisions: 2026-12-15, continuation of [#1077](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7735400144); scope explicitly extended to all project chats and agents.

### 3.2.2 Chat-independent task continuation

A workstream, not a particular chat or chat title, owns its active task. For
continuation, use the active workstream routing in
`DOCUMENTS/WORKSTREAM_COORDINATION.md`. Resolve the direction from the current
owner task and available conversation context; use the relevant workstream
checkpoint, not the newest unrelated entry in QUEST_STATE or #1077. If its checkpoint is missing or stale, use the direction-specific recovery
fallback in WORKSTREAM_COORDINATION, then verify changed or uncertain PR/issue/host
facts against their actual authority.
An ambiguous bare continuation in a new chat with no recoverable direction
requires only the direction name, never a manually reconstructed handoff.

Persist material task transitions in the existing owning issue/PR or task
record, with the goal, binding decisions, verified state/evidence, blocker if
any, next action and done criterion. QUEST_STATE is a compact quest projection
and BACKLOG owns priorities; link to the existing checkpoint rather than copy
its detail. The shared #1077 journal is only for material cross-workstream
coordination. Ordinary same-direction chat replacement needs no HANDOFF or
HANDOFF_ACCEPTED ceremony. Follow the existing safety, acceptance, dirty-work
and approval boundaries; no full Project Sync or ContextDump just for a new chat.

### 3.2.2a Lightweight continuation fast path

For a bare continuation such as `э` during the same active task, continue from
the retained task state. Do not rerun bootstrap, reread `AGENTS.md`,
`QUEST_STATE.md`, `BACKLOG.md`, the owning spec, PR/CI state, or rebuild the
plan solely because a new turn began. Refresh only when the owner asks, a
relevant repository/host fact materially changed, work resumed after a
meaningful interruption, retained state conflicts with authority, prior evidence
failed or expired, or the next action needs a fact that was never loaded. Read
only the smallest affected heading, diff, status or checkpoint.

Keep a six-field working capsule in active context: workstream, observable
outcome, authority boundary, proven checkpoint, next dependency, and done
criterion. This is transient working state, not a new repository document,
dashboard or reporting form. Reconstruct it from targeted authoritative
sections only when it is missing or stale.

Do not write a journal entry for reads, plans, tool calls, unchanged status,
ordinary focused tests, or intermediate microsteps. Update `QUEST_STATE.md`,
`BACKLOG.md`, #1077, or an owning issue/PR only for a material transition that
changes the active goal/queue, authority, verified outcome, blocker, or next
external boundary. Existing commit, PR, CI or runtime receipts are evidence;
link to them instead of copying their detail. If nothing material changed,
write no progress report.

---

