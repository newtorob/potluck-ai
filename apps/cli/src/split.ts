import type { CliArgs } from "./args.js";
import { plainText } from "./logs.js";
import { readProjectModelLock, ModelLockError } from "./model-lock.js";
import { runtimeRequest } from "./runtime.js";
import { runSplitTop } from "./split-top.js";

const errorHints = {
  split_capacity_unknown: "Placement cannot measure enough capacity. Check native engines and GPU drivers, or use explicit --peer selections for native fitting.",
  split_capacity_insufficient: "Free device memory, lower --context, or install a smaller model; no sufficient group of up to three ready workers was found.",
  split_engine_missing: "Run potluck split install-engine (or install a split-capable Potluck build) on this computer.",
  split_engine_mismatch: "Run potluck split install-engine (or update Potluck) so both computers use the same split engine.",
  split_engine_install_unsupported: "No prebuilt split engine is pinned for this platform/backend. Build locally with scripts/build-split-engine.py.",
  split_engine_download_failed: "Could not download the pinned split engine release from GitHub. Check network connectivity and retry.",
  split_engine_hash_mismatch: "Downloaded split engine failed SHA-256 verification and was discarded. Retry or verify your connection.",
  split_engine_incomplete: "Downloaded split engine archive was missing required binaries.",
  split_model_loaded: "Unload the local model with potluck models unload <model-id> before enabling a worker.",
  split_model_missing: "Install the model on this computer with potluck models install <model-id> (or potluck models sync if using potluck.lock).",
  split_pin_mismatch: "Installed model does not match potluck.lock. Run potluck models lock to see the pin, then potluck models sync.",
  split_peer_missing: "Worker is absent or ambiguous in the live roster. Run potluck pair (no account needed) or potluck split workers.",
  split_peer_unavailable: "On each selected worker, unload any model and run potluck split worker on. Check potluck split status on both computers.",
  split_worker_paused: "That worker is in idle-only mode and currently paused while its owner is active. Retry once the machine is idle, or disable idle-only on the worker with potluck split worker on --always.",
  split_worker_yielded: "The split worker yielded back to its owner. Run potluck split start again when idle — warm SSD weight caching makes reload fast.",
  split_busy: "Stop the current split with potluck split stop before starting another.",
  split_unavailable: "Split is unavailable. Run potluck split status on the head and selected workers for details.",
};

export async function manageSplit(args: CliArgs): Promise<Record<string, unknown>> {
  const action = args.action || "status";
  if (action === "status") return runtimeRequest("/split/status", { timeout: args.timeout, errorHints });
  if (action === "workers") return runtimeRequest("/split/workers", { timeout: args.timeout, errorHints });
  if (action === "install-engine") return runtimeRequest("/split/install-engine", {
    method: "POST", body: { backend: args.backend ?? "auto", force: Boolean(args.force) },
    timeout: args.timeout, errorHints,
  });
  if (action === "worker") {
    const body: Record<string, unknown> = { enabled: args.target === "on" };
    if (args.idleOnly !== undefined) body.idleOnly = args.idleOnly;
    if (args.idleAfter !== undefined) body.idleAfterSeconds = args.idleAfter;
    if (args.maxCpu !== undefined) body.cpuThresholdPercent = args.maxCpu;
    return runtimeRequest("/split/worker", {
      method: "POST", body, timeout: args.timeout, errorHints,
    });
  }
  if (action === "stop") return runtimeRequest("/split/stop", { method: "POST", timeout: args.timeout, errorHints });
  const lock = await readProjectModelLock(process.cwd());
  if (lock && args.target !== lock.model.id) throw new ModelLockError("Split model must match potluck.lock. Deliberately pin the intended model first.");
  return runtimeRequest(`/split/${action}`, { method: "POST", timeout: args.timeout, errorHints,
    body: {
      ...(lock ? { model: lock.model } : { modelId: args.target }),
      peers: args.peers ?? [],
      context: args.context ?? 2048,
      ...(action === "start" && args.autoFailover !== undefined ? { autoFailover: args.autoFailover } : {}),
    } });
}

type SharedMemory = { availableMiB: number; reserveMiB: number; budgetMiB: number };
type Placement = { device: string; modelMiB: number };
type PlanWorker = {
  node_name: string;
  backend: string;
  sharedMemory?: SharedMemory | null;
  capacity?: SharedMemory | null;
  rttMs?: number;
  linkType?: string;
};
type PlanAdvisory = {
  recommendation?: string;
  estimatedModelMiB?: number;
  estimatedKvMiB?: number;
  estimatedTotalMiB?: number;
  headBackend?: string;
  headBudgetMiB?: number | null;
  warnings?: string[];
};

