"""Focused, network-free evidence for isolated manual MAIN order lifecycle."""
from decimal import Decimal
from pathlib import Path
import time
from types import SimpleNamespace

import pytest

from terminal.application.manual_main_trading import (
    ManualMainTradeBlocked, ManualMainTradeLedger, ManualMainTrader,
)


ACCOUNT = "bybit-main-one"
BASE = {
    "confirmed": True, "account_id": ACCOUNT, "session_generation": 3,
    "client_action_id": "test-action-0001", "symbol": "BTCUSDT",
}
MARKET = {
    **BASE, "side": "Buy",
    "volume": {"unit": "usdt", "amount": "10"},
    "sizing_reference_price": "100",
}


class FakeValidator:
    def validate(self, _creds):
        return SimpleNamespace(environment="MAINNET", read_only=False)


class FakeAccounts:
    def __init__(self):
        self.stored = SimpleNamespace(
            environment="MAINNET", read_only=False, api_key="test", api_secret="test")
        self._validator = FakeValidator()
        self.snapshot = {
            "account_id": ACCOUNT, "environment": "MAINNET",
            "updated_at_ms": int(time.time() * 1000),
            "status": "READY", "refresh_generation": 3,
            "positions": [{"symbol": "BTCUSDT", "side": "Long", "size": "0.2"}],
            "orders": [{"account_id": ACCOUNT, "symbol": "BTCUSDT",
                        "order_id": "order-exchange-1", "quantity": "0.2",
                        "status": "open"}],
        }

    def _lookup(self, account):
        if account != ACCOUNT:
            raise LookupError("account_unknown")
        return self.stored

    def summary(self, account):
        self._lookup(account)
        return self.snapshot


class FakeBybit:
    def __init__(self, *, fail=False, response=None):
        self.calls = []
        self.fail = fail
        self.response = response or {"retCode": 0, "result": {"orderId": "exchange-1"}}

    def get_instruments_info(self, **kwargs):
        return {"retCode": 0, "result": {"list": [{
            "symbol": kwargs["symbol"],
            "lotSizeFilter": {"qtyStep": "0.01", "minOrderQty": "0.01"},
        }]}}

    def get_tickers(self, **kwargs):
        return {"retCode": 0, "result": {"list": [{
            "symbol": kwargs["symbol"], "markPrice": "100",
        }]}}

    def get_positions(self, **kwargs):
        return {"retCode": 0, "result": {"list": [{
            "symbol": kwargs["symbol"], "side": "Buy", "size": "0.2",
            "positionIdx": 0,
        }]}}

    def place_order(self, **kwargs):
        self.calls.append(("place", kwargs))
        if self.fail:
            raise TimeoutError("exchange status unknown")
        return self.response

    def amend_order(self, **kwargs):
        self.calls.append(("amend", kwargs))
        return self.response

    def cancel_order(self, **kwargs):
        self.calls.append(("cancel", kwargs))
        return self.response

    def set_trading_stop(self, **kwargs):
        self.calls.append(("stop", kwargs))
        return self.response


@pytest.fixture
def setup(tmp_path: Path):
    ledger = ManualMainTradeLedger(tmp_path / "actions.sqlite3")
    accounts = FakeAccounts()
    api = FakeBybit()
    trader = ManualMainTrader(
        accounts, ledger, enabled=True,
        http_factory=lambda **kwargs: api,
    )
    try:
        yield trader, accounts, api, ledger
    finally:
        ledger.close()


def test_market_ack_uses_real_symbol_lot_and_no_duplicate_execution(setup):
    trader, _, api, _ = setup
    result = trader.submit("market", MARKET)
    assert result["status"] == "accepted_pending"
    assert result["order_id"] == "exchange-1"
    assert len(api.calls) == 1
    assert Decimal(api.calls[0][1]["qty"]) == Decimal("0.10")
    assert trader.submit("market", MARKET) == result
    assert len(api.calls) == 1
    with pytest.raises(ManualMainTradeBlocked, match="client_action_conflict"):
        trader.submit("market", {**MARKET, "side": "Sell"})


