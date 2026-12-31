"""Pure Windows release contract tests: no network, real Git or PAPER mutation."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tools.windows_release import execute, ReleaseBlocked, STABLE, START_CODE
from tools.windows_lifecycle import lifecycle_lock, LifecycleBusy

OLD, TARGET, TIP = "a"*40, "b"*40, "c"*40


class World:
    def __init__(self, root):
        self.root = root
        self.head = OLD
        self.dirty = False
        self.origin = "https://github.com/svobodaXXI/BybitScanner.git"
        self.bad_target = False
        self.requirements = ""
        self.merge_fail = False
        self.start_rc = 0
        self.events = []
        self.stop = Mock()
        self.stop._probe_backend.return_value = "present"
        self.stop.run.side_effect = self.shutdown
        self.stop_ok = True
        self.change_during_stop = False
        self.proof_ok = True

    def shutdown(self, scope, *, before_mutation):
        assert scope == "all" and before_mutation() is True
        self.events.append(("STOP",))
        if self.change_during_stop:
            self.dirty = True
        return SimpleNamespace(ok=self.stop_ok, runtime_stopped=self.stop_ok)

    def proof(self, *args):
        self.events.append(("PROOF",))
        if not self.proof_ok:
            raise ReleaseBlocked("RUNTIME_STOPPED_UNPROVEN")

    def run(self, args, **kwargs):
        if args[0] == sys.executable:
            self.events.append(("START", args[-1]))
            assert args == [sys.executable, "-c", START_CODE, TARGET]
            return SimpleNamespace(returncode=self.start_rc)
        assert args[:6] == ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(self.root)]
        assert kwargs["env"]["GIT_OPTIONAL_LOCKS"] == "0"
        cmd = tuple(args[6:])
        self.events.append(cmd)
        rc, output = 0, ""
        if cmd == ("rev-parse", "--show-toplevel"):
            output = str(self.root)
        elif cmd == ("remote", "get-url", "origin"):
            output = self.origin
        elif cmd == ("symbolic-ref", "--quiet", "HEAD"):
            rc = 1  # canonical detached install
        elif cmd[0] == "status":
            output = " M user.py" if self.dirty else ""
        elif cmd == ("rev-parse", "--verify", "HEAD"):
            output = self.head
        elif cmd == ("rev-parse", "--verify", "FETCH_HEAD"):
            output = TIP
        elif cmd[0] == "fetch":
            assert cmd == ("fetch", "--no-tags", "--quiet", "origin", STABLE)
        elif cmd[0] == "merge-base":
            if self.bad_target:
                rc = 1
        elif cmd[0] == "diff":
            output = self.requirements
        elif cmd[0] == "cat-file":
            assert cmd[1] == "-e"
        elif cmd[0] == "merge":
            assert cmd == ("merge", "--ff-only", "--no-overwrite-ignore", "--no-edit", TARGET)
            if self.merge_fail:
                rc = 1
            else:
                self.head = TARGET
        else:
            raise AssertionError(cmd)
        return SimpleNamespace(returncode=rc, stdout=output)

    def execute(self, action="update", env=None, target=TARGET):
        return execute(action, target, root=self.root, env=env or {}, runner=self.run,
                       shutdown_factory=lambda *_: self.stop, stopped_proof=self.proof)


class WindowsReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.w = World(Path(temp.name))
        # Constants only; the actual canonical STOP controller is separately tested.
        self.module_patch = patch.dict(sys.modules, {"tools.stop_robot_runtime":
            SimpleNamespace(ABSENT="absent", PRESENT="present")})
        self.module_patch.start()
        self.addCleanup(self.module_patch.stop)

    def assert_no_change(self):
        self.assertFalse(any(c[0] in ("STOP", "merge", "START") for c in self.w.events))

    def test_dirty_source_or_wrong_origin_refuse_before_stop(self):
        self.w.dirty = True
        with self.assertRaisesRegex(ReleaseBlocked, "DIRTY_WORKTREE_PRESERVED"):
            self.w.execute()
        self.assert_no_change()
        self.assertFalse(any(c[0] == "fetch" for c in self.w.events))
        self.w.dirty = False
        self.w.origin = "https://other.invalid/repo"
        with self.assertRaisesRegex(ReleaseBlocked, "ORIGIN_UNPROVEN"):
            self.w.execute()
        self.assert_no_change()

    def test_invalid_sha_mirror_wrong_endpoint_or_target_no_stop(self):
        for env, target in (({}, "--help"),
            ({"BYBITSCANNER_MIRROR_RETEST_ROBOT": "1"}, TARGET),
            ({"BYBITSCANNER_PAPER_BACKEND_URL": "http://other.invalid"}, TARGET)):
            with self.assertRaises(ReleaseBlocked):
                self.w.execute(env=env, target=target)
            self.assert_no_change()
        self.w.bad_target = True
        with self.assertRaises(ReleaseBlocked):
            self.w.execute()
        self.assert_no_change()

    def test_dependency_changes_block_before_stop(self):
        self.w.requirements = "requirements.txt"
        with self.assertRaisesRegex(ReleaseBlocked, "DEPENDENCY_UPDATE_REQUIRED"):
            self.w.execute()
        self.assert_no_change()

    def test_stop_refusal_does_not_merge_or_start(self):
        self.w.stop_ok = False
        with self.assertRaisesRegex(ReleaseBlocked, "SAFE_STOP_UNPROVEN_NO_RETRY"):
            self.w.execute("update-and-start")
        self.assertEqual(self.w.events.count(("STOP",)), 1)
        self.assertFalse(any(c[0] in ("merge", "START") for c in self.w.events))

    def test_worktree_change_or_unproven_stopped_blocks_merge(self):
        self.w.change_during_stop = True
        with self.assertRaisesRegex(ReleaseBlocked, "DIRTY_WORKTREE_PRESERVED"):
            self.w.execute()
        self.assertFalse(any(c[0] == "merge" for c in self.w.events))
        self.w.dirty = self.w.change_during_stop = False
        self.w.proof_ok = False
        with self.assertRaisesRegex(ReleaseBlocked, "RUNTIME_STOPPED_UNPROVEN"):
            self.w.execute()
        self.assertFalse(any(c[0] == "merge" for c in self.w.events))

    def test_editor_only_uses_exact_stop_and_never_starts(self):
        self.assertEqual(self.w.execute(), "LOCAL_RELEASE=INSTALLED_STOPPED " + TARGET)
        self.w.stop._require_known_drain_owner_identity.assert_called_once_with(OLD)
        self.assertEqual(self.w.events.count(("STOP",)), 1)
        self.assertFalse(any(c[0] == "START" for c in self.w.events))
        self.assertEqual(self.w.events.count(("PROOF",)), 2)
        self.assertEqual(self.w.head, TARGET)

    def test_start_requires_merge_and_fresh_target_child(self):
        self.w.merge_fail = True
        with self.assertRaisesRegex(ReleaseBlocked, "GIT_COMMAND_REFUSED"):
            self.w.execute("update-and-start")
        self.assertFalse(any(c[0] == "START" for c in self.w.events))
        self.w.merge_fail = False
        self.assertEqual(self.w.execute("update-and-start"),
                         "LOCAL_RELEASE=INSTALLED_PAPER_INTENT_READY " + TARGET)
        self.assertEqual(self.w.events.count(("START", TARGET)), 1)

    def test_failed_start_receipt_never_retries(self):
        self.w.start_rc = 1
        with self.assertRaisesRegex(ReleaseBlocked, "INSTALLED_START_UNPROVEN_NO_RETRY"):
            self.w.execute("update-and-start")
        self.assertEqual(self.w.events.count(("START", TARGET)), 1)
        self.assertEqual(self.w.head, TARGET)


@unittest.skipUnless(os.name == "nt", "Windows native file lock")
class WindowsLifecycleTests(unittest.TestCase):
    def test_other_process_cannot_acquire_held_lock(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"LOCALAPPDATA": folder}):
            root = Path(folder)
            child = (
                "from pathlib import Path; import sys; "
                "from tools.windows_lifecycle import lifecycle_lock; "
                "with_guard=lifecycle_lock(Path(sys.argv[1])); "
                "with_guard.__enter__(); with_guard.__exit__(None,None,None)"
            )
            with lifecycle_lock(root):
                reply = subprocess.run([sys.executable, "-c", child, str(root)],
                                       capture_output=True, timeout=10)
                self.assertNotEqual(reply.returncode, 0)
                self.assertIn(b"LifecycleBusy", reply.stderr)
            reply = subprocess.run([sys.executable, "-c", child, str(root)],
                                   capture_output=True, timeout=10)
            self.assertEqual(reply.returncode, 0, reply.stderr)


if __name__ == "__main__":
    unittest.main()
