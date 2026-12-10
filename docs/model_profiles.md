# Local model profiles

The shipped `model-profiles.json` supplies Fast and Deep for the configured local Ollama instance. Both profiles default to `qwen4:35b-a3b-q4_K_M` with the existing inference settings. Profile choices are independent of TEC, the Codex Skills, and the MCP registration. A task pins its profile when it enters the queue.

From the AgentRelay checkout, copy the shipped configuration and set the `model` for each mode to an exact installed local Ollama tag. Confirm available names with `ollama list`. The two profiles can use different models. Keep `backend` as `ollama` and `version` as `1`. For `tools`, `auto` prefers advertised native tools and otherwise uses structured JSON, `native` requires advertised native tools, and `json` selects the structured fallback. Set `think` to `true`, `false`, `null` for the provider default, or a supported named thinking level. The Worker checks capabilities and advertised context limits. The live probe checks the tool protocol, observes Thinking behavior, and measures context retrieval. Some Ollama model records omit Thinking metadata. A model can advertise named levels and still accept `true` for its default level. An unreported context allocation remains unknown.

```bash
cp local_worker/model-profiles.json ~/local-worker-candidate.json
# Edit the candidate's Fast and Deep profiles before checking them.
local-worker models check --config ~/local-worker-candidate.json
local-worker benchmark --model-config ~/local-worker-candidate.json
local-worker models activate --config ~/local-worker-candidate.json \
  --report /path/printed/by/the/benchmark/report.json
```

Activation requires a passing six-case TEC benchmark for the exact profile configuration, independent reruns of its tests and patch checks, compatible live probes, and matching local model digests. Candidate checks and benchmarks leave the active configuration in place. Activation updates `state/model-profiles.json` and stores the previous working configuration in `state/model-profiles.previous.json`. New tasks use the new profiles without restarting or reinstalling the MCP server. Existing queued tasks keep the profiles they started with.

Use `local-worker models show` to see the effective profiles, and `local-worker models rollback` to restore the previous profiles while their model tags are still installed. Operators can run `local-worker probe --mode fast` or `--mode deep` to inspect an individual active profile.

Ollama is the only implemented backend. The controller uses a local inference interface, and capability detection stays behind that boundary. The endpoint remains fixed to IPv4 loopback, and remote model tags and metadata are rejected. Candidate profiles can reduce existing thread or token limits. The existing per-mode maxima remain enforced.
