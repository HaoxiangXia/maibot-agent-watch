# Changelog

## [2.1.1] - 2026-12-26

### 安全与稳定性修复

- **收紧 `/watch` 私聊权限边界**：查询详细状态（宿主机 Socket 路径、活跃会话 ID 与工作目录 `cwd`）现在要求同时满足「私聊」且「发送者 QQ 等于已配置的 `notify_user_id`」；其他私聊与群聊一律仅返回脱敏统计。
- **外部 Hook 自动部署门控**：插件加载时若 `notify_user_id` 为空或格式无效，不再自动写入 `~/.omp`、`~/.gemini`、`~/.codex`、`~/.claude` 等外部工具配置；用户配置有效 `notify_user_id` 后通过热更新自动完成部署。
- **依赖声明与 CI 纳入发布**：包含 `_manifest.json` / `requirements.txt` 中的显式 `markdown-it-py` 与 `Pygments` 依赖声明、缺依赖单次告警并直接回退纯文本、五文件版本一致性单测及 GitHub Actions CI。

## [2.1.0] - 2026-12-24

### 新增与优化

- **智能自适应暖纸风渲染（`renderer.py`）**
  - 新增 `notification.render_mode`（默认 `"auto"`，可选 `"auto"` / `"image"` / `"text"`）：在 `auto` 模式下，正文超过 200 字或包含代码块、表格、标题、列表、引用时渲染为暖纸风 PNG 卡片；其余简短消息走结构化纯文本清洗，保留换行且便于复制搜索。
  - 采用 Claude 网页版风格的纯色暖纸（`#FAF9F5`）排版：衬线正文 + 无衬线元信息与学术三线表（无竖线）+ 低饱和印刷语法高亮（复用 `markdown-it-py` 与 `Pygments` 离线高亮，禁用原始 HTML 解析）。
  - 修复 `file:///` Markdown 链接被 `markdown-it-py` 默认拦截导致样式丢失的问题，兼容嵌套反引号写法与含空格路径，统一渲染为暖陶土色下划线链接样式；纯文本模式同步优化嵌套链接清洗。
- **自动分页与放宽上游长度上限**
  - 新增 `notification.max_image_length`（默认 `1700`），长回复按段落、表格与代码块自动切分为多张暖纸图（最多 5 页），跨页自动闭合/重开代码块并重复表头。
  - 在保持 16 KB 帧上限不变的前提下，将 OMP 与 Codex/Claude 桥接的正文上限放宽至 4000 字（CLI 异常放宽至 1000 字），AGY 预览读取放宽至 8000 字。
- **页眉工作区名与任务用时统计**
  - 左上角单排展示「工作区末尾目录名 · 来源 · 会话 ID」，三项采用一致的浅色常规字重，避免暴露完整本机路径且不换行。
  - 右下角展示本轮任务用时（`1 h 05 m 06 s` / `5 m 06 s` / `6 s`）；AGY 优先从 `transcript.jsonl` 尾部提取最近一条 `USER_EXPLICIT / USER_INPUT` 时间戳计算端到端耗时，解决规划与执行多阶段切换导致计时偏短的问题，找不到时自动回退至内存计时。
- **多级投递降级**
  - `_manifest.json` 补充 `send.image`、`send.hybrid`、`render.html2png` 能力声明，宿主兼容上限扩展至 `1.5.99`。
  - 发送链路按 `send.hybrid` → `send.text` + `send.image`（无 `stream_id` 时走 NapCat 图文）→ 结构化纯文本自动降级，确保通知不丢失。
- **测试**
  - 新增 `tests/test_render.py` 回归测试，覆盖渲染路由、纯文本清洗、`file:///` 链接与 XSS 拦截、跨页代码块/表格分页、多页投递降级、工作区名、单排页眉与 AGY 端到端耗时追踪。

## [2.0.0] - 2026-12-02

> 本版本从早期的 `maibot-omp-plugin`（v1.x）全面重构并更名为 **麦麦监工 (Agent Watch)**：彻底剥离宿主机沙盒任务执行链路，专注于多来源外部 AI 会话的轻量监听与即时提醒。

### Codex CLI、Claude Code 与分来源开关

- 新增 Codex CLI 与 Claude Code 命令 Hook，接入会话、轮次、提问、工具审批和终态。两个来源沿用协议 v3 与私有端点发现，转发共用 100ms 预算，始终返回 `{}` 并以 `0` 退出。
- 为开启的来源自动部署脚本并原子合并 `~/.codex/hooks.json` 或 `~/.claude/settings.json`，保留已有 Hook、禁用标记和其他配置。
- 在 `[notification]` 增加 `watch_omp`、`watch_agy`、`watch_codex`、`watch_claude`，默认开启，继续受 `watch_external_sessions` 总开关控制。热关闭会清理对应会话并取消待投递提醒，`/watch` 显示四个来源的开关与统计。
- 增加 CLI 事件映射、转发超时、增量部署、四来源并存和热关闭的回归测试。

