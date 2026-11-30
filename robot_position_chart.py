"""Candle chart for one Robot position or closed Robot trade (read-only).

The timeframe is ``view.chart_candle_minutes`` (the Robot signal's timeframe).

Pattern lines come only from the frozen candidate snapshot: the 1m-cursor
``robot_geometry`` lines are evaluated at each candle's open time through
``scanner_geometry_cursor.project_latest_geometry_index``; nothing is refit.
Horizontal levels show average entry, STOP and TAKE. Filled triangles are
executions (Buy up, Sell down); a hollow triangle is a resting limit order.
"""

from __future__ import annotations

import json
import logging
import math
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Mapping

import matplotlib as mpl

mpl.use("Agg")

import matplotlib.pyplot as plt  # noqa: E402
import matplotlib.transforms as mtransforms  # noqa: E402
from matplotlib.path import Path as MarkerPath  # noqa: E402
import mplfinance as mpf  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from geometry.ikigai_box_chart import (  # noqa: E402
    draw_fibonacci_grid, fibonacci_visual_levels, TERMINAL_LINE_COLOR,
)

from robot_position_view import (  # noqa: E402
    CHART_MAX_CANDLES, PositionView, format_price,
)
from scanner_geometry_cursor import (  # noqa: E402
    ONE_MINUTE_MS, ScannerGeometryCursorError, project_latest_geometry_index,
)

mpl.rcParams["font.family"] = "DejaVu Sans"
logging.getLogger("matplotlib").setLevel(logging.ERROR)

CHARTS_DIR = Path(__file__).resolve().parent / "charts" / "robot"
MSK_OFFSET = pd.Timedelta(hours=3)
EXIT_DEDUP_MS = 2_000
# One tracked visual specification shared with Terminal/Editor/Statistics/replay.
# The Gitless release includes tracked frontend sources; this is not runtime data.
TRADE_MARKER_STYLE = json.loads(
    (Path(__file__).resolve().parent / "terminal/frontend/src/chart/tradeMarkerStyle.json")
    .read_text(encoding="utf-8")
)
BUY_COLOR = TRADE_MARKER_STYLE["buyColor"]
SELL_COLOR = TRADE_MARKER_STYLE["sellColor"]
ENTRY_COLOR = "#1e88e5"
STOP_COLOR = "#d50000"
TAKE_COLOR = "#00a152"
LINE_COLOR = "#ff9800"
# Windows up to CHART_MAX_CANDLES (see chart_candle_limit): above WIDE_WINDOW_CANDLES the
# default canvas gives ~1 px per candle, so a wider, denser canvas keeps bodies visible.
WIDE_WINDOW_CANDLES = 500
# Telegram needs readable price action. A far-away TP is reported as an
# off-screen value, not included in the price axis or allowed to flatten bars.
VIEWPORT_CANDLES = 140
VIEWPORT_PRICE_PAD = 0.12



class PositionChartError(RuntimeError):
    """Raised when a position chart cannot be rendered."""


def default_chart_path(symbol: str) -> Path:
    return CHARTS_DIR / f"{symbol}_position.png"


def _prepare_candles(candles_df) -> pd.DataFrame:
    if candles_df is None or len(candles_df) == 0:
        raise PositionChartError("no candles")
    df = candles_df.copy()
    df["time"] = pd.to_numeric(df["time"], errors="coerce")
    df = df.dropna(subset=["time", "open", "high", "low", "close"])
    if df.empty:
        raise PositionChartError("no candles")
    df["time"] = df["time"].astype("int64")
    df = df.sort_values("time").drop_duplicates("time").reset_index(drop=True)
    df.index = pd.to_datetime(df["time"], unit="ms") + MSK_OFFSET
    df.index.name = "Время (МСК)"
    return df


