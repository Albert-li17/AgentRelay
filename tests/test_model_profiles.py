"""Verify replacement model discovery, capability checks, and rollback."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from local_worker.inference import DEFAULT_CONFIG, config_id, validate_config
from local_worker.model_setup import activate, replace_config, rollback
from local_worker.ollama_api import OllamaBackend
from local_worker.server import Queue, atomic_json


class ModelProfileTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.queue = Queue(self.base)
        self.candidate = deepcopy(DEFAULT_CONFIG)
        self.candidate["profiles"]["fast"]["model"] = "alternative:latest"

    def test_native_level_metadata_allows_boolean_default(self):
        def request(path, body=None):
            if path == "/api/tags":
                return {"models": [{"name": "alternative:latest", "size": 1, "digest": "test"}]}
            if path == "/api/show":
                return {"capabilities": ["tools"], "thinking": {"values": [False, "low", "high"]},
                        "model_info": {"family.context_length": 32768}}
            return body

        profile = {**self.candidate["profiles"]["fast"], "think": True}
        backend = OllamaBackend(request)
        model = backend.describe(profile)
        self.assertTrue(model["supports_thinking"])
        self.assertTrue(backend.chat(profile, model, [], ["tool"])["think"])
        self.assertEqual(model["model_context"], 32768)
        with self.assertRaisesRegex(RuntimeError, "thinking level"):
            backend.describe({**profile, "think": "ultra"})

    def test_missing_metadata_keeps_configured_thinking_and_uses_json(self):
        def request(path, body=None):
            if path == "/api/tags":
                return {"models": [{"name": "alternative:latest", "size": 1}]}
            if path == "/api/show":
                return {"capabilities": ["completion"]}
            return body

        backend = OllamaBackend(request)
        profile = self.candidate["profiles"]["fast"]
        model = backend.describe(profile)
        self.assertIsNone(model["supports_thinking"])
        chat = backend.chat(profile, model, [], [])
        self.assertEqual(chat["format"], "json")
        self.assertIs(chat["think"], False)
        with self.assertRaisesRegex(RuntimeError, "native tool calling"):
            backend.describe({**profile, "tools": "native"})

    def test_budgets_and_remote_model_choices_are_rejected(self):
        profile = self.candidate["profiles"]["fast"]
        profile["num_predict"] = DEFAULT_CONFIG["profiles"]["fast"]["num_predict"] + 1
        with self.assertRaisesRegex(ValueError, "num_predict"):
            validate_config(self.candidate)
        profile["num_predict"] -= 1
        profile["model"] = "alternative:cloud"
        with self.assertRaisesRegex(ValueError, "local model tag"):
            validate_config(self.candidate)

    def test_unverified_candidate_cannot_activate(self):
        receipt = self.base / "report.json"
        atomic_json(receipt, {"passed": False, "model_config_id": config_id(self.candidate)})
        with self.assertRaisesRegex(ValueError, "passing six-case"):
            activate(self.queue, self.candidate, receipt)
        self.assertEqual(self.queue.model_config(), DEFAULT_CONFIG)

    def test_activation_storage_and_rollback_preserve_previous_profile(self):
        original = self.queue.model_selection("fast")
        self.assertTrue(replace_config(self.queue, self.candidate)["changed"])
        self.assertEqual(original["profile"], DEFAULT_CONFIG["profiles"]["fast"])
        self.assertEqual(self.queue.model_config(), self.candidate)
        with patch("local_worker.model_setup.backend_for") as backend:
            self.assertTrue(rollback(self.queue)["changed"])
            self.assertEqual(backend.return_value.describe.call_count, 2)
        self.assertEqual(self.queue.model_config(), DEFAULT_CONFIG)
