import json
import os
from pathlib import Path
import socket
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import call, patch

from terminal.domain.models import Symbol, TradingAccountId
from terminal.persistence.sqlite_store import RobotCandidateRecord, SQLiteStore
# Runtime config.py is local and may contain secrets; unit tests own this
# import dependency and restore the module registry immediately afterward.
_previous_config = sys.modules.get("config")
sys.modules["config"] = ModuleType("config")
try:
    import telegram_monitoring as monitoring
finally:
    if _previous_config is None:
        sys.modules.pop("config", None)
    else:
        sys.modules["config"] = _previous_config


def _intent_result(intent, outcome, blocked_by=(), final=None):
    from tools.runtime_intent import BootstrapResult

    return BootstrapResult(intent, outcome, outcome, final=final or {}, blocked_by=blocked_by)


class TelegramMonitoringTests(unittest.TestCase):
    def setUp(self):
        monitoring._published_commands = None
        monitoring._menu_commands_retry_after = 0.0
        monitoring._menu_button_check_after = 0.0
        monitoring._TELEGRAM_METHOD_ERROR_COUNTS.clear()
        monitoring._TELEGRAM_METHOD_NEXT_REPORT = 0.0
        for key, value in (("TELEGRAM_CHAT_ID", "123"), ("TELEGRAM_TOKEN", "test")):
            fixture = patch.object(monitoring.config, key, value, create=True)
            fixture.start()
            self.addCleanup(fixture.stop)

    def _record(self, *, phase="WAITING_RETEST", execution=None, candidate_id="cand-1"):
        state = {
            "phase": phase,
            "pattern": "Falling Wedge",
            "direction": "LONG",
        }
        if execution is not None:
            state["execution"] = execution
        return RobotCandidateRecord(
            candidate_id=candidate_id,
            trading_account_id=TradingAccountId("paper"),
            symbol=Symbol("1000NEIROCTOUSDT"),
            status="APPROVED",
            signal_snapshot={
                "symbol": "1000NEIROCTOUSDT",
                "pattern": "Falling Wedge",
                "quality": "B Setup",
                "potential": {"signed_percent": 0.76},
            },
            snapshot_sha256="abc",
            robot_state=state,
            state_revision=1,
            approved_at_ms=1,
            updated_at_ms=2,
        )

    def test_source_callback_is_bounded_and_owner_scoped(self):
        record = self._record(candidate_id="signal-" + "x" * 70)
        callback = monitoring._signal_button(record.candidate_id)
        self.assertLessEqual(len(callback["callback_data"].encode()), 64)
        self.assertEqual(
            monitoring.parse_monitor_callback(callback["callback_data"]),
            {"action": "source", "token": monitoring._candidate_callback_token(record.candidate_id)},
        )
        self.assertIsNone(monitoring.parse_monitor_callback("monitor:s:invalid"))
        view = SimpleNamespace(
            symbol="FLOWUSDT", chart_candle_minutes=5,
            trade=SimpleNamespace(candidate_id=record.candidate_id),
        )
        self.assertEqual(
            monitoring.build_position_card_markup(view)["inline_keyboard"][0][0]["callback_data"],
            callback["callback_data"],
        )
        self.assertNotIn(
            "К сигналу",
            str(monitoring.build_position_card_markup(SimpleNamespace(
                symbol="FLOWUSDT", chart_candle_minutes=5, trade=None,
            ))),
        )

    @patch("telegram_monitoring._send_chart_card", return_value=True)
    @patch("telegram_monitoring._load_candidate_candles")
    @patch("telegram_monitoring.SQLiteStore.open")
    @patch("telegram_monitoring.telegram_bot.send_message")
    def test_candidate_card_is_fresh_chart_with_source_and_refresh(
        self, send_message, open_store, candles, send_chart,
    ):
        record = self._record()
        open_store.return_value.__enter__.return_value.get_robot_candidate.return_value = record
        candles.return_value = (
            monitoring._candidate_view(record), object(), "Цена: 0.562 · свеча 18.10 12:40 UTC",
        )
        monitoring._send_candidate_card(123, record.candidate_id)
        send_chart.assert_called_once()
        self.assertIn("Цена: 0.562", send_chart.call_args.args[3])
        markup = send_chart.call_args.args[4]
        self.assertEqual(markup["inline_keyboard"][0][0]["text"], "↩️ К сигналу")
        self.assertEqual(markup["inline_keyboard"][1][0]["text"], "🔄 Обновить график")
        send_message.assert_not_called()

    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring._robot_store")
    def test_source_is_read_only_and_supports_closed_candidates(self, store, send):
        record = self._record()
        record = monitoring.replace(record, status="CLOSED")
        store.return_value.__enter__.return_value.load_robot_candidates.return_value = (record,)
        with tempfile.TemporaryDirectory() as empty_archive, \
                patch.dict(os.environ, {"BYBITSCANNER_SIGNAL_ARCHIVE_DIR": empty_archive}), \
                patch.object(monitoring, "_load_candidate_candles",
                             return_value=(monitoring._candidate_view(record), None,
                                           "Исторические свечи сигнала недоступны")):
            monitoring._send_source_signal_card(
                123, monitoring._candidate_callback_token(record.candidate_id),
            )
        self.assertIn("Оригинал сигнала по 1000NEIROCTOUSDT не сохранён", send.call_args.args[1])
        self.assertIn("Исторические свечи сигнала недоступны", send.call_args.args[1])

    def test_frozen_source_chart_excludes_unclosed_and_future_bars(self):
        import pandas as pd

        record = self._record()
        as_of = 1_800_000
        record.signal_snapshot["decision_time_ms"] = as_of
        record.signal_snapshot["scanner_source_timeframe"] = "5"
        candles = pd.DataFrame({
            "time": [900_000, 1_200_000, 1_500_000, 1_800_000],
            "close": [1.0, 2.0, 3.0, 4.0],
        })
        api = ModuleType("bybit_api")
        api.get_candles = lambda *args, **kwargs: candles
        with patch.dict(sys.modules, {"bybit_api": api}):
            view, actual, text = monitoring._load_candidate_candles(record, source=True)
        self.assertEqual(view.chart_candle_minutes, 5)
        self.assertEqual(actual["time"].tolist(), [900_000, 1_200_000, 1_500_000])
        self.assertIn("Сохранённая геометрия", text)

    @patch("telegram_monitoring._send_source_signal_card")
    @patch("telegram_monitoring._answer_callback")
    def test_source_navigation_respects_owner_authorization(self, answer, source):
        token = "0123456789abcdef"
        callback = {
            "id": "cb", "from": {"id": "456"},
            "message": {"chat": {"id": 123}},
            "data": "monitor:s:" + token,
        }
        self.assertTrue(monitoring._process_monitor_callback(callback))
        source.assert_not_called()
        callback["from"]["id"] = "123"
        self.assertTrue(monitoring._process_monitor_callback(callback))
        source.assert_called_once_with(123, token)

    def test_phase_labels_are_human_readable(self):
        self.assertEqual(monitoring._phase_label(self._record(phase="WAITING_BREAKOUT")), "Ожидание пробоя")
        self.assertEqual(monitoring._phase_label(self._record(phase="WAITING_RETEST")), "Ожидание ретеста")
        self.assertEqual(monitoring._phase_label(self._record(phase="RETEST_DETECTED")), "Ретест обнаружен")

    def test_limit_order_takes_priority_over_retest_label(self):
        record = self._record(
            phase="RETEST_DETECTED",
            execution={"limit_order_id": "paper-limit-1"},
        )
        self.assertEqual(monitoring._phase_label(record), "Лимитный ордер выставлен")

    def test_candidate_keyboard_uses_bounded_callback_token(self):
        record = self._record(candidate_id="box-robot-" + "a" * 64)
        keyboard = monitoring.build_candidate_keyboard((record,))
        button = keyboard["inline_keyboard"][0][0]
        token = monitoring._candidate_callback_token(record.candidate_id)
        self.assertEqual(button["callback_data"], "monitor:c:" + token)
        self.assertLessEqual(len(button["callback_data"].encode("utf-8")), 64)
        self.assertIn("1000NEIROCTOUSDT", button["text"])
        self.assertEqual(
            monitoring._resolve_candidate_callback_token(token, (record,)),
            record,
        )

    @patch("telegram_monitoring.telegram_bot.send_message", return_value={"ok": True})
    @patch("telegram_monitoring._load_active_candidates")
    def test_large_candidate_list_is_bounded_and_all_candidates_reachable(self, load, send):
        records = tuple(self._record(candidate_id=f"cand-{i}") for i in range(188))
        load.return_value = records
        seen = []
        for page in range(7):
            monitoring._send_candidate_list(123, page)
            self.assertIn("Активных кандидатов: 188", send.call_args.args[2])
            self.assertIn(f"Страница {page + 1}/7", send.call_args.args[2])
            buttons = [button for row in send.call_args.kwargs["reply_markup"]["inline_keyboard"]
                       for button in row]
            self.assertLessEqual(len(buttons), 33)
            callbacks = [button["callback_data"] for button in buttons]
            if page < 6:
                self.assertIn(f"monitor:page:{page + 1}", callbacks)
            if page > 0:
                self.assertIn(f"monitor:page:{page - 1}", callbacks)
            seen.extend(value for value in callbacks if value.startswith("monitor:c:"))
        self.assertEqual(seen, ["monitor:c:" + monitoring._candidate_callback_token(r.candidate_id)
                                for r in records])
        # A stale page after candidates are removed lands on the last available page.
        load.return_value = records[:31]
        monitoring._send_candidate_list(123, 6)
        self.assertIn("Страница 2/2", send.call_args.args[2])
        load.return_value = ()
        monitoring._send_candidate_list(123, 6)
        self.assertIn("Активных кандидатов сейчас нет", send.call_args.args[2])

    @patch("telegram_monitoring._send_candidate_list")
    @patch("telegram_monitoring._answer_callback")
    def test_candidate_page_navigation_respects_owner(self, answer, send):
        callback = {"id": "cb", "from": {"id": 456},
                    "message": {"chat": {"id": 123}}, "data": "monitor:page:2"}
        self.assertTrue(monitoring._process_monitor_callback(callback))
        send.assert_not_called()
        callback["from"]["id"] = 123
        callback["message"]["chat"]["id"] = -100
        self.assertTrue(monitoring._process_monitor_callback(callback))
        send.assert_not_called()
        callback["message"]["chat"]["id"] = 123
        self.assertTrue(monitoring._process_monitor_callback(callback))
        send.assert_called_once_with(123, 2)

    def test_parse_monitor_callbacks(self):
        token = "0123456789abcdef"
        self.assertEqual(monitoring.parse_monitor_callback("monitor:list"), {"action": "list"})
        self.assertEqual(monitoring.parse_monitor_callback("monitor:page:2"), {"action": "list", "page": 2})
        for invalid in ("", "-1", "+1", "1.5", "９", "1234567890"):
            self.assertIsNone(monitoring.parse_monitor_callback("monitor:page:" + invalid))
        self.assertEqual(
            monitoring.parse_monitor_callback("monitor:c:" + token),
            {"action": "candidate", "token": token},
        )
        self.assertEqual(
            monitoring.parse_monitor_callback("monitor:candidate:cand-1"),
            {"action": "candidate", "candidate_id": "cand-1"},
        )
        self.assertIsNone(monitoring.parse_monitor_callback("monitor:c:short"))
        self.assertIsNone(monitoring.parse_monitor_callback("robot:approve:cand-1"))

    def test_candidate_callback_token_collision_fails_closed(self):
        first = self._record(candidate_id="cand-1")
        second = self._record(candidate_id="cand-2")
        with patch.object(monitoring, "_candidate_callback_token", return_value="0" * 16):
            self.assertIsNone(
                monitoring._resolve_candidate_callback_token("0" * 16, (first, second))
            )

    @patch("telegram_monitoring.telegram_bot.send_message")
    @patch("telegram_monitoring._load_active_candidates")
    def test_candidate_list_surfaces_telegram_rejection(self, load, send):
        load.return_value = (self._record(candidate_id="box-robot-" + "a" * 64),)
        send.return_value = {"ok": False, "error_code": 400, "description": "Bad Request"}

        with self.assertRaisesRegex(RuntimeError, "candidate list sendMessage failed"):
            monitoring._send_candidate_list(123)

    def test_robot_runtime_statuses_are_short_and_localized(self):
        cases = (
            ("ROBOT_RUNNING", "READY", "Запущен / Готов"),
            ("ROBOT_RUNNING", "PAUSED", "Запущен / Пауза"),
            ("ROBOT_RUNNING", "RECONCILING", "Запущен / Сверка"),
            ("ROBOT_RUNNING", "RECONCILIATION_REQUIRED", "Запущен / Нужна сверка"),
            ("ROBOT_STOPPED", "ROBOT_STOPPED", "Остановлен"),
        )
        for mode, recovery_status, expected in cases:
            with self.subTest(mode=mode, recovery_status=recovery_status):
                runtime = SimpleNamespace(mode=mode, recovery_status=recovery_status)
                self.assertEqual(monitoring._robot_status_text(runtime), expected)
        self.assertEqual(monitoring._robot_status_text(None), "Остановлен")

    @patch("telegram_monitoring.get_robot_runtime_status")
    def test_candidate_card_contains_required_monitoring_fields(self, status):
        status.return_value = SimpleNamespace(mode="ROBOT_RUNNING", recovery_status="READY")
        card = monitoring.format_candidate_card(self._record(phase="RETEST_DETECTED"))
        self.assertIn("Тикер: 1000NEIROCTOUSDT", card)
        self.assertIn("Паттерн: Falling Wedge", card)
        self.assertIn("Направление: LONG", card)
        self.assertIn("Состояние: Ретест обнаружен", card)
        self.assertIn("Качество: B Setup", card)
        self.assertIn("Потенциал: +0.76%", card)
        self.assertIn("Робот: Запущен / Готов", card)
        self.assertIn("Сделка: не открыта", card)

    @patch("telegram_monitoring.refresh_command_menu")
    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring.telegram_runtime_intent.execute")
    @patch("telegram_monitoring._scanner_request")
    def test_running_scanner_pauses_directly_without_intent(self, request, intent, send, refresh):
        request.side_effect = [{"mode": "SCANNER_RUNNING"}, {"mode": "SCANNER_PAUSED"},
                               {"mode": "SCANNER_PAUSED"}]
        monitoring._send_scanner_control(123)
        self.assertEqual(request.call_args_list, [call(), call("pause"), call()])
        intent.assert_not_called()
        self.assertEqual(send.call_args.args[1], "📡 Сканер: на паузе")

    @patch("telegram_monitoring.refresh_command_menu")
    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring.telegram_runtime_intent.execute")
    @patch("telegram_monitoring._scanner_request")
    def test_stopped_paused_or_unavailable_scanner_runs_scanner_intent(
        self, request, intent, send, refresh,
    ):
        intent.return_value = _intent_result("SCANNER", "READY")
        for first in ({"mode": "SCANNER_STOPPED"}, {"mode": "SCANNER_PAUSED"}, TimeoutError()):
            with self.subTest(first=first):
                request.reset_mock()
                intent.reset_mock()
                request.side_effect = [first, {"mode": "SCANNER_RUNNING"}]
                monitoring._send_scanner_control(123)
                intent.assert_called_once_with("SCANNER")
                # No direct Scanner mutation: only the pre-read and the presentation re-read.
                self.assertEqual(request.call_args_list, [call(), call()])
                self.assertEqual(send.call_args.args[1], "📡 Сканер: запущен")

    @patch("telegram_monitoring.refresh_command_menu")
    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring.telegram_runtime_intent.execute")
    @patch("telegram_monitoring._scanner_request", side_effect=TimeoutError)
    def test_failed_scanner_intent_sends_one_message_without_retry(
        self, request, intent, send, refresh,
    ):
        for result, text in (
            (_intent_result("SCANNER", "BLOCKED", ("SCANNER_ACCEPTANCE_NOT_READY",)),
             "⛔ Запуск заблокирован: SCANNER_ACCEPTANCE_NOT_READY"),
            (_intent_result("SCANNER", "FAILED"), "⚠ Запуск не подтверждён."),
        ):
            with self.subTest(outcome=result.outcome):
                send.reset_mock()
                intent.reset_mock()
                intent.return_value = result
                monitoring._send_scanner_control(123)
                intent.assert_called_once_with("SCANNER")
                send.assert_called_once_with(123, text)

    @patch("telegram_monitoring._send_robot_status")
    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring.telegram_runtime_intent.execute")
    def test_robot_start_command_runs_robot_intent_then_shows_status(self, intent, send, status):
        intent.return_value = _intent_result("ROBOT", "READY")
        self.assertTrue(monitoring._process_message(
            {"from": {"id": 123}, "chat": {"id": 123}, "text": "/robot_start"}
        ))
        intent.assert_called_once_with("ROBOT")
        status.assert_called_once_with(123)
        send.assert_not_called()

        intent.reset_mock()
        status.reset_mock()
        intent.return_value = _intent_result("ROBOT", "BLOCKED", ("ROBOT_PROTECTION_UNHEALTHY",))
        monitoring._send_robot_start(123)
        intent.assert_called_once_with("ROBOT")
        status.assert_not_called()
        send.assert_called_once_with(123, "⛔ Запуск заблокирован: ROBOT_PROTECTION_UNHEALTHY")

    @patch("telegram_monitoring._send_robot_status")
    @patch("telegram_monitoring.telegram_runtime_intent.execute")
    def test_robot_command_stays_status_only(self, intent, status):
        self.assertTrue(monitoring._process_message(
            {"from": {"id": 123}, "chat": {"id": 123}, "text": "/robot"}
        ))
        status.assert_called_once_with(123)
        intent.assert_not_called()

    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring.telegram_runtime_intent.execute")
    def test_all_command_runs_all_intent_with_one_compact_result(self, intent, send):
        intent.return_value = _intent_result(
            "ALL", "READY", final={"robot": "READY", "scanner": "RUNNING", "protection": "HEALTHY"},
        )
        self.assertTrue(monitoring._process_message(
            {"from": {"id": 123}, "chat": {"id": 123}, "text": "/all"}
        ))
        intent.assert_called_once_with("ALL")
        send.assert_called_once_with(123, "✅ Всё готово · Робот READY · Сканер RUNNING")

        send.reset_mock()
        intent.return_value = _intent_result("ALL", "ERROR")
        monitoring._send_all(123)
        send.assert_called_once_with(123, "⚠ Запуск не подтверждён.")

    @patch("telegram_monitoring._telegram_request", return_value={"ok": True})
    @patch("telegram_monitoring._scanner_request")
    def test_menu_tracks_external_state_preserving_monitoring(self, request, telegram):
        for mode, label in (
            ("SCANNER_RUNNING", "⏸ Пауза сканера"),
            ("SCANNER_PAUSED", "▶ Продолжить сканер"),
        ):
            request.return_value = {"mode": mode}
            monitoring.refresh_command_menu()
            commands = json.loads(telegram.call_args.kwargs["commands"])
            self.assertEqual(
                [item["command"] for item in commands],
                ["positions", "monitoring", "robot", "robot_start", "all",
                 "scanner", "scanner_stop", "terminal", "market"],
            )
            self.assertEqual(commands[0]["description"], "Все открытые позиции")
            self.assertEqual(commands[1]["description"], "Мониторинг кандидатов")
            self.assertEqual(commands[2]["description"], "Робот")
            self.assertEqual(commands[3]["description"], "▶ Запустить робота")
            self.assertEqual(commands[4]["description"], "▶ Запустить всё")
            self.assertEqual(commands[5]["description"], label)
            self.assertEqual(commands[6]["description"], "⏹ Остановить сканер")
            self.assertEqual(commands[7]["description"], "Терминал")
            self.assertEqual(commands[8]["description"], "Рынок")
        self.assertEqual(telegram.call_count, 2)

    @patch("telegram_monitoring._telegram_request", return_value={"ok": True})
    def test_force_menu_button_republishes_without_trusting_stale_get_state(self, telegram):
        monitoring._ensure_commands_menu_button(force=True)

        telegram.assert_called_once()
        self.assertEqual(telegram.call_args.args[0], "setChatMenuButton")
        self.assertEqual(telegram.call_args.kwargs["chat_id"], "123")
        self.assertEqual(
            json.loads(telegram.call_args.kwargs["menu_button"]),
            {"type": "commands"},
        )

    @patch("telegram_monitoring._telegram_request")
    def test_menu_polling_is_throttled_after_429(self, telegram):
        telegram.return_value = {
            "ok": False, "error_code": 429,
            "parameters": {"retry_after": 120},
            "description": "never-log-this-private-response",
        }
        with patch("telegram_monitoring.time.monotonic", side_effect=[10, 10, 311]):
            monitoring._ensure_commands_menu_button()
            monitoring._ensure_commands_menu_button()
            monitoring._ensure_commands_menu_button()
        self.assertEqual([c.args[0] for c in telegram.call_args_list],
                         ["getChatMenuButton", "getChatMenuButton"])

    @patch("telegram_monitoring._telegram_request")
    def test_owner_menu_after_success_is_checked_at_most_once_per_cadence(self, telegram):
        telegram.return_value = {"ok": True, "result": {"type": "commands"}}
        with patch("telegram_monitoring.time.monotonic", side_effect=[10, 11, 309, 310]):
            for _ in range(4):
                monitoring._ensure_commands_menu_button()
        self.assertEqual([c.args[0] for c in telegram.call_args_list],
                         ["getChatMenuButton", "getChatMenuButton"])

    @patch("telegram_monitoring._telegram_request")
    def test_poll_429_respects_retry_after_and_never_logs_payload(self, telegram):
        telegram.return_value = {
            "ok": False, "error_code": 429,
            "parameters": {"retry_after": 47},
            "description": "secret-never-in-logs",
        }
        with patch("telegram_monitoring.time.sleep") as sleep, \
                patch("builtins.print") as output:
            self.assertIsNone(monitoring.poll_updates_once(None))
        sleep.assert_called_once_with(47)
        logged = " ".join(str(v) for c in output.call_args_list for v in c.args)
        self.assertNotIn("secret-never-in-logs", logged)

    @patch("telegram_monitoring._telegram_request")
    def test_poll_429_invalid_retry_after_has_bounded_default(self, telegram):
        telegram.return_value = {
            "ok": False, "error_code": 429,
            "parameters": {"retry_after": "private-bad-value"},
        }
        with patch("telegram_monitoring.time.sleep") as sleep:
            monitoring.poll_updates_once(123)
        sleep.assert_called_once_with(3)

    @patch("telegram_monitoring._telegram_request")
    def test_failed_command_publication_is_cooled_down(self, telegram):
        telegram.return_value = {
            "ok": False, "error_code": 429,
            "parameters": {"retry_after": 65},
        }
        with patch("telegram_monitoring._scanner_request", return_value={"mode": "SCANNER_RUNNING"}), \
                patch("telegram_monitoring.time.monotonic", return_value=50):
            monitoring.refresh_command_menu()
            monitoring.refresh_command_menu()
        self.assertEqual(telegram.call_count, 1)
        self.assertEqual(monitoring._menu_commands_retry_after, 115)
        self.assertIsNone(monitoring._published_commands)

    @patch("telegram_monitoring._record_telegram_method_error")
    @patch("telegram_monitoring.telegram_gateway_client", create=True)
    def test_method_status_counter_wont_log_response_payload(self, gw, record):
        # _telegram_request dynamically imports the configured Gateway module.
        import telegram_gateway_client
        with patch.object(telegram_gateway_client, "configured", return_value=True), \
                patch.object(telegram_gateway_client, "bot_method",
                             return_value={"ok": False, "error_code": 429,
                                           "description": "token-is-private"}):
            monitoring._telegram_request("getChatMenuButton", chat_id="123")
        record.assert_called_once_with("getChatMenuButton", 429)

    @patch("telegram_monitoring._refresh_owner_menu_surface")
    @patch("telegram_monitoring._process_message")
    @patch("telegram_monitoring._telegram_request")
    def test_owner_message_reasserts_menu_surface_after_processing(self, telegram, process, refresh):
        telegram.return_value = {
            "ok": True,
            "result": [{
                "update_id": 42,
                "message": {"from": {"id": 123}, "chat": {"id": 123}, "text": "/scanner"},
            }],
        }

        monitoring.poll_updates_once(None)

        process.assert_called_once()
        refresh.assert_called_once_with()

    @patch("telegram_monitoring._refresh_owner_menu_surface")
    @patch("telegram_monitoring._process_monitor_callback", return_value=False)
    @patch("telegram_monitoring._process_positions_callback", return_value=False)
    @patch("telegram_monitoring._telegram_request")
    def test_owner_robot_callback_reasserts_menu_surface_after_processing(
        self, telegram, positions, monitor, refresh,
    ):
        telegram.return_value = {
            "ok": True,
            "result": [{
                "update_id": 43,
                "callback_query": {
                    "id": "cb-1",
                    "from": {"id": 123},
                    "message": {"chat": {"id": 123}},
                    "data": "robot:cmd:pause",
                },
            }],
        }
        review_calls = []
        fake_review = ModuleType("telegram_review")
        fake_review._process_callback = lambda callback: review_calls.append(callback)

        with patch.dict(sys.modules, {"telegram_review": fake_review}):
            monitoring.poll_updates_once(None)

        self.assertEqual(len(review_calls), 1)
        refresh.assert_called_once_with()

    @patch("telegram_monitoring._send_scanner_control")
    @patch("telegram_monitoring._send_candidate_list")
    def test_authorization_and_existing_monitoring(self, monitor, scanner):
        def message(user, chat, text):
            return {"from": {"id": user}, "chat": {"id": chat}, "text": text}

        monitoring._process_message(message(123, 123, "/monitoring@BybitCleanScannerBot"))
        monitor.assert_called_once_with(123)
        monitoring._process_message(message(456, 123, "/scanner"))
        monitoring._process_message(message(123, -100, "/scanner"))
        scanner.assert_not_called()
        monitoring._process_message(message(123, 123, "/scanner"))
        scanner.assert_called_once_with(123)

    @patch("telegram_monitoring._send_scanner_stop")
    def test_owner_scanner_stop_command(self, stop):
        message = {"from": {"id": 123}, "chat": {"id": 123}, "text": "/scanner_stop"}
        self.assertTrue(monitoring._process_message(message))
        stop.assert_called_once_with(123)

    @patch("telegram_monitoring._scanner_request")
    @patch("telegram_monitoring._send_text")
    def test_scanner_stop_acknowledges_then_hands_off_scanner_shutdown(self, send, request):
        order = []
        send.side_effect = lambda *a, **k: order.append("ack")
        with patch.object(
            monitoring.stop_robot_runtime, "launch_detached",
            side_effect=lambda *a, **k: order.append("launch"),
        ) as launch:
            monitoring._send_scanner_stop(123)
        launch.assert_called_once_with("scanner", notify_chat=123)
        self.assertEqual(order, ["ack", "launch"])
        send.assert_called_once_with(123, "⏹ Останавливаю сканер…")
        request.assert_not_called()

    @patch("telegram_monitoring._send_text")
    def test_scanner_stop_handoff_failure_is_reported_once(self, send):
        with patch.object(
            monitoring.stop_robot_runtime, "launch_detached", side_effect=OSError("no python"),
        ) as launch:
            monitoring._send_scanner_stop(123)
        launch.assert_called_once()
        self.assertEqual(send.call_args_list[-1], call(123, "⚠ Остановка сканера не запущена."))

    def _shutdown_listener(self):
        monitoring._SHUTDOWN_REQUESTED.clear()
        self.addCleanup(monitoring._SHUTDOWN_REQUESTED.clear)
        identity_patch = patch.object(monitoring, "_DATABASE_IDENTITY", "a" * 64)
        identity_patch.start()
        self.addCleanup(identity_patch.stop)
        server = monitoring.acquire_worker_singleton(port=0)
        self.assertIsNotNone(server)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def _post_shutdown(self, port, body):
        import http.client

        raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            connection.request("POST", "/shutdown", body=raw,
                               headers={"Content-Length": str(len(raw))})
            response = connection.getresponse()
            return response.status, json.loads(response.read().decode("utf-8"))
        finally:
            connection.close()

    def test_shutdown_endpoint_rejects_wrong_or_missing_identity(self):
        port = self._shutdown_listener()
        for body, status in (
            ({"database_identity": "0" * 64}, 409),
            ({"database_identity": ("a" * 64).upper()}, 409),
            ({}, 400),
            ({"database_identity": ""}, 400),
            ({"database_identity": "a" * 64, "force": True}, 400),
            (b"not json", 400),
        ):
            with self.subTest(body=body):
                self.assertEqual(self._post_shutdown(port, body)[0], status)
                self.assertFalse(monitoring._SHUTDOWN_REQUESTED.is_set())

    def test_shutdown_endpoint_accepts_exact_identity_and_signals_the_loop(self):
        port = self._shutdown_listener()
        status, payload = self._post_shutdown(port, {"database_identity": "a" * 64})
        self.assertEqual((status, payload["ok"]), (200, True))
        # The handler schedules shutdown immediately after replying. HTTP
        # response delivery can win this thread race; wait for the signal.
        self.assertTrue(monitoring._SHUTDOWN_REQUESTED.wait(timeout=1.0))

    def test_run_loop_exits_normally_after_shutdown_and_releases_singleton(self):
        monitoring._SHUTDOWN_REQUESTED.clear()
        self.addCleanup(monitoring._SHUTDOWN_REQUESTED.clear)
        server = SimpleNamespace(server_address=("127.0.0.1", 8766))

        def poll(offset):
            monitoring._SHUTDOWN_REQUESTED.set()
            return offset

        with patch.object(monitoring, "database_identity", return_value="a" * 64), \
                patch.object(monitoring, "acquire_worker_singleton", return_value=server), \
                patch.object(monitoring, "_load_offset", return_value=None), \
                patch.object(monitoring, "poll_updates_once", side_effect=poll) as polled, \
                patch.object(monitoring, "_release_worker_singleton") as release:
            self.assertEqual(monitoring.run(), 0)
        polled.assert_called_once()
        release.assert_called_once_with(server)

    def test_owned_poll_loop_keeps_dynamic_commands_but_no_menu_request_storm(self):
        monitoring._SHUTDOWN_REQUESTED.clear()
        self.addCleanup(monitoring._SHUTDOWN_REQUESTED.clear)
        monitoring._POLLING_READY.clear()
        self.addCleanup(monitoring._POLLING_READY.clear)
        server = SimpleNamespace(server_address=("127.0.0.1", 8766))
        polls = []

        def poll(offset):
            polls.append(offset)
            monitoring._POLLING_READY.set()
            if len(polls) == 3:
                monitoring._SHUTDOWN_REQUESTED.set()
            return offset

        with patch.object(monitoring, "database_identity", return_value="a" * 64), \
                patch.object(monitoring, "acquire_worker_singleton", return_value=server), \
                patch.object(monitoring, "_load_offset", return_value=None), \
                patch.object(monitoring, "poll_updates_once", side_effect=poll), \
                patch.object(monitoring, "start_lifecycle_thread"), \
                patch.object(monitoring, "start_market_thread"), \
                patch.object(monitoring, "configure_monitoring_menu") as startup, \
                patch.object(monitoring, "refresh_command_menu") as refresh, \
                patch.object(monitoring, "_ensure_commands_menu_button") as ensure, \
                patch.object(monitoring, "_release_worker_singleton"):
            self.assertEqual(monitoring.run(), 0)
        startup.assert_called_once()
        self.assertEqual(refresh.call_count, 2)
        self.assertEqual(ensure.call_count, 2)
        self.assertEqual(len(polls), 3)

    @patch("telegram_monitoring._send_text")
    def test_positions_preserves_workspace_context(self, send):
        from urllib.parse import parse_qs, urlsplit

        with patch.dict(
            os.environ,
            {
                "BYBITSCANNER_WORKSPACE_URL":
                "https://example.test/workspace?symbol=BTCUSDT&view=old#chart"
            },
        ):
            monitoring._send_workspace(123, positions=True)
        url = send.call_args.kwargs["reply_markup"]["inline_keyboard"][0][0]["web_app"]["url"]
        self.assertEqual(
            parse_qs(urlsplit(url).query),
            {"symbol": ["BTCUSDT"], "view": ["positions"]},
        )
        self.assertEqual(urlsplit(url).fragment, "chart")

    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring._robot_store")
    def test_paper_positions_empty_is_explicit(self, store, send):
        value = store.return_value.__enter__.return_value
        value.get_paper_account.return_value = SimpleNamespace()
        value.load_open_position_projections.return_value = ()
        value.load_unfinished_commands.return_value = ()
        value.load_reconciliation_checkpoints.return_value = ()

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BYBITSCANNER_WORKSPACE_URL", None)
            monitoring._send_paper_positions(123)

        self.assertEqual(send.call_count, 1)
        self.assertIn(
            "\u043e\u0442\u043a\u0440\u044b\u0442\u044b\u0445 \u043f\u043e\u0437\u0438\u0446\u0438\u0439 \u043d\u0435\u0442",
            send.call_args.args[1],
        )
        self.assertIsNone(send.call_args.kwargs["reply_markup"])

    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring._robot_store")
    def test_paper_positions_empty_with_unfinished_work_is_uncertain(self, store, send):
        value = store.return_value.__enter__.return_value
        value.get_paper_account.return_value = SimpleNamespace()
        value.load_open_position_projections.return_value = ()
        value.load_unfinished_commands.return_value = (
            SimpleNamespace(trading_account_id=monitoring.PAPER_ACCOUNT_ID),
        )
        value.load_reconciliation_checkpoints.return_value = ()

        monitoring._send_paper_positions(123)

        self.assertEqual(send.call_count, 1)
        message = send.call_args.args[1]
        self.assertIn(
            "\u0421\u043e\u0441\u0442\u043e\u044f\u043d\u0438\u0435 \u043d\u0435 \u043f\u043e\u0434\u0442\u0432\u0435\u0440\u0436\u0434\u0435\u043d\u043e",
            message,
        )
        self.assertIn(
            "\u041e\u0442\u0441\u0443\u0442\u0441\u0442\u0432\u0438\u0435 \u044d\u043a\u0441\u043f\u043e\u0437\u0438\u0446\u0438\u0438 \u043d\u0435 \u043f\u043e\u0434\u0442\u0432\u0435\u0440\u0436\u0434\u0435\u043d\u043e",
            message,
        )

    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring._robot_store")
    def test_paper_positions_reconciliation_in_progress_is_uncertain(self, store, send):
        value = store.return_value.__enter__.return_value
        value.get_paper_account.return_value = SimpleNamespace()
        value.load_open_position_projections.return_value = ()
        value.load_unfinished_commands.return_value = ()
        value.load_reconciliation_checkpoints.return_value = (
            SimpleNamespace(
                position_key=SimpleNamespace(
                    trading_account_id=monitoring.PAPER_ACCOUNT_ID,
                ),
                completed_at_ms=None,
            ),
        )

        monitoring._send_paper_positions(123)

        self.assertIn(
            "\u0421\u043e\u0441\u0442\u043e\u044f\u043d\u0438\u0435 \u043d\u0435 \u043f\u043e\u0434\u0442\u0432\u0435\u0440\u0436\u0434\u0435\u043d\u043e",
            send.call_args.args[1],
        )

    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring._robot_store")
    def test_paper_positions_database_failure_never_claims_zero(self, store, send):
        store.side_effect = RuntimeError("database unavailable")

        monitoring._send_paper_positions(123)

        self.assertEqual(send.call_count, 1)
        self.assertEqual(
            send.call_args.args[1],
            "\u0414\u0430\u043d\u043d\u044b\u0435 \u043f\u043e\u0437\u0438\u0446\u0438\u0439 \u043d\u0435\u0434\u043e\u0441\u0442\u0443\u043f\u043d\u044b.",
        )

    @patch("telegram_monitoring.format_paper_positions_view")
    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring._robot_store")
    def test_paper_positions_valid_workspace_url_adds_terminal_button(
        self, store, send, formatter
    ):
        value = store.return_value.__enter__.return_value
        value.get_paper_account.return_value = SimpleNamespace()
        value.load_open_position_projections.return_value = (self._position(),)
        value.load_unfinished_commands.return_value = ()
        value.load_reconciliation_checkpoints.return_value = ()
        formatter.return_value = ("positions",)

        with patch.dict(
            os.environ,
            {
                "BYBITSCANNER_WORKSPACE_URL":
                "https://example.test/workspace?symbol=BTCUSDT&view=old#chart"
            },
        ):
            monitoring._send_paper_positions(123)

        markup = send.call_args.kwargs["reply_markup"]
        url = markup["inline_keyboard"][-1][0]["web_app"]["url"]

        from urllib.parse import parse_qs, urlsplit
        self.assertEqual(
            parse_qs(urlsplit(url).query),
            {"symbol": ["BTCUSDT"], "view": ["positions"]},
        )
        self.assertEqual(urlsplit(url).fragment, "chart")

    @staticmethod
    def _position(symbol="CELOUSDT", side="Long"):
        return SimpleNamespace(
            position_key=SimpleNamespace(symbol=Symbol(symbol)),
            side=SimpleNamespace(value=side),
        )

    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring._robot_store")
    def test_paper_positions_adds_one_card_button_per_position(self, store, send):
        value = store.return_value.__enter__.return_value
        value.get_paper_account.return_value = SimpleNamespace()
        value.load_open_position_projections.return_value = (
            self._position("CELOUSDT", "Long"), self._position("RIOTUSDT", "Short"),
        )
        value.load_unfinished_commands.return_value = (
            SimpleNamespace(trading_account_id=monitoring.PAPER_ACCOUNT_ID),
        )
        value.load_reconciliation_checkpoints.return_value = ()

        with patch("telegram_monitoring.format_paper_positions_view", return_value=("list",)), \
                patch.dict(os.environ, {"BYBITSCANNER_WORKSPACE_URL": ""}):
            monitoring._send_paper_positions(123)

        # List text and the warning stay unchanged; the keyboard sits under the last message.
        self.assertEqual([c.args[1] for c in send.call_args_list][0], "list")
        self.assertIsNone(send.call_args_list[0].kwargs["reply_markup"])
        self.assertIn("⚠", send.call_args.args[1])
        self.assertEqual(
            send.call_args.kwargs["reply_markup"],
            {"inline_keyboard": [
                [{"text": "1. CELOUSDT · Long", "callback_data": "pos:card:CELOUSDT"}],
                [{"text": "2. RIOTUSDT · Short", "callback_data": "pos:card:RIOTUSDT"}],
            ]},
        )

    @patch("telegram_monitoring._send_position_card")
    @patch("telegram_monitoring._answer_callback")
    def test_position_card_callback_routes_to_card(self, answer, card):
        callback = {
            "id": "callback-3",
            "from": {"id": 123},
            "message": {"chat": {"id": 123}},
            "data": "pos:card:CELOUSDT",
        }

        self.assertTrue(monitoring._process_positions_callback(callback))
        answer.assert_called_once_with("callback-3")
        card.assert_called_once_with(123, "CELOUSDT")

    @patch("telegram_monitoring._send_position_card")
    @patch("telegram_monitoring._answer_callback")
    def test_position_card_callback_rejects_non_owner(self, answer, card):
        callback = {
            "id": "callback-4",
            "from": {"id": 456},
            "message": {"chat": {"id": 123}},
            "data": "pos:card:CELOUSDT",
        }

        self.assertTrue(monitoring._process_positions_callback(callback))
        card.assert_not_called()

    def test_unrelated_callback_is_not_consumed(self):
        self.assertFalse(monitoring._process_positions_callback({"data": "monitor:list"}))
        self.assertFalse(monitoring._process_positions_callback({"data": "pos:card:"}))

    def _card_patches(self, view, *, candles=None):
        fake_api = ModuleType("bybit_api")
        self.candle_requests = []
        fake_api.get_candles = (
            lambda symbol, interval, limit, **kwargs:
            self.candle_requests.append((symbol, interval, limit, kwargs))
            or candles
        )
        for fixture in (
            patch("telegram_monitoring._robot_store"),
            patch("telegram_monitoring.load_position_view", return_value=view),
            patch.dict(sys.modules, {"bybit_api": fake_api}),
        ):
            fixture.start()
            self.addCleanup(fixture.stop)

    def _robot_view(self):
        from decimal import Decimal
        from robot_position_view import PositionView

        return PositionView(
            symbol="SAGAUSDT", direction="LONG", is_open=True, quantity=Decimal("1"),
            average_entry=Decimal("1"), stop_price=None, take_price=None,
            pattern="Falling Wedge", trade=SimpleNamespace(entry_time_ms=1_000),
        )

    @patch("telegram_monitoring.render_position_chart")
    @patch("telegram_monitoring.telegram_bot.send_photo", return_value={"ok": True})
    @patch("telegram_monitoring._send_text")
    def test_manual_position_card_is_text_only(self, send, photo, render):
        from dataclasses import replace

        self._card_patches(replace(self._robot_view(), symbol="CELOUSDT", trade=None))

        monitoring._send_position_card(123, "CELOUSDT")

        render.assert_not_called()
        photo.assert_not_called()
        self.assertIn("Позиция не от робота — график недоступен", send.call_args.args[1])
        markup = send.call_args.kwargs["reply_markup"]["inline_keyboard"]
        self.assertEqual(markup[0][0]["text"], "📈 Open TradingView")
        self.assertIn("symbol=BYBIT:CELOUSDT.P", markup[0][0]["url"])
        self.assertEqual(markup[1][0]["callback_data"], "robot:view:positions")

    @patch("telegram_monitoring.render_position_chart", return_value="chart.png")
    @patch("telegram_monitoring.telegram_bot.send_photo", return_value={"ok": True})
    @patch("telegram_monitoring._send_text")
    def test_robot_position_card_is_photo_with_back_button(self, send, photo, render):
        import pandas as pd

        self._card_patches(self._robot_view(), candles=pd.DataFrame({"close": [1.0, 1.1]}))

        monitoring._send_position_card(123, "SAGAUSDT")

        send.assert_not_called()
        caption = photo.call_args.kwargs["caption"]
        self.assertIn("PnL: ≈ +0.10 USDT (+10.00%)", caption)
        markup = photo.call_args.kwargs["reply_markup"]["inline_keyboard"]
        self.assertEqual(markup[0][0]["text"], "📈 Open TradingView")
        self.assertIn("symbol=BYBIT:SAGAUSDT.P", markup[0][0]["url"])
        self.assertIn("interval=5", markup[0][0]["url"])
        self.assertEqual(markup[1][0]["callback_data"], "robot:view:positions")

    def test_position_card_markup_fails_closed_for_invalid_symbol(self):
        from dataclasses import replace

        markup = monitoring.build_position_card_markup(
            replace(self._robot_view(), symbol="BAD/USDT")
        )
        self.assertEqual(markup, monitoring.POSITIONS_BACK_MARKUP)

    def test_candle_window_follows_entry_age(self):
        import pandas as pd
        from dataclasses import replace

        candles = pd.DataFrame({"close": [1.0, 1.1]})
        now_ms = 1_789_760_700_000
        for timeframe, minutes, limit, note in (
            (5, 30, 120, False), (5, 12 * 60, 168, False), (5, 90 * 60, 1000, True),
            (1, 30, 300, False), (1, 6 * 60, 384, False), (1, 17 * 60, 1000, True),
        ):
            with self.subTest(timeframe=timeframe, minutes=minutes):
                view = replace(
                    self._robot_view(),
                    trade=SimpleNamespace(entry_time_ms=now_ms - minutes * 60_000),
                    chart_candle_minutes=timeframe,
                )
                self._card_patches(view, candles=candles)
                view, _ = monitoring._with_candles(view, now_ms=now_ms)
                self.assertEqual(self.candle_requests, [("SAGAUSDT", str(timeframe), limit, {})])
                self.assertEqual(
                    "Вход раньше окна графика" in monitoring.format_position_card(view), note,
                )

    def test_closed_trade_uses_historical_exit_candles_only(self):
        import pandas as pd
        from dataclasses import replace
        from decimal import Decimal

        exit_ms = 1_789_760_700_000
        now_ms = exit_ms + 60 * 60_000
        candles = pd.DataFrame({
            "time": [exit_ms - 5 * 60_000, exit_ms, exit_ms + 5 * 60_000],
            "close": [0.0827, 0.0829, 0.0795],
        })
        view = replace(
            self._robot_view(), is_open=False,
            trade=SimpleNamespace(
                entry_time_ms=exit_ms - 5 * 60_000, exit_time_ms=exit_ms,
            ),
        )
        self._card_patches(view, candles=candles)
        historical, actual = monitoring._with_candles(view, now_ms=now_ms)
        self.assertEqual(self.candle_requests, [
            ("SAGAUSDT", "5", 120, {"end_ms": exit_ms}),
        ])
        self.assertEqual(actual["time"].tolist(), [exit_ms - 5 * 60_000, exit_ms])
        self.assertEqual(historical.last_price, Decimal("0.0829"))

    @patch("telegram_monitoring.render_position_chart", side_effect=RuntimeError("no candles"))
    @patch("telegram_monitoring.telegram_bot.send_photo")
    @patch("telegram_monitoring._send_text")
    def test_chart_failure_falls_back_to_text(self, send, photo, render):
        self._card_patches(self._robot_view(), candles=None)

        monitoring._send_position_card(123, "SAGAUSDT")

        photo.assert_not_called()
        self.assertTrue(send.call_args.args[1].endswith("\nГрафик недоступен"))

    @patch("telegram_monitoring.render_position_chart", return_value="chart.png")
    @patch("telegram_monitoring.telegram_bot.send_photo", return_value={"ok": False})
    @patch("telegram_monitoring._send_text")
    def test_send_photo_failure_falls_back_to_text(self, send, photo, render):
        self._card_patches(self._robot_view())

        monitoring._send_position_card(123, "SAGAUSDT")

        self.assertIn("SAGAUSDT · LONG", send.call_args.args[1])
        self.assertNotIn("График недоступен", send.call_args.args[1])

    @patch("telegram_monitoring._send_text")
    def test_closed_position_card_reports_no_position(self, send):
        self._card_patches(None)

        monitoring._send_position_card(123, "CELOUSDT")

        self.assertIn("открытой позиции нет", send.call_args.args[1])

    @patch("telegram_monitoring._send_paper_positions")
    def test_positions_command_uses_paper_positions_handler(self, positions):
        message = {
            "from": {"id": 123},
            "chat": {"id": 123},
            "text": "/positions",
        }

        self.assertTrue(monitoring._process_message(message))
        positions.assert_called_once_with(123)

    @patch("telegram_monitoring._send_paper_positions")
    @patch("telegram_monitoring._answer_callback")
    def test_positions_callback_uses_same_handler(self, answer, positions):
        callback = {
            "id": "callback-1",
            "from": {"id": 123},
            "message": {"chat": {"id": 123}},
            "data": "robot:view:positions",
        }

        self.assertTrue(monitoring._process_positions_callback(callback))
        answer.assert_called_once_with("callback-1")
        positions.assert_called_once_with(123)

    @patch("telegram_monitoring._send_paper_positions")
    @patch("telegram_monitoring._answer_callback")
    def test_positions_callback_rejects_non_owner(self, answer, positions):
        callback = {
            "id": "callback-2",
            "from": {"id": 456},
            "message": {"chat": {"id": 123}},
            "data": "robot:view:positions",
        }

        self.assertTrue(monitoring._process_positions_callback(callback))
        positions.assert_not_called()
        answer.assert_called_once_with(
            "callback-2",
            "\u041d\u0435\u0434\u043e\u0441\u0442\u0430\u0442\u043e\u0447\u043d\u043e \u043f\u0440\u0430\u0432",
        )


    @patch("telegram_monitoring._send_text")
    @patch("telegram_monitoring._robot_store")
    def test_robot_uses_authoritative_runtime_and_candidates(self, store, send):
        value = store.return_value.__enter__.return_value
        value.get_robot_runtime_state.return_value = SimpleNamespace(
            mode="ROBOT_RUNNING", recovery_status="READY"
        )
        value.load_robot_candidates.return_value = [
            SimpleNamespace(status=value) for value in ("OPEN", "APPROVED", "CLOSED")
        ]
        monitoring._send_robot_status(123)
        self.assertIn("Запущен / Готов", send.call_args.args[1])
        self.assertIn("Открытых позиций: 1", send.call_args.args[1])
        keyboard = send.call_args.kwargs["reply_markup"]
        self.assertEqual(
            keyboard["inline_keyboard"][0][0]["callback_data"],
            "robot:cmd:pause",
        )
        self.assertEqual(
            keyboard["inline_keyboard"][1][0]["callback_data"],
            "robot:cmd:close_all",
        )
        self.assertEqual(
            keyboard["inline_keyboard"][1][1]["callback_data"],
            "robot:cmd:stop",
        )

    @patch("telegram_monitoring.requests.get")
    def test_invalid_api_state_fails_closed(self, get):
        get.return_value.raise_for_status.return_value = None
        get.return_value.json.return_value = {"ok": True, "mode": "UNKNOWN"}
        with self.assertRaises(ValueError):
            monitoring._scanner_request()


