"""Owner geometry-feedback evidence: immutable source, revision and idempotency."""
from copy import deepcopy
import json
from unittest.mock import patch

import pytest

from geometry_feedback_store import (
    GeometryFeedbackConflict,
    GeometryFeedbackError,
    bars_digest,
    latest_review,
    record_review,
    source_revision,
)


def _source():
    return {
        "schema_version": 1,
        "signal_id": "source:TESTUSDT:5:abc",
        "symbol": "TESTUSDT",
        "timeframe": "5",
        "bars": [
            {"open_time_ms": 1000, "open": 10, "high": 14, "low": 9, "close": 12},
            {"open_time_ms": 301000, "open": 12, "high": 15, "low": 10, "close": 11},
            {"open_time_ms": 601000, "open": 11, "high": 16, "low": 10, "close": 14},
        ],
        "boundaries": [
            {"boundary_id": "upper", "kind": "ray", "anchors": [
                {"bar_open_time_ms": 1000, "price": 13},
                {"bar_open_time_ms": 601000, "price": 14},
            ]},
            {"boundary_id": "lower", "kind": "ray", "anchors": [
                {"bar_open_time_ms": 1000, "price": 9},
                {"bar_open_time_ms": 601000, "price": 11},
            ]},
        ],
    }


def _payload(source=None, *, label="GEOMETRY_CORRECTED", token="test-unique-idempotency-00001"):
    source = source or _source()
    edited = [
        {"id": row["boundary_id"], "type": row["kind"], "anchors": deepcopy(row["anchors"])}
        for row in source["boundaries"]
    ]
    edited[0]["anchors"][0]["price"] = 13.5
    return {
        "schema_version": 1,
        "signal_id": source["signal_id"],
        "snapshot_revision": source_revision(source),
        "bars_sha256": bars_digest(source),
        "label": label,
        "note": "Исправил верхнюю границу",
        "idempotency_key": token,
        "corrected_boundaries": edited if label == "GEOMETRY_CORRECTED" else [],
    }


def test_review_roundtrip_keeps_source_immutable_and_returns_timestamp_coordinates(tmp_path):
    source = _source()
    original = deepcopy(source)
    review = record_review(_payload(source), source, directory=tmp_path)
    assert source == original
    assert len(list(tmp_path.rglob("*.json"))) == 1
    assert review["source_boundaries"] == original["boundaries"]
    assert review["submission"]["corrected_boundaries"][0]["anchors"][0] == {
        "bar_open_time_ms": 1000, "price": 13.5,
    }
    assert latest_review(source["signal_id"], snapshot=source, directory=tmp_path) == review
    assert record_review(_payload(source), source, directory=tmp_path) == review
    assert len(list(tmp_path.rglob("*.json"))) == 1


def test_pattern_review_is_append_only_and_does_not_change_scanner_geometry(tmp_path):
    source = _source()
    unchanged = deepcopy(source)
    combined = {**_payload(source), "corrected_pattern": "Triangle"}
    saved = record_review(combined, source, directory=tmp_path)
    assert saved["submission"]["label"] == "GEOMETRY_CORRECTED"
    assert saved["submission"]["corrected_pattern"] == "Triangle"
    assert saved["source_boundaries"] == source["boundaries"]
    assert record_review(combined, source, directory=tmp_path) == saved

    pattern_only = _payload(source, label="PATTERN_CORRECTED",
                            token="test-unique-idempotency-00002")
    pattern_only["corrected_pattern"] = "Wedge"
    saved_pattern = record_review(pattern_only, source, directory=tmp_path)
    assert saved_pattern["submission"]["corrected_boundaries"] == []
    assert saved_pattern["submission"]["corrected_pattern"] == "Wedge"
    assert latest_review(source["signal_id"], snapshot=source, directory=tmp_path) == saved_pattern
    assert source == unchanged
    assert len(list(tmp_path.rglob("*.json"))) == 2


