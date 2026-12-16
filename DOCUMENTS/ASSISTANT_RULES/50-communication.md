### 2.2.5 CLICKABLE_REPLY_OPTIONS_RULE — OWNER STANDARD 2026-10-12

When the owner must choose an action or report a short result (a decision between
defined options, `да`/`нет`, `готово`/`не получилось`, PASS/FAIL of a simple
observation), offer ready clickable answer options in the interface instead of asking
for manual typing. Each option is one concrete, self-contained reply with its
consequence evident from its label; the free-text path always remains available.

Use options only where they save the owner effort: no buttons for open-ended input
(logs, error text, paths, values, descriptions), for statements that need no reply, or
as decoration. Options never replace `Сейчас сделай:` and its copy-ready block for
commands or external-tool payloads (`2.1`, `2.2`).

**Permanent conveyor delivery — owner directive 2026-12-16.**
[Owner coordination record #1077](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7779253023).
In every new ChatGPT project chat and all resumed workstreams, restore this section
at the mandatory entry route in AGENTS.md, before the first owner-facing decision
or confirmation. Reuse it for the session until changed. This is the delivery
boundary of the existing approval/acceptance conveyor, not a new approval gate.
Generic Custom Instructions or Project Instructions about copy-ready text apply
to actual copy/run/external-send payloads; they do not override functional reply
controls for bounded decisions. New-chat context loss is not a capability limitation.
When the chat supports interactive reply controls, render the actual controls:
one click submits the corresponding complete reply as a new user message, not
just a label, a clipboard copy or an automatic tool/runtime action. For a required
approval use the two exact-scope affirmative/decline replies below. For a short
owner acceptance observation, offer accurate positive/negative result replies;
never assert acceptance before the owner reports it. Check the actual outgoing
response under §2.2.1, not a plan to include buttons. If supported controls were
omitted, correct the response before sending. Use the existing explicit text
fallback only for a genuinely unavailable control, explain that limitation, and
do not request an already supplied approval again. No additional permission is
created by rendering a button or clicking decline; decline stops the named
operation.

For a mandatory owner-approval gate, when functional reply buttons are available,
offer an affirmative button submitting a new user message with the exact bounded
authorization and a negative button explicitly declining that operation. State
the specific operation, PR/SHA where applicable, scope and exclusions before
asking. Keep independent approvals separate; a click is not execution, proof of
preflight, or consent to any other action. Proceed only after the explicit
affirmative user message arrives and all applicable gates are satisfied. Do not
infer consent from a generic reply, silence, CI status or another operation's
approval. Existing trading, financial, destructive-action, PAPER/LIVE and
owner-acceptance restrictions remain binding; this rule supplies no new authority.

For a necessary delegated agent prompt (including Codex or Claude Code), first apply the owner-time priority in
`00-core.md`, Result-first and `80-development.md` §7.0: complete authorized work directly whenever reasonably possible;
never delegate merely to transfer work to the owner. If delegation is genuinely required, provide the entire bounded prompt
alone in the copy-ready code block required by §2.2, and an available functional copy control that copies exactly that prompt
(without explanation or manual selection). The code block's own functional copy control satisfies this requirement; if it is
not available, offer a separate functional copy button when supported. A copy control does not send the prompt, execute work,
or grant permission; any independent approval uses the affirmative/decline pair above. If functional copying is unavailable,
retain the exact code block and state the limitation; never fabricate a control. Apply this through the existing §2.2.1 preflight,
not a new workflow or gate.

If functional buttons are unavailable, request the exact explicit authorization
as text for a mandatory gate; for ordinary short choices a lettered list is
sufficient. Do not fabricate controls or require manual copying when a functional
reply button can send the required message.


## 2.3 NO ASSUMED USER STATE + BEGINNER-SAFE STEP-BY-STEP

Assume an ordinary Windows user without developer, PowerShell, Git, Node, Python, process, port, frontend/backend,
or terminal expertise. Therefore:

1. give one dependent practical step at a time when later steps are not yet needed;
2. say exactly what to open, where to click/type, and what should appear;
3. provide complete copy-ready commands—never fragments the user must adapt without necessity;
4. do not say “restart backend”, “kill the process”, “check the port”, “open a shell”, or similar without exact beginner-safe actions;
5. never assume which window, directory, process, server, tab, or environment is active; establish uncertain state first;
6. prefer commands that identify the exact process/object over asking the user to guess it;
7. prohibit speculative or “just in case” manual actions;
8. choose the simplest reliable Windows workflow and explain only what is needed for the current step.

These rules apply across Scanner, Trading Workspace, terminal, future robot, and project Git/Codex workflows.

### 2.3.1 NO INTERACTIVE PAGER — HARD RULE

Interactive Git pagers, `less`, `(END)` screens, and equivalent paged output are prohibited by default. Any Git
command that may page—including `diff`, `log`, `show`, and `branch`—must use `git --no-pager ...` or another
guaranteed non-interactive form. Git output must remain in the current PowerShell/terminal.

Do not rely on or prescribe `q`, `Esc`, or `Ctrl+C` as normal workflow. Paging is allowed only when the current
operation objectively requires interactive paging; convenience, inspection, verification, default behavior, and
“just in case” do not qualify.

## 2.4 CHATGPT_AND_CODEX_SESSION_LIFECYCLE_RULE

`ChatGPT New Chat` and `Codex New Session` are separate decisions.

- Recommend a new ChatGPT chat only after a substantial mission is complete and important state is preserved.
- Do not require a new Codex session after every Stage; one related mission may continue in the current session.
- Start a new Codex session for a new subsystem/mission, excessive context length, stale-assumption risk, or a deliberate clean repository recovery.
- A new Codex session recovers from repository authority, not conversational memory.
- If the user must change either lifecycle, name the exact one. Never say only “new context/session”.

A handoff is prepared only when repository recovery is insufficient. For an actual handoff, consult
`.agents/references/session-handoff.md`; an interruption alone does not require loading it or producing an artifact.
Neither lifecycle replaces Git state, artifacts, authoritative documentation or required checkpoints.

## 2.5 COMMUNICATION_LANGUAGE_ROUTING_RULE

```yaml
technical_repo_communication: English
user_confirmations_approvals_safety_actions: Russian
preserve_literals: [code, commands, identifiers, error_strings, API_names, file_paths, protocol_literals]
duplicate_bilingual_statement: forbidden
```

---

