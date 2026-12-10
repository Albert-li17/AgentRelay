"""Resources and launch settings for the Codex integration."""
from dataclasses import dataclass
from pathlib import Path
import shutil

from ..settings import launch_args

SKILL_NAMES = ("local-worker", "local-worker-fast", "local-worker-deep", "solo")
ASSETS = Path(__file__).parent / "assets"
SERVER_NAME = "local-worker"


@dataclass(frozen=True)
class Launch:
    data_dir: Path

    @property
    def argv(self):
        return launch_args("--data-dir", self.data_dir, "serve")


def codex_executable():
    path = shutil.which("codex")
    if path:
        return Path(path).absolute()
    fallback = Path.home() / ".local" / "bin" / "codex"
    return fallback if fallback.is_file() and fallback.stat().st_mode & 0o111 else None
