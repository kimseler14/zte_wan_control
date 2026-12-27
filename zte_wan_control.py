#!/usr/bin/env python3
import requests
import xml.etree.ElementTree as ET
import hashlib
import base64
import re
import argparse
import ipaddress
import time
import sys
import threading
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives import serialization

REQUEST_TIMEOUT = 10
CONNECT_POLL_ATTEMPTS = 12
CONNECT_POLL_INTERVAL = 2.0
INTERNET_CHECK_HOSTS = (("8.8.8.8", 53), ("1.1.1.1", 53), ("9.9.9.9", 53))


class ZTERouterError(Exception):
    """Raised when communicating with or authenticating to the ZTE router fails."""
    pass

# Public Key PEM extracted from router's jquery/common_lib.js
PUBKEY_PEM = b"""-----BEGIN PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAodPTerkUVCYmv28SOfRV
7UKHVujx/HjCUTAWy9l0L5H0JV0LfDudTdMNPEKloZsNam3YrtEnq6jqMLJV4ASb
1d6axmIgJ636wyTUS99gj4BKs6bQSTUSE8h/QkUYv4gEIt3saMS0pZpd90y6+B/9
hZxZE/RKU8e+zgRqp1/762TB7vcjtjOwXRDEL0w71Jk9i8VUQ59MR1Uj5E8X3WIc
fYSK5RWBkMhfaTRM6ozS9Bqhi40xlSOb3GBxCmliCifOJNLoO9kFoWgAIw5hkSIb
GH+4Csop9Uy8VvmmB+B3ubFLN35qIa5OG5+SDXn4L7FeAA5lRiGxRi8tsWrtew8w
nwIDAQAB
-----END PUBLIC KEY-----"""

def sign_data(data_str):
    """Computes the RSA-signed Check header for POST payloads."""
    sha_hash = hashlib.sha256(data_str.encode('utf-8')).hexdigest()
    key = serialization.load_pem_public_key(PUBKEY_PEM)
    encrypted = key.encrypt(
        sha_hash.encode('utf-8'),
        padding.PKCS1v15()
    )
    return base64.b64encode(encrypted).decode('utf-8')

def decode_hex_string(hex_encoded_str):
    """Decodes hex escape sequences in string if present."""
    if not hex_encoded_str:
        return hex_encoded_str
    try:
        if "\\x" in hex_encoded_str:
            clean = hex_encoded_str.split("\\x")
            return "".join([chr(int(x, 16)) for x in clean if x])
    except Exception:
        pass
    return hex_encoded_str

