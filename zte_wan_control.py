#!/usr/bin/env python3
import requests
import xml.etree.ElementTree as ET
import hashlib
import base64
import re
import argparse
import time
import sys
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives import serialization

REQUEST_TIMEOUT = 10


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

def toggle_wan(ip, username, password, enable=True, quiet=False):
    """Enables or disables the WAN connection."""
    action_str = "Enabling" if enable else "Disabling"
    enable_val = "1" if enable else "0"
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

        if not quiet:
            print(f"[*] Sending {action_str} request to WAN connection...")

        # Build payload
        payload = f"IF_ACTION=Apply&Enable={enable_val}&_InstID=IGD.WD1.WCD1.WCPPP1&mode=route&linkMode=PPP&uplink=2&xdslMode=NULL&wantype=pppoe&_sessionTOKEN={token}"
        check_header = sign_data(payload)

        url = f"http://{ip}/?_type=menuData&_tag=wan_internet_lua.lua&TypeUplink=2&pageType=0&_sessionTOKEN={token}"
        headers = {
            "Check": check_header,
            "X-Requested-With": "XMLHttpRequest",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Accept": "application/xml, text/xml, */*; q=0.01",
            "Accept-Language": "tr-TR,tr;q=0.7",
            "Origin": f"http://{ip}"
        }

        r = session.post(url, data=payload, headers=headers, timeout=REQUEST_TIMEOUT)
    except (ZTERouterError, requests.RequestException) as e:
        if not quiet:
            print(f"[-] {e}", file=sys.stderr)
        return False

    if r.status_code != 200:
        if not quiet:
            print(f"[-] Request failed with status code {r.status_code}", file=sys.stderr)
        return False

    try:
        root = ET.fromstring(r.text)
        error_str = root.find("IF_ERRORSTR").text
        error_param = root.find("IF_ERRORPARAM").text

        if error_str == "SUCC" or not error_str:
            if not quiet:
                print(f"[+] WAN connection successfully {'enabled' if enable else 'disabled'}.")
            return True
        elif error_str == "SessionTimeout":
            if not quiet:
                print("[-] Request failed: SessionTimeout (Make sure you close all other active router admin browser tabs/scripts first).", file=sys.stderr)
            return False
        else:
            if not quiet:
                print(f"[-] Request failed: {error_str} (param: {error_param})", file=sys.stderr)
            return False
    except Exception as e:
        if not quiet:
            print(f"[-] Failed to parse response XML: {e}", file=sys.stderr)
        return False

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

def get_public_ip(quiet=False):
    """Fetches public IP address with fallback providers."""
    try:
        r = requests.get('https://api.ipify.org?format=json', timeout=5)
        if r.status_code == 200:
            ip = r.json().get('ip')
            if ip:
                return ip.strip()
    except Exception:
        pass

    for url in ('https://icanhazip.com', 'https://ifconfig.me/ip'):
        try:
            r = requests.get(url, timeout=5)
            if r.status_code == 200:
                ip = r.text.strip()
                if ip:
                    return ip
        except Exception:
            pass
    return None

def check_internet_connectivity(host="8.8.8.8", port=53, retries=5, delay=2, quiet=False):
    """Checks internet connectivity by attempting a TCP connection to Google DNS."""
    for i in range(retries):
        if not quiet:
            print(f"[*] Checking internet connectivity (Attempt {i+1}/{retries})...")
        try:
            socket.setdefaulttimeout(3)
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.connect((host, port))
            if not quiet:
                print("[+] Internet connectivity verified.")
            return True
        except OSError:
            pass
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

    success_disable = toggle_wan(ip, username, password, enable=False, quiet=quiet)
    if not success_disable:
        if not quiet:
            print("[-] Reconnect aborted because disabling WAN failed.", file=sys.stderr)
        return {"success": False, "error": "Failed to disable WAN"}

    if not quiet:
        print(f"[*] Waiting {delay} seconds for connection to tear down...")
    time.sleep(delay)

    success_enable = toggle_wan(ip, username, password, enable=True, quiet=quiet)
    if not success_enable:
        if not quiet:
            print("[-] Enabling WAN failed.", file=sys.stderr)
        return {"success": False, "error": "Failed to enable WAN"}

    if not quiet:
        print("[*] Waiting 5 seconds for router to establish connection...")
    time.sleep(5)
    
    connected = check_internet_connectivity(quiet=quiet)
    new_ip = get_public_ip(quiet)
    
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
        "internet_connected": connected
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
            self._send_response(result.get("success", False), result)
        else:
            self._send_response(False, {"error": "Not found"}, 404)

def run_api(ip, user, password, delay, port):
    server_address = ('', port)
    httpd = HTTPServer(server_address, ZTEAPIHandler)
    httpd.zte_ip = ip
    httpd.zte_user = user
    httpd.zte_password = password
    httpd.zte_delay = delay
    print(f"[*] Starting ZTE WAN Control API server on port {port}...")
    print(f"[*] API Endpoints: GET /status, POST /enable, POST /disable, POST /reconnect")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[*] Stopping API server.")
        httpd.server_close()

def main():
    parser = argparse.ArgumentParser(description="ZTE Router WAN Connection Controller & API")
    parser.add_argument("action", nargs="?", default=None,
                        choices=["status", "enable", "disable", "reconnect", "api", "tray"],
                        help="Action to perform: get status, enable WAN, disable WAN, reconnect WAN, start API server, or launch system tray (default)")
    parser.add_argument("--ip", default="192.168.1.1", help="Router IP address (default: 192.168.1.1)")
    parser.add_argument("--user", default="admin", help="Router admin username (default: admin)")
    parser.add_argument("--password", default="admin", help="Router admin password (default: admin)")
    parser.add_argument("--delay", type=float, default=5.0, help="Delay in seconds between disable and enable during reconnect (default: 5.0)")
    parser.add_argument("--port", type=int, default=8000, help="API server port (default: 8000)")
    parser.add_argument("--minimized", action="store_true", help="Start system tray without opening the control window")

    args = parser.parse_args()

    if args.action is None or args.action == "tray":
        from tray_app import run_tray
        run_tray(start_minimized=args.minimized)
        return

    try:
        if args.action == "status":
            status = get_status(args.ip, args.user, args.password)
            if status == "Error":
                sys.exit(1)
        elif args.action == "enable":
            if not toggle_wan(args.ip, args.user, args.password, enable=True):
                sys.exit(1)
        elif args.action == "disable":
            if not toggle_wan(args.ip, args.user, args.password, enable=False):
                sys.exit(1)
        elif args.action == "reconnect":
            res = reconnect_wan(args.ip, args.user, args.password, args.delay, quiet=False)
            if not res.get("success"):
                sys.exit(1)
        elif args.action == "api":
            run_api(args.ip, args.user, args.password, args.delay, args.port)
    except ZTERouterError as e:
        print(f"[-] {e}", file=sys.stderr)
        sys.exit(1)

if __name__ == "__main__":
    main()
