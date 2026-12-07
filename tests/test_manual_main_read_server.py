"""Offline tests: MAIN HTTP reads, no order routes, existing ingress owner-auth."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from terminal.runtime.manual_main_read_server import (
    HOST, MainReadHandler, checked_main_state_dir, serve,
)


class FakeMainAccounts:
    def __init__(self):
        self.refreshed = []
        self.selected = None

    def terminal_preference(self):
        return self.selected

    def save_terminal_preference(self, account_id):
        if account_id not in ("paper", "bybit-abc"):
            raise LookupError()
        self.selected = account_id
        return account_id

    def catalog(self):
        return {"accounts": [{"id": "bybit-abc", "display_name": "MAIN",
                               "provider": "BYBIT", "environment": "MAINNET",
                               "status": "DISCONNECTED"}]}

    def summary(self, account_id):
        if account_id != "bybit-abc":
            raise LookupError()
        return {"account_id": account_id, "positions": [{"symbol": "BTCUSDT"}], "orders": []}

    def execution_history(self, account_id, symbol):
        if account_id != "bybit-abc":
            raise LookupError()
        if symbol != "BTCUSDT":
            raise ValueError("invalid")
        return {"account_id": account_id, "symbol": symbol, "start_ms": 1,
                "end_ms": 604800001, "executions": []}

    def provision(self, display_name, api_key, api_secret):
        if not display_name or not api_key or not api_secret:
            raise ValueError("invalid")
        self.provisioned = (display_name, api_key, api_secret)
        return {"account_id": "bybit-abc", "created": True}

    def refresh(self, account_id):
        if account_id != "bybit-abc":
            raise LookupError()
        self.refreshed.append(account_id)
        return self.summary(account_id)


class MainStartupRefreshTests(unittest.TestCase):
    def test_serve_starts_read_refresh_without_waiting_for_exchange(self):
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        app = Mock()
        server = Mock()

        def refresh():
            started.set()
            if not release.wait(5):
                raise RuntimeError("startup refresh unexpectedly blocked serving")
            finished.set()

        def serving():
            try:
                self.assertTrue(started.wait(5))
                self.assertFalse(finished.is_set())
            finally:
                release.set()

        app.refresh_selected_on_startup.side_effect = refresh
        server.serve_forever.side_effect = serving
        with patch("terminal.runtime.manual_main_read_server.ThreadingHTTPServer",
                   return_value=server):
            serve(app, port=0)
        app.refresh_selected_on_startup.assert_called_once_with()
        server.serve_forever.assert_called_once_with()
        server.server_close.assert_called_once_with()
        self.assertTrue(finished.is_set())

    def test_refresh_failure_does_not_stop_gateway_or_log_private_data(self):
        app = Mock()
        app.refresh_selected_on_startup.side_effect = RuntimeError("private-data")
        server = Mock()
        with patch("terminal.runtime.manual_main_read_server.ThreadingHTTPServer",
                   return_value=server):
            with self.assertLogs("terminal.runtime.manual_main_read_server", level="WARNING") as logs:
                serve(app, port=0)
        app.refresh_selected_on_startup.assert_called_once_with()
        server.serve_forever.assert_called_once_with()
        self.assertIn("MAIN_STARTUP_REFRESH_FAILED", "\n".join(logs.output))
        self.assertNotIn("private-data", "\n".join(logs.output))


class MainReadGatewayTests(unittest.TestCase):
    def setUp(self):
        self.app = FakeMainAccounts()
        handler = type("TestMainReadHandler", (MainReadHandler,), {"accounts": self.app})
        self.server = ThreadingHTTPServer((HOST, 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://{HOST}:{self.server.server_address[1]}"
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.thread.join, 1)

    def request(self, path, *, method="GET", body=None):
        request = Request(self.url + path, method=method, data=body)
        try:
            with urlopen(request, timeout=2) as response:
                return response.status, json.load(response), response.headers
        except HTTPError as exc:
            return exc.code, json.load(exc), exc.headers

    def test_allowlist_supports_catalog_summary_and_read_refresh(self):
        status, catalog, headers = self.request("/api/manual-main/accounts")
        self.assertEqual(status, 200)
        self.assertEqual(catalog["accounts"][0]["provider"], "BYBIT")
        self.assertEqual(headers["Cache-Control"], "no-store")
        status, detail, _ = self.request("/api/manual-main/accounts/bybit-abc/summary")
        self.assertEqual((status, detail["summary"]["positions"][0]["symbol"]), (200, "BTCUSDT"))
        status, refreshed, _ = self.request(
            "/api/manual-main/accounts/bybit-abc/refresh", method="POST", body=b"",
        )
        self.assertEqual((status, refreshed["summary"]["account_id"]), (200, "bybit-abc"))
        self.assertEqual(self.app.refreshed, ["bybit-abc"])
        status, health, _ = self.request("/api/manual-main/health")
        self.assertEqual((status, health["trading_enabled"]), (200, False))

    def test_terminal_preference_is_owner_origin_scoped_and_does_not_refresh(self):
        route = "/api/manual-main/terminal-preference"
        self.assertIsNone(self.request(route)[1]["account_id"])
        body = b'{"account_id":"bybit-abc"}'
        self.assertEqual(self.request(route, method="POST", body=body)[0], 403)
        def save(payload):
            return self.request_with_origin(payload, route=route)
        self.assertEqual(save(body)[0], 200)
        self.assertEqual(self.request(route)[1]["account_id"], "bybit-abc")
        self.assertEqual(save(b'{"account_id":"bybit-missing"}')[0], 404)
        self.assertEqual(save(b'{"account_id":"paper","mode":"AUTOPILOT"}')[0], 400)
        self.assertEqual(self.request(route)[1]["account_id"], "bybit-abc")
        self.assertEqual(save(b'{"account_id":"paper"}')[0], 200)
        self.assertEqual(self.request(route)[1]["account_id"], "paper")
        self.assertEqual(self.app.refreshed, [])

    def test_execution_history_get_only_and_validated_scope(self):
        route = "/api/manual-main/accounts/bybit-abc/executions"
        status, payload, headers = self.request(route + "?symbol=BTCUSDT")
        self.assertEqual((status, payload["account_id"], payload["executions"]),
                         (200, "bybit-abc", []))
        self.assertEqual(headers["Cache-Control"], "no-store")
        for suffix in ("", "?symbol=BTCUSDT&symbol=ETHUSDT", "?symbol=ETHUSDT"):
            self.assertEqual(self.request(route + suffix)[0], 400)
        self.assertEqual(self.request(route.replace("bybit-abc", "bybit-unknown") + "?symbol=BTCUSDT")[0], 404)
        self.assertEqual(self.request(route + "?symbol=BTCUSDT", method="POST", body=b"")[0], 405)
        with patch.object(self.app, "execution_history", side_effect=RuntimeError("private-data")):
            status, payload, _ = self.request(route + "?symbol=BTCUSDT")
            self.assertEqual((status, payload["error"]), (503, "main_execution_history_unavailable"))
            self.assertNotIn("private-data", repr(payload))

    def test_no_trading_or_credential_post_and_no_paper_routes(self):
        for path in ("/api/manual-main/order",
                     "/api/live/market", "/api/market", "/api/manual-main/close-all"):
            status, result, _ = self.request(path, method="POST", body=b"{}")
            self.assertEqual(status, 405)
            self.assertEqual(result["error"], "read_only_gateway")
        status, result, _ = self.request("/api/manual-main/accounts/bybit-abc/refresh",
                                         method="POST", body=b'{"api_key":"secret"}')
        self.assertEqual((status, result["error"]), (400, "unexpected_payload"))
        self.assertEqual(self.app.refreshed, [])
        for path in ("/api/accounts", "/api/manual-main/accounts/paper/summary",
                     "/api/manual-main/accounts/bybit-%2Fetc/summary"):
            status, _, _ = self.request(path)
            self.assertEqual(status, 404)

    def test_same_origin_provisioning_and_no_secret_echo(self):
        payload = json.dumps({"display_name": "Main", "api_key": "private-key", "api_secret": "private-secret"}).encode()
        # Without a matching HTTPS origin, credential parsing is never reached.
        status, result, _ = self.request("/api/manual-main/accounts", method="POST", body=payload)
        self.assertEqual((status, result["error"]), (403, "origin_required"))
        self.assertFalse(hasattr(self.app, "provisioned"))
        with self.assertLogs("terminal.runtime.manual_main_read_server", level="WARNING") as captured:
            status, result, _ = self.request_with_origin(payload)
        self.assertEqual(len(captured.output), 1)
        self.assertIn("stage=HTTP_RECEIVED", captured.output[0])
        self.assertNotIn("private-key", captured.output[0])
        self.assertNotIn("private-secret", captured.output[0])
        self.assertNotIn("bybit-abc", captured.output[0])
        self.assertEqual((status, result["account_id"]), (201, "bybit-abc"))
        self.assertNotIn("private-key", str(result))
        self.assertNotIn("private-secret", str(result))
        self.assertEqual(self.app.provisioned, ("Main", "private-key", "private-secret"))
        for invalid in (b"{}", b"[]", b"{", b"{}" + b"x" * 9000):
            status, result, _ = self.request_with_origin(invalid)
            self.assertNotEqual(status, 201)
            self.assertNotIn("private-secret", str(result))

    def request_with_origin(self, body, *, route="/api/manual-main/accounts"):
        req = Request(self.url + route, data=body, method="POST",
                      headers={"Content-Type": "application/json",
                               "Origin": "https://127.0.0.1:" + str(self.server.server_address[1])})
        try:
            with urlopen(req, timeout=2) as response:
                return response.status, json.load(response), response.headers
        except HTTPError as exc:
            return exc.code, json.load(exc), exc.headers

    def test_private_main_state_directory_does_not_alias_paper_parent(self):
        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            main = base / "main"
            main.mkdir(mode=0o700)
            paper = base / "paper"
            paper.mkdir(mode=0o700)
            with patch.dict(os.environ, {"BYBITSCANNER_PAPER_DB": str(paper / "paper.sqlite3")}):
                self.assertEqual(checked_main_state_dir(str(main)), main)
                with self.assertRaisesRegex(RuntimeError, "collision"):
                    checked_main_state_dir(str(paper))
            main.chmod(0o755)
            with self.assertRaisesRegex(RuntimeError, "not_private"):
                checked_main_state_dir(str(main))
            with self.assertRaises(RuntimeError):
                checked_main_state_dir("")
            with self.assertRaises(RuntimeError):
                checked_main_state_dir("relative-directory")

    def test_manual_main_systemd_unit_has_independent_opt_in_boot_target(self):
        unit = Path("deploy/systemd/bybitscanner-manual-main-read.service").read_text()
        self.assertIn("StateDirectory=bybitscanner-manual-main", unit)
        self.assertIn("StateDirectoryMode=0700", unit)
        self.assertIn("ProtectSystem=strict", unit)
        self.assertIn("Restart=on-failure", unit.splitlines())
        self.assertIn("RestartSec=5s", unit.splitlines())
        self.assertIn("StartLimitIntervalSec=60", unit.splitlines())
        self.assertIn("StartLimitBurst=5", unit.splitlines())
        self.assertIn("ExecStartPre=/opt/BybitScanner/venv/bin/python -m tools.vps_release_identity verify", unit.splitlines())
        self.assertNotIn("BYBITSCANNER_MANUAL_MAIN_TRADING_ENABLED=1", unit)
        self.assertNotIn("BYBITSCANNER_MANUAL_MAIN_MAX_ORDER_USDT", unit)
        self.assertEqual(unit.split("[Install]\n", 1)[1].strip(), "WantedBy=multi-user.target")
        self.assertNotIn("BYBITSCANNER_PAPER_DB", unit)
        self.assertNotIn("stop_robot_runtime", unit)
        self.assertNotIn("bybitscanner-paper-backend.service", unit)
        self.assertIn("terminal.runtime.manual_main_read_server", unit)

    def test_nginx_routing_requires_telegram_owner_auth(self):
        config = Path("deploy/terminal_ingress/nginx-authenticated.conf").read_text()
        route = config.split("location ^~ /api/manual-main/ {", 1)[1].split("}", 1)[0]
        self.assertIn("auth_request /_auth;", route)
        self.assertIn("proxy_pass http://127.0.0.1:8771;", route)
        self.assertLess(config.index("location ^~ /api/manual-main/"), config.index("location /api/"))
        self.assertNotIn("listen 0.0.0.0", config)


if __name__ == "__main__":
    unittest.main()
