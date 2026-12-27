#!/usr/bin/env python3
"""Windows System Tray application for ZTE WAN Control."""

from __future__ import annotations

import ctypes
import math
import os
import sys
import threading
from datetime import datetime
from http.server import HTTPServer
from pathlib import Path
import tkinter as tk
from tkinter import messagebox, ttk

from PIL import Image, ImageDraw, ImageTk
import pystray
from pystray import MenuItem as Item

from config_store import (
    DEFAULT_CONFIG,
    get_ip_history_path,
    load_config,
    load_ip_history,
    log_error,
    record_ip_history,
    sanitize_log_text,
    save_config,
    watcher_config_from_config,
)
from opencode_watcher import (
    OpenCodeLimitWatcher,
    acquire_watcher_mutex,
    release_watcher_mutex,
)
from zte_wan_control import (
    ZTEAPIHandler,
    get_public_ip,
    get_status,
    reconnect_wan,
    toggle_wan,
)

APP_NAME = "ZTE WAN Control"
RUN_REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_REG_VALUE = "ZTEWanControl"
MUTEX_NAME = "Local\\ZTEWanControlTrayMutex"
SHOW_EVENT_NAME = "Local\\ZTEWanControlShowEvent"
ERROR_ALREADY_EXISTS = 183
EVENT_MODIFY_STATE = 0x0002
WAIT_OBJECT_0 = 0x00000000

STATE_COLORS = {
    "ready": (34, 197, 94, 255),      # Green
    "busy": (245, 158, 11, 255),      # Amber
    "error": (239, 68, 68, 255),      # Red
}

_WATCHER_STATE_LABELS = {
    "stopped": "Kapalı",
    "watching": "İzliyor",
    "renewing": "Yenileniyor",
    "cooldown": "Beklemede",
    "fallback_log": "Log Yedek",
    "error": "Hata",
}


def format_duration_tr(seconds: float) -> str:
    """Format a remaining-time duration in Turkish (e.g. '27 dk 15 sn')."""
    try:
        total = int(math.ceil(float(seconds)))
    except (TypeError, ValueError):
        return "0 sn"
    if total < 0:
        total = 0
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours} sa {minutes:02d} dk"
    if minutes:
        return f"{minutes} dk {secs:02d} sn"
    return f"{secs} sn"


def format_history_line(entry: dict) -> str:
    """Compact one-line IP history entry for the control panel list."""
    if not isinstance(entry, dict):
        return ""
    ip = str(entry.get("ip") or "")
    raw_stamp = str(entry.get("last_seen") or entry.get("first_seen") or "")
    stamp = raw_stamp
    if raw_stamp:
        try:
            stamp = datetime.strptime(raw_stamp, "%Y-%m-%d %H:%M:%S").strftime("%d.%m %H:%M")
        except ValueError:
            stamp = raw_stamp
    if stamp:
        return f"{stamp}  {ip}"
    return ip


def format_history_detail(entry: dict) -> str:
    """Detailed one-line IP history entry for the log/history window."""
    if not isinstance(entry, dict):
        return ""
    ip = str(entry.get("ip") or "")
    first_seen = str(entry.get("first_seen") or "-")
    last_seen = str(entry.get("last_seen") or "-")
    try:
        count = int(entry.get("count") or 1)
    except (TypeError, ValueError):
        count = 1
    source = str(entry.get("last_source") or "-")
    return f"{ip}  |  ilk: {first_seen}  |  son: {last_seen}  |  {count} kez  |  {source}"


def read_recent_watcher_log(limit: int = 50) -> list[str]:
    """Return the most recent non-empty lines from the watcher event log."""
    try:
        import opencode_watcher as _ow

        path = Path(_ow.get_watcher_log_path())
        if not path.exists():
            return []
        lines = [
            line.rstrip("\r\n")
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
            if line.strip()
        ]
        try:
            count = max(1, int(limit))
        except (TypeError, ValueError):
            count = 50
        return lines[-count:]
    except Exception:
        return []


def enable_dpi_awareness() -> None:
    """Enable Per-Monitor DPI awareness safely across Windows 7/8/8.1/10/11."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def acquire_single_instance_mutex():
    """Return a Win32 mutex handle, or None if another instance is already running."""
    if sys.platform != "win32":
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        if not handle:
            return True
        if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return None
        return handle
    except Exception:
        return True


def release_mutex(handle) -> None:
    if sys.platform == "win32" and isinstance(handle, int) and handle:
        try:
            ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            pass


def signal_existing_instance() -> None:
    """Signal an already-running instance to show its control panel."""
    if sys.platform != "win32":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        ev = kernel32.OpenEventW(EVENT_MODIFY_STATE, False, SHOW_EVENT_NAME)
        if ev:
            kernel32.SetEvent(ev)
            kernel32.CloseHandle(ev)
    except Exception:
        pass


def create_show_event():
    """Create a Win32 auto-reset event for waking the control panel."""
    if sys.platform != "win32":
        return None
    try:
        return ctypes.windll.kernel32.CreateEventW(None, False, False, SHOW_EVENT_NAME)
    except Exception:
        return None


def ensure_stdio() -> None:
    """Redirect None stdout/stderr in windowed PyInstaller builds."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def get_startup_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --minimized'
    python_exe = Path(sys.executable)
    pythonw = python_exe.with_name("pythonw.exe")
    runner = pythonw if pythonw.exists() else python_exe
    script = Path(__file__).resolve()
    return f'"{runner}" "{script}" --minimized'


def is_startup_enabled() -> bool:
    if sys.platform != "win32":
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_KEY, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, RUN_REG_VALUE)
            return bool(val)
    except OSError:
        return False


def set_startup_enabled(enabled: bool) -> bool:
    if sys.platform != "win32":
        return False
    import winreg
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_REG_KEY) as key:
            if enabled:
                winreg.SetValueEx(key, RUN_REG_VALUE, 0, winreg.REG_SZ, get_startup_command())
            else:
                try:
                    winreg.DeleteValue(key, RUN_REG_VALUE)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False


