"""Offline Windows adapter contract; no real Github requests or trading access."""
import json
import multiprocessing
import os
import subprocess
from pathlib import Path
import tempfile
import unittest

from Crypto.PublicKey import ECC
from Crypto.Signature import eddsa

from tools import github_diagnostic_protocol as protocol
from tools import github_diagnostic_issuer as issuer_module
from tools.windows_palantir import (
    HEALTH, NATIVE, OPERATION, VPS_AUDIENCE, WindowsJournal, read_native, run_once, check_private,
)

NOW = 1_798_438_200
BUILD = "a" * 40
DATABASE = "d" * 64
AUDIENCE = "b" * 32


def health():
    return dict(ok=True, component="paper_backend", mode="paper", paper_live_safe=True,
                build_sha=BUILD, database_identity=DATABASE, process_instance_id="private-process")


def snapshot():
    return dict(ok=True, schema="NATIVE_ENTRY_AGENT_SNAPSHOT_V1", status="OBSERVED",
                window=dict(start_ms=NOW*1000-180_000, end_ms=NOW*1000-1000,
                            completed_intervals=3, gaps=0),
                top_reasons=[dict(reason="window_unproven", count=10),
                             dict(reason="SECRET_IDENTIFIER", count=3)],
                boundary_refusal_reasons=[dict(reason="commit_quote_book_unavailable", count=2),
                                          dict(reason="SECRET_RAW_REASON", count=1)],
                boundary_refusal_unattributed=1, evidence_limitations=[])


def _crash_after_reservation(directory, wire, issuer_public, responder_seed):
    # A separate OS process dies after the durable reservation and before
    # constructing a response. No in-memory journal state survives.
    WindowsJournal(Path(directory), private=lambda *_: None).process(
        wire, issuer_public=eddsa.import_public_key(issuer_public),
        responder_key=eddsa.import_private_key(responder_seed), audience=AUDIENCE,
        clock=lambda: NOW, fetch=lambda _: None, native_entry=lambda: os._exit(41))


class WindowsPalantirTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.private_calls = []
        self.issuer = ECC.generate(curve="Ed25519")
        self.responder = ECC.generate(curve="Ed25519")
        self.payload = dict(version=1, operation=OPERATION, audience=AUDIENCE,
                            request_id="c"*32, issued_at=NOW-1, expires_at=NOW+60)
        self.wire = protocol.sign_request(self.payload, issuer_key=self.issuer,
                                          audience=AUDIENCE, now=NOW)

    def private(self, path, directory):
        self.private_calls.append((path, directory))

    def journal(self):
        return WindowsJournal(self.directory, private=self.private)

    def read(self, fetch=None):
        return read_native(build_sha=BUILD, database_identity=DATABASE,
                           fetch=fetch or {HEALTH: health(), NATIVE: snapshot()}.__getitem__,
                           clock=lambda: NOW)

    def args(self):
        return dict(issuer_public=self.issuer.public_key(), responder_key=self.responder,
                    audience=AUDIENCE, clock=lambda: NOW, fetch=lambda _: self.fail("unexpected fetch"),
                    native_entry=self.read)

    def verify(self, response):
        return protocol.verify_response(response, expected_request=self.wire,
                issuer_public=self.issuer.public_key(), responder_public=self.responder.public_key(),
                audience=AUDIENCE, now=NOW)

    def test_exact_quote_reason_and_redaction(self):
        out = self.read()
        self.assertEqual(out["boundary_counts"], {"commit_quote_book_unavailable": 2})
        self.assertEqual(out["top_counts"], {"window_unproven": 10})
        self.assertEqual(out["other_top_count"], 3)
        self.assertEqual(out["other_boundary_count"], 1)
        self.assertEqual(out["unattributed"], 1)
        self.assertNotIn("SECRET", json.dumps(out))
        self.assertNotIn(DATABASE, json.dumps(out))
        self.assertNotIn("private-process", json.dumps(out))

    def test_wrong_identity_restart_staleness_and_no_intervals_are_unknown(self):
        for change in ({"mode": "live"}, {"build_sha": "f"*40},
                       {"database_identity": "f"*64}, {"paper_live_safe": False}):
            self.assertEqual(self.read({HEALTH: health() | change, NATIVE: snapshot()}.__getitem__),
                             {"state": "UNKNOWN"})
        values = iter([health(), health() | {"process_instance_id": "changed"}])
        self.assertEqual(self.read(lambda url: next(values) if url == HEALTH else snapshot()),
                         {"state": "UNKNOWN"})
        old = snapshot()
        old["window"]["end_ms"] = NOW*1000-301_000
        old["window"]["start_ms"] = NOW*1000-400_000
        self.assertEqual(self.read({HEALTH: health(), NATIVE: old}.__getitem__), {"state": "UNKNOWN"})
        self.assertEqual(self.read({HEALTH: health(), NATIVE: snapshot() | {"status":"NO_COMPLETED_INTERVALS"}}.__getitem__),
                         {"state": "UNKNOWN"})

    def test_signed_receipt_survives_reopen_and_failed_delivery(self):
        j = self.journal()
        j.initialize()
        response = j.process(self.wire, **self.args())
        self.assertEqual(self.verify(response), self.read())
        restarted = self.journal()
        with self.assertRaises(ValueError):
            restarted.process(self.wire, **self.args())
        delivery = dict(issuer_public=self.issuer.public_key(), responder_public=self.responder.public_key(),
                        audience=AUDIENCE, clock=lambda: NOW)
        with self.assertRaises(ValueError):
            restarted.deliver_pending(**delivery, post=lambda req, reply: False)
        seen = []
        self.assertEqual(self.journal().deliver_pending(**delivery,
                         post=lambda req, reply: seen.append((req, reply)) or True), 1)
        self.assertEqual(seen, [(self.wire, response)])
        self.assertEqual(self.journal().deliver_pending(**delivery, post=lambda *_: False), 0)

    def test_real_process_crash_after_reservation_never_reobserves(self):
        self.journal().initialize()
        child = multiprocessing.get_context("spawn").Process(
            target=_crash_after_reservation,
            args=(str(self.directory), self.wire,
                  self.issuer.public_key().export_key(format="raw"), self.responder.seed))
        child.start()
        try:
            child.join(15)
            self.assertEqual(child.exitcode, 41)
        finally:
            if child.is_alive():
                child.terminate()
                child.join(5)
            child.close()
        restarted = self.journal()
        with self.assertRaisesRegex(ValueError, "already consumed"):
            restarted.process(self.wire, **(self.args() | {
                "native_entry": lambda: self.fail("consumed request re-observed")}))
        self.assertEqual(restarted.deliver_pending(
            issuer_public=self.issuer.public_key(), responder_public=self.responder.public_key(),
            audience=AUDIENCE, clock=lambda: NOW, post=lambda *_: self.fail("fabricated response")), 0)

    def test_no_auto_initialize_and_no_read_on_failed_reservation(self):
        class ReadCrash:
            def __call__(self):
                raise AssertionError("observation without durable journal")
        with self.assertRaises(Exception) as ctx:
            self.journal().process(self.wire, **(self.args() | {"native_entry": ReadCrash()}))
        self.assertNotIsInstance(ctx.exception, AssertionError)
        self.assertEqual(list(self.directory.iterdir()), [])
        self.journal().initialize()
        with self.assertRaises(ValueError):
            self.journal().initialize()

    def test_invalid_reason_cannot_escape_signed_protocol(self):
        out = self.read()
        out["boundary_counts"]["private_payload"] = 1
        self.journal().initialize()
        with self.assertRaises(ValueError):
            self.journal().process(self.wire, **(self.args() | {"native_entry": lambda: out}))

    def test_operation_filter_and_wrong_audience(self):
        j = self.journal()
        j.initialize()
        wrong = protocol.sign_request(self.payload | {"audience":"e"*32},
                                      issuer_key=self.issuer, audience="e"*32, now=NOW)
        observe = protocol.sign_request(self.payload | {"operation":"observe", "request_id":"f"*32},
                                        issuer_key=self.issuer, audience=AUDIENCE, now=NOW)
        class Transport:
            def requests(inner, now):
                return [wrong, observe, self.wire]
            def post(inner, req, reply):
                self.assertEqual(req, self.wire)
                self.verify(reply)
                return True
        stats = j.run_once(enabled=True, transport=Transport(), operations={OPERATION}, **self.args())
        self.assertEqual(stats, {"enabled":True, "observed":1, "delivered":1})
        self.assertEqual(j.run_once(enabled=True, transport=Transport(), operations={OPERATION},
                                    **self.args())["observed"], 0)

    def test_issuer_can_sign_new_operation_without_other_authority(self):
        seed = self.issuer.seed.hex()
        public = dict(audience=AUDIENCE, issuer_public=self.issuer.public_key().export_key(format="raw").hex(),
                      responder_public=self.responder.public_key().export_key(format="raw").hex())
        request = {k:v for k,v in self.payload.items() if k not in ("version","audience")}
        self.assertEqual(issuer_module.make_request(public, request, seed, NOW), self.wire)
        with self.assertRaises(ValueError):
            issuer_module.make_request(public, request | {"operation":"start"}, seed, NOW)
        with self.assertRaises(ValueError):
            issuer_module.make_request(public | {"audience": VPS_AUDIENCE}, request, seed, NOW)

    def test_trusted_issuer_routes_bundle_to_distinct_pc_pin(self):
        vps = dict(audience=VPS_AUDIENCE,
                   issuer_public=self.issuer.public_key().export_key(format="raw").hex(),
                   responder_public=ECC.generate(curve="Ed25519").public_key().export_key(format="raw").hex())
        pc = dict(vps, audience=AUDIENCE,
                  responder_public=self.responder.public_key().export_key(format="raw").hex())
        base = {k: v for k, v in self.payload.items() if k not in ("version", "audience", "operation")}
        recipient = ECC.generate(curve="Curve25519").public_key().export_key(format="raw").hex()
        bundle = dict(base, operation="palantir_bundle", recipient=recipient,
                      bundle_id="f" * 32, bundle_page=0)
        seed = self.issuer.seed.hex()
        for request in (bundle, dict(base, operation=OPERATION)):
            wire = issuer_module.make_routed_request(vps, request, seed, NOW, pc_public=pc)
            self.assertEqual(protocol._verify("request", wire, self.issuer.public_key())["audience"],
                             AUDIENCE)
            for invalid in (None, vps, dict(pc, responder_public=vps["responder_public"]),
                            dict(pc, issuer_public=vps["responder_public"])):
                with self.assertRaises(ValueError):
                    issuer_module.make_routed_request(vps, request, seed, NOW, pc_public=invalid)
        for request in (base, dict(base, operation="paper_activity"),
                        dict(base, operation="palantir_pin_status")):
            wire = issuer_module.make_routed_request(vps, request, seed, NOW, pc_public=pc)
            self.assertEqual(protocol._verify("request", wire, self.issuer.public_key())["audience"],
                             VPS_AUDIENCE)

    def test_windows_bundle_route(self):
        from contextlib import nullcontext
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        from terminal.domain.models import TradingAccountId
        from terminal.persistence.sqlite_store import SQLiteStore
        from tools import palantir_hpke_envelope as hpke
        from tools.github_diagnostic_transport import (
            ISSUE_URL, REQUEST_MARKER, RESPONSE_MARKER,
        )

        # Exercise the actual journal, read-only store, signed request,
        # HPKE and GitHub transport. Only the external HTTP peers are fixtures.
        # Round-trip model: PyCryptodome v3.23.0,
        # lib/Crypto/SelfTest/Protocol/test_HPKE.py (HPKE_Tests.round_trip).
        journal = self.journal()
        journal.initialize()
        path = self.directory / "fixture.sqlite3"
        account = TradingAccountId("paper")
        with SQLiteStore.open(path) as store:
            store.initialize_robot_runtime_state(account, updated_at_ms=NOW * 1000)
            store.initialize_robot_autopilot_state(account, updated_at_ms=NOW * 1000)
            identity = store.database_identity
        before = path.read_bytes()
        witness = health() | {"database_identity": identity}
        recipient = ECC.generate(curve="Curve25519")
        payload = self.payload | {
            "operation": "palantir_bundle",
            "recipient": recipient.public_key().export_key(format="raw").hex(),
            "bundle_id": "f" * 32,
        }
        settings = {
            "BYBITSCANNER_PALANTIR_ENABLED": "1",
            "BYBITSCANNER_PALANTIR_AUDIENCE": AUDIENCE,
            "BYBITSCANNER_PALANTIR_ISSUER_PUBLIC":
                self.issuer.public_key().export_key(format="raw").hex(),
            "BYBITSCANNER_PALANTIR_RESPONDER_SEED": self.responder.seed.hex(),
            "BYBITSCANNER_PALANTIR_BUILD_SHA": BUILD,
            "BYBITSCANNER_PALANTIR_DATABASE_IDENTITY": identity,
            "BYBITSCANNER_PALANTIR_GITHUB_TOKEN": "x" * 40,
            "BYBITSCANNER_PAPER_DB": str(path),
        }
        requests_on_channel, posted = [], []

        def exchange(method, url, **kwargs):
            self.assertEqual(url, ISSUE_URL)
            self.assertFalse(kwargs["allow_redirects"])
            response = MagicMock()
            if method == "GET":
                body = [{"body": REQUEST_MARKER + wire.decode("ascii")}
                        for wire in requests_on_channel]
                response.status_code = 200
            else:
                self.assertEqual(method, "POST")
                body = kwargs["json"]["body"]
                self.assertTrue(body.startswith(RESPONSE_MARKER))
                posted.append(body[len(RESPONSE_MARKER):].encode("ascii"))
                body = {"id": len(posted), "body": body}
                response.status_code = 201
            response.__enter__.return_value = response
            response.iter_content.return_value = [json.dumps(body).encode("ascii")]
            return response

        session = SimpleNamespace(request=exchange, trust_env=True)
        args = dict(directory=self.directory, settings=settings,
                    clock=lambda: NOW, journal_factory=lambda _: self.journal(),
                    session_factory=lambda: nullcontext(session),
                    fetch={HEALTH: witness, NATIVE: snapshot()}.__getitem__)
        pages = []
        total = 1
        while len(pages) < total:
            page = len(pages)
            self.assertLess(page, protocol.BUNDLE_MAX_PAGES)
            wire = protocol.sign_request(
                payload | {"bundle_page": page, "request_id": "%032x" % (page + 1)},
                issuer_key=self.issuer, audience=AUDIENCE, now=NOW)
            requests_on_channel.append(wire)
            self.assertEqual(run_once(**args),
                             {"enabled": True, "observed": 1, "delivered": 1})
            self.assertEqual(len(posted), page + 1)
            self.assertTrue(hpke.is_envelope(posted[-1]))
            with self.assertRaises(ValueError):
                protocol.verify_response(
                    posted[-1], expected_request=wire,
                    issuer_public=self.issuer.public_key(),
                    responder_public=self.responder.public_key(), audience=AUDIENCE, now=NOW)
            opened = hpke.open_response(
                posted[-1], issuer_public=self.issuer.public_key(),
                responder_public=self.responder.public_key(),
                recipient_key=recipient, audience=AUDIENCE,
                expected_request_wire=wire, now=NOW)["snapshot"]
            self.assertEqual(opened["page"], page)
            if page == 0:
                total = opened["total"]
                self.assertGreaterEqual(total, 1)
                self.assertLessEqual(total, protocol.BUNDLE_MAX_PAGES)
            self.assertEqual(opened["total"], total)
            pages.append(opened)

        self.assertEqual(run_once(**args),
                         {"enabled": True, "observed": 0, "delivered": 0})
        self.assertEqual(len(posted), total)
        sources = protocol.merge_bundle_pages(pages)["sources"]
        self.assertEqual(tuple(sources), protocol.BUNDLE_SOURCES)
        self.assertEqual(sources["paper_activity"]["state"], "OBSERVED")
        self.assertEqual(sources["paper_activity"]["sample_count"], 0)
        self.assertEqual(sources["palantir_box_summary"]["state"], "OBSERVED")
        self.assertEqual(sources["palantir_box_summary"]["scanned_all_patterns"], 0)
        self.assertEqual(sources["palantir_pin_status"], {"state": "UNPROVEN"})
        native = sources["palantir_native_entry"]
        self.assertEqual(native["state"], "OBSERVED")
        self.assertEqual(native["top_counts"], {"window_unproven": 10})
        self.assertEqual(native["boundary_counts"], {"commit_quote_book_unavailable": 2})
        self.assertNotIn("SECRET", json.dumps(sources))
        self.assertNotIn(identity, json.dumps(sources))
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(session.trust_env)

    def test_real_local_snapshot_readers(self):
        from terminal.domain.models import TradingAccountId
        from terminal.persistence.sqlite_store import SQLiteStore
        from tools.palantir_snapshot_readers import (
            read_local_snapshot, _paper_activity_snapshot, _palantir_box_snapshot,
        )
        path = self.directory / "fixture.sqlite3"
        account = TradingAccountId("paper")
        with SQLiteStore.open(path) as store:
            store.initialize_robot_runtime_state(account, updated_at_ms=NOW * 1000)
            store.initialize_robot_autopilot_state(account, updated_at_ms=NOW * 1000)
            identity = store.database_identity
        before = path.read_bytes()
        witness = health() | {"database_identity": identity}
        args = dict(path=path, build_sha=BUILD, database_identity=identity,
                    fetch=lambda _: witness, clock=lambda: NOW)
        activity = read_local_snapshot(**args, reader=lambda store, now:
                                       _paper_activity_snapshot(store, now, BUILD))
        box = read_local_snapshot(**args, reader=lambda store, now:
                                  _palantir_box_snapshot(store, since_ms=now-86400000,
                                                         until_ms=now))
        self.assertEqual(activity["state"], "OBSERVED")
        self.assertEqual(activity["sample_count"], 0)
        self.assertEqual(box["state"], "OBSERVED")
        self.assertEqual(box["scanned_all_patterns"], 0)
        self.assertEqual(path.read_bytes(), before)
        responses = iter([witness, witness | {"process_instance_id": "changed"}])
        self.assertEqual(read_local_snapshot(
            **(args | {"fetch": lambda _: next(responses)}),
            reader=lambda store, now: _paper_activity_snapshot(store, now, BUILD)),
            {"state": "UNKNOWN"})

    def test_local_snapshot_rejects_wrong_identity(self):
        from tools.palantir_snapshot_readers import read_local_snapshot
        path = self.directory / "fixture.sqlite3"
        path.touch()
        result = read_local_snapshot(
            path=path, build_sha=BUILD, database_identity=DATABASE,
            fetch=lambda _: health() | {"database_identity": "f" * 64},
            clock=lambda: NOW,
            reader=lambda *_: self.fail("unexpected database read"))
        self.assertEqual(result, {"state": "UNKNOWN"})
        self.assertEqual(path.stat().st_size, 0)

    def test_disabled_and_vps_audience_do_not_access_anything(self):
        def forbidden(*args, **kwargs):
            self.fail("disabled or wrong target accessed host")
        self.assertEqual(run_once(directory=self.directory, settings={}, session_factory=forbidden),
                         {"enabled":False,"observed":0,"delivered":0})
        with self.assertRaises(ValueError):
            run_once(directory=self.directory, settings={
                "BYBITSCANNER_PALANTIR_ENABLED":"1","BYBITSCANNER_PALANTIR_AUDIENCE":VPS_AUDIENCE},
                session_factory=forbidden)

