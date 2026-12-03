"""Zero-account direct LAN peer pairing, HMAC request auth, and AES-GCM tunnel crypto.

Lets two machines owned by the same user pair directly on a local network (or
private VPN like Tailscale) with a short-lived 6-digit PIN and zero cloud
account or privileged WireGuard daemon.

Security properties:
  1. Fail-closed by default: with no active pairing session, /peer/lan-pair/*
     returns 403. With no paired peers in lan-peers.json, non-loopback LAN
     callers get 403 on all /peer/* routes.
  2. Zero plaintext secret on the wire: pairing performs an ephemeral X25519
     Diffie-Hellman exchange bound to the 6-digit PIN via HKDF-SHA256 and
     mutual HMAC proofs. Passive eavesdroppers cannot brute-force the PIN
     offline or recover the derived 256-bit peer secret.
  3. Bounded guessing: each pairing session expires after 5 minutes, allows at
     most 5 wrong PIN attempts before burning itself, and is single-use.
  4. Per-request authentication: every LAN /peer/* HTTP call and WebSocket
     tunnel carries X-Potluck-Peer-Auth (v1 HMAC-SHA256 over method, path,
     timestamp, nonce, and body SHA-256) with a 60s skew window and bounded
     replay nonce cache.
  5. Encrypted split tunnels & whole-model inference: binary llama.cpp RPC
     WebSocket frames and direct LAN /peer/chat/completions requests/streams
     are encrypted with AES-256-GCM using per-lease / per-request keys derived
     from the 256-bit peer secret via HKDF-SHA256, with strict direction and
     monotonic counter nonces.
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
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from potluck_local.utils.paths import data_dir

logger = logging.getLogger(__name__)

LAN_PEER_AUTH_HEADER = "X-Potluck-Peer-Auth"
LAN_TUNNEL_ENC_HEADER = "X-Potluck-Tunnel-Enc"
LAN_TUNNEL_ENC_SCHEME = "aes-256-gcm-v1"
LAN_HTTP_ENC_HEADER = "X-Potluck-Lan-Enc"
LAN_HTTP_ENC_SCHEME = "aes-256-gcm-v1"
LAN_HTTP_REQ_ID_HEADER = "X-Potluck-Lan-Req-Id"
LAN_HTTP_MAX_FRAME_BYTES = 2 * 1024 * 1024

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


def _derive_handshake_materials(
    shared_secret: bytes,
    salt: bytes,
    pin_digits: str,
    session_id: str,
    client_pub_bytes: bytes,
    server_pub_bytes: bytes,
) -> tuple[bytes, bytes, bytes, str]:
    """Derive (client_proof, server_proof, peer_secret, peer_id)."""
    pin_bytes = pin_digits.encode("ascii")
    handshake_key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=b"potluck-lan-pair-v1|" + pin_bytes,
    ).derive(shared_secret)
    transcript = session_id.encode("ascii") + b"|" + client_pub_bytes + b"|" + server_pub_bytes
    client_proof = hmac.new(handshake_key, b"client-proof|" + transcript, hashlib.sha256).digest()
    server_proof = hmac.new(handshake_key, b"server-proof|" + transcript, hashlib.sha256).digest()
    peer_secret = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=b"potluck-lan-peer-secret-v1|" + pin_bytes,
    ).derive(shared_secret)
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


def sign_ws_headers(peer: Mapping[str, Any], path: str, lease_token: str) -> dict[str, str]:
    """Return auth + encryption headers for a LAN split WebSocket tunnel."""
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
    token_hash = hashlib.sha256(lease_token.encode("utf-8")).hexdigest()
    sig = hmac.new(
        secret_bytes,
        _canonical_message("WS", path, ts, nonce, token_hash),
        hashlib.sha256,
    ).hexdigest()
    return {
        LAN_PEER_AUTH_HEADER: f"v1:{peer_id}:{ts}:{nonce}:{sig}",
        LAN_TUNNEL_ENC_HEADER: LAN_TUNNEL_ENC_SCHEME,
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
    """Verify X-Potluck-Peer-Auth on an inbound WebSocket split tunnel."""
    header_val = headers.get(LAN_PEER_AUTH_HEADER) or headers.get(LAN_PEER_AUTH_HEADER.lower())
    if not header_val or not lease_token:
        return None
    token_hash = hashlib.sha256(lease_token.encode("utf-8")).hexdigest()
    return _verify_auth_header(header_val, "WS", path, token_hash, client_host)


# ---------------------------------------------------------------------------
# AES-256-GCM encrypted WebSocket tunnel framing (LAN split transport)
# ---------------------------------------------------------------------------


class TunnelCipher:
    """Per-lease AES-256-GCM frame cipher with direction-separated monotonic nonces."""

    _AAD = b"potluck-lan-rpc-v1"
    _NONCE_LEN = 12
    _TAG_LEN = 16

    def __init__(self, peer_secret_hex: str, lease_token: str, *, is_head: bool) -> None:
        key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=lease_token.encode("utf-8"),
            info=b"potluck-lan-tunnel-v1",
        ).derive(bytes.fromhex(peer_secret_hex))
        self._aead = AESGCM(key)
        self._send_dir = 0 if is_head else 1
        self._recv_dir = 1 if is_head else 0
        self._send_seq = 0
        self._recv_seq = 0

    def encrypt(self, plaintext: bytes) -> bytes:
        seq = self._send_seq
        self._send_seq += 1
        nonce = struct.pack("!B3xQ", self._send_dir, seq)
        return nonce + self._aead.encrypt(nonce, plaintext, self._AAD)

    def decrypt(self, frame: bytes) -> bytes:
        if len(frame) < self._NONCE_LEN + self._TAG_LEN:
            raise LanPairError("Truncated encrypted tunnel frame.", 400, code="tunnel_decrypt_failed")
        nonce = frame[: self._NONCE_LEN]
        ciphertext = frame[self._NONCE_LEN :]
        direction, seq = struct.unpack("!B3xQ", nonce)
        if direction != self._recv_dir or seq != self._recv_seq:
            raise LanPairError("Out-of-order or replayed encrypted tunnel frame.", 403, code="tunnel_replay")
        try:
            plaintext = self._aead.decrypt(nonce, ciphertext, self._AAD)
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
    private_key: X25519PrivateKey
    public_key_bytes: bytes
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
            priv = X25519PrivateKey.generate()
            pub_bytes = priv.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
            session_id = secrets.token_hex(8)
            pin = f"{secrets.randbelow(1_000_000):06d}"
            salt = secrets.token_bytes(16)
            name = sanitize_node_name(node_name)
            addresses = detect_local_lan_ips()
            now = time.monotonic()
            session = _PairingSession(
                session_id=session_id,
                pin=pin,
                salt=salt,
                private_key=priv,
                public_key_bytes=pub_bytes,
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
                "sessionId": session.session_id,
                "serverPub": session.public_key_bytes.hex(),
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
                client_pub_bytes = bytes.fromhex(str(body.get("clientPub") or ""))
                client_proof = bytes.fromhex(str(body.get("clientProof") or ""))
                if len(client_pub_bytes) != 32 or len(client_proof) != 32:
                    raise ValueError("invalid key/proof length")
                peer_pub = X25519PublicKey.from_public_bytes(client_pub_bytes)
                shared = session.private_key.exchange(peer_pub)
            except Exception as exc:
                raise LanPairError("Malformed pairing key exchange payload.", 400, code="lan_pair_bad_handshake") from exc

            expected_client_proof, server_proof, peer_secret, peer_id = _derive_handshake_materials(
                shared,
                session.salt,
                session.pin,
                session.session_id,
                client_pub_bytes,
                session.public_key_bytes,
            )
            if not hmac.compare_digest(expected_client_proof, client_proof):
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
        priv = X25519PrivateKey.generate()
        client_pub_bytes = priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )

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
            try:
                session_id = str(hello["sessionId"])
                server_pub_bytes = bytes.fromhex(str(hello["serverPub"]))
                salt = bytes.fromhex(str(hello["salt"]))
                if len(server_pub_bytes) != 32 or len(salt) != 16:
                    raise ValueError("invalid server key/salt")
                shared = priv.exchange(X25519PublicKey.from_public_bytes(server_pub_bytes))
            except Exception as exc:
                raise LanPairError("Invalid handshake response from remote machine.", 502, code="lan_pair_bad_handshake") from exc

            client_proof, expected_server_proof, peer_secret, peer_id = _derive_handshake_materials(
                shared,
                salt,
                pin_digits,
                session_id,
                client_pub_bytes,
                server_pub_bytes,
            )

            try:
                complete_resp = await client.post(
                    f"{base}/peer/lan-pair/complete",
                    json={
                        "sessionId": session_id,
                        "clientPub": client_pub_bytes.hex(),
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
