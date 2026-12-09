#!/usr/bin/env python3
"""app-update.py — offer project updates from GitHub; never apply them unasked.

    app-update.py check   # fetch, compare, write the dashboard's app-update.json
    app-update.py apply   # bring the checkout up to date and re-apply the scripts
    app-update.py skip    # hide the offered version (a newer one is offered again)

The checkout the installer ran from is recorded in
~/.config/status-dashboard/source-repo. `check` only FETCHES (nothing on the
machine changes); the dashboard then shows a popup with what the new version
adds (from CHANGELOG.md) and Update / Skip / Later buttons. `apply` pulls (fast-
forward only) and re-renders the scripts and dashboard with the answers saved
at install (~/.config/copperarch-media/setup-profile.yaml). Changes that need
the system itself touched (services, sudo rules, the app stacks) are flagged
in the popup: running ./setup.sh again applies those, with the saved answers.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HOME = Path.home()
CONF = HOME / ".config/status-dashboard"
SHARE = HOME / ".local/share/status-dashboard"
STATE = SHARE / "app-update.json"
SKIP = CONF / "app-update-skip"
PROFILE = HOME / ".config/copperarch-media/setup-profile.yaml"
# Paths whose changes can't be applied without sudo or touching running apps.
SYSTEM_PATHS = ["templates/etc", "templates/units", "templates/stacks", "templates/bin"]


def repo() -> Path | None:
    try:
        p = Path(CONF.joinpath("source-repo").read_text().strip())
    except OSError:
        return None
    return p if (p / ".git").is_dir() else None


def git(r: Path, *args, timeout=60) -> tuple[int, str]:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    try:
        p = subprocess.run(["git", "-C", str(r), *args], capture_output=True,
                           text=True, timeout=timeout, env=env)
        return p.returncode, (p.stdout + p.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def vtuple(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3]) or (0,)


def installed_version() -> str:
    try:
        return (SHARE / "VERSION").read_text().strip()
    except OSError:
        return "0"


def changes_since(changelog: str, current: str) -> list[dict]:
    """CHANGELOG.md sections ('## 0.10.29 - 2026-12-04' + '- item' lines) newer than current."""
    out, cur = [], None
    for line in changelog.splitlines():
        m = re.match(r"##\s+(\d+\.\d+\.\d+)\s*(?:-\s*(\S+))?", line)
        if m:
            cur = {"version": m.group(1), "date": m.group(2) or "", "items": []}
            if vtuple(cur["version"]) > vtuple(current):
                out.append(cur)
            else:
                cur = None
            continue
        if cur is not None and line.startswith("- "):
            # drop the PR number: it means nothing to the person updating
            cur["items"].append(re.sub(r"\s*\(#\d+\)\s*$", "", line[2:].strip()))
    return out


def write_state(d: dict) -> None:
    SHARE.mkdir(parents=True, exist_ok=True)
    d["checked"] = int(time.time())
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1))
    tmp.replace(STATE)


def upstream(r: Path) -> str:
    rc, out = git(r, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    return out if rc == 0 and out else "origin/main"


def check() -> int:
    r = repo()
    current = installed_version()
    if not r:
        write_state({"available": False, "current": current,
                     "note": "No installer checkout recorded — updates can't be checked."})
        print("no source checkout recorded; nothing to check")
        return 0
    rc, out = git(r, "fetch", "-q", "origin")
    if rc != 0:
        print(f"fetch failed: {out}")
        return 1        # keep the last state; a network blip is not news
    up = upstream(r)
    _, latest = git(r, "show", f"{up}:VERSION")
    latest = latest.strip() or current
    _, log = git(r, "show", f"{up}:CHANGELOG.md")
    available = vtuple(latest) > vtuple(current)
    _, changed = git(r, "diff", "--name-only", "HEAD", up, "--", *SYSTEM_PATHS)
    _, dirty = git(r, "status", "--porcelain", "--untracked-files=no")
    _, branch = git(r, "rev-parse", "--abbrev-ref", "HEAD")
    skipped = SKIP.read_text().strip() if SKIP.exists() else ""
    blocker = ""
    if dirty:
        blocker = f"The installer folder ({r}) has local edits, so it can't update itself."
    elif branch.strip() not in ("main", "master"):
        blocker = f"The installer folder ({r}) is on branch '{branch.strip()}', not main."
    write_state({
        "available": available, "current": current, "latest": latest,
        "skipped": bool(available and skipped == latest),
        "changes": changes_since(log, current) if available else [],
        "needs_setup": bool(available and changed.strip()),
        "can_apply": available and not blocker and PROFILE.exists(),
        "blocker": blocker or ("" if PROFILE.exists() else
                               "Your setup answers weren't saved by the old installer: "
                               f"run ./setup.sh once in {r} to update (it keeps your settings)."),
        "repo": str(r),
    })
    print(f"installed {current}, latest {latest}: "
          + ("update available" + (" (skipped)" if skipped == latest else "") if available else "up to date"))
    return 0


def skip() -> int:
    try:
        d = json.loads(STATE.read_text())
    except (OSError, ValueError):
        print("nothing to skip — run check first")
        return 1
    if not d.get("available"):
        print("no update is being offered")
        return 0
    CONF.mkdir(parents=True, exist_ok=True)
    SKIP.write_text(d["latest"] + "\n")
    d["skipped"] = True
    write_state(d)
    print(f"Version {d['latest']} skipped. You'll be offered the next version when it comes out.")
    return 0


def apply() -> int:
    r = repo()
    if not r:
        print("No installer checkout recorded, so there is nothing to update from.")
        return 1
    if not PROFILE.exists():
        print(f"Your setup answers aren't saved yet: run ./setup.sh in {r} once.")
        return 1
    _, dirty = git(r, "status", "--porcelain", "--untracked-files=no")
    if dirty:
        print(f"{r} has local edits; not touching it. Commit or discard them first.")
        return 1
    before = installed_version()
    rc, out = git(r, "pull", "-q", "--ff-only", timeout=180)
    if rc != 0:
        print(f"Could not download the update: {out}")
        return 1
    # Re-apply with the freshly pulled installer code, in a new interpreter.
    code = (
        "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]);"
        "from lib.platform import Platform; from lib.profile import Profile;"
        "from lib.steps import Ctx, install_scripts; from lib.util import Sudo;"
        "p = Profile.from_yaml(Path(sys.argv[2]));"
        "ctx = Ctx(p, Platform.detect(), Sudo(), dry_run=False, repo_root=Path(sys.argv[1]), update_only=True);"
        "ok, msg = install_scripts(ctx); print(msg); sys.exit(0 if ok else 1)"
    )
    p = subprocess.run([sys.executable, "-I", "-c", code, str(r), str(PROFILE)],
                       capture_output=True, text=True, timeout=600)
    print((p.stdout + p.stderr).strip()[-3000:])
    if p.returncode != 0:
        print("Re-applying the scripts failed; the previous scripts are still in place.")
        return 1
    if SKIP.exists():
        SKIP.unlink()
    check()
    now = installed_version()
    print(f"Updated {before} -> {now}.")
    try:
        d = json.loads(STATE.read_text())
    except (OSError, ValueError):
        d = {}
    # Restart the dashboard server so it runs the new code — after this
    # command has reported back.
    subprocess.Popen(["sh", "-c", "sleep 4; systemctl --user restart status-dashboard-server.service"],
                     start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _, changed = git(r, "diff", "--name-only", "HEAD@{1}", "HEAD", "--", *SYSTEM_PATHS)
    if changed.strip():
        print("This update also changes system settings (services, sudo rules or the app "
              f"stacks). To apply those, run ./setup.sh in {r} and press Install — "
              "your answers are already filled in.")
    elif d.get("available"):
        print("An even newer version is waiting; it will be offered next.")
    print("The dashboard reloads in a few seconds.")
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "check"
    sys.exit({"check": check, "apply": apply, "skip": skip}.get(cmd, lambda: (print(__doc__), 2)[1])())
