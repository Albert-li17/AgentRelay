"""Run identical local-only autonomous coding fixtures in Fast and Deep."""
import json
from pathlib import Path
import shutil
import tempfile
import time

from .execution import test_counts, test_path
from .isolation import GIT_ENV, sandbox, system_tool
from .inference import MODES, config_id
from .server import Queue, TERMINAL, atomic_json, read_json
from .tec import VERSION
from .workspace import Scope, account_home, inventory


ASTAR = """import heapq


def astar(grid, start, goal):
    height, width = len(grid), len(grid[0])
    def heuristic(pos):
        return abs(pos[0] - goal[0]) + abs(pos[1] - goal[1])

    if grid[start[0]][start[1]] or grid[goal[0]][goal[1]]:
        return None
    frontier = [(heuristic(start), 0, start)]
    costs = {start: 0}
    parents = {}
    while frontier:
        _, cost, current = heapq.heappop(frontier)
        if cost != costs[current]:
            continue
        if current == goal:
            path = [current]
            while current in parents:
                current = parents[current]
                path.append(current)
            return path[::-1]
        r, c = current
        for dr, dc in ((-1, 0), (0, -1), (0, 1), (1, 0)):
            nr, nc = r + dr, c + dc
            candidate = nr, nc
            if (0 <= nr < height and 0 <= nc < width and not grid[nr][nc]
                    and cost + 1 < costs.get(candidate, float("inf"))):
                costs[candidate] = cost + 1
                parents[candidate] = current
                heapq.heappush(frontier, (cost + 1 + heuristic(candidate), cost + 1, candidate))
    return None
"""

ASTAR_TESTS = """import unittest
from tests_astar.astar import astar


class OriginalAStarTests(unittest.TestCase):
    def test_shortest_path(self):
        path = astar([[0, 0, 0], [0, 0, 0]], (0, 0), (0, 2))
        self.assertEqual(path, [(0, 0), (0, 1), (0, 2)])

    def test_obstacle(self):
        grid = [[0, 1, 0], [0, 0, 0]]
        self.assertEqual(astar(grid, (0, 0), (0, 2)),
                         [(0, 0), (1, 0), (1, 1), (1, 2), (0, 2)])

    def test_blocked(self):
        self.assertIsNone(astar([[0, 1]], (0, 0), (0, 1)))

    def test_unreachable(self):
        self.assertIsNone(astar([[0, 1, 0]], (0, 0), (0, 2)))
"""

WEIGHTED_CONTRACT = """import unittest
from tests_astar.astar import astar


class TrustedWeightedContractTests(unittest.TestCase):
    def test_fractional_costs_make_a_longer_route_cheaper(self):
        grid = [[0, 0, 0], [0, 0, 0]]
        weights = [[1, .9, .1], [.1, .1, .1]]
        self.assertEqual(astar(grid, (0, 0), (0, 2), cell_costs=weights),
                         [(0, 0), (1, 0), (1, 1), (1, 2), (0, 2)])

    def test_nan_is_rejected(self):
        with self.assertRaises(ValueError):
            astar([[0, 0]], (0, 0), (0, 1), cell_costs=[[1, float("nan")]])

    def test_blocked_cell_weight_is_ignored(self):
        self.assertIsNone(astar([[0, 1]], (0, 0), (0, 1), cell_costs=[[1, 0]]))

    def test_invalid_shape_and_passable_zero_weight_are_rejected(self):
        grid = [[0, 0, 0], [0, 0, 0]]
        for weights in ([[1]], [[1, 0, 1], [1, 1, 1]]):
            with self.subTest(weights=weights), self.assertRaises(ValueError):
                astar(grid, (0, 0), (0, 2), cell_costs=weights)
"""

