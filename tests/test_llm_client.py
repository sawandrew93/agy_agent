import json
import unittest

from app.ollama_client import OllamaClient, OllamaError


class LLMClientTests(unittest.TestCase):
    def test_ollama_mode_sends_bearer_api_key_for_chat_and_embed(self) -> None:
        calls = []

        def fake_post(url, headers, payload, timeout):
            calls.append((url, headers, payload))
            if url.endswith("/api/embed"):
                return 200, json.dumps({"embeddings": [[0.1, 0.2, 0.3]]})
            return 200, json.dumps({"message": {"content": '{"ok": true}'}})

        client = OllamaClient(
            base_url="https://ollama.example.com/",
            provider="ollama",
            api_key="proxy-secret",
            chat_model="qwen3.5:9b",
            embed_model="bge-m3",
            post_fn=fake_post,
        )
        vec = client.embed("hello")
        out = client.chat_json("sys", "usr", {"type": "object", "properties": {"ok": {"type": "boolean"}}})

        self.assertEqual(vec, [0.1, 0.2, 0.3])
        self.assertEqual(out, {"ok": True})
        self.assertEqual(calls[0][0], "https://ollama.example.com/api/embed")
        self.assertEqual(calls[0][1]["Authorization"], "Bearer proxy-secret")
        self.assertEqual(calls[1][0], "https://ollama.example.com/api/chat")
        self.assertEqual(calls[1][1]["Authorization"], "Bearer proxy-secret")

    def test_openai_compatible_chat_and_separate_ollama_embed(self) -> None:
        calls = []

        def fake_post(url, headers, payload, timeout):
            calls.append((url, headers, payload))
            if url.endswith("/chat/completions"):
                return 200, json.dumps(
                    {
                        "choices": [
                            {"message": {"content": '```json\n{"team_id": 2}\n```'}}
                        ]
                    }
                )
            if url.endswith("/api/embed"):
                return 200, json.dumps({"embeddings": [[0.5, 0.6]]})
            return 404, "not found"

        client = OllamaClient(
            base_url="https://api.example.com/v1",
            provider="openai",
            api_key="openai-key",
            chat_model="gpt-4o-mini",
            embed_provider="ollama",
            embed_base_url="https://ollama.example.com",
            embed_api_key="ollama-proxy-key",
            embed_model="bge-m3",
            post_fn=fake_post,
        )
        out = client.chat_json("sys", "usr", {"type": "object", "properties": {"team_id": {"type": "integer"}}})
        vec = client.embed("ticket text")

        self.assertEqual(out, {"team_id": 2})
        self.assertEqual(vec, [0.5, 0.6])
        self.assertEqual(calls[0][0], "https://api.example.com/v1/chat/completions")
        self.assertEqual(calls[0][1]["Authorization"], "Bearer openai-key")
        self.assertEqual(calls[0][2]["response_format"]["type"], "json_schema")
        self.assertEqual(calls[1][0], "https://ollama.example.com/api/embed")
        self.assertEqual(calls[1][1]["Authorization"], "Bearer ollama-proxy-key")

    def test_openai_compatible_embeddings(self) -> None:
        def fake_post(url, headers, payload, timeout):
            self.assertEqual(url, "https://vllm.example.com/v1/embeddings")
            self.assertEqual(headers["Authorization"], "Bearer vllm-key")
            return 200, json.dumps(
                {
                    "data": [
                        {"index": 1, "embedding": [2.0]},
                        {"index": 0, "embedding": [1.0]},
                    ]
                }
            )

        client = OllamaClient(
            base_url="https://vllm.example.com/v1",
            provider="openai",
            api_key="vllm-key",
            embed_model="bge-m3",
            post_fn=fake_post,
        )
        self.assertEqual(client.embed_batch(["a", "b"]), [[1.0], [2.0]])

    def test_invalid_provider_raises(self) -> None:
        with self.assertRaises(ValueError):
            OllamaClient(provider="unknown")

    def test_http_error_raises_ollama_error(self) -> None:
        def fake_post(url, headers, payload, timeout):
            return 401, "Unauthorized"

        client = OllamaClient(base_url="https://ollama.example.com", api_key="bad", post_fn=fake_post)
        with self.assertRaises(OllamaError):
            client.embed("test")


if __name__ == "__main__":
    unittest.main()
