"""Authenticated local controls and narrow leased household transport."""
from uuid import UUID
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request, WebSocket
from pydantic import BaseModel, ConfigDict, Field, model_validator

from potluck_local.routers.models import LockedModel
from potluck_local.services.split_manager import get_split_manager, paired_host
from potluck_local.services.split_native import SplitError

router = APIRouter()
peer_router = APIRouter()


class SplitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    model: LockedModel | None = None
    modelId: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,199}$")
    peers: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(default_factory=list, max_length=3)
    context: int = Field(default=2048, ge=512, le=32768)
    autoFailover: bool = True

    @model_validator(mode="after")
    def _require_model_or_id(self) -> "SplitRequest":
        if self.model is None and not self.modelId:
            raise ValueError("Provide either model or modelId.")
        if self.model is not None and self.modelId is not None and self.model.id != self.modelId:
            raise ValueError("model.id must match modelId.")
        return self

    def model_spec(self) -> dict:
        if self.model is not None:
            return self.model.model_dump()
        return {"id": self.modelId}


class WorkerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool
    idleOnly: bool | None = None
    idleAfterSeconds: int | None = Field(default=None, ge=5, le=3600)
    cpuThresholdPercent: int | None = Field(default=None, ge=20, le=95)


class InstallEngineRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    backend: Literal["auto", "metal", "cuda", "vulkan", "cpu"] = "auto"
    force: bool = False


class LeaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    commit: str = Field(pattern=r"^[a-f0-9]{40}$")
    request_id: UUID


def token(request):
    auth = request.headers.get("authorization", "")
    return auth[7:] if auth.startswith("Bearer ") else ""


def _peer_identity(request: Request) -> tuple[str, bool]:
    state = getattr(request, "state", None)
    lan_peer = getattr(state, "lan_peer", None) if state is not None else None
    if isinstance(lan_peer, dict) and isinstance(lan_peer.get("peer_id"), str):
        return f"lan:{lan_peer['peer_id']}", True
    return (request.client.host if request.client else ""), False


@router.get("/status")
async def status():
    mgr = get_split_manager()
    if hasattr(mgr, "refresh_idle_guard"):
        await mgr.refresh_idle_guard()
    return {**mgr.status(), **({"capacity": await mgr.capacity()} if hasattr(mgr, "capacity") else {})}


@router.get("/workers")
async def workers():
    return await get_split_manager().discover_workers()


@router.post("/worker")
async def worker(body: WorkerRequest):
    return await get_split_manager().enable_worker(
        body.enabled,
        idle_only=body.idleOnly,
        idle_after_seconds=body.idleAfterSeconds,
        cpu_threshold_percent=body.cpuThresholdPercent,
    )


@router.post("/install-engine")
async def install_engine(body: InstallEngineRequest):
    return await get_split_manager().install_engine(body.backend, force=body.force)


@router.post("/plan")
async def plan(body: SplitRequest):
    return await get_split_manager().plan(body.model_spec(), body.peers, body.context)


@router.post("/start", status_code=202)
async def start(body: SplitRequest):
    mgr = get_split_manager()
    spec = body.model_spec()
    try:
        return await mgr.start(spec, body.peers, body.context, auto_failover=body.autoFailover)
    except TypeError:
        return await mgr.start(spec, body.peers, body.context)


@router.post("/stop")
async def stop():
    return await get_split_manager().stop()


@peer_router.get("/status")
async def peer_status(request: Request):
    owner, is_lan = _peer_identity(request)
    if not is_lan and (not request.client or not await paired_host(request.client.host)):
        raise HTTPException(403, "Only current owned mesh members can discover split workers.")
    mgr = get_split_manager()
    if hasattr(mgr, "refresh_idle_guard"):
        await mgr.refresh_idle_guard()
    try:
        value = mgr.status(peer_safe=True)
    except TypeError:
        value = mgr.status()
    if hasattr(mgr, "capacity"):
        value["capacity"] = await mgr.capacity()
    # Household peers discover capacity, never local model paths/session state.
    return {key: value[key] for key in ("protocol", "engine", "available", "idleGuard", "freeMemoryBytes", "totalMemoryBytes", "unifiedMemory", "linkType", "capacity")
            if key in value}


@peer_router.post("/lease")
async def acquire(body: LeaseRequest, request: Request):
    owner, is_lan = _peer_identity(request)
    mgr = get_split_manager()
    if hasattr(mgr, "capacity"):
        await mgr.capacity(fresh=True)
    return await mgr.acquire(owner, body.model_dump(mode="json"), lan_authenticated=is_lan)


@peer_router.post("/lease/renew")
async def renew(request: Request):
    owner, is_lan = _peer_identity(request)
    return await get_split_manager().renew(owner, token(request), lan_authenticated=is_lan)


@peer_router.delete("/lease")
async def release(request: Request):
    owner, _ = _peer_identity(request)
    return await get_split_manager().release(owner, token(request))


@peer_router.websocket("/tunnel")
async def tunnel(websocket: WebSocket):
    # HTTP middleware doesn't protect WebSockets. The manager checks live
    # membership, exact source address, lease secret, expiry and opt-in itself.
    try:
        await get_split_manager().worker_tunnel(websocket, token(websocket))
    except Exception:
        try:
            await websocket.close(code=1008)
        except Exception:
            pass
