"""MIRROR observation charts must show source geometry without future candles."""

from types import SimpleNamespace

import pytest

import tests.test_telegram_delivery  # tracked-only offline config/API stubs

from mirror_scanner import (
    _frozen_event_chart, frozen_mirror_card_caption, mirror_source_token,
    mirror_subtype, mirror_caption,
)


class Level:
    def __init__(self, level_id, origin, side="upper", decision=None):
        self.level_id = level_id
        self.provenance = {"parent_formation_id": origin, "decision_index": decision}
        self.side = side
        self.source = "PATTERN_BOUNDARY"
        self.pattern = "Rising Wedge"
        self.confirmed_at_ms = 600_000

    def to_dict(self):
        return {
            "level_id": self.level_id,
            "side": self.side,
            "boundary": {
                "anchor_time_ms": 0,
                "anchor_price": 1.0 if self.side == "upper" else 0.9,
                "slope_per_ms": 0,
            },
        }




def test_mirror_subtype_uses_canonical_detector_source_not_horizontal_appearance():
    from mirror_levels.levels import SOURCE_PATTERN_BOUNDARY, SOURCE_SWING_ZONE

    assert mirror_subtype(SOURCE_PATTERN_BOUNDARY, "Rising Wedge", "breakout") == (
        "Граница паттерна · Rising Wedge"
    )
    assert mirror_subtype(SOURCE_PATTERN_BOUNDARY, "IKIGAI_BOX", "breakout") == (
        "Граница паттерна · IKIGAI_BOX"
    )
    assert mirror_subtype(SOURCE_SWING_ZONE, None, "breakout") == (
        "Горизонтальный зеркальный уровень\nСмена роли не подтверждена"
    )
    assert mirror_subtype(SOURCE_SWING_ZONE, None, "first_retest") == (
        "Горизонтальный зеркальный уровень\nСмена роли не подтверждена"
    )
    assert mirror_subtype(
        SOURCE_SWING_ZONE, None, "first_retest", retest_confirmed=True
    ) == "Горизонтальный зеркальный уровень\nСмена роли подтверждена"
    assert mirror_subtype(None, None, "breakout") == "Источник не подтверждён"


def test_mirror_card_shows_source_not_merged_alias_or_visual_line():
    row = {
        "symbol": "TESTUSDT", "timeframe": "5",
        "level": {"source": "pattern_boundary", "pattern": "Triangle Compression",
                  "anchors": [[0, 1]], "boundary": {"slope_per_ms": 0, "anchor_price": 1}},
        "level_label": "swing upper",
        "sources_text": "swing", "first_retest_text": "—", "imbalance_text": "—",
    }
    card = mirror_caption(row, "breakout")
    assert "Граница паттерна · Triangle Compression" in card
    assert "Горизонтальный зеркальный уровень" not in card


def test_frozen_mirror_card_uses_same_original_provenance_as_chart():
    event = {
        "symbol": "TESTUSDT", "timeframe": "5", "level_id": "level-A",
        "event_kind": "breakout", "event_open_time_ms": 300_000,
        "source": "pattern_boundary", "pattern": "Rising Wedge",
        "candles": [{"open_time_ms": 300_000, "open": 1, "high": 2,
                     "low": 0.9, "close": 1.5}],
        "levels": [{"level_id": "level-A", "selected": True,
                    "source": "pattern_boundary", "pattern": "Rising Wedge"}],
    }
    item = {"level_id": "level-A", "kind": "breakout"}
    caption = frozen_mirror_card_caption("TESTUSDT", "5", item, event)
    assert caption == "🪞 TESTUSDT · 5m\nГраница паттерна · Rising Wedge"
    # Projected level metadata may have changed while Telegram was offline.
    # The event's caption must agree with its own original chart, not today's
    # value for the same symbol/level.
    for key, value in (
        ("symbol", "OTHERUSDT"), ("timeframe", "1"),
        ("level_id", "other-level"), ("event_kind", "first_retest"),
        ("event_open_time_ms", 999_999),
        ("source", "swing_zone"), ("pattern", "Triangle Compression"),
        ("levels", [{"level_id": "level-B", "selected": True,
                     "source": "pattern_boundary", "pattern": "Rising Wedge"}]),
    ):
        with pytest.raises(ValueError, match="MIRROR frozen"):
            frozen_mirror_card_caption("TESTUSDT", "5", item, {**event, key: value})


