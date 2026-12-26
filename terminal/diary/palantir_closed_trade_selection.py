"""Local read-only Palantir selection over an existing verified Finrez report.

Never reads or writes trading storage; source provenance and episode economics
are owned by ticker_finrez and the established pattern-lineage projections.
This selector is NOT wired into the paused VPS diagnostic transport.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

_ELIGIBLE = frozenset({"IKIGAI_BOX", "Falling Wedge", "Rising Wedge"})
_MAX_RESULTS = 25


def select_profitable_robot_replay_examples(
    report: dict[str, object], *, limit: int = 10,
) -> dict[str, object]:
    """Rank proven closed autonomous PAPER Box/Wedge episodes by net profit.

    Require exact independently verified pattern attribution. No missing
    attribution, manual interventions, open trades, synthetic fills or
    unverified outcomes may be promoted to a positive replay example.
    TAKE is deliberately not inferred from positive PnL; a separate exact
    exit-reason proof is needed to classify a TAKE exemplar.
    """
    if type(limit) is not int or not 1 <= limit <= _MAX_RESULTS:
        raise ValueError("invalid result bound")
    if (type(report) is not dict
            or report.get("account_id") != "paper"
            or report.get("owner") != "ROBOT"
            or report.get("source") != "PAPER_EXECUTIONS_ATTRIBUTED"
            or report.get("pnl_basis") != "REALIZED_PRICE_MINUS_EXECUTION_FEES"
            or type(report.get("source_revision")) is not int
            or report["source_revision"] < 1
            or type(report.get("closed_episodes")) is not list):
        raise ValueError("unverified PAPER Finrez source")
    coverage = report.get("attribution_coverage")
    if (type(coverage) is not dict or coverage.get("status") not in
            {"COMPLETE", "PARTIAL"}):
        raise ValueError("missing attribution coverage")
    selected = []
    for row in report["closed_episodes"]:
        if type(row) is not dict:
            raise ValueError("invalid closed episode")
        if row.get("cohort") != "ROBOT":
            continue
        signal = row.get("verified_signal")
        if (type(signal) is not dict or signal.get("status") != "PROVEN"
                or signal.get("pattern") not in _ELIGIBLE
                or signal.get("trade_episode_id") != row.get("trade_episode_id")
                or signal.get("source_revision") != report["source_revision"]):
            continue
        opened, closed = row.get("opened_at_ms"), row.get("closed_at_ms")
        if (type(opened) is not int or type(closed) is not int
                or not 0 <= opened < closed):
            continue
        if (type(row.get("symbol")) is not str
                or not row["symbol"] or type(row.get("trade_episode_id")) is not str):
            continue
        value = row.get("pnl_usdt")
        if type(value) is not str:
            continue
        try:
            pnl = Decimal(value)
        except InvalidOperation:
            continue
        if not pnl.is_finite() or pnl <= 0:
            continue
        selected.append((pnl, closed - opened, {
            "trade_episode_id": row["trade_episode_id"],
            "symbol": row["symbol"],
            "pattern": signal["pattern"],
            "opened_at_ms": opened,
            "closed_at_ms": closed,
            "holding_ms": closed - opened,
            "net_pnl_usdt": value,
            "exit_reason": "UNKNOWN",
            "source_revision": report["source_revision"],
            "source": "VERIFIED_PAPER_EXECUTION_EPISODE",
        }))
    selected.sort(key=lambda item: (-item[0], -item[1], item[2]["trade_episode_id"]))
    return {
        "state": "OBSERVED",
        "scope": "PAPER_ROBOT_PROVEN_PROFITABLE_IKIGAI_BOX_OR_WEDGE",
        "source_revision": report["source_revision"],
        "attribution_coverage": coverage["status"],
        "matches_in_report": len(selected),
        "truncated": len(selected) > limit,
        "episodes": [item[2] for item in selected[:limit]],
        "exit_reason_proven": False,
        "market_history_proven": False,
    }
