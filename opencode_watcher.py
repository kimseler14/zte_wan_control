#!/usr/bin/env python3
"""Stdlib-only OpenCode quota/rate-limit watcher for ZTE WAN Control.

Detects OpenCode limit errors from the local OpenCode SQLite database
(``session_message`` via a strictly read-only URI) with an EOF-tailed
``opencode.log`` fallback, then triggers an in-process WAN reconnect with
single-flight locking, cooldown, bounded retries, and secret redaction.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

def get_app_data_dir() -> Path:
    """Return the per-user ZTE WAN Control settings directory."""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "ZTEWanControl"
    return Path.home() / ".config" / "zte_wan_control"


def get_watcher_log_path() -> Path:
    """Return the watcher event log path beside the app config."""
    return get_app_data_dir() / "opencode_watcher.log"


def _opencode_data_dir() -> Path:
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        return Path(xdg) / "opencode"
    return Path.home() / ".local" / "share" / "opencode"


def default_opencode_db_path() -> Path:
    """Default OpenCode SQLite database path (cross-platform, no user literal)."""
    return _opencode_data_dir() / "opencode.db"


def default_opencode_log_path() -> Path:
    """Default OpenCode log file path (cross-platform, no user literal)."""
    return _opencode_data_dir() / "log" / "opencode.log"


# ---------------------------------------------------------------------------
# Secret redaction
# ---------------------------------------------------------------------------

_PASSWORD_ASSIGN_RE = re.compile(r"(?i)((?:router[_-]?)?password\s*[=:]\s*)[^\s,;&\"']+")
_PASSWORD_JSON_RE = re.compile(r'(?i)("(?:router[_-]?)?password"\s*:\s*")[^"]*(")')
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]+")


def sanitize_log_text(text: str, secrets: Iterable[str] = ()) -> str:
    """Replace any non-empty secret (and obvious password fields) with ``***``."""
    if text is None:
        return ""
    result = str(text)
    for secret in secrets or ():
        if isinstance(secret, str) and secret:
            result = result.replace(secret, "***")
    result = _PASSWORD_ASSIGN_RE.sub(r"\1***", result)
    result = _PASSWORD_JSON_RE.sub(r"\1***\2", result)
    result = _BEARER_RE.sub(r"\1***", result)
    return result


# ---------------------------------------------------------------------------
# Limit events & filters
# ---------------------------------------------------------------------------

ALLOWED_ERROR_TYPES = frozenset({"provider.free-limit", "provider.quota"})
EXCLUDED_ERROR_TYPES = frozenset({
    "aborted",
    "provider.transport",
    "compaction.interrupted",
    "provider.no-route",
    "provider.invalid-output",
})
ALLOWED_STATUS_CODES = frozenset({429, 402})
EXCLUDED_STATUS_CODES = frozenset({400, 401})


@dataclass(frozen=True)
class LimitEvent:
    source: str
    event_id: str
    session_id: str | None
    error_type: str | None
    status_code: int | None
    message: str
    timestamp_ms: int | None


def _coerce_status(value) -> int | None:
    """Return an int status code from strict int or strict numeric string."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit():
            try:
                return int(stripped)
            except ValueError:
                return None
    return None


def _coerce_error_type(value) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    return None


def is_limit_error(error_obj) -> bool:
    """Decide whether an OpenCode error object represents a quota/rate limit.

    Exclusion precedence wins over allow-list fields, and malformed non-scalar
    values are ignored without raising.
    """
    if not isinstance(error_obj, dict):
        return False
    err_type = _coerce_error_type(error_obj.get("type"))
    status = _coerce_status(error_obj.get("status"))
    if err_type in EXCLUDED_ERROR_TYPES or status in EXCLUDED_STATUS_CODES:
        return False
    if err_type in ALLOWED_ERROR_TYPES:
        return True
    if status in ALLOWED_STATUS_CODES:
        return True
    return False


