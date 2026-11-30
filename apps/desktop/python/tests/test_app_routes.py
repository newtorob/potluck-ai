"""App-factory tests: route registration, /health shape, and the lazy-torch invariant.

These are tests over create_app() itself. They are fast: no model
downloads, no peers, no network - just the FastAPI TestClient over the in-process app.

The key assertion here is that create_app() does not import torch. The base
sidecar/bundle must stay light; torch + transformers are only ever imported lazily, on
the path that actually runs a pipeline stage. A regression that top-imports the engine
(or anything that drags torch in) from a router module would bloat the bundle and slow
cold start - this guards that discipline.
"""

from __future__ import annotations

import subprocess
import sys

from fastapi.testclient import TestClient

from potluck_local.app import create_app


def test_create_app_registers_expected_routes() -> None:
    """create_app() wires up the routes the frontend + peers depend on."""
    app = create_app()
    # (method, path) pairs registered on the app.
    registered: set[tuple[str, str]] = set()
    for route in app.routes:
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None)
        if path and methods:
            for m in methods:
                registered.add((m, path))

    paths = {p for _, p in registered}
    assert "/health" in paths
    assert "/peer/capabilities" in paths
    assert ("GET", "/split/status") in registered
    assert ("POST", "/split/worker") in registered
    # Model load is templated (/models/{slug}/load); assert the templated form + verb.
    assert ("POST", "/models/{slug}/load") in registered


def test_create_app_does_not_import_torch() -> None:
    """create_app() must stay torch-free - the engine is imported lazily.

    Asserted in a fresh subprocess on purpose: pytest collects every test module in
    one interpreter, and a sibling test (e.g. the placement tests) top-imports torch,
    which would poison a `'torch' in sys.modules` check in this shared process. The
    subprocess proves the property in isolation - exactly the state a cold sidecar
    boot is in.
    """
    code = (
        "import sys\n"
        "from potluck_local.app import create_app\n"
        "create_app()\n"
        "assert 'torch' not in sys.modules, 'create_app imported torch'\n"
        "assert 'transformers' not in sys.modules, 'create_app imported transformers'\n"
        "print('OK')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, (
        f"create_app imported a heavy dep.\nstdout={result.stdout}\nstderr={result.stderr}"
    )
    assert "OK" in result.stdout


def test_health_shape() -> None:
    """/health includes the loaded_pipeline + loaded_rpc_servers status keys."""
    app = create_app()
    # The frontend polls /health from loopback. A caller that is not a household
    # member (TestClient's default "testclient" host is one) gets only the
    # liveness stub; see tests/test_peer_trust.py.
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        # Both "big model" status surfaces must be present (None when nothing is
        # loaded that way). The frontend reads these as the source of truth for the
        # RPC / pipeline toggles, so their absence is a contract break.
        assert "loaded_pipeline" in body
        assert "loaded_rpc_servers" in body
        # Shared (continuous) batching flag - the frontend reads it as the source of
        # truth for the shared-batching toggle. False when nothing is loaded that way.
        assert "continuous_batch" in body
        assert body["continuous_batch"] is False
