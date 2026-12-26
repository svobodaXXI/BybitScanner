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
