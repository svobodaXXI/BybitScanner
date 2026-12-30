import json
import os
import socket
import sys
import tempfile
import threading
import time
import urllib.request
import urllib.error
from dataclasses import replace
from decimal import Decimal
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest

from terminal.domain.models import (
    Category, OrderId, OrderSide, Price, Quantity, Symbol, TradingAccountId,
)
from terminal.exchange.events import InstrumentSnapshot
from terminal.market_data.hub import MarketDataHub, SymbolContext
from terminal.market_data.models import BookHealth, NormalizedOrderBook, PriceLevel
from terminal.market_data.workspace_errors import WorkspaceCandidateNotReady
from terminal.runtime.paper_http_server import (
    BYBIT_WEBSOCKET_CONNECT_TIMEOUT,
    PaperHttpHandler,
    MarketDataSession,
    PublicKlineBuffer,
    PublicOrderBookBuffer,
    PublicTradeBuffer,
    PublicTradeKlineBuffer,
    ProtectionIngressOverflow,
    RobotProtectionCoverageManager,
    SerializedPaperRuntime,
    WorkspaceMarketDataManager,
    configure_bybit_proxy_environment,
    create_bybit_rest_session,
    create_bybit_websocket_connection,
    validate_bybit_proxy,
)
from terminal.runtime.paper_runtime import PaperRuntime
from terminal.exchange.bybit_account_validation import ValidatedBybitAccount
from terminal.exchange.bybit_account_validation import AccountValidationError
from terminal.persistence.credential_store import CredentialStoreError, DpapiCredentialStore
from terminal.persistence.live_account_store import LiveAccountProjectionStore



def test_duplicate_backend_bind_before_runtime_side_effects_robot_protection_coverage_manager_not_reached(
    monkeypatch,
):
    import terminal.runtime.paper_http_server as paper_http_server

    reached = []

    def forbidden(name):
        def _forbidden(*args, **kwargs):
            reached.append(name)
            raise AssertionError(f"{name} reached after failed backend bind")
        return _forbidden

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind((paper_http_server.HOST, 0))
        occupied.listen(1)
        monkeypatch.setenv(
            "BYBITSCANNER_PAPER_PORT", str(occupied.getsockname()[1]),
        )
        monkeypatch.setattr(
            paper_http_server,
            "configure_bybit_proxy_environment",
            forbidden("proxy"),
        )
        monkeypatch.setattr(
            paper_http_server,
            "create_bybit_rest_session",
            forbidden("rest"),
        )
        monkeypatch.setattr(
            paper_http_server,
            "InstrumentRegistry",
            forbidden("instrument_registry"),
        )
        monkeypatch.setattr(
            paper_http_server,
            "MarketDataHub",
            forbidden("market_data"),
        )
        monkeypatch.setattr(
            paper_http_server,
            "SerializedPaperRuntime",
            forbidden("runtime"),
        )
        monkeypatch.setattr(
            paper_http_server,
            "RobotProtectionCoverageManager",
            forbidden("robot_protection_coverage"),
        )

        with pytest.raises(OSError):
            paper_http_server.main()

    assert reached == []


def test_bybit_proxy_is_optional_and_machine_configurable(monkeypatch):
    monkeypatch.delenv("BYBITSCANNER_BYBIT_PROXY", raising=False)
    monkeypatch.delenv("ALL_PROXY", raising=False)
    monkeypatch.delenv("all_proxy", raising=False)
    assert configure_bybit_proxy_environment() == ""
    assert create_bybit_rest_session().proxies == {}

    proxy = "socks5h://127.0.0.1:10808"
    monkeypatch.setenv("BYBITSCANNER_BYBIT_PROXY", proxy)
    assert configure_bybit_proxy_environment() == proxy
    assert os.environ["ALL_PROXY"] == proxy
    assert create_bybit_rest_session().proxies == {"http": proxy, "https": proxy}


def test_empty_bybit_proxy_override_disables_inherited_all_proxy(monkeypatch):
    monkeypatch.setenv("ALL_PROXY", "socks5h://127.0.0.1:9999")
    monkeypatch.setenv("all_proxy", "socks5h://127.0.0.1:9999")
    monkeypatch.setenv("BYBITSCANNER_BYBIT_PROXY", "")
    assert configure_bybit_proxy_environment() == ""
    assert "ALL_PROXY" not in os.environ
    assert "all_proxy" not in os.environ


def test_bybit_websocket_uses_configured_socks_proxy(monkeypatch):
    captured = {}
    secure_socket = object()

    class Connection:
        def settimeout(self, timeout):
            captured["read_timeout"] = timeout

    class ProxySocket:
        def set_proxy(self, *args, **kwargs):
            captured["set_proxy"] = (args, kwargs)

        def settimeout(self, timeout):
            captured["socket_timeout"] = timeout

        def connect(self, address):
            captured["connect"] = address

        def close(self):
            captured["closed"] = True

    def connect(url, **kwargs):
        captured.update({"url": url, **kwargs})
        return Connection()

    monkeypatch.setenv(
        "BYBITSCANNER_BYBIT_PROXY", "socks5h://127.0.0.1:10808",
    )
    proxy_socket = ProxySocket()
    class SslContext:
        def wrap_socket(self, sock, *, server_hostname):
            captured["wrap_socket"] = (sock, server_hostname)
            return secure_socket

    monkeypatch.setattr("terminal.runtime.paper_http_server.socks.socksocket", lambda: proxy_socket)
    monkeypatch.setattr("terminal.runtime.paper_http_server.ssl.create_default_context", SslContext)
    monkeypatch.setattr("terminal.runtime.paper_http_server.websocket.create_connection", connect)
    create_bybit_websocket_connection("wss://stream.bybit.com/v5/public/linear", timeout=1)
    assert captured["url"] == "wss://stream.bybit.com/v5/public/linear"
    assert captured["timeout"] == BYBIT_WEBSOCKET_CONNECT_TIMEOUT
    assert captured["socket"] is secure_socket
    assert captured["socket_timeout"] == BYBIT_WEBSOCKET_CONNECT_TIMEOUT
    assert captured["read_timeout"] == 1
    assert captured["connect"] == ("stream.bybit.com", 443)
    assert captured["wrap_socket"] == (proxy_socket, "stream.bybit.com")
    assert captured["set_proxy"][1] == {
        "rdns": True, "username": None, "password": None,
    }


def test_configured_bybit_proxy_fails_clearly_when_unavailable(monkeypatch):
    def unavailable(*args, **kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr("terminal.runtime.paper_http_server.socket.create_connection", unavailable)
    with pytest.raises(RuntimeError, match="Configured Bybit SOCKS proxy is unavailable"):
        validate_bybit_proxy("socks5h://127.0.0.1:10808", timeout=0.01)

    with pytest.raises(RuntimeError, match="must be a socks5"):
        validate_bybit_proxy("socks5h://127.0.0.1:not-a-port")


def test_bybit_websocket_connect_timeout_remains_bounded(monkeypatch):
    class Socket:
        closed = False

        def set_proxy(self, *args, **kwargs):
            return None

        def settimeout(self, timeout):
            assert timeout == BYBIT_WEBSOCKET_CONNECT_TIMEOUT

        def connect(self, address):
            raise TimeoutError("SOCKS handshake exceeded connect budget")

        def close(self):
            self.closed = True

    proxy_socket = Socket()
    monkeypatch.setenv("BYBITSCANNER_BYBIT_PROXY", "socks5h://127.0.0.1:10808")
    monkeypatch.setattr("terminal.runtime.paper_http_server.socks.socksocket", lambda: proxy_socket)
    with pytest.raises(TimeoutError, match="exceeded connect budget"):
        create_bybit_websocket_connection(
            "wss://stream.bybit.com/v5/public/linear", timeout=1,
        )
    assert proxy_socket.closed is True


def test_direct_websocket_preserves_existing_fast_path(monkeypatch):
    captured = {}
    connection = object()
    monkeypatch.delenv("BYBITSCANNER_BYBIT_PROXY", raising=False)
    monkeypatch.delenv("ALL_PROXY", raising=False)
    monkeypatch.delenv("all_proxy", raising=False)
    monkeypatch.setattr(
        "terminal.runtime.paper_http_server.websocket.create_connection",
        lambda url, **kwargs: captured.update({"url": url, **kwargs}) or connection,
    )
    assert create_bybit_websocket_connection("wss://stream.bybit.com", timeout=1) is connection
    assert captured == {"url": "wss://stream.bybit.com", "timeout": 1}


def test_bybit_websocket_closes_tls_socket_when_handshake_fails(monkeypatch):
    class Socket:
        def set_proxy(self, *args, **kwargs):
            return None

        def settimeout(self, timeout):
            return None

        def connect(self, address):
            return None

        def close(self):
            return None

    class SecureSocket:
        closed = False

        def close(self):
            self.closed = True

    secure_socket = SecureSocket()
    monkeypatch.setenv("BYBITSCANNER_BYBIT_PROXY", "socks5h://127.0.0.1:10808")
    monkeypatch.setattr("terminal.runtime.paper_http_server.socks.socksocket", Socket)
    monkeypatch.setattr(
        "terminal.runtime.paper_http_server.ssl.create_default_context",
        lambda: type("Context", (), {"wrap_socket": lambda self, *args, **kwargs: secure_socket})(),
    )
    monkeypatch.setattr(
        "terminal.runtime.paper_http_server.websocket.create_connection",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("handshake failed")),
    )
    with pytest.raises(RuntimeError, match="handshake failed"):
        create_bybit_websocket_connection("wss://stream.bybit.com/v5/public/linear", timeout=1)
    assert secure_socket.closed is True


class _SwitchBook:
    def __init__(self, ready: bool) -> None:
        self.ready = ready
        self.consumer = None

    def wait_until_ready(self, timeout: float) -> bool:
        assert timeout == 0.01
        return self.ready

    def set_update_consumer(self, consumer) -> None:
        self.consumer = consumer


class _SwitchSession:
    def __init__(self, symbol: str, ready: bool, previous=None) -> None:
        self.symbol = symbol
        self.public_orderbook = _SwitchBook(ready)
        self.public_trades = object()
        self.public_klines = {}
        self.generation = 0
        self.closed = False
        self.previous_closed_during_readiness = None
        self._previous = previous

    def wait_until_ready(self, timeout: float) -> bool:
        self.previous_closed_during_readiness = (
            self._previous.closed if self._previous is not None else None
        )
        return self.public_orderbook.wait_until_ready(timeout)

    def close(self) -> None:
        self.closed = True


class _SwitchProvider:
    def __init__(self, buffer) -> None:
        self.buffer = buffer

    def set_buffer(self, buffer) -> None:
        self.buffer = buffer


class _SwitchRuntime:
    def enqueue_book_update(self, book_update_id: str) -> None:
        return None


class _InstrumentRegistryStub:
    def __init__(self, instruments: list[dict[str, str]]) -> None:
        self._instruments = instruments

    def get(self, symbol: str):
        normalized = symbol.strip().upper()
        for item in self._instruments:
            if item["symbol"] == normalized:
                return type("Instrument", (), {"tick_size": Decimal(item["tick_size"])})()
        raise LookupError(normalized)

    def api_projection(self) -> list[dict[str, str]]:
        return list(self._instruments)


def _instrument_registry(instruments: list[dict[str, str]]) -> _InstrumentRegistryStub:
    return _InstrumentRegistryStub(instruments)


class _BlockingTrades:
    def __init__(self) -> None:
        self.snapshot_started = threading.Event()
        self.release_snapshot = threading.Event()

    def snapshot_after(self, after: int) -> list[dict]:
        self.snapshot_started.set()
        assert self.release_snapshot.wait(timeout=1)
        return [{"id": "late-btc", "seq": 1, "symbol": "BTCUSDT"}]

    def close(self) -> None:
        return None


def _ready_market_session(symbol: str, sequence: int) -> MarketDataSession:
    book = PublicOrderBookBuffer(symbol, depth=2)
    assert book.apply_message({
        "topic": f"orderbook.2.{symbol}",
        "type": "snapshot",
        "ts": sequence,
        "data": {
            "u": sequence,
            "seq": sequence,
            "b": [[str(sequence), "2"]],
            "a": [[str(sequence + 1), "3"]],
        },
    }) == "APPLIED"
    trades = PublicTradeBuffer(symbol, aggregation_window_ms=0)
    trades.add_trades([{
        "id": f"{symbol}-{sequence}",
        "seq": sequence,
        "timestamp": sequence,
        "symbol": symbol,
        "side": "BUY",
        "price": str(sequence),
        "quantity": "1",
    }])
    trades.flush()
    return MarketDataSession(symbol, book, trades, {})


def _read_sse_payload(response) -> dict:
    while True:
        line = response.readline()
        if not line:
            raise AssertionError("SSE stream ended before delivering data")
        if line.startswith(b"data:"):
            return json.loads(line.removeprefix(b"data:"))


def _assert_sse_terminates(response) -> None:
    while True:
        line = response.readline()
        if not line:
            return
        assert not line.startswith(b"data:")


def _assert_inactive_request(url: str) -> None:
    try:
        urllib.request.urlopen(url)
    except urllib.error.HTTPError as error:
        assert error.code == 409
        assert json.load(error)["error"] == "inactive_workspace_symbol"
    else:
        raise AssertionError("inactive workspace consumer request was not rejected")


