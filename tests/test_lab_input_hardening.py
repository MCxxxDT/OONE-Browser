"""Regression tests for lab benchmark input hardening: pressure/buttons, drag, press-hold, anti-teleport, coalescing, scroll settle, and batch pacing."""

from __future__ import annotations

import math
import random

import pytest

from oone_browser.action_probes import wait_for_scroll_settle
from oone_browser.core.clock import FakeClock
from oone_browser.core.human_input import HumanInput, bezier_drag_path, bezier_mouse_path
from oone_browser.core.transport import RawCdpSession
from oone_browser.errors import ControlBlockedError, ErrorCode
from oone_browser.service import BrowserService

from fake_cdp import FakeCdpBrowser, FakeCdpHub


def _mouse_events(browser: FakeCdpBrowser) -> list[dict]:
    return [
        c["params"]
        for c in browser.received_commands
        if c["method"] == "Input.dispatchMouseEvent"
    ]


async def test_click_dispatches_pressure_buttons_and_pointer_type(
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    fake_clock: FakeClock,
    fake_rng: random.Random,
) -> None:
    async with cdp_hub.make_http_client() as client:
        async with RawCdpSession(
            fake_browser.http_url,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            clock=fake_clock,
        ) as session:
            await session.ensure_single_tab()
            session.cursor_pos = (60.0, 60.0)
            hi = HumanInput(session, fast_mode=True, rng=fake_rng, clock=fake_clock)

            await hi.click(260.0, 180.0, button="left", jitter=False)
            await hi.click(310.0, 200.0, button="right", jitter=False)
            await hi.click(340.0, 220.0, button="middle", jitter=False)

    evs = _mouse_events(fake_browser)
    pressed = [e for e in evs if e.get("type") == "mousePressed"]
    released = [e for e in evs if e.get("type") == "mouseReleased"]
    moved = [e for e in evs if e.get("type") == "mouseMoved"]

    assert len(pressed) == 3
    assert [e["buttons"] for e in pressed] == [1, 2, 4]
    assert all(e["force"] == 0.5 and e["pointerType"] == "mouse" for e in pressed)

    assert len(released) == 3
    assert all(e["buttons"] == 0 and e["force"] == 0.0 and e["pointerType"] == "mouse" for e in released)

    assert len(moved) >= 20
    assert all(e["buttons"] == 0 and e["button"] == "none" and e["pointerType"] == "mouse" for e in moved)


async def test_long_move_eliminates_teleport_uses_bursts_and_handles_same_point(
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    fake_clock: FakeClock,
    fake_rng: random.Random,
) -> None:
    # 1. Pure path check across 950px diagonal: max step must stay comfortably below 70px teleport threshold.
    start, end = (40.0, 50.0), (960.0, 680.0)
    pts = bezier_mouse_path(start, end, rng=fake_rng)
    assert pts[-1] == end
    prev = start
    max_step = 0.0
    for pt in pts:
        max_step = max(max_step, math.hypot(pt[0] - prev[0], pt[1] - prev[1]))
        prev = pt
    assert max_step < 65.0

    # 2. Live HumanInput.move uses multi-point micro-bursts (fewer sleeps than mouseMoved points).
    sleeps: list[float] = []

    async def _rec_sleep(sec: float) -> None:
        sleeps.append(sec)

    async with cdp_hub.make_http_client() as client:
        async with RawCdpSession(
            fake_browser.http_url,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            clock=fake_clock,
        ) as session:
            await session.ensure_single_tab()
            session.cursor_pos = start
            hi = HumanInput(session, fast_mode=False, sleep_fn=_rec_sleep, rng=fake_rng, clock=fake_clock)
            await hi.move(end[0], end[1])

            moved_long = [e for e in _mouse_events(fake_browser) if e.get("type") == "mouseMoved"]
            assert len(moved_long) >= 35
            assert 8 <= len(sleeps) < len(moved_long) * 0.75

            # 3. Same-point move (dist < 1px) still emits fresh 2-point settle approach.
            before_count = len(moved_long)
            await hi.move(end[0], end[1])
            moved_after = [e for e in _mouse_events(fake_browser) if e.get("type") == "mouseMoved"]
            assert len(moved_after) - before_count == 2
            assert (moved_after[-1]["x"], moved_after[-1]["y"]) == end


