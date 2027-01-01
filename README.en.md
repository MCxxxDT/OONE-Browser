# OONE Browser

[中文](README.md) | English

[![CI](https://github.com/MCxxxDT/OONE-Browser/actions/workflows/ci.yml/badge.svg)](https://github.com/MCxxxDT/OONE-Browser/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12%2B-blue)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)
![License](https://img.shields.io/badge/license-AGPL--3.0%20%2F%20Commercial-blue)

**The default first-choice controllable browser hand for coding agents.** Whether opening URLs, clicking buttons, filling forms, taking screenshots, extracting web data, signing in, running web tests / QA, or debugging live pages, OONE Browser drives your *stock* Chrome / Edge / Brave / Arc — with your real login state — through zero-`Runtime.enable` raw CDP, and gives you an OS-native overlay to take over at any moment: touch the mouse or double-tap `Esc`, and the agent stops instantly and waits at zero token cost until you hand control back.

Built for multimodal coding agents (Claude Code, Codex, Antigravity, …) as a CLI + MCP server + bundled Skill. No model lock-in: OONE is the hand, your agent is the brain.

## Why OONE

- **Your browser, your login state.** No new browser to adopt, no profile migration, no `--enable-automation` flag (`navigator.webdriver === false`), no crash-restore bubbles.
- **Native takeover, zero DOM injection.** A Windows/macOS overlay at the OS window layer — exact viewport-docked glowing border, agent cursor, top-center control notch (Take over / Hand back / Stop) — that never injects scripts or DOM nodes into the page (visible in OS screenshots by default for debugging; opt-in capture exclusion via `OONE_BROWSER_OVERLAY_EXCLUDE_CAPTURE=1`; Linux degrades gracefully without a native OS overlay while keeping full CLI/MCP/CDP/daemon functionality). Click the page or double-tap `Esc`: the agent pauses immediately and waits silently at **zero token cost**; hand back and it re-checks the page before resuming.
- **Compact & incremental semantic snapshots + PUA span crops.** Pure CDP `Accessibility.getFullAXTree` + `DOM.getBoxModel` plus isolated-world DOM supplement, zero `Runtime.enable`, per-tab snapshot cache (`--tab` / `tab close`), transparent watermark piercing, and **`snapshot --since <snapshot_id|last>`** incremental delta mode with cross-pane ref stability and visible-content diffing. `read` extracts visible text in milliseconds (traversing same-origin iframes / open Shadow DOM, filtering hidden carousels) and returns exact `pua_spans[*].bbox` crop coordinates when sites use custom anti-scrape WebFont glyphs.
- **7×24 background `watch`.** Lock watchers onto background tabs (`--tab` / `--url-pattern`), filter noise via `--region` / `--selector` / `--title-regex` or in-memory WebSocket frame filters (zero raw payload echo), emit redacted `--include-region-diff` excerpts, choose `--overflow coalesce|queue`, and enable `--keep-alive`, `--auto-reconnect`, and `--on-health-exec` alerts.
- **Deterministic replay with a gate.** `recipe` replays frequent flows at **0 tokens** using semantic anchors and parameters, with strict start-URL/anchor preconditions. Before an irreversible step (submit, pay, delete) it **stops and waits for you**. If the site changed, it stops and hands the agent a fresh snapshot to self-heal instead of blindly running the old plan.
- **Human-paced input.** Natural mouse trajectories, typing cadence with breathing pauses, anti-multi-window and non-click new-tab guards (`NEW_TAB_BLOCKED`) to avoid tripping risk controls.
- **Single-browser multi-window Spaces & local profile inventory.** Run concurrent agents on one shared stock Chrome without collisions via `space start <name>` / `--space <name>` — each Space owns its own window, tab filtering, pause gate, and HWND-pinned native blue border (`space finish <name>` closes only that Space). Stopped `status` reports saved login state, and `profiles` lists all local profiles read-only.
- **All-model speed & low-token `run` + human offscreen auto-scroll.** Collapse multi-step read/decide/act loops into one warm process via `oone-browser run script.py` (native top-level `await`, buffered stdout, pause hard-stop, 1-line trailing status bar, 100% routed through `BrowserService` zero-`Runtime.enable` human kinematics). Offscreen `@eN` targets auto-scroll into view via real sinusoidal CDP `mouseWheel` bursts (never JS `scrollIntoView()`).
- **Zero-vision-token local encrypted-number decoding (`decode` / `read --decode-pua`).** Built-in 2-layer zero-dependency offline pipeline (pure-stdlib 7-segment/blocky digit decoder + zero-install Windows WinRT / macOS Vision OCR) with per-page PUA codepoint caching decodes WebFont PUA glyphs, CSS decoys, `<canvas>`, and `<svg>` numbers locally, falling back honestly to `needs_vision: true` with tight micro-crop coordinates for multimodal vision models below 0.85 confidence (including non-blocky glyphs on Linux) — keeping zero heavy third-party OCR/ML dependencies.

## Quick start

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/) (or `pipx`).

### One-command install (recommended)

```bash
# CLI only
uv tool install git+https://github.com/MCxxxDT/OONE-Browser.git

# CLI + MCP server
uv tool install "oone-browser[mcp] @ git+https://github.com/MCxxxDT/OONE-Browser.git"

# Or with pipx
pipx install git+https://github.com/MCxxxDT/OONE-Browser.git
```

### Connect as an MCP server (Claude Code / Codex / Cursor)

After installing `oone-browser[mcp]`, paste this into your MCP client config (the MCP server sends aligned default-browser routing & untrusted-page-data boundary `instructions` on initialization; use `--toolsets minimal` for the 5-tool aggregated preset that cuts schema size ~69% vs `core` with compact replies, `--toolsets core` for everyday atomic tools, or omit `--toolsets` for all 47 unified tools):

```json
{
  "mcpServers": {
    "oone-browser": {
      "command": "oone-browser",
      "args": ["mcp", "--transport", "stdio", "--toolsets", "minimal"]
    }
  }
}
```

### Attach to your daily stock browser (`--attach`, recommended)

1. **Chrome 136+ one-click toggle (easiest):** open `chrome://inspect/#remote-debugging` in Chrome, enable **Allow remote debugging for this browser instance**, then run `oone-browser start --attach` and click **Allow** in Chrome's prompt.
2. **Classic debug port:** launch Chrome / Edge / Brave with `--remote-debugging-port=9222`, then run `oone-browser start --attach --port 9222`.

### Run from source

```bash
git clone https://github.com/MCxxxDT/OONE-Browser.git
cd OONE-Browser
uv sync --extra mcp --group dev

# Start or attach to your browser (single-instance per profile, anti-multi-window)
uv run oone-browser start --url "https://example.com"

# Compact semantic snapshot, then click by ref
uv run oone-browser snapshot
uv run oone-browser click --ref e1

# Read visible text without screenshots
uv run oone-browser read

# Multi-step batch in one connection
echo '[{"op":"snapshot"},{"op":"scroll","dy":320},{"op":"status"}]' | uv run oone-browser batch --stdin

# Need the human? Pause at zero token cost, resume when done
uv run oone-browser pause --reason "user_login"
uv run oone-browser await-resume
uv run oone-browser resume

# MCP server for your coding agent (keep --extra mcp so uv doesn't drop it)
uv run --extra mcp oone-browser mcp --toolsets core
```

> **Three-tier stealth hierarchy:** **Tier 1 (Best)** — `--attach` to your daily stock Chrome/Edge/Brave/Arc profile (`chrome://inspect/#remote-debugging` or a dedicated `--remote-debugging-port` shortcut) for real history, cookies, and extensions; **Tier 2 (Good)** — `--managed` headed stock browser (or POSIX zero-port `--remote-debugging-pipe` Python API via `oone_browser.core.cdp_pipe`) for isolated tasks; **Tier 3 (CI Only)** — `--headless`, strictly for unauthenticated E2E/CI and never for personal accounts. Close the remote-debugging port when finished; `stop` never closes externally attached browsers.

Two reusable Skills ship in `skills/`: `skills/oone-browser/` (default first-choice CLI/MCP browser playbook with bilingual everyday-task routing triggers — open URLs, click, fill forms, screenshot, extract data, sign in, QA & debugging) and [`skills/human-browser-input/`](skills/human-browser-input/SKILL.md) (channel-agnostic humanized input policy reusable across any browser controller) — symlink either into your coding agent's skills directory.

## Cross-platform capability matrix

| Capability | Windows 10/11 | macOS 13+ | Linux (X11 / Wayland / Headless) |
| :--- | :--- | :--- | :--- |
| Core raw CDP (zero `Runtime.enable`, isolated worlds, `snapshot --since`, `read`, `batch`, `recipe`, `watch`, `logs`, `upload`, `downloads`, `state`) | Full | Full | Full |
| Warm daemon (`daemon`) & warm MCP stdio server | Loopback ephemeral port + Bearer token | `0600` Unix domain socket (UDS) | `0600` Unix domain socket (UDS) |
| Native zero-DOM overlay (glow border, live cursor, takeover capsule, click-to-stop, double-`Esc`) | Full (Win32 + GDI+, `WDA_EXCLUDEFROMCAPTURE`) | Full (AppKit/CoreGraphics; requires Xcode CLT `swiftc`; Accessibility / Input Monitoring permissions for click-to-stop & double-`Esc`) | **Graceful degradation** (no OS overlay; full CLI/MCP/daemon & `pause`/`await-resume`/`resume` support) |
| Zero-port `--remote-debugging-pipe` transport | N/A | Python API (`oone_browser.core.cdp_pipe`) | Python API (`oone_browser.core.cdp_pipe`) |

## How it compares

Honest architectural comparison, including where OONE loses:

| | OONE Browser | agent-browser | ego(lite) | Chrome DevTools MCP | Playwright MCP |
|---|---|---|---|---|---|
| Browser | Your stock Chrome/Edge/Brave/Arc | Chrome for Testing / attach | Own Chromium (must switch) | Chrome | Bundled engines |
| Login state | Daily profile, direct | Auth vault / saved state | Imported from Chrome | Attach possible | Mostly fresh profile |
| Takeover | **Native overlay (Win/macOS), click-to-stop, double-Esc, zero-token wait** | Dashboard viewing | Space hand-off | Headed viewing | — |
| Replay | **Semantic recipe + irreversible-step gate, 0 tokens** | Saved flows (experimental) | Scripts | — | Test scripts |
| Debugging (console/network/perf) | Redacted `logs` (network/resources/alerts; raw JS console intentionally off for zero `Runtime.enable`) | Partial | Partial | **Best in class** | Strong (trace/mock) |
| Parallel tasks | **Single-browser multi-window Spaces (`--space`) + per-window pinned overlays & multi-profile** | Named sessions | **Spaces** | — | Grid/CI |
| Install | uv + Python 3.12 | Native binary | Finished browser app | npx | npx |
| License | AGPL-3.0 / Commercial | Apache-2.0 | MIT repo, closed browser | BSD-3-Clause | Apache-2.0 |

### Reproducible metrics & architectural trade-offs

Rather than subjective star ratings, all OONE figures below come from our reproducible offline benchmark (`uv run python benchmarks/run_benchmark.py --offline --runs 5`, details in [benchmarks/RESULTS.md](benchmarks/RESULTS.md)):

| Dimension | OONE Browser (measured / verified in repo) | Known trade-offs vs. alternatives |
| :--- | :--- | :--- |
| **Anti-detection surface** | Stock browser (`--attach`), zero `--enable-automation`, static + runtime zero `Runtime.enable`/`Console.enable`/`Log.enable`/`Debugger.enable`, isolated-world eval, human-paced input & `NEW_TAB_BLOCKED` | Designed for personal-account co-piloting, not bulk scraping (no residential proxy rotation or CAPTCHA solvers) |
| **Action accuracy** | Visual-order AX snapshot, disabled & occlusion hit-test guards, page-generation fence, post-input value-length verification (no secret echo) | Complex canvas/WebGL UIs still require optional `--clip` screenshot inspection |
| **Token efficiency** | ~4.6 KB compact snapshot (72 controls), **~1.4 KB (~356 tokens) `--since` delta**, inline `--with-diff` post-action deltas, scoped `--region`/`--selector` snapshots, `read` text extraction + `pua_spans` tiny-crop bboxes, **0-token** Stage 3 recipes, `--toolsets core` cuts MCP schema overhead | Full 40-tool MCP mode exposes more schema tokens unless `--toolsets core` is selected |
| **Latency & overhead** | Default auto-warm `daemon` (auto-starts on `start`, auto-exits on `stop`) & warm MCP reuse one CDP WS + cached `Page.enable` + cached `main_frame_id` & isolated world; pipelined same-frame pointer bursts hit ~20% native Chromium coalescing | Python cold CLI start (~360 ms p50 with `--no-daemon`) is slower than native Rust binaries like `agent-browser` |
| **Human takeover** | Click-to-stop, foreground double-`Esc`, draggable native capsule (Win/macOS), zero-token `await-resume` wait | Linux currently degrades gracefully without a native OS overlay |

If you need a full DevTools debugger, use Chrome DevTools MCP. If you need parallel task workspaces and don't mind switching browsers, ego is great. If you want your agent to operate *your* browser, with your accounts, while you can grab control back at any second — that's OONE.

## Safety & security model

Full guarantee boundaries, explicit opt-out switches, and non-goals are documented in **[docs/SECURITY_MODEL.md](docs/SECURITY_MODEL.md)** (and private vulnerability reporting in [SECURITY.md](SECURITY.md)):

- Zero `Runtime.enable`; page JS runs in an isolated world; main-world fallback is **off by default** and explicitly marked when enabled.
- `state import` **blocks writes to externally attached (`--attach`) daily browsers by default** (`EXTERNAL_STATE_IMPORT_BLOCKED`, exit `13`) with a redacted domain preview — use `--dry-run` to inspect or `--allow-external` to override.
- Passwords and sensitive URLs are redacted from snapshots and reads; `type` never echoes typed text.
- JavaScript dialogs are handled by policy (`--dialog-policy dismiss|accept|manual`, default dismiss) instead of bricking the page.
- Daemon forwarding never re-executes a non-idempotent action on uncertain delivery; requests carry IDs with an idempotency cache.
- `stop` verifies process identity before terminating anything it owns, and never closes an externally attached browser.
- All runtime state lives in the OS user-data directory; the program directory stays read-only.

## Deep-dive docs & benchmarks

- **Security Model & Guarantee Boundaries**: [docs/SECURITY_MODEL.md](docs/SECURITY_MODEL.md) · [SECURITY.md](SECURITY.md)
- **CDP Exposure Surface & Behavioral Stealth**: [docs/CDP_EXPOSURE_AND_STEALTH.md](docs/CDP_EXPOSURE_AND_STEALTH.md)
- **Reproducible 5-Metric Benchmark Report**: [benchmarks/RESULTS.md](benchmarks/RESULTS.md) (`uv run python benchmarks/run_benchmark.py --offline --runs 5`)
- **Roadmap**: [docs/ROADMAP.md](docs/ROADMAP.md)

## Status

Actively developed (`v0.14.0`); CI runs the full offline test suite, static correctness lint (`ruff`), and strict architecture/complexity gates (`C901 <= 15`, modules `<= 800` lines, static AST zero-`Runtime.enable` guard) on Windows, macOS, and Ubuntu, plus an opt-in real headless Chromium E2E smoke suite (`OONE_RUN_E2E=1 uv run --extra mcp pytest -q -s tests/e2e/`). Remaining open items: 30-second live demo GIF & optional PyPI publishing, and Linux native status banner (raw JS `console.log` capture is intentionally excluded to uphold zero `Runtime.enable` / `Console.enable`). Issues and PRs welcome.

## License & Trademark

- **Dual-licensed under [GNU AGPL-3.0](LICENSE) + Commercial License.** Free for personal use, personal commercial workflows, research, and open-source projects complying with AGPL-3.0 (including network-service source disclosure). If you want to embed, package, resell, or host OONE Browser in a **closed-source commercial product or proprietary paid SaaS/API** without AGPL-3.0 copyleft obligations, a separate written Commercial License is required.
- **OONE Trademark Protection (AGPL-3.0 Section 7(e)).** All rights to the **"OONE"** and **"OONE Browser"** marks are strictly reserved — code licensing grants zero trademark rights, and derivative distributions must rebrand. See [TRADEMARK.md](TRADEMARK.md) and [NOTICE](NOTICE).