function memorySize(mib: number): string {
  return mib < 1024 ? `${mib.toFixed(0)} MiB` : `${(mib / 1024).toFixed(2)} GiB`;
}

function workerMemory(workers: Array<{ node_name: string; sharedMemory?: SharedMemory | null; capacity?: SharedMemory | null }>): string {
  const lines = workers.flatMap(w => {
    const m = w.capacity ?? w.sharedMemory;
    if (!m || ![m.availableMiB, m.reserveMiB, m.budgetMiB].every(v => Number.isFinite(v) && v >= 0)) return [];
    return [`  ${w.node_name}: ${memorySize(m.availableMiB)} available, ${memorySize(m.budgetMiB)} budget (${memorySize(m.reserveMiB)} headroom)`];
  });
  return lines.length ? `Worker memory:\n${lines.join("\n")}\nBudget includes model weights, context and working memory; it is checked again at start.\n` : "";
}

function formatPlanWorker(w: PlanWorker): string {
  const details = [w.backend];
  if (typeof w.linkType === "string" && w.linkType !== "unknown") details.push(w.linkType);
  if (typeof w.rttMs === "number" && Number.isFinite(w.rttMs)) details.push(`${w.rttMs.toFixed(1)} ms`);
  return `${w.node_name} (${details.join(", ")})`;
}

function formatAdvisory(advisory: PlanAdvisory | undefined): string {
  if (!advisory || typeof advisory !== "object") return "";
  const lines: string[] = [];
  if (typeof advisory.estimatedTotalMiB === "number" && Number.isFinite(advisory.estimatedTotalMiB)) {
    const parts = [`Estimated memory: ${memorySize(advisory.estimatedTotalMiB)}`];
    if (typeof advisory.estimatedModelMiB === "number" && typeof advisory.estimatedKvMiB === "number") {
      parts.push(`(${memorySize(advisory.estimatedModelMiB)} weights + ${memorySize(advisory.estimatedKvMiB)} KV)`);
    }
    lines.push(parts.join(" "));
  }
  const labels: Record<string, string> = {
    use_local: "run locally on this head computer (fits without splitting)",
    use_peer: "reuse an opted-in peer serving the exact artifact and context",
    split_gpu: "split across GPUs",
    split_mixed: "split across selected machines, including CPU compute",
    split_partial_cpu: "split with partial CPU spill (reduced speed)",
    insufficient_memory: "insufficient known memory for this model and context",
  };
  if (advisory.recommendation && labels[advisory.recommendation]) {
    lines.push(`Recommendation: ${labels[advisory.recommendation]}`);
  }
  if (Array.isArray(advisory.warnings)) {
    for (const warning of advisory.warnings) {
      if (typeof warning === "string" && warning.trim()) lines.push(`Warning: ${warning}`);
    }
  }
  return lines.length ? `${lines.join("\n")}\n` : "";
}

function modelPlacement(placement: Placement[] | undefined, ready: boolean): string {
  const rows = (placement ?? []).filter(p => typeof p.device === "string" && Number.isFinite(p.modelMiB) && p.modelMiB > 0);
  if (!rows.length) return "Model placement: not reported yet.\n";
  // Multiple native devices can share a backend label; retain all their bytes.
  const totals = new Map<string, number>();
  for (const row of rows) totals.set(row.device, (totals.get(row.device) ?? 0) + row.modelMiB);
  const text = [...totals].map(([device, mib]) => `${device === "RPC" ? "Workers" : device} ${memorySize(mib)}`).join(" · ");
  const hint = ready && totals.has("CPU") ? "To move more weights to GPU, free memory on GPU workers or add a compatible GPU worker, then restart the split.\n" : "";
  return `${ready ? "Verified" : "Reported"} model placement: ${text}\n${hint}`;
}

type IdleGuardStatus = {
  enabled: boolean;
  state: "off" | "ready" | "paused";
  reason?: string | null;
  idleAfterSeconds?: number;
  cpuThresholdPercent?: number;
  inputIdleSeconds?: number | null;
  externalCpuPercent?: number;
  externalGpuBusy?: boolean;
  yieldCount?: number;
  lastYieldMs?: number | null;
};

type DiscoveredWorker = {
  name: string;
  meshIp: string;
  port?: number;
  transport?: "lan" | "mesh";
  responding: boolean;
  available: boolean;
  compatible: boolean;
  backend?: string | null;
  rttMs?: number | null;
  linkType?: string | null;
  sharedMemory?: SharedMemory | null;
  capacity?: SharedMemory | null;
  unifiedMemory?: boolean | null;
  idleGuard?: IdleGuardStatus | null;
};

