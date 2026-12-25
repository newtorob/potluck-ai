import { execFile } from "node:child_process";
import { chmod, mkdir, mkdtemp, readFile, rm, stat, writeFile } from "node:fs/promises";
import { createServer, type IncomingHttpHeaders } from "node:http";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { parseArgs } from "../src/args.js";
import { startAgentGatewayProxy, type AgentGatewayProtocol } from "../src/integration-proxy.js";
import { buildCodexCatalog } from "../src/launch-agents.js";

const entry = fileURLToPath(new URL("../dist/index.js", import.meta.url));
const model = "qwen3-8b-q4";
const digest = "a".repeat(64);
const masterSecret = "master-potluck-gateway-secret";
const promptText = "Explain the router layout without editing files.";

let directory: string;
let project: string;
let profile: string;
let claudeBin: string;
let codexBin: string;
let capturePath: string;
const cleanup: Array<() => Promise<void>> = [];

beforeEach(async () => {
  directory = await mkdtemp(join(tmpdir(), "potluck-launch-agents-"));
  project = join(directory, "project");
  profile = join(directory, "profile");
  claudeBin = join(directory, "fake-claude.cjs");
  codexBin = join(directory, "fake-codex.cjs");
  capturePath = join(directory, "capture.json");
  await mkdir(project);
  await mkdir(profile);
  await writeFile(
    join(project, "potluck.lock"),
    JSON.stringify({ schemaVersion: 1, model: { id: model, format: "gguf", sha256: digest, sizeBytes: 100 } }),
  );

  await writeFile(
    claudeBin,
    `#!${process.execPath}
const fs = require("node:fs/promises");
async function main() {
  const argv = process.argv.slice(2);
  if (argv.includes("--version")) {
    if (Object.keys(process.env).some(k => k.startsWith("POTLUCK_"))) throw new Error("POTLUCK env leaked");
    process.stdout.write("claude 1.0.0\\n");
    return;
  }
  const env = Object.fromEntries(Object.entries(process.env).filter(([k]) =>
    k.startsWith("POTLUCK_") || k.startsWith("ANTHROPIC_") || k.startsWith("CLAUDE_CODE_")));
  const response = await fetch(process.env.ANTHROPIC_BASE_URL + "/v1/messages", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "x-api-key": process.env.ANTHROPIC_API_KEY,
      "anthropic-version": "2023-06-01",
    },
    body: JSON.stringify({
      model: process.env.ANTHROPIC_MODEL,
      max_tokens: 256,
      messages: [{ role: "user", content: argv[argv.indexOf("--") + 1] }],
    }),
  });
  await fs.writeFile(${JSON.stringify(capturePath)}, JSON.stringify({
    argv,
    env,
    status: response.status,
    body: await response.text(),
  }));
  // Deliberately exit 0 even on provider rejection to prove CLI enforces rejection.
}
main().catch(err => { process.stderr.write(String(err)); process.exitCode = 9; });
`,
    { mode: 0o700 },
  );
  await chmod(claudeBin, 0o700);

  await writeFile(
    codexBin,
    `#!${process.execPath}
const fs = require("node:fs/promises");
async function main() {
  const argv = process.argv.slice(2);
  if (argv.includes("--version")) {
    if (Object.keys(process.env).some(k => k.startsWith("POTLUCK_"))) throw new Error("POTLUCK env leaked");
    process.stdout.write("codex-cli 0.30.0\\n");
    return;
  }
  const overrides = {};
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === "-c" && argv[i + 1]) {
      const pair = argv[++i];
      const eq = pair.indexOf("=");
      if (eq !== -1) overrides[pair.slice(0, eq)] = pair.slice(eq + 1);
    }
  }
  const unquote = v => (v && v.startsWith('"') ? JSON.parse(v) : v);
  const baseUrl = unquote(overrides["model_providers.potluck.base_url"]);
  const catalogPath = unquote(overrides["model_catalog_json"]);
  const selectedModel = unquote(overrides["model"]);
  const catalogContent = await fs.readFile(catalogPath, "utf8");
  const catalogMode = (await fs.stat(catalogPath)).mode & 0o777;
  const env = Object.fromEntries(Object.entries(process.env).filter(([k]) => k.startsWith("POTLUCK_")));
  const response = await fetch(baseUrl + "/responses", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: "Bearer " + process.env.POTLUCK_LAUNCH_KEY,
    },
    body: JSON.stringify({
      model: selectedModel,
      input: argv.at(-1),
      stream: true,
    }),
  });
  await fs.writeFile(${JSON.stringify(capturePath)}, JSON.stringify({
    argv,
    overrides,
    catalogPath,
    catalogMode,
    catalog: JSON.parse(catalogContent),
    env,
    status: response.status,
    body: await response.text(),
  }));
}
main().catch(err => { process.stderr.write(String(err)); process.exitCode = 9; });
`,
    { mode: 0o700 },
  );
  await chmod(codexBin, 0o700);
});

