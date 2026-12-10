"""Install and operate the user-scoped Local Worker."""
import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import time

from .adapters import Launch, SERVER_NAME, adapters, client_executable, integrate
from .isolation import Deadline, GIT_ENV, probe, sandbox, system_tool
from .ollama_api import DEFAULT_MODE, MODES, probe_model
from .server import PROFILES, Queue, TERMINAL, atomic_json, lock, mcp
from .settings import VERSION, default_data_dir, legacy_data_dir, load_settings, prepare_directory
from .verify import mcp_transport, offline


def wait_for(queue, task_id):
    while True:
        state = queue.state(task_id)
        if state["status"] in TERMINAL:
            return queue.result(task_id)
        time.sleep(2)


def live_smoke(queue, mode=DEFAULT_MODE, *, mcp_tool=None):
    directory = Path(tempfile.mkdtemp(prefix="local-worker-validation-"))
    creation = directory / "creation"
    repair = directory / "repair"
    creation.mkdir()
    repair.mkdir()
    (repair / "labels.py").write_text(
        "def normalize(label):\n    return label.strip().title()\n", encoding="utf-8")
    (repair / "test_labels.py").write_text(
        "import unittest\nfrom labels import normalize\n\n"
        "class LabelTest(unittest.TestCase):\n"
        "    def test_normalize(self):\n"
        "        self.assertEqual(normalize('  HELLO  '), 'hello')\n", encoding="utf-8")
    reports = []
    cases = [
        (creation, "Create arithmetic.py exposing clamp(value, lower, upper) and "
         "test_arithmetic.py using unittest. Run the tests through tool calling.",
         ["Clamp handles values below, inside and above its bounds.",
          "The test file covers all three cases and python3 -m unittest discover -v passes."]),
        (repair, "Run the existing unittest to reproduce the bug. Identify and fix it in labels.py. "
         "Keep the original test and run it again.",
         ["The test initially fails. normalize strips whitespace and lowercases text.",
          "The original test passes after the fix."]),
    ]
    try:
        for index, (project, objective, acceptance) in enumerate(cases):
            patterns = ["*.py"] if index == 0 else ["labels.py", "test_labels.py"]
            queue.authorize(str(project), patterns, "test")
            args = {"workdir": str(project), "objective": objective, "acceptance": acceptance,
                    "timeout_seconds": 1200, "max_iterations": 16, "permissions": "test",
                    "mode": mode}
            queued = mcp_tool("delegate_task", args) if mcp_tool else queue.delegate(**args)
            task_id = queued["task_id"]
            result = wait_for(queue, task_id)
            if mcp_tool:
                result = mcp_tool("get_task_result", {"task_id": task_id})
            verified = False
            if (result["status"] == "succeeded" and result.get("patch")
                    and result.get("model")
                    and result.get("tool_protocol") == "native" and result.get("mode") == mode
                    and result.get("tool_call_count", 0) >= 3):
                patch = result["patch"]
                subprocess.run([system_tool("git"), "apply", "--check", "-p2", patch["path"]],
                               cwd=project, env=GIT_ENV, check=True, timeout=10)
                subprocess.run([system_tool("git"), "apply", "-p2", patch["path"]],
                               cwd=project, env=GIT_ENV, check=True, timeout=10)
                rc, output, _ = sandbox(project, [system_tool("python3"), "-m", "unittest", "discover", "-v"])
                if index == 0:
                    expected = {"arithmetic.py", "test_arithmetic.py"}
                    history_ok = any(t["purpose"] == "test" and t["exit_code"] == 0
                                     for t in result["tests"])
                    acceptance_rc, _, _ = sandbox(project, [system_tool("python3"), "-c",
                        "from arithmetic import clamp; "
                        "assert [clamp(n, 2, 4) for n in (1, 3, 5)] == [2, 3, 4]"])
                    history_ok = history_ok and acceptance_rc == 0
                else:
                    expected = {"labels.py"}
                    history = [t["exit_code"] for t in result["tests"] if t["purpose"] == "test"]
                    history_ok = bool(history and history[-1] == 0 and any(history[:-1]))
                verified = (rc == 0 and b"Ran 0 tests" not in output and history_ok
                            and expected == {entry["path"] for entry in result["modified_files"]})
            reports.append({"scenario": project.name, "verified": verified, "result": result})
    finally:
        for project, _, _ in cases:
            queue.revoke(str(project))
    return {"project_root": str(directory), "via_codex": mcp_tool is not None, "mode": mode,
            "verified": all(r["verified"] for r in reports)
            and len(reports) == 2, "scenarios": reports}


def check_platform():
    if sys.platform != "linux":
        raise RuntimeError("Run Local Worker inside Linux, WSL2 or a Linux VM with user namespaces")


def doctor(data_dir):
    report = {
        "platform": platform.system(), "architecture": platform.machine(),
        "wsl": "microsoft" in platform.release().casefold(),
        "python": sys.executable, "data_directory": str(data_dir),
        "system_tools": {name: system_tool(name, required=False)
                         for name in ("bwrap", "git", "prlimit", "python3", "node")},
        "ollama_cli": shutil.which("ollama"),
        "clients": sorted(name for name, adapter in adapters().items() if adapter.available()),
    }
    legacy = legacy_data_dir()
    if data_dir != legacy and (legacy / "server.py").is_file():
        report["legacy_installation"] = str(legacy)
    missing = [name for name, path in report["system_tools"].items() if not path and name != "node"]
    if missing:
        report["sandbox"] = "missing system dependencies: " + ", ".join(missing)
        return report
    with tempfile.TemporaryDirectory(prefix="local-worker-doctor-") as directory:
        try:
            probe(Path(directory))
            report["sandbox"] = "ready"
        except (OSError, RuntimeError, Deadline) as exc:
            report["sandbox"] = f"unavailable: {exc}"
    return report


