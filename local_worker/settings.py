"""User-local paths and settings for the worker and its subprocesses."""
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from dataclasses import dataclass

VERSION = "1.2.0"
PREFERRED = "qwen4:35b-a3b-q4_K_M"
MODEL_NAME = re.compile(r"(?:[a-z0-9._-]+/)?qwen[a-z0-9._:-]*", re.I)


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


def local_model_name(name):
    return (isinstance(name, str) and MODEL_NAME.fullmatch(name) is not None
            and not re.search(r"(?:^|[/:._-])cloud(?:$|[/:._-])", name, re.I))


@dataclass(frozen=True)
class Settings:
    model: str | None = None
    port: int = 11434
    threads: int | None = None
    project_roots: tuple[Path, ...] = ()


def load_settings(data_dir):
    path = data_dir / "settings.json"
    if path.is_symlink():
        raise ValueError("Worker settings must be a regular file")
    raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if not isinstance(raw, dict) or raw.keys() - {"model", "port", "threads", "project_roots"}:
        raise ValueError("Unknown worker settings")
    model, port, threads = (raw.get("model"), raw.get("port", 11434), raw.get("threads"))
    if model is not None and not local_model_name(model):
        raise ValueError("Choose a local Qwen model or automatic model selection")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Ollama port must be in the range 1 to 65535")
    if threads is not None and (type(threads) is not int or threads < 1):
        raise ValueError("Threads must be a positive integer or automatic")
    roots = raw.get("project_roots", [])
    if not isinstance(roots, list) or not all(isinstance(root, str) for root in roots):
        raise ValueError("Project roots must be an array of absolute directories")
    project_roots = tuple(Path(root) for root in roots)
    if any(not root.is_absolute() or len(root.parts) < 2 or ".." in root.parts or
           root.resolve() != root or root in Path.home().parents for root in project_roots):
        raise ValueError("Choose specific, absolute project roots without symbolic links")
    return Settings(model, port, threads, project_roots)


def project_roots(settings=None):
    roots = (Path.home().resolve(), Path(tempfile.gettempdir()).resolve(), Path("/tmp"))
    return roots + ((settings or Settings()).project_roots)


def launch_args(*args):
    # Isolated Python avoids importing project code, even when the MCP client's cwd is untrusted.
    return (sys.executable, "-I", "-m", "local_worker.server", *map(str, args))
