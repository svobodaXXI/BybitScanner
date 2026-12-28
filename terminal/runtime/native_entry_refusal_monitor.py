"""Read-only bounded detection over completed native observer intervals.

No trading authority, side effects, external requests or candidate labels.
"""


def persistent_native_entry_reasons(history, *, consecutive=3, minimum_count=3):
    """Report only reasons meeting the threshold in the latest contiguous intervals."""
    if consecutive < 1 or minimum_count < 1:
        raise ValueError("thresholds must be positive")
    recent = tuple(history)[-consecutive:]
    if len(recent) != consecutive:
        return []
    previous_end = None
    per_interval = []
    for start, end, pairs in recent:
        if not isinstance(start, int) or not isinstance(end, int) or end <= start:
            return []
        if previous_end is not None and start != previous_end:
            return []
        previous_end = end
        per_interval.append(dict(pairs))
    reasons = set(per_interval[0])
    for counts in per_interval:
        reasons.intersection_update(
            reason for reason, count in counts.items()
            if isinstance(reason, str) and isinstance(count, int)
            and not isinstance(count, bool) and count >= minimum_count
        )
    return [
        {"reason": reason, "intervals": consecutive,
         "total_count": sum(counts[reason] for counts in per_interval),
         "start_ms": recent[0][0], "end_ms": recent[-1][1]}
        for reason in sorted(reasons)
    ]


def native_entry_agent_snapshot(history, *, now_ms):
    """Compact bounded evidence for an agent; no diagnosis or trading authority.

    Aggregate completed interval counts only. Missing evidence is explicit.
    """
    recent = tuple(history)[-60:]
    if not recent:
        return {"schema": "NATIVE_ENTRY_AGENT_SNAPSHOT_V1",
                "status": "NO_COMPLETED_INTERVALS", "window": None,
                "top_reasons": [], "persistent_reasons": [],
                "boundary_refusal_reasons": [], "boundary_refusal_unattributed": 0,
                "evidence_limitations": ["no_completed_intervals"]}
    totals = {}
    valid = []
    for start, end, pairs in recent:
        if type(start) is not int or type(end) is not int or end <= start:
            continue
        counts = {}
        for reason, count in pairs:
            if (isinstance(reason, str) and 0 < len(reason) <= 80
                    and type(count) is int and count > 0):
                counts[reason] = counts.get(reason, 0) + count
                totals[reason] = totals.get(reason, 0) + count
        valid.append((start, end, tuple(sorted(counts.items()))))
    if not valid:
        return {"schema": "NATIVE_ENTRY_AGENT_SNAPSHOT_V1",
                "status": "NO_VALID_INTERVALS", "window": None,
                "top_reasons": [], "persistent_reasons": [],
                "boundary_refusal_reasons": [], "boundary_refusal_unattributed": 0,
                "evidence_limitations": ["no_valid_intervals"]}
    first, last = valid[0], valid[-1]
    stale = type(now_ms) is not int or now_ms < last[1] or now_ms - last[1] > 120_000
    gaps = sum(valid[i][0] != valid[i - 1][1] for i in range(1, len(valid)))
    limitations = []
    if stale:
        limitations.append("stale_or_unknown_clock")
    if gaps:
        limitations.append("interval_gaps")
    if len(valid) != len(recent):
        limitations.append("invalid_intervals_excluded")
    boundary_reasons = sorted(
        ((reason.removeprefix("boundary_reject_"), count)
         for reason, count in totals.items() if reason.startswith("boundary_reject_")),
        key=lambda item: (-item[1], item[0]),
    )
    unattributed = max(0, totals.get("boundary_owner_refused", 0)
                       - sum(count for _, count in boundary_reasons))
    if unattributed:
        limitations.append("boundary_refusals_without_reason")
    if len(boundary_reasons) > 64:
        limitations.append("boundary_refusal_reasons_truncated")
    return {
        "schema": "NATIVE_ENTRY_AGENT_SNAPSHOT_V1",
        "status": "STALE" if stale else "OBSERVED",
        "window": {"start_ms": first[0], "end_ms": last[1],
                   "completed_intervals": len(valid), "gaps": gaps,
                   "age_ms": now_ms - last[1] if type(now_ms) is int and now_ms >= last[1] else None},
        "top_reasons": [
            {"reason": reason, "count": count}
            for reason, count in sorted(totals.items(), key=lambda x: (-x[1], x[0]))[:10]
        ],
        "persistent_reasons": persistent_native_entry_reasons(valid),
        "boundary_refusal_reasons": [
            {"reason": reason, "count": count} for reason, count in boundary_reasons[:64]
        ],
        "boundary_refusal_unattributed": unattributed,
        "evidence_limitations": limitations,
    }
