"""Trusted issuer compatibility: fixed, signed, read-only Palantir operation."""
import unittest
from Crypto.PublicKey import ECC
from tools.github_diagnostic_issuer import make_request
from tools import github_diagnostic_protocol as protocol


class TrustedPalantirIssuerTests(unittest.TestCase):
    def setUp(self):
        self.issuer = ECC.generate(curve="Ed25519")
        self.responder = ECC.generate(curve="Ed25519")
        self.audience = "a" * 32
        self.public = {
            "audience": self.audience,
            "issuer_public": self.issuer.public_key().export_key(format="raw").hex(),
            "responder_public": self.responder.public_key().export_key(format="raw").hex()}
        self.request = {"request_id": "b" * 32, "issued_at": 1800000000,
                        "expires_at": 1800000060, "operation": "palantir_box_summary"}

    def test_signed_roundtrip_and_fail_closed(self):
        wire = make_request(self.public, self.request, self.issuer.seed.hex(), 1800000001)
        with self.assertRaisesRegex(ValueError, "reader unavailable"):
            protocol.process_request(
                wire, issuer_public=self.issuer.public_key(), responder_key=self.responder,
                audience=self.audience, clock=lambda: 1800000002,
                reserve=lambda *_: True, fetch=lambda *_: {})
        reply = protocol.process_request(
            wire, issuer_public=self.issuer.public_key(), responder_key=self.responder,
            audience=self.audience, clock=lambda: 1800000002,
            reserve=lambda *_: True, fetch=lambda *_: {},
            palantir_box_summary=lambda: {"state": "UNKNOWN"})
        self.assertEqual(protocol.verify_response(
            reply, expected_request=wire, issuer_public=self.issuer.public_key(),
            responder_public=self.responder.public_key(), audience=self.audience,
            now=1800000003), {"state": "UNKNOWN"})

    def test_observed_aggregate_is_signed_and_private_fields_rejected(self):
        wire = make_request(self.public, self.request, self.issuer.seed.hex(), 1800000001)
        aggregate = {
            "state": "OBSERVED", "pattern": "IKIGAI_BOX",
            "scanned_all_patterns": 3, "counts": {"APPROVED": 2},
            "admission": {
                "scope": "IKIGAI_BOX_ALL_MODES_SAMPLED_PAPER_AUTO_WAIT",
                "sample_count": 2, "truncated": False,
                "wait_reasons": {"SYMBOL_OWNED": 1}}}
        def respond(snapshot):
            return protocol.process_request(
                wire, issuer_public=self.issuer.public_key(), responder_key=self.responder,
                audience=self.audience, clock=lambda: 1800000002,
                reserve=lambda *_: True, fetch=lambda *_: {},
                palantir_box_summary=lambda: snapshot)
        reply = respond(aggregate)
        self.assertEqual(protocol.verify_response(
            reply, expected_request=wire, issuer_public=self.issuer.public_key(),
            responder_public=self.responder.public_key(), audience=self.audience,
            now=1800000003), aggregate)
        for unsafe in ({**aggregate, "candidate_id": "private"},
                       {**aggregate, "counts": {"APPROVED": 4}},
                       {**aggregate, "admission": {
                           **aggregate["admission"], "wait_reasons": {"SYMBOL_OWNED": 3}}}):
            with self.subTest(unsafe=unsafe), self.assertRaises(ValueError):
                respond(unsafe)

    def test_rejects_commands_and_unbounded_query(self):
        for operation in ("start", "sql", "owner_status"):
            with self.subTest(operation=operation), self.assertRaises(ValueError):
                make_request(self.public, {**self.request, "operation": operation},
                             self.issuer.seed.hex(), 1800000001)
        with self.assertRaises(ValueError):
            make_request(self.public, {**self.request, "query": "SELECT * FROM robot_candidates"},
                         self.issuer.seed.hex(), 1800000001)



    def test_signed_pin_status_and_rejects_private_fields(self):
        request = {**self.request, "operation": "palantir_pin_status"}
        wire = make_request(self.public, request, self.issuer.seed.hex(), 1800000001)
        for state in ("MATCHED", "MISMATCH", "DISABLED", "UNCONFIGURED", "UNPROVEN"):
            with self.subTest(state=state):
                reply = protocol.process_request(
                    wire, issuer_public=self.issuer.public_key(), responder_key=self.responder,
                    audience=self.audience, clock=lambda: 1800000002,
                    reserve=lambda *_: True, fetch=lambda *_: {},
                    palantir_pin_status=lambda: {"state": state})
                self.assertEqual(protocol.verify_response(
                    reply, expected_request=wire, issuer_public=self.issuer.public_key(),
                    responder_public=self.responder.public_key(), audience=self.audience,
                    now=1800000002), {"state": state})
        with self.assertRaises(ValueError):
            protocol.process_request(
                wire, issuer_public=self.issuer.public_key(), responder_key=self.responder,
                audience=self.audience, clock=lambda: 1800000002,
                reserve=lambda *_: True, fetch=lambda *_: {},
                palantir_pin_status=lambda: {"state": "MATCHED", "config": "SECRET"})


if __name__ == "__main__":
    unittest.main()
