# Run one model across your own machines

This workflow runs across **macOS (Metal)**, **Linux (CUDA / Vulkan / CPU)**, and **Windows (Vulkan / CUDA / CPU)** workers. All participating computers need the same pinned native `llama.cpp` split engine (`b12830`, RPC `10.0.2`). For the design and security model, see [managed split models](architecture/managed-split-models.md).

A **head** keeps the complete GGUF file and serves requests. One to three **workers** hold assigned model weights in memory (cached locally on disk via `rpc-server -c` in `~/.potluck/split-cache` so subsequent reloads skip re-transferring weights) and execute part of the same inference. Workers do not need to download a separate GGUF file. Computers can pair directly on your LAN or private VPN with zero account (`potluck pair`, AES-256-GCM encrypted RPC tunnels) or connect across networks via the optional WireGuard mesh. Splitting increases available capacity; it does not guarantee faster responses.

## Install the pinned split engine (when not bundled)

Packaged Potluck releases bundle the split engine for macOS/Linux. On Windows workers, or in a source/lightweight install, download the hash-verified official `b12830` release binaries with one command:

```sh
potluck split install-engine                  # auto-detects metal / vulkan / cuda
potluck split install-engine --backend vulkan # explicit Vulkan (AMD/NVIDIA/Intel on Windows/Linux)
potluck split install-engine --backend cuda   # explicit CUDA (NVIDIA on Windows/Linux)
```

`install-engine` verifies exact pinned SHA-256 digests before extracting into `~/.potluck/split-engine` and refuses to overwrite a locally built patched bundle unless `--force` is passed.

## Enable each worker

Start its runtime and verify its household connection:

```sh
potluck up
potluck household list
potluck split status
```

Unload any local model with `potluck models unload <model-id>`, then opt in:

```sh
potluck split worker on
# Or share only while idle — yields GPU VRAM back in milliseconds when you return:
potluck split worker on --idle-only
potluck split worker on --idle-only --idle-after 120 --max-cpu 65
```

