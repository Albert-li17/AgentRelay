# Codex setup prompt

Paste this into Codex with the reviewed AgentRelay checkout open or its path supplied.

> Install AgentRelay from my reviewed local checkout. Read README.md and identify the current Linux, WSL2, or VM environment. Confirm it has Python 3.10+ with venv and pip, system Git, prlimit, Bubblewrap, and libseccomp. Use the per-user installer and the CLI path it prints. Preserve the current Local Worker installation and any independently managed configuration. Ask before changing system packages or replacing a conflicting registration.
>
> Check the local Ollama service on IPv4 loopback and list the installed models. Use the existing Fast and Deep model profiles when their models are available. Ask before downloading a model. Run doctor, self-test, and verify-codex. Run a live probe if the terminal can reach Ollama. Report which checks passed and which checks need the regular host terminal.
>
> Explain how to select Hybrid Fast, Hybrid Deep, and Solo. Use the TEC 1.0 contract for delegation. Keep project authorization local and explicit. Only authorize directories, file patterns, and fixed test commands I name. Keep runtime records and benchmark reports local. Restart Codex to load the installed global guidance and skills.
