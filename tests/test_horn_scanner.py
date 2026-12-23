"""HORN-4: observation-only Broadening («Рупор») Scanner integration.

Detection on the closed prefix, chart rendering, Telegram delivery and
deduplication, incremental evidence, visible progress, coexistence with Wedge
delivery and the absence of any trading path. No exchange or Telegram calls.
"""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

import tests.test_telegram_delivery  # noqa: F401  offline config/API stubs
import horn_scanner
import main
from tests.test_broadening_detector import FIVE, FOUR, zigzag


def snapshot(points, closed_length):
    """Closed candles 0..closed_length-1 plus one extra (possibly open) Bybit candle."""
    closed = zigzag(points, closed_length)
    open_bar = closed.iloc[[-1]].copy()
    open_bar["time"] = int(closed["time"].iloc[-1]) + 300000
    open_bar[["open", "high", "low", "close"]] = [150.0, 160.0, 40.0, 50.0]  # wild, must be ignored
    return pd.concat([closed, open_bar], ignore_index=True)


def read_events(root):
    path = Path(root) / horn_scanner.EVENTS_FILE
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class ObserveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "evidence")
        self.charts = os.path.join(self.tmp.name, "charts")

    def tearDown(self):
        self.tmp.cleanup()

    def observe(self, candles, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()):
            return horn_scanner.observe_broadening(
                "TESTUSDT", candles, timeframe="5", chart_dir=self.charts, root=self.root, **kwargs
            )

    def test_four_pivots_preliminary_with_chart_and_incremental_evidence(self):
        candles = snapshot(FOUR, 112)  # closed 0..111: LOW108 confirmed at 111
        observation = self.observe(candles)
        self.assertEqual(observation["stage"], "PRELIMINARY")
        times = [int(candles["time"].iloc[i]) for i in (72, 84, 96, 108)]
        self.assertEqual([a["time_ms"] for a in observation["anchors"]], times)
        self.assertEqual([a["side"] for a in observation["anchors"]], ["H", "L", "H", "L"])
        self.assertEqual(observation["start_time_ms"], times[0])
        self.assertEqual(observation["decision_time_ms"], int(candles["time"].iloc[111]))
        self.assertGreater(observation["upper_line"]["slope"], 0)
        self.assertLess(observation["lower_line"]["slope"], 0)
        self.assertTrue(Path(observation["chart_path"]).is_file())
        ohlc = pd.read_csv(observation["ohlc_path"])
        self.assertEqual(len(ohlc), 112)  # the open candle is never stored or used
        (event,) = read_events(self.root)
        self.assertEqual(event["event"], "horn_detected")
        self.assertEqual(event["identity"], observation["identity"])
        self.assertEqual(event["stage"], "PRELIMINARY")
        self.assertNotIn("direction", json.dumps(event).lower())

    def test_open_candle_never_changes_the_observation(self):
        a = self.observe(snapshot(FOUR, 112))
        candles = snapshot(FOUR, 112)
        candles.loc[len(candles) - 1, ["high", "low"]] = [999.0, 0.001]
        b = self.observe(candles)
        self.assertEqual(
            (a["identity"], a["anchors"], a["upper_line"], a["lower_line"]),
            (b["identity"], b["anchors"], b["upper_line"], b["lower_line"]),
        )

    def test_five_pivots_mature(self):
        observation = self.observe(snapshot(FIVE, 133))
        self.assertEqual(observation["stage"], "MATURE")
        self.assertEqual(len(observation["anchors"]), 5)

    def test_no_formation_writes_nothing(self):
        flat = snapshot([(0, 100.0), (120, 100.5)], 121)
        self.assertIsNone(self.observe(flat))
        self.assertFalse(Path(self.root).exists())

    def test_wedge_on_same_snapshot_is_kept_next_to_horn(self):
        candles = snapshot(FOUR, 112)
        wedge = {
            "pattern": "Falling Wedge", "detected": True,
            "geometry": {"start_index": 60, "end_index": 110,
                         "upper_line": {"slope": -0.1, "intercept": 110.0, "anchor_index": 60, "second_index": 96},
                         "lower_line": {"slope": -0.05, "intercept": 101.0, "anchor_index": 84, "second_index": 108}},
        }
        observation = self.observe(candles, wedge_result=wedge)
        kept = observation["wedge_on_same_snapshot"]
        self.assertEqual(kept["pattern"], "Falling Wedge")
        self.assertEqual(kept["start_time_ms"], int(candles["time"].iloc[60]))
        self.assertEqual(read_events(self.root)[0]["wedge_on_same_snapshot"]["pattern"], "Falling Wedge")


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "evidence")
        self.charts = os.path.join(self.tmp.name, "charts")
        self.memory = {}

    def tearDown(self):
        self.tmp.cleanup()

    def observation(self, points=FOUR, length=112):
        with contextlib.redirect_stdout(io.StringIO()):
            return horn_scanner.observe_broadening(
                "TESTUSDT", snapshot(points, length), timeframe="5", chart_dir=self.charts, root=self.root,
            )

    def send(self, observation, responses, test_mode=False):
        with patch.object(horn_scanner.config, "TELEGRAM_ENABLED", True), \
                patch.object(horn_scanner, "get_telegram_chat_ids", return_value=("owner", "friend")), \
                patch.object(horn_scanner, "load_memory", side_effect=lambda: self.memory), \
                patch.object(horn_scanner, "save_memory", side_effect=lambda m: self.memory.update(m)), \
                patch.object(horn_scanner, "send_photo", side_effect=responses) as photo:
            result = horn_scanner.send_broadening_observation(
                "TESTUSDT", observation, timeframe="5", test_mode=test_mode, root=self.root,
            )
        return result, photo

    def test_card_is_observation_only_and_deduplicated(self):
        observation = self.observation()
        ok = {"ok": True, "result": {"message_id": 7}}
        result, photo = self.send(observation, [ok, ok])
        self.assertTrue(result)
        self.assertEqual(photo.call_count, 2)
        caption = photo.call_args.kwargs["caption"]
        self.assertIn("Рупор", caption)
        self.assertIn("PRELIMINARY", caption)
        self.assertNotIn("LONG", caption)
        self.assertNotIn("SHORT", caption)
        markup = photo.call_args.kwargs["reply_markup"]["inline_keyboard"]
        buttons = [button for row in markup for button in row]
        self.assertTrue(all("url" in b and "callback_data" not in b for b in buttons), buttons)
        deliveries = [e for e in read_events(self.root) if e["event"] == "horn_delivery"]
        self.assertEqual({(e["chat_id"], e["ok"], e["message_id"]) for e in deliveries},
                         {("owner", True, 7), ("friend", True, 7)})
        # Same formation and stage on the next pass: nothing is sent again.
        result, photo = self.send(observation, [])
        self.assertFalse(result)
        photo.assert_not_called()

    def test_owner_editor_opens_exact_archived_horn_candles_and_two_rays(self):
        from urllib.parse import parse_qs, urlsplit
        from signal_archive import load_frozen_signal_geometry, load_original_signal

        observation = self.observation()
        with patch.dict(os.environ, {
            "BYBITSCANNER_SIGNAL_ARCHIVE_DIR": os.path.join(self.tmp.name, "signal-archive"),
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "https://workspace.example.org",
        }), patch.object(horn_scanner.config, "TELEGRAM_ENABLED", True), \
                patch.object(horn_scanner, "get_telegram_owner_chat_id", return_value="owner"), \
                patch.object(horn_scanner, "get_telegram_chat_ids", return_value=("owner",)), \
                patch.object(horn_scanner, "load_memory", side_effect=lambda: self.memory), \
                patch.object(horn_scanner, "save_memory", side_effect=lambda m: self.memory.update(m)), \
                patch.object(horn_scanner, "send_photo", return_value={"ok": True, "result": {"message_id": 7}}) as photo:
            self.assertTrue(horn_scanner.send_broadening_observation(
                "TESTUSDT", observation, timeframe="5", root=self.root,
            ))
            rows = photo.call_args.kwargs["reply_markup"]["inline_keyboard"]
            buttons = [button for row in rows for button in row]
            editor = next(button for button in buttons if button["text"] == "✏️ Редактор")
            params = parse_qs(urlsplit(editor["web_app"]["url"]).query)
            self.assertEqual(params["mode"], ["EDITOR"])
            self.assertEqual(params["symbol"], ["TESTUSDT"])
            self.assertEqual(params["timeframe"], ["5m"])
            source_id = params["signal_id"][0]
            self.assertTrue(source_id.startswith("source-original:"))
            frozen = load_frozen_signal_geometry(source_id)
            self.assertIsNotNone(frozen)
            self.assertEqual(load_original_signal([source_id])["pattern"], "Broadening")
            self.assertEqual(frozen["signal_id"], source_id)
            self.assertEqual(frozen["bars"][-1]["open_time_ms"], observation["decision_time_ms"])
            self.assertEqual(len(frozen["bars"]), 112)
            self.assertEqual({ray["boundary_id"] for ray in frozen["boundaries"]},
                             {"upper", "lower"})
            for ray in frozen["boundaries"]:
                line = observation[ray["boundary_id"] + "_line"]
                self.assertEqual(ray["kind"], "ray")
                self.assertEqual(ray["anchors"], [
                    {"bar_open_time_ms": line["anchor_time_ms"], "price": float(line["anchor_price"])},
                    {"bar_open_time_ms": line["second_time_ms"], "price": float(line["second_price"])},
                ])
            self.assertTrue(any(button["text"] == "↩️ К сигналу" for button in buttons))
            self.assertNotIn("direction", frozen)
            self.assertNotIn("trade_side", frozen)

    def test_missing_frozen_horn_source_does_not_send_symbol_only_editor(self):
        observation = self.observation()
        observation.pop("_frozen_geometry_candles")
        with patch.dict(os.environ, {
            "BYBITSCANNER_SIGNAL_ARCHIVE_DIR": os.path.join(self.tmp.name, "signal-archive"),
            "BYBITSCANNER_TERMINAL_HTTPS_URL": "https://workspace.example.org",
        }), patch.object(horn_scanner.config, "TELEGRAM_ENABLED", True), \
                patch.object(horn_scanner, "get_telegram_owner_chat_id", return_value="owner"), \
                patch.object(horn_scanner, "get_telegram_chat_ids", return_value=("owner",)), \
                patch.object(horn_scanner, "load_memory", side_effect=lambda: self.memory), \
                patch.object(horn_scanner, "save_memory", side_effect=lambda m: self.memory.update(m)), \
                patch.object(horn_scanner, "send_photo", return_value={"ok": True, "result": {"message_id": 7}}) as photo:
            self.assertTrue(horn_scanner.send_broadening_observation(
                "TESTUSDT", observation, timeframe="5", root=self.root,
            ))
            buttons = [button for row in photo.call_args.kwargs["reply_markup"]["inline_keyboard"]
                       for button in row]
            self.assertFalse(any(button["text"] == "✏️ Редактор" for button in buttons))
            self.assertFalse(any(button["text"] == "↩️ К сигналу" for button in buttons))

    def test_upgrade_to_mature_is_delivered_once_more(self):
        preliminary = self.observation()
        mature = dict(preliminary, stage="MATURE",
                      formation=SimpleNamespace(**{**vars(preliminary["formation"]), "stage": "MATURE"}))
        ok = {"ok": True, "result": {"message_id": 1}}
        self.send(preliminary, [ok, ok])
        result, photo = self.send(mature, [ok, ok])
        self.assertTrue(result)
        self.assertEqual(photo.call_count, 2)
        self.assertIn("MATURE", photo.call_args.kwargs["caption"])
        result, photo = self.send(mature, [])
        photo.assert_not_called()

    def test_failed_recipient_stays_retryable(self):
        observation = self.observation()
        result, _ = self.send(observation, [{"ok": True, "result": {"message_id": 3}}, RuntimeError("timeout https://example.invalid/secret-token")])
        self.assertFalse(result)
        failed = [e for e in read_events(self.root) if e["event"] == "horn_delivery" and not e["ok"]]
        self.assertEqual(failed[0]["chat_id"], "friend")
        self.assertEqual(failed[0]["error"], "RuntimeError")
        result, photo = self.send(observation, [{"ok": True, "result": {"message_id": 4}}])
        self.assertTrue(result)
        self.assertEqual(photo.call_args.args[1], "friend")

    def test_malformed_receipts_stay_retryable(self):
        observation = self.observation()
        ok = {"ok": True, "result": {"message_id": 7}}
        invalid = [
            {"ok": True}, {"ok": True, "result": []},
            {"ok": 1, "result": {"message_id": 7}},
            *[{"ok": True, "result": {"message_id": value}}
              for value in (None, True, 0, -1, "7", 7.5, {})],
        ]
        for response in invalid:
            with self.subTest(response=response):
                self.memory.clear()
                result, _ = self.send(observation, [ok, response])
                self.assertFalse(result)
                failed = [e for e in read_events(self.root)
                          if e["event"] == "horn_delivery" and not e["ok"]]
                self.assertIsNone(failed[-1]["message_id"])
                result, photo = self.send(observation, [ok])
                self.assertTrue(result)
                self.assertEqual(photo.call_args.args[1], "friend")

    def test_test_mode_does_not_persist_memory(self):
        observation = self.observation()
        ok = {"ok": True, "result": {"message_id": 9}}
        self.send(observation, [ok, ok], test_mode=True)
        self.assertEqual(self.memory, {})


