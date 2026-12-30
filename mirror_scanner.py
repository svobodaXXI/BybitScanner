"""Scanner -> MIRROR level observation (#613 integration of ``mirror_levels``).

One Scanner pass, per symbol and timeframe, on the snapshot the Scanner already
fetched (its newest, possibly open candle excluded):

    pattern boundaries of this snapshot (Wedge / Triangle geometry, HORN, Ikigai Box, L-shape)
  + confirmed swing zones (``mirror_levels.swing``)
  -> one deduplicated ``LevelRegistry`` per symbol/timeframe (repeated scans and
     several sources of one real level reconcile into the first registered level)
  -> ``mirror_levels.tracker`` over the closed candles not yet consumed
     (``geometry.naked_retest`` breakout / first retest, 5m ambiguity settled by
     ``retest_calibration.fine_resolver`` on the same pass's 1m candles)
  -> MIRROR candidate = fresh, confident naked breakout of an untested level
  -> durable state file + append-only journal + one Telegram card per event.

FVG / iFVG are recorded quality attributes only; they never create, admit or
reject a candidate. Nothing here trades: every candidate carries the existing
``mirror_retest_robot_bridge.observe_for_robot`` result (``executable=False``,
``admission_allowed=False``) and the common ``prepare_robot_handoff`` capability
answer. The PAPER Robot reads these candidates (``mirror_retest_robot.scanner_level_sources``)
as RETEST campaigns for its own Box attempts in the campaign direction.

Standalone MIRROR entry (``BYBITSCANNER_MIRROR_STANDALONE_ROBOT=1`` only;
owner decisions 2026-10-25): a 5m untested horizontal-level campaign watches
closed 5m and 1m candles independently. A Nison-style Hammer after a decline,
Hanging Man after a rise, or the existing directional Engulfing becomes
eligible only when its *immediately following* closed candle closes beyond
the pattern's real-body boundary (not its wick). Entry reference = that next
close; structural STOP = pattern extreme; TAKE = 100 % at first level retest.
The common Robot still owns the one-tick STOP buffer, the 1.5% limit, net RR
>=2 with fees/slippage, R0, admission and all executions. Doji/Inverted Hammer
are not standalone entry triggers. No look-ahead or cross-TF agreement.

Durability: the state (registry, tracker records, pending notifications) is
replaced atomically before any Telegram send; a pending card is re-sent after a
crash (at least once), a delivered one never. An unreadable state file is never
overwritten: the symbol/timeframe is skipped and the error journaled, so a
tested level can never be rediscovered as a new untested one.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import json
import hashlib
import os
from pathlib import Path
import re
import time
from typing import Any, Mapping, Sequence

from geometry.double_extremum import (
    attach_auxiliary_reversal, build_auxiliary_reversal_evidence,
)
from geometry.naked_retest import NakedRetestError, PHASE_CAMPAIGN_ACTIVE
from mirror_levels.imbalance import detect_fvgs, replay as replay_fvg
from mirror_levels.levels import (
    LevelRegistry, MirrorLevel, MirrorLevelError, SOURCE_SWING_ZONE, horizontal_level,
    levels_from_geometry, levels_from_l_shape, timeframe_ms, same_level,
    mirror_level_allowed, mirror_breakout_allowed, mirror_frozen_entry_allowed,
)
from mirror_levels.swing import confirmed_pivots, swing_levels
from mirror_levels.tracker import (
    STATUS_DATA_BLOCKED, STATUS_RETESTED, STATUS_UNPROVEN, STATUS_UNTESTED, STATUS_WAITING,
    new_record, track,
)
from retest_calibration import causal_atr_series, fine_resolver

ENV_FLAG = "BYBITSCANNER_MIRROR_OBSERVATION"
ROOT_ENV = "BYBITSCANNER_MIRROR_EVIDENCE_DIR"
DEFAULT_ROOT = Path(__file__).resolve().parent / "runtime" / "terminal" / "mirror_levels"  # gitignored
STATE_DIR = "state"
EVENTS_FILE = "events.jsonl"
STATE_VERSION = "mirror-scanner-1"
PATTERN = "MIRROR"

ATR_PERIOD = 14
MERGE_TOLERANCE_ATR = 0.25          # same real level: within 0.25 ATR (the swing-zone tolerance)
FRESH_BREAKOUT_CANDLES = 2          # a live breakout closed at most 2 closed candles ago
MIN_BREAKOUT_BODY_ATR = 0.5         # provisional observation threshold; not a trading rule
MIN_MIRROR_RETEST_POTENTIAL_PERCENT = Decimal("0.7")  # owner: minimum gross distance to first retest
WAITING_EXPIRY_CANDLES = 400        # an unbroken level whose last anchor left two Scanner windows
RETENTION_MS = 3 * 86_400_000       # finished records are kept 3 days for the Terminal

LIFECYCLE_TRACKING = "TRACKING"
LIFECYCLE_DONE = "DONE"
LIFECYCLE_REJECTED = "REJECTED"

WEDGE_ENGINE_PATTERNS = frozenset({"Rising Wedge", "Falling Wedge", "Triangle Compression"})

# Why a detected MIRROR candidate cannot reach PAPER on its own (shown in Terminal, never bypassed here).
PAPER_BLOCKERS = (
    "standalone_mirror_entry_off_until_owner_enables_BYBITSCANNER_MIRROR_STANDALONE_ROBOT",
)

STANDALONE_LEVEL_TIMEFRAME = "5"      # its breakout identity equals the Robot's own 5m campaign replay
CONFIRMATION_TIMEFRAMES = ("5", "1")
CONFIRMATION_ENGULFING = "ENGULFING"
CONFIRMATION_HAMMER = "HAMMER"
CONFIRMATION_HANGING_MAN = "HANGING_MAN"
# Engineering interpretation of Nison's "very little or no" upper shadow.
# The book does NOT give this numerical cut-off; not a profitability claim.
HAMMER_MAX_UPPER_TO_BODY = "0.50"
ENTRY_STOP_KIND = "REVERSAL_FORMATION_EXTREME"
ENTRY_MIN_NET_RR = 2                  # owner: Net RR >= 2:1 with fees and slippage

_SAFE_SYMBOL = re.compile(r"^[A-Z0-9]+$")


class MirrorStateError(RuntimeError):
    """The durable state cannot be trusted; it is left untouched."""


def mirror_observation_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Observation is disabled unless explicitly enabled by the owner profile."""
    return (os.environ if environ is None else environ).get(ENV_FLAG) == "1"


def evidence_root(root=None) -> Path:
    if root is not None:
        return Path(root)
    override = os.environ.get(ROOT_ENV, "").strip()
    return Path(override) if override else DEFAULT_ROOT


def append_event(record: Mapping[str, Any], root=None) -> None:
    """Append one fsynced JSON line, the Scanner observation-journal format (``horn_scanner``)."""
    directory = evidence_root(root)
    directory.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"recorded_at_ms": int(time.time() * 1000), **record}, ensure_ascii=False, default=str)
    with open(directory / EVENTS_FILE, "a", encoding="utf-8") as handle:
        handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())


# --- candles and sources ------------------------------------------------------------------------

def closed_rows(frame, timeframe: str) -> list[dict[str, Any]]:
    """Scanner OHLC frame (``time`` = open ms) as closed-candle mappings."""

    step = timeframe_ms(timeframe)
    return [{"open_time_ms": int(t), "close_time_ms": int(t) + step, "open": float(o),
             "high": float(h), "low": float(lo), "close": float(c), "closed": True}
            for t, o, h, lo, c in zip(frame["time"], frame["open"], frame["high"],
                                      frame["low"], frame["close"])]


def _with_parent(levels, parent: Mapping[str, Any]):
    return [replace(level, provenance={**level.provenance, **parent}) for level in levels]


