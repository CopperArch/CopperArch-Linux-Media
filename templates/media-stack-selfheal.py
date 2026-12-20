#!/usr/bin/env python3
"""
media-stack-selfheal.py — checks the *arr/qBittorrent download pipeline and
auto-fixes the failure modes we've actually hit on this box. Called from
daily-routine.sh at 3am (after the VPN has been rotated + containers restarted).

Safe to run any time; every action is idempotent and logged. It will:
  0. Verify gluetun's tunnel actually has a public IP (not just a "healthy"
     Docker healthcheck, which only pings gluetun's own control server and
     stays green through an AUTH_FAILED loop — see vpn_tunnel_health()).
     Attempts one gluetun-rotate.sh cycle to recover, alerts if still down.
  1. Ensure the expected containers are running (start stopped ones).
  2. Reapply qBittorrent's desired queue/safety settings if they've drifted:
     dont_count_slow_torrents=true, max_active_downloads=20,
     max_active_torrents=30, max_active_uploads=0 (download-only, no seeding),
     max_ratio_act=0/pause (NOT remove — see comment on DESIRED_PREFS), and
     excluded_file_names blocking .exe/.scr/.bat/etc so malware droppers
     disguised as video releases never get downloaded.
  3. Verify Radarr/Sonarr can reach qBittorrent (download-client test).
  4. Blocklist + remove genuinely-dead downloads (0 seeds, availability < 1,
     stalled — including forcedDL/forcedMetaDL/missingFiles states — older
     than DEAD_NO_SEED_AGE_H hours when the swarm has no seed at all, or
     DEAD_AGE_H hours otherwise) and trigger a replacement search, so the
     queue never sits stuck behind un-completable or dead torrents.
  5. Clean up the downloads folder: remove entries no longer tracked by
     qBittorrent, but only once every file inside already has a hardlink
     twin in the library (i.e. it was actually imported) — never deletes
     the only copy of anything.
  6. Audit every Sonarr episode file and Radarr movie file against actual
     disk state (added 2026-07-21, after Sonarr's own BulkMoveSeries command
     silently deleted a just-downloaded file mid-repoint). A small number of
     missing files gets self-healed: clear the stale DB record and trigger a
     re-search — the same recovery used the day this was found. A large
     number all at once is reported only, never auto-fixed, since that's far
     more likely a mount/environment problem (e.g. a disk not mounted yet)
     than real data loss, and mass-clearing those would trigger a
     re-download storm instead of catching the real issue.
  7. Repair missing Jellyfin posters: re-fetch artwork for anything showing a
     blank tile, and fall back to the series poster for seasons that have no
     artwork upstream at all. Images only — it never touches titles/metadata.

Torrents auto-vanish from qBittorrent's list once *arr confirms an import
(removeCompletedDownloads=true on both Radarr's and Sonarr's downloadclient
config) — not via qBittorrent's own ratio-limit action, which races against
*arr's 1-minute import poll and can cause a silently-missed import.

Exit code is always 0 (best-effort maintenance); problems print [FAIL]/[WARN]
so the parent routine's log captures them.
"""
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
import socket
from datetime import datetime
import urllib.parse
import urllib.request
import urllib.error
from http.cookiejar import CookieJar

# ── config ───────────────────────────────────────────────────────────────────
def _key(name, path=os.path.expanduser("~/.config/status-dashboard/media-keys.env")):
    """A value from the private keys file (chmod 600), so no password is
    written into this script (which is backed up to Nextcloud nightly)."""
    try:
        for line in open(path):
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def _api_key(env, container):
    """An *arr API key: media-keys.env first, else the app's own config.xml.
    Keys are never written into this script (2026-11-16: hardcoded keys in a
    published copy of it had to be rotated)."""
    v = _key(env)
    if v:
        return v
    try:
        out = subprocess.run(["docker", "exec", container, "cat",
                              "/config/config.xml"], capture_output=True,
                             text=True, timeout=20).stdout
        m = re.search(r"<ApiKey>([^<]+)</ApiKey>", out)
        return m.group(1) if m else ""
    except Exception:
        return ""


QBIT = {"url": "http://localhost:8080", "user": "{{QBIT_USER}}", "pass": _key("QBIT_PASS")}
RADARR = {"url": "http://localhost:7878",
          "key": _api_key("RADARR_KEY", "radarr"), "cat": "radarr"}
SONARR = {"url": "http://localhost:8989",
          "key": _api_key("SONARR_KEY", "sonarr"), "cat": "sonarr"}
PROWLARR = {"url": "http://localhost:9696",
            "key": _api_key("PROWLARR_KEY", "prowlarr")}
# Plex and Jellyfin both run with network_mode: host.
JELLYFIN = {"url": "http://localhost:8096",
            "key": _key("JELLYFIN_KEY")}

# Artwork repair. Items whose poster never downloaded show as blank tiles in
# every client. Two distinct causes, so two distinct remedies (see
# fix_missing_artwork): a provider fetch that simply failed once, and items
# that have no upstream artwork at all — misparsed "Season Unknown" entries,
# oddly-named season folders, and fan-made series that aren't on TMDB/TVDB.
# The second kind will never self-heal from a refresh, so seasons fall back to
# inheriting their series poster, which is what clients show anyway rather
# than a blank.
ARTWORK_TYPES = ("Movie", "Series", "Season", "Episode", "BoxSet")

# Desired qBittorrent queue prefs (the settings tuned 2026-07-08).
DESIRED_PREFS = {
    "queueing_enabled": True,
    "dont_count_slow_torrents": True,
    "max_active_downloads": 20,
    "max_active_torrents": 30,
    "max_active_uploads": 0,
    "max_ratio_enabled": True,
    "max_ratio": 0,
    "max_ratio_act": 0,  # 0=pause at ratio 0 (NOT 1=remove). Tried "remove" on
                         # 2026-07-13 for auto-cleanup, but Radarr/Sonarr's own
                         # downloadclient/test endpoint errors on it: "unable
                         # to perform Completed Download Handling" — qBittorrent
                         # can yank a finished torrent before the 1-min *arr
                         # poll imports it, silently losing the download. Auto-
                         # removal instead comes from *arr's own
                         # removeCompletedDownloads (see downloadclient config),
                         # which only removes AFTER a confirmed import.
    "excluded_file_names_enabled": True,
    "excluded_file_names": "*.exe\n*.scr\n*.bat\n*.cmd\n*.com\n*.pif\n*.vbs\n"
                           "*.vbe\n*.js\n*.jse\n*.wsf\n*.msi\n*.ps1\n*.lnk\n"
                           "*.jar\n*.txt",
    # Added 2026-07-13 after fake "House of the Dragon" torrents from
    # LimeTorrents delivered .exe/.scr malware droppers instead of video.
    # Blocks these extensions from ever being fetched, for every torrent
    # added by Radarr, Sonarr, or manually.
}

# Indexer release-quality policy (added 2026-08-07 after the third "everything
# stalled" incident). minimumSeeders=5 lets the *arrs grab releases whose swarm
# is already dead, which is what produced 17 torrents doing 0 B/s for 112h.
# This tuning had been applied by hand twice before (2026-07-24, 2026-07-29) and
# was found reverted both times — hence reconciling it on every run.
INDEXER_MIN_SEEDERS = 15
# Trackers with a history of stale/inflated seed counts or malware-bearing
# releases. Higher number = LOWER priority in *arr's release ranking.
DEPRIORITIZED_INDEXERS = {"1337x": 45, "LimeTorrents": 45}

# Malware/executable release blocking (added 2026-08-25 after the second .exe
# dropper -- "A Knight of the Seven Kingdoms" from TorrentDownload -- disguised
# as an episode, this time inside Radarr/Sonarr's own grab decision rather than
# just qBittorrent's excluded_file_names above. qBittorrent zeroing the file out
# still left a dead, un-importable download sitting in the queue for hours; this
# Custom Format rejects the release before it is ever grabbed. Matches a
# disguised executable/script extension at the END of the release title (the
# indexer-reported title, e.g. "...H.264-NTb.exe" -- confirmed via the real
# grab this was written to fix).
MALWARE_FORMAT_NAME = "Executable/Script (Malware)"
MALWARE_FORMAT_PATTERN = (
    r"(?i)[\.\-_ ](exe|scr|bat|cmd|com|pif|vbs|vbe|js|jse|wsf|msi|ps1|lnk)$")
MALWARE_FORMAT_SCORE = -10000

# English-only audio (2026-11-05, at the user's request): any release that is
# not English, or carries ANY non-English audio track (dual/multi, ITA ENG,
# dubs), is rejected outright in every quality profile. Before this the
# "foreign track present" formats were only -50, so English+Italian etc. still
# got grabbed. Formats are created if missing; scores are re-pinned nightly.
ENGLISH_ONLY_SCORE = -10000
_FOREIGN_MARKERS = [
    r"\b(ita|italian)\b", r"\b(spanish|castellano|latino|espanol|español)\b",
    r"\b(french|truefrench|vff|vfq|vostfr)\b", r"\b(german|deutsch)\b",
    r"\b(hindi|tamil|telugu|kannada|malayalam|bengali|punjabi|marathi)\b",
    r"\b(dublado|legendado|legenda|legendas)\b", r"\bdual[\s._-]?audio\b",
    r"\b(russian|polish|lektor|ukrainian|rus)\b",
    r"\b(korean|japanese|mandarin|cantonese|chinese)\b", r"\bmulti\b",
    r"\bdual\b", r"\b(nordic|swedish|danish|norwegian|finnish)\b",
    r"\b(turkish|greek|hebrew|thai|vietnamese|indonesian)\b",
    r"\b(hun|hungarian|cze|czech|slovak|romanian|bulgarian)\b",
    r"\b(por|portuguese|brazilian|dublat)\b", r"\b(esp|fra|ger|deu|rus|ita)\b",
    # 2026-11-08: dual-audio cam tags like "CAM.1080p.IT.EN" / "AR.EN" slipped
    # through (Radarr parses them as English only).
    r"\b(it|ar|fr|es|de|ru|hi|tr|pl|pt|ua|ko|ja|zh|nl|sv|fa|ur)[\s._-]en\b",
    r"\ben[\s._-](it|ar|fr|es|de|ru|hi|tr|pl|pt|ua|ko|ja|zh|nl|sv|fa|ur)\b",
    # Russian dub/cam groups with no language word in the title
    # (e.g. "TS 1080p Dragon Money Studio vk" = Russian-only audio).
    r"\bdragon[\s._-]?money\b", r"\bvk\b", r"\b(hdrezka|rezka|lostfilm|newstudio|jaskier|kerob|ultradox)\b",
]
# A release that is explicitly an English dub. The *arrs tag
# "DUBBED" releases with the film's ORIGINAL language (e.g. Chinese), so
# without this exception the language CFs below rejected every English dub of
# a foreign film. Not when DUAL/MULTI is in the title (original track too),
# not "ENG SUBS" (foreign audio, English subtitles).
ENGLISH_DUB_RE = (r"^(?!.*\b(dual|multi)\b)"
                  r"(?=.*\b(dubbed|eng|english)\b(?![\s._-]*subs?\b))")
_ENGLISH_DUB_SPEC = {
    "name": "Not an English dub", "implementation": "ReleaseTitleSpecification",
    "negate": True, "required": True,
    "fields": [{"name": "value", "value": ENGLISH_DUB_RE}]}
ENGLISH_ONLY_FORMATS = {
    # Language 1 = English in both Radarr and Sonarr.
    "Not English": [{
        "name": "English", "implementation": "LanguageSpecification",
        "negate": True, "required": True,
        "fields": [{"name": "value", "value": 1}]}, _ENGLISH_DUB_SPEC],
    "Foreign Audio Present": [{
        "name": "Any non-English track", "implementation": "LanguageSpecification",
        "negate": False, "required": True,
        "fields": [{"name": "value", "value": 1},
                   {"name": "exceptLanguage", "value": True}]}, _ENGLISH_DUB_SPEC],
    "Foreign Language Markers": [{
        "name": p, "implementation": "ReleaseTitleSpecification",
        "negate": False, "required": False,
        "fields": [{"name": "value", "value": p}]} for p in _FOREIGN_MARKERS],
}

# Trackers that sit behind Cloudflare and therefore MUST carry the
# `flaresolverr` tag, or Prowlarr queries them directly and every request dies
# on the challenge page. This is the known-bad list; verify_indexers() also
# learns new ones from Prowlarr's own log, so a tracker that switches
# Cloudflare on later is picked up without editing this.
FLARESOLVERR_TAG = "flaresolverr"
CLOUDFLARE_INDEXERS = {"EZTV", "LimeTorrents", "Uindex", "Torrent Downloads"}

# Backlog search. Neither *arr has a recurring missing-search task, so without
# this a request whose release was already posted to the indexers before it was
# requested never gets searched again. Bounded per night: each search fans out
# over every indexer, and hammering trackers is how this box earned an IP ban.
WANTED_SEARCH_BATCH = 12
WANTED_RETRY_DAYS = 3
# 2026-11-08: owned movies are re-searched for an IMAX release in small nightly
# batches (Radarr only sees upgrades on RSS, and old IMAX releases never
# reappear there). 10/night with a 30-day per-movie cooldown ≈ whole library
# every ~40 nights without hammering indexers.
IMAX_UPGRADE_BATCH = 10
IMAX_RETRY_DAYS = 30
# Dual-audio fallback (2026-11-10). English-only rejects every release that
# carries a non-English track, so a foreign-original title (e.g. the French
# "Campus Drivers") that only exists as French or as "DUAL" (original + English
# dub) could never download. When a monitored item is still missing this long
# after it was added/aired, accept the best DUAL/ENG release instead.
DUAL_FALLBACK_AFTER_H = 6
DUAL_FALLBACK_BATCH = 3          # interactive searches per *arr per run
DUAL_FALLBACK_RETRY_DAYS = 3
WANTED_STATE = os.path.expanduser("~/.local/state/media-stack-wanted.json")

# The two Seerr front-ends. Each is checked against whichever media server it
# is actually configured against (Overseerr->Plex, jellyseerr->Jellyfin).
SEERR_INSTANCES = [
    {"name": "Overseerr", "container": "overseerr",
     "url": "http://localhost:5055"},
    {"name": "jellyseerr", "container": "jellyseerr",
     "url": "http://localhost:5056"},
]

# Containers that must be running.
CONTAINERS = ["gluetun", "qbittorrent", "radarr", "sonarr", "prowlarr",
              "flaresolverr", "jellyseerr", "chrome",
              "overseerr", "plex", "jellyfin", "caddy", "watchstate",
              "immich-server", "immich-machine-learning", "immich-postgres",
              "immich-redis"]
# Every container the stacks define is listed: a flaky network link once left
# caddy/immich-server/watchstate/chrome deleted across three reboots and
# nothing put them back, because only 10 of them were listed here.

# Which compose project each container belongs to, so a container that has been
# *deleted* (not merely stopped) can be recreated rather than silently skipped.
# Added 2026-08-06 after daily-routine.sh's §11 ran
# `docker compose up -d --remove-orphans gluetun chrome flaresolverr` in
# vpn-stack: --remove-orphans is evaluated against the named service subset, so
# Compose deleted the five vpn-stack services that weren't listed
# (sonarr/radarr/prowlarr/qbittorrent/jellyseerr). They vanished from `docker ps -a`
# entirely, ensure_containers() logged "not defined on this host", and the
# download pipeline stayed dead for two days with nothing alerting on it.
HOME = os.path.expanduser("~")
COMPOSE_DIRS = {
    "gluetun":      f"{HOME}/docker/vpn-stack",
    "qbittorrent":  f"{HOME}/docker/vpn-stack",
    "radarr":       f"{HOME}/docker/vpn-stack",
    "sonarr":       f"{HOME}/docker/vpn-stack",
    "prowlarr":     f"{HOME}/docker/vpn-stack",
    "flaresolverr": f"{HOME}/docker/vpn-stack",
    "jellyseerr":   f"{HOME}/docker/vpn-stack",
    "overseerr":    f"{HOME}/docker/media-stack",
    "plex":         f"{HOME}/docker/media-stack",
    "jellyfin":     f"{HOME}/docker/media-stack",
    "chrome":       f"{HOME}/docker/vpn-stack",
    "caddy":        f"{HOME}/docker/media-stack",
    "watchstate":   f"{HOME}/docker/media-stack",
    "immich-server":           f"{HOME}/docker/media-stack",
    "immich-machine-learning": f"{HOME}/docker/media-stack",
    "immich-postgres":         f"{HOME}/docker/media-stack",
    "immich-redis":            f"{HOME}/docker/media-stack",
}

# Recreating gluetun tears down the shared network namespace, so every container
# using `network_mode: service:gluetun` must be recreated with it or they come
# back with no connectivity. Never recreate gluetun alone.
NETNS_DEPENDENTS = ["qbittorrent", "radarr", "sonarr", "prowlarr",
                    "flaresolverr", "jellyseerr", "chrome"]

DEAD_AGE_H = 48      # only treat a torrent as dead once it's this old
# 2026-08-08: 48h is far too patient for the common case. Sonarr/Radarr grab
# releases off indexer-reported seed counts that are routinely stale or simply
# fake (the long-running 1337x problem), so a dead grab is dead the moment it
# lands — it sits in metaDL with the tracker itself reporting zero complete
# copies. Twelve of those clogged the queue for 34h while the 03:00 run kept
# saying "0 torrent(s) dead >48h". When the tracker says nobody anywhere has a
# full copy, no amount of extra waiting changes the answer, so reap those on a
# short grace instead. The full DEAD_AGE_H wait still applies to the ambiguous
# case (seeds exist but we can't currently reach them), which can recover.
DEAD_NO_SEED_AGE_H = 3
# Below this aggregate download rate the pipeline counts as not moving. Set
# above zero deliberately: a single crawling torrent must not mask a queue
# that is otherwise entirely stalled (see pipeline_throughput).
STALL_FLOOR_BPS = 512 * 1024
NOW = time.time()
GLUETUN_ROTATE = os.path.expanduser("~/.local/bin/gluetun-rotate.sh")

# Host-side path to qBittorrent's save_path (container sees /data/media/downloads,
# same mergerfs pool as {{MEDIA_POOL}} — see media-stack-cascade-storage notes).
DOWNLOADS_DIR = "{{MEDIA_POOL}}/downloads"
DOWNLOADS_GRACE_H = 24   # never touch anything newer than this (might be mid-import)


def log(msg):
    print(f"    {msg}", flush=True)


# ── alerting ─────────────────────────────────────────────────────────────────
# Collected during the run and emailed once at the end (one digest, not one
# mail per event). Only genuinely notable things go in here — a normal quiet
# night must send nothing at all, or the alerts get ignored.
ALERTS = []


def alert(msg):
    ALERTS.append(msg)


def flush_alerts():
    if not ALERTS:
        return
    host = os.uname().nodename
    subject = f"[homelab] {len(ALERTS)} media-stack issue(s) on {host}"
    if any(a.startswith("RECREATED") for a in ALERTS):
        subject = f"[homelab] containers were DELETED and rebuilt on {host}"
    body = ("media-stack-selfheal.py acted on the following:\n\n"
            + "\n".join(f"  - {a}" for a in ALERTS)
            + "\n\nFull log: ~/.dbmedia/maintenance-logs/daily-routine-*.log\n")
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "send_alert", os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                       "send-alert.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        rc, info = mod.send(subject, body)
    except Exception as e:
        log(f"  [WARN] alert email failed to load sender: {e}")
        return
    if rc == 0:
        log(f"  [OK]   alert email {info}")
    elif rc == 2:
        log(f"  [SKIP] alert email not sent — {info}")
    else:
        log(f"  [WARN] alert email failed — {info}")


# ── docker ───────────────────────────────────────────────────────────────────
def docker(*args, timeout=120):
    try:
        return subprocess.run(["docker", *args], capture_output=True,
                              text=True, timeout=timeout).stdout.strip()
    except Exception as e:
        return f"__ERR__{e}"


def compose_up(compose_dir, services, timeout=300):
    """`docker compose up -d --no-deps <services>` in compose_dir.

    --no-deps so recreating a dependent never drags gluetun down with it.
    NEVER add --remove-orphans here: with an explicit service subset it deletes
    every other container in the compose file (that is the exact bug this
    function exists to repair).
    """
    try:
        r = subprocess.run(["docker", "compose", "up", "-d", "--no-deps", *services],
                           cwd=compose_dir, capture_output=True, text=True,
                           timeout=timeout)
        return r.returncode == 0, (r.stderr or r.stdout).strip()[-400:]
    except Exception as e:
        return False, str(e)


