"""Exact-ID host pattern enrichment; no VPS, runtime, or database writes."""
from dataclasses import replace
import json
import pytest

from terminal.diary.test_campaign_lineage import fixture
from terminal.diary.ticker_finrez import project_paper_ticker_pnl
from terminal.diary.robot_pattern_lineage import attach_verified_robot_pattern_signals


def _case(pattern="IKIGAI_BOX", *, box=True):
    f = fixture()
    snapshot = f["snapshot"]
    selected = snapshot.episodes[1]
    candidate = {
        "trading_account_id": "paper", "candidate_id": "candidate-2",
        "symbol": "BTCUSDT",
        "robot_state_json": '{"execution":{"limit_order_id":"entry-2"}}',
    }
    trade = {
        **f["trades"][1], "pattern": pattern,
    }
    evidence = {
        "candidates": (candidate,),
        "trades": (trade,),
        "robot_entries": ({
            "trading_account_id": "paper", "order_id": "entry-2",
            "origin": "ROBOT",
        },),
        "obligations": (),
        "box_entries": ({
            "trading_account_id": "paper", "candidate_id": "candidate-2",
            "order_id": "entry-2", "role": "ENTRY",
        },) if box else (),
    }
    snapshot = replace(snapshot, wedge_evidence=evidence)
    report = project_paper_ticker_pnl(
        snapshot, account_id="paper", owner="ROBOT", period="ALL", now_ms=2000,
    )
    return snapshot, report, selected.trade_episode_id.value


@pytest.mark.parametrize("pattern", (
    "IKIGAI_BOX", "L-shape", "Triangle Compression", "Double Top",
    "Double Bottom", "MIRROR", "Other future verified pattern",
))
def test_labels_all_persisted_host_patterns_with_exact_entry_proof(pattern):
    snapshot, report, selected_id = _case(pattern, box=pattern == "IKIGAI_BOX")
    enriched = attach_verified_robot_pattern_signals(snapshot, report)
    proof = next(x for x in enriched["closed_episodes"]
                 if x["trade_episode_id"] == selected_id)["verified_signal"]
    assert proof["status"] == "PROVEN"
    assert proof["pattern"] == pattern
    assert proof["candidate_id"] == "candidate-2"
    assert proof["evidence_scope"] == "EXACT_ROBOT_CANDIDATE_ENTRY_ORDER_EXECUTION_EPISODE"
    assert enriched["tickers"] == report["tickers"]
    assert [x.get("verified_signal") for x in enriched["closed_episodes"] if x["trade_episode_id"] != selected_id] == [None]


@pytest.mark.parametrize(("mirror", "label", "role", "boundary_type"), (
    ({"decision": "ATTACHED", "mirror_level_source": "swing_zone",
      "retest_confirmed": True}, "Горизонтальный зеркальный уровень", "Смена роли подтверждена", "Горизонтальная граница"),
    ({"decision": "ATTACHED", "mirror_level_source": "pattern_boundary",
      "mirror_pattern": "Rising Wedge", "boundary": {"slope_per_ms": 0.001}},
     "Граница паттерна · Rising Wedge", None, "Наклонная граница"),
    ({"decision": "ATTACHED", "mirror_level_source": "pattern_boundary",
      "mirror_pattern": "L-shape", "boundary": {"slope_per_ms": 0}},
     "Граница паттерна · L-shape", None, "Горизонтальная граница"),
    ({"decision": "ATTACHED", "mirror_level_source": "pattern_boundary",
      "mirror_pattern": "Rising Wedge"}, "Граница паттерна · Rising Wedge", None, "Тип не подтверждён"),
    ({"decision": "ATTACHED", "mirror_level_source": "swing_zone",
      "boundary": {"slope_per_ms": 1}}, "Горизонтальный зеркальный уровень", "Смена роли не подтверждена", "Тип не подтверждён"),
    ({"decision": "ATTACHED", "mirror_level_source": "pattern_boundary",
      "mirror_pattern": "Rising Wedge", "boundary": {"slope_per_ms": True}},
     "Граница паттерна · Rising Wedge", None, "Тип не подтверждён"),
    ({"decision": "NOT_ATTACHED", "mirror_level_source": "swing_zone"},
     "Источник не подтверждён", None, "Тип не подтверждён"),
    (None, "Источник не подтверждён", None, "Тип не подтверждён"),
))
def test_mirror_origin_reuses_exact_candidate_without_changing_economics(mirror, label, role, boundary_type):
    snapshot, report, eid = _case("MIRROR", box=False)
    candidate = dict(snapshot.wedge_evidence["candidates"][0])
    candidate["robot_state_json"] = json.dumps({
        "execution": {"limit_order_id": "entry-2", "mirror": mirror},
    })
    snapshot = replace(snapshot, wedge_evidence=dict(snapshot.wedge_evidence, candidates=(candidate,)))
    result = attach_verified_robot_pattern_signals(snapshot, report)
    row = next(x for x in result["closed_episodes"] if x["trade_episode_id"] == eid)
    proof = row["verified_signal"]
    assert proof["pattern"] == "MIRROR"
    assert proof["mirror_origin_label"] == label
    assert proof["mirror_role_label"] == role
    assert proof["mirror_boundary_type_label"] == boundary_type
    assert result["tickers"] == report["tickers"]
    assert [{k: v for k, v in x.items() if k != "verified_signal"}
            for x in result["closed_episodes"]] == report["closed_episodes"]


