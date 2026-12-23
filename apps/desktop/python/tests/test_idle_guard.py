"""Tests for idle-only auto-yielding split workers (IdleGuard + SplitManager)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from potluck_local.services.idle_guard import (
    CPU_THRESHOLD_KEY,
    EXTERNAL_GPU_MIB_THRESHOLD,
    IDLE_AFTER_KEY,
    IDLE_ONLY_KEY,
    MIN_FREE_MEMORY_BYTES,
    IdleGuard,
    read_external_gpu_busy,
    read_input_idle_seconds,
)
from potluck_local.services.split_manager import SplitManager, WORKER_KEY
from potluck_local.services.split_native import PIN, SplitError


def test_idle_guard_disabled_allows_worker():
    guard = IdleGuard(
        sample_input_idle=lambda: 0.0,
        sample_external_cpu=lambda _: 99.0,
        sample_external_gpu=lambda _: True,
        sample_free_memory=lambda: 100,
    )
    decision = guard.evaluate()
    assert decision.state == "off"
    assert decision.allow_worker is True
    assert decision.should_yield is False
    assert guard.snapshot()["enabled"] is False


def test_idle_guard_yields_instantly_on_user_input_and_resumes_when_idle():
    idle_seconds = 180.0
    guard = IdleGuard(
        sample_input_idle=lambda: idle_seconds,
        sample_external_cpu=lambda _: 5.0,
        sample_external_gpu=lambda _: False,
        sample_free_memory=lambda: 8 * 1024 ** 3,
    )
    guard.configure(enabled=True, idle_after_seconds=60)

    d1 = guard.evaluate()
    assert d1.state == "ready"
    assert d1.allow_worker is True
    assert d1.should_yield is False

    # Owner touches keyboard or mouse -> instant pause & yield.
    idle_seconds = 1.2
    d2 = guard.evaluate()
    assert d2.state == "paused"
    assert d2.allow_worker is False
    assert d2.should_yield is True
    assert d2.reason == "user_active"

    # Owner steps away past threshold -> automatic resume.
    idle_seconds = 62.0
    d3 = guard.evaluate()
    assert d3.state == "ready"
    assert d3.allow_worker is True
    assert d3.reason is None


def test_idle_guard_cpu_hysteresis_avoids_single_spike_flap():
    cpu = 85.0
    guard = IdleGuard(
        sample_input_idle=lambda: None,  # headless Linux server
        sample_external_cpu=lambda _: cpu,
        sample_external_gpu=lambda _: False,
        sample_free_memory=lambda: 8 * 1024 ** 3,
    )
    guard.configure(enabled=True, cpu_threshold_percent=65)

    # First spike does not flap immediately.
    d1 = guard.evaluate()
    assert d1.state == "ready"
    assert d1.should_yield is False

    # Sustained second consecutive spike yields cleanly.
    d2 = guard.evaluate()
    assert d2.state == "paused"
    assert d2.should_yield is True
    assert d2.reason == "high_cpu_load"

    # CPU drops back -> resumes cleanly.
    cpu = 12.0
    d3 = guard.evaluate()
    assert d3.state == "ready"
    assert d3.allow_worker is True


def test_idle_guard_yields_on_external_gpu_and_low_memory():
    ext_gpu = True
    free_mem = 8 * 1024 ** 3
    guard = IdleGuard(
        sample_input_idle=lambda: None,
        sample_external_cpu=lambda _: 10.0,
        sample_external_gpu=lambda _: ext_gpu,
        sample_free_memory=lambda: free_mem,
    )
    guard.configure(enabled=True)

    d1 = guard.evaluate()
    assert d1.state == "paused"
    assert d1.reason == "external_gpu_load"

    ext_gpu = False
    free_mem = MIN_FREE_MEMORY_BYTES - 1
    d2 = guard.evaluate()
    assert d2.state == "paused"
    assert d2.reason == "low_memory"


def test_read_external_gpu_busy_ignores_potluck_pids(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/nvidia-smi" if name == "nvidia-smi" else None)

    def fake_run(*_args, **_kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout=f"1111, {EXTERNAL_GPU_MIB_THRESHOLD + 2000}\n2222, 120\n",
        )

    monkeypatch.setattr("subprocess.run", fake_run)
    # Our own rpc-server PID 1111 is ignored; tiny 120 MiB compositor PID 2222 is under threshold.
    assert read_external_gpu_busy({1111}) is False
    # If PID 1111 is NOT ours, it triggers yield immediately.
    assert read_external_gpu_busy({9999}) is True


def test_peer_safe_snapshot_hides_host_cpu_and_gpu_details():
    guard = IdleGuard(
        sample_input_idle=lambda: 15.0,
        sample_external_cpu=lambda _: 42.0,
        sample_external_gpu=lambda _: False,
        sample_free_memory=lambda: 8 * 1024 ** 3,
    )
    guard.configure(enabled=True, idle_after_seconds=60, cpu_threshold_percent=70)
    guard.evaluate()
    guard.record_yield("user_active", 37.4)

    full = guard.snapshot(peer_safe=False)
    peer = guard.snapshot(peer_safe=True)
    assert full["externalCpuPercent"] == 42.0
    assert full["cpuThresholdPercent"] == 70
    assert full["yieldCount"] == 1
    assert full["lastYieldMs"] == 37.4
    assert "externalCpuPercent" not in peer
    assert "cpuThresholdPercent" not in peer
    assert peer["state"] == "paused"
    assert peer["reason"] == "user_active"
    assert peer["yieldCount"] == 1


@pytest.mark.asyncio
async def test_split_manager_idle_only_pauses_acquire_and_yields_active_worker(monkeypatch):
    ui: dict[str, str] = {}

    class FakeSettings:
        def __init__(self, ui_map):
            self.ui = ui_map

        def model_copy(self, deep=False):
            return FakeSettings(dict(self.ui))

    def fake_get_settings():
        return FakeSettings(ui)

    def fake_save_settings(new_settings):
        ui.clear()
        ui.update(new_settings.ui)

    runtime = SimpleNamespace(is_loaded=lambda: False, _split_worker_reserved=False)
    monkeypatch.setattr("potluck_local.services.split_manager.get_settings", fake_get_settings)
    monkeypatch.setattr("potluck_local.services.split_manager.save_settings", fake_save_settings)
    monkeypatch.setattr("potluck_local.services.split_manager.get_runtime", lambda: runtime)
    monkeypatch.setattr(
        "potluck_local.services.split_manager.engine_bundle",
        lambda: ("/fake", {"commit": PIN["commit"], "backend": "metal", "features": []}),
    )
    monkeypatch.setattr("potluck_local.services.split_manager.paired_host", AsyncMock(return_value=True))

    idle_secs = 2.0
    mgr = SplitManager()
    mgr.idle_guard = IdleGuard(
        sample_input_idle=lambda: idle_secs,
        sample_external_cpu=lambda _: 5.0,
        sample_external_gpu=lambda _: False,
        sample_free_memory=lambda: 8 * 1024 ** 3,
    )
    mgr.start_monitor = lambda: None  # keep test deterministic without background loop

    # Enable idle-only while owner is active -> available=False and acquire fails with 409 split_worker_paused.
    status = await mgr.enable_worker(True, idle_only=True, idle_after_seconds=30, cpu_threshold_percent=70)
    assert ui[WORKER_KEY] == "true"
    assert ui[IDLE_ONLY_KEY] == "true"
    assert ui[IDLE_AFTER_KEY] == "30"
    assert ui[CPU_THRESHOLD_KEY] == "70"
    assert status["available"] is False
    assert status["idleGuard"]["state"] == "paused"
    assert status["idleGuard"]["reason"] == "user_active"

    with pytest.raises(SplitError) as exc_info:
        await mgr.acquire("100.64.0.9", {"commit": PIN["commit"], "request_id": "req-1"})
    assert exc_info.value.status == 409
    assert exc_info.value.code == "split_worker_paused"

    # Owner steps away -> available becomes True.
    idle_secs = 45.0
    await mgr.refresh_idle_guard()
    assert mgr.status()["available"] is True
    assert mgr.status()["idleGuard"]["state"] == "ready"

    # Simulate an active leased worker, then owner returns -> instant yield + 409 split_worker_yielded on renew!
    fake_proc = MagicMock()
    fake_proc.process = SimpleNamespace(pid=42424)
    mgr.worker = {
        "host": "100.64.0.9",
        "request_id": "req-1",
        "token": "secret-token",
        "expires": 999999999.0,
        "process": fake_proc,
        "port": 55555,
        "connections": set(),
    }
    runtime._split_worker_reserved = True

    idle_secs = 0.5
    await mgr.refresh_idle_guard()
    assert mgr.worker is None
    assert runtime._split_worker_reserved is False
    fake_proc.close.assert_called_once()
    assert mgr.idle_guard.yield_count == 1
    assert mgr.idle_guard.last_yield_ms is not None
    assert mgr.idle_guard.last_yield_reason == "user_active"

    with pytest.raises(SplitError) as renew_exc:
        await mgr.renew("100.64.0.9", "secret-token")
    assert renew_exc.value.status == 409
    assert renew_exc.value.code == "split_worker_yielded"


def test_real_input_idle_probe_does_not_crash():
    # On macOS this reads real IOHIDSystem HIDIdleTime; on Linux/headless it returns float or None.
    value = read_input_idle_seconds()
    assert value is None or (isinstance(value, float) and value >= 0.0)


def test_head_arguments_supports_local_fallback_without_rpc():
    from pathlib import Path
    from potluck_local.services.split_manager import head_arguments

    args = head_arguments(
        Path("/engine"), Path("/models/m.gguf"), 9999, 8192, 4, [], [], features=("ctx-checkpoints-device",)
    )
    assert "--rpc" not in args
    assert "--split-mode" not in args
    assert "--ctx-checkpoints-device" in args


@pytest.mark.asyncio
async def test_auto_failover_rebalances_to_idle_peer_then_falls_back_locally(monkeypatch):
    from potluck_local.services.split_manager import SplitManager

    mgr = SplitManager()
    mgr.start_monitor = lambda: None
    cleaned = []
    loaded_heads = []

    async def fake_cleanup(head):
        cleaned.append(head["id"])

    async def fake_load(head):
        loaded_heads.append(head)
        head["phase"] = "ready"
        if head.get("failover"):
            head["failover"]["status"] = "recovered"
            head["failover"]["recoverySeconds"] = 4.2
        mgr.state = "ready"

    monkeypatch.setattr(mgr, "_cleanup_head", fake_cleanup)
    monkeypatch.setattr(mgr, "_load", fake_load)

    # Case 1: Backup idle peer available -> peer_rebalance.
    monkeypatch.setattr(
        mgr,
        "discover_workers",
        AsyncMock(
            return_value={
                "workers": [
                    {
                        "name": "macbook-pro",
                        "meshIp": "100.64.0.10",
                        "available": False,
                        "compatible": True,
                        "linkType": "wifi",
                        "rttMs": 4.0,
                    },
                    {
                        "name": "win-vulkan",
                        "meshIp": "100.64.0.12",
                        "available": True,
                        "compatible": True,
                        "linkType": "wired",
                        "rttMs": 1.2,
                    },
                ]
            }
        ),
    )
    monkeypatch.setattr(
        mgr,
        "plan",
        AsyncMock(
            return_value={
                "model": {"id": "qwen3.8-27b", "sha256": "a" * 64, "sizeBytes": 1000},
                "context": 8192,
                "workers": [{"node_name": "win-vulkan", "mesh_ip": "100.64.0.12", "backend": "vulkan"}],
                "engineCommit": PIN["commit"],
            }
        ),
    )

    original_head = {
        "id": "head-1",
        "model": {"id": "qwen3.8-27b", "sha256": "a" * 64, "sizeBytes": 1000},
        "context": 8192,
        "mode": "split",
        "autoFailover": True,
        "failoverCount": 0,
        "workers": [{"node_name": "macbook-pro", "mesh_ip": "100.64.0.10", "lease": "tok-1"}],
    }
    mgr.head = original_head
    mgr.state = "ready"

    async with mgr.lock:
        ok = await mgr._trigger_failover(
            original_head,
            [(original_head["workers"][0], "Worker yielded to its owner (owner activity).")],
        )
    assert ok is True
    assert mgr.load_task is not None
    await mgr.load_task
    assert cleaned == ["head-1"]
    assert mgr.state == "ready"
    assert mgr.head["mode"] == "split"
    assert [w["node_name"] for w in mgr.head["workers"]] == ["win-vulkan"]
    assert mgr.head["failover"]["strategy"] == "peer_rebalance"
    assert mgr.head["failover"]["targetWorkers"] == ["win-vulkan"]
    assert mgr.head["failover"]["status"] == "recovered"
    assert len(mgr._failover_history) == 1

    # Case 2: Remaining peer yields and NO other idle peers remain -> local_fallback!
    monkeypatch.setattr(mgr, "discover_workers", AsyncMock(return_value={"workers": []}))
    second_head = mgr.head
    async with mgr.lock:
        ok2 = await mgr._trigger_failover(
            second_head,
            [(second_head["workers"][0], "Worker yielded to its owner (external GPU workload).")],
        )
    assert ok2 is True
    await mgr.load_task
    assert mgr.state == "ready"
    assert mgr.head["mode"] == "local_fallback"
    assert mgr.head["workers"] == []
    assert mgr.head["failover"]["strategy"] == "local_fallback"
    assert mgr.head["failover"]["attempt"] == 2
    assert len(mgr._failover_history) == 2

    # Case 3: autoFailover=False -> stops cleanly without launching replacement.
    disabled_head = {
        "id": "head-disabled",
        "model": {"id": "qwen3.8-27b", "sha256": "a" * 64, "sizeBytes": 1000},
        "context": 8192,
        "mode": "split",
        "autoFailover": False,
        "failoverCount": 0,
        "workers": [{"node_name": "macbook-pro", "mesh_ip": "100.64.0.10", "lease": "tok-2"}],
    }
    mgr.head = disabled_head
    mgr.state = "ready"
    async with mgr.lock:
        ok3 = await mgr._trigger_failover(
            disabled_head,
            [(disabled_head["workers"][0], "Worker yielded to its owner (owner activity).")],
        )
    assert ok3 is False
    assert mgr.state == "stopped"
    assert "macbook-pro" in (mgr.error or "")


@pytest.mark.asyncio
async def test_adapter_closed_triggers_failover_when_worker_yielded(monkeypatch):
    from potluck_local.services.split_manager import SplitManager

    mgr = SplitManager()
    mgr.start_monitor = lambda: None
    head = {
        "id": "head-adapter",
        "model": {"id": "qwen3.8-27b", "sha256": "a" * 64, "sizeBytes": 1000},
        "context": 8192,
        "mode": "split",
        "autoFailover": True,
        "failoverCount": 0,
        "adapter": SimpleNamespace(failure="EOF"),
        "workers": [{"node_name": "macbook-pro", "mesh_ip": "100.64.0.10", "lease": "tok-1"}],
    }
    mgr.head = head
    mgr.state = "ready"

    probe_mock = AsyncMock(return_value=[(head["workers"][0], "Worker yielded to its owner.")])
    failover_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(mgr, "_probe_yielded_workers", probe_mock)
    monkeypatch.setattr(mgr, "_trigger_failover", failover_mock)

    await mgr._adapter_closed(head)
    probe_mock.assert_awaited_once_with(head)
    failover_mock.assert_awaited_once()


def test_read_external_cpu_percent_caches_process_handles_and_avoids_self_yield(monkeypatch):
    """Potluck's own high-CPU rpc-server is subtracted across ticks; external CPU load still yields."""
    from potluck_local.services import idle_guard

    idle_guard.reset_process_cache()

    class FakeProcess:
        def __init__(self, pid: int):
            self.pid = pid
            self._primed = False
            self._ct = 1000.0 + pid

        def create_time(self) -> float:
            return self._ct

        def is_running(self) -> bool:
            return True

        def cpu_percent(self, interval=None) -> float:
            # Mirrors real psutil: first call on a new Process instance always returns 0.0.
            if not self._primed:
                self._primed = True
                return 0.0
            # Simulate Potluck's rpc-server using 300% across 4 logical CPUs (75% of host).
            return 300.0 if self.pid == 7777 else 0.0

    monkeypatch.setattr(idle_guard.psutil, "cpu_count", lambda logical=True: 4)
    monkeypatch.setattr(idle_guard.psutil, "Process", FakeProcess)

    host_total = 80.0
    monkeypatch.setattr(idle_guard.psutil, "cpu_percent", lambda interval=None: host_total)

    guard = IdleGuard(
        sample_input_idle=lambda: None,
        sample_external_cpu=idle_guard.read_external_cpu_percent,
        sample_external_gpu=lambda _: False,
        sample_free_memory=lambda: 8 * 1024**3,
    )
    guard.configure(enabled=True, cpu_threshold_percent=65)

    # Tick 1 primes rpc-server handle (0.0 subtraction -> 80% external, 1st hysteresis tick -> still ready).
    d1 = guard.evaluate({7777})
    assert d1.should_yield is False and d1.state == "ready"

    # Tick 2 reuses cached Process handle -> subtracts 75% own CPU -> only 5% external -> NO false yield!
    d2 = guard.evaluate({7777})
    assert d2.should_yield is False and d2.state == "ready"
    assert guard.external_cpu_percent == 5.0

    # Tick 3+: an external process drives host CPU to 100% while rpc-server is quiet -> yields after 2 ticks!
    host_total = 95.0
    idle_guard.reset_process_cache()
    monkeypatch.setattr(
        idle_guard.psutil,
        "Process",
        lambda pid: SimpleNamespace(
            create_time=lambda: 2000.0,
            is_running=lambda: True,
            cpu_percent=lambda interval=None: 0.0,
        ),
    )
    assert guard.evaluate({7777}).should_yield is False  # tick 1 of external load
    d_yield = guard.evaluate({7777})  # tick 2 of external load -> yield!
    assert d_yield.should_yield is True and d_yield.reason == "high_cpu_load"
    idle_guard.reset_process_cache()


