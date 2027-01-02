"""Native CDP human-paced mouse, keyboard, and wheel input engine."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext, suppress
import math
import os
import random
import sys
from typing import Any, Literal

from ..errors import InvalidArgsError, OoneBrowserError
from .clock import Clock, DEFAULT_CLOCK
from .input_cadence import (
    bezier_drag_path,
    bezier_mouse_path,
    fitts_move_duration_seconds,
    jitter_point_in_box,
    maybe_sample_typo_char,
    mouse_burst_group_size,
    mouse_button_mask,
    sample_hold_drift_points,
    sample_hover_dwell_seconds,
    sample_idle_micro_drift_path,
    sample_key_dwell_seconds,
    sample_keystroke_delay_seconds,
    sample_mouse_burst_delay,
    sample_mouse_step_delay,
)
from .key_maps import parse_modifiers as parse_modifiers, resolve_key_spec, segment_text_runs
from .pacing import gauss_delay
from .transport import RawCdpSession


_IME_PROCESS_CODES: tuple[str, ...] = ("KeyN", "KeyI", "KeyH", "KeyA", "KeyO", "KeyE", "KeyS", "Space")


def _mouse_payload(
    ev_type: str,
    x: float,
    y: float,
    *,
    button: str = "none",
    buttons: int = 0,
    click_count: int | None = None,
    force: float | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": ev_type,
        "x": x,
        "y": y,
        "button": button,
        "buttons": buttons,
        "pointerType": "mouse",
    }
    if click_count is not None:
        payload["clickCount"] = click_count
    if force is not None:
        payload["force"] = force
    return payload


def is_fast_mode(fast_mode: bool | None = None) -> bool:
    """Return True when physical sleep pauses should be skipped (pytest defaults to True)."""
    if fast_mode is not None:
        return bool(fast_mode)
    return bool(os.getenv("IN_PYTEST") or os.getenv("PYTEST_CURRENT_TEST"))


class HumanInput:
    """Async native CDP mouse, keyboard, and wheel driver with non-intrusive focus emulation."""

    def __init__(
        self,
        session: RawCdpSession,
        *,
        fast_mode: bool | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
        clock: Clock | None = None,
        activate_hidden_tab: bool | Callable[[], bool] = False,
        input_timeout: float | None = 15.0,
        check_control_fn: Callable[[], Awaitable[None]] | None = None,
        on_cursor_fn: Callable[[float, float, str], None] | None = None,
    ) -> None:
        if input_timeout is not None and float(input_timeout) <= 0:
            raise ValueError("input_timeout must be positive or None")
        self._session = session
        self._fast_mode = fast_mode
        self._sleep_fn = sleep_fn
        self._rng = rng
        self._clock: Clock = clock or DEFAULT_CLOCK
        self._activate_hidden_tab = activate_hidden_tab
        self._input_timeout: float | None = float(input_timeout) if input_timeout is not None else None
        self._check_control_fn = check_control_fn
        self._on_cursor_fn = on_cursor_fn
        self._focus_scope_depth: int = 0

    def _emit_cursor(self, x: float, y: float, label: str = "") -> None:
        if self._on_cursor_fn is not None:
            with suppress(Exception):
                self._on_cursor_fn(float(x), float(y), label)

    async def _check_control(self) -> None:
        if self._check_control_fn is not None:
            await self._check_control_fn()

    def _should_activate_hidden_tab(self) -> bool:
        if callable(self._activate_hidden_tab):
            return bool(self._activate_hidden_tab())
        return bool(self._activate_hidden_tab)

    async def _pause(self, seconds: float) -> None:
        if not is_fast_mode(self._fast_mode) and seconds > 0:
            await self._sleep_fn(seconds)

    async def _dispatch_input(self, method: str, params: dict[str, Any]) -> None:
        await self._session.send(
            method,
            params,
            session_id=self._session.sid,
            timeout=self._input_timeout,
        )

    async def _dispatch_input_pipelined(self, calls: list[tuple[str, dict[str, Any]]]) -> None:
        if len(calls) == 1:
            await self._dispatch_input(calls[0][0], calls[0][1])
            return
        pipe_fn = getattr(self._session, "send_pipelined", None)
        if callable(pipe_fn):
            await pipe_fn(calls, session_id=self._session.sid, timeout=self._input_timeout)
            return
        for method, params in calls:
            await self._dispatch_input(method, params)

    async def _probe_page_focus_state(self) -> str:
        probe_timeout = min(1.5, self._input_timeout) if self._input_timeout is not None else 1.5
        try:
            raw = await self._session.evaluate_isolated(
                "document.visibilityState + ':' + (document.hasFocus() ? '1' : '0')",
                await_promise=False,
                timeout=probe_timeout,
            )
            return str(raw or "").strip().lower()
        except (OoneBrowserError, OSError, TimeoutError):
            return ""

    @asynccontextmanager
    async def ensure_input_focus(self) -> AsyncIterator[None]:
        """Enable CDP focus emulation only when tab is unfocused/hidden (cuts 2 RTTs on foreground tabs)."""
        if self._focus_scope_depth > 0:
            self._focus_scope_depth += 1
            try:
                yield
            finally:
                self._focus_scope_depth -= 1
            return

        already_active = self._session.is_focus_emulation_active
        emulation_enabled = False
        focus_state = ""
        if not already_active:
            focus_state = await self._probe_page_focus_state()
            if focus_state != "visible:1":
                try:
                    await self._dispatch_input("Emulation.setFocusEmulationEnabled", {"enabled": True})
                    self._session.enter_focus_emulation()
                    emulation_enabled = True
                except (OoneBrowserError, OSError, TimeoutError):
                    pass

        self._focus_scope_depth += 1
        try:
            if self._should_activate_hidden_tab() and self._session.tab_id:
                vis_hidden = focus_state.startswith("hidden:") if focus_state else False
                if not focus_state:
                    vis_hidden = (await self._probe_page_focus_state()).startswith("hidden:")
                if vis_hidden:
                    try:
                        await self._session.activate_tab()
                    except (OoneBrowserError, OSError, TimeoutError):
                        pass
            yield
        finally:
            self._focus_scope_depth = max(0, self._focus_scope_depth - 1)
            if emulation_enabled and self._session.exit_focus_emulation() == 0:
                cleanup_timeout = (
                    min(1.5, self._input_timeout)
                    if self._input_timeout is not None
                    else 1.5
                )
                try:
                    await self._session.send(
                        "Emulation.setFocusEmulationEnabled",
                        {"enabled": False},
                        session_id=self._session.sid,
                        timeout=cleanup_timeout,
                    )
                except (OoneBrowserError, OSError, TimeoutError):
                    pass

    async def _dispatch_mouse_path(
        self,
        pts: list[tuple[float, float]],
        *,
        label: str,
        button: str = "none",
        buttons: int = 0,
        force: float | None = None,
        is_drag: bool = False,
        duration_s: float | None = None,
    ) -> tuple[float, float]:
        """Dispatch a pointer trajectory in natural micro-bursts (enables native Chromium coalescing)."""
        total_pts = max(1, len(pts))
        bursts: list[tuple[list[tuple[float, float]], float]] = []
        idx = 0
        while idx < len(pts):
            progress = (idx + 1) / total_pts
            size = mouse_burst_group_size(progress, total_pts, is_drag=is_drag, rng=self._rng)
            chunk = pts[idx : idx + size]
            idx += len(chunk)
            end_progress = idx / total_pts
            bursts.append((chunk, end_progress))

        custom_deadlines: list[float] | None = None
        if duration_s is not None and duration_s > 0 and bursts:
            r = self._rng or random
            raw_w = [
                (0.86 if p <= 0.18 else (0.72 if p <= 0.48 else 1.32)) * r.uniform(0.75, 1.30)
                for _, p in bursts
            ]
            w_sum = sum(raw_w) or 1.0
            acc = 0.0
            custom_deadlines = []
            for w in raw_w:
                acc += duration_s * (w / w_sum)
                custom_deadlines.append(acc)

        t_start = float(self._clock.monotonic())
        last_x, last_y = pts[-1]
        for b_idx, (chunk, progress) in enumerate(bursts):
            if b_idx % 4 == 0:
                await self._check_control()
            calls = [
                (
                    "Input.dispatchMouseEvent",
                    _mouse_payload("mouseMoved", px, py, button=button, buttons=buttons, force=force),
                )
                for px, py in chunk
            ]
            await self._dispatch_input_pipelined(calls)
            last_x, last_y = chunk[-1]
            self._session.cursor_pos = (last_x, last_y)
            self._emit_cursor(last_x, last_y, label)
            if custom_deadlines is not None:
                elapsed = max(0.0, float(self._clock.monotonic()) - t_start)
                wait_s = custom_deadlines[b_idx] - elapsed
                if wait_s > 0.002:
                    await self._pause(wait_s)
            else:
                wait_s = sample_mouse_burst_delay(progress, len(chunk), is_drag=is_drag, rng=self._rng)
                await self._pause(wait_s)
        return (last_x, last_y)

    async def move(
        self,
        x: float,
        y: float,
        *,
        target_width: float = 40.0,
    ) -> tuple[float, float]:
        """Move cursor along a Fitts-paced curved Bezier trajectory from last persisted cursor position."""
        r = self._rng or random
        cur = self._session.cursor_pos
        if cur is not None:
            start = (float(cur[0]), float(cur[1]))
        else:
            start = (round(r.uniform(120.0, 480.0), 1), round(r.uniform(100.0, 320.0), 1))

        target = (round(float(x), 1), round(float(y), 1))
        dist = math.hypot(target[0] - start[0], target[1] - start[1])
        if dist < 1.0:
            # Emit a subtle 2-point settle approach so fresh progressive frames precede clicks.
            angle = r.uniform(0.0, 2.0 * math.pi)
            nudge = r.uniform(1.2, 2.4)
            pts = [
                (round(max(0.0, target[0] + math.cos(angle) * nudge), 1), round(max(0.0, target[1] + math.sin(angle) * nudge), 1)),
                target,
            ]
            move_dur = None
        else:
            pts = bezier_mouse_path(start, target, rng=self._rng)
            move_dur = fitts_move_duration_seconds(dist, target_width=target_width, rng=self._rng)

        await self._dispatch_mouse_path(
            pts, label="正在移动光标", button="none", buttons=0, is_drag=False, duration_s=move_dur
        )
        self._session.cursor_pos = target
        return target

    async def idle_micro_drift(
        self,
        *,
        enabled: bool = False,
        max_radius_px: float = 6.0,
        steps: int = 3,
    ) -> list[tuple[float, float]]:
        """Optional subtle cursor micro-drift during waits (off by default to avoid interfering with takeover)."""
        if not enabled or self._session.cursor_pos is None:
            return []
        pts = sample_idle_micro_drift_path(
            self._session.cursor_pos,
            max_radius_px=max_radius_px,
            steps=steps,
            rng=self._rng,
        )
        for px, py in pts:
            await self._check_control()
            await self._dispatch_input(
                "Input.dispatchMouseEvent",
                {"type": "mouseMoved", "x": px, "y": py, "button": "none", "buttons": 0, "pointerType": "mouse"},
            )
            self._session.cursor_pos = (px, py)
            await self._pause(sample_mouse_step_delay(0.85, rng=self._rng))
        return pts

    async def _press_hold_and_release(
        self,
        tx: float,
        ty: float,
        *,
        button: str,
        click_count_idx: int,
        hold_ms: int,
    ) -> tuple[float, float]:
        mask = mouse_button_mask(button)
        rel_x, rel_y = tx, ty
        pressed = False
        try:
            await self._dispatch_input(
                "Input.dispatchMouseEvent",
                _mouse_payload("mousePressed", tx, ty, button=button, buttons=mask, click_count=click_count_idx, force=0.5),
            )
            pressed = True
            if hold_ms > 0:
                drift_pts = sample_hold_drift_points((tx, ty), hold_ms, rng=self._rng)
                for d_idx, (px, py, wait_s) in enumerate(drift_pts):
                    if d_idx % 3 == 0:
                        await self._check_control()
                    await self._pause(wait_s)
                    await self._dispatch_input(
                        "Input.dispatchMouseEvent",
                        _mouse_payload("mouseMoved", px, py, button=button, buttons=mask, force=0.5),
                    )
                    rel_x, rel_y = px, py
                    self._session.cursor_pos = (rel_x, rel_y)
                    self._emit_cursor(rel_x, rel_y, "正在长按目标")
            else:
                await self._pause(gauss_delay(0.038, 0.088, rng=self._rng))
            await self._dispatch_input(
                "Input.dispatchMouseEvent",
                _mouse_payload("mouseReleased", rel_x, rel_y, button=button, buttons=0, click_count=click_count_idx, force=0.0),
            )
            pressed = False
        finally:
            if pressed:
                with suppress(OoneBrowserError, OSError, TimeoutError):
                    await self._dispatch_input(
                        "Input.dispatchMouseEvent",
                        _mouse_payload("mouseReleased", rel_x, rel_y, button=button, buttons=0, click_count=click_count_idx, force=0.0),
                    )
        return (rel_x, rel_y)

    async def click(
        self,
        x: float,
        y: float,
        *,
        width: float = 0.0,
        height: float = 0.0,
        button: str = "left",
        click_count: int = 1,
        hold_ms: int = 0,
        jitter: bool = True,
        focus: bool = True,
    ) -> tuple[float, float]:
        """Natural click or press-and-hold: focus -> Bezier move -> hover dwell -> press(+drift) -> release."""
        hold_val = int(hold_ms or 0)
        if hold_val < 0 or hold_val > 15000:
            raise InvalidArgsError("hold_ms must be between 0 and 15000.")
        tx, ty = (
            jitter_point_in_box(x, y, width=width, height=height, rng=self._rng)
            if jitter
            else (round(float(x), 1), round(float(y), 1))
        )
        total_clicks = max(1, int(click_count))
        eff_w = min(width, height) if (width > 4.0 and height > 4.0) else max(width, height, 40.0)
        ctx = self.ensure_input_focus() if focus else nullcontext()
        async with ctx:
            await self.move(tx, ty, target_width=eff_w)
            self._emit_cursor(tx, ty, "正在长按目标" if hold_val > 0 else "正在点击目标")
            await self._pause(sample_hover_dwell_seconds(rng=self._rng))
            for idx in range(1, total_clicks + 1):
                eff_hold = hold_val if idx == total_clicks else 0
                tx, ty = await self._press_hold_and_release(
                    tx, ty, button=button, click_count_idx=idx, hold_ms=eff_hold
                )
                if idx < total_clicks:
                    await self._pause(gauss_delay(0.035, 0.08, rng=self._rng))
        return (tx, ty)

    async def drag(
        self,
        from_x: float,
        from_y: float,
        to_x: float,
        to_y: float,
        *,
        from_width: float = 0.0,
        from_height: float = 0.0,
        to_width: float = 0.0,
        to_height: float = 0.0,
        button: str = "left",
        steps: int | None = None,
        duration_ms: int | None = None,
        hold_before_ms: int = 0,
        settle_ms: int = 0,
        jitter: bool = True,
        overshoot: bool = True,
        preserve_delta: bool = False,
        focus: bool = True,
    ) -> dict[str, Any]:
        """Natural drag: move to source -> press (buttons+force) -> Bezier drag -> settle -> release."""
        if duration_ms is not None and (int(duration_ms) < 50 or int(duration_ms) > 15000):
            raise InvalidArgsError("duration_ms must be between 50 and 15000.")
        if steps is not None and (int(steps) < 2 or int(steps) > 120):
            raise InvalidArgsError("steps must be between 2 and 120.")
        if int(hold_before_ms or 0) < 0 or int(hold_before_ms or 0) > 5000:
            raise InvalidArgsError("hold_before_ms must be between 0 and 5000.")
        if int(settle_ms or 0) < 0 or int(settle_ms or 0) > 5000:
            raise InvalidArgsError("settle_ms must be between 0 and 5000.")
        sx, sy = (
            jitter_point_in_box(from_x, from_y, width=from_width, height=from_height, rng=self._rng)
            if jitter
            else (round(float(from_x), 1), round(float(from_y), 1))
        )
        if preserve_delta:
            ex = max(1.0, round(sx + (float(to_x) - float(from_x)), 1))
            ey = max(1.0, round(sy + (float(to_y) - float(from_y)), 1))
        else:
            ex, ey = (
                jitter_point_in_box(to_x, to_y, width=to_width, height=to_height, rng=self._rng)
                if (jitter and to_width > 4.0 and to_height > 4.0)
                else (round(float(to_x), 1), round(float(to_y), 1))
            )
        mask = mouse_button_mask(button)
        pts = bezier_drag_path((sx, sy), (ex, ey), steps=steps, overshoot=overshoot, rng=self._rng)
        duration_s = (float(duration_ms) / 1000.0) if duration_ms is not None else None
        pre_hold_s = (float(hold_before_ms) / 1000.0) if int(hold_before_ms or 0) > 0 else gauss_delay(0.045, 0.095, rng=self._rng)
        settle_s = (float(settle_ms) / 1000.0) if int(settle_ms or 0) > 0 else gauss_delay(0.045, 0.105, rng=self._rng)
        cur_x, cur_y = sx, sy
        pressed = False

        ctx = self.ensure_input_focus() if focus else nullcontext()
        async with ctx:
            await self.move(sx, sy)
            self._emit_cursor(sx, sy, "正在拖拽目标")
            await self._pause(sample_hover_dwell_seconds(rng=self._rng))
            try:
                await self._dispatch_input(
                    "Input.dispatchMouseEvent",
                    _mouse_payload("mousePressed", sx, sy, button=button, buttons=mask, click_count=1, force=0.5),
                )
                pressed = True
                await self._pause(pre_hold_s)
                cur_x, cur_y = await self._dispatch_mouse_path(
                    pts,
                    label="正在拖拽目标",
                    button=button,
                    buttons=mask,
                    force=0.5,
                    is_drag=True,
                    duration_s=duration_s,
                )
                if int(settle_ms or 0) > 0:
                    await self._pause(settle_s * 0.5)
                    await self._dispatch_input(
                        "Input.dispatchMouseEvent",
                        _mouse_payload("mouseMoved", cur_x, cur_y, button=button, buttons=mask, force=0.5),
                    )
                    await self._pause(settle_s * 0.5)
                else:
                    await self._pause(settle_s)
                await self._dispatch_input(
                    "Input.dispatchMouseEvent",
                    _mouse_payload("mouseReleased", cur_x, cur_y, button=button, buttons=0, click_count=1, force=0.0),
                )
                pressed = False
            finally:
                if pressed:
                    with suppress(OoneBrowserError, OSError, TimeoutError):
                        await self._dispatch_input(
                            "Input.dispatchMouseEvent",
                            _mouse_payload("mouseReleased", cur_x, cur_y, button=button, buttons=0, click_count=1, force=0.0),
                        )

        return {
            "from_x": sx,
            "from_y": sy,
            "to_x": cur_x,
            "to_y": cur_y,
            "frames": len(pts),
            "distance_px": round(math.hypot(cur_x - sx, cur_y - sy), 1),
            "button": button,
        }

    async def press_key(
        self,
        key: str,
        *,
        modifiers: int = 0,
        focus: bool = True,
    ) -> None:
        """Dispatch a native key sequence (`rawKeyDown` -> optional `char` -> `keyUp`)."""
        key_name, code, vk, key_text, auto_shift = resolve_key_spec(key)
        eff_mod = int(modifiers) | (8 if auto_shift else 0)
        is_shortcut = bool(eff_mod & 2 or eff_mod & 4)

        ctx = self.ensure_input_focus() if focus else nullcontext()
        async with ctx:
            down_params: dict[str, Any] = {
                "type": "rawKeyDown",
                "key": key_name,
                "code": code,
                "windowsVirtualKeyCode": vk,
                "nativeVirtualKeyCode": vk,
            }
            if eff_mod:
                down_params["modifiers"] = eff_mod
            await self._dispatch_input("Input.dispatchKeyEvent", down_params)

            if key_text and not is_shortcut:
                char_params: dict[str, Any] = {
                    "type": "char",
                    "text": key_text,
                    "unmodifiedText": key_text,
                    "key": key_name,
                    "code": code,
                    "windowsVirtualKeyCode": vk,
                    "nativeVirtualKeyCode": vk,
                }
                if eff_mod:
                    char_params["modifiers"] = eff_mod
                await self._dispatch_input("Input.dispatchKeyEvent", char_params)

            await self._pause(sample_key_dwell_seconds(key_text or key, rng=self._rng))

            up_params: dict[str, Any] = {
                "type": "keyUp",
                "key": key_name,
                "code": code,
                "windowsVirtualKeyCode": vk,
                "nativeVirtualKeyCode": vk,
            }
            if eff_mod:
                up_params["modifiers"] = eff_mod
            await self._dispatch_input("Input.dispatchKeyEvent", up_params)

    async def select_all_and_clear(self) -> None:
        """Select all (`Ctrl+A` / `Meta+A`) and press Backspace inside the focused input."""
        mod = 4 if sys.platform == "darwin" else 2
        await self.press_key("a", modifiers=mod, focus=False)
        await self._pause(gauss_delay(0.03, 0.08, rng=self._rng))
        await self.press_key("Backspace", focus=False)

    async def _type_ascii_run(
        self,
        run: str,
        *,
        rng: Any,
        chars_since_breath: int,
        next_breath_at: int,
        typo_rate: float = 0.0,
    ) -> tuple[int, int, int]:
        segs = 0
        prev_ch = ""
        for ch in run:
            await self._check_control()
            typo_ch = maybe_sample_typo_char(ch, typo_rate=typo_rate, rng=self._rng)
            if typo_ch is not None:
                await self.press_key(typo_ch, focus=False)
                await self._pause(sample_keystroke_delay_seconds(typo_ch, prev_ch, rng=self._rng))
                await self.press_key("Backspace", focus=False)
                await self._pause(sample_keystroke_delay_seconds(" ", typo_ch, rng=self._rng))
            await self.press_key(ch, focus=False)
            await self._pause(sample_keystroke_delay_seconds(ch, prev_ch, rng=self._rng))
            prev_ch = ch
            segs += 1
            chars_since_breath += 1
            if chars_since_breath >= next_breath_at:
                await self._pause(gauss_delay(0.22, 0.55, rng=self._rng))
                chars_since_breath = 0
                next_breath_at = rng.randint(75, 115)
        return segs, chars_since_breath, next_breath_at

    async def _type_ime_run(
        self,
        run: str,
        *,
        rng: Any,
        chars_since_breath: int,
        next_breath_at: int,
    ) -> tuple[int, int, int]:
        segs = 0
        idx = 0
        fast_long_chunk = is_fast_mode(self._fast_mode) and len(run) > 24
        while idx < len(run):
            await self._check_control()
            step = min(len(run) - idx, 24 if fast_long_chunk else rng.randint(2, 5))
            code = rng.choice(_IME_PROCESS_CODES)
            # Pair every IME chunk with trusted Process(vk=229) keyDown/keyUp so no direct insert occurs without keydown.
            ime_key = {
                "key": "Process",
                "code": code,
                "windowsVirtualKeyCode": 229,
                "nativeVirtualKeyCode": 229,
            }
            await self._dispatch_input("Input.dispatchKeyEvent", {"type": "rawKeyDown", **ime_key})
            await self._dispatch_input("Input.insertText", {"text": run[idx : idx + step]})
            await self._pause(sample_key_dwell_seconds(" ", rng=self._rng))
            await self._dispatch_input("Input.dispatchKeyEvent", {"type": "keyUp", **ime_key})
            idx += step
            segs += 1
            chars_since_breath += step
            await self._pause(gauss_delay(0.036, 0.088, rng=self._rng))
            if idx < len(run) and chars_since_breath >= next_breath_at:
                await self._pause(gauss_delay(0.22, 0.58, rng=self._rng))
                chars_since_breath = 0
                next_breath_at = rng.randint(75, 115)
            elif idx < len(run) and rng.random() < 0.05:
                await self._pause(gauss_delay(0.12, 0.28, rng=self._rng))
        return segs, chars_since_breath, next_breath_at

    async def type_text(
        self,
        text: str,
        *,
        clear_first: bool = False,
        newline_mode: Literal["shift-enter", "enter"] = "shift-enter",
        focus: bool = True,
        typo_rate: float = 0.0,
    ) -> dict[str, Any]:
        """Type mixed ASCII/CJK text naturally (ASCII via key events, CJK via Input.insertText)."""
        r = self._rng or random
        content = str(text or "")
        seg_count = 0
        chars_since_breath = 0
        next_breath_at = r.randint(75, 115)
        ctx = self.ensure_input_focus() if focus else nullcontext()
        async with ctx:
            if self._session.cursor_pos is not None:
                self._emit_cursor(self._session.cursor_pos[0], self._session.cursor_pos[1], "正在输入文本")
            if clear_first:
                await self._check_control()
                await self.select_all_and_clear()
                await self._pause(gauss_delay(0.025, 0.06, rng=self._rng))

            prev_kind: str | None = None
            for kind, run in segment_text_runs(content):
                await self._check_control()
                # Subtle natural hesitation when switching between ASCII and CJK/IME runs.
                if prev_kind is not None and prev_kind != kind:
                    await self._pause(gauss_delay(0.035, 0.095, rng=self._rng))
                prev_kind = kind
                if kind == "newline":
                    mod = 8 if newline_mode == "shift-enter" else 0
                    await self.press_key("Enter", modifiers=mod, focus=False)
                    await self._pause(gauss_delay(0.04, 0.11, rng=self._rng))
                    seg_count += 1
                    chars_since_breath += 1
                elif kind == "ascii":
                    segs, chars_since_breath, next_breath_at = await self._type_ascii_run(
                        run,
                        rng=r,
                        chars_since_breath=chars_since_breath,
                        next_breath_at=next_breath_at,
                        typo_rate=typo_rate,
                    )
                    seg_count += segs
                else:
                    segs, chars_since_breath, next_breath_at = await self._type_ime_run(
                        run, rng=r, chars_since_breath=chars_since_breath, next_breath_at=next_breath_at
                    )
                    seg_count += segs

        return {"ok": True, "chars": len(content), "segments": seg_count}

    async def wheel(
        self,
        delta_y: float,
        *,
        x: float | None = None,
        y: float | None = None,
        steps: int | None = None,
        focus: bool = True,
    ) -> int:
        """Dispatch sinusoidal-weighted wheel chunks summing strictly to `delta_y`."""
        r = self._rng or random
        total_dy = int(round(delta_y))
        if total_dy == 0:
            return 0

        cur = self._session.cursor_pos
        if x is not None and y is not None:
            wx, wy = round(float(x), 1), round(float(y), 1)
        elif cur is not None and float(cur[1]) >= 85.0:
            wx, wy = round(float(cur[0]), 1), round(float(cur[1]), 1)
        else:
            wx = round(r.uniform(420.0, 740.0), 1)
            wy = round(r.uniform(280.0, 480.0), 1)

        n_steps = max(2, int(steps)) if steps is not None else r.randint(3, 5)
        raw_weights = [
            math.sin(math.pi * (i + 0.5) / n_steps) * r.uniform(0.85, 1.15)
            for i in range(n_steps)
        ]
        w_sum = sum(raw_weights) or float(n_steps)
        chunks = [int(round(total_dy * (w / w_sum))) for w in raw_weights]
        chunks[-1] += total_dy - sum(chunks)

        ctx = self.ensure_input_focus() if focus else nullcontext()
        async with ctx:
            dist_to_wheel = math.hypot(wx - float(cur[0]), wy - float(cur[1])) if cur is not None else 999.0
            if dist_to_wheel > 18.0:
                await self.move(wx, wy, target_width=240.0)
            elif dist_to_wheel > 2.0:
                await self._dispatch_input(
                    "Input.dispatchMouseEvent",
                    {"type": "mouseMoved", "x": wx, "y": wy, "button": "none", "buttons": 0, "pointerType": "mouse"},
                )
                self._session.cursor_pos = (wx, wy)
            self._emit_cursor(wx, wy, "正在滚动页面")
            for step_dy in chunks:
                if step_dy == 0:
                    continue
                await self._check_control()
                await self._dispatch_input(
                    "Input.dispatchMouseEvent",
                    {
                        "type": "mouseWheel",
                        "x": wx,
                        "y": wy,
                        "deltaX": 0,
                        "deltaY": step_dy,
                    },
                )
                await self._pause(gauss_delay(0.016, 0.042, rng=self._rng))
        return total_dy

    async def wheel_in_box(
        self,
        x: float,
        y: float,
        width: float,
        height: float,
        delta_y: float,
        *,
        steps: int | None = None,
        jitter: bool = True,
        move_cursor: bool = True,
        focus: bool = True,
    ) -> int:
        """Move into a scrollable area and dispatch natural wheel scrolling inside one focus block."""
        tx, ty = (
            jitter_point_in_box(x, y, width=width, height=height, rng=self._rng)
            if jitter
            else (round(float(x), 1), round(float(y), 1))
        )
        ctx = self.ensure_input_focus() if focus else nullcontext()
        async with ctx:
            if move_cursor:
                await self.move(tx, ty, target_width=max(width, height, 240.0))
            return await self.wheel(
                delta_y,
                x=tx,
                y=ty,
                steps=steps,
                focus=False,
            )
