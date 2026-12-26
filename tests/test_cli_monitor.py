"""Codex CLI 与 Claude Code Hook 合约、部署、状态和私聊回归测试。"""

from importlib.util import module_from_spec, spec_from_file_location
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncio
import json
import shlex
import subprocess
import sys
import tempfile
import time

import pytest

import plugin as monitor

HOOK_PATH = Path(__file__).resolve().parents[1] / "maibot-cli-hook.py"
_SPEC = spec_from_file_location("maibot_cli_hook", HOOK_PATH)
assert _SPEC is not None and _SPEC.loader is not None
hook = module_from_spec(_SPEC)
_SPEC.loader.exec_module(hook)


@pytest.fixture
def home(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="aw-cli-") as directory:
        monkeypatch.setenv("HOME", directory)
        for name in ("MAIBOT_AGENT_WATCH_SOCKET", "MAIBOT_OMP_SOCKET", "XDG_RUNTIME_DIR"):
            monkeypatch.delenv(name, raising=False)
        yield Path(directory)


@pytest.fixture
def instance(home, monkeypatch):
    plugin = monitor.create_plugin()
    plugin._plugin_config_instance = monitor.AgentWatchConfig(notification={"notify_user_id": "123456"})
    binding = SimpleNamespace(path=home / "bridge.sock", is_serving=lambda: True, close=AsyncMock())
    monkeypatch.setattr(plugin, "_bind", AsyncMock(return_value=binding))
    monkeypatch.setattr(plugin, "_safe_send_private_text", AsyncMock(return_value=True))
    return plugin


def payload(event, **extra):
    return {
        "hook_event_name": event, "session_id": "shared-session", "cwd": "/private/work",
        "transcript_path": None, "permission_mode": "default", "model": "test-model", **extra,
    }


def emit(instance, source, sequence, event, **extra):
    frame = hook.build_frame(source, payload(event, **extra), sequence)
    assert frame is not None
    instance._process_frame(frame)


async def flush(instance):
    await asyncio.wait_for(instance._notices.join(), 2)


@pytest.mark.parametrize("source", ["codex", "claude"])
def test_session_and_prompt_use_documented_common_fields(source):
    start = hook.build_frame(source, payload("SessionStart", source="resume"), 32)
    assert start == {
        "type": "session_start", "sessionStartReason": "resume", "source": source,
        "sessionId": "shared-session", "instanceId": "shared-session", "eventSeq": 32,
        "turnId": "", "cwd": "/private/work", "protocolVersion": 3,
    }
    turn = {"turn_id": "turn-real"} if source == "codex" else {}
    prompt = hook.build_frame(source, payload("UserPromptSubmit", prompt="看看进度", **turn), 33)
    assert prompt["type"] == "agent_start" and prompt["userPrompt"] == "看看进度"
    assert prompt["turnId"] == turn.get("turn_id", "")
    assert hook.build_frame(source, payload("SessionEnd", reason="other"))["type"] == "session_shutdown"
    assert hook.build_frame(source, payload("SessionStart", session_id="")) is None


@pytest.mark.parametrize(("source", "tool"), [("codex", "functions.request_user_input"), ("claude", "AskUserQuestion")])
def test_ask_tool_pair_and_bounded_summary(source, tool):
    call = {"tool_name": tool, "tool_use_id": "tool-12", "tool_input": {"questions": [{"question": "继续吗？"}, {"question": "问" * 1200}]}}
    started = hook.build_frame(source, payload("PreToolUse", **call))
    ended = hook.build_frame(source, payload("PostToolUse", tool_response={"answer": "不应转发的答复"}, **call))
    assert started["type"] == "ask_start" and ended["type"] == "ask_end"
    assert started["blockId"] == ended["blockId"] == "tool-12"
    assert started["content"] == "继续吗？\n" + "问" * 300
    assert "content" not in ended and "tool_response" not in ended
    assert hook.build_frame(source, payload("PreToolUse", tool_name="Bash")) is None
    if source == "codex":
        permissions = hook.build_frame(source, payload("PreToolUse", tool_name="request_permissions", call_id="call-1"))
        assert permissions["type"] == "approval_start" and permissions["blockId"] == "call-1"


