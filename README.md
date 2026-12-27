# ZTE WAN Control

A lightweight, cross-platform CLI and API tool to control the WAN (Internet) connection of ZTE routers (specifically tested with Turk Telekom ZTE modems). This tool lets you check the connection status, enable/disable the internet connection, and reconnect to obtain a new dynamic IP address without restarting the router.

[🇹🇷 Türkçe README için tıklayın (Turkish README)](README_tr.md)

## Features

- **Get Status**: Check whether the WAN connection is currently Enabled or Disabled.
- **Enable / Disable WAN**: Turn the internet connection on or off seamlessly.
- **Reconnect**: Automatically disable and re-enable the WAN connection to get a new IP address.
- **Local API Server**: Run a lightweight HTTP API server to control your router from other apps, scripts, or shortcuts.
- **Session Bypass**: Automatically bypasses mandatory password change prompts (common on Turk Telekom routers).
- **Windows System Tray App**: Run in the background with a system tray icon (bottom-right) for one-click IP renewal, WAN enable/disable, live public IP display & copy, settings dialog, local API toggle, and Windows startup integration.
- **OpenCode Limit Watcher**: Monitors the local OpenCode database (falling back to the OpenCode log when the database cannot be read) for quota/rate-limit errors (`provider.free-limit`, `provider.quota`, HTTP 429/402) **and** renews your WAN IP on a configurable scheduled interval (default every 60 minutes) through the router, with a cooldown, bounded retries, and desktop notifications. Runs inside the tray app or headless via the `watch-opencode` CLI.
- **Cross-Platform**: Works on Linux, Windows (7/8/8.1/10/11), and macOS. Available as standalone compiled executables!

## Download & Installation

You can download the standalone, ready-to-use executable for your operating system from the **[Releases](../../releases/latest)** page.
*No Python installation required if you use the pre-compiled binaries!*

If you prefer to run it from source:
```bash
git clone https://github.com/kimseler14/zte_wan_control.git
cd zte_wan_control
pip install -r requirements.txt
python zte_wan_control.py --help
```

## Usage

### Windows System Tray Mode (GUI)

Double-clicking `ZTEWanControl.exe` (or running `python zte_wan_control.py` with no arguments / `tray`) launches the Windows System Tray icon in the bottom-right notification area:

- **IP Değiştir (Yeniden Bağlan)**: One-click WAN reconnect to obtain a new public IP with toast notification (`Old IP -> New IP`).
- **Güncel IP'yi Kopyala / Yenile**: View your current public IP & WAN status and copy the IP to the clipboard.
- **İnterneti Aç / Kapat**: Enable or disable WAN directly from the tray menu.
- **Yerel API Sunucusu**: Toggle the local HTTP API server (`127.0.0.1:<port>`) on/off.
- **OpenCode Limit İzleyici (<durum>)**: Start/stop the in-process OpenCode limit watcher from the tray menu; the label shows the live state (`İzliyor`, `Yenileniyor`, `Beklemede`, `Log Yedek`, `Hata`, `Kapalı`). The control panel also shows the watcher status and has an `İzleyiciyi Aç/Kapat` button.
- **Remaining time, IP history & logs**: the control panel and tray menu show the remaining time until the next scheduled renewal (`Sonraki otomatik yenileme: ...`); the panel lists past public IPv4 addresses (with time, deduplicated, persisted in `%APPDATA%\ZTEWanControl\ip_history.json`), and `Kayıtları Göster` opens a window with the full IP history plus the most recent watcher event log (`opencode_watcher.log`).
- **Ayarlar...**: Configure router IP, username, password, reconnect delay, API port, startup options, the OpenCode watcher (checkbox `OpenCode Limit İzleyiciyi Başlat`, optional DB/log paths, cooldown, max retries, poll interval, retry delay), and scheduled IP renewal (checkbox `Saatlik Otomatik IP Yenilemeyi Etkinleştir`, interval in minutes; persisted in `%APPDATA%\ZTEWanControl\config.json`).
- **Windows ile Başlat**: Toggle automatic startup with Windows (current user, no admin rights required).

To build and install `ZTEWanControl.exe` locally on Windows:
```powershell
.\build_windows.ps1 -Install -StartAfterInstall
```

### Command Line Interface (CLI)

```bash
# Check WAN status
./zte_wan_control status --ip 192.168.1.1 --user admin --password admin

# Disable WAN
./zte_wan_control disable --ip 192.168.1.1 --user admin --password admin

# Enable WAN
./zte_wan_control enable --ip 192.168.1.1 --user admin --password admin

# Reconnect (Disable, wait 5 seconds, Enable)
./zte_wan_control reconnect --ip 192.168.1.1 --user admin --password admin --delay 5.0
```

*Note: Default IP is `192.168.1.1` and default credentials are `admin`/`admin`. If yours are the same, you can omit the `--ip`, `--user`, and `--password` flags.*

### API Mode

You can run the tool as a background API server, which allows you to control the router via simple HTTP requests. This is perfect for home automation, stream decks, or simple desktop shortcuts.

