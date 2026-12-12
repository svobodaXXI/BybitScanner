"""Bounded ownership proof on temporary SQLite; no runtime or planner calls."""
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from terminal.domain.models import (
    Category, Execution, ExecutionDedupKey, ExecutionId, OrderId, OrderSide,
    PositionKey, PositionSide, Price, Quantity, Notional, Symbol, TradingAccountId,
)
from terminal.paper.box_ownership import BoxOwnershipError
from terminal.persistence import schema
from terminal.persistence.sqlite_store import (
    SQLiteStore, PositionProjectionUpdate, DuplicateIdentity, PersistenceError,
    ExecutionApplyResult, SchemaError, BoxOwnedPaperLimitSpec,
    BoxOwnedPaperMarketSpec,
)
from tests.test_box_plan_persistence import snapshot, trade_args


class BoxOrderOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "paper.sqlite3"
        self.store = SQLiteStore.open(self.path)
        self.account = TradingAccountId("paper")
        self.key = PositionKey(self.account, Category.LINEAR, Symbol("BTCUSDT"), 0)
        self.plan, _ = self.store.save_box_plan_only(snapshot=snapshot(), created_at_ms=3001)
        with self.store._transaction():
            self.store._write_projection(self.projection("0", None, 4000))
        self.assertTrue(self.store.begin_box_attempt_ownership(self.plan.candidate_id))
        for order, role, slot in (("entry-1", "ENTRY", 1), ("entry-2", "ENTRY", 2),
                                  ("exit-1", "EXIT", 1), ("stop", "EXIT", 0)):
            self.store.reserve_box_order_identity(
                self.plan.candidate_id, order_id=OrderId(order), role=role, slot=slot)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def projection(self, remaining, average, at, side=PositionSide.LONG):
        current = self.store.get_position_projection(self.key)
        qty = D(remaining)
        return PositionProjectionUpdate(
            self.key, side if qty else PositionSide.FLAT, Quantity(qty),
            Price(D(average)) if average is not None else None, D(0), D(0),
            Notional(qty * D(average or 0)), "synced",
            current.version if current else None, at)

    def fill(self, eid, order, side, qty, price, remaining, average, at,
             position_side=PositionSide.LONG):
        execution = Execution(
            ExecutionDedupKey(self.account, Category.LINEAR, ExecutionId(eid)),
            OrderId(order), self.key.symbol, side, Price(D(price)), Quantity(D(qty)), D(0), at)
        projection = self.projection(remaining, average, at, position_side)
        self.assertEqual(self.store.apply_execution_once(execution, projection), ExecutionApplyResult.APPLIED)
        return execution, projection

    def proof(self):
        return self.store.prove_box_owned_position(self.plan.candidate_id)

    def test_terminal_box_quarantine_proof_reuses_admission_and_read_snapshot(self):
        self.fill("emergency-entry", "entry-1", OrderSide.BUY,
                  "2", "94", "2", "94", 5000)
        robot, _ = self.store.handoff_box_plan_to_robot(
            self.plan.candidate_id, symbol=self.key.symbol,
            expected_snapshot_sha256=self.plan.snapshot_sha256, approved_at_ms=4001,
        )
        self.store.save_robot_candidate_state(
            robot.candidate_id, status="INVALIDATED",
            robot_state={"execution": {"box_emergency_close_intent": {
                "slot": 0, "symbol": self.key.symbol.value, "order_id": "stop",
                "quantity": "2", "side": "Sell",
            }}},
            expected_revision=robot.state_revision, updated_at_ms=5001,
        )
        # A terminal marker is not enough to release an unsettled exposure.
        with self.store.autopilot_decision_transaction():
            self.assertEqual(self.store.robot_account_quarantines(self.account),
                             {self.key.symbol.value: (robot.candidate_id,)})
            self.assertTrue(self.store._connection.in_transaction)
        self.fill("emergency-exit", "stop", OrderSide.SELL,
                  "2", "90", "0", None, 6000)
        # Exact EXIT-0 and reconciled FLAT release only this proven marker.
        # The same-snapshot terminal proof reads the successor just once;
        # every new snapshot still re-proves it from durable evidence.
        with patch.object(self.store, "_box_latched_stop_shadow_owner",
                          wraps=self.store._box_latched_stop_shadow_owner) as lookup:
            with self.store.autopilot_decision_transaction():
                self.assertEqual(self.store.robot_account_quarantines(self.account), {})
                self.assertTrue(self.store._connection.in_transaction)
            lookup.assert_called_once_with(self.plan.candidate_id)
        with SQLiteStore.open_reader(self.path) as reader:
            with patch.object(reader, "_box_latched_stop_shadow_owner",
                              wraps=reader._box_latched_stop_shadow_owner) as lookup:
                with reader.read_snapshot():
                    self.assertEqual(reader.robot_account_quarantines(self.account), {})
                    self.assertTrue(reader._connection.in_transaction)
                lookup.assert_called_once_with(self.plan.candidate_id)
                self.assertEqual(reader.robot_account_quarantines(self.account), {})
                self.assertEqual(lookup.call_count, 2)
                self.assertFalse(reader._connection.in_transaction)

        # Same symbol later trades, including a new open position, cannot
        # resurrect the settled historical emergency marker.
        self.fill("later-buy", "unrelated-buy", OrderSide.BUY,
                  "1", "95", "1", "95", 7000)
        with SQLiteStore.open_reader(self.path) as reader:
            self.assertEqual(reader.robot_account_quarantines(self.account), {})
        # The ordinary live proof must still reject foreign executions.
        with self.assertRaisesRegex(BoxOwnershipError, "foreign execution"):
            self.proof()
        self.fill("later-sell", "unrelated-sell", OrderSide.SELL,
                  "1", "96", "0", None, 8000)
        with self.store.autopilot_decision_transaction():
            self.assertEqual(self.store.robot_account_quarantines(self.account), {})
        # A later execution of an OLD owned order is not unrelated history.
        self.fill("late-owned", "entry-2", OrderSide.BUY,
                  "1", "93", "1", "93", 9000)
        with self.assertRaisesRegex(BoxOwnershipError, "owned execution after terminal"):
            self.store.robot_account_quarantines(self.account)

    def test_terminal_box_marker_does_not_ignore_foreign_prefix(self):
        robot, _ = self.store.handoff_box_plan_to_robot(
            self.plan.candidate_id, symbol=self.key.symbol,
            expected_snapshot_sha256=self.plan.snapshot_sha256, approved_at_ms=4001,
        )
        self.store.save_robot_candidate_state(
            robot.candidate_id, status="INVALIDATED",
            robot_state={"execution": {"box_emergency_close_intent": {
                "slot": 0, "symbol": self.key.symbol.value, "order_id": "stop",
                "quantity": "2", "side": "Sell",
            }}}, expected_revision=robot.state_revision, updated_at_ms=5001,
        )
        self.fill("owned-entry", "entry-1", OrderSide.BUY,
                  "2", "94", "2", "94", 5000)
        self.fill("foreign-buy", "foreign-entry", OrderSide.BUY,
                  "1", "94", "3", "94", 5100)
        self.fill("foreign-sell", "foreign-exit", OrderSide.SELL,
                  "1", "94", "2", "94", 5200)
        self.fill("owned-exit", "stop", OrderSide.SELL,
                  "2", "90", "0", None, 6000)
        with self.assertRaisesRegex(BoxOwnershipError, "foreign execution"):
            self.store.robot_account_quarantines(self.account)

    def _latched_stop_with_abandoned_exit_zero(self):
        from terminal.domain.models import CommandId
        self.fill("entry-fill-shadow", "entry-1", OrderSide.BUY,
                  "2", "94", "2", "94", 5000)
        robot, _ = self.store.handoff_box_plan_to_robot(
            self.plan.candidate_id, symbol=Symbol("BTCUSDT"),
            expected_snapshot_sha256=self.plan.snapshot_sha256,
            approved_at_ms=4001,
        )
        args = trade_args(robot.candidate_id)
        args.update(
            trade_id="shadow-stop-trade", pattern="IKIGAI_BOX",
            entry_time_ms=5000, entry_quantity=D("2"),
            entry_position_version=self.store.get_position_projection(self.key).version,
            created_at_ms=5000,
        )
        self.store.create_robot_trade(**args)
        robot = self.store.get_robot_candidate(robot.candidate_id)
        self.store.save_robot_candidate_state(
            robot.candidate_id, status="OPEN",
            robot_state={"execution": {"box_manual_close_intent": {
                "slot": 0, "order_id": "stop",
                "command_id": "command-abandoned",
                "order_link_id": "link-abandoned",
            }}},
            expected_revision=robot.state_revision, updated_at_ms=5001,
        )
        obligation, _ = self.store.latch_paper_protection_obligation(
            trade_id="shadow-stop-trade", protection_version=1,
            winning_leg="STOP", trigger_price=D("90"),
            observed_exit_price=D("89.5"), observed_quantity=D("2"),
            market_event_id="book-stop-shadow", source_received_at_ms=5100,
            source_generation=1, source_sequence=5, source_update_id=5,
            source_event_at_ms=5099, source_matching_engine_cts_ms=None,
            observed_bid_price=D("89.4"), observed_ask_price=D("89.5"),
            latched_at_ms=5100,
        )
        return obligation

    def test_latched_stop_successor_is_proven_without_mutating_immutable_box_owner(self):
        obligation = self._latched_stop_with_abandoned_exit_zero()
        self.assertTrue(self.store.prove_box_latched_stop_successor(
            self.plan.candidate_id, obligation.order_id,
        ))
        owners = self.store.load_box_order_ownership(self.plan.candidate_id)
        self.assertEqual(
            {owner.order_id.value for owner in owners if owner.role == "EXIT" and owner.slot == 0},
            {"stop", obligation.order_id.value},
        )
        self.assertEqual(
            self.store._connection.execute(
                "SELECT order_id FROM box_order_ownership WHERE candidate_id=? AND role='EXIT' AND slot=0",
                (self.plan.candidate_id,),
            ).fetchone()[0], "stop",
        )
        self.assertEqual(self.proof().remaining_quantity, D("2"))
        self.fill(
            obligation.exec_id.value, obligation.order_id.value,
            OrderSide.SELL, "2", "89.5", "0", None, 5200,
        )
        self.assertEqual(self.proof().remaining_quantity, D("0"))

    def test_submitted_manual_exit_prevents_stop_successor_attribution(self):
        obligation = self._latched_stop_with_abandoned_exit_zero()
        self.store.create_paper_limit(
            client_action_id="abandoned-submitted", request_fingerprint="abandoned-submitted",
            order_id=OrderId("stop"), order_link_id="link-abandoned",
            trading_account_id=self.account, symbol=self.key.symbol,
            side=OrderSide.SELL, price=D("96"), quantity=D("2"),
            created_at_ms=5101,
        )
        self.assertFalse(self.store.prove_box_latched_stop_successor(
            self.plan.candidate_id, obligation.order_id,
        ))
        self.assertNotIn(
            obligation.order_id.value,
            {owner.order_id.value for owner in
             self.store.load_box_order_ownership(self.plan.candidate_id)},
        )
        # Raw execution journal ingestion is not an ownership assertion.
        # With a submitted predecessor, the Box proof must reject any
        # unrelated successor fill rather than accepting a fake close.
        self.fill(
            obligation.exec_id.value, obligation.order_id.value,
            OrderSide.SELL, "2", "89.5", "0", None, 5200,
        )
        with self.assertRaises(BoxOwnershipError):
            self.proof()

    def test_first_grid_is_all_or_nothing(self):
        data = snapshot()
        data["identity"]["a_time_ms"] = 997
        candidate, _ = self.store.save_box_plan_only(snapshot=data, created_at_ms=3002)
        self.assertTrue(self.store.begin_box_attempt_ownership(candidate.candidate_id))
        orders = tuple(
            BoxOwnedPaperLimitSpec(
                slot=slot,
                client_action_id=f"grid-{slot}",
                request_fingerprint=f"grid-fp-{slot}",
                order_id=OrderId(f"grid-order-{slot}"),
                order_link_id=f"grid-link-{slot}",
                side=OrderSide.BUY,
                price=D(price),
                quantity=D("2"),
                created_at_ms=5000 + slot,
            )
            for slot, price in enumerate(("94", "93.2", "92.4", "91.6"), start=1)
        )
        created = self.store.create_box_owned_paper_grid(
            candidate.candidate_id,
            trading_account_id=self.account,
            symbol=self.key.symbol,
            orders=orders,
        )
        self.assertEqual(tuple(order.order_id for order in created),
                         tuple(item.order_id for item in orders))

        other = snapshot()
        other["identity"]["a_time_ms"] = 996
        failed, _ = self.store.save_box_plan_only(snapshot=other, created_at_ms=3003)
        self.assertTrue(self.store.begin_box_attempt_ownership(failed.candidate_id))
        self.store.create_paper_limit(
            client_action_id="occupied", request_fingerprint="occupied-fp",
            order_id=OrderId("occupied"), order_link_id="grid-fail-link-3",
            trading_account_id=self.account, symbol=self.key.symbol,
            side=OrderSide.BUY, price=D("92"), quantity=D("1"), created_at_ms=5100,
        )
        failing_orders = tuple(
            BoxOwnedPaperLimitSpec(
                slot=slot,
                client_action_id=f"grid-fail-{slot}",
                request_fingerprint=f"grid-fail-fp-{slot}",
                order_id=OrderId(f"grid-fail-order-{slot}"),
                order_link_id=f"grid-fail-link-{slot}",
                side=OrderSide.BUY,
                price=D(price),
                quantity=D("2"),
                created_at_ms=5200 + slot,
            )
            for slot, price in enumerate(("94", "93.2", "92.4", "91.6"), start=1)
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.create_box_owned_paper_grid(
                failed.candidate_id,
                trading_account_id=self.account,
                symbol=self.key.symbol,
                orders=failing_orders,
            )
        self.assertEqual(self.store._connection.execute(
            "SELECT COUNT(*) FROM box_order_ownership WHERE candidate_id=?",
            (failed.candidate_id,),
        ).fetchone()[0], 0)
        self.assertEqual(sum(
            self.store.get_paper_limit(item.order_id.value, self.account) is not None
            for item in failing_orders
        ), 0)

    def test_mixed_entry_ownership_reserves_market_and_creates_limits_atomically(self):
        data = snapshot()
        data["identity"]["a_time_ms"] = 995
        candidate, _ = self.store.save_box_plan_only(snapshot=data, created_at_ms=3004)
        self.assertTrue(self.store.begin_box_attempt_ownership(candidate.candidate_id))

        markets = (
            BoxOwnedPaperMarketSpec(1, OrderId("mixed-market-1")),
            BoxOwnedPaperMarketSpec(2, OrderId("mixed-market-2")),
        )
        limits = tuple(
            BoxOwnedPaperLimitSpec(
                slot=slot,
                client_action_id=f"mixed-limit-{slot}",
                request_fingerprint=f"mixed-limit-fp-{slot}",
                order_id=OrderId(f"mixed-limit-order-{slot}"),
                order_link_id=f"mixed-limit-link-{slot}",
                side=OrderSide.BUY,
                price=D(price),
                quantity=D("2"),
                created_at_ms=5300 + slot,
            )
            for slot, price in ((3, "92.4"), (4, "91.6"))
        )
        created = self.store.create_box_mixed_entry_ownership(
            candidate.candidate_id,
            trading_account_id=self.account,
            symbol=self.key.symbol,
            market_orders=markets,
            limit_orders=limits,
        )
        self.assertEqual(
            [item.order_id.value for item in created],
            ["mixed-limit-order-3", "mixed-limit-order-4"],
        )
        rows = self.store._connection.execute(
            "SELECT order_id, role, slot FROM box_order_ownership "
            "WHERE candidate_id=? ORDER BY slot",
            (candidate.candidate_id,),
        ).fetchall()
        self.assertEqual(
            [(row["order_id"], row["role"], row["slot"]) for row in rows],
            [
                ("mixed-market-1", "ENTRY", 1),
                ("mixed-market-2", "ENTRY", 2),
                ("mixed-limit-order-3", "ENTRY", 3),
                ("mixed-limit-order-4", "ENTRY", 4),
            ],
        )

    def test_owned_limit_identity_and_order_are_one_transaction(self):
        order, created = self.store.create_box_owned_paper_limit(
            self.plan.candidate_id, role="ENTRY", slot=3,
            client_action_id="box-entry-3", request_fingerprint="box-entry-3-fp",
            order_id=OrderId("entry-3"), order_link_id="box-entry-3-link",
            trading_account_id=self.account, symbol=self.key.symbol,
            side=OrderSide.BUY, price=D("93"), quantity=D("2"), created_at_ms=4500,
        )
        self.assertTrue(created)
        self.assertEqual(order.order_id, OrderId("entry-3"))
        replay, replay_created = self.store.create_box_owned_paper_limit(
            self.plan.candidate_id, role="ENTRY", slot=3,
            client_action_id="box-entry-3", request_fingerprint="box-entry-3-fp",
            order_id=OrderId("entry-3"), order_link_id="box-entry-3-link",
            trading_account_id=self.account, symbol=self.key.symbol,
            side=OrderSide.BUY, price=D("93"), quantity=D("2"), created_at_ms=4500,
        )
        self.assertFalse(replay_created)
        self.assertEqual(replay, order)

        self.store.create_paper_limit(
            client_action_id="foreign", request_fingerprint="foreign-fp",
            order_id=OrderId("foreign"), order_link_id="occupied-link",
            trading_account_id=self.account, symbol=self.key.symbol,
            side=OrderSide.BUY, price=D("92"), quantity=D("1"), created_at_ms=4600,
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.create_box_owned_paper_limit(
                self.plan.candidate_id, role="ENTRY", slot=4,
                client_action_id="box-entry-4", request_fingerprint="box-entry-4-fp",
                order_id=OrderId("entry-4"), order_link_id="occupied-link",
                trading_account_id=self.account, symbol=self.key.symbol,
                side=OrderSide.BUY, price=D("92"), quantity=D("2"), created_at_ms=4700,
            )
        self.assertIsNone(self.store._connection.execute(
            "SELECT 1 FROM box_order_ownership WHERE order_id='entry-4'"
        ).fetchone())

    def test_partial_entry_growth_exit_duplicate_and_restart(self):
        self.fill("e1", "entry-1", OrderSide.BUY, "1", "94", "1", "94", 5000)
        self.assertEqual(self.proof().remaining_quantity, D(1))
        self.fill("e2", "entry-1", OrderSide.BUY, "1", "94", "2", "94", 6000)
        self.fill("e3", "entry-2", OrderSide.BUY, "2", "93.2", "4", "93.6", 7000)
        self.assertEqual(self.proof().remaining_quantity, D(4))
        execution, projection = self.fill("x1", "exit-1", OrderSide.SELL, "1", "99.2", "3", "93.6", 8000)
        proof = self.proof()
        self.assertEqual((proof.entry_quantity, proof.exit_quantity, proof.remaining_quantity), (D(4), D(1), D(3)))
        self.assertEqual(proof.entry_by_slot, (D(2), D(2), D(0), D(0)))
        self.assertEqual(proof.exit_by_slot, (D(1), D(0), D(0), D(0)))
        self.assertEqual(proof.average_entry, D("93.6"))
        self.assertEqual(proof.average_exit, D("99.2"))
        self.assertEqual(proof.realized_pnl, D("5.6"))
        self.assertEqual(proof.accumulated_fee, D("0"))
        self.assertFalse(proof.execution_authorized)
        self.assertEqual(self.store.apply_execution_once(execution, projection), ExecutionApplyResult.DUPLICATE)
        self.assertEqual(self.proof(), proof)
        self.store.close()
        self.store = SQLiteStore.open(self.path)
        self.assertFalse(self.store.begin_box_attempt_ownership(self.plan.candidate_id))
        self.assertFalse(self.store.reserve_box_order_identity(
            self.plan.candidate_id, order_id=OrderId("entry-1"), role="ENTRY", slot=1))
        self.assertEqual(self.proof(), proof)
        self.assertEqual(self.store.get_robot_candidate(self.plan.candidate_id), self.plan)
        self.fill("x2", "stop", OrderSide.SELL, "3", "89.6", "0", None, 9000)
        self.assertEqual(self.proof().remaining_quantity, D(0))

    def test_balanced_foreign_mutations_do_not_hide_in_same_net_position(self):
        self.fill("e1", "entry-1", OrderSide.BUY, "1", "94", "1", "94", 5000)
        self.fill("f1", "manual-buy", OrderSide.BUY, "1", "94", "2", "94", 6000)
        self.fill("f2", "manual-sell", OrderSide.SELL, "1", "94", "1", "94", 7000)
        with self.assertRaisesRegex(BoxOwnershipError, "foreign"):
            self.proof()

    def test_projection_mutation_and_missing_execution_fail_closed(self):
        self.fill("e1", "entry-1", OrderSide.BUY, "1", "94", "1", "94", 5000)
        with self.store._transaction():
            self.store._write_projection(self.projection("1", "94", 6000))
        with self.assertRaisesRegex(BoxOwnershipError, "version"):
            self.proof()
        self.store._connection.execute("DELETE FROM executions WHERE exec_id='e1'")
        with self.assertRaisesRegex(BoxOwnershipError, "missing execution"):
            self.proof()

    def test_conflicting_and_retrospective_ownership_rejected(self):
        other = snapshot()
        other["identity"]["a_time_ms"] = 999
        candidate, _ = self.store.save_box_plan_only(snapshot=other, created_at_ms=3001)
        self.store.begin_box_attempt_ownership(candidate.candidate_id)
        with self.assertRaises(DuplicateIdentity):
            self.store.reserve_box_order_identity(candidate.candidate_id,
                order_id=OrderId("entry-1"), role="ENTRY", slot=1)
        with self.assertRaises(DuplicateIdentity):
            self.store.reserve_box_order_identity(self.plan.candidate_id,
                order_id=OrderId("replacement"), role="ENTRY", slot=1)
        self.store.create_paper_limit(client_action_id="manual", request_fingerprint="manual",
            order_id=OrderId("manual"), order_link_id="manual", trading_account_id=self.account,
            symbol=self.key.symbol, side=OrderSide.BUY, price=D(92), quantity=D(1), created_at_ms=4001)
        with self.assertRaisesRegex(DuplicateIdentity, "pre-existing"):
            self.store.reserve_box_order_identity(self.plan.candidate_id,
                order_id=OrderId("manual"), role="ENTRY", slot=3)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store._connection.execute("UPDATE box_order_ownership SET role='EXIT'")

    def test_position_mismatch_and_ambiguous_chronology_rejected(self):
        self.fill("e1", "entry-1", OrderSide.BUY, "1", "94", "1", "95", 5000)
        with self.assertRaisesRegex(BoxOwnershipError, "actual position"):
            self.proof()
        self.fill("e2", "entry-1", OrderSide.BUY, "1", "94", "2", "94", 5000)
        with self.assertRaisesRegex(BoxOwnershipError, "chronology"):
            self.proof()

    def test_wrong_entry_side_rejected(self):
        self.fill("e1", "entry-1", OrderSide.SELL, "1", "94", "1", "94", 5000, PositionSide.SHORT)
        with self.assertRaisesRegex(BoxOwnershipError, "direction"):
            self.proof()

    def test_exit_cannot_reverse_and_grid_part_cannot_overfill(self):
        self.fill("e1", "entry-1", OrderSide.BUY, "1", "94", "1", "94", 5000)
        self.fill("x1", "stop", OrderSide.SELL, "2", "89", "1", "89", 6000, PositionSide.SHORT)
        with self.assertRaisesRegex(BoxOwnershipError, "exceeds"):
            self.proof()

    def test_grid_part_cannot_overfill(self):
        self.fill("e1", "entry-1", OrderSide.BUY, "3", "94", "3", "94", 5000)
        with self.assertRaisesRegex(BoxOwnershipError, "grid part"):
            self.proof()

    def test_late_execution_cannot_rewrite_baseline(self):
        self.fill("e1", "entry-1", OrderSide.BUY, "1", "94", "1", "94", 3999)
        with self.assertRaisesRegex(BoxOwnershipError, "baseline execution"):
            self.proof()

    def test_reserved_identity_cannot_execute_another_symbol(self):
        self.key = PositionKey(self.account, Category.LINEAR, Symbol("ETHUSDT"), 0)
        self.fill("e1", "entry-1", OrderSide.BUY, "1", "94", "1", "94", 5000)
        with self.assertRaisesRegex(BoxOwnershipError, "foreign execution scope"):
            self.proof()

    def test_missing_baseline_cannot_be_adopted_after_entry(self):
        other = snapshot()
        other["identity"]["a_time_ms"] = 998
        candidate, _ = self.store.save_box_plan_only(snapshot=other, created_at_ms=3001)
        with self.assertRaisesRegex(BoxOwnershipError, "baseline"):
            self.store.prove_box_owned_position(candidate.candidate_id)
        self.fill("e1", "entry-1", OrderSide.BUY, "1", "94", "1", "94", 5000)
        with self.assertRaisesRegex(PersistenceError, "FLAT"):
            self.store.begin_box_attempt_ownership(candidate.candidate_id)

    def test_v22_migration_preserves_wedge_attestations_and_rolls_back(self):
        path = Path(self.tmp.name) / "legacy.sqlite3"
        con = sqlite3.connect(path, isolation_level=None)
        con.row_factory = sqlite3.Row
        # Build exactly v22, independent of how many migrations follow v23.
        statements = schema.SCHEMA_V1_STATEMENTS + tuple(
            statement
            for version in range(2, 23)
            for statement in getattr(schema, f"SCHEMA_V{version}_MIGRATION_STATEMENTS")
        )
        for statement in statements:
            con.execute(statement)
        con.execute("PRAGMA user_version=22")
        self.assertIsNone(con.execute("SELECT name FROM sqlite_master WHERE name='box_attempt_ownership'").fetchone())
        legacy = SQLiteStore(con, path, 5000)
        legacy.create_robot_candidate(candidate_id="wedge", trading_account_id=self.account,
            symbol=self.key.symbol, status="APPROVED", signal_snapshot={"pattern": "Falling Wedge"},
            approved_at_ms=1, updated_at_ms=1)
        legacy.create_robot_trade(**trade_args("wedge"))
        before = legacy.get_robot_trade("trade-1")
        legacy.close()
        with patch("terminal.persistence.sqlite_store.SCHEMA_V23_MIGRATION_STATEMENTS",
                   schema.SCHEMA_V23_MIGRATION_STATEMENTS + ("INVALID SQL",)):
            with self.assertRaises(SchemaError):
                SQLiteStore.open(path)
        con = sqlite3.connect(path)
        self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], 22)
        self.assertIsNone(con.execute("SELECT name FROM sqlite_master WHERE name='box_attempt_ownership'").fetchone())
        con.close()
        migrated = SQLiteStore.open(path)
        try:
            self.assertEqual(migrated.get_robot_trade("trade-1"), before)
            self.assertEqual(migrated.get_robot_candidate("wedge").status, "OPEN")
            self.assertEqual(migrated._connection.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(migrated._connection.execute("PRAGMA user_version").fetchone()[0], schema.SCHEMA_VERSION)
        finally:
            migrated.close()
