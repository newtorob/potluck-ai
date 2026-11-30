import { runtimeURL } from "./control.js";
import { plainText } from "./logs.js";
import { runtimeRequest } from "./runtime.js";
import type { CliArgs } from "./args.js";

export interface SplitTopIdleGuard {
  enabled?: boolean;
  state?: "off" | "ready" | "paused";
  reason?: string | null;
  idleAfterSeconds?: number;
  inputIdleSeconds?: number | null;
  externalCpuPercent?: number;
  externalGpuBusy?: boolean;
  yieldCount?: number;
  lastYieldMs?: number | null;
  lastYieldReason?: string | null;
}

export interface SplitTopFailoverEvent {
  attempt?: number;
  yieldedWorkers?: string[];
  reason?: string;
  strategy?: "peer_rebalance" | "local_fallback" | null;
  targetWorkers?: string[];
  recoverySeconds?: number | null;
  status?: "recovering" | "recovered" | "failed";
  at?: number;
}

export interface SplitTopWorkerRow {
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
  freeMemoryBytes?: number | null;
  totalMemoryBytes?: number | null;
  sharedMemory?: { availableMiB: number; reserveMiB: number; budgetMiB: number } | null;
  unifiedMemory?: boolean | null;
  idleGuard?: SplitTopIdleGuard | null;
}

export interface SplitTopSnapshot {
  timestamp: string;
  apiBase?: string;
  local: {
    hostName?: string;
    state?: string;
    error?: string | null;
    engine?: { available?: boolean; backend?: string; commit?: string };
    workerEnabled?: boolean;
    workerBusy?: boolean;
    available?: boolean;
    freeMemoryBytes?: number;
    totalMemoryBytes?: number;
    linkType?: string;
    idleGuard?: SplitTopIdleGuard | null;
    failoverHistory?: SplitTopFailoverEvent[];
    session?: {
      id?: string;
      model?: { id?: string };
      context?: number;
      mode?: "split" | "local_fallback";
      autoFailover?: boolean;
      failover?: SplitTopFailoverEvent | null;
      phase?: string;
      elapsedSeconds?: number;
      loadSeconds?: number | null;
      workers?: Array<{ name: string; sentBytes: number; receivedBytes: number; modelMiB?: number }>;
      placement?: Array<{ device: string; modelMiB: number }>;
    } | null;
  };
  workers: {
    readyCount?: number;
    workers?: SplitTopWorkerRow[];
  };
}

export interface RenderTopOptions {
  color?: boolean;
  width?: number;
  intervalMs?: number;
  interactive?: boolean;
  notice?: string | null;
}

function makeStyle(enabled: boolean) {
  const wrap = (code: string) => (text: string) => (enabled ? `\x1b[${code}m${text}\x1b[0m` : text);
  return {
    bold: wrap("1"),
    dim: wrap("2"),
    orange: wrap("38;5;209"),
    orangeBold: wrap("1;38;5;209"),
    white: wrap("97"),
    cyan: wrap("36"),
    red: wrap("91"),
    muted: wrap("90"),
  };
}

