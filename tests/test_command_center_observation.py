"""Read-only dual-contour observation; no network or trading calls."""
import unittest
from unittest.mock import Mock

from tools import command_center_observation as cc
from tools.github_status_reporter import observe, _safe_snapshot
from tools.telegram_poll_identity import bot_identity


def world(db="a"*64, instance="one", bot="c"*64, tg_db=None):
    health = {"ok": True, "component": "paper_backend", "mode": "paper",
              "paper_live_safe": True, "build_sha": "f"*40,
              "database_identity": db, "process_instance_id": instance,
              "robot_admission_ready": True}
    payload = {
        cc.HEALTH: health, cc.TG_HEALTH: {"component": "telegram_monitoring", "status": "ready",
             "database_identity": db if tg_db is None else tg_db, "poller_identity": bot},
        cc.BACKEND + "/api/robot/state": {"mode": "ROBOT_RUNNING", "recovery_status": "READY"},
        cc.BACKEND + "/api/scanner/status": {"mode": "SCANNER_RUNNING"},
        cc.BACKEND + "/api/robot/autopilot": {"mode": "PAPER_AUTO"},
        cc.BACKEND + "/api/open-positions": {"positions": []},
        cc.BACKEND + "/api/robot/protection-health": {"healthy": True, "covered_symbols": []},
    }
    return payload


class CommandCenterObservationTests(unittest.TestCase):
    def test_bot_identity_is_same_after_secret_rotation_not_a_token_hash(self):
        first = bot_identity("12345:one")
        self.assertEqual(first, bot_identity("12345:two"))
        self.assertNotEqual(first, bot_identity("12346:one"))
        self.assertEqual(bot_identity("not-a-token"), "")
        self.assertNotIn("12345", first)

    def test_reuses_public_status_but_identity_never_enters_public_schema(self):
        data = world()
        private = cc.observe_contour(data.__getitem__)
        public = observe(data.__getitem__)
        self.assertEqual(private["status"], public)
        self.assertEqual(_safe_snapshot(public), public)
        self.assertEqual(private["identity"]["database"], "a"*64)
        self.assertEqual(private["identity"]["bot"], "c"*64)
        self.assertNotEqual(private["identity"]["process"], "one")
        with self.assertRaises(ValueError):
            _safe_snapshot(private)
        self.assertEqual(cc.validated_contour(public)["identity"],
                         {"database": "", "process": "", "bot": ""})

    def test_process_changed_during_reads_rejected(self):
        data = world()
        count = 0

        def fetch(url):
            nonlocal count
            if url == cc.HEALTH:
                count += 1
                if count == 2:
                    return {**data[url], "process_instance_id": "replacement"}
            return data[url]
        with self.assertRaisesRegex(ValueError, "owner changed"):
            cc.observe_contour(fetch)

    def test_telegram_different_database_not_a_proven_owner(self):
        value = cc.observe_contour(world(tg_db="b"*64).__getitem__)
        self.assertEqual(value["status"]["telegram"], "UNAVAILABLE")
        self.assertEqual(value["status"]["assessment"], "ATTENTION")
        self.assertEqual(value["identity"]["bot"], "")

    def test_compare_distinguishes_database_process_and_bot_collisions(self):
        pc = cc.observe_contour(world().__getitem__)["identity"]
        vps = cc.observe_contour(world(db="b"*64, instance="two", bot="d"*64).__getitem__)["identity"]
        self.assertEqual(cc.compare_contours(pc, vps), "SEPARATE_OBSERVED")
        self.assertEqual(cc.compare_contours(pc, {**vps, "bot": pc["bot"]}), "TELEGRAM_COLLISION")
        self.assertEqual(cc.compare_contours(pc, {**vps, "database": pc["database"]}), "PAPER_IDENTITY_COLLISION")
        self.assertEqual(cc.compare_contours(pc, {**vps, "process": pc["process"]}), "PAPER_IDENTITY_COLLISION")
        self.assertEqual(cc.compare_contours(pc, {**vps, "bot": ""}), "PAPER_SEPARATE_TELEGRAM_UNKNOWN")
        self.assertEqual(cc.compare_contours(pc, None), "UNKNOWN")

    def test_unavailable_or_malformed_identity_cannot_restore_separation(self):
        obs = cc.observe_contour(world().__getitem__)
        obs["status"]["backend"] = "UNAVAILABLE"
        self.assertEqual(cc.validated_contour(obs)["identity"], dict.fromkeys(cc.IDENTITY_FIELDS, ""))
        obs["identity"]["bot"] = "secret"
        with self.assertRaises(ValueError):
            cc.validated_contour(obs)

    def test_no_fetch_to_unapproved_url(self):
        with self.assertRaises(ValueError):
            cc.fetch_local("https://other.invalid")


if __name__ == "__main__":
    unittest.main()
