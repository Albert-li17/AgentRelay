#!/bin/sh
set -eu
umask 077

case "$(uname -s)" in
    Linux) ;;
    *) echo "Local Worker requires Linux. Run this installer inside WSL2 or a Linux VM." >&2; exit 1 ;;
esac

if [ "$(id -u)" -eq 0 ]; then
    echo "Run the installer as the user who will use Local Worker." >&2
    exit 1
fi

if [ -n "${LOCAL_WORKER_PYTHON:-}" ]; then
    worker_python=$LOCAL_WORKER_PYTHON
else
    worker_python=
    for candidate in python3 python; do
        if command -v "$candidate" >/dev/null 2>&1 &&
            "$candidate" -I -c 'import sys, venv; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
            worker_python=$candidate
            break
        fi
    done
fi
if [ -z "$worker_python" ] ||
    ! "$worker_python" -I -c 'import sys, venv; sys.exit(sys.version_info < (3, 10))'; then
    echo "Install Python 3.10 or later with its venv and pip support." >&2
    exit 1
fi

case "${XDG_DATA_HOME:-}" in
    /*) worker_data_home=$XDG_DATA_HOME ;;
    *) worker_data_home=$HOME/.local/share ;;
esac
worker_venv=${LOCAL_WORKER_VENV:-"$worker_data_home/local-worker-venv"}
case "$worker_venv" in
    /*) ;;
    *) echo "LOCAL_WORKER_VENV must be an absolute path." >&2; exit 1 ;;
esac
if [ -e "$worker_venv" ] && [ ! -f "$worker_venv/.local-worker-venv" ]; then
    echo "The installation directory already exists and is not managed by Local Worker." >&2
    exit 1
fi

worker_source=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
worker_package=${LOCAL_WORKER_PACKAGE:-"$worker_source"}
case "$worker_package" in
    /*) ;;
    *) worker_package=$PWD/$worker_package ;;
esac
"$worker_python" -I -c 'import pathlib, sys; p = pathlib.Path(sys.argv[1]); sys.exit(p.resolve() != p)' "$worker_venv" ||
    { echo "Use a Worker installation path without symbolic links." >&2; exit 1; }
if [ ! -f "$worker_venv/.local-worker-venv" ]; then
    mkdir -p -- "$(dirname -- "$worker_venv")"
    mkdir -- "$worker_venv"
    : > "$worker_venv/.local-worker-venv"
fi
"$worker_python" -I -m venv "$worker_venv"
cd "$worker_venv"
"$worker_venv/bin/python" -I -m pip --disable-pip-version-check install "$worker_package"
echo "Local Worker CLI: $worker_venv/bin/local-worker"
"$worker_venv/bin/local-worker" setup "$@"
