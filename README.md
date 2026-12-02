# 麦麦监工 (Agent Watch) v2.0.0

> 让麦麦在后台替你盯着终端里的 AI 编程助手，任务做完了、报错了、被取消了，或者卡在等你点确认，第一时间私聊叫你。

**麦麦监工（Agent Watch）** 是 [MaiBot](https://github.com/Mai-with-u/MaiBot) 的外部会话被动监听扩展（插件 ID：`github.haoxiangxia.agent-watch`），目前支持 **OMP** 与 **Antigravity（AGY）** 两个来源。

它**不在 QQ 里启动沙盒或执行代码**——所有写代码、跑命令、回答提问和审批操作都留在你自己的终端或 IDE 里完成；插件只通过轻量本地桥接接收事件，把关键节点推送到你的 QQ 私聊。

---

## 核心功能

- **多来源状态提醒（QQ 私聊推送）**
  - `✅ 任务完成`：外部会话正常收尾时推送结果摘要。
  - `❌ 任务异常`：捕获模型或工具报错并附带问题摘要；持续出错时按冷却间隔去重提醒，避免刷屏。
  - `⚠️ 任务已取消 / 已中断`：主动 `Ctrl+C` 取消或异常中断时及时告知。
  - `⏳ 等待回答 / 等待工具审批`：触发 OMP `ask`、OMP 工具执行审批（`tool_approval_requested`）或 AGY `ask_question` 时立刻提醒你回去处理。
  - `⚠️ 桥接版本过旧`：旧会话连上新插件时仅提醒一次“请重启会话加载新版桥接”，不误报成功。
- **极简查询命令 `/watch`**
  - `/watch` 或 `/watch status`：查看监听总开关、Unix Socket 实际绑定状态、接收人配置状态，以及 OMP / AGY 当前活跃与等待中的会话数量。
  - **群聊脱敏保护**：群里只显示数量统计，不暴露本机会话 ID、工作目录和 Socket 路径；授权私聊下才显示最近活跃会话明细。
  - `/watch help`：显示简短命令说明。

---

## 目录结构

```text
maibot_agent_watch/
├── _manifest.json          # 插件清单（v2.0.0，extension 类型）
├── plugin.py               # 插件主体：配置迁移、桥接部署、Socket 服务端、状态机、私聊投递与 /watch 命令
├── maibot-bridge.ts        # OMP 原生扩展（插件加载时自动同步到 ~/.omp/agent/extensions/）
├── maibot-agy-hook.py      # AGY 生命周期 Hook（插件加载时自动同步到 ~/.gemini/config/hooks/）
├── config.example.toml     # 配置模板（复制为 config.toml 后修改）
├── tests/                  # Bun 与 pytest 回归测试
├── README.md
├── CHANGELOG.md
└── AGENTS.md
```

---

## 环境要求

- **系统**：Linux（依赖 Unix Domain Socket 与 `SO_PEERCRED` 同用户校验）
- **宿主**：MaiBot `1.3.0` – `1.4.x`、`maibot-plugin-sdk` `2.x`
- **外部桥接**：
  - 监听 OMP：需同一系统用户下运行 OMP（扩展超时上限 50ms，fail-open 不阻塞终端）
  - 监听 AGY：需系统具备 `python3`（Hook 总预算 100ms，异常或超时均输出 `{}` 并以 0 退出，不阻塞 AGY）

---

## 安装与上手

1. **放置插件目录**
   将仓库放入 MaiBot 的 `plugins/maibot_agent_watch/` 目录。

2. **配置通知接收人**
   复制 `config.example.toml` 为 `config.toml`（或在 MaiBot WebUI 插件管理页填写），至少配置好 `notify_user_id`（你的 QQ 号）：

   ```toml
   [plugin]
   enabled = true
   config_version = "2.0.0"

   [notification]
   watch_external_sessions = true
   bridge_socket_path = ""
   notify_user_id = "你的QQ号"
   max_notice_length = 200
   error_renotify_seconds = 300
   ```

   > `notify_user_id` 留空时，插件仍会正常监听并可通过 `/watch` 查询状态，只是不会往外发私聊通知。

3. **启动 MaiBot 并重启外部会话**
   - 加载 `github.haoxiangxia.agent-watch` 后，插件会自动把 [maibot-bridge.ts](maibot-bridge.ts) 部署到 `~/.omp/agent/extensions/maibot-bridge.ts`，并将 [maibot-agy-hook.py](maibot-agy-hook.py) 部署到 `~/.gemini/config/hooks/maibot-agy-hook.py`，同时增量合并 `~/.gemini/config/hooks.json`（保留你在 `hooks.json` 中的已有条目与 `enabled` 等自定义设置）。
   - 如果此前已经开着旧的 OMP 或 AGY 会话，重开一次它们就会加载新版桥接。

---

## 配置项说明

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `plugin.enabled` | `true` | 插件总开关（关闭后宿主不激活本插件） |
| `plugin.config_version` | `"2.0.0"` | 配置 schema 版本 |
| `notification.watch_external_sessions` | `true` | 是否开启本地监听与桥接自动部署；关闭后不监听也不改动全局 Hook 配置 |
| `notification.bridge_socket_path` | `""` | 自定义 Socket 路径；**推荐留空**，自动使用当前用户的私有安全目录 |
| `notification.notify_user_id` | `""` | 接收外部提醒的目标 QQ 号；留空则暂停私聊推送 |
| `notification.max_notice_length` | `200` | 每项通知摘要的字符上限；设为 `0` 时仅发送状态标题与会话标识 |
| `notification.error_renotify_seconds` | `300` | 持续出现同一异常时的再次提醒冷却（秒）；设为 `0` 表示每次都提醒 |

### 从旧版 `maibot_omp_plugin` 迁移

- 原有旧版 5 分节配置及早期扁平 `[omp]` 配置会在加载时自动迁移保留有效字段，多余的执行/沙盒分节会被安全忽略。
- 旧固定路径 `/tmp/maibot-omp-bridge.sock` 会自动迁移为留空，改由插件选择私有目录端点。

---

## 本地桥接与端点机制

- **默认私有路径**：优先监听 `$XDG_RUNTIME_DIR/maibot-agent-watch/bridge.sock`（例如 `/run/user/1000/maibot-agent-watch/bridge.sock`）；当运行时目录不可用时自动回退到 `~/.local/state/maibot-agent-watch/bridge.sock`。
- **安全边界**：监听目录权限强制 `0700`、Socket 文件权限 `0600`，每次接收连接时通过 `SO_PEERCRED` 校验对端 UID 必须为当前用户；卸载或热重载只清理本实例创建的 Socket inode。
- **跨进程端点发现**：插件成功绑定监听后，会原子写入 `~/.local/state/maibot-agent-watch/endpoint.json`。OMP 扩展与 AGY Hook 按以下优先级寻找端点：
  1. `MAIBOT_AGENT_WATCH_SOCKET` 环境变量
  2. `MAIBOT_OMP_SOCKET` 环境变量（兼容旧变量）
  3. `~/.local/state/maibot-agent-watch/endpoint.json`（需为 `0600` 普通文件）
  4. 默认私有路径
- **零阻塞 fail-open**：无论 MaiBot 是否在线、Socket 是否存在，OMP 扩展最多尝试 `50ms`、AGY Hook 最多尝试 `100ms`，超时或失败立即静默放行，绝不拖慢或卡死终端会话。

---

## 本地测试

在插件根目录下运行：

```bash
# 1. OMP 扩展桥接测试（Bun）
bun test

# 2. 插件主体、IPC 监听与 AGY Hook 测试（pytest）
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -p pytest_asyncio.plugin tests/
```

> 说明：Python 测试中 `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1` 用于避免宿主环境中其他第三方 pytest 插件干扰；端到端用例需要具备真实创建 Unix Domain Socket 的权限。

---

## 致谢与相关项目

- [MaiBot](https://github.com/Mai-with-u/MaiBot) & [MaiBot Plugin SDK](https://github.com/Mai-with-u/maibot-plugin-sdk)
- [OMP (oh-my-pi)](https://github.com/oh-my-pi/oh-my-pi)
- 许可证：[GPL-3.0-or-later](LICENSE)
