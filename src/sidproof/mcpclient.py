"""Start an MCP server over stdio and hand back a ready session."""

from __future__ import annotations

import os
import shutil
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


@dataclass
class ServerSpec:
    """How to start a server. `{workspace}` in args, env or cwd is filled in later."""

    command: str
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None

    def fill(self, **values: str) -> "ServerSpec":
        def sub(text: str) -> str:
            for key, value in values.items():
                text = text.replace("{" + key + "}", value)
            return text

        return ServerSpec(
            command=sub(self.command),
            args=[sub(a) for a in self.args],
            env={k: sub(v) for k, v in self.env.items()},
            cwd=sub(self.cwd) if self.cwd else None,
        )


def _resolve_command(command: str) -> str:
    if command in ("python", "python3"):
        return sys.executable
    # On Windows, npx and friends are .cmd files that need their full path.
    return shutil.which(command) or command


@asynccontextmanager
async def open_server(spec: ServerSpec, errlog: Any = None) -> AsyncIterator[ClientSession]:
    # SidProof's own settings (such as SIDPROOF_API_KEY for a hosted model) never reach a server.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("SIDPROOF_")}
    env.update(spec.env)
    params = StdioServerParameters(
        command=_resolve_command(spec.command),
        args=list(spec.args),
        env=env,
        cwd=spec.cwd,
    )
    log = errlog if errlog is not None else open(os.devnull, "w", encoding="utf-8")
    try:
        async with stdio_client(params, errlog=log) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session
    finally:
        if errlog is None:
            log.close()


def result_text(result: Any) -> tuple[str, bool]:
    """Flatten a tool result into text. Returns (text, is_error)."""
    content = getattr(result, "content", None)
    if content is None:
        return (f"unsupported result type: {type(result).__name__}", True)
    parts = []
    for block in content:
        text = getattr(block, "text", None)
        if text is not None:
            parts.append(text)
        else:
            parts.append(f"[{getattr(block, 'type', 'content')}]")
    return ("\n".join(parts), bool(getattr(result, "is_error", False)))


def tool_to_openai(tool: Any) -> dict[str, Any]:
    schema = getattr(tool, "input_schema", None) or {"type": "object", "properties": {}}
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description or "",
            "parameters": schema,
        },
    }
