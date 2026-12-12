"""OpenAI-compatible gateway — let external tools use Potluck as a drop-in LLM.

Point any tool that speaks the OpenAI API (Cursor, Continue, aider, Open WebUI,
LiteLLM, the openai SDK) at  http://127.0.0.1:8321/v1  and it talks to this
machine's loaded model. This is the distribution on-ramp: fit existing tools
instead of requiring the native Potluck UI.

Endpoints:
  POST /v1/chat/completions  (streaming + non-streaming, native OpenAI shape)
  POST /v1/messages          (Anthropic Messages API, in routers/anthropic.py; it
                              shares this module's routing through plan_chat)
  POST /v1/completions       (legacy text-completion; routes the same as chat/completions)
  GET  /v1/models            (installed models)
  POST /v1/embeddings        (local embedding; no peer/pool routing)

Deliberately thin and clean: no memory injection or conversation persistence
(those are desktop-app features on /chat). A faithful OpenAI provider.

Chat completions also keep a thinking model's reasoning out of the answer text
(message.reasoning_content, delta.reasoning_content; opt out with
reasoning_format "none") and support function tools: tools, tool_choice,
assistant tool_calls and role "tool" messages. See services/gateway_reply.py,
services/tool_calls.py and services/reasoning_split.py for the rules.

A reply names the model id it was served under, never the model file's path. A prompt
that does not fit this machine's model is a 400 with the code context_length_exceeded,
and so is one that does not fit the model on another of the user's machines (without
the token counts, which that machine does not send). A whole reply from another
machine carries estimated token counts when that machine gave none, and
X-Potluck-Usage: estimated says so.

Auth: the app-level middleware gates /v1 with POTLUCK_GATEWAY_API_KEY (a separate
opt-in key for external tools), NOT the internal sidecar token. See app.py.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import dataclass, replace
from typing import Any, Literal

from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from potluck_local.services import (
    gateway_reply, gateway_request, gateway_routing, inference_errors, token_estimate,
)
from potluck_local.services.inference_errors import InferenceFailure
from potluck_local.services.model_traits import traits_of_runtime
from potluck_local.services.remote_stream import RemoteStreamError
from potluck_local.services.model_registry import list_models
from potluck_local.services.runtime import get_runtime
from potluck_local.services.model_identity import ModelIdentityError, lock_headers

logger = logging.getLogger(__name__)

router = APIRouter()

DEFAULT_MAX_TOKENS = 2048
DEFAULT_TEMPERATURE = 0.7


class GatewayMessage(BaseModel):
    role: str
    # A string, null, or a list of text parts. Checked in the handler so an image
    # part is a clear 400 and not a 422 about the type.
    content: str | list[Any] | None = ""
    tool_calls: list[Any] | None = None
    tool_call_id: str | None = None
    name: str | None = None


class ChatCompletionRequest(BaseModel):
    messages: list[GatewayMessage]
    model: str | None = None
    potluck_model_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    temperature: float = DEFAULT_TEMPERATURE
    max_tokens: int | None = None
    stream: bool = False
    stop: list[str] | str | None = None
    # Function tools, in OpenAI's shape. Checked in the handler (clear 400s).
    tools: list[Any] | None = None
    tool_choice: Any = None
    # llama.cpp's server calls this reasoning_format. "none" leaves the model's
    # <think> block in `content`, as the gateway did before. "auto" and "deepseek"
    # (and leaving it out) move the reasoning to `reasoning_content`.
    reasoning_format: Literal["auto", "deepseek", "none"] | None = None
    # Per-request chat-template switches for native/split llama-server models
    # (e.g. {"enable_thinking": false} on Qwen3.5/Qwen3.8). Checked in the handler.
    chat_template_kwargs: Any = None


def _normalise_stop(stop: list[str] | str | None) -> list[str] | None:
    if stop is None:
        return None
    return [stop] if isinstance(stop, str) else stop


@router.get("/models")
async def list_models_openai() -> dict:
    """OpenAI /v1/models: advertise installed models (by slug)."""
    runtime = get_runtime()
    created = int(time.time())
    data: list[dict] = []
    seen: set[str] = set()
    try:
        for m in list_models():
            if not m.get("installed"):
                continue
            slug = m.get("slug")
            if slug and slug not in seen:
                seen.add(slug)
                data.append({"id": slug, "object": "model", "created": created, "owned_by": "potluck"})
    except Exception:
        logger.exception("gateway_list_models_failed")
    # Always include the currently loaded model, even if the catalog lookup missed it.
    cur = runtime.current_model_id()
    if cur and cur not in seen:
        seen.add(cur)
        data.append({"id": cur, "object": "model", "created": created, "owned_by": "potluck"})
    # Household peers' loaded models, so a tool sees the whole mesh's models and
    # can pick one that lives on another machine.
    try:
        for slug, info in (await gateway_routing.household_model_map()).items():
            if slug not in seen:
                seen.add(slug)
                entry = {"id": slug, "object": "model", "created": created, "owned_by": "potluck-household"}
                if isinstance(info, dict) and isinstance(info.get("_capabilities"), dict):
                    entry["supports_tools"] = info["_capabilities"].get("supports_tools") is True
                data.append(entry)
    except Exception:
        logger.exception("gateway_household_models_failed")
    # Whether the model on this machine takes tools. Known only for the loaded one.
    traits = traits_of_runtime(runtime)
    if cur and traits is not None:
        for entry in data:
            if entry["id"] == cur and entry["owned_by"] == "potluck":
                entry["supports_tools"] = traits.supports_tools
    return {"object": "list", "data": data}


@router.get("/potluck/capabilities")
async def model_lock_capabilities() -> dict:
    # supports_tools is about the model loaded on this machine now.
    traits = traits_of_runtime(get_runtime())
    return {"model_lock_version": 1, "scopes": ["local", "mine"], "artifact_format": "gguf",
            "supports_tools": bool(traits and traits.supports_tools)}


async def _placed_peer(model: str | None, digest: str | None, scope: str):
    if scope not in ("", "mine"):
        return None
    from potluck_local.services.split_manager import get_split_manager
    from potluck_local.services.split_native import SplitError
    try:
        return await get_split_manager().selected_peer(model, digest)
    except SplitError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


async def _locked_route(runtime, model: str | None, digest: str, scope: str):
    if not model:
        raise HTTPException(400, "A model ID is required with potluck_model_sha256.")
    if scope not in ("local", "mine"):
        raise HTTPException(400, "Project model locks require explicit local or mine scope; circle/pool are not supported.")
    selected = await _placed_peer(model, digest, scope)
    if selected:
        return selected
    try:
        runtime.assert_model_identity(model, digest)
        return None
    except ModelIdentityError as exc:
        if scope == "mine":
            try:
                peer = await gateway_routing.peer_for_model(model, digest)
            except gateway_routing.HouseholdSilent as silent:
                raise HTTPException(503, str(silent)) from silent
            if peer:
                return peer
        raise HTTPException(409, str(exc)) from exc


class ReadinessRequest(BaseModel):
    model: str = Field(min_length=1, max_length=200)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    scope: Literal["local", "mine"] = "local"


@router.post("/potluck/readiness")
async def model_readiness(req: ReadinessRequest) -> dict:
    """Read-only route check using the same exact-artifact gate as inference.

    A snapshot, not a reservation: inference rechecks under admission. No prompt
    is sent and no model is loaded. Household details stay inside the router.
    """
    route = None
    try:
        peer = await _locked_route(get_runtime(), req.model, req.sha256, req.scope)
        route = "household" if peer else "local"
    except HTTPException as exc:
        # 409: the identity does not match. 503: a household machine did not answer.
        # Either way the route is not ready right now.
        if exc.status_code not in (409, 503):
            raise
    return {"schemaVersion": 1, "model_lock_version": 1, "ready": route is not None,
            "model": req.model, "scope": req.scope, "route": route}


def _refusal(exc: gateway_request.RequestError) -> HTTPException:
    return HTTPException(status_code=400, detail={"code": exc.code, "message": exc.message})


def model_not_found(model: str, silent: gateway_routing.HouseholdSilent | None) -> HTTPException:
    """The refusal for a model that is not here and not on a household machine: 404 when
    every reachable machine answered, 503 when one did not and the request can be retried."""
    if silent is not None:
        return HTTPException(status_code=503, detail=str(silent))
    return HTTPException(status_code=404, detail=f"model '{model}' is not loaded here or on a reachable household peer")


def context_overflow(failure: object) -> tuple[int, int] | None:
    """``(prompt tokens, context window)`` when ``failure`` is this machine's own model
    refusing a prompt that does not fit, else None. ``failure`` is the exception, or the
    ``__error__`` chunk the runtime streams. What another machine reports is never this."""
    if isinstance(failure, dict):
        failure = failure.get("__error__")
    elif isinstance(failure, RemoteStreamError):
        return None
    return inference_errors.prompt_overflow(failure)


def _context_length(found: tuple[int, int]) -> dict:
    tokens, window = found
    return {"code": "context_length_exceeded",
            "message": f"This model's maximum context length is {window} tokens. The prompt is {tokens} tokens."}


def _remote_context_length() -> dict:
    """The 400 detail for a prompt that does not fit the model on another machine. That
    machine sends a category and no numbers (see inference_errors), so there are none here."""
    return {"code": inference_errors.CONTEXT_LENGTH_EXCEEDED,
            "message": "The prompt is longer than the context window of the model on the machine that serves it."}


def _remote_too_long(failure: object) -> bool:
    """True when ``failure`` is another machine reporting that the prompt does not fit its model."""
    return isinstance(failure, RemoteStreamError) and failure.category == inference_errors.CONTEXT_LENGTH_EXCEEDED


def _stream_error(failure: object) -> dict:
    """The error object of a stream that failed after it began (the route sends it in a
    ``data:`` line, then ``[DONE]``). ``failure`` is the exception or the ``__error__`` chunk."""
    found = context_overflow(failure)
    if found is not None:
        detail = _context_length(found)
        return {"message": detail["message"], "type": "invalid_request_error", "code": detail["code"]}
    if _remote_too_long(failure):
        detail = _remote_context_length()
        return {"message": detail["message"], "type": "invalid_request_error", "code": detail["code"]}
    if isinstance(failure, dict):
        return {"message": failure["__error__"], "type": "inference_error",
                "code": failure.get("__category__", "inference_error")}
    return {"message": str(failure), "type": "inference_error", "code": getattr(failure, "category", "inference_error")}


def _tool_route_error(prepared: gateway_request.Prepared, runtime, peer: dict | None) -> HTTPException | None:
    """The 400 for a request that uses tools when the chosen route cannot serve them."""
    if not prepared.needs_tool_support:
        return None
    if peer:
        if (peer.get("_capabilities") or {}).get("supports_tools") is True:
            return None
        message = ("The household machine serving this model does not support tool calls. "
                   "Update Potluck on that machine, or use a model on this one.")
    else:
        traits = traits_of_runtime(runtime)
        if traits is not None and traits.supports_tools:
            return None
        message = ("The loaded model does not support tool calls: its chat template has no tool section. "
                   "Load a model that does, for example a Qwen model.")
    return HTTPException(status_code=400, detail={"code": "tools_not_supported", "message": message})


def _proven_markers(runtime, peer: dict | None) -> frozenset[str]:
    """The tool-call markers whose token the engine serving this reply can prove (see
    services/tool_markers.py). A household machine says so in its capabilities; a
    reply from the pool, or from an engine that does not say, proves nothing."""
    try:
        if peer is not None:
            return gateway_routing.listed_markers(peer.get("_capabilities") or {})
        prove = getattr(runtime, "proves_tool_markers", None)
        found = prove() if callable(prove) else frozenset()
        return frozenset(found) if isinstance(found, (set, frozenset)) else frozenset()
    except Exception:  # noqa: BLE001
        return frozenset()


def _shape_options(split_reasoning: bool, prepared: gateway_request.Prepared, runtime,
                   remote: bool, model: str | None, peer: dict | None = None,
                   chat_template_kwargs: dict[str, Any] | None = None) -> gateway_reply.ShapeOptions:
    """How to shape this reply. Reply text from another machine does not say whether
    its template opened the reasoning block; this machine's own template does. The
    reply names ``model`` as its model, never the model file's path."""
    starts: bool | None = None
    if chat_template_kwargs and chat_template_kwargs.get("enable_thinking") is False:
        # Caller explicitly disabled thinking in the chat template; the prompt did
        # not open a <think> block even when the model's default template does.
        starts = False
    elif not remote:
        traits = traits_of_runtime(runtime)
        starts = None if traits is None else traits.opens_reasoning
    offered = prepared.offered_names or None
    return gateway_reply.ShapeOptions(
        split_reasoning=split_reasoning,
        starts_in_reasoning=starts,
        offered=offered,
        model=model,
        proven=_proven_markers(runtime, peer) if offered and (peer is not None or not remote) else frozenset(),
    )


