import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch


# config.py is intentionally local/ignored because it contains machine-specific
# credentials.  The repository verifier runs in a tracked-only worktree, so this
# focused unit test must provide only the import-time configuration surface it
# owns instead of depending on a developer machine's secret-bearing config.py.
# Mirrors the same stub pattern already used by test_telegram_robot_control.py
# and test_telegram_robot_handoff.py, extended with the extra attributes
# main.py/analyzer/bybit_api need at import time.
config_stub = types.ModuleType("config")
config_stub.TELEGRAM_TOKEN = "test-token"
config_stub.TELEGRAM_CHAT_ID = "42"
config_stub.TELEGRAM_CHAT_IDS = ("42",)
config_stub.TELEGRAM_ENABLED = True
config_stub.TELEGRAM_TEST_MODE = False
config_stub.TIMEFRAME = "1"
config_stub.CANDLE_LIMIT = 200
config_stub.MODE = "hunter"
config_stub.MIN_SCORE = 30
config_stub.MAX_SYMBOLS = None
config_stub.BYBIT_CATEGORY = "linear"
sys.modules["config"] = config_stub

bybit_api_stub = types.ModuleType("bybit_api")
bybit_api_stub.get_candles = lambda *args, **kwargs: None
bybit_api_stub.get_symbols = lambda *args, **kwargs: []
sys.modules["bybit_api"] = bybit_api_stub

charts_stub = types.ModuleType("analyzer.charts")
charts_stub.create_chart = lambda *args, **kwargs: None
sys.modules["analyzer.charts"] = charts_stub

import main
import notification


