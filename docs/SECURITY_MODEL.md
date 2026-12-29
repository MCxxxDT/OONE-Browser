# OONE Browser Security Model

> This document defines **what OONE Browser actually enforces in code**, which **explicit opt-out switches** relax those guardrails, and **where OONE Browser is NOT a security boundary**. Every guarantee below maps directly to live code and automated regression tests in this repository.

For protocol-level CDP exposure and anti-detection details, see [docs/CDP_EXPOSURE_AND_STEALTH.md](CDP_EXPOSURE_AND_STEALTH.md). For private vulnerability reporting, see [SECURITY.md](../SECURITY.md).

---

## 1. Trust Boundary & Threat Model

OONE Browser operates on a **single-machine, single-OS-user desktop** where a coding agent drives the user's stock browser (`--attach`) or an isolated profile (`--managed`) on the user's behalf.

### Threats OONE Browser Actively Mitigates
- **Agent misoperation against live personal accounts**: silently overwriting cookies/storage in an attached daily browser, clicking irreversible submit/pay/delete buttons without approval, blindly replaying stale steps after human takeover, opening unprompted tabs (`NEW_TAB_BLOCKED`), or bricking pages on native JS dialogs.
- **Accidental credential leakage into LLM context**: echoing typed passwords, raw cookies, `localStorage` tokens, or sensitive URL query parameters into CLI stdout, MCP tool replies, or watcher logs.
- **Accidental local network or process overreach**: SSRF/remote CDP hijacking to non-loopback hosts, unauthenticated local daemon RPC, duplicate execution of non-idempotent actions on uncertain daemon delivery, or terminating recycled/unrelated OS PIDs.

### Explicit Non-Goals (Where OONE Browser Is NOT a Security Boundary)
- **Not a defense against a compromised OS user account or local malware**: any process running under the same OS user (or root/Administrator) already has access to the user's Chrome profile, `0600` local files, UDS sockets, and `127.0.0.1` loopback ports.
- **Not a browser sandbox**: untrusted web pages are isolated by Chromium's own site isolation and OS sandbox, not by OONE Browser.
- **Not a semantic prompt-injection firewall**: page content returned by `read`, `snapshot`, `wait_change`, or `screenshot` originates from untrusted websites and enters the host agent's context window. OONE strips visually hidden DOM traps (`display:none`, `visibility:hidden`, `opacity < 0.05`, `1px` overflow-clipped/tiny-font spans, `font-size < 1px`, transparent text `rgba(...,0)`, zero-clip/scale) across `read`, `snapshot`, `wait_change`, and `watch`, and marks returned page text with lightweight untrusted-data boundaries (`<<<UNTRUSTED_PAGE_DATA>>>` in compact/MCP replies, `content_trust: "untrusted_page_data"` in JSON, plus MCP server `instructions`). However, visible phishing messages rendered normally on the page (such as an unsigned external chat message) still enter context as data; the host agent and user remain responsible for treating web content as untrusted data (OONE's structural gates — `EXTERNAL_STATE_IMPORT_BLOCKED`, `NEW_TAB_BLOCKED`, recipe risk gates, and click-to-takeover — act as defense-in-depth checkpoints, not a semantic LLM classifier).

---

## 2. Gated Recipes, Risk Confirmation & Post-Takeover Invariance

*Code: `src/oone_browser/recipe_runner.py`, `src/oone_browser/recipe_executor.py`, `src/oone_browser/recipes.py`, `src/oone_browser/recipe_recorder.py`.*

### Hard Guarantees (Default)
1. **Explicit opt-in only**: recipes never auto-execute during exploratory commands (`click`, `batch`, etc.); they run only via `recipe run` / `browser_recipe_run`.
2. **Precondition gates before click #0**: `start_url_pattern` and `precondition_anchors` are verified before any input event is dispatched. Any mismatch fails closed with `RECIPE_PRECONDITION_MISMATCH` (exit `13`) and returns fresh page context so the agent falls back cleanly.
3. **Tiered risk confirmation (`--confirm-policy by_risk`, default)**: before any step marked `irreversible: true` or classified high-risk (`classify_step_risk`), replay pauses and returns `status: "awaiting_confirmation"` with the remaining steps and a fresh snapshot. `--confirm-policy ask_all` additionally pauses before medium-risk actions.
4. **Never blindly replay after human takeover (`--after-takeover handoff`, default)**: if the user pauses/takes over mid-recipe, the runner waits at 0 tokens outside the action lock and upon resume immediately hands control back to the agent (`status: "interrupted_by_takeover"`) with before/after page diff, fresh AX snapshot, completed steps, and remaining steps.
5. **Strict 4-way invariance for opt-in auto-continue (`--after-takeover verify`)**: continues automatically **only** if (a) active `target_id` is unchanged, (b) URL origin + path is unchanged, (c) the next step is not irreversible/high-risk, and (d) the next step's semantic anchor is uniquely present and enabled; otherwise it automatically downgrades to `handoff`.
6. **Zero-secret semantic recording**: `recipe record` captures only OONE semantic actions and automatically parameterizes typed input into `{{input_N}}` placeholders — raw typed values are never stored in recipe JSON.