@pytest.mark.parametrize("operation", ["market", "limit"])
def test_main_transport_allows_first_attempt_but_no_retry(tmp_path, operation):
    # Pybit 5.17.0 _submit_request initializes its attempt budget from
    # max_retries, then sends only inside while retries_attempted > 0.
    # A fake that ignores this option would hide the zero-attempt regression.
    ledger = ManualMainTradeLedger(tmp_path / "actions.sqlite3")
    api = FakeBybit()
    options = []

    def factory(**kwargs):
        options.append(kwargs)
        if kwargs["max_retries"] != 1 or kwargs["force_retry"] is not False:
            raise ValueError("invalid_single_attempt_budget")
        return api

    try:
        trader = ManualMainTrader(FakeAccounts(), ledger, enabled=True,
                                  http_factory=factory)
        payload = MARKET if operation == "market" else {
            **MARKET, "limit_price": "99",
        }
        result = trader.submit(operation, payload)
        assert result["status"] == "accepted_pending"
        assert len(options) == 1
        assert len(api.calls) == 1
        assert trader.submit(operation, payload) == result
        assert len(options) == 1
        assert len(api.calls) == 1
    finally:
        ledger.close()


def test_main_summary_reports_scoped_reconciliation_without_mutation(setup):
    from terminal.runtime.manual_main_read_server import MainReadHandler, PREFIX

    trader, accounts, api, ledger = setup
    other = "bybit-other"
    assert ledger.reconciliation_counts(ACCOUNT) == {"pending": 0, "unknown": 0}
    ledger.reserve(ACCOUNT, "pending-test", "fp1", "limit")
    ledger.reserve(other, "unknown-test", "fp2", "limit")
    ledger.finish(other, "unknown-test", "UNKNOWN", None)
    assert ledger.reconciliation_counts(other) == {"pending": 0, "unknown": 1}

    handler = object.__new__(MainReadHandler)
    handler.path = f"{PREFIX}/accounts/{ACCOUNT}/summary"
    handler.accounts = accounts
    handler.trader = trader
    responses = []
    handler._json = lambda status, body: responses.append((status, body))
    handler.do_GET()
    status, body = responses[-1]
    assert status == 200
    assert body["summary"]["action_reconciliation"] == {"pending": 1, "unknown": 0}
    ledger.finish(ACCOUNT, "pending-test", "UNKNOWN", None)
    handler.do_GET()
    assert responses[-1][1]["summary"]["action_reconciliation"] == {"pending": 0, "unknown": 1}
    with pytest.raises(ManualMainTradeBlocked, match="main_reconciliation_required"):
        trader.submit("market", MARKET)
    assert api.calls == []


@pytest.mark.parametrize("match", ["exact", "empty", "wrong_link"])
def test_main_unknown_evidence_is_read_only_and_exact(setup, match):
    from terminal.runtime.manual_main_read_server import MainReadHandler, PREFIX

    trader, accounts, api, ledger = setup
    action = MARKET["client_action_id"]
    ledger.reserve(ACCOUNT, action, "fp", "limit")
    ledger.finish(ACCOUNT, action, "UNKNOWN", None)
    ledger.reserve("bybit-other", "other-action", "fp2", "market")
    reads = []

    def read(**kwargs):
        reads.append(kwargs)
        row = {"orderLinkId": action if match == "exact" else "unrelated",
               "orderId": "exchange-1", "symbol": "BTCUSDT", "orderType": "Limit",
               "orderStatus": "Filled", "cumExecQty": "0.1"}
        return {"retCode": 0, "result": {"category": "linear",
                 "list": [] if match == "empty" else [row]}}

    api.get_open_orders = read
    api.get_order_history = read
    handler = object.__new__(MainReadHandler)
    handler.path = f"{PREFIX}/accounts/{ACCOUNT}/reconciliation-evidence"
    handler.accounts = accounts
    handler.trader = trader
    responses = []
    handler._json = lambda status, body: responses.append((status, body))
    handler.do_GET()
    status, body = responses[-1]
    assert status == 200
    evidence = body["evidence"]
    assert evidence["action_id"] == action
    assert evidence["operation"] == "limit"
    assert evidence["state"] == "UNKNOWN"
    expected = {"exact": "MATCHED", "empty": "NOT_FOUND_INCONCLUSIVE",
                "wrong_link": "AMBIGUOUS"}[match]
    assert {row["status"] for row in evidence["sources"].values()} == {expected}
    assert reads == [{"category": "linear", "settleCoin": "USDT",
                      "orderLinkId": action, "limit": 50}] * 2
    assert ledger.reconciliation_counts(ACCOUNT) == {"pending": 0, "unknown": 1}
    with pytest.raises(ManualMainTradeBlocked, match="main_reconciliation_required"):
        trader.submit("market", {**MARKET, "client_action_id": "test-action-next"})
    assert api.calls == []


