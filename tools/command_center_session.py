"""Bounded in-memory session audit; never stores input values or raw outputs."""
from collections import deque
from datetime import datetime, timezone
import re


class SessionJournal:
    def __init__(self, limit=2000):
        self.rows = deque(maxlen=limit)
        self.dropped = 0

    def add(self, event, target, label, request=""):
        if event not in {"CLICK", "SELECT", "CONFIRMED", "CANCELLED", "RESULT", "PHASE"}:
            return
        if target not in {"PC", "VPS", "PC/VPS"}:
            target = "UNKNOWN"
        # Labels come solely from static UI labels / result enums, never
        # clipboard, config, command strings, journal lines or credentials.
        label = " ".join(label.split())[:180]
        if len(self.rows) == self.rows.maxlen:
            self.dropped += 1
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        suffix = " REQUEST_ID=" + request if re.fullmatch(r"[0-9a-f]{32}", request) else ""
        self.rows.append(f"{stamp} {target} {event} {label}{suffix}")

    def render(self):
        return ("BybitScanner Command Center · session audit · UTC\n"
                + f"ENTRIES={len(self.rows)} DROPPED={self.dropped}\n"
                + "\n".join(self.rows))
