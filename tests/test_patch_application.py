import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from local_worker.server import Agent
from local_worker.workspace import Scope, apply_diff


PLAIN_DIFF = "\n".join((
    "--- a/labels.py",
    "+++ b/labels.py",
    "@@ -1,1 +1,1 @@",
    '-LABEL = "old"',
    '+LABEL = "new"',
)) + "\n"


class PatchApplicationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.task_dir = Path(temp.name)
        self.root = self.task_dir / "workspace"
        self.root.mkdir()
        self.file = self.root / "labels.py"
        self.original = 'LABEL = "old"\n'
        self.file.write_text(self.original)
        self.scope = Scope(["*.py"], ["labels.py"])

    def apply(self, diff):
        return apply_diff(self.root, self.scope, diff, lambda: None, 10)

    def test_git_diff_still_applies(self):
        self.assertEqual(self.apply("diff --git a/labels.py b/labels.py\n" + PLAIN_DIFF),
                         {"applied": True})
        self.assertEqual(self.file.read_text(), 'LABEL = "new"\n')

    def test_plain_diff_recounts_hunks_and_accepts_missing_final_newline(self):
        diff = PLAIN_DIFF.replace("+1,1 @@", "+1,4 @@").rstrip("\n")
        self.assertEqual(self.apply(diff), {"applied": True})
        self.assertEqual(self.file.read_text(), 'LABEL = "new"\n')

    def test_malformed_headers_give_actionable_error(self):
        for diff in ("*** Begin Patch", "--- a/labels.py\nmissing new header\n"):
            with self.subTest(diff=diff):
                with self.assertRaisesRegex(ValueError, "Expected a unified diff.*write_file"):
                    self.apply(diff)

    def test_oversized_diff_has_distinct_error(self):
        diff = PLAIN_DIFF + "+" * (128 * 1024)
        with self.assertRaisesRegex(ValueError, "Patch exceeds 128 KiB"):
            self.apply(diff)

    def test_recount_still_requires_matching_source(self):
        diff = PLAIN_DIFF.replace('LABEL = "old"', 'LABEL = "other"')
        with self.assertRaisesRegex(ValueError, "patch does not apply"):
            self.apply(diff)
        self.assertEqual(self.file.read_text(), self.original)

    def test_out_of_scope_addition_rolls_back_entire_patch(self):
        added = "--- /dev/null\n+++ b/other.py\n@@ -0,0 +1 @@\n+OUTSIDE = True\n"
        with self.assertRaisesRegex(ValueError, "authorized file or size limits"):
            self.apply(PLAIN_DIFF + added)
        self.assertEqual(self.file.read_text(), self.original)
        self.assertFalse((self.root / "other.py").exists())

    def test_patch_cannot_create_a_symlink(self):
        self.scope = Scope(["*.py"])
        symlink = (
            "diff --git a/link.py b/link.py\nnew file mode 120000\n"
            "--- /dev/null\n+++ b/link.py\n@@ -0,0 +1 @@\n+labels.py\n"
            "\\ No newline at end of file\n"
        )
        with self.assertRaisesRegex(ValueError, "link or unsupported file"):
            self.apply(symlink)
        self.assertFalse((self.root / "link.py").is_symlink())

    def test_patch_rejection_logs_size_without_payload(self):
        agent = Agent(self.task_dir, {
            "approved_paths": ["*.py"], "requested_paths": ["labels.py"],
            "permissions": "edit", "timeout_seconds": 30, "deadline": float("inf"),
        }, {})
        diff = "invalid patch input"
        args = {"patch": diff}
        assistant = {"role": "assistant", "tool_calls": [
            {"function": {"name": "apply_patch", "arguments": args}},
        ]}
        with patch.object(agent, "phase"):
            turn, facts, finish = agent.run_tools(assistant, [("apply_patch", args)], True)
        events = (self.task_dir / "worker.jsonl").read_text().splitlines()
        event = next(row for line in events if (row := json.loads(line))["event"] == "tool_error")
        self.assertEqual(event["event"], "tool_error")
        self.assertEqual(event["details"]["patch_bytes"], len(diff.encode()))
        self.assertNotIn(diff, json.dumps(event))
        self.assertIn("write_file", facts[0]["error"])
        self.assertEqual(json.loads(turn[-1]["content"]), {"error": facts[0]["error"]})
        self.assertIsNone(finish)
