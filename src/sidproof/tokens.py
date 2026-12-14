"""Count how many tokens a server's tool definitions cost the model."""

from __future__ import annotations

import json
from typing import Any

import httpx


def approx_tokens(text: str) -> int:
    return max(1, round(len(text) / 4))


def count_tokens(text: str, base_url: str | None = None) -> tuple[int, str]:
    """Return (count, method). Uses llama-server's /tokenize when a URL is given."""
    if base_url:
        try:
            resp = httpx.post(base_url.rstrip("/") + "/tokenize", json={"content": text}, timeout=60)
            resp.raise_for_status()
            return len(resp.json()["tokens"]), "tokenizer"
        except (httpx.HTTPError, KeyError, ValueError):
            pass
    return approx_tokens(text), "approx (characters / 4)"


def tool_definitions_text(openai_tools: list[dict[str, Any]]) -> str:
    return json.dumps(openai_tools, ensure_ascii=False, separators=(",", ":"))
