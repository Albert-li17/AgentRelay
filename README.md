# Local Worker

Local Worker delegates bounded coding tasks from Codex, Claude Code, or any MCP client with local stdio support to Qwen running in Ollama. The coding agent coordinates the work and verifies the returned patch. The Worker reads an explicitly authorized snapshot, runs restricted tests, and leaves integration to the coding agent or operator.

## Install

Use a regular terminal on Linux, inside WSL2, or inside a Linux VM. Run the Worker, Ollama, and the coding agent together in that environment. The Worker requires Linux user and PID namespaces, Bubblewrap, libseccomp and the system Python 3, Git, and `prlimit`. The package requires Python 3.10+ and its `venv` and pip support. System Node.js is optional for JavaScript tasks.

For Debian or Ubuntu, install the system packages if needed.

```sh
sudo apt install python3 python3-venv git bubblewrap libseccomp2 util-linux
```

With a reviewed copy of this project, run one of these commands from its directory.

```sh
./install.sh                 # Detect and configure installed supported coding agents
./install.sh --client codex  # Configure just Codex
./install.sh --client claude # Configure just Claude Code
./install.sh --client none   # Install the package and check the sandbox
```

The installer selects a compatible Python and creates a per-user virtual environment under `${XDG_DATA_HOME:-$HOME/.local/share}/local-worker-venv`. It prints the absolute CLI path. The examples below use `local-worker` as shorthand for that path. Add the environment's `bin` directory to your PATH if desired. Set `LOCAL_WORKER_PYTHON` or `LOCAL_WORKER_VENV` to select a different interpreter or absolute virtual environment path. The installer uses pip to build and install this project, with setuptools and wheel as the build dependencies. There are zero Python runtime dependencies. For an offline install with a built wheel, set `LOCAL_WORKER_PACKAGE` to the wheel path before running the installer.

The sandbox check must pass before automatic client registration. If the check reports a missing dependency or that user namespaces are unavailable, repair it through your OS administrator or use a Linux environment that provides namespaces. Use a user-owned Linux filesystem under WSL2 for projects and state.

For an agent-assisted setup, paste [SETUP_PROMPT.md](SETUP_PROMPT.md) into your coding agent.

## Start Ollama and verify

Start Ollama locally and install a Qwen model appropriate for the machine. Check available tags with `ollama list` and use `ollama pull <qwen-tag>` if needed. The Worker prefers the original validated model `qwen4:35b-a3b-q4_K_M` when present. Otherwise, automatic selection tries the smallest installed eligible Qwen tag first. Fast and Deep keep their original inference budgets. Choose a thinking-capable model for Deep. Ollama selects CPU threading and GPU offload by default.

```sh
local-worker doctor
local-worker status
local-worker self-test
local-worker probe
```

Optional examples for explicit settings, using a local Ollama tag:

```sh
local-worker configure --model qwen3:4b
local-worker configure --model auto --port 11434 --threads 0
```

Choose `--threads 0` for Ollama's default. Ollama is always reached directly at IPv4 loopback, with port 11434 by default. The probe checks the native tool call and result round trip and reports context, throughput, and VRAM observations. Model capability and available memory affect the live checks. A model without native tools uses the existing JSON action protocol for ordinary delegation. Restart the coding agent after changing Worker settings so its MCP process uses the new configuration.

| Command | What it checks |
| --- | --- |
| `local-worker doctor` | Host dependencies, installed clients, and sandbox isolation |
| `local-worker self-test` | Recorded Ollama regression tests plus all five MCP calls over stdio |
| `local-worker probe [--mode deep]` | Live local model metrics and tool round trip |
| `local-worker live-smoke [--mode deep]` | Live implementation, testing, bug repair, and independent patch verification |
| `local-worker verify-codex [--live] [--mode deep]` | Discovers all four global skills and calls each MCP tool in a new Codex app-server process. The optional live check runs implementation and repair through Codex. |
| `local-worker verify-claude` | Checks the configured user-scope stdio registration with the Claude Code CLI. Open a new Claude Code session and use `/mcp` to inspect the connection. |

