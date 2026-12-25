# OONE Browser 演进路线图与团队协作指南

> 定位：面向多模态 Coding Agent 的**跨平台（Windows / macOS / Linux）原生 CDP 浏览器拟人交互引擎**。
> 核心底线：**始终驱动原厂 Chrome/Edge/Brave/Arc**、**零 `Runtime.enable` 与隔离世界执行**、**零网页 DOM 注入**、**防多窗与防非点击新开标签护栏**、**高准确度 + 低 Token + 零 Token 无缝人工接管**。

---

## 一、三阶段演进路线

### Stage 1（v0.2.0 — 已完成并验证）跨平台核心引擎升级
- [x] **跨平台系统适配层** (`src/oone_browser/platform/`)：Windows / macOS（一等公民）/ Linux 统一抽象（进程扫描、窗口计数与置前、跨平台常驻守护传输）。
- [x] **零 `Runtime.enable` 与防封加固**：`Page.createIsolatedWorld` 隔离世界探针、`--disable-blink-features=AutomationControlled`、`--hide-crash-restore-bubble`、长文本自然换气停顿、连续 10 步温和间歇、重复 `--no-jitter` 同点告警。
- [x] **单实例防多窗 & 防非点击 URL 新开标签**：按 `--user-data-dir` 跨平台查活防重拉（冲突硬拦截 `PORT_CONFLICT`）；默认拦截无点击手势的 URL 新开标签（`NEW_TAB_BLOCKED`）；`status`/`tabs` 纯只读且上报 `page_tab_count`/`window_count`。
- [x] **紧凑无障碍快照 (`snapshot`) + `@eN` 拟人点击**：零 `Runtime.enable`/`DOM.enable`/`Accessibility.enable`，多 frame 采集可交互控件、精确 CSS 视口包围盒、敏感信息自动脱敏及屏外元素数量提示。
- [x] **单进程多步批执行 (`batch`)**：单连接连续跑完多步操作，同批内动态引用 `@eN`，中途遇暂停保留已完成进度。
- [x] **跨平台轻量常驻守护 (`daemon`)**：macOS/Linux 使用 `0600` Unix Domain Socket，Windows 使用本机随机端口 + 32 字节 Bearer 密钥且无控制台黑框闪现。
- [x] **零 Token 无缝人工接管 (`pause` / `resume` / `abort` / `await-resume` / `--on-pause wait`)**：用户介入期间释放并发锁并静默等待不断对话，交回后唤醒并返回最新页面状态提示重新核对。

### Stage 2（v0.3.0 — 已完成并真机视觉验收）Windows + macOS 原生零 DOM 注入可视化覆盖层
- [x] **零网页侵入原则**：绝不向业务页面注入任何 `<div/>` 或 JS（防 `MutationObserver` / Shadow DOM 检测），全部在操作系统窗口层独立绘制。
- [x] **视觉状态反馈**：紧贴受控浏览器窗口外沿的发光蓝边（接管暂停时切换为柔和暖琥珀色）、随拟人贝塞尔轨迹移动的矢量 Agent 光标与中文状态胶囊、底部居中且支持按住拖动的暗色毛玻璃「接管 / 交回 Agent / 终止任务」控制条；Z 轴精准贴在目标浏览器正上方绝不压盖其他应用。
- [x] **与 Stage 1 暂停引擎原生联动**：点击「接管」或物理鼠标点入浏览器页面（一碰即停）即刻写入暂停状态，Agent 平滑停手并进入零 Token 静默等待；点击「交回 Agent」立即唤醒挂起中的 Agent 并返回最新页面状态。
- [x] **跨端实现分域** (`src/oone_browser/overlay/`)：
  - Windows (`windows_overlay.py`)：Win32 + GDI+ 双层分层透明窗（`DWMWA_EXTENDED_FRAME_BOUNDS` 贴边、`GW_HWNDPREV` Z 轴贴合、`WH_MOUSE_LL` 低延迟物理点击自停、Per-Monitor DPI v2 高分屏锐利渲染）；
  - macOS (`macos_overlay.swift` + `macos_backend.py`)：原生 AppKit + CoreGraphics 双窗伴生程序（按源码 SHA-256 自动编译缓存、`NSWindow.order(.above, relativeTo:)` Z 轴贴合、零权限底部按钮、授权后自动开启全局点击自停）；
  - Linux (`linux_backend.py`)：Wayland/X11/无头环境自动优雅降级，绝不阻塞核心流程。

