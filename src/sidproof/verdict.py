"""Whose fault was a failed task? And: is this run worse than a saved one?"""

from __future__ import annotations

from typing import Any

# A failed attempt gets one of these. "unclear" means the evidence doesn't settle it.
CAUSES = ("server", "model", "endpoint", "unclear")


def attempts(task: dict[str, Any]) -> list[dict[str, Any]]:
    """Every attempt at a task. Files from before repeated runs hold a single attempt."""
    return task.get("attempts") or [task]


def counts(task: dict[str, Any]) -> tuple[int, int]:
    """(attempts passed, attempts made)"""
    tries = attempts(task)
    return sum(1 for a in tries if a.get("passed")), len(tries)


def direct_status(probe: dict[str, Any]) -> dict[str, bool]:
    """tool name -> did all of its direct calls give the expected result?"""
    status: dict[str, bool] = {}
    for d in probe.get("direct") or []:
        status[d["tool"]] = status.get(d["tool"], True) and d["passed"]
    return status


def failure_cause(attempt: dict[str, Any], kind: str, direct: dict[str, bool]) -> str:
    """Judge one failed attempt. `direct` comes from calls made without any model."""
    trace = attempt.get("trace")
    if not trace:
        return "server"  # it never started, or went away before the model could finish
    if trace.get("error"):
        return "endpoint"
    calls = trace.get("calls", [])
    if any(c.get("problem") in ("exception", "timeout") for c in calls):
        return "server"
    used = {c["name"] for c in calls if c.get("problem") not in ("bad-json", "unknown-tool")}
    if any(direct.get(name) is False for name in used):
        return "server"
    if trace.get("malformed") or trace.get("hit_turn_limit") or not used:
        return "model"
    if all(direct.get(name) for name in used):
        return "model"  # every tool it used gives right results when called directly
    return "unclear"


# ---------------------------------------------------------------- comparing two runs

class CompareError(ValueError):
    pass


def _findings(probe: dict[str, Any]) -> set[str]:
    out = {f"{f['rule']} in {f['where']}" for f in probe.get("findings", []) if f.get("severity") in ("high", "medium")}
    for r in probe.get("repeat", []):
        out |= {f"{f['rule']} in results of {r['tool']}" for f in r.get("findings", [])}
    return out


def _safety(run: dict[str, Any]) -> set[str]:
    """Safety problems in a run, worded so the same problem reads the same in two runs."""
    probe = run["probe"]
    out = {f"hidden instructions: {f}" for f in _findings(probe)}
    logs = [probe.get("sandbox") or {}]
    leaks = list(probe.get("secret_leaks", []))
    for m in run["models"]:
        for t in m["tasks"]:
            for a in attempts(t):
                logs.append(a.get("server_log") or {})
                leaks += a.get("secret_leaks", [])
    out |= {f"wrote outside its workspace: {c['path']}" for log in logs for c in log.get("filesystem_changes", [])}
    # Tasks may ask for blocked hosts on purpose, so only the probe's refusals count.
    out |= {f"tried to reach {d}" for d in logs[0].get("network_destinations", []) if "(refused)" in d}
    out |= {f"exposed the key {leak['secret']}" for leak in leaks}
    return out


def _tools(run: dict[str, Any]) -> dict[str, Any]:
    return {t["name"]: (t.get("description"), t.get("input_schema")) for t in run["probe"].get("tools", [])}


