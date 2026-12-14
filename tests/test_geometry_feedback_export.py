"""Proof that Scanner training fixtures come from actual archived source + owner review."""
import json

import pytest

from geometry_feedback_export import GeometryExportError, export_reviewed_examples, reviewed_example
from geometry_feedback_store import bars_digest, record_review, source_revision
from signal_archive import record_original_signal


def _snapshot(signal_id):
    return {
        "schema_version": 1, "signal_id": signal_id,
        "symbol": "BTCUSDT", "timeframe": "5",
        "bars": [
            {"open_time_ms": 300000, "open": 10.0, "high": 12.0, "low": 9.0, "close": 11.0},
            {"open_time_ms": 600000, "open": 11.0, "high": 13.0, "low": 10.0, "close": 12.0},
        ],
        "boundaries": [
            {"boundary_id": "upper", "kind": "ray", "anchors": [
                {"bar_open_time_ms": 300000, "price": 12.0},
                {"bar_open_time_ms": 600000, "price": 13.0},
            ]},
            {"boundary_id": "lower", "kind": "ray", "anchors": [
                {"bar_open_time_ms": 300000, "price": 9.0},
                {"bar_open_time_ms": 600000, "price": 10.0},
            ]},
        ],
    }


def _archive_and_review(root, signal_id, *, label="GEOMETRY_CORRECTED"):
    snapshot = _snapshot(signal_id)
    signals = root / "signals"
    reviews = root / "reviews"
    assert record_original_signal(
        signal_id, symbol="BTCUSDT", timeframe="5", pattern="Falling Wedge",
        text="Scanner original", image_bytes=b"png-test-bytes",
        geometry_snapshot=snapshot, directory=signals,
    )
    corrections = [
        {"id": item["boundary_id"], "type": item["kind"],
         "anchors": [dict(anchor) for anchor in item["anchors"]]}
        for item in snapshot["boundaries"]
    ]
    corrections[0]["anchors"][0]["price"] = 11.5
    payload = {
        "schema_version": 1, "signal_id": signal_id,
        "snapshot_revision": source_revision(snapshot), "bars_sha256": bars_digest(snapshot),
        "label": label, "note": "Owner verified wedge",
        "idempotency_key": "review-fixture-test-token-00001",
        "corrected_boundaries": corrections if label == "GEOMETRY_CORRECTED" else [],
    }
    record_review(payload, snapshot, directory=reviews)
    return signals, reviews


def test_export_uses_verified_archived_candles_and_correction_without_scanner_mutation(tmp_path):
    signal_id = "source-original:" + "a" * 24
    signals, reviews = _archive_and_review(tmp_path, signal_id)
    record = reviewed_example(signal_id, archive_directory=signals, feedback_directory=reviews)
    assert record["schema"] == "owner_geometry_feedback_example_v1"
    assert record["split"] == "UNASSIGNED_REQUIRES_GROUPED_HOLDOUT"
    assert record["symbol"] == "BTCUSDT"
    assert record["pattern"] == "Falling Wedge"
    assert record["frozen_bars"][0]["open_time_ms"] == 300000
    assert record["original_boundaries"][0]["anchors"][0]["price"] == 12.0
    assert record["corrected_boundaries"][0]["anchors"][0]["price"] == 11.5
    output = tmp_path / "owner-reviewed.jsonl"
    assert export_reviewed_examples(
        [signal_id], output, archive_directory=signals, feedback_directory=reviews,
    ) == 1
    assert json.loads(output.read_text().strip()) == record
    with pytest.raises(FileExistsError):
        export_reviewed_examples(
            [signal_id], output, archive_directory=signals, feedback_directory=reviews,
        )


