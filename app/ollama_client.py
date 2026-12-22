"""Local Ollama client for qwen3.5 (structured JSON chat) and bge-m3 (embeddings)."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Callable


class OllamaError(RuntimeError):
    """Raised when an Ollama HTTP request fails or returns invalid data."""


PostJSONFn = Callable[[str, dict[str, str], dict[str, Any], int], tuple[int, str]]


def _default_post_json(
    url: str, headers: dict[str, str], payload: dict[str, Any], timeout: int
) -> tuple[int, str]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


class OllamaClient:
    """Minimal client targeting Ollama's /api/chat and /api/embed endpoints."""

    def __init__(
        self,
        base_url: str = "http://localhost:11434",
        chat_model: str = "qwen3.5:9b",
        embed_model: str = "bge-m3",
        num_ctx: int = 12288,
        timeout: int = 180,
        post_fn: PostJSONFn | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.chat_model = chat_model
        self.embed_model = embed_model
        self.num_ctx = num_ctx
        self.timeout = timeout
        self._post_fn = post_fn or _default_post_json

    def embed(self, text: str) -> list[float]:
        vectors = self.embed_batch([text])
        if not vectors:
            raise OllamaError("Ollama returned empty embeddings")
        return vectors[0]

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        url = f"{self.base_url}/api/embed"
        payload = {"model": self.embed_model, "input": texts}
        status, raw = self._post_fn(url, {"Content-Type": "application/json"}, payload, self.timeout)
        if status >= 400:
            raise OllamaError(f"Ollama /api/embed HTTP {status}: {raw}")
        data = json.loads(raw)
        embeddings = data.get("embeddings")
        if not isinstance(embeddings, list):
            raise OllamaError(f"Unexpected /api/embed payload: {raw[:300]}")
        return embeddings

    def chat_json(
        self,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any],
        *,
        temperature: float = 0.0,
    ) -> dict[str, Any]:
        """Call /api/chat with Ollama structured JSON Schema enforcement."""
        url = f"{self.base_url}/api/chat"
        payload: dict[str, Any] = {
            "model": self.chat_model,
            "stream": False,
            "format": json_schema,
            "think": False,  # Keep responses fast & concise for JSON extraction/triage
            "options": {
                "temperature": temperature,
                "num_ctx": self.num_ctx,
            },
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        status, raw = self._post_fn(url, {"Content-Type": "application/json"}, payload, self.timeout)
        if status >= 400:
            raise OllamaError(f"Ollama /api/chat HTTP {status}: {raw}")
        data = json.loads(raw)
        content = (data.get("message") or {}).get("content", "")
        if not content:
            raise OllamaError(f"Empty /api/chat content: {raw[:300]}")
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError as exc:
            raise OllamaError(f"Invalid JSON from model: {content[:300]}") from exc
        if not isinstance(parsed, dict):
            raise OllamaError(f"Expected JSON object from model, got {type(parsed).__name__}")
        return parsed
