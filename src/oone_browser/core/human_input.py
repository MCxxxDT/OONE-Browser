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
    maybe_sample_typo_char,
    minimum_jerk_progress,
    sample_hover_dwell_seconds,
    sample_idle_micro_drift_path,
    sample_keystroke_delay_seconds,
    sample_mouse_step_delay,
)
from .pacing import gauss_delay
from .transport import RawCdpSession

_SPECIAL_KEYS: dict[str, tuple[str, int, str]] = {
    "Enter": ("Enter", 13, "\r"),
    "Backspace": ("Backspace", 8, ""),
    "Escape": ("Escape", 27, ""),
    "Tab": ("Tab", 9, "\t"),
    "Delete": ("Delete", 46, ""),
    "ArrowUp": ("ArrowUp", 38, ""),
    "ArrowDown": ("ArrowDown", 40, ""),
    "ArrowLeft": ("ArrowLeft", 37, ""),
    "ArrowRight": ("ArrowRight", 39, ""),
    "Home": ("Home", 36, ""),
    "End": ("End", 35, ""),
    "PageUp": ("PageUp", 33, ""),
    "PageDown": ("PageDown", 34, ""),
    "Space": ("Space", 32, " "),
}
_SPECIAL_KEYS_LOWER: dict[str, str] = {k.lower(): k for k in _SPECIAL_KEYS}

_PUNCT_KEYS: dict[str, tuple[str, int]] = {
    " ": ("Space", 32),
    "-": ("Minus", 189),
    "=": ("Equal", 187),
    "[": ("BracketLeft", 219),
    "]": ("BracketRight", 221),
    "\\": ("Backslash", 220),
    ";": ("Semicolon", 186),
    "'": ("Quote", 222),
    ",": ("Comma", 188),
    ".": ("Period", 190),
    "/": ("Slash", 191),
    "`": ("Backquote", 192),
}

_SHIFT_SYMBOLS: dict[str, tuple[str, int]] = {
    "!": ("Digit1", 49),
    "@": ("Digit2", 50),
    "#": ("Digit3", 51),
    "$": ("Digit4", 52),
    "%": ("Digit5", 53),
    "^": ("Digit6", 54),
    "&": ("Digit7", 55),
    "*": ("Digit8", 56),
    "(": ("Digit9", 57),
    ")": ("Digit0", 48),
    "_": ("Minus", 189),
    "+": ("Equal", 187),
    "{": ("BracketLeft", 219),
    "}": ("BracketRight", 221),
    "|": ("Backslash", 220),
    ":": ("Semicolon", 186),
    '"': ("Quote", 222),
    "<": ("Comma", 188),
    ">": ("Period", 190),
    "?": ("Slash", 191),
    "~": ("Backquote", 192),
}

_MODIFIER_BITS: dict[str, int] = {
    "alt": 1,
    "ctrl": 2,
    "control": 2,
    "meta": 4,
    "cmd": 4,
    "command": 4,
    "shift": 8,
}


def parse_modifiers(raw: str | list[str] | None) -> int:
    """Convert modifier names (e.g. 'ctrl,shift' or ['ControlOrMeta']) to CDP bitmask."""
    if not raw:
        return 0
    tokens = [t.strip().lower() for t in (raw.split(",") if isinstance(raw, str) else raw) if t and t.strip()]
    mask = 0
    for tok in tokens:
        if tok == "controlormeta":
            mask |= 4 if sys.platform == "darwin" else 2
            continue
        bit = _MODIFIER_BITS.get(tok)
        if bit is None:
            raise InvalidArgsError(f"Unsupported key modifier: {tok!r}")
        mask |= bit
    return mask


def is_fast_mode(fast_mode: bool | None = None) -> bool:
    """Return True when physical sleep pauses should be skipped (pytest defaults to True)."""
    if fast_mode is not None:
        return bool(fast_mode)
    return bool(os.getenv("IN_PYTEST") or os.getenv("PYTEST_CURRENT_TEST"))