### Stage 3（v0.4.0 — 已完成并验证）高频固定流程 0 Token 配方回放、防误用门禁与接管防打乱机制
- [x] **零误用防线（保护不固定任务）**：配方严格显式调用（永不隐式劫持常规探索任务）；执行第 0 步前强制校验 `start_url_pattern` 与 `precondition_anchors`，不符则零点击拦截 `RECIPE_PRECONDITION_MISMATCH` 退回常规 AI 流程；每步只按实时无障碍语义锚点消歧匹配（缺失/多匹配歧义/置灰均立即停手，绝不盲点像素）。
- [x] **0 Token 拟人回放 + 单步改版自愈**：支持参数化模板变量 `{{var}}`（入参预校验且输出零明文回显）、不可逆提交步前自动停手确认（`irreversible: true`）、改版失败时返回最新紧凑快照与剩余步骤，配合 `recipe patch --step N` 与 `--start-step N` 实现单步修补续跑。
- [x] **人工接管防打乱双策略**：回放期间完整支持“一碰即停”与底部胶囊一键接管；点「交回 Agent」后，默认 `--after-takeover handoff` 绝不盲跑旧计划，而是返回接管前后页面差异、已完成/剩余步骤与最新快照交由 AI 重审；显式 `--after-takeover verify` 仅在四重不变性（同标签 + 同网址 + 下步非不可逆 + 锚点唯一可用）全部成立时才继续 0 Token 回放，否则自动降级交回 AI。

### Stage 4（v0.5.0 — 已完成并验证）极速稳态内核、页面过期栅栏、防自看覆盖层与反单站污染门禁
- [x] **热连接复用与零子进程提速**：`daemon` 与 `mcp_server` 复用按配置目录隔离的常驻 CDP 热连接（带断连/失活自动自愈重连与池化 HTTP 客户端）；Windows 端改用原生 `GetExtendedTcpTable` 零子进程查端口监听（替代每步两次 `netstat` 子进程调用）；`snapshot` 并行采集页面信息/子框架/无障碍树并消除补充扫描中的双次样式计算与 `innerText` 全页重排。
- [x] **页面世代栅栏与批处理队列撤单（防旧坐标误点）**：快照记录脱敏网址指纹、视口尺寸与滚动偏移；基于 `--ref @eN` 执行点击/输入/滚动前自动毫秒级核对当前页状态，发生跳转、缩放或大幅滚动立即返回 `STALE_TARGET` 拒绝盲点；`batch` 中途遇人工接管或页面过期立即撤单清空剩余未执行队列并明确回报撤单原因。
- [x] **覆盖层系统级防自看与前台双击 `Esc` 急停**：Windows（`WDA_EXCLUDEFROMCAPTURE`）与 macOS（`sharingType = .none`）默认将原生覆盖层排除出操作系统屏幕采集流（防视觉模型自看误认，保留显式开关用于演示录屏）；仅在受控浏览器处于前台且 Agent 运行态时支持 0.8 秒双击 `Esc` 急停接管（不挂重型全局键盘钩子、防单次误触）。
- [x] **100% 通用反单站污染自动化守卫**：新增离线单测扫描全仓源码、Skill 与文档，确保永久 0 特定商业网站域名、品牌名或专属选择器混入。

### Stage 5（v0.6.0 — 已完成并验证）单轮高效闭环（`read` + 批内语义匹配/条件等待/断言）与三项通用缺陷修复
- [x] **零注入毫秒级文本速读（`read`）**：独立模块 `src/oone_browser/page_read.py` 基于隔离世界无重排文本遍历，支持 `--region x,y,w,h` 局部视口区或 `--full-page` 速读并自动脱敏，无需为读取正文/弹窗/列表文字反复截屏看图，同步暴露 CLI、守护进程与 MCP `browser_read`。
- [x] **单轮批处理跃迁（借鉴 `ego-browser` 单轮高效范式）**：`batch` 新增 `read`、`wait_text`（动态轮询文本出现/消失，取代盲等 `sleep`）、`assert_text`（发前/动作前确定性核对，失败立即 NACK 撤单清空剩余队列）及 `click`/`type`/`scroll` 原生语义 `match`（直接复用 `RecipeAnchor` 解析器，点击新弹出的控件免多轮往返）。
- [x] **三项实机压测暴露的纯通用 Bug 修复**：
  1. `tab` 切换同步激活 Chrome 标签合成面，`screenshot` 遇遮挡/未唤醒超时自动激活标签重试一次并在仍阻塞时快速给出明确提示；
  2. `screenshot --clip` 在已滚动页面自动叠加当前 CSS `scrollX/scrollY` 对齐视口坐标（保留 `--document-coords` 显式覆盖）；
  3. `--ref @eN` 点击与聚焦自动将部分裁出视口边缘的包围盒夹紧在可见区域内，避免底边半露控件点空。
