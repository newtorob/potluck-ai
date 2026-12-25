import asyncio
from contextlib import suppress
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import threading
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
import pytest

from potluck_local.app import create_app
from potluck_local.services import split_manager as sm, split_native as sn
from potluck_local.services.runtime import LLMRuntime
from potluck_local.services.settings_manager import PotluckSettings
from potluck_local.services.model_lifecycle import ModelLifecycle
from potluck_local.services.native_supervisor import allocation_counter, failure_code


class Process:
    def __init__(self, *args, **kwargs):
        self.closed = False
        self.process = SimpleNamespace(poll=lambda: None)
        self.placement = []
    def heartbeat(self):
        if self.closed:
            raise sn.SplitError("dead")
    def close(self):
        self.closed = True


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    settings = PotluckSettings()
    settings.ui[sm.WORKER_KEY] = "true"
    runtime = LLMRuntime()
    manager = sm.SplitManager()
    async def roster():
        return [{"mesh_ip": "100.64.1.2", "node_name": "worker"}]
    monkeypatch.setenv("POTLUCK_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(sm, "_manager", manager)
    monkeypatch.setattr(sm, "get_settings", lambda: settings)
    monkeypatch.setattr(sm, "save_settings", lambda new: settings.ui.update(new.ui))
    monkeypatch.setattr(sm, "get_runtime", lambda: runtime)
    monkeypatch.setattr(sm, "get_model_lifecycle", lambda: ModelLifecycle())
    monkeypatch.setattr(sm, "household_peers", roster)
    monkeypatch.setattr(sm, "engine_bundle", lambda: (tmp_path, {**sn.PIN, "backend": "cpu"}))
    monkeypatch.setattr(sm, "NativeProcess", Process)
    # Worker acquisition checks real free RAM; keep the suite independent of the host.
    monkeypatch.setattr(sm.psutil, "virtual_memory", lambda: SimpleNamespace(available=16 * 1024 ** 3))
    return manager, runtime, settings


def test_worker_lease_bound_to_opt_in_member_version_and_expiry(isolated):
    manager, runtime, settings = isolated
    async def run():
        req = {"commit": sn.PIN["commit"], "request_id": str(uuid4())}
        with pytest.raises(sn.SplitError):
            await manager.acquire("192.168.1.2", req)
        with pytest.raises(sn.SplitError):
            await manager.acquire("100.64.1.2", {**req, "commit": "a" * 40})
        lease = await manager.acquire("100.64.1.2", req)
        assert runtime._split_worker_reserved
        repeated = await manager.acquire("100.64.1.2", req)
        assert repeated["lease"] == lease["lease"] and repeated["ttl"] == lease["ttl"]
        assert repeated["freeMemoryBytes"] > 0
        with pytest.raises(sn.SplitError):
            await manager.acquire("100.64.1.2", {**req, "request_id": str(uuid4())})
        for host, token in [("100.64.1.3", lease["lease"]), ("100.64.1.2", "wrong")]:
            with pytest.raises(sn.SplitError):
                manager.authenticate_lease(host, token)
        manager.worker["expires"] = time.monotonic() - 1
        with pytest.raises(sn.SplitError):
            await manager.renew("100.64.1.2", lease["lease"])
        await manager.close()
        assert not runtime._split_worker_reserved
    asyncio.run(run())


def test_disabled_or_loaded_worker_cannot_be_reserved(isolated):
    manager, runtime, settings = isolated
    async def run():
        req = {"commit": sn.PIN["commit"], "request_id": str(uuid4())}
        settings.ui[sm.WORKER_KEY] = "false"
        with pytest.raises(sn.SplitError):
            await manager.acquire("100.64.1.2", req)
        settings.ui[sm.WORKER_KEY] = "true"
        runtime._model = object()
        with pytest.raises(sn.SplitError):
            await manager.acquire("100.64.1.2", req)
        assert manager.worker is None
    asyncio.run(run())


def test_worker_off_kills_owned_process_and_fences_old_token(isolated):
    manager, runtime, settings = isolated
    async def run():
        lease = await manager.acquire("100.64.1.2", {"commit": sn.PIN["commit"], "request_id": str(uuid4())})
        process = manager.worker["process"]
        with pytest.raises(RuntimeError, match="reserved"):
            await runtime.load_model_async("never-opened.gguf")
        await manager.enable_worker(False)
        assert process.closed and not runtime._split_worker_reserved
        assert not manager.enabled()
        with pytest.raises(sn.SplitError):
            manager.authenticate_lease("100.64.1.2", lease["lease"])
        await manager.close()
    asyncio.run(run())


def test_plan_rejects_wrong_pin_before_network(isolated, monkeypatch, tmp_path):
    manager, _, _ = isolated
    async def run():
        monkeypatch.setattr(sm, "artifact_identity", lambda path: ("a" * 64, (0, 0, 12)))
        with pytest.raises(sn.SplitError, match="match"):
            await manager.plan({"id": "tiny", "sha256": "b" * 64, "sizeBytes": 12}, ["worker"], 1024)
        with pytest.raises(sn.SplitError, match="distinct"):
            await manager.plan({"id": "tiny"}, ["worker", "worker"], 1024)
    asyncio.run(run())


def test_split_control_requires_token_even_in_dev(isolated, monkeypatch):
    monkeypatch.delenv("POTLUCK_SIDECAR_TOKEN", raising=False)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(), client=("127.0.0.1", 1234)), base_url="http://localhost") as client:
            assert (await client.get("/split/status")).status_code == 503
    asyncio.run(run())


