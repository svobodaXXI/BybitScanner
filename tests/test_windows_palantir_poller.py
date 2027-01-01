import base64
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET

from Crypto.Signature import eddsa
from tools import windows_palantir_poller as p

SEED = bytes(range(32))
TOKEN = "github_pat_" + "X" * 50
PUBLIC = eddsa.import_private_key(SEED).public_key().export_key(format="raw").hex()


class PollerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "journal").mkdir()
        (self.root / "journal/diagnostic-receipts.sqlite3").touch()
        self.put("public.json", json.dumps({"audience": "1" * 32,
                 "issuer_public": "2" * 64, "responder_public": PUBLIC}).encode())
        self.put("runtime-pin.json", json.dumps({"build_sha": "3" * 40,
                 "database_identity": "4" * 64}).encode())
        self.put("responder.dpapi", base64.b64encode(b"fake seed ciphertext"))
        self.put(p.TOKEN_NAME, b"fake token ciphertext")
        self.checked = []

    def put(self, name, data):
        (self.root / name).write_bytes(data)

    def private(self, path, directory=False):
        self.checked.append(path.name)

    def decrypt(self, data):
        return {b"fake seed ciphertext": SEED.hex().encode("utf-16-le"),
                b"fake token ciphertext": TOKEN.encode()}[data]

    def load(self, root):
        return p.load_settings(root, private=self.private, decrypt=self.decrypt)

    def test_existing_pin_and_seed_reused_no_inherited_environment(self):
        values = self.load(self.root)
        self.assertEqual(values["BYBITSCANNER_PALANTIR_RESPONDER_SEED"], SEED.hex())
        self.assertEqual(values["BYBITSCANNER_PALANTIR_GITHUB_TOKEN"], TOKEN)
        self.assertEqual(values["BYBITSCANNER_PALANTIR_BUILD_SHA"], "3" * 40)
        self.assertIn("journal", self.checked)
        self.assertIn(p.TOKEN_NAME, self.checked)
        calls = []
        p.poll(self.root, loader=self.load,
               runner=lambda **kw: calls.append(kw) or {"enabled": True})
        self.assertEqual(calls, [{"directory": self.root / "journal", "settings": values}])

    def test_mismatch_and_missing_token_never_poll(self):
        self.put("public.json", json.dumps({"audience": "1" * 32,
                 "issuer_public": "2" * 64, "responder_public": "a" * 64}).encode())
        with self.assertRaises(ValueError):
            p.poll(self.root, loader=self.load, runner=lambda **kw: self.fail("polled"))
        self.put("public.json", json.dumps({"audience": "1" * 32,
                 "issuer_public": "2" * 64, "responder_public": PUBLIC}).encode())
        (self.root / p.TOKEN_NAME).unlink()
        with self.assertRaises(FileNotFoundError):
            p.poll(self.root, loader=self.load, runner=lambda **kw: self.fail("polled"))

    def test_acl_failure_precedes_secret_read(self):
        def deny(*args):
            raise ValueError("unproven private ACL")
        with self.assertRaises(ValueError):
            p.load_settings(self.root, private=deny,
                            decrypt=lambda _: self.fail("decrypted"))

    def test_token_not_written_in_plaintext_or_replaced(self):
        path = self.root / p.TOKEN_NAME
        path.unlink()
        p.provision_token(self.root, TOKEN, private=self.private,
                          protect=lambda data, **kw: b"encrypted")
        self.assertEqual(path.read_bytes(), b"encrypted")
        with self.assertRaises(FileExistsError):
            p.provision_token(self.root, TOKEN, private=self.private,
                              protect=lambda data, **kw: b"new")
        self.assertEqual(path.read_bytes(), b"encrypted")

    def test_hex_dpapi_legacy_seed_format(self):
        self.assertEqual(p._seed_ciphertext(b"0102aF"), b"\x01\x02\xaf")
        self.assertEqual(p._seed_ciphertext("0102aF".encode("utf-16")), b"\x01\x02\xaf")
        self.assertEqual(p._seed_hex(SEED), SEED.hex())

    def test_task_is_demand_only_and_serial(self):
        xml = p.task_xml(self.root / "pythonw.exe", self.root, self.root,
                         "S-1-5-21-1-2-3-1001")
        ns = {"t": p.NS}
        task = ET.fromstring(xml)
        value = lambda path: task.findtext(path, namespaces=ns)
        self.assertEqual(value("t:Principals/t:Principal/t:LogonType"), "InteractiveToken")
        self.assertEqual(value("t:Principals/t:Principal/t:RunLevel"), "LeastPrivilege")
        self.assertEqual(value("t:Settings/t:MultipleInstancesPolicy"), "IgnoreNew")
        self.assertEqual(value("t:Settings/t:ExecutionTimeLimit"), "PT0S")
        self.assertEqual(value("t:Settings/t:RestartOnFailure/t:Count"), "3")
        self.assertIsNone(task.find("t:Triggers", ns))
        self.assertIn("--serve", value("t:Actions/t:Exec/t:Arguments"))
        self.assertIn("windows_palantir_poller", value("t:Actions/t:Exec/t:Arguments"))
        self.assertNotIn(TOKEN, xml)
        self.assertNotIn(SEED.hex(), xml)

    def test_worker_recovers_later_poll_without_replaying(self):
        events = []
        calls = []
        def runner(root):
            calls.append(root)
            if len(calls) == 1:
                raise OSError("network down")
        def sleep(seconds):
            self.assertEqual(seconds, 30)
            if len(calls) == 2:
                raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            p.serve(self.root, runner=runner,
                    heartbeat=lambda root, status: events.append(status), sleep=sleep)
        self.assertEqual(events, ["POLLING", "POLL_FAILED", "POLLING", "POLL_OK"])
        self.assertEqual(calls, [self.root, self.root])

    def test_local_heartbeat_contains_only_state_and_time(self):
        p.write_status(self.root, "POLL_FAILED", private=self.private, clock=lambda: 123)
        p.write_status(self.root, "POLL_OK", private=self.private, clock=lambda: 124)
        self.assertEqual(json.loads((self.root / "poller-status.json").read_bytes()),
                         {"state": "POLL_OK", "observed_at": 124})


