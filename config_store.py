#!/usr/bin/env python3
"""GUI-free shared configuration and error-logging helpers (stdlib only).

Used by both the tray application and the headless ``watch-opencode`` CLI so
that CLI runs never import ``tkinter``/``PIL``/``pystray``.
"""

from __future__ import annotations

import ipaddress
import json
import math
import os
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

from opencode_watcher import (
    WatcherConfig,
    default_opencode_db_path,
    default_opencode_log_path,
    sanitize_log_text as _sanitize_log_text,
)

DEFAULT_CONFIG = {
    "ip": "192.168.1.1",
    "user": "admin",
    "password": "admin",
    "delay": 5.0,
    "port": 8000,
    "auto_start_api": False,
    "opencode_watch_enabled": True,
    "opencode_db_path": "",
    "opencode_log_path": "",
    "opencode_poll_interval": 2.0,
    "opencode_cooldown": 60.0,
    "opencode_max_retries": 1,
    "opencode_retry_delay": 5.0,
    "interval_renew_enabled": True,
    "interval_renew_minutes": 60.0,
}

_BOOL_TRUE = {"1", "true", "yes", "y", "on"}
_BOOL_FALSE = {"0", "false", "no", "n", "off"}


def sanitize_log_text(text: str, secrets=()) -> str:
    """Redact secret values and password fields (shared implementation)."""
    return _sanitize_log_text(text, secrets)


def get_config_path() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
        return base / "ZTEWanControl" / "config.json"
    return Path.home() / ".config" / "zte_wan_control" / "config.json"


def _parse_str(value, default: str, *, strip: bool = True) -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        return default
    text = value.strip() if strip else value
    return text if text else default


def _parse_secret(value, default: str) -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        return default
    return value


