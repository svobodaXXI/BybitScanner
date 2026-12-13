"""Run append-only Box evidence regressions in the existing historical CI."""
import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from research.local_replay_viewer.paper_episode_local_store import (
    release_archive_root, recover_release_episode, store_episode, LocalEpisodeConflict,
)

def _box_documents():
    episode = "te_" + "c"*24
    old = dict(ok=True, trade_episode_id=episode,
               schema="BYBITSCANNER_CLOSED_EPISODE_FACTS_V1",
               namespace="PAPER_READ_ONLY", account_id="paper",
               source="PAPER_EXECUTIONS_ATTRIBUTED",
               replay_evidence="EXECUTION_FACTS_ONLY_NO_DECISIONS_OR_CANDLES",
               owner="ROBOT", cohort="ROBOT", source_revision=5,
               symbol="BTCUSDT", side="LONG", opened_at_ms=1000, closed_at_ms=2000,
               pnl_usdt="1.8", known_execution_fees_usdt="0.2",
               realized_price_pnl_usdt="2",
               setup_context={"status": "NO_EXACT_EPISODE_LINK", "geometry_status": "NOT_EXPORTED"},
               execution_allocations=[{"execution_id": "entry", "allocated_quantity": "1"},
                                      {"execution_id": "exit", "allocated_quantity": "1"}])
    new = dict(old, source_revision=6, box_plan_geometry=dict(
        schema="BYBITSCANNER_FROZEN_BOX_PLAN_GEOMETRY_V1",
        source="VERIFIED_DURABLE_BOX_PLAN_NOT_ORIGINAL_ARCHIVE",
        trade_episode_id=episode, source_revision=6, symbol="BTCUSDT", side="LONG",
        source_candidate_id="box-plan-"+"a"*64, robot_candidate_id="box-robot-"+"a"*64,
        source_snapshot_sha256="b"*64, timeframe="5",
        a_time_ms=100, b_time_ms=200, decision_time_ms=300,
        anchors={"a_price":"112", "b_price":"100"},
        fibonacci={"f1":"100", "f1618":"92", "f2618":"79"},
        limit_prices=["94", "93.2", "92.4", "91.6"],
    ))
    return old, new



class BoxPlanEnrichmentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)

    def test_trusted_box_enrichment_preserves_original_across_releases(self):
        root = self.path / "MachineTime"
        def release(sha):
            app = root / "releases" / sha / "MachineTime"
            app.mkdir(parents=True)
            (app / "desktop-build-sha.txt").write_text(sha, encoding="ascii")
            return app
        old_app, new_app, next_app = [release(c*40) for c in "abc"]
        old, new = _box_documents()
        eid = old["trade_episode_id"]
        raw, enriched = json.dumps(old).encode(), json.dumps(new).encode()
        archive = release_archive_root(new_app)
        store_episode(old_app / "paper-episode-facts", raw)
        self.assertEqual(recover_release_episode(new_app, eid), raw)
        with self.assertRaises(LocalEpisodeConflict):
            store_episode(archive, enriched)
        self.assertEqual(store_episode(archive, enriched, trusted_box_enrichment=True), eid)
        self.assertEqual((archive / (eid+".json")).read_bytes(), raw)
        self.assertEqual((archive / (eid+".box-plan.json")).read_bytes(), enriched)
        self.assertEqual(recover_release_episode(next_app, eid), enriched)
        later = deepcopy(new)
        later["source_revision"] = later["box_plan_geometry"]["source_revision"] = 9
        self.assertEqual(store_episode(archive, json.dumps(later).encode(), trusted_box_enrichment=True), eid)
        self.assertEqual(recover_release_episode(next_app, eid), enriched)
        later["box_plan_geometry"]["fibonacci"]["f1618"] = "91"
        with self.assertRaises(LocalEpisodeConflict):
            store_episode(archive, json.dumps(later).encode(), trusted_box_enrichment=True)
        self.assertEqual(recover_release_episode(next_app, eid), enriched)
        self.assertEqual((old_app / "paper-episode-facts" / (eid+".json")).read_bytes(), raw)

    def test_box_enrichment_fails_closed_without_changing_original(self):
        for change in ("execution", "pnl", "fee", "foreign", "revision", "future", "hash", "d2"):
            with self.subTest(change=change):
                directory = self.path / change
                old, new = _box_documents()
                eid = old["trade_episode_id"]
                raw = json.dumps(old).encode()
                store_episode(directory, raw)
                if change == "execution":
                    new["execution_allocations"] = [{"execution_id": "other"}]
                elif change == "pnl":
                    new["pnl_usdt"] = "2"
                elif change == "fee":
                    new["known_execution_fees_usdt"] = "0.3"
                elif change == "foreign":
                    new["box_plan_geometry"]["robot_candidate_id"] = "foreign"
                elif change == "revision":
                    new["source_revision"] = new["box_plan_geometry"]["source_revision"] = 4
                elif change == "future":
                    new["box_plan_geometry"]["decision_time_ms"] = 1001
                elif change == "hash":
                    new["box_plan_geometry"]["source_snapshot_sha256"] = "invalid"
                elif change == "d2":
                    new["setup_context"] = {"status": "CONFLICTING_D2_LINK", "geometry_status":"NOT_EXPORTED"}
                with self.assertRaises(LocalEpisodeConflict):
                    store_episode(directory, json.dumps(new).encode(), trusted_box_enrichment=True)
                self.assertEqual((directory / (eid+".json")).read_bytes(), raw)
                self.assertFalse((directory / (eid+".box-plan.json")).exists())

    def test_box_original_enrichment_is_append_only_and_rejects_conflicts(self):
        from signal_geometry_snapshot import validate_snapshot
        old, new = _box_documents()
        directory = self.path / "paper-episode-facts"
        eid = old["trade_episode_id"]
        raw, plan_bytes = json.dumps(old).encode(), json.dumps(new).encode()
        store_episode(directory, raw)
        store_episode(directory, plan_bytes, trusted_box_enrichment=True)
        enriched = deepcopy(new)
        enriched["source_revision"] = enriched["box_plan_geometry"]["source_revision"] = 7
        sid = "source-original:" + "c" * 24
        snapshot = {"schema_version": 1, "signal_id": sid, "symbol": "BTCUSDT",
                    "timeframe": "5", "bars": [
                        {"open_time_ms": stamp, "open": 100, "high": 112, "low": 98, "close": 101}
                        for stamp in (100, 200, 300)
                    ], "boundaries": [{"boundary_id": "box_fibonacci", "kind": "fibonacci",
                        "anchors": [{"bar_open_time_ms": 100, "price": 112},
                                    {"bar_open_time_ms": 200, "price": 100}]}]}
        _, digest = validate_snapshot(snapshot, candidate_id=sid, symbol="BTCUSDT", timeframe="5")
        original = {"schema": "BYBITSCANNER_ARCHIVED_SIGNAL_GEOMETRY_V1",
                    "source": "ORIGINAL_TELEGRAM_SIGNAL_ARCHIVE",
                    "linkage_basis": "EXACT_BOX_PLAN_HANDLE_ORIGINAL_ARCHIVE",
                    "integrity": "LOCAL_ARCHIVE_HASH_ONLY_NOT_CRYPTOGRAPHIC_PROOF",
                    "signal_id": sid, "sent_at_ms": 400, "sha256": digest, "snapshot": snapshot}
        enriched["box_plan_geometry"]["original_geometry"] = original
        bad = deepcopy(enriched)
        bad["box_plan_geometry"]["original_geometry"]["sha256"] = "d" * 64
        with self.assertRaises(LocalEpisodeConflict):
            store_episode(directory, json.dumps(bad).encode(), trusted_box_enrichment=True)
        exact = json.dumps(enriched).encode()
        store_episode(directory, exact, trusted_box_enrichment=True)
        self.assertEqual((directory / (eid+".json")).read_bytes(), raw)
        self.assertEqual((directory / (eid+".box-plan.json")).read_bytes(), plan_bytes)
        self.assertEqual((directory / (eid+".box-original.json")).read_bytes(), exact)
        self.assertEqual(recover_release_episode(self.path, eid), exact)
        conflict = deepcopy(enriched)
        conflict["box_plan_geometry"]["original_geometry"]["sent_at_ms"] = 401
        with self.assertRaises(LocalEpisodeConflict):
            store_episode(directory, json.dumps(conflict).encode(), trusted_box_enrichment=True)
        self.assertEqual(recover_release_episode(self.path, eid), exact)

    def test_conflicting_predecessor_remains_blocked(self):
        root = self.path / "MachineTime"
        old, new = _box_documents()
        eid = old["trade_episode_id"]
        for c in "ab":
            app = root / "releases" / (c*40) / "MachineTime"
            app.mkdir(parents=True)
            (app / "desktop-build-sha.txt").write_text(c*40, encoding="ascii")
            doc = deepcopy(old)
            if c == "b":
                doc["execution_allocations"][0]["allocated_quantity"] = "2"
            store_episode(app / "paper-episode-facts", json.dumps(doc).encode())
        with self.assertRaises(LocalEpisodeConflict):
            recover_release_episode(app, eid)


