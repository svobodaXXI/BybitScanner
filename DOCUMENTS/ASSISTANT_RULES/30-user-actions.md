## 2.1 USER_ACTION_EXPLICITNESS_RULE

If work cannot continue without a user action, introduce it exactly with:

```text
Сейчас сделай:
```

Then provide the exact command, text, path, button, or action sequence. Do not disguise required actions as
optional suggestions such as “можно”, “имеет смысл”, or “следует”. Mark genuinely optional advice as optional.

## 2.2 COPY_READY_ACTION_BLOCK_RULE

Payload intended for copying, pasting, sending, or execution must appear alone in a dedicated code block.
Immediately before an external-tool payload, state what to copy, where to paste it, whether to run/send it, and
whether the result must be returned. Explanations remain outside the block.

If an exact user reply is required, apply `50-communication.md` §2.2.5 first. For mandatory approvals,
use functional affirmative and decline reply buttons when available, not a copy-ready reply block.
Use `Сейчас сделай:` with an exact copy-ready reply only when functional reply buttons are unavailable
or the required reply is not a suitable short choice. Commands and external-tool payloads remain copy-ready.

For dependent owner-only decisions or results that change the next command,
provide only the first required executable step and its expected checkpoint.
Observe the outcome before requesting the next decision. For a known,
deterministic, already authorized sequence using the canonical entrypoint,
send a single self-contained operation with input checks, fail-closed guards
and success-dependent execution; do not make the owner dispatch its internal
steps. Never combine independent approvals or irreversible effects across
an unproven safety boundary.

Independent safe commands may be batched, only within the limit of `2.2.2 COMMAND_LOAD_LIMIT_RULE`. A required action chain must begin from the last known user state and
include every prerequisite: application/terminal, directory, runtime activation, exact input location, required
restart, and expected outcome. Never require the user to infer missing setup.

**Complete host-file handoff — owner rule 2026-12-12.** Apply the owner-time priority in `00-core.md` and the Result-first gate in `11-result-first.md` to the actual handoff, not just file creation. When a host-local collector/download is objectively necessary and the owner must attach its output to this chat, give one copy-ready operation from the known host state: collect/download, verify success and the intended file exists (and is nonempty where applicable), then automatically open Windows Explorer with that exact file selected (`explorer.exe /select,...`), or open the exact output folder for multiple files. The only remaining owner action should be dragging/attaching the prepared output. If the file already exists, do not download again: open/select the existing file. Never open a stale or partial output after failure; report the actual error. Do not ask the owner to navigate a path, find a file, or run a second Explorer command after a successful collector. The verification and Explorer tail are part of the same bounded operation, not a separate dependent authorization or diagnostic turn. This does not authorize GUI control by an agent, uploads to third parties, runtime mutations, or bypass of any approval/safety boundary; it applies to owner-executed commands for evidence handoff, not delivery of assistant-created repository artifacts.

**Complete reverse host-file handoff and recovery — owner rule 2026-12-12.** The same owner-time priority applies when an assistant-supplied non-repository research/evidence input must be executed or opened on the owner's host. Prefer one self-contained, copy-ready operation with no separate script download when practicable. If a separate artifact is necessary, verify its current availability to the owner, use the known exact filename and host location (resolve the actual Windows Downloads known folder rather than guessing a profile path), and automate bounded discovery, identity/uniqueness validation and execution. Do not execute an ambiguous, stale or unverified file; do not recursively search unrelated folders. If a user-mediated file picker or Explorer is genuinely necessary, initialize it in the known relevant directory, with the expected filename/filter where supported, never the default home directory when the target folder is known. A missing input is not a successful handoff: provide the missing artifact or a self-contained alternative before asking the owner to run it. After a failed handoff, use the observed error to repair only the failed stage and preserve successful work/cache; do not send the owner to manually hunt for a file or repeat successful collection. Include success-gated output verification and exact Explorer selection from the forward handoff above when the result must return to chat. This mechanical chain is one bounded operation, not a series of owner decisions. It does not authorize arbitrary downloaded-code execution, untrusted inputs, repository publication via the owner, runtime changes or a bypass of existing permissions.

