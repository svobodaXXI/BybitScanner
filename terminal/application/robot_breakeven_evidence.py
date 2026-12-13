"""Bounded, redacted read-only proof for the existing GitHub BE watcher."""
from __future__ import annotations

import hashlib
import sqlite3
import time
from decimal import Decimal
from pathlib import Path
from typing import Mapping

from terminal.application.robot_manual_close_proof import attest_wedge_manual_close_partial
from terminal.persistence.sqlite_store import SQLiteStore

_MAX_TRADES = 256


def _confirmed(connection, store, trade, candidate, execution, *, ordinary_only=True):
    """Prove the applied non-no-op STOP, never a request or today's projection."""
    partial = execution["wedge_be_partial_intent"]
    stop = execution["wedge_be_stop_intent"]
    applied = stop["applied"]
    if (
        (ordinary_only and "wedge_be_fade_source" in execution)
        or not isinstance(applied, Mapping)
        or set(applied) != {"version", "previous_stop", "position_version",
                            "protection_version", "evidence_at_ms"}
        or type(applied["version"]) is not int or applied["version"] != 1
        or type(applied["position_version"]) is not int
        or type(applied["protection_version"]) is not int or applied["protection_version"] < 2
        or type(applied["evidence_at_ms"]) is not int
        or trade.entry_position_version is None
        or applied["position_version"] != trade.entry_position_version + 1
        or stop["partial_command_id"] != partial["command_id"]
    ):
        return False
    fill, facts = attest_wedge_manual_close_partial(
        store, trade, candidate, historical_closed=trade.exit_time_ms is not None,
    )
    target = Decimal(stop["stop_price"])
    previous = Decimal(applied["previous_stop"])
    if (not target.is_finite() or not previous.is_finite() or min(target, previous) <= 0
            or not (target > previous if trade.direction == "LONG" else
                    target < previous if trade.direction == "SHORT" else False)
            or not facts.latest_partial_fill_ms <= applied["evidence_at_ms"] <= candidate.updated_at_ms
            or (trade.exit_time_ms is not None and applied["evidence_at_ms"] > trade.exit_time_ms)):
        return False
    digest = hashlib.sha256(
        (str(partial["client_action_id"]) + "\x00be-stop\x00" + str(target)).encode()
    ).hexdigest()[:32]
    action_id = "robot-be-stop-" + digest
    if stop["client_action_id"] != action_id:
        return False
    fingerprint = hashlib.sha256(
        "\x1f".join((trade.symbol.value, "amend", str(target))).encode("utf-8")
    ).hexdigest()
    row = connection.execute(
        """SELECT operation, request_fingerprint, trading_account_id, symbol, created_at_ms
           FROM paper_protection_actions WHERE client_action_id=?""", (action_id,),
    ).fetchone()
    if row is None or tuple(row) != (
        "amend", fingerprint, "paper", trade.symbol.value, applied["evidence_at_ms"],
    ):
        return False
    return {
        "action_id": action_id,
        "partial_execution_id": fill.dedup_key.exec_id.value,
        "occurred_at_ms": applied["evidence_at_ms"],
        "previous_stop": str(previous),
        "stop_price": str(target),
    }


def load_confirmed_historical_wedge_breakeven_stop(connection, store, trade_id):
    """Prove an actual STOP amendment after either ordinary or fade partial.

    The caller owns the read-only snapshot. The public watcher remains limited
    to ordinary +2R; the Diary records actual protection changes regardless
    of the partial trigger, without inferring the trigger or financial outcome.
    """
    try:
        trade = store.get_robot_trade(trade_id)
        if (trade is None or trade.trading_account_id.value != "paper"
                or trade.pattern not in ("Falling Wedge", "Rising Wedge")
                or trade.exit_time_ms is None or not trade.exit_reason):
            return None
        candidate = store.get_robot_candidate(trade.candidate_id)
        if (candidate is None or candidate.status != "CLOSED"
                or candidate.trading_account_id != trade.trading_account_id
                or candidate.symbol != trade.symbol
                or candidate.signal_snapshot.get("pattern") != trade.pattern):
            return None
        return _confirmed(
            connection, store, trade, candidate, candidate.robot_state["execution"],
            ordinary_only=False,
        ) or None
    except (sqlite3.Error, AttributeError, KeyError, TypeError, ValueError, ArithmeticError, RuntimeError):
        return None