@dataclass(frozen=True)
class ChatJob:
    """One chat request after its own API's parsing. /v1/chat/completions and
    /v1/messages both hand one of these to plan_chat, so they share one routing path."""

    prepared: gateway_request.Prepared
    model: str | None
    temperature: float
    max_tokens: int | None
    stream: bool
    stop: list[str] | None = None
    split_reasoning: bool = True
    digest: str | None = None
    chat_template_kwargs: dict[str, Any] | None = None


@dataclass(frozen=True)
class ChatPlan:
    """Where a ChatJob goes, decided once: this machine or a household peer."""

    job: ChatJob
    runtime: Any
    local: str | None
    peer: dict | None
    served_model: str | None
    served_by: str
    options: gateway_reply.ShapeOptions
    max_tokens: int

    @property
    def messages(self) -> list[dict]:
        return self.job.prepared.messages

    @property
    def stop(self) -> list[str] | None:
        return self.job.stop

    @property
    def identity(self) -> dict:
        return {"expected_model": self.job.model or self.local, "expected_sha256": self.job.digest}

    @property
    def peer_identity(self) -> dict:
        return {"sha256": self.job.digest} if self.job.digest else {}

    @property
    def stop_kwargs(self) -> dict:
        return {"stop": self.stop} if self.stop else {}

    @property
    def template_kwargs(self) -> dict:
        return {"chat_template_kwargs": self.job.chat_template_kwargs} if self.job.chat_template_kwargs else {}

    @property
    def tool_kwargs(self) -> dict:
        kwargs = self.job.prepared.runtime_kwargs()  # empty unless the request offered tools
        if kwargs and self.options.proven:
            kwargs["tool_proof"] = True  # the engine marks the markers it saw sampled as the token
        return kwargs


