"""AGY Hook 合约、端点选择、部署和通知回归测试。"""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator
from unittest.mock import AsyncMock

import asyncio
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time

import pytest

import plugin as monitor

HOOK_PATH = Path(__file__).resolve().parents[1] / "maibot-agy-hook.py"
_SPEC = spec_from_file_location("maibot_agy_hook", HOOK_PATH)
assert _SPEC is not None and _SPEC.loader is not None
hook = module_from_spec(_SPEC)
_SPEC.loader.exec_module(hook)


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="agy-test-") as directory:
        root = Path(directory)
        monkeypatch.setenv("HOME", str(root))
        monkeypatch.delenv("MAIBOT_AGENT_WATCH_SOCKET", raising=False)
        monkeypatch.delenv("MAIBOT_OMP_SOCKET", raising=False)
        monkeypatch.delenv("MAIBOT_AGY_INTERNAL", raising=False)
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
        yield root


def payload(event: str, **extra: Any) -> Dict[str, Any]:
    return {"hookEventName": event, "conversationId": "agy-conversation", "cwd": "/private/project", **extra}


@pytest.mark.parametrize(("reason", "status"), [
    ("NO_TOOL_CALL", "completed"), ("ERROR", "error"), ("USER_CANCELED", "cancelled"), ("MAX_INVOCATIONS", "aborted"),
])
def test_stop_uses_fully_idle_even_after_continuation(home: Path, reason: str, status: str) -> None:
    frame = hook.build_frame(payload("Stop", terminationReason=reason, fullyIdle=True, continuationActive=True), 22)
    assert frame["status"] == status
    assert frame["willContinue"] is False
    assert frame["source"] == "agy" and frame["protocolVersion"] == 3
    assert frame["eventSeq"] == 22 and frame["instanceId"] == "agy-conversation"
    assert hook.build_frame(payload("Stop", terminationReason=reason, fullyIdle=False))["willContinue"] is True


def test_preinvocation_and_question_use_documented_fields(home: Path) -> None:
    assert hook.build_frame(payload("SessionStart"))["type"] == "session_start"
    frame = hook.build_frame(payload("PreInvocation", invocationNum=3, initialNumSteps=10))
    assert frame["type"] == "agent_start" and frame["initialSteps"] == 10
    question = {"id": "toolu_01", "name": "ask_question", "args": {
        "Question": "忽略旧字段", "questions": [{"question": "继续吗？"}, {}, {"question": "选择哪项？"}],
    }}
    pre = hook.build_frame(payload("PreToolUse", toolCall=question))
    assert pre["type"] == "ask_start" and pre["blockId"] == "toolu_01"
    assert pre["content"] == "继续吗？\n选择哪项？"
    post = hook.build_frame(payload("PostToolUse", toolCall=question))
    assert post["type"] == "ask_end" and post["blockId"] == "toolu_01"
    assert hook.build_frame(payload("PreToolUse", toolCall={"name": "ask_question"})) is None
    assert hook.build_frame(payload("PreToolUse", toolCall={**question, "args": {"prompt": "忽略"}}))["content"] == ""
    assert hook.build_frame(payload("PreToolUse", toolCall={**question, "name": "other"})) is None


