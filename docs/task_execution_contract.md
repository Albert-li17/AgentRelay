# Task Execution Contract 1.0

AgentRelay uses the Task Execution Contract (TEC) to delegate a bounded task from Codex to the existing `local-worker` MCP server. The contract does not identify a cloud provider or a model. `profile` selects the Worker's locally configured Fast or Deep profile.

The [request schema](../local_worker/schemas/tec-v1-request.schema.json) and [result schema](../local_worker/schemas/tec-v1-result.schema.json) use JSON Schema Draft 2020-12. The Worker also enforces authorization, ownership, path and command rules that depend on local state.

## Submit and verify

Use the existing `delegate_task` tool with one argument named `contract`. The following example authorizes a repair of `src/rates.py` and uses an existing caller-owned test.

```json
{
  "contract": {
    "version": "1.0",
    "task_type": "repair",
    "objective": "Correct the inclusive lower bound in the rates validator.",
    "workspace": {"project": "/absolute/path/to/authorized-project", "snapshot_id": null},
    "scope": {"read": ["src/**", "tests/test_rates.py"], "write": ["src/rates.py"]},
    "dependencies": {"files": ["src/rates.py", "tests/test_rates.py"], "tasks": []},
    "permissions": "test",
    "constraints": {
      "notes": ["Preserve the public validator API."],
      "protected_tests": ["tests/test_rates.py"],
      "allow_test_changes": []
    },
    "acceptance": [
      {"id": "repair", "description": "Modify the validator.", "check": "changes", "targets": ["src/rates.py"]},
      {"id": "bounds", "description": "Pass the original boundary tests.", "check": "validation", "targets": ["rates"]},
      {"id": "preservation", "description": "Preserve the original test.", "check": "protected_tests", "targets": ["tests/test_rates.py"]}
    ],
    "validation": [{"id": "rates", "kind": "test", "argv": ["python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_rates.py", "-v"], "timeout_seconds": 45}],
    "budgets": {"timeout_seconds": 1200, "max_iterations": 16},
    "deliverables": {"files": ["src/rates.py"], "patch": true},
    "profile": "fast"
  }
}
```

Supported task types are `inspect`, `implement`, `repair`, `test`, and `document`. `inspect` uses `read` permission and no commands. `implement`, `repair`, and `test` require a test command. Test tasks can request no edits. Document tasks can use `edit` if they need no commands. Writing requires a nonempty write scope and a patch. `deliverables.files` lists the exact paths whose changes are required. The write scope provides the outer limit for all changes. The test permission profile retains the existing host runtime and sandbox restrictions. If the operator fixed test argv for the project, every requested command must match it exactly.

Acceptance types are `changes` for required changed paths, `validation` for command IDs that must pass, `protected_tests` for exact paths that must be preserved, and `review` for conclusions that need independent review. Use empty `targets` for `review`. The command's description and test ID explain the intent, while the actual test executable supplies the evidence. Include caller-owned tests for behavior that matters. The Worker also protects existing tests it recognizes, unless the exact path is in `allow_test_changes` with write permission. Add nonstandard test names explicitly to `protected_tests`.

Every command is an argv array. `kind="test"` requires a supported unittest, pytest, or Node test invocation and a passing test count. `kind="check"` records the actual command exit status. Validation runs against the final workspace revision. The Worker checks changed Python files for syntax and validates the Git patch. Syntax coverage for other languages depends on the specified commands. Test counts reflect supported runner output and the process exit status. Independent verification should use trusted tests outside the Worker's write scope.

## Ownership and snapshots

The local operator must authorize the canonical project and its file patterns. TEC further restricts access using exact project-relative paths or a literal directory followed by `/**`. The read scope must cover every write rule. Snapshot construction uses the existing authorization, link, mount, and secret exclusions. `dependencies.files` must exist in the authorized snapshot.

Submission pins the scoped file names, contents, and executable bits as a `sha256:` snapshot ID. Use `snapshot_id: null` to pin the current state at submission. Supply a previously recorded ID only for the same scope if changes should cause rejection. The Worker checks the source again before inference and after producing the patch. `dependencies.tasks` accepts successful task IDs in the same project. The orchestrator must integrate and verify those dependencies before sending the contract because Worker patches are returned for review.

While a task is active, avoid editing its input or output paths. The queue rejects overlapping active work if either task could write paths the other reads. It compares paths across nested project grants and conservatively treats legacy tasks as project-wide. The lease coordinates Worker requests. Human editors and cloud agents must observe it voluntarily. A source change before inference fails the task. A later source change requires review even when the patch applies to its original snapshot. Review the current worktree immediately before applying a patch. Use `git apply --check -p2` and rerun the acceptance tests before integration.

## Lifecycle and results

The normal path is `submitted` → `validated` → `queued` → `running` → `validating` → `succeeded`. Admission failures become `rejected` and consume no inference. A cancelled task becomes `cancelled`. Infrastructure errors and deadline exhaustion become `failed`. Partial work, unverified criteria, or stale source after execution become `needs_review` when a report can be produced. `get_task_status` provides the lifecycle history. A `running` task can execute tests during implementation. `validating` describes final acceptance verification.

`get_task_result` returns `tec` alongside the existing result fields. It contains the final status, snapshot ID and synchronization status, modified files and local patch path, final-revision validation receipts, integrity checks, acceptance evidence and unfulfilled IDs, metrics, and the failure category with recovery guidance. Missing evidence is represented by `null`, an empty receipt list, or an `unverified` criterion as appropriate. Model prose never certifies acceptance. The optional patch preview remains bounded. Full diagnostics and Thinking stay local.

| Failure | Recovery |
| --- | --- |
| Invalid contract or unauthorized scope | Correct the indicated field, narrow the scope, or ask the operator to update the grant. |
| Ownership, dependency, or snapshot conflict | Reconcile source changes and task dependencies before capturing a fresh snapshot. |
| Sandbox, inference, or tool failure | Review the category and local diagnostics, then retry with corrected inputs or the available runtime. |
| Validation failure | Review the actual receipts and delegate a focused repair with the original tests. |
| Deadline, iteration limit, or incomplete model output | Review recoverable work and split the task into smaller operations under the existing budget. |
| Manual review | Verify the outstanding criteria independently before integration. |

Legacy flat `delegate_task` requests still work, with their original results and lifecycle. Updated orchestrators should use TEC whenever the server publishes the `contract` input. Do not mix flat arguments with `contract`.

## Reproduce the benchmark

Run `local-worker benchmark` in a regular terminal with Ollama available. It runs the same creation, repair, and weighted A* fixtures in Fast and Deep. It checks matching source snapshots across modes, validates patches in clean copies, verifies original tests, reruns the authorized tests and independent assertions, and checks that repair reproduced the initial failure. The reported `report.json` is the input for candidate model activation when all six cases pass. Benchmarks use only the local Worker.
