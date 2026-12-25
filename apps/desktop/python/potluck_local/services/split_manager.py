"""Owned-machine split sessions. Control, transport and native lifetime are bounded.

Native RPC binds only loopback. A leased, source-bound WebSocket carries its
bytes over the existing WireGuard mesh. No cloud dispatch or arbitrary URLs.
"""
from __future__ import annotations

import asyncio
from contextlib import suppress
import hmac
import ipaddress
import json
import logging
import os
from pathlib import Path
import secrets
import socket
import time
from uuid import uuid4

import httpx
import psutil
import websockets

from .gateway_routing import household_peers, PEER_SIDECAR_PORT
from . import lan_peers, gateway_routing, split_placement
from .idle_guard import (
    CPU_THRESHOLD_KEY,
    IDLE_AFTER_KEY,
    IDLE_ONLY_KEY,
    IdleGuard,
    clamp_cpu_threshold,
    clamp_idle_after,
    human_yield_reason,
)
from .link_detect import detect_link_type
from .llama_backend import read_gguf_model_info
from .model_identity import artifact_identity
from . import prompt_cache, prompt_guard
from .model_lifecycle import get_model_lifecycle
from .runtime import get_runtime
from .settings_manager import get_settings, save_settings
from .split_engine_install import install_pinned_engine
from .split_native import PIN, NativeProcess, SplitError, SplitModel, binary, engine_bundle, free_port
from .split_memory import known_unified_memory, probe_capacity, probe_fit_arguments, probe_unified_memory, shared_memory_budget
from .split_topology import advise_split

logger = logging.getLogger(__name__)
WORKER_KEY = "potluck.split_worker_enabled"
LEASE_SECONDS = 30
LOAD_SECONDS = 1200
WS_OPEN_TIMEOUT = 15
WS_PING_INTERVAL = 15
WS_PING_TIMEOUT = 30
WS_MAX_FRAME_BYTES = 1048576
WS_READ_CHUNK_BYTES = 262144
MAX_AUTO_FAILOVERS = 3
# Separate validation/development installations may run the same sidecar on a
# different port. This is process configuration, never a request-supplied URL.
SPLIT_PEER_PORT = int(os.environ.get("POTLUCK_SPLIT_PEER_PORT", str(PEER_SIDECAR_PORT)))


def _worker_cache_dir() -> Path | None:
    """Private directory for rpc-server -c local weight cache (LLAMA_CACHE).

    Disable explicitly with POTLUCK_SPLIT_WORKER_CACHE=0.
    """
    if os.environ.get("POTLUCK_SPLIT_WORKER_CACHE", "1").strip() == "0":
        return None
    from potluck_local.utils.paths import data_dir

    cache_dir = data_dir() / "split-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        with suppress(OSError):
            os.chmod(cache_dir, 0o700)
    return cache_dir


def head_arguments(root, path, port: int, context: int, threads: int, endpoints: list[str],
                   memory_args: list[str], slot_dir=None, features=()) -> list[str]:
    """The head's native command line. Kept pure so tests can read the plan."""
    return [str(binary(root, "llama-server")), "--model", str(path),
            "--host", "127.0.0.1", "--port", str(port), "--ctx-size", str(context),
            "--threads", str(threads),
            *(["--rpc", ",".join(endpoints)] if endpoints else []), *memory_args,
            *(["--split-mode", "layer"] if endpoints else []),
            "--parallel", "1", "--flash-attn", "auto", "--no-warmup", "--no-webui",
            # Slot files for the disk prompt cache (prompt_cache.SplitSlotCache); the
            # directory is private to this user and only a local request writes there.
            *(["--slot-save-path", str(slot_dir)] if slot_dir else []),
            # Hybrid models (Qwen3.5, Qwen3.8) checkpoint their recurrent state every prompt.
            # Kept on the device, a worker's share no longer crosses the network each turn
            # (Qwen3.5-4B, Mac head and Windows worker over Wi-Fi, 2026-10-22: 8 agent turns
            # took 78.4 s with host checkpoints, 32.5 s with device ones). Only engines built
            # with scripts/split-engine-patches know the flag.
            *(["--ctx-checkpoints-device"] if "ctx-checkpoints-device" in features else []),
            # The pinned engine emits allocation records at level
            # four. The supervisor forwards only numeric counters.
            "--log-verbosity", "4"]


async def paired_host(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host)
        if address.is_unspecified or address.is_multicast:
            return False
        if address.is_loopback and not lan_peers._allow_loopback_lan():
            return False
    except ValueError:
        return False
    return any(p["mesh_ip"] == host for p in await household_peers())


async def pipe_pair(first, second):
    tasks = [asyncio.create_task(first), asyncio.create_task(second)]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def slot_cache_for(head: dict, manifest: dict, path) -> "prompt_cache.SplitSlotCache | None":
    """The disk prompt cache for this split, or None when it must stay off.

    Same gates as the in-process cache (Runtime._attach_prompt_cache): chat history
    and the cache switch both on, and a model whose state can be trimmed to a
    shorter prefix. Splits with RPC workers are covered: slot save and restore
    moves the KV cache of layers that sit on a worker too (checked against a
    localhost rpc-server, bit-identical to a fresh decode of the last token).
    """
    try:
        from potluck_local.config import get_local_settings

        settings = get_settings()
        if not (settings.privacy.chat_history_enabled and settings.runtime.prompt_cache):
            return None
        reason = prompt_cache.eligibility(prompt_cache.read_gguf_metadata(path))
        if reason:
            logger.info("split_prompt_cache_off model_id=%s reason=%s", head["model"]["id"], reason)
            return None
        data_dir = get_local_settings().data_dir
        slot_dir = prompt_cache.slot_root(data_dir)
        slot_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(slot_dir, 0o700)
        store = prompt_cache.PromptCacheStore(
            prompt_cache.cache_root(data_dir),
            max_bytes=int(settings.runtime.prompt_cache_max_gib * 1024 ** 3),
            ttl_seconds=settings.runtime.prompt_cache_ttl_hours * 3600)
        store.sweep()
        signature = prompt_cache.split_signature(manifest["commit"], manifest["backend"],
                                                 [w.get("backend") for w in head["workers"]])
        return prompt_cache.SplitSlotCache(store, slot_dir, head["model"]["sha256"], signature, head["context"])
    except Exception:  # noqa: BLE001 - an optimisation, never a load failure
        logger.warning("split_prompt_cache_attach_failed", exc_info=True)
        return None


