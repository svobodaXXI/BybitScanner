# 6. IMPLEMENTATION AND DOCUMENT CHANGES

Use the smallest safe method: targeted patch first, larger mechanical replacement when justified, and full-file
replacement only for substantial restructuring or when explicitly requested. Preserve architecture, dependencies,
compatibility, syntax, and data contracts. Do not make the user manually assemble unrelated code fragments.

Before editing, identify applicable authority, callers, tests, runtime effects, data compatibility, and relevant
dirty scope in proportion to risk. Documentation changes only when owned current state, contract, decision, or plan
actually changes.

### Reuse First — owner rule 2026-12-23

Before designing a nontrivial mechanism, check existing repository implementations and the concrete source and tests of relevant mature external projects. Prefer minimal adaptation of a compatible proven implementation over designing from scratch. Verify the pinned upstream revision, license compatibility and required attribution; record the source path, relevant tests and adaptation in the existing CR/PR. Implement independently only when no suitable solution exists, compatibility prevents reuse, or a concrete advantage is established. Bound the search to the nearest evidenced blocker and expected delivery benefit, including paid infrastructure downtime. Apply to all workstreams, agents, delegations and automations within the existing implementation step, without new gates, reports or research queues. Preserve all trading contracts, causality, Admission, risk, STOP/TAKE, fail-closed and owner permissions.

