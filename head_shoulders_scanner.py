"""Native H&S Scanner producer: frozen M5 targeting, ordinary delivery.

No market I/O, admission decisions, orders or historical entry replay. Cursor
and pending delivery are stored under the existing Scanner memory namespace.
"""
from hashlib import sha256
from pathlib import Path
import re

from geometry.engine import GEOMETRY_MAX_STRUCTURE_SPAN_RATIO
from geometry.head_shoulders import (
    build_head_shoulders_source, find_head_shoulders_confirmations,
    head_shoulders_source_eligible,
)
from signal_memory import load_memory, save_memory

_STEP = 300000
_OHLC = ("open", "high", "low", "close")


def advance_head_shoulders(symbol, candles, state, *, now_ms):
    """Return (next cursor/pending state, currently publishable sources, new count).

    A cold start seeds a cursor, never replays old confirmations. A known
    cursor can recover all intervening causal confirmations, preserving the
    original source cutoff. Unproven source/frontier never publishes.
    """
    from pattern_freshness import (
        load_pattern_closed_candles, pattern_candidate_fresh, PatternFreshnessError,
    )

    if (not isinstance(symbol, str) or not re.fullmatch(r"[A-Z0-9]+", symbol)
            or type(now_ms) is not int or candles is None or len(candles) < 3
            or not {"time", *_OHLC}.issubset(candles.columns)):
        return None
    try:
        frontier = now_ms // _STEP * _STEP
        times = [int(x) for x in candles["time"]]
        if (any(isinstance(raw, bool) or raw != stamp or stamp < 0 or stamp % _STEP
                for raw, stamp in zip(candles["time"], times))
                or times[-1] != frontier
                or any(b-a != _STEP for a, b in zip(times, times[1:]))):
            return None
        closed = candles.iloc[:-1].reset_index(drop=True)
        last_time = times[-2]
        last_ohlc = [float(closed.iloc[-1][k]) for k in _OHLC]
        if not isinstance(state, dict):
            state = {}
        previous_time = state.get("source_time_ms")
        previous_ohlc = state.get("source_ohlc")
        # A cursor that rolled out of the available frame cannot prove the
        # missed history. Seed only a new future cursor, never catch up the gap.
        if previous_time is None or (type(previous_time) is int and previous_time < times[0]):
            previous_time, previous_ohlc = last_time, last_ohlc
        geometries = find_head_shoulders_confirmations(
            closed, previous_source_time_ms=previous_time,
            previous_source_ohlc=previous_ohlc, now_ms=now_ms,
            max_span=round(len(closed)*GEOMETRY_MAX_STRUCTURE_SPAN_RATIO),
        )
        if geometries is None:
            return None
        pending = state.get("pending", {})
        if not isinstance(pending, dict):
            return None
        pending = dict(pending)
        added = set()
        for geometry in geometries:
            anchor_times = [times[p["index"]] for p in geometry["anchors"]]
            identity = sha256(
                (symbol + "|5|" + geometry["direction"] + "|" +
                 ":".join(map(str, anchor_times))).encode("utf-8")
            ).hexdigest()[:24]
            signal_id = "hs-" + identity
            if signal_id in pending:
                continue
            source = build_head_shoulders_source(
                signal_id, symbol, "5", geometry, closed, now_ms=now_ms,
            )
            if source is not None and head_shoulders_source_eligible(source):
                source["robot_handoff_ready"] = True
                pending[signal_id] = source
                added.add(signal_id)
        ready = []
        for signal_id, source in list(pending.items()):
            # A rolled-out source can never be published from this bounded
            # Scanner window. This removes a delivery retry only, not a Robot
            # candidate or its authoritative lifecycle.
            if source["scanner_source_candle_time_ms"] < times[0]:
                del pending[signal_id]
                continue
            try:
                evidence = load_pattern_closed_candles(
                    symbol, source, candle_loader=lambda *args, **kwargs: candles,
                    now_ms=now_ms,
                )
                fresh = pattern_candidate_fresh(source, evidence, now_ms=now_ms)
            except PatternFreshnessError:
                continue  # WAIT: preserve immutable source, never refresh it.
            if not fresh:
                del pending[signal_id]
                continue
            ready.append(source)
        return ({"source_time_ms": last_time, "source_ohlc": last_ohlc,
                 "pending": pending}, tuple(ready),
                sum(s["geometry_snapshot"]["signal_id"] in added for s in ready))
    except (TypeError, ValueError, KeyError, ArithmeticError, IndexError, AttributeError):
        return None


def render_head_shoulders_chart(source, path):
    """Draw only the original closed bars and their five exact anchors."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import mplfinance as mpf
    import pandas as pd

    snapshot = source["geometry_snapshot"]
    geometry = source["geometry"]
    frame = pd.DataFrame(snapshot["bars"])
    frame.index = (pd.to_datetime(frame["open_time_ms"], unit="ms", utc=True)
                   .dt.tz_convert("Europe/Moscow").dt.tz_localize(None))
    fig, axes = mpf.plot(frame[["open", "high", "low", "close"]],
                         type="candle", style="charles", volume=False,
                         figsize=(7.2, 7), datetime_format="%H:%M",
                         ylabel="", returnfig=True)
    try:
        ax = axes[0]
        anchors = geometry["anchors"]
        xs = [p["index"] for p in anchors]
        ys = [p["price"] for p in anchors]
        ax.plot(xs, ys, color="#1f77b4", linewidth=1.5, marker="o")
        line = geometry["neckline"]
        last = geometry["current_index"]
        neck = lambda x: line["slope"]*x + line["intercept"]
        ax.plot([xs[1], last], [neck(xs[1]), neck(last)],
                color="#d62728", linewidth=1.5)
        ax.set_xlabel("")
        label = ("Голова и плечи" if geometry["direction"] == "SHORT"
                 else "Перевёрнутая голова и плечи")
        ax.set_title(f'{source["symbol"]} · 5м · {label}', fontsize=12)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(path, dpi=125, bbox_inches="tight")
    finally:
        plt.close(fig)


def _publish(source, *, test_mode):
    from notification import send_signal
    signal_id = source["geometry_snapshot"]["signal_id"]
    path = Path("charts") / "head_shoulders" / (signal_id + ".png")
    render_head_shoulders_chart(source, path)
    return send_signal(source, test_mode=test_mode, chart_path=str(path))


class HeadShouldersScan:
    """One pass's cursor buffer; merge only our keys into common memory.

    No per-symbol disk rewrite when there is no signal. Persist a pending
    source before external delivery and flush remaining cursors at pass end.
    """
    def __init__(self, *, test_mode=False):
        self.test_mode = test_mode
        self.memory = load_memory()
        self.dirty = {}

    def flush(self):
        if self.test_mode or not self.dirty:
            return
        current = load_memory()
        current.update(self.dirty)
        save_memory(current)
        self.dirty.clear()

    def process(self, symbol, candles, *, timeframe, now_ms):
        if str(timeframe) != "5":
            return 0, 0
        key = f"head_shoulders_cursor:{symbol}:5"
        previous = self.memory.get(key, {})
        advanced = advance_head_shoulders(symbol, candles, previous, now_ms=now_ms)
        if advanced is None:
            return 0, 0
        state, ready, found = advanced
        self.memory[key] = state
        if state != previous:
            self.dirty[key] = state
        sent = 0
        for source in ready:
            self.flush()
            if _publish(source, test_mode=self.test_mode):
                sent += 1
                if not self.test_mode:
                    del state["pending"][source["geometry_snapshot"]["signal_id"]]
                    self.dirty[key] = state
                    self.flush()
        return found, sent
