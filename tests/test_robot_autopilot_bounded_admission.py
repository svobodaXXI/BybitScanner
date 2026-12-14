"""FIX-2: bounded PAPER_AUTO reads preserve full-history admission and latch semantics."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from terminal.application import robot_autopilot as ap
from terminal.application import robot_autopilot_shadow as shadow
from terminal.application.robot_portfolio import collect_portfolio_facts
from terminal.domain.models import Symbol
from terminal.persistence.sqlite_store import SQLiteStore
from tests.test_robot_autopilot_shadow import ACCOUNT, _Db, _wedge
from tests.test_robot_autopilot_daily_gate import D0, _equity
from tests import test_robot_autopilot_concurrency as concurrency

NOW = D0 + 1_000_000
DATE = "2026-10-14"


def seed(db):
    _wedge(db.candidates, "seed", symbol="SEEDUSDT")
    original = db.observe("seed", now=D0, health=lambda: True).decision
    state = db.store.get_robot_autopilot_state(ACCOUNT)
    db.store.update_robot_autopilot_state(
        ACCOUNT, mode="PAPER_AUTO", expected_version=state.version, updated_at_ms=D0 + 500)
    # The informative latch is neither the first nor the last row of this idea.
    with db.store.autopilot_decision_transaction():
        for index in range(300):
            gate = {"business_date_msk": DATE, "latched": None}
            if index == 0:
                gate["latched"] = False
            if index == 150:
                gate["latched"] = True
            if index == 298:
                gate = {"business_date_msk": "2026-10-13", "latched": False}
            facts = json.loads(original.facts_json)
            facts.update(autopilot_mode="PAPER_AUTO", daily_loss_gate=gate,
                         padding="x" * 4096)
            db.store.append_robot_auto_decision(replace(
                original, decision_id=f"history-{index:04d}", candidate_ref="history",
                mode="PAPER_AUTO", outcome="WAIT", reason_code="DAILY_LOSS_LIMIT",
                evaluated_at_ms=D0 + index + 1, facts_json=json.dumps(facts)))
    return original


def bounded(store, ref="fresh", identity="fresh"):
    return store.load_robot_auto_decisions_for_admission(
        ACCOUNT, candidate_ref=ref, source_identity=identity,
        policy_version=ap.POLICY_VERSION, business_date_msk=DATE)


def admit(db, store=None, ref="fresh", **kwargs):
    return shadow.admit_arrived_auto_candidate(
        store or db.store, ACCOUNT, source=shadow.SOURCE_SCANNER, candidate_ref=ref,
        candidate_store_dir=db.candidates, clock_ms=lambda: NOW,
        protection_healthy=lambda: True, candidate_fresh=lambda *_: True, **kwargs)


def footprint(store):
    # Includes audit, canonical candidates, ownership, balances and all trading rows.
    tables = [r[0] for r in store._connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    return {t: sorted(tuple(r) for r in store._connection.execute('SELECT * FROM "' + t + '"'))
            for t in tables}


class BoundedAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = _Db(Path(self.tmp.name))
        self.addCleanup(lambda: self.db.store.close())
        self.original = seed(self.db)

    def test_long_history_keeps_latest_idea_shadow_allow_and_middle_latch(self):
        store = self.db.store
        full = store.load_robot_auto_decisions(ACCOUNT)
        rows = bounded(store, "history", self.original.source_identity)
        self.assertEqual(len(full), 301)
        self.assertEqual(len(rows), 3)
        self.assertEqual(store.count_robot_auto_decisions(ACCOUNT), 301)
        self.assertEqual(ap._previous_latch(rows, DATE), ap._previous_latch(full, DATE))
        self.assertIs(ap._previous_latch(rows, DATE), True)
        self.assertEqual(shadow._latest_decision(rows, "history", self.original.source_identity,
                                                "PAPER_AUTO"),
                         shadow._latest_decision(full, "history", self.original.source_identity,
                                                "PAPER_AUTO"))
        for pct, available in (("-10", True), ("-8", True), ("-7", True),
                               ("-6.99", True), (None, False)):
            for enabled in (False, True):
                equity = _equity(pct, available=available)
                self.assertEqual(ap.daily_loss_gate_facts(equity, rows, enabled=enabled),
                                 ap.daily_loss_gate_facts(equity, full, enabled=enabled))

    def test_admission_indexes_upgrade_preserves_rows_and_targets_subsets(self):
        store = self.db.store
        conn = store._connection
        # Simulate an existing database before the two read-only access paths
        # were installed; no audit rows or trading state are changed.
        for name in ("robot_auto_decisions_shadow_allow",
                     "robot_auto_decisions_daily_latch"):
            conn.execute("DROP INDEX " + name)
        before = bounded(store, "history", self.original.source_identity)
        count = store.count_robot_auto_decisions(ACCOUNT)
        SQLiteStore._ensure_auto_decision_read_indexes(conn)
        traced = []
        conn.set_trace_callback(traced.append)
        try:
            after = bounded(store, "history", self.original.source_identity)
        finally:
            conn.set_trace_callback(None)
        self.assertEqual(after, before)
        self.assertEqual(store.count_robot_auto_decisions(ACCOUNT), count)
        query = next(sql for sql in traced
                     if "json_group_array" in sql and "daily_loss_gate" in sql)
        plan = "\\n".join(str(row[3]) for row in
                         conn.execute("EXPLAIN QUERY PLAN " + query))
        self.assertIn("robot_auto_decisions_shadow_allow", plan)
        self.assertIn("robot_auto_decisions_daily_latch", plan)
        # Reopen/steady-state initialization is idempotent.
        SQLiteStore._ensure_auto_decision_read_indexes(conn)

    def test_malformed_latest_latch_is_not_silently_discarded(self):
        store = self.db.store
        _wedge(self.db.candidates, "fresh", symbol="FRESHUSDT")
        for index, value in enumerate(("yes", 0, [], {})):
            with self.subTest(value=value):
                store.append_robot_auto_decision(replace(
                    self.original, decision_id=f"malformed-{len(str(value))}-{type(value).__name__}",
                    mode="PAPER_AUTO", evaluated_at_ms=NOW + index,
                    facts_json=json.dumps({"daily_loss_gate": {
                        "business_date_msk": DATE, "latched": value}})))
                for rows in (bounded(store), store.load_robot_auto_decisions(ACCOUNT)):
                    with self.assertRaises(ValueError):
                        ap._previous_latch(rows, DATE)
                before = footprint(store)
                with self.assertRaises(ValueError):
                    admit(self.db)
                self.assertEqual(before, footprint(store))

    def test_tied_timestamp_uses_decision_id_and_ignores_null_latch(self):
        store = self.db.store
        for suffix, latch in (("a", False), ("z", True), ("zz", None)):
            store.append_robot_auto_decision(replace(
                self.original, decision_id="tie-" + suffix, mode="PAPER_AUTO",
                evaluated_at_ms=NOW, facts_json=json.dumps({"daily_loss_gate": {
                    "business_date_msk": DATE, "latched": latch}})))
        self.assertIs(ap._previous_latch(bounded(store), DATE), True)
        tomorrow = store.load_robot_auto_decisions_for_admission(
            ACCOUNT, candidate_ref="absent", source_identity="absent",
            policy_version=ap.POLICY_VERSION, business_date_msk="2026-10-15")
        self.assertIsNone(ap._previous_latch(tomorrow, "2026-10-15"))

    def test_full_and_bounded_admissions_have_identical_audit_and_side_effects(self):
        def legacy_portfolio(store, account, decisions):
            return (collect_portfolio_facts(
                store, account, auto_decisions=decisions,
                robot_candidates=store.load_robot_candidates_for_portfolio(
                    account, plan_only_status="BOX_PLAN_ONLY")), None)

        for scenario in ("allow", "wait", "reject", "ambiguous", "pending", "cap", "latch",
                         "terminal_handoff"):
            outcomes = []
            for full in (True, False):
                with self.subTest(scenario=scenario, full=full), tempfile.TemporaryDirectory() as tmp:
                    db = _Db(Path(tmp))
                    try:
                        seed(db)
                        _wedge(db.candidates, "fresh", symbol="FRESHUSDT",
                               timeframe="invalid" if scenario == "reject" else "1")
                        if scenario == "ambiguous":
                            db.store._connection.execute(
                                "INSERT INTO trading_commands VALUES ('stuck','stuck','paper',"
                                "'linear','STUCKUSDT',0,'create_market','Buy','250',NULL,'1',"
                                "'terminal_manual','manual','submitting',2,NULL,1,2)")
                        if scenario == "pending":
                            for i in range(19):
                                db.store.create_robot_candidate(
                                    candidate_id=f"physical-{i}", trading_account_id=ACCOUNT,
                                    symbol=Symbol(f"PH{i}USDT"), status="APPROVED",
                                    signal_snapshot={"id":i}, approved_at_ms=1, updated_at_ms=1)
                        if scenario == "cap":
                            # Legacy over-cap position fixture, not a new permitted fill.
                            db.store._connection.execute(
                                "INSERT INTO position_projections VALUES ('paper','linear','LEGACYUSDT',0,"
                                "'Long','4751','1','0','0','4751','synced',1,10)")
                        if scenario == "terminal_handoff":
                            db.store.create_robot_candidate(
                                candidate_id="seed", trading_account_id=ACCOUNT,
                                symbol=Symbol("SEEDUSDT"), status="APPROVED",
                                signal_snapshot={"pattern": "Triangle Compression"},
                                approved_at_ms=1, updated_at_ms=1)
                            db.store._connection.execute(
                                "UPDATE robot_candidates SET status='CLOSED' "
                                "WHERE candidate_id='seed'")
                        loader = (lambda account, **kw: db.store.load_robot_auto_decisions(account)
                                  ) if full else db.store.load_robot_auto_decisions_for_admission
                        with patch.object(db.store, "load_robot_auto_decisions_for_admission", loader), \
                             patch.object(
                                 shadow, "_arrival_portfolio_facts",
                                 side_effect=(legacy_portfolio if full
                                              else shadow._arrival_portfolio_facts)), \
                             patch.object(shadow, "paper_daily_equity_facts_in_transaction",
                                          return_value=_equity("-8" if scenario == "latch" else "0")):
                            if scenario == "wait":
                                with patch.object(shadow, "_proven_source_terminal", return_value=False):
                                    first = shadow.admit_arrived_auto_candidate(
                                        db.store, ACCOUNT, source=shadow.SOURCE_SCANNER,
                                        candidate_ref="fresh", candidate_store_dir=db.candidates,
                                        clock_ms=lambda: NOW, protection_healthy=lambda: True)
                            else:
                                first = admit(db)
                            snapshot = footprint(db.store)
                            repeated = admit(db)
                        self.assertEqual(first.decision, repeated.decision)
                        self.assertFalse(repeated.decision_created)
                        self.assertEqual(snapshot, footprint(db.store))
                        self.assertEqual(json.loads(first.decision.facts_json)["portfolio_facts"]
                                         ["audit_sequence"], 302)
                        expected = {"allow":"ALLOW", "pending":"ALLOW", "terminal_handoff":"ALLOW",
                                    "reject":"REJECT"}.get(scenario, "WAIT")
                        self.assertEqual(first.result.outcome, expected)
                        outcomes.append((first.result, first.decision, snapshot))
                    finally:
                        db.store.close()
            self.assertEqual(outcomes[0], outcomes[1], scenario)

    def test_two_connections_admit_pending_ideas_and_serialize_audit_sequence(self):
        self.path = Path(self.tmp.name) / "paper.sqlite3"
        for i in range(18):
            self.db.store.create_robot_candidate(
                candidate_id=f"physical-{i}", trading_account_id=ACCOUNT,
                symbol=Symbol(f"PH{i}USDT"), status="APPROVED",
                signal_snapshot={"id":i}, approved_at_ms=1, updated_at_ms=1)
        for ref in ("a", "b"):
            _wedge(self.db.candidates, ref, symbol=ref.upper() + "USDT")
        with patch.object(SQLiteStore, "load_robot_auto_decisions",
                          side_effect=AssertionError("full history read")):
            first, second = concurrency.AdmissionConcurrencyTests.race(
                self, lambda s: admit(self.db, s, "a"), lambda s: admit(self.db, s, "b"))
        self.assertEqual((first.result.outcome, second.result.reason_code),
                         ("ALLOW", "ELIGIBLE"))
        self.assertEqual([json.loads(r.decision.facts_json)["portfolio_facts"]["audit_sequence"]
                          for r in (first, second)], [302, 303])
        self.assertIsNotNone(self.db.store.get_robot_candidate("b"))
        for result in (first, second):
            self.assertEqual(json.loads(result.decision.facts_json)["portfolio_facts"]["open_exposure_usdt"], "0")
        self.assertEqual(self.db.store.count_robot_auto_decisions(ACCOUNT), 303)

    def test_p0_mixed_arrival_profile_201_approved_and_terminal_history(self):
        store = self.db.store
        active = []
        history = []
        for index in range(201):
            snapshot = {"pattern": "Triangle Compression", "symbol": f"ACTIVE{index}USDT"}
            raw = json.dumps(snapshot, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"), allow_nan=False)
            digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            state = json.dumps({
                "pattern": "Triangle Compression", "phase": "WAITING_BREAKOUT",
                "entry_capital_stage": {
                    "stage": "TARGETING_ONLY_V1", "snapshot_sha256": digest,
                },
            }, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
            active.append((f"active-{index}", ACCOUNT.value, f"ACTIVE{index}USDT",
                           "APPROVED", raw, digest, state, 1, index + 1, index + 1))
        for index in range(600):
            snapshot = {"pattern": "Triangle Compression", "symbol": f"OLD{index}USDT"}
            raw = json.dumps(snapshot, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"), allow_nan=False)
            digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            history.append((f"closed-{index}", ACCOUNT.value, f"OLD{index}USDT",
                            "CLOSED", raw, digest, None, 0, 1, 1))
        store._connection.executemany(
            "INSERT INTO robot_candidates VALUES (?,?,?,?,?,?,?,?,?,?)", active + history)
        _wedge(self.db.candidates, "mixed-arrival", symbol="FRESHUSDT")

        def legacy_portfolio(store, account, decisions):
            from terminal.application.robot_portfolio import collect_portfolio_facts
            portfolio = collect_portfolio_facts(
                store, account, auto_decisions=decisions,
                robot_candidates=store.load_robot_candidates_for_portfolio(
                    account, plan_only_status="BOX_PLAN_ONLY"))
            return portfolio, None

        def run(*, legacy=False):
            with store.autopilot_decision_transaction():
                candidate = shadow._resolve_candidate(
                    store, ACCOUNT, source=shadow.SOURCE_SCANNER,
                    candidate_ref="mixed-arrival", candidate_store_dir=self.db.candidates)
                decisions = bounded(store, candidate.ref, candidate.source_identity)
                traced = []
                store._connection.set_trace_callback(traced.append)
                started = time.perf_counter()
                try:
                    context = (patch.object(
                        shadow, "_arrival_portfolio_facts",
                        side_effect=legacy_portfolio) if legacy else patch.object(
                            shadow, "_arrival_portfolio_facts",
                            wraps=shadow._arrival_portfolio_facts))
                    with context:
                        facts = shadow._fresh_facts(
                            store, ACCOUNT, mode=shadow.PAPER_AUTO_MODE,
                            candidate=candidate, decisions=decisions,
                            protection_healthy=lambda: True,
                            candidate_fresh=lambda *_: True, now_ms=NOW,
                            decision_count=store.count_robot_auto_decisions(ACCOUNT),
                            daily_marks=lambda: ({}, 5000))
                finally:
                    elapsed_ms = (time.perf_counter() - started) * 1000
                    store._connection.set_trace_callback(None)
            return facts, len(traced), elapsed_ms

        run(legacy=True)
        run()
        legacy_samples = [run(legacy=True) for _ in range(3)]
        optimized_samples = [run() for _ in range(3)]
        legacy, legacy_statements, _ = legacy_samples[-1]
        optimized, optimized_statements, _ = optimized_samples[-1]
        legacy_ms = sorted(sample[2] for sample in legacy_samples)[1]
        optimized_ms = sorted(sample[2] for sample in optimized_samples)[1]
        self.assertEqual(optimized, legacy)
        self.assertEqual(shadow.evaluate_auto_admission(optimized),
                         shadow.evaluate_auto_admission(legacy))
        self.assertEqual(shadow.evaluate_auto_admission(optimized).outcome, "ALLOW")
        self.assertLess(optimized_statements * 4, legacy_statements)
        print("P0 mixed arrival: 201 APPROVED + 600 terminal; "
              f"SQL {legacy_statements} -> {optimized_statements}; warm median "
              f"{legacy_ms:.2f} ms -> {optimized_ms:.2f} ms")


if __name__ == "__main__":
    unittest.main()
