## Local Worker modes

Start each new Codex session in Hybrid Fast. An explicit user request or selection of `$local-worker-fast`, `$local-worker-deep`, or `$solo` sets the active mode for this session. Keep the latest explicit selection until the user switches. Carry it into context summaries. A mode-only request changes the mode and confirms it.

Before substantial work, announce "Active mode is Hybrid Fast.", "Active mode is Hybrid Deep.", or "Active mode is Solo."

In Hybrid modes, delegate coherent subtasks in authorized projects through `delegate_task` using TEC 1.0 and `profile="fast"` or `profile="deep"`. Follow the `$local-worker` Skill for scopes, acceptance criteria, and authorized test commands. Keep delegated files free of overlapping edits. Independently verify the returned patch and evidence before integration. Use cloud fallback only when needed and permitted. Keep local-only benchmarks local.

In Solo, handle all work in Codex. Never delegate to the local Worker while Solo is active.
