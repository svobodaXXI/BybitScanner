"""#613 Scanner integration of the universal MIRROR detector (mirror_scanner + main hook).

Synthetic contracts for the lifecycle, dedup, FVG neutrality, restart and the
Telegram/Terminal surfaces, plus real public Bybit candles already frozen in
tests/fixtures (HORN KNCUSDT 5m, geometry gold Triangle / Box cases, CAKEUSDT
L-shape window) run through the Scanner's own engines.
"""
from pathlib import Path
import json
import subprocess
import sys
import threading
import types
from http.server import ThreadingHTTPServer
from urllib.request import urlopen

import pandas as pd
import pytest

import mirror_scanner as ms
from mirror_levels.levels import SOURCE_SWING_ZONE, horizontal_level, line_level
from mirror_levels.tracker import STATUS_RETESTED, STATUS_UNTESTED, STATUS_WAITING

M = 60_000
FIXTURES = Path(__file__).parent / "fixtures"

# config.py is machine-local and ignored; Scanner modules get only this import-time surface.
CONFIG = types.SimpleNamespace(
    TELEGRAM_TOKEN="test-token", TELEGRAM_CHAT_ID="42", TELEGRAM_CHAT_IDS=("42",),
    TELEGRAM_ENABLED=True, TELEGRAM_TEST_MODE=False, TIMEFRAME="1", CANDLE_LIMIT=200,
    MODE="hunter", MIN_SCORE=30, MAX_SYMBOLS=None, BYBIT_CATEGORY="linear",
)


@pytest.fixture
def config_stub(monkeypatch):
    if "config" not in sys.modules or not hasattr(sys.modules["config"], "TIMEFRAME"):
        monkeypatch.setitem(sys.modules, "config", CONFIG)
    return sys.modules["config"]


def frame(bars, step=M):
    """Scanner frame from (o, h, l, c) tuples plus one trailing open candle."""
    rows = [{"time": i * step, "open": o, "high": h, "low": l, "close": c}
            for i, (o, h, l, c) in enumerate(bars)]
    last = rows[-1]["close"]
    rows.append({"time": len(bars) * step, "open": last, "high": last, "low": last, "close": last})
    return pd.DataFrame(rows)


def flat_bars(n, price=100.0, spread=0.5):
    return [(price, price + spread, price - spread, price)] * n


def level_at(price, confirmed_ms, *, side="upper", source=SOURCE_SWING_ZONE, pattern=None, symbol="TESTUSDT"):
    return horizontal_level(symbol=symbol, timeframe="1", source=source, pattern=pattern, side=side,
                            price=price, anchor_time_ms=0, confirmed_at_ms=confirmed_ms)


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv(ms.ROOT_ENV, str(tmp_path))
    return tmp_path


@pytest.fixture
def fixed_levels(monkeypatch):
    """Replace the snapshot detectors by a fixed list; everything after them is the real path."""
    holder = {"levels": [], "original": ms.collect_levels}
    monkeypatch.setattr(ms, "collect_levels", lambda *a, **k: list(holder["levels"]))
    return holder


def observe(df, root, **kwargs):
    return ms.observe_mirror_levels("TESTUSDT", df, timeframe="1", root=root,
                                    now_ms=int(df["time"].iloc[-1]), **kwargs)


def breakout_bars(n_before=30, level=101.0, body=3.0):
    """Quiet range under ``level``, then one large full-body candle through it."""
    bars = flat_bars(n_before)
    bars.append((100.0, 100.0 + body + 0.2, 99.9, 100.0 + body))     # opens below, closes far above
    return bars


def test_mirror_retest_potential_threshold_uses_closed_breakout_price():
    from types import SimpleNamespace

    record = {
        "naked_retest": {"breakout": {"close_time_ms": 60000, "close": 100.0}},
        "breakout_evidence": {"body_atr": 1.0},
    }
    for level_price, rejected in ((100.2, True), (100.6999, True), (100.7, False),
                                  (100.8, False)):
        level = SimpleNamespace(boundary=SimpleNamespace(price_at=lambda _t, p=level_price: p))
        result = ms._judge_breakout(level, record, 60000, 60000)
        assert (result == "retest_potential_below_0_7_percent") if rejected else result is None


def test_weak_mirror_potential_does_not_become_telegram_or_robot_candidate(root, fixed_levels):
    # A genuine full-body breakout can have too little distance left to the
    # frozen mirror line to justify an actionable return-to-level campaign.
    boundary = level_at(100.8, 5 * M)
    fixed_levels["levels"] = [boundary]
    bars = flat_bars(30) + [(100.0, 101.1, 99.9, 101.0)]
    summary = observe(frame(bars), root)
    row = ms.load_state("TESTUSDT", "1", root)
    record = row["records"][boundary.level_id]
    assert summary["new_candidates"] == 0
    assert record["status"] == STATUS_UNTESTED
    assert record["candidate"] is False
    assert record["rejection"] == "retest_potential_below_0_7_percent"
    assert row["pending_notifications"] == []


def test_mirror_entry_rechecks_potential_on_confirmation_close(monkeypatch):
    from types import SimpleNamespace
    import robot_l_shape

    monkeypatch.setattr(robot_l_shape, "net_reward_risk", lambda *a, **kw: 3)
    record = {"naked_retest": {"breakout": {
        "campaign_direction": "LONG", "direction": "DOWN", "close_time_ms": 60000,
    }}}
    confirmation = {
        "open_time_ms": 120000, "close_time_ms": 180000,
        "open": 100.0, "high": 100.1, "low": 99.8, "close": 100.0,
    }
    formation = [{
        "open_time_ms": 60000, "close_time_ms": 120000,
        "open": 99.5, "high": 100.0, "low": 99.0, "close": 99.7,
    }]
    def terms_for(price):
        level = SimpleNamespace(
            boundary=SimpleNamespace(price_at=lambda _: price),
            level_id="frozen-level", timeframe="5", source=SOURCE_SWING_ZONE, pattern=None,
            side="lower",
        )
        return ms._entry_terms(level, record, confirmation, "1",
                               confirmation_kind="ENGULFING", formation=formation)

    terms, rejection = terms_for(100.2)
    assert terms is None and rejection == "entry_retest_potential_below_0_7_percent"
    terms, rejection = terms_for(100.7)
    assert rejection is None
    assert terms["potential_percent"] == "0.700"
    assert terms["target"] == "100.7"


# --- lifecycle --------------------------------------------------------------------------------------

def test_confirmed_wick_extremum_annuls_unbroken_mirror_ray(root, fixed_levels):
    # A newer pivot HIGH pierces the old horizontal resistance by wick only.
    # The right-three confirmation is necessary: no future information is
    # used to withdraw the level at the pivot candle.
    level = level_at(100.0, 5 * M)
    fixed_levels["levels"] = [level]
    bars = [(99.5, 99.7, 99.2, 99.5)] * 25
    bars += [(99.5, 100.2, 99.3, 99.6)]
    for _ in range(2):
        bars.append((99.6, 99.8, 99.3, 99.6))
    observe(frame(bars), root)
    before = ms.load_state("TESTUSDT", "1", root)["records"][level.level_id]
    assert before["lifecycle"] == ms.LIFECYCLE_TRACKING
    # A pivot needs THREE closed bars to its right; confirmation is causal.
    bars.append((99.6, 99.8, 99.3, 99.6))
    observe(frame(bars), root)
    record = ms.load_state("TESTUSDT", "1", root)["records"][level.level_id]
    assert record["lifecycle"] == ms.LIFECYCLE_REJECTED
    assert record["rejection"] == "superseded_by_confirmed_extremum"
    assert record["superseding_extremum"]["price"] == 100.2
    assert record["candidate"] is False
    state = ms.load_state("TESTUSDT", "1", root)
    assert state["pending_notifications"] == []
    successor = record["superseded_by_level_id"]
    assert successor != level.level_id
    new_ray = ms.LevelRegistry.from_dict(state["registry"]).levels[successor]
    assert new_ray.boundary.anchor_price == 100.2
    assert new_ray.boundary.anchor_time_ms == 25 * M
    assert new_ray.confirmed_at_ms == 29 * M
    assert new_ray.provenance["supersedes_level_id"] == level.level_id
    assert state["records"][successor]["candidate"] is None

    # Restart / re-scan must not create another successor or re-arm old ray.
    observe(frame(bars), root)
    repeated = ms.load_state("TESTUSDT", "1", root)
    assert repeated["records"][level.level_id]["lifecycle"] == ms.LIFECYCLE_REJECTED
    assert repeated["records"][level.level_id]["superseded_by_level_id"] == successor


def test_confirmed_lower_wick_extremum_replaces_support_ray(root, fixed_levels):
    # Mirror semantics must be symmetric: a lower LOW wick without a
    # candle close below support invalidates the old, still-unbroken ray.
    level = level_at(100.0, 5 * M, side="lower")
    fixed_levels["levels"] = [level]
    bars = [(100.5, 100.8, 100.3, 100.5)] * 25
    bars.append((100.5, 100.7, 99.8, 100.4))
    bars += [(100.4, 100.8, 100.3, 100.5)] * 2
    observe(frame(bars), root)
    before = ms.load_state("TESTUSDT", "1", root)["records"][level.level_id]
    assert before["lifecycle"] == ms.LIFECYCLE_TRACKING
    bars.append((100.4, 100.8, 100.3, 100.5))
    observe(frame(bars), root)
    state = ms.load_state("TESTUSDT", "1", root)
    old = state["records"][level.level_id]
    assert old["lifecycle"] == ms.LIFECYCLE_REJECTED
    assert old["rejection"] == "superseded_by_confirmed_extremum"
    assert old["candidate"] is False
    assert state["pending_notifications"] == []
    successor = old["superseded_by_level_id"]
    ray = ms.LevelRegistry.from_dict(state["registry"]).levels[successor]
    assert ray.side == "lower"
    assert ray.boundary.anchor_price == 99.8
    assert ray.boundary.anchor_time_ms == 25 * M
    assert ray.provenance["supersedes_level_id"] == level.level_id
    observe(frame(bars), root)
    state = ms.load_state("TESTUSDT", "1", root)
    assert state["records"][level.level_id]["superseded_by_level_id"] == successor


@pytest.mark.parametrize("side,breach,successor", [
    ("lower", 99.8, 100.2),  # later HIGHER low, EVAA/BLESS-type revision
    ("upper", 100.2, 99.8),  # later LOWER high (symmetric)
])
def test_wick_sweep_later_less_extreme_confirmed_pivot_replaces_breached_ray(
        root, fixed_levels, monkeypatch, side, breach, successor):
    old = level_at(100.0, 5 * M, side=side)
    fixed_levels["levels"] = [old]
    price = 100.6 if side == "lower" else 99.4
    clean = (price, 101.0, 100.4, price) if side == "lower" else (
        price, 99.6, 99.0, price)
    bars = [clean] * 34
    bars[25] = ((price, 101.0, breach, price) if side == "lower"
                else (price, breach, 99.0, price))
    bars[30] = ((price, 101.0, successor, price) if side == "lower"
                else (price, successor, 99.0, price))
    later = {"price": successor, "pivot_at_ms": 30 * M,
             "confirmed_at_ms": 34 * M, "confirmed_index": 33, "index": 30}

    # Isolate the successor transition from other pivots. The 3-bar
    # confirmation is exposed only when the final bar has closed.
    def pivots(rows):
        available = [later] if len(rows) >= 34 else []
        return (available, []) if side == "upper" else ([], available)

    monkeypatch.setattr(ms, "confirmed_pivots", pivots)
    observe(frame(bars[:33]), root)
    early = ms.load_state("TESTUSDT", "1", root)
    assert early["records"][old.level_id]["lifecycle"] == ms.LIFECYCLE_TRACKING
    observe(frame(bars), root)
    state = ms.load_state("TESTUSDT", "1", root)
    record = state["records"][old.level_id]
    assert record["rejection"] == "superseded_by_confirmed_extremum"
    assert record["candidate"] is False
    successor_id = record["superseded_by_level_id"]
    ray = ms.LevelRegistry.from_dict(state["registry"]).levels[successor_id]
    assert ray.boundary.anchor_price == successor
    assert ray.boundary.anchor_time_ms == 30 * M
    assert ray.confirmed_at_ms == 34 * M
    assert ray.provenance["supersedes_level_id"] == old.level_id
    observe(frame(bars), root)
    assert ms.load_state("TESTUSDT", "1", root)["records"][old.level_id][
        "superseded_by_level_id"] == successor_id