function yieldReasonLabel(reason?: string | null): string {
  const labels: Record<string, string> = {
    user_active: "owner active",
    external_gpu_load: "external GPU app running",
    high_cpu_load: "host CPU busy",
    low_memory: "low available memory",
  };
  return reason ? (labels[reason] ?? reason.replace(/_/g, " ")) : "owner active";
}

function formatIdleGuardSummary(guard: IdleGuardStatus | undefined | null, workerBusy: boolean): string {
  if (!guard || !guard.enabled) return workerBusy ? " (reserved)" : "";
  const parts: string[] = [];
  if (workerBusy) parts.push("reserved");
  parts.push("idle-only");
  if (guard.state === "paused") {
    const after = typeof guard.idleAfterSeconds === "number" ? `, resumes after ${guard.idleAfterSeconds}s idle` : "";
    parts.push(`paused: ${yieldReasonLabel(guard.reason)}${after}`);
  } else if (guard.state === "ready") {
    const idleNote = typeof guard.inputIdleSeconds === "number" && typeof guard.idleAfterSeconds === "number"
      ? `idle ${Math.floor(guard.inputIdleSeconds)}s >= ${guard.idleAfterSeconds}s`
      : "ready";
    parts.push(idleNote);
  }
  if (typeof guard.yieldCount === "number" && guard.yieldCount > 0) {
    const last = typeof guard.lastYieldMs === "number" ? `, last ${guard.lastYieldMs.toFixed(0)}ms` : "";
    parts.push(`${guard.yieldCount} yield${guard.yieldCount === 1 ? "" : "s"}${last}`);
  }
  return ` (${parts.join(" · ")})`;
}

function formatWorkersReport(report: Record<string, unknown>): string {
  const local = report.localEngine as { available?: boolean; backend?: string } | undefined;
  const workers = (report.workers as DiscoveredWorker[] | undefined) ?? [];
  const ready = workers.filter(w => w.available && w.compatible);
  const lines = [
    `Split workers (${ready.length} ready of ${workers.length} reachable paired peer(s))`,
    `Head engine: ${local?.available ? local.backend : "missing; run potluck split install-engine"}`,
  ];
  if (!workers.length) {
    lines.push("No paired peers found. Run potluck pair on another machine (no account required), or potluck household list.");
    return `${lines.join("\n")}\n`;
  }
  for (const w of workers) {
    const guard = w.idleGuard;
    const state = !w.responding
      ? "runtime unreachable"
      : !w.compatible
        ? "engine version mismatch (run potluck split install-engine)"
        : w.available
          ? guard?.enabled ? "ready (idle-only)" : "ready"
          : guard?.enabled && guard.state === "paused"
            ? `paused (${yieldReasonLabel(guard.reason)}${typeof guard.idleAfterSeconds === "number" ? ` · resumes after ${guard.idleAfterSeconds}s idle` : ""})`
            : "unavailable (unload local model and run potluck split worker on)";
    const meta = [
      w.backend || null,
      w.transport === "lan" ? "encrypted LAN" : null,
      w.unifiedMemory === true ? "iGPU/shared" : null,
      w.linkType && w.linkType !== "unknown" ? w.linkType : null,
      typeof w.rttMs === "number" && Number.isFinite(w.rttMs) ? `${w.rttMs.toFixed(1)} ms` : null,
      (w.capacity ?? w.sharedMemory) && Number.isFinite((w.capacity ?? w.sharedMemory)?.budgetMiB) ? `${memorySize((w.capacity ?? w.sharedMemory)!.budgetMiB)} budget` : "capacity unknown",
    ].filter(Boolean);
    lines.push(`  ${w.name} (${w.meshIp}): ${state}${meta.length ? ` · ${meta.join(", ")}` : ""}`);
  }
  if (ready.length) {
    const peerFlags = ready.slice(0, 3).map(w => `--peer ${w.name}`).join(" ");
    lines.push(`Next: potluck split plan <model> (chooses placement for the model, or pass ${peerFlags})`);
  }
  return `${lines.join("\n")}\n`;
}