def test_websocket_has_its_own_auth_boundary(isolated, monkeypatch):
    # TestClient source is not a live mesh member; HTTP middleware is irrelevant.
    monkeypatch.setenv("POTLUCK_SIDECAR_TOKEN", "test")
    client = TestClient(create_app())
    with pytest.raises(Exception):
        with client.websocket_connect("/peer/split/tunnel", headers={"authorization": "Bearer guessed"}):
            pytest.fail("unauthorized WebSocket accepted")


def test_missing_or_mixed_engine_fails_closed(monkeypatch, tmp_path):
    monkeypatch.setenv("POTLUCK_SPLIT_ENGINE_DIR", str(tmp_path))
    with pytest.raises(sn.SplitError):
        sn.engine_bundle()
    (tmp_path / "manifest.json").write_text(json.dumps({**sn.PIN, "commit": "0" * 40}))
    with pytest.raises(sn.SplitError):
        sn.engine_bundle()


@pytest.mark.parametrize("finish,done,valid", [(True, True, True), (False, True, False), (True, False, False), (False, False, False)])
def test_native_stream_requires_finish_and_done(monkeypatch, finish, done, valid):
    content = 'data: {"choices":[{"delta":{"content":"hello"},"finish_reason":null}]}\n\n'
    if finish:
        content += 'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
    if done:
        content += 'data: [DONE]\n\n'
    real_client = httpx.Client
    monkeypatch.setattr(sn.httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=content)), **kwargs))
    model = sn.SplitModel(Process(), 12345, "secret", lambda: None)
    if valid:
        assert list(model.create_chat_completion(messages=[], stream=True))[-1]["choices"][0]["finish_reason"] == "stop"
    else:
        with pytest.raises(sn.SplitError):
            list(model.create_chat_completion(messages=[], stream=True))
        assert model.failure and model.closed


def test_explicit_close_is_not_relabelled_as_engine_failure():
    model = sn.SplitModel(Process(), 12345, "secret", lambda: None)
    model.close()
    model.failed("Socket closed after cancellation")
    assert model.closed and model.failure is None


def test_adapter_failure_sets_failed_session_state(isolated, monkeypatch):
    manager, _, _ = isolated
    async def run():
        head = {"adapter": SimpleNamespace(failure="Worker connection lost")}
        manager.head, manager.state = head, "ready"
        cleaned = []
        async def cleanup(value):
            cleaned.append(value)
        monkeypatch.setattr(manager, "_cleanup_head", cleanup)
        await manager._adapter_closed(head)
        assert manager.state == "failed" and manager.error == "Worker connection lost"
        assert cleaned == [head]
    asyncio.run(run())


def test_delayed_split_cleanup_preserves_replacement_model():
    async def run():
        runtime = LLMRuntime()
        previous, replacement = object(), object()
        runtime._model = previous
        await runtime._inference_lock.acquire()
        release = asyncio.create_task(runtime.release_split_async(previous))
        await asyncio.sleep(0)
        runtime._model = replacement
        runtime._inference_lock.release()
        await release
        assert runtime._model is replacement
    asyncio.run(run())


