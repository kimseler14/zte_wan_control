#!/usr/bin/env python3
"""Windows System Tray application for ZTE WAN Control."""

from __future__ import annotations

import ctypes
from datetime import datetime
import json
import os
import sys
import threading
import traceback
from http.server import HTTPServer
from pathlib import Path
import tkinter as tk
from tkinter import messagebox, ttk

from PIL import Image, ImageDraw, ImageTk
import pystray
from pystray import MenuItem as Item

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

DEFAULT_CONFIG = {
    "ip": "192.168.1.1",
    "user": "admin",
    "password": "admin",
    "delay": 5.0,
    "port": 8000,
    "auto_start_api": False,
}

STATE_COLORS = {
    "ready": (34, 197, 94, 255),      # Green
    "busy": (245, 158, 11, 255),      # Amber
    "error": (239, 68, 68, 255),      # Red
}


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


def get_config_path() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
        return base / "ZTEWanControl" / "config.json"
    return Path.home() / ".config" / "zte_wan_control" / "config.json"


def log_error(context: str) -> None:
    """Append a timestamped traceback to error.log."""
    try:
        log_path = get_config_path().parent / "error.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        entry = f"[{stamp}] {context}\n{traceback.format_exc()}\n"
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(entry)
    except Exception:
        pass


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    path = get_config_path()
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key, default_val in DEFAULT_CONFIG.items():
                    if key in data and data[key] is not None:
                        cfg[key] = type(default_val)(data[key])
    except Exception:
        pass
    return cfg


