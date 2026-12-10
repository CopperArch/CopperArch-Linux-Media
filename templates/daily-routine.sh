#!/bin/bash
# daily-routine.sh — combined maintenance for this Linux server
#   Merges DB-update.sh + bobs-routine.sh, distro-portable rewrite.
#
#   ./daily-routine.sh          # run everything (updates included)
#   ./daily-routine.sh --quick  # health/connectivity checks only, skip updates
#
# Each step that calls a helper skips cleanly if the helper is missing.
# 2026-12-09 audit: removed the daily-check.sh / plex-health-check.sh steps
# (never ported, skipped every night), the decommissioned-Ollama drift checks
# and the duplicate VPN rotation (gluetun-rotate.sh does it hourly, safely).
set -uo pipefail

# cron runs with a minimal environment — make PATH explicit, and keep apt
# (where there is one) from stopping to ask questions.
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export DEBIAN_FRONTEND=noninteractive

ROOT="{{HOME}}"

# Everything that differs between distros (counting and installing updates,
# reboot detection, the SMART daemon's name) lives in this one file, so the
# routine below is the same on Ubuntu/Debian, Fedora, Arch and openSUSE.
# shellcheck source=daily-routine-distro.sh
source "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/daily-routine-distro.sh"
LOG="$ROOT/.dbmedia/maintenance-logs/daily-routine-$(date +%Y%m%d-%H%M%S).log"
mkdir -p "$(dirname "$LOG")"

log()    { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "$LOG"; }
warn()   { echo "[$(date '+%Y-%m-%d %H:%M:%S')] WARNING: $*" | tee -a "$LOG"; }
banner() { log ""; log "========== $* =========="; }

QUICK=false
[[ "${1:-}" == "--quick" ]] && QUICK=true

# Running marker: gluetun-rotate.sh (hourly, :17) skips its VPN switch while
# this is up, so the tunnel never changes under the steps below.
RUNNING="$ROOT/.local/state/daily-routine.running"
mkdir -p "$(dirname "$RUNNING")"
echo $$ > "$RUNNING"
trap 'rm -f "$RUNNING"' EXIT

banner "Daily Routine started (quick=$QUICK) on $(uname -n)"

# ─── 1. Host health: failed units, SMART, docker restart-loops ─────────────
# Added 2026-07-11 after an audit found smartmontools.service dead (fixed
# below), plus this is the right place to catch the NEXT chrome-style crash
# loop early, before it fills the disk like the last one did.
banner "Host System Health Check"

FAILED_UNITS=$(systemctl --failed --no-legend 2>/dev/null)
if [[ -z "$FAILED_UNITS" ]]; then
    log "  [OK]   No failed systemd units"
else
    warn "  [FAIL] Failed systemd unit(s):"
    echo "$FAILED_UNITS" | tee -a "$LOG"
fi

SMARTD_UNIT=$(smartd_unit)
if systemctl is-active --quiet "$SMARTD_UNIT"; then
    log "  [OK]   smartmontools (smartd) daemon is active"
else
    warn "  [FAIL] smartmontools (smartd) daemon is NOT active — check 'systemctl status $SMARTD_UNIT'"
fi

# SMART health on every internal SATA/NVMe disk. By-id paths, so a disk is
# named by what it is, not by a device letter that shifts on reconnect.
# USB enclosures and card readers are left out on purpose: many USB bridges
# do not pass SMART through, and probing some of them hangs the bridge and
# drops the disk. Two optional files in ~/.config/status-dashboard, one name
# (or part of a /dev/disk/by-id name) per line:
#   smart-include   USB disks whose enclosure is known to answer SMART
#   smart-skip      disks to leave alone
SMART_SKIP="$ROOT/.config/status-dashboard/smart-skip"
SMART_INCLUDE="$ROOT/.config/status-dashboard/smart-include"
SMART_DEVICES=()
declare -A SMART_SEEN=()
for dev in /dev/disk/by-id/ata-* /dev/disk/by-id/nvme-*; do
    [[ -e "$dev" ]] || continue
    case "$dev" in *-part[0-9]*|*/nvme-eui.*|*/nvme-nvme.*) continue ;; esac
    real=$(readlink -f "$dev")
    [[ -b "$real" && -z "${SMART_SEEN[$real]:-}" ]] || continue   # one name per disk
    SMART_SEEN[$real]=1
    name=$(basename "$dev")
    # A disk in a USB enclosure can still show up as ata-*: go by how it is
    # actually attached.
    if [[ "$(readlink -f "/sys/block/$(basename "$real")" 2>/dev/null)" == */usb* ]] \
       && ! { [[ -f "$SMART_INCLUDE" ]] && grep -qFf <(grep -v '^[[:space:]]*\(#\|$\)' "$SMART_INCLUDE") <<<"$name"; }; then
        log "  [SKIP] SMART $(basename "$real"): attached over USB (add it to smart-include to check it)"
        continue
    fi
    if [[ -f "$SMART_SKIP" ]] && grep -qFf <(grep -v '^[[:space:]]*\(#\|$\)' "$SMART_SKIP") <<<"$name"; then
        log "  [SKIP] SMART $(basename "$real"): listed in smart-skip"
        continue
    fi
    SMART_DEVICES+=("$dev:$(basename "$real") ($name)")
