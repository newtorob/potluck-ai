"""Zero-account direct LAN peer pairing, HMAC request auth, and AES-GCM tunnel crypto.

Lets two machines owned by the same user pair directly on a local network (or
private VPN like Tailscale) with a short-lived 6-digit PIN and zero cloud
account or privileged WireGuard daemon.

Security properties:
  1. Fail-closed by default: with no active pairing session, /peer/lan-pair/*
     returns 403. With no paired peers in lan-peers.json, non-loopback LAN
     callers get 403 on all /peer/* routes.
  2. Active-MITM-resistant PAKE (RFC 9382 SPAKE2 over P-256): pairing uses
     standard SPAKE2 with RFC 9382 P-256 M and N points and mutual transcript
     confirmation MACs. Neither the PIN nor the derived 256-bit peer secret
     crosses the wire, and even an active MITM cannot offline brute-force the
     PIN (at most one online guess per session execution).
  3. Bounded guessing: each pairing session expires after 5 minutes, allows at
     most 5 wrong PIN attempts before burning itself, and is single-use.
  4. Per-request authentication: every LAN /peer/* HTTP call and WebSocket
     tunnel carries X-Potluck-Peer-Auth (v1 HMAC-SHA256 over method, path,
     timestamp, nonce, and body SHA-256) with a 60s skew window and bounded
     replay nonce cache.
  5. Encrypted split tunnels & whole-model inference: binary llama.cpp RPC
     WebSocket frames and direct LAN /peer/chat/completions requests/streams
     are encrypted with AES-256-GCM using per-connection (lease + fresh random
     32-byte connection salt) / per-request keys derived from the 256-bit peer
     secret via HKDF-SHA256, with strict direction and monotonic counter nonces.
  6. Private-address only: public internet IPs are refused (anti-SSRF).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import socket
import struct
import threading
import time
from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

import httpx
import psutil
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from potluck_local.utils.paths import data_dir

logger = logging.getLogger(__name__)

LAN_PEER_AUTH_HEADER = "X-Potluck-Peer-Auth"
LAN_TUNNEL_ENC_HEADER = "X-Potluck-Tunnel-Enc"
LAN_TUNNEL_ENC_SCHEME = "aes-256-gcm-v1"
LAN_TUNNEL_SALT_HEADER = "X-Potluck-Tunnel-Salt"
LAN_HTTP_ENC_HEADER = "X-Potluck-Lan-Enc"
LAN_HTTP_ENC_SCHEME = "aes-256-gcm-v1"
LAN_HTTP_REQ_ID_HEADER = "X-Potluck-Lan-Req-Id"
LAN_HTTP_MAX_FRAME_BYTES = 2 * 1024 * 1024
SPAKE2_PROTOCOL = "spake2-p256-v1"

PAIR_TTL_SECONDS = 300
MAX_PAIR_ATTEMPTS = 5
AUTH_CLOCK_SKEW_SECONDS = 60
REPLAY_WINDOW_SECONDS = 120
MAX_REPLAY_ENTRIES = 4096

BEACON_MAGIC = "POTLUCK-LAN-1"
BEACON_GROUP = "224.0.0.224"
BEACON_PORT = 48654
BEACON_INTERVAL_SECONDS = 1.5
DISCOVER_TIMEOUT_SECONDS = 3.2

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


class LanPairError(Exception):
    """Structured error raised by LAN pairing operations."""

    def __init__(self, message: str, status: int = 400, code: str = "lan_pair_error") -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def _allow_loopback_lan() -> bool:
    return os.environ.get("POTLUCK_LAN_PAIR_ALLOW_LOOPBACK", "0").strip() == "1"


def _peers_file() -> Path:
    return data_dir() / "lan-peers.json"


def _normalize_ip(raw: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    if "%" in text:
        text = text.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr


def is_allowed_lan_ip(raw: str) -> bool:
    """True when `raw` is a private/link-local/CGNAT IP suitable for LAN pairing."""
    addr = _normalize_ip(raw)
    if addr is None:
        return False
    if addr.is_unspecified or addr.is_multicast:
        return False
    if addr.is_loopback:
        return _allow_loopback_lan()
    if isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NET:
        return True
    return bool(addr.is_private or addr.is_link_local)


def validate_lan_host(raw: str) -> str:
    """Return canonical IP string if `raw` is an allowed private/LAN IP, else raise."""
    addr = _normalize_ip(raw)
    if addr is None or not is_allowed_lan_ip(str(addr)):
        raise LanPairError(
            "Host must be a private LAN or VPN IP address (public internet hosts are not allowed).",
            400,
            code="lan_pair_invalid_host",
        )
    return str(addr)


def validate_port(port: int) -> int:
    if not isinstance(port, int) or isinstance(port, bool) or not (1024 <= port <= 65535):
        raise LanPairError("Port must be an integer between 1024 and 65535.", 400, code="lan_pair_invalid_port")
    return port


def normalize_pin(raw: str) -> str:
    digits = "".join(ch for ch in (raw or "") if ch.isdigit())
    if len(digits) != 6:
        raise LanPairError("Pairing PIN must be 6 digits (for example 482-917).", 400, code="lan_pair_invalid_pin")
    return digits


def format_pin(digits: str) -> str:
    return f"{digits[:3]}-{digits[3:]}"


def sanitize_node_name(raw: str | None) -> str:
    name = (raw or "").strip()
    if not name:
        name = socket.gethostname().split(".")[0] or "potluck-node"
    cleaned = "".join(ch for ch in name if 32 <= ord(ch) <= 126 and ch not in "/\\").strip()
    return (cleaned or "potluck-node")[:64]


def detect_local_lan_ips() -> list[str]:
    """Return local RFC1918/private IPv4 addresses, primary outbound address first."""
    found: list[str] = []
    # Prefer the OS-chosen primary outbound interface.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 80))
            primary = sock.getsockname()[0]
            if is_allowed_lan_ip(primary) and primary not in found:
                found.append(primary)
    except OSError:
        pass
    try:
        for addrs in psutil.net_if_addrs().values():
            for info in addrs:
                if info.family == socket.AF_INET and info.address:
                    ip = info.address
                    addr = _normalize_ip(ip)
                    if addr and isinstance(addr, ipaddress.IPv4Address) and not addr.is_loopback and is_allowed_lan_ip(ip):
                        if ip not in found:
                            found.append(ip)
    except Exception:  # noqa: BLE001
        pass
    if not found and _allow_loopback_lan():
        found.append("127.0.0.1")
    return found


# ---------------------------------------------------------------------------
# RFC 9382 SPAKE2 over NIST P-256 (secp256r1) - pure Python, zero extra deps
# ---------------------------------------------------------------------------

_P256_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_P256_A = (_P256_P - 3) % _P256_P
_P256_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
_P256_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_P256_G: tuple[int, int] = (
    0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
    0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5,
)
# Standard RFC 9382 Section 4 compressed SEC1 points M and N for P-256.
_SPAKE2_M_COMPRESSED = bytes.fromhex(
    "02886e2f97ace46e55ba9dd7242579f2993b64e16ef3dcab95afd497333d8fa12f"
)
_SPAKE2_N_COMPRESSED = bytes.fromhex(
    "03d8bbd6c639c62937b04d997f38c3770719c629d7014d49a24b4f98baa1292b49"
)

_P256Point = tuple[int, int] | None


def _p256_is_on_curve(point: _P256Point) -> bool:
    if point is None:
        return False
    x, y = point
    if not (0 <= x < _P256_P and 0 <= y < _P256_P):
        return False
    return (y * y - (x * x * x + _P256_A * x + _P256_B)) % _P256_P == 0


def _p256_encode_point(point: _P256Point) -> bytes:
    if point is None or not _p256_is_on_curve(point):
        raise ValueError("Cannot encode invalid or identity P-256 point.")
    x, y = point
    prefix = b"\x03" if (y & 1) else b"\x02"
    return prefix + x.to_bytes(32, "big")


def _p256_decode_point(raw: bytes) -> tuple[int, int]:
    """Decode compressed (33 B) or uncompressed (65 B) SEC1 P-256 point, rejecting infinity/off-curve."""
    if len(raw) == 33 and raw[0] in (0x02, 0x03):
        x = int.from_bytes(raw[1:], "big")
        if x >= _P256_P:
            raise ValueError("P-256 x coordinate out of field range.")
        rhs = (pow(x, 3, _P256_P) + _P256_A * x + _P256_B) % _P256_P
        # P-256 has p == 3 (mod 4), so sqrt(rhs) = rhs^((p+1)/4) mod p.
        y = pow(rhs, (_P256_P + 1) // 4, _P256_P)
        if (y * y) % _P256_P != rhs:
            raise ValueError("Compressed point is not on P-256.")
        if (y & 1) != (raw[0] & 1):
            y = _P256_P - y
        pt = (x, y)
    elif len(raw) == 65 and raw[0] == 0x04:
        x = int.from_bytes(raw[1:33], "big")
        y = int.from_bytes(raw[33:65], "big")
        pt = (x, y)
    else:
        raise ValueError("Invalid SEC1 P-256 point encoding.")
    if not _p256_is_on_curve(pt):
        raise ValueError("Decoded point is not on P-256.")
    return pt


def _p256_neg(point: _P256Point) -> _P256Point:
    if point is None:
        return None
    x, y = point
    return (x, (-y) % _P256_P)


def _p256_complete_add(
    pt1: tuple[int, int, int], pt2: tuple[int, int, int]
) -> tuple[int, int, int]:
    """Complete exception-free projective addition on NIST P-256 (a = -3; RCB15 Alg. 4)."""
    x1, y1, z1 = pt1
    x2, y2, z2 = pt2
    p = _P256_P
    b = _P256_B
    t0 = (x1 * x2) % p
    t1 = (y1 * y2) % p
    t2 = (z1 * z2) % p
    t3 = (x1 + y1) % p
    t4 = (x2 + y2) % p
    t3 = (t3 * t4) % p
    t4 = (t0 + t1) % p
    t3 = (t3 - t4) % p
    t4 = (y1 + z1) % p
    x3 = (y2 + z2) % p
    t4 = (t4 * x3) % p
    x3 = (t1 + t2) % p
    t4 = (t4 - x3) % p
    x3 = (x1 + z1) % p
    y3 = (x2 + z2) % p
    x3 = (x3 * y3) % p
    y3 = (t0 + t2) % p
    y3 = (x3 - y3) % p
    z3 = (b * t2) % p
    x3 = (y3 - z3) % p
    z3 = (x3 + x3) % p
    x3 = (x3 + z3) % p
    z3 = (t1 - x3) % p
    x3 = (t1 + x3) % p
    y3 = (b * y3) % p
    t1 = (t2 + t2) % p
    t2 = (t1 + t2) % p
    y3 = (y3 - t2) % p
    y3 = (y3 - t0) % p
    t1 = (y3 + y3) % p
    y3 = (t1 + y3) % p
    t1 = (t0 + t0) % p
    t0 = (t1 + t0) % p
    t0 = (t0 - t2) % p
    t1 = (t4 * y3) % p
    t2 = (t0 * y3) % p
    y3 = (x3 * z3) % p
    y3 = (y3 + t2) % p
    x3 = (t3 * x3) % p
    x3 = (x3 - t1) % p
    z3 = (t4 * z3) % p
    t1 = (t3 * t0) % p
    z3 = (z3 + t1) % p
    return (x3, y3, z3)


def _p256_cswap(
    pt0: tuple[int, int, int], pt1: tuple[int, int, int], bit: int
) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    """Branchless conditional swap of two projective P-256 points."""
    mask = -(bit & 1)
    d0 = mask & (pt0[0] ^ pt1[0])
    d1 = mask & (pt0[1] ^ pt1[1])
    d2 = mask & (pt0[2] ^ pt1[2])
    return (
        (pt0[0] ^ d0, pt0[1] ^ d1, pt0[2] ^ d2),
        (pt1[0] ^ d0, pt1[1] ^ d1, pt1[2] ^ d2),
    )


def _p256_from_proj(pt: tuple[int, int, int]) -> _P256Point:
    x, y, z = pt
    if z == 0:
        return None
    p = _P256_P
    z_inv = pow(z, -1, p)
    return ((x * z_inv) % p, (y * z_inv) % p)


def _p256_add(p1: _P256Point, p2: _P256Point) -> _P256Point:
    pt1 = (0, 1, 0) if p1 is None else (p1[0], p1[1], 1)
    pt2 = (0, 1, 0) if p2 is None else (p2[0], p2[1], 1)
    return _p256_from_proj(_p256_complete_add(pt1, pt2))


def _p256_mul(k: int, point: _P256Point) -> _P256Point:
    """Fixed-256-bit constant-time Montgomery ladder on NIST P-256."""
    if point is None:
        return None
    scalar = k % _P256_N
    r0 = (0, 1, 0)
    r1 = (point[0], point[1], 1)
    for bit_idx in range(255, -1, -1):
        bit = (scalar >> bit_idx) & 1
        r0, r1 = _p256_cswap(r0, r1, bit)
        r1 = _p256_complete_add(r0, r1)
        r0 = _p256_complete_add(r0, r0)
        r0, r1 = _p256_cswap(r0, r1, bit)
    return _p256_from_proj(r0)


_SPAKE2_M = _p256_decode_point(_SPAKE2_M_COMPRESSED)
_SPAKE2_N = _p256_decode_point(_SPAKE2_N_COMPRESSED)


def _spake2_random_scalar() -> int:
    """Uniform random scalar in [1, n - 1]."""
    return secrets.randbelow(_P256_N - 1) + 1


def _spake2_password_scalar(pin_digits: str, salt: bytes, session_id: str) -> int:
    """Derive SPAKE2 password scalar w in [1, n - 1] via HKDF-SHA256 (oversized per RFC 9382)."""
    w_raw = HKDF(
        algorithm=hashes.SHA256(),
        length=48,
        salt=salt,
        info=b"potluck-spake2-w-v1|" + session_id.encode("ascii"),
    ).derive(pin_digits.encode("ascii"))
    return (int.from_bytes(w_raw, "big") % (_P256_N - 1)) + 1


def _spake2_client_share(x: int, w: int) -> bytes:
    """Compute SPAKE2 party A (client) share pA = x*G + w*M (compressed SEC1)."""
    pt = _p256_add(_p256_mul(x, _P256_G), _p256_mul(w, _SPAKE2_M))
    if pt is None:
        raise ValueError("Degenerate SPAKE2 client share.")
    return _p256_encode_point(pt)


def _spake2_server_share(y: int, w: int) -> bytes:
    """Compute SPAKE2 party B (server) share pB = y*G + w*N (compressed SEC1)."""
    pt = _p256_add(_p256_mul(y, _P256_G), _p256_mul(w, _SPAKE2_N))
    if pt is None:
        raise ValueError("Degenerate SPAKE2 server share.")
    return _p256_encode_point(pt)


def _spake2_client_shared_point(x: int, w: int, server_share_bytes: bytes) -> bytes:
    """Compute SPAKE2 shared element K = x * (pB - w*N) for party A (client)."""
    p_b = _p256_decode_point(server_share_bytes)
    unblinded = _p256_add(p_b, _p256_neg(_p256_mul(w, _SPAKE2_N)))
    if unblinded is None:
        raise ValueError("SPAKE2 server share cancelled to identity.")
    k_pt = _p256_mul(x, unblinded)
    if k_pt is None:
        raise ValueError("SPAKE2 shared point is identity.")
    return _p256_encode_point(k_pt)


def _spake2_server_shared_point(y: int, w: int, client_share_bytes: bytes) -> bytes:
    """Compute SPAKE2 shared element K = y * (pA - w*M) for party B (server)."""
    p_a = _p256_decode_point(client_share_bytes)
    unblinded = _p256_add(p_a, _p256_neg(_p256_mul(w, _SPAKE2_M)))
    if unblinded is None:
        raise ValueError("SPAKE2 client share cancelled to identity.")
    k_pt = _p256_mul(y, unblinded)
    if k_pt is None:
        raise ValueError("SPAKE2 shared point is identity.")
    return _p256_encode_point(k_pt)


def _lv(data: bytes) -> bytes:
    """RFC 9382 Section 3.3 8-byte little-endian length-prefixed encoding."""
    return struct.pack("<Q", len(data)) + data


def _derive_spake2_materials(
    k_bytes: bytes,
    w: int,
    salt: bytes,
    session_id: str,
    client_share_bytes: bytes,
    server_share_bytes: bytes,
) -> tuple[bytes, bytes, bytes, str]:
    """Build RFC 9382 Section 3.3/3.4 transcript TT, K_main -> Ke || Ka, and confirmation MACs."""
    id_a = b"potluck-lan-pair-client-v2|" + session_id.encode("ascii")
    id_b = b"potluck-lan-pair-server-v2|" + session_id.encode("ascii")
    w_bytes = w.to_bytes(32, "big")
    transcript = (
        _lv(id_a)
        + _lv(id_b)
        + _lv(client_share_bytes)
        + _lv(server_share_bytes)
        + _lv(k_bytes)
        + _lv(w_bytes)
    )
    # RFC 9382 Section 3.4: K_main = Hash(TT), split equally into Ke || Ka.
    k_main = hashlib.sha256(transcript).digest()
    k_e, k_a = k_main[:16], k_main[16:]
    kc = HKDF(
        algorithm=hashes.SHA256(),
        length=64,
        salt=None,
        info=b"ConfirmationKeys" + salt,
    ).derive(k_a)
    kc_a, kc_b = kc[:32], kc[32:]
    client_proof = hmac.new(kc_a, server_share_bytes, hashlib.sha256).digest()
    server_proof = hmac.new(kc_b, client_share_bytes, hashlib.sha256).digest()
    peer_secret = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=b"potluck-spake2-peer-secret-v1",
    ).derive(k_e)
    peer_id = hashlib.sha256(b"potluck-lan-peer-id-v1|" + peer_secret).hexdigest()[:16]
    return client_proof, server_proof, peer_secret, peer_id


def _load_peers_raw() -> list[dict[str, Any]]:
    path = _peers_file()
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("lan_peers_file_unreadable path=%s", path)
        return []
    entries = data.get("peers") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    valid: list[dict[str, Any]] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        peer_id = item.get("peer_id")
        host = item.get("host")
        port = item.get("port")
        secret_hex = item.get("secret")
        if (
            isinstance(peer_id, str)
            and len(peer_id) == 16
            and isinstance(host, str)
            and is_allowed_lan_ip(host)
            and isinstance(port, int)
            and 1024 <= port <= 65535
            and isinstance(secret_hex, str)
            and len(secret_hex) == 64
        ):
            valid.append(
                {
                    "peer_id": peer_id,
                    "node_name": sanitize_node_name(item.get("node_name")),
                    "host": str(_normalize_ip(host)),
                    "port": port,
                    "secret": secret_hex,
                    "paired_at": float(item.get("paired_at") or 0.0),
                }
            )
    return valid


def _save_peers_raw(peers: list[dict[str, Any]]) -> None:
    path = _peers_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        with suppress(OSError):
            os.chmod(path.parent, 0o700)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    payload = json.dumps({"schemaVersion": 1, "peers": peers}, indent=2) + "\n"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        if os.name == "posix":
            with suppress(OSError):
                os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        with suppress(OSError):
            tmp.unlink()
        raise


def _public_peer(peer: dict[str, Any]) -> dict[str, Any]:
    return {
        "peerId": peer["peer_id"],
        "nodeName": peer["node_name"],
        "host": peer["host"],
        "port": peer["port"],
        "transport": "lan",
        "pairedAt": peer["paired_at"],
    }


def _upsert_peer(peer: dict[str, Any]) -> None:
    peers = _load_peers_raw()
    # Replace existing entry for the same peer_id or same host:port so re-pairing stays clean.
    filtered = [
        p for p in peers
        if p["peer_id"] != peer["peer_id"] and not (p["host"] == peer["host"] and p["port"] == peer["port"])
    ]
    filtered.append(peer)
    _save_peers_raw(filtered)


def list_peers() -> list[dict[str, Any]]:
    """Public list of paired LAN peers (secrets redacted)."""
    return [_public_peer(p) for p in _load_peers_raw()]


def list_peers_for_routing() -> list[dict[str, Any]]:
    """Routing-table entries matching gateway_routing.household_peers() shape."""
    return [
        {
            "node_name": p["node_name"],
            "mesh_ip": p["host"],
            "port": p["port"],
            "transport": "lan",
            "peer_id": p["peer_id"],
        }
        for p in _load_peers_raw()
    ]


def find_peer_by_id(peer_id: str) -> dict[str, Any] | None:
    for p in _load_peers_raw():
        if p["peer_id"] == peer_id:
            return p
    return None


def find_peer_by_host(host: str, port: int | None = None) -> dict[str, Any] | None:
    norm = _normalize_ip(host)
    if norm is None:
        return None
    norm_s = str(norm)
    for p in _load_peers_raw():
        if p["host"] == norm_s and (port is None or p["port"] == port):
            return p
    return None


def remove_peer(identifier: str) -> dict[str, Any] | None:
    """Remove a paired LAN peer by peer_id, node_name, host, or host:port."""
    ident = (identifier or "").strip()
    if not ident:
        return None
    peers = _load_peers_raw()
    matches = [
        p for p in peers
        if p["peer_id"] == ident
        or p["node_name"] == ident
        or p["host"] == ident
        or f"{p['host']}:{p['port']}" == ident
    ]
    if not matches:
        return None
    if len(matches) > 1:
        raise LanPairError(
            "Multiple paired peers match that name; pass the peer ID or host:port instead.",
            409,
            code="lan_pair_ambiguous_peer",
        )
    target = matches[0]
    remaining = [p for p in peers if p["peer_id"] != target["peer_id"]]
    _save_peers_raw(remaining)
    return _public_peer(target)


# ---------------------------------------------------------------------------
# Per-request HMAC-SHA256 authentication
# ---------------------------------------------------------------------------


def _canonical_message(method: str, path: str, ts: str, nonce: str, body_digest_hex: str) -> bytes:
    return f"{method.upper()}\n{path}\n{ts}\n{nonce}\n{body_digest_hex}".encode("utf-8")


def sign_http_headers(
    peer: Mapping[str, Any],
    method: str,
    path: str,
    body: bytes = b"",
) -> dict[str, str]:
    """Return X-Potluck-Peer-Auth header for a LAN peer, or {} for WireGuard mesh peers."""
    if peer.get("transport") != "lan":
        return {}
    peer_id = peer.get("peer_id")
    if not isinstance(peer_id, str):
        return {}
    stored = find_peer_by_id(peer_id)
    if stored is None:
        return {}
    secret_bytes = bytes.fromhex(stored["secret"])
    ts = str(int(time.time()))
    nonce = secrets.token_hex(12)
    body_hash = hashlib.sha256(body).hexdigest()
    sig = hmac.new(
        secret_bytes,
        _canonical_message(method, path, ts, nonce, body_hash),
        hashlib.sha256,
    ).hexdigest()
    return {LAN_PEER_AUTH_HEADER: f"v1:{peer_id}:{ts}:{nonce}:{sig}"}


def _valid_hex_salt(value: str | None) -> bool:
    return (
        isinstance(value, str)
        and 32 <= len(value) <= 128
        and all(ch in "0123456789abcdefABCDEF" for ch in value)
    )


def sign_ws_headers(
    peer: Mapping[str, Any],
    path: str,
    lease_token: str,
    *,
    conn_salt: str | None = None,
) -> dict[str, str]:
    """Return auth + encryption + per-connection salt headers for a LAN split WebSocket tunnel."""
    if peer.get("transport") != "lan":
        return {}
    peer_id = peer.get("peer_id")
    if not isinstance(peer_id, str):
        return {}
    stored = find_peer_by_id(peer_id)
    if stored is None:
        return {}
    salt_hex = conn_salt if conn_salt is not None else secrets.token_hex(32)
    if not _valid_hex_salt(salt_hex):
        raise LanPairError("Invalid tunnel connection salt.", 400, code="tunnel_bad_salt")
    secret_bytes = bytes.fromhex(stored["secret"])
    ts = str(int(time.time()))
    nonce = secrets.token_hex(12)
    bound_hash = hashlib.sha256(f"{lease_token}:{salt_hex}".encode("utf-8")).hexdigest()
    sig = hmac.new(
        secret_bytes,
        _canonical_message("WS", path, ts, nonce, bound_hash),
        hashlib.sha256,
    ).hexdigest()
    return {
        LAN_PEER_AUTH_HEADER: f"v1:{peer_id}:{ts}:{nonce}:{sig}",
        LAN_TUNNEL_ENC_HEADER: LAN_TUNNEL_ENC_SCHEME,
        LAN_TUNNEL_SALT_HEADER: salt_hex,
    }


class _ReplayGuard:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seen: OrderedDict[str, float] = OrderedDict()

    def check_and_record(self, key: str, now: float) -> bool:
        with self._lock:
            cutoff = now - REPLAY_WINDOW_SECONDS
            while self._seen:
                oldest_key, oldest_ts = next(iter(self._seen.items()))
                if oldest_ts < cutoff:
                    self._seen.popitem(last=False)
                else:
                    break
            if key in self._seen:
                return False
            self._seen[key] = now
            while len(self._seen) > MAX_REPLAY_ENTRIES:
                self._seen.popitem(last=False)
            return True

    def clear(self) -> None:
        with self._lock:
            self._seen.clear()


_replay_guard = _ReplayGuard()


def _verify_auth_header(
    header_value: str | None,
    method: str,
    path: str,
    body_digest_hex: str,
    client_host: str,
) -> dict[str, Any] | None:
    if not header_value or not is_allowed_lan_ip(client_host):
        return None
    parts = header_value.strip().split(":")
    if len(parts) != 5 or parts[0] != "v1":
        return None
    _, peer_id, ts_str, nonce, sig_hex = parts
    if len(peer_id) != 16 or not (8 <= len(nonce) <= 64) or len(sig_hex) != 64:
        return None
    try:
        ts = int(ts_str)
    except ValueError:
        return None
    now = time.time()
    if abs(now - ts) > AUTH_CLOCK_SKEW_SECONDS:
        return None
    stored = find_peer_by_id(peer_id)
    if stored is None:
        return None
    secret_bytes = bytes.fromhex(stored["secret"])
    expected = hmac.new(
        secret_bytes,
        _canonical_message(method, path, ts_str, nonce, body_digest_hex),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, sig_hex):
        return None
    if not _replay_guard.check_and_record(f"{peer_id}:{nonce}", now):
        return None
    return stored


def verify_http_request(
    method: str,
    path: str,
    headers: Mapping[str, str],
    body: bytes,
    client_host: str,
) -> dict[str, Any] | None:
    """Verify X-Potluck-Peer-Auth on an inbound HTTP request. Returns stored peer or None."""
    header_val = headers.get(LAN_PEER_AUTH_HEADER) or headers.get(LAN_PEER_AUTH_HEADER.lower())
    if not header_val:
        return None
    body_hash = hashlib.sha256(body).hexdigest()
    return _verify_auth_header(header_val, method, path, body_hash, client_host)


def verify_ws_request(
    path: str,
    headers: Mapping[str, str],
    lease_token: str,
    client_host: str,
) -> dict[str, Any] | None:
    """Verify X-Potluck-Peer-Auth + bound per-connection salt on an inbound WebSocket split tunnel."""
    header_val = headers.get(LAN_PEER_AUTH_HEADER) or headers.get(LAN_PEER_AUTH_HEADER.lower())
    conn_salt = headers.get(LAN_TUNNEL_SALT_HEADER) or headers.get(LAN_TUNNEL_SALT_HEADER.lower())
    if not header_val or not lease_token or not _valid_hex_salt(conn_salt):
        return None
    bound_hash = hashlib.sha256(f"{lease_token}:{conn_salt}".encode("utf-8")).hexdigest()
    return _verify_auth_header(header_val, "WS", path, bound_hash, client_host)


# ---------------------------------------------------------------------------
# AES-256-GCM encrypted WebSocket tunnel framing (LAN split transport)
# ---------------------------------------------------------------------------


class TunnelCipher:
    """Per-connection AES-256-GCM frame cipher with direction-separated monotonic nonces.

    Derives a distinct 256-bit key per WebSocket stream by mixing both the lease
    token and a fresh authenticated per-connection salt into HKDF-SHA256, ensuring
    (key, nonce) pairs are never reused across multiple streams on the same lease.
    """

    _NONCE_LEN = 12
    _TAG_LEN = 16

    def __init__(
        self,
        peer_secret_hex: str,
        lease_token: str,
        *,
        is_head: bool,
        conn_salt: str,
    ) -> None:
        if not _valid_hex_salt(conn_salt):
            raise LanPairError("Invalid encrypted tunnel connection salt.", 400, code="tunnel_bad_salt")
        key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=lease_token.encode("utf-8") + b"|" + conn_salt.encode("ascii"),
            info=b"potluck-lan-tunnel-v2",
        ).derive(bytes.fromhex(peer_secret_hex))
        self._aead = AESGCM(key)
        self._aad = b"potluck-lan-rpc-v2|" + conn_salt.encode("ascii")
        self._send_dir = 0 if is_head else 1
        self._recv_dir = 1 if is_head else 0
        self._send_seq = 0
        self._recv_seq = 0

    def encrypt(self, plaintext: bytes) -> bytes:
        seq = self._send_seq
        self._send_seq += 1
        nonce = struct.pack("!B3xQ", self._send_dir, seq)
        return nonce + self._aead.encrypt(nonce, plaintext, self._aad)

    def decrypt(self, frame: bytes) -> bytes:
        if len(frame) < self._NONCE_LEN + self._TAG_LEN:
            raise LanPairError("Truncated encrypted tunnel frame.", 400, code="tunnel_decrypt_failed")
        nonce = frame[: self._NONCE_LEN]
        ciphertext = frame[self._NONCE_LEN :]
        direction, seq = struct.unpack("!B3xQ", nonce)
        if direction != self._recv_dir or seq != self._recv_seq:
            raise LanPairError("Out-of-order or replayed encrypted tunnel frame.", 403, code="tunnel_replay")
        try:
            plaintext = self._aead.decrypt(nonce, ciphertext, self._aad)
        except InvalidTag as exc:
            raise LanPairError("Tunnel frame authentication failed.", 403, code="tunnel_auth_failed") from exc
        self._recv_seq += 1
        return plaintext


# ---------------------------------------------------------------------------
# AES-256-GCM encrypted HTTP inference framing (LAN whole-model routing)
# ---------------------------------------------------------------------------


class LanHttpCipher:
    """Per-request AES-256-GCM cipher for direct LAN /peer/chat/completions.

    Derives a fresh 256-bit key per request from the paired peer secret and a
    random request ID via HKDF-SHA256, binding direction, sequence number, path,
    and request ID into the AEAD nonce and AAD.
    """

    _NONCE_LEN = 12
    _TAG_LEN = 16

    def __init__(self, peer_secret_hex: str, req_id: str, path: str) -> None:
        if (
            not isinstance(req_id, str)
            or not (16 <= len(req_id) <= 64)
            or not all(ch in "0123456789abcdefABCDEF" for ch in req_id)
        ):
            raise LanPairError("Invalid LAN encryption request ID.", 400, code="lan_http_bad_req_id")
        key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=req_id.encode("ascii"),
            info=b"potluck-lan-http-v1",
        ).derive(bytes.fromhex(peer_secret_hex))
        self._aead = AESGCM(key)
        self._req_aad = b"potluck-lan-http-req-v1|" + path.encode("utf-8") + b"|" + req_id.encode("ascii")
        self._resp_aad = b"potluck-lan-http-resp-v1|" + path.encode("utf-8") + b"|" + req_id.encode("ascii")
        self._send_seq = 0
        self._recv_seq = 0

    def encrypt_request(self, plaintext: bytes) -> bytes:
        nonce = struct.pack("!B3xQ", 0, 0)
        return nonce + self._aead.encrypt(nonce, plaintext, self._req_aad)

    def decrypt_request(self, ciphertext_blob: bytes) -> bytes:
        if len(ciphertext_blob) < self._NONCE_LEN + self._TAG_LEN:
            raise LanPairError("Truncated encrypted LAN request.", 400, code="lan_http_decrypt_failed")
        nonce = ciphertext_blob[: self._NONCE_LEN]
        body = ciphertext_blob[self._NONCE_LEN :]
        direction, seq = struct.unpack("!B3xQ", nonce)
        if direction != 0 or seq != 0:
            raise LanPairError("Invalid LAN request nonce.", 403, code="lan_http_nonce_invalid")
        try:
            return self._aead.decrypt(nonce, body, self._req_aad)
        except InvalidTag as exc:
            raise LanPairError(
                "Encrypted LAN request authentication failed.", 403, code="lan_http_auth_failed"
            ) from exc

    def encrypt_response_chunk(self, plaintext: bytes) -> bytes:
        seq = self._send_seq
        self._send_seq += 1
        nonce = struct.pack("!B3xQ", 1, seq)
        frame = nonce + self._aead.encrypt(nonce, plaintext, self._resp_aad)
        return struct.pack("!I", len(frame)) + frame

    def decrypt_response_frame(self, frame: bytes) -> bytes:
        if len(frame) < self._NONCE_LEN + self._TAG_LEN:
            raise LanPairError("Truncated encrypted LAN response frame.", 400, code="lan_http_decrypt_failed")
        nonce = frame[: self._NONCE_LEN]
        body = frame[self._NONCE_LEN :]
        direction, seq = struct.unpack("!B3xQ", nonce)
        if direction != 1 or seq != self._recv_seq:
            raise LanPairError(
                "Out-of-order or replayed encrypted LAN response frame.", 403, code="lan_http_replay"
            )
        try:
            plaintext = self._aead.decrypt(nonce, body, self._resp_aad)
        except InvalidTag as exc:
            raise LanPairError(
                "Encrypted LAN response authentication failed.", 403, code="lan_http_auth_failed"
            ) from exc
        self._recv_seq += 1
        return plaintext


def prepare_encrypted_http_request(
    peer: Mapping[str, Any],
    method: str,
    path: str,
    plaintext: bytes,
) -> tuple[bytes, dict[str, str], LanHttpCipher]:
    """Encrypt an outbound LAN HTTP request body and sign the ciphertext headers."""
    peer_id = peer.get("peer_id")
    if not isinstance(peer_id, str):
        raise LanPairError("Paired LAN peer identifier is missing.", 403, code="lan_peer_missing")
    stored = find_peer_by_id(peer_id)
    if stored is None:
        raise LanPairError("Paired LAN peer credentials are missing.", 403, code="lan_peer_missing")
    req_id = secrets.token_hex(16)
    cipher = LanHttpCipher(stored["secret"], req_id, path)
    ciphertext = cipher.encrypt_request(plaintext)
    auth_headers = sign_http_headers(peer, method, path, ciphertext)
    headers = {
        "Content-Type": "application/octet-stream",
        "Accept-Encoding": "identity",
        LAN_HTTP_ENC_HEADER: LAN_HTTP_ENC_SCHEME,
        LAN_HTTP_REQ_ID_HEADER: req_id,
        **auth_headers,
    }
    return ciphertext, headers, cipher


async def encrypt_text_stream(
    source: AsyncIterator[str], cipher: LanHttpCipher
) -> AsyncIterator[bytes]:
    """Encrypt each streamed text chunk into a length-prefixed AES-256-GCM frame."""
    async for chunk in source:
        if chunk:
            yield cipher.encrypt_response_chunk(chunk.encode("utf-8"))


async def decrypt_framed_text_stream(
    byte_chunks: AsyncIterator[bytes], cipher: LanHttpCipher
) -> AsyncIterator[str]:
    """Decrypt a stream of length-prefixed AES-256-GCM frames back into UTF-8 text."""
    buf = bytearray()
    async for raw in byte_chunks:
        if not raw:
            continue
        buf.extend(raw)
        while len(buf) >= 4:
            frame_len = struct.unpack("!I", buf[:4])[0]
            if frame_len == 0 or frame_len > LAN_HTTP_MAX_FRAME_BYTES:
                raise LanPairError("Invalid encrypted LAN response frame size.", 502, code="lan_http_bad_frame")
            if len(buf) < 4 + frame_len:
                break
            frame = bytes(buf[4 : 4 + frame_len])
            del buf[: 4 + frame_len]
            plaintext = cipher.decrypt_response_frame(frame)
            try:
                yield plaintext.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise LanPairError(
                    "Encrypted LAN response was not valid UTF-8.", 502, code="lan_http_bad_utf8"
                ) from exc
    if buf:
        raise LanPairError("Truncated encrypted LAN response stream.", 502, code="lan_http_truncated")


# ---------------------------------------------------------------------------
# UDP LAN discovery beacon (carries ZERO secrets or PINs)
# ---------------------------------------------------------------------------


def _send_beacon_once(payload: bytes) -> None:
    """Broadcast a single non-secret discovery beacon on link-local multicast + LAN broadcast."""
    with suppress(OSError):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP) as sock:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
            sock.sendto(payload, (BEACON_GROUP, BEACON_PORT))
    # Also send subnet broadcast for Wi-Fi networks that filter multicast.
    with suppress(OSError):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.sendto(payload, ("255.255.255.255", BEACON_PORT))


def discover_lan_beacons(timeout_seconds: float = DISCOVER_TIMEOUT_SECONDS) -> list[dict[str, Any]]:
    """Listen briefly for active POTLUCK-LAN-1 pairing beacons on the local LAN."""
    found: dict[tuple[str, int], dict[str, Any]] = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            with suppress(OSError):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        sock.bind(("", BEACON_PORT))
        with suppress(OSError):
            mreq = struct.pack("4s4s", socket.inet_aton(BEACON_GROUP), socket.inet_aton("0.0.0.0"))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        deadline = time.monotonic() + timeout_seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sock.settimeout(min(0.4, remaining))
            try:
                raw, (src_ip, _src_port) = sock.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                break
            if not is_allowed_lan_ip(src_ip):
                continue
            try:
                msg = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if not isinstance(msg, dict) or msg.get("m") != BEACON_MAGIC:
                continue
            port = msg.get("p")
            sid = msg.get("sid")
            if not (isinstance(port, int) and 1024 <= port <= 65535 and isinstance(sid, str) and len(sid) == 16):
                continue
            key = (src_ip, port)
            found[key] = {
                "host": src_ip,
                "port": port,
                "sessionId": sid,
                "nodeName": sanitize_node_name(msg.get("h")),
            }
    except OSError:
        return []
    finally:
        with suppress(OSError):
            sock.close()
    return list(found.values())


# ---------------------------------------------------------------------------
# Active pairing session manager
# ---------------------------------------------------------------------------


@dataclass
class _PairingSession:
    session_id: str
    pin: str
    salt: bytes
    server_scalar: int
    password_scalar: int
    server_share_bytes: bytes
    node_name: str
    port: int
    addresses: list[str]
    created_mono: float
    expires_mono: float
    attempts: int = 0
    beacon_task: asyncio.Task[None] | None = field(default=None, repr=False)


class LanPairManager:
    """Manages one active inbound LAN pairing session and outbound join handshakes."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._session: _PairingSession | None = None
        self._last_paired: dict[str, Any] | None = None
        self._last_paired_session_id: str | None = None

    def _expire_if_needed(self) -> None:
        if self._session and time.monotonic() >= self._session.expires_mono:
            self._cancel_beacon(self._session)
            self._session = None

    @staticmethod
    def _cancel_beacon(session: _PairingSession | None) -> None:
        if session and session.beacon_task and not session.beacon_task.done():
            session.beacon_task.cancel()

    def has_active_session(self) -> bool:
        self._expire_if_needed()
        return self._session is not None

    async def start_session(
        self,
        *,
        port: int,
        node_name: str | None = None,
        ttl_seconds: int = PAIR_TTL_SECONDS,
        enable_beacon: bool = True,
    ) -> dict[str, Any]:
        validate_port(port)
        ttl = max(30, min(int(ttl_seconds), 600))
        async with self._lock:
            self._cancel_beacon(self._session)
            session_id = secrets.token_hex(8)
            pin = f"{secrets.randbelow(1_000_000):06d}"
            salt = secrets.token_bytes(16)
            server_scalar = _spake2_random_scalar()
            password_scalar = _spake2_password_scalar(pin, salt, session_id)
            server_share_bytes = _spake2_server_share(server_scalar, password_scalar)
            name = sanitize_node_name(node_name)
            addresses = detect_local_lan_ips()
            now = time.monotonic()
            session = _PairingSession(
                session_id=session_id,
                pin=pin,
                salt=salt,
                server_scalar=server_scalar,
                password_scalar=password_scalar,
                server_share_bytes=server_share_bytes,
                node_name=name,
                port=port,
                addresses=addresses,
                created_mono=now,
                expires_mono=now + ttl,
            )
            self._session = session
            self._last_paired = None
            self._last_paired_session_id = None
            if enable_beacon and os.environ.get("POTLUCK_LAN_PAIR_DISABLE_BEACON", "0") != "1":
                fp = hashlib.sha256(session_id.encode("ascii") + salt).hexdigest()[:16]
                payload = json.dumps(
                    {"m": BEACON_MAGIC, "sid": session_id, "h": name, "p": port, "fp": fp},
                    separators=(",", ":"),
                ).encode("utf-8")
                session.beacon_task = asyncio.create_task(self._beacon_loop(session, payload))
            logger.info("lan_pair_session_started session_id=%s port=%d ttl=%d", session_id, port, ttl)
            return {
                "active": True,
                "sessionId": session_id,
                "pin": pin,
                "formattedPin": format_pin(pin),
                "nodeName": name,
                "port": port,
                "addresses": addresses,
                "expiresInSeconds": ttl,
            }

    async def _beacon_loop(self, session: _PairingSession, payload: bytes) -> None:
        try:
            while self._session is session and time.monotonic() < session.expires_mono:
                await asyncio.to_thread(_send_beacon_once, payload)
                await asyncio.sleep(BEACON_INTERVAL_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.debug("lan_pair_beacon_stopped", exc_info=True)

    async def status(self) -> dict[str, Any]:
        async with self._lock:
            self._expire_if_needed()
            if self._session is None:
                return {
                    "active": False,
                    "pairedPeer": self._last_paired,
                    "pairedSessionId": self._last_paired_session_id,
                    "peers": list_peers(),
                }
            remaining = max(0, int(round(self._session.expires_mono - time.monotonic())))
            return {
                "active": True,
                "sessionId": self._session.session_id,
                "formattedPin": format_pin(self._session.pin),
                "nodeName": self._session.node_name,
                "port": self._session.port,
                "addresses": list(self._session.addresses),
                "expiresInSeconds": remaining,
                "attempts": self._session.attempts,
                "maxAttempts": MAX_PAIR_ATTEMPTS,
                "pairedPeer": None,
                "peers": list_peers(),
            }

    async def cancel_session(self) -> dict[str, Any]:
        async with self._lock:
            was_active = self._session is not None
            self._cancel_beacon(self._session)
            self._session = None
            return {"cancelled": was_active, "active": False}

    async def handle_hello(self, body: dict[str, Any], client_host: str) -> dict[str, Any]:
        if not is_allowed_lan_ip(client_host):
            raise LanPairError("LAN pairing is only accepted from local network addresses.", 403, code="lan_pair_forbidden")
        async with self._lock:
            self._expire_if_needed()
            session = self._session
            if session is None:
                raise LanPairError("No active pairing session on this machine.", 403, code="lan_pair_inactive")
            req_sid = body.get("sessionId")
            if req_sid is not None and req_sid != session.session_id:
                raise LanPairError("Pairing session ID does not match.", 403, code="lan_pair_session_mismatch")
            return {
                "protocol": SPAKE2_PROTOCOL,
                "sessionId": session.session_id,
                "serverPub": session.server_share_bytes.hex(),
                "salt": session.salt.hex(),
                "nodeName": session.node_name,
                "port": session.port,
            }

    async def handle_complete(self, body: dict[str, Any], client_host: str) -> dict[str, Any]:
        client_ip = validate_lan_host(client_host)
        async with self._lock:
            self._expire_if_needed()
            session = self._session
            if session is None:
                raise LanPairError("No active pairing session on this machine.", 403, code="lan_pair_inactive")
            if body.get("sessionId") != session.session_id:
                raise LanPairError("Pairing session ID does not match.", 403, code="lan_pair_session_mismatch")
            peer_port = validate_port(body.get("peerPort"))
            peer_name = sanitize_node_name(body.get("nodeName"))
            try:
                client_share_bytes = bytes.fromhex(str(body.get("clientPub") or ""))
                client_proof = bytes.fromhex(str(body.get("clientProof") or ""))
                if len(client_share_bytes) not in (33, 65) or len(client_proof) != 32:
                    raise ValueError("invalid key/proof length")
                # Normalize compressed SEC1 for transcript consistency; rejects off-curve & identity points.
                canonical_client_share = _p256_encode_point(_p256_decode_point(client_share_bytes))
            except Exception as exc:
                raise LanPairError("Malformed pairing key exchange payload.", 400, code="lan_pair_bad_handshake") from exc

            try:
                k_bytes = _spake2_server_shared_point(
                    session.server_scalar,
                    session.password_scalar,
                    canonical_client_share,
                )
                expected_client_proof, server_proof, peer_secret, peer_id = _derive_spake2_materials(
                    k_bytes,
                    session.password_scalar,
                    session.salt,
                    session.session_id,
                    canonical_client_share,
                    session.server_share_bytes,
                )
                proof_ok = hmac.compare_digest(expected_client_proof, client_proof)
            except ValueError:
                # Fail uniformly on identity cancellation (e.g., crafted pA = w * M) so
                # callers cannot distinguish a guessed password scalar via HTTP 400 vs 403.
                proof_ok = False
                server_proof = b""
                peer_secret = ""
                peer_id = ""

            if not proof_ok:
                session.attempts += 1
                remaining = MAX_PAIR_ATTEMPTS - session.attempts
                logger.warning("lan_pair_pin_mismatch session_id=%s attempts=%d", session.session_id, session.attempts)
                if session.attempts >= MAX_PAIR_ATTEMPTS:
                    self._cancel_beacon(session)
                    self._session = None
                    raise LanPairError(
                        "Too many incorrect PIN attempts; pairing session was cancelled. Run potluck pair again.",
                        403,
                        code="lan_pair_burned",
                    )
                raise LanPairError(
                    f"Incorrect pairing PIN ({remaining} attempt(s) remaining).",
                    403,
                    code="lan_pair_pin_mismatch",
                )

            record = {
                "peer_id": peer_id,
                "node_name": peer_name,
                "host": client_ip,
                "port": peer_port,
                "secret": peer_secret.hex(),
                "paired_at": round(time.time(), 3),
            }
            _upsert_peer(record)
            public_record = _public_peer(record)
            self._last_paired = public_record
            self._last_paired_session_id = session.session_id
            self._cancel_beacon(session)
            self._session = None
            logger.info("lan_pair_completed peer_id=%s host=%s port=%d", peer_id, client_ip, peer_port)
            return {
                "ok": True,
                "peerId": peer_id,
                "nodeName": session.node_name,
                "port": session.port,
                "serverProof": server_proof.hex(),
            }

    async def join_peer(
        self,
        *,
        pin: str,
        local_port: int,
        host: str | None = None,
        port: int | None = None,
        node_name: str | None = None,
    ) -> dict[str, Any]:
        pin_digits = normalize_pin(pin)
        validate_port(local_port)
        local_node = sanitize_node_name(node_name)

        target_host: str
        target_port: int
        discovered_sid: str | None = None

        if host:
            raw_host = host.strip()
            if ":" in raw_host and not raw_host.startswith("[") and raw_host.count(":") == 1:
                h_part, p_part = raw_host.rsplit(":", 1)
                if p_part.isdigit():
                    raw_host = h_part
                    if port is None:
                        port = int(p_part)
            elif raw_host.startswith("[") and "]:" in raw_host:
                h_part, p_part = raw_host.rsplit("]:", 1)
                if p_part.isdigit():
                    raw_host = h_part + "]"
                    if port is None:
                        port = int(p_part)
            target_host = validate_lan_host(raw_host)
            target_port = validate_port(port if port is not None else 8321)
        else:
            beacons = await asyncio.to_thread(discover_lan_beacons, DISCOVER_TIMEOUT_SECONDS)
            if not beacons:
                raise LanPairError(
                    "No pairing machine found on the local network. Make sure potluck pair is running on the other machine, or pass its IP explicitly: potluck pair <ip> <pin>.",
                    404,
                    code="lan_pair_not_found",
                )
            if len(beacons) > 1:
                choices = ", ".join(f"{b['nodeName']} ({b['host']}:{b['port']})" for b in beacons)
                raise LanPairError(
                    f"Multiple machines are open for pairing ({choices}). Pass the target IP: potluck pair <ip> <pin>.",
                    409,
                    code="lan_pair_multiple_found",
                )
            target_host = validate_lan_host(beacons[0]["host"])
            target_port = validate_port(beacons[0]["port"])
            discovered_sid = beacons[0]["sessionId"]

        base = f"http://{f'[{target_host}]' if ':' in target_host else target_host}:{target_port}"

        async with httpx.AsyncClient(timeout=8.0, trust_env=False) as client:
            try:
                hello_resp = await client.post(
                    f"{base}/peer/lan-pair/hello",
                    json={"sessionId": discovered_sid} if discovered_sid else {},
                )
            except httpx.HTTPError as exc:
                raise LanPairError(
                    f"Could not reach {target_host}:{target_port}. Check that potluck up and potluck pair are running there and port {target_port} is reachable on your LAN.",
                    502,
                    code="lan_pair_unreachable",
                ) from exc
            if hello_resp.status_code != 200:
                detail = _extract_detail(hello_resp) or f"Pairing hello refused (HTTP {hello_resp.status_code})."
                raise LanPairError(detail, hello_resp.status_code, code="lan_pair_refused")
            hello = hello_resp.json()
            remote_protocol = hello.get("protocol")
            if remote_protocol != SPAKE2_PROTOCOL:
                raise LanPairError(
                    f"Remote machine uses incompatible LAN pairing protocol ({remote_protocol!r}; expected {SPAKE2_PROTOCOL!r}). Update Potluck on both machines.",
                    502,
                    code="lan_pair_protocol_mismatch",
                )
            try:
                session_id = str(hello["sessionId"])
                server_share_raw = bytes.fromhex(str(hello["serverPub"]))
                salt = bytes.fromhex(str(hello["salt"]))
                if len(server_share_raw) not in (33, 65) or len(salt) != 16:
                    raise ValueError("invalid server share/salt")
                # Validate server share is on P-256 and non-identity; normalize to compressed SEC1.
                server_share_bytes = _p256_encode_point(_p256_decode_point(server_share_raw))
                w = _spake2_password_scalar(pin_digits, salt, session_id)
                client_scalar = _spake2_random_scalar()
                client_share_bytes = _spake2_client_share(client_scalar, w)
                k_bytes = _spake2_client_shared_point(client_scalar, w, server_share_bytes)
            except Exception as exc:
                raise LanPairError("Invalid handshake response from remote machine.", 502, code="lan_pair_bad_handshake") from exc

            client_proof, expected_server_proof, peer_secret, peer_id = _derive_spake2_materials(
                k_bytes,
                w,
                salt,
                session_id,
                client_share_bytes,
                server_share_bytes,
            )

            try:
                complete_resp = await client.post(
                    f"{base}/peer/lan-pair/complete",
                    json={
                        "sessionId": session_id,
                        "clientPub": client_share_bytes.hex(),
                        "clientProof": client_proof.hex(),
                        "nodeName": local_node,
                        "peerPort": local_port,
                    },
                )
            except httpx.HTTPError as exc:
                raise LanPairError(
                    f"Connection to {target_host}:{target_port} dropped during pairing.",
                    502,
                    code="lan_pair_unreachable",
                ) from exc
            if complete_resp.status_code != 200:
                detail = _extract_detail(complete_resp) or f"Pairing rejected (HTTP {complete_resp.status_code})."
                code = complete_resp.headers.get("X-Potluck-Error") or "lan_pair_rejected"
                raise LanPairError(detail, complete_resp.status_code, code=code)

            done = complete_resp.json()
            try:
                server_proof = bytes.fromhex(str(done.get("serverProof") or ""))
            except ValueError as exc:
                raise LanPairError("Remote machine returned malformed server proof.", 502, code="lan_pair_bad_handshake") from exc
            if not hmac.compare_digest(expected_server_proof, server_proof):
                raise LanPairError(
                    "Remote machine failed mutual PIN verification; pairing aborted.",
                    403,
                    code="lan_pair_server_proof_mismatch",
                )

            remote_name = sanitize_node_name(done.get("nodeName") or hello.get("nodeName"))
            remote_port = validate_port(int(done.get("port") or target_port))
            record = {
                "peer_id": peer_id,
                "node_name": remote_name,
                "host": target_host,
                "port": remote_port,
                "secret": peer_secret.hex(),
                "paired_at": round(time.time(), 3),
            }
            _upsert_peer(record)
            logger.info("lan_pair_joined peer_id=%s host=%s port=%d", peer_id, target_host, remote_port)
            return {
                "paired": True,
                "peer": _public_peer(record),
            }

    async def close(self) -> None:
        async with self._lock:
            self._cancel_beacon(self._session)
            self._session = None


def _extract_detail(resp: httpx.Response) -> str:
    try:
        data = resp.json()
        if isinstance(data, dict) and isinstance(data.get("detail"), str):
            return data["detail"]
    except ValueError:
        pass
    return ""


_manager: LanPairManager | None = None


def get_lan_pair_manager() -> LanPairManager:
    global _manager
    if _manager is None:
        _manager = LanPairManager()
    return _manager


def reset_lan_pair_manager() -> None:
    """Reset module state (for tests)."""
    global _manager
    if _manager is not None:
        _manager._cancel_beacon(_manager._session)
    _manager = None
    _replay_guard.clear()
