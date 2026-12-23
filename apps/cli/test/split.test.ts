import { beforeEach, describe, expect, it, vi } from "vitest";
import { parseArgs } from "../src/args.js";
import { manageSplit, runSplit } from "../src/split.js";
import { renderSplitTop, type SplitTopSnapshot } from "../src/split-top.js";
import { runtimeRequest } from "../src/runtime.js";
import { readProjectModelLock } from "../src/model-lock.js";
vi.mock("../src/runtime.js", () => ({ runtimeRequest: vi.fn() }));
vi.mock("../src/model-lock.js", async original => ({ ...await original<typeof import("../src/model-lock.js")>(), readProjectModelLock: vi.fn() }));
const model = { id: "coder", format: "gguf" as const, sha256: "a".repeat(64), sizeBytes: 100 };
beforeEach(() => { vi.resetAllMocks(); vi.mocked(readProjectModelLock).mockResolvedValue({ schemaVersion: 1, path: "/project/potluck.lock", model }); });
describe("managed split", () => {
  it.each([
    ["split", "start"], ["split", "start", "coder", "--peer", "a", "--peer", "a"],
    ["split", "start", "coder", "--peer", "a", "--peer", "b", "--peer", "c", "--peer", "d"],
    ["split", "start", "coder", "--peer", "https://attacker"], ["split", "worker"],
    ["split", "worker", "yes"], ["split", "stop", "coder"], ["split", "status", "--peer", "a"],
    ["split", "plan", "coder", "--peer", "a", "--context", "32769"], ["run", "--peer", "a"],
    ["split", "start", "coder", "--peer", "a", "--scope", "pool"],
    ["split", "install-engine", "extra"], ["split", "install-engine", "--backend", "rocm"],
    ["split", "status", "--backend", "vulkan"], ["status", "--backend", "vulkan"],
  ])("rejects unsupported arguments %j", (...args) => expect(() => parseArgs(args)).toThrow());
  it("accepts up to 32768 split context tokens", () => {
    expect(parseArgs(["split", "plan", "coder", "--peer", "mac", "--context", "32768"]).context).toBe(32768);
  });
  it("parses and runs split install-engine with long default timeout", async () => {
    const parsed = parseArgs(["split", "install-engine", "--backend", "vulkan", "--force"]);
    expect(parsed).toMatchObject({ command: "split", action: "install-engine", backend: "vulkan", force: true, timeout: 180000 });
    vi.mocked(runtimeRequest).mockResolvedValue({
      status: "installed", backend: "vulkan", release: "b12830", rpcProtocol: "10.0.2",
      commit: "f16e79da8921a6ad8e6499a68b27d109c5716a0a", path: "/home/user/.potluck/split-engine",
    });
    let output = "";
    expect(await runSplit(parsed, s => output += s)).toBe(0);
    expect(runtimeRequest).toHaveBeenCalledWith("/split/install-engine", {
      method: "POST", body: { backend: "vulkan", force: true }, timeout: 180000, errorHints: expect.any(Object),
    });
    expect(output).toContain("Installed pinned split engine: vulkan (b12830, RPC 10.0.2)");
  });
  it("lists discovered household split workers with ready-to-copy plan hint", async () => {
    const parsed = parseArgs(["split", "workers"]);
    expect(parsed).toMatchObject({ command: "split", action: "workers" });
    expect(() => parseArgs(["split", "workers", "extra"])).toThrow();
    vi.mocked(runtimeRequest).mockResolvedValue({
      schemaVersion: 1,
      localEngine: { available: true, backend: "metal" },
      readyCount: 1,
      workers: [
        { name: "win-gpu", meshIp: "100.64.0.5", responding: true, available: true, compatible: true, backend: "vulkan", linkType: "wired", rttMs: 1.4 },
        { name: "old-box", meshIp: "100.64.0.6", responding: true, available: false, compatible: false, backend: "cuda", rttMs: 2.1 },
      ],
    });
    let out = "";
    expect(await runSplit(parsed, s => out += s)).toBe(0);
    expect(runtimeRequest).toHaveBeenCalledWith("/split/workers", { timeout: 30000, errorHints: expect.any(Object) });
    expect(out).toContain("Split workers (1 ready of 2 reachable paired peer(s))");
    expect(out).toContain("win-gpu (100.64.0.5): ready · vulkan, wired, 1.4 ms");
    expect(out).toContain("old-box (100.64.0.6): engine version mismatch");
    expect(out).toContain("Next: potluck split plan <model> (chooses placement for the model, or pass --peer win-gpu)");
  });
  it("sends exact pin and explicit owned worker selection", async () => {
    await manageSplit(parseArgs(["split", "start", "coder", "--peer", "mac", "--context", "1024"]));
    expect(runtimeRequest).toHaveBeenCalledWith("/split/start", { method: "POST", timeout: 30000, errorHints: expect.any(Object), body: { model, peers: ["mac"], context: 1024 } });
  });
  it("refuses conflicting project pins before control requests, while allowing ad-hoc split without potluck.lock or --peer", async () => {
    await expect(manageSplit(parseArgs(["split", "plan", "other", "--peer", "mac"]))).rejects.toThrow("match potluck.lock");
    expect(runtimeRequest).not.toHaveBeenCalled();

    vi.mocked(readProjectModelLock).mockResolvedValue(undefined);
    vi.mocked(runtimeRequest).mockResolvedValue({
      context: 8192,
      autoSelectedPeers: true,
      modelSource: "installed",
      note: "Placement verified after loading.",
      workers: [{ node_name: "win-gpu", backend: "vulkan", linkType: "wired", rttMs: 1.2 }],
    });
    let out = "";
    expect(await runSplit(parseArgs(["split", "plan", "coder", "--context", "8192"]), s => out += s)).toBe(0);
    expect(runtimeRequest).toHaveBeenCalledWith("/split/plan", {
      method: "POST",
      timeout: 30000,
      errorHints: expect.any(Object),
      body: { modelId: "coder", peers: [], context: 8192 },
    });
    expect(out).toContain("Workers: win-gpu (vulkan, wired, 1.2 ms) (auto-selected)");
  });
  it("worker opt-out is explicit and independent of the project lock", async () => {
    await manageSplit(parseArgs(["split", "worker", "off"]));
    expect(readProjectModelLock).not.toHaveBeenCalled();
    expect(runtimeRequest).toHaveBeenCalledWith("/split/worker", { method: "POST", timeout: 30000, errorHints: expect.any(Object), body: { enabled: false } });
  });
  it("reports failed sessions as unsuccessful", async () => {
    vi.mocked(runtimeRequest).mockResolvedValue({ state: "failed", engine: { available: true, backend: "cuda" }, workerEnabled: false, error: "Worker lost" });
    let output = "";
    expect(await runSplit(parseArgs(["split", "status"]), s => output += s)).toBe(1);
    expect(output).toContain("Worker lost");
  });
});

