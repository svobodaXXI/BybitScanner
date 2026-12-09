"""Isolated Editor feedback HTTP round-trip; no PAPER runtime or trading DB."""
import json
import threading
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

import signal_archive
from geometry_feedback_store import bars_digest, source_revision
from terminal.runtime.paper_http_server import PaperHttpHandler


@pytest.fixture()
def source():
    return {
        "schema_version": 1,
        "signal_id": "source:TESTUSDT:5:abc",
        "symbol": "TESTUSDT",
        "timeframe": "5",
        "bars": [
            {"open_time_ms": 1000, "open": 10, "high": 14, "low": 9, "close": 12},
            {"open_time_ms": 301000, "open": 12, "high": 15, "low": 10, "close": 11},
        ],
        "boundaries": [
            {"boundary_id": "upper", "kind": "ray", "anchors": [
                {"bar_open_time_ms": 1000, "price": 13},
                {"bar_open_time_ms": 301000, "price": 14},
            ]},
            {"boundary_id": "lower", "kind": "ray", "anchors": [
                {"bar_open_time_ms": 1000, "price": 9},
                {"bar_open_time_ms": 301000, "price": 11},
            ]},
        ],
    }


def test_geometry_feedback_owner_route_roundtrip_without_paper_db(monkeypatch, tmp_path, source):
    monkeypatch.setenv("BYBITSCANNER_GEOMETRY_FEEDBACK_DIR", str(tmp_path))
    monkeypatch.setattr(
        signal_archive, "load_frozen_signal_geometry",
        lambda signal_id: source if signal_id == source["signal_id"] else None,
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    signal_url = url + "/api/workspace/signal-geometry?signal_id=" + source["signal_id"]
    try:
        with urlopen(signal_url, timeout=3) as reply:
            original = json.load(reply)
        assert original["ok"] is True
        assert original["snapshot"] == source
        assert original["snapshot_revision"] == source_revision(source)
        assert original["bars_sha256"] == bars_digest(source)
        assert original["latest_review"] is None

        body = {
            "schema_version": 1, "signal_id": source["signal_id"],
            "snapshot_revision": original["snapshot_revision"],
            "bars_sha256": original["bars_sha256"],
            "label": "GEOMETRY_CORRECTED",
            "idempotency_key": "review-http-test-token-1234567",
            "note": "Исправил верхний луч",
            "corrected_boundaries": [
                {"id": "upper", "type": "ray", "anchors": [
                    {"bar_open_time_ms": 1000, "price": 12.5},
                    {"bar_open_time_ms": 301000, "price": 14},
                ]},
                {"id": "lower", "type": "ray", "anchors": [
                    {"bar_open_time_ms": 1000, "price": 9},
                    {"bar_open_time_ms": 301000, "price": 11},
                ]},
            ],
        }

        def send(payload):
            req = Request(
                url + "/api/workspace/geometry-feedback",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=3) as response:
                return json.load(response)

        recorded = send(body)
        assert recorded["ok"] is True
        assert recorded["review"]["submission"]["corrected_boundaries"][0]["anchors"][0]["price"] == 12.5
        assert send(body)["review"]["review_id"] == recorded["review"]["review_id"]
        with urlopen(signal_url, timeout=3) as reply:
            reopened = json.load(reply)
        assert reopened["latest_review"]["review_id"] == recorded["review"]["review_id"]
        assert reopened["snapshot"]["boundaries"][0]["anchors"][0]["price"] == 13

        with pytest.raises(HTTPError) as error:
            send({**body, "bars_sha256": "0" * 64})
        assert error.value.code == 409
        unchanged = json.loads(json.dumps(body))
        unchanged["corrected_boundaries"][0]["anchors"][0]["price"] = 13
        with pytest.raises(HTTPError) as no_change:
            send(unchanged)
        assert no_change.value.code == 400
        assert len(list(tmp_path.rglob("*.json"))) == 1
    finally:
        server.shutdown()
        worker.join(timeout=3)
        server.server_close()


def test_editor_continuation_uses_last_revealed_candle(monkeypatch, source):
    import retrospective_signal_bars
    import signal_archive

    seen = []
    monkeypatch.setattr(signal_archive, "load_frozen_signal_geometry",
                        lambda signal_id: source if signal_id == source["signal_id"] else None)

    def fetch(snapshot, *, after_ms=None):
        assert snapshot is source
        seen.append(after_ms)
        return 601000, [
            {"open_time_ms": 601000, "open": 11.0, "high": 12.0,
             "low": 10.0, "close": 11.0}
        ]

    monkeypatch.setattr(retrospective_signal_bars, "fetch_closed_extension", fetch)
    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    url = (f"http://127.0.0.1:{server.server_address[1]}"
           "/api/workspace/signal-geometry/continuation?signal_id=" + source["signal_id"])
    try:
        with urlopen(url, timeout=3) as response:
            assert json.load(response)["as_of_ms"] == 601000
        with urlopen(url + "&after_ms=601000", timeout=3) as response:
            assert json.load(response)["ok"] is True
        assert seen == [None, 601000]
        with pytest.raises(HTTPError) as exc:
            urlopen(url + "&after_ms=invalid", timeout=3)
        assert exc.value.code == 400
    finally:
        server.shutdown()
        worker.join(timeout=3)
        server.server_close()



@pytest.mark.parametrize(("origin", "label", "role"), (
    ({"level_id": "upper", "source": "swing_zone", "pattern": None,
      "retest_confirmed": False}, "Горизонтальный зеркальный уровень", "Смена роли не подтверждена"),
    ({"level_id": "upper", "source": "pattern_boundary", "pattern": "Rising Wedge",
      "retest_confirmed": False}, "Граница паттерна · Rising Wedge", None),
    (None, "Источник не подтверждён", None),
))
def test_editor_mirror_origin_is_separate_from_review_pattern(monkeypatch, tmp_path, source, origin, label, role):
    source["signal_id"] = "mirror-origin:abc"
    if origin is not None:
        source["mirror_origin"] = origin
    monkeypatch.setenv("BYBITSCANNER_GEOMETRY_FEEDBACK_DIR", str(tmp_path))
    monkeypatch.setattr(signal_archive, "load_frozen_signal_geometry", lambda _: source)
    monkeypatch.setattr(signal_archive, "load_original_signal", lambda _: {"pattern": "Rising Wedge"})
    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with urlopen(f"http://127.0.0.1:{server.server_address[1]}/api/workspace/signal-geometry?signal_id=mirror-origin:abc", timeout=3) as reply:
            result = json.load(reply)
        assert result["original_pattern"] == "Rising Wedge"
        assert result["mirror_origin_label"] == label
        assert result["mirror_role_label"] == role
        assert result["snapshot"] == source
        assert result["snapshot_revision"] == source_revision(source)
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


def test_editor_preceding_requires_exact_revision_before_market_read(monkeypatch, source):
    import retrospective_signal_bars

    seen = []
    prefix = [{"open_time_ms": 0, "open": 10.0, "high": 12.0,
               "low": 9.0, "close": 11.0}]
    monkeypatch.setattr(signal_archive, "load_frozen_signal_geometry",
                        lambda signal_id: source if signal_id == source["signal_id"] else None)

    def fetch(snapshot, *, before_ms=None, from_ms=None):
        assert snapshot is source
        seen.append((before_ms, from_ms))
        return 0, prefix

    monkeypatch.setattr(retrospective_signal_bars, "fetch_closed_prefix", fetch)
    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    base = (f"http://127.0.0.1:{server.server_address[1]}"
            "/api/workspace/signal-geometry/preceding?signal_id=")
    revision = source_revision(source)
    url = base + source["signal_id"] + "&source_revision=" + revision
    try:
        for bad, status in (
            (base + source["signal_id"], 400),
            (url + "&before_ms=", 400),
            (url + "&before_ms=1&before_ms=2", 400),
            (url + "&from_ms=0&before_ms=1000", 400),
            (url + "&from_ms=invalid", 400),
            (base + "absent&source_revision=" + revision, 404),
            (base + source["signal_id"] + "&source_revision=" + "0" * 64, 409),
        ):
            with pytest.raises(HTTPError) as exc:
                urlopen(bad, timeout=3)
            assert exc.value.code == status
        assert seen == []
        with urlopen(url, timeout=3) as reply:
            result = json.load(reply)
        assert result == {
            "ok": True, "signal_id": source["signal_id"], "source_revision": revision,
            "symbol": source["symbol"], "timeframe": source["timeframe"],
            "from_ms": 0, "bars": prefix,
            "bars_sha256": retrospective_signal_bars.extension_digest(prefix),
        }
        with urlopen(url + "&before_ms=1000", timeout=3) as reply:
            assert json.load(reply)["ok"] is True
        with urlopen(url + "&from_ms=0", timeout=3) as reply:
            assert json.load(reply) == result
        assert seen == [(None, None), (1000, None), (None, 0)]
        assert source_revision(source) == revision
    finally:
        server.shutdown()
        worker.join(timeout=3)
        server.server_close()
