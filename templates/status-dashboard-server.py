#!/usr/bin/env python3
"""
status-dashboard-server.py — serves the desktop status dashboard and executes
its one-click remediations.

Binds loopback only. It runs real repair commands, so the handler set is a
closed whitelist keyed by id: the page can ask for "docker_restart" with a
container name, and nothing else. No shell strings ever come from the client —
arguments are validated against live system state (a container name must match
an actual container) and every command is run as an argv list, never through a
shell.

Deliberately NOT offered as auto-fixes: reboot, disk cleanup, anything that
deletes media. Those stay manual.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from status_keys import load_env, load_netns

ROOT = Path.home() / ".local/share/status-dashboard"
BIN = Path.home() / ".local/bin"
COMPOSE_DIR = Path.home() / "docker/vpn-stack"
PORT = 8099
BIND = "127.0.0.1"
MAX_BODY = 64 * 1024          # the largest request the page ever sends is ~4 KB
# Addresses the page is opened on. Anything else in the Host header is a DNS-rebinding
# attempt (a web page that pointed its own name at 127.0.0.1) and is refused.
ALLOWED_HOSTS = {f"{BIND}:{PORT}", f"localhost:{PORT}"}
# The only files served. The folder also holds the dashboard's Chrome profile
# (cookies) and old backups, which must never be readable over HTTP (2026-12-17).
STATIC_FILES = {"/", "/index.html", "/status.json", "/VERSION"}

# API keys live in ~/.config/status-dashboard/media-keys.env (chmod 600) rather
# than in this group-readable script. See status-keys.py.
PROWLARR = {"url": "http://localhost:9696",
            "key": load_env().get("PROWLARR_KEY", "")}

# Containers sharing the VPN hub's netns. Recreating the hub alone silently
# strips networking from the others, so they are always brought up together.
# Shared with status-collect.py via netns-group.json — edit there, not here.
_NETNS_HUB, NETNS_GROUP = load_netns()

_lock = threading.Lock()          # one repair at a time
_running = {"id": None, "since": 0}

# State of the current/last repair batch, polled by the page via /api/job.
_job_lock = threading.Lock()
_job = {"running": False, "done": False, "results": [], "total": 0,
        "started": 0, "current": None, "error": None, "cancelled": False}

# Cancel support. Commands started from the repair worker thread are tracked
# here (each in its own process group) so /api/cancel can stop them; the
# worker then skips whatever is still queued.
_job_thread = threading.local()
_job_procs = set()
_cancel = threading.Event()


# ── helpers ──────────────────────────────────────────────────────────────────
def sh(argv, timeout=300):
    """Run an argv list (never a shell string); return (rc, combined output).

    Inside a repair job the command gets its own process group and is
    registered in _job_procs, so a Cancel can stop it and everything it
    spawned (sudo relays the signal to its root child)."""
    in_job = getattr(_job_thread, "active", False)
    if in_job and _cancel.is_set():
        return 130, "cancelled before it started"
    try:
        p = subprocess.Popen(argv, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True,
                             start_new_session=True)
    except Exception as e:  # noqa: BLE001
        return 1, f"{type(e).__name__}: {e}"
    if in_job:
        _job_procs.add(p)
        if _cancel.is_set():        # cancel landed between start and register
            threading.Thread(target=_kill_group, args=(p,), daemon=True).start()
    try:
        out, _ = p.communicate(timeout=timeout)
        if in_job and _cancel.is_set():
            return 130, ((out or "").strip() + "\n\ncancelled by user").strip()
        return p.returncode, (out or "").strip()
    except subprocess.TimeoutExpired:
        _kill_group(p)
        p.communicate()
        return 124, f"timed out after {timeout}s: {shlex.join(argv)}"
    finally:
        _job_procs.discard(p)


def _kill_group(p, grace=8):
    """SIGTERM the command's whole process group, SIGKILL if it lingers."""
    try:
        os.killpg(p.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    try:
        p.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def known_containers():
    rc, out = sh(["docker", "ps", "-a", "--format", "{{.Names}}"], timeout=30)
    return set(out.split()) if rc == 0 else set()


def valid_container(name):
    """A container name is only accepted if docker actually reports it."""
    if not name or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name):
        return False
    return name in known_containers()


def recollect():
    """Refresh status.json so the page reflects the repair immediately."""
    return sh(["python3", str(BIN / "status-collect.py")], timeout=180)


# ── live host numbers ────────────────────────────────────────────────────────
# status.json is rewritten every 10 s, which is right for containers and apps
# but too slow for a CPU or memory gauge. The page polls this every 2 s for
# the cheap host readings, taken with the collector's own functions so the two
# can never disagree about what a number means.
_live_lock = threading.Lock()
_live = {"mod": None, "cpu": None, "at": 0.0, "data": None}


def live_status():
    with _live_lock:
        now = time.time()
        if _live["data"] and now - _live["at"] < 1:
            return _live["data"]      # several open pages share one reading
        c = _live["mod"]
        if c is None:
            spec = importlib.util.spec_from_file_location(
                "status_collect", BIN / "status-collect.py")
            c = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(c)
            _live["mod"] = c
        prev, cur = _live["cpu"], c.cpu_read()
        if prev is None or now - _live["at"] > 30:
            # first call, or nobody has looked for a while: a busy% measured
            # over the whole gap would be an average, not a reading
            prev = cur
            time.sleep(0.25)
            cur = c.cpu_read()
        load = os.getloadavg()
        data = {
            "epoch": now,
            "host": {
                "uptime_seconds": int(float(
                    Path("/proc/uptime").read_text().split()[0])),
                "load": {"1": load[0], "5": load[1], "15": load[2],
                         "ncpu": os.cpu_count() or 1},
                "cpu": c.cpu_usage(prev, cur),
                "memory": c.collect_memory(),
                "gpu": c.collect_gpu(),
                "sensors": c.collect_sensors(),
                "power": c.collect_power(),
            },
            "disks": c.collect_disks(),
        }
        _live.update(cpu=cur, at=now, data=data)
        return data


# ── fix handlers ─────────────────────────────────────────────────────────────
def fix_docker_start(args):
    n = args.get("name")
    if not valid_container(n):
        return False, f"unknown container: {n!r}"
    rc, out = sh(["docker", "start", n], timeout=120)
    return rc == 0, out or f"started {n}"


