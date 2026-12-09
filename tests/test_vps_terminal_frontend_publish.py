"""Isolated static frontend publication regressions; no VPS/PAPER/HTTP."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools import vps_terminal_frontend_publish as ui


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


class StaticFrontendPublishTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "installed"
        self.root.mkdir()
        self.webroot = self.base / "web"
        self.webroot.mkdir()
        (self.webroot / "assets").mkdir()
        self.old = b"<html>old app</html>"
        (self.webroot / "index.html").write_bytes(self.old)
        (self.webroot / "assets" / "index-old.js").write_bytes(b"owner-old")
        self.tx = self.base / "transactions"
        self.tx.mkdir(mode=0o700)
        self.sha = "a" * 40
        (self.tx / self.sha).mkdir(mode=0o700)
        self.bundle = self.base / "dist"
        (self.bundle / "assets").mkdir(parents=True)
        self.html = b'<script type="module" src="/assets/index-new.js"></script>'
        self.js = "Сделок за день".encode("utf-8")
        self._seal(self.sha)

    def _seal(self, sha):
        (self.bundle / "index.html").write_bytes(self.html)
        (self.bundle / "assets" / "index-new.js").write_bytes(self.js)
        manifest = {"source_sha": sha, "files": {
            "index.html": digest(self.html),
            "assets/index-new.js": digest(self.js),
        }}
        (self.bundle / "frontend-release.json").write_text(
            json.dumps(manifest), encoding="utf-8")

    def publish(self, **overrides):
        opts = dict(bundle=self.bundle, root=self.root, webroot=self.webroot,
                    expected_index_sha256=digest(self.old),
                    transactions=self.tx, uid=os.geteuid(),
                    release_verifier=lambda _: self.sha)
        opts.update(overrides)
        return ui.publish_frontend(self.sha, **opts)

    def test_first_adoption_is_pinned_and_preserves_original_and_old_assets(self):
        self.assertTrue(self.publish().startswith("FRONTEND_READY"))
        self.assertEqual((self.webroot / "index.html").read_bytes(), self.html)
        self.assertEqual((self.webroot / "assets" / "index-new.js").read_bytes(), self.js)
        self.assertEqual((self.webroot / "assets" / "index-old.js").read_bytes(), b"owner-old")
        self.assertEqual((self.tx / self.sha / "frontend-previous-index.html").read_bytes(), self.old)
        self.assertTrue(self.publish(expected_index_sha256=None).startswith("FRONTEND_READY"))

    def test_successor_release_uses_existing_receipt_without_a_new_owner_pin(self):
        self.assertTrue(self.publish().startswith("FRONTEND_READY"))
        successor = "b" * 40
        (self.tx / successor).mkdir(mode=0o700)
        second = self.base / "next-dist"
        (second / "assets").mkdir(parents=True)
        second_html = b'<script type="module" src="/assets/index-second.js"></script>'
        second_js = b"successor frontend"
        (second / "index.html").write_bytes(second_html)
        (second / "assets" / "index-second.js").write_bytes(second_js)
        (second / "frontend-release.json").write_text(json.dumps({
            "source_sha": successor,
            "files": {
                "index.html": digest(second_html),
                "assets/index-second.js": digest(second_js),
            },
        }), encoding="utf-8")
        opts = dict(bundle=second, root=self.root, webroot=self.webroot,
                    transactions=self.tx, uid=os.geteuid(),
                    release_verifier=lambda _: successor)
        self.assertTrue(ui.publish_frontend(successor, **opts).startswith("FRONTEND_READY"))
        self.assertEqual((self.tx / successor / "frontend-previous-index.html").read_bytes(),
                         self.html)
        self.assertEqual((self.webroot / "index.html").read_bytes(), second_html)
        self.assertEqual((self.webroot / "assets" / "index-new.js").read_bytes(), self.js)
        receipt = json.loads((self.webroot / ui.RECEIPT).read_text())
        self.assertEqual(receipt["source_sha"], successor)
        self.assertEqual(receipt["previous_index_sha256"], digest(self.html))
        self.assertTrue(ui.publish_frontend(successor, **opts).startswith("FRONTEND_READY"))

    def test_same_release_missing_backup_still_blocks(self):
        self.assertTrue(self.publish().startswith("FRONTEND_READY"))
        (self.tx / self.sha / "frontend-previous-index.html").unlink()
        with self.assertRaisesRegex(
            ui.FrontendPublishBlocked, "frontend_previous_index_backup_missing"
        ):
            self.publish(expected_index_sha256=None)

    def test_unpinned_first_adoption_is_no_op(self):
        with self.assertRaisesRegex(ui.FrontendPublishBlocked, "first_frontend_adoption"):
            self.publish(expected_index_sha256=None)
        self.assertEqual((self.webroot / "index.html").read_bytes(), self.old)
        self.assertFalse((self.webroot / "assets" / "index-new.js").exists())

    def test_wrong_installed_sha_fails_before_webroot_change(self):
        with self.assertRaisesRegex(ui.FrontendPublishBlocked, "frontend_backend_release_mismatch"):
            self.publish(release_verifier=lambda _: "b" * 40)
        self.assertEqual((self.webroot / "index.html").read_bytes(), self.old)

    def test_tampered_or_mismatched_bundle_fails_before_webroot_change(self):
        (self.bundle / "assets" / "index-new.js").write_bytes(b"tampered")
        with self.assertRaisesRegex(ui.FrontendPublishBlocked, "frontend_bundle_content_mismatch"):
            self.publish()
        self.assertEqual((self.webroot / "index.html").read_bytes(), self.old)

    def test_asset_collision_never_overwrites_owner_file(self):
        (self.webroot / "assets" / "index-new.js").write_bytes(b"other")
        with self.assertRaisesRegex(ui.FrontendPublishBlocked, "frontend_asset_collision"):
            self.publish()
        self.assertEqual((self.webroot / "index.html").read_bytes(), self.old)
        self.assertEqual((self.webroot / "assets" / "index-new.js").read_bytes(), b"other")

    def test_unknown_webroot_index_fails_closed(self):
        (self.webroot / "index.html").write_bytes(b"new owner page")
        with self.assertRaisesRegex(ui.FrontendPublishBlocked, "frontend_index_changed"):
            self.publish()
        self.assertFalse((self.webroot / "assets" / "index-new.js").exists())

    def test_interruption_after_asset_copy_before_index_switch_resumes_without_delete(self):
        original = ui._atomic_file
        def fail_on_index(path, data, mode=0o644):
            if path.name == "index.html":
                raise OSError("simulated power loss")
            return original(path, data, mode)
        with patch.object(ui, "_atomic_file", side_effect=fail_on_index):
            with self.assertRaisesRegex(OSError, "simulated power loss"):
                self.publish()
        self.assertEqual((self.webroot / "index.html").read_bytes(), self.old)
        self.assertEqual((self.webroot / "assets" / "index-new.js").read_bytes(), self.js)
        self.assertTrue(self.publish().startswith("FRONTEND_READY"))
        self.assertEqual((self.webroot / "index.html").read_bytes(), self.html)

    def test_bundle_symlink_cannot_escape_release_assets(self):
        (self.bundle / "assets" / "external.js").symlink_to(self.webroot / "index.html")
        with self.assertRaisesRegex(ui.FrontendPublishBlocked, "symlink"):
            self.publish()
        self.assertEqual((self.webroot / "index.html").read_bytes(), self.old)



class HistoricalDependencyRetentionTests(unittest.TestCase):
    """Real isolated Git worktree, sealed bundle and lifecycle lock."""

    def setUp(self):
        import subprocess
        from tools import vps_stage_retention as retention
        self.retention = retention
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.parent = Path(self.temp.name).resolve()
        self.source = self.parent / "transport"
        self.source.mkdir()
        self.journal = self.parent / "transactions"
        self.journal.mkdir(mode=0o700)

        def git(*args):
            return subprocess.check_output(
                ["git", "-C", str(self.source), *args],
                stderr=subprocess.DEVNULL, timeout=15,
            ).decode().strip()

        git("init", "-q")
        git("config", "user.name", "retention-test")
        git("config", "user.email", "test@example.invalid")
        for path in ("terminal/runtime/paper_http_server.py",
                     "tools/vps_release_identity.py"):
            file = self.source / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("# tracked release source\n")
        frontend = self.source / "terminal/frontend"
        frontend.mkdir()
        self.lock = {"lockfileVersion": 3, "packages": {
            "node_modules/example": {"version": "1.0.0",
                "resolved": "https://registry.npmjs.org/example/-/example-1.0.0.tgz",
                "integrity": "sha512-test-fixture"},
        }}
        (frontend / "package-lock.json").write_text(json.dumps(self.lock))
        (self.source / ".gitignore").write_text(
            "terminal/frontend/node_modules/\nterminal/frontend/dist/\n"
        )
        git("add", ".")
        git("commit", "-qm", "seed")
        seed = git("rev-parse", "HEAD")
        seed_manifest = retention.create_manifest(self.source, seed)

        def commit(name):
            git("commit", "--allow-empty", "-qm", name)
            sha = git("rev-parse", "HEAD")
            return sha, retention.create_manifest(self.source, sha)

        self.sha, self.target_manifest = commit("completed historical")
        self.previous, previous_manifest = commit("previous")
        self.current, current_manifest = commit("current")
        self.stage = self.parent / (retention.PREFIX + self.sha)
        git("worktree", "add", "--detach", str(self.stage), self.sha)

        for sha, old, target in (
            (self.sha, seed_manifest, self.target_manifest),
            (self.previous, self.target_manifest, previous_manifest),
            (self.current, previous_manifest, current_manifest),
        ):
            tx = self.journal / sha
            tx.mkdir(mode=0o700)
            (tx / "editor-ready").write_bytes(sha.encode("ascii"))
            (tx / "old.json").write_text(json.dumps(old))
            (tx / "target.json").write_text(json.dumps(target))

        self.frontend = self.stage / "terminal/frontend"
        self.tree = self.frontend / "node_modules"
        (self.tree / "example").mkdir(parents=True)
        (self.tree / "example/index.js").write_text("dependency")
        (self.tree / ".bin").mkdir()
        (self.tree / ".bin/example").symlink_to("../example/index.js")
        (self.tree / ".package-lock.json").write_text(json.dumps(self.lock))
        self.bundle = self.frontend / "dist"
        (self.bundle / "assets").mkdir(parents=True)
        html = b'<script src="/assets/index.js"></script>'
        js = b"sealed bundle"
        (self.bundle / "index.html").write_bytes(html)
        (self.bundle / "assets/index.js").write_bytes(js)
        (self.bundle / "frontend-release.json").write_text(json.dumps({
            "source_sha": self.sha,
            "files": {"index.html": digest(html), "assets/index.js": digest(js)},
        }))
        self.old_receipt = (self.journal / self.sha / "old.json").read_bytes()
        self.original_bundle = ui.inspect_bundle(self.bundle, self.sha)

    def invoke(self, *, targets=None, installed=None, apply_plan=None):
        from contextlib import redirect_stdout
        from io import StringIO
        output = StringIO()
        with patch.object(self.retention, "verify_release", return_value=self.current):
            with redirect_stdout(output):
                self.retention.run(
                    installed or self.current, targets or [self.sha],
                    apply_plan=apply_plan, parent=self.parent,
                    journal=self.journal, root=self.parent / "installed",
                    uid=os.geteuid(),
                )
        return output.getvalue()

    def plan(self):
        output = self.invoke()
        self.assertIn("PLAN_ONLY", output)
        self.assertTrue(self.tree.is_dir())
        return next(line.split("=", 1)[1] for line in output.splitlines()
                    if line.startswith("PLAN_SHA256="))

    def test_exact_plan_removes_only_dependency_tree(self):
        plan = self.plan()
        self.assertIn("RETENTION_FINISHED", self.invoke(apply_plan=plan))
        self.assertFalse(self.tree.exists())
        self.assertEqual(ui.inspect_bundle(self.bundle, self.sha), self.original_bundle)
        self.assertEqual(self.retention.create_manifest(self.stage, self.sha),
                         self.target_manifest)
        self.assertEqual((self.journal / self.sha / "old.json").read_bytes(),
                         self.old_receipt)
        self.assertTrue((self.source / ".git").is_dir())
        with self.assertRaises(OSError):
            self.invoke(apply_plan=plan)

    def test_empty_vite_temp_is_in_exact_plan(self):
        cache = self.tree / ".vite-temp"
        cache.mkdir()
        plan = self.plan()
        self.assertTrue(cache.is_dir())
        self.assertIn("RETENTION_FINISHED", self.invoke(apply_plan=plan))
        self.assertFalse(self.tree.exists())
        self.assertEqual(ui.inspect_bundle(self.bundle, self.sha), self.original_bundle)
        self.assertEqual(self.retention.create_manifest(self.stage, self.sha),
                         self.target_manifest)
        self.assertEqual((self.journal / self.sha / "old.json").read_bytes(),
                         self.old_receipt)

    def test_nonempty_vite_temp_refuses_even_after_plan(self):
        cache = self.tree / ".vite-temp"
        cache.mkdir()
        plan = self.plan()
        note = cache / "owner-notes.txt"
        note.write_text("owner work")
        with self.assertRaisesRegex(ValueError, "vite_temp_not_empty"):
            self.invoke(apply_plan=plan)
        self.assertEqual(note.read_text(), "owner work")

    def test_vite_temp_symlink_and_file_refuse(self):
        cache = self.tree / ".vite-temp"
        cache.symlink_to("example", target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "untrusted_directory"):
            self.invoke()
        cache.unlink()
        cache.write_text("owner work")
        with self.assertRaisesRegex(ValueError, "untrusted_directory"):
            self.invoke()
        self.assertEqual(cache.read_text(), "owner work")

    def test_changed_plan_refuses_before_removal(self):
        plan = self.plan()
        (self.tree / "example/index.js").write_text("modified after plan")
        with self.assertRaisesRegex(ValueError, "approved_plan_changed"):
            self.invoke(apply_plan=plan)
        self.assertTrue(self.tree.is_dir())

    def test_current_previous_and_stale_installed_are_protected(self):
        for target in (self.current, self.previous):
            with self.assertRaisesRegex(ValueError, "current_or_previous"):
                self.invoke(targets=[target])
        with self.assertRaisesRegex(ValueError, "installed_release_changed"):
            self.invoke(installed=self.previous)
        self.assertTrue(self.tree.is_dir())

    def test_missing_completion_or_incomplete_predecessor_refuses(self):
        incomplete = self.journal / ("f" * 40)
        incomplete.mkdir(mode=0o700)
        (incomplete / "old.json").write_text(json.dumps(self.target_manifest))
        with self.assertRaisesRegex(ValueError, "recovery_predecessor"):
            self.invoke()
        (incomplete / "old.json").unlink()
        incomplete.rmdir()
        (self.journal / self.sha / "editor-ready").unlink()
        with self.assertRaises(Exception):
            self.invoke()
        self.assertTrue(self.tree.is_dir())

    def test_corrupt_bundle_or_untracked_checkout_preserves_dependencies(self):
        (self.stage / "owner-notes.txt").write_text("owner work")
        with self.assertRaisesRegex(ValueError, "local_checkout_content"):
            self.invoke()
        (self.stage / "owner-notes.txt").unlink()
        (self.bundle / "assets/index.js").write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "bundle_content_mismatch"):
            self.invoke()
        self.assertTrue(self.tree.is_dir())

    def test_symlink_or_unrecorded_package_refuses(self):
        outside = self.parent / "outside"
        outside.write_text("owner")
        link = self.tree / "example/escape"
        link.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "dependency_link_escapes"):
            self.invoke()
        self.assertEqual(outside.read_text(), "owner")
        link.unlink()
        (self.tree / "unrecorded").mkdir()
        with self.assertRaisesRegex(ValueError, "unexpected_dependency_entry"):
            self.invoke()
        self.assertTrue(self.tree.is_dir())

    def test_parallel_owner_action_and_invalid_batch_refuse(self):
        plan = self.plan()
        with self.retention._owner_action_lifecycle_guard(
            trusted_uid=os.geteuid(), journal_root=self.journal,
        ):
            with self.assertRaises(BlockingIOError):
                self.invoke(apply_plan=plan)
        with self.assertRaisesRegex(ValueError, "invalid_target_batch"):
            self.invoke(targets=[self.sha, self.sha])
        self.assertTrue(self.tree.is_dir())

    def test_invalid_second_target_does_not_remove_first(self):
        plan = self.plan()
        with self.assertRaises(Exception):
            self.invoke(targets=[self.sha, "f" * 40], apply_plan=plan)
        self.assertTrue(self.tree.is_dir())


if __name__ == "__main__":
    unittest.main()