async def test_wheel_smoothly_approaches_distant_cursor_instead_of_teleporting(
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    fake_clock: FakeClock,
    fake_rng: random.Random,
) -> None:
    async with cdp_hub.make_http_client() as client:
        async with RawCdpSession(
            fake_browser.http_url,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            clock=fake_clock,
        ) as session:
            await session.ensure_single_tab()
            session.cursor_pos = (40.0, 40.0)
            hi = HumanInput(session, fast_mode=True, rng=fake_rng, clock=fake_clock)
            scrolled = await hi.wheel(320.0, x=620.0, y=410.0)
            assert scrolled == 320

    moved = [e for e in _mouse_events(fake_browser) if e.get("type") == "mouseMoved"]
    assert len(moved) >= 15
    prev = (40.0, 40.0)
    for ev in moved:
        step = math.hypot(ev["x"] - prev[0], ev["y"] - prev[1])
        assert step < 65.0
        prev = (ev["x"], ev["y"])


async def test_click_hold_ms_emits_organic_drift_and_releases_safely_on_abort(
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    fake_clock: FakeClock,
    fake_rng: random.Random,
) -> None:
    sleeps: list[float] = []

    async def _rec_sleep(sec: float) -> None:
        sleeps.append(sec)

    async with cdp_hub.make_http_client() as client:
        async with RawCdpSession(
            fake_browser.http_url,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            clock=fake_clock,
        ) as session:
            await session.ensure_single_tab()
            session.cursor_pos = (120.0, 120.0)
            hi = HumanInput(session, fast_mode=False, sleep_fn=_rec_sleep, rng=fake_rng, clock=fake_clock)
            await hi.click(300.0, 250.0, hold_ms=1500, jitter=False)

    evs = _mouse_events(fake_browser)
    press_idx = next(i for i, e in enumerate(evs) if e.get("type") == "mousePressed")
    rel_idx = next(i for i, e in enumerate(evs) if e.get("type") == "mouseReleased")
    held_moves = evs[press_idx + 1 : rel_idx]

    assert len(held_moves) >= 12
    assert all(e["type"] == "mouseMoved" and e["buttons"] == 1 and e["force"] == 0.5 for e in held_moves)
    assert all(math.hypot(e["x"] - 300.0, e["y"] - 250.0) <= 2.0 for e in held_moves)
    assert sum(sleeps) >= 1.5
    assert evs[rel_idx]["buttons"] == 0 and evs[rel_idx]["force"] == 0.0

    # Verify finally releases mouse even when control gate blocks mid-hold!
    fake_browser.received_commands.clear()
    calls = 0

    async def _abort_mid_hold() -> None:
        nonlocal calls
        calls += 1
        if calls >= 4:
            raise ControlBlockedError("user took over", code=ErrorCode.EXECUTION_PAUSED)

    async with cdp_hub.make_http_client() as client:
        async with RawCdpSession(
            fake_browser.http_url,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            clock=fake_clock,
        ) as session:
            await session.ensure_single_tab()
            session.cursor_pos = (299.0, 250.0)
            hi = HumanInput(
                session,
                fast_mode=True,
                rng=fake_rng,
                clock=fake_clock,
                check_control_fn=_abort_mid_hold,
            )
            with pytest.raises(ControlBlockedError):
                await hi.click(300.0, 250.0, hold_ms=1500, jitter=False)

    abort_evs = _mouse_events(fake_browser)
    assert any(e.get("type") == "mousePressed" for e in abort_evs)
    assert abort_evs[-1]["type"] == "mouseReleased"
    assert abort_evs[-1]["buttons"] == 0 and abort_evs[-1]["force"] == 0.0


