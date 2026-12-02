"""麦麦监工被动监听 OMP 与 AGY 会话，并通过 MaiBot 发送私聊提醒。"""

from contextlib import closing
from dataclasses import dataclass, field
from maibot_sdk import Command, Field, MaiBotPlugin, PluginConfigBase
from pathlib import Path
from pydantic import model_validator
from typing import Any, Dict, List, Optional, Tuple

import asyncio
import errno
import json
import logging
import os
import re
import shlex
import socket
import stat
import struct
import sys
import tempfile
import time

logger = logging.getLogger("maibot.plugins.agent_watch")

_BRIDGE_DIR = "maibot-agent-watch"
_DISPLAY_NAME = "麦麦监工 · OMP / AGY 会话监听"
_PROTOCOL_VERSION = 3
_MAX_FRAME_BYTES = 16 * 1024
_MAX_PREVIEW_BYTES = 64 * 1024
_SESSION_TTL = 6 * 60 * 60
_MAX_SESSIONS = 512
_MAX_BLOCKS = 128
_MAX_DELIVERED = 4096
_NOTICE_QUEUE_SIZE = 128
_IPC_READ_SECONDS = 1
_DELIVERY_SECONDS = 10
_SOURCE_LABELS = {"omp": "OMP", "agy": "AGY"}
_STATUS_LABELS = {
    "completed": "✅ 任务完成",
    "error": "❌ 任务异常",
    "cancelled": "⚠️ 任务已取消",
    "aborted": "⚠️ 任务已中断",
    "ask": "⏳ 等待回答",
    "approval": "⏳ 等待工具审批",
    "legacy": "⚠️ 桥接版本过旧",
}
_TERMINAL_STATUSES = {"completed", "error", "cancelled", "aborted", "silent_abort"}
_BLOCK_EVENTS = {"ask_start", "ask_end", "approval_start", "approval_end"}
_PRIVATE_CHAT_TYPES = {"private", "direct"}
_COMMAND_PATTERN = r"^/watch(?:\s+(?P<args>.*))?$"
_ANSI_ESCAPE = re.compile(r"\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


def _text(value: Any, limit: int = 2000) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def _notice_text(value: Any, limit: int) -> str:
    return " ".join(_ANSI_ESCAPE.sub("", _text(value)).split())[:limit]


def _inode(info: os.stat_result) -> Tuple[int, int]:
    return info.st_dev, info.st_ino


def _unlink_owned(path: Path, identity: Tuple[int, int]) -> None:
    try:
        if _inode(path.lstat()) == identity:
            path.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning(f"清理监听端点失败：{exc}")


def _private_directory(path: Path, create: bool = False) -> None:
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise PermissionError(f"监听目录须归当前用户所有，权限须为 0700：{path}")


def _state_directory() -> Path:
    return Path.home() / ".local" / "state" / _BRIDGE_DIR


def _socket_candidates(configured_path: str) -> List[Path]:
    if configured_path:
        return [Path(os.path.abspath(Path(configured_path).expanduser()))]
    fallback = _state_directory() / "bridge.sock"
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if Path(runtime).is_absolute():
        try:
            _private_directory(Path(runtime))
            return [Path(runtime) / _BRIDGE_DIR / "bridge.sock", fallback]
        except OSError:
            pass
    return [fallback]


def _atomic_write(path: Path, content: str) -> Tuple[int, int]:
    handle = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False)
    temp = Path(handle.name)
    identity = _inode(os.fstat(handle.fileno()))
    try:
        with handle:
            handle.write(content)
        os.replace(temp, path)
    finally:
        _unlink_owned(temp, identity)
    return identity


class PluginSectionConfig(PluginConfigBase):
    """监听插件基础设置。"""

    __ui_label__ = "基础设置"
    __ui_icon__ = "package"
    __ui_order__ = 0

    enabled: bool = Field(default=True, description="启用会话监听插件", json_schema_extra={"label": "启用插件"})
    config_version: str = Field(default="2.0.0", description="配置版本号", json_schema_extra={"hidden": True})


