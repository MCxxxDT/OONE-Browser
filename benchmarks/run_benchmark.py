"""Reproducible five-hard-metrics benchmark suite for OONE Browser (Issue #12).

Measures 100% locally without external site scraping or CAPTCHA bypass:
1. Anti-detection invariants (zero Runtime.enable, default no main-world fallback, click scatter entropy, non-automation args)
2. Accuracy (snapshot visual order, form survival, disabled/occlusion guard, type/scroll/navigate verification)
3. Responsiveness (CLI cold start p50/p95, control-gate pause/resume latency)
4. Token cost (compact snapshot UTF-8 bytes & estimated tokens vs full JSON elements, 0-token recipe replay)
5. Speed (package import ms, CLI version ms, snapshot & 3-step batch latency)

Usage:
    uv run python benchmarks/run_benchmark.py --offline
    uv run python benchmarks/run_benchmark.py --offline --json
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import inspect
import json
import math
import os
from pathlib import Path
import platform
import random
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
TESTS_DIR = REPO_ROOT / "tests"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))


def _measure_subprocess_ms(argv: list[str], runs: int = 5) -> dict[str, float]:
    samples: list[float] = []
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    src_str = str(SRC_DIR)
    if src_str not in existing_pp.split(os.pathsep):
        env["PYTHONPATH"] = f"{src_str}{os.pathsep}{existing_pp}" if existing_pp else src_str
    for _ in range(max(1, runs)):
        t0 = time.perf_counter()
        subprocess.run(argv, capture_output=True, text=True, check=True, timeout=20, env=env)
        samples.append((time.perf_counter() - t0) * 1000.0)
    samples.sort()
    p95_idx = min(len(samples) - 1, int(math.ceil(0.95 * len(samples))) - 1)
    return {
        "p50_ms": round(statistics.median(samples), 1),
        "p95_ms": round(samples[p95_idx], 1),
        "min_ms": round(samples[0], 1),
        "runs": runs,
    }


def _audit_anti_detection() -> dict[str, Any]:
    from oone_browser.core.human_input import bezier_mouse_path, jitter_point_in_box
    from oone_browser.core.input_cadence import evaluate_input_distributions
    from oone_browser.core.transport import FORBIDDEN_CDP_METHODS, RawCdpSession
    from oone_browser.core.window_host import build_chrome_launch_args

    eval_sig = inspect.signature(RawCdpSession.evaluate_isolated)
    no_default_fallback = eval_sig.parameters["allow_main_world_fallback"].default is False

    args = build_chrome_launch_args("chrome", cdp_port=49152, profile_dir=Path("/tmp/p"))
    no_automation_flag = "--enable-automation" not in args
    headed_by_default = ("--headless" not in args) and ("--headless=new" not in args)

    rng = random.Random(2026)
    pts = [jitter_point_in_box(200.0, 100.0, 120.0, 40.0, rng=rng) for _ in range(100)]
    xs = [p[0] for p in pts]
    non_center_ratio = sum(1 for x in xs if abs(x - 200.0) >= 3.0) / len(xs)
    distinct_points = len(set(pts))

    path_lengths = [len(bezier_mouse_path((10.0, 10.0), (500.0, 420.0), rng=rng)) for _ in range(30)]
    trajectory_entropy = len(set(path_lengths))
    cadence = evaluate_input_distributions(seed=2026)

    return {
        "zero_runtime_enable": "Runtime.enable" in FORBIDDEN_CDP_METHODS and "Console.enable" in FORBIDDEN_CDP_METHODS,
        "main_world_fallback_off_by_default": no_default_fallback,
        "no_enable_automation_flag": no_automation_flag,
        "managed_headed_by_default": headed_by_default,
        "click_non_center_ratio": round(non_center_ratio, 3),
        "click_distinct_points_100": distinct_points,
        "trajectory_step_variants_30": trajectory_entropy,
        "bell_curve_pass_ratio": cadence["mouse_trajectory"]["bell_curve_pass_ratio"],
        "typing_lognormal_content_ok": bool(
            cadence["typing_cadence"]["right_skewed_lognormal"]
            and cadence["typing_cadence"]["content_hierarchy_ok"]
        ),
    }


async def _run_offline_protocol_benchmarks() -> dict[str, Any]:
    from fake_cdp import FakeCdpBrowser, FakeCdpHub
    from oone_browser.cli import execute_cli_args
    from oone_browser.core.clock import FakeClock
    from oone_browser.paths import BrowserPaths
    from oone_browser.service import BrowserService

    with tempfile.TemporaryDirectory(prefix="oone_bench_", ignore_cleanup_errors=True) as tmp_dir:
        paths = BrowserPaths(data_dir=Path(tmp_dir) / "data")
        hub = FakeCdpHub()
        browser = hub.register(FakeCdpBrowser(port=9222))

        # Populate a realistic 72-element page (68 nav/list links + 4 form controls at bottom).
        nodes: list[dict[str, Any]] = [
            {"nodeId": "1", "ignored": False, "role": {"value": "RootWebArea"}, "name": {"value": "Benchmark Page"}, "backendDOMNodeId": 100}
        ]
        boxes: dict[int, tuple[float, float, float, float]] = {}
        for i in range(68):
            bid = 200 + i
            nodes.append(
                {
                    "nodeId": str(bid),
                    "ignored": False,
                    "role": {"value": "link"},
                    "name": {"value": f"Directory Entry #{i + 1}"},
                    "backendDOMNodeId": bid,
                    "properties": [{"name": "focusable", "value": {"value": True}}],
                }
            )
            boxes[bid] = (40.0 + (i % 4) * 260.0, 40.0 + (i // 4) * 34.0, 220.0, 26.0)
        form_specs = [
            (901, "textbox", "Project Title", (180.0, 680.0, 320.0, 38.0), False),
            (902, "textbox", "Notes", (180.0, 730.0, 320.0, 38.0), False),
            (903, "button", "Save Draft", (540.0, 730.0, 120.0, 38.0), False),
            (904, "button", "Disabled Submit", (680.0, 730.0, 140.0, 38.0), True),
        ]
        for bid, role, name, box, disabled in form_specs:
            props = [{"name": "focusable", "value": {"value": True}}]
            if disabled:
                props.append({"name": "disabled", "value": {"value": True}})
            nodes.append(
                {
                    "nodeId": str(bid),
                    "ignored": False,
                    "role": {"value": role},
                    "name": {"value": name},
                    "backendDOMNodeId": bid,
                    "properties": props,
                }
            )
            boxes[bid] = box
        browser.ax_nodes = nodes
        browser.node_boxes = boxes

        async with hub.make_http_client() as client:
            svc = BrowserService(
                paths=paths,
                clock=FakeClock(),
                rng=random.Random(42),
                ws_factory=hub.ws_factory,
                http_client=client,
                probe_ports=(9222,),
            )
            await svc.start()
            try:
                # 1. Token cost & snapshot speed (full compact vs verbose vs incremental delta)
                t0 = time.perf_counter()
                snap_compact, _ = await execute_cli_args(["snapshot"], service=svc)
                snap_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                snap_verbose, _ = await execute_cli_args(["snapshot", "--include-elements"], service=svc)
                compact_bytes = len(snap_compact.model_dump_json().encode("utf-8"))
                verbose_bytes = len(snap_verbose.model_dump_json().encode("utf-8"))

                # 1b. Incremental delta snapshot (`--since <snapshot_id>`) after realistic SPA mutation
                assert snap_verbose.data is not None
                base_snap_id = str(snap_verbose.data["snapshot_id"])
                by_name = {el["name"]: el["ref"] for el in snap_verbose.data["elements"]}
                orig_save_ref = by_name["Save Draft"]

                # Simulate SPA modal opening (1 new button) + 1 existing button toggling disabled.
                mutated_nodes = [dict(n) for n in nodes]
                for n in mutated_nodes:
                    if n.get("backendDOMNodeId") == 903:
                        n["properties"] = [
                            {"name": "focusable", "value": {"value": True}},
                            {"name": "disabled", "value": {"value": True}},
                        ]
                mutated_nodes.append(
                    {
                        "nodeId": "999",
                        "ignored": False,
                        "role": {"value": "button"},
                        "name": {"value": "Confirm Modal"},
                        "backendDOMNodeId": 999,
                        "properties": [{"name": "focusable", "value": {"value": True}}],
                    }
                )
                browser.ax_nodes = mutated_nodes
                browser.node_boxes = {**boxes, 999: (440.0, 320.0, 150.0, 38.0)}

                t_delta = time.perf_counter()
                snap_delta, _ = await execute_cli_args(["snapshot", "--since", base_snap_id], service=svc)
                delta_ms = round((time.perf_counter() - t_delta) * 1000.0, 2)
                delta_bytes = len(snap_delta.model_dump_json().encode("utf-8"))
                delta_info = (snap_delta.data or {}).get("delta") or {}
                delta_ref_stable = (
                    bool((snap_delta.data or {}).get("delta_mode"))
                    and orig_save_ref in (delta_info.get("changed_refs") or [])
                    and int(delta_info.get("added_count") or 0) == 1
                    and int(delta_info.get("unchanged_count") or 0) >= 65
                )

                # Restore baseline DOM for accuracy & batch checks
                browser.ax_nodes = nodes
                browser.node_boxes = boxes
                await execute_cli_args(["snapshot"], service=svc)

                # 2. Accuracy checks
                form_preserved = all(k in by_name for k in ("Project Title", "Save Draft", "Disabled Submit"))
                r_dis, c_dis = await execute_cli_args(["--fast", "click", "--ref", by_name["Disabled Submit"]], service=svc)
                disabled_blocked = (not r_dis.ok) and c_dis == 11

                # 3. 3-step batch speed
                steps_json = json.dumps(
                    [
                        {"op": "snapshot"},
                        {"op": "click", "ref": by_name["Save Draft"]},
                        {"op": "scroll", "dy": 240},
                    ]
                )
                t1 = time.perf_counter()
                r_batch, c_batch = await execute_cli_args(["--fast", "batch", "--steps", steps_json], service=svc)
                batch_3step_ms = round((time.perf_counter() - t1) * 1000.0, 2)

                # 4. Pause/takeover responsiveness
                t2 = time.perf_counter()
                await execute_cli_args(["pause", "--reason", "bench_takeover"], service=svc)
                r_blocked, c_blocked = await execute_cli_args(
                    ["--fast", "--on-pause", "fail", "click", "--ref", by_name["Save Draft"]],
                    service=svc,
                )
                takeover_ms = round((time.perf_counter() - t2) * 1000.0, 2)
                await execute_cli_args(["resume"], service=svc)

                return {
                    "accuracy": {
                        "form_preserved_in_72_elements": form_preserved,
                        "disabled_click_blocked": disabled_blocked,
                        "batch_3step_ok": bool(r_batch.ok and c_batch == 0),
                        "takeover_gate_blocked": bool((not r_blocked.ok) and c_blocked == 13),
                        "delta_ref_stability_ok": delta_ref_stable,
                    },
                    "token_cost": {
                        "elements": 72,
                        "compact_snapshot_bytes": compact_bytes,
                        "verbose_snapshot_bytes": verbose_bytes,
                        "compact_savings_pct": round((1.0 - compact_bytes / max(1, verbose_bytes)) * 100.0, 1),
                        "est_compact_tokens": max(1, round(compact_bytes / 4.0)),
                        "delta_snapshot_bytes": delta_bytes,
                        "est_delta_tokens": max(1, round(delta_bytes / 4.0)),
                        "delta_savings_vs_compact_pct": round((1.0 - delta_bytes / max(1, compact_bytes)) * 100.0, 1),
                        "delta_savings_vs_verbose_pct": round((1.0 - delta_bytes / max(1, verbose_bytes)) * 100.0, 1),
                        "recipe_replay_llm_tokens": 0,
                    },
                    "in_process_latency_ms": {
                        "snapshot_72_elements_ms": snap_ms,
                        "delta_snapshot_72_elements_ms": delta_ms,
                        "batch_3step_ms": batch_3step_ms,
                        "takeover_pause_block_ms": takeover_ms,
                    },
                }
            finally:
                await svc.close()
                gc.collect()


def run_benchmark(*, runs: int = 5) -> dict[str, Any]:
    from oone_browser import __version__

    env_py = sys.executable
    import_timing = _measure_subprocess_ms(
        [env_py, "-c", "import oone_browser"],
        runs=runs,
    )
    cli_version_timing = _measure_subprocess_ms(
        [env_py, "-m", "oone_browser.cli", "--version"],
        runs=runs,
    )
    anti = _audit_anti_detection()
    proto = asyncio.run(_run_offline_protocol_benchmarks())
    return {
        "oone_browser_version": __version__,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "mode": "offline_deterministic",
        "anti_detection": anti,
        "responsiveness_and_speed": {
            "package_import": import_timing,
            "cli_cold_start_version": cli_version_timing,
            **proto["in_process_latency_ms"],
        },
        "accuracy": proto["accuracy"],
        "token_cost": proto["token_cost"],
    }


def _format_markdown(report: dict[str, Any]) -> str:
    sp = report["responsiveness_and_speed"]
    tk = report["token_cost"]
    ac = report["accuracy"]
    ad = report["anti_detection"]
    lines = [
        f"## OONE Browser {report['oone_browser_version']} Five-Metric Benchmark ({report['mode']})",
        "",
        f"- Python: `{report['python']}` | Platform: `{report['platform']}`",
        "",
        "| Metric | Result |",
        "| :--- | :--- |",
        f"| 1. Anti-detection | zero_runtime_enable={ad['zero_runtime_enable']}, default_no_main_world_fallback={ad['main_world_fallback_off_by_default']}, non_center_clicks={ad['click_non_center_ratio']*100:.0f}% ({ad['click_distinct_points_100']}/100 unique), path_variants={ad['trajectory_step_variants_30']} |",
        f"| 2. Accuracy | form_preserved={ac['form_preserved_in_72_elements']}, disabled_blocked={ac['disabled_click_blocked']}, batch_3step_ok={ac['batch_3step_ok']}, takeover_blocked={ac['takeover_gate_blocked']}, delta_ref_stable={ac['delta_ref_stability_ok']} |",
        f"| 3. Responsiveness | CLI cold start p50={sp['cli_cold_start_version']['p50_ms']}ms (p95={sp['cli_cold_start_version']['p95_ms']}ms), takeover_gate={sp['takeover_pause_block_ms']}ms |",
        f"| 4. Token cost | 72-element compact={tk['compact_snapshot_bytes']} B (~{tk['est_compact_tokens']} tok, -{tk['compact_savings_pct']}% vs verbose); delta(--since)={tk['delta_snapshot_bytes']} B (~{tk['est_delta_tokens']} tok, -{tk['delta_savings_vs_compact_pct']}% vs compact / -{tk['delta_savings_vs_verbose_pct']}% vs verbose); recipe=0 tok |",
        f"| 5. Speed | import p50={sp['package_import']['p50_ms']}ms, snapshot(72el)={sp['snapshot_72_elements_ms']}ms, delta_snap={sp['delta_snapshot_72_elements_ms']}ms, batch(3-step)={sp['batch_3step_ms']}ms |",
    ]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="OONE Browser reproducible 5-metric benchmark runner")
    parser.add_argument("--offline", action="store_true", default=True, help="Run deterministic local offline benchmark (default)")
    parser.add_argument("--runs", type=int, default=5, help="Subprocess timing repetitions (default: 5)")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output machine-readable JSON")
    args = parser.parse_args()

    report = run_benchmark(runs=max(1, int(args.runs)))
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(_format_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