def save_config(cfg: dict) -> None:
    path = get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    sanitized = {
        "ip": str(cfg.get("ip", DEFAULT_CONFIG["ip"])).strip() or DEFAULT_CONFIG["ip"],
        "user": str(cfg.get("user", DEFAULT_CONFIG["user"])).strip() or DEFAULT_CONFIG["user"],
        "password": str(cfg.get("password", DEFAULT_CONFIG["password"])),
        "delay": float(cfg.get("delay", DEFAULT_CONFIG["delay"])),
        "port": int(cfg.get("port", DEFAULT_CONFIG["port"])),
        "auto_start_api": bool(cfg.get("auto_start_api", False)),
    }
    path.write_text(json.dumps(sanitized, indent=2, ensure_ascii=False), encoding="utf-8")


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
            row=3, column=0, columnspan=2, sticky="w", pady=(2, 12)
        )

        self._reconnect_btn = ttk.Button(
            frame,
            text="IP Değiştir (Yeniden Bağlan)",
            command=self.on_reconnect,
        )
        self._reconnect_btn.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(0, 8), ipady=4)

        row_btns1 = ttk.Frame(frame)
        row_btns1.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        ttk.Button(row_btns1, text="IP Kopyala", command=self.on_copy_ip, width=16).pack(side="left", padx=(0, 6))
        ttk.Button(row_btns1, text="Yenile", command=self.on_refresh, width=16).pack(side="left")

        row_btns2 = ttk.Frame(frame)
        row_btns2.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        ttk.Button(row_btns2, text="İnterneti Aç", command=self.on_enable, width=16).pack(side="left", padx=(0, 6))
        ttk.Button(row_btns2, text="İnterneti Kapat", command=self.on_disable, width=16).pack(side="left")

        row_btns3 = ttk.Frame(frame)
        row_btns3.grid(row=7, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        ttk.Button(row_btns3, text="Ayarlar...", command=self.on_open_settings, width=16).pack(side="left", padx=(0, 6))
        ttk.Button(row_btns3, text="Tepsiye Gizle", command=self.hide_panel, width=16).pack(side="left")

        ttk.Label(
            frame,
            text="Pencereyi kapattığınızda uygulama sağ alt sistem tepsisinde çalışmaya devam eder.",
            font=("Segoe UI", 8),
            foreground="#666666",
            wraplength=260,
        ).grid(row=8, column=0, columnspan=2, sticky="w")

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
            tip = f"{APP_NAME} | IP: {self.public_ip} | WAN: {status_tr}"
        return tip[:120]

    def _refresh_ui(self, state: str | None = None) -> None:
        try:
            if state and state in self._icons:
                self.icon.icon = self._icons[state]
            self.icon.title = self._build_tooltip()
            self.icon.update_menu()
        except Exception:
            pass

    def _notify(self, title: str, message: str) -> None:
        try:
            self.icon.notify(message, title)
        except Exception:
            pass

    def _build_menu(self):
        return pystray.Menu(
            Item(lambda item: f"IP: {self.public_ip}", None, enabled=False),
            Item(lambda item: f"WAN Durumu: {self._translate_wan_status(self.wan_status)}", None, enabled=False),
            pystray.Menu.SEPARATOR,
            Item("Kontrol Panelini Aç", self.on_open_panel),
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
                log_error("Background operation failed")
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

        ip_var = tk.StringVar(value=str(self.config.get("ip", "192.168.1.1")))
        user_var = tk.StringVar(value=str(self.config.get("user", "admin")))
        pass_var = tk.StringVar(value=str(self.config.get("password", "admin")))
        delay_var = tk.StringVar(value=str(self.config.get("delay", 5.0)))
        port_var = tk.StringVar(value=str(self.config.get("port", 8000)))
        api_auto_var = tk.BooleanVar(value=bool(self.config.get("auto_start_api", False)))
        startup_var = tk.BooleanVar(value=is_startup_enabled())

        fields = [
            ("Modem IP Adresi:", ip_var, False),
            ("Kullanıcı Adı:", user_var, False),
            ("Şifre:", pass_var, True),
            ("Bekleme Süresi (sn):", delay_var, False),
            ("Yerel API Portu:", port_var, False),
        ]

        for idx, (label_text, var, is_secret) in enumerate(fields):
            ttk.Label(frame, text=label_text).grid(row=idx, column=0, sticky="w", pady=4, padx=(0, 12))
            entry = ttk.Entry(frame, textvariable=var, width=28, show="*" if is_secret else "")
            entry.grid(row=idx, column=1, sticky="ew", pady=4)

        row_idx = len(fields)
        ttk.Checkbutton(frame, text="Açılışta Yerel API Sunucusunu Başlat", variable=api_auto_var).grid(
            row=row_idx, column=0, columnspan=2, sticky="w", pady=(8, 2)
        )
        ttk.Checkbutton(frame, text="Windows Başlangıcında Otomatik Çalıştır", variable=startup_var).grid(
            row=row_idx + 1, column=0, columnspan=2, sticky="w", pady=(2, 10)
        )

        def on_close():
            self._settings_win = None
            win.destroy()

        def on_save():
            try:
                delay_val = float(delay_var.get().strip().replace(",", "."))
                if delay_val < 0:
                    raise ValueError
            except ValueError:
                messagebox.showerror("Geçersiz Değer", "Bekleme süresi 0 veya daha büyük bir sayı olmalıdır.", parent=win)
                return

            try:
                port_val = int(port_var.get().strip())
                if not (1 <= port_val <= 65535):
                    raise ValueError
            except ValueError:
                messagebox.showerror("Geçersiz Değer", "Port 1 ile 65535 arasında bir tam sayı olmalıdır.", parent=win)
                return

            new_cfg = {
                "ip": ip_var.get().strip() or "192.168.1.1",
                "user": user_var.get().strip() or "admin",
                "password": pass_var.get(),
                "delay": delay_val,
                "port": port_val,
                "auto_start_api": bool(api_auto_var.get()),
            }
            save_config(new_cfg)
            self.config = load_config()
            set_startup_enabled(bool(startup_var.get()))

            if self.is_api_running():
                self.stop_api_server(notify_user=False)
                self.start_api_server(notify_user=True)

            self._refresh_ui()
            self._notify(APP_NAME, "Ayarlar kaydedildi.")
            on_close()

        win.protocol("WM_DELETE_WINDOW", on_close)

        btn_frame = ttk.Frame(frame)
        btn_frame.grid(row=row_idx + 2, column=0, columnspan=2, sticky="e", pady=(4, 0))
        ttk.Button(btn_frame, text="İptal", command=on_close).pack(side="right", padx=(6, 0))
        ttk.Button(btn_frame, text="Kaydet", command=on_save).pack(side="right")

        win.update_idletasks()
        w = win.winfo_width()
        h = win.winfo_height()
        x = (win.winfo_screenwidth() - w) // 2
        y = (win.winfo_screenheight() - h) // 2
        win.geometry(f"+{x}+{y}")

    def on_exit(self, icon=None, item=None) -> None:
        self._stop_event.set()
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
            self._notify(APP_NAME, "ZTE WAN Control sağ alt sistem tepsisinde çalışıyor.")
            ip_addr = get_public_ip(quiet=True)
            if ip_addr:
                self.public_ip = ip_addr
            self._refresh_ui("ready" if ip_addr else "error")
        except Exception:
            log_error("Startup background task failed")

    def run(self) -> None:
        self.icon.run_detached(setup=self._startup_background_tasks)
        try:
            self.root.mainloop()
        finally:
            self._stop_event.set()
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
