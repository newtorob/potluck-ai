"""Physics-aware topology advisory for managed mixed-GPU splits.

Gives honest, quantitative feedback at `potluck split plan` time before loading
weights:
  - Estimates total memory (GGUF weights + KV cache at requested context + compute overhead)
  - Tells the user plainly when the model already fits locally on the head GPU
    (splitting across a network will only add latency, not speed)
  - Flags CPU-only workers, non-Metal unified-memory iGPUs, Wi-Fi/high-RTT links,
    and predicted CPU layer spill (which disables llama.cpp pipeline parallelism)

Pure, deterministic and torch-free; never invents device memory figures.
"""
from __future__ import annotations

import shutil
import subprocess
from typing import Any

from .llama_backend import kv_cache_bytes
from .split_memory import MIB, VRAM_HEADROOM_MIB, shared_memory_budget

COMPUTE_OVERHEAD_MIB = 512.0
HIGH_RTT_MS = 15.0
HIGH_CONTEXT_TOKENS = 16384


def probe_local_cuda_free_bytes() -> int | None:
    """Best-effort fast free VRAM reading on NVIDIA hosts via nvidia-smi. Never raises."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    try:
        proc = subprocess.run(
            [exe, "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode != 0:
            return None
        values = [int(line.strip()) for line in proc.stdout.splitlines() if line.strip().isdigit()]
        return max(values) * MIB if values else None
    except Exception:  # noqa: BLE001
        return None


def estimate_memory_mib(model_size_bytes: int, gguf_info: dict[str, int] | None, context: int) -> dict[str, Any]:
    """Estimate weights + KV cache + compute overhead in MiB for a given context."""
    model_mib = round(max(0, model_size_bytes) / MIB, 1)
    kv = kv_cache_bytes(gguf_info or {}, context) if gguf_info else None
    if kv is not None and kv > 0:
        kv_mib = round(kv / MIB, 1)
        kv_estimated = False
    else:
        # Fallback when GGUF metadata cannot be read (e.g. non-GGUF test stubs):
        # assume ~192 MiB per 4K context (typical 8B–32B GQA model at f16 KV).
        kv_mib = round(max(64.0, (context / 4096.0) * 192.0), 1)
        kv_estimated = True
    total_mib = round(model_mib + kv_mib + COMPUTE_OVERHEAD_MIB, 1)
    return {
        "estimatedModelMiB": model_mib,
        "estimatedKvMiB": kv_mib,
        "estimatedOverheadMiB": COMPUTE_OVERHEAD_MIB,
        "estimatedTotalMiB": total_mib,
        "kvEstimated": kv_estimated,
    }


def _head_budget_mib(
    head_backend: str,
    head_free_memory_bytes: int | None,
    head_gpu_free_bytes: int | None,
    head_unified: bool | None,
) -> int | None:
    if head_backend in ("metal", "cpu") or (head_backend == "vulkan" and head_unified is True):
        shared = shared_memory_budget(head_free_memory_bytes)
        return shared["budgetMiB"] if shared else None
    if head_backend in ("cuda", "vulkan") and isinstance(head_gpu_free_bytes, int) and head_gpu_free_bytes > 0:
        return max(0, (head_gpu_free_bytes // MIB) - VRAM_HEADROOM_MIB)
    return None


def _gib(mib: float) -> str:
    return f"{mib / 1024:.2f} GiB"


def advise_split(
    *,
    model_size_bytes: int,
    gguf_info: dict[str, int] | None,
    context: int,
    head_backend: str,
    head_free_memory_bytes: int | None,
    head_gpu_free_bytes: int | None = None,
    head_unified: bool | None = None,
    workers: list[dict[str, Any]],
) -> dict[str, Any]:
    """Produce an honest topology recommendation and warnings for a split plan."""
    mem = estimate_memory_mib(model_size_bytes, gguf_info, context)
    total_mib: float = mem["estimatedTotalMiB"]
    model_mib: float = mem["estimatedModelMiB"]
    kv_mib: float = mem["estimatedKvMiB"]

    head_budget = _head_budget_mib(head_backend, head_free_memory_bytes, head_gpu_free_bytes, head_unified)
    warnings: list[str] = []

    # Check if every worker has a known shared-memory budget (Metal/CPU/unified Vulkan).
    worker_budgets: list[int] = []
    all_worker_budgets_known = True
    for w in workers:
        shared = w.get("capacity") or w.get("sharedMemory")
        if isinstance(shared, dict) and isinstance(shared.get("budgetMiB"), int):
            worker_budgets.append(shared["budgetMiB"])
        else:
            all_worker_budgets_known = False

    recommendation = "split_gpu"
    if head_backend != "cpu" and head_budget is not None and total_mib <= head_budget:
        recommendation = "use_local"
        warnings.append(
            f"This model (~{_gib(total_mib)} at {context} context) already fits on this head computer "
            f"(~{_gib(head_budget)} budget). Running locally avoids network latency and will be faster than splitting."
        )
    elif head_budget is not None and all_worker_budgets_known:
        combined = head_budget + sum(worker_budgets)
        if combined < total_mib:
            recommendation = "insufficient_memory" if combined < model_mib * 0.5 else "split_partial_cpu"
            warnings.append(
                f"Estimated memory (~{_gib(total_mib)}) exceeds known combined budget (~{_gib(combined)}). "
                "Overflow layers will spill to CPU, which disables GPU pipeline parallelism across the split."
            )

    for w in workers:
        name = w.get("node_name") or w.get("mesh_ip") or "worker"
        backend = w.get("backend")
        if backend == "cpu":
            warnings.append(
                f"Worker '{name}' uses CPU backend; token generation will be significantly slower than a GPU worker."
            )
        elif backend == "vulkan" and w.get("unifiedMemory") is True:
            warnings.append(
                f"Worker '{name}' is a shared-memory Vulkan iGPU; memory bandwidth is much lower than a discrete GPU or Apple Silicon Metal."
            )
        rtt = w.get("rttMs")
        if isinstance(rtt, (int, float)) and rtt >= HIGH_RTT_MS:
            warnings.append(
                f"Worker '{name}' measured {rtt:.1f} ms round-trip latency. Every generated token crosses the network; wired LAN (<2 ms) is strongly recommended."
            )
        if w.get("linkType") == "wifi":
            warnings.append(
                f"Worker '{name}' is on Wi-Fi. First load transfers weights over wireless (subsequent loads reuse the worker's local RPC disk cache); wired Ethernet lowers per-token latency."
            )

    if context >= HIGH_CONTEXT_TOKENS and kv_mib >= 1024:
        warnings.append(
            f"Context size {context} adds ~{_gib(kv_mib)} of KV cache on top of {_gib(model_mib)} of weights."
        )

    return {
        "recommendation": recommendation,
        **mem,
        "headBackend": head_backend,
        "headBudgetMiB": head_budget,
        "warnings": warnings,
    }
