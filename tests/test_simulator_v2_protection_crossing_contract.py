"""Regression boundary: PAPER protection is quote-driven, not trade-driven.

Simulation must not treat a historical TRADE STOP trigger or reconstructed
book alone as proof that the PAPER protection owner processed ingress.
These tests pin the production crossing predicate without changing runtime.
"""
import unittest
from decimal import Decimal as D

from terminal.domain.models import PositionSide
from terminal.runtime.paper_runtime import _robot_protection_crossing_leg


class PaperProtectionCrossingContractTests(unittest.TestCase):
    def test_long_uses_executable_bid_not_last_trade_or_ask(self):
        stop, take = D("99"), D("105")
        # A trade below STOP does not by itself constitute a PAPER book crossing.
        self.assertIsNone(_robot_protection_crossing_leg(
            PositionSide.LONG, stop, take, D("100"),
        ))
        self.assertEqual(_robot_protection_crossing_leg(
            PositionSide.LONG, stop, take, D("99"),
        ), "STOP")
        self.assertEqual(_robot_protection_crossing_leg(
            PositionSide.LONG, stop, take, D("105"),
        ), "TAKE")

    def test_short_uses_executable_ask(self):
        stop, take = D("105"), D("99")
        self.assertIsNone(_robot_protection_crossing_leg(
            PositionSide.SHORT, stop, take, D("100"),
        ))
        self.assertEqual(_robot_protection_crossing_leg(
            PositionSide.SHORT, stop, take, D("105"),
        ), "STOP")
        self.assertEqual(_robot_protection_crossing_leg(
            PositionSide.SHORT, stop, take, D("99"),
        ), "TAKE")

    def test_stop_wins_crossed_geometry_for_both_sides(self):
        self.assertEqual(_robot_protection_crossing_leg(
            PositionSide.LONG, D("105"), D("99"), D("100"),
        ), "STOP")
        self.assertEqual(_robot_protection_crossing_leg(
            PositionSide.SHORT, D("99"), D("105"), D("100"),
        ), "STOP")

    def test_absent_legs_never_trigger(self):
        for side in (PositionSide.LONG, PositionSide.SHORT):
            with self.subTest(side=side):
                self.assertIsNone(_robot_protection_crossing_leg(
                    side, None, None, D("100"),
                ))


if __name__ == "__main__":
    unittest.main()
