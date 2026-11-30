"""Prod-auth-posture guardrail for frontend-direct WireGuard mesh routes."""
from __future__ import annotations

import hashlib
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import text

from coordinator.app import create_app
from coordinator.middleware.auth import require_coordinator_token
from coordinator.routers import mesh

_COORDINATOR_TOKEN = "s3cret-prod-coordinator-token-checked-under-test"

FRONTEND_DIRECT_ROUTES: list[tuple[str, str]] = [
    ("POST", "/mesh/households"),
    ("POST", "/mesh/pairing-tokens"),
]


def test_no_frontend_direct_route_carries_token_gate() -> None:
    app = create_app()
    routes_by_key: dict[tuple[str, str], APIRoute] = {}
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        for method in route.methods:
            routes_by_key[(method, route.path_format)] = route

    missing: list[tuple[str, str]] = []
    offenders: list[tuple[str, str]] = []
    for method, path in FRONTEND_DIRECT_ROUTES:
        route = routes_by_key.get((method, path))
        if route is None:
            missing.append((method, path))
            continue
        deps = {dep.call for dep in route.dependant.dependencies}
        if require_coordinator_token in deps:
            offenders.append((method, path))

    assert not missing, f"FRONTEND_DIRECT_ROUTES missing routes: {missing}"
    assert not offenders, f"Frontend-direct routes wrongly require coordinator token: {offenders}"


def _make_app() -> FastAPI:
    from coordinator.db.database import close_db, init_db

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await init_db()
        try:
            yield
        finally:
            await close_db()

    app = FastAPI(lifespan=lifespan)
    app.include_router(mesh.router)
    return app


async def _seed_member_and_session(member_id: uuid.UUID, raw_token: str) -> None:
    from coordinator.db.database import get_session_factory

    factory = get_session_factory()
    async with factory() as db:
        async with db.begin():
            await db.execute(
                text("INSERT INTO members (id, email) VALUES (:id, :email)"),
                {"id": member_id, "email": f"prod-posture-{uuid.uuid4().hex}@test.local"},
            )
            await db.execute(
                text(
                    "INSERT INTO sessions (member_id, token_hash, expires_at) "
                    "VALUES (:m, :h, :e)"
                ),
                {
                    "m": member_id,
                    "h": hashlib.sha256(raw_token.encode()).hexdigest(),
                    "e": datetime.now(timezone.utc) + timedelta(hours=1),
                },
            )


async def _cleanup_member(member_id: uuid.UUID) -> None:
    from coordinator.db.database import get_session_factory

    factory = get_session_factory()
    async with factory() as db:
        async with db.begin():
            await db.execute(text("DELETE FROM sessions WHERE member_id = :m"), {"m": member_id})
            await db.execute(text("DELETE FROM households WHERE owner_member_id = :m"), {"m": member_id})
            await db.execute(text("DELETE FROM members WHERE id = :m"), {"m": member_id})


@pytest.fixture()
def prod_posture_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POTLUCK_COORDINATOR_TOKEN", _COORDINATOR_TOKEN)
    monkeypatch.setenv("POTLUCK_SESSION_AUTH_ENABLED", "1")


def test_frontend_direct_routes_succeed_session_only(prod_posture_env: None) -> None:
    app = _make_app()
    member_id = uuid.uuid4()
    raw_token = f"tok-{uuid.uuid4().hex}"

    with TestClient(app, raise_server_exceptions=False) as client:
        client.portal.call(_seed_member_and_session, member_id, raw_token)
        client.cookies.set("potluck_session", raw_token)
        try:
            resp = client.post("/mesh/households", json={"name": "Prod Posture Casa"})
            assert resp.status_code == 201
            resp = client.post("/mesh/pairing-tokens")
            assert resp.status_code == 201
        finally:
            client.portal.call(_cleanup_member, member_id)


def test_frontend_direct_routes_401_without_session(prod_posture_env: None) -> None:
    app = _make_app()
    calls: list[tuple[str, str, dict]] = [
        ("POST", "/mesh/households", {"json": {"name": "x"}}),
        ("POST", "/mesh/pairing-tokens", {}),
    ]
    with TestClient(app, raise_server_exceptions=False) as client:
        for method, path, kwargs in calls:
            resp = client.request(method, path, **kwargs)
            assert resp.status_code == 401