async def test_drag_service_batch_and_validation_end_to_end(
    isolated_paths,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    fake_clock: FakeClock,
    fake_rng: random.Random,
) -> None:
    drag_pts = bezier_drag_path((100.0, 200.0), (320.0, 200.0), overshoot=True, rng=fake_rng)
    assert len(drag_pts) >= 20
    assert drag_pts[-1] == (320.0, 200.0)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            rng=fake_rng,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(fake_browser.port,),
        )
        try:
            st = await svc.start(attach_only=True, port=fake_browser.port)
            assert st.ok is True
            snap = await svc.snapshot()
            assert snap.ok is True

            # 1. Slider drag via ref + dx
            fake_browser.received_commands.clear()
            dr = await svc.drag(ref="e1", dx=180.0, fast=True)
            assert dr.ok is True
            assert dr.data is not None
            assert dr.data["ref"] == "@e1"
            assert dr.data["frames"] >= 20
            assert abs((dr.data["to_x"] - dr.data["from_x"]) - 180.0) <= 0.2
            assert dr.data["distance_px"] >= 179.5

            evs = _mouse_events(fake_browser)
            press_idx = next(i for i, e in enumerate(evs) if e.get("type") == "mousePressed")
            rel_idx = next(i for i, e in enumerate(evs) if e.get("type") == "mouseReleased")
            drag_moves = evs[press_idx + 1 : rel_idx]
            assert len(drag_moves) >= 20
            assert evs[press_idx]["buttons"] == 1 and evs[press_idx]["force"] == 0.5
            assert all(e["buttons"] == 1 and e["force"] == 0.5 and e["pointerType"] == "mouse" for e in drag_moves)
            assert evs[rel_idx]["buttons"] == 0 and evs[rel_idx]["force"] == 0.0

            # 2. Batch drag + click(hold_ms)
            b_resp = await svc.batch(
                [
                    {"op": "drag", "from_ref": "e1", "dx": 140, "dy": 0, "duration_ms": 600},
                    {"op": "click", "ref": "e1", "hold_ms": 900},
                ],
                fast=True,
            )
            assert b_resp.ok is True
            assert b_resp.data is not None
            assert b_resp.data["completed_steps"] == 2
            assert b_resp.data["results"][0]["op"] == "drag"
            assert b_resp.data["results"][1]["data"]["hold_ms"] == 900

            # 3. Validation errors
            bad1 = await svc.drag(ref="e1", to_ref="e2", dx=50.0, fast=True)
            assert bad1.ok is False and bad1.error is not None and bad1.error.code == ErrorCode.INVALID_ARGS.value
            bad2 = await svc.drag(x=100.0, y=100.0, to_x=200.0, fast=True)
            assert bad2.ok is False and bad2.error is not None and bad2.error.code == ErrorCode.INVALID_ARGS.value
            bad3 = await svc.click(ref="e1", hold_ms=99999, fast=True)
            assert bad3.ok is False and bad3.error is not None and bad3.error.code == ErrorCode.INVALID_ARGS.value
        finally:
            await svc.close()


async def test_batch_auto_pace_avoids_burst_penalty_stacking_while_preserving_stealth(
    isolated_paths,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    fake_clock: FakeClock,
    fake_rng: random.Random,
) -> None:
    recorded_sleeps: list[float] = []

    async def _fake_sleep(sec: float) -> None:
        recorded_sleeps.append(sec)
        fake_clock.advance(sec)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            sleep_fn=_fake_sleep,
            rng=fake_rng,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(fake_browser.port,),
        )
        try:
            assert (await svc.start(attach_only=True, port=fake_browser.port)).ok is True
            steps = [{"op": "key", "key": "Tab", "pace": "auto"} for _ in range(6)]
            res_auto = await svc.batch(steps, fast=False)
            assert res_auto.ok is True
            # 6-step batch with pace="auto" must use crisp inter-step beats (total paced wait < 2.0s, not 20-90s!).
            assert res_auto.meta.paced_wait_seconds > 0.4
            assert res_auto.meta.paced_wait_seconds < 2.0

            # Explicit pace="stealth" in batch still enforces full burst/soft-rest/reading cooldowns.
            stealth_steps = [{"op": "key", "key": "Tab", "pace": "stealth"} for _ in range(4)]
            res_stealth = await svc.batch(stealth_steps, fast=False)
            assert res_stealth.ok is True
            assert res_stealth.meta.paced_wait_seconds > res_auto.meta.paced_wait_seconds * 2.0
        finally:
            await svc.close()


async def test_wait_for_scroll_settle_waits_until_scroll_position_stabilizes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import oone_browser.action_probes as probes_mod

    seq = iter(
        [
            {"probed": True, "window_scroll_y": 100.0, "container_scroll_y": 0.0},
            {"probed": True, "window_scroll_y": 145.0, "container_scroll_y": 0.0},
            {"probed": True, "window_scroll_y": 145.0, "container_scroll_y": 0.0},
        ]
    )

    async def _fake_probe(*_args, **_kwargs):
        return next(seq)

    slept: list[float] = []

    async def _fake_sleep(sec: float) -> None:
        slept.append(sec)

    monkeypatch.setattr(probes_mod, "probe_scroll_state", _fake_probe)
    settled = await wait_for_scroll_settle(None, x=200.0, y=200.0, fast=False, sleep_fn=_fake_sleep)  # type: ignore[arg-type]
    assert settled["window_scroll_y"] == 145.0
    assert slept == [0.04, 0.045]