def test_export_rejects_unreviewed_uncertain_duplicate_and_missing_source(tmp_path):
    signal_id = "source-original:" + "b" * 24
    signals, reviews = _archive_and_review(tmp_path, signal_id, label="UNCERTAIN")
    with pytest.raises(GeometryExportError, match="review_not_training_eligible"):
        reviewed_example(signal_id, archive_directory=signals, feedback_directory=reviews)
    with pytest.raises(GeometryExportError, match="frozen_signal_unavailable"):
        reviewed_example("source-original:" + "c" * 24, archive_directory=signals, feedback_directory=reviews)
    path = tmp_path / "forbidden.jsonl"
    with pytest.raises(GeometryExportError, match="empty_or_duplicate_signal_ids"):
        export_reviewed_examples([signal_id, signal_id], path,
                                 archive_directory=signals, feedback_directory=reviews)
    with pytest.raises(GeometryExportError, match="review_not_training_eligible"):
        export_reviewed_examples([signal_id], path,
                                 archive_directory=signals, feedback_directory=reviews)
    assert not path.exists()


def test_export_does_not_trust_modified_original_rays_in_review(tmp_path):
    signal_id = "source-original:" + "d" * 24
    signals, reviews = _archive_and_review(tmp_path, signal_id)
    review_path, = list(reviews.rglob("*.json"))
    record = json.loads(review_path.read_text(encoding="utf-8"))
    record["source_boundaries"][0]["anchors"][0]["price"] = 999
    review_path.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(GeometryExportError, match="unverified_feedback_evidence"):
        reviewed_example(signal_id, archive_directory=signals, feedback_directory=reviews)


def test_historical_virtual_handle_only_review_is_readable_but_not_exported(tmp_path, monkeypatch):
    from copy import deepcopy
    import geometry_feedback_store as store
    from geometry_feedback_learning_report import build_geometry_learning_report

    signal_id = "source-original:" + "e" * 24
    snapshot = _snapshot(signal_id)
    snapshot["bars"].append(
        {"open_time_ms": 900000, "open": 12.0, "high": 14.0, "low": 11.0, "close": 13.0}
    )
    upper = snapshot["boundaries"][0]
    upper["kind"] = "horizontal-ray"
    upper["anchors"] = upper["anchors"][:1]
    signals, reviews = tmp_path / "signals", tmp_path / "reviews"
    assert record_original_signal(
        signal_id, symbol="BTCUSDT", timeframe="5", pattern="Ascending Triangle",
        text="Scanner original", image_bytes=b"png-test-bytes",
        geometry_snapshot=snapshot, directory=signals,
    )
    corrections = [
        {"id": item["boundary_id"], "type": item["kind"], "anchors": deepcopy(item["anchors"])}
        for item in snapshot["boundaries"]
    ]
    corrections[0]["type"] = "ray"
    corrections[0]["anchors"].append({"bar_open_time_ms": 600000, "price": 12.0})
    payload = {
        "schema_version": 1, "signal_id": signal_id,
        "snapshot_revision": source_revision(snapshot), "bars_sha256": bars_digest(snapshot),
        "label": "GEOMETRY_CORRECTED", "idempotency_key": "review-slide-fixture-00001",
        "corrected_boundaries": corrections,
    }
    # Reproduce the old exact-array comparison at the old write boundary.
    with monkeypatch.context() as legacy:
        legacy.setattr(store, "review_anchor_changes", lambda original, baseline, corrected: [
            i for i, (old, new) in enumerate(zip(baseline["anchors"], corrected["anchors"])) if old != new
        ])
        receipt = record_review(payload, snapshot, directory=reviews)
    path, = reviews.rglob("*.json")
    old_bytes = path.read_bytes()
    assert store.latest_review(signal_id, snapshot=snapshot, directory=reviews) == receipt
    with pytest.raises(GeometryExportError, match="review_representation_only"):
        reviewed_example(signal_id, archive_directory=signals, feedback_directory=reviews)
    report = build_geometry_learning_report(archive_directory=signals, feedback_dir=reviews)
    assert report["skipped_representation_only"] == 1
    assert report["summary"]["eligible_signals"] == 0
    assert path.read_bytes() == old_bytes