def test_snapshot_contains_only_exact_source_boundaries():
    registry = SimpleNamespace(levels={
        "selected": Level("selected", "formation-1"),
        "other-side": Level("other-side", "formation-1", "lower"),
        "unrelated": Level("unrelated", "formation-2"),
    })
    rows = [
        {"open_time_ms": i * 300_000, "close_time_ms": (i + 1) * 300_000,
         "open": 0.95, "high": 1.02,
         "low": 0.88, "close": 0.97}
        for i in range(125)
    ]
    record = {
        "sources": [{"parent_formation_id": "formation-1"}],
        "naked_retest": {"breakout": {"open_time_ms": 124 * 300_000}},
    }
    snapshot = _frozen_event_chart("TESTUSDT", "5", rows, registry, "selected", record, "breakout")
    assert len(snapshot["candles"]) == 120
    assert snapshot["candles"][0]["open_time_ms"] == 5 * 300_000
    assert {level["level_id"] for level in snapshot["levels"]} == {"selected", "other-side"}
    assert sum(bool(level["selected"]) for level in snapshot["levels"]) == 1
    assert snapshot["event_open_time_ms"] == 124 * 300_000
    assert mirror_source_token("TESTUSDT", "5", "selected", "breakout", 1000) != mirror_source_token(
        "TESTUSDT", "5", "unrelated", "breakout", 1000)
    assert mirror_source_token("TESTUSDT", "5", "selected", "breakout", 1000) != mirror_source_token(
        "TESTUSDT", "5", "selected", "first_retest", 2000)


def test_boundary_pair_without_formation_id_requires_same_engine_decision():
    registry = SimpleNamespace(levels={
        "selected": Level("selected", None, decision=12),
        "paired": Level("paired", None, side="lower", decision=12),
        "other-decision": Level("other-decision", None, decision=11),
    })
    rows = [{"open_time_ms": i * 300_000, "close_time_ms": (i + 1) * 300_000,
             "open": 0.95, "high": 1.02, "low": 0.88, "close": 0.97} for i in range(4)]
    snapshot = _frozen_event_chart(
        "TESTUSDT", "5", rows, registry, "selected",
        {"sources": [{"parent_formation_id": None}],
         "naked_retest": {"breakout": {"open_time_ms": 3 * 300_000}}},
        "breakout",
    )
    assert {item["level_id"] for item in snapshot["levels"]} == {"selected", "paired"}


def test_delayed_event_does_not_include_future_candles_or_levels():
    selected = Level("selected", "formation-1")
    late = Level("late", "formation-1", side="lower")
    late.confirmed_at_ms = 10 * 300_000
    registry = SimpleNamespace(levels={"selected": selected, "late": late})
    rows = [{"open_time_ms": i * 300_000, "close_time_ms": (i + 1) * 300_000,
             "open": 0.95, "high": 1.02, "low": 0.88, "close": 0.97}
            for i in range(20)]
    event_index = 3
    snapshot = _frozen_event_chart(
        "TESTUSDT", "5", rows, registry, "selected",
        {"sources": [{"parent_formation_id": "formation-1"}],
         "naked_retest": {"breakout": {"open_time_ms": event_index * 300_000}}},
        "breakout",
    )
    assert len(snapshot["candles"]) == 4
    assert snapshot["candles"][-1]["open_time_ms"] == event_index * 300_000
    assert [level["level_id"] for level in snapshot["levels"]] == ["selected"]


def test_initial_mirror_card_is_concise_and_provenance_driven():
    from mirror_scanner import mirror_caption
    assert mirror_caption({
        "symbol": "TESTUSDT", "timeframe": "5",
        "level": {"source": "pattern_boundary", "pattern": "Rising Wedge"},
        "status": "UNTESTED", "breakout": {"direction": "UP"},
    }, "breakout") == "🪞 TESTUSDT · 5m\nГраница паттерна · Rising Wedge"
    assert mirror_caption({
        "symbol": "TESTUSDT", "timeframe": "5",
        "level": {"source": "swing_zone", "pattern": None},
        "status": "UNTESTED",
    }, "breakout") == (
        "🪞 TESTUSDT · 5m\n"
        "Горизонтальный зеркальный уровень\nСмена роли не подтверждена"
    )


def test_old_pending_retest_is_retired_without_telegram_send(tmp_path, monkeypatch):
    import mirror_scanner as scanner
    monkeypatch.setenv(scanner.ENV_FLAG, "1")
    state = scanner.empty_state("TESTUSDT", "5")
    state["pending_notifications"] = [{"level_id": "old", "kind": "first_retest"}]
    monkeypatch.setattr(scanner, "load_state", lambda *a, **kw: state)
    saved = []
    monkeypatch.setattr(scanner, "save_state", lambda value, root: saved.append(
        list(value["pending_notifications"])
    ))
    monkeypatch.setattr(scanner, "project_state", lambda value: [])
    monkeypatch.setattr(scanner, "append_event", lambda *a, **kw: None)
    assert scanner.send_mirror_notifications("TESTUSDT", "5", test_mode=True, root=tmp_path) == 0
    assert saved == [[]]
    assert state["pending_notifications"] == []


