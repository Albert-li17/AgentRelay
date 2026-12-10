"""Regression tests for mounted and explicitly authorized project workspaces."""
from contextlib import ExitStack, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from local_worker import ollama_api
from local_worker.server import Agent, Queue, atomic_json, mcp, read_json
from local_worker.workspace import Scope, snapshot


def mcp_call(queue, name, args):
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": name, "arguments": args}}
    stdin = io.TextIOWrapper(io.BytesIO(json.dumps(request).encode() + b"\n"))
    stdout = io.StringIO()
    with patch("sys.stdin", stdin), redirect_stdout(stdout), patch.object(queue, "kick"):
        mcp(queue)
    return json.loads(stdout.getvalue())["result"]


class WorkspaceAuthorizationTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.directory = Path(stack.enter_context(tempfile.TemporaryDirectory(
            prefix="local-worker-workspace-tests-",
        ))).resolve()
        self.root = self.directory / "mounted-projects"
        self.root.mkdir()
        self.project = self.root / "project"
        self.project.mkdir()
        self.queue = Queue(self.directory / "state")
        stack.enter_context(patch("local_worker.server.default_project_roots", return_value={}))

    def delegate(self, project=None):
        return self.queue.delegate(str(project or self.project), "Inspect the Python files",
                                   ["Report the Python files"], permissions="read", launch=False)

    def test_external_root_requires_separate_project_grant(self):
        with self.assertRaisesRegex(ValueError, "beneath a trusted root"):
            self.queue.authorize(str(self.project), ["*.py"], "read")
        self.queue.trust_root(str(self.root))
        self.assertIn(self.root, Queue(self.queue.base).roots())
        with self.assertRaisesRegex(ValueError, "Project or permission is not authorized"):
            self.delegate()
        with self.assertRaisesRegex(ValueError, "beneath a trusted root"):
            self.queue.authorize(str(self.root), ["*.py"], "read")
        neighbor = self.directory / "mounted-projects-copy"
        neighbor.mkdir()
        with self.assertRaisesRegex(ValueError, "beneath a trusted root"):
            self.queue.authorize(str(neighbor), ["*.py"], "read")
        grant = self.queue.authorize(str(self.project / "."), ["*.py"], "read")
        self.assertEqual(grant["project"], str(self.project))
        self.assertEqual(grant["trusted_root"], str(self.root))
        self.assertEqual(self.delegate()["status"], "queued")

    def test_traversal_and_root_project_symlinks_are_rejected(self):
        self.queue.trust_root(str(self.root))
        alias = self.root / "project-link"
        alias.symlink_to(self.project, target_is_directory=True)
        with self.assertRaises(OSError):
            self.queue.trust_root(str(alias))
        with self.assertRaises(OSError):
            self.queue.authorize(str(alias), ["*.py"], "read")
        for path in ("/", f"{self.root}/../mounted-projects/project", str(self.root / ".ssh")):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.queue.trust_root(path)

    def test_replaced_project_is_rejected_at_execution(self):
        self.queue.trust_root(str(self.root))
        self.queue.authorize(str(self.project), ["*.py"], "read")
        task_id = self.delegate()["task_id"]
        self.project.rename(self.root / "previous-project")
        self.project.mkdir()
        agent_factory = Mock()
        self.queue.drain(agent_factory)
        agent_factory.assert_not_called()
        result = self.queue.result(task_id)
        self.assertEqual(result["status"], "failed")
        self.assertIn("authorized directory changed", result["error_summary"])

    def test_replaced_root_is_rejected_even_with_same_project_inode(self):
        self.queue.trust_root(str(self.root))
        self.queue.authorize(str(self.project), ["*.py"], "read")
        old_root = self.directory / "old-root"
        self.root.rename(old_root)
        self.root.mkdir()
        (old_root / self.project.name).rename(self.project)
        with self.assertRaisesRegex(ValueError, "trusted root changed"):
            self.delegate()
        self.queue.trust_root(str(self.root))
        self.assertNotIn(str(self.project), self.queue.policies())

    def test_untrust_revokes_grant_and_cancels_pending_job(self):
        self.queue.trust_root(str(self.root))
        self.queue.authorize(str(self.project), ["*.py"], "read")
        task_id = self.delegate()["task_id"]
        result = self.queue.untrust_root(str(self.root))
        self.assertEqual(result["revoked_projects"], 1)
        self.assertNotIn(str(self.project), self.queue.policies())
        self.queue.drain()
        self.assertEqual(self.queue.result(task_id)["status"], "cancelled")

    def test_legacy_grant_and_queued_task_use_their_default_root(self):
        with patch("local_worker.server.default_project_roots", return_value={self.root: None}):
            self.queue.authorize(str(self.project), ["*.py"], "read")
            queued = self.delegate()
            policy = self.queue.policies()
            task_path = self.queue.task_dir(queued["task_id"]) / "task.json"
            task = read_json(task_path)
            for record in (policy[str(self.project)], task):
                del record["trusted_root"]
                del record["root_identity"]
            atomic_json(self.queue.policy, policy)
            atomic_json(task_path, task)
            self.assertEqual(self.queue.execution_task(task)["trusted_root"], str(self.root))

    def test_snapshot_ignores_nested_mount_boundaries_and_links(self):
        self.queue.trust_root(str(self.root))
        grant = self.queue.authorize(str(self.project), ["*.py", "nested/**"], "read")
        (self.project / "visible.py").write_text("value = 1\n")
        nested = self.project / "nested"
        nested.mkdir()
        (nested / "outside.py").write_text("value = 2\n")
        mounted_file = self.project / "bind.py"
        mounted_file.write_text("value = 3\n")
        (self.project / "link.py").symlink_to(mounted_file)
        target = self.directory / "snapshot"

        def fake_mount_id(fd):
            path = Path(os.readlink(f"/proc/self/fd/{fd}"))
            return 2 if path in {nested, mounted_file} else 1

        with patch("local_worker.workspace.mount_id", side_effect=fake_mount_id):
            snapshot(self.project, target, Scope(grant["paths"]), lambda: None,
                     grant["identity"], grant["trusted_root"], grant["root_identity"])
        self.assertEqual({entry.name for entry in target.iterdir()}, {"visible.py"})


