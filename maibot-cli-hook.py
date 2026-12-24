#!/usr/bin/env python3
"""将 Codex CLI 与 Claude Code Hook 事件转发给麦麦监工，并始终返回空 JSON 对象。"""

from pathlib import Path
from typing import Any, Dict, Optional

import hashlib
import json
import os
import signal
import socket
import stat
import sys
import time

BRIDGE_DIR = "maibot-agent-watch"
FAIL_OPEN_TIMEOUT_SECONDS = 0.1
PROTOCOL_VERSION = 3
MAX_INPUT_BYTES = 64 * 1024
MAX_FRAME_BYTES = 16 * 1024
MAX_ENDPOINT_BYTES = 4096
_ASK_TOOLS = {"ask", "ask_question", "ask_user", "ask_user_question", "askuserquestion", "request_user_input", "request_user_input_async"}
_APPROVAL_TOOLS = {"request_permission", "request_permissions"}
_NOTIFICATIONS = {"permission_prompt": "approval", "idle_prompt": "ask", "elicitation_dialog": "ask"}
_COMPLETED = {"", "completed", "done", "end_turn", "no_tool_call", "stop", "stop_sequence", "success"}
_CANCELLED = {"cancel", "cancelled", "canceled", "interrupt", "interrupted", "user_cancelled", "user_canceled", "user_interrupt", "user_interrupted"}
_ERRORS = {"error", "failed", "failure", "api_error", "tool_error", "model_error"}


class _DeadlineExpired(BaseException):
    """在期限结束时退出整条 Hook 转发链路。"""


def _expire(_signum: int, _frame: Any) -> None:
    raise _DeadlineExpired


def _text(value: Any, limit: int = 2000) -> str:
    if not isinstance(value, str):
        return ""
    # JSON 可携带孤立代理码位，替换后才可编码为 UTF-8 帧。
    return value.strip()[:limit].encode("utf-8", "replace").decode("utf-8")


def _private_directory(path: Path) -> bool:
    try:
        info = path.lstat()
        return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700
    except OSError:
        return False


