# Potluck security and threat model

This document describes the trust boundaries, implemented controls, and residual risks for Potluck's local runtime, zero-account LAN pairing, mixed-GPU model splitting, and optional WireGuard mesh.

Every control cites the exact file that implements it.

---

## Trust boundaries

- **Inside the trust boundary:** the machines you explicitly own and pair (via `potluck pair` or your private WireGuard household), and the integrity of your local OS account.
- **Outside the trust boundary:** untrusted devices on the same Wi-Fi/LAN (coffee shops, offices, apartments), unauthenticated network callers, and any third-party relay or internet observer.
- **No cloud prompt handling:** prompts, responses, and model weights travel strictly between your own paired machines. When using `potluck pair` on a LAN or private VPN, no cloud account or coordinator is involved at all.

---

## 1. Unauthenticated RPC exposure (`CVE-2026-137567`)

### Scenario

Upstream `llama.cpp rpc-server` speaks an unauthenticated TCP protocol. Binding it to `0.0.0.0` lets any device on the network execute arbitrary RPC operations or read/write tensor memory.

### Implemented mitigations

- **Loopback-only RPC binding.** Workers launch `rpc-server --host 127.0.0.1 --port <ephemeral>` strictly on loopback (`apps/desktop/python/potluck_local/services/split_manager.py`). Raw RPC ports are never opened to the LAN or WAN.
- **Source-bound, time-leased WebSocket tunnels.** Worker access requires acquiring a short-lived 30-second lease (`POST /peer/split/lease`) bound to the authenticated peer identity (`lan:<peer_id>` or verified WireGuard mesh IP), renewed periodically and revoked immediately on `potluck split stop`, worker yield, or expiry (`apps/desktop/python/potluck_local/services/split_manager.py`, `routers/split.py`).
- **Private worker weight cache.** `rpc-server -c` stores cached tensor blobs under `~/.potluck/split-cache` with `0700` permissions on POSIX.

### Residual risk

Any machine executing split layers processes model activations in its own GPU/system memory during inference. Only pair machines you or your team own and control.

---

## 2. Eavesdropping and spoofing on untrusted LANs (`potluck pair`)

### Scenario

Two machines pair on a shared office, hotel, or home Wi-Fi network. A passive observer sniffs traffic, or an active attacker tries to guess pairing PINs, replay signed HTTP requests, inject plaintext prompts, or hijack RPC streams.

### Implemented mitigations

- **Fail-closed peer surface.** The sidecar restricts non-loopback callers strictly to `/peer/*` and `/health` (`peer_access_middleware` in `apps/desktop/python/potluck_local/app.py`). With no active pairing session, `/peer/lan-pair/*` returns `403`. With no paired peer record in `lan-peers.json` (`0600` permissions), non-loopback LAN callers get `403` on all `/peer/*` routes and only `{"status": "ok"}` on `/health`.
- **Zero-plaintext X25519 + PIN pairing.** `potluck pair` generates a single-use 6-digit PIN and ephemeral X25519 keypair, deriving handshake proofs and a 256-bit per-peer secret via HKDF-SHA256 (`_derive_handshake_materials` in `services/lan_peers.py`). Neither the PIN nor the peer secret crosses the wire. Passive eavesdroppers cannot offline-brute-force the PIN. Sessions expire after 5 minutes, allow at most 5 wrong PIN guesses before burning themselves, and reject public internet IPs (RFC1918, link-local, and CGNAT only).
- **Per-request HMAC-SHA256 + replay guard.** Every LAN `/peer/*` HTTP request and WebSocket upgrade carries `X-Potluck-Peer-Auth` (HMAC-SHA256 over method, path, timestamp, random nonce, and body SHA-256) with a 60-second clock skew limit and bounded replay nonce cache (`verify_http_request`, `_ReplayGuard` in `services/lan_peers.py`).
- **AES-256-GCM encrypted RPC WebSockets.** Direct LAN split tunnels require `X-Potluck-Tunnel-Enc: aes-256-gcm-v1` (unencrypted upgrade attempts are refused with `403`). Binary RPC frames are encrypted using a per-lease key derived via HKDF-SHA256 with direction-separated monotonic counter nonces (`TunnelCipher` in `services/lan_peers.py`).
- **AES-256-GCM encrypted LAN whole-model inference.** Direct LAN calls to `POST /peer/chat/completions` require `X-Potluck-Lan-Enc: aes-256-gcm-v1` and a per-request random `X-Potluck-Lan-Req-Id` (plaintext JSON requests from LAN peers are refused with `403`). Both the request body and every streamed response chunk are encrypted with per-request HKDF-SHA256 keys and monotonic nonces (`LanHttpCipher` in `services/lan_peers.py`, `routers/peer.py`, `services/gateway_routing.py`).
- **Immediate local revocation.** `potluck pair remove <peer>` deletes the peer secret from `lan-peers.json`; subsequent requests fail authentication immediately.

