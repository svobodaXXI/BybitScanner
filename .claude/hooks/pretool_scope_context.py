"""PreToolUse hook (Edit|Write|NotebookEdit): path-scoped routing hint.

Reuses the task-context scope classifier and scoped authority routes, adapted to a
single touched path per tool call instead of a task-scoped path list. Advisory only:
never sets permissionDecision, so it can never block or auto-approve a tool call --
it only annotates. Must never throw or exit non-zero; a failure here degrades to
silence, not a blocked edit.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _relative_path(root: Path, raw: str) -> str:
    candidate = Path(raw)
    try:
        absolute = candidate if candidate.is_absolute() else (root / candidate)
        return absolute.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return candidate.as_posix()


def _touched_path(tool_input: dict) -> str | None:
    for key in ("file_path", "notebook_path"):
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def build_context(payload: dict) -> str | None:
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    raw_path = _touched_path(tool_input)
    if not raw_path:
        return None
    root = _repo_root()
    relative = _relative_path(root, raw_path)
    sys.path.insert(0, str(root))
    from tools.dev.task_context import _scope_authority_refs, _scope_kind

    kind = _scope_kind([relative])
    refs = _scope_authority_refs(kind)
    ref_text = ", ".join(refs) if refs else "AGENTS.md routing (no extra scoped authority)"
    return f"[scope] {relative} -> {kind}; authority: {ref_text}"


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except (OSError, json.JSONDecodeError):
        payload = {}
    try:
        context = build_context(payload) if isinstance(payload, dict) else None
    except Exception:  # noqa: BLE001 - advisory hint must never block an edit
        context = None
    if context:
        print(json.dumps({
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "additionalContext": context,
            }
        }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