def create_tray_image(state: str = "ready", size: int = 64) -> Image.Image:
    """Create a crisp dynamic tray icon image for the given state."""
    accent = STATE_COLORS.get(state, STATE_COLORS["ready"])
    scale = 2
    s = size * scale
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    margin = int(s * 0.06)
    radius = int(s * 0.24)
    draw.rounded_rectangle(
        [margin, margin, s - margin, s - margin],
        radius=radius,
        fill=(18, 24, 38, 255),
        outline=(56, 72, 102, 255),
        width=max(2, int(s * 0.04)),
    )

    pad = int(s * 0.22)
    stroke = max(3, int(s * 0.095))
    draw.arc([pad, pad, s - pad, s - pad], start=35, end=205, fill=accent, width=stroke)
    draw.arc([pad, pad, s - pad, s - pad], start=215, end=25, fill=(56, 189, 248, 255), width=stroke)

    dot_r = int(s * 0.14)
    cx = cy = s // 2
    draw.ellipse([cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r], fill=accent)

    return img.resize((size, size), Image.Resampling.LANCZOS)


def copy_to_clipboard(text: str) -> bool:
    """Copy text to Windows clipboard cleanly using Win32 API."""
    if not text:
        return False
    if sys.platform == "win32":
        try:
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            GMEM_MOVEABLE = 0x0002
            CF_UNICODETEXT = 13

            data = text.encode("utf-16-le") + b"\x00\x00"
            h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
            if h_mem:
                ptr = kernel32.GlobalLock(h_mem)
                if ptr:
                    ctypes.memmove(ptr, data, len(data))
                    kernel32.GlobalUnlock(h_mem)
                    if user32.OpenClipboard(None):
                        user32.EmptyClipboard()
                        user32.SetClipboardData(CF_UNICODETEXT, h_mem)
                        user32.CloseClipboard()
                        return True
                kernel32.GlobalFree(h_mem)
        except Exception:
            pass
    return False


def parse_settings_fields(
    delay_text: str,
    port_text: str,
    cooldown_text: str,
    max_retries_text: str,
    poll_text: str,
    retry_delay_text: str,
    interval_minutes_text: str = "60",
) -> dict:
    """Validate numeric Settings entries; return parsed values or raise ValueError(message)."""
    try:
        delay_val = float(str(delay_text).strip().replace(",", "."))
        if not math.isfinite(delay_val) or delay_val < 0:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("Bekleme süresi 0 veya daha büyük bir sayı olmalıdır.")

    try:
        port_val = int(str(port_text).strip())
        if not (1 <= port_val <= 65535):
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("Port 1 ile 65535 arasında bir tam sayı olmalıdır.")

    try:
        cooldown_val = float(str(cooldown_text).strip().replace(",", "."))
        if not math.isfinite(cooldown_val) or cooldown_val < 0:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("OpenCode bekleme süresi 0 veya daha büyük bir sayı olmalıdır.")

    try:
        raw_retries = str(max_retries_text).strip()
        if not (
            raw_retries.isdigit()
            or (raw_retries.startswith("-") and raw_retries[1:].isdigit())
        ):
            raise ValueError
        max_retries_val = int(raw_retries)
        if max_retries_val < 0:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("Maksimum deneme sayısı 0 veya daha büyük bir tam sayı olmalıdır.")

    try:
        poll_val = float(str(poll_text).strip().replace(",", "."))
        if not math.isfinite(poll_val) or poll_val < 0.5:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("Yoklama aralığı en az 0,5 saniye olmalıdır.")

    try:
        retry_delay_val = float(str(retry_delay_text).strip().replace(",", "."))
        if not math.isfinite(retry_delay_val) or retry_delay_val < 0:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("Yeniden deneme gecikmesi 0 veya daha büyük bir sayı olmalıdır.")

    try:
        interval_val = float(str(interval_minutes_text).strip().replace(",", "."))
        if not math.isfinite(interval_val) or interval_val < 1.0:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("IP yenileme aralığı en az 1 dakika olmalıdır.")

    return {
        "delay": delay_val,
        "port": port_val,
        "cooldown": cooldown_val,
        "max_retries": max_retries_val,
        "poll_interval": poll_val,
        "retry_delay": retry_delay_val,
        "interval_minutes": interval_val,
    }