def test_box_market_entry_ownership_does_not_require_limit_registry():
    snapshot, report, selected_id = _case()
    evidence = dict(snapshot.wedge_evidence, robot_entries=())
    snapshot = replace(snapshot, wedge_evidence=evidence)
    result = attach_verified_robot_pattern_signals(snapshot, report)
    assert next(x for x in result["closed_episodes"]
                if x["trade_episode_id"] == selected_id)["verified_signal"]["pattern"] == "IKIGAI_BOX"


@pytest.mark.parametrize("change", (
    {"robot_entries": ()},
    {"candidates": ()},
    {"trades": ()},
    {"box_entries": ()},
))
def test_missing_exact_identity_keeps_unknown(change):
    pattern = "IKIGAI_BOX" if "box_entries" in change else "L-shape"
    snapshot, report, eid = _case(pattern, box=pattern == "IKIGAI_BOX")
    if pattern != "IKIGAI_BOX":
        snapshot = replace(snapshot, wedge_evidence={
            **snapshot.wedge_evidence, "box_entries": (),
        })
    snapshot = replace(snapshot, wedge_evidence={**snapshot.wedge_evidence, **change})
    selected = next(x for x in attach_verified_robot_pattern_signals(snapshot, report)["closed_episodes"]
                    if x["trade_episode_id"] == eid)
    assert "verified_signal" not in selected


def test_conflicting_candidate_or_ambiguous_order_does_not_label():
    snapshot, report, eid = _case("L-shape", box=False)
    original = snapshot.wedge_evidence["candidates"][0]
    forged = dict(original, candidate_id="another-candidate")
    evidence = {
        **snapshot.wedge_evidence,
        "candidates": (original, forged),
        "box_entries": (),
    }
    snapshot = replace(snapshot, wedge_evidence=evidence)
    row = next(x for x in attach_verified_robot_pattern_signals(snapshot, report)["closed_episodes"]
               if x["trade_episode_id"] == eid)
    assert "verified_signal" not in row


def test_stale_revision_mismatched_financials_and_manual_scope_fail_closed():
    snapshot, report, eid = _case("Double Bottom", box=False)
    for altered in (
        {**report, "source_revision": 4},
        {**report, "owner": "MANUAL"},
        {**report, "closed_episodes": [
            {**row, "pnl_usdt": "300"} if row["trade_episode_id"] == eid else row
            for row in report["closed_episodes"]
        ]},
        {**report, "closed_episodes": [
            {**row, "cohort": "JOINT_MANAGEMENT"} if row["trade_episode_id"] == eid else row
            for row in report["closed_episodes"]
        ]},
    ):
        enriched = attach_verified_robot_pattern_signals(snapshot, altered)
        row = next(x for x in enriched["closed_episodes"] if x["trade_episode_id"] == eid)
        assert "verified_signal" not in row


