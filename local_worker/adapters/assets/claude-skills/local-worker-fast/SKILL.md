---
name: local-worker-fast
description: Switch the current Claude Code session to Hybrid Fast when explicitly selected by the user.
disable-model-invocation: true
---

# Hybrid Fast

Set the active mode to Hybrid Fast until the user switches. Confirm with "Active mode is Hybrid Fast." For suitable tasks in authorized projects, use the local-worker MCP with `delegate_task` and `mode="fast"`. Claude Code coordinates and verifies the work.