async def test_send_pipelined_dispatches_bursts_in_order_and_blocks_forbidden_methods(
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from oone_browser.errors import ForbiddenCdpMethodError

    pipelined_sizes: list[int] = []

    async with cdp_hub.make_http_client() as client:
        async with RawCdpSession(
            fake_browser.http_url,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            clock=fake_clock,
        ) as session:
            await session.ensure_single_tab()

            # Forbidden CDP methods must still be physically blocked inside send_pipelined.
            with pytest.raises(ForbiddenCdpMethodError):
                await session.send_pipelined(
                    [("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 1, "y": 1}), ("Runtime.enable", {})],
                    session_id=session.sid,
                )

            orig_pipe = session.send_pipelined

            async def _spy_pipe(calls, **kw):
                pipelined_sizes.append(len(calls))
                return await orig_pipe(calls, **kw)

            monkeypatch.setattr(session, "send_pipelined", _spy_pipe)
            session.cursor_pos = (40.0, 50.0)
            hi = HumanInput(session, fast_mode=True, rng=fake_rng, clock=fake_clock)
            await hi.move(780.0, 460.0)

    assert any(sz >= 2 for sz in pipelined_sizes), f"Expected pipelined bursts >= 2, got {pipelined_sizes}"


async def test_batch_upload_per_step_dialog_policy_and_scroll_to_text(
    isolated_paths,
    tmp_path,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import oone_browser.batch as batch_mod

    sample_file = tmp_path / "sample.txt"
    sample_file.write_text("hello lab", encoding="utf-8")

    orig_handle = FakeCdpBrowser.handle_command

    def _patched_handle(self: FakeCdpBrowser, msg: dict) -> dict:
        method = str(msg.get("method") or "")
        if method == "DOM.getDocument":
            return {"id": msg["id"], "result": {"root": {"nodeId": 1}}}
        if method == "DOM.querySelector":
            return {"id": msg["id"], "result": {"nodeId": 42}}
        if method == "DOM.setFileInputFiles":
            return {"id": msg["id"], "result": {}}
        return orig_handle(self, msg)

    monkeypatch.setattr(FakeCdpBrowser, "handle_command", _patched_handle)

    # Sequence for scroll_to_text: first 2 reads miss target, 3rd read reveals split-span ROW # 173.
    reads = iter(
        [
            {"text": "ROW #100\nROW #101"},
            {"text": "ROW #135\nROW #136"},
            {"text": "ROW # 172\nROW # 173\nROW # 174"},
        ]
    )
    seen_regions: list[object] = []

    async def _fake_read_page_text(*_args, **kwargs):
        seen_regions.append(kwargs.get("region"))
        return next(reads, {"text": "ROW # 173"})

    monkeypatch.setattr(batch_mod, "read_page_text", _fake_read_page_text)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            rng=fake_rng,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(fake_browser.port,),
        )
        try:
            assert (await svc.start(attach_only=True, port=fake_browser.port)).ok is True
            assert (await svc.snapshot()).ok is True

            fake_browser.open_dialog_on_next_click = {"type": "confirm", "message": "Confirm batch?"}
            resp = await svc.batch(
                [
                    {"op": "scroll_to_text", "contains": "ROW #173", "x": 400, "y": 300, "dy": 420, "max_scrolls": 5},
                    {"op": "upload", "file": str(sample_file), "selector": "input[type='file']"},
                    {"op": "click", "ref": "e1", "dialog_policy": "accept"},
                ],
                dialog_policy="dismiss",
                fast=True,
            )
            assert resp.ok is True
            assert resp.data is not None
            assert resp.data["completed_steps"] == 3
            assert resp.data["results"][0]["data"]["found"] is True
            assert resp.data["results"][0]["data"]["scrolls"] == 2
            assert resp.data["results"][1]["data"]["uploaded"] is True
            assert resp.data["results"][1]["data"]["file_names"] == ["sample.txt"]
            assert resp.meta.dialogs_handled
            assert resp.meta.dialogs_handled[0]["policy_applied"] == "accept"

            # Verify scroll_to_text fails cleanly with ASSERTION_FAILED when target never appears.
            async def _always_miss(*_args, **_kwargs):
                return {"text": "unrelated content"}

            monkeypatch.setattr(batch_mod, "read_page_text", _always_miss)
            miss_resp = await svc.batch(
                [{"op": "scroll_to_text", "contains": "NEVER_HERE", "dy": 300, "max_scrolls": 2}],
                fast=True,
            )
            assert miss_resp.ok is False
            assert miss_resp.data is not None
            assert miss_resp.data["nack_reason"] == ErrorCode.ASSERTION_FAILED.value
        finally:
            await svc.close()