def fix_docker_restart(args):
    n = args.get("name")
    if not valid_container(n):
        return False, f"unknown container: {n!r}"
    # Restarting the hub alone breaks its netns siblings — route to the group.
    if n == _NETNS_HUB:
        return fix_vpn_recreate({})
    rc, out = sh(["docker", "restart", n], timeout=180)
    return rc == 0, out or f"restarted {n}"


def fix_vpn_recreate(args):
    if not COMPOSE_DIR.is_dir():
        return False, f"compose dir not found: {COMPOSE_DIR}"
    present = known_containers()
    group = [c for c in [_NETNS_HUB] + NETNS_GROUP if c in present]
    rc, out = sh(["docker", "compose", "--project-directory", str(COMPOSE_DIR),
                  "up", "-d", "--force-recreate"] + group, timeout=420)
    return rc == 0, out or f"recreated: {', '.join(group)}"


def fix_vpn_rotate(args):
    script = BIN / "gluetun-rotate.sh"
    if not script.exists():
        return False, "gluetun-rotate.sh not found"
    rc, out = sh(["bash", str(script)], timeout=180)
    return rc == 0, out or "VPN exit rotated"


def fix_vpn_fastest(args):
    script = BIN / "gluetun-fastest.sh"
    if not script.exists():
        return False, "gluetun-fastest.sh not found"
    # Up to 5 reconnect cycles at ~2.5min worst case each = budget generously.
    rc, out = sh(["bash", str(script)], timeout=780)
    return rc == 0, out or "settled on fastest exit found"


def fix_selfheal(args):
    script = BIN / "media-stack-selfheal.py"
    if not script.exists():
        return False, "media-stack-selfheal.py not found"
    rc, out = sh(["python3", str(script)], timeout=900)
    return rc == 0, out[-4000:] or "self-heal complete"


def fix_prowlarr_testall(args):
    # Prowlarr answers testall with HTTP 400 whenever *any* indexer fails
    # validation — but the body still carries the full per-indexer result, so
    # the error body is the payload we want, not a failure to report.
    req = urllib.request.Request(
        f"{PROWLARR['url']}/api/v1/indexer/testall", data=b"", method="POST",
        headers={"X-Api-Key": PROWLARR["key"]})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            body = r.read().decode()
    except urllib.error.HTTPError as e:
        body = e.read().decode()
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"

    try:
        data = json.loads(body or "[]")
    except Exception:
        return False, f"unparseable response: {body[:300]}"

    names = {}
    try:
        nreq = urllib.request.Request(f"{PROWLARR['url']}/api/v1/indexer",
                                      headers={"X-Api-Key": PROWLARR["key"]})
        with urllib.request.urlopen(nreq, timeout=60) as r:
            names = {i["id"]: i.get("name", str(i["id"]))
                     for i in json.loads(r.read().decode())}
    except Exception:
        pass

    bad = []
    for x in data:
        if x.get("isValid"):
            continue
        why = "; ".join(f.get("errorMessage", "")
                        for f in x.get("validationFailures", []))
        bad.append(f"{names.get(x.get('id'), x.get('id'))}: {why[:120]}")
    if bad:
        return False, (f"{len(bad)} of {len(data)} indexers still failing:\n  "
                       + "\n  ".join(bad))
    return True, f"all {len(data)} indexers passed"


def _exit_ip():
    rc, out = sh(["docker", "logs", "--tail", "200", "gluetun"], timeout=30)
    ips = re.findall(r"Public IP address is ([0-9a-fA-F.:]+)", out)
    return ips[-1] if ips else None


def fix_cloudflare_unblock(args):
    """A Cloudflare 1006/1007/1008/1015 is an IP/range ban, so the only remedy
    is a different exit IP. Rotate, confirm the host actually lets us back in,
    and retry up to a few times — consecutive IPs often sit in the same banned
    range, which is exactly why a single rotation is not enough."""
    host = args.get("host") or ""
    if host and not re.fullmatch(r"[A-Za-z0-9.\-]{3,120}", host):
        return False, f"refusing suspicious host: {host!r}"

    script = BIN / "gluetun-rotate.sh"
    if not script.exists():
        return False, "gluetun-rotate.sh not found"

    log = []
    before = _exit_ip()
    log.append(f"exit IP before: {before or 'unknown'}")

    for attempt in range(1, 4):
        rc, out = sh(["bash", str(script)], timeout=240)
        if rc != 0:
            log.append(f"attempt {attempt}: rotation failed — {out[:200]}")
            break
        time.sleep(12)
        now = _exit_ip()
        log.append(f"attempt {attempt}: exit IP now {now or 'unknown'}")

        if not host:
            break
        # Probe from inside the VPN namespace; a 403 means still banned.
        rc2, body = sh(["docker", "exec", "qbittorrent", "sh", "-c",
                        f"wget -S -qO- -T15 https://{host}/ 2>&1 | head -3"],
                       timeout=60)
        if "403" not in body:
            log.append(f"{host} no longer returns 403 — unblocked")
            break
        log.append(f"{host} still 403 on this IP")
    else:
        log.append("exhausted 3 rotations; the whole provider range looks banned")

    ok_test, test_out = fix_prowlarr_testall({})
    log.append(test_out)
    return ok_test, "\n".join(log)


def fix_apt_upgrade(args):
    """Install pending updates. The id says apt for history's sake; on Fedora,
    Arch and openSUSE it runs that distro's upgrade through
    daily-routine-distro.sh, the same function the nightly routine uses."""
    if not shutil.which("apt-get"):
        rc, out = sh(["bash", str(BIN / "daily-routine-distro.sh"), "upgrade"],
                     timeout=3600)
        (ROOT / "updates-cache.json").unlink(missing_ok=True)   # recount now
        return rc == 0, out[-3800:].strip() or "upgrade complete"
    # Both commands are in the NOPASSWD sudoers entry verbatim.
    rc, out = sh(["sudo", "-n", "/usr/bin/apt-get", "update"], timeout=300)
    rc2, out2 = sh(["sudo", "-n", "/usr/bin/apt-get", "-y", "upgrade"], timeout=1800)
    return rc2 == 0, (out[-800:] + "\n" + out2[-3000:]).strip()


