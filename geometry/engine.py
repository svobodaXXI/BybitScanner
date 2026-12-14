"""
geometry.engine

Р“Р»Р°РІРЅС‹Р№ РјРѕРґСѓР»СЊ Geometry Engine.

РЎРѕР±РёСЂР°РµС‚ РіРµРѕРјРµС‚СЂРёС‡РµСЃРєРёРµ РєР°РЅРґРёРґР°С‚С‹
Рё РІС‹Р±РёСЂР°РµС‚ Р»СѓС‡С€СѓСЋ РІР°Р»РёРґРёСЂРѕРІР°РЅРЅСѓСЋ РјРѕРґРµР»СЊ СЃС‚СЂСѓРєС‚СѓСЂС‹.

Pipeline:

Pivot Points
в†“
Candidate Engine
в†“
Candidate Filtering
в†“
Candidate Pairs
в†“
Geometry Evaluation
в†“
Validation Gate
в†“
Geometry Ranking
в†“
Validated Geometry Model

РќРµ СЃРѕРґРµСЂР¶РёС‚:

- Score;
- Signal;
- Telegram;
- С‚РѕСЂРіРѕРІС‹С… СЂРµС€РµРЅРёР№.
"""

from .validation.apex_quality import evaluate_apex_quality

from .candidate import (
    build_candidate_lines
)

from .filter import (
    filter_candidates
)

from .evaluation import (
    evaluate_candidate_pair
)

from .touches import _atr_series
from .envelope_metrics import evaluate_strict_wedge_wicks
from .pair_metrics import _triangle_impulse_leg, first_wave_extension_valid
from .wedge_boundaries import (
    build_strict_wedge_support_lines, is_strict_wedge_support, strict_support_pair_allowed,
    build_wedge_hull_support_lines, wedge_hull_pair_allowed, prefer_recovered_wedge_hulls,
    restrict_recovered_strict_contacts, control_anchor_pair_allowed,
    prefer_mandatory_control_contacts, build_control_outer_lines,
    recover_non_strict_full_span, non_strict_full_span_pair_allowed,
)

from .ranking import (
    rank_geometry
)

from .triangle_boundaries import (
    anchor_order_possible,
    build_triangle_only_lines,
    build_closed_wick_triangle_pairs,
    build_short_extension_lines,
    local_alternation_pivots,
    is_triangle_only
)

from .debug.logger import (
    debug
)


# A candidate may span at most this share of the analysed window. A structure
# stretched across almost the whole window is not a local formation; it only
# passes the span-proportional freshness gate because it is long.
GEOMETRY_MAX_STRUCTURE_SPAN_RATIO = 0.60

# One complete current pivot observation context: 3 left + center + 3 right.
# Explicit bounded rule, NOT automatically coupled to pivot configuration.
# Historical winners are stable for cutoffs 4..8; see the owning decision.
GEOMETRY_MAX_BODY_BREACH_RUN = 7


def _body_zone_breach_count(
    geometry
):
    """Count measured own-anchor..END breaches for the existing selection key.

    Legacy candle-free callers/stubs retain the old diagnostic count when the
    new measurement is unavailable; that is not a measured clean-envelope claim.
    """

    envelope_metrics = getattr(
        geometry,
        "envelope_metrics",
        {}
    ) or {}

    formation_fit = envelope_metrics.get("formation_body_fit")
    if formation_fit is not None:
        return sum(
            len(formation_fit[side]["body_breach_indices"])
            for side in ("upper", "lower")
        )

    breaches = (
        envelope_metrics.get(
            "body_zone_breaches"
        )
        or {}
    )

    return (
        len(breaches.get("upper_body_breach_indices") or [])
        + len(breaches.get("lower_body_breach_early_indices") or [])
        + len(breaches.get("lower_body_breach_late_indices") or [])
    )


def _is_candidate_local(
    geometry,
    current_index
):
    """
    Locality admission: span (end_index - start_index) must not exceed
    GEOMETRY_MAX_STRUCTURE_SPAN_RATIO of the analysed window
    (current_index + 1 bars).

    Uses only the existing start/end indices; no new tolerance or metric.
    A candidate without indices is not admitted. Without current_index the
    window length is unknown and the gate is not applied.
    """

    if current_index is None:
        return True

    start_index = getattr(geometry, "start_index", None)
    end_index = getattr(geometry, "end_index", None)

    if start_index is None or end_index is None:
        return False

    max_span = round(
        (current_index + 1)
        * GEOMETRY_MAX_STRUCTURE_SPAN_RATIO
    )

    return (end_index - start_index) <= max_span


def _is_boundary_structurally_valid(geometry):
    """Reject sustained body mismatch, never an isolated candle or post-END break.

    The shared evaluator already scopes each side to its own anchor..END.
    This replaces #180's independent pivot-plus-body veto: a confirmed outside
    pivot is neither required nor sufficient. No rescue of an emptied pool.
    Optional candle-free Geometry calls have no new body assessment.
    """
    envelope = getattr(geometry, "envelope_metrics", {}) or {}
    fit = envelope.get("formation_body_fit")
    if fit is None:
        return True
    return all(
        fit[side]["max_consecutive_breaches"] < GEOMETRY_MAX_BODY_BREACH_RUN
        for side in ("upper", "lower")
    )


