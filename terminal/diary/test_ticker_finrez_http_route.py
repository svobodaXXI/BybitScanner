"""Read-only HTTP contract for the first Finrez screen."""
from __future__ import annotations

import json
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

from terminal.runtime import paper_http_server
from terminal.runtime.paper_http_server import PaperHttpHandler


def _get(url: str) -> tuple[int, dict]:
    try:
        with urlopen(url, timeout=2) as response:
            return response.status, json.load(response)
    except HTTPError as exc:
        return exc.code, json.load(exc)


def test_finrez_route_reuses_attributed_paper_diary_source(tmp_path: Path, monkeypatch):
    source_path = tmp_path / "paper.sqlite3"
    calls = []
    snapshot = object()

    def read_source(path, *, include_wedge_evidence=False):
        calls.append(("source", path, include_wedge_evidence))
        return snapshot

    def project(source, *, account_id, owner, period, now_ms, **range_args):
        calls.append(("project", source, account_id, owner, period))
        if period == "CUSTOM":
            assert range_args == {"date_from": "2020-01-02", "date_to": "2020-01-04"}
        else:
            assert range_args == {}
        assert isinstance(now_ms, int) and now_ms > 0
        return {
            "account_id": "paper", "owner": owner, "period": period,
            "source_revision": 9, "period_start_ms": 0, "as_of_ms": now_ms,
            "source": "PAPER_EXECUTIONS_ATTRIBUTED",
            "pnl_basis": "REALIZED_PRICE_MINUS_EXECUTION_FEES",
            "tickers": [{"symbol": "BTCUSDT", "pnl_usdt": "2.5", "trade_count": 2}],
            "manual_interventions": [],
        }

    monkeypatch.setattr(paper_http_server, "load_paper_source_snapshot", read_source)
    monkeypatch.setattr(paper_http_server, "project_paper_ticker_pnl", project)
    # This narrow route fixture does not model episode/fill evidence.
    monkeypatch.setattr(paper_http_server, "attach_verified_entry_notional_returns", lambda snapshot, report: report)
    monkeypatch.setattr(paper_http_server, "attach_verified_episode_patterns", lambda snapshot, report, **kwargs: report)
    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.diary_source_db_path = source_path
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        root = f"http://{host}:{port}/api/diary/ticker-finrez"
        for period in ("TODAY", "DAY", "WEEK", "MONTH", "YEAR", "ALL"):
            status, payload = _get(root + f"?account_id=paper&owner=ROBOT&period={period}")
            assert status == 200
            assert payload["ok"] is True
            assert payload["owner"] == "ROBOT"
            assert payload["period"] == period
            assert payload["tickers"][0]["pnl_usdt"] == "2.5"
            assert payload["manual_interventions"] == []

        assert calls[0] == ("source", source_path, True)
        assert calls[1] == ("project", snapshot, "paper", "ROBOT", "TODAY")
        for query in (
            "", "?account_id=paper&owner=ROBOT",
            "?account_id=paper&owner=ROBOT&period=INVALID",
            "?account_id=paper&owner=ROBOT&period=ALL&owner=MANUAL",
            "?account_id=paper&owner=ROBOT&period=ALL&extra=1",
        ):
            status, payload = _get(root + query)
            assert (status, payload["error"]) == (400, "finrez_scope_required")
        status, payload = _get(root + "?account_id=bybit-main&owner=ROBOT&period=TODAY")
        assert (status, payload["error"]) == (404, "finrez_scope_unavailable")
        assert len(calls) == 12  # invalid/cross-account requests never read the ledger
        custom = "?account_id=paper&owner=ROBOT&period=CUSTOM"
        for suffix in ("", "&date_from=2020-01-02", "&date_from=2020-01-02&date_to=2020-01-01",
                       "&date_from=2020-01-02&date_to=9999-12-31"):
            assert _get(root + custom + suffix)[0] == 400
        assert _get(root + "?account_id=paper&owner=ROBOT&period=ALL&date_from=2020-01-02")[0] == 400
        assert len(calls) == 12
        status, payload = _get(root + custom + "&date_from=2020-01-02&date_to=2020-01-04")
        assert status == 200 and payload["period"] == "CUSTOM"
        assert len(calls) == 14
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)



