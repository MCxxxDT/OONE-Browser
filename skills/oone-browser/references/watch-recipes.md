# oone-browser 通用零 LLM 页面变化监听配方

`oone-browser watch` 在本地以零大模型消耗的方式监听通用页面变化，并在防抖合并与跨进程自我静默过滤后触发外部回调（例如拉起一次单轮 Headless Coding Agent）。

## 1. 纯事件流输出（NDJSON，适合上层编排器管道消费）

```powershell
oone-browser watch --modes nav,title,dom_digest --debounce 1.5 --min-interval 5 --poll-interval 2
```

每次检测到真实外部变化时，向 `stdout` 输出一行脱敏后的 JSON 事件（不含页面原文与敏感查询参数）：

```json
{"event_id":"a1b2c3d4e5f6","profile":"default","cdp_port":9222,"sources":["title","dom_digest"],"url":"https://example.com/inbox","title":"(1) Inbox","previous_title":"Inbox","digest_changed":true,"occurred_at_utc":"2026-12-23T07:00:00+00:00","details":{"text_len":1420}}
```

## 2. 触发单轮外部命令（推荐 `--exec-json` 避免空格路径转义问题）

```powershell
oone-browser watch `
  --modes nav,title,dom_digest `
  --debounce 2.0 `
  --min-interval 10.0 `
  --quiet-tail 2.5 `
  --exec-json '["python", "handle_event.py"]'
```

- 回调进程通过 `stdin` 接收完整脱敏 `WatchEvent` JSON，同时注入环境变量：`OONE_BROWSER_EVENT_ID`、`OONE_BROWSER_PROFILE`、`OONE_BROWSER_CDP_PORT`、`OONE_BROWSER_SOURCES`。
- **跨进程自我静默**：回调进程运行期间及回调内执行的任意 `oone-browser click/type/scroll/navigate` 都会自动延长该 profile 的跨进程静默租约；静默窗结束瞬间 `watch` 会自动静默刷新页面基线，防止 Agent 自己的操作再次唤醒自己。

## 3. 可选通用网络信号模式

仅当页面通过实时 WebSocket 或异步 HTTP 更新且无可见文本变化时，可按需开启 `network` 模式并附带通用字节门槛或路径关键字：

```powershell
oone-browser watch --modes nav,title,dom_digest,network --min-bytes 128 --debounce 1.5
```
