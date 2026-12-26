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
        self.assertEqual(summary, {"pattern": "IKIGAI_BOX", "scanned": 3,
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


if __name__ == "__main__":
    unittest.main()