def test_frozen_chart_renders_without_market_data(tmp_path):
    pytest.importorskip("matplotlib")
    from mirror_event_chart import render_mirror_chart

    target = tmp_path / "mirror.png"
    render_mirror_chart({
        "symbol": "TESTUSDT",
        "timeframe": "5",
        "candles": [
            {"open_time_ms": i * 300_000, "close_time_ms": (i + 1) * 300_000,
         "open": 0.95, "high": 1.02,
             "low": 0.88, "close": 0.97}
            for i in range(8)
        ],
        "levels": [Level("ray", None).to_dict() | {"selected": True}],
        "event_open_time_ms": 6 * 300_000,
    }, target)
    assert target.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


def test_chart_refuses_missing_evidence(tmp_path):
    pytest.importorskip("matplotlib")
    from mirror_event_chart import render_mirror_chart
    with pytest.raises(ValueError, match="missing MIRROR event candles"):
        render_mirror_chart({"levels": [{"boundary": {}}]}, tmp_path / "bad.png")



def _old_mirror_source_chart():
    history = [
        {"open_time_ms": i * 300_000, "open": 1.0, "high": 1.2,
         "low": 0.9, "close": 1.1}
        for i in range(140)
    ]
    return {
        "symbol": "TESTUSDT", "timeframe": "5", "source": "swing_zone",
        "event_kind": "breakout", "event_open_time_ms": history[-1]["open_time_ms"],
        "candles": history[-120:],
        "geometry_candles": history,
        "levels": [{
            "level_id": "source-140-bars-ago", "selected": True,
            "anchors": [[history[0]["open_time_ms"], 1.0]],
            "boundary": {"anchor_time_ms": history[0]["open_time_ms"],
                         "anchor_price": 1.0, "slope_per_ms": 0.0},
        }],
    }


def test_mirror_telegram_chart_frames_original_frozen_anchor_and_right_margin(tmp_path, monkeypatch):
    pytest.importorskip("matplotlib")
    from matplotlib.figure import Figure
    from mirror_event_chart import render_mirror_chart

    snapshot = _old_mirror_source_chart()
    observed = {}
    original_save = Figure.savefig

    def inspect_save(fig, *args, **kwargs):
        axis = fig.axes[0]
        left, right = axis.get_xlim()
        observed["candles"] = len(axis.patches)
        observed["last_fraction"] = (len(snapshot["geometry_candles"]) - 1 - left) / (right - left)
        observed["height"] = fig.get_size_inches()[1]
        return original_save(fig, *args, **kwargs)

    monkeypatch.setattr(Figure, "savefig", inspect_save)
    path = tmp_path / "historic-mirror.png"
    render_mirror_chart(snapshot, path)
    assert path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    # Old 120-candle-only plot discarded the actual pivot. The recovered
    # original bar must be plotted, not replaced with a synthetic anchor.
    assert observed["candles"] == 140
    assert observed["last_fraction"] == pytest.approx(0.75)
    assert observed["height"] >= 7.0


def test_mirror_png_discloses_absent_source_and_labels_exact_present_anchor(tmp_path, monkeypatch):
    pytest.importorskip("matplotlib")
    from matplotlib.figure import Figure
    from mirror_event_chart import render_mirror_chart

    observed = []
    original_save = Figure.savefig

    def inspect_save(fig, *args, **kwargs):
        axis = fig.axes[0]
        observed.append([label.get_text() for label in axis.texts])
        return original_save(fig, *args, **kwargs)

    monkeypatch.setattr(Figure, "savefig", inspect_save)
    snapshot = _old_mirror_source_chart()
    render_mirror_chart(snapshot, tmp_path / "complete.png")
    assert any("Исходная опора:" in label and "UTC" in label
               for label in observed[-1])
    assert not any("недостаточно доказательств" in label for label in observed[-1])

    # Source time is absent from the immutable retained history; no live
    # candle lookup, synthetic replacement or misleading left-edge anchor.
    snapshot = {**snapshot, "geometry_candles": snapshot["geometry_candles"][-125:]}
    render_mirror_chart(snapshot, tmp_path / "truncated.png")
    assert any("Исходный экстремум вне сохранённого окна" in label
               for label in observed[-1])
    assert not any("Исходная опора:" in label for label in observed[-1])


