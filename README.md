<h1 align="center">
  <img width="128" src="apps/desktop/electron/icons/icon-512.png" alt="Potluck"><br>
  Potluck
</h1>

<p align="center">
  Pool spare Mac, Linux, and Windows GPUs to run bigger local models behind one local OpenAI/Anthropic API.
</p>

<p align="center">
  <a href="https://trypotluck.ai">Website</a> ·
  <a href="docs/managed-split-models.md">Split Models Guide</a> ·
  <a href="apps/cli/README.md">CLI Reference</a> ·
  <a href="docs/inference-benchmarks.md">Benchmarks</a> ·
  <a href="docs/security/threat-model.md">Security Model</a>
</p>

Potluck wraps pinned `llama.cpp` (`b12830`, RPC `10.0.2`) into a small MIT CLI and local runtime so you can pool the machines you already have (for example a MacBook Pro, a Linux NVIDIA box, and a Windows Vulkan PC) without exposing unauthenticated `rpc-server` TCP ports on your LAN or compiling `llama.cpp` by hand on every OS.

Everything sits behind `http://127.0.0.1:8321/v1` (OpenAI `/v1/chat/completions`, `/v1/responses`, and Anthropic `/v1/messages`) for Cursor, Aider, OpenCode, Codex CLI, Continue, or `curl`.

## Quickstart (two machines on LAN, no account)

Prerequisite: **Node.js 20+**. Install the CLI (`0.1.14`, ~54 MB signed macOS `arm64` / ~127 MB Linux `x64`, SHA-256 verified before unpacking):

```bash
curl -fsSL https://trypotluck.ai/install.sh | sh
# or on macOS/Linux with Homebrew:
brew install newtorob/potluck/potluck
```

For Windows Vulkan workers or source checkouts without a packaged split engine, fetch the pinned, SHA-256-verified `b12830` engine binaries:

```bash
potluck split install-engine                  # auto-picks metal / vulkan / cuda
potluck split install-engine --backend vulkan # Windows AMD/NVIDIA/Intel GPU worker
potluck split install-engine --backend cuda   # NVIDIA CUDA worker
```

On the worker machine (starts the local runtime, displays a 6-digit LAN PIN, and shares GPU only while idle):

```bash
potluck up
potluck pair
potluck split worker on --idle-only
```

On the head machine (pairs over LAN with no cloud login or root daemon, installs the model, checks fit, and splits across ready GPUs automatically):

```bash
potluck up
potluck pair 482-917                                      # or: potluck pair <ip> 482-917
potluck pair list                                         # inspect paired peers (or: potluck pair remove <peer>)
potluck models install qwen3.8-27b-iq4-xs                 # download and verify GGUF weights
potluck split workers                                     # checks RTT, VRAM, backend
potluck split plan  qwen3.8-27b-iq4-xs --context 16384    # auto-picks ready GPUs (or pass --peer)
potluck split start qwen3.8-27b-iq4-xs --context 16384    # starts split (auto-failover on)
potluck split top                                         # live VRAM, RTT, idle-guard, failover
```

(If you commit a `potluck.lock` via `potluck models pin <model>`, `potluck split` automatically enforces that exact SHA-256 pin; without a lockfile, any installed local model is verified on disk and split directly.)

Single-machine use works completely offline once a model is downloaded:

```bash
potluck setup
potluck gateway enable
potluck run "Say hello" --scope local
```

Point any OpenAI or Anthropic client at `http://127.0.0.1:8321/v1` (or launch `potluck launch claude` / `potluck launch codex` / `potluck launch aider` / `potluck launch opencode`):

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

## How it works

### Zero-account LAN pairing and encrypted RPC tunnels

Upstream `llama.cpp` `rpc-server` speaks an unauthenticated TCP protocol (raw network exposure was the root of `CVE-2026-137567`). Potluck always binds `rpc-server` strictly to `127.0.0.1`.