def test_pending_and_non_create_operations_do_not_query_by_client_id(setup):
    trader, _, api, ledger = setup
    action = MARKET["client_action_id"]
    ledger.reserve(ACCOUNT, action, "fp", "stop")
    assert trader.reconciliation_evidence(ACCOUNT)["status"] == "EXACT_ORDER_LINK_UNAVAILABLE"
    ledger.finish(ACCOUNT, action, "UNKNOWN", None)
    assert trader.reconciliation_evidence(ACCOUNT)["status"] == "EXACT_ORDER_LINK_UNAVAILABLE"
    assert ledger.reconciliation_counts(ACCOUNT) == {"pending": 0, "unknown": 1}
    assert api.calls == []


@pytest.mark.parametrize("operation", ["market", "limit"])
def test_http_journal_fence_reports_blocked_new_action_without_dispatch(setup, operation):
    import io
    import json
    from terminal.runtime.manual_main_read_server import MainReadHandler

    trader, _, api, ledger = setup
    ledger.reserve(ACCOUNT, "previous-action", "fp", "limit")
    ledger.finish(ACCOUNT, "previous-action", "UNKNOWN", None)
    request = MARKET if operation == "market" else {**MARKET, "limit_price": "99"}
    raw = json.dumps(request).encode()
    handler = object.__new__(MainReadHandler)
    handler.trader = trader
    handler.headers = {
        "Host": "terminal.example", "Origin": "https://terminal.example",
        "Content-Type": "application/json", "Content-Length": str(len(raw)),
    }
    handler.rfile = io.BytesIO(raw)
    responses = []
    handler._json = lambda status, body: responses.append((status, body))
    handler._trade(operation)
    assert responses == [(409, {
        "ok": False, "error": "main_reconciliation_required", "status": "blocked",
        "reason_code": "main_reconciliation_required", "command_id": None,
        "order_link_id": None, "reconciliation_required": False,
    })]
    assert ledger.reconciliation_counts(ACCOUNT) == {"pending": 0, "unknown": 1}
    assert api.calls == []


def test_reconciliation_read_failure_is_not_zero(tmp_path):
    ledger = ManualMainTradeLedger(tmp_path / "actions.sqlite3")
    ledger.close()
    assert ledger.reconciliation_counts(ACCOUNT) is None


def test_exchange_timeout_is_fenced_without_retry_across_restart(tmp_path):
    path = tmp_path / "actions.sqlite3"
    accounts = FakeAccounts()
    api = FakeBybit(fail=True)
    first = ManualMainTradeLedger(path)
    trader = ManualMainTrader(accounts, first, enabled=True,
                              http_factory=lambda **kwargs: api)
    result = trader.submit("market", MARKET)
    assert result["status"] == "unknown"
    assert result["reconciliation_required"] is True
    first.close()
    second = ManualMainTradeLedger(path)
    try:
        restarted = ManualMainTrader(
            accounts, second, enabled=True,
            http_factory=lambda **kwargs: api)
        assert restarted.submit("market", MARKET)["status"] == "unknown"
        with pytest.raises(ManualMainTradeBlocked, match="main_reconciliation_required"):
            restarted.submit("market", {**MARKET, "client_action_id": "test-action-0002"})
        assert len(api.calls) == 1
    finally:
        second.close()


