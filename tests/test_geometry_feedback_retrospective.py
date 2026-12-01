"""Retrospective owner annotation provenance: no trading or PAPER DB access."""
from __future__ import annotations

import json

import pytest

from geometry_feedback_export import reviewed_example, GeometryExportError
from geometry_feedback_store import bars_digest, latest_review, record_review, source_revision
from retrospective_signal_bars import (
    RetrospectiveBarsError, extension_digest, fetch_closed_extension,
    fetch_closed_prefix, fetch_closed_trade_timeframe, validate_extension,
)
from signal_archive import record_original_signal
from tests.test_geometry_feedback_export import _snapshot


def _next_bars():
    return [
        {"open_time_ms": 900_000, "open": 12, "high": 14, "low": 11, "close": 13},
        {"open_time_ms": 1_200_000, "open": 13, "high": 15, "low": 12, "close": 14},
    ]


def _correction(snapshot, extension):
    rays = [{"id": item["boundary_id"], "type": item["kind"],
             "anchors": [dict(a) for a in item["anchors"]]}
            for item in snapshot["boundaries"]]
    rays[0]["anchors"][1] = {"bar_open_time_ms": extension[-1]["open_time_ms"], "price": 15.0}
    return {
        "schema_version": 1,
        "signal_id": snapshot["signal_id"],
        "snapshot_revision": source_revision(snapshot),
        "bars_sha256": bars_digest(snapshot),
        "context_as_of_ms": 1_200_000,
        "context_bars_sha256": extension_digest(validate_extension(snapshot, extension, 1_200_000)),
        "label": "GEOMETRY_CORRECTED",
        "corrected_boundaries": rays,
        "idempotency_key": "review-retrospective-1234567",
        "note": "Позже увидел подтверждение клина",
    }


def test_server_extension_rejects_gap_open_bar_and_unbounded_request():
    snap = _snapshot("source-original:" + "a" * 24)
    extension = _next_bars()
    assert validate_extension(snap, extension, 1_200_000) == [
        {field: float(value) if field != "open_time_ms" else value
         for field, value in bar.items()} for bar in extension
    ]
    with pytest.raises(RetrospectiveBarsError, match="noncontiguous"):
        validate_extension(snap, extension[1:], 1_200_000)
    with pytest.raises(RetrospectiveBarsError, match="noncontiguous"):
        validate_extension(snap, extension, 900_000)
    with pytest.raises(RetrospectiveBarsError, match="invalid_retrospective_ohlc"):
        validate_extension(snap, [{**extension[0], "high": 1}, extension[1]], 1_200_000)

    class FakeResponse:
        def raise_for_status(self):
            pass
        def json(self):
            return {"retCode": 0, "result": {"list": [
                [str(bar["open_time_ms"]), str(bar["open"]), str(bar["high"]),
                 str(bar["low"]), str(bar["close"])] for bar in reversed(extension)
            ]}}

    class FakeHttp:
        def get(self, url, *, params, timeout):
            assert "bybit.com/v5/market/kline" in url
            assert params["start"] == 900_000 and params["end"] == 1_200_000
            assert params["limit"] == 2 and timeout <= 10
            return FakeResponse()

    asof, verified = fetch_closed_extension(
        snap, as_of_ms=1_200_000, session=FakeHttp(), now_ms=1_800_000,
    )
    assert asof == 1_200_000 and verified == validate_extension(snap, extension, asof)
    with pytest.raises(RetrospectiveBarsError, match="invalid_retrospective_cutoff"):
        fetch_closed_extension(snap, as_of_ms=1_500_000, session=FakeHttp(), now_ms=1_500_000)


def test_old_signal_can_advance_20_closed_candles_per_click():
    snap = _snapshot("source-original:" + "d" * 24)
    last = snap["bars"][-1]["open_time_ms"]
    period = 300_000
    now = last + 2000 * period

    class FakeResponse:
        def __init__(self, bars):
            self.bars = bars
        def raise_for_status(self):
            pass
        def json(self):
            return {"retCode": 0, "result": {"list": self.bars}}

    class FakeHttp:
        def get(self, url, *, params, timeout):
            assert params["start"] == last + period
            assert params["end"] == last + params["limit"] * period
            bars = [
                [str(last + n * period), "10", "11", "9", "10"]
                for n in range(params["limit"], 0, -1)
            ]
            return FakeResponse(bars)

    first_cutoff, first = fetch_closed_extension(
        snap, session=FakeHttp(), now_ms=now,
    )
    assert first_cutoff == last + 20 * period
    assert len(first) == 20
    second_cutoff, second = fetch_closed_extension(
        snap, after_ms=first_cutoff, session=FakeHttp(), now_ms=now,
    )
    assert second_cutoff == last + 40 * period
    assert second[:20] == first and len(second) == 40
    with pytest.raises(RetrospectiveBarsError, match="invalid_retrospective_cutoff"):
        fetch_closed_extension(snap, after_ms=first_cutoff + 1,
                               session=FakeHttp(), now_ms=now)


