---
name: oone-browser
description: >-
  面向多模态 Coding Agent 的跨平台原生 CDP 浏览器工具与操作纪律：零 Runtime.enable 隔离世界防风控、
  默认热守护低延迟、紧凑 AX 快照/增量回传/局部扫描省 Token、拟人键鼠拖拽与单进程 batch、
  多标签分槽隔离、原生零 DOM 覆盖层与零 Token 人工接管、0 Token 固定流程配方及 7×24 变化监听。
metadata:
  version: "0.14.0"
  owner: OONE
---

# oone-browser

坚持**原厂 Chrome/Edge/Brave/Arc + 零 `Runtime.enable` 隔离世界 + 原生拟人键鼠 + 极致速度与低 Token**。配套独立拟人输入规范见 [`skills/human-browser-input/`](../human-browser-input/SKILL.md)。

## 极速低 Token 四板斧（默认首选）

1. **开启精简文本回包（`-c` 砍掉 ~75% 回包词元）**：Agent 通过终端调用时一律加 `-c`（或 `--compact`，或在 shell 中预设 `OONE_BROWSER_COMPACT=1`），省掉冗余 JSON 外壳与转义税，完整保留 `@eN`、增量变化、接管恢复、弹窗、新标签与加密字体框（脚本解析需要标准 JSON 时不加 `-c` 或传 `--no-compact`）。
2. **免手动默认热守护（~5× 提速）**：运行 `oone-browser -c start`（或任意已连接会话命令）会自动拉起本机轻量守护并复用热连接（无需手动 `daemon start`）；`stop` 时自动干净退出（`--no-daemon` 或 `OONE_BROWSER_NO_AUTO_DAEMON=1` 可绕过）。接管 Chrome 136+ `chrome://inspect/#remote-debugging` 同样自动复用单连接（仅点 1 次“允许”）。MCP 客户端优先用超薄 5 工具聚合模式 `oone-browser mcp --toolsets minimal`（独立互斥预设，比 `core` 再省 ~69% Schema 词元且默认精简文本回包、零冷启）。
3. **操作顺带回传变化（`--with-diff` 砍半调用数）**：`click` / `drag` / `type` / `key` / `scroll` / `batch` 均支持 `--with-diff`，在同一次调用内返回结果 + `[PAGE DELTA]` 差异并刷新缓存 `@eN`，**不要在每次点击/输入后再单独补一次 `snapshot`**。
4. **最小范围感知（能读不截、能增量不全量）**：
   - 首次全量 `snapshot` 后，同页观察一律 `snapshot --since last`（跨区 `@eN` 稳定并感知正文变化 `[CONTENT]`，省 80%–90% 词元）；只看弹窗/表单卡片时加 `--selector <css>` 或 `--region x,y,w,h`。
   - 读正文/详情栏/表格优先 `read --region x,y,w,h`；仅在 Canvas、SVG 或排版核验时直接拿快照 `[VISUAL]` / `[PUA]` 给出的 `[x,y,w,h]` 调 `screenshot --clip x,y,w,h --format jpeg --quality 85`（避免整页截大图）。
   - 等待动态新消息/异步变化时，优先用 `wait_change`（支持 `selector`/`region` 零轮询直出新增行，最长支持 660s 长监听），避免反复调 `read` 消耗大模型轮次。
   - 出现 `font_obfuscation_detected: true` 时，直接拿返回的 `pua_spans[*].bbox` 传给 `screenshot --clip` 微裁识图，切勿整页截屏。

## 单进程多步 `batch` 精准 Schema（严防猜错字段）

凡同一页面可连续规划的动作一律合并为一次 `oone-browser batch --with-diff`（批内 `pace: auto` 自动紧凑节拍；Windows 含中文优先写 UTF-8 JSON 文件传 `--steps-file`，长文本传 `--text-file`/`--stdin`）：

```json
[
  {"op": "click", "ref": "e3", "dialog_policy": "accept"},
  {"op": "type", "ref": "e5", "text": "hello", "clear": true},
  {"op": "drag", "ref": "e6", "dx": 180},
  {"op": "click", "ref": "e7", "hold_ms": 1500},
  {"op": "hover", "ref": "e8", "dwell_ms": 200},
  {"op": "scroll_to_text", "ref": "e9", "contains": "目标条目", "click_matched": true},
  {"op": "click", "match": {"role": "button", "name_contains": "关闭"}, "optional": true},
  {"op": "click", "match": {"role": "button", "name": "提交"}, "if_text": "就绪"},
  {"op": "upload", "file": "sample.txt", "selector": "input[type=file]"},
  {"op": "wait_text", "contains": "已完成", "timeout": 5},
  {"op": "wait", "seconds": 0.5},
  {"op": "read", "region": [400, 60, 820, 640]},
  {"op": "snapshot", "since": "last", "selector": "#result-card"}
]
```

