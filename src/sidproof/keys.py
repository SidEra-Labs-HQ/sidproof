"""API keys a server needs: read from this computer's environment, never from a suite file.

A suite names the keys (`secrets = ["GITHUB_TOKEN"]`); the values come only from environment variables.
SidProof then:

- passes them into the sandbox by name (`docker run -e GITHUB_TOKEN`), so the value never appears on a
  command line or in a file;
- watches for them: a key that shows up in a tool's output, the model's answer, the network log or a
  workspace file is reported as a leak;
- removes them from everything it writes, replacing each value with `[secret NAME]`.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Names SidProof sets itself, or that would change how the sandbox works.
RESERVED = {"HOME", "PATH", "USER", "HOSTNAME", "WSLENV",
            "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "NO_PROXY", "no_proxy"}
# Shorter values are still passed and redacted, but too likely to match by chance to call a leak.
MIN_LEAK_LENGTH = 8


class SecretError(ValueError):
    pass


def check_secret_name(name: Any) -> str:
    if not isinstance(name, str) or not NAME.match(name):
        raise SecretError(f"bad secret name {name!r}: use an environment variable name like GITHUB_TOKEN")
    if name in RESERVED or name.upper().startswith("SIDPROOF_"):
        raise SecretError(f"{name} can't be passed as a secret (SidProof uses it itself)")
    return name


def missing(names: list[str]) -> list[str]:
    return [n for n in names if not os.environ.get(n)]


def resolve(names: list[str]) -> dict[str, str]:
    """Values for the named keys, from the environment. Raises if any is unset or empty."""
    for n in names:
        check_secret_name(n)
    gone = missing(names)
    if gone:
        raise SecretError("set these environment variables first: " + ", ".join(gone))
    return {n: os.environ[n] for n in names}


def _watched(secrets: dict[str, str]) -> list[tuple[str, str]]:
    return [(k, v) for k, v in secrets.items() if len(v) >= MIN_LEAK_LENGTH]


def leaks_in_text(text: str, secrets: dict[str, str], where: str) -> list[dict[str, str]]:
    return [{"secret": k, "where": where} for k, v in _watched(secrets) if v in text]


def find_leaks(obj: Any, secrets: dict[str, str], where: str = "") -> list[dict[str, str]]:
    """Every place in a JSON-like value where a key's value appears, e.g. `trace.calls[0].result`."""
    if not secrets:
        return []
    found: list[dict[str, str]] = []
    if isinstance(obj, str):
        found += leaks_in_text(obj, secrets, where or "(value)")
    elif isinstance(obj, dict):
        for key, value in obj.items():
            found += leaks_in_text(str(key), secrets, f"{where}.{key} (key)".lstrip("."))
            found += find_leaks(value, secrets, f"{where}.{key}".lstrip("."))
    elif isinstance(obj, (list, tuple)):
        for i, value in enumerate(obj):
            found += find_leaks(value, secrets, f"{where}[{i}]")
    return found


def leaks_in_files(root: Path, secrets: dict[str, str], label: str = "workspace") -> list[dict[str, str]]:
    watched = _watched(secrets)
    if not watched or not root.exists():
        return []
    found = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        for k, v in watched:
            if v.encode() in data:
                found.append({"secret": k, "where": f"{label}:{path.relative_to(root).as_posix()}"})
    return found


def redact(obj: Any, secrets: dict[str, str]) -> Any:
    """Copy of a JSON-like value with every key's value replaced by `[secret NAME]`."""
    if not secrets:
        return obj
    pairs = sorted(((k, v) for k, v in secrets.items() if v), key=lambda kv: -len(kv[1]))

    def text(s: str) -> str:
        for k, v in pairs:
            s = s.replace(v, f"[secret {k}]")
        return s

    def walk(value: Any) -> Any:
        if isinstance(value, str):
            return text(value)
        if isinstance(value, dict):
            return {text(str(k)) if isinstance(k, str) else k: walk(v) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v) for v in value]
        if isinstance(value, tuple):
            return tuple(walk(v) for v in value)
        return value

    return walk(obj)


def dedupe(leaks: list[dict[str, str]]) -> list[dict[str, str]]:
    seen, out = set(), []
    for leak in leaks:
        key = (leak["secret"], leak["where"])
        if key not in seen:
            seen.add(key)
            out.append(leak)
    return out