def test_supervisor_eof_terminates_native_child(tmp_path):
    pidfile = tmp_path / "pid"
    child = "import os,time,pathlib; pathlib.Path(" + repr(str(pidfile)) + ").write_text(str(os.getpid())); time.sleep(120)"
    supervisor = subprocess.Popen([sys.executable, "-m", "potluck_local.services.native_supervisor", sys.executable, "-c", child], stdin=subprocess.PIPE)
    try:
        end = time.monotonic() + 5
        while not pidfile.exists() and time.monotonic() < end:
            time.sleep(.02)
        assert pidfile.exists()
        pid = int(pidfile.read_text())
        supervisor.stdin.close()
        supervisor.wait(timeout=6)
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        if supervisor.poll() is None:
            supervisor.terminate()
            supervisor.wait(timeout=6)


def test_supervisor_on_windows_ends_the_child_at_stdin_eof(monkeypatch):
    from potluck_local.services import native_supervisor

    class Stdin:
        buffer = io.BytesIO(b".\n.\n")
    monkeypatch.setattr(native_supervisor.sys, "platform", "win32")
    monkeypatch.setattr(native_supervisor.sys, "stdin", Stdin)
    monkeypatch.setattr(native_supervisor.signal, "signal", lambda *_: None)
    started = []
    real_popen = subprocess.Popen

    def popen(*args, **kwargs):
        started.append(real_popen(*args, **kwargs))
        return started[-1]
    monkeypatch.setattr(native_supervisor.subprocess, "Popen", popen)
    began = time.monotonic()
    native_supervisor.run([sys.executable, "-c", "import time; time.sleep(120)"])
    assert time.monotonic() - began < 6
    assert started[0].poll() is not None


def test_native_allocation_counters_keep_only_device_numbers():
    assert allocation_counter("load_tensors: RPC0[127.0.0.1:54321] model buffer size = 217.23 MiB") == {
        "device": "RPC", "modelMiB": 217.23, "rpcPort": 54321}
    assert allocation_counter("load_tensors: CPU_Mapped model buffer size = 137.94 MiB") == {
        "device": "CPU", "modelMiB": 137.94}
    assert allocation_counter("load_tensors: MTL0_Mapped model buffer size = 20.5 MiB") == {
        "device": "Metal", "modelMiB": 20.5}
    for line in ["prompt: a private document", "model path: /private/model.gguf",
                 "load_tensors: RPC0[private-host:123] model buffer size = 20 MiB",
                 "load_tensors: RPC0[127.0.0.1:54321] model buffer size = 0.00 MiB"]:
        assert allocation_counter(line) is None


def test_native_cuda_memory_failure_is_actionable_without_raw_logs():
    diagnostic = "0.09 E ggml_backend_cuda_buffer_type_alloc_buffer: allocating 4379.45 MiB on device 0: cudaMalloc failed: out of memory"
    assert failure_code(diagnostic) == {"error": "cuda_out_of_memory"}
    for line in ["prompt: out of memory /private/model.gguf", "cudaMalloc failed: invalid argument",
                 "error loading /private/model.gguf"]:
        assert failure_code(line) is None
    child = "import sys,time; time.sleep(.15); print(" + repr(diagnostic) + ",file=sys.stderr); print('private prompt and path',file=sys.stderr); sys.exit(1)"
    process = sn.NativeProcess([sys.executable, "-c", child])
    try:
        process.process.wait(timeout=6)
        with pytest.raises(sn.SplitError, match="head computer ran out of GPU memory") as error:
            process.heartbeat()
        assert error.value.code == "split_gpu_memory"
        assert "private" not in str(error.value)
        assert process.placement == []
    finally:
        process.close()


def test_expired_lease_retry_gets_fresh_process_and_token(isolated):
    manager, _, _ = isolated
    async def run():
        request = {"commit": sn.PIN["commit"], "request_id": str(uuid4())}
        first = await manager.acquire("100.64.1.2", request)
        process = manager.worker["process"]
        manager.worker["expires"] = time.monotonic() - 1
        second = await manager.acquire("100.64.1.2", request)
        assert first["lease"] != second["lease"] and process.closed
        await manager.close()
    asyncio.run(run())