def test_long_frozen_history_has_readable_recent_pane(tmp_path, monkeypatch):
    pytest.importorskip("matplotlib")
    from matplotlib.figure import Figure
    from mirror_event_chart import render_mirror_chart

    snapshot = _old_mirror_source_chart()
    history = [
        {"open_time_ms": i * 300_000, "open": 1.0, "high": 1.2,
         "low": 0.9, "close": 1.1}
        for i in range(600)
    ]
    snapshot["geometry_candles"] = history
    snapshot["candles"] = history[-120:]
    snapshot["event_open_time_ms"] = history[-1]["open_time_ms"]
    captured = {}
    original_save = Figure.savefig

    def inspect_save(fig, *args, **kwargs):
        captured["axes"] = len(fig.axes)
        captured["overview_bars"] = len(fig.axes[0].patches)
        captured["origin_bars"] = len(fig.axes[1].patches)
        captured["origin_detail"] = [t.get_text() for t in fig.axes[1].texts]
        captured["origin_title"] = fig.axes[1].get_title()
        captured["recent_bars"] = len(fig.axes[2].patches)
        captured["recent_title"] = fig.axes[2].get_title()
        captured["origin_labels"] = [t.get_text() for t in fig.axes[0].texts]
        return original_save(fig, *args, **kwargs)

    monkeypatch.setattr(Figure, "savefig", inspect_save)
    target = tmp_path / "long-source.png"
    render_mirror_chart(snapshot, target)
    assert target.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert captured["axes"] == 3
    assert captured["overview_bars"] == 600
    assert captured["origin_bars"] == 120
    assert captured["recent_bars"] == 120
    assert "исходные опоры" in captured["origin_title"]
    assert "120" in captured["recent_title"]
    assert any("Исходная опора:" in label for label in captured["origin_labels"])
    assert any("UTC" in label for label in captured["origin_detail"])


@pytest.mark.parametrize("pattern,selected_side,selected_slope", [
    ("Falling Wedge", "upper", -1e-10),
    ("Rising Wedge", "lower", 0.0),
])
def test_frozen_mirror_named_pattern_requires_both_exact_sides(
    pattern, selected_side, selected_slope, tmp_path, monkeypatch
):
    pytest.importorskip("matplotlib")
    from matplotlib.figure import Figure
    from mirror_event_chart import render_mirror_chart

    snapshot = _old_mirror_source_chart()
    snapshot["source"] = "pattern_boundary"
    snapshot["pattern"] = pattern
    other_side = "lower" if selected_side == "upper" else "upper"
    first_t = snapshot["geometry_candles"][0]["open_time_ms"]

    def frozen_level(side, selected, slope):
        price = 1.15 if side == "upper" else 0.95
        return {
            "level_id": side, "side": side, "selected": selected,
            "source": "pattern_boundary", "pattern": pattern,
            "anchors": [[first_t, price]],
            "boundary": {
                "anchor_time_ms": first_t,
                "anchor_price": price,
                "slope_per_ms": slope,
            },
        }

    selected = frozen_level(selected_side, True, selected_slope)
    other = frozen_level(other_side, False, 0.0)
    observed = []
    original_save = Figure.savefig

    def inspect_save(fig, *args, **kwargs):
        axis = fig.axes[0]
        observed.append({
            "warnings": [t.get_text() for t in axis.texts],
            "boundary_lines": [(line.get_label(), list(line.get_ydata()))
                               for line in axis.lines if line.get_label() != "Пробой"],
            "event_mark": any(line.get_label() == "Пробой" for line in axis.lines),
        })
        return original_save(fig, *args, **kwargs)

    monkeypatch.setattr(Figure, "savefig", inspect_save)
    snapshot["levels"] = [selected]
    render_mirror_chart(snapshot, tmp_path / "single.png")
    assert any("Контур паттерна неполон" in label for label in observed[-1]["warnings"])
    assert observed[-1]["event_mark"]
    # Do not backfill a synthetic counterpart from candles or a different source.
    assert len(observed[-1]["boundary_lines"]) == 1

    snapshot["levels"] = [selected, other]
    render_mirror_chart(snapshot, tmp_path / "paired.png")
    assert not any("Контур паттерна неполон" in label for label in observed[-1]["warnings"])
    assert len(observed[-1]["boundary_lines"]) == 2
    first_line = observed[-1]["boundary_lines"][0][1]
    assert first_line[0] == pytest.approx(selected["boundary"]["anchor_price"])
    assert first_line[-1] == pytest.approx(
        selected["boundary"]["anchor_price"] + selected_slope *
        (snapshot["geometry_candles"][-1]["open_time_ms"] - first_t)
    )
    assert snapshot["levels"] == [selected, other]