def vpn_tunnel_health():
    """Verify gluetun's OpenVPN tunnel actually has a public IP.

    Docker's healthcheck on gluetun only pings its own control server, so it
    reports "healthy" even while OpenVPN is stuck retrying AUTH_FAILED
    against a bad exit node — that hid a 5+ hour outage on 2026-09-03 where
    every indexer and download silently died but the dashboard's only signal
    was a downstream qBittorrent stall. This checks the tunnel directly, and
    if it's down, tries the same soft-cycle gluetun-rotate.sh already does
    hourly before giving up and alerting.
    """
    log("Gluetun VPN tunnel:")

    def public_ip():
        try:
            r = subprocess.run(
                ["docker", "exec", "gluetun", "wget", "-qO-", "--timeout=10",
                 "https://api.ipify.org"],
                capture_output=True, text=True, timeout=15)
            ip = r.stdout.strip()
            return ip if re.match(r"^\d+\.\d+\.\d+\.\d+$", ip) else ""
        except Exception:
            return ""

    ip = public_ip()
    if ip:
        log(f"  [OK]   tunnel up, exit IP {ip}")
        return True

    log("  [FAIL] no public IP through the gluetun tunnel — VPN is down")
    healed = False
    if os.path.isfile(GLUETUN_ROTATE):
        log("  [FIX ] attempting recovery via gluetun-rotate.sh")
        try:
            subprocess.run(["bash", GLUETUN_ROTATE], capture_output=True,
                           text=True, timeout=200)
        except Exception as e:
            log(f"  [WARN] gluetun-rotate.sh failed to run: {e}")
        healed = bool(public_ip())

    if healed:
        log("  [OK]   tunnel recovered after rotation")
        return True

    tail = docker("logs", "--tail", "15", "gluetun")
    log("  [FAIL] tunnel still down after recovery attempt")
    alert("gluetun VPN tunnel is DOWN — no public IP through the tunnel "
          "(Prowlarr/qBittorrent/Sonarr/Radarr all cut off from the "
          "internet). Auto-recovery via gluetun-rotate.sh did not bring it "
          f"back; check 'docker logs gluetun'.\nLast log lines:\n{tail}")
    return False


def ensure_containers():
    log("Container health:")
    running = docker("ps", "--format", "{{.Names}}").splitlines()
    defined = docker("ps", "-a", "--format", "{{.Names}}").splitlines()

    # Group deleted containers by compose project so each project is brought up
    # in a single call, and so gluetun (if it too went missing) is recreated
    # together with its netns dependents rather than on its own.
    missing = {}
    for c in CONTAINERS:
        if c in running or c in defined:
            continue
        d = COMPOSE_DIRS.get(c)
        if not d or not os.path.isdir(d):
            log(f"  [SKIP] {c} gone but no compose dir known — cannot recreate")
            continue
        missing.setdefault(d, []).append(c)

    for compose_dir, names in sorted(missing.items()):
        svcs = list(names)
        if "gluetun" in svcs:
            # gluetun's netns is shared; recreate every dependent alongside it.
            svcs += [s for s in NETNS_DEPENDENTS if s not in svcs]
        log(f"  [FIX ] MISSING (deleted, not stopped): {', '.join(names)} "
            f"— recreating via compose in {compose_dir}")
        ok, err = compose_up(compose_dir, svcs)
        if ok:
            log(f"  [OK]   recreated: {', '.join(svcs)}")
            alert(f"RECREATED containers that had been DELETED: {', '.join(names)} "
                  f"(rebuilt {', '.join(svcs)} from {compose_dir}). "
                  f"Check what removed them — see the --remove-orphans note in "
                  f"daily-routine.sh §11.")
        else:
            log(f"  [FAIL] could not recreate {', '.join(svcs)}: {err}")
            alert(f"FAILED to recreate deleted container(s) {', '.join(names)} "
                  f"from {compose_dir}: {err}")

    # Anything that merely stopped just needs starting.
    if missing:
        running = docker("ps", "--format", "{{.Names}}").splitlines()
        defined = docker("ps", "-a", "--format", "{{.Names}}").splitlines()
    for c in CONTAINERS:
        if c in running:
            continue
        if c not in defined:
            log(f"  [FAIL] {c} still absent after recreate attempt")
            alert(f"{c} is still missing after a recreate attempt — manual fix needed")
            continue
        log(f"  [FIX ] {c} is down — starting it")
        docker("start", c)
        alert(f"{c} was stopped and has been restarted")
    log("  [OK]   container check complete")


# ── http ─────────────────────────────────────────────────────────────────────
def request(method, url, headers=None, data=None, opener=None, timeout=60):
    req = urllib.request.Request(url, data=data, method=method,
                                 headers=headers or {})
    return opener.open(req, timeout=timeout) if opener \
        else urllib.request.urlopen(req, timeout=timeout)


# ── qBittorrent ──────────────────────────────────────────────────────────────
def qbit_login():
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(CookieJar()))
    body = urllib.parse.urlencode(
        {"username": QBIT["user"], "password": QBIT["pass"]}).encode()
    try:
        request("POST", f"{QBIT['url']}/api/v2/auth/login",
                {"Referer": QBIT["url"]}, body, opener, timeout=15)
        return opener
    except Exception as e:
        log(f"  [FAIL] qBittorrent login failed: {e}")
        return None


def _qbit_relogin(opener):
    """Log in again through the SAME opener (its cookie jar takes the new SID).

    2026-11-10: the nightly run hit "can't list torrents for cleanup: HTTP
    Error 403" part-way through — the WebUI session had been dropped (qBit
    restart, session timeout or similar; a second login does NOT kill the
    first). On a 403, log in once more and retry the call."""
    body = urllib.parse.urlencode(
        {"username": QBIT["user"], "password": QBIT["pass"]}).encode()
    request("POST", f"{QBIT['url']}/api/v2/auth/login",
            {"Referer": QBIT["url"]}, body, opener, timeout=15)


def _qbit_call(opener, method, path, body=None):
    try:
        return request(method, f"{QBIT['url']}{path}",
                       {"Referer": QBIT["url"]}, body, opener)
    except urllib.error.HTTPError as e:
        if e.code != 403:
            raise
        _qbit_relogin(opener)
        return request(method, f"{QBIT['url']}{path}",
                       {"Referer": QBIT["url"]}, body, opener)


def qbit_get(opener, path):
    return json.load(_qbit_call(opener, "GET", path))


def qbit_post(opener, path, fields):
    return _qbit_call(opener, "POST", path,
                      urllib.parse.urlencode(fields).encode())


def reconcile_prefs(opener):
    log("qBittorrent queue settings:")
    try:
        cur = qbit_get(opener, "/api/v2/app/preferences")
    except Exception as e:
        log(f"  [FAIL] can't read preferences: {e}")
        return
    drift = {k: v for k, v in DESIRED_PREFS.items() if cur.get(k) != v}
    if not drift:
        log("  [OK]   all queue settings already correct")
        return
    log(f"  [FIX ] correcting drifted settings: {drift}")
    qbit_post(opener, "/api/v2/app/setPreferences",
              {"json": json.dumps(DESIRED_PREFS)})
    log("  [OK]   queue settings reapplied")


def qbit_bind_tun0(opener):
    """Keep qBittorrent bound to gluetun's tunnel interface.

    2026-11-08: with the default "any interface", libtorrent opens sockets on
    eth0/eth1 too. Traffic from those bypasses tun0 and gluetun's kill-switch
    drops it (~40 pkts/min: tracker announces failing with "Operation not
    permitted", peer connects lost). Binding to tun0 stopped the drops.
    """
    try:
        cur = qbit_get(opener, "/api/v2/app/preferences").get("current_network_interface", "")
    except Exception as e:
        log(f"  [WARN] can't read qBittorrent interface binding: {e}")
        return
    if cur == "tun0":
        log("  [OK]   qBittorrent bound to tun0")
        return
    qbit_post(opener, "/api/v2/app/setPreferences",
              {"json": json.dumps({"current_network_interface": "tun0",
                                   "current_interface_address": ""})})
    log(f"  [FIX ] qBittorrent interface was {cur!r} -> tun0")
    alert(f"qBittorrent network interface had drifted to {cur!r}; re-bound to tun0 "
          "(otherwise gluetun's kill-switch drops part of its traffic).")


EXEC_FILE_RE = re.compile(
    r"(?i)\.(exe|scr|bat|cmd|com|pif|vbs|vbe|js|jse|wsf|msi|ps1|lnk)$")


def purge_executable_torrents(opener):
    """Remove + blocklist any torrent whose file list contains an executable.

    2026-11-08: indexers like TorrentDownload strip punctuation from release
    names ("...WEB DL ... FLUX"), so the Radarr title filter never sees the
    ".exe" -- it only shows up in the torrent's own file list. qBittorrent's
    excluded_file_names stops the file being written, but the torrent then sat
    at 0 bytes until the 48h dead-torrent sweep. This catches it as soon as
    metadata arrives (runs hourly via --qbit-peers) and lets the *arr
    re-search for a genuine release.
    """
    try:
        torrents = qbit_get(opener, "/api/v2/torrents/info")
    except Exception as e:
        log(f"  [WARN] can't list torrents for executable scan: {e}")
        return
    arrs = {RADARR["cat"]: RADARR, SONARR["cat"]: SONARR}
    hits = []
    for t in torrents:
        if t.get("state") in ("metaDL", "forcedMetaDL"):
            continue
        try:
            files = qbit_get(opener, f"/api/v2/torrents/files?hash={t['hash']}")
        except Exception:
            continue
        bad = [f["name"] for f in files if EXEC_FILE_RE.search(f.get("name", ""))
               or "." not in os.path.basename(f.get("name", ""))]   # no file type = virus (owner, 2026-12-16)
        if bad:
            hits.append((t, bad))
    if not hits:
        log("  [OK]   no executables in any torrent")
        return
    for t, bad in hits:
        arr = arrs.get(t.get("category", ""))
        removed_via_arr = False
        if arr:
            try:
                q = arr_get(arr, "/queue?pageSize=500")
                rec = next((r for r in q.get("records", [])
                            if (r.get("downloadId") or "").lower() == t["hash"].lower()), None)
                if rec:
                    request("DELETE", f"{arr['url']}/api/v3/queue/{rec['id']}"
                            "?removeFromClient=true&blocklist=true&skipRedownload=false",
                            {"X-Api-Key": arr["key"]})
                    removed_via_arr = True
            except Exception as e:
                log(f"  [WARN] {arr['cat']}: couldn't blocklist {t['name']}: {e}")
        if not removed_via_arr:
            qbit_post(opener, "/api/v2/torrents/delete",
                      {"hashes": t["hash"], "deleteFiles": "true"})
        how = "removed + blocklisted, re-search queued" if removed_via_arr else "deleted from qBittorrent"
        log(f"  [FIX ] MALWARE torrent {t['name']!r} contained {bad[:3]} -- {how}")
        alert(f"Malware torrent caught: {t['name']} contained executable(s) "
              f"{', '.join(bad[:3])}. {how}.")


def purge_disguised_files(root=DOWNLOADS_DIR):
    """Owner rule 2026-12-16: a download with no file type, or one that is really a program
    (Windows MZ / Linux ELF header) whatever its name, is a virus: delete it. Caught a fake
    "Dexter Resurrection S02E08" that was a Windows .exe with no extension."""
    for d, _, fs in os.walk(root):
        for n in fs:
            p = os.path.join(d, n)
            try:
                with open(p, "rb") as fh:
                    head = fh.read(4)
            except OSError:
                continue
            if n.startswith(".") and n.endswith(".parts"):
                continue                                     # qBittorrent's own piece file
            if "." not in n or head[:2] == b"MZ" or head == b"\x7fELF":
                try:
                    os.remove(p)
                except OSError as e:
                    log(f"  [WARN] could not delete disguised file {p}: {e}")
                    continue
                log(f"  [FIX ] VIRUS deleted (no file type / hidden program): {p}")
                alert(f"Virus deleted from downloads: {n} (no file type or a hidden program).")


def qbit_peer_health(opener):
    """Make sure qBittorrent can actually reach peers, not just that it's up.

    2026-11-05: after a VPN tunnel cycle (hourly rotation, or the one
    daily-routine.sh does right before this) libtorrent can stay bound to the
    dead tunnel: the WebUI answers, the container is "Up", but DHT has 0 nodes
    and every torrent sits in metaDL at 0 B/s forever. Re-setting the listen
    port forces libtorrent to rebind its sockets, which fixed it instantly.
    Returns True if qBittorrent is healthy (or was healed).
    """
    log("qBittorrent peer connectivity:")

    def state():
        info = qbit_get(opener, "/api/v2/transfer/info")
        return info.get("connection_status", "unknown"), info.get("dht_nodes", 0)

    try:
        prefs = qbit_get(opener, "/api/v2/app/preferences")
        conn, dht = state()
    except Exception as e:
        log(f"  [FAIL] can't read qBittorrent status: {e}")
        alert(f"qBittorrent API not answering: {e}")
        return False
    # 2026-11-16: debounce flag -- a persistent fault used to send one email
    # every hour. Now: one "can't reach peers" mail per outage, one on recovery.
    down_flag = os.path.expanduser("~/.local/state/qbit-peers-down.flag")
    was_down = os.path.exists(down_flag)

    def recovered():
        if was_down:
            try:
                os.remove(down_flag)
            except OSError:
                pass
            alert(f"qBittorrent peer connectivity recovered "
                  f"(connection={conn}, DHT nodes={dht})")

    dht_on = prefs.get("dht", False)
    healthy = conn != "disconnected" and (dht > 0 or not dht_on)
    if healthy:
        log(f"  [OK]   connection={conn}, DHT nodes={dht}")
        recovered()
        return True
    port = prefs.get("listen_port", 6881)
    for attempt in range(2):
        # 2026-11-16: after a failed VPN handshake (tunnel down ~75s) libtorrent's
        # DHT stopped bootstrapping for good: sockets rebound fine on the new
        # tun0 IP but DHT stayed at 0 nodes for 7h of hourly rebinds. Toggling
        # DHT off/on restarts the DHT node and it re-bootstraps in ~20s.
        log(f"  [FIX ] connection={conn}, DHT nodes={dht} — rebinding listen "
            f"port {port} + restarting DHT (attempt {attempt + 1})")
        try:
            qbit_post(opener, "/api/v2/app/setPreferences",
                      {"json": json.dumps({"listen_port": port + 1})})
            time.sleep(3)
            qbit_post(opener, "/api/v2/app/setPreferences",
                      {"json": json.dumps({"listen_port": port})})
            if dht_on:
                time.sleep(3)
                qbit_post(opener, "/api/v2/app/setPreferences",
                          {"json": json.dumps({"dht": False})})
                time.sleep(3)
                qbit_post(opener, "/api/v2/app/setPreferences",
                          {"json": json.dumps({"dht": True})})
            time.sleep(60)
            conn, dht = state()
        except Exception as e:
            log(f"  [FAIL] rebind failed: {e}")
            continue
        if conn != "disconnected" and (dht > 0 or not dht_on):
            log(f"  [OK]   recovered: connection={conn}, DHT nodes={dht}")
            recovered()
            return True
    log(f"  [WARN] qBittorrent still has no peers (connection={conn}, "
        f"DHT nodes={dht})")
    if was_down:
        log("  [SKIP] alert already sent for this outage")
    else:
        try:
            os.makedirs(os.path.dirname(down_flag), exist_ok=True)
            open(down_flag, "w").write(time.strftime("%Y-%m-%dT%H:%M:%S\n"))
        except OSError:
            pass
        alert(f"qBittorrent can't reach any peers (connection={conn}, DHT "
              f"nodes={dht}) even after rebinding its port and restarting "
              f"DHT — check gluetun")
    return False


def dead_torrents(opener):
    """Return [(hash, category, name)] for genuinely-dead downloads."""
    try:
        ts = qbit_get(opener, "/api/v2/torrents/info")
    except Exception as e:
        log(f"  [FAIL] can't list torrents: {e}")
        return []
    dead = []
    for t in ts:
        incomplete = t["progress"] < 1.0
        if not incomplete:
            continue
        state = t["state"]
        # missingFiles = qBittorrent can't find the piece data on disk at
        # all — unrecoverable regardless of age/seeds, blocklist immediately.
        if state == "missingFiles":
            dead.append((t["hash"].lower(), t.get("category", ""), t["name"]))
            continue
        # availability < 1.0 means no combination of currently-reachable
        # peers has a complete copy, so this can never finish even if the
        # tracker's stale "seed count" (num_complete) says otherwise.
        no_source = t.get("availability", 0) < 1.0
        # "forced" variants (torrents force-started/force-resumed, e.g. after
        # past debugging) were previously invisible to this check entirely.
        # 2026-07-21: also catch stopped/paused/errored states — a torrent
        # whose only file(s) matched excluded_file_names (e.g. the "House of
        # the Dragon" .scr malware dropper) downloads 0 bytes and qBittorrent
        # auto-stops it (state stoppedUP/stoppedDL/pausedUP/pausedDL/error),
        # which the old state list never treated as stalled — it just sat in
        # Sonarr's queue as a permanent "import failed" spam source instead.
        stalled = state in ("stalledDL", "queuedDL", "metaDL", "forcedMetaDL",
                             "stoppedDL", "stoppedUP", "pausedDL", "pausedUP",
                             "error", "unknown") or \
            (state in ("downloading", "forcedDL") and t["dlspeed"] == 0)
        age_h = (NOW - t.get("added_on", NOW)) / 3600
        # num_complete is the tracker's own count of full copies in the swarm.
        # Zero means there is no seed to find, as opposed to no_source, which
        # only says we haven't assembled a complete copy from reachable peers
        # yet. Nothing has been downloaded either, so there is nothing to lose
        # by re-searching for a healthier release.
        no_seed_anywhere = t.get("num_complete", 0) <= 0 and t["progress"] == 0
        if no_source and stalled:
            if age_h > DEAD_AGE_H or (no_seed_anywhere
                                      and age_h > DEAD_NO_SEED_AGE_H):
                dead.append((t["hash"].lower(), t.get("category", ""),
                             t["name"]))
    return dead


