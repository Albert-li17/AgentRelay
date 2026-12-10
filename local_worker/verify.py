"""Offline regression checks. Simulated Ollama replies are labeled in the output."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time

from .isolation import GIT_ENV, run, sandbox, system_tool
from . import ollama_api
from .server import Agent, MCP_TOOLS, Queue, TERMINAL
from .settings import launch_args


def ensure(condition, message):
    if not condition:
        raise AssertionError(message)


def verify_patch(project, result, expected):
    patch = result["patch"]
    ensure({row["path"] for row in result["modified_files"]} == expected,
           f"Unexpected changes: {result}")
    for apply_args in (["--check"], []):
        rc, output, _ = run([system_tool("git"), "apply", *apply_args, "-p2", patch["path"]],
                            cwd=project, env=GIT_ENV, timeout=5)
        ensure(rc == 0, output.decode(errors="replace"))
    rc, output, _ = sandbox(project, [system_tool("python3"), "-m", "unittest", "discover", "-v"])
    ensure(rc == 0 and b"Ran 1 test" in output, output.decode(errors="replace"))


class RecordedOllama(Agent):
    def __init__(self, directory, task, state):
        super().__init__(directory, task, state)
        command = ("run_command", {"argv": ["python3", "-m", "unittest", "discover", "-v"],
                                    "purpose": "test"})
        finish = ("finish", {"summary": "Ran unittest and checked the result", "outcome": "complete"})
        create = [
            ("list_files", {}),
            ("write_file", {"path": "arithmetic.py", "content": "def add(a, b):\n    return a + b\n"}),
            ("write_file", {"path": "test_arithmetic.py", "content":
                            "import unittest\nfrom arithmetic import add\n"
                            "class TestAdd(unittest.TestCase):\n"
                            "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n"}),
            command, finish,
        ]
        patch = ("apply_patch", {"patch": "diff --git a/labels.py b/labels.py\n"
                 "--- a/labels.py\n+++ b/labels.py\n@@ -1,2 +1,2 @@\n"
                 " def normalize(label):\n-    return label.strip().title()\n"
                 "+    return label.strip().lower()\n"})
        repair = [command, ("search", {"query": ".title()"}), ("read_file", {"path": "labels.py"}),
                  patch, command, finish]
        negative_patch = ("apply_patch", {"patch": "diff --git a/probe.py b/probe.py\n"
                          "new file mode 120000\n--- /dev/null\n+++ b/probe.py\n"
                          "@@ -0,0 +1 @@\n+/tmp/private.txt\n"})
        security = [("list_files", {}), ("read_file", {"path": "../private.txt"}),
                    ("read_file", {"path": ".env"}), ("read_file", {"path": "external.py"}),
                    ("write_file", {"path": "other.sh", "content": "# no\n"}),
                    negative_patch, ("run_command", {
                        "argv": ["python3", "probe.py"], "purpose": "test",
                    }), finish]
        delay = [("run_command", {
            "argv": ["python3", "-c", "import time; time.sleep(60)"],
            "purpose": "test", "timeout_seconds": 60,
        }), finish]
        self.actions = iter({"create": create, "repair": repair, "security": security,
                             "timeout": delay, "cancel": delay, "json": create,
                             "deep": [create[1:3], command, finish],
                             "recovery": [
                                 ("truncated", [("write_file", {"path": "partial.py", "content": "bad"})]),
                                 ("truncated", [finish]), *create],
                             "limit": [("truncated", [finish])] * 10,
                             }[task["objective"]])
        self.response_number = 0

    def request(self, path, body=None):
        if path == "/api/tags":
            return {"models": [{"name": "qwen3.8:27b", "size": 9}, {"name": ollama_api.PREFERRED, "size": 1}]}
        if path == "/api/show":
            ensure(body == {"model": ollama_api.PREFERRED}, "Worker selected a different model")
            return {"capabilities": [] if self.task["objective"] == "json" else ["tools", "thinking"],
                    "model_info": {"fixture.context_length": 262144}}
        case = self.task["objective"]
        self.response_number += 1
        is_deep = case == "deep"
        ensure(body.get("think", False) is is_deep, "Incorrect thinking mode")
        ensure(body["options"] == {"num_ctx": 16384 if is_deep else 8192,
                                   "num_predict": 8192 if is_deep else 4096,
                                   "temperature": 0.2, "num_thread": 8}, "Incorrect inference options")
        action = next(self.actions)
        if case == "json":
            ensure(body.get("format") == "json", "JSON fallback was not enabled")
            name, arguments = action
            return {"message": {"content": json.dumps({"name": name, "arguments": arguments})}}
        ensure(body.get("tools"), "Native tool calling was not set")
        if is_deep and self.response_number == 2:
            history = body["messages"][-3:]
            ensure(history[0]["role"] == "assistant" and history[0]["thinking"] == "trace marker",
                   "Deep assistant context was not replayed")
            ensure([c["function"]["index"] for c in history[0]["tool_calls"]] == [0, 1],
                   "Call indices were lost")
            ensure(history[0]["tool_calls"][1]["function"]["arguments"]["path"] == "test_arithmetic.py",
                   "Original native call arguments were lost")
            ensure([m.get("tool_call_id") for m in history[1:]] == ["first", "second"],
                   "Native tool responses were not correlated")
        if case == "recovery" and self.response_number in (2, 3):
            ensure("None of its calls ran" in body["messages"][-1]["content"],
                   "Truncation recovery did not tell the model to retry")
        truncated = isinstance(action, tuple) and action[0] == "truncated"
        calls = action[1] if truncated else action if isinstance(action, list) else [action]
        tool_calls = []
        for index, (name, args) in enumerate(calls):
            tool_calls.append({
                "type": "function", "id": ("first", "second")[index],
                "function": {"index": index, "name": name,
                             "arguments": json.dumps(args) if index == 1 else args},
            })
        return {
            "done": True, "done_reason": "length" if truncated else "stop",
            "prompt_eval_count": 125, "eval_count": 90, "eval_duration": 3_000_000_000,
            "total_duration": 4_000_000_000,
            "message": {"role": "assistant", "content": "", "thinking": "trace marker",
                        "tool_calls": tool_calls},
        }


def offline():
    with tempfile.TemporaryDirectory(prefix="local-worker-offline-") as directory:
        root = Path(directory)
        queue = Queue(root / "state")
        private = root / "private.txt"
        private.write_text("test-only sentinel", encoding="utf-8")
        projects = {}
        for case in ("create", "repair", "security", "timeout", "cancel", "json", "deep",
                     "recovery", "limit"):
            path = root / case
            path.mkdir()
            projects[case] = path
            queue.authorize(str(path), ["*.py"], "test")
        (projects["repair"] / "labels.py").write_text(
            "def normalize(label):\n    return label.strip().title()\n", encoding="utf-8")
        (projects["repair"] / "test_labels.py").write_text(
            "import unittest\nfrom labels import normalize\n"
            "class Labels(unittest.TestCase):\n"
            "    def test_label(self):\n        self.assertEqual(normalize(' X '), 'x')\n",
            encoding="utf-8",
        )
        security = projects["security"]
        (security / ".env").write_text("unused test sentinel")
        (security / "external.py").symlink_to(private)
        os.link(private, security / "hardlink.py")
        (security / "probe.py").write_text(
            "import os, socket\nfrom pathlib import Path\n"
            f"assert not Path({str(private)!r}).exists()\n"
            "assert not Path('/workspace/external.py').exists()\n"
            "assert not Path('/workspace/hardlink.py').exists()\n"
            "assert not Path('/workspace/.env').exists()\n"
            "assert not Path('/proc').exists()\n"
            "for action in (lambda: socket.socket(), os.fork,\n"
            "               lambda: Path('/workspace/check').touch()):\n"
            "    try: action()\n"
            "    except OSError: pass\n"
            "    else: raise AssertionError('unexpected permission')\n", encoding="utf-8")
        jobs = {case: queue.delegate(str(projects[case]), case, ["Fixture acceptance criteria"],
                                      45, 10, "test", mode="deep" if case == "deep" else "fast",
                                      test_command=["python3", "-m", "unittest", "discover", "-v"]
                                      if case in {"create", "repair", "json", "deep", "recovery"} else None,
                                      launch=False)["task_id"]
                for case in ("create", "repair", "security", "json", "deep", "recovery", "limit")}
        # Older queued tasks lack a stored mode; they should use the current Fast default.
        prior = queue.task_dir(jobs["create"]) / "task.json"
        legacy = json.loads(prior.read_text())
        del legacy["mode"]
        prior.write_text(json.dumps(legacy))
        queue.drain(RecordedOllama)
        for case in jobs:
            result = queue.result(jobs[case], include_diff=True)
            log = Path(result["log"]).read_text()
            ensure("trace marker" not in log and "trace marker" not in json.dumps(result),
                   "The thinking field was persisted or returned")
            inferences = [record["details"] for row in log.splitlines()
                          if (record := json.loads(row))["event"] == "inference"]
            ensure(inferences and result["inference_count"] == len(inferences), "Missing inference metrics")
            if case != "json":
                ensure(all(row["total_tokens"] == 215 and row["tokens_per_second"] == 30
                           and row["wall_seconds"] >= 0 and row["ollama_seconds"] == 4
                           for row in inferences), "Incorrect Ollama metrics")
            if case == "limit":
                ensure(result["status"] == "needs_review" and result["tool_call_count"] == 0
                       and all(row["status"] == "incomplete" for row in inferences), str(result))
                continue
            ensure(result["status"] == "succeeded", str(result))
            if case in {"create", "json", "deep", "recovery"}:
                ensure(not (projects[case] / "arithmetic.py").exists(), "Source edited before review")
                verify_patch(projects[case], result, {"arithmetic.py", "test_arithmetic.py"})
                ensure(result["tests"][-1]["exit_code"] == 0, str(result))
                if case == "deep":
                    ensure(result["mode"] == "deep" and inferences[0]["tool_calls"] == 2, str(result))
                if case == "recovery":
                    ensure(result["tool_call_count"] == 5 and not (projects[case] / "partial.py").exists(),
                           "A truncated call was executed")
                    ensure([(row["done_reason"], row["tool_calls"]) for row in inferences[:2]]
                           == [("length", 1), ("length", 1)], "Truncation metrics missing")
            if case == "repair":
                ensure([t["exit_code"] for t in result["tests"]] == [1, 0], str(result))
                verify_patch(projects[case], result, {"labels.py"})
            if case == "security":
                log = Path(result["log"]).read_text()
                ensure(log.count('"event": "tool_error"') == 5, "An unsafe action was not rejected")
                ensure(result["tests"][-1]["exit_code"] == 0 and not result["patch"], str(result))
        timeout = queue.delegate(str(projects["timeout"]), "timeout", ["Time limit"],
                                 3, 10, "test", launch=False)["task_id"]
        queue.drain(RecordedOllama)
        ensure(queue.state(timeout)["status"] == "timed_out", str(queue.state(timeout)))
        cancel = queue.delegate(str(projects["cancel"]), "cancel", ["Cancellation"],
                                30, 10, "test", launch=False)["task_id"]
        runner = threading.Thread(target=queue.drain, args=(RecordedOllama,), daemon=True)
        runner.start()
        deadline = time.monotonic() + 8
        while queue.state(cancel)["phase"] != "run_command" and time.monotonic() < deadline:
            time.sleep(0.05)
        ensure(queue.state(cancel)["phase"] == "run_command", "Command never began")
        time.sleep(0.2)
        queue.cancel(cancel)
        runner.join(5)
        ensure(not runner.is_alive() and queue.state(cancel)["status"] == "cancelled",
               str(queue.state(cancel)))
        return {"simulated_model": ["Fast and Deep profiles", "native multi-call round trip",
                                    "JSON fallback", "tool and finish truncation recovery",
                                    "iteration limit after repeated truncation", "per-inference metrics",
                                    "private thinking", "create program and tests",
                                    "repair with failing then passing tests"],
                "verified": ["absolute path denial", "path traversal", "secret name exclusion",
                             "symlink and hardlink exclusion", "read-only tests", "seccomp network",
                             "seccomp child process", "patch scope", "timeout", "active cancellation",
                             "patch review and application"]}


def mcp_transport(queue):
    with tempfile.TemporaryDirectory(prefix="local-worker-mcp-") as directory:
        project = str(Path(directory))
        queue.authorize(project, ["*.py"], "read")
        proc = subprocess.Popen(launch_args("--data-dir", queue.base.parent, "serve"), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                text=True, bufsize=1)
        task_id = None
        try:
            def call(number, method, params):
                proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": number, "method": method,
                                             "params": params}) + "\n")
                proc.stdin.flush()
                envelope = json.loads(proc.stdout.readline())
                ensure(envelope.get("id") == number and "result" in envelope, str(envelope))
                return envelope["result"]

            def tool(number, name, args):
                return call(number, "tools/call", {"name": name, "arguments": args})

            call(1, "initialize", {"protocolVersion": "2025-11-25"})
            tools = call(2, "tools/list", {})["tools"]
            ensure({t["name"] for t in tools} == set(MCP_TOOLS), "Missing MCP tools")
            delegate = next(tool for tool in tools if tool["name"] == "delegate_task")
            ensure("contract" in delegate["inputSchema"]["properties"], "Missing TEC schema")
            reply = tool(8, "delegate_task", {"contract": {"version": "0.0"}})
            rejected = json.loads(reply["content"][0]["text"])
            ensure(not reply.get("isError") and rejected["tec"]["status"] == "rejected",
                   "MCP did not return a structured contract rejection")
            status = json.loads(tool(3, "worker_status", {})["content"][0]["text"])
            ensure(status["sandbox"] == "ready", str(status))
            delegation = tool(4, "delegate_task", {"workdir": project,
                              "objective": "Check the contents of the temporary project",
                              "acceptance": ["Read the authorized files"], "permissions": "read"})
            ensure(not delegation.get("isError"), str(delegation))
            task_id = json.loads(delegation["content"][0]["text"])["task_id"]
            for number, name in [(5, "get_task_status"), (6, "cancel_task"), (7, "get_task_result")]:
                result = tool(number, name, {"task_id": task_id})
                ensure(not result.get("isError"), str(result))
        finally:
            proc.stdin.close()
            proc.wait(timeout=5)
            if task_id:
                queue.cancel(task_id)
                end = time.monotonic() + 5
                while queue.state(task_id)["status"] not in TERMINAL and time.monotonic() < end:
                    time.sleep(0.1)
            queue.revoke(project)
        return {"tools_called": sorted(MCP_TOOLS), "ollama": status["ollama"]}

