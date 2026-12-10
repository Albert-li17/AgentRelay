"""Exercise contract admission, isolated execution, and snapshot ownership."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from local_worker.benchmark import contract_for_case
from local_worker.inference import RetryableInference
from local_worker.server import Queue
from local_worker import tec
from test_execution_workflow import FINISH, ScriptedAgent, TEST_COMMAND, TEST_SOURCE


class ContractTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.queue = Queue(self.root / "state")
        self.queue.authorize(str(self.project), ["*.py"], "test")
        (self.project / "service.py").write_text("def result():\n    return 1\n")
        (self.project / "test_service.py").write_text(TEST_SOURCE)
        self.spec = contract_for_case("fast-B", self.project)
        self.spec["scope"] = {"read": ["service.py", "test_service.py"], "write": ["service.py"]}
        self.spec["dependencies"] = {"files": ["service.py", "test_service.py"], "tasks": []}
        self.spec["deliverables"]["files"] = ["service.py"]
        self.spec["constraints"] = {"notes": [], "protected_tests": ["test_service.py"], "allow_test_changes": []}
        self.spec["acceptance"][0]["targets"] = ["service.py"]
        self.spec["acceptance"][2]["targets"] = ["test_service.py"]
        self.spec["objective"] = "Repair service.py so the unchanged unit tests pass."
        self.repair = ("replace_text", {"path": "service.py", "old": "return 1", "new": "return 2"})

    def submit(self, spec=None):
        return self.queue.delegate(contract=self.spec if spec is None else spec, launch=False)

    def run_script(self, task, actions, agent=ScriptedAgent):
        self.queue.drain(lambda folder, request, state: agent(folder, request, state, actions))
        result = self.queue.result(task["task_id"])["tec"]
        tec.validate_schema(result, tec.RESULT_SCHEMA, "result")
        return result

    def test_invalid_contract_is_rejected_without_inference(self):
        self.spec["validation"] = []
        result = self.submit()
        tec.validate_schema(result["tec"], tec.RESULT_SCHEMA, "result")
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["tec"]["metrics"]["inference_calls"], 0)
        self.assertIn("test command", result["tec"]["failure"]["message"])

    def test_unauthorized_paths_and_missing_dependency_are_rejected(self):
        self.spec["scope"]["read"].append("private.txt")
        self.assertEqual(self.submit()["tec"]["failure"]["category"], "authorization")
        self.spec["scope"]["read"].pop()
        self.spec["dependencies"]["tasks"] = ["0" * 32]
        self.assertEqual(self.submit()["tec"]["failure"]["category"], "dependency")

    def test_mismatched_snapshot_and_overlap_prevent_execution(self):
        spec = deepcopy(self.spec)
        spec["workspace"]["snapshot_id"] = "sha256:" + "0" * 64
        self.assertEqual(self.submit(spec)["tec"]["failure"]["category"], "snapshot_mismatch")
        first = self.submit()
        self.assertEqual(self.submit()["tec"]["failure"]["category"], "workspace_conflict")
        self.queue.cancel(first["task_id"])
        self.assertEqual(self.queue.result(first["task_id"])["tec"]["status"], "cancelled")
        self.assertEqual(self.submit()["status"], "queued")

    def test_source_drift_prevents_inference_and_requires_new_snapshot(self):
        task = self.submit()
        (self.project / "service.py").write_text("def result():\n    return 3\n")
        result = self.run_script(task, [self.repair, FINISH])
        self.assertEqual(result["failure"]["category"], "snapshot_mismatch")
        self.assertFalse(result["workspace"]["synchronized"])
        self.assertEqual(result["metrics"]["inference_calls"], 0)

    def test_success_uses_final_revision_and_all_required_commands(self):
        self.spec["validation"].append({"id": "check", "kind": "check", "timeout_seconds": 10,
                                        "argv": ["python3", "-c", "import service; assert service.result() == 2"]})
        task = self.submit()
        result = self.run_script(task, [("run_tests", {}), self.repair, FINISH])
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual([(r["id"], r["exit_code"], r["revision"]) for r in result["validation"]],
                         [("unit", 0, 1), ("check", 0, 1)])
        self.assertTrue(result["deliverables"]["patch"]["valid"])
        self.assertTrue(result["workspace"]["synchronized"])
        self.assertEqual(result["unfulfilled"], [])
        states = self.queue.state(task["task_id"])["lifecycle"]
        self.assertEqual([state["status"] for state in states],
                         ["submitted", "validated", "queued", "running", "validating", "succeeded"])

    def test_model_claim_cannot_verify_failed_tests_or_manual_acceptance(self):
        self.spec["validation"][0]["argv"] = TEST_COMMAND
        self.spec["acceptance"].append({"id": "manual", "description": "Review the design",
                                        "check": "review", "targets": []})
        task = self.submit()
        wrong = ("replace_text", {"path": "service.py", "old": "return 1", "new": "return 3"})
        result = self.run_script(task, [wrong, ("finish", {"outcome": "needs_review", "summary": "Tests pass"})])
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["failure"]["category"], "validation")
        self.assertEqual(result["unfulfilled"], ["tests", "manual"])
        self.assertGreater(result["validation"][0]["exit_code"], 0)

    def test_inference_server_failure_uses_a_bounded_smaller_retry(self):
        self.spec["budgets"]["max_iterations"] = 4
        task = self.submit()

        class IntermittentServer(ScriptedAgent):
            calls = 0

            def request(self, path, body=None):
                if path == "/api/chat":
                    self.calls += 1
                    if self.calls == 2:
                        raise RetryableInference("Service unavailable")
                    if self.calls == 3:
                        assert not any(m["role"] == "tool" for m in body["messages"])
                return super().request(path, body)

        result = self.run_script(task, [("run_tests", {}), self.repair, FINISH], IntermittentServer)
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual(self.queue.state(task["task_id"])["iteration"], 4)

    def test_write_scope_and_late_drift_gate_the_patch(self):
        (self.project / "other.py").write_text("value = 1\n")
        self.spec["scope"]["read"].append("other.py")
        task = self.submit()
        blocked = ("write_file", {"path": "other.py", "content": "value = 5\n"})
        source = self.project / "other.py"

        class ConcurrentEdit(ScriptedAgent):
            def request(self, path, body=None):
                result = super().request(path, body)
                if path == "/api/chat" and result["message"]["tool_calls"][0]["function"]["name"] == "finish":
                    source.write_text("value = 7\n")
                return result

        result = self.run_script(task, [blocked, self.repair, FINISH], ConcurrentEdit)
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["failure"]["category"], "snapshot_mismatch")
        self.assertEqual(result["deliverables"]["modified_files"], [{"path": "service.py", "change": "modified"}])
