"""Additional strict-side wedge supports, using existing local swing pivots.

A short line-contact span is not a short structure: require the same
minimum confirmed support span and confirmation count as the normal
generator. Global structural pivots and first-anchor selection stay intact.
These alternatives are not usable for triangles or the non-strict side.
"""
from .candidate import DEFAULT_MIN_LINE_SPAN, build_candidate_lines
from pivots import find_pivots, confirmed_equal_extrema
from .triangle_boundaries import (
    anchor_order_possible, _alternation_filter, PIVOT_LEFT, PIVOT_RIGHT,
)
from .envelope_metrics import evaluate_strict_wedge_wicks


def _same_swing_outer_contacts(raw, local, opposite_raw, side):
    """Later confirmed outer wick, not a new structural swing or START."""
    kept = {p["index"] for p in local}
    last = None
    for point in raw:
        index = point["index"]
        if index in kept:
            last = point
            continue
        if last is None or any(last["index"] < p["index"] < index for p in opposite_raw):
            continue
        if (point["price"] > last["price"] if side == "upper"
                else point["price"] < last["price"]):
            yield point


def _extend_plateau_support(candidate, points, raw, side):
    """Recover one filtered real support of an already confirmed plateau ray.

    Only the existing minimum full support span may be missing. Neither
    anchor moves, and the added point must be on the contained side of
    the immutable ray. No change to global pivots or normal confirmation
    tolerances. The engine still evaluates the entire pair through END.
    """
    from .trendline import calculate_price
    from .candidate import DEFAULT_TOLERANCE_PERCENT, _error_percent

    a, b = candidate["anchor_index"], candidate["second_index"]
    last = candidate["points"][-1]["index"]
    if candidate["structure_span"] >= DEFAULT_MIN_LINE_SPAN:
        return None
    local_indices = {p["index"] for p in points}
    original_support = {p["index"] for p in candidate["points"]}
    for p in raw:
        i = p["index"]
        if i in local_indices or i <= last or i-a < DEFAULT_MIN_LINE_SPAN:
            continue
        price = calculate_price(candidate["line"], i)
        if price is None or (p["price"] > price if side=="upper" else p["price"] < price):
            continue
        error = _error_percent(p["price"], price)
        if error is None or error > DEFAULT_TOLERANCE_PERCENT:
            continue
        augmented = sorted([*points,p], key=lambda q:q["index"])
        for c in build_candidate_lines(augmented,min_line_span=1):
            if ((c["anchor_index"],c["second_index"]) == (a,b)
                    and {q["index"] for q in c["points"]} == original_support | {i}
                    and c["structure_span"] >= DEFAULT_MIN_LINE_SPAN):
                c["strict_wedge_plateau_span_support"] = i
                return c
    return None