def configure(queue, args):
    path = queue.data_dir / "settings.json"
    with lock(queue.base / "settings.lock"):
        current = load_settings(queue.data_dir)
        proposed = {
            "model": current.model if args.model is None else None if args.model == "auto" else args.model,
            "port": current.port if args.port is None else args.port,
            "threads": current.threads if args.threads is None else args.threads or None,
            "project_roots": [str(root) for root in current.project_roots]
            if args.project_root is None else args.project_root,
        }
        # Parse against the same schema the MCP server uses before replacing settings.
        with tempfile.TemporaryDirectory(dir=queue.data_dir) as directory:
            candidate = Path(directory)
            atomic_json(candidate / path.name, proposed)
            load_settings(candidate)
        atomic_json(path, proposed)
    return proposed


def self_test():
    with tempfile.TemporaryDirectory(prefix="local-worker-self-test-") as directory:
        queue = Queue(Path(directory) / "worker" / "state")
        return {"offline": offline(), "mcp_transport": mcp_transport(queue)}


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--data-dir", type=Path, default=default_data_dir(),
                        help="Use this user-local data directory (before the subcommand)")
    sub = parser.add_subparsers(dest="command", required=True)
    authorize = sub.add_parser("authorize", help="Authorize a specific project's file patterns")
    authorize.add_argument("project")
    authorize.add_argument("--allow", action="append", required=True)
    authorize.add_argument("--permissions", choices=PROFILES, default="test")
    sub.add_parser("revoke", help="Remove project authorization and cancel its jobs").add_argument("project")
    for command in ("status", "projects", "install-codex", "unregister-codex", "install-claude",
                    "unregister-claude", "verify-claude", "self-test", "doctor", "mcp-config", "serve"):
        sub.add_parser(command)
    sub.add_parser("setup", help="Check isolation and install the detected or selected adapter").add_argument(
        "--client", default="auto", help="auto, codex, claude, none, or an installed adapter")
    sub.add_parser("unregister", help="Remove one installed client integration").add_argument(
        "--client", required=True)
    settings = sub.add_parser("configure", help="Set local Ollama options and additional project roots")
    settings.add_argument("--model", help="Local Qwen tag, or auto")
    settings.add_argument("--port", type=int, help="Ollama port on 127.0.0.1")
    settings.add_argument("--threads", type=int, help="Thread count, or 0 for Ollama's default")
    roots = settings.add_mutually_exclusive_group()
    roots.add_argument("--project-root", action="append", help="Replace additional project roots")
    roots.add_argument("--clear-project-roots", action="store_const", const=[], dest="project_root")
    for command in ("probe", "live-smoke", "verify-codex"):
        action = sub.add_parser(command)
        action.add_argument("--mode", choices=MODES, default=DEFAULT_MODE)
        if command == "verify-codex":
            action.add_argument("--live", action="store_true", help="Also run the real Qwen edit/test/repair checks")
    args = parser.parse_args()
    data_dir = args.data_dir.expanduser().absolute()
    try:
        check_platform()
        result, code = dispatch(args, data_dir)
        if result is not None:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        return code
    except (OSError, ValueError, RuntimeError, Deadline, subprocess.SubprocessError) as exc:
        print(f"local-worker: {exc}", file=sys.stderr)
        return 1


def dispatch(args, data_dir):
    command = args.command
    if command == "doctor":
        result = doctor(data_dir)
        return result, int(result["sandbox"] != "ready")
    if command == "mcp-config":
        return {"mcpServers": {SERVER_NAME: Launch(data_dir).stdio()}}, 0
    if command == "self-test":
        return self_test(), 0
    if command in {"setup", "install-codex", "install-claude"}:
        report = doctor(data_dir)
        if report["sandbox"] != "ready":
            return report, 1
        if command == "setup":
            integrations = integrate("install", args.client, data_dir) if args.client != "none" else {}
            report["integrations"] = integrations
            return report, int(any("error" in result for result in integrations.values()))
        client = command.removeprefix("install-")
        return integrate("install", client, data_dir)[client], 0
    if command.startswith("unregister"):
        client = args.client if command == "unregister" else command.removeprefix("unregister-")
        result = integrate("unregister", client, data_dir)
        return (result if command == "unregister" else result[client]), 0
    if command == "verify-claude":
        from .adapters.claude import ClaudeAdapter

        return ClaudeAdapter().verify(Launch(data_dir)), 0
    queue = Queue(prepare_directory(data_dir) / "state")
    if command == "serve":
        mcp(queue)
        return None, 0
    if command == "verify-codex":
        from .adapters.codex import matches, registered_worker
        from .adapters.codex_verify import codex_client

        executable = client_executable("codex")
        if executable is None:
            raise ValueError("Codex was not found on PATH or in ~/.local/bin")
        if not matches(registered_worker(executable), Launch(data_dir).argv):
            raise ValueError("Codex's user registration does not match this Worker data directory")
        result = codex_client(executable, queue, live=(
            lambda tool: live_smoke(queue, args.mode, mcp_tool=tool)) if args.live else None)
        return result, int(args.live and not result["verified"])
    if command == "probe":
        result = probe_model(args.mode, settings=queue.settings)
        return result, int(not result["native_tool_round_trip"])
    if command == "live-smoke":
        result = live_smoke(queue, args.mode)
        return result, int(not result["verified"])
    commands = {
        "status": queue.status, "projects": queue.policies,
        "authorize": lambda: queue.authorize(args.project, args.allow, args.permissions),
        "revoke": lambda: queue.revoke(args.project),
        "configure": lambda: configure(queue, args),
    }
    return commands[command](), 0
