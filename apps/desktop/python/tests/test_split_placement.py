import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from potluck_local.services import split_placement as placement, split_manager as sm, gateway_routing as gr
from potluck_local.services.split_memory import capacity_from_inventory
from potluck_local.services.split_native import SplitError

INFO = {"block_count": 32, "attention.head_count_kv": 8, "attention.key_length": 128, "attention.value_length": 128}
MODEL = {"id": "model", "sha256": "a" * 64, "sizeBytes": 8 * 1024**3}


def machine(name, budget, **kw):
    return {"name": name, "meshIp": name, "backend": "cuda", "capacity": {"budgetMiB": budget},
            "available": True, "compatible": True, "rttMs": 1, "linkType": "wired", **kw}


def test_local_context_and_minimum_worker_count():
    short = placement.requirements(MODEL["sizeBytes"], INFO, 2048)
    long = placement.requirements(MODEL["sizeBytes"], INFO, 32768)
    assert placement.choose(short, machine("head", 11000), [])["mode"] == "local"
    assert placement.choose(long, machine("head", 11000), [machine("small", 3000), machine("large", 8000)])["workers"][0]["name"] == "large"
    group = placement.choose(long, machine("head", 3000), [machine("a", 5500), machine("b", 5500), machine("c", 5500)])
    assert len(group["workers"]) == 3
    with pytest.raises(SplitError, match="No group"):
        placement.choose(long, machine("head", 0), [machine(str(i), 4000) for i in range(4)])


def test_filters_and_ties_are_stable_and_never_use_host_ram_for_vram():
    req = {"requiredMiB": 8000, "perWorkerMiB": 1000}
    ignored = [machine("busy", 30000, available=False), machine("old", 30000, compatible=False),
               machine("unknown", None, freeMemoryBytes=128 * 1024**3)]
    a, b = machine("a", 8000), machine("b", 8000)
    assert placement.choose(req, machine("head", 2000), [b, *ignored, a])["workers"] == [a]
    assert placement.choose(req, machine("head", 2000), [a, *ignored, b])["workers"] == [a]
    assert placement.budget_mib({"backend": "cuda", "freeMemoryBytes": 128 * 1024**3}) is None
    with pytest.raises(SplitError) as err:
        placement.choose(req, machine("head", None), [a])
    assert err.value.code == "split_capacity_unknown"


def test_capacity_uses_native_free_headroom_and_shared_memory_once():
    cuda = "CUDA0: card (12000 MiB, 9000 MiB free)\nCUDA1: card (12000 MiB, 8000 MiB free)"
    assert capacity_from_inventory(cuda, "cuda", 128 * 1024**3)["budgetMiB"] == 17000 - 768 * 2
    metal = "MTL0: apple (16000 MiB, 12000 MiB free)\nMTL1: apple (16000 MiB, 12000 MiB free)"
    assert capacity_from_inventory(metal, "metal", 8 * 1024**3)["budgetMiB"] == 6144
    assert capacity_from_inventory("Available devices: (none)", "cuda", 128 * 1024**3)["budgetMiB"] is None
    vulkan = "Vulkan0: card (8000 MiB, 6000 MiB free)"
    assert capacity_from_inventory(vulkan, "vulkan", 16 * 1024**3)["budgetMiB"] is None
    assert capacity_from_inventory(vulkan, "vulkan", 16 * 1024**3, False)["budgetMiB"] == 5232
    assert capacity_from_inventory(vulkan, "vulkan", 4 * 1024**3, True)["budgetMiB"] == 2048


def test_serving_peer_requires_opt_in_hash_and_context():
    cap = {"available_for_inference": True, "model_lock_version": 1, "loaded_model": "model",
           "loaded_model_detail": {"sha256": MODEL["sha256"], "context_size": 8192}}
    assert gr.serves_placement(cap, MODEL, 8192)
    assert not gr.serves_placement(cap, MODEL, 16384)
    assert not gr.serves_placement({**cap, "available_for_inference": False}, MODEL, 2048)
    assert not gr.serves_placement(cap, {**MODEL, "sha256": "b" * 64}, 2048)


def test_peer_selection_revalidates_membership_and_protects_pin(monkeypatch):
    mgr = sm.SplitManager()
    peer = {"mesh_ip": "192.168.1.2", "node_name": "peer", "peer_id": "owned", "port": 18321}
    mgr.head = {"mode": "peer", "model": MODEL, "context": 8192, "peer": peer}
    mgr.state = "ready"
    monkeypatch.setattr(sm, "household_peers", AsyncMock(return_value=[peer]))
    probe = AsyncMock(return_value=[peer])
    monkeypatch.setattr(gr, "placement_peers", probe)
    assert asyncio.run(mgr.selected_peer("model"))["_placement"] is True
    with pytest.raises(SplitError):
        asyncio.run(mgr.selected_peer("model", "b" * 64))
    monkeypatch.setattr(sm, "household_peers", AsyncMock(return_value=[]))
    probe.return_value = []
    with pytest.raises(SplitError, match="no longer paired"):
        asyncio.run(mgr.selected_peer("model"))
    assert probe.call_args.args[0] == []


