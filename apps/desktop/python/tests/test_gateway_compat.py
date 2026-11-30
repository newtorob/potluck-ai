"""Tests for gateway compatibility endpoints:
  POST /v1/completions
  POST /api/generate
  POST /v1/embeddings (501 - embeddings unbundled)
  POST /api/embeddings & /api/embed (501 - embeddings unbundled)
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

_LOOPBACK = ("127.0.0.1", 50000)


def _make_settings_with_no_gateway_key():
    s = MagicMock()
    s.gateway.enabled = False
    s.gateway.api_key = None
    s.network.coordinator_url = None
    return s


@pytest.fixture()
def app(monkeypatch):
    import potluck_local.services.settings_manager as sm
    monkeypatch.setattr(sm, "get_settings", lambda: _make_settings_with_no_gateway_key())

    from potluck_local.app import create_app
    return create_app()


@pytest.fixture()
def client(app):
    return TestClient(app, client=_LOOPBACK, raise_server_exceptions=False)


class TestV1Completions:
    def test_no_model_loaded_returns_503(self, client) -> None:
        resp = client.post("/v1/completions", json={"prompt": "Hello"})
        assert resp.status_code in (503, 404, 422), resp.text

    def test_response_envelope_shape(self, client, monkeypatch) -> None:
        class _FakeRuntime:
            def is_loaded(self): return True
            def current_model_id(self): return "test-model"
            async def chat(self, messages, **kw):
                return {
                    "id": "chatcmpl-abc",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "test-model",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "world"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
                }

        monkeypatch.setattr("potluck_local.routers.gateway.get_runtime", lambda: _FakeRuntime())
        monkeypatch.setattr("potluck_local.services.gateway_routing.household_model_map", lambda: {})

        resp = client.post("/v1/completions", json={"model": "test-model", "prompt": "Hello"})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["object"] == "text_completion"
        assert "id" in body and "created" in body and "model" in body
        choices = body["choices"]
        assert isinstance(choices, list) and len(choices) == 1
        assert choices[0]["text"] == "world" and choices[0]["index"] == 0
        assert "finish_reason" in choices[0]
        assert all(k in body["usage"] for k in ("prompt_tokens", "completion_tokens", "total_tokens"))

    def test_prompt_list_collapsed(self, client, monkeypatch) -> None:
        captured: list[Any] = []

        class _FakeRuntime:
            def is_loaded(self): return True
            def current_model_id(self): return "m"
            async def chat(self, messages, **kw):
                captured.append(messages)
                return {
                    "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                }

        monkeypatch.setattr("potluck_local.routers.gateway.get_runtime", lambda: _FakeRuntime())
        monkeypatch.setattr("potluck_local.services.gateway_routing.household_model_map", lambda: {})

        resp = client.post("/v1/completions", json={"prompt": ["line one", "line two"]})
        assert resp.status_code == 200, resp.text
        assert len(captured) == 1
        assert "line one" in captured[0][0]["content"]
        assert "line two" in captured[0][0]["content"]

    def test_stream_returns_sse(self, client, monkeypatch) -> None:
        async def _fake_stream(messages, **kw):
            yield {"choices": [{"delta": {"content": "hi"}, "finish_reason": None}]}

        class _FakeRuntime:
            def is_loaded(self): return True
            def current_model_id(self): return "m"
            def stream_chat_raw(self, messages, **kw):
                return _fake_stream(messages, **kw)

        monkeypatch.setattr("potluck_local.routers.gateway.get_runtime", lambda: _FakeRuntime())
        monkeypatch.setattr("potluck_local.services.gateway_routing.household_model_map", lambda: {})

        resp = client.post("/v1/completions", json={"prompt": "go", "stream": True})
        assert resp.status_code == 200, resp.text
        assert "text/event-stream" in resp.headers.get("content-type", "")
        found = False
        for line in resp.text.splitlines():
            if line.startswith("data:") and "[DONE]" not in line:
                payload = json.loads(line[5:].strip())
                if payload.get("object") == "text_completion":
                    assert "choices" in payload and "text" in payload["choices"][0]
                    found = True
        assert found, f"no text_completion chunk found in:\n{resp.text}"


class TestApiGenerate:
    def test_no_model_loaded_returns_503(self, client) -> None:
        resp = client.post("/api/generate", json={"prompt": "hi"})
        assert resp.status_code in (503, 404, 422), resp.text

    def test_nonstream_response_shape(self, client, monkeypatch) -> None:
        class _FakeRuntime:
            def is_loaded(self): return True
            def current_model_id(self): return "m"
            async def chat(self, messages, **kw):
                return {
                    "choices": [{"message": {"role": "assistant", "content": "pong"}, "finish_reason": "stop"}],
                }

        monkeypatch.setattr("potluck_local.routers.ollama.get_runtime", lambda: _FakeRuntime())
        monkeypatch.setattr("potluck_local.services.gateway_routing.household_model_map", lambda: {})

        resp = client.post("/api/generate", json={"model": "m", "prompt": "ping", "stream": False})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["response"] == "pong" and body["done"] is True
        assert "done_reason" in body and "model" in body and "created_at" in body

    def test_stream_ndjson_shape(self, client, monkeypatch) -> None:
        async def _fake_stream(messages, **kw):
            yield {"choices": [{"delta": {"content": "tok"}, "finish_reason": None}]}

        class _FakeRuntime:
            def is_loaded(self): return True
            def current_model_id(self): return "m"
            def stream_chat_raw(self, messages, **kw):
                return _fake_stream(messages, **kw)

        monkeypatch.setattr("potluck_local.routers.ollama.get_runtime", lambda: _FakeRuntime())
        monkeypatch.setattr("potluck_local.services.gateway_routing.household_model_map", lambda: {})

        resp = client.post("/api/generate", json={"model": "m", "prompt": "go", "stream": True})
        assert resp.status_code == 200, resp.text
        ct = resp.headers.get("content-type", "")
        assert "ndjson" in ct or "json" in ct, f"unexpected content-type: {ct}"
        lines = [l for l in resp.text.splitlines() if l.strip()]
        assert len(lines) >= 2
        token_lines = [json.loads(l) for l in lines]
        non_done = [o for o in token_lines if not o.get("done")]
        assert non_done and "response" in non_done[0]
        assert token_lines[-1].get("done") is True and "done_reason" in token_lines[-1]


class TestEmbeddingsUnbundled:
    def test_v1_embeddings_returns_501(self, client) -> None:
        resp = client.post("/v1/embeddings", json={"input": "test"})
        assert resp.status_code == 501, resp.text

    def test_api_embeddings_empty_prompt_400(self, client) -> None:
        resp = client.post("/api/embeddings", json={"prompt": ""})
        assert resp.status_code == 400, resp.text

    def test_api_embed_empty_input_400(self, client) -> None:
        resp = client.post("/api/embed", json={"input": []})
        assert resp.status_code == 400, resp.text

    def test_api_embeddings_and_embed_return_501(self, client) -> None:
        assert client.post("/api/embeddings", json={"prompt": "some text"}).status_code == 501
        assert client.post("/api/embed", json={"input": "some text"}).status_code == 501