def test_d2_conflicting_pattern_cannot_be_overwritten():
    snapshot, report, eid = _case("L-shape", box=False)
    report = {
        **report,
        "closed_episodes": [
            {**row, "setup_context": {
                "status": "EXACT_D2_LINK", "setup": {"pattern": "Double Top"},
            }} if row["trade_episode_id"] == eid else row
            for row in report["closed_episodes"]
        ],
    }
    enriched = attach_verified_robot_pattern_signals(snapshot, report)
    assert "verified_signal" not in next(
        x for x in enriched["closed_episodes"] if x["trade_episode_id"] == eid
    )


def test_wedge_uses_its_independent_stricter_lineage():
    snapshot, report, eid = _case("Falling Wedge", box=False)
    enriched = attach_verified_robot_pattern_signals(snapshot, report)
    assert "verified_signal" not in next(
        x for x in enriched["closed_episodes"] if x["trade_episode_id"] == eid
    )

def test_box_plan_owned_orders_resolve_only_verified_robot_handoff():
    snapshot, report, eid = _case()
    evidence = snapshot.wedge_evidence
    source_id, robot_id = "box-plan-example", "box-robot-example"
    source = dict(evidence["candidates"][0], candidate_id=source_id, robot_state_json=None)
    robot = dict(evidence["candidates"][0], candidate_id=robot_id)
    linked = dict(
        evidence, candidates=(source, robot),
        trades=(dict(evidence["trades"][0], candidate_id=robot_id),),
        box_entries=(dict(evidence["box_entries"][0], candidate_id=source_id),),
        box_handoffs=({"source_candidate_id": source_id, "robot_candidate_id": robot_id},),
    )
    def selected(evidence):
        result = attach_verified_robot_pattern_signals(replace(snapshot, wedge_evidence=evidence), report)
        return next(row for row in result["closed_episodes"] if row["trade_episode_id"] == eid)
    assert selected(linked)["verified_signal"]["candidate_id"] == robot_id
    assert selected(dict(linked, robot_entries=()))["verified_signal"]["pattern"] == "IKIGAI_BOX"
    assert "verified_signal" not in selected(dict(linked, box_handoffs=()))
    assert "verified_signal" not in selected(dict(linked, candidates=(source, robot, robot)))
    assert "verified_signal" not in selected(dict(linked, trades=(
        linked["trades"][0], dict(linked["trades"][0], candidate_id=source_id),
    )))
    assert "verified_signal" not in selected(dict(linked, candidates=(
        source, robot, dict(robot, candidate_id="unrelated"),
    )))


def test_handoff_reader_checks_actual_immutable_plan_and_clone(tmp_path):
    from tests.test_box_plan_persistence import snapshot as frozen_plan
    from terminal.persistence.sqlite_store import SQLiteStore
    from terminal.domain.models import Symbol
    from terminal.diary.scoped_statistics_reporter import _verified_box_handoffs
    import sqlite3
    from contextlib import closing
    path = tmp_path / "isolated.sqlite3"
    store = SQLiteStore.open(path)
    try:
        source, _ = store.save_box_plan_only(snapshot=frozen_plan(), created_at_ms=3001)
        robot, _ = store.handoff_box_plan_to_robot(
            source.candidate_id, symbol=Symbol("BTCUSDT"),
            expected_snapshot_sha256=source.snapshot_sha256, approved_at_ms=3002,
        )
    finally:
        store.close()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(row) for row in conn.execute("SELECT * FROM robot_candidates")]
    links = _verified_box_handoffs(rows)
    assert len(links) == 1
    assert links[0]["source_candidate_id"] == source.candidate_id
    assert links[0]["robot_candidate_id"] == robot.candidate_id
    assert links[0]["frozen_plan"]["source_snapshot_sha256"] == source.snapshot_sha256
    assert links[0]["frozen_plan"]["fibonacci"] == source.signal_snapshot["fibonacci"]
    assert links[0]["frozen_plan"]["limit_prices"] == source.signal_snapshot["plan"]["limit_prices"]
    assert _verified_box_handoffs([dict(row, snapshot_sha256="0" * 64)
                                  if row["candidate_id"] == robot.candidate_id else row
                                  for row in rows]) == ()
    assert _verified_box_handoffs([row for row in rows if row["candidate_id"] != source.candidate_id]) == ()


