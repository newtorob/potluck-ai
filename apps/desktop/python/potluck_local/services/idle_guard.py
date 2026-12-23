"""Cross-platform idle-only auto-yield watchdog for Potluck split workers.

Allows Macs, Linux workstations, and Windows PCs to join a split pool only while
their owner is idle — and immediately tear down rpc-server + free VRAM the moment
the owner resumes input, launches an external GPU workload, or drives sustained
host CPU/memory pressure.

All OS sensors are read-only, bounded by short timeouts, and fail safely without
requiring elevated privileges.
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Callable

import psutil

logger = logging.getLogger(__name__)

IDLE_ONLY_KEY = "potluck.split_worker_idle_only"
IDLE_AFTER_KEY = "potluck.split_worker_idle_after_seconds"
CPU_THRESHOLD_KEY = "potluck.split_worker_cpu_threshold"

DEFAULT_IDLE_AFTER_SECONDS = 120
MIN_IDLE_AFTER_SECONDS = 5
MAX_IDLE_AFTER_SECONDS = 3600

DEFAULT_CPU_THRESHOLD_PERCENT = 65
MIN_CPU_THRESHOLD_PERCENT = 20
MAX_CPU_THRESHOLD_PERCENT = 95

MIN_FREE_MEMORY_BYTES = 2 * 1024 ** 3
EXTERNAL_GPU_MIB_THRESHOLD = 512
HIGH_CPU_CONSECUTIVE_TICKS = 2

REASON_LABELS: dict[str, str] = {
    "user_active": "owner active",
    "external_gpu_load": "external GPU app running",
    "high_cpu_load": "host CPU busy",
    "low_memory": "low available memory",
}

_HID_IDLE_RE = re.compile(r'"HIDIdleTime"\s*=\s*(\d+)')


def human_yield_reason(reason: str | None) -> str:
    if not reason:
        return "owner active"
    return REASON_LABELS.get(reason, reason.replace("_", " "))


def clamp_idle_after(value: int | str | None) -> int:
    try:
        parsed = int(value) if value is not None else DEFAULT_IDLE_AFTER_SECONDS
    except (TypeError, ValueError):
        return DEFAULT_IDLE_AFTER_SECONDS
    return max(MIN_IDLE_AFTER_SECONDS, min(MAX_IDLE_AFTER_SECONDS, parsed))


def clamp_cpu_threshold(value: int | str | None) -> int:
    try:
        parsed = int(value) if value is not None else DEFAULT_CPU_THRESHOLD_PERCENT
    except (TypeError, ValueError):
        return DEFAULT_CPU_THRESHOLD_PERCENT
    return max(MIN_CPU_THRESHOLD_PERCENT, min(MAX_CPU_THRESHOLD_PERCENT, parsed))


def read_input_idle_seconds() -> float | None:
    """Seconds since last keyboard/mouse/trackpad input, or None on headless hosts."""
    if sys.platform == "darwin":
        return _darwin_idle_seconds()
    if sys.platform == "win32":
        return _win32_idle_seconds()
    if sys.platform.startswith("linux"):
        return _linux_idle_seconds()
    return None


def _darwin_idle_seconds() -> float | None:
    ioreg = shutil.which("ioreg") or "/usr/sbin/ioreg"
    if not os.path.exists(ioreg):
        return None
    try:
        proc = subprocess.run(
            [ioreg, "-c", "IOHIDSystem", "-d", "4"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if proc.returncode != 0:
            return None
        match = _HID_IDLE_RE.search(proc.stdout)
        if not match:
            return None
        return max(0.0, int(match.group(1)) / 1_000_000_000.0)
    except Exception:  # noqa: BLE001
        return None


def _win32_idle_seconds() -> float | None:
    try:
        import ctypes

        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

        lii = LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            return None
        tick = ctypes.windll.kernel32.GetTickCount()
        elapsed_ms = (tick - lii.dwTime) & 0xFFFFFFFF
        return max(0.0, elapsed_ms / 1000.0)
    except Exception:  # noqa: BLE001
        return None


def _linux_idle_seconds() -> float | None:
    # X11 desktop session with xprintidle installed.
    xprintidle = shutil.which("xprintidle")
    if xprintidle and os.environ.get("DISPLAY"):
        try:
            proc = subprocess.run(
                [xprintidle],
                capture_output=True,
                text=True,
                timeout=1.0,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip().isdigit():
                return max(0.0, int(proc.stdout.strip()) / 1000.0)
        except Exception:  # noqa: BLE001
            pass

    # systemd-logind graphical session idle hint (covers Wayland + X11 when exported).
    loginctl = shutil.which("loginctl")
    session_id = os.environ.get("XDG_SESSION_ID")
    if loginctl and session_id:
        try:
            proc = subprocess.run(
                [loginctl, "show-session", session_id, "-p", "IdleHint", "-p", "IdleSinceHintMonotonic", "--value"],
                capture_output=True,
                text=True,
                timeout=1.0,
                check=False,
            )
            if proc.returncode == 0:
                lines = [line.strip() for line in proc.stdout.splitlines()]
                if len(lines) >= 2:
                    idle_hint, since_us = lines[0].lower(), lines[1]
                    if idle_hint == "no":
                        return 0.0
                    if idle_hint == "yes" and since_us.isdigit() and int(since_us) > 0:
                        now_us = time.monotonic() * 1_000_000.0
                        return max(0.0, (now_us - int(since_us)) / 1_000_000.0)
        except Exception:  # noqa: BLE001
            pass

    # Headless Linux server (e.g. SSH GPU box): no desktop input stream to guard.
    return None


_proc_cache_lock = threading.Lock()
_proc_cache: dict[int, tuple[float, psutil.Process]] = {}


def reset_process_cache() -> None:
    """Clear cached psutil.Process instances (for tests)."""
    with _proc_cache_lock:
        _proc_cache.clear()


def _nvidia_compute_apps_busy(nvidia_smi: str, ignore_pids: set[int]) -> bool:
    proc = subprocess.run(
        [
            nvidia_smi,
            "--query-compute-apps=pid,used_memory",
            "--format=csv,noheader,nounits",
        ],
        capture_output=True,
        text=True,
        timeout=1.5,
        check=False,
    )
    if proc.returncode != 0:
        return False
    for line in proc.stdout.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
            used_mib = float(parts[1])
        except ValueError:
            continue
        if pid in ignore_pids:
            continue
        if used_mib >= EXTERNAL_GPU_MIB_THRESHOLD:
            return True
    return False


def _nvidia_pmon_apps_busy(nvidia_smi: str, ignore_pids: set[int]) -> bool:
    """Detect external NVIDIA graphics (G / C+G) and compute apps via `nvidia-smi pmon`."""
    proc = subprocess.run(
        [nvidia_smi, "pmon", "-c", "1", "-s", "m"],
        capture_output=True,
        text=True,
        timeout=1.5,
        check=False,
    )
    if proc.returncode != 0:
        return False
    for line in proc.stdout.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        # Format: gpu_idx pid type fb [ccpm] command
        if len(parts) < 4:
            continue
        app_type = parts[2].upper()
        if app_type not in ("G", "C", "C+G"):
            continue
        try:
            pid = int(parts[1])
        except ValueError:
            continue
        if pid in ignore_pids:
            continue
        if parts[3] == "-":
            continue
        try:
            used_mib = float(parts[3])
        except ValueError:
            continue
        if used_mib >= EXTERNAL_GPU_MIB_THRESHOLD:
            return True
    return False


def read_external_gpu_busy(ignore_pids: set[int]) -> bool:
    """Return True if a non-Potluck compute or graphics process holds significant GPU VRAM."""
    nvidia_smi = shutil.which("nvidia-smi")
    if not nvidia_smi:
        return False
    try:
        if _nvidia_compute_apps_busy(nvidia_smi, ignore_pids):
            return True
        return _nvidia_pmon_apps_busy(nvidia_smi, ignore_pids)
    except Exception:  # noqa: BLE001
        return False


def read_external_cpu_percent(ignore_pids: set[int]) -> float:
    """Host CPU utilization excluding Potluck's own sidecar and rpc-server processes.

    Caches psutil.Process instances keyed by (pid, create_time) across ticks so
    `proc.cpu_percent(interval=None)` reports true delta utilization instead of
    always returning 0.0 on a freshly constructed Process handle.
    """
    try:
        total = float(psutil.cpu_percent(interval=None))
        cpus = max(1, psutil.cpu_count(logical=True) or 1)
        own = 0.0
        with _proc_cache_lock:
            # Prune PIDs no longer in the ignore set so exited workers do not leak.
            for stale in [pid for pid in _proc_cache if pid not in ignore_pids]:
                _proc_cache.pop(stale, None)
            for pid in ignore_pids:
                try:
                    cached = _proc_cache.get(pid)
                    if cached is not None:
                        cached_ct, proc = cached
                        if proc.is_running() and proc.create_time() == cached_ct:
                            own += float(proc.cpu_percent(interval=None)) / cpus
                            continue
                        _proc_cache.pop(pid, None)
                    proc = psutil.Process(pid)
                    ct = proc.create_time()
                    # First call primes psutil's internal baseline for this handle.
                    own += float(proc.cpu_percent(interval=None)) / cpus
                    _proc_cache[pid] = (ct, proc)
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    _proc_cache.pop(pid, None)
                    continue
        return max(0.0, min(100.0, total - own))
    except Exception:  # noqa: BLE001
        return 0.0


def read_free_memory_bytes() -> int:
    return int(psutil.virtual_memory().available)


@dataclass(frozen=True)
class IdleDecision:
    state: str  # "off" | "ready" | "paused"
    allow_worker: bool
    should_yield: bool
    reason: str | None = None


class IdleGuard:
    """Stateful hysteresis watchdog for idle-only split worker auto-yielding."""

    def __init__(
        self,
        *,
        sample_input_idle: Callable[[], float | None] = read_input_idle_seconds,
        sample_external_cpu: Callable[[set[int]], float] = read_external_cpu_percent,
        sample_external_gpu: Callable[[set[int]], bool] = read_external_gpu_busy,
        sample_free_memory: Callable[[], int] = read_free_memory_bytes,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._sample_input_idle = sample_input_idle
        self._sample_external_cpu = sample_external_cpu
        self._sample_external_gpu = sample_external_gpu
        self._sample_free_memory = sample_free_memory
        self._clock = clock

        self.enabled: bool = False
        self.idle_after_seconds: int = DEFAULT_IDLE_AFTER_SECONDS
        self.cpu_threshold_percent: int = DEFAULT_CPU_THRESHOLD_PERCENT

        self.state: str = "off"
        self.reason: str | None = None
        self.input_idle_seconds: float | None = None
        self.external_cpu_percent: float = 0.0
        self.external_gpu_busy: bool = False
        self.consecutive_high_cpu: int = 0
        self.yield_count: int = 0
        self.last_yield_ms: float | None = None
        self.last_yield_reason: str | None = None
        self.last_checked_mono: float = 0.0

    def configure(
        self,
        *,
        enabled: bool,
        idle_after_seconds: int | None = None,
        cpu_threshold_percent: int | None = None,
    ) -> None:
        self.enabled = bool(enabled)
        if idle_after_seconds is not None:
            self.idle_after_seconds = clamp_idle_after(idle_after_seconds)
        if cpu_threshold_percent is not None:
            self.cpu_threshold_percent = clamp_cpu_threshold(cpu_threshold_percent)
        if not self.enabled:
            self.state = "off"
            self.reason = None
            self.consecutive_high_cpu = 0

    def evaluate(self, ignore_pids: set[int] | None = None) -> IdleDecision:
        if not self.enabled:
            self.state = "off"
            self.reason = None
            self.consecutive_high_cpu = 0
            return IdleDecision(state="off", allow_worker=True, should_yield=False, reason=None)

        pids = set(ignore_pids or ())
        pids.add(os.getpid())

        input_idle = self._sample_input_idle()
        ext_gpu_busy = bool(self._sample_external_gpu(pids))
        ext_cpu = float(self._sample_external_cpu(pids))
        free_mem = int(self._sample_free_memory())

        self.input_idle_seconds = round(input_idle, 1) if input_idle is not None else None
        self.external_gpu_busy = ext_gpu_busy
        self.external_cpu_percent = round(ext_cpu, 1)
        self.last_checked_mono = self._clock()

        if ext_cpu >= self.cpu_threshold_percent:
            self.consecutive_high_cpu += 1
        else:
            self.consecutive_high_cpu = 0

        reason: str | None = None
        if input_idle is not None and input_idle < self.idle_after_seconds:
            reason = "user_active"
        elif ext_gpu_busy:
            reason = "external_gpu_load"
        elif free_mem < MIN_FREE_MEMORY_BYTES:
            reason = "low_memory"
        elif self.consecutive_high_cpu >= HIGH_CPU_CONSECUTIVE_TICKS:
            reason = "high_cpu_load"

        if reason is not None:
            self.state = "paused"
            self.reason = reason
            return IdleDecision(state="paused", allow_worker=False, should_yield=True, reason=reason)

        self.state = "ready"
        self.reason = None
        return IdleDecision(state="ready", allow_worker=True, should_yield=False, reason=None)

    def record_yield(self, reason: str, release_ms: float) -> None:
        self.yield_count += 1
        self.last_yield_ms = round(max(0.0, release_ms), 1)
        self.last_yield_reason = reason

    def snapshot(self, *, peer_safe: bool = False) -> dict:
        data: dict = {
            "enabled": self.enabled,
            "state": self.state if self.enabled else "off",
            "reason": self.reason if self.enabled else None,
            "idleAfterSeconds": self.idle_after_seconds,
            "yieldCount": self.yield_count,
            "lastYieldMs": self.last_yield_ms,
        }
        if self.input_idle_seconds is not None:
            data["inputIdleSeconds"] = self.input_idle_seconds
        if not peer_safe:
            data["cpuThresholdPercent"] = self.cpu_threshold_percent
            data["externalCpuPercent"] = self.external_cpu_percent
            data["externalGpuBusy"] = self.external_gpu_busy
            data["lastYieldReason"] = self.last_yield_reason
        return data
