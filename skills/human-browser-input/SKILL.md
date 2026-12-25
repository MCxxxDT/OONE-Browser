---
name: human-browser-input
description: Channel-agnostic humanized browser input strategy (minimum-jerk mouse trajectory, skewed click scatter, log-normal content-aware typing cadence, hover dwell, pacing boundary, and anti-detection red lines) reusable across CDP, Playwright, browser extensions, and OS input drivers.
---

# Human Browser Input Strategy (Channel-Agnostic Skill)

> Extracted from [OONE Browser](https://github.com/MCxxxDT/OONE-Browser) as a standalone, transport-agnostic input specification. Any browser agent — whether driving raw CDP `Input.*`, Playwright, WebDriver, browser extensions, or native OS mouse/keyboard APIs — can apply this exact behavioral policy.

---

## 1. Clear Boundary: Tool-Layer Input Cadence vs. Session-Layer Pacing

| Layer | Owns | Does NOT Own |
| :--- | :--- | :--- |
| **Tool-Layer Micro Input** *(this skill)* | Mouse trajectory curve & speed profile, off-center click scatter, pre-click hover dwell, log-normal content-aware typing IKI, wheel chunking, replay timing jitter | Daily hour limits, business schedules, multi-hour rest policies |
| **Agent / Session-Layer Macro Rhythm** | Natural LLM thinking gaps between turns, business-level task frequency, human handoff timing | Low-level pointer physics or per-character intervals |

> **Default principle (`auto` / `brisk`)**: Never stack artificial multi-second sleeps on top of normal agent thinking turns. Keep per-action human physics realistic without making interactive sessions feel sluggish.

---

## 2. Core Behavioral Primitives

### A. Mouse Trajectory (Minimum-Jerk Bell-Curve Speed + Long-Move Overshoot)
1. **Curved path**: Use a cubic Bezier path between the **persisted last cursor position** and the target point — never teleport directly from `(0, 0)` or jump linearly.
2. **Shape entropy**: Randomly alternate between single-arc curves (~60%) and asymmetric S-curves (~40%) with randomized control points (`t1 ∈ [0.18, 0.44]`, `t2 ∈ [0.56, 0.84]`).
3. **Bell-shaped speed profile (minimum-jerk)**: Parameterize distance using `p(u) = 10u³ - 15u⁴ + 6u⁵` (`u ∈ [0, 1]`) so pointer velocity starts near zero, peaks mid-stroke, and smoothly decelerates into the target. Pair with shorter inter-event delays mid-stroke (`~3–6 ms`) and slower ramp-up/approach delays (`~6–16 ms`).
4. **Overshoot discipline**:
   - Short moves (`< 140 px`): **0% overshoot** (humans rarely overshoot short targeted clicks).
   - Long moves (`>= 140 px`): **~20–25% probability** of a subtle `2.5–8.5 px` overshoot followed by a 2-step micro-correction strictly back onto the target.

### B. Click Target Scatter & Pre-Click Hover Dwell
1. **Avoid dead-center clustering**: Never click `(center_x, center_y)` repeatedly. Sample inside the safe inner **`±25%`** of the visible bounding box (clamped to the visible viewport when partially clipped) using an asymmetric off-center skew so `>= 80%` of clicks land off-center while `100%` stay safely inside rounded/pill buttons.
2. **Pre-click hover dwell**: Wait a right-skewed log-normal hover dwell (`median ~36 ms`, clamped `18–115 ms`) after arriving at the target before `mousePressed`, and hold press-to-release for `30–78 ms`.
3. **Repeat-point warning**: Emit a diagnostic warning when consecutive zero-jitter clicks hit identical pixel coordinates.

### C. Content-Aware Log-Normal Typing Cadence
Use a **right-skewed log-normal** inter-key interval (IKI) distribution (`mean > median`) instead of uniform random noise:
- **Lowercase flow**: `median ~35 ms` (`15–105 ms`).
- **Word-boundary space**: `median ~48 ms` (`22–130 ms`).
- **Uppercase / Shift-symbol / digit / class switch**: `median ~64 ms` (`28–175 ms`) to reflect shift-key and row-reach cost.
- **Clause/sentence punctuation** (`, . ? ! ; : ， 。 ？ ！ ； ：`): `median ~105 ms` (`52–260 ms`).
- **ASCII ↔ CJK/IME switch**: Insert a brief transition pause (`35–95 ms`); dispatch CJK/IME phrases in 2–5 char natural bursts (`42–105 ms`).
- **Paragraph breath pauses**: Every `75–115` typed characters, pause `220–580 ms`.
- **Optional typo + Backspace self-correction**: Keep **off by default (`typo_rate = 0.0`)** unless explicitly enabled, and always verify final text length/value matches intended input 100%.

### D. Wheel Scrolling & Replay Jitter
- **Sinusoidal wheel chunking**: Split `deltaY` into `3–5` sinusoidal-weighted chunks whose integer sum equals the exact requested `deltaY`, separated by `16–42 ms`.
- **Opt-in idle micro-drift**: Keep **off by default** so background cursor drift never conflicts with human takeover detection.
- **Deterministic replay jitter**: When replaying saved workflows/recipes, inject bounded inter-step timing jitter and fresh trajectory/scatter seeds so repeat runs never exhibit mechanical periodicity.

---

## 3. Pacing Profiles (`--pace`)

| Mode | Inter-Step Macro Wait | Intra-Action Micro Physics | When to Use |
| :--- | :--- | :--- | :--- |
| `auto` *(default)* | Skips artificial wait if real gap `>= 1.5 s`; light burst throttle on rapid calls | Full | Everyday Coding Agent sessions |
| `brisk` | None (`0 ms`) | Full | Fast interactive workflows where agent thinking already spaces calls |
| `stealth` | Burst throttle + periodic breather + reading-scaled dwell | Full | Elevated-sensitivity manual-supervised workflows |
| `none` | None | Minimal | Automated offline/CI testing only |

---

## 4. Non-Negotiable Anti-Detection Red Lines (Taboo List)

1. **NEVER call `Runtime.enable`, `Console.enable`, `Log.enable`, or `Debugger.enable`** over CDP — these re-open `Error.prepareStackTrace` side-channel detection.
2. **NEVER inject persistent `<div/>` or scripts into page main world** — run read-only DOM probes inside `Page.createIsolatedWorld` and render visual feedback in an OS-layer window if needed.
3. **NEVER launch with `--enable-automation`** or default to headless mode for real accounts. Respect the 3-tier stealth hierarchy:
   - **Tier 1 (Best)**: Attach to the user's daily stock browser profile.
   - **Tier 2 (Good)**: Headed stock browser with isolated profile (or zero-port `--remote-debugging-pipe` on POSIX).
   - **Tier 3 (CI Only)**: Headless mode — strictly for automated testing, never for personal accounts.
4. **NEVER attempt to solve, click through, or bypass CAPTCHAs / anti-bot gates** — pause immediately and hand control to the human user.

---

## 5. Reference Implementation & Distribution Verification

For full formulas, exact parameters, and statistical acceptance thresholds, see [references/distribution-spec.md](references/distribution-spec.md).

OONE Browser implements this full specification natively over zero-`Runtime.enable` CDP (`src/oone_browser/core/input_cadence.py` & `src/oone_browser/core/human_input.py`) and ships a reproducible self-test:

```bash
uv run python benchmarks/audit_input_distribution.py
```
