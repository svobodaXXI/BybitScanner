"""Shared chronological swing segmentation, extracted unchanged from #1628."""


def swing_segments(highs, lows):
    """Collapse consecutive same-side extrema; never order an ambiguous bar."""
    events = sorted(
        [(p["index"], side, p) for side, points in
         (("high", highs), ("low", lows)) for p in points],
        key=lambda item: item[0],
    )
    segment = []
    for pos, (index, side, point) in enumerate(events):
        if ((pos and events[pos - 1][0] == index)
                or (pos + 1 < len(events) and events[pos + 1][0] == index)):
            if segment:
                yield segment
                segment = []
            continue
        if segment and segment[-1][0] == side:
            old = segment[-1][1]["price"]
            if ((side == "high" and point["price"] >= old)
                    or (side == "low" and point["price"] <= old)):
                segment[-1] = (side, point)
        else:
            segment.append((side, point))
    if segment:
        yield segment