class TelegramSignalFormattingTests(unittest.TestCase):
    def _result(self, **overrides):
        base = {
            "symbol": "1000NEIROCTOUSDT",
            "pattern": "Falling Wedge",
            "final_score": 78,
            "timeframe": "1",
            "confirmation": {"breakout": False, "retest": False},
            "quality": {"quality": "Watch"},
        }
        base.update(overrides)
        return base

    def test_first_line_has_scanner_symbol_without_status_circle(self):
        message = notification.format_signal(self._result())

        first_line = message.splitlines()[0]
        self.assertEqual(first_line, "📡 Сканер: 1000NEIROCTOUSDT")

    def test_full_card_matches_the_approved_target_example(self):
        message = notification.format_signal(self._result(
            symbol="1000TURBOUSDT",
            pattern="Falling Wedge",
            final_score=95,
            timeframe="5",
            confirmation={"breakout": True, "retest": False, "direction": "SHORT"},
            quality={"quality": "A Setup"},
            potential={"signed_percent": 4.78},
        ))

        self.assertEqual(
            message,
            "📡 Сканер: 1000TURBOUSDT\n"
            "↘ Клин (+4.78%)\n"
            "5м\n"
            "Баллы: 95",
        )

    def test_no_separate_signal_type_line(self):
        message = notification.format_signal(self._result())

        self.assertNotIn("BybitCleanScanner", message)
        self.assertNotIn("CONFIRMED", message)
        self.assertNotIn("EARLY SIGNAL", message)

    def test_no_direction_line(self):
        message = notification.format_signal(self._result(
            confirmation={"breakout": True, "retest": False, "direction": "LONG"},
        ))

        self.assertNotIn("Направление", message)
        self.assertNotIn("LONG", message)

    def test_direction_is_shown_only_as_an_arrow(self):
        """Triangle Compression has no fixed geometry direction, so its arrow
        still follows the breakout direction (unlike a wedge, see below)."""
        long_message = notification.format_signal(self._result(
            pattern="Triangle Compression",
            confirmation={"breakout": True, "retest": False, "direction": "LONG"},
        ))
        short_message = notification.format_signal(self._result(
            pattern="Triangle Compression",
            confirmation={"breakout": True, "retest": False, "direction": "SHORT"},
        ))
        no_direction_message = notification.format_signal(
            self._result(pattern="Triangle Compression"),
        )

        self.assertIn("↑", long_message.splitlines()[1])
        self.assertIn("↓", short_message.splitlines()[1])
        self.assertNotIn("↑", no_direction_message)
        self.assertNotIn("↓", no_direction_message)

    def test_wedge_arrow_describes_geometry_not_breakout_direction(self):
        """A Falling Wedge is always ↘ / Rising Wedge always ↗, regardless
        of the breakout direction (owner format 2026-09-23)."""
        for pattern, arrow in (("Falling Wedge", "↘"), ("Rising Wedge", "↗")):
            for direction in ("LONG", "SHORT", None):
                confirmation = {"breakout": bool(direction), "retest": False}
                if direction:
                    confirmation["direction"] = direction
                with self.subTest(pattern=pattern, direction=direction):
                    message = notification.format_signal(self._result(
                        pattern=pattern, confirmation=confirmation,
                    ))
                    self.assertTrue(message.splitlines()[1].startswith(arrow))

    def test_flat_triangle_arrow_is_fixed_before_impulse(self):
        for pattern, expected, potential in (
            ("Ascending Triangle", "↑ Поджатие (+2.29%)", 2.29),
            ("Descending Triangle", "↓ Поджатие (-2.29%)", -2.29),
        ):
            for direction in ("WAIT", "LONG", "SHORT"):
                with self.subTest(pattern=pattern, direction=direction):
                    message = notification.format_signal(self._result(
                        pattern=pattern, timeframe="5",
                        confirmation={"direction": direction},
                        potential={"signed_percent": potential},
                    ))
                    self.assertEqual(message.splitlines()[1], expected)

    def test_timeframe_line_uses_russian_compact_rendering(self):
        message = notification.format_signal(self._result(timeframe="5"))

        self.assertIn("5м", message)
        self.assertNotIn("Таймфрейм", message)

    def test_score_is_the_last_line(self):
        message = notification.format_signal(self._result(final_score=91))

        self.assertEqual(message.splitlines()[-1], "Баллы: 91")

    def test_stage_forming_when_not_mature_and_no_breakout(self):
        circle = notification.signal_stage_circle(self._result(
            confirmation={"breakout": False, "retest": False},
            quality={"quality": "Weak Setup"},
        ))
        self.assertEqual(circle, "🟢")

    def test_stage_mature_pre_breakout_when_structure_valid_but_no_breakout(self):
        circle = notification.signal_stage_circle(self._result(
            confirmation={"breakout": False, "retest": False},
            quality={"quality": "B Setup"},
        ))
        self.assertEqual(circle, "🟡")

    def test_stage_post_breakout_waiting_retest(self):
        circle = notification.signal_stage_circle(self._result(
            confirmation={"breakout": True, "retest": False},
            quality={"quality": "A Setup"},
        ))
        self.assertEqual(circle, "🟠")

    def test_stage_post_retest_late_entry(self):
        circle = notification.signal_stage_circle(self._result(
            confirmation={"breakout": True, "retest": True},
            quality={"quality": "Elite Setup"},
        ))
        self.assertEqual(circle, "🔴")

    def test_tradingview_url_keeps_authoritative_full_symbol(self):
        keyboard = notification.build_tradingview_keyboard(
            "CROUSDT",
            "5",
            include_review_actions=False,
        )

        tradingview_url = keyboard[
            "inline_keyboard"
        ][0][0]["url"]
        self.assertIn("CROUSDT", tradingview_url)


class TelegramRecipientNormalizationTests(unittest.TestCase):
    def test_legacy_chat_id_fallback(self):
        with patch.object(notification.config, "TELEGRAM_CHAT_IDS", ()), \
                patch.object(notification.config, "TELEGRAM_CHAT_ID", "123"):
            self.assertEqual(notification.get_telegram_chat_ids(), ("123",))

    def test_duplicate_and_empty_ids_are_removed_in_order(self):
        configured = ("", " 123 ", None, "456", "123", "   ", 456)

        with patch.object(
            notification.config,
            "TELEGRAM_CHAT_IDS",
            configured,
        ):
            self.assertEqual(
                notification.get_telegram_chat_ids(),
                ("123", "456"),
            )


