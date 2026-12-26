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


def candidate_status_summary(states, *, pattern="IKIGAI_BOX", max_candidates=2000):
    """Bounded local projection; never expose raw candidate objects or secrets.

    This is not a remote operation. Caller must first prove database/runtime
    ownership and acquire a consistent read-only snapshot.
    """
    if pattern != "IKIGAI_BOX" or type(max_candidates) is not int or not 1 <= max_candidates <= 2000:
        raise ValueError("invalid candidate summary scope")
    # Includes other patterns; only counts below are IKIGAI_BOX.
    counts = {}
    scanned_all_patterns = 0
    for candidate in states:
        scanned_all_patterns += 1
        if scanned_all_patterns > max_candidates:
            raise ValueError("candidate summary exceeds safe bound")
        snapshot = getattr(candidate, "signal_snapshot", None)
        if type(snapshot) is not dict:
            raise ValueError("verified candidate snapshot unavailable")
        candidate_pattern = snapshot.get("pattern")
        if type(candidate_pattern) is not str:
            raise ValueError("candidate pattern classification unavailable")
        if candidate_pattern != pattern:
            continue
        status = getattr(candidate, "status", None)
        if type(status) is not str or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,47}", status):
            raise ValueError("invalid candidate status")
        counts[status] = counts.get(status, 0) + 1
    return {"pattern": pattern, "scanned_all_patterns": scanned_all_patterns, "counts": dict(sorted(counts.items()))}


def paper_wait_reason_summary(summary, *, max_reasons=12):
    """Allowlisted aggregate from the existing bounded PAPER admission sampler.

    No raw decision facts, candidate IDs, or inferred reasons are returned.
    Sample count includes every mode/outcome for IKIGAI_BOX; only wait_reasons\n    are PAPER_AUTO WAIT. Truncated samples remain explicitly partial.
    """
    if (type(summary) is not dict or type(summary.get("sample_count")) is not int
            or not 0 <= summary["sample_count"] <= 2000
            or type(summary.get("truncated")) is not bool
            or type(summary.get("counts")) is not list):
        raise ValueError("invalid PAPER admission summary")
    allowed = {"PORTFOLIO_AGGREGATE_CAP", "REENTRY_THESIS_UNPROVEN",
               "SYMBOL_OWNED"}
    counts = dict.fromkeys(sorted(allowed), 0)
    observed = 0
    for row in summary["counts"]:
        if (type(row) is not dict
                or set(row) != {"mode", "outcome", "reason_code", "count"}
                or type(row["count"]) is not int or row["count"] < 1
                or type(row["mode"]) is not str
                or type(row["outcome"]) is not str
                or type(row["reason_code"]) is not str):
            raise ValueError("invalid PAPER admission count")
        observed += row["count"]
        if row["mode"] == "PAPER_AUTO" and row["outcome"] == "WAIT":
            if row["reason_code"] in allowed:
                counts[row["reason_code"]] += row["count"]
    if observed > summary["sample_count"]:
        raise ValueError("inconsistent PAPER admission sample")
    return {"scope": "IKIGAI_BOX_ALL_MODES_SAMPLED_PAPER_AUTO_WAIT",
            "sample_count": summary["sample_count"],
            "truncated": summary["truncated"],
            "wait_reasons": {k: v for k, v in counts.items() if v}}