class TrayController:
    def __init__(self, start_minimized: bool = False) -> None:
        self.start_minimized = start_minimized
        self.config = load_config()
        self.public_ip: str = "Bilinmiyor"
        self.wan_status: str = "Bilinmiyor"
        self.busy: bool = False
        self._op_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._api_server: HTTPServer | None = None
        self._api_thread: threading.Thread | None = None
        self._api_lock = threading.Lock()
        self._settings_win: tk.Toplevel | None = None
        self._log_win: tk.Toplevel | None = None
        self._log_text = None
        self._history_list = None
        self._history_signature = None
        self._watcher: OpenCodeLimitWatcher | None = None
        self._watcher_lock = threading.Lock()
        self._watcher_mutex_held = False

        self._icons = {state: create_tray_image(state) for state in STATE_COLORS}
        self.icon = pystray.Icon(
            "zte_wan_control",
            self._icons["ready"],
            self._build_tooltip(),
            menu=self._build_menu(),
        )

        # Build the Control Panel on the main thread (Tkinter requires main thread on Windows)
        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.resizable(False, False)
        self.root.protocol("WM_DELETE_WINDOW", self.hide_panel)

        try:
            self._tk_icon = ImageTk.PhotoImage(self._icons["ready"])
            self.root.iconphoto(True, self._tk_icon)
        except Exception:
            self._tk_icon = None

        self._build_control_panel()

        if self.start_minimized:
            self.root.withdraw()
        else:
            self.show_panel()

        self.root.after(500, self._poll_ui)

    def _build_control_panel(self) -> None:
        frame = ttk.Frame(self.root, padding=16)
        frame.grid(row=0, column=0, sticky="nsew")

        self._ip_var = tk.StringVar(value=f"Dış IP: {self.public_ip}")
        self._wan_var = tk.StringVar(value=f"WAN Durumu: {self._translate_wan_status(self.wan_status)}")
        self._state_var = tk.StringVar(value="Durum: Hazır")
        self._watcher_var = tk.StringVar(
            value=f"OpenCode İzleyici: {self._watcher_state_label()}"
        )
        self._next_renew_var = tk.StringVar(value=self._next_renew_text())

        ttk.Label(frame, text=APP_NAME, font=("Segoe UI", 12, "bold")).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 8)
        )
        ttk.Label(frame, textvariable=self._ip_var, font=("Segoe UI", 10)).grid(
            row=1, column=0, columnspan=2, sticky="w", pady=2
        )
        ttk.Label(frame, textvariable=self._wan_var, font=("Segoe UI", 10)).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=2
        )
        ttk.Label(frame, textvariable=self._state_var, foreground="#555555").grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(2, 2)
        )
        ttk.Label(frame, textvariable=self._watcher_var, font=("Segoe UI", 10)).grid(
            row=4, column=0, columnspan=2, sticky="w", pady=(0, 2)
        )
        ttk.Label(frame, textvariable=self._next_renew_var, font=("Segoe UI", 10)).grid(
            row=5, column=0, columnspan=2, sticky="w", pady=(0, 2)
        )

        self._watcher_btn = ttk.Button(
            frame,
            text=self._watcher_button_text(),
            command=self.on_toggle_opencode_watcher,
        )
        self._watcher_btn.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(0, 10))

        self._reconnect_btn = ttk.Button(
            frame,
            text="IP Değiştir (Yeniden Bağlan)",
            command=self.on_reconnect,
        )
        self._reconnect_btn.grid(row=7, column=0, columnspan=2, sticky="ew", pady=(0, 8), ipady=4)

        row_btns1 = ttk.Frame(frame)
        row_btns1.grid(row=8, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        ttk.Button(row_btns1, text="IP Kopyala", command=self.on_copy_ip, width=16).pack(side="left", padx=(0, 6))
        ttk.Button(row_btns1, text="Yenile", command=self.on_refresh, width=16).pack(side="left")

        row_btns2 = ttk.Frame(frame)
        row_btns2.grid(row=9, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        ttk.Button(row_btns2, text="İnterneti Aç", command=self.on_enable, width=16).pack(side="left", padx=(0, 6))
        ttk.Button(row_btns2, text="İnterneti Kapat", command=self.on_disable, width=16).pack(side="left")

        row_btns3 = ttk.Frame(frame)
        row_btns3.grid(row=10, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        ttk.Button(row_btns3, text="Ayarlar...", command=self.on_open_settings, width=16).pack(side="left", padx=(0, 6))
        ttk.Button(row_btns3, text="Tepsiye Gizle", command=self.hide_panel, width=16).pack(side="left")

        row_btns4 = ttk.Frame(frame)
        row_btns4.grid(row=11, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        ttk.Button(row_btns4, text="Kayıtları Göster", command=self.on_show_logs, width=16).pack(side="left", padx=(0, 6))

        ttk.Label(frame, text="Geçmiş IP Adresleri:", font=("Segoe UI", 9, "bold")).grid(
            row=12, column=0, columnspan=2, sticky="w", pady=(0, 2)
        )
        self._history_list = tk.Listbox(
            frame,
            height=5,
            width=44,
            font=("Consolas", 9),
            activestyle="none",
            exportselection=False,
        )
        self._history_list.grid(row=13, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        self._refresh_history_list(force=True)

        ttk.Label(
            frame,
            text="Pencereyi kapattığınızda uygulama sağ alt sistem tepsisinde çalışmaya devam eder.",
            font=("Segoe UI", 8),
            foreground="#666666",
            wraplength=260,
        ).grid(row=14, column=0, columnspan=2, sticky="w")

        self.root.update_idletasks()
        w = self.root.winfo_width()
        h = self.root.winfo_height()
        x = (self.root.winfo_screenwidth() - w) // 2
        y = (self.root.winfo_screenheight() - h) // 2
        self.root.geometry(f"+{x}+{y}")

    def _poll_ui(self) -> None:
        if self._stop_event.is_set():
            return
        try:
            self._ip_var.set(f"Dış IP: {self.public_ip}")
            self._wan_var.set(f"WAN Durumu: {self._translate_wan_status(self.wan_status)}")
            if self.busy:
                self._state_var.set("Durum: İşlem yapılıyor...")
                self._reconnect_btn.state(["disabled"])
            else:
                self._state_var.set("Durum: Hazır")
                self._reconnect_btn.state(["!disabled"])
            watcher_var = getattr(self, "_watcher_var", None)
            if watcher_var is not None:
                watcher_var.set(f"OpenCode İzleyici: {self._watcher_state_label()}")
            next_var = getattr(self, "_next_renew_var", None)
            if next_var is not None:
                next_var.set(self._next_renew_text())
            self._refresh_history_list()
            watcher_btn = getattr(self, "_watcher_btn", None)
            if watcher_btn is not None:
                watcher_btn.configure(text=self._watcher_button_text())
        except Exception:
            pass
        self.root.after(500, self._poll_ui)

    def show_panel(self) -> None:
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.attributes("-topmost", True)
            self.root.after(200, lambda: self.root.attributes("-topmost", False))
            self.root.focus_force()
        except Exception:
            pass

    def hide_panel(self) -> None:
        try:
            self.root.withdraw()
        except Exception:
            pass

    def _translate_wan_status(self, status: str) -> str:
        mapping = {
            "Enabled": "Açık",
            "Disabled": "Kapalı",
            "Error": "Hata",
            "Error (SessionTimeout)": "Oturum Zaman Aşımı",
            "Unknown": "Bilinmiyor",
        }
        return mapping.get(status, status)

    def _build_tooltip(self) -> str:
        status_tr = self._translate_wan_status(self.wan_status)
        if self.busy:
            tip = f"{APP_NAME} - İşlem yapılıyor..."
        else:
            tip = (
                f"{APP_NAME} | IP: {self.public_ip} | WAN: {status_tr}"
                f" | {self._next_renew_short_text()}"
            )
        return tip[:127]

    def _refresh_ui(self, state: str | None = None) -> None:
        try:
            if state and state in self._icons:
                self.icon.icon = self._icons[state]
            self.icon.title = self._build_tooltip()
            self.icon.update_menu()
        except Exception:
            pass

    def _notify(self, title: str, message: str) -> None:
        secrets = self._watcher_secrets()
        safe_title = sanitize_log_text(str(title), secrets)
        safe_message = sanitize_log_text(str(message), secrets)
        try:
            self.icon.notify(safe_message, safe_title)
        except Exception:
            pass

    def _build_menu(self):
        return pystray.Menu(
            Item(lambda item: f"IP: {self.public_ip}", None, enabled=False),
            Item(lambda item: f"WAN Durumu: {self._translate_wan_status(self.wan_status)}", None, enabled=False),
            Item(lambda item: self._next_renew_text(), None, enabled=False),
            pystray.Menu.SEPARATOR,
            Item("Kontrol Panelini Aç", self.on_open_panel),
            Item("Kayıtları Göster", self.on_show_logs),
            Item("IP Değiştir (Yeniden Bağlan)", self.on_reconnect, default=True),
            Item("Güncel IP'yi Kopyala", self.on_copy_ip),
            Item("Durumu ve IP'yi Yenile", self.on_refresh),
            pystray.Menu.SEPARATOR,
            Item("İnterneti Aç (WAN Enable)", self.on_enable),
            Item("İnterneti Kapat (WAN Disable)", self.on_disable),
            pystray.Menu.SEPARATOR,
            Item(
                lambda item: f"Yerel API Sunucusu (Port {self.config.get('port', 8000)})",
                self.on_toggle_api,
                checked=lambda item: self.is_api_running(),
            ),
            Item(
                lambda item: f"OpenCode Limit İzleyici ({self._watcher_state_label()})",
                self.on_toggle_opencode_watcher,
                checked=lambda item: self.is_watcher_running(),
            ),
            Item("Ayarlar...", self.on_open_settings),
            Item(
                "Windows ile Başlat",
                self.on_toggle_startup,
                checked=lambda item: is_startup_enabled(),
            ),
            pystray.Menu.SEPARATOR,
            Item("Çıkış", self.on_exit),
        )

    def _run_exclusive(self, fn) -> None:
        def worker():
            if not self._op_lock.acquire(blocking=False):
                self._notify(APP_NAME, "Zaten devam eden bir işlem var, lütfen bekleyin.")
                return
            self.busy = True
            self._refresh_ui("busy")
            try:
                fn()
            except Exception:
                log_error("Background operation failed", secrets=self._watcher_secrets())
            finally:
                self.busy = False
                self._op_lock.release()
                self._refresh_ui()

        threading.Thread(target=worker, daemon=True).start()

    def on_reconnect(self, icon=None, item=None) -> None:
        def task():
            cfg = self.config
            self._notify(APP_NAME, "IP değiştirme başlatıldı, bağlantı yenileniyor...")
            res = reconnect_wan(
                cfg["ip"],
                cfg["user"],
                cfg["password"],
                float(cfg["delay"]),
                quiet=True,
            )
            if res.get("success"):
                old_ip = res.get("old_ip") or "?"
                new_ip = res.get("new_ip")
                if new_ip:
                    self.public_ip = new_ip
                    self._remember_ip(new_ip, "manual")
                self.wan_status = "Enabled" if res.get("internet_connected") else "Unknown"
                self._refresh_ui("ready" if res.get("internet_connected") else "error")
                if new_ip and old_ip != new_ip:
                    self._notify("IP Değiştirildi", f"{old_ip} -> {new_ip}")
                elif new_ip:
                    self._notify("Yeniden Bağlanıldı", f"IP değişmedi: {new_ip}")
                else:
                    self._notify("Yeniden Bağlanıldı", "Bağlantı yenilendi ancak yeni IP okunamadı.")
            else:
                self.wan_status = "Error"
                self._refresh_ui("error")
                err = res.get("error", "Bilinmeyen hata")
                self._notify("IP Değiştirme Başarısız", f"Hata: {err}")

        self._run_exclusive(task)

    def on_copy_ip(self, icon=None, item=None) -> None:
        if self.public_ip and self.public_ip != "Bilinmiyor":
            if copy_to_clipboard(self.public_ip):
                self._notify("IP Kopyalandı", f"Panoya kopyalandı: {self.public_ip}")
            else:
                self._notify("Hata", "IP panoya kopyalanamadı.")
        else:
            self._notify(APP_NAME, "Henüz geçerli bir IP adresi alınmadı.")

    def on_refresh(self, icon=None, item=None) -> None:
        def task():
            cfg = self.config
            ip_addr = get_public_ip(quiet=True)
            if ip_addr:
                self.public_ip = ip_addr
                self._remember_ip(ip_addr, "refresh")
            status = get_status(cfg["ip"], cfg["user"], cfg["password"], quiet=True)
            self.wan_status = status
            if status == "Enabled":
                self._refresh_ui("ready")
            elif status == "Disabled":
                self._refresh_ui("error")
            else:
                self._refresh_ui("ready" if ip_addr else "error")

        self._run_exclusive(task)

    def on_enable(self, icon=None, item=None) -> None:
        def task():
            cfg = self.config
            ok = toggle_wan(cfg["ip"], cfg["user"], cfg["password"], enable=True, quiet=True)
            if ok:
                self.wan_status = "Enabled"
                ip_addr = get_public_ip(quiet=True)
                if ip_addr:
                    self.public_ip = ip_addr
                    self._remember_ip(ip_addr, "enable")
                self._refresh_ui("ready")
                self._notify(APP_NAME, "WAN bağlantısı açıldı.")
            else:
                self.wan_status = "Error"
                self._refresh_ui("error")
                self._notify(APP_NAME, "WAN bağlantısı açılamadı.")

        self._run_exclusive(task)

    def on_disable(self, icon=None, item=None) -> None:
        def task():
            cfg = self.config
            ok = toggle_wan(cfg["ip"], cfg["user"], cfg["password"], enable=False, quiet=True)
            if ok:
                self.wan_status = "Disabled"
                self._refresh_ui("error")
                self._notify(APP_NAME, "WAN bağlantısı kapatıldı.")
            else:
                self._refresh_ui("error")
                self._notify(APP_NAME, "WAN bağlantısı kapatılamadı.")

        self._run_exclusive(task)

    def is_api_running(self) -> bool:
        with self._api_lock:
            return self._api_server is not None

    def start_api_server(self, notify_user: bool = True) -> bool:
        with self._api_lock:
            if self._api_server is not None:
                return True
            port = int(self.config.get("port", 8000))
            try:
                httpd = HTTPServer(("127.0.0.1", port), ZTEAPIHandler)
            except OSError as exc:
                if notify_user:
                    self._notify("API Sunucusu Hatası", f"Port {port} açılamadı: {exc}")
                return False

            httpd.zte_ip = self.config["ip"]
            httpd.zte_user = self.config["user"]
            httpd.zte_password = self.config["password"]
            httpd.zte_delay = float(self.config["delay"])
            httpd.op_lock = self._op_lock
            httpd.on_reconnect_result = self._on_api_reconnect_result
            self._api_server = httpd
            self._api_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            self._api_thread.start()

        self._refresh_ui()
        if notify_user:
            self._notify("API Sunucusu Başlatıldı", f"http://127.0.0.1:{port}/reconnect")
        return True

    def stop_api_server(self, notify_user: bool = True) -> None:
        with self._api_lock:
            httpd = self._api_server
            self._api_server = None
            self._api_thread = None
        if httpd is not None:
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:
                pass
            self._refresh_ui()
            if notify_user:
                self._notify("API Sunucusu Durduruldu", "Yerel API sunucusu kapatıldı.")

    def on_toggle_api(self, icon=None, item=None) -> None:
        if self.is_api_running():
            self.stop_api_server(notify_user=True)
        else:
            self.start_api_server(notify_user=True)

    def on_toggle_startup(self, icon=None, item=None) -> None:
        current = is_startup_enabled()
        set_startup_enabled(not current)
        self._refresh_ui()

    def on_open_panel(self, icon=None, item=None) -> None:
        if not self._stop_event.is_set():
            try:
                self.root.after(0, self.show_panel)
            except Exception:
                pass

    def on_open_settings(self, icon=None, item=None) -> None:
        if not self._stop_event.is_set():
            try:
                self.root.after(0, self._open_settings_toplevel)
            except Exception:
                pass

    def _open_settings_toplevel(self) -> None:
        if self._settings_win is not None:
            try:
                if self._settings_win.winfo_exists():
                    self._settings_win.deiconify()
                    self._settings_win.lift()
                    self._settings_win.focus_force()
                    return
            except Exception:
                pass

        win = tk.Toplevel(self.root)
        self._settings_win = win
        win.title(f"{APP_NAME} - Ayarlar")
        win.resizable(False, False)
        win.attributes("-topmost", True)

        frame = ttk.Frame(win, padding=16)
        frame.grid(row=0, column=0, sticky="nsew")

        ip_var = tk.StringVar(value=str(self.config.get("ip", DEFAULT_CONFIG["ip"])))
        user_var = tk.StringVar(value=str(self.config.get("user", DEFAULT_CONFIG["user"])))
        pass_var = tk.StringVar(value=str(self.config.get("password", DEFAULT_CONFIG["password"])))
        delay_var = tk.StringVar(value=str(self.config.get("delay", DEFAULT_CONFIG["delay"])))
        port_var = tk.StringVar(value=str(self.config.get("port", DEFAULT_CONFIG["port"])))
        db_path_var = tk.StringVar(value=str(self.config.get("opencode_db_path", "") or ""))
        log_path_var = tk.StringVar(value=str(self.config.get("opencode_log_path", "") or ""))
        cooldown_var = tk.StringVar(
            value=str(self.config.get("opencode_cooldown", DEFAULT_CONFIG["opencode_cooldown"]))
        )
        max_retries_var = tk.StringVar(
            value=str(self.config.get("opencode_max_retries", DEFAULT_CONFIG["opencode_max_retries"]))
        )
        poll_var = tk.StringVar(
            value=str(self.config.get("opencode_poll_interval", DEFAULT_CONFIG["opencode_poll_interval"]))
        )
        retry_delay_var = tk.StringVar(
            value=str(self.config.get("opencode_retry_delay", DEFAULT_CONFIG["opencode_retry_delay"]))
        )
        watch_enabled_var = tk.BooleanVar(
            value=bool(self.config.get("opencode_watch_enabled", True))
        )
        interval_enabled_var = tk.BooleanVar(
            value=bool(self.config.get("interval_renew_enabled", True))
        )
        interval_minutes_var = tk.StringVar(
            value=str(
                self.config.get(
                    "interval_renew_minutes", DEFAULT_CONFIG["interval_renew_minutes"]
                )
            )
        )
        api_auto_var = tk.BooleanVar(value=bool(self.config.get("auto_start_api", False)))
        startup_var = tk.BooleanVar(value=is_startup_enabled())

        fields = [
            ("Modem IP Adresi:", ip_var, False),
            ("Kullanıcı Adı:", user_var, False),
            ("Şifre:", pass_var, True),
            ("Bekleme Süresi (sn):", delay_var, False),
            ("Yerel API Portu:", port_var, False),
            ("OpenCode DB Yolu (isteğe bağlı):", db_path_var, False),
            ("OpenCode Log Yolu (isteğe bağlı):", log_path_var, False),
            ("OpenCode Cooldown (sn):", cooldown_var, False),
            ("OpenCode Maks. Deneme:", max_retries_var, False),
            ("OpenCode Yoklama Aralığı (sn):", poll_var, False),
            ("OpenCode Yeniden Deneme Gecikmesi (sn):", retry_delay_var, False),
            ("Otomatik IP Yenileme Aralığı (dk):", interval_minutes_var, False),
        ]

        for idx, (label_text, var, is_secret) in enumerate(fields):
            ttk.Label(frame, text=label_text).grid(row=idx, column=0, sticky="w", pady=4, padx=(0, 12))
            entry = ttk.Entry(frame, textvariable=var, width=36, show="*" if is_secret else "")
            entry.grid(row=idx, column=1, sticky="ew", pady=4)

        row_idx = len(fields)
        ttk.Checkbutton(frame, text="Açılışta Yerel API Sunucusunu Başlat", variable=api_auto_var).grid(
            row=row_idx, column=0, columnspan=2, sticky="w", pady=(8, 2)
        )
        ttk.Checkbutton(frame, text="OpenCode Limit İzleyiciyi Başlat", variable=watch_enabled_var).grid(
            row=row_idx + 1, column=0, columnspan=2, sticky="w", pady=(2, 2)
        )
        ttk.Checkbutton(
            frame,
            text="Saatlik Otomatik IP Yenilemeyi Etkinleştir",
            variable=interval_enabled_var,
        ).grid(row=row_idx + 2, column=0, columnspan=2, sticky="w", pady=(2, 2))
        ttk.Checkbutton(frame, text="Windows Başlangıcında Otomatik Çalıştır", variable=startup_var).grid(
            row=row_idx + 3, column=0, columnspan=2, sticky="w", pady=(2, 10)
        )

        def on_close():
            self._settings_win = None
            win.destroy()

        def on_save():
            try:
                vals = parse_settings_fields(
                    delay_var.get(),
                    port_var.get(),
                    cooldown_var.get(),
                    max_retries_var.get(),
                    poll_var.get(),
                    retry_delay_var.get(),
                    interval_minutes_var.get(),
                )
            except ValueError as exc:
                messagebox.showerror("Geçersiz Değer", str(exc), parent=win)
                return

            new_cfg = {
                "ip": ip_var.get().strip() or DEFAULT_CONFIG["ip"],
                "user": user_var.get().strip() or DEFAULT_CONFIG["user"],
                "password": pass_var.get(),
                "delay": vals["delay"],
                "port": vals["port"],
                "auto_start_api": bool(api_auto_var.get()),
                "opencode_watch_enabled": bool(watch_enabled_var.get()),
                "opencode_db_path": db_path_var.get().strip(),
                "opencode_log_path": log_path_var.get().strip(),
                "opencode_poll_interval": vals["poll_interval"],
                "opencode_cooldown": vals["cooldown"],
                "opencode_max_retries": vals["max_retries"],
                "opencode_retry_delay": vals["retry_delay"],
                "interval_renew_enabled": bool(interval_enabled_var.get()),
                "interval_renew_minutes": vals["interval_minutes"],
            }
            try:
                self.apply_settings(new_cfg)
                set_startup_enabled(bool(startup_var.get()))
            except Exception:
                secrets = self._watcher_secrets()
                new_password = new_cfg.get("password")
                if isinstance(new_password, str) and new_password and new_password not in secrets:
                    secrets = secrets + (new_password,)
                log_error("Failed to apply settings", secrets=secrets)
                messagebox.showerror(
                    "Hata",
                    "Ayarlar kaydedilemedi. Ayrıntılar error.log dosyasında.",
                    parent=win,
                )
                return

            self._notify(APP_NAME, "Ayarlar kaydedildi.")
            on_close()

        win.protocol("WM_DELETE_WINDOW", on_close)

        btn_frame = ttk.Frame(frame)
        btn_frame.grid(row=row_idx + 4, column=0, columnspan=2, sticky="e", pady=(4, 0))
        ttk.Button(btn_frame, text="İptal", command=on_close).pack(side="right", padx=(6, 0))
        ttk.Button(btn_frame, text="Kaydet", command=on_save).pack(side="right")

        win.update_idletasks()
        w = win.winfo_width()
        h = win.winfo_height()
        x = (win.winfo_screenwidth() - w) // 2
        y = (win.winfo_screenheight() - h) // 2
        win.geometry(f"+{x}+{y}")

    # -- OpenCode limit watcher -------------------------------------------

    def _on_api_reconnect_result(self, result: dict) -> None:
        if not isinstance(result, dict):
            return
        try:
            if result.get("success"):
                new_ip = result.get("new_ip")
                if isinstance(new_ip, str) and new_ip:
                    self.public_ip = new_ip
                    self._remember_ip(new_ip, "api")
                if result.get("internet_connected") is False:
                    self.wan_status = "Unknown"
                else:
                    self.wan_status = "Enabled"
            else:
                self.wan_status = "Error"
            try:
                self.root.after(0, lambda: self._refresh_ui())
            except Exception:
                pass
        except Exception:
            pass

    def _watcher_secrets(self) -> tuple[str, ...]:
        cfg = getattr(self, "config", None)
        if not isinstance(cfg, dict):
            return ()
        password = cfg.get("password")
        if isinstance(password, str) and password:
            return (password,)
        return ()

    def _watcher_snapshot(self) -> dict | None:
        watcher = getattr(self, "_watcher", None)
        if watcher is None:
            return None
        try:
            snap = watcher.snapshot()
        except Exception:
            return None
        return snap if isinstance(snap, dict) else None

    def _next_renew_text(self) -> str:
        snap = self._watcher_snapshot()
        if snap is None or not self.is_watcher_running() or snap.get("state") == "stopped":
            return "Sonraki otomatik yenileme: İzleyici kapalı"
        state = snap.get("state")
        if state == "renewing":
            return "Sonraki otomatik yenileme: Yenileme sürüyor..."
        if snap.get("interval_renew_enabled") is False:
            return "Sonraki otomatik yenileme: Kapalı"
        value = snap.get("next_renew_in")
        if value is None:
            return "Sonraki otomatik yenileme: Hesaplanıyor"
        try:
            remaining = max(0.0, float(value))
        except (TypeError, ValueError):
            return "Sonraki otomatik yenileme: Hesaplanıyor"
        return f"Sonraki otomatik yenileme: {format_duration_tr(remaining)}"

    def _next_renew_short_text(self) -> str:
        full = self._next_renew_text()
        prefix = "Sonraki otomatik yenileme: "
        if full.startswith(prefix):
            return "Sonraki: " + full[len(prefix):]
        return full

    def _remember_ip(self, ip, source: str = "") -> None:
        if not isinstance(ip, str) or not ip.strip() or ip.strip() == "Bilinmiyor":
            return
        try:
            record_ip_history(ip, source=source)
        except Exception:
            pass

    def _refresh_history_list(self, force: bool = False) -> None:
        listbox = getattr(self, "_history_list", None)
        if listbox is None:
            return
        try:
            history = load_ip_history()
        except Exception:
            history = []
        signature = tuple(
            (e.get("ip"), e.get("last_seen"), e.get("count")) for e in history
        )
        if not force and signature == getattr(self, "_history_signature", None):
            return
        self._history_signature = signature
        try:
            listbox.delete(0, "end")
            if not history:
                listbox.insert("end", "Henüz kayıt yok")
            else:
                for entry in history[:10]:
                    listbox.insert("end", format_history_line(entry))
        except Exception:
            pass

    def on_show_logs(self, icon=None, item=None) -> None:
        if not self._stop_event.is_set():
            try:
                self.root.after(0, self._open_log_window)
            except Exception:
                pass

    def _open_log_window(self) -> None:
        existing = getattr(self, "_log_win", None)
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.deiconify()
                    existing.lift()
                    existing.focus_force()
                    self._refresh_log_window()
                    return
            except Exception:
                pass

        win = tk.Toplevel(self.root)
        self._log_win = win
        win.title(f"{APP_NAME} - Kayıtlar ve IP Geçmişi")
        win.geometry("780x440")

        frame = ttk.Frame(win, padding=12)
        frame.pack(fill="both", expand=True)

        btn_frame = ttk.Frame(frame)
        btn_frame.pack(side="bottom", fill="x", pady=(8, 0))

        text = tk.Text(frame, wrap="word", font=("Consolas", 9), state="disabled")
        text.pack(side="top", fill="both", expand=True)
        self._log_text = text

        def on_close():
            self._log_win = None
            self._log_text = None
            win.destroy()

        ttk.Button(btn_frame, text="Yenile", command=self._refresh_log_window).pack(side="left")
        ttk.Button(btn_frame, text="IP Geçmişini Temizle", command=self.on_clear_ip_history).pack(
            side="left", padx=(8, 0)
        )
        ttk.Button(btn_frame, text="Kapat", command=on_close).pack(side="right")
        win.protocol("WM_DELETE_WINDOW", on_close)

        self._refresh_log_window()

    def _refresh_log_window(self) -> None:
        text = getattr(self, "_log_text", None)
        if text is None:
            return
        secrets = self._watcher_secrets()
        try:
            history = load_ip_history()
        except Exception:
            history = []
        history_lines = [
            sanitize_log_text(format_history_detail(entry), secrets)
            for entry in history
        ]
        if not history_lines:
            history_lines = ["Henüz kayıtlı IP adresi yok."]
        log_lines = [
            sanitize_log_text(line, secrets) for line in read_recent_watcher_log(50)
        ]
        if not log_lines:
            log_lines = ["Henüz izleyici kaydı yok."]
        content = (
            "=== GEÇMİŞ IP ADRESLERİ ===\n"
            + "\n".join(history_lines)
            + "\n\n=== SON İZLEYİCİ KAYITLARI ===\n"
            + "\n".join(log_lines)
        )
        try:
            text.configure(state="normal")
            text.delete("1.0", "end")
            text.insert("end", content)
            text.configure(state="disabled")
            text.see("end")
        except Exception:
            pass

    def on_clear_ip_history(self) -> None:
        try:
            path = get_ip_history_path()
            if path.exists():
                path.unlink()
        except Exception:
            pass
        self._history_signature = None
        self._refresh_history_list(force=True)
        self._refresh_log_window()

    def _watcher_state_key(self) -> str:
        snap = self._watcher_snapshot()
        if snap is None:
            return "stopped"
        state = snap.get("state")
        if state in _WATCHER_STATE_LABELS:
            return state
        return "stopped"

    def _watcher_state_label(self) -> str:
        return _WATCHER_STATE_LABELS.get(self._watcher_state_key(), "Kapalı")

    def _watcher_button_text(self) -> str:
        return "İzleyiciyi Kapat" if self.is_watcher_running() else "İzleyiciyi Aç"

    def is_watcher_running(self) -> bool:
        watcher = getattr(self, "_watcher", None)
        if watcher is None:
            return False
        try:
            return bool(watcher.is_running())
        except Exception:
            return False

    def start_opencode_watcher(self) -> bool:
        """Start the in-process watcher with the shared op lock and mutex guard."""
        started = False
        with self._watcher_lock:
            existing = self._watcher
            if existing is not None:
                try:
                    if existing.is_running():
                        return True
                except Exception:
                    pass
                try:
                    existing.stop()
                except Exception:
                    pass
                self._watcher = None

            cfg_snapshot = dict(self.config)
            password = cfg_snapshot.get("password")
            secrets = (password,) if isinstance(password, str) and password else ()

            if not self._watcher_mutex_held:
                try:
                    acquired = acquire_watcher_mutex()
                except Exception:
                    acquired = False
                if not acquired:
                    self._notify(
                        "OpenCode İzleyici",
                        "Başka bir OpenCode izleyicisi zaten çalışıyor.",
                    )
                    return False
                self._watcher_mutex_held = True

            def reconnect_fn():
                return reconnect_wan(
                    cfg_snapshot.get("ip", DEFAULT_CONFIG["ip"]),
                    cfg_snapshot.get("user", DEFAULT_CONFIG["user"]),
                    cfg_snapshot.get("password", DEFAULT_CONFIG["password"]),
                    float(cfg_snapshot.get("delay", DEFAULT_CONFIG["delay"])),
                    quiet=True,
                )

            try:
                watcher = OpenCodeLimitWatcher(
                    watcher_config_from_config(cfg_snapshot),
                    reconnect_fn,
                    self._op_lock,
                    on_event=self._on_watcher_event,
                    secrets=secrets,
                )
                watcher.start()
                if not watcher.is_running():
                    raise RuntimeError("watcher thread failed to start")
            except Exception:
                log_error("Failed to start OpenCode watcher", secrets=secrets)
                try:
                    if self._watcher_mutex_held:
                        release_watcher_mutex()
                except Exception:
                    pass
                self._watcher_mutex_held = False
                self._notify("OpenCode İzleyici", "OpenCode izleyici başlatılamadı.")
                return False

            self._watcher = watcher
            started = True

        if started:
            try:
                self._refresh_ui()
            except Exception:
                pass
        return started

    def stop_opencode_watcher(self) -> None:
        """Stop the watcher, waiting for any in-flight WAN restore, and release the mutex."""
        with self._watcher_lock:
            watcher = getattr(self, "_watcher", None)
            self._watcher = None
            if watcher is not None:
                try:
                    watcher.stop()
                except Exception:
                    try:
                        log_error("Failed to stop OpenCode watcher", secrets=self._watcher_secrets())
                    except Exception:
                        pass
            if getattr(self, "_watcher_mutex_held", False):
                try:
                    release_watcher_mutex()
                except Exception:
                    pass
                self._watcher_mutex_held = False
        try:
            self._refresh_ui()
        except Exception:
            pass

    def restart_opencode_watcher(self) -> bool:
        self.stop_opencode_watcher()
        cfg = getattr(self, "config", None)
        if not isinstance(cfg, dict):
            return False
        if not bool(cfg.get("opencode_watch_enabled", True)):
            return False
        return self.start_opencode_watcher()

    def on_toggle_opencode_watcher(self, icon=None, item=None) -> None:
        if self.is_watcher_running():
            self.stop_opencode_watcher()
            self._notify("OpenCode İzleyici", "OpenCode limit izleyici durduruldu.")
        else:
            if self.start_opencode_watcher():
                self._notify("OpenCode İzleyici", "OpenCode limit izleyici başlatıldı.")

    def _watcher_outcome_message(self, outcome: str, result: dict, secrets=()) -> tuple[str, str]:
        old_ip = sanitize_log_text(str(result.get("old_ip") or "?"), secrets)
        new_ip = sanitize_log_text(str(result.get("new_ip") or "?"), secrets)
        error_text = result.get("error") or result.get("error_kind") or "bilinmeyen hata"
        error_text = sanitize_log_text(str(error_text), secrets)
        attempts = result.get("attempts") or 0
        event = result.get("event")
        scheduled = isinstance(event, dict) and event.get("source") == "schedule"
        trigger_label = "Zamanlanmış yenileme" if scheduled else "OpenCode limiti"
        if outcome == "renewed_changed":
            title, message = "IP Değiştirildi", f"{trigger_label} tetikledi: {old_ip} -> {new_ip}"
        elif outcome == "renewed_unchanged":
            title, message = (
                "IP Değişmedi",
                f"{trigger_label} tetikledi ancak IP aynı kaldı: {new_ip}",
            )
        elif outcome == "renewed_ip_unverified":
            title, message = (
                "IP Değişimi Doğrulanamadı",
                "WAN yenilendi ancak yeni IP adresi okunamadı.",
            )
        elif outcome == "renewed_no_internet":
            title, message = (
                "İnternet Bağlantısı Yok",
                f"WAN yenilendi ({old_ip} -> {new_ip}) ancak internet bağlantısı doğrulanamadı.",
            )
        elif outcome == "failed":
            title, message = (
                "IP Değiştirme Başarısız",
                f"{trigger_label} sonrası WAN yenilenemedi ({attempts} deneme): {error_text}",
            )
        else:
            title, message = "OpenCode Limit İzleyici", f"Sonuç: {outcome}"
        return sanitize_log_text(title, secrets), sanitize_log_text(message, secrets)

    def _on_watcher_event(self, result: dict) -> None:
        if not isinstance(result, dict):
            return
        status = result.get("status")
        outcome = result.get("outcome")
        if not outcome or status in ("suppressed_cooldown", "skipped_busy"):
            return
        try:
            if outcome.startswith("renewed_"):
                new_ip = result.get("new_ip")
                if isinstance(new_ip, str) and new_ip:
                    self.public_ip = new_ip
                    event = result.get("event") if isinstance(result.get("event"), dict) else {}
                    history_source = (
                        "schedule" if event.get("source") == "schedule" else "opencode"
                    )
                    self._remember_ip(new_ip, history_source)
                if result.get("internet_connected") is False:
                    self.wan_status = "Unknown"
                    self._refresh_ui("error")
                else:
                    self.wan_status = "Enabled"
                    self._refresh_ui("ready")
            elif outcome == "failed":
                self.wan_status = "Error"
                self._refresh_ui("error")
        except Exception:
            pass
        secrets = self._watcher_secrets()
        title, message = self._watcher_outcome_message(outcome, result, secrets)
        self._notify(title, message)

    def apply_settings(self, new_cfg: dict) -> None:
        """Persist settings, reload them, and restart API/watcher with the new values."""
        save_config(new_cfg)
        self.config = load_config()
        if self.is_api_running():
            self.stop_api_server(notify_user=False)
            self.start_api_server(notify_user=True)
        self.restart_opencode_watcher()
        self._refresh_ui()

    def on_exit(self, icon=None, item=None) -> None:
        self._stop_event.set()
        try:
            self.stop_opencode_watcher()
        except Exception:
            pass
        self.stop_api_server(notify_user=False)
        try:
            self.icon.stop()
        except Exception:
            pass
        try:
            self.root.after(0, self.root.quit)
        except Exception:
            pass

    def _startup_background_tasks(self, icon) -> None:
        try:
            icon.visible = True
            if self.config.get("auto_start_api"):
                self.start_api_server(notify_user=False)
            if self.config.get("opencode_watch_enabled", True):
                self.start_opencode_watcher()
            self._notify(APP_NAME, "ZTE WAN Control sağ alt sistem tepsisinde çalışıyor.")
            ip_addr = get_public_ip(quiet=True)
            if ip_addr:
                self.public_ip = ip_addr
                self._remember_ip(ip_addr, "startup")
            self._refresh_ui("ready" if ip_addr else "error")
        except Exception:
            log_error("Startup background task failed", secrets=self._watcher_secrets())

    def run(self) -> None:
        self.icon.run_detached(setup=self._startup_background_tasks)
        try:
            self.root.mainloop()
        finally:
            self._stop_event.set()
            try:
                self.stop_opencode_watcher()
            except Exception:
                pass
            self.stop_api_server(notify_user=False)
            try:
                self.icon.stop()
            except Exception:
                pass
            try:
                self.root.destroy()
            except Exception:
                pass


def run_tray(start_minimized: bool = False) -> None:
    ensure_stdio()
    enable_dpi_awareness()
    mutex = acquire_single_instance_mutex()
    if mutex is None:
        signal_existing_instance()
        return

    show_event = create_show_event()
    try:
        controller = TrayController(start_minimized=start_minimized)

        if show_event:
            def watch_show_event():
                kernel32 = ctypes.windll.kernel32
                while not controller._stop_event.is_set():
                    res = kernel32.WaitForSingleObject(show_event, 1000)
                    if res == WAIT_OBJECT_0:
                        controller.on_open_panel()

            threading.Thread(target=watch_show_event, daemon=True).start()

        controller.run()
    except Exception:
        log_error("Fatal error in run_tray")
    finally:
        if show_event and sys.platform == "win32":
            try:
                ctypes.windll.kernel32.CloseHandle(show_event)
            except Exception:
                pass
        release_mutex(mutex)


if __name__ == "__main__":
    run_tray()