async def plan_chat(job: ChatJob, x_potluck_scope: str | None, x_potluck_circle: str | None = None) -> ChatPlan:
    """Choose the route for ``job``. Raises HTTPException when no route can serve it.

    X-Potluck-Scope controls the routing tier for this single request:
      "local"  - this node only; 503 if no local model is loaded.
      "mine" / absent - local first, then household peer over WireGuard mesh.
    """
    prepared = job.prepared
    runtime = get_runtime()
    local = runtime.current_model_id() if runtime.is_loaded() else None

    scope = (x_potluck_scope or "").lower().strip()
    peer = None

    digest = job.digest
    if digest and (not job.model or scope not in ("local", "mine")):
        raise HTTPException(400, "Model locks require a model ID and explicit local or mine scope.")
    peer = await _placed_peer(job.model, digest, scope)
    if peer:
        pinned = peer["_placement_model"]
        job = replace(job, model=pinned["id"], digest=pinned["sha256"])
    elif digest:
        peer = await _locked_route(runtime, job.model, digest, scope)
    elif scope == "local":
        if local is None:
            raise HTTPException(
                status_code=503,
                detail="No local model loaded; load one or retry with X-Potluck-Scope: mine",
            )
        if job.model and job.model != local:
            raise HTTPException(409, "Requested model is not loaded locally. Load that model or use mine scope.")
    elif scope in ("circle", "pool"):
        raise HTTPException(
            status_code=400,
            detail="Only local and mine scopes are supported.",
        )
    else:
        if job.model and job.model != local:
            peer, silent = await gateway_routing.find_peer(job.model)
            if peer is None:
                raise model_not_found(job.model, silent)
        if peer is None and local is None:
            raise HTTPException(
                status_code=503,
                detail="No model loaded on this node, and no household peer matched.",
            )

    refusal = _tool_route_error(prepared, runtime, peer)
    if refusal is not None:
        raise refusal

    served_model = job.model if peer else local
    options = _shape_options(job.split_reasoning, prepared, runtime, remote=bool(peer), model=served_model,
                             peer=peer, chat_template_kwargs=job.chat_template_kwargs)
    served_by = "household" if peer else "local"

    logger.info(
        "gateway_chat served_by=%s model=%s messages=%d stream=%s tools=%d",
        served_by, served_model, len(prepared.messages), job.stream, len(prepared.tools or ()),
    )
    return ChatPlan(
        job=job, runtime=runtime, local=local, peer=peer, served_model=served_model,
        served_by=served_by, options=options, max_tokens=job.max_tokens or DEFAULT_MAX_TOKENS,
    )