def test_box_plan_geometry_requires_exact_episode_and_verified_handoff(tmp_path):
    from tests.test_box_plan_persistence import snapshot as frozen_plan
    from terminal.persistence.sqlite_store import SQLiteStore
    from terminal.domain.models import Symbol
    from terminal.diary.scoped_statistics_reporter import _verified_box_handoffs
    from terminal.diary.episode_context import project_exact_box_plan_geometry
    from terminal.diary.ticker_finrez import project_paper_closed_episode_facts
    import sqlite3
    from contextlib import closing

    plan = frozen_plan()
    plan["identity"].update(a_time_ms=100, b_time_ms=200)
    plan["decision_time_ms"] = 300
    path = tmp_path / "box.sqlite3"
    store = SQLiteStore.open(path)
    try:
        source, _ = store.save_box_plan_only(snapshot=plan, created_at_ms=301)
        robot, _ = store.handoff_box_plan_to_robot(
            source.candidate_id, symbol=Symbol("BTCUSDT"),
            expected_snapshot_sha256=source.snapshot_sha256, approved_at_ms=302,
        )
    finally:
        store.close()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        links = _verified_box_handoffs(conn.execute("SELECT * FROM robot_candidates"))
    snapshot, _, eid = _case()
    evidence = snapshot.wedge_evidence
    snapshot = replace(snapshot, wedge_evidence=dict(
        evidence,
        candidates=(
            dict(evidence["candidates"][0], candidate_id=source.candidate_id, robot_state_json=None),
            dict(evidence["candidates"][0], candidate_id=robot.candidate_id),
        ),
        trades=(dict(evidence["trades"][0], candidate_id=robot.candidate_id),),
        box_entries=(dict(evidence["box_entries"][0], candidate_id=source.candidate_id),),
        box_handoffs=links,
    ))
    facts = project_paper_closed_episode_facts(
        snapshot, account_id="paper", owner="ROBOT", trade_episode_id=eid,
        source_revision=snapshot.source_revision, now_ms=2000,
    )
    absent = {"status": "NO_EXACT_EPISODE_LINK"}
    result = project_exact_box_plan_geometry(snapshot, facts, absent)
    assert result["source"] == "VERIFIED_DURABLE_BOX_PLAN_NOT_ORIGINAL_ARCHIVE"
    assert result["anchors"] == source.signal_snapshot["anchors"]
    assert result["fibonacci"] == source.signal_snapshot["fibonacci"]
    assert result["limit_prices"] == source.signal_snapshot["plan"]["limit_prices"]
    assert result["decision_time_ms"] == 300
    assert project_exact_box_plan_geometry(snapshot, facts, {"status": "CONFLICTING_D2_LINK"}) is None
    assert project_exact_box_plan_geometry(snapshot, dict(facts, source_revision=99), absent) is None
    assert project_exact_box_plan_geometry(replace(snapshot, wedge_evidence=dict(
        snapshot.wedge_evidence, box_handoffs=())), facts, absent) is None

