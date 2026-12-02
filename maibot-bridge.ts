// 将外部 OMP 会话事件转发给麦麦监工。

import { randomUUID } from "node:crypto";
import { constants } from "node:fs";
import { lstat, open } from "node:fs/promises";
import net from "node:net";
import { homedir } from "node:os";
import { isAbsolute, join } from "node:path";

export const BRIDGE_PROTOCOL_VERSION = 3;
const BRIDGE_DIR = "maibot-agent-watch";
const TIMEOUT_MS = 50;
const MAX_FRAME_BYTES = 16 * 1024;
const MAX_ENDPOINT_BYTES = 4096;
const SILENT_ABORT_MARKER = "__omp.silent_abort__";
const USER_INTERRUPT_MESSAGE = "Interrupted by user";

interface ExtensionContext {
  cwd?: string;
  sessionManager?: { getSessionId(): string | undefined };
}

interface ExtensionEvent {
  message?: unknown;
  messages?: unknown[];
  willContinue?: boolean;
  toolName?: string;
  toolCallId?: string;
  input?: { questions?: { question?: string }[] };
  reason?: string;
}

interface ExtensionAPI {
  on(event: string, handler: (event: ExtensionEvent, context: ExtensionContext) => Promise<void> | void): void;
}

interface Message {
  role?: string;
  content?: unknown;
  stopReason?: string;
  errorMessage?: string;
  errorStatus?: number | string;
  timestamp?: number;
}

interface Session {
  sessionId: string;
  cwd?: string;
}

interface Run {
  startedAt: number;
  turnSeq: number;
  assistant?: Message;
  userPrompt?: string;
}

function clean(value: unknown, limit: number): string {
  return typeof value === "string" ? value.trim().slice(0, limit) : "";
}

function contentText(content: unknown, limit: number): string {
  if (!Array.isArray(content)) return clean(content, limit);
  const parts = [];
  let remaining = limit;
  for (const part of content) {
    if (part?.type !== "text") continue;
    const text = clean(part.text, remaining);
    if (!text) continue;
    parts.push(text);
    remaining -= text.length + 1;
    if (remaining <= 0) break;
  }
  return parts.join("\n");
}

async function privateDirectory(path: string): Promise<boolean> {
  try {
    const info = await lstat(path);
    return info.isDirectory() && info.uid === process.getuid?.() && (info.mode & 0o7777) === 0o700;
  } catch {
    return false;
  }
}

