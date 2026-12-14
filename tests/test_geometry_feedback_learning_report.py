"""Offline-learning report tests: no Scanner, Robot, trading or PAPER DB access."""
import json

import pytest

from geometry_feedback_learning_report import (
    GeometryLearningReportError, _analyze_case, _overlapping_windows,
    build_geometry_learning_report, discover_reviewed_signal_ids,
    write_geometry_learning_report,
)
from tests.test_geometry_feedback_export import _archive_and_review


def test_auto_discovery_reports_verified_owner_corrections_and_overlap(tmp_path):
    first = "source-original:" + "1" * 24
    second = "source-original:" + "2" * 24
    signals, reviews = _archive_and_review(tmp_path, first)
    _archive_and_review(tmp_path, second, label="CONFIRMED")
    report = build_geometry_learning_report(
        archive_directory=signals, feedback_dir=reviews,
    )
    assert discover_reviewed_signal_ids(feedback_dir=reviews) == [first, second]
    assert report["detector_training"] == "NOT_RUN"
    assert report["partition"] == "UNASSIGNED_REQUIRES_TEMPORAL_GROUPED_HOLDOUT"
    assert report["summary"] == {
        "eligible_signals": 2, "confirmed": 1, "corrected": 1,
        "false_positive": 0, "changed_anchors": 1,
        "shifted_bar_anchors": 0, "changed_price_anchors": 1,
    }
    corrected = next(case for case in report["cases"] if case["signal_id"] == first)
    assert corrected["anchor_changes"] == [{
        "boundary_id": "upper", "anchor_number": 1,
        "bar_shift": 0, "price_shift_percent": -4.166667,
        "price_changed": True,
    }]
    assert report["overlapping_window_groups"][0]["signal_ids"] == [first, second]
    assert len(report["overlapping_window_groups"]) == 1
    path = tmp_path / "report.json"
    write_geometry_learning_report(report, path)
    assert json.loads(path.read_text()) == report
    with pytest.raises(FileExistsError):
        write_geometry_learning_report(report, path)


def test_uncertain_excluded_but_false_positive_remains_actionable(tmp_path):
    false = "source-original:" + "3" * 24
    uncertain = "source-original:" + "4" * 24
    signals, reviews = _archive_and_review(tmp_path, false, label="FALSE_POSITIVE")
    _archive_and_review(tmp_path, uncertain, label="UNCERTAIN")
    report = build_geometry_learning_report(archive_directory=signals, feedback_dir=reviews)
    assert report["discovered_reviews"] == 2
    assert report["skipped_uncertain"] == 1
    assert report["summary"]["false_positive"] == 1
    assert [case["signal_id"] for case in report["cases"]] == [false]


def test_stale_source_or_malformed_discovered_review_fails_closed(tmp_path):
    signal_id = "source-original:" + "5" * 24
    signals, reviews = _archive_and_review(tmp_path, signal_id)
    with pytest.raises(GeometryLearningReportError, match="unverified_source_or_review"):
        build_geometry_learning_report([signal_id], archive_directory=tmp_path / "missing", feedback_dir=reviews)
    (record,) = reviews.rglob("*.json")
    record.write_text('{"submission":{}}', encoding="utf-8")
    with pytest.raises(GeometryLearningReportError, match="unverifiable_review_path"):
        build_geometry_learning_report(archive_directory=signals, feedback_dir=reviews)


def test_duplicate_ids_rejected_and_empty_review_dir_is_not_claimed_as_training(tmp_path):
    signal_id = "source-original:" + "6" * 24
    with pytest.raises(GeometryLearningReportError, match="duplicate_or_invalid_signal_ids"):
        build_geometry_learning_report([signal_id, signal_id], archive_directory=tmp_path, feedback_dir=tmp_path)
    result = build_geometry_learning_report(archive_directory=tmp_path, feedback_dir=tmp_path / "empty")
    assert result["summary"]["eligible_signals"] == 0
    assert result["detector_acceptance"] == "NOT_EVALUATED"


def test_candle_reanchor_and_non_overlapping_time_windows_are_reported():
    example = {
        "signal_id": "test-1", "review_id": "test-review", "symbol": "AAAUSDT",
        "timeframe": "5", "pattern": "Falling Wedge", "label": "GEOMETRY_CORRECTED",
        "source_revision_sha256": "revision", "bars_sha256": "bars",
        "frozen_bars": [{"open_time_ms": t} for t in [300000, 600000, 900000]],
        "original_boundaries": [{"boundary_id": "upper", "kind": "ray", "anchors": [
            {"bar_open_time_ms": 300000, "price": 10},
            {"bar_open_time_ms": 600000, "price": 11},
        ]}],
        "corrected_boundaries": [{"boundary_id": "upper", "kind": "ray", "anchors": [
            {"bar_open_time_ms": 600000, "price": 10},
            {"bar_open_time_ms": 900000, "price": 12},
        ]}],
    }
    case = _analyze_case(example)
    assert [m["bar_shift"] for m in case["anchor_changes"]] == [1, 1]
    assert [m["price_changed"] for m in case["anchor_changes"]] == [False, True]
    later = {**case, "signal_id": "test-2", "window_start_ms": 1200000, "window_end_ms": 1500000}
    groups = _overlapping_windows([later, case])
    assert len(groups) == 2
    assert groups[0]["signal_ids"] == ["test-1"]
    assert groups[1]["signal_ids"] == ["test-2"]