def test_workspace_switch_is_ready_before_atomic_swap_and_stale_consumer_cannot_reactivate():
    btc = _SwitchSession("BTCUSDT", True)
    eth = _SwitchSession("ETHUSDT", True, btc)
    provider = _SwitchProvider(btc.public_orderbook)
    manager = WorkspaceMarketDataManager(
        _instrument_registry([
            {"symbol": "BTCUSDT", "tick_size": "0.5"},
            {"symbol": "ETHUSDT", "tick_size": "0.05"},
        ]),
        provider,
        _SwitchRuntime(),
        btc,
        session_factory=lambda symbol, tick_size: eth,
        readiness_timeout=0.01,
    )

    active = manager.switch("ethusdt")

    assert active is eth
    assert eth.previous_closed_during_readiness is False
    assert btc.closed is True
    assert provider.buffer is eth.public_orderbook
    assert eth.public_orderbook.consumer is not None
    assert manager.get_active("ETHUSDT") == (eth, 2)
    try:
        manager.get_active("BTCUSDT")
    except LookupError:
        pass
    else:
        raise AssertionError("stale BTC consumer was not rejected")
    assert manager.get_active("ETHUSDT") == (eth, 2)

    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.market_data = manager
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        try:
            urllib.request.urlopen(
                f"http://127.0.0.1:{server.server_port}/api/public-trades?symbol=BTCUSDT",
            )
        except urllib.error.HTTPError as error:
            assert error.code == 409
            assert json.load(error)["error"] == "inactive_workspace_symbol"
        else:
            raise AssertionError("stale HTTP consumer request was not rejected")
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_workspace_consumers_follow_active_generation_across_rapid_symbol_return():
    btc = _ready_market_session("BTCUSDT", 100)
    eth = _ready_market_session("ETHUSDT", 200)
    returned_btc = _ready_market_session("BTCUSDT", 300)
    candidates = iter((eth, returned_btc))
    provider = _SwitchProvider(btc.public_orderbook)
    manager = WorkspaceMarketDataManager(
        _instrument_registry([
            {"symbol": "BTCUSDT", "tick_size": "0.5"},
            {"symbol": "ETHUSDT", "tick_size": "0.05"},
        ]),
        provider,
        _SwitchRuntime(),
        btc,
        session_factory=lambda symbol, tick_size: next(candidates),
        readiness_timeout=0.01,
    )

    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.market_data = manager
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    btc_book_stream = urllib.request.urlopen(
        f"{base_url}/api/public-orderbook/stream?symbol=BTCUSDT",
    )
    btc_trade_stream = urllib.request.urlopen(
        f"{base_url}/api/public-trades/stream?symbol=BTCUSDT",
    )
    try:
        assert _read_sse_payload(btc_book_stream)["generation"] == 1
        assert _read_sse_payload(btc_trade_stream)["generation"] == 1

        assert manager.switch("ETHUSDT") is eth
        assert manager.is_current(btc, 1) is False
        assert manager.is_current(eth, 2) is True
        _assert_sse_terminates(btc_book_stream)
        _assert_sse_terminates(btc_trade_stream)

        with urllib.request.urlopen(
            f"{base_url}/api/public-orderbook/stream?symbol=ETHUSDT",
        ) as eth_book_stream, urllib.request.urlopen(
            f"{base_url}/api/public-trades/stream?symbol=ETHUSDT",
        ) as eth_trade_stream:
            eth_book = _read_sse_payload(eth_book_stream)
            eth_tape = _read_sse_payload(eth_trade_stream)
            assert eth_book["symbol"] == "ETHUSDT"
            assert eth_book["generation"] == 2
            assert eth_book["state"] == "READY"
            assert eth_book["bids"] and eth_book["asks"]
            assert eth_tape["symbol"] == "ETHUSDT"
            assert eth_tape["generation"] == 2
            assert eth_tape["trades"]
            assert {trade["symbol"] for trade in eth_tape["trades"]} == {"ETHUSDT"}

            _assert_inactive_request(
                f"{base_url}/api/public-orderbook/stream?symbol=BTCUSDT",
            )
            _assert_inactive_request(
                f"{base_url}/api/public-trades?symbol=BTCUSDT",
            )

            assert manager.switch("BTCUSDT") is returned_btc
            assert manager.is_current(eth, 2) is False
            assert manager.is_current(returned_btc, 3) is True
            _assert_sse_terminates(eth_book_stream)
            _assert_sse_terminates(eth_trade_stream)

        with urllib.request.urlopen(
            f"{base_url}/api/public-orderbook/stream?symbol=BTCUSDT",
        ) as returned_book_stream, urllib.request.urlopen(
            f"{base_url}/api/public-trades?symbol=BTCUSDT",
        ) as returned_tape_response:
            returned_book = _read_sse_payload(returned_book_stream)
            returned_tape = json.load(returned_tape_response)
            assert returned_book["symbol"] == "BTCUSDT"
            assert returned_book["generation"] == 3
            assert returned_book["state"] == "READY"
            assert returned_book["bids"] and returned_book["asks"]
            assert returned_tape["symbol"] == "BTCUSDT"
            assert returned_tape["generation"] == 3
            assert returned_tape["trades"]
            assert {trade["symbol"] for trade in returned_tape["trades"]} == {"BTCUSDT"}

        _assert_inactive_request(
            f"{base_url}/api/public-trades?symbol=ETHUSDT",
        )
    finally:
        btc_book_stream.close()
        btc_trade_stream.close()
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_inflight_stale_trade_request_fails_closed_after_generation_changes():
    btc = _ready_market_session("BTCUSDT", 100)
    blocking_trades = _BlockingTrades()
    btc.public_trades = blocking_trades
    eth = _ready_market_session("ETHUSDT", 200)
    manager = WorkspaceMarketDataManager(
        _instrument_registry([
            {"symbol": "BTCUSDT", "tick_size": "0.5"},
            {"symbol": "ETHUSDT", "tick_size": "0.05"},
        ]),
        _SwitchProvider(btc.public_orderbook),
        _SwitchRuntime(),
        btc,
        session_factory=lambda symbol, tick_size: eth,
        readiness_timeout=0.01,
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.market_data = manager
    server_thread = threading.Thread(target=server.serve_forever)
    server_thread.start()
    response: dict[str, object] = {}

    def request_btc_trades() -> None:
        try:
            urllib.request.urlopen(
                f"http://127.0.0.1:{server.server_port}/api/public-trades?symbol=BTCUSDT",
            )
        except urllib.error.HTTPError as error:
            response["status"] = error.code
            response["payload"] = json.load(error)

    request_thread = threading.Thread(target=request_btc_trades)
    request_thread.start()
    try:
        assert blocking_trades.snapshot_started.wait(timeout=1)
        assert manager.switch("ETHUSDT") is eth
        blocking_trades.release_snapshot.set()
        request_thread.join(timeout=1)
        assert not request_thread.is_alive()
        assert response == {
            "status": 409,
            "payload": {"ok": False, "error": "inactive_workspace_symbol"},
        }
        assert manager.get_active("ETHUSDT") == (eth, 2)
    finally:
        blocking_trades.release_snapshot.set()
        request_thread.join(timeout=1)
        server.shutdown()
        server_thread.join(timeout=5)
        server.server_close()


def test_workspace_switch_timeout_preserves_ready_active_session_and_provider():
    btc = _SwitchSession("BTCUSDT", True)
    eth = _SwitchSession("ETHUSDT", False, btc)
    provider = _SwitchProvider(btc.public_orderbook)
    manager = WorkspaceMarketDataManager(
        _instrument_registry([
            {"symbol": "BTCUSDT", "tick_size": "0.5"},
            {"symbol": "ETHUSDT", "tick_size": "0.05"},
        ]),
        provider,
        _SwitchRuntime(),
        btc,
        session_factory=lambda symbol, tick_size: eth,
        readiness_timeout=0.01,
    )

    try:
        manager.switch("ETHUSDT")
    except WorkspaceCandidateNotReady as error:
        assert error.envelope(request_id="switch-1")["retryable"] is True
    else:
        raise AssertionError("unready candidate switch did not fail closed")

    assert eth.closed is True
    assert btc.closed is False
    assert provider.buffer is btc.public_orderbook
    assert manager.get_active("BTCUSDT") == (btc, 1)


def test_workspace_switch_http_preserves_structured_semantic_failure():
    btc = _SwitchSession("BTCUSDT", True)
    manager = WorkspaceMarketDataManager(
        _instrument_registry([{"symbol": "BTCUSDT", "tick_size": "0.5"}]),
        _SwitchProvider(btc.public_orderbook), _SwitchRuntime(), btc,
        readiness_timeout=0.01,
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.market_data = manager
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    request = urllib.request.Request(
        f"http://127.0.0.1:{server.server_port}/api/workspace/symbol",
        data=json.dumps({"symbol": "NOTUSDT"}).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Request-ID": "switch-42"},
        method="POST",
    )
    try:
        try:
            urllib.request.urlopen(request)
        except urllib.error.HTTPError as error:
            assert error.code == 400
            payload = json.load(error)
        else:
            raise AssertionError("unsupported instrument request succeeded")
        assert payload["error"] == "unsupported_instrument"
        assert payload["workspace_error"] == {
            "code": "unsupported_instrument",
            "stage": "instrument_lookup",
            "requested_symbol": "NOTUSDT",
            "active_symbol": "BTCUSDT",
            "retryable": False,
            "request_id": "switch-42",
            "message": "Unsupported Workspace instrument: NOTUSDT",
        }
        assert manager.get_active("BTCUSDT") == (btc, 1)
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_workspace_state_endpoint_is_read_only_and_reports_authoritative_state():
    btc = _SwitchSession("BTCUSDT", True)
    manager = WorkspaceMarketDataManager(
        _instrument_registry([{"symbol": "BTCUSDT", "tick_size": "0.5"}]),
        _SwitchProvider(btc.public_orderbook), _SwitchRuntime(), btc,
        readiness_timeout=0.01,
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.market_data = manager
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/api/workspace/state"
    before = manager.get_active("BTCUSDT")
    try:
        with urllib.request.urlopen(url) as response:
            first = json.load(response)
        with urllib.request.urlopen(url) as response:
            second = json.load(response)
        assert first == second
        assert first["ok"] is True
        assert first["workspace"]["requested_symbol"] == "BTCUSDT"
        assert first["workspace"]["active_symbol"] == "BTCUSDT"
        assert first["workspace"]["active_generation"] == 1
        assert first["workspace"]["switch_state"] == "READY"
        assert first["workspace"]["pending_symbol"] is None
        assert first["workspace"]["last_error"] is None
        assert first["workspace"]["readiness"]["ready"] is True
        assert first["workspace"]["streams"]["session_count"] == 0
        assert manager.get_active("BTCUSDT") == before
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_workspace_activation_failure_rolls_back_provider_and_active_generation():
    btc = _SwitchSession("BTCUSDT", True)
    eth = _SwitchSession("ETHUSDT", True, btc)
    provider = _SwitchProvider(btc.public_orderbook)
    original_set_consumer = btc.public_orderbook.set_update_consumer
    calls = 0

    def fail_once(consumer) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("consumer detach failed")
        original_set_consumer(consumer)

    btc.public_orderbook.set_update_consumer = fail_once
    manager = WorkspaceMarketDataManager(
        _instrument_registry([
            {"symbol": "BTCUSDT", "tick_size": "0.5"},
            {"symbol": "ETHUSDT", "tick_size": "0.05"},
        ]),
        provider, _SwitchRuntime(), btc,
        session_factory=lambda symbol, tick_size: eth,
        readiness_timeout=0.01,
    )
    try:
        manager.switch("ETHUSDT")
    except Exception as error:
        assert error.code == "upstream_market_data_failure"
    else:
        raise AssertionError("activation failure was accepted")
    assert provider.buffer is btc.public_orderbook
    assert manager.get_active("BTCUSDT") == (btc, 1)
    assert eth.closed is True


def test_workspace_candidate_wait_does_not_block_current_read_only_consumers():
    btc = _SwitchSession("BTCUSDT", True)
    candidate_waiting = threading.Event()
    release_candidate = threading.Event()
    eth = _SwitchSession("ETHUSDT", True, btc)

    def wait_until_ready(timeout: float) -> bool:
        candidate_waiting.set()
        assert release_candidate.wait(timeout=1)
        return True

    eth.wait_until_ready = wait_until_ready
    provider = _SwitchProvider(btc.public_orderbook)
    manager = WorkspaceMarketDataManager(
        _instrument_registry([
            {"symbol": "BTCUSDT", "tick_size": "0.5"},
            {"symbol": "ETHUSDT", "tick_size": "0.05"},
        ]),
        provider,
        _SwitchRuntime(),
        btc,
        session_factory=lambda symbol, tick_size: eth,
        readiness_timeout=1,
    )
    switched = threading.Thread(target=lambda: manager.switch("ETHUSDT"))
    switched.start()
    assert candidate_waiting.wait(timeout=1)

    assert manager.get_active("BTCUSDT") == (btc, 1)
    assert manager.is_current(btc, 1) is True
    assert btc.closed is False

    release_candidate.set()
    switched.join(timeout=1)
    assert not switched.is_alive()
    assert manager.get_active("ETHUSDT") == (eth, 2)


class StaticBookProvider:
    def get_book(self, symbol: Symbol) -> NormalizedOrderBook:
        return NormalizedOrderBook(
            symbol=symbol,
            bids=(PriceLevel(Price(Decimal("64249.5")), Quantity(Decimal("10"))),),
            asks=(PriceLevel(Price(Decimal("64250.5")), Quantity(Decimal("10"))),),
            health=BookHealth.READY,
            received_at_ms=int(time.time() * 1000),
            available_depth=1,
        )

    def get_current_book_update(
        self, symbol: Symbol,
    ) -> tuple[str, NormalizedOrderBook]:
        return "BTCUSDT:20:10", self.get_book(symbol)


def _runtime_owner(
    path: Path, *, credential_store=None, account_validator=None,
    account_manager=None, live_account_store=None, live_account_store_path=None,
    book_provider=None,
) -> SerializedPaperRuntime:
    instrument = InstrumentSnapshot(
        Category.LINEAR, "BTCUSDT", "LinearPerpetual", "Trading",
        "BTC", "USDT", "USDT", Decimal("0.5"), Decimal("1000000"),
        Decimal("0.5"), Decimal("0.001"), Decimal("100"), Decimal("50"),
        Decimal("0.001"), Decimal("5"),
    )
    return SerializedPaperRuntime(lambda: PaperRuntime(
        path,
        book_provider=book_provider or StaticBookProvider(),
        instrument_snapshot=instrument,
        instrument_provider=lambda symbol: replace(instrument, symbol=symbol),
        credential_store=credential_store,
        account_validator=account_validator,
        account_manager=account_manager,
        live_account_store=(
            LiveAccountProjectionStore(live_account_store_path)
            if live_account_store_path is not None else live_account_store
        ),
    ))


def test_market_post_completes_with_one_durable_execution():
    with tempfile.TemporaryDirectory() as temp:
        runtime = _runtime_owner(Path(temp) / "paper.sqlite3")
        server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
        server.runtime = runtime
        response = {}

        def post_market():
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}/api/market",
                data=json.dumps(
                    {
                        "client_action_id": "http-market-buy-1",
                        "symbol": "BTCUSDT",
                        "side": "Buy",
                        "volume": {"unit": "usdt", "amount": "321"},
                        "sizing_reference_price": "64250",
                        "slippage_type": "Percent",
                        "slippage_value": "0.5",
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request) as result:
                response["status"] = result.status
                response["body"] = json.load(result)

        client = threading.Thread(target=post_market)
        client.start()
        try:
            server.handle_request()
            client.join(timeout=5)

            assert not client.is_alive()
            assert response["status"] == 200
            assert response["body"]["status"] == "completed", response["body"]
            assert response["body"]["paper_state"]["state_revision"] == 1
            execution_count = runtime.call(
                lambda owned: len(owned.store.load_executions())
            )
            assert execution_count == 1
        finally:
            server.server_close()
            runtime.close()


def test_full_close_response_contains_revisioned_flat_state():
    with tempfile.TemporaryDirectory() as temp:
        runtime = _runtime_owner(Path(temp) / "paper.sqlite3")
        server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
        server.runtime = runtime
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()

        def post(path: str, payload: dict) -> dict:
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}{path}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request) as response:
                return json.load(response)

        try:
            opened = post("/api/market", {
                "client_action_id": "full-close-open-1",
                "symbol": "BTCUSDT",
                "side": "Buy",
                "volume": {"unit": "usdt", "amount": "321"},
                "sizing_reference_price": "64250",
                "slippage_type": "Percent",
                "slippage_value": "0.5",
            })
            assert opened["paper_state"]["state_revision"] == 1

            closed = post("/api/full-close", {
                "client_action_id": "full-close-1",
                "symbol": "BTCUSDT",
            })
            assert closed["status"] == "completed"
            assert closed["paper_state"]["position_side"] == "Flat"
            assert closed["paper_state"]["position_quantity"] == "0"
            assert closed["paper_state"]["state_revision"] == 2
        finally:
            server.shutdown()
            server.server_close()
            runtime.close()


def test_open_positions_get_returns_all_open_symbols_for_current_account():
    with tempfile.TemporaryDirectory() as temp:
        runtime = _runtime_owner(Path(temp) / "paper.sqlite3")
        server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
        server.runtime = runtime
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()

        def post(symbol: str, action: str) -> None:
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}/api/market",
                data=json.dumps({
                    "client_action_id": action, "symbol": symbol, "side": "Buy",
                    "volume": {"unit": "usdt", "amount": "321"},
                    "sizing_reference_price": "64250",
                    "slippage_type": "Percent", "slippage_value": "0.5",
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with urllib.request.urlopen(request) as response:
                assert json.load(response)["status"] == "completed"

        try:
            post("BTCUSDT", "http-inventory-btc")
            post("ETHUSDT", "http-inventory-eth")
            with urllib.request.urlopen(
                f"http://127.0.0.1:{server.server_port}/api/open-positions"
            ) as response:
                payload = json.load(response)
            assert payload["ok"] is True
            assert payload["account_id"] == "paper"
            assert [item["symbol"] for item in payload["positions"]] == [
                "BTCUSDT", "ETHUSDT",
            ]
            assert [item["robot_trade_id"] for item in payload["positions"]] == [None, None]
            # A proven association is resolved from the existing Robot ledger,
            # not inferred from ticker, order side or arbitrary diary text.
            with patch(
                "terminal.persistence.sqlite_store.SQLiteStore.get_open_robot_trade_for_symbol",
                autospec=True,
                side_effect=lambda _store, _account, symbol: (
                    SimpleNamespace(trade_id="robot-trade-btc")
                    if symbol.value == "BTCUSDT" else None
                ),
            ):
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{server.server_port}/api/open-positions"
                ) as response:
                    robot_attribution = json.load(response)
            assert [item["robot_trade_id"] for item in robot_attribution["positions"]] == [
                "robot-trade-btc", None,
            ]
        finally:
            server.shutdown()
            server.server_close()
            runtime.close()


def test_close_all_post_closes_authoritative_inventory_once():
    with tempfile.TemporaryDirectory() as temp:
        runtime = _runtime_owner(Path(temp) / "paper.sqlite3")
        server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
        server.runtime = runtime
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()

        def post(path: str, payload: dict) -> dict:
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}{path}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with urllib.request.urlopen(request) as response:
                return json.load(response)

        try:
            for symbol in ("BTCUSDT", "ETHUSDT"):
                post("/api/market", {
                    "client_action_id": f"http-bulk-open-{symbol.lower()}",
                    "symbol": symbol, "side": "Buy",
                    "volume": {"unit": "usdt", "amount": "321"},
                    "sizing_reference_price": "64250",
                    "slippage_type": "Percent", "slippage_value": "0.5",
                })
            result = post("/api/close-all", {"client_action_id": "http-bulk-close-1"})
            assert result["ok"] is True
            assert len(result["results"]) == 2
            assert result["positions"] == []
        finally:
            server.shutdown()
            server.server_close()
            runtime.close()


def test_scanner_control_routes_follow_the_close_all_trust_model():
    # ScannerControlRuntime's own background thread only checks its durable
    # state once per scan_interval_s (default 5s), so this whole test -- well
    # under that window -- never lets it invoke a real scan_pass() call.
    with tempfile.TemporaryDirectory() as temp:
        runtime = _runtime_owner(Path(temp) / "paper.sqlite3")
        server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
        server.runtime = runtime
        observed_reads = []
        def passive_source():
            observed_reads.append("read")
            return {
                "scope": "EXISTING_HUB_SUBSCRIPTIONS_ONLY",
                "source_complete": False,
                "trading_authorized": False,
                "contexts": [],
            }
        server.market_data = SimpleNamespace(
            _hub=SimpleNamespace(impulse_source_diagnostics=passive_source),
        )
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()

        def get(path: str) -> dict:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{server.server_port}{path}"
            ) as response:
                return json.load(response)

        def post(path: str) -> tuple[int, dict]:
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}{path}",
                data=b"{}", headers={"Content-Type": "application/json"}, method="POST",
            )
            try:
                with urllib.request.urlopen(request) as response:
                    return response.status, json.load(response)
            except urllib.error.HTTPError as exc:
                return exc.code, json.load(exc)

        try:
            status = get("/api/scanner/status")
            assert status["ok"] is True
            assert status["mode"] == "SCANNER_STOPPED"
            assert status["impulse_source"]["scope"] == "EXISTING_HUB_SUBSCRIPTIONS_ONLY"
            assert status["impulse_source"]["source_complete"] is False
            assert status["impulse_source"]["trading_authorized"] is False
            assert observed_reads == ["read"]

            code, started = post("/api/scanner/start")
            assert (code, started["ok"], started["mode"]) == (200, True, "SCANNER_RUNNING")

            code, rejected = post("/api/scanner/start")
            assert code == 409
            assert rejected["ok"] is False

            code, paused = post("/api/scanner/pause")
            assert (code, paused["ok"], paused["mode"]) == (200, True, "SCANNER_PAUSED")

            code, resumed = post("/api/scanner/resume")
            assert (code, resumed["ok"], resumed["mode"]) == (200, True, "SCANNER_RUNNING")

            status = get("/api/scanner/status")
            assert status["mode"] == "SCANNER_RUNNING"
        finally:
            server.shutdown()
            server.server_close()
            runtime.close()


