#!/usr/bin/env bash
# Rotate the gluetun VPN exit IP by cycling the tunnel via gluetun's control
# server. This deliberately does NOT restart the gluetun container: seven
# containers share its network namespace (qbittorrent, sonarr, radarr,
# prowlarr, jellyseerr, flaresolverr, chrome) and a container restart orphans
# their netns, forcing a --force-recreate of all of them.
#
# Runs hourly from cron.
# Retries once more in-run if the first cycle fails, and alerts once via
# send-alert.py if the tunnel is still down after that -- debounced with
# $DOWN_FLAG so a prolonged outage sends one "down" mail and one "recovered"
# mail, not one every hour.
#
# With more than one country in gluetun's SERVER_COUNTRIES, each run moves to
# a RANDOM one of them (never the one it is on), set at runtime through
# gluetun's /v1/vpn/settings, then speed-tests the tunnel; a server slower
# than $MIN_MBPS is swapped for another random country, up to $MAX_TRIES
# times. With one country (or if the settings call fails) it is a plain
# reconnect, which gets a random server within SERVER_COUNTRIES.
set -uo pipefail

KEY_FILE="${HOME}/.config/gluetun/rotate.key"
LOG="${HOME}/.local/state/gluetun-rotate.log"
DOWN_FLAG="${HOME}/.local/state/gluetun-vpn-down.flag"
SEND_ALERT="${HOME}/.local/bin/send-alert.py"
CTRL="http://127.0.0.1:8000"
MAX_WAIT=150
MIN_MBPS=40
MAX_TRIES=3
MAX_FAIL_COUNTRIES=5   # countries to try when a connect fails (auth/no IP)
GOOD_FILE="${HOME}/.local/state/gluetun-last-good-country"

# Only one copy at a time (hourly run + 5-minute watchdog).
exec 9>"${HOME}/.local/state/gluetun-rotate.lock"
flock -n 9 || exit 0

# --if-down: watchdog mode (cron every 5 min). Does nothing while the tunnel
# works; otherwise runs the full reconnect below. Some provider servers keep
# answering AUTH_FAILED even with good credentials; without this the tunnel
# could stay down until the next hourly run.
IF_DOWN=0; [ "${1:-}" = "--if-down" ] && IF_DOWN=1