def fix_daily_routine_quick(args):
    script = BIN / "daily-routine.sh"
    if not script.exists():
        return False, "daily-routine.sh not found"
    rc, out = sh(["bash", str(script), "--quick"], timeout=1800)
    return rc == 0, out[-4000:] or "daily routine (quick) complete"


_SCHEDULE_FREQUENCIES = ("daily", "weekly", "monthly", "yearly")
_TIME_RE = re.compile(r"^([01]?[0-9]|2[0-3]):([0-5][0-9])$")


def _cron_expr(frequency, hh, mm):
    if frequency == "weekly":
        return f"{mm} {hh} * * 0"
    if frequency == "monthly":
        return f"{mm} {hh} 1 * *"
    if frequency == "yearly":
        return f"{mm} {hh} 1 1 *"
    return f"{mm} {hh} * * *"


def set_daily_routine_schedule(frequency, time_str):
    """Live schedule change for the nightly self-heal routine, from the
    dashboard -- rewrites just the daily-routine.sh line in this user's own
    crontab (this server already runs as the desktop user, same as the
    installer's own install_cron step -- no sudo/-u needed), leaving every
    other cron entry (duckdns updater, wastebin emptier, gluetun rotate)
    untouched."""
    if frequency not in _SCHEDULE_FREQUENCIES:
        return False, f"unknown frequency {frequency!r}"
    m = _TIME_RE.match(time_str or "")
    if not m:
        return False, "time must be HH:MM (24h)"
    hh, mm = m.group(1), m.group(2)
    script = BIN / "daily-routine.sh"
    if not script.exists():
        return False, f"{script} not found -- is the daily routine installed?"
    expr = _cron_expr(frequency, hh, mm)
    rc, out = sh(["crontab", "-l"], timeout=15)
    lines = out.splitlines() if rc == 0 else []
    script_str = str(script)
    new_line = f"{expr} {script_str}"
    replaced = False
    kept = []
    for line in lines:
        # Match the daily-routine.sh line specifically (not the --quick
        # variant some fixes invoke ad hoc, and not any other script).
        stripped = line.strip()
        if stripped.endswith(script_str) and "--quick" not in stripped:
            if not replaced:
                kept.append(new_line)
                replaced = True
            continue
        kept.append(line)
    if not replaced:
        kept.append(new_line)
    new_crontab = "\n".join(kept).strip("\n") + "\n"
    p = subprocess.run(["crontab", "-"], input=new_crontab, capture_output=True,
                       text=True, timeout=15)
    if p.returncode != 0:
        return False, (p.stderr or p.stdout or "crontab install failed").strip()
    return True, f"scheduled {frequency} at {hh}:{mm} (cron: {expr})"


def fix_topgrade(args):
    """Claude Code / Claude Code Plugins / OpenCode only — apt/snap/firmware/
    containers are disabled in ~/.config/topgrade.toml since daily-routine.sh
    already covers those with its own verify+rollback logic."""
    if not shutil.which("topgrade"):
        return False, "topgrade not installed"
    rc, out = sh(["topgrade", "-y", "--notify-end", "never"], timeout=600)
    return rc == 0, out[-4000:] or "topgrade complete"


UPDATES_STATE_DIR = Path.home() / ".dbmedia/state/docker-updates"


def fix_docker_update_apply(args):
    """Recreate a container flagged by docker-update-gate.py's nightly check.
    gluetun takes its whole netns sibling group with it — same safety fix as
    the old auto-apply loop, just now behind this button instead of running
    unconditionally at 3am (see daily-routine.sh §11, 2026-09-26)."""
    n = args.get("name")
    if not valid_container(n):
        return False, f"unknown container: {n!r}"
    if not (UPDATES_STATE_DIR / f"{n}.json").exists():
        return False, f"no pending update flagged for {n!r}"
    rc, out = sh(["python3", str(BIN / "docker-update-gate.py"), "apply", n], timeout=420)
    return rc == 0, out or f"{n} updated"


def fix_docker_update_skip(args):
    n = args.get("name")
    if not valid_container(n):
        return False, f"unknown container: {n!r}"
    if not (UPDATES_STATE_DIR / f"{n}.json").exists():
        return False, f"no pending update flagged for {n!r}"
    rc, out = sh(["python3", str(BIN / "docker-update-gate.py"), "skip", n], timeout=30)
    return rc == 0, out or f"{n} update skipped"


def fix_app_update_apply(args):
    """Install the project update the popup offered (app-update.py apply):
    fast-forward the installer checkout, re-render scripts + this page with
    the saved setup answers, restart this server. No sudo involved."""
    rc, out = sh(["python3", str(BIN / "app-update.py"), "apply"], timeout=900)
    return rc == 0, out or "updated"


def fix_app_update_skip(args):
    rc, out = sh(["python3", str(BIN / "app-update.py"), "skip"], timeout=30)
    return rc == 0, out or "skipped"


def fix_app_update_check(args):
    rc, out = sh(["python3", str(BIN / "app-update.py"), "check"], timeout=120)
    return rc == 0, out or "checked"


def fix_restart_unit(args):
    """Only user units — system units would need a password prompt nobody sees."""
    unit = args.get("unit", "")
    if not re.fullmatch(r"[A-Za-z0-9@_.\\-]{1,80}\.(service|timer|socket)", unit):
        return False, f"refusing suspicious unit name: {unit!r}"
    rc, out = sh(["systemctl", "--user", "restart", unit], timeout=120)
    if rc == 0:
        return True, f"restarted user unit {unit}"
    return False, (out or "failed")[:600] + \
        "\n(system-level units must be restarted manually with sudo)"