def test_limit_post_returns_completed_and_creates_active_order():
    with tempfile.TemporaryDirectory() as temp:
        runtime = _runtime_owner(Path(temp) / "paper.sqlite3")
        server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
        server.runtime = runtime
        response = {}

        def post_limit():
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}/api/limit",
                data=json.dumps({
                    "client_action_id": "http-limit-buy-1",
                    "symbol": "BTCUSDT",
                    "side": "Buy",
                    "volume": {"unit": "usdt", "amount": "321"},
                    "sizing_reference_price": "64000",
                    "limit_price": "64000",
                    "time_in_force": "GTC",
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request) as result:
                response["status"] = result.status
                response["body"] = json.load(result)

        client = threading.Thread(target=post_limit)
        client.start()
        try:
            server.handle_request()
            client.join(timeout=5)

            assert not client.is_alive()
            assert response["status"] == 200
            assert response["body"]["status"] == "completed", response["body"]
            assert len(response["body"]["paper_state"]["active_limit_orders"]) == 1
            assert response["body"]["paper_state"]["state_revision"] == 1
            state = runtime.call(lambda owner: owner.paper_state("BTCUSDT"))
            assert len(state["active_limit_orders"]) == 1
        finally:
            server.server_close()
            runtime.close()


def test_limit_mutations_return_revisioned_resulting_authoritative_state():
    with tempfile.TemporaryDirectory() as temp:
        runtime = _runtime_owner(Path(temp) / "paper.sqlite3")
        server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
        server.runtime = runtime
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()

        def post(path: str, payload: dict) -> dict:
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}{path}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request) as response:
                assert response.status == 200
                return json.load(response)

        try:
            created = post("/api/limit", {
                "client_action_id": "state-create-1",
                "symbol": "BTCUSDT",
                "side": "Buy",
                "volume": {"unit": "usdt", "amount": "321"},
                "sizing_reference_price": "64000",
                "limit_price": "64000",
                "time_in_force": "GTC",
            })
            order_id = created["order_id"]
            assert created["status"] == "completed"
            assert created["paper_state"]["state_revision"] == 1
            assert [item["order_id"] for item in created["paper_state"]["active_limit_orders"]] == [order_id]

            duplicate_create = post("/api/limit", {
                "client_action_id": "state-create-1",
                "symbol": "BTCUSDT",
                "side": "Buy",
                "volume": {"unit": "usdt", "amount": "321"},
                "sizing_reference_price": "64000",
                "limit_price": "64000",
                "time_in_force": "GTC",
            })
            assert duplicate_create["reason_code"] == "duplicate_action"
            assert duplicate_create["paper_state"]["state_revision"] == 1

            amended = post("/api/limit/amend", {
                "client_action_id": "state-amend-1",
                "symbol": "BTCUSDT",
                "order_id": order_id,
                "limit_price": "63900",
            })
            assert amended["paper_state"]["state_revision"] == 2
            assert amended["paper_state"]["active_limit_orders"][0]["price"] == "63900"

            duplicate_amend = post("/api/limit/amend", {
                "client_action_id": "state-amend-1",
                "symbol": "BTCUSDT",
                "order_id": order_id,
                "limit_price": "63900",
            })
            assert duplicate_amend["reason_code"] == "duplicate_action"
            assert duplicate_amend["paper_state"]["state_revision"] == 2

            noop_amend = post("/api/limit/amend", {
                "client_action_id": "state-amend-noop-1",
                "symbol": "BTCUSDT",
                "order_id": order_id,
                "limit_price": "63900",
            })
            assert noop_amend["reason_code"] == "duplicate_action"
            assert noop_amend["paper_state"]["state_revision"] == 2

            cancelled = post("/api/limit/cancel", {
                "client_action_id": "state-cancel-1",
                "symbol": "BTCUSDT",
                "order_id": order_id,
            })
            assert cancelled["reason_code"] == "cancelled"
            assert cancelled["paper_state"]["state_revision"] == 3
            assert cancelled["paper_state"]["active_limit_orders"] == []

            repeated = post("/api/limit/cancel", {
                "client_action_id": "state-cancel-2",
                "symbol": "BTCUSDT",
                "order_id": order_id,
            })
            assert repeated["reason_code"] == "already_absent"
            assert repeated["paper_state"]["state_revision"] == 3
            assert repeated["paper_state"]["active_limit_orders"] == []
        finally:
            server.shutdown()
            server.server_close()
            runtime.close()


def _get_health_once(server):
    response = {}

    def get_health():
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{server.server_port}/api/health"
            ) as result:
                response["status"] = result.status
                response["raw"] = result.read()
        except urllib.error.HTTPError as error:
            response["status"] = error.code
            response["raw"] = error.read()

    client = threading.Thread(target=get_health)
    client.start()
    server.handle_request()
    client.join(timeout=5)
    assert not client.is_alive()
    return response["status"], json.loads(response["raw"]), response["raw"]


def _acceptance_config(**overrides):
    config = ModuleType("config")
    values = {"MAX_SYMBOLS": None, "TELEGRAM_TEST_MODE": False, "TELEGRAM_ENABLED": True,
              "TELEGRAM_TOKEN": "config-secret-token", **overrides}
    for key, value in values.items():
        if value is not _ABSENT:
            setattr(config, key, value)
    return config


_ABSENT = object()


def test_health_get_proves_owner_and_returns_allow_listed_identity():
    with tempfile.TemporaryDirectory() as temp:
        runtime = _runtime_owner(Path(temp) / "paper.sqlite3")
        server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
        server.runtime = runtime
        server.operator_token = ""
        try:
            with patch.dict(sys.modules, {"config": _acceptance_config()}), \
                    patch.dict(os.environ, {"BYBITSCANNER_IKIGAI_BOX_SIGNALS": "1"}):
                status, body, _raw = _get_health_once(server)
            diagnostics = runtime.call(
                lambda owned: owned.live_limit_acceptance_diagnostics()
            )
            admission_ready = runtime.call(lambda owned: owned.robot_admission_ready())

            assert status == 200
            assert body == {
                "ok": True,
                "component": "paper_backend",
                "mode": "paper",
                "database_identity": diagnostics["database_identity"],
                "process_instance_id": diagnostics["process_instance_id"],
                "build_sha": diagnostics["build_sha"],
                # A fresh durable Robot is (ROBOT_STOPPED, ROBOT_STOPPED): not ready, still 200.
                "robot_admission_ready": False,
                # Default runtime LIVE gates are all off; production Scanner config is full.
                "paper_live_safe": True,
                "scanner_acceptance_ready": True,
            }
            assert admission_ready is False
            assert len(body["database_identity"]) == 64
            assert body["process_instance_id"]
        finally:
            server.server_close()
            runtime.close()


def test_health_get_returns_503_when_runtime_owner_does_not_answer():
    class UnavailableRuntime:
        def call(self, operation, timeout=15.0):
            raise TimeoutError("PAPER runtime operation timed out")

    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.runtime = UnavailableRuntime()
    try:
        status, body, _raw = _get_health_once(server)
    finally:
        server.server_close()

    assert status == 503
    assert body == {"ok": False, "error": "paper_runtime_unavailable"}


def test_health_get_never_leaks_operator_or_secret_diagnostics():
    class OwnedRuntime:
        def live_limit_acceptance_diagnostics(self):
            return {
                "database_identity": "a" * 64,
                "process_instance_id": "instance-1",
                "build_sha": "abc123",
                "database_path": "C:/secret/paper.sqlite3",
                "host_identity": "host-secret",
                "operator_authorization_reference": "operator-secret",
                "operator_token": "token-secret",
                "api_key": "key-secret",
                "live_gates": {"live_mainnet_authorized": True},
                "active_account_id": "bybit-secret",
                "current_session": {"state": "ARMED"},
            }

        def robot_admission_ready(self):
            return False

    class SerializedRuntime:
        def call(self, operation, timeout=15.0):
            return operation(OwnedRuntime())

    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.runtime = SerializedRuntime()
    server.operator_token = "server-operator-token"
    try:
        with patch.dict(sys.modules, {"config": _acceptance_config()}), \
                patch.dict(os.environ, {"BYBITSCANNER_IKIGAI_BOX_SIGNALS": "1"}):
            status, body, raw = _get_health_once(server)
    finally:
        server.server_close()

    assert status == 200
    assert set(body) == {
        "ok", "component", "mode", "database_identity", "process_instance_id", "build_sha",
        "robot_admission_ready", "paper_live_safe", "scanner_acceptance_ready",
    }
    assert body["paper_live_safe"] is False and body["scanner_acceptance_ready"] is True
    assert b"secret" not in raw
    assert b"MAX_SYMBOLS" not in raw and b"live_gates" not in raw and b"live_mainnet" not in raw
    assert b"server-operator-token" not in raw
    assert b"ARMED" not in raw


@pytest.mark.parametrize("admission_ready", [True, False])
def test_health_get_reports_robot_admission_as_data(admission_ready):
    calls = []

    class OwnedRuntime:
        def live_limit_acceptance_diagnostics(self):
            return {"database_identity": "a" * 64, "process_instance_id": "i", "build_sha": ""}

        def robot_admission_ready(self):
            return admission_ready

    class SerializedRuntime:
        def call(self, operation, timeout=15.0):
            calls.append(operation)
            return operation(OwnedRuntime())

    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.runtime = SerializedRuntime()
    try:
        status, body, _raw = _get_health_once(server)
    finally:
        server.server_close()

    assert status == 200
    assert body["ok"] is True
    assert body["robot_admission_ready"] is admission_ready
    assert len(calls) == 1  # identity and admission share one owner call


_SAFE_LIVE_GATES = {
    "live_mainnet_authorized": False,
    "live_limit_mutations_enabled": False,
    "live_market_mutations_enabled": False,
    "live_parity_mutations_enabled": False,
    "live_parity_mutation_scope": "",
    "live_protection_mutations_enabled": False,
    "live_full_close_mutations_enabled": False,
    "live_market_acceptance_notional_ceiling": "0",
    "live_market_acceptance_single_flight": False,
    "live_limit_acceptance_notional_ceiling": "0",
    "live_limit_acceptance_service_available": False,
}


def _health_with(live_gates=_SAFE_LIVE_GATES, operator_token="", config=None, box_signals="1",
                 config_module_missing=False):
    class OwnedRuntime:
        def live_limit_acceptance_diagnostics(self):
            diagnostics = {"database_identity": "a" * 64, "process_instance_id": "i",
                           "build_sha": ""}
            if live_gates is not _ABSENT:
                diagnostics["live_gates"] = live_gates
            return diagnostics

        def robot_admission_ready(self):
            return True

    class SerializedRuntime:
        def call(self, operation, timeout=15.0):
            return operation(OwnedRuntime())

    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.runtime = SerializedRuntime()
    server.operator_token = operator_token
    environ = dict(os.environ)
    environ.pop("BYBITSCANNER_IKIGAI_BOX_SIGNALS", None)
    if box_signals is not None:
        environ["BYBITSCANNER_IKIGAI_BOX_SIGNALS"] = box_signals
    # sys.modules["config"] = None makes `import config` raise ImportError.
    modules = {"config": None if config_module_missing
               else _acceptance_config() if config is None else config}
    try:
        with patch.dict(sys.modules, modules), patch.dict(os.environ, environ, clear=True):
            status, body, raw = _get_health_once(server)
    finally:
        server.server_close()
    assert status == 200
    return body, raw


def test_health_get_safe_paper_acceptance_config_reports_both_true():
    body, _raw = _health_with()
    assert body["paper_live_safe"] is True
    assert body["scanner_acceptance_ready"] is True


@pytest.mark.parametrize("unsafe", [
    {"live_market_mutations_enabled": True},
    {"live_mainnet_authorized": True},
    {"live_market_acceptance_notional_ceiling": "5"},
    {"live_market_acceptance_single_flight": True},
    {"live_parity_mutations_enabled": True},
    {"live_limit_mutations_enabled": True},
    {"live_limit_acceptance_notional_ceiling": "5.20"},
    {"live_limit_acceptance_notional_ceiling": "not-a-number"},
    {"live_mainnet_authorized": None},
    {"operator_token": "x" * 40},
    {"live_gates": _ABSENT},
])
def test_health_get_unsafe_live_gates_make_paper_live_safe_false(unsafe):
    unsafe = dict(unsafe)
    operator_token = unsafe.pop("operator_token", "")
    live_gates = unsafe.pop("live_gates", {**_SAFE_LIVE_GATES, **unsafe})
    body, raw = _health_with(live_gates=live_gates, operator_token=operator_token)
    assert body["paper_live_safe"] is False
    assert body["scanner_acceptance_ready"] is True
    assert b"x" * 40 not in raw


@pytest.mark.parametrize("config, box_signals", [
    (_acceptance_config(MAX_SYMBOLS=10), "1"),
    (_acceptance_config(MAX_SYMBOLS=_ABSENT), "1"),
    (_acceptance_config(TELEGRAM_TEST_MODE=True), "1"),
    (_acceptance_config(TELEGRAM_ENABLED=False), "1"),
    (_acceptance_config(TELEGRAM_ENABLED=1), "1"),
    (None, None),
    (None, "0"),
])
def test_health_get_incomplete_scanner_config_makes_acceptance_false(config, box_signals):
    body, raw = _health_with(config=config, box_signals=box_signals)
    assert body["scanner_acceptance_ready"] is False
    assert body["paper_live_safe"] is True
    assert b"config-secret-token" not in raw


def test_health_get_unimportable_config_is_not_acceptance_ready_and_stays_200():
    body, _raw = _health_with(config_module_missing=True)
    assert body["scanner_acceptance_ready"] is False
    assert body["paper_live_safe"] is True


def test_native_entry_monitoring_get_returns_immutable_interval_counts():
    from types import SimpleNamespace
    from urllib.error import HTTPError

    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.native_entry_monitoring_observer = SimpleNamespace(
        _native_stage_history=((1000, 61000, (("window_unproven", 3),)),)
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/api/robot/native-entry-monitoring"
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            assert json.load(response) == {
                "ok": True, "persistent_reasons": [], "intervals": [
                    {"start_ms": 1000, "end_ms": 61000, "counts": {"window_unproven": 3}}
                ],
            }
        server.native_entry_monitoring_observer = None
        try:
            urllib.request.urlopen(url, timeout=5)
        except HTTPError as error:
            assert error.code == 503
            assert json.load(error)["error"] == "native_entry_monitoring_disabled"
        else:
            raise AssertionError("disabled monitoring returned success")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)