When you run `potluck pair`, the two machines run an RFC 9382 SPAKE2 password-authenticated key exchange (NIST P-256) bound to the 6-digit PIN via HKDF-SHA256 and mutual HMAC-SHA256 proofs (no plaintext secret or PIN crosses the wire, active LAN MITMs cannot offline brute-force the PIN, 5 wrong guesses burn the session, single-use, and public internet IPs are rejected). After pairing, every `/peer/*` HTTP call is signed with per-request HMAC-SHA256 plus a replay cache, binary RPC WebSocket frames are encrypted with AES-256-GCM using per-connection HKDF-salted keys and direction-separated monotonic nonces, and direct LAN whole-model inference (`/peer/chat/completions` prompts and streamed token replies) is encrypted end-to-end with per-request AES-256-GCM.

If you want cross-network access across different locations, Potluck also includes an optional WireGuard mesh with encrypted DERP relay (`potluck login` + `potluck connect`).

### Idle-only GPU yielding and auto-failover

Running a worker with `--idle-only` watches OS input idle time (`IOHIDSystem` on macOS, `GetLastInputInfo` on Windows, `xprintidle`/`loginctl` on Linux), external GPU apps (ignoring Potluck's own `rpc-server` PID), host CPU load, and free RAM.

The moment you touch the keyboard or mouse, or start heavy local GPU work, Potluck kills `rpc-server` and returns VRAM immediately (measured at 8.9 ms on Apple M2 Pro Metal). The head catches `409 split_worker_yielded`, rebalances onto any remaining idle paired GPUs or falls back to local execution, and keeps `localhost:8321/v1` alive. Pass `--no-auto-failover` if you prefer the split to stop instead.

### Whole-model routing and weight pinning

If a model fits on one paired GPU, Potluck can route the whole request to that machine (`--scope mine`) instead of paying split hop latency. `potluck models pin` writes a `potluck.lock` file with the GGUF's SHA-256 so local and remote requests verify exact weights with no silent substitution.

## Measured numbers

All numbers below were measured on consumer hardware running pinned `llama.cpp` `b12830` with Potluck's `--ctx-checkpoints-device` patch and `rpc-server -c` local SSD caching:

| Measurement | Hardware & link | Result |
| --- | --- | --- |
| Warm reload (`rpc-server -c`) | `Qwen3.8-27B IQ4_XS` (15.32 GiB, 8192 ctx) on Linux RTX 2080 Ti (11 GiB) + Mac M2 Pro Metal over 7.5 ms / 1.36 MB/s WireGuard (2026-11-28) | `429.3 s` cold -> `12.1 s` warm (`35.5x` faster); `512 MiB` hybrid DeltaNet KV; `4.4-5.0 tok/s` with partial CPU spill |
| Multi-turn coding loop (`--ctx-checkpoints-device`) | `Qwen3.8-27B IQ4_XS` on Linux RTX 2080 Ti CUDA + Windows RX 6600 XT Vulkan over LAN (2026-10-22) | 8 turns dropped from `110.0 s` -> `42.3 s` (`2.6x` faster) |
| Idle auto-yield VRAM release | Live `b12830` `rpc-server` on Apple M2 Pro Metal (2026-11-28) | `8.9 ms` from HID input return to VRAM release |

Full methodology and raw logs are in [docs/inference-benchmarks.md](docs/inference-benchmarks.md) and [docs/managed-split-models.md](docs/managed-split-models.md).

## Current limitations

- Splitting is for VRAM capacity (fitting a 27B-70B model that will not fit on one GPU), not speeding up small models. If an 8B model fits on one GPU, `potluck split plan` will tell you to run it whole instead.
- Over Wi-Fi or slow WAN links, token throughput is still bounded by network latency and bandwidth. Wired LAN or Thunderbolt bridge gives much better results.
- Prebuilt CLI installers currently ship for Apple Silicon macOS (`arm64`) and Linux (`x86_64`). Windows GPUs work as Vulkan split workers via `potluck split install-engine --backend vulkan`, while a signed native Windows CLI installer is still pending.

## Comparison

| Feature | Potluck | Raw `llama-server --rpc` | `exo` | `LM Link` | `GPUStack` |
| --- | --- | --- | --- | --- | --- |
| Mixed Mac Metal + Linux CUDA + Windows Vulkan | Yes | Manual builds | Apple MLX focus | No cross-GPU split | Linux datacenter focus |
| Encrypted, authenticated RPC transport | SPAKE2 LAN (AES-GCM) or WireGuard | Plaintext TCP | LAN unencrypted | Tailscale tunnel | Cluster LAN |
| Worker disk cache (`-c`) | On by default | Manual flag | Full download | N/A | Full download |
| Idle-only GPU auto-yielding | Built in (`--idle-only`, 8.9 ms) | None | None | None | Manual drain |
| Device context checkpoints (Qwen3.5/3.8) | Built-in `b12830` patch | Host RAM transfer | N/A | N/A | Stock upstream |
| Local vs. split fit check | Live RTT + hybrid KV planner | None | Auto-splits | Routing only | Manual |

## Using with Claude Code and Codex CLI

Launch either agent directly through a temporary, weight-locked loopback proxy (hides your master gateway key, pins `potluck.lock` SHA-256, and leaves existing `~/.claude` / `~/.codex` configs untouched):

```bash
potluck launch claude --scope local               # Claude Code over Anthropic /v1/messages
potluck launch codex  --scope local               # Codex CLI over OpenAI /v1/responses (auto-generates catalog)
```

For manual Codex CLI configuration without `potluck launch codex` (tested with `qwen3-8b-q4` at `16384` context), set `runtime.context_size` to at least `16384` in `~/.potluck/config.json`, create a model catalog entry with `apply_patch_tool_type = "freeform"` and `prefer_websockets = false`, and point `~/.codex/config.toml` at `http://127.0.0.1:8321/v1`:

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

## Repo layout

| Path | What it is |
| --- | --- |
| `apps/cli` | `potluck` CLI: `pair`, `split`, model pinning, gateway controls, diagnostics, and terminal coding agent |
| `apps/desktop/python` | Local FastAPI runtime (`potluck-local`): `llama.cpp` local/split supervisor, SPAKE2/AES-GCM LAN pairing, OpenAI/Anthropic/Responses gateway, topology planner |
| `apps/desktop/go/potluck-mesh` | Optional WireGuard mesh sidecar with direct LAN peering and encrypted DERP relay fallback |
| `scripts/build-split-engine.py` | Reproducible pinned `llama.cpp` builder (Metal / CUDA / Vulkan / CPU) with SHA-256-verified patches |
| `apps/desktop/electron`, `apps/desktop/frontend` | Optional desktop UI shell |
| `services/coordinator`, `services/api`, `services/derp` | Optional remote WireGuard mesh control plane, auth (never handles prompts), and DERP relay |
| `docs` | Architecture notes, security threat model, split guide, and inference benchmarks |

## Build from source

Requires Python 3.11+, Node 20+, `pnpm`, Go, and CMake (if compiling the split engine locally).

```bash
# Build the patched b12830 split engine for this machine (metal / cuda / vulkan / cpu)
python3 scripts/build-split-engine.py --source /path/to/llama.cpp --backend metal

# Run Python and CLI test suites
cd apps/desktop/python && .venv/bin/python -m pytest -q tests/test_lan_pair.py tests/test_split*.py tests/test_managed_split.py tests/test_gateway*.py
cd apps/cli && pnpm install && pnpm test
```

## Security and license

- Prompts and model weights stay strictly on your own machines (`local` and `mine` scopes).
- Native `rpc-server` binds strictly to `127.0.0.1`. Official prebuilt binaries downloaded by `potluck split install-engine` are restricted to `github.com/ggml-org/llama.cpp` releases and checked against pinned SHA-256 digests before extraction.
- See [docs/security/threat-model.md](docs/security/threat-model.md) and [SECURITY.md](SECURITY.md).
- MIT licensed. See [LICENSE](LICENSE). Built on [llama.cpp](https://github.com/ggml-org/llama.cpp) and [WireGuard](https://www.wireguard.com/) / [wireguard-go](https://git.zx2c4.com/wireguard-go/).

## Founding Pilots for studios and engineering teams

Deploying Potluck across a multi-workstation studio or engineering team? See Founding Pilots at [trypotluck.ai/pricing](https://trypotluck.ai/pricing).
