from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

import signal_archive

PNG_A = b"\x89PNG-A" + b"a" * 64
PNG_B = b"\x89PNG-B" + b"b" * 64


def _photo_response(file_id="FILE-ID-1", message_id=77):
    return {"ok": True, "result": {"message_id": message_id, "photo": [
        {"file_id": "small", "width": 90}, {"file_id": file_id, "width": 1280},
    ]}}


class SignalArchiveTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def _record(self, candidate_id="cand-1", image=PNG_A, **kwargs):
        defaults = dict(symbol="ENAUSDT", timeframe="5", pattern="Falling Wedge",
                        text="Сканер: ENAUSDT", photo_response=_photo_response(),
                        sent_at_ms=1_792_000_000_000, directory=self.dir)
        defaults.update(kwargs)
        return signal_archive.record_original_signal(candidate_id, image_bytes=image, **defaults)

    def test_round_trip_keeps_exact_bytes_text_time_and_largest_file_id(self):
        self.assertTrue(self._record())
        original = signal_archive.load_original_signal(["cand-1"], directory=self.dir)
        self.assertEqual(Path(original["image_path"]).read_bytes(), PNG_A)
        self.assertEqual(original["text"], "Сканер: ENAUSDT")
        self.assertEqual(original["sent_at_ms"], 1_792_000_000_000)
        self.assertEqual(original["photo_file_id"], "FILE-ID-1")
        self.assertEqual(original["photo_message_id"], 77)
        self.assertEqual(original["image_sha256"], hashlib.sha256(PNG_A).hexdigest())

    def test_first_record_wins_and_is_never_replaced(self):
        self.assertTrue(self._record(image=PNG_A, text="first"))
        self.assertTrue(self._record(image=PNG_B, text="second", sent_at_ms=1_793_000_000_000))
        original = signal_archive.load_original_signal(["cand-1"], directory=self.dir)
        self.assertEqual(original["text"], "first")
        self.assertEqual(Path(original["image_path"]).read_bytes(), PNG_A)

    def test_exact_source_reuses_inode_but_preserves_independent_geometry_and_metadata(self):
        from signal_geometry_producer import build_wedge_geometry_snapshot
        from tests.test_signal_geometry_producer import Candles, GEOMETRY

        source = build_wedge_geometry_snapshot(
            "source", "BTCUSDT", "5", GEOMETRY, Candles(), now_ms=602000,
        )
        self.assertIsNotNone(source)
        duplicate = {**source, "signal_id": "candidate"}
        self.assertTrue(self._record(
            "source", symbol="BTCUSDT", text="original", geometry_snapshot=source,
        ))
        self.assertTrue(self._record(
            "candidate", symbol="BTCUSDT", text="candidate", geometry_snapshot=duplicate,
            reuse_image_from="source", source_formation_ids=["source"],
        ))
        first = signal_archive.load_original_signal(["source"], directory=self.dir)
        second = signal_archive.load_original_signal(["candidate"], directory=self.dir)
        first_path, second_path = Path(first["image_path"]), Path(second["image_path"])
        self.assertNotEqual(first_path, second_path)
        self.assertTrue(first_path.samefile(second_path))
        self.assertEqual(second["source_formation_ids"], ["source"])
        self.assertEqual((first["text"], second["text"]), ("original", "candidate"))
        self.assertEqual(signal_archive.load_frozen_signal_geometry("source", directory=self.dir), source)
        self.assertEqual(signal_archive.load_frozen_signal_geometry("candidate", directory=self.dir), duplicate)
        self.assertTrue(self._record("candidate", image=PNG_B, text="retry"))
        self.assertEqual(first_path.read_bytes(), PNG_A)
        self.assertEqual(second_path.read_bytes(), PNG_A)
        # Losing one directory entry does not remove the other.
        second_path.unlink()
        self.assertEqual(first_path.read_bytes(), PNG_A)
        self.assertIsNone(signal_archive.load_original_signal(["candidate"], directory=self.dir))

    def test_wrong_bytes_missing_or_corrupt_source_fall_back_to_independent_copy(self):
        self.assertTrue(self._record("source", image=PNG_A))
        first = signal_archive.load_original_signal(["source"], directory=self.dir)
        source_path = Path(first["image_path"])
        for identity, reuse in (("mismatch", "source"), ("missing", "unknown")):
            with self.subTest(identity=identity):
                self.assertTrue(self._record(identity, image=PNG_B, reuse_image_from=reuse))
                original = signal_archive.load_original_signal([identity], directory=self.dir)
                path = Path(original["image_path"])
                self.assertEqual(path.read_bytes(), PNG_B)
                self.assertFalse(path.samefile(source_path))
        source_path.write_bytes(PNG_B)
        self.assertTrue(self._record("corrupt", image=PNG_A, reuse_image_from="source"))
        new = signal_archive.load_original_signal(["corrupt"], directory=self.dir)
        self.assertEqual(Path(new["image_path"]).read_bytes(), PNG_A)
        self.assertFalse(Path(new["image_path"]).samefile(source_path))
        self.assertIsNone(signal_archive.load_original_signal(["source"], directory=self.dir))

    def test_link_failure_falls_back_without_modifying_source(self):
        self.assertTrue(self._record("source"))
        original = signal_archive.load_original_signal(["source"], directory=self.dir)
        with patch.object(signal_archive.os, "link", side_effect=OSError("unsupported")):
            self.assertTrue(self._record("candidate", reuse_image_from="source"))
        duplicate = signal_archive.load_original_signal(["candidate"], directory=self.dir)
        self.assertEqual(Path(duplicate["image_path"]).read_bytes(), PNG_A)
        self.assertFalse(Path(duplicate["image_path"]).samefile(original["image_path"]))
        self.assertEqual(Path(original["image_path"]).read_bytes(), PNG_A)

    def test_shared_corruption_fails_closed_for_each_logical_id(self):
        self.assertTrue(self._record("source"))
        self.assertTrue(self._record("candidate", reuse_image_from="source"))
        first = signal_archive.load_original_signal(["source"], directory=self.dir)
        Path(first["image_path"]).write_bytes(PNG_B)
        for identity in ("source", "candidate"):
            self.assertIsNone(signal_archive.load_original_signal([identity], directory=self.dir))

    def test_regular_copy_backup_restores_each_id_without_preserving_hardlinks(self):
        source = self.dir / "active"
        backup = self.dir / "restored"
        self.assertTrue(self._record("source", directory=source))
        self.assertTrue(self._record("candidate", directory=source, reuse_image_from="source"))
        shutil.copytree(source, backup)
        for identity in ("source", "candidate"):
            original = signal_archive.load_original_signal([identity], directory=backup)
            self.assertIsNotNone(original)
            self.assertEqual(Path(original["image_path"]).read_bytes(), PNG_A)

    def test_reuse_never_links_across_archive_roots(self):
        other = self.dir / "legacy"
        self.assertTrue(self._record("source", directory=other))
        self.assertTrue(self._record("candidate", reuse_image_from="source"))
        first = signal_archive.load_original_signal(["source"], directory=other)
        second = signal_archive.load_original_signal(["candidate"], directory=self.dir)
        self.assertFalse(Path(first["image_path"]).samefile(second["image_path"]))

    def test_concurrent_same_key_keeps_one_consistent_original(self):
        barrier = Barrier(2)

        def write(image, text):
            barrier.wait(timeout=5)
            return self._record("same", image=image, text=text)

        with ThreadPoolExecutor(max_workers=2) as pool:
            one = pool.submit(write, PNG_A, "first")
            two = pool.submit(write, PNG_B, "second")
            self.assertTrue(one.result(timeout=5))
            self.assertTrue(two.result(timeout=5))
        original = signal_archive.load_original_signal(["same"], directory=self.dir)
        self.assertIsNotNone(original)
        self.assertEqual(Path(original["image_path"]).read_bytes(),
                         {"first": PNG_A, "second": PNG_B}[original["text"]])
        self.assertEqual(list(self.dir.glob(".archive-tmp-*")), [])

    def test_several_signals_of_one_ticker_are_distinguished_by_exact_candidate_id(self):
        self._record("cand-old", image=PNG_A, text="old signal")
        self._record("cand-new", image=PNG_B, text="new signal")
        old = signal_archive.load_original_signal(["cand-old"], directory=self.dir)
        new = signal_archive.load_original_signal(["cand-new"], directory=self.dir)
        self.assertEqual((old["text"], new["text"]), ("old signal", "new signal"))
        self.assertEqual(Path(old["image_path"]).read_bytes(), PNG_A)
        self.assertEqual(Path(new["image_path"]).read_bytes(), PNG_B)

    def test_unknown_candidate_returns_none_even_if_same_ticker_is_archived(self):
        self._record("cand-1")
        self.assertIsNone(signal_archive.load_original_signal(["cand-other"], directory=self.dir))
        self.assertIsNone(signal_archive.load_original_signal([], directory=self.dir))
        self.assertIsNone(signal_archive.load_original_signal(["", None], directory=self.dir))

    def test_box_handoff_is_found_through_the_plan_id_only(self):
        self._record("box-plan-1", pattern="Ikigai Box")
        self.assertIsNone(signal_archive.load_original_signal(["robot-1"], directory=self.dir))
        original = signal_archive.load_original_signal(["robot-1", "box-plan-1"], directory=self.dir)
        self.assertEqual(original["candidate_id"], "box-plan-1")

    def test_tampered_or_missing_image_is_treated_as_not_archived(self):
        self._record()
        image = next(self.dir.glob("*.png"))
        image.write_bytes(b"tampered")
        self.assertIsNone(signal_archive.load_original_signal(["cand-1"], directory=self.dir))
        image.unlink()
        self.assertIsNone(signal_archive.load_original_signal(["cand-1"], directory=self.dir))

    def test_foreign_or_corrupt_metadata_is_rejected(self):
        self._record()
        meta_path = next(self.dir.glob("*.json"))
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["candidate_id"] = "somebody-else"
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        self.assertIsNone(signal_archive.load_original_signal(["cand-1"], directory=self.dir))
        meta_path.write_text("{not json", encoding="utf-8")
        self.assertIsNone(signal_archive.load_original_signal(["cand-1"], directory=self.dir))

    def test_unsafe_candidate_id_cannot_escape_the_archive_directory(self):
        self.assertTrue(self._record("../../evil"))
        for path in self.dir.rglob("*"):
            self.assertEqual(path.parent, self.dir)
        self.assertEqual(len(list(self.dir.glob("*.json"))), 1)

    def test_invalid_input_stores_nothing_and_never_raises(self):
        self.assertFalse(self._record(""))
        self.assertFalse(self._record("cand-1", image=b""))
        self.assertFalse(self._record("cand-1", image=None))
        self.assertEqual(list(self.dir.glob("*")), [])

    def test_storage_failure_is_swallowed_so_signal_delivery_is_unaffected(self):
        with patch.object(signal_archive.os, "replace", side_effect=OSError("disk full")):
            self.assertFalse(self._record())
        self.assertIsNone(signal_archive.load_original_signal(["cand-1"], directory=self.dir))

    def test_failed_photo_response_stores_no_file_id(self):
        self._record(photo_response={"ok": False})
        original = signal_archive.load_original_signal(["cand-1"], directory=self.dir)
        self.assertIsNone(original["photo_file_id"])
        self.assertIsNone(original["photo_message_id"])

    def test_directory_can_be_overridden_by_environment(self):
        with patch.dict("os.environ", {signal_archive.ARCHIVE_ENV: str(self.dir)}):
            self.assertEqual(signal_archive.archive_dir(), self.dir)
            self.assertTrue(signal_archive.record_original_signal(
                "cand-env", symbol="X", timeframe="1", pattern="p", text="t", image_bytes=PNG_A))
            self.assertIsNotNone(signal_archive.load_original_signal(["cand-env"]))


    def test_systemd_state_directory_stores_new_signals_outside_release_checkout(self):
        state = self.dir / "systemd-state"
        with patch.dict("os.environ", {
            signal_archive.ARCHIVE_ENV: "", signal_archive.SYSTEMD_STATE_ENV: str(state),
        }):
            self.assertEqual(signal_archive.archive_dir(), state / "signal_archive")
            self.assertTrue(self._record("cand-state", directory=None))
            original = signal_archive.load_original_signal(["cand-state"])
            self.assertEqual(Path(original["image_path"]).parent, state / "signal_archive")
            self.assertEqual(original["text"], "Сканер: ENAUSDT")

    def test_legacy_original_and_geometry_survive_systemd_storage_switch(self):
        from signal_geometry_producer import build_wedge_geometry_snapshot
        from tests.test_signal_geometry_producer import Candles, GEOMETRY

        legacy = self.dir / "old-release-archive"
        state = self.dir / "systemd-state"
        frozen = build_wedge_geometry_snapshot(
            "cand-legacy", "BTCUSDT", "5", GEOMETRY, Candles(), now_ms=602000,
        )
        self.assertIsNotNone(frozen)
        with patch.object(signal_archive, "_DEFAULT_DIR", legacy):
            self.assertTrue(self._record(
                "cand-legacy", directory=legacy, symbol="BTCUSDT",
                text="original", geometry_snapshot=frozen,
            ))
            with patch.dict("os.environ", {
                signal_archive.ARCHIVE_ENV: "", signal_archive.SYSTEMD_STATE_ENV: str(state),
            }):
                original = signal_archive.load_original_signal(["cand-legacy"])
                self.assertEqual(original["text"], "original")
                self.assertEqual(
                    signal_archive.load_frozen_signal_geometry("cand-legacy"), frozen,
                )
                # Recording the same ID after migration must not replace the old original.
                self.assertTrue(self._record(
                    "cand-legacy", directory=None, symbol="BTCUSDT",
                    text="replacement", image=PNG_B,
                ))
                self.assertFalse((state / "signal_archive").exists())
                self.assertTrue(self._record("cand-new", directory=None))
                self.assertIsNotNone(signal_archive.load_original_signal(["cand-new"]))
                self.assertEqual(
                    signal_archive.load_original_signal(["cand-legacy"])["text"], "original",
                )

    def test_legacy_source_over_budget_rejects_before_reading_any_metadata(self):
        second = self.dir / "legacy"
        second.mkdir()
        (self.dir / "one.json").write_text("{}", encoding="utf-8")
        (second / "two.json").write_text("{}", encoding="utf-8")
        (second / "three.json").write_text("{}", encoding="utf-8")
        original = {
            "symbol": "ENAUSDT", "timeframe": "5", "pattern": "Ikigai Box",
            "text": "source", "image_sha256": "a" * 64, "sent_at_ms": 1000,
        }
        with patch.object(signal_archive, "_read_roots", return_value=(self.dir, second)), \
                patch.object(signal_archive, "LEGACY_SOURCE_MAX_RECORDS", 2), \
                patch.object(Path, "read_text", side_effect=AssertionError("metadata read")):
            self.assertIsNone(signal_archive.find_unique_legacy_frozen_source_id(original))

    def test_legacy_source_at_budget_still_checks_metadata_and_excludes_geometry(self):
        source_id = "source-original:" + "a" * 24
        original = {
            "symbol": "ENAUSDT", "timeframe": "5", "pattern": "Ikigai Box",
            "text": "source", "image_sha256": "a" * 64, "sent_at_ms": 1000,
        }
        path = self.dir / (signal_archive._key(source_id) + ".json")
        path.write_text(json.dumps({**original, "candidate_id": source_id}), encoding="utf-8")
        (self.dir / "ignored.geometry.json").write_text("{}", encoding="utf-8")
        frozen = {"signal_id": source_id, "symbol": "ENAUSDT", "timeframe": "5"}
        with patch.object(signal_archive, "_read_roots", return_value=(self.dir,)), \
                patch.object(signal_archive, "LEGACY_SOURCE_MAX_RECORDS", 1), \
                patch.object(signal_archive, "load_original_signal", return_value=original), \
                patch.object(signal_archive, "load_frozen_signal_geometry", return_value=frozen):
            self.assertEqual(signal_archive.find_unique_legacy_frozen_source_id(original), source_id)

    def test_offline_legacy_recovery_preserves_live_budget_and_snapshot(self):
        from signal_geometry_producer import build_wedge_geometry_snapshot
        from tests.test_signal_geometry_producer import Candles, GEOMETRY
        from tools.resolve_legacy_archive_source import resolve_snapshot

        source_id = "source-original:" + "a" * 24
        frozen = build_wedge_geometry_snapshot(
            source_id, "BTCUSDT", "5", GEOMETRY, Candles(), now_ms=602000,
        )
        self.assertIsNotNone(frozen)
        self.assertTrue(self._record(source_id, symbol="BTCUSDT", text="original",
                                     geometry_snapshot=frozen))
        self.assertTrue(self._record("candidate", symbol="BTCUSDT", text="original",
                                     sent_at_ms=1_792_000_000_001))
        original = signal_archive.load_original_signal(["candidate"], directory=self.dir)
        before = {p.name: p.read_bytes() for p in self.dir.iterdir() if p.is_file()}
        with patch.object(signal_archive, "_read_roots", return_value=(self.dir,)), \
                patch.object(signal_archive, "LEGACY_SOURCE_MAX_RECORDS", 1):
            self.assertIsNone(signal_archive.find_unique_legacy_frozen_source_id(original))
            self.assertEqual(resolve_snapshot((self.dir,), "candidate", 2),
                             {"status": "MATCH_ON_SUPPLIED_SNAPSHOT",
                              "candidate_id": "candidate", "source_id": source_id})
            self.assertEqual(resolve_snapshot((self.dir,), "candidate", 1),
                             {"status": "UNRESOLVED"})
            self.assertIsNone(signal_archive.find_unique_legacy_frozen_source_id(original))
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.dir.iterdir() if p.is_file()})
        self.assertEqual(resolve_snapshot((self.dir, self.dir / "missing"), "candidate", 10),
                         {"status": "UNRESOLVED"})

        second_id = "source-original:" + "b" * 24
        self.assertTrue(self._record(second_id, symbol="BTCUSDT", text="original",
                                     geometry_snapshot={**frozen, "signal_id": second_id}))
        self.assertEqual(resolve_snapshot((self.dir,), "candidate", 3),
                         {"status": "UNRESOLVED"})

    def test_offline_legacy_recovery_never_overrides_explicit_source(self):
        from tools.resolve_legacy_archive_source import resolve_snapshot
        self.assertTrue(self._record("candidate", source_formation_ids=["source-original:" + "a" * 24]))
        self.assertEqual(resolve_snapshot((self.dir,), "candidate", 5),
                         {"status": "EXPLICIT_SOURCE_PRESENT"})


if __name__ == "__main__":
    unittest.main()
