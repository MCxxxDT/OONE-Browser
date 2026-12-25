"""Intra-action human motor-control distributions: bell-curve speed, log-normal typing, hover dwell, and micro-drift (Issue #27).

Scope boundary: models tool-layer intra-action cadence (trajectory speed curve, click
scatter, keystroke inter-key intervals, pre-click hover dwell, opt-in idle micro-drift).
Macro session pacing (daily budget, task breaks) stays outside this module.
"""

from __future__ import annotations

import math
import random
from typing import Any

_PUNCT_PAUSE_CHARS = frozenset(",.?!;:，。？！；：")
_SHIFT_SYMBOLS = frozenset("!@#$%^&*()_+{}|:\"<>?~")
_ADJACENT_KEYS: dict[str, str] = {
    "a": "sq",
    "e": "wr",
    "i": "uo",
    "o": "ip",
    "n": "bm",
    "r": "et",
    "s": "ad",
    "t": "ry",
}


def minimum_jerk_progress(u: float) -> float:
    """Minimum-jerk 5th-order polynomial `10u^3 - 15u^4 + 6u^5` yielding a bell-shaped speed profile."""
    clamped = max(0.0, min(1.0, float(u)))
    return (clamped**3) * (10.0 + clamped * (-15.0 + 6.0 * clamped))


def sample_lognormal_delay(
    median: float,
    sigma: float,
    lo: float,
    hi: float,
    *,
    rng: random.Random | None = None,
) -> float:
    """Sample a right-skewed log-normal delay (mean > median) clamped safely to `[lo, hi]`."""
    if hi <= lo:
        return float(lo)
    r = rng or random
    mu = math.log(max(1e-4, float(median)))
    raw = r.lognormvariate(mu, max(0.05, float(sigma)))
    return max(float(lo), min(float(hi), raw))


def sample_mouse_step_delay(
    progress: float,
    *,
    rng: random.Random | None = None,
) -> float:
    """Per-segment pointer move delay coupled to a bell-shaped velocity curve (faster mid-stroke, slower near target)."""
    p = max(0.0, min(1.0, float(progress)))
    if p <= 0.16:
        return sample_lognormal_delay(0.0055, 0.28, 0.0025, 0.013, rng=rng)
    if p >= 0.78:
        return sample_lognormal_delay(0.0085, 0.30, 0.0040, 0.018, rng=rng)
    return sample_lognormal_delay(0.0036, 0.25, 0.0018, 0.0085, rng=rng)


def sample_hover_dwell_seconds(*, rng: random.Random | None = None) -> float:
    """Natural pre-click hover dwell pause after cursor arrives on target before `mousePressed`."""
    return sample_lognormal_delay(0.036, 0.35, 0.018, 0.115, rng=rng)


def _char_class(ch: str) -> str:
    if not ch:
        return "none"
    if ch in _PUNCT_PAUSE_CHARS:
        return "punct"
    if ch == " ":
        return "space"
    if ch.isdigit():
        return "digit"
    if ch.isupper() or ch in _SHIFT_SYMBOLS:
        return "upper_sym"
    if "a" <= ch <= "z":
        return "lower"
    return "other"


def sample_keystroke_delay_seconds(
    ch: str,
    prev_ch: str = "",
    *,
    rng: random.Random | None = None,
) -> float:
    """Content-aware right-skewed log-normal inter-key interval (IKI) in seconds."""
    cls = _char_class(ch)
    prev_cls = _char_class(prev_ch)
    if cls == "punct":
        return sample_lognormal_delay(0.105, 0.36, 0.052, 0.260, rng=rng)
    if cls == "space":
        return sample_lognormal_delay(0.048, 0.32, 0.022, 0.130, rng=rng)
    if cls in {"upper_sym", "digit"} or (
        prev_cls not in {"none", "space"} and cls != prev_cls
    ):
        return sample_lognormal_delay(0.064, 0.35, 0.028, 0.175, rng=rng)
    return sample_lognormal_delay(0.035, 0.34, 0.015, 0.105, rng=rng)


def maybe_sample_typo_char(
    ch: str,
    *,
    typo_rate: float = 0.0,
    rng: random.Random | None = None,
) -> str | None:
    """Optionally return an adjacent QWERTY typo char (default `typo_rate=0.0`, strictly opt-in)."""
    if typo_rate <= 0.0 or ch not in _ADJACENT_KEYS:
        return None
    r = rng or random
    if r.random() >= min(0.08, float(typo_rate)):
        return None
    return r.choice(_ADJACENT_KEYS[ch])