def test_native_entry_agent_snapshot_get_returns_compact_evidence():
    from types import SimpleNamespace
    from urllib.error import HTTPError

    now_ms = int(time.time() * 1000)
    history = ((now_ms - 60_000, now_ms - 1_000,
                (("window_unproven", 4),)),)
    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.native_entry_monitoring_observer = SimpleNamespace(_native_stage_history=history)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/api/robot/native-entry-agent-snapshot"
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            result = json.load(response)
        assert result["ok"] is True
        assert result["schema"] == "NATIVE_ENTRY_AGENT_SNAPSHOT_V1"
        assert result["status"] == "OBSERVED"
        assert result["top_reasons"] == [{"reason": "window_unproven", "count": 4}]
        assert result["persistent_reasons"] == []
        server.native_entry_monitoring_observer = None
        with pytest.raises(HTTPError) as error:
            urllib.request.urlopen(url, timeout=5)
        assert error.value.code == 503
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_native_entry_monitoring_get_reports_persistent_reason():
    from types import SimpleNamespace

    history = tuple(
        (i * 60_000, (i + 1) * 60_000,
         (("window_unproven", 3 + i), ("isolated", 1)))
        for i in range(3)
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.native_entry_monitoring_observer = SimpleNamespace(_native_stage_history=history)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/api/robot/native-entry-monitoring"
        with urllib.request.urlopen(url, timeout=5) as response:
            result = json.load(response)
        assert result["persistent_reasons"] == [
            {"reason": "window_unproven", "intervals": 3, "total_count": 12,
             "start_ms": 0, "end_ms": 180_000}
        ]
        assert len(result["intervals"]) == 3
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_robot_protection_health_get_returns_ingress_diagnostics():
    class CoverageHealth:
        def health(self):
            return {
                "healthy": True,
                "covered_symbols": ("BTCUSDT",),
                "coverage_roles": {"BTCUSDT": "EXPOSURE"},
                "unhealthy_symbols": {},
                "ingress": {
                    "capacity": 64,
                    "current_pending": 3,
                    "high_watermark": 11,
                    "max_queue_latency_ms": 4.5,
                    "max_processing_ms": 2.25,
                    "slowest_task_kind": "protection",
                    "slowest_task_label": "Coverage.evaluate",
                    "slowest_task_ms": 2.25,
                    "last_symbol": "BTCUSDT",
                    "last_role": "EXPOSURE",
                    "last_overflow_symbol": None,
                    "last_overflow_role": None,
                },
            }

    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.robot_protection_coverage = CoverageHealth()
    response = {}

    def get_health():
        with urllib.request.urlopen(
            f"http://127.0.0.1:{server.server_port}/api/robot/protection-health"
        ) as result:
            response["status"] = result.status
            response["body"] = json.load(result)

    client = threading.Thread(target=get_health)
    client.start()
    try:
        server.handle_request()
        client.join(timeout=5)

        assert not client.is_alive()
        assert response["status"] == 200
        assert response["body"]["ok"] is True
        assert response["body"]["coverage_roles"] == {"BTCUSDT": "EXPOSURE"}
        assert response["body"]["ingress"]["current_pending"] == 3
        assert response["body"]["ingress"]["high_watermark"] == 11
        assert response["body"]["ingress"]["max_queue_latency_ms"] == 4.5
        assert response["body"]["ingress"]["max_processing_ms"] == 2.25
        assert response["body"]["ingress"]["slowest_task_kind"] == "protection"
        assert response["body"]["ingress"]["slowest_task_label"] == "Coverage.evaluate"
        assert response["body"]["ingress"]["slowest_task_ms"] == 2.25
    finally:
        server.server_close()


def test_accounts_get_returns_authoritative_credential_free_catalog():
    with tempfile.TemporaryDirectory() as temp:
        runtime = _runtime_owner(Path(temp) / "paper.sqlite3")
        server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
        server.runtime = runtime
        response = {}

        def get_accounts():
            with urllib.request.urlopen(
                f"http://127.0.0.1:{server.server_port}/api/accounts"
            ) as result:
                response["status"] = result.status
                response["body"] = json.load(result)

        client = threading.Thread(target=get_accounts)
        client.start()
        try:
            server.handle_request()
            client.join(timeout=5)
            assert response == {"status": 200, "body": {
                "ok": True,
                "active_account_id": "paper",
                "session_generation": 1,
                "accounts": [{
                    "id": "paper",
                    "display_name": "Paper / Virtual",
                    "provider": "PAPER",
                    "environment": "PAPER",
                    "status": "READY",
                }],
            }}
            serialized = json.dumps(response["body"]).lower()
            assert "secret" not in serialized
            assert "credential" not in serialized
        finally:
            server.server_close()
            runtime.close()


def test_accounts_get_fails_closed_for_broken_catalog():
    class BrokenCatalogRuntime:
        def call(self, operation):
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.runtime = BrokenCatalogRuntime()
    response = {}

    def get_accounts():
        try:
            urllib.request.urlopen(
                f"http://127.0.0.1:{server.server_port}/api/accounts"
            )
        except urllib.error.HTTPError as error:
            response["status"] = error.code
            response["body"] = json.load(error)

    client = threading.Thread(target=get_accounts)
    client.start()
    try:
        server.handle_request()
        client.join(timeout=5)
        assert response == {
            "status": 503,
            "body": {"ok": False, "error": "account_catalog_unavailable"},
        }
    finally:
        server.server_close()


def test_accounts_get_allow_lists_fields_and_drops_credential_material():
    class CatalogRuntime:
        def call(self, operation):
            return {
                "active_account_id": "paper",
                "session_generation": 1,
                "api_secret": "must-not-cross-boundary",
                "accounts": [{
                    "id": "paper",
                    "display_name": "Paper / Virtual",
                    "provider": "PAPER",
                    "environment": "PAPER",
                    "status": "READY",
                    "credentialRef": "internal-only",
                }],
            }

    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.runtime = CatalogRuntime()
    response = {}

    def get_accounts():
        with urllib.request.urlopen(
            f"http://127.0.0.1:{server.server_port}/api/accounts"
        ) as result:
            response.update(json.load(result))

    client = threading.Thread(target=get_accounts)
    client.start()
    try:
        server.handle_request()
        client.join(timeout=5)
        serialized = json.dumps(response).lower()
        assert "secret" not in serialized
        assert "credential" not in serialized
        assert set(response["accounts"][0]) == {
            "id", "display_name", "provider", "environment", "status",
        }
    finally:
        server.server_close()


def test_add_bybit_account_persists_inactive_account_without_generation_change():
    class Protector:
        def protect(self, value): return value[::-1]
        def unprotect(self, value): return value[::-1]

    class Validator:
        def validate(self, credentials):
            return ValidatedBybitAccount("TESTNET", True)

    with tempfile.TemporaryDirectory() as temp:
        credential_path = Path(temp) / "accounts.dpapi"
        runtime = _runtime_owner(
            Path(temp) / "paper.sqlite3",
            credential_store=DpapiCredentialStore(credential_path, Protector()),
            account_validator=Validator(),
        )
        try:
            created = runtime.call(lambda owner: owner.add_bybit_account("Test", "key", "secret"))
            replayed = runtime.call(lambda owner: owner.add_bybit_account("Test", "key", "secret"))
            catalog = runtime.call(lambda owner: owner.account_catalog())
            assert created["created"] is True
            assert created["account"] == {
                "id": created["account_id"],
                "display_name": "Test",
                "provider": "BYBIT",
                "environment": "TESTNET",
                "status": "DISCONNECTED",
            }
            assert replayed == {**created, "created": False}
            assert catalog["active_account_id"] == "paper"
            assert catalog["session_generation"] == 1
            assert len(catalog["accounts"]) == 2
            assert catalog["accounts"][1]["environment"] == "TESTNET"
            assert catalog["accounts"][1]["status"] == "DISCONNECTED"
            serialized = json.dumps(catalog).lower()
            assert "secret" not in serialized and '"api_key"' not in serialized
        finally:
            runtime.close()


def test_fresh_trading_capable_validation_stays_disconnected_without_reconciliation():
    class Protector:
        def protect(self, value): return value[::-1]
        def unprotect(self, value): return value[::-1]

    class Validator:
        def validate(self, credentials): return ValidatedBybitAccount("MAINNET", False)

    class MustNotValidateOnStartup:
        def validate(self, credentials): raise AssertionError("startup must not claim fresh validation")

    with tempfile.TemporaryDirectory() as temp:
        credential_path = Path(temp) / "accounts.dpapi"
        database_path = Path(temp) / "paper.sqlite3"
        runtime = _runtime_owner(
            database_path,
            credential_store=DpapiCredentialStore(credential_path, Protector()),
            account_validator=Validator(),
        )
        try:
            runtime.call(lambda owner: owner.add_bybit_account("Main", "key", "secret"))
            fresh = runtime.call(lambda owner: owner.account_catalog())
            assert fresh["accounts"][1]["status"] == "DISCONNECTED"
            assert fresh["active_account_id"] == "paper"
            assert fresh["session_generation"] == 1
        finally:
            runtime.close()

        restarted = _runtime_owner(
            database_path,
            credential_store=DpapiCredentialStore(credential_path, Protector()),
            account_validator=MustNotValidateOnStartup(),
        )
        try:
            catalog = restarted.call(lambda owner: owner.account_catalog())
            assert catalog["accounts"][1]["status"] == "DISCONNECTED"
            assert catalog["active_account_id"] == "paper"
            assert catalog["session_generation"] == 1
            serialized = json.dumps(catalog).lower()
            assert "secret" not in serialized and '"api_key"' not in serialized
        finally:
            restarted.close()


def test_account_post_never_echoes_credentials_on_validation_failure():
    class Runtime:
        def call(self, operation):
            raise AccountValidationError("internal detail must stay private")

    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.runtime = Runtime()
    response = {}

    def post():
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/api/accounts",
            data=json.dumps({"display_name": "Main", "api_key": "submitted-key", "api_secret": "submitted-secret"}).encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            urllib.request.urlopen(request)
        except urllib.error.HTTPError as error:
            response.update(json.load(error))

    client = threading.Thread(target=post)
    client.start()
    try:
        server.handle_request()
        client.join(timeout=5)
        assert response == {"ok": False, "error": "bybit_validation_failed"}
        assert "submitted" not in json.dumps(response)
    finally:
        server.server_close()


def test_account_post_rejects_malformed_payload_without_runtime_call():
    class Runtime:
        def call(self, operation):
            raise AssertionError("runtime must not receive malformed credentials")

    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.runtime = Runtime()
    response = {}

    def post():
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/api/accounts",
            data=json.dumps({"display_name": "Main", "api_key": "key"}).encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            urllib.request.urlopen(request)
        except urllib.error.HTTPError as error:
            response["status"] = error.code
            response["body"] = json.load(error)

    client = threading.Thread(target=post)
    client.start()
    try:
        server.handle_request()
        client.join(timeout=5)
        assert response == {"status": 400, "body": {"ok": False, "error": "invalid_account_payload"}}
    finally:
        server.server_close()


def test_storage_failure_does_not_add_account():
    class FailingStore:
        def load(self): return ()
        def save(self, accounts): raise CredentialStoreError("write failed")

    class Validator:
        def validate(self, credentials): return ValidatedBybitAccount("MAINNET", False)

    with tempfile.TemporaryDirectory() as temp:
        runtime = _runtime_owner(Path(temp) / "paper.sqlite3", credential_store=FailingStore(), account_validator=Validator())
        try:
            with pytest.raises(CredentialStoreError):
                runtime.call(lambda owner: owner.add_bybit_account("Main", "key", "secret"))
            catalog = runtime.call(lambda owner: owner.account_catalog())
            assert [item["id"] for item in catalog["accounts"]] == ["paper"]
        finally:
            runtime.close()


def test_threaded_http_serializes_concurrent_paper_mutations():
    with tempfile.TemporaryDirectory() as temp:
        runtime = _runtime_owner(Path(temp) / "paper.sqlite3")
        server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
        server.runtime = runtime
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        responses: list[dict] = []
        states: list[dict] = []

        def post_market(side: str, action_id: str):
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}/api/market",
                data=json.dumps({
                    "client_action_id": action_id,
                    "symbol": "BTCUSDT",
                    "side": side,
                    "volume": {"unit": "usdt", "amount": "321"},
                    "sizing_reference_price": "64250",
                    "slippage_type": "Percent",
                    "slippage_value": "0.5",
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request) as result:
                responses.append(json.load(result))

        def get_paper_state():
            with urllib.request.urlopen(
                f"http://127.0.0.1:{server.server_port}/api/paper-state?symbol=BTCUSDT"
            ) as result:
                states.append(json.load(result))

        clients = [
            threading.Thread(target=post_market, args=("Buy", "concurrent-buy")),
            threading.Thread(target=post_market, args=("Sell", "concurrent-sell")),
            threading.Thread(target=get_paper_state),
        ]
        try:
            for client in clients:
                client.start()
            for client in clients:
                client.join(timeout=5)
            assert all(not client.is_alive() for client in clients)
            assert len(responses) == 2
            assert len(states) == 1
            assert states[0]["ok"] is True
            assert all(item["status"] == "completed" for item in responses), responses
            assert all(item["reason_code"] != "persistence_failure" for item in responses)
        finally:
            server.shutdown()
            server.server_close()
            runtime.close()


def test_public_orderbook_applies_snapshot_and_incremental_delta():
    book = PublicOrderBookBuffer("ONGUSDT", depth=2)

    assert book.apply_message({
        "topic": "orderbook.2.ONGUSDT",
        "type": "snapshot",
        "ts": 1000,
        "cts": 999,
        "data": {
            "u": 10,
            "seq": 20,
            "b": [["0.105", "30"], ["0.104", "20"], ["0.103", "10"]],
            "a": [["0.106", "40"], ["0.107", "50"], ["0.108", "60"]],
        },
    }) == "APPLIED"

    snapshot = book.snapshot_after(-1, timeout=0)
    assert snapshot["bids"] == [
        {"price": "0.105", "size": "30"},
        {"price": "0.104", "size": "20"},
    ]
    assert snapshot["asks"] == [
        {"price": "0.106", "size": "40"},
        {"price": "0.107", "size": "50"},
    ]
    assert snapshot["timestamp"] == 1000
    assert snapshot["matchingEngineCts"] == 999
    assert snapshot["receivedAt"] >= 1000
    assert snapshot["updateId"] == 10
    assert snapshot["sequence"] == 20
    assert snapshot["version"] == 1
    assert snapshot["bestBid"] == "0.105"
    assert snapshot["bestAsk"] == "0.106"

    assert book.apply_message({
        "topic": "orderbook.2.ONGUSDT",
        "type": "delta",
        "ts": 1001,
        "data": {
            "u": 11,
            "seq": 21,
            "b": [["0.105", "0"], ["0.1045", "25"]],
            "a": [["0.106", "45"]],
        },
    }) == "APPLIED"

    updated = book.snapshot_after(snapshot["version"], timeout=0)
    assert updated["bids"] == [
        {"price": "0.1045", "size": "25"},
        {"price": "0.104", "size": "20"},
    ]
    assert updated["asks"][0] == {"price": "0.106", "size": "45"}
    assert updated["updateId"] == 11
    assert updated["sequence"] == 21


def test_orderbook_update_callback_only_publishes_lightweight_identity():
    book = PublicOrderBookBuffer("ONGUSDT", depth=2)
    publisher_thread = threading.get_ident()
    notifications = []

    def enqueue_only(book_update_id: str) -> None:
        notifications.append((book_update_id, threading.get_ident()))

    book.set_update_consumer(enqueue_only)
    assert book.apply_message({
        "topic": "orderbook.2.ONGUSDT",
        "type": "snapshot",
        "ts": 1000,
        "data": {
            "u": 10,
            "seq": 20,
            "b": [["0.105", "30"]],
            "a": [["0.106", "40"]],
        },
    }) == "APPLIED"

    assert notifications == [("ONGUSDT:20:10", publisher_thread)]


def test_book_update_notification_reaches_serialized_owner_thread():
    publisher_thread = threading.get_ident()

    class RecordingRuntime:
        def __init__(self) -> None:
            self.received = []

        def process_orderbook_update(self, book_update_id: str) -> None:
            self.received.append((book_update_id, threading.get_ident()))

        def close(self) -> None:
            return None

    target = RecordingRuntime()
    runtime = SerializedPaperRuntime(lambda: target)
    try:
        runtime.enqueue_book_update("ONGUSDT:21:11")
        runtime.call(lambda _: None)
        assert target.received == [("ONGUSDT:21:11", runtime._thread.ident)]
        assert target.received[0][1] != publisher_thread
    finally:
        runtime.close()


def test_enqueue_runs_ordered_tasks_on_the_serialized_owner_thread_without_coalescing():
    """enqueue() is the non-blocking ordered admission path Robot protection
    coverage uses instead of the lossy enqueue_book_update coalescing queue:
    every call must survive as a distinct processed item, in arrival order."""
    publisher_thread = threading.get_ident()

    class RecordingRuntime:
        def __init__(self) -> None:
            self.received: list[tuple[int, int]] = []

        def close(self) -> None:
            return None

    target = RecordingRuntime()
    runtime = SerializedPaperRuntime(lambda: target)
    try:
        for index in range(5):
            runtime.enqueue(
                lambda owner, captured=index: owner.received.append(
                    (captured, threading.get_ident())
                )
            )
        runtime.call(lambda _: None)
        assert [item[0] for item in target.received] == [0, 1, 2, 3, 4]
        assert all(item[1] == runtime._thread.ident for item in target.received)
        assert target.received[0][1] != publisher_thread
    finally:
        runtime.close()


def test_enqueue_task_failure_is_isolated_and_does_not_stop_the_owner():
    class RecordingRuntime:
        def __init__(self) -> None:
            self.received: list[str] = []

        def close(self) -> None:
            return None

    target = RecordingRuntime()
    runtime = SerializedPaperRuntime(lambda: target)
    try:
        def failing(_owner: object) -> None:
            raise RuntimeError("boom")

        runtime.enqueue(failing)
        runtime.enqueue(lambda owner: owner.received.append("ok"))
        runtime.call(lambda _: None)
        assert target.received == ["ok"]
    finally:
        runtime.close()


def test_enqueue_is_bounded_and_fails_closed_with_protection_ingress_overflow():
    """Protection ingress must be bounded: once protection_ingress_capacity
    admitted tasks are pending, enqueue() must raise explicitly instead of
    growing the owner's queue without limit, coalescing, or silently
    dropping the event. Capacity frees up again once the owner drains the
    tasks that were actually admitted."""
    release = threading.Event()
    started = threading.Event()

    class BlockingRuntime:
        def close(self) -> None:
            return None

    target = BlockingRuntime()
    runtime = SerializedPaperRuntime(lambda: target, protection_ingress_capacity=2)
    try:
        def blocking_task(_owner: object) -> None:
            started.set()
            assert release.wait(timeout=2)

        runtime.enqueue(
            blocking_task, symbol="BTCUSDT", coverage_role="EXPOSURE",
        )
        assert started.wait(timeout=1)
        runtime.enqueue(
            lambda _owner: None, symbol="ETHUSDT", coverage_role="ENTRY_PENDING",
        )  # pending == capacity (2)

        with pytest.raises(ProtectionIngressOverflow):
            runtime.enqueue(
                lambda _owner: None,
                symbol="EDGEUSDT",
                coverage_role="ENTRY_PENDING",
            )  # would exceed capacity

        saturated = runtime.protection_ingress_metrics()
        assert saturated["current_pending"] == 2
        assert saturated["high_watermark"] == 2
        assert saturated["last_symbol"] == "ETHUSDT"
        assert saturated["last_role"] == "ENTRY_PENDING"
        assert saturated["last_overflow_symbol"] == "EDGEUSDT"
        assert saturated["last_overflow_role"] == "ENTRY_PENDING"

        release.set()
        # call() is FIFO-ordered behind both already-admitted tasks, so its
        # return proves the owner has drained them and capacity is free.
        runtime.call(lambda _: None)
        drained = runtime.protection_ingress_metrics()
        assert drained["current_pending"] == 0
        assert drained["max_queue_latency_ms"] >= 0
        assert drained["max_processing_ms"] >= 0
        runtime.enqueue(lambda _owner: None)
    finally:
        release.set()
        runtime.close()


def test_slow_owner_task_logs_warning_and_reports_slowest_task(monkeypatch, caplog):
    import terminal.runtime.paper_http_server as paper_http_server

    monkeypatch.setattr(paper_http_server, "SLOW_OWNER_TASK_WARNING_MS", 20.0)

    class IdleRuntime:
        def close(self) -> None:
            return None

    def slow_task(_owner: object) -> None:
        time.sleep(0.05)

    runtime = SerializedPaperRuntime(lambda: IdleRuntime())
    try:
        with caplog.at_level("WARNING", logger=paper_http_server.__name__):
            runtime.enqueue(slow_task, symbol="cvxusdt", coverage_role="EXPOSURE")
            runtime.enqueue(lambda _owner: None, symbol="CFGUSDT")
            runtime.call(lambda _: None)

        metrics = runtime.protection_ingress_metrics()
        assert metrics["slowest_task_kind"] == "protection"
        assert metrics["slowest_task_label"].endswith("<locals>.slow_task")
        assert metrics["slowest_task_ms"] >= 40
        assert metrics["slowest_task_ms"] == metrics["max_processing_ms"]
        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        assert "kind=protection task=" in warnings[0] and "<locals>.slow_task" in warnings[0]
        assert "queue_depth=" in warnings[0] and "symbol=CVXUSDT role=EXPOSURE" in warnings[0]
    finally:
        runtime.close()


def test_slow_call_and_book_update_log_warning_and_count_as_slowest(monkeypatch, caplog):
    import terminal.runtime.paper_http_server as paper_http_server

    monkeypatch.setattr(paper_http_server, "SLOW_OWNER_TASK_WARNING_MS", 20.0)

    class SlowBookRuntime:
        def process_orderbook_update(self, book_update_id: str) -> None:
            time.sleep(0.04)

        def close(self) -> None:
            return None

    def slow_call(_owner: object) -> str:
        time.sleep(0.08)
        return "done"

    runtime = SerializedPaperRuntime(lambda: SlowBookRuntime())
    try:
        with caplog.at_level("WARNING", logger=paper_http_server.__name__):
            runtime.enqueue_book_update("book-1")
            assert runtime.call(slow_call) == "done"
            runtime.call(lambda _: None)

        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 2
        assert "kind=book_update task=process_orderbook_update" in warnings[0]
        assert "kind=call task=" in warnings[1] and "<locals>.slow_call" in warnings[1]
        assert all("queue_depth=" in item for item in warnings)

        metrics = runtime.protection_ingress_metrics()
        assert metrics["slowest_task_kind"] == "call"
        assert metrics["slowest_task_label"].endswith("<locals>.slow_call")
        assert metrics["slowest_task_ms"] >= 70
        # Protection-only maxima are untouched by non-protection requests.
        assert metrics["max_processing_ms"] == 0.0
        assert metrics["max_queue_latency_ms"] == 0.0
    finally:
        runtime.close()


def test_owner_diagnostics_failure_is_logged_once_and_owner_keeps_working(monkeypatch, caplog):
    import terminal.runtime.paper_http_server as paper_http_server

    def broken_label(_source: object) -> str:
        raise RuntimeError("label boom")

    # Every task is "slow", so each observation reaches the broken label.
    monkeypatch.setattr(paper_http_server, "SLOW_OWNER_TASK_WARNING_MS", -1.0)
    monkeypatch.setattr(paper_http_server, "_owner_task_label", broken_label)

    class RecordingRuntime:
        def __init__(self) -> None:
            self.received: list[str] = []

        def close(self) -> None:
            return None

    target = RecordingRuntime()
    runtime = SerializedPaperRuntime(lambda: target)
    try:
        with caplog.at_level("WARNING", logger=paper_http_server.__name__):
            assert runtime.call(lambda _: "first") == "first"
            runtime.enqueue(lambda owner: owner.received.append("protection"))
            assert runtime.call(lambda _: "second") == "second"
            runtime.enqueue(lambda owner: owner.received.append("protection-2"))
            assert runtime.call(lambda _: "third") == "third"

        assert runtime._thread.is_alive()
        assert target.received == ["protection", "protection-2"]
        errors = [r for r in caplog.records if r.levelname == "ERROR"]
        assert [r.getMessage() for r in errors] == ["PAPER owner diagnostics failed; disabling"]
        assert not [r for r in caplog.records if r.levelname == "WARNING"]
    finally:
        runtime.close()


class _CoverageTrades:
    def apply_message(self, message: dict) -> str:
        return "IGNORED"

    def snapshot_after(self, after: int) -> list:
        return []

    def close(self) -> None:
        return None


class _CoverageRegistry:
    def __init__(self, symbols: list[str]) -> None:
        self._symbols = {symbol.upper() for symbol in symbols}

    def get(self, symbol: str):
        normalized = symbol.strip().upper()
        if normalized not in self._symbols:
            raise LookupError(normalized)
        return type("Instrument", (), {"symbol": normalized, "tick_size": Decimal("0.01")})()


def _coverage_context(symbol: str, tick_size: Decimal) -> SymbolContext:
    return SymbolContext(symbol, PublicOrderBookBuffer(symbol, depth=50), _CoverageTrades(), {})


def _apply_book_snapshot(book: PublicOrderBookBuffer, *, bid: str, ask: str, update_id: int) -> None:
    assert book.apply_message({
        "topic": f"orderbook.{book.depth}.{book.symbol}",
        "type": "snapshot",
        "ts": update_id,
        "data": {"u": update_id, "seq": update_id, "b": [[bid, "1"]], "a": [[ask, "1"]]},
    }) == "APPLIED"


def _apply_book_delta(book: PublicOrderBookBuffer, *, bid: str, ask: str, update_id: int) -> None:
    assert book.apply_message({
        "topic": f"orderbook.{book.depth}.{book.symbol}",
        "type": "delta",
        "ts": update_id,
        "data": {"u": update_id, "seq": update_id, "b": [[bid, "1"]], "a": [[ask, "1"]]},
    }) == "APPLIED"


class _FakeCoverageRuntime:
    def __init__(self, symbols: list[str] = ()) -> None:
        self.symbols = list(symbols)
        self.crossing_calls: list[tuple[str, str, int]] = []
        self.market_event_calls: list[tuple[str, str, int]] = []
        self.fence_calls: list[tuple[str, str]] = []
        self.recovery_calls: list[tuple[str, str, int, str]] = []
        self.recover_result = True
        self.fail_next_enqueue: BaseException | None = None

    def call(self, operation):
        return operation(self)

    def enqueue(self, operation, **_metadata) -> None:
        if self.fail_next_enqueue is not None:
            failure = self.fail_next_enqueue
            self.fail_next_enqueue = None
            raise failure
        operation(self)

    def robot_protection_coverage_symbols(self) -> tuple[str, ...]:
        return tuple(self.symbols)

    def process_robot_market_event(self, symbol, book, *, event_id, received_at_ms):
        self.market_event_calls.append((symbol, event_id, received_at_ms))
        return self.evaluate_robot_protection_crossing(
            symbol, book, event_id=event_id, received_at_ms=received_at_ms,
        )

    def evaluate_robot_protection_crossing(self, symbol, book, *, event_id, received_at_ms):
        self.crossing_calls.append((symbol, event_id, received_at_ms))
        return None

    def fence_robot_protection_continuity_loss(self, symbol, reason):
        self.fence_calls.append((symbol, reason))
        return True

    def recover_robot_protection_continuity_loss(
        self, symbol, book, *, event_id, received_at_ms, reason,
    ):
        self.recovery_calls.append((symbol, event_id, received_at_ms, reason))
        return self.recover_result


def test_protection_resync_reaps_only_proven_abandoned_pre_limit_arms():
    """An error after coverage arm cannot keep a flat symbol streaming forever."""
    from contextlib import contextmanager
    from terminal.domain.models import Symbol

    class ArmedRuntime(_FakeCoverageRuntime):
        def __init__(self):
            super().__init__()
            self.store = self
            self.active_limits = {"LITEUSDT"}
            self.pending_commands = set()
            self.busy = False

        def robot_shutdown_idle_guard(self):
            @contextmanager
            def guard():
                if self.busy:
                    raise RuntimeError("robot_entry_tick_busy")
                yield
            return guard()

        def load_open_position_projections(self, _account):
            return ()

        def load_unresolved_paper_protection_obligations(self, _account):
            return ()

        def load_unfinished_commands(self):
            from types import SimpleNamespace
            return tuple(
                SimpleNamespace(symbol=Symbol(symbol))
                for symbol in sorted(self.pending_commands)
            )

        def load_active_paper_limits(self, _account, symbol):
            return (object(),) if symbol.value in self.active_limits else ()

    runtime = ArmedRuntime()
    hub = MarketDataHub(
        _CoverageRegistry(["FOLKSUSDT", "LITEUSDT"]),
        _coverage_context, connection_factory=lambda *args, **kwargs: None,
    )
    manager = RobotProtectionCoverageManager(hub, runtime, resync_interval_s=60)
    assert manager.arm_entry_coverage("FOLKSUSDT")
    assert manager.arm_entry_coverage("LITEUSDT")
    assert set(manager.health()["armed_symbols"]) == {"FOLKSUSDT", "LITEUSDT"}

    # An in-flight Robot tick must keep even an apparently empty arm.
    runtime.busy = True
    manager.resync()
    assert set(manager.health()["armed_symbols"]) == {"FOLKSUSDT", "LITEUSDT"}

    runtime.busy = False
    manager.resync()
    # A fresh arm must survive resync until its first LIMIT handover.
    assert set(manager.health()["armed_symbols"]) == {"FOLKSUSDT", "LITEUSDT"}
    import time
    with manager._lock:
        manager._armed_since["FOLKSUSDT"] = time.monotonic() - 500
        manager._armed_since["LITEUSDT"] = time.monotonic() - 500
    manager.resync()
    assert not hub.has_context("FOLKSUSDT")
    assert hub.has_context("LITEUSDT")
    assert manager.health()["armed_symbols"] == ("LITEUSDT",)

    # An unfinished dispatch also preserves a temporarily armed subscription.
    runtime.active_limits.clear()
    runtime.pending_commands.add("LITEUSDT")
    manager.resync()
    assert hub.has_context("LITEUSDT")
    runtime.pending_commands.clear()
    manager.resync()
    assert not hub.has_context("LITEUSDT")
    assert manager.health()["armed_symbols"] == ()
    manager.close()


def test_robot_protection_coverage_manager_retains_released_arm_until_canonical_recovery():
    """Both release/barrier orders keep the context needed by the original fence."""
    for release_before_barrier in (False, True):
        hub = MarketDataHub(
            _CoverageRegistry(["AAVEUSDT"]), _coverage_context,
            connection_factory=lambda *args, **kwargs: None,
        )
        runtime = _FakeCoverageRuntime()
        manager = RobotProtectionCoverageManager(hub, runtime, resync_interval_s=60)
        try:
            assert manager.arm_entry_coverage("AAVEUSDT")
            context = hub.get("AAVEUSDT")
            queued = []
            original_enqueue = runtime.enqueue
            runtime.enqueue = lambda operation, **_kw: queued.append(operation)
            manager._on_disconnect("AAVEUSDT", 1, "WebSocketConnectionClosedException")
            assert len(queued) == 1
            if release_before_barrier:
                manager.release_entry_coverage("AAVEUSDT")
            queued.pop()(runtime)
            if not release_before_barrier:
                manager.release_entry_coverage("AAVEUSDT")
            runtime.enqueue = original_enqueue
            assert manager.health()["armed_symbols"] == ()

            # REST is unavailable: the watchdog must neither drop the context
            # nor claim healthy coverage merely because the arm was released.
            manager._load_authoritative_recovery_snapshot = lambda *_: None
            manager.resync()
            assert hub.has_context("AAVEUSDT")
            assert manager.health()["unhealthy_symbols"] == {
                "AAVEUSDT": "websocket_disconnect:WebSocketConnectionClosedException",
            }
            assert runtime.recovery_calls == []

            # A fresh authoritative snapshot follows the existing recovery
            # path. A refused recovery still retains the subscription.
            runtime.recover_result = False
            _apply_book_snapshot(context.public_orderbook, bid="100", ask="101", update_id=1)
            assert len(runtime.recovery_calls) == 1
            assert not manager.is_healthy()
            manager.resync()
            assert hub.has_context("AAVEUSDT")

            runtime.recover_result = True
            _apply_book_snapshot(context.public_orderbook, bid="100", ask="101", update_id=2)
            assert len(runtime.recovery_calls) == 2
            assert manager.is_healthy()
            manager.resync()
            assert not hub.has_context("AAVEUSDT")
            assert manager.health()["covered_symbols"] == ()
        finally:
            manager.close()


def test_robot_protection_coverage_manager_overflow_fence_survives_retirement_of_pre_limit_arm():
    """AVAAIUSDT fence-377: released entry arm must not orphan a durable fence."""
    from tests.test_continuity_recovery_candidate_snapshot import (
        ACCOUNT, _book, _runtime,
    )

    with tempfile.TemporaryDirectory() as temp:
        runtime = SerializedPaperRuntime(lambda: _runtime(temp))
        hub = MarketDataHub(
            _CoverageRegistry(["AAVEUSDT"]), _coverage_context,
            connection_factory=lambda *args, **kwargs: None,
        )
        manager = RobotProtectionCoverageManager(hub, runtime, resync_interval_s=60)

        def state():
            return runtime.call(lambda owner: owner.store.get_robot_runtime_state(ACCOUNT))

        try:
            assert manager.arm_entry_coverage("AAVEUSDT")
            context = hub.get("AAVEUSDT")
            original_enqueue = runtime.enqueue

            def saturated(*_args, **_kwargs):
                raise ProtectionIngressOverflow("synthetic saturation")

            runtime.enqueue = saturated
            try:
                _apply_book_snapshot(context.public_orderbook, bid="100", ask="101", update_id=1)
            finally:
                runtime.enqueue = original_enqueue

            fenced = state()
            assert fenced.recovery_status == "RECONCILIATION_REQUIRED"
            assert fenced.reason == "ROBOT_PROTECTION_COVERAGE_LOST symbol=AAVEUSDT reason=ingress_overflow"

            # Failed pre-LIMIT caller releases its temporary subscription.
            # No durable order or position exists, but the fence still needs
            # authoritative recovery, not a cosmetic healthy flag.
            manager.release_entry_coverage("AAVEUSDT")
            manager._load_authoritative_recovery_snapshot = lambda *_: None
            manager.resync()
            assert hub.has_context("AAVEUSDT")
            assert manager.health()["unhealthy_symbols"] == {"AAVEUSDT": "ingress_overflow"}
            assert state().version == fenced.version
            assert not manager.is_healthy()

            manager._load_authoritative_recovery_snapshot = (
                lambda *_: ("AAVEUSDT:rest-recovery:1:1", _book("AAVEUSDT"))
            )
            manager.resync()
            assert state().recovery_status == "READY"
            assert manager.is_healthy()
            manager.resync()
            assert not hub.has_context("AAVEUSDT")
            assert runtime.call(
                lambda owner: owner.store.load_robot_trades_with_events_since(ACCOUNT, 0)
            ) == ()
        finally:
            manager.close()
            runtime.close()


def test_disconnect_barrier_cannot_refence_after_durable_ready_recovery():
    """The disconnect publication and its ordered barrier must be atomic.

    Reproduce the PR #1702 review interleaving against a real temporary PAPER
    runtime: pause after ``_unhealthy`` is published, let watchdog recovery
    fence/reconcile/resume READY, then admit the delayed original barrier.
    """
    from tests.test_continuity_recovery_candidate_snapshot import (
        ACCOUNT, _book, _runtime,
    )

    with tempfile.TemporaryDirectory() as temp:
        runtime = SerializedPaperRuntime(lambda: _runtime(temp))
        hub = MarketDataHub(
            _CoverageRegistry(["AAVEUSDT"]), _coverage_context,
            connection_factory=lambda *args, **kwargs: None,
        )
        manager = RobotProtectionCoverageManager(hub, runtime, resync_interval_s=60)
        published = threading.Event()
        release_barrier = threading.Event()
        disconnect_errors: list[BaseException] = []
        original_evidence = manager._continuity_evidence

        def delayed_evidence(symbol, **known):
            published.set()
            assert release_barrier.wait(timeout=5)
            return original_evidence(symbol, **known)

        manager._continuity_evidence = delayed_evidence
        manager._load_authoritative_recovery_snapshot = (
            lambda *_: ("AAVEUSDT:rest-recovery:1:1", _book("AAVEUSDT"))
        )

        def disconnect():
            try:
                manager._on_disconnect("AAVEUSDT", 1, "OSError")
            except BaseException as error:
                disconnect_errors.append(error)

        try:
            assert manager.arm_entry_coverage("AAVEUSDT")
            worker = threading.Thread(target=disconnect)
            worker.start()
            assert published.wait(timeout=5)
            assert manager.health()["unhealthy_symbols"] == {
                "AAVEUSDT": "websocket_disconnect:OSError",
            }

            manager.release_entry_coverage("AAVEUSDT")
            manager.resync()
            # The watchdog must not recover before the exact disconnect
            # barrier is executed, even though its REST snapshot is ready.
            assert not manager.is_healthy()
            assert runtime.call(
                lambda owner: owner.store.get_robot_runtime_state(ACCOUNT).recovery_status
            ) == "READY"

            release_barrier.set()
            worker.join(timeout=5)
            assert not worker.is_alive()
            assert disconnect_errors == []
            # A call is an ordinary owner request; admitted protection tasks
            # drain before it, so this observes the delayed barrier's result.
            assert runtime.call(
                lambda owner: owner.store.get_robot_runtime_state(ACCOUNT).recovery_status
            ) == "RECONCILIATION_REQUIRED"

            manager.resync()
            assert manager.is_healthy()
            assert runtime.call(
                lambda owner: owner.store.get_robot_runtime_state(ACCOUNT).recovery_status
            ) == "READY"
        finally:
            release_barrier.set()
            manager.close()
            runtime.close()


def test_robot_protection_coverage_manager_reads_native_roles_once_per_resync():
    from terminal.runtime.paper_runtime import PaperRuntime

    class NativeCoverageRuntime(_FakeCoverageRuntime):
        # Same exact native relationship: symbols are the keys of roles.
        robot_protection_coverage_symbols = PaperRuntime.robot_protection_coverage_symbols

        def __init__(self):
            super().__init__()
            self.roles = {"BTCUSDT": "EXPOSURE", "ETHUSDT": "ENTRY_PENDING"}
            self.role_reads = 0

        def robot_protection_coverage_roles(self):
            self.role_reads += 1
            return dict(self.roles)

    runtime = NativeCoverageRuntime()
    hub = MarketDataHub(
        _CoverageRegistry(["BTCUSDT", "ETHUSDT"]), _coverage_context,
        connection_factory=lambda *args, **kwargs: None,
    )
    manager = RobotProtectionCoverageManager(hub, runtime, resync_interval_s=60)
    try:
        manager.resync()
        assert runtime.role_reads == 1
        assert manager.health()["coverage_roles"] == runtime.roles
        assert hub.has_context("BTCUSDT")
        assert hub.has_context("ETHUSDT")

        runtime.roles = {"ETHUSDT": "OBLIGATION"}
        manager.resync()
        assert runtime.role_reads == 2
        assert manager.health()["coverage_roles"] == runtime.roles
        assert not hub.has_context("BTCUSDT")
        assert hub.has_context("ETHUSDT")
    finally:
        manager.close()


def test_robot_protection_coverage_manager_subscribes_and_forwards_updates():
    hub = MarketDataHub(
        _CoverageRegistry(["BTCUSDT"]), _coverage_context,
        connection_factory=lambda *args, **kwargs: None,
    )
    runtime = _FakeCoverageRuntime(["BTCUSDT"])
    manager = RobotProtectionCoverageManager(hub, runtime, resync_interval_s=60)

    manager.resync()
    assert hub.has_context("BTCUSDT") is True
    context = hub.get("BTCUSDT")

    _apply_book_snapshot(context.public_orderbook, bid="100", ask="101", update_id=1)

    assert len(runtime.market_event_calls) == 1
    assert len(runtime.crossing_calls) == 1
    symbol, event_id, received_at_ms = runtime.crossing_calls[0]
    assert symbol == "BTCUSDT"
    assert event_id == "BTCUSDT:1:1"
    assert received_at_ms > 0

    manager.close()
    assert hub.has_context("BTCUSDT") is False


def test_robot_protection_coverage_manager_rejects_event_snapshot_identity_mismatch():
    """D2.4 reviewed equivalent: the listener may synchronously snapshot the
    book only if that immutable copy still proves it belongs to the exact
    callback identity. A mismatch is continuity loss, never a best-effort
    reread of mutable current state.
    """
    hub = MarketDataHub(
        _CoverageRegistry(["BTCUSDT"]), _coverage_context,
        connection_factory=lambda *args, **kwargs: None,
    )
    runtime = _FakeCoverageRuntime(["BTCUSDT"])
    manager = RobotProtectionCoverageManager(hub, runtime, resync_interval_s=60)
    manager.resync()
    context = hub.get("BTCUSDT")

    original_snapshot = context.public_orderbook.snapshot

    def mismatched_snapshot():
        payload = original_snapshot()
        if payload["state"] == "READY":
            payload = dict(payload)
            payload["sequence"] = int(payload["sequence"]) + 1
        return payload

    context.public_orderbook.snapshot = mismatched_snapshot

    _apply_book_snapshot(
        context.public_orderbook, bid="100", ask="101", update_id=1,
    )

    assert runtime.crossing_calls == []
    assert manager.is_healthy() is False
    assert manager.health()["unhealthy_symbols"] == {
        "BTCUSDT": "event_identity_mismatch"
    }
    assert runtime.fence_calls == [("BTCUSDT", "event_identity_mismatch")]

    manager.close()


def test_robot_protection_coverage_manager_marks_unhealthy_until_authoritative_snapshot():
    """D2.4: once ingress loses an event, ordinary deltas cannot prove
    continuity. Coverage stays unhealthy and crossing evaluation remains
    fail-closed until a fresh authoritative snapshot is admitted."""
    hub = MarketDataHub(
        _CoverageRegistry(["BTCUSDT"]), _coverage_context,
        connection_factory=lambda *args, **kwargs: None,
    )
    runtime = _FakeCoverageRuntime(["BTCUSDT"])
    manager = RobotProtectionCoverageManager(hub, runtime, resync_interval_s=60)
    manager.resync()
    context = hub.get("BTCUSDT")

    assert manager.is_healthy() is True

    runtime.fail_next_enqueue = ProtectionIngressOverflow("saturated")
    _apply_book_snapshot(context.public_orderbook, bid="100", ask="101", update_id=1)

    assert manager.is_healthy() is False
    health = manager.health()
    assert health["healthy"] is False
    assert health["unhealthy_symbols"] == {"BTCUSDT": "ingress_overflow"}
    # The failed attempt must never have reached the crossing evaluator --
    # fail closed, not a silent drop that still calls through.
    assert runtime.crossing_calls == []

    _apply_book_delta(context.public_orderbook, bid="100", ask="101", update_id=2)
    assert manager.is_healthy() is False
    assert manager.health()["unhealthy_symbols"] == {"BTCUSDT": "ingress_overflow"}
    assert runtime.crossing_calls == []

    _apply_book_snapshot(context.public_orderbook, bid="100", ask="101", update_id=3)
    assert manager.is_healthy() is True
    assert manager.health()["unhealthy_symbols"] == {}
    assert runtime.crossing_calls == []
    assert len(runtime.recovery_calls) == 1
    assert runtime.recovery_calls[0][0] == "BTCUSDT"
    assert runtime.recovery_calls[0][1] == "BTCUSDT:3:3"
    assert runtime.recovery_calls[0][3] == "ingress_overflow"
    assert runtime.fence_calls == [("BTCUSDT", "ingress_overflow")]

    manager.close()


def test_robot_protection_overflow_log_includes_runtime_metrics(caplog):
    hub = MarketDataHub(
        _CoverageRegistry(["BTCUSDT"]), _coverage_context,
        connection_factory=lambda *args, **kwargs: None,
    )
    runtime = _FakeCoverageRuntime(["BTCUSDT"])
    runtime.protection_ingress_metrics = lambda: {
        "capacity": 64,
        "current_pending": 64,
        "high_watermark": 64,
        "slowest_task_kind": "call",
        "slowest_task_label": "slow_owner",
        "slowest_task_ms": 1250.0,
        "candle_cache_hits": 10,
        "candle_cache_misses_owner": 3,
        "last_overflow_symbol": "BTCUSDT",
        "last_overflow_role": "EXPOSURE",
    }
    manager = RobotProtectionCoverageManager(hub, runtime, resync_interval_s=60)
    manager.resync()
    context = hub.get("BTCUSDT")
    runtime.fail_next_enqueue = ProtectionIngressOverflow("saturated")

    try:
        with caplog.at_level("ERROR", logger="terminal.runtime.paper_http_server"):
            _apply_book_snapshot(
                context.public_orderbook, bid="100", ask="101", update_id=1,
            )
        messages = [record.getMessage() for record in caplog.records]
        overflow = next(
            message for message in messages
            if "Robot protection ingress overflow" in message
        )
        assert "symbol=BTCUSDT" in overflow
        assert "role=" in overflow
        assert "current_pending" in overflow
        assert "slow_owner" in overflow
        assert "candle_cache_misses_owner" in overflow
    finally:
        manager.close()


def test_robot_protection_coverage_manager_orders_disconnect_barrier_after_admitted_event():
    """Owner-queue latency must not retroactively invalidate a book event
    already admitted before a real disconnect. The disconnect itself is the
    ordered continuity barrier: old evidence runs first, then admission is
    fenced, new-generation deltas are ignored, and only a fresh snapshot may
    enter fail-safe recovery for the genuinely unknown disconnect interval."""
    hub = MarketDataHub(
        _CoverageRegistry(["BTCUSDT"]), _coverage_context,
        connection_factory=lambda *args, **kwargs: None,
    )
    runtime = _FakeCoverageRuntime(["BTCUSDT"])
    manager = RobotProtectionCoverageManager(hub, runtime, resync_interval_s=60)
    manager.resync()
    context = hub.get("BTCUSDT")

    captured: list = []
    real_enqueue = runtime.enqueue
    runtime.enqueue = lambda operation, **_metadata: captured.append(operation)

    _apply_book_snapshot(context.public_orderbook, bid="100", ask="101", update_id=1)
    assert len(captured) == 1
    assert manager.is_healthy() is True

    # A real disconnect is emitted by MarketDataHub after all old-generation
    # update callbacks have returned, so its barrier is admitted behind them.
    context.reconnect_count = 1
    manager._on_disconnect("BTCUSDT", 1, "OSError")
    assert len(captured) == 2
    assert manager.is_healthy() is False
    assert manager.health()["unhealthy_symbols"] == {
        "BTCUSDT": "websocket_disconnect:OSError"
    }

    # The valid pre-disconnect event is historical evidence and must still be
    # evaluated even though reconnect_count has already advanced.
    captured[0](runtime)
    assert len(runtime.crossing_calls) == 1
    assert runtime.crossing_calls[0][1] == "BTCUSDT:1:1"
    assert runtime.fence_calls == []

    # The next FIFO item is the explicit continuity barrier.
    captured[1](runtime)
    assert runtime.fence_calls == [
        ("BTCUSDT", "websocket_disconnect:OSError")
    ]

    runtime.enqueue = real_enqueue

    # New-generation deltas cannot bypass the gap.
    _apply_book_delta(context.public_orderbook, bid="100", ask="101", update_id=2)
    assert manager.is_healthy() is False
    assert len(runtime.crossing_calls) == 1
    assert runtime.recovery_calls == []

    # A fresh snapshot may enter the existing fail-safe recovery path. It does
    # not claim that the unknown disconnect interval itself was safe.
    _apply_book_snapshot(context.public_orderbook, bid="100", ask="101", update_id=3)
    assert manager.is_healthy() is True
    assert manager.health()["unhealthy_symbols"] == {}
    assert len(runtime.crossing_calls) == 1
    assert len(runtime.recovery_calls) == 1
    assert runtime.recovery_calls[0][1] == "BTCUSDT:3:3"
    assert runtime.recovery_calls[0][3] == "websocket_disconnect:OSError"

    manager.close()

def test_robot_protection_coverage_manager_marks_unhealthy_on_any_admission_failure():
    hub = MarketDataHub(
        _CoverageRegistry(["BTCUSDT"]), _coverage_context,
        connection_factory=lambda *args, **kwargs: None,
    )
    runtime = _FakeCoverageRuntime(["BTCUSDT"])
    manager = RobotProtectionCoverageManager(hub, runtime, resync_interval_s=60)
    manager.resync()
    context = hub.get("BTCUSDT")

    runtime.fail_next_enqueue = RuntimeError("PAPER runtime owner is unavailable")
    _apply_book_snapshot(context.public_orderbook, bid="100", ask="101", update_id=1)

    assert manager.is_healthy() is False
    assert manager.health()["unhealthy_symbols"] == {"BTCUSDT": "admission_failed"}
    assert runtime.fence_calls == [("BTCUSDT", "admission_failed")]

    manager.close()


def test_robot_protection_coverage_manager_keeps_gap_unhealthy_until_recovery_succeeds():
    hub = MarketDataHub(
        _CoverageRegistry(["BTCUSDT"]), _coverage_context,
        connection_factory=lambda *args, **kwargs: None,
    )
    runtime = _FakeCoverageRuntime(["BTCUSDT"])
    manager = RobotProtectionCoverageManager(hub, runtime, resync_interval_s=60)
    manager.resync()
    context = hub.get("BTCUSDT")

    runtime.fail_next_enqueue = ProtectionIngressOverflow("saturated")
    _apply_book_snapshot(context.public_orderbook, bid="100", ask="101", update_id=1)
    assert manager.is_healthy() is False

    runtime.recover_result = False
    _apply_book_snapshot(context.public_orderbook, bid="100", ask="101", update_id=2)
    assert manager.is_healthy() is False
    assert manager.health()["unhealthy_symbols"] == {"BTCUSDT": "ingress_overflow"}

    runtime.recover_result = True
    _apply_book_snapshot(context.public_orderbook, bid="100", ask="101", update_id=3)
    assert manager.is_healthy() is True
    assert len(runtime.recovery_calls) == 2

    manager.close()


def test_robot_protection_coverage_manager_releases_symbol_no_longer_needed():
    hub = MarketDataHub(
        _CoverageRegistry(["BTCUSDT"]), _coverage_context,
        connection_factory=lambda *args, **kwargs: None,
    )
    runtime = _FakeCoverageRuntime(["BTCUSDT"])
    manager = RobotProtectionCoverageManager(hub, runtime, resync_interval_s=60)
    manager.resync()
    assert hub.has_context("BTCUSDT") is True

    runtime.symbols = []
    manager.resync()

    assert hub.has_context("BTCUSDT") is False


def test_robot_protection_coverage_manager_coexists_with_workspace_consumer():
    """The Workspace's own coalescing listener and Robot protection coverage's
    ordered listener must both keep receiving updates on a shared symbol, and
    releasing coverage interest must never sever Workspace's own interest."""
    hub = MarketDataHub(
        _CoverageRegistry(["BTCUSDT"]), _coverage_context,
        connection_factory=lambda *args, **kwargs: None,
    )
    context = hub.subscribe("BTCUSDT")
    workspace_received = []
    context.add_update_listener(
        WorkspaceMarketDataManager._WORKSPACE_LISTENER, workspace_received.append,
    )

    runtime = _FakeCoverageRuntime(["BTCUSDT"])
    manager = RobotProtectionCoverageManager(hub, runtime, resync_interval_s=60)
    manager.resync()

    _apply_book_snapshot(context.public_orderbook, bid="100", ask="101", update_id=1)

    assert len(workspace_received) == 1
    assert len(runtime.crossing_calls) == 1

    manager.close()
    assert hub.has_context("BTCUSDT") is True
    context.remove_update_listener(WorkspaceMarketDataManager._WORKSPACE_LISTENER)
    hub.discard(context)
    assert hub.has_context("BTCUSDT") is False


def test_duplicate_book_update_does_not_repeat_partial_limit_fill():
    with tempfile.TemporaryDirectory() as temp:
        runtime = _runtime_owner(Path(temp) / "paper.sqlite3")
        try:
            def create_limit(owner: PaperRuntime) -> None:
                owner.store.create_paper_limit(
                    client_action_id="runtime-limit-create-1",
                    request_fingerprint="runtime-limit-fingerprint-1",
                    order_id=OrderId("paper-runtime-limit-1"),
                    order_link_id="paper-runtime-link-1",
                    trading_account_id=TradingAccountId("paper"),
                    symbol=Symbol("BTCUSDT"),
                    side=OrderSide.BUY,
                    price=Decimal("65000"),
                    quantity=Decimal("20"),
                    created_at_ms=900,
                )

            runtime.call(create_limit)
            runtime.enqueue_book_update("BTCUSDT:20:10")
            runtime.enqueue_book_update("BTCUSDT:20:10")
            runtime.call(lambda _: None)

            order = runtime.call(
                lambda owner: owner.store.get_paper_limit(
                    "paper-runtime-limit-1", TradingAccountId("paper"),
                )
            )
            assert order is not None
            assert order.filled_quantity == Decimal("10")
            assert order.status == "partially_filled"
            state = runtime.call(lambda owner: owner.paper_state("BTCUSDT"))
            assert state["state_revision"] == 2
        finally:
            runtime.close()


def test_runtime_matcher_and_state_ignore_foreign_account_limit():
    with tempfile.TemporaryDirectory() as temp:
        runtime = _runtime_owner(Path(temp) / "paper.sqlite3")
        try:
            def create_limits(owner: PaperRuntime) -> None:
                for suffix, account in (
                    ("active", TradingAccountId("paper")),
                    ("foreign", TradingAccountId("paper-b")),
                ):
                    owner.store.create_paper_limit(
                        client_action_id=f"matcher-{suffix}",
                        request_fingerprint=f"matcher-fingerprint-{suffix}",
                        order_id=OrderId(f"matcher-order-{suffix}"),
                        order_link_id=f"matcher-link-{suffix}",
                        trading_account_id=account,
                        symbol=Symbol("BTCUSDT"),
                        side=OrderSide.BUY,
                        price=Decimal("65000"),
                        quantity=Decimal("1"),
                        created_at_ms=900,
                    )

            runtime.call(create_limits)
            before = runtime.call(lambda owner: owner.paper_state("BTCUSDT"))
            assert [item["order_id"] for item in before["active_limit_orders"]] == [
                "matcher-order-active"
            ]

            runtime.enqueue_book_update("BTCUSDT:20:10")
            runtime.call(lambda _: None)

            active = runtime.call(lambda owner: owner.store.get_paper_limit(
                "matcher-order-active", TradingAccountId("paper"),
            ))
            foreign = runtime.call(lambda owner: owner.store.get_paper_limit(
                "matcher-order-foreign", TradingAccountId("paper-b"),
            ))
            after = runtime.call(lambda owner: owner.paper_state("BTCUSDT"))
            assert active is not None and active.status == "filled"
            assert foreign is not None and foreign.status == "open"
            assert after["active_limit_orders"] == []
            assert after["position_quantity"] == "1"
        finally:
            runtime.close()


def test_full_limit_fill_advances_revision_with_order_and_position_atomically():
    with tempfile.TemporaryDirectory() as temp:
        runtime = _runtime_owner(Path(temp) / "paper.sqlite3")
        try:
            def create_limit(owner: PaperRuntime) -> None:
                owner.store.create_paper_limit(
                    client_action_id="runtime-full-create-1",
                    request_fingerprint="runtime-full-fingerprint-1",
                    order_id=OrderId("paper-runtime-full-1"),
                    order_link_id="paper-runtime-full-link-1",
                    trading_account_id=TradingAccountId("paper"),
                    symbol=Symbol("BTCUSDT"),
                    side=OrderSide.BUY,
                    price=Decimal("65000"),
                    quantity=Decimal("5"),
                    created_at_ms=900,
                )

            runtime.call(create_limit)
            runtime.enqueue_book_update("BTCUSDT:20:10")
            runtime.call(lambda _: None)

            state = runtime.call(lambda owner: owner.paper_state("BTCUSDT"))
            order = runtime.call(
                lambda owner: owner.store.get_paper_limit(
                    "paper-runtime-full-1", TradingAccountId("paper"),
                )
            )
            assert order is not None
            assert order.status == "filled"
            assert state["active_limit_orders"] == []
            assert state["position_quantity"] == "5"
            assert state["state_revision"] == 2
        finally:
            runtime.close()


class _KlineResponse:
    def __init__(self, candles):
        self._candles = candles

    def raise_for_status(self):
        return None

    def json(self):
        return {"retCode": 0, "result": {"list": self._candles}}


class _KlineSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return _KlineResponse(self.responses.pop(0))


def test_public_klines_load_history_update_current_and_append_new_interval():
    session = _KlineSession([
        [
            ["600000", "1.1", "1.3", "1.0", "1.2", "10", "12"],
            ["300000", "1.0", "1.2", "0.9", "1.1", "10", "11"],
        ],
        [
            ["900000", "1.25", "1.4", "1.2", "1.35", "10", "13"],
            ["600000", "1.1", "1.35", "1.0", "1.25", "10", "12"],
            ["300000", "1.0", "1.2", "0.9", "1.1", "10", "11"],
        ],
    ])
    klines = PublicKlineBuffer(
        "ONGUSDT", history_limit=1000,
        tick_size=Decimal("0.00001"), session=session,
    )

    klines.refresh()
    initial = klines.snapshot()
    assert [item["startTime"] for item in initial["candles"]] == [300000, 600000]
    assert initial["candles"][-1]["close"] == "1.2"
    assert initial["state"] == "READY"
    assert initial["tickSize"] == "0.00001"

    klines.refresh()
    updated = klines.snapshot()
    assert [item["startTime"] for item in updated["candles"]] == [
        300000, 600000, 900000,
    ]
    assert updated["candles"][-2]["close"] == "1.25"
    assert updated["candles"][-1]["close"] == "1.35"
    assert session.calls[0][1]["params"] == {
        "category": "linear", "symbol": "ONGUSDT",
        "interval": "5", "limit": 1000,
    }


def test_public_klines_accept_only_supported_native_intervals():
    for interval in ("1", "5", "15", "60", "D"):
        session = _KlineSession([[
            ["300000", "1", "2", "0.5", "1.5", "10", "15"],
        ]])
        klines = PublicKlineBuffer(
            "ONGUSDT", interval=interval, session=session,
        )
        klines.refresh()
        assert klines.interval == interval
        assert len(klines.snapshot()["candles"]) == 1
        assert session.calls[0][1]["params"]["interval"] == interval
    for interval in ("15s", "3", "120", "W", ""):
        try:
            PublicKlineBuffer("ONGUSDT", interval=interval)
        except ValueError:
            pass
        else:
            raise AssertionError(f"unexpected accepted interval: {interval}")


def test_public_trade_15s_klines_use_utc_buckets_and_raw_execution_ohlc():
    klines = PublicTradeKlineBuffer(
        "ONGUSDT", history_limit=3, tick_size=Decimal("0.00001"),
    )
    klines.add_trades([
        {"timestamp": 74999, "price": "2"},
        {"timestamp": 61000, "price": "1"},
        {"timestamp": 68000, "price": "3"},
        {"timestamp": 75000, "price": "4"},
        {"timestamp": 89999, "price": "2.5"},
    ])
    snapshot = klines.snapshot()
    assert snapshot["interval"] == "15s"
    assert snapshot["source"] == "BYBIT_PUBLIC_TRADES"
    assert snapshot["candles"] == [
        {"startTime": 60000, "open": "1", "high": "3", "low": "1", "close": "2"},
        {"startTime": 75000, "open": "4", "high": "4", "low": "2.5", "close": "2.5"},
    ]


def test_public_orderbook_accepts_newer_noncontiguous_and_ignores_stale_delta():
    book = PublicOrderBookBuffer("ONGUSDT", depth=50)
    snapshot_message = {
        "topic": "orderbook.50.ONGUSDT",
        "type": "snapshot",
        "data": {"u": 100, "seq": 200, "b": [["1", "2"]], "a": [["2", "3"]]},
    }
    assert book.apply_message(snapshot_message) == "APPLIED"

    assert book.apply_message({
        "topic": "orderbook.50.ONGUSDT",
        "type": "delta",
        "data": {"u": 99, "seq": 199, "b": [["1", "0"]], "a": []},
    }) == "IGNORED"

    current = book.snapshot_after(-1, timeout=0)
    assert current["state"] == "READY"
    assert current["bids"] == [{"price": "1", "size": "2"}]
    assert current["updateId"] == 100

    assert book.apply_message({
        "topic": "orderbook.50.ONGUSDT",
        "type": "delta",
        "data": {"u": 102, "seq": 205, "b": [["1", "4"]], "a": []},
    }) == "APPLIED"
    newer = book.snapshot_after(current["version"], timeout=0)
    assert newer["state"] == "READY"
    assert newer["bids"] == [{"price": "1", "size": "4"}]
    assert newer["updateId"] == 102
    assert newer["sequence"] == 205


def test_public_trades_aggregate_side_window_notional_and_sweep_ticks():
    trades = PublicTradeBuffer(
        "ONGUSDT",
        tick_size=Decimal("0.00001"),
        aggregation_window_ms=50,
    )
    trades.add_trades([
        {"id": "buy-1", "seq": 1, "timestamp": 1000, "symbol": "ONGUSDT",
         "side": "BUY", "price": "1.59477", "quantity": "10"},
        {"id": "buy-2", "seq": 2, "timestamp": 1020, "symbol": "ONGUSDT",
         "side": "BUY", "price": "1.59478", "quantity": "20"},
        {"id": "buy-3", "seq": 3, "timestamp": 1049, "symbol": "ONGUSDT",
         "side": "BUY", "price": "1.59480", "quantity": "30"},
        {"id": "buy-late", "seq": 4, "timestamp": 1100, "symbol": "ONGUSDT",
         "side": "BUY", "price": "1.59479", "quantity": "7"},
        {"id": "sell-1", "seq": 5, "timestamp": 1101, "symbol": "ONGUSDT",
         "side": "SELL", "price": "1.59476", "quantity": "5"},
    ])
    trades.flush()

    aggregates = trades.snapshot_after(0)
    assert [item["side"] for item in aggregates] == ["BUY", "BUY", "SELL"]
    first = aggregates[0]
    assert first["trade_count"] == 3
    assert first["started_at_ms"] == 1000
    assert first["ended_at_ms"] == 1049
    assert first["total_quantity"] == "60"
    assert Decimal(first["total_notional_usdt"]) == (
        Decimal("1.59477") * 10
        + Decimal("1.59478") * 20
        + Decimal("1.59480") * 30
    )
    assert first["first_execution_price"] == "1.59477"
    assert first["last_execution_price"] == "1.59480"
    assert first["sweep_low_price"] == "1.59477"
    assert first["sweep_high_price"] == "1.59480"
    assert first["swept_price_range"] == "0.00003"
    assert first["swept_ticks"] == 4
    assert aggregates[1]["trade_count"] == 1
    assert aggregates[2]["trade_count"] == 1


def test_finalized_trade_captures_immutable_latest_book_descriptor():
    book = PublicOrderBookBuffer("ONGUSDT", depth=2)
    book.apply_message({
        "topic": "orderbook.2.ONGUSDT", "type": "snapshot", "ts": 1000,
        "data": {"cts": 999, "u": 10, "seq": 20,
                 "b": [["1", "2"]], "a": [["2", "3"]]},
    })
    trades = PublicTradeBuffer(
        "ONGUSDT", book_descriptor_provider=book.latest_descriptor,
    )
    trades.add_trades([{
        "id": "trade-1", "seq": 30, "timestamp": 1010,
        "received_at_ms": 1020, "symbol": "ONGUSDT", "side": "BUY",
        "price": "1.5", "quantity": "1",
    }])
    trades.flush()
    aggregate = trades.snapshot_after(0)[0]
    correlation = aggregate["book_correlation"]
    assert correlation == {
        "basis": "LATEST_BACKEND_KNOWN_AT_FINALIZATION",
        "book_version": 1, "update_id": 10, "sequence": 20,
        "exchange_ts_ms": 1000, "matching_engine_cts_ms": 999,
        "backend_received_at_ms": book.snapshot()["receivedAt"],
        "best_bid": "1", "best_ask": "2",
    }
    assert aggregate["first_trade_seq"] == 30
    assert aggregate["last_trade_seq"] == 30
    assert aggregate["backend_first_received_at_ms"] == 1020
    assert aggregate["backend_last_received_at_ms"] == 1020
    assert aggregate["finalized_at_ms"] >= 1020

    book.apply_message({
        "topic": "orderbook.2.ONGUSDT", "type": "delta", "ts": 1030,
        "data": {"u": 11, "seq": 21, "b": [["1", "4"]], "a": []},
    })
    assert aggregate["book_correlation"] == correlation
    assert aggregate["book_correlation"]["book_version"] == 1


def test_finalized_trade_allows_unavailable_book_correlation():
    book = PublicOrderBookBuffer("ONGUSDT", depth=2)
    trades = PublicTradeBuffer(
        "ONGUSDT", book_descriptor_provider=book.latest_descriptor,
    )
    trades.add_trades([{
        "id": "trade-1", "seq": 1, "timestamp": 1000,
        "symbol": "ONGUSDT", "side": "SELL", "price": "1", "quantity": "1",
    }])
    trades.flush()
    assert trades.snapshot_after(0)[0]["book_correlation"] is None


import unittest


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(
        unittest.FunctionTestCase(test)
        for test in (
            test_market_post_completes_with_one_durable_execution,
            test_workspace_switch_is_ready_before_atomic_swap_and_stale_consumer_cannot_reactivate,
            test_workspace_consumers_follow_active_generation_across_rapid_symbol_return,
            test_inflight_stale_trade_request_fails_closed_after_generation_changes,
            test_workspace_switch_timeout_preserves_ready_active_session_and_provider,
            test_workspace_switch_http_preserves_structured_semantic_failure,
            test_workspace_state_endpoint_is_read_only_and_reports_authoritative_state,
            test_workspace_activation_failure_rolls_back_provider_and_active_generation,
            test_workspace_candidate_wait_does_not_block_current_read_only_consumers,
            test_health_get_proves_owner_and_returns_allow_listed_identity,
            test_threaded_http_serializes_concurrent_paper_mutations,
            test_public_orderbook_applies_snapshot_and_incremental_delta,
            test_public_orderbook_accepts_newer_noncontiguous_and_ignores_stale_delta,
            test_public_klines_load_history_update_current_and_append_new_interval,
            test_public_klines_accept_only_supported_native_intervals,
            test_public_trade_15s_klines_use_utc_buckets_and_raw_execution_ohlc,
            test_public_trades_aggregate_side_window_notional_and_sweep_ticks,
            test_finalized_trade_captures_immutable_latest_book_descriptor,
            test_finalized_trade_allows_unavailable_book_correlation,
            test_protection_runs_before_queued_ordinary_work_behind_slow_book_update,
            test_protection_latency_is_bounded_by_one_in_flight_ordinary_task,
            test_steady_protection_stream_does_not_overflow_behind_slow_ordinary_backlog,
            test_protection_overflow_still_fails_closed_behind_one_overlong_ordinary_task,
        )
    )


def _wait_for_queued_requests(runtime, count: int) -> None:
    deadline = time.monotonic() + 2
    while runtime._requests.qsize() < count:
        assert time.monotonic() < deadline, "ordinary requests were not queued"
        time.sleep(0.005)


def test_protection_runs_before_queued_ordinary_work_behind_slow_book_update():
    """Root fix for the shared-owner starvation incident: protection events
    admitted while a slow book update runs must not wait behind call()s that
    were queued earlier; each runs exactly once, in admission order."""
    release = threading.Event()
    started = threading.Event()
    order: list[str] = []

    class SlowBookRuntime:
        def process_orderbook_update(self, book_update_id: str) -> None:
            started.set()
            assert release.wait(timeout=2)
            order.append("book")

        def close(self) -> None:
            return None

    runtime = SerializedPaperRuntime(lambda: SlowBookRuntime())
    callers: list[threading.Thread] = []
    try:
        runtime.enqueue_book_update("JNJUSDT:1:1")
        assert started.wait(timeout=1)
        for index in range(3):
            caller = threading.Thread(
                target=runtime.call,
                args=(lambda _owner, captured=index: order.append(f"call-{captured}"),),
            )
            caller.start()
            callers.append(caller)
        _wait_for_queued_requests(runtime, 3)
        for index in range(3):
            runtime.enqueue(
                lambda _owner, captured=index: order.append(f"protection-{captured}"),
                symbol="MUBARAKUSDT", coverage_role="EXPOSURE",
            )

        release.set()
        for caller in callers:
            caller.join(timeout=2)
        runtime.call(lambda _: None)

        assert order[:4] == ["book", "protection-0", "protection-1", "protection-2"]
        assert sorted(order[4:]) == ["call-0", "call-1", "call-2"]
        assert runtime.protection_ingress_metrics()["current_pending"] == 0
    finally:
        release.set()
        runtime.close()


def test_protection_latency_is_bounded_by_one_in_flight_ordinary_task():
    """Measured bound: with a 0.25 s book update in flight and four 0.25 s
    calls queued behind it (1.25 s of ordinary backlog), protection queue
    latency stays within one ordinary task instead of the whole backlog."""
    task_s = 0.25
    started = threading.Event()

    class SlowBookRuntime:
        def process_orderbook_update(self, book_update_id: str) -> None:
            started.set()
            time.sleep(task_s)

        def close(self) -> None:
            return None

    runtime = SerializedPaperRuntime(lambda: SlowBookRuntime())
    callers: list[threading.Thread] = []
    try:
        runtime.enqueue_book_update("JNJUSDT:1:1")
        assert started.wait(timeout=1)
        for _ in range(4):
            caller = threading.Thread(
                target=runtime.call, args=(lambda _owner: time.sleep(task_s),),
            )
            caller.start()
            callers.append(caller)
        _wait_for_queued_requests(runtime, 4)
        runtime.enqueue(lambda _owner: None, symbol="JNJUSDT", coverage_role="EXPOSURE")
        for caller in callers:
            caller.join(timeout=5)
        runtime.call(lambda _: None)  # the protection task has run by now
        assert runtime.protection_ingress_metrics()["current_pending"] == 0

        latency_ms = runtime.protection_ingress_metrics()["max_queue_latency_ms"]
        # One in-flight task plus scheduling slack; FIFO measured ~1240 ms here.
        assert latency_ms < 2 * task_s * 1000, latency_ms
    finally:
        runtime.close()


def test_steady_protection_stream_does_not_overflow_behind_slow_ordinary_backlog():
    """Reproduces the incident shape: a steady protection event stream while
    the owner works through a slow ordinary backlog. FIFO scheduling let the
    stream pile up behind the whole backlog until ingress_overflow; strict
    priority drains it between ordinary tasks, so nothing overflows and every
    event is processed exactly once, in order."""
    task_s = 0.15
    capacity = 8
    events = 30
    processed: list[int] = []

    class IdleRuntime:
        def close(self) -> None:
            return None

    runtime = SerializedPaperRuntime(
        lambda: IdleRuntime(), protection_ingress_capacity=capacity,
    )
    callers: list[threading.Thread] = []
    try:
        for _ in range(10):  # 1.5 s of ordinary backlog
            caller = threading.Thread(
                target=runtime.call, args=(lambda _owner: time.sleep(task_s),),
            )
            caller.start()
            callers.append(caller)
        _wait_for_queued_requests(runtime, 5)
        for index in range(events):  # one event every 50 ms for 1.5 s
            runtime.enqueue(
                lambda _owner, captured=index: processed.append(captured),
                symbol="MUBARAKUSDT", coverage_role="EXPOSURE",
            )
            time.sleep(0.05)
        for caller in callers:
            caller.join(timeout=5)
        runtime.call(lambda _: None)

        assert processed == list(range(events))
        metrics = runtime.protection_ingress_metrics()
        assert metrics["last_overflow_symbol"] is None
        assert metrics["high_watermark"] < capacity
    finally:
        runtime.close()


def test_protection_overflow_still_fails_closed_behind_one_overlong_ordinary_task():
    """Priority does not hide overload: if a single in-flight ordinary task
    outlasts the bound, admission still raises ProtectionIngressOverflow, and
    every admitted event still runs once, in order, before queued calls."""
    release = threading.Event()
    started = threading.Event()
    order: list[str] = []

    class IdleRuntime:
        def close(self) -> None:
            return None

    def blocking_call(_owner: object) -> None:
        started.set()
        assert release.wait(timeout=2)
        order.append("blocking-call")

    runtime = SerializedPaperRuntime(
        lambda: IdleRuntime(), protection_ingress_capacity=2,
    )
    blocker = threading.Thread(target=runtime.call, args=(blocking_call,))
    try:
        blocker.start()
        assert started.wait(timeout=1)
        runtime.enqueue(lambda _owner: order.append("protection-0"), symbol="JNJUSDT")
        runtime.enqueue(lambda _owner: order.append("protection-1"), symbol="JNJUSDT")
        with pytest.raises(ProtectionIngressOverflow):
            runtime.enqueue(lambda _owner: order.append("dropped"), symbol="JNJUSDT")

        release.set()
        blocker.join(timeout=2)
        runtime.call(lambda _owner: order.append("next-call"))

        assert order == ["blocking-call", "protection-0", "protection-1", "next-call"]
        assert runtime.protection_ingress_metrics()["last_overflow_symbol"] == "JNJUSDT"
    finally:
        release.set()
        runtime.close()

def test_backend_shutdown_requires_durable_paper_quiescence():
    """A clear subscription and stopped Robot cannot hide an unsettled order."""
    from types import SimpleNamespace

    class Owner:
        def live_limit_acceptance_diagnostics(self):
            return {"database_identity": "synthetic-paper-db"}

        def robot_runtime_state(self):
            return SimpleNamespace(mode="ROBOT_STOPPED", recovery_status="ROBOT_STOPPED")

        def scanner_status(self):
            return SimpleNamespace(mode="SCANNER_STOPPED")

        def paper_shutdown_blocker(self):
            return "active_or_unknown_paper_limit"

    class Runtime:
        def call(self, fn):
            return fn(Owner())

    class Coverage:
        def shutdown_idle_guard(self):
            from contextlib import nullcontext
            return nullcontext()

        def health(self):
            return {
                "healthy": True, "covered_symbols": [], "armed_symbols": [],
                "unhealthy_symbols": {},
            }

    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.runtime = Runtime()
    server.robot_protection_coverage = Coverage()
    response = {}

    def post():
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/api/runtime/shutdown",
            data=b'{"database_identity":"synthetic-paper-db"}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request) as result:
                response.update(status=result.status, body=json.load(result))
        except urllib.error.HTTPError as exc:
            response.update(status=exc.code, body=json.load(exc))

    client = threading.Thread(target=post)
    client.start()
    try:
        server.handle_request()
        client.join(timeout=5)
        assert not client.is_alive()
        assert response == {
            "status": 409,
            "body": {"ok": False, "error": "runtime_still_required"},
        }
    finally:
        server.server_close()

def test_retire_entry_coverage_requires_durable_autopilot_off():
    """Reactivated admission cannot retire arms even after Scanner/Robot STOP."""
    from contextlib import nullcontext
    from types import SimpleNamespace
    from terminal.runtime.paper_http_server import RobotRouteLegalityError

    class Owner:
        def __init__(self, mode):
            self.store = SimpleNamespace(
                get_robot_autopilot_state=lambda account: SimpleNamespace(mode=mode)
                if mode is not None else None,
            )
        def robot_shutdown_idle_guard(self):
            return nullcontext()
        def live_limit_acceptance_diagnostics(self):
            return {"database_identity": "synthetic-paper-db"}
        def robot_runtime_state(self):
            return SimpleNamespace(mode="ROBOT_STOPPED", recovery_status="ROBOT_STOPPED")
        def scanner_status(self):
            return SimpleNamespace(mode="SCANNER_STOPPED")

    class Runtime:
        def __init__(self, mode):
            self.owner = Owner(mode)
        def call(self, operation):
            return operation(self.owner)

    for mode in ("PAPER_AUTO", "SHADOW", None):
        manager = RobotProtectionCoverageManager.__new__(RobotProtectionCoverageManager)
        manager._runtime = Runtime(mode)
        manager._subscription_lock = threading.RLock()
        manager._armed = {"RISKUSDT"}
        with pytest.raises(RobotRouteLegalityError, match="autopilot_not_durably_off"):
            manager.retire_shutdown_entry_arms("synthetic-paper-db")
        assert manager._armed == {"RISKUSDT"}


def test_runtime_shutdown_rejects_missing_or_malformed_coverage_evidence():
    """A healthy flag alone cannot prove protection coverage quiescence."""
    from contextlib import nullcontext
    from types import SimpleNamespace

    class Owner:
        def live_limit_acceptance_diagnostics(self):
            return {"database_identity": "synthetic-paper-db"}
        def robot_runtime_state(self):
            return SimpleNamespace(mode="ROBOT_STOPPED", recovery_status="ROBOT_STOPPED")
        def scanner_status(self):
            return SimpleNamespace(mode="SCANNER_STOPPED")
        def paper_shutdown_blocker(self):
            return None

    class Runtime:
        def __init__(self):
            self.seals = 0
        def call(self, operation):
            return operation(Owner())
        def seal_shutdown(self):
            self.seals += 1

    class Coverage:
        def __init__(self, snapshot):
            self.snapshot = snapshot
        def shutdown_idle_guard(self):
            return nullcontext()
        def health(self):
            return self.snapshot

    complete = {
        "healthy": True, "covered_symbols": (),
        "armed_symbols": (), "coverage_roles": {}, "unhealthy_symbols": {},
    }
    snapshots = [
        {k: v for k, v in complete.items() if k != missing}
        for missing in ("covered_symbols", "armed_symbols", "coverage_roles",
                        "unhealthy_symbols")
    ] + [
        {**complete, "covered_symbols": None},
        {**complete, "armed_symbols": None},
        {**complete, "coverage_roles": None},
        {**complete, "unhealthy_symbols": None},
        {**complete, "covered_symbols": {}},
        {**complete, "armed_symbols": {}},
        {**complete, "coverage_roles": []},
        {**complete, "coverage_roles": {"BTCUSDT": "ENTRY_PENDING"}},
        {**complete, "covered_symbols": ("BTCUSDT",)},
        {**complete, "armed_symbols": ("BTCUSDT",)},
        {**complete, "unhealthy_symbols": []},
    ]
    for snapshot in snapshots:
        server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
        server.runtime = Runtime()
        server.robot_protection_coverage = Coverage(snapshot)
        server.shutdown = lambda: None
        result = {}
        def post():
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}/api/runtime/shutdown",
                data=b'{"database_identity":"synthetic-paper-db"}',
                headers={"Content-Type": "application/json"}, method="POST",
            )
            try:
                with urllib.request.urlopen(request) as answer:
                    result["status"] = answer.status
                    result["body"] = json.load(answer)
            except urllib.error.HTTPError as exc:
                result["status"] = exc.code
                result["body"] = json.load(exc)
        client = threading.Thread(target=post)
        client.start()
        try:
            server.handle_request()
            client.join(timeout=5)
            assert not client.is_alive()
            assert result == {
                "status": 409,
                "body": {"ok": False, "error": "runtime_still_required"},
            }, snapshot
            assert server.runtime.seals == 0
        finally:
            server.server_close()