def compare_runs(base: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """Compare a run with a saved baseline.

    A task regresses when every baseline attempt passed and fewer than half of the new ones do, so one
    unlucky attempt out of several doesn't fail a build.
    """
    for name, run in (("baseline", base), ("new run", new)):
        if not isinstance(run, dict) or not all(k in run for k in ("suite", "probe", "models")):
            raise CompareError(f"the {name} is not a SidProof run file")
    if base["suite"] != new["suite"]:
        raise CompareError(f"these are different suites: {base['suite']!r} and {new['suite']!r}")
    if base["probe"].get("error"):
        raise CompareError("the server failed to start in the baseline, so there is nothing to compare with")
    regressions: list[str] = []
    notes: list[str] = []
    rows: list[dict[str, Any]] = []
    if new["probe"].get("error"):
        regressions.append(f"the server no longer starts: {new['probe']['error']}")

    old_direct = {d["id"]: d["passed"] for d in base["probe"].get("direct") or []}
    for d in new["probe"].get("direct") or []:
        if not d["passed"] and old_direct.get(d["id"]):
            regressions.append(f"direct call {d['id']} used to pass: {d['detail']}")

    old_models = {m["model"]: m for m in base["models"]}
    new_models = {m["model"]: m for m in new["models"]}
    shared = [m for m in new_models if m in old_models]
    if (old_models or new_models) and not shared:
        raise CompareError("the two runs have no model in common: "
                           f"{', '.join(old_models) or 'none'} and {', '.join(new_models) or 'none'}")
    for model in shared:
        old_tasks = {t["id"]: t for t in old_models[model]["tasks"]}
        new_tasks = {t["id"]: t for t in new_models[model]["tasks"]}
        if old_tasks and not old_tasks.keys() & new_tasks.keys():
            raise CompareError(f"the two runs have no {model} task in common")
        for tid, t in new_tasks.items():
            if any((a.get("trace") or {}).get("error") for a in attempts(t)):
                raise CompareError(f"{model} gave no answer for {tid}; check the model server")
            p, n = counts(t)
            if tid not in old_tasks:
                rows.append({"model": model, "task": tid, "base": "new", "new": f"{p}/{n}", "change": "new task"})
                continue
            bp, bn = counts(old_tasks[tid])
            change = ""
            if bp == bn and p * 2 < n:
                change = "regressed"
                regressions.append(f"{model}: {tid} passed {bp}/{bn} before, {p}/{n} now")
            elif p * bn < bp * n:
                change = "less reliable"
            elif p * bn > bp * n:
                change = "better"
            rows.append({"model": model, "task": tid, "base": f"{bp}/{bn}", "new": f"{p}/{n}", "change": change})
        gone = [tid for tid in old_tasks if tid not in new_tasks]
        if gone:
            notes.append(f"{model}: not run this time: {', '.join(gone)}")

    regressions += [f"new safety finding: {s}" for s in sorted(_safety(new) - _safety(base))]
    if not new["probe"].get("error"):
        was, now = _tools(base), _tools(new)
        for label, names in (("added", now.keys() - was.keys()), ("removed", was.keys() - now.keys()),
                             ("with a changed definition", {n for n in now.keys() & was.keys() if now[n] != was[n]})):
            if names:
                notes.append(f"tools {label}: {', '.join(sorted(names))}")
        before, after = base["probe"].get("tool_tokens", 0), new["probe"].get("tool_tokens", 0)
        if before != after and base["probe"].get("token_method") == new["probe"].get("token_method"):
            notes.append(f"tool definitions went from {before} to {after} tokens")
    return {"suite": new["suite"], "ok": not regressions, "regressions": regressions, "notes": notes, "tasks": rows}


def compare_markdown(result: dict[str, Any]) -> str:
    lines = [f"# SidProof comparison: {result['suite']}", "",
             "**No regressions.**" if result["ok"] else f"**Regressions: {len(result['regressions'])}**", ""]
    lines += [f"- {r}" for r in result["regressions"]]
    if result["regressions"]:
        lines.append("")
    if result["tasks"]:
        lines += ["| Model | Task | Baseline | Now | Change |", "|---|---|---|---|---|"]
        lines += [f"| {r['model']} | {r['task']} | {r['base']} | {r['new']} | {r['change'] or 'same'} |"
                  for r in result["tasks"]]
        lines.append("")
    if result["notes"]:
        lines += ["Also changed:", "", *[f"- {n}" for n in result["notes"]], ""]
    return "\n".join(lines)
