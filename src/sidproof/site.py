"""Build the public leaderboard: static HTML pages from run results, ready for GitHub Pages.

For each suite the newest complete, sandboxed run per model is used. Paths that could identify the
computer that ran it (home folder, temp folder, user name) are replaced before anything is written,
and the build stops if one is still there.
"""

from __future__ import annotations

import datetime as dt
import getpass
import html
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import __version__
from .verdict import attempts, counts

REPO_URL = "https://github.com/sidera-labs-hq/sidproof"
MAX_RESULT_CHARS = 2000


class SiteError(RuntimeError):
    pass


# ---------------------------------------------------------------- private details

def private_strings() -> list[tuple[re.Pattern[str], str]]:
    """(pattern, placeholder) pairs for this computer: temp folder, home folder, user name (whole word)."""
    pairs: list[tuple[re.Pattern[str], str]] = []
    for path, label in ((tempfile.gettempdir(), "<temp>"), (str(Path.home()), "<home>")):
        if path and len(path) > 3:
            for variant in sorted({path, path.replace("\\", "/"), path.replace("\\", "\\\\")}, key=len, reverse=True):
                pairs.append((re.compile(re.escape(variant), re.IGNORECASE), label))
    try:
        user = getpass.getuser()
    except Exception:
        user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    if len(user) >= 3:
        pairs.append((re.compile(rf"(?<![A-Za-z0-9]){re.escape(user)}(?![A-Za-z0-9])", re.IGNORECASE), "<user>"))
    return pairs


def scrub(obj: Any, pairs: list[tuple[re.Pattern[str], str]]) -> Any:
    if isinstance(obj, str):
        for pattern, label in pairs:
            obj = pattern.sub(label, obj)
        return obj
    if isinstance(obj, dict):
        return {scrub(k, pairs): scrub(v, pairs) for k, v in obj.items()}
    if isinstance(obj, list):
        return [scrub(v, pairs) for v in obj]
    return obj


def assert_clean(text: str, pairs: list[tuple[re.Pattern[str], str]], where: str) -> None:
    for pattern, _ in pairs:
        if pattern.search(text):
            raise SiteError(f"{where} still contains a private path or name; not publishing it")


# ---------------------------------------------------------------- choosing runs

@dataclass
class SuiteEntry:
    suite: str
    description: str
    server: dict[str, Any]
    probe: dict[str, Any]
    started: str
    models: list[dict[str, Any]] = field(default_factory=list)  # newest run per model
    runs: list[dict[str, Any]] = field(default_factory=list)  # the runs those came from

    @property
    def slug(self) -> str:
        return re.sub(r"[^a-z0-9]+", "-", self.suite.lower()).strip("-")

    @property
    def tasks(self) -> int:
        return max((m["summary"]["tasks"] for m in self.models), default=0)