def test_older_paired_boundary_origin_controls_frozen_lookback(tmp_path, monkeypatch):
    pytest.importorskip("matplotlib")
    from matplotlib.figure import Figure
    from mirror_event_chart import _visible_event_candles, render_mirror_chart

    history = [
        {"open_time_ms": i * 300_000, "open": 1.0, "high": 1.2,
         "low": 0.9, "close": 1.1}
        for i in range(300)
    ]
    def level(side, index, price, selected):
        t = history[index]["open_time_ms"]
        return {"level_id": side, "source": "pattern_boundary",
                "pattern": "Falling Wedge", "side": side,
                "selected": selected, "anchors": [[t, price]],
                "boundary": {"anchor_time_ms": t, "anchor_price": price,
                             "slope_per_ms": 0.0}}

    snapshot = {
        "symbol": "TESTUSDT", "timeframe": "5",
        "source": "pattern_boundary", "pattern": "Falling Wedge",
        "candles": history[-120:], "geometry_candles": history,
        "event_open_time_ms": history[-1]["open_time_ms"],
        "levels": [level("upper", 220, 1.15, True),
                   level("lower", 0, 0.95, False)],
    }
    # The selected ray starts within the last 120 bars, but its paired
    # frozen origin is older and must remain visible in the overview.
    assert _visible_event_candles(snapshot) is history
    captures = []
    original_save = Figure.savefig
    def inspect_save(fig, *args, **kwargs):
        ax = fig.axes[0]
        captures.append((len(ax.patches), [t.get_text() for t in ax.texts],
                         [t.get_text() for t in fig.axes[1].texts]
                         if len(fig.axes) > 1 else []))
        return original_save(fig, *args, **kwargs)
    monkeypatch.setattr(Figure, "savefig", inspect_save)

    render_mirror_chart(snapshot, tmp_path / "paired-full.png")
    assert captures[-1][0] == 300
    assert any("lower:" in label and "UTC" in label for label in captures[-1][2])
    assert not any("Контур паттерна неполон" in s for s in captures[-1][1])

    # The exact old pivot was not retained. Both lines may still be
    # projected, but the PNG must not certify their full source contour.
    truncated = {**snapshot, "geometry_candles": history[-150:]}
    assert _visible_event_candles(truncated) is truncated["geometry_candles"]
    render_mirror_chart(truncated, tmp_path / "paired-truncated.png")
    assert captures[-1][0] == 150
    assert any("Контур паттерна неполон" in s for s in captures[-1][1])
    assert any("недостаточно доказательств" in s for s in captures[-1][1])


def test_mirror_old_source_never_accepts_conflicting_or_invented_bars():
    from mirror_event_chart import _visible_event_candles

    snapshot = _old_mirror_source_chart()
    assert _visible_event_candles(snapshot) is snapshot["geometry_candles"]
    altered = [dict(bar) for bar in snapshot["geometry_candles"]]
    altered[-1]["close"] = 1.15
    with pytest.raises(ValueError, match="context disagrees"):
        _visible_event_candles({**snapshot, "geometry_candles": altered})
    # If the original source is unavailable, retain all verified immutable
    # candles, never invent the missing pivot or silently drop saved context.
    truncated = snapshot["geometry_candles"][-125:]
    assert _visible_event_candles({**snapshot, "geometry_candles": truncated}) is truncated


