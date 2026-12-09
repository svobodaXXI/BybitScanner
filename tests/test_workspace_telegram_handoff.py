"""Telegram Editor handoff through existing authenticated Mini App ingress."""
import sys
from pathlib import Path
import types
import unittest
from types import SimpleNamespace
from unittest.mock import patch

config_stub = types.ModuleType("config")
config_stub.TELEGRAM_TOKEN = "test-token"
config_stub.TELEGRAM_CHAT_ID = "42"
config_stub.TELEGRAM_CHAT_IDS = ("42",)
config_stub.TELEGRAM_ENABLED = True
config_stub.TELEGRAM_TEST_MODE = False
config_stub.TIMEFRAME = "1"
sys.modules.setdefault("config", config_stub)

import telegram_review
import workspace_telegram_handoff as handoff
from deploy.terminal_ingress.auth_server import LOGIN_HTML


class ProbeSession:
    """Preserve the existing transport mocks while inspecting session policy."""
    instances = []

    def __init__(self):
        self.trust_env = True
        self.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def get(self, *args, **kwargs):
        return handoff.requests.get(*args, **kwargs)


class WorkspaceTelegramHandoffTests(unittest.TestCase):
    def setUp(self):
        ProbeSession.instances.clear()
        session_patch = patch.object(handoff.requests, "Session", side_effect=ProbeSession)
        session_patch.start()
        self.addCleanup(session_patch.stop)

    def test_dead_inherited_proxy_is_ignored_without_disabling_tls(self):
        with patch.dict("os.environ", {
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "https://83.217.213.181",
            "TELEGRAM_CHAT_ID": "42",
            "HTTP_PROXY": "socks5h://127.0.0.1:10809",
            "HTTPS_PROXY": "socks5h://127.0.0.1:10809",
        }, clear=True), patch.object(handoff.requests, "get", side_effect=[
            SimpleNamespace(status_code=200), SimpleNamespace(status_code=401),
        ]) as probe, patch.object(handoff.telegram_gateway_client, "configured", return_value=True), \
                patch.object(handoff.telegram_gateway_client, "send_text", return_value={"ok": True}):
            handoff.deliver_workspace_link("42", mode="EDITOR", symbol="ETHUSDT", timeframe="5m")
        self.assertEqual(len(ProbeSession.instances), 1)
        self.assertIs(ProbeSession.instances[0].trust_env, False)
        self.assertEqual([call.args[0] for call in probe.call_args_list],
                         ["https://83.217.213.181/login", "https://83.217.213.181/"])
        self.assertTrue(all("verify" not in call.kwargs for call in probe.call_args_list))

    def test_linux_import_uses_installed_review_queue_not_windows_path(self):
        self.assertEqual(telegram_review.PROJECT_ROOT, Path(telegram_review.__file__).resolve().parent)
        self.assertEqual(telegram_review.REVIEW_QUEUE, telegram_review.PROJECT_ROOT / "review_queue")
        self.assertEqual(telegram_review.OFFSET_FILE, telegram_review.REVIEW_QUEUE / ".telegram_offset")

    def test_editor_context_via_web_app_not_unprotected_url(self):
        with patch.dict("os.environ", {
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "https://83.217.213.181",
            "TELEGRAM_CHAT_ID": "42",
        }), patch.object(handoff.requests, "get", side_effect=[
            SimpleNamespace(status_code=200), SimpleNamespace(status_code=401),
        ]) as probe, patch.object(handoff.telegram_gateway_client, "configured", return_value=True), \
                patch.object(handoff.telegram_gateway_client, "send_text", return_value={"ok": True}) as send:
            self.assertTrue(handoff.deliver_workspace_link(
                "42", mode="EDITOR", symbol="BTCUSDT", timeframe="5m")["ok"])
        self.assertEqual(probe.call_count, 2)
        button = send.call_args.kwargs["reply_markup"]["inline_keyboard"][0][0]
        self.assertNotIn("url", button)
        self.assertEqual(button["web_app"]["url"],
                         "https://83.217.213.181/login?mode=EDITOR&symbol=BTCUSDT&timeframe=5m")
        self.assertIn('target.searchParams.set("mode",mode)', LOGIN_HTML)
        self.assertIn('target.searchParams.set("symbol",symbol)', LOGIN_HTML)
        self.assertIn('target.searchParams.set("timeframe",timeframe)', LOGIN_HTML)
        self.assertNotIn("CF-Access", repr(send.call_args))

    def test_robot_callback_delivers_autopilot_tab_not_manual_terminal(self):
        from urllib.parse import parse_qs, urlsplit
        with patch.dict("os.environ", {
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "https://83.217.213.181",
            "TELEGRAM_CHAT_ID": "42",
        }, clear=True), patch.object(handoff.requests, "get", side_effect=[
            SimpleNamespace(status_code=200), SimpleNamespace(status_code=401),
        ]), patch.object(handoff.telegram_gateway_client, "configured", return_value=True), \
                patch.object(handoff.telegram_gateway_client, "send_text", return_value={"ok": True}) as send:
            handoff.deliver_workspace_link("42", mode="AUTOPILOT", symbol="BTCUSDT", timeframe="5m")
        button = send.call_args.kwargs["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(button["text"], "🤖 Открыть Автопилот")
        self.assertNotIn("url", button)
        link = urlsplit(button["web_app"]["url"])
        self.assertEqual(link.path, "/login")
        self.assertEqual(parse_qs(link.query), {
            "mode": ["AUTOPILOT"], "symbol": ["BTCUSDT"], "timeframe": ["5m"],
        })
        self.assertIn("Открыть вкладку Автопилот через Telegram.", send.call_args.args[1])
        self.assertNotIn("Открыть защищённый Terminal", send.call_args.args[1])
        self.assertIn('target.searchParams.set("mode",mode)', LOGIN_HTML)

    def test_direct_signal_robot_button_is_not_the_manual_terminal(self):
        from notification import build_tradingview_keyboard
        from urllib.parse import parse_qs, urlsplit
        with patch.dict("os.environ", {
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "https://83.217.213.181/login",
        }, clear=True):
            rows = build_tradingview_keyboard("BTCUSDT", "5", include_review_actions=True)["inline_keyboard"]
        robot = next(button for row in rows for button in row if button["text"] == "🤖 Робот")
        terminal = next(button for row in rows for button in row if button["text"] == "🖥 Терминал")
        robot_query = parse_qs(urlsplit(robot["web_app"]["url"]).query)
        manual_query = parse_qs(urlsplit(terminal["web_app"]["url"]).query)
        self.assertEqual(robot_query["mode"], ["AUTOPILOT"])
        self.assertEqual(manual_query["mode"], ["TERMINAL"])
        self.assertEqual(robot_query["symbol"], ["BTCUSDT"])
        self.assertEqual(robot_query["timeframe"], ["5m"])

    def test_editor_login_keeps_exact_signal_id_after_owner_auth(self):
        # The Telegram login page must forward the immutable Scanner identity
        # to App; otherwise App silently loads only current symbol candles.
        from notification import build_tradingview_keyboard
        from workspace_ready_link import workspace_link
        from urllib.parse import parse_qs, urlsplit

        with patch.dict("os.environ", {
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "https://83.217.213.181/login",
        }, clear=True):
            editor, terminal = build_tradingview_keyboard(
                "BTCUSDT", "5", signal_id="mirror-origin:abc",
            )["inline_keyboard"][-1]
        editor_query = parse_qs(urlsplit(editor["web_app"]["url"]).query)
        self.assertEqual(editor_query["signal_id"], ["mirror-origin:abc"])
        self.assertEqual(parse_qs(urlsplit(terminal["web_app"]["url"]).query)["signal_id"], ["mirror-origin:abc"])
        self.assertIn('const signalId=params.get("signal_id")', LOGIN_HTML)
        self.assertIn('if(signalId!==null)', LOGIN_HTML)
        self.assertIn('target.searchParams.set("signal_id",signalId)', LOGIN_HTML)
        self.assertIn("^[A-Za-z0-9_.:-]{1,128}$", LOGIN_HTML)
        # Reuse the canonical URL builder, never add a credential token.
        self.assertEqual(
            workspace_link("https://83.217.213.181/", "EDITOR",
                           "BTCUSDT", "5m", signal_id="mirror-origin:abc"),
            "https://83.217.213.181/?mode=EDITOR&symbol=BTCUSDT&timeframe=5m&signal_id=mirror-origin%3Aabc",
        )

    def test_robot_button_preserves_exact_source_direct_and_callback(self):
        from notification import build_tradingview_keyboard
        from urllib.parse import parse_qs, urlsplit
        for prefix, kind in (("source-original", "S"), ("mirror-origin", "M")):
            source_id = prefix + ":" + "a" * 24
            with self.subTest(prefix=prefix):
                with patch.dict("os.environ", {
                    "BYBITSCANNER_TERMINAL_HTTPS_URL": "https://83.217.213.181/login",
                }, clear=True):
                    rows = build_tradingview_keyboard("BTCUSDT", "5", signal_id=source_id)["inline_keyboard"]
                    robot = next(b for row in rows for b in row if b["text"] == "🤖 Робот")
                    self.assertEqual(parse_qs(urlsplit(robot["web_app"]["url"]).query), {
                        "mode": ["AUTOPILOT"], "symbol": ["BTCUSDT"],
                        "timeframe": ["5m"], "signal_id": [source_id],
                    })
                with patch.dict("os.environ", {}, clear=True):
                    rows = build_tradingview_keyboard("BTCUSDT", "5", signal_id=source_id)["inline_keyboard"]
                    robot = next(b for row in rows for b in row if b["text"] == "🤖 Робот")
                self.assertEqual(robot["callback_data"], f"workspace:AUTOPILOT:{kind}:" + "a" * 24)
                self.assertLessEqual(len(robot["callback_data"].encode("utf-8")), 64)
                parsed = telegram_review._parse_workspace_callback(robot["callback_data"])
                with (
                    patch("signal_archive.load_frozen_signal_geometry", return_value={
                        "signal_id": source_id, "symbol": "BTCUSDT", "timeframe": "5",
                    }),
                    patch.object(handoff, "deliver_workspace_link", return_value={"ok": True}) as deliver,
                    patch.object(telegram_review, "_answer_callback"),
                ):
                    telegram_review._run_workspace_callback(
                        {"id": "cb", "message": {"chat": {"id": 42}}}, parsed,
                    )
                deliver.assert_called_once_with("42", mode="AUTOPILOT", symbol="BTCUSDT",
                                               timeframe="5m", signal_id=source_id)

    def test_single_character_base_asset_keeps_exact_editor_source(self):
        from notification import build_tradingview_keyboard
        from urllib.parse import parse_qs, urlsplit

        source_id = "source-original:" + "6f901d718136681f03aa8414"
        expected = {"mode": ["EDITOR"], "symbol": ["MUSDT"],
                    "timeframe": ["5m"], "signal_id": [source_id]}
        with patch.dict("os.environ", {
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "https://83.217.213.181/login",
        }, clear=True):
            editor = build_tradingview_keyboard("MUSDT", "5", signal_id=source_id)["inline_keyboard"][-1][0]
        self.assertEqual(parse_qs(urlsplit(editor["web_app"]["url"]).query), expected)

        with patch.dict("os.environ", {}, clear=True):
            editor = build_tradingview_keyboard("MUSDT", "5", signal_id=source_id)["inline_keyboard"][-1][0]
        self.assertEqual(editor["callback_data"], "workspace:EDITOR:S:" + source_id.split(":")[1])
        parsed = telegram_review._parse_workspace_callback(editor["callback_data"])
        with patch.dict("os.environ", {
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "https://83.217.213.181/login",
            "TELEGRAM_CHAT_ID": "42",
        }, clear=True), patch("signal_archive.load_frozen_signal_geometry", return_value={
            "signal_id": source_id, "symbol": "MUSDT", "timeframe": "5",
        }), patch.object(handoff.requests, "get", side_effect=[
            SimpleNamespace(status_code=200), SimpleNamespace(status_code=401),
        ]), patch.object(handoff.telegram_gateway_client, "configured", return_value=True), \
                patch.object(handoff.telegram_gateway_client, "send_text", return_value={"ok": True}) as send, \
                patch.object(telegram_review, "_answer_callback") as answer:
            telegram_review._run_workspace_callback({"id": "cb", "message": {"chat": {"id": 42}}}, parsed)
        button = send.call_args.kwargs["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(parse_qs(urlsplit(button["web_app"]["url"]).query), expected)
        answer.assert_called_once_with("cb", "Ссылка на редактор/терминал отправлена в чат")

        # The authenticated login must forward the same valid ticker.
        import re
        match = re.search(r"!/([^/]+)/\.test\(symbol\|\|\"\"\)", LOGIN_HTML)
        self.assertIsNotNone(match)
        self.assertIsNotNone(re.fullmatch(match.group(1), "MUSDT"))
        self.assertIsNone(re.fullmatch(match.group(1), "USDT"))
        self.assertIsNotNone(telegram_review._parse_workspace_callback("workspace:EDITOR:MUSDT:5m"))
        self.assertIsNone(telegram_review._parse_workspace_callback("workspace:EDITOR:USDT:5m"))

    def test_terminal_source_callback_preserves_signal_after_archive_lookup(self):
        from notification import _owner_workspace_button
        with patch.dict("os.environ", {"BYBITSCANNER_TERMINAL_HTTPS_URL": ""}, clear=True):
            button = _owner_workspace_button(
                "TERMINAL", "BTCUSDT", "5m", signal_id="source-original:" + "a" * 24,
            )
        self.assertEqual(button["callback_data"], "workspace:TERMINAL:S:" + "a" * 24)
        parsed = telegram_review._parse_workspace_callback(button["callback_data"])
        self.assertEqual(parsed["mode"], "TERMINAL")
        source_id = "source-original:" + "a" * 24
        with patch("signal_archive.load_frozen_signal_geometry", return_value={
            "signal_id": source_id, "symbol": "BTCUSDT", "timeframe": "5",
        }), patch.object(handoff, "deliver_workspace_link", return_value={"ok": True}) as deliver, \
                patch.object(telegram_review, "_answer_callback"):
            telegram_review._run_workspace_callback(
                {"id": "cb", "message": {"chat": {"id": 42}}}, parsed,
            )
        deliver.assert_called_once_with(
            "42", mode="TERMINAL", symbol="BTCUSDT", timeframe="5m", signal_id=source_id,
        )

    def test_signal_callback_reuses_configured_telegram_mini_app_url(self):
        # Production /terminal uses BYBITSCANNER_WORKSPACE_URL; signal cards
        # must not silently require a second environment variable.
        with patch.dict("os.environ", {
            "BYBITSCANNER_WORKSPACE_URL": "https://83.217.213.181/login",
            "TELEGRAM_CHAT_ID": "42",
        }, clear=True), patch.object(handoff.requests, "get", side_effect=[
            SimpleNamespace(status_code=200), SimpleNamespace(status_code=401),
        ]), patch.object(handoff.telegram_gateway_client, "configured", return_value=True), \
                patch.object(handoff.telegram_gateway_client, "send_text", return_value={"ok": True}) as send:
            handoff.deliver_workspace_link("42", mode="EDITOR", symbol="ETHUSDT", timeframe="15m")
        button = send.call_args.kwargs["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(button["web_app"]["url"],
                         "https://83.217.213.181/login?mode=EDITOR&symbol=ETHUSDT&timeframe=15m")

    def test_malformed_mini_app_base_fails_before_delivery(self):
        for bad in ("http://83.217.213.181/login",
                    "https://83.217.213.181/login?token=secret",
                    "https://83.217.213.181/other",
                    "https://83.217.213.181/login#fragment"):
            with self.subTest(base=bad), patch.dict("os.environ", {
                "BYBITSCANNER_WORKSPACE_URL": bad, "TELEGRAM_CHAT_ID": "42",
            }, clear=True), patch.object(handoff.requests, "get") as probe, \
                    patch.object(handoff.telegram_gateway_client, "send_text") as send:
                with self.assertRaisesRegex(handoff.WorkspaceHandoffUnavailable, "invalid_workspace_link"):
                    handoff.deliver_workspace_link("42", mode="EDITOR", symbol="ETHUSDT", timeframe="15m")
                probe.assert_not_called()
                send.assert_not_called()

    def test_missing_or_open_ingress_fails_closed(self):
        env = {"BYBITSCANNER_TERMINAL_HTTPS_URL": "https://83.217.213.181",
               "TELEGRAM_CHAT_ID": "42"}
        for status in (200, 302, 503):
            with self.subTest(private_status=status), patch.dict("os.environ", env), \
                    patch.object(handoff.requests, "get", side_effect=[
                        SimpleNamespace(status_code=200), SimpleNamespace(status_code=status)
                    ]), patch.object(handoff.telegram_gateway_client, "send_text") as send:
                with self.assertRaisesRegex(handoff.WorkspaceHandoffUnavailable, "unverified"):
                    handoff.deliver_workspace_link("42", mode="EDITOR", symbol="BTCUSDT", timeframe="5m")
                send.assert_not_called()
        with patch.dict("os.environ", {"TELEGRAM_CHAT_ID": "42"}, clear=True):
            with self.assertRaisesRegex(handoff.WorkspaceHandoffUnavailable, "unconfigured"):
                handoff.deliver_workspace_link("42", mode="EDITOR", symbol="BTCUSDT", timeframe="5m")

    def test_wrong_owner_or_unsafe_origin_never_delivers(self):
        with patch.dict("os.environ", {
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "http://127.0.0.1:4173/",
            "TELEGRAM_CHAT_ID": "42",
        }), patch.object(handoff.requests, "get") as probe, \
                patch.object(handoff.telegram_gateway_client, "send_text") as send:
            with self.assertRaisesRegex(handoff.WorkspaceHandoffUnavailable, "owner_mismatch"):
                handoff.deliver_workspace_link("43", mode="EDITOR", symbol="BTCUSDT", timeframe="5m")
            with self.assertRaisesRegex(handoff.WorkspaceHandoffUnavailable, "invalid_workspace_link"):
                handoff.deliver_workspace_link("42", mode="EDITOR", symbol="BTCUSDT", timeframe="5m")
            probe.assert_not_called()
            send.assert_not_called()

    def test_linux_callback_returns_truthful_result_and_no_pc_launch(self):
        callback = {"id": "callback-1", "message": {"chat": {"id": 42}}}
        parsed = {"mode": "EDITOR", "symbol": "BTCUSDT", "timeframe": "5m"}
        with patch.object(handoff, "deliver_workspace_link", return_value={"ok": True}) as deliver, \
                patch("workspace_owner_launcher.request_owner_workspace_open") as pc, \
                patch.object(telegram_review, "_answer_callback") as answer:
            telegram_review._run_workspace_callback(callback, parsed)
        deliver.assert_called_once_with("42", mode="EDITOR", symbol="BTCUSDT", timeframe="5m")
        pc.assert_not_called()
        answer.assert_called_once_with("callback-1", "Ссылка на редактор/терминал отправлена в чат")

    def test_linux_robot_callback_retains_autopilot_destination_and_confirmation(self):
        callback = {"id": "callback-robot", "message": {"chat": {"id": 42}}}
        parsed = {"mode": "AUTOPILOT", "symbol": "BTCUSDT", "timeframe": "5m"}
        with patch.object(handoff, "deliver_workspace_link", return_value={"ok": True}) as deliver, \
                patch.object(telegram_review, "_answer_callback") as answer:
            telegram_review._run_workspace_callback(callback, parsed)
        deliver.assert_called_once_with("42", mode="AUTOPILOT", symbol="BTCUSDT", timeframe="5m")
        answer.assert_called_once_with("callback-robot", "Ссылка на Автопилот отправлена в чат")

    def test_linux_callback_denies_unverified_connection(self):
        callback = {"id": "callback-1", "message": {"chat": {"id": 42}}}
        parsed = {"mode": "EDITOR", "symbol": "BTCUSDT", "timeframe": "5m"}
        with patch.object(handoff, "deliver_workspace_link", side_effect=handoff.WorkspaceHandoffUnavailable("missing")), \
                patch.object(telegram_review, "_answer_callback") as answer:
            telegram_review._run_workspace_callback(callback, parsed)
        answer.assert_called_once_with("callback-1", "Редактор: защищённое HTTPS-соединение недоступно")


    def test_owner_signal_keyboard_maps_native_intervals_and_preserves_exact_signal(self):
        from notification import build_tradingview_keyboard
        with patch.dict("os.environ", {
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "https://83.217.213.181/login",
            "BYBITSCANNER_WORKSPACE_URL": "",
        }, clear=True):
            for native, expected in (("1", "1m"), ("5", "5m"), ("15", "15m"),
                                     ("60", "1h"), ("D", "1d"), ("15s", "15s")):
                with self.subTest(native=native):
                    editor, terminal = build_tradingview_keyboard(
                        "BTCUSDT", native, signal_id="signal-123",
                    )["inline_keyboard"][-1]
                    self.assertEqual(
                        editor["web_app"]["url"],
                        f"https://83.217.213.181/login?mode=EDITOR&symbol=BTCUSDT&timeframe={expected}&signal_id=signal-123",
                    )
                    self.assertEqual(
                        terminal["web_app"]["url"],
                        f"https://83.217.213.181/login?mode=TERMINAL&symbol=BTCUSDT&timeframe={expected}&signal_id=signal-123",
                    )

    def test_owner_keyboard_fallback_and_non_owner_do_not_leak_editor_link(self):
        from notification import build_tradingview_keyboard
        with patch.dict("os.environ", {
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "",
            "BYBITSCANNER_WORKSPACE_URL": "",
        }, clear=True):
            editor, _ = build_tradingview_keyboard(
                "BTCUSDT", "D", signal_id="signal-123",
            )["inline_keyboard"][-1]
            self.assertEqual(editor["callback_data"], "workspace:EDITOR:BTCUSDT:1d")
            self.assertNotIn("web_app", editor)
        with patch.dict("os.environ", {
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "https://83.217.213.181/login",
        }):
            rows = build_tradingview_keyboard(
                "BTCUSDT", "5", include_review_actions=False,
                signal_id="signal-123",
            )["inline_keyboard"]
        self.assertFalse(any("web_app" in button for row in rows for button in row))

    def test_fallback_owner_editor_callback_preserves_original_source_identity(self):
        from notification import build_tradingview_keyboard
        token = "a" * 24
        with patch.dict("os.environ", {
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "", "BYBITSCANNER_WORKSPACE_URL": "",
        }, clear=True):
            editor, terminal = build_tradingview_keyboard(
                "BTCUSDT", "5", signal_id=f"source-original:{token}",
            )["inline_keyboard"][-1]
        self.assertEqual(editor["callback_data"], f"workspace:EDITOR:S:{token}")
        self.assertLessEqual(len(editor["callback_data"].encode("utf-8")), 64)
        self.assertEqual(terminal["callback_data"], f"workspace:TERMINAL:S:{token}")
        parsed = telegram_review._parse_workspace_callback(editor["callback_data"])
        self.assertEqual(parsed["source_token"], token)
        self.assertIsNone(telegram_review._parse_workspace_callback(
            "workspace:EDITOR:S:" + "!" * 24))
        callback = {"id": "callback-1", "message": {"chat": {"id": 42}}}
        frozen = {"signal_id": f"source-original:{token}", "symbol": "BTCUSDT",
                  "timeframe": "5", "bars": [], "boundaries": []}
        with patch("signal_archive.load_frozen_signal_geometry", return_value=frozen) as load, \
                patch.object(handoff, "deliver_workspace_link", return_value={"ok": True}) as deliver, \
                patch.object(telegram_review, "_answer_callback") as answer:
            telegram_review._run_workspace_callback(callback, parsed)
        load.assert_called_once_with(f"source-original:{token}")
        deliver.assert_called_once_with(
            "42", mode="EDITOR", symbol="BTCUSDT", timeframe="5m",
            signal_id=f"source-original:{token}",
        )
        answer.assert_called_once_with("callback-1", "Ссылка на редактор/терминал отправлена в чат")

    def test_fallback_mirror_editor_preserves_exact_source_identity(self):
        from notification import build_tradingview_keyboard
        token = "d" * 24
        with patch.dict("os.environ", {
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "", "BYBITSCANNER_WORKSPACE_URL": "",
        }, clear=True):
            editor, _ = build_tradingview_keyboard(
                "BTCUSDT", "5", signal_id=f"mirror-origin:{token}",
            )["inline_keyboard"][-1]
        self.assertEqual(editor["callback_data"], f"workspace:EDITOR:M:{token}")
        self.assertLessEqual(len(editor["callback_data"].encode("utf-8")), 64)
        parsed = telegram_review._parse_workspace_callback(editor["callback_data"])
        self.assertEqual(parsed["source_kind"], "M")
        self.assertIsNone(telegram_review._parse_workspace_callback(
            "workspace:EDITOR:M:" + "!" * 24))
        callback = {"id": "callback-mirror", "message": {"chat": {"id": 42}}}
        frozen = {"signal_id": f"mirror-origin:{token}", "symbol": "BTCUSDT",
                  "timeframe": "5", "bars": [], "boundaries": []}
        with (
            patch("signal_archive.load_frozen_signal_geometry", return_value=frozen) as load,
            patch.object(handoff, "deliver_workspace_link", return_value={"ok": True}) as deliver,
            patch.object(telegram_review, "_answer_callback") as answer,
        ):
            telegram_review._run_workspace_callback(callback, parsed)
        load.assert_called_once_with(f"mirror-origin:{token}")
        deliver.assert_called_once_with(
            "42", mode="EDITOR", symbol="BTCUSDT", timeframe="5m",
            signal_id=f"mirror-origin:{token}",
        )
        answer.assert_called_once_with("callback-mirror", "Ссылка на редактор/терминал отправлена в чат")

    def test_unavailable_frozen_geometry_blocks_callback_before_handoff(self):
        token = "b" * 24
        parsed = telegram_review._parse_workspace_callback(f"workspace:EDITOR:S:{token}")
        callback = {"id": "callback-2", "message": {"chat": {"id": 42}}}
        with patch("signal_archive.load_frozen_signal_geometry", return_value=None), \
                patch.object(handoff, "deliver_workspace_link") as deliver, \
                patch.object(telegram_review, "_answer_callback") as answer:
            telegram_review._run_workspace_callback(callback, parsed)
        deliver.assert_not_called()
        answer.assert_called_once_with("callback-2", "Исходная геометрия сигнала недоступна")

    def test_verified_telegram_handoff_url_contains_archived_signal_id(self):
        token = "c" * 24
        with patch.dict("os.environ", {
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "https://83.217.213.181",
            "TELEGRAM_CHAT_ID": "42",
        }, clear=True), patch.object(handoff.requests, "get", side_effect=[
            SimpleNamespace(status_code=200), SimpleNamespace(status_code=401),
        ]), patch.object(handoff.telegram_gateway_client, "configured", return_value=True), \
                patch.object(handoff.telegram_gateway_client, "send_text", return_value={"ok": True}) as send:
            handoff.deliver_workspace_link(
                "42", mode="EDITOR", symbol="BTCUSDT", timeframe="5m",
                signal_id=f"source-original:{token}",
            )
        from urllib.parse import parse_qs, urlsplit
        url = send.call_args.kwargs["reply_markup"]["inline_keyboard"][0][0]["web_app"]["url"]
        self.assertEqual(parse_qs(urlsplit(url).query)["signal_id"], [f"source-original:{token}"])

    def test_wedge_source_archive_to_owner_editor_button_exact_identity(self):
        """Real two-anchor Scanner inputs, not a synthetic Editor URL alone."""
        import tempfile
        from urllib.parse import parse_qs, urlsplit
        import notification
        from signal_archive import load_frozen_signal_geometry

        class SourceCandles:
            def itertuples(self, index=False):
                return iter((
                    SimpleNamespace(time=1000, open=10.0, high=12.0, low=8.0, close=11.0),
                    SimpleNamespace(time=301000, open=11.0, high=14.0, low=9.0, close=13.0),
                ))

        geometry = {
            "upper_line": {
                "model": "anchor", "anchor_index": 0, "second_index": 1,
                "anchor_price": 12.0, "second_price": 14.0,
            },
            "lower_line": {
                "model": "anchor", "anchor_index": 0, "second_index": 1,
                "anchor_price": 8.0, "second_price": 9.0,
            },
        }
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "wedge.png"
            path.write_bytes(b"owner-original-wedge-png")
            with patch.dict("os.environ", {
                "BYBITSCANNER_SIGNAL_ARCHIVE_DIR": str(Path(root) / "archive"),
                "BYBITSCANNER_TERMINAL_HTTPS_URL": "https://83.217.213.181",
            }, clear=True):
                token, image = notification.archive_source_chart(
                    symbol="BTCUSDT", timeframe="5", pattern="Falling Wedge",
                    text="owner original wedge", chart_path=path,
                    geometry=geometry, frozen_candles=SourceCandles(),
                )
                self.assertEqual(image, path.read_bytes())
                self.assertRegex(token or "", r"^[0-9a-f]{24}$")
                signal_id = f"source-original:{token}"
                frozen = load_frozen_signal_geometry(signal_id)
                self.assertIsNotNone(frozen)
                self.assertEqual(frozen["signal_id"], signal_id)
                self.assertEqual(frozen["boundaries"][0]["anchors"], [
                    {"bar_open_time_ms": 1000, "price": 12.0},
                    {"bar_open_time_ms": 301000, "price": 14.0},
                ])
                owner_button = notification.build_tradingview_keyboard(
                    "BTCUSDT", "5", signal_id=signal_id,
                )["inline_keyboard"][-1][0]
                query = parse_qs(urlsplit(owner_button["web_app"]["url"]).query)
                self.assertEqual(query["signal_id"], [signal_id])
                self.assertEqual(query["timeframe"], ["5m"])
                with patch.dict("os.environ", {
                    "BYBITSCANNER_TERMINAL_HTTPS_URL": "",
                }):
                    fallback = notification.build_tradingview_keyboard(
                        "BTCUSDT", "5", signal_id=signal_id,
                    )["inline_keyboard"][-1][0]
                self.assertEqual(
                    fallback["callback_data"], f"workspace:EDITOR:S:{token}")
                self.assertEqual(
                    telegram_review._parse_workspace_callback(
                        fallback["callback_data"])["source_token"], token)
                self.assertIsNone(load_frozen_signal_geometry(
                    "source-original:" + "f" * 24))

    def test_image_only_archive_unchanged_when_later_valid_geometry_gets_new_identity(self):
        """No phantom link for the first image; a distinct validated source is independently reopenable."""
        import hashlib
        import notification
        import tempfile
        from signal_archive import load_original_signal, load_frozen_signal_geometry

        image = b"same-original-wedge-chart"
        caption = "Original wedge"
        token = hashlib.sha256(
            b"BTCUSDT|5|" + image + caption.encode("utf-8")
        ).hexdigest()[:24]
        source_id = f"source-original:{token}"
        with tempfile.TemporaryDirectory() as root:
            chart = Path(root) / "chart.png"
            chart.write_bytes(image)
            with patch.dict("os.environ", {
                "BYBITSCANNER_SIGNAL_ARCHIVE_DIR": str(Path(root) / "archive"),
                "BYBITSCANNER_TERMINAL_HTTPS_URL": "",
                "BYBITSCANNER_WORKSPACE_URL": "",
            }, clear=True):
                handle, archived_image = notification.archive_source_chart(
                    symbol="BTCUSDT", timeframe="5", pattern="Falling Wedge",
                    text=caption, chart_path=chart,
                    geometry={"upper_line": {"model": "regression"}},
                    frozen_candles=None,
                )
                self.assertIsNone(handle)
                self.assertEqual(archived_image, image)
                self.assertIsNotNone(load_original_signal([source_id]))
                self.assertIsNone(load_frozen_signal_geometry(source_id))
                # A later validated geometry is a DIFFERENT source identity.
                # The immutable first image-only record must never gain phantom rays.
                class Candles:
                    def itertuples(self, index=False):
                        return iter((
                            SimpleNamespace(time=1000, open=10, high=12, low=8, close=11),
                            SimpleNamespace(time=301000, open=11, high=14, low=9, close=13),
                        ))
                good = {
                    "upper_line": {"model": "anchor", "anchor_index": 0,
                                   "second_index": 1, "anchor_price": 12, "second_price": 14},
                    "lower_line": {"model": "anchor", "anchor_index": 0,
                                   "second_index": 1, "anchor_price": 8, "second_price": 9},
                }
                handle2, _ = notification.archive_source_chart(
                    symbol="BTCUSDT", timeframe="5", pattern="Falling Wedge",
                    text=caption, chart_path=chart,
                    geometry=good, frozen_candles=Candles(),
                )
                self.assertIsNotNone(handle2)
                new_source_id = f"source-original:{handle2}"
                self.assertNotEqual(new_source_id, source_id)
                self.assertIsNone(load_frozen_signal_geometry(source_id))
                self.assertIsNotNone(load_frozen_signal_geometry(new_source_id))
                editor, terminal = notification.build_tradingview_keyboard(
                    "BTCUSDT", "5", signal_id=new_source_id,
                )["inline_keyboard"][-1]
                self.assertEqual(editor["callback_data"], f"workspace:EDITOR:S:{handle2}")
                self.assertEqual(terminal["callback_data"], f"workspace:TERMINAL:S:{handle2}")


if __name__ == "__main__":
    unittest.main()
