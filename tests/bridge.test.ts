import { afterEach, beforeEach, expect, spyOn, test } from "bun:test";
import { EventEmitter } from "node:events";
import { chmod, mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import net from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";

import agentWatchBridge, { BRIDGE_PROTOCOL_VERSION, sendEvent } from "../maibot-bridge";

const envKeys = ["HOME", "XDG_RUNTIME_DIR", "MAIBOT_AGENT_WATCH_SOCKET", "MAIBOT_OMP_SOCKET", "MAIBOT_OMP_INTERNAL"];
type Frame = Record<string, any>;
type Handler = (event: Record<string, unknown>, context: object) => Promise<void> | void;

let directory: string;
let environment: Record<string, string | undefined>;
let servers: net.Server[];
const simulatedEndpoints = new Map<string, Frame[]>();
let restoreTransport: (() => void) | undefined;

beforeEach(async () => {
  environment = Object.fromEntries(envKeys.map(key => [key, process.env[key]]));
  directory = await mkdtemp(join(tmpdir(), "omp-bun-"));
  servers = [];
  process.env.HOME = directory;
  delete process.env.XDG_RUNTIME_DIR;
  delete process.env.MAIBOT_AGENT_WATCH_SOCKET;
  delete process.env.MAIBOT_OMP_SOCKET;
  delete process.env.MAIBOT_OMP_INTERNAL;
});

afterEach(async () => {
  restoreTransport?.();
  restoreTransport = undefined;
  simulatedEndpoints.clear();
  await Promise.all(servers.map(server => new Promise<void>(resolve => server.close(() => resolve()))));
  for (const key of envKeys) {
    if (environment[key] === undefined) delete process.env[key];
    else process.env[key] = environment[key];
  }
  await rm(directory, { recursive: true, force: true });
});

function simulateTransport(): void {
  const socketFactory = spyOn(net, "Socket").mockImplementation(function () {
    const events = new EventEmitter();
    let connected: Frame[] | undefined;
    return Object.assign(events, {
      connect(path: string) {
        connected = simulatedEndpoints.get(path);
        queueMicrotask(() => {
          if (connected) events.emit("connect");
          else events.emit("error", new Error("端点不可用"));
        });
      },
      end(data: string, done: () => void) {
        connected?.push(JSON.parse(data));
        queueMicrotask(done);
      },
      destroy() {},
    }) as unknown as net.Socket;
  });
  restoreTransport = () => socketFactory.mockRestore();
}

async function capture(path: string): Promise<Frame[]> {
  const frames: Frame[] = [];
  if (restoreTransport) {
    simulatedEndpoints.set(path, frames);
    return frames;
  }
  const server = net.createServer(socket => {
    let input = "";
    socket.setEncoding("utf8");
    socket.on("data", chunk => { input += chunk; });
    socket.on("end", () => { if (input) frames.push(JSON.parse(input)); });
    socket.on("error", () => {});
  });
  try {
    await new Promise<void>((resolve, reject) => {
      server.once("error", reject);
      server.listen(path, resolve);
    });
    servers.push(server);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "EPERM" || servers.length) throw error;
    simulateTransport();
    simulatedEndpoints.set(path, frames);
  }
  return frames;
}

async function waitFor(frames: Frame[], count: number): Promise<void> {
  const deadline = performance.now() + 1000;
  while (frames.length < count && performance.now() < deadline) await Bun.sleep(2);
  expect(frames).toHaveLength(count);
}

function runner() {
  const handlers = new Map<string, Handler>();
  let sessionId = "omp-test-session";
  const context = { cwd: "/private/project", sessionManager: { getSessionId: () => sessionId } };
  agentWatchBridge({ on: (event, handler) => { handlers.set(event, handler); } });
  return {
    handlers,
    emit: async (event: string, payload: Record<string, unknown> = {}) => handlers.get(event)?.(payload, context),
    switch: (id: string) => { sessionId = id; },
  };
}