@pytest.mark.parametrize("missing_side", ["upper", "lower"])
def test_missing_second_anchor_marks_mirror_contour_incomplete(tmp_path, monkeypatch, missing_side):
    pytest.importorskip("matplotlib")
    from matplotlib.figure import Figure
    from mirror_event_chart import render_mirror_chart

    snapshot = _old_mirror_source_chart()
    history = snapshot["geometry_candles"]
    snapshot.update(source="pattern_boundary", pattern="Triangle Compression")

    def level(side, second_index, price, slope):
        t1, t2 = history[0]["open_time_ms"], history[second_index]["open_time_ms"]
        return {"level_id": side, "side": side, "selected": side == "upper",
                "source": "pattern_boundary", "pattern": snapshot["pattern"],
                "anchors": [[t1, price], [t2, price + slope * (t2 - t1)]],
                "boundary": {"anchor_time_ms": t1, "anchor_price": price,
                             "slope_per_ms": slope}}

    snapshot["levels"] = [level("upper", 20, 1.15, -1e-10),
                          level("lower", 30, 0.95, 1e-10)]
    captures = []
    original_save = Figure.savefig

    def inspect_save(fig, *args, **kwargs):
        captures.append([t.get_text() for t in fig.axes[0].texts])
        return original_save(fig, *args, **kwargs)

    monkeypatch.setattr(Figure, "savefig", inspect_save)
    render_mirror_chart(snapshot, tmp_path / "complete-two-anchor.png")
    assert not any("Контур паттерна неполон" in s for s in captures[-1])

    # A hole in the frozen window removes only the second contact of one
    # boundary. Both first contacts and the event remain exact and visible.
    missing = 20 if missing_side == "upper" else 30
    retained = [bar for i, bar in enumerate(history) if i != missing]
    snapshot.update(geometry_candles=retained, candles=retained[-120:])
    render_mirror_chart(snapshot, tmp_path / "missing-second-anchor.png")
    assert any("Контур паттерна неполон" in s for s in captures[-1])
    assert any("недостаточно доказательств" in s for s in captures[-1])
    assert any("Исходная опора:" in s for s in captures[-1])


@pytest.mark.parametrize("missing_event", [False, True])
def test_frozen_mirror_event_marker_never_moves_to_later_candle(tmp_path, monkeypatch, missing_event):
    pytest.importorskip("matplotlib")
    from matplotlib.figure import Figure
    from mirror_event_chart import render_mirror_chart

    snapshot = _old_mirror_source_chart()
    history = [
        {"open_time_ms": i * 300_000, "open": 1.0, "high": 1.2,
         "low": 0.9, "close": 1.1}
        for i in range(260)
    ]
    event_index = 258
    snapshot["event_open_time_ms"] = history[event_index]["open_time_ms"]
    # Deliberately malformed retained snapshot: a later bar must never
    # stand in for an absent exact event candle in either panel.
    if missing_event:
        history.pop(event_index)
    snapshot.update(geometry_candles=history, candles=history[-120:])
    observed = {}
    original_save = Figure.savefig

    def inspect_save(fig, *args, **kwargs):
        for name, axis in (("overview", fig.axes[0]), ("detail", fig.axes[2])):
            observed[name] = [list(line.get_xdata()) for line in axis.lines
                              if line.get_linestyle() == ":"]
        observed["warnings"] = [label.get_text() for label in fig.axes[0].texts]
        return original_save(fig, *args, **kwargs)

    monkeypatch.setattr(Figure, "savefig", inspect_save)
    render_mirror_chart(snapshot, tmp_path / "exact-event.png")
    if missing_event:
        assert observed["overview"] == observed["detail"] == []
        assert any("Свеча события отсутствует" in label for label in observed["warnings"])
    else:
        assert observed["overview"] == [[event_index, event_index]]
        detail_index = event_index - (len(history) - 120)
        assert observed["detail"] == [[detail_index, detail_index]]
        assert not any("Свеча события отсутствует" in label for label in observed["warnings"])


def test_all_frozen_mirror_contacts_are_marked_in_each_visible_panel(tmp_path, monkeypatch):
    pytest.importorskip("matplotlib")
    from matplotlib.collections import PathCollection
    from matplotlib.figure import Figure
    from mirror_event_chart import render_mirror_chart

    snapshot = _old_mirror_source_chart()
    history = [
        {"open_time_ms": i * 300_000, "open": 1.0, "high": 1.2,
         "low": 0.9, "close": 1.1}
        for i in range(300)
    ]
    def level(side, first, second, price, other_price, selected):
        return {
            "level_id": side, "side": side, "selected": selected,
            "source": "pattern_boundary", "pattern": "Triangle Compression",
            "anchors": [[history[first]["open_time_ms"], price],
                        [history[second]["open_time_ms"], other_price]],
            "boundary": {"anchor_time_ms": history[first]["open_time_ms"],
                         "anchor_price": price, "slope_per_ms": 0.0},
        }
    snapshot.update(source="pattern_boundary", pattern="Triangle Compression",
                    geometry_candles=history, candles=history[-120:],
                    event_open_time_ms=history[-1]["open_time_ms"],
                    levels=[level("upper", 0, 220, 1.15, 1.12, True),
                            level("lower", 35, 250, 0.95, 0.97, False)])
    points = []
    original_save = Figure.savefig

    def inspect_save(fig, *args, **kwargs):
        for axis in fig.axes:
            points.append({tuple(map(float, offset))
                           for collection in axis.collections
                           if isinstance(collection, PathCollection)
                           for offset in collection.get_offsets()})
        return original_save(fig, *args, **kwargs)

    monkeypatch.setattr(Figure, "savefig", inspect_save)
    render_mirror_chart(snapshot, tmp_path / "all-contacts.png")
    assert {(0, 1.15), (35, 0.95), (220, 1.12), (250, 0.97)} <= points[0]
    assert points[1] == {(0, 1.15), (35, 0.95)}
    assert {(40, 1.12), (70, 0.97)} <= points[2]
    # Fitted line projection is not a substitute for the saved contact price.
    assert (220, 1.15) not in points[0]
    assert (250, 0.95) not in points[0]