@router.get("/potluck/context")
async def model_context(
    model: str = Query(min_length=1, max_length=200),
    scope: Literal["local", "mine"] = "local",
    potluck_model_sha256: str | None = Query(default=None, pattern=r"^[a-f0-9]{64}$"),
) -> dict:
    """Report the loaded window on the same owned-machine route a chat would use.

    This sends no prompt and does not run inference. The window is a snapshot:
    a reload or household failover can change it before a subsequent request.
    """
    prepared = gateway_request.prepare([], None, None)
    plan = await plan_chat(ChatJob(prepared, model, DEFAULT_TEMPERATURE, 1, False,
                                   digest=potluck_model_sha256), scope, None)
    if plan.peer is not None:
        detail = (plan.peer.get("_capabilities") or {}).get("loaded_model_detail") or {}
        window = detail.get("context_size") if isinstance(detail, dict) else None
    else:
        loaded_window = getattr(plan.runtime, "loaded_n_ctx", None)
        window = loaded_window() if callable(loaded_window) else None
    # Older engines may not advertise a loaded window. Do not replace unknown
    # evidence with a catalog maximum or expose a household machine's identity.
    if type(window) is not int or window <= 0:
        window = None
    return {"model": plan.served_model, "scope": scope, "context_window": window,
            "source": plan.served_by}


