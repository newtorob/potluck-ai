"""Security and two-sidecar end-to-end tests for zero-account direct LAN pairing."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import websockets
from cryptography.exceptions import InvalidTag
from fastapi.testclient import TestClient

from potluck_local.app import create_app
from potluck_local.services import lan_peers
from potluck_local.services.split_native import PIN


@pytest.fixture(autouse=True)
def isolated_lan_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("POTLUCK_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("POTLUCK_LAN_PAIR_DISABLE_BEACON", "1")
    monkeypatch.delenv("POTLUCK_LAN_PAIR_ALLOW_LOOPBACK", raising=False)
    lan_peers.reset_lan_pair_manager()
    yield tmp_path
    lan_peers.reset_lan_pair_manager()


def test_address_validation_blocks_public_and_loopback_by_default(monkeypatch: pytest.MonkeyPatch):
    for ok in ("192.168.1.42", "10.0.0.5", "172.16.4.1", "100.95.169.69", "169.254.10.20", "fd00::1"):
        assert lan_peers.is_allowed_lan_ip(ok), f"expected allowed: {ok}"
        assert lan_peers.validate_lan_host(ok)

    for bad in ("8.8.8.8", "1.1.1.1", "0.0.0.0", "224.0.0.224", "127.0.0.1", "::1", "example.com", ""):
        assert not lan_peers.is_allowed_lan_ip(bad), f"expected rejected: {bad}"
        with pytest.raises(lan_peers.LanPairError):
            lan_peers.validate_lan_host(bad)

    monkeypatch.setenv("POTLUCK_LAN_PAIR_ALLOW_LOOPBACK", "1")
    assert lan_peers.is_allowed_lan_ip("127.0.0.1")


def test_tunnel_cipher_encrypt_decrypt_tamper_replay_direction():
    secret = os.urandom(32).hex()
    lease = "lease-secret-" + os.urandom(8).hex()
    salt = os.urandom(32).hex()
    head = lan_peers.TunnelCipher(secret, lease, is_head=True, conn_salt=salt)
    worker = lan_peers.TunnelCipher(secret, lease, is_head=False, conn_salt=salt)

    f0 = head.encrypt(b"hello rpc tensor chunk 0")
    f1 = head.encrypt(b"hello rpc tensor chunk 1")
    assert b"hello rpc" not in f0
    assert worker.decrypt(f0) == b"hello rpc tensor chunk 0"
    # Replay of frame 0 rejected
    with pytest.raises(lan_peers.LanPairError):
        worker.decrypt(f0)
    # Tampered frame 1 rejected
    tampered = bytearray(f1)
    tampered[-1] ^= 0xFF
    with pytest.raises(lan_peers.LanPairError):
        worker.decrypt(bytes(tampered))
    # Genuine frame 1 still works (sequence did not advance on tamper)
    assert worker.decrypt(f1) == b"hello rpc tensor chunk 1"

    # Worker -> Head direction
    r0 = worker.encrypt(b"rpc reply 0")
    assert head.decrypt(r0) == b"rpc reply 0"
    # Direction confusion: worker cannot decrypt its own outbound frame
    with pytest.raises(lan_peers.LanPairError):
        worker.decrypt(r0)
    # Wrong lease token cannot decrypt
    wrong = lan_peers.TunnelCipher(secret, "other-lease", is_head=False, conn_salt=salt)
    with pytest.raises(lan_peers.LanPairError):
        wrong.decrypt(head.encrypt(b"nope"))


def test_tunnel_cipher_distinct_conn_salts_prevent_nonce_reuse_and_cross_stream_decrypt():
    secret = os.urandom(32).hex()
    lease = "same-lease-token-" + os.urandom(8).hex()
    salt_a = os.urandom(32).hex()
    salt_b = os.urandom(32).hex()
    assert salt_a != salt_b

    head_a = lan_peers.TunnelCipher(secret, lease, is_head=True, conn_salt=salt_a)
    worker_a = lan_peers.TunnelCipher(secret, lease, is_head=False, conn_salt=salt_a)
    head_b = lan_peers.TunnelCipher(secret, lease, is_head=True, conn_salt=salt_b)
    worker_b = lan_peers.TunnelCipher(secret, lease, is_head=False, conn_salt=salt_b)

    plaintext = b"ggml-rpc-hello-identical-payload"
    ct_a = head_a.encrypt(plaintext)
    ct_b = head_b.encrypt(plaintext)

    # Identical plaintext at seq=0 on the same lease MUST produce different ciphertexts
    assert ct_a[12:] != ct_b[12:]
    assert worker_a.decrypt(ct_a) == plaintext
    assert worker_b.decrypt(ct_b) == plaintext

    # Should-fail: decrypting stream A's frame using stream B's cipher fails with InvalidTag
    frame_a_1 = head_a.encrypt(b"stream-a-weights")
    with pytest.raises(lan_peers.LanPairError) as exc_info:
        worker_b.decrypt(frame_a_1)
    assert exc_info.value.code == "tunnel_auth_failed"
    assert isinstance(exc_info.value.__cause__, InvalidTag)

    # Should-fail: missing or short connection salt is refused
    with pytest.raises(lan_peers.LanPairError):
        lan_peers.TunnelCipher(secret, lease, is_head=True, conn_salt="")
    with pytest.raises(lan_peers.LanPairError):
        lan_peers.TunnelCipher(secret, lease, is_head=True, conn_salt="deadbeef")


def test_lan_http_cipher_encrypt_decrypt_tamper_replay_and_framed_stream():
    secret = os.urandom(32).hex()
    req_id = os.urandom(16).hex()
    client_c = lan_peers.LanHttpCipher(secret, req_id, "/peer/chat/completions")
    server_c = lan_peers.LanHttpCipher(secret, req_id, "/peer/chat/completions")

    # Request encryption hides plaintext and binds path + req_id AAD
    ct = client_c.encrypt_request(b'{"messages":[{"role":"user","content":"SECRET-PROMPT"}]}')
    assert b"SECRET-PROMPT" not in ct
    assert server_c.decrypt_request(ct) == b'{"messages":[{"role":"user","content":"SECRET-PROMPT"}]}'

    # Wrong path or wrong req_id cannot decrypt
    wrong_path = lan_peers.LanHttpCipher(secret, req_id, "/peer/other")
    with pytest.raises(lan_peers.LanPairError):
        wrong_path.decrypt_request(ct)
    wrong_req = lan_peers.LanHttpCipher(secret, os.urandom(16).hex(), "/peer/chat/completions")
    with pytest.raises(lan_peers.LanPairError):
        wrong_req.decrypt_request(ct)

    # Tampered ciphertext fails GCM tag verification
    tampered = bytearray(ct)
    tampered[-1] ^= 0x55
    with pytest.raises(lan_peers.LanPairError):
        server_c.decrypt_request(bytes(tampered))

    # Streamed framed response round-trip across arbitrary TCP chunk boundaries
    async def _roundtrip() -> list[str]:
        async def _src():
            yield 'data: {"choices":[{"delta":{"content":"HELLO"},"finish_reason":null}]}\n\n'
            yield 'data: {"choices":[{"delta":{"content":" WORLD"},"finish_reason":"stop"}]}\n\n'
            yield "data: [DONE]\n\n"

        wire = b"".join([chunk async for chunk in lan_peers.encrypt_text_stream(_src(), server_c)])
        assert b"HELLO" not in wire and b"WORLD" not in wire

        # Slice into awkward 7-byte chunks to verify streaming reassembly
        async def _chopped():
            for i in range(0, len(wire), 7):
                yield wire[i : i + 7]

        return [text async for text in lan_peers.decrypt_framed_text_stream(_chopped(), client_c)]

    out = asyncio.run(_roundtrip())
    assert len(out) == 3
    assert "HELLO" in out[0] and "WORLD" in out[1] and "[DONE]" in out[2]

    # Truncated stream fails closed
    async def _truncated():
        async def _bad():
            yield b"\x00\x00\x00\x20short"

        c2 = lan_peers.LanHttpCipher(secret, os.urandom(16).hex(), "/peer/chat/completions")
        return [x async for x in lan_peers.decrypt_framed_text_stream(_bad(), c2)]

    with pytest.raises(lan_peers.LanPairError):
        asyncio.run(_truncated())


def test_pairing_session_burns_after_five_wrong_pins():
    mgr = lan_peers.get_lan_pair_manager()
    session = asyncio.run(mgr.start_session(port=8321, node_name="host-box", enable_beacon=False))
    hello = asyncio.run(mgr.handle_hello({"sessionId": session["sessionId"]}, "192.168.1.50"))
    assert hello["sessionId"] == session["sessionId"]
    assert hello["protocol"] == lan_peers.SPAKE2_PROTOCOL

    wrong_pin = "000000" if session["pin"] != "000000" else "999999"
    w_wrong = lan_peers._spake2_password_scalar(wrong_pin, bytes.fromhex(hello["salt"]), session["sessionId"])
    x = lan_peers._spake2_random_scalar()
    client_share = lan_peers._spake2_client_share(x, w_wrong)
    k_wrong = lan_peers._spake2_client_shared_point(x, w_wrong, bytes.fromhex(hello["serverPub"]))
    wrong_proof, _, _, _ = lan_peers._derive_spake2_materials(
        k_wrong,
        w_wrong,
        bytes.fromhex(hello["salt"]),
        session["sessionId"],
        client_share,
        bytes.fromhex(hello["serverPub"]),
    )

    for attempt in range(1, lan_peers.MAX_PAIR_ATTEMPTS):
        with pytest.raises(lan_peers.LanPairError) as exc_info:
            asyncio.run(mgr.handle_complete({
                "sessionId": session["sessionId"],
                "clientPub": client_share.hex(),
                "clientProof": wrong_proof.hex(),
                "nodeName": "attacker",
                "peerPort": 8321,
            }, "192.168.1.50"))
        assert exc_info.value.status == 403
        assert exc_info.value.code == "lan_pair_pin_mismatch"
        assert mgr.has_active_session()

    # 5th wrong attempt burns the session immediately
    with pytest.raises(lan_peers.LanPairError) as burned:
        asyncio.run(mgr.handle_complete({
            "sessionId": session["sessionId"],
            "clientPub": client_share.hex(),
            "clientProof": wrong_proof.hex(),
            "nodeName": "attacker",
            "peerPort": 8321,
        }, "192.168.1.50"))
    assert burned.value.status == 403
    assert burned.value.code == "lan_pair_burned"
    assert not mgr.has_active_session()

    # Subsequent hello is rejected cleanly
    with pytest.raises(lan_peers.LanPairError) as inactive:
        asyncio.run(mgr.handle_hello({}, "192.168.1.50"))
    assert inactive.value.code == "lan_pair_inactive"


def test_spake2_active_mitm_fails_verification_and_blocks_offline_pin_bruteforce():
    """Should-fail: an active MITM replacing serverPub cannot pair or offline-test PINs."""
    mgr = lan_peers.get_lan_pair_manager()
    session = asyncio.run(mgr.start_session(port=8321, node_name="real-server", enable_beacon=False))
    real_pin = session["pin"]
    hello = asyncio.run(mgr.handle_hello({"sessionId": session["sessionId"]}, "192.168.1.50"))
    salt = bytes.fromhex(hello["salt"])
    sid = session["sessionId"]

    # Active MITM intercepts /hello and replaces serverPub with its own unblinded point z*G
    mitm_z = lan_peers._spake2_random_scalar()
    mitm_server_share = lan_peers._p256_encode_point(lan_peers._p256_mul(mitm_z, lan_peers._P256_G))

    # Honest client computes pA and clientProof using real_pin and mitm_server_share
    w_real = lan_peers._spake2_password_scalar(real_pin, salt, sid)
    client_x = lan_peers._spake2_random_scalar()
    client_share = lan_peers._spake2_client_share(client_x, w_real)
    k_client = lan_peers._spake2_client_shared_point(client_x, w_real, mitm_server_share)
    client_proof, _, _, _ = lan_peers._derive_spake2_materials(
        k_client, w_real, salt, sid, client_share, mitm_server_share
    )

    # 1. Forwarding client's (client_share, client_proof) to the real server fails (transcript & K mismatch)
    with pytest.raises(lan_peers.LanPairError) as exc_info:
        asyncio.run(mgr.handle_complete({
            "sessionId": sid,
            "clientPub": client_share.hex(),
            "clientProof": client_proof.hex(),
            "nodeName": "victim-client",
            "peerPort": 8321,
        }, "192.168.1.50"))
    assert exc_info.value.status == 403
    assert exc_info.value.code == "lan_pair_pin_mismatch"

    # 2. Offline PIN brute-force check: even knowing mitm_z and testing the EXACT real_pin,
    #    MITM computing z*(pA - w*M) misses the -x*w*N term (unknown dlog of N) and CANNOT
    #    reproduce client_proof!
    p_a_pt = lan_peers._p256_decode_point(client_share)
    unblinded_xG = lan_peers._p256_add(p_a_pt, lan_peers._p256_neg(lan_peers._p256_mul(w_real, lan_peers._SPAKE2_M)))
    mitm_k_naive = lan_peers._p256_encode_point(lan_peers._p256_mul(mitm_z, unblinded_xG))
    mitm_proof_guess, _, _, _ = lan_peers._derive_spake2_materials(
        mitm_k_naive, w_real, salt, sid, client_share, mitm_server_share
    )
    assert mitm_proof_guess != client_proof

    # 3. Off-curve / malformed / identity points are rejected cleanly (400 lan_pair_bad_handshake)
    off_curve_uncompressed = (b"\x04" + b"\x00" * 64).hex()
    out_of_field = (b"\x02" + b"\xff" * 32).hex()
    for bad_point in (off_curve_uncompressed, out_of_field):
        with pytest.raises(lan_peers.LanPairError) as bad_pt_exc:
            asyncio.run(mgr.handle_complete({
                "sessionId": sid,
                "clientPub": bad_point,
                "clientProof": ("ab" * 32),
                "nodeName": "bad-curve",
                "peerPort": 8321,
            }, "192.168.1.50"))
        assert bad_pt_exc.value.status == 400
        assert bad_pt_exc.value.code == "lan_pair_bad_handshake"


def test_middleware_gates_lan_pair_and_peer_hmac_strictly(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    token = "sidecar-secret-token"
    monkeypatch.setenv("POTLUCK_SIDECAR_TOKEN", token)
    app = create_app()

    # 1. Local /lan/* requires sidecar token
    local = TestClient(app, client=("127.0.0.1", 50000))
    assert local.get("/lan/peers").status_code == 401
    assert local.get("/lan/peers", headers={"Authorization": f"Bearer {token}"}).status_code == 200

    # 2. Remote LAN client (192.168.1.77) hitting /peer/lan-pair/hello with NO active session -> 403
    remote = TestClient(app, client=("192.168.1.77", 51234))
    assert remote.post("/peer/lan-pair/hello", json={}).status_code == 403
    assert remote.get("/peer/split/status").status_code == 403
    assert remote.get("/health").json() == {"status": "ok"}

    # 3. Start pairing session locally; remote completes RFC 9382 SPAKE2 P-256 exchange
    started = local.post("/lan/pair/start", headers={"Authorization": f"Bearer {token}"}).json()
    assert started["active"] is True
    assert len(started["pin"]) == 6

    hello = remote.post("/peer/lan-pair/hello", json={"sessionId": started["sessionId"]})
    assert hello.status_code == 200
    h = hello.json()
    assert h["protocol"] == lan_peers.SPAKE2_PROTOCOL

    salt_bytes = bytes.fromhex(h["salt"])
    server_share = bytes.fromhex(h["serverPub"])
    w = lan_peers._spake2_password_scalar(started["pin"], salt_bytes, started["sessionId"])
    client_x = lan_peers._spake2_random_scalar()
    client_share = lan_peers._spake2_client_share(client_x, w)
    k_bytes = lan_peers._spake2_client_shared_point(client_x, w, server_share)
    c_proof, expected_s_proof, peer_secret, peer_id = lan_peers._derive_spake2_materials(
        k_bytes,
        w,
        salt_bytes,
        started["sessionId"],
        client_share,
        server_share,
    )
    done = remote.post("/peer/lan-pair/complete", json={
        "sessionId": started["sessionId"],
        "clientPub": client_share.hex(),
        "clientProof": c_proof.hex(),
        "nodeName": "macbook-air",
        "peerPort": 8321,
    })
    assert done.status_code == 200
    assert done.json()["serverProof"] == expected_s_proof.hex()
    assert "secret" not in done.json()

    # Session is single-use: second hello is immediately 403
    assert remote.post("/peer/lan-pair/hello", json={}).status_code == 403

    # File permissions must be 0600 on POSIX
    peers_file = tmp_path / "lan-peers.json"
    assert peers_file.exists()
    if os.name == "posix":
        assert stat.S_IMODE(peers_file.stat().st_mode) == 0o600

    # Local list hides secret
    listed = local.get("/lan/peers", headers={"Authorization": f"Bearer {token}"}).json()
    assert len(listed["peers"]) == 1
    assert listed["peers"][0]["peerId"] == peer_id
    assert listed["peers"][0]["nodeName"] == "macbook-air"
    assert listed["peers"][0]["host"] == "192.168.1.77"
    assert "secret" not in listed["peers"][0]

    # 4. Signed LAN peer request succeeds on /peer/split/status and /peer/capabilities
    peer_ref = {"transport": "lan", "peer_id": peer_id}
    auth_headers = lan_peers.sign_http_headers(peer_ref, "GET", "/peer/split/status")
    assert remote.get("/peer/split/status", headers=auth_headers).status_code == 200

    # 5. Exact replay of the same nonce is rejected (403)
    assert remote.get("/peer/split/status", headers=auth_headers).status_code == 403

    # 6. Even with valid LAN peer auth, private local routes are ALWAYS 403
    for forbidden_path in ("/lan/peers", "/settings", "/v1/models", "/split/status"):
        h_forbid = lan_peers.sign_http_headers(peer_ref, "GET", forbidden_path)
        assert remote.get(forbidden_path, headers=h_forbid).status_code == 403

    # 7. Unpair revokes access immediately
    rm = local.delete(f"/lan/peers/{peer_id}", headers={"Authorization": f"Bearer {token}"})
    assert rm.status_code == 200
    # Even a freshly signed header with the old secret is now refused
    old_ts = str(int(time.time()))
    old_nonce = "abcd1234ef567890"
    import hmac as _hmac
    body_hash = hashlib.sha256(b"").hexdigest()
    sig = _hmac.new(peer_secret, f"GET\n/peer/split/status\n{old_ts}\n{old_nonce}\n{body_hash}".encode(), hashlib.sha256).hexdigest()
    assert remote.get("/peer/split/status", headers={lan_peers.LAN_PEER_AUTH_HEADER: f"v1:{peer_id}:{old_ts}:{old_nonce}:{sig}"}).status_code == 403


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_two_live_sidecars_pair_discover_lease_and_encrypted_tunnel_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Real two-process integration test: pair -> discover -> lease -> AES-GCM WS tunnel -> revoke."""
    monkeypatch.setenv("POTLUCK_LAN_PAIR_ALLOW_LOOPBACK", "1")
    port_a = _free_tcp_port()
    port_b = _free_tcp_port()
    rpc_echo_port = _free_tcp_port()
    token_a = "tok-a-" + uuid4().hex
    token_b = "tok-b-" + uuid4().hex
    dir_a = tmp_path / "node-a"
    dir_b = tmp_path / "node-b"
    dir_a.mkdir()
    dir_b.mkdir()

    # Boot Sidecar A with a tiny script that also runs a loopback echo server standing in for rpc-server
    # and injects a fake compatible split worker lease backing that echo server when /peer/split/lease is called.
    runner = tmp_path / "run_sidecar.py"
    runner.write_text(
        """
import asyncio, os, sys
import uvicorn
from potluck_local.app import create_app
from potluck_local.services import split_manager, split_native

port = int(sys.argv[1])
echo_port = int(sys.argv[2]) if len(sys.argv) > 2 else 0

if echo_port:
    # Stub engine_bundle and NativeProcess so worker lease points at echo_port without real llama-server
    split_manager.engine_bundle = lambda: (None, {"commit": split_native.PIN["commit"], "backend": "metal", "features": []})
    async def capacity(root, backend):
        return {"budgetMiB": 4096, "kind": "shared"}
    split_manager.probe_capacity = capacity
    split_manager.free_port = lambda: echo_port
    class _FakeProc:
        def __init__(self, args, env=None):
            self.process = None
        def heartbeat(self): pass
        def close(self): pass
    split_manager.NativeProcess = _FakeProc
    split_manager.binary = lambda root, name: name

app = create_app()
uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
""",
        encoding="utf-8",
    )

    py_root = Path(__file__).resolve().parents[1]
    base_env = {
        **os.environ,
        "PYTHONPATH": str(py_root),
        "POTLUCK_LAN_PAIR_ALLOW_LOOPBACK": "1",
        "POTLUCK_LAN_PAIR_DISABLE_BEACON": "1",
    }
    proc_a = subprocess.Popen(
        [sys.executable, str(runner), str(port_a), str(rpc_echo_port)],
        env={**base_env, "POTLUCK_DATA_DIR": str(dir_a), "POTLUCK_SIDECAR_TOKEN": token_a, "POTLUCK_PORT": str(port_a)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    proc_b = subprocess.Popen(
        [sys.executable, str(runner), str(port_b)],
        env={**base_env, "POTLUCK_DATA_DIR": str(dir_b), "POTLUCK_SIDECAR_TOKEN": token_b, "POTLUCK_PORT": str(port_b)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    async def _run() -> None:
        async def _echo_handler(reader, writer):
            try:
                while data := await reader.read(65536):
                    writer.write(b"ECHO:" + data)
                    await writer.drain()
            finally:
                writer.close()

        echo_server = await asyncio.start_server(_echo_handler, "127.0.0.1", rpc_echo_port)
        try:
            await _run_inner()
        finally:
            echo_server.close()
            await echo_server.wait_closed()

    async def _run_inner() -> None:
        base_a = f"http://127.0.0.1:{port_a}"
        base_b = f"http://127.0.0.1:{port_b}"
        hdr_a = {"Authorization": f"Bearer {token_a}"}
        hdr_b = {"Authorization": f"Bearer {token_b}"}

        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            # Wait for both sidecars to boot
            deadline = time.monotonic() + 15.0
            for url in (base_a, base_b):
                while True:
                    try:
                        r = await client.get(f"{url}/health")
                        if r.status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    assert time.monotonic() < deadline, f"sidecar {url} failed to start"
                    await asyncio.sleep(0.15)

            # Enable split worker on Sidecar A
            en = await client.post(f"{base_a}/split/worker", headers=hdr_a, json={"enabled": True})
            assert en.status_code == 200, en.text

            # 1. Start pairing on Sidecar A (no account, no WireGuard!)
            start = await client.post(f"{base_a}/lan/pair/start", headers=hdr_a, json={"name": "worker-mac"})
            assert start.status_code == 200, start.text
            pin = start.json()["formattedPin"]

            # 2. Join from Sidecar B with host:port + PIN
            joined = await client.post(
                f"{base_b}/lan/pair/join",
                headers=hdr_b,
                json={"host": f"127.0.0.1:{port_a}", "pin": pin, "name": "head-linux", "localPort": port_b},
            )
            assert joined.status_code == 200, joined.text
            peer_a = joined.json()["peer"]
            assert peer_a["nodeName"] == "worker-mac"
            assert peer_a["port"] == port_a
            peer_id = peer_a["peerId"]

            # Verify Sidecar A also recorded Sidecar B
            status_a = (await client.get(f"{base_a}/lan/pair/status", headers=hdr_a)).json()
            assert status_a["active"] is False
            assert status_a["pairedPeer"]["nodeName"] == "head-linux"
            assert status_a["pairedPeer"]["peerId"] == peer_id

            # 3. Sidecar B discovers Sidecar A as a live ready split worker!
            disc = await client.get(f"{base_b}/split/workers", headers=hdr_b)
            assert disc.status_code == 200, disc.text
            workers = disc.json()["workers"]
            assert len(workers) == 1
            assert workers[0]["name"] == "worker-mac"
            assert workers[0]["transport"] == "lan"
            assert workers[0]["responding"] is True
            assert workers[0]["available"] is True
            assert workers[0]["backend"] == "metal"

            # 4. Acquire lease on Sidecar A using Sidecar B's stored LAN secret, open AES-GCM WS tunnel!
            peers_b_raw = json.loads((dir_b / "lan-peers.json").read_text())["peers"][0]
            assert peers_b_raw["peer_id"] == peer_id
            secret_hex = peers_b_raw["secret"]

            # Use Sidecar B's data dir briefly to sign with lan_peers helpers
            old_dir = os.environ.get("POTLUCK_DATA_DIR")
            os.environ["POTLUCK_DATA_DIR"] = str(dir_b)
            try:
                peer_obj = {"transport": "lan", "peer_id": peer_id}
                lease_body = json.dumps({"commit": PIN["commit"], "request_id": str(uuid4())}, separators=(",", ":")).encode()
                lease_resp = await client.post(
                    f"{base_a}/peer/split/lease",
                    content=lease_body,
                    headers={"Content-Type": "application/json", **lan_peers.sign_http_headers(peer_obj, "POST", "/peer/split/lease", lease_body)},
                )
                assert lease_resp.status_code == 200, lease_resp.text
                lease_token = lease_resp.json()["lease"]

                # Unencrypted WS attempt (no X-Potluck-Tunnel-Enc) must be rejected!
                ws_url = f"ws://127.0.0.1:{port_a}/peer/split/tunnel"
                bad_ws_headers = lan_peers.sign_ws_headers(peer_obj, "/peer/split/tunnel", lease_token)
                bad_ws_headers.pop(lan_peers.LAN_TUNNEL_ENC_HEADER, None)
                bad_ws_headers["Authorization"] = f"Bearer {lease_token}"
                with pytest.raises(Exception):
                    async with websockets.connect(ws_url, extra_headers=bad_ws_headers) as ws:
                        await ws.recv()

                # Genuine AES-256-GCM encrypted WS tunnel round-trip against loopback rpc-server echo!
                ws_sig_headers = lan_peers.sign_ws_headers(peer_obj, "/peer/split/tunnel", lease_token)
                good_ws_headers = {
                    "Authorization": f"Bearer {lease_token}",
                    **ws_sig_headers,
                }
                head_cipher = lan_peers.TunnelCipher(
                    secret_hex,
                    lease_token,
                    is_head=True,
                    conn_salt=ws_sig_headers[lan_peers.LAN_TUNNEL_SALT_HEADER],
                )
                async with websockets.connect(ws_url, extra_headers=good_ws_headers) as ws:
                    await ws.send(head_cipher.encrypt(b"ggml-rpc-weights-frame"))
                    enc_reply = await ws.recv()
                    assert isinstance(enc_reply, bytes)
                    assert b"ECHO:" not in enc_reply  # encrypted on the wire!
                    assert head_cipher.decrypt(enc_reply) == b"ECHO:ggml-rpc-weights-frame"

                # Second WS connection under the SAME lease gets a fresh conn_salt and works cleanly!
                ws_sig_headers_2 = lan_peers.sign_ws_headers(peer_obj, "/peer/split/tunnel", lease_token)
                assert ws_sig_headers_2[lan_peers.LAN_TUNNEL_SALT_HEADER] != ws_sig_headers[lan_peers.LAN_TUNNEL_SALT_HEADER]
                head_cipher_2 = lan_peers.TunnelCipher(
                    secret_hex,
                    lease_token,
                    is_head=True,
                    conn_salt=ws_sig_headers_2[lan_peers.LAN_TUNNEL_SALT_HEADER],
                )
                async with websockets.connect(
                    ws_url, extra_headers={"Authorization": f"Bearer {lease_token}", **ws_sig_headers_2}
                ) as ws2:
                    await ws2.send(head_cipher_2.encrypt(b"second-stream-same-lease"))
                    enc_reply_2 = await ws2.recv()
                    assert head_cipher_2.decrypt(enc_reply_2) == b"ECHO:second-stream-same-lease"

                # Renew and release lease
                ren = await client.post(
                    f"{base_a}/peer/split/lease/renew",
                    headers={"Authorization": f"Bearer {lease_token}", **lan_peers.sign_http_headers(peer_obj, "POST", "/peer/split/lease/renew")},
                )
                assert ren.status_code == 200
                rel = await client.delete(
                    f"{base_a}/peer/split/lease",
                    headers={"Authorization": f"Bearer {lease_token}", **lan_peers.sign_http_headers(peer_obj, "DELETE", "/peer/split/lease")},
                )
                assert rel.status_code == 200

                # 5. Unpair Sidecar B on Sidecar A -> subsequent discovery from Sidecar B sees responding=False (403)
                rm = await client.delete(f"{base_a}/lan/peers/{peer_id}", headers=hdr_a)
                assert rm.status_code == 200
                disc2 = (await client.get(f"{base_b}/split/workers", headers=hdr_b)).json()
                assert disc2["workers"][0]["responding"] is False
            finally:
                if old_dir is None:
                    os.environ.pop("POTLUCK_DATA_DIR", None)
                else:
                    os.environ["POTLUCK_DATA_DIR"] = old_dir

    try:
        asyncio.run(_run())
    finally:
        for p in (proc_a, proc_b):
            p.terminate()
        for p in (proc_a, proc_b):
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()


def test_two_live_sidecars_encrypt_lan_whole_model_inference_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Real two-process test: pair -> reject plaintext LAN inference -> stream AES-256-GCM whole-model reply."""
    monkeypatch.setenv("POTLUCK_LAN_PAIR_ALLOW_LOOPBACK", "1")
    port_a = _free_tcp_port()
    port_b = _free_tcp_port()
    token_a = "tok-a-" + uuid4().hex
    token_b = "tok-b-" + uuid4().hex
    dir_a = tmp_path / "peer-a"
    dir_b = tmp_path / "head-b"
    dir_a.mkdir()
    dir_b.mkdir()

    runner = tmp_path / "run_inference_sidecar.py"
    runner.write_text(
        """
import os, sys
import uvicorn
from potluck_local.app import create_app
from potluck_local.services import runtime as rt_mod, settings_manager as sm_mod

port = int(sys.argv[1])
serve_model = len(sys.argv) > 2 and sys.argv[2] == "serve"

if serve_model:
    settings = sm_mod.get_settings().model_copy(deep=True)
    settings.network.contributor_mode = True
    sm_mod.save_settings(settings)

    class _FakeRuntime(rt_mod.LLMRuntime):
        def is_loaded(self): return True
        def current_model_id(self): return "secret-coder-7b"
        def current_model_sha256(self): return "a" * 64
        def loaded_n_ctx(self): return 8192
        def benchmarks(self): return {}
        def busy(self): return False
        def answers_verified(self): return True
        def loaded_pipeline(self): return None
        def continuous_batch_active(self): return False
        def loaded_rpc_servers(self): return []
        def inference_summary(self): return None
        def unload_model(self): pass
        def assert_model_identity(self, model_id, sha256):
            if model_id != "secret-coder-7b" or sha256 != "a" * 64:
                raise RuntimeError("mismatch")
        async def stream_chat_raw(self, messages, **kwargs):
            prompt = messages[-1]["content"]
            yield {"choices": [{"delta": {"content": "CLASSIFIED-REPLY:"}, "finish_reason": None}]}
            yield {"choices": [{"delta": {"content": prompt[::-1]}, "finish_reason": "stop"}]}

    fake = _FakeRuntime()
    rt_mod._runtime = fake

app = create_app()
uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
""",
        encoding="utf-8",
    )

    py_root = Path(__file__).resolve().parents[1]
    base_env = {
        **os.environ,
        "PYTHONPATH": str(py_root),
        "POTLUCK_LAN_PAIR_ALLOW_LOOPBACK": "1",
        "POTLUCK_LAN_PAIR_DISABLE_BEACON": "1",
    }
    proc_a = subprocess.Popen(
        [sys.executable, str(runner), str(port_a), "serve"],
        env={**base_env, "POTLUCK_DATA_DIR": str(dir_a), "POTLUCK_SIDECAR_TOKEN": token_a, "POTLUCK_PORT": str(port_a)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    proc_b = subprocess.Popen(
        [sys.executable, str(runner), str(port_b)],
        env={**base_env, "POTLUCK_DATA_DIR": str(dir_b), "POTLUCK_SIDECAR_TOKEN": token_b, "POTLUCK_PORT": str(port_b)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    async def _run() -> None:
        from potluck_local.services import gateway_routing

        base_a = f"http://127.0.0.1:{port_a}"
        base_b = f"http://127.0.0.1:{port_b}"
        hdr_a = {"Authorization": f"Bearer {token_a}"}
        hdr_b = {"Authorization": f"Bearer {token_b}"}

        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            deadline = time.monotonic() + 15.0
            for url, proc in ((base_a, proc_a), (base_b, proc_b)):
                while True:
                    if proc.poll() is not None:
                        err = (proc.stderr.read() or b"").decode("utf-8", "replace")
                        raise AssertionError(f"sidecar {url} exited early ({proc.returncode}):\n{err}")
                    try:
                        if (await client.get(f"{url}/health")).status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    assert time.monotonic() < deadline, f"sidecar {url} failed to start"
                    await asyncio.sleep(0.15)

            # 1. Pair Sidecar A and Sidecar B
            start = await client.post(f"{base_a}/lan/pair/start", headers=hdr_a, json={"name": "gpu-peer"})
            assert start.status_code == 200, start.text
            joined = await client.post(
                f"{base_b}/lan/pair/join",
                headers=hdr_b,
                json={"host": f"127.0.0.1:{port_a}", "pin": start.json()["formattedPin"], "name": "laptop-head", "localPort": port_b},
            )
            assert joined.status_code == 200, joined.text
            peer_id = joined.json()["peer"]["peerId"]

            old_dir = os.environ.get("POTLUCK_DATA_DIR")
            os.environ["POTLUCK_DATA_DIR"] = str(dir_b)
            try:
                peer_ref = {
                    "node_name": "gpu-peer",
                    "mesh_ip": "127.0.0.1",
                    "port": port_a,
                    "transport": "lan",
                    "peer_id": peer_id,
                }

                # 2. Unencrypted JSON POST to /peer/chat/completions with valid HMAC must be REJECTED (403)!
                plain_payload = json.dumps({
                    "model": "secret-coder-7b",
                    "messages": [{"role": "user", "content": "PLAINTEXT-SHOULD-FAIL"}],
                    "stream": True,
                }).encode("utf-8")
                plain_resp = await client.post(
                    f"{base_a}/peer/chat/completions",
                    content=plain_payload,
                    headers={
                        "Content-Type": "application/json",
                        **lan_peers.sign_http_headers(peer_ref, "POST", "/peer/chat/completions", plain_payload),
                    },
                )
                assert plain_resp.status_code == 403, plain_resp.text

                # 3. Direct wire inspection: request ciphertext & response wire bytes contain ZERO plaintext!
                secret_prompt = "TOP-SECRET-PROMPT-42"
                req_json = json.dumps({
                    "model": "secret-coder-7b",
                    "messages": [{"role": "user", "content": secret_prompt}],
                    "stream": True,
                }, separators=(",", ":")).encode("utf-8")
                ct, enc_headers, cipher = lan_peers.prepare_encrypted_http_request(
                    peer_ref, "POST", "/peer/chat/completions", req_json
                )
                assert secret_prompt.encode() not in ct
                wire_resp = await client.post(
                    f"{base_a}/peer/chat/completions", content=ct, headers=enc_headers
                )
                assert wire_resp.status_code == 200, wire_resp.text
                assert wire_resp.headers.get(lan_peers.LAN_HTTP_ENC_HEADER) == lan_peers.LAN_HTTP_ENC_SCHEME
                assert b"CLASSIFIED-REPLY:" not in wire_resp.content
                assert secret_prompt[::-1].encode() not in wire_resp.content

                # 4. Full gateway_routing.complete_peer_openai end-to-end streaming decryption!
                result = await gateway_routing.complete_peer_openai(
                    peer_ref,
                    [{"role": "user", "content": secret_prompt}],
                    "secret-coder-7b",
                    0.0,
                    128,
                    sha256="a" * 64,
                )
                assert result["choices"][0]["message"]["content"] == "CLASSIFIED-REPLY:" + secret_prompt[::-1]
                assert result["choices"][0]["finish_reason"] == "stop"

                # 5. Tampered encrypted ciphertext with valid HMAC over tampered bytes -> rejected (403)!
                bad_ct, bad_headers, _ = lan_peers.prepare_encrypted_http_request(
                    peer_ref, "POST", "/peer/chat/completions", req_json
                )
                tampered = bytearray(bad_ct)
                tampered[-1] ^= 0xFF
                tampered_bytes = bytes(tampered)
                # Re-sign tampered ciphertext so HMAC passes and GCM decryption must catch it
                bad_headers.update(
                    lan_peers.sign_http_headers(peer_ref, "POST", "/peer/chat/completions", tampered_bytes)
                )
                tamp_resp = await client.post(
                    f"{base_a}/peer/chat/completions", content=tampered_bytes, headers=bad_headers
                )
                assert tamp_resp.status_code == 403, tamp_resp.text
            finally:
                if old_dir is None:
                    os.environ.pop("POTLUCK_DATA_DIR", None)
                else:
                    os.environ["POTLUCK_DATA_DIR"] = old_dir

    try:
        asyncio.run(_run())
    finally:
        for p in (proc_a, proc_b):
            p.terminate()
        for p in (proc_a, proc_b):
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()


def test_oversized_unauthenticated_lan_auth_body_rejected_with_413(monkeypatch: pytest.MonkeyPatch):
    """Should-fail: an unauthenticated LAN caller sending >256 KiB with X-Potluck-Peer-Auth gets 413."""
    monkeypatch.setenv("POTLUCK_SIDECAR_TOKEN", "sidecar-tok")
    app = create_app()
    remote = TestClient(app, client=("192.168.1.99", 51234))

    oversized = b"x" * (256 * 1024 + 1)
    resp = remote.post(
        "/peer/split/lease",
        content=oversized,
        headers={
            "Content-Type": "application/json",
            lan_peers.LAN_PEER_AUTH_HEADER: "v1:0123456789abcdef:1700000000:abcd1234:" + ("0" * 64),
        },
    )
    assert resp.status_code == 413


def test_dual_route_mesh_and_lan_peer_uses_consistent_canonical_identity(
    monkeypatch: pytest.MonkeyPatch, fake_mesh, tmp_path: Path
):
    """Peer present in both WireGuard mesh and lan-peers.json authenticates lease + WS with the same identity."""
    from types import SimpleNamespace
    from potluck_local.services import split_manager as sm
    from potluck_local.services.model_lifecycle import ModelLifecycle
    from potluck_local.services.runtime import LLMRuntime
    from potluck_local.services.settings_manager import PotluckSettings

    mesh_ip = "100.64.0.42"
    fake_mesh.add_peer(mesh_ip)

    # Store a paired LAN peer using the same CGNAT/mesh IP
    secret_hex = os.urandom(32).hex()
    peer_id = hashlib.sha256(b"potluck-lan-peer-id-v1|" + bytes.fromhex(secret_hex)).hexdigest()[:16]
    lan_peers._upsert_peer({
        "peer_id": peer_id,
        "node_name": "dual-box",
        "host": mesh_ip,
        "port": 8321,
        "secret": secret_hex,
        "paired_at": time.time(),
    })

    settings = PotluckSettings()
    settings.ui[sm.WORKER_KEY] = "true"
    mgr = sm.SplitManager()
    mgr.start_monitor = lambda: None

    class _FakeProc:
        def __init__(self, *args, **kwargs):
            self.process = SimpleNamespace(poll=lambda: None)
        def heartbeat(self): pass
        def close(self): pass

    monkeypatch.setattr(sm, "_manager", mgr)
    monkeypatch.setattr(sm, "get_settings", lambda: settings)
    monkeypatch.setattr(sm, "get_runtime", lambda: LLMRuntime())
    monkeypatch.setattr(sm, "get_model_lifecycle", lambda: ModelLifecycle())
    monkeypatch.setattr(sm, "engine_bundle", lambda: (tmp_path, {**PIN, "backend": "cpu"}))
    monkeypatch.setattr(sm, "NativeProcess", _FakeProc)
    monkeypatch.setattr(sm.psutil, "virtual_memory", lambda: SimpleNamespace(available=16 * 1024**3))
    monkeypatch.setenv("POTLUCK_SIDECAR_TOKEN", "sidecar-tok")

    app = create_app()
    client = TestClient(app, client=(mesh_ip, 51234), base_url=fake_mesh.base_url)

    peer_ref = {"transport": "lan", "peer_id": peer_id}
    lease_body = json.dumps({"commit": PIN["commit"], "request_id": str(uuid4())}, separators=(",", ":")).encode()
    lease_resp = client.post(
        "/peer/split/lease",
        content=lease_body,
        headers={
            "Content-Type": "application/json",
            **lan_peers.sign_http_headers(peer_ref, "POST", "/peer/split/lease", lease_body),
        },
    )
    assert lease_resp.status_code == 200, lease_resp.text
    lease_token = lease_resp.json()["lease"]
    # Canonical identity stored on worker MUST be lan:<peer_id> (matching WS worker_tunnel)
    assert mgr.worker["host"] == f"lan:{peer_id}"

    # Verify WS auth headers resolve the EXACT same lan:<peer_id> identity and pass authenticate_lease
    ws_headers = lan_peers.sign_ws_headers(peer_ref, "/peer/split/tunnel", lease_token)
    verified_ws = lan_peers.verify_ws_request("/peer/split/tunnel", ws_headers, lease_token, mesh_ip)
    assert verified_ws is not None
    assert mgr.authenticate_lease(f"lan:{verified_ws['peer_id']}", lease_token) is mgr.worker

    # Renew with signed LAN headers succeeds under the same canonical identity
    renew_resp = client.post(
        "/peer/split/lease/renew",
        headers={
            "Authorization": f"Bearer {lease_token}",
            **lan_peers.sign_http_headers(peer_ref, "POST", "/peer/split/lease/renew"),
        },
    )
    assert renew_resp.status_code == 200

    # Should-fail: bogus X-Potluck-Peer-Auth from a mesh IP fails closed with 403
    bad_resp = client.get(
        "/peer/split/status",
        headers={lan_peers.LAN_PEER_AUTH_HEADER: "v1:" + peer_id + ":1700000000:abcd1234:" + ("f" * 64)},
    )
    assert bad_resp.status_code == 403

    asyncio.run(mgr.close())
