import { describe, expect, it } from "vitest";
import { parseArgs, UsageError } from "../src/args.js";
import { formatPeersList, formatStartBanner } from "../src/pair.js";
import { renderSplitTop, type SplitTopSnapshot } from "../src/split-top.js";

describe("potluck pair CLI argument parsing", () => {
  it("parses start, join (auto-discover and explicit host), list, remove, and cancel", () => {
    expect(parseArgs(["pair"])).toMatchObject({ command: "pair", action: "start" });
    expect(parseArgs(["pair", "--name", "studio", "--no-wait", "--json"])).toMatchObject({
      command: "pair",
      action: "start",
      name: "studio",
      wait: false,
      json: true,
    });
    const autoJoin = parseArgs(["pair", "482-917"]);
    expect(autoJoin).toMatchObject({
      command: "pair",
      action: "join",
      pin: "482-917",
    });
    expect(autoJoin.target).toBeUndefined();
    expect(parseArgs(["pair", "482917"])).toMatchObject({
      command: "pair",
      action: "join",
      pin: "482917",
    });
    expect(parseArgs(["pair", "192.168.1.42", "482-917"])).toMatchObject({
      command: "pair",
      action: "join",
      target: "192.168.1.42",
      pin: "482-917",
    });
    expect(parseArgs(["pair", "192.168.1.42:8321", "482917"])).toMatchObject({
      command: "pair",
      action: "join",
      target: "192.168.1.42:8321",
      pin: "482917",
    });
    expect(parseArgs(["pair", "list", "--json"])).toMatchObject({
      command: "pair",
      action: "list",
      json: true,
    });
    expect(parseArgs(["pair", "remove", "studio-mac"])).toMatchObject({
      command: "pair",
      action: "remove",
      target: "studio-mac",
    });
    expect(parseArgs(["pair", "unpair", "192.168.1.42"])).toMatchObject({
      command: "pair",
      action: "remove",
      target: "192.168.1.42",
    });
    expect(parseArgs(["pair", "cancel"])).toMatchObject({
      command: "pair",
      action: "cancel",
    });
  });

  it("rejects malformed pins and missing remove target", () => {
    expect(() => parseArgs(["pair", "12345"])).toThrow(UsageError);
    expect(() => parseArgs(["pair", "192.168.1.42", "abcdef"])).toThrow(UsageError);
    expect(() => parseArgs(["pair", "remove"])).toThrow(UsageError);
    expect(() => parseArgs(["pair", "192.168.1.42", "482-917", "extra"])).toThrow(UsageError);
  });
});

describe("potluck pair output formatting and split top LAN display", () => {
  it("renders a clear no-account start banner with auto-discover and explicit host commands", () => {
    const text = formatStartBanner({
      active: true,
      sessionId: "0123456789abcdef",
      pin: "482917",
      formattedPin: "482-917",
      nodeName: "linux-rtx",
      port: 8321,
      addresses: ["192.168.1.42"],
      expiresInSeconds: 300,
    });
    expect(text).toContain("no account required");
    expect(text).toContain("potluck pair 482-917");
    expect(text).toContain("potluck pair 192.168.1.42 482-917");
  });

  it("formats paired LAN peers list and empty state cleanly", () => {
    expect(formatPeersList([])).toContain("potluck pair <pin>");
    const list = formatPeersList([
      {
        peerId: "abcdef0123456789",
        nodeName: "worker-mac",
        host: "192.168.1.50",
        port: 8321,
        transport: "lan",
        pairedAt: 1764530000,
      },
    ]);
    expect(list).toContain("worker-mac");
    expect(list).toContain("192.168.1.50:8321");
    expect(list).toContain("abcdef0123456789");
  });

  it("shows direct LAN transport and zero-account pair hint in potluck split top", () => {
    const emptySnapshot: SplitTopSnapshot = {
      timestamp: "2026-11-30T19:00:00Z",
      local: { hostName: "macbook", state: "idle", engine: { available: true, backend: "metal" } },
      workers: { readyCount: 0, workers: [] },
    };
    expect(renderSplitTop(emptySnapshot, { color: false })).toContain("run potluck pair");

    const lanSnapshot: SplitTopSnapshot = {
      timestamp: "2026-11-30T19:00:00Z",
      local: { hostName: "macbook", state: "idle", engine: { available: true, backend: "metal" } },
      workers: {
        readyCount: 1,
        workers: [
          {
            name: "rtx-box",
            meshIp: "192.168.1.42",
            port: 8321,
            transport: "lan",
            responding: true,
            available: true,
            compatible: true,
            backend: "cuda",
            rttMs: 1.4,
            linkType: "wired",
            freeMemoryBytes: 11 * 1024 ** 3,
            totalMemoryBytes: 12 * 1024 ** 3,
          },
        ],
      },
    };
    const rendered = renderSplitTop(lanSnapshot, { color: false });
    expect(rendered).toContain("rtx-box");
    expect(rendered).toContain("lan · 1.4ms");
  });
});
