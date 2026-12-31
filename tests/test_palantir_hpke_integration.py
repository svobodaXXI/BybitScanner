"""Sealed-channel integration: journal, transport and Windows Palantir adapter."""
import json
import tempfile
import unittest
from pathlib import Path

from Crypto.PublicKey import ECC

from tools import github_diagnostic_protocol as protocol
from tools.github_diagnostic_issuer import make_request
from tools.github_diagnostic_transport import (
    GitHubDiagnosticTransport, REQUEST_MARKER)
from tools import palantir_hpke_envelope as hpke
from tools import windows_palantir


AUDIENCE = "a" * 32
NOW = 1_800_000_000
BASE = {"request_id": "b" * 32, "issued_at": NOW, "expires_at": NOW + 60}
SNAPSHOT = {
    "state": "OBSERVED", "pattern": "IKIGAI_BOX",
    "scanned_all_patterns": 2, "counts": {"APPROVED": 1},
    "admission": {"scope": "IKIGAI_BOX_ALL_MODES_SAMPLED_PAPER_AUTO_WAIT",
                  "sample_count": 1, "truncated": False,
                  "wait_reasons": {"SYMBOL_OWNED": 1}}}
RECIPIENT_SEED = bytes(range(32)).hex()
NO_NETWORK = lambda url: (_ for _ in ()).throw(AssertionError("unexpected network"))


class _FakeResponse:
    def __init__(self, payload, status):
        self.status_code = status
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def iter_content(self, chunk_size):
        yield json.dumps(self._payload).encode("ascii")


