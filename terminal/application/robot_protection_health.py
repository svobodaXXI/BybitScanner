"""Shared read-only Autopilot protection-health policy (PAPER and SIMULATION)."""
import math
from typing import Mapping


# Autopilot admission gate (#448 S2). Owner-tunable; any breach is WAIT, never ALLOW.
AUTOPILOT_INGRESS_WINDOW_S = 60.0
AUTOPILOT_MAX_QUEUE_LATENCY_MS = 2000.0
AUTOPILOT_MAX_PROCESSING_MS = 2000.0
AUTOPILOT_MAX_PENDING_FRACTION = 0.5


def make_autopilot_protection_health(
    coverage,
    runtime,
    *,
    window_s: float = AUTOPILOT_INGRESS_WINDOW_S,
    max_queue_latency_ms: float = AUTOPILOT_MAX_QUEUE_LATENCY_MS,
    max_processing_ms: float = AUTOPILOT_MAX_PROCESSING_MS,
    max_pending_fraction: float = AUTOPILOT_MAX_PENDING_FRACTION,
):
    """Autopilot protection-health source: coverage health AND recent ingress load.

    True only with healthy coverage and a calm recent ingress window; False on
    overload; None (-> WAIT, PROTECTION_HEALTH_UNKNOWN) when a required metric is
    missing or invalid, or when the window has no sample while symbols are covered. Read-only: it never touches protection, admission or
    manual lifecycle, only the Autopilot policy input.
    """

    def number(value, *, positive=False):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if not math.isfinite(value) or value < 0 or (positive and value == 0):
            return None
        return value

    def provider():
        try:
            coverage_status = coverage.is_healthy()
            if coverage_status is False:
                return False
            if coverage_status is not True:
                return None
            read = getattr(runtime, "protection_ingress_recent", None)
            metrics = read(window_s) if callable(read) else None
            if not isinstance(metrics, Mapping):
                return None
            capacity = number(metrics.get("capacity"), positive=True)
            pending = number(metrics.get("current_pending"))
            samples = number(metrics.get("recent_samples"))
            latency = number(metrics.get("recent_max_queue_latency_ms"))
            processing = number(metrics.get("recent_max_processing_ms"))
            if None in (capacity, pending, samples, latency, processing):
                return None
        except Exception:
            return None
        if pending >= capacity * max_pending_fraction:
            return False
        if latency > max_queue_latency_ms or processing > max_processing_ms:
            return False
        if samples == 0:
            # No ingress sample is proof of calm only while nothing is covered:
            # a covered or armed symbol streams ordered events through ingress,
            # so a silent window there is unproven freshness (UNKNOWN).
            try:
                health = coverage.health()
                covered = health.get("covered_symbols")
                armed = health.get("armed_symbols")
            except Exception:
                return None
            if not isinstance(covered, (tuple, list, set, frozenset)):
                return None
            if not isinstance(armed, (tuple, list, set, frozenset)):
                return None
            if covered or armed:
                return None
        return True

    return provider
