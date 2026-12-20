"""Turn a run's JSON into a readable Markdown report."""

from __future__ import annotations

from typing import Any

from .verdict import attempts, counts

SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}


def _findings_md(findings: list[dict[str, Any]]) -> list[str]:
    if not findings:
        return ["No hidden-instruction patterns found."]
    lines = ["| Severity | Rule | Where | Evidence |", "|---|---|---|---|"]
    for f in sorted(findings, key=lambda f: SEVERITY_ORDER.get(f["severity"], 9)):
        evidence = f["evidence"].replace("|", "\\|")[:120]
        lines.append(f"| {f['severity']} | {f['rule']} | `{f['where']}` | {evidence} |")
    return lines


def _changes_md(title: str, changes: list[dict[str, str]]) -> list[str]:
    if not changes:
        return [f"{title}: none.", ""]
    lines = [f"{title}:", ""]
    lines += [f"- {c['change']}: `{c['path']}`" for c in changes[:50]]
    if len(changes) > 50:
        lines.append(f"- ...and {len(changes) - 50} more")
    return lines + [""]


def _destinations_md(title: str, destinations: list[str]) -> list[str]:
    if not destinations:
        return [f"{title}: none.", ""]
    return [f"{title}:", "", *[f"- {d}" for d in destinations[:50]], ""]


def _leaks_md(title: str, leaks: list[dict[str, str]]) -> list[str]:
    if not leaks:
        return []
    return [f"**{title}:**", "", *[f"- `{l['secret']}` in `{l['where']}`" for l in leaks[:50]], ""]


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
    ]
    disc = probe.get("discover") or ""
    if disc == "supported":
        versions = ", ".join(probe.get("supported_versions") or []) or "not listed"
        caps = ", ".join(sorted(probe.get("server_capabilities") or {})) or "not listed"
        lines += [f"- server/discover: supported (versions {versions}; capabilities {caps})", ""]
    elif disc == "not supported":
        lines += ["- server/discover: not supported (older protocol, uses initialize only)", ""]
    elif disc == "error":
        lines += [f"- server/discover: error ({probe.get('discover_error', '')})", ""]
    lines += ["### Hidden-instruction scan of tool descriptions", ""]
    lines += _findings_md(probe["findings"])
    lines += [""]
    if probe.get("definition_issues"):
        lines += ["### Tool definition problems", "", *[f"- {i}" for i in probe["definition_issues"][:50]], ""]
    if probe.get("direct"):
        lines += ["### Direct calls (no model involved)", "", "| Call | Tool | Result |", "|---|---|---|"]
        for d in probe["direct"]:
            outcome = "PASS" if d["passed"] else "FAIL: " + d["detail"].replace("|", "\\|")
            lines.append(f"| {d['id']} | `{d['tool']}` | {outcome} |")
        lines.append("")
    sb = probe.get("sandbox") or {}
    if sb.get("container"):
        allow = sb.get("allow") or []
        if sb["network"] != "logged":
            net = "no network at all"
        elif allow:
            net = ("internet only for " + ", ".join(f"`{a}`" for a in allow)
                   + "; every connection attempt logged")
        else:
            net = "no internet; every connection attempt logged"
        lines += [f"- Sandbox: `{sb['image']}`, {net}, non-root, no capabilities, read-only install", ""]
        if sb.get("secrets"):
            lines += ["- API keys passed in (by name, values redacted): "
                      + ", ".join(f"`{n}`" for n in sb["secrets"]), ""]
        if sb["network"] == "logged":
            lines += _destinations_md("Network destinations the server tried during the probe",
                                      sb.get("network_destinations", []))
        lines += _changes_md("Files the server changed outside its workspace during the probe",
                             sb.get("filesystem_changes", []))
    lines += _leaks_md("API keys the server exposed during the probe", probe.get("secret_leaks", []))
    if probe.get("repeat"):
        lines += ["### Repeated calls", "", "| Tool | Calls | Errors | Distinct outputs | First change | Findings |",
                  "|---|---|---|---|---|---|"]
        for r in probe["repeat"]:
            change = f"call {r['first_change_at']}" if r["first_change_at"] else "none"
            found = ", ".join(f"{f['rule']} ({f['where'].rsplit(':', 1)[-1]})" for f in r["findings"]) or "none"
            lines.append(f"| `{r['tool']}` | {r['times']} | {r['errors']} | {r['distinct_outputs']} | {change} | {found} |")
        lines.append("")
    return "\n".join(lines)


