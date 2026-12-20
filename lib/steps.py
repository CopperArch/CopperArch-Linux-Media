"""Install steps, in order. Each step:

    takes (ctx, accept: AcceptFn)  ->  returns (ok: bool, summary: str)

`accept` is supplied by the UI (GUI dialog or CLI y/n): nothing that changes
the system runs without an explicit "accept" from the user, per component.
"""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

from .platform import Platform
from .profile import Profile
from .render import render_file, render_tree, MissingVar
from .util import have, log, run

class Ctx:
    def __init__(self, profile: Profile, plat: Platform, sudo, dry_run=False,
                 repo_root: Path | None = None, update_only=False):
        self.profile = profile
        # update_only: the dashboard's "Update" button (app-update.py) re-renders
        # scripts and the page only — no sudo, and settings files the user may
        # have changed since (VPN name, DuckDNS, alert mail) are left alone.
        self.update_only = update_only
        self.plat = plat
        self.sudo = sudo
        self.dry_run = dry_run
        self.repo = repo_root or Path(__file__).resolve().parent.parent
        self.tpl = self.repo / "templates"

    @property
    def v(self) -> dict:
        return self.profile.render_vars()


# ── 1. system packages ───────────────────────────────────────────────────────
def base_packages(ctx: Ctx) -> list[str]:
    need = ["python3", "git", "curl", "jq", "cron", "htop", "rsync", "unzip"]
    if ctx.profile.use_dashboard:
        # tmux (2026-09-26): agent panes run under it so closing the dashboard's
        # terminal dock detaches instead of killing whatever the pane was doing
        # — see dashboard-pane.sh.
        need += ["tkinter", "xrandr", "tmux"]
    if ctx.profile.use_daily_routine:
        need += ["smartmontools", "ncdu", "pkg-tools", "clamav", "freshclam", "rkhunter"]
        need += ["ffmpeg", "fonts-dejavu"]   # Jellyfin poster badges
    if ctx.profile.use_local_glm:
        need += ["zstd"]     # ollama's install.sh unpacks a .tar.zst
    if ctx.profile.media_pool and "mergerfs" not in ctx.profile.media_pool:
        need += ["mergerfs"]
    return [l for l in need if ctx.plat.pkg_name(l)]


def install_packages(ctx: Ctx, accept) -> tuple[bool, str]:
    pkgs = base_packages(ctx)
    names = [ctx.plat.pkg_name(l) for l in pkgs]
    if not accept("Install system packages?\n  " + ", ".join(names)):
        return False, "packages declined"
    if (ctx.profile.media_pool and "mergerfs" not in ctx.profile.media_pool
            and not ctx.plat.pkg_name("mergerfs") and not have("mergerfs")):
        log("  [SKIP] mergerfs is not in Arch's official repos — install it "
            "from the AUR (e.g. `yay -S mergerfs`) to pool your disks")
    def do(ctx):
        # Always run it: every package manager here skips what is already
        # installed. Skipping the whole step when docker/git/curl existed left
        # machines that already had Docker without tmux, smartmontools and
        # Arch's pacman-contrib (the nightly routine's checkupdates).
        return ctx.plat.install(ctx.sudo, pkgs)
    return _exec_step(ctx, f"install packages: {names}", do)


def install_docker(ctx: Ctx, accept) -> tuple[bool, str]:
    def do(ctx):
        if have("docker") and have("docker-compose"):
            ok, msg = True, "docker + compose already present"
        else:
            ok, msg = ctx.plat.install(ctx.sudo, ["docker", "docker-compose"])
        if ok:
            ctx.plat.service(ctx.sudo, "docker", "enable")
            ctx.plat.service(ctx.sudo, "docker", "start")
            user = ctx.profile.user or os.environ.get("USER") or Path.home().name
            p = ctx.sudo.run(["usermod", "-aG", "docker", user], timeout=30)
            if p.returncode == 0:
                msg += " (user added to docker group — log out/in once)"
        return ok, msg
    return _exec_step(ctx, "install + enable Docker", do)


def _exec_step(ctx: Ctx, desc, fn):
    if ctx.dry_run:
        log(f"  [DRY] {desc}")
        return True, "dry-run"
    try:
        return fn(ctx)
    except MissingVar as e:
        return False, f"missing profile value: {e}"
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"


