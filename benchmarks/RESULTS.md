# OONE Browser Public Reproducible Benchmark Results (`v0.10.0`)

> 100% locally reproducible using [`benchmarks/run_benchmark.py`](run_benchmark.py) with zero external site scraping and zero CAPTCHA bypass.

## Test Environment & Methodology

- **Version**: `oone-browser 0.10.0`
- **Platform**: `Windows-11-10.0.26300-SP0` | **Python**: `3.12.14`
- **Command**: `uv run python benchmarks/run_benchmark.py --offline --runs 5 --json`
- **Fixture**: 72-element realistic page (68 directory links + 4 bottom form controls including a disabled submit button), followed by a same-URL SPA mutation (1 modal button added, 1 button toggled disabled, 70 unchanged).
- **Honest Scope Caveat**: In-process protocol latencies (`snapshot`, `delta_snap`, `batch`, `takeover_gate`) run against the local in-memory `FakeCdpBrowser` transport to guarantee deterministic cross-OS reproducibility. Real-browser wall-clock times add Chromium IPC/rendering time (typically ~150–250ms for a full real-Chrome AX snapshot, whereas token/byte payload ratios and anti-detection invariants are identical between offline and live Chrome).

---

## Measured 5-Metric Summary (`v0.10.0`, 5 runs)

| Dimension | Metric | Measured Result (`v0.10.0`) |
| :--- | :--- | :--- |
| **1. Anti-detection** | Zero `Runtime.enable` / `Console.enable` / `Log.enable` / `Debugger.enable` | `true` (hard transport denylist) |
| | Main-world fallback disabled by default | `true` (`allow_main_world_fallback=False`) |
| | No `--enable-automation` flag | `true` |
| | Skewed non-center click distribution (100 samples, inner ±25% box) | **87%** non-center (**100/100** unique points) |
| | Bezier trajectory entropy (30 moves) | 4 distinct step profiles + arc/S-curve + 25% long-move overshoot |
| **2. Accuracy** | Form controls preserved under 72-element truncation | `true` |
| | Disabled button blocked before click (`ELEMENT_DISABLED`, exit 11) | `true` |
| | 3-step batch closed-loop success | `true` |
| | Manual takeover gate blocks action immediately (exit 13) | `true` |
| | Incremental delta `--since` preserves stable `@eN` refs across SPA mutation | `true` |
| **3. Responsiveness** | CLI cold start (`--version`, 5 runs) | **p50 = 359.8 ms** (p95 = 380.8 ms, min = 352.6 ms) |
| | Takeover pause-gate enforcement (in-process) | **56.83 ms** |
| **4. Token Cost** | 72-element verbose snapshot (`--include-elements`) | `25,561 B` (~6,390 est. tokens) |
| | 72-element compact snapshot (default) | **`4,599 B`** (~1,150 est. tokens, **-82.0%** vs verbose) |
| | 72-element **incremental delta (`--since <id>`)** after 2-element SPA mutation | **`1,426 B`** (~356 est. tokens, **-69.0%** vs compact / **-94.4%** vs verbose) |
| | Stage 3 semantic recipe replay | **`0` LLM tokens** |
| **5. Speed** | Python package import (`import oone_browser`, lazy) | **p50 = 150.2 ms** (min = 138.6 ms) |
| | Full compact snapshot (72 elements, offline CDP) | **54.65 ms** |
| | Incremental delta snapshot (72 elements, offline CDP) | **55.83 ms** |
| | 3-step `batch` (`snapshot` + `click` + `scroll`, offline CDP) | **161.76 ms** |

---

## Architecture Health & Quality Metrics (Issue #15, #17, #19, #20)

Verified automatically in CI via `python scripts/check_architecture.py` and `ruff check --select F,E4,E7,E9,W`:

| Health Metric | `v0.9.0` Baseline | `v0.10.0` | Current (Full Optimization) | Strict Budget Gate |
| :--- | :---: | :---: | :---: | :---: |
| `service.py` facade size | 1,775 lines | ~345 lines | **~345 lines** (-80.5%) | `<= 800` lines |
| Max single module size (`src/`) | 1,775 lines | 1,503 lines | **798 lines** (62 modules, 0 legacy caps) | `<= 800` lines |
| Functions exceeding McCabe `C901 > 15` | 29 | 25 (ratcheted) | **0** (`max_c901 = 15`, 0 legacy caps) | `0` |
| `platform/` -> `core/` reverse imports | 3 files | 0 (acyclic) | **0** (acyclic) | `0` |
| Broad `except Exception` catches (`src/`) | 82 | 19 | **15** (-81.7%) | `<= 18` |
| `ruff` correctness (`F,E4,E7,E9,W`, repo-wide) | 55+ | 3 `F821` in `daemon.py` | **0** (enforced in CI) | `0` |

### CLI Cold-Start & Warm Daemon Fast-Path (Linux x86_64, Python 3.12.16)

Measured on Linux (`Linux-6.18.65-x86_64`, Python `3.12.16`, 5 runs) after deferring eager `asyncio` import in `cli.py` and adding stdlib-only synchronous socket RPC forwarding in `daemon_client.py`:

| Metric | Before Optimization | After Optimization | Delta |
| :--- | :---: | :---: | :---: |
| `import oone_browser.cli` (subprocess) | 191.2 ms | **72.5 ms** (skips `asyncio`/`pydantic`/`httpx`/`websockets`) | **-62%** |
| `oone-browser --version` (p50, 5 runs) | 169.0 ms | **99.6 ms** (min `97.3 ms`, p95 `106.9 ms`) | **-41%** |
| `import oone_browser` (p50, 5 runs) | — | **46.8 ms** (min `46.1 ms`) | lazy |
| Real headless Chrome 158 E2E smoke suite (`tests/e2e/`) | — | **2/2 suites passed** (`~8.7 s`, zero external network) | opt-in CI |

---

## Reproduce Locally

```bash
# Human-readable Markdown summary
uv run python benchmarks/run_benchmark.py --offline --runs 5

# Machine-readable JSON for cross-version tracking
uv run python benchmarks/run_benchmark.py --offline --runs 5 --json

# Architecture health, complexity & dependency-direction gate
uv run python scripts/check_architecture.py

# Static correctness lint gate (matches CI)
uvx ruff check --select F,E4,E7,E9,W src tests scripts benchmarks

# Opt-in real headless Chromium E2E smoke suite (requires local Chrome/Chromium)
OONE_RUN_E2E=1 uv run --extra mcp pytest -q -s tests/e2e/
```
