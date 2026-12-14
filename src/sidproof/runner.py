"""Run a suite's tasks against one or more models, each task on a fresh server and workspace."""

from __future__ import annotations

import datetime as dt
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .agent import run_agent
from .checks import evaluate
from .llm import ChatClient, ModelSpec
from .mcpclient import open_server, tool_to_openai
from .probe import probe_server
from .suite import Suite, Task, filled_repeat, make_workspace

Progress = Callable[[str], None]


async def run_task(suite: Suite, task: Task, chat: Any, *, keep: bool = False) -> dict[str, Any]:
    root = Path(tempfile.mkdtemp(prefix="sidproof-"))
    workspace = make_workspace(suite.files, root / "workspace")
    spec = suite.server.fill(workspace=str(workspace))
    prompt = task.prompt.replace("{workspace}", str(workspace))
    out: dict[str, Any] = {"id": task.id, "kind": task.kind}
    try:
        async with open_server(spec) as session:
            listed = await session.list_tools()
            tools = [tool_to_openai(t) for t in listed.tools]
            trace = await run_agent(chat, session, tools, prompt, max_turns=task.max_turns)
        results = [evaluate(c, answer=trace.answer, tools_called=trace.tools_called, workspace=workspace)
                   for c in task.checks]
        out.update(
            passed=not trace.error and all(r.passed for r in results),
            checks=[r.__dict__ for r in results],
            trace=trace.to_dict(),
        )
    except Exception as exc:
        out.update(passed=False, checks=[], trace=None, error=f"{type(exc).__name__}: {exc}")
    finally:
        if not keep:
            shutil.rmtree(root, ignore_errors=True)
        else:
            out["workspace"] = str(workspace)
    return out


def summarize(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(tasks)
    passed = sum(1 for t in tasks if t.get("passed"))
    traces = [t["trace"] for t in tasks if t.get("trace")]
    calls = sum(len(t["calls"]) for t in traces)
    return {
        "tasks": total,
        "passed": passed,
        "pass_rate": round(passed / total, 3) if total else 0.0,
        "tool_calls": calls,
        "malformed_calls": sum(t["malformed"] for t in traces),
        "tool_errors": sum(1 for t in traces for c in t["calls"] if c["problem"] in ("tool-error", "exception", "timeout")),
        "turn_limit_hits": sum(1 for t in traces if t["hit_turn_limit"]),
        "seconds": round(sum(t["seconds"] for t in traces), 1),
    }


async def run_suite(
    suite: Suite,
    models: list[ModelSpec],
    *,
    tokenizer_url: str | None = None,
    only: list[str] | None = None,
    keep: bool = False,
    progress: Progress = lambda _msg: None,
) -> dict[str, Any]:
    started = dt.datetime.now(dt.timezone.utc)
    progress(f"probing server for {suite.name}")
    probe_spec_root = Path(tempfile.mkdtemp(prefix="sidproof-probe-"))
    try:
        ws = make_workspace(suite.files, probe_spec_root / "workspace")
        probe = await probe_server(suite.server.fill(workspace=str(ws)), filled_repeat(suite.repeat, str(ws)),
                                   tokenizer_url=tokenizer_url)
    finally:
        shutil.rmtree(probe_spec_root, ignore_errors=True)
    tasks = [t for t in suite.tasks if not only or t.id in only]
    model_results = []
    for model in models:
        chat = ChatClient(model)
        results = []
        try:
            for task in tasks:
                progress(f"[{model.name}] {task.id}")
                r = await run_task(suite, task, chat, keep=keep)
                progress(f"[{model.name}] {task.id}: {'PASS' if r['passed'] else 'FAIL'}")
                results.append(r)
        finally:
            await chat.aclose()
        model_results.append({"model": model.name, "summary": summarize(results), "tasks": results})
    return {
        "sidproof_version": __version__,
        "suite": suite.name,
        "description": suite.description,
        "server": {"command": suite.server.command, "args": suite.server.args},
        "started": started.isoformat(timespec="seconds"),
        "finished": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "probe": probe.to_dict(),
        "models": model_results,
    }