def test_missing_owner_confirmation_or_permission_never_trades(setup):
    trader, accounts, api, _ = setup
    with pytest.raises(ManualMainTradeBlocked, match="owner_confirmation_required"):
        trader.submit("market", {**MARKET, "confirmed": False})
    accounts.stored.read_only = True
    with pytest.raises(ManualMainTradeBlocked, match="credentials_not_authorized"):
        trader.submit("market", MARKET)
    assert api.calls == []


def test_session_gate_precedes_exchange_and_manual_volume_has_no_ceiling(setup):
    trader, _, api, _ = setup
    with pytest.raises(ManualMainTradeBlocked, match="stale_main_account_authority"):
        trader.submit("market", {**MARKET, "session_generation": 2})
    assert api.calls == []
    result = trader.submit("market", {**MARKET, "volume": {"unit": "usdt", "amount": "1000"}})
    assert result["status"] == "accepted_pending"
    assert Decimal(api.calls[0][1]["qty"]) == Decimal("10")


def test_limit_and_price_amend_have_no_artificial_ceiling(setup):
    trader, _, api, _ = setup
    limit = {**MARKET, "volume": {"unit": "usdt", "amount": "1000"}, "limit_price": "120"}
    assert trader.submit("limit", limit)["status"] == "accepted_pending"
    assert Decimal(api.calls[0][1]["qty"]) == Decimal("10")
    amend = {**BASE, "client_action_id": "test-action-0002",
             "order_id": "order-exchange-1", "limit_price": "1000"}
    assert trader.submit("limit/amend", amend)["status"] == "accepted_pending"
    assert api.calls[1][1]["price"] == "1000"
    assert "qty" not in api.calls[1][1]


def test_full_close_uses_exchange_verified_reduce_only_order(setup):
    trader, _, api, _ = setup
    result = trader.submit("full-close", BASE)
    assert result["status"] == "accepted_pending"
    assert len(api.calls) == 1
    order = api.calls[0][1]
    assert order["reduceOnly"] is True
    assert order["side"] == "Sell"
    assert order["qty"] == "0.2"
    assert order["positionIdx"] == 0


def test_disabled_gateway_never_issues_commands(setup):
    _, accounts, api, ledger = setup
    trader = ManualMainTrader(accounts, ledger, enabled=False,
                              http_factory=lambda **kwargs: api)
    with pytest.raises(ManualMainTradeBlocked, match="manual_main_live_disabled"):
        trader.submit("market", MARKET)
    assert api.calls == []


def test_stop_take_and_cancel_send_only_account_scoped_mutations(setup):
    trader, _, api, _ = setup
    stop = {**BASE, "stop_loss": "99", "take_profit": None}
    assert trader.submit("stop", stop)["status"] == "accepted_pending"
    assert api.calls[0][0] == "stop"
    assert api.calls[0][1]["stopLoss"] == "99"
    assert "takeProfit" not in api.calls[0][1]
    cancel = {**BASE, "client_action_id": "test-action-0002",
              "order_id": "order-exchange-1"}
    assert trader.submit("limit/cancel", cancel)["status"] == "accepted_pending"
    assert api.calls[1][0] == "cancel"

def test_cached_or_cross_account_ready_is_not_live_trading_authority(setup):
    trader, accounts, api, _ = setup
    fresh = accounts.snapshot["updated_at_ms"]
    for bad in [
        {"updated_at_ms": fresh - 31_000},
        {"updated_at_ms": fresh + 5_000},
        {"updated_at_ms": None},
        {"account_id": "bybit-different"},
        {"environment": "PAPER"},
    ]:
        original = dict(accounts.snapshot)
        accounts.snapshot.update(bad)
        try:
            assert trader.can_trade(ACCOUNT) is False
            with pytest.raises(ManualMainTradeBlocked, match="stale_main_account_authority"):
                trader.submit("market", MARKET)
        finally:
            accounts.snapshot = original
    assert api.calls == []


def test_fresh_main_snapshot_allows_independent_manual_capability(setup):
    trader, accounts, _, _ = setup
    assert trader.can_trade(ACCOUNT) is True
    accounts.stored.environment = "TESTNET"
    assert trader.can_trade(ACCOUNT) is False