def build_strict_wedge_support_lines(highs, lows, upper, lower, candles, current_index):
    if candles is None or current_index is None:
        return [], []
    # Same confirmed raw and local pivots as local_alternation_pivots.
    # Compute once; neither structural nor triangle pivot lists are changed.
    frame = candles.iloc[:current_index + 1].reset_index(drop=True).copy()
    raw_highs, raw_lows = find_pivots(frame, left=PIVOT_LEFT, right=PIVOT_RIGHT,
                                     min_change=0)
    local_highs = _alternation_filter(raw_highs, raw_lows)
    local_lows = _alternation_filter(raw_lows, raw_highs)
    result = []
    for side, pivots, local, existing, raw, opposite_raw in (
        ("upper", highs, local_highs, upper, raw_highs, raw_lows),
        ("lower", lows, local_lows, lower, raw_lows, raw_highs),
    ):
        structural = {p["index"] for p in pivots}
        seen = {(c["anchor_index"], c["second_index"]) for c in existing
                if isinstance(c, dict) and "anchor_index" in c and "second_index" in c}
        # Only consider the missing geometric support, not a new START.
        # Short contacts still need the normal full support span.
        extra = []
        for c in build_candidate_lines(local, min_line_span=1):
            key = (c["anchor_index"], c["second_index"])
            if key in seen or key[0] not in structural:
                continue
            if key[1] in structural and key[1] - key[0] >= DEFAULT_MIN_LINE_SPAN:
                continue
            if c["structure_span"] < DEFAULT_MIN_LINE_SPAN:
                continue
            slope = c["line"]["slope"]
            if not (slope < 0 if side == "upper" else slope > 0):
                continue
            c["strict_wedge_support"] = side
            seen.add(key)
            extra.append(c)
        # Equal-price turns supply the actual second contact only.
        # Do not let a new plateau silently extend the support of an
        # unrelated existing ray (AEVO historical negative control).
        col = "high" if side == "upper" else "low"
        for point in confirmed_equal_extrema(frame[col].to_numpy(dtype=float), col,
                                             PIVOT_LEFT, PIVOT_RIGHT):
            points = sorted([*local, point], key=lambda p:p["index"])
            for c in build_candidate_lines(points, min_line_span=1):
                key = (c["anchor_index"], c["second_index"])
                if key in seen or key[0] not in structural or key[1] != point["index"]:
                    continue
                slope = c["line"]["slope"]
                if not (slope < 0 if side == "upper" else slope > 0):
                    continue
                if c["structure_span"] < DEFAULT_MIN_LINE_SPAN:
                    c = _extend_plateau_support(c, points, raw, side)
                    if c is None:
                        continue
                c["strict_wedge_support"] = side
                seen.add(key)
                extra.append(c)
        # Recover only a missing secondary contact. Each candidate receives
        # one omitted point; other pivots and all normal support gates stay.
        for point in _same_swing_outer_contacts(raw, local, opposite_raw, side):
            points = sorted([*local, point], key=lambda p: p["index"])
            for c in build_candidate_lines(points):
                key = (c["anchor_index"], c["second_index"])
                if (key in seen or key[0] not in structural
                        or key[1] != point["index"]):
                    continue
                slope = c["line"]["slope"]
                if not (slope < 0 if side == "upper" else slope > 0):
                    continue
                c["strict_wedge_support"] = side
                c["strict_wedge_same_swing_contact"] = point["index"]
                seen.add(key)
                extra.append(c)
        result.append(extra)
    return result[0], result[1]


def restrict_recovered_strict_contacts(candidates):
    """Admit recovery only for an existing fresh, same-episode wick exception.

    No new episode or stale fallback can be created by the omitted contact.
    The clean alternative still competes under the ordinary selection key.
    """
    def key(candidate, contact):
        g = candidate["geometry"]
        family = (g.pair_metrics.get("anchor_sequence") or {}).get("family")
        if family not in ("falling", "rising"):
            return None
        strict, opposite = ((g.upper_line, g.lower_line) if family == "falling"
                            else (g.lower_line, g.upper_line))
        return (family, g.start_index, g.end_index, strict["anchor_index"],
                opposite["anchor_index"], opposite["second_index"],
                candidate["mode_priority"], contact)

    originals = set()
    for candidate in candidates:
        if (candidate.get("same_swing_contact") is None and candidate["fresh"]
                and candidate["strict_wick_exception"]):
            contact = candidate["geometry"].pair_metrics["strict_wick_exception_index"]
            k = key(candidate, contact)
            if k is not None:
                originals.add(k)

    return [c for c in candidates if c.get("same_swing_contact") is None or (
        c["fresh"] and not c["strict_wick_exception"]
        and key(c, c["same_swing_contact"]) in originals
    )]


def is_strict_wedge_support(candidate):
    return isinstance(candidate, dict) and bool(candidate.get("strict_wedge_support"))


