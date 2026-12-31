"""Bounded full-bundle transfer through the sealed diagnostic channel."""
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
BUNDLE_ID = "f" * 32
OTHER_BUNDLE_ID = "9" * 32
RECIPIENT_SEED = bytes(range(32)).hex()
OBSERVED_AT = NOW + 2
NO_NETWORK = lambda url: (_ for _ in ()).throw(AssertionError("unexpected network"))


def _paper_activity(build="a"):
    counts = dict.fromkeys(protocol._ACTIVITY_COUNTS, 0)
    counts.update(paper_auto_allow=3, paper_auto_wait=2, wait_symbol_owned=2,
                  approved_candidates=5, entries=1, open_positions=1)
    stages = dict.fromkeys(protocol.NATIVE_STAGE_COUNTS, 0)
    stages.update(selector_exception=1, eligible=4, actionable=2)
    until_ms = OBSERVED_AT * 1000
    return {"state": "OBSERVED", "build_sha": build * 40,
            "since_ms": until_ms - protocol.ACTIVITY_WINDOW_MS, "until_ms": until_ms,
            "sample_count": 5, "truncated": False, **counts,
            "native_stages": {"state": "OBSERVED", "since_ms": until_ms - 60_000,
                              "until_ms": until_ms, "sample_count": 4, "counts": stages}}


def _box_summary():
    return {"state": "OBSERVED", "pattern": "IKIGAI_BOX",
            "scanned_all_patterns": 2, "counts": {"APPROVED": 1, "WAITING_BREAKOUT": 1},
            "admission": {"scope": "IKIGAI_BOX_ALL_MODES_SAMPLED_PAPER_AUTO_WAIT",
                          "sample_count": 2, "truncated": False,
                          "wait_reasons": {"SYMBOL_OWNED": 1}}}


def _pin_status():
    return {"state": "MATCHED"}


def _native_entry():
    end_ms = OBSERVED_AT * 1000 - 1000
    top = dict.fromkeys(sorted(protocol.NATIVE_ENTRY_REASONS)[:6], 1)
    boundary = dict.fromkeys(sorted(protocol.NATIVE_QUOTE_REASONS)[:4], 1)
    return {"state": "OBSERVED", "build_sha": "a" * 40,
            "start_ms": end_ms - 120_000, "end_ms": end_ms,
            "completed_intervals": 4, "gaps": 0, "top_counts": top,
            "boundary_counts": boundary, "other_top_count": 2,
            "other_boundary_count": 1, "unattributed": 0, "limited": False}


def _readers():
    return dict(paper_activity=lambda: _paper_activity(),
                palantir_box_summary=_box_summary,
                palantir_pin_status=_pin_status, native_entry=_native_entry)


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


