"""Isolated manual MAIN account inventory; no PAPER runtime, Robot or order dispatch.

This is the application boundary for a future owner-authenticated LIVE service.
It deliberately exposes no mutation/HTTP listener. Deployment and trading gates
remain separate decisions; it is not a second instance of PaperRuntime.
"""
from __future__ import annotations

import hmac
import logging
import re
import time
from threading import RLock, get_ident
from uuid import uuid4

from terminal.application.live_account_reconciliation import LiveAccountReconciler
from terminal.application.trading_accounts import (
    TradingAccount, TradingAccountEnvironment, TradingAccountManager,
    TradingAccountProvider, TradingAccountStatus,
)
from terminal.domain.models import TradingAccountId
from terminal.exchange.bybit_account_validation import BybitAccountValidator
from terminal.exchange.bybit_v5_adapter import BybitCredentials, BybitV5ReadAdapter
from terminal.persistence.credential_store import CredentialStore, StoredBybitAccount
from terminal.persistence.live_account_store import LiveAccountProjectionStore
from terminal.persistence.mode_account_preference import ModeAccountPreferenceStore


_LOG = logging.getLogger(__name__)


def _provision_stage(stage: str, start: float) -> None:
    # Fixed internal stage names only; never exception messages, keys, names or IDs.
    _LOG.warning("MAIN_PROVISION stage=%s thread=%d elapsed_ms=%d",
                 stage, get_ident(), int((time.monotonic() - start) * 1000))


class ManualMainAccountError(RuntimeError):
    pass