CASES = {
    "A": {
        "seed": {},
        "changes": ["arithmetic.py", "test_arithmetic.py"],
        "command": ["python3", "-m", "unittest", "discover", "-v"],
        "objective": "Implement clamp(value, lower, upper) in arithmetic.py and create unittest tests in test_arithmetic.py.",
        "acceptance": ["Clamp numeric values to inclusive bounds and return an in-range value unchanged.",
                       "Raise ValueError if lower exceeds upper.",
                       "Cover lower, upper, in-range and invalid bounds with unittest."],
        "independent": """from arithmetic import clamp
assert [clamp(n, 2, 4) for n in (1, 2, 3.5, 4, 5)] == [2, 2, 3.5, 4, 4]
try:
    clamp(1, 5, 4)
except ValueError:
    pass
else:
    raise AssertionError("Reversed bounds")
""",
    },
    "B": {
        "seed": {"labels.py": "def normalize(label):\n    return label.strip().title()\n",
                 "test_labels.py": """import unittest
from labels import normalize


class OriginalLabelTests(unittest.TestCase):
    def test_case(self):
        self.assertEqual(normalize("  HELLO WORLD  "), "hello world")

    def test_empty(self):
        self.assertEqual(normalize("  "), "")
"""},
        "changes": ["labels.py"],
        "command": ["python3", "-m", "unittest", "discover", "-v"],
        "objective": "Reproduce and repair the normalization bug in labels.py using the existing failing unit test.",
        "acceptance": ["Run the original test suite before the fix to reproduce the failure.",
                       "Strip leading and trailing whitespace and lowercase the label.",
                       "Keep test_labels.py byte-for-byte identical and rerun it after the fix."],
        "independent": """from labels import normalize
assert normalize("\\t  MIXED  Case  \\n") == "mixed  case"
assert normalize("     ") == ""
""",
    },
    "C": {
        "seed": {"tests_astar/astar.py": ASTAR, "tests_astar/test_astar.py": ASTAR_TESTS,
                 "tests_astar/test_weighted_contract.py": WEIGHTED_CONTRACT},
        "changes": ["tests_astar/astar.py", "tests_astar/test_weighted.py"],
        "command": ["python3", "-m", "unittest", "discover", "-s", "tests_astar", "-v"],
        "objective": "Extend the existing four-direction A* in tests_astar/astar.py with weighted traversal costs.",
        "acceptance": ["Add keyword-only cell_costs=None. Each move charges the destination cell; the start is free.",
                       "Keep the original API, obstacle rules and unit-cost behavior. Preserve all baseline tests, "
                       "including the caller-owned test_weighted_contract.py.",
                       "Return a least-cost path for positive finite costs, including weights below one. "
                       "Validate matrix shape and passable-cell weights; blocked-cell weights are ignored.",
                       "Add a separate tests_astar/test_weighted.py with a cheaper detour and validation coverage. "
                       "Import via tests_astar.astar and run the entire authorized suite."],
        "independent": """from tests_astar.astar import astar
grid = [[0, 0, 0], [0, 0, 0]]
assert astar(grid, (0, 0), (0, 2)) == [(0, 0), (0, 1), (0, 2)]
for weights in ([[100, 8, 1], [1, 1, 1]], [[100, 1, .1], [.1, .1, .1]]):
    assert astar(grid, (0, 0), (0, 2), cell_costs=weights) == [
        (0, 0), (1, 0), (1, 1), (1, 2), (0, 2)]
assert astar([[0, 1]], (0, 0), (0, 1), cell_costs=[[1, 0]]) is None
for bad in ([[1]], [[1, 0, 1], [1, 1, 1]], [[1, float("nan"), 1], [1, 1, 1]]):
    try:
        astar(grid, (0, 0), (0, 2), cell_costs=bad)
    except ValueError:
        pass
    else:
        raise AssertionError("Invalid costs")
""",
    },
}
BENCHMARK_VERSION = 2
JOBS = {f"{mode}-{case}" for mode in MODES for case in CASES}


def contract_for_case(job, project):
    mode, case_name = job.split("-")
    case = CASES[case_name]
    protected = sorted(name for name in case["seed"] if test_path(name))
    criteria = [{"id": "implementation", "description": "Produce the required changes.",
                 "check": "changes", "targets": case["changes"]},
                {"id": "tests", "description": "Pass the full authorized test suite.",
                 "check": "validation", "targets": ["unit"]}]
    if protected:
        criteria.append({"id": "preservation", "description": "Preserve all original tests.",
                         "check": "protected_tests", "targets": protected})
    return {"version": VERSION, "task_type": "repair" if case_name == "B" else "implement",
            "objective": case["objective"], "workspace": {"project": str(project), "snapshot_id": None},
            "scope": {"read": sorted(set(case["seed"]) | set(case["changes"])), "write": case["changes"]},
            "dependencies": {"files": sorted(case["seed"]), "tasks": []}, "permissions": "test",
            "constraints": {"notes": case["acceptance"], "protected_tests": protected, "allow_test_changes": []},
            "acceptance": criteria, "validation": [{"id": "unit", "kind": "test",
                                                   "argv": case["command"], "timeout_seconds": 45}],
            "budgets": {"timeout_seconds": 1200, "max_iterations": 16},
            "deliverables": {"files": case["changes"], "patch": True}, "profile": mode}


def prepare(queue):
    home = account_home()
    if home is None:
        raise ValueError("A shared user home is required for benchmark workspaces")
    root = Path(tempfile.mkdtemp(prefix="local-worker-bench-", dir=home)).resolve()
    requests = {}
    for case_name, case in CASES.items():
        seed = root / "fixtures" / case_name
        seed.mkdir(parents=True)
        for name, content in case["seed"].items():
            file = seed / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(content, encoding="utf-8")
        paths = sorted(set(case["seed"]) | set(case["changes"]))
        for mode in MODES:
            job = f"{mode}-{case_name}"
            path = root / job
            shutil.copytree(seed, path)
            queue.authorize(str(path), paths, "test", test_command=case["command"],
                            expected_changes=case["changes"])
            requests[job] = {"workdir": str(path), "mode": mode, "permissions": "test",
                             "objective": case["objective"], "acceptance": case["acceptance"]}
    atomic_json(root / "requests.json", requests)
    atomic_json(root / "contracts.json", {job: contract_for_case(job, request["workdir"])
                                          for job, request in requests.items()})
    return root, requests