def shaped_chunks(plan: ChatPlan):
    """The reply to ``plan`` as OpenAI chat.completion.chunk dicts, with reasoning
    and tool calls shaped (services/gateway_reply.py). An async iterator.

    A failure on this machine's own model arrives as a chunk with an ``__error__``
    key. Failures on the other routes are raised.
    """
    job = plan.job
    if plan.peer:
        return gateway_reply.shape_stream(gateway_routing.stream_peer_openai(
            plan.peer, plan.messages, plan.served_model, job.temperature, plan.max_tokens,
            **plan.peer_identity, **plan.tool_kwargs, **plan.stop_kwargs, **plan.template_kwargs
        ), plan.options)
    return gateway_reply.shape_stream(plan.runtime.stream_chat_raw(
        plan.messages, temperature=job.temperature, max_tokens=plan.max_tokens, stop=plan.stop,
        **plan.identity, **plan.tool_kwargs, **plan.template_kwargs
    ), plan.options)


def _remote_failure(exc: RemoteStreamError) -> HTTPException:
    """The HTTP error for a reply another machine could not finish: a 502, except that
    a prompt which does not fit its model is the caller's to fix, so it is a 400."""
    if _remote_too_long(exc):
        return HTTPException(status_code=400, detail=_remote_context_length())
    return HTTPException(status_code=502, detail={"code": exc.category, "message": str(exc)})


def http_failure(exc: BaseException, plan: ChatPlan) -> HTTPException:
    """The HTTP error for an inference that failed before it produced a reply."""
    if isinstance(exc, ModelIdentityError):
        return HTTPException(409, str(exc))
    if isinstance(exc, InferenceFailure):
        # This machine's own GPU: the caller is this machine's user or agent.
        return HTTPException(status_code=503, detail={"code": exc.category, "message": exc.message})
    if isinstance(exc, RemoteStreamError):
        return _remote_failure(exc)
    found = context_overflow(exc)
    if found is not None:
        # The prompt does not fit this machine's model: the caller's request is at fault.
        return HTTPException(status_code=400, detail=_context_length(found))
    logger.error("gateway_chat_failed", exc_info=exc)
    return HTTPException(status_code=500, detail=f"inference failed: {type(exc).__name__}")


async def infer_chat(plan: ChatPlan) -> dict:
    """The whole reply to ``plan``, as a shaped OpenAI chat.completion. Records nothing.
    Raises HTTPException; the exception that caused it is its __cause__."""
    job = plan.job
    try:
        if plan.peer:
            result = await gateway_routing.complete_peer_openai(
                plan.peer, plan.messages, plan.served_model, job.temperature, plan.max_tokens,
                **plan.peer_identity, **plan.tool_kwargs, **plan.stop_kwargs, **plan.template_kwargs
            )
        else:
            result = await plan.runtime.chat(plan.messages, temperature=job.temperature,
                                             max_tokens=plan.max_tokens, **plan.identity,
                                             **plan.tool_kwargs, **plan.stop_kwargs, **plan.template_kwargs)
    except Exception as exc:  # noqa: BLE001
        raise http_failure(exc, plan) from exc
    return gateway_reply.shape_completion(result, plan.options)


async def record_reply(plan: ChatPlan, result: dict) -> None:
    """Record the usage row of a whole reply, from the token counts it carries."""
    usage = result.get("usage", {}) if isinstance(result, dict) else {}
    await record_usage(
        plan,
        input_tokens=int(usage.get("prompt_tokens", 0) or 0),
        output_tokens=int(usage.get("completion_tokens", 0) or 0),
    )