mkdir -p "$(dirname "$LOG")"
# Keep the log bounded (it used to grow without limit).
[ "$(wc -l < "$LOG" 2>/dev/null || echo 0)" -gt 6000 ] && { tail -n 4000 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"; }
log() { printf '%s %s\n' "$(date -Is)" "$*" >> "$LOG"; }

# Recreate/start any missing container FIRST. Otherwise a missing gluetun makes
# this script bail at the "gluetun not running" check below, and nothing heals
# the stack until the nightly routine.
[ "$IF_DOWN" = 1 ] || python3 "${HOME}/.local/bin/media-stack-selfheal.py" --containers >> "$LOG" 2>&1 || true

# 2026-12-09: don't switch the tunnel in the middle of the 3am routine (the
# 03:17 run used to change the VPN while its qBittorrent/arr steps ran). The
# marker holds the routine's PID; a stale one (crashed run) is ignored.
RUNNING="${HOME}/.local/state/daily-routine.running"
if [ -s "$RUNNING" ] && kill -0 "$(cat "$RUNNING")" 2>/dev/null; then
  log "daily routine running - not rotating this hour"
  exit 0
fi

if [ "$IF_DOWN" = 1 ]; then
  docker ps --format '{{.Names}}' | grep -qx gluetun || exit 0  # selfheal's job
  for _ in 1 2; do  # two misses 20 s apart, so one slow lookup is not an outage
    docker exec gluetun wget -qO- --timeout=10 https://api.ipify.org >/dev/null 2>&1 && exit 0
    sleep 20
  done
  log "watchdog: tunnel down, reconnecting"
fi

[ -r "$KEY_FILE" ] || { log "ERROR: no key at $KEY_FILE"; exit 1; }
KEY="$(cat "$KEY_FILE")"

ctrl() { # ctrl <method> <path> [body]
  docker exec gluetun wget -q -O- --method="$1" \
    --header="X-API-Key: ${KEY}" \
    ${3:+--header="Content-Type: application/json" --body-data="$3"} \
    "${CTRL}$2" 2>/dev/null
}

# gluetun's control server reports the public IP only from its own ip-getter
# (PUBLICIP_API=ipinfo,ifconfigco,ip2location,cloudflare). Those providers
# rate-limit the shared Surfshark exit IPs, and when the lookup fails gluetun
# leaves publicip EMPTY until the next successful fetch -- which made every
# rotation abort with "no public IP after 90s" for ~18h a day even though the
# tunnel itself was fine. Fall back to reading the address straight through
# the tunnel, which is what daily-routine.sh does and never fails.
ip_now() {
  local ip
  ip="$(ctrl GET /v1/publicip/ip | sed -n 's/.*"public_ip":"\([^"]*\)".*/\1/p')"
  if [ -z "$ip" ]; then
    ip="$(docker exec gluetun wget -qO- --timeout=10 https://api.ipify.org 2>/dev/null \
          | tr -d '[:space:]')"
    case "$ip" in *[!0-9.]*|"") ip="" ;; esac
  fi
  printf '%s' "$ip"
}

docker ps --format '{{.Names}}' | grep -qx gluetun || { log "ERROR: gluetun not running"; exit 1; }

# The countries to move between: gluetun's own SERVER_COUNTRIES setting.
mapfile -t COUNTRIES < <(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' gluetun \
  | sed -n 's/^SERVER_COUNTRIES=//p' | tr ',' '\n' | sed 's/^ *//; s/ *$//' | grep .)

OLD="$(ip_now)"
log "rotating; current exit ${OLD:-unknown}"

# The exit country: the one this script last set, if exactly one is set;
# otherwise gluetun's own lookup (often rate-limited and out of date).
country_now() {
  local c
  c="$(ctrl GET /v1/vpn/settings | python3 -c '
import json, sys
c = json.load(sys.stdin)["provider"]["server_selection"]["countries"] or []
print(c[0].title() if len(c) == 1 else "")' 2>/dev/null)"
  [ -n "$c" ] || c="$(ctrl GET /v1/publicip/ip | sed -n 's/.*"country":"\([^"]*\)".*/\1/p')"
  printf '%s' "$c"
}

# Two-letter country code of the exit, as Cloudflare sees it.
exit_code() {
  docker exec gluetun wget -qO- --timeout=10 https://www.cloudflare.com/cdn-cgi/trace 2>/dev/null \
    | sed -n 's/^loc=//p'
}

# Point gluetun at one country. The settings come back with the provider
# credentials in them, so they go host -> gluetun over stdin, never on a
# command line, and are not kept anywhere.
set_country() {
  ctrl GET /v1/vpn/settings | python3 -c '
import json, sys
d = json.load(sys.stdin)
d["provider"]["server_selection"]["countries"] = [sys.argv[1].lower()]
print(json.dumps(d))' "$1" | docker exec -i -e KEY="$KEY" -e URL="${CTRL}/v1/vpn/settings" gluetun sh -c '
        umask 077; f=$(mktemp); cat > "$f"
        wget -q -O- --method=PUT --header="X-API-Key: $KEY" \
          --header="Content-Type: application/json" --body-file="$f" "$URL"
        rc=$?; rm -f "$f"; exit $rc' >/dev/null 2>&1
}

# Download speed through the tunnel in Mbit/s (whole number; 0 on failure).
speed_mbps() {
  local t0 t1 bytes=25000000
  t0=$(date +%s.%N)
  timeout 40 docker exec gluetun wget -q -O /dev/null --timeout=30 \
    "https://speed.cloudflare.com/__down?bytes=${bytes}" 2>/dev/null || { echo 0; return; }
  t1=$(date +%s.%N)
  awk -v b=$bytes -v a="$t0" -v z="$t1" 'BEGIN{printf "%d", (b*8/1e6)/(z-a)}'
}

pick_country() { # a random country that is not $1
  local c
  while :; do
    c="${COUNTRIES[RANDOM % ${#COUNTRIES[@]}]}"
    [ "${c,,}" != "${1,,}" ] && { printf '%s' "$c"; return; }
  done
}

cycle() {
  if [ -n "${TARGET:-}" ] && set_country "$TARGET"; then
    : # changing the settings reconnects the tunnel by itself
  else
    ctrl PUT /v1/vpn/status '{"status":"stopped"}' >/dev/null
    sleep 3
    ctrl PUT /v1/vpn/status '{"status":"running"}' >/dev/null
  fi
  sleep 5
  # Wait for the tunnel to come back and hand us an address. A server that
  # answers AUTH_FAILED keeps doing so (gluetun just loops on it), so two of
  # those since this cycle began = give up on it now, not after MAX_WAIT.
  local since; since="$(date -u -d '-10 sec' +%Y-%m-%dT%H:%M:%SZ)"
  for _ in $(seq 1 $((MAX_WAIT / 3))); do
    sleep 3
    NEW="$(ip_now)"
    [ -n "$NEW" ] && return 0
    if [ "$(docker logs --since "$since" gluetun 2>&1 | grep -c AUTH_FAILED)" -ge 2 ]; then
      log "${TARGET:-server}: AUTH_FAILED, giving up on it"
      return 1
    fi
  done
  return 1
}

NEW=""
TARGET=""
if [ "${#COUNTRIES[@]}" -ge 2 ]; then
  OLD_COUNTRY="$(country_now)"
  TARGET="$(pick_country "${OLD_COUNTRY:-none}")"
  log "moving ${OLD_COUNTRY:-?} -> ${TARGET}"
fi
# The exit-IP pool draws from a handful of addresses and some reject auth
# outright while others work fine -- a second cycle often lands on a
# working one within the same hourly run instead of leaving the tunnel down
# for up to an hour.
# On failure move to ANOTHER country each time (retrying the same one tends
# to land on the same rejecting server), then fall back to the last country
# that worked.
if ! cycle; then
  if [ "${#COUNTRIES[@]}" -ge 2 ]; then
    TRIED=("$TARGET")
    for _ in $(seq 2 "$MAX_FAIL_COUNTRIES"); do
      TARGET="$(pick_country "$TARGET")"
      [[ " ${TRIED[*],,} " == *" ${TARGET,,} "* ]] && TARGET="$(pick_country "$TARGET")"
      TRIED+=("$TARGET")
      log "no connection, trying ${TARGET} instead"
      cycle && break
    done
    if [ -z "${NEW:-}" ] && [ -s "$GOOD_FILE" ]; then
      TARGET="$(cat "$GOOD_FILE")"
      log "falling back to last working country ${TARGET}"
      cycle || true
    fi
  else
    log "first cycle got no public IP, retrying once more"
    cycle || true
  fi
fi

if [ -z "${NEW:-}" ]; then
  log "ERROR: no public IP after retrying - tunnel may be down"
  if [ ! -e "$DOWN_FLAG" ]; then
    date -Is > "$DOWN_FLAG"
    if [ -x "$SEND_ALERT" ]; then
      TAIL="$(docker logs --tail 15 gluetun 2>&1)"
      "$SEND_ALERT" "[homelab] gluetun VPN tunnel is down" \
        "gluetun-rotate.sh could not get a public IP through the tunnel after trying several countries. Prowlarr/qBittorrent/Sonarr/Radarr are cut off from the internet until this recovers.

Last known good exit: ${OLD:-unknown}

Last gluetun log lines:
${TAIL}
" >> "$LOG" 2>&1 || true
    fi
  fi
  exit 1
fi

# Fast enough? Otherwise another random country, up to MAX_TRIES in all.
tries=1
MBPS=$(speed_mbps)
while [ "$MBPS" -lt "$MIN_MBPS" ] && [ "$tries" -lt "$MAX_TRIES" ]; do
  log "${TARGET}: ${MBPS} Mbit/s is under ${MIN_MBPS}, trying another country"
  [ -n "$TARGET" ] && TARGET="$(pick_country "$TARGET")"
  tries=$((tries + 1))
  cycle || true
  [ -n "${NEW:-}" ] || break
  MBPS=$(speed_mbps)
done
[ -n "${NEW:-}" ] || { log "ERROR: tunnel lost while looking for a faster server"; exit 1; }
CODE="$(exit_code || true)"
[ -n "$TARGET" ] && printf '%s' "$TARGET" > "$GOOD_FILE"
log "now in ${TARGET:-$(country_now)} (Cloudflare sees ${CODE:-?}), ${MBPS} Mbit/s"
# For the dashboard: where the tunnel actually is (gluetun's own lookup is
# often rate-limited and stays on an old answer).
printf '{"country": "%s", "code": "%s", "mbps": %s, "at": %s}\n' \
  "${TARGET:-$(country_now)}" "${CODE}" "${MBPS:-0}" "$(date +%s)" > "${HOME}/.local/state/gluetun-exit.json"

if [ -e "$DOWN_FLAG" ]; then
  DOWN_SINCE="$(cat "$DOWN_FLAG" 2>/dev/null || echo unknown)"
  rm -f "$DOWN_FLAG"
  if [ -x "$SEND_ALERT" ]; then
    "$SEND_ALERT" "[homelab] gluetun VPN tunnel recovered" \
      "Tunnel is back up, exit ${NEW}. Was down since ${DOWN_SINCE}.
" >> "$LOG" 2>&1 || true
  fi
  log "tunnel recovered (was down since ${DOWN_SINCE}) -> ${NEW}"
elif [ "$NEW" = "$OLD" ]; then
  log "reconnected but got the same exit ${NEW} (provider reassigned it)"
else
  log "rotated ${OLD:-unknown} -> ${NEW}"
  date +%s > "${HOME}/.local/state/gluetun-last-rotate"   # daily-routine skips its own rotation if this is recent
fi

# A tunnel cycle can leave qBittorrent bound to the dead tunnel (DHT 0, every
# torrent stuck in metaDL); the self-heal peer check rebinds it if so.
sleep 30
python3 "${HOME}/.local/bin/media-stack-selfheal.py" --qbit-peers >> "$LOG" 2>&1 || true
# Foreign-dub check: an English film whose imported file turned out to have
# no English audio (release title gave no language hint) is blocklisted,
# deleted and searched again.
python3 "${HOME}/.local/bin/media-stack-selfheal.py" --foreign-dubs >> "$LOG" 2>&1 || true

# Poster badges: "CAM" on cam grabs (removed once Radarr upgrades) + IMDb
# rating star on every movie/series poster (2026-11-16).
python3 "${HOME}/.local/bin/media-stack-selfheal.py" --poster-badges >> "$LOG" 2>&1 || true
