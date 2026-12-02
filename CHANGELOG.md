# Changelog

## [2.0.0] - 2026-12-02

> 本版本从早期的 `maibot-omp-plugin`（v1.x）全面重构并更名为 **麦麦监工 (Agent Watch)**：彻底剥离宿主机沙盒任务执行链路，专注于多来源外部 AI 会话的轻量监听与即时提醒。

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