def box_source_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Ikigai Box boundaries are a MIRROR source exactly when the Scanner scans Box signals."""
    return (os.environ if environ is None else environ).get("BYBITSCANNER_IKIGAI_BOX_SIGNALS") == "1"


def collect_levels(symbol: str, timeframe: str, candles, *, wedge_result=None,
                   horn_observation=None, l_shape_observation=None,
                   box_source: bool | None = None) -> list[MirrorLevel]:
    """Every level this snapshot can know at its latest closed candle (no look-ahead).

    ``candles`` is the Scanner frame including its newest, possibly open candle.
    Wedge/Triangle geometry uses the original Scanner decision candle when
    supplied; other detectors keep their own closed prefix. Detector failures
    drop only that source.
    """

    closed = candles.iloc[:-1].reset_index(drop=True)
    times = [int(t) for t in candles["time"]]
    closed_times = times[:-1]
    out: list[MirrorLevel] = []

    if isinstance(wedge_result, Mapping) and wedge_result.get("pattern") in WEDGE_ENGINE_PATTERNS:
        pattern = str(wedge_result["pattern"])
        # Scanner freezes its cutoff BEFORE the OHLC request. Its exact
        # decision may differ from the independent MIRROR closed prefix.
        # Older callers without a source timestamp use the closed-prefix
        # contract; never guess when an explicit source timestamp is invalid.
        decision_index = len(closed_times) - 1
        if "scanner_source_candle_time_ms" in wedge_result:
            source_time = wedge_result["scanner_source_candle_time_ms"]
            decision_index = (
                times.index(source_time)
                if type(source_time) is int and times.count(source_time) == 1
                else -1
            )
        engine_levels = _with_parent(
            levels_from_geometry(symbol=symbol, timeframe=timeframe, pattern=pattern,
                                 geometry=wedge_result.get("geometry") or {},
                                 candle_times_ms=times, decision_index=decision_index),
            {"parent_pattern": pattern,
             "parent_formation_id": wedge_result.get("scanner_formation_id")})
        if pattern in ("Rising Wedge", "Falling Wedge", "Triangle Compression"):
            # Preserve each selected level's original opposite boundary for
            # chart evidence, independently of registry alias reconciliation.
            # The existing side policy still decides eligibility: one Wedge
            # side, both Triangle sides. The nested copy is never registered.
            for level in engine_levels:
                if not mirror_level_allowed(level):
                    continue
                counterpart = next((other for other in engine_levels
                                    if other.side != level.side), None)
                if counterpart is not None:
                    level = replace(level, provenance={
                        **level.provenance,
                        "chart_only_counterpart": counterpart.to_dict(),
                    })
                out.append(level)
        else:
            out += engine_levels

    # HORN/Broadening has a separate strategy; it cannot originate MIRROR.

    try:
        formation = (l_shape_observation or {}).get("formation")
        if formation is None:
            from geometry.l_shape import detect_l_shape
            formation = detect_l_shape(closed)
        if formation is not None:
            out += _with_parent(
                levels_from_l_shape(symbol=symbol, timeframe=timeframe, formation=formation,
                                    candle_times_ms=closed_times, known_at_breakout_open=True),
                {"parent_pattern": "L-shape",
                 "parent_formation_id": f"l_shape:{formation.direction}:"
                                        f"{closed_times[int(formation.extreme_index)]}"})
    except Exception as error:
        print(f"{symbol:<15} {timeframe}m MIRROR L-shape source skipped: {type(error).__name__}")

    # Box can confirm an existing MIRROR campaign but never originate one.
    out += list(swing_levels(closed_rows(closed, timeframe), symbol=symbol, timeframe=timeframe))
    return [level for level in out if mirror_level_allowed(level)]

def _source_entry(level: MirrorLevel) -> dict[str, Any]:
    return {"level_id": level.level_id, "source": level.source, "pattern": level.pattern,
            "parent_pattern": level.provenance.get("parent_pattern"),
            "parent_formation_id": level.provenance.get("parent_formation_id"),
            "confirmed_at_ms": level.confirmed_at_ms}


# --- durable state ------------------------------------------------------------------------------

def state_path(symbol: str, timeframe: str, root=None) -> Path:
    return evidence_root(root) / STATE_DIR / f"{symbol}_{timeframe}.json"


def empty_state(symbol: str, timeframe: str) -> dict[str, Any]:
    return {"state_version": STATE_VERSION, "symbol": symbol, "timeframe": timeframe,
            "registry": LevelRegistry().to_dict(), "records": {}, "pending_notifications": [],
            "updated_at_ms": None}


def retired_candidate_breakout_groups(state: Mapping[str, Any]) -> set[tuple[int, str]]:
    """Compact risk witnesses survive removal of old visual/tracker records.

    A missing field is the legacy format; malformed witnesses must never be
    interpreted as an empty risk history.
    """
    items = state.get("retired_candidate_breakouts", [])
    if not isinstance(items, list):
        raise ValueError("invalid retired MIRROR breakout history")
    groups = set()
    for item in items:
        if (not isinstance(item, list) or len(item) != 2
                or type(item[0]) is not int or item[0] < 0
                or item[1] not in ("LONG", "SHORT")):
            raise ValueError("invalid retired MIRROR breakout identity")
        groups.add((item[0], item[1]))
    return groups


def load_state(symbol: str, timeframe: str, root=None) -> dict[str, Any]:
    path = state_path(symbol, timeframe, root)
    if not path.exists():
        return empty_state(symbol, timeframe)
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if (state.get("state_version") != STATE_VERSION or state.get("symbol") != symbol
                or state.get("timeframe") != timeframe):
            raise ValueError("state identity mismatch")
        LevelRegistry.from_dict(state["registry"])
        if not isinstance(state["records"], dict) or not isinstance(state["pending_notifications"], list):
            raise ValueError("state structure")
        retired_candidate_breakout_groups(state)
        return state
    except (OSError, ValueError, KeyError, TypeError, MirrorLevelError) as exc:
        raise MirrorStateError(f"{path.name}: {type(exc).__name__}: {exc}") from exc


def save_state(state: Mapping[str, Any], root=None) -> None:
    path = state_path(state["symbol"], state["timeframe"], root)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(state, handle, ensure_ascii=False, sort_keys=True, default=str)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


# --- lifecycle ----------------------------------------------------------------------------------

def _robot_handoff(level: MirrorLevel, record: Mapping[str, Any]) -> dict[str, Any]:
    """The existing Robot boundary's answer for this candidate: observation, never admission."""

    from mirror_retest_robot_bridge import observe_for_robot
    from pattern_robot_integration import is_robot_executable_signal

    observation = observe_for_robot(boundary_id=level.level_id, state=record["naked_retest"])
    snapshot = {"pattern": PATTERN, "symbol": level.symbol, "scanner_observational_only": True,
                "mirror_level_id": level.level_id}
    return {**observation.__dict__,
            "robot_handoff_executable": is_robot_executable_signal(snapshot, timeframe=level.timeframe),
            "paper_admission": "NOT_AUTHORIZED", "paper_blockers": list(PAPER_BLOCKERS)}


def _retest_potential_percent(target: float | Decimal, reference: float | Decimal) -> Decimal:
    """Gross retest distance relative to the confirmed close, in percent.

    The target is the frozen boundary at the relevant candle CLOSE. This
    measures geometry only; Robot net RR / fees / slippage still gate entries.
    """
    price = Decimal(str(reference))
    level = Decimal(str(target))
    if not price.is_finite() or not level.is_finite() or price <= 0 or level <= 0:
        return Decimal("0")
    return abs(level - price) * Decimal("100") / price


def _prior_wick_rejection(level: MirrorLevel, rows, breakout_open_ms: int) -> str | None:
    """Only an untouched source ray may initiate a new naked MIRROR breakout.

    Check closed candles after formation END for engine Wedges (including the
    pivot-confirmation interval), or after the existing source-specific cutoff,
    and before breakout. A candle's
    exact wick timestamp is unknown within OHLC; a possible penetration of a
    sloping boundary therefore rejects the candidate rather than assuming a
    pristine level. Missing historical bars cannot establish untouchedness.
    This read-only gate does not revise a previously confirmed campaign.
    """
    anchor_ms = max(at for at, _ in level.anchors)
    step = timeframe_ms(level.timeframe)
    # For multi-touch swing zones the first anchor is obsolete when a
    # subsequent formative wick has already pierced it. Checking only AFTER
    # the second pivot confirmation silently reuses this stale anchor.
    # A standalone one-pivot source, or a pattern, starts at its own
    # causal confirmation instead; never count pre-source formation there.
    source_pivots = level.provenance.get("pivots") or ()
    first = (anchor_ms + step
             if level.source == SOURCE_SWING_ZONE and len(source_pivots) >= 2
             else max(anchor_ms + step, int(level.confirmed_at_ms)))
    # Formation contacts through END belong to the frozen geometry. A later
    # wick cannot be excused by the delay before the final pivot is confirmed.
    # Legacy engine compression patterns without exact END cannot prove
    # this interval clean. Do not infer it from a later rescan or revise
    # previously judged campaigns.
    if (level.pattern in ("Rising Wedge", "Falling Wedge", "Triangle Compression")
            and "decision_index" in level.provenance):
        end_ms = level.provenance.get("formation_end_open_ms")
        if (type(end_ms) is not int or end_ms < anchor_ms
                or end_ms + step > level.confirmed_at_ms
                or (end_ms - anchor_ms) % step):
            return "prior_wick_history_unavailable"
        first = end_ms + step
    # L-shape permits equal trough contacts; MIRROR requires a pristine ray.
    # Its extreme is the source anchor, not the later breakout decision.
    if level.pattern == "L-shape":
        first = anchor_ms + step
    if first >= breakout_open_ms:
        return None
    earlier = [r for r in rows if first <= int(r["open_time_ms"]) < breakout_open_ms]
    if not earlier or int(earlier[0]["open_time_ms"]) != first:
        return "prior_wick_history_unavailable"
    cursor = first
    for row in earlier:
        at = int(row["open_time_ms"])
        if at != cursor or int(row["close_time_ms"]) != at + step:
            return "prior_wick_history_unavailable"
        boundary_min = min(level.price_at(at), level.price_at(at + step))
        boundary_max = max(level.price_at(at), level.price_at(at + step))
        # Equal contact also means the ray is no longer provably untouched.
        if ((level.side == "upper" and float(row["high"]) >= boundary_min)
                or (level.side == "lower" and float(row["low"]) <= boundary_max)):
            return "prior_wick_breached_level"
        cursor = at + step
    if cursor != breakout_open_ms:
        return "prior_wick_history_unavailable"
    return None


def _fresh_pivots_inside_confirmed_zones(levels, highs, lows, rows) -> list[MirrorLevel]:
    """Reveal untouched confirmed pivots when a two-touch swing zone becomes known.

    The two-touch zone is an evidence source, NOT permission to reuse its
    earlier wick anchor after that ray has already been pierced. A pivot
    within the formation can be a separate dated mirror target, but it is
    only published once the parent zone was causally confirmed. Require
    complete closed OHLC from the pivot through that confirmation to prove
    the newly proposed ray remained untouched.
    """
    by_time = {int(c["open_time_ms"]): c for c in rows}
    result: dict[str, MirrorLevel] = {}
    for zone in levels:
        if zone.source != SOURCE_SWING_ZONE or len(zone.provenance.get("pivots") or ()) < 2:
            continue
        step = timeframe_ms(zone.timeframe)
        origin = int(zone.anchors[0][0])
        known = int(zone.confirmed_at_ms)
        # The owner permits a new source to REPLACE a damaged old ray,
        # not extra trade candidates beside an intact two-touch zone.
        # Check the complete causal formation prefix; a gap cannot prove
        # the parent was invalid, even if a later pivot itself is pristine.
        cursor = origin + step
        old_ray_damaged = False
        while cursor < known:
            row = by_time.get(cursor)
            if row is None or int(row["close_time_ms"]) != cursor + step:
                break
            if ((zone.side == "upper" and float(row["high"]) >= zone.price_at(cursor))
                    or (zone.side == "lower" and float(row["low"]) <= zone.price_at(cursor))):
                old_ray_damaged = True
            cursor += step
        if cursor != known or not old_ray_damaged:
            continue
        for pivot in (highs if zone.side == "upper" else lows):
            t, p = int(pivot["pivot_at_ms"]), float(pivot["price"])
            if not (origin < t and int(pivot["confirmed_at_ms"]) <= known):
                continue
            cursor = t + step
            untouched = True
            while cursor < known:
                row = by_time.get(cursor)
                if (row is None or int(row["close_time_ms"]) != cursor + step
                        or (float(row["high"]) >= p if zone.side == "upper"
                            else float(row["low"]) <= p)):
                    untouched = False
                    break
                cursor += step
            if not untouched or cursor != known:
                continue
            renewed = horizontal_level(
                symbol=zone.symbol, timeframe=zone.timeframe,
                source=SOURCE_SWING_ZONE, pattern=None, side=zone.side,
                price=p, anchor_time_ms=t, confirmed_at_ms=known, touches=1,
                provenance={"source": "untouched_confirmed_pivot_in_swing_zone",
                            "formation_level_id": zone.level_id,
                            "pivot_confirmed_at_ms": int(pivot["confirmed_at_ms"])},
            )
            result[renewed.level_id] = renewed
    return list(result.values())