def test_finrez_verified_signal_separate_from_setup_context(tmp_path: Path, monkeypatch):
    source = tmp_path / "paper.sqlite3"
    calls = []
    def read(path, *, include_wedge_evidence=False):
        calls.append(include_wedge_evidence)
        return object()
    def project(s, *, account_id, owner, period, now_ms):
        return {
            "account_id": account_id, "owner": owner, "period": period,
            "source_revision": 5, "tickers": [{"symbol": "BTCUSDT", "pnl_usdt": "2"}],
            "closed_episodes": [{
                "trade_episode_id": "te_" + "a" * 24, "pnl_usdt": "2",
                "cohort": owner, "setup_context": {"status": "NO_EXACT_EPISODE_LINK"},
            }],
        }
    def attach(s, report):
        if report["owner"] != "ROBOT":
            return report
        rows = [{**row, "verified_signal": {
            "trade_episode_id": row["trade_episode_id"], "source_revision": 5,
            "candidate_id": "candidate", "pattern": "Falling Wedge",
            "source_timeframe": "M5", "status": "PROVEN",
            "provenance": "DURABLE_ROBOT_TRADE_METADATA_NOT_ORIGINAL_GEOMETRY",
        }} for row in report["closed_episodes"]]
        return {**report, "closed_episodes": rows}
    monkeypatch.setattr(paper_http_server, "load_paper_source_snapshot", read)
    monkeypatch.setattr(paper_http_server, "project_paper_ticker_pnl", project)
    monkeypatch.setattr(paper_http_server, "attach_verified_entry_notional_returns", lambda s, r: r)
    monkeypatch.setattr(paper_http_server, "attach_verified_episode_patterns", lambda s, r, **k: r)
    monkeypatch.setattr(paper_http_server, "attach_verified_wedge_signals", attach)
    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.diary_source_db_path = source
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        root = f"http://127.0.0.1:{server.server_address[1]}/api/diary/ticker-finrez"
        q = "?account_id=paper&owner=ROBOT&period=ALL"
        status, result = _get(root + q)
        assert status == 200 and result["ok"]
        row = result["closed_episodes"][0]
        assert row["verified_signal"]["pattern"] == "Falling Wedge"
        assert row["setup_context"] == {"status": "NO_EXACT_EPISODE_LINK"}
        assert result["tickers"][0]["pnl_usdt"] == "2"
        status, result = _get(root + q.replace("owner=ROBOT", "owner=MANUAL"))
        assert status == 200
        assert "verified_signal" not in result["closed_episodes"][0]
        assert calls == [True, False]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

