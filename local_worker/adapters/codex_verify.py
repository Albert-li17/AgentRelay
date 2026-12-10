"""Exercise the Codex app-server integration without a cloud turn."""
from itertools import count
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

from . import SKILL_NAMES
from ..server import MCP_TOOLS, TERMINAL


def codex_client(codex_path, queue, *, live=None):
    """Exercise all five MCP tools through a fresh Codex process without a cloud turn."""
    import selectors
    with tempfile.TemporaryDirectory(prefix="local-worker-codex-") as directory:
        root = Path(directory)
        queue.authorize(str(root), ["*.py"], "read")
        task_id = None
        with tempfile.TemporaryFile() as stderr:
            process = subprocess.Popen(
                [str(codex_path), "app-server", "--strict-config"], cwd=root,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, bufsize=0,
            )
            pending = b""

            def request(number, method, params):
                nonlocal pending
                try:
                    process.stdin.write((json.dumps({"id": number, "method": method,
                                                     "params": params}) + "\n").encode())
                except BrokenPipeError as exc:
                    raise RuntimeError("The Codex app-server exited before processing the request") from exc
                deadline = time.monotonic() + 30
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    while time.monotonic() < deadline:
                        while b"\n" in pending:
                            line, pending = pending.split(b"\n", 1)
                            reply = json.loads(line)
                            if reply.get("id") == number:
                                if "error" in reply:
                                    raise RuntimeError(f"{method}: {reply['error'].get('message')}")
                                return reply["result"]
                        if not selector.select(max(0, deadline - time.monotonic())):
                            break
                        chunk = os.read(process.stdout.fileno(), 65536)
                        if not chunk:
                            break
                        pending += chunk
                stderr.seek(0)
                detail = stderr.read(4096).decode(errors="replace").strip().splitlines()[-2:]
                raise RuntimeError(f"Codex app-server did not answer {method}: {' '.join(detail)}")

            try:
                request(1, "initialize", {"clientInfo": {"name": "local_worker_verify", "version": "1"}})
                process.stdin.write(b'{"method":"initialized"}\n')
                skills = request(2, "skills/list", {"cwds": [str(root)], "forceReload": True})
                available = {
                    entry["name"]: entry["path"]
                    for row in skills.get("data", []) for entry in row.get("skills", [])
                    if entry.get("scope") == "user" and entry.get("enabled")
                    and entry.get("name") in SKILL_NAMES
                }
                missing = sorted(set(SKILL_NAMES) - available.keys())
                if missing:
                    raise RuntimeError(f"Global Skills missing from Codex: {', '.join(missing)}")
                thread = request(3, "thread/start", {"cwd": str(root), "ephemeral": True})
                thread_id = thread["thread"]["id"]
                listing = request(4, "mcpServerStatus/list", {
                    "threadId": thread_id, "serverName": "local-worker",
                })
                listed = {name for row in listing.get("data", []) for name in row.get("tools", {})}
                if not set(MCP_TOOLS) <= listed:
                    raise RuntimeError("The registered MCP did not provide all five tools")

                def tool(number, name, args):
                    response = request(number, "mcpServer/tool/call", {
                        "threadId": thread_id, "server": "local-worker", "tool": name,
                        "arguments": args,
                    })
                    if response.get("isError"):
                        raise RuntimeError(f"{name}: {response['content'][0]['text']}")
                    return json.loads(response["content"][0]["text"])

                backend = tool(5, "worker_status", {})
                delegated = tool(6, "delegate_task", {"workdir": str(root),
                                 "objective": "List authorized Python files in an empty temporary project",
                                 "acceptance": ["Report the empty project"], "permissions": "read"})
                task_id = delegated["task_id"]
                tool(7, "get_task_status", {"task_id": task_id})
                tool(8, "cancel_task", {"task_id": task_id})
                until = time.monotonic() + 8
                while queue.state(task_id)["status"] not in TERMINAL and time.monotonic() < until:
                    time.sleep(0.1)
                result = tool(9, "get_task_result", {"task_id": task_id})
                if result["status"] not in TERMINAL or "elapsed_seconds" not in result:
                    raise RuntimeError("The test job did not return its final result")
                report = {"skill": available["local-worker"], "mode_skills": {
                              name: available[name] for name in SKILL_NAMES[1:]},
                          "tools_called": sorted(MCP_TOOLS),
                          "backend": backend.get("ollama"), "test_job_status": result["status"]}
                if live:
                    ids = count(10)
                    report["live"] = live(lambda name, args: tool(next(ids), name, args))
                    report["verified"] = report["live"]["verified"]
                return report
            finally:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                if task_id:
                    queue.cancel(task_id)
                queue.revoke(str(root))
