"""Frozen MIRROR event chart (presentation only, no market-data fetches)."""

from __future__ import annotations

from datetime import datetime, timezone
import math
from pathlib import Path
from typing import Mapping, Sequence


def project_frozen_boundary_points(boundary: Mapping, times, *, confirmed_only=False):
    """Shared display projection of the stored MIRROR ray.

    Event charts show the historical source from its actual anchor. Robot
    trade charts retain their existing stricter confirmation-time cutoff.
    Neither view creates candles or refits the boundary.
    """
    anchor_t = int(boundary["anchor_time_ms"])
    anchor_p = float(boundary["anchor_price"])
    slope = float(boundary["slope_per_ms"])
    if not all(math.isfinite(v) for v in (anchor_p, slope)):
        raise ValueError("invalid MIRROR line")
    start = max(anchor_t, int(boundary["as_of_time_ms"])) if confirmed_only else anchor_t
    return [(i, anchor_p + slope * (int(t) - anchor_t))
            for i, t in enumerate(times) if int(t) >= start]


def _visible_event_candles(snapshot: Mapping) -> Sequence[Mapping]:
    """Show every retained frozen candle when an older origin needs context.

    Missing source anchors remain explicitly marked on the image. Never
    invent historical candles; retained history must match the event tail.
    """
    recent = snapshot.get("candles") or ()
    if not recent:
        return recent
    selected = [level for level in snapshot.get("levels", ())
                if level.get("selected") is True]
    if len(selected) != 1 or not selected[0].get("anchors"):
        return recent
    # The paired boundary may predate the selected breakout boundary. Include
    # every provenance-matched frozen level, not only the selected ray.
    source_anchor = min(int(anchor[0])
                        for level in snapshot.get("levels", ())
                        for anchor in level.get("anchors", ()))
    if source_anchor >= int(recent[0]["open_time_ms"]):
        return recent
    history = snapshot.get("geometry_candles") or ()
    if not isinstance(history, list) or len(history) <= len(recent):
        return recent
    # An older source may precede the 2,000-bar immutable retention bound.
    # Retain the available history for prior-wick inspection and let the PNG
    # mark the absent origin, rather than unnecessarily hiding saved candles.
    fields = ("open_time_ms", "open", "high", "low", "close")
    if any(
        tuple(old[field] for field in fields) != tuple(new[field] for field in fields)
        for old, new in zip(history[-len(recent):], recent)
    ):
        raise ValueError("MIRROR frozen source context disagrees with event candles")
    return history


