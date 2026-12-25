"""Reproducible human-input distribution self-test & ASCII summary report (Issue #27).

Usage:
    uv run python benchmarks/audit_input_distribution.py
    uv run python benchmarks/audit_input_distribution.py --json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def main(argv: list[str] | None = None) -> int:
    from oone_browser.core.input_cadence import evaluate_input_distributions

    parser = argparse.ArgumentParser(description="Audit human-input statistical distributions (click, trajectory, typing)")
    parser.add_argument("--seed", type=int, default=2026, help="Deterministic RNG seed (default: 2026)")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Emit machine-readable JSON")
    args = parser.parse_args(argv)

    rep = evaluate_input_distributions(seed=int(args.seed))
    if args.as_json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0

    cs = rep["click_scatter"]
    mt = rep["mouse_trajectory"]
    tc = rep["typing_cadence"]
    hd = rep["hover_dwell"]
    print("## OONE Browser Human-Input Distribution Self-Test")
    print(f"- Click scatter (n={cs['samples']}): non_center={cs['non_center_ratio']*100:.1f}%, unique={cs['unique_points']}/{cs['samples']}, in_safe_box={cs['all_within_safe_interior']}")
    print(f"- Mouse trajectory (n=60): bell_curve_pass={mt['bell_curve_pass_ratio']*100:.1f}%, short_overshoot={mt['short_move_overshoot_count']}/60, long_overshoot={mt['long_move_overshoot_count']}/60")
    print(f"- Typing IKI (n={tc['samples']}): median={tc['median_ms']}ms < mean={tc['mean_ms']}ms (right_skew={tc['right_skewed_lognormal']}), lower={tc['lower_median_ms']}ms < upper/digit={tc['upper_or_digit_median_ms']}ms < punct={tc['punct_median_ms']}ms (hierarchy_ok={tc['content_hierarchy_ok']})")
    print(f"- Hover dwell (n=100): median={hd['median_ms']}ms, mean={hd['mean_ms']}ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