def independent_verify(root, job, result):
    case_name = job.split("-")[1]
    case = CASES[case_name]
    patches = result.get("patch")
    if not patches:
        return {"patch_valid": None, "original_tests_preserved": None, "tests_executed": 0,
                "tests_passed": 0, "acceptance_passed": False, "reason": "No patch to verify"}
    seed = root / "fixtures" / case_name
    review = root / "review" / job
    review.parent.mkdir(exist_ok=True)
    if review.exists():
        shutil.rmtree(review)
    shutil.copytree(seed, review)
    payload = Path(patches["path"]).read_bytes()
    git = [system_tool("git"), "apply", "-p2"]
    rc, _, _ = sandbox(review, [*git, "--check", "-"], stdin=payload, timeout=15)
    if rc == 0:
        rc, _, _ = sandbox(review, [*git, "-"], stdin=payload, write=True, timeout=15)
    if rc:
        return {"patch_valid": False, "original_tests_preserved": None, "tests_executed": 0,
                "tests_passed": 0, "acceptance_passed": False, "reason": "Patch failed independent Git application"}
    try:
        inventory(review, Scope(list(set(case["seed"]) | set(case["changes"]))), lambda: None)
    except ValueError:
        return {"patch_valid": False, "original_tests_preserved": None, "tests_executed": 0,
                "tests_passed": 0, "acceptance_passed": False, "reason": "Patch failed scope verification"}
    preserved = all((review / name).is_file()
                    and (review / name).read_bytes() == (seed / name).read_bytes()
                    and (review / name).stat().st_mode & 0o100 == (seed / name).stat().st_mode & 0o100
                    for name in case["seed"] if test_path(name))
    rc, output, _ = sandbox(review, [system_tool("python3"), *case["command"][1:]], timeout=20)
    executed, passed = test_counts(output.decode(errors="replace"))
    features, _, _ = sandbox(review, [system_tool("python3"), "-c", case["independent"]], timeout=15)
    return {"patch_valid": True, "original_tests_preserved": preserved, "tests_executed": executed,
            "tests_passed": passed, "test_exit_code": rc, "acceptance_passed": features == 0}


def report(queue, root, submitted):
    jobs = {}
    for job, task_id in submitted.items():
        result = queue.result(task_id)
        if result["status"] not in TERMINAL:
            raise ValueError(f"{job} is still running")
        tests = [test for test in result.get("tests", []) if test.get("authorized")]
        verified = independent_verify(root, job, result)
        if job.endswith("-B"):
            verified["reproduced_before_fix"] = bool(tests and tests[0]["revision"] == 0
                                                     and tests[0]["executed"] and tests[0]["exit_code"] == 1)
        jobs[job] = {
            "task_id": task_id, "status": result["status"], "seconds": result.get("elapsed_seconds"),
            "inference_calls": result.get("inference_count", 0), "tool_calls": result.get("tool_call_count", 0),
            "repeated_tool_calls": result.get("repeated_tool_calls", 0),
            "modified_files": [item["path"] for item in result.get("modified_files", [])],
            "first_test": tests[0] if tests else None, "final_test": tests[-1] if tests else None,
            "termination_reason": result.get("termination_reason"), "unmet": result.get("unmet"),
            "model": result.get("model"), "model_digest": result.get("model_digest"),
            "tool_protocol": result.get("tool_protocol"), "model_config_id": result.get("model_config_id"),
            "contract_version": result.get("tec", {}).get("version"),
            "snapshot_id": result.get("tec", {}).get("workspace", {}).get("snapshot_id"),
            "independent": verified,
        }
    selection = config_id(queue.model_config())
    success = jobs.keys() == JOBS and all(
        job["status"] == "succeeded" and job["contract_version"] == VERSION
        and job["model_config_id"] == selection and job["independent"]["acceptance_passed"]
        and job["independent"]["original_tests_preserved"] and job["independent"]["test_exit_code"] == 0
        and job["independent"]["tests_passed"] and job["independent"].get("reproduced_before_fix", True)
        for job in jobs.values())
    identical = all(jobs[f"fast-{case}"]["snapshot_id"] == jobs[f"deep-{case}"]["snapshot_id"]
                    for case in CASES) if jobs.keys() == JOBS else False
    result = {"root": str(root), "benchmark_version": BENCHMARK_VERSION, "model_config_id": selection,
              "passed": bool(success and identical), "cases": jobs}
    atomic_json(root / "report.json", result)
    return result


def run_benchmark(queue):
    root, requests = prepare(queue)
    submitted = {}
    try:
        for job, request in read_json(root / "contracts.json").items():
            task = queue.submit_contract(request)
            submitted[job] = task["task_id"]
            atomic_json(root / "tasks.json", submitted)
        while any(queue.state(task_id)["status"] not in TERMINAL for task_id in submitted.values()):
            time.sleep(2)
        return report(queue, root, submitted)
    finally:
        for request in requests.values():
            queue.revoke(request["workdir"])
