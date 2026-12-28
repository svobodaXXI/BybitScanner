"""Diagnostic replay throughput; never drives the simulation clock."""
from dataclasses import dataclass
from time import perf_counter
from typing import Callable


@dataclass(frozen=True)
class ReplayPerformance:
    elapsed_seconds: float
    simulated_seconds: float
    speed_multiplier: float | None
    progress_percent: float | None
    eta_seconds: float | None


class ReplayPerformanceMeter:
    def __init__(self, *, start_ms: int, end_ms: int | None = None,
                 clock: Callable[[], float] = perf_counter):
        if end_ms is not None and end_ms <= start_ms:
            raise ValueError("invalid replay interval")
        self._start_ms = start_ms
        self._end_ms = end_ms
        self._clock = clock
        self._started = clock()

    def snapshot(self, committed_ms: int) -> ReplayPerformance:
        if committed_ms < self._start_ms:
            raise ValueError("replay progress precedes start")
        elapsed = max(0.0, self._clock() - self._started)
        simulated = (committed_ms - self._start_ms) / 1000
        speed = simulated / elapsed if elapsed > 0 else None
        progress = eta = None
        if self._end_ms is not None:
            duration = (self._end_ms - self._start_ms) / 1000
            progress = min(100.0, 100 * simulated / duration)
            if progress == 100:
                eta = 0.0
            elif speed is not None and speed > 0:
                eta = (duration - simulated) / speed
        return ReplayPerformance(elapsed, simulated, speed, progress, eta)