@pytest.mark.parametrize("timeframe", ["1", "5"])
def test_mirror_chart_discloses_gap_between_exact_source_and_event(tmp_path, monkeypatch, timeframe):
    pytest.importorskip("matplotlib")
    from matplotlib.figure import Figure
    from mirror_event_chart import render_mirror_chart

    snapshot = _old_mirror_source_chart()
    step = int(timeframe) * 60_000
    history = [
        {"open_time_ms": i * step, "open": 1.0, "high": 1.2,
         "low": 0.9, "close": 1.1}
        for i in range(40)
    ]
    snapshot.update(timeframe=timeframe, event_open_time_ms=history[-1]["open_time_ms"])
    snapshot["levels"][0]["anchors"] = [[history[5]["open_time_ms"], 1.0]]
    snapshot["levels"][0]["boundary"]["anchor_time_ms"] = history[5]["open_time_ms"]
    warnings = []
    original_save = Figure.savefig

    def inspect_save(fig, *args, **kwargs):
        warnings.append([label.get_text() for label in fig.axes[0].texts])
        return original_save(fig, *args, **kwargs)

    monkeypatch.setattr(Figure, "savefig", inspect_save)
    for removed in (None, 2, 20):
        retained = [bar for i, bar in enumerate(history) if i != removed]
        snapshot.update(geometry_candles=retained, candles=retained)
        render_mirror_chart(snapshot, tmp_path / f"gap-{removed}.png")
        assert any("Разрыв истории свечей" in s for s in warnings[-1]) == (removed == 20)
        # Both the exact source and event survive; only the interior gap
        # prevents continuous prior-wick inspection.
        assert any("Исходная опора:" in s for s in warnings[-1])
        assert not any("Свеча события отсутствует" in s for s in warnings[-1])


@pytest.mark.parametrize("timeframe", ["1", "5"])
@pytest.mark.parametrize("pattern", ["Rising Wedge", "Falling Wedge", "Triangle Compression"])
def test_engine_source_geometry_is_not_stretched_across_missing_candles(timeframe, pattern):
    from mirror_levels.levels import levels_from_geometry

    step = int(timeframe) * 60_000
    times = [i * step for i in range(15)]
    geometry = {
        "upper_line": {"slope": -0.02, "intercept": 10.0,
                       "anchor_index": 3, "second_index": 7},
        "lower_line": {"slope": 0.01, "intercept": 8.0,
                       "anchor_index": 5, "second_index": 9},
        "end_index": 10,
    }

    def convert(stamps):
        return levels_from_geometry(symbol="TESTUSDT", timeframe=timeframe,
                                    pattern=pattern, geometry=geometry,
                                    candle_times_ms=stamps, decision_index=12)

    # A gap before both source anchors or after the decision cannot alter
    # the source-to-decision affine mapping. A later candle is not evidence.
    outside = [stamp + (step if i >= 2 else 0) + (step if i >= 13 else 0)
               for i, stamp in enumerate(times)]
    for stamps in (times, outside):
        upper, lower = convert(stamps)
        for level, side in ((upper, "upper"), (lower, "lower")):
            line = geometry[f"{side}_line"]
            for i in range(line["anchor_index"], 13):
                assert level.price_at(stamps[i]) == pytest.approx(
                    line["slope"] * i + line["intercept"])
            assert level.confirmed_at_ms == stamps[12] + step

    # Before the second anchor, after both second anchors, and at the
    # decision: no partial counterpart or distorted trading source survives.
    for gap_index in (4, 8, 11, 12):
        damaged = [stamp + (step if i >= gap_index else 0)
                   for i, stamp in enumerate(times)]
        assert convert(damaged) == ()
    duplicate = times.copy()
    duplicate[6] = duplicate[5]
    assert convert(duplicate) == ()