afterEach(async () => {
  for (const close of cleanup.splice(0).reverse()) await close();
  await rm(directory, { recursive: true, force: true });
});

interface MockGatewayOptions {
  acknowledgeLock?: boolean;
  lockSha?: string;
  contextWindow?: number;
}

async function startMockGateway(options: MockGatewayOptions = {}) {
  const calls: Array<{ url: string; method: string; headers: IncomingHttpHeaders; body?: any }> = [];
  const server = createServer(async (req, res) => {
    const url = req.url || "";
    if (url.startsWith("/v1/potluck/context?")) {
      const query = new URL(url, "http://127.0.0.1").searchParams;
      res.setHeader("Content-Type", "application/json");
      res.end(JSON.stringify({
        model: query.get("model"),
        scope: query.get("scope"),
        context_window: options.contextWindow ?? 16384,
      }));
      return;
    }
    let raw = "";
    for await (const part of req) raw += part;
    const body = raw ? JSON.parse(raw) : undefined;
    calls.push({ url, method: req.method || "GET", headers: req.headers, body });

    if (options.acknowledgeLock !== false) {
      res.setHeader("X-Potluck-Model-Lock", "1");
      res.setHeader("X-Potluck-Model-SHA256", options.lockSha ?? digest);
    }
    if (url === "/v1/messages") {
      res.setHeader("Content-Type", "application/json");
      res.end(JSON.stringify({ id: "msg_1", type: "message", role: "assistant", content: [{ type: "text", text: "ok" }] }));
      return;
    }
    if (url === "/v1/messages/count_tokens") {
      res.setHeader("Content-Type", "application/json");
      res.end(JSON.stringify({ input_tokens: 12 }));
      return;
    }
    if (url === "/v1/responses") {
      res.setHeader("Content-Type", "text/event-stream");
      res.end('event: response.output_text.delta\ndata: {"delta":"ok"}\n\nevent: response.completed\ndata: {"status":"completed"}\n\n');
      return;
    }
    if (url === "/v1/chat/completions") {
      res.setHeader("Content-Type", "text/event-stream");
      res.end('data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n');
      return;
    }
    res.statusCode = 404;
    res.end(JSON.stringify({ detail: "not found" }));
  });
  await new Promise<void>(resolve => server.listen(0, "127.0.0.1", resolve));
  cleanup.push(() => new Promise<void>(resolve => { server.close(() => resolve()); server.closeAllConnections(); }));
  const port = (server.address() as import("node:net").AddressInfo).port;
  return { calls, baseURL: `http://127.0.0.1:${port}/v1` };
}

async function runCli(
  cliArgs: string[],
  baseURL: string,
  extraEnv: Record<string, string> = {},
): Promise<{ code: number; stdout: string; stderr: string }> {
  return new Promise(resolve => {
    const child = execFile(process.execPath, [entry, ...cliArgs], {
      cwd: project,
      timeout: 15_000,
      maxBuffer: 1024 * 1024,
      env: {
        PATH: dirname(process.execPath),
        POTLUCK_GATEWAY_URL: baseURL,
        POTLUCK_GATEWAY_KEY: masterSecret,
        POTLUCK_DATA_DIR: profile,
        POTLUCK_SIDECAR_URL: "http://127.0.0.1:1",
        POTLUCK_LOCAL_API_SOCKET: join(directory, "absent.sock"),
        ...extraEnv,
      },
    }, (error, stdout, stderr) => resolve({
      code: typeof error?.code === "number" ? error.code : error ? -1 : 0,
      stdout,
      stderr,
    }));
    child.stdin?.end();
  });
}