@pytest.mark.parametrize(("source", "event", "extra", "expected"), [
    ("codex", "Stop", {}, "completed"),
    ("codex", "Interrupt", {}, "cancelled"),
    ("codex", "Stop", {"error": {"message": "连接断开"}}, "error"),
    ("claude", "Stop", {"stop_reason": "end_turn"}, "completed"),
    ("claude", "Stop", {"stop_reason": "USER_CANCELED"}, "cancelled"),
    ("claude", "Stop", {"stop_reason": "max_tokens"}, "aborted"),
    ("claude", "StopFailure", {"error": "rate_limit", "error_details": "达到速率限制"}, "error"),
])
def test_terminal_ignores_stop_hook_active(source, event, extra, expected):
    data = payload(event, stop_hook_active=True, last_assistant_message="本轮 ** Error: 示例", **extra)
    frame = hook.build_frame(source, data)
    assert frame["type"] == "agent_end" and frame["status"] == expected
    assert frame["content"] == "本轮 ** Error: 示例"
    if event == "StopFailure":
        assert frame["errors"] == ["rate_limit", "达到速率限制"]
    if source == "codex" and expected == "error":
        assert frame["errors"] == ["连接断开"]


@pytest.mark.parametrize(("notification", "event"), [
    ("permission_prompt", "approval_start"), ("idle_prompt", "ask_start"), ("elicitation_dialog", "ask_start"),
])
def test_claude_notification_matchers(notification, event):
    frame = hook.build_frame("claude", payload("Notification", notification_type=notification, message="请确认"))
    assert frame["type"] == event and frame["blockId"] == f"notification:{notification}"
    assert frame["content"] == "请确认"
    assert hook.build_frame("claude", payload("Notification", notification_type="auth_success")) is None


def test_endpoint_resolution_and_socket_deadline(home, monkeypatch):
    runtime = home / "run"
    runtime.mkdir(mode=0o700)
    (runtime / hook.BRIDGE_DIR).mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    assert hook.discover_socket() == str(runtime / hook.BRIDGE_DIR / "bridge.sock")
    state = home / ".local/state" / hook.BRIDGE_DIR
    state.mkdir(parents=True, mode=0o700)
    endpoint = state / "endpoint.json"
    endpoint.write_text('{"socketPath":"/tmp/custom.sock"}')
    endpoint.chmod(0o600)
    assert hook.discover_socket() == "/tmp/custom.sock"
    monkeypatch.setenv("MAIBOT_OMP_SOCKET", "/tmp/old.sock")
    assert hook.discover_socket() == "/tmp/old.sock"
    monkeypatch.setenv("MAIBOT_AGENT_WATCH_SOCKET", "/tmp/current.sock")

    calls = []

    class Transport:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def settimeout(self, seconds):
            calls.append(seconds)

        def connect(self, path):
            calls.append(path)

        def sendall(self, frame):
            calls.append(json.loads(frame))

    monkeypatch.setattr(hook.socket, "socket", lambda *_: Transport())
    frame = hook.build_frame("codex", payload("SessionStart"))
    hook.send_frame(frame, time.monotonic() + hook.FAIL_OPEN_TIMEOUT_SECONDS)
    assert calls[1] == "/tmp/current.sock" and calls[3] == frame
    assert 0 < calls[2] <= calls[0] <= 0.1


@pytest.mark.parametrize("raw", [b"", b"{invalid}", b"{}", b" " * (64 * 1024 + 1), b'{"hook_event_name": []}'])
def test_bad_input_always_returns_empty_json(home, raw):
    result = subprocess.run([sys.executable, str(HOOK_PATH), "--source", "codex"], input=raw, capture_output=True, timeout=2)
    assert (result.returncode, result.stdout, result.stderr) == (0, b"{}\n", b"")


def test_open_stdin_is_cut_off_within_hook_budget(home):
    started = time.monotonic()
    command = [sys.executable, str(HOOK_PATH), "--source", "claude"]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        child.stdin.write(b'{"hook_event_name":')
        child.stdin.flush()
        assert child.wait(timeout=0.9) == 0
        assert 0.08 <= time.monotonic() - started < 0.9
        assert child.stdout.read() == b"{}\n" and child.stderr.read() == b""