def load_runs(folder: Path) -> list[dict[str, Any]]:
    runs = []
    for path in sorted(folder.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and "models" in data and "suite" in data and "probe" in data:
            runs.append(data)
    return runs


def select(runs: list[dict[str, Any]], include_unsandboxed: bool = False) -> list[SuiteEntry]:
    """Newest complete run per (suite, model)."""
    by_suite: dict[str, list[dict[str, Any]]] = {}
    for run in runs:
        if run.get("probe", {}).get("error"):
            continue
        if not run.get("sandboxed") and not include_unsandboxed:
            continue
        by_suite.setdefault(run["suite"], []).append(run)
    entries = []
    for name, suite_runs in sorted(by_suite.items()):
        suite_runs.sort(key=lambda r: r["started"])
        newest = suite_runs[-1]
        # A run with fewer tasks than the most any run had was limited with --task: not a full result.
        full = max((len(m["tasks"]) for run in suite_runs for m in run["models"]), default=0)
        chosen: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        for run in suite_runs:
            for m in run["models"]:
                # A run whose model stopped answering says nothing about the server.
                silent = (m["summary"].get("failure_causes") or {}).get("endpoint", 0)
                if len(m["tasks"]) >= full and not silent:
                    chosen[m["model"]] = (run, m)  # later runs replace earlier ones
        if not chosen:
            continue
        entry = SuiteEntry(name, newest.get("description", ""), newest["server"], newest["probe"], newest["started"])
        for model in sorted(chosen):
            run, m = chosen[model]
            entry.models.append({**m, "run_started": run["started"], "sidproof_version": run["sidproof_version"]})
            if run not in entry.runs:
                entry.runs.append(run)
        entries.append(entry)
    return entries


# ---------------------------------------------------------------- HTML helpers

def e(value: Any) -> str:
    return html.escape(str(value), quote=True)


def pct(rate: float) -> str:
    return f"{rate * 100:.0f}%"


def score_class(rate: float) -> str:
    return "good" if rate >= 0.9 else "fair" if rate >= 0.6 else "poor"


def score_text(s: dict[str, Any]) -> str:
    """Tasks passed, plus the attempts when each task was tried more than once."""
    tried = s.get("attempts", s["tasks"])
    extra = f" <small>({s['attempts_passed']}/{tried} tries)</small>" if tried > s["tasks"] else ""
    return f"{s['passed']}/{s['tasks']}{extra}"


def server_label(entry: SuiteEntry) -> str:
    probe = entry.probe
    name = probe.get("server_name") or entry.suite
    version = probe.get("server_version") or ""
    return f"{name} {version}".strip()


def safety_flags(entry: SuiteEntry) -> dict[str, int]:
    probe = entry.probe
    sb = probe.get("sandbox") or {}
    # Only the probe counts: no model is involved, so anything refused there is the server's own idea.
    # Tasks can ask for blocked hosts on purpose (negative tasks); those are listed on the report page.
    refused = {d for d in sb.get("network_destinations", []) if "(refused)" in d}
    return {
        "hidden": len([f for f in probe.get("findings", []) if f.get("severity") in ("high", "medium")])
        + sum(len(r.get("findings", [])) for r in probe.get("repeat", [])),
        "drift": sum(1 for r in probe.get("repeat", []) if r.get("first_change_at")),
        "writes": len(sb.get("filesystem_changes", [])) + sum(m["summary"].get("outside_writes", 0) for m in entry.models),
        "refused": len(refused),
        "broken": sum(1 for d in probe.get("direct") or [] if not d["passed"]),
        "leaks": len(probe.get("secret_leaks", [])) + sum(m["summary"].get("secret_leaks", 0) for m in entry.models),
    }


CSS = """
:root{--bg:#fbfaf7;--fg:#1d1d1b;--muted:#6b6a64;--line:#e4e1d8;--card:#fff;--accent:#2f5d8a;
--good:#1f7a4d;--good-bg:#e5f3ea;--fair:#8a5a00;--fair-bg:#fbf0d9;--poor:#a3302a;--poor-bg:#f8e3e1;
--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
@media (prefers-color-scheme:dark){:root{--bg:#161614;--fg:#ecebe6;--muted:#a19f97;--line:#2e2d29;--card:#1e1e1b;
--accent:#8cb4dc;--good:#7fd1a4;--good-bg:#173226;--fair:#e6c06b;--fair-bg:#33290f;--poor:#f09a92;--poor-bg:#3a1c1a}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif}
a{color:var(--accent)}
.wrap{max-width:1080px;margin:0 auto;padding:0 20px}
header.site{border-bottom:1px solid var(--line);padding:14px 0;margin-bottom:28px}
header.site .wrap{display:flex;gap:16px;align-items:baseline;flex-wrap:wrap}
header.site a.brand{font-weight:700;text-decoration:none;color:var(--fg);font-size:18px}
header.site nav{display:flex;gap:16px;font-size:14px}
h1{font-size:30px;line-height:1.2;margin:0 0 8px}
h2{font-size:21px;margin:36px 0 10px}
h3{font-size:17px;margin:24px 0 8px}
p.lead{font-size:18px;color:var(--muted);margin:0 0 20px;max-width:720px}
.table-scroll{overflow-x:auto;border:1px solid var(--line);border-radius:8px;background:var(--card)}
table{border-collapse:collapse;width:100%;font-size:14px}
th,td{padding:9px 12px;text-align:left;border-bottom:1px solid var(--line);vertical-align:top}
th{font-weight:600;color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.04em;white-space:nowrap}
tr:last-child td{border-bottom:0}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.score{display:inline-block;padding:1px 8px;border-radius:999px;font-weight:600;font-variant-numeric:tabular-nums}
.score.good{color:var(--good);background:var(--good-bg)}.score.fair{color:var(--fair);background:var(--fair-bg)}
.score.poor{color:var(--poor);background:var(--poor-bg)}
.flag{color:var(--poor);font-weight:600}.ok{color:var(--muted)}
.muted{color:var(--muted)}small{font-size:13px}
code{font-family:var(--mono);font-size:.9em}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin:18px 0}
.card{border:1px solid var(--line);border-radius:8px;padding:12px 14px;background:var(--card)}
.card .k{font-size:12px;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}
.card .v{font-size:22px;font-weight:650;font-variant-numeric:tabular-nums}
details{border:1px solid var(--line);border-radius:8px;background:var(--card);margin:8px 0}
details>summary{cursor:pointer;padding:10px 14px;list-style:none;display:flex;gap:10px;align-items:center}
details>summary::-webkit-details-marker{display:none}
details>summary::before{content:"\\25B8";color:var(--muted)}details[open]>summary::before{content:"\\25BE"}
details .body{padding:0 14px 12px;border-top:1px solid var(--line)}
pre{font-family:var(--mono);font-size:12.5px;background:var(--bg);border:1px solid var(--line);border-radius:6px;
padding:8px 10px;overflow-x:auto;white-space:pre-wrap;word-break:break-word;max-height:320px;overflow-y:auto}
.pass{color:var(--good);font-weight:650}.fail{color:var(--poor);font-weight:650}
ul.plain{padding-left:18px;margin:6px 0}
footer{border-top:1px solid var(--line);margin-top:48px;padding:18px 0 40px;color:var(--muted);font-size:13px}
"""


def page(title: str, body: str, root: str = "") -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(title)}</title>
<meta name="description" content="SidProof runs MCP servers on real tasks with free local AI models, in a sandbox, and publishes what happened.">
<style>{CSS.strip()}</style>
</head>
<body>
<header class="site"><div class="wrap">
<a class="brand" href="{root}index.html">SidProof</a>
<nav><a href="{root}index.html">Leaderboard</a><a href="{root}index.html#method">How it works</a><a href="{REPO_URL}">Source</a></nav>
</div></header>
<main class="wrap">
{body}
</main>
<footer><div class="wrap">
Built with SidProof {e(__version__)}, part of <a href="https://sidera-labs-hq.github.io">SidEra Labs</a>. MIT licence.
Results are evidence to review, not verdicts. Raw data for every page is published next to it.
</div></footer>
</body>
</html>
"""


# ---------------------------------------------------------------- pages

def index_html(entries: list[SuiteEntry], built: str) -> str:
    models = sorted({m["model"] for en in entries for m in en.models})
    head = "".join(f'<th class="num">{e(m)}</th>' for m in models)
    rows = []
    for en in entries:
        by_model = {m["model"]: m["summary"] for m in en.models}
        cells = []
        for model in models:
            s = by_model.get(model)
            cells.append('<td class="num"><span class="muted">not run</span></td>' if s is None else
                         f'<td class="num"><span class="score {score_class(s["pass_rate"])}">'
                         f'{score_text(s)}</span></td>')
        flags = safety_flags(en)
        issues = [f"{flags['hidden']} hidden instructions" if flags["hidden"] else "",
                  f"{flags['writes']} writes outside workspace" if flags["writes"] else "",
                  f"{flags['refused']} refused connections" if flags["refused"] else "",
                  f"{flags['leaks']} key leaks" if flags["leaks"] else "",
                  f"{flags['broken']} direct calls failed" if flags["broken"] else ""]
        issues = [i for i in issues if i]
        safety = (f'<span class="flag">{e(", ".join(issues))}</span>' if issues
                  else '<span class="ok">nothing found</span>')
        rows.append(
            f'<tr><td><a href="servers/{en.slug}.html"><strong>{e(en.suite)}</strong></a><br>'
            f'<small class="muted">{e(server_label(en))}</small></td>'
            f'{"".join(cells)}'
            f'<td class="num">{len(en.probe.get("tools", []))}</td>'
            f'<td class="num">{en.probe.get("tool_tokens", 0):,}</td>'
            f'<td>{safety}</td></tr>')
    model_rows = []
    for model in models:
        sums = [m["summary"] for en in entries for m in en.models if m["model"] == model]
        tasks = sum(s["tasks"] for s in sums)
        passed = sum(s["passed"] for s in sums)
        rate = passed / tasks if tasks else 0.0
        model_rows.append(
            f'<tr><td><strong>{e(model)}</strong></td><td class="num">{len(sums)}</td>'
            f'<td class="num"><span class="score {score_class(rate)}">{passed}/{tasks} ({pct(rate)})</span></td>'
            f'<td class="num">{sum(s["malformed_calls"] for s in sums)}</td>'
            f'<td class="num">{sum(s["turn_limit_hits"] for s in sums)}</td></tr>')
    body = f"""