class MirrorOriginalEnrichmentTests(unittest.TestCase):
    def test_authenticated_mirror_enrichment_preserves_facts_and_rejects_replacement(self):
        from signal_geometry_snapshot import validate_snapshot
        old, _ = _box_documents()
        old["opened_at_ms"], old["closed_at_ms"] = 1_000_000, 2_000_000
        episode = old["trade_episode_id"]
        level = "lvl-" + "a" * 24
        archive_id = "mirror-origin:" + "b" * 24
        snapshot = {
            "schema_version": 1, "signal_id": archive_id, "symbol": old["symbol"], "timeframe": "5",
            "bars": [{"open_time_ms": t, "open": 100, "high": 102, "low": 98, "close": 101}
                     for t in (0, 300_000)],
            "boundaries": [{"boundary_id": level, "kind": "horizontal-ray",
                            "anchors": [{"bar_open_time_ms": 0, "price": 99}]}],
            "mirror_origin": {"level_id": level, "source": "swing_zone",
                              "pattern": None, "retest_confirmed": False},
        }
        _, digest = validate_snapshot(snapshot, candidate_id=archive_id,
                                      symbol=old["symbol"], timeframe="5")
        original = {
            "verified_signal": {
                "status": "PROVEN", "pattern": "MIRROR", "candidate_id": "entry-42",
                "source_timeframe": "1m", "trade_episode_id": episode, "source_revision": 6,
                "provenance": "DURABLE_ROBOT_TRADE_METADATA_NOT_ORIGINAL_GEOMETRY",
                "evidence_scope": "EXACT_ROBOT_CANDIDATE_ENTRY_ORDER_EXECUTION_EPISODE",
            },
            "signal_time_ms": 600_000,
            "mirror_lineage": {"level_id": level, "level_timeframe": "5", "entry_timeframe": "1",
                               "confirmation_open_ms": 660_000, "confirmation_close_ms": 720_000,
                               "candidate_snapshot_sha256": "c" * 64},
            "geometry": {"schema": "BYBITSCANNER_ARCHIVED_SIGNAL_GEOMETRY_V1",
                         "source": "ORIGINAL_TELEGRAM_SIGNAL_ARCHIVE",
                         "linkage_basis": "EXACT_MIRROR_FROZEN_ENTRY_BREAKOUT_ARCHIVE",
                         "integrity": "LOCAL_ARCHIVE_HASH_ONLY_NOT_CRYPTOGRAPHIC_PROOF",
                         "signal_id": archive_id, "sent_at_ms": 601_000,
                         "sha256": digest, "snapshot": snapshot},
        }
        new = dict(old, source_revision=6, mirror_original_geometry=original)
        raw, enriched = json.dumps(old).encode(), json.dumps(new).encode()
        with tempfile.TemporaryDirectory() as tmp:
            here = Path(tmp)
            directory = release_archive_root(here)
            store_episode(directory, raw)
            with self.assertRaises(LocalEpisodeConflict):
                store_episode(directory, enriched)
            for change in ("hash", "allocation", "episode", "revision", "future"):
                bad = deepcopy(new)
                if change == "hash":
                    bad["mirror_original_geometry"]["geometry"]["sha256"] = "0" * 64
                elif change == "allocation":
                    bad["execution_allocations"][0]["allocated_quantity"] = "2"
                elif change == "episode":
                    bad["mirror_original_geometry"]["verified_signal"]["trade_episode_id"] = "other"
                elif change == "revision":
                    bad["source_revision"] = 4
                else:
                    bad["mirror_original_geometry"]["mirror_lineage"]["confirmation_close_ms"] = 2_000_000
                with self.assertRaises(LocalEpisodeConflict):
                    store_episode(directory, json.dumps(bad).encode(), trusted_mirror_enrichment=True)
            self.assertEqual(store_episode(directory, enriched, trusted_mirror_enrichment=True), episode)
            self.assertEqual((directory / (episode + ".json")).read_bytes(), raw)
            self.assertEqual(recover_release_episode(here, episode), enriched)
            later = deepcopy(new)
            later["source_revision"] = later["mirror_original_geometry"]["verified_signal"]["source_revision"] = 7
            store_episode(directory, json.dumps(later).encode(), trusted_mirror_enrichment=True)
            later["mirror_original_geometry"]["geometry"]["sent_at_ms"] += 1
            with self.assertRaises(LocalEpisodeConflict):
                store_episode(directory, json.dumps(later).encode(), trusted_mirror_enrichment=True)
            self.assertEqual(recover_release_episode(here, episode), enriched)


