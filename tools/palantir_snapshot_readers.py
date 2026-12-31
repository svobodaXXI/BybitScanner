"""Shared read-only Palantir snapshot readers."""
from tools import github_diagnostic_protocol as protocol

def _paper_activity_snapshot(store, until_ms, expected_sha):
    from terminal.domain.models import TradingAccountId

    account = TradingAccountId("paper")
    since_ms = until_ms - protocol.ACTIVITY_WINDOW_MS
    with store.read_snapshot():
        if (store.get_robot_runtime_state(account) is None
                or store.get_robot_autopilot_state(account) is None):
            raise ValueError("PAPER runtime history unavailable")
        summary = store.summarize_recent_robot_auto_decisions(
            account, since_ms=since_ms, until_ms=until_ms,
            limit=protocol.ACTIVITY_SAMPLE_LIMIT, include_reentry_breakdown=True,
        )
        result = dict(state="OBSERVED", build_sha=expected_sha, since_ms=since_ms,
                      until_ms=until_ms, sample_count=summary["sample_count"],
                      truncated=summary["truncated"])
        result.update(dict.fromkeys(protocol._ACTIVITY_COUNTS, 0))
        for row in summary["counts"]:
            if row["mode"] != "PAPER_AUTO":
                continue
            outcome, reason, count = row["outcome"], row["reason_code"], row["count"]
            bucket = {"ALLOW": "paper_auto_allow", "WAIT": "paper_auto_wait"}.get(
                outcome, "paper_auto_other")
            result[bucket] += count
            if outcome == "WAIT":
                reason_bucket = {
                    "PORTFOLIO_AGGREGATE_CAP": "wait_portfolio_cap",
                    "REENTRY_THESIS_UNPROVEN": "wait_reentry",
                    "SYMBOL_OWNED": "wait_symbol_owned",
                }.get(reason)
                if reason_bucket is not None:
                    result[reason_bucket] += count
        result["last_attempt_trade_unproven"] = sum(
            row["count"] for row in summary["reentry_breakdown"]
            if row["blocker"] == "LAST_ATTEMPT_TRADE_UNPROVEN")
        result["approved_candidates"] = sum(
            c.status == "APPROVED" for c in store.load_active_robot_candidate_states(account))
        result["working_entry_limits"] = len(store.load_active_robot_entry_orders(account))
        result["entries"] = sum(
            since_ms <= t.entry_time_ms < until_ms
            for t in store.load_robot_trades_with_events_since(account, since_ms))
        result["open_positions"] = len(store.load_open_position_projections(account))
    return result


def _palantir_box_snapshot(store, *, since_ms=None, until_ms=None):
    """Bounded, consistent read using the store's verified candidate decoder."""
    from terminal.domain.models import TradingAccountId
    from terminal.persistence.sqlite_store import _robot_candidate_from_row
    from tools.palantir_query_contract import candidate_status_summary

    if (since_ms is None) != (until_ms is None):
        raise ValueError("incomplete diagnostic time window")
    if since_ms is not None and (type(since_ms) is not int or type(until_ms) is not int
                                  or not 0 <= since_ms < until_ms
                                  or until_ms - since_ms > 86_400_000):
        raise ValueError("invalid diagnostic time window")
    account = TradingAccountId("paper")
    with store.read_snapshot():
        if (store.get_robot_runtime_state(account) is None
                or store.get_robot_autopilot_state(account) is None):
            raise ValueError("PAPER runtime history unavailable")
        if since_ms is None:
            rows = store._connection.execute(
                "SELECT * FROM robot_candidates WHERE trading_account_id=? "
                "ORDER BY approved_at_ms, candidate_id LIMIT 2001", (account.value,),
            ).fetchall()
        else:
            rows = store._connection.execute(
                "SELECT * FROM robot_candidates WHERE trading_account_id=? "
                "AND ((approved_at_ms >= ? AND approved_at_ms < ?) "
                "OR status IN ('APPROVED', 'OPEN')) "
                "ORDER BY approved_at_ms, candidate_id LIMIT 2001",
                (account.value, since_ms, until_ms),
            ).fetchall()
        if len(rows) > 2000:
            raise ValueError("candidate snapshot exceeds safe bound")
        summary = candidate_status_summary(
            (_robot_candidate_from_row(row) for row in rows), max_candidates=2000)
        if since_ms is not None:
            from tools.palantir_query_contract import paper_wait_reason_summary
            admission = store.summarize_recent_robot_auto_decisions(
                account, since_ms=since_ms, until_ms=until_ms, limit=1000, pattern="IKIGAI_BOX")
            summary["admission"] = paper_wait_reason_summary(admission)
    return {"state": "OBSERVED", **summary}


def read_local_snapshot(*, path, build_sha, database_identity, fetch,
                        clock, reader):
    """Bounded read-only observation of the identified PAPER database."""
    import sqlite3
    import time
    from pathlib import Path
    from terminal.persistence.sqlite_store import SQLiteStore

    unknown = {"state": "UNKNOWN"}
    health = "http://127.0.0.1:8765/api/health"
    try:
        path = Path(path)
        if not path.is_file() or path.is_symlink():
            return unknown
        before = fetch(health)
        expected = {
            "ok": True, "component": "paper_backend",
            "mode": "paper", "paper_live_safe": True,
            "build_sha": build_sha,
            "database_identity": database_identity,
        }
        if any(before.get(k) != v for k, v in expected.items()):
            return unknown
        instance = before.get("process_instance_id")
        if not isinstance(instance, str) or not instance:
            return unknown
        connection = sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro", uri=True,
            timeout=1, isolation_level=None)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            deadline = time.monotonic() + 2
            connection.set_progress_handler(
                lambda: int(time.monotonic() >= deadline), 10000)
            store = SQLiteStore(connection, path, 1000)
            if store.database_identity != database_identity:
                return unknown
            result = reader(store, int(clock() * 1000))
        finally:
            connection.close()
        after = fetch(health)
        if any(after.get(k) != v for k, v in expected.items()):
            return unknown
        if after.get("process_instance_id") != instance:
            return unknown
        return result
    except Exception:
        return unknown
