"""Offline integration tests for TrayController watcher lifecycle, UI and Settings."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
import uuid
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import config_store as cs  # noqa: E402
import opencode_watcher as ow  # noqa: E402
import tray_app  # noqa: E402

SENTINEL = "S3cr3t-Router-Pass-9f2a"
NEW_PASS = "New-Router-Pass-77x"


# ---------------------------------------------------------------------------
# Fakes (no real Tk, pystray icon, or network)
# ---------------------------------------------------------------------------

class FakeIcon:
    def __init__(self):
        self.notifications: list[tuple[str | None, str]] = []
        self.icon = None
        self.title = ""
        self.menu_updates = 0
        self.stopped = False

    def notify(self, message, title=None):
        self.notifications.append((title, message))

    def update_menu(self):
        self.menu_updates += 1

    def stop(self):
        self.stopped = True


class FakeWatcher:
    def __init__(self, state: str = "watching", running: bool = True):
        self.state = state
        self.running = running
        self.stop_calls = 0

    def is_running(self):
        return self.running

    def snapshot(self):
        return {
            "state": self.state,
            "running": self.running,
            "last_event": None,
            "last_result": None,
            "last_renew_time": None,
            "events_handled": 0,
        }

    def stop(self):
        self.stop_calls += 1
        self.running = False
        self.state = "stopped"


class FakeVar:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class FakeBoolVar(FakeVar):
    def __init__(self, value=False):
        super().__init__(bool(value))

    def get(self):
        return bool(self.value)

    def set(self, value):
        self.value = bool(value)


class FakeWidget:
    def __init__(self, master=None, **kwargs):
        self.master = master
        self.kwargs = dict(kwargs)
        self.children: list[FakeWidget] = []
        self.grid_kwargs: dict = {}
        self.pack_kwargs: dict = {}
        self.state_specs: list = []
        self.after_calls: list = []
        self.protocol_handler = None
        self.destroyed = False
        self.geometry_spec = None
        if hasattr(master, "children"):
            master.children.append(self)

    def grid(self, **kw):
        self.grid_kwargs = kw

    def pack(self, **kw):
        self.pack_kwargs = kw

    def configure(self, **kw):
        self.kwargs.update(kw)

    def config(self, **kw):
        self.configure(**kw)

    def state(self, spec):
        self.state_specs.append(spec)

    def winfo_exists(self):
        return not self.destroyed

    def destroy(self):
        self.destroyed = True

    def protocol(self, name, handler):
        self.protocol_handler = (name, handler)

    def insert(self, index, text):
        self.inserted = getattr(self, "inserted", [])
        self.inserted.append((index, text))

    def delete(self, start, end):
        pass

    def see(self, index):
        pass

    def attributes(self, *a, **k):
        pass

    def resizable(self, *a, **k):
        pass

    def title(self, *a, **k):
        pass

    def withdraw(self):
        pass

    def deiconify(self):
        pass

    def lift(self):
        pass

    def focus_force(self):
        pass

    def update_idletasks(self):
        pass

    def winfo_width(self):
        return 320

    def winfo_height(self):
        return 480

    def winfo_screenwidth(self):
        return 1920

    def winfo_screenheight(self):
        return 1080

    def geometry(self, spec):
        self.geometry_spec = spec

    def after(self, delay, fn):
        self.after_calls.append((delay, fn))

    def mainloop(self):
        pass

    def quit(self):
        pass


FakeTk = types.SimpleNamespace(
    StringVar=FakeVar,
    BooleanVar=FakeBoolVar,
    Toplevel=FakeWidget,
    Tk=FakeWidget,
    Listbox=FakeWidget,
    Text=FakeWidget,
)
FakeTtk = types.SimpleNamespace(
    Frame=FakeWidget,
    Label=FakeWidget,
    Button=FakeWidget,
    Entry=FakeWidget,
    Checkbutton=FakeWidget,
)


def walk_widgets(widget):
    for child in getattr(widget, "children", []):
        yield child
        yield from walk_widgets(child)


def make_controller(config=None, watcher=None, with_root=False):
    c = tray_app.TrayController.__new__(tray_app.TrayController)
    base = dict(cs.DEFAULT_CONFIG)
    base["password"] = SENTINEL
    if config:
        base.update(config)
    c.config = base
    c.start_minimized = True
    c.public_ip = "1.1.1.1"
    c.wan_status = "Enabled"
    c.busy = False
    c._op_lock = threading.Lock()
    c._stop_event = threading.Event()
    c._api_server = None
    c._api_thread = None
    c._api_lock = threading.Lock()
    c._settings_win = None
    c._watcher = watcher
    c._watcher_lock = threading.Lock()
    c._watcher_mutex_held = False
    c._icons = {}
    c.icon = FakeIcon()
    if with_root:
        c.root = FakeWidget()
    return c


def make_empty_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE session_message ("
            "id TEXT PRIMARY KEY, session_id TEXT, type TEXT, seq INTEGER, "
            "time_created INTEGER, time_updated INTEGER, data TEXT)"
        )
        conn.commit()
    finally:
        conn.close()


def insert_limit_row(path: Path, msg_id: str = "msg-limit-1", session_id: str = "ses_limit"):
    now_ms = int(time.time() * 1000)
    data = {
        "error": {
            "type": "provider.free-limit",
            "status": 429,
            "message": "Free usage limit reached",
        }
    }
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "INSERT INTO session_message "
            "(id, session_id, type, seq, time_created, time_updated, data) "
            "VALUES (?, ?, 'assistant', 1, ?, ?, ?)",
            (msg_id, session_id, now_ms, now_ms, json.dumps(data)),
        )
        conn.commit()
    finally:
        conn.close()


def wait_until(predicate, timeout: float = 4.0, step: float = 0.02) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return bool(predicate())


class TrayTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cfg_path = self.tmp / "ZTEWanControl" / "config.json"
        self._cfg_patch = mock.patch.object(cs, "get_config_path", return_value=self.cfg_path)
        self._cfg_patch.start()
        self.addCleanup(self._cfg_patch.stop)
        self.addCleanup(self._tmp.cleanup)
        # Isolate from a real installed ZTEWanControl tray app holding the
        # production cross-process watcher mutex.
        self._mutex_name = (
            f"Local\\ZTEWanControlWatcherMutex-test-{time.time_ns()}-{uuid.uuid4().hex[:8]}"
        )
        self._mutex_name_patch = mock.patch.object(ow, "WATCHER_MUTEX_NAME", self._mutex_name)
        self._mutex_name_patch.start()
        self.addCleanup(self._mutex_name_patch.stop)
        self._mutex_lock_patch = mock.patch.object(
            ow, "_mutex_lockfile_path", return_value=self.tmp / ".opencode_watcher.lock"
        )
        self._mutex_lock_patch.start()
        self.addCleanup(self._mutex_lock_patch.stop)
        self.addCleanup(ow.release_watcher_mutex)

    def real_watcher_controller(self, db: Path, log: Path, **overrides):
        cfg = dict(cs.DEFAULT_CONFIG)
        cfg.update({
            "ip": "192.168.100.1",
            "user": "owner",
            "password": SENTINEL,
            "delay": 0.0,
            "opencode_watch_enabled": True,
            "opencode_db_path": str(db),
            "opencode_log_path": str(log),
            "opencode_poll_interval": 0.5,
            "opencode_cooldown": 60.0,
            "opencode_max_retries": 0,
            "opencode_retry_delay": 0.0,
        })
        cfg.update(overrides)
        return make_controller(config=cfg, with_root=True)

    def watcher_log_patch(self):
        return mock.patch.object(
            ow, "get_watcher_log_path", return_value=self.tmp / "opencode_watcher.log"
        )


# ---------------------------------------------------------------------------
# Tray menu & live watcher state
# ---------------------------------------------------------------------------

class TestWatcherStateAndMenu(TrayTestCase):
    def test_state_labels_follow_watcher_snapshot(self):
        controller = make_controller(watcher=FakeWatcher(state="watching", running=True))
        expected = {
            "watching": "İzliyor",
            "renewing": "Yenileniyor",
            "cooldown": "Beklemede",
            "fallback_log": "Log Yedek",
            "error": "Hata",
            "stopped": "Kapalı",
        }
        for state, label in expected.items():
            with self.subTest(state=state):
                controller._watcher.state = state
                self.assertEqual(controller._watcher_state_label(), label)
                self.assertEqual(
                    controller._watcher_button_text(),
                    "İzleyiciyi Kapat" if controller.is_watcher_running() else "İzleyiciyi Aç",
                )
        controller._watcher = None
        self.assertEqual(controller._watcher_state_label(), "Kapalı")
        self.assertFalse(controller.is_watcher_running())

    def test_menu_item_shows_live_state_and_checked_flag(self):
        controller = make_controller(watcher=FakeWatcher(state="watching", running=True))
        self.assertTrue(controller.is_watcher_running())
        menu = controller._build_menu()
        items = list(menu.items)
        matches = [it for it in items if str(it.text).startswith("OpenCode Limit İzleyici (")]
        self.assertEqual(len(matches), 1)
        item = matches[0]
        self.assertEqual(item.text, "OpenCode Limit İzleyici (İzliyor)")
        self.assertIs(item.checked, True)

        controller._watcher.state = "cooldown"
        self.assertEqual(item.text, "OpenCode Limit İzleyici (Beklemede)")
        controller._watcher.state = "renewing"
        self.assertEqual(item.text, "OpenCode Limit İzleyici (Yenileniyor)")
        controller._watcher.state = "fallback_log"
        self.assertEqual(item.text, "OpenCode Limit İzleyici (Log Yedek)")
        controller._watcher.state = "error"
        self.assertEqual(item.text, "OpenCode Limit İzleyici (Hata)")

        controller._watcher.running = False
        controller._watcher.state = "stopped"
        self.assertIs(item.checked, False)
        self.assertEqual(item.text, "OpenCode Limit İzleyici (Kapalı)")

        controller._watcher = None
        self.assertIs(item.checked, False)
        self.assertEqual(item.text, "OpenCode Limit İzleyici (Kapalı)")

    def test_menu_item_action_calls_toggle(self):
        controller = make_controller()
        actions = []
        controller.on_toggle_opencode_watcher = lambda icon=None, item=None: actions.append("toggle")
        menu = controller._build_menu()
        item = next(it for it in menu.items if str(it.text).startswith("OpenCode Limit İzleyici ("))
        item(None)
        self.assertEqual(actions, ["toggle"])


# ---------------------------------------------------------------------------
# Control panel live status and toggle button
# ---------------------------------------------------------------------------

class TestControlPanel(TrayTestCase):
    def _build_panel(self, controller):
        with mock.patch.object(tray_app, "tk", FakeTk), mock.patch.object(tray_app, "ttk", FakeTtk):
            controller._build_control_panel()
        return list(walk_widgets(controller.root))

    def test_control_panel_has_watcher_status_and_toggle_button(self):
        controller = make_controller(watcher=FakeWatcher(state="watching", running=True), with_root=True)
        widgets = self._build_panel(controller)
        status_label = next(w for w in widgets if w.kwargs.get("textvariable") is controller._watcher_var)
        self.assertEqual(status_label.kwargs.get("text") is None, True)
        self.assertEqual(controller._watcher_var.get(), "OpenCode İzleyici: İzliyor")
        self.assertIn(controller._watcher_btn, widgets)
        self.assertEqual(controller._watcher_btn.kwargs.get("text"), "İzleyiciyi Kapat")
        self.assertEqual(
            controller._watcher_btn.kwargs.get("command"), controller.on_toggle_opencode_watcher
        )

    def test_poll_ui_updates_watcher_status_and_button(self):
        controller = make_controller(watcher=FakeWatcher(state="watching", running=True), with_root=True)
        self._build_panel(controller)
        self.assertEqual(controller._watcher_var.get(), "OpenCode İzleyici: İzliyor")

        controller._watcher.state = "renewing"
        controller._poll_ui()
        self.assertEqual(controller._watcher_var.get(), "OpenCode İzleyici: Yenileniyor")
        self.assertEqual(controller._watcher_btn.kwargs.get("text"), "İzleyiciyi Kapat")

        controller._watcher.state = "cooldown"
        controller._poll_ui()
        self.assertEqual(controller._watcher_var.get(), "OpenCode İzleyici: Beklemede")

        controller._watcher = None
        controller._poll_ui()
        self.assertEqual(controller._watcher_var.get(), "OpenCode İzleyici: Kapalı")
        self.assertEqual(controller._watcher_btn.kwargs.get("text"), "İzleyiciyi Aç")

    def test_toggle_button_starts_and_stops_watcher(self):
        db = self.tmp / "opencode.db"
        log = self.tmp / "log" / "opencode.log"
        make_empty_db(db)
        controller = self.real_watcher_controller(db, log)
        self._build_panel(controller)
        with mock.patch.object(tray_app, "reconnect_wan") as reconnect, self.watcher_log_patch():
            try:
                controller._watcher_btn.kwargs["command"]()
                self.assertTrue(controller.is_watcher_running())
                self.assertTrue(controller._watcher_mutex_held)
                self.assertFalse(reconnect.called)
                controller._poll_ui()
                self.assertEqual(controller._watcher_btn.kwargs.get("text"), "İzleyiciyi Kapat")
                self.assertEqual(controller._watcher_var.get(), "OpenCode İzleyici: İzliyor")

                controller._watcher_btn.kwargs["command"]()
                self.assertFalse(controller.is_watcher_running())
                self.assertFalse(controller._watcher_mutex_held)
                controller._poll_ui()
                self.assertEqual(controller._watcher_btn.kwargs.get("text"), "İzleyiciyi Aç")
                self.assertEqual(controller._watcher_var.get(), "OpenCode İzleyici: Kapalı")
            finally:
                controller.stop_opencode_watcher()
        messages = [m for _t, m in controller.icon.notifications]
        self.assertIn("OpenCode limit izleyici başlatıldı.", messages)
        self.assertIn("OpenCode limit izleyici durduruldu.", messages)


# ---------------------------------------------------------------------------
# Remaining time, IP history and log window
# ---------------------------------------------------------------------------

class TestRemainingTimeHistoryAndLogs(TrayTestCase):
    def _build_panel(self, controller):
        with mock.patch.object(tray_app, "tk", FakeTk), mock.patch.object(tray_app, "ttk", FakeTtk):
            controller._build_control_panel()
        return list(walk_widgets(controller.root))

    def _snapshot(self, **overrides):
        snap = {
            "state": "watching",
            "running": True,
            "last_event": None,
            "last_result": None,
            "last_renew_time": None,
            "events_handled": 0,
            "interval_renew_enabled": True,
            "interval_renew_minutes": 30.0,
            "next_renew_in": 65.0,
            "next_renew_at": None,
        }
        snap.update(overrides)
        return snap

    def test_format_duration_tr(self):
        self.assertEqual(tray_app.format_duration_tr(0), "0 sn")
        self.assertEqual(tray_app.format_duration_tr(5), "5 sn")
        self.assertEqual(tray_app.format_duration_tr(65), "1 dk 05 sn")
        self.assertEqual(tray_app.format_duration_tr(3600), "1 sa 00 dk")
        self.assertEqual(tray_app.format_duration_tr(3661), "1 sa 01 dk")
        self.assertEqual(tray_app.format_duration_tr(-3), "0 sn")
        self.assertEqual(tray_app.format_duration_tr("x"), "0 sn")

    def test_panel_shows_remaining_time_and_updates(self):
        watcher = FakeWatcher(state="watching", running=True)
        controller = make_controller(watcher=watcher, with_root=True)
        controller._watcher.snapshot = lambda: self._snapshot(next_renew_in=65.0)
        self._build_panel(controller)
        self.assertEqual(
            controller._next_renew_var.get(),
            "Sonraki otomatik yenileme: 1 dk 05 sn",
        )
        controller._watcher.snapshot = lambda: self._snapshot(next_renew_in=5.0)
        controller._poll_ui()
        self.assertEqual(
            controller._next_renew_var.get(),
            "Sonraki otomatik yenileme: 5 sn",
        )
        controller._watcher.snapshot = lambda: self._snapshot(
            interval_renew_enabled=False, next_renew_in=None
        )
        controller._poll_ui()
        self.assertEqual(
            controller._next_renew_var.get(),
            "Sonraki otomatik yenileme: Kapalı",
        )
        controller._watcher.snapshot = lambda: self._snapshot(state="renewing")
        controller._poll_ui()
        self.assertEqual(
            controller._next_renew_var.get(),
            "Sonraki otomatik yenileme: Yenileme sürüyor...",
        )

        idle = make_controller(with_root=True)
        self._build_panel(idle)
        self.assertEqual(
            idle._next_renew_var.get(),
            "Sonraki otomatik yenileme: İzleyici kapalı",
        )

    def test_ip_history_store_dedupes_validates_and_caps(self):
        self.assertEqual(cs.load_ip_history(), [])
        cs.record_ip_history("1.1.1.1", source="startup", when=1000.0)
        cs.record_ip_history("not-an-ip", source="x", when=1001.0)
        cs.record_ip_history("2001:db8::1", source="x", when=1001.0)
        cs.record_ip_history("2.2.2.2", source="schedule", when=2000.0)
        history = cs.load_ip_history()
        self.assertEqual([e["ip"] for e in history], ["2.2.2.2", "1.1.1.1"])
        self.assertEqual(history[0]["first_seen"], history[0]["last_seen"])

        cs.record_ip_history("1.1.1.1", source="manual", when=3000.0)
        history = cs.load_ip_history()
        self.assertEqual([e["ip"] for e in history], ["1.1.1.1", "2.2.2.2"])
        self.assertEqual(history[0]["count"], 2)
        self.assertEqual(history[0]["last_source"], "manual")
        self.assertNotEqual(history[0]["first_seen"], history[0]["last_seen"])

        for i in range(1, 61):
            cs.record_ip_history(f"10.0.0.{i}", source="bulk", when=4000.0 + i)
        capped = cs.load_ip_history()
        self.assertEqual(len(capped), cs.IP_HISTORY_LIMIT)
        self.assertEqual(capped[0]["ip"], "10.0.0.60")

    def test_panel_lists_past_ips_and_watcher_event_records_new_ip(self):
        cs.record_ip_history("1.1.1.1", source="startup", when=1000.0)
        cs.record_ip_history("2.2.2.2", source="schedule", when=2000.0)
        controller = make_controller(with_root=True)
        self._build_panel(controller)
        inserted = [text for _idx, text in controller._history_list.inserted]
        self.assertTrue(inserted)
        self.assertIn("2.2.2.2", inserted[0])

        controller._refresh_ui = lambda state=None: None
        controller._on_watcher_event(
            {
                "status": "processed",
                "outcome": "renewed_changed",
                "attempts": 1,
                "old_ip": "2.2.2.2",
                "new_ip": "3.3.3.3",
                "ip_changed": True,
                "internet_connected": True,
                "error_kind": None,
                "error": "",
                "event": {"source": "schedule", "event_id": "schedule:1"},
            }
        )
        latest = cs.load_ip_history()
        self.assertEqual(latest[0]["ip"], "3.3.3.3")
        self.assertEqual(latest[0]["last_source"], "schedule")
        before = len(controller._history_list.inserted)
        controller._poll_ui()
        new_entries = [text for _idx, text in controller._history_list.inserted[before:]]
        self.assertTrue(new_entries)
        self.assertIn("3.3.3.3", new_entries[0])

    def test_log_window_shows_history_and_recent_logs(self):
        log_path = self.tmp / "opencode_watcher.log"
        log_path.write_text(
            "[2026-12-27 05:00:00] status=processed outcome=renewed_changed "
            "source=schedule old_ip=1.1.1.1 new_ip=2.2.2.2\n"
            f"[2026-12-27 05:01:00] error=bad password={SENTINEL}\n",
            encoding="utf-8",
        )
        cs.record_ip_history("2.2.2.2", source="schedule", when=1000.0)
        controller = make_controller(with_root=True)
        with mock.patch.object(tray_app, "tk", FakeTk), \
                mock.patch.object(tray_app, "ttk", FakeTtk), \
                mock.patch.object(ow, "get_watcher_log_path", return_value=log_path):
            controller._open_log_window()
        self.assertIsNotNone(controller._log_win)
        self.assertIsNotNone(controller._log_text)
        content = "\n".join(text for _idx, text in controller._log_text.inserted)
        self.assertIn("GEÇMİŞ IP ADRESLERİ", content)
        self.assertIn("2.2.2.2", content)
        self.assertIn("status=processed outcome=renewed_changed", content)
        self.assertNotIn(SENTINEL, content)
        self.assertIn("***", content)

    def test_api_reconnect_result_updates_panel_and_history(self):
        controller = make_controller(with_root=True)
        controller._refresh_ui = lambda state=None: None
        controller._on_api_reconnect_result(
            {
                "success": True,
                "old_ip": "1.1.1.1",
                "new_ip": "4.4.4.4",
                "ip_changed": True,
                "internet_connected": True,
                "error_kind": None,
            }
        )
        self.assertEqual(controller.public_ip, "4.4.4.4")
        self.assertEqual(controller.wan_status, "Enabled")
        history = cs.load_ip_history()
        self.assertEqual(history[0]["ip"], "4.4.4.4")
        self.assertEqual(history[0]["last_source"], "api")
        self.assertTrue(controller.root.after_calls)

    def test_clear_ip_history_removes_file_and_updates_list(self):
        cs.record_ip_history("1.1.1.1", source="startup", when=1000.0)
        controller = make_controller(with_root=True)
        self._build_panel(controller)
        self.assertTrue(cs.get_ip_history_path().exists())
        controller.on_clear_ip_history()
        self.assertFalse(cs.get_ip_history_path().exists())
        self.assertEqual(cs.load_ip_history(), [])
        self.assertIn("Henüz kayıt yok", controller._history_list.inserted[-1][1])


# ---------------------------------------------------------------------------
# Settings dialog validation, persistence and watcher restart
# ---------------------------------------------------------------------------

def settings_frame(win) -> FakeWidget:
    return win.children[0]


def settings_var(win, label_text: str):
    children = settings_frame(win).children
    for idx, child in enumerate(children[:-1]):
        if child.kwargs.get("text") == label_text and "textvariable" in children[idx + 1].kwargs:
            return children[idx + 1].kwargs["textvariable"]
    raise AssertionError(f"settings variable not found for label: {label_text}")


def settings_checkbox(win, label_text: str) -> FakeWidget:
    for child in walk_widgets(win):
        if child.kwargs.get("text") == label_text and "variable" in child.kwargs:
            return child
    raise AssertionError(f"checkbox not found: {label_text}")


def settings_button(win, button_text: str) -> FakeWidget:
    for child in walk_widgets(win):
        if child.kwargs.get("text") == button_text and "command" in child.kwargs:
            return child
    raise AssertionError(f"button not found: {button_text}")


class TestSettingsValidation(TrayTestCase):
    def test_parse_settings_fields_accepts_valid_and_comma_decimals(self):
        vals = tray_app.parse_settings_fields("3,5", "8123", "45,5", "2", "1,5", "2,5")
        self.assertEqual(vals["delay"], 3.5)
        self.assertEqual(vals["port"], 8123)
        self.assertEqual(vals["cooldown"], 45.5)
        self.assertEqual(vals["max_retries"], 2)
        self.assertEqual(vals["poll_interval"], 1.5)
        self.assertEqual(vals["retry_delay"], 2.5)

        vals2 = tray_app.parse_settings_fields("0", "1", "0", "0", "0.5", "0")
        self.assertEqual(vals2, {
            "delay": 0.0,
            "port": 1,
            "cooldown": 0.0,
            "max_retries": 0,
            "poll_interval": 0.5,
            "retry_delay": 0.0,
            "interval_minutes": 60.0,
        })

        vals3 = tray_app.parse_settings_fields("0", "1", "0", "0", "0.5", "0", "30,5")
        self.assertEqual(vals3["interval_minutes"], 30.5)

    def test_parse_settings_fields_rejects_invalid_values(self):
        valid = ["3", "8123", "60", "1", "1.5", "5"]
        cases = [
            (0, "-1", "Bekleme süresi"),
            (0, "abc", "Bekleme süresi"),
            (0, "nan", "Bekleme süresi"),
            (1, "0", "Port 1 ile 65535"),
            (1, "70000", "Port 1 ile 65535"),
            (1, "abc", "Port 1 ile 65535"),
            (2, "-5", "OpenCode bekleme süresi"),
            (2, "nan", "OpenCode bekleme süresi"),
            (3, "-1", "Maksimum deneme sayısı"),
            (3, "1.5", "Maksimum deneme sayısı"),
            (3, "abc", "Maksimum deneme sayısı"),
            (4, "0.4", "Yoklama aralığı"),
            (4, "abc", "Yoklama aralığı"),
            (5, "-1", "Yeniden deneme gecikmesi"),
            (5, "nan", "Yeniden deneme gecikmesi"),
        ]
        for idx, bad_value, expected in cases:
            with self.subTest(idx=idx, value=bad_value):
                args = list(valid)
                args[idx] = bad_value
                with self.assertRaises(ValueError) as ctx:
                    tray_app.parse_settings_fields(*args)
                self.assertIn(expected, str(ctx.exception))

        for bad in ("0", "-5", "0.9", "abc", "nan", "inf"):
            with self.subTest(interval=bad):
                with self.assertRaises(ValueError) as ctx:
                    tray_app.parse_settings_fields("3", "8123", "60", "1", "1.5", "5", bad)
                self.assertIn("IP yenileme aralığı", str(ctx.exception))


class TestSettingsDialog(TrayTestCase):
    def _seed_config(self, db: Path, log: Path, **overrides) -> dict:
        cfg = dict(cs.DEFAULT_CONFIG)
        cfg.update({
            "ip": "192.168.100.1",
            "user": "owner",
            "password": SENTINEL,
            "delay": 3.0,
            "port": 8123,
            "auto_start_api": False,
            "opencode_watch_enabled": True,
            "opencode_db_path": str(db),
            "opencode_log_path": str(log),
            "opencode_poll_interval": 0.5,
            "opencode_cooldown": 60.0,
            "opencode_max_retries": 1,
            "opencode_retry_delay": 5.0,
        })
        cfg.update(overrides)
        cs.save_config(cfg)
        return cs.load_config()

    def _open_settings(self, controller):
        with mock.patch.object(tray_app, "tk", FakeTk), mock.patch.object(tray_app, "ttk", FakeTtk):
            controller._open_settings_toplevel()
        win = controller._settings_win
        self.assertIsNotNone(win)
        return win

    def test_settings_dialog_exposes_watcher_fields_and_save_restarts_watcher(self):
        db = self.tmp / "opencode.db"
        log = self.tmp / "log" / "opencode.log"
        make_empty_db(db)
        controller = make_controller(config=self._seed_config(db, log), with_root=True)
        with mock.patch.object(tray_app, "tk", FakeTk), \
                mock.patch.object(tray_app, "ttk", FakeTtk), \
                mock.patch.object(tray_app, "is_startup_enabled", return_value=False), \
                mock.patch.object(tray_app, "set_startup_enabled", return_value=True) as set_startup, \
                mock.patch.object(tray_app.messagebox, "showerror") as showerror, \
                self.watcher_log_patch():
            try:
                controller._open_settings_toplevel()
                win = controller._settings_win
                self.assertIsNotNone(win)

                self.assertEqual(settings_var(win, "OpenCode DB Yolu (isteğe bağlı):").get(), str(db))
                self.assertEqual(settings_var(win, "OpenCode Log Yolu (isteğe bağlı):").get(), str(log))
                cooldown_var = settings_var(win, "OpenCode Cooldown (sn):")
                retries_var = settings_var(win, "OpenCode Maks. Deneme:")
                poll_var = settings_var(win, "OpenCode Yoklama Aralığı (sn):")
                retry_delay_var = settings_var(win, "OpenCode Yeniden Deneme Gecikmesi (sn):")
                interval_var = settings_var(win, "Otomatik IP Yenileme Aralığı (dk):")
                self.assertEqual(cooldown_var.get(), "60.0")
                self.assertEqual(retries_var.get(), "1")
                self.assertEqual(poll_var.get(), "0.5")
                self.assertEqual(retry_delay_var.get(), "5.0")
                self.assertEqual(interval_var.get(), "60.0")

                watch_checkbox = settings_checkbox(win, "OpenCode Limit İzleyiciyi Başlat")
                self.assertTrue(watch_checkbox.kwargs["variable"].get())
                interval_checkbox = settings_checkbox(win, "Saatlik Otomatik IP Yenilemeyi Etkinleştir")
                self.assertTrue(interval_checkbox.kwargs["variable"].get())

                cooldown_var.set("45,5")
                retries_var.set("2")
                poll_var.set("1,0")
                retry_delay_var.set("2,5")
                interval_var.set("30,5")
                settings_button(win, "Kaydet").kwargs["command"]()
                self.assertFalse(showerror.called)

                saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["opencode_cooldown"], 45.5)
                self.assertEqual(saved["opencode_max_retries"], 2)
                self.assertEqual(saved["opencode_poll_interval"], 1.0)
                self.assertEqual(saved["opencode_retry_delay"], 2.5)
                self.assertEqual(saved["interval_renew_minutes"], 30.5)
                self.assertTrue(saved["interval_renew_enabled"])
                self.assertEqual(saved["ip"], "192.168.100.1")
                self.assertEqual(saved["user"], "owner")
                self.assertEqual(saved["password"], SENTINEL)
                self.assertTrue(saved["opencode_watch_enabled"])

                self.assertEqual(controller.config["opencode_cooldown"], 45.5)
                self.assertEqual(controller.config["password"], SENTINEL)
                self.assertTrue(controller.is_watcher_running())
                self.assertIsNotNone(controller._watcher)
                self.assertEqual(controller._watcher.config.cooldown_seconds, 45.5)
                self.assertEqual(controller._watcher.config.max_retries, 2)
                self.assertEqual(controller._watcher.config.poll_interval, 1.0)
                self.assertEqual(controller._watcher.config.retry_delay_seconds, 2.5)
                self.assertTrue(controller._watcher_mutex_held)

                self.assertIsNone(controller._settings_win)
                self.assertTrue(win.destroyed)
                set_startup.assert_called_once_with(False)
                self.assertIn(("ZTE WAN Control", "Ayarlar kaydedildi."), controller.icon.notifications)
                for title, message in controller.icon.notifications:
                    self.assertNotIn(SENTINEL, str(title))
                    self.assertNotIn(SENTINEL, str(message))
            finally:
                controller.stop_opencode_watcher()
        self.assertFalse(controller._watcher_mutex_held)
        self.assertTrue(ow.acquire_watcher_mutex())
        ow.release_watcher_mutex()

    def test_settings_dialog_rejects_invalid_numeric_and_keeps_window_open(self):
        db = self.tmp / "opencode.db"
        log = self.tmp / "log" / "opencode.log"
        make_empty_db(db)
        controller = make_controller(config=self._seed_config(db, log), with_root=True)
        before = self.cfg_path.read_text(encoding="utf-8")
        with mock.patch.object(tray_app, "tk", FakeTk), \
                mock.patch.object(tray_app, "ttk", FakeTtk), \
                mock.patch.object(tray_app, "is_startup_enabled", return_value=False), \
                mock.patch.object(tray_app, "set_startup_enabled", return_value=True), \
                mock.patch.object(tray_app.messagebox, "showerror") as showerror:
            win = self._open_settings(controller)
            checks = [
                ("OpenCode Cooldown (sn):", "-5", "OpenCode bekleme süresi"),
                ("OpenCode Maks. Deneme:", "abc", "Maksimum deneme sayısı"),
                ("OpenCode Yoklama Aralığı (sn):", "0.1", "Yoklama aralığı"),
                ("OpenCode Yeniden Deneme Gecikmesi (sn):", "-1", "Yeniden deneme gecikmesi"),
                ("Bekleme Süresi (sn):", "-1", "Bekleme süresi"),
                ("Yerel API Portu:", "70000", "Port 1 ile 65535"),
            ]
            for label, bad_value, expected_msg in checks:
                with self.subTest(label=label):
                    var = settings_var(win, label)
                    original = var.get()
                    var.set(bad_value)
                    showerror.reset_mock()
                    settings_button(win, "Kaydet").kwargs["command"]()
                    self.assertTrue(showerror.called)
                    self.assertEqual(showerror.call_args[0][0], "Geçersiz Değer")
                    self.assertIn(expected_msg, showerror.call_args[0][1])
                    self.assertFalse(win.destroyed)
                    self.assertIs(controller._settings_win, win)
                    self.assertIsNone(controller._watcher)
                    self.assertEqual(self.cfg_path.read_text(encoding="utf-8"), before)
                    var.set(original)

    def test_settings_dialog_can_disable_watcher_on_save(self):
        db = self.tmp / "opencode.db"
        log = self.tmp / "log" / "opencode.log"
        make_empty_db(db)
        fake_watcher = FakeWatcher(state="watching", running=True)
        controller = make_controller(
            config=self._seed_config(db, log), watcher=fake_watcher, with_root=True
        )
        with mock.patch.object(tray_app, "tk", FakeTk), \
                mock.patch.object(tray_app, "ttk", FakeTtk), \
                mock.patch.object(tray_app, "is_startup_enabled", return_value=False), \
                mock.patch.object(tray_app, "set_startup_enabled", return_value=True), \
                mock.patch.object(tray_app.messagebox, "showerror") as showerror:
            win = self._open_settings(controller)
            settings_checkbox(win, "OpenCode Limit İzleyiciyi Başlat").kwargs["variable"].set(False)
            settings_button(win, "Kaydet").kwargs["command"]()
            self.assertFalse(showerror.called)
            self.assertTrue(win.destroyed)
            self.assertEqual(fake_watcher.stop_calls, 1)
            self.assertIsNone(controller._watcher)
            self.assertFalse(controller.is_watcher_running())
            saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
            self.assertFalse(saved["opencode_watch_enabled"])

    def test_apply_settings_persists_reloads_and_restarts_in_order(self):
        controller = make_controller(with_root=True)
        new_cfg = dict(cs.DEFAULT_CONFIG)
        new_cfg.update({
            "ip": "192.168.100.1",
            "user": "owner",
            "password": SENTINEL,
            "opencode_cooldown": 30.0,
            "opencode_max_retries": 3,
        })
        order = []
        controller.stop_opencode_watcher = lambda: order.append("stop")
        controller.start_opencode_watcher = lambda: order.append("start") or True
        controller.apply_settings(new_cfg)
        self.assertEqual(order, ["stop", "start"])
        saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["opencode_cooldown"], 30.0)
        self.assertEqual(saved["opencode_max_retries"], 3)
        self.assertEqual(controller.config["opencode_cooldown"], 30.0)
        self.assertEqual(controller.config["password"], SENTINEL)


# ---------------------------------------------------------------------------
# Outcome notifications and secret redaction
# ---------------------------------------------------------------------------

OUTCOME_TITLES = {
    "renewed_changed": "IP Değiştirildi",
    "renewed_unchanged": "IP Değişmedi",
    "renewed_ip_unverified": "IP Değişimi Doğrulanamadı",
    "renewed_no_internet": "İnternet Bağlantısı Yok",
    "failed": "IP Değiştirme Başarısız",
}


class TestNotificationsAndRedaction(TrayTestCase):
    def test_each_outcome_emits_distinct_notification_and_updates_ui(self):
        controller = make_controller()
        refresh_states = []
        controller._refresh_ui = lambda state=None: refresh_states.append(state)
        cases = [
            (
                "renewed_changed",
                {
                    "status": "processed", "outcome": "renewed_changed", "attempts": 1,
                    "old_ip": "1.1.1.1", "new_ip": "2.2.2.2", "ip_changed": True,
                    "internet_connected": True, "error_kind": None, "error": "",
                },
                "2.2.2.2", "Enabled", "ready",
            ),
            (
                "renewed_unchanged",
                {
                    "status": "processed", "outcome": "renewed_unchanged", "attempts": 2,
                    "old_ip": "2.2.2.2", "new_ip": "2.2.2.2", "ip_changed": False,
                    "internet_connected": True, "error_kind": None, "error": "",
                },
                "2.2.2.2", "Enabled", "ready",
            ),
            (
                "renewed_ip_unverified",
                {
                    "status": "processed", "outcome": "renewed_ip_unverified", "attempts": 2,
                    "old_ip": "1.1.1.1", "new_ip": None, "ip_changed": None,
                    "internet_connected": True, "error_kind": None, "error": "",
                },
                None, "Enabled", "ready",
            ),
            (
                "renewed_no_internet",
                {
                    "status": "processed", "outcome": "renewed_no_internet", "attempts": 2,
                    "old_ip": "1.1.1.1", "new_ip": "3.3.3.3", "ip_changed": True,
                    "internet_connected": False, "error_kind": None, "error": "",
                },
                "3.3.3.3", "Unknown", "error",
            ),
            (
                "failed",
                {
                    "status": "processed", "outcome": "failed", "attempts": 1,
                    "old_ip": "1.1.1.1", "new_ip": None, "ip_changed": None,
                    "internet_connected": None, "error_kind": "auth",
                    "error": f"Login failed password={SENTINEL}",
                },
                None, "Error", "error",
            ),
        ]
        for outcome, result, expected_ip, expected_wan, expected_refresh in cases:
            with self.subTest(outcome=outcome):
                before = len(controller.icon.notifications)
                controller._on_watcher_event(result)
                self.assertEqual(len(controller.icon.notifications), before + 1)
                title, message = controller.icon.notifications[-1]
                self.assertEqual(title, OUTCOME_TITLES[outcome])
                self.assertNotIn(SENTINEL, str(title))
                self.assertNotIn(SENTINEL, str(message))
                self.assertEqual(controller.wan_status, expected_wan)
                self.assertEqual(refresh_states[-1], expected_refresh)
                if expected_ip is not None:
                    self.assertEqual(controller.public_ip, expected_ip)
        # Failed message is redacted, not dropped.
        failed_msg = controller.icon.notifications[-1][1]
        self.assertIn("***", failed_msg)
        self.assertNotIn(SENTINEL, failed_msg)
        titles = [title for title, _m in controller.icon.notifications]
        self.assertEqual(len(set(titles)), len(OUTCOME_TITLES))

    def test_cooldown_and_busy_results_do_not_notify(self):
        controller = make_controller()
        controller._on_watcher_event({"status": "suppressed_cooldown", "outcome": None})
        controller._on_watcher_event({"status": "skipped_busy", "outcome": None})
        controller._on_watcher_event({"status": "suppressed_cooldown", "outcome": "renewed_changed"})
        controller._on_watcher_event({"status": "skipped_busy", "outcome": "failed"})
        controller._on_watcher_event({})
        controller._on_watcher_event(None)
        self.assertEqual(controller.icon.notifications, [])

    def test_notify_redacts_password_in_arbitrary_messages(self):
        controller = make_controller()
        controller._notify(f"Title {SENTINEL}", f"router said password={SENTINEL} and {SENTINEL}")
        self.assertEqual(len(controller.icon.notifications), 1)
        title, message = controller.icon.notifications[0]
        self.assertNotIn(SENTINEL, title)
        self.assertNotIn(SENTINEL, message)
        self.assertIn("***", title)
        self.assertIn("***", message)

    def test_run_exclusive_error_log_redacts_password(self):
        controller = make_controller()
        controller._refresh_ui = lambda state=None: None

        def failing_task():
            raise RuntimeError(f"router failure with password={SENTINEL}")

        controller._run_exclusive(failing_task)
        log_path = self.cfg_path.parent / "error.log"
        self.assertTrue(
            wait_until(lambda: log_path.exists() and "Background operation failed" in log_path.read_text(encoding="utf-8"), 3.0),
            "error.log entry not written",
        )
        text = log_path.read_text(encoding="utf-8")
        self.assertNotIn(SENTINEL, text)
        self.assertIn("***", text)
        self.assertIn("RuntimeError", text)
        self.assertTrue(wait_until(lambda: not controller._op_lock.locked(), 2.0))

    def test_watcher_outcome_message_names_scheduled_renewal(self):
        controller = make_controller()
        title, message = controller._watcher_outcome_message(
            "renewed_changed",
            {
                "old_ip": "1.1.1.1",
                "new_ip": "2.2.2.2",
                "attempts": 1,
                "event": {"source": "schedule", "event_id": "schedule:1"},
            },
        )
        self.assertEqual(title, "IP Değiştirildi")
        self.assertIn("Zamanlanmış yenileme", message)
        self.assertNotIn("OpenCode limiti", message)

    def test_watcher_outcome_message_redacts_password(self):
        controller = make_controller()
        for outcome in OUTCOME_TITLES:
            title, message = controller._watcher_outcome_message(
                outcome,
                {
                    "old_ip": SENTINEL,
                    "new_ip": SENTINEL,
                    "error": f"bad {SENTINEL}",
                    "error_kind": "auth",
                    "attempts": 1,
                },
                (SENTINEL,),
            )
            self.assertNotIn(SENTINEL, title)
            self.assertNotIn(SENTINEL, message)


# ---------------------------------------------------------------------------
# Watcher lifecycle: mutex, op_lock single-flight, graceful stop, restart
# ---------------------------------------------------------------------------

class TestWatcherLifecycle(TrayTestCase):
    def test_start_acquires_mutex_and_second_controller_cannot_start(self):
        db = self.tmp / "opencode.db"
        log = self.tmp / "log" / "opencode.log"
        make_empty_db(db)
        c1 = self.real_watcher_controller(db, log)
        c2 = self.real_watcher_controller(db, log)
        with mock.patch.object(tray_app, "reconnect_wan"), self.watcher_log_patch():
            try:
                self.assertTrue(c1.start_opencode_watcher())
                self.assertTrue(c1._watcher_mutex_held)
                self.assertTrue(c1.is_watcher_running())

                self.assertFalse(c2.start_opencode_watcher())
                self.assertIsNone(c2._watcher)
                self.assertFalse(c2._watcher_mutex_held)
                self.assertFalse(c2.is_watcher_running())
                messages = [m for _t, m in c2.icon.notifications]
                self.assertTrue(any("Başka bir OpenCode izleyicisi" in m for m in messages))
            finally:
                c1.stop_opencode_watcher()
            self.assertFalse(c1._watcher_mutex_held)
            self.assertFalse(c1.is_watcher_running())

            self.assertTrue(c2.start_opencode_watcher())
            try:
                self.assertTrue(c2._watcher_mutex_held)
                self.assertTrue(c2.is_watcher_running())
            finally:
                c2.stop_opencode_watcher()

    def test_stop_waits_for_inflight_renewal_and_releases_mutex(self):
        db = self.tmp / "opencode.db"
        log = self.tmp / "log" / "opencode.log"
        make_empty_db(db)
        controller = self.real_watcher_controller(db, log)
        started = threading.Event()
        release = threading.Event()
        restored = threading.Event()

        def fake_reconnect(ip, user, password, delay, quiet=False):
            started.set()
            release.wait(5)
            restored.set()
            return {
                "success": True, "old_ip": "1.1.1.1", "new_ip": "2.2.2.2",
                "ip_changed": True, "internet_connected": True, "error_kind": None,
            }

        with mock.patch.object(tray_app, "reconnect_wan", side_effect=fake_reconnect), \
                self.watcher_log_patch():
            try:
                self.assertTrue(controller.start_opencode_watcher())
                insert_limit_row(db)
                self.assertTrue(started.wait(5.0), "watcher never started renewal")
                self.assertTrue(controller._op_lock.locked())

                stopper = threading.Thread(target=controller.stop_opencode_watcher)
                stopper.start()
                stopper.join(0.3)
                self.assertTrue(stopper.is_alive(), "stop returned before in-flight renewal finished")
                self.assertFalse(restored.is_set())

                release.set()
                stopper.join(5.0)
                self.assertFalse(stopper.is_alive())
                self.assertTrue(restored.is_set())
                self.assertFalse(controller._op_lock.locked())
                self.assertFalse(controller._watcher_mutex_held)
                self.assertIsNone(controller._watcher)
                self.assertFalse(controller.is_watcher_running())

                titles = [t for t, _m in controller.icon.notifications]
                self.assertIn("IP Değiştirildi", titles)
                self.assertEqual(controller.public_ip, "2.2.2.2")

                self.assertTrue(ow.acquire_watcher_mutex())
                ow.release_watcher_mutex()
            finally:
                release.set()
                controller.stop_opencode_watcher()

    def test_restart_mid_renewal_waits_then_starts_with_new_settings(self):
        db = self.tmp / "opencode.db"
        log = self.tmp / "log" / "opencode.log"
        make_empty_db(db)
        controller = self.real_watcher_controller(db, log)
        started = threading.Event()
        release = threading.Event()
        restored = threading.Event()

        def fake_reconnect(ip, user, password, delay, quiet=False):
            started.set()
            release.wait(5)
            restored.set()
            return {
                "success": True, "old_ip": "1.1.1.1", "new_ip": "2.2.2.2",
                "ip_changed": True, "internet_connected": True, "error_kind": None,
            }

        with mock.patch.object(tray_app, "reconnect_wan", side_effect=fake_reconnect), \
                self.watcher_log_patch():
            try:
                self.assertTrue(controller.start_opencode_watcher())
                old_watcher = controller._watcher
                insert_limit_row(db)
                self.assertTrue(started.wait(5.0), "watcher never started renewal")

                new_cfg = dict(controller.config)
                new_cfg.update({
                    "password": NEW_PASS,
                    "opencode_cooldown": 30.0,
                    "opencode_max_retries": 2,
                    "opencode_retry_delay": 1.5,
                })
                controller.config = new_cfg

                results = []
                restarter = threading.Thread(
                    target=lambda: results.append(controller.restart_opencode_watcher())
                )
                restarter.start()
                restarter.join(0.3)
                self.assertTrue(restarter.is_alive(), "restart did not wait for in-flight renewal")
                self.assertFalse(restored.is_set())

                release.set()
                restarter.join(5.0)
                self.assertFalse(restarter.is_alive())
                self.assertTrue(restored.is_set())
                self.assertEqual(results, [True])
                self.assertIsNotNone(controller._watcher)
                self.assertIsNot(controller._watcher, old_watcher)
                self.assertTrue(controller.is_watcher_running())
                self.assertTrue(controller._watcher_mutex_held)
                self.assertEqual(controller._watcher.config.cooldown_seconds, 30.0)
                self.assertEqual(controller._watcher.config.max_retries, 2)
                self.assertEqual(controller._watcher.config.retry_delay_seconds, 1.5)
                self.assertEqual(controller._watcher.events_handled, 0)
                self.assertFalse(controller._op_lock.locked())
            finally:
                release.set()
                controller.stop_opencode_watcher()

    def test_watcher_skips_cycle_when_op_lock_held_by_manual_action(self):
        db = self.tmp / "opencode.db"
        log = self.tmp / "log" / "opencode.log"
        make_empty_db(db)
        controller = self.real_watcher_controller(db, log)
        calls = []

        def fake_reconnect(ip, user, password, delay, quiet=False):
            calls.append((ip, user, password, delay))
            return {
                "success": True, "old_ip": "1.1.1.1", "new_ip": "2.2.2.2",
                "ip_changed": True, "internet_connected": True, "error_kind": None,
            }

        with mock.patch.object(tray_app, "reconnect_wan", side_effect=fake_reconnect), \
                self.watcher_log_patch():
            try:
                self.assertTrue(controller.start_opencode_watcher())
                self.assertTrue(controller._op_lock.acquire(blocking=False))
                try:
                    insert_limit_row(db)
                    time.sleep(1.3)
                    self.assertEqual(calls, [])
                    self.assertEqual(controller._watcher.events_handled, 0)
                    watcher_log = (self.tmp / "opencode_watcher.log").read_text(encoding="utf-8")
                    self.assertIn("skipped_busy", watcher_log)
                    self.assertNotIn(SENTINEL, watcher_log)
                finally:
                    controller._op_lock.release()

                # The event polled while busy was consumed (skipped_busy); a new
                # limit error arriving after the manual action finished triggers.
                insert_limit_row(db, "msg-limit-2", "ses_limit_2")
                self.assertTrue(wait_until(lambda: len(calls) == 1, 4.0))
                self.assertEqual(calls[0], ("192.168.100.1", "owner", SENTINEL, 0.0))
                self.assertEqual(controller._watcher.events_handled, 1)
                self.assertEqual(controller.public_ip, "2.2.2.2")
            finally:
                controller.stop_opencode_watcher()

    def test_startup_tasks_start_watcher_only_when_enabled(self):
        controller = make_controller()
        started = []
        notifications = []
        controller.start_opencode_watcher = lambda: started.append(True) or True
        controller._notify = lambda title, message: notifications.append((title, message))
        controller._refresh_ui = lambda state=None: None
        fake_icon = FakeIcon()
        with mock.patch.object(tray_app, "get_public_ip", return_value="5.6.7.8"):
            controller.config["opencode_watch_enabled"] = True
            controller._startup_background_tasks(fake_icon)
            self.assertEqual(started, [True])
            self.assertTrue(fake_icon.visible)
            self.assertEqual(controller.public_ip, "5.6.7.8")

            controller.config["opencode_watch_enabled"] = False
            controller._startup_background_tasks(fake_icon)
            self.assertEqual(started, [True])

    def test_on_exit_stops_watcher_releases_mutex_and_stops_icon(self):
        db = self.tmp / "opencode.db"
        log = self.tmp / "log" / "opencode.log"
        make_empty_db(db)
        controller = self.real_watcher_controller(db, log)
        with mock.patch.object(tray_app, "reconnect_wan"), self.watcher_log_patch():
            self.assertTrue(controller.start_opencode_watcher())
            try:
                self.assertTrue(controller.is_watcher_running())
                self.assertTrue(controller._watcher_mutex_held)
                controller.on_exit()
                self.assertTrue(controller._stop_event.is_set())
                self.assertIsNone(controller._watcher)
                self.assertFalse(controller.is_watcher_running())
                self.assertFalse(controller._watcher_mutex_held)
                self.assertFalse(controller._op_lock.locked())
                self.assertTrue(controller.icon.stopped)
                self.assertEqual(len(controller.root.after_calls), 1)
                self.assertEqual(controller.root.after_calls[0][1], controller.root.quit)
                self.assertTrue(ow.acquire_watcher_mutex())
                ow.release_watcher_mutex()
            finally:
                controller.stop_opencode_watcher()


if __name__ == "__main__":
    unittest.main()
