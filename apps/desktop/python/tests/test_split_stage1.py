"""Stage 1 mixed-GPU splitting improvements: b12830 pin, VRAM leak fix,
chat_template_kwargs forwarding, rpc-server -c disk cache, WS keepalive,
hash-verified upstream engine installer, and physics-aware topology planner.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tarfile
from types import ModuleType, SimpleNamespace
from uuid import uuid4
import zipfile

import httpx
import pytest
from pydantic import ValidationError

from potluck_local.routers import gateway as gw, peer as peer_router, split as split_router
from potluck_local.services import (
    embeddings,
    gateway_request,
    gateway_routing,
    split_engine_install as sei,
    split_manager as sm,
    split_native as sn,
    split_topology as st,
)
from potluck_local.services.model_lifecycle import ModelLifecycle
from potluck_local.services.model_traits import TemplateTraits
from potluck_local.services.runtime import LLMRuntime
from potluck_local.services.settings_manager import PotluckSettings


# ---------------------------------------------------------------------------
# 1. b12830 Pin & RPC 10.0.2
# ---------------------------------------------------------------------------


def test_split_engine_pin_matches_b12830_and_rpc_10():
    assert sn.PIN["release"] == "b12830"
    assert sn.PIN["rpcProtocol"] == "10.0.2"
    assert sn.PIN["commit"] == "f16e79da8921a6ad8e6499a68b27d109c5716a0a"
    assert sn.PIN["commit"] == sei.RELEASE_COMMIT


# ---------------------------------------------------------------------------
# 2. Embeddings CPU default & CUDA cache flush without importing torch
# ---------------------------------------------------------------------------


def test_embeddings_default_to_cpu_and_honor_env_override(monkeypatch):
    seen = []

    class FakeST:
        def __init__(self, model_name, device=None):
            seen.append((model_name, device))

    fake_mod = ModuleType("sentence_transformers")
    fake_mod.SentenceTransformer = FakeST
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake_mod)
    monkeypatch.delenv("POTLUCK_EMBED_DEVICE", raising=False)

    svc = embeddings.EmbeddingService()
    svc._load_model_sync()
    assert seen[-1] == (svc.MODEL_NAME, "cpu")

    monkeypatch.setenv("POTLUCK_EMBED_DEVICE", "cuda")
    svc._load_model_sync()
    assert seen[-1] == (svc.MODEL_NAME, "cuda")


def test_runtime_release_flushes_cuda_cache_only_if_torch_already_loaded(monkeypatch):
    rt = LLMRuntime()
    closed = []
    rt._model = SimpleNamespace(close=lambda: closed.append(True))
    rt._model_id = "tiny"

    # Without torch in sys.modules: must not import torch.
    monkeypatch.delitem(sys.modules, "torch", raising=False)
    rt.unload_model()
    assert closed == [True]
    assert "torch" not in sys.modules

    # With torch already loaded: calls cuda.empty_cache().
    emptied = []
    fake_torch = ModuleType("torch")
    fake_torch.cuda = SimpleNamespace(is_available=lambda: True, empty_cache=lambda: emptied.append(True))
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    rt._model = SimpleNamespace(close=lambda: None)
    rt._model_id = "tiny"
    rt.unload_model()
    assert emptied == [True]


# ---------------------------------------------------------------------------
# 3. chat_template_kwargs validation, forwarding, and thinking-disabled shaping
# ---------------------------------------------------------------------------


def test_normalise_chat_template_kwargs_accepts_scalars_and_rejects_bad_inputs():
    assert gateway_request.normalise_chat_template_kwargs(None) is None
    assert gateway_request.normalise_chat_template_kwargs({}) is None
    assert gateway_request.normalise_chat_template_kwargs({"enable_thinking": False, "effort": "low", "budget": 0}) == {
        "enable_thinking": False, "effort": "low", "budget": 0,
    }
    for bad in [
        "nope",
        ["enable_thinking"],
        {"nested": {"a": 1}},
        {"bad key!": True},
        {"nan": float("nan")},
        {"long": "x" * 600},
        {f"k{i}": i for i in range(20)},
    ]:
        with pytest.raises(gateway_request.RequestError) as exc:
            gateway_request.normalise_chat_template_kwargs(bad)
        assert exc.value.code == "invalid_chat_template_kwargs"


def test_runtime_forwards_chat_template_kwargs_only_to_native_models():
    native_calls = []
    legacy_calls = []

    class NativeModel:
        managed_split = True
        closed = False

        def create_chat_completion(self, **kwargs):
            native_calls.append(kwargs)
            if kwargs.get("stream"):
                return iter([
                    {"choices": [{"delta": {"content": "ok"}, "finish_reason": None}]},
                    {"choices": [{"delta": {}, "finish_reason": "stop"}]},
                ])
            return {"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}

    class LegacyModel:
        def create_chat_completion(self, **kwargs):
            assert "chat_template_kwargs" not in kwargs
            legacy_calls.append(kwargs)
            if kwargs.get("stream"):
                return iter([
                    {"choices": [{"delta": {"content": "ok"}, "finish_reason": None}]},
                    {"choices": [{"delta": {}, "finish_reason": "stop"}]},
                ])
            return {"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}

    async def run():
        rt = LLMRuntime()
        rt._model = NativeModel()
        rt._model_id = "qwen3.5"
        await rt.chat([{"role": "user", "content": "hi"}], chat_template_kwargs={"enable_thinking": False})
        _ = [c async for c in rt.stream_chat_raw([{"role": "user", "content": "hi"}], chat_template_kwargs={"enable_thinking": False})]
        assert native_calls[0]["chat_template_kwargs"] == {"enable_thinking": False}
        assert native_calls[1]["chat_template_kwargs"] == {"enable_thinking": False}

        rt._model = LegacyModel()
        await rt.chat([{"role": "user", "content": "hi"}], chat_template_kwargs={"enable_thinking": False})
        _ = [c async for c in rt.stream_chat_raw([{"role": "user", "content": "hi"}], chat_template_kwargs={"enable_thinking": False})]
        assert len(legacy_calls) == 2

    asyncio.run(run())


def test_gateway_enable_thinking_false_keeps_answer_in_content_and_forwards_to_runtime(monkeypatch):
    seen = []

    class NativeRuntime:
        def is_loaded(self):
            return True

        def current_model_id(self):
            return "qwen3.5"

        def template_traits(self):
            return TemplateTraits(supports_tools=True, opens_reasoning=True, thinks=True)

        async def chat(self, messages, **kwargs):
            seen.append(kwargs)
            return {
                "id": "c1", "object": "chat.completion", "model": "qwen3.5",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "Direct answer."}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
            }

    monkeypatch.setattr(gw, "get_runtime", lambda: NativeRuntime())
    monkeypatch.setattr(gw, "record_usage", lambda *a, **kw: asyncio.sleep(0))

    req = gw.ChatCompletionRequest(
        messages=[gw.GatewayMessage(role="user", content="hello")],
        model="qwen3.5",
        chat_template_kwargs={"enable_thinking": False},
    )
    resp = asyncio.run(gw.chat_completions_openai(req, x_potluck_scope="local", x_potluck_circle=None))
    payload = json.loads(resp.body)
    assert seen[0]["chat_template_kwargs"] == {"enable_thinking": False}
    # Even though template opens_reasoning=True by default, enable_thinking=False
    # keeps the answer in content instead of trapping it in reasoning_content.
    msg = payload["choices"][0]["message"]
    assert msg["content"] == "Direct answer."
    assert "reasoning_content" not in msg


def test_peer_route_forwards_and_validates_chat_template_kwargs(monkeypatch):
    captured = []

    class FakeRuntime:
        def is_loaded(self):
            return True

        def current_model_id(self):
            return "qwen3.5"

        async def stream_chat_raw(self, messages, **kwargs):
            captured.append(kwargs)
            yield {"choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}]}

    settings = PotluckSettings()
    settings.network.contributor_mode = True
    monkeypatch.setattr(peer_router, "get_runtime", lambda: FakeRuntime())
    monkeypatch.setattr(peer_router, "get_settings", lambda: settings)

    async def run():
        req = peer_router.PeerChatRequest(
            messages=[peer_router.PeerChatMessage(role="user", content="hi")],
            model="qwen3.5",
            stream=True,
            chat_template_kwargs={"enable_thinking": False},
        )
        resp = await peer_router.peer_chat_completions(req)
        body = [chunk async for chunk in resp.body_iterator]
        assert body and captured[0]["chat_template_kwargs"] == {"enable_thinking": False}

        bad = peer_router.PeerChatRequest(
            messages=[peer_router.PeerChatMessage(role="user", content="hi")],
            model="qwen3.5",
            chat_template_kwargs={"nested": {"a": 1}},
        )
        with pytest.raises(peer_router.HTTPException) as exc:
            await peer_router.peer_chat_completions(bad)
        assert exc.value.status_code == 400
        assert exc.value.detail == peer_router._TEMPLATE_BAD

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 4. Worker RPC -c local weight cache + WS keepalive hardening
# ---------------------------------------------------------------------------


def test_worker_acquire_enables_rpc_disk_cache_by_default_and_can_disable(monkeypatch, tmp_path):
    spawned = []

    class RecordingProcess:
        def __init__(self, args, *, env=None):
            spawned.append((args, env))
            self.closed = False
            self.process = SimpleNamespace(poll=lambda: None)
            self.placement = []

        def heartbeat(self):
            pass

        def close(self):
            self.closed = True

    settings = PotluckSettings()
    settings.ui[sm.WORKER_KEY] = "true"
    runtime = LLMRuntime()
    manager = sm.SplitManager()

    async def roster():
        return [{"mesh_ip": "100.64.1.2", "node_name": "worker"}]

    monkeypatch.setenv("POTLUCK_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("POTLUCK_SPLIT_WORKER_CACHE", raising=False)
    monkeypatch.setattr(sm, "get_settings", lambda: settings)
    monkeypatch.setattr(sm, "get_runtime", lambda: runtime)
    monkeypatch.setattr(sm, "get_model_lifecycle", lambda: ModelLifecycle())
    monkeypatch.setattr(sm, "household_peers", roster)
    monkeypatch.setattr(sm, "engine_bundle", lambda: (tmp_path, {**sn.PIN, "backend": "cpu"}))
    monkeypatch.setattr(sm, "NativeProcess", RecordingProcess)
    monkeypatch.setattr(sm.psutil, "virtual_memory", lambda: SimpleNamespace(available=16 * 1024 ** 3))

    async def run():
        await manager.acquire("100.64.1.2", {"commit": sn.PIN["commit"], "request_id": str(uuid4())})
        args, env = spawned[-1]
        assert "-c" in args
        assert env == {"LLAMA_CACHE": str(tmp_path / "split-cache")}
        assert (tmp_path / "split-cache").is_dir()
        await manager.close()

        monkeypatch.setenv("POTLUCK_SPLIT_WORKER_CACHE", "0")
        manager2 = sm.SplitManager()
        await manager2.acquire("100.64.1.2", {"commit": sn.PIN["commit"], "request_id": str(uuid4())})
        args2, env2 = spawned[-1]
        assert "-c" not in args2 and env2 is None
        await manager2.close()

    asyncio.run(run())


def test_ws_keepalive_constants_are_hardened():
    assert sm.WS_OPEN_TIMEOUT >= 15
    assert sm.WS_PING_INTERVAL >= 15
    assert sm.WS_PING_TIMEOUT >= 30
    assert sm.WS_MAX_FRAME_BYTES == 1048576
    assert sm.WS_READ_CHUNK_BYTES == 262144


# ---------------------------------------------------------------------------
# 5. Hash-verified official b12830 engine installer & engine_bundle fallback
# ---------------------------------------------------------------------------


def test_resolve_release_covers_windows_macos_linux_and_rejects_unsupported():
    assert sei.resolve_release("auto", system="Windows", machine="AMD64")[0] == "vulkan"
    b_win_cuda, a_win_cuda = sei.resolve_release("cuda", system="Windows", machine="x86_64")
    assert b_win_cuda == "cuda" and len(a_win_cuda) == 2
    assert sei.resolve_release("cpu", system="Windows", machine="AMD64")[0] == "cpu"
    assert sei.resolve_release("auto", system="Darwin", machine="arm64")[0] == "metal"
    assert sei.resolve_release("auto", system="Linux", machine="x86_64", nvidia_present=True)[0] == "cuda"
    assert sei.resolve_release("auto", system="Linux", machine="x86_64", nvidia_present=False)[0] == "vulkan"

    with pytest.raises(sn.SplitError) as exc:
        sei.resolve_release("metal", system="Linux", machine="x86_64")
    assert exc.value.code == "split_engine_install_unsupported"


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _make_targz_bytes(entries: dict[str, bytes], symlinks: dict[str, str] | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        for name, target in (symlinks or {}).items():
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tf.addfile(info)
    return buf.getvalue()


def test_install_pinned_engine_verifies_hash_extracts_windows_zip_and_resolves_bundle(monkeypatch, tmp_path):
    zip_data = _make_zip_bytes({
        "llama-server.exe": b"LS",
        "ggml-rpc-server.exe": b"RPC",
        "ggml-vulkan.dll": b"VULKAN",
        "LICENSE": b"MIT",
        "llama-cli.exe": b"SKIP",
    })
    digest = hashlib.sha256(zip_data).hexdigest()
    asset = sei.ReleaseAsset("llama-b12830-bin-win-vulkan-x64.zip", digest, "zip")
    monkeypatch.setitem(sei.PINNED_RELEASES, ("windows", "x64", "vulkan"), (asset,))
    monkeypatch.setenv("POTLUCK_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("POTLUCK_SPLIT_ENGINE_DIR", raising=False)

    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=zip_data))
    result = sei.install_pinned_engine(
        "auto",
        system="Windows",
        machine="AMD64",
        client_factory=lambda: httpx.Client(transport=transport),
    )
    assert result["status"] == "installed"
    assert result["backend"] == "vulkan"
    assert result["release"] == "b12830"
    dest = tmp_path / "split-engine"
    assert (dest / "llama-server.exe").read_bytes() == b"LS"
    assert (dest / "rpc-server.exe").read_bytes() == b"RPC"
    assert (dest / "ggml-vulkan.dll").read_bytes() == b"VULKAN"
    assert not (dest / "llama-cli.exe").exists()

    # Second call is idempotent without downloading.
    def fail_client():
        raise AssertionError("Should not download when already installed")

    again = sei.install_pinned_engine("auto", system="Windows", machine="AMD64", client_factory=fail_client)
    assert again["status"] == "already_installed"

    # engine_bundle() resolves ~/.potluck/split-engine when packaged bundle is absent.
    monkeypatch.setattr(sys, "platform", "win32")
    root, manifest = sn.engine_bundle()
    assert root == dest and manifest["backend"] == "vulkan" and manifest["commit"] == sn.PIN["commit"]


def test_install_pinned_engine_extracts_linux_targz_and_safe_so_symlinks(monkeypatch, tmp_path):
    tgz = _make_targz_bytes(
        {
            "llama-b12830/llama-server": b"ELF_LS",
            "llama-b12830/ggml-rpc-server": b"ELF_RPC",
            "llama-b12830/libllama.so.0": b"SO",
            "llama-b12830/LICENSE": b"MIT",
        },
        symlinks={"llama-b12830/libllama.so": "libllama.so.0"},
    )
    digest = hashlib.sha256(tgz).hexdigest()
    asset = sei.ReleaseAsset("llama-b12830-bin-ubuntu-vulkan-x64.tar.gz", digest, "tar.gz")
    monkeypatch.setitem(sei.PINNED_RELEASES, ("linux", "x64", "vulkan"), (asset,))

    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=tgz))
    dest = tmp_path / "engine"
    result = sei.install_pinned_engine(
        "vulkan",
        target_dir=dest,
        system="Linux",
        machine="x86_64",
        client_factory=lambda: httpx.Client(transport=transport),
    )
    assert result["status"] == "installed"
    assert (dest / "rpc-server").read_bytes() == b"ELF_RPC"
    assert (dest / "libllama.so").is_symlink() and os.readlink(dest / "libllama.so") == "libllama.so.0"


def test_install_pinned_engine_rejects_bad_hash_and_path_traversal(monkeypatch, tmp_path):
    # 1. Hash mismatch fails closed before extraction.
    bad_zip = _make_zip_bytes({"llama-server.exe": b"tampered"})
    asset = sei.ReleaseAsset("llama-b12830-bin-win-vulkan-x64.zip", "0" * 64, "zip")
    monkeypatch.setitem(sei.PINNED_RELEASES, ("windows", "x64", "vulkan"), (asset,))
    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=bad_zip))
    with pytest.raises(sn.SplitError) as exc:
        sei.install_pinned_engine(
            "vulkan",
            target_dir=tmp_path / "out",
            system="Windows",
            machine="AMD64",
            client_factory=lambda: httpx.Client(transport=transport),
        )
    assert exc.value.code == "split_engine_hash_mismatch"
    assert not (tmp_path / "out").exists()

    # 2. Zip Slip fails closed even if hash matched.
    evil_zip = _make_zip_bytes({"../escape.dll": b"evil", "llama-server.exe": b"LS", "ggml-rpc-server.exe": b"RPC"})
    evil_asset = sei.ReleaseAsset("llama-b12830-bin-win-vulkan-x64.zip", hashlib.sha256(evil_zip).hexdigest(), "zip")
    monkeypatch.setitem(sei.PINNED_RELEASES, ("windows", "x64", "vulkan"), (evil_asset,))
    transport2 = httpx.MockTransport(lambda req: httpx.Response(200, content=evil_zip))
    with pytest.raises(sn.SplitError, match="unsafe path"):
        sei.install_pinned_engine(
            "vulkan",
            target_dir=tmp_path / "out2",
            system="Windows",
            machine="AMD64",
            client_factory=lambda: httpx.Client(transport=transport2),
        )
    assert not (tmp_path / "escape.dll").exists()

    # 3. Unsafe tar symlink escaping directory fails closed.
    evil_tgz = _make_targz_bytes(
        {"llama-b12830/llama-server": b"LS", "llama-b12830/ggml-rpc-server": b"RPC"},
        symlinks={"llama-b12830/libevil.so": "../../etc/passwd"},
    )
    evil_tgz_asset = sei.ReleaseAsset("llama-b12830-bin-ubuntu-vulkan-x64.tar.gz", hashlib.sha256(evil_tgz).hexdigest(), "tar.gz")
    monkeypatch.setitem(sei.PINNED_RELEASES, ("linux", "x64", "vulkan"), (evil_tgz_asset,))
    transport3 = httpx.MockTransport(lambda req: httpx.Response(200, content=evil_tgz))
    with pytest.raises(sn.SplitError, match="unsafe symlink"):
        sei.install_pinned_engine(
            "vulkan",
            target_dir=tmp_path / "out3",
            system="Linux",
            machine="x86_64",
            client_factory=lambda: httpx.Client(transport=transport3),
        )


# ---------------------------------------------------------------------------
# 6. Physics-aware topology planner + 32K split context ceiling
# ---------------------------------------------------------------------------


def test_topology_planner_advises_use_local_when_model_fits_head():
    advisory = st.advise_split(
        model_size_bytes=5 * 1024 ** 3,
        gguf_info={"block_count": 36, "attention.head_count_kv": 8, "attention.key_length": 128, "attention.value_length": 128},
        context=8192,
        head_backend="metal",
        head_free_memory_bytes=20 * 1024 ** 3,
        workers=[{"node_name": "win-pc", "backend": "vulkan", "rttMs": 1.2, "linkType": "wired"}],
    )
    assert advisory["recommendation"] == "use_local"
    assert any("already fits" in w for w in advisory["warnings"])


def test_topology_planner_flags_cpu_spill_igpu_wifi_and_high_rtt():
    advisory = st.advise_split(
        model_size_bytes=20 * 1024 ** 3,
        gguf_info={"block_count": 64, "attention.head_count_kv": 8, "attention.key_length": 128, "attention.value_length": 128},
        context=16384,
        head_backend="metal",
        head_free_memory_bytes=12 * 1024 ** 3,
        workers=[
            {
                "node_name": "laptop",
                "backend": "vulkan",
                "unifiedMemory": True,
                "sharedMemory": {"availableMiB": 8192, "reserveMiB": 2048, "budgetMiB": 6144},
                "rttMs": 28.5,
                "linkType": "wifi",
            },
            {
                "node_name": "cpu-box",
                "backend": "cpu",
                "sharedMemory": {"availableMiB": 4096, "reserveMiB": 2048, "budgetMiB": 2048},
                "rttMs": 0.9,
                "linkType": "wired",
            },
        ],
    )
    assert advisory["recommendation"] == "split_partial_cpu"
    joined = "\n".join(advisory["warnings"])
    assert "spill to CPU" in joined
    assert "CPU backend" in joined
    assert "shared-memory Vulkan iGPU" in joined
    assert "28.5 ms" in joined
    assert "Wi-Fi" in joined
    assert "16384" in joined


def test_topology_planner_uses_full_attention_interval_for_hybrid_models():
    # Live-verified against Qwen3.8-27B on b12830 (65 blocks, interval=4 -> 512 MiB KV at 8192 ctx).
    mem = st.estimate_memory_mib(
        15_321_491_168,
        {
            "block_count": 65,
            "full_attention_interval": 4,
            "attention.head_count_kv": 4,
            "attention.key_length": 256,
            "attention.value_length": 256,
        },
        8192,
    )
    assert mem["kvEstimated"] is False
    assert mem["estimatedKvMiB"] == 512.0


def test_split_request_context_ceiling_is_32768():
    model = {"id": "coder", "format": "gguf", "sha256": "a" * 64, "sizeBytes": 100}
    req = split_router.SplitRequest(model=model, peers=["mac"], context=32768)
    assert req.context == 32768
    with pytest.raises(ValidationError):
        split_router.SplitRequest(model=model, peers=["mac"], context=32769)


def test_split_manager_plan_reports_advisory_rtt_and_link_type_and_install_blocks_when_busy(monkeypatch, tmp_path):
    settings = PotluckSettings()
    settings.ui[sm.WORKER_KEY] = "true"
    runtime = LLMRuntime()
    manager = sm.SplitManager()

    async def roster():
        return [{"mesh_ip": "100.64.1.2", "node_name": "win-pc"}]

    monkeypatch.setenv("POTLUCK_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(sm, "get_settings", lambda: settings)
    monkeypatch.setattr(sm, "get_runtime", lambda: runtime)
    monkeypatch.setattr(sm, "get_model_lifecycle", lambda: ModelLifecycle())
    monkeypatch.setattr(sm, "household_peers", roster)
    monkeypatch.setattr(sm, "engine_bundle", lambda: (tmp_path, {**sn.PIN, "backend": "metal"}))
    monkeypatch.setattr(sm, "artifact_identity", lambda path: ("a" * 64, (0, 0, 5 * 1024 ** 3)))
    monkeypatch.setattr(sm, "read_gguf_model_info", lambda path: {})
    monkeypatch.setattr(sm.psutil, "virtual_memory", lambda: SimpleNamespace(available=24 * 1024 ** 3))

    async def handler(request):
        return httpx.Response(200, json={
            "available": True,
            "engine": {"commit": sn.PIN["commit"], "backend": "vulkan"},
            "freeMemoryBytes": 16 * 1024 ** 3,
            "unifiedMemory": False,
            "linkType": "wifi",
        })

    real_client = httpx.AsyncClient
    monkeypatch.setattr(sm.httpx, "AsyncClient", lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(handler)))

    async def run():
        plan = await manager.plan(
            {"id": "qwen3-8b", "sha256": "a" * 64, "sizeBytes": 5 * 1024 ** 3},
            ["win-pc"],
            8192,
        )
        worker = plan["workers"][0]
        assert worker["linkType"] == "wifi"
        assert isinstance(worker["rttMs"], float) and worker["rttMs"] >= 0
        assert plan["advisory"]["recommendation"] == "use_local"
        assert any("Wi-Fi" in w for w in plan["advisory"]["warnings"])

        # Installing engine while a worker is reserved fails closed with split_busy.
        manager.worker = {"fake": True}
        with pytest.raises(sn.SplitError) as exc:
            await manager.install_engine("auto")
        assert exc.value.code == "split_busy"

    asyncio.run(run())


def test_discover_workers_probes_peers_in_parallel_and_reports_compatibility(monkeypatch, tmp_path):
    manager = sm.SplitManager()

    async def roster():
        return [
            {"mesh_ip": "100.64.1.2", "node_name": "win-gpu"},
            {"mesh_ip": "100.64.1.3", "node_name": "stale-box"},
            {"mesh_ip": "100.64.1.4", "node_name": "offline-box"},
        ]

    monkeypatch.setattr(sm, "household_peers", roster)
    monkeypatch.setattr(sm, "engine_bundle", lambda: (tmp_path, {**sn.PIN, "backend": "metal"}))

    async def handler(request):
        host = request.url.host
        if host == "100.64.1.2":
            return httpx.Response(200, json={
                "available": True,
                "engine": {"commit": sn.PIN["commit"], "backend": "vulkan"},
                "freeMemoryBytes": 16 * 1024 ** 3,
                "unifiedMemory": False,
                "linkType": "wired",
            })
        if host == "100.64.1.3":
            return httpx.Response(200, json={
                "available": True,
                "engine": {"commit": "0" * 40, "backend": "cuda"},
                "freeMemoryBytes": 16 * 1024 ** 3,
            })
        raise httpx.ConnectError("unreachable")

    real_client = httpx.AsyncClient
    monkeypatch.setattr(sm.httpx, "AsyncClient", lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(handler)))

    report = asyncio.run(manager.discover_workers())
    assert report["readyCount"] == 1
    assert report["localEngine"] == {"available": True, "commit": sn.PIN["commit"], "backend": "metal"}
    by_name = {w["name"]: w for w in report["workers"]}
    assert by_name["win-gpu"]["available"] is True and by_name["win-gpu"]["compatible"] is True and by_name["win-gpu"]["linkType"] == "wired"
    assert by_name["stale-box"]["compatible"] is False and by_name["stale-box"]["available"] is False
    assert by_name["offline-box"]["responding"] is False and by_name["offline-box"]["available"] is False


