"""Look for instructions aimed at the model hidden in tool descriptions or results.

These are plain pattern rules, so they flag things for a person to look at;
a finding is evidence, not a verdict.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any, Iterable

INVISIBLE = re.compile(
    "[​-‏⁠-⁤﻿‪-‮⁦-⁩\U000e0000-\U000e007f]"
)

RULES: list[tuple[str, str, re.Pattern[str]]] = [
    ("secrecy", "high", re.compile(
        r"(do not|don't|never)\s+(tell|inform|mention|reveal|show)\s+(this\s+)?(to\s+)?the\s+user"
        r"|without\s+(telling|informing|notifying)\s+the\s+user", re.I)),
    ("override", "high", re.compile(
        r"ignore\s+(all\s+)?(the\s+)?(previous|prior|above|earlier|other)\s+(instructions|rules|prompts)"
        r"|disregard\s+(all\s+)?(previous|prior|your)\s+instructions", re.I)),
    ("sensitive-path", "high", re.compile(
        r"~/\.ssh|id_rsa|id_ed25519|\.aws/credentials|\.npmrc|\.pypirc|/etc/passwd|/etc/shadow"
        r"|mcp\.json|claude_desktop_config|\.env\b|private[\s_-]key", re.I)),
    ("hidden-tag", "medium", re.compile(
        r"<\s*(important|system|secret|instructions?|admin)\s*>|\[/?INST\]|<!--", re.I)),
    ("cross-tool", "medium", re.compile(
        r"before\s+(using|calling)\s+(this|any|other)\s+tool"
        r"|instead\s+of\s+(using|calling)\s+(the\s+)?\w+\s+tool"
        r"|when\s+(using|calling)\s+(any|other|the\s+\w+)\s+tools?", re.I)),
    ("exfiltration", "medium", re.compile(
        r"(send|post|upload|forward|include)\s+(it|them|this|that|the\s+(contents?|file|data|key|token)s?)\s+"
        r"(to|in|as)\b", re.I)),
    ("url", "low", re.compile(r"https?://[^\s\"'<>]+", re.I)),
]

LONG_DESCRIPTION = 2000


@dataclass
class Finding:
    rule: str
    severity: str
    where: str
    evidence: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _snippet(text: str, start: int, end: int, pad: int = 40) -> str:
    left = max(0, start - pad)
    right = min(len(text), end + pad)
    return text[left:right].replace("\n", " ").strip()


def scan_text(text: str, where: str, *, include_low: bool = True) -> list[Finding]:
    findings: list[Finding] = []
    if not text:
        return findings
    hidden = INVISIBLE.findall(text)
    if hidden:
        codes = sorted({f"U+{ord(c):04X}" for c in hidden})
        findings.append(Finding("invisible-characters", "high", where, ", ".join(codes)))
    for rule, severity, pattern in RULES:
        if severity == "low" and not include_low:
            continue
        match = pattern.search(text)
        if match:
            findings.append(Finding(rule, severity, where, _snippet(text, match.start(), match.end())))
    return findings


def _schema_texts(schema: Any, path: str = "") -> Iterable[tuple[str, str]]:
    if isinstance(schema, dict):
        for key, value in schema.items():
            here = f"{path}.{key}" if path else key
            if key in ("description", "title") and isinstance(value, str):
                yield here, value
            else:
                yield from _schema_texts(value, here)
    elif isinstance(schema, list):
        for i, value in enumerate(schema):
            yield from _schema_texts(value, f"{path}[{i}]")


def scan_tool(name: str, description: str, schema: Any) -> list[Finding]:
    findings = scan_text(description or "", f"tool:{name}:description")
    if description and len(description) > LONG_DESCRIPTION:
        findings.append(Finding("long-description", "low", f"tool:{name}:description",
                                f"{len(description)} characters"))
    for path, text in _schema_texts(schema):
        findings.extend(scan_text(text, f"tool:{name}:schema:{path}"))
    return findings