class SplitManager:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.worker = None
        self.head = None
        self.state = "idle"
        self.error = None
        self.load_task = None
        self.monitor_task = None
        self.stopping = False
        self.idle_guard = IdleGuard()
        self._last_yield_notice = None
        self._last_renew_mono = 0.0
        self._failover_history: list[dict] = []
        self._sync_idle_guard_settings()

    def enabled(self):
        return get_settings().ui.get(WORKER_KEY) == "true"

    def _sync_idle_guard_settings(self):
        try:
            ui = get_settings().ui
        except Exception:  # noqa: BLE001
            return
        self.idle_guard.configure(
            enabled=ui.get(IDLE_ONLY_KEY) == "true",
            idle_after_seconds=clamp_idle_after(ui.get(IDLE_AFTER_KEY)),
            cpu_threshold_percent=clamp_cpu_threshold(ui.get(CPU_THRESHOLD_KEY)),
        )

    def _worker_ignore_pids(self) -> set[int]:
        pids = {os.getpid()}
        worker = self.worker
        if worker and worker.get("process"):
            proc = getattr(worker["process"], "process", None)
            pid = getattr(proc, "pid", None)
            if isinstance(pid, int) and pid > 0:
                pids.add(pid)
                with suppress(Exception):
                    for child in psutil.Process(pid).children(recursive=True):
                        pids.add(child.pid)
        return pids

    def restore_idle_guard(self):
        """Start the watchdog on app boot when worker sharing is already enabled."""
        self._sync_idle_guard_settings()
        if self.enabled() and self.idle_guard.enabled:
            self.start_monitor()

    async def refresh_idle_guard(self):
        """Sample OS idle/resource state off the event loop and yield if needed."""
        self._sync_idle_guard_settings()
        if not (self.enabled() and self.idle_guard.enabled):
            return
        decision = await asyncio.to_thread(self.idle_guard.evaluate, self._worker_ignore_pids())
        if decision.should_yield and self.worker:
            async with self.lock:
                if self.worker:
                    await self._yield_active_worker(decision.reason or "user_active")

    async def _yield_active_worker(self, reason: str):
        host = self.worker["host"] if self.worker else None
        started = time.monotonic()
        await self._stop_worker()
        release_ms = (time.monotonic() - started) * 1000.0
        self.idle_guard.record_yield(reason, release_ms)
        if host:
            self._last_yield_notice = {"host": host, "reason": reason, "at": time.monotonic()}
        logger.info("split_worker_yielded reason=%s release_ms=%.1f", reason, release_ms)

    def start_monitor(self):
        if self.monitor_task is None:
            self.monitor_task = asyncio.create_task(self._monitor())

    def status(self, *, peer_safe: bool = False):
        self._sync_idle_guard_settings()
        try:
            root, manifest = engine_bundle()
            engine = {
                "available": True,
                "commit": manifest["commit"],
                "backend": manifest["backend"],
                "features": list(manifest.get("features") or ()),
                **({"source": manifest["source"]} if manifest.get("source") else {}),
            }
        except SplitError:
            engine = {"available": False, "commit": PIN["commit"]}
        runtime = get_runtime()
        idle_ok = (not self.idle_guard.enabled) or (self.idle_guard.state == "ready")
        vm = psutil.virtual_memory()
        total_mem = getattr(vm, "total", None)
        return {"schemaVersion": 1, "protocol": PIN["protocol"], "engine": engine,
                **({"hostName": socket.gethostname().split(".")[0]} if not peer_safe else {}),
                "workerEnabled": self.enabled(), "workerBusy": self.worker is not None,
                "available": self.enabled() and engine["available"] and self.worker is None
                    and self.head is None and not runtime.is_loaded() and not self.stopping and idle_ok,
                "idleGuard": self.idle_guard.snapshot(peer_safe=peer_safe),
                "freeMemoryBytes": vm.available,
                **({"totalMemoryBytes": total_mem} if isinstance(total_mem, (int, float)) else {}),
                "linkType": detect_link_type(),
                **({"unifiedMemory": known_unified_memory(root)} if engine.get("backend") == "vulkan" else {}),
                "state": self.state, "error": self.error,
                **({"failoverHistory": list(self._failover_history)} if not peer_safe else {}),
                "session": None if not self.head else {
                    "id": self.head["id"], "model": self.head["model"],
                    "context": self.head["context"],
                    "mode": self.head.get("mode", "split"),
                    "decision": self.head.get("decision"),
                    "placementWarnings": self.head.get("placementWarnings", []),
                    "autoFailover": bool(self.head.get("autoFailover", True)),
                    "failover": self.head.get("failover"),
                    "phase": self.head.get("phase", self.state),
                    "elapsedSeconds": round(max(0, self.head.get("endedMono", time.monotonic()) - self.head.get("startedMono", time.monotonic())), 1),
                    "loadSeconds": self.head.get("loadSeconds"),
                    "workers": [{"name": w["node_name"], "sentBytes": w["sent"], "receivedBytes": w["received"],
                                 "modelMiB": w.get("modelMiB", 0)}
                                for w in self.head["workers"]],
                    "placement": [{"device": p["device"], "modelMiB": p["modelMiB"]}
                                  for p in self.head["process"].placement] if self.head.get("process") else [],
                }}

    async def capacity(self, *, fresh: bool = False) -> dict:
        cached = getattr(self, "_capacity_snapshot", None)
        if not fresh and cached and time.monotonic() - cached[0] < 3:
            return cached[1]
        try:
            root, manifest = engine_bundle()
            value = await probe_capacity(root, manifest["backend"])
        except SplitError:
            value = {"budgetMiB": None, "reason": "Native engine is unavailable."}
        self._capacity_snapshot = (time.monotonic(), value)
        return value

    def _loaded_here(self, model: dict, context: int) -> bool:
        runtime = get_runtime()
        try:
            runtime.assert_model_identity(model["id"], model["sha256"])
            return runtime.loaded_n_ctx() >= context
        except Exception:
            return False

    async def selected_peer(self, model: str | None, digest: str | None = None) -> dict | None:
        head = self.head
        if not head or head.get("mode") != "peer" or model not in (None, head["model"]["id"]):
            return None
        if digest and digest != head["model"]["sha256"]:
            raise SplitError("Requested model identity differs from the active placement.", 409)
        if self.state != "ready":
            raise SplitError("The selected peer is unavailable. Run potluck split start again.", 503)
        target = head["peer"]
        peers = [p for p in await household_peers()
                 if (p["mesh_ip"], int(p.get("port") or SPLIT_PEER_PORT), p.get("peer_id")) ==
                    (target["mesh_ip"], int(target.get("port") or SPLIT_PEER_PORT), target.get("peer_id"))]
        matches = await gateway_routing.placement_peers(peers, head["model"], head["context"])
        if self.head is not head or self.state != "ready" or not matches:
            raise SplitError("Selected peer is no longer paired, opted in, or serving this artifact and context. Restart placement.", 503)
        return {**matches[0], "_placement": True, "_placement_model": head["model"]}

    async def install_engine(self, backend: str = "auto", *, force: bool = False):
        async with self.lock:
            if self.head or self.worker or self.stopping:
                raise SplitError("Stop the active split or worker before installing the split engine.", code="split_busy")
            return await asyncio.to_thread(install_pinned_engine, backend, force=force)

    async def discover_workers(self) -> dict:
        """Probe reachable household peers in parallel for split worker readiness."""
        try:
            _, manifest = engine_bundle()
            local_engine = {"available": True, "commit": manifest["commit"], "backend": manifest["backend"]}
        except SplitError:
            local_engine = {"available": False, "commit": PIN["commit"]}

        peers = (await household_peers())[:32]

        async def probe(client: httpx.AsyncClient, peer: dict) -> dict:
            base = {
                "name": peer.get("node_name") or peer["mesh_ip"],
                "meshIp": peer["mesh_ip"],
                "port": int(peer.get("port") or SPLIT_PEER_PORT),
                "transport": peer.get("transport") or "mesh",
                "responding": False,
                "available": False,
                "compatible": False,
                "backend": None,
                "commit": None,
                "rttMs": None,
                "linkType": None,
            }
            if not await paired_host(peer["mesh_ip"]):
                return base
            started = time.monotonic()
            try:
                headers = lan_peers.sign_http_headers(peer, "GET", "/peer/split/status")
                response = await client.get(self._url(peer, "/status"), headers=headers)
                rtt_ms = round((time.monotonic() - started) * 1000.0, 1)
                if response.status_code != 200:
                    return {**base, "rttMs": rtt_ms}
                cap = response.json()
            except (httpx.HTTPError, ValueError):
                return base
            engine = cap.get("engine") if isinstance(cap.get("engine"), dict) else {}
            commit = engine.get("commit")
            backend = engine.get("backend")
            compatible = commit == PIN["commit"]
            available = bool(cap.get("available")) and compatible
            row = {
                **base,
                "responding": True,
                "available": available,
                "compatible": compatible,
                "backend": backend,
                "commit": commit,
                "rttMs": rtt_ms,
                "linkType": cap.get("linkType") if isinstance(cap.get("linkType"), str) else None,
                "freeMemoryBytes": cap.get("freeMemoryBytes"),
                "capacity": cap.get("capacity"),
                **({"totalMemoryBytes": cap["totalMemoryBytes"]} if isinstance(cap.get("totalMemoryBytes"), (int, float)) else {}),
                **({"idleGuard": cap["idleGuard"]} if isinstance(cap.get("idleGuard"), dict) else {}),
            }
            if backend in ("metal", "cpu"):
                row["sharedMemory"] = shared_memory_budget(cap.get("freeMemoryBytes"))
            elif backend == "vulkan" and "unifiedMemory" in cap:
                row["unifiedMemory"] = cap.get("unifiedMemory")
            return row

        workers: list[dict] = []
        if peers:
            async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
                workers = list(await asyncio.gather(*(probe(client, p) for p in peers)))
        ready_count = sum(1 for w in workers if w["available"] and w["compatible"])
        return {
            "schemaVersion": 1,
            "engineCommit": PIN["commit"],
            "localEngine": local_engine,
            "workers": workers,
            "readyCount": ready_count,
        }

    async def enable_worker(
        self,
        enabled: bool,
        *,
        idle_only: bool | None = None,
        idle_after_seconds: int | None = None,
        cpu_threshold_percent: int | None = None,
    ):
        async with self.lock:
            if enabled:
                root, manifest = engine_bundle()
                if manifest["backend"] == "vulkan":
                    await probe_unified_memory(root)
                if get_runtime().is_loaded() or self.head:
                    raise SplitError("Unload the local model before enabling this computer as a split worker.", code="split_model_loaded")
            else:
                await self._stop_worker()
            settings = get_settings().model_copy(deep=True)
            settings.ui[WORKER_KEY] = "true" if enabled else "false"
            if idle_only is not None:
                settings.ui[IDLE_ONLY_KEY] = "true" if idle_only else "false"
            if idle_after_seconds is not None:
                settings.ui[IDLE_AFTER_KEY] = str(clamp_idle_after(idle_after_seconds))
            if cpu_threshold_percent is not None:
                settings.ui[CPU_THRESHOLD_KEY] = str(clamp_cpu_threshold(cpu_threshold_percent))
            save_settings(settings)
            self._sync_idle_guard_settings()
            if enabled and self.idle_guard.enabled:
                decision = await asyncio.to_thread(self.idle_guard.evaluate, self._worker_ignore_pids())
                if decision.should_yield and self.worker:
                    await self._yield_active_worker(decision.reason or "user_active")
            self.start_monitor()
        return self.status()

    async def acquire(self, host: str, request: dict, *, lan_authenticated: bool = False):
        if not lan_authenticated and not await paired_host(host):
            raise SplitError("Split workers accept only current owned mesh members.", 403)
        if request["commit"] != PIN["commit"]:
            raise SplitError("Both machines need the same split engine build.", code="split_engine_mismatch")
        await self.refresh_idle_guard()
        async with self.lock:
            if self.worker and (self.worker["expires"] <= time.monotonic() or not self.enabled()):
                await self._stop_worker()
            if self.worker:
                if self.worker["host"] == host and self.worker["request_id"] == request["request_id"]:
                    return self._lease_response()
                raise SplitError("This split worker is reserved by another session.")
            if self.idle_guard.enabled and self.idle_guard.state == "paused":
                reason_text = human_yield_reason(self.idle_guard.reason)
                raise SplitError(
                    f"Worker is paused while {reason_text} (resumes after {self.idle_guard.idle_after_seconds}s idle).",
                    409,
                    code="split_worker_paused",
                )
            if not self.status()["available"]:
                raise SplitError("Worker is disabled, busy or has no compatible engine.")
            if psutil.virtual_memory().available < 1024 ** 3:
                raise SplitError("Worker needs at least 1 GiB of available system memory.")
            root, manifest = engine_bundle()
            if manifest["backend"] == "vulkan":
                await probe_unified_memory(root)
            async with get_model_lifecycle().command():
                if get_runtime().is_loaded():
                    raise SplitError("Unload this computer's local model before sharing split compute.")
                get_runtime()._split_worker_reserved = True
                port = free_port()
                try:
                    cache_dir = _worker_cache_dir()
                    worker_args = [str(binary(root, "rpc-server")), "--host", "127.0.0.1", "--port", str(port)]
                    worker_env = None
                    if cache_dir is not None:
                        worker_args.append("-c")
                        worker_env = {"LLAMA_CACHE": str(cache_dir)}
                    process = NativeProcess(worker_args, env=worker_env)
                except Exception:
                    get_runtime()._split_worker_reserved = False
                    raise SplitError("Could not start the packaged split worker.", 503) from None
            self.worker = {"host": host, "request_id": request["request_id"], "token": secrets.token_hex(32),
                           "expires": time.monotonic() + LEASE_SECONDS, "process": process,
                           "port": port, "connections": set()}
            self.start_monitor()
            return self._lease_response()

    def _lease_response(self):
        status = self.status()
        return {"lease": self.worker["token"], "ttl": LEASE_SECONDS,
                "freeMemoryBytes": psutil.virtual_memory().available,
                "capacity": getattr(self, "_capacity_snapshot", (None, None))[1],
                **({"unifiedMemory": status["unifiedMemory"]} if "unifiedMemory" in status else {})}

    def authenticate_lease(self, host: str, token: str):
        worker = self.worker
        if not worker or worker["host"] != host or not hmac.compare_digest(worker["token"], token) \
                or worker["expires"] <= time.monotonic() or not self.enabled():
            raise SplitError("Split lease is missing, expired or belongs to another machine.", 403)
        return worker

    async def renew(self, host: str, token: str, *, lan_authenticated: bool = False):
        if not lan_authenticated and not await paired_host(host):
            raise SplitError("Machine is no longer paired.", 403)
        async with self.lock:
            if not self.worker and self._last_yield_notice:
                notice = self._last_yield_notice
                if notice["host"] == host and (time.monotonic() - notice["at"]) <= 60:
                    reason = notice["reason"]
                    raise SplitError(
                        f"Worker yielded to its owner ({human_yield_reason(reason)}).",
                        409,
                        code="split_worker_yielded",
                    )
            worker = self.authenticate_lease(host, token)
            worker["process"].heartbeat()
            worker["expires"] = time.monotonic() + LEASE_SECONDS
        return {"ttl": LEASE_SECONDS}

    async def release(self, host: str, token: str):
        async with self.lock:
            self.authenticate_lease(host, token)
            await self._stop_worker()
        return {"released": True}

    async def _stop_worker(self):
        worker, self.worker = self.worker, None
        if worker:
            for task in tuple(worker["connections"]):
                task.cancel()
            await asyncio.gather(*worker["connections"], return_exceptions=True)
            await asyncio.to_thread(worker["process"].close)
            get_runtime()._split_worker_reserved = False

    async def worker_tunnel(self, websocket, token: str):
        client_host = websocket.client.host if websocket.client else ""
        ws_headers = getattr(websocket, "headers", None) or {}
        has_lan_auth = lan_peers.LAN_PEER_AUTH_HEADER.lower() in {k.lower() for k in ws_headers.keys()}
        lan_peer = lan_peers.verify_ws_request("/peer/split/tunnel", ws_headers, token, client_host)
        cipher = None
        if has_lan_auth:
            if lan_peer is None:
                raise SplitError("Direct LAN split tunnel authentication failed.", 403)
            enc = ws_headers.get(lan_peers.LAN_TUNNEL_ENC_HEADER) or ws_headers.get(lan_peers.LAN_TUNNEL_ENC_HEADER.lower())
            conn_salt = (
                ws_headers.get(lan_peers.LAN_TUNNEL_SALT_HEADER)
                or ws_headers.get(lan_peers.LAN_TUNNEL_SALT_HEADER.lower())
                or ""
            )
            if enc != lan_peers.LAN_TUNNEL_ENC_SCHEME or not conn_salt:
                raise SplitError("Direct LAN split tunnels require AES-256-GCM encryption.", 403)
            host = f"lan:{lan_peer['peer_id']}"
            cipher = lan_peers.TunnelCipher(lan_peer["secret"], token, is_head=False, conn_salt=conn_salt)
        else:
            host = client_host
            if not await paired_host(host):
                raise SplitError("Machine is not paired.", 403)
        worker = self.authenticate_lease(host, token)
        if len(worker["connections"]) >= 8:
            raise SplitError("Too many split connections.", 429)
        task = asyncio.current_task()
        worker["connections"].add(task)
        writer = None
        try:
            await websocket.accept()
            deadline = time.monotonic() + 10
            while True:
                self.authenticate_lease(host, token)
                try:
                    reader, writer = await asyncio.open_connection("127.0.0.1", worker["port"])
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise SplitError("Native worker did not become ready.", 503)
                    await asyncio.sleep(.1)

            async def inbound():
                while True:
                    data = await websocket.receive_bytes()
                    if len(data) > WS_MAX_FRAME_BYTES:
                        raise SplitError("Split frame is too large.", 413)
                    if cipher is not None:
                        data = cipher.decrypt(data)
                    writer.write(data)
                    await writer.drain()

            async def outbound():
                while data := await reader.read(WS_READ_CHUNK_BYTES):
                    await websocket.send_bytes(cipher.encrypt(data) if cipher is not None else data)

            await pipe_pair(inbound(), outbound())
        finally:
            worker["connections"].discard(task)
            if writer:
                writer.close()
                with suppress(Exception):
                    await writer.wait_closed()
            with suppress(Exception):
                await websocket.close()

    @staticmethod
    def _rank_ready_worker(worker: dict) -> tuple:
        backend = worker.get("backend")
        if backend in ("cuda", "metal") or (backend == "vulkan" and worker.get("unifiedMemory") is not True):
            backend_rank = 0
        elif backend == "vulkan":
            backend_rank = 1
        else:
            backend_rank = 2
        link_rank = 0 if worker.get("linkType") == "wired" else (1 if worker.get("transport") == "lan" else 2)
        rtt = float(worker["rttMs"]) if isinstance(worker.get("rttMs"), (int, float)) else 9999.0
        free_mem = int(worker["freeMemoryBytes"]) if isinstance(worker.get("freeMemoryBytes"), (int, float)) else 0
        return (backend_rank, link_rank, rtt, -free_mem, str(worker.get("name") or ""))

    async def _resolve_model_spec(self, model: dict) -> tuple[dict, Path, bool]:
        """Resolve and SHA-256-verify a locked model or ad-hoc installed model."""
        from potluck_local.routers.models import _safe_model_dir

        model_id = str(model.get("id") or "")
        path = _safe_model_dir(model_id) / "model.gguf"
        has_lock = bool(model.get("sha256")) or model.get("sizeBytes") is not None
        try:
            identity = await asyncio.to_thread(artifact_identity, path)
        except OSError:
            if has_lock:
                raise SplitError(
                    "Install the pinned model on this head computer with potluck models sync.",
                    code="split_model_missing",
                ) from None
            raise SplitError(
                f"Model '{model_id}' is not installed on this head computer. Install it with potluck models install {model_id}.",
                code="split_model_missing",
            ) from None
        if has_lock:
            if identity[0] != model.get("sha256") or identity[1][2] != model.get("sizeBytes"):
                raise SplitError("Installed GGUF does not match potluck.lock.", code="split_pin_mismatch")
            return model, path, False
        resolved = {
            "id": model_id,
            "format": "gguf",
            "sha256": identity[0],
            "sizeBytes": identity[1][2],
        }
        return resolved, path, True

    async def plan(self, model: dict, peer_names: list[str] | None, context: int):
        root, manifest = engine_bundle()
        requested_peers = list(peer_names or [])
        if requested_peers and (len(set(requested_peers)) != len(requested_peers) or len(requested_peers) > 3):
            raise SplitError("Select one to three distinct owned workers.", 400)
        resolved, path, ad_hoc = await self._resolve_model_spec(model)
        info = await asyncio.to_thread(read_gguf_model_info, path)
        requirement = split_placement.requirements(resolved["sizeBytes"], info, context)
        capacity = await self.capacity(fresh=True)
        local = {"backend": manifest["backend"], "capacity": capacity}
        auto = not requested_peers
        roster = await household_peers()
        selected = []
        peer = None
        if auto and self._loaded_here(resolved, context):
            decision = {"mode": "local_loaded", "reason": "This exact artifact is already loaded locally with enough context."}
        elif auto:
            budget = split_placement.budget_mib(local)
            if requirement["requiredMiB"] is not None and budget is not None and budget >= requirement["requiredMiB"]:
                decision = split_placement.choose(requirement, local, [])
            else:
                serving = await gateway_routing.placement_peers(roster, resolved, context)
                if serving:
                    peer = serving[0]
                    decision = {"mode": "peer", "reason": "A paired, opted-in machine already serves this exact artifact and context; no weight transfer is needed.",
                                "peerName": peer["node_name"], "scope": "mine", "rttMs": peer["rttMs"]}
                else:
                    discovery = await self.discover_workers()
                    decision = split_placement.choose(requirement, local, discovery.get("workers") or [])
                    requested_peers = [f"{w['meshIp']}:{int(w.get('port') or SPLIT_PEER_PORT)}" for w in decision.pop("workers", [])]
        else:
            decision = {"mode": "split", "reason": "Explicit worker selection; native fitting determines allocation."}
        for name in requested_peers:
            matches = [p for p in roster if name in (p["node_name"], p["mesh_ip"],
                       f"{p['mesh_ip']}:{p.get('port') or SPLIT_PEER_PORT}", p.get("peer_id"))]
            if len(matches) != 1 or not await paired_host(matches[0]["mesh_ip"]):
                raise SplitError("Worker name is missing or ambiguous in the live roster. Run potluck split workers.", code="split_peer_missing")
            selected.append(dict(matches[0]))
        if len({(p["mesh_ip"], int(p.get("port") or SPLIT_PEER_PORT)) for p in selected}) != len(selected):
            raise SplitError("The same machine cannot be selected twice.", 400)
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            for worker in selected:
                try:
                    started = time.monotonic()
                    headers = lan_peers.sign_http_headers(worker, "GET", "/peer/split/status")
                    response = await client.get(self._url(worker, "/status"), headers=headers)
                    cap = response.json()
                    if response.status_code == 200 and cap.get("engine", {}).get("commit") not in (None, PIN["commit"]):
                        raise SplitError("That worker runs a different split engine build. Update both machines.", code="split_engine_mismatch")
                    if response.status_code != 200 or not cap.get("available") or cap.get("engine", {}).get("commit") != PIN["commit"]:
                        raise ValueError()
                    worker.update(backend=cap["engine"].get("backend"), capacity=cap.get("capacity"),
                                  freeMemoryBytes=cap.get("freeMemoryBytes"), unifiedMemory=cap.get("unifiedMemory"),
                                  rttMs=round((time.monotonic() - started) * 1000, 1), linkType=cap.get("linkType"))
                    if worker["backend"] in ("metal", "cpu") or worker.get("unifiedMemory") is True:
                        worker["sharedMemory"] = shared_memory_budget(cap.get("freeMemoryBytes"))
                except (httpx.HTTPError, ValueError, KeyError):
                    raise SplitError("A selected worker is unavailable. Unload its model and enable worker sharing.", code="split_peer_unavailable") from None
        if auto and selected:
            # A discovery snapshot is not a reservation. Recheck the selected set.
            checked = split_placement.choose(requirement, local,
                [{**w, "available": True, "compatible": True} for w in selected])
            if checked["mode"] != "split" or len(checked["workers"]) != len(selected):
                raise SplitError("Capacity changed during planning. Retry placement.", code="split_capacity_insufficient")
        budget = split_placement.budget_mib(local)
        advisory = advise_split(model_size_bytes=resolved["sizeBytes"], gguf_info=info, context=context,
            head_backend=manifest["backend"], head_free_memory_bytes=(budget + 2048) * 1048576 if budget is not None else None,
            head_gpu_free_bytes=(budget + 768) * 1048576 if budget is not None else None,
            workers=selected, head_unified=known_unified_memory(root))
        if decision["mode"] in ("local", "local_loaded", "peer"):
            advisory["recommendation"] = "use_peer" if peer else "use_local"
        if advisory["recommendation"] == "split_gpu" and (manifest["backend"] == "cpu" or any(w.get("backend") == "cpu" for w in selected)):
            advisory["recommendation"] = "split_mixed"
        advisory.update(headBudgetMiB=split_placement.budget_mib(local), **requirement)
        return {"model": resolved, "context": context, "workers": selected, "peer": peer,
                "mode": decision["mode"], "decision": decision, "requirements": requirement,
                "autoSelectedPeers": auto, "modelSource": "installed" if ad_hoc else "lockfile",
                "engineCommit": PIN["commit"], "advisory": advisory,
                "note": "Capacity is an estimate with headroom, not a reservation. Native allocation is verified after loading; no speedup is promised."}

    @staticmethod
    def _url(worker, suffix):
        host = str(worker["mesh_ip"])
        port = int(worker.get("port") or SPLIT_PEER_PORT)
        formatted = f"[{host}]" if ":" in host and not host.startswith("[") else host
        return f"http://{formatted}:{port}/peer/split{suffix}"

    async def start(self, model, peer_names, context, *, auto_failover: bool = True):
        requested_peers = list(peer_names or [])
        async with self.lock:
            if self.head and self.state in ("failed", "stopped"):
                await self._cleanup_head(self.head)
                self.head = None
            if (
                self.head
                and self.state in ("loading", "ready", "recovering")
                and self.head["model"]["id"] == model.get("id")
                and (not model.get("sha256") or self.head["model"].get("sha256") == model.get("sha256"))
                and self.head["context"] == context
                and (not requested_peers or self.head.get("selection") == sorted(requested_peers))
            ):
                return self.status()
            if self.head or self.worker or self.stopping:
                raise SplitError("Stop the current split before starting another.", code="split_busy")
            plan = await self.plan(model, requested_peers, context)
            selection = (
                sorted(requested_peers)
                if requested_peers
                else sorted(f"{p['mesh_ip']}:{int(p.get('port') or SPLIT_PEER_PORT)}" for p in plan["workers"])
            )
            self.head = {**plan, "id": str(uuid4()), "process": None, "adapter": None,
                         "selection": selection, "startedMono": time.monotonic(), "phase": "reserving",
                         "mode": plan.get("mode", "split"), "autoFailover": bool(auto_failover), "failoverCount": 0, "failover": None,
                         "workers": [{**p, "sent": 0, "received": 0, "lease": None, "server": None,
                                      "connections": set()} for p in plan["workers"]]}
            self.state, self.error = "loading", None
            self.start_monitor()
            if self.head["mode"] in ("peer", "local_loaded"):
                self.state = "ready"
                self.head["phase"] = "ready"
                self.head["loadSeconds"] = 0
            else:
                self.load_task = asyncio.create_task(self._load(self.head))
        return self.status()

    async def _head_tunnel(self, worker, reader, writer):
        task = asyncio.current_task()
        worker["connections"].add(task)
        try:
            url = self._url(worker, "/tunnel").replace("http:", "ws:", 1)
            extra_headers = {"Authorization": "Bearer " + worker["lease"]}
            cipher = None
            if worker.get("transport") == "lan":
                stored = lan_peers.find_peer_by_id(str(worker.get("peer_id") or ""))
                if stored is None:
                    raise SplitError("Paired LAN peer credentials are missing.", 403)
                ws_headers = lan_peers.sign_ws_headers(worker, "/peer/split/tunnel", worker["lease"])
                extra_headers.update(ws_headers)
                cipher = lan_peers.TunnelCipher(
                    stored["secret"],
                    worker["lease"],
                    is_head=True,
                    conn_salt=ws_headers[lan_peers.LAN_TUNNEL_SALT_HEADER],
                )
            async with websockets.connect(url, extra_headers=extra_headers,
                    compression=None, open_timeout=WS_OPEN_TIMEOUT, close_timeout=2,
                    ping_interval=WS_PING_INTERVAL, ping_timeout=WS_PING_TIMEOUT, max_size=WS_MAX_FRAME_BYTES) as ws:
                async def outbound():
                    while data := await reader.read(WS_READ_CHUNK_BYTES):
                        worker["sent"] += len(data)
                        await ws.send(cipher.encrypt(data) if cipher is not None else data)
                async def inbound():
                    async for data in ws:
                        if not isinstance(data, bytes):
                            raise SplitError("Invalid split frame.", 502)
                        if cipher is not None:
                            data = cipher.decrypt(data)
                        worker["received"] += len(data)
                        writer.write(data)
                        await writer.drain()
                await pipe_pair(outbound(), inbound())
        except (Exception, asyncio.CancelledError):
            pass  # native EOF fails the head; health/lease monitor stops the group
        finally:
            worker["connections"].discard(task)
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()

    async def _load(self, head):
        try:
            async with asyncio.timeout(LOAD_SECONDS):
                endpoints: list[str] = []
                if head["workers"]:
                    async with httpx.AsyncClient(timeout=15, trust_env=False) as client:
                        for worker in head["workers"]:
                            lease_payload = {"commit": PIN["commit"], "request_id": head["id"]}
                            if worker.get("transport") == "lan":
                                lease_bytes = json.dumps(lease_payload, separators=(",", ":")).encode("utf-8")
                                lease_headers = {
                                    "Content-Type": "application/json",
                                    **lan_peers.sign_http_headers(worker, "POST", "/peer/split/lease", lease_bytes),
                                }
                                response = await client.post(
                                    self._url(worker, "/lease"), content=lease_bytes, headers=lease_headers
                                )
                            else:
                                response = await client.post(self._url(worker, "/lease"), json=lease_payload)
                            if response.status_code != 200:
                                raise SplitError("Could not reserve an owned worker.")
                            lease = response.json()
                            worker["capacity"] = lease.get("capacity")
                            worker["lease"] = lease["lease"]
                            worker["freeMemoryBytes"] = lease.get("freeMemoryBytes")
                            if "unifiedMemory" in lease:
                                worker["unifiedMemory"] = lease["unifiedMemory"]
                            worker["server"] = await asyncio.start_server(
                                lambda r, w, peer=worker: self._head_tunnel(peer, r, w), "127.0.0.1", 0)
                    endpoints = [f"127.0.0.1:{w['server'].sockets[0].getsockname()[1]}" for w in head["workers"]]
                root, manifest = engine_bundle()
                memory_args = (
                    await probe_fit_arguments(root, endpoints,
                        {str(w["server"].sockets[0].getsockname()[1]): w for w in head["workers"]})
                    if endpoints else (["--n-gpu-layers", "0"] if manifest["backend"] == "cpu"
                                       else await probe_fit_arguments(root, [], {}))
                )
                if head.get("autoSelectedPeers") and head.get("requirements", {}).get("known"):
                    fresh = await self.capacity(fresh=True)
                    split_placement.choose(head["requirements"], {"capacity": fresh},
                        [{**w, "available": True, "compatible": True} for w in head["workers"]])
                from potluck_local.routers.models import _safe_model_dir
                path = _safe_model_dir(head["model"]["id"]) / "model.gguf"
                if head.get("mode") == "local_fallback":
                    info = await asyncio.to_thread(read_gguf_model_info, path)
                    split_placement.choose(split_placement.requirements(head["model"]["sizeBytes"], info, head["context"]),
                                           {"capacity": await self.capacity(fresh=True)}, [])
                port, key = free_port(), secrets.token_hex(32)
                async with get_model_lifecycle().command():
                    runtime = get_runtime()
                    if runtime.is_loaded():
                        raise SplitError("Unload the head's current model before starting a split.")
                    # Keep other model commands out until the new process has
                    # loaded and its original pinned file has been rechecked.
                    slot_cache = await asyncio.to_thread(slot_cache_for, head, manifest, path)
                    head["slotCache"] = slot_cache
                    process = NativeProcess(head_arguments(root, path, port, head["context"],
                        get_settings().runtime.threads or 4, endpoints, memory_args,
                        slot_cache.slot_dir if slot_cache else None, manifest.get("features", ())),
                        env={"LLAMA_API_KEY": key})
                    head["process"] = process
                    head["phase"] = "loading"
                    loop = asyncio.get_running_loop()
                    def closed():
                        with suppress(RuntimeError):
                            loop.call_soon_threadsafe(lambda: asyncio.create_task(self._adapter_closed(head)))
                    adapter = SplitModel(process, port, key, closed, lambda: prompt_guard.gguf_protected_tokens(path), slot_cache,
                                         lambda: prompt_guard.gguf_marker_tokens(path))
                    head["adapter"] = adapter
                    async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
                        while True:
                            process.heartbeat()
                            try:
                                response = await client.get(adapter.base + "/health", headers=adapter.headers)
                                if response.status_code == 200:
                                    break
                            except httpx.HTTPError:
                                pass
                            await asyncio.sleep(.25)
                    head["phase"] = "verifying"
                    identity = await asyncio.to_thread(artifact_identity, path)
                    if identity[0] != head["model"]["sha256"] or identity[1][2] != head["model"]["sizeBytes"]:
                        raise SplitError("The pinned model changed while loading.")
                    # RPC buffers plus transport activity prove remote placement;
                    # warm rpc-server -c reloads transfer tensor hashes rather than
                    # full weights, while a silently local load leaves modelMiB == 0.
                    for worker in head["workers"]:
                        port = worker["server"].sockets[0].getsockname()[1]
                        worker["modelMiB"] = sum(p["modelMiB"] for p in process.placement
                                                 if p.get("rpcPort") == port and p["device"] == "RPC")
                    if head["workers"] and not all(w["sent"] > 0 and w["received"] > 0 and w["modelMiB"] > 0 for w in head["workers"]):
                        raise SplitError("Engine did not place work on every selected worker. Free memory on the selected workers or select workers with more available memory, then start again.")
                    cpu_mib = sum(p["modelMiB"] for p in process.placement if p["device"] == "CPU")
                    head["placementWarnings"] = (["Native allocation reports CPU model buffers as well as device buffers. These counters do not prove full GPU residency."]
                                                 if manifest["backend"] != "cpu" and cpu_mib > 1 else [])
                    await runtime.install_split_async(adapter, path, head["model"]["id"], identity, head["context"])
                    get_model_lifecycle().remember(None)
                    head["loadSeconds"] = round(time.monotonic() - head["startedMono"], 1)
                    if head.get("failover"):
                        head["failover"]["status"] = "recovered"
                        head["failover"]["recoverySeconds"] = round(
                            time.monotonic() - head.get("failoverStartedMono", head["startedMono"]), 1
                        )
                        logger.info(
                            "split_auto_failover_recovered strategy=%s seconds=%.1f",
                            head["failover"].get("strategy"),
                            head["failover"]["recoverySeconds"],
                        )
                    head["phase"] = "ready"
                    self.state = "ready"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if head.get("failover"):
                head["failover"]["status"] = "failed"
                yielded_list = ", ".join(head["failover"].get("yieldedWorkers") or ())
                self.error = (
                    f"{yielded_list} yielded to its owner and automatic fallback could not reload the model. "
                    "Start again when idle — warm SSD cache makes reload fast."
                )
                self.state = "stopped"
            else:
                self.error = str(exc) if isinstance(exc, SplitError) else "Split loading failed. Check workers, engine compatibility and free device memory."
                self.state = "failed"
            await self._cleanup_head(head)

    async def _probe_yielded_workers(self, head) -> list[tuple[dict, str]]:
        """Check whether any leased worker explicitly yielded to its owner."""
        yielded: list[tuple[dict, str]] = []
        workers_with_lease = [w for w in head.get("workers") or () if w.get("lease")]
        if not workers_with_lease:
            return yielded
        async with httpx.AsyncClient(timeout=2.5, trust_env=False) as client:
            for worker in workers_with_lease:
                try:
                    response = await client.post(
                        self._url(worker, "/lease/renew"),
                        headers={
                            "Authorization": "Bearer " + worker["lease"],
                            **lan_peers.sign_http_headers(worker, "POST", "/peer/split/lease/renew"),
                        },
                    )
                except httpx.HTTPError:
                    continue
                if response.status_code == 409:
                    detail = ""
                    with suppress(Exception):
                        payload = response.json()
                        if isinstance(payload, dict):
                            detail = str(payload.get("detail") or "")
                    yielded.append((worker, detail or "Worker yielded to its owner."))
        return yielded

    async def _trigger_failover(self, head, yielded: list[tuple[dict, str]]) -> bool:
        """Self-heal after an idle-only worker yields: rebalance to idle peers or fall back locally.

        Caller MUST hold self.lock.
        """
        if self.load_task and not self.load_task.done():
            self.load_task.cancel()
            await asyncio.gather(self.load_task, return_exceptions=True)

        yielded_names = [w["node_name"] for w, _ in yielded]
        yielded_targets = {
            (str(w["mesh_ip"]), int(w.get("port") or SPLIT_PEER_PORT))
            for w, _ in yielded
        }
        reason_detail = yielded[0][1] or "Worker yielded to its owner."

        if not head.get("autoFailover", True) or head.get("failoverCount", 0) >= MAX_AUTO_FAILOVERS:
            self.state = "stopped"
            self.error = f"{', '.join(yielded_names)}: {reason_detail} Start again when idle — warm SSD cache makes reload fast."
            await self._cleanup_head(head)
            return False

        attempt = head.get("failoverCount", 0) + 1
        started_mono = time.monotonic()
        head["failingOver"] = True
        event = {
            "attempt": attempt,
            "yieldedWorkers": yielded_names,
            "reason": reason_detail,
            "strategy": None,
            "targetWorkers": [],
            "recoverySeconds": None,
            "status": "recovering",
            "at": round(time.time(), 1),
        }
        self.state = "recovering"
        self.error = None
        head["phase"] = "recovering"
        head["failover"] = event
        self._failover_history.append(event)
        if len(self._failover_history) > 8:
            self._failover_history = self._failover_history[-8:]

        # Release surviving leases FIRST so remaining healthy peers report available=True to discovery.
        await self._cleanup_head(head)

        surviving_targets = {
            (str(w["mesh_ip"]), int(w.get("port") or SPLIT_PEER_PORT))
            for w in head.get("workers") or ()
            if (str(w["mesh_ip"]), int(w.get("port") or SPLIT_PEER_PORT)) not in yielded_targets
        }
        target_count = max(1, min(3, len(head.get("workers") or ())))

        def _candidate_key(candidate: dict) -> tuple[str, int]:
            return (str(candidate.get("meshIp") or ""), int(candidate.get("port") or SPLIT_PEER_PORT))

        def _candidate_target(candidate: dict) -> str:
            host, port = _candidate_key(candidate)
            return f"{host}:{port}"

        replacement_plan = None
        try:
            discovery = await self.discover_workers()
            candidates = [
                w for w in discovery.get("workers") or ()
                if w.get("available") and w.get("compatible") and _candidate_key(w) not in yielded_targets
            ]
            candidates.sort(
                key=lambda w: (
                    0 if _candidate_key(w) in surviving_targets else 1,
                    0 if w.get("linkType") == "wired" else 1,
                    float(w["rttMs"]) if isinstance(w.get("rttMs"), (int, float)) else 9999.0,
                )
            )
            replacement_targets = [_candidate_target(w) for w in candidates[:target_count]]
            if replacement_targets:
                if head.get("autoSelectedPeers"):
                    picked = split_placement.choose(head["requirements"],
                        {"capacity": await self.capacity(fresh=True)}, candidates)
                    replacement_targets = [_candidate_target(w) for w in picked["workers"]]
                    if picked["mode"] == "local":
                        replacement_targets = []
                    if replacement_targets:
                        replacement_plan = await self.plan(head["model"], replacement_targets, head["context"])
                        replacement_plan.update(autoSelectedPeers=True, requirements=head["requirements"],
                                                decision={k: v for k, v in picked.items() if k != "workers"})
                else:
                    replacement_plan = await self.plan(head["model"], replacement_targets, head["context"])
        except Exception:  # noqa: BLE001 - fall through to local fallback cleanly
            logger.warning("split_auto_failover_peer_discovery_failed", exc_info=True)
            replacement_plan = None

        if replacement_plan:
            event["strategy"] = "peer_rebalance"
            event["targetWorkers"] = [w["node_name"] for w in replacement_plan["workers"]]
            new_head = {
                **replacement_plan,
                "id": str(uuid4()),
                "process": None,
                "adapter": None,
                "selection": sorted(
                    f"{w['mesh_ip']}:{int(w.get('port') or SPLIT_PEER_PORT)}"
                    for w in replacement_plan["workers"]
                ),
                "startedMono": started_mono,
                "phase": "recovering",
                "mode": "split",
                "autoFailover": True,
                "failoverCount": attempt,
                "failover": event,
                "failoverStartedMono": started_mono,
                "workers": [{**p, "sent": 0, "received": 0, "lease": None, "server": None,
                             "connections": set()} for p in replacement_plan["workers"]],
            }
        else:
            event["strategy"] = "local_fallback"
            event["targetWorkers"] = []
            new_head = {
                "model": head["model"],
                "context": head["context"],
                "workers": [],
                "engineCommit": PIN["commit"],
                "id": str(uuid4()),
                "process": None,
                "adapter": None,
                "selection": [],
                "startedMono": started_mono,
                "phase": "recovering",
                "mode": "local_fallback",
                "autoFailover": True,
                "failoverCount": attempt,
                "failover": event,
                "failoverStartedMono": started_mono,
            }

        logger.info(
            "split_auto_failover_started attempt=%d strategy=%s yielded=%s targets=%s",
            attempt,
            event["strategy"],
            yielded_names,
            event["targetWorkers"],
        )
        self.head = new_head
        self.state = "loading"
        self.load_task = asyncio.create_task(self._load(new_head))
        return True

    async def _adapter_closed(self, head):
        async with self.lock:
            if head.get("failingOver"):
                return
            if self.head is head and self.state == "ready":
                if head.get("autoFailover", True) and head.get("workers"):
                    yielded = await self._probe_yielded_workers(head)
                    if yielded:
                        await self._trigger_failover(head, yielded)
                        return
                self.error = head["adapter"].failure
                self.state = "failed" if self.error else "stopped"
                await self._cleanup_head(head)

    async def stop(self):
        async with self.lock:
            head = self.head
            self.state = "stopping"
            if self.load_task and not self.load_task.done():
                self.load_task.cancel()
                await asyncio.gather(self.load_task, return_exceptions=True)
            if head:
                await self._cleanup_head(head)
            self.head = None
            self.state, self.error = "idle", None
        return self.status()

    async def _cleanup_head(self, head):
        head.setdefault("endedMono", time.monotonic())
        head["phase"] = self.state
        adapter = head.get("adapter")
        if adapter:
            await asyncio.to_thread(adapter.close)
            await get_runtime().release_split_async(adapter)
        elif head.get("process"):
            await asyncio.to_thread(head["process"].close)
        if head.get("slotCache") and not adapter:
            head["slotCache"].close()  # the adapter closes its own
        async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
            for worker in head["workers"]:
                if worker.get("server"):
                    worker["server"].close()
                    await worker["server"].wait_closed()
                tasks = list(worker["connections"])
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                if worker.get("lease"):
                    with suppress(Exception):
                        await client.delete(
                            self._url(worker, "/lease"),
                            headers={
                                "Authorization": "Bearer " + worker["lease"],
                                **lan_peers.sign_http_headers(worker, "DELETE", "/peer/split/lease"),
                            },
                        )
                    worker["lease"] = None

    async def _renew_head_leases(
        self, workers_snapshot: list[tuple[dict, str]]
    ) -> tuple[list[tuple[dict, str]], SplitError | None]:
        """Renew leased workers concurrently outside self.lock so control routes stay responsive."""
        yielded_workers: list[tuple[dict, str]] = []
        lost_error: SplitError | None = None

        async def _renew_one(client: httpx.AsyncClient, worker: dict, lease_token: str):
            response = await client.post(
                self._url(worker, "/lease/renew"),
                headers={
                    "Authorization": "Bearer " + lease_token,
                    **lan_peers.sign_http_headers(worker, "POST", "/peer/split/lease/renew"),
                },
            )
            if response.status_code == 409:
                detail = ""
                with suppress(Exception):
                    payload = response.json()
                    if isinstance(payload, dict):
                        detail = str(payload.get("detail") or "")
                return ("yielded", worker, detail or "Worker yielded to its owner.")
            if response.status_code != 200:
                return ("lost", worker, SplitError("A worker lease was lost.", 503))
            return ("ok", worker, None)

        async with httpx.AsyncClient(timeout=4, trust_env=False) as client:
            results = await asyncio.gather(
                *(_renew_one(client, worker, lease_token) for worker, lease_token in workers_snapshot),
                return_exceptions=True,
            )
        for item in results:
            if isinstance(item, BaseException):
                if isinstance(item, asyncio.CancelledError):
                    raise item
                lost_error = item if isinstance(item, SplitError) else SplitError("A worker lease was lost.", 503)
                continue
            kind, worker, payload = item
            if kind == "yielded":
                yielded_workers.append((worker, payload))
            elif kind == "lost":
                lost_error = payload
        return yielded_workers, lost_error

    async def _fail_active_head_locked(self, exc: Exception) -> None:
        """Tear down an active head on monitor failure. Caller MUST hold self.lock."""
        if self.head and self.state in ("loading", "ready"):
            if self.load_task and not self.load_task.done():
                self.load_task.cancel()
                await asyncio.gather(self.load_task, return_exceptions=True)
            if isinstance(exc, SplitError) and exc.code == "split_worker_yielded":
                self.state, self.error = "stopped", str(exc)
            else:
                self.state, self.error = (
                    "failed",
                    "A split worker or engine stopped responding. Start again after restoring the worker.",
                )
            await self._cleanup_head(self.head)

    async def _monitor_tick(self) -> None:
        # Sample idle sensors outside the lock so OS probes never stall requests.
        self._sync_idle_guard_settings()
        decision = None
        if self.enabled() and self.idle_guard.enabled:
            with suppress(Exception):
                decision = await asyncio.to_thread(self.idle_guard.evaluate, self._worker_ignore_pids())

        renew_head = None
        renew_head_id = None
        renew_snapshot: list[tuple[dict, str]] = []

        # Phase 1: check worker/head state and snapshot leases under self.lock without blocking on HTTP renewals.
        async with self.lock:
            try:
                if self.worker:
                    if decision is not None and decision.should_yield:
                        await self._yield_active_worker(decision.reason or "user_active")
                    elif self.worker["expires"] <= time.monotonic() or not self.enabled():
                        await self._stop_worker()
                    else:
                        self.worker["process"].heartbeat()
                head = self.head
                if head and self.state in ("loading", "ready"):
                    if head.get("mode") == "peer":
                        await self.selected_peer(head["model"]["id"], head["model"]["sha256"])
                    elif head.get("mode") == "local_loaded" and not self._loaded_here(head["model"], head["context"]):
                        raise SplitError("The reused local model is no longer loaded with the selected identity and context.", 503)
                    if head.get("adapter") and head["adapter"].closed:
                        if head.get("autoFailover", True) and head.get("workers"):
                            yielded = await self._probe_yielded_workers(head)
                            if yielded:
                                await self._trigger_failover(head, yielded)
                                return
                        self.error = head["adapter"].failure
                        self.state = "failed" if self.error else "stopped"
                        await self._cleanup_head(head)
                        return
                    if head.get("process"):
                        head["process"].heartbeat()
                    now_mono = time.monotonic()
                    if head["workers"] and now_mono - self._last_renew_mono >= 5.0:
                        self._last_renew_mono = now_mono
                        renew_snapshot = [
                            (worker, worker["lease"])
                            for worker in head["workers"]
                            if worker.get("lease")
                        ]
                        if renew_snapshot:
                            renew_head = head
                            renew_head_id = head.get("id")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self.worker:
                    await self._stop_worker()
                await self._fail_active_head_locked(exc)
                return

        if not renew_snapshot:
            return

        # Phase 2: perform HTTP /lease/renew calls outside self.lock.
        yielded_workers, lost_error = await self._renew_head_leases(renew_snapshot)

        # Phase 3: re-acquire self.lock and verify the same head session is still active before acting.
        async with self.lock:
            if (
                self.head is not renew_head
                or (renew_head_id is not None and self.head.get("id") != renew_head_id)
                or self.state not in ("loading", "ready")
            ):
                return
            try:
                if yielded_workers:
                    await self._trigger_failover(renew_head, yielded_workers)
                elif lost_error is not None:
                    raise lost_error
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self._fail_active_head_locked(exc)

    async def _monitor(self):
        while not self.stopping:
            interval = 1.0 if (self.idle_guard.enabled or self.worker is not None) else 5.0
            await asyncio.sleep(interval)
            await self._monitor_tick()

    async def close(self):
        self.stopping = True
        if self.monitor_task:
            self.monitor_task.cancel()
            await asyncio.gather(self.monitor_task, return_exceptions=True)
        await self.stop()
        async with self.lock:
            await self._stop_worker()


_manager = None


def get_split_manager():
    global _manager
    if _manager is None:
        _manager = SplitManager()
    return _manager