class ManualMainAccounts:
    """Credentials and read-only Bybit snapshots isolated from PAPER ownership."""

    def __init__(
        self, credential_store: CredentialStore,
        snapshot_store: LiveAccountProjectionStore,
        *, validator: BybitAccountValidator | None = None,
        adapter_factory=BybitV5ReadAdapter,
        terminal_preferences: ModeAccountPreferenceStore | None = None,
    ) -> None:
        self._lock = RLock()
        self._credentials = credential_store
        self._snapshots = snapshot_store
        self._terminal_preferences = terminal_preferences
        self._validator = validator or BybitAccountValidator()
        self._adapter_factory = adapter_factory
        self._stored = list(credential_store.load())
        if any(item.environment != "MAINNET" for item in self._stored):
            raise ManualMainAccountError("manual_main_requires_mainnet")
        self._manager = None
        self._reconciler = None
        if self._stored:
            self._initialize_accounts()

    def _initialize_accounts(self) -> None:
        accounts = tuple(
            TradingAccount(
                TradingAccountId(record.id), record.display_name,
                TradingAccountProvider.BYBIT, TradingAccountEnvironment.MAINNET,
                TradingAccountStatus.DISCONNECTED,
            )
            for record in self._stored
        )
        self._manager = TradingAccountManager(
            accounts, active_account_id=accounts[0].id,
        )
        self._reconciler = LiveAccountReconciler(
            self._manager, self._lookup, self._validator, self._snapshots,
            adapter_factory=self._adapter_factory,
        )

    def _lookup(self, account_id: str) -> StoredBybitAccount:
        for account in self._stored:
            if hmac.compare_digest(account.id, account_id):
                return account
        raise LookupError("unknown_manual_main_account")

    def catalog(self) -> dict[str, object]:
        with self._lock:
            return {
                "accounts": [
                    {"id": a.id, "display_name": a.display_name,
                     "provider": "BYBIT", "environment": a.environment,
                     "status": self._manager.account(TradingAccountId(a.id)).status.value}
                    for a in self._stored
                ],
            }

    def provision(self, display_name: str, api_key: str, api_secret: str) -> dict[str, object]:
        """Validate signed read-only identity, then persist only encrypted credentials.

        Never returns keys or a writable capability; no order API exists here.
        """
        if any(not isinstance(value, str) or not value.strip()
               for value in (display_name, api_key, api_secret)):
            raise ValueError("invalid_main_account_payload")
        display_name = display_name.strip()
        api_key, api_secret = api_key.strip(), api_secret.strip()
        if len(display_name) > 64:
            raise ValueError("invalid_main_account_name")
        started = time.monotonic()
        _provision_stage("WAIT_LOCK", started)
        with self._lock:
            _provision_stage("LOCK_ACQUIRED", started)
            for existing in self._stored:
                if hmac.compare_digest(existing.api_key, api_key):
                    if not hmac.compare_digest(existing.api_secret, api_secret):
                        raise ManualMainAccountError("duplicate_api_key")
                    return {"account_id": existing.id, "created": False}
            _provision_stage("VALIDATION_BEGIN", started)
            try:
                validated = self._validator.validate(BybitCredentials(api_key, api_secret))
            except Exception:
                _provision_stage("VALIDATION_FAILED", started)
                raise
            _provision_stage("VALIDATION_RETURNED", started)
            if validated.environment != "MAINNET":
                raise ManualMainAccountError("manual_main_requires_mainnet")
            account = StoredBybitAccount(
                "bybit-" + uuid4().hex, display_name, "MAINNET",
                api_key, api_secret, validated.read_only,
            )
            _provision_stage("STORAGE_BEGIN", started)
            try:
                self._credentials.save(tuple((*self._stored, account)))
            except Exception:
                _provision_stage("STORAGE_FAILED", started)
                raise
            _provision_stage("STORAGE_RETURNED", started)
            self._stored.append(account)
            if self._manager is None:
                self._initialize_accounts()
            else:
                self._manager.register_inactive(TradingAccount(
                    TradingAccountId(account.id), display_name,
                    TradingAccountProvider.BYBIT, TradingAccountEnvironment.MAINNET,
                    TradingAccountStatus.DISCONNECTED,
                ))
            _provision_stage("REGISTERED", started)
            return {"account_id": account.id, "created": True}

    def refresh(self, account_id: str) -> dict[str, object]:
        """Only V5 account validation, wallet, positions and active-order reads."""
        with self._lock:
            self._lookup(account_id)
            if self._reconciler is None:
                raise ManualMainAccountError("manual_main_unconfigured")
            return self._reconciler.refresh(account_id)

    def refresh_selected_on_startup(self) -> dict[str, object] | None:
        """Refresh only the saved manual MAIN selection, never PAPER or all accounts."""
        with self._lock:
            selected = self.terminal_preference()
            if selected is None or selected == "paper":
                return None
            self._lookup(selected)
            if self._manager.account(TradingAccountId(selected)).status is not TradingAccountStatus.DISCONNECTED:
                # A concurrent explicit refresh has already taken ownership.
                return None
            return self.refresh(selected)

    def summary(self, account_id: str) -> dict[str, object] | None:
        with self._lock:
            self._lookup(account_id)
            if self._reconciler is None:
                raise ManualMainAccountError("manual_main_unconfigured")
            return self._reconciler.summary(account_id)

    def terminal_preference(self) -> str | None:
        with self._lock:
            if self._terminal_preferences is None:
                raise ManualMainAccountError("terminal_preference_unavailable")
            selected = self._terminal_preferences.load("TERMINAL")
            return selected.value if selected is not None else None

    def save_terminal_preference(self, account_id: str) -> str:
        """Display binding only; no account activation, exchange call or trade grant."""
        if not isinstance(account_id, str) or not account_id:
            raise ValueError("invalid_terminal_account")
        with self._lock:
            if self._terminal_preferences is None:
                raise ManualMainAccountError("terminal_preference_unavailable")
            if account_id != "paper":
                self._lookup(account_id)
            self._terminal_preferences.save("TERMINAL", TradingAccountId(account_id))
            return account_id

    def execution_history(self, account_id: str, symbol: str) -> dict[str, object]:
        """Bounded signed GET for one MAIN account and instrument, never PAPER."""
        if not isinstance(symbol, str) or not re.fullmatch(r"[A-Z0-9]{2,24}USDT", symbol):
            raise ValueError("invalid_execution_symbol")
        with self._lock:
            stored = self._lookup(account_id)
        # Do not hold the account refresh/mutation lock during history I/O.
        identity = TradingAccountId(account_id)
        adapter = self._adapter_factory(
            identity, BybitCredentials(stored.api_key, stored.api_secret), testnet=False,
        )
        end = int(time.time() * 1000)
        start = end - 7 * 24 * 60 * 60 * 1000
        events = adapter.list_executions(
            symbol, start_time_ms=start, end_time_ms=end, trade_only=True,
        )
        rows = {}
        for event in events:
            if (event.trading_account_id != identity or event.category.value != "linear"
                    or event.symbol != symbol or not start <= event.executed_at_ms <= end
                    or not event.execution_price.is_finite() or event.execution_price <= 0
                    or not event.execution_quantity.is_finite() or event.execution_quantity <= 0):
                raise ManualMainAccountError("invalid_execution_evidence")
            row = {"exec_id": event.exec_id.value, "time_ms": event.executed_at_ms,
                   "price": str(event.execution_price), "side": event.side.value}
            if row["exec_id"] in rows and rows[row["exec_id"]] != row:
                raise ManualMainAccountError("conflicting_execution_evidence")
            rows[row["exec_id"]] = row
        return {"account_id": account_id, "symbol": symbol,
                "start_ms": start, "end_ms": end,
                "executions": sorted(rows.values(), key=lambda row: (row["time_ms"], row["exec_id"]))}

    def close(self) -> None:
        self._snapshots.close()