_LOG_STRONG_MARKERS = (
    "AI.Error.QuotaExceeded",
    "FreeUsageLimitError",
    "Free usage limit reached",
    "provider.free-limit",
    "provider.quota",
    "Insufficient balance",
    "Insufficient credit balance",
)
_LOG_STATUS_RE = re.compile(
    r'(?:\bstatus(?:Code)?\s*[=:]\s*"?|"status"\s*:\s*)(429|402)\b'
)
_LOG_SESSION_RE = re.compile(r"\bsessionID=([A-Za-z0-9_\-]+)")
_LOG_TIMESTAMP_RE = re.compile(r"\btimestamp=([0-9T:\-\.]+Z)")


def _parse_log_timestamp_ms(line: str) -> int | None:
    match = _LOG_TIMESTAMP_RE.search(line)
    if not match:
        return None
    raw = match.group(1)
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            dt = datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1000)
        except ValueError:
            continue
    return None


def parse_log_limit_line(line: str) -> LimitEvent | None:
    """Parse one ``opencode.log`` line into a LimitEvent or None.

    Only ``level=ERROR`` lines carrying a structured quota/limit marker (or a
    structured error status field of 429/402) match; bare numeric substrings
    such as ``durationMs=402`` or ``http.span=429`` never match.
    """
    if not isinstance(line, str) or "level=ERROR" not in line:
        return None

    lowered = line.lower()
    error_type = None
    if (
        "provider.free-limit" in line
        or "freeusagelimiterror" in lowered
        or "free usage limit reached" in lowered
    ):
        error_type = "provider.free-limit"
    elif (
        "provider.quota" in line
        or "quotaexceeded" in lowered
        or "insufficient balance" in lowered
        or "insufficient credit balance" in lowered
    ):
        error_type = "provider.quota"

    status_match = _LOG_STATUS_RE.search(line)
    status_code = int(status_match.group(1)) if status_match else None

    if error_type is None and not any(marker in line for marker in _LOG_STRONG_MARKERS):
        if status_code is None:
            return None

    if status_code is None:
        if error_type == "provider.free-limit":
            status_code = 429
        elif error_type == "provider.quota":
            status_code = 402

    session_match = _LOG_SESSION_RE.search(line)
    session_id = session_match.group(1) if session_match else None
    event_id = "log:" + hashlib.sha256(
        line.encode("utf-8", errors="replace")
    ).hexdigest()[:16]
    message = line.strip()
    if len(message) > 500:
        message = message[:500]
    return LimitEvent(
        source="log",
        event_id=event_id,
        session_id=session_id,
        error_type=error_type,
        status_code=status_code,
        message=message,
        timestamp_ms=_parse_log_timestamp_ms(line),
    )


# ---------------------------------------------------------------------------
# SQLite read-only reader
# ---------------------------------------------------------------------------

def sqlite_ro_uri(path: Path) -> str:
    """Build a SQLite URI that opens ``path`` strictly read-only."""
    posix = Path(path).absolute().as_posix()
    quoted = urllib.parse.quote(posix, safe="/:")
    return f"file:{quoted}?mode=ro"