describe("split memory visibility", () => {
  function status(state: string, placement?: Array<{ device: string; modelMiB: number }>) {
    return { state, engine: { available: true, backend: "cuda" }, workerEnabled: false,
      session: { model: { id: "coder" }, workers: [{ name: "mac", sentBytes: 1024, receivedBytes: 0 }], placement } };
  }
  it("shows verified CPU overflow and sums repeated backend records", async () => {
    vi.mocked(runtimeRequest).mockResolvedValue(status("ready", [
      { device: "CUDA", modelMiB: 2048 }, { device: "CUDA", modelMiB: 4096 },
      { device: "RPC", modelMiB: 512 }, { device: "CPU", modelMiB: 6800 },
    ]));
    let out = "";
    await runSplit(parseArgs(["split", "status"]), s => out += s);
    expect(out).toContain("Verified model placement: CUDA 6.00 GiB · Workers 512 MiB · CPU 6.64 GiB");
    expect(out).toContain("restart the split");
  });
  it.each(["loading", "failed"])("does not call %s allocations verified", async state => {
    vi.mocked(runtimeRequest).mockResolvedValue(status(state, [{ device: "CUDA", modelMiB: 2048 }]));
    let out = "";
    await runSplit(parseArgs(["split", "status"]), s => out += s);
    expect(out).toContain("Reported model placement:");
    expect(out).not.toContain("Verified model placement:");
  });
  it("does not invent placement for older runtimes or zero-byte fit probes", async () => {
    for (const placement of [undefined, [], [{ device: "CPU", modelMiB: 0 }]]) {
      vi.mocked(runtimeRequest).mockResolvedValue(status("ready", placement));
      let out = "";
      await runSplit(parseArgs(["split", "status"]), s => out += s);
      expect(out).toContain("Model placement: not reported yet.");
      expect(out).not.toContain("restart the split");
    }
  });
  it("shows the worker budget without presenting system RAM as CUDA VRAM", async () => {
    vi.mocked(runtimeRequest).mockResolvedValue({ context: 8192, note: "Placement verified after loading.", workers: [
      { node_name: "mac", backend: "metal", sharedMemory: { availableMiB: 3277, reserveMiB: 2048, budgetMiB: 1229 } },
      { node_name: "gpu", backend: "cuda" },
    ] });
    let out = "";
    await runSplit(parseArgs(["split", "plan", "coder", "--peer", "mac", "--peer", "gpu"]), s => out += s);
    expect(out).toContain("mac: 3.20 GiB available, 1.20 GiB budget (2.00 GiB headroom)");
    expect(out).not.toContain("gpu:");
    expect(out).toContain("checked again at start");
  });
  it("renders topology advisory, worker RTT and honest warnings in split plan", async () => {
    vi.mocked(runtimeRequest).mockResolvedValue({
      context: 16384,
      note: "Placement verified after loading.",
      workers: [{ node_name: "win-pc", backend: "vulkan", linkType: "wifi", rttMs: 22.4 }],
      advisory: {
        recommendation: "use_local",
        estimatedModelMiB: 5120,
        estimatedKvMiB: 1024,
        estimatedTotalMiB: 6656,
        warnings: ["This model already fits on this head computer.", "Worker 'win-pc' is on Wi-Fi."],
      },
    });
    let out = "";
    await runSplit(parseArgs(["split", "plan", "coder", "--peer", "win-pc", "--context", "16384"]), s => out += s);
    expect(out).toContain("win-pc (vulkan, wifi, 22.4 ms)");
    expect(out).toContain("Estimated memory: 6.50 GiB (5.00 GiB weights + 1.00 GiB KV)");
    expect(out).toContain("Recommendation: run locally on this head computer (fits without splitting)");
    expect(out).toContain("Warning: This model already fits on this head computer.");
    expect(out).toContain("Warning: Worker 'win-pc' is on Wi-Fi.");
  });
  it("keeps JSON machine readable and unchanged", async () => {
    const report = status("ready", [{ device: "CPU", modelMiB: 6800 }]);
    vi.mocked(runtimeRequest).mockResolvedValue(report);
    let out = "";
    await runSplit(parseArgs(["split", "status", "--json"]), s => out += s);
    expect(JSON.parse(out)).toEqual(report);
  });
});

