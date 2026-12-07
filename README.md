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
- **Ayarlar...**: Configure router IP, username, password, reconnect delay, API port, and startup options (persisted in `%APPDATA%\ZTEWanControl\config.json`).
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

### Desktop Shortcuts

You can easily create shortcuts to control your router with one click:
- **Windows**: Right-click on your desktop -> New -> Shortcut. Put the path to the executable and add your arguments (e.g. `C:\path\to\zte_wan_control.exe reconnect`).
- **Linux**: Create a `.desktop` file or a simple bash script that calls `./zte_wan_control reconnect`.

Alternatively, keep the API running in the background and create shortcuts that just open `http://localhost:8000/reconnect` in your browser, or run `curl http://localhost:8000/reconnect`.

## Disclaimer
This project is not affiliated with ZTE or Turk Telekom. Use at your own risk.