- [x] **覆盖层视觉重构与活跃租约自动隐身（`v0.6.2`）**：
  1. 彻底替换厚重荧光外框与双行红蓝胶囊为 **1.5px 极细冰川蓝/香槟金发丝微光边 + 38px 单行灵动岛液态玻璃胶囊 + 悬停幽灵 `×` 按钮**（Windows / macOS 双端统一）；
  2. 新增活跃租约状态机（`OverlayVisibilityLease`）：仅在 Agent 真正执行命令或挂起等待交回时显示覆盖层，空闲 4 秒自动隐身且解除鼠标/双击 `Esc` 拦截（绝不再出现无 Agent 控制却长驻大黄框的幽灵残留），连续空闲 15 分钟自动退出伴生进程。

### Stage 6（v0.7.0 — 已完成并验证）跨平台加固、安全门禁与 MCP/CLI 稳定性全量清零（GitHub Issue #1～#6）
- [x] **跨平台零崩启动与三平台自动化 CI（Issue #1）**：Win32 专属 ctypes 定义按平台守卫（Linux/macOS 开箱零崩溃）；守护进程 Unix Domain Socket 超长路径自动缩短至临时目录并在受限时回退回环 TCP；正式启用 `.github/workflows/ci.yml`（Ubuntu / macOS / Windows 三平台全量测试）。
- [x] **MCP 兼容修复、截图直出图像与 CLI 懒加载提速（Issue #2 + 体验优化）**：锁定 `mcp>=1.0,<2` 并兼容 `FastMCP` / `MCPServer` 探测，报错明确区分“未安装”与“版本不兼容”；`browser_screenshot` 直接返回图像内容 + 元数据供视觉模型直读；包入口与 CLI 全面懒加载大幅压缩冷启动耗时。
- [x] **守护进程转发防重跑（Issue #3）**：明确区分“连接前不可达（可安全本地回退）”与“请求已发出后超时/断连（非幂等动作绝不自动本地重跑）”，并为守护 RPC 增加 `request_id` 幂等去重缓存。
- [x] **配方严格网址边界校验与续跑门禁（Issue #4）**：重写网址匹配为严格 scheme + host 精确匹配、路径按段边界匹配并安全捕获畸形 URL；`--start-step > 0` 续跑默认保留网址与锚点门禁，显式 `--skip-gates` 才跳过并在输出标记 `gates_skipped: true`。
- [x] **JavaScript 原生弹窗防卡死（Issue #5）**：监听 `Page.javascriptDialogOpening` / `Page.javascriptDialogClosed`，新增 `--dialog-policy dismiss|accept|manual`（默认 `dismiss` 毫秒级解除阻塞并上报弹窗内容，`manual` 快速失败返回 `JS_DIALOG_OPEN`）。
- [x] **严格隔离世界执行与杀进程前身份验身（Issue #6）**：`evaluate_isolated` 默认禁止静默降级主世界（显式开启并在触发时于响应元数据标注 `main_world_fallback: true`）；`stop` 与 `overlay stop` 强杀持久化 PID 前跨平台校验进程名与命令行归属，杜绝 PID 复用误杀无关软件。
- [x] **覆盖层探活可观测诊断与三平台 CI 稳定化（`v0.7.1`）**：为覆盖层本机 UDP 探活补齐窗口内重试与结构化故障诊断（不再静默吞掉权限/超时等底层异常且绝不泄露令牌）；三平台 CI 切换 `macos-15-intel` 并加入并发去重与手动触发，避免 GitHub ARM64 托管机排队超时取消。
- [x] **架构瘦身与命令注册表单一事实源（`v0.7.2`，回应 Issue #7）**：新增轻量级 `command_registry.py` 单一事实源统一驱动 CLI 解析分发、MCP 29 个工具动态注册、守护进程白名单、幂等集合与弹窗策略集合；将 338 行配方回放引擎独立拆为 `recipe_runner.py`；抽取 `actions.py` 公共目标解析与守卫执行层；清理约 190 行真死代码与冗余 CI 示例副本，并全量补齐 Skill 命令参考手册（29 个统一命令 + 3 个 CLI 专属命令）。