def _is_anchor_sequence_valid(geometry):
    """Universal wedge anchor rule (owner authority; see
    DOCUMENTS/SCANNER_GEOMETRY_CURRENT_COURSE.md, "Universal wedge anchor
    rule"): a rising/falling wedge's first anchor must be the extreme ending
    the preceding directional impulse, and its second anchor the next
    meaningful, confirmed pivot on the opposite side of that SAME local
    episode -- not a later anchor from an unrelated later episode. Reuses
    the existing chronological-order `pair_metrics.anchor_sequence`
    evidence; no new metric or threshold. A pair that fails this can never
    be rescued by ranking, score or relaxed validation elsewhere.

    G-TRI-3: Triangle Compression candidates follow the same rule, so a
    triangle anchored across an older impulse is rejected, never rescued.
    """
    pair_metrics = getattr(geometry, "pair_metrics", {}) or {}
    anchor_sequence = pair_metrics.get("anchor_sequence") or {}
    if anchor_sequence.get("family") not in ("rising", "falling", "triangle"):
        return True
    return bool(anchor_sequence.get("valid", False))


def _is_candidate_fresh(
    geometry,
    freshness_predicate
):
    """
    Apply the INJECTED Pattern-layer freshness predicate to one candidate.

    Geometry never imports Wedge; wedge/analyzer.py supplies the predicate.
    Without a predicate every candidate stays eligible (previous behavior).
    """

    if freshness_predicate is None:
        return True

    apex = (
        getattr(
            geometry,
            "apex",
            None
        )
        or {}
    )

    apex_index = (
        apex.get("index")
        if isinstance(apex, dict)
        else None
    )

    return bool(
        freshness_predicate(
            getattr(geometry, "start_index", None),
            getattr(geometry, "end_index", None),
            apex_index,
            getattr(geometry, "current_index", None)
        )
    )


def _preserve_corrective_episode(candidates, candles):
    """Remove a proven nested tail of the same corrective wedge episode.

    The earlier pair must already be fresh and structurally admitted, have
    a clean strict side, and share the final opposite contact with the tail.
    The tail's START is exactly the earlier strict line's second contact.
    The earlier preceding impulse exceeds its first counter-wave, whereas
    the tail's local impulse does not. Otherwise keep the existing pool.
    No score, distance threshold, or new pivot is introduced.
    """
    if candles is None:
        return candidates

    owners = set()
    tails = {}
    for i, candidate in enumerate(candidates):
        if not candidate["fresh"]:
            continue
        g = candidate["geometry"]
        pm = getattr(g, "pair_metrics", {}) or {}
        seq = pm.get("anchor_sequence") or {}
        family = seq.get("family")
        side = {"falling": "high", "rising": "low"}.get(family)
        if side is None or not seq.get("valid"):
            continue
        strict = g.upper_line if side == "high" else g.lower_line
        opposite = g.lower_line if side == "high" else g.upper_line
        origin = seq.get("impulse_origin_index")
        start = seq.get("primary_anchor")
        second = seq.get("secondary_anchor")
        contact = strict.get("second_index")
        end = g.end_index
        if any(v is None for v in (origin, start, second, contact, end)):
            continue
        if not (0 <= origin < start < second <= end < len(candles)):
            continue
        if strict.get("anchor_index") != start or opposite.get("anchor_index") != second:
            continue
        if opposite.get("second_index") != end:
            continue
        try:
            terminal_price = float(candles[side].iloc[start])
            other_side = "low" if side == "high" else "high"
            impulse = abs(terminal_price - float(candles[other_side].iloc[origin]))
            first_wave = abs(terminal_price - float(candles[other_side].iloc[second]))
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        if impulse <= first_wave:
            tails[i] = (family, start, end)
        elif (not candidate["strict_wick_exception"]
              and second < contact < end):
            owners.add((family, contact, end))

    return [candidate for i, candidate in enumerate(candidates)
            if i not in tails or tails[i] not in owners]