class RobotLifecyclePollTests(unittest.TestCase):
    INIT_MS = 1_000_000

    def setUp(self):
        import tempfile
        from pathlib import Path

        for key, value in (("TELEGRAM_CHAT_ID", "123"), ("TELEGRAM_TOKEN", "test")):
            fixture = patch.object(monitoring.config, key, value, create=True)
            fixture.start()
            self.addCleanup(fixture.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state_file = Path(temp.name) / ".robot_lifecycle_notified"
        self.trades = []
        store = patch("telegram_monitoring._robot_store")
        self.store = store.start().return_value.__enter__.return_value
        self.addCleanup(store.stop)
        self.store.load_robot_trades_with_events_since.side_effect = lambda account, since: self.trades
        for fixture in (
            patch.object(monitoring, "LIFECYCLE_STATE_FILE", self.state_file),
            patch("telegram_monitoring.load_position_view",
                  side_effect=lambda store, symbol, trade_id: SimpleNamespace(
                      trade_id=trade_id,
                      is_open=next(
                          (trade.exit_time_ms is None for trade in self.trades
                           if trade.trade_id == trade_id), False,
                      ),
                  )),
        ):
            fixture.start()
            self.addCleanup(fixture.stop)

    def _trade(self, trade_id, entry_ms, exit_ms=None):
        return SimpleNamespace(
            trade_id=trade_id, symbol=Symbol("SAGAUSDT"), entry_time_ms=entry_ms,
            exit_time_ms=exit_ms, exit_reason="STOP" if exit_ms else None,
        )

    def _state(self):
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def _poll(self, results=None, now_ms=None):
        sent = []

        def send(chat_id, event, view):
            sent.append((event.kind, event.trade_id))
            return True if results is None else results.pop(0)

        with patch("telegram_monitoring._send_lifecycle_post", side_effect=send):
            monitoring.poll_lifecycle_once(now_ms=now_ms or self.INIT_MS)
        return sent

    def test_first_run_does_not_backfill_history(self):
        self.trades = [self._trade("old", self.INIT_MS - 100, self.INIT_MS - 10)]
        self.assertEqual(self._poll(now_ms=self.INIT_MS), [])
        self.assertEqual(self._state(), {"initialized_at_ms": self.INIT_MS, "opened": [], "closed": [], "retry_after_ms": 0,
                                         "opened_floor": None, "closed_floor": None})

    def test_open_then_close_are_sent_once_across_restart(self):
        self._poll()  # initializes the dedup file
        trade = self._trade("t1", self.INIT_MS + 1)
        self.trades = [trade]
        self.assertEqual(self._poll(), [("OPENED", "t1")])
        trade.exit_time_ms = self.INIT_MS + 2
        trade.exit_reason = "STOP"
        self.assertEqual(self._poll(), [("CLOSED", "t1")])
        self.assertEqual(self._state()["opened"], ["t1"])
        self.assertEqual(self._state()["closed"], ["t1"])
        # Restart: state is re-read from the file on every poll; nothing is re-sent.
        self.assertEqual(self._poll(now_ms=self.INIT_MS + 10**9), [])

    def test_failed_open_followed_by_close_sends_only_close(self):
        self._poll()
        trade = self._trade("t1", self.INIT_MS + 1)
        self.trades = [trade]
        self.assertEqual(self._poll(results=[False]), [("OPENED", "t1")])
        self.assertEqual((self._state()["opened"], self._state()["closed"]), ([], []))
        trade.exit_time_ms = self.INIT_MS + 2
        trade.exit_reason = "STOP"
        self.assertEqual(self._poll(results=[True], now_ms=self.INIT_MS + 300_001), [("CLOSED", "t1")])
        self.assertEqual((self._state()["opened"], self._state()["closed"]), ([], ["t1"]))

    def test_failed_close_is_retried_without_resending_open(self):
        self._poll()
        trade = self._trade("t1", self.INIT_MS + 1)
        self.trades = [trade]
        self.assertEqual(self._poll(), [("OPENED", "t1")])
        trade.exit_time_ms = self.INIT_MS + 2
        trade.exit_reason = "STOP"
        self.assertEqual(self._poll(results=[False]), [("CLOSED", "t1")])
        self.assertEqual((self._state()["opened"], self._state()["closed"]), (["t1"], []))
        self.assertEqual(self._poll(now_ms=self.INIT_MS + 300_001), [("CLOSED", "t1")])

    def test_failure_stops_batch_and_persists_cooldown(self):
        self._poll()
        self.trades = [
            self._trade("a", self.INIT_MS + 1, self.INIT_MS + 2),
            self._trade("b", self.INIT_MS + 3, self.INIT_MS + 4),
        ]
        self.assertEqual(self._poll(results=[False]), [("CLOSED", "a")])
        persisted = self._state()
        self.assertEqual(persisted["retry_after_ms"],
                         self.INIT_MS + monitoring.LIFECYCLE_RETRY_COOLDOWN_MS)
        self.assertEqual(persisted["closed"], [])
        self.assertEqual(self._poll(now_ms=self.INIT_MS + 299_999), [])
        self.assertEqual(self._poll(now_ms=self.INIT_MS + 300_001),
                         [("CLOSED", "a"), ("CLOSED", "b")])
        self.assertEqual(self._state()["closed"], ["a", "b"])
        self.assertEqual(self._state()["retry_after_ms"], 0)

    def test_bounded_closed_history_does_not_repeat_and_preserves_unsent(self):
        from robot_lifecycle_posts import REMEMBERED_TRADE_IDS
        self._poll()  # initialization
        amount = REMEMBERED_TRADE_IDS + 10
        self.trades = [self._trade(f"t{i:04d}", self.INIT_MS + i + 1,
                                  self.INIT_MS + i + 2) for i in range(amount)]
        with patch("builtins.print"):
            initial = self._poll(results=[True] * (REMEMBERED_TRADE_IDS + 5) + [False])
            self.assertEqual(len(initial), REMEMBERED_TRADE_IDS + 6)
            self.assertEqual(initial[-1], ("CLOSED", "t0205"))
            self.assertEqual(self._state()["closed"][-1], "t0204")
            self.assertEqual(self._poll(now_ms=self.INIT_MS + 299_999), [])
            pending = self._poll(now_ms=self.INIT_MS + 300_001)
            self.assertEqual(pending, [
                ("CLOSED", f"t{i:04d}") for i in range(205, amount)
            ])
            self.assertEqual(self._poll(now_ms=self.INIT_MS + 600_000), [])
        self.assertEqual(len(self._state()["closed"]), REMEMBERED_TRADE_IDS)
        self.assertIsNotNone(self._state()["closed_floor"])

    @patch("telegram_monitoring.render_position_chart", return_value="chart.png")
    @patch("telegram_monitoring.telegram_bot.send_photo",
           side_effect=monitoring.TelegramGatewayError(
               "Gateway delivery not confirmed: class=RATE_LIMIT, status=429"))
    @patch("telegram_monitoring._send_text")
    def test_gateway_photo_rejection_does_not_fallback_to_text(self, text, photo, render):
        view = SimpleNamespace(symbol="TESTUSDT", mirror_campaign=False)
        self.assertFalse(monitoring._send_chart_card(123, view, None,
                         "caption", None, require_chart=False))
        photo.assert_called_once()
        text.assert_not_called()

    def test_send_exception_is_logged_not_raised(self):
        self._poll()
        self.trades = [self._trade("t1", self.INIT_MS + 1)]
        with patch("telegram_monitoring._send_lifecycle_post", side_effect=RuntimeError("net")):
            monitoring.poll_lifecycle_once(now_ms=self.INIT_MS)
        self.assertEqual(self._state()["opened"], [])

    def test_loop_survives_poll_errors(self):
        class StopLoop(BaseException):
            pass

        with patch("telegram_monitoring.poll_lifecycle_once",
                   side_effect=[RuntimeError("db"), None]) as poll, \
                patch("telegram_monitoring.time.sleep", side_effect=[None, StopLoop()]):
            with self.assertRaises(StopLoop):
                monitoring._lifecycle_loop()
        self.assertEqual(poll.call_count, 2)


class RobotLifecyclePostDeliveryTests(unittest.TestCase):
    def setUp(self):
        for key, value in (("TELEGRAM_CHAT_ID", "123"), ("TELEGRAM_TOKEN", "test")):
            fixture = patch.object(monitoring.config, key, value, create=True)
            fixture.start()
            self.addCleanup(fixture.stop)
        fake_api = ModuleType("bybit_api")
        fake_api.get_candles = lambda symbol, interval, limit, **kwargs: None
        fixture = patch.dict(sys.modules, {"bybit_api": fake_api})
        fixture.start()
        self.addCleanup(fixture.stop)

    def _event_and_view(self):
        from decimal import Decimal
        from robot_lifecycle_posts import EVENT_CLOSED, LifecycleEvent
        from robot_position_view import PositionView

        trade = SimpleNamespace(
            exit_price=Decimal("0.0249"), exit_reason="TAKE", realized_pnl_usdt=Decimal("3"),
            realized_pnl_pct=Decimal("1.1"), fees_costs_usdt=Decimal("0.1"),
            entry_time_ms=1, exit_time_ms=2, entry_quantity=Decimal("1"), average_entry=Decimal("1"),
        )
        view = PositionView(
            symbol="SAGAUSDT", direction="LONG", is_open=False, quantity=Decimal("1"),
            average_entry=Decimal("1"), stop_price=None, take_price=None,
            pattern="Falling Wedge", trade=trade,
        )
        return LifecycleEvent(EVENT_CLOSED, "t1", "SAGAUSDT", 2, "TAKE"), view

    @patch("telegram_monitoring.render_position_chart", return_value="chart.png")
    @patch("telegram_monitoring.telegram_bot.send_photo", return_value={"ok": True})
    def test_closed_post_is_photo_with_all_positions_keyboard(self, photo, render):
        event, view = self._event_and_view()

        self.assertTrue(monitoring._send_lifecycle_post(123, event, view))

        caption = photo.call_args.kwargs["caption"]
        self.assertTrue(caption.startswith("🤖 Сделка закрыта · по тейку"))
        # Only the button with a working handler.
        self.assertEqual(
            photo.call_args.kwargs["reply_markup"],
            {"inline_keyboard": [[{"text": "Все позиции", "callback_data": "robot:view:positions"}]]},
        )

    @patch("telegram_monitoring.render_position_chart", return_value="chart.png")
    @patch("telegram_monitoring.telegram_bot.send_photo", return_value={"ok": False})
    @patch("telegram_monitoring._send_text", return_value={"ok": True})
    def test_photo_failure_falls_back_to_text(self, send, photo, render):
        event, view = self._event_and_view()

        self.assertTrue(monitoring._send_lifecycle_post(123, event, view))
        self.assertTrue(send.call_args.args[1].startswith("🤖 Сделка закрыта · по тейку"))

    @patch("telegram_monitoring.render_position_chart", side_effect=RuntimeError("render"))
    @patch("telegram_monitoring._send_text", return_value={"ok": False})
    def test_undelivered_text_reports_failure(self, send, render):
        event, view = self._event_and_view()

        self.assertFalse(monitoring._send_lifecycle_post(123, event, view))
        self.assertTrue(send.call_args.args[1].endswith("\nГрафик недоступен"))



class TelegramWorkerSingletonReadinessTests(unittest.TestCase):
    def setUp(self):
        import tempfile

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        db_path = Path(temp.name) / "paper.sqlite3"
        store = SQLiteStore.open(db_path)
        try:
            self.identity = store.database_identity  # the backend's own definition
        finally:
            store.close()
        for target, value in (("DB_PATH", db_path), ("_DATABASE_IDENTITY", self.identity)):
            fixture = patch.object(monitoring, target, value)
            fixture.start()
            self.addCleanup(fixture.stop)
        monitoring._POLLING_READY.clear()
        self.addCleanup(monitoring._POLLING_READY.clear)
        for target in ("_save_offset", "_process_message", "time.sleep"):
            fixture = patch(f"telegram_monitoring.{target}")
            fixture.start()
            self.addCleanup(fixture.stop)
        self.server = monitoring.acquire_worker_singleton(port=0)
        self.assertIsNotNone(self.server)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]

    def _health(self):
        import urllib.error
        import urllib.request

        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_health_turns_ready_only_after_successful_short_initial_poll(self):
        self.assertEqual(self._health(), (503, {"component": "telegram_monitoring",
                                               "status": "not_ready",
                                               "database_identity": self.identity}))
        update = {"update_id": 41, "message": {"text": "/robot"}}
        with patch("telegram_monitoring._telegram_request",
                   return_value={"ok": True, "result": [update]}) as request:
            offset = monitoring.poll_updates_once(None)
        self.assertEqual(request.call_args.kwargs["timeout"], 0)
        monitoring._process_message.assert_called_once_with(update["message"])
        self.assertEqual(offset, 42)
        self.assertEqual(self._health(), (200, {"component": "telegram_monitoring",
                                               "status": "ready",
                                               "database_identity": self.identity}))
        with patch("telegram_monitoring._telegram_request",
                   return_value={"ok": True, "result": []}) as request:
            monitoring.poll_updates_once(offset)
        self.assertEqual(request.call_args.kwargs["timeout"], 30)
        self.assertEqual(request.call_args.kwargs["offset"], 42)

    def test_direct_and_gateway_use_actual_route_identity(self):
        from tools.telegram_poll_identity import bot_identity
        direct = bot_identity("12345:local")
        gateway = bot_identity("23456:gateway")
        with patch.object(monitoring.config, "TELEGRAM_TOKEN", "12345:local", create=True), \
                patch("telegram_gateway_client.configured", return_value=False), \
                patch("telegram_monitoring.requests.get", return_value=SimpleNamespace(
                    status_code=200, history=[], json=lambda: {"ok": True, "result": []})):
            self.assertEqual(monitoring._telegram_request("getUpdates")["poller_identity"], direct)
        with patch.object(monitoring.config, "TELEGRAM_TOKEN", "12345:local", create=True), \
                patch("telegram_gateway_client.configured", return_value=True), \
                patch("telegram_gateway_client.get_updates",
                      return_value={"ok": True, "result": [], "poller_identity": gateway}):
            self.assertEqual(monitoring._telegram_request("getUpdates")["poller_identity"], gateway)

    def test_poll_identity_is_fresh_and_cleared_on_conflict(self):
        from tools.telegram_poll_identity import bot_identity
        identity = bot_identity("12345:fixture")
        with patch("telegram_monitoring._telegram_request",
                   return_value={"ok": True, "result": [], "poller_identity": identity}):
            monitoring.poll_updates_once(None)
        self.assertEqual(self._health()[1]["poller_identity"], identity)
        with patch.object(monitoring, "_POLL_IDENTITY", (identity, -1000.0)):
            self.assertNotIn("poller_identity", self._health()[1])
        with patch("telegram_monitoring._telegram_request",
                   return_value={"ok": False, "error_code": 409}):
            with self.assertRaises(monitoring.TelegramUpdateConflict):
                monitoring.poll_updates_once(None)
        self.assertNotIn("poller_identity", self._health()[1])

    def test_transient_failure_stays_not_ready_and_retryable(self):
        with patch("telegram_monitoring._telegram_request",
                   return_value={"ok": False, "error_code": 502}):
            self.assertIsNone(monitoring.poll_updates_once(None))
        self.assertEqual(self._health()[0], 503)
        with patch("telegram_monitoring._telegram_request", side_effect=OSError("net")):
            with self.assertRaises(OSError):
                monitoring.poll_updates_once(None)
        self.assertEqual(self._health()[0], 503)

    def test_conflict_clears_readiness_and_is_fatal(self):
        monitoring._POLLING_READY.set()
        conflict = {"ok": False, "error_code": 409, "description": "Conflict"}
        with patch("telegram_monitoring._telegram_request", return_value=conflict):
            with self.assertRaises(monitoring.TelegramUpdateConflict):
                monitoring.poll_updates_once(7)
        self.assertEqual(self._health()[0], 503)

    def _run_with(self, responses):
        events = []
        record = lambda name: (lambda *a, **k: events.append(name))  # noqa: E731

        def request(method, **params):
            events.append(method)
            response = responses.pop(0)
            if isinstance(response, BaseException):
                raise response
            return response

        with patch("telegram_monitoring.acquire_worker_singleton", return_value=self.server),                 patch("telegram_monitoring._load_offset", return_value=None),                 patch("telegram_monitoring._telegram_request", side_effect=request),                 patch("telegram_monitoring._process_message", side_effect=record("message")),                 patch("telegram_monitoring.start_lifecycle_thread", side_effect=record("lifecycle")),                 patch("telegram_monitoring.start_market_thread"),                 patch("telegram_monitoring.configure_monitoring_menu", side_effect=record("menu")),                 patch("telegram_monitoring.refresh_command_menu", side_effect=record("refresh")),                 patch("telegram_monitoring._ensure_commands_menu_button",
                      side_effect=record("button")):
            return monitoring.run(), events

    def test_no_menu_or_lifecycle_side_effects_before_ownership(self):
        update = {"update_id": 5, "message": {"text": "/robot"}}
        code, events = self._run_with([
            {"ok": False, "error_code": 502},
            {"ok": True, "result": [update]},
            KeyboardInterrupt(),
        ])
        self.assertEqual(code, 0)
        self.assertEqual(events, ["getUpdates", "getUpdates", "message", "lifecycle", "menu",
                                  "refresh", "button", "getUpdates"])

    def test_conflict_exits_nonzero_and_releases_listener(self):
        code, events = self._run_with([{"ok": False, "error_code": 409}])
        self.assertEqual(code, 1)
        self.assertEqual(events, ["getUpdates"])
        self.assertFalse(monitoring._POLLING_READY.is_set())
        again = monitoring.acquire_worker_singleton(port=self.port)
        self.assertIsNotNone(again)
        again.shutdown()
        again.server_close()

    def test_worker_identity_matches_store_definition_and_missing_db_fails_closed(self):
        monitoring._DATABASE_IDENTITY = None  # restored by the setUp patch
        self.assertEqual(monitoring.database_identity(), self.identity)
        with patch.object(monitoring, "DB_PATH", monitoring.DB_PATH.with_name("missing.sqlite3")),                 patch("telegram_monitoring.acquire_worker_singleton") as acquire,                 patch("telegram_monitoring._telegram_request") as request:
            self.assertEqual(monitoring.run(), 1)
        acquire.assert_not_called()
        request.assert_not_called()

    def test_duplicate_worker_cannot_bind_and_never_polls(self):
        self.assertIsNone(monitoring.acquire_worker_singleton(port=self.port))
        with patch.dict(os.environ, {monitoring.HEALTH_PORT_ENV: str(self.port)}),                 patch("telegram_monitoring._telegram_request") as request,                 patch("telegram_monitoring.configure_monitoring_menu") as menu:
            self.assertEqual(monitoring.run(), 1)
        request.assert_not_called()
        menu.assert_not_called()
        self.assertEqual(self._health()[0], 503)

    def test_reuse_address_policy_is_exclusive_on_windows_and_restart_safe_on_linux(self):
        server_class = monitoring._ExclusiveHealthServer
        self.assertEqual(server_class.allow_reuse_address, sys.platform.startswith("linux"))
        if sys.platform == "win32":
            self.assertFalse(server_class.allow_reuse_address)

    @unittest.skipUnless(sys.platform.startswith("linux"), "TIME_WAIT bind semantics are Linux-specific")
    def test_restart_right_after_stop_rebinds_despite_time_wait_connections(self):
        first = monitoring.acquire_worker_singleton(port=0)
        port = first.server_address[1]
        for _ in range(3):
            with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
                client.sendall(b"GET /health HTTP/1.0\r\n\r\n")
                while client.recv(4096):
                    pass
        first.shutdown()
        first.server_close()
        second = monitoring.acquire_worker_singleton(port=port)
        self.assertIsNotNone(second)
        try:
            self.assertIsNone(monitoring.acquire_worker_singleton(port=port))
        finally:
            second.shutdown()
            second.server_close()

    def test_health_exposes_no_secrets(self):
        monitoring._POLLING_READY.set()
        status, body = self._health()
        self.assertEqual((status, body), (200, {"component": "telegram_monitoring",
                                                "status": "ready",
                                                "database_identity": self.identity}))
        self.assertNotIn("test", json.dumps(body))