describe("idle-only auto-yield split workers", () => {
  it.each([
    ["split", "worker", "off", "--idle-only"],
    ["split", "worker", "on", "--idle-only", "--always"],
    ["split", "worker", "on", "--always", "--idle-after", "60"],
    ["split", "worker", "on", "--idle-only", "--idle-after", "4"],
    ["split", "worker", "on", "--idle-only", "--max-cpu", "99"],
    ["split", "status", "--idle-only"],
    ["status", "--idle-only"],
  ])("rejects invalid idle-guard flags %j", (...args) => expect(() => parseArgs(args)).toThrow());

  it("sends idle-only configuration and renders live paused/ready status", async () => {
    const parsed = parseArgs(["split", "worker", "on", "--idle-only", "--idle-after", "45", "--max-cpu", "70"]);
    expect(parsed).toMatchObject({ command: "split", action: "worker", target: "on", idleOnly: true, idleAfter: 45, maxCpu: 70 });
    vi.mocked(runtimeRequest).mockResolvedValue({
      state: "idle",
      engine: { available: true, backend: "metal" },
      workerEnabled: true,
      workerBusy: false,
      idleGuard: {
        enabled: true,
        state: "paused",
        reason: "user_active",
        idleAfterSeconds: 45,
        inputIdleSeconds: 2.1,
        yieldCount: 2,
        lastYieldMs: 38.4,
      },
    });
    let out = "";
    expect(await runSplit(parsed, s => out += s)).toBe(0);
    expect(runtimeRequest).toHaveBeenCalledWith("/split/worker", {
      method: "POST",
      timeout: 30000,
      errorHints: expect.any(Object),
      body: { enabled: true, idleOnly: true, idleAfterSeconds: 45, cpuThresholdPercent: 70 },
    });
    expect(out).toContain("Worker sharing: on (idle-only · paused: owner active, resumes after 45s idle · 2 yields, last 38ms)");
  });

  it("shows paused idle-only peers clearly in split workers output", async () => {
    vi.mocked(runtimeRequest).mockResolvedValue({
      schemaVersion: 1,
      localEngine: { available: true, backend: "cuda" },
      readyCount: 1,
      workers: [
        {
          name: "macbook-pro",
          meshIp: "100.64.0.10",
          responding: true,
          available: false,
          compatible: true,
          backend: "metal",
          linkType: "wifi",
          rttMs: 4.2,
          idleGuard: { enabled: true, state: "paused", reason: "user_active", idleAfterSeconds: 120 },
        },
        {
          name: "linux-box",
          meshIp: "100.64.0.11",
          responding: true,
          available: true,
          compatible: true,
          backend: "cuda",
          linkType: "wired",
          rttMs: 1.1,
          idleGuard: { enabled: true, state: "ready", idleAfterSeconds: 120 },
        },
      ],
    });
    let out = "";
    await runSplit(parseArgs(["split", "workers"]), s => out += s);
    expect(out).toContain("macbook-pro (100.64.0.10): paused (owner active · resumes after 120s idle) · metal, wifi, 4.2 ms");
    expect(out).toContain("linux-box (100.64.0.11): ready (idle-only) · cuda, wired, 1.1 ms");
  });

  it("supports --always to disable idle-only mode explicitly", async () => {
    vi.mocked(runtimeRequest).mockResolvedValue({
      state: "idle",
      engine: { available: true, backend: "metal" },
      workerEnabled: true,
      workerBusy: false,
      idleGuard: { enabled: false, state: "off" },
    });
    await manageSplit(parseArgs(["split", "worker", "on", "--always"]));
    expect(runtimeRequest).toHaveBeenCalledWith("/split/worker", {
      method: "POST",
      timeout: 30000,
      errorHints: expect.any(Object),
      body: { enabled: true, idleOnly: false },
    });
  });
});