def test_pivot_provenance_distinguishes_valid_pivot_from_nonlocal_wick():
    from geometry_feedback_learning_report import _pivot_provenance

    highs = [2, 3, 4, 9, 2, 2, 2, 10, 2, 1, 2]
    bars = [{"open_time_ms": i * 300000, "high": price, "low": 0.5,
             "open": 1, "close": 1} for i, price in enumerate(highs)]
    base = {
        "frozen_bars": bars,
        "original_boundaries": [{"boundary_id": "upper", "kind": "ray", "anchors": [
            {"bar_open_time_ms": 2 * 300000, "price": 4},
            {"bar_open_time_ms": 8 * 300000, "price": 2},
        ]}],
        "corrected_boundaries": [{"boundary_id": "upper", "kind": "ray", "anchors": [
            {"bar_open_time_ms": 3 * 300000, "price": 9},
            {"bar_open_time_ms": 6 * 300000, "price": 2},
        ]}],
    }
    report, = _pivot_provenance(base)
    first, second = report["anchors"]
    assert first["local_3x3"] and first["in_scanner_pivots"]
    assert first["status"] == "IN_SCANNER_PIVOT_SET"
    assert second["price_on_wick"] is True
    assert not second["local_3x3"] and not second["in_scanner_pivots"]
    assert second["status"] == "NOT_STRICT_3X3_EXTREMUM"
    assert {-3, 1}.issubset(set(second["blocking_neighbor_bar_offsets"]))
    assert report["first_unmatched_stage"] == "PIVOT_IDENTIFICATION"
    assert report["generated_as_candidate"] is None

    # Both edited wick anchors may be confirmed pivots, yet their pair may
    # still fail generator requirements (minimum anchor span).
    base["corrected_boundaries"][0]["anchors"][1] = {
        "bar_open_time_ms": 7 * 300000, "price": 10,
    }
    generated, = _pivot_provenance(base)
    assert all(a["in_scanner_pivots"] for a in generated["anchors"])
    assert generated["first_unmatched_stage"] == "CANDIDATE_GENERATION"
    assert generated["generated_as_candidate"] is False


def test_pivot_provenance_does_not_pretend_to_confirm_edge_or_non_wick():
    from geometry_feedback_learning_report import _pivot_provenance

    highs = [2, 3, 4, 9, 2, 2, 2, 10, 2, 1, 2]
    bars = [{"open_time_ms": i * 300000, "high": price, "low": 0.5}
            for i, price in enumerate(highs)]
    example = {
        "frozen_bars": bars,
        "original_boundaries": [{"boundary_id": "upper", "kind": "ray", "anchors": [
            {"bar_open_time_ms": 0, "price": 2},
            {"bar_open_time_ms": 5 * 300000, "price": 2},
        ]}],
        "corrected_boundaries": [{"boundary_id": "upper", "kind": "ray", "anchors": [
            {"bar_open_time_ms": 1 * 300000, "price": 3},
            {"bar_open_time_ms": 7 * 300000, "price": 9},
        ]}],
    }
    report, = _pivot_provenance(example)
    left, right = report["anchors"]
    assert left["status"] == "NOT_YET_CONFIRMABLE_3X3_AT_SNAPSHOT"
    assert right["status"] == "NOT_ON_CANDLE_WICK"
    assert right["in_scanner_pivots"] is False
    assert report["first_unmatched_stage"] == "PIVOT_IDENTIFICATION"