def login(ip, username, password):
    """Performs the full authentication sequence with the ZTE router, including password change bypass."""
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36",
        "Referer": f"http://{ip}/"
    })

    base_url = f"http://{ip}"

    # 1. Load initial page
    session.get(f"{base_url}/", timeout=REQUEST_TIMEOUT)

    # 2. Get initial sess_token
    r_entry = session.get(
        f"{base_url}/?_type=loginData&_tag=login_entry",
        headers={"X-Requested-With": "XMLHttpRequest"},
        timeout=REQUEST_TIMEOUT,
    )
    if r_entry.status_code != 200:
        raise ZTERouterError(f"Failed to access router at {ip}. Status code: {r_entry.status_code}")

    sess_token = r_entry.json().get("sess_token")

    # 3. Get challenge token
    r_token = session.get(
        f"{base_url}/?_type=loginData&_tag=login_token",
        headers={"X-Requested-With": "XMLHttpRequest"},
        timeout=REQUEST_TIMEOUT,
    )
    try:
        root = ET.fromstring(r_token.text)
        challenge = root.text
    except Exception as exc:
        raise ZTERouterError("Failed to parse login challenge XML.") from exc

    # 4. Hash password with challenge
    password_hash = hashlib.sha256((password + challenge).encode('utf-8')).hexdigest()

    # 5. POST login
    post_data = {
        "Username": username,
        "Password": password_hash,
        "_sessionTOKEN": sess_token,
        "action": "login"
    }
    r_login = session.post(
        f"{base_url}/?_type=loginData&_tag=login_entry",
        data=post_data,
        headers={"X-Requested-With": "XMLHttpRequest", "Origin": base_url},
        timeout=REQUEST_TIMEOUT,
    )

    login_resp = r_login.json()
    if not login_resp.get("login_need_refresh"):
        err_msg = login_resp.get("loginErrMsg", "Invalid username or password.")
        raise ZTERouterError(f"Login failed: {err_msg}")

    # 6. Reload page to finalize the logged-in session state
    r_reload = session.get(f"{base_url}/", timeout=REQUEST_TIMEOUT)
    
    # 7. Check if change password page is shown and skip it
    if "chpwdloginwraper" in r_reload.text:
        token_match = re.search(r"id=\"_sessionTOKEN\"\s*value=\"([^\"]*)\"", r_reload.text)
        if not token_match:
            token_match = re.search(r"name=\"_sessionTOKEN\"[^>]*value=\"([^\"]*)\"", r_reload.text)
        t_new = token_match.group(1) if token_match else None
        
        if t_new:
            cancel_payload = {
                "action": "changepwd_cancel",
                "_sessionTOKEN": t_new,
                "encode": "",
                "Username": username,
                "Password": "",
                "NewPassword": ""
            }
            session.post(f"{base_url}/?_type=loginData&_tag=login_changepwd",
                         data=cancel_payload,
                         headers={"X-Requested-With": "XMLHttpRequest", "Origin": base_url},
                         timeout=REQUEST_TIMEOUT)
            # Reload page / again to finalize the skipped state
            r_reload = session.get(f"{base_url}/", timeout=REQUEST_TIMEOUT)

    # 8. Extract the finalized session token from the reload HTML
    match = re.search(r'var _sessionTmpToken\s*=\s*"([^"]*)"', r_reload.text)
    if not match:
        # Fallback to fetching it from the login_entry GET endpoint
        r_check = session.get(
            f"{base_url}/?_type=loginData&_tag=login_entry",
            headers={"X-Requested-With": "XMLHttpRequest"},
            timeout=REQUEST_TIMEOUT,
        )
        final_token = r_check.json().get("sess_token")
    else:
        final_token = decode_hex_string(match.group(1))

    return session, final_token

def _classify_login_error(exc: Exception) -> str:
    text = str(exc).lower()
    if "login failed" in text or "invalid username or password" in text:
        return "auth"
    return "router_error"


def _open_wan_view(session, ip, token):
    """Load the WAN config view on an existing session and return the view token."""
    url_view = f"http://{ip}/?_type=menuView&_tag=ethWanConfig&Menu3Location=0&_sessionTOKEN={token}"
    r_view = session.get(url_view, headers={"X-Requested-With": "XMLHttpRequest"}, timeout=REQUEST_TIMEOUT)
    m_view_token = re.search(r"_sessionTmpToken\s*=\s*\"([^\"]*)\"", r_view.text)
    if m_view_token:
        token = decode_hex_string(m_view_token.group(1))
    return token


