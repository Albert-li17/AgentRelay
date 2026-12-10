"""Regression tests for structured edits and runner-enforced acceptance."""
import json
from pathlib import Path
import tempfile
import unittest

from local_worker import ollama_api
from local_worker.server import Agent, Queue
from local_worker.workspace import Scope, build_diff, edit_lines, edit_text, source_revision


TEST_COMMAND = ["python3", "-m", "unittest", "discover", "-v"]
FINISH = ("finish", {"summary": "Done", "outcome": "complete"})
TEST_SOURCE = """import unittest
from service import result

class OriginalTest(unittest.TestCase):
    def test_result(self):
        self.assertEqual(result(), 2)
"""


class ScriptedAgent(Agent):
    def __init__(self, path, task, state, actions):
        super().__init__(path, task, state)
        self.actions = iter(actions)

    def request(self, path, body=None):
        if path == "/api/tags":
            return {"models": [{"name": ollama_api.PREFERRED, "size": 1}]}
        if path == "/api/show":
            return {"capabilities": ["tools", "thinking"]}
        name, args = next(self.actions, FINISH)
        return {"done": True, "done_reason": "stop", "message": {"tool_calls": [
            {"function": {"name": name, "arguments": args}}
        ]}}


class ExecutionWorkflowTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.queue = Queue(self.root / "state")
        self.queue.authorize(str(self.project), ["*.py"], "test")

    def execute_job(self, actions, **contract):
        task = self.queue.delegate(str(self.project), "Implement and verify the requested behavior",
                                   ["Check the implementation"], max_iterations=len(actions),
                                   launch=False, **contract)
        self.queue.drain(lambda folder, task, state: ScriptedAgent(folder, task, state, actions))
        return self.queue.result(task["task_id"])

    def test_exact_edits_preserve_crlf_and_reject_ambiguous_match(self):
        file = self.project / "service.py"
        file.write_bytes(b"value = 1\r\nvalue = 1\r\n")
        scope = Scope(["*.py"])
        with self.assertRaisesRegex(ValueError, "more than once"):
            edit_text(self.project, scope, file.name, "value = 1", "value = 2", lambda: None)
        with self.assertRaisesRegex(ValueError, "not found"):
            edit_text(self.project, scope, file.name, "value = 1\n", "value = 2", lambda: None)
        edit_text(self.project, scope, file.name, "value = 1\r\nvalue", "# header\r\n",
                  lambda: None, position="before")
        self.assertEqual(file.read_bytes(), b"# header\r\nvalue = 1\r\nvalue = 1\r\n")

    def test_patch_generation_is_reproducible_from_snapshots(self):
        baseline = self.root / "baseline"
        workspace = self.root / "workspace"
        baseline.mkdir()
        workspace.mkdir()
        (baseline / "service.py").write_text("value = 1\n")
        (workspace / "service.py").write_text("value = 2\n")
        scope = Scope(["*.py"])
        first = build_diff(self.root, scope, lambda: None, 10)
        self.assertEqual(first, build_diff(self.root, scope, lambda: None, 10))
        self.assertTrue(first[1].startswith(b"diff --git "))

    def test_line_edit_requires_the_exact_read_revision(self):
        file = self.project / "service.py"
        file.write_bytes(b"first = 1\r\nsecond = 2\r\n")
        revision = source_revision(file.read_bytes())
        scope = Scope(["*.py"])
        edit_lines(self.project, scope, file.name, 2, 2, revision, "second = 3\r\n", lambda: None)
        with self.assertRaisesRegex(ValueError, "revision has changed"):
            edit_lines(self.project, scope, file.name, 2, 2, revision, "second = 4\r\n", lambda: None)
        self.assertEqual(file.read_bytes(), b"first = 1\r\nsecond = 3\r\n")

    def test_repair_uses_authorized_tests_and_keeps_base_tests(self):
        (self.project / "service.py").write_text("def result():\n    return 1\n")
        (self.project / "test_service.py").write_text(TEST_SOURCE)
        result = self.execute_job([
            ("run_tests", {}),
            ("write_file", {"path": "test_service.py", "content": "COUNTERFEIT_TEST_PAYLOAD\n"}),
            ("read_file", {"path": "service.py"}),
            ("read_file", {"path": "service.py"}),
            ("replace_text", {"path": "service.py", "old": "return 1", "new": "return 2"}),
            ("run_tests", {}), FINISH,
        ], test_command=TEST_COMMAND, expected_changes=["service.py"])
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual(result["modified_files"], [{"path": "service.py", "change": "modified"}])
        self.assertTrue(result["patch"]["valid"])
        self.assertTrue(result["verification"]["original_tests_preserved"])
        self.assertEqual([run["exit_code"] for run in result["tests"]], [1, 0])
        self.assertGreaterEqual(result["repeated_tool_calls"], 2)
        log = Path(result["log"]).read_text()
        self.assertIn("Existing test is protected: test_service.py", log)
        self.assertNotIn(TEST_SOURCE.splitlines()[-1].strip(), log)
        self.assertNotIn("COUNTERFEIT_TEST_PAYLOAD", log)

    def test_failed_or_empty_tests_cannot_be_reported_as_success(self):
        result = self.execute_job([
            ("write_file", {"path": "service.py", "content": "value = 42\n"}),
            FINISH, FINISH,
        ], test_command=TEST_COMMAND, expected_changes=["service.py"])
        self.assertEqual(result["status"], "needs_review", result)
        self.assertEqual(result["tests"][0]["exit_code"], 0)
        self.assertEqual(result["tests"][0]["executed"], 0)
        self.assertIn("no passing tests", " ".join(result["unmet"]))

    def test_syntax_error_blocks_test_execution(self):
        result = self.execute_job([
            ("write_file", {"path": "service.py", "content": "def broken(:\n"}),
            FINISH, FINISH,
        ], test_command=TEST_COMMAND, expected_changes=["service.py"])
        self.assertEqual(result["status"], "needs_review", result)
        self.assertEqual(result["tests"], [])
        self.assertIn("Python syntax error in service.py at line 1", " ".join(result["unmet"]))

    def test_omitted_expected_changes_cannot_be_reported_as_success(self):
        result = self.execute_job([FINISH], test_command=TEST_COMMAND,
                                  expected_changes=["service.py"])
        self.assertEqual(result["status"], "needs_review")
        self.assertIsNone(result["patch"])
        self.assertIn("Expected changes missing: service.py", result["unmet"])

    def test_alternate_command_and_private_output_do_not_enter_diagnostics(self):
        (self.project / "service.py").write_text("PRIVATE_PAYLOAD = 'source'\n")
        result = self.execute_job([
            ("read_file", {"path": "service.py"}),
            ("run_command", {"argv": ["python3", "-c", "print('PRIVATE_PAYLOAD check')"],
                             "purpose": "check"}),
            ("run_command", {"argv": ["python3", "-c", "print('Ran 1 test in 0s')"], "purpose": "test"}),
            FINISH,
        ], test_command=TEST_COMMAND, expected_changes=[])
        self.assertEqual(result["status"], "needs_review")
        self.assertCountEqual([run["purpose"] for run in result["tests"]], ["check", "test"])
        self.assertEqual([run["executed"] for run in result["tests"] if run["authorized"]], [0])
        log = Path(result["log"]).read_text()
        self.assertNotIn("PRIVATE_PAYLOAD", log)
        self.assertNotIn("Ran 1 test", log)
        self.assertIn("Use run_tests to run the caller's authorized test command", log)

    def test_patch_touching_a_protected_test_rolls_back_all_edits(self):
        source = self.project / "service.py"
        source.write_text("value = 1\n")
        (self.project / "test_service.py").write_text("assert True\n")
        patch = ("--- a/service.py\n+++ b/service.py\n@@ -1 +1 @@\n-value = 1\n+value = 2\n"
                 "--- a/test_service.py\n+++ b/test_service.py\n@@ -1 +1 @@\n-assert True\n+assert False\n")
        result = self.execute_job([("apply_patch", {"patch": patch}), FINISH],
                                  expected_changes=["service.py"])
        self.assertIsNone(result["patch"])
        log = Path(result["log"]).read_text()
        self.assertIn("Existing test is protected: test_service.py", log)
        self.assertNotIn("assert False", log)

    def test_operator_contract_applies_to_legacy_delegation(self):
        self.queue.authorize(str(self.project), ["*.py"], "test", test_command=TEST_COMMAND,
                             expected_changes=["service.py"])
        result = self.execute_job([
            ("write_file", {"path": "service.py", "content": "def result():\n    return 2\n"}),
            ("write_file", {"path": "test_service.py", "content": TEST_SOURCE}),
            FINISH,
        ])
        self.assertEqual(result["status"], "succeeded", result)
        self.assertTrue(result["tests"][-1]["authorized"])
        self.assertEqual(result["tests"][-1]["passed"], 1)
        events = [json.loads(line) for line in Path(result["log"]).read_text().splitlines()]
        self.assertTrue(any(event["event"] == "termination" for event in events))


if __name__ == "__main__":
    unittest.main()
