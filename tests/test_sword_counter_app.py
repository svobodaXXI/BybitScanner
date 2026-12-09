"""SwordCounter S3: settings, rounding, persistence, status display, background refresh.

Offline: no network, no API keys. The GUI smoke test is skipped where Tk has no display.
"""

import json
import os
import re
import tempfile
import threading
import time
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

from tools.SwordCounter import app as app_module
from tools.SwordCounter import connection, setup_keys
from tools.SwordCounter.connection import ConnectionController
from tools.SwordCounter.setup_keys import CheckResult
from tools.SwordCounter import settings_store as store
from tools.SwordCounter import view_model as vm
from tools.SwordCounter.bybit_positions import AccountBalances
from tools.SwordCounter.settings_store import AppSettings, parse_total_swords
from tools.SwordCounter.swords import (
    STATUS_NO_CONNECTION, STATUS_OK, STATUS_UNAVAILABLE, SwordCount,
)

REPO = Path(__file__).resolve().parents[1]


def result(status=STATUS_OK, used=3, free=17, total=20, size="5", over=False, wallet_balance=None):
    numbers = status == STATUS_OK
    return SwordCount(status=status, total_swords=total, sword_size_usdt=Decimal(size) if numbers else None,
                      wallet_balance_usdt=None if wallet_balance is None else Decimal(wallet_balance),
                      positions_count=2 if numbers else None,
                      occupied_margin_usdt=Decimal("12") if numbers else None,
                      used_swords=used if numbers else None, free_swords=free if numbers else None,
                      over_limit=over if numbers else None,
                      reason="" if numbers else "BybitTransportError: Bybit request failed: Timeout")