def test_read_external_gpu_busy_detects_nvidia_graphics_apps_and_noop_when_missing(monkeypatch):
    """Should-fail/yield: external NVIDIA graphics apps (G / C+G) trigger yield; missing nvidia-smi is False."""
    # 1. No nvidia-smi -> gracefully False
    monkeypatch.setattr("shutil.which", lambda name: None)
    assert read_external_gpu_busy({1111}) is False

    # 2. Compute query empty, but pmon reports Blender (G, 1420 MiB) and our rpc-server (C, 4096 MiB)
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/nvidia-smi" if name == "nvidia-smi" else None)

    def fake_run(cmd, **_kwargs):
        if "pmon" in cmd:
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    "# gpu         pid   type     fb   ccpm    command\n"
                    "# Idx           #    C/G     MB     MB    name\n"
                    "    0        1111      C   4096      -    rpc-server\n"
                    f"    0        5555      G   {EXTERNAL_GPU_MIB_THRESHOLD + 900}      -    blender\n"
                ),
            )
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr("subprocess.run", fake_run)
    # External graphics app PID 5555 triggers yield while ignoring our PID 1111
    assert read_external_gpu_busy({1111}) is True
    # If PID 5555 were also ignored, no external GPU app exceeds threshold
    assert read_external_gpu_busy({1111, 5555}) is False