### 全新定位与破坏性变更

- **项目与标识重命名**
  - 中文名：**麦麦监工**，英文名：**Agent Watch**
  - 插件 ID 变更为 `github.haoxiangxia.agent-watch`，插件类型调整为 `extension`，推荐安装目录为 `plugins/maibot_agent_watch/`
  - 命令入口从 `/omp` 切换为极简 `/watch`（支持 `/watch`、`/watch status`、`/watch help`），并在群聊下自动对会话 ID、工作目录与 Socket 路径脱敏
- **彻底移除沙盒与远程执行能力**
  - 删除 Bubblewrap (`bwrap`) 沙盒启动、Ephemeral RPC-UI 双向驱动、看门狗、`ask_future` 交互注入、工作区快照与文件回传、QQ 合并转发卡片（及硬编码机器人 QQ）以及跨环境互斥锁
  - 移除 `/omp <任务>`、`/omp a`、`/omp stop`、`/omp resume`、`/omp export` 指令与 `[runtime]`、`[security]`、`[execution]` 配置卡片
- **配置精简与向后迁移**
  - 配置收敛为 `[plugin]` 与 `[notification]` 两节，默认 `notify_user_id` 改为空串 `""`，移除未接线的自动导出开关
  - 修复旧版 5 分节及早期扁平 `[omp]` 配置迁移，显式保留 `false`、`0` 与空串，不再破坏原配置或重新打开已关闭的监听

### 多来源监听加固与 Bug 修复

- **OMP 桥接重构（协议 v3）**
  - 改用 `agent_start` / `message_end` / `turn_end` 采集当前轮次助手消息并结合 `agent_end.willContinue` 结算，彻底解决上下文中残留的历史 `429` 报错污染后续成功轮次的问题
  - 仅依据结构化错误字段与已核实的中断标记判定结果，移除基于正文的 `** Error:` 字符串猜错
  - 新增订阅 `tool_approval_requested` / `tool_approval_resolved`（工具审批阻塞提醒）以及 `session_switch` / `session_shutdown` 状态清理
  - 修复发送定时器与 Socket 创建竞态，限制单帧大小，保持 50ms fail-open
- **AGY Hook 重构（协议 v3）**
  - 接入 `PreInvocation` 作为每轮工作起点；`Stop` 结算改以 `fullyIdle` 判定是否仍有后台续跑，修复 `continuationActive = true` 导致漏发完成通知与会话长期卡死的问题
  - `ask_question` 改为按 `toolCall.id` 与 `questions[].question` 精确提取，移除盲目递归文本搜刮
  - 使用统一 `100ms` 截止时间覆盖有界 `stdin` 读取、JSON 解析、端点发现与 Socket 发送
- **私有 Socket、端点自动发现与异步投递解耦**
  - 默认 Socket 迁出 `/tmp`，改用 `$XDG_RUNTIME_DIR/maibot-agent-watch/bridge.sock`（回退 `~/.local/state/maibot-agent-watch/bridge.sock`），目录 `0700`、Socket `0600`、接入校验 Linux `SO_PEERCRED` UID，卸载/重载仅清理本实例持有的 inode
  - 绑定成功后原子写入 `~/.local/state/maibot-agent-watch/endpoint.json`，两端按 `MAIBOT_AGENT_WATCH_SOCKET` → `MAIBOT_OMP_SOCKET` → `endpoint.json` → 默认私有路径解析，实现自定义路径三端同步与平滑热切换
  - 监听状态按 `(source, session_id)` 与实例/轮次代次聚合，并引入 TTL 自动清理；状态更新在接收端同步落定，摘要提取与私聊投递通过有界队列异步执行，杜绝迟到终态覆盖新一轮状态
  - 去重与异常冷却仅在私聊确认投递成功后记录，避免 QQ 临时发送失败吞掉后续有效重试；私聊回退改用 `ctx.chat.open_session` 与只读 `asyncio.to_thread` 查询
  - `watch_external_sessions = false` 时不再写入全局桥接与 `hooks.json`；合并 `hooks.json` 保留用户自定义设置及显式禁用标记
- **全面回归测试**
  - 重写并扩充 `tests/bridge.test.ts`、`tests/test_external_monitor.py` 与 `tests/test_agy_monitor.py`，完整覆盖协议 v3、历史 429 隔离、工具审批阻塞、AGY Hook 时序、Socket 权限与热切换、配置迁移、群聊脱敏与乱序投递并发