Run client registration and live checks from a terminal that can write to your user configuration and reach loopback. A coding agent's own setup sandbox may restrict either operation.

## Use Fast, Deep, or Solo

Restart your coding agent following setup. In each new session the installed instructions select Hybrid Fast. Select a mode by itself or alongside a request. The latest explicit selection persists for that session, including through context summaries. Send the shortcut again if the state is lost.

| Mode | Codex | Claude Code | Behavior |
| --- | --- | --- | --- |
| Hybrid Fast | `$local-worker-fast` | `/local-worker-fast` | Delegate suitable work with `mode="fast"`, thinking off, 8192 context tokens, and up to 4096 generated tokens per round |
| Hybrid Deep | `$local-worker-deep` | `/local-worker-deep` | Delegate suitable work with `mode="deep"`, thinking on, 16384 context tokens, and up to 8192 generated tokens per round |
| Solo | `$solo` | `/solo` | The coding agent does the work without Worker delegation |

Codex installs global instructions in its `AGENTS.md` and skills under `~/.agents/skills`. Its skill menu lists the three selectors as Local Worker 1 — Fast, Local Worker 2 — Deep, and Local Worker 3 — Solo. A nonempty `AGENTS.override.md` can take precedence. Claude Code uses its user `CLAUDE.md` and personal skills. Both adapters preserve existing guidance and avoid replacing conflicting registrations or edited files. Codex uses its write-tool approval mode. Claude Code uses its existing MCP and tool permissions. [Codex configuration reference](https://learn.chatgpt.com/docs/config-file/config-reference), [Claude Code MCP scopes](https://code.claude.com/docs/en/mcp#user-scope), [Claude Code personal skills](https://code.claude.com/docs/en/skills).

## Authorize and delegate

In a project, authorize the smallest file scope that covers the work. Choose the `read`, `edit`, or `test` profile.

```sh
local-worker authorize "$(pwd -P)" \
  --allow 'src/**' --allow 'tests/**' --allow 'pyproject.toml' \
  --permissions test
```

Projects must be specific, user-owned directories under home, the system temporary directory or an additional project root. Add project roots with `local-worker configure --project-root /absolute/projects`, repeating the flag for each additional root. Each call replaces the additional list. Use `--clear-project-roots` to remove it. Worker data paths, protected path components, and hidden home directories are excluded. Changing project authorization cancels tasks under its previous scope. To remove an authorization, use `local-worker revoke /absolute/project/path`.

Ask your coding agent to perform a bounded task. For example, “Add boundary checks to the order validation module. Run the tests and review the patch before integrating it.”

| MCP tool | Purpose |
| --- | --- |
| `worker_status` | Check the model, sandbox, and queue |
| `delegate_task` | Submit a bounded objective, acceptance criteria, project path, mode, permissions, and optional narrower paths, timeout, and iteration limit |
| `get_task_status` | Poll a task ID for phase and progress |
| `get_task_result` | Read the final summary, tests, and patch path, with an optional 8 KiB preview |
| `cancel_task` | Cancel a queued task or request cancellation of an active task |

The runner handles one task at a time and may continue after the coding agent closes. It uses existing task records to recover queued work and mark interrupted work. Task records, bounded logs, and patches are under `state/tasks/<task-id>/` in the data directory. Deep thinking is held in local memory during tool round trips. Incomplete model replies discard their current tool batch and retry within the existing task budget.

Review and apply patches from the invoking project.

```sh
git apply --stat -p2 /path/to/changes.patch
git apply --check -p2 /path/to/changes.patch
git apply -p2 /path/to/changes.patch
```

## Isolation and data

- The operator authorizes exact project directories, file patterns, and the highest task permission. The Worker checks directory identity, traverses with anchored directory descriptors, skips links and protected names, and copies a private, bounded snapshot. Tasks can narrow the authorization further.
- Bubblewrap isolates mounts, users, and processes. The test snapshot and system runtime files are read-only, with a writable temporary filesystem. Seccomp blocks networking, subprocess creation, namespace changes, and other restricted syscalls. A sandbox self-check runs before each task. A write-enabled sandbox is used only for applying Git patches to a disposable candidate, which is validated against the scope before being accepted.
- Snapshot limits are 4,000 files, 64 MiB total, and 2 MiB per file. Task limits are 60 minutes and 32 inference rounds. The system Python and optional system Node are the supported test runners. Commands requiring package installs, test frameworks from a virtual environment, child processes, network, GPU devices, or browsers belong in the coding agent's independently authorized workflow.
- Use only a trusted local Ollama service. Only authorized snapshot content is sent to it. The Worker excludes identified cloud models and never follows a redirect to another host. The coding agent can see the bounded MCP summary and any patch it explicitly opens for review.
- Worker data defaults to `${XDG_STATE_HOME:-$HOME/.local/state}/local-worker`, including `state/`, `settings.json`, and private client configuration backups in `backups/`. Set `LOCAL_WORKER_DATA_DIR` or use `local-worker --data-dir /absolute/path COMMAND` to override it. The path is recorded in managed MCP launch arguments. Keep data and backups outside the checkout.

## Legacy installation

Existing scripts and registrations continue to run independently. Setup detects the previous `~/.local/share/local-worker` layout and reports it. To test or migrate with a copy, finish or cancel existing tasks, close their clients, and copy `state/` into a fresh private data directory. Keep the legacy project paths on the same filesystem to retain directory identities. Reauthorize projects whose paths or identities changed. The new CLI can read the original policies and task records. Paths for logs and patches resolve within the copy.

```sh
legacy="$HOME/.local/share/local-worker"
worker_copy="$(mktemp -d)"
cp -a "$legacy/state" "$worker_copy/state"
local-worker --data-dir "$worker_copy" projects
local-worker --data-dir "$worker_copy" status
```

If you want the new Codex adapter to manage a legacy registration that the original installer tracked, also copy the legacy `backups/` into the data directory if it exists. With the same Codex home and skills directory, run `local-worker --data-dir "$worker_copy" install-codex`. An untouched, tracked registration can then be updated. For a manually created or separately owned registration, choose a fresh Codex profile or remove the old entry through its original owner before registering the new one. Use the same data directory when verifying and unregistering a migrated integration.

## Other MCP clients and adapter development

Run `local-worker mcp-config`. Use the reported command and args to register `local-worker` in the client's local stdio configuration. Keep the client’s normal permissions in place. Copy the Fast, Deep, and Solo behavior above into your agent guidance and review every proposed patch.

The queue, snapshotting, sandbox, Ollama protocol, and MCP server live in `local_worker/`. Client integrations and prompts live in `local_worker/adapters/`. To add an adapter, implement `ClientAdapter` with `available()`, `install(launch)`, and `unregister(launch)`. Use `Launch.argv` or `Launch.stdio()` for the MCP registration. Both include the exact runtime data path and an isolated Python launch. A Python package can register its no-argument adapter factory in `pyproject.toml`:

```toml
[project.entry-points."local_worker.adapters"]
my_agent = "my_agent_package:MyAgentAdapter"
```

Install the adapter package in the Worker's virtual environment, then run `local-worker setup --client my_agent`. Store ownership metadata and backups in `launch.data_dir`. Preserve existing credentials, unrelated settings, and permission prompts. Remove only settings your adapter owns.

## Unregister

Run `local-worker unregister --client codex` or `local-worker unregister --client claude`, using the data directory from setup. Codex's original `install-codex`, `unregister-codex`, and `verify-codex` commands remain available. Unregister restores reviewed managed files from backup where applicable and preserves unrelated edits and user-modified managed content. When no client uses the Worker, remove the package or its dedicated virtual environment. Keep the data directory if you need task history, patches, or backups.

## Tests

```sh
python -m unittest discover -s tests -v
local-worker self-test
```

The unit suite covers adapter installation and rollback, runtime settings, and legacy state. The installed-package self-test exercises the real isolation backend using recorded model responses.