def test_shutdown_seals_owner_queue_after_final_quiescence_proof():
    """A queued operation behind the successful final proof cannot run."""
    from terminal.runtime.paper_http_server import SerializedPaperRuntime

    class Owned:
        def close(self):
            pass

    runtime = SerializedPaperRuntime(Owned)
    entered = threading.Event()
    release = threading.Event()
    ran_after_proof = threading.Event()
    results = {}
    def prove_and_seal():
        def operation(_owned):
            entered.set()
            assert release.wait(3)
            runtime.seal_shutdown()
            return "sealed"
        results["proof"] = runtime.call(operation, timeout=5)
    def queued_operation():
        try:
            runtime.call(lambda _owned: ran_after_proof.set(), timeout=5)
        except RuntimeError as exc:
            results["late"] = str(exc)
    first = threading.Thread(target=prove_and_seal)
    second = threading.Thread(target=queued_operation)
    try:
        first.start()
        assert entered.wait(3)
        second.start()
        # Wait for the second call to join the existing owner queue before seal.
        for _ in range(100):
            if runtime._requests.qsize() >= 1:
                break
            time.sleep(0.005)
        assert runtime._requests.qsize() >= 1
        release.set()
        first.join(timeout=5)
        second.join(timeout=5)
        assert not first.is_alive() and not second.is_alive()
        assert results == {
            "proof": "sealed",
            "late": "PAPER shutdown sealed; queued owner work refused",
        }
        assert not ran_after_proof.is_set()
        with pytest.raises(RuntimeError, match="shutdown sealed"):
            runtime.call(lambda _owned: None)
        with pytest.raises(RuntimeError, match="shutdown sealed"):
            runtime.enqueue_book_update("book-1")
        with pytest.raises(RuntimeError, match="shutdown sealed"):
            runtime.enqueue(lambda _owned: None, symbol="BTCUSDT")
    finally:
        release.set()
        first.join(timeout=5)
        second.join(timeout=5)
        runtime.close()