export async function runSplit(args: CliArgs, out: (text: string) => void): Promise<number> {
  if (args.action === "top") return runSplitTop(args, out);
  const report = await manageSplit(args);
  if (args.json) out(JSON.stringify(report) + "\n");
  else if (args.action === "workers") {
    out(plainText(formatWorkersReport(report)));
  } else if (args.action === "install-engine") {
    const status = report.status === "already_installed" ? "Split engine already installed" : "Installed pinned split engine";
    out(plainText(`${status}: ${report.backend} (${report.release || "pinned"}, RPC ${report.rpcProtocol || "pinned"})\nCommit: ${report.commit}\nPath: ${report.path}\n`));
  } else if (args.action === "plan") {
    const workers = report.workers as PlanWorker[];
    const advisory = report.advisory as PlanAdvisory | undefined;
    const autoNote = report.autoSelectedPeers ? " (auto-selected)" : "";
    const decision = report.decision as { mode: string; reason: string; peerName?: string; requiredMiB?: number; budgetMiB?: number } | undefined;
    const decisionLine = decision ? `Placement: ${decision.mode}${decision.peerName ? ` on ${decision.peerName} (use mine scope)` : ""}\nWhy: ${decision.reason}\n${typeof decision.requiredMiB === "number" && typeof decision.budgetMiB === "number" ? `Admission: ${memorySize(decision.requiredMiB)} required including margin / ${memorySize(decision.budgetMiB)} measured budget\n` : ""}` : "";
    out(plainText(`Split plan: ${args.target}\nHead: this computer\n${decisionLine}Workers: ${workers.map(formatPlanWorker).join(", ") || "none"}${autoNote}\nContext: ${report.context}\n${workerMemory(workers)}${formatAdvisory(advisory)}${report.note}\nRun potluck split start with the same arguments to load.\n`));
  } else {
    const engine = report.engine as { available: boolean; backend?: string };
    const idleGuard = report.idleGuard as IdleGuardStatus | undefined;
    const session = report.session as {
      placement?: Placement[];
      mode?: string;
      decision?: { reason?: string; peerName?: string };
      placementWarnings?: string[];
      phase?: string;
      autoFailover?: boolean;
      failover?: { strategy?: string; yieldedWorkers?: string[]; targetWorkers?: string[]; recoverySeconds?: number | null; status?: string } | null;
      elapsedSeconds?: number;
      loadSeconds?: number;
      model: { id: string };
      workers: Array<{ name: string; sentBytes: number; receivedBytes: number }>;
    } | null;
    const workerNote = report.workerEnabled ? formatIdleGuardSummary(idleGuard, Boolean(report.workerBusy)) : "";
    const failoverLine = session?.failover
      ? `Auto-failover: ${session.failover.status || "recovered"} (${(session.failover.yieldedWorkers || []).join(", ") || "worker"} yielded → ${session.failover.strategy === "peer_rebalance" ? `rebalanced to ${(session.failover.targetWorkers || []).join(", ")}` : session.failover.strategy === "local_fallback" ? "local fallback" : "recovering"}${typeof session.failover.recoverySeconds === "number" ? ` in ${session.failover.recoverySeconds}s` : ""})\n`
      : "";
    const workersLine = session
      ? session.workers.length
        ? `Workers: ${session.workers.map(w => w.name).join(", ")}\n`
        : `Workers: none (${session.mode?.replace(/_/g, " ") || "local fallback"})\n`
      : "";
    out(plainText(`Split: ${report.state}\nEngine: ${engine.available ? engine.backend : "missing; run potluck split install-engine"}\nWorker sharing: ${report.workerEnabled ? "on" : "off"}${workerNote}\n${session ? `Model: ${session.model.id}\nPhase: ${session.phase || report.state} · ${session.elapsedSeconds ?? 0}s elapsed${session.loadSeconds !== undefined && session.loadSeconds !== null ? ` · loaded in ${session.loadSeconds}s` : ""}${session.autoFailover === false ? " · auto-failover off" : ""}\n${failoverLine}Transferred: ${(session.workers.reduce((sum, w) => sum + w.sentBytes, 0) / 1048576).toFixed(1)} MiB to workers\n${workersLine}${session.mode === "peer" ? `Serving peer: ${session.decision?.peerName} (mine scope); exact artifact and context rechecked per request.\n` : session.mode === "local_loaded" ? "Reusing the loaded local model.\n" : modelPlacement(session.placement, report.state === "ready")}${(session.placementWarnings || []).map(w => `Warning: ${w}\n`).join("")}` : ""}${report.error ? `${report.error}\n` : ""}${report.state === "loading" || report.state === "recovering" ? "Loading continues in the runtime. Use potluck split top or potluck split status.\n" : ""}`));
  }
  return report.state === "failed" ? 1 : 0;
}