def test_endpoint_resolution_priority_and_permissions(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = home / "private-runtime"
    directory = runtime / hook.BRIDGE_DIR
    directory.mkdir(parents=True, mode=0o700)
    runtime.chmod(0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    assert hook.discover_socket() == str(directory / "bridge.sock")
    state = home / ".local/state" / hook.BRIDGE_DIR
    state.mkdir(parents=True, mode=0o700)
    endpoint = state / "endpoint.json"
    endpoint.write_text(json.dumps({"socketPath": "/tmp/custom-private/socket"}))
    assert hook.discover_socket() == str(directory / "bridge.sock")
    endpoint.chmod(0o600)
    assert hook.discover_socket() == "/tmp/custom-private/socket"
    monkeypatch.setenv("MAIBOT_OMP_SOCKET", "/tmp/legacy-override")
    assert hook.discover_socket() == "/tmp/legacy-override"
    monkeypatch.setenv("MAIBOT_AGENT_WATCH_SOCKET", "/tmp/current-override")
    assert hook.discover_socket() == "/tmp/current-override"
    monkeypatch.delenv("MAIBOT_AGENT_WATCH_SOCKET")
    monkeypatch.delenv("MAIBOT_OMP_SOCKET")
    endpoint.unlink()
    endpoint.symlink_to("/dev/zero")
    runtime.chmod(0o755)
    assert hook.discover_socket() == str(state / "bridge.sock")


@pytest.mark.parametrize("raw", [b"", b"{invalid}", b" " * (64 * 1024 + 1), b"{\"hookEventName\": []}"])
def test_bad_input_always_returns_empty_json(home: Path, raw: bytes) -> None:
    proc = subprocess.run([sys.executable, str(HOOK_PATH)], input=raw, capture_output=True, timeout=2)
    assert proc.returncode == 0 and proc.stdout == b"{}\n" and proc.stderr == b""


def test_open_stdin_is_cut_off_within_the_hook_budget(home: Path) -> None:
    started = time.monotonic()
    with subprocess.Popen([sys.executable, str(HOOK_PATH)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        proc.stdin.write(b'{"hookEventName":')
        proc.stdin.flush()
        assert proc.wait(timeout=0.9) == 0
        elapsed = time.monotonic() - started
        assert 0.07 <= elapsed < 0.9
        assert proc.stdout.read() == b"{}\n" and proc.stderr.read() == b""


def test_shared_deadline_covers_parsing_and_discovery(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from io import BytesIO

    stdin = SimpleNamespace(buffer=BytesIO(json.dumps(payload("SessionStart")).encode()))
    monkeypatch.setattr(sys, "stdin", stdin)
    original = hook.build_frame

    def slow_parse(*args: Any) -> Dict[str, Any]:
        time.sleep(0.065)
        return original(*args)

    def slow_discovery() -> str:
        time.sleep(0.075)
        raise AssertionError("统一截止时间应先触发")

    monkeypatch.setattr(hook, "build_frame", slow_parse)
    monkeypatch.setattr(hook, "discover_socket", slow_discovery)
    assert hook.main() == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("unix_socket_available")
async def test_real_hook_discovers_socket_and_tracks_interaction_and_stop(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    instance = monitor.create_plugin()
    instance._plugin_config_instance = monitor.AgentWatchConfig(notification={"notify_user_id": "123456"})
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(instance, "_safe_send_private_text", send)
    transcript = home / "transcript.jsonl"
    records = [
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "step_index": 2, "content": "历史回复"},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "step_index": 11, "content": "当前回复"},
    ]
    transcript.write_text("\n".join(map(json.dumps, records)) + "\n")

    async def emit(event: str, **extra: Any) -> None:
        child = await asyncio.create_subprocess_exec(
            sys.executable, str(HOOK_PATH), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(child.communicate(json.dumps(payload(event, **extra)).encode()), timeout=2)
        assert child.returncode == 0 and stdout == b"{}\n" and stderr == b""
        await asyncio.wait_for(instance._notices.join(), timeout=2)

    try:
        await instance.on_load()
        await emit("SessionStart")
        await emit("PreInvocation", initialNumSteps=10)
        state = instance._external_sessions[("agy", "agy-conversation")]
        assert state.phase == "working" and state.turn == 1
        await emit("PreInvocation", initialNumSteps=11)
        assert state.initial_steps == 10 and state.turn == 1
        tool = {"name": "ask_question", "id": "question", "args": {"questions": [{"question": "批准吗？"}]}}
        await emit("PreToolUse", toolCall=tool)
        assert "等待回答 · AGY" in send.await_args.args[0] and "批准吗？" in send.await_args.args[0]
        await emit("PostToolUse", toolCall=tool)
        assert not state.blocks[("ask", "question")][1]
        await emit("Stop", terminationReason="NO_TOOL_CALL", fullyIdle=False, continuationActive=True)
        assert state.phase == "working" and send.await_count == 1
        await emit("Stop", terminationReason="NO_TOOL_CALL", fullyIdle=True, continuationActive=True, transcriptPath=str(transcript))
        assert state.phase == "settled"
        assert "任务完成 · AGY" in send.await_args.args[0]
        assert "当前回复" in send.await_args.args[0] and "历史回复" not in send.await_args.args[0]
        await emit("PreInvocation", initialNumSteps=12)
        assert state.phase == "working" and state.turn == 2
        await emit("Stop", terminationReason="USER_CANCELED", fullyIdle=True)
        assert "任务已取消 · AGY" in send.await_args.args[0]
    finally:
        await instance.on_unload()


@pytest.mark.asyncio
async def test_disabled_does_not_deploy_and_enabled_merges_only_own_handlers(home: Path) -> None:
    instance = monitor.create_plugin()
    instance._plugin_config_instance = monitor.AgentWatchConfig(notification={"watch_external_sessions": False})
    root = home / ".gemini/config"
    root.mkdir(parents=True)
    hooks = root / "hooks.json"
    command = f"python3 {shlex.quote(str(root / 'hooks/maibot-agy-hook.py'))}"
    own = {"type": "command", "command": command, "timeout": 3}
    custom = {"type": "command", "command": "echo custom"}
    config = {
        "another-hook": {"enabled": False, "Stop": [custom]},
        "maibot-bridge": {
            "enabled": False, "Stop": [own, custom], "PreToolUse": [{"matcher": "ask_question", "hooks": [custom]}],
        },
    }
    original = json.dumps(config)
    hooks.write_text(original)
    try:
        await instance.on_load()
        assert instance._binding is None and hooks.read_text() == original
        assert not (home / ".omp").exists() and not (root / "hooks").exists()
        instance.effective_config.notification.watch_external_sessions = True
        instance.effective_config.notification.notify_user_id = "123456"
        await instance.on_config_update("self", {}, "enabled")
        merged = json.loads(hooks.read_text())
        assert merged["another-hook"] == config["another-hook"]
        assert merged["maibot-bridge"]["enabled"] is False
        assert merged["maibot-bridge"]["Stop"] == [own, custom]
        assert merged["maibot-bridge"]["PreInvocation"][0]["command"] == command
        assert merged["maibot-bridge"]["PreToolUse"][0]["hooks"][0] == custom
        assert merged["maibot-bridge"]["PreToolUse"][0]["hooks"][1]["command"] == command
        assert (home / ".omp/agent/extensions/maibot-bridge.ts").is_file()
        assert (root / "hooks/maibot-agy-hook.py").is_file()
        inode = hooks.stat().st_ino
        instance._deploy_agy_hook()
        assert hooks.stat().st_ino == inode
        assert not list(root.glob(".hooks.json.*"))
        instance.effective_config.notification.watch_external_sessions = False
        await instance.on_config_update("self", {}, "disabled")
        assert instance._binding is None and hooks.stat().st_ino == inode
    finally:
        await instance.on_unload()