def load_confirmed_historical_wedge_sufficient_stop(store, trade_id):
    """Prove an unchanged sufficient STOP; never invent an amendment or net PnL."""
    from terminal.application.robot_trade_ledger import attest_wedge_sufficient_stop

    try:
        trade = store.get_robot_trade(trade_id)
        if (trade is None or trade.trading_account_id.value != "paper"
                or trade.pattern not in ("Falling Wedge", "Rising Wedge")
                or trade.exit_time_ms is None or not trade.exit_reason):
            return None
        candidate = store.get_robot_candidate(trade.candidate_id)
        if (candidate is None or candidate.status != "CLOSED"
                or candidate.trading_account_id != trade.trading_account_id
                or candidate.symbol != trade.symbol
                or candidate.signal_snapshot.get("pattern") != trade.pattern):
            return None
        receipt = candidate.robot_state["execution"]["wedge_be_stop_sufficient"]
        fill, facts = attest_wedge_manual_close_partial(
            store, trade, candidate, historical_closed=True,
        )
        proof = attest_wedge_sufficient_stop(
            trade, candidate, facts, active_stop=Decimal(receipt["stop_price"]),
            exit_fee_rate=Decimal(receipt["exit_fee_rate"]), not_after_ms=trade.exit_time_ms,
        )
        return {
            "kind": "NO_CHANGE",
            "partial_execution_id": fill.dedup_key.exec_id.value,
            "occurred_at_ms": proof["observed_at_ms"],
            "stop_price": str(Decimal(proof["stop_price"])),
        }
    except (sqlite3.Error, AttributeError, KeyError, TypeError, ValueError, ArithmeticError, RuntimeError):
        return None


def read_wedge_breakeven_evidence(database_path: Path) -> str:
    """Return only NONE/UNKNOWN/CONFIRMED; no writes or current-position reads."""
    try:
        path = Path(database_path)
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)
    except (OSError, TypeError, ValueError, sqlite3.Error):
        return "UNKNOWN"
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        deadline = time.monotonic() + 0.5
        connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        connection.execute("BEGIN")
        store = SQLiteStore(connection, path, 100)
        rows = connection.execute(
            """SELECT trade_id FROM robot_trades WHERE trading_account_id='paper'
                 AND pattern IN ('Falling Wedge', 'Rising Wedge')
               ORDER BY updated_at_ms DESC, trade_id LIMIT ?""", (_MAX_TRADES + 1,),
        ).fetchall()
        uncertain = len(rows) > _MAX_TRADES
        for row in rows[:_MAX_TRADES]:
            if time.monotonic() > deadline:
                return "UNKNOWN"
            try:
                trade = store.get_robot_trade(row["trade_id"])
                candidate = store.get_robot_candidate(trade.candidate_id)
                if (candidate is None or candidate.trading_account_id != trade.trading_account_id
                        or candidate.symbol != trade.symbol
                        or candidate.signal_snapshot.get("pattern") != trade.pattern
                        or candidate.status != ("CLOSED" if trade.exit_time_ms is not None else "OPEN")):
                    uncertain = True
                    continue
                execution = candidate.robot_state["execution"]
                if not isinstance(execution, Mapping):
                    uncertain = True
                    continue
                if "wedge_be_partial_intent" not in execution:
                    if "wedge_be_stop_intent" in execution:
                        uncertain = True
                    continue
                if _confirmed(connection, store, trade, candidate, execution):
                    return "CONFIRMED"
                uncertain = True
            except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, RuntimeError):
                uncertain = True
        return "UNKNOWN" if uncertain else "NONE"
    except (sqlite3.Error, OSError, TypeError, ValueError, RuntimeError):
        return "UNKNOWN"
    finally:
        connection.close()