### Explicit Opt-Out Switches
- `--confirm-policy allow_all` or `--allow-irreversible`: permits high-risk/irreversible recipe steps without pausing.
- `--skip-gates`: bypasses `start_url_pattern` and `precondition_anchors` checks.
- `--after-takeover verify`: enables 4-way invariance auto-resume after takeover.

### Honest Limits
- Automatic risk classification (`classify_step_risk`) is anchor/label heuristic-based; custom icons or non-standard wording may not be recognized as high-risk unless the recipe author explicitly sets `"irreversible": true`.

---

## 3. Daily Login-State Protection & `state import` External Gate

*Code: `src/oone_browser/services/io_ops.py`, `src/oone_browser/session_state_io.py`, `src/oone_browser/command_registry_extra.py`, `src/oone_browser/mcp_minimal.py`, `src/oone_browser/core/process_identity.py`.*

### Hard Guarantees (Default)
1. **External browser `state import` is blocked by default (`EXTERNAL_STATE_IMPORT_BLOCKED`, exit `13`)**:
   - Whenever the attached session is not OONE-managed (`ownership != "managed"`, including all `--attach` daily browsers), `state import` **refuses to write** before calling `Network.setCookies` or touching `localStorage` / `sessionStorage`.
   - The error payload returns a **redacted impact preview** (`ownership`, `cdp_port`, `cookie_count`, `cookie_domains`, `origin`, `local_storage_count`, `session_storage_count`) with zero cookie/storage secret values, so a wrong `--profile` or `--port` cannot silently overwrite the user's daily login sessions.
   - Enforced uniformly across CLI (`oone-browser state import`), Daemon RPC, full MCP (`browser_state_import`), and minimal 5-tool MCP (`browser_tools` with `action="state_import"`).
   - Managed isolated windows (`ownership == "managed"`) continue to support direct `state import` without extra friction.
2. **Preview without side effects (`--dry-run` / `dry_run=true`)**: validates the JSON file and returns affected `cookie_domains`, `origin`, storage counts, redacted key names, `ownership`, and `would_be_blocked` without writing to the browser or acquiring the write lock.
3. **Origin-checked Web Storage restore**: `_WRITE_STORAGE_JS_TEMPLATE` checks `location.origin === expected_origin` and skips writing (`storage_skipped_reason: "origin_mismatch"`) rather than injecting storage into the wrong origin.
4. **Atomic `0600` export with zero stdout secret echo**: `state export` writes via `O_CREAT | O_EXCL | O_NOFOLLOW` (`0600` on POSIX) and returns only counts, domains, and redacted keys to stdout/MCP.
5. **External browser shutdown protection & PID verification**: `stop` never closes an externally attached browser by default (detaches only), and before signaling any managed browser or overlay PID, `verify_pid_matches_browser_profile` / `verify_pid_matches_overlay` verifies the live process command line matches the profile/binary to prevent killing recycled PIDs.

### Explicit Opt-Out Switches
- `--allow-external` / `allow_external=true` on `state import`: explicitly authorizes overwriting cookies and Web Storage in an externally attached browser.
- `--include-external` on `stop`: explicitly requests closing an externally attached browser.

### Honest Limits
- Exported `state export` JSON files contain plaintext cookies and Web Storage required for restoration. They are protected only by OS file permissions (`0600` on POSIX, per-user NTFS ACLs on Windows), **not** encrypted with a passphrase or hardware keystore. Treat exported state files as live credentials and delete them after migration.

---

## 4. OS-Native Overlay & Human Takeover Boundary

*Code: `src/oone_browser/overlay/protocol.py`, `windows_overlay.py`, `macos_overlay.swift`, `linux_backend.py`, `services/control_ops.py`, `hooks.py`.*