@pytest.mark.parametrize("side,pivot_price", [
    ("lower", 100.2), ("upper", 99.8),
])
def test_wick_sweep_later_less_extreme_pivot_does_not_replace_intact_ray(
        root, fixed_levels, monkeypatch, side, pivot_price):
    # A newer pivot ALONE cannot retire an untouched original boundary.
    original = level_at(100.0, 5 * M, side=side)
    fixed_levels["levels"] = [original]
    price = 100.6 if side == "lower" else 99.4
    bars = [((price, 101.0, 100.4, price) if side == "lower"
             else (price, 99.6, 99.0, price))] * 34
    bars[30] = ((price, 101.0, pivot_price, price) if side == "lower"
                else (price, pivot_price, 99.0, price))
    pivot = {"price": pivot_price, "pivot_at_ms": 30 * M,
             "confirmed_at_ms": 34 * M, "confirmed_index": 33, "index": 30}
    monkeypatch.setattr(ms, "confirmed_pivots", lambda rows:
                        ([], [pivot]) if side == "lower" else ([pivot], []))
    observe(frame(bars), root)
    state = ms.load_state("TESTUSDT", "1", root)
    record = state["records"][original.level_id]
    assert record["lifecycle"] == ms.LIFECYCLE_TRACKING
    assert record.get("superseded_by_level_id") is None
    assert list(state["records"]) == [original.level_id]


def test_wick_sweep_rejected_old_ray_cannot_spawn_successor_with_history_gap(
        root, fixed_levels, monkeypatch):
    # Even a proved old wick + later 3-right pivot does not license a new
    # source if a candle is missing between old confirmation and breakout.
    from mirror_levels.levels import LevelRegistry
    from mirror_levels.tracker import new_record
    old = level_at(100.0, 5 * M)
    registry = LevelRegistry()
    registry.add(old)
    state = ms.empty_state("TESTUSDT", "1")
    state["registry"] = registry.to_dict()
    record = new_record(old)
    record.update(lifecycle=ms.LIFECYCLE_DONE, candidate=False,
                  rejection="prior_wick_breached_level")
    record["naked_retest"]["breakout"] = {
        "direction": "UP", "campaign_direction": "SHORT",
        "open_time_ms": 20 * M, "close_time_ms": 21 * M,
    }
    state["records"] = {old.level_id: record}
    ms.save_state(state, root)
    fixed_levels["levels"] = []
    later = {"price": 101.0, "pivot_at_ms": 26 * M,
             "confirmed_at_ms": 30 * M, "index": 26,
             "confirmed_index": 29}
    monkeypatch.setattr(ms, "confirmed_pivots", lambda rows: ([later], []))
    bars = flat_bars(35, price=99.2, spread=0.2)
    bars[16] = (99.2, 100.2, 99.0, 99.2)
    complete = frame(bars)
    missing = complete.loc[complete["time"] != 11 * M].reset_index(drop=True)
    observe(missing, root)
    assert set(ms.load_state("TESTUSDT", "1", root)["records"]) == {old.level_id}
    # Recovery is allowed only once the missing closed candle is supplied.
    observe(complete, root)
    recovered = ms.load_state("TESTUSDT", "1", root)
    renewed = [x for x in ms.LevelRegistry.from_dict(recovered["registry"]).levels.values()
               if x.anchors == ((26 * M, 101.0),)]
    assert len(renewed) == 1
    assert recovered["records"][renewed[0].level_id]["candidate"] is None
    assert recovered["records"][old.level_id]["candidate"] is False


def test_wick_sweep_retired_old_ray_allows_later_higher_low_source(
        root, fixed_levels, monkeypatch):
    # Owner EVAA/BLESS: a deep pierced low is replaced, then a later
    # confirmed HIGHER low is also its own valid untouched retest source.
    old = level_at(100.0, 5 * M, side="lower")
    fixed_levels["levels"] = [old]
    clean = (100.6, 100.9, 100.4, 100.6)
    bars = [clean] * 60
    bars[23] = (100.6, 100.9, 99.8, 100.6)
    bars[52] = (100.6, 100.9, 100.2, 100.6)
    first = {"price": 99.8, "pivot_at_ms": 23 * M,
             "confirmed_at_ms": 27 * M, "confirmed_index": 26, "index": 23}
    later = {"price": 100.2, "pivot_at_ms": 52 * M,
             "confirmed_at_ms": 56 * M, "confirmed_index": 55, "index": 52}

    def pivots(rows):
        available = [p for p in (first, later)
                     if int(p["confirmed_at_ms"]) <= int(rows[-1]["close_time_ms"])]
        return [], available

    monkeypatch.setattr(ms, "confirmed_pivots", pivots)
    observe(frame(bars[:55]), root)
    early = ms.load_state("TESTUSDT", "1", root)
    assert not any(
        level.boundary.anchor_time_ms == 52 * M
        for level in ms.LevelRegistry.from_dict(early["registry"]).levels.values()
    )
    observe(frame(bars), root)
    state = ms.load_state("TESTUSDT", "1", root)
    levels = ms.LevelRegistry.from_dict(state["registry"]).levels
    fresh = [level for level in levels.values()
             if level.side == "lower" and level.boundary.anchor_time_ms == 52 * M]
    assert len(fresh) == 1
    successor = fresh[0]
    assert successor.boundary.anchor_price == 100.2
    assert successor.confirmed_at_ms == 56 * M
    assert state["records"][successor.level_id]["candidate"] is None
    assert successor.provenance["source"] == "later_confirmed_swing"
    # Re-scan preserves identity, does not create duplicate candidate/source.
    observe(frame(bars), root)
    repeat = ms.load_state("TESTUSDT", "1", root)
    assert list(repeat["records"]).count(successor.level_id) == 1
    # Once the newer source exists, its own first clean naked breakout is
    # detectable. The already-invalid older ray must remain non-candidate.
    triggered = [*bars, (100.6, 100.9, 96.7, 97.0)]
    summary = observe(frame(triggered), root)
    active = ms.load_state("TESTUSDT", "1", root)["records"]
    # The earlier deeper pivot at 99.8 is also untouched; the owner explicitly
    # permits both independent targets rather than one duplicate event.
    first_successor = next(level for level in levels.values()
                           if level.side == "lower"
                           and level.boundary.anchor_time_ms == 23 * M)
    assert summary["new_candidates"] == 2
    assert {level_id for level_id, row in active.items() if row["candidate"]} == {
        first_successor.level_id, successor.level_id
    }
    assert active[old.level_id]["candidate"] is False
    observed = ms.load_state("TESTUSDT", "1", root)["pending_notifications"]
    assert {item["level_id"] for item in observed} == {
        first_successor.level_id, successor.level_id
    }


def test_wick_sweep_rejected_body_break_does_not_strand_later_confirmed_pivot(
        root, fixed_levels):
    # A prior wick invalidates a would-be full-body breakout. The rejected
    # breakout can enter CAMPAIGN_ACTIVE and finish before the offending
    # wick receives its three right-side closed pivot confirmations.
    # The next fresh level must still be registered, with no old card.
    original = level_at(100.0, 5 * M)
    fixed_levels["levels"] = [original]
    quiet = (99.5, 99.8, 99.2, 99.5)
    bars = [quiet] * 26
    bars.append((99.5, 100.2, 99.3, 99.5))  # index 26: first wick breach
    bars.append((99.5, 100.1, 99.3, 100.05))  # index 27: invalid body breakout
    observe(frame(bars), root)
    state = ms.load_state("TESTUSDT", "1", root)
    old = state["records"][original.level_id]
    assert old["candidate"] is False
    assert old["rejection"] == "prior_wick_breached_level"
    assert not state["pending_notifications"]
    bars.extend([(100.03, 100.09, 99.95, 100.02),
                 (100.02, 100.08, 99.95, 100.02)])
    observe(frame(bars), root)
    state = ms.load_state("TESTUSDT", "1", root)
    levels = ms.LevelRegistry.from_dict(state["registry"]).levels
    fresh = [ray for ray in levels.values()
             if ray.side == "upper" and ray.boundary.anchor_time_ms == 26 * M]
    assert len(fresh) == 1
    assert fresh[0].boundary.anchor_price == 100.2
    assert fresh[0].confirmed_at_ms == 30 * M
    assert state["records"][fresh[0].level_id]["candidate"] is None
    assert state["records"][original.level_id]["candidate"] is False
    assert not state["pending_notifications"]
    observe(frame(bars), root)
    repeated = ms.load_state("TESTUSDT", "1", root)
    assert list(repeated["records"]).count(fresh[0].level_id) == 1


def test_wick_sweep_before_confirmation_does_not_cancel_existing_level(root, fixed_levels):
    # An unconfirmed spike can be revised by later bars. Never anticipate
    # the new pivot at the moment of the wick.
    level = level_at(100.0, 5 * M)
    fixed_levels["levels"] = [level]
    bars = [(99.5, 99.7, 99.2, 99.5)] * 25
    bars += [(99.5, 100.2, 99.3, 99.6), (99.6, 99.8, 99.3, 99.6)]
    observe(frame(bars), root)
    record = ms.load_state("TESTUSDT", "1", root)["records"][level.level_id]
    assert record["lifecycle"] == ms.LIFECYCLE_TRACKING
    assert record["status"] == STATUS_WAITING


def test_completed_naked_breakout_is_not_retroactively_revoked_by_later_pivot(root, fixed_levels):
    level = level_at(101.0, 5 * M)
    fixed_levels["levels"] = [level]
    bars = breakout_bars()
    observe(frame(bars), root)
    initial = ms.load_state("TESTUSDT", "1", root)["records"][level.level_id]
    assert initial["candidate"] is True
    # A later spike cannot use future pivot evidence to retroactively erase
    # a breakout that was already confirmed on its own candle.
    bars += [(103.0, 105.0, 102.9, 103.1)] + [(103.1, 104.0, 102.9, 103.2)] * 3
    observe(frame(bars), root)
    state = ms.load_state("TESTUSDT", "1", root)["records"][level.level_id]
    assert state["rejection"] != "superseded_by_confirmed_extremum"


@pytest.mark.parametrize("side,clean,broken,signal", [
    ("upper", (99.5, 99.8, 99.2, 99.5), (99.5, 101.2, 99.2, 99.5),
     (99.5, 103.5, 99.3, 103.0)),
    ("lower", (100.5, 100.8, 100.2, 100.5), (100.5, 100.8, 98.8, 100.5),
     (100.5, 100.7, 96.5, 97.0)),
])
def test_wick_sweep_owner_mirror_prior_wick_breach_rejects_old_horizontal_level(
        root, fixed_levels, side, clean, broken, signal):
    level = level_at(100.0, 5 * M, side=side)
    fixed_levels["levels"] = [level]
    # The real body stays on the original side and the final candle crosses.
    # Its predecessor's wick alone must still retire eligibility.
    bars = [clean] * 29 + [broken, signal]
    summary = observe(frame(bars), root)
    record = ms.load_state("TESTUSDT", "1", root)["records"][level.level_id]
    assert record["naked_retest"]["breakout"] is not None
    assert record["candidate"] is False
    assert record["rejection"] == "prior_wick_breached_level"
    assert summary["new_candidates"] == 0
    assert ms.load_state("TESTUSDT", "1", root)["pending_notifications"] == []