def _preserve_triangle_episode(candidates, candles):
    """Retain an admitted triangle over a nested tail of its first wave.

    Require the identical opposite boundary, a chronologically earlier
    confirmed first side and its wick-clean outer contour through END.
    A later contact outside that completed contour cannot redefine it as
    a wedge with the same START. Independent episodes still compete using
    the existing ranking; no validation or freshness gate is changed.
    """
    if candles is None:
        return candidates

    def ray_key(line):
        return tuple(line.get(k) for k in
                     ("anchor_index", "second_index", "anchor_price", "slope", "intercept"))

    removed = set()
    for owner in candidates:
        g = owner["geometry"]
        seq = g.pair_metrics.get("anchor_sequence") or {}
        if not (owner["fresh"] and seq.get("valid") and seq.get("family") == "triangle"):
            continue
        a, b = seq.get("primary_anchor"), seq.get("secondary_anchor")
        if a is None or b is None or not a < b:
            continue
        upper_first = g.upper_line.get("anchor_index") == a
        first, opposite = ((g.upper_line, g.lower_line) if upper_first
                           else (g.lower_line, g.upper_line))
        side = "upper" if upper_first else "lower"
        contact, end = first.get("second_index"), g.end_index
        if (opposite.get("anchor_index") != b or contact is None or end is None
                or not b < contact <= end
                or evaluate_strict_wedge_wicks(first, candles, side, end, len(candles)-1) != []):
            continue
        for i, rival in enumerate(candidates):
            if rival is owner or not rival["fresh"]:
                continue
            h = rival["geometry"]
            hs = h.pair_metrics.get("anchor_sequence") or {}
            if not hs.get("valid") or hs.get("family") not in ("triangle", "rising", "falling"):
                continue
            rf, ro = ((h.upper_line, h.lower_line) if upper_first
                      else (h.lower_line, h.upper_line))
            if ray_key(ro) != ray_key(opposite):
                continue
            start, second = rf.get("anchor_index"), rf.get("second_index")
            if start is None or second is None:
                continue
            # The competing ray starts inside the already owned first wave
            # and ends no later than its established outer contact.
            nested = b < start < second <= contact and hs.get("primary_anchor") == b
            # The same frozen START is reclassified using a later breakout
            # contact, not a new independent first wave.
            breakout = False
            if (start == a and end < second < len(candles)
                    and hs.get("primary_anchor") == a
                    and hs.get("family") in ("rising", "falling")):
                breaches = evaluate_strict_wedge_wicks(first, candles, side, second, len(candles)-1)
                breakout = breaches is not None and second in breaches
            if nested or breakout:
                removed.add(i)

    return [candidate for i, candidate in enumerate(candidates) if i not in removed]


def _pivot_keys(points):
    return {(point["index"], float(point["price"])) for point in points}


def _line_anchor_key(line):
    try:
        return line["anchor_index"], float(line["anchor_price"])
    except (KeyError, TypeError, ValueError):
        return None


def _recovered_start_lines(local_points, global_keys):
    # Reuse the normal candidate construction and bounded filter. Only
    # previously omitted, confirmed alternating starts enter this pool.
    if not (_pivot_keys(local_points) - global_keys):
        return []
    return filter_candidates([
        candidate for candidate in build_candidate_lines(local_points)
        if _line_anchor_key(candidate["line"]) not in global_keys
    ])


def _uses_recovered_start(upper_line, lower_line, global_keys, local_keys):
    if not local_keys[0] or not local_keys[1]:
        return False
    u, l = _line_anchor_key(upper_line), _line_anchor_key(lower_line)
    return (
        (u not in global_keys[0] or l not in global_keys[1])
        and u in local_keys[0] and l in local_keys[1]
    )


def _recovered_impulse_valid(upper_line, lower_line, highs, lows):
    # A recovered local pivot is not evidence of a significant terminal
    # impulse by itself. Reuse the established TRI-START coarse-leg rule
    # for newly admitted starts only; leave legacy wedge pairs unchanged.
    upper, lower = _line_anchor_key(upper_line), _line_anchor_key(lower_line)
    if upper is None or lower is None or upper[0] == lower[0]:
        return False
    if upper[0] < lower[0]:
        side, a, b, same, opposite = "high", upper, lower, highs, lows
    else:
        side, a, b, same, opposite = "low", lower, upper, lows, highs
    _, valid = _triangle_impulse_leg(side, a[0], a[1], b[1], same, opposite)
    return valid


def _recover_countertrend_apex(deferred, comparisons):
    """Admit a distant-apex replacement only with exact same-episode proof.

    The rejected regular pair attests A->B->C; the replacement starts at
    B, then C, preserves the strict boundary and both later contacts/END.
    All original gates except apex distance must already hold. No other
    candidate is relaxed and the rejected comparison never enters ranking.
    """
    def contact(line, second=False):
        key = "second" if second else "anchor"
        return (line.get(key + "_index"), line.get(key + "_price"))

    def boundaries(g, family):
        return ((g.lower_line, g.upper_line) if family == "rising"
                else (g.upper_line, g.lower_line))

    recovered = []
    for candidate in deferred:
        g = candidate["geometry"]
        seq = g.pair_metrics["anchor_sequence"]
        family = seq["family"]
        strict, other = boundaries(g, family)
        for previous in comparisons:
            old = previous["geometry"]
            os = old.pair_metrics["anchor_sequence"]
            if (not previous["fresh"] or previous["mode_priority"] != 1
                    or previous["strict_wick_exception"]
                    or previous.get("same_swing_contact") is not None
                    or os.get("family") != family
                    or not old.validation.get("valid")
                    or old.end_index != g.end_index):
                continue
            old_strict, old_other = boundaries(old, family)
            if (contact(strict) != contact(old_strict)
                    or contact(strict, True) != contact(old_strict, True)
                    or contact(other, True) != contact(old_other, True)
                    or os.get("primary_anchor") != old_other.get("anchor_index")
                    or os.get("primary_anchor") != seq.get("impulse_origin_index")
                    or os.get("secondary_anchor") != strict.get("anchor_index")
                    or os.get("countertrend_start_witness") != seq.get("primary_anchor")
                    or os.get("third_pivot_index") != seq.get("secondary_anchor")
                    or seq.get("primary_anchor") != strict.get("anchor_index")
                    or seq.get("secondary_anchor") != other.get("anchor_index")):
                continue
            quality = evaluate_apex_quality(g.upper_line, g.lower_line, g.apex,
                g.start_index, g.end_index, max_ratio=float("inf"))
            if not quality["valid"]:
                continue
            # Explicitly retain the former failed distance check as evidence.
            g.pair_metrics["countertrend_apex_recovery"] = {
                "rejected_start": os["primary_anchor"],
                "replacement_start": seq["primary_anchor"],
                "original_apex_quality": g.validation["checks"]["apex_quality"],
            }
            quality["reason"] = "Distant apex accepted for proven same-episode anchor correction"
            g.validation = dict(g.validation, valid=True, failed_checks=[],
                checks=dict(g.validation["checks"], apex_quality=quality))
            recovered.append(dict(candidate, score=rank_geometry(g)))
            break
    return recovered