class NotificationSectionConfig(PluginConfigBase):
    """外部会话监听与 QQ 私聊通知设置。"""

    __ui_label__ = "会话监听与通知"
    __ui_icon__ = "bell"
    __ui_order__ = 1

    watch_external_sessions: bool = Field(default=True, description="部署桥接并监听 OMP / AGY 会话", json_schema_extra={"label": "监听外部会话"})
    bridge_socket_path: str = Field(default="", description="Unix Socket 路径，留空使用当前用户的私有路径", json_schema_extra={"label": "监听 Socket 路径"})
    notify_user_id: str = Field(default="", description="私聊接收人 QQ 号，留空暂停通知", json_schema_extra={"label": "通知接收人 QQ"})
    max_notice_length: int = Field(default=200, ge=0, description="通知中每项摘要的字符上限，0 表示省略摘要", json_schema_extra={"label": "通知摘要长度"})
    error_renotify_seconds: int = Field(default=300, ge=0, description="同一持续异常的提醒间隔，0 表示关闭冷却", json_schema_extra={"label": "异常再次提醒间隔（秒）"})


class AgentWatchConfig(PluginConfigBase):
    """会话监听插件的两节配置。"""

    plugin: PluginSectionConfig = Field(default_factory=PluginSectionConfig)
    notification: NotificationSectionConfig = Field(default_factory=NotificationSectionConfig)

    @model_validator(mode="before")
    @classmethod
    def _migrate_flat_config(cls, data: Any) -> Any:
        """逐字段迁移旧配置，现有分节字段优先。"""
        if not isinstance(data, dict):
            return data
        legacy = data.get("omp")
        legacy = legacy if isinstance(legacy, dict) else {}
        migrated: Dict[str, Any] = {}
        for section, fields in (("plugin", ("enabled",)), ("notification", tuple(NotificationSectionConfig.model_fields))):
            current = data.get(section, {})
            if not isinstance(current, dict):
                migrated[section] = current
                continue
            result: Dict[str, Any] = {}
            for name in fields:
                for values in (current, legacy, data):
                    if name in values:
                        result[name] = values[name]
                        break
            if section == "plugin":
                result["config_version"] = "2.0.0"
            elif result.get("bridge_socket_path") == "/tmp/maibot-omp-bridge.sock":
                result["bridge_socket_path"] = ""
            migrated[section] = result
        return migrated


@dataclass
class _Binding:
    server: asyncio.AbstractServer
    path: Path
    identity: Tuple[int, int]
    endpoint: Path
    endpoint_identity: Tuple[int, int]

    def is_serving(self) -> bool:
        try:
            return self.server.is_serving() and _inode(self.path.lstat()) == self.identity
        except OSError:
            return False

    async def close(self) -> None:
        self.server.close()
        _unlink_owned(self.path, self.identity)
        _unlink_owned(self.endpoint, self.endpoint_identity)
        await self.server.wait_closed()


@dataclass
class _Session:
    instance: str
    instance_start: int
    updated: float
    turn: int = 0
    barrier: int = 0
    phase: str = "idle"
    blocks: Dict[Tuple[str, str], Tuple[int, bool]] = field(default_factory=dict)
    error_epoch: int = 0
    cwd: str = ""
    initial_steps: Optional[int] = None


@dataclass
class _Notice:
    key: Tuple[str, str]
    session: Optional[_Session]
    status: str
    payload: Dict[str, Any]
    turn: int = 0
    epoch: int = 0
    block: Optional[Tuple[str, str]] = None
    initial_steps: Optional[int] = None