@pytest.mark.parametrize("side,sequence,expected", [
    ("upper", [0.004136, 0.004135, 0.004135, 0.004135, 0.004134,
               0.004137, 0.004137, 0.004136, 0.004135, 0.004127], 0.004137),
    ("lower", [0.004130, 0.004131, 0.004131, 0.004131, 0.004132,
               0.004128, 0.004128, 0.004129, 0.004130, 0.004131], 0.004128),
])
def test_wick_sweep_owner_adjacent_equal_extrema_causal_plateau(
        side, sequence, expected):
    # Owner ALTUSDT review selected the second equal HIGH (0.004137),
    # which strict 3-left / 3-right pivots lose completely.
    from mirror_levels.swing import confirmed_pivots

    def extract(prefix):
        rows = [{
            "open_time_ms": i * M, "close_time_ms": (i + 1) * M,
            "high": value if side == "upper" else 0.0042,
            "low": value if side == "lower" else 0.0040,
        } for i, value in enumerate(prefix)]
        highs, lows = confirmed_pivots(rows)
        return highs if side == "upper" else lows

    # Before the third right-hand candle closes, the second equal wick
    # is NOT a confirmed source; adding a future candle cannot rewrite it.
    assert not any(p["index"] == 6 for p in extract(sequence[:9]))
    confirmed = [p for p in extract(sequence) if p["index"] == 6]
    assert len(confirmed) == 1
    assert confirmed[0]["price"] == expected
    assert confirmed[0]["confirmed_index"] == 9
    assert confirmed[0]["confirmed_at_ms"] == 10 * M
    assert [p for p in extract(sequence + [sequence[-1]]) if p["index"] == 6] == confirmed


def test_wick_sweep_intact_swing_zone_does_not_spawn_extra_pivot_candidates(
        root, fixed_levels):
    # A second and third lower local high do not invalidate the source
    # resistance at 100.0. Do not mint independent one-pivot MIRROR rays
    # merely because the confirmed two-touch zone contains other pivots.
    original = horizontal_level(
        symbol="TESTUSDT", timeframe="1", source=SOURCE_SWING_ZONE,
        pattern=None, side="upper", price=100.0,
        anchor_time_ms=5 * M, confirmed_at_ms=24 * M, touches=2,
        provenance={"pivots": [[5 * M, 100.0], [20 * M, 99.9]]},
    )
    fixed_levels["levels"] = [original]
    bars = flat_bars(30, price=98.7, spread=0.2)
    bars[5] = (98.7, 100.0, 98.4, 98.7)
    bars[12] = (98.7, 99.8, 98.4, 98.7)
    bars[20] = (98.7, 99.9, 98.4, 98.7)
    summary = observe(frame(bars), root)
    state = ms.load_state("TESTUSDT", "1", root)
    registry = ms.LevelRegistry.from_dict(state["registry"])
    assert set(registry.levels) == {original.level_id}
    assert set(state["records"]) == {original.level_id}
    assert summary["new_candidates"] == 0
    assert state["pending_notifications"] == []


def test_wick_sweep_owner_formative_zone_selects_untouched_fresh_pivots(
        root, fixed_levels):
    # Real owner state evidence: the original two-touch swing zone becomes
    # confirmed only AFTER a newer independent pivot has already formed.
    # A pre-confirmation wick through its first anchor makes the original
    # zone unfit for the later breakout; publish the unpierced later pivots.
    original = horizontal_level(
        symbol="TESTUSDT", timeframe="1", source=SOURCE_SWING_ZONE,
        pattern=None, side="upper", price=100.0,
        anchor_time_ms=5 * M, confirmed_at_ms=24 * M, touches=2,
        provenance={"pivots": [[5 * M, 100.0], [20 * M, 100.1]],
                    "atr_period": 14, "tolerance_atr": 0.25},
    )
    fixed_levels["levels"] = [original]
    bars = flat_bars(30, price=99.2, spread=0.3)
    bars[5] = (99.2, 100.0, 99.0, 99.2)
    bars[12] = (99.2, 102.0, 99.0, 99.2)  # later unpierced owner pivot
    bars[20] = (99.2, 100.1, 99.0, 99.2)  # second zone pivot confirms at 24M
    bars.append((99.2, 103.7, 99.1, 103.5))
    summary = observe(frame(bars), root)
    state = ms.load_state("TESTUSDT", "1", root)
    levels = ms.LevelRegistry.from_dict(state["registry"]).levels
    assert state["records"][original.level_id]["candidate"] is False
    assert state["records"][original.level_id]["rejection"] == "prior_wick_breached_level"
    renewed = [ray for ray in levels.values()
               if ray.provenance.get("source") == "untouched_confirmed_pivot_in_swing_zone"]
    assert any(ray.anchors == ((12 * M, 102.0),) for ray in renewed)
    assert all(ray.confirmed_at_ms == 24 * M for ray in renewed)
    assert all(state["records"][ray.level_id]["candidate"] is True for ray in renewed)
    assert summary["new_candidates"] == len(renewed)
    observe(frame(bars), root)
    repeated = ms.load_state("TESTUSDT", "1", root)
    assert {key for key, row in repeated["records"].items() if row["candidate"]} == {
        ray.level_id for ray in renewed
    }


def test_wick_sweep_source_formation_touches_before_confirmation_are_not_false_breaches(
        root, fixed_levels):
    # Confirmed swing zones require prior touches; those formative touches
    # must not poison an otherwise fresh level before it became knowable.
    level = level_at(100.0, 25 * M)
    fixed_levels["levels"] = [level]
    bars = flat_bars(30, price=99.5, spread=0.2)
    bars[20] = (99.5, 100.2, 99.3, 99.5)  # before confirmation, not an active breach
    bars.append((99.5, 103.5, 99.3, 103.0))
    summary = observe(frame(bars), root)
    record = ms.load_state("TESTUSDT", "1", root)["records"][level.level_id]
    assert summary["new_candidates"] == 1
    assert record["candidate"] is True


@pytest.mark.parametrize("symbol,side,level_price,ohlc,expected", [
    # Owner Editor's exact frozen final 5m candles. A low through the
    # corrected BREV level is a WICK touch, not a naked/full-body breakout.
    ("BREVUSDT", "lower", 0.10713,
     (0.11021, 0.11127, 0.10469, 0.10726), None),
    # EVAA has a genuine bearish candle body crossing its later HIGHER low.
    ("EVAAUSDT", "lower", 5.9656,
     (6.0242, 6.0432, 5.7238, 5.796), "DOWN"),
])
def test_wick_sweep_owner_frozen_final_candle_requires_body_not_wick(
        symbol, side, level_price, ohlc, expected):
    from geometry.naked_retest import naked_breakout_direction
    source = horizontal_level(
        symbol=symbol, timeframe="5", source=SOURCE_SWING_ZONE,
        pattern=None, side=side, price=level_price,
        anchor_time_ms=0, confirmed_at_ms=5 * M,
    )
    o, h, l, c = ohlc
    result = naked_breakout_direction(source.boundary, {
        "open_time_ms": 20 * M, "close_time_ms": 25 * M,
        "open": o, "high": h, "low": l, "close": c, "closed": True,
    })
    assert result == expected


def test_wick_sweep_owner_mirror_previous_wick_pierces_sloped_triangle_upper_ray(root, fixed_levels):
    # 5m-style RAREUSDT geometry: previous wick pierced the descending
    # upper line, but the next candle has a valid real-body crossing.
    level = line_level(symbol="TESTUSDT", timeframe="1",
                       pattern="Triangle Compression", side="upper",
                       first=(0, 103.0), second=(5 * M, 102.95),
                       confirmed_at_ms=6 * M)
    fixed_levels["levels"] = [level]
    bars = [(99.5, 100.0, 99.1, 99.5)] * 29
    bars.append((99.5, 103.1, 99.4, 99.5))  # only this wick pierces 102.71
    bars.append((99.5, 105.0, 99.4, 104.0))  # full-body breakout
    summary = observe(frame(bars), root)
    record = ms.load_state("TESTUSDT", "1", root)["records"][level.level_id]
    assert record["rejection"] == "prior_wick_breached_level"
    assert record["candidate"] is False and summary["new_candidates"] == 0


def test_wick_sweep_owner_mirror_pristine_slope_still_allows_breakout(root, fixed_levels):
    level = line_level(symbol="TESTUSDT", timeframe="1",
                       pattern="Triangle Compression", side="upper",
                       first=(0, 103.0), second=(5 * M, 102.95),
                       confirmed_at_ms=6 * M)
    fixed_levels["levels"] = [level]
    bars = [(99.5, 100.0, 99.1, 99.5)] * 30
    bars.append((99.5, 105.0, 99.4, 104.0))
    summary = observe(frame(bars), root)
    record = ms.load_state("TESTUSDT", "1", root)["records"][level.level_id]
    assert record["candidate"] is True and summary["new_candidates"] == 1


@pytest.mark.parametrize("premature_wick", [False, True])
@pytest.mark.parametrize("pattern,side", [
    ("Falling Wedge", "upper"), ("Triangle Compression", "upper"),
    ("Triangle Compression", "lower"),
])
def test_compression_mirror_checks_post_end_confirmation_gap(
        root, fixed_levels, premature_wick, pattern, side):
    from mirror_levels.levels import levels_from_geometry

    geometry = {
        "upper_line": {"anchor_index": 0, "second_index": 5,
                       "slope": -0.01, "intercept": 103.0},
        "lower_line": {"anchor_index": 1, "second_index": 24,
                       "slope": -0.005, "intercept": 99.0},
        "end_index": 24,
    }
    if pattern == "Triangle Compression":
        geometry["lower_line"]["slope"] = 0.005
    if side == "lower":
        upper, lower = geometry["upper_line"], geometry["lower_line"]
        geometry["upper_line"], geometry["lower_line"] = (
            {**lower, "slope": -lower["slope"], "intercept": 200-lower["intercept"]},
            {**upper, "slope": -upper["slope"], "intercept": 200-upper["intercept"]},
        )
    levels = levels_from_geometry(
        symbol="TESTUSDT", timeframe="1", pattern=pattern,
        geometry=geometry, candle_times_ms=[i * M for i in range(29)],
        decision_index=27,
    )
    level = next(lv for lv in levels if lv.side == side)
    assert level.confirmed_at_ms == 28 * M
    assert level.provenance["formation_end_open_ms"] == 24 * M
    fixed_levels["levels"] = [level]
    bars = [(99.5, 100.0, 99.1, 99.5)] * 30
    bars[24] = (99.5, 102.76, 99.1, 99.5)  # formation contact at END
    if premature_wick:
        bars[26] = (99.5, 102.75, 99.1, 99.5)  # before confirmation, after END
    bars.append((99.5, 105.0, 99.4, 104.0))
    if side == "lower":
        bars = [(200-o, 200-l, 200-h, 200-c) for o,h,l,c in bars]
    summary = observe(frame(bars), root)
    record = ms.load_state("TESTUSDT", "1", root)["records"][level.level_id]
    assert record["candidate"] is (not premature_wick)
    assert summary["new_candidates"] == (0 if premature_wick else 1)
    assert record["rejection"] == ("prior_wick_breached_level" if premature_wick else None)


@pytest.mark.parametrize("side", ["upper", "lower"])
@pytest.mark.parametrize("contact", ["clean", "equal", "pierced", "missing"])
def test_l_shape_mirror_checks_history_from_original_extreme(side, contact):
    from types import SimpleNamespace
    from mirror_levels.levels import levels_from_l_shape

    formation = SimpleNamespace(
        direction="LONG" if side == "upper" else "SHORT",
        extreme_index=2, breakout_index=6, as_of_index=6,
        breakout_level=100.0,
    )
    (level,) = levels_from_l_shape(
        symbol="TESTUSDT", timeframe="1", formation=formation,
        candle_times_ms=[i * M for i in range(7)],
        known_at_breakout_open=True,
    )
    assert level.confirmed_at_ms == 6 * M
    rows = [{"open_time_ms": i * M, "close_time_ms": (i + 1) * M,
             "high": 99.0 if side == "upper" else 102.0,
             "low": 98.0 if side == "upper" else 101.0}
            for i in range(3, 6)]
    if contact == "missing":
        rows.pop(1)
    elif contact != "clean":
        rows[1]["high" if side == "upper" else "low"] = (
            100.0 if contact == "equal" else
            (101.0 if side == "upper" else 99.0)
        )
    expected = {
        "clean": None,
        "equal": "prior_wick_breached_level",
        "pierced": "prior_wick_breached_level",
        "missing": "prior_wick_history_unavailable",
    }
    assert ms._prior_wick_rejection(level, rows, 6 * M) == expected[contact]