def test_gateway_placement_preserves_local_scope_and_pins_unlocked_requests(monkeypatch):
    from potluck_local.routers import gateway as gw
    peer = {"mesh_ip": "192.168.1.2", "_placement": True, "_placement_model": MODEL,
            "_capabilities": {"loaded_model_detail": {"sha256": MODEL["sha256"], "context_size": 8192}}}
    selected = AsyncMock(return_value=peer)
    monkeypatch.setattr(sm, "get_split_manager", lambda: SimpleNamespace(selected_peer=selected))
    runtime = SimpleNamespace(is_loaded=lambda: False)
    monkeypatch.setattr(gw, "get_runtime", lambda: runtime)
    job = gw.ChatJob(gw.gateway_request.prepare([], None, None), "model", 0.1, 8, False)
    plan = asyncio.run(gw.plan_chat(job, "mine"))
    assert plan.job.digest == MODEL["sha256"] and plan.peer is peer
    assert plan.peer_identity == {"sha256": MODEL["sha256"]}
    selected.reset_mock()
    with pytest.raises(gw.HTTPException) as err:
        asyncio.run(gw.plan_chat(job, "local"))
    assert err.value.status_code == 503 and selected.call_count == 0
    selected.side_effect = SplitError("peer unavailable", 503)
    with pytest.raises(gw.HTTPException) as err:
        asyncio.run(gw.plan_chat(job, "mine"))
    assert err.value.status_code == 503


def test_duplicate_machine_routes_do_not_double_capacity():
    req = {"requiredMiB": 10000, "perWorkerMiB": 1000}
    with pytest.raises(SplitError):
        placement.choose(req, machine("head", 1000),
            [machine("same", 6000, meshIp="192.168.1.2"), machine("same", 6000, meshIp="100.64.0.2")])


@pytest.mark.parametrize("mode", ["peer", "local_loaded"])
def test_start_reuses_loaded_models_without_loading_or_owning_them(monkeypatch, mode):
    mgr = sm.SplitManager()
    monkeypatch.setattr(mgr, "plan", AsyncMock(return_value={"mode": mode, "model": MODEL,
                        "context": 2048, "workers": [], "decision": {"mode": mode}}))
    loader = AsyncMock()
    monkeypatch.setattr(mgr, "_load", loader)
    monkeypatch.setattr(mgr, "start_monitor", lambda: None)
    monkeypatch.setattr(mgr, "status", lambda: {"state": mgr.state})
    async def run():
        result = await mgr.start(MODEL, [], 2048)
        assert result["state"] == "ready"
        await mgr.stop()
    asyncio.run(run())
    loader.assert_not_called()


def test_managed_peer_does_not_relax_locked_scope_requirement(monkeypatch):
    from potluck_local.routers import gateway as gw
    monkeypatch.setattr(gw, "get_runtime", lambda: SimpleNamespace(is_loaded=lambda: False))
    selected = AsyncMock()
    monkeypatch.setattr(sm, "get_split_manager", lambda: SimpleNamespace(selected_peer=selected))
    job = gw.ChatJob(gw.gateway_request.prepare([], None, None), "model", 0.1, 8, False, digest=MODEL["sha256"])
    with pytest.raises(gw.HTTPException) as err:
        asyncio.run(gw.plan_chat(job, None))
    assert err.value.status_code == 400
    selected.assert_not_called()


def test_native_status_keeps_all_buffers_with_bounded_device_totals():
    from potluck_local.services.split_native import _add_allocation
    rows = []
    for _ in range(200):
        _add_allocation(rows, {"device": "CPU", "modelMiB": 0.25})
    _add_allocation(rows, {"device": "RPC", "rpcPort": 12345, "modelMiB": 600})
    _add_allocation(rows, {"device": "RPC", "rpcPort": 12346, "modelMiB": 800})
    _add_allocation(rows, {"device": "CPU", "modelMiB": float("nan")})
    assert rows == [{"device": "CPU", "modelMiB": 50},
                    {"device": "RPC", "rpcPort": 12345, "modelMiB": 600},
                    {"device": "RPC", "rpcPort": 12346, "modelMiB": 800}]
