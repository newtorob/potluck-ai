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