def resolve_key_spec(key: str) -> tuple[str, str, int, str, bool]:
    """Resolve a key name or single character to `(key, code, vk, text, auto_shift)`."""
    canonical = key if key in _SPECIAL_KEYS else _SPECIAL_KEYS_LOWER.get(key.lower())
    if canonical is not None:
        code, vk, txt = _SPECIAL_KEYS[canonical]
        key_name = " " if canonical == "Space" else canonical
        return key_name, code, vk, txt, False
    if len(key) == 1:
        if "a" <= key <= "z":
            up = key.upper()
            return key, f"Key{up}", ord(up), key, False
        if "A" <= key <= "Z":
            return key, f"Key{key}", ord(key), key, True
        if "0" <= key <= "9":
            return key, f"Digit{key}", ord(key), key, False
        if key in _PUNCT_KEYS:
            code, vk = _PUNCT_KEYS[key]
            return key, code, vk, key, False
        if key in _SHIFT_SYMBOLS:
            code, vk = _SHIFT_SYMBOLS[key]
            return key, code, vk, key, True
    return key, key, ord(key[0].upper()) if key else 0, key if len(key) == 1 else "", False


def segment_text_runs(text: str) -> list[tuple[str, str]]:
    """Split text into `newline` / `ascii` / `ime` segments matching natural typing."""
    runs: list[tuple[str, str]] = []
    kind: str | None = None
    buf: list[str] = []

    def _flush() -> None:
        if kind is not None and buf:
            runs.append((kind, "".join(buf)))
            buf.clear()

    for ch in text:
        if ch == "\n":
            _flush()
            kind = None
            runs.append(("newline", "\n"))
        elif 0x20 <= ord(ch) <= 0x7E:
            if kind != "ascii":
                _flush()
                kind = "ascii"
            buf.append(ch)
        else:
            if kind != "ime":
                _flush()
                kind = "ime"
            buf.append(ch)
    _flush()
    return runs