def test_finrez_route_does_not_fabricate_zero_when_paper_source_is_missing(tmp_path: Path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.diary_source_db_path = tmp_path / "missing.sqlite3"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        status, payload = _get(
            f"http://{host}:{port}/api/diary/ticker-finrez?account_id=paper&owner=ROBOT&period=TODAY"
        )
        assert (status, payload["error"]) == (503, "finrez_evidence_unavailable")
        assert not server.diary_source_db_path.exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_episode_facts_route_rejects_invalid_scope_and_exports_only_one_selected_episode(
    tmp_path: Path, monkeypatch,
):
    from terminal.diary.ticker_finrez import EpisodeFactsNotFound, EpisodeFactsSourceChanged

    source = tmp_path / "missing-paper.sqlite3"
    calls = []
    snapshot = object()
    episode_id = "te_" + "a" * 24
    absent_id = "te_" + "b" * 24

    def read_source(path, *, include_wedge_evidence=False, include_optional_campaign_evidence=False):
        assert include_wedge_evidence is True and include_optional_campaign_evidence is True
        calls.append(("source", path))
        return snapshot

    def project(source_snapshot, *, account_id, owner, trade_episode_id, source_revision, now_ms):
        calls.append(("project", account_id, owner, trade_episode_id, source_revision))
        assert source_snapshot is snapshot
        assert now_ms > 0
        if source_revision == 8:
            raise EpisodeFactsSourceChanged("revision_changed")
        if trade_episode_id == absent_id:
            raise EpisodeFactsNotFound("not_in_controller_scope")
        return {
            "schema": "BYBITSCANNER_CLOSED_EPISODE_FACTS_V1",
            "namespace": "PAPER_READ_ONLY", "source_revision": source_revision,
            "trade_episode_id": trade_episode_id, "symbol": "BTCUSDT",
            "side": "LONG", "opened_at_ms": 1000,
            "replay_evidence": "EXECUTION_FACTS_ONLY_NO_DECISIONS_OR_CANDLES",
            "execution_allocations": [{"controller": "ROBOT"}],
        }

    monkeypatch.setattr(paper_http_server, "load_paper_source_snapshot", read_source)
    monkeypatch.setattr(paper_http_server, "project_paper_closed_episode_facts", project)
    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.diary_source_db_path = source
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        root = f"http://127.0.0.1:{server.server_address[1]}/api/diary/episode-facts"
        prefix = f"?account_id=paper&owner=ROBOT&trade_episode_id={episode_id}"
        for query, expected in [
            ("", 400),
            ("?account_id=paper&owner=ROBOT", 400),
            (prefix + "&source_revision=0", 400),
            (prefix + "&source_revision=01", 400),
            ("?account_id=paper&owner=ROBOT&trade_episode_id=bad&source_revision=9", 400),
            (prefix + "&source_revision=9&source_revision=8", 400),
            (prefix.replace("account_id=paper", "account_id=bybit-main") + "&source_revision=9", 404),
        ]:
            status, _ = _get(root + query)
            assert status == expected
        assert calls == []  # Bad scopes never access PAPER source.

        status, payload = _get(root + prefix + "&source_revision=9")
        assert status == 200
        assert payload["ok"] is True
        assert payload["trade_episode_id"] == episode_id
        assert payload["replay_evidence"] == "EXECUTION_FACTS_ONLY_NO_DECISIONS_OR_CANDLES"
        assert payload["setup_context"]["status"] == "D2_STORE_ABSENT"
        assert calls == [("source", source), ("project", "paper", "ROBOT", episode_id, 9)]

        status, payload = _get(root + prefix + "&source_revision=8")
        assert (status, payload["error"]) == (409, "episode_facts_source_changed")
        status, payload = _get(root +
            f"?account_id=paper&owner=ROBOT&trade_episode_id={absent_id}&source_revision=9")
        assert (status, payload["error"]) == (404, "episode_not_in_scope")
        assert not source.exists()  # No PAPER DB created or modified.
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)





