"""Offline unit tests for opencode_watcher (stdlib unittest only)."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import opencode_watcher as ow  # noqa: E402
from opencode_watcher import (  # noqa: E402
    LimitEvent,
    OpenCodeDBReader,
    OpenCodeLimitWatcher,
    OpenCodeLogReader,
    WatcherConfig,
    acquire_watcher_mutex,
    default_opencode_db_path,
    default_opencode_log_path,
    get_watcher_log_path,
    is_limit_error,
    parse_log_limit_line,
    release_watcher_mutex,
    sanitize_log_text,
    sqlite_ro_uri,
)

SENTINEL = "S3cr3t-Router-Pass-9f2a"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def make_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS session_message ("
        "id TEXT PRIMARY KEY, session_id TEXT, type TEXT, seq INTEGER, "
        "time_created INTEGER, time_updated INTEGER, data TEXT)"
    )
    conn.commit()
    conn.close()


def insert_message(
    path: Path,
    *,
    session_id: str = "ses_1",
    msg_type: str = "assistant",
    data: dict | None = None,
    msg_id: str | None = None,
    rowid: int | None = None,
    time_created: int = 1700000000000,
) -> None:
    if data is None:
        data = {
            "error": {
                "type": "provider.free-limit",
                "status": 429,
                "message": "Free usage limit reached",
            }
        }
    conn = sqlite3.connect(str(path))
    try:
        msg_id = msg_id or f"msg_{uuid.uuid4().hex}"
        payload = json.dumps(data)
        if rowid is not None:
            conn.execute(
                "INSERT INTO session_message (rowid, id, session_id, type, seq, "
                "time_created, time_updated, data) VALUES (?,?,?,?,?,?,?,?)",
                (rowid, msg_id, session_id, msg_type, 1, time_created, time_created, payload),
            )
        else:
            conn.execute(
                "INSERT INTO session_message (id, session_id, type, seq, "
                "time_created, time_updated, data) VALUES (?,?,?,?,?,?,?)",
                (msg_id, session_id, msg_type, 1, time_created, time_created, payload),
            )
        conn.commit()
    finally:
        conn.close()


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class FakeReconnect:
    def __init__(self, results=None, default=None, on_call=None, delay: float = 0.0):
        self.calls = 0
        self.results = list(results) if results is not None else []
        self.default = default or {
            "success": True,
            "old_ip": "1.1.1.1",
            "new_ip": "2.2.2.2",
            "ip_changed": True,
            "internet_connected": True,
            "error_kind": None,
        }
        self.on_call = on_call
        self.delay = delay

    def __call__(self):
        self.calls += 1
        if self.on_call is not None:
            self.on_call(self.calls)
        if self.delay:
            time.sleep(self.delay)
        if self.results:
            return self.results.pop(0)
        return dict(self.default)


def make_watcher(
    tmpdir: Path,
    *,
    clock: FakeClock | None = None,
    reconnect: FakeReconnect | None = None,
    op_lock=None,
    on_event=None,
    sleep_fn=None,
    logger_fn=None,
    secrets=(SENTINEL,),
    **cfg_overrides,
):
    db_path = tmpdir / "opencode.db"
    log_path = tmpdir / "log" / "opencode.log"
    cfg_kwargs = dict(
        db_path=db_path,
        log_path=log_path,
        enabled=True,
        poll_interval=0.1,
        cooldown_seconds=60.0,
        max_retries=1,
        retry_delay_seconds=5.0,
    )
    cfg_kwargs.update(cfg_overrides)
    cfg = WatcherConfig(**cfg_kwargs)
    logs: list[str] = []
    if logger_fn is None:
        logger_fn = logs.append
    watcher = OpenCodeLimitWatcher(
        cfg,
        reconnect if reconnect is not None else FakeReconnect(),
        op_lock if op_lock is not None else threading.Lock(),
        on_event=on_event,
        clock=clock or FakeClock(),
        sleep_fn=sleep_fn if sleep_fn is not None else (lambda s: None),
        logger_fn=logger_fn,
        secrets=secrets,
    )
    return watcher, logs


# ---------------------------------------------------------------------------
# VP2: filters
# ---------------------------------------------------------------------------

class TestTriggerFilters(unittest.TestCase):
    def test_allowed_error_types_and_statuses(self):
        self.assertTrue(is_limit_error({"type": "provider.free-limit", "status": 429}))
        self.assertTrue(is_limit_error({"type": "provider.quota", "status": 402}))
        self.assertTrue(is_limit_error({"type": "provider.free-limit"}))
        self.assertTrue(is_limit_error({"type": "provider.quota"}))
        self.assertTrue(is_limit_error({"status": 429}))
        self.assertTrue(is_limit_error({"status": 402}))
        self.assertTrue(is_limit_error({"status": "429"}))
        self.assertTrue(is_limit_error({"status": " 402 "}))

    def test_excluded_types_and_codes(self):
        for err in (
            {"status": 401},
            {"status": 400},
            {"type": "provider.auth", "status": 401},
            {"type": "aborted", "status": 429},
            {"type": "provider.transport", "status": 429},
            {"type": "compaction.interrupted", "status": 429},
            {"type": "provider.no-route", "status": 429},
            {"type": "provider.invalid-output", "status": 429},
            {"type": "other", "status": 500},
        ):
            with self.subTest(err=err):
                self.assertFalse(is_limit_error(err))

    def test_malformed_values_never_raise(self):
        for err in (
            None,
            [],
            "provider.free-limit",
            42,
            {"type": ["provider.free-limit"], "status": {"code": 429}},
            {"status": True},
            {"type": "aborted", "status": "abc"},
        ):
            with self.subTest(err=err):
                self.assertFalse(is_limit_error(err))

    def test_malformed_status_ignored_for_allowed_type(self):
        self.assertTrue(is_limit_error({"type": "provider.free-limit", "status": True}))
        self.assertTrue(is_limit_error({"type": "provider.free-limit", "status": "abc"}))

    def test_log_line_requires_error_level_and_structure(self):
        ok_line = (
            'timestamp=2026-12-25T22:40:06.616Z level=ERROR run=5afb5baa '
            'message="Failed to drain Session" cause="AI.Error: Free usage limit reached. '
            'Free models work in OpenCode" sessionID=ses_abc123'
        )
        ev = parse_log_limit_line(ok_line)
        self.assertIsNotNone(ev)
        self.assertEqual(ev.source, "log")
        self.assertEqual(ev.error_type, "provider.free-limit")
        self.assertEqual(ev.status_code, 429)
        self.assertEqual(ev.session_id, "ses_abc123")
        self.assertIsNotNone(ev.timestamp_ms)

        warn_line = ok_line.replace("level=ERROR", "level=WARN")
        self.assertIsNone(parse_log_limit_line(warn_line))

        info_line = ok_line.replace("level=ERROR", "level=INFO")
        self.assertIsNone(parse_log_limit_line(info_line))

        self.assertIsNone(
            parse_log_limit_line('timestamp=2026-12-25T22:40:06.616Z level=ERROR message="slow" durationMs=402')
        )
        self.assertIsNone(
            parse_log_limit_line('timestamp=2026-12-25T22:40:06.616Z level=ERROR message="span" http.span=429')
        )
        self.assertIsNone(
            parse_log_limit_line('timestamp=2026-12-25T22:40:06.616Z level=ERROR message="Unauthorized" status=401')
        )

    def test_log_line_quota_and_structured_status(self):
        ev = parse_log_limit_line(
            'timestamp=2026-12-25T22:40:06.616Z level=ERROR message="AI.Error.QuotaExceeded"'
        )
        self.assertIsNotNone(ev)
        self.assertEqual(ev.error_type, "provider.quota")
        self.assertEqual(ev.status_code, 402)

        ev2 = parse_log_limit_line(
            'timestamp=2026-12-25T22:40:06.616Z level=ERROR message="request failed" status=429'
        )
        self.assertIsNotNone(ev2)
        self.assertEqual(ev2.status_code, 429)

        ev3 = parse_log_limit_line(
            'timestamp=2026-12-25T22:40:06.616Z level=ERROR message="x" error={"status":402}'
        )
        self.assertIsNotNone(ev3)
        self.assertEqual(ev3.status_code, 402)

    def test_sanitize_log_text(self):
        text = f"password={SENTINEL} login failed for {SENTINEL}"
        cleaned = sanitize_log_text(text, [SENTINEL])
        self.assertNotIn(SENTINEL, cleaned)
        self.assertIn("***", cleaned)
        self.assertNotIn(SENTINEL, sanitize_log_text(f'{{"password": "{SENTINEL}"}}'))
        self.assertEqual(sanitize_log_text("plain text", []), "plain text")
        self.assertEqual(sanitize_log_text(None, [SENTINEL]), "")


# ---------------------------------------------------------------------------
# VP1/VP4: readers
# ---------------------------------------------------------------------------

class TestDBReader(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = self.tmp / "opencode.db"

    def tearDown(self):
        self._tmp.cleanup()

    def test_uri_is_read_only_and_missing_db_is_not_created(self):
        self.assertIn("?mode=ro", sqlite_ro_uri(self.db))
        self.assertTrue(sqlite_ro_uri(self.db).startswith("file:"))
        reader = OpenCodeDBReader(self.db)
        self.assertFalse(reader.seed())
        events, ok = reader.poll()
        self.assertEqual(events, [])
        self.assertFalse(ok)
        self.assertFalse(self.db.exists())

    def test_seed_skips_history_and_poll_returns_new_rows(self):
        make_db(self.db)
        insert_message(self.db, session_id="old", msg_type="assistant")
        insert_message(self.db, session_id="old", msg_type="idle")
        reader = OpenCodeDBReader(self.db)
        self.assertTrue(reader.seed())
        self.assertEqual(reader.last_rowid, 2)
        self.assertEqual(reader.poll(), ([], True))

        insert_message(
            self.db,
            session_id="ses_new",
            msg_type="assistant",
            data={"error": {"type": "provider.quota", "status": 402, "message": "quota"}},
        )
        events, ok = reader.poll()
        self.assertTrue(ok)
        self.assertEqual(len(events), 1)
        ev = events[0]
        self.assertEqual(ev.source, "db")
        self.assertEqual(ev.session_id, "ses_new")
        self.assertEqual(ev.error_type, "provider.quota")
        self.assertEqual(ev.status_code, 402)
        self.assertEqual(reader.poll(), ([], True))

    def test_non_limit_rows_advance_watermark_but_do_not_emit(self):
        make_db(self.db)
        reader = OpenCodeDBReader(self.db)
        self.assertTrue(reader.seed())
        insert_message(self.db, data={"text": "hello"})
        insert_message(
            self.db,
            data={"error": {"type": "aborted", "status": 429}},
        )
        events, ok = reader.poll()
        self.assertEqual(events, [])
        self.assertTrue(ok)
        self.assertEqual(reader.last_rowid, 2)

    def test_missing_table_is_unreadable(self):
        conn = sqlite3.connect(str(self.db))
        conn.execute("CREATE TABLE other (id TEXT)")
        conn.commit()
        conn.close()
        reader = OpenCodeDBReader(self.db)
        self.assertFalse(reader.seed())
        self.assertEqual(reader.poll(), ([], False))

    def test_replacement_with_equal_or_larger_rowid_reseeds(self):
        make_db(self.db)
        insert_message(self.db, rowid=1, data={"text": "old"})
        reader = OpenCodeDBReader(self.db)
        self.assertTrue(reader.seed())
        self.assertEqual(reader.last_rowid, 1)

        replacement = self.tmp / "replacement.db"
        make_db(replacement)
        for rowid in range(1, 6):
            insert_message(
                replacement,
                rowid=rowid,
                session_id="replaced",
                data={"error": {"type": "provider.free-limit", "status": 429}},
            )
        os.replace(replacement, self.db)

        events, ok = reader.poll()
        self.assertTrue(ok)
        self.assertEqual(events, [])
        self.assertEqual(reader.last_rowid, 5)

        insert_message(self.db, rowid=6, session_id="after")
        events, ok = reader.poll()
        self.assertTrue(ok)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].session_id, "after")

    def test_locked_db_is_unreadable_without_raising(self):
        make_db(self.db)
        insert_message(self.db, data={"text": "x"})
        reader = OpenCodeDBReader(self.db)
        self.assertTrue(reader.seed())
        lock_conn = sqlite3.connect(str(self.db))
        lock_conn.isolation_level = None
        lock_conn.execute("BEGIN EXCLUSIVE")
        try:
            events, ok = reader.poll()
            self.assertEqual(events, [])
            self.assertFalse(ok)
        finally:
            lock_conn.execute("ROLLBACK")
            lock_conn.close()
        self.assertEqual(reader.poll(), ([], True))

    def test_advance_to_latest(self):
        make_db(self.db)
        reader = OpenCodeDBReader(self.db)
        insert_message(self.db, data={"text": "a"})
        insert_message(self.db, data={"text": "b"})
        reader.advance_to_latest()
        self.assertEqual(reader.last_rowid, 2)
        self.assertEqual(reader.poll(), ([], True))


class TestLogReader(unittest.TestCase):
    ERROR_LINE = (
        'timestamp=2026-12-25T22:40:06.616Z level=ERROR run=5afb5baa '
        'message="Failed to drain Session" cause="AI.Error: Free usage limit reached" sessionID=ses_1\n'
    )

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.log = self.tmp / "log" / "opencode.log"
        self.log.parent.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    def test_seed_skips_history_and_reads_new_complete_lines(self):
        self.log.write_text(self.ERROR_LINE, encoding="utf-8")
        reader = OpenCodeLogReader(self.log)
        reader.seed()
        self.assertEqual(reader.poll(), [])
        self.log.open("a", encoding="utf-8").write(
            'timestamp=2026-12-25T22:40:06.616Z level=ERROR message="benign" durationMs=402\n'
        )
        self.assertEqual(reader.poll(), [])

        # Partial line is not consumed until it is complete.
        with self.log.open("a", encoding="utf-8") as fh:
            fh.write("timestamp=2026-12-25T22:41:00.000Z level=ERROR message=\"AI.Error.QuotaExceeded\"")
        self.assertEqual(reader.poll(), [])
        with self.log.open("a", encoding="utf-8") as fh:
            fh.write("\n")
        events = reader.poll()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].status_code, 402)

    def test_truncation_resets_to_top(self):
        self.log.write_text(self.ERROR_LINE * 2, encoding="utf-8")
        reader = OpenCodeLogReader(self.log)
        reader.seed()
        self.log.write_text(self.ERROR_LINE, encoding="utf-8")  # smaller than offset
        events = reader.poll()
        self.assertEqual(len(events), 1)

    def test_replacement_of_equal_or_larger_size_is_detected(self):
        self.log.write_text(self.ERROR_LINE, encoding="utf-8")
        reader = OpenCodeLogReader(self.log)
        reader.seed()
        replacement = self.tmp / "log" / "new.log"
        replacement.write_text(self.ERROR_LINE * 3, encoding="utf-8")
        os.replace(replacement, self.log)
        events = reader.poll()
        self.assertEqual(len(events), 3)


# ---------------------------------------------------------------------------
# VP3/VP4: watcher cycle behaviour
# ---------------------------------------------------------------------------

class TestWatcherCycle(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = self.tmp / "opencode.db"
        self.log = self.tmp / "log" / "opencode.log"
        make_db(self.db)

    def tearDown(self):
        self._tmp.cleanup()

    def test_historical_rows_never_trigger(self):
        insert_message(self.db, session_id="hist")
        insert_message(self.db, session_id="hist", msg_type="idle")
        reconnect = FakeReconnect()
        watcher, logs = make_watcher(self.tmp, reconnect=reconnect)
        self.assertIsNone(watcher.poll_once())
        self.assertEqual(reconnect.calls, 0)
        self.assertEqual(logs, [])

    def test_assistant_idle_pair_triggers_once(self):
        reconnect = FakeReconnect()
        seen = []
        watcher, logs = make_watcher(self.tmp, reconnect=reconnect, on_event=seen.append)
        insert_message(self.db, session_id="ses_a", msg_type="assistant")
        insert_message(self.db, session_id="ses_a", msg_type="idle")
        res = watcher.poll_once()
        self.assertIsNotNone(res)
        self.assertEqual(res["status"], "processed")
        self.assertEqual(res["outcome"], "renewed_changed")
        self.assertEqual(res["attempts"], 1)
        self.assertEqual(reconnect.calls, 1)
        self.assertEqual(len(seen), 1)
        self.assertEqual(len(logs), 1)
        self.assertIn("renewed_changed", logs[0])
        self.assertIsNone(watcher.poll_once())
        self.assertEqual(reconnect.calls, 1)

    def test_burst_during_reconnect_is_swallowed(self):
        def on_call(n):
            insert_message(self.db, session_id="ses_b", msg_type="assistant")
            insert_message(self.db, session_id="ses_b", msg_type="idle")

        reconnect = FakeReconnect(on_call=on_call)
        watcher, _ = make_watcher(self.tmp, reconnect=reconnect)
        insert_message(self.db, session_id="ses_b", msg_type="assistant")
        res = watcher.poll_once()
        self.assertEqual(res["outcome"], "renewed_changed")
        self.assertEqual(reconnect.calls, 1)
        self.assertIsNone(watcher.poll_once())
        self.assertEqual(reconnect.calls, 1)

    def test_suppressed_cooldown_and_pair_straddling(self):
        clock = FakeClock()
        reconnect = FakeReconnect()
        events = []
        watcher, logs = make_watcher(self.tmp, clock=clock, reconnect=reconnect, on_event=events.append)
        insert_message(self.db, session_id="ses_c", msg_type="assistant")
        res = watcher.poll_once()
        self.assertEqual(res["outcome"], "renewed_changed")
        self.assertEqual(reconnect.calls, 1)
        self.assertEqual(watcher.snapshot()["state"], "cooldown")

        # Distinct error inside cooldown window is suppressed.
        clock.advance(10)
        insert_message(
            self.db,
            session_id="ses_other",
            data={"error": {"type": "provider.quota", "status": 402}},
        )
        res = watcher.poll_once()
        self.assertEqual(res["status"], "suppressed_cooldown")
        self.assertEqual(reconnect.calls, 1)
        self.assertTrue(any("suppressed_cooldown" in line for line in logs))

        # Pair partner for the first error arriving after cooldown is still deduped.
        clock.advance(55)  # total 65 > 60 cooldown
        insert_message(self.db, session_id="ses_c", msg_type="idle")
        self.assertIsNone(watcher.poll_once())
        self.assertEqual(reconnect.calls, 1)

        # A distinct error after cooldown (past dedup of its own first sighting? it was suppressed at t=10)
        clock.advance(40)  # total 105
        insert_message(
            self.db,
            session_id="ses_third",
            data={"error": {"type": "provider.free-limit", "status": 429}},
        )
        res = watcher.poll_once()
        self.assertEqual(res["status"], "processed")
        self.assertEqual(reconnect.calls, 2)

    def test_distinct_error_after_cooldown_triggers(self):
        clock = FakeClock()
        reconnect = FakeReconnect()
        watcher, _ = make_watcher(self.tmp, clock=clock, reconnect=reconnect)
        insert_message(self.db, session_id="ses_d")
        self.assertIsNotNone(watcher.poll_once())
        self.assertEqual(reconnect.calls, 1)
        clock.advance(61)
        insert_message(
            self.db,
            session_id="ses_d",
            data={"error": {"type": "provider.quota", "status": 402}},
        )
        res = watcher.poll_once()
        self.assertEqual(res["status"], "processed")
        self.assertEqual(reconnect.calls, 2)

    def test_bounded_retry_on_unchanged_ip(self):
        unchanged = {
            "success": True,
            "old_ip": "1.1.1.1",
            "new_ip": "1.1.1.1",
            "ip_changed": False,
            "internet_connected": True,
            "error_kind": None,
        }
        reconnect = FakeReconnect(default=unchanged)
        sleeps = []
        watcher, _ = make_watcher(
            self.tmp,
            reconnect=reconnect,
            sleep_fn=sleeps.append,
            max_retries=1,
            retry_delay_seconds=5.0,
        )
        insert_message(self.db)
        res = watcher.poll_once()
        self.assertEqual(res["outcome"], "renewed_unchanged")
        self.assertEqual(res["attempts"], 2)
        self.assertEqual(reconnect.calls, 2)
        self.assertEqual(sleeps, [5.0])

    def test_max_retries_zero_means_single_attempt(self):
        reconnect = FakeReconnect(default={"success": False, "error": "down", "error_kind": "network"})
        watcher, _ = make_watcher(self.tmp, reconnect=reconnect, max_retries=0)
        insert_message(self.db)
        res = watcher.poll_once()
        self.assertEqual(res["outcome"], "failed")
        self.assertEqual(res["attempts"], 1)
        self.assertEqual(reconnect.calls, 1)

    def test_transient_error_retries_then_succeeds(self):
        reconnect = FakeReconnect(
            results=[
                {"success": False, "error": "SessionTimeout", "error_kind": "session_timeout"},
                {
                    "success": True,
                    "old_ip": "1.1.1.1",
                    "new_ip": "3.3.3.3",
                    "ip_changed": True,
                    "internet_connected": True,
                    "error_kind": None,
                },
            ]
        )
        watcher, _ = make_watcher(self.tmp, reconnect=reconnect, max_retries=1)
        insert_message(self.db)
        res = watcher.poll_once()
        self.assertEqual(res["outcome"], "renewed_changed")
        self.assertEqual(res["attempts"], 2)
        self.assertEqual(reconnect.calls, 2)

    def test_permanent_auth_and_router_errors_do_not_retry(self):
        for kind in ("auth", "router_error"):
            with self.subTest(kind=kind):
                reconnect = FakeReconnect(
                    default={"success": False, "error": "permanent", "error_kind": kind}
                )
                watcher, _ = make_watcher(
                    self.tmp,
                    clock=FakeClock(5000.0 + reconnect.calls),
                    reconnect=reconnect,
                    max_retries=1,
                )
                insert_message(self.db, session_id=f"ses_{kind}_{uuid.uuid4().hex[:6]}")
                res = watcher.poll_once()
                self.assertEqual(res["outcome"], "failed")
                self.assertEqual(res["attempts"], 1)
                self.assertEqual(reconnect.calls, 1)

    def test_exception_and_secret_redaction(self):
        def boom():
            raise RuntimeError(f"router rejected password={SENTINEL}")

        watcher, logs = make_watcher(self.tmp, reconnect=boom, max_retries=0)
        insert_message(self.db)
        res = watcher.poll_once()
        self.assertEqual(res["outcome"], "failed")
        self.assertNotIn(SENTINEL, json.dumps(res))
        joined = "\n".join(logs)
        self.assertNotIn(SENTINEL, joined)
        self.assertIn("unknown", joined)

    def test_retry_delay_interrupted_by_stop_event(self):
        watcher, _ = make_watcher(self.tmp, reconnect=FakeReconnect(default={"success": True, "ip_changed": False, "internet_connected": True}))
        watcher._stop_event.set()
        started = time.monotonic()
        attempts, outcome, _ = watcher._run_attempts()
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(attempts, 1)

    def test_skipped_busy_when_op_lock_held(self):
        op_lock = threading.Lock()
        reconnect = FakeReconnect()
        watcher, logs = make_watcher(self.tmp, reconnect=reconnect, op_lock=op_lock)
        op_lock.acquire()
        try:
            insert_message(self.db, session_id="ses_busy")
            res = watcher.poll_once()
            self.assertEqual(res["status"], "skipped_busy")
            self.assertEqual(reconnect.calls, 0)
            self.assertIsNone(watcher.last_renew_finished)
            self.assertTrue(any("skipped_busy" in line for line in logs))
        finally:
            op_lock.release()
        insert_message(self.db, session_id="ses_after_busy")
        res = watcher.poll_once()
        self.assertEqual(res["status"], "processed")
        self.assertEqual(reconnect.calls, 1)

    def test_on_event_and_logger_exceptions_are_isolated(self):
        def bad_callback(res):
            raise RuntimeError("callback boom")

        def bad_logger(msg):
            raise RuntimeError("logger boom")

        watcher, _ = make_watcher(
            self.tmp,
            reconnect=FakeReconnect(),
            on_event=bad_callback,
            logger_fn=bad_logger,
        )
        insert_message(self.db)
        res = watcher.poll_once()
        self.assertEqual(res["outcome"], "renewed_changed")

    def test_outcomes_distinct(self):
        cases = [
            (
                {"success": True, "old_ip": "1.1.1.1", "new_ip": "2.2.2.2", "ip_changed": False, "internet_connected": True},
                "renewed_unchanged",
            ),
            (
                {"success": True, "old_ip": "1.1.1.1", "new_ip": None, "ip_changed": None, "internet_connected": True},
                "renewed_ip_unverified",
            ),
            (
                {"success": True, "old_ip": "1.1.1.1", "new_ip": "2.2.2.2", "ip_changed": True, "internet_connected": False},
                "renewed_no_internet",
            ),
        ]
        for idx, (payload, expected) in enumerate(cases):
            with self.subTest(expected=expected):
                clock = FakeClock(10000.0 + idx * 1000)
                reconnect = FakeReconnect(default=payload)
                watcher, _ = make_watcher(
                    self.tmp,
                    clock=clock,
                    reconnect=reconnect,
                    max_retries=0,
                )
                insert_message(self.db, session_id=f"ses_out_{idx}")
                res = watcher.poll_once()
                self.assertEqual(res["outcome"], expected)
                self.assertEqual(reconnect.calls, 1)

    def test_log_fallback_and_db_recovery_no_replay(self):
        self.log.parent.mkdir(parents=True, exist_ok=True)
        self.log.write_text(
            'timestamp=2026-12-25T22:40:06.616Z level=ERROR message="old" cause="AI.Error: Free usage limit reached"\n',
            encoding="utf-8",
        )
        reconnect = FakeReconnect()
        watcher, _ = make_watcher(self.tmp, reconnect=reconnect)
        # Watcher seeded DB at MAX and log at EOF.
        self.db.rename(self.tmp / "opencode.db.bak")
        self.assertIsNone(watcher.poll_once())
        self.assertEqual(watcher.snapshot()["state"], "fallback_log")
        with self.log.open("a", encoding="utf-8") as fh:
            fh.write(
                'timestamp=2026-12-25T22:45:00.000Z level=ERROR message="drain" '
                'cause="AI.Error: Free usage limit reached" sessionID=ses_log\n'
            )
        res = watcher.poll_once()
        self.assertEqual(res["outcome"], "renewed_changed")
        self.assertEqual(res["event"]["source"], "log")
        self.assertEqual(reconnect.calls, 1)
        self.assertEqual(watcher.snapshot()["state"], "cooldown")
        self.assertTrue(watcher._fallback_active)

        # While DB was away, a new limit error was persisted into the DB copy.
        bak = self.tmp / "opencode.db.bak"
        insert_message(bak, session_id="ses_db_recovery")
        os.replace(bak, self.db)

        self.assertIsNone(watcher.poll_once())
        self.assertEqual(reconnect.calls, 1)
        self.assertIsNone(watcher.poll_once())
        self.assertEqual(reconnect.calls, 1)
        self.assertEqual(OpenCodeDBReader(self.db).poll()[0], [])

    def test_stop_waits_for_in_flight_renewal(self):
        entered = threading.Event()
        finished = threading.Event()

        def slow_reconnect():
            entered.set()
            time.sleep(0.3)
            finished.set()
            return {
                "success": True,
                "old_ip": "1.1.1.1",
                "new_ip": "4.4.4.4",
                "ip_changed": True,
                "internet_connected": True,
                "error_kind": None,
            }

        watcher, _ = make_watcher(self.tmp, reconnect=slow_reconnect, poll_interval=0.05)
        watcher.start()
        try:
            self.assertTrue(watcher.is_running())
            insert_message(self.db, session_id="ses_slow")
            self.assertTrue(entered.wait(3.0))
            start = time.monotonic()
            watcher.stop()
            elapsed = time.monotonic() - start
            self.assertTrue(finished.is_set())
            self.assertGreaterEqual(elapsed, 0.15)
            self.assertFalse(watcher.is_running())
        finally:
            watcher.stop()

    def test_log_handled_rows_are_not_replayed_after_recovery(self):
        # DB present and seeded; log handled row is inserted in DB afterwards while DB is unreadable.
        self.log.parent.mkdir(parents=True, exist_ok=True)
        reconnect = FakeReconnect()
        watcher, _ = make_watcher(self.tmp, reconnect=reconnect)
        self.db.rename(self.tmp / "hold.db")
        insert_message(self.tmp / "hold.db", session_id="ses_recover")
        with self.log.open("a", encoding="utf-8") as fh:
            fh.write(
                'timestamp=2026-12-25T22:45:00.000Z level=ERROR message="drain" '
                'cause="AI.Error: Free usage limit reached" sessionID=ses_recover\n'
            )
        self.assertEqual(watcher.poll_once()["event"]["source"], "log")
        os.replace(self.tmp / "hold.db", self.db)
        self.assertIsNone(watcher.poll_once())
        self.assertEqual(reconnect.calls, 1)

    def test_default_watcher_log_path_uses_config_dir(self):
        with tempfile.TemporaryDirectory() as td:
            old = os.environ.get("APPDATA")
            os.environ["APPDATA"] = td
            try:
                path = get_watcher_log_path()
                self.assertEqual(path.name, "opencode_watcher.log")
                self.assertTrue(str(path).startswith(td))
            finally:
                if old is not None:
                    os.environ["APPDATA"] = old

    def test_default_opencode_paths_honor_xdg(self):
        old = os.environ.get("XDG_DATA_HOME")
        try:
            with tempfile.TemporaryDirectory() as td:
                os.environ["XDG_DATA_HOME"] = td
                self.assertEqual(default_opencode_db_path(), Path(td) / "opencode" / "opencode.db")
                self.assertEqual(
                    default_opencode_log_path(),
                    Path(td) / "opencode" / "log" / "opencode.log",
                )
        finally:
            if old is None:
                os.environ.pop("XDG_DATA_HOME", None)
            else:
                os.environ["XDG_DATA_HOME"] = old


# ---------------------------------------------------------------------------
# Scheduled (interval) renewal alongside OpenCode limit events
# ---------------------------------------------------------------------------

class TestScheduledRenewal(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = self.tmp / "opencode.db"
        make_db(self.db)

    def tearDown(self):
        self._tmp.cleanup()

    def test_no_limit_events_schedule_fires_after_interval(self):
        clock = FakeClock(1000.0)
        reconnect = FakeReconnect()
        watcher, logs = make_watcher(
            self.tmp,
            clock=clock,
            reconnect=reconnect,
            interval_renew_enabled=True,
            interval_renew_minutes=1.0,
        )
        self.assertIsNone(watcher.poll_once())
        self.assertEqual(reconnect.calls, 0)
        clock.advance(59.0)
        self.assertIsNone(watcher.poll_once())
        self.assertEqual(reconnect.calls, 0)
        clock.advance(1.0)
        res = watcher.poll_once()
        self.assertIsNotNone(res)
        self.assertEqual(res["status"], "processed")
        self.assertEqual(res["outcome"], "renewed_changed")
        self.assertEqual(res["event"]["source"], "schedule")
        self.assertEqual(res["event"]["error_type"], "schedule.interval")
        self.assertEqual(reconnect.calls, 1)
        self.assertTrue(any("source=schedule" in line for line in logs))
        # The timer restarts after the renewal.
        self.assertIsNone(watcher.poll_once())
        clock.advance(59.0)
        self.assertIsNone(watcher.poll_once())
        clock.advance(1.0)
        res2 = watcher.poll_once()
        self.assertEqual(res2["event"]["source"], "schedule")
        self.assertEqual(reconnect.calls, 2)

    def test_schedule_disabled_never_fires(self):
        clock = FakeClock(1000.0)
        reconnect = FakeReconnect()
        watcher, _ = make_watcher(
            self.tmp,
            clock=clock,
            reconnect=reconnect,
            interval_renew_enabled=False,
            interval_renew_minutes=1.0,
        )
        clock.advance(86400.0)
        self.assertIsNone(watcher.poll_once())
        self.assertEqual(reconnect.calls, 0)

    def test_snapshot_exposes_remaining_time_and_resets_after_renewal(self):
        clock = FakeClock(1000.0)
        watcher, _ = make_watcher(
            self.tmp,
            clock=clock,
            interval_renew_enabled=True,
            interval_renew_minutes=1.0,
        )
        snap = watcher.snapshot()
        self.assertTrue(snap["interval_renew_enabled"])
        self.assertAlmostEqual(snap["interval_renew_minutes"], 1.0)
        self.assertAlmostEqual(snap["next_renew_in"], 60.0)
        self.assertIsNotNone(snap["next_renew_at"])

        clock.advance(15.0)
        self.assertAlmostEqual(watcher.snapshot()["next_renew_in"], 45.0)
        watcher.poll_once()  # not due yet: anchor unchanged
        self.assertAlmostEqual(watcher.snapshot()["next_renew_in"], 45.0)

        clock.advance(45.0)
        self.assertIsNotNone(watcher.poll_once())
        self.assertAlmostEqual(watcher.snapshot()["next_renew_in"], 60.0)

    def test_snapshot_reports_disabled_interval(self):
        clock = FakeClock(1000.0)
        watcher, _ = make_watcher(
            self.tmp,
            clock=clock,
            interval_renew_enabled=False,
            interval_renew_minutes=1.0,
        )
        snap = watcher.snapshot()
        self.assertFalse(snap["interval_renew_enabled"])
        self.assertIsNone(snap["next_renew_in"])
        self.assertIsNone(snap["next_renew_at"])

    def test_limit_event_still_triggers_and_resets_schedule_anchor(self):
        clock = FakeClock(1000.0)
        reconnect = FakeReconnect()
        watcher, _ = make_watcher(
            self.tmp,
            clock=clock,
            reconnect=reconnect,
            interval_renew_enabled=True,
            interval_renew_minutes=1.0,
        )
        clock.advance(30.0)
        insert_message(self.db, session_id="ses_limit")
        res = watcher.poll_once()
        self.assertEqual(res["status"], "processed")
        self.assertEqual(res["event"]["source"], "db")
        self.assertEqual(reconnect.calls, 1)
        # Only 30s after the limit renewal, even though 60s passed since construction.
        clock.advance(30.0)
        self.assertIsNone(watcher.poll_once())
        self.assertEqual(reconnect.calls, 1)
        clock.advance(30.0)
        res2 = watcher.poll_once()
        self.assertEqual(res2["status"], "processed")
        self.assertEqual(res2["event"]["source"], "schedule")
        self.assertEqual(reconnect.calls, 2)

    def test_scheduled_renewal_skipped_busy_waits_next_interval(self):
        clock = FakeClock(1000.0)
        reconnect = FakeReconnect()
        op_lock = threading.Lock()
        watcher, logs = make_watcher(
            self.tmp,
            clock=clock,
            reconnect=reconnect,
            op_lock=op_lock,
            interval_renew_enabled=True,
            interval_renew_minutes=1.0,
        )
        op_lock.acquire()
        try:
            clock.advance(60.0)
            res = watcher.poll_once()
            self.assertEqual(res["status"], "skipped_busy")
            self.assertEqual(res["event"]["source"], "schedule")
            self.assertEqual(reconnect.calls, 0)
            self.assertTrue(any("skipped_busy" in line for line in logs))
        finally:
            op_lock.release()
        # The busy slot counts as handled; do not renew immediately after release.
        self.assertIsNone(watcher.poll_once())
        self.assertEqual(reconnect.calls, 0)
        clock.advance(60.0)
        res2 = watcher.poll_once()
        self.assertEqual(res2["status"], "processed")
        self.assertEqual(reconnect.calls, 1)


# ---------------------------------------------------------------------------
# VP3: cross-process watcher mutex
# ---------------------------------------------------------------------------

class TestWatcherMutex(unittest.TestCase):
    def setUp(self):
        # Isolate from a real installed ZTEWanControl tray app that legitimately
        # holds the production mutex while the test suite runs.
        self._mutex_name = (
            f"Local\\ZTEWanControlWatcherMutex-test-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        )
        self._name_patch = mock.patch.object(ow, "WATCHER_MUTEX_NAME", self._mutex_name)
        self._name_patch.start()
        self.addCleanup(self._name_patch.stop)
        self._lock_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._lock_dir.cleanup)
        self._lock_path = Path(self._lock_dir.name) / ".opencode_watcher.lock"
        self._lock_patch = mock.patch.object(
            ow, "_mutex_lockfile_path", return_value=self._lock_path
        )
        self._lock_patch.start()
        self.addCleanup(self._lock_patch.stop)

    def tearDown(self):
        release_watcher_mutex()
        release_watcher_mutex()

    def test_same_process_mutex_is_exclusive(self):
        self.assertTrue(acquire_watcher_mutex())
        self.assertFalse(acquire_watcher_mutex())
        release_watcher_mutex()
        self.assertTrue(acquire_watcher_mutex())
        release_watcher_mutex()

    def test_cross_process_mutex_denies_second_watcher(self):
        self.assertTrue(acquire_watcher_mutex())
        code = (
            "import sys; sys.path.insert(0, r'%s');"
            "from pathlib import Path;"
            "import opencode_watcher as ow;"
            f"ow.WATCHER_MUTEX_NAME = {json.dumps(self._mutex_name)};"
            f"ow._mutex_lockfile_path = lambda: Path({json.dumps(str(self._lock_path))});"
            "ok = ow.acquire_watcher_mutex();"
            "print('ACQUIRED' if ok else 'DENIED');"
            "ow.release_watcher_mutex() if ok else None"
        ) % str(REPO_ROOT)
        try:
            denied = subprocess.run(
                [sys.executable, "-c", code],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(denied.returncode, 0, denied.stderr)
            self.assertIn("DENIED", denied.stdout)
        finally:
            release_watcher_mutex()

        allowed = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertIn("ACQUIRED", allowed.stdout)


if __name__ == "__main__":
    unittest.main()
