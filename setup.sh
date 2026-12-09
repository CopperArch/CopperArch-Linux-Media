#!/usr/bin/env bash
# setup.sh — start the guided setup (opens in your web browser).
#
#   ./setup.sh               # guided setup on this computer
#   ./setup.sh --remote      # server without a screen: open it from another device at home
#   ./setup.sh --dry-run     # practice run: go through every step, change nothing
#
# Works on Ubuntu/Debian, Fedora, Arch and openSUSE. All it needs first is
# Python 3 with PyYAML; if either is missing it is installed with your
# distribution's package manager (asks for your password once).
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

if [[ $EUID -eq 0 ]]; then
    echo "Run ./setup.sh as your normal user, not as root (it asks for your password when it needs it)."
    exit 1
fi

need_pkgs() {
    if command -v apt-get >/dev/null; then echo "apt-get install -y python3 python3-yaml"
    elif command -v dnf >/dev/null;   then echo "dnf install -y python3 python3-pyyaml"
    elif command -v pacman >/dev/null; then echo "pacman -S --needed --noconfirm python python-yaml"
    elif command -v zypper >/dev/null; then echo "zypper --non-interactive install python3 python3-PyYAML"
    else return 1; fi
}

if ! command -v python3 >/dev/null || ! python3 -c 'import yaml' 2>/dev/null; then
    if ! cmd=$(need_pkgs); then
        echo "Please install Python 3 and PyYAML with your package manager, then run ./setup.sh again."
        exit 1
    fi
    echo "Installing Python 3 + PyYAML (needed by the setup): sudo $cmd"
    command -v apt-get >/dev/null && sudo apt-get update -qq
    # shellcheck disable=SC2086
    sudo $cmd
fi

exec python3 installer/web.py "$@"