### Stage 7（v0.8.0 — 已完成并验证）交互准确度三件套
- [x] **快照视觉阅读顺序与表单防淹没（`v0.8.0`）**：`snapshot` 统一按真实视觉阅读顺序（12px 水平行带自上而下、从左到右）编排 `@eN` 编号，截断至 `max_elements` 时优先保护表单输入与提交控件不被长列表/导航链接淹没。
- [x] **点击禁用拦截、遮挡命中检测与动作结果回读核验（`v0.8.0`）**：`click` 前置拦截快照/实时 DOM 禁用态（`ELEMENT_DISABLED`）与弹窗/蒙层遮挡（`ELEMENT_OCCLUDED`，支持显式 `--force` 覆盖）；`type` 拦截禁用框并附带零明文回显的长度变更核验；`scroll` 返回真实观测滚动位移与触顶/触底边界；`navigate` 提交超时或落入浏览器错误页显式返回 `ACTION_TIMEOUT` 绝不静默成功。

### Stage 8（v0.9.0 — 已完成并验证）文件/状态/只读日志、风控行为分布补强、配方录制与公开评测（Issue #9–#12, #14）
- [x] **分发门面与一条命令安装（Issue #9）**：补齐 GitHub 简介、8 个主题标签、Wheel 打包验证与中英文首页 `uv tool install` / `pipx` 一条命令安装指引。
- [x] **文件上传下载、Cookie/存储导入导出与零注入只读日志（Issue #10）**：新增 `upload`（纯 CDP `DOM.setFileInputFiles`）、`downloads`（隔离下载目录配置/等待/列表）、`state export|import`（`0600` 落盘且零 stdout 明文泄露）与 `logs`（零 `Runtime.enable`/`Console.enable`/`Log.enable` 的脱敏网络/资源/可见错误告警摘要），全部通过命令注册表自动同步至 CLI/MCP/Daemon（共 37 个统一命令）。
- [x] **风控行为分布补强与双节拍档位（Issue #14）**：点击改为自然非中心偏态散布，贝塞尔轨迹增加形态熵与长距轻微过冲修正，打字增加标点与中英切换停顿，配方回放增加受控时序抖动；`--pace` 升级为 `auto | brisk | stealth | none`（`brisk` 零步间人为等待仅保留动作内微观拟人，`stealth` 启用阅读停留）；托管实例优先随机高回环端口；文档明确推荐优先接管日常浏览器。
- [x] **语义配方录制与风险分级确认策略（Issue #11）**：新增 `recipe record-start|record-status|record-stop` 自动捕获语义 AX 锚点、自动将输入参数化为 `{{input_N}}`（零明文落盘）并标记高危步骤；`recipe run` 新增 `--confirm-policy ask_all|by_risk|allow_all`（默认 `by_risk` 拦截高危/不可逆步骤）。
- [x] **公开可复现五指标评测套件（Issue #12）**：新增 `benchmarks/run_benchmark.py` 与 `benchmarks/README.md`，支持一键跑出防风控/准确性/灵敏性/Token 成本/速度五项可复现指标。

### Stage 9（v0.10.0 — 已完成并验证）架构瘦身与质量门禁、增量快照与公开跑分报告（Issue #7 #5、#12、#14、#15、#16）
- [x] **核心总门面按域拆瘦与无环分层边界（Issue #15 + #7 第 5 项）**：将 `service.py` 从 1,775 行拆瘦至约 345 行极薄门面（委托至 `src/oone_browser/services/` 五大内聚领域模块），将 OS 端口监听探测独立沉淀至 `src/oone_browser/platform/ports.py`（彻底消除 `platform/` 对 `core/window_host.py` 的反向导入并使 `window_host.py` 降至千行以内）。
- [x] **代码健康度与自动化架构门禁（Issue #15）**：全仓 `ruff F401` 未用导入由 55 处清零至 0，`except Exception` 宽泛捕获由 82 处压降到 19 处；新增零依赖门禁脚本 `scripts/check_architecture.py` 并纳入三平台 CI 自动化单测，强制约束分层依赖方向、单文件行数预算、异常上限与 McCabe C901 圈复杂度棘轮。
- [x] **增量快照（`snapshot --since <snapshot_id|last>`）与批处理引导（Issue #16）**：新增 `src/oone_browser/snapshot_delta.py` 与 SQLite 快照滚动历史，同页 SPA 局部变更保持既有 `@eN` 稳定并仅回传新增/变化/消失控件（72 控件页增量回传约 1,426 B / ~356 词元，比紧凑快照再省 69%、比全量省 94.4%，换页或未知 ID 自动安全回退全量）；支持在 `batch` 内直接调用并更新 Skill 批编排引导。
- [x] **CDP 暴露面专题文档与公开五指标跑分报告（Issue #14 + #12）**：新增 `docs/CDP_EXPOSURE_AND_STEALTH.md` 透明列明全部允许/禁用 CDP 协议面与暴露边界，升级五指标基准纳入增量快照对比并发布公开跑分报告 `benchmarks/RESULTS.md`。
- [x] **全量工程质量加固、CLI 极速启动与真实 Chrome 无头 E2E 闭环（Issue #17、#19、#20）**：
  - 修复 `snapshot --help` argparse `%` 崩溃（Issue #17）与 `daemon.py` 3 处 `F821` 缺失导入缺陷，全仓接入 CI `ruff check --select F,E4,E7,E9,W` 静态正确性门禁；
  - 拆分清零全仓全部 25 个 McCabe `C901 > 15` 复杂度热点与全部超 800 行大模块（全仓 62 个模块均 `<= 800` 行、`C901 <= 15`、`except Exception <= 15/18`，清零全部历史宽容上限）；
  - 延迟 `cli.py` 顶层 `asyncio` 导入并新增纯标准库同步守护转发客户端 `daemon_client.py`（跳过 `asyncio`/`pydantic` 热转发且完整保留 Issue #3 非幂等防重跑语义），CLI 模块冷导入提速约 62%、`--version` 提速约 41%；
  - 新增可选真实 Chromium 无头端到端冒烟套件 `tests/e2e/test_real_chrome_e2e.py`（默认离线 `pytest` 自动跳过，支持 `--run-e2e` / `OONE_RUN_E2E=1`）及每周定时/手动触发工作流 `.github/workflows/e2e-chromium.yml`。