# ── change VPN provider ──────────────────────────────────────────────────────
# What the dashboard's "Change provider" dialog drives. gluetun's settings are
# the VPN_* / OPENVPN_* / WIREGUARD_* lines of the vpn-stack .env file; changing
# provider means rewriting those and recreating gluetun together with every
# container that shares its network namespace (recreating gluetun alone leaves
# the others attached to a namespace that no longer exists).
VPN_PROVIDERS = {
    "airvpn": "AirVPN", "cyberghost": "CyberGhost", "expressvpn": "ExpressVPN",
    "fastestvpn": "FastestVPN", "giganews": "Giganews", "hidemyass": "HideMyAss",
    "ipvanish": "IPVanish", "ivpn": "IVPN", "mullvad": "Mullvad",
    "nordvpn": "NordVPN", "perfect privacy": "Perfect Privacy",
    "privado": "Privado", "private internet access": "Private Internet Access",
    "privatevpn": "PrivateVPN", "protonvpn": "Proton VPN", "purevpn": "PureVPN",
    "slickvpn": "SlickVPN", "surfshark": "Surfshark", "torguard": "TorGuard",
    "vpnsecure": "VPNSecure", "vpn unlimited": "VPN Unlimited",
    "vyprvpn": "VyprVPN", "windscribe": "Windscribe", "custom": "Custom / my own server",
}
_VPN_ENV_KEYS = (
    "VPN_SERVICE_PROVIDER", "VPN_TYPE", "OPENVPN_USER", "OPENVPN_PASSWORD",
    "OPENVPN_CUSTOM_CONFIG", "WIREGUARD_PRIVATE_KEY", "WIREGUARD_ADDRESSES",
    "WIREGUARD_PRESHARED_KEY", "WIREGUARD_PUBLIC_KEY", "WIREGUARD_ENDPOINT_IP",
    "WIREGUARD_ENDPOINT_PORT", "SERVER_COUNTRIES")
_ENV_FILE = COMPOSE_DIR / ".env"
_COMPOSE_FILE = COMPOSE_DIR / "docker-compose.yml"
_VPN_NAME_FILE = Path.home() / ".config/status-dashboard/vpn-name"
_WG_KEY = re.compile(r"[A-Za-z0-9+/]{43}=")
_WG_ADDRS = re.compile(r"[0-9A-Fa-f:./, ]{7,120}")
_IPV4 = re.compile(r"(?:\d{1,3}\.){3}\d{1,3}")


def _env_unquote(v):
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        v = v[1:-1].replace("\\'", "'") if v[0] == "'" else v[1:-1]
    return v


def _env_quote(v):
    """Single quotes: docker compose reads those literally, so a password
    containing $ or # is not interpolated or cut short."""
    if re.fullmatch(r"[A-Za-z0-9_.,:/@+=-]*", v):
        return v
    return "'" + v.replace("'", "\\'") + "'"


def _read_env_file():
    env = {}
    try:
        for line in _ENV_FILE.read_text().splitlines():
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                k, _, v = s.partition("=")
                env[k.strip()] = _env_unquote(v)
    except OSError:
        pass
    return env


def vpn_provider_info():
    """Current provider for the dialog. Never returns a credential -- only
    whether one is stored, so the form can say "leave blank to keep"."""
    env = _read_env_file()
    try:
        name = _VPN_NAME_FILE.read_text().strip()
    except OSError:
        name = ""
    return {
        "provider": env.get("VPN_SERVICE_PROVIDER", "").lower(),
        "type": (env.get("VPN_TYPE") or "openvpn").lower(),
        "countries": env.get("SERVER_COUNTRIES", ""),
        "name": name,
        "has_openvpn_login": bool(env.get("OPENVPN_USER")),
        "has_wireguard_key": bool(env.get("WIREGUARD_PRIVATE_KEY")),
        "providers": [{"id": k, "label": v} for k, v in VPN_PROVIDERS.items()],
    }


def _vpn_change_plan(a, current):
    """Validate the dialog's fields. Returns (env, ovpn_text, name) or raises
    ValueError with a message for the person who filled the form in."""
    def field(key, limit=400):
        v = a.get(key, "")
        if not isinstance(v, str) or len(v) > limit or re.search(r"[\r\n\0]", v):
            raise ValueError(f"{key}: not a usable value")
        return v.strip()

    provider = field("provider").lower()
    if provider not in VPN_PROVIDERS:
        raise ValueError("pick a provider from the list")
    vtype = field("type").lower()
    if vtype not in ("openvpn", "wireguard"):
        raise ValueError("connection type must be OpenVPN or WireGuard")
    custom = provider == "custom"
    same = (provider == current.get("VPN_SERVICE_PROVIDER", "").lower()
            and vtype == (current.get("VPN_TYPE") or "openvpn").lower())
    env = {k: "" for k in _VPN_ENV_KEYS}
    env["VPN_SERVICE_PROVIDER"], env["VPN_TYPE"] = provider, vtype
    ovpn = None

    if vtype == "openvpn":
        user, password = field("openvpn_user"), field("openvpn_password")
        if not user and not password and same:
            # same provider, credentials left blank: keep the stored ones
            user = current.get("OPENVPN_USER", "")
            password = current.get("OPENVPN_PASSWORD", "")
        if custom:
            ovpn = a.get("ovpn", "")
            if not isinstance(ovpn, str) or len(ovpn) > 65536:
                raise ValueError("the .ovpn file is missing or too large")
            if not re.search(r"^\s*remote\s+\S+", ovpn, re.M):
                if not (same and (COMPOSE_DIR / "gluetun-custom/custom.ovpn").exists()):
                    raise ValueError("paste the contents of your .ovpn file "
                                     "(it has to contain a 'remote' line)")
                ovpn = None            # keep the one already installed
            env["OPENVPN_CUSTOM_CONFIG"] = "/gluetun/custom/custom.ovpn"
        elif not (user and password):
            raise ValueError("this provider needs its OpenVPN username and "
                             "password (the service credentials from its "
                             "manual-setup page, not your account login)")
        env["OPENVPN_USER"], env["OPENVPN_PASSWORD"] = user, password
    else:
        key = field("wg_private_key")
        addrs = field("wg_addresses")
        psk = field("wg_preshared_key")
        if not key and same:
            key = current.get("WIREGUARD_PRIVATE_KEY", "")
            addrs = addrs or current.get("WIREGUARD_ADDRESSES", "")
            psk = psk or current.get("WIREGUARD_PRESHARED_KEY", "")
        if not _WG_KEY.fullmatch(key):
            raise ValueError("WireGuard private key is missing or not a key")
        if not _WG_ADDRS.fullmatch(addrs):
            raise ValueError("WireGuard address is missing (e.g. 10.64.222.21/32)")
        if psk and not _WG_KEY.fullmatch(psk):
            raise ValueError("WireGuard pre-shared key is not a key")
        env.update(WIREGUARD_PRIVATE_KEY=key, WIREGUARD_ADDRESSES=addrs,
                   WIREGUARD_PRESHARED_KEY=psk)
        if custom:
            pub, ip, port = (field("wg_public_key"), field("wg_endpoint_ip"),
                             field("wg_endpoint_port") or "51820")
            if not _WG_KEY.fullmatch(pub):
                raise ValueError("the server's WireGuard public key is missing or not a key")
            if not _IPV4.fullmatch(ip):
                raise ValueError("the server address must be an IP address "
                                 "(gluetun does not accept a hostname here)")
            if not (port.isdigit() and 0 < int(port) < 65536):
                raise ValueError("the server port must be a number")
            env.update(WIREGUARD_PUBLIC_KEY=pub, WIREGUARD_ENDPOINT_IP=ip,
                       WIREGUARD_ENDPOINT_PORT=port)

    if not custom:
        countries = field("countries", 200)
        if countries and not re.fullmatch(r"[A-Za-z .,'()-]+", countries):
            raise ValueError("countries: names separated by commas, e.g. Netherlands, Sweden")
        env["SERVER_COUNTRIES"] = countries
    name = field("name", 40)
    if name and not re.fullmatch(r"[\w .,'()&+-]+", name):
        raise ValueError("name: letters, digits and simple punctuation only")
    return env, ovpn, name


