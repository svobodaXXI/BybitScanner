"""Contract checks for the opt-in send-only Telegram Gateway."""
import os
import unittest
from unittest.mock import patch, MagicMock

import telegram_bot
import telegram_gateway_client as gateway


class TelegramGatewayTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {
            "BYBITSCANNER_TELEGRAM_GATEWAY_URL": "https://relay.example.org/v1/send",
            "BYBITSCANNER_TELEGRAM_GATEWAY_SECRET": "x" * 48,
            "TELEGRAM_CHAT_ID": "12345",
            "HTTPS_PROXY": "socks5h://127.0.0.1:10809",
            "BYBITSCANNER_TELEGRAM_GATEWAY_PROXY_URL": "",
        })
        self.env.start()

    def tearDown(self):
        self.env.stop()

    @patch("telegram_gateway_client.requests.Session")
    def test_send_uses_gateway_without_legacy_proxy(self, session_cls):
        response = MagicMock(status_code=200)
        def result():
            args = session_cls.return_value.post.call_args
            return {"ok": True, "event_id": args.kwargs["json"]["event_id"],
                    "stage": "accepted_by_telegram_api", "telegram_message_id": 99}
        response.json.side_effect = result
        session_cls.return_value.post.return_value = response

        result = telegram_bot.send_message("unused-token", "12345", "hello")
        self.assertTrue(result["ok"])
        self.assertEqual(result["result"]["message_id"], 99)
        self.assertIs(session_cls.return_value.trust_env, False)
        self.assertTrue(session_cls.return_value.post.call_args.args[0].endswith("/v1/send"))

    @patch("telegram_gateway_client.requests.Session")
    def test_explicit_local_proxy_covers_all_gateway_requests(self, session_cls):
        from tempfile import TemporaryDirectory
        from pathlib import Path

        proxy = "socks5h://gateway:" + "a" * 32 + "@127.0.0.1:18769"
        post = session_cls.return_value.post
        response = MagicMock(status_code=200, headers={})

        def result():
            payload = post.call_args.kwargs.get("json", {})
            return {"ok": True, "event_id": payload.get("event_id"),
                    "stage": "accepted_by_telegram_api",
                    "telegram_message_id": 99, "result": []}

        response.json.side_effect = result
        post.return_value = response
        with patch.dict(os.environ, {"BYBITSCANNER_TELEGRAM_GATEWAY_PROXY_URL": proxy}):
            with TemporaryDirectory() as root:
                photo = Path(root) / "signal.png"
                photo.write_bytes(b"png")
                operations = (
                    lambda: gateway.send_text("12345", "hello"),
                    lambda: gateway.get_updates(timeout=30),
                    lambda: gateway.bot_method("getChatMenuButton"),
                    lambda: gateway.send_photo_file_id("12345", "existing-file-id"),
                    lambda: gateway.send_photo_upload("12345", photo),
                )
                for operation in operations:
                    session_cls.return_value.proxies = {}
                    operation()
                    self.assertEqual(session_cls.return_value.proxies, {"https": proxy})
                    self.assertIs(session_cls.return_value.trust_env, False)
                    self.assertIs(post.call_args.kwargs["allow_redirects"], False)
        self.assertEqual(post.call_count, 5)

    @patch("telegram_gateway_client.requests.Session")
    def test_invalid_local_proxy_fails_before_network(self, session_cls):
        invalid = (
            "https://external.example.org:443",
            "socks5://gateway:" + "a" * 32 + "@127.0.0.1:18769",
            "socks5h://gateway:" + "a" * 32 + "@external.example.org:18769",
            "socks5h://gateway:" + "a" * 32 + "@127.0.0.1:65536",
            "socks5h://127.0.0.1:18769",
        )
        for proxy in invalid:
            with self.subTest(proxy=proxy):
                with patch.dict(os.environ, {"BYBITSCANNER_TELEGRAM_GATEWAY_PROXY_URL": proxy}):
                    with self.assertRaisesRegex(gateway.TelegramGatewayError, "invalid Gateway local proxy"):
                        gateway.send_text("12345", "hello")
        session_cls.assert_not_called()

    @patch("telegram_gateway_client.requests.Session")
    def test_configured_local_proxy_failure_never_falls_back(self, session_cls):
        proxy = "socks5h://gateway:" + "a" * 32 + "@127.0.0.1:18769"
        post = session_cls.return_value.post
        post.side_effect = gateway.requests.ConnectionError()
        with patch.dict(os.environ, {"BYBITSCANNER_TELEGRAM_GATEWAY_PROXY_URL": proxy}):
            with patch("time.sleep"):
                with self.assertRaises(gateway.TelegramGatewayError):
                    gateway.send_text("12345", "hello")
        self.assertEqual(post.call_count, 2)
        self.assertEqual(session_cls.return_value.proxies, {"https": proxy})
        self.assertIs(session_cls.return_value.trust_env, False)

    @patch("telegram_gateway_client.requests.Session")
    def test_forbid_unapproved_recipient_and_invalid_keyboard(self, session_cls):
        with self.assertRaises(gateway.TelegramGatewayError):
            telegram_bot.send_message("unused-token", "99999", "hello")
        with self.assertRaises(gateway.TelegramGatewayError):
            telegram_bot.send_message("unused-token", "12345", "hello", "invalid keyboard")
        session_cls.assert_not_called()

    @patch("telegram_gateway_client.requests.Session")
    def test_photo_with_keyboard_is_one_gateway_request(self, session_cls):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        response = MagicMock(status_code=200)
        response.json.return_value = {"ok": True, "result": {"message_id": 11}}
        session_cls.return_value.post.return_value = response
        markup = {"inline_keyboard": [[{"text": "К сигналу", "callback_data": "signal:123"}]]}
        with TemporaryDirectory() as root:
            path = Path(root) / "signal.png"
            path.write_bytes(b"PNG")
            result = gateway.send_photo_upload("12345", path, caption="🪞 MIRROR · ALCHUSDT · 5m", reply_markup=markup)
        self.assertTrue(result["ok"])
        self.assertEqual(session_cls.return_value.post.call_count, 1)
        args = session_cls.return_value.post.call_args
        self.assertTrue(args.args[0].endswith("/v1/photo-card"))
        self.assertEqual(args.kwargs["data"]["caption"], "🪞 MIRROR · ALCHUSDT · 5m")
        self.assertEqual(args.kwargs["files"]["photo"][1], b"PNG")
        import json
        self.assertEqual(json.loads(args.kwargs["data"]["reply_markup"]), markup)

    @patch("telegram_gateway_client.requests.Session")
    def test_file_id_repost_with_keyboard_is_one_gateway_request(self, session_cls):
        response = MagicMock(status_code=200)
        response.json.return_value = {"ok": True, "result": {"message_id": 55}}
        session_cls.return_value.post.return_value = response
        markup = {"inline_keyboard": [[{"text": "TradingView", "url": "https://example.org"}]]}
        result = gateway.send_photo_file_id("12345", "existing-file-id", caption="🔁 ДУБЛИРОВАНИЕ", reply_markup=markup)
        self.assertTrue(result["ok"])
        self.assertEqual(session_cls.return_value.post.call_count, 1)
        args = session_cls.return_value.post.call_args
        self.assertTrue(args.args[0].endswith("/v1/photo-card"))
        self.assertEqual(args.kwargs["json"]["caption"], "🔁 ДУБЛИРОВАНИЕ")
        self.assertEqual(args.kwargs["json"]["reply_markup"], markup)

    @patch("telegram_gateway_client.requests.Session")
    def test_photo_failure_has_no_split_fallback_or_duplicate_upload(self, session_cls):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        response = MagicMock(status_code=404)
        response.json.return_value = {"ok": False, "error": "not_found"}
        session_cls.return_value.post.return_value = response
        with TemporaryDirectory() as root:
            path = Path(root) / "signal.png"
            path.write_bytes(b"PNG")
            with patch.object(gateway, "send_text") as send_text:
                with self.assertRaises(gateway.TelegramGatewayError):
                    gateway.send_photo_upload("12345", path, caption="🪞 MIRROR", reply_markup={"inline_keyboard": []})
                send_text.assert_not_called()
        self.assertEqual(session_cls.return_value.post.call_count, 1)

    @patch("telegram_gateway_client.requests.Session")
    def test_poll_transport_error_reports_only_exception_class(self, session_cls):
        session_cls.return_value.post.side_effect = gateway.requests.ConnectTimeout(
            "must-not-leak"
        )
        with self.assertRaises(gateway.TelegramGatewayError) as raised:
            gateway.get_updates(timeout=30)
        message = str(raised.exception)
        self.assertIn(
            "exception=ConnectTimeout, status=unavailable, "
            "content_type=unavailable", message
        )
        self.assertNotIn("must-not-leak", message)
        self.assertNotIn("relay.example.org", message)

    @patch("telegram_gateway_client.requests.Session")
    def test_poll_non_json_reports_status_and_content_type_only(self, session_cls):
        response = MagicMock(
            status_code=404,
            headers={"content-type": "text/plain; charset=utf-8"},
        )
        response.json.side_effect = ValueError("must-not-leak")
        session_cls.return_value.post.return_value = response
        with self.assertRaises(gateway.TelegramGatewayError) as raised:
            gateway.get_updates(timeout=30)
        message = str(raised.exception)
        self.assertIn(
            "exception=ValueError, status=404, content_type=text/plain", message
        )
        self.assertNotIn("must-not-leak", message)
        self.assertNotIn("relay.example.org", message)

    @patch("telegram_gateway_client.requests.Session")
    def test_poll_json_rejection_reports_status_and_content_type(self, session_cls):
        response = MagicMock(
            status_code=401,
            headers={"content-type": "application/json; charset=utf-8"},
        )
        response.json.return_value = {"ok": False, "error": "unauthorized"}
        session_cls.return_value.post.return_value = response
        with self.assertRaises(gateway.TelegramGatewayError) as raised:
            gateway.get_updates(timeout=30)
        message = str(raised.exception)
        self.assertIn(
            "exception=none, status=401, content_type=application/json", message
        )
        self.assertNotIn("unauthorized", message)

    @patch("telegram_gateway_client.requests.Session")
    def test_fail_closed_no_direct_fallback(self, session_cls):
        session_cls.return_value.post.side_effect = gateway.requests.ConnectionError()
        with self.assertRaises(gateway.TelegramGatewayError):
            telegram_bot.send_message("unused-token", "12345", "hello")
        self.assertEqual(session_cls.return_value.post.call_count, 2)



    @patch("telegram_gateway_client.requests.Session")
    def test_gateway_auth_401_fails_without_retry_or_secret_logging(self, session_cls):
        response = MagicMock(status_code=401, headers={})
        response.json.return_value = {"error": "secret-must-not-leak"}
        session_cls.return_value.post.return_value = response
        with self.assertRaises(gateway.TelegramGatewayError) as raised:
            gateway.send_text("12345", "hello")
        self.assertIn("class=PERMANENT_AUTH, status=401", str(raised.exception))
        self.assertNotIn("secret", str(raised.exception))
        self.assertEqual(session_cls.return_value.post.call_count, 1)

    @patch("telegram_gateway_client.requests.Session")
    def test_gateway_rate_limit_respects_long_retry_after_without_blocking(self, session_cls):
        response = MagicMock(status_code=429, headers={"Retry-After": "30"})
        session_cls.return_value.post.return_value = response
        with patch("time.sleep") as sleep:
            with self.assertRaises(gateway.TelegramGatewayError) as raised:
                gateway.send_text("12345", "hello")
        self.assertIn("class=RATE_LIMIT, status=429, retry_after=30s", str(raised.exception))
        self.assertEqual(session_cls.return_value.post.call_count, 1)
        sleep.assert_not_called()

    @patch("telegram_gateway_client.requests.Session")
    def test_rate_limit_requests_headers_short_retry_is_honored(self, session_cls):
        # requests.Response.headers is a CaseInsensitiveDict, not a plain dict.
        from requests.structures import CaseInsensitiveDict

        limited = MagicMock(
            status_code=429,
            headers=CaseInsensitiveDict({"retry-after": "1"}),
        )
        accepted = MagicMock(
            status_code=200,
            headers=CaseInsensitiveDict(),
        )
        def accepted_result():
            args = session_cls.return_value.post.call_args
            return {"ok": True, "event_id": args.kwargs["json"]["event_id"],
                    "stage": "accepted_by_telegram_api", "telegram_message_id": 22}
        accepted.json.side_effect = accepted_result
        session_cls.return_value.post.side_effect = [limited, accepted]
        with patch("time.sleep") as sleep:
            result = gateway.send_text("12345", "recovered")
        self.assertTrue(result["ok"])
        self.assertEqual(session_cls.return_value.post.call_count, 2)
        sleep.assert_called_once_with(1)
        sent = [call.kwargs["json"]["event_id"]
                for call in session_cls.return_value.post.call_args_list]
        self.assertEqual(sent[0], sent[1])

    @patch("telegram_gateway_client.requests.Session")
    def test_photo_transient_http_retries_same_frozen_image_once(self, session_cls):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        failed = MagicMock(status_code=503, headers={})
        ok = MagicMock(status_code=200, headers={})
        ok.json.return_value = {"ok": True, "result": {"message_id": 7}}
        session_cls.return_value.post.side_effect = [failed, ok]
        with TemporaryDirectory() as root:
            file = Path(root) / "immutable.png"
            file.write_bytes(b"same-geometry-image")
            with patch("time.sleep") as sleep:
                result = gateway.send_photo_upload("12345", file, caption="original")
        self.assertTrue(result["ok"])
        self.assertEqual(session_cls.return_value.post.call_count, 2)
        sent = [call.kwargs["files"]["photo"][1] for call in session_cls.return_value.post.call_args_list]
        self.assertEqual(sent, [b"same-geometry-image"] * 2)
        sleep.assert_called_once()

    @patch("telegram_gateway_client.requests.Session")
    def test_photo_invalid_json_does_not_retry_unknown_delivery(self, session_cls):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        response = MagicMock(status_code=200, headers={})
        response.json.side_effect = ValueError("private-token-must-not-leak")
        session_cls.return_value.post.return_value = response
        with TemporaryDirectory() as root:
            file = Path(root) / "immutable.png"
            file.write_bytes(b"png")
            with self.assertRaises(gateway.TelegramGatewayError) as raised:
                gateway.send_photo_upload("12345", file)
        self.assertIn("class=UNKNOWN_DELIVERY, status=200", str(raised.exception))
        self.assertNotIn("private-token", str(raised.exception))
        self.assertEqual(session_cls.return_value.post.call_count, 1)





    @patch("telegram_gateway_client.requests.Session")
    def test_owner_approval_unknown_send_never_retries(self, session_cls):
        session_cls.return_value.post.side_effect = gateway.requests.ConnectTimeout("lost")
        with self.assertRaises(gateway.requests.ConnectTimeout):
            gateway.send_text("12345", "Exact PAPER approval", retry=False)
        self.assertEqual(session_cls.return_value.post.call_count, 1)


    @patch("telegram_gateway_client.requests.Session")
    def test_scanner_transport_backoff_shared_by_text_and_photo(self, session_cls):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        accepted = MagicMock(status_code=200, headers={})
        accepted.json.return_value = {"ok": True, "result": {"message_id": 7}}
        post = session_cls.return_value.post
        post.side_effect = [gateway.requests.ReadTimeout("lost"), accepted]
        with TemporaryDirectory() as root:
            file = Path(root) / "immutable.png"
            file.write_bytes(b"png")
            with patch("time.monotonic", return_value=100.0) as clock:
                with gateway.scanner_delivery_budget():
                    with self.assertRaisesRegex(gateway.TelegramGatewayError, "TRANSIENT_TRANSPORT"):
                        gateway.send_text("12345", "signal")
                    with self.assertRaisesRegex(gateway.TelegramGatewayError, "SCANNER_TRANSPORT_BACKOFF"):
                        gateway.send_photo_upload("12345", file)
                    self.assertEqual(post.call_count, 1)
                    clock.return_value = 160.0
                    self.assertTrue(gateway.send_photo_upload("12345", file)["ok"])
                self.assertEqual(post.call_count, 2)

    @patch("telegram_gateway_client.requests.Session")
    def test_scanner_http_backoff_does_not_leak_to_other_callers(self, session_cls):
        failed = MagicMock(status_code=503, headers={})
        post = session_cls.return_value.post
        post.return_value = failed
        with patch("time.monotonic", return_value=100.0):
            with gateway.scanner_delivery_budget():
                with self.assertRaisesRegex(gateway.TelegramGatewayError, "TRANSIENT_HTTP"):
                    gateway.send_text("12345", "signal")
                with self.assertRaisesRegex(gateway.TelegramGatewayError, "SCANNER_TRANSPORT_BACKOFF"):
                    gateway.send_text("12345", "next signal")
                self.assertEqual(post.call_count, 1)
            with patch("time.sleep"):
                with self.assertRaisesRegex(gateway.TelegramGatewayError, "TRANSIENT_HTTP"):
                    gateway.send_text("12345", "ordinary notice")
            self.assertEqual(post.call_count, 3)


if __name__ == "__main__":
    unittest.main()