describe("auto-failover and split top dashboard", () => {
  it.each([
    ["split", "start", "coder", "--peer", "mac", "--auto-failover", "--no-auto-failover"],
    ["split", "plan", "coder", "--peer", "mac", "--auto-failover"],
    ["split", "status", "--no-auto-failover"],
    ["status", "--auto-failover"],
    ["split", "top", "extra"],
    ["split", "top", "--watch"],
    ["split", "top", "--once", "--interval", "2000"],
    ["split", "status", "--once"],
  ])("rejects invalid failover or split top arguments %j", (...args) => expect(() => parseArgs(args)).toThrow());

  it("passes explicit --no-auto-failover and renders failover status", async () => {
    const parsed = parseArgs(["split", "start", "coder", "--peer", "mac", "--no-auto-failover"]);
    expect(parsed.autoFailover).toBe(false);
    await manageSplit(parsed);
    expect(runtimeRequest).toHaveBeenCalledWith("/split/start", {
      method: "POST",
      timeout: 30000,
      errorHints: expect.any(Object),
      body: { model, peers: ["mac"], context: 2048, autoFailover: false },
    });

    vi.mocked(runtimeRequest).mockResolvedValue({
      state: "ready",
      engine: { available: true, backend: "cuda" },
      workerEnabled: false,
      session: {
        model: { id: "coder" },
        mode: "local_fallback",
        autoFailover: true,
        phase: "ready",
        elapsedSeconds: 42,
        loadSeconds: 6.2,
        failover: {
          status: "recovered",
          strategy: "local_fallback",
          yieldedWorkers: ["macbook-pro"],
          targetWorkers: [],
          recoverySeconds: 6.2,
        },
        workers: [],
        placement: [{ device: "CUDA", modelMiB: 8192 }],
      },
    });
    let out = "";
    expect(await runSplit(parseArgs(["split", "status"]), s => out += s)).toBe(0);
    expect(out).toContain("Auto-failover: recovered (macbook-pro yielded → local fallback in 6.2s)");
    expect(out).toContain("Workers: none (local fallback)");
  });

  it("renders split top --once and --json with mixed GPUs, idle-guard and failover history", async () => {
    const parsed = parseArgs(["split", "top", "--once"]);
    expect(parsed).toMatchObject({ command: "split", action: "top", once: true });

    vi.mocked(runtimeRequest)
      .mockResolvedValueOnce({
        hostName: "macbook-pro",
        state: "ready",
        engine: { available: true, backend: "metal" },
        workerEnabled: true,
        workerBusy: false,
        available: false,
        freeMemoryBytes: 6 * 1024 ** 3,
        totalMemoryBytes: 16 * 1024 ** 3,
        linkType: "wifi",
        idleGuard: {
          enabled: true,
          state: "paused",
          reason: "user_active",
          idleAfterSeconds: 120,
          yieldCount: 1,
          lastYieldMs: 8.9,
          lastYieldReason: "user_active",
        },
        failoverHistory: [
          {
            attempt: 1,
            yieldedWorkers: ["macbook-pro"],
            strategy: "peer_rebalance",
            targetWorkers: ["win-gpu"],
            recoverySeconds: 11.4,
            status: "recovered",
            at: 1795830000,
          },
        ],
        session: {
          model: { id: "qwen3.8-27b-iq4-xs" },
          context: 8192,
          mode: "split",
          autoFailover: true,
          phase: "ready",
          loadSeconds: 12.1,
          workers: [{ name: "newtorob", sentBytes: 1024, receivedBytes: 1024, modelMiB: 8550 }],
          placement: [{ device: "Metal", modelMiB: 6400 }, { device: "RPC", modelMiB: 8550 }],
        },
      })
      .mockResolvedValueOnce({
        readyCount: 1,
        workers: [
          {
            name: "newtorob",
            meshIp: "100.64.0.9",
            responding: true,
            available: true,
            compatible: true,
            backend: "cuda",
            linkType: "wired",
            rttMs: 7.5,
            freeMemoryBytes: 8 * 1024 ** 3,
            totalMemoryBytes: 16 * 1024 ** 3,
            idleGuard: { enabled: true, state: "ready", idleAfterSeconds: 120 },
          },
        ],
      });

    let out = "";
    expect(await runSplit(parsed, s => out += s)).toBe(0);
    expect(out).toContain("POTLUCK SPLIT TOP");
    expect(out).toContain("POTLUCK GPU POOL");
    expect(out).not.toContain("WIREGUARD GPU POOL");
    expect(out).toContain("macbook-pro");
    expect(out).toContain("newtorob");
    expect(out).toContain("qwen3.8-27b-iq4-xs");
    expect(out).toContain("Local GPU yielded in 8.9 ms");
    expect(out).toContain("rebalanced → win-gpu in 11.4s");

    const sample: SplitTopSnapshot = {
      timestamp: "2026-11-28T22:55:00.000Z",
      local: { hostName: "m2-pro", state: "idle", engine: { available: true, backend: "metal" }, workerEnabled: false },
      workers: { readyCount: 0, workers: [] },
    };
    const rendered = renderSplitTop(sample, { color: false, interactive: true });
    expect(rendered).toContain("[q] quit   [r] refresh   [i] toggle local --idle-only worker");
  });
});


describe("model-aware placement", () => {
  it.each(["local", "peer"])("explains %s without inventing worker allocations", async mode => {
    vi.mocked(runtimeRequest).mockResolvedValue({context: 8192, workers: [],
      decision: {mode, reason: "Fits with measured headroom", peerName: mode === "peer" ? "owned-linux" : undefined,
        requiredMiB: 4096, budgetMiB: 8192}, note: "Verified after loading"});
    let out = "";
    await runSplit(parseArgs(["split", "plan", "coder"]), s => out += s);
    expect(out).toContain(`Placement: ${mode}`);
    expect(out).toContain("Admission: 4.00 GiB required including margin / 8.00 GiB measured budget");
    expect(out).toContain("Workers: none");
    if (mode === "peer") expect(out).toContain("owned-linux (use mine scope)");
  });
});