With `--idle-only`, Potluck monitors OS input idle time (`IOHIDSystem` on macOS, `GetLastInputInfo` on Windows, `xprintidle`/`loginctl` on Linux desktop), external GPU processes (`nvidia-smi` ignoring Potluck's own `rpc-server` PID), external host CPU pressure (2-tick hysteresis), and free system memory. The instant the owner returns or launches a heavy local app, the worker stops `rpc-server` immediately (`8.9 ms` measured on M2 Pro Metal), notifies the head (`409 split_worker_yielded`), and automatically rejoins the pool once idle again. Pass `--always` (`potluck split worker on --always`) to switch back to always-on sharing.

By default, `potluck split start` enables **self-healing auto-failover**: if an idle-only worker yields mid-session, the head catches `split_worker_yielded`, releases leases, discovers any remaining idle compatible WireGuard peers to rebalance onto (`peer_rebalance`), or falls back smoothly to local `b12830` execution (`local_fallback`) without dropping your `localhost:8321/v1` API. Pass `--no-auto-failover` to stop instead of rebalancing. Monitor your entire WireGuard GPU pool, live memory bars, idle countdowns, and failover history in real time with `potluck split top`.

The opt-in is saved on that computer. While reserved, the worker cannot load
an ordinary local model or join another split. To stop sharing:

```sh
potluck split worker off
```

This interrupts any split currently using that worker.

## Start from the head

Install the intended model on the head (`potluck models install <model-id>`, or `potluck models sync` if your repo has a `potluck.lock`). Unload the head's current model before starting a split.

```sh
potluck up
potluck pair <6-digit-pin>                     # pair on LAN (no account), or use WireGuard
potluck gateway enable
potluck split workers
potluck split plan <installed-model-id> --context 16384
potluck split start <installed-model-id> --context 16384
potluck split top
```

`potluck split workers` probes paired LAN and WireGuard peers for readiness, backend, link, response latency, memory capacity, and engine compatibility. Omit `--peer` for automatic model-aware placement. The installed GGUF is hashed; a `potluck.lock`, when present, is still enforced. `--context` accepts **512 to 32768 tokens**, defaulting to 2048.

Automatic placement considers these outcomes in order:

1. Reuse the exact local artifact if already loaded with enough context, or run locally if measured capacity is sufficient.
2. Reuse an opted-in paired machine already serving the same SHA-256 and at least the requested context. Use `--scope mine` for inference through this placement. Explicit `local` requests retain their local-only semantics.
3. Choose the smallest sufficient group of one to three available, compatible workers. Within that size, prefer GPU backends, wired links, and lower measured response latency. Duplicate machine names are counted once to avoid counting LAN and mesh routes twice.

Admission estimates GGUF weights, f16 KV cache (including hybrid `full_attention_interval`), and 512 MiB working memory, then adds 10% margin. Each extra worker adds another 512 MiB plus one average layer for layout/rounding. These are estimates, not a throughput prediction or memory reservation. Metal, CPU and unified Vulkan share one system-memory budget with 2 GiB headroom. Dedicated CUDA/Vulkan devices use native free VRAM with 768 MiB headroom per device, never host RAM. Metal is additionally bounded by its native free working set. GPU inventory failure or incomplete model metadata cannot silently become a claimed fit.

`plan` explains the mode, reason, estimated requirement and measured budget without loading weights. `start` replans, checks fresh lease capacity, and uses native fitting. Status reports native model-buffer allocations and verifies nonzero allocation and transport on every selected split worker. CPU buffers are reported honestly; buffer counters alone do not prove full GPU residency. If memory changes or native placement fails, startup fails and releases its leases.

Explicit `--peer <name>` selections remain available for deliberate native fitting, including models whose metadata cannot support automatic admission. Existing lock enforcement, encrypted transport, worker opt-in, idle yielding, and bounded failover remain in force. Automatic split failover uses capacity admission again; a local fallback refuses an unknown or insufficient fit. Reused whole-peer sessions recheck current membership, opt-in, hash and context on each request and do not silently retry a different machine. Stopping a reused session leaves that machine's existing model loaded. A failed whole-peer session requires another `split start`.


`start` loads in the background. Wait for `ready`; `loading` is not a successful
inference. `potluck split status` shows model weights allocated to the head's
GPU, its CPU, and the selected workers. **Workers** is an aggregate that may
include CPU or GPU backends; it does not mean all those weights are on a GPU.
Only a ready split labels the placement verified. `--json` includes the raw
allocation and transport counts for each worker. A worker that receives no
model weights causes loading to fail rather than being silently ignored.

If the ready split still has CPU weights, free memory on GPU workers or select
additional compatible GPU workers, then restart and check placement again.
A larger memory budget may move more layers to GPUs, but the amount depends on
layer sizes and runtime buffers; measure response speed separately.

Loading budgets Metal and CPU workers against available system RAM reported
when their lease is acquired, targeting 2 GiB of headroom. Dedicated GPUs (CUDA,
and Vulkan cards with their own memory) target at least 768 MiB of free VRAM.
The native engine can keep overflow layers on the head's CPU; the selected
context and exact model bytes stay unchanged. A layer on the CPU also turns off
the engine's pipeline parallelism, which lets the split's GPUs work on
consecutive prompt batches at the same time. With Qwen3.8-27B on a 2080 Ti head
and a 6600 XT worker, a 1 GiB target left one layer on the CPU and eight agent
turns took 67.8 s; at 768 MiB every layer stayed on the GPUs and they took 50.9 s.
These are startup estimates, not a reservation against memory used by other apps.
Check the reported placement before drawing conclusions about GPU fit or speed.

Once ready, use the gateway, coding agent, or plain inference from the head:

```sh
potluck run "Explain this function" --scope local
potluck --scope local
```

Here `local` selects the head's loaded model, which you explicitly configured
to use the selected workers. Requests retain the project's exact model hash.
The split adapter does not route through a cloud model, a trusted circle or the
open pool. Existing household gateway routing can also reach this loaded head.

The coding agent waits for the response's completion marker before executing a
tool. It suppresses output after the first action while allowing inference to
finish normally, so an ordinary tool turn does not cancel the split. If the
stream drops, the pending action is not executed. For coding tasks, provision
enough context for the system prompt, file contents, and tool history; the
repository-edit evaluation suite uses `--context 8192`.

```sh
potluck split stop
```

Cancelling a request interrupts that request and discards its remaining output.
The split stays loaded for the next request when the engine confirms it is idle;
the selected model and workers remain unchanged. Cancellation waits up to three
seconds for that confirmation before forcing the engine to stop. A very early
cancellation may also stop the split if the engine has not yet confirmed that it
accepted the request. In either case, explicitly start the split again. Partial
output is never resumed or replayed.

`stop` releases all workers. It leaves their saved opt-in unchanged. Restarting
the runtime does not automatically recreate a split. Worker loss fails the
current request and ends the split. Restore the worker and explicitly start again.

## Build and validate

The versioned CLI repository-edit suite and its sandboxed runner are documented
in [the evaluation README](../apps/cli/eval/repo-edit-v1/README.md). Run it against
the pinned baseline and split model to check actual edits and test feedback,
in addition to plain-inference smoke tests.

The exact engine commit and protocol are in
`apps/desktop/python/potluck_local/data/split-engine.json`. With a local llama.cpp
Git checkout containing that commit, build on the target machine:

```sh
python3 scripts/build-split-engine.py --source /path/to/llama.cpp --backend metal
# Linux: use --backend cpu, or --backend cuda with the installed CUDA toolchain.
# Windows or Linux with an AMD or Intel GPU: --backend vulkan with the Vulkan SDK.
cd apps/desktop/python
.venv/bin/python build.py
```

The engine builder reads the pinned commit using `git archive`; it does not
change the source checkout. It stages both executables, their license and a
manifest under `native/split`. Use `--output` for a separate build directory;
the builder refuses to overwrite an existing bundle. For CUDA, select the
target architectures with `--cuda-architectures` and a compatible host compiler
with `--cuda-host-compiler` when required by that toolkit.

The builder applies the patches listed in `scripts/split-engine-patches/patches.json`
to its extracted copy, after checking each file's SHA-256, and names their
features in the manifest. The one patch so far adds `--ctx-checkpoints-device` to
llama-server. Hybrid models such as Qwen3.5 and Qwen3.8 save their recurrent
state while reading every prompt, and without it the share held by each worker
crosses the network every turn. The head passes the flag only when its manifest
lists the feature, because a release engine without the patch would refuse the
flag and fail to start. Workers need no patch. In one measured session (Qwen3.5-4B,
Mac head, Windows worker, both on Wi-Fi), eight agent turns took 78.4 s with host
checkpoints and 32.5 s with device checkpoints. With Qwen3.8-27B IQ4_XS (Linux
2080 Ti head, Windows 6600 XT worker over Wi-Fi) they took 108.2 and 111.8 s with
host checkpoints and 42.2 and 42.5 s with device checkpoints, in two runs each.

A Vulkan engine budgets each GPU by its memory type. A dedicated card is
budgeted like CUDA, from its free VRAM. An integrated GPU (Intel Arc or Iris,
AMD APU) shares system memory and is budgeted like Metal. The engine reads
which kind it has from ggml-vulkan's device line (`uma: 1` for an integrated
GPU) and refuses to plan a split if it cannot tell.

