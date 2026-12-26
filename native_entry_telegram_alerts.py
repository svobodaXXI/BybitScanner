"""Bounded read-only native ENTRY alerts in the existing Telegram listener.

The caller supplies the existing send function. Never retry ambiguous delivery.
"""


class NativeEntryAlertTracker:
    def __init__(self):
        self._seen = None
        self._last_end_ms = None

    def new_reasons(self, payload):
        """Suppress startup backlog, repeats and stale/invalid snapshots."""
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            return ()
        intervals = payload.get("intervals")
        reasons = payload.get("persistent_reasons")
        if not isinstance(intervals, list) or not intervals or not isinstance(reasons, list):
            return ()
        end = intervals[-1].get("end_ms") if isinstance(intervals[-1], dict) else None
        if type(end) is not int or end < 0:
            return ()
        if self._last_end_ms is not None and end <= self._last_end_ms:
            return ()
        current = {}
        for item in reasons[:64]:
            if not isinstance(item, dict):
                return ()
            name = item.get("reason")
            if not isinstance(name, str) or not name or len(name) > 80:
                return ()
            if item.get("end_ms") != end or type(item.get("total_count")) is not int:
                return ()
            current[name] = item["total_count"]
        if self._seen is None:
            self._seen = set(current)
            self._last_end_ms = end
            return ()
        new = sorted(set(current) - self._seen)[:8]
        # Advance before send: an ambiguous delivery is never retried.
        self._seen = set(current)
        self._last_end_ms = end
        return tuple((name, current[name]) for name in new)


def format_native_entry_alert(reasons):
    lines = ["⚠️ Робот PAPER: устойчивые причины отказа ENTRY"]
    lines.extend(f"• {name}: {count} событий за 3 минуты" for name, count in reasons)
    return "\n".join(lines)