@pytest.mark.parametrize("pattern,selected_side", [
    ("Falling Wedge", "upper"), ("Rising Wedge", "lower"),
])
def test_wedge_chart_retains_original_counterpart_without_registering_it(
        root, fixed_levels, pattern, selected_side):
    geometry = {
        "upper_line": {"anchor_index": 0, "second_index": 5,
                       "slope": -0.01, "intercept": 103.0},
        "lower_line": {"anchor_index": 1, "second_index": 24,
                       "slope": -0.005, "intercept": 99.0},
        "end_index": 24,
    }
    bars = [(99.5, 100.0, 99.1, 99.5)] * 30
    breakout = (99.5, 105.0, 99.4, 104.0)
    if pattern == "Rising Wedge":
        geometry["upper_line"], geometry["lower_line"] = (
            {**geometry["lower_line"], "slope": 0.005, "intercept": 101.0},
            {**geometry["upper_line"], "slope": 0.01, "intercept": 97.0},
        )
        bars = [(200-o, 200-l, 200-h, 200-c) for o,h,l,c in bars]
        o,h,l,c = breakout
        breakout = (200-o, 200-l, 200-h, 200-c)
    # Collect using the production detector adapter at its original decision.
    source_frame = frame(bars[:28])
    sources = fixed_levels["original"](
        "TESTUSDT", "1", source_frame,
        wedge_result={"pattern": pattern, "geometry": geometry,
                      "scanner_formation_id": "original-formation"})
    (level,) = [lv for lv in sources if lv.pattern == pattern]
    assert level.side == selected_side
    counterpart = level.provenance["chart_only_counterpart"]
    assert counterpart["side"] != selected_side
    assert counterpart["confirmed_at_ms"] == level.confirmed_at_ms == 28 * M
    fixed_levels["levels"] = [level]
    observe(source_frame, root)
    persisted = ms.load_state("TESTUSDT", "1", root)
    assert set(persisted["records"]) == {level.level_id}
    assert [lv["level_id"] for lv in persisted["registry"]["levels"]] == [level.level_id]
    # Later snapshot no longer detects the formation; chart uses original state.
    fixed_levels["levels"] = []
    summary = observe(frame(bars + [breakout]), root)
    assert summary["new_candidates"] == 1
    state = ms.load_state("TESTUSDT", "1", root)
    assert set(state["records"]) == {level.level_id}
    assert [lv["level_id"] for lv in state["registry"]["levels"]] == [level.level_id]
    (pending,) = state["pending_notifications"]
    chart = pending["chart"]
    assert {lv["side"] for lv in chart["levels"]} == {"upper", "lower"}
    assert len(chart["levels"]) == 2
    assert [lv["level_id"] for lv in chart["levels"] if lv["selected"]] == [level.level_id]
    (visual_only,) = [lv for lv in chart["levels"] if not lv["selected"]]
    assert visual_only == {**counterpart, "selected": False}
    assert all(row["open_time_ms"] <= 30 * M for row in chart["geometry_candles"])


@pytest.mark.parametrize("selected_side", ["upper", "lower"])
def test_triangle_chart_preserves_exact_pair_after_opposite_alias(selected_side, fixed_levels):
    from mirror_levels.levels import LevelRegistry

    source_frame = frame(flat_bars(30))
    geometry = {
        "upper_line": {"anchor_index": 0, "second_index": 15,
                       "slope": -0.02, "intercept": 104.0},
        "lower_line": {"anchor_index": 1, "second_index": 16,
                       "slope": 0.02, "intercept": 96.0},
        "end_index": 16,
    }
    levels = [lv for lv in fixed_levels["original"](
        "TESTUSDT", "1", source_frame,
        wedge_result={"pattern": "Triangle Compression", "geometry": geometry,
                      "scanner_formation_id": "original"})
        if lv.pattern == "Triangle Compression"]
    assert len(levels) == 2
    assert all(ms.mirror_level_allowed(lv) for lv in levels)
    selected = next(lv for lv in levels if lv.side == selected_side)
    opposite = next(lv for lv in levels if lv.side != selected_side)

    # The other side already has a near-identical registered primary from
    # a distinct formation. Normal registry reconciliation must not change.
    earlier = line_level(
        symbol="TESTUSDT", timeframe="1", pattern="Triangle Compression",
        side=opposite.side, first=(opposite.anchors[0][0], opposite.anchors[0][1] + 0.01),
        second=(opposite.anchors[1][0], opposite.anchors[1][1] + 0.01),
        confirmed_at_ms=29*M,
        provenance={"parent_formation_id": "earlier", "decision_index": 28})
    registry = LevelRegistry()
    registry.add(earlier)
    for lv in levels:
        registry.add(lv, merge_tolerance=0.05, prefer_existing=True)
    assert set(registry.levels) == {earlier.level_id, selected.level_id}
    assert registry.get(opposite.level_id) == earlier
    registry = LevelRegistry.from_dict(registry.to_dict())

    # Even if the selected level also has an alias from that earlier
    # formation, the image must never borrow its unrelated opposite ray.
    record = {"sources": [ms._source_entry(selected), ms._source_entry(earlier)],
              "naked_retest": {"breakout": {"open_time_ms": 31*M}}}
    rows = ms.closed_rows(frame(flat_bars(33)).iloc[:-1], "1")
    chart = ms._frozen_event_chart("TESTUSDT", "1", rows, registry,
                                   selected.level_id, record, "breakout")
    assert {lv["level_id"] for lv in chart["levels"]} == {selected.level_id, opposite.level_id}
    assert [lv["level_id"] for lv in chart["levels"] if lv["selected"]] == [selected.level_id]
    visual, = [lv for lv in chart["levels"] if not lv["selected"]]
    assert visual == {**selected.provenance["chart_only_counterpart"], "selected": False}
    assert visual["anchors"] == opposite.to_dict()["anchors"]
    assert all(row["open_time_ms"] <= 31*M for row in chart["geometry_candles"])
    assert set(registry.levels) == {earlier.level_id, selected.level_id}


@pytest.mark.parametrize("pattern", ["Falling Wedge", "Triangle Compression"])
def test_legacy_engine_compression_without_end_cannot_prove_freshness(pattern):
    level = line_level(symbol="TESTUSDT", timeframe="1",
                       pattern=pattern, side="upper",
                       first=(0, 103.0), second=(5 * M, 102.95),
                       confirmed_at_ms=28 * M,
                       provenance={"decision_index": 27})
    rows = [{"open_time_ms": i*M, "close_time_ms": (i+1)*M,
             "high": 100.0, "low": 99.0} for i in (28, 29)]
    assert ms._prior_wick_rejection(level, rows, 30 * M) == "prior_wick_history_unavailable"


def test_level_without_parent_fresh_breakout_becomes_candidate_and_first_retest_is_terminal(root, fixed_levels):
    level = level_at(101.0, 5 * M)
    fixed_levels["levels"] = [level]
    bars = breakout_bars()
    summary = observe(frame(bars), root)
    assert summary["new_candidates"] == 1
    assert summary["pending"] == [{"level_id": level.level_id, "kind": "breakout"}]
    record = ms.load_state("TESTUSDT", "1", root)["records"][level.level_id]
    assert record["status"] == STATUS_UNTESTED and record["candidate"] is True
    assert record["freshness"] == "FRESH" and record["rejection"] is None
    assert record["sources"][0]["parent_pattern"] is None                  # no parent pattern

    # First retest: price returns to the level.
    bars += [(103.0, 103.2, 102.0, 102.5), (102.5, 102.6, 100.9, 101.5)]
    summary = observe(frame(bars), root)
    record = ms.load_state("TESTUSDT", "1", root)["records"][level.level_id]
    assert record["status"] == STATUS_RETESTED and record["lifecycle"] == ms.LIFECYCLE_DONE
    assert record["naked_retest"]["retest"]["open_time_ms"] == (len(bars) - 1) * M
    assert [p["kind"] for p in summary["pending"]] == ["breakout"]  # retest remains durable, not Telegram spam

    # Repeated retests never re-arm the level or produce new events.
    bars += [(101.5, 102.0, 100.5, 101.0), (101.0, 104.0, 100.8, 103.5), (103.5, 103.6, 100.7, 101.2)]
    summary = observe(frame(bars), root)
    assert summary["events"] == [] and summary["new_candidates"] == 0
    record = ms.load_state("TESTUSDT", "1", root)["records"][level.level_id]
    assert record["status"] == STATUS_RETESTED
    assert record["naked_retest"]["retest"]["open_time_ms"] == (len(bars) - 4) * M


def test_stale_and_weak_breakouts_are_tracked_with_a_rejection_reason_never_as_candidates(root, fixed_levels):
    stale = level_at(101.0, 5 * M)
    fixed_levels["levels"] = [stale]
    bars = breakout_bars() + [(103.0, 103.5, 102.8, 103.2)] * 5         # Scanner saw it 5 candles late
    observe(frame(bars), root)
    record = ms.load_state("TESTUSDT", "1", root)["records"][stale.level_id]
    assert record["status"] == STATUS_UNTESTED and record["candidate"] is False
    assert record["freshness"] == "STALE" and record["rejection"].startswith("stale_breakout:5")

    weak = level_at(100.05, 5 * M, symbol="TESTUSDT")
    fixed_levels["levels"] = [weak]
    ms.state_path("TESTUSDT", "1", root).unlink()
    observe(frame(flat_bars(30) + [(99.99, 100.2, 99.9, 100.1)]), root)  # full body, tiny vs ATR 1.0
    record = ms.load_state("TESTUSDT", "1", root)["records"][weak.level_id]
    assert record["candidate"] is False and record["rejection"].startswith("weak_breakout_body")
    assert ms.load_state("TESTUSDT", "1", root)["pending_notifications"] == []


def test_waiting_level_expires_and_history_gap_rejects(root, fixed_levels):
    level = level_at(150.0, 5 * M)
    fixed_levels["levels"] = [level]
    observe(frame(flat_bars(ms.WAITING_EXPIRY_CANDLES + 10)), root)
    record = ms.load_state("TESTUSDT", "1", root)["records"][level.level_id]
    assert record["lifecycle"] == ms.LIFECYCLE_REJECTED and record["rejection"] == "expired_before_breakout"

    gapped = level_at(160.0, 5 * M)
    fixed_levels["levels"] = [gapped]
    observe(frame(flat_bars(20)), root)
    later = frame(flat_bars(60)).iloc[40:].reset_index(drop=True)         # 20 candles missing
    observe(later, root)
    record = ms.load_state("TESTUSDT", "1", root)["records"][gapped.level_id]
    assert record["lifecycle"] == ms.LIFECYCLE_REJECTED and record["rejection"] == "history_gap"


# --- dedup ------------------------------------------------------------------------------------------

