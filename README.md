# 麦麦监工 (Agent Watch) v2.1.1

> 让麦麦在后台替你盯着终端里的 AI 编程助手，任务做完了、报错了、被取消了，或者卡在等你点确认，第一时间私聊叫你。

**麦麦监工（Agent Watch）** 是 MaiBot 的外部会话被动监听扩展（插件 ID `github.haoxiangxia.agent-watch`），支持 **OMP**、**Antigravity（AGY）**、**Codex CLI** 和 **Claude Code**。 [MaiBot 项目](https://github.com/Mai-with-u/MaiBot)

它**不在 QQ 里启动沙盒或执行代码**——所有写代码、跑命令、回答提问和审批操作都留在你自己的终端或 IDE 里完成；插件只通过轻量本地桥接接收事件，把关键节点推送到你的 QQ 私聊。

---

## 核心功能

- **多来源状态提醒（QQ 私聊推送）**
  - `✅ 任务完成`：外部会话正常收尾时推送结果摘要。
  - `❌ 任务异常`：捕获模型或工具报错并附带问题摘要；持续出错时按冷却间隔去重提醒，避免刷屏。
  - `⚠️ 任务已取消 / 已中断`：主动 `Ctrl+C` 取消或异常中断时及时告知。
  - `⏳ 等待回答 / 等待工具审批`：外部会话上报交互提问、工具审批或 Claude Code 等待输入时，通过私聊提醒。
  - `⚠️ 桥接版本过旧`：旧会话连上新插件时仅提醒一次“请重启会话加载新版桥接”，不误报成功。
- **智能自适应暖纸风渲染（默认 `auto`）**
  - 简短纯文本通知直接清洗后秒发，保留换行、方便复制与搜索。
  - 内容超过 200 字或包含复杂 Markdown（代码块、表格、标题、列表、引用）时，复用宿主 `render.html2png` 渲染为 Claude 网页版风格的暖纸风 PNG 卡片并通过 `send.hybrid` 图文发出。
  - 自动支持 `file:///` 链接样式（暖陶土色下划线）、多页自动分页（默认每页 1700 字、最多 5 页，跨页自动闭合/重开代码块与重复表头）、单排页眉工作区名（仅末尾目录名）以及页脚任务用时（`1 h 05 m 06 s` 格式；AGY 优先取 `transcript.jsonl` 中的 `USER_INPUT` 时间戳）。
  - 渲染或图文发送失败时自动多级降级为逐条发图、NapCat 图文或结构化纯文本。
- **极简查询命令 `/watch`**
  - `/watch` 或 `/watch status` 显示总开关、Unix Socket 绑定状态、接收人配置情况，以及四个来源各自的开关、活跃会话数和等待会话数。
  - 群聊及非接收人私聊仅显示开关和数量统计；仅 `notify_user_id` 本人私聊时会显示活跃会话 ID、工作目录与 Socket 路径。
  - `/watch help`：显示简短命令说明。

---

## 目录结构

```text
maibot_agent_watch/
├── _manifest.json          # 插件清单（v2.1.1，extension 类型）
├── plugin.py               # 插件主体：配置迁移、桥接部署、Socket 服务端、状态机、私聊投递与 /watch 命令
├── renderer.py             # Markdown 结构化纯文本清洗、自动分页与暖纸风 HTML 卡片模板
├── maibot-bridge.ts        # OMP 原生扩展（插件加载时自动同步到 ~/.omp/agent/extensions/）
├── maibot-agy-hook.py      # AGY 生命周期 Hook（插件加载时自动同步到 ~/.gemini/config/hooks/）
├── maibot-cli-hook.py      # Codex CLI 和 Claude Code 的命令 Hook
├── config.example.toml     # 配置模板（复制为 config.toml 后修改）
├── tests/                  # Bun 与 pytest 回归测试
├── README.md
├── CHANGELOG.md
└── AGENTS.md
```

---

## 环境要求

- **系统**：Linux（依赖 Unix Domain Socket 与 `SO_PEERCRED` 同用户校验）
- **宿主**：MaiBot `1.3.0` – `1.5.x`、`maibot-plugin-sdk` `2.x`
- **外部桥接**：
  - 外部会话与 MaiBot 以同一系统用户运行。OMP 扩展的发送预算为 50ms。
  - AGY、Codex CLI 和 Claude Code 需要可用的 `python3` 与支持相应命令 Hook 的版本。Hook 转发预算为 100ms，输出 `{}` 并以退出码 `0` 结束。

---

## 安装与上手

1. **放置插件目录**
   将仓库放入 MaiBot 的 `plugins/maibot_agent_watch/` 目录。

2. **配置通知接收人**
   复制 `config.example.toml` 为 `config.toml`（或在 MaiBot WebUI 插件管理页填写），至少配置好 `notify_user_id`（你的 QQ 号）：

   ```toml
   [plugin]
   enabled = true
   config_version = "2.1.1"

   [notification]
   watch_external_sessions = true
   watch_omp = true
   watch_agy = true
   watch_codex = true
   watch_claude = true
   bridge_socket_path = ""
   notify_user_id = "你的QQ号"
   max_notice_length = 200
   error_renotify_seconds = 300
   render_mode = "auto"
   max_image_length = 1700
   ```

   > `notify_user_id` 留空时，插件仍会正常监听并可通过 `/watch` 查询状态，只是不会往外发私聊通知。

3. **启动 MaiBot 并重新打开外部会话**
   - 插件仅在配置了有效的 `notify_user_id`（纯数字 QQ 号）后，才会部署已开启来源的桥接脚本并增量合并外部配置。启用此前关闭的来源或首次填写接收人时，配置热更新会自动完成部署。
   - 增量合并会保留用户已有 Hook、设置与禁用标记。Codex CLI 若提示 Hook 尚未受信任，可在 `/hooks` 中检查并确认麦麦监工的命令。

   | 来源 | 部署脚本 | 增量合并的配置 |
   | --- | --- | --- |
   | OMP | `~/.omp/agent/extensions/maibot-bridge.ts` | 扩展目录自动加载 |
   | AGY | `~/.gemini/config/hooks/maibot-agy-hook.py` | `~/.gemini/config/hooks.json` |
   | Codex CLI | `~/.codex/hooks/maibot-cli-hook.py` | `~/.codex/hooks.json` |
   | Claude Code | `~/.claude/hooks/maibot-cli-hook.py` | `~/.claude/settings.json` |

---

## 配置项说明

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `plugin.enabled` | `true` | 插件总开关（关闭后宿主不激活本插件） |
| `plugin.config_version` | `"2.1.1"` | 配置 schema 版本 |
| `notification.watch_external_sessions` | `true` | 外部监听总开关。关闭时暂停所有来源的监听、通知和自动部署 |
| `notification.watch_omp` | `true` | 监听 OMP 并部署 OMP 扩展 |
| `notification.watch_agy` | `true` | 监听 Antigravity 并部署 AGY Hook |
| `notification.watch_codex` | `true` | 监听 Codex CLI 并部署 Codex Hook |
| `notification.watch_claude` | `true` | 监听 Claude Code 并部署 Claude Code Hook |
| `notification.bridge_socket_path` | `""` | 自定义 Socket 路径；**推荐留空**，自动使用当前用户的私有安全目录 |
| `notification.notify_user_id` | `""` | 接收外部提醒的目标 QQ 号；留空则暂停私聊推送 |
| `notification.max_notice_length` | `200` | 每项通知摘要的字符上限；设为 `0` 时仅发送状态标题与会话标识 |
| `notification.error_renotify_seconds` | `300` | 持续出现同一异常时的再次提醒冷却（秒）；设为 `0` 表示每次都提醒 |
| `notification.render_mode` | `"auto"` | 通知渲染模式：`auto`（复杂 Markdown 或超 200 字出暖纸图）、`image`（始终出图）、`text`（仅结构化纯文本） |
| `notification.max_image_length` | `1700` | 每页图片卡片正文的字符上限（超出自动分页，最多 5 页） |

总开关开启时，四个来源的开关分别生效。热关闭某个来源会清除该来源的会话状态和待投递提醒，跳过其脚本部署与配置写入。四个来源全部关闭时，插件释放监听 Socket。

### 从旧版 `maibot_omp_plugin` 迁移

- 原有旧版 5 分节配置及早期扁平 `[omp]` 配置会在加载时自动迁移保留有效字段，多余的执行/沙盒分节会被安全忽略。
- 旧固定路径 `/tmp/maibot-omp-bridge.sock` 会自动迁移为留空，改由插件选择私有目录端点。

---

## 本地桥接与端点机制

- **默认私有路径**：优先监听 `$XDG_RUNTIME_DIR/maibot-agent-watch/bridge.sock`（例如 `/run/user/1000/maibot-agent-watch/bridge.sock`）；当运行时目录不可用时自动回退到 `~/.local/state/maibot-agent-watch/bridge.sock`。
- **安全边界**：监听目录权限强制 `0700`、Socket 文件权限 `0600`，每次接收连接时通过 `SO_PEERCRED` 校验对端 UID 必须为当前用户；卸载或热重载只清理本实例创建的 Socket inode。
- **跨进程端点发现**：插件成功绑定监听后，会原子写入 `~/.local/state/maibot-agent-watch/endpoint.json`。四个来源的桥接按以下优先级寻找端点：
  1. `MAIBOT_AGENT_WATCH_SOCKET` 环境变量
  2. `MAIBOT_OMP_SOCKET` 环境变量（兼容旧变量）
  3. `~/.local/state/maibot-agent-watch/endpoint.json`（需为 `0600` 普通文件）
  4. 默认私有路径
- **Fail-open**：OMP 扩展最多尝试 `50ms`。Python Hook 共用 `100ms` 预算完成有界 stdin 读取、JSON 解析、端点发现和 Socket 发送。端点不可用、输入无效或超时时静默放行。

### Codex CLI 与 Claude Code 的 Hook

本机 Codex CLI `0.173.0` 的 `hooks/list` 验证了 `hooks.json` 的 `hooks → 事件 → 匹配组 → hooks` 结构。匹配组可带 `matcher`，命令处理器使用 `type: "command"`、`command`、`timeout`。从同一二进制提取的事件 Schema 包含以下字段。stdout Schema 把决策字段留空或设为可选，并在支持 `continue` 的事件中默认继续。桥接始终写出 `{}` 并以 `0` 退出，因此允许终端按原有流程完成审批、交互和收尾。

| Codex 事件 | 内嵌 stdin Schema 的事件字段 |
| --- | --- |
| `SessionStart` | `source` 为 `startup`、`resume`、`clear`、`compact` 或 `fork` |
| `UserPromptSubmit` | `prompt`、`turn_id` |
| `PreToolUse` / `PostToolUse` | `tool_name`、`tool_input`、`tool_use_id`、`turn_id`，后者另有 `tool_response` |
| `PermissionRequest` | `tool_name`、`tool_input`、`turn_id`，桥接用工具名和输入生成匹配键 |
| `Stop` | `stop_hook_active`、可为 `null` 的 `last_assistant_message`、`turn_id` |
| `Interrupt` / `SessionEnd` | 前者带 `turn_id` 并结算为取消，后者带 `reason` 并清理会话 |

上述事件均带 `hook_event_name`、`session_id`、`cwd`、`transcript_path`。`Stop` 按正常终态处理，若客户端提供结构化 `error` 或 `stop_reason` 则采用相应状态。`stop_hook_active` 表示其他 Hook 触发过续跑，桥接仍转发 `Stop`。没有收到结算事件的会话会在关闭或过期时清理。 [Codex Hooks 文档](https://developers.openai.com/codex/hooks)

Claude Code 使用 `settings.json` 顶层 `hooks`。`UserPromptSubmit` 开始新轮次，`PreToolUse` 和 `PostToolUse` 按调用 ID 跟踪 `AskUserQuestion`，普通工具的 `PostToolUse` 也可结束对应审批。`PermissionRequest` 和 `Notification` 提供审批及等待提醒，包括 `permission_prompt`、`idle_prompt` 与 `elicitation_dialog`。`Stop`、`StopFailure` 和 `SessionEnd` 分别用于结算、报告错误和清理会话。缺少工具调用 ID 时，桥接用工具名与输入配对，仍未解除的等待由新轮次、终态或会话关闭清理。 [Claude Code Hooks 文档](https://code.claude.com/docs/en/hooks)

---

## 本地测试

在插件根目录下运行：

```bash
# 1. OMP 扩展桥接测试（Bun）
bun test

# 2. 插件主体、IPC 监听与 Python Hook 测试（pytest）
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -p pytest_asyncio.plugin tests/
```

> `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1` 避免宿主环境的第三方 pytest 插件干扰。沙盒拒绝绑定 Unix Socket 时，pytest 会标记跳过依赖真实 IPC 的用例。

---

## 致谢与相关项目

- [MaiBot](https://github.com/Mai-with-u/MaiBot) & [MaiBot Plugin SDK](https://github.com/Mai-with-u/maibot-plugin-sdk)
- [OMP (oh-my-pi)](https://github.com/oh-my-pi/oh-my-pi)
- 许可证：[GPL-3.0-or-later](LICENSE)