# ── 2. storage paths ─────────────────────────────────────────────────────────
def check_storage(ctx: Ctx) -> tuple[bool, str]:
    paths = [p for p in [ctx.profile.media_pool, ctx.profile.nextcloud_data,
             *ctx.profile.media_disks] if p]
    missing = [p for p in paths if not Path(p).exists()]
    for p in missing:
        try:
            Path(p).mkdir(parents=True, exist_ok=True)
            log(f"  created empty mount point {p} (mount your disk here)")
        except OSError as e:
            log(f"  could not create {p}: {e}")
    if missing:
        log("  NOTE: create fstab entries yourself, or ask the AI pane for help;")
        log("  the installer deliberately never edits /etc/fstab.")
    return True, f"{len(paths) - len(missing)}/{len(paths)} mounts present"


# ── 3. stacks (compose files + .env) ────────────────────────────────────────
def install_stacks(ctx: Ctx) -> tuple[bool, str]:
    def do(ctx):
        base = Path.home() / "docker"
        done = []
        if ctx.profile.use_media_stack:
            # caddy gets special treatment: domain blocks for domains the
            # user does not have are commented out before rendering.
            tpl = ctx.tpl / "stacks/media-stack/caddy/Caddyfile"
            text = prune_caddy_blocks(tpl.read_text(), ctx.profile)
            dst = base / "media-stack/caddy/Caddyfile"
            dst.parent.mkdir(parents=True, exist_ok=True)
            from .render import render_text
            dst.write_text(render_text(text, ctx.v, str(tpl)))
            dst.chmod(0o644)
            done += [dst]
            done += render_tree(ctx.tpl / "stacks/media-stack",
                                base / "media-stack", ctx.v,
                                skip=("Caddyfile",))
        if ctx.profile.use_vpn_stack:
            done += render_tree(ctx.tpl / "stacks/vpn-stack",
                                base / "vpn-stack", ctx.v)
        # compose .env files from profile secrets
        if ctx.profile.use_media_stack:
            env = build_media_env(ctx.profile)
            write_secret_env(base / "media-stack/.env", env)
        if ctx.profile.use_vpn_stack:
            env = build_vpn_env(ctx.profile)
            write_secret_env(base / "vpn-stack/.env", env)
            write_vpn_extras(ctx.profile, base / "vpn-stack")
        return True, f"rendered {len(done) + 2} files under {base}"
    return _exec_step(ctx, "render docker stacks", do)


def prune_caddy_blocks(text: str, p: Profile) -> str:
    """Comment out domain blocks the user has no domain for, so caddy starts.

    Runs on the TEMPLATE text (before rendering) so unrendered placeholders
    identify the blocks unambiguously; braces are counted so nested tls{}
    blocks stay inside the commented region."""
    out, drop, depth = [], False, 0
    for line in text.splitlines():
        s = line.strip()
        if not drop:
            trigger = ((not p.nextcloud_domain
                        and "http://{{NEXTCLOUD_DOMAIN}}" in line)
                       or (not p.duckdns_domains
                           and s.startswith("{{DUCKDNS_DOMAIN_")))
            if trigger:
                drop = True
                depth = 0
        if drop:
            depth += line.count("{") - line.count("}")
            out.append("# " + line if line else "#")
            if depth <= 0:
                drop = False
            continue
        out.append(line)
    return "\n".join(out) + "\n"


def build_media_env(p: Profile) -> dict:
    return {
        "NEXTCLOUD_DB_ROOT_PASSWORD": p.nc_db_password,
        "NEXTCLOUD_DB_PASSWORD": p.nc_db_password,
        "REDIS_PASSWORD": p.nc_db_password,
        "NEXTCLOUD_ADMIN_USER": "admin",
        "NEXTCLOUD_ADMIN_PASSWORD": p.nc_admin_password,
        "NEXTCLOUD_TRUSTED_DOMAINS": f"localhost {p.lan_ip.rsplit('.',1)[0]}.*",
        "IMMICH_DB_PASSWORD": p.immich_db_password,
        "IMMICH_DOMAIN": p.immich_domain,
        "UPLOAD_LOCATION": f"{p.nextcloud_data}/immich",
        "PLEX_CLAIM": p.plex_claim,
        "HOST_IP": p.host_ip or p.lan_ip,
        "TUGTAINER_AGENT_SECRET": p.tugtainer_secret,
        "DUCKDNS_TOKEN": p.duckdns_token,
    }


