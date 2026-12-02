# 仓库开发指南 (Agent Watch / 麦麦监工)

**麦麦监工（Agent Watch）** 是 MaiBot 的被动式外部会话监听扩展（plugin ID: `github.haoxiangxia.agent-watch`，目录名: `maibot_agent_watch`，类型: `extension`）。  
本插件**不承担任何任务执行或沙盒调度**，只接收宿主机 OMP 与 Antigravity（AGY）通过本地 Unix Socket 推送的生命周期事件，在异常、阻塞或结束时发送 QQ 私聊提醒，并提供 `/watch` 查询指令。

---

## 文件职责

| 文件 | 职责 |
| --- | --- |
| `plugin.py` | 两节配置模型与旧配置迁移、桥接自动部署、私有 Unix Socket 服务端、会话状态机、异步通知队列、`/watch` 命令 |
| `maibot-bridge.ts` | OMP 原生扩展（部署至 `~/.omp/agent/extensions/maibot-bridge.ts`），50ms fail-open |
| `maibot-agy-hook.py` | AGY 生命周期 Hook（部署至 `~/.gemini/config/hooks/maibot-agy-hook.py` 并增量合并 `hooks.json`），100ms fail-open |
| `_manifest.json` | 插件元信息、版本与权限声明（`send.text`, `chat.open_session`, `api.call`） |
| `config.example.toml` | 配置模板（`config.toml` 与 `config_back/`、`logs/` 均被 `.gitignore` 忽略，严禁提交） |
| `tests/` | Bun (`bridge.test.ts`) 与 pytest (`test_external_monitor.py`, `test_agy_monitor.py`) 回归测试 |

---

## 核心约定

1. **版本同步**：发版时 `_manifest.json` 的 `version`、`AgentWatchConfig` 的默认 `config_version`、`config.example.toml`、`README.md` 标题与 `CHANGELOG.md` 顶部条目必须保持一致。
2. **协议 v3 与状态机边界**：
   - 所有跨端帧均带 `protocolVersion = 3`、`source`（`omp` / `agy`）、`instanceId`、`eventSeq`（及轮次序号）。收到低版本帧时仅做一次升级提醒，绝不误判为完成。
   - **状态优先于投递**：IPC 接收循环内先同步校验并更新 `(source, session_id)` 状态，再放入有界队列异步读取有限摘要并投递私聊；只有投递确认成功后才记录去重与冷却。
3. **Socket 与文件安全**：
   - 默认路径优先使用 `$XDG_RUNTIME_DIR/maibot-agent-watch/bridge.sock`，回退 `~/.local/state/maibot-agent-watch/bridge.sock`。
   - 监听目录权限必须为 `0700`，Socket 为 `0600`，接入连接须通过 `SO_PEERCRED` 校验同 UID；`endpoint.json` 固定原子写入 `~/.local/state/maibot-agent-watch/endpoint.json`（`0600`）。
   - 关闭监听（`watch_external_sessions = false`）时跳过桥接部署与 `hooks.json` 修改；开启时合并 `hooks.json` 不得覆盖用户已有条目或 `enabled = false` 设置。
4. **隐私与群聊脱敏**：
   - `notify_user_id` 默认必须为空串 `""`。
   - `/watch` 在群聊场景下只能输出统计数字，不得暴露会话 ID、本机工作目录或 Socket 文件路径。

---

## 回归验证命令

修改代码后必须在插件根目录跑通全部两套测试：

```bash
# 1. OMP 扩展桥接测试
bun test

# 2. 插件主体与 AGY Hook 测试（禁用宿主第三方 pytest 插件自动加载，显式启用 pytest-asyncio）
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 /home/xiang/MaiBot/.venv/bin/python -B -m pytest -p no:cacheprovider -p pytest_asyncio.plugin -v tests/
```

> 注意：请勿把本地运行配置 `config.toml`、`config_back/`、`logs/`、`.pytest_cache/` 或 `__pycache__/` 纳入 Git 提交。