def test_wick_sweep_box_overlay_never_rekeys_shared_breakout_r0_after_retest(root):
    # Box-overlay reads Scanner MIRROR candidates independently of the
    # standalone handoff. A two-level breakout must not acquire two separate
    # boundary-derived risk campaigns or re-key after its first target ends.
    import mirror_retest_robot as mirror
    from mirror_levels.levels import LevelRegistry
    from mirror_levels.tracker import new_record
    levels = [
        horizontal_level(
            symbol="TESTUSDT", timeframe="5", source=SOURCE_SWING_ZONE,
            pattern=None, side="upper", price=price,
            anchor_time_ms=i * 5 * M, confirmed_at_ms=10 * M,
        ) for i, price in enumerate((101.0, 102.0, 103.0))
    ]
    registry = LevelRegistry()
    records = {}
    for index, level in enumerate(levels):
        registry.add(level)
        record = new_record(level)
        record.update(candidate=True, lifecycle=ms.LIFECYCLE_TRACKING,
                      status=STATUS_UNTESTED, rejection=None)
        record["naked_retest"]["breakout"] = {
            "direction": "UP", "campaign_direction": "SHORT",
            "open_time_ms": 30 * M if index < 2 else 40 * M,
            "close_time_ms": 35 * M if index < 2 else 45 * M,
        }
        records[level.level_id] = record
    state = ms.empty_state("TESTUSDT", "5")
    state.update(registry=registry.to_dict(), records=records,
                 pending_notifications=[
                     {"level_id":lv.level_id, "kind": "breakout"} for lv in levels
                 ])
    ms.save_state(state, root)
    sources = mirror.scanner_level_sources("TESTUSDT", root=root)
    assert [x["level_id"] for x in sources] == [levels[2].level_id]
    # The owner sees both separate level targets; only Box-overlay's
    # executable source path hides the ambiguous shared-risk group.
    assert [x["level_id"] for x in ms.load_state(
        "TESTUSDT", "5", root)["pending_notifications"]] == [
            lv.level_id for lv in levels
        ]
    # After retest closes the first source, its original candidate remains
    # durable. It must still prevent the other from becoming a fresh R0.
    records[levels[0].level_id].update(
        lifecycle=ms.LIFECYCLE_DONE, status=STATUS_RETESTED
    )
    ms.save_state(state, root)
    assert [x["level_id"] for x in mirror.scanner_level_sources(
        "TESTUSDT", root=root)] == [levels[2].level_id]
    assert [x["level_id"] for x in mirror.scanner_level_sources(
        "TESTUSDT", root=root)] == [levels[2].level_id]


@pytest.mark.parametrize("retired_tf", ["5", "1"])
def test_wick_sweep_box_overlay_risk_fence_survives_actual_record_retention(
        root, fixed_levels, retired_tf):
    import mirror_retest_robot as mirror
    from mirror_levels.levels import LevelRegistry
    from mirror_levels.tracker import new_record

    # The Scanner's real retention pass removes a finished source older than
    # three days, while the other source remains BROKEN_UNTESTED. Exercise
    # both same-file and M1/M5 state-file histories.
    offset = 4 * 86_400_000
    levels = [
        horizontal_level(symbol="TESTUSDT", timeframe=tf, source=SOURCE_SWING_ZONE,
                         pattern=None, side="upper", price=price,
                         anchor_time_ms=0, confirmed_at_ms=15 * M)
        for tf, price in ((retired_tf, 101.0), ("5", 102.0), ("5", 103.0))
    ]
    for tf in {retired_tf, "5"}:
        registry = LevelRegistry()
        records = {}
        for index, level in enumerate(levels):
            if level.timeframe != tf:
                continue
            registry.add(level)
            record = new_record(level)
            record.update(candidate=True, lifecycle=ms.LIFECYCLE_DONE if index == 0
                          else ms.LIFECYCLE_TRACKING,
                          status=STATUS_RETESTED if index == 0 else STATUS_UNTESTED,
                          rejection=None, last_event_ms=50 * M)
            close = 35 * M if index < 2 else 45 * M
            record["naked_retest"].update(
                breakout={"direction": "UP", "campaign_direction": "SHORT",
                          "open_time_ms": close - int(tf) * M, "close_time_ms": close},
                cursor_close_time_ms=offset + 4 * int(tf) * M,
            )
            # Active records already consumed this closed prefix; isolate
            # the actual retention path from unrelated entry-pattern discovery.
            record["entry_cursors"] = {"5": offset + 20 * M, "1": offset + 20 * M}
            records[level.level_id] = record
        state = ms.empty_state("TESTUSDT", tf)
        state.update(registry=registry.to_dict(), records=records)
        ms.save_state(state, root)

    assert [x["level_id"] for x in mirror.scanner_level_sources(
        "TESTUSDT", root=root)] == [levels[2].level_id]

    df = frame(flat_bars(4, price=110), step=int(retired_tf) * M)
    df["time"] += offset
    ms.observe_mirror_levels("TESTUSDT", df, timeframe=retired_tf, root=root,
                             now_ms=offset + 4 * int(retired_tf) * M)
    reloaded = ms.load_state("TESTUSDT", retired_tf, root)
    assert levels[0].level_id not in reloaded["records"]
    assert levels[0].level_id not in LevelRegistry.from_dict(reloaded["registry"]).levels
    assert reloaded["retired_candidate_breakouts"] == [[35 * M, "SHORT"]]
    assert ms.load_state("TESTUSDT", "5", root)["records"][levels[1].level_id]["status"] == STATUS_UNTESTED
    assert [x["level_id"] for x in mirror.scanner_level_sources(
        "TESTUSDT", root=root)] == [levels[2].level_id]

    if retired_tf == "5":
        terms = {"level_id": levels[1].level_id, "level_breakout_close_ms": 35 * M,
                 "level_breakout_direction": "UP"}
        assert ms._standalone_multisource_breakout_unresolved(reloaded, terms)
        terms.update(level_id=levels[2].level_id, level_breakout_close_ms=45 * M)
        assert not ms._standalone_multisource_breakout_unresolved(reloaded, terms)


def test_wick_sweep_two_distinct_fresh_levels_one_breakout_candle_are_both_observed(
        root, fixed_levels):
    # Owner diagram: separate #1 and #2 extrema can be pierced by the same
    # naked candle. Their targets differ, so neither is an event duplicate.
    first = level_at(101.0, 5 * M)
    second = level_at(102.0, 5 * M)
    fixed_levels["levels"] = [first, second]
    summary = observe(frame(flat_bars(30)), root)
    assert summary["new_candidates"] == 0
    bars = flat_bars(30)
    bars.append((100.0, 104.5, 99.9, 104.0))
    summary = observe(frame(bars), root)
    state = ms.load_state("TESTUSDT", "1", root)
    assert {key for key, row in state["records"].items() if row["candidate"]} == {
        first.level_id, second.level_id
    }
    assert summary["new_candidates"] == 2
    assert {item["level_id"] for item in state["pending_notifications"]} == {
        first.level_id, second.level_id
    }
    # Repeated closed Scanner prefix is idempotent, no duplicate cards.
    observe(frame(bars), root)
    repeated = ms.load_state("TESTUSDT", "1", root)
    assert len(repeated["pending_notifications"]) == 2


def test_wick_sweep_two_nearby_dated_swing_extrema_never_atr_alias(
        root, fixed_levels):
    # The old registry merged distinct real extrema whenever their
    # prices differed by <= 0.25 ATR. Owner explicitly wants both
    # potential mirror-return targets even when the gap is tiny.
    a = horizontal_level(
        symbol="TESTUSDT", timeframe="1", source=SOURCE_SWING_ZONE,
        pattern=None, side="upper", price=101.0,
        anchor_time_ms=2 * M, confirmed_at_ms=6 * M,
    )
    b = horizontal_level(
        symbol="TESTUSDT", timeframe="1", source=SOURCE_SWING_ZONE,
        pattern=None, side="upper", price=101.05,
        anchor_time_ms=12 * M, confirmed_at_ms=16 * M,
    )
    fixed_levels["levels"] = [a, b]
    observe(frame(flat_bars(30)), root)
    state = ms.load_state("TESTUSDT", "1", root)
    assert set(state["records"]) == {a.level_id, b.level_id}
    assert set(ms.LevelRegistry.from_dict(state["registry"]).levels) == {
        a.level_id, b.level_id
    }
    summary = observe(frame(flat_bars(30) + [
        (100.0, 104.5, 99.9, 104.0)
    ]), root)
    state = ms.load_state("TESTUSDT", "1", root)
    assert summary["new_candidates"] == 2
    assert {lid for lid, record in state["records"].items()
            if record["candidate"]} == {a.level_id, b.level_id}
    observe(frame(flat_bars(30) + [(100.0, 104.5, 99.9, 104.0)]), root)
    assert len(ms.load_state("TESTUSDT", "1", root)["pending_notifications"]) == 2


def test_one_real_level_from_several_sources_and_repeated_scans_is_one_candidate(root, fixed_levels):
    swing = level_at(101.0, 5 * M)
    box_top = level_at(101.1, 8 * M, source="pattern_boundary", pattern="IKIGAI_BOX")
    l_shape = level_at(100.95, 9 * M, source="pattern_boundary", pattern="L-shape")
    fixed_levels["levels"] = [box_top, swing, l_shape]
    bars = flat_bars(30)
    observe(frame(bars), root)
    observe(frame(bars), root)                                             # same snapshot again
    bars = breakout_bars()
    summary = observe(frame(bars), root)
    state = ms.load_state("TESTUSDT", "1", root)
    assert list(state["records"]) == [swing.level_id]                      # first registered wins
    assert {s["level_id"] for s in state["records"][swing.level_id]["sources"]} == {
        swing.level_id, l_shape.level_id}
    assert summary["new_candidates"] == 1 and len(summary["pending"]) == 1

    # A Scanner re-fit of one sloped boundary (new second anchor, same line) is the same level.
    first = line_level(symbol="TESTUSDT", timeframe="1", pattern="Falling Wedge", side="upper",
                       first=(0, 110.0), second=(10 * M, 108.0), confirmed_at_ms=12 * M)
    refit = line_level(symbol="TESTUSDT", timeframe="1", pattern="Triangle Compression", side="upper",
                       first=(0, 110.0), second=(14 * M, 107.2), confirmed_at_ms=16 * M)
    other = line_level(symbol="TESTUSDT", timeframe="1", pattern="Falling Wedge", side="upper",
                       first=(0, 110.0), second=(14 * M, 105.0), confirmed_at_ms=16 * M)
    fixed_levels["levels"] = [first, refit, other]
    observe(frame(breakout_bars() + [(103.0, 103.5, 102.8, 103.2)]), root)
    records = ms.load_state("TESTUSDT", "1", root)["records"]
    assert first.level_id in records and refit.level_id not in records and other.level_id in records


# --- FVG / Robot neutrality -------------------------------------------------------------------------

def test_fvg_is_a_quality_attribute_that_never_creates_or_admits_a_candidate(root, fixed_levels):
    level = level_at(101.0, 5 * M)
    fixed_levels["levels"] = [level]
    # Same breakout, once inside a bullish FVG (candle 3 low above candle 1 high) and once without.
    with_gap = flat_bars(30) + [(100.0, 100.4, 99.9, 100.3), (100.3, 103.4, 100.2, 103.2),
                                (103.2, 103.6, 101.5, 103.4)]
    observe(frame(with_gap), root)
    gapped = ms.load_state("TESTUSDT", "1", root)["records"][level.level_id]
    assert gapped["imbalance"] and gapped["imbalance"][0]["direction"] == "BULLISH"
    robot = gapped["robot"]
    assert robot["executable"] is False and robot["admission_allowed"] is False
    assert robot["mode"] == "OBSERVE_ONLY" and robot["risk_reason"] == "robot_execution_not_authorized"
    assert robot["robot_handoff_executable"] is False and robot["paper_admission"] == "NOT_AUTHORIZED"

    ms.state_path("TESTUSDT", "1", root).unlink()
    observe(frame(breakout_bars()), root)                                 # no third candle: no gap
    plain =ms.load_state("TESTUSDT", "1", root)["records"][level.level_id]
    assert plain["imbalance"] == [] and plain["candidate"] is gapped["candidate"] is True

    # A gap next to a weak breakout does not rescue it.
    weak = level_at(100.05, 5 * M)
    fixed_levels["levels"] = [weak]
    ms.state_path("TESTUSDT", "1", root).unlink()
    observe(frame(flat_bars(30) + [(99.6, 99.7, 99.55, 99.65), (99.99, 100.2, 99.9, 100.1),
                                   (100.1, 100.3, 99.8, 100.2)]), root)
    assert ms.load_state("TESTUSDT", "1", root)["records"][weak.level_id]["candidate"] is False