class AgentWatchPlugin(MaiBotPlugin):
    """接收本地桥接事件并异步投递私聊通知。"""

    config_model = AgentWatchConfig

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._default_config = AgentWatchConfig()
        self._external_sessions: Dict[Tuple[str, str], _Session] = {}
        self._delivered: Dict[Tuple[Any, ...], float] = {}
        self._notices: asyncio.Queue[_Notice] = asyncio.Queue(maxsize=_NOTICE_QUEUE_SIZE)
        self._worker: Optional[asyncio.Task[None]] = None
        self._binding: Optional[_Binding] = None
        self._listener_config: Optional[Tuple[bool, str]] = None
        self._lifecycle_lock = asyncio.Lock()

    @property
    def effective_config(self) -> AgentWatchConfig:
        try:
            config = self.config
            if isinstance(config, AgentWatchConfig):
                return config
        except RuntimeError:
            pass
        return self._default_config

    @staticmethod
    def _deploy_file(source_name: str, target: Path) -> None:
        content = Path(__file__).with_name(source_name).read_text(encoding="utf-8")
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.is_file() or target.read_text(encoding="utf-8") != content:
            _atomic_write(target, content)

    def _deploy_extension_bridge(self) -> None:
        name = "maibot-bridge.ts"
        try:
            self._deploy_file(name, Path.home() / ".omp" / "agent" / "extensions" / name)
        except Exception as exc:
            logger.warning(f"部署 OMP 扩展失败：{exc}")

    @staticmethod
    def _merge_agy_hooks(config: Dict[str, Any], command: str) -> bool:
        hook = config.setdefault("maibot-bridge", {})
        if not isinstance(hook, dict):
            return False
        changed = False
        handler = {"type": "command", "command": command, "timeout": 1}
        for event in ("SessionStart", "PreInvocation", "Stop", "PreToolUse", "PostToolUse"):
            entries = hook.setdefault(event, [])
            if not isinstance(entries, list):
                continue
            targets = entries
            if event in {"PreToolUse", "PostToolUse"}:
                groups = [group for group in entries if isinstance(group, dict) and isinstance(group.get("hooks"), list)]
                if any(isinstance(item, dict) and item.get("command") == command for group in groups for item in group["hooks"]):
                    continue
                group = next((item for item in groups if item.get("matcher") == "ask_question"), None)
                if group is None:
                    group = {"matcher": "ask_question", "hooks": []}
                    entries.append(group)
                targets = group["hooks"]
            if not any(isinstance(item, dict) and item.get("command") == command for item in targets):
                targets.append(dict(handler))
                changed = True
        return changed

    def _deploy_agy_hook(self) -> None:
        root = Path.home() / ".gemini" / "config"
        target = root / "hooks" / "maibot-agy-hook.py"
        try:
            self._deploy_file(target.name, target)
            hooks_path = root / "hooks.json"
            config = json.loads(hooks_path.read_text(encoding="utf-8")) if hooks_path.exists() else {}
            if isinstance(config, dict) and self._merge_agy_hooks(config, f"python3 {shlex.quote(str(target))}"):
                _atomic_write(hooks_path, json.dumps(config, ensure_ascii=False, indent=2) + "\n")
        except Exception as exc:
            logger.warning(f"部署 AGY Hook 失败：{exc}")

    async def _bind(self, path: Path) -> _Binding:
        _private_directory(path.parent, create=True)
        endpoint = _state_directory() / "endpoint.json"
        _private_directory(endpoint.parent, create=True)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        identity = None
        server = None
        try:
            listener.bind(str(path))
            identity = _inode(path.lstat())
            path.chmod(0o600)
            listener.setblocking(False)
            listener.listen(socket.SOMAXCONN)
            options = {"cleanup_socket": False} if sys.version_info >= (3, 13) else {}
            server = await asyncio.start_unix_server(self._handle_ipc_client, sock=listener, limit=_MAX_FRAME_BYTES, **options)
            endpoint_identity = _atomic_write(endpoint, json.dumps({"socketPath": str(path)}, ensure_ascii=False) + "\n")
            return _Binding(server, path, identity, endpoint, endpoint_identity)
        except BaseException:
            if server is None:
                listener.close()
            else:
                server.close()
                await server.wait_closed()
            if identity is not None:
                _unlink_owned(path, identity)
            raise

    async def _apply_listener_config(self) -> None:
        async with self._lifecycle_lock:
            config = self.effective_config
            enabled = config.plugin.enabled and config.notification.watch_external_sessions
            path = config.notification.bridge_socket_path.strip() if enabled else ""
            requested = (enabled, path)
            if requested == self._listener_config:
                return
            self._listener_config = requested
            current = self._binding
            if not enabled:
                await self._stop_monitor()
                return
            if self._worker is None:
                self._worker = asyncio.create_task(self._deliver_notices())
            for candidate in _socket_candidates(path):
                if current and current.path == candidate and current.is_serving():
                    break
                try:
                    self._binding = await self._bind(candidate)
                except OSError as exc:
                    logger.warning(f"绑定外部会话监听端点失败：{exc}")
                    if exc.errno == errno.EADDRINUSE:
                        break
                else:
                    if current:
                        await current.close()
                    break
            if current is None:
                self._deploy_extension_bridge()
                self._deploy_agy_hook()

    async def _stop_monitor(self) -> None:
        binding, self._binding = self._binding, None
        if binding:
            await binding.close()
        worker, self._worker = self._worker, None
        if worker:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        self._external_sessions.clear()
        self._delivered.clear()
        while not self._notices.empty():
            self._notices.get_nowait()
            self._notices.task_done()

    async def on_load(self) -> None:
        await self._apply_listener_config()

    async def on_unload(self) -> None:
        async with self._lifecycle_lock:
            self._listener_config = None
            await self._stop_monitor()

    async def on_config_update(self, scope: str, config_data: Dict[str, Any], version: str) -> None:
        if scope == "self":
            await self._apply_listener_config()

    @staticmethod
    def _is_local_peer(writer: asyncio.StreamWriter) -> bool:
        try:
            peer = writer.get_extra_info("socket")
            credentials = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            return struct.unpack("3i", credentials)[1] == os.getuid()
        except (AttributeError, OSError, struct.error):
            return False

    async def _handle_ipc_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            if not self._is_local_peer(writer):
                return
            line = await asyncio.wait_for(reader.readline(), _IPC_READ_SECONDS)
            if not line.endswith(b"\n") or len(line) > _MAX_FRAME_BYTES:
                return
            payload = json.loads(line.decode("utf-8"))
            if isinstance(payload, dict) and self._binding is not None:
                self._process_frame(payload)
        except (OSError, ValueError, RecursionError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    def _expire(self, now: float) -> None:
        for key, session in list(self._external_sessions.items()):
            if now - session.updated >= _SESSION_TTL:
                del self._external_sessions[key]
        for key, delivered in list(self._delivered.items()):
            if now - delivered >= _SESSION_TTL:
                del self._delivered[key]

    def _queue_notice(self, notice: _Notice) -> None:
        if self.effective_config.notification.notify_user_id.strip():
            try:
                self._notices.put_nowait(notice)
            except asyncio.QueueFull:
                logger.warning("外部会话通知队列已满，跳过本条通知")

    def _process_frame(self, payload: Dict[str, Any]) -> None:
        """在读端同步结算会话状态，通知另行排队。"""
        if payload.get("isBotChild") is True:
            return
        event = _text(payload.get("type"), 40)
        version = payload.get("protocolVersion", 1)
        source = _text(payload.get("source"), 8) or ("agy" if "conversationId" in payload else "omp")
        session_id = _text(payload.get("sessionId") or payload.get("conversationId"), 200)
        if source not in _SOURCE_LABELS or type(version) is not int:
            return
        now = time.monotonic()
        self._expire(now)
        if 0 < version < _PROTOCOL_VERSION and event in {"session_start", "agent_start", "agent_end", "ask_start"}:
            self._queue_notice(_Notice((source, session_id), None, "legacy", payload))
            return
        if version != _PROTOCOL_VERSION or not session_id:
            return
        instance = _text(payload.get("instanceId"), 200)
        sequence = payload.get("eventSeq")
        instance_start = payload.get("instanceStartedAt", 0)
        turn = payload.get("turnSeq", 0)
        if not instance or type(sequence) is not int or sequence <= 0 or type(turn) is not int or turn < 0:
            return
        if type(instance_start) is not int or instance_start < 0:
            return
        if source == "omp" and (not instance_start or not turn and event not in {"session_start", "session_shutdown"}):
            return
        if event not in {"session_start", "session_shutdown", "agent_start", "agent_end", *_BLOCK_EVENTS}:
            return
        status = _text(payload.get("status"), 24)
        if event == "agent_end" and status not in _TERMINAL_STATUSES:
            return
        block_id = _text(payload.get("blockId"), 200)
        if event in _BLOCK_EVENTS and not block_id:
            return
        key = (source, session_id)
        session = self._external_sessions.get(key)
        if session and session.instance != instance:
            if instance_start <= session.instance_start:
                return
            session = None
        if session is None:
            if len(self._external_sessions) >= _MAX_SESSIONS:
                oldest = min(self._external_sessions, key=lambda item: self._external_sessions[item].updated)
                del self._external_sessions[oldest]
            session = self._external_sessions[key] = _Session(instance, instance_start, now)
        elif session.instance_start != instance_start:
            return
        if sequence <= session.barrier or turn and turn < session.turn:
            return
        if turn > session.turn:
            session.turn = turn
            session.phase = "working"
            session.blocks.clear()
            session.initial_steps = None

        if event in _BLOCK_EVENTS:
            if session.phase in {"settled", "closed"}:
                return
            kind, action = event.rsplit("_", 1)
            block = (kind, block_id)
            previous, _ = session.blocks.get(block, (0, False))
            if sequence <= previous:
                return
            if len(session.blocks) >= _MAX_BLOCKS and block not in session.blocks:
                return
            session.updated = now
            session.cwd = _text(payload.get("cwd")) or session.cwd
            session.blocks[block] = (sequence, action == "start")
            if session.phase != "working":
                session.turn = max(1, session.turn)
                session.phase = "working"
            if action == "start":
                self._queue_notice(_Notice(key, session, kind, payload, session.turn, block=block))
            return

        if session.phase == "closed" and event != "session_start":
            return
        if session.phase == "settled" and (event == "agent_end" or source == "omp" and event == "agent_start"):
            return
        if event not in {"session_shutdown", "agent_end"} and session.blocks:
            if sequence <= max(order for order, _ in session.blocks.values()):
                return
        session.barrier = sequence
        session.updated = now
        session.cwd = _text(payload.get("cwd")) or session.cwd
        if event == "session_shutdown":
            session.phase = "closed"
            session.blocks.clear()
        elif event == "session_start":
            if source == "agy" or session.phase == "closed":
                session.phase = "idle"
                session.blocks.clear()
                session.error_epoch += 1
                session.initial_steps = None
        elif event == "agent_start":
            if source == "agy" and session.phase != "working":
                session.turn += 1
            initial_steps = payload.get("initialSteps")
            if session.initial_steps is None and type(initial_steps) is int and initial_steps >= 0:
                session.initial_steps = initial_steps
            session.phase = "working"
        elif event == "agent_end":
            session.blocks.clear()
            session.phase = "working" if payload.get("willContinue") is True else "settled"
            if status == "completed":
                session.error_epoch += 1
            if status == "error" or (session.phase == "settled" and status != "silent_abort"):
                self._queue_notice(_Notice(key, session, status, payload, session.turn, session.error_epoch, initial_steps=session.initial_steps))

    @staticmethod
    def _extract_agy_preview(path: str, initial_steps: int) -> str:
        """从有限日志尾部读取本轮 AGY 助手回复。"""
        transcript = Path(path)
        if not transcript.is_absolute() or transcript.suffix != ".jsonl":
            return ""
        try:
            fd = os.open(transcript, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                    return ""
                offset = max(0, info.st_size - _MAX_PREVIEW_BYTES)
                stream.seek(offset)
                lines = stream.read(_MAX_PREVIEW_BYTES).splitlines()
            for line in reversed(lines[1:] if offset else lines):
                try:
                    step = json.loads(line.decode("utf-8"))
                except (ValueError, RecursionError):
                    continue
                if not isinstance(step, dict):
                    continue
                index = step.get("step_index")
                if type(index) is not int or index < initial_steps:
                    continue
                if step.get("source") == "MODEL" and step.get("type") == "PLANNER_RESPONSE":
                    content = _text(step.get("content"))
                    if content:
                        return content
        except OSError:
            pass
        return ""

    async def _deliver_notices(self) -> None:
        while True:
            try:
                notice = await asyncio.wait_for(self._notices.get(), timeout=60)
            except asyncio.TimeoutError:
                self._expire(time.monotonic())
                continue
            try:
                await asyncio.wait_for(self._deliver_notice(notice), timeout=_DELIVERY_SECONDS)
            except Exception as exc:
                logger.warning(f"投递外部会话通知失败：{exc}")
            finally:
                self._notices.task_done()

    async def _deliver_notice(self, notice: _Notice) -> None:
        source, session_id = notice.key
        effective = self.effective_config
        config = effective.notification
        recipient = config.notify_user_id.strip()
        if not effective.plugin.enabled or not config.watch_external_sessions or not recipient:
            return
        if notice.session is not None and self._external_sessions.get(notice.key) is not notice.session:
            return
        payload = notice.payload
        status = notice.status
        prefix = (recipient, source, session_id, status)
        keys: List[Tuple[Any, ...]] = []
        summary = _text(payload.get("content"))
        prompt = ""
        if status == "legacy":
            process = payload.get("pid")
            legacy_id = str(process)[:100] if isinstance(process, (str, int)) else session_id
            keys = [(recipient, source, status, legacy_id)]
            summary = f"请重启 {_SOURCE_LABELS[source]} 以加载当前桥接，恢复任务状态通知。"
        elif status == "error" and notice.session is not None:
            raw_errors = payload.get("errors")
            errors = [_notice_text(item, 2000) for item in raw_errors[:4]] if isinstance(raw_errors, list) else []
            errors = [item for item in errors if item] or ["未提供异常详情"]
            new_errors = []
            for error in errors:
                error_key = (*prefix, notice.session.instance, notice.session.instance_start, notice.epoch, error.removesuffix("...").lower())
                last = self._delivered.get(error_key)
                if error_key not in keys and (last is None or time.monotonic() - last >= config.error_renotify_seconds):
                    keys.append(error_key)
                    new_errors.append(error)
            if not keys:
                return
            summary = " / ".join(new_errors)
            prompt = _notice_text(payload.get("userPrompt"), min(25, config.max_notice_length))
        elif notice.block is not None:
            if notice.session is None or notice.session.turn != notice.turn or not notice.session.blocks.get(notice.block, (0, False))[1]:
                return
            keys = [(*prefix, notice.session.instance, notice.session.instance_start, notice.turn, notice.block[1])]
        elif source == "agy" and status == "completed" and config.max_notice_length and notice.initial_steps is not None:
            summary = await asyncio.to_thread(self._extract_agy_preview, _text(payload.get("sessionPath")), notice.initial_steps)
        if status != "error" and any(key in self._delivered for key in keys):
            return
        lines = [f"{_STATUS_LABELS[status]} · {_SOURCE_LABELS[source]}"]
        if session_id:
            lines.append(f"会话 {_notice_text(session_id, 12)}")
        if prompt:
            lines.append(f"任务 {prompt}")
        detail = summary if status == "legacy" else _notice_text(summary, config.max_notice_length)
        if detail:
            lines.append(detail)
        if await self._safe_send_private_text("\n".join(lines), recipient):
            now = time.monotonic()
            for key in keys:
                self._delivered.pop(key, None)
                self._delivered[key] = now
            while len(self._delivered) > _MAX_DELIVERED:
                del self._delivered[next(iter(self._delivered))]

    @staticmethod
    def _resolve_private_stream_id(user_id: str) -> Optional[str]:
        import sqlite3

        try:
            db_uri = Path("data/MaiBot.db").resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(db_uri, uri=True, timeout=0.2)) as connection:
                row = connection.execute(
                    "SELECT session_id FROM mai_messages WHERE platform='qq' AND user_id=? "
                    "AND (group_id IS NULL OR group_id='') AND session_id<>'' ORDER BY id DESC LIMIT 1",
                    (user_id,),
                ).fetchone()
                return str(row[0]) if row else None
        except (OSError, sqlite3.Error) as exc:
            logger.debug(f"查询 QQ 私聊会话失败：{exc}")
            return None

    async def _safe_send_private_text(self, text: str, user_id: str) -> bool:
        if not user_id.isascii() or not user_id.isdecimal():
            return False
        stream_id = ""
        try:
            opened = await self.ctx.chat.open_session(platform="qq", chat_type="private", user_id=user_id)
            if isinstance(opened, dict) and opened.get("success") is True:
                stream_id = _text(opened.get("stream_id"))
        except Exception as exc:
            logger.debug(f"打开 QQ 私聊会话失败：{exc}")
        if not stream_id:
            stream_id = await asyncio.to_thread(self._resolve_private_stream_id, user_id)
        try:
            if stream_id:
                return await self.ctx.send.text(text, stream_id) is True
            response = await self.ctx.api.call(
                "adapter.napcat.message.send_private_msg",
                params={"user_id": int(user_id), "message": [{"type": "text", "data": {"text": text}}]},
            )
            return isinstance(response, dict) and response.get("status") == "ok" and response.get("retcode", 0) == 0
        except Exception as exc:
            logger.debug(f"QQ 私聊通知未确认送达：{exc}")
            return False

    def _status_text(self, private: bool) -> str:
        self._expire(time.monotonic())
        config = self.effective_config
        configured = config.plugin.enabled and config.notification.watch_external_sessions
        binding = self._binding
        serving = binding is not None and binding.is_serving()
        recipient = config.notification.notify_user_id.strip()
        recipient_status = "已配置" if recipient.isascii() and recipient.isdecimal() else "格式无效" if recipient else "未配置"
        lines = [
            _DISPLAY_NAME,
            f"监听 {'开启' if configured else '关闭'} · Socket {'已绑定' if serving else '未绑定'}",
            f"私聊接收人 {recipient_status}",
        ]
        if serving and private:
            lines.append(f"Socket 路径 {binding.path}")
        for source, label in _SOURCE_LABELS.items():
            active = [(key[1], state) for key, state in self._external_sessions.items() if key[0] == source and state.phase == "working"]
            waiting = sum(any(active for _, active in state.blocks.values()) for _, state in active)
            lines.append(f"{label} {len(active)} 个活跃会话，{waiting} 个等待人工介入")
            if private:
                for session_id, state in sorted(active, key=lambda item: item[1].updated, reverse=True)[:5]:
                    status = "等待人工介入" if any(active for _, active in state.blocks.values()) else "运行中"
                    lines.append(f"• {_notice_text(session_id, 48)} · {status} · {_notice_text(state.cwd, 120) or '工作目录未知'}")
        return "\n".join(lines)

    @Command("watch", description="查看麦麦监工的会话监听状态", pattern=_COMMAND_PATTERN, permission="public", timeout_ms=30000)
    async def handle_watch(
        self, event: Any = None, args: Optional[str] = None, stream_id: str = "", group_id: str = "", **kwargs: Any
    ) -> Tuple[bool, str, bool]:
        stream_id = _text(stream_id or getattr(event, "stream_id", "") or kwargs.get("stream_id"))
        if isinstance(event, dict):
            stream_id = stream_id or _text(event.get("stream_id"))
        metadata = event if isinstance(event, dict) else vars(event) if hasattr(event, "__dict__") else {}
        group = group_id or getattr(event, "group_id", "") or metadata.get("group_id")
        chat_type = _text(kwargs.get("chat_type") or getattr(event, "chat_type", "") or metadata.get("chat_type"))
        message = kwargs.get("message")
        message_info = message.get("message_info") if isinstance(message, dict) else None
        if isinstance(message_info, dict) and "group_info" in message_info:
            private = not group and message_info["group_info"] is None
        else:
            private = not group and chat_type in _PRIVATE_CHAT_TYPES
        if args is None:
            matched = kwargs.get("matched_groups")
            args = matched.get("args") if isinstance(matched, dict) else None
        if args is None:
            raw = _text(kwargs.get("text") or getattr(event, "text", "") or metadata.get("text"))
            match = re.fullmatch(_COMMAND_PATTERN, raw, re.DOTALL)
            args = match.group("args") if match else None
        command = _text(args).lower()
        if command in {"", "status"}:
            response = self._status_text(private)
        elif command == "help":
            response = f"{_DISPLAY_NAME}\n/watch 或 /watch status 查看监听状态\n/watch help 查看帮助\n任务与人工确认请在终端处理。"
        else:
            response = "当前仅支持 /watch status 和 /watch help，请在终端处理任务与人工确认。"
        try:
            sent = bool(stream_id) and await self.ctx.send.text(response, stream_id) is True
        except Exception as exc:
            logger.debug(f"发送监听状态失败：{exc}")
            sent = False
        return sent, "" if sent else response, True


def create_plugin() -> AgentWatchPlugin:
    """创建麦麦监工插件实例。"""
    return AgentWatchPlugin()