def _mark_source_anchors(axis, times, level, color, *, label=None) -> None:
    """Mark exact saved contacts, never a projected line origin or nearby bar."""
    anchors = sorted(level.get("anchors") or (), key=lambda anchor: int(anchor[0]))
    indices = {stamp: i for i, stamp in enumerate(times)}
    for i, anchor in enumerate(anchors):
        stamp = int(anchor[0])
        if stamp not in indices:
            continue
        idx, price = indices[stamp], float(anchor[1])
        axis.scatter([idx], [price], color=color,
                     s=44 if level.get("selected") else 26, zorder=6)
        if i == 0 and label:
            date = datetime.fromtimestamp(stamp / 1000, timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
            axis.annotate(f"{label}: {date}", (idx, price),
                          xytext=(9, 13), textcoords="offset points",
                          color=color, fontsize=8)


def render_mirror_chart(snapshot: Mapping, output_path: str | Path) -> None:
    """Draw only candles and geometry frozen when the MIRROR event occurred.

    Raises ValueError if the evidence is incomplete; callers must not substitute
    a newer symbol chart and misrepresent it as the event's source.
    """
    rows = _visible_event_candles(snapshot)
    if not rows:
        raise ValueError("missing MIRROR event candles")
    levels = snapshot.get("levels") or ()
    if not levels:
        raise ValueError("missing MIRROR source geometry")
    import matplotlib
    matplotlib.use("Agg")
    from matplotlib import pyplot as plt
    from matplotlib.patches import Rectangle

    # Keep the whole immutable origin→event history while giving long cases
    # a second, legible recent-candle panel (no downsampling or replacement).
    long_history = len(rows) > 240
    if long_history:
        fig, (ax, origin_ax, detail_ax) = plt.subplots(
            3, 1, figsize=(11, 15.2), dpi=130,
            gridspec_kw={"height_ratios": [0.75, 1, 1.1]})
    else:
        fig, ax = plt.subplots(figsize=(11, 7.2), dpi=130)
        origin_ax = detail_ax = None
    try:
        fig.patch.set_facecolor("#111827")
        ax.set_facecolor("#111827")
        times = [int(r["open_time_ms"]) for r in rows]
        if times != sorted(set(times)):
            raise ValueError("non-monotonic MIRROR candles")
        for i, row in enumerate(rows):
            o, h, low, c = (float(row[k]) for k in ("open", "high", "low", "close"))
            if not all(math.isfinite(x) for x in (o, h, low, c)) or not low <= min(o, c) <= max(o, c) <= h:
                raise ValueError("invalid MIRROR OHLC")
            color = "#34d399" if c >= o else "#fb7185"
            ax.vlines(i, low, h, color=color, linewidth=0.9)
            ax.add_patch(Rectangle((i - 0.27, min(o, c)), 0.54, max(abs(c - o), (h - low) * 0.002),
                                   facecolor=color, edgecolor=color, linewidth=0.5))
        from mirror_scanner import mirror_subtype
        subtype = mirror_subtype(snapshot.get("source"), snapshot.get("pattern"),
                                 snapshot.get("event_kind", "breakout"),
                                 retest_confirmed=snapshot.get("retest_confirmed") is True)
        # A named two-sided pattern is not a verified complete contour when
        # only one frozen side survives provenance/time filtering. Never
        # reconstruct the counterpart from newer candles or unrelated levels.
        pattern = str(snapshot.get("pattern") or "")
        source = str(snapshot.get("source") or "").lower()
        two_sided = source == "pattern_boundary" and (
            "wedge" in pattern.lower() or "triangle" in pattern.lower())
        source_sides = {
            level.get("side") for level in levels
            if level.get("source") == snapshot.get("source")
            and level.get("pattern") == snapshot.get("pattern")
            and level.get("side") in ("upper", "lower")
        }
        # Having two named sides alone does not prove their original pivots
        # survived the immutable OHLC snapshot.
        retained_times = set(times)
        source_missing = any(
            int(anchor[0]) not in retained_times
            for level in levels
            for anchor in level.get("anchors", ())
        )
        incomplete_contour = two_sided and (
            source_sides != {"upper", "lower"} or source_missing)
        for level in levels:
            boundary = level["boundary"]
            anchor_t = int(boundary["anchor_time_ms"])
            # A confirmed level starts at its actual anchor, never to the left.
            visible = project_frozen_boundary_points(boundary, times)
            selected = level.get("selected", False)
            if selected and not visible:
                source_missing = True
            if not visible:
                continue
            color = "#fbbf24" if selected else "#60a5fa"
            ax.plot([x for x, _ in visible], [y for _, y in visible],
                    color=color, linewidth=1.9 if selected else 1.4,
                    linestyle="-" if selected else "--",
                    label=(subtype if selected else "Граница источника"))
            # A historic origin must be evidenced by its exact frozen candle.
            # Never imply that the leftmost displayed candle is that origin.
            source_t = min((int(anchor[0]) for anchor in level.get("anchors", ())),
                           default=anchor_t)
            if selected and source_t not in times:
                source_missing = True
            _mark_source_anchors(ax, times, level, color,
                                 label="Исходная опора" if selected else None)
        if incomplete_contour:
            ax.text(0.02, 0.11, "Контур паттерна неполон · в событии нет обеих подтверждённых границ",
                    transform=ax.transAxes, color="#fbbf24", fontsize=9,
                    bbox={"facecolor": "#111827", "edgecolor": "#fbbf24", "alpha": 0.9})
        if source_missing:
            ax.text(0.02, 0.04, "Исходный экстремум вне сохранённого окна · недостаточно доказательств",
                    transform=ax.transAxes, color="#fbbf24", fontsize=9,
                    bbox={"facecolor": "#111827", "edgecolor": "#fbbf24", "alpha": 0.9})
        event_t = snapshot.get("event_open_time_ms")
        event_idx = None
        if event_t is not None:
            # An event belongs to its exact frozen candle, not the next available bar.
            event_idx = next((i for i, t in enumerate(times) if t == int(event_t)), None)
            if event_idx is None:
                ax.text(0.02, 0.18, "Свеча события отсутствует · недостаточно доказательств",
                        transform=ax.transAxes, color="#fbbf24", fontsize=9,
                        bbox={"facecolor": "#111827", "edgecolor": "#fbbf24", "alpha": 0.9})
            else:
                event_name = ("Первый ретест" if snapshot.get("event_kind") == "first_retest"
                              else "Пробой")
                ax.axvline(event_idx, color="#e5e7eb", alpha=0.5, linestyle=":", label=event_name)
                ax.scatter([event_idx], [float(rows[event_idx]["close"])],
                           color="#ffffff", s=28, marker="o", zorder=6)
        # Exact contacts alone do not prove continuous history. Missing bars
        # between the source and event prevent inspection of earlier pierces.
        if event_t is not None:
            from mirror_levels.levels import timeframe_ms
            source_start = min((int(anchor[0]) for level in levels
                                for anchor in level.get("anchors", ())),
                               default=int(event_t))
            evidence_times = [t for t in times if source_start <= t <= int(event_t)]
            step = timeframe_ms(snapshot["timeframe"])
            if any(b - a != step for a, b in zip(evidence_times, evidence_times[1:])):
                ax.text(0.02, 0.25, "Разрыв истории свечей · прежние проколы не проверить",
                        transform=ax.transAxes, color="#fbbf24", fontsize=9,
                        bbox={"facecolor": "#111827", "edgecolor": "#fbbf24", "alpha": 0.9})
        # Keep the event candle around 75% of the horizontal span instead
        # of pinning it to the far right edge of the Telegram image.
        left = -0.8
        right = left + (len(rows) - 1 - left) / 0.75
        ax.set_xlim(left, right)
        ticks = sorted(set([0, len(rows) // 4, len(rows) // 2, 3 * len(rows) // 4, len(rows) - 1]))
        ax.set_xticks(ticks, [datetime.fromtimestamp(times[i] / 1000, timezone.utc).strftime("%d.%m %H:%M")
                              for i in ticks], rotation=20, ha="right")
        ax.tick_params(colors="#e5e7eb", labelsize=8)
        for spine in ax.spines.values():
            spine.set_color("#4b5563")
        ax.grid(alpha=0.12)
        title = f"MIRROR · {snapshot.get('symbol', '—')} · {snapshot.get('timeframe', '—')}m\n{subtype}"
        if snapshot.get("event_kind") == "breakout":
            close = snapshot.get("breakout_close")
            boundary = snapshot.get("breakout_boundary_at_close")
            if close is not None and boundary is not None:
                from mirror_scanner import _retest_potential_percent
                potential = _retest_potential_percent(boundary, close)
                if potential.is_finite() and float(close) > 0 and math.isfinite(float(boundary)):
                    title += (f"\nПробой: свеча закрыта за уровнем · Close {float(close):.8g}"
                              f" · до ретеста {potential:.2f}%")
        ax.set_title(title, color="white")
        ax.legend(loc="best", fontsize=8, facecolor="#1f2937", labelcolor="white")
        if origin_ax is not None:
            origin_ax.set_facecolor("#111827")
            # The overview can contain up to 2,000 subpixel-width candles;
            # expose actual source wicks at a readable scale, too.
            source_indices = [
                times.index(int(anchor[0])) for level in levels
                for anchor in level.get("anchors", ())
                if int(anchor[0]) in times
            ]
            source_start = max(0, min(source_indices) - 8) if source_indices else 0
            source_rows = rows[source_start:source_start + 120]
            source_times = times[source_start:source_start + 120]
            for i, candle in enumerate(source_rows):
                o, h, low, c = (float(candle[k]) for k in ("open", "high", "low", "close"))
                color = "#34d399" if c >= o else "#fb7185"
                origin_ax.vlines(i, low, h, color=color, linewidth=0.9)
                origin_ax.add_patch(Rectangle(
                    (i - 0.27, min(o, c)), 0.54,
                    max(abs(c - o), (h - low) * 0.002),
                    facecolor=color, edgecolor=color, linewidth=0.5))
            for level in levels:
                boundary = level["boundary"]
                selected = level.get("selected") is True
                color = "#fbbf24" if selected else "#60a5fa"
                visible = project_frozen_boundary_points(boundary, source_times)
                if visible:
                    origin_ax.plot([x for x, _ in visible], [y for _, y in visible],
                                   color=color, linewidth=1.9 if selected else 1.4,
                                   linestyle="-" if selected else "--")
                _mark_source_anchors(origin_ax, source_times, level, color,
                                     label=level.get("side", "Опора"))
            origin_ax.set_xlim(-0.8, max(1, len(source_rows) - 1) + 0.8)
            source_ticks = sorted(set([0, len(source_rows) // 2, len(source_rows) - 1]))
            origin_ax.set_xticks(source_ticks, [
                datetime.fromtimestamp(source_times[i] / 1000, timezone.utc).strftime("%d.%m %H:%M")
                for i in source_ticks], rotation=20, ha="right")
            origin_ax.tick_params(colors="#e5e7eb", labelsize=8)
            for spine in origin_ax.spines.values():
                spine.set_color("#4b5563")
            origin_ax.grid(alpha=0.12)
            origin_ax.set_title("Крупный план · исходные опоры и первые сохранённые свечи",
                                color="white", fontsize=10)
        if detail_ax is not None:
            detail_ax.set_facecolor("#111827")
            # A fixed-size recent pane ensures each candle stays readable even
            # when the immutable original source is 2,000 bars behind.
            start = max(0, len(rows) - 120)
            focused = rows[start:]
            focus_times = times[start:]
            for i, candle in enumerate(focused):
                o, h, low, c = (float(candle[k]) for k in ("open", "high", "low", "close"))
                color = "#34d399" if c >= o else "#fb7185"
                detail_ax.vlines(i, low, h, color=color, linewidth=0.9)
                detail_ax.add_patch(Rectangle(
                    (i - 0.27, min(o, c)), 0.54,
                    max(abs(c - o), (h - low) * 0.002),
                    facecolor=color, edgecolor=color, linewidth=0.5))
            for level in levels:
                boundary = level["boundary"]
                visible = project_frozen_boundary_points(boundary, focus_times)
                if visible:
                    detail_ax.plot([x for x, _ in visible], [y for _, y in visible],
                                   color="#fbbf24" if level.get("selected") else "#60a5fa",
                                   linewidth=1.9 if level.get("selected") else 1.4,
                                   linestyle="-" if level.get("selected") else "--")
                _mark_source_anchors(detail_ax, focus_times, level,
                                     "#fbbf24" if level.get("selected") else "#60a5fa")
            if event_idx is not None and event_idx >= start:
                event_focus = event_idx - start
                detail_ax.axvline(event_focus, color="#e5e7eb", alpha=0.5, linestyle=":")
                detail_ax.scatter([event_focus], [float(focused[event_focus]["close"])],
                                  color="white", s=28, marker="o", zorder=6)
            zoom_left = -0.8
            detail_ax.set_xlim(zoom_left, zoom_left + (len(focused) - 1 - zoom_left) / 0.75)
            zoom_ticks = sorted(set([0, len(focused) // 4, len(focused) // 2,
                                     3 * len(focused) // 4, len(focused) - 1]))
            detail_ax.set_xticks(zoom_ticks, [
                datetime.fromtimestamp(focus_times[i] / 1000, timezone.utc).strftime("%d.%m %H:%M")
                for i in zoom_ticks], rotation=20, ha="right")
            detail_ax.tick_params(colors="#e5e7eb", labelsize=8)
            for spine in detail_ax.spines.values():
                spine.set_color("#4b5563")
            detail_ax.grid(alpha=0.12)
            detail_ax.set_title("Крупный план · последние 120 закрытых свечей", color="white", fontsize=10)
        fig.tight_layout()
        fig.savefig(str(output_path), format="png", facecolor=fig.get_facecolor())
    finally:
        plt.close(fig)