class _SealedChannelTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.journal = windows_palantir.WindowsJournal(
            Path(self.temp.name), private=lambda *args, **kwargs: None)
        self.journal.initialize()
        self.issuer = ECC.generate(curve="Ed25519")
        self.responder = ECC.generate(curve="Ed25519")
        self.recipient_key = hpke.recipient_key_from_seed(RECIPIENT_SEED)
        self.recipient_hex = self.recipient_key.public_key().export_key(format="raw").hex()
        self.public = {"audience": AUDIENCE,
                       "issuer_public": self.issuer.public_key().export_key(format="raw").hex(),
                       "responder_public": self.responder.public_key().export_key(format="raw").hex()}
        self.posted = []

    def _request_wire(self, *, recipient=True, request_id="b" * 32):
        request = {**BASE, "request_id": request_id,
                   "operation": "palantir_box_summary"}
        if recipient:
            request["recipient"] = self.recipient_hex
        return make_request(self.public, request,
                            self.issuer.seed.hex(), NOW + 1)

    def _transport(self, ack=True, wires=()):
        def fake_request(*args, **kwargs):
            if args[0] == "POST":
                return _FakeResponse({"id": 1, "body": kwargs["json"]["body"]}, 201)
            return _FakeResponse(
                [{"body": REQUEST_MARKER + wire.decode("ascii")}
                 for wire in wires], 200)

        transport = GitHubDiagnosticTransport(request=fake_request, token="x" * 40)

        original_post = transport.post

        def posting(request, response):
            result = original_post(request, response)
            if result is True:
                self.posted.append((request, response))
            return ack and result

        transport.post = posting
        return transport

    def _process(self, wire):
        return self.journal.process(
            wire, issuer_public=self.issuer.public_key(),
            responder_key=self.responder, audience=AUDIENCE,
            clock=lambda: NOW + 2, fetch=NO_NETWORK,
            palantir_box_summary=lambda: SNAPSHOT)

    def _stored_response(self, rid="b" * 32):
        with self.journal._lock():
            state = self.journal._load()
            return bytes.fromhex(state["entries"][rid]["response"])

    def test_sealed_roundtrip_through_journal_and_windows_unseal(self):
        wire = self._request_wire()
        transport = self._transport(wires=(wire,))
        report = self.journal.run_once(
            enabled=True, issuer_public=self.issuer.public_key(),
            responder_key=self.responder, audience=AUDIENCE,
            clock=lambda: NOW + 3, fetch=NO_NETWORK, transport=transport,
            palantir_box_summary=lambda: SNAPSHOT)
        self.assertEqual(report, {"enabled": True, "observed": 1, "delivered": 1})
        stored = self._stored_response()
        self.assertTrue(hpke.is_envelope(stored))
        self.assertNotIn(b"IKIGAI_BOX", stored)
        self.assertNotIn(b"snapshot", stored)
        opened = windows_palantir.unseal_reply(
            stored, issuer_public=self.issuer.public_key(),
            responder_public=self.responder.public_key(),
            recipient_seed=RECIPIENT_SEED, audience=AUDIENCE,
            expected_request_wire=wire, now=NOW + 3)
        self.assertEqual(opened, {"observed_at": NOW + 3, "snapshot": SNAPSHOT})

    def test_retry_after_ttl_still_verifies_at_observation_time(self):
        wire = self._request_wire()
        self._process(wire)
        transport = self._transport(ack=False)
        # An unproven ACK leaves the exact sealed bytes pending.
        with self.assertRaises(ValueError):
            self.journal.deliver_pending(
                issuer_public=self.issuer.public_key(),
                responder_public=self.responder.public_key(), audience=AUDIENCE,
                clock=lambda: NOW + 3, post=transport.post)
        with self.journal._lock():
            self.assertFalse(self.journal._load()["entries"]["b" * 32]["delivered"])
        # Long after request expiry the exact sealed bytes remain deliverable:
        # historical verification happens at the recorded observation time.
        late = self._transport(ack=True)
        delivered = self.journal.deliver_pending(
            issuer_public=self.issuer.public_key(),
            responder_public=self.responder.public_key(), audience=AUDIENCE,
            clock=lambda: NOW + BASE["expires_at"] + 3_600, post=late.post)
        self.assertEqual(delivered, 1)
        # The recipient opens the exact delivered bytes at request-valid time.
        opened = windows_palantir.unseal_reply(
            self._stored_response(), issuer_public=self.issuer.public_key(),
            responder_public=self.responder.public_key(),
            recipient_seed=RECIPIENT_SEED, audience=AUDIENCE,
            expected_request_wire=wire, now=NOW + 3)
        self.assertEqual(opened["snapshot"], SNAPSHOT)

    def test_fail_closed_on_tampered_stored_receipt(self):
        wire = self._request_wire()
        self._process(wire)
        with self.journal._lock():
            state = self.journal._load()
            entry = state["entries"]["b" * 32]
            raw = bytearray.fromhex(entry["response"])
            raw[100] ^= 1
            entry["response"] = raw.hex()
            self.journal._save_state(state)
        with self.assertRaises(ValueError):
            self.journal.deliver_pending(
                issuer_public=self.issuer.public_key(),
                responder_public=self.responder.public_key(), audience=AUDIENCE,
                clock=lambda: NOW + 3, post=lambda request, response: True)
        with self.assertRaises(ValueError):
            windows_palantir.unseal_reply(
                self._stored_response(), issuer_public=self.issuer.public_key(),
                responder_public=self.responder.public_key(),
                recipient_seed=RECIPIENT_SEED, audience=AUDIENCE,
                expected_request_wire=wire, now=NOW + 3)

    def test_transport_rejects_plaintext_for_recipient_bound_request(self):
        wire = self._request_wire()
        plain = protocol.process_request(
            wire, issuer_public=self.issuer.public_key(),
            responder_key=self.responder, audience=AUDIENCE,
            clock=lambda: NOW + 2, fetch=NO_NETWORK, reserve=lambda rid, digest: True,
            palantir_box_summary=lambda: SNAPSHOT)
        transport = GitHubDiagnosticTransport(
            request=lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("network must not be touched")),
            token="x" * 40)
        with self.assertRaises(ValueError):
            transport.post(wire, plain)

    def test_transport_posts_sealed_envelope_for_bound_request(self):
        wire = self._request_wire()
        sealed = self._process(wire)
        transport = self._transport()
        self.assertTrue(transport.post(wire, sealed))

    def test_v1_request_keeps_plaintext_receipt_path(self):
        wire = self._request_wire(recipient=False)
        receipt = self._process(wire)
        self.assertFalse(hpke.is_envelope(receipt))
        self.assertIn(b"snapshot", receipt)
        verified = protocol.verify_response(
            receipt, expected_request=wire, issuer_public=self.issuer.public_key(),
            responder_public=self.responder.public_key(), audience=AUDIENCE,
            now=NOW + 3)
        self.assertEqual(verified, SNAPSHOT)


if __name__ == "__main__":
    unittest.main()