def _geometry_index(snapshot: Mapping[str, Any], time_ms: int, source_time_ms: int) -> float:
    if time_ms >= source_time_ms:
        return float(project_latest_geometry_index(snapshot, latest_closed_candle_time_ms=time_ms))
    # Before the frozen anchor the same cursor steps back one index per minute.
    elapsed = source_time_ms - time_ms
    if elapsed % ONE_MINUTE_MS:
        raise ScannerGeometryCursorError("candle time is not aligned to the cursor")
    anchor_index = project_latest_geometry_index(snapshot, latest_closed_candle_time_ms=source_time_ms)
    return float(anchor_index - elapsed // ONE_MINUTE_MS)


def _line_start_index(geometry: Mapping[str, Any], line: Mapping[str, Any]) -> float:
    anchor = line.get("anchor_index")
    if anchor is None:
        return -math.inf
    # anchor_index stays in Scanner source-bar units; express it in the 1m cursor space.
    try:
        minutes = int(str(geometry.get("scanner_source_timeframe", "1")).strip())
        current = float(geometry.get("current_index"))
    except (TypeError, ValueError):
        return float(anchor)
    return current - (current - float(anchor)) * minutes


def _pattern_lines(view: PositionView, times: np.ndarray) -> list[np.ndarray]:
    snapshot = view.signal_snapshot
    if not isinstance(snapshot, Mapping):
        return []
    geometry = snapshot.get("robot_geometry")
    cursor = snapshot.get("scanner_geometry_cursor")
    if not isinstance(geometry, Mapping) or not isinstance(cursor, Mapping):
        return []
    try:
        source_time_ms = int(cursor["source_candle_time_ms"])
        indices = np.array([_geometry_index(snapshot, int(t), source_time_ms) for t in times])
        apex = geometry.get("apex")
        apex_index = float(apex["index"]) if isinstance(apex, Mapping) else math.inf
    except (ScannerGeometryCursorError, KeyError, TypeError, ValueError) as exc:
        print("[POSITION CHART] geometry skipped:", exc)
        return []

    lines = []
    for key in ("upper_line", "lower_line"):
        line = geometry.get(key)
        if not isinstance(line, Mapping):
            continue
        try:
            values = float(line["slope"]) * indices + float(line["intercept"])
        except (KeyError, TypeError, ValueError):
            continue
        values = values.astype(float)
        values[(indices < _line_start_index(geometry, line)) | (indices > apex_index)] = np.nan
        if np.isfinite(values).any():
            lines.append(values)
    return lines


def _mirror_boundary_line(view: PositionView, times: np.ndarray) -> np.ndarray | None:
    """Draw only the frozen original MIRROR boundary, never reconstruct it."""
    boundary = view.mirror_boundary
    if not isinstance(boundary, Mapping):
        return None
    try:
        anchor_time = int(boundary["anchor_time_ms"])
        anchor_price = float(boundary["anchor_price"])
        slope = float(boundary["slope_per_ms"])
        confirmed = int(boundary["as_of_time_ms"])
        if not all(math.isfinite(v) for v in (anchor_price, slope)):
            return None
        result = np.array([
            anchor_price + slope * (int(t) - anchor_time)
            if int(t) >= anchor_time and int(t) >= confirmed else np.nan
            for t in times
        ], dtype=float)
        return result if np.isfinite(result).any() else None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def _candle_position(times: np.ndarray, time_ms: int, candle_ms: int) -> int | None:
    """Index of the candle whose [open, open + candle_ms) span contains ``time_ms``."""
    position = int(np.searchsorted(times, time_ms, side="right")) - 1
    if position < 0 or time_ms >= times[position] + candle_ms:
        return None
    return position


def _draw_marker(ax, x: int, price: float, side: str, *, filled: bool) -> None:
    style = TRADE_MARKER_STYLE
    color = BUY_COLOR if side == "Buy" else SELL_COLOR
    sign = 1 if side == "Buy" else -1
    # Browser coordinates grow downwards; Matplotlib grows upwards. Its
    # MarkerStyle normalizes custom paths to +/-0.5; restore the exact
    # canonical pixel extent at the PNG's output DPI.
    vertices = [(dx, -dy * sign) for dx, dy in style["buyVertices"]]
    marker = MarkerPath(vertices + [vertices[0]], [
        MarkerPath.MOVETO, MarkerPath.LINETO, MarkerPath.LINETO, MarkerPath.CLOSEPOLY,
    ])
    extent = 2 * max(abs(v) for point in vertices for v in point)
    points_per_pixel = 72 / ax.figure.dpi
    ax.scatter(
        [x], [price], marker=marker, s=(extent * points_per_pixel) ** 2,
        facecolors=color if filled else "none",
        edgecolors=style["filledStroke"] if filled else color,
        linewidths=points_per_pixel * (
            style["filledStrokeWidth"] if filled else style["hollowStrokeWidth"]
        ),
        zorder=6,
    )


def _draw_level(ax, price: float, label: str, color: str, style: str) -> None:
    ax.axhline(price, color=color, linestyle=style, linewidth=1.2, zorder=4)
    _draw_level_label(ax, price, label, color)


def _draw_level_label(ax, price: float, label: str, color: str) -> None:
    transform = mtransforms.blended_transform_factory(ax.transAxes, ax.transData)
    ax.text(
        0.015, price, f"{label} {format_price(price)}",
        transform=transform, color=color, fontsize=9, va="bottom", ha="left",
        bbox={"facecolor": "white", "edgecolor": "none", "alpha": 0.8, "pad": 1},
        zorder=7,
    )


def _frozen_box_levels(view: PositionView) -> tuple[tuple[Decimal, str], ...]:
    """Read the immutable originating Box plan, never infer from market price.

    A missing or contradictory frozen plan is a rendering error for an open
    Box, rather than silently drawing invented Fibonacci geometry.
    """
    snapshot = view.signal_snapshot
    if not isinstance(snapshot, Mapping) or snapshot.get("pattern") != "IKIGAI_BOX":
        raise PositionChartError("IKIGAI_BOX position has no proven frozen snapshot")
    fib = snapshot.get("fibonacci")
    plan = snapshot.get("plan")
    if not isinstance(fib, Mapping) or not isinstance(plan, Mapping):
        raise PositionChartError("IKIGAI_BOX frozen Fibonacci/grid unavailable")
    try:
        levels = tuple(
            Decimal(str(fib[key])) for key in ("f1", "f1618", "f2618")
        )
        prices = plan["limit_prices"]
        if not isinstance(prices, (list, tuple)) or len(prices) != 4:
            raise ValueError("Box entry grid must contain four frozen levels")
        entries = tuple(Decimal(str(value)) for value in prices)
        take = Decimal(str(plan["take_price"]))
        frozen_f1 = Decimal(str(plan["frozen_f1"]))
        frozen_f1618 = Decimal(str(plan["frozen_f1618"]))
        if not all(x.is_finite() and x > 0 for x in (*levels, *entries, take)):
            raise ValueError("Box grid contains non-positive or nonfinite price")
        if (frozen_f1, frozen_f1618) != levels[:2]:
            raise ValueError("Box Fibonacci and frozen executable plan disagree")
        identity = snapshot.get("identity")
        direction = identity.get("direction") if isinstance(identity, Mapping) else None
        if direction not in ("LONG", "SHORT") or direction != view.direction:
            raise ValueError("Box direction missing or contradicts the position")
        # Order is the planner contract: only P4 must lie beyond F1.618. Tick
        # rounding can legitimately put P3 beyond it, so P3 is not constrained.
        sign = 1 if direction == "LONG" else -1
        chain = (levels[2], entries[3], entries[2], entries[1], entries[0], take, levels[0])
        if not (sign * (levels[1] - entries[3]) > 0
                and all(sign * (b - a) > 0 for a, b in zip(chain, chain[1:]))):
            raise ValueError(f"Box {direction} levels out of order")
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        raise PositionChartError("IKIGAI_BOX frozen grid cannot be proven") from exc
    return (
        (levels[0], "F1.0"), (levels[1], "F1.618"), (levels[2], "F2.618"),
        *((price, f"P{i}") for i, price in enumerate(entries, start=1)),
    )


def _frozen_box_visual_grid(view: PositionView, box_levels, times):
    """Exact saved plan anchors, not a claim of original Telegram archive.
    Legacy plan-only levels may still be shown, never inferred into A/B.
    """
    try:
        snapshot = view.signal_snapshot
        identity = snapshot["identity"]
        anchors = snapshot["anchors"]
        if (identity["symbol"] != view.symbol
                or identity["direction"] != view.direction
                or identity["timeframe"] not in {"1", "5"}):
            return None
        a_time, b_time, decision = (identity["a_time_ms"], identity["b_time_ms"],
                                    snapshot["decision_time_ms"])
        if (not all(type(t) is int for t in (a_time, b_time, decision))
                or view.entry_time_ms is None
                or not 0 <= a_time < b_time <= decision <= view.entry_time_ms
                or (view.exit_time_ms is not None and view.exit_time_ms < view.entry_time_ms)
                or b_time > int(times[-1])):
            return None
        first, second = (Decimal(str(anchors["a_price"])),
                         Decimal(str(anchors["b_price"])))
        if (not all(p.is_finite() and p > 0 for p in (first, second))
                or second != box_levels[0][0]
                or (second - first) * (1 if view.direction == "SHORT" else -1) <= 0):
            return None
        levels = fibonacci_visual_levels(float(first), float(second))
        by_level = dict(levels)
        if (not all(math.isfinite(price) for _, price in levels)
                or not all(math.isclose(by_level[coefficient], float(price), rel_tol=1e-8)
                           for coefficient, (price, _) in zip((1, 1.618, 2.618), box_levels[:3]))):
            return None
        start = int(np.searchsorted(times, a_time, side="left"))
        return levels, start
    except (KeyError, TypeError, ValueError, InvalidOperation, OverflowError, IndexError):
        return None


def _price_viewport(df: pd.DataFrame, view: PositionView) -> tuple[float, float]:
    """Visible candle range with nearby entry/current price; distant exits never zoom out."""
    low, high = float(df["low"].min()), float(df["high"].max())
    span = high - low or abs(high) * 0.002 or 1.0
    for value in (view.average_entry, view.last_price):
        if value is not None:
            price = float(value)
            if math.isfinite(price) and low - span <= price <= high + span:
                low, high = min(low, price), max(high, price)
    span = high - low or abs(high) * 0.002 or 1.0
    pad = span * VIEWPORT_PRICE_PAD
    return low - pad, high + pad


def _draw_offscreen_level(ax, price: float, label: str, color: str, limits: tuple[float, float], index: int) -> None:
    """Label a distant verified level on the plot margin without modifying its Y range."""
    direction = "выше" if price > limits[1] else "ниже"
    edge_y = 0.985 if price > limits[1] else 0.015
    offset = (-index * 0.045) if price > limits[1] else (index * 0.045)
    ax.text(
        0.985, edge_y + offset, f"{label} {direction} окна: {format_price(price)}",
        transform=ax.transAxes, color=color, ha="right",
        va="top" if price > limits[1] else "bottom", fontsize=9,
        bbox={"facecolor":"white", "edgecolor":color, "alpha":0.92, "pad":2},
        zorder=9,
    )


def render_position_chart(
    view: PositionView,
    candles_df,
    out_path: Path | str | None = None,
) -> Path:
    candle_minutes = view.chart_candle_minutes
    candle_ms = candle_minutes * ONE_MINUTE_MS
    # Retain the full immutable candle timeline for execution marker indexing;
    # zoom the visible X window instead of discarding historical fills.
    df = _prepare_candles(candles_df)
    times = df["time"].to_numpy(dtype="int64")
    out = Path(out_path) if out_path is not None else default_chart_path(view.symbol)
    out.parent.mkdir(parents=True, exist_ok=True)

    addplots = [
        mpf.make_addplot(values, color=LINE_COLOR, width=2)
        for values in _pattern_lines(view, times)
    ]
    mirror_line = _mirror_boundary_line(view, times)
    if mirror_line is not None:
        addplots.append(mpf.make_addplot(mirror_line, color=LINE_COLOR, width=2))
    title = f"{view.symbol} | {view.pattern or '—'} | {view.direction} | {candle_minutes}m"
    wide = len(df) > WIDE_WINDOW_CANDLES
    plot_kwargs = dict(
        type="candle", style="charles", title=title, volume=False,
        figsize=(16, 7) if wide else (12, 6),
        datetime_format="%H:%M", xrotation=0, ylabel="", returnfig=True,
        warn_too_much_data=CHART_MAX_CANDLES + 1,
    )
    if wide:
        plot_kwargs["update_width_config"] = {"candle_width": 0.8, "candle_linewidth": 0.5}
    if addplots:
        plot_kwargs["addplot"] = addplots
    fig, axes = mpf.plot(df[["open", "high", "low", "close"]], **plot_kwargs)
    try:
        # Draw the shared marker sizes in the same pixel space as savefig.
        fig.set_dpi(120 if wide else 100)
        ax = axes[0]
        ax.set_xlabel("Время (МСК)")

        levels = [
            (view.average_entry, "Entry", ENTRY_COLOR, "--"),
            (view.stop_price, "SL", STOP_COLOR, "-"),
            (view.take_price, "TP", TAKE_COLOR, "-"),
        ]
        limits = _price_viewport(df.tail(VIEWPORT_CANDLES), view)
        # Price axis is owned by candle visibility, not all frozen targets.
        # Preserve full Box grid labels without forcing the plotted range.
        offscreen = {"above": 0, "below": 0}

        def show_level(price: float, label: str, color: str, style: str) -> None:
            # Drawing a data-coordinate label far outside the view makes
            # bbox_inches="tight" explode image height. Plot actual levels
            # only when visible; state distant verified values at the edge.
            if limits[0] <= price <= limits[1]:
                _draw_level(ax, price, label, color, style)
            else:
                edge = "above" if price > limits[1] else "below"
                _draw_offscreen_level(ax, price, label, color, limits, offscreen[edge])
                offscreen[edge] += 1
        if view.pattern == "IKIGAI_BOX" and view.trade is not None:
            try:
                box_levels = _frozen_box_levels(view)
            except PositionChartError:
                # Preserve the existing fail-closed open-card contract.
                if view.exit_time_ms is None:
                    raise
                box_levels = ()
            grid = _frozen_box_visual_grid(view, box_levels, times) if box_levels else None
            if grid is not None:
                native_levels, start = grid
                ax.set_ylim(*limits)
                key_levels = [(coefficient, float(price))
                              for coefficient, (price, _) in zip((1, 1.618, 2.618), box_levels[:3])]
                draw_fibonacci_grid(ax, native_levels, start, len(df) - 1,
                                    key_levels=key_levels)
                # Preserve the three stored key-level labels, without a
                # second horizontal painter. Remote labels do not expand Y.
                for level, label in box_levels[:3]:
                    price = float(level)
                    if limits[0] <= price <= limits[1]:
                        _draw_level_label(ax, price, label, TERMINAL_LINE_COLOR)
                    else:
                        edge = "above" if price > limits[1] else "below"
                        _draw_offscreen_level(ax, price, label, TERMINAL_LINE_COLOR,
                                              limits, offscreen[edge])
                        offscreen[edge] += 1
                ax.set_title("Fibonacci: сохранённый план Box", fontsize=10)
            elif box_levels:
                # No A/B proof: preserve recorded plan levels, not a fabricated
                # native grid or zones between executable entry prices.
                for level, label in box_levels[:3]:
                    show_level(float(level), label, TERMINAL_LINE_COLOR, ":")
                ax.set_title("План Box: исходные A/B недоступны", fontsize=10)
            else:
                ax.set_title("Геометрия Box недоступна", fontsize=10)
            for level, label in box_levels[3:]:
                show_level(float(level), label, LINE_COLOR, ":")
        for price, label, color, style in levels:
            if price is not None:
                show_level(float(price), label, color, style)

        markers = [(m.time_ms, float(m.price), m.side, m.filled) for m in view.markers]
        if view.exit_time_ms is not None and view.exit_price is not None:
            exit_price = float(view.exit_price)
            # MARKET/MIXED windows already include the exit execution; do not draw it twice.
            already_drawn = any(
                filled and abs(time_ms - view.exit_time_ms) <= EXIT_DEDUP_MS
                and math.isclose(price, exit_price, rel_tol=1e-9)
                for time_ms, price, _, filled in markers
            )
            if not already_drawn:
                exit_side = "Sell" if view.direction == "LONG" else "Buy"
                markers.append((view.exit_time_ms, exit_price, exit_side, True))
        for time_ms, price, side, filled in markers:
            x = _candle_position(times, int(time_ms), candle_ms)
            if x is not None:
                # Always preserve actual executions (filled and pending)
                # at their TRUE prices. Matplotlib clips marks outside the
                # candle viewport; do not relocate them to an invented edge.
                _draw_marker(ax, x, price, side, filled=filled)

        # Zoom the last candles in X without reindexing or dropping any
        # historic execution; older points stay at their true positions.
        if len(df) > VIEWPORT_CANDLES:
            ax.set_xlim(len(df) - VIEWPORT_CANDLES - 0.5, len(df) - 0.5)
        ax.set_ylim(*limits)
        fig.savefig(out, dpi=120 if wide else 100, bbox_inches="tight")
    finally:
        plt.close(fig)

    if not out.exists() or out.stat().st_size == 0:
        raise PositionChartError("chart file was not written")
    return out