class TelegramMarketTests(unittest.TestCase):
    def test_owner_only_market_command(self):
        with patch.object(monitoring.config, "TELEGRAM_CHAT_ID", "123", create=True), \
                patch.object(monitoring, "_send_market") as send:
            for user, chat in ((456, 123), (123, -100), (123, 123)):
                monitoring._process_message({"from": {"id": user}, "chat": {"id": chat},
                                             "text": "/market"})
            send.assert_called_once_with(123)

    def test_single_flight_does_not_block_poller_or_spawn_duplicate(self):
        with patch.object(monitoring.threading, "Thread") as thread:
            monitoring._send_market(123)
            try:
                monitoring._send_market(123)
                thread.assert_called_once_with(target=monitoring._market_worker, args=(123,),
                                               name="telegram-market-request", daemon=True)
                thread.return_value.start.assert_called_once_with()
            finally:
                monitoring._MARKET_REQUEST_LOCK.release()

    def test_market_ranking_exact_windows_activity_coverage_and_staleness(self):
        from telegram_market import (PERIOD_MS, HISTORY_BARS, MAX_AGE_MS,
                                     MarketSnapshot, rank_candles, format_market)
        cutoff = 2_000 * PERIOD_MS

        class Frame:
            def __init__(self, direction):
                self.rows = [
                    {"time": cutoff - (HISTORY_BARS - i) * PERIOD_MS,
                     "open": 100, "high": 101, "low": 99, "close": 100,
                     "turnover": "100"} for i in range(HISTORY_BARS)
                ]
                self.rows[-1].update(high=105, low=95, close=100 + direction * 4,
                                     turnover="300")

            def to_dict(self, orient):
                assert orient == "records"
                return self.rows

        up = rank_candles("AAAUSDT", Frame(1), cutoff)
        down = rank_candles("BBBUSDT", Frame(-1), cutoff)
        self.assertIsNotNone(up)
        self.assertIsNotNone(down)
        self.assertEqual(up.turnover_ratio, 3)
        self.assertEqual(down.range_ratio, 5)
        for pct in up.changes:
            self.assertAlmostEqual(pct, 4)
        for pct in down.changes:
            self.assertAlmostEqual(pct, -4)
        gap = Frame(1)
        gap.rows[4]["time"] += PERIOD_MS
        self.assertIsNone(rank_candles("GAPUSDT", gap, cutoff))
        future = Frame(1)
        future.rows[-1]["time"] = cutoff
        self.assertIsNone(rank_candles("FUTUREUSDT", future, cutoff))
        invalid = Frame(1)
        invalid.rows[-1]["turnover"] = "nan"
        self.assertIsNone(rank_candles("BADUSDT", invalid, cutoff))
        snapshot = MarketSnapshot(cutoff, 3, (down, up))
        card = format_market(snapshot, now_ms=cutoff + 1000)
        self.assertIn("Покрытие: 2/3", card)
        self.assertIn("Неполный охват", card)
        active, rest = card.split("🟢 Лидеры роста")
        growth, decline = rest.split("🔴 Лидеры падения")
        self.assertNotIn("AAAUSDT", active)
        self.assertNotIn("BBBUSDT", active)
        self.assertIn("Первый срез ещё не готов", active)
        self.assertIn("AAAUSDT +4.00%", growth)
        self.assertNotIn("BBBUSDT", growth)
        self.assertIn("BBBUSDT -4.00%", decline)
        self.assertNotIn("AAAUSDT", decline)
        self.assertNotIn("AAAUSDT", format_market(snapshot, now_ms=cutoff + MAX_AGE_MS + 1))

    def test_market_leaders_are_vertical_ranked_lists(self):
        from telegram_market import PERIOD_MS, MarketRow, MarketSnapshot, format_market

        cutoff = 2000 * PERIOD_MS
        rows = (
            MarketRow("BBBUSDT", (1, -2, 0, 1), None, None),
            MarketRow("AAAUSDT", (3, -4, 0, 2), None, None),
        )
        card = format_market(MarketSnapshot(cutoff, 2, rows), now_ms=cutoff)
        growth, decline = card.split("🟢 Лидеры роста")[1].split("🔴 Лидеры падения")
        self.assertIn("15м:\nAAAUSDT +3.00%\nBBBUSDT +1.00%\n", growth)
        self.assertIn("1ч:\nAAAUSDT -4.00%\nBBBUSDT -2.00%\n", decline)
        self.assertIn("4ч:\n—", growth)
        self.assertIn("4ч:\n—", decline)
        self.assertIn("24ч:\nAAAUSDT +2.00%\nBBBUSDT +1.00%", growth)
        self.assertIn("ΔOI и ликвидации: н/д.", decline)

    def test_market_collection_reuses_canonical_source_and_fixed_cutoff(self):
        from telegram_market import PERIOD_MS, HISTORY_BARS, collect_market
        cutoff = 2000 * PERIOD_MS
        get_symbols = lambda: ["AAAUSDT", "BBBUSDT"]
        from unittest.mock import Mock
        candles = Mock(return_value=None)
        event = Mock()
        event.is_set.return_value = False
        event.wait.return_value = False
        result = collect_market(get_symbols, candles, event,
                                clock=lambda: (cutoff + 1234) / 1000,
                                monotonic=lambda: 0)
        self.assertEqual(result.as_of_ms, cutoff)
        self.assertEqual(result.expected, 2)
        self.assertEqual(result.rows, ())
        self.assertEqual(candles.call_count, 2)
        candles.assert_any_call("AAAUSDT", "15", HISTORY_BARS, end_ms=cutoff - 1)
        candles.assert_any_call("BBBUSDT", "15", HISTORY_BARS, end_ms=cutoff - 1)