function stripAnsi(text: string): string {
  return text.replace(/\x1b\[[0-9;]*m/g, "");
}

function padRight(text: string, width: number): string {
  const visible = stripAnsi(text).length;
  if (visible >= width) return text;
  return text + " ".repeat(width - visible);
}

function truncatePlain(text: string, max: number): string {
  if (text.length <= max) return text;
  return max > 1 ? `${text.slice(0, max - 1)}…` : text.slice(0, max);
}

function formatGiB(bytes: number): string {
  return `${(bytes / (1024 ** 3)).toFixed(1)}G`;
}

function formatMiB(mib: number): string {
  return mib < 1024 ? `${mib.toFixed(0)} MiB` : `${(mib / 1024).toFixed(2)} GiB`;
}

function reasonLabel(reason?: string | null): string {
  const labels: Record<string, string> = {
    user_active: "owner active",
    external_gpu_load: "GPU app running",
    high_cpu_load: "host CPU busy",
    low_memory: "low memory",
  };
  return reason ? (labels[reason] ?? reason.replace(/_/g, " ")) : "owner active";
}

function memoryBar(
  freeBytes: number | null | undefined,
  totalBytes: number | null | undefined,
  budgetMiB: number | null | undefined,
  style: ReturnType<typeof makeStyle>,
): string {
  if (typeof totalBytes === "number" && totalBytes > 0 && typeof freeBytes === "number" && freeBytes >= 0) {
    const used = Math.max(0, totalBytes - freeBytes);
    const ratio = Math.max(0, Math.min(1, used / totalBytes));
    const filled = Math.round(ratio * 10);
    const bar = `${style.orange("█".repeat(filled))}${style.muted("░".repeat(10 - filled))}`;
    return `${bar} ${formatGiB(used).padStart(5)}/${formatGiB(totalBytes)}`;
  }
  if (typeof budgetMiB === "number" && Number.isFinite(budgetMiB)) {
    return `${formatMiB(budgetMiB)} budget`;
  }
  if (typeof freeBytes === "number" && freeBytes >= 0) {
    return `${formatGiB(freeBytes)} free`;
  }
  return style.dim("n/a");
}

function formatLocalStatus(local: SplitTopSnapshot["local"], style: ReturnType<typeof makeStyle>): string {
  const guard = local.idleGuard;
  if (!local.workerEnabled) {
    return local.session ? style.orangeBold("● HEAD (serving)") : style.dim("○ local only (sharing off)");
  }
  if (local.workerBusy) {
    return style.orangeBold("● ACTIVE (serving split)");
  }
  if (guard?.enabled) {
    const yieldTail = typeof guard.yieldCount === "number" && guard.yieldCount > 0 && typeof guard.lastYieldMs === "number"
      ? ` · last ${guard.lastYieldMs.toFixed(1)}ms`
      : "";
    if (guard.state === "paused") {
      const wait = typeof guard.idleAfterSeconds === "number" ? ` · ${guard.idleAfterSeconds}s` : "";
      return style.orange(`◐ PAUSED (${reasonLabel(guard.reason)}${wait}${yieldTail})`);
    }
    const idlePart = typeof guard.inputIdleSeconds === "number" && typeof guard.idleAfterSeconds === "number"
      ? ` · idle ${Math.floor(guard.inputIdleSeconds)}s/${guard.idleAfterSeconds}s`
      : "";
    return style.white(`● READY (idle-only${idlePart}${yieldTail})`);
  }
  return style.white("● READY (always-on)");
}

function formatPeerStatus(
  peer: SplitTopWorkerRow,
  activeWorkerMap: Map<string, number>,
  style: ReturnType<typeof makeStyle>,
): string {
  const activeMiB = activeWorkerMap.get(peer.name);
  if (activeMiB !== undefined) {
    return style.orangeBold(`● ACTIVE (${formatMiB(activeMiB)} layers)`);
  }
  if (!peer.responding) return style.dim("✕ offline");
  if (!peer.compatible) return style.red("! engine mismatch");
  const guard = peer.idleGuard;
  if (peer.available) {
    return guard?.enabled ? style.white("● READY (idle-only)") : style.white("● READY");
  }
  if (guard?.enabled && guard.state === "paused") {
    const wait = typeof guard.idleAfterSeconds === "number" ? ` · ${guard.idleAfterSeconds}s` : "";
    return style.orange(`◐ PAUSED (${reasonLabel(guard.reason)}${wait})`);
  }
  return style.dim("○ busy / sharing off");
}

function formatPlacementSummary(placement: Array<{ device: string; modelMiB: number }> | undefined): string {
  const rows = (placement ?? []).filter(p => typeof p.device === "string" && Number.isFinite(p.modelMiB) && p.modelMiB > 0);
  if (!rows.length) return "pending placement probe";
  const totals = new Map<string, number>();
  for (const row of rows) totals.set(row.device, (totals.get(row.device) ?? 0) + row.modelMiB);
  return [...totals].map(([dev, mib]) => `${dev === "RPC" ? "Workers" : dev} ${formatMiB(mib)}`).join(" · ");
}

function formatTimeOfDay(epochSeconds?: number): string {
  const d = typeof epochSeconds === "number" ? new Date(epochSeconds * 1000) : new Date();
  return d.toTimeString().slice(0, 8);
}

export function renderSplitTop(snapshot: SplitTopSnapshot, opts: RenderTopOptions = {}): string {
  const style = makeStyle(Boolean(opts.color));
  const width = Math.max(78, Math.min(opts.width ?? 96, 114));
  const inner = width - 4;
  const local = snapshot.local;
  const peers = snapshot.workers.workers ?? [];
  const session = local.session;

  const clock = snapshot.timestamp.slice(11, 19);
  const cadence = typeof opts.intervalMs === "number" ? `${(opts.intervalMs / 1000).toFixed(1)}s` : "once";
  const headerTitle = ` POTLUCK SPLIT TOP · mixed-GPU WireGuard pool `;
  const headerMeta = ` ${clock} · ${cadence} `;
  const topFill = Math.max(2, width - 2 - headerTitle.length - headerMeta.length);

  const boxLine = (content: string): string => {
    const vis = stripAnsi(content).length;
    const pad = Math.max(0, inner - vis);
    return `${style.muted("│")} ${content}${" ".repeat(pad)} ${style.muted("│")}`;
  };

  const hostName = plainText(local.hostName || "this-machine");
  const backend = local.engine?.available ? (local.engine.backend || "unknown") : "missing";
  const apiBase = `${(snapshot.apiBase || "http://127.0.0.1:8321").replace(/\/$/, "")}/v1`;
  const stateRaw = (local.state || "idle").toUpperCase();
  const stateBadge =
    stateRaw === "READY"
      ? style.orangeBold(session?.mode === "local_fallback" ? "● READY (local fallback)" : "● READY")
      : stateRaw === "RECOVERING"
        ? style.orangeBold("◐ RECOVERING (auto-failover)")
        : stateRaw === "LOADING"
          ? style.orange("◐ LOADING")
          : stateRaw === "FAILED"
            ? style.red("✕ FAILED")
            : style.dim(`○ ${stateRaw}`);

  const failoverBadge = session
    ? session.autoFailover === false
      ? style.dim("failover OFF")
      : style.orange("auto-failover ON")
    : local.idleGuard?.enabled
      ? style.orange(`idle-guard ON (${local.idleGuard.idleAfterSeconds ?? 120}s)`)
      : style.dim("idle-guard OFF");

  const lines: string[] = [];
  lines.push(
    `${style.muted("╭─")}${style.orangeBold(headerTitle)}${style.muted("─".repeat(topFill))}${style.dim(headerMeta)}${style.muted("╮")}`,
  );
  lines.push(
    boxLine(
      `${style.bold("HEAD")}  ${style.white(hostName)} ${style.dim(`(${backend} · b12830)`)}   ${style.dim("API:")} ${style.cyan(apiBase)}`,
    ),
  );
  if (session) {
    const modelId = plainText(session.model?.id || "unknown");
    const ctx = session.context ? `${session.context} ctx` : "";
    lines.push(
      boxLine(
        `${style.bold("STATE")} ${stateBadge} ${style.dim("·")} ${failoverBadge}   ${style.bold("MODEL")} ${style.white(modelId)} ${style.dim(ctx ? `(${ctx})` : "")}`,
      ),
    );
    const loadNote = session.loadSeconds !== undefined && session.loadSeconds !== null
      ? `loaded ${session.loadSeconds}s`
      : `${session.elapsedSeconds ?? 0}s elapsed`;
    lines.push(
      boxLine(
        `${style.bold("LAYERS")} ${formatPlacementSummary(session.placement)}   ${style.dim(`(${loadNote})`)}`,
      ),
    );
  } else {
    lines.push(
      boxLine(
        `${style.bold("STATE")} ${stateBadge}   ${style.bold("WORKER")} ${formatLocalStatus(local, style)}`,
      ),
    );
  }
  lines.push(`${style.muted("╰")}${style.muted("─".repeat(width - 2))}${style.muted("╯")}`);
  lines.push("");

  // Mesh GPU pool table
  const readyLocal = local.available ? 1 : 0;
  const readyPeers = peers.filter(p => p.available && p.compatible).length;
  const pausedCount =
    (local.workerEnabled && local.idleGuard?.enabled && local.idleGuard.state === "paused" ? 1 : 0) +
    peers.filter(p => p.responding && p.idleGuard?.enabled && p.idleGuard.state === "paused").length;
  const totalMachines = 1 + peers.length;
  const summaryParts = [
    `${totalMachines} machine${totalMachines === 1 ? "" : "s"}`,
    `${readyLocal + readyPeers} ready`,
    ...(pausedCount > 0 ? [`${pausedCount} paused`] : []),
  ];
  lines.push(`${style.orangeBold("WIREGUARD GPU POOL")} ${style.dim(`(${summaryParts.join(" · ")})`)}`);

  const colNode = 18;
  const colBack = 9;
  const colLink = 15;
  const colMem = 25;
  lines.push(
    style.dim(
      `${padRight("NODE", colNode)}${padRight("BACKEND", colBack)}${padRight("LINK / RTT", colLink)}${padRight("MEMORY", colMem)}IDLE-GUARD / STATE`,
    ),
  );
  lines.push(style.muted("─".repeat(width)));

  const activeWorkerMap = new Map<string, number>();
  for (const w of session?.workers ?? []) {
    activeWorkerMap.set(w.name, w.modelMiB ?? 0);
  }

  // Local machine row
  const localMem = memoryBar(local.freeMemoryBytes, local.totalMemoryBytes, null, style);
  const localLink = local.linkType && local.linkType !== "unknown" ? `local · ${local.linkType}` : "local";
  lines.push(
    `${padRight(style.white(`${truncatePlain(hostName, colNode - 3)} *`), colNode)}${padRight(backend, colBack)}${padRight(truncatePlain(localLink, colLink - 2), colLink)}${padRight(localMem, colMem)}${formatLocalStatus(local, style)}`,
  );

  // Remote peers (WireGuard mesh or direct encrypted LAN)
  if (!peers.length) {
    lines.push(style.dim("  (no remote peers paired yet — run potluck pair on another machine, no account needed)"));
  } else {
    for (const peer of peers) {
      const peerName = truncatePlain(plainText(peer.name), colNode - 2);
      const peerBackend = peer.backend ? (peer.unifiedMemory ? `${peer.backend}*` : peer.backend) : "—";
      const linkPrefix = peer.transport === "lan"
        ? "lan"
        : (peer.linkType && peer.linkType !== "unknown" ? peer.linkType : null);
      const linkBits = [
        linkPrefix,
        typeof peer.rttMs === "number" && Number.isFinite(peer.rttMs) ? `${peer.rttMs.toFixed(1)}ms` : null,
      ].filter(Boolean);
      const linkText = linkBits.length ? linkBits.join(" · ") : (peer.responding ? (peer.transport === "lan" ? "lan" : "mesh") : "—");
      const memText = memoryBar(
        peer.freeMemoryBytes,
        peer.totalMemoryBytes,
        peer.sharedMemory?.budgetMiB ?? null,
        style,
      );
      lines.push(
        `${padRight(peerName, colNode)}${padRight(peerBackend, colBack)}${padRight(truncatePlain(linkText, colLink - 2), colLink)}${padRight(memText, colMem)}${formatPeerStatus(peer, activeWorkerMap, style)}`,
      );
    }
  }

  // Self-healing failover & local yield log
  const history = local.failoverHistory ?? [];
  const localYields = local.idleGuard?.yieldCount ?? 0;
  if (history.length > 0 || localYields > 0 || local.error) {
    lines.push("");
    lines.push(style.orangeBold("SELF-HEALING & YIELD ACTIVITY"));
    if (localYields > 0 && typeof local.idleGuard?.lastYieldMs === "number") {
      lines.push(
        `  ${style.orange("⚡")} Local GPU yielded in ${style.orangeBold(`${local.idleGuard.lastYieldMs.toFixed(1)} ms`)} (${reasonLabel(local.idleGuard.lastYieldReason)} · ${localYields} yield${localYields === 1 ? "" : "s"} total)`,
      );
    }
    for (const ev of history.slice(-4).reverse()) {
      const who = (ev.yieldedWorkers ?? []).join(", ") || "worker";
      const target = ev.strategy === "peer_rebalance"
        ? `rebalanced → ${(ev.targetWorkers ?? []).join(", ")}`
        : ev.strategy === "local_fallback"
          ? "reloaded → local fallback"
          : "recovering";
      const timing = typeof ev.recoverySeconds === "number" ? ` in ${ev.recoverySeconds.toFixed(1)}s` : "";
      const tag = ev.status === "recovered" ? style.orange("✓") : ev.status === "failed" ? style.red("✕") : style.orange("◐");
      lines.push(
        `  ${tag} ${style.dim(formatTimeOfDay(ev.at))}  ${plainText(who)} yielded → ${target}${timing}`,
      );
    }
    if (local.error) {
      lines.push(`  ${style.red("!")} ${plainText(local.error)}`);
    }
  }

  if (opts.notice) {
    lines.push("");
    lines.push(`${style.orange("›")} ${plainText(opts.notice)}`);
  }

  if (opts.interactive) {
    lines.push("");
    lines.push(style.dim("[q] quit   [r] refresh   [i] toggle local --idle-only worker"));
  }

  return `${lines.join("\n")}\n`;
}

async function fetchSnapshot(timeout: number): Promise<SplitTopSnapshot> {
  const [local, workers] = await Promise.all([
    runtimeRequest("/split/status", { timeout }),
    runtimeRequest("/split/workers", { timeout }),
  ]);
  return {
    timestamp: new Date().toISOString(),
    apiBase: runtimeURL(),
    local: local as SplitTopSnapshot["local"],
    workers: workers as SplitTopSnapshot["workers"],
  };
}

export async function runSplitTop(args: CliArgs, out: (text: string) => void): Promise<number> {
  const intervalMs = args.interval ?? 1000;
  const interactive = Boolean(process.stdout.isTTY) && !args.once && !args.json;
  const color = Boolean(process.stdout.isTTY) && !process.env.NO_COLOR && !args.json;

  if (args.once || !interactive) {
    const snapshot = await fetchSnapshot(args.timeout);
    if (args.json) out(`${JSON.stringify(snapshot)}\n`);
    else out(renderSplitTop(snapshot, { color, width: process.stdout.columns || 96, interactive: false }));
    return snapshot.local.state === "failed" ? 1 : 0;
  }

  let running = true;
  let notice: string | null = null;
  let timer: NodeJS.Timeout | undefined;
  let polling = false;
  let lastLocalEnabled = false;
  let lastLocalIdleOnly = false;

  const draw = async () => {
    if (!running || polling) return;
    polling = true;
    try {
      const snapshot = await fetchSnapshot(args.timeout);
      lastLocalEnabled = Boolean(snapshot.local.workerEnabled);
      lastLocalIdleOnly = Boolean(snapshot.local.idleGuard?.enabled);
      const frame = renderSplitTop(snapshot, {
        color,
        width: process.stdout.columns || 96,
        intervalMs,
        interactive: true,
        notice,
      });
      out(`\x1b[H\x1b[2J${frame}`);
    } catch (err) {
      notice = err instanceof Error ? err.message : "Could not reach local Potluck runtime.";
    } finally {
      polling = false;
    }
  };

  const toggleIdleWorker = async () => {
    try {
      const turnOn = !(lastLocalEnabled && lastLocalIdleOnly);
      await runtimeRequest("/split/worker", {
        method: "POST",
        timeout: args.timeout,
        body: turnOn ? { enabled: true, idleOnly: true } : { enabled: false },
      });
      notice = turnOn
        ? "Local worker enabled in --idle-only mode (auto-yields on input or heavy GPU/CPU)."
        : "Local worker sharing disabled.";
      await draw();
    } catch (err) {
      notice = err instanceof Error ? err.message : "Could not toggle worker sharing.";
      await draw();
    }
  };

  out("\x1b[?1049h\x1b[?25l");
  const stdin = process.stdin;
  const wasRaw = Boolean(stdin.isTTY && stdin.isRaw);
  if (stdin.isTTY && typeof stdin.setRawMode === "function") {
    stdin.setRawMode(true);
    stdin.resume();
  }

  return await new Promise<number>(resolve => {
    const finish = (code: number) => {
      if (!running) return;
      running = false;
      if (timer) clearInterval(timer);
      stdin.off("data", onKey);
      process.off("SIGINT", onSig);
      process.off("SIGTERM", onSig);
      if (stdin.isTTY && typeof stdin.setRawMode === "function") {
        stdin.setRawMode(wasRaw);
        stdin.pause();
      }
      out("\x1b[?25h\x1b[?1049l");
      resolve(code);
    };

    const onSig = () => finish(0);
    const onKey = (chunk: Buffer) => {
      const text = chunk.toString("utf8");
      if (text === "q" || text === "Q" || text === "\x03") {
        finish(0);
      } else if (text === "r" || text === "R") {
        notice = "Refreshed.";
        void draw();
      } else if (text === "i" || text === "I") {
        void toggleIdleWorker();
      }
    };

    stdin.on("data", onKey);
    process.on("SIGINT", onSig);
    process.on("SIGTERM", onSig);

    void draw();
    timer = setInterval(() => {
      void draw();
    }, intervalMs);
  });
}
