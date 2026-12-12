# Model-aware placement validation

Validated December 11, 2026, from base `486f386` on `codex/model-aware-placement`.

Automatic `split plan/start` now selects local execution, an opted-in peer serving the exact artifact and sufficient context, or the smallest sufficient group of up to three workers. Explicit peer selection remains supported. Plans explain memory admission; status reports actual native buffers. Model pins and request scope remain enforced.

## Automated checks

- Python sidecar: **3,762 passed, 5 skipped**.
- CLI: **1,174 passed**, TypeScript check passed.
- Frontend: **366 passed**, typechecks passed.
- `make test-fast`, privacy lint, and `git diff --check` passed.

The Python suite emits the existing Starlette/AnyIO deprecation warning. The two-process LAN integration test supplies a measured-capacity fixture alongside its fake native engine.

## Real machines

Used isolated runtimes on ports 18341 and 18342 with the pinned llama.cpp b12830 engine. The model was the existing Qwen2.5 3B Instruct Q4 GGUF, SHA-256 `9c9f56a391a3abbd5b89d0245bf6106081bcc3173119d4229235dd9d23253f94`, context 512.

| Case | Result |
| --- | --- |
| Mac Metal head + Linux CPU worker | Automatic plan selected one worker. Native model buffers reported 1,403.22 MiB RPC, 431.60 MiB Metal, and 243.43 MiB CPU. Exact-model inference returned `READY`. |
| Linux local execution | Automatic plan selected local execution; native CPU buffers totaled 1,834.97 MiB. |
| Mac reuses Linux-loaded model | Automatic plan selected the already loaded exact artifact. Encrypted peer inference returned `READY`. |
| Identity and scope | Wrong hashes returned 409. A local-scope request on the peer-only head returned 503. |
| Ownership and cleanup | Split stop released the worker. Stopping the borrowing session left the Linux model loaded. The owner then stopped it. Both temporary runtimes, pairing keys, caches, and the temporary GGUF copy were removed; both test ports closed. |

These are functional checks, not speed benchmarks. Native model-buffer counters can include mapped/shared buffers and do not prove exclusive GPU residency. The final split repeat used a warm RPC cache. [Sanitized run evidence](../bench/results/2026-12-11-model-aware-placement.json) records the conditions and decisions.

## Outstanding fleet checks

- **Windows Vulkan:** the saved LAN and mesh addresses did not answer SSH. No Windows execution is claimed.
- **Linux CUDA:** the loaded kernel driver (580.178.04) differs from the installed NVML library (580.196). Native CUDA initialization failed and reported no devices. Linux tests therefore used a temporary wrapper forcing CPU execution. The installed driver and app were untouched.

Resume GPU fleet testing after Windows is reachable and the Linux driver mismatch is resolved. The available-machine tests do not establish CUDA/Vulkan placement performance or three-worker execution.
