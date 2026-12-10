"""Regression tests for installation-local settings and legacy queue data."""
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from local_worker import ollama_api
from local_worker.server import Queue
from local_worker.settings import default_data_dir
from local_worker.workspace import workspace_path


class PortabilityTest(unittest.TestCase):
    def test_data_directory_follows_xdg_with_explicit_override(self):
        with patch.dict(os.environ, {"XDG_STATE_HOME": "/tmp/xdg", "LOCAL_WORKER_DATA_DIR": ""}):
            self.assertEqual(default_data_dir(), Path("/tmp/xdg/local-worker"))
        with patch.dict(os.environ, {"XDG_STATE_HOME": "/tmp/xdg", "LOCAL_WORKER_DATA_DIR": "/tmp/override"}):
            self.assertEqual(default_data_dir(), Path("/tmp/override"))

    def test_legacy_task_result_and_policy_survive_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            project.mkdir()
            old = root / "legacy"
            queue = Queue(old / "state")
            original_policy = queue.authorize(str(project), ["*.py"], "edit")
            task = queue.delegate(str(project), "Edit a Python fixture", ["Check the patch"],
                                  permissions="edit", launch=False)
            task_id = task["task_id"]
            task_dir = queue.task_dir(task_id)
            # Old task records were allowed to omit mode and kept absolute artifact paths.
            data = json.loads((task_dir / "task.json").read_text())
            del data["mode"]
            (task_dir / "task.json").write_text(json.dumps(data))
            (task_dir / "changes.patch").write_bytes(b"recorded legacy patch")
            queue.complete(task_dir, task, "succeeded", {"patch": {
                "path": str(task_dir / "changes.patch"), "bytes": 21, "strip": 2,
            }})
            new = root / "new"
            shutil.copytree(old, new)
            copied_queue = Queue(new / "state")
            self.assertEqual(copied_queue.policies()[str(project)]["identity"], original_policy["identity"])
            copied = copied_queue.result(task_id, include_diff=True)
            self.assertEqual(copied["mode"], "fast")
            self.assertEqual(copied["diff"], "recorded legacy patch")
            self.assertEqual(Path(copied["patch"]["path"]).parent, copied_queue.task_dir(task_id))
            self.assertEqual(Path(copied["log"]).parent, copied_queue.task_dir(task_id))

    def test_project_paths_preserve_protected_directories(self):
        home = Path.home().resolve()
        for path in (home / ".ssh" / "work", Path("/tmp/example/.claude/work")):
            with self.subTest(path=path), self.assertRaises(ValueError):
                workspace_path(path)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            queue = Queue(root / "state")
            with self.assertRaisesRegex(ValueError, "Worker data"):
                queue.authorize(str(root), ["*.py"], "read")

    def test_data_directory_rejects_symlink_before_creating_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            real = root / "real"
            real.mkdir()
            (root / "link").symlink_to(real)
            with self.assertRaisesRegex(ValueError, "symbolic link"):
                Queue(root / "link" / "new" / "state")
            self.assertFalse((real / "new").exists())

    def test_inference_transport_is_pinned_to_loopback(self):
        with patch.object(ollama_api.http.client, "HTTPConnection") as connection:
            connection.return_value.getresponse.side_effect = TimeoutError
            with self.assertRaises(TimeoutError):
                ollama_api.call("/api/tags")
            connection.assert_called_once_with("127.0.0.1", 11434, timeout=180)