def analyze_geometry(
    highs,
    lows,
    current_index=None,
    candles=None,
    freshness_predicate=None
):
    """
    Р“Р»Р°РІРЅР°СЏ С„СѓРЅРєС†РёСЏ Р°РЅР°Р»РёР·Р° РіРµРѕРјРµС‚СЂРёРё.

    РџСЂРёРЅРёРјР°РµС‚:

    highs:
        Pivot High С‚РѕС‡РєРё

    lows:
        Pivot Low С‚РѕС‡РєРё

    current_index:
        РёРЅРґРµРєСЃ РїРѕСЃР»РµРґРЅРµР№ РґРѕСЃС‚СѓРїРЅРѕР№
        СЂС‹РЅРѕС‡РЅРѕР№ СЃРІРµС‡Рё

    Р’РѕР·РІСЂР°С‰Р°РµС‚:

        Р»СѓС‡С€СѓСЋ РІР°Р»РёРґРёСЂРѕРІР°РЅРЅСѓСЋ
        РіРµРѕРјРµС‚СЂРёС‡РµСЃРєСѓСЋ РјРѕРґРµР»СЊ.
    """

    if (
        len(highs) < 4
        or
        len(lows) < 4
    ):
        return None

    #
    # 1. Candidate generation
    #

    upper_candidates = build_candidate_lines(
        highs
    )

    lower_candidates = build_candidate_lines(
        lows
    )

    debug(
        "GEOMETRY",
        {
            "raw_upper":
                len(upper_candidates),

            "raw_lower":
                len(lower_candidates)
        }
    )

    #
    # 2. Candidate filtering
    #

    upper_candidates = filter_candidates(
        upper_candidates
    )

    lower_candidates = filter_candidates(
        lower_candidates
    )

    debug(
        "GEOMETRY",
        {
            "filtered_upper":
                len(upper_candidates),

            "filtered_lower":
                len(lower_candidates)
        }
    )

    #
    # 2b. Triangle-only boundary lines (RSR-ANCHORS-4)
    #
    # Two-point hull edges (T) and lines from local alternation-aware
    # pivots (Q). Added after filtering and admitted below only for a
    # Triangle Compression pair; global pivot lists stay unchanged.
    #

    triangle_upper, triangle_lower = build_triangle_only_lines(
        highs,
        lows,
        upper_candidates,
        lower_candidates,
        current_index,
        candles=candles,
        max_span=(
            round((current_index + 1) * GEOMETRY_MAX_STRUCTURE_SPAN_RATIO)
            if current_index is not None
            else None
        )
    )

    strict_upper, strict_lower = build_strict_wedge_support_lines(
        highs, lows, upper_candidates, lower_candidates, candles, current_index
    )
    control_upper, control_lower = build_control_outer_lines(
        highs, lows, upper_candidates, lower_candidates, strict_upper, strict_lower,
        candles, current_index
    )
    hull_upper, hull_lower = build_wedge_hull_support_lines(
        highs, lows, upper_candidates, lower_candidates, candles, current_index
    )
    wick_pairs = build_closed_wick_triangle_pairs(
        highs,lows,candles,current_index,
        max_span=(round((current_index+1)*GEOMETRY_MAX_STRUCTURE_SPAN_RATIO)
                  if current_index is not None else None),
    )
    # Recover a confirmed alternating swing omitted by the global same-side
    # price filter. Its candidate pair must use the SAME structural pivot
    # context in both the early chronology gate and the full evaluator.
    # Do not replace the global pivots or change ordinary pairs.
    local_highs, local_lows, triangle_raw_pivots = local_alternation_pivots(
        candles, current_index, return_raw=True)
    local_keys = (_pivot_keys(local_highs), _pivot_keys(local_lows))
    global_keys = (set(), set())
    recovered_upper, recovered_lower = [], []
    if local_keys[0] and local_keys[1]:
        global_keys = (_pivot_keys(highs), _pivot_keys(lows))
        recovered_upper = _recovered_start_lines(local_highs, global_keys[0])
        recovered_lower = _recovered_start_lines(local_lows, global_keys[1])
    for candidate in recovered_upper + recovered_lower:
        candidate["recovered_structural_start"] = True

    # Only B's shorter real outer contact may recover the excluded line.
    # No global span/confirmation change and no combination of exceptions.
    short_upper, short_lower = ([], [])
    if candles is not None:
        short_upper = build_short_extension_lines(highs, "high", current_index, candles)
        short_lower = build_short_extension_lines(lows, "low", current_index, candles)
    span_upper = recover_non_strict_full_span(short_upper, upper_candidates, "upper", candles, current_index)
    span_lower = recover_non_strict_full_span(short_lower, lower_candidates, "lower", candles, current_index)
    upper_candidates = upper_candidates + span_upper + short_upper + triangle_upper + strict_upper + control_upper + hull_upper + [u for u,l in wick_pairs] + recovered_upper

    lower_candidates = lower_candidates + span_lower + short_lower + triangle_lower + strict_lower + control_lower + hull_lower + [l for u,l in wick_pairs] + recovered_lower

    if (
        not upper_candidates
        or
        not lower_candidates
    ):
        return None

    #
    # 3. Evaluation РІСЃРµС… РїР°СЂ
    #

    ranked_candidates = []
    countertrend_comparisons = []
    rejected_triangle_comparisons = []
    distant_apex_candidates = []

    # ATR(14) depends on the CLOSED candle window, not on the candidate
    # lines. Compute it once, then reuse its exact pandas values across
    # every upper/lower pair. No persistent cache or future-candle reuse.
    window_atr = _atr_series(candles) if candles is not None else None
    atr_kwargs = (
        {"atr_series": window_atr, "touch_cache": {}}
        if window_atr is not None else {}
    )

    for upper_candidate in upper_candidates:

        for lower_candidate in lower_candidates:

            upper_episode = (upper_candidate.get("triangle_wick_episode")
                             if isinstance(upper_candidate, dict) else None)
            lower_episode = (lower_candidate.get("triangle_wick_episode")
                             if isinstance(lower_candidate, dict) else None)
            if upper_episode != lower_episode:
                continue

            uses_recovery = False
            if (local_keys[0] and local_keys[1]
                    and isinstance(upper_candidate, dict)
                    and isinstance(lower_candidate, dict)):
                uses_recovery = _uses_recovered_start(
                    upper_candidate.get("line"), lower_candidate.get("line"),
                    global_keys, local_keys
                )
            if any(isinstance(c, dict) and c.get("recovered_structural_start")
                   for c in (upper_candidate, lower_candidate)) and not uses_recovery:
                continue
            pair_highs, pair_lows = (local_highs, local_lows) if uses_recovery else (highs, lows)
            if uses_recovery:
                # The two-contact wedge-hull exception requires a regular
                # counterpart and existing episode witness. Do not combine
                # two independent recovery exceptions.
                if any(c.get("wedge_hull_support")
                       for c in (upper_candidate, lower_candidate)):
                    continue
                if not _recovered_impulse_valid(
                    upper_candidate["line"], lower_candidate["line"], pair_highs, pair_lows
                ):
                    continue
                us, ls = upper_candidate["line"]["slope"], lower_candidate["line"]["slope"]
                if not ((us > 0 and ls > 0) or (us < 0 and ls < 0) or (us < 0 < ls)):
                    continue
                if not anchor_order_possible(upper_candidate["line"], lower_candidate["line"],
                                             pair_highs, pair_lows):
                    continue

            short_up = isinstance(upper_candidate, dict) and upper_candidate.get("short_extension_contact")
            short_low = isinstance(lower_candidate, dict) and lower_candidate.get("short_extension_contact")
            if short_up or short_low:
                if short_up and short_low or uses_recovery:
                    continue
                other = lower_candidate if short_up else upper_candidate
                if (not isinstance(other, dict) or is_triangle_only(other) or is_strict_wedge_support(other)
                        or other.get("wedge_hull_support")
                        or other.get("recovered_structural_start")):
                    continue
                ul, ll = upper_candidate["line"], lower_candidate["line"]
                if (ul.get("anchor_index") is None or ll.get("anchor_index") is None
                        or (ul["anchor_index"] > ll["anchor_index"]) != bool(short_up)
                        or not first_wave_extension_valid(ul, ll, pair_highs, pair_lows)):
                    continue

            span_contact = next((c.get("wedge_full_span_contact")
                                 for c in (upper_candidate, lower_candidate)
                                 if isinstance(c, dict) and c.get("wedge_full_span_contact")), None)
            if span_contact and (uses_recovery or not non_strict_full_span_pair_allowed(
                    upper_candidate, lower_candidate, candles, current_index)):
                continue
            if not strict_support_pair_allowed(upper_candidate, lower_candidate):
                continue
            plateau_support = next((c.get("strict_wedge_plateau_span_support")
                                    for c in (upper_candidate, lower_candidate)
                                    if isinstance(c, dict) and c.get("strict_wedge_plateau_span_support") is not None), None)
            if plateau_support is not None:
                # A missing raw support is not permission to combine
                # unrelated recovery paths or waive the impulse gate.
                if uses_recovery or short_up or short_low or any(
                    c.get("triangle_only") or c.get("wedge_hull_support")
                    or c.get("strict_wedge_control_contact") is not None
                    or c.get("strict_wedge_same_swing_contact") is not None
                    for c in (upper_candidate, lower_candidate)
                ) or not _recovered_impulse_valid(
                    upper_candidate["line"], lower_candidate["line"], pair_highs, pair_lows
                ):
                    continue
            control_contact = next((c.get("strict_wedge_control_contact")
                                    for c in (upper_candidate, lower_candidate)
                                    if isinstance(c, dict) and c.get("strict_wedge_control_contact") is not None), None)
            if control_contact is not None and (uses_recovery or not control_anchor_pair_allowed(
                    upper_candidate, lower_candidate, local_highs or pair_highs,
                    local_lows or pair_lows, candles, current_index)):
                continue
            if not wedge_hull_pair_allowed(upper_candidate, lower_candidate,
                                           pair_highs, pair_lows, candles, current_index):
                continue
            if (is_strict_wedge_support(upper_candidate) or
                    is_strict_wedge_support(lower_candidate)) and not anchor_order_possible(
                        upper_candidate["line"], lower_candidate["line"], pair_highs, pair_lows):
                continue

            #
            # 3a. A Triangle-only line pairs only into a Triangle: falling
            # upper and rising lower slope (the same rule that sets
            # anchor_sequence.family). Skip other pairs before evaluation.
            #

            if (
                is_triangle_only(upper_candidate)
                or is_triangle_only(lower_candidate)
            ) and not (
                upper_candidate["line"].get("slope", 0) < 0
                and lower_candidate["line"].get("slope", 0) > 0
                and anchor_order_possible(
                    upper_candidate["line"],
                    lower_candidate["line"],
                    pair_highs,
                    pair_lows
                )
            ):
                continue

            geometry = evaluate_candidate_pair(
                upper_candidate,
                lower_candidate,
                highs=pair_highs,
                lows=pair_lows,
                current_index=current_index,
                candles=candles,
                triangle_raw_pivots=triangle_raw_pivots,
                admission_validation_only=True,
                **atr_kwargs
            )

            if geometry is None:
                continue
            if control_contact is not None:
                geometry.pair_metrics["strict_wedge_control_contact"] = control_contact
                outer = next((c.get("strict_wedge_control_outer") for c in
                              (upper_candidate, lower_candidate) if c.get("strict_wedge_control_outer")), None)
                if outer:
                    geometry.pair_metrics["strict_wedge_control_outer"] = outer

            # Carry the origin of the additional pair into cached/replayed
            # evaluations, so recovery cannot be reclassified as stale
            # legacy geometry merely because its generating lines are absent.
            if uses_recovery:
                geometry.pair_metrics["recovered_structural_start"] = True

            #
            # Short-contact recovery requires the ordinary evaluator's
            # complete positive contour proof, not merely a feasible start.
            if short_up or short_low:
                seq = geometry.pair_metrics.get("anchor_sequence") or {}
                if not (seq.get("valid") and seq.get("extended_first_wave")
                        and seq.get("extension_outer_contour_valid")):
                    continue
                geometry.pair_metrics["short_extension_contact"] = True

            # 3b. Triangle-only lines never form any other family.
            #

            if (
                is_triangle_only(upper_candidate)
                or is_triangle_only(lower_candidate)
            ) and (
                (getattr(geometry, "pair_metrics", {}) or {})
                .get("anchor_sequence", {})
                .get("family")
                != "triangle"
            ):
                continue

            #
            # 4. Validation Gate
            #
            # РўРѕР»СЊРєРѕ РІР°Р»РёРґРёСЂРѕРІР°РЅРЅР°СЏ РіРµРѕРјРµС‚СЂРёСЏ
            # РґРѕРїСѓСЃРєР°РµС‚СЃСЏ Рє Ranking.
            #

            validation = getattr(
                geometry,
                "validation",
                {}
            )

            distant_apex = False
            if not validation.get("valid", False):
                pm = getattr(geometry, "pair_metrics", {}) or {}
                seq = pm.get("anchor_sequence") or {}
                distant_apex = (
                    candles is not None
                    and validation.get("failed_checks") == ["apex_quality"]
                    and validation.get("checks", {}).get("apex_quality", {}).get("reason") == "Apex extension too large"
                    and seq.get("family") in ("rising", "falling")
                    and seq.get("valid")
                    and pm.get("geometry_mode") == "CANONICAL"
                    and pm.get("strict_wick_exception_index") is None
                    and not seq.get("extended_first_wave")
                    and not pm.get("wedge_hull_support")
                    and not pm.get("recovered_structural_start")
                    and not pm.get("short_extension_contact")
                    and not any(is_strict_wedge_support(c) for c in (upper_candidate, lower_candidate))
                    and _is_candidate_fresh(geometry, freshness_predicate)
                )
                if not distant_apex:
                    continue

            #
            # 4b. Locality admission
            #
            # A non-local candidate never enters the pool, and there is no
            # fallback to it: an empty pool means no geometry.
            #

            if not _is_candidate_local(
                geometry,
                current_index
            ):
                continue

            #
            # 4c. Boundary-validity admission
            #
            # Sustained body mismatch on either own-anchor..END interval
            # rejects the pair. Isolated excursions and post-END breakouts
            # cannot independently invalidate a formation.
            #

            if not _is_boundary_structurally_valid(
                geometry
            ):
                continue

            #
            # 4d. Universal wedge anchor admission
            #
            # Owner rule: a rising/falling wedge's first anchor must be the
            # preceding impulse's terminal extreme, its second anchor the
            # next confirmed opposite-side pivot of that same episode. A
            # pair anchored across two unrelated episodes never enters the
            # pool, and there is no fallback rescue through ranking/score.
            #

            comparison_only = False
            if not _is_anchor_sequence_valid(geometry):
                pm = getattr(geometry, "pair_metrics", {}) or {}
                seq = pm.get("anchor_sequence") or {}
                comparison_only = (
                    seq.get("countertrend_start_witness") is not None
                    and pm.get("countertrend_comparison_mode") in ("CANONICAL", "EXPLORATORY")
                    and not pm.get("wedge_hull_support")
                    and not pm.get("recovered_structural_start")
                    and not pm.get("short_extension_contact")
                    and _is_candidate_fresh(geometry, freshness_predicate)
                )
                if not comparison_only:
                    continue

            # A structurally rejected triangle is never admitted to the
            # ranking or stale fallback. Keep a fresh, otherwise valid
            # episode only as a witness for the existing hull correction.
            if geometry.pair_metrics.get("triangle_outer_extreme_crossed"):
                if not comparison_only and not distant_apex and _is_candidate_fresh(
                        geometry, freshness_predicate):
                    rejected_triangle_comparisons.append(dict(
                        geometry=geometry, fresh=True, mode_priority=0,
                        strict_wick_exception=False,
                        body_breaches=_body_zone_breach_count(geometry)))
                continue

            #
            # 5. Geometry Ranking
            #
            # РўРѕР»СЊРєРѕ РєР°С‡РµСЃС‚РІРѕ РіРµРѕРјРµС‚СЂРёРё.
            # РќРµ С‚РѕСЂРіРѕРІС‹Р№ Score.
            #

            geometry_score = rank_geometry(
                geometry
            )

            pair_metrics = getattr(
                geometry,
                "pair_metrics",
                {}
            ) or {}

            geometry_mode = pair_metrics.get(
                "geometry_mode",
                "EXPLORATORY"
            )

            if comparison_only:
                geometry_mode = pair_metrics["countertrend_comparison_mode"]
            mode_priority = (
                1
                if geometry_mode == "CANONICAL"
                else 0
            )

            # A newly recovered two-contact edge is a fresh formation
            # alternative only. Do not introduce new stale diagnostics into
            # the legacy fallback pool (INJ frozen control).
            if (pair_metrics.get("recovered_structural_start") or pair_metrics.get("wedge_hull_support") or pair_metrics.get("triangle_closed_wick") or (pair_metrics.get("anchor_sequence") or {}).get("extended_first_wave")) and not _is_candidate_fresh(
                    geometry, freshness_predicate):
                continue

            if control_contact is not None and (comparison_only or distant_apex
                    or not _is_candidate_fresh(geometry, freshness_predicate)):
                continue

            if span_contact:
                if (comparison_only or distant_apex or mode_priority != 1
                        or pair_metrics.get("strict_wick_exception_index") is not None
                        or (pair_metrics.get("anchor_sequence") or {}).get("extended_first_wave")
                        or not _is_candidate_fresh(geometry, freshness_predicate)):
                    continue
                pair_metrics["wedge_full_span_contact"] = span_contact
            if plateau_support is not None:
                if (comparison_only or distant_apex or mode_priority != 1
                        or not _is_candidate_fresh(geometry, freshness_predicate)):
                    continue
                pair_metrics["strict_wedge_plateau_span_support"] = plateau_support

            (countertrend_comparisons if comparison_only else distant_apex_candidates
             if distant_apex else ranked_candidates).append(
                {
                    "geometry":
                        geometry,

                    "mode_priority":
                        mode_priority,

                    "strict_wick_exception":
                        pair_metrics.get("strict_wick_exception_index") is not None,

                    "same_swing_contact":
                        next((c.get("strict_wedge_same_swing_contact")
                              for c in (upper_candidate, lower_candidate)
                              if is_strict_wedge_support(c)), None),

                    "body_breaches":
                        _body_zone_breach_count(
                            geometry
                        ),

                    "score":
                        geometry_score,

                    "fresh":
                        _is_candidate_fresh(
                            geometry,
                            freshness_predicate
                        )
                }
            )

    #
    # 5b. Eligibility and selection
    #
    # Stale candidates are excluded BEFORE ranking so a clean-but-stale
    # structure can never displace a fresh one. If nothing is fresh, the
    # unfiltered pool is kept so downstream detection keeps reporting the
    # same geometry with detected=False instead of losing it entirely.
    #
    # Order: CANONICAL first (unchanged), then prefer no strict-side exception,
    # then fewer own-anchor..END body breaches,
    # then the existing geometry_score. Scores are not recalculated.
    #

    ranked_candidates.extend(_recover_countertrend_apex(distant_apex_candidates, countertrend_comparisons))
    ranked_candidates = restrict_recovered_strict_contacts(ranked_candidates)
    ranked_candidates = prefer_mandatory_control_contacts(ranked_candidates)
    eligible_candidates = [
        candidate
        for candidate in ranked_candidates
        if candidate["fresh"]
    ]

    if not eligible_candidates:
        eligible_candidates = ranked_candidates
    else:
        # Resolve proven same-episode ownership before comparing fit quality.
        eligible_candidates = _preserve_corrective_episode(eligible_candidates, candles)
        eligible_candidates = _preserve_triangle_episode(eligible_candidates, candles)
        eligible_candidates = prefer_recovered_wedge_hulls(
            eligible_candidates, candles, comparison_only=countertrend_comparisons,
            rejected_triangles=rejected_triangle_comparisons
        )

    best_geometry = None

    if eligible_candidates:

        best_candidate = max(
            eligible_candidates,
            key=lambda candidate: (
                candidate["mode_priority"],
                not candidate["strict_wick_exception"],
                -candidate["body_breaches"],
                candidate["score"]
            )
        )

        best_geometry = best_candidate["geometry"]
        best_score = best_candidate["score"]

    #
    # 6. РўРѕР»СЊРєРѕ РІР°Р»РёРґРёСЂРѕРІР°РЅРЅР°СЏ РјРѕРґРµР»СЊ
    #

    if best_geometry is not None:

        pair_metrics = getattr(
            best_geometry,
            "pair_metrics",
            {}
        ) or {}

        envelope_metrics = getattr(
            best_geometry,
            "envelope_metrics",
            {}
        ) or {}

        upper_envelope = (
            envelope_metrics.get("upper")
            or {}
        )

        lower_envelope = (
            envelope_metrics.get("lower")
            or {}
        )

        debug(
            "GEOMETRY_BEST",
            {
                "score":
                    best_score,

                "current_index":
                    getattr(
                        best_geometry,
                        "current_index",
                        None
                    ),

                "upper_anchor":
                    best_geometry.upper_line.get(
                        "anchor_index"
                    ),

                "lower_anchor":
                    best_geometry.lower_line.get(
                        "anchor_index"
                    ),

                "upper_slope":
                    best_geometry.upper_line.get(
                        "slope"
                    ),

                "lower_slope":
                    best_geometry.lower_line.get(
                        "slope"
                    ),

                "common_start":
                    pair_metrics.get(
                        "common_start"
                    ),

                "common_span":
                    pair_metrics.get(
                        "common_span"
                    ),

                "shared_span":
                    pair_metrics.get(
                        "shared_structure_span"
                    ),

                "upper_support":
                    upper_envelope.get(
                        "support_count"
                    ),

                "upper_support_span":
                    upper_envelope.get(
                        "support_span"
                    ),

                "lower_support":
                    lower_envelope.get(
                        "support_count"
                    ),

                "lower_support_span":
                    lower_envelope.get(
                        "support_span"
                    )
            }
        )

    return best_geometry


