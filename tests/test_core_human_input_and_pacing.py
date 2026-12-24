"""Offline unit tests for core human input trajectories and cross-process natural pacing."""

from __future__ import annotations

import random

import pytest

from oone_browser.core.clock import FakeClock
from oone_browser.core.human_input import (
    HumanInput,
    bezier_mouse_path,
    jitter_point_in_box,
    parse_modifiers,
    segment_text_runs,
)
from oone_browser.core.pacing import (
    advance_pacing_snapshot,
    calculate_reading_delay,
    check_micro_rest,
    compute_burst_throttle_wait,
)
from oone_browser.core.transport import RawCdpSession
from oone_browser.errors import InvalidArgsError
from oone_browser.models import PacingSnapshot

from fake_cdp import FakeCdpBrowser, FakeCdpHub


def test_pure_geometry_text_segmentation_and_modifiers(fake_rng: random.Random) -> None:
    path = bezier_mouse_path((10.0, 20.0), (410.0, 320.0), rng=fake_rng)
    assert len(path) >= 8
    assert path[-1] == (410.0, 320.0)

    for _ in range(30):
        jx, jy = jitter_point_in_box(200.0, 100.0, width=80.0, height=40.0, rng=fake_rng)
        assert 180.0 <= jx <= 220.0
        assert 90.0 <= jy <= 110.0

    runs = segment_text_runs("Hello 世界\n123!")
    assert runs == [
        ("ascii", "Hello "),
        ("ime", "世界"),
        ("newline", "\n"),
        ("ascii", "123!"),
    ]

    assert parse_modifiers("ctrl,shift") == 10
    assert parse_modifiers(["alt", "meta"]) == 5
    with pytest.raises(InvalidArgsError):
        parse_modifiers("superhyper")


async def test_human_input_dispatches_native_events_without_stealing_focus(
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    fake_clock: FakeClock,
    fake_rng: random.Random,
) -> None:
    fake_browser.visibility_state = "hidden"

    async with cdp_hub.make_http_client() as client:
        async with RawCdpSession(
            fake_browser.http_url,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            clock=fake_clock,
        ) as session:
            await session.ensure_single_tab()
            session.cursor_pos = (50.0, 50.0)
            hi = HumanInput(session, fast_mode=True, rng=fake_rng, clock=fake_clock)

            tx, ty = await hi.click(300.0, 220.0, width=60.0, height=30.0)
            assert session.cursor_pos == (tx, ty)

            typed = await hi.type_text("Hi 你好\n", clear_first=True, newline_mode="shift-enter")
            assert typed["chars"] == 6
            assert typed["segments"] >= 4

            scrolled = await hi.wheel_in_box(400.0, 300.0, 200.0, 150.0, 360.0, steps=5)
            assert scrolled == 360

    methods = [c["method"] for c in fake_browser.received_commands]
    # Must never call Target.activateTarget during normal actions (no focus stealing).
    assert "Target.activateTarget" not in methods
    assert "Emulation.setFocusEmulationEnabled" in methods
    assert "Input.dispatchMouseEvent" in methods
    assert "Input.dispatchKeyEvent" in methods
    assert "Input.insertText" in methods

    wheel_sum = sum(
        c["params"]["deltaY"]
        for c in fake_browser.received_commands
        if c["method"] == "Input.dispatchMouseEvent" and c["params"].get("type") == "mouseWheel"
    )
    assert wheel_sum == 360


def test_cross_process_pacing_burst_penalty_and_micro_rest(fake_rng: random.Random) -> None:
    # Plenty of elapsed wall time -> zero redundant short wait.
    wait_idle = compute_burst_throttle_wait(
        now_utc_ts=2000.0,
        last_action_at_utc=1980.0,
        recent_timestamps_utc=[1980.0],
        rng=fake_rng,
    )
    assert wait_idle == 0.0

    # High burst rate in last 15s -> adds natural burst penalty.
    wait_burst = compute_burst_throttle_wait(
        now_utc_ts=2000.0,
        last_action_at_utc=1999.8,
        recent_timestamps_utc=[1995.0, 1997.0, 1999.0, 1999.8],
        rng=fake_rng,
    )
    assert wait_burst > 1.0

    # Every 5 consecutive actions triggers batch micro-rest.
    snap = PacingSnapshot()
    now = 10_000.0
    for i in range(1, 6):
        now += 10.0
        snap, info = advance_pacing_snapshot(snap, now, batch_size=5, fast_mode=False, rng=fake_rng)
        if i < 5:
            assert info["is_micro_rest"] is False
        else:
            assert info["is_micro_rest"] is True
            assert snap.micro_rest_count == 1
            assert 45.0 <= info["next_recommended_cooldown_seconds"] <= 95.0

    # Long idle resets consecutive counter back to 1.
    snap_after_idle, info_idle = advance_pacing_snapshot(snap, now + 400.0, batch_size=5, rng=fake_rng)
    assert snap_after_idle.consecutive_actions == 1
    assert info_idle["is_micro_rest"] is False
    assert check_micro_rest(0) is None
    assert 2.5 <= calculate_reading_delay(200, fast_mode=False, rng=fake_rng) <= 7.0


async def test_focus_emulation_cleanup_uses_bounded_short_timeout(
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    fake_clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded_timeouts: list[tuple[bool, float | None]] = []

    async with cdp_hub.make_http_client() as client:
        async with RawCdpSession(
            fake_browser.http_url,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            clock=fake_clock,
        ) as session:
            await session.ensure_single_tab()
            orig_send = session.send

            async def _spy_send(method: str, params=None, *, session_id=None, timeout=None):
                if method == "Emulation.setFocusEmulationEnabled":
                    recorded_timeouts.append((bool((params or {}).get("enabled")), timeout))
                return await orig_send(method, params, session_id=session_id, timeout=timeout)

            monkeypatch.setattr(session, "send", _spy_send)
            hi = HumanInput(session, fast_mode=True, input_timeout=15.0, clock=fake_clock)
            async with hi.ensure_input_focus():
                pass

    assert recorded_timeouts == [(True, 15.0), (False, 1.5)]