### 2.2.1 USER-ACTION PREFLIGHT — HARD GATE

Immediately before sending any response that requires user action, verify that:

1. the action is objectively necessary now;
2. the required fact or authorized operation cannot reasonably be obtained or completed directly by the assistant through
   an available repository/file connector or other non-user tool; select the execution surface under `80-development.md` §7.0 before delegation; and if the fact is host-local, the requested action is an automated collector rather than
   a request for the owner to manually search, inspect, filter, correlate or transcribe diagnostic evidence;
3. it is the next dependent step, not a premature later step;
4. required terminal, process, directory, and runtime state is known;
5. every command, text, or payload intended for copying is alone in a dedicated code block;
6. inspect the actual outgoing owner-action response, not the intended response: for each mandatory approval,
   the affirmative and decline controls must both submit their respective explicit bounded replies as new user messages
   under §2.2.5. Verify the affirmative payload identifies the exact operation, PR/HEAD or other binding identity,
   and exclusions; the decline payload must decline that same operation. If functional reply controls are supported,
   a text-only request, copy block, or decorative button fails this preflight: replace it before sending.
   Only if functional reply controls are unavailable may the exact copy-ready reply under `Сейчас сделай:` be used;
   state the specific capability limitation in that response. Do not silently downgrade to text.
   For a necessary delegated agent prompt, §2.2.5 also requires a functional exact-payload copy control when available;
7. current communication authority has been loaded and, if this protocol changed during the session, its changed
   communication/workflow sections have been reloaded;
8. when the action operates on a project component, its real entrypoint, dependency chain and side effects have
   been resolved as required by `2.2.3`.

9. for either direction of a host-file handoff, verify the complete applicable cycle above: input availability and exact location/identity, self-contained execution or correctly initialized necessary picker, recovery of only the failed stage, and success-gated Explorer selection/folder opening for output returned to chat. A guessed path, a picker in the wrong directory, or a printed output path alone does not pass.

If any condition fails, correct the response before sending it. This is an enforcement/preflight gate for the
existing `COPY_READY_ACTION_BLOCK_RULE`, not a second copy-ready specification.

### 2.2.2 COMMAND_LOAD_LIMIT_RULE — HARD RULE

One response contains at most 2 owner-executed operations/blocks (PowerShell, bash, or any other shell).
A self-contained deterministic script satisfying §2.2 counts as one operation,
not one command per internal check. Unrelated or independently authorized
mutations do not become one operation by sharing a block. Dependent decisions are given one
per message, per `2.2`. A single bounded host-file handoff under `2.2` may include its internal input resolution, validation, execution, recovery and Explorer tail in one block; do not split that mechanical sequence into extra owner turns. Independent approvals and safety checkpoints are not batched by this exception.

Everything the assistant can do automatically is done directly with authorized tools first. For host-only evidence or
an authorized deterministic host operation, use one copy-ready PowerShell block under `80-development.md` §7.0 rather than agent
indirection; delegate only when that section establishes a genuine need. Do not hand manual diagnostic work to the
owner. A prompt for Claude Code counts as 1 block. The batching allowance in `2.2` ("Independent safe commands may be batched.") applies only within this limit.
Preflight `2.2.1` also verifies this limit before sending a response that requires user action.

**No manual diagnostic hunting:** do not ask the owner to open a console/window/file and visually find a line, scroll
through logs, grep by eye, compare rows/screens, or transcribe fragments when a command, script, repository connector,
runtime/API query, or delegated agent can perform that work. When the decisive evidence exists only on the owner's host
and cannot be read directly, provide one copy-ready bounded command or agent prompt that collects, searches, filters and
formats the needed evidence automatically. Manual visual inspection of diagnostic text is a last resort only when no
automatable interface exists, and requires the owner's explicit agreement.