def analyze_ascending_triangle(candles, current_index, freshness_predicate, *, direction="LONG"):
    """Opt-in geometry family for #1627, using the existing evaluation gates.

    Not connected to Scanner/Robot until the new family has a complete
    pattern and snapshot consumer contract. A caller must supply the normal
    Pattern-layer freshness predicate; no stale fallback for this family.
    """
    from .ascending_triangle import build_ascending_triangle_pairs

    if (candles is None or current_index is None
            or not 0 <= current_index < len(candles)
            or not callable(freshness_predicate)):
        return None
    prefix = candles.iloc[:current_index+1]
    atr = _atr_series(prefix)
    touch_cache = {}
    max_span = round((current_index+1)*GEOMETRY_MAX_STRUCTURE_SPAN_RATIO)
    candidates = []
    for upper, lower, highs, lows, sequence in build_ascending_triangle_pairs(
            prefix, current_index, max_span, direction=direction):
        geometry = evaluate_candidate_pair(
            upper, lower, highs=highs, lows=lows, current_index=current_index,
            candles=prefix, atr_series=atr, touch_cache=touch_cache,
            ascending_sequence=sequence,
        )
        if (geometry is None or not geometry.validation.get("valid", False)
                or not geometry.pair_metrics.get("true_converging", False)
                or not _is_candidate_local(geometry, current_index)
                or not _is_boundary_structurally_valid(geometry)
                or not _is_candidate_fresh(geometry, freshness_predicate)):
            continue
        geometry.geometry_family = sequence["family"]
        candidates.append(geometry)
    return max(candidates, key=rank_geometry, default=None)