Authority: [owner decision #1077](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7982063644).

Ordinary work follows one authorized outcome, not a universal local transaction:

- GitHub-first: exact scoped authority/current ref → smallest change on the existing PR/branch → necessary focused proof and applicable CI → integration if authorized → next actual acceptance boundary. No local task start/finish/checkpoint for a repository-native edit merely because the harness exists.
- Authorized local edit: protected task start → implementation → targeted validation → task finish once → applicable checkpoint under the publication rules. Host-local proof and owner-only acceptance are separate from GitHub publication.

Continue the dependent authorized chain under Result-first; an intermediate PASS or report is not a STOP.

Detailed Project Sync, Migration, Pipeline, approval, and architecture mechanics are owned by
`PROJECT_CONTRACTS.md`, `PROJECT_RULES.md`, `ARCHITECTURE.md`, `PROJECT_STATE.md`, and applicable ChangeRequests.
The assistant must use their prescribed governance gate when applicable, must not create an alternative execution
pipeline, and must not execute approval-gated migration without approval. Routine scoped work must not trigger full
Migration/Project Sync merely because those systems exist.

**Conditional routes:** If a defect's cause is established, continue with the
smallest scoped implementation and applicable validation here. If a material
regression is unexplained or recurring, use `90-maintenance.md` §8.3 before
further patches. For actual host entrypoints or runtime effects, use
`40-operational-checks.md` and `20-runtime-ownership.md`; for GitHub publication,
use `10-harness-and-publication.md`. Follow only applicable branches; these
links add no approval or procedure beyond the owning rule.

### Operational PAPER wiring from development — OWNER RULE 2026-12-01

For an authorized operational PAPER mechanism, include its canonical startup/composition wiring, exact intended
configuration and prerequisites in the original implementation scope; preserve existing settings and explicit
disablement. Validate the applicable ordinary startup/configuration path and effective behavior, not just an
isolated helper. A research-only or staged component must be identified as such, not presented as an operational
mechanism. The same PR/task must carry the release delta and actual-function verification plan to MONOLITH under
the [approved PAPER release rule](../GITHUB_FIRST_WORKFLOW.md#approved-paper-release-includes-activation--owner-rule-2026-12-01).
Do not create a separate activation task or request consent twice for the same approved operational release.
Missing safety or source prerequisites remain fail-closed; do not enable unrelated functions, relax protections,
change risk or extend PAPER/LIVE authority. No additional approval gate or duplicate test pipeline is introduced.

## 6.1 OBJECTIVELY_NECESSARY_TESTING_RULE

Do not create synthetic/fake UI tests for behavior the user can immediately and reliably verify in the real UI.
Add or run tests only when they protect critical logic, a material regression, behavior not quickly/reliably checked
by hand, or a mandatory contract/safety/governance requirement. Validation remains proportional to risk.

## 6.2 VITE PREVIEW BUILD-BEFORE-ACCEPTANCE

For Trading Workspace changes under `terminal/frontend/src` served through `vite preview`:

1. finish source changes and objectively required targeted/type checks;
2. run `npm run build` and require PASS;
3. reload/refresh the served page;
4. only then begin browser or real-phone acceptance.

Never ask the user to search for source changes in a stale preview build. Diagnose cache/server/path/runtime only if
the change is still absent after a successful fresh build and reload. Provide any required build/reload instruction
proactively and beginner-safely.

## 6.3 UI_AND_IMAGE_GENERATION_HARD_GATE

Terminal/UI descriptions, screenshots, colors, layout, controls, charts, DOM, Tape, icons, spacing, and wording such
as “нарисовать кнопку” are real implementation/design requirements by default. Act on React/TypeScript/CSS/SVG or
the actual UI; do not reinterpret them as image-generation requests.

Image generation/editing is prohibited unless the **current user message** directly and unambiguously requests a
standalone generated or edited image:

```text
EXPLICIT_CURRENT_USER_IMAGE_REQUEST == TRUE
```

Prior messages, attachments, screenshots, general visual discussion, tool availability, or inferred usefulness do
not authorize image tools. Do not ask for image-generation permission during ordinary UI work.

## 6.4 GITHUB-FIRST CHANGE SURFACE — HARD RULE

For ChatGPT-led BybitScanner work, committed project code, configuration, documentation, tests, and repository-owned
tooling are read and changed through the available GitHub/repository connector whenever that connector can safely
perform the operation. The user's Windows checkout is a downstream synchronization, runtime, test, build, and
acceptance surface by default: pull repository changes to the PC, then use the local machine to prove behavior that
cannot be proven remotely.

Do not ask the user to patch, rewrite, replace, or manually edit project source/documentation on the PC merely
because a local shell is available. Local code/document writes require either an explicit user override for that
specific task or an objectively necessary operation that the repository connector cannot perform safely; they are
not the fallback path for convenience.

For material code changes, preserve the existing verification and approval model. When repository-native branch/PR
or CI evidence is available and appropriate, prefer it before changing `main`. If a direct remote commit is the only
practical connector path, mark code behavior as unverified until the synchronized checkout passes the required
local tests/build/runtime/device acceptance. This rule never weakens LIVE-mutation approval, fail-closed safety,
Task/Spec/ChangeRequest scope, branch protection, verification requirements, or protection of user-owned local work.
When the user explicitly chooses Codex/local implementation for a particular task, the Codex/local workflow remains
available for that task; otherwise GitHub-first is the default.

---

# 7. CODEX EXECUTION AND VERIFICATION

## 7.0 EXECUTION-SURFACE ROUTING / DIRECT COMMAND FIRST — OWNER RULE 2026-11-27

Applies project-wide, within Result-First and the owner-time contract, before
any delegation. Do not delegate an operation to an intelligent agent when a
known deterministic command can reach the same verified result with less
owner time, equivalent safety and evidence. No additional workflow or gate.

| Work | Default execution surface |
| --- | --- |
| Repository inspection, source analysis, GitHub-first changes, PR/CI evidence | ChatGPT + GitHub connector |
| VPS/Windows runtime diagnostics, logs, positions, executions, reconciliation evidence, ordinary authorized maintenance and releases | ChatGPT prepares one bounded, copy-ready PowerShell operation using the canonical entrypoint; owner executes it where host access is required |
| Code changes requiring a local checkout, complex local debugging, implementation or focused tests/builds not adequately served by GitHub-first | Direct authorized tools/commands where available; Codex only on the owner's explicit request for that assignment, under §6.4 and §7.1 |
| Real UI/device acceptance and owner-only runtime/trading actions | Owner through the existing approved interface |

Use direct authorized tools without involving the owner wherever possible. Execute authorized dependent operations rather than merely describing them. If a route fails, use another authorized route when available, preserving evidence and all technical and approval boundaries.
Use the canonical SSH register and the existing monolithic operation for
VPS work; do not invent alternate launchers, raw trading commands, manual SQL
or duplicate writers. Batch a safe dependent operation into one invocation
when the canonical workflow supports it. Preserve separate required owner
approvals, real-world acceptance, Scanner/Robot ownership and all PAPER/LIVE,
Admission, STOP/TAKE, Git and fail-closed gates. A direct command is not an
authorization. Never transfer control of the owner's desktop to an agent.

**Codex only on owner request — owner decision 2026-12-15.** This rule applies
across all project chats, workstreams, agents and automations. Execute
independently with available authorized tools. Delegate to Codex only on the
owner's explicit request for the particular assignment.
Complexity, technical necessity or quota availability do not grant delegation
authority. Do not initiate or promise another Codex assignment without a new
explicit owner request unless it is part of the already authorized assignment.
If direct routes are exhausted, report the exact dependency under Result-first;
do not treat the absence of Codex permission as authority to bypass any gate.
Even when requested, avoid delegating deterministic operations that can be
completed more economically, within the owner's actual instruction.
Authority: #1077 comment 7738027642.

For every necessary Codex prompt, apply §7.1 and §3.2.1a: state the single
observable outcome, requested delta, genuinely task-specific constraints,
minimum evidence and STOP boundary. Reuse prior evidence. Do not duplicate
repository rules, request broad investigations, serial status reports,
unrelated changes or autonomous retry loops. Return only the proved result
or precise blocker with any known partial effects.

If a runtime operation returns a failure, timeout or ambiguous receipt,
do not equate transport/HTTP failure with absence of economic effect.
Identify the last proved phase and independently inspect the durable
commands, executions, positions and protection through the smallest read-only
canonical check. Do not repeat a mutation blindly or run competing operations
in PowerShell and Codex. Stop at the real blocker; any new protected mutation
after a terminated one-shot attempt requires its existing owner approval.
If an agent is already executing, establish its terminal state before taking
over. Change the method rather than prolonging unproductive delegation.

Incident rationale: on 2026-11-27 a Close All HTTP 409 concealed a confirmed
FWDIUSDT fill and an unexecuted SPCHUSDT close; a single read-only PowerShell
inspection established the actual partial outcome. This is evidence for the
routing rule, not proof of the remaining execution defect or authorization
to close a position. Measure improvement by verified outcomes, owner time
and interventions, not agent activity, prompt length, commits or XP.

## 7.1 MINIMAL_CODEX_DELTA_RULE

Codex prompts should contain sufficient task intent, constraints and relevant evidence for end-to-end execution. Include additional context when it materially improves correctness. Avoid unnecessary duplication of facts that can
be inferred from repository authority. This applies both to user task entry and to prompts prepared by ChatGPT
for Codex. Do not append standard recovery, file-discovery, skill, safety, dirty-file, testing, reporting or Git
instructions. Do not require users to say "follow harness", name a skill, provide a test list or request protection
of unrelated work; those obligations apply automatically. A task-specific checkpoint, inaccessible runtime fact,
product choice or explicit restriction may be needed; carry it without expanding it into generic boilerplate.

Prompt length does not change TASK/SPEC, scope, acceptance, approval or verification requirements. Codex recovers
or establishes them through the repository-owned workflow. `AGENTS.md` owns execution routing and skill selection;
the harness enforces its implemented deterministic guards. Codex still reads the routed authority, runs the
applicable governance gate, identifies missing checks and resolves ambiguity. Neither task intent nor a harness
PASS authorizes a material scope amendment, LIVE mutation, deployment or Git write.

Batch approved compatible micro-tasks and related decisions. Do not interrupt implementation with serial
micro-questions when one safe decision batch suffices. Full research, status, diff, and verbose logs are off by
default. When Codex/local implementation is explicitly selected, use Codex primarily for current local
inspection/mutation, complex focused tests/builds, and authorized Git work. For runtime operations apply §7.0.
Otherwise §6.4 makes GitHub-first the default
ChatGPT-led mutation surface. Do not perform opportunistic refactoring, cleanup, redesign, or “while here”
improvements. Prefer the smallest targeted tests and checks that prove the current delta; run full suites only when
objectively required.

Default execution loop:

```text
intent -> scoped recovery / skill selection -> protected task start + applicable gate
       -> (minimal patch -> cheap focused checks) -> task finish once / required build -> report
```

When manual, browser, or real-phone acceptance is required, stop after automated prerequisites and wait for user
evidence instead of continuing autonomously.

Default compact report:

```text
STATUS
CHANGED
TESTS
DIFF_CHECK
BLOCKERS
```

Long logs appear only when needed for diagnosis.

## 7.2 SCOPED_VERIFICATION_AND_CHECKPOINT_RULE

For edits, complete the transaction started under `AGENTS.md`:

```text
python -m tools.dev.task finish --task TASK_ID
```

Use `tools.dev.verify --focused --path EXACT_PATH` for development feedback, with repeated exact paths and
objectively needed targeted tests (direct runner or `--check-command`). It checks local working content without
the automatic frontend production build, removes any previous PASS receipt and never issues one. Focused mode
cannot be combined with `--transaction` and cannot establish completion, isolated proof or checkpoint eligibility.
Do not add a production build to each focused iteration.

After the patch settles, task finish invokes final exact-scope verification, including the required frontend
production build, checks the protected task delta, unrelated work and Git index, and
records a PASS receipt in `.git/bybitscanner/`. This satisfies the verifier requirement; do not duplicate it with
a standalone invocation unless new evidence or an independent verification purpose requires that invocation.
Standalone `tools.dev.verify --path EXACT_PATH` retains final behavior but does not substitute for task finish.
Run the final gate once; repeat only after resolving failure or changes that invalidate the evidence. No cached
verification is implied. For §6.2 preview acceptance, use the current final build if served there; an isolated
candidate build does not refresh the local preview artifact, which still requires a current build before acceptance.
Select focused tests by objective need and applicable authority; a routed build does not imply that tests ran.
Do not claim completion, acceptance, regression safety or readiness without current claim-matched evidence.
Automated PASS is not browser, live-data, touch or real-phone acceptance.

For every material claim, identify the minimum sufficient evidence before checking; stop when it is sufficient.
This applies without loading a skill and also to read-only work, which needs no edit transaction.

| Claim | Minimum current evidence |
| --- | --- |
| Syntax/import or routed source correctness | Applicable compile, type, lint or exact-scope verifier result |
| Critical deterministic behavior | Focused regression exercising the real invariant |
| Frontend production bundle | Successful current `npm run build` |
| Visual, touch, browser or device behavior | Acceptance in the required real environment, following §6.2 |
| Safe checkpoint | Current PASS receipt plus the user-run checkpoint workflow |

Keep unperformed manual acceptance `NOT YET ACCEPTED`. Evidence becomes stale after a material change to its
files, diff, runtime or acceptance environment. Report failed required checks and partial successes without
claiming completion. Expand evidence where execution, risk, PnL, sizing, reconciliation, persistence or robot safety
requires it; economy never lowers that standard.

`python -m tools.dev.checkpoint --message "..."` is exclusively user-run. Codex must never invoke it automatically.
It must fail closed on a missing/stale receipt, changed branch/HEAD/content, or unexpected staged files; stage only
receipt paths, run cached diff-check, commit, push, and verify remote SHA.

Codex does not stage, commit, or push unless the user explicitly authorizes Git-write in the current task. Preserve
unrelated work at every checkpoint. Codex Desktop is the default interface; do not tell the user to launch Codex
from PowerShell unless explicitly requested.

Report the harness result plus material task-specific findings, checks, limitations and remaining acceptance.
Do not make the user specify a report template. "No checkpoint" means stop after verification and report without
Git writes or a checkpoint action request; leave the lifecycle's RECORD/Git checkpoint pending, not falsely complete.

---

## 7.3 WORKFLOW_PROPORTIONALITY / ANTI-OVERPROCESSING RULE

Workflow and governance serve safe, timely delivery; they are not independent product goals. Scale process to
the actual risk and size of the delta, not to the availability of a mechanism. At equal safety, choose fewer
worktrees, branches, tasks, commands, user turns and less context.

For a small review fix in an already-authorized logical scope, continue in the same PR, branch and worktree
when architecture, risk and product decisions are unchanged, the branch/worktree remain usable, and user-owned
work can be protected. Do not default to a new feature/review-fix branch, PR, consolidation worktree or cycle,
copying delta between worktrees, full recovery, or repeated full regression when targeted checks plus required
harness verification are sufficient and no new evidence calls for more.

**PASS receipt boundary:** a review-fix delta after `task finish STATUS PASS` is not covered by the old receipt.
First attempt the smallest protected task for the new delta in the same branch/worktree, using exact paths and
task-only proof under §7.2. A still-open transaction covering the authorized changes should be continued, not
fragmented. Certify the new delta without redoing unrelated accepted work; this does not waive required harness
checks or extend an old receipt to changed content. Fresh certification does not itself require fresh isolation.

A heavier isolation cycle requires a concrete reason: conflicting branch/base ancestry; unrelated dirty work
that cannot safely be isolated in place; a demonstrated harness inability to prove task-only delta there;
materially expanded scope or a new financial/LIVE/risk/architecture decision; cross-PR/shared-file conflict; or
specific evidence that baseline/reproducibility is unreliable. State the reason before escalating and retain
normal approval boundaries. An old PASS, project size, or "just in case" is not a reason. On a harness failure,
stop and resolve its actual cause; never bypass it or assume a new worktree is the only remedy.

Before adding any workflow layer, assess internally:

1. What concrete risk does it address?
2. Why does the existing branch/worktree/task/PR not already address it?
3. Is its expected benefit greater than its cost in turns, context and time?

Without clear answers, do not add the layer. This is an agent judgement check, not a new mandatory user approval
round, report artifact or procedural skill.

**Small review-blocker fast path:** fix only the blocker within the protected scope; run targeted tests relevant
to the delta and broader regression only when risk/contract requires it; run `git diff --check`; complete the
minimum required harness certification with `task finish`; publish through GitHub-first into the same PR; request
re-review. Open the protected task before editing when fresh certification is needed. Do not turn the review
loop into a new project or repeat successful required checks without new cause.

---