def _judge_breakout(level: MirrorLevel, record: Mapping[str, Any], latest_close_ms: int, step: int, *, prior_rows=None) -> str | None:
    """Rejection reason of a naked breakout as a live MIRROR candidate, or None (candidate)."""

    breakout = record["naked_retest"]["breakout"]
    if prior_rows is not None:
        prior_rejection = _prior_wick_rejection(level, prior_rows, int(breakout["open_time_ms"]))
        if prior_rejection is not None:
            return prior_rejection
    age = (latest_close_ms - int(breakout["close_time_ms"])) // step
    if age > FRESH_BREAKOUT_CANDLES:
        return f"stale_breakout:{age}_candles_before_latest_close"
    evidence = record.get("breakout_evidence") or {}
    body_atr = evidence.get("body_atr")
    if body_atr is None:
        return "breakout_atr_unavailable"
    if body_atr < MIN_BREAKOUT_BODY_ATR:
        return f"weak_breakout_body:{body_atr:.2f}_atr"
    # The first MIRROR retest is the target, not the wick excursion.
    # Compare the CLOSED breakout candle with the frozen level at its close.
    # Keep rejected breakouts in durable history, but do not publish a weak
    # campaign as a candidate or hand it to PAPER.
    potential = _retest_potential_percent(
        level.boundary.price_at(int(breakout["close_time_ms"])),
        breakout["close"],
    )
    if potential < MIN_MIRROR_RETEST_POTENTIAL_PERCENT:
        return "retest_potential_below_0_7_percent"
    return None


def _duplicate_breakout(level_id, level, record, records, registry) -> str | None:
    """Suppress duplicate *real boundaries*, not independent valid levels.\n\n    One closed candle may genuinely cross two still-untouched price levels.\n    Keep their distinct source IDs and retest targets; identical geometry is\n    already reconciled in LevelRegistry and stays deduplicated here.\n    """

    breakout = record["naked_retest"]["breakout"]
    for other_id, other in records.items():
        other_level = registry.levels.get(other_id)
        other_breakout = other["naked_retest"].get("breakout")
        if (other_id != level_id and other.get("candidate") and other_level is not None
                and same_level(other_level, level, 0.0) and other_breakout is not None
                and other_breakout["open_time_ms"] == breakout["open_time_ms"]
                and other_breakout["direction"] == breakout["direction"]):
            return f"duplicate_breakout_of:{other_id}"
    return None


# Compatibility aliases keep existing MIRROR callers and focused regressions
# stable; all candle recognition is shared, while confirmation/application
# remains owned by the MIRROR campaign policy below.
from geometry.reversal_patterns import (
    directional_engulfing as _engulfing,
    closed_candle_numbers as _candle_numbers,
    confirms_next_body_close as _next_close_confirms,
    is_nison_lower_wick,
)


def _nison_hammer(candle: Mapping[str, Any], direction: str,
                  preceding: Sequence[Mapping[str, Any]]) -> bool:
    return is_nison_lower_wick(
        candle, direction, preceding, upper_to_body=HAMMER_MAX_UPPER_TO_BODY,
    )


def _entry_terms(level: MirrorLevel, record: Mapping[str, Any], candle: Mapping[str, Any],
                 timeframe: str, *, confirmation_kind: str,
                 formation: Sequence[Mapping[str, Any]]) -> tuple[dict[str, Any] | None, str | None]:
    """Frozen standalone entry terms: following close, preceding formation STOP."""
    from decimal import Decimal
    import robot_l_shape
    from mirror_retest_robot import PAPER_FEE_RATE, STOP_SLIPPAGE_FRACTION

    direction = record["naked_retest"]["breakout"]["campaign_direction"]
    reference = Decimal(str(candle["close"]))
    stop = (min(Decimal(str(x["low"])) for x in formation) if direction == "LONG"
            else max(Decimal(str(x["high"])) for x in formation))
    target = Decimal(str(level.boundary.price_at(int(candle["close_time_ms"]))))
    sign = 1 if direction == "LONG" else -1
    if not ((reference - stop) * sign > 0 and (target - reference) * sign > 0):
        return None, "entry_geometry_invalid"
    # Price may approach the retest boundary after the breakout; recheck
    # the actual confirmation close, not only the campaign's original signal.
    if _retest_potential_percent(target, reference) < MIN_MIRROR_RETEST_POTENTIAL_PERCENT:
        return None, "entry_retest_potential_below_0_7_percent"
    try:
        rr = robot_l_shape.net_reward_risk(direction, entry_price=reference, stop_price=stop,
                                           target_price=target, fee_rate=PAPER_FEE_RATE,
                                           exit_slippage_fraction=STOP_SLIPPAGE_FRACTION)
    except robot_l_shape.RobotLShapeError:
        return None, "entry_net_rr_unavailable"
    if rr < ENTRY_MIN_NET_RR:
        return None, f"entry_net_rr_below_2:{rr:.2f}"
    breakout = record["naked_retest"]["breakout"]
    return {
        "direction": direction, "source_timeframe": timeframe,
        "breakout_time_ms": int(candle["open_time_ms"]),
        "reference": str(reference), "target": str(target), "stop": str(stop), "structural_stop": str(stop),
        "stop_kind": ENTRY_STOP_KIND,
        "potential_percent": str(abs(target - reference) / reference * 100),
        "reward_risk": str(rr),
        "level_id": level.level_id, "level_timeframe": level.timeframe, "level_source": level.source,
        "level_side": level.side, "level_breakout_direction": breakout["direction"],
        "level_pattern": level.pattern, "level_breakout_close_ms": int(breakout["close_time_ms"]),
        "confirmation": {"kind": confirmation_kind, "timeframe": timeframe,
                         **{key: candle[key] for key in ("open_time_ms", "close_time_ms", "open", "high", "low",
                                                         "close")},
                         "formation": [{key: source[key] for key in
                                        ("open_time_ms", "close_time_ms", "open", "high", "low", "close")}
                                       for source in formation]},
    }, None


def _standalone_confirmations(level: MirrorLevel, record: dict[str, Any], frames: Mapping[str, Sequence],
                              latest_close: int) -> list[dict[str, Any]]:
    """Closed 5m/1m separately: pattern first, immediately following close second.

    No trade from the formation candle alone, no later/missing confirmation,
    and nothing after the first retest of the horizontal MIRROR level.
    """
    if (level.timeframe != STANDALONE_LEVEL_TIMEFRAME or not level.is_horizontal
            or record.get("candidate") is not True or record.get("lifecycle") != LIFECYCLE_TRACKING
            or record.get("status") != STATUS_UNTESTED):
        return []
    breakout = record["naked_retest"]["breakout"]
    if not mirror_breakout_allowed(level, breakout):
        return []
    direction = breakout["campaign_direction"]
    price = level.boundary.price_at(int(breakout["close_time_ms"]))
    cursors = record.setdefault("entry_cursors", {})
    found = []
    for timeframe in CONFIRMATION_TIMEFRAMES:
        step = timeframe_ms(timeframe)
        rows = [row for row in frames.get(timeframe) or ()
                if int(row["open_time_ms"]) >= int(breakout["open_time_ms"])
                and int(row["close_time_ms"]) <= latest_close
                and row.get("closed") is True]
        cursor = int(cursors.get(timeframe) or breakout["close_time_ms"])
        # i is the confirmation candle. A Hammer/Hanging Man needs two candles
        # *before* the formation for its local directional context.
        for i in range(2, len(rows)):
            current, previous = rows[i], rows[i - 1]
            if int(current["close_time_ms"]) <= cursor or int(current["open_time_ms"]) < int(breakout["close_time_ms"]):
                continue
            cursor = int(current["close_time_ms"])
            # No entry if the target was touched by any candle in this formation.
            # The 5m tracker also guards historical first retests outside this window.
            engulf_formation = rows[i - 2:i]
            pattern = None
            kind = None
            if (_engulfing(engulf_formation[0], engulf_formation[1], direction)
                    and _next_close_confirms(engulf_formation, current, direction, step)):
                pattern, kind = engulf_formation, CONFIRMATION_ENGULFING
            elif (i >= 3
                  and _nison_hammer(previous, direction, rows[i - 3:i - 1])
                  and _next_close_confirms([previous], current, direction, step)):
                pattern = [previous]
                kind = CONFIRMATION_HAMMER if direction == "LONG" else CONFIRMATION_HANGING_MAN
            if pattern is None:
                continue
            involved = [*pattern, current]
            if any((x["high"] >= price if direction == "LONG" else x["low"] <= price)
                   for x in involved):
                continue
            # The following candle must not invalidate the original formation
            # before we have even observed its confirmation close. Its low/high
            # may be beyond the eventual buffered STOP; a close-only check
            # would otherwise admit a reversal that has already failed.
            formation_extreme = (min(x["low"] for x in pattern) if direction == "LONG"
                                 else max(x["high"] for x in pattern))
            invalidated = (current["low"] <= formation_extreme if direction == "LONG"
                           else current["high"] >= formation_extreme)
            if invalidated:
                continue
            terms, rejection = _entry_terms(
                level, record, current, timeframe, confirmation_kind=kind, formation=pattern)
            found.append({"timeframe": timeframe, "confirmation_close_ms": int(current["close_time_ms"]),
                          "kind": kind, "terms": terms, "rejection": rejection})
        cursors[timeframe] = cursor
    return found


def _standalone_snapshot(
    symbol: str, terms: Mapping[str, Any], *,
    auxiliary=None, now_ms: int | None = None,
) -> dict[str, Any]:
    timeframe = terms["source_timeframe"]
    host = {"pattern": PATTERN, "symbol": symbol, "timeframe": timeframe,
            "scanner_source_timeframe": timeframe,
            "robot_handoff_ready": True, "mirror_entry": dict(terms)}
    return attach_auxiliary_reversal(
        host, auxiliary, now_ms=now_ms,
    ) if now_ms is not None else host