def strict_support_pair_allowed(upper, lower):
    if is_strict_wedge_support(lower) and is_strict_wedge_support(upper):
        return False
    if is_strict_wedge_support(upper):
        return isinstance(lower, dict) and not lower.get("triangle_only") and lower.get("line", {}).get("slope", 0) < 0
    if is_strict_wedge_support(lower):
        return isinstance(upper, dict) and not upper.get("triangle_only") and upper.get("line", {}).get("slope", 0) > 0
    return True


def build_wedge_hull_support_lines(highs, lows, upper, lower, candles, current_index):
    """Recover clean two-contact wedge edges from global confirmed pivots.

    Non-strict hulls keep their existing proof. A strict edge can also
    recover a mandatory control contact omitted by the two-confirmation
    generator, but only from an existing later-contact line's own support.
    Both paths require pair-level and same-episode selection proof.
    No new structural pivots or tolerances.
    """
    if candles is None or current_index is None:
        return [], []
    result = []
    raw_pivots = None
    for side, points, existing in (("upper", highs, upper), ("lower", lows, lower)):
        seen = {(c["anchor_index"], c["second_index"]) for c in existing
                if isinstance(c, dict) and "second_index" in c}
        extra = []
        for c in build_candidate_lines(points, min_confirmations=1):
            key = (c["anchor_index"], c["second_index"])
            if key in seen or c["confirmations"] != 1:
                continue
            slope = c["line"]["slope"]
            strict = slope < 0 if side == "upper" else slope > 0
            if slope == 0:
                continue
            if strict and not any(
                isinstance(old, dict)
                and old.get("anchor_index") == key[0]
                and old.get("second_index", -1) > key[1]
                and any(p["index"] == key[1] for p in old.get("points", ()))
                for old in existing
            ):
                continue
            if evaluate_strict_wedge_wicks(c["line"], candles, side,
                                           c["second_index"], current_index) != []:
                continue
            if strict:
                c["strict_wedge_support"] = side
                c["strict_wedge_control_contact"] = key[1]
            else:
                c["wedge_hull_support"] = side
            seen.add(key)
            extra.append(c)
        # A local alternating swing may restore exactly one missing
        # ordinary confirmation of an existing two-contact hull. Keep
        # legacy hulls intact: the new alternative needs its own proof.
        if not any(c.get("wedge_hull_support") == side for c in extra):
            result.append(extra)
            continue
        if raw_pivots is None:
            raw_pivots = find_pivots(
                candles.iloc[:current_index+1].reset_index(drop=True).copy(),
                left=PIVOT_LEFT, right=PIVOT_RIGHT, min_change=0)
        raw_highs, raw_lows = raw_pivots
        raw, opposite_raw = ((raw_highs, raw_lows) if side == "upper"
                             else (raw_lows, raw_highs))
        local = _alternation_filter(raw, opposite_raw)
        global_indices = {p["index"] for p in points}
        recovered_lines = {(c["anchor_index"], c["second_index"]): c
                           for c in build_candidate_lines(local)}
        restored = []
        for c in extra:
            if c.get("wedge_hull_support") != side:
                continue
            key = (c["anchor_index"], c["second_index"])
            recovered = recovered_lines.get(key)
            if recovered is None:
                continue
            base_points = {p["index"] for p in c["points"]}
            support = {p["index"] for p in recovered["points"]}
            omitted = support - base_points
            if len(omitted) != 1 or omitted & global_indices or not base_points <= support:
                continue
            contact = next(iter(omitted))
            if not key[0] < contact < key[1]:
                continue
            restored.append(dict(recovered, wedge_hull_support=side,
                                 wedge_hull_local_confirmation=contact))
        extra.extend(restored)
        result.append(extra)
    return result[0], result[1]


