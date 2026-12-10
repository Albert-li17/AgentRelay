"""Regression tests for scoped Claude Code registration and all mode skills."""
from contextlib import ExitStack
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from local_worker.adapters import Launch, SKILL_NAMES
from local_worker.adapters import claude


class ClaudeSetupTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.data = directory / "worker"
        self.data.mkdir(mode=0o700)
        self.home = directory / ".claude"
        self.config = directory / ".claude.json"
        self.launch = Launch(self.data)
        self.adapter = claude.ClaudeAdapter()
        stack.enter_context(patch.object(claude, "locations", return_value=(self.home, self.config)))
        stack.enter_context(patch.object(claude, "client_executable", return_value=Path("/bin/claude")))
        self.client = stack.enter_context(patch.object(claude.subprocess, "run"))
        self.client.return_value.returncode = 0

    def test_setup_idempotent_and_preserves_unrelated_changes(self):
        existing = {"model": "example", "mcpServers": {"other": {"type": "stdio", "command": "other"}}}
        original = json.dumps(existing).encode()
        self.config.write_bytes(original)
        self.config.chmod(0o644)
        installed = self.adapter.install(self.launch)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o644)
        self.assertEqual(Path(installed["backups"]["mcp"]).read_bytes(), original)
        self.assertEqual(Path(installed["backups"]["mcp"]).stat().st_mode & 0o777, 0o600)
        self.assertEqual(set(installed["skills"]), set(SKILL_NAMES))
        for name in SKILL_NAMES[1:]:
            self.assertIn("disable-model-invocation: true", Path(installed["skills"][name]).read_text())
        data = json.loads(self.config.read_text())
        self.assertEqual(data["mcpServers"]["local-worker"], self.launch.stdio())
        self.assertEqual(self.adapter.install(self.launch)["backups"], {})
        self.client.assert_called()
        data["new_setting"] = True
        self.config.write_text(json.dumps(data))
        self.assertTrue(self.adapter.unregister(self.launch)["mcp_removed"])
        self.assertEqual(json.loads(self.config.read_text()), {**existing, "new_setting": True})
        self.assertFalse((self.home / "CLAUDE.md").exists())

    def test_preexisting_compatible_entry_is_not_taken_over(self):
        original = json.dumps({"mcpServers": {"local-worker": self.launch.stdio()}}).encode()
        self.config.write_bytes(original)
        self.adapter.install(self.launch)
        self.assertFalse(self.adapter.unregister(self.launch)["mcp_removed"])
        self.assertEqual(self.config.read_bytes(), original)

    def test_conflicting_entry_is_preserved(self):
        original = b'{"mcpServers":{"local-worker":{"command":"other"}}}'
        self.config.write_bytes(original)
        with self.assertRaisesRegex(ValueError, "different server"):
            self.adapter.install(self.launch)
        self.assertEqual(self.config.read_bytes(), original)
        self.assertFalse((self.home / "CLAUDE.md").exists())

    def test_edits_to_managed_entry_and_skill_are_preserved(self):
        installed = self.adapter.install(self.launch)
        skill = Path(installed["skills"]["solo"])
        skill.write_text("# Personal Solo workflow")
        data = json.loads(self.config.read_text())
        data["mcpServers"]["local-worker"]["env"] = {"LOCAL_SETTING": "example"}
        self.config.write_text(json.dumps(data))
        result = self.adapter.unregister(self.launch)
        self.assertEqual(set(result["preserved"]), {str(skill), str(self.config)})
        self.assertEqual(json.loads(self.config.read_text()), data)

    def test_failed_cli_recognition_rolls_back(self):
        self.client.return_value.returncode = 1
        with self.assertRaisesRegex(RuntimeError, "did not recognize"):
            self.adapter.install(self.launch)
        self.assertFalse(self.config.exists())
        self.assertFalse((self.home / "CLAUDE.md").exists())
        self.assertFalse((self.data / "state" / "claude-install.json").exists())
