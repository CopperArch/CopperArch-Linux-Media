#!/usr/bin/env python3
"""Guided setup in the browser: explains every step, asks for your details,
opens the sign-up / settings pages you need, then runs the installer.

    python3 installer/web.py              # opens http://127.0.0.1:<port>/ in your browser
    python3 installer/web.py --no-browser # print the address instead
    python3 installer/web.py --dry-run    # walk through everything, change nothing
    python3 installer/web.py --remote     # headless server: reachable from your LAN

Nothing but the Python standard library (plus PyYAML, which setup.sh installs).
The page only answers requests that carry the one-time token printed at start,
and only for its own address, so another web page or machine can't drive it.
Answers are saved as you go (chmod 600) so you can stop and resume; the sudo
password stays in memory and is never written anywhere.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import ipaddress
import json
import os
import platform as pyplatform
import re
import secrets
import shutil
import smtplib
import ssl
import subprocess
import sys
import threading
import urllib.parse
import urllib.request
import webbrowser
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lib.platform import Platform  # noqa: E402
from lib.profile import VPN_PROVIDERS, Profile  # noqa: E402

PAGE = Path(__file__).resolve().parent / "web" / "index.html"
STATE_DIR = Path.home() / ".config" / "copperarch-media"
PROFILE_PATH = STATE_DIR / "setup-profile.yaml"
STEP_PATH = STATE_DIR / "setup-step.json"

# Fields that hold secrets: never sent back to the page, only "is it set".
SECRET_FIELDS = {
    "vpn_password", "vpn_wg_private_key", "vpn_wg_preshared_key", "duckdns_token",
    "smtp_pass", "plex_claim", "nc_db_password", "nc_admin_password",
    "immich_db_password", "tugtainer_secret", "qbit_password", "vnc_pw",
    "openrouter_api_key",
}
# Generated at first start; the page never edits them.
GENERATED = {"nc_db_password", "nc_admin_password", "immich_db_password",
             "tugtainer_secret", "qbit_password", "vnc_pw"}

# Where to get VPN credentials. Every gluetun provider has a setup page in
# gluetun's wiki (checked 2026-12-09; vpnsecure has none); a few providers also
# get a direct link to the account page that shows the credentials.
GLUETUN_WIKI = "https://github.com/qdm12/gluetun-wiki/blob/main/setup/providers/{}.md"
PROVIDER_PAGES = {
    "surfshark": ("Surfshark: manual setup (service credentials, WireGuard keys)",
                  "https://my.surfshark.com/vpn/manual-setup/main"),
    "nordvpn": ("NordVPN: manual setup (service credentials)",
                "https://my.nordaccount.com/dashboard/nordvpn/manual-configuration/"),
    "mullvad": ("Mullvad: WireGuard configuration (key + address)",
                "https://mullvad.net/en/account/wireguard-config"),
    "private internet access": ("PIA: account control panel",
                                "https://www.privateinternetaccess.com/account/client-control-panel"),
    "windscribe": ("Windscribe: OpenVPN config credentials",
                   "https://windscribe.com/getconfig/openvpn"),
}


def provider_links(key: str) -> list[dict]:
    links = []
    if key in PROVIDER_PAGES:
        label, url = PROVIDER_PAGES[key]
        links.append({"label": label, "url": url})
    if key and key != "vpnsecure":
        links.append({"label": "Step-by-step guide for this provider (gluetun wiki)",
                      "url": GLUETUN_WIKI.format(key.replace(" ", "-"))})
    return links


# ── detection ────────────────────────────────────────────────────────────────
def _out(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def detect() -> dict:
    lan_ip, lan_cidr, iface = "", "", ""
    m = re.search(r"dev (\S+) .*?src (\S+)", _out(["ip", "-4", "route", "get", "1.1.1.1"]))
    if m:
        iface, lan_ip = m.group(1), m.group(2)
        a = re.search(r"inet (\S+)", _out(["ip", "-4", "-o", "addr", "show", "dev", iface]))
        if a:
            with contextlib.suppress(ValueError):
                lan_cidr = str(ipaddress.ip_interface(a.group(1)).network)
    mounts = []
    for line in _out(["findmnt", "-rn", "-b", "-o", "TARGET,SIZE,AVAIL,FSTYPE"]).splitlines():
        parts = line.split()
        if len(parts) != 4:
            continue
        target, size, avail, fstype = parts
        target = target.encode().decode("unicode_escape")
        if not target.startswith(("/mnt", "/media", "/srv", "/data", "/storage")):
            continue
        if fstype in ("tmpfs", "overlay", "squashfs", "autofs"):
            continue
        with contextlib.suppress(ValueError):
            mounts.append({"path": target, "size_gb": round(int(size) / 1e9),
                           "free_gb": round(int(avail) / 1e9), "fs": fstype})
    ram_gb = 0
    with contextlib.suppress(OSError, ValueError):
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                ram_gb = round(int(line.split()[1]) / 1024 / 1024)
    root_free = round(shutil.disk_usage("/").free / 1e9)
    try:
        plat = Platform.detect()
        os_name, family = plat.pretty, plat.family
    except Exception as e:  # unsupported distro: say so on the welcome page
        os_name, family = pyplatform.platform(), f"unsupported ({e})"
    return {
        "os": os_name, "family": family, "user": Path.home().name,
        "lan_ip": lan_ip, "lan_cidr": lan_cidr, "iface": iface,
        "ram_gb": ram_gb, "root_free_gb": root_free, "mounts": mounts,
        "has_docker": bool(shutil.which("docker")),
        "passwordless_sudo": subprocess.run(["sudo", "-n", "true"],
                                            capture_output=True).returncode == 0,
    }


# ── profile persistence ──────────────────────────────────────────────────────
_lock = threading.Lock()


def load_profile() -> Profile:
    if PROFILE_PATH.exists():
        p = Profile.from_yaml(PROFILE_PATH)
        fresh = Profile.with_generated_secrets()
        for f in GENERATED:
            if not getattr(p, f):
                setattr(p, f, getattr(fresh, f))
        return p
    return Profile.with_generated_secrets()


def save_profile(p: Profile) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_DIR.chmod(0o700)
    tmp = PROFILE_PATH.with_suffix(".tmp")
    tmp.touch(mode=0o600)
    tmp.chmod(0o600)
    tmp.write_text(p.to_yaml())
    tmp.replace(PROFILE_PATH)


def public_profile(p: Profile) -> dict:
    out = {}
    for f in p.__dataclass_fields__:
        if f in SECRET_FIELDS:
            continue
        out[f] = getattr(p, f)
    out["_secrets_set"] = {f: bool(getattr(p, f)) for f in SECRET_FIELDS}
    return out


def apply_update(p: Profile, data: dict) -> None:
    for k, v in data.items():
        if k not in p.__dataclass_fields__ or k in GENERATED:
            continue
        cur = getattr(p, k)
        if k in SECRET_FIELDS:
            if isinstance(v, str) and v.strip():
                setattr(p, k, v.strip())
            elif v is None:          # explicit clear
                setattr(p, k, "")
            continue
        if isinstance(cur, bool):
            setattr(p, k, bool(v))
        elif isinstance(cur, list):
            if isinstance(v, list):
                setattr(p, k, [str(x).strip() for x in v if str(x).strip()])
        elif isinstance(v, (str, int, float)):
            setattr(p, k, str(v).strip())
    if p.vpn_is_custom:
        p.vpn_rotate_hourly = False


def field_errors(p: Profile) -> list[str]:
    """Profile.validate() plus format checks that catch copy/paste slips."""
    errs = p.validate()
    if p.lan_cidr:
        try:
            ipaddress.ip_network(p.lan_cidr, strict=False)
        except ValueError:
            errs.append("The home network range must look like 192.168.1.0/24")
    if p.use_vpn_stack and p.vpn_type == "wireguard" and p.vpn_wg_private_key \
            and not re.fullmatch(r"[A-Za-z0-9+/]{43}=", p.vpn_wg_private_key):
        errs.append("The WireGuard private key should be 44 characters ending in '='")
    if p.use_duckdns:
        if p.duckdns_token and not re.fullmatch(r"[0-9a-fA-F-]{36}", p.duckdns_token):
            errs.append("The DuckDNS token is 36 characters (letters, digits and dashes)")
        for d in filter(None, (x.strip() for x in p.duckdns_domains.split(","))):
            if not re.fullmatch(r"[a-z0-9-]+", d):
                errs.append(f"DuckDNS name '{d}': use only the part before .duckdns.org")
    if p.plex_claim and not p.plex_claim.startswith("claim-"):
        errs.append("A Plex claim code starts with 'claim-'")
    if p.daily_routine_time and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", p.daily_routine_time):
        errs.append("The maintenance time must be HH:MM (24-hour), e.g. 03:00")
    return errs


# Plain-English version of each problem, and the page of the guide that fixes it.
_FRIENDLY = [
    ("lan_ip", "machine", "Enter this computer's address on your home network."),
    ("home network range", "machine", None),
    ("vpn_provider", "vpn", "Choose your VPN provider."),
    ("vpn_type", "vpn", "Choose OpenVPN or WireGuard."),
    ("vpn_wg_private_key / vpn_wg_addresses", "vpn", "Enter your WireGuard private key and address."),
    ("vpn_wg_public_key / vpn_wg_endpoint_ip", "vpn", "Enter your VPN server's public key and IP address."),
    ("vpn_openvpn_config", "vpn", "Enter where your .ovpn file is (and check the file exists)."),
    ("vpn_user / vpn_password", "vpn", "Enter your VPN service username and password."),
    ("WireGuard private key", "vpn", None),
    ("duckdns_token + duckdns_domains", "remote", "Enter your DuckDNS names and token (or choose “Home only”)."),
    ("DuckDNS", "remote", None),
    ("smtp settings", "alerts", "Fill in your email settings (or switch email alerts off)."),
    ("Plex claim", "plex", None),
    ("maintenance time", "care", None),
]


def friendly_errors(p: Profile) -> list[dict]:
    out = []
    for e in field_errors(p):
        step, msg = "review", e
        for key, st, text in _FRIENDLY:
            if key in e:
                step, msg = st, text or e
                break
        out.append({"step": step, "msg": msg})
    return out


# ── connection tests ─────────────────────────────────────────────────────────
def test_duckdns(domains: str, token: str) -> tuple[bool, str]:
    names = ",".join(d.strip() for d in domains.split(",") if d.strip())
    if not names or not token:
        return False, "Enter your DuckDNS names and token first."
    url = ("https://www.duckdns.org/update?" +
           urllib.parse.urlencode({"domains": names, "token": token, "ip": ""}))
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            body = r.read(200).decode(errors="replace").strip()
    except OSError as e:
        return False, f"Could not reach DuckDNS: {e}"
    if body.startswith("OK"):
        return True, f"DuckDNS accepted the token: {names.replace(',', ', ')} now point at this connection."
    return False, ("DuckDNS said KO: the token is wrong, or one of the names is not "
                   "created on your DuckDNS page yet.")


def test_smtp(host: str, port: str, user: str, password: str, to: str, send: bool) -> tuple[bool, str]:
    if not (host and user and password):
        return False, "Fill in the server, address and app password first."
    try:
        port_n = int(port or 587)
        ctx = ssl.create_default_context()
        if port_n == 465:
            s = smtplib.SMTP_SSL(host, port_n, timeout=20, context=ctx)
        else:
            s = smtplib.SMTP(host, port_n, timeout=20)
            s.starttls(context=ctx)
        with s:
            s.login(user, password)
            if send:
                m = EmailMessage()
                m["Subject"] = "Media server setup: test alert"
                m["From"] = user
                m["To"] = to or user
                m.set_content("This is a test from the media server setup. "
                              "Alerts from this machine will look like this.")
                s.send_message(m)
                return True, f"Signed in and sent a test email to {to or user}."
        return True, "Signed in to the mail server."
    except smtplib.SMTPAuthenticationError:
        return False, ("The mail server refused the sign-in. For Gmail, use an App "
                       "Password (not your normal password) — see the links above.")
    except (OSError, smtplib.SMTPException, ValueError) as e:
        return False, f"Could not connect: {e}"


# ── install runner ───────────────────────────────────────────────────────────
class _Tee(io.TextIOBase):
    def __init__(self, sink, orig):
        self.sink, self.orig = sink, orig

    def write(self, s):
        self.orig.write(s)
        self.sink(s)
        return len(s)

    def flush(self):
        self.orig.flush()


class Installer:
    def __init__(self):
        self.lines: list[str] = []
        self.results: list[dict] = []
        self.current = ""
        self.running = False
        self.done = False
        self.failed = 0
        self._buf = ""

    def _sink(self, s: str):
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            line = _mask(line)
            if line.startswith("== ") and line.endswith(" =="):
                self.current = line.strip("= ")
            self.lines.append(line)

    def start(self, p: Profile, sudo_password: str, dry_run: bool) -> tuple[bool, str]:
        from lib.util import Sudo
        if self.running:
            return False, "The install is already running."
        sudo = Sudo(gui_password=sudo_password or None)
        ok, msg = sudo.validate()
        if not ok and not dry_run:
            return False, ("That sudo password was not accepted." if sudo_password
                           else "This account needs its password for sudo: enter it above.")
        self.__init__()
        self.running = True
        threading.Thread(target=self._run, args=(p, sudo, dry_run), daemon=True).start()
        return True, "started"

    def _run(self, p: Profile, sudo, dry_run: bool):
        from installer.cli import component_flags
        from lib.steps import Ctx, run_all
        orig_out, orig_err = sys.stdout, sys.stderr
        sys.stdout = _Tee(self._sink, orig_out)
        sys.stderr = _Tee(self._sink, orig_err)
        try:
            plat = Platform.detect()
            print(f"Detected: {plat.pretty} ({plat.family})" + ("  [DRY RUN]" if dry_run else ""))
            ctx = Ctx(p, plat, sudo, dry_run=dry_run, repo_root=ROOT)
            steps = {n: True for n in ("System packages", "Docker engine", "Start containers")}
            steps.update(component_flags(p))
            for name, ok, msg in run_all(ctx, lambda q: True, steps):
                self.results.append({"name": name, "ok": ok, "msg": _mask(msg)})
                self.failed += 0 if ok else 1
        except Exception as e:  # report, don't kill the server
            print(f"!! installer stopped: {e}")
            self.failed += 1
        finally:
            sys.stdout, sys.stderr = orig_out, orig_err
            self.running, self.done = False, True


_SECRET_VALUES: set[str] = set()


def _mask(s: str) -> str:
    for v in _SECRET_VALUES:
        if v and len(v) >= 6:
            s = s.replace(v, "••••••")
    return s


def service_links(p: Profile) -> list[dict]:
    ip = p.lan_ip or "127.0.0.1"
    out = [{"name": "Status dashboard", "url": "http://127.0.0.1:8099/",
            "tip": "Health of every service, VPN, disks and updates — with fix buttons.",
            "show": p.use_dashboard}]
    if p.use_media_stack:
        out += [
            {"name": "Jellyfin", "url": f"http://{ip}:8096/",
             "tip": "First visit: create your admin user, then add libraries from "
                    f"{p.media_pool}/movies and {p.media_pool}/tv."},
            {"name": "Plex", "url": f"http://{ip}:32400/web",
             "tip": "Sign in with your Plex account and add the same library folders."},
            {"name": "Immich (photos)", "url": f"http://{ip}:2283/",
             "tip": "Create the admin account, then install the Immich phone app to back up photos."},
            {"name": "Overseerr (requests)", "url": f"http://{ip}:5055/",
             "tip": "Sign in with Plex and connect it to Sonarr and Radarr."},
        ]
    if p.use_vpn_stack:
        out += [
            {"name": "qBittorrent", "url": f"http://{ip}:8080/",
             "tip": f"Username {p.qbit_user}; the password is in your saved profile "
                    f"({PROFILE_PATH})."},
            {"name": "Prowlarr (indexers)", "url": "http://127.0.0.1:9696/",
             "tip": "Add your indexers here first; Prowlarr passes them to Sonarr and Radarr."},
            {"name": "Sonarr (TV)", "url": "http://127.0.0.1:8989/",
             "tip": f"Add {p.media_pool}/tv as the root folder and qBittorrent as the download client."},
            {"name": "Radarr (movies)", "url": "http://127.0.0.1:7878/",
             "tip": f"Add {p.media_pool}/movies as the root folder and qBittorrent as the download client."},
            {"name": "Jellyseerr", "url": f"http://{ip}:5056/",
             "tip": "Requests for Jellyfin users: sign in with your Jellyfin admin."},
        ]
    return [x for x in out if x.get("show", True)]


# ── HTTP ─────────────────────────────────────────────────────────────────────
class App:
    def __init__(self, token: str, dry_run: bool):
        self.token = token
        self.dry_run = dry_run
        self.detected = detect()
        self.profile = load_profile()
        self.installer = Installer()
        d, p = self.detected, self.profile
        if not PROFILE_PATH.exists():       # first start: pre-fill what we found
            p.user = d["user"]
            p.lan_ip = d["lan_ip"] or p.lan_ip
            p.lan_cidr = d["lan_cidr"] or p.lan_cidr

    def step(self) -> int:
        with contextlib.suppress(OSError, ValueError):
            return int(json.loads(STEP_PATH.read_text()).get("step", 0))
        return 0


def make_handler(app: App, allowed_hosts: set[str]):
    class H(BaseHTTPRequestHandler):
        server_version = "MediaSetup"

        def log_message(self, fmt, *args):  # keep the terminal quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                             "script-src 'self' 'unsafe-inline'; img-src 'self' data:")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj).encode(), "application/json")

        def _host_ok(self) -> bool:
            return self.headers.get("Host", "") in allowed_hosts

        def _auth(self) -> bool:
            return secrets.compare_digest(self.headers.get("X-Setup-Token", ""), app.token)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 1_000_000:
                return {}
            try:
                return json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return {}

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, b"forbidden", "text/plain")
            path = urllib.parse.urlparse(self.path).path
            if path in ("/", "/index.html"):
                return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if not self._auth():
                return self._json({"error": "missing or wrong token"}, 401)
            if path == "/api/state":
                with _lock:
                    p = app.profile
                    return self._json({
                        "detected": app.detected, "profile": public_profile(p),
                        "errors": friendly_errors(p), "step": app.step(),
                        "dry_run": app.dry_run, "profile_path": str(PROFILE_PATH),
                        "providers": VPN_PROVIDERS,
                        "provider_links": {k: provider_links(k) for k in VPN_PROVIDERS},
                    })
            if path == "/api/install":
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                since = int((q.get("since") or ["0"])[0])
                ins = app.installer
                return self._json({
                    "lines": ins.lines[since:], "next": len(ins.lines),
                    "results": ins.results, "current": ins.current,
                    "running": ins.running, "done": ins.done, "failed": ins.failed,
                    "links": service_links(app.profile) if ins.done else [],
                })
            return self._json({"error": "not found"}, 404)

        def do_POST(self):
            if not self._host_ok() or not self._auth():
                return self._json({"error": "forbidden"}, 403)
            path = urllib.parse.urlparse(self.path).path
            data = self._body()
            if path == "/api/profile":
                with _lock:
                    apply_update(app.profile, data.get("fields") or {})
                    save_profile(app.profile)
                    if "step" in data:
                        STEP_PATH.write_text(json.dumps({"step": int(data["step"])}))
                    return self._json({"profile": public_profile(app.profile),
                                       "errors": friendly_errors(app.profile)})
            if path == "/api/test/duckdns":
                tok = data.get("token") or app.profile.duckdns_token
                ok, msg = test_duckdns(data.get("domains", ""), tok)
                return self._json({"ok": ok, "message": msg})
            if path == "/api/test/smtp":
                pw = data.get("password") or app.profile.smtp_pass
                ok, msg = test_smtp(data.get("host", ""), data.get("port", ""),
                                    data.get("user", ""), pw, data.get("to", ""),
                                    bool(data.get("send")))
                return self._json({"ok": ok, "message": msg})
            if path == "/api/install":
                with _lock:
                    errs = [e["msg"] for e in friendly_errors(app.profile)]
                    if errs:
                        return self._json({"ok": False, "message": "Fix these first: " + " ".join(errs)})
                    p = app.profile
                    _SECRET_VALUES.update(str(getattr(p, f)) for f in SECRET_FIELDS)
                    pw = data.get("sudo_password") or ""
                    _SECRET_VALUES.add(pw)
                    ok, msg = app.installer.start(p, pw, app.dry_run)
                return self._json({"ok": ok, "message": msg})
            return self._json({"error": "not found"}, 404)

    return H


def main() -> int:
    ap = argparse.ArgumentParser(description="Guided setup in your browser")
    ap.add_argument("--port", type=int, default=0, help="port (default: a free one)")
    ap.add_argument("--no-browser", action="store_true", help="don't open a browser")
    ap.add_argument("--dry-run", action="store_true", help="go through it all, change nothing")
    ap.add_argument("--remote", action="store_true",
                    help="listen on this machine's LAN address (for a server without a screen)")
    args = ap.parse_args()

    # Show the address at once even when the output goes to a log or a pipe.
    sys.stdout.reconfigure(line_buffering=True)
    if os.geteuid() == 0:
        print("Run the setup as your normal user (it asks for sudo when it needs it), not as root.")
        return 1
    token = secrets.token_urlsafe(24)
    app = App(token, args.dry_run)
    bind = app.detected["lan_ip"] if args.remote and app.detected["lan_ip"] else "127.0.0.1"
    srv = ThreadingHTTPServer((bind, args.port), None)
    port = srv.server_address[1]
    hosts = {f"{bind}:{port}"} | ({f"127.0.0.1:{port}", f"localhost:{port}"} if bind == "127.0.0.1" else set())
    srv.RequestHandlerClass = make_handler(app, hosts)
    url = f"http://{bind}:{port}/#{token}"

    print("\n  Media server setup is running.")
    print(f"  Open: {url}")
    if args.remote:
        print("  (Reachable from your home network. The address includes a one-time key —"
              " don't share it.)")
    elif not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        print("  No screen here? From your own computer run:\n"
              f"      ssh -L {port}:127.0.0.1:{port} {app.detected['user']}@{app.detected['lan_ip'] or '<this-machine>'}\n"
              f"  then open http://127.0.0.1:{port}/#{token}\n"
              "  (or restart this with --remote)")
    print("  Press Ctrl+C here to stop.\n")
    if not args.no_browser and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped. Your answers are saved; run setup again to continue.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
