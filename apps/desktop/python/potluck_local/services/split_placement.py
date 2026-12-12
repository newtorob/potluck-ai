"""Deterministic admission estimates for owned-machine model placement."""
from __future__ import annotations

from itertools import combinations
import math

from .split_memory import shared_memory_budget
from .split_native import SplitError
from .split_topology import estimate_memory_mib


def budget_mib(machine: dict) -> int | None:
    capacity = machine.get("capacity")
    if isinstance(capacity, dict):
        value = capacity.get("budgetMiB")
        return value if type(value) is int and value >= 0 else None
    # Older peers can report shared RAM, but host RAM is never dedicated VRAM.
    if machine.get("backend") in ("metal", "cpu") or (
        machine.get("backend") == "vulkan" and machine.get("unifiedMemory") is True
    ):
        shared = shared_memory_budget(machine.get("freeMemoryBytes"))
        return shared["budgetMiB"] if shared else None
    return None


def rank(machine: dict) -> tuple:
    backend = machine.get("backend")
    gpu = backend in ("cuda", "metal") or backend == "vulkan" and machine.get("unifiedMemory") is not True
    rtt = machine.get("rttMs")
    rtt = rtt if type(rtt) in (int, float) and math.isfinite(rtt) and rtt >= 0 else 9999
    return (0 if gpu else 1 if backend == "vulkan" else 2,
            0 if machine.get("linkType") == "wired" else 1, rtt,
            str(machine.get("name") or machine.get("node_name") or ""), str(machine.get("meshIp") or ""))


def requirements(size: int, info: dict, context: int) -> dict:
    estimate = estimate_memory_mib(size, info, context)
    # Fit operates on whole layers. Reserve one average layer per extra device,
    # plus 10% for allocator/layout variation; working memory is already included.
    layers = info.get("block_count")
    known = not estimate["kvEstimated"] and type(layers) is int and layers > 0
    return {**estimate, "known": known,
            "requiredMiB": math.ceil(estimate["estimatedTotalMiB"] * 1.1) if known else None,
            "perWorkerMiB": math.ceil(size / 1048576 / layers) + 512 if known else None}


def choose(requirement: dict, local: dict, workers: list[dict]) -> dict:
    """Prefer local, then the smallest sufficient subset (at most three peers)."""
    need = requirement.get("requiredMiB")
    if need is None:
        raise SplitError("Model memory requirements are unknown. Use explicit --peer selections to request native fitting.",
                         code="split_capacity_unknown")
    local_budget = budget_mib(local)
    if local_budget is None:
        raise SplitError("Local device capacity is unknown. Check the native engine and GPU driver.",
                         code="split_capacity_unknown")
    if local_budget >= need:
        return {"mode": "local", "workers": [], "requiredMiB": need, "budgetMiB": local_budget,
                "reason": "The model and requested context fit locally with headroom; no network workers are needed."}
    ready = sorted((w for w in workers if w.get("available") and w.get("compatible")
                    and budget_mib(w) is not None and budget_mib(w) > requirement["perWorkerMiB"]), key=rank)
    # A roster can contain both LAN and mesh routes to the same named computer.
    # Be conservative with duplicate names rather than count its memory twice.
    unique = {}
    for worker in ready:
        key = worker.get("name") or worker.get("node_name") or worker.get("meshIp") or worker.get("mesh_ip")
        unique.setdefault(key, worker)
    ready = list(unique.values())
    for count in range(1, min(3, len(ready)) + 1):
        for group in combinations(ready, count):
            budget = local_budget + sum(budget_mib(w) for w in group)
            required = need + count * requirement["perWorkerMiB"]
            if budget >= required:
                return {"mode": "split", "workers": list(group), "requiredMiB": required, "budgetMiB": budget,
                        "reason": f"Smallest sufficient group: {count} worker(s), ranked by backend, wired link and measured response latency."}
    unknown = any(w.get("available") and w.get("compatible") and budget_mib(w) is None for w in workers)
    raise SplitError("No group of up to three ready workers has enough measured capacity for this model and context. "
                     "Free memory, lower --context or install a smaller model." +
                     (" Some ready workers have unknown device memory; update their runtime or GPU driver." if unknown else ""),
                     code="split_capacity_unknown" if unknown else "split_capacity_insufficient")
