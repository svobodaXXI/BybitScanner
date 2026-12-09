"""Historical partial LIMIT fills cannot claim a later Robot candidate.

Pure, isolated SQLite fixtures; never mutate an operator PAPER runtime.
"""
from pathlib import Path

import pytest

from terminal.domain.models import Symbol, TradingAccountId
from terminal.persistence.sqlite_store import SQLiteStore


ACCOUNT = TradingAccountId("paper")
SYMBOL = "B2USDT"


def _seed_candidate_and_prior_limit(
    store, *, created_at=100, updated_at=300, filled="242",
    execution_qty="242", execution_at=250, execution_symbol=SYMBOL,
):
    candidate, _ = store.create_robot_candidate(
        candidate_id="later-b2-approval",
        trading_account_id=ACCOUNT,
        symbol=Symbol(SYMBOL),
        status="APPROVED",
        signal_snapshot={"symbol": SYMBOL, "pattern": "Wedge"},
        approved_at_ms=1000,
        updated_at_ms=1001,
    )
    store._connection.execute(
        """INSERT INTO paper_limit_orders (
            order_id, order_link_id, trading_account_id, symbol, side, price,
            quantity, filled_quantity, time_in_force, status, created_at_ms, updated_at_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            "previous-b2-limit", "previous-b2-link", ACCOUNT.value, SYMBOL,
            "Buy", "1", "500", filled, "GTC", "cancelled", created_at, updated_at,
        ),
    )
    if execution_qty is not None:
        store._connection.execute(
            """INSERT INTO executions (
                trading_account_id, category, exec_id, order_id, symbol,
                side, price, quantity, fee, exchange_timestamp_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                ACCOUNT.value, "linear", "prior-exec", "previous-b2-limit",
                execution_symbol, "Buy", "1", execution_qty, "0", execution_at,
            ),
        )
    return candidate


@pytest.mark.parametrize(
    ("created_at", "updated_at", "filled", "execution_qty",
     "execution_at", "execution_symbol", "expected"),
    [
        (100, 300, "242", "242", 250, SYMBOL, True),
        (100, 300, "242", "241", 250, SYMBOL, False),
        (100, 300, "242", None, 250, SYMBOL, False),
        (100, 300, "242", "242", 1000, SYMBOL, False),
        (100, 1000, "242", "242", 250, SYMBOL, False),
        (1000, 1001, "242", "242", 1000, SYMBOL, False),
        (100, 300, "242", "242", 250, "ADAUSDT", False),
        (100, 300, "NaN", "242", 250, SYMBOL, False),
        (100, 300, "0", None, 250, SYMBOL, True),
    ],
)
def test_never_traded_proof_requires_prior_witnessed_cancelled_partial_fill(
    tmp_path: Path, created_at, updated_at, filled, execution_qty,
    execution_at, execution_symbol, expected,
):
    store = SQLiteStore.open(tmp_path / "paper.sqlite3")
    try:
        candidate = _seed_candidate_and_prior_limit(
            store,
            created_at=created_at, updated_at=updated_at, filled=filled,
            execution_qty=execution_qty, execution_at=execution_at,
            execution_symbol=execution_symbol,
        )
        assert store.prove_approved_candidate_never_traded(candidate) is expected
        # Proof reads only; no candidate terminalization or trade fabrication.
        assert store.get_robot_candidate(candidate.candidate_id).status == "APPROVED"
    finally:
        store.close()


def test_post_approval_execution_on_another_order_still_blocks_proof(tmp_path: Path):
    store = SQLiteStore.open(tmp_path / "paper.sqlite3")
    try:
        candidate = _seed_candidate_and_prior_limit(store)
        assert store.prove_approved_candidate_never_traded(candidate)
        store._connection.execute(
            """INSERT INTO executions (
                trading_account_id, category, exec_id, order_id, symbol,
                side, price, quantity, fee, exchange_timestamp_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (ACCOUNT.value, "linear", "new-exec", "another-order", SYMBOL,
             "Buy", "1", "1", "0", 1001),
        )
        assert not store.prove_approved_candidate_never_traded(candidate)
    finally:
        store.close()

def test_pristine_proof_ignores_unrelated_history_cost_without_skipping_evidence(tmp_path: Path):
    path = tmp_path / "paper.sqlite3"
    store = SQLiteStore.open(path)
    indexes = (
        "paper_limit_orders_account_symbol",
        "trading_commands_account_symbol",
        "executions_account_symbol_time",
        "executions_account_order_proof",
    )

    def steps(current, expected):
        count = 0

        def tick():
            nonlocal count
            count += 1
            return 0

        current._connection.set_progress_handler(tick, 1)
        try:
            assert current.prove_approved_candidate_never_traded(candidate) is expected
        finally:
            current._connection.set_progress_handler(None, 0)
        return count

    try:
        candidate = _seed_candidate_and_prior_limit(store)
        small = steps(store, True)
        with store._transaction():
            store._connection.executemany(
                """INSERT INTO paper_limit_orders (
                    order_id, order_link_id, trading_account_id, symbol, side, price,
                    quantity, filled_quantity, time_in_force, status, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [(f"hist-order-{i}", f"hist-link-{i}", ACCOUNT.value, f"HIST{i % 40}USDT",
                  "Buy", "1", "1", "0", "GTC", "cancelled", 1, 2) for i in range(1000)],
            )
            store._connection.executemany(
                """INSERT INTO executions (
                    trading_account_id, category, exec_id, order_id, symbol, side,
                    price, quantity, fee, exchange_timestamp_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [(ACCOUNT.value, "linear", f"hist-exec-{i}", f"hist-execution-order-{i}",
                  f"HIST{i % 40}USDT", "Buy", "1", "1", "0", 2) for i in range(1000)],
            )
            store._connection.executemany(
                """INSERT INTO trading_commands (
                    command_id, order_link_id, trading_account_id, category, symbol,
                    position_idx, command_kind, side, requested_notional, origin,
                    controller, current_state, version, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [(f"hist-command-{i}", f"hist-command-link-{i}", ACCOUNT.value, "linear",
                  f"HIST{i % 40}USDT", 0, "create_market", "Buy", "1",
                  "terminal_manual", "manual", "filled", 1, 1, 2) for i in range(1000)],
            )
        indexed = steps(store, True)
        assert indexed - small < 250
        for name in indexes:
            store._connection.execute(f"DROP INDEX {name}")
        unindexed = steps(store, True)
        assert unindexed > indexed * 5
        version = store._connection.execute("PRAGMA user_version").fetchone()[0]
    finally:
        store.close()

    reopened = SQLiteStore.open(path)
    try:
        assert reopened._connection.execute("PRAGMA user_version").fetchone()[0] == version
        assert steps(reopened, True) < unindexed // 5
        reopened._connection.execute(
            """INSERT INTO executions (
                trading_account_id, category, exec_id, order_id, symbol,
                side, price, quantity, fee, exchange_timestamp_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (ACCOUNT.value, "linear", "late-target-exec", "unrelated-target-order", SYMBOL,
             "Buy", "1", "1", "0", 1001),
        )
        steps(reopened, False)
        for name in indexes:
            reopened._connection.execute(f"DROP INDEX {name}")
        steps(reopened, False)
        assert reopened.get_robot_candidate(candidate.candidate_id).status == "APPROVED"
    finally:
        reopened.close()

