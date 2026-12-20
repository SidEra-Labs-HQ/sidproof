"""Run a suite's tasks against one or more models, each task on a fresh server and workspace."""

from __future__ import annotations

import datetime as dt
import hashlib
import shutil
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from . import __version__
from .agent import run_agent
from .checks import evaluate
from .keys import dedupe, find_leaks, leaks_in_files, redact
from .llm import ChatClient, ModelSpec
from .mcpclient import open_server, tool_to_openai
from .probe import DirectResult, ProbeResult, RepeatResult, probe_session
from .sandbox import open_sandboxed
from .suite import Suite, Task, filled_direct, filled_repeat, make_workspace
from .verdict import CAUSES, attempts, counts, direct_status, failure_cause

Progress = Callable[[str], None]


@asynccontextmanager
async def connect(suite: Suite, workspace: Path, sandboxed: bool,
                  secrets: dict[str, str] | None = None) -> AsyncIterator[tuple[Any, dict[str, Any], str]]:
    """Start the suite's server. Yields (session, log, workspace path as the server sees it).

    Without the sandbox the server inherits this computer's environment, keys included.
    """
    if sandboxed:
        if suite.sandbox is None:
            raise ValueError(f"suite {suite.name!r} has no [sandbox] section")
        async with open_sandboxed(suite.sandbox, workspace=workspace, base_dir=suite.base_dir,
                                  secrets=secrets) as (session, log):
            yield session, log, "/workspace"
    else:
        log: dict[str, Any] = {"sandboxed": False}
        async with open_server(suite.server.fill(workspace=str(workspace))) as session:
            yield session, log, str(workspace)


