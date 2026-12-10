"""Check and change local model profiles without changing MCP registration."""
from pathlib import Path

from .benchmark import BENCHMARK_VERSION, JOBS, report
from .inference import MODES, backend_for, config_id, load_config
from .ollama_api import probe_model
from .server import Queue, atomic_json, lock, read_json


def check_models(config):
    checks = {}
    for mode in MODES:
        probe = probe_model(mode, config["profiles"][mode])
        protocol = probe["native_tool_round_trip"] if probe["model"]["native_tools"] else probe["structured_json_verified"]
        allocated = probe["allocated_context"]
        context = probe["context_probe"]["retrieval_verified"] and (
            allocated is None or allocated >= config["profiles"][mode]["num_ctx"])
        configured = config["profiles"][mode]["think"]
        thinking = configured is None or probe["thinking_observed"] == (configured is not False)
        checks[mode] = {**probe, "compatible": bool(protocol and context and thinking)}
    return {"model_config_id": config_id(config), "profiles": checks,
            "compatible": all(probe["compatible"] for probe in checks.values())}


def replace_config(queue, target, *, previous_expected=None):
    active = queue.base / "model-profiles.json"
    backup = queue.base / "model-profiles.previous.json"
    with lock(queue.lock):
        if previous_expected is not None and load_config(backup) != previous_expected:
            raise ValueError("The rollback profile changed during verification. Try again.")
        current = queue.model_config()
        if current == target:
            return {"changed": False, "model_config_id": config_id(current)}
        older = load_config(backup) if backup.is_file() else None
        atomic_json(backup, current)
        try:
            atomic_json(active, target)
        except OSError:
            if older is not None:
                atomic_json(backup, older)
            else:
                backup.unlink(missing_ok=True)
            raise
    return {"changed": True, "model_config_id": config_id(target), "previous": str(backup)}


def activate(queue, target, receipt_path):
    receipt = read_json(Path(receipt_path))
    jobs = receipt.get("cases", {})
    if (receipt.get("passed") is not True or receipt.get("model_config_id") != config_id(target)
            or receipt.get("benchmark_version") != BENCHMARK_VERSION or jobs.keys() != JOBS):
        raise ValueError("Provide a passing six-case benchmark report for this exact configuration")
    candidate = Queue(queue.base, model_config=target)
    verified = report(candidate, Path(receipt["root"]), {job: item["task_id"] for job, item in jobs.items()})
    if not verified["passed"]:
        raise ValueError("The recorded benchmark could not be independently verified")
    checks = check_models(target)
    if not checks["compatible"]:
        raise ValueError("A model profile failed its tool protocol or context check")
    for job, entry in verified["cases"].items():
        mode = job.split("-")[0]
        model = checks["profiles"][mode]["model"]
        if not model["digest"] or model["digest"] != entry["model_digest"]:
            raise ValueError(f"{mode}: model digest changed since the benchmark. Run it again.")
    return replace_config(queue, target)


def rollback(queue):
    backup = queue.base / "model-profiles.previous.json"
    if not backup.is_file():
        raise ValueError("No previous active model configuration is recorded")
    previous = load_config(backup)
    backend = backend_for(previous["backend"])
    for profile in previous["profiles"].values():
        backend.describe(profile)
    return replace_config(queue, previous, previous_expected=previous)