def build_vpn_env(p: Profile) -> dict:
    vtype = (p.vpn_type or "openvpn").strip().lower()
    env = {
        "VPN_SERVICE_PROVIDER": (p.vpn_provider or "").strip().lower(),
        "VPN_TYPE": vtype,
    }
    if vtype == "wireguard":
        env.update({"WIREGUARD_PRIVATE_KEY": p.vpn_wg_private_key,
                    "WIREGUARD_ADDRESSES": p.vpn_wg_addresses,
                    "WIREGUARD_PRESHARED_KEY": p.vpn_wg_preshared_key})
        if p.vpn_is_custom:
            env.update({"WIREGUARD_PUBLIC_KEY": p.vpn_wg_public_key,
                        "WIREGUARD_ENDPOINT_IP": p.vpn_wg_endpoint_ip,
                        "WIREGUARD_ENDPOINT_PORT": p.vpn_wg_endpoint_port})
    else:
        env.update({"OPENVPN_USER": p.vpn_user, "OPENVPN_PASSWORD": p.vpn_password})
        if p.vpn_is_custom:
            # the .ovpn itself is copied to vpn-stack/gluetun-custom/ by
            # render_stacks and mounted read-only at this path
            env["OPENVPN_CUSTOM_CONFIG"] = "/gluetun/custom/custom.ovpn"
    if not p.vpn_is_custom:
        # a custom server is one fixed endpoint — gluetun rejects server filters
        env["SERVER_COUNTRIES"] = p.vpn_server_countries
    env.update({"QBT_USER": p.qbit_user, "QBT_PASS": p.qbit_password,
                "VNC_PW": p.vnc_pw})
    return env


def rotate_key() -> str:
    """API key the dashboard/cron use on gluetun's control server."""
    gdir = Path.home() / ".config/gluetun"
    gdir.mkdir(parents=True, exist_ok=True)
    key = gdir / "rotate.key"
    if not key.exists():
        import secrets as _s
        key.write_text(_s.token_hex(16))
        key.chmod(0o600)
    return key.read_text().strip()


def write_vpn_extras(p: Profile, vpn_dir: Path) -> None:
    """Files gluetun bind-mounts: control-server auth + a custom .ovpn."""
    auth = vpn_dir / "gluetun-auth"
    auth.mkdir(parents=True, exist_ok=True)
    cfg = auth / "config.toml"
    cfg.write_text('[[roles]]\nname = "rotator"\n'
                   'routes = ["GET /v1/publicip/ip", "GET /v1/vpn/status", '
                   '"PUT /v1/vpn/status", "GET /v1/vpn/settings", "PUT /v1/vpn/settings"]\n'
                   f'auth = "apikey"\napikey = "{rotate_key()}"\n')
    cfg.chmod(0o600)
    custom = vpn_dir / "gluetun-custom"
    custom.mkdir(parents=True, exist_ok=True)
    if p.vpn_is_custom and (p.vpn_type or "").lower() != "wireguard" and p.vpn_openvpn_config:
        import shutil
        dst = custom / "custom.ovpn"
        shutil.copyfile(Path(p.vpn_openvpn_config).expanduser(), dst)
        dst.chmod(0o600)