def _confirmed_mirror_auxiliary(
    symbol: str, timeframe: str, rows, confirmation_close_ms: int, now_ms: int,
):
    """Evidence from this exact closed MIRROR confirmation, never later bars."""
    if timeframe not in ("1", "5") or not isinstance(rows, list):
        return None
    prefix = [row for row in rows if row["close_time_ms"] <= confirmation_close_ms]
    if not prefix or prefix[-1]["close_time_ms"] != confirmation_close_ms:
        return None
    return build_auxiliary_reversal_evidence(
        symbol, timeframe,
        [{"time": row["open_time_ms"], "high": row["high"],
          "low": row["low"], "close": row["close"]} for row in prefix],
        now_ms=now_ms,
    )


def _imbalance_quality(record: Mapping[str, Any], gaps, rows) -> list[dict[str, Any]]:
    """Linked FVGs with their current fill / inversion (iFVG) phase -- attributes only."""

    by_id = {gap.fvg_id: gap for gap in gaps}
    out = []
    for item in record.get("imbalance") or ():
        gap = by_id.get(item["fvg_id"])
        if gap is None:
            out.append(dict(item))
            continue
        lifecycle = replay_fvg(gap, rows)
        out.append({**item, "phase": lifecycle["phase"], "inverted": lifecycle["inverted_ms"] is not None,
                    "inverted_ms": lifecycle["inverted_ms"], "ifvg_retest_ms": lifecycle["ifvg_retest_ms"]})
    return out


def _advance(level: MirrorLevel, record: dict[str, Any], rows, *, atr_at, gaps, tolerance,
             fine_candles, confirmed_extrema=()) -> tuple[dict[str, Any], list[str]]:
    """Feed unconsumed closed candles one at a time; returns the record and its status transitions."""

    cursor = record["naked_retest"].get("cursor_close_time_ms")
    transitions = []
    for row in rows:
        if cursor is not None and row["close_time_ms"] <= cursor:
            continue
        # A subsequently CONFIRMED swing replaces a horizontal level only
        # when the old level was already wick-touched after confirmation.
        # Wait until the right-hand pivot candles CLOSE: never look ahead.
        # A breakout already proven before confirmation remains historical;
        # it must not be rewritten using future pivot evidence.
        if level.is_horizontal and record["status"] == STATUS_WAITING:
            for pivot in confirmed_extrema:
                if (int(pivot["confirmed_at_ms"]) != int(row["close_time_ms"])
                        or int(pivot["pivot_at_ms"]) < level.confirmed_at_ms):
                    continue
                new_price = float(pivot["price"])
                old_price = level.price_at(int(pivot["pivot_at_ms"]))
                pivot_ms = int(pivot["pivot_at_ms"])
                # A later confirmed swing can replace an already breached
                # historical ray even when it is a HIGHER low / LOWER high.
                # Prove the old ray was touched using only candles that had
                # closed by this pivot's confirmation; never inspect future
                # OHLC or use pre-confirmation formation touches.
                prior_breach = any(
                    int(c["open_time_ms"]) >= level.confirmed_at_ms
                    and int(c["open_time_ms"]) <= pivot_ms
                    and int(c["close_time_ms"]) <= int(row["close_time_ms"])
                    and ((float(c["high"]) >= old_price) if level.side == "upper"
                         else (float(c["low"]) <= old_price))
                    for c in rows
                )
                if prior_breach:
                    record.update(lifecycle=LIFECYCLE_REJECTED,
                                  rejection="superseded_by_confirmed_extremum",
                                  superseding_extremum={"pivot_at_ms": int(pivot["pivot_at_ms"]),
                                                        "confirmed_at_ms": int(pivot["confirmed_at_ms"]),
                                                        "price": new_price})
                    transitions.append("SUPERSEDED_EXTREMUM")
                    return record, transitions
        resolver = None
        state = record["naked_retest"]
        if fine_candles and state["phase"] == PHASE_CAMPAIGN_ACTIVE:
            resolver = fine_resolver(level.boundary, state["breakout"]["direction"], fine_candles)
        before = record["status"]
        record = track(level, [row], record=record, atr_at=atr_at, gaps=gaps,
                       edge_tolerance=tolerance, ambiguity_resolver=resolver)
        if record["status"] != before:
            transitions.append(record["status"])
        if record["status"] in (STATUS_RETESTED, STATUS_UNPROVEN, STATUS_DATA_BLOCKED):
            break
    return record, transitions