def _parse_bool(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in _BOOL_TRUE:
            return True
        if lowered in _BOOL_FALSE:
            return False
    return default


def _parse_float(value, default: float, *, minimum: float | None = None) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        if isinstance(value, str):
            number = float(value.strip().replace(",", "."))
        elif isinstance(value, (int, float)):
            number = float(value)
        else:
            return default
    except (TypeError, ValueError):
        return default
    if math.isnan(number) or math.isinf(number):
        return default
    if minimum is not None and number < minimum:
        number = float(minimum)
    return number


def _parse_int(value, default: int, *, minimum: int | None = None) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        if isinstance(value, int):
            number = value
        elif isinstance(value, float):
            if math.isnan(value) or math.isinf(value) or not value.is_integer():
                return default
            number = int(value)
        elif isinstance(value, str):
            stripped = value.strip()
            if stripped.isdigit() or (stripped.startswith("-") and stripped[1:].isdigit()):
                number = int(stripped)
            else:
                f = float(stripped.replace(",", "."))
                if math.isnan(f) or math.isinf(f) or not f.is_integer():
                    return default
                number = int(f)
        else:
            return default
    except (TypeError, ValueError):
        return default
    if minimum is not None and number < minimum:
        number = minimum
    return number


def _parse_port(value, default: int) -> int:
    port = _parse_int(value, default)
    if 1 <= port <= 65535:
        return port
    return default


def normalize_config_value(key: str, value, default):
    """Per-key safe parser; a corrupt value never affects other keys."""
    if key in ("ip", "user"):
        return _parse_str(value, default)
    if key == "password":
        return _parse_secret(value, default)
    if key == "delay":
        return _parse_float(value, default, minimum=0.0)
    if key == "port":
        return _parse_port(value, default)
    if key == "auto_start_api" or key == "opencode_watch_enabled" or key == "interval_renew_enabled":
        return _parse_bool(value, default)
    if key in ("opencode_db_path", "opencode_log_path"):
        if value is None:
            return default
        if not isinstance(value, str):
            return default
        return value.strip()
    if key == "opencode_poll_interval":
        return _parse_float(value, default, minimum=0.5)
    if key == "opencode_cooldown":
        return _parse_float(value, default, minimum=0.0)
    if key == "opencode_max_retries":
        return _parse_int(value, default, minimum=0)
    if key == "opencode_retry_delay":
        return _parse_float(value, default, minimum=0.0)
    if key == "interval_renew_minutes":
        return _parse_float(value, default, minimum=1.0)
    return value if value is not None else default


def load_config() -> dict:
    """Load config.json per key, falling back safely on corrupt values."""
    cfg = dict(DEFAULT_CONFIG)
    path = get_config_path()
    try:
        if not path.exists():
            return cfg
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return cfg
    if not isinstance(data, dict):
        return cfg
    for key, default_val in DEFAULT_CONFIG.items():
        if key not in data:
            continue
        try:
            cfg[key] = normalize_config_value(key, data[key], default_val)
        except Exception:
            cfg[key] = default_val
    return cfg


def save_config(cfg: dict) -> None:
    """Persist config with per-key normalization (all known keys kept)."""
    path = get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = {}
    for key, default_val in DEFAULT_CONFIG.items():
        value = cfg.get(key, default_val) if isinstance(cfg, dict) else default_val
        try:
            normalized[key] = normalize_config_value(key, value, default_val)
        except Exception:
            normalized[key] = default_val
    # Preserve unknown keys from legacy config files untouched.
    if isinstance(cfg, dict):
        for key, value in cfg.items():
            if key not in normalized:
                normalized[key] = value
    path.write_text(json.dumps(normalized, indent=2, ensure_ascii=False), encoding="utf-8")


# ---------------------------------------------------------------------------
# Public IP history (persisted beside config.json)
# ---------------------------------------------------------------------------

IP_HISTORY_LIMIT = 50
_ip_history_lock = threading.Lock()


def get_ip_history_path() -> Path:
    return get_config_path().parent / "ip_history.json"


def _valid_ipv4(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return str(ipaddress.IPv4Address(text))
    except ValueError:
        return None


def _normalize_history_entry(entry) -> dict | None:
    if not isinstance(entry, dict):
        return None
    ip = _valid_ipv4(entry.get("ip"))
    if not ip:
        return None
    first_seen = entry.get("first_seen")
    last_seen = entry.get("last_seen")
    source = entry.get("last_source")
    return {
        "ip": ip,
        "first_seen": first_seen if isinstance(first_seen, str) else "",
        "last_seen": last_seen if isinstance(last_seen, str) else "",
        "count": _parse_int(entry.get("count"), 1, minimum=1),
        "last_source": source if isinstance(source, str) else "",
    }


def load_ip_history() -> list[dict]:
    """Load the stored public IPv4 history (newest first); never raises."""
    path = get_ip_history_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(raw, list):
        return []
    history = []
    for item in raw[:IP_HISTORY_LIMIT]:
        normalized = _normalize_history_entry(item)
        if normalized is not None:
            history.append(normalized)
    return history


def record_ip_history(
    ip,
    *,
    source: str = "",
    when: float | None = None,
    limit: int = IP_HISTORY_LIMIT,
) -> list[dict]:
    """Record an observed public IPv4 address, deduplicating and capping the list."""
    valid = _valid_ipv4(ip)
    if not valid:
        return load_ip_history()
    try:
        ts = time.time() if when is None else float(when)
    except (TypeError, ValueError):
        ts = time.time()
    stamp = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")

    with _ip_history_lock:
        history = load_ip_history()
        existing = None
        rest: list[dict] = []
        for entry in history:
            if entry.get("ip") == valid and existing is None:
                existing = entry
            else:
                rest.append(entry)
        if existing is not None:
            entry = {
                "ip": valid,
                "first_seen": existing.get("first_seen") or stamp,
                "last_seen": stamp,
                "count": int(existing.get("count", 1)) + 1,
                "last_source": str(source or existing.get("last_source") or ""),
            }
        else:
            entry = {
                "ip": valid,
                "first_seen": stamp,
                "last_seen": stamp,
                "count": 1,
                "last_source": str(source or ""),
            }
        try:
            cap = max(1, int(limit))
        except (TypeError, ValueError):
            cap = IP_HISTORY_LIMIT
        new_history = ([entry] + rest)[:cap]
        try:
            path = get_ip_history_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(new_history, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError:
            pass
        return new_history


def log_error(context: str, secrets=()) -> None:
    """Append a timestamped, secret-redacted traceback to error.log."""
    try:
        log_path = get_config_path().parent / "error.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        entry = f"[{stamp}] {context}\n{traceback.format_exc()}\n"
        entry = sanitize_log_text(entry, secrets)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(entry)
    except Exception:
        pass


def _resolve_configured_path(raw_value: str, default_path: Path) -> Path:
    text = str(raw_value or "").strip()
    if not text:
        return default_path()
    return Path(os.path.expandvars(os.path.expanduser(text)))


def watcher_config_from_config(cfg: dict) -> WatcherConfig:
    """Build a WatcherConfig from the shared application config dict."""
    return WatcherConfig(
        db_path=_resolve_configured_path(cfg.get("opencode_db_path", ""), default_opencode_db_path),
        log_path=_resolve_configured_path(cfg.get("opencode_log_path", ""), default_opencode_log_path),
        enabled=bool(cfg.get("opencode_watch_enabled", True)),
        poll_interval=max(0.5, float(cfg.get("opencode_poll_interval", 2.0))),
        cooldown_seconds=max(0.0, float(cfg.get("opencode_cooldown", 60.0))),
        max_retries=max(0, int(cfg.get("opencode_max_retries", 1))),
        retry_delay_seconds=max(0.0, float(cfg.get("opencode_retry_delay", 5.0))),
        interval_renew_enabled=bool(cfg.get("interval_renew_enabled", True)),
        interval_renew_minutes=max(1.0, float(cfg.get("interval_renew_minutes", 60.0))),
    )