@pytest.mark.parametrize("timeframe", ["1", "5"])
def test_mirror_engine_confirmation_uses_exact_scanner_decision(timeframe, monkeypatch):
    import pandas as pd
    import mirror_scanner as ms
    from mirror_levels.levels import SOURCE_SWING_ZONE, horizontal_level
    from mirror_levels.tracker import STATUS_WAITING, STATUS_UNTESTED, track

    step = int(timeframe) * 60_000
    times = [i * step for i in range(15)]
    candles = pd.DataFrame({"time": times, "open": 9.0,
                            "high": 9.1, "low": 8.9, "close": 9.0})
    geometry = {
        "upper_line": {"slope": -0.02, "intercept": 10.0,
                       "anchor_index": 3, "second_index": 7},
        "lower_line": {"slope": -0.01, "intercept": 8.0,
                       "anchor_index": 5, "second_index": 9},
        "end_index": 10,
    }
    swing = horizontal_level(symbol="TESTUSDT", timeframe=timeframe,
                             source=SOURCE_SWING_ZONE, pattern=None, side="lower",
                             price=7.0, anchor_time_ms=step, confirmed_at_ms=5 * step)
    monkeypatch.setattr(ms, "swing_levels", lambda *args, **kwargs: (swing,))
    monkeypatch.setattr("geometry.l_shape.detect_l_shape", lambda *args: None)
    result = {"pattern": "Falling Wedge", "geometry": geometry}

    def collect(decision, frame=candles):
        levels = ms.collect_levels(
            "TESTUSDT", timeframe, frame,
            wedge_result={**result, "scanner_source_candle_time_ms": decision})
        assert swing in levels
        return [level for level in levels if level.pattern == "Falling Wedge"]

    # Cutoff before fetch, ordinary case, and latest fetched bar already
    # closed at the Scanner cutoff. The original timestamp is authoritative.
    for index in (12, 13, 14):
        (level,) = collect(times[index])
        assert level.confirmed_at_ms == times[index] + step
        assert level.provenance["decision_index"] == index
        assert level.provenance["chart_only_counterpart"]["confirmed_at_ms"] == times[index] + step
        assert level.anchors == ((times[3], pytest.approx(9.94)),
                                 (times[7], pytest.approx(9.86)))
        # The existing tracker must never treat a pre-confirmation cross
        # as a breakout; the same crossing after confirmation is eligible.
        def crossing(i):
            start = i * step
            return {"open_time_ms": start, "close_time_ms": start + step,
                    "open": 9.0, "high": 10.5, "low": 8.9, "close": 10.4}
        before = track(level, [crossing(index)])
        assert before["status"] == STATUS_WAITING
        assert track(level, [crossing(index + 1)], record=before)["status"] == STATUS_UNTESTED

    for invalid in (None, times[-1] + step, times[12] + 1, str(times[12])):
        assert collect(invalid) == []
    duplicate = candles.copy()
    duplicate.loc[14, "time"] = times[13]
    assert collect(times[13], duplicate) == []

    # Legacy direct engine callers still use their explicit closed-prefix
    # contract when no Scanner timestamp is supplied at all.
    (legacy,) = [level for level in ms.collect_levels(
        "TESTUSDT", timeframe, candles, wedge_result=result)
        if level.pattern == "Falling Wedge"]
    assert legacy.confirmed_at_ms == times[-2] + step


def test_mirror_all_three_panels_project_same_frozen_ray(tmp_path, monkeypatch):
    pytest.importorskip("matplotlib")
    from matplotlib.figure import Figure
    from mirror_event_chart import render_mirror_chart

    snapshot = _old_mirror_source_chart()
    history = [{"open_time_ms": i * 300_000, "open": 1.0, "high": 1.2,
                "low": 0.9, "close": 1.1} for i in range(300)]
    snapshot.update(geometry_candles=history, candles=history[-120:],
                    event_open_time_ms=history[-1]["open_time_ms"])
    snapshot["levels"][0]["boundary"]["slope_per_ms"] = 1e-9
    original_save = Figure.savefig
    captured = []

    def inspect_save(fig, *args, **kwargs):
        for axis in fig.axes:
            rays = [line for line in axis.lines if line.get_color() == "#fbbf24"]
            assert len(rays) == 1
            captured.append((list(rays[0].get_xdata()), list(rays[0].get_ydata())))
        return original_save(fig, *args, **kwargs)

    monkeypatch.setattr(Figure, "savefig", inspect_save)
    render_mirror_chart(snapshot, tmp_path / "shared-ray.png")
    assert len(captured) == 3
    for (xs, ys), start, count in zip(captured, (0, 0, 180), (300, 120, 120)):
        assert xs == list(range(count))
        assert ys == pytest.approx([1.0 + i * 0.0003 for i in range(start, start + count)])
