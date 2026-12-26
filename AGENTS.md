# 仓库开发指南 (Agent Watch / 麦麦监工)

**麦麦监工（Agent Watch）** 是 MaiBot 的被动式外部会话监听扩展（plugin ID: `github.haoxiangxia.agent-watch`，目录名: `maibot_agent_watch`，类型: `extension`）。  
本插件接收宿主机 OMP、Antigravity（AGY）、Codex CLI 和 Claude Code 通过本地 Unix Socket 推送的生命周期事件，在异常、阻塞或结束时发送 QQ 私聊提醒，并提供 `/watch` 查询指令。任务执行和人工介入由用户在来源会话中处理。

---

## 文件职责

| 文件 | 职责 |
| --- | --- |
| `plugin.py` | 两节配置模型与旧配置迁移、桥接自动部署、私有 Unix Socket 服务端、会话状态机、异步通知队列、`/watch` 命令 |
| `renderer.py` | Markdown 结构化纯文本清洗、`file:///` 链接解析、自动分页与 Claude 风格暖纸 HTML 模板 |
| `maibot-bridge.ts` | OMP 原生扩展（部署至 `~/.omp/agent/extensions/maibot-bridge.ts`），50ms fail-open |
| `maibot-agy-hook.py` | AGY 生命周期 Hook（部署至 `~/.gemini/config/hooks/maibot-agy-hook.py` 并增量合并 `hooks.json`），100ms fail-open |
| `maibot-cli-hook.py` | Codex CLI 与 Claude Code 生命周期 Hook（通过 `--source` 选择来源），100ms fail-open，stdout 为 `{}` |
| `_manifest.json` | 插件元信息、版本与权限声明（`send.text`, `send.image`, `send.hybrid`, `render.html2png`, `chat.open_session`, `api.call`） |
| `config.example.toml` | 配置模板（`config.toml` 与 `config_back/`、`logs/` 均被 `.gitignore` 忽略，严禁提交） |
| `tests/` | Bun (`bridge.test.ts`) 与 pytest (`test_external_monitor.py`, `test_agy_monitor.py`, `test_cli_monitor.py`, `test_render.py`) 回归测试 |

---

## 核心约定

1. **版本同步**：发版时 `_manifest.json` 的 `version`、`AgentWatchConfig` 的默认 `config_version`、`config.example.toml`、`README.md` 标题与 `CHANGELOG.md` 顶部条目必须保持一致。
2. **协议 v3 与状态机边界**：
   - 所有跨端帧均带 `protocolVersion = 3`、`source`（`omp` / `agy` / `codex` / `claude`）、`instanceId`、`eventSeq`。OMP 携带 `turnSeq`，Codex 携带客户端提供的 `turn_id`，其余轮次依据起始事件递增。收到低版本帧时发送一次升级提醒。
   - **状态优先于投递**：IPC 接收循环内先同步校验并更新 `(source, session_id)` 状态，再放入有界队列异步读取有限摘要并投递私聊；只有投递确认成功后才记录去重与冷却。
3. **Socket 与文件安全**：
   - 默认路径优先使用 `$XDG_RUNTIME_DIR/maibot-agent-watch/bridge.sock`，回退 `~/.local/state/maibot-agent-watch/bridge.sock`。
   - 监听目录权限必须为 `0700`，Socket 为 `0600`，接入连接须通过 `SO_PEERCRED` 校验同 UID；`endpoint.json` 固定原子写入 `~/.local/state/maibot-agent-watch/endpoint.json`（`0600`）。
   - `watch_external_sessions` 总开关与 `watch_omp`、`watch_agy`、`watch_codex`、`watch_claude` 分来源开关默认为 `true`。关闭来源时跳过其部署和配置写入，忽略其帧与通知，并清理会话状态。
   - Codex 目标配置为 `~/.codex/hooks.json`，Claude Code 目标配置为 `~/.claude/settings.json`。合并时保留已有条目、其他设置与显式禁用标记，使用临时文件原子替换。
4. **隐私与群聊脱敏**：
   - `notify_user_id` 默认必须为空串 `""`。
   - `/watch` 在群聊及非接收人私聊场景下仅显示监听开关、绑定状态和各来源统计。会话 ID、本机工作目录及 Socket 文件路径只在 `notify_user_id` 本人私聊中显示；外部 Hook 自动部署也要求已配置有效的 `notify_user_id`。

---

## 回归验证命令

修改代码后必须在插件根目录跑通全部两套测试：

```bash
# 1. OMP 扩展桥接测试
bun test

# 2. 插件主体与 Python Hook 测试（禁用宿主第三方 pytest 插件自动加载，显式启用 pytest-asyncio）
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 /home/xiang/MaiBot/.venv/bin/python -B -m pytest -p no:cacheprovider -p pytest_asyncio.plugin -v tests/
```

> 注意：请勿把本地运行配置 `config.toml`、`config_back/`、`logs/`、`.pytest_cache/` 或 `__pycache__/` 纳入 Git 提交。
