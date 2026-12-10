# AgentRelay

AgentRelay connects Codex to Local Worker, which runs delegated coding tasks against a bounded project snapshot using local Ollama. Codex plans the work and verifies the returned patch. The Worker uses the Task Execution Contract (TEC) 1.0 to pin the authorized source, coordinate overlapping tasks, and return evidence from the exact authorized test commands.

## Install

Use a regular terminal on Linux, WSL2, or a Linux VM. Run Codex, the Worker, and Ollama together in that environment. The Worker needs Linux user and PID namespaces, Bubblewrap, libseccomp, system Python 3, Git, and `prlimit`. The package requires Python 3.10+ with venv and pip. System Node.js is optional for JavaScript tasks.

On Debian or Ubuntu, install any missing system dependencies.

```sh
sudo apt install python3 python3-venv git bubblewrap libseccomp2 util-linux
```

From a reviewed copy of this project, run:

```sh
./install.sh                 # Detect and configure Codex when available
./install.sh --client codex  # Require Codex for setup
./install.sh --client none   # Install the package and check the sandbox
```

The installer selects a compatible Python and creates a per-user environment at `${XDG_DATA_HOME:-$HOME/.local/share}/local-worker-venv`. It prints the absolute CLI path. The examples below use `local-worker` as shorthand for that path. Set `LOCAL_WORKER_PYTHON` or `LOCAL_WORKER_VENV` to select an interpreter or an absolute environment path. The project uses setuptools and wheel to build and has zero Python runtime dependencies. To install offline from a built wheel, set `LOCAL_WORKER_PACKAGE` to its path before running the installer.

The sandbox check must pass before Codex registration. If dependencies or namespaces are unavailable, repair the host setup through your OS administrator. On WSL2, use a user-owned Linux filesystem for projects and state.

For an assisted installation, paste the [setup prompt](SETUP_PROMPT.md) into Codex.

## Run and verify

Start Ollama locally. The shipped Fast and Deep profiles use `qwen4:35b-a3b-q4_K_M`, with mode-specific context and generation budgets. Use `ollama list` to check the available tags. Other locally installed models can use the [model profile workflow](docs/model_profiles.md). The inference endpoint is fixed at `127.0.0.1:11434`.

```sh
local-worker doctor
local-worker status
local-worker self-test
local-worker verify-codex
local-worker probe --mode fast
```

| Command | What it checks |
| --- | --- |
| `doctor` | Host dependencies, Codex discovery, and the sandbox |
| `self-test` | Offline inference fixtures, sandbox and queue behavior, and all five MCP tools over stdio |
| `verify-codex` | Global skills, TEC submission and result retrieval, and all five MCP calls through a fresh Codex process |
| `probe --mode fast` or `probe --mode deep` | Live local tool protocol, context retrieval, and inference metrics |
| `live-smoke` or `verify-codex --live` | Live implementation and repair with independent patch and test verification |
| `benchmark` | Six local TEC fixtures across Fast and Deep, with independent verification |

Run live checks from a terminal with loopback access. Benchmark reports remain local and can be used to activate a candidate configuration for the exact tested profiles. [Local model profiles](docs/model_profiles.md).

## Select Fast, Deep, or Solo

Restart Codex after setup. A new session starts in Hybrid Fast. Select a mode by itself or alongside a request. The latest explicit selection persists for that session.

| Mode | Codex shortcut | Behavior |
| --- | --- | --- |
| Hybrid Fast | `$local-worker-fast` | Delegate suitable work with TEC `profile="fast"` |
| Hybrid Deep | `$local-worker-deep` | Delegate suitable work with TEC `profile="deep"` |
| Solo | `$solo` | Work directly in Codex without Worker delegation |

The installer writes managed guidance to the user-level `AGENTS.md` and installs the four skills under `~/.agents/skills`. A nonempty `AGENTS.override.md` can take precedence. New managed registrations use Codex's `default_tools_approval_mode = "approve"` for this MCP server. The Worker still requires local project authorization, limits all task paths, and returns patches for review. Existing edited or independently managed registrations are preserved.

## Authorize a project and delegate

The current account's home and system temporary directories are trusted roots by default. For a project on another mount, first register its parent, then authorize the project separately. Choose the lowest suitable permission, `read`, `edit`, or `test`.