def discover_socket() -> str:
    override = os.environ.get("MAIBOT_AGENT_WATCH_SOCKET") or os.environ.get("MAIBOT_OMP_SOCKET")
    if override:
        return override
    state = Path.home() / ".local" / "state" / BRIDGE_DIR
    if _private_directory(state):
        try:
            fd = os.open(state / "endpoint.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o600:
                    raw = stream.read(MAX_ENDPOINT_BYTES + 1)
                    if len(raw) <= MAX_ENDPOINT_BYTES:
                        endpoint = json.loads(raw)
                        path = endpoint.get("socketPath") if isinstance(endpoint, dict) else None
                        if isinstance(path, str) and os.path.isabs(path) and "\0" not in path:
                            return path
        except (OSError, ValueError, RecursionError):
            pass
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", ""))
    if runtime.is_absolute() and _private_directory(runtime) and _private_directory(runtime / BRIDGE_DIR):
        return str(runtime / BRIDGE_DIR / "bridge.sock")
    return str(state / "bridge.sock")


def _tool_summary(tool: str, tool_input: Any) -> str:
    if isinstance(tool_input, dict):
        questions = tool_input.get("questions")
        if isinstance(questions, list):
            texts = [_text(item.get("question"), 300) for item in questions[:5] if isinstance(item, dict)]
            if any(texts):
                return "\n".join(filter(None, texts))
        for field in ("question", "justification", "description", "reason", "command", "cmd"):
            text = _text(tool_input.get(field), 500)
            if text:
                return f"{tool} · {text}"
    return tool


def _tool_event(payload: Dict[str, Any], event: str) -> Optional[Dict[str, Any]]:
    tool = _text(payload.get("tool_name"), 200)
    if not tool:
        return None
    name = tool.rsplit(".", 1)[-1].lower()
    kind = "ask" if name in _ASK_TOOLS else "approval"
    if event == "PreToolUse" and name not in _ASK_TOOLS and name not in _APPROVAL_TOOLS:
        return None
    tool_input = payload.get("tool_input")
    # 当前 Codex / Claude 的 PermissionRequest 可以省略调用 ID。
    # 摘要只用于本地配对，不把完整工具参数写入 IPC。
    encoded = json.dumps([tool, tool_input], ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    fallback = "input:" + hashlib.sha256(encoded.encode("ascii")).hexdigest()
    identifiers = (_text(payload.get(key), 200) for key in ("tool_use_id", "call_id", "request_id", "id"))
    block_id = next(filter(None, identifiers), fallback)
    if event in {"PostToolUse", "PostToolUseFailure"}:
        return {"type": f"{kind}_end", "blockId": block_id, "blockFallbackId": fallback}
    return {"type": f"{kind}_start", "blockId": block_id, "blockFallbackId": fallback, "content": _tool_summary(tool, tool_input)}


def _terminal(payload: Dict[str, Any], event: str) -> Dict[str, Any]:
    error_value = payload.get("error")
    if isinstance(error_value, dict):
        error_value = next((error_value[key] for key in ("message", "detail", "type", "code") if _text(error_value.get(key))), "")
    error = _text(error_value, 500)
    details = _text(payload.get("error_details"), 1000)
    reason = _text(payload.get("stop_reason"), 100).lower().replace("-", "_").replace(" ", "_")
    if event == "Interrupt" or reason in _CANCELLED:
        status = "cancelled"
    elif event == "StopFailure" or error or details or reason in _ERRORS:
        status = "error"
    else:
        status = "completed" if reason in _COMPLETED else "aborted"
    content = _text(payload.get("last_assistant_message"), 1000 if status == "error" else 4000)
    return {
        "type": "agent_end",
        "status": status,
        "content": content or reason,
        "errors": [text for text in (error or (reason if status == "error" else ""), details) if text],
    }


def build_frame(source: str, payload: Dict[str, Any], event_seq: Optional[int] = None) -> Optional[Dict[str, Any]]:
    session_id = _text(payload.get("session_id"), 200)
    if source not in {"codex", "claude"} or not session_id:
        return None
    event = _text(payload.get("hook_event_name"), 40)
    if event == "SessionStart":
        fields = {"type": "session_start", "sessionStartReason": _text(payload.get("source"), 40)}
    elif event == "SessionEnd":
        fields = {"type": "session_shutdown"}
    elif event == "UserPromptSubmit":
        fields = {"type": "agent_start", "userPrompt": _text(payload.get("prompt"), 1000)}
    elif event in {"PreToolUse", "PostToolUse", "PostToolUseFailure", "PermissionRequest"}:
        fields = _tool_event(payload, event)
    elif event == "Stop" or (event, source) in {("Interrupt", "codex"), ("StopFailure", "claude")}:
        fields = _terminal(payload, event)
    elif event == "Notification" and source == "claude":
        notification = _text(payload.get("notification_type"), 40)
        kind = _NOTIFICATIONS.get(notification)
        if kind is None:
            return None
        fields = {
            "type": f"{kind}_start",
            "blockId": _text(payload.get("request_id"), 200) or f"notification:{notification}",
            "notificationType": notification,
            "content": _text(payload.get("message"), 1500) or _text(payload.get("title"), 500),
        }
    else:
        return None
    if fields is None:
        return None
    return {
        **fields,
        "source": source,
        "sessionId": session_id,
        "instanceId": session_id,
        "eventSeq": event_seq if event_seq is not None else time.monotonic_ns(),
        "turnId": _text(payload.get("turn_id"), 200),
        "cwd": _text(payload.get("cwd"), 1000),
        "protocolVersion": PROTOCOL_VERSION,
    }


def send_frame(frame: Dict[str, Any], deadline: float) -> None:
    data = (json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    if len(data) > MAX_FRAME_BYTES:
        return
    path = discover_socket()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        sock.settimeout(remaining)
        sock.connect(path)
        remaining = deadline - time.monotonic()
        if remaining > 0:
            sock.settimeout(remaining)
            sock.sendall(data)


def main() -> int:
    started = time.monotonic_ns()
    deadline = started / 1_000_000_000 + FAIL_OPEN_TIMEOUT_SECONDS
    try:
        signal.signal(signal.SIGALRM, _expire)
        signal.setitimer(signal.ITIMER_REAL, max(deadline - time.monotonic(), 0.000001))
        args = sys.argv[1:]
        if len(args) == 2 and args[0] == "--source" and args[1] in {"codex", "claude"}:
            raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
            if raw and len(raw) <= MAX_INPUT_BYTES:
                payload = json.loads(raw)
                if isinstance(payload, dict):
                    frame = build_frame(args[1], payload, started)
                    if frame is not None:
                        send_frame(frame, deadline)
    except (Exception, _DeadlineExpired):
        pass
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    try:
        os.write(sys.stdout.fileno(), b"{}\n")
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
