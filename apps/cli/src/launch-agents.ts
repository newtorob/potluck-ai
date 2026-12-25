/** Launchers for Claude Code (Anthropic /v1/messages) and Codex CLI (OpenAI /v1/responses). */
import { chmod, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { isAbsolute, join } from "node:path";
import { execFile, spawn } from "node:child_process";
import { promisify } from "node:util";
import { UsageError, type CliArgs } from "./args.js";
import {
  assertGatewayReady,
  loadCliPrefs,
  loadConfig,
  loadSharedPrefs,
  resolveModel,
  type GatewayConfig,
  type Scope,
} from "./config.js";
import { modelContextWindow } from "./gateway.js";
import { pinnedModel, readProjectModelLock } from "./model-lock.js";
import { RuntimeError } from "./runtime.js";
import { preflightError } from "./launch.js";
import { startAgentGatewayProxy, type AgentGatewayProxy } from "./integration-proxy.js";

const execute = promisify(execFile);

interface PreparedAgentLaunch {
  cfg: GatewayConfig;
  model: string;
  scope: Scope;
  contextWindow: number | undefined;
}

async function prepareAgentLaunch(
  args: CliArgs,
  agentName: "Claude Code" | "Codex CLI",
): Promise<PreparedAgentLaunch> {
  let stage: "setup" | "context" = "setup";
  try {
    const cfg = await loadConfig();
    assertGatewayReady(cfg);
    cfg.modelLock = await readProjectModelLock(process.cwd());
    const prefs = await loadCliPrefs();
    const shared = await loadSharedPrefs();
    const scope = (args.scope ?? prefs.scope ?? "local") as Scope;
    if (!["local", "mine"].includes(scope)) {
      throw new UsageError("Launch scope must be local or mine.");
    }
    const model = await resolveModel(
      cfg,
      pinnedModel(cfg.modelLock, args.model) ?? prefs.model ?? shared.activeModelId,
    );
    stage = "context";
    const contextWindow = await modelContextWindow(cfg, model, scope);
    return { cfg, model, scope, contextWindow };
  } catch (error) {
    throw preflightError(error, stage, agentName);
  }
}

export function buildCodexCatalog(model: string, contextWindow?: number): Record<string, unknown> {
  const effectiveContext = typeof contextWindow === "number" && Number.isSafeInteger(contextWindow) && contextWindow > 0
    ? contextWindow
    : 16384;
  return {
    models: [
      {
        slug: model,
        display_name: model,
        description: "Local model served through the Potluck gateway.",
        context_window: effectiveContext,
        apply_patch_tool_type: "freeform",
        prefer_websockets: false,
        supports_reasoning_summaries: false,
        support_verbosity: false,
        supported_in_api: true,
        shell_type: "shell_command",
        visibility: "list",
        priority: 1,
        base_instructions: "",
        default_reasoning_level: "medium",
        supported_reasoning_levels: [],
        truncation_policy: { mode: "tokens", limit: Math.min(8192, Math.floor(effectiveContext / 2)) },
      },
    ],
  };
}

function stripPotluckEnv(env: NodeJS.ProcessEnv = process.env): NodeJS.ProcessEnv {
  return Object.fromEntries(
    Object.entries(env).filter(([key]) => !key.startsWith("POTLUCK_")),
  );
}

export async function launchClaude(args: CliArgs): Promise<number> {
  if (!process.stdin.isTTY && !args.message) {
    throw new UsageError("Use an interactive terminal, or launch claude --message <prompt> for a single request.");
  }
  const nonInteractiveMessage = Boolean(args.message && !process.stdin.isTTY);
  const binary = process.env.POTLUCK_CLAUDE_BIN || "claude";
  if (process.env.POTLUCK_CLAUDE_BIN && !isAbsolute(binary)) {
    throw new UsageError("POTLUCK_CLAUDE_BIN must be an absolute executable path.");
  }
  const inheritedEnv = stripPotluckEnv();
  try {
    await execute(binary, ["--version"], { env: inheritedEnv, timeout: 10_000, maxBuffer: 16_384 });
  } catch {
    throw new RuntimeError("Could not start Claude Code. Install Claude Code separately or set POTLUCK_CLAUDE_BIN to its executable.");
  }

  const { cfg, model, scope, contextWindow } = await prepareAgentLaunch(args, "Claude Code");
  let proxy: AgentGatewayProxy | undefined;
  try {
    proxy = await startAgentGatewayProxy(cfg, model, scope, "anthropic");
    const env: NodeJS.ProcessEnv = {
      ...inheritedEnv,
      ANTHROPIC_BASE_URL: proxy.origin,
      ANTHROPIC_AUTH_TOKEN: proxy.key,
      ANTHROPIC_API_KEY: proxy.key,
      ANTHROPIC_MODEL: model,
      ANTHROPIC_DEFAULT_SONNET_MODEL: model,
      ANTHROPIC_DEFAULT_HAIKU_MODEL: model,
      ANTHROPIC_DEFAULT_OPUS_MODEL: model,
      CLAUDE_CODE_SUBAGENT_MODEL: model,
      CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC: "1",
    };
    const argv = ["--model", model, ...(args.message ? ["-p", "--", args.message] : [])];
    process.stderr.write(
      `Launching Claude Code with ${model}, scope ${scope}${cfg.modelLock ? ", project model locked" : ""}${contextWindow ? `; loaded context ${contextWindow} tokens` : ""}.\n`,
    );
    const provider = proxy;
    return await new Promise<number>((resolve, reject) => {
      const child = spawn(binary, argv, {
        env,
        stdio: [nonInteractiveMessage ? "ignore" : "inherit", "inherit", "inherit"],
      });
      const interrupt = () => { child.kill("SIGINT"); };
      const terminate = () => { child.kill("SIGTERM"); };
      const detach = () => {
        process.off("SIGINT", interrupt);
        process.off("SIGTERM", terminate);
      };
      process.on("SIGINT", interrupt);
      process.on("SIGTERM", terminate);
      child.once("error", () => {
        detach();
        reject(new RuntimeError("Could not start Claude Code. Install Claude Code separately or set POTLUCK_CLAUDE_BIN to its executable."));
      });
      child.once("close", (code, signal) => {
        detach();
        resolve(code === 0 && args.message && provider.requestRejected ? 1 : code ?? (signal === "SIGTERM" ? 143 : signal ? 130 : 1));
      });
    });
  } finally {
    await proxy?.close();
  }
}

export async function launchCodex(args: CliArgs): Promise<number> {
  if (!process.stdin.isTTY && !args.message) {
    throw new UsageError("Use an interactive terminal, or launch codex --message <prompt> for a single request.");
  }
  const nonInteractiveMessage = Boolean(args.message && !process.stdin.isTTY);
  const binary = process.env.POTLUCK_CODEX_BIN || "codex";
  if (process.env.POTLUCK_CODEX_BIN && !isAbsolute(binary)) {
    throw new UsageError("POTLUCK_CODEX_BIN must be an absolute executable path.");
  }
  const inheritedEnv = stripPotluckEnv();
  try {
    await execute(binary, ["--version"], { env: inheritedEnv, timeout: 10_000, maxBuffer: 16_384 });
  } catch {
    throw new RuntimeError("Could not start Codex CLI. Install @openai/codex separately or set POTLUCK_CODEX_BIN to its executable.");
  }

  const { cfg, model, scope, contextWindow } = await prepareAgentLaunch(args, "Codex CLI");
  const directory = await mkdtemp(join(tmpdir(), "potluck-codex-"));
  let proxy: AgentGatewayProxy | undefined;
  try {
    await chmod(directory, 0o700);
    const catalogPath = join(directory, "codex-catalog.json");
    await writeFile(catalogPath, `${JSON.stringify(buildCodexCatalog(model, contextWindow), null, 2)}\n`, { mode: 0o600 });
    proxy = await startAgentGatewayProxy(cfg, model, scope, "responses");
    const argv = [
      "-c", `model=${JSON.stringify(model)}`,
      "-c", 'model_provider="potluck"',
      "-c", `model_catalog_json=${JSON.stringify(catalogPath)}`,
      "-c", 'model_providers.potluck.name="potluck"',
      "-c", `model_providers.potluck.base_url=${JSON.stringify(proxy.baseURL)}`,
      "-c", 'model_providers.potluck.wire_api="responses"',
      "-c", 'model_providers.potluck.env_key="POTLUCK_LAUNCH_KEY"',
      "-c", "model_providers.potluck.stream_idle_timeout_ms=600000",
      "-c", "model_providers.potluck.request_max_retries=0",
      "-c", "model_providers.potluck.stream_max_retries=0",
      "-c", "prefer_websockets=false",
      ...(args.message ? ["exec", "--", args.message] : []),
    ];
    const env: NodeJS.ProcessEnv = {
      ...inheritedEnv,
      POTLUCK_LAUNCH_KEY: proxy.key,
    };
    process.stderr.write(
      `Launching Codex CLI with ${model}, scope ${scope}${cfg.modelLock ? ", project model locked" : ""}${contextWindow ? `; loaded context ${contextWindow} tokens` : ""}.\n`,
    );
    const provider = proxy;
    return await new Promise<number>((resolve, reject) => {
      const child = spawn(binary, argv, {
        env,
        stdio: [nonInteractiveMessage ? "ignore" : "inherit", "inherit", "inherit"],
      });
      const interrupt = () => { child.kill("SIGINT"); };
      const terminate = () => { child.kill("SIGTERM"); };
      const detach = () => {
        process.off("SIGINT", interrupt);
        process.off("SIGTERM", terminate);
      };
      process.on("SIGINT", interrupt);
      process.on("SIGTERM", terminate);
      child.once("error", () => {
        detach();
        reject(new RuntimeError("Could not start Codex CLI. Install @openai/codex separately or set POTLUCK_CODEX_BIN to its executable."));
      });
      child.once("close", (code, signal) => {
        detach();
        resolve(code === 0 && args.message && provider.requestRejected ? 1 : code ?? (signal === "SIGTERM" ? 143 : signal ? 130 : 1));
      });
    });
  } finally {
    try { await proxy?.close(); } finally { await rm(directory, { recursive: true, force: true }); }
  }
}
