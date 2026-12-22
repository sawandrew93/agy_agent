"""LLM & embedding client supporting:
- Ollama native API (/api/chat, /api/embed) — including reverse-proxied Ollama with Bearer API key
- Any OpenAI-compatible API (/chat/completions, /embeddings) — e.g. OpenAI, vLLM, LiteLLM,
  OpenRouter, Groq, or Ollama's /v1 endpoint

Supports optional separate provider/base URL/API key for embeddings so you can switch chat
models without changing your bge-m3 embedding backend (which would require re-indexing).
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any, Callable


class OllamaError(RuntimeError):
    """Raised when an LLM/embedding HTTP request fails or returns invalid data."""


LLMError = OllamaError
PostJSONFn = Callable[[str, dict[str, str], dict[str, Any], int], tuple[int, str]]

_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL | re.IGNORECASE)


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


def _extract_json_object(content: str) -> dict[str, Any]:
    text = content.strip()
    fence = _JSON_FENCE_RE.match(text)
    if fence:
        text = fence.group(1).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise OllamaError(f"Invalid JSON from model: {content[:300]}") from exc
    if not isinstance(parsed, dict):
        raise OllamaError(f"Expected JSON object from model, got {type(parsed).__name__}")
    return parsed


def _openai_url(base_url: str, path: str) -> str:
    return f"{base_url.rstrip('/')}{path}"


def _build_headers(api_key: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


class OllamaClient:
    """Unified chat + embedding client for reverse-proxied Ollama and OpenAI-compatible APIs."""

    def __init__(
        self,
        base_url: str = "http://localhost:11434",
        chat_model: str = "qwen3.5:9b",
        embed_model: str = "bge-m3",
        *,
        provider: str = "ollama",
        api_key: str = "",
        embed_provider: str | None = None,
        embed_base_url: str | None = None,
        embed_api_key: str | None = None,
        num_ctx: int = 12288,
        timeout: int = 180,
        post_fn: PostJSONFn | None = None,
    ) -> None:
        self.provider = (provider or "ollama").strip().lower()
        if self.provider not in {"ollama", "openai"}:
            raise ValueError(f"Unsupported LLM provider '{self.provider}'. Use 'ollama' or 'openai'.")

        self.base_url = base_url.rstrip("/")
        self.api_key = api_key.strip()
        self.chat_model = chat_model
        self.embed_model = embed_model

        self.embed_provider = (embed_provider or self.provider).strip().lower()
        if self.embed_provider not in {"ollama", "openai"}:
            raise ValueError(f"Unsupported embed provider '{self.embed_provider}'. Use 'ollama' or 'openai'.")
        self.embed_base_url = (embed_base_url or self.base_url).rstrip("/")
        self.embed_api_key = (embed_api_key if embed_api_key is not None else self.api_key).strip()

        self.num_ctx = num_ctx
        self.timeout = timeout
        self._post_fn = post_fn or _default_post_json

    def embed(self, text: str) -> list[float]:
        vectors = self.embed_batch([text])
        if not vectors:
            raise OllamaError("Embedding endpoint returned empty embeddings")
        return vectors[0]

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        headers = _build_headers(self.embed_api_key)

        if self.embed_provider == "openai":
            url = _openai_url(self.embed_base_url, "/embeddings")
            payload: dict[str, Any] = {"model": self.embed_model, "input": texts}
            status, raw = self._post_fn(url, headers, payload, self.timeout)
            if status >= 400:
                raise OllamaError(f"OpenAI-compatible /embeddings HTTP {status}: {raw}")
            data = json.loads(raw)
            items = data.get("data")
            if not isinstance(items, list):
                raise OllamaError(f"Unexpected /embeddings payload: {raw[:300]}")
            items_sorted = sorted(items, key=lambda x: x.get("index", 0))
            return [item["embedding"] for item in items_sorted]

        url = f"{self.embed_base_url}/api/embed"
        payload = {"model": self.embed_model, "input": texts}
        status, raw = self._post_fn(url, headers, payload, self.timeout)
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
        """Generate a structured JSON object using either native Ollama or OpenAI-compatible API."""
        headers = _build_headers(self.api_key)
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]

        if self.provider == "openai":
            url = _openai_url(self.base_url, "/chat/completions")
            payload: dict[str, Any] = {
                "model": self.chat_model,
                "temperature": temperature,
                "messages": messages,
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "structured_response",
                        "strict": False,
                        "schema": json_schema,
                    },
                },
            }
            status, raw = self._post_fn(url, headers, payload, self.timeout)
            if status >= 400:
                raise OllamaError(f"OpenAI-compatible /chat/completions HTTP {status}: {raw}")
            data = json.loads(raw)
            choices = data.get("choices") or []
            if not choices:
                raise OllamaError(f"Empty choices from /chat/completions: {raw[:300]}")
            content = ((choices[0].get("message") or {}).get("content")) or ""
            if not content:
                raise OllamaError(f"Empty message content from /chat/completions: {raw[:300]}")
            return _extract_json_object(content)

        url = f"{self.base_url}/api/chat"
        payload = {
            "model": self.chat_model,
            "stream": False,
            "format": json_schema,
            "think": False,  # Keep responses fast & concise for JSON extraction/triage
            "options": {
                "temperature": temperature,
                "num_ctx": self.num_ctx,
            },
            "messages": messages,
        }
        status, raw = self._post_fn(url, headers, payload, self.timeout)
        if status >= 400:
            raise OllamaError(f"Ollama /api/chat HTTP {status}: {raw}")
        data = json.loads(raw)
        content = (data.get("message") or {}).get("content", "")
        if not content:
            raise OllamaError(f"Empty /api/chat content: {raw[:300]}")
        return _extract_json_object(content)


# Friendly alias for OpenAI-compatible usage
LLMClient = OllamaClient
