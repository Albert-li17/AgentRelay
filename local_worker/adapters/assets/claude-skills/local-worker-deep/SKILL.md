---
name: local-worker-deep
description: Switch the current Claude Code session to Hybrid Deep when explicitly selected by the user.
disable-model-invocation: true
---

# Hybrid Deep

Set the active mode to Hybrid Deep until the user switches. Confirm with "Active mode is Hybrid Deep." For suitable tasks in authorized projects, use the local-worker MCP with `delegate_task` and `mode="deep"`. Claude Code coordinates and verifies the work.
