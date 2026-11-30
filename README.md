<h1 align="center">
  <img width="128" src="apps/desktop/electron/icons/icon-512.png" alt="Potluck"><br>
  Potluck
</h1>

<p align="center">
  <strong>Pool your Macs, Windows PCs, and Linux GPUs over encrypted WireGuard into one private OpenAI API.</strong>
</p>

<p align="center">
  <a href="https://trypotluck.ai">Website</a> ·
  <a href="docs/managed-split-models.md">Split Models Guide</a> ·
  <a href="apps/cli/README.md">CLI Reference</a> ·
  <a href="docs/inference-benchmarks.md">Benchmarks</a> ·
  <a href="docs/security/threat-model.md">Security Model</a>
</p>

Most developers and small teams already own plenty of GPU and unified memory — spread across a MacBook Pro, a Windows gaming PC, and a Linux workstation. Running a 27B–70B local model across mixed hardware usually means choosing between unauthenticated `llama-server --rpc` sockets exposed on your LAN, Apple-only clusters, or Kubernetes/vLLM stacks that assume homogeneous Linux NVIDIA racks.

**Potluck** connects the machines you already own over an encrypted WireGuard mesh and exposes a single local OpenAI/Anthropic-compatible gateway at `http://127.0.0.1:8321/v1` for Cursor, Aider, OpenCode, Codex CLI, Continue, or plain `curl`:

- **Zero-account 60-second LAN pairing (`potluck pair`):** Pair two machines on the same Wi-Fi, Ethernet, or private VPN with a 6-digit PIN — zero cloud account and zero root daemon required. Uses an ephemeral X25519 handshake bound to the PIN, per-request HMAC-SHA256 authentication, and **AES-256-GCM encrypted RPC WebSocket tunnels**. (Optional WireGuard mesh via `potluck connect` adds cross-network DERP relay when you want remote access.)
- **Mixed-GPU model splitting (`Mac Metal` + `Linux CUDA` + `Windows/Linux Vulkan`):** Built on pinned `llama.cpp` `b12830` (RPC `10.0.2`, patching `CVE-2026-137567`). Native `rpc-server` binds **only** `127.0.0.1`; bytes cross your WireGuard mesh or encrypted LAN inside leased, source-authenticated WebSocket tunnels.
- **Idle-only auto-yielding + self-healing failover (`--idle-only`):** Let Macs, Linux boxes, and Windows PCs join your pool only while idle, release GPU VRAM back to the owner in **< 10 ms** (`8.9 ms` measured on Apple M2 Pro Metal) the instant they touch keyboard/mouse or launch an external GPU/CPU workload, and **automatically rebalance** the active split onto remaining idle GPUs (or local fallback) without dropping `localhost:8321/v1`.
- **Live WireGuard GPU dashboard (`potluck split top`):** Real-time terminal monitor showing every paired Mac Metal, Linux CUDA, and Windows Vulkan machine, live memory bars, RTT, `--idle-only` countdowns, and self-healing failover events (`[i]` toggles local idle-only sharing live).
- **Fast reloads & hybrid-model support:** Local worker weight caching (`rpc-server -c`) avoids re-transferring gigabytes on restart (`35.5×` faster warm reloads in live testing), `--ctx-checkpoints-device` keeps Qwen3.5/3.8 recurrent state on-device across turns, and `chat_template_kwargs` (e.g. `{"enable_thinking": false}`) passes straight through the gateway.
- **Whole-model mesh routing when splitting isn't needed:** If a model already fits on one of your machines, route to it whole at full GPU speed instead of paying network hop latency.
- **Honest physics-aware planner (`potluck split plan`):** Measures live worker RTT, computes exact GGUF + KV memory requirements (including hybrid `full_attention_interval`), and explicitly warns when a model already fits locally, will spill to CPU, or crosses Wi-Fi / high-latency links.
- **Exact SHA-256 weight pinning (`potluck.lock`):** Commit a project lockfile so every local and mesh-routed request verifies exact GGUF bytes with zero silent model substitution.

---

## How Potluck Compares

| Feature | **Potluck** | Raw `llama-server --rpc` | `exo` | `LM Link` | `GPUStack` |
| --- | --- | --- | --- | --- | --- |
| **Mac Metal + Linux CUDA + Windows Vulkan** | **Yes** | Manual builds | Apple MLX focus | No cross-GPU split | Linux datacenter focus |
| **Encrypted, leased RPC transport** | **WireGuard + leased WS (loopback-only RPC)** | Plaintext unauth TCP | LAN unencrypted | Tailscale tunnel | Cluster LAN |
| **Worker weight disk caching (`-c`)** | **On by default (`LLAMA_CACHE`)** | Manual flag | Full-model download | N/A | Full-model download |
| **Idle-only GPU auto-yielding** | **Built in (`--idle-only`, `< 10 ms` release)** | None | None | None | Manual drain |
| **Device context checkpoints (Qwen3.5/3.8)** | **Built-in patched `b12830`** | Host RAM transfer | N/A | N/A | Stock upstream |
| **Honest local-vs-split planner** | **Live RTT + GGUF/KV advisory** | None | Auto-splits | Routing only | Manual |
| **Setup complexity** | **CLI + hash-verified `install-engine`** | Compile per OS | Python + MLX | Closed desktop GUI | Server + worker cluster |