@pytest.mark.parametrize("slow_phase", ["discover_socket", "connect", "sendall"])
def test_single_deadline_includes_parsing_discovery_connect_and_send(home, monkeypatch, capfd, slow_phase):
    monkeypatch.setattr(sys, "argv", [str(HOOK_PATH), "--source", "codex"])
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=BytesIO(json.dumps(payload("SessionStart")).encode())))
    visited = []
    build = hook.build_frame

    def parse(*args):
        time.sleep(0.055)
        return build(*args)

    def pause(phase):
        if phase == slow_phase:
            visited.append(phase)
            time.sleep(0.075)
            visited.append("budget exceeded")

    class Transport:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def settimeout(self, seconds):
            assert 0 < seconds < 0.06

        def connect(self, path):
            pause("connect")

        def sendall(self, frame):
            pause("sendall")

    def discover():
        pause("discover_socket")
        return "/tmp/isolated-test.sock"

    monkeypatch.setattr(hook, "build_frame", parse)
    monkeypatch.setattr(hook, "discover_socket", discover)
    monkeypatch.setattr(hook.socket, "socket", lambda *_: Transport())
    assert hook.main() == 0
    assert visited == [slow_phase]
    assert capfd.readouterr() == ("{}\n", "")


@pytest.mark.asyncio
@pytest.mark.parametrize(("source", "directory", "name"), [("codex", ".codex", "hooks.json"), ("claude", ".claude", "settings.json")])
async def test_cli_deployment_merges_and_keeps_user_settings(instance, home, source, directory, name):
    root = home / directory
    root.mkdir()
    path = root / name
    target = root / "hooks/maibot-cli-hook.py"
    command = f"python3 {shlex.quote(str(target))} --source {source}"
    custom = {"type": "command", "command": "echo custom", "timeout": 8, "statusMessage": "用户设置"}
    own = {"type": "command", "command": command, "timeout": 3, "enabled": False}
    original = {
        "permissions": {"deny": ["Bash"]}, "env": {"CUSTOM": "test"},
        "hooks": {"Stop": [{"hooks": [own, custom]}], "PreToolUse": [{"matcher": "Edit", "hooks": [custom]}], "CustomEvent": False},
    }
    path.write_text(json.dumps(original))
    old_inode = path.stat().st_ino
    try:
        await instance.on_load()
        merged = json.loads(path.read_text())
        assert path.stat().st_ino != old_inode
        assert merged["permissions"] == original["permissions"] and merged["env"] == original["env"]
        assert merged["hooks"]["Stop"] == original["hooks"]["Stop"]
        assert merged["hooks"]["PreToolUse"][0] == original["hooks"]["PreToolUse"][0]
        assert merged["hooks"]["CustomEvent"] is False
        assert target.read_text() == HOOK_PATH.read_text()
        for event in ("SessionStart", "SessionEnd", "UserPromptSubmit", "PreToolUse", "PostToolUse", "PermissionRequest"):
            assert merged["hooks"][event][-1]["hooks"] == [{"type": "command", "command": command, "timeout": 1}]
        if source == "claude":
            assert merged["hooks"]["PreToolUse"][1]["matcher"] == "AskUserQuestion"
            assert merged["hooks"]["PostToolUse"][0]["matcher"] == "AskUserQuestion"
            assert merged["hooks"]["Notification"][0]["matcher"] == "permission_prompt|idle_prompt|elicitation_dialog"
        else:
            assert merged["hooks"]["Interrupt"][0]["hooks"][0]["command"] == command
        inode = path.stat().st_ino
        getattr(instance, f"_deploy_{source}_hook")()
        assert path.stat().st_ino == inode
        assert not list(root.glob(f".{name}.*"))

        disabled = {**merged, "disableAllHooks": True} if source == "claude" else {**merged, "enabled": False}
        disabled["hooks"].pop("SessionStart")
        original_bytes = json.dumps(disabled).encode()
        path.write_bytes(original_bytes)
        getattr(instance, f"_deploy_{source}_hook")()
        assert path.read_bytes() == original_bytes
        path.write_text('{ "hooks": invalid }')
        getattr(instance, f"_deploy_{source}_hook")()
        assert path.read_text() == '{ "hooks": invalid }'
    finally:
        await instance.on_unload()