> **字段铁律**：操作名固定为 `op`（非 `action`）；`scroll_to_text` 用 `contains`（非 `text`，容器内自动防过冲步长，加 `click_matched: true` 找到即拟人点击）；`wait` 用 `seconds`（非 `ms`）；语义 `match` 默认开启 `auto_scroll: true`（跨屏不在视口时自动拟人滚入视野并重扫，无需因滚动拆批）；`optional: true` 遇未命中自动跳过不中断整批，`if_text`/`if_not_text` 按页面文字条件执行；点击弹出新标签可加 `follow_new_tab: true`；非可选子步失败时外层统一返回 `ok: false`。

## 核心操作与安全红线

1. **先复用、多标签隔离、不抢焦点**：先用只读 `status` 查活再 `start`；多标签快照按 `target_id` 自动分槽，后台定向操作一律传 `--tab <id>`，关闭标签用 `tab close <id>`；日常操作严禁无故 `show` 抢占前台焦点。
2. **严禁非点击式 URL 新开标签**：进站后禁止 `navigate --new-tab`（默认硬拦截 `NEW_TAB_BLOCKED`），站内切换必须点击页面元素；`navigate` 支持 `--wait-until auto|complete|interactive|domcontentloaded|snapshot-ready`。
3. **弹窗遮罩与滚动容器防踩坑**：`snapshot` 顶部出现 `[OVERLAY]` 先点浮层关闭/确认键；不带 `--ref/--x/--y` 的 `scroll` 会滚当前指针所在容器（滚整页请显式传空白坐标）；有状态提交结果不确定时严禁盲目重试。
4. **节拍、文件、状态与诊断**：默认 `--pace auto`（新任务可 `wait --reset-pacing` 清零）；`upload`/`downloads` 传文件，`state export/import` 迁移登录态（`0600` 零明文；外接浏览器 `import` 默认拦截，可 `--dry-run` 预检或 `--allow-external` 放行）；`logs --initiator fetch,xhr --exclude-url "track,telemetry"` 查报错（零 `Runtime.enable`）。
5. **原生覆盖层与零 Token 人工接管**：Windows/macOS 下 `start` 默认贴合零 DOM 覆盖层（`--no-overlay` 关闭，`OONE_BROWSER_OVERLAY_EXCLUDE_CAPTURE=1` 可从录屏隐藏）；用户点击页面（一碰即停）、0.8s 内双按 `Esc` 或点 `接管` 即静默挂起。遇登录/扫码/验证/支付立即 `show` + `pause --reason "manual_step"` + `await-resume`（零 Token 不断对话）。**恢复后出现 `paused_and_resumed: true` 必须先重新 `snapshot`/`screenshot`，严禁按旧坐标盲重放！**
6. **固定流程 `recipe` 严格白名单**：仅用于用户明确确认的高频重复固定流程，**严禁用于探索性/一次性任务**；`recipe run` 遇接管默认 `--after-takeover handoff` 交回复核，不可逆步骤标 `irreversible: true`。
7. **7×24 盯屏用 `watch`**：持续变化监听交由零 LLM `watch`（支持 `--tab`/`--url-pattern`/`--selector`/`--include-region-diff`/`--keep-alive`/`--auto-reconnect`/`--on-health-exec`，详见 `references/watch-recipes.md`），被唤醒的单轮任务做完即退。

## 常用命令与退出码速查

```powershell
oone-browser -c start --managed --url "https://example.com"  # 自动起热守护 + 精简回包
oone-browser -c status && oone-browser -c tabs && oone-browser -c tab close <id>
oone-browser -c snapshot --selector "#main"                  # 首次或局部扫描
oone-browser -c click --ref e3 --with-diff                   # 点击并顺带返回增量
oone-browser -c drag --ref e6 --dx 180 --with-diff           # 拟人滑块/拖放
oone-browser -c click --ref e7 --hold-ms 1500 --with-diff    # 长按+手部微漂移
oone-browser -c hover --ref e5 && oone-browser -c wait --reset-pacing
oone-browser -c batch --steps-file steps.json --with-diff
oone-browser -c read --region 410,65,830,680 --max-chars 3000
oone-browser -c logs --initiator fetch,xhr --exclude-url "track,apm" --limit 30
oone-browser -c stop                                         # 关托管窗并自动停守护
```

- **响应结构**：单一 UTF-8 JSON `{ok, command, profile, data, meta, error}`；原生 JS 弹窗默认 `--dialog-policy dismiss` 毫秒级取消并在 `meta.dialogs_handled` 上报。
- **退出码**：`0` 成功 · `2` 参数错 · `10` 未启动/断连/端口冲突 · `11` 标签或 `@eN` 过期/禁用/遮挡/断言失败 · `12` 超时 · `13` 人工暂停/中止或策略拦截 · `14` 并发锁超时。
- 完整参数与监听配方按需查阅 `references/cli-reference.md`、`references/watch-recipes.md`。