def test_campaign_reuses_proven_box_plan_handoff(tmp_path):
    """Use a real immutable saved plan/clone, plus exact campaign fixture fills."""
    from contextlib import closing
    import sqlite3
    from tests.test_box_plan_persistence import snapshot as frozen_plan
    from terminal.persistence.sqlite_store import SQLiteStore
    from terminal.domain.models import Symbol
    from terminal.diary.scoped_statistics_reporter import _verified_box_handoffs
    from terminal.diary.campaign_lineage import (
        CampaignLineageUnproven, project_selected_paper_campaign,
    )

    plan = frozen_plan()
    plan["identity"].update(a_time_ms=100, b_time_ms=200)
    plan["decision_time_ms"] = 300
    path = tmp_path / "campaign-box.sqlite3"
    store = SQLiteStore.open(path)
    try:
        source, _ = store.save_box_plan_only(snapshot=plan, created_at_ms=301)
        robot, _ = store.handoff_box_plan_to_robot(
            source.candidate_id, symbol=Symbol("BTCUSDT"),
            expected_snapshot_sha256=source.snapshot_sha256, approved_at_ms=302,
        )
    finally:
        store.close()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        links = _verified_box_handoffs(conn.execute("SELECT * FROM robot_candidates"))
    assert len(links) == 1
    f = fixture()
    evidence = dict(
        campaigns=(f["campaign"],),
        attempts=(f["attempts"][0], dict(f["attempts"][1], candidate_id=robot.candidate_id)),
        trades=(f["trades"][0], dict(f["trades"][1], candidate_id=robot.candidate_id,
                                      pattern="IKIGAI_BOX")),
        entry_ownership=(f["entry_ownership"][0],
                         dict(f["entry_ownership"][1], candidate_id=source.candidate_id)),
        obligations=tuple(f["obligations"]),
        box_handoffs=links,
    )
    def selected(data):
        return project_selected_paper_campaign(
            replace(f["snapshot"], campaign_evidence=data),
            account_id="paper", owner="ROBOT", trade_episode_id=f["trade_episode_id"],
            source_revision=f["source_revision"],
        )
    result = selected(evidence)
    assert result["trade_episodes"][1]["candidate_id"] == robot.candidate_id
    assert result["trade_episodes"][1]["execution_allocations"][0]["order_id"] == "entry-2"
    assert result["trade_episodes"][1]["exit_reason"] == "TAKE"
    for invalid in (
        dict(evidence, box_handoffs=()),
        dict(evidence, box_handoffs=links + links),
        dict(evidence, attempts=evidence["attempts"] + (
            dict(f["attempts"][1], candidate_id=source.candidate_id),)),
        dict(evidence, trades=evidence["trades"] + (
            dict(f["trades"][1], candidate_id=source.candidate_id),)),
    ):
        with pytest.raises(CampaignLineageUnproven):
            selected(invalid)
    # A STOP is still not proof that the campaign has ended.
    with pytest.raises(CampaignLineageUnproven, match="campaign_terminal_state_unproven"):
        selected(dict(
            evidence,
            trades=(evidence["trades"][0], dict(evidence["trades"][1], exit_reason="STOP")),
            obligations=(evidence["obligations"][0],
                         dict(evidence["obligations"][1], winning_leg="STOP")),
        ))


@pytest.mark.parametrize("pattern", ("MIRROR", "L-shape"))
def test_native_campaign_reuses_exact_diary_entry_proof(pattern):
    from terminal.diary.campaign_lineage import (
        CampaignLineageUnproven, project_selected_paper_campaign,
    )

    f = fixture()
    trades = tuple(dict(row, pattern=pattern) for row in f["trades"])
    campaign = dict(
        campaigns=(f["campaign"],), attempts=tuple(f["attempts"]), trades=trades,
        entry_ownership=(), obligations=tuple(f["obligations"]),
    )
    native = dict(
        candidates=tuple(
            dict(trading_account_id="paper", candidate_id=f"candidate-{i}",
                 symbol="BTCUSDT", robot_state_json=json.dumps(
                     {"execution": {"limit_order_id": f"entry-{i}"}}))
            for i in (1, 2)
        ),
        trades=trades,
        robot_entries=tuple(dict(trading_account_id="paper", order_id=f"entry-{i}",
                                 origin="ROBOT") for i in (1, 2)),
        box_entries=(), obligations=tuple(f["obligations"]),
    )

    def selected(data=native, campaign_data=campaign, episode=f["trade_episode_id"]):
        return project_selected_paper_campaign(
            replace(f["snapshot"], campaign_evidence=campaign_data, wedge_evidence=data),
            account_id="paper", owner="ROBOT", trade_episode_id=episode,
            source_revision=f["source_revision"],
        )

    for episode in f["snapshot"].episodes:
        result = selected(episode=episode.trade_episode_id.value)
        assert [x["candidate_id"] for x in result["trade_episodes"]] == [
            "candidate-1", "candidate-2",
        ]
        assert [x["exit_reason"] for x in result["trade_episodes"]] == ["STOP", "TAKE"]
        assert result["evidence_scope"] == "EXACT_ROBOT_CANDIDATE_ENTRY_AND_RESOLVED_PROTECTION_EXIT"
        assert result["decisions_coverage"] == "NOT_PROVIDED"

    for invalid in (
        None,
        dict(native, robot_entries=native["robot_entries"][:1]),
        dict(native, candidates=native["candidates"] + (
            dict(native["candidates"][0], candidate_id="other"),)),
        dict(native, trades=(dict(trades[0], entry_time_ms=999), trades[1])),
    ):
        with pytest.raises(CampaignLineageUnproven):
            selected(invalid)

    # A contradictory ownership claim outside the selected campaign cannot be hidden.
    with pytest.raises(CampaignLineageUnproven):
        selected(campaign_data=dict(campaign, entry_ownership=(
            dict(trading_account_id="paper", candidate_id="foreign",
                 order_id="entry-1", role="ENTRY"),
        )))