def _file_identity(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _parse_db_row(
    rowid,
    msg_id,
    session_id,
    msg_type,
    time_created,
    data_str,
) -> LimitEvent | None:
    if not isinstance(data_str, str):
        return None
    try:
        obj = json.loads(data_str)
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None
    error_obj = obj.get("error")
    if error_obj is None or not is_limit_error(error_obj):
        return None
    err_type = _coerce_error_type(error_obj.get("type"))
    status_code = _coerce_status(error_obj.get("status"))
    message = error_obj.get("message")
    if not isinstance(message, str):
        message = ""
    if len(message) > 500:
        message = message[:500]
    ts = int(time_created) if isinstance(time_created, int) and not isinstance(time_created, bool) else None
    event_id = f"db:{rowid}" if rowid is not None else f"db:{msg_id}"
    return LimitEvent(
        source="db",
        event_id=event_id,
        session_id=session_id if isinstance(session_id, str) else None,
        error_type=err_type,
        status_code=status_code,
        message=message,
        timestamp_ms=ts,
    )


class OpenCodeDBReader:
    """Read-only, watermark-based reader over ``session_message``."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.seeded: bool = False
        self.last_rowid: int = 0
        self.file_id: tuple[int, int] | None = None

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(sqlite_ro_uri(self.db_path), uri=True, timeout=2.0)

    def seed(self) -> bool:
        """Seed the watermark to the current MAX(rowid) without replaying history."""
        fid = _file_identity(self.db_path)
        if fid is None:
            return False
        try:
            conn = self._connect()
            try:
                row = conn.execute("SELECT MAX(rowid) FROM session_message").fetchone()
            finally:
                conn.close()
        except sqlite3.Error:
            return False
        self.last_rowid = int(row[0]) if row and row[0] is not None else 0
        self.file_id = fid
        self.seeded = True
        return True

    def advance_to_latest(self) -> None:
        """Move the watermark to the latest readable MAX(rowid) (no-op if unreadable)."""
        fid = _file_identity(self.db_path)
        if fid is None:
            return
        try:
            conn = self._connect()
            try:
                row = conn.execute("SELECT MAX(rowid) FROM session_message").fetchone()
            finally:
                conn.close()
        except sqlite3.Error:
            return
        self.last_rowid = int(row[0]) if row and row[0] is not None else 0
        self.file_id = fid
        self.seeded = True

    def poll(self) -> tuple[list[LimitEvent], bool]:
        """Return new limit events and whether the DB was readable this poll."""
        if not self.seeded:
            if self.seed():
                return [], True
            return [], False

        fid = _file_identity(self.db_path)
        if fid is None:
            return [], False

        try:
            conn = self._connect()
            try:
                row = conn.execute("SELECT MAX(rowid) FROM session_message").fetchone()
                max_rowid = int(row[0]) if row and row[0] is not None else 0
                if self.file_id != fid or max_rowid < self.last_rowid:
                    # Replaced file (possibly equal or larger) or rewound rowid.
                    self.last_rowid = max_rowid
                    self.file_id = fid
                    return [], True
                rows = conn.execute(
                    "SELECT rowid, id, session_id, type, time_created, data "
                    "FROM session_message WHERE rowid > ? ORDER BY rowid ASC",
                    (self.last_rowid,),
                ).fetchall()
            finally:
                conn.close()
        except sqlite3.Error:
            return [], False

        events: list[LimitEvent] = []
        new_last = self.last_rowid
        for row in rows:
            try:
                rowid, msg_id, session_id, msg_type, time_created, data_str = row
            except (TypeError, ValueError):
                continue
            if isinstance(rowid, int):
                new_last = max(new_last, rowid)
            ev = _parse_db_row(rowid, msg_id, session_id, msg_type, time_created, data_str)
            if ev is not None:
                events.append(ev)
        self.last_rowid = new_last
        self.file_id = fid
        return events, True


# ---------------------------------------------------------------------------
# Log reader
# ---------------------------------------------------------------------------

class OpenCodeLogReader:
    """EOF-tailed fallback reader over ``opencode.log``."""

    def __init__(self, log_path: Path):
        self.log_path = Path(log_path)
        self.offset: int = 0
        self.file_id: tuple[int, int] | None = None
        self._seeded: bool = False

    def seed(self) -> None:
        self._seeded = True
        fid = _file_identity(self.log_path)
        if fid is None:
            self.offset = 0
            self.file_id = None
            return
        try:
            size = self.log_path.stat().st_size
        except OSError:
            self.offset = 0
            self.file_id = None
            return
        self.offset = int(size)
        self.file_id = fid

    def advance_to_latest(self) -> None:
        self.seed()

    def poll(self) -> list[LimitEvent]:
        fid = _file_identity(self.log_path)
        if fid is None:
            return []
        try:
            size = int(self.log_path.stat().st_size)
        except OSError:
            return []
        if self.file_id is None:
            if self._seeded:
                # Log appeared after seeding (was absent): every byte is new.
                self.file_id = fid
                self.offset = 0
            else:
                # Never seeded (direct reader use): treat existing content as history.
                self.file_id = fid
                self.offset = size
                return []
        if fid != self.file_id or size < self.offset:
            # Replacement (any size) or truncation: restart from the top.
            self.offset = 0
            self.file_id = fid
        if size <= self.offset:
            return []
        try:
            with self.log_path.open("rb") as fh:
                fh.seek(self.offset)
                data = fh.read()
        except OSError:
            return []
        if not data:
            return []
        newline_idx = data.rfind(b"\n")
        if newline_idx == -1:
            # Incomplete line; wait for the rest.
            return []
        chunk = data[: newline_idx + 1]
        self.offset += len(chunk)
        events: list[LimitEvent] = []
        for raw in chunk.splitlines():
            line = raw.decode("utf-8", errors="replace")
            ev = parse_log_limit_line(line)
            if ev is not None:
                events.append(ev)
        return events


# ---------------------------------------------------------------------------
# Cross-process watcher mutex
# ---------------------------------------------------------------------------

WATCHER_MUTEX_NAME = "Local\\ZTEWanControlWatcherMutex"
_ERROR_ALREADY_EXISTS = 183

_mutex_guard = threading.Lock()
_mutex_handle = None
_mutex_lockfile: Path | None = None


def _mutex_lockfile_path() -> Path:
    return get_app_data_dir() / ".opencode_watcher.lock"


def acquire_watcher_mutex() -> bool:
    """Acquire the cross-process single-watcher guard.

    Returns True when this process now owns the guard, False if another
    watcher (in this or another process) already holds it.
    """
    global _mutex_handle, _mutex_lockfile
    with _mutex_guard:
        if _mutex_handle is not None or _mutex_lockfile is not None:
            return False
        if sys.platform == "win32":
            try:
                import ctypes

                kernel32 = ctypes.windll.kernel32
                handle = kernel32.CreateMutexW(None, False, WATCHER_MUTEX_NAME)
                if handle:
                    if kernel32.GetLastError() == _ERROR_ALREADY_EXISTS:
                        kernel32.CloseHandle(handle)
                        return False
                    _mutex_handle = handle
                    return True
            except Exception:
                pass
        # POSIX or Win32 fallback: exclusive lock file.
        try:
            lock_path = _mutex_lockfile_path()
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            _mutex_lockfile = lock_path
            return True
        except FileExistsError:
            return False
        except OSError:
            return False


def release_watcher_mutex() -> None:
    """Release the cross-process single-watcher guard held by this process."""
    global _mutex_handle, _mutex_lockfile
    with _mutex_guard:
        if _mutex_handle is not None and sys.platform == "win32":
            try:
                import ctypes

                ctypes.windll.kernel32.CloseHandle(_mutex_handle)
            except Exception:
                pass
            _mutex_handle = None
        if _mutex_lockfile is not None:
            try:
                _mutex_lockfile.unlink()
            except OSError:
                pass
            _mutex_lockfile = None


# ---------------------------------------------------------------------------
# Watcher
# ---------------------------------------------------------------------------

@dataclass
class WatcherConfig:
    db_path: Path
    log_path: Path
    enabled: bool = True
    poll_interval: float = 2.0
    cooldown_seconds: float = 60.0
    max_retries: int = 1
    retry_delay_seconds: float = 5.0
    interval_renew_enabled: bool = True
    interval_renew_minutes: float = 60.0


class OpenCodeLimitWatcher:
    """Polls OpenCode limits and triggers bounded in-process WAN renewals."""

    def __init__(
        self,
        config: WatcherConfig,
        reconnect_fn: Callable[[], dict],
        op_lock: threading.Lock | None = None,
        *,
        on_event: Callable[[dict], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        logger_fn: Callable[[str], None] | None = None,
        secrets: Iterable[str] = (),
    ):
        self.config = config
        self.reconnect_fn = reconnect_fn
        self.op_lock = op_lock
        self._on_event = on_event
        self._clock = clock
        self._sleep = sleep_fn
        self._logger_fn = logger_fn
        self.secrets = tuple(s for s in (secrets or ()) if isinstance(s, str) and s)

        self._db_reader = OpenCodeDBReader(Path(config.db_path))
        self._log_reader = OpenCodeLogReader(Path(config.log_path))
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._poll_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._state = "stopped"
        self._fallback_active = False
        self._dedup: dict[tuple, float] = {}
        self._dedup_window = max(float(config.cooldown_seconds), 90.0)
        self.last_event: dict | None = None
        self.last_result: dict | None = None
        self.last_renew_finished: float | None = None
        self.events_handled: int = 0
        # The scheduled renewal clock starts when the watcher is constructed.
        self._schedule_anchor: float = self._clock()

        # Seed both readers at construction so history never triggers.
        self._db_reader.seed()
        self._log_reader.seed()

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> bool:
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                return True
            self._stop_event.clear()
            self._state = "watching"
            self._thread = threading.Thread(
                target=self._run_loop,
                name="opencode-limit-watcher",
                daemon=True,
            )
            self._thread.start()
            return True

    def stop(self) -> bool:
        """Stop polling immediately and wait for any in-flight renewal to finish."""
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join()
        self._thread = None
        self._set_state("stopped")
        return True

    def is_running(self) -> bool:
        thread = self._thread
        return bool(thread is not None and thread.is_alive() and not self._stop_event.is_set())

    def _run_loop(self) -> None:
        interval = max(0.05, float(self.config.poll_interval))
        while not self._stop_event.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                self._set_state("error")
                self._log("watcher_loop_error " + sanitize_log_text(str(exc), self.secrets))
            if self._stop_event.wait(interval):
                break

    # -- snapshot ----------------------------------------------------------

    def snapshot(self) -> dict:
        with self._state_lock:
            state = self._state
            last_result = self.last_result
            last_event = self.last_event
            handled = self.events_handled
            finished = self.last_renew_finished
            anchor = self._schedule_anchor
        now = self._clock()
        running = self.is_running()
        if state == "stopped" and running:
            state = "watching"
        if state in ("watching", "fallback_log"):
            if finished is not None and (now - finished) < float(self.config.cooldown_seconds):
                state = "cooldown"
            elif self._fallback_active:
                state = "fallback_log"
            else:
                state = "watching"

        interval_enabled = bool(self.config.interval_renew_enabled)
        try:
            interval_minutes = float(self.config.interval_renew_minutes)
        except (TypeError, ValueError):
            interval_minutes = 0.0
        interval_seconds = self._interval_seconds()
        next_renew_in: float | None = None
        if interval_enabled and interval_seconds > 0:
            next_renew_in = max(0.0, interval_seconds - (now - anchor))
        next_renew_at: float | None = None
        if next_renew_in is not None:
            try:
                next_renew_at = time.time() + next_renew_in
            except Exception:
                next_renew_at = None
        return {
            "state": state,
            "running": running,
            "last_event": dict(last_event) if isinstance(last_event, dict) else None,
            "last_result": dict(last_result) if isinstance(last_result, dict) else None,
            "last_renew_time": finished,
            "events_handled": handled,
            "interval_renew_enabled": interval_enabled,
            "interval_renew_minutes": interval_minutes,
            "next_renew_in": next_renew_in,
            "next_renew_at": next_renew_at,
        }

    # -- polling cycle -----------------------------------------------------

    def poll_once(self) -> dict | None:
        with self._poll_lock:
            return self._poll_cycle()

    def _poll_cycle(self) -> dict | None:
        db_events, db_ok = self._db_reader.poll()
        if db_ok:
            if self._fallback_active:
                # DB recovered from a log-handled outage: sync, never replay.
                self._db_reader.advance_to_latest()
                self._log_reader.advance_to_latest()
                self._fallback_active = False
                self._set_state("watching")
                return None
            events = db_events
            self._log_reader.advance_to_latest()
        else:
            self._fallback_active = True
            self._set_state("fallback_log")
            events = self._log_reader.poll()

        now = self._clock()
        scheduled = self._schedule_due(now)
        if not events and not scheduled:
            return None

        fresh: list[LimitEvent] = []
        self._prune_dedup(now)
        for ev in events:
            key = self._event_key(ev)
            seen = self._dedup.get(key)
            if seen is not None and (now - seen) < self._dedup_window:
                continue
            fresh.append(ev)
        if not fresh and not scheduled:
            self._advance_watermarks()
            return None

        trigger = fresh[0] if fresh else self._schedule_event(now)
        self.last_event = self._event_payload(trigger)

        last_finished = self.last_renew_finished
        if last_finished is not None and (now - last_finished) < float(self.config.cooldown_seconds):
            for ev in fresh:
                self._dedup[self._event_key(ev)] = now
            if scheduled:
                self._schedule_anchor = now
            self._advance_watermarks()
            result = self._build_result("suppressed_cooldown", None, 0, trigger, None, now)
            self._set_state("watching")
            self._log_event(result)
            self._emit(result)
            return result

        acquired = False
        if self.op_lock is not None:
            try:
                acquired = self.op_lock.acquire(blocking=False)
            except Exception:
                acquired = False
        else:
            acquired = True

        if not acquired:
            # Leave watermarks where the poll left them; keep last_renew_finished.
            if scheduled:
                self._schedule_anchor = now
            self._set_state("watching")
            result = self._build_result("skipped_busy", None, 0, trigger, None, now)
            self._log_event(result)
            return result

        outcome = "failed"
        last_res: dict = {}
        attempts = 0
        self._set_state("renewing")
        try:
            attempts, outcome, last_res = self._run_attempts()
        finally:
            # Reserved: finally only releases the operation lock.
            try:
                self.op_lock.release()  # type: ignore[union-attr]
            except Exception:
                pass

        finished = self._clock()
        self.last_renew_finished = finished
        self._schedule_anchor = finished
        for ev in fresh:
            self._dedup[self._event_key(ev)] = finished
        self.events_handled += 1
        self._advance_watermarks()

        result = self._build_result("processed", outcome, attempts, trigger, last_res, finished)
        self.last_result = result
        self._set_state("error" if outcome == "failed" else "watching")
        self._log_event(result)
        self._emit(result)
        return result

    def _run_attempts(self) -> tuple[int, str, dict]:
        max_attempts = 1 + max(0, int(self.config.max_retries))
        attempts = 0
        outcome = "failed"
        last_res: dict = {}
        attempt = 0
        while attempt < max_attempts:
            attempts += 1
            try:
                raw = self.reconnect_fn()
                if isinstance(raw, dict):
                    res = raw
                else:
                    res = {"success": False, "error": "invalid reconnect result", "error_kind": "unknown"}
            except Exception as exc:
                res = {
                    "success": False,
                    "error": sanitize_log_text(str(exc), self.secrets),
                    "error_kind": "unknown",
                }
            last_res = res
            outcome = self._classify_outcome(res)
            if outcome == "renewed_changed":
                break
            if outcome == "failed" and res.get("error_kind") in ("auth", "router_error"):
                break
            if attempt < max_attempts - 1 and self._should_retry(outcome, res):
                if self._stop_event.is_set():
                    break
                self._sleep_interruptible(float(self.config.retry_delay_seconds))
                if self._stop_event.is_set():
                    break
                attempt += 1
                continue
            break
        return attempts, outcome, last_res

    def _sleep_interruptible(self, seconds: float) -> None:
        if seconds <= 0:
            return
        if self._sleep is time.sleep:
            self._stop_event.wait(seconds)
        else:
            self._sleep(seconds)

    @staticmethod
    def _classify_outcome(res: dict) -> str:
        if not res.get("success"):
            return "failed"
        ip_changed = res.get("ip_changed")
        connected = res.get("internet_connected")
        if ip_changed is True:
            if connected is False:
                return "renewed_no_internet"
            return "renewed_changed"
        if ip_changed is False:
            return "renewed_unchanged"
        return "renewed_ip_unverified"

    @staticmethod
    def _should_retry(outcome: str, res: dict) -> bool:
        if outcome == "renewed_changed":
            return False
        if res.get("success"):
            return (
                res.get("ip_changed") is False
                or res.get("ip_changed") is None
                or res.get("internet_connected") is False
            )
        kind = res.get("error_kind")
        if kind in ("auth", "router_error"):
            return False
        return kind in ("session_timeout", "network", "unknown", None)

    # -- scheduled renewal -------------------------------------------------

    def _interval_seconds(self) -> float:
        try:
            minutes = float(self.config.interval_renew_minutes)
        except (TypeError, ValueError):
            return 0.0
        if not (minutes > 0) or minutes != minutes or minutes == float("inf"):
            return 0.0
        return minutes * 60.0

    def _schedule_due(self, now: float) -> bool:
        if not self.config.interval_renew_enabled:
            return False
        interval = self._interval_seconds()
        if interval <= 0:
            return False
        return (now - self._schedule_anchor) >= interval

    def _schedule_event(self, now: float) -> LimitEvent:
        interval = self._interval_seconds()
        slot = int(now // interval) if interval > 0 else int(now)
        return LimitEvent(
            source="schedule",
            event_id=f"schedule:{slot}",
            session_id=None,
            error_type="schedule.interval",
            status_code=None,
            message=f"Scheduled WAN renewal every {self.config.interval_renew_minutes:g} minutes",
            timestamp_ms=None,
        )

    # -- helpers -----------------------------------------------------------

    @staticmethod
    def _event_key(ev: LimitEvent) -> tuple:
        return (ev.session_id, ev.error_type, ev.status_code)

    def _event_payload(self, ev: LimitEvent) -> dict:
        return {
            "source": ev.source,
            "event_id": ev.event_id,
            "session_id": ev.session_id,
            "error_type": ev.error_type,
            "status_code": ev.status_code,
            "message": sanitize_log_text(ev.message, self.secrets),
            "timestamp_ms": ev.timestamp_ms,
        }

    def _build_result(
        self,
        status: str,
        outcome: str | None,
        attempts: int,
        trigger: LimitEvent,
        last_res: dict | None,
        finished: float,
    ) -> dict:
        res = last_res or {}
        event = self._event_payload(trigger)
        success = outcome == "renewed_changed" or (
            outcome is not None and str(outcome).startswith("renewed_")
        )
        result = {
            "status": status,
            "outcome": outcome,
            "success": bool(success),
            "attempts": attempts,
            "event": event,
            "session_id": event.get("session_id"),
            "error_type": event.get("error_type"),
            "status_code": event.get("status_code"),
            "old_ip": res.get("old_ip"),
            "new_ip": res.get("new_ip"),
            "ip_changed": res.get("ip_changed"),
            "internet_connected": res.get("internet_connected"),
            "error_kind": res.get("error_kind"),
            "error": sanitize_log_text(res.get("error", "") or "", self.secrets),
            "finished_at": finished,
        }
        return result

    def _advance_watermarks(self) -> None:
        try:
            self._db_reader.advance_to_latest()
        except Exception:
            pass
        try:
            self._log_reader.advance_to_latest()
        except Exception:
            pass

    def _prune_dedup(self, now: float) -> None:
        window = self._dedup_window
        stale = [k for k, ts in self._dedup.items() if (now - ts) >= window]
        for k in stale:
            self._dedup.pop(k, None)

    def _set_state(self, state: str) -> None:
        with self._state_lock:
            self._state = state

    def _log(self, message: str) -> None:
        text = sanitize_log_text(str(message), self.secrets)
        logger = self._logger_fn or self._default_log
        try:
            logger(text)
        except Exception:
            pass

    @staticmethod
    def _default_log(message: str) -> None:
        try:
            path = get_watcher_log_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with path.open("a", encoding="utf-8") as fh:
                fh.write(f"[{stamp}] {message}\n")
        except Exception:
            pass

    def _log_event(self, result: dict) -> None:
        ev = result.get("event") or {}
        parts = [
            f"status={result.get('status')}",
            f"outcome={result.get('outcome')}",
            f"source={ev.get('source')}",
            f"session={ev.get('session_id')}",
            f"error_type={ev.get('error_type')}",
            f"status_code={ev.get('status_code')}",
            f"attempts={result.get('attempts')}",
            f"old_ip={result.get('old_ip')}",
            f"new_ip={result.get('new_ip')}",
            f"ip_changed={result.get('ip_changed')}",
            f"internet_connected={result.get('internet_connected')}",
            f"error_kind={result.get('error_kind')}",
        ]
        error_text = result.get("error") or ""
        if error_text:
            parts.append(f"error={error_text}")
        self._log(" ".join(parts))

    def _emit(self, result: dict) -> None:
        callback = self._on_event
        if callback is None:
            return
        try:
            callback(result)
        except Exception:
            try:
                self._log("on_event_callback_error")
            except Exception:
                pass