class MarketTapeTests(unittest.TestCase):
    NOW = 1_800_000_000_000
    SYMBOL = "TESTUSDT"

    def response(self, ages, *, price="100", size="2"):
        return {
            "retCode": 0, "time": self.NOW,
            "result": {"category": "linear", "list": [
                {"symbol": self.SYMBOL, "execId": str(i),
                 "time": str(self.NOW - age), "price": price,
                 "size": size, "side": "Buy"}
                for i, age in enumerate(ages)
            ]},
        }

    def observe(self, response):
        from telegram_market import observe_recent_trades
        return observe_recent_trades(self.SYMBOL, response)

    def test_observed_sustained_activity_and_expiry(self):
        ages = [1000 + i * 1500 for i in range(36)]
        result = self.observe(self.response(ages + [61_000, 300_000]))
        self.assertEqual(result.prints_1m, 36)
        self.assertEqual(result.prints_5m, 37)
        self.assertEqual(result.turnover_1m, 7200)
        self.assertEqual(result.active_10s_buckets, 6)
        self.assertEqual(result.activity_state(self.NOW), "ACTIVE_SUSTAINED_OBSERVED")
        self.assertEqual(result.activity_state(self.NOW + 5000), "QUIET")
        self.assertEqual(result.activity_state(self.NOW + 10001), "UNKNOWN")
        self.assertEqual(result.activity_state(self.NOW - 1), "UNKNOWN")

    def test_thin_and_old_tape_do_not_qualify(self):
        for ages, price, size in [
            ([200, 500, 1000, 24000], "100", "0.1"),
            ([1000 + i * 1500 for i in range(36)], "1", "1"),
            ([24000 + i * 500 for i in range(40)], "100", "2"),
            ([860100, 900000], "100", "2"),
            ([1000] * 40, "100", "2"),
        ]:
            with self.subTest(ages=ages[:4], price=price, size=size):
                result = self.observe(self.response(ages, price=price, size=size))
                self.assertEqual(result.activity_state(self.NOW), "QUIET")

    def test_capped_busy_tape_does_not_invent_continuity(self):
        result = self.observe(self.response([100 + i for i in range(1000)]))
        self.assertTrue(result.truncated_1m)
        self.assertTrue(result.truncated_5m)
        self.assertEqual(result.prints_1m, 1000)
        self.assertEqual(result.active_10s_buckets, 1)
        self.assertEqual(result.activity_state(self.NOW), "ACTIVE_BURST_OBSERVED")

    def test_duplicates_and_invalid_responses(self):
        response = self.response([100, 1000])
        rows = response["result"]["list"]
        rows.append(dict(rows[0]))
        self.assertEqual(self.observe(response).prints_1m, 2)
        rows[-1]["size"] = "999"
        self.assertIsNone(self.observe(response))
        for field, value in [("symbol", "OTHERUSDT"), ("price", "nan"),
                             ("size", "0"), ("time", str(self.NOW + 1)),
                             ("execId", ""), ("side", "invalid")]:
            response = self.response([100])
            response["result"]["list"][0][field] = value
            self.assertIsNone(self.observe(response))
        self.assertIsNone(self.observe(self.response([])))
        self.assertIsNone(self.observe({"retCode": 10006}))



    def test_cached_card_never_requests_exchange(self):
        from telegram_market import MarketRadar
        radar = MarketRadar()
        with patch.object(monitoring, "_MARKET_RADAR", radar), \
                patch.object(monitoring, "_send_text") as send, \
                patch.object(monitoring, "_scanner_request") as status:
            monitoring._MARKET_REQUEST_LOCK.acquire()
            monitoring._market_worker(123)
            self.assertIn("ещё не готов", send.call_args.args[1])
            status.assert_not_called()
            self.assertFalse(monitoring._MARKET_REQUEST_LOCK.locked())

    def test_radar_periodic_snapshot_candles_expiry_and_failure(self):
        from telegram_market import MarketRadar, MarketRow, PERIOD_MS
        from telegram_market_burst import BurstReceipt, BurstRow
        from unittest.mock import Mock
        radar = MarketRadar()
        now = self.NOW // PERIOD_MS * PERIOD_MS
        symbols = Mock(return_value=[self.SYMBOL, "QUIETUSDT"])
        candles = Mock(return_value=object())
        running = Mock(return_value=True)
        burst = BurstReceipt("OBSERVED", 2, 2, now-15000, now,
                             (BurstRow(self.SYMBOL, 36, 7200, now-1),), 100, 1)
        failure = BurstReceipt("RESOURCE_LIMIT", 2, 2, now+300000,
                               None, (), 100, 12)
        sampler = Mock(side_effect=[burst, failure, burst])
        def step(i):
            radar.step(symbols, candles, sampler, now_ms=now+i*1000,
                       monotonic_now=i, should_continue=running)
        with patch("telegram_market.rank_candles",
                   side_effect=lambda symbol, frame, cutoff: MarketRow(
                       symbol, (1, 2, 3, 4), 3, 2, 100000)):
            step(0)
            self.assertIn("ещё не готов", radar.card(now))
            step(1)
            sampler.assert_called_once_with(
                ("QUIETUSDT", self.SYMBOL), should_continue=running)
            active = radar.card(now+1000)
            self.assertIn(self.SYMBOL, active)
            self.assertNotIn("QUIETUSDT", active)
            self.assertIn("сделки получены: 1/2", active)
            self.assertIn("15 с", active)
            self.assertIn("не текущая лента", active)
            step(2)
            step(3)
            self.assertEqual(candles.call_count, 2)
            step(300)
            self.assertEqual(sampler.call_count, 1)
            active = radar.card(now+331000).split("🟢 Лидеры роста")[0]
            self.assertNotIn(self.SYMBOL, active)
            self.assertIn("устарел", active)
            step(301)
            self.assertEqual(sampler.call_count, 2)
            active = radar.card(now+301000).split("🟢 Лидеры роста")[0]
            self.assertNotIn(self.SYMBOL, active)
            self.assertIn("RESOURCE_LIMIT", active)
            before = (symbols.call_count, candles.call_count, sampler.call_count)
            radar.card(now+302000)
            self.assertEqual(before, (symbols.call_count, candles.call_count, sampler.call_count))
            radar.clear()
            self.assertIn("ещё не готов", radar.card(now+302000))
            step(302)
            step(303)
            self.assertEqual(sampler.call_count, 2)
            running.return_value = False
            step(601)
            self.assertEqual(sampler.call_count, 3)
            self.assertNotIn(self.SYMBOL, radar.card(now+601000))


    def test_cadence_does_not_retry_inside_five_minutes(self):
        from telegram_market_burst import BurstCadence
        cadence = BurstCadence()
        self.assertTrue(cadence.claim(0))
        self.assertFalse(cadence.claim(299.999))
        self.assertTrue(cadence.claim(300))
        self.assertFalse(cadence.claim(301))

    def test_common_window_dedup_and_no_inferred_zero(self):
        from telegram_market_burst import TradeWindow
        window = TradeWindow(("AAAUSDT", "BBBUSDT"), 100000)
        trade = {"s": "AAAUSDT", "T": 100001, "i": "id",
                 "S": "Buy", "p": "100", "v": "2"}
        message = {"topic": "publicTrade.AAAUSDT", "data": [
            dict(trade, T=99999), trade, trade.copy(),
            dict(trade, T=115000, i="later")]}
        window.ingest(message)
        row, = window.rows()
        self.assertEqual((row.symbol, row.prints, row.turnover),
                         ("AAAUSDT", 1, 200))
        with self.assertRaises(ValueError):
            window.ingest({"topic": message["topic"],
                           "data": [dict(trade, v="3")]})

    def test_burst_ack_window_and_disconnect(self):
        import json
        from unittest.mock import Mock
        from telegram_market_burst import sample_public_burst
        for disconnect in (False, True):
            with self.subTest(disconnect=disconnect):
                now = [0.0]
                ws = Mock()
                messages = [
                    {"op": "subscribe", "req_id": "0", "success": True},
                    {"topic": "publicTrade.AAAUSDT", "data": [
                        {"s": "AAAUSDT", "T": 101500, "i": "id",
                         "S": "Buy", "p": "100", "v": "2"}]},
                ]
                def recv():
                    now[0] += 1
                    if messages:
                        return json.dumps(messages.pop(0))
                    if disconnect:
                        return ""
                    return json.dumps({"op": "pong"})
                ws.recv.side_effect = recv
                result = sample_public_burst(
                    ["AAAUSDT"], connect=lambda *a, **kw: ws,
                    monotonic=lambda: now[0],
                    clock=lambda: 100 + now[0], cpu_clock=lambda: 0)
                self.assertEqual(result.acked, 1)
                self.assertEqual(result.status,
                                 "DISCONNECTED" if disconnect else "OBSERVED")
                if disconnect:
                    self.assertEqual(result.rows, ())
                    self.assertIsNone(result.end_ms)
                else:
                    self.assertEqual(result.end_ms-result.start_ms, 15000)
                    self.assertEqual(result.rows[0].prints, 1)
                ws.close.assert_called_once()

    def test_rejected_ack_and_cpu_guard_never_publish(self):
        import json
        from unittest.mock import Mock
        from telegram_market_burst import sample_public_burst
        ws = Mock()
        ws.recv.return_value = json.dumps(
            {"op": "subscribe", "req_id": "0", "success": False})
        result = sample_public_burst(
            ["AAAUSDT"], connect=lambda *a, **kw: ws,
            monotonic=lambda: 0, cpu_clock=lambda: 0)
        self.assertEqual(result.status, "ACK_REJECTED")
        self.assertEqual(result.rows, ())
        ws.close.assert_called_once()
        cpu = iter([0, 13, 13, 13])
        connect = Mock()
        result = sample_public_burst(["AAAUSDT"], connect=connect,
                                     cpu_clock=lambda: next(cpu))
        self.assertEqual(result.status, "RESOURCE_LIMIT")
        self.assertEqual(result.rows, ())
        connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