describe("startAgentGatewayProxy security and routing", () => {
  async function startProxy(protocol: AgentGatewayProtocol, opts?: MockGatewayOptions) {
    const mock = await startMockGateway(opts);
    const proxy = await startAgentGatewayProxy(
      {
        baseURL: mock.baseURL,
        apiKey: masterSecret,
        enabled: true,
        modelLock: { path: "/project/potluck.lock", schemaVersion: 1, model: { id: model, format: "gguf", sizeBytes: 100, sha256: digest } },
      },
      model,
      "mine",
      protocol,
    );
    cleanup.push(proxy.close);
    return { mock, proxy };
  }

  it("forwards Anthropic /v1/messages (x-api-key and Bearer), /messages, /v1/messages/count_tokens, and /v1/models", async () => {
    const { mock, proxy } = await startProxy("anthropic");
    expect(proxy.key).not.toBe(masterSecret);

    const viaApiKey = await fetch(`${proxy.origin}/v1/messages`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "x-api-key": proxy.key, "anthropic-version": "2023-06-01", "X-Potluck-Scope": "local" },
      body: JSON.stringify({ model, max_tokens: 128, messages: [{ role: "user", content: "hi" }] }),
    });
    expect(viaApiKey.status).toBe(200);
    expect(mock.calls[0].url).toBe("/v1/messages");
    expect(mock.calls[0].headers["x-potluck-scope"]).toBe("mine");
    expect(mock.calls[0].headers.authorization).toBe(`Bearer ${masterSecret}`);
    expect(mock.calls[0].headers["x-api-key"]).toBe(masterSecret);
    expect(mock.calls[0].body.potluck_model_sha256).toBe(digest);

    const viaBearerAlias = await fetch(`${proxy.origin}/messages?beta=true`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${proxy.key}` },
      body: JSON.stringify({ model, max_tokens: 64, messages: [{ role: "user", content: "hello" }] }),
    });
    expect(viaBearerAlias.status).toBe(200);

    const countResp = await fetch(`${proxy.origin}/v1/messages/count_tokens`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "x-api-key": proxy.key },
      body: JSON.stringify({ model, messages: [{ role: "user", content: "hello" }] }),
    });
    expect(countResp.status).toBe(200);

    const modelsResp = await fetch(`${proxy.origin}/v1/models`, {
      headers: { "x-api-key": proxy.key },
    });
    expect((await modelsResp.json()).data.map((m: any) => m.id)).toEqual([model]);
  });

  it("forwards OpenAI /v1/responses and /v1/chat/completions with scope and SHA-256 lock", async () => {
    const { mock, proxy } = await startProxy("responses");
    const resp = await fetch(`${proxy.baseURL}/responses`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${proxy.key}` },
      body: JSON.stringify({ model, input: "hi", stream: true }),
    });
    expect(resp.status).toBe(200);
    expect(await resp.text()).toContain("response.completed");
    expect(mock.calls[0].url).toBe("/v1/responses");
    expect(mock.calls[0].headers["x-potluck-scope"]).toBe("mine");
    expect(mock.calls[0].body.potluck_model_sha256).toBe(digest);

    const chatResp = await fetch(`${proxy.baseURL}/chat/completions`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${proxy.key}` },
      body: JSON.stringify({ model, messages: [{ role: "user", content: "hi" }], stream: true }),
    });
    expect(chatResp.status).toBe(200);
    expect(await chatResp.text()).toContain("[DONE]");
  });

  it.each(["anthropic", "responses"] as const)("should-fail security gates for %s proxy: 401, 409, 404, 400, 413, 502", async protocol => {
    const { mock, proxy } = await startProxy(protocol);
    const endpoint = protocol === "anthropic" ? `${proxy.origin}/v1/messages` : `${proxy.baseURL}/responses`;

    // Wrong auth token -> 401
    expect((await fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: "Bearer wrong-token", "x-api-key": "wrong-token" },
      body: JSON.stringify({ model }),
    })).status).toBe(401);

    // Missing auth -> 401
    expect((await fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ model }),
    })).status).toBe(401);

    // Different model -> 409
    expect((await fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${proxy.key}` },
      body: JSON.stringify({ model: "other-model" }),
    })).status).toBe(409);

    // Conflicting potluck_model_sha256 -> 409
    expect((await fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${proxy.key}` },
      body: JSON.stringify({ model, potluck_model_sha256: "b".repeat(64) }),
    })).status).toBe(409);

    // Unsupported path -> 404
    expect((await fetch(`${proxy.origin}/v1/images`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${proxy.key}` },
      body: JSON.stringify({ model }),
    })).status).toBe(404);

    // Malformed JSON -> 400
    expect((await fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${proxy.key}` },
      body: "{bad-json",
    })).status).toBe(400);

    // Oversized body (> 8 MiB) -> 413
    expect((await fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${proxy.key}` },
      body: JSON.stringify({ model, input: "x".repeat(8 * 1024 * 1024 + 128) }),
    })).status).toBe(413);

    // None of the rejected requests ever hit upstream.
    expect(mock.calls).toHaveLength(0);

    // Upstream failing to echo x-potluck-model-lock -> 502
    const unacked = await startProxy(protocol, { acknowledgeLock: false });
    const unackedUrl = protocol === "anthropic" ? `${unacked.proxy.origin}/v1/messages` : `${unacked.proxy.baseURL}/responses`;
    const lockFail = await fetch(unackedUrl, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${unacked.proxy.key}` },
      body: JSON.stringify({ model, messages: [{ role: "user", content: "hi" }] }),
    });
    expect(lockFail.status).toBe(502);
    expect(unacked.proxy.requestRejected).toBe(true);

    // Upstream returning mismatched SHA-256 -> 502
    const wrongSha = await startProxy(protocol, { acknowledgeLock: true, lockSha: "c".repeat(64) });
    const wrongShaUrl = protocol === "anthropic" ? `${wrongSha.proxy.origin}/v1/messages` : `${wrongSha.proxy.baseURL}/responses`;
    const shaFail = await fetch(wrongShaUrl, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${wrongSha.proxy.key}` },
      body: JSON.stringify({ model, messages: [{ role: "user", content: "hi" }] }),
    });
    expect(shaFail.status).toBe(502);
  });
});