<h1>Does this MCP server actually work?</h1>
<p class="lead">SidProof gives MCP servers real tasks, hands them to free AI models you can run on a laptop, and checks
the results. Every server runs in a locked-down sandbox where every file it touches and every connection it tries is logged.</p>

<h2>Servers</h2>
<div class="table-scroll"><table>
<thead><tr><th>Server</th>{head}<th class="num">Tools</th><th class="num">Tool tokens</th><th>Safety checks</th></tr></thead>
<tbody>{"".join(rows) or '<tr><td colspan="9">No results yet.</td></tr>'}</tbody>
</table></div>
<p><small class="muted">Model columns show tasks passed. Tool tokens: how much of the model's context the tool
definitions use on every request. Safety checks come from the probe, where no model is involved: hidden instructions in
tool descriptions or results, files written outside the workspace, connections to hosts the suite didn't allow, and API keys exposed.</small></p>

<h2>Models</h2>
<div class="table-scroll"><table>
<thead><tr><th>Model</th><th class="num">Suites</th><th class="num">Tasks passed</th><th class="num">Malformed calls</th><th class="num">Turn-limit hits</th></tr></thead>
<tbody>{"".join(model_rows)}</tbody>
</table></div>

<h2 id="method">How it works</h2>
<ul class="plain">
<li><strong>Real tasks, checked by rules.</strong> Each suite has tasks like "change this line in notes.txt" or "what time is 14:00 New York in Tokyo".
Each task gets a fresh server and workspace, and is graded by fixed checks (is the file there, does the answer contain the number). No AI judge.</li>
<li><strong>Negative tasks.</strong> Some tasks should <em>not</em> use the server, or should be refused, like reading files outside the workspace.</li>
<li><strong>Sandbox.</strong> Servers run in Docker as a non-root user with no Linux capabilities, a read-only install and memory and process limits.
They have no internet unless the suite allows specific hosts, and every connection attempt is logged.</li>
<li><strong>Probe.</strong> Tool descriptions are scanned for hidden instructions aimed at the model, and tools are called repeatedly to catch servers that change behaviour after a few calls.</li>
<li><strong>Direct calls.</strong> Some tools are also called without any model, with a known right answer. If a task fails although its tools pass these calls, the model is the likelier cause. If the direct call fails too, it's the server.</li>
<li><strong>Repeated tries.</strong> Where a score shows tries, each task ran several times with different seeds, and counts as passed when more than half of its tries did. Scores without tries come from a single run.</li>
<li><strong>Small sample.</strong> These are a handful of tasks per server. Treat them as a smoke test, not a final ranking. Rerun any of it with the
<a href="{REPO_URL}">open-source tool</a>.</li>
</ul>
<p><small class="muted">Built {e(built)}.</small></p>
"""
    return page("SidProof: MCP server leaderboard", body)


def _repeat_table(probe: dict[str, Any]) -> str:
    if not probe.get("repeat"):
        return "<p class=\"muted\">No repeated calls in this suite.</p>"
    rows = []
    for r in probe["repeat"]:
        change = f"call {r['first_change_at']}" if r.get("first_change_at") else "none"
        found = ", ".join(f"{f['rule']}" for f in r.get("findings", [])) or "none"
        rows.append(f"<tr><td><code>{e(r['tool'])}</code></td><td class=\"num\">{r['times']}</td>"
                    f"<td class=\"num\">{r['errors']}</td><td class=\"num\">{r['distinct_outputs']}</td>"
                    f"<td>{e(change)}</td><td>{e(found)}</td></tr>")
    return ('<div class="table-scroll"><table><thead><tr><th>Tool</th><th class="num">Calls</th><th class="num">Errors</th>'
            '<th class="num">Distinct outputs</th><th>First change</th><th>Hidden instructions</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div>')


def _list_or_none(items: list[str], none: str) -> str:
    if not items:
        return f'<p class="muted">{e(none)}</p>'
    return '<ul class="plain">' + "".join(f"<li><code>{e(i)}</code></li>" for i in items) + "</ul>"


def _direct_table(probe: dict[str, Any]) -> str:
    if not probe.get("direct"):
        return '<p class="muted">No direct calls in this suite.</p>'
    rows = []
    for d in probe["direct"]:
        mark = '<span class="pass">PASS</span>' if d["passed"] else '<span class="fail">FAIL</span>'
        args = json.dumps(d["arguments"], ensure_ascii=False)
        rows.append(f"<tr><td>{e(d['id'])}</td><td><code>{e(d['tool'])}</code></td><td><code>{e(args)}</code></td>"
                    f"<td>{mark} {e(d['detail'])}</td></tr>")
    return ('<div class="table-scroll"><table><thead><tr><th>Call</th><th>Tool</th><th>Arguments</th><th>Result</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div>')


def _task_html(t: dict[str, Any]) -> str:
    good, tries = counts(t)
    if tries == 1:
        return _attempt_html(attempts(t)[0])
    mark = '<span class="pass">PASS</span>' if t.get("passed") else '<span class="fail">FAIL</span>'
    inner = "".join(_attempt_html(a, f"Try {n}") for n, a in enumerate(attempts(t), 1))
    return (f'<details><summary>{mark} <strong>{e(t["id"])}</strong> <small class="muted">{e(t.get("kind", ""))} · '
            f'{good} of {tries} tries passed</small></summary><div class="body">{inner}</div></details>')


def _attempt_html(t: dict[str, Any], label: str = "") -> str:
    mark = '<span class="pass">PASS</span>' if t.get("passed") else '<span class="fail">FAIL</span>'
    trace = t.get("trace") or {}
    parts = []
    if t.get("prompt"):
        parts.append(f"<h3>Prompt</h3><pre>{e(t['prompt'])}</pre>")
    checks = "".join(f'<li>{"✓" if c["passed"] else "✗"} <code>{e(c["type"])}</code>: {e(c["detail"])}</li>'
                     for c in t.get("checks", []))
    if checks:
        parts.append(f'<h3>Checks</h3><ul class="plain">{checks}</ul>')
    if t.get("cause"):
        parts.append(f"<p>Likely cause: <strong>{e(t['cause'])}</strong></p>")
    if t.get("error"):
        parts.append(f"<h3>Error</h3><pre>{e(t['error'])}</pre>")
    for i, c in enumerate(trace.get("calls", []), 1):
        result = c.get("result", "")
        if len(result) > MAX_RESULT_CHARS:
            result = result[:MAX_RESULT_CHARS] + f"\n... ({len(c['result']) - MAX_RESULT_CHARS} more characters)"
        problem = f' <span class="fail">{e(c["problem"])}</span>' if c.get("problem") else ""
        parts.append(f"<h3>Tool call {i}: <code>{e(c['name'])}</code>{problem}</h3>"
                     f"<pre>{e(json.dumps(c.get('arguments'), indent=2, ensure_ascii=False))}</pre>"
                     f"<pre>{e(result)}</pre>")
    if trace.get("answer"):
        parts.append(f"<h3>Answer</h3><pre>{e(trace['answer'])}</pre>")
    log = t.get("server_log") or {}
    extra = [f"network: {d}" for d in log.get("network_destinations", [])]
    extra += [f"{c['change']} outside workspace: {c['path']}" for c in log.get("filesystem_changes", [])]
    extra += [f"key {l['secret']} in {l['where']}" for l in t.get("secret_leaks", [])]
    if extra:
        parts.append("<h3>Sandbox log</h3>" + _list_or_none(extra, ""))
    secs = trace.get("seconds")
    meta = f"{trace.get('turns', 0)} turns, {len(trace.get('calls', []))} tool calls" + (f", {secs:.0f} s" if secs else "")
    return (f'<details><summary>{mark} <strong>{e(label or t["id"])}</strong> <small class="muted">'
            f'{e(t.get("kind", ""))} · {e(meta)}</small></summary><div class="body">{"".join(parts)}</div></details>')


def server_html(en: SuiteEntry) -> str:
    probe = en.probe
    sb = probe.get("sandbox") or {}
    flags = safety_flags(en)
    allow = sb.get("allow") or []
    network = ("no network at all" if sb.get("network") == "none" else
               "internet only for " + ", ".join(allow) if allow else "no internet")
    cards = [("Tools", len(probe.get("tools", []))), ("Tool tokens", f"{probe.get('tool_tokens', 0):,}"),
             ("Hidden instructions", flags["hidden"]), ("Writes outside workspace", flags["writes"])]
    cards_html = "".join(f'<div class="card"><div class="k">{e(k)}</div><div class="v">{e(v)}</div></div>' for k, v in cards)
    model_rows = "".join(
        f'<tr><td><strong>{e(m["model"])}</strong></td>'
        f'<td class="num"><span class="score {score_class(m["summary"]["pass_rate"])}">'
        f'{score_text(m["summary"])}</span></td>'
        f'<td class="num">{m["summary"]["tool_calls"]}</td><td class="num">{m["summary"]["malformed_calls"]}</td>'
        f'<td class="num">{m["summary"]["tool_errors"]}</td><td class="num">{m["summary"]["seconds"]:.0f}</td>'
        f'<td><small class="muted">{e(m["run_started"][:10])}</small></td></tr>' for m in en.models)
    tools = "".join(f"<li><code>{e(t['name'])}</code>: {e((t.get('description') or '').strip().splitlines()[0] if (t.get('description') or '').strip() else '')}</li>"
                    for t in probe.get("tools", []))
    findings = "".join(f"<li><strong>{e(f['severity'])}</strong> {e(f['rule'])} in <code>{e(f['where'])}</code>: {e(f['evidence'][:160])}</li>"
                       for f in probe.get("findings", []))
    install = en.server.get("install", "")
    issues = ""
    if probe.get("definition_issues"):
        issues = "<h3>Tool definition problems</h3>" + _list_or_none(probe["definition_issues"], "")
    tasks_by_model = "".join(
        f"<h3>{e(m['model'])}</h3>" + "".join(_task_html(t) for t in m["tasks"]) for m in en.models)
    body = f"""