async def complete_chat(plan: ChatPlan) -> dict:
    """The whole reply to ``plan`` (see infer_chat), with the usage row recorded from
    the counts the engine gave."""
    result = await infer_chat(plan)
    await record_reply(plan, result)
    return result


@router.post("/chat/completions")
async def chat_completions_openai(
    req: ChatCompletionRequest,
    x_potluck_scope: str | None = Header(default=None),
    x_potluck_circle: str | None = Header(default=None),
):
    """OpenAI /v1/chat/completions. Serves the local model, or routes to a
    household peer (your own machine over the mesh) that has the requested model
    loaded. Routing is by model id: local first, then a reachable peer.

    X-Potluck-Scope controls the routing tier for this single request:
      "local"  - this node only; 503 if no local model is loaded.
      "mine"   - local first, then household peer; pool never used.
      absent / any other value - default: local -> household -> pool-if-enabled.
    """
    try:
        prepared = gateway_request.prepare(
            [gateway_request.normalise_message(m.role, m.content, tool_calls_=m.tool_calls,
                                               tool_call_id=m.tool_call_id, name=m.name)
             for m in req.messages],
            req.tools, req.tool_choice,
        )
        template_kwargs = gateway_request.normalise_chat_template_kwargs(req.chat_template_kwargs)
    except gateway_request.RequestError as exc:
        raise _refusal(exc) from exc

    digest = req.potluck_model_sha256
    plan = await plan_chat(
        ChatJob(prepared, req.model, req.temperature, req.max_tokens, req.stream,
                stop=_normalise_stop(req.stop), split_reasoning=req.reasoning_format != "none",
                digest=digest, chat_template_kwargs=template_kwargs),
        x_potluck_scope, x_potluck_circle,
    )

    if req.stream:
        async def event_stream():
            try:
                async for chunk in shaped_chunks(plan):
                    if isinstance(chunk, dict) and "__error__" in chunk:
                        yield f'data: {json.dumps({"error": _stream_error(chunk)})}\n\n'
                        break
                    yield f"data: {json.dumps(chunk)}\n\n"
                # Terminator on normal completion. Not in finally: a client
                # disconnect aclose()s this generator (GeneratorExit), and
                # yielding during that raises and can wedge the stream.
                yield "data: [DONE]\n\n"
            except Exception as exc:  # noqa: BLE001
                logger.exception("gateway_stream_failed")
                yield f'data: {json.dumps({"error": _stream_error(exc)})}\n\n'
                yield "data: [DONE]\n\n"

        return StreamingResponse(
            _metered_consumed(event_stream(), _canonical_scope(plan.served_by), plan.served_model),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                "Connection": "keep-alive", "X-Potluck-Served-By": plan.served_by, **lock_headers(digest),
            },
        )

    # Non-streaming. A reply from another machine carries no token counts: they are
    # estimated from text length, and the reply says so.
    result = await infer_chat(plan)
    estimated = gateway_reply.fill_usage(result, token_estimate.prompt_text(plan.messages, plan.job.prepared.tools))
    await record_reply(plan, result)
    return JSONResponse(result, headers={
        "X-Potluck-Served-By": plan.served_by, **lock_headers(digest),
        **({"X-Potluck-Usage": "estimated"} if estimated else {}),
    })


# ---------------------------------------------------------------------------
# POST /v1/completions  — OpenAI legacy text-completion
# ---------------------------------------------------------------------------

class CompletionRequest(BaseModel):
    model: str | None = None
    potluck_model_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    prompt: str | list[str] = ""
    temperature: float = 0.7
    max_tokens: int | None = None
    stream: bool = False
    stop: list[str] | str | None = None


def _prompt_to_message(prompt: str | list[str]) -> str:
    """Collapse a prompt (string or string[]) to a single string."""
    if isinstance(prompt, list):
        return "\n".join(prompt)
    return prompt