def test_corrected_anchor_may_use_later_candle_without_changing_original_archive(tmp_path):
    signal_id = "source-original:" + "b" * 24
    snapshot = _snapshot(signal_id)
    extras = _next_bars()
    signals = tmp_path / "signals"
    reviews = tmp_path / "reviews"
    assert record_original_signal(
        signal_id, symbol="BTCUSDT", timeframe="5", pattern="Falling Wedge",
        text="Original signal", image_bytes=b"png", geometry_snapshot=snapshot,
        directory=signals,
    )
    payload = _correction(snapshot, extras)
    recorded = record_review(payload, snapshot, directory=reviews, review_bars=extras)
    assert recorded["submission"]["context_as_of_ms"] == 1_200_000
    assert recorded["retrospective_bars"][-1]["open_time_ms"] == 1_200_000
    assert record_review(payload, snapshot, directory=reviews, review_bars=extras) == recorded
    assert latest_review(signal_id, snapshot=snapshot, directory=reviews) == recorded
    offline = reviewed_example(signal_id, archive_directory=signals, feedback_directory=reviews)
    assert offline["frozen_bars"] == snapshot["bars"]
    assert offline["review_bars"] == [*snapshot["bars"], *recorded["retrospective_bars"]]
    assert offline["review_context"] == "RETROSPECTIVE_CLOSED_BARS"
    assert offline["review_as_of_ms"] == 1_200_000
    assert offline["corrected_boundaries"][0]["anchors"][-1]["bar_open_time_ms"] == 1_200_000
    assert snapshot["bars"][-1]["open_time_ms"] == 600_000
    assert len(list(reviews.rglob("*.json"))) == 1

    with pytest.raises(ValueError, match="retrospective_context_hash_conflict"):
        record_review({**payload, "context_bars_sha256": "0" * 64},
                      snapshot, directory=reviews, review_bars=extras)
    with pytest.raises(ValueError):
        record_review(payload, snapshot, directory=reviews)
    path, = reviews.rglob("*.json")
    stored = json.loads(path.read_text())
    stored["retrospective_bars"][0]["high"] = 999
    path.write_text(json.dumps(stored))
    with pytest.raises(GeometryExportError):
        reviewed_example(signal_id, archive_directory=signals, feedback_directory=reviews)


def test_legacy_correction_stays_source_time_only(tmp_path):
    snap = _snapshot("source-original:" + "c" * 24)
    lines = [{"id": line["boundary_id"], "type": line["kind"], "anchors": [
        dict(anchor) for anchor in line["anchors"]]}
        for line in snap["boundaries"]]
    lines[0]["anchors"][1]["price"] = 12.5
    payload = {
        "schema_version": 1, "signal_id": snap["signal_id"],
        "snapshot_revision": source_revision(snap),
        "bars_sha256": bars_digest(snap), "label": "GEOMETRY_CORRECTED",
        "corrected_boundaries": lines, "idempotency_key": "legacy-test-feedback-1234",
    }
    saved = record_review(payload, snap, directory=tmp_path)
    assert "retrospective_bars" not in saved and "context_as_of_ms" not in saved["submission"]
    assert latest_review(snap["signal_id"], snapshot=snap, directory=tmp_path) == saved