def test_observed_stop_prefix_does_not_certify_campaign_terminal_state():
    from terminal.diary.campaign_lineage import (
        CampaignLineageUnproven, project_selected_paper_campaign,
        project_selected_campaign_context,
    )
    from terminal.diary.ticker_finrez import project_paper_closed_episode_facts

    f = fixture()
    evidence = dict(
        campaigns=(f["campaign"],),
        attempts=(f["attempts"][0],),
        trades=(f["trades"][0],),
        entry_ownership=(f["entry_ownership"][0],),
        obligations=(f["obligations"][0],),
    )
    snapshot = replace(f["snapshot"], campaign_evidence=evidence)
    eid = snapshot.episodes[0].trade_episode_id.value
    scope = dict(account_id="paper", owner="ROBOT", trade_episode_id=eid,
                 source_revision=snapshot.source_revision)
    # A second same-ticker episode exists but does not belong to this campaign.
    with pytest.raises(CampaignLineageUnproven, match="campaign_terminal_state_unproven"):
        project_selected_paper_campaign(snapshot, **scope)
    prefix = project_selected_paper_campaign(snapshot, **scope, allow_observed_prefix=True)
    assert prefix["schema"] == "BYBITSCANNER_PAPER_CAMPAIGN_OBSERVED_PREFIX_V1"
    assert prefix["campaign_terminal_state"] == "UNPROVEN"
    assert [row["trade_episode_id"] for row in prefix["trade_episodes"]] == [eid]
    facts = project_paper_closed_episode_facts(snapshot, **scope, now_ms=2000)
    context = project_selected_campaign_context(snapshot, facts)
    assert context["trade_episode_id"] == eid
    assert context["attempt_index"] == context["recorded_attempts"] == 1
    assert context["exit_reason"] == "STOP"
    assert context["exit_execution_id"] == facts["execution_allocations"][-1]["execution_id"]
    assert context["campaign_terminal_state"] == "UNPROVEN"
    assert context["decisions_coverage"] == "NOT_PROVIDED"
    assert "trade_episodes" not in context  # No unrelated fills in selected export.
    assert project_selected_campaign_context(snapshot, dict(facts, source_revision=99)) is None
    assert project_selected_campaign_context(snapshot, dict(facts, owner="MANUAL")) is None
    assert project_selected_campaign_context(snapshot, dict(facts, pnl_usdt="0")) is None
    for invalid in (
        None,
        dict(evidence, obligations=()),
        dict(evidence, attempts=tuple(f["attempts"])),  # Unproven reserved second attempt.
        dict(evidence, trades=(dict(f["trades"][0], entry_time_ms=999),)),
    ):
        assert project_selected_campaign_context(
            replace(snapshot, campaign_evidence=invalid), facts,
        ) is None
