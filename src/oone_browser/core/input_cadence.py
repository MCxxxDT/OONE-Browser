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


_BUTTON_MASKS: dict[str, int] = {
    "none": 0,
    "left": 1,
    "right": 2,
    "middle": 4,
}


def mouse_button_mask(button: str) -> int:
    """Return W3C/CDP `buttons` bitmask for a mouse button name (`left=1, right=2, middle=4`)."""
    return _BUTTON_MASKS.get(str(button or "none").strip().lower(), 0)


def minimum_jerk_progress(u: float) -> float:
    """Minimum-jerk 5th-order polynomial `10u^3 - 15u^4 + 6u^5` yielding a bell-shaped speed profile."""
    clamped = max(0.0, min(1.0, float(u)))
    return (clamped**3) * (10.0 + clamped * (-15.0 + 6.0 * clamped))


def sigma_lognormal_progress(u: float, skew: float = 0.66) -> float:
    """Right-skewed human motor-control progress (early velocity peak ~0.30-0.40, long deceleration tail)."""
    clamped = max(0.0, min(1.0, float(u)))
    if clamped <= 0.0:
        return 0.0
    if clamped >= 1.0:
        return 1.0
    gamma = max(0.50, min(1.0, float(skew)))
    return minimum_jerk_progress(clamped**gamma)


def mouse_burst_group_size(
    progress: float,
    total_pts: int,
    *,
    is_drag: bool = False,
    rng: random.Random | None = None,
) -> int:
    """Group mid-stroke pointer points into 2-3 packet bursts for native Chromium coalescing & Fitts speed."""
    p = max(0.0, min(1.0, float(progress)))
    if is_drag:
        if total_pts < 26 or p <= 0.20 or p >= 0.80:
            return 1
        r = rng or random
        return 2 if r.random() < 0.45 else 1
    if total_pts < 10 or p <= 0.14 or p >= 0.84:
        return 1
    r = rng or random
    if total_pts >= 18:
        return r.choice((2, 2, 3))
    return r.choice((1, 2, 2))


def sample_mouse_burst_delay(
    progress: float,
    burst_size: int = 1,
    *,
    is_drag: bool = False,
    rng: random.Random | None = None,
) -> float:
    """Natural inter-burst pause spanning varied frame ticks (preserves frame CV & brisk Fitts speed)."""
    p = max(0.0, min(1.0, float(progress)))
    if is_drag:
        if p <= 0.18 or p >= 0.80:
            return sample_lognormal_delay(0.020, 0.32, 0.009, 0.044, rng=rng)
        return sample_lognormal_delay(0.012, 0.34, 0.005, 0.028, rng=rng)
    if p <= 0.16:
        return sample_lognormal_delay(0.0082, 0.34, 0.0035, 0.018, rng=rng)
    if p >= 0.70:
        return sample_lognormal_delay(0.0115, 0.36, 0.0045, 0.026, rng=rng)
    if burst_size >= 2:
        return sample_lognormal_delay(0.0068, 0.38, 0.0028, 0.018, rng=rng)
    return sample_mouse_step_delay(p, rng=rng)


def fitts_move_duration_seconds(
    dist: float,
    target_width: float = 40.0,
    *,
    rng: random.Random | None = None,
) -> float:
    """Compute Fitts's Law movement duration MT = a + b * log2(D/W + 1) targeting human 4.0-7.5 bits/s."""
    r = rng or random
    d = max(1.0, float(dist))
    w = max(14.0, float(target_width) if target_width and target_width > 4.0 else 40.0)
    index_of_difficulty = math.log2(d / w + 1.0)
    intercept = r.uniform(0.045, 0.075)
    slope = r.uniform(0.085, 0.130)
    raw = intercept + slope * index_of_difficulty
    return max(0.075, min(0.520, raw))


