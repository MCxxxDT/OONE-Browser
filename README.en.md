# OONE Browser

[中文](README.md) | English

[![CI](https://github.com/MCxxxDT/OONE-Browser/actions/workflows/ci.yml/badge.svg)](https://github.com/MCxxxDT/OONE-Browser/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12%2B-blue)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)
![License](https://img.shields.io/badge/license-AGPL--3.0%20%2F%20Commercial-blue)

**The controllable browser hand for coding agents.** OONE Browser drives your *stock* Chrome / Edge / Brave / Arc — with your real login state — through raw CDP, and gives you a native overlay to take over at any moment: touch the mouse, double-tap `Esc`, and the agent stops instantly and waits at zero token cost until you hand control back.

Built for multimodal coding agents (Claude Code, Codex, Antigravity, …) as a CLI + MCP server + bundled Skill. No model lock-in: OONE is the hand, your agent is the brain.

## Why OONE

- **Your browser, your login state.** No new browser to adopt, no profile migration, no `--enable-automation` flag (`navigator.webdriver === false`), no crash-restore bubbles.
- **Native takeover, zero DOM injection.** A Windows/macOS overlay at the OS window layer — glowing border, agent cursor, control capsule (Take over / Hand back / Stop) — that never injects scripts or DOM nodes into the page and is excluded from screen capture so vision models don't see themselves (Linux currently degrades gracefully without a native OS overlay while keeping full CLI/MCP/CDP/daemon functionality). Click the page or double-tap `Esc`: the agent pauses immediately and waits silently at **zero token cost**; hand back and it re-checks the page before resuming.
- **Compact & incremental semantic snapshots.** Pure CDP `Accessibility.getFullAXTree` + `DOM.getBoxModel`, zero `Runtime.enable`, isolated-world execution. `@eN` refs with bounding boxes, page-generation fence, credential/URL redaction, and **`snapshot --since <snapshot_id|last>`** incremental delta mode that keeps `@eN` refs stable across SPA updates (cutting 72-element follow-up observations to ~356 tokens, -69% vs compact / -94% vs verbose). `read` extracts visible text in milliseconds instead of screenshot-and-OCR loops.
- **Deterministic replay with a gate.** `recipe` replays frequent flows at **0 tokens** using semantic anchors and parameters, with strict start-URL/anchor preconditions. Before an irreversible step (submit, pay, delete) it **stops and waits for you**. If the site changed, it stops and hands the agent a fresh snapshot to self-heal instead of blindly running the old plan.
- **Human-paced input.** Natural mouse trajectories, typing cadence with breathing pauses, anti-multi-window and non-click new-tab guards (`NEW_TAB_BLOCKED`) to avoid tripping risk controls.
- **Batch + daemon.** Multi-step `batch` in one process/connection with semantic `match`, `wait_text` and `assert_text`; a lightweight daemon keeps warm CDP sessions so step latency stays low.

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
uv run --extra mcp oone-browser mcp
```

> **Three-tier stealth hierarchy:** **Tier 1 (Best)** — `--attach` to your daily stock Chrome/Edge/Brave/Arc profile (`chrome://inspect/#remote-debugging` or a dedicated `--remote-debugging-port` shortcut) for real history, cookies, and extensions; **Tier 2 (Good)** — `--managed` headed stock browser (or POSIX zero-port `--remote-debugging-pipe` via `oone_browser.core.cdp_pipe`) for isolated tasks; **Tier 3 (CI Only)** — `--headless`, strictly for unauthenticated E2E/CI and never for personal accounts. Close the remote-debugging port when finished; `stop` never closes externally attached browsers.

Two reusable Skills ship in `skills/`: `skills/oone-browser/` (CLI/MCP playbook) and [`skills/human-browser-input/`](skills/human-browser-input/SKILL.md) (channel-agnostic humanized input policy reusable across any browser controller) — symlink either into your coding agent's skills directory.

## How it compares

Honest version, including where OONE loses:

| | OONE Browser | agent-browser | ego(lite) | Chrome DevTools MCP | Playwright MCP |
|---|---|---|---|---|---|
| Browser | Your stock Chrome/Edge/Brave/Arc | Chrome for Testing / attach | Own Chromium (must switch) | Chrome | Bundled engines |
| Login state | Daily profile, direct | Auth vault / saved state | Imported from Chrome | Attach possible | Mostly fresh profile |
| Takeover | **Native overlay, click-to-stop, double-Esc, zero-token wait** | Dashboard viewing | Space hand-off | Headed viewing | — |
| Replay | **Semantic recipe + irreversible-step gate, 0 tokens** | Saved flows (experimental) | Scripts | — | Test scripts |
| Debugging (console/network/perf) | — | Partial | Partial | **Best in class** | Strong (trace/mock) |
| Parallel tasks | Single instance per profile (`--profile` for isolated multi-profile) | Named sessions | **Spaces** | — | Grid/CI |
| Install | uv + Python 3.12 | Native binary | Finished browser app | npx | npx |
| License | AGPL-3.0 / Commercial | Apache-2.0 | MIT repo, closed browser | BSD-3-Clause | Apache-2.0 |

### Five hard metrics

OONE numbers are measured locally; competitor figures are vendor-reported or inferred from architecture. More stars is better.

| Metric | OONE | agent-browser | ego(lite) | DevTools MCP | Playwright MCP | browser-use | Stagehand |
|---|---|---|---|---|---|---|---|
| Anti-detection | ★★★★★ own-account scenario: stock browser, real login state, no automation flag, human pacing, zero Runtime.enable (bulk stranger-site scraping is not the target; no proxy/fingerprint rotation) | ★★★ Chrome for Testing is recognizable | ★★★★ real browser + inherited login, custom Chromium fingerprint | ★★★ Puppeteer, webdriver flag | ★★☆ bundled engines, fresh profile | ★★★★☆ cloud stealth + residential proxies + CAPTCHA | ★★★☆ cloud stealth |
| Accuracy | ★★★★☆ visual-order snapshot, disabled/hit-test guards, result verification | ★★★★ AX refs + hints + delta | ★★★★☆ kernel snapshot + locators | ★★★☆ debugging-first | ★★★★☆ auto-wait/assert | ★★★ model-driven, variable | ★★★★ real selectors + cache |
| Responsiveness | ★★★★☆ click-to-stop, double-Esc, zero-token wait; pacing is deliberate | ★★★ fast daemon, no takeover | ★★★★ parallel Spaces | ★★☆ heavy round trips | ★★★ CLI mode helps | ★★☆ model decision per step | ★★★ cache hits are fast |
| Token cost | ★★★★☆ ~4.6KB compact snapshot (72 elements), **~1.4KB (~356 tokens) `--since` delta**, recipe replay 0 tokens | ★★★★☆ minimal snapshot + delta | ★★★★★ vendor: 200–400 tokens/page | ★★ ~7,900 tokens of tool context by default | ★★★ heavy AX, CLI mode lighter | ★★ decision + probing every step | ★★★ LLM per step, cache exempt |
| Speed | ★★★ ~360ms CLI cold start (p50, v0.10.0; ~150ms import); offline CDP: ~55ms snapshot / ~162ms 3-step batch (live Chrome adds IPC/render) | ★★★★ Rust binary + daemon | ★★★★ kernel-direct scripting | ★★★ mature, many round trips | ★★★★ engine-level | ★★☆ model-bound | ★★★ native CDP |

If you need a debugger, use Chrome DevTools MCP. If you need parallel task workspaces and don't mind switching browsers, ego is great. If you want your agent to operate *your* browser, with your accounts, while you can grab control back at any second — that's OONE.

## Safety model

- Zero `Runtime.enable`; page JS runs in an isolated world; main-world fallback is **off by default** and explicitly marked when enabled.
- Passwords and sensitive URLs are redacted from snapshots and reads.
- JavaScript dialogs are handled by policy (`--dialog-policy dismiss|accept|manual`, default dismiss) instead of bricking the page.
- Daemon forwarding never re-executes a non-idempotent action on uncertain delivery; requests carry IDs with an idempotency cache.
- `stop` verifies process identity before terminating anything it owns, and never closes an externally attached browser.
- All runtime state lives in the OS user-data directory; the program directory stays read-only.

## Deep-dive docs & benchmarks

- **CDP Exposure Surface & Behavioral Stealth**: [docs/CDP_EXPOSURE_AND_STEALTH.md](docs/CDP_EXPOSURE_AND_STEALTH.md)
- **Reproducible 5-Metric Benchmark Report**: [benchmarks/RESULTS.md](benchmarks/RESULTS.md) (`uv run python benchmarks/run_benchmark.py --offline --runs 5`)
- **Roadmap**: [docs/ROADMAP.md](docs/ROADMAP.md)

## Status

Actively developed (`v0.11.1`); CI runs the full offline test suite, static correctness lint (`ruff`), and strict architecture/complexity gates (`C901 <= 15`, modules `<= 800` lines, static AST zero-`Runtime.enable` guard) on Windows, macOS, and Ubuntu, plus an opt-in real headless Chromium E2E smoke suite (`OONE_RUN_E2E=1 uv run --extra mcp pytest -q -s tests/e2e/`). Remaining open items: 30-second live demo GIF & optional PyPI publishing, built-in multi-tab workspace orchestration, and Linux native status banner (raw JS `console.log` capture is intentionally excluded to uphold zero `Runtime.enable` / `Console.enable`). Issues and PRs welcome.

## License & Trademark

- **Dual-licensed under [GNU AGPL-3.0](LICENSE) + Commercial License.** Free for personal use, personal commercial workflows, research, and open-source projects complying with AGPL-3.0 (including network-service source disclosure). If you want to embed, package, resell, or host OONE Browser in a **closed-source commercial product or proprietary paid SaaS/API** without AGPL-3.0 copyleft obligations, a separate written Commercial License is required.
- **OONE Trademark Protection (AGPL-3.0 Section 7(e)).** All rights to the **"OONE"** and **"OONE Browser"** marks are strictly reserved — code licensing grants zero trademark rights, and derivative distributions must rebrand. See [TRADEMARK.md](TRADEMARK.md) and [NOTICE](NOTICE).
