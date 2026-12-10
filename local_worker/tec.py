"""Version 1 Task Execution Contract validation and result evidence."""
import hashlib
import json
from pathlib import Path
import re
import stat

from .workspace import inventory, parts_for

VERSION = "1.0"
BASE = Path(__file__).parent
REQUEST_SCHEMA = json.loads((BASE / "schemas/tec-v1-request.schema.json").read_text())
RESULT_SCHEMA = json.loads((BASE / "schemas/tec-v1-result.schema.json").read_text())
TRANSITIONS = {
    "submitted": {"validated", "rejected", "failed", "cancelled"},
    "validated": {"queued", "failed", "cancelled"},
    "queued": {"running", "failed", "cancelled"},
    "running": {"validating", "failed", "cancelled"},
    "validating": {"succeeded", "needs_review", "failed", "cancelled"},
}
RECOVERY = {
    "invalid_contract": "Correct the indicated contract field and submit the task again.",
    "authorization": "Ask the local operator to review the project grant or narrow the request.",
    "workspace_conflict": "Wait for the conflicting task, then capture a fresh snapshot.",
    "snapshot_mismatch": "Review concurrent changes and submit against a fresh snapshot.",
    "dependency": "Complete and integrate the required dependencies before resubmitting.",
    "sandbox": "Check the Worker sandbox on the host. Keep isolation enabled.",
    "inference": "Check the selected local model profile and Ollama availability.",
    "tool": "Inspect the local diagnostic event and correct the tool input or runtime.",
    "validation": "Review the failing or missing evidence and delegate a focused repair.",
    "budget": "Review partial work and split the remaining scope into smaller tasks.",
    "model_limit": "Use smaller operations or select a compatible tested profile.",
    "review": "Independently verify the remaining acceptance criteria before integrating.",
    "cancelled": "Submit a fresh contract if the work is still needed.",
}


class ContractError(ValueError):
    def __init__(self, message, category="invalid_contract"):
        super().__init__(message)
        self.category = category


def validate_schema(value, schema, field="contract"):
    """Validate the JSON Schema subset used by the shipped TEC schemas."""
    allowed = schema["type"]
    types = {"object": (dict,), "array": (list,), "string": (str,), "integer": (int,),
             "number": (int, float), "boolean": (bool,), "null": (type(None),)}
    kinds = [allowed] if isinstance(allowed, str) else allowed
    if not any(type(value) in types[kind] for kind in kinds):
        raise ContractError(f"{field}: expected {' or '.join(kinds)}")
    if "enum" in schema and value not in schema["enum"]:
        raise ContractError(f"{field}: expected one of {', '.join(schema['enum'])}")
    if isinstance(value, dict):
        missing = set(schema.get("required", [])) - value.keys()
        if missing:
            raise ContractError(f"{field}: missing {', '.join(sorted(missing))}")
        props = schema.get("properties", {})
        if value.keys() - props.keys() and schema.get("additionalProperties") is False:
            raise ContractError(f"{field}: unexpected fields; use {', '.join(props)}")
        for key in sorted(value.keys() & props.keys()):
            validate_schema(value[key], props[key], f"{field}.{key}")
    elif isinstance(value, list):
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", 100000):
            raise ContractError(f"{field}: invalid number of entries")
        for index, item in enumerate(value):
            validate_schema(item, schema["items"], f"{field}[{index}]")
    elif isinstance(value, str):
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", 100000):
            raise ContractError(f"{field}: invalid string length")
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            raise ContractError(f"{field}: invalid format")
    elif type(value) in (int, float):
        if not schema.get("minimum", -float("inf")) <= value <= schema.get("maximum", float("inf")):
            raise ContractError(f"{field}: value outside the supported range")


def scope_rule(rule, *, exact=False):
    base = rule[:-3] if not exact and rule.endswith("/**") else rule
    parts_for(base)
    if any(char in base for char in "*?["):
        raise ContractError("Use exact relative paths or a literal directory followed by /**")
    return base


def covers(rule, requested):
    if rule == requested or rule in ("*", "**"):
        return True
    if rule.endswith("/**") and not any(ch in rule[:-3] for ch in "*?["):
        return requested.startswith(rule[:-2])
    return False


def overlap(a, b):
    return covers(a, b) or covers(b, a)


