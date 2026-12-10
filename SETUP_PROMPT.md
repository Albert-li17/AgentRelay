# Agent setup prompt

Paste the following into your coding agent with the reviewed Local Worker checkout open or its path supplied.

> Install Local Worker from my reviewed local checkout. Read its README.md and identify the current coding agent and host environment. Use the built-in Codex or Claude Code adapter when applicable. For another MCP-compatible coding agent, use the generated local stdio configuration and preserve the client's normal permission prompts.
>
> Check that this is a Linux environment with a usable Bubblewrap and seccomp sandbox, Python 3.10+ with venv and pip, system Git, prlimit, and system Python. On macOS or Windows, use an existing Linux VM or WSL2 environment if available. If an OS dependency or sandbox capability is missing, tell me what the host needs and preserve its security controls. Use the per-user installer and the CLI path it prints. Keep the legacy Worker, existing client registrations, and user settings intact if there is a conflict. Ask before replacing a separate installation or installing system packages.
>
> Check the current local Ollama service and installed models. Use IPv4 loopback and an installed local Qwen model. Ask before downloading a model. Run the Worker's doctor and self-test, then run the native tool probe if local Ollama is reachable. Check the coding agent's MCP registration and mode skills. If the active session needs a restart, report the exact restart and verification steps. Report which checks passed and which checks need the regular host terminal.
>
> Explain how to select Hybrid Fast, Hybrid Deep, and Solo in this agent. Keep repository authorization local and explicit. Only authorize directories and file patterns I name, using the lowest permission level that covers the requested work. Keep credentials, configuration backups, logs, tasks, and patches out of the checkout. Do not publish the repository.