def pipeline_throughput(opener, dead_hashes=()):
    """Report whether the download pipeline is actually moving any bytes.

    2026-10-09: this warned (and emailed) on most runs for reasons that were
    never a broken pipeline, so three things no longer count as "stalled":
      - torrents the dead-download scan just flagged (dead_hashes) — they are
        removed and re-searched later in this same run;
      - grabs younger than DEAD_NO_SEED_AGE_H that are still looking for
        seeds/metadata — the routine itself triggers new searches minutes
        earlier, and the dead scan clears them if they never find a seed;
      - a single 0 B/s sample. daily-routine.sh cycles the VPN tunnel one
        second before this runs, so the first sample nearly always caught
        qBittorrent mid-reconnect. It is re-sampled before warning.

    dead_torrents() only catches torrents past DEAD_AGE_H, so a pipeline that
    broke wholesale (VPN wedged, every grab seed-starved) looks healthy for two
    full days before anything fires. This is the cheap catch-all: incomplete
    torrents present, nothing downloading, and most of them stalled.
    """
    log("Download pipeline throughput:")
    try:
        info = qbit_get(opener, "/api/v2/transfer/info")
        ts = qbit_get(opener, "/api/v2/torrents/info")
    except Exception as e:
        log(f"  [FAIL] can't read transfer info: {e}")
        return
    STALLED = ("stalledDL", "metaDL", "forcedMetaDL", "queuedDL")
    dead_hashes = set(dead_hashes)

    def sample(info, ts):
        speed = info.get("dl_info_speed", 0)
        all_incomplete = [t for t in ts if t["progress"] < 1.0]
        doomed = [t for t in all_incomplete if t["hash"].lower() in dead_hashes]
        young = [t for t in all_incomplete
                 if t["hash"].lower() not in dead_hashes
                 and t["state"] in STALLED
                 and (NOW - t.get("added_on", NOW)) / 3600 < DEAD_NO_SEED_AGE_H]
        skip = {t["hash"] for t in doomed + young}
        incomplete = [t for t in all_incomplete if t["hash"] not in skip]
        stalled = [t for t in incomplete if t["state"] in STALLED]
        return speed, all_incomplete, doomed, young, incomplete, stalled

    def is_stalled(speed, incomplete, stalled):
        return bool(incomplete) and speed < STALL_FLOOR_BPS and \
            len(stalled) >= max(3, (2 * len(incomplete)) // 3)

    speed, all_incomplete, doomed, young, incomplete, stalled = sample(info, ts)
    conn = info.get("connection_status", "unknown")
    log(f"  [INFO] {len(all_incomplete)} incomplete, {len(stalled)} stalled, "
        f"{speed / 1048576:.2f} MB/s, connection={conn}")
    if doomed or young:
        log(f"  [INFO] not counted as stalled: {len(doomed)} dead grab(s) being "
            f"replaced this run, {len(young)} new grab(s) under "
            f"{DEAD_NO_SEED_AGE_H}h old still finding seeds")
    # Looks stalled on the first sample: give qBittorrent time to reconnect
    # after the tunnel cycle before believing it.
    for _ in range(3):
        if not is_stalled(speed, incomplete, stalled):
            break
        log("  [INFO] nothing moving yet — re-checking in 60s (the VPN tunnel "
            "was only just cycled)")
        time.sleep(60)
        try:
            info = qbit_get(opener, "/api/v2/transfer/info")
            ts = qbit_get(opener, "/api/v2/torrents/info")
        except Exception as e:
            log(f"  [FAIL] can't read transfer info: {e}")
            return
        speed, all_incomplete, doomed, young, incomplete, stalled = sample(info, ts)
        conn = info.get("connection_status", "unknown")
    if conn not in ("connected", "firewalled"):
        log(f"  [WARN] qBittorrent connection status is '{conn}' — check gluetun")
        alert(f"qBittorrent connection status is '{conn}' (expected connected)")
    if not incomplete:
        return
    # Two thirds stalled with no meaningful throughput is the signature of the
    # 2026-08-07 incident. A handful of slow torrents alongside healthy ones is
    # normal and must stay quiet, or the alert gets ignored.
    #
    # 2026-08-08: this used to require `speed == 0` exactly, and that let the
    # whole thing through — the 03:00 run saw 13 of 15 stalled but measured
    # 0.10 MB/s dribbling out of two half-finished torrents, so it logged
    # "pipeline moving" and stayed silent for another day. Any single crawling
    # torrent was enough to suppress the alarm. Compare against a floor
    # instead: below this, nothing is meaningfully being fetched.
    if is_stalled(speed, incomplete, stalled):
        log(f"  [WARN] pipeline appears stalled: {len(stalled)}/"
            f"{len(incomplete)} incomplete torrents stalled at 0 B/s")
        alert(f"download pipeline stalled: {len(stalled)}/{len(incomplete)} "
              f"incomplete torrents at 0 B/s (VPN up, connection={conn}). "
              f"Dead grabs clear automatically after {DEAD_NO_SEED_AGE_H}h "
              f"(zero-seed) or {DEAD_AGE_H}h; if this repeats, check indexer "
              f"seed quality.")
    else:
        log("  [OK]   pipeline moving or stalls within normal range")


def jf_request(method, path, headers=None, body=None):
    h = {"Authorization": f"MediaBrowser Token={JELLYFIN['key']}"}
    h.update(headers or {})
    return request(method, f"{JELLYFIN['url']}{path}", h, body)


def jf_items(itemtype, fields=""):
    f = f"&Fields={fields}" if fields else ""
    items = json.load(jf_request(
        "GET", f"/Items?Recursive=true&IncludeItemTypes={itemtype}"
               f"&CollapseBoxSetItems=false&Limit=30000{f}")).get("Items", [])
    # Without CollapseBoxSetItems=false Jellyfin 12 folds every movie that
    # belongs to a collection into its BoxSet, so a large share of the
    # library never came back here and was never checked.
    # Newer Jellyfin versions also return BoxSet collections from an
    # IncludeItemTypes=Movie query — filter to an exact Type match so every
    # caller keeps getting only what it actually asked for.
    return [i for i in items if i.get("Type") == itemtype]


def fix_missing_artwork():
    """Find Jellyfin items with no poster and give them one.

    Added 2026-08-08 after 17 items (1 movie, 1 series, 15 seasons) were found
    showing blank tiles. Order matters:

      1. Refresh images only. metadataRefreshMode stays None deliberately —
         a FullRefresh of *metadata* re-runs the filename parser and can
         overwrite a correctly-matched title with the raw release name (it
         renamed "Mortal Kombat II" to "Mortal.Kombat.II.2026.DCPRip.1080p-
         SOFCJ" during the manual repair). Images are what's missing; leave
         the metadata alone.
      2. Whatever is still bare afterwards has no artwork upstream at all, so
         seasons inherit their series poster rather than staying blank.

    Nothing here deletes or replaces existing artwork: every write targets an
    item that currently has no Primary image.
    """
    log("Artwork check (items with no poster):")
    try:
        missing = {t: [i for i in jf_items(t)
                       if not (i.get("ImageTags") or {}).get("Primary")]
                   for t in ARTWORK_TYPES}
    except Exception as e:
        log(f"  [FAIL] can't read Jellyfin library ({e})")
        return
    total = sum(len(v) for v in missing.values())
    if not total:
        log("  [OK]   every movie/series/season/episode has a poster")
        return
    log(f"  [INFO] {total} item(s) missing a poster: "
        + ", ".join(f"{t}={len(v)}" for t, v in missing.items() if v))

    for t, items in missing.items():
        for i in items:
            try:
                jf_request("POST",
                           f"/Items/{i['Id']}/Refresh"
                           "?metadataRefreshMode=None"
                           "&imageRefreshMode=FullRefresh"
                           "&replaceAllImages=false",
                           {"Content-Length": "0"})
            except urllib.error.HTTPError as e:
                log(f"  [WARN] refresh failed for {i.get('Name')} ({e.code})")
    time.sleep(45)  # provider fetches are queued, not synchronous

    # Seasons with nothing upstream: inherit the series poster.
    try:
        seasons = {i["Id"]: i for i in jf_items("Season", "ParentId")}
        series = {i["Id"]: i for i in jf_items("Series")}
    except Exception as e:
        log(f"  [FAIL] can't re-read library ({e})")
        return
    inherited = 0
    for sid, s in seasons.items():
        if (s.get("ImageTags") or {}).get("Primary"):
            continue
        parent = series.get(s.get("SeriesId") or s.get("ParentId"))
        if not parent or not (parent.get("ImageTags") or {}).get("Primary"):
            continue
        try:
            img = jf_request("GET",
                             f"/Items/{parent['Id']}/Images/Primary?maxWidth=600")
            ctype = img.headers.get("Content-Type", "image/jpeg")
            jf_request("POST", f"/Items/{sid}/Images/Primary",
                       {"Content-Type": ctype},
                       base64.b64encode(img.read()))
            inherited += 1
        except urllib.error.HTTPError as e:
            log(f"  [WARN] could not set poster on "
                f"{s.get('SeriesName')} / {s.get('Name')} ({e.code})")
    if inherited:
        log(f"  [FIX ] {inherited} season(s) inherited their series poster")

    # Collections with nothing upstream: hand-grouped ones have no TMDb
    # collection id, so no provider will ever return a poster and they would
    # warn + email every single night. Give them the poster of their first
    # member that has one.
    boxed = 0
    try:
        uid = next(u["Id"] for u in json.load(jf_request("GET", "/Users"))
                   if (u.get("Policy") or {}).get("IsAdministrator"))
        bare_sets = [b for b in jf_items("BoxSet")
                     if not (b.get("ImageTags") or {}).get("Primary")]
    except Exception as e:
        log(f"  [WARN] can't list collections for poster inheritance ({e})")
        bare_sets = []
    for b in bare_sets:
        try:
            kids = json.load(jf_request(
                "GET", f"/Users/{uid}/Items?ParentId={b['Id']}")).get("Items", [])
            donor = next((k for k in kids
                          if (k.get("ImageTags") or {}).get("Primary")), None)
            if not donor:
                continue
            img = jf_request("GET",
                             f"/Items/{donor['Id']}/Images/Primary?maxWidth=600")
            ctype = img.headers.get("Content-Type", "image/jpeg")
            jf_request("POST", f"/Items/{b['Id']}/Images/Primary",
                       {"Content-Type": ctype},
                       base64.b64encode(img.read()))
            boxed += 1
        except Exception as e:
            log(f"  [WARN] could not set poster on collection "
                f"{b.get('Name')} ({e})")
    if boxed:
        log(f"  [FIX ] {boxed} collection(s) took the poster of a film they contain")
    inherited += boxed

    # Uploaded images don't appear in ImageTags until the library re-indexes,
    # and clients key off those tags — without this the posters exist on disk
    # but still render as blank tiles.
    if inherited:
        try:
            jf_request("POST", "/Library/Refresh", {"Content-Length": "0"})
            log("  [FIX ] triggered library re-index so new posters register")
        except urllib.error.HTTPError as e:
            log(f"  [WARN] library re-index failed ({e.code})")

    try:
        left = sum(1 for t in ARTWORK_TYPES for i in jf_items(t)
                   if not (i.get("ImageTags") or {}).get("Primary"))
    except Exception:
        return
    if left:
        log(f"  [WARN] {left} item(s) still have no poster — no artwork "
            f"available from any provider, may need one set by hand")
        alert(f"{left} Jellyfin item(s) still missing a poster after repair")
    else:
        log("  [OK]   all posters present")


# 2026-11-26 (user: "add the black thumbnail check to the nightly routine").
# fix_missing_artwork() only catches items with NO image. Twelve episodes had
# an image that was simply black: the release shipped a black
# "<video>-thumb.jpg" next to the file, and Jellyfin's local-image provider
# beats TMDb, so even replaceAllImages=true and RemoteImages/Download kept
# the black one. A black frame at 200px wide compresses to ~420-480 bytes
# (BlurHash all zeros); real artwork is many KB.
BLACK_THUMB_MAX_BYTES = 600
BLACK_THUMB_RECYCLE = "{{MEDIA_POOL}}/recycle-bin/black-thumbs"


def _thumb_bytes(item_id, tag):
    try:
        return len(jf_request(
            "GET", f"/Items/{item_id}/Images/Primary?tag={tag}&maxWidth=200").read())
    except Exception:
        return -1   # fetch failure: not our concern here (missing-artwork handles it)


def _is_black_file(path):
    """True when ffmpeg measures the image's average brightness as near-black."""
    try:
        out = subprocess.run(
            ["ffmpeg", "-hide_banner", "-i", path, "-vf",
             "signalstats,metadata=print:key=lavfi.signalstats.YAVG",
             "-f", "null", "-"], capture_output=True, text=True, timeout=60)
        m = re.search(r"YAVG=([0-9.]+)", out.stdout + out.stderr)
        return float(m.group(1)) < 20 if m else True  # unreadable -> treat as junk
    except Exception:
        return False


def fix_black_thumbnails():
    """Find posters/thumbnails that are black (or near-empty) and replace them.

    1. Every Movie/Series/Season/Episode/BoxSet Primary image is fetched at
       200px; anything <= BLACK_THUMB_MAX_BYTES is suspect.
    2. If that image is a local sidecar file in the media folders and ffmpeg
       confirms it is black, it is MOVED to BLACK_THUMB_RECYCLE/<date>/
       (never deleted), then the item's images are refreshed from TMDb/TVDb.
    3. Episodes with no online still get a frame grabbed from 40% into their
       own video; seasons fall back to their series poster.
    """
    log("Black thumbnail check (posters/stills that render black):")
    if not shutil.which("ffmpeg"):
        log("  [SKIP] needs ffmpeg")
        return
    try:
        items = [i for t in ARTWORK_TYPES for i in jf_items(t, "Path")
                 if (i.get("ImageTags") or {}).get("Primary")]
    except Exception as e:
        log(f"  [FAIL] can't read Jellyfin library ({e})")
        return
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(8) as ex:
        sizes = list(ex.map(lambda i: _thumb_bytes(i["Id"], i["ImageTags"]["Primary"]), items))
    bad = [i for i, n in zip(items, sizes) if 0 <= n <= BLACK_THUMB_MAX_BYTES]
    if not bad:
        log(f"  [OK]   {len(items)} images checked, none black")
        return
    log(f"  [INFO] {len(bad)} black/blank image(s) out of {len(items)}")

    rb = os.path.join(BLACK_THUMB_RECYCLE, time.strftime("%Y%m%d"))
    moved = 0
    for i in bad:
        try:
            imgs = json.load(jf_request("GET", f"/Items/{i['Id']}/Images"))
            src = next((x.get("Path") for x in imgs
                        if x.get("ImageType") == "Primary"), "") or ""
            host = _audit_to_host(src)
            # Only sidecars in the media pool; Jellyfin's own /config/metadata
            # copies are replaced by the refresh below.
            if host != src and os.path.isfile(host) and _is_black_file(host):
                os.makedirs(rb, exist_ok=True)
                shutil.move(host, os.path.join(rb, os.path.basename(host)))
                moved += 1
            jf_request("POST", f"/Items/{i['Id']}/Refresh?metadataRefreshMode=None"
                       "&imageRefreshMode=FullRefresh&replaceAllImages=true",
                       {"Content-Length": "0"})
        except Exception as e:
            log(f"  [WARN] {i.get('SeriesName') or ''} {i.get('Name')}: {e}")
    if moved:
        log(f"  [FIX ] moved {moved} black sidecar image(s) to {rb}")
    time.sleep(60)   # image refreshes are queued

    # Second pass: whatever is still black has nothing online.
    still = []
    for i in bad:
        try:
            cur = json.load(jf_request("GET", f"/Items?Ids={i['Id']}&Fields=Path"))["Items"][0]
        except Exception:
            continue
        tag = (cur.get("ImageTags") or {}).get("Primary")
        if tag and _thumb_bytes(i["Id"], tag) > BLACK_THUMB_MAX_BYTES:
            continue
        still.append(cur)
    uploaded = 0
    for i in still:
        data = None
        try:
            if i.get("Type") == "Episode" and i.get("Path"):
                vid = _audit_to_host(i["Path"])
                dur = float(subprocess.run(
                    ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                     "-of", "csv=p=0", vid], capture_output=True, text=True,
                    timeout=60).stdout.strip() or 0)
                if dur > 0:
                    out = subprocess.run(
                        ["ffmpeg", "-v", "error", "-ss", str(dur * 0.4), "-i", vid,
                         "-frames:v", "1", "-vf", "scale=960:-2", "-q:v", "3",
                         "-f", "image2", "-"], capture_output=True, timeout=120).stdout
                    data = out if len(out) > 2000 else None
            elif i.get("Type") == "Season" and i.get("SeriesId"):
                data = jf_request("GET", f"/Items/{i['SeriesId']}/Images/Primary?maxWidth=600").read()
            if data:
                jf_request("POST", f"/Items/{i['Id']}/Images/Primary",
                           {"Content-Type": "image/jpeg"}, base64.b64encode(data))
                uploaded += 1
        except Exception as e:
            log(f"  [WARN] fallback image failed for {i.get('Name')}: {e}")
    if uploaded:
        log(f"  [FIX ] {uploaded} item(s) given a video frame / series poster "
            "(no online artwork)")
    # Uploaded images only register in ImageTags after a re-index.
    try:
        jf_request("POST", "/Library/Refresh", {"Content-Length": "0"})
    except Exception:
        pass
    fixed = len(bad) - len(still) + uploaded
    log(f"  [FIX ] {fixed}/{len(bad)} black image(s) replaced")
    if len(bad) - fixed > 0:
        alert(f"{len(bad) - fixed} Jellyfin image(s) are still black after repair "
              "(no artwork online, needs one set by hand)")


# 2026-11-16 (user: "on jellyfin ... Cam on the early release ... once it
# updates it removes the cam on the thumbnail", then "add the imdb score at
# the bottom ... yellow star ... so it will show on tv versions of jellyfin").
# Both are burned into the poster image itself so every client (TV apps
# included, which can't run injected JS) shows them.
#   * CAM tag (top-left, red) on movies whose Radarr file is a CAM/TS-class
#     quality. Radarr's quality is the truth: filenames say "TS", "camrip",
#     "CAM.1080p" inconsistently.
#   * IMDb rating (bottom-left, yellow star) on every movie and series, from
#     IMDb's free daily title.ratings dataset matched on the Jellyfin IMDb id.
CAM_QUALITIES = {"CAM", "TELESYNC", "TELECINE", "WORKPRINT", "DVDSCR",
                 "REGIONAL"}
POSTER_STATE_DIR = os.path.expanduser("~/.dbmedia/state/poster-badges")
IMDB_RATINGS_URL = "https://datasets.imdbws.com/title.ratings.tsv.gz"
IMDB_RATINGS_FILE = os.path.join(POSTER_STATE_DIR, "title.ratings.tsv.gz")
IMDB_MIN_VOTES = 10
# Bump when the badge layout changes: every badged poster is redrawn once.
BADGE_STYLE = 3
# Seasons carry their show rating (IMDb rates shows, not seasons).
BADGE_TYPES = ("Movie", "Series", "Season")


def _badge_font():
    """A bold TTF for ffmpeg drawtext (DejaVu has the star glyph)."""
    for f in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
              "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
              "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
              "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf",
              "/usr/local/share/fonts/dejavu/DejaVuSans-Bold.ttf"):
        if os.path.exists(f):
            return f
    try:
        f = subprocess.run(["fc-match", "-f", "%{file}", "DejaVu Sans:bold"],
                           capture_output=True, text=True, timeout=10).stdout
        return f if f and os.path.exists(f) else None
    except Exception:
        return None


def _render_badges(src, dst, cam, rating, font):
    """Burn the wanted badges into a poster with ffmpeg."""
    f = []
    if cam:
        f += ["drawbox=x=iw*0.05:y=iw*0.05:w=iw*0.36:h=iw*0.15:"
              "color=black@0.45:t=fill",
              "drawbox=x=iw*0.04:y=iw*0.04:w=iw*0.36:h=iw*0.15:"
              "color=0xE50914@1:t=fill",
              "drawbox=x=iw*0.04:y=iw*0.04:w=iw*0.36:h=iw*0.15:"
              "color=white@0.9:t=max(2\\,iw*0.006)",
              f"drawtext=fontfile={font}:text=CAM:fontcolor=white:"
              "fontsize=w*0.105:x=w*0.04+(w*0.36-tw)/2:y=w*0.04+(w*0.15-th)/2"]
    if rating:
        # Bottom-left (user's choice, 2026-11-16; a top-left layout was tried
        # and dropped -- TV apps do show the bottom badge).
        top = "h-w*0.04-w*0.13+(w*0.13-th)/2"
        f += ["drawbox=x=iw*0.04:y=ih-iw*0.17:w=iw*0.30:h=iw*0.13:"
              "color=black@0.72:t=fill",
              f"drawtext=fontfile={font}:text='★':fontcolor=0xF5C518:"
              f"fontsize=w*0.095:x=w*0.065:y={top}",
              f"drawtext=fontfile={font}:text='{rating}':fontcolor=white:"
              f"fontsize=w*0.085:x=w*0.17:y={top}"]
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-i", src, "-vf", ",".join(f), "-q:v", "3",
                    "-frames:v", "1", dst], check=True, timeout=60)


def _imdb_ratings(wanted):
    """{tconst: "7.4"} for the ids in `wanted`, from IMDb's daily dataset
    (re-downloaded when older than 20h; a stale copy is used if that fails)."""
    import gzip
    fresh = (os.path.exists(IMDB_RATINGS_FILE) and
             time.time() - os.path.getmtime(IMDB_RATINGS_FILE) < 20 * 3600)
    if not fresh:
        try:
            req = urllib.request.Request(IMDB_RATINGS_URL,
                                         headers={"User-Agent": "media-stack-selfheal"})
            data = urllib.request.urlopen(req, timeout=120).read()
            tmp = IMDB_RATINGS_FILE + ".part"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, IMDB_RATINGS_FILE)
        except Exception as e:
            log(f"  [WARN] IMDb ratings download failed ({e})"
                + ("; using the previous copy" if os.path.exists(IMDB_RATINGS_FILE) else ""))
    out = {}
    if not os.path.exists(IMDB_RATINGS_FILE):
        return out
    with gzip.open(IMDB_RATINGS_FILE, "rt", encoding="utf-8") as f:
        next(f, None)
        for line in f:
            t, avg, votes = line.rstrip("\n").split("\t")
            if t in wanted and int(votes) >= IMDB_MIN_VOTES:
                out[t] = f"{float(avg):.1f}"
    return out