def test_retrospective_pivot_reports_cannot_leak_future_3x3_confirmation(monkeypatch):
    """Owner edits can be right at review time without being knowable at signal time."""
    from geometry_feedback_learning_report import _pivot_provenance

    highs = [2, 3, 4, 9, 2, 2, 2, 10, 2, 1, 2, 3, 2, 2, 2]
    bars = [
        {"open_time_ms": i * 300_000, "high": float(price),
         "low": 0.5, "open": 1.0, "close": 1.0}
        for i, price in enumerate(highs)
    ]
    example = {
        "signal_id": "source-original:" + "7" * 24,
        "review_id": "review-future-7",
        "symbol": "TESTUSDT",
        "timeframe": "5",
        "pattern": "Falling Wedge",
        "label": "GEOMETRY_CORRECTED",
        "split": "UNASSIGNED_REQUIRES_GROUPED_HOLDOUT",
        "review_context": "RETROSPECTIVE_CLOSED_BARS",
        "review_as_of_ms": bars[-1]["open_time_ms"],
        "bars_sha256": "test-bars-sha",
        "source_revision_sha256": "test-revision",
        "frozen_bars": bars[:9],
        "review_bars": bars,
        "original_boundaries": [{
            "boundary_id": "upper", "kind": "ray",
            "anchors": [
                {"bar_open_time_ms": bars[3]["open_time_ms"], "price": 9.0},
                {"bar_open_time_ms": bars[4]["open_time_ms"], "price": 2.0},
            ],
        }],
        "corrected_boundaries": [{
            "boundary_id": "upper", "kind": "ray",
            "anchors": [
                {"bar_open_time_ms": bars[7]["open_time_ms"], "price": 10.0},
                {"bar_open_time_ms": bars[11]["open_time_ms"], "price": 3.0},
            ],
        }],
    }
    (review,) = _pivot_provenance(example)
    (source,) = _pivot_provenance(example, source_time_only=True)
    assert all(a["status"] == "IN_SCANNER_PIVOT_SET"
               for a in review["anchors"])
    assert source["anchors"][0]["status"] == "NOT_YET_CONFIRMABLE_3X3_AT_SNAPSHOT"
    assert source["anchors"][1]["status"] == "AFTER_SOURCE_CUTOFF"
    assert source["anchors"][1]["candle_index"] is None
    assert source["first_unmatched_stage"] == "NOT_KNOWABLE_AT_SOURCE_TIME"
    assert source["generated_as_candidate"] is None

    monkeypatch.setattr(
        "geometry_feedback_learning_report.reviewed_example",
        lambda signal_id, **kwargs: example,
    )
    report = build_geometry_learning_report([example["signal_id"]])
    (case,) = report["cases"]
    assert case["review_context"] == "RETROSPECTIVE_CLOSED_BARS"
    assert case["pivot_provenance"] == [review]
    assert case["source_time_pivot_provenance"] == [source]
    assert report["detector_training"] == "NOT_RUN"
    assert report["detector_acceptance"] == "NOT_EVALUATED"


def test_directional_review_handle_is_not_a_scanner_pivot():
    from copy import deepcopy
    from geometry_feedback_learning_report import _pivot_provenance
    from tests.test_geometry_feedback_store import _source

    source = _source()
    source["boundaries"][0]["kind"] = "horizontal-ray"
    source["boundaries"][0]["anchors"] = source["boundaries"][0]["anchors"][:1]
    example = {
        "signal_id": source["signal_id"], "review_id": "review-only",
        "symbol": source["symbol"], "timeframe": source["timeframe"],
        "pattern": "Ascending Triangle", "label": "GEOMETRY_CORRECTED",
        "source_revision_sha256": "revision", "bars_sha256": "bars",
        "frozen_bars": source["bars"], "original_boundaries": source["boundaries"],
        "corrected_boundaries": deepcopy(source["boundaries"]),
    }
    upper = example["corrected_boundaries"][0]
    upper["kind"] = "ray"
    upper["anchors"].append({"bar_open_time_ms": 601000, "price": 13})
    with pytest.raises(GeometryLearningReportError, match="unchanged_corrected_geometry"):
        _analyze_case(example)
    upper["anchors"][1]["price"] = 14
    moves = _analyze_case(example)["anchor_changes"]
    assert len(moves) == 1
    assert moves[0]["anchor_number"] == 2
    assert moves[0]["baseline_anchor"] == "REVIEW_ONLY"
    assert moves[0]["bar_shift"] == 0
    assert moves[0]["price_changed"] is True
    assert _pivot_provenance(example) == [{
        "boundary_id": "upper", "diagnosis": "REVIEW_ONLY_HORIZONTAL_RAY_REPRESENTATION",
    }]
    assert _pivot_provenance(example, source_time_only=True) == _pivot_provenance(example)


def test_virtual_handle_slide_does_not_inflate_mixed_review_report():
    from copy import deepcopy
    from tests.test_geometry_feedback_store import _source

    source = _source()
    upper = source["boundaries"][0]
    upper["kind"] = "horizontal-ray"
    upper["anchors"] = upper["anchors"][:1]
    corrected = deepcopy(source["boundaries"])
    corrected[0]["kind"] = "ray"
    corrected[0]["anchors"].append({"bar_open_time_ms": 301000, "price": 13})
    example = {
        "signal_id": source["signal_id"], "review_id": "review-slide",
        "symbol": source["symbol"], "timeframe": source["timeframe"],
        "pattern": "Ascending Triangle", "label": "GEOMETRY_CORRECTED",
        "source_revision_sha256": "revision", "bars_sha256": "bars",
        "frozen_bars": source["bars"], "original_boundaries": source["boundaries"],
        "corrected_boundaries": corrected,
    }
    with pytest.raises(GeometryLearningReportError, match="unchanged_corrected_geometry"):
        _analyze_case(example)
    corrected[1]["anchors"][0]["price"] = 9.5
    moves = _analyze_case(example)["anchor_changes"]
    assert len(moves) == 1
    assert moves[0]["boundary_id"] == "lower"
    assert moves[0]["bar_shift"] == 0
    assert moves[0]["price_changed"] is True