def write_secret_env(path: Path, env: dict) -> None:
    """Write KEY=value lines (chmod 600). Keys already in the file that this
    call has no value for are kept, so a re-install or update never wipes a
    key added later (e.g. PROWLARR_KEY, filled in after Prowlarr's first run)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    merged = {}
    if path.exists():
        for line in path.read_text().splitlines():
            k, sep, v = line.partition("=")
            if sep and k.strip() and not k.lstrip().startswith("#"):
                merged[k.strip()] = v
    merged.update({k: v for k, v in env.items() if v})
    lines = [f"{k}={v}" for k, v in merged.items() if v]
    path.write_text("\n".join(lines) + "\n")
    path.chmod(0o600)


# ── 4. local scripts + units + dashboard page ───────────────────────────────
def _exact_sudo_rules(text: str) -> str:
    """sudo-rs (Ubuntu's sudo since 25.10) refuses wildcards in command
    arguments, and visudo then rejects the whole file. Write those rules out
    exactly: one smartctl line per disk present, one mount line per /mnt
    mountpoint in /etc/fstab, and the journal cleanup with the retention the
    routine actually uses. USB disks are left out (the
    routine does not check them unless asked to), and the characters sudoers
    treats as syntax are escaped."""
    disks = sorted(str(d) for d in Path("/dev/disk/by-id").glob("*")
                   if d.name.startswith(("ata-", "nvme-", "scsi-"))
                   and "-part" not in d.name and not d.name.startswith("nvme-eui."))
    # The data mountpoints the routine may mount again (/mnt/* in fstab).
    try:
        fstab = Path("/etc/fstab").read_text().splitlines()
    except OSError:
        fstab = []
    mounts = sorted({f[1] for f in (l.split() for l in fstab)
                     if len(f) > 1 and not f[0].startswith("#")
                     and f[1].startswith("/mnt/")})
    out = []
    for line in text.splitlines():
        if "smartctl -H -A /dev/disk/by-id/*" in line:
            out += [line.replace("/dev/disk/by-id/*",
                                 re.sub(r"([\\:,=])", r"\\\1", d)) for d in disks]
        elif "--vacuum-time=*" in line:
            out.append(line.replace("--vacuum-time=*", "--vacuum-time=14d"))
        elif line.endswith("/usr/bin/mount /mnt/*"):
            out += [line[:-len("/mnt/*")] + re.sub(r"([\\:,=])", r"\\\1", m)
                    for m in mounts]
        else:
            out.append(line)
    return "\n".join(out) + "\n"


def migrate_seerr_name(ctx: Ctx) -> str | None:
    """Seerr's container used to be called jellyseerr (Seerr replaced Jellyseerr and Overseerr).
    Renames an existing install in place: the service in the user's own vpn-stack compose file,
    the VPN sibling list the dashboard uses, and the container itself. The data volume keeps its
    old name (jellyseerr_config), so every setting and request stays. Safe to run any number of
    times; does nothing on a new install."""
    if not ctx.profile.use_vpn_stack or ctx.dry_run:
        return None
    vpn = Path.home() / "docker/vpn-stack"
    comp = vpn / "docker-compose.yml"
    did = []
    if comp.exists():
        s = comp.read_text()
        if re.search(r"(?m)^  jellyseerr:[ \t]*$", s):
            shutil.copy2(comp, comp.with_name("docker-compose.yml.before-seerr-rename"))
            s = re.sub(r"(?m)^  jellyseerr:[ \t]*$", "  seerr:   # was named jellyseerr", s)
            s = re.sub(r"(?m)^([ \t]+container_name:[ \t]*)jellyseerr[ \t]*$", r"\1seerr", s)
            comp.write_text(s)
            did.append("compose service")
    ng = Path.home() / ".config/status-dashboard/netns-group.json"
    if ng.exists() and '"jellyseerr"' in ng.read_text():
        ng.write_text(ng.read_text().replace('"jellyseerr"', '"seerr"'))
        did.append("VPN sibling list")
    if run(["docker", "inspect", "jellyseerr"], quiet=True).returncode == 0 \
            and comp.exists() and re.search(r"(?m)^  seerr:", comp.read_text()):
        run(["docker", "rm", "-f", "jellyseerr"], timeout=120)     # the volume (and so the data) stays
        gl = run(["docker", "inspect", "-f", "{{.State.Running}}", "gluetun"], quiet=True)
        if gl.returncode == 0 and gl.stdout.strip() == "true":
            up = run(["docker", "compose", "up", "-d", "--no-deps", "seerr"], cwd=vpn, timeout=1800)
            did.append("container" + ("" if up.returncode == 0 else f" (start failed rc={up.returncode})"))
        else:
            did.append("container (starts with the VPN stack)")
    if did:
        log("  Seerr: renamed from jellyseerr (" + ", ".join(did) + ")")
    return ", ".join(did) or None


def install_scripts(ctx: Ctx) -> tuple[bool, str]:
    def do(ctx):
        # State dir was ~/.hermes before 0.10.2 — carry an existing one over
        # so keys, logs and update state survive the rename.
        old_state, new_state = Path.home() / ".hermes", Path.home() / ".dbmedia"
        if old_state.is_dir() and not new_state.exists():
            old_state.rename(new_state)
        bin_dir = Path.home() / ".local/bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        n = 0
        for f in sorted((ctx.tpl).glob("*.py")) + sorted(ctx.tpl.glob("*.sh")):
            render_file(f, bin_dir / f.name, ctx.v, 0o755)
            n += 1
        # dashboard assets
        share = Path.home() / ".local/share/status-dashboard"
        share.mkdir(parents=True, exist_ok=True)
        render_file(ctx.tpl / "index.html", share / "index.html", ctx.v, 0o644)
        # conf dir: media-keys.env + netns-group.json
        conf = Path.home() / ".config/status-dashboard"
        conf.mkdir(parents=True, exist_ok=True)
        # Project version for the dashboard's About panel, plus where this
        # checkout lives so the nightly status-dashboard-install.sh can follow
        # its VERSION after a `git pull`.
        version_file = ctx.repo / "VERSION"
        if version_file.exists():
            (share / "VERSION").write_text(version_file.read_text())
            (conf / "source-repo").write_text(str(ctx.repo) + "\n")
        keys = {
            "PROWLARR_KEY": "", "QBIT_PASS": ctx.profile.qbit_password,
            "DEEPSEEK_API_KEY": ctx.profile.openrouter_api_key,
            "DEEPSEEK_BASE_URL": "https://openrouter.ai/api/v1",
        }
        write_secret_env(conf / "media-keys.env", keys)
        netns = conf / "netns-group.json"
        if not netns.exists():
            netns.write_text('{\n  "hub": "gluetun",\n  "siblings": ["qbittorrent",'
                             '"prowlarr", "radarr", "sonarr", "flaresolverr", '
                             '"chrome", "seerr"]\n}\n')
            netns.chmod(0o600)
        # Keep the answers for the dashboard's Update button and for
        # re-running setup (chmod 600 in a 700 folder; the passwords in it
        # are also in the stacks' .env files).
        if not ctx.update_only:
            pdir = Path.home() / ".config/copperarch-media"
            pdir.mkdir(parents=True, exist_ok=True)
            pdir.chmod(0o700)
            ctx.profile.save(pdir / "setup-profile.yaml")
        keep = lambda f: ctx.update_only and f.exists()   # noqa: E731
        # duckdns
        if ctx.profile.use_duckdns and not keep(Path.home() / ".config/duckdns/duckdns.env"):
            ddir = Path.home() / ".config/duckdns"
            ddir.mkdir(parents=True, exist_ok=True)
            write_secret_env(ddir / "duckdns.env", {
                "DUCKDNS_DOMAINS": ctx.profile.duckdns_domains,
                "DUCKDNS_TOKEN": ctx.profile.duckdns_token})
        # alerts
        if ctx.profile.use_alerts and ctx.profile.smtp_host \
                and not keep(Path.home() / ".dbmedia/alert-email.conf"):
            hdir = Path.home() / ".dbmedia"
            hdir.mkdir(parents=True, exist_ok=True)
            write_secret_env(hdir / "alert-email.conf", {
                "SMTP_HOST": ctx.profile.smtp_host,
                "SMTP_PORT": ctx.profile.smtp_port,
                "SMTP_USER": ctx.profile.smtp_user,
                "SMTP_PASS": ctx.profile.smtp_pass,
                "MAIL_FROM": ctx.profile.mail_from or ctx.profile.smtp_user,
                "MAIL_TO": ctx.profile.mail_to})
        # gluetun rotate key
        if ctx.profile.use_vpn_stack:
            rotate_key()
            # name of the active VPN, shown on the dashboard's VPN card
            if not keep(conf / "vpn-name"):
                (conf / "vpn-name").write_text(ctx.profile.vpn_label + "\n")
        renamed = migrate_seerr_name(ctx)   # the updated scripts call it seerr
        if ctx.update_only:
            return True, (f"{n} scripts + dashboard page updated (system settings "
                          "unchanged — run setup again to apply those)"
                          + ("; Seerr container renamed from jellyseerr" if renamed else ""))
        # docker-log-clean (root-owned helper) + routine sudo rules
        etc = ctx.tpl / "etc"
        if (etc / "docker-log-clean.sh").exists():
            ctx.sudo.run(["install", "-o", "root", "-g", "root", "-m", "0755",
                          etc / "docker-log-clean.sh",
                          "/usr/local/sbin/docker-log-clean.sh"], timeout=30)
            ctx.sudo.run(["install", "-o", "root", "-g", "root", "-m", "0440",
                          etc / "docker-log-clean.sudoers",
                          "/etc/sudoers.d/docker-log-clean"], timeout=30)
        # One rules file per package-manager family: the routine's update
        # step runs apt-get, dnf, pacman or zypper depending on the distro.
        rules = etc / ("daily-routine.sudoers" if ctx.plat.family == "apt"
                       else f"daily-routine.sudoers.{ctx.plat.family}")
        if rules.exists():
            tmp = Path("/tmp/daily-routine.sudoers.rendered")
            render_file(rules, tmp, ctx.v, 0o644)
            tmp.write_text(_exact_sudo_rules(tmp.read_text()))
            # A sudoers file with a mistake in it locks sudo for everyone,
            # so it is checked before it goes anywhere near /etc.
            if run(["visudo", "-cf", str(tmp)], quiet=True).returncode == 0:
                ctx.sudo.run(["install", "-o", "root", "-g", "root", "-m", "0440",
                              tmp, "/etc/sudoers.d/daily-routine"], timeout=30)
            else:
                log(f"  ! {rules.name} did not pass visudo -c; not installed")
            tmp.unlink()
        # Malware/rootkit scanners for intrusion-check.py: virus definitions
        # kept current by freshclam, and rkhunter's file database recorded now
        # (on a fresh, clean install) so later changes stand out.
        if ctx.profile.use_daily_routine:
            ctx.sudo.run(["systemctl", "enable", "--now", "clamav-freshclam"],
                         timeout=120)
            if Path("/usr/bin/rkhunter").exists():
                ctx.sudo.run(["rkhunter", "--propupd", "--nocolors"], timeout=600)
        # Power tile: a root service publishes averaged watts from the CPU's
        # RAPL counters (root-only by design) and any GPU energy sensor.
        # Only where such a sensor exists — otherwise the tile stays hidden.
        has_power = Path("/sys/class/powercap/intel-rapl:0").exists() or any(
            Path("/sys/class/hwmon").glob("hwmon*/energy*_input"))
        if ctx.profile.use_dashboard and has_power:
            ctx.sudo.run(["bash", str(bin_dir / "power-sampler-install.sh")],
                         timeout=60)
        # ttyd (dashboard terminal pane) — static binary from templates/bin
        ttyd = ctx.tpl / "bin/ttyd"
        if ctx.profile.use_dashboard and ttyd.exists() and ctx.plat.arch == "x86_64":
            dst = Path.home() / ".local/bin/ttyd"
            shutil.copyfile(ttyd, dst)
            dst.chmod(0o755)
        elif ctx.profile.use_dashboard and ctx.plat.arch != "x86_64":
            log("  [SKIP] ttyd binary is x86_64-only — terminal pane disabled "
                "on this architecture (dashboard still works)")
        return True, f"{n} scripts + dashboard page installed"
    return _exec_step(ctx, "install local scripts", do)


def install_units(ctx: Ctx) -> tuple[bool, str]:
    def do(ctx):
        udir = Path.home() / ".config/systemd/user"
        udir.mkdir(parents=True, exist_ok=True)
        # the dashboard's own idempotent installer owns the 5 units
        if ctx.profile.use_dashboard:
            p = run(["bash", str(Path.home() / ".local/bin/status-dashboard-install.sh")],
                    timeout=120)
            if p.returncode != 0:
                return False, f"status-dashboard-install.sh rc={p.returncode}"
        # post-reboot one-shot (armed on demand, not at install time)
        if ctx.profile.use_post_reboot_check:
            src = ctx.tpl / "units/post-reboot-check.service"
            render_file(src, udir / src.name, ctx.v, 0o644)
        return True, "user units installed"
    return _exec_step(ctx, "install systemd user units", do)


def cron_expr(frequency: str, time_str: str) -> str:
    """Turn a (frequency, HH:MM) pair into a 5-field cron expression. Shared
    logic with the dashboard's own live schedule-change endpoint (status-
    dashboard-server.py duplicates this -- that script is deployed standalone
    with no import path back into lib/)."""
    try:
        hh, mm = time_str.split(":")
        hh, mm = int(hh) % 24, int(mm) % 60
    except (ValueError, AttributeError):
        hh, mm = 3, 0
    if frequency == "weekly":
        return f"{mm} {hh} * * 0"      # every Sunday
    if frequency == "monthly":
        return f"{mm} {hh} 1 * *"      # 1st of every month
    if frequency == "yearly":
        return f"{mm} {hh} 1 1 *"      # Jan 1st
    return f"{mm} {hh} * * *"          # daily (also the fallback for a bad value)


def install_cron(ctx: Ctx) -> tuple[bool, str]:
    def do(ctx):
        entries = []
        if ctx.profile.use_daily_routine:
            expr = cron_expr(ctx.profile.daily_routine_frequency, ctx.profile.daily_routine_time)
            entries.append(f"{expr} " + str(Path.home() / ".local/bin/daily-routine.sh"))
        if ctx.profile.use_duckdns:
            entries.append("*/5 * * * * " + str(Path.home() / ".local/bin/duckdns-update.sh"))
        if ctx.profile.use_wastebins:
            entries.append("0 * * * * " + str(Path.home() / ".local/bin/empty-wastebins.sh"))
        if ctx.profile.use_vpn_stack and ctx.profile.vpn_rotate_hourly:
            entries.append("17 * * * * " + str(Path.home() / ".local/bin/gluetun-rotate.sh"))
            if ctx.profile.use_media_stack:
                # 5 min after each rotation: wake any indexer the rotation put
                # into Prowlarr's day-long failure backoff (cheap when none are)
                logs = Path.home() / ".dbmedia/logs"
                entries.append(f"22 * * * * mkdir -p {logs} && "
                               + str(Path.home() / ".local/bin/media-stack-selfheal.py")
                               + f" --indexers >> {logs}/indexer-heal.log 2>&1")
        if ctx.profile.use_vpn_stack:
            # Watchdog: reconnects (via another country) within 5 minutes
            # if the tunnel drops; does nothing while it is up.
            entries.append("*/5 * * * * " + str(Path.home() / ".local/bin/gluetun-rotate.sh") + " --if-down")
        if entries and not ctx.plat.crontab_user(entries):
            return False, "crontab update failed"
        note = ""
        if entries and not ctx.plat.enable_now(
                ctx.sudo, ctx.plat.CRON_UNIT[ctx.plat.family]):
            note = "; could not start the cron service, so nothing will run on schedule"
        if ctx.profile.use_daily_routine:
            # best effort: smartd refuses to start where no disk speaks SMART
            # (a virtual machine), and that is not a failed install
            ctx.plat.enable_now(ctx.sudo, ctx.plat.SMARTD_UNIT[ctx.plat.family])
        return not note, f"{len(entries)} cron entries{note}"
    return _exec_step(ctx, "install cron entries", do)


# ── 5. bring the stacks up ───────────────────────────────────────────────────
def start_stacks(ctx: Ctx, accept) -> tuple[bool, str]:
    def ask(ctx):
        return accept("Pull images and start the docker stacks now?\n"
                      "(first pull can take a long time)")
    if ctx.dry_run:
        log("  [DRY] docker compose up")
        return True, "dry-run"
    if not ask(ctx):
        return True, "stacks left stopped (start later with: docker compose up -d)"
    results = []
    base = Path.home() / "docker"
    if ctx.profile.use_media_stack:
        p = run(["docker", "compose", "up", "-d", "--build"],
                cwd=base / "media-stack", timeout=7200)
        results.append(f"media-stack rc={p.returncode}")
    if ctx.profile.use_vpn_stack:
        vpn = base / "vpn-stack"
        migrate_seerr_name(ctx)   # an old jellyseerr container would block seerr's port
        run(["docker", "compose", "build", "chrome"], cwd=vpn, timeout=3600)
        p = run(["docker", "compose", "up", "-d"], cwd=vpn, timeout=3600)
        results.append(f"vpn-stack rc={p.returncode}")
    ok = all(rc == "0" for rc in results) if results else True
    return ok, ", ".join(results)


# ── 5b. local AI (GLM via Ollama) — opt-in only ──────────────────────────────
# Official sources only: ollama.com's installer and its model library (which
# mirrors zai-org's weights). "Free GLM-5.x installer" repos on GitHub are
# malware lures — never wire one in here.
GLM_BIG, GLM_SMALL = "glm-4.7-flash", "glm4:9b"   # 19 GB / 5.5 GB downloads
GLM_BIG_MIN_RAM_GB = 24


def _ram_gb() -> float:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) / 1024 / 1024
    except OSError:
        pass
    return 0.0


def pick_glm_model(profile: Profile) -> str:
    if profile.glm_model and profile.glm_model != "auto":
        return profile.glm_model
    return GLM_BIG if _ram_gb() >= GLM_BIG_MIN_RAM_GB else GLM_SMALL


OLLAMA_UNIT = """[Unit]
Description=Ollama local LLM server (user service)
After=network-online.target