def bezier_mouse_path(
    start: tuple[float, float],
    end: tuple[float, float],
    steps: int | None = None,
    *,
    rng: random.Random | None = None,
) -> list[tuple[float, float]]:
    """Generate a high-entropy smooth cubic Bezier mouse path (varied arc + occasional subtle overshoot) ending strictly at `end`."""
    r = rng or random
    sx, sy = float(start[0]), float(start[1])
    ex, ey = float(end[0]), float(end[1])
    dx, dy = ex - sx, ey - sy
    dist = math.hypot(dx, dy)
    if dist < 1.0:
        return [(round(ex, 1), round(ey, 1))]

    n_steps = max(6, min(16, int(dist / 60.0) + r.randint(5, 8))) if steps is None else max(2, int(steps))
    nx, ny = -dy / dist, dx / dist
    spread = min(84.0, max(6.0, dist * r.uniform(0.10, 0.20)))
    # Randomly choose single-arc vs asymmetric S-curve so trajectories never share one signature shape.
    sign1 = r.choice((-1.0, 1.0))
    sign2 = sign1 if r.random() < 0.6 else -sign1
    dev1 = sign1 * r.uniform(spread * 0.25, spread)
    dev2 = sign2 * r.uniform(spread * 0.15, spread * 0.85)
    t1 = r.uniform(0.18, 0.44)
    t2 = r.uniform(0.56, 0.84)

    # For longer natural moves (unconstrained steps), occasionally overshoot slightly then micro-correct back onto target.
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
        t = minimum_jerk_progress(u)
        mt = 1.0 - t
        bx = (mt**3) * sx + 3.0 * (mt**2) * t * c1x + 3.0 * mt * (t**2) * c2x + (t**3) * tx
        by = (mt**3) * sy + 3.0 * (mt**2) * t * c1y + 3.0 * mt * (t**2) * c2y + (t**3) * ty
        pts.append((round(bx, 1), round(by, 1)))

    if do_overshoot:
        mid_x = round((tx + ex) / 2.0, 1)
        mid_y = round((ty + ey) / 2.0, 1)
        pts.append((mid_x, mid_y))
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
        # Asymmetric Beta-like off-center bias avoids robotic clustering dead-center on buttons.
        skew_x = r.choice((-1.0, 1.0)) * r.uniform(0.12, 0.42) * rx
        skew_y = r.choice((-1.0, 1.0)) * r.uniform(0.08, 0.34) * ry
        ox = max(-rx, min(rx, skew_x + r.gauss(0.0, rx / 3.0)))
        oy = max(-ry, min(ry, skew_y + r.gauss(0.0, ry / 3.0)))
        return (round(cx + ox, 1), round(cy + oy, 1))
    return (round(cx, 1), round(cy, 1))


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

    async def move(self, x: float, y: float) -> tuple[float, float]:
        """Move cursor along a cubic Bezier curve from the last persisted cursor position."""
        r = self._rng or random
        cur = self._session.cursor_pos
        if cur is not None:
            start = (float(cur[0]), float(cur[1]))
        else:
            start = (round(r.uniform(120.0, 480.0), 1), round(r.uniform(100.0, 320.0), 1))

        target = (round(float(x), 1), round(float(y), 1))
        pts = bezier_mouse_path(start, target, rng=self._rng)
        total_pts = max(1, len(pts))
        for idx, (px, py) in enumerate(pts):
            if idx % 5 == 0:
                await self._check_control()
            self._emit_cursor(px, py, "正在移动光标")
            await self._dispatch_input(
                "Input.dispatchMouseEvent",
                {"type": "mouseMoved", "x": px, "y": py},
            )
            progress = (idx + 1) / total_pts
            await self._pause(sample_mouse_step_delay(progress, rng=self._rng))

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
            await self._dispatch_input("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": px, "y": py})
            self._session.cursor_pos = (px, py)
            await self._pause(sample_mouse_step_delay(0.85, rng=self._rng))
        return pts

    async def click(
        self,
        x: float,
        y: float,
        *,
        width: float = 0.0,
        height: float = 0.0,
        button: str = "left",
        click_count: int = 1,
        jitter: bool = True,
        focus: bool = True,
    ) -> tuple[float, float]:
        """Natural click: focus emulation -> Bezier move -> hover dwell -> press hold -> release."""
        tx, ty = (
            jitter_point_in_box(x, y, width=width, height=height, rng=self._rng)
            if jitter
            else (round(float(x), 1), round(float(y), 1))
        )
        ctx = self.ensure_input_focus() if focus else nullcontext()
        async with ctx:
            await self.move(tx, ty)
            self._emit_cursor(tx, ty, "正在点击目标")
            await self._pause(sample_hover_dwell_seconds(rng=self._rng))
            for idx in range(1, max(1, int(click_count)) + 1):
                await self._dispatch_input(
                    "Input.dispatchMouseEvent",
                    {
                        "type": "mousePressed",
                        "x": tx,
                        "y": ty,
                        "button": button,
                        "clickCount": idx,
                    },
                )
                await self._pause(gauss_delay(0.030, 0.078, rng=self._rng))
                await self._dispatch_input(
                    "Input.dispatchMouseEvent",
                    {
                        "type": "mouseReleased",
                        "x": tx,
                        "y": ty,
                        "button": button,
                        "clickCount": idx,
                    },
                )
                if idx < click_count:
                    await self._pause(gauss_delay(0.035, 0.08, rng=self._rng))
        return (tx, ty)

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

            await self._pause(gauss_delay(0.015, 0.042, rng=self._rng))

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
        while idx < len(run):
            await self._check_control()
            step = min(len(run) - idx, rng.randint(2, 5))
            await self._dispatch_input("Input.insertText", {"text": run[idx : idx + step]})
            idx += step
            segs += 1
            chars_since_breath += step
            await self._pause(gauss_delay(0.042, 0.105, rng=self._rng))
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
            if cur is None or abs(float(cur[0]) - wx) > 2.0 or abs(float(cur[1]) - wy) > 2.0:
                await self._dispatch_input(
                    "Input.dispatchMouseEvent",
                    {"type": "mouseMoved", "x": wx, "y": wy},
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
                await self.move(tx, ty)
                await self._pause(gauss_delay(0.015, 0.045, rng=self._rng))
            return await self.wheel(
                delta_y,
                x=tx,
                y=ty,
                steps=steps,
                focus=False,
            )
