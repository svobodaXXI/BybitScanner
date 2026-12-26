"""Read-only selection over the existing PAPER Finrez closed episodes.

This is a view, not a second diary, pattern classifier, profit calculator
or VPS diagnostic transport. Missing pattern or exit evidence stays UNKNOWN.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

_MAX_RESULTS = 25
_OUTCOMES = frozenset({"ALL", "PROFIT", "LOSS", "BREAKEVEN"})
_UNKNOWN = "UNKNOWN"


def select_paper_closed_trades(
    report: dict[str, object], *, limit: int = 10, pattern: str | None = None,
    outcome: str = "ALL",
) -> dict[str, object]:
    """Select closed PAPER trades from an existing owner-attributed Finrez report.

    Accept any observed pattern name, including as-yet-unknown names. Filtering
    never infers missing pattern attribution, a TAKE, or historical replay
    eligibility. ROBOT and MANUAL cohorts remain strictly separate.
    """
    if type(limit) is not int or not 1 <= limit <= _MAX_RESULTS:
        raise ValueError("invalid result bound")
    if pattern is not None and (type(pattern) is not str or not 1 <= len(pattern) <= 128):
        raise ValueError("invalid pattern filter")
    if type(outcome) is not str or outcome not in _OUTCOMES:
        raise ValueError("invalid outcome filter")
    if (type(report) is not dict
            or report.get("account_id") != "paper"
            or type(report.get("owner")) is not str\n            or report["owner"] not in {"ROBOT", "MANUAL"}
            or report.get("source") != "PAPER_EXECUTIONS_ATTRIBUTED"
            or report.get("pnl_basis") != "REALIZED_PRICE_MINUS_EXECUTION_FEES"
            or type(report.get("source_revision")) is not int
            or report["source_revision"] < 1
            or type(report.get("closed_episodes")) is not list):
        raise ValueError("unverified PAPER Finrez source")
    owner = report["owner"]
    coverage = report.get("attribution_coverage")
    if type(coverage) is not dict or coverage.get("status") not in {"COMPLETE", "PARTIAL"}:
        raise ValueError("missing attribution coverage")
    selected = []
    for row in report["closed_episodes"]:
        if type(row) is not dict:
            raise ValueError("invalid closed episode")
        # No manual intervention, joint management or orphaned attribution may
        # masquerade as an autonomously controlled trade.
        if row.get("cohort") != owner:
            continue
        signal = row.get("verified_signal")
        verified = (
            type(signal) is dict and signal.get("status") == "PROVEN"
            and type(signal.get("pattern")) is str and bool(signal["pattern"])
            and signal.get("trade_episode_id") == row.get("trade_episode_id")
            and signal.get("source_revision") == report["source_revision"]
        )
        observed_pattern = signal["pattern"] if verified else _UNKNOWN
        if pattern is not None and observed_pattern != pattern:
            continue
        opened, closed = row.get("opened_at_ms"), row.get("closed_at_ms")
        if (type(opened) is not int or type(closed) is not int
                or not 0 <= opened <= closed):
            continue
        if (type(row.get("symbol")) is not str or not row["symbol"]
                or type(row.get("trade_episode_id")) is not str
                or not row["trade_episode_id"]):
            continue
        value = row.get("pnl_usdt")
        if type(value) is not str:
            continue
        try:
            pnl = Decimal(value)
        except InvalidOperation:
            continue
        if not pnl.is_finite():
            continue
        classification = "PROFIT" if pnl > 0 else "LOSS" if pnl < 0 else "BREAKEVEN"
        if outcome != "ALL" and classification != outcome:
            continue
        selected.append((closed, {
            "trade_episode_id": row["trade_episode_id"],
            "symbol": row["symbol"],
            "pattern": observed_pattern,
            "pattern_proven": verified,
            "opened_at_ms": opened,
            "closed_at_ms": closed,
            "holding_ms": closed - opened,
            "net_pnl_usdt": value,
            "outcome": classification,
            "exit_reason": _UNKNOWN,
            "source_revision": report["source_revision"],
            "source": "PAPER_EXECUTIONS_ATTRIBUTED",
        }))
    selected.sort(key=lambda item: (-item[0], item[1]["trade_episode_id"]))
    return {
        "state": "OBSERVED",
        "scope": "PAPER_CLOSED_TRADES",
        "account_id": "paper",
        "owner": owner,
        "pattern_filter": pattern,
        "outcome_filter": outcome,
        "source_revision": report["source_revision"],
        "attribution_coverage": coverage["status"],
        "matches_in_report": len(selected),
        "truncated": len(selected) > limit,
        "episodes": [item[1] for item in selected[:limit]],
        "exit_reason_proven": False,
        "market_history_proven": False,
    }


def select_profitable_robot_replay_examples(
    report: dict[str, object], *, limit: int = 10,
) -> dict[str, object]:
    """Legacy helper: a positive-net Robot-only view, without pattern restrictions."""
    if report.get("owner") != "ROBOT":
        raise ValueError("robot scope required")
    return select_paper_closed_trades(report, limit=limit, outcome="PROFIT")