def build_control_outer_lines(highs, lows, upper, lower, strict_upper,
                              strict_lower, candles, current_index):
    """Tight enclosing strict ray when a confirmed control ray is impossible.

    Reuse a later-contact candidate's first anchor and the opposite
    boundary's confirmed point 2. A closed wick is a geometric contact,
    not a structural pivot. Independent real-pivot support is mandatory.
    The existing same-episode selector still requires an admitted predecessor.
    """
    import math
    from .candidate import DEFAULT_TOLERANCE_PERCENT, _error_percent, _calculate_absolute_errors
    from .trendline import fit_anchor_trendline, calculate_price

    if candles is None or current_index is None or not 0 <= current_index < len(candles):
        return [], []
    frame = candles.iloc[:current_index+1]

    def complete_line(candidate):
        # Legacy evaluators may supply slope/intercept-only candidates.
        # They retain their normal evaluation path, but cannot attest
        # this source-dependent recovery without explicit anchor evidence.
        if not isinstance(candidate, dict):
            return False
        line = candidate.get("line")
        points = candidate.get("points")
        return (isinstance(line, dict) and bool(points)
                and all(line.get(k) is not None for k in (
                    "anchor_index", "second_index", "anchor_price",
                    "second_price", "slope"))
                and type(line["anchor_index"]) is int
                and type(line["second_index"]) is int
                and 0 <= line["anchor_index"] < line["second_index"] <= current_index-PIVOT_RIGHT)

    result = []
    for side, col, sign, pivots, originals, opposite in (
        ("upper", "high", 1, highs, upper+strict_upper, lower),
        ("lower", "low", -1, lows, lower+strict_lower, upper),
    ):
        extra, seen = [], set()
        for old in originals:
            if not complete_line(old) or old.get("strict_wedge_same_swing_contact") is not None:
                continue
            line = old["line"]
            a, later = line["anchor_index"], line["second_index"]
            if sign*line["slope"] >= 0 or old["points"][-1]["index"] != later:
                continue
            if a < 0 or later > current_index-PIVOT_RIGHT:
                continue
            price = float(line["anchor_price"])
            if not math.isfinite(price) or price <= 0 or float(frame[col].iloc[a]) != price:
                continue
            for other in opposite:
                if not complete_line(other):
                    continue
                ol = other["line"]
                b, end = ol["anchor_index"], ol["second_index"]
                if not (a < b < end < later and end == other["points"][-1]["index"]):
                    continue
                if not (line["slope"] < ol["slope"] < 0 if sign==1 else 0 < ol["slope"] < line["slope"]):
                    continue
                prior = [p for p in pivots if a < p["index"] < end]
                if len(prior) < 2:
                    continue
                control = max(prior,key=lambda p:p["index"])
                k = control["index"]
                if not any(p["index"] == k and p["price"] == control["price"] for p in old["points"]):
                    continue
                key = (a,b,end,k,float(ol["anchor_price"]),float(ol["second_price"]))
                if key in seen:
                    continue
                direct = fit_anchor_trendline([{"index":a,"price":price},control])
                breaches = evaluate_strict_wedge_wicks(direct,frame,side,end,current_index)
                if not breaches or not any(p["index"] < k and p["index"] in breaches for p in prior):
                    continue
                values = frame[col].iloc[a+1:end+1].to_numpy(dtype=float)
                if not all(math.isfinite(x) and x > 0 for x in values):
                    continue
                offset = max(range(1,len(values)+1),key=lambda j:sign*(values[j-1]-price)/j)
                contact_index = a+offset
                if not (k < contact_index < end and offset >= DEFAULT_MIN_LINE_SPAN
                        and contact_index not in {p["index"] for p in pivots}):
                    continue
                anchor = {"index":a,"price":price,"type":col}
                contact = {"index":contact_index,"price":float(values[offset-1]),
                           "type":col,"contact_kind":"CLOSED_WICK_NOT_CONFIRMED_PIVOT"}
                ray = fit_anchor_trendline([anchor,contact])
                if ray is None or sign*ray["slope"] >= 0:
                    continue
                errors = [(p,_error_percent(float(p["price"]),calculate_price(ray,p["index"]))) for p in prior]
                support = [p for p,e in errors if e is not None and e <= DEFAULT_TOLERANCE_PERCENT]
                if (len(support)<2 or control not in support
                        or not any(p["index"] in breaches and p["index"]<k for p in support)):
                    continue
                points = [anchor,*support,contact]
                absolute = _calculate_absolute_errors(ray,points)
                ray.update(points=len(points),confirmations=len(support),
                           error_mean=sum(absolute)/len(absolute),error_max=max(absolute),
                           structure_span=offset,support_ratio=len(support)/len(prior),
                           confirmation_error_percent=sum(e for _,e in errors if e is not None)/len(errors),
                           contact_kind=contact["contact_kind"])
                candidate = dict(points=points,line=ray,anchor_index=a,second_index=contact_index,
                    confirmations=len(support),support_ratio=len(support)/len(prior),structure_span=offset,
                    strict_wedge_support=side,strict_wedge_control_contact=k,
                    strict_wedge_control_outer={"price":float(control["price"]),
                        "opposite":(b,float(ol["anchor_price"]),end,float(ol["second_price"])),
                        "earlier_obstruction":tuple(p["index"] for p in support if p["index"]<k and p["index"] in breaches)})
                pair = (candidate,other) if sign==1 else (other,candidate)
                if control_anchor_pair_allowed(*pair,highs,lows,frame,current_index):
                    seen.add(key)
                    extra.append(candidate)
        result.append(extra)
    return result[0],result[1]


