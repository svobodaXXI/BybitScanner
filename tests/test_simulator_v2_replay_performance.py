"""Deterministic wall-clock-only replay telemetry."""
import unittest

from research.simulator_v2.replay_performance import ReplayPerformanceMeter


class ReplayPerformanceTests(unittest.TestCase):
    def test_speed_progress_and_eta_use_committed_cut(self):
        ticks = iter((10.0, 12.0, 14.0))
        meter = ReplayPerformanceMeter(start_ms=1000, end_ms=21000,
                                       clock=lambda: next(ticks))
        stats = meter.snapshot(11000)
        self.assertEqual((stats.elapsed_seconds, stats.simulated_seconds,
                          stats.speed_multiplier, stats.progress_percent,
                          stats.eta_seconds), (2.0, 10.0, 5.0, 50.0, 2.0))
        final = meter.snapshot(21000)
        self.assertEqual((final.progress_percent, final.eta_seconds), (100.0, 0.0))

    def test_unknown_end_and_zero_elapsed(self):
        meter = ReplayPerformanceMeter(start_ms=1000, clock=lambda: 10.0)
        stats = meter.snapshot(1000)
        self.assertIsNone(stats.speed_multiplier)
        self.assertIsNone(stats.progress_percent)
        self.assertIsNone(stats.eta_seconds)
        with self.assertRaises(ValueError):
            meter.snapshot(999)