def test_detection_never_touches_the_robot_candidate_store_or_paper(root, fixed_levels, monkeypatch):
    import robot_candidate_store

    def forbidden(*args, **kwargs):
        raise AssertionError("MIRROR detection must not persist a Robot candidate")

    monkeypatch.setattr(robot_candidate_store, "create_signal_snapshot", forbidden)
    fixed_levels["levels"] = [level_at(101.0, 5 * M)]
    assert observe(frame(breakout_bars()), root)["new_candidates"] == 1
    # The detector module itself needs no PAPER runtime or candidate store at all.
    code =("import sys, mirror_scanner; "
            "assert not any(m.startswith('terminal.runtime') or m == 'robot_candidate_store' "
            "for m in sys.modules), sorted(m for m in sys.modules if 'terminal' in m)")
    subprocess.run([sys.executable, "-c", code], check=True, cwd=Path(__file__).parents[1])


# --- restart / durability ---------------------------------------------------------------------------

def test_resume_from_durable_state_equals_one_replay(root, fixed_levels, tmp_path):
    fixed_levels["levels"] = [level_at(101.0, 5 * M), level_at(99.0, 5 * M, side="lower")]
    bars = breakout_bars() + [(103.0, 103.2, 102.0, 102.5), (102.5, 102.6, 100.9, 101.5)]
    other = tmp_path / "one_shot"
    ms.observe_mirror_levels("TESTUSDT", frame(bars), timeframe="1", root=other, now_ms=0)
    for end in range(25, len(bars) + 1):                                   # one process start per candle
        observe(frame(bars[:end]), root)
    resumed = ms.load_state("TESTUSDT", "1", root)
    one_shot = ms.load_state("TESTUSDT", "1", other)
    for level_id, record in one_shot["records"].items():
        keep = ("status", "naked_retest", "breakout_evidence", "imbalance")
        assert {k: resumed["records"][level_id][k] for k in keep} == {k: record[k] for k in keep}


def test_unreadable_state_is_never_overwritten_and_skips_the_symbol(root, fixed_levels):
    fixed_levels["levels"] = [level_at(101.0, 5 * M)]
    path = ms.state_path("TESTUSDT", "1", root)
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")
    assert observe(frame(breakout_bars()), root) is None
    assert path.read_text(encoding="utf-8") == "{not json"
    events = [json.loads(line) for line in (root / ms.EVENTS_FILE).read_text(encoding="utf-8").splitlines()]
    assert events[-1]["event"] == "mirror_state_unreadable"


# --- Telegram / Terminal surfaces ---------------------------------------------------------------------

@pytest.fixture
def telegram(monkeypatch, config_stub):
    sent = []
    monkeypatch.setattr(config_stub, "TELEGRAM_ENABLED", True, raising=False)
    import notification

    outcome = {"ok": True}
    monkeypatch.setattr(notification, "send_message_to_recipients",
                        lambda text, reply_markup=None: (sent.append(text), outcome["ok"])[1])
    monkeypatch.setattr(notification, "build_tradingview_keyboard", lambda *a, **k: {"inline_keyboard": []})
    return sent, outcome


def test_pending_card_survives_a_failed_send_and_is_delivered_exactly_once(root, fixed_levels, telegram):
    sent, outcome = telegram
    level = line_level(symbol="TESTUSDT", timeframe="1", pattern="Rising Wedge", side="lower",
                       first=(0, 100.0), second=(10 * M, 100.5), confirmed_at_ms=12 * M,
                       provenance={"parent_pattern": "Rising Wedge", "parent_formation_id": "0:60000"})
    fixed_levels["levels"] = [level]
    bars = [(c + 0.5, c + 0.7, c + 0.3, c + 0.5) for c in (100 + 0.05 * i for i in range(30))]
    bars.append((101.9, 102.0, 97.5, 97.8))                                # full-body breakdown
    observe(frame(bars), root)

    outcome["ok"] = False
    assert ms.send_mirror_notifications("TESTUSDT", "1", root=root) == 0
    assert ms.load_state("TESTUSDT", "1", root)["pending_notifications"]  # still pending after failure
    outcome["ok"] = True
    assert ms.send_mirror_notifications("TESTUSDT", "1", root=root) == 1
    assert ms.send_mirror_notifications("TESTUSDT", "1", root=root) == 0
    assert len(sent) == 2
    card = sent[-1]
    assert "MIRROR · TESTUSDT 1m · пробой" in card and "Пробой вниз (ретест-кампания LONG)" in card
    assert "Rising Wedge lower — наклонная A1" in card and "→ A2" in card     # both anchors
    assert "Ретест: ещё не было" in card and "PAPER-допуск MIRROR не авторизован" in card
    state = ms.load_state("TESTUSDT", "1", root)
    assert state["pending_notifications"] == []
    assert state["records"][level.level_id]["notified"] == [{"kind": "breakout", "result": True}]


def test_terminal_route_projects_mirror_levels_read_only(root, fixed_levels):
    from terminal.runtime.paper_http_server import PaperHttpHandler

    fixed_levels["levels"] = [level_at(101.0, 5 * M), level_at(130.0, 5 * M)]
    observe(frame(breakout_bars()), root)
    before = ms.state_path("TESTUSDT", "1", root).read_bytes()
    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        with urlopen(f"http://{host}:{port}/api/scanner/mirror-levels", timeout=5) as response:
            payload = json.loads(response.read().decode("utf-8"))
        with urlopen(f"http://{host}:{port}/api/scanner/mirror-levels?include_waiting=1", timeout=5) as response:
            everything = json.loads(response.read().decode("utf-8"))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
    assert payload["ok"] is True and payload["paper_admission"] == "NOT_AUTHORIZED"
    assert payload["paper_admission_scope"] == "MIRROR_LEVEL_OBSERVATION"
    assert payload["counts"] == {STATUS_UNTESTED: 1, STATUS_WAITING: 1}
    (row,) = payload["levels"]
    assert row["candidate"] is True and row["breakout"]["direction"] == "UP"
    assert row["level_geometry_text"] == "горизонталь 101" and row["parent_patterns"] == []
    assert row["mirror_origin_label"] == "Горизонтальный зеркальный уровень"
    assert row["mirror_role_label"] == "Смена роли не подтверждена"
    assert all(item["mirror_origin_label"] == "Горизонтальный зеркальный уровень" for item in everything["levels"])
    assert row["first_retest_text"].startswith("ещё не было")
    assert len(everything["levels"]) == 2
    assert ms.state_path("TESTUSDT", "1", root).read_bytes() == before




def test_mirror_level_observation_does_not_mask_separate_entry_handoff(root, fixed_levels):
    """Historical observation remains non-executable; exact handoff is visible separately."""
    fixed_levels["levels"] = [level_at(101.0, 5 * M), level_at(130.0, 5 * M)]
    observe(frame(breakout_bars()), root)
    state = ms.load_state("TESTUSDT", "1", root)
    (source_id,) = [level_id for level_id, record in state["records"].items()
                    if record["candidate"] is True]
    state["standalone_entries"] = [{
        "entry_id": "mirror-source@1@123",
        "terms": {"level_id": source_id, "source_timeframe": "1"},
        "handoff": "HANDED", "candidate_id": "original-mirror-robot-candidate",
    }, {
        "entry_id": "unknown-source@1@123",
        "terms": {"level_id": "unrelated-level", "source_timeframe": "1"},
        "handoff": "HANDED", "candidate_id": "other-candidate",
    }]
    ms.save_state(state, root)
    before = ms.state_path("TESTUSDT", "1", root).read_bytes()
    projected = ms.project_mirror_levels(root, include_waiting=True)
    assert projected["paper_admission"] == "NOT_AUTHORIZED"
    assert projected["paper_admission_scope"] == "MIRROR_LEVEL_OBSERVATION"
    rows = {row["level_id"]: row for row in projected["levels"]}
    source = rows[source_id]
    assert source["robot"]["executable"] is False
    assert source["robot"]["admission_allowed"] is False
    assert source["standalone_entry_handoffs"] == [{
        "entry_id": "mirror-source@1@123",
        "handoff": "HANDED", "candidate_id": "original-mirror-robot-candidate",
    }]
    assert all(row["standalone_entry_handoffs"] == [] for key, row in rows.items()
               if key != source_id)
    assert ms.state_path("TESTUSDT", "1", root).read_bytes() == before


def test_scan_finished_message_reports_mirror_candidates(config_stub):
    import main

    text = main.build_scan_finished_message(1, 2, 3, 0, 5, mirror_candidate_count=4)
    assert "MIRROR (наблюдение): новых кандидатов 4" in text
    assert "MIRROR" not in main.build_scan_finished_message(1, 2, 3, 0, 5)


def test_scanner_hook_feeds_5m_with_the_same_pass_1m_candles(monkeypatch, root, config_stub):
    import main

    calls = []
    monkeypatch.setattr(ms, "observe_mirror_levels",
                        lambda symbol, candles, **kw: calls.append((kw["timeframe"], kw["fine_candles"]))
                        or {"new_candidates": 1, "pending": []})
    monkeypatch.setattr(ms, "send_mirror_notifications", lambda *a, **k: 0)
    inputs = {tf: {"candles": frame(flat_bars(10), step=step), "wedge_result": None,
                   "horn_observation": None, "l_shape_observation": None}
              for tf, step in (("5", 5 * M), ("1", M))}
    assert main.observe_mirror_symbol("TESTUSDT", inputs) == (2, 0, 0)
    assert [tf for tf, _ in calls] == ["1", "5"]
    assert calls[0][1] is None and len(calls[1][1]) == 10 and calls[1][1][1]["close_time_ms"] == 2 * M


def test_ambiguous_5m_retest_of_a_sloped_level_is_settled_by_1m_candles(root, fixed_levels):
    step = 5 * M
    # Rising line; after an UP breakout a 5m candle whose low lies between the line's open/close values.
    level = line_level(symbol="TESTUSDT", timeframe="5", pattern="Falling Wedge", side="upper",
                       first=(0, 100.0), second=(10 * step, 101.0), confirmed_at_ms=12 * step)
    fixed_levels["levels"] = [level]
    bars = [(p - 1.0, p - 0.6, p - 1.4, p - 1.0) for p in (100 + 0.1 * i for i in range(30))]
    bars.append((102.6, 106.4, 102.5, 106.2))                              # i=30 line 103.0..103.1
    bars.append((106.0, 106.2, 103.15, 105.0))                             # line 103.1..103.2: ambiguous
    df = frame(bars, step=step)
    t = 31 * step
    fine = [{"open_time_ms": t + k * M, "close_time_ms": t + (k + 1) * M, "open": 105.0, "high": 105.2,
             "low": low, "close": 105.0, "closed": True}
            for k, low in enumerate((105.0, 104.0, 103.0, 104.5, 104.8))]  # 3rd minute dips through
    ms.observe_mirror_levels("TESTUSDT", df, timeframe="5", root=root, now_ms=0, fine_candles=fine)
    record = ms.load_state("TESTUSDT", "5", root)["records"][level.level_id]
    assert record["status"] == STATUS_RETESTED

    ms.state_path("TESTUSDT", "5", root).unlink()
    ms.observe_mirror_levels("TESTUSDT", df, timeframe="5", root=root, now_ms=0, fine_candles=None)
    record = ms.load_state("TESTUSDT", "5", root)["records"][level.level_id]
    assert record["status"] == "RETEST_UNPROVEN"                           # fail-closed without 1m proof


# --- pivots performance refactor ---------------------------------------------------------------------

def test_find_pivots_output_is_identical_to_the_previous_implementation():
    source = subprocess.check_output(["git", "show", "51d23a22:pivots.py"],
                                     cwd=Path(__file__).parents[1]).decode("utf-8")
    previous = types.ModuleType("previous_pivots")
    exec(source, previous.__dict__)
    import pivots

    frames = []
    for path in sorted((FIXTURES / "geometry_gold").glob("*_20261012.json"))[:3]:
        raw = json.loads(path.read_text())
        frames.append(pd.DataFrame(raw["candles"], columns=raw["columns"]))
    frames.append(pd.DataFrame(json.loads((FIXTURES / "l_shape_currency" / "CAKEUSDT_5m_window.json")
                                          .read_text())["candles"]))
    for df in frames:
        for min_change in (0.003, 0):
            old = previous.find_pivots(df.copy(), min_change=min_change)
            new = pivots.find_pivots(df.copy(), min_change=min_change)
            assert old == new
            assert [type(p["price"]) for p in old[0] + old[1]] == [type(p["price"]) for p in new[0] + new[1]]


