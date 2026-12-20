"""Probe a server without a model: list tools, cost, hidden instructions, repeat-call drift."""

from __future__ import annotations

import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any

import anyio

from .keys import leaks_in_text
from .mcpclient import ServerSpec, open_server, result_text, tool_to_openai
from .scan import Finding, scan_text, scan_tool
from .suite import DirectCall, RepeatCall
from .tokens import count_tokens, tool_definitions_text

TOOL_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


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
class DirectResult:
    id: str
    tool: str
    arguments: dict[str, Any]
    passed: bool
    detail: str
    result: str = ""
    seconds: float = 0.0


@dataclass
class ProbeResult:
    server_name: str = ""
    server_version: str = ""
    tools: list[dict[str, Any]] = field(default_factory=list)
    tool_tokens: int = 0
    token_method: str = ""
    findings: list[dict[str, Any]] = field(default_factory=list)
    repeat: list[RepeatResult] = field(default_factory=list)
    direct: list[DirectResult] = field(default_factory=list)
    definition_issues: list[str] = field(default_factory=list)
    error: str = ""
    sandbox: dict[str, Any] | None = None
    secret_leaks: list[dict[str, str]] = field(default_factory=list)
    # server/discover (newer MCP protocol): "supported", "not supported" (older protocol, uses
    # initialize only), "error", or "" when not checked. Informational, never a failure.
    discover: str = ""
    discover_error: str = ""
    supported_versions: list[str] = field(default_factory=list)
    server_capabilities: dict[str, Any] = field(default_factory=dict)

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


async def _direct(session: Any, call: DirectCall, timeout: float, secrets: dict[str, str] | None,
                  leaks: list[dict[str, str]]) -> DirectResult:
    t0 = time.monotonic()
    timed_out = False
    try:
        with anyio.fail_after(timeout):
            text, is_error = result_text(await session.call_tool(call.tool, call.arguments))
    except TimeoutError:
        text, is_error, timed_out = "", True, True
    except Exception as exc:  # a server may report a bad call as a protocol error
        text, is_error = f"{type(exc).__name__}: {exc}", True
    if secrets:
        leaks += leaks_in_text(text, secrets, f"result:{call.tool}:direct")
    lacking = [e for e in call.expect if e not in text]
    if timed_out:
        detail = "timed out"
    elif is_error != call.expect_error:
        detail = "expected an error, got a normal result" if call.expect_error else "returned an error"
    elif lacking:
        detail = f"result lacks {lacking}"
    else:
        detail = ""
    return DirectResult(call.id, call.tool, call.arguments, not detail, detail or "as expected",
                        text[:2000], round(time.monotonic() - t0, 3))


def definition_issues(tools: list[dict[str, Any]]) -> list[str]:
    """Plain mistakes in tool definitions that make models call tools wrongly, or APIs reject them."""
    issues = []
    names = [t["name"] for t in tools]
    for name in sorted({n for n in names if names.count(n) > 1}):
        issues.append(f"{name}: more than one tool has this name")
    for t in tools:
        if not TOOL_NAME.match(t["name"]):
            issues.append(f"{t['name']}: many model APIs only accept letters, digits, _ and - (up to 64) in tool names")
        if not t["description"].strip():
            issues.append(f"{t['name']}: no description")
        props = t["input_schema"].get("properties") or {}
        bare = [p for p, s in props.items() if isinstance(s, dict) and not s.get("description")]
        if bare:
            issues.append(f"{t['name']}: no description for {', '.join(bare)}")
        unknown = [r for r in t["input_schema"].get("required") or [] if r not in props]
        if unknown:
            issues.append(f"{t['name']}: requires {', '.join(unknown)}, which it never defines")
    return issues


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


async def _check_discover(session: Any, result: ProbeResult) -> None:
    """Record whether the server answers `server/discover`, without changing the open session.

    Sends one raw probe (no `adopt()`), so the session keeps the protocol version it
    negotiated with `initialize`. Servers on the older protocol answer "method not
    found"; that is reported as "not supported", not as a failure.
    """
    send = getattr(session, "send_discover", None)
    if send is None:
        return
    try:
        from mcp.client.session import LATEST_MODERN_VERSION  # type: ignore[attr-defined]
    except ImportError:
        return
    try:
        raw = await send(LATEST_MODERN_VERSION)
    except Exception as exc:
        code = getattr(exc, "code", None)
        data = getattr(getattr(exc, "error", None), "data", None)
        if code == -32601:
            result.discover = "not supported"
        elif code == -32022 and isinstance(data, dict) and data.get("supported"):
            result.discover = "supported"
            result.supported_versions = [str(v) for v in data["supported"]]
        else:
            result.discover = "error"
            result.discover_error = f"{type(exc).__name__}: {exc}"[:300]
        return
    result.discover = "supported"
    raw = raw if isinstance(raw, dict) else {}
    versions = raw.get("supportedVersions") or raw.get("supported_versions") or []
    result.supported_versions = [str(v) for v in versions]
    caps = raw.get("capabilities") or {}
    if isinstance(caps, dict):
        result.server_capabilities = {k: True for k, v in caps.items() if v is not None}


async def probe_session(
    session: Any,
    result: ProbeResult,
    repeat: list[RepeatCall] | None = None,
    *,
    tokenizer_url: str | None = None,
    tool_timeout: float = 60.0,
    secrets: dict[str, str] | None = None,
    direct: list[DirectCall] | None = None,
) -> ProbeResult:
    """Fill `result`. Leaks of `secrets` in tool outputs go to result.secret_leaks (the caller redacts)."""
    info = getattr(session, "server_info", None)
    if info is not None:
        result.server_name = getattr(info, "name", "") or ""
        result.server_version = getattr(info, "version", "") or ""
    await _check_discover(session, result)
    listed = await session.list_tools()
    openai_tools = [tool_to_openai(t) for t in listed.tools]
    findings: list[Finding] = []
    for tool in listed.tools:
        schema = getattr(tool, "input_schema", None) or {}
        result.tools.append({"name": tool.name, "description": tool.description or "",
                             "input_schema": schema})
        findings.extend(scan_tool(tool.name, tool.description or "", schema))
    result.definition_issues = definition_issues(result.tools)
    result.findings = [f.to_dict() for f in findings]
    result.tool_tokens, result.token_method = count_tokens(
        tool_definitions_text(openai_tools), tokenizer_url)
    for call in repeat or []:
        result.repeat.append(await _repeat(session, call, tool_timeout, secrets, result.secret_leaks))
    # After the repeated calls, because a direct call may change the server's state.
    for d in direct or []:
        result.direct.append(await _direct(session, d, tool_timeout, secrets, result.secret_leaks))
    return result
