"""Install and restore Claude Code's user-scoped MCP entry and skills."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import tempfile

from . import ASSETS, SERVER_NAME, SKILL_NAMES, client_executable
from .managed import ManagedFiles, SkillFile, TextBlock, marked, read_file

MARKERS = ("<!-- BEGIN local-worker managed modes -->", "<!-- END local-worker managed modes -->")


def locations():
    custom = os.environ.get("CLAUDE_CONFIG_DIR")
    if custom:
        home = Path(custom).expanduser().absolute()
        return home, home / ".claude.json"
    return Path.home() / ".claude", Path.home() / ".claude.json"


def configuration(data):
    parsed = json.loads(data) if data is not None else {}
    if not isinstance(parsed, dict) or not isinstance(parsed.get("mcpServers", {}), dict):
        raise ValueError("Expected a Claude Code JSON configuration with an MCP server object")
    return parsed


def encode(data):
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode()


def compatible(entry, expected):
    return (isinstance(entry, dict)
            and entry.get("type", "stdio") == "stdio"
            and all(entry.get(key) == expected[key] for key in ("command", "args"))
            and not entry.get("env") and entry.keys() <= {"type", "command", "args", "env"})


@dataclass(frozen=True)
class ClaudeRegistration:
    entry: dict

    def plan(self, original, record):
        data = configuration(original)
        servers = data.setdefault("mcpServers", {})
        owned = record and servers.get(SERVER_NAME) == record["entry"]
        if SERVER_NAME in servers:
            if compatible(servers[SERVER_NAME], self.entry):
                return original, record
            if not owned:
                raise ValueError("The existing local-worker Claude MCP entry targets a different server")
        servers[SERVER_NAME] = self.entry
        return encode(data), {"entry": self.entry,
                              "keep_map": record["keep_map"] if record else
                              "mcpServers" in configuration(original)}

    def restore(self, original, record):
        data = configuration(original)
        servers = data.get("mcpServers", {})
        if SERVER_NAME not in servers:
            return original
        if servers[SERVER_NAME] != record["entry"]:
            raise ValueError("The managed Claude MCP entry was edited")
        del servers[SERVER_NAME]
        if not servers and not record["keep_map"]:
            del data["mcpServers"]
        return encode(data) if data or record["backup"] else None


class ClaudeAdapter:
    def available(self):
        return client_executable("claude") is not None

    def files(self, launch):
        home, config = locations()
        targets = {"mcp": config, "CLAUDE.md": home / "CLAUDE.md",
                   **{name: home / "skills" / name / "SKILL.md" for name in SKILL_NAMES}}
        editors = {
            "mcp": ClaudeRegistration(launch.stdio()),
            "CLAUDE.md": TextBlock(marked(MARKERS, (ASSETS / "claude.md").read_bytes()), MARKERS),
            **{name: SkillFile((ASSETS / "claude-skills" / name / "SKILL.md").read_bytes())
               for name in SKILL_NAMES},
        }
        managed = ManagedFiles(launch.data_dir, "claude", targets,
                               {"claude_home": str(home), "mcp_config": str(config)})
        return managed, editors

    def install(self, launch):
        executable = client_executable("claude")
        if executable is None:
            raise ValueError("Claude Code was not found on PATH or in ~/.local/bin")
        managed, editors = self.files(launch)
        backups = managed.install(editors, lambda: self.verify(launch, executable))
        return {"mcp_config": str(managed.targets["mcp"]),
                "instructions": str(managed.targets["CLAUDE.md"]),
                "skills": {name: str(managed.targets[name]) for name in SKILL_NAMES},
                "backups": backups}

    def verify(self, launch, executable=None):
        executable = executable or client_executable("claude")
        if executable is None:
            raise ValueError("Claude Code was not found on PATH or in ~/.local/bin")
        _, config = locations()
        original, _ = read_file(config)
        entry = configuration(original).get("mcpServers", {}).get(SERVER_NAME)
        if not compatible(entry, launch.stdio()):
            raise ValueError("Claude Code's user registration does not match this Worker data directory")
        with tempfile.TemporaryDirectory(prefix="local-worker-claude-") as directory:
            result = subprocess.run([str(executable), "mcp", "get", SERVER_NAME],
                                    cwd=directory, capture_output=True, timeout=30)
        if result.returncode:
            raise RuntimeError("The installed Claude Code CLI did not recognize the MCP registration")
        return {"registered": True, "mcp_config": str(config)}

    def unregister(self, launch):
        managed, editors = self.files(launch)
        restored, preserved, backups = managed.unregister(editors)
        return {"mcp_removed": "mcp" in restored, "restored": restored,
                "preserved": preserved, "backups": backups}
