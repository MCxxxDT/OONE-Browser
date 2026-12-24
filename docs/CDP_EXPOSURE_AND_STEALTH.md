# OONE Browser CDP Exposure Surface & Behavioral Anti-Detection Guide

> This document transparently specifies which Chrome DevTools Protocol (CDP) surfaces OONE Browser touches, which surfaces it strictly forbids, how behavioral distribution is modeled, and where the inherent boundaries of local CDP automation lie.

---

## 1. Protocol Surface Matrix (Used vs. Strictly Forbidden)

OONE Browser enforces a hard transport-layer denylist (`FORBIDDEN_CDP_METHODS` in `src/oone_browser/core/transport.py`). Any attempt to invoke a forbidden method fails immediately before writing to the WebSocket.

| CDP Domain / Method | Status | Rationale |
| :--- | :--- | :--- |
| `Runtime.enable` | **Strictly Forbidden** | Primary signal inspected by anti-bot detectors (serializes console/exception side-channel probes). |
| `Console.enable` | **Strictly Forbidden** | Redundant legacy runtime console hook with identical detection risk. |
| `Log.enable` | **Strictly Forbidden** | Browser log hook blocked alongside `Runtime.enable`. |
| `Debugger.enable` | **Strictly Forbidden** | Triggers script-debugging traps and timing checks. |
| `Page.createIsolatedWorld` + `Runtime.evaluate(contextId=...)` | **Allowed (Default)** | Executes short read-only probes inside a nameless isolated world (`allow_main_world_fallback=False` by default; zero persistent DOM/window mutations). |
| `Accessibility.getFullAXTree` / `DOM.getBoxModel` / `DOM.getContentQuads` | **Allowed** | Read-only semantic snapshot & exact CSS bounds without enabling `DOM` or `Accessibility` event streams. |
| `DOM.setFileInputFiles` / `Browser.setDownloadBehavior` | **Allowed** | Pure CDP file upload and isolated per-profile download capture without JS injection. |
| `Input.dispatchMouseEvent` / `Input.dispatchKeyEvent` / `Input.insertText` | **Allowed** | Native browser input events (`isTrusted === true`) driven by humanized trajectories and cadence. |
| `Emulation.setFocusEmulationEnabled` | **Allowed (Scoped)** | Enables background-window interaction without stealing OS foreground focus; cleaned up with a bounded 1.5s timeout. |
| `Page.enable` (ref-counted during commands only) | **Allowed (Scoped)** | Handles `Page.javascriptDialogOpening` millisecond-fast so native `alert`/`confirm`/`prompt` never brick a tab. |
| `Network.enable` (on-demand in `logs` / `watch`) | **Allowed (On-Demand)** | Collects redacted network failure summaries or change events without touching `Runtime.enable`. |
| `Network.getCookies` / `Network.setCookies` | **Allowed (Explicit `state` cmds)** | Exports/imports session cookies to `0600` files with zero stdout secret echo. |

### Why Raw JS Console Logs Are Intentionally Excluded
In `oone-browser logs`, raw `console.log` / `console.error` hooking is intentionally **disabled** (`console_capture_disabled_for_stealth: true`) because capturing them via CDP requires `Runtime.enable` or `Console.enable` (or main-world `window.console` monkey-patching). Instead, `logs` relies purely on redacted `Network` events, isolated-world `performance` resource timings, and visible `[role="alert"]` banners.

---

## 2. Behavioral Distribution Layer (`v0.9.0`+)

To avoid robotic statistical fingerprints while remaining fast for AI agents:

1. **Non-Center Skewed Click Distribution**:
   - `jitter_point_in_box` samples asymmetrically skewed off-center coordinates strictly inside the safe inner `±25%` interior of each element box (protecting against misses on rounded pill buttons while eliminating dead-center clustering: **87% non-center, 100/100 unique points** in offline benchmark).
   - Repeated zero-variance `--no-jitter` clicks at identical coordinates emit an explicit warning.
2. **High-Entropy Mouse Trajectories**:
   - `bezier_mouse_path` randomly alternates between single-arc and asymmetric S-curves with variable control points and smoothstep velocity profiles.
   - Longer natural moves (`>= 140px`) include a 25% probability of subtle target overshoot (2.5–8.5px) followed by micro-correction back onto the exact target.
3. **Typing Cadence & Mixed ASCII/CJK Transitions**:
   - Variable Gaussian per-character intervals, natural breath pauses on longer paragraphs, punctuation micro-pauses (`,`, `.`, `;`, `，`, `。`, etc.), and realistic IME transition pauses when switching between ASCII and CJK runs.
4. **Four Pacing Modes (`--pace auto | brisk | stealth | none`)**:
   - `auto` *(default)*: Observes real wall-clock macro gaps between agent commands; when upstream LLM thinking already introduced `>= 1.5s`, skips artificial inter-step sleep while still applying burst throttling on rapid-fire calls.
   - `brisk`: Zero artificial inter-step waits while retaining all intra-action micro-humanization (curved paths, skewed click scatter, typing jitter) — ideal for responsive agent loops.
   - `stealth`: Full macro + micro pacing (burst throttle, soft rest after sustained bursts, reading-scaled dwell).
   - `none`: Skips pacing delays (for local testing or explicitly low-sensitivity flows).
5. **Controlled Recipe Replay Jitter**:
   - Non-`--fast` Stage 3 recipe replay injects bounded random inter-step jitter so automated replays never exhibit fixed-period mechanical timing.

---

## 3. Process, Port & Visual Overlay Hygiene

- **No `--enable-automation` flag**: Managed launches use stock Chromium/Chrome/Edge/Brave/Arc binaries with `--disable-blink-features=AutomationControlled` and `--hide-crash-restore-bubble`, never bundled headless/Playwright-patched browsers.
- **Random Ephemeral Loopback Port**: Fresh managed browser instances allocate a free high loopback port instead of hardcoding a predictable debugging port like `9335`.
- **Zero DOM Overlay Injection**: Native visual feedback (glow border, live cursor, takeover pill) runs as an independent OS window (`Win32/GDI+` on Windows, `AppKit/CoreGraphics` on macOS) with OS capture exclusion enabled by default (`WDA_EXCLUDEFROMCAPTURE` / `NSWindow.sharingType = .none`). Zero `<div/>` or script tags are ever added to target pages.

---

## 4. Honest Exposure Boundaries & Best Practices

1. **Prefer Attaching to Your Daily Browser (`--attach`) for High-Sensitivity Accounts**:
   - A fresh `--managed` profile starts with an empty cookie jar, empty history, and fresh local storage — even with perfect CDP hygiene, brand-new profiles naturally attract higher scrutiny on sensitive sites.
   - Launching your regular daily browser with `--remote-debugging-port=<port>` and connecting with `oone-browser start --attach --port <port>` preserves your genuine browser profile, extensions, and long-lived session trust.
2. **What Local CDP Cannot Hide**:
   - Launching any browser with `--remote-debugging-port` binds a local `127.0.0.1` WebSocket endpoint visible to local processes; OONE Browser binds loopback only and never exposes remote interfaces.
   - Site-side IP reputation, account trust score, server-side rate limits, and behavioral anomaly models over days/weeks cannot be bypassed by any client-side protocol choice.
3. **Explicit Non-Goals (Hard Red Lines)**:
   - OONE Browser **never** attempts to solve or bypass CAPTCHAs, proof-of-work gates, or mandatory human verification — when encountered, agents must hand control to the human user (`show` + `pause` + `await-resume` / click-to-takeover).