def bezier_mouse_path(
    start: tuple[float, float],
    end: tuple[float, float],
    steps: int | None = None,
    *,
    rng: random.Random | None = None,
) -> list[tuple[float, float]]:
    """Generate a curved, right-skewed cubic Bezier mouse path (straightness ~0.92-0.96, max step <50px)."""
    r = rng or random
    sx, sy = float(start[0]), float(start[1])
    ex, ey = float(end[0]), float(end[1])
    dx, dy = ex - sx, ey - sy
    dist = math.hypot(dx, dy)
    if dist < 1.0:
        return [(round(ex, 1), round(ey, 1))]

    if steps is None:
        # Keep right-skewed peak step strictly below 50px while preserving varied step counts across runs.
        min_safe = math.ceil(dist / 20.0)
        n_steps = max(10, min(48, max(min_safe, int(dist / 32.0) + 7) + r.randint(0, 4)))
    else:
        n_steps = max(2, int(steps))
    nx, ny = -dy / dist, dx / dist
    # Natural human wrist/arm C-arc curvature (82% single-sided, 18% mild S-arc); scale proportionally on short hops.
    spread_floor = 16.0 if dist >= 45.0 else max(1.5, dist * 0.25)
    spread = min(165.0, max(spread_floor, dist * r.uniform(0.22, 0.36)))
    sign1 = r.choice((-1.0, 1.0))
    sign2 = sign1 if r.random() < 0.82 else -sign1
    dev1 = sign1 * r.uniform(spread * 0.62, spread)
    dev2 = sign2 * r.uniform(spread * 0.50, spread * 0.96)
    t1 = r.uniform(0.20, 0.40)
    t2 = r.uniform(0.60, 0.82)
    # Right-skewed peak velocity (rtPV ~0.32-0.42) leaves ample margin below strict <0.54 detectors.
    skew = 0.62 + 0.08 * ((t1 - 0.20) / 0.20)
    # Subtle organic hand tremor orthogonal to motion (fades smoothly to 0 at endpoints).
    tremor_amp = min(2.2, max(0.55, dist * 0.004))
    tremor_phase = r.uniform(0.0, 2.0 * math.pi)
    tremor_freq = r.uniform(2.2, 4.2)

    do_overshoot = steps is None and dist >= 140.0 and r.random() < 0.25
    if do_overshoot:
        over_px = r.uniform(2.5, 8.5)
        tx = ex + (dx / dist) * over_px + nx * r.uniform(-2.0, 2.0)
        ty = ey + (dy / dist) * over_px + ny * r.uniform(-2.0, 2.0)
    else:
        tx, ty = ex, ey

    c1x, c1y = sx + (tx - sx) * t1 + nx * dev1, sy + (ty - sy) * t1 + ny * dev1
    c2x, c2y = sx + (tx - sx) * t2 + nx * dev2, sy + (ty - sy) * t2 + ny * dev2

    pts: list[tuple[float, float]] = []
    for i in range(1, n_steps + 1):
        u = i / n_steps
        t = sigma_lognormal_progress(u, skew=skew)
        mt = 1.0 - t
        sway = math.sin(math.pi * u) * math.sin(tremor_phase + u * math.pi * tremor_freq) * tremor_amp
        bx = (mt**3) * sx + 3.0 * (mt**2) * t * c1x + 3.0 * mt * (t**2) * c2x + (t**3) * tx + nx * sway
        by = (mt**3) * sy + 3.0 * (mt**2) * t * c1y + 3.0 * mt * (t**2) * c2y + (t**3) * ty + ny * sway
        pts.append((round(bx, 1), round(by, 1)))

    if do_overshoot:
        pts.append((round((tx + ex) / 2.0, 1), round((ty + ey) / 2.0, 1)))
        pts.append((round(ex, 1), round(ey, 1)))
    else:
        pts[-1] = (round(ex, 1), round(ey, 1))
    return pts