def observe_mirror_levels(symbol, candles, *, timeframe, wedge_result=None, horn_observation=None,
                          l_shape_observation=None, fine_candles=None, box_source: bool | None = None,
                          root=None, now_ms: int | None = None) -> dict[str, Any] | None:
    """Advance the durable MIRROR state of one symbol/timeframe by this Scanner snapshot.

    ``fine_candles``: closed 1m candles of the same pass, used only to settle an
    ambiguous 5m retest contact. Returns a summary with the notifications that
    are now pending (``send_mirror_notifications`` delivers them).
    """

    symbol, timeframe = str(symbol), str(timeframe).strip()
    if not _SAFE_SYMBOL.fullmatch(symbol):
        raise ValueError("invalid MIRROR symbol")
    step = timeframe_ms(timeframe)
    if candles is None or len(candles) < 3:
        return None
    try:
        state = load_state(symbol, timeframe, root)
    except MirrorStateError as error:
        append_event({"event": "mirror_state_unreadable", "symbol": symbol, "timeframe": timeframe,
                      "error": str(error)[:300]}, root)
        print(f"{symbol:<15} {timeframe}m MIRROR state unreadable, skipped: {error}", flush=True)
        return None

    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    rows = closed_rows(candles.iloc[:-1], timeframe)
    latest_close = rows[-1]["close_time_ms"]
    atr_series = causal_atr_series(rows, ATR_PERIOD)
    atr_by_close = {row["close_time_ms"]: value for row, value in zip(rows, atr_series)}
    tolerance = MERGE_TOLERANCE_ATR * (atr_series[-1] or 0.0)
    highs, lows = confirmed_pivots(rows)
    registry = LevelRegistry.from_dict(state["registry"])
    records: dict[str, dict[str, Any]] = state["records"]
    journal: list[dict[str, Any]] = []
    base = {"symbol": symbol, "timeframe": timeframe}

    sources = collect_levels(symbol, timeframe, candles, wedge_result=wedge_result,
                             horn_observation=horn_observation,
                             l_shape_observation=l_shape_observation,
                             box_source=box_source)
    sources += _fresh_pivots_inside_confirmed_zones(sources, highs, lows, rows)
    for level in sorted(sources, key=lambda x: (x.confirmed_at_ms, x.level_id)):
        if not mirror_level_allowed(level):
            continue
        # Do not alias a newly confirmed replacement to an invalidated
        # historical ray merely because both prices fit the ATR merge zone.
        excluded = any(
            previous.get("rejection") == "superseded_by_confirmed_extremum"
            and registered.side == level.side
            and registered.is_horizontal and level.is_horizontal
            and abs(registered.boundary.anchor_price - level.boundary.anchor_price) <= tolerance
            for old_id, previous in records.items()
            for registered in (registry.levels.get(old_id),)
            if registered is not None
        )
        # A historical forbidden primary must never absorb a new eligible ray.
        legacy_overlap = any(
            not mirror_level_allowed(existing) and same_level(existing, level, tolerance)
            for existing in registry.levels.values()
        )
        primary = registry.add(level, merge_tolerance=0.0 if excluded or legacy_overlap else tolerance,
                               prefer_existing=True)
        record = records.get(primary.level_id)
        if record is None:
            records[primary.level_id] = {
                **new_record(primary), "registered_at_ms": latest_close, "sources": [_source_entry(primary)],
                "lifecycle": LIFECYCLE_TRACKING, "candidate": None, "rejection": None,
                "freshness": None, "robot": None, "last_event_ms": latest_close, "notified": [],
            }
            journal.append({"event": "mirror_level_registered", **base, "level_id": primary.level_id,
                            "source": primary.source, "pattern": primary.pattern,
                            "side": primary.side, "anchors": [list(a) for a in primary.anchors],
                            "confirmed_at_ms": primary.confirmed_at_ms})
        elif all(item["level_id"] != level.level_id for item in record["sources"]):
            record["sources"].append(_source_entry(level))
            journal.append({"event": "mirror_level_source_merged", **base, "level_id": primary.level_id,
                            "merged_level_id": level.level_id, "source": level.source,
                            "pattern": level.pattern})

    # Retain immutable legacy evidence, but revoke its future candidate, card
    # and standalone entry eligibility before any new handoff or delivery.
    for level_id, record in records.items():
        level = registry.levels.get(level_id)
        breakout = (record.get("naked_retest") or {}).get("breakout")
        if (level is None or not mirror_level_allowed(level)
                or (breakout is not None and not mirror_breakout_allowed(level, breakout))):
            record.update(candidate=False, robot=None, lifecycle=LIFECYCLE_REJECTED,
                          rejection="mirror_source_policy_revoked")
            state["pending_notifications"][:] = [
                item for item in state["pending_notifications"] if item.get("level_id") != level_id
            ]
    gaps = detect_fvgs(rows, symbol=symbol, timeframe=timeframe)
    pending = state["pending_notifications"]
    entries = state.setdefault("standalone_entries", [])
    frames = {timeframe: rows, **({"1": list(fine_candles)} if fine_candles and timeframe != "1" else {})}
    for level_id, record in list(records.items()):
        level = registry.levels.get(level_id)
        if level is None or record["lifecycle"] != LIFECYCLE_TRACKING:
            continue
        try:
            record, transitions = _advance(level, record, rows, atr_at=atr_by_close.get, gaps=gaps,
                                           tolerance=tolerance, fine_candles=fine_candles,
                                           confirmed_extrema=(highs if level.side == "upper" else lows))
        except (NakedRetestError, ValueError) as error:
            record.update(lifecycle=LIFECYCLE_REJECTED, rejection=f"invalid_history:{error}"[:200],
                          last_event_ms=latest_close)
            records[level_id] = record
            journal.append({"event": "mirror_level_rejected", **base, "level_id": level_id,
                            "reason": record["rejection"]})
            continue
        record["imbalance"] = _imbalance_quality(record, gaps, rows)
        for status in transitions:
            record["last_event_ms"] = latest_close
            if status == "SUPERSEDED_EXTREMUM":
                # Candidate/Telegram/Robot eligibility is never granted to
                # the superseded, still-unbroken level. Keep its evidence.
                record["candidate"] = False
                pending[:] = [item for item in pending if item["level_id"] != level_id]
                pivot = record["superseding_extremum"]
                # This is a NEW confirmed swing-extremum ray, not a retroactive
                # mutation of the pattern boundary or its campaign. Preserve
                # the historical source and derive a new independent identity
                # from the exact price/time of the wick extremum.
                replacement = horizontal_level(
                    symbol=symbol, timeframe=timeframe, source=SOURCE_SWING_ZONE,
                    pattern=None, side=level.side, price=float(pivot["price"]),
                    anchor_time_ms=int(pivot["pivot_at_ms"]),
                    confirmed_at_ms=int(pivot["confirmed_at_ms"]), touches=1,
                    provenance={"supersedes_level_id": level_id,
                                "source": "confirmed_wick_extremum"},
                )
                registry.add(replacement, merge_tolerance=0.0)
                if replacement.level_id not in records:
                    records[replacement.level_id] = {
                        **new_record(replacement), "registered_at_ms": latest_close,
                        "sources": [_source_entry(replacement)],
                        "lifecycle": LIFECYCLE_TRACKING, "candidate": None,
                        "rejection": None, "freshness": None, "robot": None,
                        "last_event_ms": latest_close, "notified": [],
                    }
                    journal.append({"event": "mirror_level_registered", **base,
                                    "level_id": replacement.level_id,
                                    "source": replacement.source, "pattern": replacement.pattern,
                                    "side": replacement.side,
                                    "anchors": [list(a) for a in replacement.anchors],
                                    "confirmed_at_ms": replacement.confirmed_at_ms,
                                    "supersedes_level_id": level_id})
                record["superseded_by_level_id"] = replacement.level_id
                journal.append({"event": "mirror_level_rejected", **base, "level_id": level_id,
                                "reason": record["rejection"],
                                "superseded_by_level_id": replacement.level_id,
                                "superseding_extremum": pivot})
            elif status == STATUS_UNTESTED:
                rejection = (None if mirror_breakout_allowed(level, record["naked_retest"]["breakout"])
                             else "mirror_breakout_direction_revoked") \
                    or _judge_breakout(level, record, latest_close, step, prior_rows=rows) \
                    or _duplicate_breakout(level_id, level, record, records, registry)
                record["candidate"] = rejection is None
                record["rejection"] = rejection
                record["freshness"] = "STALE" if rejection and rejection.startswith("stale") else "FRESH"
                if record["candidate"]:
                    record["robot"] = _robot_handoff(level, record)
                    pending.append({"level_id": level_id, "kind": "breakout",
                                    "chart": _frozen_event_chart(symbol, timeframe, rows, registry,
                                                                 level_id, record, "breakout")})
                journal.append({"event": "mirror_breakout", **base, "level_id": level_id,
                                "breakout": record["naked_retest"]["breakout"],
                                "evidence": record["breakout_evidence"], "candidate": record["candidate"],
                                "rejection": rejection, "imbalance": record["imbalance"]})
            elif status in (STATUS_RETESTED, STATUS_UNPROVEN):
                record["lifecycle"] = LIFECYCLE_DONE
                if record.get("candidate"):
                    record["robot"] = _robot_handoff(level, record)
                    # Retest is durable for Robot/Terminal, but never a second
                    # Telegram observation for the same MIRROR level campaign.
                journal.append({"event": "mirror_first_retest", **base, "level_id": level_id,
                                "status": status, "retest": record["naked_retest"]["retest"],
                                "candidate": record.get("candidate")})
            elif status == STATUS_DATA_BLOCKED:
                record.update(lifecycle=LIFECYCLE_REJECTED, rejection="history_gap")
                journal.append({"event": "mirror_level_rejected", **base, "level_id": level_id,
                                "reason": "history_gap"})
        for item in _standalone_confirmations(level, record, frames, latest_close):
            entry_id = f"{level_id}@{item['timeframe']}@{item['confirmation_close_ms']}"
            journal.append({"event": "mirror_entry_confirmation", **base, "level_id": level_id,
                            "entry_id": entry_id, "confirmation_timeframe": item["timeframe"],
                            "kind": item["kind"], "rejection": item["rejection"],
                            "terms": item["terms"]})
            if item["terms"] is not None and all(e["entry_id"] != entry_id for e in entries):
                auxiliary = _confirmed_mirror_auxiliary(
                    symbol, item["timeframe"], frames.get(item["timeframe"]),
                    item["confirmation_close_ms"], now_ms,
                )
                entries.append({"entry_id": entry_id, "terms": item["terms"], "handoff": "PENDING",
                                "candidate_id": None, "auxiliary_reversal": auxiliary})
        if (record["lifecycle"] == LIFECYCLE_TRACKING and record["status"] == STATUS_WAITING
                and level.anchors[-1][0] < latest_close - WAITING_EXPIRY_CANDLES * step):
            record.update(lifecycle=LIFECYCLE_REJECTED, rejection="expired_before_breakout",
                          last_event_ms=latest_close)
            journal.append({"event": "mirror_level_rejected", **base, "level_id": level_id,
                            "reason": "expired_before_breakout"})
        records[level_id] = record

    # After an old horizontal ray has been retired by a proven pierce, later
    # independently confirmed pivots are valid NEW potential sources even if
    # they are less extreme than that first successor. EVAA/BLESS owner edits
    # selected later higher lows after earlier deeper lows. Replaying an old
    # obsolete ray must never keep the search stuck at its deepest excursion.
    retired = []
    for level_id, rec in records.items():
        source = registry.levels.get(level_id)
        if source is None or not source.is_horizontal:
            continue
        if (rec.get("rejection") == "superseded_by_confirmed_extremum"
                and isinstance(rec.get("superseding_extremum"), dict)):
            retired.append((level_id, source, rec["superseding_extremum"]))
        elif rec.get("rejection") == "prior_wick_breached_level":
            # A rejected full-body breakout can have finished its invalid
            # retest campaign BEFORE the offending wick becomes a confirmed
            # pivot. The old state will never pass through WAITING again.
            # Recover its FIRST proven, closed pre-breakout touch only from
            # this available contiguous OHLC history, then allow later
            # independently confirmed pivots without reviving the old ray.
            breakout = (rec.get("naked_retest") or {}).get("breakout")
            if not isinstance(breakout, dict):
                continue
            until = int(breakout["open_time_ms"])
            since = int(source.confirmed_at_ms)
            # A single observed touch is not sufficient evidence when the
            # retained source→breakout history has a missing candle.
            by_open = {int(c["open_time_ms"]): c for c in rows}
            cursor = since
            first_touch = None
            while cursor < until:
                candle = by_open.get(cursor)
                if candle is None or int(candle["close_time_ms"]) != cursor + step:
                    break
                if (first_touch is None
                        and ((float(candle["high"]) >= source.price_at(cursor))
                             if source.side == "upper"
                             else (float(candle["low"]) <= source.price_at(cursor)))):
                    first_touch = candle
                cursor += step
            if cursor == until and first_touch is not None:
                retired.append((level_id, source, {
                    "pivot_at_ms": int(first_touch["open_time_ms"]) - step,
                    "confirmed_at_ms": since,
                }))
    for side, pivots in (("upper", highs), ("lower", lows)):
        retired_same_side = [(source_id, pivot)
                             for source_id, source, pivot in retired if source.side == side]
        if not retired_same_side:
            continue
        for pivot in pivots:
            anchor_time = int(pivot["pivot_at_ms"])
            known_at = int(pivot["confirmed_at_ms"])
            if known_at > latest_close or known_at < rows[0]["close_time_ms"]:
                continue
            if latest_close - anchor_time > WAITING_EXPIRY_CANDLES * step:
                continue
            parent = next((
                source_id for source_id, obsolete in retired_same_side
                if anchor_time > int(obsolete["pivot_at_ms"])
                and known_at > int(obsolete["confirmed_at_ms"])
            ), None)
            if parent is None:
                continue
            fresh = horizontal_level(
                symbol=symbol, timeframe=timeframe, source=SOURCE_SWING_ZONE,
                pattern=None, side=side, price=float(pivot["price"]),
                anchor_time_ms=anchor_time, confirmed_at_ms=known_at, touches=1,
                provenance={"renewed_after_invalidated_level_id": parent,
                            "source": "later_confirmed_swing"},
            )
            if fresh.level_id in records:
                continue
            registry.add(fresh, merge_tolerance=0.0)
            records[fresh.level_id] = {
                **new_record(fresh), "registered_at_ms": known_at,
                "sources": [_source_entry(fresh)], "lifecycle": LIFECYCLE_TRACKING,
                "candidate": None, "rejection": None, "freshness": None,
                "robot": None, "last_event_ms": known_at, "notified": [],
            }
            journal.append({"event": "mirror_level_registered", **base,
                            "level_id": fresh.level_id, "source": fresh.source,
                            "pattern": None, "side": side,
                            "anchors": [list(a) for a in fresh.anchors],
                            "confirmed_at_ms": known_at,
                            "renewed_after_invalidated_level_id": parent})

    # Finished records stay visible for RETENTION_MS; the registry keeps every identity it still
    # needs, so a re-scan inside the window maps a known level back onto it instead of a new one.
    window_start = rows[0]["open_time_ms"]
    retired_breakouts = retired_candidate_breakout_groups(state)
    for level_id in [key for key, rec in records.items()
                     if rec["lifecycle"] != LIFECYCLE_TRACKING
                     and int(rec.get("last_event_ms") or 0) < now_ms - RETENTION_MS
                     and key in registry.levels
                     and all(t < window_start for t, _ in registry.levels[key].anchors)
                     and not any(item["level_id"] == key for item in pending)]:
        record = records[level_id]
        if record.get("candidate") is True:
            breakout = (record.get("naked_retest") or {}).get("breakout")
            if (not mirror_breakout_allowed(registry.levels[level_id], breakout)
                    or type(breakout.get("close_time_ms")) is not int
                    or breakout["close_time_ms"] < 0):
                continue  # do not discard a candidate with unproven risk identity
            # Remember the event, not the full historical chart. Any surviving
            # sibling must remain observation-only even across timeframe files.
            retired_breakouts.add((breakout["close_time_ms"], breakout["campaign_direction"]))
        records.pop(level_id)
        registry.levels.pop(level_id, None)
        registry.aliases.pop(level_id, None)

    if retired_breakouts:
        state["retired_candidate_breakouts"] = [list(group) for group in sorted(retired_breakouts)]
    state.update(registry=registry.to_dict(), records=records, pending_notifications=pending,
                 updated_at_ms=now_ms)
    save_state(state, root)                      # durable before anything leaves the process
    for item in journal:
        append_event(item, root)
    handed = _hand_off_standalone_entries(symbol, state, root, now_ms=now_ms, source_frames=frames)
    for item in journal:
        if item["event"] in ("mirror_breakout", "mirror_first_retest") and item.get("candidate"):
            print(f"{symbol:<15} {timeframe}m MIRROR {item['event']} level={item['level_id']} "
                  f"candidate={item.get('candidate')} {item.get('rejection') or item.get('status') or ''}",
                  flush=True)
    return {"symbol": symbol, "timeframe": timeframe, "levels": len(registry.levels),
            "new_candidates": sum(1 for item in journal
                                  if item["event"] == "mirror_breakout" and item["candidate"]),
            "tracking": sum(1 for r in records.values() if r["lifecycle"] == LIFECYCLE_TRACKING),
            "candidates": sum(1 for r in records.values() if r.get("candidate")),
            "events": [item["event"] for item in journal], "pending": list(pending),
            "standalone_handoffs": handed}


