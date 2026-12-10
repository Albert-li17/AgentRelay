"""Install and operate the user-scoped Local Worker."""
import argparse
import json
import os
import platform
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

from .adapters import Launch, codex_executable
from .adapters.codex import CodexAdapter, matches, registered_worker
from .benchmark import contract_for_case, run_benchmark
from .inference import DEFAULT_MODE, MODES, config_id, load_config
from .model_setup import activate, check_models, rollback
from .ollama_api import probe_model
from .isolation import Deadline, GIT_ENV, probe, sandbox, system_tool
from .server import PROFILES, Queue, TERMINAL, lock, mcp
from .settings import VERSION, default_data_dir, legacy_data_dir, prepare_directory
from .verify import mcp_transport, offline


def wait_for(queue, task_id):
    while True:
        state = queue.state(task_id)
        if state["status"] in TERMINAL:
            return queue.result(task_id)
        time.sleep(2)


def live_smoke(queue, mode=DEFAULT_MODE, *, mcp_tool=None):
    directory = Path(tempfile.mkdtemp(prefix="local-worker-validation-")).resolve()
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
    profile = queue.model_config()["profiles"][mode]
    reports = []
    cases = [(creation, "A"), (repair, "B")]
    try:
        for project, case in cases:
            contract = contract_for_case(f"{mode}-{case}", project)
            queue.authorize(str(project), contract["scope"]["read"], "test",
                            test_command=contract["validation"][0]["argv"])
            queued = (mcp_tool("delegate_task", {"contract": contract}) if mcp_tool
                      else queue.submit_contract(contract))
            task_id = queued["task_id"]
            result = wait_for(queue, task_id)
            if mcp_tool:
                result = mcp_tool("get_task_result", {"task_id": task_id})
            verified = False
            if (result["status"] == "succeeded" and result.get("patch")
                    and result.get("model", "").casefold() == profile["model"].casefold()
                    and result.get("tool_protocol") in {"native", "json"} and result.get("mode") == mode
                    and result.get("tool_call_count", 0) >= 3):
                patch = result["patch"]
                subprocess.run([system_tool("git"), "apply", "--check", "-p2", patch["path"]],
                               cwd=project, env=GIT_ENV, check=True, timeout=10)
                subprocess.run([system_tool("git"), "apply", "-p2", patch["path"]],
                               cwd=project, env=GIT_ENV, check=True, timeout=10)
                rc, output, _ = sandbox(project, [system_tool("python3"), "-m", "unittest", "discover", "-v"])
                if case == "A":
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
        for project, _ in cases:
            queue.revoke(str(project))
    return {"project_root": str(directory), "via_codex": mcp_tool is not None, "mode": mode,
            "verified": all(r["verified"] for r in reports)
            and len(reports) == 2, "scenarios": reports}


