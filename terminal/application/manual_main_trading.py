"""Account-isolated, at-most-once manual Bybit MAIN command boundary.

No Scanner/Robot/PAPER imports or data writes. Disabled unless separately armed
by a protected host policy; a checked-in release never enables LIVE.
UNKNOWN outcomes stay fenced across restarts and must not be replayed.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from pathlib import Path

from terminal.exchange.bybit_v5_adapter import BybitCredentials, BybitV5ReadAdapter
from terminal.domain.models import TradingAccountId

_ACTION = re.compile(r"[A-Za-z0-9_-]{8,36}\Z")
_SYMBOL = re.compile(r"[A-Z0-9]{2,22}\Z")
_OPERATIONS = frozenset({
    "market", "limit", "limit/amend", "limit/cancel",
    "stop", "stop/amend", "stop/delete",
    "take", "take/amend", "take/delete", "full-close",
})


# One incident only: #930, old attested build with a zero-attempt Pybit transport.
# Never use this identity for generic reconciliation or automatic recovery.
LEGACY_ZERO_ATTEMPT_ACTION = "6ee7773f-664d-4bc2-9362-48aeb75b4a75"
LEGACY_ZERO_ATTEMPT_BUILD = "16394fa439386203fbee751f6f63e398c75d9097"


class ManualMainTradeBlocked(ValueError):
    pass


def _fresh_main_snapshot(snapshot: dict | None, account_id: str, *,
                         now_ms: int | None = None) -> bool:
    """A cached READY label alone is never authority to submit real orders."""
    if not isinstance(snapshot, dict):
        return False
    at = snapshot.get("updated_at_ms")
    now = int(time.time() * 1000) if now_ms is None else now_ms
    return (
        snapshot.get("account_id") == account_id
        and snapshot.get("environment") == "MAINNET"
        and snapshot.get("status") == "READY"
        and type(snapshot.get("refresh_generation")) is int
        and snapshot["refresh_generation"] > 0
        and type(at) is int
        and 0 <= now - at <= 30_000
    )


def _require(value, reason: str) -> None:
    if not value:
        raise ManualMainTradeBlocked(reason)


def _positive(value, label: str) -> Decimal:
    try:
        _require(isinstance(value, str), label + "_invalid")
        v = Decimal(value)
        _require(v.is_finite() and v > 0, label + "_invalid")
        return v
    except (InvalidOperation, TypeError) as exc:
        raise ManualMainTradeBlocked(label + "_invalid") from exc


def _number(value: Decimal) -> str:
    return format(value, "f")


class ManualMainTradeLedger:
    """Single durable decision before any exchange call. No unknown replay."""

    def __init__(self, path: Path) -> None:
        _require(path.parent.is_dir() and not path.parent.is_symlink()
                 and not path.parent.stat().st_mode & 0o077,
                 "main_ledger_directory_not_private")
        self._conn = sqlite3.connect(str(path), isolation_level=None, timeout=5, check_same_thread=False)
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute("PRAGMA journal_mode=DELETE")
        self._conn.execute("""CREATE TABLE IF NOT EXISTS manual_main_actions (
            account_id TEXT NOT NULL, action_id TEXT NOT NULL,
            fingerprint TEXT NOT NULL, operation TEXT NOT NULL,
            state TEXT NOT NULL, order_id TEXT,
            PRIMARY KEY (account_id, action_id))""")
        self._lock = threading.RLock()

    def reserve(self, account: str, action_id: str, fingerprint: str, operation: str) -> tuple[str, str | None]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT fingerprint, state, order_id FROM manual_main_actions WHERE account_id=? AND action_id=?",
                    (account, action_id),
                ).fetchone()
                if row is not None:
                    _require(row[0] == fingerprint, "client_action_conflict")
                    self._conn.execute("COMMIT")
                    return row[1], row[2]
                unresolved = self._conn.execute(
                    "SELECT 1 FROM manual_main_actions WHERE account_id=? AND state IN ('PENDING','UNKNOWN') LIMIT 1",
                    (account,),
                ).fetchone()
                _require(unresolved is None, "main_reconciliation_required")
                self._conn.execute(
                    "INSERT INTO manual_main_actions VALUES (?,?,?,?,?,NULL)",
                    (account, action_id, fingerprint, operation, "PENDING"),
                )
                self._conn.execute("COMMIT")
                return "NEW", None
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def finish(self, account: str, action_id: str, status: str, order_id: str | None) -> None:
        _require(status in {"ACKNOWLEDGED", "UNKNOWN", "REJECTED"}, "invalid_action_outcome")
        with self._lock:
            self._conn.execute(
                "UPDATE manual_main_actions SET state=?,order_id=? WHERE account_id=? AND action_id=? AND state='PENDING'",
                (status, order_id, account, action_id),
            )

    def reconciliation_counts(self, account_id: str) -> dict[str, int] | None:
        """Read only: unavailable evidence is never reported as zero."""
        try:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT state, COUNT(*) FROM manual_main_actions "
                    "WHERE account_id=? AND state IN ('PENDING','UNKNOWN') GROUP BY state",
                    (account_id,),
                ).fetchall()
        except sqlite3.Error:
            return None
        counts = {"pending": 0, "unknown": 0}
        for state, count in rows:
            counts[state.lower()] = count
        return counts

    def unresolved_actions(self, account_id: str) -> list[tuple[str, str, str]]:
        with self._lock:
            return self._conn.execute(
                "SELECT action_id, operation, state FROM manual_main_actions "
                "WHERE account_id=? AND state IN ('PENDING','UNKNOWN') LIMIT 2",
                (account_id,),
            ).fetchall()

    @staticmethod
    def _legacy_zero_attempt_identity(conn) -> tuple[str, str]:
        rows = conn.execute(
            "SELECT account_id,fingerprint,operation,state,order_id FROM manual_main_actions "
            "WHERE action_id=?", (LEGACY_ZERO_ATTEMPT_ACTION,),
        ).fetchall()
        _require(len(rows) == 1, "legacy_main_action_not_unique")
        account, fingerprint, operation, state, order_id = rows[0]
        _require(isinstance(account, str) and account.startswith("bybit-")
                 and isinstance(fingerprint, str)
                 and re.fullmatch(r"[0-9a-f]{64}", fingerprint) is not None
                 and operation == "limit" and state == "UNKNOWN" and order_id is None,
                 "legacy_main_identity_mismatch")
        unresolved = conn.execute(
            "SELECT action_id,state FROM manual_main_actions WHERE account_id=? "
            "AND state IN ('PENDING','UNKNOWN')", (account,),
        ).fetchall()
        _require(unresolved == [(LEGACY_ZERO_ATTEMPT_ACTION, "UNKNOWN")],
                 "legacy_main_additional_unresolved")
        return account, fingerprint

    @classmethod
    def inspect_legacy_zero_attempt(cls, path: Path) -> tuple[str, str]:
        """Read-only preflight for the single historical incident."""
        _require(path.is_file() and not path.is_symlink(), "legacy_main_ledger_missing")
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            return cls._legacy_zero_attempt_identity(conn)
        finally:
            conn.close()

    def reconcile_legacy_zero_attempt(self, identity: tuple[str, str], proof: str) -> None:
        """Only for the separately authorized host-maintenance operation.

        No exchange calls. The old action remains reserved forever and cannot
        be replayed. The incident audit and transition commit atomically.
        """
        _require(isinstance(proof, str) and re.fullmatch(r"[0-9a-f]{64}", proof) is not None,
                 "legacy_main_proof_invalid")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                _require(self._legacy_zero_attempt_identity(self._conn) == identity,
                         "legacy_main_identity_changed")
                account, fingerprint = identity
                self._conn.execute("""CREATE TABLE IF NOT EXISTS manual_main_legacy_recovery (
                    account_id TEXT NOT NULL, action_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL, operation TEXT NOT NULL,
                    previous_state TEXT NOT NULL, resolved_state TEXT NOT NULL,
                    incident_build TEXT NOT NULL, proof_sha256 TEXT NOT NULL,
                    resolved_at_ms INTEGER NOT NULL,
                    PRIMARY KEY (account_id, action_id))""")
                self._conn.execute(
                    "INSERT INTO manual_main_legacy_recovery VALUES (?,?,?,?,?,?,?,?,?)",
                    (account, LEGACY_ZERO_ATTEMPT_ACTION, fingerprint, "limit", "UNKNOWN",
                     "NOT_DISPATCHED", LEGACY_ZERO_ATTEMPT_BUILD, proof, int(time.time() * 1000)),
                )
                updated = self._conn.execute(
                    "UPDATE manual_main_actions SET state='NOT_DISPATCHED' "
                    "WHERE account_id=? AND action_id=? AND fingerprint=? AND operation='limit' "
                    "AND state='UNKNOWN' AND order_id IS NULL",
                    (account, LEGACY_ZERO_ATTEMPT_ACTION, fingerprint),
                )
                _require(updated.rowcount == 1, "legacy_main_compare_and_set_failed")
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def close(self) -> None:
        self._conn.close()


class ManualMainTrader:
    def __init__(self, accounts, ledger: ManualMainTradeLedger, *,
                 enabled: bool = False,
                 http_factory=None) -> None:
        self._accounts = accounts
        self._ledger = ledger
        self._enabled = enabled
        self._http_factory = http_factory
        self._lock = threading.RLock()

    @property
    def enabled(self) -> bool:
        return self._enabled is True

    def reconciliation_counts(self, account_id: str) -> dict[str, int] | None:
        return self._ledger.reconciliation_counts(account_id)

    def reconciliation_evidence(self, account_id: str) -> dict:
        """Observe the unresolved identity without changing its durable state."""
        with self._lock:
            stored = self._accounts._lookup(account_id)
            _require(stored.environment == "MAINNET", "main_environment_required")
            rows = self._ledger.unresolved_actions(account_id)
            if not rows:
                return {"status": "NO_UNRESOLVED_ACTION"}
            if len(rows) != 1:
                return {"status": "AMBIGUOUS_LEDGER"}
            action_id, operation, state = rows[0]
            evidence = {"action_id": action_id, "operation": operation, "state": state}
            if state != "UNKNOWN" or operation not in {"market", "limit", "full-close"}:
                return {**evidence, "status": "EXACT_ORDER_LINK_UNAVAILABLE"}
            _require(_ACTION.fullmatch(action_id), "invalid_client_action")
            adapter = BybitV5ReadAdapter(
                TradingAccountId(account_id), BybitCredentials(stored.api_key, stored.api_secret),
                testnet=False, http_factory=self._http_factory,
            )
            return {**evidence, "status": "OBSERVATION_ONLY",
                    "sources": adapter.order_link_evidence(action_id)}

    def can_trade(self, account_id: str) -> bool:
        if not self.enabled:
            return False
        try:
            stored = self._accounts._lookup(account_id)
            summary = self._accounts.summary(account_id)
            return bool(stored.environment == "MAINNET" and not stored.read_only
                        and _fresh_main_snapshot(summary, account_id))
        except (LookupError, ValueError):
            return False

    def submit(self, operation: str, payload: dict) -> dict:
        """Never issue an exchange call without fresh account and journal attestation."""
        _require(self.enabled, "manual_main_live_disabled")
        _require(operation in _OPERATIONS, "unsupported_main_operation")
        _require(isinstance(payload, dict), "invalid_main_payload")
        _require(payload.get("confirmed") is True, "owner_confirmation_required")
        account = payload.get("account_id")
        action = payload.get("client_action_id")
        symbol = payload.get("symbol")
        generation = payload.get("session_generation")
        _require(isinstance(account, str) and account.startswith("bybit-"), "invalid_main_account")
        _require(isinstance(action, str) and _ACTION.fullmatch(action), "invalid_client_action")
        _require(isinstance(symbol, str) and _SYMBOL.fullmatch(symbol), "invalid_main_symbol")
        _require(type(generation) is int and generation > 0, "invalid_main_generation")
        # No API keys enter the request or response.
        with self._lock:
            stored = self._accounts._lookup(account)
            _require(stored.environment == "MAINNET" and not stored.read_only,
                     "main_trade_credentials_not_authorized")
            snapshot = self._accounts.summary(account)
            _require(_fresh_main_snapshot(snapshot, account)
                     and snapshot.get("refresh_generation") == generation,
                     "stale_main_account_authority")
            validated = self._accounts._validator.validate(
                BybitCredentials(stored.api_key, stored.api_secret))
            _require(validated.environment == "MAINNET" and not validated.read_only,
                     "main_trade_credentials_not_authorized")
            params = self._prepare(operation, payload, snapshot)
            fingerprint = hashlib.sha256(json.dumps(
                {"operation": operation, "payload": payload},
                sort_keys=True, separators=(",", ":"), ensure_ascii=True,
            ).encode()).hexdigest()
            state, order_id = self._ledger.reserve(account, action, fingerprint, operation)
            if state != "NEW":
                return self._result(state, action, order_id)
            status, order_id = "UNKNOWN", None
            try:
                if self._http_factory is None:
                    from pybit.unified_trading import HTTP
                    factory = HTTP
                else:
                    factory = self._http_factory
                api = factory(
                    testnet=False, api_key=stored.api_key, api_secret=stored.api_secret,
                    # Pybit 5.17 counts total attempts, including the first.
                    timeout=10, force_retry=False, max_retries=1, log_requests=False,
                )
                if operation in ("market", "limit"):
                    params["qty"] = self._exchange_quantity(api, symbol, params)
                if operation == "full-close":
                    # Never close based solely on a potentially stale cached position.
                    live = api.get_positions(category="linear", symbol=symbol)
                    _require(isinstance(live, dict) and live.get("retCode") == 0,
                             "live_close_position_unproven")
                    entries = live.get("result", {}).get("list", [])
                    active = [p for p in entries if Decimal(str(p.get("size", "0"))) > 0]
                    _require(len(active) == 1 and active[0].get("positionIdx") == 0,
                             "live_close_position_ambiguous")
                    _require(active[0].get("side") != params["side"]
                             and _positive(str(active[0].get("size")), "live_close_quantity")
                                 == _positive(params["qty"], "close_quantity"),
                             "live_close_position_changed")
                if operation.startswith(("stop", "take")):
                    live = api.get_positions(category="linear", symbol=symbol)
                    _require(isinstance(live, dict) and live.get("retCode") == 0,
                             "live_protection_position_unproven")
                    entries = live.get("result", {}).get("list", [])
                    active = [p for p in entries if Decimal(str(p.get("size", "0"))) > 0]
                    _require(len(active) == 1 and active[0].get("positionIdx") == 0,
                             "live_protection_position_ambiguous")
                    expected_side = "Buy" if params.pop("_snapshot_side") == "Long" else "Sell"
                    _require(active[0].get("side") == expected_side,
                             "live_protection_side_changed")
                method = {
                    "market": api.place_order,
                    "limit": api.place_order,
                    "full-close": api.place_order,
                    "limit/amend": api.amend_order,
                    "limit/cancel": api.cancel_order,
                    "stop": api.set_trading_stop,
                    "stop/amend": api.set_trading_stop,
                    "stop/delete": api.set_trading_stop,
                    "take": api.set_trading_stop,
                    "take/amend": api.set_trading_stop,
                    "take/delete": api.set_trading_stop,
                }[operation]
                reply = method(**params)
                if isinstance(reply, dict) and reply.get("retCode") == 0:
                    result = reply.get("result")
                    order_id = result.get("orderId") if isinstance(result, dict) else None
                    status = "ACKNOWLEDGED"
                # Even an exchange error may be ambiguous; no implicit retry.
            except Exception:
                status = "UNKNOWN"
            self._ledger.finish(account, action, status, order_id)
            return self._result(status, action, order_id)

    def _exchange_quantity(self, api, symbol: str, params: dict) -> str:
        instrument = api.get_instruments_info(category="linear", symbol=symbol)
        _require(isinstance(instrument, dict) and instrument.get("retCode") == 0,
                 "main_instrument_unavailable")
        rows = instrument.get("result", {}).get("list", [])
        _require(len(rows) == 1 and rows[0].get("symbol") == symbol,
                 "main_instrument_ambiguous")
        lot = rows[0].get("lotSizeFilter", {})
        step = _positive(lot.get("qtyStep"), "main_quantity_step")
        minimum = _positive(lot.get("minOrderQty"), "main_min_quantity")
        quantity = (Decimal(params["qty"]) / step).to_integral_value(
            rounding=ROUND_DOWN) * step
        _require(quantity >= minimum and quantity > 0, "main_quantity_below_minimum")
        return _number(quantity)

    @staticmethod
    def _result(state: str, action_id: str, order_id: str | None) -> dict:
        return {
            "status": "accepted_pending" if state == "ACKNOWLEDGED" else
                      "unknown" if state in ("UNKNOWN", "PENDING") else "rejected",
            "reason_code": "exchange_ack" if state == "ACKNOWLEDGED" else
                           "reconciliation_required" if state in ("UNKNOWN", "PENDING") else
                           "historical_transport_not_dispatched" if state == "NOT_DISPATCHED" else "exchange_rejected",
            "command_id": action_id,
            "order_id": order_id,
            "reconciliation_required": state in ("UNKNOWN", "PENDING"),
        }

    def _prepare(self, op: str, data: dict, snapshot: dict) -> dict:
        symbol = data["symbol"]
        common = {"category": "linear", "symbol": symbol}
        if op in ("market", "limit"):
            _require(data.get("side") in ("Buy", "Sell"), "invalid_order_side")
            volume = data.get("volume")
            _require(isinstance(volume, dict) and volume.get("unit") == "usdt",
                     "main_requires_usdt_volume")
            notional = _positive(volume.get("amount"), "volume")
            reference = _positive(data.get("sizing_reference_price"), "reference_price")
            # Exchange lot validation and final rejection remain authoritative.
            qty = notional / reference
            _require(qty > 0, "invalid_order_quantity")
            args = {**common, "side": data["side"], "qty": _number(qty),
                    "orderType": "Market" if op == "market" else "Limit",
                    "orderLinkId": data["client_action_id"][:36]}
            if op == "limit":
                price = _positive(data.get("limit_price"), "limit_price")
                args.update(price=_number(price), timeInForce="GTC")
            else:
                args["slippageToleranceType"] = "Percent"
                args["slippageTolerance"] = "0.5"
            return args
        if op == "full-close":
            positions = [p for p in snapshot.get("positions", [])
                         if p.get("symbol") == symbol and
                         Decimal(str(p.get("size", "0"))) > 0]
            _require(len(positions) == 1, "main_close_position_ambiguous")
            position = positions[0]
            _require(position.get("side") in ("Long", "Short"), "main_close_side_invalid")
            return {**common, "side": "Sell" if position["side"] == "Long" else "Buy",
                    "orderType": "Market", "qty": str(position["size"]),
                    "reduceOnly": True, "positionIdx": 0,
                    "orderLinkId": data["client_action_id"][:36]}
        if op in ("limit/amend", "limit/cancel"):
            order_id = data.get("order_id")
            _require(isinstance(order_id, str) and 1 <= len(order_id) <= 96
                     and re.fullmatch(r"[A-Za-z0-9_-]+", order_id), "invalid_main_order_id")
            owned = [o for o in snapshot.get("orders", [])
                     if o.get("account_id") == data["account_id"]
                     and o.get("symbol") == symbol
                     and o.get("order_id") == order_id
                     and str(o.get("status", "")).lower() in ("open", "partially_filled_open")]
            _require(len(owned) == 1, "main_order_not_in_current_account")
            args = {**common, "orderId": order_id}
            if op == "limit/amend":
                price = _positive(data.get("limit_price"), "limit_price")
                _positive(str(owned[0].get("quantity")), "main_amend_quantity")
                args["price"] = _number(price)
                # No implicit order-size increase.
                _require(data.get("quantity") in (None, "", "0"), "main_amend_qty_unsupported")
            return args
        _require(op.startswith(("stop", "take")), "unsupported_main_operation")
        stop = data.get("stop_loss")
        take = data.get("take_profit")
        positions = [p for p in snapshot.get("positions", [])
                     if p.get("symbol") == symbol and p.get("side") in ("Long", "Short")]
        _require(len(positions) == 1, "main_protection_position_ambiguous")
        args = {**common, "tpslMode": "Full", "positionIdx": 0,
                "_snapshot_side": positions[0]["side"]}
        if op.startswith("stop"):
            args["stopLoss"] = "0" if op.endswith("/delete") else _number(_positive(stop, "stop_loss"))
            args["slTriggerBy"] = "MarkPrice"
        else:
            args["takeProfit"] = "0" if op.endswith("/delete") else _number(_positive(take, "take_profit"))
            args["tpTriggerBy"] = "MarkPrice"
        return args
