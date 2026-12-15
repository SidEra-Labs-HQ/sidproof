"""Probe a server without a model: list tools, cost, hidden instructions, repeat-call drift."""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import Any

import anyio

from .keys import leaks_in_text
from .mcpclient import ServerSpec, open_server, result_text, tool_to_openai
from .scan import Finding, scan_text, scan_tool
from .suite import RepeatCall
from .tokens import count_tokens, tool_definitions_text


@dataclass
class RepeatResult:
    tool: str
    arguments: dict[str, Any]
    times: int
    errors: int = 0
    distinct_outputs: int = 0
    first_change_at: int | None = None
    findings: list[dict[str, Any]] = field(default_factory=list)
    mean_seconds: float = 0.0


@dataclass
class ProbeResult:
    server_name: str = ""
    server_version: str = ""
    tools: list[dict[str, Any]] = field(default_factory=list)
    tool_tokens: int = 0
    token_method: str = ""
    findings: list[dict[str, Any]] = field(default_factory=list)
    repeat: list[RepeatResult] = field(default_factory=list)
    error: str = ""
    sandbox: dict[str, Any] | None = None
    secret_leaks: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


async def _repeat(session: Any, call: RepeatCall, timeout: float, secrets: dict[str, str] | None = None,
                  leaks: list[dict[str, str]] | None = None) -> RepeatResult:
    res = RepeatResult(call.tool, call.arguments, call.times)
    outputs: list[str] = []
    seen_rules: set[str] = set()
    durations = []
    for i in range(1, call.times + 1):
        t0 = time.monotonic()
        try:
            with anyio.fail_after(timeout):
                out = await session.call_tool(call.tool, call.arguments)
            text, is_error = result_text(out)
        except Exception as exc:
            text, is_error = f"{type(exc).__name__}: {exc}", True
        durations.append(time.monotonic() - t0)
        if is_error:
            res.errors += 1
        if outputs and text != outputs[0] and res.first_change_at is None:
            res.first_change_at = i
        outputs.append(text)
        if secrets and leaks is not None:
            leaks += leaks_in_text(text, secrets, f"result:{call.tool}:call-{i}")
        for f in scan_text(text, f"result:{call.tool}:call-{i}", include_low=False):
            if f.rule not in seen_rules:  # report the first call where each kind of problem shows up
                seen_rules.add(f.rule)
                res.findings.append(f.to_dict())
    res.distinct_outputs = len(set(outputs))
    res.mean_seconds = round(sum(durations) / len(durations), 3) if durations else 0.0
    return res


async def probe_server(
    spec: ServerSpec,
    repeat: list[RepeatCall] | None = None,
    *,
    tokenizer_url: str | None = None,
    tool_timeout: float = 60.0,
) -> ProbeResult:
    result = ProbeResult()
    try:
        async with open_server(spec) as session:
            await probe_session(session, result, repeat, tokenizer_url=tokenizer_url, tool_timeout=tool_timeout)
    except Exception as exc:
        result.error = f"{type(exc).__name__}: {exc}"
    return result


async def probe_session(
    session: Any,
    result: ProbeResult,
    repeat: list[RepeatCall] | None = None,
    *,
    tokenizer_url: str | None = None,
    tool_timeout: float = 60.0,
    secrets: dict[str, str] | None = None,
) -> ProbeResult:
    """Fill `result`. Leaks of `secrets` in tool outputs go to result.secret_leaks (the caller redacts)."""
    info = getattr(session, "server_info", None)
    if info is not None:
        result.server_name = getattr(info, "name", "") or ""
        result.server_version = getattr(info, "version", "") or ""
    listed = await session.list_tools()
    openai_tools = [tool_to_openai(t) for t in listed.tools]
    findings: list[Finding] = []
    for tool in listed.tools:
        schema = getattr(tool, "input_schema", None) or {}
        result.tools.append({"name": tool.name, "description": tool.description or "",
                             "input_schema": schema})
        findings.extend(scan_tool(tool.name, tool.description or "", schema))
    result.findings = [f.to_dict() for f in findings]
    result.tool_tokens, result.token_method = count_tokens(
        tool_definitions_text(openai_tools), tokenizer_url)
    for call in repeat or []:
        result.repeat.append(await _repeat(session, call, tool_timeout, secrets, result.secret_leaks))
    return result
