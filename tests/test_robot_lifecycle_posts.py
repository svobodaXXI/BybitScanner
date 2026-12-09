import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from robot_lifecycle_posts import (
    EVENT_CLOSED, EVENT_OPENED, REMEMBERED_TRADE_IDS, LifecycleEvent, LifecycleState,
    collect_new_lifecycle_events, format_lifecycle_caption, load_lifecycle_state,
    mark_notified, save_lifecycle_state,
)
from robot_position_view import PositionView, format_position_card
from terminal.domain.models import Symbol, TradingAccountId
from terminal.persistence.sqlite_store import SQLiteStore

INIT_MS = 1_000_000


def _trade(trade_id, entry_ms, exit_ms=None, *, symbol="SAGAUSDT", exit_reason=None):
    return SimpleNamespace(
        trade_id=trade_id, symbol=Symbol(symbol), entry_time_ms=entry_ms,
        exit_time_ms=exit_ms, exit_reason=exit_reason,
    )


def _store(*trades):
    # The real query already filters by time; the fake returns everything so the
    # function's own >= initialized_at_ms checks are exercised.
    return SimpleNamespace(load_robot_trades_with_events_since=lambda account, since: trades)


def _kinds(events):
    return [(event.kind, event.trade_id) for event in events]


class LifecycleStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "review_queue" / ".robot_lifecycle_notified"

    def test_first_run_initializes_at_now_and_persists(self):
        state = load_lifecycle_state(self.path, INIT_MS)
        self.assertEqual((state.initialized_at_ms, state.opened, state.closed), (INIT_MS, [], []))
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["initialized_at_ms"], INIT_MS)

    def test_restart_keeps_initialization_time_and_sent_ids(self):
        state = load_lifecycle_state(self.path, INIT_MS)
        mark_notified(state, LifecycleEvent(EVENT_OPENED, "t1", "SAGAUSDT", INIT_MS + 1))
        save_lifecycle_state(self.path, state)

        restarted = load_lifecycle_state(self.path, INIT_MS + 999_999)

        self.assertEqual(restarted.initialized_at_ms, INIT_MS)
        self.assertEqual(restarted.opened, ["t1"])

    def test_damaged_file_reinitializes_at_now(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{broken", encoding="utf-8")
        self.assertEqual(load_lifecycle_state(self.path, INIT_MS + 5).initialized_at_ms, INIT_MS + 5)

    def test_legacy_file_without_watermark_remains_readable(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({
            "initialized_at_ms": INIT_MS, "opened": [], "closed": ["old"],
            "retry_after_ms": INIT_MS + 300_000,
        }), encoding="utf-8")
        state = load_lifecycle_state(self.path, INIT_MS + 1)
        self.assertEqual(state.closed, ["old"])
        self.assertIsNone(state.closed_floor)
        self.assertEqual(state.retry_after_ms, INIT_MS + 300_000)

    def test_mark_notified_keeps_last_200_per_kind(self):
        state = LifecycleState(INIT_MS)
        for index in range(REMEMBERED_TRADE_IDS + 5):
            mark_notified(state, LifecycleEvent(EVENT_CLOSED, f"t{index}", "X", INIT_MS))
        self.assertEqual(len(state.closed), REMEMBERED_TRADE_IDS)
        self.assertEqual(state.closed[0], "t5")
        self.assertEqual(state.opened, [])


class CollectLifecycleEventsTests(unittest.TestCase):
    def test_first_run_does_not_backfill_history(self):
        store = _store(
            _trade("old-closed", INIT_MS - 50, INIT_MS - 10, exit_reason="STOP"),
            _trade("old-open", INIT_MS - 5),
        )
        self.assertEqual(collect_new_lifecycle_events(store, LifecycleState(INIT_MS)), [])

    def test_trade_opened_before_init_reports_only_its_close(self):
        store = _store(_trade("t1", INIT_MS - 5, INIT_MS + 10, exit_reason="TAKE"))
        events = collect_new_lifecycle_events(store, LifecycleState(INIT_MS))
        self.assertEqual(_kinds(events), [(EVENT_CLOSED, "t1")])
        self.assertEqual(events[0].exit_reason, "TAKE")

    def test_closed_between_polls_only_emits_close_and_events_are_time_ordered(self):
        store = _store(
            _trade("t1", INIT_MS + 10, INIT_MS + 10, exit_reason="STOP"),  # same-ms open/close
            _trade("t2", INIT_MS + 5),
            _trade("t3", INIT_MS + 1, INIT_MS + 20, exit_reason="TAKE"),
        )
        events = collect_new_lifecycle_events(store, LifecycleState(INIT_MS))
        self.assertEqual(_kinds(events), [
            (EVENT_OPENED, "t2"), (EVENT_CLOSED, "t1"), (EVENT_CLOSED, "t3"),
        ])

    def test_no_stale_open_post_for_closed_trade(self):
        store = _store(_trade("t1", INIT_MS + 5, INIT_MS + 10, exit_reason="EMERGENCY_CLOSE"))
        events = collect_new_lifecycle_events(store, LifecycleState(INIT_MS))
        self.assertEqual(_kinds(events), [(EVENT_CLOSED, "t1")])
        self.assertEqual(events[0].exit_reason, "EMERGENCY_CLOSE")

    def test_over_200_delivered_closes_dont_replay_after_restart(self):
        trades = tuple(_trade(f"t{i:04d}", INIT_MS + i,
                              INIT_MS + i + 500, exit_reason="EMERGENCY_CLOSE")
                       for i in range(255))
        store = _store(*trades)
        state = LifecycleState(INIT_MS)
        for event in collect_new_lifecycle_events(store, state):
            mark_notified(state, event)
        self.assertEqual(len(state.closed), REMEMBERED_TRADE_IDS)
        # CollectLifecycleEventsTests has no fixture path; own this file locally.
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "lifecycle.json"
        save_lifecycle_state(self.path, state)
        restarted = load_lifecycle_state(self.path, INIT_MS + 200000)
        self.assertEqual(collect_new_lifecycle_events(store, restarted), [])
        self.assertEqual(restarted.closed_floor, (INIT_MS + 555, "t0055"))
        save_lifecycle_state(self.path, restarted)
        self.assertEqual(collect_new_lifecycle_events(
            store, load_lifecycle_state(self.path, INIT_MS + 300000)), [])

    def test_same_millisecond_closes_use_exact_trade_id_tie_breaker(self):
        trades = tuple(_trade(f"t{i:04d}", INIT_MS + 1, INIT_MS + 7,
                              exit_reason="STOP") for i in range(225))
        state = LifecycleState(INIT_MS)
        store = _store(*trades)
        for event in collect_new_lifecycle_events(store, state):
            mark_notified(state, event)
        self.assertEqual(collect_new_lifecycle_events(store, state), [])
        self.assertEqual(state.closed_floor, (INIT_MS + 7, "t0025"))


    def test_rotated_legacy_cache_fences_historical_closes_and_keeps_future(self):
        # Legacy 200-ID bug sends t0..t42 again after sending 243 closes.
        # The newest 200 entries are therefore NOT ordered by close time:
        # [t86..t242, t0..t42]. The old min-floor algorithm replays t43..t85.
        trades = tuple(
            _trade(f"t{i:04d}", INIT_MS, INIT_MS + 100 + i,
                   exit_reason="EMERGENCY_CLOSE") for i in range(243))
        cache = ([f"t{i:04d}" for i in range(86, 243)]
                 + [f"t{i:04d}" for i in range(43)])
        self.assertEqual(len(cache), REMEMBERED_TRADE_IDS)
        store = _store(*trades)
        state = LifecycleState(INIT_MS, closed=cache)
        self.assertEqual(collect_new_lifecycle_events(store, state), [])
        self.assertEqual(state.closed_floor, (INIT_MS + 342, "t0242"))

        # A prior rollout could already have persisted the wrong low floor.
        state.closed_floor = (INIT_MS + 100, "t0000")
        self.assertEqual(collect_new_lifecycle_events(store, state), [])
        self.assertEqual(state.closed_floor, (INIT_MS + 342, "t0242"))

        future = _trade("t0243", INIT_MS, INIT_MS + 343,
                        exit_reason="TAKE")
        self.assertEqual(_kinds(collect_new_lifecycle_events(
            _store(*trades, future), state)), [(EVENT_CLOSED, "t0243")])

    def test_rotated_same_millisecond_cache_suppresses_replay_after_restart(self):
        trades = tuple(
            _trade(f"t{i:04d}", INIT_MS, INIT_MS + 500,
                   exit_reason="STOP") for i in range(243))
        cache = ([f"t{i:04d}" for i in range(86, 243)]
                 + [f"t{i:04d}" for i in range(43)])
        state = LifecycleState(INIT_MS, closed=cache)
        store = _store(*trades)
        self.assertEqual(collect_new_lifecycle_events(store, state), [])
        self.assertEqual(state.closed_floor, (INIT_MS + 500, "t0242"))

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lifecycle.json"
            save_lifecycle_state(path, state)
            restarted = load_lifecycle_state(path, INIT_MS + 1000)
        self.assertEqual(collect_new_lifecycle_events(store, restarted), [])
        future = _trade("t0243", INIT_MS, INIT_MS + 500, exit_reason="STOP")
        self.assertEqual(_kinds(collect_new_lifecycle_events(
            _store(*trades, future), restarted)), [(EVENT_CLOSED, "t0243")])

    def test_old_late_close_does_not_rewind_watermark(self):
        trades = [_trade(f"t{i:04d}", INIT_MS + i, INIT_MS + i + 500,
                         exit_reason="TAKE") for i in range(255)]
        state = LifecycleState(INIT_MS)
        for event in collect_new_lifecycle_events(_store(*trades), state):
            mark_notified(state, event)
        collect_new_lifecycle_events(_store(*trades), state)
        floor = state.closed_floor
        trades.append(_trade("late", INIT_MS, INIT_MS + 1, exit_reason="STOP"))
        self.assertEqual(collect_new_lifecycle_events(_store(*trades), state), [])
        self.assertEqual(state.closed_floor, floor)

    def test_missing_retained_trade_id_blocks_unsafe_watermark(self):
        state = LifecycleState(
            INIT_MS, closed=[f"t{i:04d}" for i in range(REMEMBERED_TRADE_IDS)])
        with self.assertRaisesRegex(ValueError, "watermark cannot be verified"):
            collect_new_lifecycle_events(_store(), state)

    def test_restart_skips_sent_and_resends_unsent(self):
        store = _store(_trade("t1", INIT_MS + 1, INIT_MS + 20, exit_reason="STOP"), _trade("t2", INIT_MS + 2))
        state = LifecycleState(INIT_MS, opened=["t1", "t2"], closed=[])
        # t1 "открыта" and t2 were already sent; t1 "закрыта" was not (e.g. listener was down).
        self.assertEqual(_kinds(collect_new_lifecycle_events(store, state)), [(EVENT_CLOSED, "t1")])
        state.closed.append("t1")
        self.assertEqual(collect_new_lifecycle_events(store, state), [])


class LifecycleCaptionTests(unittest.TestCase):
    def _view(self, fees_usdt=Decimal("0.0277"), **trade_overrides):
        # Stored fees_costs_usdt / realized_pnl_pct (closing leg only) must not be shown.
        trade = SimpleNamespace(
            exit_price=Decimal("0.0249"), exit_reason="STOP",
            realized_pnl_usdt=Decimal("-0.5"), fees_costs_usdt=Decimal("0.0137"),
            realized_pnl_pct=Decimal("-2.02"), entry_quantity=Decimal("1000"),
            average_entry=Decimal("0.0254"),
        )
        for key, value in trade_overrides.items():
            setattr(trade, key, value)
        return PositionView(
            symbol="SAGAUSDT", direction="LONG", is_open=False, quantity=Decimal("1000"),
            average_entry=Decimal("0.0254"), stop_price=Decimal("0.0249"),
            take_price=Decimal("0.0284"), pattern="Falling Wedge", trade=trade,
            fees_usdt=fees_usdt,
        )

    def test_opened_caption(self):
        view = PositionView(
            symbol="SAGAUSDT", direction="LONG", is_open=True, quantity=Decimal("100"),
            average_entry=Decimal("0.0254"), stop_price=Decimal("0.0249"),
            take_price=Decimal("0.0284"), pattern="Falling Wedge", trade=SimpleNamespace(),
        )
        caption = format_lifecycle_caption(LifecycleEvent(EVENT_OPENED, "t1", "SAGAUSDT", 1), view)
        self.assertTrue(caption.startswith("🤖 Сделка открыта\n\nSAGAUSDT · LONG"))
        for text in ("Объём: 100", "Средний вход: 0.0254", "SL: 0.0249", "TP: 0.0284",
                     "Паттерн: Falling Wedge"):
            self.assertIn(text, caption)

    def test_all_patterns_number_only_proven_filled_trade_attempts(self):
        from dataclasses import replace
        view = PositionView(
            symbol="SAGAUSDT", direction="LONG", is_open=True, quantity=Decimal("100"),
            average_entry=Decimal("0.0254"), stop_price=Decimal("0.0249"),
            take_price=Decimal("0.0284"), pattern="Falling Wedge", trade=SimpleNamespace(),
        )
        event = LifecycleEvent(EVENT_OPENED, "t1", "SAGAUSDT", 1)
        self.assertTrue(format_lifecycle_caption(event, view).startswith("🤖 Сделка открыта"))
        for index, label in ((2, "Повторный перезаход №1"), (3, "Повторный перезаход №2")):
            caption = format_lifecycle_caption(event, replace(view, reentry_attempt_index=index))
            self.assertTrue(caption.startswith("🤖 " + label))
        self.assertNotIn("Повторный", format_lifecycle_caption(
            event, replace(view, reentry_attempt_index=None)))

    def test_mirror_lifecycle_uses_source_type_and_no_unproven_role_switch(self):
        from dataclasses import replace
        view = PositionView(
            symbol="SAGAUSDT", direction="SHORT", is_open=True, quantity=Decimal("100"),
            average_entry=Decimal("0.0254"), stop_price=Decimal("0.0249"),
            take_price=Decimal("0.0284"), pattern="MIRROR", trade=SimpleNamespace(),
            mirror_campaign=True, mirror_timeframe="5", mirror_level_source="swing_zone",
            reentry_attempt_index=2,
        )
        opened = LifecycleEvent(EVENT_OPENED, "t1", "SAGAUSDT", 1)
        self.assertEqual(format_lifecycle_caption(opened, view),
            "🪞 Повторный перезаход №1\nSAGAUSDT · 5m\nГоризонтальный зеркальный уровень\nСмена роли не подтверждена")
        self.assertEqual(format_lifecycle_caption(opened, replace(view, reentry_attempt_index=None)),
            "🪞 Сделка открыта\nSAGAUSDT · 5m\nГоризонтальный зеркальный уровень\nСмена роли не подтверждена")
        closed = LifecycleEvent(EVENT_CLOSED, "t1", "SAGAUSDT", 2, "STOP")
        closed_view = replace(
            view, is_open=False, fees_usdt=Decimal("0.0277"),
            trade=SimpleNamespace(
                realized_pnl_usdt=Decimal("-0.5"),
                entry_quantity=Decimal("100"),
                average_entry=Decimal("0.0254"),
            ),
        )
        closed_caption = format_lifecycle_caption(closed, closed_view)
        self.assertIn("Сделка закрыта · по стопу", closed_caption)
        self.assertIn(
            "SAGAUSDT · SHORT\nГоризонтальный зеркальный уровень\n"
            "Итог: -0.5277 USDT (-20.78%) (комиссия: 0.0277 USDT)",
            closed_caption,
        )
        self.assertNotIn("Статус: закрыта", closed_caption)
        self.assertIn("Смена роли не подтверждена", closed_caption)
        self.assertEqual(closed_caption.count("Горизонтальный зеркальный уровень"), 1)
        self.assertIn("Смена роли подтверждена", format_lifecycle_caption(opened,
            replace(view, mirror_retest_confirmed=True)))
        self.assertIn("Паттерн: Горизонтальный зеркальный уровень", format_position_card(view))
        unknown = replace(view, mirror_campaign=False)
        self.assertIn("Источник не подтверждён", format_lifecycle_caption(opened, unknown))
        self.assertNotIn("Горизонтальный зеркальный уровень", format_position_card(unknown))
        pattern = replace(view, mirror_level_source="pattern_boundary",
                          mirror_pattern="Rising Wedge", mirror_retest_confirmed=False)
        self.assertIn("Граница паттерна · Rising Wedge", format_lifecycle_caption(opened, pattern))

    def test_closed_caption_reason_and_result(self):
        for reason, label in (
            ("STOP", "по стопу"), ("TAKE", "по тейку"),
            ("EMERGENCY_CLOSE", "аварийное закрытие"), ("MANUAL", "MANUAL"),
        ):
            with self.subTest(reason=reason):
                event = LifecycleEvent(EVENT_CLOSED, "t1", "SAGAUSDT", 1, reason)
                caption = format_lifecycle_caption(event, self._view(exit_reason=reason))
                self.assertTrue(caption.startswith(f"🤖 Сделка закрыта · {label}\n\n"))
                self.assertNotIn("Выход:", caption)
                # (-0.5 - 0.0277) / (1000 * 0.0254) * 100 = -2.08
                self.assertIn(
                    "Итог: -0.5277 USDT (-2.08%) (комиссия: 0.0277 USDT)",
                    caption,
                )
                self.assertNotIn("PnL:", caption)
                self.assertLessEqual(len(caption), 1024)

    def test_closed_caption_without_fees(self):
        event = LifecycleEvent(EVENT_CLOSED, "t1", "SAGAUSDT", 1, "TAKE")
        caption = format_lifecycle_caption(event, self._view(fees_usdt=None))
        self.assertIn("Итог: — (комиссия: —)", caption)
        self.assertNotIn("до комиссий", caption)


class LifecycleDeliveryRaceTests(unittest.TestCase):
    def test_closed_after_collection_is_not_sent_as_opened(self):
        from contextlib import nullcontext
        from unittest.mock import patch
        import telegram_monitoring as monitoring

        trade = _trade("t1", INIT_MS + 5)
        store = _store(trade)
        state = LifecycleState(INIT_MS)
        view = PositionView(
            symbol="SAGAUSDT", direction="LONG", is_open=False,
            quantity=Decimal("1"), average_entry=Decimal("1"),
            stop_price=Decimal("0.9"), take_price=Decimal("1.1"),
            pattern="Falling Wedge", trade=SimpleNamespace(exit_time_ms=INIT_MS + 10),
        )
        with patch.object(monitoring, "_owner_id", return_value="123"), \
             patch.object(monitoring, "_robot_store", return_value=nullcontext(store)), \
             patch.object(monitoring, "load_lifecycle_state", return_value=state), \
             patch.object(monitoring, "load_position_view", return_value=view), \
             patch.object(monitoring, "save_lifecycle_state") as saved, \
             patch.object(monitoring, "_send_lifecycle_post", return_value=True) as send:
            # Open at selection, but closed by the time the view is read.
            monitoring.poll_lifecycle_once(now_ms=INIT_MS + 6)
            send.assert_not_called()
            self.assertEqual(state.opened, ["t1"])
            self.assertEqual(state.closed, [])
            saved.assert_called_once()

            # The next poll still sends the real close, without a duplicate open.
            trade.exit_time_ms = INIT_MS + 10
            trade.exit_reason = "STOP"
            monitoring.poll_lifecycle_once(now_ms=INIT_MS + 11)
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args.args[1].kind, EVENT_CLOSED)
            self.assertEqual(state.closed, ["t1"])


class MirrorChartDeliveryTests(unittest.TestCase):
    def test_missing_mirror_chart_is_not_marked_delivered(self):
        from unittest.mock import patch
        import telegram_monitoring as monitoring
        view = PositionView(
            symbol="SAGAUSDT", direction="LONG", is_open=True, quantity=Decimal("1"),
            average_entry=Decimal("1"), stop_price=Decimal("0.9"),
            take_price=Decimal("1.2"), pattern="MIRROR",
            trade=SimpleNamespace(), mirror_campaign=True,
        )
        with patch.object(monitoring, "render_position_chart", side_effect=ValueError("no candles")), \
             patch.object(monitoring, "_send_text") as text_sender:
            self.assertFalse(monitoring._send_chart_card(
                "123", view, None, "card", {"inline_keyboard": []}, require_chart=True))
            text_sender.assert_not_called()

    def test_failed_mirror_photo_is_not_counted_as_successful_text(self):
        from unittest.mock import patch
        import telegram_monitoring as monitoring
        view = PositionView(
            symbol="SAGAUSDT", direction="LONG", is_open=True, quantity=Decimal("1"),
            average_entry=Decimal("1"), stop_price=Decimal("0.9"),
            take_price=Decimal("1.2"), pattern="MIRROR",
            trade=SimpleNamespace(), mirror_campaign=True,
        )
        with patch.object(monitoring, "render_position_chart", return_value="chart.png"), \
             patch.object(monitoring.telegram_bot, "send_photo", side_effect=RuntimeError("gateway")), \
             patch.object(monitoring, "_send_text") as text_sender:
            self.assertFalse(monitoring._send_chart_card(
                "123", view, None, "card", {"inline_keyboard": []}, require_chart=True))
            text_sender.assert_not_called()


class MirrorAttachmentClassificationTests(unittest.TestCase):
    def test_only_attached_execution_is_mirror_not_not_attached_box(self):
        from unittest.mock import patch
        from robot_position_view import load_position_view

        trade = SimpleNamespace(
            trade_id="t1", candidate_id="c1", symbol=Symbol("SAGAUSDT"),
            entry_time_ms=1000, exit_time_ms=2000, direction="LONG",
            pattern="IKIGAI_BOX", entry_quantity=Decimal("1"),
            average_entry=Decimal("100"), stop_price=Decimal("98"),
            take_price=Decimal("105"), exit_price=Decimal("103"),
            exit_reason="TAKE", realized_pnl_usdt=Decimal("3"),
            fees_costs_usdt=Decimal("0.1"))
        metadata = {
            "decision": "NOT_ATTACHED", "mirror_level_source": "swing_zone",
            "mirror_timeframe": "5", "boundary": {"anchor_price": "100"},
        }
        candidate = SimpleNamespace(
            robot_state={"execution": {"mirror": metadata}},
            signal_snapshot={"pattern": "IKIGAI_BOX"},
        )
        store = SimpleNamespace(
            get_position_projection=lambda key: None,
            get_robot_trade=lambda trade_id: trade,
            get_robot_candidate=lambda candidate_id: candidate,
            get_robot_reentry_attempt_index=lambda account, candidate_id: None,
        )
        with patch("robot_position_view._trade_markers", return_value=((), None)):
            not_attached = load_position_view(store, "SAGAUSDT", trade_id="t1", now_ms=2000)
            self.assertFalse(not_attached.mirror_campaign)
            self.assertIsNone(not_attached.mirror_level_source)
            self.assertIsNone(not_attached.mirror_boundary)
            self.assertNotIn("Горизонтальный зеркальный уровень", format_lifecycle_caption(
                LifecycleEvent(EVENT_OPENED, "t1", "SAGAUSDT", 1000), not_attached))
            metadata["decision"] = "ATTACHED"
            attached = load_position_view(store, "SAGAUSDT", trade_id="t1", now_ms=2000)
            self.assertTrue(attached.mirror_campaign)
            self.assertEqual(attached.mirror_level_source, "swing_zone")
            self.assertIn("Горизонтальный зеркальный уровень", format_lifecycle_caption(
                LifecycleEvent(EVENT_OPENED, "t1", "SAGAUSDT", 1000), attached))
            metadata.pop("decision")
            absent = load_position_view(store, "SAGAUSDT", trade_id="t1", now_ms=2000)
            self.assertFalse(absent.mirror_campaign)


class CampaignHistoryMarkerTests(unittest.TestCase):
    def test_only_closed_prior_same_campaign_fills_are_added(self):
        from unittest.mock import patch
        from robot_position_view import TradeMarker, load_position_view

        current = SimpleNamespace(
            trade_id="current", candidate_id="candidate-2", symbol=Symbol("SAGAUSDT"),
            entry_time_ms=3000, exit_time_ms=4000, direction="LONG", pattern="MIRROR",
            entry_quantity=Decimal("1"), average_entry=Decimal("101"),
            stop_price=Decimal("99"), take_price=Decimal("105"), exit_price=Decimal("102"))
        prior = SimpleNamespace(
            trade_id="prior", candidate_id="candidate-1", symbol=Symbol("SAGAUSDT"),
            entry_time_ms=1000, exit_time_ms=2000)
        unfinished = SimpleNamespace(
            trade_id="unfinished", candidate_id="candidate-3", symbol=Symbol("SAGAUSDT"),
            entry_time_ms=1500, exit_time_ms=None)
        source = SimpleNamespace(robot_state={"execution": {"mirror": {
            "decision": "ATTACHED", "mirror_level_source": "swing_zone",
            "mirror_timeframe": "5"}}},
            signal_snapshot=None)
        store = SimpleNamespace(
            get_position_projection=lambda key: None,
            get_robot_trade=lambda trade_id: current,
            get_robot_candidate=lambda candidate_id: source,
            get_robot_reentry_attempt_index=lambda account, candidate_id: 2,
            load_robot_reentry_campaign_trades=lambda account, candidate_id:
                (prior, current, unfinished),
        )
        filled_old = TradeMarker(1200, Decimal("100"), "Buy", True)
        hollow_old = TradeMarker(1250, Decimal("99"), "Buy", False)
        filled_current = TradeMarker(3100, Decimal("101"), "Buy", True)
        def fake_markers(store, account, trade, candidate, *, now_ms):
            if trade.trade_id == "prior":
                return (filled_old, hollow_old), Decimal("0.1")
            return (filled_current,), Decimal("0.2")

        with patch("robot_position_view._trade_markers", side_effect=fake_markers):
            view = load_position_view(store, "SAGAUSDT", trade_id="current", now_ms=4000)
        self.assertEqual(view.markers, (filled_old, filled_current))
        self.assertEqual(view.fees_usdt, Decimal("0.2"))  # no prior fees in current trade PnL


class LifecycleStoreQueryTests(unittest.TestCase):
    """The new read-only store query against a real SQLite schema."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.account = TradingAccountId("paper")
        self.store = SQLiteStore.open(Path(self.temp.name) / "paper.sqlite3")
        self.addCleanup(self.store.close)

    def _open(self, candidate_id, entry_ms):
        self.store.create_robot_candidate(
            candidate_id=candidate_id, trading_account_id=self.account, symbol=Symbol("SAGAUSDT"),
            status="APPROVED", signal_snapshot={"pattern": "Falling Wedge", "id": candidate_id},
            approved_at_ms=100, updated_at_ms=100,
        )
        self.store.create_robot_trade(
            trade_id=f"robot-trade-{candidate_id}", trading_account_id=self.account,
            candidate_id=candidate_id, symbol=Symbol("SAGAUSDT"), direction="LONG",
            pattern="Falling Wedge", source_timeframe="1", signal_time_ms=100,
            entry_time_ms=entry_ms, entry_path="LIMIT", actual_wv=Decimal("1"),
            average_entry=Decimal("100"), stop_price=Decimal("98"), take_price=Decimal("105"),
            entry_quantity=Decimal("1"), entry_position_version=1, created_at_ms=entry_ms,
        )

    def _close(self, candidate_id, exit_ms):
        self.store.close_robot_trade(
            f"robot-trade-{candidate_id}", exit_time_ms=exit_ms, exit_price=Decimal("98"),
            exit_reason="STOP", realized_pnl_usdt=Decimal("-2"), realized_pnl_pct=Decimal("-2.1"),
            fees_costs_usdt=Decimal("0.1"), updated_at_ms=exit_ms,
        )

    def test_query_returns_trades_opened_or_closed_since(self):
        self._open("history", 500)
        self._close("history", 600)
        self._open("closed-after", 800)
        self._close("closed-after", 1200)
        self._open("opened-after", 1500)

        trades = self.store.load_robot_trades_with_events_since(self.account, 1000)
        self.assertEqual(
            [trade.trade_id for trade in trades],
            ["robot-trade-closed-after", "robot-trade-opened-after"],
        )
        events = collect_new_lifecycle_events(self.store, LifecycleState(1000))
        self.assertEqual(_kinds(events), [
            (EVENT_CLOSED, "robot-trade-closed-after"), (EVENT_OPENED, "robot-trade-opened-after"),
        ])


if __name__ == "__main__":
    unittest.main()