def test_episode_market_window_uses_real_closed_candles_and_rejects_wrong_symbol():
    from retrospective_signal_bars import RetrospectiveBarsError, fetch_closed_episode_market_window
    import pytest
    period = 60_000
    opened = 1_800_000_000_000
    closed = opened + 5 * period + 1
    now = closed + 20 * period

    class Session:
        wrong_symbol = False
        gap = False
        def get(self, url, *, params, timeout):
            assert url == "https://api.bybit.com/v5/market/kline"
            assert params["category"] == "linear" and params["symbol"] == "BTCUSDT"
            assert params["interval"] == "1"
            assert params["start"] == opened - 8 * period
            assert params["end"] == opened + 13 * period
            assert params["limit"] == 22
            rows = [[str(params["start"] + i * period), "100", "102", "99", "101"]
                    for i in range(params["limit"])]
            if self.gap:
                rows[0][0] = rows[1][0]
            payload = {"retCode": 0, "result": {"category": "linear",
                       "symbol": "ETHUSDT" if self.wrong_symbol else "BTCUSDT",
                       "list": list(reversed(rows))}}
            return type("Response", (), {"raise_for_status": lambda self: None,
                                        "json": lambda self: payload})()

    session = Session()
    args = dict(symbol="BTCUSDT", opened_at_ms=opened, closed_at_ms=closed,
                now_ms=now, session=session)
    result = fetch_closed_episode_market_window(**args)
    assert result["complete_through_close"] is True
    assert len(result["bars"]) == 22
    assert result["bars"][0]["open_time_ms"] == opened - 8 * period
    assert result["bars"][-1]["open_time_ms"] == opened + 13 * period
    session.wrong_symbol = True
    with pytest.raises(RetrospectiveBarsError):
        fetch_closed_episode_market_window(**args)
    session.wrong_symbol = False
    session.gap = True
    with pytest.raises(RetrospectiveBarsError):
        fetch_closed_episode_market_window(**args)