async function discoverSocket(): Promise<string> {
  const override = process.env.MAIBOT_AGENT_WATCH_SOCKET || process.env.MAIBOT_OMP_SOCKET;
  if (override) return override;
  const state = join(process.env.HOME || homedir(), ".local", "state", BRIDGE_DIR);
  if (await privateDirectory(state)) {
    try {
      const endpoint = await open(join(state, "endpoint.json"), constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
      try {
        const info = await endpoint.stat();
        if (info.isFile() && info.uid === process.getuid?.() && (info.mode & 0o7777) === 0o600 && info.size <= MAX_ENDPOINT_BYTES) {
          const data = Buffer.alloc(MAX_ENDPOINT_BYTES + 1);
          const { bytesRead } = await endpoint.read(data, 0, data.length, 0);
          if (bytesRead <= MAX_ENDPOINT_BYTES) {
            const path = JSON.parse(data.toString("utf8", 0, bytesRead))?.socketPath;
            if (typeof path === "string" && isAbsolute(path) && !path.includes("\0")) return path;
          }
        }
      } finally {
        await endpoint.close();
      }
    } catch {
      // 无可用端点描述时尝试默认私有路径。
    }
  }
  const runtime = process.env.XDG_RUNTIME_DIR;
  if (runtime && isAbsolute(runtime) && await privateDirectory(runtime)) {
    const directory = join(runtime, BRIDGE_DIR);
    if (await privateDirectory(directory)) return join(directory, "bridge.sock");
  }
  return join(state, "bridge.sock");
}

export function sendEvent(payload: Record<string, unknown>): Promise<void> {
  return new Promise(resolve => {
    const deadline = performance.now() + TIMEOUT_MS;
    let socket: net.Socket | undefined;
    let finished = false;
    const finish = () => {
      if (finished) return;
      finished = true;
      clearTimeout(timer);
      socket?.destroy();
      resolve();
    };
    const timer = setTimeout(finish, TIMEOUT_MS);
    void (async () => {
      try {
        const frame = `${JSON.stringify({ ...payload, protocolVersion: BRIDGE_PROTOCOL_VERSION })}\n`;
        if (Buffer.byteLength(frame) > MAX_FRAME_BYTES) return finish();
        const path = await discoverSocket();
        if (finished || performance.now() >= deadline) return finish();
        socket = new net.Socket();
        socket.once("error", finish);
        socket.once("close", finish);
        socket.once("connect", () => {
          if (performance.now() >= deadline) return finish();
          try {
            socket?.end(frame, finish);
          } catch {
            finish();
          }
        });
        socket.connect(path);
      } catch {
        finish();
      }
    })();
  });
}

function message(value: unknown): Message | undefined {
  return value && typeof value === "object" ? value as Message : undefined;
}

function latestAssistant(messages: unknown[] | undefined): Message | undefined {
  if (!Array.isArray(messages)) return undefined;
  for (let index = messages.length - 1; index >= 0; index--) {
    const candidate = message(messages[index]);
    if (candidate?.role === "assistant") return candidate;
  }
}

function finalAssistant(run: Run, messages: unknown[] | undefined): Message | undefined {
  const tail = latestAssistant(messages);
  if (tail && typeof tail.timestamp === "number" && tail.timestamp >= run.startedAt &&
      (!run.assistant || typeof run.assistant.timestamp === "number" && tail.timestamp > run.assistant.timestamp) &&
      (tail.stopReason === "error" || tail.stopReason === "aborted")) {
    return tail;
  }
  return run.assistant;
}

function finalResult(assistant: Message | undefined): Record<string, unknown> {
  const reason = assistant?.stopReason;
  const error = clean(assistant?.errorMessage, 2000);
  const errorStatus = Number(assistant?.errorStatus);
  if (error === SILENT_ABORT_MARKER) return { status: "silent_abort" };
  if (error === USER_INTERRUPT_MESSAGE || reason === "cancelled" || reason === "canceled") return { status: "cancelled" };
  if (reason === "aborted") return { status: "aborted" };
  if (reason === "error" || error || errorStatus >= 400 && errorStatus <= 599) {
    const prefix = errorStatus >= 400 && errorStatus <= 599 ? `HTTP ${errorStatus} · ` : "";
    return { status: "error", errors: [`${prefix}${error || "OMP 未提供异常详情"}`] };
  }
  return { status: "completed", content: contentText(assistant?.content, 2000) };
}

export default function agentWatchBridge(pi: ExtensionAPI): void {
  if (process.env.MAIBOT_OMP_INTERNAL === "1") return;
  const instanceId = randomUUID();
  const instanceStartedAt = Math.floor((performance.timeOrigin + performance.now()) * 1000);
  let session: Session | undefined;
  let run: Run | undefined;
  let nextTurn = 0;
  let eventSeq = 0;

  function getSession(context: ExtensionContext): Session | undefined {
    try {
      const sessionId = clean(context.sessionManager?.getSessionId(), 200);
      if (sessionId) return { sessionId, cwd: clean(context.cwd, 1000) };
    } catch {
      return undefined;
    }
  }

  function emit(type: string, target: Session, turnSeq = 0, extra: Record<string, unknown> = {}): Promise<void> {
    return sendEvent({ ...target, ...extra, type, source: "omp", instanceId, instanceStartedAt, turnSeq, eventSeq: ++eventSeq });
  }

  pi.on("session_start", (_event, context) => {
    session = getSession(context);
    run = undefined;
    if (session) return emit("session_start", session);
  });

  pi.on("session_switch", async (_event, context) => {
    const previous = session;
    session = getSession(context);
    run = undefined;
    const closing = previous && emit("session_shutdown", previous);
    const opening = session && emit("session_start", session);
    await Promise.all([closing, opening]);
  });

  pi.on("session_shutdown", () => {
    const previous = session;
    session = undefined;
    run = undefined;
    if (previous) return emit("session_shutdown", previous);
  });

  pi.on("agent_start", (_event, context) => {
    session = getSession(context);
    run = { startedAt: Date.now(), turnSeq: ++nextTurn };
    if (session) return emit("agent_start", session, run.turnSeq);
  });

  function collect(event: ExtensionEvent): void {
    if (!run) return;
    const current = message(event.message);
    if (current?.role === "assistant") run.assistant = current;
    if (current?.role === "user") run.userPrompt = contentText(current.content, 25);
  }

  pi.on("message_end", collect);
  pi.on("turn_end", collect);

  function block(type: string, event: ExtensionEvent, content = ""): Promise<void> | undefined {
    const blockId = clean(event.toolCallId, 200);
    if (session && run && blockId) return emit(type, session, run.turnSeq, { blockId, content });
  }

  pi.on("tool_call", event => {
    if (event.toolName !== "ask") return;
    const questions = Array.isArray(event.input?.questions) ? event.input.questions : [];
    const text = questions.slice(0, 5).map(item => clean(item?.question, 400)).filter(Boolean).join("\n");
    return block("ask_start", event, text);
  });
  pi.on("tool_result", event => {
    if (event.toolName === "ask") return block("ask_end", event);
  });
  pi.on("tool_approval_requested", event => {
    const detail = [clean(event.toolName, 200), clean(event.reason, 1000)].filter(Boolean).join(" · ");
    return block("approval_start", event, detail);
  });
  pi.on("tool_approval_resolved", event => block("approval_end", event));

  pi.on("agent_end", event => {
    if (!session || !run) return;
    const settled = run;
    run = undefined;
    const result = finalResult(finalAssistant(settled, event.messages));
    return emit("agent_end", session, settled.turnSeq, {
      ...result,
      willContinue: event.willContinue === true,
      userPrompt: settled.userPrompt,
    });
  });
}