def test_runtime_shutdown_refuses_backend_exit_while_scanner_child_is_active():
    """Direct shutdown cannot bypass the Scanner drain proof in the CLI."""
    from contextlib import nullcontext
    from types import SimpleNamespace

    class Owner:
        def __init__(self, worker_state):
            self.worker_state = worker_state
        def live_limit_acceptance_diagnostics(self):
            return {"database_identity": "synthetic-paper-db"}
        def robot_runtime_state(self):
            return SimpleNamespace(mode="ROBOT_STOPPED", recovery_status="ROBOT_STOPPED")
        def scanner_status(self):
            return SimpleNamespace(mode="SCANNER_STOPPED")
        def scanner_worker_quiescent(self):
            return self.worker_state
        def paper_shutdown_blocker(self):
            return None

    class Runtime:
        def __init__(self, state):
            self.owner = Owner(state)
            self.seals = 0
        def call(self, callback):
            return callback(self.owner)
        def seal_shutdown(self):
            self.seals += 1

    class Coverage:
        def shutdown_idle_guard(self):
            return nullcontext()
        def health(self):
            return {
                "healthy": True, "covered_symbols": (),
                "armed_symbols": (), "coverage_roles": {},
                "unhealthy_symbols": {},
            }

    for worker_state in (False, None, "yes"):
        server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
        server.runtime = Runtime(worker_state)
        server.robot_protection_coverage = Coverage()
        # Refused shutdown must not schedule the server exit.
        server.shutdown = lambda: None
        reply = {}

        def post():
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}/api/runtime/shutdown",
                data=b'{"database_identity":"synthetic-paper-db"}',
                headers={"Content-Type": "application/json"}, method="POST",
            )
            try:
                with urllib.request.urlopen(request) as answer:
                    reply["status"] = answer.status
                    reply["body"] = json.load(answer)
            except urllib.error.HTTPError as error:
                reply["status"] = error.code
                reply["body"] = json.load(error)

        client = threading.Thread(target=post)
        client.start()
        try:
            server.handle_request()
            client.join(timeout=5)
            assert not client.is_alive()
            assert reply == {
                "status": 409,
                "body": {"ok": False, "error": "runtime_still_required"},
            }, worker_state
            assert server.runtime.seals == 0
        finally:
            server.server_close()