def test_completed_and_cancelled_requests_keep_split_loaded():
    class Model:
        managed_split = True
        closed = False
        block = False
        released = threading.Event()
        def create_chat_completion(self, **kwargs):
            yield {"choices": [{"delta": {"content": "hello"}, "finish_reason": None}]}
            if self.block:
                self.released.wait(3)
            yield {"choices": [{"delta": {}, "finish_reason": "stop"}]}
        def cancel(self, cancel_event):
            assert cancel_event.is_set()
            self.released.set()
        def close(self):
            self.closed = True
            self.released.set()
    async def run():
        runtime = LLMRuntime()
        model = Model()
        runtime._model = model
        runtime._model_id = "tiny"
        for _ in range(2):
            chunks = [c async for c in runtime.stream_chat_raw([{"role": "user", "content": "x"}])]
            assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
            assert not model.closed
        model.block = True
        stream = runtime.stream_chat_raw([{"role": "user", "content": "x"}])
        assert (await anext(stream))["choices"][0]["delta"]["content"] == "hello"
        await asyncio.wait_for(stream.aclose(), 2)
        assert not model.closed and runtime.is_loaded()
        assert not runtime._inference_lock.locked()
        chunks = [c async for c in runtime.stream_chat_raw([{"role": "user", "content": "next"}])]
        assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    asyncio.run(run())


def test_stop_cancels_in_progress_load_and_releases_lease(isolated, monkeypatch):
    manager, _, _ = isolated
    async def run():
        cleaned = []
        head = {"id": "test"}
        manager.head = head
        manager.state = "loading"
        manager.load_task = asyncio.create_task(asyncio.sleep(100))
        async def cleanup(value):
            cleaned.append(value)
        monkeypatch.setattr(manager, "_cleanup_head", cleanup)
        await manager.stop()
        assert manager.load_task.cancelled()
        assert cleaned == [head]
        assert manager.head is None and manager.state == "idle"
    asyncio.run(run())


def test_local_control_token_and_nonmember_rejection(isolated, monkeypatch):
    monkeypatch.setenv("POTLUCK_SIDECAR_TOKEN", "test")
    async def run():
        app = create_app()
        for host, path, auth, status in [
            ("127.0.0.1", "/split/status", None, 401),
            ("127.0.0.1", "/split/status", "Bearer test", 200),
            ("100.64.1.2", "/split/status", "Bearer test", 403),
            ("192.168.1.2", "/peer/split/status", None, 403),
        ]:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(host, 1234)), base_url="http://localhost") as client:
                response = await client.get(path, headers={"Authorization": auth} if auth else {})
                assert response.status_code == status
    asyncio.run(run())


def test_peer_status_tells_members_whether_a_vulkan_gpu_shares_memory(isolated, monkeypatch):
    from potluck_local.routers import split as split_router
    async def member(host):
        return True
    status = {"protocol": 1, "engine": {"available": True, "backend": "vulkan"}, "available": True,
              "freeMemoryBytes": 1, "unifiedMemory": False, "session": {"model": "private"}}
    monkeypatch.setattr(split_router, "paired_host", member)
    monkeypatch.setattr(split_router, "get_split_manager", lambda: SimpleNamespace(status=lambda: status))
    request = SimpleNamespace(client=SimpleNamespace(host="100.64.0.2"))
    assert asyncio.run(split_router.peer_status(request)) == {
        key: status[key] for key in ("protocol", "engine", "available", "freeMemoryBytes", "unifiedMemory")}
    del status["unifiedMemory"]
    assert "unifiedMemory" not in asyncio.run(split_router.peer_status(request))


@pytest.mark.parametrize("backend,available,expected", [
    ("metal", 4096 * 1024**2, {"availableMiB": 4096, "reserveMiB": 2048, "budgetMiB": 2048}),
    ("cpu", 1024 * 1024**2, {"availableMiB": 1024, "reserveMiB": 2048, "budgetMiB": 0}),
    ("metal", None, None), ("metal", True, None),
    ("cuda", 64000 * 1024**2, "absent"),
])
def test_plan_reports_shared_budget_without_treating_cuda_ram_as_vram(isolated, monkeypatch, backend, available, expected):
    manager, _, _ = isolated
    monkeypatch.setattr(sm, "artifact_identity", lambda path: ("a" * 64, (0, 0, 12)))
    async def response(request):
        return httpx.Response(200, json={"available": True, "engine": {"commit": sn.PIN["commit"], "backend": backend}, "freeMemoryBytes": available})
    client = httpx.AsyncClient
    monkeypatch.setattr(sm.httpx, "AsyncClient", lambda **kwargs: client(**kwargs, transport=httpx.MockTransport(response)))
    plan = asyncio.run(manager.plan({"id": "tiny", "sha256": "a" * 64, "sizeBytes": 12}, ["worker"], 8192))
    worker = plan["workers"][0]
    if expected == "absent":
        assert "sharedMemory" not in worker
    else:
        assert worker["sharedMemory"] == expected
    assert plan["context"] == 8192 and manager.head is None and manager.worker is None