describe.skipIf(process.platform === "win32")("potluck launch claude & codex end-to-end", () => {
  it.each(["local", "mine"])("launches claude with /v1/messages, %s scope, model lock, and hidden master key", async scope => {
    const mock = await startMockGateway();
    const res = await runCli(
      ["launch", "claude", "--scope", scope, "--message", promptText],
      mock.baseURL,
      { POTLUCK_CLAUDE_BIN: claudeBin },
    );
    expect(res.code, res.stderr).toBe(0);
    expect(mock.calls).toHaveLength(1);
    expect(mock.calls[0].url).toBe("/v1/messages");
    expect(mock.calls[0].headers["x-potluck-scope"]).toBe(scope);
    expect(mock.calls[0].body).toMatchObject({ model, potluck_model_sha256: digest });

    const cap = JSON.parse(await readFile(capturePath, "utf8"));
    expect(cap.status).toBe(200);
    expect(cap.argv).toEqual(["--model", model, "-p", "--", promptText]);
    expect(cap.env.ANTHROPIC_BASE_URL).toMatch(/^http:\/\/127\.0\.0\.1:\d+$/);
    expect(cap.env.ANTHROPIC_MODEL).toBe(model);
    expect(cap.env.ANTHROPIC_DEFAULT_SONNET_MODEL).toBe(model);
    expect(cap.env.ANTHROPIC_DEFAULT_HAIKU_MODEL).toBe(model);
    expect(cap.env.ANTHROPIC_DEFAULT_OPUS_MODEL).toBe(model);
    expect(cap.env.CLAUDE_CODE_SUBAGENT_MODEL).toBe(model);
    expect(cap.env.CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC).toBe("1");
    expect(Object.keys(cap.env).some(k => k.startsWith("POTLUCK_"))).toBe(false);
    expect(JSON.stringify(cap)).not.toContain(masterSecret);
    expect(res.stdout + res.stderr).not.toContain(masterSecret);
  });

  it.each(["local", "mine"])("launches codex with /v1/responses, %s scope, temp catalog cleanup, and hidden master key", async scope => {
    const mock = await startMockGateway({ contextWindow: 32768 });
    const res = await runCli(
      ["launch", "codex", "--scope", scope, "--message", promptText],
      mock.baseURL,
      { POTLUCK_CODEX_BIN: codexBin },
    );
    expect(res.code, res.stderr).toBe(0);
    expect(mock.calls).toHaveLength(1);
    expect(mock.calls[0].url).toBe("/v1/responses");
    expect(mock.calls[0].headers["x-potluck-scope"]).toBe(scope);
    expect(mock.calls[0].body).toMatchObject({ model, potluck_model_sha256: digest, input: promptText });

    const cap = JSON.parse(await readFile(capturePath, "utf8"));
    expect(cap.status).toBe(200);
    expect(cap.catalogMode).toBe(0o600);
    expect(cap.catalog.models[0]).toMatchObject({
      slug: model,
      context_window: 32768,
      apply_patch_tool_type: "freeform",
      prefer_websockets: false,
    });
    expect(cap.overrides["model_providers.potluck.wire_api"]).toBe('"responses"');
    expect(cap.overrides["model_providers.potluck.env_key"]).toBe('"POTLUCK_LAUNCH_KEY"');
    expect(cap.overrides["prefer_websockets"]).toBe("false");
    expect(cap.argv.slice(-3)).toEqual(["exec", "--", promptText]);
    expect(Object.keys(cap.env)).toEqual(["POTLUCK_LAUNCH_KEY"]);
    expect(cap.env.POTLUCK_LAUNCH_KEY).not.toBe(masterSecret);
    expect(JSON.stringify(cap)).not.toContain(masterSecret);
    expect(res.stdout + res.stderr).not.toContain(masterSecret);
    // Temp catalog directory must be removed after exit.
    await expect(stat(cap.catalogPath)).rejects.toMatchObject({ code: "ENOENT" });
    await expect(stat(dirname(cap.catalogPath))).rejects.toMatchObject({ code: "ENOENT" });
  });

  it.each(["claude", "codex"] as const)("should-fail when upstream does not acknowledge project lock for %s", async agent => {
    const mock = await startMockGateway({ acknowledgeLock: false });
    const binEnv = agent === "claude" ? { POTLUCK_CLAUDE_BIN: claudeBin } : { POTLUCK_CODEX_BIN: codexBin };
    const res = await runCli(["launch", agent, "--scope", "local", "--message", promptText], mock.baseURL, binEnv);
    expect(res.code).toBe(1);
    const cap = JSON.parse(await readFile(capturePath, "utf8"));
    expect(cap.status).toBe(502);
  });

  it.each([
    ["claude", "POTLUCK_CLAUDE_BIN"],
    ["codex", "POTLUCK_CODEX_BIN"],
  ] as const)("should-fail with UsageError on relative %s binary override and RuntimeError on missing binary", async (agent, envKey) => {
    const mock = await startMockGateway();
    const rel = await runCli(["launch", agent, "--message", "hi"], mock.baseURL, { [envKey]: "relative/bin" });
    expect(rel.code).toBe(2);
    expect(rel.stderr).toContain("absolute executable path");

    const missing = await runCli(["launch", agent, "--message", "hi"], mock.baseURL, { [envKey]: "/nonexistent/potluck-missing-bin" });
    expect(missing.code).toBe(1);
    expect(missing.stderr).toContain("Could not start");
  });
});

