"""Offline unit tests for config_store, reconnect_wan error_kind, API lock, and CLI."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import config_store as cs  # noqa: E402
import opencode_watcher as ow  # noqa: E402
import zte_wan_control as zwc  # noqa: E402

SENTINEL = "S3cr3t-Router-Pass-9f2a"


def write_config(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        path.write_text(data, encoding="utf-8")
    else:
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


class ConfigTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cfg_path = self.tmp / "ZTEWanControl" / "config.json"
        self._patch = mock.patch.object(cs, "get_config_path", return_value=self.cfg_path)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        self._tmp.cleanup()


class TestConfigStore(ConfigTestCase):
    def test_legacy_config_keeps_values_and_adds_new_defaults(self):
        write_config(self.cfg_path, {
            "ip": "192.168.100.1",
            "user": "owner",
            "password": SENTINEL,
            "delay": 7.0,
            "port": 8123,
            "auto_start_api": True,
        })
        cfg = cs.load_config()
        self.assertEqual(cfg["ip"], "192.168.100.1")
        self.assertEqual(cfg["user"], "owner")
        self.assertEqual(cfg["password"], SENTINEL)
        self.assertEqual(cfg["delay"], 7.0)
        self.assertEqual(cfg["port"], 8123)
        self.assertTrue(cfg["auto_start_api"])
        self.assertTrue(cfg["opencode_watch_enabled"])
        self.assertEqual(cfg["opencode_db_path"], "")
        self.assertEqual(cfg["opencode_log_path"], "")
        self.assertEqual(cfg["opencode_poll_interval"], 2.0)
        self.assertEqual(cfg["opencode_cooldown"], 60.0)
        self.assertEqual(cfg["opencode_max_retries"], 1)
        self.assertEqual(cfg["opencode_retry_delay"], 5.0)
        self.assertTrue(cfg["interval_renew_enabled"])
        self.assertEqual(cfg["interval_renew_minutes"], 60.0)

    def test_corrupt_new_keys_never_clobber_credentials(self):
        write_config(self.cfg_path, {
            "ip": "192.168.100.1",
            "user": "owner",
            "password": SENTINEL,
            "opencode_watch_enabled": "maybe",
            "opencode_db_path": [1, 2],
            "opencode_log_path": {"x": 1},
            "opencode_poll_interval": False,
            "opencode_cooldown": "abc",
            "opencode_max_retries": {"bad": 1},
            "opencode_retry_delay": "nan",
            "interval_renew_enabled": "maybe",
            "interval_renew_minutes": "abc",
        })
        cfg = cs.load_config()
        self.assertEqual(cfg["ip"], "192.168.100.1")
        self.assertEqual(cfg["user"], "owner")
        self.assertEqual(cfg["password"], SENTINEL)
        self.assertTrue(cfg["opencode_watch_enabled"])
        self.assertEqual(cfg["opencode_db_path"], "")
        self.assertEqual(cfg["opencode_log_path"], "")
        self.assertEqual(cfg["opencode_poll_interval"], 2.0)
        self.assertEqual(cfg["opencode_cooldown"], 60.0)
        self.assertEqual(cfg["opencode_max_retries"], 1)
        self.assertEqual(cfg["opencode_retry_delay"], 5.0)
        self.assertTrue(cfg["interval_renew_enabled"])
        self.assertEqual(cfg["interval_renew_minutes"], 60.0)

    def test_clamping_limits(self):
        write_config(self.cfg_path, {
            "ip": "192.168.100.1",
            "user": "owner",
            "password": SENTINEL,
            "delay": -2,
            "port": 70000,
            "opencode_poll_interval": 0.1,
            "opencode_cooldown": -5,
            "opencode_max_retries": -3,
            "opencode_retry_delay": -1,
            "interval_renew_minutes": 0.1,
        })
        cfg = cs.load_config()
        self.assertEqual(cfg["delay"], 0.0)
        self.assertEqual(cfg["port"], 8000)
        self.assertEqual(cfg["opencode_poll_interval"], 0.5)
        self.assertEqual(cfg["opencode_cooldown"], 0.0)
        self.assertEqual(cfg["opencode_max_retries"], 0)
        self.assertEqual(cfg["opencode_retry_delay"], 0.0)
        self.assertEqual(cfg["interval_renew_minutes"], 1.0)
        self.assertEqual(cfg["ip"], "192.168.100.1")
        self.assertEqual(cfg["password"], SENTINEL)

    def test_bool_parsing(self):
        for raw, expected in (("false", False), ("0", False), ("off", False), (0, False),
                              ("true", True), ("1", True), ("yes", True), (1, True)):
            with self.subTest(raw=raw):
                write_config(self.cfg_path, {"opencode_watch_enabled": raw})
                self.assertIs(cs.load_config()["opencode_watch_enabled"], expected)

    def test_corrupt_json_or_non_dict_returns_defaults(self):
        write_config(self.cfg_path, "{not json")
        cfg = cs.load_config()
        self.assertEqual(cfg["ip"], "192.168.1.1")
        self.assertEqual(cfg["opencode_cooldown"], 60.0)
        write_config(self.cfg_path, ["a", "b"])
        self.assertEqual(cs.load_config()["user"], "admin")

    def test_save_config_roundtrip_and_password_preserved(self):
        cfg = dict(cs.DEFAULT_CONFIG)
        cfg.update({
            "ip": "192.168.100.1",
            "user": "owner",
            "password": SENTINEL,
            "delay": 3.5,
            "port": 8123,
            "auto_start_api": True,
            "opencode_db_path": "D:/oc/opencode.db",
            "opencode_poll_interval": 1.5,
            "opencode_cooldown": 45.0,
            "opencode_max_retries": 2,
            "opencode_retry_delay": 4.0,
        })
        cs.save_config(cfg)
        raw = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(raw["password"], SENTINEL)
        self.assertEqual(raw["opencode_db_path"], "D:/oc/opencode.db")
        loaded = cs.load_config()
        for key, value in cfg.items():
            self.assertEqual(loaded[key], value, key)

    def test_log_error_redacts_password(self):
        try:
            raise RuntimeError(f"router said password={SENTINEL} bad")
        except RuntimeError:
            cs.log_error("Test failure context", secrets=[SENTINEL])
        log_path = self.cfg_path.parent / "error.log"
        text = log_path.read_text(encoding="utf-8")
        self.assertNotIn(SENTINEL, text)
        self.assertIn("***", text)
        self.assertIn("Test failure context", text)
        self.assertIn("RuntimeError", text)

    def test_watcher_config_from_config(self):
        cfg = dict(cs.DEFAULT_CONFIG)
        cfg.update({
            "opencode_db_path": "",
            "opencode_log_path": "",
            "opencode_poll_interval": 0.1,
            "opencode_cooldown": 30,
            "opencode_max_retries": 3,
            "opencode_retry_delay": 2.5,
            "interval_renew_enabled": True,
            "interval_renew_minutes": 45.0,
        })
        wcfg = cs.watcher_config_from_config(cfg)
        self.assertEqual(wcfg.db_path, ow.default_opencode_db_path())
        self.assertEqual(wcfg.log_path, ow.default_opencode_log_path())
        self.assertTrue(wcfg.enabled)
        self.assertEqual(wcfg.poll_interval, 0.5)
        self.assertEqual(wcfg.cooldown_seconds, 30.0)
        self.assertEqual(wcfg.max_retries, 3)
        self.assertEqual(wcfg.retry_delay_seconds, 2.5)
        self.assertTrue(wcfg.interval_renew_enabled)
        self.assertEqual(wcfg.interval_renew_minutes, 45.0)

        cfg["opencode_db_path"] = str(self.tmp / "custom.db")
        cfg["opencode_log_path"] = str(self.tmp / "custom.log")
        wcfg2 = cs.watcher_config_from_config(cfg)
        self.assertEqual(wcfg2.db_path, self.tmp / "custom.db")
        self.assertEqual(wcfg2.log_path, self.tmp / "custom.log")

    @unittest.skipUnless(sys.platform == "win32", "Windows APPDATA path")
    def test_get_config_path_uses_appdata_on_windows(self):
        old = os.environ.get("APPDATA")
        self._patch.stop()
        try:
            os.environ["APPDATA"] = str(self.tmp)
            self.assertEqual(cs.get_config_path(), self.tmp / "ZTEWanControl" / "config.json")
        finally:
            if old is not None:
                os.environ["APPDATA"] = old
            self._patch.start()


# ---------------------------------------------------------------------------
# reconnect_wan error_kind / toggle_wan classification
# ---------------------------------------------------------------------------

class FakeResp:
    def __init__(self, status_code=200, text=""):
        self.status_code = status_code
        self.text = text

    def json(self):
        return {}


class FakeSession:
    def __init__(self, post_resp=None, view_text=""):
        self.post_resp = post_resp
        self.view_text = view_text

    def get(self, url, **kwargs):
        return FakeResp(200, self.view_text)

    def post(self, url, data=None, headers=None, timeout=None):
        return self.post_resp


SUCC_XML = "<response><IF_ERRORSTR>SUCC</IF_ERRORSTR><IF_ERRORPARAM>SUCC</IF_ERRORPARAM></response>"
TIMEOUT_XML = "<response><IF_ERRORSTR>SessionTimeout</IF_ERRORSTR><IF_ERRORPARAM>X</IF_ERRORPARAM></response>"
ERROR_XML = "<response><IF_ERRORSTR>ERROR</IF_ERRORSTR><IF_ERRORPARAM>BAD</IF_ERRORPARAM></response>"


class TestToggleClassification(unittest.TestCase):
    def _run(self, login_side_effect):
        with mock.patch.object(zwc, "login", side_effect=login_side_effect):
            return zwc._toggle_wan_result("192.168.100.1", "u", "p", enable=True, quiet=True)

    def test_success(self):
        ok, msg, kind = self._run(lambda ip, u, p: (FakeSession(FakeResp(200, SUCC_XML)), "tok"))
        self.assertTrue(ok)
        self.assertIsNone(msg)
        self.assertIsNone(kind)

    def test_session_timeout(self):
        ok, msg, kind = self._run(lambda ip, u, p: (FakeSession(FakeResp(200, TIMEOUT_XML)), "tok"))
        self.assertFalse(ok)
        self.assertEqual(kind, "session_timeout")
        self.assertEqual(msg, "SessionTimeout")

    def test_router_error(self):
        ok, msg, kind = self._run(lambda ip, u, p: (FakeSession(FakeResp(200, ERROR_XML)), "tok"))
        self.assertFalse(ok)
        self.assertEqual(kind, "router_error")

    def test_bad_http_status(self):
        ok, msg, kind = self._run(lambda ip, u, p: (FakeSession(FakeResp(500, "err")), "tok"))
        self.assertFalse(ok)
        self.assertEqual(kind, "router_error")

    def test_login_auth_error(self):
        def raise_auth(ip, u, p):
            raise zwc.ZTERouterError("Login failed: Invalid username or password.")
        ok, msg, kind = self._run(raise_auth)
        self.assertFalse(ok)
        self.assertEqual(kind, "auth")

    def test_login_unexpected_router_error(self):
        def raise_other(ip, u, p):
            raise zwc.ZTERouterError("Failed to parse login challenge XML.")
        ok, msg, kind = self._run(raise_other)
        self.assertFalse(ok)
        self.assertEqual(kind, "router_error")

    def test_network_error(self):
        def raise_net(ip, u, p):
            raise zwc.requests.ConnectionError("connection refused")
        ok, msg, kind = self._run(raise_net)
        self.assertFalse(ok)
        self.assertEqual(kind, "network")

    def test_toggle_wan_still_returns_bool(self):
        with mock.patch.object(zwc, "login", return_value=(FakeSession(FakeResp(200, SUCC_XML)), "tok")):
            self.assertTrue(zwc.toggle_wan("192.168.100.1", "u", "p", enable=True, quiet=True))


class TestReconnectWan(unittest.TestCase):
    def _run_reconnect(
        self,
        apply_results,
        ips=("1.1.1.1", "2.2.2.2"),
        connected=True,
        login_side_effect=None,
    ):
        calls = iter(apply_results)
        login_mock = mock.MagicMock(
            side_effect=login_side_effect
            if login_side_effect is not None
            else lambda *a: (FakeSession(), "tok")
        )
        with mock.patch.object(zwc, "_apply_wan_state", side_effect=lambda *a: next(calls)), \
                mock.patch.object(zwc, "login", login_mock), \
                mock.patch.object(zwc, "get_public_ip", side_effect=list(ips)), \
                mock.patch.object(zwc, "_check_internet_once", return_value=connected), \
                mock.patch.object(zwc.time, "sleep", return_value=None):
            res = zwc.reconnect_wan("192.168.100.1", "u", SENTINEL, 0.0, quiet=True)
        return res, login_mock

    def test_success_preserves_all_keys(self):
        res, login_mock = self._run_reconnect(
            [(True, None, None, "tok"), (True, None, None, "tok")]
        )
        for key in ("success", "old_ip", "new_ip", "ip_changed", "internet_connected", "error_kind"):
            self.assertIn(key, res)
        self.assertTrue(res["success"])
        self.assertEqual(res["old_ip"], "1.1.1.1")
        self.assertEqual(res["new_ip"], "2.2.2.2")
        self.assertTrue(res["ip_changed"])
        self.assertTrue(res["internet_connected"])
        self.assertIsNone(res["error_kind"])
        self.assertEqual(login_mock.call_count, 1)

    def test_disable_failure_reports_kind(self):
        res, _ = self._run_reconnect([(False, "SessionTimeout", "session_timeout", "tok")])
        self.assertFalse(res["success"])
        self.assertEqual(res["error"], "Failed to disable WAN")
        self.assertEqual(res["error_kind"], "session_timeout")

    def test_login_failure_reports_kind(self):
        def raise_auth(*a):
            raise zwc.ZTERouterError("Login failed: Invalid username or password.")
        res, _ = self._run_reconnect([], login_side_effect=raise_auth)
        self.assertFalse(res["success"])
        self.assertEqual(res["error"], "Failed to disable WAN")
        self.assertEqual(res["error_kind"], "auth")

    def test_enable_failure_reports_kind(self):
        res, _ = self._run_reconnect(
            [(True, None, None, "tok"), (False, "net", "network", "tok")]
        )
        self.assertFalse(res["success"])
        self.assertEqual(res["error"], "Failed to enable WAN")
        self.assertEqual(res["error_kind"], "network")

    def test_enable_session_timeout_relogins_and_retries(self):
        res, login_mock = self._run_reconnect(
            [
                (True, None, None, "tok"),
                (False, "SessionTimeout", "session_timeout", "tok"),
                (True, None, None, "tok"),
            ]
        )
        self.assertTrue(res["success"])
        self.assertEqual(login_mock.call_count, 2)

    def test_unchanged_ip(self):
        res, _ = self._run_reconnect(
            [(True, None, None, "tok"), (True, None, None, "tok")],
            ips=("1.1.1.1", "1.1.1.1"),
        )
        self.assertTrue(res["success"])
        self.assertFalse(res["ip_changed"])
        self.assertIsNone(res["error_kind"])

    def test_polls_until_connected_and_ip_available(self):
        with mock.patch.object(zwc, "CONNECT_POLL_ATTEMPTS", 4), \
                mock.patch.object(zwc, "_apply_wan_state", side_effect=[
                    (True, None, None, "tok"), (True, None, None, "tok")
                ]), \
                mock.patch.object(zwc, "login", return_value=(FakeSession(), "tok")), \
                mock.patch.object(zwc, "get_public_ip", side_effect=["1.1.1.1", None, None, "2.2.2.2"]), \
                mock.patch.object(zwc, "_check_internet_once", side_effect=[False, False, True]), \
                mock.patch.object(zwc.time, "sleep") as sleep_mock:
            res = zwc.reconnect_wan("192.168.100.1", "u", SENTINEL, 0.0, quiet=True)
        self.assertTrue(res["success"])
        self.assertTrue(res["internet_connected"])
        self.assertEqual(res["new_ip"], "2.2.2.2")
        self.assertEqual(res["ip_changed"], True)
        self.assertEqual(
            sleep_mock.call_args_list,
            [mock.call(0.0), mock.call(zwc.CONNECT_POLL_INTERVAL), mock.call(zwc.CONNECT_POLL_INTERVAL)],
        )

    def test_no_internet_after_polling(self):
        with mock.patch.object(zwc, "CONNECT_POLL_ATTEMPTS", 3), \
                mock.patch.object(zwc, "_apply_wan_state", side_effect=[
                    (True, None, None, "tok"), (True, None, None, "tok")
                ]), \
                mock.patch.object(zwc, "login", return_value=(FakeSession(), "tok")), \
                mock.patch.object(zwc, "get_public_ip", side_effect=["1.1.1.1", "1.1.1.1", "1.1.1.1", "1.1.1.1"]), \
                mock.patch.object(zwc, "_check_internet_once", return_value=False), \
                mock.patch.object(zwc.time, "sleep"):
            res = zwc.reconnect_wan("192.168.100.1", "u", SENTINEL, 0.0, quiet=True)
        self.assertTrue(res["success"])
        self.assertFalse(res["internet_connected"])


class FakeHttpResponse:
    def __init__(self, status_code=200, text="", json_data=None):
        self.status_code = status_code
        self.text = text
        self._json = json_data

    def json(self):
        return self._json


class TestPublicIp(unittest.TestCase):
    def test_prefers_ipify_ipv4(self):
        resp = FakeHttpResponse(200, json_data={"ip": "2.2.2.2"})
        with mock.patch.object(zwc.requests, "get", return_value=resp) as get:
            self.assertEqual(zwc.get_public_ip(quiet=True), "2.2.2.2")
        self.assertEqual(get.call_count, 1)

    def test_ignores_non_ipv4_responses_and_uses_ipv4_fallback(self):
        responses = [
            FakeHttpResponse(200, json_data={"ip": "2001:db8::1"}),
            FakeHttpResponse(200, text="2001:db8::2\n"),
            FakeHttpResponse(200, text="1.2.3.4\n"),
        ]
        with mock.patch.object(zwc.requests, "get", side_effect=responses):
            self.assertEqual(zwc.get_public_ip(quiet=True), "1.2.3.4")

    def test_returns_none_when_only_ipv6_or_errors(self):
        responses = [
            FakeHttpResponse(200, json_data={"ip": "2001:db8::1"}),
            FakeHttpResponse(200, text="not-an-ip"),
            zwc.requests.ConnectionError("down"),
        ]
        with mock.patch.object(zwc.requests, "get", side_effect=responses):
            self.assertIsNone(zwc.get_public_ip(quiet=True))


# ---------------------------------------------------------------------------
# API lock and JSON compatibility
# ---------------------------------------------------------------------------

class TestApiHandler(unittest.TestCase):
    def _start_server(self, op_lock=None):
        httpd = zwc.HTTPServer(("127.0.0.1", 0), zwc.ZTEAPIHandler)
        httpd.zte_ip = "192.168.100.1"
        httpd.zte_user = "u"
        httpd.zte_password = SENTINEL
        httpd.zte_delay = 1.0
        if op_lock is not None:
            httpd.op_lock = op_lock
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()

        def cleanup():
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)

        self.addCleanup(cleanup)
        return httpd, httpd.server_address[1]

    def _get(self, port, path, method="GET"):
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_status_and_reconnect_preserve_json_keys_without_lock(self):
        _, port = self._start_server()
        with mock.patch.object(zwc, "get_status", return_value="Enabled"):
            status, body = self._get(port, "/status")
        self.assertEqual(status, 200)
        self.assertTrue(body["success"])
        self.assertEqual(body["status"], "Enabled")

        full = {
            "success": True,
            "old_ip": "1.1.1.1",
            "new_ip": "2.2.2.2",
            "ip_changed": True,
            "internet_connected": True,
            "error_kind": None,
        }
        with mock.patch.object(zwc, "reconnect_wan", return_value=full):
            status, body = self._get(port, "/reconnect", method="POST")
        self.assertEqual(status, 200)
        for key in full:
            self.assertEqual(body[key], full[key])

        with mock.patch.object(zwc, "toggle_wan", return_value=True):
            status, body = self._get(port, "/enable", method="POST")
        self.assertTrue(body["success"])

        with mock.patch.object(zwc, "toggle_wan", return_value=False):
            status, body = self._get(port, "/disable", method="POST")
        self.assertFalse(body["success"])

    def test_reconnect_notifies_tray_callback(self):
        httpd, port = self._start_server()
        seen = []
        httpd.on_reconnect_result = seen.append
        full = {
            "success": True,
            "old_ip": "1.1.1.1",
            "new_ip": "2.2.2.2",
            "ip_changed": True,
            "internet_connected": True,
            "error_kind": None,
        }
        with mock.patch.object(zwc, "reconnect_wan", return_value=full):
            status, body = self._get(port, "/reconnect", method="POST")
        self.assertEqual(status, 200)
        self.assertEqual(body["new_ip"], "2.2.2.2")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["new_ip"], "2.2.2.2")

        def boom(_result):
            raise RuntimeError("callback failed")

        httpd.on_reconnect_result = boom
        with mock.patch.object(zwc, "reconnect_wan", return_value=full):
            status, body = self._get(port, "/reconnect", method="POST")
        self.assertEqual(status, 200)
        self.assertTrue(body["success"])

    def test_not_found_returns_404_json(self):
        _, port = self._start_server()
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get(port, "/nope")
        self.assertEqual(ctx.exception.code, 404)
        body = json.loads(ctx.exception.read().decode("utf-8"))
        self.assertFalse(body["success"])
        self.assertIn("error", body)

    def test_api_requests_serialize_on_op_lock(self):
        lock = threading.Lock()
        httpd, port = self._start_server(op_lock=lock)
        observed_held = []
        completed = threading.Event()

        def fake_status(ip, user, password, quiet=False):
            observed_held.append(lock.locked())
            return "Enabled"

        lock.acquire()
        try:
            with mock.patch.object(zwc, "get_status", side_effect=fake_status):
                def do_request():
                    try:
                        self._get(port, "/status")
                    finally:
                        completed.set()

                t = threading.Thread(target=do_request, daemon=True)
                t.start()
                # While the lock is held, the request must not be processed.
                self.assertFalse(completed.wait(0.25))
                lock.release()
                self.assertTrue(completed.wait(5.0))
                t.join(timeout=5)
            self.assertEqual(observed_held, [True])
        finally:
            if lock.locked():
                lock.release()

    def test_run_api_accepts_and_stores_op_lock(self):
        lock = threading.Lock()
        fake = mock.MagicMock()
        fake.serve_forever.side_effect = KeyboardInterrupt()
        with mock.patch.object(zwc, "HTTPServer", return_value=fake) as server_cls:
            zwc.run_api("192.168.100.1", "u", "p", 1.0, 8123, op_lock=lock)
        server_cls.assert_called_once()
        self.assertIs(fake.op_lock, lock)
        self.assertEqual(fake.zte_ip, "192.168.100.1")
        self.assertEqual(fake.zte_delay, 1.0)
        fake.server_close.assert_called()


# ---------------------------------------------------------------------------
# CLI option precedence and headless watch-opencode
# ---------------------------------------------------------------------------

def make_empty_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE session_message ("
        "id TEXT PRIMARY KEY, session_id TEXT, type TEXT, seq INTEGER, "
        "time_created INTEGER, time_updated INTEGER, data TEXT)"
    )
    conn.commit()
    conn.close()


class TestCliOptions(ConfigTestCase):
    def test_watch_opencode_uses_config_when_flags_omitted(self):
        cfg = dict(cs.DEFAULT_CONFIG)
        cfg.update({
            "ip": "192.168.100.1",
            "user": "owner",
            "password": SENTINEL,
            "delay": 3.0,
            "opencode_db_path": str(self.tmp / "oc.db"),
            "opencode_log_path": str(self.tmp / "oc.log"),
            "opencode_poll_interval": 4.5,
            "opencode_cooldown": 75.0,
            "opencode_max_retries": 3,
            "opencode_retry_delay": 8.0,
            "interval_renew_minutes": 90.0,
        })
        cs.save_config(cfg)
        args = zwc.parse_cli_args(["watch-opencode", "--once"])
        opts = zwc.resolve_watch_options(args)
        self.assertEqual(opts["ip"], "192.168.100.1")
        self.assertEqual(opts["user"], "owner")
        self.assertEqual(opts["password"], SENTINEL)
        self.assertEqual(opts["delay"], 3.0)
        self.assertEqual(opts["opencode_db_path"], str(self.tmp / "oc.db"))
        self.assertEqual(opts["opencode_log_path"], str(self.tmp / "oc.log"))
        self.assertEqual(opts["opencode_poll_interval"], 4.5)
        self.assertEqual(opts["opencode_cooldown"], 75.0)
        self.assertEqual(opts["opencode_max_retries"], 3)
        self.assertEqual(opts["opencode_retry_delay"], 8.0)
        self.assertEqual(opts["interval_renew_minutes"], 90.0)
        self.assertTrue(opts["interval_renew_enabled"])

    def test_explicit_flags_override_config(self):
        cfg = dict(cs.DEFAULT_CONFIG)
        cfg.update({
            "ip": "192.168.100.1",
            "opencode_cooldown": 75.0,
            "opencode_max_retries": 3,
            "opencode_poll_interval": 4.5,
            "opencode_retry_delay": 8.0,
        })
        cs.save_config(cfg)
        args = zwc.parse_cli_args([
            "watch-opencode", "--once",
            "--ip", "10.9.9.9",
            "--delay", "1.5",
            "--db-path", "D:/tmp/tc.db",
            "--log-path", "D:/tmp/tc.log",
            "--poll-interval", "1.5",
            "--cooldown", "12",
            "--max-retries", "0",
            "--retry-delay", "2",
            "--interval-minutes", "15",
        ])
        opts = zwc.resolve_watch_options(args)
        self.assertEqual(opts["ip"], "10.9.9.9")
        self.assertEqual(opts["delay"], 1.5)
        self.assertEqual(opts["opencode_db_path"], "D:/tmp/tc.db")
        self.assertEqual(opts["opencode_log_path"], "D:/tmp/tc.log")
        self.assertEqual(opts["opencode_poll_interval"], 1.5)
        self.assertEqual(opts["opencode_cooldown"], 12.0)
        self.assertEqual(opts["opencode_max_retries"], 0)
        self.assertEqual(opts["opencode_retry_delay"], 2.0)
        self.assertEqual(opts["interval_renew_minutes"], 15.0)
        self.assertTrue(opts["interval_renew_enabled"])

        args_no_interval = zwc.parse_cli_args(["watch-opencode", "--once", "--no-interval"])
        self.assertFalse(zwc.resolve_watch_options(args_no_interval)["interval_renew_enabled"])

    def test_legacy_defaults_preserved_for_non_watcher_actions(self):
        args = zwc.parse_cli_args(["status"])
        self.assertIsNone(args.ip)
        self.assertIsNone(args.user)
        self.assertIsNone(args.password)
        self.assertIsNone(args.delay)
        conn = zwc.legacy_connection_options(args)
        self.assertEqual(conn, {"ip": "192.168.1.1", "user": "admin", "password": "admin", "delay": 5.0})

        args2 = zwc.parse_cli_args(["reconnect", "--ip", "10.1.1.1", "--delay", "2"])
        conn2 = zwc.legacy_connection_options(args2)
        self.assertEqual(conn2, {"ip": "10.1.1.1", "user": "admin", "password": "admin", "delay": 2.0})


class TestWatchOpencodeRuntime(ConfigTestCase):
    def setUp(self):
        super().setUp()
        # Isolate from a real installed ZTEWanControl tray app holding the
        # production cross-process watcher mutex.
        self._mutex_name = (
            f"Local\\ZTEWanControlWatcherMutex-test-{os.getpid()}-cli-{uuid.uuid4().hex[:8]}"
        )
        self._mutex_name_patch = mock.patch.object(ow, "WATCHER_MUTEX_NAME", self._mutex_name)
        self._mutex_name_patch.start()
        self.addCleanup(self._mutex_name_patch.stop)
        self._mutex_lock_path = self.tmp / ".opencode_watcher.lock"
        self._mutex_lock_patch = mock.patch.object(
            ow, "_mutex_lockfile_path", return_value=self._mutex_lock_path
        )
        self._mutex_lock_patch.start()
        self.addCleanup(self._mutex_lock_patch.stop)
        self.addCleanup(ow.release_watcher_mutex)

    def test_watch_opencode_once_runs_without_gui_imports(self):
        db = self.tmp / "opencode.db"
        make_empty_db(db)
        log = self.tmp / "log" / "opencode.log"
        env = dict(os.environ)
        env["APPDATA"] = str(self.tmp)
        script = "\n".join([
            "import json, runpy, sys",
            "from pathlib import Path",
            "import opencode_watcher as ow",
            f"ow.WATCHER_MUTEX_NAME = {json.dumps(self._mutex_name)}",
            f"ow._mutex_lockfile_path = lambda: Path({json.dumps(str(self._mutex_lock_path))})",
            "sys.argv = ['zte_wan_control.py', 'watch-opencode', '--once',",
            f"  '--db-path', {json.dumps(str(db))}, '--log-path', {json.dumps(str(log))},",
            "  '--poll-interval', '0.5']",
            "code = 0",
            "try:",
            f"    runpy.run_path({json.dumps(str(REPO_ROOT / 'zte_wan_control.py'))}, run_name='__main__')",
            "except SystemExit as exc:",
            "    code = int(exc.code or 0)",
            "bad = [m for m in ('tkinter', 'PIL', 'pystray') if m in sys.modules]",
            "print('GUI_IMPORTED=' + ','.join(bad))",
            "print('EXIT_CODE=' + str(code))",
        ])
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("GUI_IMPORTED=", proc.stdout)
        self.assertIn("GUI_IMPORTED=\n", proc.stdout.replace("\r", ""))
        self.assertIn("EXIT_CODE=0", proc.stdout)
        self.assertIn("no_events", proc.stdout)

    def test_run_watch_opencode_redacts_password_in_stderr_and_releases_mutex(self):
        db = self.tmp / "opencode.db"
        make_empty_db(db)
        log = self.tmp / "log" / "opencode.log"
        args = zwc.parse_cli_args([
            "watch-opencode", "--once",
            "--db-path", str(db),
            "--log-path", str(log),
            "--password", SENTINEL,
        ])
        stderr = io.StringIO()
        stdout = io.StringIO()

        def boom(*args, **kwargs):
            raise RuntimeError(f"router failed with password={SENTINEL}")

        with mock.patch.object(ow.OpenCodeLimitWatcher, "poll_once", side_effect=boom):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                rc = zwc.run_watch_opencode(args)
        self.assertEqual(rc, 1)
        self.assertNotIn(SENTINEL, stderr.getvalue())
        self.assertIn("***", stderr.getvalue())
        self.assertNotIn(SENTINEL, stdout.getvalue())
        # Mutex must have been released in finally.
        self.assertTrue(ow.acquire_watcher_mutex())
        ow.release_watcher_mutex()

    def test_run_watch_opencode_denied_when_another_watcher_holds_mutex(self):
        db = self.tmp / "opencode.db"
        make_empty_db(db)
        log = self.tmp / "log" / "opencode.log"
        args = zwc.parse_cli_args([
            "watch-opencode", "--once",
            "--db-path", str(db),
            "--log-path", str(log),
            "--password", SENTINEL,
        ])
        self.assertTrue(ow.acquire_watcher_mutex())
        stderr = io.StringIO()
        try:
            with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
                rc = zwc.run_watch_opencode(args)
        finally:
            ow.release_watcher_mutex()
        self.assertEqual(rc, 1)
        self.assertIn("already running", stderr.getvalue())
        self.assertNotIn(SENTINEL, stderr.getvalue())

    def test_watch_opencode_once_reports_no_events_result(self):
        db = self.tmp / "opencode.db"
        make_empty_db(db)
        log = self.tmp / "log" / "opencode.log"
        args = zwc.parse_cli_args([
            "watch-opencode", "--once",
            "--db-path", str(db),
            "--log-path", str(log),
        ])
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
            rc = zwc.run_watch_opencode(args)
        self.assertEqual(rc, 0)
        self.assertIn("no_events", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