done
[[ ${#SMART_DEVICES[@]} -eq 0 ]] && log "  [SKIP] SMART: no internal SATA/NVMe disk found"
for entry in "${SMART_DEVICES[@]}"; do
    dev="${entry%%:*}"
    label="${entry#*:}"
    SMART_OUT=$(sudo -n smartctl -H -A "$dev" 2>&1)
    if [[ -z "$SMART_OUT" ]]; then
        warn "  [FAIL] SMART $label: no output from smartctl (NOPASSWD sudoers rule missing/stale?)"
        continue
    fi
    if echo "$SMART_OUT" | grep -qi "PASSED"; then
        log "  [OK]   SMART $label: PASSED"
    else
        warn "  [FAIL] SMART $label: $(echo "$SMART_OUT" | grep -i 'overall-health')"
    fi
    # Flag nonzero raw values on the classic pre-fail/failing attributes
    # (Reallocated_Sector_Ct, Reported_Uncorrect, Command_Timeout,
    # Reallocated_Event_Count, Current_Pending_Sector, Offline_Uncorrectable).
    BAD_ATTRS=$(echo "$SMART_OUT" | awk '$1 ~ /^(5|187|188|196|197|198)$/ && $10+0 > 0 {print $2"="$10}')
    [[ -n "$BAD_ATTRS" ]] && warn "  [WARN] SMART $label has nonzero pre-fail attributes: $BAD_ATTRS"
done

# Crash-loop detection: alert on any container stuck Restarting or with a
# high restart count, so a future runaway container (like the chrome/Selkies
# incident that filled 138G) gets caught same-day instead of days later.
RESTART_ALERT=false
for c in $(docker ps -a --format '{{.Names}}' 2>/dev/null); do
    RC=$(docker inspect -f '{{.RestartCount}}' "$c" 2>/dev/null || echo 0)
    ST=$(docker inspect -f '{{.State.Status}}' "$c" 2>/dev/null)
    if [[ "$ST" == "restarting" || "${RC:-0}" -ge 5 ]]; then
        warn "  [FAIL] Container '$c' looks crash-looping (status=$ST, restarts=${RC:-0})"
        RESTART_ALERT=true
    fi
done
$RESTART_ALERT || log "  [OK]   No containers in a restart loop"

# Data disks from /etc/fstab (/mnt/*) must actually be mounted. A USB disk
# that drops off the bus leaves its services failing for days while docker
# quietly creates empty folders on the boot disk in its place. A disk that is
# attached but not mounted gets mounted and its containers restarted; a disk
# that is missing gets a [FAIL] to replug it, and containers crash-looping
# without it are stopped until it is back.
mount_users() {   # containers with a bind mount at or below $1
    local c
    for c in $(docker ps -a --format '{{.Names}}' 2>/dev/null); do
        docker inspect -f '{{range .Mounts}}{{.Source}}{{"\n"}}{{end}}' "$c" 2>/dev/null \
            | grep -qE "^$1(/|$)" && echo "$c"
    done
}
DISK_STOPPED="$ROOT/.dbmedia/state/stopped-for-missing-disk"   # "mountpoint container" lines
DISK_ALERT=false
while read -r src mnt fstype _; do
    [[ "$src" == \#* || "$mnt" != /mnt/* ]] && continue
    mountpoint -q "$mnt" && continue
    DISK_ALERT=true
    case "$src" in
        UUID=*)  dev="/dev/disk/by-uuid/${src#UUID=}" ;;
        LABEL=*) dev="/dev/disk/by-label/${src#LABEL=}" ;;
        *)       dev="$src" ;;
    esac
    users=$(mount_users "$mnt")
    if [[ "$fstype" == fuse.* || -e "$dev" ]]; then
        if sudo -n /usr/bin/mount "$mnt" 2>/dev/null && mountpoint -q "$mnt"; then
            # Running containers still hold the empty folder that was under
            # the mountpoint, so restart them; start the ones stopped below.
            redone=""
            for c in $users; do
                if [[ "$(docker inspect -f '{{.State.Running}}' "$c" 2>/dev/null)" == true ]]; then
                    docker restart "$c" >/dev/null 2>&1 && redone="$redone $c"
                elif grep -qx "$mnt $c" "$DISK_STOPPED" 2>/dev/null; then
                    docker start "$c" >/dev/null 2>&1 && redone="$redone $c"
                fi
            done
            [[ -f "$DISK_STOPPED" ]] && sed -i "\\#^$mnt #d" "$DISK_STOPPED"
            warn "  [WARN] Fixed: $mnt was not mounted — mounted it${redone:+ and restarted:$redone}"
        else
            warn "  [FAIL] $mnt is attached but will not mount — check 'sudo mount $mnt' and 'journalctl -k'"
        fi
    else
        stopped=""
        for c in $users; do
            # Only the ones crash-looping without it (Immich); Plex keeps
            # serving the rest and Nextcloud refuses its data folder anyway.
            st=$(docker inspect -f '{{.State.Status}}' "$c" 2>/dev/null)
            [[ "$st" == running || "$st" == restarting ]] || continue
            [[ "$st" == restarting ||
               "$(docker inspect -f '{{.RestartCount}}' "$c" 2>/dev/null)" -ge 5 ]] || continue
            if docker stop "$c" >/dev/null 2>&1; then
                stopped="$stopped $c"
                grep -qx "$mnt $c" "$DISK_STOPPED" 2>/dev/null || echo "$mnt $c" >> "$DISK_STOPPED"
            fi
        done
        warn "  [FAIL] Disk for $mnt is not connected (USB dropped?) — unplug and replug it, power too${stopped:+; stopped$stopped because they crash-loop without it}; the next run mounts it and starts them again"
    fi
done < /etc/fstab
$DISK_ALERT || log "  [OK]   All data disks in /etc/fstab are mounted"

# ─── 1c. Pending updates & reboot status (report-only; applied in step 10) ──
banner "Pending Updates & Reboot Status"
PKG_MGR=$(pkg_manager_name)
UPGRADABLE_COUNT=$(pkg_pending_count)
SECURITY_COUNT=$(pkg_security_count)
log "  Pending $PKG_MGR upgrades: $UPGRADABLE_COUNT"
if [[ -z "$SECURITY_COUNT" ]]; then
    log "  [OK]   This distro has no separate security channel — every update is counted above"
elif [[ "$SECURITY_COUNT" -gt 0 ]]; then
    # 2026-12-10: this used to warn every night even though step 10 installs
    # them ~15 min later. Full runs re-check after step 10 and warn only then.
    if $QUICK; then
        warn "  [WARN] $SECURITY_COUNT of those are security updates"
    else
        log "  [INFO] $SECURITY_COUNT of those are security updates — installed in the System Update step below"
    fi
else
    log "  [OK]   No pending security updates"
fi
if REBOOT_WHY=$(reboot_needed); then
    warn "  [WARN] Reboot required ($REBOOT_WHY)"
else
    log "  [OK]   No reboot required"
fi

# ─── 1d. Config-drift check (gluetun LAN access) ────────────────────────────
banner "Config Drift Check (gluetun)"
# Added 2026-07-21: gluetun's outbound firewall must allow the LAN, or every
# container sharing its netns (jellyseerr, sonarr, radarr, prowlarr, chrome,
# flaresolverr) is silently cut off from Jellyfin/Plex on {{LAN_IP}} — this
# is what left jellyseerr un-onboardable until fixed. Env var only takes
# effect on container recreate, so check what gluetun actually booted with.
if docker inspect gluetun --format '{{range .Config.Env}}{{println .}}{{end}}' 2>/dev/null | grep -q '^FIREWALL_OUTBOUND_SUBNETS={{LAN_CIDR}}'; then
    log "  [OK]   gluetun FIREWALL_OUTBOUND_SUBNETS allows the LAN ({{LAN_CIDR}})"
else
    warn "  [FAIL] gluetun FIREWALL_OUTBOUND_SUBNETS missing/changed — VPN-netns containers can't reach LAN services. Check docker/vpn-stack/docker-compose.yml and 'docker compose up -d --force-recreate gluetun <dependents>'"
fi

# ─── 2. Jellyfin remote connectivity (Cloudflare tunnel) ─────────────────────
banner "Jellyfin Remote Connectivity"
JELLY_CODE=$(curl -sL -o /dev/null -w "%{http_code}" --max-time 15 https://{{JELLYFIN_PUBLIC_URL}} 2>/dev/null)
if [[ "$JELLY_CODE" == "200" ]]; then
    log "  [OK]   {{JELLYFIN_PUBLIC_URL}} reachable (HTTP $JELLY_CODE)"
else
    warn "  [FAIL] {{JELLYFIN_PUBLIC_URL}} returned HTTP $JELLY_CODE — check cloudflared tunnel"
fi

# ─── 3. Gluetun VPN + qBittorrent status ─────────────────────────────────────
banner "VPN / qBittorrent Status"
VPN_IP=$(docker exec gluetun wget -qO- https://ipinfo.io/ip 2>/dev/null | tr -d '[:space:]')
HOME_IP=$(curl -s --max-time 10 https://ipinfo.io/ip 2>/dev/null | tr -d '[:space:]')
if [[ -n "$VPN_IP" && "$VPN_IP" != "$HOME_IP" ]]; then
    log "  [OK]   Gluetun VPN connected — public IP: $VPN_IP"
else
    warn "  [FAIL] Gluetun VPN not connected or leaking (VPN: ${VPN_IP:-none}, Host: $HOME_IP)"
fi

# qBittorrent WebUI credentials — read from env so they're not hardcoded here.
: "${QB_USER:=admin}"
# The password lives in the private keys file (chmod 600), not in this script.
: "${QB_PASS:=$(sed -n 's/^QBIT_PASS=//p' "$HOME/.config/status-dashboard/media-keys.env" 2>/dev/null)}"
QB_COOKIE=$(mktemp)
curl -s -c "$QB_COOKIE" -X POST http://localhost:8080/api/v2/auth/login \
    --data-urlencode "username=$QB_USER" --data-urlencode "password=$QB_PASS" >/dev/null 2>&1
QB_INFO=$(curl -s -b "$QB_COOKIE" http://localhost:8080/api/v2/transfer/info 2>/dev/null)
rm -f "$QB_COOKIE"
if [[ -n "$QB_INFO" ]]; then
    read -r QB_CONN QB_DHT < <(python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('connection_status','unknown'), d.get('dht_nodes',0))" <<<"$QB_INFO" 2>/dev/null)
    if [[ "$QB_CONN" == "connected" ]]; then
        log "  [OK]   qBittorrent connected (DHT nodes: $QB_DHT)"
    elif [[ "$QB_CONN" == "firewalled" ]]; then
        # This used to log [WARN] on every run and could never clear: most
        # VPN providers offer no port forwarding, so no inbound port is ever
        # reachable and "firewalled" is the permanent normal state (downloads
        # work, qBittorrent just can't accept incoming peers). Only warn if
        # DHT is empty too, which means outbound is broken as well.
        if [[ "${QB_DHT:-0}" -gt 0 ]]; then
            log "  [OK]   qBittorrent online, outbound-only (DHT nodes: $QB_DHT) — no inbound port, normal when the VPN has no port forwarding"
        else
            warn "  [WARN] qBittorrent firewalled AND 0 DHT nodes — no peers reachable in either direction"
        fi
    else
        warn "  [FAIL] qBittorrent status: ${QB_CONN:-unknown}"
    fi
else
    warn "  [FAIL] qBittorrent API unreachable on port 8080"
fi

# ─── 4. Gluetun iptables rules (re-apply after container restart) ────────────
banner "Gluetun iptables rules"
if docker ps --format '{{.Names}}' 2>/dev/null | grep -qx 'gluetun'; then
    for PORT in 9696 8080 8989 7878; do
        docker exec gluetun iptables -C INPUT -p tcp --dport "$PORT" -j ACCEPT 2>/dev/null || \
            docker exec gluetun iptables -A INPUT -p tcp --dport "$PORT" -j ACCEPT 2>/dev/null
    done
    log "  [OK]   iptables rules applied (9696/8080/8989/7878)"
else
    warn "  [FAIL] gluetun container not running"
fi

# ─── 4a. Security & firewall ─────────────────────────────────────────────────
# Host firewall, VPN kill switch and leaks, what the internet can reach,
# secret-file permissions, and updates for the security pieces (Caddy,
# cloudflared, gluetun, Tailscale). Fixes what it safely can.
banner "Security & Firewall"
if [[ -x "$ROOT/.local/bin/security-check.sh" ]]; then
    "$ROOT/.local/bin/security-check.sh" 2>&1 | tee -a "$LOG"
else
    log "  [SKIP] security-check.sh not found"
fi

# ─── 4b. Media pipeline self-heal (qBittorrent queue + dead downloads) ───────
# Reapplies qBittorrent's queue settings if drifted, verifies Radarr/Sonarr can
# reach the download client, and blocklists+re-searches genuinely-dead torrents
# (0 seeds / no full copy, stalled >48h) so the queue never freezes behind them.
banner "Media Pipeline Self-Heal"
if [[ -f "$ROOT/.local/bin/media-stack-selfheal.py" ]]; then
    python3 "$ROOT/.local/bin/media-stack-selfheal.py" 2>&1 | tee -a "$LOG"
else
    log "  [SKIP] media-stack-selfheal.py not found"
fi

# ─── 4b2. Misfiled media: episodes in Movies/, movies in Tv Shows/ ──────────
# Moves them to the right library (rename on the same disk, never overwrites,
# skips *arr-managed files and anything touched in the last 2h). Runs before
# the duplicate steps so a clash it leaves behind gets compared there.
banner "Misfiled Movies / TV Episodes"
if [[ -f "$ROOT/.local/bin/media-library-sort.py" ]]; then
    python3 "$ROOT/.local/bin/media-library-sort.py" --apply 2>&1 | tee -a "$LOG"
else
    log "  [SKIP] media-library-sort.py not found"
fi

# ─── 4b3. Collections + artwork in Jellyfin and Plex ────────────────────────
# Creates/tops up Jellyfin's TMDB franchise collections (2+ movies), keeps
# Plex's automatic collections on, and actually fetches every poster in both
# apps, re-fetching any that are set but broken. Only ever adds.
banner "Media Collections & Artwork"
if [[ -f "$ROOT/.local/bin/media-library-health.py" ]]; then
    python3 "$ROOT/.local/bin/media-library-health.py" 2>&1 | tee -a "$LOG"
else
    log "  [SKIP] media-library-health.py not found"
fi

# ─── 4c. Seerr (Overseerr/jellyseerr) connectivity check ────────────────────
# Added 2026-07-21: jellyseerr sat un-onboarded (no Jellyfin/Radarr/Sonarr,
# public.initialized=false) for weeks with nobody noticing, because it fails
# silent — requests just never get created. Report-only (re-onboarding needs
# the Jellyfin admin password, not something to automate unattended).
banner "Seerr Connectivity Check"
check_seerr() {
    local name="$1" container="$2"
    local result
    result=$(docker exec "$container" sh -c 'cat /app/config/settings.json' 2>/dev/null | python3 -c "
import json, sys
try:
    d = json.load(sys.stdin)
except Exception as e:
    print('FAIL', f'could not parse settings.json ({e})')
    sys.exit()
init = d.get('public', {}).get('initialized', False)
radarr = len(d.get('radarr', []))
sonarr = len(d.get('sonarr', []))
mst = d.get('main', {}).get('mediaServerType', 0)
ok = init and radarr > 0 and sonarr > 0 and mst not in (0, 4)
print('OK' if ok else 'FAIL', f'initialized={init} radarr={radarr} sonarr={sonarr} mediaServerType={mst}')
")
    if [[ -z "$result" ]]; then
        warn "  [FAIL] $name: can't read settings.json (container down or path changed?)"
        return
    fi
    local status="${result%% *}" detail="${result#* }"
    if [[ "$status" == "OK" ]]; then
        log "  [OK]   $name: connected ($detail)"
    else
        warn "  [FAIL] $name: not fully wired up ($detail) — check Settings > Services in the UI"
    fi
}
check_seerr "Overseerr" "overseerr"
check_seerr "jellyseerr" "jellyseerr"

# ─── 6. Immich duplicate scan (DELETES losing assets, to Immich's trash) ─────
banner "Immich Duplicate Scan"
IMMICH_HELPER="$ROOT/.dbmedia/scripts/immich-duplicate-cleanup.sh"
if [[ -f "$IMMICH_HELPER" ]]; then
    # --apply trashes lower-quality duplicate assets (recoverable via Immich's
    # own trash retention window). Reads the API key from ~/.dbmedia/immich-api-key.
    bash "$IMMICH_HELPER" --apply 2>&1 | tee -a "$LOG"
else
    log "  [SKIP] $(basename "$IMMICH_HELPER") not found"
fi

# ─── 7. Nextcloud duplicate scan (DELETES exact-hash-duplicate files) ────────
banner "Nextcloud Duplicate Scan"
NC_HELPER="$ROOT/.dbmedia/scripts/nextcloud-duplicate-cleanup.sh"
if [[ -f "$NC_HELPER" ]]; then
    # --apply deletes redundant byte-identical copies (SHA-256 match only, so
    # there's no "quality" ambiguity) and rescans affected users via occ.
    bash "$NC_HELPER" --apply 2>&1 | tee -a "$LOG"
else
    log "  [SKIP] $(basename "$NC_HELPER") not found"
fi

# ─── 8. Jellyfin duplicate removal + collection de-dup (DELETES losing files) ─
banner "Jellyfin Duplicate Removal"
JF_HELPER="$ROOT/.local/bin/jellyfin-duplicates.sh"
if [[ -f "$JF_HELPER" ]]; then
    # --apply deletes lower-quality duplicate files from disk and removes
    # repeated collections. Reads the API key from ~/.dbmedia/jellyfin-api-key
    # and skips itself until that file exists — creating it is the opt-in.
    bash "$JF_HELPER" --apply 2>&1 | tee -a "$LOG"
else
    log "  [SKIP] $(basename "$JF_HELPER") not found"
fi

# ─── 8b. Desktop status dashboard ───────────────────────────────────────────
# Idempotent: re-writes the systemd units only if they drifted, then makes sure
# the collector, the local server and the dashboard window are all running.
# This is what makes the dashboard portable — restore System-Recovery/ (or the
# "DB service" Nextcloud folder) onto a fresh Linux box, run this routine, and
# the dashboard installs and displays itself.
banner "Desktop Status Dashboard"
DASH_INSTALL="$ROOT/.local/bin/status-dashboard-install.sh"
if [[ -x "$DASH_INSTALL" ]]; then
    bash "$DASH_INSTALL" 2>&1 | tee -a "$LOG"
else
    log "  [SKIP] status-dashboard-install.sh not found"
fi

# ─── 8c. Local LLM models ───────────────────────────────────────────────────
# `ollama pull` only transfers layers whose manifest changed, so running this
# nightly keeps the GLM model current without re-downloading it every time.
# Models live on the mergerfs pool (OLLAMA_MODELS={{MEDIA_POOL}}/ollama-models) —
# never the root disk, which is what killed the previous Ollama install.
banner "Local LLM Model Updates"
OLLAMA_UPDATE="$ROOT/.local/bin/ollama-model-update.sh"
if [[ -x "$OLLAMA_UPDATE" ]]; then
    bash "$OLLAMA_UPDATE" 2>&1 | tee -a "$LOG"
else
    log "  [SKIP] ollama-model-update.sh not found"
fi

# ─── 8d. AI dashboard pane model check ──────────────────────────────────────
# Added 2026-09-03. The dashboard's Ox Alpha/DeepSeek/Minimax M3/ChatGPT panes
# are all backed by OpenRouter (dashboard-pane.sh), whose free/stealth model
# slugs churn — Ox Alpha and DeepSeek's free tiers already expired within
# hours of being wired up. This re-verifies each of the four still resolves
# (falling back to the cheapest paid variant rather than leaving a pane dead)
# and re-picks the current flagship OpenAI model for the ChatGPT pane. Writes
# into deepseek.env's managed block; dashboard-pane.sh picks changes up on the
# next pane open, no service restart needed. Network-only, so runs even
# in --quick mode; never fails the routine (see the script's own docstring).
# 2026-10-09: the same run also rebuilds the picker's FREE tier (every model
# that is $0 on OpenRouter tonight -> free-models.json) and refreshes the
# USD->GBP rate the dashboard prices everything in.
banner "AI Dashboard Pane Model Check"
AI_PANES_CHECK="$ROOT/.local/bin/ai-panes-check.py"
if [[ -f "$AI_PANES_CHECK" ]]; then
    python3 "$AI_PANES_CHECK" 2>&1 | tee -a "$LOG"
else
    log "  [SKIP] ai-panes-check.py not found"
fi

# ─── 9. Cleanup (Docker images/build cache, journal, log rotation) ──────────
banner "Cleanup"
# 2026-12-09: was `docker system prune -f`, which also DELETES every stopped
# container — including the ones step 1 stops on purpose when a USB disk drops
# and restarts the next night (it found them gone). Prune only build cache and
# dangling images; never containers, volumes, or `-a`.
if docker builder prune -f >/dev/null 2>&1; then
    log "  [OK]   docker build cache pruned"
else
    warn "  docker builder prune had errors"
fi
RECLAIM_BEFORE=$(docker system df --format '{{.Type}}\t{{.Reclaimable}}' 2>/dev/null | awk -F'\t' '$1=="Images"{print $2}')
if docker image prune -f >/dev/null 2>&1; then
    RECLAIM_AFTER=$(docker system df --format '{{.Type}}\t{{.Reclaimable}}' 2>/dev/null | awk -F'\t' '$1=="Images"{print $2}')
    log "  [OK]   docker image prune (dangling only) complete — reclaimable images: ${RECLAIM_BEFORE:-?} -> ${RECLAIM_AFTER:-?}"
else
    warn "  docker image prune had errors"
fi
# ─── 9a. Root-disk space cleanup (added 2026-10-06) ─────────────────────────
# Root hit 82% from things nothing was using: a 29G FreeBSD test-VM disk in
# ~/build-iso, ~5G of old images left after updates, and Chrome's 4G
# on-device AI model downloaded into two profiles. Each is cleared here, only
# under conditions that make it provably unused.
ROOT_BEFORE=$(df --output=used -B1 / | tail -1)

# Old images left behind by updates. NOT `prune -a`: an image is kept if ANY
# container (running or stopped) uses it, ANY compose file in ~/docker names
# it, or it's a pending update waiting behind the dashboard's Update button
# (docker-update-gate.py state). Plain `rmi` (no -f) also refuses anything
# still referenced, e.g. a parent of a locally built image.
KEEP=$( {
    docker ps -aq | xargs -r docker inspect -f '{{.Image}}'
    for f in "$ROOT"/docker/*/docker-compose.yml; do
        docker compose -f "$f" config --images 2>/dev/null \
            | xargs -r docker image inspect -f '{{.Id}}' 2>/dev/null
    done
    cat "$ROOT"/.dbmedia/state/docker-updates/*.json 2>/dev/null \
        | grep -o '"new_image_id": *"[^"]*"' | cut -d'"' -f4
} | sort -u )
IMG_RM=0
for id in $(docker images -q --no-trunc | sort -u); do
    grep -qx "$id" <<<"$KEEP" && continue
    docker rmi "$id" >/dev/null 2>&1 && IMG_RM=$((IMG_RM + 1))
done
log "  [OK]   removed $IMG_RM unused docker image(s) (kept everything a container, compose file or pending update needs)"

# FreeBSD ISO test leftovers: VM disk images untouched for 7 days and not open
# by any process, and the stock FreeBSD install media (build-iso.sh re-fetches
# it). The built CopperArch ISO itself is never touched.
if [[ -d "$ROOT/build-iso" ]]; then
    ISO_FREED=0
    while IFS= read -r -d '' f; do
        fuser -s "$f" 2>/dev/null && continue        # a VM still has it open
        sz=$(du -B1 "$f" | cut -f1)
        rm -f "$f" && ISO_FREED=$((ISO_FREED + sz))
        log "  [FIX ] removed stale $(basename "$f")"
    done < <(find "$ROOT/build-iso" -maxdepth 1 -type f -mtime +7 \
                \( -name '*.raw' -o -name '*.qcow2' -o -name '*.vmdk' -o -name '*.vdi' \
                   -o -name 'FreeBSD-*-dvd1.iso' -o -name 'FreeBSD-*-disc1.iso' \
                   -o -name 'FreeBSD-*-memstick.img' \) -print0)
    log "  [OK]   build-iso: $(numfmt --to=iec "$ISO_FREED") of stale test disks/install media removed"
fi

# Chrome's on-device AI model (4G per profile). A managed policy stops the
# download; if the policy is gone or a profile fetched it anyway, clear it.
CHROME_POLICY="/etc/opt/chrome/policies/managed/no-ondevice-ai.json"
[[ -f "$CHROME_POLICY" ]] || warn "  Chrome policy $CHROME_POLICY missing — Chrome will re-download its 4G on-device AI model (reinstall: {\"GenAILocalFoundationalModelSettings\": 1})"
for d in "$ROOT/.config/google-chrome/OptGuideOnDeviceModel" \
         "$ROOT/.local/share/status-dashboard/chrome-profile/OptGuideOnDeviceModel"; do
    if [[ -d "$d" ]]; then
        log "  [FIX ] removed Chrome on-device AI model ($(du -sh "$d" | cut -f1)) from ${d%/OptGuideOnDeviceModel}"
        rm -rf "$d"
    fi
done

ROOT_AFTER=$(df --output=used -B1 / | tail -1)
ROOT_PCT=$(df --output=pcent / | tail -1 | tr -dc '0-9')
log "  [OK]   root disk cleanup freed $(numfmt --to=iec $(( ROOT_BEFORE > ROOT_AFTER ? ROOT_BEFORE - ROOT_AFTER : 0 ))) — root now ${ROOT_PCT}% full"
if (( ROOT_PCT >= 80 )); then
    warn "  root disk still ${ROOT_PCT}% full — biggest folders in \$HOME: $(du -xsh "$ROOT"/* "$ROOT"/.[!.]* 2>/dev/null | sort -rh | head -4 | awk '{printf "%s %s; ", $2, $1}')"
fi

# Docker log rotation guard: verify /etc/docker/daemon.json still enforces the
# 30MB/container cap (self-heals + restarts Docker if it ever drifts). Rotation
# does the ongoing capping; this just keeps the policy in place. Runs via a
# narrow NOPASSWD rule for this one root-owned helper.
DLC="/usr/local/sbin/docker-log-clean.sh"
if [[ -x "$DLC" ]]; then
    # Exit-code contract (see the script's header): 0 = clean, 1 = healthy but
    # reporting something that needs a human (e.g. a container logging without
    # a cap, which needs RECREATING to fix), 2 = the guard itself failed.
    # PIPESTATUS[0] is needed because `set -o pipefail` otherwise collapses all
    # three into one indistinguishable "non-zero", which used to render every
    # self-heal run as "check the NOPASSWD rule" — the one thing it wasn't.
    sudo -n "$DLC" 2>&1 | tee -a "$LOG"
    DLC_RC=${PIPESTATUS[0]}
    case "$DLC_RC" in
        0) log "  [OK]   docker log rotation guard complete" ;;
        1) warn "  docker log rotation guard needs attention — see its lines above" ;;
        *) warn "  docker log rotation guard FAILED (rc=$DLC_RC) — check the NOPASSWD rule for $DLC and /etc/docker/daemon.json" ;;
    esac
else
    log "  [SKIP] $DLC not installed (see scratchpad install steps)"
fi
if sudo -n journalctl --vacuum-time=14d >/dev/null 2>&1; then
    log "  [OK]   journal vacuumed to 14 days"
else
    warn "  journal vacuum failed (sudo/systemd?)"
fi
# Rotate our own maintenance logs and script backups: keep the last 5 days.
# Both accumulate forever otherwise (this run's own .bak-* siblings in
# ~/.local/bin never had a cleanup step until now).
DELETED=$(find "$ROOT/.dbmedia/maintenance-logs" -name '*.log' -mtime +5 -print -delete 2>/dev/null | wc -l)
log "  [OK]   removed $DELETED maintenance log(s) older than 5 days"
BAK_DELETED=$(find "$ROOT/.local/bin" -maxdepth 1 -name '*.bak-*' -mtime +5 -print -delete 2>/dev/null | wc -l)
log "  [OK]   removed $BAK_DELETED script backup(s) (.bak-*) older than 5 days"
# The cron jobs' own logs (~/.dbmedia/logs) are appended forever; keep the
# newest 5000 lines of each (2026-12-09).
TRIMMED=0
for f in "$ROOT"/.dbmedia/logs/*.log; do
    [[ -f "$f" && $(wc -l < "$f") -gt 5000 ]] || continue
    tail -n 5000 "$f" > "$f.tmp" && mv "$f.tmp" "$f" && TRIMMED=$((TRIMMED + 1))
done
log "  [OK]   trimmed $TRIMMED cron log(s) to their last 5000 lines"

# ─── 9b. System-Recovery backup to Nextcloud (WebDAV) ────────────────────────
# Added 2026-07-13 as a scripts-only backup ("Scripts-Backup"); widened
# 2026-07-23 into a full disaster-recovery mirror ("System-Recovery" folder):
# scripts + compose/env files + system config (crontab/fstab/fuse.conf/docker
# daemon.json/sudoers recipe) + a mirror of Claude's memory about this box, so
# a full reinstall can be pointed at one Nextcloud folder to reintegrate
# everything. See ~/.local/bin/nextcloud-system-backup.sh for exact scope
# (deliberately excludes app data — Sonarr/Radarr/Plex/Jellyfin/etc — that's
# a separate, much bigger backup problem). Nextcloud keeps its own version
# history on overwrite, so this doubles as an off-box undo log too.
banner "System-Recovery Backup to Nextcloud"
if [[ -f "$ROOT/.local/bin/nextcloud-system-backup.sh" ]]; then
    bash "$ROOT/.local/bin/nextcloud-system-backup.sh" 2>&1 | tee -a "$LOG"
else
    log "  [SKIP] nextcloud-system-backup.sh not found"
fi

# ─── 10. System updates (distro packages + snap + flatpak + firmware) ────────
if ! $QUICK; then
    banner "System Update ($PKG_MGR)"
    pkg_upgrade 2>&1 | tee -a "$LOG"
    if [[ ${PIPESTATUS[0]} -eq 0 ]]; then
        log "  [OK]   $PKG_MGR upgrade completed"
    else
        warn "  $PKG_MGR upgrade finished with errors — continuing"
    fi
    SECURITY_LEFT=$(pkg_security_count)
    if [[ -n "$SECURITY_LEFT" && "$SECURITY_LEFT" -gt 0 ]]; then
        warn "  [WARN] $SECURITY_LEFT security update(s) still pending after the upgrade (held back or phased)"
    elif [[ -n "$SECURITY_COUNT" && "$SECURITY_COUNT" -gt 0 ]]; then
        log "  [OK]   all $SECURITY_COUNT security update(s) installed"
    fi

    banner "Snap Updates"
    if command -v snap &>/dev/null; then
        if sudo -n snap refresh 2>&1 | tee -a "$LOG"; [[ ${PIPESTATUS[0]} -eq 0 ]]; then
            log "  [OK]   snap refresh completed"
        else
            warn "  snap refresh failed"
        fi
    else
        log "  [SKIP] snap not installed"
    fi

    banner "Flatpak Updates"
    if command -v flatpak &>/dev/null; then
        flatpak update -y 2>&1 | tee -a "$LOG"
        log "  [OK]   flatpak update completed"
    else
        log "  [SKIP] flatpak not installed"
    fi

    banner "Firmware Updates (fwupdmgr)"
    if command -v fwupdmgr &>/dev/null; then
        fwupdmgr refresh 2>&1 | tee -a "$LOG" || true
        if timeout 600 fwupdmgr update -y 2>&1 | tee -a "$LOG"; then
            log "  [OK]   fwupdmgr update completed"
        else
            log "  fwupdmgr finished (no updates, or timed out) — continuing"
        fi
    else
        log "  [SKIP] fwupdmgr not installed"
    fi

    # ─── 10b. Topgrade (Claude Code / Claude Code Plugins / OpenCode) ────────
    # Added 2026-09-03. apt/snap/firmware/docker are already handled above and
    # in the Managed App Auto-Update / Docker Image Updates steps below with
    # their own careful logic (NOPASSWD sudoers, per-container verify+rollback),
    # so those 4 steps are disabled in ~/.config/topgrade.toml to avoid
    # duplicate/conflicting work (topgrade's blind `docker pull` would also
    # 401 on the 2 locally-built images, chrome and caddy). Topgrade here only
    # covers what nothing else does: Claude Code + its plugins, and OpenCode.
    banner "Topgrade (Claude Code / OpenCode)"
    if command -v topgrade &>/dev/null; then
        topgrade -y --notify-end never 2>&1 | tee -a "$LOG"
        log "  [OK]   topgrade completed"
    else
        log "  [SKIP] topgrade not installed"
    fi
else
    log "Skipping system updates (--quick)"
fi

# ─── 11a. Managed app auto-update (pull, verify, auto-rollback) ──────────────
# Added 2026-07-23 after manually updating Radarr to 6.3.0 and hand-verifying
# it. Covers Sonarr/Radarr/Prowlarr/qBittorrent/Overseerr/Jellyseerr/Plex/
# Jellyfin: pulls each image, and ONLY if a new one actually landed, recreates
# the container and verifies it's genuinely healthy (arr health API / HTTP /
# Seerr settings.json / Docker healthcheck depending on the app). A failed
# verification auto-rolls-back to the previous image (+ config backup for the
# small config apps — Plex/Jellyfin configs are 17-18GB, too big to tar every
# run, so those two roll back on image only, backed by their own Docker
# healthcheck). Failures land as WARNINGs in this log — there's no push
# notification wired up, so check the log after a rollback fires.
# These 8 containers are handled here, NOT by the blind pull in step 11 below
# (a later blind `compose pull` would re-fetch the same broken image from the
# registry and silently undo a rollback within the same run).
banner "Managed App Auto-Update"
if ! $QUICK; then
    if [[ -f "$ROOT/.local/bin/media-stack-auto-update.py" ]]; then
        python3 "$ROOT/.local/bin/media-stack-auto-update.py" 2>&1 | tee -a "$LOG"
    else
        log "  [SKIP] media-stack-auto-update.py not found"
    fi
else
    log "  Skipping (--quick)"
fi

# ─── 11. Docker image updates — manual-approval gate (everything else) ───────
# sonarr/radarr/prowlarr/qbittorrent/jellyseerr/overseerr/plex/jellyfin are
# excluded — step 11a above owns those with real verify+rollback.
#
# These remaining containers (immich-*/portainer/tugtainer/watchstate/caddy/
# gluetun/chrome/flaresolverr) used to be blindly pulled AND recreated every
# night with zero review. 2026-09-26: this step now only PULLS and FLAGS —
# docker-update-gate.py's `check` compares the freshly pulled image against
# what's actually running and writes a pending-update marker the dashboard
# shows as an amber bubble, but never recreates a container itself.
# Recreating (or explicitly skipping) an update happens from the dashboard's
# Update/Skip buttons — see status-dashboard-server.py's
# docker_update_apply/docker_update_skip handlers, which call
# `docker-update-gate.py apply|skip <name>`. gluetun's netns-sibling
# recreate-together safety fix (2026-08-09 note above) still applies — it's
# inside docker-update-gate.py's `apply` now, just triggered by a dashboard
# click instead of running unconditionally at 3am.
#
# 2026-11-05, user request: apply them automatically again. `auto` checks,
# then applies each pending update (DB dump before nextcloud-db, image
# rollback + skip if a container doesn't come back). A dashboard Skip still
# holds an image back. qBittorrent's peer check runs after, since a gluetun
# recreate can leave it bound to the dead tunnel.
if ! $QUICK; then
    banner "Docker Image Updates (auto-apply)"
    if [[ -x "$ROOT/.local/bin/docker-update-gate.py" ]]; then
        "$ROOT/.local/bin/docker-update-gate.py" auto 2>&1 | tee -a "$LOG"
        python3 "$ROOT/.local/bin/media-stack-selfheal.py" --qbit-peers 2>&1 | tee -a "$LOG"
    else
        log "  [SKIP] docker-update-gate.py not found"
    fi
else
    log "Skipping Docker updates (--quick)"
fi

banner "Daily Routine complete"
log "Log saved to: $LOG"

# ─── 12. Reboot if an update needs one (2026-11-05, user request) ───────────
# Last thing the routine does, so every step above has finished. Needs the
# NOPASSWD sudoers entry for /usr/bin/systemctl reboot; skipped in --quick.
if ! $QUICK && REBOOT_WHY=$(reboot_needed); then
    log "  [OK]   Rebooting to finish updates ($REBOOT_WHY)"
    sync
    if ! sudo -n /usr/bin/systemctl reboot 2>/dev/null; then
        warn "  [WARN] Reboot required ($REBOOT_WHY) but no passwordless sudo for systemctl reboot"
    fi
fi