@pytest.mark.parametrize("backend", ["metal", "cuda", "vulkan", "cpu"])
def test_engine_bundle_accepts_each_supported_backend(monkeypatch, tmp_path, backend):
    monkeypatch.setenv("POTLUCK_SPLIT_ENGINE_DIR", str(tmp_path))
    (tmp_path / "manifest.json").write_text(json.dumps({**sn.PIN, "backend": backend}))
    for name in ("llama-server", "rpc-server"):
        (tmp_path / name).write_text("")
        (tmp_path / name).chmod(0o700)
    assert sn.engine_bundle()[1]["backend"] == backend
    (tmp_path / "manifest.json").write_text(json.dumps({**sn.PIN, "backend": "rocm"}))
    with pytest.raises(sn.SplitError):
        sn.engine_bundle()


def test_windows_engine_bundle_uses_exe_names_and_needs_no_exec_bit(monkeypatch, tmp_path):
    monkeypatch.setenv("POTLUCK_SPLIT_ENGINE_DIR", str(tmp_path))
    monkeypatch.setattr(sys, "platform", "win32")
    (tmp_path / "manifest.json").write_text(json.dumps({**sn.PIN, "backend": "vulkan"}))
    for name in ("llama-server", "rpc-server"):
        (tmp_path / name).write_text("")
        (tmp_path / name).chmod(0o700)
    with pytest.raises(sn.SplitError):  # extensionless names are not Windows binaries
        sn.engine_bundle()
    for name in ("llama-server.exe", "rpc-server.exe"):
        (tmp_path / name).write_text("")
        (tmp_path / name).chmod(0o600)
    root, manifest = sn.engine_bundle()
    assert manifest["backend"] == "vulkan"
    assert sn.binary(root, "rpc-server") == tmp_path / "rpc-server.exe"
    monkeypatch.setattr(sys, "platform", "linux")
    assert sn.binary(root, "llama-server") == tmp_path / "llama-server"


def test_vulkan_worker_reports_and_head_carries_unified_memory(isolated, monkeypatch, tmp_path):
    from potluck_local.services import split_memory
    manager, _, _ = isolated
    monkeypatch.setattr(sm, "engine_bundle", lambda: (tmp_path, {**sn.PIN, "backend": "vulkan"}))
    calls = []
    async def probe(root):
        calls.append(root)
        split_memory._unified_memory[str(root)] = True
        return True
    monkeypatch.setattr(sm, "probe_unified_memory", probe)
    monkeypatch.setattr(split_memory, "_unified_memory", {})
    async def run():
        assert manager.status()["unifiedMemory"] is None  # not probed yet
        lease = await manager.acquire("100.64.1.2", {"commit": sn.PIN["commit"], "request_id": str(uuid4())})
        assert lease["unifiedMemory"] is True and calls == [tmp_path]
        assert manager.status()["engine"]["backend"] == "vulkan" and manager.status()["unifiedMemory"] is True
        await manager.close()
    asyncio.run(run())


def test_non_vulkan_worker_reports_no_unified_memory(isolated):
    manager, _, _ = isolated
    assert "unifiedMemory" not in manager.status()


