"""Regression tests for the managed Codex installation and restoration."""
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from local_worker.adapters import Launch
from local_worker.adapters import codex as setup


class CodexSetupTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="local-worker-setup-")))
        self.base = directory / "data"
        self.base.mkdir(mode=0o700)
        self.launch = Launch(self.base)
        self.adapter = setup.CodexAdapter()
        self.block = setup.mcp_block(self.launch)
        self.home = directory / ".codex"
        self.skills = directory / ".agents" / "skills"
        self.home.mkdir()
        self.config = self.home / "config.toml"
        self.agents = self.home / "AGENTS.md"
        self.config.write_bytes(b'model = "example"')
        stack.enter_context(patch.object(setup, "locations", return_value=(self.home, self.skills)))
        stack.enter_context(patch.object(setup, "codex_executable", return_value=Path("/bin/codex")))
        command, *args = self.launch.argv
        self.entry = {"enabled": True, "transport": {"type": "stdio", "command": command, "args": args}}
        self.registration = stack.enter_context(patch.object(
            setup, "registered_worker", side_effect=lambda _: self.entry
            if self.config.exists() and self.block in self.config.read_bytes() else None,
        ))

    def test_create_and_restore_missing_agents_file(self):
        result = self.adapter.install(self.launch)
        self.assertEqual(self.agents.read_bytes(), setup.marked(
            setup.AGENTS_MARKERS, (setup.ASSETS / "codex.md").read_bytes(),
        ))
        self.assertEqual(set(result["skills"]), set(setup.SKILL_NAMES))
        for filename in setup.SKILL_FILES:
            self.assertEqual((self.skills / filename).read_bytes(),
                             (setup.ASSETS / "codex-skills" / filename).read_bytes())
        self.assertEqual(Path(result["backup"]).read_bytes(), b'model = "example"')
        self.assertEqual(self.adapter.install(self.launch)["backups"], {})
        self.adapter.unregister(self.launch)
        self.assertFalse(self.agents.exists())
        self.assertEqual(self.config.read_bytes(), b'model = "example"')
        self.assertTrue(all(not (self.skills / name).exists() for name in setup.SKILL_FILES))
        self.assertEqual(self.adapter.unregister(self.launch)["restored"], {})

    def test_restore_when_config_and_agents_files_were_missing(self):
        self.config.unlink()
        self.adapter.install(self.launch)
        self.adapter.unregister(self.launch)
        self.assertFalse(self.config.exists())
        self.assertFalse(self.agents.exists())

    def test_keep_edits_added_after_installation(self):
        before = b"# Existing user guidance\r\nPlease use unit tests.\r\n"
        self.agents.write_bytes(before)
        self.agents.chmod(0o640)
        result = self.adapter.install(self.launch)
        self.assertEqual(Path(result["backups"]["AGENTS.md"]).read_bytes(), before)
        with self.agents.open("ab") as handle:
            handle.write(b"\n## Later project notes\n")
        with self.config.open("ab") as handle:
            handle.write(b"\n[features]\nexample = true\n")
        self.assertEqual(self.adapter.install(self.launch)["backups"], {})
        self.adapter.unregister(self.launch)
        self.assertEqual(self.agents.read_bytes(), before + b"\n## Later project notes\n")
        self.assertEqual(self.agents.stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.config.read_bytes(), b'model = "example"\n[features]\nexample = true\n')

    def test_keep_user_guidance_added_to_new_file(self):
        self.adapter.install(self.launch)
        personal = b"\n## Personal guidance\n"
        self.agents.write_bytes(self.agents.read_bytes() + personal)
        self.adapter.unregister(self.launch)
        self.assertEqual(self.agents.read_bytes(), personal)

    def test_keep_appended_config_section_on_its_own_line(self):
        self.adapter.install(self.launch)
        with self.config.open("ab") as handle:
            handle.write(b"[orchestration]\nexample = true\n")
        self.adapter.unregister(self.launch)
        self.assertEqual(self.config.read_bytes(), b'model = "example"\n[orchestration]\nexample = true\n')

    def test_preserve_edited_managed_section(self):
        self.adapter.install(self.launch)
        updated = self.agents.read_bytes().replace(b"Start each new", b"Start most new")
        self.agents.write_bytes(updated)
        with self.assertRaisesRegex(ValueError, "managed section was edited"):
            self.adapter.install(self.launch)
        self.assertIn(str(self.agents), self.adapter.unregister(self.launch)["preserved"])
        self.assertEqual(self.agents.read_bytes(), updated)

    def test_restore_earlier_skill_and_reuse_mcp_registration(self):
        config = b"# Earlier registration\n" + self.block
        self.config.write_bytes(config)
        base_skill = self.skills / "local-worker" / "SKILL.md"
        base_skill.parent.mkdir(parents=True)
        old_skill = b"# Earlier Skill\n"
        base_skill.write_bytes(old_skill)
        base_skill.chmod(0o640)
        with patch.dict(setup.PREVIOUS_SKILL_HASHES, {setup.SKILL_FILES[0]: {hashlib.sha256(old_skill).hexdigest()}}):
            result = self.adapter.install(self.launch)
        self.assertIsNone(result["backup"])
        self.assertEqual(Path(result["skill_backup"]).read_bytes(), old_skill)
        self.adapter.unregister(self.launch)
        self.assertEqual(self.config.read_bytes(), config)
        self.assertEqual(base_skill.read_bytes(), old_skill)
        self.assertEqual(base_skill.stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.adapter.unregister(self.launch)["restored"], {})

    def test_upgrade_an_intact_tracked_legacy_registration(self):
        old_command = setup.system_tool("python3")
        old_args = [str(self.base / "server.py")]
        old_block = setup.marked(setup.CONFIG_MARKERS, (
            f'[mcp_servers.local-worker]\ncommand = "{old_command}"\n'
            f'args = ["{old_args[0]}"]\n'
        ).encode())
        self.config.write_bytes(old_block)
        state = self.base / "state"
        state.mkdir(mode=0o700)
        (state / "codex-install.json").write_text(json.dumps({
            "codex_home": str(self.home), "skills_directory": str(self.skills),
            "files": {"config.toml": {"block": old_block.decode(), "separator": "",
                                      "backup": None, "mode": 0o600}},
        }))
        legacy = {"enabled": True, "transport": {
            "type": "stdio", "command": old_command, "args": old_args,
        }}
        self.registration.side_effect = lambda _: self.entry if self.block in self.config.read_bytes() else legacy
        result = self.adapter.install(self.launch)
        self.assertEqual(self.config.read_bytes(), self.block)
        self.assertEqual(Path(result["backup"]).read_bytes(), old_block)
        self.adapter.unregister(self.launch)
        self.assertFalse(self.config.exists())

    def test_upgrade_untracked_generated_writes_block_and_restore_it(self):
        old_block = setup.mcp_block(self.launch, approval="writes")
        original = b"# Existing registration\n" + old_block
        self.config.write_bytes(original)
        self.registration.side_effect = lambda _: self.entry
        self.adapter.install(self.launch)
        self.assertIn(b'default_tools_approval_mode = "approve"', self.config.read_bytes())
        self.adapter.unregister(self.launch)
        self.assertEqual(self.config.read_bytes(), original)

    def test_preserve_preexisting_empty_agents_file(self):
        self.agents.touch()
        self.adapter.install(self.launch)
        self.adapter.unregister(self.launch)
        self.assertEqual(self.agents.read_bytes(), b"")

    def test_rollback_after_registration_failure(self):
        self.registration.side_effect = None
        self.registration.return_value = None
        with self.assertRaisesRegex(RuntimeError, "did not validate"):
            self.adapter.install(self.launch)
        self.assertEqual(self.config.read_bytes(), b'model = "example"')
        self.assertFalse(self.agents.exists())
        self.assertTrue(all(not (self.skills / name).exists() for name in setup.SKILL_FILES))
        self.assertFalse((self.base / "state" / "codex-install.json").exists())


if __name__ == "__main__":
    unittest.main()