def test_protected_main_policy_persists_across_loads_and_preserves_disable(tmp_path, monkeypatch):
    import json
    import os
    from terminal.application.manual_main_policy import load_manual_main_policy

    path = tmp_path / "manual-main-policy.json"
    monkeypatch.setenv("BYBITSCANNER_MANUAL_MAIN_TRADING_ENABLED", "1")
    monkeypatch.setenv("BYBITSCANNER_MANUAL_MAIN_MAX_ORDER_USDT", "100")
    assert load_manual_main_policy(path, uid=os.geteuid()) is False
    for enabled in (True, False):
        path.write_text(json.dumps({"version": 2, "enabled": enabled}))
        path.chmod(0o644)
        for _ in range(2):
            assert load_manual_main_policy(path, uid=os.geteuid()) is enabled
    path.write_text('{"version":1,"enabled":false,"max_order_usdt":"0"}')
    assert load_manual_main_policy(path, uid=os.geteuid()) is False
    path.unlink()
    assert load_manual_main_policy(path, uid=os.geteuid()) is False


@pytest.mark.parametrize("payload", [
    '{"version":1,"enabled":true,"max_order_usdt":"100"}',
    '{"version":2,"enabled":"true"}',
    '{"version":2,"enabled":true,"enabled":false}',
    '{"version":1,"enabled":true,"max_order_usdt":"NaN"}',
    '{"version":1,"enabled":true,"max_order_usdt":"Infinity"}',
    '{"version":1,"enabled":true,"max_order_usdt":100}',
    '{"version":1,"enabled":"true","max_order_usdt":"100"}',
    '{"version":1,"enabled":false,"enabled":true,"max_order_usdt":"100"}',
    '{"version":2,"enabled":true,"max_order_usdt":"100"}',
    '{"version":1,"enabled":true,"max_order_usdt":"100","paper":true}',
    '{',
])
def test_main_policy_rejects_malformed_authority(tmp_path, payload):
    import os
    from terminal.application.manual_main_policy import ManualMainPolicyError, load_manual_main_policy
    path = tmp_path / "manual-main-policy.json"
    path.write_text(payload)
    path.chmod(0o644)
    with pytest.raises(ManualMainPolicyError):
        load_manual_main_policy(path, uid=os.geteuid())


def test_main_policy_rejects_untrusted_file_and_directory(tmp_path):
    import os
    from terminal.application.manual_main_policy import ManualMainPolicyError, load_manual_main_policy
    path = tmp_path / "manual-main-policy.json"
    path.write_text('{"version":1,"enabled":true,"max_order_usdt":"100"}')
    path.chmod(0o666)
    with pytest.raises(ManualMainPolicyError, match="main_policy_file_untrusted"):
        load_manual_main_policy(path, uid=os.geteuid())
    path.chmod(0o644)
    link = tmp_path / "link.json"
    link.symlink_to(path)
    with pytest.raises(ManualMainPolicyError):
        load_manual_main_policy(link, uid=os.geteuid())
    with pytest.raises(ManualMainPolicyError):
        load_manual_main_policy(path, uid=os.geteuid() + 1)
    tmp_path.chmod(0o777)
    try:
        with pytest.raises(ManualMainPolicyError, match="main_policy_directory_untrusted"):
            load_manual_main_policy(path, uid=os.geteuid())
    finally:
        tmp_path.chmod(0o700)