class NoTradingPathTest(unittest.TestCase):
    def test_module_has_no_trading_dependency(self):
        source = Path(horn_scanner.__file__).read_text(encoding="utf-8")
        imports = [line for line in source.splitlines() if line.startswith(("import ", "from "))]
        for forbidden in ("robot", "admission", "pattern_robot_integration", "terminal", "order", "autopilot", "paper"):
            self.assertFalse([line for line in imports if forbidden in line.lower()], forbidden)


class ScanLoopTest(unittest.TestCase):
    def run_pass(self, *, wedge=None, horn_failure=None, horn_setting="1"):
        candles = snapshot(FOUR, 112)
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {
                "BYBITSCANNER_IKIGAI_BOX_SIGNALS": "0",
                "BYBITSCANNER_HORN_OBSERVATION": horn_setting or "0",
                # HORN-only accounting fixture: MIRROR has independent inputs/errors.
                "BYBITSCANNER_MIRROR_OBSERVATION": "0",
                "BYBITSCANNER_HORN_EVIDENCE_DIR": os.path.join(tmp, "evidence"),
            }))
            if horn_setting is None:
                os.environ.pop("BYBITSCANNER_HORN_OBSERVATION", None)
            stack.enter_context(patch.object(main, "MAX_SYMBOLS", None))
            stack.enter_context(patch.object(main.config, "TELEGRAM_TEST_MODE", False))
            stack.enter_context(patch.object(main, "get_symbols", return_value=["AUSDT", "BUSDT"]))
            stack.enter_context(patch.object(main, "analyze_symbol", return_value={"result": wedge, "data": candles}))
            stack.enter_context(patch("l_shape_scanner.observe_l_shape", return_value=None))
            observe = stack.enter_context(patch.object(
                horn_scanner, "observe_broadening",
                side_effect=horn_failure or (lambda symbol, data, **kw: {"identity": f"horn:{symbol}", "stage": "PRELIMINARY"}),
            ))
            deliver = stack.enter_context(patch.object(horn_scanner, "send_broadening_observation", return_value=True))
            send_wedge = stack.enter_context(patch.object(main, "send_signal", return_value=True))
            finished = stack.enter_context(patch.object(main, "send_message"))
            stack.enter_context(patch.object(main, "prepare_signal", return_value={"score": 90}))
            stack.enter_context(patch.object(main, "update_signal", return_value="NEW"))
            # This HORN test's abbreviated signal has no symbol/pattern, so
            # the unrelated delivery-identity sink must also be mocked.
            stack.enter_context(patch.object(main, "record_telegram_delivery"))
            stack.enter_context(patch.object(main, "record_scanner_diary_observation", return_value=SimpleNamespace(setup_instance_id=None)))
            robot = stack.enter_context(patch("notification.prepare_robot_handoff"))
            stack.enter_context(contextlib.redirect_stdout(out))
            main.run_scan_pass()
            progress = json.loads((Path(tmp) / "evidence" / horn_scanner.PROGRESS_FILE).read_text(encoding="utf-8"))
        robot.assert_not_called()
        return out.getvalue(), observe, deliver, send_wedge, finished, progress

    def test_horn_is_paused_by_default_and_explicit_zero_without_suppressing_wedge(self):
        wedge = {"pattern": "Falling Wedge", "final_score": 90, "signal": {"approved": True}}
        for setting in (None, "0", "invalid"):
            with self.subTest(setting=setting):
                _, observe, deliver, send_wedge, _, progress = self.run_pass(
                    wedge=wedge, horn_setting=setting,
                )
                observe.assert_not_called()
                deliver.assert_not_called()
                self.assertEqual(send_wedge.call_count, 2)
                self.assertEqual(progress["horn_found"], 0)
                self.assertEqual(progress["horn_sent"], 0)

    def test_progress_is_reported_during_the_pass(self):
        output, observe, deliver, _, finished, progress = self.run_pass()
        lines = [l for l in output.splitlines() if l.startswith("[SCAN PROGRESS]")]
        self.assertEqual(len(lines), 2)  # 2 symbols x one M5 discovery each
        self.assertTrue(lines[0].startswith("[SCAN PROGRESS] 1/2 AUSDT 5m horn_found=1 horn_sent=1"))
        self.assertTrue(lines[-1].startswith("[SCAN PROGRESS] 2/2 BUSDT 5m horn_found=2 horn_sent=2"))
        self.assertEqual((progress["symbols_done"], progress["symbols_total"], progress["horn_found"]), (2, 2, 2))
        self.assertEqual(observe.call_count, 2)
        self.assertEqual(deliver.call_count, 2)
        self.assertIn("Рупор (наблюдение): найдено 2, отправлено 2", finished.call_args_list[-1].args[0])

    def test_horn_and_wedge_are_both_delivered_without_suppression(self):
        wedge = {"pattern": "Falling Wedge", "final_score": 90, "signal": {"approved": True}}
        _, observe, deliver, send_wedge, _, _ = self.run_pass(wedge=wedge)
        self.assertEqual(deliver.call_count, 2)
        self.assertEqual(send_wedge.call_count, 2)
        self.assertIs(observe.call_args.kwargs["wedge_result"], wedge)

    def test_horn_failure_is_counted_and_does_not_block_wedge(self):
        wedge = {"pattern": "Falling Wedge", "final_score": 90, "signal": {"approved": True}}
        output, _, deliver, send_wedge, _, progress = self.run_pass(wedge=wedge, horn_failure=RuntimeError("render failed"))
        deliver.assert_not_called()
        self.assertEqual(send_wedge.call_count, 2)
        self.assertIn("HORN ERROR: render failed", output)
        self.assertEqual(progress["errors"], 2)


if __name__ == "__main__":
    unittest.main()
