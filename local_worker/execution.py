"""Verification receipts and privacy-preserving task diagnostics."""
import json
import re
import time

from .workspace import PatchRejected, parts_for

LOG_LIMIT = 128 * 1024
_PATH = re.compile(r"[A-Za-z0-9._/-]{1,160}\Z")
_SENSITIVE = re.compile(r"(?i)(?:sk-[A-Za-z0-9_-]+|gh[pousr]_[A-Za-z0-9]+|AKIA[A-Z0-9]{12,})")
_TEST_OPTIONS = {
    "python", "python3", "node", "unittest", "pytest", "discover",
    "-B", "-m", "-s", "-t", "-p", "-v", "-q", "--verbose", "--quiet",
    "--test", "--maxfail", "--disable-warnings", "no:cacheprovider",
}
SYNTAX_CHECK = """import json, sys
from pathlib import Path
for name in json.load(sys.stdin):
    try:
        compile(Path(name).read_bytes(), name, "exec")
    except SyntaxError as exc:
        print(json.dumps({"path": name, "line": exc.lineno, "error": exc.msg}))
        sys.exit(1)
"""


def test_path(name):
    parts = name.lower().split("/")
    leaf = parts[-1]
    return (any(part in {"test", "tests", "__tests__", "spec", "specs"} for part in parts[:-1])
            or leaf in {"conftest.py", "pytest.ini", "tox.ini"}
            or bool(re.search(r"^test.*\.py$|_test\.py$|[._](?:test|spec)\.[cm]?[jt]sx?$", leaf)))


def diagnostic_path(path):
    if not isinstance(path, str) or not _PATH.fullmatch(path) or _SENSITIVE.search(path):
        return "[redacted path]"
    try:
        parts_for(path)
    except ValueError:
        return "[redacted path]"
    return path


def diagnostic_argv(argv):
    safe = []
    inline = False
    for value in argv[:24]:
        if not inline and value == "-c":
            safe.append("-c")
            inline = True
        elif not inline and (value in _TEST_OPTIONS or re.fullmatch(r"tests?[_./a-zA-Z0-9-]{0,80}", value)
                              and diagnostic_path(value) == value):
            safe.append(value)
        else:
            safe.append("[redacted]")
    return safe


def diagnostic_args(args):
    safe = {}
    for key in ("path", "prefix"):
        if key in args:
            safe[key] = diagnostic_path(args[key])
    for key in ("start", "end", "timeout_seconds"):
        if type(args.get(key)) is int:
            safe[key] = args[key]
    if args.get("purpose") in ("test", "check"):
        safe["purpose"] = args["purpose"]
    if args.get("position") in ("before", "after"):
        safe["position"] = args["position"]
    if isinstance(args.get("argv"), list) and all(isinstance(value, str) for value in args["argv"]):
        safe["argv"] = diagnostic_argv(args["argv"])
    for key in ("content", "query", "patch", "old", "new", "anchor", "text"):
        if isinstance(args.get(key), str):
            safe[f"{key}_bytes"] = len(args[key].encode(errors="replace"))
    return safe


def diagnostic_error(exc):
    if isinstance(exc, PatchRejected):
        return exc.diagnostic
    if isinstance(exc, UnicodeError):
        return "File is not valid UTF-8 text"
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__
    if isinstance(exc, ValueError):
        return _SENSITIVE.sub("[redacted]", str(exc))[:320]
    return type(exc).__name__


def log_event(directory, event, details):
    path = directory / "worker.jsonl"
    record = (json.dumps({"time": time.time(), "event": event, "details": details},
                         ensure_ascii=True) + "\n").encode()
    if len(record) > 16000:
        return
    with path.open("ab") as handle:
        # Keep space for the final outcome even when intermediate events fill the log.
        limit = LOG_LIMIT if event == "termination" else LOG_LIMIT - 16000
        if handle.tell() + len(record) <= limit:
            handle.write(record)


def test_counts(output):
    """Recognize executed tests from unittest, pytest, or Node's test runner."""
    unittest = re.search(r"(?m)^Ran (\d+) tests? in ", output)
    if unittest:
        total = int(unittest[1])
        summary = output[unittest.end():]
        excluded = sum(int(n) for n in re.findall(
            r"(?:errors|failures|skipped|expected failures|unexpected successes)=(\d+)", summary))
        return total, max(0, total - excluded)
    node_total = re.search(r"(?m)^# tests (\d+)\s*$", output)
    node_passed = re.search(r"(?m)^# pass (\d+)\s*$", output)
    if node_total and node_passed:
        return int(node_total[1]), int(node_passed[1])
    pytest = re.search(
        r"(?m)^(?:=+ +)?([^\n]*?\d+ (?:passed|failed|skipped|error|xfailed)[^\n]*?)"
        r" +in [\d.]+s(?: +=+)?[ \t]*$",
        output,
    )
    if pytest:
        counts = {kind: int(number) for number, kind in
                  re.findall(r"(\d+) (passed|failed|skipped|errors?|xfailed|xpassed)", pytest[1])}
        return sum(counts.values()), counts.get("passed", 0)
    return None, None


def failure_excerpt(output):
    """Keep distinct failing cases visible while the model repairs the snapshot."""
    examples = []
    for section in re.split(r"(?m)^(?=(?:FAIL|ERROR): )", output)[1:4]:
        lines = section.splitlines()
        errors = [line for line in lines[1:] if re.match(r"[\w.]+(?:Error|Exception):", line)]
        examples.append(lines[0][:130] + (f" | {errors[-1][:220]}" if errors else ""))
    return "\n".join(examples) if examples else output[-1050:]