def _standalone_source_authorized(symbol: str, state: Mapping[str, Any], entry: Mapping[str, Any]) -> bool:
    """Validate exact current source and frozen identity before Robot admission."""
    if (not isinstance(state, Mapping) or state.get("symbol") != symbol
            or state.get("state_version") != STATE_VERSION
            or not isinstance(state.get("records"), Mapping) or not isinstance(entry, Mapping)):
        return False
    try:
        registry = LevelRegistry.from_dict(state["registry"])
        terms = entry.get("terms")
        if not mirror_frozen_entry_allowed(terms):
            return False
        level_id = str(entry.get("entry_id") or "").split("@", 1)[0]
        level = registry.levels.get(level_id)
        record = state["records"].get(level_id)
        if not mirror_level_allowed(level) or level.symbol != symbol or not isinstance(record, Mapping):
            return False
        breakout = (record.get("naked_retest") or {}).get("breakout")
        confirmation = terms.get("confirmation")
        return bool(
            record.get("candidate") is True
            and record.get("lifecycle") == LIFECYCLE_TRACKING
            and record.get("status") == STATUS_UNTESTED
            and record.get("rejection") is None
            and mirror_breakout_allowed(level, breakout)
            and isinstance(confirmation, Mapping)
            and type(confirmation.get("close_time_ms")) is int
            and terms.get("level_id") == level_id
            and terms.get("level_timeframe") == level.timeframe
            and terms.get("level_source") == level.source
            and terms.get("level_pattern") == level.pattern
            and terms.get("level_side") == level.side
            and terms.get("level_breakout_direction") == breakout.get("direction")
            and terms.get("level_breakout_close_ms") == breakout.get("close_time_ms")
            and terms.get("direction") == breakout.get("campaign_direction")
            and terms.get("source_timeframe") in CONFIRMATION_TIMEFRAMES
            and entry.get("entry_id") == (
                f"{level_id}@{terms.get('source_timeframe')}@{confirmation['close_time_ms']}"
            )
        )
    except (KeyError, TypeError, ValueError, MirrorLevelError):
        return False


def _standalone_multisource_breakout_unresolved(
    state: Mapping[str, Any], terms: Mapping[str, Any],
) -> bool:
    """Fail closed for two tradable MIRROR rays sharing an ungrouped R0 event.

    Scanner/Telegram keep both independent level identities and candidates.
    Downstream Robot R0 attribution is currently keyed by each level's own
    campaign ID, so do not prepare *either* standalone trade before an
    independently approved shared risk-campaign identity exists. The guard
    also prevents handing a second level after a previously sent entry
    changed lifecycle or after a process restart.
    """
    level_id = terms.get("level_id")
    breakout_open = terms.get("level_breakout_close_ms")
    direction = terms.get("level_breakout_direction")
    if type(breakout_open) is not int or direction not in ("UP", "DOWN"):
        return True
    campaign_direction = "SHORT" if direction == "UP" else "LONG"
    if (breakout_open, campaign_direction) in retired_candidate_breakout_groups(state):
        return True
    for other_id, record in (state.get("records") or {}).items():
        if other_id == level_id or not isinstance(record, Mapping):
            continue
        other_breakout = (record.get("naked_retest") or {}).get("breakout")
        if (isinstance(other_breakout, Mapping)
                and other_breakout.get("close_time_ms") == breakout_open
                and other_breakout.get("direction") == direction
                and record.get("candidate") is True):
            return True
    for other in state.get("standalone_entries") or ():
        prior_terms = other.get("terms") if isinstance(other, Mapping) else None
        if (isinstance(prior_terms, Mapping)
                and prior_terms.get("level_id") != level_id
                and prior_terms.get("level_breakout_close_ms") == breakout_open
                and prior_terms.get("level_breakout_direction") == direction
                and other.get("handoff") in ("SENT", "HANDED", "FAILED")):
            return True
    return False


def _standalone_completed_before_handoff(snapshot, source_frames, now_ms: int) -> bool:
    """Reuse Admission's terminal proof on already-loaded same-pass closed candles.

    A gap or unavailable proof is not a new veto; canonical Admission still
    owns freshness. No additional candle request, age threshold or entry rule.
    """
    from pattern_freshness import PatternFreshnessError, pattern_candidate_fresh

    try:
        terms = snapshot["mirror_entry"]
        timeframe = terms["source_timeframe"]
        step = timeframe_ms(timeframe)
        first = terms["confirmation"]["close_time_ms"]
        if first != terms["breakout_time_ms"] + step:
            return False
        evidence = []
        for row in source_frames.get(timeframe, ()):
            if row.get("closed") is not True:
                continue
            start, end = row["open_time_ms"], row["close_time_ms"]
            if start < first or end > now_ms:
                continue
            if end != start + step:
                return False
            evidence.append({
                "closed": True, "timeframe": timeframe, "time_ms": start,
                "high": row["high"], "low": row["low"],
            })
        return bool(evidence) and not pattern_candidate_fresh(snapshot, tuple(evidence))
    except (PatternFreshnessError, KeyError, TypeError, ValueError):
        return False


def _hand_off_standalone_entries(
    symbol: str, state: dict[str, Any], root=None, *,
    now_ms: int | None = None, reversal_by_tf: Mapping[str, Any] | None = None,
    source_frames: Mapping[str, Sequence] | None = None,
) -> list[str]:
    """Hand each new standalone entry to the common Robot handoff at most once.

    The attempt is made durable (``SENT``) before the handoff; an entry left ``SENT`` by a crash is never
    handed again (a duplicate candidate could spend the campaign twice). Flag off -> ``OFF`` (observation).
    """

    from pattern_robot_integration import is_robot_executable_signal, prepare_robot_handoff

    handed = []
    for entry in state.get("standalone_entries") or ():
        if entry.get("handoff") != "PENDING":
            continue
        if not _standalone_source_authorized(symbol, state, entry):
            entry["handoff"] = "OFF"
            save_state(state, root)
            continue
        if _standalone_multisource_breakout_unresolved(state, entry["terms"]):
            entry["handoff"] = "OFF"
            entry["block_reason"] = "mirror_multi_source_shared_r0_unproven"
            save_state(state, root)
            append_event({
                "event": "mirror_entry_handoff_blocked",
                "symbol": symbol, "entry_id": entry["entry_id"],
                "reason": entry["block_reason"],
            }, root)
            continue
        # The auxiliary must have been frozen from THIS MIRROR confirmation,
        # not acquired from a newer candle during a retry or restart.
        auxiliary = entry.get("auxiliary_reversal")
        if reversal_by_tf is not None:
            auxiliary = reversal_by_tf.get(str(entry["terms"].get("source_timeframe")))
        confirmation = entry["terms"].get("confirmation")
        if (not isinstance(auxiliary, Mapping)
                or not isinstance(confirmation, Mapping)
                or type(confirmation.get("close_time_ms")) is not int
                or auxiliary.get("confirmed_at_ms") != confirmation["close_time_ms"]):
            auxiliary = None
        observed_at = int(time.time() * 1000) if now_ms is None else now_ms
        snapshot = _standalone_snapshot(
            symbol, entry["terms"], auxiliary=auxiliary, now_ms=observed_at,
        )
        if source_frames is not None and _standalone_completed_before_handoff(
                snapshot, source_frames, observed_at):
            entry["handoff"] = "OFF"
            entry["block_reason"] = "mirror_entry_completed_before_handoff"
            save_state(state, root)
            append_event({
                "event": "mirror_entry_handoff_blocked",
                "symbol": symbol, "entry_id": entry["entry_id"],
                "reason": entry["block_reason"],
            }, root)
            continue
        timeframe = entry["terms"]["source_timeframe"]
        if not is_robot_executable_signal(snapshot, timeframe=timeframe):
            entry["handoff"] = "OFF"
            save_state(state, root)
            continue
        entry["handoff"] = "SENT"
        save_state(state, root)
        result = prepare_robot_handoff(snapshot, timeframe=timeframe, enabled=True)
        entry["handoff"] = "HANDED" if result.candidate_id else "FAILED"
        entry["candidate_id"] = result.candidate_id
        save_state(state, root)
        append_event({"event": "mirror_entry_handoff", "symbol": symbol, "entry_id": entry["entry_id"],
                      "handoff": entry["handoff"], "candidate_id": result.candidate_id}, root)
        if result.candidate_id:
            handed.append(result.candidate_id)
    return handed


def mirror_source_token(symbol: str, timeframe: str, level_id: str,
                        kind: str, event_open_time_ms: int) -> str:
    """Opaque callback for the exact breakout/retest event, not just the level."""
    key = f"{symbol}|{timeframe}|{level_id}|{kind}|{int(event_open_time_ms)}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]


def mirror_first_card_archive_id(symbol: str, timeframe: str, level_id: str) -> str:
    """Stable first-card key for this exact level campaign, never its ticker."""
    key = f"{symbol}|{timeframe}|{level_id}"
    return "mirror-first:" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]