def test_episode_market_window_respects_explicit_interval_and_never_substitutes(monkeypatch):
    import pytest
    import retrospective_signal_bars as source

    periods = {"1": 60_000, "5": 300_000, "15": 900_000, "60": 3_600_000,
               "240": 14_400_000, "D": 86_400_000}
    calls = []

    def fetch(*, symbol, interval, after_ms, count, session, require_identity):
        assert symbol == "BTCUSDT" and require_identity
        period = periods[interval]
        calls.append((interval, after_ms, count))
        return after_ms + count * period, [
            {"open_time_ms": after_ms + i * period, "open": 100, "high": 102,
             "low": 99, "close": 101}
            for i in range(1, count + 1)
        ]

    monkeypatch.setattr(source, "_fetch_verified_market_bars", fetch)
    opened = 1_800_000_000_000
    args = dict(symbol="BTCUSDT", opened_at_ms=opened, closed_at_ms=opened + 300_001,
                now_ms=opened + 20 * periods["D"])
    for interval, period in periods.items():
        result = source.fetch_closed_episode_market_window(**args, interval=interval)
        assert result["interval"] == interval == calls[-1][0]
        assert result["complete_through_close"]
        assert result["bars"][0]["open_time_ms"] == (opened // period - 8) * period
        assert len(result["bars"]) <= 500
    # The explicit range is the same absolute interval for every timeframe,
    # rounded only to native candle opens; pages may precede the entire trade.
    start, end = opened - 4 * periods["60"], opened + 2 * periods["60"]
    for interval, period in periods.items():
        first, last = start // period * period, end // period * period
        result = source.fetch_closed_episode_market_window(
            **args, interval=interval, from_ms=first, to_ms=last)
        assert result["range_from_ms"] == first and result["range_to_ms"] == last
        assert result["bars"][0]["open_time_ms"] == first
        assert result["bars"][-1]["open_time_ms"] == last
        assert calls[-1] == (interval, first - period, (last - first) // period + 1)
    earlier = source.fetch_closed_episode_market_window(
        **args, interval="1", from_ms=opened - 120_000, to_ms=opened - 60_000)
    assert not earlier["complete_through_close"]
    before = len(calls)
    for extra in (
        {"interval": "1", "from_ms": opened},
        {"from_ms": opened, "to_ms": opened},
        {"interval": "1", "from_ms": opened + 1, "to_ms": opened + 60_000},
        {"interval": "1", "from_ms": opened, "to_ms": opened - 60_000},
        {"interval": "1", "from_ms": opened, "to_ms": opened + 500 * periods["1"]},
        {"interval": "1", "from_ms": args["now_ms"], "to_ms": args["now_ms"]},
    ):
        with pytest.raises(source.RetrospectiveBarsError):
            source.fetch_closed_episode_market_window(**args, **extra)
    assert len(calls) == before
    with pytest.raises(source.RetrospectiveBarsError, match="unsupported_trade_timeframe"):
        source.fetch_closed_episode_market_window(**args, interval="2")
    long_trade = {**args, "closed_at_ms": opened + 600 * periods["1"]}
    with pytest.raises(source.RetrospectiveBarsError, match="episode_market_window_too_large"):
        source.fetch_closed_episode_market_window(**long_trade, interval="1")
    assert len(calls) == before
    assert source.fetch_closed_episode_market_window(**long_trade)["interval"] == "5"
    partial = source.fetch_closed_episode_market_window(
        **{**args, "now_ms": args["closed_at_ms"]}, interval="D")
    assert not partial["complete_through_close"]
    assert partial["last_open_ms"] + periods["D"] <= args["closed_at_ms"]


def test_episode_candles_route_proves_exact_scope_before_public_read(tmp_path: Path, monkeypatch):
    import retrospective_signal_bars
    from terminal.diary.ticker_finrez import EpisodeFactsNotFound, EpisodeFactsSourceChanged

    episode_id = "te_" + "a" * 24
    calls = []
    identity = {
        "account_id": "paper", "owner": "ROBOT", "trade_episode_id": episode_id,
        "source_revision": 9, "symbol": "BTCUSDT", "side": "LONG",
        "opened_at_ms": 600_000, "closed_at_ms": 900_000,
    }
    def project(snapshot, *, account_id, owner, trade_episode_id, source_revision, now_ms):
        if source_revision != 9:
            raise EpisodeFactsSourceChanged("stale")
        if owner != "ROBOT" or trade_episode_id != episode_id:
            raise EpisodeFactsNotFound("missing")
        return identity

    def fetch(**kwargs):
        calls.append(kwargs)
        if kwargs.get("interval") == "D":
            raise retrospective_signal_bars.RetrospectiveBarsError("episode_market_window_too_large")
        return {"market_source": "BYBIT_PUBLIC_LINEAR_CLOSED_OHLC", "interval": kwargs.get("interval") or "1",
                "bars": [{"open_time_ms": 600_000, "open": 100, "high": 101, "low": 99, "close": 100}],
                "last_open_ms": 600_000, "complete_through_close": False}

    def read_market_source(path, *, include_wedge_evidence=False):
        assert include_wedge_evidence is False
        return object()

    monkeypatch.setattr(paper_http_server, "load_paper_source_snapshot", read_market_source)
    monkeypatch.setattr(paper_http_server, "project_paper_closed_episode_market_locator", project)
    monkeypatch.setattr(retrospective_signal_bars, "fetch_closed_episode_market_window", fetch)
    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.diary_source_db_path = tmp_path / "absent.sqlite3"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        root = f"http://127.0.0.1:{server.server_address[1]}/api/diary/episode-candles"
        query = f"?account_id=paper&owner=ROBOT&trade_episode_id={episode_id}&source_revision=9"
        assert _get(root + query + "&symbol=ETHUSDT")[0] == 400
        for invalid in ("&interval=", "&interval=2", "&interval=1&interval=5"):
            assert _get(root + query + invalid)[0] == 400
        assert _get(root.replace("episode-candles", "episode-facts") + query + "&interval=5")[0] == 400
        assert _get(root + query.replace("source_revision=9", "source_revision=8") + "&interval=5")[0] == 409
        assert _get(root + query.replace("owner=ROBOT", "owner=MANUAL"))[0] == 404
        assert _get(root + query.replace("account_id=paper", "account_id=bybit-main"))[0] == 404
        for invalid in ("&from_ms=0", "&interval=1&from_ms=0",
                        "&interval=1&to_ms=600000",
                        "&interval=1&from_ms=-1&to_ms=600000",
                        "&interval=1&from_ms=0&from_ms=1&to_ms=600000",
                        "&interval=1&from_ms=00000000000000000&to_ms=600000"):
            assert _get(root + query + invalid)[0] == 400
        assert _get(root.replace("episode-candles", "episode-facts") + query
                    + "&interval=1&from_ms=0&to_ms=600000")[0] == 400
        assert _get(root + query.replace("source_revision=9", "source_revision=8")
                    + "&interval=1&from_ms=0&to_ms=600000")[0] == 409
        assert calls == []
        status, payload = _get(root + query)
        assert status == 200
        assert payload["schema"] == "BYBITSCANNER_CLOSED_EPISODE_MARKET_V1"
        assert payload["trade_episode_id"] == episode_id
        assert payload["market_source"] == "BYBIT_PUBLIC_LINEAR_CLOSED_OHLC"
        assert len(calls) == 1
        assert calls[0]["symbol"] == "BTCUSDT"
        assert calls[0]["opened_at_ms"] == 600_000
        assert calls[0]["closed_at_ms"] == 900_000
        assert calls[0]["interval"] is None
        status, payload = _get(root + query + "&interval=240")
        assert status == 200 and payload["interval"] == "240"
        assert calls[-1]["interval"] == "240"
        status, payload = _get(root + query + "&interval=D")
        assert status == 422 and payload["error"] == "episode_market_window_too_large"
        assert calls[-1]["interval"] == "D"
        assert len(calls) == 3
        status, payload = _get(root + query + "&interval=1&from_ms=0&to_ms=600000")
        assert status == 200
        assert calls[-1]["interval"] == "1"
        assert calls[-1]["from_ms"] == 0 and calls[-1]["to_ms"] == 600_000
        assert not server.diary_source_db_path.exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_campaign_lineage_route_requires_exact_scope_and_refuses_unproven_history(
    tmp_path: Path, monkeypatch,
):
    from terminal.diary.campaign_lineage import CampaignLineageUnproven

    source = tmp_path / "missing-paper.sqlite3"
    calls = []
    episode = "te_" + "a" * 24

    def read_source(path, *, include_campaign_evidence=False, include_wedge_evidence=False):
        assert path == source and include_campaign_evidence is True
        assert include_wedge_evidence is True
        calls.append("read")
        return object()

    def project(snapshot, *, account_id, owner, trade_episode_id, source_revision):
        assert account_id == "paper" and owner == "ROBOT"
        assert trade_episode_id == episode
        calls.append(("project", source_revision))
        if source_revision == 7:
            raise CampaignLineageUnproven("no_exact_entry_owner")
        return {
            "schema": "BYBITSCANNER_PAPER_CAMPAIGN_LINEAGE_V1",
            "namespace": "PAPER_READ_ONLY",
            "account_id": account_id,
            "source_revision": source_revision,
            "campaign_id": "camp-proven",
            "trade_episodes": [{"trade_episode_id": episode}],
        }

    monkeypatch.setattr(paper_http_server, "load_paper_source_snapshot", read_source)
    monkeypatch.setattr(paper_http_server, "project_selected_paper_campaign", project)
    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.diary_source_db_path = source
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        root = f"http://127.0.0.1:{server.server_address[1]}/api/diary/campaign-lineage"
        valid = f"?account_id=paper&owner=ROBOT&trade_episode_id={episode}"
        for query, expected in [
            ("", 400),
            (valid + "&source_revision=0", 400),
            (valid + "&source_revision=01", 400),
            (valid + "&source_revision=8&source_revision=9", 400),
            (valid.replace("account_id=paper", "account_id=main") + "&source_revision=8", 404),
            (valid.replace("owner=ROBOT", "owner=MANUAL") + "&source_revision=8", 404),
        ]:
            status, _ = _get(root + query)
            assert status == expected
        assert not calls  # invalid identities never reach the PAPER reader.
        status, result = _get(root + valid + "&source_revision=8")
        assert status == 200 and result["campaign_id"] == "camp-proven"
        assert result["schema"] == "BYBITSCANNER_PAPER_CAMPAIGN_LINEAGE_V1"
        status, result = _get(root + valid + "&source_revision=7")
        assert (status, result["error"]) == (409, "campaign_lineage_unproven")
        assert calls == ["read", ("project", 8), "read", ("project", 7)]
        assert not source.exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)



def test_wedge_lineage_api_requires_exact_scope_and_revision(tmp_path: Path, monkeypatch):
    from terminal.diary.wedge_lineage import WedgeLineageUnproven

    source = tmp_path / "missing-paper.sqlite3"
    episode = "te_" + "b" * 24
    calls = []

    def read(path, *, include_wedge_evidence=False):
        assert path == source and include_wedge_evidence is True
        calls.append("read")
        return object()

    def project(snapshot, *, account_id, owner, trade_episode_id, source_revision):
        calls.append(("project", source_revision))
        assert account_id == "paper" and owner == "ROBOT"
        assert trade_episode_id == episode
        if source_revision != 8:
            raise WedgeLineageUnproven("wedge_paper_robot_revision_required")
        return {
            "schema": "BYBITSCANNER_PAPER_WEDGE_LINEAGE_V1",
            "namespace": "PAPER_READ_ONLY",
            "trade_episode_id": trade_episode_id,
            "source_revision": source_revision,
            "candidate_id": "candidate-123",
            "signal_pattern": "Falling Wedge",
        }

    monkeypatch.setattr(paper_http_server, "load_paper_source_snapshot", read)
    monkeypatch.setattr(paper_http_server, "project_selected_paper_wedge", project)
    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.diary_source_db_path = source
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        root = f"http://127.0.0.1:{server.server_address[1]}/api/diary/wedge-lineage"
        valid = f"?account_id=paper&owner=ROBOT&trade_episode_id={episode}"
        for query, error, status_code in [
            ("", "wedge_lineage_scope_required", 400),
            (valid + "&source_revision=0", "wedge_lineage_identity_invalid", 400),
            (valid + "&source_revision=01", "wedge_lineage_identity_invalid", 400),
            (valid + "&source_revision=8&source_revision=9", "wedge_lineage_scope_required", 400),
            (valid.replace("owner=ROBOT", "owner=MANUAL") + "&source_revision=8",
             "wedge_lineage_scope_unavailable", 404),
            (valid.replace("account_id=paper", "account_id=main") + "&source_revision=8",
             "wedge_lineage_scope_unavailable", 404),
        ]:
            status, result = _get(root + query)
            assert (status, result["error"]) == (status_code, error)
        assert calls == []
        status, document = _get(root + valid + "&source_revision=8")
        assert status == 200 and document["ok"]
        assert document["candidate_id"] == "candidate-123"
        assert document["signal_pattern"] == "Falling Wedge"
        status, document = _get(root + valid + "&source_revision=7")
        assert (status, document["error"]) == (409, "wedge_lineage_unproven")
        assert calls == ["read", ("project", 8), "read", ("project", 7)]
        assert not source.exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_wedge_lineage_api_missing_exact_candidate_is_unproven(tmp_path: Path, monkeypatch):
    from terminal.diary.wedge_lineage import WedgeLineageUnproven
    source = tmp_path / "missing.sqlite3"
    episode = "te_" + "c" * 24
    def reader(path, *, include_wedge_evidence=False):
        assert include_wedge_evidence is True
        return object()
    def projector(snapshot, **kwargs):
        raise WedgeLineageUnproven("wedge_candidate_order_ambiguous")
    monkeypatch.setattr(paper_http_server, "load_paper_source_snapshot", reader)
    monkeypatch.setattr(paper_http_server, "project_selected_paper_wedge", projector)
    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.diary_source_db_path = source
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = (f"http://127.0.0.1:{server.server_address[1]}/api/diary/wedge-lineage"
               f"?account_id=paper&owner=ROBOT&trade_episode_id={episode}&source_revision=8")
        status, result = _get(url)
        assert (status, result["error"]) == (409, "wedge_lineage_unproven")
        assert not source.exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

def test_simulator_bridge_http_contract_has_no_trading_runtime_dependency():
    """Exercise real handler, not just relay helpers, with a loopback test server."""
    import json
    import threading
    from http.server import ThreadingHTTPServer
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen

    from terminal.diary.simulator_launch_relay import SimulatorLaunchRelay
    from terminal.runtime.paper_http_server import PaperHttpHandler

    episode = "te_" + "a" * 24
    secret = "A" * 64
    origin = "https://statistics.example.test"
    relay = SimulatorLaunchRelay(origin=origin, devices={"owner-pc": secret})
    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.simulator_launch_relay = relay
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def request(path, *, body=None, token="", request_origin=""):
        headers = {}
        if token:
            headers["X-BybitScanner-Simulator-Device-Token"] = token
        if request_origin:
            headers["Origin"] = request_origin
            headers["Sec-Fetch-Site"] = "same-origin"
        if body is not None:
            headers["Content-Type"] = "application/json"
        url = f"http://127.0.0.1:{server.server_address[1]}{path}"
        req = Request(url, data=(json.dumps(body).encode() if body is not None else None),
                      headers=headers)
        try:
            with urlopen(req, timeout=3) as response:
                return response.status, json.load(response)
        except HTTPError as exc:
            return exc.code, json.load(exc)

    try:
        url = "/api/diary/simulator-bridge/"
        for malformed in (
            "poll?device_id=owner-pc",
            "poll?device_id=owner-pc&viewer_running=yes",
            "poll?device_id=owner-pc&viewer_running=0&extra=1",
            "poll?device_id=owner-pc&viewer_running=0&viewer_running=1",
        ):
            assert request(url + malformed, token=secret)[0] == 400
        assert request(url + "poll?device_id=owner-pc&viewer_running=0")[0] == 403
        assert request(url + "poll?device_id=owner-pc&viewer_running=0", token=secret)[1]["state"] == "IDLE"
        assert request(url + "request", body={"episode_id": episode},
                       request_origin="https://attacker.test")[0] == 403
        # Owner-authenticated /pair never exposes a trading credential and
        # never creates a device slot when the existing config is absent.
        assert request(url + "pair", body={"device_id": "owner-pc"},
                       request_origin="https://evil.test")[0] == 403
        assert request(url + "pair", body={"device_id": "unconfigured"},
                       request_origin=origin)[0] == 503
        code, pairing = request(url + "pair", body={"device_id": "owner-pc"},
                                request_origin=origin)
        assert code == 200 and pairing["token"] == secret
        assert pairing["device_id"] == "owner-pc"
        assert request(url + "pair", body={"device_id": "owner-pc", "cmd": "run"},
                       request_origin=origin)[0] == 400
        code, queued = request(url + "request", body={"episode_id": episode},
                               request_origin=origin)
        assert code == 200 and queued["state"] == "QUEUED"
        code, job = request(url + "poll?device_id=owner-pc&viewer_running=0", token=secret)
        assert code == 200 and job["episode_id"] == episode
        assert job["request_id"] == queued["request_id"]
        assert request(url + "ack", body={
            "device_id": "owner-pc", "request_id": job["request_id"], "launched": True,
        })[0] == 403
        assert request(url + "ack", body={
            "device_id": "owner-pc", "request_id": job["request_id"], "launched": True,
        }, token=secret)[1]["state"] == "LAUNCHED"
        code, status = request(url + "status", body={"request_id": queued["request_id"]},
                               request_origin=origin)
        assert code == 200 and status["state"] == "LAUNCHED"
        assert request(url + "poll?device_id=owner-pc&viewer_running=0", token=secret)[1]["state"] == "IDLE"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


