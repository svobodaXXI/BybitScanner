import unittest

from research.simulator_v2.rareusdt_box_catchup_l2_scenario import _chain


class HistoricalBoxPushbackTests(unittest.TestCase):
    def test_many_minute_boundaries_without_recursive_generators(self):
        iterator = iter([(9999, ("original",))])
        for minute in range(2500):
            iterator = _chain(iterator, minute, (minute,))
            self.assertEqual(next(iterator), (minute, (minute,)))
        self.assertEqual(next(iterator), (9999, ("original",)))
        with self.assertRaises(StopIteration):
            next(iterator)

    def test_duplicate_unconsumed_pushback_rejected(self):
        iterator = _chain(iter(()), 1, ("first",))
        with self.assertRaisesRegex(RuntimeError, "already occupied"):
            _chain(iterator, 2, ("second",))
        self.assertEqual(next(iterator), (1, ("first",)))


if __name__ == "__main__":
    unittest.main()