def control_anchor_pair_allowed(upper, lower, highs, lows, candles, current_index):
    """The control contact must precede the actual opposite episode extreme."""
    up = upper.get("strict_wedge_control_contact") if isinstance(upper, dict) else None
    low = lower.get("strict_wedge_control_contact") if isinstance(lower, dict) else None
    if up is None and low is None:
        return True
    if (up is not None and low is not None) or candles is None or current_index is None:
        return False
    strict, other = (upper, lower) if up is not None else (lower, upper)
    side, other_side, pivots, control = (
        ("upper", "low", highs, up) if up is not None else ("lower", "high", lows, low)
    )
    if (not isinstance(other, dict) or other.get("triangle_only")
            or is_strict_wedge_support(other) or other.get("wedge_hull_support")
            or other.get("short_extension_contact") or other.get("recovered_structural_start")):
        return False
    ul, ll = upper["line"], lower["line"]
    us, ls = ul["slope"], ll["slope"]
    if not (us < ls < 0 if side == "upper" else 0 < us < ls):
        return False
    start = min(ul["anchor_index"], ll["anchor_index"])
    end = other["points"][-1]["index"]
    outer = strict.get("strict_wedge_control_outer")
    if not (start <= strict["anchor_index"] < control < end <= current_index
            and end == other["second_index"]
            and strict["points"][-1]["index"] == (strict["second_index"] if outer else control)):
        return False
    if outer and (tuple(outer["opposite"]) != (other["anchor_index"],other["line"]["anchor_price"],
                                              other["second_index"],other["line"]["second_price"])
                  or not control < strict["second_index"] < end
                  or not outer.get("earlier_obstruction")):
        return False
    earlier = [p for p in pivots if start <= p["index"] < end]
    if not earlier or max(earlier, key=lambda p:p["index"])["index"] != control:
        return False
    try:
        values = candles[other_side].iloc[start:end+1]
        extreme = min(values) if side == "upper" else max(values)
        if float(extreme) != float(other["line"]["second_price"]):
            return False
        # The first occurrence owns point 2; equal later extremes do not transfer it.
        if next(i for i,v in enumerate(values, start) if v == extreme) != end:
            return False
    except (KeyError, TypeError, IndexError, ValueError, StopIteration):
        return False
    return evaluate_strict_wedge_wicks(strict["line"], candles, side, end, current_index) == []


