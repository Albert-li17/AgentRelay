"""Client integration contract and discovery for MCP-compatible coding agents."""
from dataclasses import dataclass
from importlib.metadata import entry_points
from pathlib import Path
import shutil
import subprocess
from typing import Protocol

from ..settings import launch_args, prepare_directory

SKILL_NAMES = ("local-worker", "local-worker-fast", "local-worker-deep", "solo")
ASSETS = Path(__file__).parent / "assets"
SERVER_NAME = "local-worker"


@dataclass(frozen=True)
class Launch:
    data_dir: Path

    @property
    def argv(self):
        return launch_args("--data-dir", self.data_dir, "serve")

    def stdio(self):
        command, *args = self.argv
        return {"type": "stdio", "command": command, "args": args}


class ClientAdapter(Protocol):
    """Register one user-scoped client and remove owned files/settings on request."""

    def available(self) -> bool: ...
    def install(self, launch: Launch) -> dict: ...
    def unregister(self, launch: Launch) -> dict: ...


def client_executable(name):
    path = shutil.which(name)
    if path:
        return Path(path).absolute()
    fallback = Path.home() / ".local" / "bin" / name
    return fallback if fallback.is_file() and fallback.stat().st_mode & 0o111 else None


def adapters():
    from .claude import ClaudeAdapter
    from .codex import CodexAdapter

    clients = {"codex": CodexAdapter(), "claude": ClaudeAdapter()}
    for entry in entry_points(group="local_worker.adapters"):
        if entry.name in clients:
            raise ValueError(f"Duplicate Local Worker adapter name: {entry.name}")
        clients[entry.name] = entry.load()()
    return clients


def integrate(action, client, data_dir):
    from ..server import lock

    clients = adapters()
    if client == "auto" and action != "install":
        raise ValueError("Select the specific coding agent integration to unregister")
    if client != "auto" and client not in clients:
        raise ValueError(f"Unknown coding agent: {client}")
    names = [name for name, adapter in clients.items() if adapter.available()] if client == "auto" else [client]
    if not names:
        return {}
    launch = Launch(prepare_directory(data_dir))
    results = {}
    with lock(data_dir / "setup.lock"):
        for name in names:
            try:
                results[name] = getattr(clients[name], action)(launch)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                if client != "auto":
                    raise
                results[name] = {"error": str(exc)}
    return results