### Hard Guarantees (Default)
1. **Zero page DOM or script injection**: the glow border, live agent cursor, and top-center takeover capsule render in separate OS-level windows (Win32/GDI+ on Windows; AppKit/CoreGraphics on macOS). Target web pages cannot inspect the overlay in DOM, and CDP `Page.captureScreenshot` never sees it.
2. **Active-lease arming (`OverlayVisibilityLease`)**: click-to-takeover and foreground double-`Esc` only arm while an agent actively holds a command lease; idle overlays auto-hide and never interfere with normal browsing.
3. **Durable ControlGate pause/abort + zero-token wait**: clicking the browser page, double-tapping `Esc` within 0.8s while the browser is foreground, or clicking **Take over / Stop** persists `paused` / `aborted` in the profile SQLite store. Subsequent/in-flight gated commands halt (`EXECUTION_PAUSED` / `EXECUTION_ABORTED`, exit `13`) or wait silently outside `action.lock` at 0 LLM tokens (`--on-pause wait`). Upon hand-back, the interrupted action is **never blindly executed** (`paused_and_resumed: true`, `action_skipped_for_recheck: true`) and returns the latest page URL/title so the agent re-perceives first.
4. **Authenticated local UDP telemetry**: overlay control packets travel over `127.0.0.1` UDP authenticated with a per-launch 24-byte random hex token persisted in `overlay.json` (atomic `0600` write).
5. **Optional OS screen-capture exclusion**: setting `OONE_BROWSER_OVERLAY_EXCLUDE_CAPTURE=1` hides the overlay from OS screen capture (`WDA_EXCLUDEFROMCAPTURE` on Windows; `NSWindow.sharingType = .none` on macOS).

### Explicit Opt-Out Switches & Platform Degradation
- `--no-overlay` / `OONE_BROWSER_NO_OVERLAY=1`: disables automatic overlay startup.
- `--no-click-takeover`: disables click-to-takeover while preserving the capsule buttons.
- **macOS TCC permissions**: clicking capsule buttons (`Take over` / `Hand back` / `Stop`) works with zero special OS permissions, while global click-to-takeover and foreground double-`Esc` require macOS Privacy & Security Accessibility / Input Monitoring authorization.
- **Linux (`linux_noop`)**: gracefully degrades with no OS overlay window, no click-to-takeover, and no double-`Esc`; human intervention uses explicit CLI/MCP `pause`, `await-resume`, `resume`, and `abort`.

### Honest Limits
- The overlay is a cooperative UX and control-gate boundary, not a kernel-enforced input lock. A CDP input event already in flight at the exact millisecond of a user click cannot be recalled retroactively; OONE mitigates this by checking the control gate before every command and before every batch/recipe step.

---

## 5. Redaction Scope & Honest Limits

*Code: `src/oone_browser/core/redaction.py`, `actions.py`, `snapshot.py`, `page_read.py`, `diagnostics.py`, `watcher.py`.*

### Hard Guarantees (Default)
1. **`type` zero-echo**: typed strings are never returned in `data`, `meta`, or telemetry; post-input verification reports only character counts (`value_length_before` -> `value_length_after`).
2. **Password & secret-labeled field masking**: `snapshot` and `read` redact password inputs and inputs whose accessible label matches `is_secret_label` (English & Chinese credential keywords such as `password`, `secret`, `api_key`, `token`, `密码`, `口令`, `密钥`, `令牌`).
3. **URL & fragment scrubbing (`redact_url`)**: strips embedded userinfo credentials and redacts sensitive query/fragment keys (`token`, `key`, `secret`, `api_key`, `password`, `cookie`, `sid`, `jwt`, common identity IDs such as `uid`/`account_id`, `enc_*id`, and opaque `>=64`-char blobs).
4. **Text & diagnostic scrubbing (`redact_text` / `redact_mapping`)**: redacts `Cookie:` / `Set-Cookie:` headers, `Bearer`/`Basic`/`Token`/`ApiKey` values, known provider key prefixes (`sk-`, `pk-`, `ghp_`, `AKIA`, `AIza`, JWT `eyJ...`), inline `key=value` secrets, email addresses (`[REDACTED_EMAIL]`), and CN mobile numbers (`[REDACTED_PHONE]`).
5. **In-memory WebSocket filtering**: `watch --payload-contains` / `--payload-exclude` matches WebSocket frames in memory and never emits raw frame payloads.
6. **Zero `Runtime.enable` & isolated world by default**: `Runtime.enable`, `Console.enable`, `Log.enable`, and `Debugger.enable` are blocked at both runtime (`FORBIDDEN_CDP_METHODS` -> `FORBIDDEN_CDP_METHOD`, exit `13`) and CI static AST checks (`scripts/check_architecture.py`). Page probes run in nameless isolated worlds (`allow_main_world_fallback=False` default; any fallback is flagged via `meta.main_world_fallback: true`).

### Honest Limits (Non-Goals)
- **Heuristic coverage**: redaction relies on field types, labels, and regexes. Non-standard proprietary tokens without known prefixes/labels, free-form PII (street addresses, non-CN phone formats, bank numbers in body prose), or secrets rendered visually inside `screenshot` pixel buffers are **not** automatically masked.
- **Not a DLP or semantic prompt-injection filter**: visually hidden DOM traps (`opacity:0`, `1px×1px` hidden/clipped spans, `font-size:0`, `color:transparent`) are stripped before extraction, and compact/MCP perception replies wrap external page text in `<<<UNTRUSTED_PAGE_DATA>>>` boundaries (neutralizing nested breakout markers); visible non-secret page text is still passed to the calling agent as untrusted data.