def _compose_with_vpn_vars(text, env, need_custom_mount):
    """The compose file as it must be for `env` to reach gluetun: an install
    made before WireGuard/custom support only passes the OpenVPN variables
    through. Returns the (possibly unchanged) text, or raises ValueError when
    the file is not laid out the way the installer writes it."""
    lines = text.splitlines()
    anchor = next((i for i, l in enumerate(lines)
                   if re.match(r"\s*- VPN_TYPE=", l)), None)
    if anchor is None:
        raise ValueError("docker-compose.yml has no gluetun VPN_TYPE line to "
                         "extend -- edit it by hand or re-run the installer")
    indent = re.match(r"\s*", lines[anchor]).group(0)
    add = [f"{indent}- {k}=${{{k}:-}}" for k, v in env.items()
           if v and not re.search(rf"^\s*- {k}=", text, re.M)]
    lines[anchor + 1:anchor + 1] = add
    if need_custom_mount and "/gluetun/custom" not in text:
        vol = next((i for i, l in enumerate(lines)
                    if re.match(r"\s*- gluetun_data:/gluetun\s*$", l)), None)
        if vol is None:
            raise ValueError("docker-compose.yml has no gluetun volume list to "
                             "add the .ovpn file to -- re-run the installer")
        vindent = re.match(r"\s*", lines[vol]).group(0)
        lines.insert(vol + 1, f"{vindent}- ./gluetun-custom:/gluetun/custom:ro")
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def _env_file_with(env):
    """.env with the VPN keys replaced and everything else left as it is."""
    try:
        old = _ENV_FILE.read_text().splitlines()
    except OSError:
        old = []
    out, seen = [], set()
    for line in old:
        k = line.partition("=")[0].strip()
        if k in env and not line.lstrip().startswith("#"):
            if k not in seen:
                out.append(f"{k}={_env_quote(env[k])}")
                seen.add(k)
            continue
        out.append(line)
    out += [f"{k}={_env_quote(v)}" for k, v in env.items() if k not in seen and v]
    return "\n".join(out) + "\n"


def _vpn_group_up():
    present = known_containers()
    group = [c for c in [_NETNS_HUB] + NETNS_GROUP if c in present]
    return sh(["docker", "compose", "--project-directory", str(COMPOSE_DIR),
               "up", "-d", "--force-recreate"] + (group or [_NETNS_HUB]),
              timeout=600)


def _vpn_exit_ip(wait=150):
    """The tunnel's public address once it connects, or '' after `wait` s."""
    end = time.time() + wait
    while time.time() < end:
        if _cancel.is_set():
            return ""
        rc, out = sh(["docker", "exec", _NETNS_HUB, "wget", "-qO-",
                      "--timeout=8", "https://api.ipify.org"], timeout=20)
        ip = out.strip()
        if rc == 0 and re.fullmatch(r"[0-9A-Fa-f:.]{3,45}", ip):
            return ip
        time.sleep(5)
    return ""


def fix_vpn_change_provider(args):
    if not _ENV_FILE.is_file() or not _COMPOSE_FILE.is_file():
        return False, f"no VPN stack found in {COMPOSE_DIR}"
    current = _read_env_file()
    try:
        env, ovpn, name = _vpn_change_plan(args, current)
        old_compose = _COMPOSE_FILE.read_text()
        new_compose = _compose_with_vpn_vars(old_compose, env, ovpn is not None
                                             or bool(env["OPENVPN_CUSTOM_CONFIG"]))
    except ValueError as e:
        return False, str(e)

    label = VPN_PROVIDERS[env["VPN_SERVICE_PROVIDER"]]
    old_env = _ENV_FILE.read_text()
    old_ip = _vpn_exit_ip(wait=1)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    custom_file = COMPOSE_DIR / "gluetun-custom/custom.ovpn"
    old_ovpn = custom_file.read_text() if custom_file.exists() else None

    def write(env_text, compose_text, ovpn_text):
        tmp = _ENV_FILE.with_name(".env.new")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(env_text)
        tmp.replace(_ENV_FILE)
        if compose_text != _COMPOSE_FILE.read_text():
            _COMPOSE_FILE.write_text(compose_text)
        if ovpn_text is not None:
            custom_file.parent.mkdir(parents=True, exist_ok=True)
            custom_file.write_text(ovpn_text)
            custom_file.chmod(0o600)

    # Keep what worked: the dated copies stay on disk, and a new VPN that
    # does not connect is undone below without being asked.
    bak = _ENV_FILE.with_name(f".env.bak-{stamp}")
    bak.write_text(old_env)
    bak.chmod(0o600)
    if new_compose != old_compose:
        _COMPOSE_FILE.with_name(f"docker-compose.yml.bak-{stamp}").write_text(old_compose)

    def restore(why):
        write(old_env, old_compose, old_ovpn)
        rc, _ = _vpn_group_up()
        back = _vpn_exit_ip() if rc == 0 else ""
        tail = (f"The previous VPN was put back and is connected again ({back})."
                if back else
                "The previous settings were put back, but the VPN has not "
                "reconnected yet -- use 'Recreate VPN group' if it stays down.")
        return False, f"{why}\n{tail}"

    write(_env_file_with(env), new_compose, ovpn)
    rc, out = sh(["docker", "compose", "--project-directory", str(COMPOSE_DIR),
                  "config", "-q"], timeout=60)
    if rc != 0:
        write(old_env, old_compose, old_ovpn)
        return False, ("docker compose rejected the new settings, nothing was "
                       f"restarted:\n{out[-600:]}")
    rc, out = _vpn_group_up()
    if rc != 0:
        return restore(f"The VPN containers did not start with {label}:\n{out[-600:]}")
    ip = _vpn_exit_ip()
    if not ip:
        _, logs = sh(["docker", "logs", "--tail", "25", _NETNS_HUB], timeout=30)
        return restore(f"{label} did not connect within 2½ minutes. gluetun's "
                       f"last lines:\n{logs[-1500:]}")
    try:
        if name:
            _VPN_NAME_FILE.parent.mkdir(parents=True, exist_ok=True)
            _VPN_NAME_FILE.write_text(name + "\n")
        else:
            _VPN_NAME_FILE.unlink(missing_ok=True)
    except OSError:
        pass
    return True, (f"Now connected through {name or label} "
                  f"({env['VPN_TYPE']}), exit address {ip}"
                  + (f" (was {old_ip})" if old_ip and old_ip != ip else "")
                  + f". The previous settings are saved as {bak.name}.")


