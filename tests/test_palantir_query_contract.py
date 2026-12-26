import unittest

from tools.palantir_query_contract import validate_query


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
