import unittest

from tools.palantir_query_contract import validate_query, candidate_status_summary
from types import SimpleNamespace


class PalantirQueryContractTests(unittest.TestCase):
    def setUp(self):
        self.query = {
            "kind": "candidates",
            "pattern": "IKIGAI_BOX",
            "runtime_id": "a" * 32,
            "since_ms": 1_000,
            "until_ms": 2_000,
            "page_size": 25,
            "cursor": None,
        }

    def test_valid_query_is_pure(self):
        original = dict(self.query)
        self.assertEqual(validate_query(self.query), original)
        self.assertEqual(self.query, original)

    def test_candidate_projection_is_bounded_and_excludes_private_data(self):
        rows = [SimpleNamespace(signal_snapshot={"pattern": "IKIGAI_BOX", "secret": "DO_NOT_LEAK"}, status="APPROVED"),
                SimpleNamespace(signal_snapshot={"pattern": "WEDGE"}, status="APPROVED"),
                SimpleNamespace(signal_snapshot={"pattern": "IKIGAI_BOX"}, status="WAITING_BREAKOUT")]
        summary = candidate_status_summary(rows)
        self.assertEqual(summary, {"pattern": "IKIGAI_BOX", "scanned_all_patterns": 3,
                                   "counts": {"APPROVED": 1, "WAITING_BREAKOUT": 1}})
        self.assertNotIn("DO_NOT_LEAK", repr(summary))
        with self.assertRaises(ValueError):
            candidate_status_summary(rows, max_candidates=2)
        with self.assertRaises(ValueError):
            candidate_status_summary([SimpleNamespace(signal_snapshot={"pattern": "IKIGAI_BOX"}, status="private")])

    def test_runtime_address_must_match_local_owner(self):
        self.assertEqual(validate_query(self.query, expected_runtime_id="a" * 32), self.query)
        for owner in ("b" * 32, "unknown", ""):
            with self.subTest(owner=owner):
                with self.assertRaises(ValueError):
                    validate_query(self.query, expected_runtime_id=owner)

    def test_rejects_unsupported_or_extra_fields(self):
        for key, value in (("kind", "sql"), ("pattern", "ANY"),
                           ("runtime_id", "unknown"), ("page_size", 26),
                           ("cursor", "arbitrary")):
            with self.subTest(key=key):
                query = {**self.query, key: value}
                with self.assertRaises(ValueError):
                    validate_query(query)
        with self.assertRaises(ValueError):
            validate_query({**self.query, "command": "start"})

    def test_rejects_invalid_time_ranges_and_types(self):
        for change in ({"until_ms": 1_000}, {"until_ms": 3_601_001},
                       {"since_ms": -1}, {"page_size": True},
                       {"since_ms": False}):
            with self.subTest(change=change):
                with self.assertRaises(ValueError):
                    validate_query({**self.query, **change})


class PalantirIssuerIntegrationTests(unittest.TestCase):
    def test_trusted_issuer_signs_fixed_box_operation_and_rejects_commands(self):
        from Crypto.PublicKey import ECC
        from tools.github_diagnostic_issuer import make_request
        issuer = ECC.generate(curve="Ed25519")
        responder = ECC.generate(curve="Ed25519")
        seed = issuer.seed.hex()
        public = {"audience": "a" * 32,
                  "issuer_public": issuer.public_key().export_key(format="raw").hex(),
                  "responder_public": responder.public_key().export_key(format="raw").hex()}
        base = {"request_id": "b" * 32, "issued_at": 1800000000,
                "expires_at": 1800000060}
        wire = make_request(public, {**base, "operation": "palantir_box_summary"},
                            seed, 1800000001)
        self.assertIn(b"palantir_box_summary", wire)
        from tools import github_diagnostic_protocol as protocol
        snapshot = {
            "state": "OBSERVED", "pattern": "IKIGAI_BOX",
            "scanned_all_patterns": 2, "counts": {"APPROVED": 1},
            "admission": {
                "scope": "IKIGAI_BOX_ALL_MODES_SAMPLED_PAPER_AUTO_WAIT",
                "sample_count": 1, "truncated": False,
                "wait_reasons": {"SYMBOL_OWNED": 1}}}
        reply = protocol.process_request(
            wire, issuer_public=issuer.public_key(), responder_key=responder,
            audience=public["audience"], clock=lambda: 1800000002,
            reserve=lambda rid, digest: True,
            fetch=lambda url: (_ for _ in ()).throw(AssertionError("unexpected network")),
            palantir_box_summary=lambda: snapshot)
        verified = protocol.verify_response(
            reply, expected_request=wire, issuer_public=issuer.public_key(),
            responder_public=responder.public_key(), audience=public["audience"],
            now=1800000003)
        self.assertEqual(verified, snapshot)
        for operation in ("start", "owner_status", "delete", "sql"):
            with self.subTest(operation=operation), self.assertRaises(ValueError):
                make_request(public, {**base, "operation": operation},
                             seed, 1800000001)
        with self.assertRaises(ValueError):
            make_request(public, {**base, "operation": "palantir_box_summary",
                                  "query": "SELECT * FROM robot_candidates"},
                         seed, 1800000001)

if __name__ == "__main__":
    unittest.main()


class PalantirWaitReasonsTests(unittest.TestCase):
    def test_only_allowlisted_paper_wait_reasons(self):
        from tools.palantir_query_contract import paper_wait_reason_summary
        source = {"sample_count": 4, "truncated": True, "counts": [
            {"mode": "PAPER_AUTO", "outcome": "WAIT",
             "reason_code": "SYMBOL_OWNED", "count": 2},
            {"mode": "MANUAL", "outcome": "WAIT",
             "reason_code": "PORTFOLIO_AGGREGATE_CAP", "count": 1},
            {"mode": "PAPER_AUTO", "outcome": "ALLOW",
             "reason_code": "OTHER", "count": 1}]}
        self.assertEqual(paper_wait_reason_summary(source),
                         {"scope": "IKIGAI_BOX_ALL_MODES_SAMPLED_PAPER_AUTO_WAIT",
                          "sample_count": 4, "truncated": True,
                          "wait_reasons": {"SYMBOL_OWNED": 2}})

    def test_rejects_inconsistent_or_boolean_counts(self):
        from tools.palantir_query_contract import paper_wait_reason_summary
        for count in (True, 3):
            with self.subTest(count=count), self.assertRaises(ValueError):
                paper_wait_reason_summary({"sample_count": 2, "truncated": False,
                    "counts": [{"mode": "PAPER_AUTO", "outcome": "WAIT",
                                "reason_code": "SYMBOL_OWNED", "count": count}]})