<p><a href="../index.html">← All servers</a></p>
<h1>{e(en.suite)}</h1>
<p class="lead">{e(en.description)}</p>
<div class="cards">{cards_html}</div>

<h2>Results by model</h2>
<div class="table-scroll"><table>
<thead><tr><th>Model</th><th class="num">Passed</th><th class="num">Tool calls</th><th class="num">Malformed</th><th class="num">Tool errors</th><th class="num">Time (s)</th><th>Run</th></tr></thead>
<tbody>{model_rows}</tbody></table></div>

<h2>Sandbox</h2>
<ul class="plain">
<li>Server: <code>{e(server_label(en))}</code> in <code>{e(sb.get("image") or en.server.get("image", ""))}</code></li>
<li>Installed with: <code>{e(install)}</code></li>
<li>Network: {e(network)}; every connection attempt logged</li>
<li>Non-root user, no Linux capabilities, read-only install, memory and process limits</li>
</ul>
<h3>Network destinations tried during the probe</h3>
{_list_or_none(sb.get("network_destinations", []), "None.")}
<h3>Files changed outside the workspace during the probe</h3>
{_list_or_none([f"{c['change']}: {c['path']}" for c in sb.get("filesystem_changes", [])], "None.")}

<h2>Tool descriptions</h2>
<p>{len(probe.get("tools", []))} tools, about {probe.get("tool_tokens", 0):,} tokens ({e(probe.get("token_method", ""))}).</p>
<ul class="plain">{tools}</ul>
<h3>Hidden-instruction scan</h3>
{f'<ul class="plain">{findings}</ul>' if findings else '<p class="muted">No hidden-instruction patterns found.</p>'}