def _apply_wan_state(session, ip, token, enable):
    """Apply WAN enable/disable on an already logged-in session.

    Returns ``(ok, error_message, error_kind, token)``.
    """
    token = _open_wan_view(session, ip, token)
    enable_val = "1" if enable else "0"
    payload = (
        f"IF_ACTION=Apply&Enable={enable_val}&_InstID=IGD.WD1.WCD1.WCPPP1"
        f"&mode=route&linkMode=PPP&uplink=2&xdslMode=NULL&wantype=pppoe"
        f"&_sessionTOKEN={token}"
    )
    check_header = sign_data(payload)
    url = f"http://{ip}/?_type=menuData&_tag=wan_internet_lua.lua&TypeUplink=2&pageType=0&_sessionTOKEN={token}"
    headers = {
        "Check": check_header,
        "X-Requested-With": "XMLHttpRequest",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Accept": "application/xml, text/xml, */*; q=0.01",
        "Accept-Language": "tr-TR,tr;q=0.7",
        "Origin": f"http://{ip}",
    }
    r = session.post(url, data=payload, headers=headers, timeout=REQUEST_TIMEOUT)
    if r.status_code != 200:
        return False, f"Request failed with status code {r.status_code}", "router_error", token
    try:
        root = ET.fromstring(r.text)
        error_str = root.find("IF_ERRORSTR").text
        error_param = root.find("IF_ERRORPARAM").text
        if error_str == "SUCC" or not error_str:
            return True, None, None, token
        if error_str == "SessionTimeout":
            return False, "SessionTimeout", "session_timeout", token
        return False, f"Request failed: {error_str} (param: {error_param})", "router_error", token
    except Exception as e:
        return False, f"Failed to parse response XML: {e}", "router_error", token


def _apply_wan_state_checked(session, ip, token, enable, quiet=False):
    """Same as :func:`_apply_wan_state` but converts router/network errors to result tuples."""
    try:
        return _apply_wan_state(session, ip, token, enable)
    except ZTERouterError as e:
        if not quiet:
            print(f"[-] {e}", file=sys.stderr)
        return False, str(e), _classify_login_error(e), token
    except requests.RequestException as e:
        if not quiet:
            print(f"[-] {e}", file=sys.stderr)
        return False, str(e), "network", token


def _toggle_wan_result(ip, username, password, enable=True, quiet=False):
    """Enable/disable WAN and return ``(ok, error_message, error_kind)``.

    ``error_kind`` is one of ``"auth"``, ``"session_timeout"``, ``"network"``,
    ``"router_error"`` or ``None``.
    """
    action_str = "Enabling" if enable else "Disabling"
    if not quiet:
        print(f"[*] Logging in to {ip}...")
    try:
        session, token = login(ip, username, password)
    except ZTERouterError as e:
        if not quiet:
            print(f"[-] {e}", file=sys.stderr)
        return False, str(e), _classify_login_error(e)
    except requests.RequestException as e:
        if not quiet:
            print(f"[-] {e}", file=sys.stderr)
        return False, str(e), "network"

    if not quiet:
        print(f"[*] Sending {action_str} request to WAN connection...")

    ok, message, kind, _token = _apply_wan_state_checked(session, ip, token, enable, quiet=quiet)
    if ok:
        if not quiet:
            print(f"[+] WAN connection successfully {'enabled' if enable else 'disabled'}.")
        return True, None, None
    if kind == "session_timeout":
        if not quiet:
            print("[-] Request failed: SessionTimeout (Make sure you close all other active router admin browser tabs/scripts first).", file=sys.stderr)
        return False, "SessionTimeout", "session_timeout"
    if not quiet and message:
        print(f"[-] {message}", file=sys.stderr)
    return False, message, kind or "router_error"


def toggle_wan(ip, username, password, enable=True, quiet=False):
    """Enables or disables the WAN connection."""
    ok, _message, _kind = _toggle_wan_result(ip, username, password, enable=enable, quiet=quiet)
    return ok

def get_status(ip, username, password, quiet=False):
    """Fetches and returns the current WAN configuration and enable status."""
    if not quiet:
        print(f"[*] Logging in to {ip}...")
    try:
        session, token = login(ip, username, password)

        # Load menuView and extract the view-specific session token (mandatory to avoid session timeout/CSRF errors!)
        url_view = f"http://{ip}/?_type=menuView&_tag=ethWanConfig&Menu3Location=0&_sessionTOKEN={token}"
        r_view = session.get(url_view, headers={"X-Requested-With": "XMLHttpRequest"}, timeout=REQUEST_TIMEOUT)

        # Parse the new token from the view HTML response
        m_view_token = re.search(r"_sessionTmpToken\s*=\s*\"([^\"]*)\"", r_view.text)
        if m_view_token:
            token = decode_hex_string(m_view_token.group(1))

        url = f"http://{ip}/?_type=menuData&_tag=wan_internet_lua.lua&TypeUplink=2&pageType=0&_sessionTOKEN={token}"
        r = session.get(url, headers={"X-Requested-With": "XMLHttpRequest"}, timeout=REQUEST_TIMEOUT)
    except (ZTERouterError, requests.RequestException) as e:
        if not quiet:
            print(f"[-] {e}", file=sys.stderr)
        return "Error"
    
    if r.status_code != 200:
        if not quiet:
            print(f"[-] Request failed with status code {r.status_code}", file=sys.stderr)
        return "Error"
        
    try:
        root = ET.fromstring(r.text)
        error_str = root.find("IF_ERRORSTR")
        if error_str is not None and error_str.text == "SessionTimeout":
            if not quiet:
                print("[-] Request failed: SessionTimeout (Make sure you close all other active router admin browser tabs/scripts first).", file=sys.stderr)
            return "Error (SessionTimeout)"

        # Find WAN instance and status
        instances = root.findall(".//Instance")
        for inst in instances:
            params = {}
            names = [e.text for e in inst.findall("ParaName")]
            values = [e.text for e in inst.findall("ParaValue")]
            for name, val in zip(names, values):
                params[name] = val
            
            if params.get("WANCName") == "INTERNET":
                status = "Enabled" if params.get("Enable") == "1" else "Disabled"
                if not quiet:
                    print(f"[+] WAN Connection Status: {status}")
                return status
        
        # If no internet instance was found, print response summary
        if not quiet:
            print("[*] WAN Configuration XML Response:")
            print(r.text)
        return "Unknown"
    except Exception as e:
        if not quiet:
            print(f"[-] Failed to parse response: {e}", file=sys.stderr)
        return "Error"

import json
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
import socket

def _is_ipv4(value):
    try:
        ipaddress.IPv4Address(str(value).strip())
        return True
    except ValueError:
        return False


def get_public_ip(quiet=False):
    """Fetches the public IPv4 address with fallback providers (IPv4-only endpoints)."""
    try:
        r = requests.get('https://api.ipify.org?format=json', timeout=5)
        if r.status_code == 200:
            ip = str(r.json().get('ip') or '').strip()
            if _is_ipv4(ip):
                return ip
    except Exception:
        pass

    for url in ('https://ipv4.icanhazip.com', 'https://ipv4.ident.me'):
        try:
            r = requests.get(url, timeout=5)
            if r.status_code == 200:
                ip = r.text.strip()
                if _is_ipv4(ip):
                    return ip
        except Exception:
            pass
    return None


def _check_internet_once(hosts=INTERNET_CHECK_HOSTS, timeout=1.5):
    """Single connectivity probe across the configured probe endpoints."""
    for host, port in hosts:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            continue
    return False


def check_internet_connectivity(host="8.8.8.8", port=53, retries=5, delay=2, quiet=False):
    """Checks internet connectivity by attempting a TCP connection to the given host."""
    for i in range(retries):
        if not quiet:
            print(f"[*] Checking internet connectivity (Attempt {i+1}/{retries})...")
        if _check_internet_once(hosts=((host, port),), timeout=3):
            if not quiet:
                print("[+] Internet connectivity verified.")
            return True
        time.sleep(delay)
    if not quiet:
        print("[-] Internet connectivity check failed.")
    return False


def reconnect_wan(ip, username, password, delay, quiet=False):
    if not quiet:
        print("[*] Starting WAN reconnect sequence (IP renewal)...")

    old_ip = get_public_ip(quiet)
    if not quiet:
        if old_ip:
            print(f"[*] Current Public IP: {old_ip}")
        else:
            print("[-] Could not retrieve current Public IP.")

    try:
        session, token = login(ip, username, password)
    except ZTERouterError as e:
        if not quiet:
            print(f"[-] {e}", file=sys.stderr)
        return {
            "success": False,
            "error": "Failed to disable WAN",
            "error_kind": _classify_login_error(e),
        }
    except requests.RequestException as e:
        if not quiet:
            print(f"[-] {e}", file=sys.stderr)
        return {
            "success": False,
            "error": "Failed to disable WAN",
            "error_kind": "network",
        }

    if not quiet:
        print("[*] Sending Disabling request to WAN connection...")
    success_disable, disable_error, disable_kind, token = _apply_wan_state_checked(
        session, ip, token, False, quiet=quiet
    )
    if not success_disable:
        if not quiet:
            print("[-] Reconnect aborted because disabling WAN failed.", file=sys.stderr)
        return {
            "success": False,
            "error": "Failed to disable WAN",
            "error_kind": disable_kind or "router_error",
        }
    if not quiet:
        print("[+] WAN connection successfully disabled.")
        print(f"[*] Waiting {delay} seconds for connection to tear down...")
    time.sleep(delay)

    if not quiet:
        print("[*] Sending Enabling request to WAN connection...")
    success_enable, enable_error, enable_kind, token = _apply_wan_state_checked(
        session, ip, token, True, quiet=quiet
    )
    if not success_enable and enable_kind == "session_timeout":
        # Session may have expired while the WAN was down; re-login once and retry enable.
        try:
            session, token = login(ip, username, password)
            success_enable, enable_error, enable_kind, token = _apply_wan_state_checked(
                session, ip, token, True, quiet=quiet
            )
        except ZTERouterError as e:
            success_enable, enable_error, enable_kind = False, str(e), _classify_login_error(e)
        except requests.RequestException as e:
            success_enable, enable_error, enable_kind = False, str(e), "network"
    if not success_enable:
        if not quiet:
            print("[-] Enabling WAN failed.", file=sys.stderr)
        return {
            "success": False,
            "error": "Failed to enable WAN",
            "error_kind": enable_kind or "router_error",
        }
    if not quiet:
        print("[+] WAN connection successfully enabled.")
        print("[*] Waiting for router to establish connection...")

    connected = False
    new_ip = None
    for attempt in range(CONNECT_POLL_ATTEMPTS):
        connected = _check_internet_once()
        new_ip = get_public_ip(quiet=True)
        if connected and new_ip:
            break
        if attempt < CONNECT_POLL_ATTEMPTS - 1:
            time.sleep(CONNECT_POLL_INTERVAL)

    if not quiet:
        if new_ip:
            print(f"[*] New Public IP: {new_ip}")
            if old_ip and new_ip != old_ip:
                print("[+] IP address successfully changed!")
            elif old_ip and new_ip == old_ip:
                print("[-] IP address did NOT change.")
        else:
            print("[-] Could not retrieve new Public IP.")

    return {
        "success": True,
        "old_ip": old_ip,
        "new_ip": new_ip,
        "ip_changed": (old_ip != new_ip) if (old_ip and new_ip) else None,
        "internet_connected": connected,
        "error_kind": None,
    }

class ZTEAPIHandler(BaseHTTPRequestHandler):
    def _send_response(self, success, data=None, status_code=200):
        self.send_response(status_code)
        self.send_header('Content-type', 'application/json')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        
        response = {"success": success}
        if data is not None:
            response.update(data)
            
        self.wfile.write(json.dumps(response).encode())

    def do_GET(self):
        self.handle_request()

    def do_POST(self):
        self.handle_request()

    def handle_request(self):
        parsed = urllib.parse.urlparse(self.path)
        lock = getattr(self.server, "op_lock", None)
        if lock is not None:
            with lock:
                self._dispatch_request(parsed)
        else:
            self._dispatch_request(parsed)

    def _dispatch_request(self, parsed):
        if parsed.path == '/status':
            try:
                status = get_status(self.server.zte_ip, self.server.zte_user, self.server.zte_password, quiet=True)
                self._send_response(True, {"status": status})
            except Exception as e:
                self._send_response(False, {"error": str(e)}, 500)
        elif parsed.path == '/enable':
            success = toggle_wan(self.server.zte_ip, self.server.zte_user, self.server.zte_password, enable=True, quiet=True)
            self._send_response(success)
        elif parsed.path == '/disable':
            success = toggle_wan(self.server.zte_ip, self.server.zte_user, self.server.zte_password, enable=False, quiet=True)
            self._send_response(success)
        elif parsed.path == '/reconnect':
            result = reconnect_wan(self.server.zte_ip, self.server.zte_user, self.server.zte_password, self.server.zte_delay, quiet=True)
            callback = getattr(self.server, "on_reconnect_result", None)
            if callable(callback):
                try:
                    callback(result)
                except Exception:
                    pass
            self._send_response(result.get("success", False), result)
        else:
            self._send_response(False, {"error": "Not found"}, 404)

def run_api(ip, user, password, delay, port, op_lock=None):
    server_address = ('', port)
    httpd = HTTPServer(server_address, ZTEAPIHandler)
    httpd.zte_ip = ip
    httpd.zte_user = user
    httpd.zte_password = password
    httpd.zte_delay = delay
    httpd.op_lock = op_lock
    print(f"[*] Starting ZTE WAN Control API server on port {port}...")
    print(f"[*] API Endpoints: GET /status, POST /enable, POST /disable, POST /reconnect")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[*] Stopping API server.")
        httpd.server_close()

LEGACY_IP = "192.168.1.1"
LEGACY_USER = "admin"
LEGACY_PASSWORD = "admin"
LEGACY_DELAY = 5.0


def build_arg_parser():
    parser = argparse.ArgumentParser(description="ZTE Router WAN Connection Controller & API")
    parser.add_argument("action", nargs="?", default=None,
                        choices=["status", "enable", "disable", "reconnect", "api", "tray", "watch-opencode"],
                        help="Action to perform: get status, enable WAN, disable WAN, reconnect WAN, start API server, launch system tray (default), or watch OpenCode limit errors")
    parser.add_argument("--ip", default=None, help="Router IP address (default: 192.168.1.1; watch-opencode falls back to config.json)")
    parser.add_argument("--user", default=None, help="Router admin username (default: admin; watch-opencode falls back to config.json)")
    parser.add_argument("--password", default=None, help="Router admin password (default: admin; watch-opencode falls back to config.json)")
    parser.add_argument("--delay", type=float, default=None, help="Delay in seconds between disable and enable during reconnect (default: 5.0; watch-opencode falls back to config.json)")
    parser.add_argument("--port", type=int, default=8000, help="API server port (default: 8000)")
    parser.add_argument("--minimized", action="store_true", help="Start system tray without opening the control window")
    parser.add_argument("--db-path", default=None, help="OpenCode SQLite database path (watch-opencode; default from config.json or standard data dir)")
    parser.add_argument("--log-path", default=None, help="OpenCode log file path (watch-opencode; default from config.json or standard data dir)")
    parser.add_argument("--poll-interval", type=float, default=None, help="Watcher poll interval in seconds (watch-opencode)")
    parser.add_argument("--cooldown", type=float, default=None, help="Cooldown in seconds after a renewal cycle (watch-opencode)")
    parser.add_argument("--max-retries", type=int, default=None, help="Maximum automatic retries per limit event (watch-opencode)")
    parser.add_argument("--retry-delay", type=float, default=None, help="Delay in seconds before a retry attempt (watch-opencode)")
    parser.add_argument("--interval-minutes", type=float, default=None, help="Scheduled WAN renewal interval in minutes (watch-opencode; default 60)")
    parser.add_argument("--no-interval", action="store_true", help="Disable scheduled WAN renewal; watch OpenCode limits only (watch-opencode)")
    parser.add_argument("--once", action="store_true", help="Run a single watch-opencode poll and exit")
    return parser


def parse_cli_args(argv=None):
    return build_arg_parser().parse_args(argv)


def legacy_connection_options(args):
    """Resolve router connection options for non-watcher actions (legacy defaults)."""
    return {
        "ip": args.ip if args.ip is not None else LEGACY_IP,
        "user": args.user if args.user is not None else LEGACY_USER,
        "password": args.password if args.password is not None else LEGACY_PASSWORD,
        "delay": args.delay if args.delay is not None else LEGACY_DELAY,
    }


def resolve_watch_options(args):
    """Resolve watch-opencode options: explicit flags override config.json per key."""
    from config_store import DEFAULT_CONFIG, load_config

    cfg = load_config()
    effective = dict(cfg)

    def pick(flag_value, key):
        if flag_value is not None:
            return flag_value
        return cfg.get(key, DEFAULT_CONFIG.get(key))

    effective["ip"] = pick(args.ip, "ip")
    effective["user"] = pick(args.user, "user")
    effective["password"] = pick(args.password, "password")
    effective["delay"] = pick(args.delay, "delay")
    effective["opencode_db_path"] = pick(args.db_path, "opencode_db_path")
    effective["opencode_log_path"] = pick(args.log_path, "opencode_log_path")
    effective["opencode_poll_interval"] = pick(args.poll_interval, "opencode_poll_interval")
    effective["opencode_cooldown"] = pick(args.cooldown, "opencode_cooldown")
    effective["opencode_max_retries"] = pick(args.max_retries, "opencode_max_retries")
    effective["opencode_retry_delay"] = pick(args.retry_delay, "opencode_retry_delay")
    effective["interval_renew_minutes"] = pick(args.interval_minutes, "interval_renew_minutes")
    effective["interval_renew_enabled"] = pick(None, "interval_renew_enabled")
    if getattr(args, "no_interval", False):
        effective["interval_renew_enabled"] = False
    return effective


def run_watch_opencode(args) -> int:
    """Run the headless OpenCode limit watcher (GUI-free)."""
    from config_store import watcher_config_from_config
    from opencode_watcher import (
        OpenCodeLimitWatcher,
        acquire_watcher_mutex,
        release_watcher_mutex,
        sanitize_log_text,
    )

    options = resolve_watch_options(args)
    password = str(options.get("password", "") or "")
    secrets = (password,) if password else ()
    wcfg = watcher_config_from_config(options)
    mutex_held = False
    watcher = None
    try:
        mutex_held = acquire_watcher_mutex()
        if not mutex_held:
            print(
                sanitize_log_text("[-] Another OpenCode watcher is already running.", secrets),
                file=sys.stderr,
            )
            return 1

        def reconnect_fn():
            return reconnect_wan(
                options["ip"],
                options["user"],
                options["password"],
                float(options["delay"]),
                quiet=True,
            )

        def on_event(result):
            outcome = result.get("outcome")
            status = result.get("status")
            if outcome:
                line = (
                    f"[{status}] outcome={outcome} old_ip={result.get('old_ip')} "
                    f"new_ip={result.get('new_ip')} attempts={result.get('attempts')}"
                )
                print(sanitize_log_text(line, secrets), flush=True)
            elif status == "suppressed_cooldown":
                print("suppressed_cooldown", flush=True)

        def log_line(message):
            print(sanitize_log_text(message, secrets), flush=True)

        watcher = OpenCodeLimitWatcher(
            wcfg,
            reconnect_fn,
            threading.Lock(),
            on_event=on_event,
            logger_fn=log_line,
            secrets=secrets,
        )
        if getattr(args, "once", False):
            result = watcher.poll_once()
            if result is None:
                print('{"status": "no_events"}', flush=True)
            else:
                print(sanitize_log_text(json.dumps(result, ensure_ascii=False), secrets), flush=True)
            return 0
        watcher.start()
        try:
            while watcher.is_running():
                time.sleep(0.5)
        except KeyboardInterrupt:
            return 0
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(sanitize_log_text(f"[-] {exc}", secrets), file=sys.stderr)
        return 1
    finally:
        if watcher is not None:
            try:
                watcher.stop()
            except Exception:
                pass
        if mutex_held:
            release_watcher_mutex()


def main():
    args = parse_cli_args()

    if args.action == "watch-opencode":
        rc = run_watch_opencode(args)
        if rc:
            sys.exit(rc)
        return

    if args.action is None or args.action == "tray":
        from tray_app import run_tray
        run_tray(start_minimized=args.minimized)
        return

    conn = legacy_connection_options(args)
    try:
        if args.action == "status":
            status = get_status(conn["ip"], conn["user"], conn["password"])
            if status == "Error":
                sys.exit(1)
        elif args.action == "enable":
            if not toggle_wan(conn["ip"], conn["user"], conn["password"], enable=True):
                sys.exit(1)
        elif args.action == "disable":
            if not toggle_wan(conn["ip"], conn["user"], conn["password"], enable=False):
                sys.exit(1)
        elif args.action == "reconnect":
            res = reconnect_wan(conn["ip"], conn["user"], conn["password"], conn["delay"], quiet=False)
            if not res.get("success"):
                sys.exit(1)
        elif args.action == "api":
            run_api(conn["ip"], conn["user"], conn["password"], conn["delay"], args.port)
    except ZTERouterError as e:
        print(f"[-] {e}", file=sys.stderr)
        sys.exit(1)

if __name__ == "__main__":
    main()

if __name__ == "__main__":
    main()
