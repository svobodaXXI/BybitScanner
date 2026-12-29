"""Entry receipt audit regressions; no runtime or market access."""
from decimal import Decimal
from types import SimpleNamespace
import unittest

from tests.historical_wedge_paper_preflight import compare_entry_receipts


class HistoricalWedgeEntryParityTests(unittest.TestCase):
    def fill(self, stamp=1000, quantity="38", price="0.2793"):
        return SimpleNamespace(virtual_time_ms=stamp, quantity=Decimal(quantity),
                               price=Decimal(price))

    def quote(self, stamp=1498, quantity="38", price="0.2793"):
        return {"status": "CONDITIONAL_MATCH", "quote_ms": stamp,
                "quantity": quantity, "vwap": price}

    def test_rising_same_quote_false_positive(self):
        report = compare_entry_receipts(
            (self.fill(),), {"status": "NO_MATCH_WITHIN_DEADLINE"})
        self.assertEqual(report["status"], "DIVERGENCE")

    def test_later_quote_not_same_execution(self):
        self.assertEqual(compare_entry_receipts(
            (self.fill(),), self.quote())["status"], "DIVERGENCE")

    def test_exact_conditional_match(self):
        self.assertEqual(compare_entry_receipts(
            (self.fill(stamp=1498),), self.quote(quantity="38.0")
        )["status"], "CONDITIONAL_FILL_AGREEMENT")

    def test_partial_or_price_mismatch(self):
        for quote in (self.quote(quantity="179"), self.quote(price="0.2794")):
            with self.subTest(quote=quote):
                self.assertEqual(compare_entry_receipts(
                    (self.fill(stamp=1498),), quote)["status"], "DIVERGENCE")

    def test_negative_requires_complete_window(self):
        self.assertEqual(compare_entry_receipts(
            (), {"status": "NO_MATCH_WITHIN_DEADLINE"}
        )["status"], "CONDITIONAL_NO_FILL_AGREEMENT")
        self.assertEqual(compare_entry_receipts(
            (), {"status": "NO_MATCH_OBSERVED"}
        )["status"], "UNPROVEN")

    def test_missing_or_multiple_match_receipts(self):
        for fills in ((), (self.fill(stamp=1498), self.fill(stamp=1500))):
            self.assertEqual(compare_entry_receipts(
                fills, self.quote())["status"], "DIVERGENCE")


if __name__ == "__main__":
    unittest.main()
