"""Install and restore Codex MCP registration and global mode skills."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

from . import ASSETS, SERVER_NAME, SKILL_NAMES, codex_executable
from .managed import ManagedFiles, SkillFile, TextBlock, check_write, marked, marked_present, read_file
from ..isolation import system_tool
from ..settings import legacy_data_dir

SKILL_FILES = tuple(f"{name}/{filename}" for name in SKILL_NAMES
                    for filename in ("SKILL.md", "agents/openai.yaml"))
PREVIOUS_SKILL_HASHES = {
    "local-worker/SKILL.md": frozenset({
        "117e2c52ce8d17526775cd5b9106e46deaa9e3839d332c367f1895395245aeb1",
        "297216ab29fd0150294de7b4e0418d9e96dba4d9ad69a6f6443cacdcc7f8094e",
        "6165902eb698ad27bde4933b85599f1f8a94a66471a1c8330b322d575b4f6901",
        "500772b022aa6ca14068f24ab0202cd9b43d00c96c66610bfeb498735fef3b95",
    }),
    "local-worker-fast/SKILL.md": frozenset({
        "15f5c7f0f69f4bce64fc8c9fc977eb1f40852298bd3fa26ed328afb5aef5da30",
    }),
    "local-worker-deep/SKILL.md": frozenset({
        "510a143153a8865de3bc7b4e35df91f44b3dfb01f71d2a15fb32be75c8b4aefa",
    }),
    "local-worker-fast/agents/openai.yaml": frozenset({
        "5eab9c5e30bb9beca9d3bd1cc7655789c9e7589155aef8c50a36249aed6f1d85",
    }),
    "local-worker-deep/agents/openai.yaml": frozenset({
        "1018de93721af6c6b1fe047ae26d5e2da210788c19291d266075a2f30cf6cbc3",
    }),
    "solo/agents/openai.yaml": frozenset({
        "5dd615e4b0420ea1dc2870df781192ab4dd7c6b527c65a1638149cc84fff4346",
    }),
}
CONFIG_MARKERS = ("# BEGIN local-worker managed settings", "# END local-worker managed settings")
AGENTS_MARKERS = ("<!-- BEGIN local-worker managed modes -->", "<!-- END local-worker managed modes -->")


def locations():
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().absolute()
    return home, Path.home() / ".agents" / "skills"


def mcp_block(launch, approval="approve"):
    command, *args = launch.argv
    # JSON basic strings are TOML-compatible when emitted without ASCII escaping.
    return marked(CONFIG_MARKERS, (
        f'[mcp_servers.{SERVER_NAME}]\ncommand = {json.dumps(command, ensure_ascii=False)}\n'
        f'args = {json.dumps(args, ensure_ascii=False)}\nstartup_timeout_sec = 10\n'
        f'tool_timeout_sec = 120\ndefault_tools_approval_mode = "{approval}"\n'
    ).encode())


def registered_worker(executable):
    with tempfile.TemporaryDirectory(prefix="local-worker-registration-") as directory:
        result = subprocess.run([str(executable), "mcp", "get", SERVER_NAME, "--json"],
                                cwd=directory, capture_output=True, timeout=15)
    return json.loads(result.stdout) if result.returncode == 0 else None


def matches(entry, argv):
    if not entry or not entry.get("enabled"):
        return False
    transport = entry.get("transport", {})
    return transport.get("type") == "stdio" and [transport.get("command"), *transport.get("args", [])] == list(argv)


class CodexAdapter:
    def available(self):
        return codex_executable() is not None

    def files(self, launch):
        home, skills = locations()
        targets = {"config.toml": home / "config.toml", "AGENTS.md": home / "AGENTS.md",
                   **{name: skills / name for name in SKILL_FILES}}
        editors = {
            "config.toml": TextBlock(mcp_block(launch), CONFIG_MARKERS,
                                     previous=mcp_block(launch, approval="writes")),
            "AGENTS.md": TextBlock(marked(AGENTS_MARKERS, (ASSETS / "codex.md").read_bytes()),
                                   AGENTS_MARKERS),
            **{name: SkillFile((ASSETS / "codex-skills" / name).read_bytes(),
                               PREVIOUS_SKILL_HASHES.get(name, frozenset()))
               for name in SKILL_FILES},
        }
        managed = ManagedFiles(launch.data_dir, "codex", targets,
                               {"codex_home": str(home), "skills_directory": str(skills)})
        return home, managed, editors

    def install(self, launch):
        executable = codex_executable()
        if executable is None:
            raise ValueError("Codex was not found on PATH or in ~/.local/bin")
        home, managed, editors = self.files(launch)
        targets = managed.targets
        check_write(targets["AGENTS.md"])
        entry = registered_worker(executable)
        if matches(entry, launch.argv):
            original, _ = read_file(targets["config.toml"])
            previous = editors["config.toml"].previous
            if not marked_present(original or b"", previous, CONFIG_MARKERS):
                editors.pop("config.toml")
        elif entry is not None:
            original, _ = read_file(targets["config.toml"])
            previous = managed.records.get("config.toml")
            legacy = any(matches(entry, (system_tool("python3"), str(root / "server.py")))
                         for root in (legacy_data_dir(), launch.data_dir))
            if legacy and not (previous and marked_present(
                    original or b"", previous["block"].encode(), CONFIG_MARKERS)):
                raise ValueError("Codex still points at the legacy Worker. Follow the legacy migration steps.")
            if not legacy:
                raise ValueError("The existing local-worker Codex MCP entry targets a different or disabled server")

        def validate():
            if not matches(registered_worker(executable), launch.argv):
                raise RuntimeError("The installed Codex CLI did not validate the MCP registration")

        backups = managed.install(editors, validate)
        override = home / "AGENTS.override.md"
        warnings = []
        if override.is_file() and override.stat().st_size:
            warnings.append(f"{override} takes precedence over AGENTS.md in Codex")
        return {
            "mcp_config": str(targets["config.toml"]), "agents": str(targets["AGENTS.md"]),
            "skill": str(targets[SKILL_FILES[0]]),
            "skills": {name: str(targets[f"{name}/SKILL.md"]) for name in SKILL_NAMES},
            "backup": backups.get("config.toml"), "skill_backup": backups.get(SKILL_FILES[0]),
            "backups": backups, "warnings": warnings,
        }

    def unregister(self, launch):
        _, managed, editors = self.files(launch)
        restored, preserved, backups = managed.unregister(editors)
        return {
            "mcp_removed": "config.toml" in restored,
            "skill_removed": SKILL_FILES[0] in restored and not managed.targets[SKILL_FILES[0]].exists(),
            "restored": restored, "preserved": preserved, "backup": backups.get("config.toml"),
            "backups": backups, "local_state": str(launch.data_dir / "state"),
        }