FIXES = {
    "docker_start": fix_docker_start,
    "docker_restart": fix_docker_restart,
    "vpn_recreate": fix_vpn_recreate,
    "vpn_rotate": fix_vpn_rotate,
    "vpn_fastest": fix_vpn_fastest,
    "vpn_change_provider": fix_vpn_change_provider,
    "selfheal": fix_selfheal,
    "prowlarr_testall": fix_prowlarr_testall,
    "cloudflare_unblock": fix_cloudflare_unblock,
    "apt_upgrade": fix_apt_upgrade,
    "daily_routine_quick": fix_daily_routine_quick,
    "restart_unit": fix_restart_unit,
    "docker_update_apply": fix_docker_update_apply,
    "docker_update_skip": fix_docker_update_skip,
    "app_update_apply": fix_app_update_apply,
    "app_update_skip": fix_app_update_skip,
    "app_update_check": fix_app_update_check,
    "topgrade": fix_topgrade,
}


def run_fix(fix_id, args):
    handler = FIXES.get(fix_id)
    if handler is None:
        return {"id": fix_id, "ok": False, "output": f"unknown fix id: {fix_id}"}
    t0 = time.time()
    try:
        ok, output = handler(args or {})
    except Exception as e:  # noqa: BLE001
        ok, output = False, f"{type(e).__name__}: {e}"
    return {"id": fix_id, "ok": bool(ok), "output": output,
            "seconds": round(time.time() - t0, 1)}


# ── terminal panes ───────────────────────────────────────────────────────────
# Offered in the dashboard's pane picker. "needs" is the command that has to
# exist for the entry to be listed, so a machine without htop simply does not
# show it rather than opening a pane that immediately dies. Ids must match the
# whitelist in dashboard-pane.sh. "group" drives the picker's section headers
# (agent / paid / free / local / system) and, for "paid"/"free", which env-var
# key in model-pricing.json (written nightly by ai-panes-check.py) prices it.
PANES = [
    ("claude",  "Claude Code",     "claude",     "agent", None),
    ("opencode","opencode",        "opencode",   "agent", None),
    # Best available paid model per remaining major provider (OpenAI/Google/
    # Tencent) — re-picked nightly by ai-panes-check.py. Deliberately paid;
    # every query bills the OpenRouter account.
    ("gpt",     "ChatGPT",         "curl",       "paid",  "CHATGPT_MODEL"),
    ("gm",      "Gemini",          "curl",       "paid",  "GEMINI_MODEL"),
    ("hy",      "Hy4",             "curl",       "paid",  "HY4_MODEL"),
    # Nominally free tier — ai-panes-check.py falls back to the cheapest paid
    # variant rather than leaving the pane dead if a free tier expires, so
    # these can briefly show a price too; see model-pricing.json.
    # "oa" kept as the id (tmux session names, saved picks) though Ox Alpha
    # was revealed as GLM 5.3 Flash — labelled by what it actually is.
    ("oa",      "GLM 5.3",         "curl",       "free",  "OXALPHA_MODEL"),
    ("ds",      "DeepSeek",        "curl",       "free",  "DEEPSEEK_MODEL"),
    ("mm",      "Minimax M3",      "curl",       "free",  "MINIMAX_MODEL"),
    ("qw",      "Qwen 3.8",        "curl",       "free",  "QWEN_MODEL"),
    ("llm",     "Local LLM",       "ollama",     "local", None),
    ("glm",     "GLM (local)",     "ollama",     "local", None),
    ("ask",     "Ask Claude",      "claude",     "hidden", None),
    ("askllm",  "Ask Local LLM",   "ollama",     "hidden", None),
    ("askglm",  "Ask GLM (local)", "ollama",     "hidden", None),
    ("askgpt",  "Ask ChatGPT",     "curl",       "hidden", "CHATGPT_MODEL"),
    ("askgm",   "Ask Gemini",      "curl",       "hidden", "GEMINI_MODEL"),
    ("askhy",   "Ask Hy4",         "curl",       "hidden", "HY4_MODEL"),
    ("askoa",   "Ask GLM 5.3",     "curl",       "hidden", "OXALPHA_MODEL"),
    ("askds",   "Ask DeepSeek",    "curl",       "hidden", "DEEPSEEK_MODEL"),
    ("askmm",   "Ask Minimax M3",  "curl",       "hidden", "MINIMAX_MODEL"),
    ("askqw",   "Ask Qwen 3.8",    "curl",       "hidden", "QWEN_MODEL"),
    ("shell",   "Shell",           "bash",       "system", None),
    ("htop",    "Processes",       "htop",       "system", None),
    ("docker",  "Container stats", "docker",     "system", None),
    ("logs",    "System log",      "journalctl", "system", None),
    ("dashlog", "Dashboard log",   "journalctl", "system", None),
    ("disk",    "Disk usage",      "ncdu",       "system", None),
    ("routine", "Daily routine",   "less",       "system", None),
]