# This covers the platform boundary, not just a mocked ACL check. It changes
# only the ACL of a temporary directory created by this test.
@unittest.skipUnless(os.name == "nt", "requires actual Windows NTFS and ACLs")
class RealWindowsAclTests(unittest.TestCase):
    def set_acl(self, directory, *, public=False):
        script = """
$ErrorActionPreference='Stop'
$p=$env:PALANTIR_TEST_PATH
$sid=[System.Security.Principal.WindowsIdentity]::GetCurrent().User
$a=[System.Security.AccessControl.DirectorySecurity]::new()
$a.SetOwner($sid)
$a.SetAccessRuleProtection($true,$false)
$r=[System.Security.AccessControl.FileSystemAccessRule]::new($sid,'FullControl','ContainerInherit,ObjectInherit','None','Allow')
$a.AddAccessRule($r)
if ($env:PALANTIR_TEST_PUBLIC -eq '1') {
  $everyone=[System.Security.Principal.SecurityIdentifier]::new('S-1-1-0')
  $a.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new($everyone,'ReadAndExecute','Allow'))
}
[System.IO.DirectoryInfo]::new($p).SetAccessControl($a)
"""
        root = os.environ["SystemRoot"]
        result = subprocess.run(
            [str(Path(root)/"System32/WindowsPowerShell/v1.0/powershell.exe"),
             "-NoProfile", "-NonInteractive", "-Command", script],
            env={**os.environ, "PALANTIR_TEST_PATH": str(directory),
                 "PALANTIR_TEST_PUBLIC": "1" if public else "0"},
            capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))

    def test_owner_private_ntfs_receipt_and_public_acl_refused(self):
        with tempfile.TemporaryDirectory() as name:
            parent = Path(name)
            self.set_acl(parent)
            path = parent / "journal"
            path.mkdir()
            self.set_acl(path)
            check_private(path, True)
            journal = WindowsJournal(path)
            journal.initialize()
            with journal._lock():
                self.assertEqual(journal._conn.execute("PRAGMA synchronous").fetchone(), (3,))
                self.assertEqual(journal._load()["entries"], {})
            self.set_acl(path, public=True)
            with self.assertRaisesRegex(ValueError, "stage 25"):
                with journal._lock():
                    self.fail("public directory opened")


if __name__ == "__main__":
    unittest.main()