function assistant(overrides: Record<string, unknown> = {}) {
  return { role: "assistant", stopReason: "stop", timestamp: Date.now(), content: [], ...overrides };
}

test("当前轮状态排除历史 429、保留继续标记和真实错误", async () => {
  const path = join(directory, "bridge.sock");
  const frames = await capture(path);
  process.env.MAIBOT_AGENT_WATCH_SOCKET = path;
  const omp = runner();
  const history = (await Bun.file(new URL("./fixtures/session_12_38.jsonl", import.meta.url)).text())
    .trim().split("\n").map(line => JSON.parse(line).message).filter(Boolean);

  await omp.emit("session_start");
  await omp.emit("agent_start");
  await omp.emit("message_end", { message: { role: "user", content: "查看状态" } });
  const error = assistant({ stopReason: "error", errorMessage: "rate limit", errorStatus: 429 });
  await omp.emit("message_end", { message: error });
  await omp.emit("agent_end", { messages: [...history, error], willContinue: true });

  await omp.emit("agent_start");
  const success = assistant({ content: [{ type: "text", text: "** Error: 文档中的示例" }] });
  await omp.emit("turn_end", { message: success });
  await omp.emit("agent_end", { messages: [...history, error, success] });
  await omp.emit("agent_start");
  await omp.emit("agent_end", { messages: history.slice(0, 3) });
  await waitFor(frames, 7);

  const settles = frames.filter(frame => frame.type === "agent_end");
  expect(settles.map(frame => frame.status)).toEqual(["error", "completed", "completed"]);
  expect(settles[0]).toMatchObject({ errors: ["HTTP 429 · rate limit"], willContinue: true, userPrompt: "查看状态" });
  expect(settles[1]).toMatchObject({ content: "** Error: 文档中的示例", willContinue: false });
  expect(settles[2].errors).toBeUndefined();
  expect(settles.map(frame => frame.turnSeq)).toEqual([1, 2, 3]);
  expect(frames.map(frame => frame.eventSeq)).toEqual([1, 2, 3, 4, 5, 6, 7]);
  expect(new Set(frames.map(frame => frame.instanceId)).size).toBe(1);
  expect(frames.every(frame => frame.protocolVersion === BRIDGE_PROTOCOL_VERSION && frame.source === "omp")).toBe(true);
});

test("使用本轮尾部的合成异常与已验证的中断标记", async () => {
  const path = join(directory, "bridge.sock");
  const frames = await capture(path);
  process.env.MAIBOT_AGENT_WATCH_SOCKET = path;
  const omp = runner();

  for (const [stopReason, errorMessage] of [
    ["error", "synthetic failure"],
    ["aborted", "Interrupted by user"],
    ["aborted", "__omp.silent_abort__"],
    ["aborted", "Request was aborted"],
  ]) {
    await omp.emit("agent_start");
    const observed = assistant({ stopReason: "toolUse", timestamp: Date.now() - 1 });
    if (stopReason === "aborted") await omp.emit("message_end", { message: observed });
    await omp.emit("agent_end", { messages: [observed, assistant({ stopReason, errorMessage })] });
  }
  await waitFor(frames, 8);
  const settles = frames.filter(frame => frame.type === "agent_end");
  expect(settles.map(frame => frame.status)).toEqual(["error", "cancelled", "silent_abort", "aborted"]);
  expect(settles[0].errors).toEqual(["synthetic failure"]);
});