@pytest.mark.asyncio
async def test_independent_deployment_and_master_switch(instance, home):
    files = {
        "omp": home / ".omp/agent/extensions/maibot-bridge.ts",
        "agy": home / ".gemini/config/hooks/maibot-agy-hook.py",
        "codex": home / ".codex/hooks/maibot-cli-hook.py",
        "claude": home / ".claude/hooks/maibot-cli-hook.py",
    }
    config = instance.effective_config.notification
    config.watch_external_sessions = False
    try:
        await instance.on_load()
        assert not any(path.exists() for path in files.values())
        for source in files:
            setattr(config, f"watch_{source}", False)
        config.watch_external_sessions = True
        await instance.on_config_update("self", {}, "master-on")
        assert instance._binding is None
        assert not any(path.exists() for path in files.values())

        for source, path in files.items():
            assert not path.exists()
            setattr(config, f"watch_{source}", True)
            await instance.on_config_update("self", {}, source)
            assert path.exists()
        assert (home / ".codex/hooks.json").exists() and (home / ".claude/settings.json").exists()
        instance._bind.assert_awaited_once()

        path = home / ".claude/settings.json"
        custom = '{"model": "keep", "hooks": {}}'
        path.write_text(custom)
        config.watch_claude = False
        await instance.on_config_update("self", {}, "claude-off")
        assert path.read_text() == custom
        instance._bind.assert_awaited_once()
        config.watch_external_sessions = False
        await instance.on_config_update("self", {}, "master-off")
        assert instance._binding is None and instance._worker is None
        assert path.read_text() == custom
        assert all(f"{label} 关闭" in instance._status_text(False) for label in monitor._SOURCE_LABELS.values())
    finally:
        await instance.on_unload()


@pytest.mark.asyncio
async def test_four_sources_share_session_id_and_report_distinctly(instance):
    async def check_watch(private):
        _, result, intercepted = await instance.handle_watch(
            args="status", chat_type="private" if private else "group", user_id="123456" if private else ""
        )
        assert intercepted
        return result

    try:
        await instance.on_load()
        for source in ("omp", "agy"):
            instance._process_frame({
                "source": source, "type": "agent_start", "sessionId": "shared-session", "instanceId": source,
                "instanceStartedAt": 1, "eventSeq": 1, "turnSeq": 1, "protocolVersion": 3, "cwd": "/private/work",
            })
        emit(instance, "codex", 1, "UserPromptSubmit", prompt="检查进度", turn_id="codex-turn-1")
        emit(instance, "claude", 1, "UserPromptSubmit", prompt="检查进度")
        assert set(instance._external_sessions) == {(source, "shared-session") for source in monitor._SOURCE_LABELS}

        command = {"tool_name": "Bash", "tool_input": {"command": "printf hello"}, "turn_id": "codex-turn-1"}
        emit(instance, "codex", 2, "PermissionRequest", **command)
        question = {"tool_name": "AskUserQuestion", "tool_use_id": "ask-1", "tool_input": {"questions": [{"question": "继续吗？"}]}}
        emit(instance, "claude", 2, "PreToolUse", **question)
        await flush(instance)
        group = await check_watch(False)
        for label in monitor._SOURCE_LABELS.values():
            assert f"{label} 开启 · 1 个活跃会话" in group
        assert "Codex 开启 · 1 个活跃会话，1 个等待人工介入" in group
        assert "Claude Code 开启 · 1 个活跃会话，1 个等待人工介入" in group
        assert "shared-session" not in group and "/private/" not in group and "bridge.sock" not in group
        private = await check_watch(True)
        assert private.count("shared-session") == 4 and "/private/work" in private and "bridge.sock" in private

        emit(instance, "codex", 3, "PostToolUse", tool_use_id="call-1", **command)
        emit(instance, "claude", 3, "PostToolUseFailure", **question)
        assert (await check_watch(False)).count("0 个等待人工介入") == 4
        emit(instance, "codex", 4, "UserPromptSubmit", prompt="下一轮", turn_id="codex-turn-2")
        emit(instance, "codex", 5, "Stop", turn_id="codex-turn-1", last_assistant_message="过期终态")
        emit(instance, "codex", 6, "Stop", turn_id="codex-turn-2", stop_hook_active=True, last_assistant_message="本轮完成")
        emit(instance, "claude", 4, "Stop", stop_hook_active=True, last_assistant_message="本轮完成")
        emit(instance, "claude", 5, "Notification", notification_type="idle_prompt", message="仍在等待用户输入")
        await flush(instance)
        assert "Claude Code 开启 · 1 个活跃会话，1 个等待人工介入" in await check_watch(False)
        emit(instance, "claude", 6, "UserPromptSubmit", prompt="新轮次")
        assert "Claude Code 开启 · 1 个活跃会话，0 个等待人工介入" in await check_watch(False)
        emit(instance, "claude", 7, "SessionEnd", reason="other")
        await flush(instance)
        assert "Claude Code 开启 · 0 个活跃会话，0 个等待人工介入" in await check_watch(False)
        messages = [call.args[0] for call in instance._safe_send_private_text.await_args_list]
        assert any("等待工具审批 · Codex" in text and "printf hello" in text for text in messages)
        assert any("等待回答 · Claude Code" in text and "继续吗？" in text for text in messages)
        assert sum("任务完成" in text and "本轮完成" in text for text in messages) == 2
        assert not any("过期终态" in text for text in messages)
    finally:
        await instance.on_unload()


