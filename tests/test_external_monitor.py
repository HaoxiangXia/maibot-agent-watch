"""监听服务、状态机、配置和 QQ 命令的回归测试。"""

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator
from unittest.mock import AsyncMock

import asyncio
import json
import os
import socket
import sqlite3
import stat
import struct
import tempfile
import time

import pytest

import plugin as monitor


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="omp-test-") as directory:
        root = Path(directory)
        monkeypatch.setenv("HOME", str(root))
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
        yield root


@pytest.fixture
def plugin() -> monitor.AgentWatchPlugin:
    instance = monitor.create_plugin()
    config = monitor.AgentWatchConfig(notification={"notify_user_id": "123456"})
    instance._plugin_config_instance = config
    return instance


def frame(event: str, sequence: int, turn: int = 1, **extra: Any) -> Dict[str, Any]:
    return {
        "type": event,
        "source": "omp",
        "sessionId": "session-secret",
        "instanceId": "runner-instance",
        "instanceStartedAt": 100,
        "turnSeq": turn,
        "eventSeq": sequence,
        "protocolVersion": 3,
        "cwd": "/private/project-name",
        **extra,
    }


async def transmit(path: Path, data: bytes) -> None:
    reader, writer = await asyncio.open_unix_connection(str(path))
    try:
        writer.write(data)
        await writer.drain()
        await asyncio.wait_for(reader.read(), 2)
    finally:
        writer.close()
        await writer.wait_closed()


async def transmit_frame(path: Path, payload: Dict[str, Any]) -> None:
    await transmit(path, (json.dumps(payload) + "\n").encode())


async def flush(plugin: monitor.AgentWatchPlugin) -> None:
    await asyncio.wait_for(plugin._notices.join(), 2)


def test_migrates_old_sections_and_flat_configs_without_mutation() -> None:
    legacy = {
        "plugin": {"enabled": False, "config_version": "1.2.2"},
        "runtime": {"omp_path": "/bin/omp"},
        "security": {"proxy_url": ""},
        "execution": {"export_html": True},
        "notification": {"watch_external_sessions": False, "watch_omp": False, "bridge_socket_path": "", "notify_user_id": "", "max_notice_length": 0},
        "omp": {"enabled": True, "notify_user_id": "999", "error_renotify_seconds": 0, "watch_omp": True, "watch_agy": False},
        "watch_codex": False,
    }
    original = deepcopy(legacy)
    config = monitor.AgentWatchConfig.model_validate(legacy)
    assert legacy == original
    assert config.model_dump() == {
        "plugin": {"enabled": False, "config_version": "2.1.1"},
        "notification": {
            "watch_external_sessions": False,
            "watch_omp": False,
            "watch_agy": False,
            "watch_codex": False,
            "watch_claude": True,
            "bridge_socket_path": "",
            "notify_user_id": "",
            "max_notice_length": 0,
            "error_renotify_seconds": 0,
            "render_mode": "auto",
            "max_image_length": 1700,
        },
    }
    flat = monitor.AgentWatchConfig.model_validate({"omp": {
        "enabled": False, "watch_external_sessions": False, "watch_claude": False, "max_notice_length": 0,
        "notify_user_id": "", "bridge_socket_path": "/tmp/maibot-omp-bridge.sock", "removed": True,
    }})
    assert not flat.plugin.enabled and not flat.notification.watch_external_sessions
    assert not flat.notification.watch_claude
    assert flat.notification.max_notice_length == 0
    assert flat.notification.bridge_socket_path == "" and flat.notification.notify_user_id == ""
    defaults = monitor.AgentWatchConfig()
    assert all(getattr(defaults.notification, f"watch_{source}") for source in monitor._SOURCE_LABELS)
    assert defaults.notification.notify_user_id == ""
    assert defaults.notification.error_renotify_seconds == 300