class TelegramSignalDeliveryTests(unittest.TestCase):
    def signal(self):
        return {
            "symbol": "BTCUSDT",
            "pattern": "Falling Wedge",
            "final_score": 80,
            "timeframe": "5",
            "confirmation": {
                "direction": "LONG",
                "confirmed": True,
            },
        }

    def test_two_recipients_receive_text_and_photo(self):
        with tempfile.TemporaryDirectory() as directory:
            chart = Path(directory) / "BTCUSDT_analysis.png"
            chart.write_bytes(b"test-image")

            with patch.object(
                notification.config,
                "TELEGRAM_CHAT_IDS",
                ("owner", "friend"),
            ), patch.object(
                notification.config,
                "TELEGRAM_CHAT_ID",
                "owner",
            ), patch.object(
                notification,
                "CHARTS_DIR",
                directory,
            ), patch.object(
                notification,
                "send_message",
                return_value={"ok": True},
            ) as message_mock, patch.object(
                notification,
                "send_photo",
                return_value={"ok": True},
            ) as photo_mock:
                delivered = notification.send_signal(self.signal())

        self.assertTrue(delivered)
        self.assertEqual(
            [item.args[1] for item in message_mock.call_args_list],
            ["owner", "friend"],
        )
        self.assertEqual(
            [item.args[1] for item in photo_mock.call_args_list],
            ["owner", "friend"],
        )

        owner_keyboard = (
            photo_mock.call_args_list[0]
            .kwargs["reply_markup"]["inline_keyboard"]
        )
        friend_keyboard = (
            photo_mock.call_args_list[1]
            .kwargs["reply_markup"]["inline_keyboard"]
        )

        self.assertEqual(len(owner_keyboard), 3)
        self.assertFalse(any(
            button.get("callback_data", "").startswith("signal:source:")
            for row in owner_keyboard for button in row
        ))
        self.assertEqual(
            [button["text"] for row in owner_keyboard for button in row],
            [
                "📈 TradingView",
                "📊 MetaScalp",
                "🤖 Робот",
                "✏️ Редактор",
                "🖥 Терминал",
            ],
        )
        self.assertEqual(len(friend_keyboard), 1)
        self.assertEqual(
            [button["text"] for button in friend_keyboard[0]],
            ["📈 TradingView"],
        )

    def test_owner_signal_card_opens_mini_app_in_one_tap(self):
        with patch.dict("os.environ", {
            "BYBITSCANNER_WORKSPACE_URL": "https://83.217.213.181/login",
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "",
        }):
            keyboard = notification.build_tradingview_keyboard(
                "HEIUSDT", "5m", include_review_actions=True,
            )["inline_keyboard"]
            self.assertEqual(keyboard[-2][0], {
                "text": "🤖 Робот",
                "web_app": {"url": "https://83.217.213.181/login?mode=AUTOPILOT&symbol=HEIUSDT&timeframe=5m"},
            })
            self.assertEqual(keyboard[-1][0], {
                "text": "✏️ Редактор",
                "web_app": {"url": "https://83.217.213.181/login?mode=EDITOR&symbol=HEIUSDT&timeframe=5m"},
            })
            self.assertEqual(keyboard[-1][1], {
                "text": "🖥 Терминал",
                "web_app": {"url": "https://83.217.213.181/login?mode=TERMINAL&symbol=HEIUSDT&timeframe=5m"},
            })
            public = notification.build_tradingview_keyboard(
                "HEIUSDT", "5m", include_review_actions=False,
            )["inline_keyboard"]
            self.assertFalse(any("web_app" in button for row in public for button in row))

    def test_one_tap_editor_preserves_exact_source_identity_only_for_owner(self):
        with patch.dict("os.environ", {
            "BYBITSCANNER_WORKSPACE_URL": "https://83.217.213.181/login",
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "",
        }):
            owner = notification.build_tradingview_keyboard(
                "HEIUSDT", "5m", include_review_actions=True,
                signal_id="source-original:archive-abc",
            )["inline_keyboard"]
            public = notification.build_tradingview_keyboard(
                "HEIUSDT", "5m", include_review_actions=False,
                signal_id="source-original:archive-abc",
            )["inline_keyboard"]
        self.assertIn("signal_id=source-original%3Aarchive-abc", owner[-1][0]["web_app"]["url"])
        self.assertIn("signal_id=source-original%3Aarchive-abc", owner[-1][1]["web_app"]["url"])
        self.assertFalse(any("web_app" in button for row in public for button in row))

    def test_mirror_editor_requires_verified_frozen_geometry(self):
        # A PNG-only MIRROR archive must not present a ticker-only Editor
        # action that opens live candles as if they belonged to the signal.
        with patch.dict("os.environ", {
            "BYBITSCANNER_WORKSPACE_URL": "https://83.217.213.181/login",
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "",
        }):
            missing = notification.build_tradingview_keyboard(
                "MMTUSDT", "5m", include_review_actions=True,
                editor_available=False,
            )["inline_keyboard"]
            verified = notification.build_tradingview_keyboard(
                "MMTUSDT", "5m", include_review_actions=True,
                signal_id="mirror-origin:" + "a" * 24, editor_available=True,
            )["inline_keyboard"]
        self.assertFalse(any(
            button["text"] == "✏️ Редактор"
            for row in missing for button in row
        ))
        self.assertEqual([button["text"] for button in missing[-1]], ["🖥 Терминал"])
        self.assertIn("signal_id=mirror-origin%3A" + "a" * 24,
                      verified[-1][0]["web_app"]["url"])
        self.assertEqual(verified[-1][0]["text"], "✏️ Редактор")

    def test_invalid_editor_origin_never_exposed(self):
        with patch.dict("os.environ", {
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "http://127.0.0.1:8080",
            "BYBITSCANNER_WORKSPACE_URL": "",
        }):
            keyboard = notification.build_tradingview_keyboard("HEIUSDT", "5m")["inline_keyboard"]
        self.assertEqual(keyboard[-1][0]["callback_data"], "workspace:EDITOR:HEIUSDT:5m")
        self.assertNotIn("web_app", keyboard[-1][0])

    def test_owner_workspace_buttons_request_pc_launch(self):
        keyboard = notification.build_tradingview_keyboard("XDPUSDT", "5m")["inline_keyboard"]
        self.assertEqual([item["text"] for item in keyboard[-1]], ["✏️ Редактор", "🖥 Терминал"])
        self.assertEqual(keyboard[-1][0]["callback_data"], "workspace:EDITOR:XDPUSDT:5m")
        self.assertEqual(keyboard[-1][1]["callback_data"], "workspace:TERMINAL:XDPUSDT:5m")

    def test_triangle_compression_owner_card_has_metascalp_button(self):
        # TG-METASCALP-2: every send_signal pattern shares the common card builder.
        signal = dict(self.signal(), symbol="RSRUSDT", pattern="Triangle Compression")
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "RSRUSDT_analysis.png").write_bytes(b"test-image")
            with patch.object(notification.config, "TELEGRAM_CHAT_IDS", ("owner",)), \
                    patch.object(notification.config, "TELEGRAM_CHAT_ID", "owner"), \
                    patch.object(notification, "CHARTS_DIR", directory), \
                    patch.object(notification, "send_message", return_value={"ok": True}), \
                    patch.object(notification, "send_photo", return_value={"ok": True}) as photo_mock:
                self.assertTrue(notification.send_signal(signal))
        buttons = [
            button
            for row in photo_mock.call_args.kwargs["reply_markup"]["inline_keyboard"]
            for button in row
        ]
        self.assertIn(
            {"text": "📊 MetaScalp", "callback_data": "ms:open:RSRUSDT"},
            buttons,
        )

    def test_handoff_precedes_failed_text_delivery_and_photo(self):
        events = []
        signal = dict(self.signal(), timeframe="1", robot_handoff_ready=True)

        def persist(*args, **kwargs):
            events.append("handoff")
            return types.SimpleNamespace(candidate_id="candidate-1", persistence_failed=False)

        def fail_text(*args, **kwargs):
            events.append("text")
            raise RuntimeError("telegram down")

        def send_chart(*args, **kwargs):
            events.append("photo")
            return {"ok": True}

        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "BTCUSDT_1_analysis.png").write_bytes(b"1m chart")
            with patch.object(notification.config, "TELEGRAM_ENABLED", True), \
                    patch.object(notification.config, "TELEGRAM_TOKEN", "test-token"), \
                    patch.object(notification, "CHARTS_DIR", directory), \
                    patch.object(notification, "get_telegram_owner_chat_id", return_value="owner"), \
                    patch.object(notification, "get_telegram_chat_ids", return_value=("owner",)), \
                    patch.object(notification, "archive_source_chart", return_value=(None, None)), \
                    patch.object(notification, "prepare_robot_handoff", side_effect=persist) as handoff, \
                    patch.object(notification, "send_message", side_effect=fail_text), \
                    patch.object(notification, "send_photo", side_effect=send_chart) as photo:
                self.assertFalse(notification.send_signal(signal))

        self.assertEqual(events, ["handoff", "text", "photo"])
        handoff.assert_called_once_with(signal, timeframe="1", enabled=True)
        photo.assert_called_once()
        keyboard = photo.call_args.kwargs["reply_markup"]["inline_keyboard"]
        self.assertIn("🤖 Робот", [button["text"] for row in keyboard for button in row])

    def test_5m_robot_button_requires_proven_handoff(self):
        with tempfile.TemporaryDirectory() as directory:
            chart = Path(directory) / "BTCUSDT_analysis.png"
            chart.write_bytes(b"test-image")
            ready = self.signal()
            ready["robot_handoff_ready"] = True

            with patch.object(
                notification.config,
                "TELEGRAM_CHAT_IDS",
                ("owner",),
            ), patch.object(
                notification.config,
                "TELEGRAM_CHAT_ID",
                "owner",
            ), patch.object(
                notification,
                "CHARTS_DIR",
                directory,
            ), patch.object(
                notification,
                "send_message",
                return_value={"ok": True},
            ), patch.object(
                notification,
                "send_photo",
                return_value={"ok": True},
            ) as photo_mock, patch.object(
                notification,
                "prepare_robot_handoff",
                return_value=types.SimpleNamespace(
                    candidate_id="candidate-ready",
                    persistence_failed=False,
                ),
            ) as create_mock:
                delivered = notification.send_signal(ready)

        self.assertTrue(delivered)
        create_mock.assert_called_once()
        keyboard = photo_mock.call_args.kwargs["reply_markup"]["inline_keyboard"]
        buttons = [button for row in keyboard for button in row]
        self.assertIn("🤖 Робот", [button["text"] for button in buttons])
        robot_button = next(button for button in buttons if button["text"] == "🤖 Робот")
        self.assertEqual(robot_button["callback_data"], "workspace:AUTOPILOT:BTCUSDT:5m")
        self.assertFalse(any(
            button.get("callback_data", "").startswith("robot:approve:")
            for button in buttons
        ))

    def test_unsupported_pattern_gets_no_robot_candidate_or_button(self):
        with tempfile.TemporaryDirectory() as directory:
            chart = Path(directory) / "BTCUSDT_analysis.png"
            chart.write_bytes(b"test-image")
            signal = self.signal()
            signal.update(timeframe="1", pattern="Triangle Compression")
            (Path(directory) / "BTCUSDT_1_analysis.png").write_bytes(b"test-image-1m")

            with patch.object(
                notification.config, "TELEGRAM_CHAT_IDS", ("owner",),
            ), patch.object(
                notification.config, "TELEGRAM_CHAT_ID", "owner",
            ), patch.object(
                notification, "CHARTS_DIR", directory,
            ), patch.object(
                notification, "send_message", return_value={"ok": True},
            ), patch.object(
                notification, "send_photo", return_value={"ok": True},
            ) as photo_mock, patch.object(
                notification, "prepare_robot_handoff",
                return_value=types.SimpleNamespace(
                    candidate_id=None,
                    persistence_failed=False,
                ),
            ) as create_mock:
                delivered = notification.send_signal(signal)

        self.assertTrue(delivered)
        create_mock.assert_called_once()
        self.assertTrue(create_mock.call_args.kwargs["enabled"])
        keyboard = photo_mock.call_args.kwargs["reply_markup"]["inline_keyboard"]
        self.assertIn(
            {"text": "🤖 Робот", "callback_data": "workspace:AUTOPILOT:BTCUSDT:1m"},
            [button for row in keyboard for button in row],
        )

    def test_explicit_1m_wedge_is_observational_without_robot_candidate(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "BTCUSDT_1_analysis.png").write_bytes(b"1m chart")
            signal = self.signal()
            signal.update(
                timeframe="1", pattern="Falling Wedge",
                scanner_observational_only=True,
                robot_handoff_ready=False,
            )
            with patch.object(notification.config, "TELEGRAM_CHAT_IDS", ("owner",)), \
                    patch.object(notification.config, "TELEGRAM_CHAT_ID", "owner"), \
                    patch.object(notification, "CHARTS_DIR", directory), \
                    patch.object(notification, "send_message", return_value={"ok": True}), \
                    patch.object(notification, "send_photo", return_value={"ok": True}) as photo, \
                    patch.object(
                        notification,
                        "prepare_robot_handoff",
                        return_value=types.SimpleNamespace(
                            candidate_id=None,
                            persistence_failed=False,
                        ),
                    ) as candidate:
                self.assertTrue(notification.send_signal(signal))
            candidate.assert_called_once()
            self.assertTrue(candidate.call_args.kwargs["enabled"])
            buttons = [
                button["text"]
                for row in photo.call_args.kwargs["reply_markup"]["inline_keyboard"]
                for button in row
            ]
            self.assertIn("🤖 Робот", buttons)

    def test_two_non_owner_recipients_receive_only_tradingview(self):
        with tempfile.TemporaryDirectory() as directory:
            chart = Path(directory) / "BTCUSDT_analysis.png"
            chart.write_bytes(b"test-image")

            with patch.object(
                notification.config,
                "TELEGRAM_CHAT_IDS",
                ("owner", "friend-one", "friend-two"),
            ), patch.object(
                notification.config,
                "TELEGRAM_CHAT_ID",
                "owner",
            ), patch.object(
                notification,
                "CHARTS_DIR",
                directory,
            ), patch.object(
                notification,
                "send_message",
                return_value={"ok": True},
            ), patch.object(
                notification,
                "send_photo",
                return_value={"ok": True},
            ) as photo_mock, patch.object(
                notification,
                "record_original_signal",
                return_value=True,
            ):
                delivered = notification.send_signal(self.signal())

        self.assertTrue(delivered)
        self.assertEqual(photo_mock.call_count, 3)

        for photo_call in photo_mock.call_args_list[1:]:
            keyboard = photo_call.kwargs[
                "reply_markup"
            ]["inline_keyboard"]
            self.assertEqual(len(keyboard), 1)
            self.assertEqual(
                [button["text"] for button in keyboard[0]],
                ["📈 TradingView"],
            )

    def test_first_recipient_failure_does_not_block_second(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "BTCUSDT_analysis.png").write_bytes(b"test-image")
            with patch.object(
                notification.config, "TELEGRAM_CHAT_IDS", ("owner", "friend"),
            ), patch.object(
                notification, "CHARTS_DIR", directory,
            ), patch.object(
                notification, "send_message",
                side_effect=[RuntimeError("owner unavailable"), {"ok": True}],
            ) as message_mock, patch.object(
                notification, "send_photo", return_value={"ok": True},
            ):
                delivered = notification.send_signal(self.signal())

        self.assertFalse(delivered)
        self.assertEqual(message_mock.call_count, 2)
        self.assertEqual(message_mock.call_args_list[1].args[1], "friend")

    def test_second_recipient_failure_does_not_cancel_first(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "BTCUSDT_analysis.png").write_bytes(b"test-image")
            with patch.object(
                notification.config, "TELEGRAM_CHAT_IDS", ("owner", "friend"),
            ), patch.object(
                notification, "CHARTS_DIR", directory,
            ), patch.object(
                notification, "send_message",
                side_effect=[{"ok": True}, {"ok": False, "description": "blocked"}],
            ) as message_mock, patch.object(
                notification, "send_photo", return_value={"ok": True},
            ):
                delivered = notification.send_signal(self.signal())

        self.assertFalse(delivered)
        self.assertEqual(message_mock.call_count, 2)
        self.assertEqual(message_mock.call_args_list[0].args[1], "owner")