def test_trade_chart_other_timeframe_is_real_closed_ohlc_and_bounded():
    snap = _snapshot("trade-frame:" + "d" * 24)
    frozen = json.dumps(snap, sort_keys=True)
    last = snap["bars"][-1]["open_time_ms"]
    minute = 60_000
    after = last - 2 * minute
    current = last + 30 * minute
    observed = []

    class FakeResponse:
        def __init__(self, rows):
            self.rows = rows

        def raise_for_status(self):
            pass

        def json(self):
            return {"retCode": 0, "result": {"list": self.rows}}

    class FakeHttp:
        def __init__(self, *, gap=False):
            self.gap = gap

        def get(self, url, *, params, timeout):
            observed.append(params)
            assert url.endswith("/v5/market/kline")
            assert params["symbol"] == snap["symbol"]
            assert params["interval"] == "1"
            assert params["start"] == after + minute
            assert params["limit"] == 20 and timeout <= 10
            rows = [
                [str(after + n * minute + (minute if self.gap and n == 8 else 0)),
                 "10", "11", "9", "10"]
                for n in range(params["limit"], 0, -1)
            ]
            return FakeResponse(rows)

    cutoff, bars = fetch_closed_trade_timeframe(
        snap, interval="1", after_ms=after, session=FakeHttp(), now_ms=current,
    )
    assert len(bars) == 20 and bars[0]["open_time_ms"] == after + minute
    assert cutoff == after + 20 * minute
    assert json.dumps(snap, sort_keys=True) == frozen
    assert len(observed) == 1
    with pytest.raises(RetrospectiveBarsError, match="invalid_retrospective_ohlc"):
        fetch_closed_trade_timeframe(
            snap, interval="1", after_ms=after, session=FakeHttp(gap=True),
            now_ms=current,
        )
    with pytest.raises(RetrospectiveBarsError, match="unsupported_trade_timeframe"):
        fetch_closed_trade_timeframe(snap, interval="3", after_ms=after, now_ms=current)
    with pytest.raises(RetrospectiveBarsError, match="invalid_retrospective_cutoff"):
        fetch_closed_trade_timeframe(snap, interval="1", after_ms=after + 1, now_ms=current)
    with pytest.raises(RetrospectiveBarsError, match="no_new_closed_retrospective_bars"):
        fetch_closed_trade_timeframe(
            snap, interval="1", after_ms=current - minute, now_ms=current,
        )


def test_preceding_editor_history_reuses_exact_identity_and_never_mutates_source():
    snap = _snapshot("source-original:" + "e" * 24)
    period = 300_000
    shift = 1200 * period
    for bar in snap["bars"]:
        bar["open_time_ms"] += shift
    for boundary in snap["boundaries"]:
        for anchor in boundary["anchors"]:
            anchor["bar_open_time_ms"] += shift
    frozen = json.dumps(snap, sort_keys=True)
    first = snap["bars"][0]["open_time_ms"]
    current = snap["bars"][-1]["open_time_ms"] + period
    calls = []

    class FakeResponse:
        def __init__(self, value):
            self.value = value

        def raise_for_status(self):
            pass

        def json(self):
            return self.value

    class FakeHttp:
        def __init__(self, *, flaw=None):
            self.flaw = flaw

        def get(self, url, *, params, timeout):
            calls.append(params)
            assert url.endswith("/v5/market/kline")
            assert params["symbol"] == snap["symbol"]
            assert params["interval"] == "5" and params["category"] == "linear"
            assert params["end"] == first - period
            assert params["limit"] <= 1000 and timeout <= 10
            rows = [
                [str(params["end"] - n * period), "10", "11", "9", "10"]
                for n in range(params["limit"])
            ]
            if self.flaw == "gap":
                rows[-1][0] = rows[-2][0]
            if self.flaw == "incomplete":
                rows.pop()
            if self.flaw == "invalid":
                rows[0][2] = "1"
            return FakeResponse({"retCode": 0, "result": {
                "category": "spot" if self.flaw == "category" else "linear",
                "symbol": "ETHUSDT" if self.flaw == "symbol" else snap["symbol"],
                "list": rows,
            }})

    start, prefix = fetch_closed_prefix(snap, session=FakeHttp(), now_ms=current)
    assert start == first - 100 * period
    assert len(prefix) == 100
    assert prefix[0]["open_time_ms"] == start
    assert prefix[-1]["open_time_ms"] + period == first
    earlier, expanded = fetch_closed_prefix(
        snap, before_ms=start, session=FakeHttp(), now_ms=current,
    )
    assert earlier == first - 200 * period
    assert len(expanded) == 200 and expanded[-100:] == prefix
    assert fetch_closed_prefix(
        snap, from_ms=earlier, session=FakeHttp(), now_ms=current,
    ) == (earlier, expanded)
    assert json.dumps(snap, sort_keys=True) == frozen
    assert len(calls) == 3

    for flaw in ("gap", "incomplete", "invalid", "category", "symbol"):
        with pytest.raises(RetrospectiveBarsError):
            fetch_closed_prefix(snap, session=FakeHttp(flaw=flaw), now_ms=current)
    calls_before = len(calls)
    for kwargs in (
        {"from_ms": first}, {"from_ms": first - 1001 * period},
        {"from_ms": first - period + 1}, {"before_ms": first + period},
        {"from_ms": start, "before_ms": start},
    ):
        with pytest.raises(RetrospectiveBarsError):
            fetch_closed_prefix(snap, session=FakeHttp(), now_ms=current, **kwargs)
    assert len(calls) == calls_before
    assert json.dumps(snap, sort_keys=True) == frozen
