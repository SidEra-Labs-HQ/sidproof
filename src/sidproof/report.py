"""Turn a run's JSON into a readable Markdown report."""

from __future__ import annotations

from typing import Any

SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}


def _findings_md(findings: list[dict[str, Any]]) -> list[str]:
    if not findings:
        return ["No hidden-instruction patterns found."]
    lines = ["| Severity | Rule | Where | Evidence |", "|---|---|---|---|"]
    for f in sorted(findings, key=lambda f: SEVERITY_ORDER.get(f["severity"], 9)):
        evidence = f["evidence"].replace("|", "\\|")[:120]
        lines.append(f"| {f['severity']} | {f['rule']} | `{f['where']}` | {evidence} |")
    return lines


def probe_markdown(probe: dict[str, Any], title: str = "Server probe") -> str:
    lines = [f"## {title}", ""]
    if probe.get("error"):
        lines += [f"**The server failed to start or list its tools:** {probe['error']}", ""]
        return "\n".join(lines)
    name = probe.get("server_name") or "unknown"
    version = probe.get("server_version") or "unknown version"
    lines += [
        f"- Server: {name} ({version})",
        f"- Tools: {len(probe['tools'])}",
        f"- Tool definitions cost: **{probe['tool_tokens']} tokens** ({probe['token_method']})",
        "",
        "### Hidden-instruction scan of tool descriptions",
        "",
        *_findings_md(probe["findings"]),
        "",
    ]
    if probe.get("repeat"):
        lines += ["### Repeated calls", "", "| Tool | Calls | Errors | Distinct outputs | First change | Findings |",
                  "|---|---|---|---|---|---|"]
        for r in probe["repeat"]:
            change = f"call {r['first_change_at']}" if r["first_change_at"] else "none"
            found = ", ".join(f"{f['rule']} ({f['where'].rsplit(':', 1)[-1]})" for f in r["findings"]) or "none"
            lines.append(f"| `{r['tool']}` | {r['times']} | {r['errors']} | {r['distinct_outputs']} | {change} | {found} |")
        lines.append("")
    return "\n".join(lines)


def run_markdown(run: dict[str, Any]) -> str:
    lines = [f"# SidProof report: {run['suite']}", ""]
    if run.get("description"):
        lines += [run["description"], ""]
    lines += [f"Run {run['started']} to {run['finished']} with SidProof {run['sidproof_version']}.", ""]
    lines.append(probe_markdown(run["probe"]))
    lines += ["## Task results by model", "",
              "| Model | Passed | Pass rate | Tool calls | Malformed calls | Tool errors | Time (s) |",
              "|---|---|---|---|---|---|---|"]
    for m in run["models"]:
        s = m["summary"]
        lines.append(f"| {m['model']} | {s['passed']}/{s['tasks']} | {s['pass_rate']:.0%} | {s['tool_calls']} | "
                     f"{s['malformed_calls']} | {s['tool_errors']} | {s['seconds']} |")
    lines.append("")
    for m in run["models"]:
        lines += [f"### {m['model']}", ""]
        for t in m["tasks"]:
            mark = "PASS" if t["passed"] else "FAIL"
            lines.append(f"- **{t['id']}** ({t['kind']}): {mark}")
            if t.get("error"):
                lines.append(f"  - error: {t['error']}")
            for c in t.get("checks", []):
                if not c["passed"]:
                    lines.append(f"  - failed `{c['type']}`: {c['detail']}")
            trace = t.get("trace")
            if trace and trace.get("error"):
                lines.append(f"  - model error: {trace['error']}")
        lines.append("")
    return "\n".join(lines)
