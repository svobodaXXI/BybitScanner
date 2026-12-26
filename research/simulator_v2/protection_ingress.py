"""Run-private protection ingress accounting for historical SIMULATION.

This is NOT a protection-health certificate. Only a connected native protection
owner and an independently proved coverage source may authorize PAPER_AUTO.
Events are processed exactly once, in arrival order, with virtual-time metrics.
The handler is invoked synchronously; it must never be a PAPER or LIVE port.
"""
from collections import deque


class HistoricalProtectionIngress:
    """Bounded, single-owner FIFO with fail-closed continuity and recent metrics."""

    def __init__(self, clock_ms, *, capacity=64):
        if not callable(clock_ms):
            raise TypeError("virtual clock callback required")
        if type(capacity) is not int or capacity <= 0:
            raise ValueError("positive ingress capacity required")
        self._clock_ms = clock_ms
        self._capacity = capacity
        self._queue = deque()
        self._recent = deque()
        self._seen = set()
        self._failed = False
        self._last_ms = None

    @property
    def continuity_failed(self):
        return self._failed

    def _now(self):
        now = self._clock_ms()
        if type(now) is not int or now < 0 or (
            self._last_ms is not None and now < self._last_ms
        ):
            self._failed = True
            raise RuntimeError("historical protection clock invalid or regressed")
        self._last_ms = now
        return now

    def enqueue(self, event_id, operation):
        """Own one distinct historical protection operation; never coalesce."""
        if self._failed:
            raise RuntimeError("historical protection continuity already failed")
        now = self._now()
        if not isinstance(event_id, str) or not event_id or not callable(operation):
            self._failed = True
            raise ValueError("protection event identity or operation invalid")
        if event_id in self._seen or len(self._queue) >= self._capacity:
            self._failed = True
            raise RuntimeError("historical protection duplicate or ingress overflow")
        self._seen.add(event_id)
        self._queue.append((event_id, now, operation))

    def drain(self):
        """Run in FIFO order. A handler failure permanently fences admission."""
        if self._failed:
            raise RuntimeError("historical protection continuity already failed")
        while self._queue:
            event_id, arrived_ms, operation = self._queue[0]
            started_ms = self._now()
            try:
                operation()
                ended_ms = self._now()
            except BaseException:
                self._failed = True
                raise
            self._queue.popleft()
            self._recent.append((
                ended_ms,
                float(started_ms - arrived_ms),
                float(ended_ms - started_ms),
            ))

    def protection_ingress_recent(self, window_s):
        """Same fields as PAPER owner metrics, using causal milliseconds."""
        now = self._now()
        if self._failed:
            raise RuntimeError("historical protection continuity failed")
        if isinstance(window_s, bool) or not isinstance(window_s, (int, float)):
            raise ValueError("finite positive window required")
        import math
        if not math.isfinite(window_s) or window_s <= 0:
            raise ValueError("finite positive window required")
        cutoff = now - window_s * 1000
        while self._recent and self._recent[0][0] < cutoff:
            self._recent.popleft()
        samples = self._recent
        queued_ms = float(now - self._queue[0][1]) if self._queue else 0.0
        return {
            "capacity": self._capacity,
            "current_pending": len(self._queue),
            "recent_samples": len(samples),
            "recent_max_queue_latency_ms": max(
                [queued_ms, *(sample[1] for sample in samples)]
            ),
            "recent_max_processing_ms": max(
                [0.0, *(sample[2] for sample in samples)]
            ),
        }