@router.post("/completions")
async def text_completions(
    req: CompletionRequest,
    x_potluck_scope: str | None = Header(default=None),
    x_potluck_circle: str | None = Header(default=None),
):
    """OpenAI legacy /v1/completions. Converts prompt → user message and reuses
    the same local→household→pool routing path as /v1/chat/completions. Returns
    an OpenAI text_completion envelope (object "text_completion", choices[].text).

    Honours X-Potluck-Scope with the same semantics as /v1/chat/completions.
    """
    runtime = get_runtime()
    local = runtime.current_model_id() if runtime.is_loaded() else None

    scope = (x_potluck_scope or "").lower().strip()
    peer = None

    digest = req.potluck_model_sha256
    if digest and (not req.model or scope not in ("local", "mine")):
        raise HTTPException(400, "Model locks require a model ID and explicit local or mine scope.")
    identity = {"expected_model": req.model or local, "expected_sha256": digest}
    peer_identity = {"sha256": digest} if digest else {}
    peer = await _placed_peer(req.model, digest, scope)
    if peer:
        pinned = peer["_placement_model"]
        req = req.model_copy(update={"model": pinned["id"], "potluck_model_sha256": pinned["sha256"]})
        peer_identity = {"sha256": pinned["sha256"]}
    elif digest:
        peer = await _locked_route(runtime, req.model, digest, scope)
    elif scope == "local":
        if local is None:
            raise HTTPException(
                status_code=503,
                detail="No local model loaded; load one or retry with X-Potluck-Scope: mine",
            )
        if req.model and req.model != local:
            raise HTTPException(409, "Requested model is not loaded locally. Load that model or use mine scope.")
    elif scope in ("circle", "pool"):
        raise HTTPException(status_code=400, detail="Only local and mine scopes are supported.")
    else:
        if req.model and req.model != local:
            peer, silent = await gateway_routing.find_peer(req.model)
            if peer is None:
                raise model_not_found(req.model, silent)
        if peer is None and local is None:
            raise HTTPException(
                status_code=503,
                detail="No model loaded on this node, and no household peer matched.",
            )

    prompt_text = _prompt_to_message(req.prompt)
    messages = [{"role": "user", "content": prompt_text}]
    max_tokens = req.max_tokens or DEFAULT_MAX_TOKENS
    stop = _normalise_stop(req.stop)
    stop_kwargs = {"stop": stop} if stop else {}
    served_model = req.model if peer else local
    served_by = "household" if peer else "local"

    cid = "cmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())

    logger.info(
        "gateway_completions served_by=%s model=%s stream=%s",
        served_by, served_model, req.stream,
    )

    if req.stream:
        async def event_stream():
            finish_reason = "stop"
            usage = None
            try:
                if peer:
                    source = gateway_routing.stream_peer_openai(
                        peer, messages, served_model, req.temperature, max_tokens, **peer_identity, **stop_kwargs
                    )
                else:
                    source = runtime.stream_chat_raw(
                        messages, temperature=req.temperature, max_tokens=max_tokens, stop=stop, **identity
                    )
                async for chunk in source:
                    if isinstance(chunk, dict) and "__error__" in chunk:
                        yield f'data: {json.dumps({"error": _stream_error(chunk)})}\n\n'
                        break
                    if chunk.get("choices") and chunk["choices"][0].get("finish_reason"):
                        finish_reason = chunk["choices"][0]["finish_reason"]
                    if chunk.get("usage") is not None:
                        usage = chunk["usage"]
                    try:
                        delta_text = chunk["choices"][0].get("delta", {}).get("content") or ""
                    except (KeyError, IndexError, AttributeError):
                        delta_text = ""
                    if delta_text:
                        delta_chunk = {
                            "id": cid,
                            "object": "text_completion",
                            "created": created,
                            "model": served_model,
                            "choices": [{
                                "text": delta_text,
                                "index": 0,
                                "finish_reason": None,
                            }],
                        }
                        yield f"data: {json.dumps(delta_chunk)}\n\n"
                finish_chunk = {
                    "id": cid, "object": "text_completion", "created": created,
                    "model": served_model,
                    "choices": [{"text": "", "index": 0, "finish_reason": finish_reason}],
                    **({"usage": usage} if usage is not None else {}),
                }
                yield f"data: {json.dumps(finish_chunk)}\n\n"
                yield "data: [DONE]\n\n"
            except Exception as exc:  # noqa: BLE001
                logger.exception("gateway_completions_stream_failed")
                yield f'data: {json.dumps({"error": _stream_error(exc)})}\n\n'
                yield "data: [DONE]\n\n"

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                "Connection": "keep-alive", "X-Potluck-Served-By": served_by, **lock_headers(digest),
            },
        )

    # Non-streaming.
    try:
        if peer:
            result = await gateway_routing.complete_peer_openai(
                peer, messages, served_model, req.temperature, max_tokens, **peer_identity, **stop_kwargs
            )
        else:
            result = await runtime.chat(messages, temperature=req.temperature, max_tokens=max_tokens, **identity)
            if isinstance(result, dict):
                result.setdefault("model", local)
    except ModelIdentityError as exc:
        raise HTTPException(409, str(exc)) from exc
    except InferenceFailure as exc:
        # This machine's own GPU: the caller is this machine's user or agent.
        raise HTTPException(status_code=503, detail={"code": exc.category, "message": exc.message}) from exc
    except RemoteStreamError as exc:
        raise _remote_failure(exc) from exc
    except Exception as exc:  # noqa: BLE001
        found = context_overflow(exc)
        if found is not None:
            raise HTTPException(status_code=400, detail=_context_length(found)) from exc
        logger.exception("gateway_completions_failed")
        raise HTTPException(status_code=500, detail=f"inference failed: {type(exc).__name__}")

    # Convert chat.completion → text_completion envelope.
    try:
        text = result["choices"][0].get("message", {}).get("content", "")
    except (KeyError, IndexError, AttributeError):
        text = ""
    try:
        usage = result.get("usage") or {}
        prompt_tokens = usage.get("prompt_tokens") or 0
        completion_tokens = usage.get("completion_tokens") or 0
    except Exception:
        prompt_tokens = 0
        completion_tokens = 0

    envelope = {
        "id": cid,
        "object": "text_completion",
        "created": created,
        "model": served_model,
        "choices": [{
            "text": text,
            "index": 0,
            "finish_reason": result["choices"][0].get("finish_reason", "stop"),
        }],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }
    return JSONResponse(envelope, headers={"X-Potluck-Served-By": served_by, **lock_headers(digest)})