def prefer_mandatory_control_contacts(candidates):
    """Replace only an already admitted later contact of the same episode."""
    def contacts(g):
        return tuple((line.get("anchor_index"), line.get("anchor_price"))
                     for line in (g.upper_line, g.lower_line))

    def pair(candidate):
        g = candidate["geometry"]
        seq = g.pair_metrics.get("anchor_sequence") or {}
        family = seq.get("family")
        if family not in ("rising", "falling") or not seq.get("valid"):
            return None
        strict, other = ((g.upper_line, g.lower_line) if family == "falling"
                         else (g.lower_line, g.upper_line))
        return g, family, strict, other

    additions = [i for i,c in enumerate(candidates)
                 if c["geometry"].pair_metrics.get("strict_wedge_control_contact") is not None]
    drop = set(additions)
    for i in additions:
        c = candidates[i]
        p = pair(c)
        if p is None or not c["fresh"] or c["strict_wick_exception"] or c["mode_priority"] != 1:
            continue
        g, family, strict, other = p
        control = g.pair_metrics["strict_wedge_control_contact"]
        for j,old in enumerate(candidates):
            if (j in additions or not old["fresh"] or old["strict_wick_exception"]
                    or old["mode_priority"] != c["mode_priority"]
                    or c["body_breaches"] > old["body_breaches"]):
                continue
            op = pair(old)
            if op is None:
                continue
            og, ofamily, os, oo = op
            if (ofamily != family or contacts(og) != contacts(g)
                    or og.start_index != g.start_index
                    or (oo.get("second_index"), oo.get("second_price")) !=
                       (other.get("second_index"), other.get("second_price"))
                    or not control < g.end_index < os.get("second_index", -1)
                    or og.end_index != os.get("second_index")):
                continue
            pm = og.pair_metrics
            if (pm.get("wedge_hull_support") or pm.get("recovered_structural_start")
                    or pm.get("countertrend_apex_recovery") or pm.get("short_extension_contact")):
                continue
            side = "upper" if family == "falling" else "lower"
            outer = g.pair_metrics.get("strict_wedge_control_outer")
            price = outer["price"] if outer else strict["second_price"]
            if not any(point["index"] == control and point["price"] == price
                       for point in og.candidate_points.get(side, ())):
                continue
            drop.discard(i)
            drop.add(j)
    return [c for i,c in enumerate(candidates) if i not in drop]


def recover_non_strict_full_span(short_lines, ordinary, side, candles, current_index):
    """Reuse a real short outer contact only once its full support spans 30 bars.

    The ordinary later-contact ray must start at the same pivot, include the
    earlier contact in its support and actually cross that confirmed wick.
    No extra pivots, tolerance change or relaxation of the full support span.
    """
    if candles is None or current_index is None:
        return []
    result = []
    for c in short_lines:
        slope = c["line"]["slope"]
        if not (slope > 0 if side == "upper" else slope < 0):
            continue
        if (c["confirmations"] < 2 or c["structure_span"] < DEFAULT_MIN_LINE_SPAN
                or c["points"][-1]["index"] <= c["second_index"]):
            continue
        for old in ordinary:
            if (old.get("anchor_index") != c["anchor_index"]
                    or old.get("second_index", -1) <= c["second_index"]
                    or not any(p["index"] == c["second_index"]
                               for p in old.get("points", ()))):
                continue
            breaches = evaluate_strict_wedge_wicks(
                old["line"], candles, side, old["points"][-1]["index"], current_index)
            if breaches is None or c["second_index"] not in breaches:
                continue
            alternative = dict(c, wedge_full_span_contact=side)
            alternative.pop("short_extension_contact", None)
            result.append(alternative)
            break
    return result