---

## 2-Minute Quickstart

### 1. Install Potluck

```bash
# macOS (Apple Silicon) or Linux (x86-64) — one-line SHA-256-verified CLI installer (0.1.13)
curl -fsSL https://trypotluck.ai/install.sh | sh
```

Or install via Homebrew (`brew install newtorob/potluck/potluck`), or grab standalone archives from [GitHub Releases](https://github.com/newtorob/potluck-ai/releases) / [trypotluck.ai](https://trypotluck.ai). For Windows workers or source checkouts without a packaged split engine, fetch the pinned, SHA-256-verified official `b12830` engine binaries in one command:

```bash
potluck split install-engine                  # auto-picks metal / vulkan / cuda
potluck split install-engine --backend vulkan # Windows AMD/NVIDIA/Intel GPU worker
potluck split install-engine --backend cuda   # NVIDIA CUDA worker
```

### 2. Run a Local Model & Enable the OpenAI Gateway

```bash
potluck setup              # recommends, downloads, loads, and tests a fitting model
potluck gateway enable     # enables authenticated http://127.0.0.1:8321/v1
potluck run "Say hello" --scope local
```

### 3. Pair & Split a Large Model Across Your Machines (Zero Account Needed on LAN)

**On each worker machine** (Mac, Linux, or Windows PC):

```bash
potluck up
potluck pair                                  # displays a 6-digit LAN pairing PIN (no login, no root daemon)
potluck split worker on --idle-only           # auto-yields VRAM the instant you return (or omit --idle-only for always-on)
```

**On the head machine** (holds the pinned GGUF and serves your tools):

```bash
potluck up
potluck pair 482-917                                                         # auto-discovers worker on LAN (or pass <ip> <pin>)
potluck models pin qwen3.8-27b-iq4-xs
potluck split workers                                                        # discover online workers + RTT + backend
potluck split plan  qwen3.8-27b-iq4-xs --peer win-gpu --context 16384        # honest memory/RTT check before loading
potluck split start qwen3.8-27b-iq4-xs --peer win-gpu --context 16384        # load across head + worker GPUs (auto-failover ON)
potluck split top                                                            # live GPU pool dashboard (VRAM, RTT, idle-guard, failover)
```

### 4. Point Any OpenAI / Anthropic / Coding Client at `localhost:8321/v1`

```bash
curl -s http://127.0.0.1:8321/v1/chat/completions \
  -H "Authorization: Bearer $POTLUCK_GATEWAY_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "qwen3.8-27b-iq4-xs",
    "messages": [{"role": "user", "content": "Write a 1-line Python quicksort."}],
    "chat_template_kwargs": {"enable_thinking": false}
  }'
```

Works with **Cursor**, **Aider** (`potluck launch aider`), **OpenCode** (`potluck launch opencode`), **Codex CLI** (`/v1/responses`), **Continue**, and Potluck's built-in terminal agent (`potluck`).

---

## Real Measured Numbers (Not Marketing Estimates)

Every number below was measured on real consumer hardware running pinned `llama.cpp` `b12830` (`RPC 10.0.2`) with Potluck's `--ctx-checkpoints-device` patch and `rpc-server -c` disk cache:

- **Mixed-OS CUDA + Metal split over remote WireGuard (`7.5 ms` RTT, `1.36 MB/s` link, 2026-11-28):**
  - Model: `Qwen3.8-27B IQ4_XS` (`15.32 GiB`, `8192` ctx — too big for either single GPU) on Linux RTX 2080 Ti (`11 GiB`) head + macOS Apple M2 Pro Metal worker.
  - **Cold load:** `429.3 s` → **Warm reload (`rpc-server -c`):** `12.1 s` (**`35.5×` faster**; worker weights served straight from local SSD cache).
  - Hybrid DeltaNet KV footprint: `512 MiB` total (`320 MiB` CUDA0 + `32 MiB` RPC0 + `160 MiB` CPU); `chat_template_kwargs: {"enable_thinking": false}` returns clean direct answers with prefix + device-checkpoint reuse across turns (`~4.4–5.0 tok/s` even with partial CPU spill over a remote link).
- **Full-GPU LAN split with `--ctx-checkpoints-device` (2026-10-22):**
  - `Qwen3.8-27B IQ4_XS` across Linux RTX 2080 Ti head + Windows RX 6600 XT Vulkan worker (all layers on GPU at `768 MiB` VRAM headroom): 8 multi-turn agent turns dropped from **`110.0 s` → `42.3 s`** (`2.6×` faster) by keeping recurrent checkpoints in device memory instead of host RAM.
- **Idle-only auto-yielding latency (2026-11-28):**
  - On Apple M2 Pro Metal with live `b12830` `rpc-server` bound to `127.0.0.1`, returning from idle via macOS `IOHIDSystem` (`HIDIdleTime`) tore down the worker and released GPU memory in **`8.9 ms`**, notifying the head with `409 split_worker_yielded` while keeping local SSD cache warm for instant rejoin when idle again.
- **Honest physics rule:** Splitting is for **capacity** (running a 27B–70B model that won't fit on one GPU), not magic speedups on small models. If an 8B model fits on one GPU, `potluck split plan` will tell you to run it whole (`--scope local` or `--scope mine`) instead.

More methodology and raw results are in [docs/inference-benchmarks.md](docs/inference-benchmarks.md) and [docs/managed-split-models.md](docs/managed-split-models.md).

---

## Using with Codex CLI

Codex talks to Potluck via `/v1/responses` (verified with `qwen3-8b-q4` at `16384` context). Set `runtime.context_size` to at least `16384` in `~/.potluck/config.json`, create a model catalog entry with `apply_patch_tool_type = "freeform"` and `prefer_websockets = false`, and point `~/.codex/config.toml` at `http://127.0.0.1:8321/v1`:

```toml
model = "qwen3-8b-q4"
model_provider = "potluck"
model_catalog_json = "/Users/you/.potluck/codex-catalog.json"

[model_providers.potluck]
name = "potluck"
base_url = "http://127.0.0.1:8321/v1"
wire_api = "responses"
env_key = "POTLUCK_GATEWAY_KEY"
http_headers = { "X-Potluck-Scope" = "local" }
stream_idle_timeout_ms = 600000
request_max_retries = 0
stream_max_retries = 0
```

---

## Architecture

| Path | What it is |
| --- | --- |
| `apps/cli` | `potluck` CLI: split orchestration, model pinning, gateway controls, diagnostics, and terminal coding agent |
| `apps/desktop/python` | Local runtime engine (FastAPI): `llama.cpp` local/split supervisor, OpenAI/Anthropic/Responses gateway, and topology planner |
| `apps/desktop/go/potluck-mesh` | WireGuard mesh sidecar with direct LAN peering and encrypted DERP relay fallback |
| `scripts/build-split-engine.py` | Reproducible pinned `llama.cpp` source builder (Metal / CUDA / Vulkan / CPU) with SHA-256-verified patches |
| `apps/desktop/electron`, `apps/desktop/frontend` | Optional desktop UI shell |
| `services/coordinator`, `services/api`, `services/derp` | Household mesh control plane, member auth (never handles prompts), and relay |
| `docs` | Architecture notes, security threat model, split guide, and inference benchmarks |

---

## Build From Source

Requires Python 3.11+, Node 20+, `pnpm`, Go, and CMake (if compiling the split engine locally).

```bash
# Build the patched b12830 split engine for this machine (Metal / CUDA / Vulkan / CPU)
python3 scripts/build-split-engine.py --source /path/to/llama.cpp --backend metal

# Run Python and CLI test suites
cd apps/desktop/python && .venv/bin/python -m pytest -q tests/test_split*.py tests/test_managed_split.py tests/test_gateway*.py
cd apps/cli && pnpm install && pnpm test
```

For full-stack local development (including the local coordinator/API in Docker), run `make setup && make dev`.

## Security & Privacy

- Prompts and model weights stay strictly on your own machines (`local` and `mine` scopes).
- Native `rpc-server` binds **only** `127.0.0.1`; worker leases are bound to live WireGuard household peers, source IP, engine commit, and 30-second heartbeats.
- Official prebuilt split binaries downloaded by `potluck split install-engine` are restricted to `github.com/ggml-org/llama.cpp` release URLs and verified against exact pinned SHA-256 digests before extraction.
- See [docs/security/threat-model.md](docs/security/threat-model.md) and [SECURITY.md](SECURITY.md).

## License

MIT. See [LICENSE](LICENSE). Built on [llama.cpp](https://github.com/ggml-org/llama.cpp) and [WireGuard](https://www.wireguard.com/) / [wireguard-go](https://git.zx2c4.com/wireguard-go/).