```sh
# For project directories outside the default roots
local-worker trust-root /absolute/projects
local-worker roots

# From inside the project
local-worker authorize "$(pwd -P)" \
  --allow 'src/**' --allow 'tests/**' --permissions test \
  --test-command '["python3","-m","unittest","discover","-s","tests","-v"]'
```

When supplied, `--test-command` fixes the exact argv accepted for testing. Change or remove the grant with `authorize` or `revoke`. `untrust-root` revokes the associated project grants. Trusted roots and projects are pinned to their filesystem identities.

Ask Codex for a bounded task. For example, “Correct the lower-bound check in the rates validator. Preserve the existing tests and review the patch.” The delegation skill sends a TEC contract with separate read and write scopes, authorized validation commands, protected tests, and checkable acceptance criteria. The server supports older flat MCP requests for compatibility. [Task Execution Contract 1.0](docs/task_execution_contract.md).

| MCP tool | Purpose |
| --- | --- |
| `worker_status` | Check the sandbox, local inference profiles, and queue |
| `delegate_task` | Submit a TEC contract or a legacy flat request |
| `get_task_status` | Poll the task phase and TEC lifecycle |
| `get_task_result` | Read validation receipts, acceptance evidence, and a patch path |
| `cancel_task` | Cancel a queued task or request cancellation of an active task |

Review the proposed changes before applying them to the worktree.

```sh
git apply --stat -p2 /path/to/changes.patch
git apply --check -p2 /path/to/changes.patch
git apply -p2 /path/to/changes.patch
```

## Isolation and storage

- Bubblewrap isolates mounts, users, and processes. Seccomp blocks networking, subprocess creation, namespace changes, and other restricted syscalls. Tests see a read-only snapshot and can write temporary files. Patch application uses a disposable candidate that is checked for unauthorized edits.
- Snapshots stay within authorized paths, skip secrets and links, and exclude nested mounts. TEC pins the snapshot before inference, coordinates overlapping work, and rechecks the source before returning evidence. Codex reviews the current source and reruns acceptance tests before integration.
- The Worker processes one task at a time. A snapshot can contain up to 4,000 files, 64 MiB total, and 2 MiB per file. Tasks can use up to 60 minutes and 32 inference rounds.
- Only a trusted local Ollama service receives authorized source. The Worker rejects remote models and uses IPv4 loopback directly. Full diagnostics and model thinking stay local.
- Data defaults to `${XDG_STATE_HOME:-$HOME/.local/state}/local-worker`. It contains project grants, task records, logs, profile overrides, and private configuration backups. Set `LOCAL_WORKER_DATA_DIR` or use `local-worker --data-dir /absolute/path COMMAND` before the subcommand. Use the same data directory for setup, operations, and removal.

## Upgrade or import legacy data

For a prior packaged AgentRelay installation, rerun `./install.sh` to upgrade the environment and refresh the managed Codex files. Finish or cancel existing tasks and close their clients before switching versions. Existing default-root project grants and terminal task records remain readable. The new `trust-root` command replaces the old settings-based external roots. The `models` commands replace this package's previous model override settings. Set the required model tags in a candidate profile, then check, benchmark, and activate it. Keep Ollama on port 11434.

To inspect data from the standalone Local Worker, copy its `state/` into a fresh private data directory after closing its clients. Use the new CLI with `--data-dir`. Reauthorize projects whose paths or identities changed. Log and patch paths are resolved inside the copy.

```sh
legacy="$HOME/.local/share/local-worker"
worker_copy="$(mktemp -d)"
cp -a "$legacy/state" "$worker_copy/state"
local-worker --data-dir "$worker_copy" projects
local-worker --data-dir "$worker_copy" status
```

To migrate a tracked Codex registration to the copy, copy its `backups/` as well, keep the same Codex configuration and skills directories, and run `local-worker --data-dir "$worker_copy" install-codex`. For an independently managed entry, choose a fresh Codex configuration or remove that entry through its original owner before setup.

## Unregister

Run `local-worker unregister-codex` with the data directory used at setup. It removes or restores managed configuration and preserves user edits. When Codex has finished any active work, remove the virtual environment if desired. Keep the data directory if you need history, patches, or backups.

## Run the regression tests

```sh
python -m unittest discover -s tests -v
local-worker self-test
```

Unit tests exercise contracts, protected tests, patch handling, model profiles, trusted roots, migration, and setup. The installed-package self-test uses real Linux isolation with recorded model responses.