---

## 6. Local CDP, Zero-Port Pipe Mode & Daemon Auth Assumptions

*Code: `src/oone_browser/core/cdp_http.py`, `core/cdp_pipe.py`, `daemon.py`, `cli.py`, `scripts/audit_port_exposure.py`.*

### Hard Guarantees (Default)
1. **Loopback-only CDP enforcement (`assert_loopback_cdp_url`)**: refuses non-loopback (`127.0.0.1`, `localhost`, `::1`) CDP HTTP and WebSocket URLs by default to prevent SSRF and remote debugging hijacking. WebSocket connections explicitly disable `Origin` headers and bypass system `HTTP_PROXY` (`proxy=None`).
2. **Ephemeral managed ports & shutdown verification**: managed browser launches bind a random free high loopback port (not fixed `9222`), and `stop` verifies the debugging port is no longer reachable (`port_closed_verified`).
3. **Zero-port `--remote-debugging-pipe` (POSIX managed API)**: `oone_browser.core.cdp_pipe.open_pipe_cdp_session` drives managed Chromium over POSIX FDs 3/4 with **zero listening TCP ports**, eliminating `localhost` port-timing exposure.
4. **Authenticated local daemon**:
   - **macOS / Linux**: `0600` Unix Domain Socket (`daemon.sock`) + `0600` atomic `daemon.json` containing a random bearer token.
   - **Windows**: ephemeral `127.0.0.1` loopback TCP port + random bearer token in `daemon.json` (protected by user NTFS profile ACLs).
   - **No duplicate non-idempotent retries**: if RPC bytes were already sent and the reply drops/times out (`DaemonDispatchUncertainError`), CLI refuses automatic local re-execution (`retry_suppressed: true`) and requests carry `request_id` idempotency keys. RPC lines are capped at `16 MB`.
5. **Action & filesystem hygiene**: programmatic URL new-tab creation is blocked by default (`NEW_TAB_BLOCKED`, exit `13`); native JS dialogs follow explicit `--dialog-policy dismiss|accept|manual`; all runtime files live under the OS user-data directory while the program directory stays read-only.

### Explicit Opt-Out Switches
- `OONE_BROWSER_ALLOW_REMOTE_CDP=1`: permits connecting to a non-loopback CDP endpoint (e.g., intentional SSH tunnel or container bridge).
- `--allow-url-new-tab`: permits programmatic URL new-tab creation when an active page already exists.
- `--no-daemon` / `OONE_BROWSER_NO_AUTO_DAEMON=1`: bypasses or disables the per-profile warm daemon.

### Honest Limits & Operational Guidance
- **Local `--remote-debugging-port` exposure**: any browser started with `--remote-debugging-port` exposes an unauthenticated `127.0.0.1` TCP port to all same-UID local processes until the browser exits (Chrome 136+ `chrome://inspect/#remote-debugging` adds an interactive user consent prompt before attaching). Close remote debugging when done, run `python scripts/audit_port_exposure.py` to audit open ports, or use POSIX `--remote-debugging-pipe` for zero-port managed tasks.
- **Windows file permissions**: POSIX `0600` mode bits do not map 1:1 on Windows; secret files (`state export`, `daemon.json`, `overlay.json`) rely on per-user `%LOCALAPPDATA%` NTFS directory ACLs.

---

## Quick Verification Matrix

| Guarantee | Error Code / Signal | Default | Explicit Opt-Out |
| :--- | :--- | :--- | :--- |
| Block `state import` on attached daily browser | `EXTERNAL_STATE_IMPORT_BLOCKED` (exit `13`) | Enforced | `--allow-external` / `allow_external=true` |
| Block `Runtime/Console/Log/Debugger.enable` | `FORBIDDEN_CDP_METHOD` (exit `13`) + CI AST gate | Enforced | None (hard redline) |
| Block non-loopback CDP endpoints | `CDP_CONNECTION_FAILED` (exit `10`) | Enforced | `OONE_BROWSER_ALLOW_REMOTE_CDP=1` |
| Block programmatic URL new-tab | `NEW_TAB_BLOCKED` (exit `13`) | Enforced | `--allow-url-new-tab` |
| Pause before irreversible recipe steps | `status: "awaiting_confirmation"` | `by_risk` | `--confirm-policy allow_all` / `--allow-irreversible` |
| Re-check after human takeover in recipe | `status: "interrupted_by_takeover"` | `handoff` | `--after-takeover verify` (4-way invariance) |
| Refuse closing attached external browser | `stop` detaches only | Enforced | `--include-external` |
| Zero secret echo on `type` / `state` / `watch` | `secrets_redacted_from_stdout: true` | Enforced | None (hard redline) |
