"""Natural human-paced timing primitives: Gaussian delays, reading time, cooldowns, and burst throttling."""

from __future__ import annotations

from collections.abc import Sequence
import random
from typing import Any

from ..models import PacingSnapshot


def gauss_delay(
    lo: float,
    hi: float,
    *,
    rng: random.Random | None = None,
) -> float:
    """Truncated Gaussian delay centered on [lo, hi] with sigma = (hi - lo) / 6."""
    if hi <= lo:
        return lo
    r = rng or random
    return max(lo, min(hi, r.gauss((lo + hi) / 2.0, (hi - lo) / 6.0)))


def calculate_reading_delay(
    char_count: int = 0,
    *,
    fast_mode: bool = False,
    rng: random.Random | None = None,
) -> float:
    """Adaptive natural reading pause (2.5s ~ 7.0s) scaled by content length."""
    r = rng or random
    if fast_mode:
        return round(r.uniform(0.005, 0.02), 4)
    n = max(0, int(char_count))
    base = 2.5 + min(3.5, (n / 400.0) * 1.6)
    delay = base + r.gauss(0.0, 0.45)
    return round(max(2.5, min(7.0, delay)), 2)


def calculate_action_jitter(
    mean_s: float = 24.0,
    min_s: float = 12.0,
    max_s: float = 42.0,
    *,
    fast_mode: bool = False,
    rng: random.Random | None = None,
) -> float:
    """Gamma-distributed inter-task cooldown (12s ~ 42s, shape=5.0)."""
    r = rng or random
    if fast_mode:
        return round(r.uniform(0.01, 0.05), 4)
    shape = 5.0
    scale = max(0.5, (mean_s - min_s) / shape)
    raw = min_s + r.gammavariate(shape, scale)
    return round(max(min_s, min(max_s, raw)), 2)


def check_micro_rest(
    consecutive_count: int,
    *,
    batch_size: int = 5,
    min_rest: float = 45.0,
    max_rest: float = 95.0,
    fast_mode: bool = False,
    rng: random.Random | None = None,
) -> float | None:
    """Return a periodic natural micro-rest every `batch_size` consecutive actions, else None."""
    if consecutive_count <= 0 or consecutive_count % max(1, int(batch_size)) != 0:
        return None
    if fast_mode:
        return 0.05
    return round(gauss_delay(min_rest, max_rest, rng=rng), 2)


def compute_burst_throttle_wait(
    now_utc_ts: float,
    last_action_at_utc: float,
    recent_timestamps_utc: Sequence[float],
    *,
    delay_range: tuple[float, float] = (0.8, 2.2),
    fast_mode: bool = False,
    rng: random.Random | None = None,
) -> float:
    """Compute cross-process short natural throttle respecting elapsed time since last CLI call."""
    if fast_mode:
        return 0.0
    r = rng or random
    now = float(now_utc_ts)
    last = float(last_action_at_utc)
    if last <= 0.0 or now < last:
        elapsed = 999.0 if last <= 0.0 else 0.0
    else:
        elapsed = now - last

    lo, hi = float(delay_range[0]), float(delay_range[1])
    mean = (lo + hi) / 2.0
    std = max(0.01, (hi - lo) / 4.0)
    target_delay = max(lo * 0.5, r.gauss(mean, std))
    base_sleep = max(0.0, target_delay - elapsed) if elapsed < target_delay else 0.0

    # 5% probability of brief natural hesitation (+1.5s ~ 3.5s) only when acting in quick succession.
    if elapsed < 10.0 and r.random() < 0.05:
        base_sleep += r.uniform(1.5, 3.5)

    r_15s = sum(1 for ts in recent_timestamps_utc if 0.0 <= (now - float(ts)) <= 15.0)
    r_45s = sum(1 for ts in recent_timestamps_utc if 0.0 <= (now - float(ts)) <= 45.0)
    burst_penalty = 0.0
    if r_45s >= 6:
        burst_penalty = r.uniform(3.0, 6.0)
    elif r_15s >= 3:
        burst_penalty = r.uniform(1.0, 2.5)

    return round(max(0.0, base_sleep + burst_penalty), 3)


def compute_soft_enforced_rest(
    consecutive_actions: int,
    last_action_at_utc: float,
    now_utc_ts: float,
    *,
    every_n_actions: int = 10,
    min_rest: float = 3.0,
    max_rest: float = 6.5,
    fast_mode: bool = False,
    rng: random.Random | None = None,
) -> float:
    """Enforce a gentle breather every `every_n_actions` nonstop actions when caller skipped cooldown."""
    if fast_mode or consecutive_actions <= 0:
        return 0.0
    if consecutive_actions % max(1, int(every_n_actions)) != 0:
        return 0.0
    elapsed = (
        max(0.0, float(now_utc_ts) - float(last_action_at_utc))
        if last_action_at_utc > 0.0
        else 999.0
    )
    if elapsed >= 8.0:
        return 0.0
    return round(gauss_delay(min_rest, max_rest, rng=rng), 3)


def advance_pacing_snapshot(
    snapshot: PacingSnapshot,
    now_utc_ts: float,
    *,
    batch_size: int = 5,
    idle_reset_seconds: float = 300.0,
    fast_mode: bool = False,
    rng: random.Random | None = None,
) -> tuple[PacingSnapshot, dict[str, Any]]:
    """Advance persisted pacing counters after an action and compute next recommended cooldown."""
    now = float(now_utc_ts)
    prev_last = float(snapshot.last_action_at_utc)
    if prev_last > 0.0 and (now - prev_last) >= float(idle_reset_seconds):
        consecutive = 1
    else:
        consecutive = int(snapshot.consecutive_actions) + 1

    total = int(snapshot.total_actions) + 1
    rest_time = check_micro_rest(
        consecutive,
        batch_size=batch_size,
        fast_mode=fast_mode,
        rng=rng,
    )
    is_micro_rest = rest_time is not None
    micro_rest_count = int(snapshot.micro_rest_count) + (1 if is_micro_rest else 0)
    if is_micro_rest:
        recommended = float(rest_time)
        wait_type = f"micro_rest_batch_{max(1, int(batch_size))}"
    else:
        recommended = calculate_action_jitter(fast_mode=fast_mode, rng=rng)
        wait_type = "natural_cooldown"

    recent = [float(ts) for ts in snapshot.recent_action_timestamps if 0.0 <= (now - float(ts)) <= 120.0]
    recent.append(now)
    if len(recent) > 12:
        recent = recent[-12:]

    updated = PacingSnapshot(
        consecutive_actions=consecutive,
        total_actions=total,
        micro_rest_count=micro_rest_count,
        last_action_at_utc=now,
        recent_action_timestamps=recent,
        next_recommended_cooldown_seconds=recommended,
    )
    info = {
        "consecutive_actions": consecutive,
        "total_actions": total,
        "is_micro_rest": is_micro_rest,
        "wait_type": wait_type,
        "next_recommended_cooldown_seconds": recommended,
    }
    return updated, info