```bash
# Start the API server on port 8000
./zte_wan_control api --port 8000
```

#### API Endpoints
Once the API is running, you can make HTTP GET or POST requests:

- `GET http://localhost:8000/status`
  Returns: `{"success": true, "status": "Enabled"}`

- `GET / POST http://localhost:8000/disable`
  Returns: `{"success": true}`

- `GET / POST http://localhost:8000/enable`
  Returns: `{"success": true}`

- `GET / POST http://localhost:8000/reconnect`
  Returns: `{"success": true}`

### OpenCode Limit Watcher

`ZTEWanControl` can watch your local OpenCode installation for free-tier quota / rate-limit errors and automatically reconnect the WAN to obtain a new public IP. It also renews the WAN on a periodic schedule (default every 60 minutes), so the watcher reacts to two triggers: an OpenCode limit event or the scheduled interval.

- **Sources**: reads the OpenCode SQLite database read-only (`opencode.db`, `session_message` table) and falls back to the OpenCode log (`log/opencode.log`) when the database is missing, locked, or unreadable. Only `level=ERROR` log lines with structured quota/limit indicators are matched.
- **Triggers**: rows/events with `provider.free-limit`, `provider.quota`, or HTTP status 429/402 (aborted, invalid, transport, 400, and 401 errors are excluded); additionally, the scheduled timer renews when the configured interval has elapsed since the watcher started or the last renewal (whatever triggered it). Both triggers share the same single-flight lock and cooldown.
- **Behavior**: after a limit event or scheduled interval the watcher acquires the same single-flight operation lock used by the tray UI and local API, runs `reconnect_wan` (up to `1 + opencode_max_retries` attempts), applies a cooldown so bursts and duplicate `assistant`/`idle` pairs trigger only one renewal, and sends a desktop notification per outcome (`IP Değiştirildi`, `IP Değişmedi`, `IP Değişimi Doğrulanamadı`, `İnternet Bağlantısı Yok`, `IP Değiştirme Başarısız`). Existing sessions are never resumed automatically.
- **Defaults** (persisted in `config.json`):

| Key | Default | Meaning |
| --- | --- | --- |
| `opencode_watch_enabled` | `true` | Start the watcher automatically with the tray app |
| `opencode_db_path` | `""` | OpenCode `opencode.db` path; empty = `$XDG_DATA_HOME/opencode/opencode.db` if `XDG_DATA_HOME` is set, else `~/.local/share/opencode/opencode.db` |
| `opencode_log_path` | `""` | OpenCode log path; empty = `log/opencode.log` under the same OpenCode data folder |
| `opencode_poll_interval` | `2.0` | Polling interval in seconds (minimum `0.5`) |
| `opencode_cooldown` | `60.0` | Minimum seconds between automatic renewals |
| `opencode_max_retries` | `1` | Retries after the first failed/unchanged attempt (`0` = no retry) |
| `opencode_retry_delay` | `5.0` | Seconds to wait between attempts |
| `interval_renew_enabled` | `true` | Renew WAN on the scheduled interval in addition to OpenCode limit events |
| `interval_renew_minutes` | `60.0` | Scheduled renewal interval in minutes (minimum `1.0`) |

- **Settings dialog fields**: `OpenCode Limit İzleyiciyi Başlat` checkbox, DB path (optional), log path (optional), cooldown (sn), max retry count, poll interval (sn), retry delay (sn), `Saatlik Otomatik IP Yenilemeyi Etkinleştir` checkbox, and automatic IP renewal interval (minutes). Invalid numbers are rejected on Save without changing the running watcher.
- **Headless CLI**:

```bash
# Run the watcher in the foreground (uses saved config.json for omitted values)
./zte_wan_control watch-opencode

# One poll cycle and exit (useful for scripts / testing)
./zte_wan_control watch-opencode --once

# Override watcher options explicitly
./zte_wan_control watch-opencode --db-path /path/to/opencode.db --log-path /path/to/opencode.log \
  --poll-interval 2.0 --cooldown 60.0 --max-retries 1 --retry-delay 5.0 \
  --interval-minutes 60

# OpenCode limit events only (disable scheduled renewal)
./zte_wan_control watch-opencode --no-interval
```

`watch-opencode` does not import `tkinter`, `PIL`, or `pystray`; omitted `--ip`, `--user`, `--password`, and `--delay` flags are read from `config.json`. Only one watcher may run at a time: the tray app and CLI share a cross-process lock, so starting a second watcher exits with an error instead of running twice.

### Desktop Shortcuts

You can easily create shortcuts to control your router with one click:
- **Windows**: Right-click on your desktop -> New -> Shortcut. Put the path to the executable and add your arguments (e.g. `C:\path\to\zte_wan_control.exe reconnect`).
- **Linux**: Create a `.desktop` file or a simple bash script that calls `./zte_wan_control reconnect`.

Alternatively, keep the API running in the background and create shortcuts that just open `http://localhost:8000/reconnect` in your browser, or run `curl http://localhost:8000/reconnect`.

## Disclaimer
This project is not affiliated with ZTE or Turk Telekom. Use at your own risk.