class BundleContractTests(unittest.TestCase):
    def test_split_pages_fit_bound_and_merge_recovers_full_bundle(self):
        bundle = protocol.assemble_bundle(**_readers())
        pages = protocol.split_bundle(bundle, bundle_id=BUNDLE_ID)
        self.assertGreaterEqual(len(pages), 2)
        self.assertLessEqual(len(pages), protocol.BUNDLE_MAX_PAGES)
        digest = protocol.bundle_digest(bundle)
        for page in pages:
            self.assertLessEqual(len(protocol._canonical(page)),
                                 protocol.BUNDLE_MAX_PAGE)
            self.assertEqual(page["bundle"], {"id": BUNDLE_ID, "digest": digest})
        self.assertEqual([page["page"] for page in pages], list(range(len(pages))))
        merged = protocol.merge_bundle_pages(pages)
        self.assertEqual(merged["sources"], bundle["sources"])
        self.assertEqual(list(merged["sources"]), list(protocol.BUNDLE_SOURCES))
        self.assertEqual(merged["bundle"], {"id": BUNDLE_ID, "digest": digest})

    def test_merge_rejects_changed_content_with_original_digest(self):
        bundle = protocol.assemble_bundle(**_readers())
        pages = protocol.split_bundle(bundle, bundle_id=BUNDLE_ID)
        for page in pages:
            if "paper_activity" in page["sources"]:
                page["sources"]["paper_activity"]["entries"] += 1
        with self.assertRaisesRegex(ValueError, "bundle digest mismatch"):
            protocol.merge_bundle_pages(pages)

    def test_split_rejects_overlimit_source_instead_of_truncating(self):
        huge_native = _native_entry()
        huge_native["top_counts"] = dict.fromkeys(protocol.NATIVE_ENTRY_REASONS, 10_000_000)
        bundle = protocol.assemble_bundle(
            paper_activity=lambda: _paper_activity(),
            palantir_box_summary=_box_summary, palantir_pin_status=_pin_status,
            native_entry=lambda: huge_native)
        with self.assertRaises(ValueError):
            protocol.split_bundle(bundle, bundle_id=BUNDLE_ID)

    def test_merge_rejects_mixing_bundles_and_observations(self):
        bundle = protocol.assemble_bundle(**_readers())
        pages = protocol.split_bundle(bundle, bundle_id=BUNDLE_ID)
        other = protocol.assemble_bundle(
            paper_activity=lambda: _paper_activity(build="c"),
            palantir_box_summary=_box_summary, palantir_pin_status=_pin_status,
            native_entry=_native_entry)
        other_pages = protocol.split_bundle(other, bundle_id=OTHER_BUNDLE_ID)
        with self.assertRaises(ValueError):
            protocol.merge_bundle_pages([pages[0], other_pages[-1]])
        reobserved = protocol.split_bundle(other, bundle_id=BUNDLE_ID)
        with self.assertRaises(ValueError):
            protocol.merge_bundle_pages([pages[0], reobserved[-1]])
        with self.assertRaises(ValueError):
            protocol.merge_bundle_pages(pages + [pages[-1]])
        with self.assertRaises(ValueError):
            protocol.merge_bundle_pages(pages[:-1])
        inconsistent = [dict(page, total=page["total"] + 1) for page in pages]
        with self.assertRaises(ValueError):
            protocol.merge_bundle_pages(inconsistent)

    def test_bundle_requires_recipient_identity_and_page_bounds(self):
        issuer = ECC.generate(curve="Ed25519")
        responder = ECC.generate(curve="Ed25519")
        public = {"audience": AUDIENCE,
                  "issuer_public": issuer.public_key().export_key(format="raw").hex(),
                  "responder_public": responder.public_key().export_key(format="raw").hex()}
        recipient_hex = hpke.recipient_key_from_seed(RECIPIENT_SEED).public_key().export_key(format="raw").hex()
        with self.assertRaises(ValueError):
            make_request({**public}, {**BASE, "operation": "palantir_bundle"},
                         issuer.seed.hex(), NOW + 1)
        with self.assertRaises(ValueError):
            make_request({**public}, {**BASE, "operation": "palantir_bundle",
                                      "recipient": recipient_hex},
                         issuer.seed.hex(), NOW + 1)
        for bad_page in (-1, protocol.BUNDLE_MAX_PAGES, "0"):
            with self.subTest(bad_page=bad_page):
                with self.assertRaises(ValueError):
                    make_request({**public},
                                 {**BASE, "operation": "palantir_bundle",
                                  "recipient": recipient_hex,
                                  "bundle_id": BUNDLE_ID, "bundle_page": bad_page},
                                 issuer.seed.hex(), NOW + 1)
        with self.assertRaises(ValueError):
            make_request({**public},
                         {**BASE, "operation": "palantir_box_summary",
                          "bundle_id": BUNDLE_ID},
                         issuer.seed.hex(), NOW + 1)
        wire = make_request(
            {**public}, {**BASE, "operation": "palantir_bundle",
                         "recipient": recipient_hex, "bundle_id": BUNDLE_ID,
                         "bundle_page": 1}, issuer.seed.hex(), NOW + 1)
        request = protocol._verify("request", wire, issuer.public_key())
        self.assertEqual(request["bundle_page"], 1)

    def test_verify_response_rejects_plaintext_for_recipient_bound_request(self):
        issuer = ECC.generate(curve="Ed25519")
        responder = ECC.generate(curve="Ed25519")
        recipient = hpke.recipient_key_from_seed(RECIPIENT_SEED)
        public = {"audience": AUDIENCE,
                  "issuer_public": issuer.public_key().export_key(format="raw").hex(),
                  "responder_public": responder.public_key().export_key(format="raw").hex()}
        wire = make_request(
            {**public}, {**BASE, "operation": "palantir_box_summary",
                         "recipient": recipient.public_key().export_key(format="raw").hex()},
            issuer.seed.hex(), NOW + 1)
        plain = protocol.process_request(
            wire, issuer_public=issuer.public_key(), responder_key=responder,
            audience=AUDIENCE, clock=lambda: OBSERVED_AT, fetch=NO_NETWORK,
            reserve=lambda rid, digest: True, palantir_box_summary=_box_summary)
        with self.assertRaises(ValueError):
            protocol.verify_response(
                plain, expected_request=wire, issuer_public=issuer.public_key(),
                responder_public=responder.public_key(), audience=AUDIENCE,
                now=OBSERVED_AT + 1)