@unittest.skipUnless(os.name == "nt", "requires Windows DPAPI and Task Scheduler")
class WindowsTests(unittest.TestCase):
    def test_real_current_user_dpapi_roundtrip_and_corruption(self):
        encrypted = p.dpapi(TOKEN.encode(), protect=True)
        self.assertNotIn(TOKEN.encode(), encrypted)
        self.assertEqual(p.dpapi(encrypted), TOKEN.encode())
        with self.assertRaises(ValueError):
            p.dpapi(encrypted[:len(encrypted) // 2])

    def test_task_xml_parses_without_registration(self):
        # COM NewTask creates only an in-memory definition. Never register or run a task.
        script = """
$ErrorActionPreference='Stop'
$service = New-Object -ComObject 'Schedule.Service'
$service.Connect()
$definition = $service.NewTask(0)
$definition.XmlText = [Console]::In.ReadToEnd()
if ($definition.Settings.MultipleInstances -ne 2) { throw 'not IgnoreNew' }
if ($definition.Principal.LogonType -ne 3) { throw 'not InteractiveToken' }
if ($definition.Triggers.Count -ne 0) { throw 'unexpected trigger' }
"""
        ps = str(Path(os.environ["SystemRoot"]) /
                 "System32/WindowsPowerShell/v1.0/powershell.exe")
        sid = subprocess.check_output([ps, "-NoProfile", "-NonInteractive", "-Command",
                 "[Security.Principal.WindowsIdentity]::GetCurrent().User.Value"],
                 text=True, timeout=15).strip()
        root = Path(__file__).absolute().parents[1]
        xml = p.task_xml(root / "pythonw.exe", root, root, sid)
        completed = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command", script],
                                   input=xml, text=True, capture_output=True, timeout=30)
        self.assertEqual(completed.returncode, 0, completed.stderr)


if __name__ == "__main__":
    unittest.main()
