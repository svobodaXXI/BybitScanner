"""Pure, bounded read-only query contract for future Palantir diagnostics.

This module does not authorize a request or access a runtime. Authentication,
replay protection, transport and host selection remain separate gates.
"""
import re

_HEX32 = re.compile(r"[0-9a-f]{32}\Z")
QUERY_KINDS = frozenset({"candidates"})
PATTERNS = frozenset({"IKIGAI_BOX"})
MAX_PAGE_SIZE = 25
MAX_WINDOW_MS = 3_600_000


def validate_query(query, *, expected_runtime_id=None):
    """Return a normalized query, or reject it before any source is read."""
    if type(query) is not dict or set(query) != {
        "kind", "pattern", "runtime_id", "since_ms", "until_ms",
        "page_size", "cursor",
    }:
        raise ValueError("invalid diagnostic query fields")
    if type(query["kind"]) is not str or query["kind"] not in QUERY_KINDS:
        raise ValueError("unsupported diagnostic query")
    if type(query["pattern"]) is not str or query["pattern"] not in PATTERNS:
        raise ValueError("unsupported diagnostic pattern")
    rid = query["runtime_id"]
    if type(rid) is not str or _HEX32.fullmatch(rid) is None:
        raise ValueError("unproven runtime identity")
    if expected_runtime_id is not None and (type(expected_runtime_id) is not str
                                            or rid != expected_runtime_id):
        raise ValueError("diagnostic runtime mismatch")
    since, until = query["since_ms"], query["until_ms"]
    if (type(since) is not int or type(until) is not int
            or not 0 <= since < until or until - since > MAX_WINDOW_MS):
        raise ValueError("invalid diagnostic time window")
    limit = query["page_size"]
    if type(limit) is not int or not 1 <= limit <= MAX_PAGE_SIZE:
        raise ValueError("invalid diagnostic page size")
    cursor = query["cursor"]
    if cursor is not None and (type(cursor) is not str
                               or _HEX32.fullmatch(cursor) is None):
        raise ValueError("invalid diagnostic cursor")
    return dict(query)
