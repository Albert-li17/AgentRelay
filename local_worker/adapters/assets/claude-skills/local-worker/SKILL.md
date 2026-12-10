---
name: local-worker
description: In Hybrid Fast or Hybrid Deep, delegate coherent software tasks in authorized projects to local Qwen and verify the result.
---

# Local Worker

Claude Code is the orchestrator. Understand the user's requirements, choose the architecture, split the work, specify acceptance criteria, coordinate dependencies, resolve difficult reasoning problems, and perform final quality checks.

Qwen is the implementation worker. Prefer it for coherent tasks involving code search and reading, feature or UI implementation, file edits, data processing, writing and running tests, routine bug fixes, code review and integration, and documentation.

Use the session's active mode. Default to Hybrid Fast if the user has not selected a mode. In Solo, perform the task in Claude Code without local Qwen delegation.

1. Choose a complete module or subtask. Give Qwen the exact authorized directory, an objective, concrete acceptance criteria, and relevant path constraints. Use the lowest sufficient profile (`read`, `edit`, or `test`). For implementation and bug fixes, use `test` when authorized so Qwen can inspect, edit, run tests, diagnose failures, and retry within one task. The local operator maintains project scope with `local-worker authorize`.
2. Call `delegate_task` with `mode="fast"` in Hybrid Fast or `mode="deep"` in Hybrid Deep. Keep the task ID and use `get_task_status` when progress affects a decision. Use `get_task_result` for final status, changed paths, tests, and the local patch path. Keep per-round metrics, tool traces, and full logs local.
3. Review the patch against the acceptance criteria. The patch applies with `git apply -p2`. Inspect the relevant changes, verify against the current project with `git apply --check -p2`, and apply only through the user's authorized workflow. Coordinate pending edits before integrating. Run focused acceptance checks as needed. Prefer relevant excerpts and concise diagnostics. Keep full project dumps and logs local.
4. Reuse verified work. Delegate a focused correction if Qwen can resolve the review findings independently. Claude Code takes over when Qwen is blocked, the result remains below the acceptance criteria, or architecture and integration require orchestration. Use `cancel_task` when the work is superseded or the user requests cancellation.

If Claude Code can validate the result from a small patch and test evidence, avoid reconstructing work Qwen already completed.
