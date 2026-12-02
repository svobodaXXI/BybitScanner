from pathlib import Path
import sys
import tempfile
from types import ModuleType
import unittest
from unittest.mock import patch

from terminal.domain.models import Symbol, TradingAccountId
from terminal.persistence.sqlite_store import RobotCandidateRecord

_previous_config = sys.modules.get("config")
sys.modules["config"] = ModuleType("config")
try:
    import telegram_monitoring as monitoring
finally:
    if _previous_config is None:
        sys.modules.pop("config", None)
    else:
        sys.modules["config"] = _previous_config

import signal_archive

PNG = b"\x89PNG-original" + b"x" * 80
SENT_AT_MS = 1_792_337_000_000  # 2026-10-18 15:23:20 UTC


def _record(candidate_id="cand-ena", *, symbol="ENAUSDT", status="APPROVED", snapshot=None):
    return RobotCandidateRecord(
        candidate_id=candidate_id,
        trading_account_id=TradingAccountId("paper"),
        symbol=Symbol(symbol),
        status=status,
        signal_snapshot=snapshot if snapshot is not None else
        {"symbol": symbol, "pattern": "Falling Wedge", "quality": "B Setup"},
        snapshot_sha256="deadbeef" * 8,
        robot_state={"phase": "WAITING_RETEST", "pattern": "Falling Wedge", "direction": "LONG"},
        state_revision=1, approved_at_ms=1, updated_at_ms=2,
    )


class SignalRepostTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        env = patch.dict("os.environ", {signal_archive.ARCHIVE_ENV: str(self.dir)})
        env.start()
        self.addCleanup(env.stop)
        for key, value in (("TELEGRAM_CHAT_ID", "123"), ("TELEGRAM_TOKEN", "test")):
            fixture = patch.object(monitoring.config, key, value, create=True)
            fixture.start()
            self.addCleanup(fixture.stop)

    def _archive(self, candidate_id="cand-ena", *, text="Сканер: ENAUSDT\nПаттерн", image=PNG,
                 file_id="FILE-ID", sent_at_ms=SENT_AT_MS, symbol="ENAUSDT", timeframe="5",
                 source_formation_ids=None, geometry_snapshot=None):
        response = {"ok": True, "result": {"message_id": 5, "photo": [{"file_id": file_id}]}}
        self.assertTrue(signal_archive.record_original_signal(
            candidate_id, symbol=symbol, timeframe=timeframe, pattern="Falling Wedge",
            text=text, image_bytes=image, photo_response=response, sent_at_ms=sent_at_ms,
            source_formation_ids=source_formation_ids, geometry_snapshot=geometry_snapshot))

    def _press(self, records):
        with patch("telegram_monitoring._robot_store") as store:
            store.return_value.__enter__.return_value.load_robot_candidates.return_value = tuple(records)
            for record in records[:1]:
                token = monitoring._candidate_callback_token(record.candidate_id)
            monitoring._send_source_signal_card(123, token)

    # --- archived original -------------------------------------------------
    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring.telegram_bot.send_photo")
    @patch("telegram_monitoring.telegram_bot.send_photo_by_file_id")
    def test_reposts_original_with_mark_time_and_text_via_file_id(self, by_id, by_path, text):
        self._archive()
        by_id.return_value = {"ok": True}
        self._press([_record()])
        by_id.assert_called_once()
        args, kwargs = by_id.call_args
        self.assertEqual(args[1:3], (123, "FILE-ID"))
        caption = kwargs["caption"]
        self.assertTrue(caption.startswith("🔁 ДУБЛИРОВАНИЕ"))
        self.assertIn("18.10.2026 15:23:20 UTC", caption)
        self.assertIn("Сканер: ENAUSDT\nПаттерн", caption)
        by_path.assert_not_called()
        text.assert_not_called()

    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring.telegram_bot.send_photo_by_file_id")
    def test_duplicate_editor_links_to_same_immutable_source_as_original(self, by_id, text):
        from urllib.parse import parse_qs, urlsplit
        from signal_geometry_producer import build_wedge_geometry_snapshot
        from tests.test_signal_geometry_producer import Candles, GEOMETRY

        source_id = "source-original:" + "a" * 24
        frozen = build_wedge_geometry_snapshot(
            source_id, "ENAUSDT", "5", GEOMETRY, Candles(), now_ms=602000,
        )
        self.assertIsNotNone(frozen)
        self._archive(source_id, geometry_snapshot=frozen, file_id="SOURCE-PHOTO")
        # A duplicate with only its candidate PNG still reopens the canonical
        # source Editor rather than an independent candidate review.
        self._archive("cand-ena", source_formation_ids=[source_id])
        by_id.return_value = {"ok": True}
        with patch.dict("os.environ", {
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "https://terminal.example.com",
        }):
            self._press([_record()])
        markup = by_id.call_args.kwargs["reply_markup"]["inline_keyboard"]
        editor = next(b for row in markup for b in row if b["text"] == "✏️ Редактор")
        self.assertEqual(
            parse_qs(urlsplit(editor["web_app"]["url"]).query)["signal_id"], [source_id],
        )
        self.assertEqual(by_id.call_args.args[2], "FILE-ID")
        self.assertEqual(
            monitoring._repost_editor_source_id(signal_archive.load_original_signal(["cand-ena"])),
            source_id,
        )
        text.assert_not_called()

    @patch("telegram_monitoring.telegram_bot.send_photo_by_file_id")
    def test_legacy_mana_duplicate_resolves_unique_verified_frozen_source(self, send):
        from urllib.parse import parse_qs, urlsplit
        from signal_geometry_producer import build_wedge_geometry_snapshot
        from tests.test_signal_geometry_producer import Candles, GEOMETRY

        source_id = "source-original:" + "a" * 24
        frozen = build_wedge_geometry_snapshot(
            source_id, "ENAUSDT", "5", GEOMETRY, Candles(), now_ms=602000,
        )
        self.assertIsNotNone(frozen)
        origin = "origin:ENAUSDT:5:1793539500000:1793535300000"
        source_at = SENT_AT_MS
        self._archive(source_id, geometry_snapshot=frozen, sent_at_ms=source_at)
        self._archive(origin, sent_at_ms=source_at)
        self._archive("cand-ena", sent_at_ms=source_at + 1457)
        before = sorted((p.name, p.read_bytes()) for p in self.dir.iterdir())

        send.return_value = {"ok": True}
        with patch.dict("os.environ", {
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "https://terminal.example.com",
        }):
            self._press([_record()])

        markup = send.call_args.kwargs["reply_markup"]["inline_keyboard"]
        editor = next(b for row in markup for b in row if b["text"] == "✏️ Редактор")
        self.assertEqual(
            parse_qs(urlsplit(editor["web_app"]["url"]).query)["signal_id"],
            [source_id],
        )
        self.assertEqual(
            monitoring._repost_editor_source_id(
                signal_archive.load_original_signal(["cand-ena"])
            ), source_id,
        )
        self.assertEqual(sorted((p.name, p.read_bytes()) for p in self.dir.iterdir()), before)

    def test_legacy_duplicate_ambiguous_frozen_sources_fails_closed(self):
        from signal_geometry_producer import build_wedge_geometry_snapshot
        from tests.test_signal_geometry_producer import Candles, GEOMETRY

        for token in ("b", "c"):
            source_id = "source-original:" + token * 24
            frozen = build_wedge_geometry_snapshot(
                source_id, "ENAUSDT", "5", GEOMETRY, Candles(), now_ms=602000,
            )
            self.assertIsNotNone(frozen)
            self._archive(source_id, geometry_snapshot=frozen)
        self._archive("cand-ena")
        self.assertEqual(
            monitoring._repost_editor_source_id(
                signal_archive.load_original_signal(["cand-ena"])
            ), "cand-ena",
        )

    def test_legacy_uninspected_archive_entry_blocks_uniqueness(self):
        from signal_geometry_producer import build_wedge_geometry_snapshot
        from tests.test_signal_geometry_producer import Candles, GEOMETRY

        source_id = "source-original:" + "9" * 24
        frozen = build_wedge_geometry_snapshot(
            source_id, "ENAUSDT", "5", GEOMETRY, Candles(), now_ms=602000,
        )
        self._archive(source_id, geometry_snapshot=frozen)
        self._archive("cand-ena")
        self.assertEqual(
            monitoring._repost_editor_source_id(
                signal_archive.load_original_signal(["cand-ena"])
            ), source_id,
        )
        # The scan cannot prove uniqueness if some metadata was not examined.
        (self.dir / "uninspectable.json").write_bytes(b"?" * 65_537)
        self.assertEqual(
            monitoring._repost_editor_source_id(
                signal_archive.load_original_signal(["cand-ena"])
            ), "cand-ena",
        )

    def test_legacy_candidate_rejects_wrong_content_and_late_source(self):
        from signal_geometry_producer import build_wedge_geometry_snapshot
        from tests.test_signal_geometry_producer import Candles, GEOMETRY

        source_id = "source-original:" + "d" * 24
        frozen = build_wedge_geometry_snapshot(
            source_id, "ENAUSDT", "5", GEOMETRY, Candles(), now_ms=602000,
        )
        self.assertIsNotNone(frozen)
        self._archive(source_id, geometry_snapshot=frozen,
                      text="different text", sent_at_ms=SENT_AT_MS)
        self._archive("cand-ena", sent_at_ms=SENT_AT_MS + 1457)
        self.assertEqual(
            monitoring._repost_editor_source_id(
                signal_archive.load_original_signal(["cand-ena"])
            ), "cand-ena",
        )

        # Same text and PNG but source is too old for this candidate.
        with tempfile.TemporaryDirectory() as other:
            with patch.dict("os.environ", {signal_archive.ARCHIVE_ENV: other}):
                self._archive(source_id, geometry_snapshot=frozen,
                              sent_at_ms=SENT_AT_MS - 60_001)
                self._archive("cand-ena", sent_at_ms=SENT_AT_MS)
                self.assertEqual(
                    monitoring._repost_editor_source_id(
                        signal_archive.load_original_signal(["cand-ena"])
                    ), "cand-ena",
                )

    def test_legacy_duplicate_requires_frozen_geometry_and_no_explicit_lineage(self):
        from signal_geometry_producer import build_wedge_geometry_snapshot
        from tests.test_signal_geometry_producer import Candles, GEOMETRY

        source_id = "source-original:" + "e" * 24
        self._archive(source_id)
        self._archive("cand-ena")
        self.assertEqual(
            monitoring._repost_editor_source_id(
                signal_archive.load_original_signal(["cand-ena"])
            ), "cand-ena",
        )
        with tempfile.TemporaryDirectory() as other:
            with patch.dict("os.environ", {signal_archive.ARCHIVE_ENV: other}):
                frozen = build_wedge_geometry_snapshot(
                    source_id, "ENAUSDT", "5", GEOMETRY, Candles(), now_ms=602000,
                )
                self._archive(source_id, geometry_snapshot=frozen)
                self._archive("cand-ena", source_formation_ids=["not-a-source"])
                self.assertEqual(
                    monitoring._repost_editor_source_id(
                        signal_archive.load_original_signal(["cand-ena"])
                    ), "cand-ena",
                )

    def test_legacy_prefer_valid_own_geometry_over_unlinked_source(self):
        from signal_geometry_producer import build_wedge_geometry_snapshot
        from tests.test_signal_geometry_producer import Candles, GEOMETRY

        source_id = "source-original:" + "f" * 24
        source_frozen = build_wedge_geometry_snapshot(
            source_id, "ENAUSDT", "5", GEOMETRY, Candles(), now_ms=602000,
        )
        own_frozen = build_wedge_geometry_snapshot(
            "cand-ena", "ENAUSDT", "5", GEOMETRY, Candles(), now_ms=602000,
        )
        self._archive(source_id, geometry_snapshot=source_frozen)
        self._archive("cand-ena", geometry_snapshot=own_frozen)
        self.assertEqual(
            monitoring._repost_editor_source_id(
                signal_archive.load_original_signal(["cand-ena"])
            ), "cand-ena",
        )

    @patch("telegram_monitoring.telegram_bot.send_photo_by_file_id")
    def test_duplicate_editor_callback_preserves_source_token_without_https(self, by_id):
        from signal_geometry_producer import build_wedge_geometry_snapshot
        from tests.test_signal_geometry_producer import Candles, GEOMETRY

        source_id = "source-original:" + "b" * 24
        frozen = build_wedge_geometry_snapshot(
            source_id, "ENAUSDT", "5", GEOMETRY, Candles(), now_ms=602000,
        )
        self.assertIsNotNone(frozen)
        self._archive(source_id, geometry_snapshot=frozen)
        self._archive("cand-ena", source_formation_ids=[source_id])
        by_id.return_value = {"ok": True}
        with patch.dict("os.environ", {
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "", "BYBITSCANNER_WORKSPACE_URL": "",
        }):
            self._press([_record()])
        markup = by_id.call_args.kwargs["reply_markup"]["inline_keyboard"]
        editor = next(b for row in markup for b in row if b["text"] == "✏️ Редактор")
        self.assertEqual(editor["callback_data"], "workspace:EDITOR:S:" + "b" * 24)

    @patch("telegram_monitoring.telegram_bot.send_photo_by_file_id")
    def test_never_redirects_to_different_source_or_missing_geometry(self, by_id):
        from signal_geometry_producer import build_wedge_geometry_snapshot
        from tests.test_signal_geometry_producer import Candles, GEOMETRY

        source_id = "source-original:" + "c" * 24
        frozen = build_wedge_geometry_snapshot(
            source_id, "ENAUSDT", "5", GEOMETRY, Candles(), now_ms=602000,
        )
        self.assertIsNotNone(frozen)
        self._archive(source_id, geometry_snapshot=frozen, image=b"different-image")
        self._archive("cand-ena", source_formation_ids=[source_id])
        by_id.return_value = {"ok": True}
        with patch.dict("os.environ", {
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "https://terminal.example.com",
        }):
            self._press([_record()])
        markup = by_id.call_args.kwargs["reply_markup"]["inline_keyboard"]
        buttons = [b for row in markup for b in row]
        self.assertFalse(any(b["text"] == "✏️ Редактор" for b in buttons))
        self.assertTrue(any(b["text"] == "🖥 Терминал" for b in buttons))
        # Neither a different signal's rays nor the current market are substituted.
        self.assertIsNone(signal_archive.load_frozen_signal_geometry("cand-ena"))

    @patch("telegram_monitoring.telegram_bot.send_photo_by_file_id")
    def test_mirror_repost_image_only_hides_editor_but_keeps_other_actions(self, send):
        source_id = "mirror-origin:" + "b" * 24
        self._archive(source_id, symbol="MMTUSDT", text="MIRROR · MMTUSDT · 5m")
        original = signal_archive.load_original_signal([source_id])
        self.assertIsNotNone(original)
        send.return_value = {"ok": True}
        with patch.dict("os.environ", {
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "https://terminal.example.com",
        }):
            self.assertTrue(monitoring._repost_original_signal(123, original))
        buttons = [b for row in send.call_args.kwargs["reply_markup"]["inline_keyboard"] for b in row]
        self.assertFalse(any(b["text"] == "✏️ Редактор" for b in buttons))
        self.assertTrue(any(b["text"] == "🖥 Терминал" for b in buttons))
        self.assertTrue(any(b["text"] == "📈 TradingView" for b in buttons))
        self.assertTrue(any(b["text"] == "⬅️ К кандидатам" for b in buttons))

    @patch("telegram_monitoring.telegram_bot.send_photo_by_file_id")
    def test_mirror_repost_valid_snapshot_retains_exact_editor_identity(self, send):
        from urllib.parse import parse_qs, urlsplit

        source_id = "mirror-origin:" + "c" * 24
        snapshot = {
            "schema_version": 1,
            "signal_id": source_id, "symbol": "MMTUSDT", "timeframe": "5",
            "bars": [
                {"open_time_ms": 300_000, "open": 0.23, "high": 0.24,
                 "low": 0.22, "close": 0.23},
                {"open_time_ms": 600_000, "open": 0.23, "high": 0.24,
                 "low": 0.22, "close": 0.23},
            ],
            "boundaries": [
                {"boundary_id": "lvl-selected", "kind": "horizontal-ray",
                 "anchors": [{"bar_open_time_ms": 300_000, "price": 0.23}]}
            ],
        }
        self._archive(source_id, symbol="MMTUSDT", text="MIRROR · MMTUSDT · 5m",
                      geometry_snapshot=snapshot)
        original = signal_archive.load_original_signal([source_id])
        self.assertIsNotNone(original)
        send.return_value = {"ok": True}
        with patch.dict("os.environ", {
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "https://terminal.example.com",
        }):
            self.assertTrue(monitoring._repost_original_signal(123, original))
        buttons = [b for row in send.call_args.kwargs["reply_markup"]["inline_keyboard"] for b in row]
        editor = next(b for b in buttons if b["text"] == "✏️ Редактор")
        self.assertEqual(
            parse_qs(urlsplit(editor["web_app"]["url"]).query)["signal_id"], [source_id],
        )
        self.assertEqual(signal_archive.load_frozen_signal_geometry(source_id), snapshot)
        # An archive of another symbol cannot authorize this Editor route.
        with patch.dict("os.environ", {
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "https://terminal.example.com",
        }):
            wrong = monitoring._repost_keyboard("OTHERUSDT", "5", source_id)
        self.assertFalse(any(
            b["text"] == "✏️ Редактор" for row in wrong["inline_keyboard"] for b in row
        ))

    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring.telegram_bot.send_photo")
    @patch("telegram_monitoring.telegram_bot.send_photo_by_file_id")
    def test_falls_back_to_the_archived_image_when_file_id_is_rejected(self, by_id, by_path, text):
        self._archive()
        by_id.return_value = {"ok": False, "description": "wrong file identifier"}
        by_path.return_value = {"ok": True}
        self._press([_record()])
        by_path.assert_called_once()
        self.assertEqual(Path(by_path.call_args.args[2]).read_bytes(), PNG)
        self.assertIn("🔁 ДУБЛИРОВАНИЕ", by_path.call_args.kwargs["caption"])
        text.assert_not_called()

    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring.telegram_bot.send_photo")
    @patch("telegram_monitoring.telegram_bot.send_photo_by_file_id")
    def test_telegram_exceptions_are_handled_and_reported_honestly(self, by_id, by_path, text):
        self._archive()
        by_id.side_effect = RuntimeError("network")
        by_path.side_effect = RuntimeError("network")
        self._press([_record()])
        message = text.call_args.args[1]
        self.assertIn("🔁 ДУБЛИРОВАНИЕ", message)
        self.assertIn("не удалось отправить повторно", message)
        self.assertIn("Сканер: ENAUSDT", message)

    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring.telegram_bot.send_photo")
    @patch("telegram_monitoring.telegram_bot.send_photo_by_file_id")
    def test_repeated_press_reposts_each_time_and_never_changes_the_archive(self, by_id, by_path, text):
        self._archive()
        by_id.return_value = {"ok": True}
        before = sorted((p.name, p.read_bytes()) for p in self.dir.iterdir())
        self._press([_record()])
        self._press([_record()])
        self.assertEqual(by_id.call_count, 2)
        self.assertEqual(sorted((p.name, p.read_bytes()) for p in self.dir.iterdir()), before)

    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring.telegram_bot.send_photo_by_file_id")
    def test_two_signals_of_one_ticker_repost_their_own_original_by_exact_candidate(self, by_id, text):
        self._archive("cand-old", text="OLD signal", file_id="FILE-OLD", sent_at_ms=SENT_AT_MS - 3_600_000)
        self._archive("cand-new", text="NEW signal", file_id="FILE-NEW")
        by_id.return_value = {"ok": True}
        self._press([_record("cand-old"), _record("cand-new")])
        self.assertEqual(by_id.call_args.args[2], "FILE-OLD")
        self.assertIn("OLD signal", by_id.call_args.kwargs["caption"])
        self.assertNotIn("NEW signal", by_id.call_args.kwargs["caption"])
        self.assertIn("14:23:20 UTC", by_id.call_args.kwargs["caption"])

    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring.telegram_bot.send_photo_by_file_id")
    def test_closed_archive_candidate_still_reposts(self, by_id, text):
        self._archive()
        by_id.return_value = {"ok": True}
        self._press([_record(status="CLOSED")])
        by_id.assert_called_once()

    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring.telegram_bot.send_photo_by_file_id")
    def test_missing_candidate_copy_uses_exact_scanner_formation_origin(self, by_id, text):
        origin = "origin:ENAUSDT:5:1792337000000:1792336700000"
        self._archive(origin, text="ORIGINAL signal", file_id="ORIGIN-PHOTO")
        by_id.return_value = {"ok": True}
        self._press([_record("candidate-without-copy", snapshot={
            "symbol": "ENAUSDT", "timeframe": "5", "pattern": "Falling Wedge",
            "scanner_formation_id": "1792337000000:1792336700000",
        })])
        self.assertEqual(by_id.call_args.args[2], "ORIGIN-PHOTO")
        self.assertIn("ORIGINAL signal", by_id.call_args.kwargs["caption"])
        text.assert_not_called()

    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring.telegram_bot.send_photo_by_file_id")
    def test_scanner_origin_fallback_rejects_wrong_pattern_or_formation(self, by_id, text):
        self._archive("origin:ENAUSDT:5:other", file_id="NOT-THE-SIGNAL")
        self._press([_record("missing-copy", snapshot={
            "symbol": "ENAUSDT", "timeframe": "5", "pattern": "Rising Wedge",
            "scanner_formation_id": "other",
        })])
        by_id.assert_not_called()
        self.assertIn("не сохранён", text.call_args.args[1])
        text.reset_mock()
        self._press([_record("missing-copy", snapshot={
            "symbol": "ENAUSDT", "timeframe": "5", "pattern": "Falling Wedge",
            "scanner_formation_id": "different",
        })])
        by_id.assert_not_called()
        self.assertIn("не сохранён", text.call_args.args[1])

    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring.telegram_bot.send_photo")
    def test_standalone_mirror_trade_reposts_exact_first_card_and_editor(self, send, text):
        from urllib.parse import parse_qs, urlsplit
        from mirror_scanner import mirror_first_card_archive_id

        level = "lvl-ffeeaf1dbd10939e4665ec44"
        first = mirror_first_card_archive_id("WUSDT", "5", level)
        frozen = {
            "schema_version": 1, "signal_id": first, "symbol": "WUSDT", "timeframe": "5",
            "bars": [
                {"open_time_ms": 300_000, "open": 0.23, "high": 0.24,
                 "low": 0.22, "close": 0.23},
                {"open_time_ms": 600_000, "open": 0.23, "high": 0.24,
                 "low": 0.22, "close": 0.23},
            ],
            "boundaries": [{"boundary_id": level, "kind": "horizontal-ray",
                            "anchors": [{"bar_open_time_ms": 300_000, "price": 0.23}]}],
            "mirror_origin": {"level_id": level, "source": "swing_zone",
                              "pattern": None, "retest_confirmed": False},
        }
        self.assertTrue(signal_archive.record_original_signal(
            first, symbol="WUSDT", timeframe="5", pattern="MIRROR",
            text="FIRST MIRROR", image_bytes=PNG, sent_at_ms=SENT_AT_MS,
            geometry_snapshot=frozen))
        self.assertEqual(signal_archive.load_frozen_signal_geometry(first), frozen)
        terms = {"level_id": level, "level_timeframe": "5",
                 "level_source": "swing_zone", "level_pattern": None}
        snapshot = {"symbol": "WUSDT", "pattern": "MIRROR", "timeframe": "1",
                    "mirror_entry": terms}
        record = _record("missing-copy", symbol="WUSDT", status="OPEN", snapshot=snapshot)
        send.return_value = {"ok": True}
        with patch.dict("os.environ", {
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "https://terminal.example.com",
        }), patch("telegram_monitoring._load_candidate_candles") as candles:
            self._press([record])
        send.assert_called_once()
        text.assert_not_called()
        candles.assert_not_called()
        self.assertEqual(Path(send.call_args.args[2]).read_bytes(), PNG)
        self.assertIn("FIRST MIRROR", send.call_args.kwargs["caption"])
        buttons = [b for row in send.call_args.kwargs["reply_markup"]["inline_keyboard"] for b in row]
        editor = next(b for b in buttons if b["text"] == "✏️ Редактор")
        self.assertEqual(parse_qs(urlsplit(editor["web_app"]["url"]).query)["signal_id"], [first])

        # No same-ticker substitution and no contradictory selected-level evidence.
        for change in ({"level_id": "lvl-other"}, {"level_timeframe": "1"},
                       {"level_source": "pattern_boundary", "level_pattern": "Rising Wedge"}):
            wrong = _record("missing-copy", symbol="WUSDT",
                            snapshot={**snapshot, "mirror_entry": {**terms, **change}})
            self.assertIsNone(monitoring._load_archived_candidate_source(wrong))
        self._archive("missing-copy", symbol="WUSDT", text="EXACT CANDIDATE")
        self.assertEqual(monitoring._load_archived_candidate_source(record)["text"], "EXACT CANDIDATE")

    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring.telegram_bot.send_photo_by_file_id")
    def test_candidate_archive_keeps_priority_over_origin(self, by_id, text):
        self._archive("cand-ena", text="CANDIDATE source", file_id="CAND-PHOTO")
        self._archive("origin:ENAUSDT:5:fid", text="ORIGIN source", file_id="ORIGIN-PHOTO")
        by_id.return_value = {"ok": True}
        self._press([_record(snapshot={
            "symbol": "ENAUSDT", "timeframe": "5", "pattern": "Falling Wedge",
            "scanner_formation_id": "fid",
        })])
        self.assertEqual(by_id.call_args.args[2], "CAND-PHOTO")
        text.assert_not_called()

    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring.telegram_bot.send_photo_by_file_id")
    def test_box_handoff_candidate_uses_its_source_plan_id(self, by_id, text):
        plan_id = "box-plan-" + "ab12" * 16
        handle = "bp-" + "ab12" * 10  # what the Box scanner puts into the owner button
        self._archive(handle, text="BOX signal", file_id="FILE-BOX")
        by_id.return_value = {"ok": True}
        robot = _record("robot-1", snapshot={"symbol": "ENAUSDT", "pattern": "Ikigai Box",
                                             "source_box_candidate_id": plan_id})
        self._press([robot])
        self.assertEqual(by_id.call_args.args[2], "FILE-BOX")

    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring.telegram_bot.send_photo_by_file_id")
    def test_other_box_plan_of_the_same_ticker_is_not_reused(self, by_id, text):
        self._archive("bp-" + "cd34" * 10, text="OTHER BOX", file_id="FILE-OTHER")
        robot = _record("robot-1", snapshot={"symbol": "ENAUSDT", "pattern": "Ikigai Box",
                                             "source_box_candidate_id": "box-plan-" + "ab12" * 16})
        self._press([robot])
        by_id.assert_not_called()
        self.assertIn("не сохранён", text.call_args.args[1])

    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring.telegram_bot.send_photo_by_file_id")
    def test_repost_keyboard_has_no_trading_or_review_actions(self, by_id, text):
        self._archive()
        by_id.return_value = {"ok": True}
        self._press([_record()])
        buttons = [b for row in by_id.call_args.kwargs["reply_markup"]["inline_keyboard"] for b in row]
        for button in buttons:
            data = button.get("callback_data", "")
            self.assertFalse(data.startswith(("robot:", "review:", "metascalp")), data)
            self.assertLessEqual(len(data.encode("utf-8")), 64)
        self.assertTrue(any(b.get("url") for b in buttons))

    def test_caption_respects_the_telegram_limit(self):
        long_original = {"sent_at_ms": SENT_AT_MS, "text": "я" * 3000}
        caption = monitoring._repost_caption(long_original)
        self.assertLessEqual(len(caption), monitoring.TELEGRAM_CAPTION_LIMIT)
        self.assertTrue(caption.startswith("🔁 ДУБЛИРОВАНИЕ"))
        self.assertTrue(caption.endswith("…"))

    def test_source_button_callback_stays_within_telegram_limit(self):
        button = monitoring._signal_button("signal-" + "x" * 200)
        self.assertLessEqual(len(button["callback_data"].encode("utf-8")), 64)

    # --- nothing archived ---------------------------------------------------
    @patch("telegram_monitoring._send_chart_card")
    @patch("telegram_monitoring._send_text")
    def test_existing_candidate_without_archive_gets_an_honest_message(self, text, chart):
        record = _record()  # snapshot has no decision_time_ms
        self._press([record])
        chart.assert_not_called()
        message = text.call_args.args[1]
        self.assertIn("Оригинал сигнала по ENAUSDT не сохранён", message)
        self.assertIn("не подставляю", message)
        self.assertNotIn(record.candidate_id, message)
        self.assertNotIn(record.snapshot_sha256, message)
        self.assertNotIn("ДУБЛИРОВАНИЕ", message)

    @patch("telegram_monitoring._send_chart_card")
    @patch("telegram_monitoring._send_text")
    def test_another_tickers_archive_is_never_used_for_this_candidate(self, text, chart):
        self._archive("cand-other", symbol="XRPUSDT", text="XRP signal")
        self._press([_record()])
        chart.assert_not_called()
        self.assertIn("не сохранён", text.call_args.args[1])
        self.assertNotIn("XRP", text.call_args.args[1])

    @patch("telegram_monitoring._send_chart_card")
    @patch("telegram_monitoring._send_text")
    def test_reconstruction_is_labelled_as_restored_not_original(self, text, chart):
        import pandas as pd

        record = _record(snapshot={"symbol": "ENAUSDT", "pattern": "Falling Wedge",
                                   "decision_time_ms": SENT_AT_MS})
        candles = pd.DataFrame({"time": [SENT_AT_MS - 600_000], "close": [1.0]})
        view = monitoring._candidate_view(record)
        with patch.object(monitoring, "_load_candidate_candles",
                          return_value=(view, candles, "Сохранённая геометрия сигнала · 18.10 15:23 UTC")):
            self._press([record])
        caption = chart.call_args.args[3]
        self.assertIn("ВОССТАНОВЛЕННЫЙ СИГНАЛ (не оригинал)", caption)
        self.assertIn("Точная копия исходного сообщения не сохранена", caption)
        self.assertNotIn("ДУБЛИРОВАНИЕ", caption)
        text.assert_not_called()

    @patch("telegram_monitoring._send_chart_card")
    @patch("telegram_monitoring._send_text")
    def test_reconstruction_error_falls_back_to_the_honest_message(self, text, chart):
        record = _record(snapshot={"symbol": "ENAUSDT", "decision_time_ms": SENT_AT_MS})
        with patch.object(monitoring, "_load_candidate_candles", side_effect=RuntimeError("bybit down")):
            self._press([record])
        chart.assert_not_called()
        self.assertIn("не сохранён", text.call_args.args[1])

    @patch("telegram_monitoring._send_text")
    def test_unknown_or_ambiguous_token_never_posts_a_signal(self, text):
        with patch("telegram_monitoring._robot_store") as store:
            store.return_value.__enter__.return_value.load_robot_candidates.return_value = ()
            monitoring._send_source_signal_card(123, "0123456789abcdef")
        self.assertIn("не найден или ссылка неоднозначна", text.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