The CLI release packager requires that engine inside the frozen runtime and
records its identity. macOS release signing must cover both nested executables;
the `sign-sidecars.sh` script in `apps/desktop/electron/scripts` finds and signs
all Mach-O files. A passing source test does not replace testing the packaged
build on real hardware.

For isolated development on a different port, configure both
`POTLUCK_SIDECAR_URL` and `POTLUCK_GATEWAY_URL`. An isolated worker port also
requires `POTLUCK_SPLIT_PEER_PORT` on the head. These overrides are not required
for normal installed use.

## Troubleshooting

- Missing engine: install the same split-capable runtime on every computer.
- Missing worker: check the live mesh, household membership and its opt-in.
- Busy computer: unload its ordinary model or stop its existing split.
- Pin mismatch: run `potluck models lock` to see the pin and `potluck models sync` on the head to install matching bytes.
- Load failure: check available GPU/system memory, reduce context, and check
  `potluck split status` on each computer. The first load transfers weights over
  your network and can take several minutes.
- Head GPU memory exhausted: another runtime or application may still own VRAM
  even when this Potluck runtime has no model loaded. Unload it or free memory
  before retrying. Potluck does not stop other applications automatically.
- Linux roster unavailable: run `potluck doctor`. Legacy service-account mesh
  installs may need a narrow Unix-socket ACL for the signed-in local user; do
  not make the socket world-readable/writable or bypass membership checks.

Native RPC stays on loopback. Potluck carries it over authenticated, leased
connections on the household mesh. This feature does not require opening a raw
RPC port on your LAN or router. Scoring verification for open-pool contributions
is not supported by the split adapter.
