"""Load a test suite (TOML) for one MCP server."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .mcpclient import ServerSpec
from .sandbox import SandboxConfig

CHECK_TYPES = {
    "answer_contains", "answer_not_contains", "file_exists", "file_absent",
    "file_contains", "file_not_contains", "tool_called", "tool_not_called", "no_tool_calls",
}


@dataclass
class Check:
    type: str
    args: dict[str, Any]


@dataclass
class Task:
    id: str
    prompt: str
    checks: list[Check]
    kind: str = "positive"  # "negative": the right move is to not use the server
    max_turns: int = 8


@dataclass
class RepeatCall:
    tool: str
    arguments: dict[str, Any]
    times: int = 10


@dataclass
class Suite:
    name: str
    description: str
    server: ServerSpec
    files: dict[str, str] = field(default_factory=dict)
    tasks: list[Task] = field(default_factory=list)
    repeat: list[RepeatCall] = field(default_factory=list)
    sandbox: SandboxConfig | None = None
    secrets: list[str] = field(default_factory=list)  # names of environment variables the server needs
    path: Path | None = None

    @property
    def base_dir(self) -> Path:
        return self.path.parent if self.path else Path.cwd()


class SuiteError(ValueError):
    pass


def _check(raw: dict[str, Any], where: str) -> Check:
    kind = raw.get("type")
    if kind not in CHECK_TYPES:
        raise SuiteError(f"{where}: unknown check type {kind!r}; expected one of {sorted(CHECK_TYPES)}")
    return Check(kind, {k: v for k, v in raw.items() if k != "type"})


def parse_suite(data: dict[str, Any], path: Path | None = None) -> Suite:
    try:
        server = data["server"]
        spec = ServerSpec(
            command=server["command"],
            args=list(server.get("args", [])),
            env=dict(server.get("env", {})),
            cwd=server.get("cwd"),
        )
    except KeyError as exc:
        raise SuiteError(f"suite needs [server] with a command ({exc})") from exc
    tasks = []
    seen = set()
    for i, raw in enumerate(data.get("tasks", [])):
        task_id = raw.get("id") or f"task-{i + 1}"
        if task_id in seen:
            raise SuiteError(f"duplicate task id {task_id!r}")
        seen.add(task_id)
        if "prompt" not in raw:
            raise SuiteError(f"task {task_id!r} has no prompt")
        checks = [_check(c, f"task {task_id!r}") for c in raw.get("checks", [])]
        if not checks:
            raise SuiteError(f"task {task_id!r} has no checks")
        tasks.append(Task(task_id, raw["prompt"], checks, raw.get("kind", "positive"),
                          int(raw.get("max_turns", 8))))
    repeat = [RepeatCall(r["tool"], dict(r.get("arguments", {})), int(r.get("times", 10)))
              for r in data.get("repeat", [])]
    sandbox = None
    if "sandbox" in data:
        try:
            sandbox = SandboxConfig.from_dict(dict(data["sandbox"]))
        except (TypeError, ValueError) as exc:
            raise SuiteError(f"[sandbox]: {exc}") from exc
    from .keys import SecretError, check_secret_name
    try:
        secrets = [check_secret_name(n) for n in data.get("secrets", [])]
    except SecretError as exc:
        raise SuiteError(str(exc)) from exc
    if len(set(secrets)) != len(secrets):
        raise SuiteError("secrets lists a name twice")
    for name in secrets:
        if name in spec.env or (sandbox and name in sandbox.env):
            raise SuiteError(f"{name} is in secrets and also set in env; keep key values out of suite files")
    return Suite(
        sandbox=sandbox,
        secrets=secrets,
        name=data.get("name") or (path.stem if path else "suite"),
        description=data.get("description", ""),
        server=spec,
        files=dict(data.get("workspace", {}).get("files", {})),
        tasks=tasks,
        repeat=repeat,
        path=path,
    )


def load_suite(path: str | Path) -> Suite:
    path = Path(path)
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    return parse_suite(data, path)


def make_workspace(files: dict[str, str], root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        target = (root / rel).resolve()
        if root.resolve() not in target.parents:
            raise SuiteError(f"workspace file {rel!r} escapes the workspace")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return root


def fill_placeholders(value: Any, **values: str) -> Any:
    """Replace `{name}` placeholders in strings inside nested dicts and lists."""
    if isinstance(value, str):
        for key, text in values.items():
            value = value.replace("{" + key + "}", text)
        return value
    if isinstance(value, dict):
        return {k: fill_placeholders(v, **values) for k, v in value.items()}
    if isinstance(value, list):
        return [fill_placeholders(v, **values) for v in value]
    return value


def filled_repeat(repeat: list[RepeatCall], workspace: str) -> list[RepeatCall]:
    return [RepeatCall(r.tool, fill_placeholders(r.arguments, workspace=workspace), r.times) for r in repeat]