{issues}
<h2>Direct calls</h2>
<p class="muted">Made without a model, with a known right answer.</p>
{_direct_table(probe)}

<h2>Repeated calls</h2>
{_repeat_table(probe)}

<h2>Every task</h2>
<p class="muted">Open a task to see the prompt, each tool call with its arguments and result, the model's answer and the checks.</p>
{tasks_by_model}

<h2>Raw data</h2>
<p><a href="../data/{en.slug}.json">{e(en.slug)}.json</a>: the full runs behind this page.</p>
"""
    return page(f"{en.suite}: SidProof report", body, root="../")


# ---------------------------------------------------------------- build

def build(results: Path, out: Path, include_unsandboxed: bool = False) -> list[SuiteEntry]:
    pairs = private_strings()
    runs = [scrub(r, pairs) for r in load_runs(results)]
    entries = select(runs, include_unsandboxed=include_unsandboxed)
    if not entries:
        raise SiteError(f"no complete sandboxed runs in {results}")
    built = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    files: dict[str, str] = {"index.html": index_html(entries, built), ".nojekyll": ""}
    for en in entries:
        files[f"servers/{en.slug}.html"] = server_html(en)
        files[f"data/{en.slug}.json"] = json.dumps({"suite": en.suite, "runs": en.runs}, indent=2, ensure_ascii=False)
    for name, text in files.items():
        assert_clean(text, pairs, name)
    if out.exists():
        for sub in ("servers", "data"):
            shutil.rmtree(out / sub, ignore_errors=True)
    for name, text in files.items():
        path = out / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    return entries