def bezier_drag_path(
    start: tuple[float, float],
    end: tuple[float, float],
    steps: int | None = None,
    *,
    overshoot: bool = True,
    rng: random.Random | None = None,
) -> list[tuple[float, float]]:
    """Generate a human drag trajectory (minimum-jerk, tight rail drift, subtle overshoot & settle)."""
    r = rng or random
    sx, sy = float(start[0]), float(start[1])
    ex, ey = float(end[0]), float(end[1])
    dx, dy = ex - sx, ey - sy
    dist = math.hypot(dx, dy)
    if dist < 1.0:
        return [(round(ex, 1), round(ey, 1))]

    if steps is None:
        min_safe = math.ceil(dist / 20.0)
        n_steps = max(20, min(56, max(min_safe, int(dist / 14.0) + r.randint(10, 16))))
    else:
        n_steps = max(2, min(120, int(steps)))

    nx, ny = -dy / dist, dx / dist
    spread = min(16.0, max(1.8, dist * r.uniform(0.018, 0.055)))
    sign = r.choice((-1.0, 1.0))
    dev1 = sign * r.uniform(spread * 0.25, spread)
    dev2 = sign * r.uniform(spread * 0.15, spread * 0.8)
    do_overshoot = bool(overshoot) and steps is None and dist >= 50.0
    if do_overshoot:
        over_px = r.uniform(2.0, 5.5)
        tx = ex + (dx / dist) * over_px + nx * r.uniform(-1.0, 1.0)
        ty = ey + (dy / dist) * over_px + ny * r.uniform(-1.0, 1.0)
    else:
        tx, ty = ex, ey

    c1x, c1y = sx + (tx - sx) * 0.30 + nx * dev1, sy + (ty - sy) * 0.30 + ny * dev1
    c2x, c2y = sx + (tx - sx) * 0.72 + nx * dev2, sy + (ty - sy) * 0.72 + ny * dev2

    pts: list[tuple[float, float]] = []
    for i in range(1, n_steps + 1):
        u = i / n_steps
        t = sigma_lognormal_progress(u, skew=0.76)
        mt = 1.0 - t
        tremor = math.sin(math.pi * u) * r.uniform(-0.6, 0.6)
        bx = (mt**3) * sx + 3.0 * (mt**2) * t * c1x + 3.0 * mt * (t**2) * c2x + (t**3) * tx + nx * tremor
        by = (mt**3) * sy + 3.0 * (mt**2) * t * c1y + 3.0 * mt * (t**2) * c2y + (t**3) * ty + ny * tremor
        pts.append((round(bx, 1), round(by, 1)))

    if do_overshoot:
        for frac in (0.65, 0.25):
            pts.append((round(ex + (tx - ex) * frac, 1), round(ey + (ty - ey) * frac, 1)))
        pts.append((round(ex, 1), round(ey, 1)))
    else:
        pts[-1] = (round(ex, 1), round(ey, 1))
    return pts


def jitter_point_in_box(
    x: float,
    y: float,
    width: float = 0.0,
    height: float = 0.0,
    ratio: float = 0.25,
    *,
    rng: random.Random | None = None,
) -> tuple[float, float]:
    """Sample a skewed non-center human-like click point strictly within the safe interior of the box."""
    r = rng or random
    cx, cy = float(x), float(y)
    if width > 4.0 and height > 4.0:
        safe_ratio = max(0.05, min(0.4, float(ratio)))
        rx = float(width) * safe_ratio
        ry = float(height) * safe_ratio
        skew_x = r.choice((-1.0, 1.0)) * r.uniform(0.12, 0.42) * rx
        skew_y = r.choice((-1.0, 1.0)) * r.uniform(0.08, 0.34) * ry
        ox = max(-rx, min(rx, skew_x + r.gauss(0.0, rx / 3.0)))
        oy = max(-ry, min(ry, skew_y + r.gauss(0.0, ry / 3.0)))
        return (round(cx + ox, 1), round(cy + oy, 1))
    return (round(cx, 1), round(cy, 1))