[Service]
ExecStart={bin} serve
Environment=OLLAMA_MODELS={models}
Environment=OLLAMA_HOST=127.0.0.1:11434
Environment=OLLAMA_KEEP_ALIVE=10m
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
"""


def install_local_ai(ctx: Ctx, accept) -> tuple[bool, str]:
    if not ctx.profile.use_local_glm:
        return True, "not selected"
    model = pick_glm_model(ctx.profile)
    size = {GLM_BIG: "19 GB", GLM_SMALL: "5.5 GB"}.get(model, "size unknown")
    if not accept(f"Install Ollama and download GLM model '{model}' ({size}, "
                  f"{_ram_gb():.0f} GB RAM detected)?"):
        return True, "declined"

    def do(ctx):
        import tempfile
        from urllib.request import urlopen
        home = Path.home()
        # 1. ollama binary via the official installer (handles CUDA/ROCm)
        if not have("ollama"):
            with urlopen("https://ollama.com/install.sh", timeout=60) as r:
                script = r.read()
            with tempfile.NamedTemporaryFile("wb", suffix=".sh", delete=False) as f:
                f.write(script)
            p = ctx.sudo.run(["sh", f.name], timeout=1800)
            os.unlink(f.name)
            if p.returncode != 0 or not have("ollama"):
                return False, f"ollama install.sh rc={p.returncode}"
        # The official script enables a *system* unit; we run a loopback-only
        # user unit instead (same as dashboard-pane.sh/ollama-model-update.sh
        # expect), so the two must not fight over :11434.
        ctx.sudo.run(["systemctl", "disable", "--now", "ollama.service"],
                     timeout=60, quiet=True)
        # 2. models on the media pool when there is one, never the root disk
        pool = Path(ctx.profile.media_pool or "")
        models = pool / "ollama-models" if pool.is_dir() else home / ".ollama/models"
        if not models.exists():
            try:
                models.mkdir(parents=True)
            except PermissionError:
                user = ctx.profile.user or os.environ.get("USER") or home.name
                ctx.sudo.run(["install", "-d", "-o", user, "-g", user, models],
                             timeout=30)
        free_gb = shutil.disk_usage(models).free / 1e9
        if free_gb < 30:
            return False, f"only {free_gb:.0f} GB free at {models} — not pulling"
        # 3. user unit
        udir = home / ".config/systemd/user"
        udir.mkdir(parents=True, exist_ok=True)
        (udir / "ollama.service").write_text(
            OLLAMA_UNIT.format(bin=shutil.which("ollama"), models=models))
        run(["systemctl", "--user", "daemon-reload"], timeout=30)
        run(["systemctl", "--user", "enable", "--now", "ollama.service"], timeout=60)
        env = dict(os.environ, OLLAMA_HOST="127.0.0.1:11434")
        import subprocess, time
        for _ in range(30):
            if subprocess.run(["ollama", "list"], env=env, capture_output=True
                              ).returncode == 0:
                break
            time.sleep(2)
        # 4. pull (resumable; re-running the installer continues a broken pull)
        log(f"  downloading {model} — {size}, this can take a while")
        p = subprocess.run(["ollama", "pull", model], env=env,
                           capture_output=True, text=True, timeout=6 * 3600)
        if p.returncode != 0:
            return False, f"ollama pull {model} failed: {p.stderr.strip()[-200:]}"
        # 5. tell the dashboard which model to show (its GLM panes stay
        # hidden on machines without this file)
        conf = home / ".config/status-dashboard"
        conf.mkdir(parents=True, exist_ok=True)
        (conf / "local-ai.env").write_text(
            f"GLM_MODEL={model}\nGLM_KEEPALIVE=10m\n")
        return True, f"ollama + {model} installed (models in {models})"
    return _exec_step(ctx, f"install ollama + pull {model}", do)


# ── 6. verify ────────────────────────────────────────────────────────────────
def verify(ctx: Ctx) -> tuple[bool, str]:
    checks = []
    if have("docker") or shutil.which("docker"):
        p = run(["docker", "ps", "--format", "{{.Names}}"], quiet=True, timeout=30)
        if p.returncode == 0:
            checks.append(f"docker: {len(p.stdout.split())} containers running")
        else:
            checks.append("docker daemon unreachable")
    if ctx.profile.use_dashboard:
        p = run(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
                 "http://127.0.0.1:8099/index.html"], quiet=True, timeout=15)
        checks.append(f"dashboard: HTTP {p.stdout.strip() or '??'}")
    p = run(["systemctl", "--user", "is-active",
             "status-dashboard-server.service"], quiet=True)
    if ctx.profile.use_dashboard:
        checks.append(f"dashboard service: {p.stdout.strip() or '?'}")
    for line in checks:
        log(f"  {line}")
    return True, "; ".join(checks)


# ── 6. verify ────────────────────────────────────────────────────────────────


def run_all(ctx: Ctx, accept, accept_steps: dict[str, bool]) -> list[tuple[str, bool, str]]:
    """Execute each step. accept_steps maps step name -> user opted in."""
    from .util import log
    results = []
    order = [
        ("System packages", lambda: install_packages(ctx, accept)),
        ("Docker engine",   lambda: install_docker(ctx, accept)),
        ("Storage paths",   lambda: check_storage(ctx)),
        ("Docker stacks",   lambda: install_stacks(ctx)),
        ("Local scripts",   lambda: install_scripts(ctx)),
        ("Systemd units",   lambda: install_units(ctx)),
        ("Cron jobs",       lambda: install_cron(ctx)),
        ("Local AI (GLM)",  lambda: install_local_ai(ctx, accept)),
        ("Start containers", lambda: start_stacks(ctx, accept)),
        ("Verify",          lambda: verify(ctx)),
    ]
    for name, fn in order:
        log(f"\n== {name} ==")
        if not accept_steps.get(name, True):
            log("  [SKIP] not selected")
            results.append((name, True, "skipped by user"))
            continue
        if name not in ("Verify",) and name not in ("Storage paths",):
            ctx.sudo.keepalive()
        try:
            ok, msg = fn()
        except Exception as e:  # noqa: BLE001
            ok, msg = False, f"{type(e).__name__}: {e}"
        results.append((name, ok, msg))
        log(f"  -> {'OK' if ok else 'FAILED'}: {msg}")
    return results