# ---------------------------------------------------------------------------
# POST /v1/embeddings  — local embeddings (no peer/pool routing)
# ---------------------------------------------------------------------------

class EmbeddingRequest(BaseModel):
    model: str | None = None
    input: str | list[str] = ""
    # encoding_format is accepted but ignored (always float)
    encoding_format: str | None = None


@router.post("/embeddings")
async def embeddings_openai(req: EmbeddingRequest):
    """OpenAI /v1/embeddings — embeddings are not bundled in this build."""
    inputs: list[str] = [req.input] if isinstance(req.input, str) else list(req.input)
    if not inputs:
        raise HTTPException(status_code=400, detail="input must be a non-empty string or list")
    raise HTTPException(status_code=501, detail="Embeddings are not bundled in this build.")


# ---------------------------------------------------------------------------
# Usage dashboard recording (metadata only; never content)
# ---------------------------------------------------------------------------
#
# The gateway is the external-tool consumed path (coding agents hitting the
# OpenAI-compatible API). We record one usage row per completed request with
# token counts + latency + scope, never prompt/response text.


def _canonical_scope(served_by: str) -> str:
    """Map the gateway's served_by string to a canonical dashboard scope."""
    s = (served_by or "").lower()
    if s == "household" or s.startswith("peer:"):
        return "my_machines"
    if s in ("pool", "circle"):
        return s
    return "local"


async def _record_consumed(
    scope: str,
    model_slug: str,
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    ttft_ms: int | None = None,
    duration_ms: int | None = None,
    ok: bool = True,
) -> None:
    try:
        from potluck_local.services.usage_store import record_usage_event
        await record_usage_event(
            direction="consumed",
            scope=scope,
            model_slug=model_slug,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            ttft_ms=ttft_ms,
            duration_ms=duration_ms,
            ok=ok,
        )
    except Exception:
        logger.debug("usage_record_consumed_gateway_failed", exc_info=True)


async def record_usage(plan: ChatPlan, **fields: Any) -> None:
    """Record one consumed usage row for a request served by ``plan``. For the
    routers that share plan_chat; the fields are those of _record_consumed."""
    await _record_consumed(_canonical_scope(plan.served_by), plan.served_model, **fields)


async def _metered_consumed(gen, scope: str, model_slug: str):
    """Wrap the SSE generator to count output tokens + first-token latency +
    duration, then record one consumed usage row. Content is never inspected:
    a data chunk that is not the [DONE] sentinel and carries no error counts as
    one output token. Records in finally so a client disconnect still lands."""
    started = time.monotonic()
    first_ms: int | None = None
    count = 0
    ok = True
    try:
        async for chunk in gen:
            if isinstance(chunk, str) and chunk.startswith("data: ") and "[DONE]" not in chunk:
                if '"error"' in chunk:
                    ok = False
                else:
                    if first_ms is None:
                        first_ms = int((time.monotonic() - started) * 1000)
                    count += 1
            yield chunk
    finally:
        await _record_consumed(
            scope, model_slug,
            output_tokens=count,
            ttft_ms=first_ms,
            duration_ms=int((time.monotonic() - started) * 1000),
            ok=ok,
        )