def test_broadening_correction_is_an_append_only_review(tmp_path):
    source = _source()
    existing = deepcopy(source)
    payload = _payload(source, label="PATTERN_CORRECTED",
                       token="test-broadening-correction-000001")
    payload["corrected_pattern"] = "Broadening"
    review = record_review(payload, source, directory=tmp_path)
    assert review["submission"]["corrected_pattern"] == "Broadening"
    assert review["source_boundaries"] == existing["boundaries"]
    assert latest_review(source["signal_id"], snapshot=source, directory=tmp_path) == review
    assert source == existing


@pytest.mark.parametrize("changes", [
    {"corrected_pattern": ""},
    {"corrected_pattern": "arbitrary robot strategy"},
    {"corrected_pattern": 42},
])
def test_rejects_invalid_review_pattern(tmp_path, changes):
    source = _source()
    with pytest.raises(GeometryFeedbackError, match="invalid_corrected_pattern"):
        record_review({**_payload(source), **changes}, source, directory=tmp_path)
    assert not list(tmp_path.rglob("*.json"))


def test_pattern_only_review_needs_label_and_pattern_consistency(tmp_path):
    source = _source()
    with pytest.raises(GeometryFeedbackError, match="missing_corrected_pattern"):
        record_review(_payload(source, label="PATTERN_CORRECTED"), source, directory=tmp_path)
    with pytest.raises(GeometryFeedbackError, match="unexpected_corrected_pattern"):
        record_review({**_payload(source, label="CONFIRMED"), "corrected_pattern": "Wedge"},
                      source, directory=tmp_path)
    assert not list(tmp_path.rglob("*.json"))


def test_new_review_syncs_published_directory_before_ack(tmp_path, monkeypatch):
    import os
    import stat

    if os.name != "posix":
        pytest.skip("Directory fsync is a POSIX publication boundary")
    actual_fsync = os.fsync
    synced_directory = []

    def observing_fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            synced_directory.append(True)
        return actual_fsync(fd)

    monkeypatch.setattr(os, "fsync", observing_fsync)
    source = _source()
    record = record_review(_payload(source), source, directory=tmp_path)
    assert synced_directory, "The final review directory must be synced before success"
    assert latest_review(source["signal_id"], snapshot=source, directory=tmp_path) == record


def test_append_only_reviews_preserve_prior_correction(tmp_path):
    source = _source()
    first = record_review(_payload(source), source, directory=tmp_path)
    second = record_review(_payload(source, label="CONFIRMED", token="test-unique-idempotency-00002"), source, directory=tmp_path)
    assert second["review_id"] != first["review_id"]
    assert len(list(tmp_path.rglob("*.json"))) == 2
    assert sorted(json.loads(path.read_text())["review_id"] for path in tmp_path.rglob("*.json")) == sorted([
        first["review_id"], second["review_id"],
    ])


def test_reopen_prefers_last_geometry_review_saved_in_same_millisecond(tmp_path):
    source = _source()
    # The SHA of token 00001 sorts *after* token 00002. Previously a same-ms
    # pair reopened the older correction regardless of actual save sequence.
    with patch("geometry_feedback_store.time.time_ns", side_effect=[
        1_800_000_000_000_000_001, 1_800_000_000_000_000_777,
    ]):
        first = record_review(
            _payload(source, token="test-unique-idempotency-00001"),
            source, directory=tmp_path,
        )
        second_payload = _payload(source, token="test-unique-idempotency-00002")
        second_payload["corrected_boundaries"][0]["anchors"][0]["price"] = 13.8
        second = record_review(second_payload, source, directory=tmp_path)
    assert first["received_at_ms"] == second["received_at_ms"]
    assert first["review_id"] > second["review_id"]
    assert second["received_at_ns"] > first["received_at_ns"]
    restored = latest_review(source["signal_id"], snapshot=source, directory=tmp_path)
    assert restored == second
    assert restored["submission"]["corrected_boundaries"][0]["anchors"][0]["price"] == 13.8
    assert first["submission"]["corrected_boundaries"][0]["anchors"][0]["price"] == 13.5
    assert len(list(tmp_path.rglob("*.json"))) == 2
    # Replaying the same review token preserves its immutable receipt.
    assert record_review(
        _payload(source, token="test-unique-idempotency-00001"),
        source, directory=tmp_path,
    ) == first