class RobotExitActionEnrichmentTests(unittest.TestCase):
    def test_only_authenticated_identical_facts_gain_immutable_exit_labels(self):
        old, _ = _box_documents()
        old["execution_allocations"] = [
            {"execution_id": "entry", "order_id": "entry-order",
             "controller": "ROBOT", "allocation_role": "OPEN", "allocated_quantity": "2"},
            {"execution_id": "partial", "order_id": "partial-order",
             "controller": "ROBOT", "allocation_role": "REDUCE", "allocated_quantity": "1",
             "occurred_at_ms": 1500},
            {"execution_id": "exit", "order_id": "exit-order",
             "controller": "ROBOT", "allocation_role": "CLOSE", "allocated_quantity": "1"},
        ]
        new = dict(old, source_revision=6, robot_exit_actions=[
            {"execution_id": "partial", "order_id": "partial-order", "action": "WEDGE_PARTIAL"},
            {"execution_id": "exit", "order_id": "exit-order", "action": "CATAPULT_REMAINDER"},
        ])
        eid = old["trade_episode_id"]
        raw, enriched = json.dumps(old).encode(), json.dumps(new).encode()
        with tempfile.TemporaryDirectory() as tmp:
            here = Path(tmp)
            archive = release_archive_root(here)
            store_episode(archive, raw)
            with self.assertRaises(LocalEpisodeConflict):
                store_episode(archive, enriched)
            for change in ("pnl", "ownership", "foreign", "role", "duplicate"):
                bad = deepcopy(new)
                if change == "pnl":
                    bad["pnl_usdt"] = "9"
                elif change == "ownership":
                    bad["execution_allocations"][1]["controller"] = "MANUAL"
                elif change == "foreign":
                    bad["robot_exit_actions"][0]["order_id"] = "other"
                elif change == "role":
                    bad["robot_exit_actions"][0]["action"] = "CATAPULT_FULL"
                else:
                    bad["robot_exit_actions"].append(bad["robot_exit_actions"][0])
                with self.assertRaises(LocalEpisodeConflict):
                    store_episode(archive, json.dumps(bad).encode(),
                                  trusted_exit_action_enrichment=True)
            self.assertEqual(store_episode(archive, enriched,
                                           trusted_exit_action_enrichment=True), eid)
            self.assertEqual((archive / (eid + ".json")).read_bytes(), raw)
            self.assertEqual(recover_release_episode(here, eid), enriched)
            changed = deepcopy(new)
            changed["robot_exit_actions"][1]["action"] = "CATAPULT_FULL"
            with self.assertRaises(LocalEpisodeConflict):
                store_episode(archive, json.dumps(changed).encode(),
                              trusted_exit_action_enrichment=True)
            self.assertEqual(recover_release_episode(here, eid), enriched)
            stop = dict(new, source_revision=7, robot_breakeven_stop={
                "action_id": "robot-be-stop-" + "a" * 32,
                "partial_execution_id": "partial", "occurred_at_ms": 1600,
                "previous_stop": "98", "stop_price": "100",
            })
            for patch in ({"occurred_at_ms": 1499}, {"occurred_at_ms": 2001},
                          {"partial_execution_id": "exit"}, {"stop_price": "97"}):
                bad = deepcopy(stop)
                bad["robot_breakeven_stop"].update(patch)
                with self.assertRaises(LocalEpisodeConflict):
                    store_episode(archive, json.dumps(bad).encode(),
                                  trusted_exit_action_enrichment=True)
            stop_raw = json.dumps(stop).encode()
            with self.assertRaises(LocalEpisodeConflict):
                store_episode(archive, stop_raw)
            store_episode(archive, stop_raw, trusted_exit_action_enrichment=True)
            self.assertEqual((archive / (eid + ".json")).read_bytes(), raw)
            self.assertEqual((archive / (eid + ".exit-actions.json")).read_bytes(), enriched)
            self.assertEqual(recover_release_episode(here, eid), stop_raw)
            changed = deepcopy(stop)
            changed["robot_breakeven_stop"]["stop_price"] = "101"
            with self.assertRaises(LocalEpisodeConflict):
                store_episode(archive, json.dumps(changed).encode(),
                              trusted_exit_action_enrichment=True)
            self.assertEqual(recover_release_episode(here, eid), stop_raw)

    def test_partial_reason_enrichment_preserves_stop_in_either_order(self):
        old, _ = _box_documents()
        old["execution_allocations"] = [
            {"execution_id": "entry", "order_id": "entry-order",
             "controller": "ROBOT", "allocation_role": "OPEN"},
            {"execution_id": "partial", "order_id": "partial-order",
             "controller": "ROBOT", "allocation_role": "REDUCE", "occurred_at_ms": 1500},
            {"execution_id": "exit", "order_id": "exit-order",
             "controller": "ROBOT", "allocation_role": "CLOSE"},
        ]
        new = dict(old, source_revision=6, robot_exit_actions=[
            {"execution_id": "partial", "order_id": "partial-order", "action": "WEDGE_PARTIAL"},
        ])
        stop = {"kind": "NO_CHANGE", "partial_execution_id": "partial",
                "occurred_at_ms": 1600, "stop_price": "100"}
        reason = [dict(new["robot_exit_actions"][0], partial_reason="IMPULSE_FADE")]
        for reason_first in (True, False):
            with self.subTest(reason_first=reason_first), tempfile.TemporaryDirectory() as tmp:
                here = Path(tmp)
                archive = release_archive_root(here)
                eid = old["trade_episode_id"]
                raw = json.dumps(old).encode()
                store_episode(archive, raw)
                store_episode(archive, json.dumps(new).encode(), trusted_exit_action_enrichment=True)
                first = (dict(new, source_revision=7, robot_exit_actions=reason)
                         if reason_first else
                         dict(new, source_revision=7, robot_breakeven_stop_unchanged=stop))
                final = dict(new, source_revision=8, robot_exit_actions=reason,
                             robot_breakeven_stop_unchanged=stop)
                store_episode(archive, json.dumps(first).encode(), trusted_exit_action_enrichment=True)
                final_raw = json.dumps(final).encode()
                store_episode(archive, final_raw, trusted_exit_action_enrichment=True)
                self.assertEqual(recover_release_episode(here, eid), final_raw)
                self.assertEqual((archive / (eid + ".json")).read_bytes(), raw)
                changed = deepcopy(final)
                changed["robot_exit_actions"][0]["partial_reason"] = "PLUS_TWO_R"
                with self.assertRaises(LocalEpisodeConflict):
                    store_episode(archive, json.dumps(changed).encode(), trusted_exit_action_enrichment=True)

    def test_sufficient_stop_enrichment_is_distinct_and_append_only(self):
        old, _ = _box_documents()
        old["execution_allocations"] = [
            {"execution_id": "entry", "order_id": "entry-order",
             "controller": "ROBOT", "allocation_role": "OPEN"},
            {"execution_id": "partial", "order_id": "partial-order",
             "controller": "ROBOT", "allocation_role": "REDUCE", "occurred_at_ms": 1500},
            {"execution_id": "exit", "order_id": "exit-order",
             "controller": "ROBOT", "allocation_role": "CLOSE"},
        ]
        new = dict(old, source_revision=6, robot_exit_actions=[
            {"execution_id": "partial", "order_id": "partial-order", "action": "WEDGE_PARTIAL"},
        ])
        unchanged = dict(new, source_revision=7, robot_breakeven_stop_unchanged={
            "kind": "NO_CHANGE", "partial_execution_id": "partial",
            "occurred_at_ms": 1600, "stop_price": "100",
        })
        eid = old["trade_episode_id"]
        with tempfile.TemporaryDirectory() as tmp:
            here = Path(tmp)
            archive = release_archive_root(here)
            raw = json.dumps(old).encode()
            store_episode(archive, raw)
            store_episode(archive, json.dumps(new).encode(), trusted_exit_action_enrichment=True)
            for patch in ({"occurred_at_ms": 1499}, {"partial_execution_id": "exit"},
                          {"stop_price": "0"}, {"action_id": "fake"}):
                bad = deepcopy(unchanged)
                bad["robot_breakeven_stop_unchanged"].update(patch)
                with self.assertRaises(LocalEpisodeConflict):
                    store_episode(archive, json.dumps(bad).encode(), trusted_exit_action_enrichment=True)
            enriched = json.dumps(unchanged).encode()
            with self.assertRaises(LocalEpisodeConflict):
                store_episode(archive, enriched)
            store_episode(archive, enriched, trusted_exit_action_enrichment=True)
            self.assertEqual((archive / (eid + ".json")).read_bytes(), raw)
            self.assertEqual(recover_release_episode(here, eid), enriched)
            changed = deepcopy(unchanged)
            changed["robot_breakeven_stop_unchanged"]["stop_price"] = "101"
            with self.assertRaises(LocalEpisodeConflict):
                store_episode(archive, json.dumps(changed).encode(), trusted_exit_action_enrichment=True)
