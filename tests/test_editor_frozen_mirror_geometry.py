"""Frozen exact-identity Editor source geometry regressions. No runtime."""
import json
import tempfile
import unittest
from pathlib import Path

from signal_archive import record_original_signal, load_frozen_signal_geometry
from signal_geometry_snapshot import validate_snapshot
from signal_mirror_geometry_producer import build_mirror_geometry_snapshot


def frozen_event():
    return {
        "symbol": "ALCHUSDT",
        "timeframe": "5",
        "level_id": "lvl-source-1",
        "source": "swing_zone", "pattern": None,
        "event_kind": "breakout", "retest_confirmed": False,
        "candles": [
            {"open_time_ms": 1000, "open": 10.0, "high": 11.0, "low": 9.0, "close": 10.0},
            {"open_time_ms": 301000, "open": 10.0, "high": 11.0, "low": 9.0, "close": 10.0},
        ],
        "levels": [{
            "level_id": "lvl-source-1",
            "selected": True,
            "source": "swing_zone", "pattern": None,
            "anchors": [[1000, 10.0]],
            "boundary": {
                "anchor_time_ms": 1000, "anchor_price": 10.0,
                "slope_per_ms": 0.0, "as_of_time_ms": 301000,
            },
        }],
    }


class MirrorFrozenGeometryTests(unittest.TestCase):
    def test_exact_mirror_level_produces_one_locked_source_boundary(self):
        snap = build_mirror_geometry_snapshot("mirror-origin:abc", frozen_event())
        self.assertIsNotNone(snap)
        self.assertEqual(snap["signal_id"], "mirror-origin:abc")
        self.assertEqual(snap["boundaries"][0]["kind"], "horizontal-ray")
        self.assertEqual(snap["mirror_origin"], {
            "level_id": "lvl-source-1", "source": "swing_zone",
            "pattern": None, "retest_confirmed": False,
        })
        self.assertEqual(snap["boundaries"][0]["anchors"], [
            {"bar_open_time_ms": 1000, "price": 10.0},
        ])
        with tempfile.TemporaryDirectory() as root:
            self.assertTrue(record_original_signal(
                "mirror-origin:abc", symbol="ALCHUSDT", timeframe="5",
                pattern="MIRROR", text="source", image_bytes=b"image",
                directory=root, geometry_snapshot=snap,
            ))
            self.assertEqual(
                load_frozen_signal_geometry("mirror-origin:abc", directory=root),
                snap,
            )
            self.assertIsNone(load_frozen_signal_geometry("mirror-origin:other", directory=root))
            data = next(Path(root).glob("*.geometry.json"))
            data.write_text(json.dumps({"tampered": True}))
            self.assertIsNone(load_frozen_signal_geometry("mirror-origin:abc", directory=root))

    def test_real_swing_level_event_produces_editable_exact_frozen_source(self):
        from mirror_scanner import _frozen_event_chart
        from mirror_levels.levels import LevelRegistry, SOURCE_SWING_ZONE, horizontal_level

        step = 300_000
        source = horizontal_level(
            symbol="MMTUSDT", timeframe="5", source=SOURCE_SWING_ZONE,
            pattern=None, side="upper", price=0.23,
            anchor_time_ms=2 * step, confirmed_at_ms=5 * step,
        )
        registry = LevelRegistry()
        registry.add(source)
        rows = [
            {"open_time_ms": i * step, "close_time_ms": (i + 1) * step,
             "open": 0.225, "high": 0.24, "low": 0.22, "close": 0.23}
            for i in range(16)
        ]
        frozen = _frozen_event_chart(
            "MMTUSDT", "5", rows, registry, source.level_id,
            {"sources": [], "naked_retest": {
                "breakout": {"open_time_ms": 15 * step, "close": 0.23}}},
            "breakout",
        )
        identifier = "mirror-origin:" + "f" * 24
        snapshot = build_mirror_geometry_snapshot(identifier, frozen)
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot["signal_id"], identifier)
        self.assertEqual(snapshot["boundaries"], [{
            "boundary_id": source.level_id, "kind": "horizontal-ray",
            "anchors": [{"bar_open_time_ms": 2 * step, "price": 0.23}],
        }])

    def test_horizontal_pattern_boundary_remains_pattern_and_conflict_refuses_snapshot(self):
        event = frozen_event()
        event.update(source="pattern_boundary", pattern="Rising Wedge")
        event["levels"][0].update(source="pattern_boundary", pattern="Rising Wedge")
        snap = build_mirror_geometry_snapshot("mirror-origin:abc", event)
        self.assertEqual(snap["mirror_origin"]["source"], "pattern_boundary")
        self.assertEqual(snap["mirror_origin"]["pattern"], "Rising Wedge")
        event["levels"][0]["source"] = "swing_zone"
        self.assertIsNone(build_mirror_geometry_snapshot("mirror-origin:abc", event))
        snap["mirror_origin"]["level_id"] = "foreign"
        with self.assertRaises(ValueError):
            validate_snapshot(snap, candidate_id="mirror-origin:abc",
                              symbol="ALCHUSDT", timeframe="5")

    def test_image_only_mirror_archive_is_not_a_frozen_editor_source(self):
        # The delivery archive can succeed with PNG-only evidence. That must
        # never be treated as a valid exact-geometry Editor deep link.
        with tempfile.TemporaryDirectory() as root:
            self.assertTrue(record_original_signal(
                "mirror-origin:image-only", symbol="ALCHUSDT", timeframe="5",
                pattern="MIRROR", text="source", image_bytes=b"image",
                directory=root, geometry_snapshot=None,
            ))
            self.assertIsNone(load_frozen_signal_geometry(
                "mirror-origin:image-only", directory=root,
            ))

    def test_invalid_or_outside_window_source_never_reconstructed(self):
        event = frozen_event()
        event["levels"][0]["anchors"] = [[-1000, 10.0]]
        self.assertIsNone(build_mirror_geometry_snapshot("mirror-origin:abc", event))
        event["levels"][0]["anchors"] = [[1000, 10.0]]
        event["levels"][0]["boundary"]["slope_per_ms"] = 0.001
        self.assertIsNone(build_mirror_geometry_snapshot("mirror-origin:abc", event))

    def test_snapshot_rejects_foreign_identity_and_bad_ohlc(self):
        snap = build_mirror_geometry_snapshot("mirror-origin:abc", frozen_event())
        with self.assertRaises(ValueError):
            validate_snapshot(snap, candidate_id="mirror-origin:other",
                              symbol="ALCHUSDT", timeframe="5")
        snap["bars"][0]["high"] = 1
        with self.assertRaises(ValueError):
            validate_snapshot(snap, candidate_id="mirror-origin:abc",
                              symbol="ALCHUSDT", timeframe="5")


if __name__ == "__main__":
    unittest.main()