- [x] **防风控纵深加固、导航分级完成、零端口 Pipe 模式与独立拟人输入 Skill（Issue #25–#29）**：
  - `navigate` 新增 `--wait-until auto|complete|interactive|domcontentloaded|snapshot-ready` 分级判定与已渲染 DOM `partial` 可用降级返回（解决长连接/挑战页误报超时，Issue #25）；
  - `check_architecture.py` 新增静态 AST 红线（全仓源码禁止传入 `Runtime.enable`/`Console.enable`/`Log.enable`/`Debugger.enable`），新增 POSIX 零 TCP 端口 `--remote-debugging-pipe` 传输层（`core/cdp_pipe.py`）与端口暴露自测脚本（`scripts/audit_port_exposure.py`），`stop` 增补关闭后端口验证（Issue #28）；
  - `start` 输出 `stealth_tier` 与 `fingerprint_risk_hint`/`port_exposure_hint`，文档明晰三档风控等级（`attach 日常浏览器 > managed 有头 / pipe > headless 仅 CI`，Issue #26）；
  - 新增 `core/input_cadence.py`（minimum-jerk 钟形鼠标速度曲线、对数正态内容相关打字间隔、点击前 hover dwell、可选空闲微动与回删修正）与分布自测 `benchmarks/audit_input_distribution.py`（Issue #27），并沉淀通道无关的独立复用 Skill `skills/human-browser-input/`（Issue #29）。
- [ ] **后续演进**：30 秒实机演示 GIF 与可选 PyPI 发包（#9）、同机真 Chrome 竞品 A/B 实测（#12）、内置多标签工作区编排、Linux 原生状态提示条。

---

## 二、团队本地开发与协作规范

### 1. 快速拉起本地开发环境（Windows / macOS / Linux）

```bash
# 克隆仓库并安装开发依赖
git clone https://github.com/MCxxxDT/OONE-Browser.git
cd OONE-Browser
uv sync --group dev

# 可选：安装为全局可编辑 CLI（改完代码立即生效）
uv tool install --editable .

# 运行离线单元测试（无需联网、不启动真实浏览器）
uv run pytest -q -s
```

### 2. 分支与提交约定
- `main` 保持随时可绿灯通过三端 CI（Windows / macOS / Linux）；
- 新功能与大重构建议开分支（如 `feat/stage2-macos-overlay`、`feat/stage2-win-overlay`、`fix/...`），通过 Pull Request 合并并确认 CI 全绿；
- **严禁提交**：任何真实账号 Cookie/Profile、本地 `.venv/`、截图、个人本机绝对路径或业务站点私密信息。

### 3. 架构红线（所有协作者共同遵守）
1. 任何新代码**严禁**调用 `Runtime.enable` 或向业务网页主世界注入 JS/DOM；
2. 跨平台代码遵循 `src/oone_browser/platform/` 适配器契约，Windows / macOS / Linux 专属系统调用禁止泄漏到核心协议层；
3. 改动公共数据模型或 CLI/MCP 契约时，同步更新 `tests/` 离线单测与 `skills/oone-browser/` 文档。
