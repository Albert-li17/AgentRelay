---
name: local-worker
description: In Hybrid Fast or Hybrid Deep, delegate coherent software tasks under TEC 1.0 and verify the local Worker's patch and evidence.
---

# Local Worker

The cloud agent plans, delegates, and integrates. The local Worker executes coherent implementation, testing, repair, inspection, or documentation tasks. Use the active session mode. Hybrid Fast is the default. Solo uses the cloud agent only.

1. Submit `delegate_task(contract=…)` with TEC 1.0. Use the registered `contract` schema or refer to the AgentRelay documentation. Set `profile` to `fast` or `deep` and choose the least sufficient permission. Provide the authorized project, narrow read and write scopes, dependencies, constraints, checkable acceptance, expected files, and budgets. For tested changes, run the exact authorized test argv under `permissions="test"`. Include caller-owned tests for critical behavior and protect existing tests unless the user approves changes. Use flat arguments only with older MCP servers.
2. Leave leased paths free of conflicting edits, including input files. Integrate and verify dependencies before delegation. Save the task ID and poll only when progress affects a decision. Cancel superseded work. Keep full logs local.
3. Use `get_task_result` to review `tec` evidence and recovery details. Verify the current source, check the patch with `git apply --check -p2`, and independently run acceptance tests before integrating. Review partial work and delegate a focused correction when useful. Use cloud fallback only when needed and permitted. Keep local-only benchmarks local.
