from __future__ import annotations

import runpy
import tempfile
import unittest
from pathlib import Path

from tools.dev.task_context import (
    _authority_refs, _current_backlog_priority, _derived_context_boundary,
    _scope_authority_refs, _scope_kind, build_task_context,
)
from tools.dev.assistant_protocol import PACKAGES, PACKAGE_DIR, PROJECTION, assemble
from tools.dev.workflow import CommandResult
from tools.project_sync.governance.context_budget import measure_reference


class TaskContextRoutingTests(unittest.TestCase):
    def test_protocol_projection_matches_canonical_packages(self):
        root = Path(__file__).resolve().parents[1]
        self.assertEqual((root / PROJECTION).read_text(encoding="utf-8"), assemble(root))

    def test_librarian_routes_to_all_active_protocol_packages(self):
        root = Path(__file__).resolve().parents[1]
        agents = (root / "AGENTS.md").read_text(encoding="utf-8")
        for name in PACKAGES:
            if name != "99-revision.md":
                self.assertIn((PACKAGE_DIR / name).as_posix(), agents)
        self.assertIn("DOCUMENTS/WINDOWS_PC_VPS_ACCESS_RECOVERY_20261108.md", agents)
        self.assertIn("DOCUMENTS/ASSISTANT_RULES/60-context.md#3.1 AUTO_SESSION_BOOTSTRAP_RULE", _authority_refs("developer_workflow"))

    def test_common_authority_anchors_resolve(self):
        root = Path(__file__).resolve().parents[1]
        common = _authority_refs("developer_workflow")[:8]
        self.assertIn("AGENTS.md#Codex — task-scoped economy route", common)
        self.assertIn("DOCUMENTS/ASSISTANT_RULES/00-core.md#1. ROLE AND AUTHORITY", common)
        self.assertIn("DOCUMENTS/ASSISTANT_RULES/11-result-first.md#RESULT-FIRST NEXT-ACTION GATE — OWNER RULE 2026-10-17", common)

        for reference in common:
            with self.subTest(reference=reference):
                measure_reference(root, reference)

    def test_slim_agent_index_preserves_derived_context_boundary(self):
        root = Path(__file__).resolve().parents[1]
        agents = (root / "AGENTS.md").read_text(encoding="utf-8")
        self.assertTrue(_derived_context_boundary(agents))
        self.assertFalse(_derived_context_boundary("# Inert instructions\n"))
        self.assertTrue(_derived_context_boundary(
            "Generated ContextDumps are derived context"
        ))

    def test_backlog_priority_is_first_p0_not_stale_following_section(self):
        priority = _current_backlog_priority(
            "## P0 CURRENT — Robot\ntext\n## P0 HISTORICAL — old\n"
        )
        self.assertEqual("DOCUMENTS/BACKLOG.md", priority["source"])
        self.assertEqual("P0 CURRENT — Robot", priority["heading"])
        self.assertEqual("UNRESOLVED", _current_backlog_priority("## P1 Later\n")["heading"])

    def test_now_priority_precedes_older_p0_and_historical_headings(self):
        priority = _current_backlog_priority(
            "## NOW — 2026-12-08 — OWNER P0 CRITICAL\n"
            "## P0 Earlier\n## NOW — 2026-09-29 — historical\n"
        )
        self.assertEqual("NOW — 2026-12-08 — OWNER P0 CRITICAL", priority["heading"])
        self.assertEqual("P0 Earlier", _current_backlog_priority(
            "## P0 Earlier\n## NOW — historical\n"
        )["heading"])
        self.assertEqual("UNRESOLVED", _current_backlog_priority(
            "## HISTORICAL OWNER P0\n"
        )["heading"])

    def test_actual_backlog_priority_matches_top_current_heading(self):
        root = Path(__file__).resolve().parents[1]
        backlog = (root / "DOCUMENTS/BACKLOG.md").read_text(encoding="utf-8")
        first = next(line[3:] for line in backlog.splitlines()
                     if line.startswith("## NOW ") or line.startswith("## P0 "))
        self.assertEqual(first, _current_backlog_priority(backlog)["heading"])

    def test_claude_bootstrap_uses_same_current_backlog_not_project_state(self):
        root = Path(__file__).resolve().parents[1]
        hook = runpy.run_path(str(root / ".claude/hooks/session_bootstrap.py"))
        with tempfile.TemporaryDirectory() as temp:
            fixture = Path(temp)
            (fixture / "DOCUMENTS").mkdir()
            (fixture / "DOCUMENTS/PROJECT_STATE.md").write_text(
                "Current work priority:\n\nSTALE\n", encoding="utf-8")
            (fixture / "DOCUMENTS/BACKLOG.md").write_text(
                "## NOW — OWNER P0 Current\n## P0 Old\n", encoding="utf-8")
            self.assertEqual("NOW — OWNER P0 Current", hook["_priority"](fixture))
            (fixture / "DOCUMENTS/BACKLOG.md").unlink()
            self.assertIn("UNRESOLVED", hook["_priority"](fixture))

    def test_all_task_scopes_share_core_and_result_first_authority(self):
        for path in ("AGENTS.md", "CLAUDE.md", "terminal/frontend/App.tsx",
                     "terminal/runtime/x.py", ".claude/hooks/x.py",
                     "tools/dev/task.py", "geometry/x.py"):
            with self.subTest(path=path):
                refs = _authority_refs(_scope_kind([path]))
                self.assertIn("DOCUMENTS/ASSISTANT_RULES/00-core.md#1. ROLE AND AUTHORITY", refs)
                self.assertIn("DOCUMENTS/ASSISTANT_RULES/11-result-first.md#RESULT-FIRST NEXT-ACTION GATE — OWNER RULE 2026-10-17", refs)

    def test_claude_edit_hook_uses_shared_scope_authority(self):
        root = Path(__file__).resolve().parents[1]
        hook = runpy.run_path(str(root / ".claude/hooks/pretool_scope_context.py"))
        for path in ("CLAUDE.md", ".claude/hooks/x.py", "terminal/frontend/App.tsx",
                     "terminal/runtime/x.py", "geometry/x.py"):
            with self.subTest(path=path):
                kind = _scope_kind([path])
                self.assertEqual(
                    f"[scope] {path} -> {kind}; authority: " + ", ".join(_scope_authority_refs(kind)),
                    hook["build_context"]({"tool_input": {"file_path": path}}),
                )

    def test_actual_checkout_builds_compact_context_with_current_priority(self):
        root = Path(__file__).resolve().parents[1]

        class StubGit:
            def run(self, *args):
                if args == ("branch", "--show-current"):
                    return CommandResult(0, "test-branch\n")
                if args == ("rev-parse", "HEAD"):
                    return CommandResult(0, "test-head\n")
                raise AssertionError(f"unexpected git command: {args}")

        context = build_task_context(root, ["tools/dev/task_context.py"], git=StubGit())
        self.assertEqual("NON_AUTHORITATIVE_DERIVED", context["authority"])
        self.assertEqual("DOCUMENTS/BACKLOG.md", context["project_priority"]["source"])
        self.assertEqual(
            _current_backlog_priority((root / "DOCUMENTS/BACKLOG.md").read_text(encoding="utf-8")),
            context["project_priority"],
        )
        self.assertIn("DOCUMENTS/BACKLOG.md", context["authority_refs"])
        self.assertIn("AGENTS.md#Codex — task-scoped economy route", context["authority_refs"])
        self.assertIn("not a full-read checklist", context["notice"])

    def test_task_context_does_not_route_to_legacy_protocol_heading(self):
        references = _authority_refs("developer_workflow")

        self.assertFalse(any("#28." in reference for reference in references))
        self.assertIn("DOCUMENTS/GITHUB_FIRST_WORKFLOW.md", references)

    def test_lightweight_continuation_fast_path_is_routed(self):
        root = Path(__file__).resolve().parents[1]
        agents = (root / "AGENTS.md").read_text(encoding="utf-8")
        context = (root / "DOCUMENTS/ASSISTANT_RULES/60-context.md").read_text(
            encoding="utf-8"
        )

        self.assertIn(
            "A bare continuation in the same active chat uses retained task state", agents
        )
        self.assertIn("### 3.2.2a Lightweight continuation fast path", context)
        self.assertIn("Do not rerun bootstrap", context)
        self.assertIn("If nothing material changed,\nwrite no progress report.", context)


if __name__ == "__main__":
    unittest.main()