def sample_hold_drift_points(
    origin: tuple[float, float],
    hold_ms: int,
    *,
    max_radius_px: float = 1.4,
    rng: random.Random | None = None,
) -> list[tuple[float, float, float]]:
    """Sample organic hand micro-drift `(x, y, wait_seconds)` frames spanning `hold_ms` inside a tight radius."""
    ms = int(hold_ms or 0)
    if ms <= 0:
        return []
    r = rng or random
    ox, oy = float(origin[0]), float(origin[1])
    total_s = ms / 1000.0
    radius = max(0.4, min(3.0, float(max_radius_px)))
    n_steps = max(1, min(120, int(round(total_s / r.uniform(0.082, 0.105)))))

    raw_waits = [r.uniform(0.072, 0.126) for _ in range(n_steps)]
    scale = total_s / max(1e-6, sum(raw_waits))
    waits = [round(w * scale, 4) for w in raw_waits]
    waits[-1] = round(max(0.005, total_s - sum(waits[:-1])), 4)

    cx, cy = ox, oy
    out: list[tuple[float, float, float]] = []
    for wait_s in waits:
        angle = r.uniform(0.0, 2.0 * math.pi)
        step_r = r.uniform(0.25, 0.65)
        nx = cx + math.cos(angle) * step_r
        ny = cy + math.sin(angle) * step_r
        # Keep drift strictly inside circular hand-tremor radius around origin.
        dist_from_origin = math.hypot(nx - ox, ny - oy)
        if dist_from_origin > radius:
            pull = radius / dist_from_origin
            nx = ox + (nx - ox) * pull
            ny = oy + (ny - oy) * pull
        rx, ry = round(nx, 1), round(ny, 1)
        if rx == round(cx, 1) and ry == round(cy, 1):
            rx = round(ox + (0.3 if cx <= ox else -0.3), 1)
        cx, cy = rx, ry
        out.append((cx, cy, wait_s))
    return out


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
    return sample_lognormal_delay(0.052, 0.30, 0.028, 0.115, rng=rng)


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


def sample_key_dwell_seconds(
    ch: str = "",
    *,
    rng: random.Random | None = None,
) -> float:
    """Right-skewed log-normal key-down hold duration in seconds (lands cleanly in human 40-130ms with CDP RTT)."""
    cls = _char_class(ch)
    if cls in {"upper_sym", "punct", "space"}:
        return sample_lognormal_delay(0.036, 0.36, 0.015, 0.105, rng=rng)
    return sample_lognormal_delay(0.031, 0.36, 0.014, 0.092, rng=rng)


def sample_keystroke_delay_seconds(
    ch: str,
    prev_ch: str = "",
    *,
    rng: random.Random | None = None,
) -> float:
    """Content-aware right-skewed log-normal inter-key interval (IKI) with word/repeat/hesitation variance."""
    r = rng or random
    cls = _char_class(ch)
    prev_cls = _char_class(prev_ch)
    if cls == "punct":
        base = sample_lognormal_delay(0.118, 0.50, 0.048, 0.400, rng=r)
    elif cls == "space":
        base = sample_lognormal_delay(0.066, 0.50, 0.022, 0.260, rng=r)
    elif cls in {"upper_sym", "digit"} or (
        prev_cls not in {"none", "space"} and cls != prev_cls
    ):
        base = sample_lognormal_delay(0.086, 0.52, 0.026, 0.320, rng=r)
    else:
        base = sample_lognormal_delay(0.046, 0.54, 0.015, 0.220, rng=r)

    # Natural word-start planning pause right after a space.
    if prev_cls == "space" and cls not in {"none", "space"}:
        base += sample_lognormal_delay(0.040, 0.52, 0.012, 0.180, rng=r)
    # Same-finger repeated-key release/re-press beat.
    elif prev_ch and ch != " " and ch.lower() == prev_ch.lower():
        base += sample_lognormal_delay(0.026, 0.45, 0.008, 0.105, rng=r)

    # Low-probability organic micro-hesitation (~7%).
    if r.random() < 0.07:
        base += sample_lognormal_delay(0.105, 0.45, 0.040, 0.280, rng=r)
    return min(0.55, base)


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