def _frozen_event_chart(symbol: str, timeframe: str, rows: Sequence[Mapping[str, Any]],
                        registry: LevelRegistry, level_id: str,
                        record: Mapping[str, Any], kind: str) -> dict[str, Any]:
    """Freeze the event OHLC and provably related boundaries before Telegram delivery."""
    event = ((record.get("naked_retest") or {}).get("retest") if kind == "first_retest"
             else (record.get("naked_retest") or {}).get("breakout")) or {}
    event_open_ms = int(event["open_time_ms"])
    event_close_ms = event_open_ms + timeframe_ms(timeframe)
    # A delayed delivery must never show bars that closed after this event.
    event_rows = [row for row in rows if int(row["close_time_ms"]) <= event_close_ms]
    selected = registry.levels[level_id]
    origin_ids = {s.get("parent_formation_id") for s in record.get("sources", ())
                  if s.get("parent_formation_id")}
    levels = []
    # Some older pattern snapshots lack a formation ID. A paired boundary
    # still belongs to the same frozen geometry only when its engine decision
    # index, confirmation time, pattern and source all agree. Never pair levels
    # merely because they share a symbol or pattern name.
    selected_decision = selected.provenance.get("decision_index")
    paired_pattern = selected.pattern in ("Rising Wedge", "Falling Wedge", "Triangle Compression")
    chart_levels = list(registry.levels.values())
    if paired_pattern:
        # The selected primary is immutable across rescans and restarts.
        # Use its own decision-time counterpart, never a newer source alias.
        chart_levels = [selected]
        raw = selected.provenance.get("chart_only_counterpart")
        if isinstance(raw, Mapping):
            try:
                counterpart = MirrorLevel.from_dict(raw)
            except (MirrorLevelError, KeyError, TypeError, ValueError):
                counterpart = None
            if (counterpart is not None
                    and counterpart.symbol == selected.symbol
                    and counterpart.timeframe == selected.timeframe
                    and counterpart.source == selected.source
                    and counterpart.pattern == selected.pattern
                    and counterpart.side != selected.side
                    and counterpart.level_id != selected.level_id
                    and counterpart.confirmed_at_ms == selected.confirmed_at_ms
                    and selected_decision is not None
                    and counterpart.provenance.get("decision_index") == selected_decision
                    and counterpart.provenance.get("parent_formation_id")
                    == selected.provenance.get("parent_formation_id")
                    and counterpart.provenance.get("formation_end_open_ms")
                    == selected.provenance.get("formation_end_open_ms")):
                chart_levels.append(counterpart)
        else:
            # Legacy registry evidence may still contain a true frozen pair.
            # Never recover it from a later refit or another formation.
            chart_levels.extend(
                other for other in registry.levels.values()
                if other.side != selected.side
                and other.pattern == selected.pattern
                and other.source == selected.source
                and other.confirmed_at_ms == selected.confirmed_at_ms
                and other.provenance.get("decision_index") == selected_decision
                and other.provenance.get("parent_formation_id")
                == selected.provenance.get("parent_formation_id")
                and (selected_decision is not None
                     or selected.provenance.get("parent_formation_id"))
            )
    for level in chart_levels:
        is_selected = level.level_id == level_id
        same_origin = bool(origin_ids and level.provenance.get("parent_formation_id") in origin_ids)
        same_frozen_geometry = bool(
            not origin_ids and selected_decision is not None
            and level.provenance.get("decision_index") == selected_decision
            and level.confirmed_at_ms == selected.confirmed_at_ms
            and level.source == selected.source and level.pattern == selected.pattern
        )
        if not (paired_pattern or is_selected or same_origin or same_frozen_geometry):
            continue
        # Never draw a later pattern boundary on a historical MIRROR event.
        if int(level.confirmed_at_ms) > event_close_ms:
            continue
        item = level.to_dict()
        item["selected"] = is_selected
        levels.append(item)
    source_start_ms = min(
        (int(anchor[0]) for level in levels
         for anchor in level.get("anchors", ())
         if int(anchor[0]) <= event_close_ms),
        default=int(event_rows[max(0, len(event_rows) - 120)]["open_time_ms"]),
    )
    geometry_candles = [
        {k: row[k] for k in ("open_time_ms", "open", "high", "low", "close")}
        for row in event_rows
        if int(row["open_time_ms"]) >= source_start_ms
    ][-2000:]
    return {
        "symbol": symbol, "timeframe": timeframe, "level_id": level_id,
        # Source identity is frozen from the selected detector level, never
        # inferred from the shape of a plotted line or merged source aliases.
        "source": selected.source, "pattern": selected.pattern,
        "retest_confirmed": record.get("status") == STATUS_RETESTED,
        "event_kind": kind,
        "source_formation_ids": sorted({
            f"origin:{symbol}:{timeframe}:{source['parent_formation_id']}"
            for source in record.get("sources", ())
            if source.get("parent_formation_id")
            and int(source.get("confirmed_at_ms") or 0) <= event_close_ms
        }),
        "candles": [{k: row[k] for k in ("open_time_ms", "open", "high", "low", "close")}
                    for row in event_rows[-120:]],
        # The Telegram PNG keeps its 120-candle framing. The Editor evidence
        # separately preserves available bars from the detector's earliest
        # original source anchor, without reconstructing older OHLC or shifting
        # the anchor to the beginning of the chart.
        "geometry_candles": geometry_candles,
        "levels": levels,
        "event_open_time_ms": event.get("open_time_ms"),
        # The breakout OHLC and level are frozen at event time: do not infer
        # the visual label from current market data during delayed delivery.
        "breakout_close": event.get("close") if kind == "breakout" else None,
        "breakout_boundary_at_close": (
            event.get("boundary_at_close") if kind == "breakout" else None
        ),
    }


# --- Telegram -----------------------------------------------------------------------------------

def _utc(ms) -> str:
    return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _price(value) -> str:
    return f"{float(value):.10g}"


def level_geometry_text(level: Mapping[str, Any]) -> str:
    anchors = level["anchors"]
    if len(anchors) == 1 or level["boundary"]["slope_per_ms"] == 0:
        return f"горизонталь {_price(level['boundary']['anchor_price'])}"
    (t1, p1), (t2, p2) = anchors[0], anchors[-1]
    return f"наклонная A1 {_utc(t1)} {_price(p1)} → A2 {_utc(t2)} {_price(p2)}"


def mirror_subtype(source: str | None, pattern: str | None, kind: str,
                   *, retest_confirmed: bool = False) -> str:
    """Project origin and independent role evidence from the selected level."""
    from telegram_labels import mirror_origin_label, mirror_role_label

    origin = mirror_origin_label(source, pattern)
    role = mirror_role_label(source, retest_confirmed=kind == "first_retest" and retest_confirmed)
    return "\n".join(part for part in (origin, role) if part)


def mirror_caption(row: Mapping[str, Any], kind: str) -> str:
    """Owner card from selected level provenance; no guessed MIRROR subtype."""

    level = row.get("level") or {}
    subtype = mirror_subtype(level.get("source"), level.get("pattern"), kind,
                             retest_confirmed=row.get("status") == STATUS_RETESTED)
    return f"🪞 {row['symbol']} · {row['timeframe']}m\n{subtype}"


def frozen_mirror_card_caption(symbol: str, timeframe: str, item: Mapping[str, Any],
                               frozen: Mapping[str, Any]) -> str:
    """Use the same immutable event identity for chart, text and source link.

    Delayed delivery must not read a newer projected level/status to caption
    a historical breakout. Mismatched evidence cannot be sent as this event.
    """
    if not isinstance(frozen, Mapping) or (
        frozen.get("symbol") != symbol
        or str(frozen.get("timeframe")) != str(timeframe)
        or frozen.get("level_id") != item.get("level_id")
        or frozen.get("event_kind") != item.get("kind")
        or type(frozen.get("event_open_time_ms")) is not int
        or frozen["event_open_time_ms"] < 0
    ):
        raise ValueError("MIRROR frozen event identity mismatch")
    levels = frozen.get("levels")
    selected = (
        [level for level in levels if isinstance(level, Mapping) and level.get("selected") is True]
        if isinstance(levels, list) else []
    )
    if (len(selected) != 1
        or selected[0].get("level_id") != item["level_id"]
        or selected[0].get("source") != frozen.get("source")
        or selected[0].get("pattern") != frozen.get("pattern")):
        raise ValueError("MIRROR frozen selected level mismatch")
    candles = frozen.get("candles")
    if not isinstance(candles, list) or not any(
        isinstance(bar, Mapping) and bar.get("open_time_ms") == frozen["event_open_time_ms"]
        for bar in candles
    ):
        raise ValueError("MIRROR frozen event candle absent")
    return mirror_caption({
        "symbol": symbol,
        "timeframe": timeframe,
        "level": {"source": frozen.get("source"), "pattern": frozen.get("pattern")},
        "status": STATUS_RETESTED if frozen.get("retest_confirmed") is True else STATUS_UNTESTED,
    }, item["kind"])


# Observation-delivery backpressure: Scanner coverage takes precedence over
# retrying a Telegram Gateway outage. Pending events remain durable.
_MIRROR_SEND_NEXT_AT = 0.0
_MIRROR_SEND_MIN_GAP_SEC = 10.0
_MIRROR_SEND_FAILURE_COOLDOWN_SEC = 300.0


