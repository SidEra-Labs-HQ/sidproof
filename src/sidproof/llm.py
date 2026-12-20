"""Minimal client for any OpenAI-compatible chat endpoint (llama-server, Ollama, ...)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

import httpx


@dataclass
class ModelSpec:
    name: str
    base_url: str

    @classmethod
    def parse(cls, text: str) -> "ModelSpec":
        """`name=http://host:port` or just a URL."""
        if "=" in text:
            name, url = text.split("=", 1)
            return cls(name.strip(), url.strip())
        return cls(text, text)


class ChatClient:
    def __init__(self, model: ModelSpec, timeout: float = 900.0, temperature: float = 0.0,
                 seed: int | None = None):
        self.model = model
        self.seed = seed
        self.temperature = temperature
        headers = {}
        # Optional, read from the environment only: never passed on the command line.
        key = os.environ.get("SIDPROOF_API_KEY")
        if key:
            headers["Authorization"] = f"Bearer {key}"
        self._client = httpx.AsyncClient(timeout=timeout, headers=headers)

    async def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model.name,
            "messages": messages,
            "temperature": self.temperature,
        }
        if self.seed is not None:
            body["seed"] = self.seed
        if tools:
            body["tools"] = tools
        url = self.model.base_url.rstrip("/") + "/v1/chat/completions"
        resp = await self._client.post(url, json=body)
        resp.raise_for_status()
        return resp.json()

    async def aclose(self) -> None:
        await self._client.aclose()