@pytest.mark.asyncio
async def test_hot_disable_cancels_inflight_and_drops_stale_notices(instance):
    sending, cancelled = asyncio.Event(), asyncio.Event()
    delivered = []

    async def send(text, user_id):
        if "在途提醒" in text:
            sending.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        delivered.append(text)
        return True

    instance._safe_send_private_text.side_effect = send
    config = instance.effective_config.notification
    try:
        await instance.on_load()
        emit(instance, "codex", 1, "Stop", last_assistant_message="在途提醒")
        await asyncio.wait_for(sending.wait(), 2)
        instance._process_frame({"source": "codex", "protocolVersion": 2, "type": "agent_end", "sessionId": "legacy"})
        emit(instance, "claude", 2, "Stop", last_assistant_message="其他来源")
        config.watch_codex = False
        await instance.on_config_update("self", {}, "off")
        assert cancelled.is_set()
        assert ("codex", "shared-session") not in instance._external_sessions
        emit(instance, "codex", 2, "Stop", last_assistant_message="关闭期间")
        assert "Codex 关闭 · 0 个活跃会话" in instance._status_text(True)
        assert ("codex", "shared-session") not in instance._external_sessions
        config.watch_codex = True
        await instance.on_config_update("self", {}, "on")
        emit(instance, "codex", 3, "Stop", last_assistant_message="恢复后")
        await flush(instance)
        assert len(delivered) == 2
        assert "其他来源" in delivered[0] and "恢复后" in delivered[1]
        assert instance._bind.await_count == 1
        config.watch_external_sessions = False
        await instance.on_config_update("self", {}, "all-off")
        emit(instance, "claude", 4, "Stop", last_assistant_message="全部关闭")
        assert not instance._external_sessions and instance._notices.empty()
    finally:
        await instance.on_unload()


@pytest.mark.asyncio
@pytest.mark.usefixtures("unix_socket_available")
@pytest.mark.parametrize("source", ["codex", "claude"])
async def test_deployed_hook_sends_to_real_listener(home, monkeypatch, source):
    instance = monitor.create_plugin()
    instance._plugin_config_instance = monitor.AgentWatchConfig(notification={"notify_user_id": "123456"})
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(instance, "_safe_send_private_text", send)
    path = home / f".{source}/hooks/maibot-cli-hook.py"
    try:
        await instance.on_load()
        child = await asyncio.create_subprocess_exec(
            sys.executable, str(path), "--source", source,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(child.communicate(json.dumps(payload("Stop", last_assistant_message="完成")).encode()), 2)
        assert (child.returncode, stdout, stderr) == (0, b"{}\n", b"")
        async with asyncio.timeout(2):
            while not send.await_count:
                await asyncio.sleep(0.01)
        assert f"任务完成 · {monitor._SOURCE_LABELS[source]}" in send.await_args.args[0]
    finally:
        await instance.on_unload()
