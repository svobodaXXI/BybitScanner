"""Portable, read-only PAPER recovery evidence. Never grants recovery authority.

No platform-specific locks, services, process or mutation operations belong here.
The platform owner coordinator must separately prove build/process identity,
freeze, protection quiescence and the one-shot recovery receipt.
"""
from __future__ import annotations

from contextlib import closing
from decimal import Decimal
from pathlib import Path
import sqlite3


def active_required_flat_proof(db: Path) -> tuple[str, str, str | None] | None:
    """One read-only PAPER ledger snapshot; APPROVED alone is not exposure.

    No admission can be revived while a trade, fill after approval, working
    LIMIT, command, obligation, checkpoint or position remains unresolved.
    """
    if not db.is_file() or db.is_symlink():
        return None
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0)) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            if conn.execute("PRAGMA quick_check").fetchone() != ("ok",):
                return None
            states = conn.execute(
                "SELECT mode, recovery_status, reason FROM robot_runtime_state "
                "WHERE trading_account_id='paper'"
            ).fetchall()
            if len(states) != 1:
                return None
            for symbol, side, raw, sync in conn.execute(
                "SELECT symbol, side, quantity, sync_state FROM position_projections "
                "WHERE trading_account_id='paper'"
            ):
                quantity = Decimal(str(raw))
                if (not symbol or side != "Flat" or not quantity.is_finite()
                        or quantity != 0 or sync not in ("synced", "synchronized")):
                    return None
            for table, condition in (
                ("robot_trades", "exit_time_ms IS NULL"),
                ("paper_limit_orders", "status IS NULL OR status NOT IN ('filled','cancelled')"),
                ("trading_commands", "current_state IS NULL OR current_state NOT IN "
                 "('filled','cancelled','amended','rejected','failed','owner_attested_closed')"),
                ("paper_protection_obligations", "status IS NULL OR status != 'RESOLVED'"),
                ("reconciliation_checkpoints", "completed_at_ms IS NULL"),
            ):
                if conn.execute(
                    f"SELECT 1 FROM {table} WHERE trading_account_id='paper' "
                    f"AND ({condition}) LIMIT 1"
                ).fetchone() is not None:
                    return None
            candidates = conn.execute(
                "SELECT candidate_id, symbol, status, approved_at_ms "
                "FROM robot_candidates WHERE trading_account_id='paper' "
                "AND (status IS NULL OR status NOT IN "
                "('BOX_PLAN_ONLY','CLOSED','EXPIRED','INVALIDATED'))"
            ).fetchall()
            for cid, symbol, status, approved in candidates:
                if (not isinstance(cid, str) or not cid
                        or not isinstance(symbol, str) or not symbol
                        or status != "APPROVED"
                        or type(approved) is not int or approved <= 0):
                    return None
                if conn.execute(
                    "SELECT 1 FROM robot_trades WHERE trading_account_id='paper' "
                    "AND candidate_id=? LIMIT 1", (cid,),
                ).fetchone() is not None:
                    return None
                if conn.execute(
                    "SELECT 1 FROM executions WHERE trading_account_id='paper' "
                    "AND symbol=? AND (exchange_timestamp_ms IS NULL "
                    "OR exchange_timestamp_ms>=?) LIMIT 1",
                    (symbol, approved),
                ).fetchone() is not None:
                    return None
            return tuple(states[0])
    except (sqlite3.Error, ValueError, TypeError, ArithmeticError):
        return None



def read_required_recovery_epoch(db: Path) -> tuple | None:
    """Cheap exact incident identity; never a substitute for the full FLAT proof."""
    if not db.is_file() or db.is_symlink():
        return None
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0)) as conn:
            conn.execute("PRAGMA query_only=ON")
            rows = conn.execute(
                "SELECT mode, recovery_status, reason, version, updated_at_ms "
                "FROM robot_runtime_state WHERE trading_account_id='paper'"
            ).fetchall()
        if (len(rows) != 1
                or type(rows[0][3]) is not int or rows[0][3] < 0
                or type(rows[0][4]) is not int or rows[0][4] < 0):
            return None
        return tuple(rows[0])
    except (OSError, sqlite3.Error):
        return None



def match_interrupted_stop_epoch(epoch: tuple | None, state: tuple | None) -> tuple | None:
    """Match the exact canonical lost synchronization reason and full FLAT proof."""
    from terminal.application.robot_control import _INTERRUPTED_STOP_SYNC_REASON
    if (epoch is None or state is None or epoch[:3] != state
            or epoch[:3] != ("ROBOT_STOPPED", "RECONCILIATION_REQUIRED",
                             _INTERRUPTED_STOP_SYNC_REASON)):
        return None
    return epoch


def interrupted_stop_epoch(db: Path) -> tuple | None:
    """Portable snapshot proof; not a shutdown or recovery permission."""
    return match_interrupted_stop_epoch(
        read_required_recovery_epoch(db), active_required_flat_proof(db),
    )