class MountedProjectTest(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("LOCAL_WORKER_TEST_MOUNT_PROJECT"),
                         "Set LOCAL_WORKER_TEST_MOUNT_PROJECT to test a real mounted project")
    def test_mounted_project_mcp_snapshot_and_sandbox(self):
        project = Path(os.environ["LOCAL_WORKER_TEST_MOUNT_PROJECT"])
        filename = os.environ.get("LOCAL_WORKER_TEST_MOUNT_FILE", "README.md")
        with tempfile.TemporaryDirectory(prefix="local-worker-mount-smoke-") as directory:
            self.assertNotEqual(project.stat().st_dev, Path(directory).stat().st_dev)
            queue = Queue(Path(directory))
            request = {"workdir": str(project), "objective": "Inspect the authorized project file",
                       "acceptance": ["Read the authorized file and check the isolated workspace"],
                       "permissions": "test", "mode": "fast"}
            self.assertTrue(mcp_call(queue, "delegate_task", request)["isError"])
            queue.trust_root(str(project.parent))
            self.assertTrue(mcp_call(queue, "delegate_task", request)["isError"])
            queue.authorize(str(project), [filename], "test")

            class RecordedMountAgent(Agent):
                def request(self, path, body=None):
                    if path == "/api/tags":
                        return {"models": [{"name": ollama_api.PREFERRED, "size": 1}]}
                    if path == "/api/show":
                        return {"capabilities": ["tools"]}
                    prior = [msg for msg in body["messages"] if msg["role"] == "tool"]
                    if prior:
                        data = [json.loads(msg["content"]) for msg in prior]
                        if (data[0]["paths"] != [filename] or not data[1]["text"]
                                or data[2]["exit_code"] != 0):
                            raise AssertionError("Mounted project's snapshot or sandbox check failed")
                        actions = [("finish", {"summary": "Mounted project verified", "outcome": "complete"})]
                    else:
                        check = ("import os, socket\n"
                                 f"assert os.path.isfile({filename!r})\n"
                                 f"assert not os.path.exists({str(project)!r})\n"
                                 "try:\n socket.socket()\n"
                                 "except PermissionError: pass\n"
                                 "else: raise AssertionError('socket creation permitted')\n")
                        actions = [
                            ("list_files", {}), ("read_file", {"path": filename, "end": 10}),
                            ("run_command", {"argv": ["python3", "-c", check], "purpose": "test"}),
                        ]
                    return {"done": True, "done_reason": "stop", "message": {"tool_calls": [
                        {"function": {"name": name, "arguments": args}} for name, args in actions
                    ]}}

            delegated = mcp_call(queue, "delegate_task", request)
            self.assertFalse(delegated.get("isError"), delegated)
            task_id = json.loads(delegated["content"][0]["text"])["task_id"]
            queue.drain(RecordedMountAgent)
            reply = mcp_call(queue, "get_task_result", {"task_id": task_id})
            result = json.loads(reply["content"][0]["text"])
            self.assertEqual(result["status"], "succeeded", result)
            self.assertEqual(result["mode"], "fast")
            self.assertEqual(result["tool_protocol"], "native")
            self.assertEqual(result["tests"][0]["exit_code"], 0)
            self.assertEqual(result["modified_files"], [])


if __name__ == "__main__":
    unittest.main()