def validate_request(contract):
    validate_schema(contract, REQUEST_SCHEMA)
    if not contract["objective"].strip():
        raise ContractError("Provide a nonblank objective")
    reads, writes = contract["scope"]["read"], contract["scope"]["write"]
    files = contract["deliverables"]["files"]
    rules = [*reads, *writes]
    for rule in rules:
        scope_rule(rule)
    constraints = contract["constraints"]
    exact = [*files, *contract["dependencies"]["files"],
             *constraints["protected_tests"], *constraints["allow_test_changes"]]
    for path in exact:
        scope_rule(path, exact=True)
        if not any(covers(rule, path) for rule in reads):
            raise ContractError(f"{path} is outside the declared read scope")
    writable = [*files, *constraints["allow_test_changes"]]
    for path in writable:
        if not any(covers(rule, path) for rule in writes):
            raise ContractError(f"{path} is outside the declared write scope")
    if any(not any(covers(read, write) for read in reads) for write in writes):
        raise ContractError("Every write scope must be covered by the read scope")
    if bool(writes) != bool(files) or bool(writes) != contract["deliverables"]["patch"]:
        raise ContractError("Write tasks require expected files and a patch; read-only tasks require neither")
    task_type = contract["task_type"]
    validations = contract["validation"]
    if task_type == "inspect" and (writes or validations or contract["permissions"] != "read"):
        raise ContractError("An inspect task requires read permission, empty write scope and no commands")
    if task_type in ("implement", "repair", "document") and not files:
        raise ContractError(f"{task_type} requires explicit changed-file deliverables")
    if contract["permissions"] == "read" and writes:
        raise ContractError("Write scopes require edit or test permission")
    if validations and contract["permissions"] != "test":
        raise ContractError("Validation commands require test permission")
    if task_type in ("implement", "repair", "test") and not any(c["kind"] == "test" for c in validations):
        raise ContractError(f"{task_type} requires at least one authorized test command")
    if set(constraints["protected_tests"]) & set(constraints["allow_test_changes"]):
        raise ContractError("A test cannot be both protected and explicitly writable")
    for group in (validations, contract["acceptance"]):
        if len(group) != len({item["id"] for item in group}):
            raise ContractError("Each validation or acceptance ID must be unique")
    command_ids = {command["id"] for command in validations}
    for criterion in contract["acceptance"]:
        kind, targets = criterion["check"], criterion["targets"]
        allowed = {"changes": set(files), "validation": command_ids,
                   "protected_tests": set(constraints["protected_tests"])}.get(kind)
        if kind == "review" and targets:
            raise ContractError("Manual review criteria use an empty targets list")
        if allowed is not None and (not targets or not set(targets) <= allowed):
            raise ContractError(f"Acceptance {criterion['id']} needs valid {kind} targets")
    return contract


def snapshot_id(directory, scope, check):
    digest = hashlib.sha256()
    for name, info in sorted(inventory(directory, scope, check).items()):
        check()
        entry = hashlib.sha256((directory / name).read_bytes()).hexdigest()
        record = [name, bool(info.st_mode & stat.S_IXUSR), entry]
        digest.update((json.dumps(record, separators=(",", ":"), ensure_ascii=True) + "\n").encode())
    return f"sha256:{digest.hexdigest()}"


def failure(category, message):
    return {"category": category, "message": message[:600] or category, "recovery": [RECOVERY[category]]}


def transition(state, target, at):
    current = state.get("status")
    if target not in TRANSITIONS.get(current, ()):
        raise ValueError(f"Illegal TEC transition: {current} to {target}")
    state["status"] = target
    state.setdefault("lifecycle", []).append({"status": target, "at": at})


def acceptance_evidence(contract, files, receipts, protected_preserved):
    verified = {item["id"] for item in receipts
                if item["exit_code"] == 0 and (item["kind"] == "check" or item["passed"])}
    output = []
    for item in contract["acceptance"]:
        kind = item["check"]
        targets = set(item["targets"])
        evidence = []
        if kind == "changes":
            evidence = sorted(targets & files)
        elif kind == "validation":
            evidence = sorted(targets & verified)
        elif kind == "protected_tests" and protected_preserved:
            evidence = sorted(targets)
        status = "unverified" if kind == "review" else "passed" if targets <= set(evidence) else "failed"
        output.append({"id": item["id"], "status": status, "evidence": evidence})
    return output


def result_for(task, record):
    contract = task["contract"]
    acceptance = record.get("tec_acceptance")
    if acceptance is None:
        acceptance = [{"id": item["id"], "status": "unverified", "evidence": []}
                      for item in contract.get("acceptance", [])]
    status = record["status"]
    category = record.get("failure_category") or ("review" if status == "needs_review" else "tool")
    verification = record.get("verification", {})
    return {"version": VERSION, "task_id": task["task_id"], "status": status,
            "workspace": {"project": task.get("workdir"), "snapshot_id": task.get("snapshot_id"),
                          "synchronized": record.get("workspace_synchronized"),
                          "write_scope": contract.get("scope", {}).get("write", [])},
            "deliverables": {"modified_files": record.get("tec_files", record["modified_files"]),
                             "patch": record.get("patch")},
            "validation": record.get("tec_validation", []),
            "integrity": {"original_tests_preserved": verification.get("original_tests_preserved"),
                          "python_files_validated": verification.get("python_files_validated"),
                          "python_syntax_passed": verification.get("python_syntax_passed")},
            "acceptance": acceptance,
            "unfulfilled": [item["id"] for item in acceptance if item["status"] != "passed"],
            "metrics": {"elapsed_seconds": record["elapsed_seconds"], "queue_seconds": record["queue_seconds"],
                        "inference_calls": record.get("inference_count", 0),
                        "tool_calls": record.get("tool_call_count", 0),
                        "repeated_tool_calls": record.get("repeated_tool_calls", 0)},
            "failure": None if status == "succeeded" else failure(category, record["summary"])}