# --- real candles ---------------------------------------------------------------------------------

def _real_frame(candles):
    return pd.DataFrame({"time": [c["open_time_ms"] for c in candles],
                         "open": [c["open"] for c in candles], "high": [c["high"] for c in candles],
                         "low": [c["low"] for c in candles], "close": [c["close"] for c in candles]})


def test_real_horn_kncusdt_does_not_originate_mirror(root):
    raw = json.loads((FIXTURES / "mirror_levels" / "horn_KNCUSDT_5_1792842000000.json").read_text())
    event, df = raw["event"], _real_frame(raw["candles"])
    decision = next(i for i, c in enumerate(raw["candles"]) if c["open_time_ms"] == event["decision_time_ms"])
    for end in range(decision + 2, len(df) + 1):
        window = df.iloc[max(0, end - 200):end].reset_index(drop=True)
        ms.observe_mirror_levels("KNCUSDT", window, timeframe="5", root=root, box_source=False,
                                 horn_observation=event if end == decision + 2 else None,
                                 now_ms=int(window["time"].iloc[-1]))
    state = ms.load_state("KNCUSDT", "5", root)
    assert all(level["pattern"] != "Broadening" for level in state["registry"]["levels"])
    assert all(row["level"]["pattern"] != "Broadening" for row in ms.project_mirror_levels(root, include_waiting=True)["levels"])