PRICING_FILE = Path.home() / ".config/status-dashboard/model-pricing.json"
# Every model that was $0 on OpenRouter at the last nightly ai-panes-check.py
# run. Each becomes a "free:<model id>" pane in the picker's FREE tier;
# dashboard-pane.sh only launches ids found in this same file.
FREE_FILE = Path.home() / ".config/status-dashboard/free-models.json"


def read_free_models():
    try:
        return json.loads(FREE_FILE.read_text()).get("models", [])
    except Exception:  # noqa: BLE001 — no file yet just means no extra free panes
        return []
# Written by the installer only when "Local AI (GLM)" was chosen — the GLM
# panes stay hidden elsewhere so a stray click can't start a 19 GB download.
LOCAL_AI_FILE = Path.home() / ".config/status-dashboard/local-ai.env"
GLM_PANES = ("glm", "askglm")


def pane_enabled(pid, needs):
    if pid in GLM_PANES and not LOCAL_AI_FILE.exists():
        return False
    return bool(shutil.which(needs))


def read_pricing():
    try:
        return json.loads(PRICING_FILE.read_text())
    except Exception:  # noqa: BLE001 — missing/stale file just means no price shown
        return {}


def format_price(entry):
    if not entry:
        return None
    if entry.get("free"):
        return "free"
    p, c = entry.get("prompt"), entry.get("completion")
    if p is None or c is None:
        return None
    # Shown in pounds whenever ai-panes-check.py managed to fetch a USD->GBP
    # rate (OpenRouter prices and bills in USD); dollars only as a fallback.
    rate = entry.get("usd_gbp")
    if rate:
        def gbp(v):
            v = v * 1e6 * rate
            return f"£{v:.2f}" if v >= 0.1 else f"£{v:.3f}"
        return f"{gbp(p)}/{gbp(c)} per M tokens"
    return f"${p * 1e6:.2f}/${c * 1e6:.2f} per M tokens"


def available_panes():
    pricing = read_pricing()
    out = []
    for pid, label, needs, group, price_key in PANES:
        if group == "hidden":
            continue
        if not pane_enabled(pid, needs):
            continue
        entry = pricing.get(price_key) if price_key else None
        price = format_price(entry)
        # 2026-09-04: PANES' group is a static label, but ai-panes-check.py's
        # FREE_KEYS loop already re-derives the real per-model "free" bool
        # every night into model-pricing.json -- the static label here just
        # never picked that up when a nominally-free model's tier expired.
        # Let the live data override the label whenever it's actually known,
        # so this self-corrects for any of the free-tier panes without
        # another hardcoded fix later.
        eff_group = group
        if group in ("free", "paid") and entry is not None and "free" in entry:
            eff_group = "free" if entry["free"] else "paid"
        out.append({"id": pid, "label": label, "group": eff_group, "price": price})
    # FREE tier: whatever is free on OpenRouter right now, refreshed nightly.
    if shutil.which("opencode"):
        for m in read_free_models():
            price = f"free until {m['expires']}" if m.get("expires") else "free"
            out.append({"id": "free:" + m["id"], "label": m.get("name") or m["id"],
                        "group": "free", "price": price})
    return out


def ask_targets():
    pricing = read_pricing()
    out = []
    for pid, label, needs, group, price_key in PANES:
        if group != "hidden" or not pid.startswith("ask") or not pane_enabled(pid, needs):
            continue
        price = format_price(pricing.get(price_key)) if price_key else None
        out.append({"id": pid, "label": label.removeprefix("Ask "), "price": price})
    return out


# ── AI pane "off" ────────────────────────────────────────────────────────────
# dashboard-pane.sh runs every AI/agent pane inside a tmux session named
# dash-<pane> so that RESIZING the dock never kills a running agent. Side
# effect (2026-11-10): pressing "off" only blanked the iframe, the tmux client
# detached, and the AI kept running headless. "off" now means off: kill every
# dash-* session and unload any model Ollama is holding in RAM/VRAM.
def ai_off():
    killed = []
    rc, out = sh(["tmux", "list-sessions", "-F", "#{session_name}"], timeout=10)
    if rc == 0:
        for name in out.split():
            if re.fullmatch(r"dash-[A-Za-z0-9_-]+", name):
                if sh(["tmux", "kill-session", "-t", "=" + name], timeout=10)[0] == 0:
                    killed.append(name)
    unloaded = []
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434/api/ps", timeout=5) as r:
            models = [m["name"] for m in json.load(r).get("models", [])]
        for m in models:
            req = urllib.request.Request(
                "http://127.0.0.1:11434/api/generate",
                data=json.dumps({"model": m, "keep_alive": 0}).encode(),
                headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=30).read()
            unloaded.append(m)
    except Exception:
        pass                      # Ollama not installed/running: nothing to unload
    return {"ok": True, "killed": killed, "unloaded": unloaded}


