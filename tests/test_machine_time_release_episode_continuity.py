import json
import pytest
from research.local_replay_viewer.paper_episode_local_store import (
    release_archive_root, recover_release_episode, store_episode, LocalEpisodeConflict,
)

def test_release_episode_continuity(tmp_path):
    root = tmp_path / "MachineTime"
    def release(sha):
        app = root / "releases" / sha / "MachineTime"
        app.mkdir(parents=True)
        (app / "desktop-build-sha.txt").write_text(sha, encoding="ascii")
        return app
    old, new = release("a"*40), release("b"*40)
    episode = "te_" + "c"*24
    doc = dict(ok=True, trade_episode_id=episode,
               schema="BYBITSCANNER_CLOSED_EPISODE_FACTS_V1",
               namespace="PAPER_READ_ONLY", account_id="paper",
               source="PAPER_EXECUTIONS_ATTRIBUTED",
               replay_evidence="EXECUTION_FACTS_ONLY_NO_DECISIONS_OR_CANDLES",
               owner="ROBOT", execution_allocations=[{"qty":"1"}])
    raw = json.dumps(doc).encode()
    store_episode(old / "paper-episode-facts", raw)
    assert release_archive_root(old) == release_archive_root(new)
    assert recover_release_episode(new, episode) == raw
    assert (old / "paper-episode-facts" / (episode+".json")).read_bytes() == raw
    doc["execution_allocations"] = [{"qty":"2"}]
    store_episode(new / "paper-episode-facts", json.dumps(doc).encode())
    with pytest.raises(LocalEpisodeConflict):
        recover_release_episode(new, episode)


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


def test_trusted_box_enrichment_preserves_original_across_releases(tmp_path):
    from copy import deepcopy
    root = tmp_path / "MachineTime"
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
    assert recover_release_episode(new_app, eid) == raw
    with pytest.raises(LocalEpisodeConflict):
        store_episode(archive, enriched)  # explicit local file import is not trusted relay
    assert store_episode(archive, enriched, trusted_box_enrichment=True) == eid
    assert (archive / (eid+".json")).read_bytes() == raw
    assert (archive / (eid+".box-plan.json")).read_bytes() == enriched
    assert recover_release_episode(next_app, eid) == enriched
    later = deepcopy(new)
    later["source_revision"] = later["box_plan_geometry"]["source_revision"] = 9
    assert store_episode(archive, json.dumps(later).encode(), trusted_box_enrichment=True) == eid
    assert recover_release_episode(next_app, eid) == enriched
    later["box_plan_geometry"]["fibonacci"]["f1618"] = "91"
    with pytest.raises(LocalEpisodeConflict):
        store_episode(archive, json.dumps(later).encode(), trusted_box_enrichment=True)
    assert recover_release_episode(next_app, eid) == enriched
    assert (old_app / "paper-episode-facts" / (eid+".json")).read_bytes() == raw


@pytest.mark.parametrize("change", [
    "execution", "pnl", "fee", "foreign", "revision", "future", "hash", "d2",
])
def test_box_enrichment_fails_closed_without_changing_original(tmp_path, change):
    old, new = _box_documents()
    eid = old["trade_episode_id"]
    raw = json.dumps(old).encode()
    store_episode(tmp_path, raw)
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
    with pytest.raises(LocalEpisodeConflict):
        store_episode(tmp_path, json.dumps(new).encode(), trusted_box_enrichment=True)
    assert (tmp_path / (eid+".json")).read_bytes() == raw
    assert not (tmp_path / (eid+".box-plan.json")).exists()
