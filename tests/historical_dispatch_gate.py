"""Test-only rendezvous between historical replay and dispatch worker."""
from queue import Queue
from threading import Event


class HistoricalDispatchGate:
    def __init__(self):
        self.requests = Queue(maxsize=1)
        self._closed = Event()

    def wait(self, seconds):
        if self._closed.is_set():
            raise RuntimeError("Historical dispatch gate closed")
        if seconds <= 0:
            raise ValueError("Positive wait required")
        resumed = Event()
        self.requests.put((seconds, resumed), timeout=5)
        while not resumed.wait(0.05):
            if self._closed.is_set():
                raise RuntimeError("Historical dispatch gate closed")
        if self._closed.is_set():
            raise RuntimeError("Historical dispatch gate closed")

    def close(self):
        self._closed.set()


class HistoricalDispatchPump:
    """Resume a waiting dispatcher only after causal delivery."""

    def __init__(self, gate, replay, clock_ms):
        self._gate = gate
        self._replay = replay
        self._clock_ms = clock_ms
        self._pending = None

    def receive(self, *, timeout=5):
        if self._pending is not None:
            raise RuntimeError("Dispatch request already pending")
        seconds, resumed = self._gate.requests.get(timeout=timeout)
        delay_ms = round(seconds * 1000)
        if delay_ms <= 0:
            raise ValueError("Positive millisecond delay required")
        self._pending = (self._clock_ms() + delay_ms, resumed)

    def advance_before(self, boundary_ms):
        if self._pending is None:
            raise RuntimeError("No pending dispatch request")
        target, resumed = self._pending
        cut = min(target, boundary_ms)
        self._replay.advance_wait_before(cut)
        if boundary_ms <= target or self._clock_ms() < target:
            return False
        self._pending = None
        resumed.set()
        return True