@pytest.mark.asyncio
@pytest.mark.usefixtures("unix_socket_available")
async def test_socket_permissions_selection_and_endpoint_cleanup(plugin: monitor.AgentWatchPlugin, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = home / "runtime"
    runtime.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    try:
        await plugin.on_load()
        binding = plugin._binding
        assert binding is not None and binding.is_serving()
        assert binding.path == runtime / "maibot-agent-watch" / "bridge.sock"
        assert stat.S_IMODE(binding.path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(binding.path.stat().st_mode) == 0o600
        assert stat.S_IMODE(binding.endpoint.stat().st_mode) == 0o600
        assert json.loads(binding.endpoint.read_text()) == {"socketPath": str(binding.path)}
        await transmit_frame(binding.path, frame("agent_start", 1))
        assert plugin._external_sessions[("omp", "session-secret")].phase == "working"
    finally:
        await plugin.on_unload()
    assert not binding.path.exists() and not binding.endpoint.exists()


@pytest.mark.asyncio
@pytest.mark.usefixtures("unix_socket_available")
async def test_rebind_keeps_old_on_failure_and_only_removes_owned_inodes(plugin: monitor.AgentWatchPlugin, home: Path) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as occupied:
        try:
            await plugin.on_load()
            old = plugin._binding
            assert old is not None and old.path == home / ".local/state/maibot-agent-watch/bridge.sock"
            plugin.effective_config.notification.max_notice_length = 10
            await plugin.on_config_update("self", {}, "current")
            assert plugin._binding is old

            new_dir = home / "new"
            new_dir.mkdir(mode=0o700)
            new_path = new_dir / "bridge.sock"
            occupied.bind(str(new_path))
            occupied.listen()
            plugin.effective_config.notification.bridge_socket_path = str(new_path)
            await plugin.on_config_update("other", {}, "ignored")
            await plugin.on_config_update("self", {}, "occupied")
            assert plugin._binding is old and old.is_serving()
            assert json.loads(old.endpoint.read_text())["socketPath"] == str(old.path)
            await transmit_frame(old.path, frame("agent_start", 1))

            current_path = new_path.with_name("fresh.sock")
            plugin.effective_config.notification.bridge_socket_path = str(current_path)
            await plugin.on_config_update("self", {}, "new")
            current = plugin._binding
            assert current is not None and current.path == current_path and current.is_serving()
            assert not old.path.exists() and new_path.exists()
            assert json.loads(current.endpoint.read_text())["socketPath"] == str(current_path)
            await transmit_frame(current_path, frame("agent_start", 2, turn=2))
            assert plugin._external_sessions[("omp", "session-secret")].turn == 2

            current.path.rename(current.path.with_name("original.sock"))
            current.path.write_text("文件已被替换")
            current.endpoint.rename(current.endpoint.with_name("original.json"))
            current.endpoint.write_text("外部端点已被替换")
            assert not current.is_serving()
        finally:
            await plugin.on_unload()
        assert current.path.read_text() == "文件已被替换"
        assert current.endpoint.read_text() == "外部端点已被替换"


def test_rejects_peer_from_another_uid(plugin: monitor.AgentWatchPlugin) -> None:
    credentials = SimpleNamespace(getsockopt=lambda *_: struct.pack("3i", 10, os.getuid() + 1, 10))
    assert not plugin._is_local_peer(SimpleNamespace(get_extra_info=lambda key: credentials))


@pytest.mark.asyncio
@pytest.mark.usefixtures("unix_socket_available")
async def test_rejects_unauthorized_large_and_malformed_frames(plugin: monitor.AgentWatchPlugin, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    try:
        await plugin.on_load()
        binding = plugin._binding
        with monkeypatch.context() as patched:
            patched.setattr(plugin, "_is_local_peer", lambda writer: False)
            try:
                await transmit_frame(binding.path, frame("agent_start", 1))
            except ConnectionResetError:
                pass
        assert not plugin._external_sessions
        await transmit(binding.path, b"{malformed}\n")
        await transmit_frame(binding.path, frame("agent_start", 2, cwd="a" * monitor._MAX_FRAME_BYTES))
        assert not plugin._external_sessions
        await transmit_frame(binding.path, frame("agent_start", 3))
        assert plugin._external_sessions
    finally:
        await plugin.on_unload()


@pytest.mark.asyncio
@pytest.mark.usefixtures("unix_socket_available")
async def test_state_precedes_delivery_and_handles_concurrent_reordering(plugin: monitor.AgentWatchPlugin, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sending = asyncio.Event()
    release = asyncio.Event()

    async def slow_send(*_args: Any) -> bool:
        sending.set()
        await release.wait()
        return True

    send = AsyncMock(side_effect=slow_send)
    monkeypatch.setattr(plugin, "_safe_send_private_text", send)
    try:
        await plugin.on_load()
        path = plugin._binding.path
        await transmit_frame(path, frame("agent_start", 1))
        await transmit_frame(path, frame("approval_start", 2, blockId="approval", content="命令审批"))
        await asyncio.wait_for(sending.wait(), 2)
        await asyncio.gather(
            transmit_frame(path, frame("ask_start", 4, blockId="question")),
            transmit_frame(path, frame("ask_end", 5, blockId="question")),
            transmit_frame(path, frame("approval_end", 6, blockId="approval")),
            transmit_frame(path, frame("ask_start", 3, blockId="other-question")),
        )
        state = plugin._external_sessions[("omp", "session-secret")]
        assert state.phase == "working"
        assert state.blocks == {
            ("approval", "approval"): (6, False),
            ("ask", "question"): (5, False),
            ("ask", "other-question"): (3, True),
        }
        await transmit_frame(path, frame("agent_start", 8, turn=2, instanceId="new-runner", instanceStartedAt=200))
        await transmit_frame(path, frame("agent_end", 9, status="error"))
        await transmit_frame(path, frame("agent_end", 7, status="cancelled", instanceId="new-runner", instanceStartedAt=200))
        state = plugin._external_sessions[("omp", "session-secret")]
        assert state.phase == "working" and state.turn == 2 and not state.blocks
        await transmit_frame(path, frame("agent_end", 10, source="agy", status="completed"))
        assert plugin._external_sessions[("agy", "session-secret")] is not state
        release.set()
        await flush(plugin)
        assert send.await_count == 2
        assert "工具审批" in send.await_args_list[0].args[0]
        assert "任务完成 · AGY" in send.await_args_list[1].args[0]
    finally:
        release.set()
        await plugin.on_unload()


@pytest.mark.asyncio
async def test_only_confirmed_notifications_deduplicate_and_recovery_resets_cooldown(plugin: monitor.AgentWatchPlugin, monkeypatch: pytest.MonkeyPatch) -> None:
    send = AsyncMock(side_effect=[False, True, True, True, False, True])
    monkeypatch.setattr(plugin, "_safe_send_private_text", send)
    try:
        plugin._worker = asyncio.create_task(plugin._deliver_notices())
        def error(sequence: int, turn: int) -> Dict[str, Any]:
            return frame("agent_end", sequence, turn, status="error", errors=["HTTP 429"], willContinue=True)

        plugin._process_frame(error(1, 1))
        await flush(plugin)
        assert not plugin._delivered
        plugin._process_frame(error(2, 2))
        plugin._process_frame(error(3, 3))
        plugin._process_frame(frame("agent_end", 4, 4, status="completed"))
        plugin._process_frame(error(5, 5))
        await flush(plugin)
        assert send.await_count == 4
        legacy = frame("agent_end", 6, status="completed", protocolVersion=2, pid=648)
        for _attempt in range(3):
            plugin._process_frame(legacy)
            await flush(plugin)
        assert send.await_count == 6
        assert "版本过旧" in send.await_args.args[0]
        assert "任务完成" not in send.await_args.args[0]
    finally:
        await plugin.on_unload()


@pytest.mark.asyncio
async def test_minimal_command_uses_real_host_message_and_redacts_group_details(plugin: monitor.AgentWatchPlugin, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    send = AsyncMock(return_value=True)
    plugin._ctx = SimpleNamespace(send=SimpleNamespace(text=send))
    binding = SimpleNamespace(is_serving=lambda: True, path=home / "bridge.sock")
    monkeypatch.setattr(plugin, "_binding", binding)
    plugin._process_frame(frame("agent_start", 1))
    plugin._process_frame(frame("ask_start", 2, blockId="secret-question"))
    assert await plugin.handle_watch(stream_id="qq", group_id="2", text="/watch") == (True, "", True)
    text = send.await_args.args[0]
    assert "麦麦监工" in text and "Socket 已绑定" in text and "接收人 已配置" in text
    assert "1 个活跃会话，1 个等待人工介入" in text
    assert all(secret not in text for secret in ("session-secret", "/private/", "bridge.sock", "123456"))
    await plugin.handle_watch(stream_id="qq", matched_groups={"args": "status"}, message={"message_info": {"group_info": None}})
    text = send.await_args.args[0]
    assert all(secret not in text for secret in ("session-secret", "/private/", "bridge.sock"))
    await plugin.handle_watch(stream_id="qq", matched_groups={"args": "status"}, message={"message_info": {"group_info": None, "user_info": {"user_id": "999999"}}})
    text = send.await_args.args[0]
    assert all(secret not in text for secret in ("session-secret", "/private/", "bridge.sock"))
    await plugin.handle_watch(stream_id="qq", matched_groups={"args": "status"}, message={"message_info": {"group_info": None, "user_info": {"user_id": "123456"}}})
    text = send.await_args.args[0]
    assert "session-secret" in text and "/private/project-name" in text and "bridge.sock" in text
    await plugin.handle_watch(stream_id="qq", text="/watch help")
    assert "/watch help" in send.await_args.args[0]
    for removed in ("a 继续", "stop", "resume 1", "export", "检查代码", "unknown"):
        assert (await plugin.handle_watch(stream_id="qq", args=removed))[2] is True
        assert "当前仅支持 /watch status 和 /watch help" in send.await_args.args[0]
    state = plugin._external_sessions[("omp", "session-secret")]
    state.updated = time.monotonic() - monitor._SESSION_TTL
    await plugin.handle_watch(stream_id="qq", args="status")
    assert not plugin._external_sessions


@pytest.mark.asyncio
async def test_private_delivery_accepts_only_explicit_success_and_never_resends_unknown(plugin: monitor.AgentWatchPlugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    send = AsyncMock(return_value=False)
    open_session = AsyncMock(return_value={"success": True, "stream_id": "stream-qq"})
    api = AsyncMock(return_value={"status": "async", "retcode": 0})
    plugin._ctx = SimpleNamespace(chat=SimpleNamespace(open_session=open_session), send=SimpleNamespace(text=send), api=SimpleNamespace(call=api))
    assert not await plugin._safe_send_private_text("提醒", "123456")
    send.assert_awaited_once_with("提醒", "stream-qq")
    api.assert_not_awaited()
    open_session.return_value = {"success": False}
    assert not await plugin._safe_send_private_text("提醒", "123456")
    assert api.await_count == 1 and not (tmp_path / "data").exists()

    (tmp_path / "data").mkdir()
    with sqlite3.connect(tmp_path / "data/MaiBot.db") as connection:
        connection.execute("CREATE TABLE mai_messages (id INTEGER, platform TEXT, user_id TEXT, group_id TEXT, session_id TEXT)")
        connection.executemany("INSERT INTO mai_messages VALUES (?, ?, ?, ?, ?)", [
            (1, "qq", "123456", None, "qq-private"),
            (2, "qq", "123456", "9", "qq-group"),
            (3, "other", "123456", None, "other-private"),
        ])
    send.return_value = True
    assert await plugin._safe_send_private_text("提醒", "123456")
    send.assert_awaited_with("提醒", "qq-private")
    assert api.await_count == 1


@pytest.mark.asyncio
async def test_hooks_wait_for_valid_notify_user_id_before_deploy(home: Path) -> None:
    instance = monitor.create_plugin()
    instance._plugin_config_instance = monitor.AgentWatchConfig(notification={"notify_user_id": ""})
    try:
        await instance.on_load()
        assert not (home / ".omp").exists()
        assert not (home / ".gemini").exists()
        assert not (home / ".codex").exists()
        assert not (home / ".claude").exists()

        instance.effective_config.notification.notify_user_id = "not-a-qq"
        await instance.on_config_update("self", {}, "invalid-recipient")
        assert not (home / ".omp").exists()
        assert not (home / ".claude").exists()

        instance.effective_config.notification.notify_user_id = "123456"
        await instance.on_config_update("self", {}, "valid-recipient")
        assert (home / ".omp/agent/extensions/maibot-bridge.ts").is_file()
        assert (home / ".gemini/config/hooks/maibot-agy-hook.py").is_file()
        assert (home / ".codex/hooks/maibot-cli-hook.py").is_file()
        assert (home / ".claude/hooks/maibot-cli-hook.py").is_file()
    finally:
        await instance.on_unload()