def test_old_millisecond_only_feedback_can_still_reopen(tmp_path):
    source = _source()
    review = record_review(_payload(source), source, directory=tmp_path)
    path, = list(tmp_path.rglob("*.json"))
    old = json.loads(path.read_text(encoding="utf-8"))
    old.pop("received_at_ns")
    path.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
    assert latest_review(source["signal_id"], snapshot=source, directory=tmp_path) == old
    assert record_review(_payload(source), source, directory=tmp_path) == old
    assert review["review_id"] == old["review_id"]


def test_rejects_stale_snapshot_or_reused_token_with_new_data(tmp_path):
    source = _source()
    payload = _payload(source)
    with pytest.raises(GeometryFeedbackConflict, match="source_snapshot_revision_conflict"):
        record_review({**payload, "snapshot_revision": "0" * 64}, source, directory=tmp_path)
    record_review(payload, source, directory=tmp_path)
    with pytest.raises(GeometryFeedbackConflict, match="idempotency_key_reused"):
        record_review({**payload, "note": "другой отзыв"}, source, directory=tmp_path)


@pytest.mark.parametrize("mutation", [
    lambda p: p.update(schema_version=2),
    lambda p: p["corrected_boundaries"].pop(),
    lambda p: p["corrected_boundaries"][0]["anchors"][0].update(bar_open_time_ms=1001),
    lambda p: p["corrected_boundaries"][0]["anchors"][0].update(price=float("nan")),
    lambda p: p["corrected_boundaries"][0].update(id="unknown"),
    lambda p: p["corrected_boundaries"][0].update(type="segment"),
    lambda p: p["corrected_boundaries"][0]["anchors"][0].update(price=13),
    lambda p: p.update(signal_id="source:OTHERUSDT:5:abc"),
])
def test_rejects_malformed_or_unrelated_geometry_without_writing(tmp_path, mutation):
    source = _source()
    payload = _payload(source)
    mutation(payload)
    with pytest.raises(GeometryFeedbackError):
        record_review(payload, source, directory=tmp_path)
    assert not list(tmp_path.rglob("*.json"))


@pytest.mark.parametrize("invalid_record", [None, [], "not-an-object", 123, True])
def test_idempotent_replay_fails_closed_for_non_object_existing_review(tmp_path, invalid_record):
    source = _source()
    payload = _payload(source)
    original = record_review(payload, source, directory=tmp_path)
    path, = list(tmp_path.rglob("*.json"))
    path.write_text(json.dumps(invalid_record), encoding="utf-8")

    with pytest.raises(GeometryFeedbackConflict, match="existing_review_invalid"):
        record_review(payload, source, directory=tmp_path)
    assert json.loads(path.read_text(encoding="utf-8")) == invalid_record
    assert len(list(tmp_path.rglob("*.json"))) == 1
    assert path.stem == original["review_id"]


def test_no_corrected_boundaries_on_non_edit_reviews(tmp_path):
    source = _source()
    payload = _payload(source, label="UNCERTAIN")
    record = record_review(payload, source, directory=tmp_path)
    assert record["submission"]["corrected_boundaries"] == []