def sample_idle_micro_drift_path(
    origin: tuple[float, float],
    *,
    max_radius_px: float = 6.0,
    steps: int = 3,
    rng: random.Random | None = None,
) -> list[tuple[float, float]]:
    """Generate a tiny organic cursor micro-drift path around `origin` for opt-in idle waits."""
    r = rng or random
    ox, oy = float(origin[0]), float(origin[1])
    radius = max(1.0, min(14.0, float(max_radius_px)))
    n = max(1, min(6, int(steps)))
    pts: list[tuple[float, float]] = []
    cx, cy = ox, oy
    for _ in range(n):
        angle = r.uniform(0.0, 2.0 * math.pi)
        step_r = r.uniform(0.8, radius / max(1.0, n * 0.6))
        nx = max(ox - radius, min(ox + radius, cx + math.cos(angle) * step_r))
        ny = max(oy - radius, min(oy + radius, cy + math.sin(angle) * step_r))
        cx, cy = round(nx, 1), round(ny, 1)
        pts.append((cx, cy))
    return pts


def _segment_speeds(start: tuple[float, float], pts: list[tuple[float, float]]) -> list[float]:
    prev = start
    out: list[float] = []
    for pt in pts:
        out.append(math.hypot(pt[0] - prev[0], pt[1] - prev[1]))
        prev = pt
    return out


def evaluate_input_distributions(seed: int = 2026) -> dict[str, Any]:
    """Run deterministic statistical self-test over click scatter, mouse bell-curve, and typing IKI."""
    import statistics

    from .human_input import bezier_mouse_path, jitter_point_in_box

    rng = random.Random(seed)

    # 1. Click scatter inside a 140x42 button centered at (300, 200)
    clicks = [jitter_point_in_box(300.0, 200.0, 140.0, 42.0, rng=rng) for _ in range(200)]
    non_center = sum(1 for x, y in clicks if math.hypot(x - 300.0, y - 200.0) >= 3.0) / len(clicks)
    in_safe_box = all(abs(x - 300.0) <= 35.1 and abs(y - 200.0) <= 10.6 for x, y in clicks)

    # 2. Mouse bell-curve speed profile & short vs long overshoot discipline
    short_overshoots = 0
    for _ in range(60):
        pts = bezier_mouse_path((100.0, 100.0), (180.0, 100.0), rng=rng)
        if any(p[0] > 180.5 for p in pts):
            short_overshoots += 1

    long_overshoots = 0
    bell_ok_count = 0
    for _ in range(60):
        start, end = (50.0, 100.0), (500.0, 320.0)
        pts = bezier_mouse_path(start, end, rng=rng)
        if any(p[0] > 500.5 for p in pts):
            long_overshoots += 1
        speeds = _segment_speeds(start, pts)
        if len(speeds) >= 6:
            mid_avg = statistics.mean(speeds[len(speeds) // 3 : (2 * len(speeds)) // 3])
            edge_avg = statistics.mean([speeds[0], speeds[-1]])
            if mid_avg > edge_avg * 1.4:
                bell_ok_count += 1

    # 3. Content-aware log-normal typing IKI
    sample_text = "Hello World 2026, testing natural cadence! Switch to digits 4829 and symbols @#$. " * 6
    lower_d: list[float] = []
    upper_digit_d: list[float] = []
    punct_d: list[float] = []
    all_d: list[float] = []
    prev = ""
    for ch in sample_text:
        d = sample_keystroke_delay_seconds(ch, prev, rng=rng)
        all_d.append(d)
        cls = _char_class(ch)
        if cls == "punct":
            punct_d.append(d)
        elif cls in {"upper_sym", "digit"}:
            upper_digit_d.append(d)
        elif cls == "lower" and _char_class(prev) in {"lower", "space", "none"}:
            lower_d.append(d)
        prev = ch

    med_all = statistics.median(all_d)
    mean_all = statistics.mean(all_d)
    med_lower = statistics.median(lower_d)
    med_upper_digit = statistics.median(upper_digit_d)
    med_punct = statistics.median(punct_d)
    hover_samples = [sample_hover_dwell_seconds(rng=rng) for _ in range(100)]

    return {
        "click_scatter": {
            "samples": len(clicks),
            "non_center_ratio": round(non_center, 3),
            "unique_points": len(set(clicks)),
            "all_within_safe_interior": in_safe_box,
        },
        "mouse_trajectory": {
            "short_move_overshoot_count": short_overshoots,
            "long_move_overshoot_count": long_overshoots,
            "bell_curve_pass_ratio": round(bell_ok_count / 60.0, 3),
        },
        "typing_cadence": {
            "samples": len(all_d),
            "median_ms": round(med_all * 1000.0, 1),
            "mean_ms": round(mean_all * 1000.0, 1),
            "right_skewed_lognormal": mean_all > med_all,
            "lower_median_ms": round(med_lower * 1000.0, 1),
            "upper_or_digit_median_ms": round(med_upper_digit * 1000.0, 1),
            "punct_median_ms": round(med_punct * 1000.0, 1),
            "content_hierarchy_ok": med_punct > med_upper_digit > med_lower,
        },
        "hover_dwell": {
            "median_ms": round(statistics.median(hover_samples) * 1000.0, 1),
            "mean_ms": round(statistics.mean(hover_samples) * 1000.0, 1),
        },
    }
