from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from robot_state_machine import initialize_state
from scanner_geometry_cursor import ScannerGeometryCursorError
from terminal.application.robot_recovery import (
    PAUSED,
    PAPER_CANDIDATE_QUARANTINED,
    READY,
    RECONCILING,
    RobotRecoveryCoordinator,
    RobotRecoveryError,
)
from terminal.domain.models import (
    Category, Execution, ExecutionDedupKey, ExecutionId, Notional, OrderId,
    OrderSide, PositionKey, PositionSide, Price, Quantity, Symbol,
    TradingAccountId,
)
from terminal.persistence.sqlite_store import PositionProjectionUpdate, SQLiteStore


ACCOUNT_ID = TradingAccountId("paper")


def _snapshot():
    return {
        "symbol": "TESTUSDT",
        "pattern": "Falling Wedge",
        "geometry": {
            "upper_line": {"slope": -1.0, "intercept": 200.0},
            "lower_line": {"slope": -0.5, "intercept": 145.0},
            "apex": {"index": 110, "price": 90.0, "valid_intersection": True},
            "current_index": 100,
        },
    }


def _state():
    candidate = {
        "candidate_id": "candidate-1",
        "status": "APPROVED",
        "timeframe": "1",
        "symbol": "TESTUSDT",
        "signal_snapshot": _snapshot(),
    }
    state, _ = initialize_state(candidate)
    return state


class _Clock:
    def __init__(self, value=1000):
        self.value = value

    def __call__(self):
        self.value += 1
        return self.value


class RobotRecoveryCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = SQLiteStore.open(Path(self.temp_dir.name) / "terminal.db")
        self.clock = _Clock()

    def tearDown(self):
        self.store.close()
        self.temp_dir.cleanup()

    def _initialize_running(self):
        state = self.store.initialize_robot_runtime_state(
            ACCOUNT_ID, updated_at_ms=self.clock(),
        )
        return self.store.update_robot_runtime_state(
            ACCOUNT_ID,
            mode="ROBOT_RUNNING",
            recovery_status=READY,
            reason=None,
            expected_version=state.version,
            updated_at_ms=self.clock(),
        )

    def _create_waiting_candidate(self, *, snapshot=None):
        candidate, created = self.store.create_robot_candidate(
            candidate_id="candidate-1",
            trading_account_id=ACCOUNT_ID,
            symbol=Symbol("TESTUSDT"),
            status="APPROVED",
            signal_snapshot=snapshot or _snapshot(),
            approved_at_ms=self.clock(),
            updated_at_ms=self.clock(),
        )
        self.assertTrue(created)
        return self.store.save_robot_candidate_state(
            candidate.candidate_id,
            status="APPROVED",
            robot_state=_state(),
            expected_revision=candidate.state_revision,
            updated_at_ms=self.clock(),
        )

    def _create_box_waiting_candidate(self):
        candidate, created = self.store.create_robot_candidate(
            candidate_id="box-candidate",
            trading_account_id=ACCOUNT_ID,
            symbol=Symbol("BOXUSDT"),
            status="APPROVED",
            signal_snapshot={"symbol": "BOXUSDT", "pattern": "IKIGAI_BOX"},
            approved_at_ms=self.clock(),
            updated_at_ms=self.clock(),
        )
        self.assertTrue(created)
        return self.store.save_robot_candidate_state(
            candidate.candidate_id,
            status="APPROVED",
            robot_state={
                "state_version": "1.0",
                "phase": "BOX_ENTRY_READY",
                "pattern": "IKIGAI_BOX",
            },
            expected_revision=candidate.state_revision,
            updated_at_ms=self.clock(),
        )

    def _create_open_candidate(self):
        symbol = Symbol("TESTUSDT")
        position_key = PositionKey(ACCOUNT_ID, Category.LINEAR, symbol, 0)
        candidate, created = self.store.create_robot_candidate(
            candidate_id="candidate-open",
            trading_account_id=ACCOUNT_ID,
            symbol=symbol,
            status="APPROVED",
            signal_snapshot=_snapshot(),
            approved_at_ms=self.clock(),
            updated_at_ms=self.clock(),
        )
        self.assertTrue(created)

        entry_at = self.clock()
        self.store.apply_execution_once(
            Execution(
                dedup_key=ExecutionDedupKey(
                    ACCOUNT_ID, Category.LINEAR, ExecutionId("entry-open-exec"),
                ),
                order_id=OrderId("entry-open-order"),
                symbol=symbol,
                side=OrderSide.BUY,
                price=Price(Decimal("100")),
                quantity=Quantity(Decimal("1")),
                fee=Decimal("0"),
                exchange_timestamp_ms=entry_at,
            ),
            PositionProjectionUpdate(
                position_key=position_key,
                side=PositionSide.LONG,
                quantity=Quantity(Decimal("1")),
                average_entry=Price(Decimal("100")),
                realized_pnl=Decimal("0"),
                accumulated_fee=Decimal("0"),
                engaged_notional=Notional(Decimal("100")),
                sync_state="synced",
                expected_version=None,
                updated_at_ms=entry_at,
            ),
        )
        position = self.store.get_position_projection(position_key)
        self.assertIsNotNone(position)

        _, trade_created = self.store.create_robot_trade(
            trade_id="trade-open",
            trading_account_id=ACCOUNT_ID,
            candidate_id=candidate.candidate_id,
            symbol=symbol,
            direction="LONG",
            pattern="Falling Wedge",
            source_timeframe="1",
            signal_time_ms=10,
            entry_time_ms=entry_at,
            entry_path="MARKET",
            actual_wv=Decimal("1"),
            average_entry=Decimal("100"),
            stop_price=Decimal("98"),
            take_price=Decimal("103"),
            entry_quantity=Decimal("1"),
            entry_position_version=position.version,
            created_at_ms=self.clock(),
        )
        self.assertTrue(trade_created)
        self.store.mutate_paper_protection_leg(
            client_action_id="open-stop",
            request_fingerprint="open-stop",
            operation="create",
            position_key=position_key,
            leg="stop",
            trigger=Decimal("98"),
            updated_at_ms=self.clock(),
        )
        self.store.mutate_paper_protection_leg(
            client_action_id="open-take",
            request_fingerprint="open-take",
            operation="create",
            position_key=position_key,
            leg="take",
            trigger=Decimal("103"),
            updated_at_ms=self.clock(),
        )

    def test_first_run_stays_stopped_and_admission_closed(self):
        coordinator = RobotRecoveryCoordinator(
            self.store, ACCOUNT_ID, clock_ms=self.clock,
        )
        result = coordinator.recover()
        self.assertEqual(result.runtime_state.mode, "ROBOT_STOPPED")
        self.assertEqual(result.runtime_state.recovery_status, "ROBOT_STOPPED")
        self.assertFalse(result.admission_ready)
        self.assertFalse(coordinator.admission_ready())

    def test_stopped_with_surviving_open_trade_requires_reconciliation(self):
        self._create_open_candidate()
        coordinator = RobotRecoveryCoordinator(
            self.store, ACCOUNT_ID, clock_ms=self.clock,
        )
        result = coordinator.recover()
        self.assertEqual(result.runtime_state.mode, "ROBOT_STOPPED")
        self.assertEqual(result.runtime_state.recovery_status, "RECONCILIATION_REQUIRED")
        self.assertFalse(result.admission_ready)

    def test_stopped_reconciliation_required_is_not_auto_cleared(self):
        runtime = self.store.initialize_robot_runtime_state(
            ACCOUNT_ID, updated_at_ms=self.clock(),
        )
        self.store.update_robot_runtime_state(
            ACCOUNT_ID,
            mode="ROBOT_STOPPED",
            recovery_status="RECONCILIATION_REQUIRED",
            reason="earlier ambiguous recovery",
            expected_version=runtime.version,
            updated_at_ms=self.clock(),
        )
        coordinator = RobotRecoveryCoordinator(
            self.store, ACCOUNT_ID, clock_ms=self.clock,
        )
        result = coordinator.recover()
        self.assertEqual(result.runtime_state.recovery_status, "RECONCILIATION_REQUIRED")
        self.assertEqual(result.runtime_state.reason, "earlier ambiguous recovery")
        self.assertFalse(result.admission_ready)

    def test_running_waiting_candidate_recovers_before_ready(self):
        original = self._create_waiting_candidate()
        self._initialize_running()
        coordinator = RobotRecoveryCoordinator(
            self.store,
            ACCOUNT_ID,
            latest_geometry_index_provider=lambda symbol, snapshot: 105,
            clock_ms=self.clock,
        )
        result = coordinator.recover()
        self.assertEqual(result.runtime_state.mode, "ROBOT_RUNNING")
        self.assertEqual(result.runtime_state.recovery_status, READY)
        self.assertTrue(result.admission_ready)
        recovered = self.store.get_robot_candidate(original.candidate_id)
        self.assertIsNotNone(recovered)
        self.assertEqual(recovered.state_revision, original.state_revision + 1)
        self.assertEqual(recovered.robot_state["geometry_cursor"], 105)
        self.assertEqual(recovered.robot_state["phase"], "WAITING_BREAKOUT")

    def test_inert_candidate_missing_cursor_is_quarantined_without_global_fence(self):
        original = self._create_waiting_candidate()
        self._initialize_running()
        coordinator = RobotRecoveryCoordinator(
            self.store, ACCOUNT_ID, clock_ms=self.clock,
        )
        result = coordinator.recover()
        self.assertEqual(result.runtime_state.recovery_status, READY)
        self.assertTrue(result.admission_ready)
        self.assertEqual(result.decisions[0].status, PAPER_CANDIDATE_QUARANTINED)
        quarantined = self.store.get_robot_candidate(original.candidate_id)
        self.assertEqual(quarantined.status, "INVALIDATED")
        self.assertEqual(quarantined.state_revision, original.state_revision + 1)
        self.assertEqual(
            quarantined.robot_state["paper_quarantine"]["reason"],
            "CANDIDATE_RECOVERY_INVALID",
        )

    def test_inert_candidate_isolation_preserves_independent_box_candidate(self):
        self._create_waiting_candidate()
        box = self._create_box_waiting_candidate()
        self._initialize_running()
        coordinator = RobotRecoveryCoordinator(self.store, ACCOUNT_ID, clock_ms=self.clock)
        result = coordinator.recover()
        self.assertEqual(result.runtime_state.recovery_status, READY)
        self.assertEqual(
            [decision.status for decision in result.decisions],
            [PAPER_CANDIDATE_QUARANTINED, "RESUME_WAITING"],
        )
        self.assertEqual(self.store.get_robot_candidate("candidate-1").status, "INVALIDATED")
        still_active = self.store.get_robot_candidate(box.candidate_id)
        self.assertEqual(still_active.status, "APPROVED")
        self.assertEqual(still_active.state_revision, box.state_revision)

    def test_candidate_cannot_be_quarantined_when_same_symbol_has_open_trade(self):
        self._create_open_candidate()
        # Distinct source snapshots are a durable identity invariant.
        self._create_waiting_candidate(snapshot={**_snapshot(), "test_source": "independent"})
        self._initialize_running()
        coordinator = RobotRecoveryCoordinator(self.store, ACCOUNT_ID, clock_ms=self.clock)
        result = coordinator.recover()
        self.assertEqual(result.runtime_state.recovery_status, "RECONCILIATION_REQUIRED")
        self.assertFalse(result.admission_ready)
        self.assertEqual(self.store.get_robot_candidate("candidate-1").status, "APPROVED")

    def test_unconfirmed_candidate_execution_intent_cannot_be_quarantined(self):
        candidate = self._create_waiting_candidate()
        state = dict(candidate.robot_state)
        state["execution"] = {"late_market_intent": {"command_id": "pending"}}
        self.store.save_robot_candidate_state(
            candidate.candidate_id, status="APPROVED", robot_state=state,
            expected_revision=candidate.state_revision, updated_at_ms=self.clock(),
        )
        self._initialize_running()
        result = RobotRecoveryCoordinator(self.store, ACCOUNT_ID, clock_ms=self.clock).recover()
        self.assertEqual(result.runtime_state.recovery_status, "RECONCILIATION_REQUIRED")
        retained = self.store.get_robot_candidate(candidate.candidate_id)
        self.assertEqual(retained.status, "APPROVED")
        self.assertNotIn("paper_quarantine", retained.robot_state)

    def test_prior_durable_trade_blocks_candidate_only_quarantine(self):
        from unittest.mock import patch

        candidate = self._create_waiting_candidate()
        self._initialize_running()
        coordinator = RobotRecoveryCoordinator(self.store, ACCOUNT_ID, clock_ms=self.clock)
        # A trade record may exist even if no currently OPEN trade or
        # active entry LIMIT remains on the symbol.
        with patch.object(self.store, "get_robot_trade", return_value=object()):
            result = coordinator.recover()
        self.assertEqual(result.runtime_state.recovery_status, "RECONCILIATION_REQUIRED")
        retained = self.store.get_robot_candidate(candidate.candidate_id)
        self.assertEqual(retained.status, "APPROVED")
        self.assertNotIn("paper_quarantine", retained.robot_state)

    def test_transient_market_data_gap_does_not_invalidate_candidate(self):
        self._create_waiting_candidate()
        self._initialize_running()
        def unavailable(symbol, snapshot):
            raise ScannerGeometryCursorError("Scanner closed 1m candle evidence is unavailable")
        coordinator = RobotRecoveryCoordinator(
            self.store, ACCOUNT_ID, latest_geometry_index_provider=unavailable, clock_ms=self.clock,
        )
        result = coordinator.recover()
        self.assertEqual(result.runtime_state.recovery_status, "RECONCILIATION_REQUIRED")
        self.assertEqual(self.store.get_robot_candidate("candidate-1").status, "APPROVED")

    def test_malformed_external_candle_time_keeps_recovery_fenced(self):
        # These failures originate from the restart geometry evidence provider,
        # not from a provably broken immutable signal.
        self._create_waiting_candidate()
        self._initialize_running()
        for index, reason in enumerate((
            "Scanner closed 1m candle time is invalid",
            "latest closed candle predates Scanner cursor anchor",
            "closed candle time is not aligned to Scanner 1m index space",
            "Scanner geometry evidence is unavailable for latest snapshot",
            "provider: latest closed candle predates Scanner cursor anchor",
        )):
            with self.subTest(reason=reason):
                if index:
                    fenced = self.store.get_robot_runtime_state(ACCOUNT_ID)
                    self.store.update_robot_runtime_state(
                        ACCOUNT_ID,
                        mode="ROBOT_RUNNING", recovery_status=READY,
                        reason=None, expected_version=fenced.version,
                        updated_at_ms=self.clock(),
                    )

                def malformed_candle(_symbol, _snapshot):
                    raise ScannerGeometryCursorError(reason)

                result = RobotRecoveryCoordinator(
                    self.store, ACCOUNT_ID,
                    latest_geometry_index_provider=malformed_candle,
                    clock_ms=self.clock,
                ).recover()
                self.assertEqual(
                    result.runtime_state.recovery_status,
                    "RECONCILIATION_REQUIRED",
                )
                self.assertFalse(result.admission_ready)
                retained = self.store.get_robot_candidate("candidate-1")
                self.assertEqual(retained.status, "APPROVED")
                self.assertNotIn("paper_quarantine", retained.robot_state)

    def test_running_open_trade_can_recover_without_geometry_read(self):
        self._create_open_candidate()
        self._initialize_running()
        coordinator = RobotRecoveryCoordinator(
            self.store, ACCOUNT_ID, clock_ms=self.clock,
        )
        result = coordinator.recover()
        self.assertEqual(result.runtime_state.recovery_status, READY)
        self.assertTrue(result.admission_ready)
        self.assertEqual(result.decisions[0].status, "RESUME_OPEN_POSITION")

    def test_running_open_trade_with_missing_take_fails_closed_before_ready(self):
        self._create_open_candidate()
        self._initialize_running()
        position_key = PositionKey(
            ACCOUNT_ID, Category.LINEAR, Symbol("TESTUSDT"), 0,
        )
        self.store.mutate_paper_protection_leg(
            client_action_id="delete-open-take",
            request_fingerprint="delete-open-take",
            operation="delete",
            position_key=position_key,
            leg="take",
            trigger=None,
            updated_at_ms=self.clock(),
        )
        coordinator = RobotRecoveryCoordinator(
            self.store, ACCOUNT_ID, clock_ms=self.clock,
        )

        result = coordinator.recover()

        self.assertEqual(
            result.runtime_state.recovery_status,
            "RECONCILIATION_REQUIRED",
        )
        self.assertFalse(result.admission_ready)
        self.assertIn("protection is incomplete", result.runtime_state.reason)

    def test_restart_while_paused_lands_back_on_paused_not_ready(self):
        running = self._initialize_running()
        self.store.update_robot_runtime_state(
            ACCOUNT_ID,
            mode="ROBOT_RUNNING",
            recovery_status=PAUSED,
            reason=None,
            expected_version=running.version,
            updated_at_ms=self.clock(),
        )
        coordinator = RobotRecoveryCoordinator(
            self.store, ACCOUNT_ID, clock_ms=self.clock,
        )
        result = coordinator.recover()
        self.assertEqual(result.runtime_state.mode, "ROBOT_RUNNING")
        self.assertEqual(result.runtime_state.recovery_status, PAUSED)
        self.assertFalse(result.admission_ready)

    def test_restart_while_reconciliation_required_stays_fenced_not_ready(self):
        """A backend restart must not reopen admission over unproven evidence.

        RECONCILIATION_REQUIRED is not PAUSED, so the was_paused branch used to
        fall through to READY and silently clear the fence while stale Robot
        trades were still open.
        """
        self._create_open_candidate()
        running = self._initialize_running()
        fenced = self.store.update_robot_runtime_state(
            ACCOUNT_ID,
            mode="ROBOT_RUNNING",
            recovery_status="RECONCILIATION_REQUIRED",
            reason="reconcile_robot cannot prove Robot ownership/protection for: trade-open",
            expected_version=running.version,
            updated_at_ms=self.clock(),
        )
        candidate_before = self.store.get_robot_candidate("candidate-open")
        coordinator = RobotRecoveryCoordinator(
            self.store, ACCOUNT_ID, clock_ms=self.clock,
        )

        result = coordinator.recover()

        self.assertEqual(result.runtime_state.mode, "ROBOT_RUNNING")
        self.assertEqual(result.runtime_state.recovery_status, "RECONCILIATION_REQUIRED")
        self.assertEqual(
            result.runtime_state.reason,
            "reconcile_robot cannot prove Robot ownership/protection for: trade-open",
        )
        self.assertFalse(result.admission_ready)
        self.assertEqual(result.decisions, ())
        # Nothing was persisted: neither the runtime row nor candidate state.
        self.assertEqual(result.runtime_state.version, fenced.version)
        durable = self.store.get_robot_runtime_state(ACCOUNT_ID)
        self.assertEqual(durable.recovery_status, "RECONCILIATION_REQUIRED")
        self.assertEqual(durable.version, fenced.version)
        candidate_after = self.store.get_robot_candidate("candidate-open")
        self.assertEqual(candidate_after.state_revision, candidate_before.state_revision)
        self.assertEqual(candidate_after.updated_at_ms, candidate_before.updated_at_ms)
        # The explicit operator path remains the only way out.
        self.assertEqual(
            coordinator.reconcile_required().runtime_state.recovery_status, RECONCILING,
        )

    def test_restart_while_paused_with_open_trade_still_reconciles_it(self):
        self._create_open_candidate()
        running = self._initialize_running()
        self.store.update_robot_runtime_state(
            ACCOUNT_ID,
            mode="ROBOT_RUNNING",
            recovery_status=PAUSED,
            reason=None,
            expected_version=running.version,
            updated_at_ms=self.clock(),
        )
        coordinator = RobotRecoveryCoordinator(
            self.store, ACCOUNT_ID, clock_ms=self.clock,
        )
        result = coordinator.recover()
        self.assertEqual(result.runtime_state.recovery_status, PAUSED)
        self.assertFalse(result.admission_ready)
        self.assertEqual(result.decisions[0].status, "RESUME_OPEN_POSITION")

    def test_unchanged_box_resume_does_not_write_candidate_revision(self):
        original = self._create_box_waiting_candidate()
        self._initialize_running()
        coordinator = RobotRecoveryCoordinator(
            self.store, ACCOUNT_ID, clock_ms=self.clock,
        )
        result = coordinator.recover()
        self.assertEqual(result.runtime_state.recovery_status, READY)
        self.assertEqual(result.decisions[0].status, "RESUME_WAITING")
        current = self.store.get_robot_candidate(original.candidate_id)
        self.assertEqual(current.state_revision, original.state_revision)
        self.assertEqual(current.updated_at_ms, original.updated_at_ms)
        self.assertEqual(current.robot_state, original.robot_state)

    def test_required_reconcile_does_not_age_inert_box_candidate(self):
        original = self._create_box_waiting_candidate()
        running = self._initialize_running()
        self.store.update_robot_runtime_state(
            ACCOUNT_ID, mode="ROBOT_RUNNING",
            recovery_status="RECONCILIATION_REQUIRED",
            reason="orphan trade proof pending",
            expected_version=running.version,
            updated_at_ms=self.clock(),
        )
        coordinator = RobotRecoveryCoordinator(
            self.store, ACCOUNT_ID, clock_ms=self.clock,
        )
        result = coordinator.reconcile_required()
        self.assertEqual(result.runtime_state.recovery_status, RECONCILING)
        self.assertFalse(result.admission_ready)
        self.assertEqual(result.decisions[0].status, "RESUME_WAITING")
        current = self.store.get_robot_candidate(original.candidate_id)
        self.assertEqual(current.status, "APPROVED")
        self.assertEqual(current.state_revision, original.state_revision)
        self.assertEqual(current.updated_at_ms, original.updated_at_ms)
        self.assertEqual(current.robot_state, original.robot_state)

    def test_reconcile_required_holds_reconciling_until_runtime_finishes(self):
        running = self._initialize_running()
        self.store.update_robot_runtime_state(
            ACCOUNT_ID, mode="ROBOT_RUNNING",
            recovery_status="RECONCILIATION_REQUIRED", reason="needs repair",
            expected_version=running.version, updated_at_ms=self.clock(),
        )
        coordinator = RobotRecoveryCoordinator(
            self.store, ACCOUNT_ID, clock_ms=self.clock,
        )
        result = coordinator.reconcile_required()
        self.assertEqual(result.runtime_state.mode, "ROBOT_RUNNING")
        self.assertEqual(result.runtime_state.recovery_status, RECONCILING)
        self.assertFalse(result.admission_ready)
        self.assertFalse(coordinator.admission_ready())

    def test_reconcile_required_rejects_every_other_durable_state_without_side_effect(self):
        coordinator = RobotRecoveryCoordinator(
            self.store, ACCOUNT_ID, clock_ms=self.clock,
        )
        running = self._initialize_running()
        with self.assertRaises(RobotRecoveryError):
            coordinator.reconcile_required()
        self.assertEqual(
            self.store.get_robot_runtime_state(ACCOUNT_ID).version, running.version,
        )

        paused = self.store.update_robot_runtime_state(
            ACCOUNT_ID, mode="ROBOT_RUNNING", recovery_status=PAUSED, reason=None,
            expected_version=running.version, updated_at_ms=self.clock(),
        )
        with self.assertRaises(RobotRecoveryError):
            coordinator.reconcile_required()
        self.assertEqual(
            self.store.get_robot_runtime_state(ACCOUNT_ID).version, paused.version,
        )

        stopped_required = self.store.update_robot_runtime_state(
            ACCOUNT_ID, mode="ROBOT_STOPPED",
            recovery_status="RECONCILIATION_REQUIRED", reason="stopped ambiguity",
            expected_version=paused.version, updated_at_ms=self.clock(),
        )
        with self.assertRaises(RobotRecoveryError):
            coordinator.reconcile_required()
        self.assertEqual(
            self.store.get_robot_runtime_state(ACCOUNT_ID).version, stopped_required.version,
        )

    def test_start_from_never_initialized_reaches_running_ready(self):
        coordinator = RobotRecoveryCoordinator(
            self.store, ACCOUNT_ID, clock_ms=self.clock,
        )
        result = coordinator.start()
        self.assertEqual(result.runtime_state.mode, "ROBOT_RUNNING")
        self.assertEqual(result.runtime_state.recovery_status, READY)
        self.assertTrue(result.admission_ready)

    def test_start_recovers_a_surviving_waiting_candidate(self):
        original = self._create_waiting_candidate()
        coordinator = RobotRecoveryCoordinator(
            self.store,
            ACCOUNT_ID,
            latest_geometry_index_provider=lambda symbol, snapshot: 105,
            clock_ms=self.clock,
        )
        result = coordinator.start()
        self.assertEqual(result.runtime_state.recovery_status, READY)
        recovered = self.store.get_robot_candidate(original.candidate_id)
        self.assertEqual(recovered.state_revision, original.state_revision + 1)


    def test_staged_targeting_reconcile_proof_cost_and_batch_subset(self):
        """Measure the missing APPROVED workload, with fixed causal time.

        Existing one-record proofs are the authority. The batch result is
        compared within a read snapshot only; it does not authorize recovery.
        Do not introduce a machine-specific elapsed-time acceptance threshold.
        """
        from copy import deepcopy
        import json
        import time
        from unittest.mock import patch

        from robot_state_machine import initialize_triangle_from_m5
        from tests.test_robot_state_machine import AscendingNativeTargetingTests

        template, _, now = AscendingNativeTargetingTests().fixture()
        self.clock.value = now
        originals = {}
        for index in range(120):
            candidate = deepcopy(template)
            symbol = f"PROBE{index:03d}USDT"
            candidate_id = f"staged-probe-{index:03d}"
            candidate.update(candidate_id=candidate_id, symbol=symbol)
            candidate["signal_snapshot"]["symbol"] = symbol
            record, created = self.store.create_robot_candidate(
                candidate_id=candidate_id,
                trading_account_id=ACCOUNT_ID,
                symbol=Symbol(symbol),
                status="APPROVED",
                signal_snapshot=candidate["signal_snapshot"],
                approved_at_ms=self.clock(),
                updated_at_ms=self.clock(),
            )
            self.assertTrue(created)
            state, _ = initialize_triangle_from_m5(candidate)
            originals[candidate_id] = self.store.save_robot_candidate_state(
                candidate_id, status="APPROVED", robot_state=state,
                expected_revision=record.state_revision, updated_at_ms=self.clock(),
            )

        running = self._initialize_running()
        self.store.update_robot_runtime_state(
            ACCOUNT_ID, mode="ROBOT_RUNNING",
            recovery_status="RECONCILIATION_REQUIRED", reason="staged workload",
            expected_version=running.version, updated_at_ms=self.clock(),
        )
        coordinator = RobotRecoveryCoordinator(
            self.store, ACCOUNT_ID, clock_ms=self.clock,
        )
        canonical = self.store.prove_approved_candidate_never_traded
        proof_ms = []

        def measured(record):
            started = time.perf_counter()
            try:
                return canonical(record)
            finally:
                proof_ms.append((time.perf_counter() - started) * 1000)

        with patch.object(self.store, "prove_approved_candidate_never_traded",
                          side_effect=measured):
            started = time.perf_counter()
            result = coordinator.reconcile_required()
            reconcile_ms = (time.perf_counter() - started) * 1000
        self.assertEqual(result.runtime_state.recovery_status, RECONCILING)
        self.assertFalse(result.admission_ready)
        self.assertEqual(len(result.decisions), len(originals))
        self.assertTrue(all(d.status == "RESUME_WAITING" for d in result.decisions))
        for candidate_id, original in originals.items():
            current = self.store.get_robot_candidate(candidate_id)
            self.assertEqual(current.state_revision, original.state_revision)
            self.assertEqual(current.robot_state, original.robot_state)
        self.assertEqual(len(proof_ms), len(originals))

        # In a common snapshot, compare the pre-existing strict batch proof
        # against every canonical staged-candidate proof. No fallback is
        # removed by this baseline test.
        with self.store.read_snapshot():
            started = time.perf_counter()
            batch = {p.candidate_id: p for p in
                     self.store.load_pristine_targeting_proofs(ACCOUNT_ID)}
            batch_ms = (time.perf_counter() - started) * 1000
            self.assertEqual(set(batch), set(originals))
            self.assertTrue(all(p.attempt_index is None for p in batch.values()))
            self.assertTrue(all(canonical(c) for c in originals.values()))

        print("STAGED_RECONCILE_PROBE " + json.dumps({
            "candidates": len(originals),
            "canonical_calls": len(proof_ms),
            "canonical_proof_ms": round(sum(proof_ms), 3),
            "coordinator_ms": round(reconcile_ms, 3),
            "batch_proof_ms": round(batch_ms, 3),
            "batch_covered": len(batch),
        }), flush=True)


if __name__ == "__main__":
    unittest.main()