class BundleChannelTests(unittest.TestCase):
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
        self.calls = {"paper_activity": 0, "palantir_box_summary": 0,
                      "palantir_pin_status": 0, "palantir_native_entry": 0}

    def _counting_readers(self, drift=False):
        def counted(name, factory):
            def reader():
                self.calls[name] += 1
                return factory() if not (drift and self.calls[name] > 1) else None
            return reader
        return dict(
            paper_activity=counted("paper_activity", lambda: _paper_activity()),
            palantir_box_summary=counted("palantir_box_summary", _box_summary),
            palantir_pin_status=counted("palantir_pin_status", _pin_status),
            native_entry=counted("palantir_native_entry", _native_entry))

    def _bundle_wire(self, page, request_id, bundle_id=BUNDLE_ID):
        return make_request(
            self.public, {**BASE, "request_id": request_id,
                          "operation": "palantir_bundle", "bundle_page": page,
                          "bundle_id": bundle_id, "recipient": self.recipient_hex},
            self.issuer.seed.hex(), NOW + 1)

    def _transport(self, wires):
        def fake_request(*args, **kwargs):
            if args[0] == "POST":
                return _FakeResponse({"id": 1, "body": kwargs["json"]["body"]}, 201)
            return _FakeResponse(
                [{"body": REQUEST_MARKER + wire.decode("ascii")}
                 for wire in wires], 200)
        return GitHubDiagnosticTransport(request=fake_request, token="x" * 40)

    def _unseal(self, rid, wire):
        with self.journal._lock():
            state = self.journal._load()
            receipt = bytes.fromhex(state["entries"][rid]["response"])
        return windows_palantir.unseal_reply(
            receipt, issuer_public=self.issuer.public_key(),
            responder_public=self.responder.public_key(),
            recipient_seed=RECIPIENT_SEED, audience=AUDIENCE,
            expected_request_wire=wire, now=OBSERVED_AT + 1)["snapshot"]

    def test_bundle_reserves_before_observation_and_never_reobserves(self):
        rid = "b" * 32
        wire = self._bundle_wire(0, rid)
        calls = []

        def reader():
            with self.journal._lock():
                entry = self.journal._load()["entries"][rid]
                self.assertIsNone(entry["response"])
            calls.append(rid)
            raise ValueError("reader failed")

        readers = _readers()
        readers["paper_activity"] = reader
        for _ in range(2):
            with self.assertRaises(ValueError):
                self.journal.process(
                    wire, issuer_public=self.issuer.public_key(),
                    responder_key=self.responder, audience=AUDIENCE,
                    clock=lambda: OBSERVED_AT, fetch=NO_NETWORK,
                    **readers)
        self.assertEqual(calls, [rid])

    def test_vps_bundle_cannot_bypass_native_audience(self):
        wire = self._bundle_wire(0, "b" * 32)
        request = protocol._verify(
            "request", wire, self.issuer.public_key())
        request["audience"] = protocol.VPS_DIAGNOSTIC_AUDIENCE
        with self.assertRaisesRegex(ValueError, "separate PC audience required"):
            protocol._request(
                request, protocol.VPS_DIAGNOSTIC_AUDIENCE, OBSERVED_AT)

    def test_bundle_rejects_competing_collection(self):
        wire = self._bundle_wire(0, "b" * 32)
        competing = self._bundle_wire(0, "c" * 32)
        readers = self._counting_readers()
        original = readers["paper_activity"]

        def process(request):
            return self.journal.process(
                request, issuer_public=self.issuer.public_key(),
                responder_key=self.responder, audience=AUDIENCE,
                clock=lambda: OBSERVED_AT, fetch=NO_NETWORK,
                **readers)

        def reader():
            with self.assertRaisesRegex(ValueError, "bundle collection already reserved"):
                process(competing)
            return original()

        readers["paper_activity"] = reader
        self.assertTrue(hpke.is_envelope(process(wire)))
        self.assertEqual(list(self.calls.values()), [1, 1, 1, 1])

    def test_bundle_rejects_other_recipient(self):
        readers = self._counting_readers()
        wire = self._bundle_wire(0, "b" * 32)

        def process(request):
            return self.journal.process(
                request, issuer_public=self.issuer.public_key(),
                responder_key=self.responder, audience=AUDIENCE,
                clock=lambda: OBSERVED_AT, fetch=NO_NETWORK,
                **readers)

        process(wire)
        self.recipient_hex = ECC.generate(
            curve="Curve25519").public_key().export_key(format="raw").hex()
        foreign = self._bundle_wire(0, "c" * 32)
        with self.assertRaisesRegex(ValueError, "bundle ownership mismatch"):
            process(foreign)
        self.assertEqual(list(self.calls.values()), [1, 1, 1, 1])

    def test_single_collection_pages_consistent_despite_source_drift(self):
        # Second page arrives after the sources would return different data:
        # both pages must still come from the one snapshot actually assembled.
        readers = self._counting_readers()
        wire0 = self._bundle_wire(0, "b" * 32)
        receipt0 = self.journal.process(
            wire0, issuer_public=self.issuer.public_key(),
            responder_key=self.responder, audience=AUDIENCE,
            clock=lambda: OBSERVED_AT, fetch=NO_NETWORK, **readers)
        self.assertTrue(hpke.is_envelope(receipt0))
        self.assertEqual(sum(self.calls.values()), 4)
        with self.journal._lock():
            state = self.journal._load()
            bundle_set = state["bundles"][BUNDLE_ID]
        total = len(bundle_set["pages"])
        self.assertGreaterEqual(total, 2)
        changed = dict(_readers())
        changed["paper_activity"] = lambda: _paper_activity(build="c")
        wire1 = self._bundle_wire(total - 1, "c" * 32)
        receipt1 = self.journal.process(
            wire1, issuer_public=self.issuer.public_key(),
            responder_key=self.responder, audience=AUDIENCE,
            clock=lambda: OBSERVED_AT, fetch=NO_NETWORK, **changed)
        self.assertTrue(hpke.is_envelope(receipt1))
        # Readers were not re-run for the second page: still exactly one call each.
        self.assertEqual(sum(self.calls.values()), 4)
        page0 = self._unseal("b" * 32, wire0)
        page_last = self._unseal("c" * 32, wire1)
        self.assertEqual(page0, bundle_set["pages"][0])
        self.assertEqual(page_last, bundle_set["pages"][total - 1])
        self.assertEqual(page0["bundle"], page_last["bundle"])
        self.assertEqual(page0["bundle"]["digest"], page_last["bundle"]["digest"])

    def test_run_once_delivers_all_pages_and_recovers_full_bundle(self):
        bundle = protocol.assemble_bundle(**_readers())
        total = len(protocol.split_bundle(bundle, bundle_id=BUNDLE_ID))
        wires = [self._bundle_wire(page, "%02x" % (page + 16) * 16)
                 for page in range(total)]
        transport = self._transport(wires)
        delivered = 0
        for _ in wires:
            report = self.journal.run_once(
                enabled=True, issuer_public=self.issuer.public_key(),
                responder_key=self.responder, audience=AUDIENCE,
                clock=lambda: OBSERVED_AT + 1, fetch=NO_NETWORK,
                transport=transport, **self._counting_readers())
            self.assertEqual(report["observed"], 1)
            delivered += report["delivered"]
        self.assertEqual(delivered, total)
        # One collection for the whole bundle, not per page.
        self.assertEqual(sum(self.calls.values()), 4)
        pages = [self._unseal("%02x" % (page + 16) * 16, wire)
                 for page, wire in enumerate(wires)]
        recovered = protocol.merge_bundle_pages(pages)
        self.assertEqual(recovered["sources"], bundle["sources"])
        self.assertEqual(recovered["bundle"]["digest"],
                         protocol.bundle_digest(bundle))
        self.assertNotIn("SECRET", json.dumps(recovered))

    def test_mixed_bundle_pages_fail_recovery(self):
        readers = self._counting_readers()
        wire0 = self._bundle_wire(0, "b" * 32)
        self.journal.process(wire0, issuer_public=self.issuer.public_key(),
                             responder_key=self.responder, audience=AUDIENCE,
                             clock=lambda: OBSERVED_AT, fetch=NO_NETWORK, **readers)
        other_bundle = protocol.assemble_bundle(**_readers())
        with self.journal._lock():
            state = self.journal._load()
            state["bundles"][OTHER_BUNDLE_ID] = {
                "digest": protocol.bundle_digest(other_bundle),
                "pages": protocol.split_bundle(other_bundle, bundle_id=OTHER_BUNDLE_ID),
                "expires_at": BASE["expires_at"],
                "recipient": self.recipient_hex,
                "audience": AUDIENCE}
            self.journal._save_state(state)
        wire1 = self._bundle_wire(0, "c" * 32, bundle_id=OTHER_BUNDLE_ID)
        self.journal.process(wire1, issuer_public=self.issuer.public_key(),
                             responder_key=self.responder, audience=AUDIENCE,
                             clock=lambda: OBSERVED_AT, fetch=NO_NETWORK, **readers)
        page_a = self._unseal("b" * 32, wire0)
        page_b = self._unseal("c" * 32, wire1)
        with self.assertRaises(ValueError):
            protocol.merge_bundle_pages([page_a, page_b])

    def test_bundle_rejects_source_with_secrets(self):
        def leaky_activity():
            raw = _paper_activity()
            raw["secret_token"] = "DO_NOT_LEAK"
            return raw
        wire = self._bundle_wire(0, "e" * 32)
        with self.assertRaises(ValueError):
            self.journal.process(
                wire, issuer_public=self.issuer.public_key(),
                responder_key=self.responder, audience=AUDIENCE,
                clock=lambda: OBSERVED_AT, fetch=NO_NETWORK,
                paper_activity=leaky_activity, palantir_box_summary=_box_summary,
                palantir_pin_status=_pin_status, native_entry=_native_entry)


if __name__ == "__main__":
    unittest.main()