def doctor(data_dir):
    executable = codex_executable()
    report = {
        "platform": platform.system(), "architecture": platform.machine(),
        "wsl": "microsoft" in platform.release().casefold(),
        "python": sys.executable, "data_directory": str(data_dir),
        "system_tools": {name: system_tool(name, required=False)
                         for name in ("bwrap", "git", "prlimit", "python3", "node")},
        "ollama_cli": shutil.which("ollama"),
        "clients": ["codex"] if executable else [],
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


def self_test():
    with tempfile.TemporaryDirectory(prefix="local-worker-self-test-") as directory:
        queue = Queue(Path(directory).resolve() / "state")
        return {"offline": offline(), "mcp_transport": mcp_transport(queue)}


def codex_setup(args, data_dir):
    command = args.command
    if command == "doctor":
        report = doctor(data_dir)
        return report, int(report["sandbox"] != "ready")
    if command in {"unregister", "unregister-codex"}:
        with lock(prepare_directory(data_dir) / "setup.lock"):
            result = CodexAdapter().unregister(Launch(data_dir))
        return ({"codex": result} if command == "unregister" else result), 0
    report = doctor(data_dir)
    if report["sandbox"] != "ready":
        return report, 1
    if command == "setup" and (args.client == "none" or (args.client == "auto" and not report["clients"])):
        report["integrations"] = {}
        return report, 0
    with lock(prepare_directory(data_dir) / "setup.lock"):
        result = CodexAdapter().install(Launch(data_dir))
    if command == "setup":
        report["integrations"] = {"codex": result}
        return report, 0
    return result, 0


def models_command(queue, args):
    if args.action == "show":
        config = queue.model_config()
        return {"model_config_id": config_id(config), **config}, 0
    if args.action == "check":
        result = check_models(load_config(args.config) if args.config else queue.model_config())
        return result, int(not result["compatible"])
    if args.action == "activate":
        return activate(queue, load_config(args.config), args.report), 0
    return rollback(queue), 0


def dispatch(args, data_dir):
    command = args.command
    if command in {"doctor", "setup", "install-codex", "unregister-codex", "unregister"}:
        return codex_setup(args, data_dir)
    if command == "self-test":
        return self_test(), 0
    queue = Queue(prepare_directory(data_dir) / "state")
    if command == "serve":
        mcp(queue)
        return None, 0
    if command == "models":
        return models_command(queue, args)
    if command == "probe":
        result = probe_model(args.mode, queue.model_config()["profiles"][args.mode])
        return result, int(not (result["native_tool_round_trip"] or result["structured_json_verified"]))
    if command == "benchmark":
        candidate = Queue(queue.base, model_config=load_config(args.model_config)) if args.model_config else queue
        result = run_benchmark(candidate)
        return result, int(not result["passed"])
    if command == "live-smoke":
        result = live_smoke(queue, args.mode)
        return result, int(not result["verified"])
    if command == "verify-codex":
        from .adapters.codex_verify import codex_client

        executable = codex_executable()
        if executable is None:
            raise ValueError("Codex was not found on PATH or in ~/.local/bin")
        if not matches(registered_worker(executable), Launch(data_dir).argv):
            raise ValueError("Codex's user registration does not match this Worker data directory")
        result = codex_client(executable, queue, live=(
            lambda tool: live_smoke(queue, args.mode, mcp_tool=tool)) if args.live else None)
        return result, int(args.live and not result["verified"])
    commands = {
        "authorize": lambda: queue.authorize(args.project, args.allow, args.permissions,
                                             test_command=args.test_command),
        "revoke": lambda: queue.revoke(args.project),
        "trust-root": lambda: queue.trust_root(args.root),
        "untrust-root": lambda: queue.untrust_root(args.root),
        "roots": queue.list_roots,
        "status": queue.status,
        "projects": queue.policies,
    }
    return commands[command](), 0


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
    authorize.add_argument("--test-command", type=json.loads, metavar="JSON_ARGV",
                           help="Fix the authorized test argv for this project")
    revoke = sub.add_parser("revoke", help="Remove project authorization and cancel its jobs")
    revoke.add_argument("project")
    trust = sub.add_parser("trust-root", help="Allow explicit project grants beneath a directory")
    trust.add_argument("root")
    untrust = sub.add_parser("untrust-root", help="Remove a configured root and revoke its project grants")
    untrust.add_argument("root")
    sub.add_parser("roots", help="List default and configured project roots")
    for command in ("status", "projects", "install-codex", "unregister-codex", "self-test", "doctor", "serve"):
        sub.add_parser(command)
    sub.add_parser("setup", help="Check isolation and configure Codex when available").add_argument(
        "--client", choices=("auto", "codex", "none"), default="auto")
    sub.add_parser("unregister", help="Remove the managed Codex integration").add_argument(
        "--client", choices=("codex",), default="codex")
    bench = sub.add_parser("benchmark", help="Run the six isolated TEC fixtures")
    bench.add_argument("--model-config", type=Path, help="Test candidate profiles without activating them")
    models = sub.add_parser("models", help="Inspect, validate, activate or roll back model profiles")
    actions = models.add_subparsers(dest="action", required=True)
    actions.add_parser("show", help="Display the effective profiles")
    check = actions.add_parser("check", help="Probe both tool protocols and context settings")
    check.add_argument("--config", type=Path)
    select = actions.add_parser("activate", help="Activate a previously benchmarked configuration")
    select.add_argument("--config", type=Path, required=True)
    select.add_argument("--report", type=Path, required=True)
    actions.add_parser("rollback", help="Restore the previous working configuration")
    for command in ("probe", "live-smoke", "verify-codex"):
        action = sub.add_parser(command)
        action.add_argument("--mode", choices=MODES, default=DEFAULT_MODE)
        if command == "verify-codex":
            action.add_argument("--live", action="store_true",
                                help="Run the configured local model's edit/test/repair checks through Codex")
    args = parser.parse_args()
    data_dir = args.data_dir.expanduser().absolute()
    try:
        if sys.platform != "linux":
            raise RuntimeError("Run Local Worker inside Linux, WSL2 or a Linux VM with user namespaces")
        result, code = dispatch(args, data_dir)
        if result is not None:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        return code
    except (OSError, ValueError, RuntimeError, Deadline, subprocess.SubprocessError) as exc:
        print(f"local-worker: {exc}", file=sys.stderr)
        return 1
