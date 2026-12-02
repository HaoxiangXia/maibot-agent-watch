#!/usr/bin/env python3
"""将 AGY Hook 事件转发给麦麦监工，并始终返回空 JSON 对象。"""

from pathlib import Path
from typing import Any, Dict, Optional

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
_STOP_STATUSES = {"NO_TOOL_CALL": "completed", "ERROR": "error", "USER_CANCELED": "cancelled"}


class _DeadlineExpired(BaseException):
    """在期限结束时退出整条 Hook 转发链路。"""


def _expire(_signum: int, _frame: Any) -> None:
    raise _DeadlineExpired


def _text(value: Any, limit: int = 2000) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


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


def build_frame(payload: Dict[str, Any], event_seq: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """根据 AGY 文档的 Hook 字段构建桥接帧。"""
    session_id = _text(payload.get("conversationId"), 200)
    if not session_id or os.environ.get("MAIBOT_AGY_INTERNAL") == "1":
        return None
    event = payload.get("hookEventName")
    common = {
        "source": "agy",
        "sessionId": session_id,
        "instanceId": session_id,
        "eventSeq": event_seq if event_seq is not None else time.monotonic_ns(),
        "cwd": _text(payload.get("cwd"), 1000),
        "protocolVersion": PROTOCOL_VERSION,
    }

    if event == "SessionStart":
        return {**common, "type": "session_start"}
    if event == "PreInvocation":
        initial_steps = payload.get("initialNumSteps")
        return {**common, "type": "agent_start", "initialSteps": initial_steps if type(initial_steps) is int else None}
    if event == "PreToolUse" or event == "PostToolUse":
        tool = payload.get("toolCall")
        if not isinstance(tool, dict) or tool.get("name") != "ask_question":
            return None
        block_id = _text(tool.get("id"), 200)
        if not block_id:
            return None
        if event == "PostToolUse":
            return {**common, "type": "ask_end", "blockId": block_id}
        args = tool.get("args")
        questions = args.get("questions") if isinstance(args, dict) else None
        texts = [_text(item.get("question"), 400) for item in questions[:5] if isinstance(item, dict)] if isinstance(questions, list) else []
        return {**common, "type": "ask_start", "blockId": block_id, "content": "\n".join(filter(None, texts))}
    if event == "Stop":
        reason = _text(payload.get("terminationReason"), 100)
        error = _text(payload.get("error"))
        return {
            **common,
            "type": "agent_end",
            "status": _STOP_STATUSES.get(reason, "aborted"),
            "errors": [error] if error else [],
            "willContinue": payload.get("fullyIdle") is False,
            "userPrompt": _text(payload.get("lastUserInput"), 25),
            "sessionPath": _text(payload.get("transcriptPath"), 1000),
        }
    return None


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
        raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        if raw and len(raw) <= MAX_INPUT_BYTES:
            payload = json.loads(raw)
            if isinstance(payload, dict):
                frame = build_frame(payload, started)
                if frame is not None:
                    send_frame(frame, deadline)
    except (Exception, _DeadlineExpired):
        pass
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    try:
        sys.stdout.write("{}\n")
        sys.stdout.flush()
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
