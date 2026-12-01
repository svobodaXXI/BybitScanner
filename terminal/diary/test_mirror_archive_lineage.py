"""Exact MIRROR breakout archive lookup; isolated read-only evidence contract."""
from copy import deepcopy

import pytest

from mirror_levels.levels import level_identity
from mirror_scanner import mirror_source_token
from signal_archive import record_original_signal
from signal_mirror_geometry_producer import build_mirror_geometry_snapshot
from terminal.diary.episode_context import resolve_standalone_mirror_original


@pytest.fixture
def archived(tmp_path, monkeypatch):
    monkeypatch.setenv("BYBITSCANNER_SIGNAL_ARCHIVE_DIR", str(tmp_path))
    symbol, level_tf, entry_tf = "BTCUSDT", "5", "1"
    start, breakout_open = 600_000, 900_000
    breakout_close = breakout_open + 300_000
    level_id = level_identity(symbol=symbol, timeframe=level_tf,
                              source="swing_zone", pattern=None, side="upper",
                              anchors=[(start, 100)])
    archive_id = "mirror-origin:" + mirror_source_token(
        symbol, level_tf, level_id, "breakout", breakout_open,
    )
    bars = [dict(open_time_ms=t, open=100, high=102, low=98, close=101)
            for t in (start, breakout_open)]
    frozen = dict(
        symbol=symbol, timeframe=level_tf, level_id=level_id, event_kind="breakout",
        source="swing_zone", pattern=None, candles=bars, retest_confirmed=False,
        levels=[dict(level_id=level_id, selected=True, source="swing_zone",
                     pattern=None, anchors=[[start, 100]],
                     boundary=dict(slope_per_ms=0, anchor_time_ms=start, anchor_price=100))],
    )
    geometry = build_mirror_geometry_snapshot(archive_id, frozen)
    assert geometry is not None
    sent = breakout_close + 1000
    assert record_original_signal(
        archive_id, symbol=symbol, timeframe=level_tf, pattern="MIRROR",
        text="synthetic test fixture", image_bytes=b"test-image",
        geometry_snapshot=geometry, sent_at_ms=sent, directory=tmp_path,
    )
    confirmation_open = breakout_close + 60_000
    confirmation_close = confirmation_open + 60_000
    snapshot = dict(pattern="MIRROR", symbol=symbol, timeframe=entry_tf,
                    mirror_entry=dict(
                        direction="SHORT", source_timeframe=entry_tf,
                        level_id=level_id, level_timeframe=level_tf,
                        level_source="swing_zone", level_pattern=None,
                        level_side="upper", level_breakout_direction="UP",
                        level_breakout_close_ms=breakout_close,
                        breakout_time_ms=confirmation_open,
                        confirmation=dict(timeframe=entry_tf,
                                          open_time_ms=confirmation_open,
                                          close_time_ms=confirmation_close),
                    ))
    scope = dict(symbol=symbol, side="SHORT", entry_timeframe=entry_tf,
                 opened_at_ms=confirmation_close + 1)
    return snapshot, scope, archive_id, geometry


def test_exact_breakout_archive_precedes_entry_and_preserves_distinct_timeframe(archived):
    snapshot, scope, archive_id, geometry = archived
    result = resolve_standalone_mirror_original(snapshot, **scope)
    assert result["signal_id"] == archive_id
    assert result["snapshot"] == geometry
    assert result["sent_at_ms"] < snapshot["mirror_entry"]["confirmation"]["open_time_ms"]
    assert result["linkage_basis"] == "EXACT_MIRROR_FROZEN_ENTRY_BREAKOUT_ARCHIVE"


def test_rejects_mismatched_event_scope_and_missing_exact_archive(archived):
    snapshot, scope, _, _ = archived
    for changes in (
        {"level_id": "lvl-" + "0" * 24},
        {"level_timeframe": "15"},
        {"level_breakout_close_ms": 900_000},
        {"level_source": "pattern_boundary", "level_pattern": "Rising Wedge"},
        {"direction": "LONG"},
        {"breakout_time_ms": 1},
    ):
        changed = deepcopy(snapshot)
        changed["mirror_entry"].update(changes)
        assert resolve_standalone_mirror_original(changed, **scope) is None
    for changes in (
        {"side": "LONG"}, {"symbol": "ETHUSDT"}, {"entry_timeframe": "5"},
        {"opened_at_ms": 1_200_001},
    ):
        assert resolve_standalone_mirror_original(snapshot, **{**scope, **changes}) is None


def test_project_requires_unique_verified_terms_for_exact_episode(archived, monkeypatch):
    from types import SimpleNamespace
    from terminal.diary import episode_context

    frozen, scope, archive_id, _ = archived
    proof = dict(candidate_id="entry-42", pattern="MIRROR", source_timeframe="1m",
                 status="PROVEN", trade_episode_id="episode-42", source_revision=3)
    monkeypatch.setattr(episode_context, "_exact_candidate_proof", lambda *args: proof)
    record = dict(candidate_id="entry-42", symbol=scope["symbol"],
                  snapshot_sha256="a" * 64, signal_snapshot=frozen)
    snapshot = SimpleNamespace(wedge_evidence={"mirror_candidate_snapshots": (record,)})
    projection = {key: scope[key] for key in ("symbol", "side", "opened_at_ms")}
    project = episode_context.project_exact_mirror_original_geometry
    result = project(snapshot, projection, {})
    assert result["verified_signal"] == proof
    assert result["geometry"]["signal_id"] == archive_id
    assert result["signal_time_ms"] == frozen["mirror_entry"]["level_breakout_close_ms"]
    assert result["mirror_lineage"]["level_timeframe"] == "5"
    assert result["mirror_lineage"]["entry_timeframe"] == "1"
    for rows in ((), (record, record), ({**record, "candidate_id": "unrelated"},),
                 ({**record, "symbol": "ETHUSDT"},)):
        snapshot.wedge_evidence["mirror_candidate_snapshots"] = rows
        assert project(snapshot, projection, {}) is None
    snapshot.wedge_evidence["mirror_candidate_snapshots"] = (record,)
    proof["source_timeframe"] = "5m"
    assert project(snapshot, projection, {}) is None


def test_mirror_snapshot_reader_rejects_hash_mismatch(archived):
    import hashlib
    import json
    from types import SimpleNamespace
    from terminal.diary.scoped_statistics_reporter import _load_verified_mirror_candidate_snapshots

    frozen, _, _, _ = archived
    raw = json.dumps(frozen, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":"), allow_nan=False)
    valid = dict(candidate_id="entry-42", trading_account_id="paper", symbol="BTCUSDT",
                 status="CLOSED", signal_snapshot_json=raw, robot_state_json=None,
                 snapshot_sha256=hashlib.sha256(raw.encode("utf-8")).hexdigest(),
                 state_revision=0, approved_at_ms=None, updated_at_ms=1)
    rows = (valid, {**valid, "candidate_id": "bad-hash", "snapshot_sha256": "0" * 64})
    conn = SimpleNamespace(execute=lambda *args: SimpleNamespace(fetchall=lambda: rows))
    result = _load_verified_mirror_candidate_snapshots(conn)
    assert len(result) == 1
    assert result[0]["candidate_id"] == "entry-42"
    assert result[0]["signal_snapshot"] == frozen
