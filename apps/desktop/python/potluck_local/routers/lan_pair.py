"""Local authenticated LAN pairing controls and active-session peer handshake routes."""

from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from potluck_local.services import lan_peers
from potluck_local.services.lan_peers import LanPairError, get_lan_pair_manager

router = APIRouter()
peer_router = APIRouter()


class StartPairRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, max_length=64)
    ttlSeconds: int = Field(default=lan_peers.PAIR_TTL_SECONDS, ge=30, le=600)
    port: int | None = Field(default=None, ge=1024, le=65535)


class JoinPairRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pin: str = Field(min_length=6, max_length=16)
    host: str | None = Field(default=None, max_length=128)
    port: int | None = Field(default=None, ge=1024, le=65535)
    name: str | None = Field(default=None, max_length=64)
    localPort: int | None = Field(default=None, ge=1024, le=65535)


class HelloRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sessionId: str | None = Field(default=None, max_length=32)


class CompleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sessionId: str = Field(min_length=16, max_length=32)
    clientPub: str = Field(min_length=66, max_length=130)
    clientProof: str = Field(min_length=64, max_length=64)
    nodeName: str | None = Field(default=None, max_length=64)
    peerPort: int = Field(ge=1024, le=65535)


def _effective_local_port(request: Request, override: int | None = None) -> int:
    if override is not None:
        return override
    control = getattr(request.app.state, "runtime_control", None)
    if control is not None and isinstance(getattr(control, "port", None), int):
        return control.port
    server = request.scope.get("server")
    if isinstance(server, (tuple, list)) and len(server) == 2 and isinstance(server[1], int) and server[1] >= 1024:
        return server[1]
    return int(os.environ.get("POTLUCK_PORT", "8321"))


@router.post("/pair/start")
async def start_pair(request: Request, body: StartPairRequest | None = None) -> dict[str, Any]:
    req = body or StartPairRequest()
    port = _effective_local_port(request, req.port)
    return await get_lan_pair_manager().start_session(
        port=port,
        node_name=req.name,
        ttl_seconds=req.ttlSeconds,
    )


@router.get("/pair/status")
async def pair_status() -> dict[str, Any]:
    return await get_lan_pair_manager().status()


@router.post("/pair/cancel")
async def cancel_pair() -> dict[str, Any]:
    return await get_lan_pair_manager().cancel_session()


@router.post("/pair/join")
async def join_pair(request: Request, body: JoinPairRequest) -> dict[str, Any]:
    local_port = _effective_local_port(request, body.localPort)
    return await get_lan_pair_manager().join_peer(
        pin=body.pin,
        local_port=local_port,
        host=body.host,
        port=body.port,
        node_name=body.name,
    )


@router.get("/peers")
async def list_lan_peers() -> dict[str, Any]:
    peers = lan_peers.list_peers()
    return {"schemaVersion": 1, "peers": peers}


@router.delete("/peers/{identifier}")
async def remove_lan_peer(identifier: str) -> dict[str, Any]:
    removed = lan_peers.remove_peer(identifier)
    if removed is None:
        raise HTTPException(status_code=404, detail="Paired LAN peer not found.")
    return {"removed": True, "peer": removed}


@peer_router.post("/hello")
async def peer_hello(request: Request, body: HelloRequest | None = None) -> dict[str, Any]:
    client_host = request.client.host if request.client else ""
    req = body or HelloRequest()
    return await get_lan_pair_manager().handle_hello(req.model_dump(exclude_none=True), client_host)


@peer_router.post("/complete")
async def peer_complete(request: Request, body: CompleteRequest) -> dict[str, Any]:
    client_host = request.client.host if request.client else ""
    return await get_lan_pair_manager().handle_complete(body.model_dump(), client_host)