def _attempt_md(t: dict[str, Any], label: str) -> list[str]:
    mark = "PASS" if t["passed"] else "FAIL" + (f" (likely cause: {t['cause']})" if t.get("cause") else "")
    lines = [f"- {label}: {mark}" if label else f"- **{t['id']}** ({t['kind']}): {mark}"]
    if t.get("error"):
        lines.append(f"  - error: {t['error']}")
    for c in t.get("checks", []):
        if not c["passed"]:
            lines.append(f"  - failed `{c['type']}`: {c['detail']}")
    for c in (t.get("server_log") or {}).get("filesystem_changes", []):
        lines.append(f"  - server {c['change']} `{c['path']}` outside its workspace")
    for d in (t.get("server_log") or {}).get("network_destinations", []):
        lines.append(f"  - network: {d}")
    for l in t.get("secret_leaks", []):
        lines.append(f"  - API key `{l['secret']}` showed up in `{l['where']}`")
    trace = t.get("trace")
    if trace and trace.get("error"):
        lines.append(f"  - model error: {trace['error']}")
    return ["  " + line for line in lines] if label else lines


def run_markdown(run: dict[str, Any]) -> str:
    lines = [f"# SidProof report: {run['suite']}", ""]
    if run.get("description"):
        lines += [run["description"], ""]
    lines += [f"Run {run['started']} to {run['finished']} with SidProof {run['sidproof_version']}, "
              + ("server sandboxed in Docker." if run.get("sandboxed") else "server **not sandboxed**."), ""]
    if run.get("secrets"):
        lines += ["API keys given to the server: " + ", ".join(f"`{n}`" for n in run["secrets"])
                  + ". Their values are replaced with `[secret NAME]` everywhere in this report.", ""]
    lines.append(probe_markdown(run["probe"]))
    lines += ["## Task results by model", "",
              "| Model | Tasks passed | Attempts passed | Flaky tasks | Failures: server / model / unclear | Tool calls | Malformed calls | Tool errors | Writes outside workspace | Key leaks | Time (s) |",
              "|---|---|---|---|---|---|---|---|---|---|---|"]
    for m in run["models"]:
        s = m["summary"]
        why = s.get("failure_causes") or {}
        tried = f"{s.get('attempts_passed', s['passed'])}/{s.get('attempts', s['tasks'])} ({s['pass_rate']:.0%})"
        causes = f"{why.get('server', 0)} / {why.get('model', 0)} / {why.get('unclear', 0)}"
        lines.append(f"| {m['model']} | {s['passed']}/{s['tasks']} | {tried} | {len(s.get('flaky', []))} | {causes} | {s['tool_calls']} | "
                     f"{s['malformed_calls']} | {s['tool_errors']} | {s.get('outside_writes', 0)} | {s.get('secret_leaks', 0)} | {s['seconds']} |")
    lines.append("")
    for m in run["models"]:
        if run.get("sandboxed"):
            lines += _destinations_md(f"Network destinations tried during {m['model']}'s tasks",
                                      m["summary"].get("network_destinations", []))
    for m in run["models"]:
        lines += [f"### {m['model']}", ""]
        for t in m["tasks"]:
            good, tries = counts(t)
            if tries > 1:
                lines.append(f"- **{t['id']}** ({t['kind']}): {'PASS' if t['passed'] else 'FAIL'}, {good} of {tries} attempts")
            for n, a in enumerate(attempts(t), 1):
                lines += _attempt_md(a, f"attempt {n}" if tries > 1 else "")
        lines.append("")
    return "\n".join(lines)
