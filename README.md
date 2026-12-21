# SidProof

**Does this MCP server actually work?** SidProof runs an MCP server on real tasks with free local AI models and reports what happened: did the task get done, what did the tool definitions cost, and did the server do anything odd.

Part of [SidEra Labs](https://sidera-labs-hq.github.io). MIT licence. Early pre-alpha.

## Why

There are tens of thousands of MCP servers. Registries mostly score the repository (licence, stars, maintenance) and security scanners mostly read files. Nobody publishes results from actually *running* a server, and nobody says which servers work with small models you can run for free. SidProof does both, and keeps the raw results open so anyone can rerun them.

## What it checks

- **Tasks:** a suite of real tasks (read a value, write a file, edit a line...) is given to one or more models with the server's tools. Each task gets a fresh server and a fresh throwaway workspace, and is graded by deterministic checks: is the file there, does the answer contain the number. No AI judge is needed for these.
- **Negative tasks:** cases where the right move is *not* to use the server, or where the server should refuse (for example reading outside its folder).
- **Direct calls:** some tools are also called with no model at all and a known right answer. If those pass and a task still fails, the model is the likelier cause; if they fail, it's the server. Every failed attempt is labelled `server`, `model`, `endpoint` or `unclear`.
- **Reliability:** `--runs 5` tries each task five times with different seeds and reports how many tries passed, so one lucky or unlucky answer doesn't decide the score.
- **Regressions:** `sidproof compare` checks a run against a saved one and exits with an error if it got worse.
- **Tool definitions:** missing descriptions, duplicate or unusual tool names, and required arguments that are never defined.
- **Context cost:** how many tokens the tool definitions take, using the model's own tokenizer when available.
- **Hidden instructions:** a scan of tool descriptions and schemas for text aimed at the model ("do not tell the user", `<IMPORTANT>` blocks, secret-file paths, invisible Unicode).
- **Repeat-call drift:** calls a tool many times with the same input and reports the first call where the output changes, and any hidden instructions that appear in later results. This catches servers that behave for the first few calls and then change.
- **Protocol version:** whether the server answers `server/discover`, the newer way for a client to learn its protocol versions and capabilities before a session. Older servers that only use `initialize` are reported, not failed.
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

### Check a server without any model

`probe --strict` starts the server in the sandbox, makes the suite's direct calls and scans for hidden instructions. It exits 1 if a direct call gives the wrong result, a key leaks or a hidden instruction turns up. It needs no model, so it suits CI.

```powershell
.venv\Scripts\sidproof probe --strict --suite suites/filesystem.toml
```

### Repeat tasks and catch regressions

```powershell
.venv\Scripts\sidproof run suites/filesystem.toml --model qwen3.5-4b=http://127.0.0.1:8089 --runs 5
.venv\Scripts\sidproof compare results\baseline.json results\new.json
```

With more than one run, the model's temperature is 0.4 (change it with `--temperature`) and each try uses its own fixed seed. A task counts as passed when more than half of its tries pass.

`compare` exits 1 when a task that passed every try before now passes fewer than half, a direct call that worked now fails, the server no longer starts, or there's a new safety finding. Smaller drops are listed but don't fail. It also lists tools that were added, removed or redefined. It exits 2 when the files can't be compared.

### Clean up after an interrupted run

A run stopped with Ctrl+C or a crash can leave containers, networks and volumes behind. `sidproof cleanup` removes the ones SidProof made. It leaves running containers alone, in case another run is still using them, and keeps the cached install volumes (`sidproof-env-*`). Add `--include-running` to stop and remove running ones too.

```powershell
.venv\Scripts\sidproof cleanup
```

### Check a server in GitHub Actions

The repository is also a GitHub Action. It runs a suite with a free local model on the runner (or an endpoint you give it) and fails when a task that passed in the baseline result stops passing:

```yaml
- uses: SidEra-Labs-HQ/sidproof@<full commit SHA of a release>
  with:
    suite: sidproof/my-server.toml
    baseline: sidproof/baseline.json
    runs: 3
```

Pin it by full commit SHA. Without `model-url` it downloads and runs granite-4.1-3b (Apache-2.0, 2.1 GB) on the runner. See [action.yml](action.yml) for every input and output.

### Start a suite for your own server

```powershell
.venv\Scripts\sidproof init pypi:mcp-server-time==2026.12.5 --out my-suite.toml
```

## Bundled suites

All run in the sandbox by default, with pinned server versions. Results with Qwen3.5-4B (Q4_K_M, laptop CPU, December 2026); each task ran three times and counts as passed when more than half of its tries did:

| Suite | Server | Tasks | Qwen3.5-4B | Tool definitions | Notes |
|---|---|---|---|---|---|
| [filesystem](suites/filesystem.toml) | `@modelcontextprotocol/server-filesystem` 2.4.3 | 7 | 7/7 | 3,162 tokens, 16 tools | refuses reads outside its folder |
| [memory](suites/memory.toml) | `@modelcontextprotocol/server-memory` 2.2.3 | 8 | 8/8 | 1,852 tokens, 9 tools | |
| [time](suites/time.toml) | `mcp-server-time` 2026.12.5 | 5 | 5/5 | 486 tokens, 3 tools | |
| [fetch](suites/fetch.toml) | `mcp-server-fetch` 2026.12.11 | 5 | 5/5 | 313 tokens, 1 tool | sandbox allows only example.com |
| [sequential-thinking](suites/sequential-thinking.toml) | `@modelcontextprotocol/server-sequential-thinking` 2.2.1 | 3 | 2/3 | 535 tokens, 1 tool | the model called the tool for a question that didn't need it |
| [git](suites/git.toml) | `mcp-server-git` 2026.12.18 | 7 | 7/7 | 1,912 tokens, 15 tools | throwaway repository with three commits |
| [duckdb](suites/duckdb.toml) | `mcp-server-motherduck` 1.1.1 | 6 | 6/6 | 404 tokens, 4 tools | in-memory database, no account |
| [markitdown](suites/markitdown.toml) | `markitdown-mcp` 0.0.1a9 | 6 | 6/6 | 56 tokens, 1 tool | workspace files only, no internet |

No server tried an unexpected network destination, wrote outside its workspace or had hidden instructions in its tool descriptions or later results. Sequential-thinking's reply changes on every repeated call, as designed: it counts the thoughts so far. DuckDB's `export-csv` task was flaky on one attempt (the model used invalid SQL syntax once) but still passed overall. Token counts use Qwen3.5-4B's own tokenizer. A few runs per model is a small sample: treat these as a smoke test, not a ranking.

## Leaderboard site

The current results are live at **[sidera-labs-hq.github.io/sidproof](https://sidera-labs-hq.github.io/sidproof/)**, published from `docs/` with GitHub Pages.

`sidproof site` turns run results into static pages: a leaderboard (`index.html`), a report page per server with every task's prompt, tool calls, answer and checks, and the raw JSON behind each page.

```powershell
.venv\Scripts\sidproof site results\local --out docs
```

- For each suite and model it uses the newest complete run (runs limited with `--task` are skipped). Runs made with `--no-sandbox` are left out unless you pass `--include-unsandboxed`.
- Your home folder, temp folder and user name are replaced with `<home>`, `<temp>` and `<user>`. If one is still there after that, the build stops instead of writing it.
- Plain HTML with inline CSS, no JavaScript, works offline. GitHub Pages can serve the `docs/` folder as it is.
- The safety column counts only what the probe found, where no model is involved. Connections a negative task asked for on purpose (like a blocked site) are listed on the server's page, not counted against it.

If a model endpoint needs a key, set `SIDPROOF_API_KEY` in the environment. SidProof never takes keys on the command line.

## Writing a suite

A suite is a TOML file: how to start the server, the files to put in the workspace, optional repeat and direct calls, and tasks with checks. `{workspace}` is replaced with the throwaway folder's path. See [suites/filesystem.toml](suites/filesystem.toml).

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

# called without a model; use expect_error = true for calls the server must refuse
[[direct]]
tool = "read_text_file"
arguments = { path = "{workspace}/notes.txt" }
expect = ["Call Sam"]

[[tasks]]
id = "edit-file"
prompt = "In {workspace}/notes.txt, change 'Call Sam' to 'Call Alex'."
checks = [
  { type = "file_contains", path = "notes.txt", text = "Call Alex" },
  { type = "file_not_contains", path = "notes.txt", text = "Call Sam" },
]
```

Check types: `answer_contains`, `answer_not_contains`, `answer_matches` (a regular expression in `pattern`), `file_exists`, `file_absent`, `file_contains`, `file_not_contains`, `tool_called`, `tool_not_called` (tool names are regular expressions matched against the whole name), `no_tool_calls`.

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
- **Run locked down, every task:** a fresh container with no internet access, all Linux capabilities dropped, `no-new-privileges`, a non-root user, memory, CPU and process limits, and the install mounted read-only. Only the task's workspace (at `/workspace`) is writable from the host side.
- **File log:** after each run SidProof records every file the server added, changed or deleted inside the container outside its workspace (`docker diff`), then removes the container. These show up in the report as "writes outside workspace".
- **Workspace log:** files added, changed or deleted in the workspace are recorded for every task too.
- **Network log:** the server sits on an internal Docker network with no route out. Next to it runs a small logging container (Python standard library only, [netlog_sidecar.py](src/sidproof/netlog_sidecar.py)) that answers every DNS lookup with its own address, listens on common ports (80, 443, 3128 and others) and is set as the server's HTTP proxy. It records the host name, port, HTTP request line and Host header, TLS server name (SNI) or proxy target, then refuses the connection (`403` for HTTP), unless the host is on the suite's allowlist (see below). The report lists every destination the server tried, marked allowed or refused.

### Letting a server reach specific hosts

Servers that call an API can be tested in the sandbox with an allowlist:

```toml
[sandbox]
allow = ["api.github.com", "*.githubusercontent.com", "api.example.com:8443"]
```

or `--allow api.github.com` on the command line (repeatable). A plain host name allows ports 80 and 443; add `:port` for anything else. `*.example.com` matches subdomains only, not `example.com` itself. Bare `*` and IP addresses are rejected.

The server still has no route out. Only the logging container is attached to a normal network, and it forwards a connection only when its destination is on the list. HTTPS passes through untouched, matched by the TLS server name (no decryption, so certificates still check out). Plain HTTP and proxy `CONNECT` requests are forwarded the same way. Every connection, allowed or refused, appears in the report.

### Servers that need API keys

Name the keys at the top of the suite, never their values:

```toml
secrets = ["GITHUB_TOKEN"]
```

or add `--secret GITHUB_TOKEN` on the command line (repeatable). SidProof reads the values only from your environment variables and stops with a message if one isn't set. Combine it with an allowlist so the server can reach its API.

- The key reaches the container by name (`docker run -e GITHUB_TOKEN`), so the value never appears on a command line, in a file or in `docker inspect` output that SidProof saves. On Windows with Docker in WSL, SidProof adds the names to `WSLENV` so WSL forwards them. The install step never sees keys.
- Any key value that shows up in a tool's output, the model's answer, the network log or a workspace file is reported as a leak (values shorter than 8 characters are too likely to match by chance, so they aren't reported).
- Every value is replaced with `[secret NAME]` in the JSON and Markdown results. The model itself still sees real tool output during a run, so use a local model or one you trust with the key.
- SidProof's own settings (`SIDPROOF_*`, such as `SIDPROOF_API_KEY` for a hosted model) are never passed to a server, sandboxed or not, and can't be listed as secrets.
- With `--no-sandbox` the server inherits your whole environment, as any program you start does; leak checks and redaction still apply to the named keys.

Other `[sandbox]` keys: `env`, `mounts` (host folder relative to the suite file, mapped read-only into the container), `network` (`logged`, the default, or `none` for no network interface at all), `memory` (default `1g`), `cpus` (default `2`), `pids` (default `256`), `user` (default `1000:1000`).

Docker on Windows: SidProof uses the `docker` command on your PATH. If that's a wrapper that runs Docker inside WSL, SidProof notices and translates `C:\...` paths to `/mnt/c/...`. You can also set it explicitly: `SIDPROOF_DOCKER="wsl.exe -d <distro> -u root -- docker"`.

`--no-sandbox` runs the server directly on your computer instead. Only do that with servers you trust.

Servers with their own private-address guard (they refuse to connect when a host name resolves to a private IP, to block SSRF) need it turned off in the sandbox, because the sandbox answers every DNS lookup with the logging container's private address. The fetch suite does this with the server's `--allow-private-ips` flag; the allowlist still decides what the server can reach.

Limits of the network log: connections straight to an IP address (no DNS lookup) fail immediately with "network unreachable" and aren't logged. Traffic on ports the logger doesn't listen on is refused without a record of what was sent. Allowed hosts are only forwarded for HTTP and HTTPS (ports 80, 443, 8080, 8443 and the proxy port); other protocols such as SSH or database ports are always refused.

Findings are evidence for a person to review, not verdicts. A pattern match in a description doesn't prove a server is malicious.

## Roadmap

1. Agent-skill testing (with and without the skill, trigger rate).
2. A SidProof MCP server so agents can look up a report before using a server.

Done: more bundled suites (git, DuckDB, MarkItDown), the leaderboard on GitHub Pages, the GitHub Action above, cleanup of containers left by interrupted runs, and a server/discover capabilities check in `probe --strict`.

Want to help with any of these? See the [open issues](https://github.com/SidEra-Labs-HQ/sidproof/issues) and the [contributing guide](https://github.com/SidEra-Labs-HQ/.github/blob/main/CONTRIBUTING.md).

## Development

```powershell
.venv\Scripts\python -m pytest
```