def _evaluate_typing_cadence(rng: random.Random) -> dict[str, Any]:
    import statistics

    sample_text = "Hello World 2026, testing natural cadence! Switch to digits 4829 and symbols @#$. " * 6
    lower_d: list[float] = []
    upper_digit_d: list[float] = []
    punct_d: list[float] = []
    all_d: list[float] = []
    all_dwell: list[float] = []
    all_k2k: list[float] = []
    prev = ""
    for ch in sample_text:
        dw = sample_key_dwell_seconds(ch, rng=rng)
        d = sample_keystroke_delay_seconds(ch, prev, rng=rng)
        all_dwell.append(dw)
        all_d.append(d)
        all_k2k.append(dw + d + 0.018)
        cls = _char_class(ch)
        if cls == "punct":
            punct_d.append(d)
        elif cls in {"upper_sym", "digit"}:
            upper_digit_d.append(d)
        elif cls == "lower" and _char_class(prev) in {"lower", "none"}:
            lower_d.append(d)
        prev = ch

    short_phrase = "hello oone lab test 123"
    short_cvs: list[float] = []
    for _ in range(120):
        k2k_run: list[float] = []
        p_ch = ""
        for ch in short_phrase:
            dw = sample_key_dwell_seconds(ch, rng=rng)
            fl = sample_keystroke_delay_seconds(ch, p_ch, rng=rng)
            k2k_run.append(dw + fl + 0.018)
            p_ch = ch
        m_run = statistics.mean(k2k_run)
        short_cvs.append(statistics.pstdev(k2k_run) / m_run if m_run > 0 else 0.0)

    med_all = statistics.median(all_d)
    mean_all = statistics.mean(all_d)
    med_lower = statistics.median(lower_d)
    med_upper_digit = statistics.median(upper_digit_d)
    med_punct = statistics.median(punct_d)
    k2k_mean = statistics.mean(all_k2k)
    k2k_cv = statistics.pstdev(all_k2k) / k2k_mean if k2k_mean > 0 else 0.0
    short_cv_pass_ratio = sum(1 for c in short_cvs if c >= 0.18) / len(short_cvs)
    return {
        "samples": len(all_d),
        "median_ms": round(med_all * 1000.0, 1),
        "mean_ms": round(mean_all * 1000.0, 1),
        "dwell_mean_ms": round(statistics.mean(all_dwell) * 1000.0, 1),
        "k2k_mean_ms": round(k2k_mean * 1000.0, 1),
        "k2k_cv": round(k2k_cv, 3),
        "short_phrase_k2k_cv_median": round(statistics.median(short_cvs), 3),
        "short_phrase_cv_ge_018_ratio": round(short_cv_pass_ratio, 3),
        "right_skewed_lognormal": mean_all > med_all,
        "lower_median_ms": round(med_lower * 1000.0, 1),
        "upper_or_digit_median_ms": round(med_upper_digit * 1000.0, 1),
        "punct_median_ms": round(med_punct * 1000.0, 1),
        "content_hierarchy_ok": med_punct > med_upper_digit > med_lower,
    }


def evaluate_input_distributions(seed: int = 2026) -> dict[str, Any]:
    """Run deterministic statistical self-test over click scatter, mouse bell-curve, and typing IKI."""
    import statistics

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

    # 3. Content-aware log-normal typing IKI, dwell, and keydown-to-keydown CV
    typing_summary = _evaluate_typing_cadence(rng)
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
        "typing_cadence": typing_summary,
        "hover_dwell": {
            "median_ms": round(statistics.median(hover_samples) * 1000.0, 1),
            "mean_ms": round(statistics.mean(hover_samples) * 1000.0, 1),
        },
    }