@pytest.mark.parametrize("outcome", ("normal", "late_callback", "late_reply", "guard_exit_error"))
def test_runtime_shutdown_seals_only_on_complete_evidence(outcome):
    """No special shutdown API: existing route seals after durable+coverage proof."""
    from contextlib import contextmanager
    from types import SimpleNamespace

    class Owner:
        def live_limit_acceptance_diagnostics(self):
            return {"database_identity": "synthetic-paper-db"}
        def robot_runtime_state(self):
            return SimpleNamespace(mode="ROBOT_STOPPED", recovery_status="ROBOT_STOPPED")
        def scanner_status(self):
            return SimpleNamespace(mode="SCANNER_STOPPED")
        def paper_shutdown_blocker(self):
            return None

    class Runtime:
        def __init__(self):
            self.seals = 0
            self.late = None
        def call(self, fn):
            if outcome == "late_callback":
                self.late = fn
                raise TimeoutError("owner waiter timed out")
            result = fn(Owner())
            if outcome == "late_reply":
                raise TimeoutError("owner reply timed out after seal")
            return result
        def seal_shutdown(self):
            self.seals += 1

    class Coverage:
        @contextmanager
        def shutdown_idle_guard(self):
            yield
            if outcome == "guard_exit_error":
                raise RuntimeError("guard teardown failed after seal")
        def health(self):
            return {"healthy": True, "covered_symbols": (), "armed_symbols": (),
                    "coverage_roles": {}, "unhealthy_symbols": {}}

    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.runtime = Runtime()
    server.robot_protection_coverage = Coverage()
    ended = threading.Event()
    server.shutdown = ended.set
    response = {}

    def post():
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/api/runtime/shutdown",
            data=b'{"database_identity":"synthetic-paper-db"}',
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(request) as answer:
                response["status"] = answer.status
                response["body"] = json.load(answer)
        except urllib.error.HTTPError as exc:
            response["status"] = exc.code
            response["body"] = json.load(exc)
    client = threading.Thread(target=post)
    client.start()
    try:
        server.handle_request()
        client.join(timeout=5)
        assert not client.is_alive()
        if outcome == "late_callback":
            assert response == {"status": 503, "body": {
                "ok": False, "error": "runtime_shutdown_unavailable"}}
            # The original owner callback may still execute after the waiter
            # and both guards have left; it must never strand a sealed server.
            assert server.runtime.late(Owner()) == "runtime_shutdown_cancelled"
            assert server.runtime.seals == 0
            assert not ended.is_set()
        else:
            assert response == {"status": 200, "body": {"ok": True, "shutdown": "scheduled"}}
            assert server.runtime.seals == 1
            assert ended.wait(3)
    finally:
        server.server_close()