def poster_badges():
    """Keep Jellyfin posters wearing the right CAM / IMDb-rating badges.

    The clean poster is kept once in POSTER_STATE_DIR/<id>.jpg; the badged
    copy is always rendered from it, so badges never stack. <id>.json holds
    the ImageTag of our upload and the badges it carries. Badges are redrawn
    when they should change (CAM upgraded away, rating moved); a poster with
    no badges wanted gets its original back. If Jellyfin replaced our poster
    itself (new ImageTag), the new image becomes the clean original.
    """
    log("Poster badges (CAM early releases + IMDb rating):")
    os.makedirs(POSTER_STATE_DIR, exist_ok=True)
    import fcntl
    lock = open(os.path.join(POSTER_STATE_DIR, ".lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("  [SKIP] another poster-badge run is in progress")
        return
    font = _badge_font()
    if not font or not shutil.which("ffmpeg"):
        log("  [SKIP] needs ffmpeg and a DejaVu Sans Bold font")
        return
    try:
        items = {i["Id"]: i for t in BADGE_TYPES
                 for i in jf_items(t, "ProviderIds")}
    except Exception as e:
        log(f"  [FAIL] can't read Jellyfin ({e})")
        return
    try:
        cam = {m["tmdbId"] for m in arr_get(RADARR, "/movie")
               if (((m.get("movieFile") or {}).get("quality") or {})
                   .get("quality") or {}).get("name") in CAM_QUALITIES}
    except Exception as e:
        # No Radarr: rating badges still work; CAM badges stay as they are.
        log(f"  [WARN] can't read Radarr ({e}); CAM badges unchanged")
        cam = None
    # IMDb id: Jellyfin's own, else the one Radarr/Sonarr hold for the same
    # TMDb/TVDb id (Jellyfin had none for e.g. "Monster: The Ed Gein Story").
    arr_imdb = {}
    for arr, path, keys in ((RADARR, "/movie", ("tmdbId",)),
                            (SONARR, "/series", ("tvdbId", "tmdbId"))):
        try:
            for r in arr_get(arr, path):
                if r.get("imdbId"):
                    for k in keys:
                        if r.get(k):
                            arr_imdb[(k, str(r[k]))] = r["imdbId"]
        except Exception:
            pass

    def imdb_id(i):
        p = i.get("ProviderIds") or {}
        if p.get("Imdb"):
            return p["Imdb"]
        if i.get("Type") == "Movie":
            return arr_imdb.get(("tmdbId", str(p.get("Tmdb"))))
        return (arr_imdb.get(("tvdbId", str(p.get("Tvdb"))))
                or arr_imdb.get(("tmdbId", str(p.get("Tmdb")))))

    ratings = _imdb_ratings({imdb_id(i) for i in items.values()} - {None})
    if not ratings:
        log("  [WARN] no IMDb ratings available; leaving rating badges as they are")

    state_cam = {}
    if cam is None:
        for fn in os.listdir(POSTER_STATE_DIR):
            if fn.endswith(".json"):
                try:
                    state_cam[fn[:-5]] = json.load(
                        open(os.path.join(POSTER_STATE_DIR, fn))).get("cam")
                except ValueError:
                    pass

    def want(i):
        p = i.get("ProviderIds") or {}
        tm = p.get("Tmdb")
        if cam is None:
            is_cam = bool(state_cam.get(i["Id"]))
        else:
            is_cam = (i.get("Type") == "Movie" and str(tm or "").isdigit()
                      and int(tm) in cam)
        if i.get("Type") == "Season":
            show = items.get(i.get("SeriesId") or i.get("ParentId"))
            r = ratings.get(imdb_id(show)) if ratings and show else None
        else:
            r = ratings.get(imdb_id(i)) if ratings else None
        return {"cam": is_cam, "rating": r}

    def upload(iid, path):
        with open(path, "rb") as f:
            jf_request("POST", f"/Items/{iid}/Images/Primary",
                       {"Content-Type": "image/jpeg"}, base64.b64encode(f.read()))
        got = json.load(jf_request("GET", f"/Items?Ids={iid}&Fields=ImageTags"))
        return ((got.get("Items") or [{}])[0].get("ImageTags") or {}).get("Primary")

    done = {"badged": 0, "restored": 0, "failed": 0}
    for iid, item in items.items():
        tag = (item.get("ImageTags") or {}).get("Primary")
        if not tag:
            continue
        meta_p = os.path.join(POSTER_STATE_DIR, iid + ".json")
        orig = os.path.join(POSTER_STATE_DIR, iid + ".jpg")
        meta = {}
        if os.path.exists(meta_p):
            try:
                meta = json.load(open(meta_p))
            except ValueError:
                meta = {}
        w = want(item)
        if not ratings and meta.get("rating"):
            w["rating"] = meta["rating"]       # dataset missing: keep as is
        ours = meta.get("tag") == tag
        if (ours and meta.get("cam") == w["cam"] and meta.get("rating") == w["rating"]
                and meta.get("style") == BADGE_STYLE):
            continue
        if not ours and not (w["cam"] or w["rating"]):
            continue                            # untouched poster, nothing wanted
        try:
            if not ours or not os.path.exists(orig):
                # current image is clean (new item, or Jellyfin replaced ours)
                img = jf_request("GET", f"/Items/{iid}/Images/Primary"
                                        "?maxWidth=1000&quality=92&format=Jpg").read()
                with open(orig, "wb") as f:
                    f.write(img)
            if w["cam"] or w["rating"]:
                out = os.path.join(POSTER_STATE_DIR, iid + ".badged.jpg")
                try:
                    _render_badges(orig, out, w["cam"], w["rating"], font)
                    new_tag = upload(iid, out)
                finally:
                    if os.path.exists(out):
                        os.remove(out)
                json.dump({"tag": new_tag, "name": item.get("Name"),
                           "style": BADGE_STYLE, **w},
                          open(meta_p, "w"))
                done["badged"] += 1
                if bool(meta.get("cam")) != w["cam"] and item.get("Type") == "Movie":
                    log(f"  [FIX ] {item.get('Name')}: CAM badge "
                        + ("added" if w["cam"] else "removed (upgraded)"))
            else:
                upload(iid, orig)
                for p in (meta_p, orig):
                    os.remove(p)
                done["restored"] += 1
                if meta.get("cam"):
                    log(f"  [FIX ] {item.get('Name')}: upgraded from CAM, "
                        "original poster restored")
        except Exception as e:
            done["failed"] += 1
            if done["failed"] <= 5:
                log(f"  [WARN] couldn't badge {item.get('Name')} ({e})")
    log(f"  [OK]   {len(items)} poster(s) checked: {done['badged']} redrawn, "
        f"{done['restored']} restored, {done['failed']} failed; "
        f"{len(cam) if cam is not None else '?'} CAM movie(s), {len(ratings)} with an IMDb rating")


def clean_orphaned_downloads(opener):
    """Remove downloads-folder leftovers *arr no longer tracks in qBittorrent
    (imported + already removed via removeCompletedDownloads, or manually
    cleared) — but ONLY if every file inside already has a hardlink twin in
    the library (st_nlink > 1). That's what Radarr/Sonarr's hardlink-import
    leaves behind on a successful import, so it's the actual, checkable
    signal that a copy safely exists elsewhere. A file with nlink==1 is the
    only copy anywhere and is never touched, even past the grace period."""
    log("Downloads folder cleanup:")
    if not os.path.isdir(DOWNLOADS_DIR):
        log(f"  [SKIP] {DOWNLOADS_DIR} not present on this host")
        return
    try:
        ts = qbit_get(opener, "/api/v2/torrents/info")
    except Exception as e:
        log(f"  [FAIL] can't list torrents for cleanup: {e}")
        return
    active_names = {t.get("name", "") for t in ts}
    # 2026-12-10: a torrent's display name need not match what it writes to
    # disk (Above.the.Below...CinemaCity -> ...camrip.1080p.mkv; a Rebels
    # torrent named without the episode title wrote a folder with it), so
    # both looked "untracked". Map each torrent by its top-level entry on disk.
    by_entry = {}
    for t in ts:
        cp, sp = t.get("content_path") or "", t.get("save_path") or ""
        if cp and sp:
            top = os.path.relpath(cp, sp).split(os.sep)[0]
            if top and not top.startswith(".."):
                by_entry[top] = t
                active_names.add(top)
    complete_hashes = {t.get("hash", "") for t in ts if t.get("progress") == 1}
    stuck_fixed = []
    PARTFILE_RE = re.compile(r"^\.([0-9a-f]{40})\.parts$")

    try:
        entries = os.listdir(DOWNLOADS_DIR)
    except Exception as e:
        log(f"  [FAIL] can't list {DOWNLOADS_DIR}: {e}")
        return

    removed, removed_partfiles, kept_unimported, removed_foreign = 0, 0, 0, 0
    kept_names = []
    for entry in entries:
        if entry == "incomplete":
            continue
        if entry in active_names:
            # Still a torrent. Normally fine (seeding an imported file), but a
            # finished torrent whose files were never hardlinked into the
            # library is a stuck import: resolve it or flag it.
            t = by_entry.get(entry)
            if (t and t.get("progress") == 1
                    and t.get("category") in (RADARR["cat"], SONARR["cat"])
                    and (NOW - (t.get("completion_on") or NOW)) / 3600 >= DOWNLOADS_GRACE_H):
                full = os.path.join(DOWNLOADS_DIR, entry)
                files = ([os.path.join(r, n) for r, _, ns in os.walk(full) for n in ns]
                         if os.path.isdir(full) else [full])
                try:
                    unlinked = files and all(os.stat(f).st_nlink == 1 for f in files)
                except FileNotFoundError:
                    unlinked = False
                if unlinked:
                    res = resolve_stuck_import(opener, entry, t)
                    if res:
                        stuck_fixed.append(res)
                    elif not clear_foreign_audio_download(opener, entry, full, files):
                        kept_unimported += 1
                        kept_names.append(entry)
            continue


        # qBittorrent's own per-piece completion bitfield for a torrent,
        # named by infohash rather than display name (so the check above
        # never matches it). Once that torrent is fully complete/seeding,
        # the bitfield is provably redundant with the finished file on disk
        # — unlike everything else this function considers, it's qBittorrent
        # housekeeping, not user media, so it's safe to remove outright.
        # Left alone it lingers long past its torrent's completion and
        # inflates "untracked, needs a manual look" every night.
        m = PARTFILE_RE.match(entry)
        if m:
            full = os.path.join(DOWNLOADS_DIR, entry)
            try:
                mtime = os.path.getmtime(full)
            except FileNotFoundError:
                continue
            if (NOW - mtime) / 3600 < DOWNLOADS_GRACE_H:
                continue
            if m.group(1) in complete_hashes:
                try:
                    os.remove(full)
                    removed_partfiles += 1
                except Exception as e:
                    log(f"  [WARN] failed to remove stale partfile '{entry}': {e}")
            else:
                kept_unimported += 1
                kept_names.append(entry)
            continue
        full = os.path.join(DOWNLOADS_DIR, entry)
        try:
            mtime = os.path.getmtime(full)
        except FileNotFoundError:
            continue
        if (NOW - mtime) / 3600 < DOWNLOADS_GRACE_H:
            continue  # too fresh — could still be mid-import

        if os.path.isdir(full) and not os.path.islink(full):
            files = [os.path.join(r, n) for r, _, ns in os.walk(full) for n in ns]
        elif os.path.isfile(full):
            files = [full]
        else:
            continue
        if not files:
            continue

        try:
            all_imported = all(os.stat(f).st_nlink > 1 for f in files)
        except FileNotFoundError:
            continue
        if not all_imported:
            if clear_foreign_audio_download(opener, entry, full, files):
                removed_foreign += 1
            else:
                kept_unimported += 1
                kept_names.append(entry)
            continue

        try:
            if os.path.isdir(full) and not os.path.islink(full):
                shutil.rmtree(full)
            else:
                os.remove(full)
            removed += 1
        except Exception as e:
            log(f"  [WARN] failed to remove orphan '{entry}': {e}")

    if removed:
        log(f"  [FIX ] removed {removed} orphaned download(s) — each had a "
            f"hardlink twin already in the library, so no data was lost")
    if removed_partfiles:
        log(f"  [FIX ] removed {removed_partfiles} stale qBittorrent partfile(s) "
            f"left behind by a now-fully-complete torrent")
    if not removed and not removed_partfiles:
        log("  [OK]   no orphaned downloads to clean")
    for msg in stuck_fixed:
        log(f"  [FIX ] {msg}")
    if removed_foreign:
        log(f"  [FIX ] cleared {removed_foreign} download(s) the *arr refused for foreign audio "
            f"(release blocklisted, torrent and file removed — the library copy is untouched)")
    if kept_unimported:
        log(f"  [WARN] left {kept_unimported} untracked item(s) alone — no "
            f"library hardlink found (never imported), needs a manual look: "
            + "; ".join(kept_names[:5]) + (" …" if len(kept_names) > 5 else ""))


# A release with foreign audio that Radarr/Sonarr refused (English-only) used to sit in downloads as "untracked, needs a manual look".
# Ask the *arr why each never-imported download was refused; if every file was refused only
# because of foreign audio, blocklist that release, remove its torrent and the file. Anything
# refused for another reason is still left for a person to look at.
ARR_DOWNLOADS = "/data/media/downloads"    # DOWNLOADS_DIR as Radarr/Sonarr see it (/mnt/storage -> /data/media)


def resolve_stuck_import(opener, entry, t):
    """A finished torrent the *arr grabbed but never imported. Returns a log
    message if it was resolved, else None (left for a person).

    2026-12-10, two cases from one night:
      - Radarr: "found multiple movies: Above & Below (2026), Above the Below
        (2026)" -- the grab history already says which movie it was for, so
        import it into that one (hardlink, torrent keeps seeding).
      - Sonarr: a Rebels S03E17 WEB-DL finished after a Bluray season pack had
        been imported for the same episode -- superseded, so the torrent and
        its files are only wasted space."""
    h = (t.get("hash") or "").upper()
    for arr, name in ((RADARR, "Radarr"), (SONARR, "Sonarr")):
        if t.get("category") != arr["cat"]:
            continue
        try:
            grabs = [r for r in arr_get(arr, f"/history?downloadId={h}&eventType=1&pageSize=50")
                     .get("records", []) if (r.get("downloadId") or "").upper() == h]
        except Exception:
            return None
        if not grabs:
            return None
        grabbed_at = min(r["date"] for r in grabs)
        movie = arr is RADARR
        ids = sorted({r["movieId"] if movie else r["episodeId"] for r in grabs})

        def imported_since(i):
            key = "movieId" if movie else "episodeId"
            try:
                recs = arr_get(arr, f"/history?{key}={i}&eventType=3&pageSize=20").get("records", [])
            except Exception:
                return False
            return any(r.get("date", "") > grabbed_at
                       and (r.get("downloadId") or "").upper() != h for r in recs)

        try:
            if movie:
                have = [arr_get(arr, f"/movie/{i}").get("hasFile") for i in ids]
            else:
                have = [arr_get(arr, f"/episode/{i}").get("hasFile") for i in ids]
        except Exception:
            return None

        if all(have):
            # superseded only if another release was imported AFTER this grab
            if not all(imported_since(i) for i in ids):
                return None
            try:
                qbit_post(opener, "/api/v2/torrents/delete",
                          {"hashes": t["hash"], "deleteFiles": "true"})
            except Exception as e:
                log(f"  [WARN] {name}: couldn't remove superseded '{entry[:60]}': {e}")
                return None
            return (f"{name}: '{entry[:60]}' finished after a better copy was already "
                    f"imported — superseded torrent and files removed (library untouched)")

        if movie and len(ids) != 1:
            return None
        try:
            cands = arr_get(arr, f"/manualimport?downloadId={h}&filterExistingFiles=false")
        except Exception:
            return None
        files = []
        for c in cands:
            reasons = " ".join(r.get("reason", "") for r in (c.get("rejections") or []))
            if "Foreign Audio" in reasons or "Sample" in reasons:
                return None
            f = {"path": c["path"], "folderName": c.get("folderName", ""),
                 "quality": c["quality"], "languages": c.get("languages") or [],
                 "releaseGroup": c.get("releaseGroup", ""), "downloadId": h,
                 "indexerFlags": c.get("indexerFlags", 0)}
            if movie:
                f["movieId"] = ids[0]
            else:
                eps = [e["id"] for e in (c.get("episodes") or [])]
                sid = (c.get("series") or {}).get("id")
                if not eps or not sid or not set(eps) <= set(ids):
                    return None
                f.update(seriesId=sid, episodeIds=eps)
            files.append(f)
        if not files:
            return None
        try:
            request("POST", f"{arr['url']}/api/v3/command",
                    {"X-Api-Key": arr["key"], "Content-Type": "application/json"},
                    json.dumps({"name": "ManualImport", "files": files,
                                "importMode": "copy"}).encode())
        except Exception as e:
            log(f"  [WARN] {name}: manual import of '{entry[:60]}' failed: {e}")
            return None
        return (f"{name}: '{entry[:60]}' was never imported (couldn't auto-match) — "
                f"imported into the {'movie' if movie else 'episode(s)'} it was grabbed for")
    return None


def clear_foreign_audio_download(opener, entry, full, files):
    for arr, name in ((RADARR, "Radarr"), (SONARR, "Sonarr")):
        try:
            q = urllib.parse.urlencode({"folder": f"{ARR_DOWNLOADS}/{entry}", "filterExistingFiles": "false"})
            items = arr_get(arr, f"/manualimport?{q}")
        except Exception:
            continue
        if not items:
            continue
        reasons = [r.get("reason", "") for it in items for r in (it.get("rejections") or [])]
        if not reasons or not all("Foreign Audio" in r for r in reasons):
            return False      # refused for something else (or not at all): a person should look
        if any(os.stat(f).st_nlink > 1 for f in files):
            return False
        # blocklist the grab so the same release isn't fetched again
        try:
            hist = arr_get(arr, "/history?pageSize=200&sortKey=date&sortDirection=descending&eventType=1")
            stem = re.sub(r"\.[a-z0-9]{2,4}$", "", entry, flags=re.I)
            for h in hist.get("records", []):
                if h.get("sourceTitle", "").replace(" ", ".") .startswith(stem[:40].replace(" ", ".")):
                    request("POST", f"{arr['url']}/api/v3/history/failed/{h['id']}", {"X-Api-Key": arr["key"]}, b"")
                    break
        except Exception as e:
            log(f"  [WARN] {name}: couldn't blocklist '{entry}': {e}")
        # its torrent (if still seeding a file nothing will use)
        if opener:
            try:
                for t in qbit_get(opener, "/api/v2/torrents/info"):
                    if t.get("content_path", "").rstrip("/").endswith(entry) or t.get("name") == entry:
                        qbit_post(opener, "/api/v2/torrents/delete", {"hashes": t["hash"], "deleteFiles": "false"})
            except Exception:
                pass
        try:
            shutil.rmtree(full) if os.path.isdir(full) and not os.path.islink(full) else os.remove(full)
        except Exception as e:
            log(f"  [WARN] couldn't remove '{entry}': {e}")
            return False
        log(f"  [FIX ] {name} refused '{entry[:70]}' for foreign audio — blocklisted and removed")
        return True
    return False


# After the VPN restarts, FlareSolverr (in gluetun's network) times out for a minute
# and Prowlarr marks its proxy failed: "All indexer proxies are unavailable due to failures".
# It stays flagged until Prowlarr's next health check. Re-test the proxy; if it answers, ask
# Prowlarr to re-check now; if not, restart FlareSolverr (it alone, never gluetun) and try again.
def prowlarr_proxy_health():
    h = {"X-Api-Key": PROWLARR["key"], "Content-Type": "application/json"}
    base = f"{PROWLARR['url']}/api/v1"
    try:
        health = json.load(request("GET", f"{base}/health", h))
    except Exception as e:
        log(f"  [WARN] Prowlarr health unreadable: {e}")
        return
    if not any("indexer proxies" in (x.get("message") or "").lower() for x in health):
        log("  [OK]   Prowlarr indexer proxies healthy")
        return

    def test_all():
        okk = True
        for px in json.load(request("GET", f"{base}/indexerproxy", h)):
            try:
                request("POST", f"{base}/indexerproxy/test", h, json.dumps(px).encode(), timeout=90)
            except Exception:
                okk = False
        return okk
    passed = test_all()
    if not passed:
        docker("restart", "flaresolverr")
        time.sleep(25)
        passed = test_all()
    if passed:
        request("POST", f"{base}/command", h, json.dumps({"name": "CheckHealth"}).encode())
        log("  [FIX ] Prowlarr indexer proxy was flagged down; it answers again" + (" after restarting FlareSolverr" if not passed else "") + " — health re-checked")
    else:
        log("  [FAIL] Prowlarr indexer proxy (FlareSolverr) still not answering after a restart")


# Jellyfin sometimes matches a file to the wrong film (a sequel to its behind-the-scenes special,
# a remake to the original ...). Re-identify only when the evidence is clear, so films
# known by a foreign/alternative title are left alone:
#   1. Radarr tracks the file and its year matches the filename -> use Radarr's TMDB id;
#   2. filename year is >1 year from Jellyfin's -> exact title+year match on TMDB;
#   3. Jellyfin's title is a longer variant of the filename title (shares words) -> exact title
#      match on TMDB within a year.
# Then every film whose TMDB collection exists as a Jellyfin collection is put in it.
_ROMAN = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6"}


def _clean_title(t):
    w = re.sub(r"[^a-z0-9]+", " ", (t or "").lower().replace("·", " ")).split()
    return " ".join(_ROMAN.get(x, x) for x in w)


def _jf(method, path, body=None):
    h = {"Authorization": f'MediaBrowser Token="{JELLYFIN["key"]}"', "Content-Type": "application/json"}
    r = request(method, f"{JELLYFIN['url']}{path}", h, json.dumps(body).encode() if body is not None else None)
    raw = r.read()
    return json.loads(raw) if raw else None


def _file_title_year(path):
    for name in (os.path.basename(path or ""), os.path.basename(os.path.dirname(path or ""))):
        m = re.match(r"(.+?)[ ._(\[]+((?:19|20)\d\d)\b", name)
        if m:
            return m.group(1).replace(".", " ").strip(), int(m.group(2))
    return None, None


# The film's .nfo still names the old (wrong) film and Jellyfin reads it on every refresh, which
# put Back to the Future Part II straight back to the special. Keep a copy, then remove it; with the
# Nfo saver on, Jellyfin writes a correct one after the re-match.
NFO_BACKUP = os.path.expanduser("~/.dbmedia/state/nfo-backups")


def _host_path(p):
    for c, h in (("/data/media", "{{MEDIA_POOL}}"),):
        if p.startswith(c + "/"):
            return h + p[len(c):]
    return p


def _drop_stale_nfo(path):
    hp = _host_path(path)
    d, stem = os.path.dirname(hp), os.path.splitext(os.path.basename(hp))[0]
    for cand in (os.path.join(d, stem + ".nfo"), os.path.join(d, "movie.nfo")):
        if os.path.isfile(cand):
            os.makedirs(NFO_BACKUP, exist_ok=True)
            shutil.copy2(cand, os.path.join(NFO_BACKUP, time.strftime("%Y%m%d-") + os.path.basename(cand)))
            os.remove(cand)


def fix_wrong_matches(dry=False):
    items = _jf("GET", "/Items?IncludeItemTypes=Movie&Recursive=true&Fields=ProviderIds,Path,ProductionYear")["Items"]
    try:
        radarr = {os.path.basename(m["path"].rstrip("/")): m for m in arr_get(RADARR, "/movie")}
    except Exception:
        radarr = {}
    fixes = []
    for it in items:
        path, cur = it.get("Path", ""), str(it.get("ProviderIds", {}).get("Tmdb", ""))
        ft, fy = _file_title_year(path)
        jy = it.get("ProductionYear") or 0
        m = radarr.get(os.path.basename(os.path.dirname(path)))
        if m:
            if str(m["tmdbId"]) != cur and fy and abs(m["year"] - fy) <= 1:
                fixes.append((it, str(m["tmdbId"]), f"{m['title']} ({m['year']}) per Radarr"))
            continue
        if not ft:
            continue
        a, b = _clean_title(ft), _clean_title(it["Name"])
        if a == b and abs(fy - jy) <= 1:
            continue
        variant = a != b and bool(set(a.split()) & set(b.split())) and abs(fy - jy) <= 1
        if abs(fy - jy) <= 1 and not variant:
            continue        # different title, same year: an alternative/foreign title, leave it
        try:
            res = _jf("POST", "/Items/RemoteSearch/Movie", {"SearchInfo": {"Name": ft, "Year": fy}, "ItemId": it["Id"]}) or []
        except Exception:
            continue
        exact = [r for r in res if _clean_title(r["Name"]) == a and r.get("ProviderIds", {}).get("Tmdb")
                 and (r.get("ProductionYear") == fy or (variant and abs((r.get("ProductionYear") or 0) - fy) <= 1))]
        if len(exact) >= 1 and len({r["ProviderIds"]["Tmdb"] for r in exact}) == 1 and exact[0]["ProviderIds"]["Tmdb"] != cur:
            r = exact[0]
            fixes.append((it, r["ProviderIds"]["Tmdb"], f"{r['Name']} ({r.get('ProductionYear')}) — file says {ft} {fy}"))
    for it, tmdb, why in fixes:
        if dry:
            log(f"  [DRY]  would re-match '{it['Name']}' ({it.get('ProductionYear')}) -> {why}")
            continue
        try:
            res = _jf("POST", "/Items/RemoteSearch/Movie", {"SearchInfo": {"ProviderIds": {"Tmdb": tmdb}}, "ItemId": it["Id"]}) or []
            if not res:
                raise RuntimeError("TMDB has no such film")
            _drop_stale_nfo(it.get("Path", ""))
            _jf("POST", f"/Items/RemoteSearch/Apply/{it['Id']}?ReplaceAllImages=true", res[0])
            log(f"  [FIX ] '{it['Name']}' was the wrong film -> {why}")
        except Exception as e:
            log(f"  [WARN] couldn't re-match '{it['Name']}': {e}")
    if not fixes:
        log("  [OK]   every film matches its file")
    if dry:
        return
    # a .nfo naming a different film than Jellyfin holds would flip it back on the next refresh
    stale = 0
    for it in _jf("GET", "/Items?IncludeItemTypes=Movie&Recursive=true&Fields=ProviderIds,Path")["Items"]:
        hp = _host_path(it.get("Path", "")); d, stem = os.path.dirname(hp), os.path.splitext(os.path.basename(hp))[0]
        for c in (os.path.join(d, stem + ".nfo"), os.path.join(d, "movie.nfo")):
            if not os.path.isfile(c):
                continue
            mm = re.search(r"<tmdbid>(\d+)", open(c, errors="replace").read())
            cur = str(it.get("ProviderIds", {}).get("Tmdb") or "")
            if mm and cur and mm.group(1) != cur:
                _drop_stale_nfo(it["Path"])
                request("POST", f"{JELLYFIN['url']}/Items/{it['Id']}/Refresh?metadataRefreshMode=FullRefresh&imageRefreshMode=Default&replaceAllMetadata=true",
                        {"Authorization": f'MediaBrowser Token="{JELLYFIN["key"]}"'}, b"")
                stale += 1
            break
    log(f"  [FIX ] rewrote {stale} out-of-date .nfo file(s) (old copies in {NFO_BACKUP})" if stale else "  [OK]   .nfo files agree with the matches")
    if fixes:
        time.sleep(30)       # let Jellyfin finish the new metadata (TmdbCollection comes with it)
    # collection membership
    sets = _jf("GET", "/Items?IncludeItemTypes=BoxSet&Recursive=true&Fields=ProviderIds")["Items"]
    by_tmdb = {str(b.get("ProviderIds", {}).get("Tmdb")): b for b in sets if b.get("ProviderIds", {}).get("Tmdb")}
    films = _jf("GET", "/Items?IncludeItemTypes=Movie&Recursive=true&Fields=ProviderIds")["Items"]
    want = {}
    for f in films:
        c = str(f.get("ProviderIds", {}).get("TmdbCollection") or "")
        if c in by_tmdb:
            want.setdefault(c, []).append(f)
    added = 0
    for c, fs in want.items():
        b = by_tmdb[c]
        have = {x["Id"] for x in _jf("GET", f"/Items?ParentId={b['Id']}&Recursive=false")["Items"]}
        miss = [f for f in fs if f["Id"] not in have]
        if miss:
            try:
                request("POST", f"{JELLYFIN['url']}/Collections/{b['Id']}/Items?Ids={','.join(f['Id'] for f in miss)}",
                        {"Authorization": f'MediaBrowser Token="{JELLYFIN["key"]}"'}, b"")
                added += len(miss)
                log(f"  [FIX ] added {', '.join(f['Name'] for f in miss)} to '{b['Name']}'")
            except Exception as e:
                log(f"  [WARN] couldn't add to '{b['Name']}': {e}")
    if not added:
        log("  [OK]   every film is in its collection")


# ── *arr ─────────────────────────────────────────────────────────────────────
def arr_get(arr, path):
    return json.load(request("GET", f"{arr['url']}/api/v3{path}",
                             {"X-Api-Key": arr["key"]}))


def arr_test_downloadclient(arr, name):
    try:
        clients = arr_get(arr, "/downloadclient")
    except Exception as e:
        log(f"  [FAIL] {name}: API unreachable ({e})")
        return
    if not clients:
        log(f"  [WARN] {name}: no download client configured")
        return
    body = json.dumps(clients[0]).encode()
    try:
        request("POST", f"{arr['url']}/api/v3/downloadclient/test",
                {"X-Api-Key": arr["key"], "Content-Type": "application/json"},
                body)
        log(f"  [OK]   {name}: download client reachable")
    except urllib.error.HTTPError as e:
        log(f"  [FAIL] {name}: download client test failed ({e.code})")


def arr_put(arr, path, payload):
    """PUT to an *arr resource, bypassing its live re-validation.

    Without forceSave the *arr re-tests the indexer against its tracker on every
    save and rejects the whole write with HTTP 400 if that tracker happens to be
    rate-limiting (429) or briefly down — so a settings change appears to apply
    but silently isn't persisted. That is why the minimumSeeders tuning below
    was found reverted on 2026-07-29 and again on 2026-08-07.
    """
    body = json.dumps(payload).encode()
    return request("PUT", f"{arr['url']}/api/v3{path}?forceSave=true",
                   {"X-Api-Key": arr["key"],
                    "Content-Type": "application/json"}, body)


def reconcile_prowlarr():
    """Enforce the seed/priority policy at Prowlarr, which owns the indexers.

    2026-08-08, the actual reason this policy kept coming back reverted. Every
    indexer in Radarr/Sonarr is Prowlarr-managed ("1337x (Prowlarr)"), and both
    apps are registered with syncLevel=fullSync, so on each sync Prowlarr
    rewrites their indexer definitions from its own state. Prowlarr's only App
    Profile still carried the default minimumSeeders=5, so it stamped 5 back
    over reconcile_indexers()'s 15 — which is why the 03:00 run reported
    "[FIX] corrected 8 indexer(s)" every single night and the value was still 5
    the next morning. Fixing the *arrs alone can never hold; the App Profile is
    the source of truth, so set it there and let fullSync propagate 15.

    reconcile_indexers() still runs afterwards: Prowlarr's own sync does not use
    forceSave, so an indexer whose tracker is rate-limiting at sync time gets
    skipped and needs the direct write.
    """
    log("Prowlarr indexer policy (source of truth for both *arrs):")
    try:
        profiles = json.load(request("GET", f"{PROWLARR['url']}/api/v1/appprofile",
                                     {"X-Api-Key": PROWLARR["key"]}))
    except Exception as e:
        log(f"  [FAIL] can't read Prowlarr app profiles ({e})")
        alert(f"Prowlarr app profiles unreadable ({e}) — indexer seed policy "
              f"cannot be enforced at source and will revert on next sync")
        return
    changed = False
    for prof in profiles:
        if prof.get("minimumSeeders") == INDEXER_MIN_SEEDERS:
            continue
        was = prof.get("minimumSeeders")
        prof["minimumSeeders"] = INDEXER_MIN_SEEDERS
        try:
            request("PUT",
                    f"{PROWLARR['url']}/api/v1/appprofile/{prof['id']}",
                    {"X-Api-Key": PROWLARR["key"],
                     "Content-Type": "application/json"},
                    json.dumps(prof).encode())
            log(f"  [FIX ] app profile '{prof.get('name')}': "
                f"minimumSeeders {was} -> {INDEXER_MIN_SEEDERS}")
            changed = True
        except urllib.error.HTTPError as e:
            log(f"  [FAIL] app profile '{prof.get('name')}' write failed "
                f"({e.code})")
            alert(f"Prowlarr app profile '{prof.get('name')}' could not be set "
                  f"to minimumSeeders={INDEXER_MIN_SEEDERS} (HTTP {e.code})")

    try:
        indexers = json.load(request("GET", f"{PROWLARR['url']}/api/v1/indexer",
                                     {"X-Api-Key": PROWLARR["key"]}))
    except Exception as e:
        log(f"  [FAIL] can't read Prowlarr indexers ({e})")
        indexers = []
    for ix in indexers:
        fixes = []

        target = DEPRIORITIZED_INDEXERS.get(ix.get("name", "").strip())
        if target is not None and ix.get("priority") != target:
            ix["priority"] = target
            fixes.append(f"priority -> {target}")

        # Third and lowest layer, found 2026-08-09. Each Prowlarr indexer can
        # carry its OWN seeder override in torrentBaseSettings.appMinimumSeeders,
        # and that value beats the App Profile when Prowlarr builds the *arr
        # indexer during fullSync. LimeTorrents, The Pirate Bay and YTS each had
        # a stale 5 here, which is why exactly those three kept reading
        # minSeeders=5 in both *arrs the morning after a run that had reported
        # "[FIX] corrected 3 indexer(s)" — the App Profile fix from 2026-08-08
        # was correct but sat one layer too high to stop them. Leaving the field
        # null is fine (the profile applies), so only a non-null wrong value is
        # rewritten.
        for field in ix.get("fields", []):
            if (field.get("name") == "torrentBaseSettings.appMinimumSeeders"
                    and field.get("value") is not None
                    and field.get("value") != INDEXER_MIN_SEEDERS):
                was = field["value"]
                field["value"] = INDEXER_MIN_SEEDERS
                fixes.append(f"appMinimumSeeders {was} -> {INDEXER_MIN_SEEDERS}")

        if not fixes:
            continue
        try:
            request("PUT",
                    f"{PROWLARR['url']}/api/v1/indexer/{ix['id']}"
                    f"?forceSave=true",
                    {"X-Api-Key": PROWLARR["key"],
                     "Content-Type": "application/json"},
                    json.dumps(ix).encode())
            log(f"  [FIX ] {ix['name']}: " + "; ".join(fixes))
            changed = True
        except urllib.error.HTTPError as e:
            log(f"  [FAIL] {ix['name']} write failed ({e.code}): "
                + "; ".join(fixes))
            alert(f"Prowlarr indexer '{ix['name']}' could not be corrected "
                  f"(HTTP {e.code}): {'; '.join(fixes)}")

    if not changed:
        log("  [OK]   Prowlarr policy already correct")
        return
    # Push the corrected state out now rather than waiting for Prowlarr's own
    # sync interval, so the *arrs are consistent before tonight's grabs.
    try:
        request("POST", f"{PROWLARR['url']}/api/v1/command",
                {"X-Api-Key": PROWLARR["key"],
                 "Content-Type": "application/json"},
                json.dumps({"name": "ApplicationIndexerSync"}).encode())
        log("  [FIX ] triggered ApplicationIndexerSync to both *arrs")
    except urllib.error.HTTPError as e:
        log(f"  [FAIL] could not trigger app sync ({e.code})")


def _flaresolverr_tag_id():
    """id of the 'flaresolverr' tag, or None if it doesn't exist."""
    try:
        tags = json.load(request("GET", f"{PROWLARR['url']}/api/v1/tag",
                                 {"X-Api-Key": PROWLARR["key"]}))
    except Exception as e:
        log(f"  [FAIL] can't read Prowlarr tags ({e})")
        return None
    for t in tags:
        if t.get("label", "").lower() == FLARESOLVERR_TAG:
            return t["id"]
    return None


def _cloudflare_indexers_from_log():
    """Indexer names Prowlarr has logged a Cloudflare block for.

    The static CLOUDFLARE_INDEXERS set below can only ever list trackers we
    already know about; trackers turn Cloudflare on whenever they feel like it,
    so the log is the authoritative source for *new* cases. Prowlarr writes
    "Cloudflare protection detected for [Name], Flaresolverr may be required."
    at Error level each time it hits an unsolved challenge.
    """
    out = docker("exec", "prowlarr", "sh", "-c",
                 "grep -h 'Cloudflare protection detected' "
                 "/config/logs/prowlarr.txt /config/logs/prowlarr.0.txt "
                 "2>/dev/null | tail -300")
    if out.startswith("__ERR__"):
        log(f"  [WARN] could not read Prowlarr logs for Cloudflare hits "
            f"({out[7:]}) — falling back to the static list only")
        return set()
    return set(re.findall(r"Cloudflare protection detected for \[([^\]]+)\]",
                          out))


def _tag_for_flaresolverr(ix, tag_id):
    """Add the flaresolverr tag to one indexer. Returns True on success."""
    ix = dict(ix)
    ix["tags"] = sorted(set(ix.get("tags") or []) | {tag_id})
    try:
        # forceSave: the same rate-limit case reconcile_prowlarr() documents —
        # a tracker throttling us at write time otherwise 400s the whole PUT.
        request("PUT",
                f"{PROWLARR['url']}/api/v1/indexer/{ix['id']}?forceSave=true",
                {"X-Api-Key": PROWLARR["key"],
                 "Content-Type": "application/json"},
                json.dumps(ix).encode())
        return True
    except urllib.error.HTTPError as e:
        log(f"  [FAIL] {ix.get('name')}: could not add flaresolverr tag "
            f"(HTTP {e.code})")
        alert(f"Prowlarr indexer '{ix.get('name')}' needs the flaresolverr "
              f"tag to get past Cloudflare but the write failed (HTTP {e.code})")
        return False


def _retest_indexer_after_pause(ix, waits=(45, 90)):
    """Retest one indexer after each pause in `waits`. True once it passes."""
    hdr = {"X-Api-Key": PROWLARR["key"], "Content-Type": "application/json"}
    for wait in waits:
        time.sleep(wait)
        try:
            r = request("POST", f"{PROWLARR['url']}/api/v1/indexer/test",
                        hdr, json.dumps(ix).encode(), timeout=180)
            if r.status in (200, 202):
                return True
        except Exception:
            continue
    return False


def verify_indexers():
    """Test every Prowlarr indexer, and repair the ones Cloudflare is blocking.

    2026-08-21. "Torrent Downloads" had been dead for three days — Prowlarr's
    health page said "Indexers unavailable due to failures for more than 6
    hours" and every search silently returned nothing from it. Root cause was
    not the tracker being down: it had switched on Cloudflare, and the indexer
    carried no `flaresolverr` tag, so Prowlarr never routed it through Byparr
    and every query died on the challenge page. Nothing in this script noticed,
    because a blocked indexer is not a dead torrent — the pipeline just quietly
    gets fewer releases to choose from, which looks like "nothing was
    available" rather than a fault.

    Two detectors, because either alone has a blind spot:
      - the log scan catches an indexer that fails only intermittently (the
        real one failed at ~14:10 daily but tested fine at 03:00), and
      - testall catches an indexer that is broken right now for any other
        reason (dead domain, expired cookie, tracker gone).
    A test that passes also clears Prowlarr's failure backoff, so an indexer
    that recovered on its own stops being reported as unavailable.
    """
    log("Indexer availability (Cloudflare routing + live test):")
    try:
        indexers = json.load(request("GET", f"{PROWLARR['url']}/api/v1/indexer",
                                     {"X-Api-Key": PROWLARR["key"]}))
    except Exception as e:
        log(f"  [FAIL] can't read Prowlarr indexers ({e})")
        alert(f"Prowlarr indexers unreadable ({e}) — indexer availability "
              f"could not be checked")
        return

    tag_id = _flaresolverr_tag_id()
    if tag_id is None:
        log("  [WARN] no 'flaresolverr' tag in Prowlarr — cannot route "
            "Cloudflare-protected indexers through Byparr")
        alert("Prowlarr has no 'flaresolverr' tag, so Cloudflare-protected "
              "indexers cannot be repaired automatically")

    needs_cf = CLOUDFLARE_INDEXERS | _cloudflare_indexers_from_log()
    tagged = []
    if tag_id is not None:
        for ix in indexers:
            name = (ix.get("name") or "").strip()
            if name in needs_cf and tag_id not in (ix.get("tags") or []):
                if _tag_for_flaresolverr(ix, tag_id):
                    tagged.append(name)
    if tagged:
        log(f"  [FIX ] routed {len(tagged)} Cloudflare-blocked indexer(s) "
            f"through Byparr: {', '.join(sorted(tagged))}")
        alert(f"indexer(s) were being blocked by Cloudflare with no "
              f"flaresolverr tag, now routed through Byparr: "
              f"{', '.join(sorted(tagged))}")

    # Live test of everything. Slow (each Cloudflare solve costs ~10-20s), but
    # this runs once a night and it is the only check that proves a tracker
    # will actually answer a query tonight.
    #
    # 2026-09-04: this races daily-routine.sh's nightly VPN rotation, which
    # restarts Prowlarr as one of gluetun's netns siblings shortly before this
    # runs -- Prowlarr's API answers but its indexer subsystem isn't done
    # re-initializing yet, and testall 400s. One retry after a short wait
    # clears it.
    results = None
    last_err = None
    for attempt in (1, 2):
        try:
            results = json.load(request(
                "POST", f"{PROWLARR['url']}/api/v1/indexer/testall",
                {"X-Api-Key": PROWLARR["key"], "Content-Type": "application/json"},
                b"", timeout=600))
            break
        except Exception as e:
            last_err = e
            if attempt == 1:
                log(f"  [WARN] indexer testall failed ({e}), retrying in 20s "
                    f"(Prowlarr may still be settling after a restart)")
                time.sleep(20)
    if results is None:
        log(f"  [FAIL] indexer testall failed twice ({last_err})")
        alert(f"Prowlarr indexer test sweep failed twice ({last_err})")
        return

    by_id = {ix["id"]: (ix.get("name") or "").strip() for ix in indexers}
    broken = []
    for r in results:
        if r.get("isValid"):
            continue
        name = by_id.get(r.get("id"), f"id={r.get('id')}")
        why = "; ".join(f.get("errorMessage", "")
                        for f in r.get("validationFailures", [])) or "unknown"
        # Second chance: a failure on an indexer with no flaresolverr tag is
        # most likely a challenge page, whatever the message says. Tag it and
        # retest that one before reporting it as broken.
        ix = next((i for i in indexers if i["id"] == r.get("id")), None)
        if (tag_id is not None and ix is not None
                and tag_id not in (ix.get("tags") or [])):
            if _tag_for_flaresolverr(ix, tag_id):
                ix["tags"] = sorted(set(ix.get("tags") or []) | {tag_id})
                try:
                    retest = request(
                        "POST", f"{PROWLARR['url']}/api/v1/indexer/test",
                        {"X-Api-Key": PROWLARR["key"],
                         "Content-Type": "application/json"},
                        json.dumps(ix).encode(), timeout=180)
                    if retest.status in (200, 202):
                        log(f"  [FIX ] {name}: failed, then passed once routed "
                            f"through Byparr")
                        alert(f"indexer '{name}' was failing and recovered "
                              f"after being routed through Byparr")
                        continue
                except Exception:
                    pass
        # Fourth chance: a plain retest after a pause. 2026-12-10: Uindex
        # (already flaresolverr-tagged, single mirror) failed testall with
        # "no results" -- Prowlarr's log showed Cloudflare 429/1015 rate
        # limits and connect drops right after the VPN rotation, and it passed
        # a live test minutes later. A transient blip is not worth an alert.
        if ix is not None and _retest_indexer_after_pause(ix):
            log(f"  [OK]   {name}: failed testall ({why[:80]}) but passed a "
                f"retest — transient (rate limit / VPN rotation), no action")
            continue
        broken.append(f"{name} ({why[:120]})")

    if broken:
        log(f"  [WARN] {len(broken)} indexer(s) still failing: "
            f"{'; '.join(broken)}")
        alert(f"{len(broken)} indexer(s) failing and not auto-repairable: "
              f"{'; '.join(broken)} — fewer releases will be found for "
              f"requests until fixed")
    else:
        log(f"  [OK]   all {len(results)} indexer(s) answered a live query")

    if tagged:
        try:
            request("POST", f"{PROWLARR['url']}/api/v1/command",
                    {"X-Api-Key": PROWLARR["key"],
                     "Content-Type": "application/json"},
                    json.dumps({"name": "ApplicationIndexerSync"}).encode())
            log("  [FIX ] triggered ApplicationIndexerSync to both *arrs")
        except urllib.error.HTTPError as e:
            log(f"  [FAIL] could not trigger app sync ({e.code})")


def reconcile_indexers(arr, name):
    """Enforce the minimum-seeders / priority policy on every indexer."""
    try:
        indexers = arr_get(arr, "/indexer")
    except Exception as e:
        log(f"  [FAIL] {name}: can't read indexers ({e})")
        return
    fixed, failed = [], []
    for ix in indexers:
        want = []
        for field in ix.get("fields", []):
            if (field.get("name") == "minimumSeeders"
                    and field.get("value") != INDEXER_MIN_SEEDERS):
                field["value"] = INDEXER_MIN_SEEDERS
                want.append(f"minSeeders={INDEXER_MIN_SEEDERS}")
        # Indexer names arrive as "1337x (Prowlarr)" once Prowlarr has synced.
        base = ix.get("name", "").replace("(Prowlarr)", "").strip()
        target = DEPRIORITIZED_INDEXERS.get(base)
        if target is not None and ix.get("priority") != target:
            ix["priority"] = target
            want.append(f"priority={target}")
        if not want:
            continue
        try:
            arr_put(arr, f"/indexer/{ix['id']}", ix)
            fixed.append(f"{base} ({', '.join(want)})")
        except Exception as e:
            failed.append(f"{base}: {e}")
    if fixed:
        log(f"  [FIX ] {name}: corrected {len(fixed)} indexer(s): "
            f"{'; '.join(fixed)}")
        alert(f"{name}: indexer settings had drifted, corrected "
              f"{len(fixed)}: {'; '.join(fixed)}")
    if failed:
        log(f"  [FAIL] {name}: could not update {len(failed)} indexer(s): "
            f"{'; '.join(failed)}")
        alert(f"{name}: indexer settings could not be written: "
              f"{'; '.join(failed)}")
    if not fixed and not failed:
        log(f"  [OK]   {name}: all {len(indexers)} indexer(s) match policy")


def reconcile_malware_format(arr, name):
    """Ensure the malware/executable Custom Format exists, matches the
    canonical pattern, and is scored -10000 in every quality profile.

    Returns the format's id (for verify_malware_format), or None if it
    couldn't be created/read.
    """
    try:
        cfs = arr_get(arr, "/customformat")
    except Exception as e:
        log(f"  [FAIL] {name}: can't read custom formats ({e})")
        return None

    spec = {
        "name": "Executable extension in release title",
        "implementation": "ReleaseTitleSpecification",
        "negate": False,
        "required": True,
        "fields": [{"name": "value", "value": MALWARE_FORMAT_PATTERN}],
    }
    body = {"name": MALWARE_FORMAT_NAME, "includeCustomFormatWhenRenaming": False,
            "specifications": [spec]}

    cf = next((c for c in cfs if c["name"] == MALWARE_FORMAT_NAME), None)
    if cf is None:
        try:
            cf = json.load(request(
                "POST", f"{arr['url']}/api/v3/customformat",
                {"X-Api-Key": arr["key"], "Content-Type": "application/json"},
                json.dumps(body).encode()))
            log(f"  [FIX ] {name}: recreated missing "
                f"'{MALWARE_FORMAT_NAME}' custom format")
            alert(f"{name}: the malware-blocking custom format was missing "
                  f"(deleted or never synced) and has been recreated")
        except Exception as e:
            log(f"  [FAIL] {name}: could not create malware custom format ({e})")
            return None
    else:
        cur_pattern = next(
            (f.get("value") for s in cf.get("specifications", [])
             for f in s.get("fields", []) if f.get("name") == "value"), None)
        if cur_pattern != MALWARE_FORMAT_PATTERN:
            body["id"] = cf["id"]
            try:
                request("PUT", f"{arr['url']}/api/v3/customformat/{cf['id']}",
                        {"X-Api-Key": arr["key"], "Content-Type": "application/json"},
                        json.dumps(body).encode())
                log(f"  [FIX ] {name}: corrected drifted malware-format pattern")
                alert(f"{name}: the malware-blocking custom format's pattern "
                      f"had drifted and was corrected")
            except Exception as e:
                log(f"  [FAIL] {name}: could not update malware custom "
                    f"format ({e})")

    cf_id = cf["id"]
    try:
        profiles = arr_get(arr, "/qualityprofile")
    except Exception as e:
        log(f"  [FAIL] {name}: can't read quality profiles ({e})")
        return cf_id

    fixed = []
    for qp in profiles:
        items = qp.get("formatItems", [])
        item = next((i for i in items if i["format"] == cf_id), None)
        if item is not None and item.get("score") == MALWARE_FORMAT_SCORE:
            continue
        if item is None:
            items.append({"format": cf_id, "name": MALWARE_FORMAT_NAME,
                          "score": MALWARE_FORMAT_SCORE})
            qp["formatItems"] = items
        else:
            item["score"] = MALWARE_FORMAT_SCORE
        try:
            request("PUT", f"{arr['url']}/api/v3/qualityprofile/{qp['id']}",
                    {"X-Api-Key": arr["key"], "Content-Type": "application/json"},
                    json.dumps(qp).encode())
            fixed.append(qp["name"])
        except Exception as e:
            log(f"  [FAIL] {name}: could not fix profile '{qp['name']}' ({e})")

    if fixed:
        log(f"  [FIX ] {name}: malware-format score corrected in "
            f"profile(s): {', '.join(fixed)}")
        alert(f"{name}: malware-blocking custom format score had drifted in "
              f"{len(fixed)} quality profile(s), corrected to "
              f"{MALWARE_FORMAT_SCORE}")
    return cf_id


def _spec_value(sp):
    """The "value" field of a custom-format specification (regex, language id)."""
    for f in sp.get("fields", []):
        if f.get("name") == "value":
            return f.get("value")
    return None


def reconcile_english_only(arr, name):
    """Ensure the English-only custom formats exist and are scored
    ENGLISH_ONLY_SCORE in every quality profile, so no release with a
    non-English audio track is ever grabbed."""
    hdr = {"X-Api-Key": arr["key"], "Content-Type": "application/json"}
    try:
        all_cfs = arr_get(arr, "/customformat")
        cfs = {c["name"]: c["id"] for c in all_cfs}
        full = {c["name"]: c for c in all_cfs}
    except Exception as e:
        log(f"  [FAIL] {name}: can't read custom formats ({e})")
        return
    for fmt, specs in ENGLISH_ONLY_FORMATS.items():
        if fmt in cfs:
            # Existing format: add any pattern added here since it was
            # created (e.g. the paired cam tags "IT.EN"), or older installs
            # never get them. Patterns a user added are left alone.
            cur = full[fmt]
            have = {(sp.get("implementation"), _spec_value(sp))
                    for sp in cur.get("specifications", [])}
            add = [sp for sp in specs
                   if (sp["implementation"], _spec_value(sp)) not in have]
            if add:
                cur["specifications"] = cur.get("specifications", []) + add
                try:
                    request("PUT", f"{arr['url']}/api/v3/customformat/{cur['id']}",
                            hdr, json.dumps(cur).encode())
                    log(f"  [FIX ] {name}: added {len(add)} new pattern(s) to '{fmt}'")
                except Exception as e:
                    log(f"  [WARN] {name}: could not update '{fmt}' ({e})")
            continue
        try:
            cf = json.load(request(
                "POST", f"{arr['url']}/api/v3/customformat", hdr,
                json.dumps({"name": fmt, "includeCustomFormatWhenRenaming": False,
                            "specifications": specs}).encode()))
            cfs[fmt] = cf["id"]
            log(f"  [FIX ] {name}: recreated missing '{fmt}' custom format")
            alert(f"{name}: English-only custom format '{fmt}' was missing "
                  f"and has been recreated")
        except Exception as e:
            log(f"  [FAIL] {name}: could not create '{fmt}' ({e})")
    ids = {cfs[f] for f in ENGLISH_ONLY_FORMATS if f in cfs}
    try:
        profiles = arr_get(arr, "/qualityprofile")
    except Exception as e:
        log(f"  [FAIL] {name}: can't read quality profiles ({e})")
        return
    fixed = []
    for qp in profiles:
        changed = False
        # Radarr only: profile language "Original" rejects every English or
        # dubbed release of a foreign-language film. "Any" (-1) lets the
        # English-only CFs decide instead.
        if "language" in qp and qp["language"].get("id") != -1:
            qp["language"] = {"id": -1, "name": "Any"}
            changed = True
        for item in qp.get("formatItems", []):
            if item["format"] in ids and item.get("score") != ENGLISH_ONLY_SCORE:
                item["score"] = ENGLISH_ONLY_SCORE
                changed = True
        if not changed:
            continue
        try:
            request("PUT", f"{arr['url']}/api/v3/qualityprofile/{qp['id']}",
                    hdr, json.dumps(qp).encode())
            fixed.append(qp["name"])
        except Exception as e:
            log(f"  [FAIL] {name}: could not fix profile '{qp['name']}' ({e})")
    if fixed:
        log(f"  [FIX ] {name}: English-only scores re-pinned in: "
            f"{', '.join(fixed)}")
        alert(f"{name}: English-only audio scores had drifted in "
              f"{len(fixed)} profile(s), corrected to {ENGLISH_ONLY_SCORE}")
    else:
        log(f"  [OK]   {name}: English-only audio enforced in all "
            f"{len(profiles)} profiles")


def verify_malware_format(arr, name, cf_id):
    """Prove end-to-end that a disguised-executable release is actually
    rejected by the real grab-decision pipeline, not just present in config.

    release/push runs a release through the exact same DownloadDecisionMaker
    used for automatic RSS/search grabs; a rejected release is never queued
    or written to history, so this is safe to run every night.
    """
    if cf_id is None:
        return
    try:
        if arr is RADARR:
            library = arr_get(arr, "/movie")
            if not library:
                log(f"  [SKIP] {name}: no movies in library for live-fire test")
                return
            # Radarr's parser refuses to recognise a release as a movie at
            # all (400 "Unable to parse") without a year in the title.
            base_title = (f"{library[0]['title'].replace(':', '').strip()} "
                          f"{library[0].get('year', '')}").strip()
        else:
            library = arr_get(arr, "/series")
            if not library:
                log(f"  [SKIP] {name}: no series in library for live-fire test")
                return
            base_title = f"{library[0]['title'].replace(':', '').strip()} S01E01"

        stamp = str(int(time.time()))
        bad_title = f"{base_title} 720p WEB h264-SELFHEAL{stamp}.exe"
        push_body = {
            "title": bad_title,
            "downloadUrl": f"magnet:?xt=urn:btih:{'0' * 39}1&dn=selfheal-{stamp}",
            "magnetUrl": f"magnet:?xt=urn:btih:{'0' * 39}1&dn=selfheal-{stamp}",
            "protocol": "torrent",
            "publishDate": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "size": 900000000,
            "indexerId": 0,
            "indexer": "selfheal-test",
            "guid": f"selfheal-malware-test-{stamp}",
            "seeders": 10,
            "leechers": 1,
        }
        resp = request("POST", f"{arr['url']}/api/v3/release/push",
                       {"X-Api-Key": arr["key"], "Content-Type": "application/json"},
                       json.dumps(push_body).encode(), timeout=30)
        results = json.load(resp)
        rel = results[0] if results else {}
        matched = MALWARE_FORMAT_NAME in [c.get("name") for c in
                                           rel.get("customFormats", [])]
        rejected_for_it = any(MALWARE_FORMAT_NAME in r
                              for r in rel.get("rejections", []))
        if matched and rejected_for_it and rel.get("rejected"):
            log(f"  [OK]   {name}: live-fire test confirmed a disguised "
                f".exe release is rejected before grab")
        else:
            log(f"  [FAIL] {name}: live-fire test did NOT reject a "
                f"disguised .exe release -- protection is not working")
            alert(f"{name}: the malware/executable release blocker failed "
                  f"its live self-test -- disguised executables may be "
                  f"grabbable again, check the '{MALWARE_FORMAT_NAME}' "
                  f"custom format")
    except Exception as e:
        log(f"  [FAIL] {name}: malware-format live-fire test errored ({e})")
        alert(f"{name}: could not run the malware-blocker self-test ({e})")


def _wanted_state():
    try:
        with open(WANTED_STATE) as fh:
            return json.load(fh)
    except Exception:
        return {}


def _save_wanted_state(st):
    # Prune anything past its cooldown so the file can't grow without bound.
    def ttl(k):
        if k.startswith("radarr-imax:"):
            return IMAX_RETRY_DAYS * 86400
        if "-dual:" in k:
            return DUAL_FALLBACK_RETRY_DAYS * 86400
        return WANTED_RETRY_DAYS * 86400
    st = {k: v for k, v in st.items() if v > time.time() - ttl(k)}
    try:
        os.makedirs(os.path.dirname(WANTED_STATE), exist_ok=True)
        with open(WANTED_STATE, "w") as fh:
            json.dump(st, fh)
    except Exception as e:
        log(f"  [WARN] could not write {WANTED_STATE} ({e}) — the same items "
            f"will be re-searched tomorrow")


def grab_wanted():
    """Search a bounded batch of monitored-but-missing movies/episodes.

    2026-08-21. Overseerr reported 375 requests, every one of them "approved /
    processing" and none available, while Radarr held 130 missing movies and
    Sonarr 137 missing episodes with an empty download queue. Nothing was
    broken: neither *arr has ANY recurring "search for missing" task — the task
    list is RssSync plus housekeeping, and RssSync only ever sees what an
    indexer is publishing on its feed *right now*. So a title requested after
    its release was already posted gets searched exactly once (on add) and, if
    that moment happened to find nothing, never again. That is the whole reason
    requests sit in "processing" forever.

    Deliberately bounded rather than "search everything":
      - only items whose release/air date has actually passed, because a 2026
        `announced` film has nothing to find and burns indexer queries anyway
        (over half of Radarr's missing list is unreleased);
      - WANTED_SEARCH_BATCH items per *arr per night, since each search fans out
        across 9 indexers and hammering them is how this box got an indexer
        IP-banned before;
      - newest-first, so a fresh request is picked up the same night;
      - a per-item cooldown, so an unobtainable title cannot occupy a slot in
        the batch every night and starve the rest of the backlog.
    """
    log(f"Wanted-backlog search (newest first, "
        f"{WANTED_SEARCH_BATCH}/service/night, "
        f"{WANTED_RETRY_DAYS}-day per-item cooldown):")
    st = _wanted_state()
    now = time.time()
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    def pick(key_prefix, records, ready):
        out = []
        for rec in records:
            if len(out) >= WANTED_SEARCH_BATCH:
                break
            if not ready(rec):
                continue
            key = f"{key_prefix}:{rec['id']}"
            if now - st.get(key, 0) < WANTED_RETRY_DAYS * 86400:
                continue
            st[key] = now
            out.append(rec)
        return out

    # ── Radarr ───────────────────────────────────────────────────────────────
    try:
        w = arr_get(RADARR, "/wanted/missing?pageSize=200&sortKey=added"
                            "&sortDirection=descending&monitored=true")
        recs = w.get("records", [])
        # Radarr status: tba / announced / inCinemas / released / deleted.
        # Only "released" means a digital release exists to look for.
        # 2026-11-08: movies on the early-copy profile (minimumAvailability
        # inCinemas) have something to find from cinema release onwards.
        want = pick("radarr", recs,
                    lambda r: not r.get("hasFile") and (
                        r.get("status") == "released" or
                        (r.get("status") == "inCinemas" and
                         r.get("minimumAvailability") == "inCinemas")))
        skipped = len(recs) - sum(1 for r in recs
                                  if r.get("status") == "released")
        if want:
            request("POST", f"{RADARR['url']}/api/v3/command",
                    {"X-Api-Key": RADARR["key"],
                     "Content-Type": "application/json"},
                    json.dumps({"name": "MoviesSearch",
                                "movieIds": [r["id"] for r in want]}).encode())
            log(f"  [FIX ] Radarr: searching {len(want)} missing movie(s) "
                f"({w.get('totalRecords')} missing total, {skipped} of this "
                f"page not released yet): "
                + ", ".join(r["title"][:28] for r in want[:5])
                + (" ..." if len(want) > 5 else ""))
        else:
            log(f"  [OK]   Radarr: nothing to search "
                f"({w.get('totalRecords')} missing, none both released and "
                f"off cooldown)")
    except Exception as e:
        log(f"  [FAIL] Radarr wanted search failed ({e})")
        alert(f"Radarr backlog search failed ({e}) — requested movies will "
              f"stay stuck in 'processing'")

    # ── Radarr: IMAX upgrade trickle ─────────────────────────────────────────
    try:
        # Radarr's /wanted/cutoff only judges the QUALITY cutoff, not the
        # custom-format one, so build the list ourselves: owned, monitored,
        # on an upgrade profile, and the current file isn't already IMAX.
        upgrade_profiles = {p["id"] for p in arr_get(RADARR, "/qualityprofile")
                            if p.get("upgradeAllowed")
                            and (p.get("cutoffFormatScore") or 0) >= 100}
        imax_re = re.compile(r"\bIMAX\b", re.I)
        cands = []
        for m in arr_get(RADARR, "/movie"):
            mf = m.get("movieFile") or {}
            if not (m.get("hasFile") and m.get("monitored")
                    and m.get("qualityProfileId") in upgrade_profiles):
                continue
            if imax_re.search(f"{mf.get('relativePath','')} {mf.get('sceneName') or ''}"):
                continue
            cands.append(m)
        w = {"totalRecords": len(cands)}
        out = []
        for rec in cands:
            if len(out) >= IMAX_UPGRADE_BATCH:
                break
            key = f"radarr-imax:{rec['id']}"
            if now - st.get(key, 0) < IMAX_RETRY_DAYS * 86400:
                continue
            st[key] = now
            out.append(rec)
        if out:
            request("POST", f"{RADARR['url']}/api/v3/command",
                    {"X-Api-Key": RADARR["key"],
                     "Content-Type": "application/json"},
                    json.dumps({"name": "MoviesSearch",
                                "movieIds": [r["id"] for r in out]}).encode())
            log(f"  [OK]   Radarr: IMAX-upgrade search for {len(out)} owned "
                f"movie(s) ({w.get('totalRecords')} without IMAX): "
                + ", ".join(r["title"][:24] for r in out[:5])
                + (" ..." if len(out) > 5 else ""))
        else:
            log("  [OK]   Radarr: IMAX-upgrade batch idle (all on cooldown)")
    except Exception as e:
        log(f"  [WARN] Radarr IMAX-upgrade search failed ({e})")

    # ── Sonarr ───────────────────────────────────────────────────────────────
    try:
        w = arr_get(SONARR, "/wanted/missing?pageSize=200&sortKey=airDateUtc"
                            "&sortDirection=descending&monitored=true"
                            "&includeSeries=true")
        recs = w.get("records", [])
        # ISO-8601 UTC strings compare correctly as plain strings.
        want = pick("sonarr", recs,
                    lambda r: (r.get("airDateUtc") or "9999") <= now_iso)
        if want:
            request("POST", f"{SONARR['url']}/api/v3/command",
                    {"X-Api-Key": SONARR["key"],
                     "Content-Type": "application/json"},
                    json.dumps({"name": "EpisodeSearch",
                                "episodeIds": [r["id"] for r in want]}).encode())
            def _ep(r):
                s = r.get("series", {}).get("title", "?")[:20]
                return f"{s} S{r.get('seasonNumber'):02d}E{r.get('episodeNumber'):02d}"
            log(f"  [FIX ] Sonarr: searching {len(want)} missing episode(s) "
                f"({w.get('totalRecords')} missing total): "
                + ", ".join(_ep(r) for r in want[:5])
                + (" ..." if len(want) > 5 else ""))
        else:
            log(f"  [OK]   Sonarr: nothing to search "
                f"({w.get('totalRecords')} missing, none both aired and off "
                f"cooldown)")
    except Exception as e:
        log(f"  [FAIL] Sonarr wanted search failed ({e})")
        alert(f"Sonarr backlog search failed ({e}) — requested episodes will "
              f"stay stuck in 'processing'")

    _save_wanted_state(st)


_FOREIGN_CF_NAMES = set(ENGLISH_ONLY_FORMATS)
# A release that includes an English track. DUAL from a streaming source is
# original + English; "ENG"/"English" as an audio tag. MULTI alone is NOT
# trusted (French groups' MULTI is usually French + original, no English).
# DUAL releases are not accepted: "DUAL" often means two NON-English tracks
# (e.g. Turkish + Chinese), and "Hindi English" style dual-audio carries a
# foreign track too. Only an explicit English dub (ENGLISH_DUB_RE) with NO
# foreign-language marker in the title qualifies.
class _EnglishDubOnly:
    _dub = re.compile(ENGLISH_DUB_RE, re.I)
    _foreign = [re.compile(p, re.I) for p in _FOREIGN_MARKERS]

    def search(self, title):
        return bool(self._dub.search(title)) and not any(
            f.search(title) for f in self._foreign)


_HAS_ENGLISH_RE = _EnglishDubOnly()
_CF_REJECT_RE = re.compile(r"Custom Formats? (.+?) ha(?:s|ve) score", re.I)


_QUAL_UNWANTED_RE = re.compile(r"^(\S+) is not wanted in profile")
_SEED_REJECT_RE = re.compile(r"^Not enough seeders: (\d+)")


def _fallback_ok(rel):
    """None if this release is unusable even as a fallback, else a tuple of
    (quality_in_profile, ...) for ranking. Tolerated rejections ONLY:
      - the English-only custom formats (never the malware format etc.);
      - low seeders, as long as there is at least 1 (dubs are rarer);
      - quality outside the profile when it is 720p/1080p (same idea as the
        Sonarr 720p->1080p fallback profile) — never SD, 4K or Unknown.
    Anything else (size, blocklist, sample, already-have...) disqualifies."""
    rej = rel.get("rejections") or []
    if not rej:
        return None
    foreign = False
    qual_ok = True
    for r in rej:
        m = _CF_REJECT_RE.search(r)
        if m:
            names = {n.strip() for n in m.group(1).split(",")}
            if not names <= _FOREIGN_CF_NAMES:
                return None
            foreign = True
            continue
        m = _SEED_REJECT_RE.match(r)
        if m:
            if int(m.group(1)) < 1:
                return None
            continue
        m = _QUAL_UNWANTED_RE.match(r)
        if m and re.search(r"-(720|1080)p$", m.group(1)):
            qual_ok = False
            continue
        return None
    # An English dub is no longer rejected by the language CFs (they carry
    # the ENGLISH_DUB_RE exception), so low seeders / 720p are now the only
    # reasons it was turned down; any tolerated rejection qualifies.
    return (qual_ok,)


def _iso_age_h(iso):
    try:
        t = time.mktime(time.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
        return (time.time() - t) / 3600
    except Exception:
        return 0


def _release_search(arr, query):
    return json.load(request("GET", f"{arr['url']}/api/v3/release?{query}",
                             {"X-Api-Key": arr["key"]}, timeout=300))


def _grabbed_recently(arr, title, since):
    """True if the arr's history shows `title` grabbed at/after `since`."""
    try:
        hist = json.load(request(
            "GET", f"{arr['url']}/api/v3/history?page=1&pageSize=50"
                   f"&sortKey=date&sortDirection=descending&eventType=1",
            {"X-Api-Key": arr["key"]}, timeout=60))
    except Exception:
        return False
    for rec in hist.get("records", []):
        if rec.get("sourceTitle") != title:
            continue
        try:
            when = datetime.fromisoformat(rec["date"].replace("Z", "+00:00"))
        except (KeyError, ValueError):
            continue
        if when.timestamp() >= since - 60:
            return True
    return False


def _push_release(arr, rel):
    """Ask the arr to grab one release. Raises if it was not grabbed.

    2026-12-10: Radarr took >120 s to answer (it fetches the .torrent through
    Prowlarr + FlareSolverr) and we logged "could not grab ... (timed out)"
    although Radarr had sent it to qBittorrent. Wait longer, and on a timeout
    check the grab history before calling it a failure."""
    started = time.time()
    try:
        request("POST", f"{arr['url']}/api/v3/release",
                {"X-Api-Key": arr["key"], "Content-Type": "application/json"},
                json.dumps({"guid": rel["guid"],
                            "indexerId": rel["indexerId"]}).encode(),
                timeout=300)
        return
    except (TimeoutError, socket.timeout, urllib.error.URLError) as ex:
        if isinstance(ex, urllib.error.HTTPError):
            raise
        last = ex
    for _ in range(8):                      # up to ~4 more minutes
        if _grabbed_recently(arr, rel.get("title", ""), started):
            return
        time.sleep(30)
    raise last


def _rank(rel):
    seeds = rel.get("seeders") or 0
    return (_fallback_ok(rel) or (False,))[0], rel.get("qualityWeight") or 0, seeds


def _arr_get_slow(arr, path):
    # The fallback runs right after grab_wanted() has queued a burst of
    # searches, and a busy Sonarr took >60 s to answer /wanted/missing
    # (2026-11-10 "Sonarr dual-audio fallback failed (timed out)").
    return json.load(request("GET", f"{arr['url']}/api/v3{path}",
                             {"X-Api-Key": arr["key"]}, timeout=240))


def dual_audio_fallback():
    """Grab DUAL/English-dub releases for foreign-original titles that are
    otherwise un-downloadable under the English-only rule. See the constants."""
    log(f"Dual-audio fallback (foreign-original titles missing "
        f">{DUAL_FALLBACK_AFTER_H}h):")
    st = _wanted_state()
    now = time.time()

    # ── Sonarr ───────────────────────────────────────────────────────────────
    try:
        queued = {r.get("episodeId") for r in
                  _arr_get_slow(SONARR, "/queue?pageSize=1000").get("records", [])}
        w = _arr_get_slow(SONARR, "/wanted/missing?pageSize=500&monitored=true"
                            "&includeSeries=true")
        groups = {}
        for e in w.get("records", []):
            ser = e.get("series") or {}
            lang = (ser.get("originalLanguage") or {}).get("name", "English")
            if lang == "English" or e["id"] in queued or not e.get("airDateUtc"):
                continue
            if min(_iso_age_h(e["airDateUtc"]),
                   _iso_age_h(ser.get("added", "1970-01-01T00:00:00"))) < DUAL_FALLBACK_AFTER_H:
                continue
            groups.setdefault((e["seriesId"], e["seasonNumber"]),
                              (ser.get("title", "?"), {}))[1][e["episodeNumber"]] = e
        done = 0
        for (sid, season), (title, missing) in groups.items():
            if done >= DUAL_FALLBACK_BATCH:
                break
            key = f"sonarr-dual:{sid}:{season}"
            if now - st.get(key, 0) < DUAL_FALLBACK_RETRY_DAYS * 86400:
                continue
            st[key] = now
            done += 1
            try:
                rels = [r for r in _release_search(
                            SONARR, f"seriesId={sid}&seasonNumber={season}")
                        if _HAS_ENGLISH_RE.search(r.get("title", ""))
                        and _fallback_ok(r)]
            except Exception as ex:
                log(f"  [WARN] Sonarr: {title} S{season:02d} — search failed "
                    f"({ex}), retry in {DUAL_FALLBACK_RETRY_DAYS}d")
                continue
            need = set(missing)
            got = []
            for r in sorted(rels, key=lambda r: (
                    len(need & (set(missing) if r.get("fullSeason")
                                else set(r.get("mappedEpisodeNumbers")
                                         or r.get("episodeNumbers") or []))),
                    _rank(r)), reverse=True):
                cover = (set(missing) if r.get("fullSeason") else
                         set(r.get("mappedEpisodeNumbers")
                             or r.get("episodeNumbers") or []))
                if not (cover & need):
                    continue
                try:
                    _push_release(SONARR, r)
                    need -= cover
                    got.append(r["title"])
                except Exception as ex:
                    log(f"  [WARN] Sonarr: could not grab {r['title'][:60]} ({ex})")
                if not need:
                    break
            if got:
                log(f"  [FIX ] Sonarr: {title} S{season:02d} — grabbed "
                    f"{len(got)} English-dub release(s): " + "; ".join(t[:60] for t in got[:3])
                    + (" ..." if len(got) > 3 else ""))
            else:
                log(f"  [OK]   Sonarr: {title} S{season:02d} — no English-dub "
                    f"release yet ({len(missing)} ep missing), retry in "
                    f"{DUAL_FALLBACK_RETRY_DAYS}d")
        if not groups:
            log("  [OK]   Sonarr: no foreign-original episodes stuck")
    except Exception as e:
        log(f"  [WARN] Sonarr dual-audio fallback failed ({e})")

    # ── Radarr ───────────────────────────────────────────────────────────────
    try:
        queued = {r.get("movieId") for r in
                  _arr_get_slow(RADARR, "/queue?pageSize=1000").get("records", [])}
        w = _arr_get_slow(RADARR, "/wanted/missing?pageSize=500&monitored=true")
        done = 0
        stuck = 0
        for m in w.get("records", []):
            lang = (m.get("originalLanguage") or {}).get("name", "English")
            if lang == "English" or m.get("hasFile") or m["id"] in queued:
                continue
            if not (m.get("status") == "released" or
                    (m.get("status") == "inCinemas" and
                     m.get("minimumAvailability") == "inCinemas")):
                continue
            if _iso_age_h(m.get("added", "1970-01-01T00:00:00")) < DUAL_FALLBACK_AFTER_H:
                continue
            stuck += 1
            if done >= DUAL_FALLBACK_BATCH:
                continue
            key = f"radarr-dual:{m['id']}"
            if now - st.get(key, 0) < DUAL_FALLBACK_RETRY_DAYS * 86400:
                continue
            st[key] = now
            done += 1
            try:
                rels = [r for r in _release_search(RADARR, f"movieId={m['id']}")
                        if _HAS_ENGLISH_RE.search(r.get("title", ""))
                        and _fallback_ok(r)]
            except Exception as ex:
                # One slow interactive search (Radarr drops the connection
                # when an indexer hangs) must not abort the whole pass.
                log(f"  [WARN] Radarr: {m['title'][:40]} — search failed "
                    f"({ex}), retry in {DUAL_FALLBACK_RETRY_DAYS}d")
                continue
            if not rels:
                log(f"  [OK]   Radarr: {m['title'][:40]} — no English-dub "
                    f"release yet, retry in {DUAL_FALLBACK_RETRY_DAYS}d")
                continue
            best = max(rels, key=_rank)
            try:
                _push_release(RADARR, best)
            except Exception as ex:
                log(f"  [WARN] Radarr: could not grab {best['title'][:60]} ({ex})")
                continue
            log(f"  [FIX ] Radarr: {m['title'][:40]} — grabbed English-dub "
                f"release {best['title'][:70]}")
        if not stuck:
            log("  [OK]   Radarr: no foreign-original movies stuck")
    except Exception as e:
        log(f"  [WARN] Radarr dual-audio fallback failed ({e})")

    _save_wanted_state(st)


def _seerr_key(container):
    """Seerr's API key out of its settings.json.

    GOTCHA the file is pretty-printed as `"apiKey": "..."` WITH a space after
    the colon. A sed/grep that assumes `"apiKey":"` silently yields an empty
    string, and every call then fails with "cookie 'connect.sid' required"
    rather than an auth error, which reads like the endpoint is broken.
    """
    out = docker("exec", container, "sh", "-c",
                 "grep -o '\"apiKey\": \"[^\"]*\"' /app/config/settings.json "
                 "| head -1")
    if out.startswith("__ERR__") or '"' not in out:
        return None
    try:
        return out.split(': "', 1)[1].rstrip('"').strip() or None
    except Exception:
        return None


def _seerr_get(inst, path, key, timeout=90):
    return json.load(request("GET", f"{inst['url']}/api/v1{path}",
                             {"X-Api-Key": key}, timeout=timeout))


def check_seerr_libraries():
    """Make sure each Seerr can actually see its media server's libraries.

    2026-08-21. Overseerr had marked NOTHING available since it was migrated:
    375 requests all sitting at "processing", and every media row carrying
    ratingKey=None — it had never matched a single request to a Plex item, even
    for films already in the library. Plex connectivity was fine and all three
    scan jobs were scheduled and running on time. The cause was that
    `GET /settings/plex` reported **`libraries: 0`**: the library list had never
    been synced and enabled, so every scan dutifully scanned nothing.

    That is worth guarding because it is invisible from every direction that
    normally gets checked — the containers are healthy, the jobs run, the API
    answers, and the only symptom is requests quietly never completing, which
    looks exactly like "the download hasn't happened yet".

    Repairing it is safe and idempotent (sync the library list, enable the
    libraries that exist, kick a full scan), so this fixes rather than only
    warning.
    """
    log("Seerr library configuration (media-server availability matching):")
    for inst in SEERR_INSTANCES:
        name = inst["name"]
        key = _seerr_key(inst["container"])
        if not key:
            log(f"  [WARN] {name}: could not read its API key — skipped")
            alert(f"{name}: API key unreadable, its library configuration "
                  f"could not be verified")
            continue

        # Which media server backs this instance: the one with a host set.
        server = None
        for kind in ("plex", "jellyfin"):
            try:
                cfg = _seerr_get(inst, f"/settings/{kind}", key)
            except Exception:
                continue
            if (cfg.get("ip") or cfg.get("hostname") or "").strip():
                server, scfg = kind, cfg
                break
        if server is None:
            log(f"  [WARN] {name}: no media server configured at all")
            alert(f"{name}: has no Plex/Jellyfin server configured, so it can "
                  f"never mark a request available")
            continue

        libs = scfg.get("libraries", []) or []
        enabled = [l for l in libs if l.get("enabled")]
        if enabled:
            log(f"  [OK]   {name}: {len(enabled)}/{len(libs)} {server} "
                f"librar(ies) enabled "
                f"({', '.join(l.get('name', '?') for l in enabled)})")
            continue

        # Zero enabled: the actual failure. Sync the list, then enable
        # everything that came back.
        log(f"  [WARN] {name}: {len(libs)} {server} librar(ies) configured, "
            f"NONE enabled — nothing can ever be marked available")
        try:
            found = _seerr_get(inst, f"/settings/{server}/library?sync=true",
                               key, timeout=180)
            ids = [str(l["id"]) for l in found]
            if not ids:
                log(f"  [FAIL] {name}: {server} returned no libraries to enable")
                alert(f"{name}: {server} reported no libraries at all — check "
                      f"the server connection")
                continue
            # NOTE: enabling is a GET with a comma-separated `enable=` query
            # param, not a POST body.
            after = _seerr_get(
                inst, f"/settings/{server}/library?enable={','.join(ids)}",
                key, timeout=180)
            now_on = [l.get("name", "?") for l in after if l.get("enabled")]
            # Kick a full scan so the backlog is matched immediately rather
            # than waiting for the overnight job.
            job = None
            try:
                jobs = _seerr_get(inst, "/settings/jobs", key)
                job = next((j["id"] for j in jobs
                            if j["id"].endswith("-full-scan")
                            and j["id"].startswith(server)), None)
            except Exception:
                pass
            if job:
                request("POST", f"{inst['url']}/api/v1/settings/jobs/{job}/run",
                        {"X-Api-Key": key, "Content-Type": "application/json"},
                        b"")
            log(f"  [FIX ] {name}: enabled {len(now_on)} {server} librar(ies) "
                f"({', '.join(now_on)})"
                + (f" and started {job}" if job else ""))
            alert(f"{name}: its {server} libraries were all disabled, so no "
                  f"request could ever be marked available — enabled "
                  f"{', '.join(now_on)} and started a full scan")
        except Exception as e:
            log(f"  [FAIL] {name}: could not enable {server} libraries ({e})")
            alert(f"{name}: {server} libraries are all disabled and could not "
                  f"be enabled ({e}) — requests will never show as available")


def blocklist_dead(arr, name, dead_hashes):
    """Blocklist+remove *arr queue records whose download is dead, re-search."""
    if not dead_hashes:
        return
    try:
        q = arr_get(arr, "/queue?pageSize=1000")
    except Exception as e:
        log(f"  [FAIL] {name}: can't read queue ({e})")
        return
    ids = [r["id"] for r in q.get("records", [])
           if (r.get("downloadId", "") or "").lower() in dead_hashes]
    if not ids:
        # Previously a silent `return`. On 2026-08-07 the 03:00 run detected 16
        # dead torrents and then printed nothing at all, so the stall stayed
        # invisible while the queue sat broken — the containers had only just
        # come back from a two-day outage and the *arr queues had not been
        # rebuilt from the download client yet. A dead torrent that no queue
        # record claims is exactly the case worth shouting about: nothing will
        # ever clear it, because clearing is driven off the queue.
        log(f"  [WARN] {name}: {len(dead_hashes)} dead torrent(s) in "
            f"qBittorrent have no matching queue record — cannot blocklist "
            f"(queue has {len(q.get('records', []))} record(s)); "
            f"if this repeats, the torrents are orphaned and need removing "
            f"from qBittorrent directly")
        alert(f"{name}: {len(dead_hashes)} dead torrent(s) could not be "
              f"cleared — no matching queue record")
        return
    body = json.dumps({"ids": ids}).encode()
    url = (f"{arr['url']}/api/v3/queue/bulk"
           "?removeFromClient=true&blocklist=true&skipRedownload=false")
    try:
        request("DELETE", url,
                {"X-Api-Key": arr["key"], "Content-Type": "application/json"},
                body)
        log(f"  [FIX ] {name}: blocklisted+re-searched {len(ids)} dead item(s)")
        alert(f"{name}: blocklisted+re-searched {len(ids)} dead download(s)")
    except urllib.error.HTTPError as e:
        log(f"  [FAIL] {name}: bulk blocklist failed ({e.code})")
        alert(f"{name}: bulk blocklist of {len(ids)} dead item(s) failed "
              f"(HTTP {e.code})")


# 2026-07-21: added after a fake "House of the Dragon" .scr malware dropper
# sat in Sonarr's queue for a full day spamming "import failed" — qBittorrent
# had already correctly excluded the file (0 bytes downloaded, torrent
# auto-stopped), but *arr can't know a torrent is permanently unimportable
# from its own queue view alone. The message below is *arr's own explicit
# "this will never import" signal, so unlike blocklist_dead() this doesn't
# wait on age or on qBittorrent-side torrent-state heuristics at all.
STUCK_IMPORT_PHRASES = (
    "no files found are eligible for import",
    "unable to import automatically",
    # *arr has fully downloaded the release but its own parser can't map it
    # back to the episode it grabbed for — sits importPending forever, since
    # it never resolves without a manual episode mapping.
    "was not found in the grabbed release",
)


def stuck_imports(arr, name):
    """Blocklist+remove *arr queue records that *arr itself has flagged as
    permanently unimportable (not a transient/slow-download warning)."""
    try:
        q = arr_get(arr, "/queue?pageSize=1000")
    except Exception as e:
        log(f"  [FAIL] {name}: can't read queue for stuck-import scan ({e})")
        return
    stuck_ids, stuck_titles = [], []
    for r in q.get("records", []):
        if r.get("trackedDownloadState") != "importPending":
            continue
        messages = " ".join(
            m for sm in r.get("statusMessages", []) for m in sm.get("messages", [])
        ).lower()
        if any(phrase in messages for phrase in STUCK_IMPORT_PHRASES):
            stuck_ids.append(r["id"])
            stuck_titles.append(r.get("title", "?"))
    if not stuck_ids:
        return
    body = json.dumps({"ids": stuck_ids}).encode()
    url = (f"{arr['url']}/api/v3/queue/bulk"
           "?removeFromClient=true&blocklist=true&skipRedownload=false")
    try:
        request("DELETE", url,
                {"X-Api-Key": arr["key"], "Content-Type": "application/json"},
                body)
        log(f"  [FIX ] {name}: cleared {len(stuck_ids)} permanently-unimportable "
            f"queue item(s): {', '.join(stuck_titles)}")
    except urllib.error.HTTPError as e:
        log(f"  [FAIL] {name}: bulk clear of stuck imports failed ({e.code})")


# ── library file audit (DB records vs. actual disk state) ──────────────────
# 2026-07-21: added after Sonarr's own BulkMoveSeries command silently
# deleted a just-downloaded episode file during a root-folder repoint —
# *arr's database kept reporting hasFile=true against a path that no longer
# existed on disk, and nothing else would ever have noticed. This audit reads
# every episode/movie file record's path (container-side) and checks it
# against the host filesystem.
AUDIT_PATH_MAP = [
    ("/data/media", "{{MEDIA_POOL}}"),
    ("/data/disk1", "{{MEDIA_DISK1}}"),
    ("/data/disk2", "{{MEDIA_DISK2}}"),
    ("/data/disk3", "{{MEDIA_DISK3}}"),
]
# Above this many missing files at once, don't auto-fix — far more likely a
# mount/environment problem (e.g. a disk not mounted yet) than real data
# loss, and clearing that many records would trigger a re-download storm.
AUDIT_AUTO_FIX_MAX = 10


def _audit_to_host(path):
    for c, h in AUDIT_PATH_MAP:
        if path.startswith(c):
            return h + path[len(c):]
    return path


def audit_sonarr_files():
    """Return [(episodeFileId, episodeId, title, path)] for episode file
    records whose path doesn't exist on disk."""
    missing = []
    try:
        series_list = arr_get(SONARR, "/series")
    except Exception as e:
        log(f"  [FAIL] Sonarr: can't list series for file audit ({e})")
        return missing
    for s in series_list:
        sid = s["id"]
        try:
            eps = arr_get(SONARR, f"/episode?seriesId={sid}")
            files = arr_get(SONARR, f"/episodefile?seriesId={sid}")
        except Exception as e:
            log(f"  [WARN] Sonarr: can't audit '{s['title']}' ({e})")
            continue
        ep_by_file = {e["episodeFileId"]: e["id"] for e in eps if e.get("hasFile")}
        for f in files:
            if not os.path.isfile(_audit_to_host(f["path"])):
                eid = ep_by_file.get(f["id"])
                missing.append((f["id"], eid, f"{s['title']}: {f['path']}"))
    return missing


def audit_radarr_files():
    """Return [(movieFileId, movieId, title, path)] for movie file records
    whose path doesn't exist on disk."""
    missing = []
    try:
        movies = arr_get(RADARR, "/movie")
    except Exception as e:
        log(f"  [FAIL] Radarr: can't list movies for file audit ({e})")
        return missing
    for m in movies:
        mf = m.get("movieFile")
        if not mf:
            continue
        if not os.path.isfile(_audit_to_host(mf["path"])):
            missing.append((mf["id"], m["id"], f"{m['title']}: {mf['path']}"))
    return missing


def heal_missing_sonarr(missing):
    if not missing:
        log("  [OK]   Sonarr: no missing episode files")
        return
    if len(missing) > AUDIT_AUTO_FIX_MAX:
        log(f"  [FAIL] Sonarr: {len(missing)} episode file(s) missing from disk "
            f"— too many to auto-fix safely (likely a disk/mount problem, not "
            f"real data loss). NOT auto-clearing; investigate manually:")
        for _, _, desc in missing[:5]:
            log(f"           {desc}")
        return
    log(f"  [FIX ] Sonarr: {len(missing)} episode file(s) missing from disk — "
        f"clearing stale record(s) and re-searching:")
    episode_ids = []
    for file_id, ep_id, desc in missing:
        log(f"           {desc}")
        try:
            request("DELETE", f"{SONARR['url']}/api/v3/episodefile/{file_id}",
                    {"X-Api-Key": SONARR["key"]})
        except Exception as e:
            log(f"           [WARN] couldn't clear episodefile {file_id}: {e}")
            continue
        if ep_id:
            episode_ids.append(ep_id)
    if episode_ids:
        body = json.dumps({"name": "EpisodeSearch", "episodeIds": episode_ids}).encode()
        try:
            request("POST", f"{SONARR['url']}/api/v3/command",
                    {"X-Api-Key": SONARR["key"], "Content-Type": "application/json"}, body)
            log(f"  [OK]   Sonarr: re-search triggered for {len(episode_ids)} episode(s)")
        except Exception as e:
            log(f"  [WARN] Sonarr: re-search trigger failed: {e}")


def heal_missing_radarr(missing):
    if not missing:
        log("  [OK]   Radarr: no missing movie files")
        return
    if len(missing) > AUDIT_AUTO_FIX_MAX:
        log(f"  [FAIL] Radarr: {len(missing)} movie file(s) missing from disk "
            f"— too many to auto-fix safely (likely a disk/mount problem, not "
            f"real data loss). NOT auto-clearing; investigate manually:")
        for _, _, desc in missing[:5]:
            log(f"           {desc}")
        return
    log(f"  [FIX ] Radarr: {len(missing)} movie file(s) missing from disk — "
        f"clearing stale record(s) and re-searching:")
    movie_ids = []
    for file_id, movie_id, desc in missing:
        log(f"           {desc}")
        try:
            request("DELETE", f"{RADARR['url']}/api/v3/moviefile/{file_id}",
                    {"X-Api-Key": RADARR["key"]})
        except Exception as e:
            log(f"           [WARN] couldn't clear moviefile {file_id}: {e}")
            continue
        movie_ids.append(movie_id)
    # Only search films that are actually out. A search started here counts as
    # user-invoked, so Radarr skips its "minimum availability" rule: on
    # 2026-10-14 this re-searched The Odyssey a month before its digital
    # release and grabbed a different 2026 film of the same name. Unreleased
    # ones stay monitored and are picked up from RSS once they are out.
    waiting = []
    for movie_id in list(movie_ids):
        try:
            if not arr_get(RADARR, f"/movie/{movie_id}").get("isAvailable"):
                movie_ids.remove(movie_id)
                waiting.append(movie_id)
        except Exception:
            pass
    if waiting:
        log(f"  [OK]   Radarr: {len(waiting)} movie(s) not released yet — left "
            f"for RSS to pick up, not searched now")
    if movie_ids:
        body = json.dumps({"name": "MoviesSearch", "movieIds": movie_ids}).encode()
        try:
            request("POST", f"{RADARR['url']}/api/v3/command",
                    {"X-Api-Key": RADARR["key"], "Content-Type": "application/json"}, body)
            log(f"  [OK]   Radarr: re-search triggered for {len(movie_ids)} movie(s)")
        except Exception as e:
            log(f"  [WARN] Radarr: re-search trigger failed: {e}")


CAM_SEARCH_STAMP = os.path.expanduser("~/.local/state/cam-search.last")


def cam_upgrade_search(force=False):
    """Actively search for a better copy of every CAM/TS-class movie whose
    Radarr profile allows upgrades; Radarr then replaces the file. RSS alone
    only catches releases that happen to appear in the feed. Nightly (force)
    and every 3 hours from the hourly run; the time gate keeps indexers from
    backing off."""
    stamp = CAM_SEARCH_STAMP
    try:
        if not force and time.time() - os.path.getmtime(stamp) < 3 * 3600 - 300:
            return
    except OSError:
        pass
    log("CAM upgrade search:")
    try:
        profiles = {p["id"]: p for p in arr_get(RADARR, "/qualityprofile")}
        cams = [m for m in arr_get(RADARR, "/movie") if m.get("monitored") and
                (((m.get("movieFile") or {}).get("quality") or {}).get("quality") or {}).get("name") in CAM_QUALITIES]
        ids = [m["id"] for m in cams if profiles.get(m.get("qualityProfileId"), {}).get("upgradeAllowed")]
        stuck = [m["title"] for m in cams if m["id"] not in ids]
        if stuck:
            log(f"  [WARN] {len(stuck)} CAM movie(s) can't upgrade (their Radarr profile has "
                f"'Upgrades Allowed' off): {', '.join(stuck[:5])}")
        if ids:
            request("POST", f"{RADARR['url']}/api/v3/command",
                    {"X-Api-Key": RADARR["key"], "Content-Type": "application/json"},
                    json.dumps({"name": "MoviesSearch", "movieIds": ids}).encode())
            log(f"  [FIX ] Radarr: searching for better copies of {len(ids)} CAM movie(s)")
        elif not stuck:
            log("  [OK]   Radarr: no CAM movies to upgrade")
        os.makedirs(os.path.dirname(stamp), exist_ok=True)
        open(stamp, "w").close()
    except Exception as e:
        log(f"  [WARN] Radarr CAM upgrade search failed: {e}")


def _RB_TO_HOST(path):
    """Radarr container path -> host path, via the container's mounts."""
    try:
        out = subprocess.run(["docker", "inspect", "radarr"], capture_output=True, text=True, timeout=30).stdout
        for dst, src in sorted(((m["Destination"], m["Source"]) for m in json.loads(out)[0]["Mounts"]),
                               key=lambda x: -len(x[0])):
            if path == dst or path.startswith(dst.rstrip("/") + "/"):
                return src + path[len(dst):]
    except Exception:
        pass
    return None


def purge_replaced_cams(days=3):
    """Delete a CAM file from Radarr's recycle bin as soon as an upgrade has
    replaced it (otherwise it sits there for the bin's cleanup period). Only
    files Radarr's history says were CAM-quality AND deleted for reason
    'Upgrade'. Nothing to do when Radarr has no recycle bin set (it then
    deletes replaced files itself)."""
    try:
        rb = (arr_get(RADARR, "/config/mediamanagement").get("recycleBin") or "").rstrip("/")
    except Exception as e:
        log(f"  [WARN] Radarr settings unavailable ({e})"); return
    if not rb:
        log("  [OK]   Radarr has no recycle bin: replaced CAM copies are deleted straight away")
        return
    host_rb = _RB_TO_HOST(rb)
    if not host_rb or not os.path.isdir(host_rb):
        log(f"  [WARN] Radarr recycle bin {rb} not found on this machine; skipped")
        return
    try:
        h = arr_get(RADARR, "/history?pageSize=200&eventType=6&sortKey=date&sortDirection=descending")
    except Exception as e:
        log(f"  [WARN] Radarr history unavailable ({e})"); return
    from datetime import datetime
    cutoff = time.time() - days * 86400
    removed = 0
    for r in h.get("records", []):
        try:
            when = datetime.fromisoformat(r["date"].replace("Z", "+00:00")).timestamp()
        except Exception:
            continue
        if when < cutoff:
            break
        q = ((r.get("quality") or {}).get("quality") or {}).get("name")
        if (r.get("data") or {}).get("reason") != "Upgrade" or q not in CAM_QUALITIES:
            continue
        src = r.get("sourceTitle") or ""
        if not src.startswith("/"):
            continue
        folder, fn = os.path.basename(os.path.dirname(src)), os.path.basename(src)
        f = os.path.join(host_rb, folder, fn)
        if os.path.isfile(f):
            os.remove(f); removed += 1
            log(f"  [FIX ] deleted replaced CAM copy: {folder}/{fn}")
            d = os.path.dirname(f)
            if not os.listdir(d):
                os.rmdir(d)
    if not removed:
        log("  [OK]   no replaced CAM copies waiting in the recycle bin")


# ── foreign-dub purge ─────────────────────────────────────────────────────────
def _has_english(langs):
    return any(l.strip().lower() in ("eng", "en", "english") for l in langs)


def _foreign_tagged(langs):
    """True when the file's audio is tagged and none of it is English
    ('und'/blank = untagged rips, which are nearly always English: skip)."""
    known = [l.strip().lower() for l in langs if l.strip().lower() not in ("", "und", "unknown", "zxx", "mis", "mul")]
    return bool(known) and not _has_english(langs)


_MOUNTS = {}


def _english_titled(container, path):
    """ffprobe the real file: True if any audio track's title/language says English,
    or if it can't be probed (then we never delete). Catches mistags like
    KINGDOM_RG 'ton' with title 'English'."""
    try:
        if container not in _MOUNTS:
            out = subprocess.run(["docker", "inspect", container], capture_output=True, text=True, timeout=30).stdout
            _MOUNTS[container] = sorted(((m["Destination"], m["Source"]) for m in json.loads(out)[0]["Mounts"]),
                                        key=lambda x: -len(x[0]))
        host = next((src + path[len(dst):] for dst, src in _MOUNTS[container] if path.startswith(dst.rstrip("/") + "/")), None)
        if not host or not os.path.exists(host):
            return True
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
                              "stream_tags=language,title", "-of", "json", host],
                             capture_output=True, text=True, timeout=120)
        tags = [st.get("tags", {}) for st in json.loads(out.stdout or "{}").get("streams", [])]
        if out.returncode or not tags:
            return True
        return any(re.search(r"\beng(lish)?\b", (t.get("title", "") + " " + t.get("language", "")), re.I) for t in tags)
    except Exception:
        return True


def _purge_imported(arr, name, item_label, file_id, file_kind, history, rel_path, search_cmd, opener):
    """Blocklist the grab behind an imported file, delete the file, drop the torrent, re-search."""
    dl = None
    for h in history:
        if h.get("eventType") == "downloadFolderImported" and \
           (h.get("data", {}).get("importedPath", "").endswith(rel_path.split("/")[-1])):
            dl = h.get("downloadId"); break
    blocked = False
    for h in history:
        if h.get("eventType") == "grabbed" and dl and h.get("downloadId") == dl:
            try:
                request("POST", f"{arr['url']}/api/v3/history/failed/{h['id']}", {"X-Api-Key": arr["key"]}, b"")
                blocked = True
            except Exception as e:
                log(f"  [WARN] {name}: couldn't blocklist grab for {item_label}: {e}")
            break
    request("DELETE", f"{arr['url']}/api/v3/{file_kind}/{file_id}", {"X-Api-Key": arr["key"]})
    if opener and dl:
        try:
            qbit_post(opener, "/api/v2/torrents/delete", {"hashes": dl.lower(), "deleteFiles": "true"})
        except Exception:
            pass
    try:
        request("POST", f"{arr['url']}/api/v3/command",
                {"X-Api-Key": arr["key"], "Content-Type": "application/json"},
                json.dumps(search_cmd).encode())
    except Exception as e:
        log(f"  [WARN] {name}: re-search for {item_label} failed: {e}")
    return blocked


def foreign_dub_purge(dry=False):
    """A release title with no language marker parses as English, so the English-only
    CFs score it 0 at grab time; Radarr then sees the real audio at import (scores it
    -10000) but imports it anyway because there was no file to beat. This pass catches
    those after import: English-original film/series whose file is tagged with audio
    but has NO English track -> blocklist that release, delete the file + torrent,
    re-search. Non-English-original titles with no English track are only reported."""
    opener = None if dry else qbit_login()
    try:
        for m in arr_get(RADARR, "/movie"):
            mf = m.get("movieFile") or {}
            langs = ((mf.get("mediaInfo") or {}).get("audioLanguages") or "").split("/")
            if not m.get("hasFile") or not _foreign_tagged(langs):
                continue
            lbl = f"{m['title']} ({m.get('year')}) [{'/'.join(langs)}]"
            if (m.get("originalLanguage") or {}).get("name") != "English":
                log(f"  [INFO] Radarr: {lbl} has no English audio (original language "
                    f"{(m.get('originalLanguage') or {}).get('name')}) - left in place")
                continue
            if _english_titled("radarr", mf.get("path", "")):
                log(f"  [SKIP] Radarr: {lbl} - a track is titled English (mistagged), kept"); continue
            if dry:
                log(f"  [DRY]  Radarr: would purge {lbl}: {mf.get('relativePath')}"); continue
            hist = arr_get(RADARR, f"/history/movie?movieId={m['id']}")
            b = _purge_imported(RADARR, "Radarr", lbl, mf["id"], "moviefile", hist, mf.get("relativePath", ""),
                                {"name": "MoviesSearch", "movieIds": [m["id"]]}, opener)
            log(f"  [FIX]  Radarr: removed foreign-dub file {lbl} ({'blocklisted' if b else 'not blocklisted'}), re-searching")
            ALERTS.append(f"Removed foreign-audio copy of {lbl}; release blocklisted, searching for an English one")
    except Exception as e:
        log(f"  [WARN] Radarr foreign-dub check crashed: {e}")
    try:
        for s in arr_get(SONARR, "/series"):
            orig = (s.get("originalLanguage") or {}).get("name")
            bad = []
            for f in arr_get(SONARR, f"/episodefile?seriesId={s['id']}"):
                langs = ((f.get("mediaInfo") or {}).get("audioLanguages") or "").split("/")
                if _foreign_tagged(langs):
                    bad.append((f, langs))
            if not bad:
                continue
            if orig != "English":
                log(f"  [INFO] Sonarr: {s['title']}: {len(bad)} episode(s) with no English audio "
                    f"(original language {orig}) - left in place")
                continue
            hist = None
            for f, langs in bad:
                lbl = f"{s['title']} {f.get('relativePath')} [{'/'.join(langs)}]"
                if _english_titled("sonarr", f.get("path", "")):
                    log(f"  [SKIP] Sonarr: {lbl} - a track is titled English (mistagged), kept"); continue
                if dry:
                    log(f"  [DRY]  Sonarr: would purge {lbl}"); continue
                if hist is None:
                    hist = arr_get(SONARR, f"/history/series?seriesId={s['id']}")
                eps = [e["id"] for e in arr_get(SONARR, f"/episode?seriesId={s['id']}") if e.get("episodeFileId") == f["id"]]
                b = _purge_imported(SONARR, "Sonarr", lbl, f["id"], "episodefile", hist, f.get("relativePath", ""),
                                    {"name": "EpisodeSearch", "episodeIds": eps}, opener)
                log(f"  [FIX]  Sonarr: removed foreign-dub file {lbl} ({'blocklisted' if b else 'not blocklisted'}), re-searching")
                ALERTS.append(f"Removed foreign-audio episode {lbl}; searching for an English one")
    except Exception as e:
        log(f"  [WARN] Sonarr foreign-dub check crashed: {e}")



# ── main ─────────────────────────────────────────────────────────────────────
def main():
    print("  --- media-stack self-heal ---", flush=True)
    vpn_tunnel_health()
    ensure_containers()
    time.sleep(5)   # let anything just-started settle

    opener = qbit_login()
    dead = []
    if opener:
        reconcile_prefs(opener)
        qbit_peer_health(opener)
        dead = dead_torrents(opener)
        log(f"Dead-download scan: {len(dead)} torrent(s) dead "
            f"(no full copy reachable; >{DEAD_NO_SEED_AGE_H}h with zero "
            f"seeds in the swarm, or >{DEAD_AGE_H}h otherwise)")

    if opener:
        pipeline_throughput(opener, [d[0] for d in dead])

    log("Download-client connectivity:")
    arr_test_downloadclient(RADARR, "Radarr")
    arr_test_downloadclient(SONARR, "Sonarr")

    # Prowlarr first: it owns the indexer definitions and fullSyncs them over
    # whatever the *arrs hold, so fixing the *arrs before it would be undone.
    reconcile_prowlarr()

    # After the policy pass: a correctly-configured indexer is still useless if
    # Cloudflare is eating its queries, and that failure mode is silent.
    verify_indexers()
    try:
        prowlarr_proxy_health()
    except Exception as e:
        log(f"  [WARN] Prowlarr proxy check crashed: {e}")

    log("Indexer release-quality policy:")
    reconcile_indexers(RADARR, "Radarr")
    reconcile_indexers(SONARR, "Sonarr")

    log("Malware/executable release blocking:")
    radarr_malware_cf = reconcile_malware_format(RADARR, "Radarr")
    sonarr_malware_cf = reconcile_malware_format(SONARR, "Sonarr")
    verify_malware_format(RADARR, "Radarr", radarr_malware_cf)
    verify_malware_format(SONARR, "Sonarr", sonarr_malware_cf)

    log("English-only audio:")
    reconcile_english_only(RADARR, "Radarr")
    reconcile_english_only(SONARR, "Sonarr")

    if dead:
        log("Clearing dead downloads (blocklist + re-search):")
        blocklist_dead(RADARR, "Radarr",
                       {h for h, c, _ in dead if c == RADARR["cat"]})
        blocklist_dead(SONARR, "Sonarr",
                       {h for h, c, _ in dead if c == SONARR["cat"]})

    log("Foreign-dub check (imported files with no English audio):")
    foreign_dub_purge()

    log("Stuck-import scan (queue items *arr itself flags as unimportable):")
    stuck_imports(RADARR, "Radarr")
    stuck_imports(SONARR, "Sonarr")

    # After the queue has been cleaned, not before: dead/stuck items are
    # cleared above, so anything grabbed here starts against a free queue.
    grab_wanted()
    dual_audio_fallback()

    # The other half of "is a request ever going to complete": grab_wanted()
    # gets the file downloaded, this makes sure Seerr can then SEE it.
    check_seerr_libraries()

    if opener:
        clean_orphaned_downloads(opener)

    log("Library file audit (DB records vs. actual disk state):")
    heal_missing_sonarr(audit_sonarr_files())
    heal_missing_radarr(audit_radarr_files())

    # Runs last: it triggers a library re-index, and the audits above are
    # cheaper to reason about against a library that hasn't just been rescanned.
    fix_missing_artwork()
    fix_black_thumbnails()
    poster_badges()
    cam_upgrade_search(force=True)
    try:
        purge_replaced_cams()
    except Exception as e:
        log(f"  [WARN] replaced-CAM cleanup crashed: {e}")

    log("Film matches and collections:")
    try:
        fix_wrong_matches()
    except Exception as e:
        log(f"  [WARN] film match check crashed: {e}")
    flush_alerts()
    print("  --- self-heal complete ---", flush=True)


if __name__ == "__main__":
    # --qbit-peers: just the qBittorrent peer check, run by gluetun-rotate.sh
    # after every hourly tunnel cycle (the thing that wedges it).
    # --containers: just ensure_containers(), run hourly at the top of
    # gluetun-rotate.sh so deleted/stopped containers come back within the
    # hour instead of waiting for the 3am routine (2026-11-08).
    if "--containers" in sys.argv[1:]:
        try:
            ensure_containers()
        except Exception as e:
            print(f"    [FAIL] container check crashed: {e}", flush=True)
        flush_alerts()
        sys.exit(0)
    # --indexers: run ~5 min after the hourly VPN rotation (cron 22 * * * *,
    # rotate fires at :17). A rotation blip can fail a Prowlarr query and put
    # an indexer into ~24h failure backoff, and the nightly self-heal only
    # runs at 3am — an indexer hit at 7am stays dead all day. Only act when
    # the tunnel is back up and at least one indexer is in backoff, so a
    # clean hour costs one cheap status query, never a testall.
    if "--indexers" in sys.argv[1:]:
        try:
            disabled = [s for s in json.load(request(
                "GET", f"{PROWLARR['url']}/api/v1/indexerstatus",
                {"X-Api-Key": PROWLARR["key"]})) if s.get("disabledTill")]
        except Exception as e:
            log(f"  [WARN] can't read Prowlarr indexer status ({e})")
            disabled = []
        if not disabled:
            log("Indexer availability: no indexers in failure backoff, "
                "nothing to heal")
        elif vpn_tunnel_health():
            verify_indexers()
        else:
            log("  [SKIP] tunnel still down after the rotation - the VPN "
                "watchdog owns recovery; indexers stay in backoff until it "
                "is up")
        flush_alerts()
        sys.exit(0)
    if "--cam-search" in sys.argv[1:]:
        cam_upgrade_search(force=True)
        flush_alerts()
        sys.exit(0)
    if "--foreign-dubs" in sys.argv[1:]:
        foreign_dub_purge(dry="--dry-run" in sys.argv[1:])
        flush_alerts()
        sys.exit(0)
    if "--dual-fallback" in sys.argv[1:]:
        dual_audio_fallback()
        flush_alerts()
        sys.exit(0)
    # --poster-badges (alias --cam-posters): CAM + IMDb poster badges only,
    # hourly from gluetun-rotate.sh so an upgraded movie loses its "CAM" tag
    # within the hour (2026-11-16).
    if {"--poster-badges", "--cam-posters"} & set(sys.argv[1:]):
        try:
            poster_badges()
        except Exception as e:
            print(f"    [FAIL] poster badge check crashed: {e}", flush=True)
        cam_upgrade_search()      # gated: at most every 3 hours
        try:
            purge_replaced_cams()
        except Exception as e:
            print(f"    [FAIL] replaced-CAM cleanup crashed: {e}", flush=True)
        flush_alerts()
        sys.exit(0)
    # --black-thumbs: just the black poster/thumbnail check (manual runs).
    if "--black-thumbs" in sys.argv[1:]:
        try:
            fix_black_thumbnails()
        except Exception as e:
            print(f"    [FAIL] black thumbnail check crashed: {e}", flush=True)
        flush_alerts()
        sys.exit(0)
    if "--film-matches" in sys.argv[1:]:
        fix_wrong_matches(dry="--dry-run" in sys.argv[1:])
        sys.exit(0)
    if "--qbit-peers" in sys.argv[1:]:
        o = qbit_login()
        if o:
            qbit_bind_tun0(o)
            purge_executable_torrents(o)
            purge_disguised_files()
            qbit_peer_health(o)
        flush_alerts()
        sys.exit(0)
    try:
        main()
    except Exception as e:
        print(f"    [FAIL] self-heal crashed: {e}", flush=True)
        alert(f"self-heal script crashed: {type(e).__name__}: {e}")
        try:
            flush_alerts()
        except Exception:
            pass
    sys.exit(0)