def non_strict_full_span_pair_allowed(upper, lower, candles, current_index):
    up, low = upper.get("wedge_full_span_contact"), lower.get("wedge_full_span_contact")
    if not up and not low:
        return True
    if (up and low) or candles is None or current_index is None:
        return False
    strict = lower if up else upper
    if any(strict.get(k) for k in (
            "triangle_only", "recovered_structural_start", "short_extension_contact",
            "wedge_hull_support", "strict_wedge_control_contact",
            "strict_wedge_control_outer", "strict_wedge_plateau_span_support",
            "strict_wedge_same_swing_contact")):
        return False
    us, ls = upper["line"]["slope"], lower["line"]["slope"]
    if not (0 < us < ls if up else us < ls < 0):
        return False
    end = max(upper["points"][-1]["index"], lower["points"][-1]["index"])
    return all(evaluate_strict_wedge_wicks(c["line"], candles, side, end, current_index) == []
               for c, side in ((upper, "upper"), (lower, "lower")))


def wedge_hull_pair_allowed(upper, lower, highs, lows, candles, current_index):
    """Extra two-contact edges may pair only with a regular strict boundary.

    Both boundaries must be wick-clean through the actual pair END, not
    through future breakout candles. The normal pair validator, anchor,
    locality, freshness and selection gates still run unchanged.
    """
    up = upper.get("wedge_hull_support") if isinstance(upper, dict) else None
    low = lower.get("wedge_hull_support") if isinstance(lower, dict) else None
    if not up and not low:
        return True
    if (up and low) or candles is None or current_index is None:
        return False
    counterpart = lower if up else upper
    if (not isinstance(counterpart, dict) or counterpart.get("triangle_only")
            or is_strict_wedge_support(counterpart)):
        return False
    ul, ll = upper["line"], lower["line"]
    us, ls = ul["slope"], ll["slope"]
    if not (0 < us < ls if up else us < ls < 0):
        return False
    if not anchor_order_possible(ul, ll, highs, lows):
        return False
    end = max(upper["points"][-1]["index"], lower["points"][-1]["index"])
    return (evaluate_strict_wedge_wicks(ul, candles, "upper", end, current_index) == []
            and evaluate_strict_wedge_wicks(ll, candles, "lower", end, current_index) == [])


