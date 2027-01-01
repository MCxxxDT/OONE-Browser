# oone-browser 7×24 零 LLM 页面变化监听配方（v0.14.0）

`oone-browser watch` 在本地以零大模型消耗的方式监听通用页面变化，支持**后台标签锁定并发值守**、**局部区域/元素/标题精准过滤防误报**、**WebSocket 帧内存过滤（绝不回显原文）**、**脱敏局部变化摘要与串行队列控制**，以及**长跑保活、断线自动重连与健康告警**。

## 1. 后台锁定标签页 + 局部防误报 + 脱敏变化摘要（推荐 7×24 挂机基线）

通过 `--tab <target_id>` 或 `--url-pattern <substring|glob>` 锁死某个后台标签页（不切换前台活动标签，可同时在多个标签页分别挂起独立监听进程互不干扰），再配合 `--region` / `--selector` / `--title-regex` 屏蔽全页倒计时与轮播广告噪声：

```powershell
oone-browser watch `
  --url-pattern "*inbox*" `
  --modes title,dom_digest `
  --selector "#unread-list" `
  --region 0,60,360,720 `
  --title-regex "\((\d+)\)" `
  --include-region-diff `
  --debounce 1.5 `
  --min-interval 5 `
  --poll-interval 2 `
  --exec-json '["python", "handle_event.py"]'
```

- **`--include-region-diff` 安全护栏**：仅在同时指定了 `--region` 或 `--selector` 时允许开启（绝不输出整页正文），事件 `details.region_diff` 包含经严格脱敏后的 `{before, after, added}` 短摘要，便于轻量前置脚本先做 0 Token 预判再决定是否唤醒大模型。
- **跨进程自我静默**：回调进程运行期间及回调内执行的任意 `oone-browser click/type/scroll/navigate` 都会自动延长该 profile 的静默租约；静默窗结束瞬间 `watch` 自动刷新基线，避免自己唤醒自己。

## 2. 事件输出结构（`change` 与 `health` 双类型 NDJSON）

未指定 `--exec` / `--exec-json` 时，每次检测到真实外部变化均向 `stdout` 输出一行脱敏 `WatchEvent` JSON：

```json
{
  "event_id": "a1b2c3d4e5f6",
  "event_kind": "change",
  "profile": "default",
  "cdp_port": 9222,
  "target_id": "TAB_1234",
  "sources": ["title", "dom_digest"],
  "url": "https://example.com/inbox",
  "title": "(2) Inbox",
  "previous_title": "(1) Inbox",
  "digest_changed": true,
  "occurred_at_utc": "2026-12-27T08:00:00+00:00",
  "details": {
    "text_len": 48,
    "title_match": "2",
    "previous_title_match": "1",
    "region_diff": {"before": "Unread: 1", "after": "Unread: 2 Hello", "added": "2 Hello"}
  }
}
```

回调进程通过 `stdin` 接收完整 JSON，并注入环境变量：`OONE_BROWSER_EVENT_ID`、`OONE_BROWSER_EVENT_KIND`、`OONE_BROWSER_PROFILE`、`OONE_BROWSER_CDP_PORT`、`OONE_BROWSER_TARGET_ID`、`OONE_BROWSER_SOURCES`。

## 3. WebSocket / 网络推送帧过滤（去心跳、绝不泄露原文）

在不启用 `Runtime.enable` 的前提下，监听 CDP `Network.webSocketFrameReceived` 与 HTTP 响应，可在内存中直接按通道地址与关键字过滤心跳包，且**严禁将原始推送内容写入事件或日志**：

```powershell
oone-browser watch `
  --url-pattern "*chat*" `
  --modes network,title `
  --ws-url-contains "push" `
  --payload-contains '"type":"message"' `
  --payload-exclude '"type":"pong"' `
  --payload-exclude "heartbeat" `
  --min-bytes 24 `
  --debounce 1.0 `
  --exec-json '["python", "handle_push.py"]'
```

## 4. 溢出策略控制（`--overflow coalesce|queue`）

- **`--overflow coalesce`（默认）**：回调执行期间到达的新信号自动合并，待当前回调结束后只触发一次最新状态，适合绝大多数界面盯屏场景。
- **`--overflow queue --max-queue-size 32`**：回调执行期间到达的防抖批次按到达顺序入有界队列，单飞串行逐条投递（绝不并发踩踏），队列满时丢弃最旧一条并在 `details.dropped_queued_events` 中汇报。

## 5. 7×24 长跑保活、断线自动重连与健康告警（`--keep-alive` / `--auto-reconnect` / `--on-health-exec`）

遇到后台标签休眠、网络抖动断连、标签页被关闭、会话过期跳回登录页或弹出人机验证框时，发出独立的 `event_kind: "health"` 告警事件（`sources` 为 `cdp_disconnected`、`tab_closed`、`reconnected`、`session_expired`、`captcha_detected` 之一），方便外层第一时间推飞书/微信/桌面通知叫人工接管：

```powershell
oone-browser watch `
  --url-pattern "*workspace*" `
  --modes nav,title,dom_digest `
  --selector ".unread-panel" `
  --include-region-diff `
  --overflow coalesce `
  --keep-alive `
  --keep-alive-interval 45 `
  --auto-reconnect `
  --reconnect-backoff 2.0 `
  --max-reconnect-attempts 0 `
  --exec-json '["python", "handle_message.py"]' `
  --on-health-exec-json '["python", "alert_human.py"]'
```

> **安全边界**：`session_expired` 与 `captcha_detected` 均为只读通用健康提醒信号，用于及时呼叫人工介入，工具绝不尝试绕过登录认证或人机验证。

## 6. 人工接管无感续盯 + 0 Token 事件唤醒外部 Agent（Hermes 式单轮唤醒）

- **人工接管不崩不退**：`oone-browser watch` 默认 `--on-pause wait`；7×24 挂机期间如果用户点击浏览器或主动点「接管」，`watch` 不再报错退出，而是 0 Token 原地静默挂起并维持「已接管」心跳；用户点「交回」后自动刷新基线（忽略人工操作期间的改动）并无缝恢复盯屏。被动挂机期间不亮假“工作中”蓝框。
- **最后 1 米 0 Token 过滤 + 单轮唤醒 Agent**：配合 `--wake-router-json`（前置 0 Token 过滤脚本，如业务 `watch-router.mjs`，输出 `{"should_wake_agent": true|false}`）与 `--wake-exec-json`（支持 `{prompt}` 与 `{event_file}` 占位符，纯 `exec` 无 shell 注入，页面文本自动用 `<<<UNTRUSTED_PAGE_DATA>>>` 隔离），没消息 0 Token 挂机，有真实新消息单轮拉起轻量外部 Agent 回完即退：

```powershell
oone-browser watch `
  --url-pattern "*chat*" `
  --modes title,dom_digest `
  --region 40,120,370,640 `
  --include-region-diff `
  --keep-alive --auto-reconnect `
  --wake-router-json '["node", "watch-router.mjs", "--cooldown-sec", "15"]' `
  --wake-exec-json '["claude", "-p", "{prompt}"]' `
  --wake-cooldown 15 `
  --wake-on-health
```

- 常见外部 Agent 唤醒命令替换：
  - Claude Code：`--wake-exec-json '["claude", "-p", "{prompt}"]'`
  - Codex CLI：`--wake-exec-json '["codex", "exec", "{prompt}"]'`
  - 自定义网关/飞书通知脚本：`--wake-exec-json '["python", "notify_or_wake.py", "--event", "{event_file}"]'`（脚本可读取 JSON 文件或 `stdin` + `OONE_BROWSER_WAKE_*` 环境变量）。