def test_real_drift_wedge_5m_post_end_wicks_reject_mirror_candidate(root, fixed_levels, monkeypatch):
    raw = json.loads((FIXTURES / "mirror_levels" / "wedge_DRIFTUSDT_d954e71a03.json").read_text())
    snapshot, step = raw["signal_snapshot"], 5 * M
    # The Scanner frame index base follows from the formation id (anchor timestamps of indices 87 / 65).
    upper_ms, lower_ms = (int(x) for x in snapshot["scanner_formation_id"].split(":"))
    base = upper_ms - snapshot["geometry"]["upper_line"]["anchor_index"] * step
    assert base + snapshot["geometry"]["lower_line"]["anchor_index"] * step == lower_ms
    scanner_frame = pd.DataFrame({"time": [base + i * step for i in range(201)],
                                  "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0})
    assert scanner_frame["time"][199] == snapshot["scanner_source_candle_time_ms"]
    monkeypatch.setattr(ms, "swing_levels", lambda *a, **k: ())
    wedge_levels = [lv for lv in fixed_levels["original"]("DRIFTUSDT", "5", scanner_frame,
                                                          wedge_result=snapshot, box_source=False)
                    if lv.pattern == "Falling Wedge"]
    assert {lv.side for lv in wedge_levels} == {"upper"}
    upper = next(lv for lv in wedge_levels if lv.side == "upper")
    assert upper.anchors == ((upper_ms, 0.0145), (base + 128 * step, 0.01434))
    assert upper.provenance["parent_formation_id"] == snapshot["scanner_formation_id"]

    one_minute = pd.DataFrame(raw["candles"])
    one_minute["bucket"] = one_minute["open_time_ms"] // step * step
    five = one_minute.groupby("bucket").agg(open=("open", "first"), high=("high", "max"), low=("low", "min"),
                                            close=("close", "last"), n=("open", "size")).reset_index()
    five = five[five["n"] == 5].rename(columns={"bucket": "time"})[["time", "open", "high", "low", "close"]]
    fixed_levels["levels"] = wedge_levels
    for end in range(30, len(five) + 1, 4):
        window = five.iloc[:end].reset_index(drop=True)
        ms.observe_mirror_levels("DRIFTUSDT", window, timeframe="5", root=root, now_ms=0)
    records = ms.load_state("DRIFTUSDT", "5", root)["records"]
    upper_record = records[upper.level_id]
    # The frozen formation ended before several actual pre-confirmation wicks.
    # Preserve the observed breakout/retest history, but not MIRROR eligibility.
    assert upper.provenance["formation_end_open_ms"] == base + snapshot["geometry"]["end_index"] * step
    assert upper_record["candidate"] is False
    assert upper_record["rejection"] == "prior_wick_breached_level"
    assert upper_record["status"] == STATUS_RETESTED
    assert upper_record["naked_retest"]["breakout"]["direction"] == "UP"
    assert upper_record["naked_retest"]["breakout"]["open_time_ms"] == 1792844400000
    assert upper_record["naked_retest"]["retest"]["open_time_ms"] == 1792844700000
    assert set(records) == {upper.level_id}


def _gold_frame(name):
    raw = json.loads((FIXTURES / "geometry_gold" / name).read_text())
    df = (pd.DataFrame(raw["candles"], columns=raw["columns"]) if isinstance(raw["candles"][0], list)
          else pd.DataFrame(raw["candles"]))
    for key in ("open", "high", "low", "close"):
        df[key] = df[key].astype(float)
    df["time"] = df["time"].astype("int64")
    return df[["time", "open", "high", "low", "close"]]


def _scanner_wedge(window):
    from pivots import find_pivots
    from wedge import analyze_wedge

    highs, lows = find_pivots(window.copy())
    return analyze_wedge(highs, lows, current_index=len(window) - 1, candles=window)


@pytest.mark.parametrize("name,end", [("RSRUSDT_5m_triangle_owner_reference_20261012.json", 200),
                                      ("MEGAUSDT_5m_triangle_local_positive_20261012.json", 200)])
def test_real_triangle_boundaries_become_sloped_levels_with_both_anchors(root, name, end, config_stub):
    df = _gold_frame(name)
    window = df.iloc[max(0, end - 200):end].reset_index(drop=True)
    wedge = _scanner_wedge(window)
    assert wedge["pattern"] == "Triangle Compression"
    levels = [lv for lv in ms.collect_levels("XUSDT", "5", window, wedge_result=wedge, box_source=False)
              if lv.pattern == "Triangle Compression"]
    assert {lv.side for lv in levels} == {"upper", "lower"}
    times = list(window["time"])
    for lv in levels:
        line = wedge["geometry"][f"{lv.side}_line"]
        assert [t for t, _ in lv.anchors] == [times[line["anchor_index"]], times[line["second_index"]]]
        assert lv.confirmed_at_ms == times[-2] + 5 * M                     # known at the latest closed close
        assert lv.provenance["parent_pattern"] == "Triangle Compression"
    summary = ms.observe_mirror_levels("XUSDT", window, timeframe="5", wedge_result=wedge,
                                       box_source=False, root=root, now_ms=0)
    # Re-fits of the same triangle on the next candles reconcile into the registered lines.
    for later in range(end + 1, len(df) + 1):
        w = df.iloc[max(0, later - 200):later].reset_index(drop=True)
        ms.observe_mirror_levels("XUSDT", w, timeframe="5", wedge_result=_scanner_wedge(w),
                                 box_source=False, root=root, now_ms=0)
    state = ms.load_state("XUSDT", "5", root)
    triangle = [r for r in state["records"].values()
                if any(s["parent_pattern"] == "Triangle Compression" for s in r["sources"])]
    assert len(triangle) == 2 and summary["levels"] >= 2


def test_real_box_cpusdt_and_l_shape_levels_come_from_the_scanner_engines(root):
    box_window = _gold_frame("CPUSDT_5m_historical_first_impulse_20260923.json").iloc[:183]
    box_levels = [lv for lv in ms.collect_levels("CPUSDT", "5", box_window.reset_index(drop=True),
                                                 box_source=True) if lv.pattern == "IKIGAI_BOX"]
    assert box_levels == []  # Box boundaries are not MIRROR origins
    assert not [lv for lv in ms.collect_levels("CPUSDT", "5", box_window.reset_index(drop=True),
                                               box_source=False) if lv.pattern == "IKIGAI_BOX"]

    l_window = _gold_frame("RPLUSDT_5m_historical_first_impulse_20260923.json").iloc[:183].reset_index(drop=True)
    (l_level,) = [lv for lv in ms.collect_levels("RPLUSDT", "5", l_window, box_source=False)
                  if lv.pattern == "L-shape"]
    breakout_open = int(l_window["time"].iloc[-2])
    assert l_level.confirmed_at_ms == breakout_open                        # known when the breakout candle opens
    ms.observe_mirror_levels("RPLUSDT", l_window, timeframe="5", box_source=False, root=root, now_ms=0)
    record = ms.load_state("RPLUSDT", "5", root)["records"]
    l_record = next(r for r in record.values() if any(s["parent_pattern"] == "L-shape" for s in r["sources"]))
    assert l_record["status"] == STATUS_UNTESTED                          # the L-shape breakout candle itself
    assert l_record["naked_retest"]["breakout"]["open_time_ms"] == breakout_open


@pytest.mark.parametrize("first_handoff", ["PENDING", "HANDED"])
def test_wick_sweep_two_visual_sources_share_breakout_but_never_spend_split_r0(
        root, monkeypatch, first_handoff):
    # Two valid MIRROR levels/Telegram observations remain independent, but
    # risk-campaign identity downstream is still per-level. Fail closed
    # before Robot handoff, even when a previous source was already sent
    # on an earlier scan/restart; neither source may spend a second R0.
    from mirror_levels.levels import LevelRegistry
    from mirror_levels.tracker import new_record
    import pattern_robot_integration as bridge

    monkeypatch.setattr(bridge, "is_robot_executable_signal", lambda *a, **kw: True)
    monkeypatch.setattr(bridge, "prepare_robot_handoff",
                        lambda *a, **kw: pytest.fail("multi-source R0 spend"))
    registry = LevelRegistry()
    levels = [
        horizontal_level(
            symbol="TESTUSDT", timeframe="5", source=SOURCE_SWING_ZONE,
            pattern=None, side="upper", price=price,
            anchor_time_ms=i * 5 * M, confirmed_at_ms=10 * M,
        ) for i, price in enumerate((101.0, 102.0))
    ]
    state = ms.empty_state("TESTUSDT", "5")
    entries = []
    records = {}
    for i, level in enumerate(levels):
        registry.add(level)
        record = new_record(level)
        record.update(candidate=True, rejection=None,
                      lifecycle=ms.LIFECYCLE_TRACKING, status=STATUS_UNTESTED)
        record["naked_retest"]["breakout"] = {
            "direction": "UP", "campaign_direction": "SHORT",
            "open_time_ms": 30 * M, "close_time_ms": 35 * M,
        }
        records[level.level_id] = record
        entries.append({
            "entry_id": f"{level.level_id}@5@{40 * M}",
            "terms": {
                "level_id": level.level_id, "level_timeframe": "5",
                "level_source": SOURCE_SWING_ZONE, "level_pattern": None,
                "level_side": "upper", "level_breakout_direction": "UP",
                "level_breakout_close_ms": 35 * M,
                "source_timeframe": "5", "direction": "SHORT",
                "confirmation": {"close_time_ms": 40 * M},
            },
            "handoff": first_handoff if i == 0 else "PENDING",
            "candidate_id": "already-sent" if i == 0 and first_handoff == "HANDED" else None,
        })
    state.update(registry=registry.to_dict(), records=records,
                 standalone_entries=entries, pending_notifications=[
                     {"level_id":lv.level_id, "kind":"breakout"} for lv in levels
                 ])
    ms.save_state(state, root)
    assert ms._hand_off_standalone_entries("TESTUSDT", state, root, now_ms=40*M) == []
    reloaded = ms.load_state("TESTUSDT", "5", root)
    expected = ["OFF" if first_handoff == "PENDING" else "HANDED", "OFF"]
    assert [e["handoff"] for e in reloaded["standalone_entries"]] == expected
    for entry in reloaded["standalone_entries"]:
        if entry["handoff"] == "OFF":
            assert entry["block_reason"] == "mirror_multi_source_shared_r0_unproven"
    assert {e["level_id"] for e in reloaded["pending_notifications"]} == {
        lv.level_id for lv in levels
    }
    assert all(reloaded["records"][lv.level_id]["candidate"] is True for lv in levels)
    assert ms._hand_off_standalone_entries("TESTUSDT", reloaded, root, now_ms=40*M) == []
    assert [e["handoff"] for e in ms.load_state(
        "TESTUSDT", "5", root)["standalone_entries"]] == expected


def test_mirror_standalone_handoff_carries_double_reversal_only_as_context(monkeypatch, tmp_path):
    """One existing MIRROR candidate receives compatible causal evidence, never a second one."""
    from copy import deepcopy
    from types import SimpleNamespace
    import pattern_robot_integration as bridge

    monkeypatch.setattr(ms, "save_state", lambda *_args, **_kw: None)
    monkeypatch.setattr(ms, "append_event", lambda *_args, **_kw: None)
    monkeypatch.setattr(bridge, "is_robot_executable_signal", lambda *_args, **_kw: True)
    seen = []
    def handoff(snapshot, *, timeframe, enabled):
        seen.append(deepcopy(snapshot))
        assert timeframe == "1" and enabled is True
        return SimpleNamespace(candidate_id="original-mirror-host")
    monkeypatch.setattr(bridge, "prepare_robot_handoff", handoff)

    evidence = {
        "version": 1, "kind": "DOUBLE_REVERSAL_AUXILIARY",
        "source_id": "double-reversal:" + "a" * 64,
        "symbol": "TESTUSDT", "source_timeframe": "1",
        "pattern": "Double Top", "direction": "SHORT",
        "confirmed_at_ms": 420_000, "expires_at_ms": 540_000,
    }
    from mirror_levels.levels import LevelRegistry
    from mirror_levels.tracker import new_record
    level = level_at(100.0, 180_000)
    registry = LevelRegistry()
    registry.add(level)
    breakout = {"direction": "UP", "campaign_direction": "SHORT",
                "open_time_ms": 300_000, "close_time_ms": 360_000}
    def run(auxiliary, now_ms):
        terms = {
            "source_timeframe": "1", "direction": "SHORT",
            "level_id": level.level_id, "level_timeframe": "1",
            "level_source": SOURCE_SWING_ZONE, "level_pattern": None,
            "level_side": "upper", "level_breakout_direction": "UP",
            "level_breakout_close_ms": 360_000,
            "confirmation": {"close_time_ms": 420_000},
        }
        state = ms.empty_state("TESTUSDT", "1")
        state["registry"] = registry.to_dict()
        state["records"] = {level.level_id: {
            **new_record(level), "candidate": True,
            "lifecycle": ms.LIFECYCLE_TRACKING,
            "status": STATUS_UNTESTED, "rejection": None,
            "naked_retest": {"breakout": breakout},
        }}
        state["standalone_entries"] = [{
            "entry_id": f"{level.level_id}@1@420000",
            "terms": terms,
            "handoff": "PENDING", "candidate_id": None,
            "auxiliary_reversal": auxiliary,
        }]
        result = ms._hand_off_standalone_entries(
            "TESTUSDT", state, tmp_path, now_ms=now_ms,
        )
        assert result == ["original-mirror-host"]
        assert state["standalone_entries"][0]["handoff"] == "HANDED"
        assert state["standalone_entries"][0]["candidate_id"] == "original-mirror-host"
        return seen.pop()

    attached = run(evidence, 420_000)
    assert attached["pattern"] == "MIRROR"
    assert attached["auxiliary_reversal"] == evidence
    assert "candidate_id" not in attached
    assert "entry_order" not in attached
    assert "stop_loss" not in attached
    assert "take_profit" not in attached

    # Later or contradictory reversals cannot be backfilled into an earlier
    # MIRROR confirmation, although the host handoff itself remains unchanged.
    future = run(dict(evidence, confirmed_at_ms=480_000), 480_000)
    assert "auxiliary_reversal" not in future
    opposite = run(dict(evidence, direction="LONG", pattern="Double Bottom"), 420_000)
    assert "auxiliary_reversal" not in opposite
    expired = run(evidence, 540_000)
    assert "auxiliary_reversal" not in expired


def test_forbidden_persisted_mirror_level_is_revoked_without_paper_or_telegram(root, fixed_levels, monkeypatch):
    """Old candidate=True, pending breakout and standalone entry cannot bypass policy."""
    from mirror_levels.levels import LevelRegistry
    from mirror_levels.tracker import new_record
    import mirror_retest_robot as robot
    import pattern_robot_integration as handoff

    forbidden = level_at(101.0, 5 * M, source="pattern_boundary", pattern="IKIGAI_BOX")
    registry = LevelRegistry()
    registry.add(forbidden)
    state = ms.empty_state("TESTUSDT", "1")
    state["registry"] = registry.to_dict()
    state["records"] = {forbidden.level_id: {
        **new_record(forbidden), "lifecycle": ms.LIFECYCLE_TRACKING,
        "status": STATUS_UNTESTED, "candidate": True, "rejection": None,
        "last_event_ms": 5 * M,
        "naked_retest": {"breakout": {
            "direction": "UP", "campaign_direction": "SHORT",
            "open_time_ms": 10 * M, "close_time_ms": 11 * M,
        }, "retest": None},
    }}
    state["pending_notifications"] = [{"level_id": forbidden.level_id, "kind": "breakout", "chart": {}}]
    state["standalone_entries"] = [{
        "entry_id": f"{forbidden.level_id}@1@{12 * M}",
        "terms": {"level_id": forbidden.level_id, "source_timeframe": "1"},
        "handoff": "PENDING", "candidate_id": None,
    }]
    ms.save_state(state, root)
    assert robot.scanner_level_sources("TESTUSDT", root=root) == []
    monkeypatch.setattr(handoff, "prepare_robot_handoff",
                        lambda *a, **kw: pytest.fail("forbidden MIRROR admission"))
    fixed_levels["levels"] = [forbidden]
    summary = observe(frame(flat_bars(16)), root)
    after = ms.load_state("TESTUSDT", "1", root)
    old = after["records"][forbidden.level_id]
    assert summary["new_candidates"] == 0
    assert old["candidate"] is False and old["robot"] is None
    assert old["lifecycle"] == ms.LIFECYCLE_REJECTED
    assert old["rejection"] == "mirror_source_policy_revoked"
    assert after["pending_notifications"] == []
    assert after["standalone_entries"][0]["handoff"] == "OFF"
    assert forbidden.level_id in ms.LevelRegistry.from_dict(after["registry"]).levels


@pytest.mark.parametrize("source_tf", ["1", "5"])
@pytest.mark.parametrize("case", ["stop", "target", "live", "gap", "future", "open", "other_tf"])
def test_standalone_handoff_skips_only_proven_completed_entry(
        root, monkeypatch, source_tf, case):
    from types import SimpleNamespace
    from mirror_levels.levels import LevelRegistry
    from mirror_levels.tracker import new_record
    import pattern_robot_integration as bridge

    level = horizontal_level(
        symbol="TESTUSDT", timeframe="5", source=SOURCE_SWING_ZONE,
        pattern=None, side="upper", price=100.0,
        anchor_time_ms=5*M, confirmed_at_ms=10*M,
    )
    registry = LevelRegistry()
    registry.add(level)
    record = new_record(level)
    record.update(candidate=True, rejection=None, lifecycle=ms.LIFECYCLE_TRACKING,
                  status=STATUS_UNTESTED)
    record["naked_retest"]["breakout"] = {
        "direction": "UP", "campaign_direction": "SHORT",
        "open_time_ms": 30*M, "close_time_ms": 35*M,
    }
    step = int(source_tf)*M
    first = 40*M
    terms = {
        "level_id": level.level_id, "level_timeframe": "5",
        "level_source": SOURCE_SWING_ZONE, "level_pattern": None,
        "level_side": "upper", "level_breakout_direction": "UP",
        "level_breakout_close_ms": 35*M, "source_timeframe": source_tf,
        "direction": "SHORT", "breakout_time_ms": first-step,
        "reference": "110", "target": "100", "stop": "113",
        "structural_stop": "113", "stop_kind": "formation",
        "potential_percent": "9", "reward_risk": "3",
        "confirmation": {"close_time_ms": first},
    }
    state = ms.empty_state("TESTUSDT", "5")
    entry = {
        "entry_id": f"{level.level_id}@{source_tf}@{first}", "terms": terms,
        "handoff": "PENDING", "candidate_id": None,
    }
    state.update(registry=registry.to_dict(), records={level.level_id: record},
                 standalone_entries=[entry],
                 pending_notifications=[{"level_id": level.level_id, "kind": "breakout"}])
    monkeypatch.setattr(bridge, "is_robot_executable_signal", lambda *a, **kw: True)
    calls = []
    def handoff(snapshot, **kwargs):
        calls.append(snapshot)
        return SimpleNamespace(candidate_id="existing-bridge")
    monkeypatch.setattr(bridge, "prepare_robot_handoff", handoff)
    row = {
        "closed": case != "open", "open_time_ms": first,
        "close_time_ms": first+step, "high": 113 if case != "live" else 112,
        "low": 100 if case == "target" else 109,
    }
    if case == "target":
        row["high"] = 112
    if case in ("gap", "future"):
        row["open_time_ms"] += step
        row["close_time_ms"] += step
    frames = {("5" if source_tf == "1" else "1") if case == "other_tf" else source_tf: [row]}
    now = first + (step if case == "future" else 2*step)
    result = ms._hand_off_standalone_entries(
        "TESTUSDT", state, root, now_ms=now, source_frames=frames,
    )
    completed = case in ("stop", "target")
    assert result == ([] if completed else ["existing-bridge"])
    assert len(calls) == (0 if completed else 1)
    reloaded = ms.load_state("TESTUSDT", "5", root)
    saved = reloaded["standalone_entries"][0]
    assert saved["handoff"] == ("OFF" if completed else "HANDED")
    assert saved["terms"] == terms
    assert reloaded["pending_notifications"] == state["pending_notifications"]
    if completed:
        assert saved["block_reason"] == "mirror_entry_completed_before_handoff"
        assert saved["candidate_id"] is None
        assert ms._hand_off_standalone_entries(
            "TESTUSDT", reloaded, root, now_ms=now, source_frames=frames,
        ) == []
        assert not calls


@pytest.mark.parametrize("value, expected", [(None, False), ("0", False), ("1", True), ("", False), ("invalid", False)])
def test_mirror_level_observation_requires_explicit_opt_in(monkeypatch, value, expected):
    monkeypatch.delenv(ms.ENV_FLAG, raising=False)
    env = {}
    if value is not None:
        monkeypatch.setenv(ms.ENV_FLAG, value)
        env[ms.ENV_FLAG] = value
    assert ms.mirror_observation_enabled(env) is expected
    assert ms.mirror_observation_enabled() is expected


@pytest.mark.parametrize("value", [None, "0", "", "invalid"])
@pytest.mark.parametrize("test_mode", [False, True])
def test_mirror_level_observation_off_blocks_pending_delivery(root, fixed_levels, monkeypatch, value, test_mode):
    fixed_levels["levels"] = [level_at(101.0, 5 * M)]
    observe(frame(breakout_bars()), root)
    assert ms.load_state("TESTUSDT", "1", root)["pending_notifications"]
    path = ms.state_path("TESTUSDT", "1", root)
    before = path.read_bytes()
    monkeypatch.delenv(ms.ENV_FLAG, raising=False)
    if value is not None:
        monkeypatch.setenv(ms.ENV_FLAG, value)
    def forbidden(*args, **kwargs):
        pytest.fail("OFF must stop delivery before reading the queue")
    monkeypatch.setattr(ms, "load_state", forbidden)
    assert ms.send_mirror_notifications("TESTUSDT", "1", root=root, test_mode=test_mode) == 0
    assert path.read_bytes() == before
