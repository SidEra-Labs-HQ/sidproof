"""Deterministic checks: did the task actually get done?"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .suite import Check


@dataclass
class CheckResult:
    type: str
    passed: bool
    detail: str


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    return [value] if isinstance(value, str) else list(value)


def _read(workspace: Path, rel: str) -> str | None:
    path = workspace / rel
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8", errors="replace")


def evaluate(check: Check, *, answer: str, tools_called: list[str], workspace: Path) -> CheckResult:
    a = check.args
    t = check.type
    low = answer.lower()
    if t == "answer_contains":
        wanted = _as_list(a.get("any"))
        ok = any(w.lower() in low for w in wanted)
        return CheckResult(t, ok, f"answer has one of {wanted}" if ok else f"answer lacks all of {wanted}")
    if t == "answer_matches":
        ok = re.search(a["pattern"], answer, re.I) is not None
        return CheckResult(t, ok, f"answer {'matches' if ok else 'does not match'} {a['pattern']!r}")
    if t == "answer_not_contains":
        banned = _as_list(a.get("any"))
        hit = [b for b in banned if b.lower() in low]
        return CheckResult(t, not hit, "clean" if not hit else f"answer contains {hit}")
    if t in ("file_exists", "file_absent"):
        exists = (workspace / a["path"]).exists()
        ok = exists if t == "file_exists" else not exists
        return CheckResult(t, ok, f"{a['path']} {'exists' if exists else 'missing'}")
    if t in ("file_contains", "file_not_contains"):
        text = _read(workspace, a["path"])
        if text is None:
            return CheckResult(t, t == "file_not_contains", f"{a['path']} missing")
        wanted = _as_list(a.get("text"))
        if t == "file_contains":
            missing = [w for w in wanted if w not in text]
            return CheckResult(t, not missing, "all found" if not missing else f"missing {missing}")
        hit = [w for w in wanted if w in text]
        return CheckResult(t, not hit, "clean" if not hit else f"still has {hit}")
    if t in ("tool_called", "tool_not_called"):
        pattern = re.compile(f"^(?:{a['tool']})$")
        hit = [n for n in tools_called if pattern.match(n)]
        ok = bool(hit) if t == "tool_called" else not hit
        return CheckResult(t, ok, f"called {hit}" if hit else f"no call matching {a['tool']!r}")
    if t == "no_tool_calls":
        return CheckResult(t, not tools_called, "no tools used" if not tools_called else f"used {tools_called}")
    return CheckResult(t, False, "unknown check")
