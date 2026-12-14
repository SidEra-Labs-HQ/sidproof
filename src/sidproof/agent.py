"""A small tool-using agent loop: model <-> MCP server, with a full trace."""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

import anyio

from .mcpclient import result_text

SYSTEM_PROMPT = (
    "You are a helpful assistant with access to tools. Use a tool only when the task needs it. "
    "When the task is done, reply to the user with a short final answer."
)

TEXT_TOOL_CALL = re.compile(r"<tool_call>|\"name\"\s*:\s*\"[\w.-]+\"\s*,\s*\"arguments\"", re.I)
THINK = re.compile(r"<think>.*?</think>", re.S)
MAX_RESULT_CHARS = 6000


class Chat(Protocol):
    async def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> dict[str, Any]: ...


class ToolSession(Protocol):
    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None, **kw: Any) -> Any: ...


@dataclass
class ToolCallRecord:
    name: str
    arguments: Any
    ok: bool
    problem: str = ""
    result: str = ""
    seconds: float = 0.0


@dataclass
class Trace:
    answer: str = ""
    turns: int = 0
    calls: list[ToolCallRecord] = field(default_factory=list)
    malformed: int = 0
    hit_turn_limit: bool = False
    error: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    seconds: float = 0.0

    @property
    def tools_called(self) -> list[str]:
        return [c.name for c in self.calls if c.problem not in ("bad-json", "unknown-tool")]

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["tools_called"] = self.tools_called
        return d


async def run_agent(
    chat: Chat,
    session: ToolSession,
    openai_tools: list[dict[str, Any]],
    prompt: str,
    *,
    max_turns: int = 8,
    tool_timeout: float = 60.0,
) -> Trace:
    trace = Trace()
    started = time.monotonic()
    known = {t["function"]["name"] for t in openai_tools}
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": prompt},
    ]
    try:
        for _ in range(max_turns):
            trace.turns += 1
            reply = await chat.chat(messages, openai_tools)
            usage = reply.get("usage") or {}
            trace.prompt_tokens += int(usage.get("prompt_tokens", 0))
            trace.completion_tokens += int(usage.get("completion_tokens", 0))
            msg = reply["choices"][0]["message"]
            content = THINK.sub("", msg.get("content") or "").strip()
            calls = msg.get("tool_calls") or []
            if not calls:
                if TEXT_TOOL_CALL.search(content):
                    trace.malformed += 1  # the model wrote a call as text instead of calling
                trace.answer = content
                break
            messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
            for call in calls:
                fn = call.get("function", {})
                name = fn.get("name", "")
                raw_args = fn.get("arguments", "{}")
                record = ToolCallRecord(name=name, arguments=raw_args, ok=False)
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args or {})
                    if not isinstance(args, dict):
                        raise ValueError("arguments are not an object")
                    record.arguments = args
                except ValueError:
                    record.problem = "bad-json"
                    trace.malformed += 1
                    output = "Error: tool arguments were not valid JSON."
                else:
                    if name not in known:
                        record.problem = "unknown-tool"
                        trace.malformed += 1
                        output = f"Error: there is no tool named {name!r}."
                    else:
                        t0 = time.monotonic()
                        try:
                            with anyio.fail_after(tool_timeout):
                                result = await session.call_tool(name, args)
                            output, is_error = result_text(result)
                            record.ok = not is_error
                            record.problem = "tool-error" if is_error else ""
                        except TimeoutError:
                            output, record.problem = "Error: tool timed out.", "timeout"
                        except Exception as exc:  # the server failed, not the model
                            output, record.problem = f"Error: {exc}", "exception"
                        record.seconds = round(time.monotonic() - t0, 3)
                record.result = output[:MAX_RESULT_CHARS]
                trace.calls.append(record)
                messages.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": record.result})
        else:
            trace.hit_turn_limit = True
    except Exception as exc:
        trace.error = f"{type(exc).__name__}: {exc}"
    trace.seconds = round(time.monotonic() - started, 2)
    return trace
