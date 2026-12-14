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

Requirements: Python 3.11+, Node.js for npm-based servers, and any OpenAI-compatible model server. SidProof is built around [llama.cpp](https://github.com/ggml-org/llama.cpp)'s `llama-server` with small open models (tested with Qwen3.5-4B, Q4_K_M, on a 4-core laptop CPU).

```powershell
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"

# start a local model (tool calling needs --jinja)
llama-server -m Qwen3.5-4B-Q4_K_M.gguf --jinja -c 8192 --port 8089 --reasoning-budget 0

# probe a server without a model: tools, token cost, hidden instructions
.venv\Scripts\sidproof probe --tokenizer http://127.0.0.1:8089 -- npx -y @modelcontextprotocol/server-filesystem@2.4.3 C:\some\empty\folder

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

## Safety

**Right now SidProof starts the server as an ordinary process on your computer.** Only test servers you trust. A Docker sandbox mode (no network except an allowlist, read-only files, a log of network attempts) is the next milestone; until then, don't point SidProof at unknown servers.

Findings are evidence for a person to review, not verdicts. A pattern match in a description doesn't prove a server is malicious.

## Roadmap

1. Docker sandbox for untrusted servers, with network and file-write logging.
2. More suites for popular servers.
3. Public leaderboard and per-server report pages (static, GitHub Pages).
4. GitHub Action so server authors can catch regressions in CI.
5. Agent-skill testing (with and without the skill, trigger rate).
6. A SidProof MCP server so agents can look up a report before using a server.

## Development

```powershell
.venv\Scripts\python -m pytest
```
