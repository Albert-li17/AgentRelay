"""User-local paths and settings for the worker and its subprocesses."""
import os
from pathlib import Path
import sys

VERSION = "1.3.0"


def default_data_dir():
    override = os.environ.get("LOCAL_WORKER_DATA_DIR")
    if override:
        return Path(override).expanduser().absolute()
    state_home = Path(os.environ.get("XDG_STATE_HOME") or "")
    if not state_home.is_absolute():
        state_home = Path.home() / ".local" / "state"
    return state_home / "local-worker"


def legacy_data_dir():
    return Path.home() / ".local" / "share" / "local-worker"


def prepare_directory(path):
    if path.resolve() != path:
        raise ValueError(f"Worker data directory cannot traverse a symbolic link: {path}")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    metadata = path.stat()
    if metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
        raise ValueError(f"Worker data directory must be private, owned and free of symlinks: {path}")
    return path


def launch_args(*args):
    # Isolated Python avoids importing project code, even when the MCP client's cwd is untrusted.
    return (sys.executable, "-I", "-m", "local_worker.server", *map(str, args))