class ScanStartedDeliveryTests(unittest.TestCase):
    def test_scan_started_message_reports_mode_score_and_symbol_count(self):
        message = main.build_scan_started_message(
            "hunter",
            60,
            18,
        )

        self.assertIn("Сканер запущен", message)
        self.assertIn("Mode: hunter", message)
        self.assertIn("Minimum Score: 60", message)
        self.assertIn("Symbols: 18", message)

    def test_scan_started_message_reflects_different_parameters(self):
        message = main.build_scan_started_message(
            "sniper",
            75,
            758,
        )

        self.assertIn("Mode: sniper", message)
        self.assertIn("Minimum Score: 75", message)
        self.assertIn("Symbols: 758", message)

    def test_scan_started_is_sent_to_all_recipients(self):
        with patch.object(main, "get_symbols", return_value=[]), patch.object(
            notification.config,
            "TELEGRAM_CHAT_IDS",
            ("owner", "friend"),
        ), patch.object(
            notification,
            "send_message",
            return_value={"ok": True},
        ) as message_mock:
            main.main()

        started_calls = [
            item
            for item in message_mock.call_args_list
            if "Сканер запущен" in item.args[2]
        ]

        self.assertEqual(len(started_calls), 2)
        self.assertEqual(
            [item.args[1] for item in started_calls],
            ["owner", "friend"],
        )
        for item in started_calls:
            self.assertIn("Symbols: 0", item.args[2])