def test_plan_auto_selects_best_ready_workers_and_ad_hoc_model(isolated, monkeypatch):
    manager, _, _ = isolated
    roster = [
        {"mesh_ip": "100.64.1.10", "node_name": "cpu-box"},
        {"mesh_ip": "100.64.1.11", "node_name": "mac-wifi"},
        {"mesh_ip": "100.64.1.12", "node_name": "linux-cuda"},
        {"mesh_ip": "100.64.1.13", "node_name": "win-vulkan"},
        {"mesh_ip": "100.64.1.14", "node_name": "paused-mac"},
    ]

    async def multi_roster():
        return roster

    monkeypatch.setattr(sm, "household_peers", multi_roster)
    monkeypatch.setattr(sm, "artifact_identity", lambda path: ("c" * 64, (0, 0, 18 * 1024**3)))

    monkeypatch.setattr(sm, "read_gguf_model_info", lambda path: {
        "block_count": 32, "attention.head_count_kv": 8, "attention.key_length": 128, "attention.value_length": 128})
    peer_caps = {
        "100.64.1.10": {"available": True, "engine": {"commit": sn.PIN["commit"], "backend": "cpu"}, "linkType": "wired", "freeMemoryBytes": 32 * 1024**3},
        "100.64.1.11": {"available": True, "engine": {"commit": sn.PIN["commit"], "backend": "metal"}, "linkType": "wifi", "freeMemoryBytes": 16 * 1024**3},
        "100.64.1.12": {"available": True, "engine": {"commit": sn.PIN["commit"], "backend": "cuda"}, "capacity": {"budgetMiB": 10000}, "linkType": "wired", "freeMemoryBytes": 24 * 1024**3},
        "100.64.1.13": {"available": True, "engine": {"commit": sn.PIN["commit"], "backend": "vulkan"}, "unifiedMemory": False, "capacity": {"budgetMiB": 7000}, "linkType": "wired", "freeMemoryBytes": 16 * 1024**3},
        "100.64.1.14": {"available": False, "engine": {"commit": sn.PIN["commit"], "backend": "metal"}, "idleGuard": {"enabled": True, "state": "paused", "reason": "user_active"}},
    }

    async def responder(request):
        host = request.url.host
        return httpx.Response(200, json=peer_caps[host])

    real_client = httpx.AsyncClient
    monkeypatch.setattr(sm.httpx, "AsyncClient", lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(responder)))

    # Only one worker is needed for this artifact and context.
    plan = asyncio.run(manager.plan({"id": "tiny"}, [], 8192))
    assert plan["autoSelectedPeers"] is True
    assert plan["modelSource"] == "installed"
    assert plan["model"] == {"id": "tiny", "format": "gguf", "sha256": "c" * 64, "sizeBytes": 18 * 1024**3}
    chosen_names = [w["node_name"] for w in plan["workers"]]
    assert chosen_names == ["linux-cuda"]
    assert plan["decision"]["mode"] == "split"
    assert plan["decision"]["requiredMiB"] <= plan["decision"]["budgetMiB"]


def test_plan_auto_select_refuses_unknown_requirements_even_with_workers(isolated, monkeypatch):
    manager, _, _ = isolated
    monkeypatch.setattr(sm, "artifact_identity", lambda path: ("c" * 64, (0, 0, 18 * 1024**3)))

    async def paused_response(request):
        return httpx.Response(200, json={
            "available": False,
            "engine": {"commit": sn.PIN["commit"], "backend": "metal"},
            "idleGuard": {"enabled": True, "state": "paused", "reason": "user_active"},
        })

    real_client = httpx.AsyncClient
    monkeypatch.setattr(sm.httpx, "AsyncClient", lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(paused_response)))
    with pytest.raises(sn.SplitError) as paused_err:
        asyncio.run(manager.plan({"id": "tiny"}, [], 2048))
    assert paused_err.value.code == "split_capacity_unknown"

    async def empty_roster():
        return []

    monkeypatch.setattr(sm, "household_peers", empty_roster)
    with pytest.raises(sn.SplitError) as missing_err:
        asyncio.run(manager.plan({"id": "tiny"}, [], 2048))
    assert missing_err.value.code == "split_capacity_unknown"


def test_split_request_schema_allows_model_id_and_empty_peers():
    from pydantic import ValidationError
    from potluck_local.routers.split import SplitRequest

    req = SplitRequest(modelId="qwen3.8-27b-iq4-xs", peers=[], context=8192)
    assert req.model_spec() == {"id": "qwen3.8-27b-iq4-xs"}
    assert req.peers == []

    with pytest.raises(ValidationError):
        SplitRequest(peers=[], context=8192)

    with pytest.raises(ValidationError):
        SplitRequest(
            model={"id": "a", "format": "gguf", "sha256": "a" * 64, "sizeBytes": 10},
            modelId="b",
            peers=[],
        )


