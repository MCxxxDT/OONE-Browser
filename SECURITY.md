# Security Policy

## Supported Versions

Security fixes are maintained on the latest `main` release line:

| Version | Supported |
| :--- | :--- |
| `0.14.x` (`main`) | Yes |
| `< 0.14.0` | No (upgrade to latest) |

## Security Model & Guarantee Boundaries

OONE Browser is designed as a controllable, human-in-the-loop browser hand for personal-account AI workflows — not a silent headless scraper and not an OS-level malware sandbox.

Before filing a security report or deploying OONE Browser in sensitive workflows, read the full guarantee & non-goal specification:

- **[docs/SECURITY_MODEL.md](docs/SECURITY_MODEL.md)** — Trust boundary, gated recipes, daily login-state protection (`state import` external gate), OS-native overlay & takeover guarantees, redaction scope, and local CDP/daemon security assumptions.
- **[docs/CDP_EXPOSURE_AND_STEALTH.md](docs/CDP_EXPOSURE_AND_STEALTH.md)** — Exact CDP domains used vs. strictly forbidden (`Runtime.enable` / `Console.enable` / `Log.enable` / `Debugger.enable`), behavioral modeling, and stealth hierarchy.

## Reporting a Vulnerability

**Do NOT open a public GitHub issue for security vulnerabilities.**

Please report security issues privately using GitHub Private Vulnerability Reporting:

- https://github.com/MCxxxDT/OONE-Browser/security/advisories/new

### Never Post Sensitive Data Publicly

Never paste exported `state export` JSON files, raw cookies, `localStorage` tokens, `daemon.json` / `overlay.json` bearer tokens, or unredacted personal URLs into public GitHub issues, pull requests, or discussions.

### What to Include in a Report

1. Affected version / commit SHA and OS (`Windows` / `macOS` / `Linux`).
2. Component affected (e.g., `state import` gate, recipe confirmation/invariance gate, redaction, daemon auth, CDP loopback check, PID verification).
3. Minimal reproduction steps or failing offline test case.
4. Expected guarantee (per [docs/SECURITY_MODEL.md](docs/SECURITY_MODEL.md)) vs. observed behavior.

### In-Scope vs. Out-of-Scope

**In scope:**
- Bypass of the `state import` external-browser gate (`EXTERNAL_STATE_IMPORT_BLOCKED`).
- Bypass of `FORBIDDEN_CDP_METHOD` (`Runtime.enable` / `Console.enable` / `Log.enable` / `Debugger.enable`) or unintended main-world JS fallback without `main_world_fallback` signaling.
- Bypass of recipe precondition, risk confirmation, or post-takeover invariance gates.
- Bypass of loopback-only CDP enforcement (`assert_loopback_cdp_url`), daemon bearer/UDS authentication, or PID-identity verification on `stop` / overlay shutdown.
- Secret echo in stdout/JSON/compact output for `type`, `state export`, `state import`, `watch` WebSocket frames, or known secret patterns in `core/redaction.py`.

**Out of scope:**
- Local privilege escalation or attacks initiated by an already-compromised same-UID OS user or root process (see trust boundary in `docs/SECURITY_MODEL.md`).
- Site-side anti-bot scoring, CAPTCHAs, or account risk controls (OONE Browser intentionally refuses to bypass CAPTCHAs and instead hands control to the human user).
- Semantic prompt injection carried in arbitrary web page text returned by `read` / `snapshot` (must be handled by the host agent's instruction hierarchy and human approval gates).
