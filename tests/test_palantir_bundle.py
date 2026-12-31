"""Bounded full-bundle transfer through the sealed diagnostic channel."""
import json
import tempfile
import unittest
from pathlib import Path

from Crypto.PublicKey import ECC

from tools import github_diagnostic_protocol as protocol
from tools.github_diagnostic_issuer import make_request
from tools import palantir_hpke_envelope as hpke
from tools import windows_palantir


AUDIENCE = "a" * 32
NOW = 1_800_000_000
BASE = {"request_id": "b" * 32, "issued_at": NOW, "expires_at": NOW + 60}
RECIPIENT_SEED = bytes(range(32)).hex()
OBSERVED_AT = NOW + 2
NO_NETWORK = lambda url: (_ for _ in ()).throw(AssertionError("unexpected network"))


def _paper_activity():
    counts = dict.fromkeys(protocol._ACTIVITY_COUNTS, 0)
    counts.update(paper_auto_allow=3, paper_auto_wait=2, wait_symbol_owned=2,
                  approved_candidates=5, entries=1, open_positions=1)
    stages = dict.fromkeys(protocol.NATIVE_STAGE_COUNTS, 0)
    stages.update(selector_exception=1, eligible=4, actionable=2)
    until_ms = OBSERVED_AT * 1000
    return {"state": "OBSERVED", "build_sha": "a" * 40,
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
    return dict(paper_activity=_paper_activity, palantir_box_summary=_box_summary,
                palantir_pin_status=_pin_status, native_entry=_native_entry)


class BundleContractTests(unittest.TestCase):
    def test_split_pages_fit_bound_and_merge_recovers_full_bundle(self):
        bundle = protocol.assemble_bundle(**_readers())
        pages = protocol.split_bundle(bundle)
        self.assertGreaterEqual(len(pages), 2)
        self.assertLessEqual(len(pages), protocol.BUNDLE_MAX_PAGES)
        for page in pages:
            self.assertLessEqual(len(protocol._canonical(page)),
                                 protocol.BUNDLE_MAX_PAGE)
            self.assertEqual(set(page), {"version", "page", "total", "sources"})
        self.assertEqual([page["page"] for page in pages],
                         list(range(len(pages))))
        merged = protocol.merge_bundle_pages(pages)
        self.assertEqual(merged, bundle)
        # Every source exactly once: no duplication, no truncation.
        self.assertEqual(list(merged["sources"]), list(protocol.BUNDLE_SOURCES))

    def test_split_rejects_overlimit_source_instead_of_truncating(self):
        huge_native = _native_entry()
        huge_native["top_counts"] = dict.fromkeys(protocol.NATIVE_ENTRY_REASONS, 10_000_000)
        bundle = protocol.assemble_bundle(
            paper_activity=_paper_activity, palantir_box_summary=_box_summary,
            palantir_pin_status=_pin_status, native_entry=lambda: huge_native)
        with self.assertRaises(ValueError):
            protocol.split_bundle(bundle)

    def test_merge_rejects_duplicates_missing_and_overlap(self):
        bundle = protocol.assemble_bundle(**_readers())
        good = protocol.split_bundle(bundle)
        with self.assertRaises(ValueError):
            protocol.merge_bundle_pages(good + [good[-1]])
        with self.assertRaises(ValueError):
            protocol.merge_bundle_pages(good[:-1])
        overlapping = [dict(page, sources={"palantir_pin_status": {"state": "MATCHED"}})
                       for page in good]
        with self.assertRaises(ValueError):
            protocol.merge_bundle_pages(overlapping)
        inconsistent = [dict(page, total=page["total"] + 1) for page in good]
        with self.assertRaises(ValueError):
            protocol.merge_bundle_pages(inconsistent)

    def test_bundle_requires_recipient_and_page_bounds(self):
        issuer = ECC.generate(curve="Ed25519")
        responder = ECC.generate(curve="Ed25519")
        public = {"audience": AUDIENCE,
                  "issuer_public": issuer.public_key().export_key(format="raw").hex(),
                  "responder_public": responder.public_key().export_key(format="raw").hex()}
        with self.assertRaises(ValueError):
            make_request({**public}, {**BASE, "operation": "palantir_bundle"},
                         issuer.seed.hex(), NOW + 1)
        for bad_page in (-1, protocol.BUNDLE_MAX_PAGES, "0"):
            with self.subTest(bad_page=bad_page):
                with self.assertRaises(ValueError):
                    make_request({**public},
                                 {**BASE, "operation": "palantir_box_summary",
                                  "bundle_page": bad_page},
                                 issuer.seed.hex(), NOW + 1)
        recipient = hpke.recipient_key_from_seed(RECIPIENT_SEED)
        wire = make_request(
            {**public}, {**BASE, "operation": "palantir_bundle",
                         "recipient": recipient.public_key().export_key(format="raw").hex(),
                         "bundle_page": 1},
            issuer.seed.hex(), NOW + 1)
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

    def _bundle_wire(self, page, request_id):
        return make_request(
            self.public, {**BASE, "request_id": request_id,
                          "operation": "palantir_bundle", "bundle_page": page,
                          "recipient": self.recipient_hex},
            self.issuer.seed.hex(), NOW + 1)

    def _process(self, wire):
        return self.journal.process(
            wire, issuer_public=self.issuer.public_key(),
            responder_key=self.responder, audience=AUDIENCE,
            clock=lambda: OBSERVED_AT, fetch=NO_NETWORK, **_readers())

    def _stored(self, rid):
        with self.journal._lock():
            state = self.journal._load()
            return bytes.fromhex(state["entries"][rid]["response"])

    def test_end_to_end_delivery_and_full_bundle_recovery(self):
        bundle = protocol.assemble_bundle(**_readers())
        total = len(protocol.split_bundle(bundle))
        wires = [self._bundle_wire(page, "%x" % (page + 11) * 32)
                 for page in range(total)]
        for wire in wires:
            receipt = self._process(wire)
            self.assertTrue(hpke.is_envelope(receipt))
            self.assertNotIn(b"snapshot", receipt)
        pages = []
        for index, wire in enumerate(wires):
            opened = windows_palantir.unseal_reply(
                self._stored("%x" % (index + 11) * 32),
                issuer_public=self.issuer.public_key(),
                responder_public=self.responder.public_key(),
                recipient_seed=RECIPIENT_SEED, audience=AUDIENCE,
                expected_request_wire=wire, now=OBSERVED_AT + 1)
            pages.append(opened["snapshot"])
        recovered = protocol.merge_bundle_pages(pages)
        self.assertEqual(recovered, bundle)
        self.assertNotIn("SECRET", json.dumps(recovered))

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