def prefer_recovered_wedge_hulls(candidates, candles, comparison_only=(), rejected_triangles=()):
    """Replace only a proven defective competing boundary of the same episode.

    A recovered hull must share both strict contacts, the other second
    contact and END with a regular, equally canonical candidate. Its
    impulse origin must be exactly the old non-strict START, and its
    primary anchor the old secondary anchor. The old non-strict ray
    must actually cross a wick; the corrected pair must enclose both
    sides. Otherwise the recovered alternative cannot change selection.
    """
    def details(candidate, allow_countertrend=False):
        g = candidate["geometry"]
        pm = getattr(g, "pair_metrics", {}) or {}
        seq = pm.get("anchor_sequence") or {}
        family = seq.get("family")
        if family not in ("rising", "falling") or not (seq.get("valid") or (
                allow_countertrend and seq.get("countertrend_start_witness") is not None)):
            return None
        strict, other = ((g.upper_line, g.lower_line) if family == "falling"
                         else (g.lower_line, g.upper_line))
        key = (family, strict.get("anchor_index"), strict.get("second_index"),
               other.get("second_index"), g.end_index, candidate["mode_priority"])
        return g, pm, seq, strict, other, key

    originals = {}
    additions = []
    for i, candidate in enumerate(candidates):
        g = candidate["geometry"]
        pm = getattr(g, "pair_metrics", {}) or {}
        d = details(candidate, allow_countertrend=not pm.get("wedge_hull_support"))
        if pm.get("wedge_hull_support"):
            additions.append((i, candidate, d))
        elif d is not None:
            originals.setdefault(d[-1], []).append((i, candidate, d))
    # Separate evidence pool: these candidates can prove a replacement,
    # but cannot appear in the returned selection pool.
    for candidate in comparison_only:
        pm = candidate["geometry"].pair_metrics
        if pm.get("wedge_hull_support"):
            continue
        d = details(candidate, allow_countertrend=True)
        if d is not None:
            originals.setdefault(d[-1], []).append((None, candidate, d))
    if not additions:
        return candidates
    drop = {i for i, _, _ in additions}
    if candles is None:
        # No new source-dependent alternative in candle-free replay.
        return [c for i, c in enumerate(candidates) if i not in drop]
    for i, candidate, d in additions:
        if d is None or not candidate["fresh"] or candidate["strict_wick_exception"]:
            continue
        g, pm, seq, strict, other, key = d
        # A recovered ordinary local confirmation can also replace a
        # malformed triangle with the same first anchors, unchanged strict
        # ray and END. Require actual confirmed outer contact obstructing
        # its old ray, not just better score or another pattern family.
        recovered = pm.get("wedge_hull_local_confirmation")
        if (recovered is not None and candidate["mode_priority"] == 1
                and all(evaluate_strict_wedge_wicks(getattr(g, side + "_line"),
                            candles, side, g.end_index, g.current_index) == []
                        for side in ("upper", "lower"))):
            side = pm["wedge_hull_support"]
            col = "high" if side == "upper" else "low"
            other_key = (other["anchor_index"], other["anchor_price"])
            strict_key = tuple(strict[k] for k in (
                "anchor_index", "anchor_price", "second_index", "second_price"))
            witnesses = list(enumerate(candidates)) + [(None, old) for old in rejected_triangles]
            for j, old in witnesses:
                og = old["geometry"]
                opm = og.pair_metrics
                os = opm.get("anchor_sequence") or {}
                if (j == i or not old["fresh"] or os.get("family") != "triangle"
                        or not os.get("valid") or og.end_index != g.end_index
                        or og.start_index != g.start_index
                        or candidate["body_breaches"] > old["body_breaches"]
                        or opm.get("recovered_structural_start")
                        or opm.get("triangle_closed_wick") or os.get("extended_first_wave")):
                    continue
                old_other = getattr(og, side + "_line")
                old_strict = og.lower_line if side == "upper" else og.upper_line
                if ((old_other["anchor_index"],old_other["anchor_price"]) != other_key
                        or tuple(old_strict[k] for k in (
                            "anchor_index", "anchor_price", "second_index", "second_price")) != strict_key
                        or not old_other["second_index"] < other["second_index"] <= g.end_index):
                    continue
                breaches = evaluate_strict_wedge_wicks(old_other, candles, side,
                                                        g.end_index, g.current_index)
                if (breaches is not None and recovered in breaches
                        and other["second_index"] in breaches
                        and float(candles[col].iloc[other["second_index"]]) == other["second_price"]):
                    drop.discard(i)
                    if j is not None:
                        drop.add(j)
        if recovered is not None:
            continue
        if (seq.get("primary_anchor") != strict.get("anchor_index")
                or seq.get("secondary_anchor") != other.get("anchor_index")):
            continue
        side = pm["wedge_hull_support"]
        if side != ("lower" if key[0] == "falling" else "upper"):
            continue
        if any(evaluate_strict_wedge_wicks(getattr(g, s + "_line"), candles,
                    s, g.end_index, g.current_index) != [] for s in ("upper", "lower")):
            continue
        for j, old, od in originals.get(key, ()):
            og, _, os, _, oo, _ = od
            if (not old["fresh"] or old["strict_wick_exception"]
                    or candidate["body_breaches"] > old["body_breaches"]
                    or os.get("primary_anchor") != oo.get("anchor_index")
                    or os.get("primary_anchor") != seq.get("impulse_origin_index")
                    or os.get("secondary_anchor") != seq.get("primary_anchor")):
                continue
            breaches = evaluate_strict_wedge_wicks(oo, candles, side, og.end_index, og.current_index)
            if breaches:
                drop.discard(i)
                if j is not None:
                    drop.add(j)
    return [c for i, c in enumerate(candidates) if i not in drop]