def snapshot(root: Path) -> dict[str, str]:
    files = {}
    for path in root.rglob("*"):
        if path.is_file():
            files[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


def workspace_changes(before: dict[str, str], after: dict[str, str]) -> list[dict[str, str]]:
    changes = [{"change": "added", "path": p} for p in sorted(after.keys() - before.keys())]
    changes += [{"change": "deleted", "path": p} for p in sorted(before.keys() - after.keys())]
    changes += [{"change": "changed", "path": p} for p in sorted(before.keys() & after.keys()) if before[p] != after[p]]
    return changes


async def run_task(suite: Suite, task: Task, chat: Any, *, sandboxed: bool = False,
                   keep: bool = False, secrets: dict[str, str] | None = None) -> dict[str, Any]:
    """Run one task. Any key value in the result is reported in secret_leaks, then redacted."""
    secrets = secrets or {}
    root = Path(tempfile.mkdtemp(prefix="sidproof-"))
    workspace = make_workspace(suite.files, root / "workspace")
    before = snapshot(workspace)
    out: dict[str, Any] = {"id": task.id, "kind": task.kind}
    try:
        async with connect(suite, workspace, sandboxed, secrets) as (session, log, server_ws):
            prompt = task.prompt.replace("{workspace}", server_ws)
            out["prompt"] = prompt
            listed = await session.list_tools()
            tools = [tool_to_openai(t) for t in listed.tools]
            trace = await run_agent(chat, session, tools, prompt, max_turns=task.max_turns)
        results = [evaluate(c, answer=trace.answer, tools_called=trace.tools_called, workspace=workspace)
                   for c in task.checks]
        out.update(
            passed=not trace.error and all(r.passed for r in results),
            checks=[r.__dict__ for r in results],
            trace=trace.to_dict(),
            server_log=log,
        )
    except Exception as exc:
        out.update(passed=False, checks=[], trace=None, error=f"{type(exc).__name__}: {exc}")
    finally:
        out["workspace_changes"] = workspace_changes(before, snapshot(workspace)) if workspace.exists() else []
        leaks = find_leaks(out, secrets) + leaks_in_files(workspace, secrets)
        if not keep:
            shutil.rmtree(root, ignore_errors=True)
        else:
            out["workspace"] = str(workspace)
    out["secret_leaks"] = dedupe(leaks)
    return redact(out, secrets)


async def probe_suite(suite: Suite, *, sandboxed: bool, tokenizer_url: str | None = None,
                      secrets: dict[str, str] | None = None) -> ProbeResult:
    secrets = secrets or {}
    result = ProbeResult()
    root = Path(tempfile.mkdtemp(prefix="sidproof-probe-"))
    try:
        ws = make_workspace(suite.files, root / "workspace")
        async with connect(suite, ws, sandboxed, secrets) as (session, log, server_ws):
            await probe_session(session, result, filled_repeat(suite.repeat, server_ws),
                                tokenizer_url=tokenizer_url, secrets=secrets,
                                direct=filled_direct(suite.direct, server_ws))
        result.sandbox = log
    except Exception as exc:
        result.error = f"{type(exc).__name__}: {exc}"
    finally:
        shutil.rmtree(root, ignore_errors=True)
    if not secrets:
        return result
    data = result.to_dict()
    data["secret_leaks"] = dedupe(data["secret_leaks"] + find_leaks(
        {k: v for k, v in data.items() if k != "secret_leaks"}, secrets))
    data = redact(data, secrets)
    data["repeat"] = [RepeatResult(**r) for r in data["repeat"]]
    data["direct"] = [DirectResult(**d) for d in data["direct"]]
    return ProbeResult(**data)


def summarize(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Totals for one model. A task counts as passed when more than half of its attempts passed."""
    total = len(tasks)
    passed = sum(1 for t in tasks if t.get("passed"))
    flaky = [t["id"] for t in tasks if 0 < counts(t)[0] < counts(t)[1]]
    tries = [a for t in tasks for a in attempts(t)]
    good = sum(1 for a in tries if a.get("passed"))
    causes = {c: sum(1 for a in tries if not a.get("passed") and a.get("cause") == c) for c in CAUSES}
    traces = [a["trace"] for a in tries if a.get("trace")]
    return {
        "tasks": total,
        "passed": passed,
        "attempts": len(tries),
        "attempts_passed": good,
        "pass_rate": round(good / len(tries), 3) if tries else 0.0,
        "flaky": flaky,
        "failure_causes": causes,
        "tool_calls": sum(len(t["calls"]) for t in traces),
        "malformed_calls": sum(t["malformed"] for t in traces),
        "tool_errors": sum(1 for t in traces for c in t["calls"] if c["problem"] in ("tool-error", "exception", "timeout")),
        "turn_limit_hits": sum(1 for t in traces if t["hit_turn_limit"]),
        "outside_writes": sum(len((t.get("server_log") or {}).get("filesystem_changes", [])) for t in tries),
        "network_destinations": sorted({d for t in tries for d in (t.get("server_log") or {}).get("network_destinations", [])}),
        "secret_leaks": sum(len(t.get("secret_leaks", [])) for t in tries),
        "seconds": round(sum(t["seconds"] for t in traces), 1),
    }


def combine(tries: list[dict[str, Any]]) -> dict[str, Any]:
    """One task entry from its attempts. A single attempt keeps the plain, flat shape."""
    if len(tries) == 1:
        return tries[0]
    good = sum(1 for a in tries if a["passed"])
    return {"id": tries[0]["id"], "kind": tries[0]["kind"], "passed": good * 2 > len(tries),
            "runs": len(tries), "runs_passed": good, "attempts": tries}


async def run_suite(
    suite: Suite,
    models: list[ModelSpec],
    *,
    sandboxed: bool = False,
    tokenizer_url: str | None = None,
    only: list[str] | None = None,
    keep: bool = False,
    progress: Progress = lambda _msg: None,
    secrets: dict[str, str] | None = None,
    runs: int = 1,
    temperature: float | None = None,
) -> dict[str, Any]:
    """Run each task `runs` times.

    Repeats need some randomness to say anything, so they use temperature 0.4 and a different fixed
    seed per attempt unless told otherwise.
    """
    if runs < 1:
        raise ValueError("runs must be at least 1")
    if temperature is None:
        temperature = 0.4 if runs > 1 else 0.0
    started = dt.datetime.now(dt.timezone.utc)
    progress(f"probing server for {suite.name} ({'sandboxed' if sandboxed else 'on this computer'})")
    probe = await probe_suite(suite, sandboxed=sandboxed, tokenizer_url=tokenizer_url, secrets=secrets)
    tasks = [t for t in suite.tasks if not only or t.id in only]
    model_results = []
    direct = direct_status(probe.to_dict())
    for model in models:
        chat = ChatClient(model, temperature=temperature)
        results = []
        try:
            for task in tasks:
                tries = []
                for n in range(1, runs + 1):
                    label = f"[{model.name}] {task.id}" + (f" ({n}/{runs})" if runs > 1 else "")
                    progress(label)
                    chat.seed = n if runs > 1 else None
                    r = await run_task(suite, task, chat, sandboxed=sandboxed, keep=keep, secrets=secrets)
                    if not r["passed"]:
                        r["cause"] = failure_cause(r, task.kind, direct)
                    progress(f"{label}: " + ("PASS" if r["passed"] else f"FAIL ({r['cause']})"))
                    tries.append(r)
                results.append(combine(tries))
        finally:
            await chat.aclose()
        model_results.append({"model": model.name, "summary": summarize(results), "tasks": results})
    return redact({
        "sidproof_version": __version__,
        "suite": suite.name,
        "description": suite.description,
        "sandboxed": sandboxed,
        "secrets": sorted(secrets or {}),
        "runs": runs,
        "temperature": temperature,
        "server": ({"image": suite.sandbox.image, "command": suite.sandbox.command, "args": suite.sandbox.args,
                    "install": suite.sandbox.install} if sandboxed and suite.sandbox else
                   {"command": suite.server.command, "args": suite.server.args}),
        "started": started.isoformat(timespec="seconds"),
        "finished": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "probe": probe.to_dict(),
        "models": model_results,
    }, secrets or {})