# ── http ─────────────────────────────────────────────────────────────────────
class Handler(SimpleHTTPRequestHandler):
    def log_message(self, fmt, *a):  # keep the journal readable
        if "/api/" in (self.path or ""):
            super().log_message(fmt, *a)

    def end_headers(self):
        # Static files carry only Last-Modified, which lets Chrome reuse a
        # heuristically-cached index.html — so a dashboard change stayed
        # invisible after a reload. no-cache = always revalidate (a cheap 304
        # when nothing changed). API replies already send no-store.
        if not (self.path or "").startswith("/api/"):
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def _json(self, code, payload):
        body = json.dumps(payload).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # The page navigated away or gave up waiting. The repair itself
            # already ran; losing the reply is not an error worth a traceback.
            pass

    def _same_origin(self):
        """True when the request provably comes from the dashboard page itself.

        Loopback binding does not stop other web pages the user has open: a
        random site can cross-origin POST to 127.0.0.1 with a JSON-looking
        body and no preflight. Browsers tag such requests with
        Sec-Fetch-Site / Origin, so anything marked cross-site is refused
        before a single repair runs. Headerless clients (curl, scripts) pass.
        """
        site = self.headers.get("Sec-Fetch-Site")
        # "same-site" is not enough: every other web app on 127.0.0.1 (any port)
        # counts as the same site. Only the page itself, or a typed address.
        if site is not None and site not in ("same-origin", "none"):
            return False
        origin = self.headers.get("Origin")
        if origin and origin != "null":
            return origin in {f"http://{h}" for h in ALLOWED_HOSTS}
        return True

    def _host_ok(self):
        return (self.headers.get("Host") or "") in ALLOWED_HOSTS

    def do_HEAD(self):
        if not self._host_ok() or urlparse(self.path).path not in STATIC_FILES:
            return self._json(404, {"error": "not found"})
        return super().do_HEAD()

    def do_GET(self):
        route = urlparse(self.path).path
        if not self._host_ok():
            return self._json(403, {"error": "unknown host"})
        if route == "/api/job":
            with _job_lock:
                return self._json(200, dict(_job))
        if route == "/api/live":
            try:
                return self._json(200, live_status())
            except Exception as e:      # the page keeps its last numbers
                return self._json(503, {"error": str(e)})
        if route == "/api/vpn-provider":
            return self._json(200, vpn_provider_info())
        if route == "/api/panes":
            return self._json(200, {"panes": available_panes()})
        if route == "/api/ask-targets":
            return self._json(200, {"targets": ask_targets()})
        if route not in STATIC_FILES:
            return self._json(404, {"error": "not found"})
        return super().do_GET()

    def do_POST(self):
        route = urlparse(self.path).path
        if not route.startswith("/api/"):
            return self._json(404, {"error": "not found"})
        if not self._host_ok() or not self._same_origin():
            return self._json(403, {"error": "cross-origin requests are refused"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._json(400, {"error": "bad content-length"})
        if n > MAX_BODY:
            return self._json(413, {"error": "request body too large"})
        try:
            body = json.loads(self.rfile.read(n) or "{}")
        except Exception:
            return self._json(400, {"error": "bad json"})

        if route == "/api/reboot":
            # Never reachable from the fix whitelist — only this endpoint, and
            # only with the explicit confirmation token the button sends.
            if body.get("confirm") != "REBOOT":
                return self._json(400, {"ok": False,
                                        "error": "missing confirmation"})
            # Answer before going down, or the page never sees the reply.
            def go():
                time.sleep(2)
                rc, _ = sh(["systemctl", "reboot"], timeout=30)
                if rc != 0:
                    sh(["busctl", "call", "org.freedesktop.login1",
                        "/org/freedesktop/login1",
                        "org.freedesktop.login1.Manager", "Reboot", "b", "true"],
                       timeout=30)
            rc, out = sh(["busctl", "--system", "call", "org.freedesktop.login1",
                          "/org/freedesktop/login1",
                          "org.freedesktop.login1.Manager", "CanReboot"],
                         timeout=15)
            if "yes" not in out:
                return self._json(403, {
                    "ok": False,
                    "error": f"logind refuses to reboot for this session ({out.strip()}). "
                             f"Run 'sudo reboot' manually."})
            threading.Thread(target=go, daemon=True).start()
            return self._json(200, {"ok": True,
                                    "output": "reboot scheduled in 2s"})

        if route == "/api/cancel":
            with _job_lock:
                if not _job["running"]:
                    return self._json(409, {"ok": False,
                                            "error": "nothing is running"})
                _job["cancelled"] = True
            _cancel.set()
            for p in list(_job_procs):
                threading.Thread(target=_kill_group, args=(p,),
                                 daemon=True).start()
            return self._json(200, {"ok": True, "output": "cancelling"})

        if route == "/api/ai-off":
            return self._json(200, ai_off())

        if route == "/api/refresh":
            rc, out = recollect()
            return self._json(200, {"ok": rc == 0, "output": out[-500:]})

        if route == "/api/schedule":
            ok, msg = set_daily_routine_schedule(body.get("frequency", ""),
                                                 body.get("time", ""))
            return self._json(200 if ok else 400, {"ok": ok, "output": msg})

        if route != "/api/fix":
            return self._json(404, {"error": "not found"})

        # A repair batch: [{id, args}, ...]
        items = body.get("fixes")
        if items is None:
            items = [{"id": body.get("id"), "args": body.get("args", {})}]
        if not isinstance(items, list) or len(items) > 25:
            return self._json(400, {"error": "bad fix list"})

        # De-duplicate here so the client's row order matches the results.
        seen, todo = set(), []
        for it in items:
            fid = (it or {}).get("id")
            args = (it or {}).get("args") or {}
            key = (fid, json.dumps(args, sort_keys=True))
            if key in seen:
                continue
            seen.add(key)
            todo.append((fid, args))

        if not _lock.acquire(blocking=False):
            return self._json(409, {"error": f"a repair is already running "
                                             f"({_running['id']})"})

        # Repairs run in a worker and the page polls /api/job. A full
        # daily-routine pass takes minutes — far longer than the browser will
        # hold a fetch open — so answering synchronously made a successful
        # repair look like a failure when the socket timed out.
        with _job_lock:
            _job.update({"running": True, "done": False, "results": [],
                         "total": len(todo), "started": time.time(),
                         "current": None, "error": None, "cancelled": False})
        _cancel.clear()

        def worker():
            _job_thread.active = True
            try:
                for fid, args in todo:
                    if _cancel.is_set():
                        with _job_lock:
                            _job["results"].append(
                                {"id": fid, "ok": False, "cancelled": True,
                                 "output": "skipped — cancelled", "seconds": 0})
                        continue
                    with _job_lock:
                        _job["current"] = fid
                    _running.update({"id": fid, "since": time.time()})
                    r = run_fix(fid, args)
                    if _cancel.is_set():
                        r["cancelled"] = True
                    with _job_lock:
                        _job["results"].append(r)
                # The status refresh runs even after a cancel, so the panels
                # show what state the interrupted repair actually left.
                _job_thread.active = False
                _running.update({"id": "recollect", "since": time.time()})
                recollect()
            except Exception as e:  # noqa: BLE001
                with _job_lock:
                    _job["error"] = f"{type(e).__name__}: {e}"
            finally:
                _running.update({"id": None, "since": 0})
                with _job_lock:
                    _job.update({"running": False, "done": True,
                                 "current": None})
                _lock.release()

        threading.Thread(target=worker, daemon=True).start()
        return self._json(202, {"started": True, "total": len(todo)})


def main():
    os.chdir(ROOT)
    srv = ThreadingHTTPServer((BIND, PORT), partial(Handler, directory=str(ROOT)))
    print(f"status dashboard on http://{BIND}:{PORT} (root {ROOT})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