@pytest.mark.parametrize("case", ("converged", "still_blocked", "worker", "coverage", "robot", "identity"))
def test_runtime_shutdown_legacy_flat_recovery(case):
    """Repair must be behind all real route guards; its return is not proof."""
    from contextlib import nullcontext

    blocker = "paper_position_not_flat_and_synced"

    class Owner:
        def __init__(self):
            self.repaired = 0
            self.reads = 0

        def live_limit_acceptance_diagnostics(self):
            return {"database_identity": "wrong" if case == "identity" else "synthetic-paper-db"}

        def robot_runtime_state(self):
            return SimpleNamespace(
                mode="ROBOT_RUNNING" if case == "robot" else "ROBOT_STOPPED",
                recovery_status="ROBOT_STOPPED",
            )

        def scanner_status(self):
            return SimpleNamespace(mode="SCANNER_STOPPED")

        def scanner_worker_quiescent(self):
            return case != "worker"

        def paper_shutdown_blocker(self):
            self.reads += 1
            if self.repaired and case == "converged":
                return None
            return blocker

        def reconcile_legacy_flat_paper_positions(self):
            self.repaired += 1
            return ("BTCUSDT",)

    class Runtime:
        def __init__(self):
            self.owner = Owner()
            self.seals = 0

        def call(self, callback):
            return callback(self.owner)

        def seal_shutdown(self):
            self.seals += 1

    class Coverage:
        def shutdown_idle_guard(self):
            return nullcontext()

        def health(self):
            return {"healthy": case != "coverage", "covered_symbols": (),
                    "armed_symbols": (), "coverage_roles": {}, "unhealthy_symbols": {}}

    server = ThreadingHTTPServer(("127.0.0.1", 0), PaperHttpHandler)
    server.runtime = Runtime()
    server.robot_protection_coverage = Coverage()
    ended = threading.Event()
    server.shutdown = ended.set
    response = {}

    def post():
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/api/runtime/shutdown",
            data=b'{"database_identity":"synthetic-paper-db"}',
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(request) as answer:
                response["status"] = answer.status
        except urllib.error.HTTPError as error:
            response["status"] = error.code

    client = threading.Thread(target=post)
    client.start()
    try:
        server.handle_request()
        client.join(timeout=5)
        assert not client.is_alive()
        owner = server.runtime.owner
        attempted = case in ("converged", "still_blocked")
        assert owner.repaired == int(attempted)
        assert owner.reads == (0 if case == "identity" else 2 if attempted else 1)
        assert server.runtime.seals == int(case == "converged")
        if case == "converged":
            assert response["status"] == 200 and ended.wait(3)
        else:
            assert response["status"] == 409 and not ended.is_set()
    finally:
        server.server_close()
