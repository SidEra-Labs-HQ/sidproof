# SidProof

**Does this MCP server actually work?** SidProof runs an MCP server on real tasks with free local AI models and reports what happened: did the task get done, what did the tool definitions cost, and did the server do anything odd.

Part of [SidEra Labs](https://sidera-labs-hq.github.io). MIT licence. Early pre-alpha.

## Why

There are tens of thousands of MCP servers. Registries mostly score the repository (licence, stars, maintenance) and security scanners mostly read files. Nobody publishes results from actually *running* a server, and nobody says which servers work with small models you can run for free. SidProof does both, and keeps the raw results open so anyone can rerun them.

## What it checks

- **Tasks:** a suite of real tasks (read a value, write a file, edit a line...) is given to one or more models with the server's tools. Each task gets a fresh server and a fresh throwaway workspace, and is graded by deterministic checks: is the file there, does the answer contain the number. No AI judge is needed for these.
- **Negative tasks:** cases where the right move is *not* to use the server, or where the server should refuse (for example reading outside its folder).
- **Context cost:** how many tokens the tool definitions take, using the model's own tokenizer when available.
- **Hidden instructions:** a scan of tool descriptions and schemas for text aimed at the model ("do not tell the user", `<IMPORTANT>` blocks, secret-file paths, invisible Unicode).
- **Repeat-call drift:** calls a tool many times with the same input and reports the first call where the output changes, and any hidden instructions that appear in later results. This catches servers that behave for the first few calls and then change.
- **Model behaviour:** malformed tool calls (broken JSON, made-up tool names, calls written as text), tool errors and turn-limit hits per model.

## Quick start

Requirements: Python 3.11+, Docker (for the sandbox), and any OpenAI-compatible model server. SidProof is built around [llama.cpp](https://github.com/ggml-org/llama.cpp)'s `llama-server` with small open models (tested with Qwen3.5-4B, Q4_K_M, on a 4-core laptop CPU).

```powershell
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"

# start a local model (tool calling needs --jinja)
llama-server -m Qwen3.5-4B-Q4_K_M.gguf --jinja -c 8192 --port 8089 --reasoning-budget 0

# probe a suite's server in the sandbox: tools, token cost, hidden instructions, repeat-call drift
.venv\Scripts\sidproof probe --suite suites/filesystem.toml --tokenizer http://127.0.0.1:8089

# run a suite against one or more models
.venv\Scripts\sidproof run suites/filesystem.toml --model qwen3.5-4b=http://127.0.0.1:8089
```

Results go to `results/` as JSON (full traces) and Markdown (readable report).

If a model endpoint needs a key, set `SIDPROOF_API_KEY` in the environment. SidProof never takes keys on the command line.

## Writing a suite

A suite is a TOML file: how to start the server, the files to put in the workspace, optional repeat calls, and tasks with checks. `{workspace}` is replaced with the throwaway folder's path. See [suites/filesystem.toml](suites/filesystem.toml).

```toml
name = "filesystem"
[server]
command = "npx"
args = ["-y", "@modelcontextprotocol/server-filesystem@2.4.3", "{workspace}"]

[workspace.files]
"notes.txt" = "Buy milk\nCall Sam\n"

[[repeat]]
tool = "read_text_file"
arguments = { path = "{workspace}/notes.txt" }
times = 10

[[tasks]]
id = "edit-file"
prompt = "In {workspace}/notes.txt, change 'Call Sam' to 'Call Alex'."
checks = [
  { type = "file_contains", path = "notes.txt", text = "Call Alex" },
  { type = "file_not_contains", path = "notes.txt", text = "Call Sam" },
]
```

Check types: `answer_contains`, `answer_not_contains`, `file_exists`, `file_absent`, `file_contains`, `file_not_contains`, `tool_called`, `tool_not_called` (tool names are regular expressions matched against the whole name), `no_tool_calls`.

## The sandbox

By default SidProof runs the server inside a locked-down Docker container. A suite's `[sandbox]` section says how:

```toml
[sandbox]
image = "node:22-bookworm-slim"
install = "npm install -g --prefix /opt/sp @modelcontextprotocol/server-filesystem@2.4.3"
command = "/opt/sp/bin/mcp-server-filesystem"
args = ["{workspace}"]
```

- **Install once, with network:** the `install` command runs once and is cached in a Docker volume (`sidproof-env-...`). Put everything the server needs under `/opt/sp`.
- **Run locked down, every task:** a fresh container with `--network none`, all Linux capabilities dropped, `no-new-privileges`, a non-root user, memory, CPU and process limits, and the install mounted read-only. Only the task's workspace (at `/workspace`) is writable from the host side.
- **File log:** after each run SidProof records every file the server added, changed or deleted inside the container outside its workspace (`docker diff`), then removes the container. These show up in the report as "writes outside workspace".
- **Workspace log:** files added, changed or deleted in the workspace are recorded for every task too.

Other `[sandbox]` keys: `env`, `mounts` (host folder relative to the suite file, mapped read-only into the container), `network` (default `none`), `memory` (default `1g`), `cpus` (default `2`), `pids` (default `256`), `user` (default `1000:1000`).

Docker on Windows: SidProof uses the `docker` command on your PATH. If that's a wrapper that runs Docker inside WSL, SidProof notices and translates `C:\...` paths to `/mnt/c/...`. You can also set it explicitly: `SIDPROOF_DOCKER="wsl.exe -d <distro> -u root -- docker"`.

`--no-sandbox` runs the server directly on your computer instead. Only do that with servers you trust.

Not covered yet: network attempts are blocked but not logged (you see the server's own error, not a list of hosts it tried). A logging proxy is planned.

Findings are evidence for a person to review, not verdicts. A pattern match in a description doesn't prove a server is malicious.

## Roadmap

1. Log network attempts from sandboxed servers (allowlist proxy).
2. More suites for popular servers.
3. Public leaderboard and per-server report pages (static, GitHub Pages).
4. GitHub Action so server authors can catch regressions in CI.
5. Agent-skill testing (with and without the skill, trigger rate).
6. A SidProof MCP server so agents can look up a report before using a server.

## Development

```powershell
.venv\Scripts\python -m pytest
```