describe("CLI args and Codex catalog builder", () => {
  it("accepts claude and codex launch targets and rejects invalid scopes or flags", () => {
    expect(parseArgs(["launch", "claude", "--model", "m", "--scope", "mine", "--message", "hi"])).toMatchObject({
      command: "launch",
      action: "claude",
      model: "m",
      scope: "mine",
      message: "hi",
    });
    expect(parseArgs(["launch", "codex", "--scope", "local", "--message", "hi"])).toMatchObject({
      command: "launch",
      action: "codex",
      scope: "local",
      message: "hi",
    });
    for (const invalid of [
      ["launch", "claude", "--scope", "pool"],
      ["launch", "codex", "--scope", "circle"],
      ["launch", "claude", "--json"],
      ["launch", "codex", "--yes"],
      ["launch", "unknown"],
    ]) {
      expect(() => parseArgs(invalid)).toThrow();
    }
  });

  it("builds a valid freeform Codex model catalog entry", () => {
    const catalog = buildCodexCatalog("qwen3-8b-q4", 16384) as { models: Array<Record<string, unknown>> };
    expect(catalog.models).toHaveLength(1);
    expect(catalog.models[0]).toMatchObject({
      slug: "qwen3-8b-q4",
      context_window: 16384,
      apply_patch_tool_type: "freeform",
      prefer_websockets: false,
    });
  });
});
