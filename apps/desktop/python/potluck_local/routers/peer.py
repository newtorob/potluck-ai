"""Peer-facing endpoints for household and paired-LAN stateless inference dispatch.

The Python sidecar exposes a separate, **stateless** API surface for
requests coming from other machines you own (either paired directly on your LAN
via `potluck pair` or over the optional WireGuard mesh):

  - GET  /peer/capabilities      — hardware and loaded-model advertisement
  - POST /peer/chat/completions  — stateless inference dispatch

Conversation history and local management routes stay strictly on loopback.

Trust model:
  - Direct LAN peers (`potluck pair`): authenticated per request with
    HMAC-SHA256 (`X-Potluck-Peer-Auth`) + replay guard; `POST /peer/chat/completions`
    additionally enforces per-request AES-256-GCM encryption (`X-Potluck-Lan-Enc`)
    on both request bodies and streamed response frames.
  - Optional WireGuard mesh peers: source IP inside the household WireGuard CIDR
    (`100.64.0.0/10`), verified reachable in the local mesh sidecar roster, and
    accepted on this machine's own mesh address (`services/peer_trust.py`).

Privacy invariants enforced here:
  * No conversation persistence (no local history writes).
  * Request payloads and outputs stay strictly in memory for the lifetime of the call.

Path access control: see `app.py`'s `peer_access_middleware`. Anything that
isn't `/peer/*` or `/health` gets 403 from non-loopback callers.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import time
from contextlib import aclosing
from typing import Any, AsyncGenerator, Literal

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, ValidationError

from potluck_local.services import gateway_request, inference_errors, lan_peers
from potluck_local.services.hardware_detect import detect_hardware
from potluck_local.services.model_traits import traits_of_runtime
from potluck_local.services.runtime import get_runtime
from potluck_local.services.model_identity import ModelIdentityError, lock_headers
from potluck_local.services.settings_manager import get_settings

logger = logging.getLogger(__name__)
router = APIRouter()


# ---------------------------------------------------------------------------
# Capabilities probe
# ---------------------------------------------------------------------------
#
# Schema evolution policy: ADDITIVE ONLY. The requesting peer is responsible
# for handling missing optional fields gracefully (e.g. a household running
# mixed protocol versions during a rolling update). When adding a field,
# default it to None and document the protocol_version bump in the file
# header. Removing or renaming a field requires a major protocol bump and
# parallel-support window.


class PeerHardware(BaseModel):
    """Static hardware advertisement. Detected once on first access and
    cached (hardware doesn't change at runtime). Used by the requesting
    peer to score this machine for capability-aware routing."""

    platform: str | None = None  # 'darwin' | 'linux' | 'windows'
    arch: str | None = None  # 'arm64' | 'x86_64' | etc.
    cpu_cores_physical: int | None = None
    cpu_cores_logical: int | None = None
    ram_total_gb: float | None = None
    gpu_name: str | None = None
    gpu_vram_gb: float | None = None
    recommended_tier: str | None = None  # 'low' | 'mid' | 'high'


class PeerLoadedModel(BaseModel):
    """Information about the currently-loaded model. None when no model
    is loaded — `PeerCapabilities.loaded_model` (the bare slug) stays
    populated as the canonical 'is something loaded' check; this struct
    is the extended detail."""

    slug: str
    sha256: str | None = None
    context_size: int | None = None
    tokens_per_sec: float | None = None  # last measured benchmark speed, if run


class PeerInferenceLoad(BaseModel):
    """Live load signal. The requesting peer uses `busy` to deprioritise
    a peer that's already serving an inference, and `recent_completions`
    for tiebreaks in capability scoring."""

    busy: bool = False
    recent_completions: int | None = None  # last-N-minutes counter, optional


class PeerCapabilities(BaseModel):
    """What the local node can do for inbound household inference jobs.

    The frontend on a requesting machine reads this to decide whether
    to dispatch a job here. `available_for_inference` is true when:
      - contributor mode is on in settings
      - a model is currently loaded

    `loaded_model` is null when no model is loaded, otherwise the slug
    the runtime reports (matches `/models/{slug}/load` keys).

    Extended fields (protocol_version=2):
      - hardware: static hardware advertisement
      - loaded_model_detail: extended info about the loaded model
      - inference_load: live load signal (busy / recent_completions)

    Protocol_version=3 (Big Model Mode):
      - rpc_endpoint: where this peer's llama.cpp rpc-server listens
        (e.g. "100.64.0.6:50052"). Set when the peer is running rpc-server
        AND wants to contribute compute to household-wide Big Model Mode
        dispatches. The requesting orchestrator includes these endpoints
        in `rpc_servers` when calling its own /models/{slug}/load.
      - available_for_big_model: true when rpc_endpoint is advertised AND
        contributor mode is on. Distinct from available_for_inference
        which is about serving full inference locally.

    All extended fields are optional — older requesters parsing this
    payload should treat missing fields as None.
    """

    hostname: str
    loaded_model: str | None
    contributor_mode: bool
    available_for_inference: bool
    protocol_version: int = 4
    model_lock_version: int = 1
    # Batch v1 preserves native finish reasons so token-limit truncation cannot
    # be mistaken for a complete durable result. Older chat peers remain valid.
    batch_protocol_version: int = 1

    # Additive fields (protocol_version >= 2)
    hardware: PeerHardware | None = None
    loaded_model_detail: PeerLoadedModel | None = None
    inference_load: PeerInferenceLoad | None = None

    # Big Model Mode (protocol_version >= 3)
    rpc_endpoint: str | None = None
    available_for_big_model: bool = False

    # Pipeline-parallel stage worker (protocol_version >= 4): true when this node can
    # serve a layer-block stage (tail/mid) for an upstream head -- contributor mode on
    # AND torch is installed. The WAN-viable distributed path; sibling of big-model RPC.
    # If a stage is already running, POST /peer/pipeline/stage returns 409 (the head
    # checks GET /peer/pipeline/stage); kept out of this hot capability poll to avoid
    # importing the torch-heavy engine module.
    available_for_pipeline: bool = False

    # Link type (protocol_version >= 4): this node's primary network link, self-detected
    # ('wired' | 'wifi' | 'unknown'). Pipeline-parallel round-trips through every hop on
    # EVERY token, so a WiFi peer (esp. a USB adapter) hurts the per-token critical path
    # with both higher latency and jitter; the orchestrator uses this to prefer wired,
    # low-jitter peers. Detected once + cached; torch-free so it stays on this hot path.
    link_type: str | None = None

    # Whether the loaded model passed its answer check (services/acceptance.py).
    # None when nothing is loaded or the engine cannot say. Circle and pool
    # requests are refused when this is not true; household peers are served either way.
    answers_verified: bool | None = None

    # Whether this node's loaded model can take `tools` / `tool_choice` on
    # POST /peer/chat/completions (additive; older nodes omit it, and a requester
    # must read a missing value as false). A requester never sends tools to a node
    # that does not say true.
    supports_tools: bool = False

    # Tool-call markers this node's model can prove were sampled as the marker token
    # (additive; older nodes omit it, which a requester reads as none). A requester that
    # sees a marker here sends `potluck_tool_proof` and reads that marker only behind
    # the proof character in the reply text. See services/tool_markers.py.
    tool_markers: list[str] = []


# Cache the hardware detect — it shells out to system tools (lspci, system_profiler,
# GPUtil) on first call. Hardware doesn't change at runtime, so we re-detect once
# per process lifetime. None means "not yet detected"; an empty dict would mean
# "detected nothing useful" which is a legitimate state.
_hardware_cache: dict | None = None


async def _cached_hardware() -> dict:
    """Return hardware info, detecting on first call via a thread-pool executor.

    `detect_hardware()` may shell out to system_profiler / GPUtil which can
    block for several seconds.  Off-loading to run_in_executor ensures the
    uvicorn event loop stays unblocked on that cold path.  The result is
    cached in `_hardware_cache` so every subsequent call is a fast dict
    lookup — the executor is never entered again.
    """
    global _hardware_cache
    if _hardware_cache is None:
        loop = asyncio.get_running_loop()
        try:
            _hardware_cache = await loop.run_in_executor(None, detect_hardware)
        except Exception as exc:
            logger.warning("peer_hardware_detect_failed err=%s", type(exc).__name__)
            _hardware_cache = {}
    return _hardware_cache


@router.get("/capabilities", response_model=PeerCapabilities)
async def peer_capabilities() -> PeerCapabilities:
    runtime = get_runtime()
    settings = get_settings()

    loaded = runtime.current_model_id() if runtime.is_loaded() else None
    contributor_on = bool(settings.network.contributor_mode)

    # Build PeerHardware from the cached detect_hardware() result. Fields
    # default to None when detection failed or didn't fill them in.
    hw_raw = await _cached_hardware()
    hw = PeerHardware(
        platform=hw_raw.get("platform"),
        arch=hw_raw.get("arch"),
        cpu_cores_physical=hw_raw.get("cpu_cores_physical"),
        cpu_cores_logical=hw_raw.get("cpu_cores_logical"),
        ram_total_gb=hw_raw.get("ram_total_gb"),
        gpu_name=hw_raw.get("gpu_name"),
        gpu_vram_gb=hw_raw.get("gpu_vram_gb"),
        recommended_tier=hw_raw.get("recommended_tier"),
    )

    loaded_detail: PeerLoadedModel | None = None
    if loaded:
        bench = runtime.benchmarks().get(loaded)
        loaded_detail = PeerLoadedModel(
            slug=loaded,
            sha256=runtime.current_model_sha256(),
            context_size=runtime.loaded_n_ctx(),
            tokens_per_sec=(bench or {}).get("tokens_per_sec"),
        )

    # "busy" reflects whether a request is using the model or waiting for it.
    # The answer check's recorded checks run under the same lock after a load
    # and give way to a request, so they do not count (runtime.busy()).
    inference_load = PeerInferenceLoad(busy=runtime.busy())

    # Big Model Mode advertisement. The peer's rpc-server endpoint comes
    # from an env var the contributor setup script writes when it starts
    # rpc-server alongside the Python sidecar. Format: "mesh-ip:port"
    # (e.g. "100.64.0.6:50052"). Empty / unset = no rpc-server here.
    #
    # Why an env var instead of a setting: the rpc-server is a separate
    # process whose lifecycle is managed outside the Python sidecar; the
    # sidecar just advertises the fact that it's running. Future work
    # (potluck-parallel project) could bundle rpc-server with the sidecar
    # and manage it lifecycle-wise.
    rpc_endpoint = os.environ.get("POTLUCK_RPC_ENDPOINT", "").strip() or None
    available_for_big_model = bool(rpc_endpoint and contributor_on)

    from potluck_local.services.link_detect import detect_link_type
    link_type = detect_link_type()

    return PeerCapabilities(
        hostname=socket.gethostname(),
        loaded_model=loaded,
        contributor_mode=contributor_on,
        available_for_inference=contributor_on and loaded is not None,
        hardware=hw,
        loaded_model_detail=loaded_detail,
        inference_load=inference_load,
        rpc_endpoint=rpc_endpoint,
        available_for_big_model=available_for_big_model,
        available_for_pipeline=False,
        link_type=link_type,
        answers_verified=runtime.answers_verified() if loaded else None,
        supports_tools=bool(loaded and getattr(traits_of_runtime(runtime), "supports_tools", False)),
        tool_markers=_tool_markers(runtime) if loaded else [],
    )


def _tool_markers(runtime) -> list[str]:
    prove = getattr(runtime, "proves_tool_markers", None)
    try:
        return sorted(prove()) if callable(prove) else []
    except Exception:  # noqa: BLE001
        return []


# ---------------------------------------------------------------------------
# Stateless chat completions
# ---------------------------------------------------------------------------


class PeerChatMessage(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str
    # Only on tool conversations (see PeerChatRequest.tools).
    tool_calls: list[dict] | None = None
    tool_call_id: str | None = None
    name: str | None = None


class PeerChatRequest(BaseModel):
    """Same wire shape as the local ChatRequest, MINUS conversation_id
    (peer endpoints don't persist anything) and MINUS the model field's
    server-side coercion logic (peer either has the requested model or
    it doesn't — caller has to retry elsewhere)."""

    messages: list[PeerChatMessage]
    model: str | None = Field(default=None)
    potluck_model_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    potluck_batch: bool = Field(default=False, strict=True)
    stream: bool = Field(default=True)
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    max_tokens: int = Field(default=2048, ge=1, le=131072)
    stop: list[str] | None = None
    # Tool calls: the model sees `tools` through its chat template and its reply
    # text is streamed back as it is. The requesting machine reads the calls out
    # of that text. Only sent to a node whose /peer/capabilities says
    # supports_tools; anything else is refused here too.
    tools: list[dict] | None = None
    tool_choice: str | dict | None = None
    # Mark, in the reply text, the tool-call markers the model sampled as the marker
    # token (see PeerCapabilities.tool_markers). Only meaningful with `tools`.
    potluck_tool_proof: bool = Field(default=False, strict=True)
    # Per-request chat-template switches for native/split llama-server models.
    chat_template_kwargs: Any = None


@router.post("/chat/completions")
async def peer_chat_completions(raw_request: Request) -> object:
    """Stateless OpenAI-compatible chat completions for household peers.

    Direct LAN-paired peers (`potluck pair`) must encrypt both the request body
    and streamed response frames with per-request AES-256-GCM (`X-Potluck-Lan-Enc`).
    WireGuard mesh peers keep standard JSON/SSE over their WireGuard tunnel.
    """
    if isinstance(raw_request, PeerChatRequest):
        return await _execute_peer_chat_completions(raw_request)

    lan_peer = getattr(raw_request.state, "lan_peer", None)
    lan_cipher: lan_peers.LanHttpCipher | None = None
    raw_body = await raw_request.body()
    if isinstance(lan_peer, dict):
        enc_scheme = raw_request.headers.get(lan_peers.LAN_HTTP_ENC_HEADER)
        req_id = raw_request.headers.get(lan_peers.LAN_HTTP_REQ_ID_HEADER)
        if enc_scheme != lan_peers.LAN_HTTP_ENC_SCHEME or not req_id:
            raise HTTPException(
                status_code=403,
                detail="Direct LAN inference requires AES-256-GCM encryption.",
            )
        try:
            lan_cipher = lan_peers.LanHttpCipher(
                lan_peer["secret"], req_id, "/peer/chat/completions"
            )
            plaintext_body = lan_cipher.decrypt_request(raw_body)
        except lan_peers.LanPairError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from None
    else:
        plaintext_body = raw_body

    try:
        payload = json.loads(plaintext_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(status_code=422, detail="Invalid JSON request body.") from None
    try:
        request = PeerChatRequest.model_validate(payload)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from None

    return await _execute_peer_chat_completions(request, lan_cipher=lan_cipher)


async def _execute_peer_chat_completions(
    request: PeerChatRequest,
    *,
    lan_cipher: lan_peers.LanHttpCipher | None = None,
) -> object:
    """Execute a validated peer chat completion (optionally AES-256-GCM encrypted)."""
    runtime = get_runtime()

    if not runtime.is_loaded():
        raise HTTPException(
            status_code=503,
            detail="No model loaded on this peer. Load one via /models/{slug}/load first.",
        )

    if request.model is not None and request.model != runtime.current_model_id():
        raise HTTPException(
            status_code=409,
            detail=(
                f"Requested model '{request.model}' is not loaded on this peer "
                f"(loaded: '{runtime.current_model_id()}'). Caller should pick "
                f"another household peer or change the slug."
            ),
        )

    settings = get_settings()
    if not settings.network.contributor_mode:
        # Contributor mode off = explicit opt-out from serving inbound work.
        # Distinct from "no model loaded" — let the caller try another peer.
        raise HTTPException(
            status_code=503,
            detail="Peer is not in contributor mode (opted out of serving inbound jobs).",
        )

    digest = request.potluck_model_sha256
    if request.potluck_batch and (not digest or not request.stream):
        raise HTTPException(400, "Batch inference requires a model pin and streaming.")
    if digest:
        if not request.model:
            raise HTTPException(400, "A model ID is required with potluck_model_sha256.")
        try:
            runtime.assert_model_identity(request.model, digest)
        except ModelIdentityError as exc:
            raise HTTPException(409, str(exc)) from exc
    identity = {"expected_model": request.model or runtime.current_model_id(), "expected_sha256": digest}
    messages_for_runtime = [m.model_dump(exclude_none=True) for m in request.messages]
    tool_kwargs = _peer_tool_kwargs(request, runtime, messages_for_runtime)
    template_kwargs = _peer_template_kwargs(request)

    logger.info(
        "peer_chat_request model=%s message_count=%d stream=%s",
        runtime.current_model_id(),
        len(messages_for_runtime),
        request.stream,
    )

    served_model = runtime.current_model_id()

    # Pipeline and continuous-batch engines expose only the text stream today.
    # Keep that path usable for chat; the requester marks its inferred finish so
    # coding clients cannot mistake it for an explicitly completed generation.
    pipeline = getattr(runtime, "loaded_pipeline", lambda: None)()
    batching = getattr(runtime, "continuous_batch_active", lambda: False)()
    native_stream = request.potluck_batch or (request.stream and pipeline is None and not batching)
    if native_stream:
        async def completion_stream():
            try:
                source = runtime.stream_chat_raw(messages_for_runtime, temperature=request.temperature,
                                                 max_tokens=request.max_tokens, stop=request.stop,
                                                 **identity, **tool_kwargs, **template_kwargs)
                async with aclosing(source):
                    async for chunk in source:
                        if "__error__" in chunk:
                            event = {"error": inference_errors.other_machine_error(chunk.get("__category__"))}
                            yield f"data: {json.dumps(event)}\n\n"
                            return
                        # Native engines may put the private GGUF path in model.
                        # Peers receive only the advertised model identifier.
                        yield f"data: {json.dumps({**chunk, 'model': served_model})}\n\n"
                yield "data: [DONE]\n\n"
            except ModelIdentityError:
                yield 'data: {"error":{"message":"Model identity changed","category":"model_mismatch"}}\n\n'
            except Exception as exc:  # noqa: BLE001
                logger.warning("peer_stream_failed error=%s", type(exc).__name__)
                event = {"error": inference_errors.other_machine_error("inference_error")}
                yield f"data: {json.dumps(event)}\n\n"

        base_headers = {
            **lock_headers(digest),
            **({"X-Potluck-Batch-Protocol": "1"} if request.potluck_batch else {}),
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        }
        metered = _served_metering_stream(completion_stream(), served_model)
        if lan_cipher is not None:
            return StreamingResponse(
                lan_peers.encrypt_text_stream(metered, lan_cipher),
                media_type="application/octet-stream",
                headers={**base_headers, lan_peers.LAN_HTTP_ENC_HEADER: lan_peers.LAN_HTTP_ENC_SCHEME},
            )
        return StreamingResponse(metered, media_type="text/event-stream", headers=base_headers)

    if request.stream:
        upstream = runtime.stream_chat(
            messages=messages_for_runtime,
            temperature=request.temperature,
            max_tokens=request.max_tokens,
            stop=request.stop,
            **identity,
            **tool_kwargs,
            **template_kwargs,
        )
        # Pass through unmodified — no memory accumulation, no extraction. The
        # only thing recorded is a metadata-only usage COUNT (tokens + duration,
        # never content) for the local Usage dashboard's "served" side; the
        # serving node still remembers nothing about the request itself.
        base_headers = {
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            **lock_headers(digest),
        }
        metered = _served_metering_stream(upstream, served_model)
        if lan_cipher is not None:
            return StreamingResponse(
                lan_peers.encrypt_text_stream(metered, lan_cipher),
                media_type="application/octet-stream",
                headers={**base_headers, lan_peers.LAN_HTTP_ENC_HEADER: lan_peers.LAN_HTTP_ENC_SCHEME},
            )
        return StreamingResponse(
            metered,
            media_type="text/event-stream",
            headers=base_headers,
        )

    # Non-streaming path — collect the full response.
    started = time.monotonic()
    chunks: list[str] = []
    try:
        async for chunk in runtime.stream_chat(
            messages=messages_for_runtime,
            temperature=request.temperature,
            max_tokens=request.max_tokens,
            stop=request.stop,
            **identity,
            **tool_kwargs,
            **template_kwargs,
        ):
            chunks.append(_fixed_error_event(chunk))
    except ModelIdentityError as exc:
        raise HTTPException(409, str(exc)) from exc
    await _record_served(served_model, _count_content_chunks(chunks),
                         int((time.monotonic() - started) * 1000))
    # Same OpenAI-compatible non-streaming envelope the local chat
    # endpoint would emit. The runtime's chat() helper would do this
    # for us in a future refactor; for now we just stitch the stream.
    if lan_cipher is not None:
        encrypted = lan_cipher.encrypt_response_chunk(json.dumps({"raw_chunks": chunks}).encode("utf-8"))
        return Response(
            content=encrypted,
            media_type="application/octet-stream",
            headers={**lock_headers(digest), lan_peers.LAN_HTTP_ENC_HEADER: lan_peers.LAN_HTTP_ENC_SCHEME},
        )
    return JSONResponse({"raw_chunks": chunks}, headers=lock_headers(digest))


# Fixed text, chosen here and never built from the request or the model: it goes
# to another machine.
_TOOLS_REFUSED = "This machine's model does not support tool calls."
_TOOLS_BAD = "The tool request was not valid."
_TEMPLATE_BAD = "The chat template options were not valid."


def _peer_template_kwargs(request: PeerChatRequest) -> dict:
    if request.chat_template_kwargs is None:
        return {}
    try:
        clean = gateway_request.normalise_chat_template_kwargs(request.chat_template_kwargs)
    except gateway_request.RequestError:
        raise HTTPException(status_code=400, detail=_TEMPLATE_BAD) from None
    return {"chat_template_kwargs": clean} if clean else {}


def _peer_tool_kwargs(request: PeerChatRequest, runtime, messages: list[dict]) -> dict:
    """Check a tools request from another machine and return the runtime arguments.

    No tools and no tool messages: nothing changes. Otherwise this node must say
    it supports them, the request must pass the same checks the gateway applies,
    and a batch request cannot carry tools.
    """
    uses_tools = bool(request.tools) or gateway_request.has_tool_history(messages)
    if not uses_tools:
        return {}
    traits = traits_of_runtime(runtime)
    if not (traits and traits.supports_tools) or request.potluck_batch:
        raise HTTPException(status_code=400, detail=_TOOLS_REFUSED)
    try:
        messages[:] = [
            gateway_request.normalise_message(
                m["role"], m["content"], tool_calls_=m.get("tool_calls"),
                tool_call_id=m.get("tool_call_id"), name=m.get("name"),
            )
            for m in messages
        ]
        prepared = gateway_request.prepare(messages, request.tools, request.tool_choice)
    except gateway_request.RequestError:
        raise HTTPException(status_code=400, detail=_TOOLS_BAD) from None
    kwargs = prepared.runtime_kwargs()
    if kwargs and request.potluck_tool_proof:
        kwargs["tool_proof"] = True
    return kwargs


def _fixed_error_event(chunk: str) -> str:
    """Rewrite an error event so another machine gets fixed text chosen by category.

    The runtime's error events carry the engine's message for this machine's own
    user, and on Windows that can be a raw exception string. Whatever the event
    says, the peer receives `{"error": {"category", "message"}}` with the message
    taken from inference_errors by category alone. Chunks that are not top-level
    error events pass through untouched.
    """
    if not chunk.startswith("data: {") or '"error"' not in chunk:
        return chunk
    try:
        payload = json.loads(chunk[6:])
    except ValueError:
        return chunk
    if not isinstance(payload, dict) or "error" not in payload:
        return chunk
    err = payload["error"]
    # The runtime puts the category beside a string message; the batch path puts
    # it inside an object.
    category = err.get("category") if isinstance(err, dict) else payload.get("category")
    return f"data: {json.dumps({'error': inference_errors.other_machine_error(category)})}\n\n"


def _count_content_chunks(chunks: list[str]) -> int:
    """Output-token proxy: count non-empty SSE data chunks, ignoring the
    [DONE] sentinel. Coarse but metadata-only; good enough for usage stats."""
    return sum(1 for c in chunks if c and "[DONE]" not in c)


async def _record_served(model_slug: str, output_tokens: int, duration_ms: int) -> None:
    """Record a my_machines SERVED usage row (metadata only, no peer identity)."""
    try:
        from potluck_local.services.usage_store import record_usage_event
        await record_usage_event(
            direction="served",
            scope="my_machines",
            model_slug=model_slug,
            output_tokens=output_tokens,
            duration_ms=duration_ms,
            ok=True,
        )
    except Exception:
        logger.debug("usage_record_served_peer_failed", exc_info=True)


async def _served_metering_stream(
    upstream: AsyncGenerator[str, None],
    model_slug: str,
) -> AsyncGenerator[str, None]:
    """Yield each upstream SSE chunk unchanged while counting output tokens and
    wall-clock, then record one metadata-only 'served' usage row. No content is
    ever inspected or stored — only the count and duration."""
    started = time.monotonic()
    count = 0
    try:
        async with aclosing(upstream):
            async for chunk in upstream:
                if chunk and "[DONE]" not in chunk:
                    count += 1
                yield _fixed_error_event(chunk)
    except ModelIdentityError as exc:
        yield f'data: {json.dumps({"error": {"message": str(exc), "code": exc.category}})}\n\n'
        yield "data: [DONE]\n\n"
    finally:
        await _record_served(model_slug, count, int((time.monotonic() - started) * 1000))