def test_engine_bundle_prefers_installed_gpu_over_packaged_cpu_and_falls_back(monkeypatch, tmp_path):
    monkeypatch.delenv("POTLUCK_SPLIT_ENGINE_DIR", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")

    packaged = tmp_path / "packaged"
    installed = tmp_path / "installed"
    for directory, backend in ((packaged, "cpu"), (installed, "cuda")):
        directory.mkdir()
        (directory / "manifest.json").write_text(json.dumps({**sn.PIN, "backend": backend}))
        for name in ("llama-server", "rpc-server"):
            exe = directory / name
            exe.write_text("#!/bin/sh\n")
            exe.chmod(0o700)

    monkeypatch.setattr(sn, "installed_engine_dir", lambda: installed)
    monkeypatch.setattr(sn.sys, "frozen", True, raising=False)
    meipass = tmp_path / "meipass"
    meipass.mkdir()
    (meipass / "split-engine").symlink_to(packaged)
    monkeypatch.setattr(sn.sys, "_MEIPASS", str(meipass), raising=False)

    # Installed GPU engine (~/.potluck/split-engine) wins over bundled CPU engine.
    root, manifest = sn.engine_bundle()
    assert root == installed and manifest["backend"] == "cuda"

    # Should-fail / fallback: corrupted or incomplete installed dir falls back cleanly to packaged dir.
    (installed / "rpc-server").unlink()
    root_fb, manifest_fb = sn.engine_bundle()
    assert root_fb == meipass / "split-engine" and manifest_fb["backend"] == "cpu"


def test_head_arguments_enables_flash_attn_auto(tmp_path):
    args = sm.head_arguments(tmp_path, tmp_path / "m.gguf", 18400, 8192, 4, ["127.0.0.1:50052"], [])
    idx = args.index("--flash-attn")
    assert args[idx + 1] == "auto"


def test_monitor_lease_renewal_does_not_hold_lock_during_http(isolated, monkeypatch):
    manager, _, _ = isolated
    renew_started = asyncio.Event()
    release_renew = asyncio.Event()

    async def slow_renew(request):
        renew_started.set()
        await asyncio.wait_for(release_renew.wait(), timeout=2.0)
        return httpx.Response(200, json={"ttl": 30})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        sm.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(slow_renew)),
    )

    async def run():
        manager.head = {
            "id": "head-live",
            "mode": "split",
            "model": {"id": "tiny", "sha256": "a" * 64, "sizeBytes": 100},
            "context": 4096,
            "workers": [
                {"node_name": "worker", "mesh_ip": "100.64.1.2", "lease": "tok-1", "sent": 0, "received": 0},
            ],
        }
        manager.state = "ready"
        manager._last_renew_mono = 0.0

        tick_task = asyncio.create_task(manager._monitor_tick())
        await asyncio.wait_for(renew_started.wait(), timeout=1.0)

        # While the 250ms+ HTTP /lease/renew is in-flight, self.lock MUST be free (<50ms).
        t0 = time.monotonic()
        async with asyncio.timeout(0.05):
            async with manager.lock:
                snap = manager.status()
        elapsed = time.monotonic() - t0
        assert elapsed < 0.05
        assert snap["state"] == "ready"

        # Let the slow HTTP renewal finish after >=0.25s and confirm head stays healthy.
        await asyncio.sleep(0.25)
        release_renew.set()
        await asyncio.wait_for(tick_task, timeout=1.0)
        assert manager.state == "ready"
        assert manager.error is None

    asyncio.run(run())


