/** Zero-account direct LAN pairing (X25519 + 6-digit PIN + encrypted split transport). */
import type { CliArgs } from "./args.js";
import { plainText } from "./logs.js";
import { ensureRuntime, runtimeRequest } from "./runtime.js";

export const pairHelp = [
  "Usage: potluck pair [--name <machine-name>] [--no-wait] [--json]",
  "       potluck pair [host[:port]] <6-digit-pin> [--name <machine-name>] [--json]",
  "       potluck pair list [--json]",
  "       potluck pair remove <name-or-id-or-ip> [--json]",
  "       potluck pair cancel [--json]",
  "",
  "Pair two machines directly on your LAN (or private VPN like Tailscale) with zero",
  "account login and zero root daemon. Uses an ephemeral X25519 key exchange bound to",
  "the 6-digit PIN; paired peers authenticate every request with HMAC-SHA256 and",
  "encrypt split RPC tunnels with AES-256-GCM.",
  "",
  "On the first machine, run `potluck pair` to display a 5-minute PIN.",
  "On the second machine, run `potluck pair <pin>` (auto-discovers on your LAN)",
  "or `potluck pair <ip[:port]> <pin>` across subnets or Tailscale.",
  "",
].join("\n");

const errorHints = {
  lan_pair_invalid_pin: "Enter the 6-digit PIN shown by potluck pair on the other machine (for example 482-917).",
  lan_pair_invalid_host: "Pass a private LAN or VPN IP address (for example 192.168.1.42 or 100.x.y.z).",
  lan_pair_not_found: "Start potluck pair on the other machine first, or pass its IP explicitly: potluck pair <ip> <pin>.",
  lan_pair_multiple_found: "Pass the specific machine IP: potluck pair <ip> <pin>.",
  lan_pair_unreachable: "Verify potluck up and potluck pair are running on the other machine and its firewall allows port 8321 on your LAN.",
  lan_pair_inactive: "Run potluck pair on the other machine to open a fresh 5-minute pairing window.",
  lan_pair_pin_mismatch: "Check the 6-digit PIN shown on the other machine and retry.",
  lan_pair_burned: "Too many wrong PIN attempts closed that session. Run potluck pair on the other machine to generate a new PIN.",
  lan_pair_server_proof_mismatch: "Mutual PIN verification failed. Retry on a trusted local network.",
};

export interface PairedLanPeer {
  peerId: string;
  nodeName: string;
  host: string;
  port: number;
  transport: "lan";
  pairedAt: number;
}

export interface PairStartResponse {
  active: boolean;
  sessionId: string;
  pin: string;
  formattedPin: string;
  nodeName: string;
  port: number;
  addresses: string[];
  expiresInSeconds: number;
}

export interface PairStatusResponse {
  active: boolean;
  sessionId?: string;
  formattedPin?: string;
  expiresInSeconds?: number;
  pairedPeer?: PairedLanPeer | null;
  pairedSessionId?: string | null;
  peers?: PairedLanPeer[];
}

function formatPeerAddress(host: string, port: number): string {
  const formattedHost = host.includes(":") && !host.startsWith("[") ? `[${host}]` : host;
  return port === 8321 ? formattedHost : `${formattedHost}:${port}`;
}

export function formatStartBanner(session: PairStartResponse): string {
  const primary = session.addresses[0];
  const endpoint = primary ? `${formatPeerAddress(primary, session.port)}` : `port ${session.port}`;
  const mins = Math.max(1, Math.round(session.expiresInSeconds / 60));
  const lines = [
    `Pairing open for ${mins}m on LAN (${endpoint}) — no account required.`,
    "",
    "On your other machine, run:",
    `  potluck pair ${session.formattedPin}`,
  ];
  if (primary) {
    lines.push(
      "",
      "Or across subnets / Tailscale:",
      `  potluck pair ${formatPeerAddress(primary, session.port)} ${session.formattedPin}`,
    );
  }
  return `${lines.join("\n")}\n`;
}

export function formatPeersList(peers: PairedLanPeer[]): string {
  if (!peers.length) {
    return "No direct LAN peers paired yet.\nRun potluck pair on one machine and potluck pair <pin> on the other (no account required).\n";
  }
  const lines = [`Paired LAN machines (${peers.length}):`];
  for (const p of peers) {
    lines.push(`  ${p.nodeName}\t${p.host}:${p.port}\t${p.peerId}`);
  }
  lines.push("Next: potluck split workers   (or potluck split top)");
  return `${lines.join("\n")}\n`;
}