test("ask 和工具审批各自按调用 ID 开始与解除，切换会话清理当前轮", async () => {
  const path = join(directory, "bridge.sock");
  const frames = await capture(path);
  process.env.MAIBOT_AGENT_WATCH_SOCKET = path;
  const omp = runner();
  await omp.emit("agent_start");
  const ask = { toolName: "ask", toolCallId: "ask-1", input: { questions: [{ question: "接下来怎么处理？" }] } };
  const approval = { toolName: "bash", toolCallId: "approval-1", reason: "需人工确认" };
  await omp.emit("tool_approval_requested", approval);
  await omp.emit("tool_call", ask);
  await omp.emit("tool_approval_resolved", { ...approval, approved: false });
  await omp.emit("tool_result", ask);
  omp.switch("another-session");
  await omp.emit("session_switch");
  await omp.emit("agent_end", { messages: [assistant({ stopReason: "error", errorMessage: "上轮迟到" })] });
  await omp.emit("agent_start");
  await omp.emit("session_shutdown");
  await omp.emit("tool_call", ask);
  await waitFor(frames, 9);

  const sorted = frames.slice().sort((left, right) => left.eventSeq - right.eventSeq);
  expect(sorted.map(frame => frame.type)).toEqual([
    "agent_start", "approval_start", "ask_start", "approval_end", "ask_end",
    "session_shutdown", "session_start", "agent_start", "session_shutdown",
  ]);
  expect(sorted[1]).toMatchObject({ blockId: "approval-1", content: "bash · 需人工确认", turnSeq: 1 });
  expect(sorted[2]).toMatchObject({ blockId: "ask-1", content: "接下来怎么处理？", turnSeq: 1 });
  expect(sorted[3].blockId).toBe("approval-1");
  expect(sorted[4].blockId).toBe("ask-1");
  expect(sorted[5].sessionId).toBe("omp-test-session");
  expect(sorted[7]).toMatchObject({ sessionId: "another-session", turnSeq: 2 });
});

test("端点优先级依次是新旧环境变量、私有端点描述与默认私有路径", async () => {
  const state = join(directory, ".local", "state", "maibot-agent-watch");
  await mkdir(state, { recursive: true, mode: 0o700 });
  await chmod(state, 0o700);
  const customPath = join(directory, "custom.sock");
  const envPath = join(directory, "env.sock");
  const legacyPath = join(directory, "legacy.sock");
  const custom = await capture(customPath);
  const override = await capture(envPath);
  const legacy = await capture(legacyPath);
  const defaults = await capture(join(state, "bridge.sock"));
  const endpoint = join(state, "endpoint.json");
  await writeFile(endpoint, JSON.stringify({ socketPath: customPath }), { mode: 0o600 });
  await sendEvent({ type: "custom" });
  process.env.MAIBOT_OMP_SOCKET = legacyPath;
  process.env.MAIBOT_AGENT_WATCH_SOCKET = envPath;
  await sendEvent({ type: "override" });
  delete process.env.MAIBOT_AGENT_WATCH_SOCKET;
  await sendEvent({ type: "legacy" });
  delete process.env.MAIBOT_OMP_SOCKET;
  await chmod(endpoint, 0o644);
  await sendEvent({ type: "defaults" });
  await waitFor(custom, 1);
  await waitFor(override, 1);
  await waitFor(legacy, 1);
  await waitFor(defaults, 1);
  expect([custom[0].type, override[0].type, legacy[0].type, defaults[0].type]).toEqual(["custom", "override", "legacy", "defaults"]);
});

test("限制帧大小并在端点不可用时放行终端", async () => {
  const path = join(directory, "bridge.sock");
  const frames = await capture(path);
  process.env.MAIBOT_AGENT_WATCH_SOCKET = path;
  await sendEvent({ type: "oversized", content: "字".repeat(7000) });
  await sendEvent({ type: "valid" });
  await waitFor(frames, 1);
  expect(frames[0].type).toBe("valid");
  process.env.MAIBOT_AGENT_WATCH_SOCKET = join(directory, "missing.sock");
  const started = performance.now();
  await sendEvent({ type: "unavailable" });
  expect(performance.now() - started).toBeLessThan(200);
  process.env.MAIBOT_OMP_INTERNAL = "1";
  expect(runner().handlers.size).toBe(0);
});
