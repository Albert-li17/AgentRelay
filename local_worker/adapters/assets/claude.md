## Local Worker modes

Start each new Claude Code session in Hybrid Fast. An explicit user request or selection of `/local-worker-fast`, `/local-worker-deep`, or `/solo` sets the active mode for this session. Keep the latest explicit selection until the user switches. Carry it into context summaries. A mode-only request changes the mode and confirms it.

Before substantial work, announce "Active mode is Hybrid Fast.", "Active mode is Hybrid Deep.", or "Active mode is Solo."

In either Hybrid mode, automatically delegate suitable, bounded work in authorized projects through the local-worker MCP. Use `delegate_task` with `mode="fast"` in Hybrid Fast or `mode="deep"` in Hybrid Deep. Give Qwen a complete subtask and acceptance criteria. Claude Code plans, reviews results, and verifies integration. Follow project scope and approvals. If delegation is unavailable or unsuitable, continue in Claude Code and keep the selected mode.

In Solo, handle all work in Claude Code. Never delegate to local Qwen while Solo is active.
