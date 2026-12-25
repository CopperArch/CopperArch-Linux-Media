# Changelog

The project version lives in `VERSION` and is shown in the dashboard's About
panel (click the logo). Versions before 0.10.0 were not numbered; 0.10.0 is
the tenth merged change since the first preview, 0.1.0-pre (September 2026).

The number updates by itself: every change merged to `main` gets the next
patch number from `.github/workflows/bump-version.yml`, which also adds the
change to this file. A pull request that edits `VERSION` itself (for a bigger
jump) is left as it is.

## 0.10.40 - 2026-12-25
- Dashboard: GPU load and CPU, GPU and RAM details; named sensors; every temperature in view

## 0.10.39 - 2026-12-20
- Rename the Seerr container from jellyseerr to seerr (#47)

## 0.10.38 - 2026-12-20
- Self-heal: wake indexers after each hourly VPN rotation (#46)

## 0.10.37 - 2026-12-18
- Dashboard AI panes: fall back to another free model when OpenRouter rate-limits (#45)

## 0.10.36 - 2026-12-17
- Dashboard: lock down the local server, faster collector, quieter alarms (#44)

## 0.10.35 - 2026-12-17
- VPN: fail over to other countries and add a 5-minute tunnel watchdog (#43)

## 0.10.34 - 2026-12-10
- Self-heal: stop false alarms from flaky indexers, slow grabs and stuck imports

## 0.10.33 - 2026-12-09
- Self-heal: delete replaced CAM copies from Radarr's recycle bin

## 0.10.32 - 2026-12-09
- Self-heal: search for better copies of CAM movies every 3 hours

## 0.10.31 - 2026-12-09
- Self-heal: remove imported files with no English audio, block Russian dub groups

## 0.10.30 - 2026-12-09
- Daily routine: quieter logs, no clash with VPN rotation, safer cleanup
- Guided setup in the browser, and an update popup with Update / Skip / Later

## 0.10.29 - 2026-12-04
- Self-heal: comment wording (#42)

## 0.10.28 - 2026-12-04
- Self-heal: re-match films Jellyfin identified as the wrong film, remove stale .nfo files, keep films in their collections (#41)

## 0.10.27 - 2026-12-04
- Self-heal: clear foreign-audio downloads, recover Prowlarr proxy; security check: --accept covers your own account changes; no back-to-back VPN rotations (#40)

## 0.10.26 - 2026-12-03
- Dashboard panes: right-click Copy/Paste menu (#39)

## 0.10.25 - 2026-11-26
- Self-heal: find and replace black Jellyfin posters/episode thumbnails nightly (#38)

## 0.10.24 - 2026-11-20
- English-only: allow explicit English dubs, stop trusting DUAL releases (#37)

## 0.10.23 - 2026-11-16
- Poster badges: season posters get their show's rating; IMDb id fallback from Radarr/Sonarr (#36)

## 0.10.22 - 2026-11-16
- Jellyfin poster badges (CAM + IMDb rating); stop shipping API keys (#35)

## 0.10.21 - 2026-11-16
- qBittorrent peer check: restart DHT on heal, one alert per outage (#34)

## 0.10.20 - 2026-11-15
- Container updates: force the recreate and check the new image is running (#33)

## 0.10.19 - 2026-11-13
- Self-heal: add new English-only patterns to existing custom formats (#32)

## 0.10.18 - 2026-11-13
- Self-heal: port the remaining live fixes (tun0 binding, .exe purge, IMAX trickle, all containers) (#31)

## 0.10.17 - 2026-11-12
- Self-heal: re-login to qBittorrent on 403, longer timeout for dual-audio fallback (#30)

## 0.10.16 - 2026-11-10
- Self-heal: English-dub fallback for foreign-original titles (#29)

## 0.10.15 - 2026-11-10
- Dashboard: "off" really stops the AI pane (#28)

## 0.10.14 - 2026-11-08
- Nightly routine: mount data disks that dropped off, stop what crash-loops without them (#27)

## 0.10.13 - 2026-11-05
- Nightly intrusion & malware check; qBittorrent WebUI LAN-only (#26)

## 0.10.12 - 2026-11-05
- Auto-apply container updates, English-only audio, qBittorrent peer check, reboot when needed (#25)

## 0.10.11 - 2026-10-14
- Arch: ufw comes from the official repos, not the AUR (#24)

## 0.10.10 - 2026-10-14
- Changelog: stop referring to the deleted v0.1.0-pre tag (#23)

## 0.10.9 - 2026-10-14
- Dashboard pane: right-click or middle-click pastes the desktop clipboard (#22)

## 0.10.8 - 2026-10-14
- Nightly security & firewall check, with fixes and updates (#21)

## 0.10.7 - 2026-10-13
- Nightly routine: one script for Ubuntu/Debian, Fedora, Arch and openSUSE (#17)

## 0.10.6 - 2026-10-13
- README: say what it does, list the features, add screenshots (#16)

## 0.10.5 - 2026-10-13
- Dashboard: live host gauges, 10 s collection, open dock starts its pane (#15)

## 0.10.4 - 2026-10-12
- Dashboard: Change VPN provider (#14)

## 0.10.3 - 2026-10-12
- Jellyfin duplicate remover, 'Fastest' VPN button, and a choice of VPN provider (#13)

## 0.10.2 - 2026-10-12
- Rename state dir to ~/.dbmedia; port self-heal and auto-update fixes (#12)

## 0.10.1 - 2026-10-09
- Version number updates automatically on every merge (#11)

## 0.10.0 - 2026-10-09
- Dashboard: the About panel shows the installed project version. The
  installer writes it next to the page and the nightly routine keeps it in
  step with the checkout it was installed from.
- Includes everything merged up to PR #9: free AI tier and prices in pounds,
  fixes for repeating nightly warnings, click a healthy container to see its
  installed version.