def send_mirror_notifications(symbol: str, timeframe: str, *, test_mode: bool = False, root=None) -> int:
    """Deliver immutable event charts; never substitute a newer symbol chart.

    Legacy cards without frozen evidence are retired without text-only spam.
    Only image-backed cards count as delivered; failed uploads stay pending.
    """
    if not mirror_observation_enabled():
        return 0

    import config
    from notification import (
        build_tradingview_keyboard, get_telegram_chat_ids,
        get_telegram_owner_chat_id, send_message_to_recipients,
    )
    from telegram_bot import send_photo
    from signal_archive import record_original_signal, load_frozen_signal_geometry
    from signal_mirror_geometry_producer import build_mirror_geometry_snapshot
    from mirror_event_chart import render_mirror_chart
    import tempfile

    global _MIRROR_SEND_NEXT_AT
    if not test_mode and time.monotonic() < _MIRROR_SEND_NEXT_AT:
        return 0
    try:
        state = load_state(symbol, timeframe, root)
    except MirrorStateError:
        return 0
    if not state["pending_notifications"]:
        return 0
    rows = {row["level_id"]: row for row in project_state(state)}
    registry = LevelRegistry.from_dict(state["registry"])
    sent = 0
    for item in list(state["pending_notifications"]):
        if item.get("kind") == "first_retest":
            # Retire old pending retest observations without sending or
            # reclassifying a historical event. No retroactive Telegram spam.
            state["pending_notifications"].remove(item)
            save_state(state, root)
            continue
        level = registry.levels.get(item.get("level_id"))
        record = state["records"].get(item.get("level_id"))
        breakout = (record.get("naked_retest") or {}).get("breakout") if isinstance(record, Mapping) else None
        if (not isinstance(record, Mapping) or record.get("candidate") is not True
                or not mirror_breakout_allowed(level, breakout)):
            state["pending_notifications"].remove(item)
            save_state(state, root)
            continue
        # At most one network delivery per (symbol, timeframe) call; an outage
        # must not hold the Scanner behind thousands of old MIRROR cards.
        if not test_mode:
            _MIRROR_SEND_NEXT_AT = time.monotonic() + _MIRROR_SEND_MIN_GAP_SEC
        row = rows.get(item["level_id"])
        delivered: bool | str
        if row is None:
            delivered = "level_missing"
        elif not getattr(config, "TELEGRAM_ENABLED", False):
            delivered = "telegram_disabled"
        else:
            frozen = item.get("chart")
            if frozen:
                try:
                    text = frozen_mirror_card_caption(symbol, timeframe, item, frozen)
                    if test_mode:
                        text += "\n🧪 TEST MODE"
                    with tempfile.TemporaryDirectory(prefix="mirror_event_") as directory:
                        chart_path = Path(directory) / "event.png"
                        render_mirror_chart(frozen, chart_path)
                        owner_id = get_telegram_owner_chat_id()
                        source_token = mirror_source_token(
                            symbol, timeframe, item["level_id"], item["kind"],
                            frozen["event_open_time_ms"])
                        source_ids = frozen.get("source_formation_ids") or []
                        if len(source_ids) != 1:
                            # Ambiguous or absent parent: show the exact level
                            # chart, never attribute it to an arbitrary pattern.
                            source_ids = []
                        source_id = f"mirror-origin:{source_token}"
                        first_id = mirror_first_card_archive_id(symbol, timeframe, item["level_id"])
                        image_bytes = chart_path.read_bytes()
                        if not test_mode and item["kind"] == "breakout":
                            # Preserve the immutable first campaign card; retries
                            # never overwrite it with a retest or later chart.
                            record_original_signal(
                                first_id, symbol=symbol, timeframe=timeframe,
                                pattern=frozen.get("pattern") or "MIRROR", text=text,
                                image_bytes=image_bytes,
                                geometry_snapshot=build_mirror_geometry_snapshot(first_id, frozen))
                        source_ready = False if test_mode else record_original_signal(
                            source_id, symbol=symbol, timeframe=timeframe,
                            pattern=frozen.get("pattern") or "MIRROR", text=text,
                            image_bytes=image_bytes, source_formation_ids=source_ids,
                            source_campaign_first_id=first_id,
                            reuse_image_from=first_id if item["kind"] == "breakout" else None,
                            geometry_snapshot=build_mirror_geometry_snapshot(source_id, frozen))
                        # PNG archival alone does not establish readable Editor
                        # geometry. Keep image-only source navigation intact.
                        editor_source_ready = bool(
                            source_ready and load_frozen_signal_geometry(source_id) is not None
                        )
                        delivered = True
                        for chat_id in get_telegram_chat_ids():
                            is_owner = bool(owner_id and chat_id == owner_id)
                            markup = build_tradingview_keyboard(
                                symbol, timeframe, include_review_actions=is_owner,
                                signal_id=source_id if is_owner and editor_source_ready else None,
                                editor_available=bool(editor_source_ready))
                            if is_owner and source_ready:
                                markup["inline_keyboard"].insert(0, [{
                                    "text": "↩️ К сигналу",
                                    "callback_data": f"mirror:source:{source_token}",
                                }])
                            response = send_photo(config.TELEGRAM_TOKEN, chat_id, chart_path,
                                                  caption=text[:1024], reply_markup=markup)
                            if not (isinstance(response, dict) and response.get("ok")):
                                delivered = False
                except (ValueError, KeyError, TypeError) as exc:
                    # Invalid frozen evidence cannot be repaired with current
                    # candles; never disguise a text message as a delivered card.
                    print(f"[MIRROR CHART EVIDENCE ERROR] {symbol} {timeframe}m {type(exc).__name__}: {exc}",
                          flush=True)
                    delivered = "invalid_frozen_chart"
                except Exception as exc:
                    print(f"[MIRROR CHART DELIVERY ERROR] {symbol} {timeframe}m {type(exc).__name__}: {exc}",
                          flush=True)
                    delivered = False
            else:
                # Old pending records predate frozen chart snapshots. Retire
                # them without sending misleading text-only notifications.
                delivered = "legacy_chart_unavailable"
        append_event({"event": "mirror_delivery", "symbol": symbol, "timeframe": timeframe,
                      "level_id": item["level_id"], "kind": item["kind"],
                      "chart_frozen": bool(item.get("chart")),
                      "delivered": delivered, "test_mode": bool(test_mode)}, root)
        if delivered is False:
            if not test_mode:
                _MIRROR_SEND_NEXT_AT = time.monotonic() + _MIRROR_SEND_FAILURE_COOLDOWN_SEC
            break
        sent += delivered is True
        state["pending_notifications"].remove(item)
        record = state["records"].get(item["level_id"])
        if record is not None:
            record["notified"] = [*record.get("notified", []), {"kind": item["kind"], "result": delivered}]
        save_state(state, root)
        if not test_mode:
            break
    return sent

# --- Terminal projection (read-only) ------------------------------------------------------------

def _level_label(level: Mapping[str, Any], record: Mapping[str, Any]) -> str:
    parents = sorted({s.get("parent_pattern") or "swing" for s in record.get("sources", ())})
    return f"{' + '.join(parents)} {level['side']}"


def _first_retest_text(record: Mapping[str, Any]) -> str:
    status = record["status"]
    retest = record["naked_retest"].get("retest")
    if status == STATUS_RETESTED:
        return f"первый ретест подтверждён {_utc(retest['open_time_ms'])}"
    if status == STATUS_UNPROVEN:
        return f"касание не доказано {_utc(retest['open_time_ms'])} (fail-closed)"
    if status == STATUS_UNTESTED:
        return "ещё не было (уровень свежий)"
    return "—"


def _imbalance_text(record: Mapping[str, Any]) -> str:
    items = record.get("imbalance") or ()
    if not items:
        return "нет (на допуск не влияет)"
    return "; ".join(f"{i['direction']} {_price(i['bottom'])}–{_price(i['top'])} {i['position']}"
                     + (f" {i['phase']}" if i.get("phase") else "")
                     + (" iFVG" if i.get("inverted") else "") for i in items) + " (атрибут качества)"


def project_state(state: Mapping[str, Any]) -> list[dict[str, Any]]:
    registry = LevelRegistry.from_dict(state["registry"])
    # An observed MIRROR level is NOT a Robot entry handoff. Project
    # independently persisted attempts, never infer orders or admission.
    handoffs_by_level: dict[str, list[dict[str, Any]]] = {}
    for entry in state.get("standalone_entries") or ():
        if not isinstance(entry, Mapping):
            continue
        terms = entry.get("terms")
        level_id = terms.get("level_id") if isinstance(terms, Mapping) else None
        if not isinstance(level_id, str) or level_id not in registry.levels:
            continue
        handoffs_by_level.setdefault(level_id, []).append({
            "entry_id": entry.get("entry_id"),
            "handoff": entry.get("handoff"),
            "candidate_id": entry.get("candidate_id"),
        })
    rows = []
    for level_id, record in state["records"].items():
        level = registry.levels.get(level_id)
        if level is None:
            continue
        level_dict = level.to_dict()
        parents = [s for s in record.get("sources", ()) if s.get("parent_pattern")]
        rows.append({
            "symbol": state["symbol"], "timeframe": state["timeframe"], "level_id": level_id,
            "status": record["status"], "lifecycle": record["lifecycle"],
            "candidate": record.get("candidate"), "freshness": record.get("freshness"),
            "rejection_reason": record.get("rejection"),
            "breakout": record["naked_retest"].get("breakout"),
            "breakout_evidence": record.get("breakout_evidence"),
            "first_retest": record["naked_retest"].get("retest"),
            "level": level_dict, "level_label": _level_label(level_dict, record),
            "level_geometry_text": level_geometry_text(level_dict),
            "imbalance": record.get("imbalance") or [],
            "sources": record.get("sources", []),
            "parent_patterns": [{"pattern": s["parent_pattern"], "formation_id": s.get("parent_formation_id")}
                                for s in parents],
            "aliases": registry.aliases.get(level_id, []),
            "robot": record.get("robot"),
            "standalone_entry_handoffs": handoffs_by_level.get(level_id, []),
            "registered_at_ms": record.get("registered_at_ms"),
            "last_event_ms": record.get("last_event_ms"),
            "notified": record.get("notified", []),
            "first_retest_text": _first_retest_text(record),
            "imbalance_text": _imbalance_text(record),
            "sources_text": ", ".join(f"{s.get('parent_pattern') or s['source']}" for s in record.get("sources", ())),
        })
    return rows


def project_mirror_levels(root=None, *, limit: int = 200, include_waiting: bool = False) -> dict[str, Any]:
    """Terminal read model over every state file; never writes, never blocks the PAPER owner."""

    from telegram_labels import mirror_origin_label, mirror_role_label

    directory = evidence_root(root) / STATE_DIR
    rows, unreadable, counts = [], [], {}
    for path in sorted(directory.glob("*.json")) if directory.exists() else ():
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            projected = project_state(state)
        except (OSError, ValueError, KeyError, TypeError, MirrorLevelError):
            unreadable.append(path.name)
            continue
        for row in projected:
            counts[row["status"]] = counts.get(row["status"], 0) + 1
            if include_waiting or row["status"] != STATUS_WAITING:
                # Presentation of this exact registry level, never merged aliases.
                level = row["level"]
                source = level.get("source")
                rows.append({
                    **row,
                    "mirror_origin_label": mirror_origin_label(source, level.get("pattern")),
                    "mirror_role_label": mirror_role_label(
                        source, retest_confirmed=row["status"] == STATUS_RETESTED,
                    ) or None,
                })
    rows.sort(key=lambda r: (bool(r["candidate"]), int(r["last_event_ms"] or 0)), reverse=True)
    return {"levels": rows[:limit], "counts": counts, "total": len(rows), "unreadable": unreadable,
            # Legacy field scopes ONLY this read-only level observation,
            # not any independently handed-off Robot entry candidate.
            "paper_admission": "NOT_AUTHORIZED", "paper_admission_scope": "MIRROR_LEVEL_OBSERVATION",
            "paper_blockers": list(PAPER_BLOCKERS)}