class ScanFinishedDeliveryTests(unittest.TestCase):
    def test_scan_finished_message_reports_zero_approved_signals(self):
        message = main.build_scan_finished_message(
            0,
            0,
            10,
            1,
            2,
        )

        self.assertEqual(message.splitlines()[0], "🏁 Сканирование завершено")
        self.assertIn("Найдено сигналов: 0", message)
        self.assertIn("Отправлено в Telegram: 0", message)
        self.assertIn("Просканировано тикеров: 10", message)

    def test_scan_finished_message_reports_three_approved_signals(self):
        message = main.build_scan_finished_message(
            3,
            2,
            5,
            1,
            2,
        )

        self.assertEqual(message.splitlines()[0], "🏁 Сканирование завершено")
        self.assertIn("Найдено сигналов: 3", message)
        self.assertIn("Отправлено в Telegram: 2", message)
        self.assertIn("Просканировано тикеров: 5", message)

    def test_scan_finished_is_sent_to_all_recipients(self):
        with patch.object(main, "get_symbols", return_value=[]), patch.object(
            notification.config,
            "TELEGRAM_CHAT_IDS",
            ("owner", "friend"),
        ), patch.object(
            notification,
            "send_message",
            return_value={"ok": True},
        ) as message_mock:
            main.main()

        finished_calls = [
            item
            for item in message_mock.call_args_list
            if "Сканирование завершено" in item.args[2]
        ]

        self.assertEqual(len(finished_calls), 2)
        self.assertEqual(
            [item.args[1] for item in finished_calls],
            ["owner", "friend"],
        )
        for item in finished_calls:
            self.assertIn("Сканирование завершено", item.args[2])
            self.assertIn("Найдено сигналов: 0", item.args[2])


if __name__ == "__main__":
    unittest.main()
