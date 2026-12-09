#!/bin/bash
# duckdns-update.sh — every 5 min from cron: point DUCKDNS_DOMAINS at this
# box's public IP. Logs only failures (it used to log 2 lines every run
# and grew without limit), keeps the log to 500 lines, and retries once
# because DuckDNS answers 502 now and then.
set -uo pipefail
source "$HOME/.config/duckdns/duckdns.env"
LOG="$HOME/.config/duckdns/duckdns.log"

for try in 1 2; do
    r=$(curl -s --max-time 20 "https://www.duckdns.org/update?domains=${DUCKDNS_DOMAINS}&token=${DUCKDNS_TOKEN}&ip=")
    [[ "$r" == OK* ]] && break
    [[ $try == 1 ]] && sleep 15
done

if [[ "$r" != OK* ]]; then
    echo "$(date -Iseconds) FAIL: $(grep -oE '<title>[^<]*' <<<"$r" | sed 's/<title>//' || true)${r:0:40}" >> "$LOG"
    tail -n 500 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"
    exit 1
fi