def test_main_worker_restarts_from_the_same_protected_policy_without_orders(tmp_path, monkeypatch):
    import json
    import os
    from terminal.application.manual_main_policy import load_manual_main_policy, manual_main_policy_revision
    from terminal.runtime import manual_main_read_server as server

    path = tmp_path / "policy.json"
    tmp_path.chmod(0o700)
    monkeypatch.setenv("BYBITSCANNER_MAIN_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("BYBITSCANNER_PAPER_DB", raising=False)
    monkeypatch.setattr(server, "load_manual_main_policy",
                        lambda: load_manual_main_policy(path, uid=os.geteuid()))
    monkeypatch.setattr(server, "create_main_credential_store", lambda *_args: None)
    monkeypatch.setattr(server, "LiveAccountProjectionStore", lambda *_args, **_kw: None)
    monkeypatch.setattr(server, "ModeAccountPreferenceStore", lambda *_args: None)
    monkeypatch.setattr(server, "ManualMainAccounts",
                        lambda *_args, **_kw: SimpleNamespace(close=lambda: None))
    observed = []

    def serve(_accounts, *, trader, policy_revision):
        observed.append((bool(trader and trader.enabled), policy_revision))

    monkeypatch.setattr(server, "serve", serve)
    server.main()
    assert observed[-1] == (False, manual_main_policy_revision(False))
    assert not (tmp_path / "main.actions.sqlite3").exists()
    for enabled in (True, True, False):
        path.write_text(json.dumps({"version": 2, "enabled": enabled}))
        path.chmod(0o644)
        server.main()
        assert observed[-1] == (enabled, manual_main_policy_revision(enabled))
    assert (tmp_path / "main.actions.sqlite3").exists()
    path.write_text("invalid policy")
    server.main()
    assert observed[-1] == (False, None)


def test_legacy_recovery_preserves_original_identity_and_never_replays(setup):
    from terminal.application.manual_main_trading import LEGACY_ZERO_ATTEMPT_ACTION
    import hashlib
    import json

    trader, _, api, ledger = setup
    request = {**MARKET, "client_action_id": LEGACY_ZERO_ATTEMPT_ACTION, "limit_price": "99"}
    fingerprint = hashlib.sha256(json.dumps(
        {"operation": "limit", "payload": request},
        sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode()).hexdigest()
    ledger.reserve(ACCOUNT, LEGACY_ZERO_ATTEMPT_ACTION, fingerprint, "limit")
    ledger.finish(ACCOUNT, LEGACY_ZERO_ATTEMPT_ACTION, "UNKNOWN", None)
    ledger.reserve("bybit-other", "other-unresolved", "a" * 64, "limit")
    ledger.finish("bybit-other", "other-unresolved", "UNKNOWN", None)
    with pytest.raises(ManualMainTradeBlocked, match="identity_changed"):
        ledger.reconcile_legacy_zero_attempt((ACCOUNT, "b" * 64), "c" * 64)
    assert ledger.reconciliation_counts(ACCOUNT) == {"pending": 0, "unknown": 1}
    ledger.reconcile_legacy_zero_attempt((ACCOUNT, fingerprint), "c" * 64)
    assert ledger.reconciliation_counts(ACCOUNT) == {"pending": 0, "unknown": 0}
    assert ledger.reconciliation_counts("bybit-other") == {"pending": 0, "unknown": 1}
    original = trader.submit("limit", request)
    assert original["status"] == "rejected"
    assert original["reason_code"] == "historical_transport_not_dispatched"
    assert original["order_id"] is None
    assert api.calls == []
    with pytest.raises(ManualMainTradeBlocked):
        ledger.reconcile_legacy_zero_attempt((ACCOUNT, fingerprint), "c" * 64)
    assert ledger._conn.execute(
        "SELECT previous_state,resolved_state,fingerprint,proof_sha256 FROM manual_main_legacy_recovery"
    ).fetchall() == [("UNKNOWN", "NOT_DISPATCHED", fingerprint, "c" * 64)]


@pytest.mark.parametrize("operation,state", [("market", "UNKNOWN"), ("limit", "PENDING")])
def test_legacy_recovery_refuses_wrong_operation_or_state(setup, operation, state):
    from terminal.application.manual_main_trading import LEGACY_ZERO_ATTEMPT_ACTION

    _, _, api, ledger = setup
    ledger.reserve(ACCOUNT, LEGACY_ZERO_ATTEMPT_ACTION, "a" * 64, operation)
    if state == "UNKNOWN":
        ledger.finish(ACCOUNT, LEGACY_ZERO_ATTEMPT_ACTION, "UNKNOWN", None)
    with pytest.raises(ManualMainTradeBlocked, match="identity_mismatch"):
        ledger.reconcile_legacy_zero_attempt((ACCOUNT, "a" * 64), "b" * 64)
    assert ledger.reconciliation_counts(ACCOUNT)[state.lower()] == 1
    assert api.calls == []