### Residual risk

UDP LAN discovery beacons (`POTLUCK-LAN-1`) broadcast hostname, port, and opaque session ID (never PINs or secrets) on the local subnet only while an active pairing session is open. Users who prefer no broadcast can pass the IP directly (`potluck pair <ip> <pin>`).

---

## 3. Local privilege boundaries and gateway isolation

### Scenario

Another local process or browser tab on the user's machine tries to access private control routes (`/split/*`, `/lan/*`, `/models/*`) or call the OpenAI/Anthropic gateway (`/v1/*`).

### Implemented mitigations

- **Loopback sidecar token.** Private control endpoints (`/split/*`, `/lan/*`, `/account/*`, `/batches/*`, `/models/*`) require `Authorization: Bearer <POTLUCK_SIDECAR_TOKEN>` (`app.py`). `/split/*` and `/lan/*` fail closed (`503`) if no sidecar token is configured.
- **Separate opt-in gateway key.** `/v1/*` and `/api/*` use a separate opt-in key (`POTLUCK_GATEWAY_API_KEY` or `gateway.api_key` in `~/.potluck/config.json`) created via `potluck gateway enable`, so external editors never receive the sidecar control token.
- **Restricted CORS origins.** CORS only allows Electron app origins and local Vite dev ports (`_CORS_ORIGINS` in `app.py`).
- **Strict model path containment.** Model slugs are validated against path separators, `..`, and null bytes, and resolved strictly inside `models_dir()` (`_safe_model_dir` in `routers/models.py`).

---

## 4. Supply-chain and model weight integrity

### Scenario

A corrupted download, compromised mirror, or mismatched local file silently substitutes model weights or split engine binaries.

### Implemented mitigations

- **Pinned SHA-256 engine downloads.** `potluck split install-engine` restricts downloads strictly to official `github.com/ggml-org/llama.cpp` release URLs and verifies exact pinned SHA-256 digests before extracting binaries into `~/.potluck/split-engine` (`services/split_engine_install.py`).
- **Verified GGUF weights and `potluck.lock`.** Downloaded models are SHA-256 verified. When a repository commits `potluck.lock` (`potluck models pin`), local inference, whole-model peer routing (`X-Potluck-Model-SHA256`), and split loading all verify exact file SHA-256 and byte length before executing (`services/model_identity.py`, `services/split_manager.py`).
- **SHA-256 verified CLI releases.** `install.sh` verifies release archive digests against published `SHA256SUMS` before unpacking; macOS release bundles are Developer-ID signed.

---

## 5. Optional WireGuard mesh and DERP relay

### Scenario

Machines connect across separate networks via `potluck login` and `potluck connect` (optional; not required for single-machine or LAN `potluck pair`).

### Implemented mitigations

- **End-to-end WireGuard encryption.** Traffic between machines is encrypted by WireGuard (`wireguard-go`); the optional DERP relay (`services/derp`) forwards only opaque encrypted packets and never sees prompts or responses.
- **Roster-verified peer access.** `/peer/*` accepts WireGuard callers only when the source IP is in the mesh CIDR (`100.64.0.0/10`), listed as a reachable peer in the local mesh sidecar's household roster, and received on this machine's own mesh address (`services/peer_trust.py`).
- **Local Unix socket / named pipe IPC.** Control of `potluck-mesh` uses a permission-restricted Unix domain socket or Windows named pipe rather than TCP.

### Residual risk

A compromised machine already enrolled in a household mesh or paired via `potluck pair` can consume inference capacity on other paired machines until revoked. Users are responsible for endpoint security and disk encryption on their own machines.

---

## Reporting a vulnerability

To report a security issue, email `rob@trypotluck.ai`. See [SECURITY.md](../../SECURITY.md).