def test_stale_failed_monitor_renewal_does_not_teardown_stopped_or_replaced_head(isolated, monkeypatch):
    """Should-fail/race: a slow failing (500) renewal for an old head never corrupts a stopped or replaced head."""
    manager, _, _ = isolated

    async def run():
        # Case 1: stop() runs while an old renewal is in-flight and then returns 500.
        renew_started = asyncio.Event()
        release_renew = asyncio.Event()

        async def failing_renew(request):
            renew_started.set()
            await asyncio.wait_for(release_renew.wait(), timeout=2.0)
            return httpx.Response(500, json={"detail": "boom"})

        real_client = httpx.AsyncClient
        monkeypatch.setattr(
            sm.httpx,
            "AsyncClient",
            lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(failing_renew)),
        )

        cleaned = []

        async def fake_cleanup(head):
            cleaned.append(head["id"])

        monkeypatch.setattr(manager, "_cleanup_head", fake_cleanup)

        old_head = {
            "id": "head-old",
            "mode": "split",
            "model": {"id": "tiny", "sha256": "a" * 64, "sizeBytes": 100},
            "context": 4096,
            "workers": [{"node_name": "worker", "mesh_ip": "100.64.1.2", "lease": "tok-old"}],
        }
        manager.head = old_head
        manager.state = "ready"
        manager._last_renew_mono = 0.0

        tick_task = asyncio.create_task(manager._monitor_tick())
        await asyncio.wait_for(renew_started.wait(), timeout=1.0)

        # User stops the split while the old renewal is still in flight.
        await manager.stop()
        assert manager.state == "idle" and manager.head is None

        # Now the stale 500 response returns -> must be ignored cleanly!
        release_renew.set()
        await asyncio.wait_for(tick_task, timeout=1.0)
        assert manager.state == "idle"
        assert manager.head is None
        assert manager.error is None
        assert cleaned == ["head-old"]

        # Case 2: a brand-new head replaces the old head while the old renewal is in-flight and returns 500.
        renew_started.clear()
        release_renew.clear()
        cleaned.clear()

        head_a = {
            "id": "head-a",
            "mode": "split",
            "model": {"id": "tiny", "sha256": "a" * 64, "sizeBytes": 100},
            "context": 4096,
            "workers": [{"node_name": "worker", "mesh_ip": "100.64.1.2", "lease": "tok-a"}],
        }
        head_b = {
            "id": "head-b",
            "mode": "split",
            "model": {"id": "tiny", "sha256": "a" * 64, "sizeBytes": 100},
            "context": 4096,
            "workers": [{"node_name": "worker", "mesh_ip": "100.64.1.2", "lease": "tok-b"}],
        }
        manager.head = head_a
        manager.state = "ready"
        manager._last_renew_mono = 0.0

        tick_task2 = asyncio.create_task(manager._monitor_tick())
        await asyncio.wait_for(renew_started.wait(), timeout=1.0)

        async with manager.lock:
            manager.head = head_b
            manager.state = "ready"
            manager.error = None

        release_renew.set()
        await asyncio.wait_for(tick_task2, timeout=1.0)
        assert manager.head is head_b
        assert manager.state == "ready"
        assert manager.error is None
        assert cleaned == []

    asyncio.run(run())


def test_explicit_peer_failover_preserves_custom_worker_port(isolated, monkeypatch):
    manager, _, _ = isolated
    manager.start_monitor = lambda: None

    async def fake_cleanup(head):
        pass

    async def fake_load(head):
        head["phase"] = "ready"
        manager.state = "ready"

    plan_calls = []

    async def fake_plan(model, peers, context):
        plan_calls.append(list(peers))
        return {
            "model": model,
            "context": context,
            "workers": [{"node_name": "custom-port-worker", "mesh_ip": "100.64.1.50", "port": 18399, "backend": "cuda"}],
            "engineCommit": sn.PIN["commit"],
        }

    async def fake_discover():
        return {
            "workers": [
                {
                    "name": "yielded-worker",
                    "meshIp": "100.64.1.50",
                    "port": 18398,
                    "available": True,
                    "compatible": True,
                    "linkType": "wired",
                    "rttMs": 1.0,
                },
                {
                    "name": "custom-port-worker",
                    "meshIp": "100.64.1.50",
                    "port": 18399,
                    "available": True,
                    "compatible": True,
                    "linkType": "wired",
                    "rttMs": 1.5,
                },
            ]
        }

    monkeypatch.setattr(manager, "_cleanup_head", fake_cleanup)
    monkeypatch.setattr(manager, "_load", fake_load)
    monkeypatch.setattr(manager, "plan", fake_plan)
    monkeypatch.setattr(manager, "discover_workers", fake_discover)

    async def run():
        explicit_head = {
            "id": "head-explicit",
            "model": {"id": "tiny", "sha256": "a" * 64, "sizeBytes": 100},
            "context": 8192,
            "mode": "split",
            "autoSelectedPeers": False,
            "autoFailover": True,
            "failoverCount": 0,
            "workers": [{"node_name": "yielded-worker", "mesh_ip": "100.64.1.50", "port": 18398, "lease": "tok-1"}],
        }
        manager.head = explicit_head
        manager.state = "ready"

        async with manager.lock:
            ok = await manager._trigger_failover(
                explicit_head,
                [(explicit_head["workers"][0], "Worker yielded to its owner.")],
            )
        assert ok is True
        await manager.load_task
        # Explicit-peer failover must pass "<ip>:<custom_port>" (and NOT exclude sibling port on same IP)
        assert plan_calls == [["100.64.1.50:18399"]]
        assert manager.head["selection"] == ["100.64.1.50:18399"]
        assert manager.head["failover"]["strategy"] == "peer_rebalance"

    asyncio.run(run())
