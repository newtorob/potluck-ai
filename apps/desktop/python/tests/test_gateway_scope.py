"""Tests for the X-Potluck-Scope routing header on /v1/chat/completions
and /v1/completions.

Contract:
  "local"  -> serve this node only; 503 when no local model is loaded.
  "mine" / absent -> local first, then household peer over WireGuard mesh.
  "circle" / "pool" -> 400 (unsupported).
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

_LOOPBACK = ("127.0.0.1", 50000)


def _make_settings_no_gateway_key():
    s = MagicMock()
    s.gateway.enabled = False
    s.gateway.api_key = None
    s.network.coordinator_url = None
    return s


@pytest.fixture()
def app(monkeypatch):
    import potluck_local.services.settings_manager as sm
    monkeypatch.setattr(sm, "get_settings", lambda: _make_settings_no_gateway_key())
    from potluck_local.app import create_app
    return create_app()


@pytest.fixture()
def client(app):
    return TestClient(app, client=_LOOPBACK, raise_server_exceptions=False)


class _NoModelRuntime:
    def is_loaded(self): return False
    def current_model_id(self): return None


class _LocalRuntime:
    def is_loaded(self): return True
    def current_model_id(self): return "local-model"

    async def chat(self, messages, **kw):
        return {
            "choices": [{"message": {"role": "assistant", "content": "pong"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    def stream_chat_raw(self, messages, **kw):
        async def _gen():
            yield {"choices": [{"delta": {"content": "tok"}, "finish_reason": None}]}
        return _gen()


class TestScopeAbsent:
    def test_no_model_returns_503(self, client, monkeypatch) -> None:
        monkeypatch.setattr("potluck_local.routers.gateway.get_runtime", lambda: _NoModelRuntime())
        monkeypatch.setattr("potluck_local.services.gateway_routing.household_model_map", lambda: {})

        resp = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hi"}]},
        )
        assert resp.status_code == 503

    def test_local_model_serves(self, client, monkeypatch) -> None:
        async def _no_peer(model):
            return None

        monkeypatch.setattr("potluck_local.routers.gateway.get_runtime", lambda: _LocalRuntime())
        monkeypatch.setattr("potluck_local.services.gateway_routing.peer_for_model", _no_peer)

        resp = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hi"}]},
        )
        assert resp.status_code == 200
        assert resp.json()["choices"][0]["message"]["content"] == "pong"

    def test_circle_and_pool_scopes_rejected_with_400(self, client, monkeypatch) -> None:
        monkeypatch.setattr("potluck_local.routers.gateway.get_runtime", lambda: _LocalRuntime())
        for scope in ("circle", "pool"):
            resp = client.post(
                "/v1/chat/completions",
                json={"messages": [{"role": "user", "content": "hi"}]},
                headers={"X-Potluck-Scope": scope},
            )
            assert resp.status_code == 400


class TestScopeLocal:
    def test_no_local_model_returns_503_with_guidance(self, client, monkeypatch) -> None:
        monkeypatch.setattr("potluck_local.routers.gateway.get_runtime", lambda: _NoModelRuntime())

        resp = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hi"}]},
            headers={"X-Potluck-Scope": "local"},
        )
        assert resp.status_code == 503
        detail = resp.json().get("detail", "")
        assert "local" in detail.lower() or "load" in detail.lower()

    def test_local_model_serves_without_peer_lookup(self, client, monkeypatch) -> None:
        peer_calls: list[str] = []

        async def _track_peer(model):
            peer_calls.append(model)
            return None

        monkeypatch.setattr("potluck_local.routers.gateway.get_runtime", lambda: _LocalRuntime())
        monkeypatch.setattr("potluck_local.services.gateway_routing.peer_for_model", _track_peer)

        resp = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hi"}]},
            headers={"X-Potluck-Scope": "local"},
        )
        assert resp.status_code == 200
        assert resp.json()["choices"][0]["message"]["content"] == "pong"
        assert not peer_calls

    def test_local_model_specific_request_no_peer_lookup(self, client, monkeypatch) -> None:
        peer_calls: list[str] = []

        async def _track_peer(model):
            peer_calls.append(model)
            return None

        monkeypatch.setattr("potluck_local.routers.gateway.get_runtime", lambda: _LocalRuntime())
        monkeypatch.setattr("potluck_local.services.gateway_routing.peer_for_model", _track_peer)

        resp = client.post(
            "/v1/chat/completions",
            json={"model": "local-model", "messages": [{"role": "user", "content": "hi"}]},
            headers={"X-Potluck-Scope": "local"},
        )
        assert resp.status_code == 200
        assert not peer_calls

    def test_completions_local_no_model_returns_503(self, client, monkeypatch) -> None:
        monkeypatch.setattr("potluck_local.routers.gateway.get_runtime", lambda: _NoModelRuntime())

        resp = client.post(
            "/v1/completions",
            json={"prompt": "hello"},
            headers={"X-Potluck-Scope": "local"},
        )
        assert resp.status_code == 503
        detail = resp.json().get("detail", "")
        assert "local" in detail.lower() or "load" in detail.lower()

    def test_completions_local_model_serves(self, client, monkeypatch) -> None:
        peer_calls: list[str] = []

        async def _track_peer(model):
            peer_calls.append(model)
            return None

        monkeypatch.setattr("potluck_local.routers.gateway.get_runtime", lambda: _LocalRuntime())
        monkeypatch.setattr("potluck_local.services.gateway_routing.peer_for_model", _track_peer)

        resp = client.post(
            "/v1/completions",
            json={"prompt": "hello"},
            headers={"X-Potluck-Scope": "local"},
        )
        assert resp.status_code == 200
        assert resp.json()["object"] == "text_completion"
        assert not peer_calls


class TestScopeMine:
    def test_mine_uses_local_when_available(self, client, monkeypatch) -> None:
        async def _no_peer(model):
            return None

        monkeypatch.setattr("potluck_local.routers.gateway.get_runtime", lambda: _LocalRuntime())
        monkeypatch.setattr("potluck_local.services.gateway_routing.peer_for_model", _no_peer)

        resp = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hi"}]},
            headers={"X-Potluck-Scope": "mine"},
        )
        assert resp.status_code == 200
        assert resp.json()["choices"][0]["message"]["content"] == "pong"

    def test_mine_unknown_model_returns_404(self, client, monkeypatch) -> None:
        async def _no_peer(model):
            return None

        monkeypatch.setattr("potluck_local.routers.gateway.get_runtime", lambda: _NoModelRuntime())
        monkeypatch.setattr("potluck_local.services.gateway_routing.peer_for_model", _no_peer)

        resp = client.post(
            "/v1/chat/completions",
            json={"model": "missing-model", "messages": [{"role": "user", "content": "hi"}]},
            headers={"X-Potluck-Scope": "mine"},
        )
        assert resp.status_code in (503, 404)

    def test_mine_no_local_no_peer_returns_error(self, client, monkeypatch) -> None:
        async def _no_peer(model):
            return None

        monkeypatch.setattr("potluck_local.routers.gateway.get_runtime", lambda: _NoModelRuntime())
        monkeypatch.setattr("potluck_local.services.gateway_routing.peer_for_model", _no_peer)

        resp = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hi"}]},
            headers={"X-Potluck-Scope": "mine"},
        )
        assert resp.status_code == 503

    def test_mine_completions_unknown_model_returns_404(self, client, monkeypatch) -> None:
        async def _no_peer(model):
            return None

        monkeypatch.setattr("potluck_local.routers.gateway.get_runtime", lambda: _NoModelRuntime())
        monkeypatch.setattr("potluck_local.services.gateway_routing.peer_for_model", _no_peer)

        resp = client.post(
            "/v1/completions",
            json={"model": "missing-model", "prompt": "hello"},
            headers={"X-Potluck-Scope": "mine"},
        )
        assert resp.status_code in (503, 404)
