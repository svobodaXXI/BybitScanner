"""Real disposable Git fixtures. No actual owner/runtime/storage stack."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from tools import palantir_git_apply as apply
from tools import palantir_git_prepare as prepare
from tools.windows_release import execute, ReleaseBlocked, STABLE


def git(root, *args):
    env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    return subprocess.check_output(["git", "-C", str(root), *args], env=env,
                                   stderr=subprocess.PIPE).strip()


class PreparedApplicationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        source = self.root / "source"
        source.mkdir()
        git(source, "init", "--template=", "-b", STABLE.removeprefix("refs/heads/"))
        git(source, "config", "user.name", "Fixture")
        git(source, "config", "user.email", "fixture@example.invalid")
        (source / "file.txt").write_text("baseline\n")
        (source / ".gitignore").write_text("local.txt\nprivate.txt\nnewdir/\n")
        git(source, "add", ".")
        git(source, "commit", "-m", "baseline")
        self.baseline = git(source, "rev-parse", "HEAD").decode()
        self.owner = self.root / "owner"
        git(self.root, "clone", "--no-hardlinks", str(source), str(self.owner))
        git(self.owner, "remote", "set-url", "origin", prepare.ORIGIN)
        git(self.owner, "config", "user.name", "Fixture")
        git(self.owner, "config", "user.email", "fixture@example.invalid")
        git(self.owner, "branch", "unpublished")
        (self.owner / "file.txt").write_text("stash witness\n")
        git(self.owner, "stash", "push", "-m", "preserve")
        self.linked = self.root / "linked"
        git(self.owner, "worktree", "add", "--detach", str(self.linked), self.baseline)
        (self.linked / "file.txt").write_text("linked edit\n")
        (self.linked / "draft.txt").write_text("linked untracked\n")
        (self.owner / "private.txt").write_text("ignored owner data\n")
        # A pre-existing FETCH_HEAD must not be overwritten by local import.
        (self.owner / ".git/FETCH_HEAD").write_text("prior fetch evidence\n")
        (source / "file.txt").write_text("target\n")
        (source / "local.txt").write_text("target new file\n")
        (source / "newdir").mkdir()
        (source / "newdir/generated.txt").write_text("new target content")
        git(source, "add", "-f", "local.txt", "file.txt", "newdir/generated.txt")
        git(source, "commit", "-m", "target")
        self.target = git(source, "rev-parse", "HEAD").decode()
        self.service = self.root / "service"
        self.service.mkdir()
        self.stage = self.service / "repository.git"
        self.stage.mkdir()
        git(self.stage, "init", "--bare", "--template=")
        (self.stage / "palantir-owner").write_bytes(b"BybitScanner:Palantir:prepare:v1")
        git(self.stage, "fetch", "--no-tags", str(source), STABLE + ":" + prepare.PREPARED_REF)
        self.binding = dict(max_bytes=1024, volume_guid="test", backing_image="test")
        self.stop = Mock()
        self.stop.run.side_effect = AssertionError("STOP prohibited")
        self.guard = Mock(return_value=True)
        for obj in (apply, prepare):
            p = patch.object(obj, "storage_verified", return_value=True)
            p.start()
            self.addCleanup(p.stop)

    def plan(self):
        return apply.PreparedRelease(root=self.owner, service=self.service,
            target=self.target, baseline=self.baseline, binding=self.binding,
            min_free_bytes=0, guard=self.guard)

    def run_release(self, plan, proof=lambda *_: None):
        return execute("update", self.target, root=self.owner, env={},
                       runner=plan.runner, prepared=plan,
                       shutdown_factory=lambda *_: self.stop, stopped_proof=proof)

    def witness(self):
        return (git(self.owner, "rev-parse", "refs/heads/unpublished", "refs/stash",
                    "refs/remotes/origin/stable/adfb50b-forward"),
                (self.owner / ".git/FETCH_HEAD").read_bytes(),
                (self.owner / "private.txt").read_bytes(),
                (self.linked / "file.txt").read_bytes(), (self.linked / "draft.txt").read_bytes(),
                (self.linked / ".git").read_bytes(),
                {p.relative_to(self.owner).as_posix(): p.read_bytes()
                 for p in (self.owner / ".git/worktrees").rglob("*") if p.is_file()})

    def test_exact_application_preserves_unrelated_owner_data(self):
        before = self.witness()
        self.assertEqual(self.run_release(self.plan()), "LOCAL_RELEASE=INSTALLED_STOPPED " + self.target)
        self.assertEqual(git(self.owner, "rev-parse", "HEAD").decode(), self.target)
        self.assertEqual((self.owner / "file.txt").read_text(), "target\n")
        self.assertEqual(self.witness(), before)
        self.stop.run.assert_not_called()
        self.assertFalse((self.owner / ".git/objects/info/alternates").exists())

    def test_detached_application_preserves_stable_ref(self):
        git(self.owner, "checkout", "--detach", self.baseline)
        stable = git(self.owner, "rev-parse", STABLE)
        self.run_release(self.plan())
        self.assertEqual(git(self.owner, "rev-parse", STABLE), stable)
        self.assertEqual(git(self.owner, "rev-parse", "HEAD").decode(), self.target)

    def test_ignored_collision_refuses_before_import(self):
        collision = self.owner / "local.txt"
        collision.write_text("owner ignored data")
        before = self.witness()
        with self.assertRaisesRegex(ReleaseBlocked, "COLLISION"):
            self.plan()
        self.assertEqual(collision.read_text(), "owner ignored data")
        self.assertEqual(self.witness(), before)
        self.assertEqual(git(self.owner, "rev-parse", "HEAD").decode(), self.baseline)

    def test_existing_ignored_directory_refused_even_without_leaf_collision(self):
        directory = self.owner / "newdir"
        directory.mkdir()
        (directory / "draft.txt").write_text("unrelated project")
        with self.assertRaisesRegex(ReleaseBlocked, "DIRECTORY_COLLISION"):
            self.plan()
        self.assertEqual((directory / "draft.txt").read_text(), "unrelated project")
        self.assertFalse((directory / "generated.txt").exists())

    def test_dirty_and_hidden_index_changes_refuse(self):
        (self.owner / "file.txt").write_text("owner edit")
        with self.assertRaisesRegex(ReleaseBlocked, "DIRTY"):
            self.plan()
        git(self.owner, "update-index", "--assume-unchanged", "file.txt")
        with self.assertRaisesRegex(ReleaseBlocked, "INDEX_FLAGS"):
            self.plan()
        self.assertEqual((self.owner / "file.txt").read_text(), "owner edit")

    def test_untracked_refused(self):
        (self.owner / "draft.txt").write_text("owner draft")
        with self.assertRaisesRegex(ReleaseBlocked, "DIRTY"):
            self.plan()
        self.assertEqual((self.owner / "draft.txt").read_text(), "owner draft")

    def test_unsafe_git_config_refused(self):
        git(self.owner, "config", "core.hooksPath", str(self.root / "foreign-hooks"))
        with self.assertRaisesRegex(ReleaseBlocked, "CONFIG"):
            self.plan()

    def test_running_runtime_refuses_before_object_import(self):
        plan = self.plan()
        proof = Mock(side_effect=ReleaseBlocked("RUNTIME_STOPPED_UNPROVEN"))
        with self.assertRaisesRegex(ReleaseBlocked, "RUNTIME_STOPPED"):
            self.run_release(plan, proof)
        with self.assertRaises(subprocess.CalledProcessError):
            git(self.owner, "cat-file", "-e", self.target)
        self.stop.run.assert_not_called()

    def test_prepared_ref_changed_refused_before_import(self):
        plan = self.plan()
        git(self.stage, "update-ref", prepare.PREPARED_REF, self.baseline)
        with self.assertRaisesRegex(ReleaseBlocked, "PREPARED_SOURCE"):
            self.run_release(plan)
        self.assertEqual(git(self.owner, "rev-parse", "HEAD").decode(), self.baseline)

    def test_stale_authority_refused(self):
        plan = self.plan()
        self.guard.return_value = False
        with self.assertRaisesRegex(ReleaseBlocked, "AUTHORITY_STALE"):
            self.run_release(plan)

    def test_low_disk_refused(self):
        with patch.object(apply.shutil, "disk_usage", return_value=Mock(free=0)):
            with self.assertRaisesRegex(ReleaseBlocked, "DISK_RESERVE"):
                self.plan()

    @unittest.skipUnless(os.name == "nt", "Windows native shared locks")
    def test_application_refuses_lifecycle_and_service_contention(self):
        binding = dict(self.binding, service_root=str(self.service))
        req = dict(target=self.target, baseline=self.baseline)
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root / "appdata")}), patch.object(apply, "PreparedRelease") as plan:
            with apply.lifecycle_lock(self.owner):
                self.assertEqual(apply.apply_revision(req, root=self.owner, binding=binding,
                    min_free_bytes=0, guard=self.guard, env={}), {"state": "REFUSED_NO_MUTATION"})
            with prepare.locked_service(service_root=self.service, expected_guid="test",
                                        max_bytes=1024, backing_image="test"):
                self.assertEqual(apply.apply_revision(req, root=self.owner, binding=binding,
                    min_free_bytes=0, guard=self.guard, env={}), {"state": "REFUSED_NO_MUTATION"})
            plan.assert_not_called()
        self.assertEqual(git(self.owner, "rev-parse", "HEAD").decode(), self.baseline)

    @unittest.skipUnless(os.name == "nt", "Windows native shared locks")
    def test_application_wrapper_holds_native_locks_and_never_starts(self):
        binding = dict(self.binding, service_root=str(self.service))
        req = dict(target=self.target, baseline=self.baseline)
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root / "appdata")}):
            result = apply.apply_revision(req, root=self.owner, binding=binding,
                min_free_bytes=0, guard=self.guard, env={},
                shutdown_factory=lambda *_: self.stop, stopped_proof=lambda *_: None)
        self.assertEqual(result, dict(state="APPLIED_STOPPED", **req))
        self.stop.run.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows native shared locks")
    def test_runtime_proof_lost_after_import_is_uncertain_not_retryable(self):
        binding = dict(self.binding, service_root=str(self.service))
        req = dict(target=self.target, baseline=self.baseline)
        proof = Mock(side_effect=[None, ReleaseBlocked("RUNTIME_STOPPED_UNPROVEN")])
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root / "appdata")}):
            result = apply.apply_revision(req, root=self.owner, binding=binding,
                min_free_bytes=0, guard=self.guard, env={},
                shutdown_factory=lambda *_: self.stop, stopped_proof=proof)
        self.assertEqual(result, {"state": "UNPROVEN"})
        self.assertEqual(git(self.owner, "rev-parse", "HEAD").decode(), self.baseline)
        git(self.owner, "cat-file", "-e", self.target)
        self.stop.run.assert_not_called()

    def test_interrupted_merge_is_not_retried_or_rolled_back(self):
        plan = self.plan()
        runner = plan.runner
        calls = []
        def interrupted(args, **kw):
            if args[6] == "merge":
                calls.append(args)
                raise subprocess.TimeoutExpired(args, 1)
            return runner(args, **kw)
        plan.runner = interrupted
        with self.assertRaisesRegex(ReleaseBlocked, "GIT_COMMAND_UNPROVEN"):
            self.run_release(plan)
        self.assertEqual(len(calls), 1)
        self.stop.run.assert_not_called()
        self.assertEqual(git(self.owner, "rev-parse", "HEAD").decode(), self.baseline)


if __name__ == "__main__":
    unittest.main()