@pytest.mark.parametrize("mutate", [
    lambda value: value["source_boundaries"][0]["anchors"][0].update(price=999),
    lambda value: value["submission"]["corrected_boundaries"][0]["anchors"][0].update(
        bar_open_time_ms=12345
    ),
    lambda value: value["submission"].update(signal_id="foreign:TESTUSDT:5"),
    lambda value: value["submission"].update(idempotency_key="another-review-token-0001"),
    lambda value: value.update(reviewer_source="not_the_owner_workspace"),
    lambda value: value.update(received_at_ns=123),
    lambda value: value.update(received_at_ns="not-an-integer"),
])
def test_editor_reopen_fails_closed_on_corrupted_review_evidence(tmp_path, mutate):
    source = _source()
    recorded = record_review(_payload(source), source, directory=tmp_path)
    path, = list(tmp_path.rglob("*.json"))
    damaged = json.loads(path.read_text(encoding="utf-8"))
    mutate(damaged)
    path.write_text(json.dumps(damaged, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(GeometryFeedbackError, match="stored_review"):
        latest_review(source["signal_id"], snapshot=source, directory=tmp_path)
    # Reusing the same idempotency token must not report a damaged record saved.
    with pytest.raises(GeometryFeedbackConflict, match="existing_review_invalid|idempotency_key_reused"):
        record_review(_payload(source), source, directory=tmp_path)
    assert len(list(tmp_path.rglob("*.json"))) == 1
    assert recorded["review_id"] == path.stem


@pytest.mark.parametrize("side", [0, 1])
def test_directional_level_review_ray_roundtrip_and_unchanged_rejection(tmp_path, side):
    source = _source()
    line = source["boundaries"][side]
    line["kind"] = "horizontal-ray"
    line["anchors"] = [line["anchors"][0]]
    frozen = deepcopy(source)
    payload = _payload(source)
    # No actual edit: expanding the horizontal level is only a UI handle.
    payload["corrected_boundaries"] = [
        {"id": row["boundary_id"], "type": row["kind"], "anchors": deepcopy(row["anchors"])}
        for row in source["boundaries"]
    ]
    edited = payload["corrected_boundaries"][side]
    edited["type"] = "ray"
    edited["anchors"].append({"bar_open_time_ms": 601000, "price": edited["anchors"][0]["price"]})
    with pytest.raises(GeometryFeedbackError, match="unchanged_corrected_geometry"):
        record_review(payload, source, directory=tmp_path)
    edited["anchors"][1]["bar_open_time_ms"] = 301000
    with pytest.raises(GeometryFeedbackError, match="unchanged_corrected_geometry"):
        record_review(payload, source, directory=tmp_path)
    edited["anchors"][1]["price"] += 0.5
    payload["corrected_pattern"] = "Triangle"
    review = record_review(payload, source, directory=tmp_path)
    assert source == frozen
    assert review["source_boundaries"] == frozen["boundaries"]
    assert review["submission"]["corrected_boundaries"][side]["kind"] == "ray"
    assert review["submission"]["corrected_boundaries"][side]["anchors"] == edited["anchors"]
    assert review["submission"]["corrected_pattern"] == "Triangle"
    assert latest_review(source["signal_id"], snapshot=source, directory=tmp_path) == review
    assert record_review(payload, source, directory=tmp_path) == review


def test_legacy_directional_level_and_unrelated_horizontal_ray(tmp_path):
    source = _source()
    source["boundaries"][0]["kind"] = "horizontal-ray"
    source["boundaries"][0]["anchors"] = source["boundaries"][0]["anchors"][:1]
    legacy = _payload(source)
    saved = record_review(legacy, source, directory=tmp_path)
    assert saved["submission"]["corrected_boundaries"][0]["kind"] == "horizontal-ray"
    assert latest_review(source["signal_id"], snapshot=source, directory=tmp_path) == saved
    unrelated = deepcopy(source)
    unrelated["boundaries"][0]["boundary_id"] = "mirror"
    attempted = _payload(unrelated, token="test-unrelated-horizontal")
    attempted["corrected_boundaries"][0]["type"] = "ray"
    attempted["corrected_boundaries"][0]["anchors"].append({"bar_open_time_ms": 601000, "price": 14})
    with pytest.raises(GeometryFeedbackError, match="boundary_topology_changed"):
        record_review(attempted, unrelated, directory=tmp_path)


def test_directional_level_conversion_rejects_reversed_anchors(tmp_path):
    source = _source()
    source["boundaries"][0]["kind"] = "horizontal-ray"
    source["boundaries"][0]["anchors"] = source["boundaries"][0]["anchors"][:1]
    payload = _payload(source)
    line = payload["corrected_boundaries"][0]
    line["type"] = "ray"
    line["anchors"] = [{"bar_open_time_ms": 601000, "price": 14}, {"bar_open_time_ms": 1000, "price": 13}]
    with pytest.raises(GeometryFeedbackError, match="anchor_not_in_frozen_window"):
        record_review(payload, source, directory=tmp_path)