function sleep(ms: number): Promise<void> {
  return new Promise(resolve => setTimeout(resolve, ms));
}

export async function runPair(args: CliArgs, out: (text: string) => void): Promise<number> {
  const action = args.action || "start";
  await ensureRuntime(text => process.stderr.write(plainText(text)));

  if (action === "list") {
    const report = await runtimeRequest("/lan/peers", { timeout: args.timeout, errorHints }) as { peers?: PairedLanPeer[] };
    const peers = Array.isArray(report.peers) ? report.peers : [];
    out(args.json ? JSON.stringify(report) + "\n" : plainText(formatPeersList(peers)));
    return 0;
  }

  if (action === "cancel") {
    const report = await runtimeRequest("/lan/pair/cancel", { method: "POST", timeout: args.timeout, errorHints }) as { cancelled?: boolean };
    out(args.json ? JSON.stringify(report) + "\n" : report.cancelled ? "Pairing session cancelled.\n" : "No active pairing session.\n");
    return 0;
  }

  if (action === "remove") {
    const target = encodeURIComponent(args.target || "");
    const report = await runtimeRequest(`/lan/peers/${target}`, { method: "DELETE", timeout: args.timeout, errorHints }) as { peer?: PairedLanPeer };
    out(args.json
      ? JSON.stringify(report) + "\n"
      : plainText(`Removed paired LAN machine ${report.peer?.nodeName || args.target} (${report.peer?.host}:${report.peer?.port}).\n`));
    return 0;
  }

  if (action === "join") {
    const body: Record<string, unknown> = { pin: args.pin };
    if (args.target) body.host = args.target;
    if (args.name) body.name = args.name;
    const report = await runtimeRequest("/lan/pair/join", {
      method: "POST",
      body,
      timeout: Math.max(args.timeout, 15000),
      errorHints,
    }) as { paired?: boolean; peer?: PairedLanPeer };
    const peer = report.peer;
    if (args.json) {
      out(JSON.stringify(report) + "\n");
    } else if (peer) {
      out(plainText(
        `Paired with ${peer.nodeName} (${peer.host}:${peer.port}) over encrypted LAN.\n` +
        `Next: potluck split workers   (or potluck split top)\n`,
      ));
    }
    return 0;
  }

  // action === "start"
  const startBody: Record<string, unknown> = {};
  if (args.name) startBody.name = args.name;
  const session = await runtimeRequest("/lan/pair/start", {
    method: "POST",
    body: startBody,
    timeout: args.timeout,
    errorHints,
  }) as unknown as PairStartResponse;

  const shouldWait = args.wait === true || (args.wait !== false && !args.json && Boolean(process.stdout.isTTY));
  if (!shouldWait) {
    out(args.json ? JSON.stringify(session) + "\n" : plainText(formatStartBanner(session)));
    return 0;
  }

  out(plainText(formatStartBanner(session) + "\nWaiting for peer... (Ctrl-C to cancel)\n"));
  let cancelled = false;
  const onSigInt = () => {
    cancelled = true;
  };
  process.once("SIGINT", onSigInt);
  try {
    while (!cancelled) {
      await sleep(1000);
      if (cancelled) break;
      const status = await runtimeRequest("/lan/pair/status", { timeout: args.timeout, errorHints }) as unknown as PairStatusResponse;
      if (status.pairedPeer && status.pairedSessionId === session.sessionId) {
        const p = status.pairedPeer;
        out(plainText(
          `\nPaired with ${p.nodeName} (${p.host}:${p.port}) over encrypted LAN.\n` +
          `Next: potluck split worker on --idle-only   (or potluck split workers)\n`,
        ));
        return 0;
      }
      if (!status.active) {
        out("\nPairing session expired or was closed. Run potluck pair again.\n");
        return 1;
      }
    }
    await runtimeRequest("/lan/pair/cancel", { method: "POST", timeout: 5000 }).catch(() => undefined);
    out("\nPairing cancelled.\n");
    return 130;
  } finally {
    process.removeListener("SIGINT", onSigInt);
  }
}