class SettingsParsingTests(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(AppSettings().total_swords, 20)
        self.assertFalse(hasattr(AppSettings(), "ro_usdt"))   # the RO cost is no longer a setting

    def test_total_swords_is_a_positive_integer(self):
        for text, value in (("20", 20), (" 7 ", 7), ("1", 1)):
            self.assertEqual(parse_total_swords(text), value)
        for text in ("0", "-1", "20.5", "2e1", "abc", "", " ", "1_000"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_total_swords(text)

    def test_app_settings_validate_types(self):
        for kwargs in ({"total_swords": 0}, {"total_swords": True}, {"total_swords": 2.0},
                       {"total_swords": "20"}, {"total_swords": None}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                AppSettings(**kwargs)



class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "SwordCounter" / "settings.json"

    def test_roundtrip_and_only_the_swords_setting_is_written(self):
        store.save_settings(AppSettings(total_swords=15), self.path)
        loaded, warning = store.load_settings(self.path)
        self.assertEqual((loaded, warning), (AppSettings(total_swords=15), None))
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(set(data), {"version", "total_swords"})
        self.assertNotRegex(self.path.read_text(encoding="utf-8").lower(), r"key|secret|token")

    def test_an_old_file_with_a_manual_ro_cost_keeps_the_swords_and_ignores_the_ro(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"version": 1, "total_swords": 12, "ro_usdt": 8}), encoding="utf-8")
        self.assertEqual(store.load_settings(self.path), (AppSettings(total_swords=12), None))

    def test_missing_file_gives_defaults_without_warning(self):
        self.assertEqual(store.load_settings(self.path), (AppSettings(), None))

    def test_corrupt_or_invalid_file_gives_defaults_with_a_warning_and_is_kept(self):
        self.path.parent.mkdir(parents=True)
        for content in ("{not json", json.dumps({"version": 1, "total_swords": 0, "ro_usdt": 5}),
                        json.dumps([1, 2]), json.dumps({"version": 1, "total_swords": "x", "ro_usdt": 5})):
            with self.subTest(content=content):
                self.path.write_text(content, encoding="utf-8")
                loaded, warning = store.load_settings(self.path)
                self.assertEqual(loaded, AppSettings())
                self.assertTrue(warning)
                self.assertEqual(self.path.read_text(encoding="utf-8"), content)

    def test_default_location_is_the_windows_user_profile_outside_git(self):
        with mock.patch.dict(os.environ, {"APPDATA": self.tmp.name}):
            path = store.default_settings_path()
        self.assertEqual(path, Path(self.tmp.name) / "SwordCounter" / "settings.json")
        with self.assertRaises(ValueError):
            store.save_settings(AppSettings(), REPO / "tools" / "SwordCounter" / "settings.json")
        self.assertFalse((REPO / "tools" / "SwordCounter" / "settings.json").exists())

    def test_settings_store_never_handles_api_keys(self):
        source = Path(store.__file__).read_text(encoding="utf-8")
        self.assertNotIn("SWORDCOUNTER_BYBIT_API", source)
        self.assertNotIn("Credentials", source)


class DisplayTests(unittest.TestCase):
    S = AppSettings()

    def test_header_shows_the_live_ro_cost_only_for_a_fresh_ok_result(self):
        self.assertEqual(vm.build_display(self.S, result(size="5"), age_s=1).header, "1 РО = 5 USDT")
        self.assertEqual(vm.build_display(self.S, result(size="6"), age_s=1).header, "1 РО = 6 USDT")
        for d in (vm.build_display(self.S, None, age_s=None),
                  vm.build_display(self.S, result(status=STATUS_NO_CONNECTION), age_s=1),
                  vm.build_display(self.S, result(status=STATUS_UNAVAILABLE), age_s=1),
                  vm.build_display(self.S, result(size="5"), age_s=vm.STALE_AFTER_S + 1)):
            self.assertEqual(d.header, "1 РО = — USDT")   # never an invented RO cost
        self.assertEqual(vm.header_text(), "1 РО = — USDT")

    def test_status_line_shows_full_deposit_from_wallet_balance(self):
        d = vm.build_display(self.S, result(wallet_balance="106.22345059"), age_s=1)
        self.assertIn("Общий депозит: 106.22 USDT", d.status_text)

    def test_five_status_lines_and_last_line_is_full_deposit(self):
        snapshot = AccountBalances(wallet_balance=Decimal("147.14"), equity=Decimal("89.33"),
                                   available_balance=Decimal("72.10"), initial_margin=Decimal("17.23"))
        r = result(used=52, free=0, size="7", over=True, wallet_balance="147.14")
        from dataclasses import replace
        r = replace(r, account_balances=snapshot)
        display = vm.build_display(self.S, r, age_s=1)
        self.assertEqual(display.status_text.splitlines(), [
            "Превышение лимита: 52 из 20",
            "Капитал (с учетом P&L): 89.33 USDT",
            "Доступно: 72.10 USDT",
            "Занятая маржа: 17.23 USDT",
            "Общий депозит: 147.14 USDT",
        ])
        self.assertLessEqual(len(display.status_text.splitlines()[1]), 36)
        self.assertEqual(display.header, "1 РО = 7 USDT")

    def test_ok_shows_green_free_and_red_used(self):
        d = vm.build_display(self.S, result(used=3, free=17), age_s=1)
        self.assertEqual((d.free_text, d.used_text, d.numbers_shown), ("17", "3", True))
        self.assertEqual((d.free_color, d.used_color), (vm.GREEN, vm.RED))

    def test_over_limit_shows_the_real_used_count(self):
        d = vm.build_display(self.S, result(used=25, free=0, over=True), age_s=1)
        self.assertEqual((d.free_text, d.used_text), ("0", "25"))
        self.assertIn("25", d.status_text)

    def test_unavailable_and_no_connection_replace_the_numbers(self):
        for status, text in ((STATUS_UNAVAILABLE, "Недоступно"), (STATUS_NO_CONNECTION, "Нет соединения")):
            with self.subTest(status=status):
                d = vm.build_display(self.S, result(status=status), age_s=1)
                self.assertEqual((d.free_text, d.used_text, d.numbers_shown), (text, text, False))
                self.assertNotIn(d.free_color, (vm.GREEN, vm.RED))

    def test_old_or_mismatched_results_are_not_shown_as_current(self):
        stale = vm.build_display(self.S, result(), age_s=vm.STALE_AFTER_S + 1)
        self.assertFalse(stale.numbers_shown)
        other_settings = vm.build_display(AppSettings(total_swords=10), result(total=20), age_s=1)
        self.assertFalse(other_settings.numbers_shown)
        loading = vm.build_display(self.S, None, age_s=None)
        self.assertFalse(loading.numbers_shown)
        failed = vm.build_display(self.S, vm.WORKER_FAILED, age_s=1)
        self.assertFalse(failed.numbers_shown)
        self.assertGreater(vm.STALE_AFTER_S, app_module.REFRESH_INTERVAL_S)


class RefresherTests(unittest.TestCase):
    def test_refreshes_immediately_off_the_gui_thread_then_every_interval(self):
        self.assertEqual(app_module.REFRESH_INTERVAL_S, 10)
        seen, done = [], threading.Event()

        def count():
            seen.append(threading.get_ident())
            if len(seen) >= 2:
                done.set()
            return result()

        posted = []
        refresher = app_module.Refresher(count, posted.append, interval_s=0.05)
        refresher.start()
        try:
            self.assertTrue(done.wait(2))
        finally:
            refresher.stop()
        self.assertNotIn(threading.get_ident(), seen)
        self.assertGreaterEqual(len(posted), 2)
        self.assertFalse(refresher.is_alive())

    def test_request_now_wakes_the_worker_before_the_interval(self):
        calls, second = [], threading.Event()

        def count():
            calls.append(time.monotonic())
            if len(calls) == 2:
                second.set()
            return result()

        refresher = app_module.Refresher(count, lambda _r: None, interval_s=60)
        refresher.start()
        try:
            time.sleep(0.1)
            refresher.request_now()
            self.assertTrue(second.wait(2))
        finally:
            refresher.stop()

    def test_an_unexpected_worker_failure_is_reported_not_hidden(self):
        posted, got = [], threading.Event()

        def boom():
            raise KeyError("bug")

        refresher = app_module.Refresher(boom, lambda r: (posted.append(r), got.set()), interval_s=60)
        refresher.start()
        try:
            self.assertTrue(got.wait(2))
        finally:
            refresher.stop()
        self.assertIs(posted[0], vm.WORKER_FAILED)

    def test_the_live_counter_uses_s1_and_s2_and_reports_missing_keys_as_no_connection(self):
        from tools.SwordCounter.bybit_positions import BybitCredentialsError

        # Never consult the real Credential Manager from a test.
        with mock.patch.object(app_module, "resolve_credentials",
                               side_effect=BybitCredentialsError("Ключ SwordCounter не настроен")):
            counted = app_module.make_live_counter(lambda: AppSettings())()
        self.assertEqual(counted.status, STATUS_NO_CONNECTION)
        self.assertIsNone(counted.used_swords)

    def test_no_trading_runtime_and_no_order_calls(self):
        for module in (app_module, vm, store):
            source = Path(module.__file__).read_text(encoding="utf-8")
            with self.subTest(module=module.__name__):
                self.assertNotRegex(source, r"(?m)^\s*(from|import)\s+(terminal|robot_|paper_|sqlite3|config)\b")
                for forbidden in ("/v5/order", ".post(", "place_order", "create_order"):
                    self.assertNotIn(forbidden, source)


class DeadlandsWarningTests(unittest.TestCase):
    def test_only_fresh_observed_excursions_trigger_the_warning(self):
        from tools.SwordCounter.deadlands_warning import DeadlandsWarning

        # Exercise the actual apply_result wiring, without Tk or the network.
        gui = app_module.SwordCounterApp.__new__(app_module.SwordCounterApp)
        gui.settings = AppSettings()
        gui._warning = DeadlandsWarning(mock.Mock())
        with mock.patch.object(gui._warning, "show") as show:
            gui.apply_result(result(used=20, free=0))
            gui.apply_result(result(used=21, free=0, over=True),
                             time.monotonic() - vm.STALE_AFTER_S - 1)
            gui.apply_result(result(total=12, used=22, free=0, over=True))
            self.assertEqual(show.call_count, 0)
            gui.apply_result(result(used=21, free=0, over=True))
            gui.apply_result(result(used=30, free=0, over=True))
            gui.apply_result(result(status=STATUS_NO_CONNECTION))
            gui.apply_result(result(used=25, free=0, over=True))
            self.assertEqual(show.call_count, 1)
            gui.apply_result(result(used=20, free=0))
            gui.apply_result(result(used=21, free=0, over=True))
            self.assertEqual(show.call_count, 2)

    def test_startup_over_limit_and_fixed_twenty_rule(self):
        from tools.SwordCounter.deadlands_warning import ThresholdLatch
        latch = ThresholdLatch()
        self.assertTrue(latch.observe(21))
        self.assertFalse(latch.observe(None))
        self.assertFalse(latch.observe(22))
        self.assertFalse(latch.observe(20))
        self.assertTrue(latch.observe(21))

    def test_warning_bundle_contains_valid_artwork_and_audio(self):
        import io
        import wave
        import zipfile
        from PIL import Image
        from tools.SwordCounter.deadlands_warning import ASSETS, GREED_ARTWORK
        with Image.open(GREED_ARTWORK) as image:
            self.assertEqual(image.format, "JPEG")
            self.assertEqual(image.size, (1672, 941))
            image.verify()
        with zipfile.ZipFile(ASSETS) as archive:
            self.assertIsNone(archive.testzip())
            with Image.open(io.BytesIO(archive.read("deadlands_warning.jpg"))) as image:
                self.assertEqual(image.format, "JPEG")
                self.assertEqual(image.size, (1448, 1086))
                image.verify()
            with wave.open(io.BytesIO(archive.read("deadlands_bell_raven.wav"))) as sound:
                self.assertAlmostEqual(sound.getnframes() / sound.getframerate(), 7.5, places=2)

    def test_primary_close_opens_secondary_once(self):
        import tkinter
        from tools.SwordCounter.deadlands_warning import DeadlandsWarning
        try:
            root = tkinter.Tk()
        except tkinter.TclError:
            self.skipTest("Tk display unavailable")
        root.withdraw()
        self.addCleanup(root.destroy)
        warning = DeadlandsWarning(root)
        with mock.patch("tools.SwordCounter.deadlands_warning.threading.Thread") as sound_thread:
            warning.observe(21)
            self.assertEqual(sound_thread.call_count, 1)
            primary = warning.window
            self.assertIsNotNone(primary)
            self.assertTrue(bool(primary.attributes("-topmost")))
            warning.observe(22)
            self.assertIs(warning.window, primary)
            warning._dismiss_primary(primary)
            secondary = warning.window
            self.assertIsNot(secondary, primary)
            self.assertFalse(primary.winfo_exists())
            self.assertEqual(secondary.title(), "Жадность порождает бедность")
            self.assertTrue(bool(secondary.attributes("-topmost")))
            self.assertEqual(sound_thread.call_count, 1)
            secondary.update_idletasks()
            self.assertEqual(secondary.winfo_width(), int(root.winfo_screenwidth() * 0.9))
            self.assertEqual(secondary.winfo_height(), int(root.winfo_screenheight() * 0.9))
            frame = secondary.winfo_children()[0]
            self.assertTrue(any(isinstance(child, tkinter.Label) and child.cget("image")
                                for child in frame.winfo_children()))
            self.assertTrue(any(isinstance(child, tkinter.Button) and child.cget("text") == "×"
                                for child in frame.winfo_children()))
            warning._dismiss_primary(primary)
            self.assertIs(warning.window, secondary)
            warning._remove_window()
            warning.observe(24)
            self.assertIsNone(warning.window)
            warning.observe(20)
            warning.observe(21)
            self.assertIsNotNone(warning.window)


class GuiSmokeTests(unittest.TestCase):
    def test_window_builds_shows_values_and_is_always_on_top(self):
        try:
            import tkinter
            root = tkinter.Tk()
        except Exception as error:  # no display (e.g. CI)
            self.skipTest(f"Tk unavailable: {type(error).__name__}")
        root.withdraw()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            gui = app_module.SwordCounterApp(root, settings_path=path,
                                             counter_factory=lambda get: (lambda: result(used=4, free=16)),
                                             interval_s=60, start_worker=False)
            try:
                self.assertEqual(root.title(), "Treasury Guardian")
                self.assertTrue(bool(root.attributes("-topmost")))
                self.assertTrue(app_module.ICON_PATH.is_file())
                self.assertEqual(app_module.ICON_PATH.read_bytes()[:4], bytes((0, 0, 1, 0)))   # a real .ico
                self.assertEqual(root.resizable(), (False, False))
                self.assertEqual(gui.header_label.cget("text"), "1 РО = — USDT")   # nothing read yet
                gui.apply_result(result(used=4, free=16))
                gui.render()
                self.assertEqual(gui.header_label.cget("text"), "1 РО = 5 USDT")
                self.assertEqual((gui.free_value.cget("text"), gui.used_value.cget("text")), ("16", "4"))
                self.assertEqual(gui.free_value.cget("fg").lower(), vm.GREEN.lower())
                gui.apply_result(result(status=STATUS_NO_CONNECTION))
                gui.render()
                self.assertEqual(gui.free_value.cget("text"), "Нет соединения")
                self.assertEqual(gui.header_label.cget("text"), "1 РО = — USDT")
                epoch_before_change = gui._result_epoch
                gui._results.put((epoch_before_change, result(used=4, free=16), time.monotonic()))
                gui.save_settings_from_text("12")
                self.assertEqual(store.load_settings(path)[0], AppSettings(total_swords=12))
                self.assertGreater(gui._result_epoch, epoch_before_change)
                self.assertEqual(gui.header_label.cget("text"), "1 РО = — USDT")
                # A slow count from the previous settings is still in the
                # queue. The newer settings may even be changed back to the
                # same number; only result provenance decides correctness.
                gui._tick()
                self.assertEqual(gui.header_label.cget("text"), "1 РО = — USDT")
                gui._results.put((gui._result_epoch,
                                  result(total=12, used=3, free=9), time.monotonic()))
                gui._tick()
                self.assertEqual(gui.header_label.cget("text"), "1 РО = 5 USDT")
                self.assertEqual(gui.free_value.cget("text"), "9")
                with self.assertRaises(ValueError):
                    gui.save_settings_from_text("0")
            finally:
                gui.close()

    def test_compact_financial_panel_has_colored_values_only_when_fresh(self):
        try:
            import tkinter
            root = tkinter.Tk()
        except Exception as error:
            self.skipTest(f"Tk unavailable: {type(error).__name__}")
        root.withdraw()
        with tempfile.TemporaryDirectory() as tmp:
            gui = app_module.SwordCounterApp(root, settings_path=Path(tmp) / "settings.json",
                                             counter_factory=lambda get: (lambda: result()),
                                             start_worker=False)
            try:
                from dataclasses import replace
                balances = AccountBalances(wallet_balance=Decimal("146.98"), equity=Decimal("89.36"),
                                           available_balance=Decimal("81.17"),
                                           initial_margin=Decimal("7.77"))
                gui.apply_result(replace(result(used=30, free=0, size="7", over=True),
                                         account_balances=balances))
                gui.render()
                panel = gui.status_label
                self.assertEqual(app_module.COUNT_FONT_PT, 23)
                self.assertEqual(app_module.STATUS_FONT_PT, 10)
                self.assertEqual(panel.get("1.0", "end-1c").splitlines(), [
                    "Превышение лимита: 30 из 20",
                    "Капитал (с учетом P&L): 89.36 USDT",
                    "Доступно: 81.17 USDT",
                    "Занятая маржа: 7.77 USDT",
                    "Общий депозит: 146.98 USDT",
                ])
                def tagged(tag):
                    start, end = panel.tag_ranges(tag)
                    return panel.get(start, end)
                self.assertEqual(tagged("limit_over"), "30")
                self.assertEqual(tagged("deposit_balance"), "146.98 USDT")
                self.assertEqual(panel.tag_cget("limit_over", "foreground").lower(), vm.RED.lower())
                self.assertEqual(panel.tag_cget("deposit_balance", "foreground").lower(), vm.GREEN.lower())
                self.assertEqual(int(panel.cget("height")), 5)
                gui.apply_result(result(status=STATUS_NO_CONNECTION))
                gui.render()
                self.assertFalse(panel.tag_ranges("limit_over"))
                self.assertFalse(panel.tag_ranges("deposit_balance"))
            finally:
                gui.close()

    def test_connection_section_visible_key_secret_toggle_and_save_only_after_check(self):
        try:
            import tkinter
            root = tkinter.Tk()
        except Exception as error:  # no display (e.g. CI)
            self.skipTest(f"Tk unavailable: {type(error).__name__}")
        root.withdraw()
        fake_store = FakeCredentialStore()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            store.save_settings(AppSettings(total_swords=12), path)
            gui = app_module.SwordCounterApp(root, settings_path=path, credential_store=fake_store,
                                             counter_factory=lambda get: (lambda: result()),
                                             interval_s=60, start_worker=False)
            try:
                gui.open_settings()
                w = gui._connection_widgets
                w["controller"]._verify = lambda c: CheckResult(True, "Bybit подтвердил: ключ Read-Only")
                self.assertEqual(w["key"].cget("show"), "")
                self.assertEqual(w["secret"].cget("show"), app_module.SECRET_MASK)
                w["show"].invoke()
                self.assertEqual(w["secret"].cget("show"), "")
                w["show"].invoke()
                self.assertEqual(w["secret"].cget("show"), app_module.SECRET_MASK)
                handler = app_module.bind_clipboard_keys(w["key"])
                with mock.patch.object(w["key"], "event_generate") as generate:   # Russian layout
                    self.assertEqual(handler(mock.Mock(keycode=86, keysym="Cyrillic_em")), "break")
                generate.assert_called_once_with("<<Paste>>")   # Ctrl+V by physical key, pasted once
                w["key"].insert(0, FAKE_KEY)
                w["secret"].insert(0, FAKE_SECRET)
                self.assertEqual(w["save"].cget("state"), "disabled")
                w["check"].invoke()
                deadline = time.monotonic() + 5
                while w["controller"].checking and time.monotonic() < deadline:
                    root.update()
                    time.sleep(0.02)
                root.update()
                self.assertEqual(w["save"].cget("state"), "normal")
                # The old account had a fresh result when the user saved
                # a different verified Read-Only key. No stale count can be
                # shown under the new credentials, even if an old slow
                # Bybit response reaches the queue after save.
                gui.apply_result(result(total=12, used=4, free=8))
                gui.render()
                self.assertEqual(gui.header_label.cget("text"), "1 РО = 5 USDT")
                previous_epoch = gui._result_epoch
                with mock.patch.object(gui.refresher, "request_now") as refresh:
                    w["save"].invoke()
                refresh.assert_called_once()
                self.assertGreater(gui._result_epoch, previous_epoch)
                self.assertEqual(gui.header_label.cget("text"), "1 РО = — USDT")
                gui._results.put((previous_epoch,
                                  result(total=12, used=4, free=8), time.monotonic()))
                gui._tick()
                self.assertEqual(gui.header_label.cget("text"), "1 РО = — USDT")
                gui._results.put((gui._result_epoch,
                                  result(total=12, used=6, free=6), time.monotonic()))
                gui._tick()
                self.assertEqual(gui.header_label.cget("text"), "1 РО = 5 USDT")
                self.assertEqual(gui.used_value.cget("text"), "6")
                self.assertEqual(fake_store.saves, [(FAKE_KEY, FAKE_SECRET)])
                self.assertNotIn(FAKE_SECRET, w["result"].cget("text"))
                self.assertEqual(store.load_settings(path)[0], AppSettings(total_swords=12))
                self.assertNotIn(FAKE_SECRET, path.read_text(encoding="utf-8"))
            finally:
                gui.close()


FAKE_KEY = "GUIKEY0123456789"
FAKE_SECRET = "GUISECRET0123456789abcdef"


class FakeCredentialStore:
    def __init__(self):
        self.saves = []

    def save(self, credentials):
        self.saves.append((credentials.api_key, credentials.api_secret))

    def load(self):
        return None

    def delete(self):
        return False


class ConnectionControllerTests(unittest.TestCase):
    def make(self, ok=True, verify=None):
        fake_store, seen, jobs = FakeCredentialStore(), [], []

        def default_verify(credentials):
            seen.append((credentials.api_key, credentials.api_secret))
            return CheckResult(ok, "проверено")
        controller = ConnectionController(fake_store, verify=verify or default_verify, run_async=jobs.append)
        return controller, fake_store, seen, jobs

    def test_save_only_the_exact_values_that_passed_the_check(self):
        controller, fake_store, seen, jobs = self.make()
        self.assertFalse(controller.save(FAKE_KEY, FAKE_SECRET).ok)          # never checked
        self.assertEqual(controller.start_check(f" {FAKE_KEY}\n", FAKE_SECRET), connection.CHECKING)
        self.assertIsNone(controller.poll())                               # still running
        jobs.pop()()
        self.assertTrue(controller.poll().ok)
        self.assertEqual(seen, [(FAKE_KEY, FAKE_SECRET)])
        self.assertFalse(controller.save(FAKE_KEY, FAKE_SECRET + "x").ok)   # other values
        self.assertTrue(controller.save(FAKE_KEY, FAKE_SECRET).ok)
        self.assertEqual(fake_store.saves, [(FAKE_KEY, FAKE_SECRET)])

    def test_any_edit_drops_the_confirmation_even_back_to_the_same_value(self):
        controller, fake_store, _seen, jobs = self.make()
        controller.start_check(FAKE_KEY, FAKE_SECRET)
        jobs.pop()()
        controller.poll()
        controller.fields_changed()
        self.assertFalse(controller.save(FAKE_KEY, FAKE_SECRET).ok)
        self.assertEqual(fake_store.saves, [])

    def test_older_check_cannot_complete_or_confirm_a_newer_check(self):
        controller, fake_store, _seen, jobs = self.make()
        self.assertEqual(controller.start_check(FAKE_KEY, FAKE_SECRET), connection.CHECKING)
        self.assertEqual(controller.start_check(FAKE_KEY, FAKE_SECRET + "new"), connection.CHECKING)
        # The first response comes back while the latest request still runs.
        jobs.pop(0)()
        self.assertIsNone(controller.poll())
        self.assertTrue(controller.checking)
        self.assertFalse(controller.confirmed)
        self.assertFalse(controller.save(FAKE_KEY, FAKE_SECRET).ok)
        jobs.pop(0)()
        self.assertTrue(controller.poll().ok)
        self.assertFalse(controller.checking)
        self.assertFalse(controller.save(FAKE_KEY, FAKE_SECRET).ok)
        self.assertTrue(controller.save(FAKE_KEY, FAKE_SECRET + "new").ok)
        self.assertEqual(fake_store.saves, [(FAKE_KEY, FAKE_SECRET + "new")])

    def test_late_superseded_response_does_not_unconfirm_latest_check(self):
        controller, fake_store, _seen, jobs = self.make()
        controller.start_check(FAKE_KEY, FAKE_SECRET)
        controller.start_check(FAKE_KEY, FAKE_SECRET + "new")
        jobs.pop()()  # Latest finishes first.
        self.assertTrue(controller.poll().ok)
        self.assertTrue(controller.confirmed)
        jobs.pop()()  # Older answer arrives later.
        self.assertIsNone(controller.poll())
        self.assertTrue(controller.confirmed)
        self.assertTrue(controller.save(FAKE_KEY, FAKE_SECRET + "new").ok)
        self.assertEqual(fake_store.saves, [(FAKE_KEY, FAKE_SECRET + "new")])

    def test_a_check_finished_after_an_edit_is_discarded(self):
        controller, fake_store, _seen, jobs = self.make()
        controller.start_check(FAKE_KEY, FAKE_SECRET)
        controller.fields_changed()
        jobs.pop()()
        self.assertFalse(controller.poll().ok)
        self.assertFalse(controller.confirmed)

    def test_refusal_empty_fields_and_crash_save_nothing_and_leak_nothing(self):
        controller, fake_store, seen, jobs = self.make(ok=False)
        self.assertEqual(controller.start_check("", FAKE_SECRET), "Введите API Key.")
        self.assertEqual(controller.start_check(FAKE_KEY, "  "), "Введите API Secret.")
        self.assertEqual((seen, jobs), ([], []))
        controller.start_check(FAKE_KEY, FAKE_SECRET)
        jobs.pop()()
        self.assertFalse(controller.poll().ok)
        self.assertFalse(controller.save(FAKE_KEY, FAKE_SECRET).ok)

        def crash(_credentials):
            raise RuntimeError(f"boom {FAKE_SECRET}")
        controller, fake_store, _seen, jobs = self.make(verify=crash)
        controller.start_check(FAKE_KEY, FAKE_SECRET)
        jobs.pop()()
        outcome = controller.poll()
        self.assertFalse(outcome.ok)
        self.assertNotIn(FAKE_SECRET, outcome.message)
        self.assertEqual(fake_store.saves, [])

    def test_credential_store_error_never_displays_secret(self):
        from tools.SwordCounter.bybit_positions import BybitPositionsError

        controller, fake_store, _seen, jobs = self.make()
        controller.start_check(FAKE_KEY, FAKE_SECRET)
        jobs.pop()()
        self.assertTrue(controller.poll().ok)

        def fail_save(_credentials):
            raise BybitPositionsError(f"Storage failed for {FAKE_SECRET}")
        fake_store.save = fail_save
        outcome = controller.save(FAKE_KEY, FAKE_SECRET)
        self.assertFalse(outcome.ok)
        self.assertIn("BybitPositionsError", outcome.message)
        self.assertNotIn(FAKE_SECRET, outcome.message)
        self.assertNotIn("Storage failed", outcome.message)

    def test_real_check_uses_only_the_two_read_only_endpoints(self):
        self.assertIs(ConnectionController(FakeCredentialStore())._verify, setup_keys.verify_key)
        source = Path(connection.__file__).read_text(encoding="utf-8")
        for forbidden in ("print(", "logging", "os.environ", "settings_store", "/v5/order", ".post("):
            self.assertNotIn(forbidden, source)


if __name__ == "__main__":
    unittest.main()
