"""Human-paced browser action executor with cursor persistence, pacing, suppression, and hooks."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import random
from typing import Any, Literal

from .core.clock import Clock, DEFAULT_CLOCK
from .core.human_input import HumanInput, is_fast_mode, parse_modifiers
from .core.pacing import (
    advance_pacing_snapshot,
    calculate_reading_delay,
    compute_burst_throttle_wait,
    compute_soft_enforced_rest,
)
from .core.transport import RawCdpSession
from .errors import InvalidArgsError, OoneBrowserError
from .hooks import (
    ActionEvent,
    CompositeEventObserver,
    ControlGate,
    enforce_control_gate,
)
from .models import OwnershipMode, PaceMode, WindowVisibilityState
from .session_manager import read_page_fence
from .snapshot import resolve_ref_target
from .state_store import ProfileStateStore


def clamp_box_to_viewport(
    x: float,
    y: float,
    width: float,
    height: float,
    viewport_w: float,
    viewport_h: float,
    *,
    margin: float = 4.0,
) -> tuple[float, float, float, float]:
    """Clamp a partially clipped element box strictly into the visible viewport so jitter never misses."""
    if viewport_w <= margin * 2 or viewport_h <= margin * 2 or width <= 0 or height <= 0:
        return (round(x, 1), round(y, 1), round(width, 1), round(height, 1))
    left = max(margin, x - width / 2.0)
    top = max(margin, y - height / 2.0)
    right = min(viewport_w - margin, x + width / 2.0)
    bottom = min(viewport_h - margin, y + height / 2.0)
    vis_w = right - left
    vis_h = bottom - top
    if vis_w >= 8.0 and vis_h >= 8.0:
        return (
            round(left + vis_w / 2.0, 1),
            round(top + vis_h / 2.0, 1),
            round(vis_w, 1),
            round(vis_h, 1),
        )
    return (
        round(max(margin, min(viewport_w - margin, x)), 1),
        round(max(margin, min(viewport_h - margin, y)), 1),
        0.0,
        0.0,
    )


class ActionExecutor:
    """Executes coordinate-based natural CDP actions while persisting cursor & pacing state."""

    def __init__(
        self,
        *,
        clock: Clock | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
        observer: CompositeEventObserver | None = None,
        control_gate: ControlGate | None = None,
        quiet_tail_seconds: float = 2.0,
        input_timeout: float = 15.0,
        batch_size: int = 5,
        on_cursor_fn: Callable[[float, float, str], None] | None = None,
        on_action_fn: Callable[[str, str], None] | None = None,
    ) -> None:
        self._clock: Clock = clock or DEFAULT_CLOCK
        self._sleep_fn = sleep_fn
        self._rng = rng
        self._observer = observer or CompositeEventObserver()
        self._control_gate = control_gate
        self._quiet_tail_seconds = max(0.0, float(quiet_tail_seconds))
        self._input_timeout = float(input_timeout)
        self._batch_size = max(1, int(batch_size))
        self._on_cursor_fn = on_cursor_fn
        self._on_action_fn = on_action_fn

    def _notify_action(self, command: str, label: str = "") -> None:
        if self._on_action_fn is not None:
            try:
                self._on_action_fn(command, label)
            except Exception:
                pass

    def _make_human_input(
        self,
        session: RawCdpSession,
        *,
        fast: bool,
        profile: str,
        command: str,
    ) -> HumanInput:
        # Never auto-activate hidden/background tabs during actions; explicit `show` handles foreground handoff.
        async def _mid_action_control() -> None:
            await enforce_control_gate(self._control_gate, profile=profile, command=command)

        return HumanInput(
            session,
            fast_mode=fast,
            sleep_fn=self._sleep_fn,
            rng=self._rng,
            clock=self._clock,
            activate_hidden_tab=False,
            input_timeout=self._input_timeout,
            check_control_fn=_mid_action_control if self._control_gate is not None else None,
            on_cursor_fn=self._on_cursor_fn,
        )

    @staticmethod
    async def _list_page_target_ids(session: RawCdpSession) -> list[str]:
        try:
            targets = await session.get_page_targets()
            return [str(t.get("targetId") or "") for t in targets if t.get("targetId")]
        except Exception:
            return []

    async def _apply_pre_pace(
        self,
        store: ProfileStateStore,
        *,
        pace: PaceMode,
        fast: bool,
    ) -> float:
        if pace == "none" or fast:
            return 0.0
        state = store.load_state()
        now_ts = float(self._clock.now().timestamp())
        wait_s = compute_burst_throttle_wait(
            now_ts,
            state.pacing.last_action_at_utc,
            state.pacing.recent_action_timestamps,
            fast_mode=fast,
            rng=self._rng,
        )
        soft_rest = compute_soft_enforced_rest(
            state.pacing.consecutive_actions,
            state.pacing.last_action_at_utc,
            now_ts,
            fast_mode=fast,
            rng=self._rng,
        )
        total_wait = round(wait_s + soft_rest, 3)
        if total_wait > 0:
            await self._sleep_fn(total_wait)
        return total_wait

    def _commit_after_action(
        self,
        store: ProfileStateStore,
        session: RawCdpSession,
        *,
        fast: bool,
    ) -> dict[str, Any]:
        if session.cursor_pos is not None:
            store.update_cursor(float(session.cursor_pos[0]), float(session.cursor_pos[1]))
        state = store.load_state()
        now_ts = float(self._clock.now().timestamp())
        updated, info = advance_pacing_snapshot(
            state.pacing,
            now_ts,
            batch_size=self._batch_size,
            fast_mode=fast,
            rng=self._rng,
        )
        store.record_pacing(updated)
        return info

    async def click(
        self,
        session: RawCdpSession,
        store: ProfileStateStore,
        *,
        profile: str,
        x: float | None = None,
        y: float | None = None,
        ref: str | None = None,
        width: float = 0.0,
        height: float = 0.0,
        button: Literal["left", "right", "middle"] = "left",
        click_count: int = 1,
        jitter: bool = True,
        pace: PaceMode = "auto",
        fast: bool | None = None,
        visibility: WindowVisibilityState = "unknown",
        ownership: OwnershipMode = "none",
    ) -> tuple[dict[str, Any], float, dict[str, Any]]:
        resolved_ref: str | None = None
        if ref is not None:
            if x is not None or y is not None:
                raise InvalidArgsError("Provide either --ref or (--x, --y), not both.")
            live_fence = await read_page_fence(session)
            elem = resolve_ref_target(
                store,
                ref,
                active_target_id=session.tab_id,
                live_fence=live_fence,
            )
            vp_w = float((live_fence or {}).get("viewport_w") or 0.0)
            vp_h = float((live_fence or {}).get("viewport_h") or 0.0)
            x, y, width, height = clamp_box_to_viewport(
                elem.bounds.center_x,
                elem.bounds.center_y,
                elem.bounds.width,
                elem.bounds.height,
                vp_w,
                vp_h,
            )
            resolved_ref = elem.ref
        elif x is None or y is None:
            raise InvalidArgsError("Provide either --ref @eN or both --x and --y.")

        if x < 0 or y < 0 or width < 0 or height < 0:
            raise InvalidArgsError("Click coordinates and box dimensions must be non-negative.")
        if click_count < 1 or click_count > 3:
            raise InvalidArgsError("click_count must be between 1 and 3.")
        eff_fast = is_fast_mode(fast)
        await enforce_control_gate(self._control_gate, profile=profile, command="click")

        paced_wait = await self._apply_pre_pace(store, pace=pace, fast=eff_fast)
        await enforce_control_gate(self._control_gate, profile=profile, command="click")

        await self._observer.emit(
            ActionEvent(
                event_type="action.before",
                profile=profile,
                command="click",
                visibility=visibility,
                ownership=ownership,
                target_x=float(x),
                target_y=float(y),
            )
        )
        before_tabs = await self._list_page_target_ids(session)
        self._notify_action("click", f"正在点击 {resolved_ref}" if resolved_ref else "正在点击目标")
        lease = store.acquire_suppression_lease(reason="click", ttl_seconds=60.0)
        try:
            hi = self._make_human_input(session, fast=eff_fast, profile=profile, command="click")
            tx, ty = await hi.click(
                x,
                y,
                width=width,
                height=height,
                button=button,
                click_count=click_count,
                jitter=jitter,
                focus=True,
            )
            repeated_zero_jitter = store.check_and_record_click_point(
                tx, ty, no_jitter=(not jitter)
            )
            after_tabs = await self._list_page_target_ids(session)
            new_tabs = [tid for tid in after_tabs if tid not in before_tabs]
            pacing_info = self._commit_after_action(store, session, fast=eff_fast)
            await self._observer.emit(
                ActionEvent(
                    event_type="action.after",
                    profile=profile,
                    command="click",
                    visibility=visibility,
                    ownership=ownership,
                    target_x=tx,
                    target_y=ty,
                    ok=True,
                )
            )
            result_data: dict[str, Any] = {
                "x": tx,
                "y": ty,
                "button": button,
                "click_count": click_count,
                "page_tab_count": len(after_tabs),
                "new_tabs_opened": new_tabs,
            }
            if resolved_ref is not None:
                result_data["ref"] = resolved_ref
            if repeated_zero_jitter:
                result_data["zero_jitter_warning"] = True
            return (
                result_data,
                paced_wait,
                pacing_info,
            )
        except OoneBrowserError as exc:
            await self._observer.emit(
                ActionEvent(
                    event_type="action.error",
                    profile=profile,
                    command="click",
                    visibility=visibility,
                    ownership=ownership,
                    ok=False,
                    error_code=exc.code.value,
                )
            )
            raise
        finally:
            store.release_suppression_lease(lease, trailing_seconds=self._quiet_tail_seconds)

    async def type_text(
        self,
        session: RawCdpSession,
        store: ProfileStateStore,
        *,
        profile: str,
        text: str,
        x: float | None = None,
        y: float | None = None,
        ref: str | None = None,
        width: float = 0.0,
        height: float = 0.0,
        clear_first: bool = False,
        newline_mode: Literal["shift-enter", "enter"] = "shift-enter",
        pace: PaceMode = "auto",
        fast: bool | None = None,
        visibility: WindowVisibilityState = "unknown",
        ownership: OwnershipMode = "none",
    ) -> tuple[dict[str, Any], float, dict[str, Any]]:
        resolved_ref: str | None = None
        if ref is not None:
            if x is not None or y is not None:
                raise InvalidArgsError("Provide either --ref or (--x, --y), not both.")
            live_fence = await read_page_fence(session)
            elem = resolve_ref_target(
                store,
                ref,
                active_target_id=session.tab_id,
                live_fence=live_fence,
            )
            vp_w = float((live_fence or {}).get("viewport_w") or 0.0)
            vp_h = float((live_fence or {}).get("viewport_h") or 0.0)
            x, y, width, height = clamp_box_to_viewport(
                elem.bounds.center_x,
                elem.bounds.center_y,
                elem.bounds.width,
                elem.bounds.height,
                vp_w,
                vp_h,
            )
            resolved_ref = elem.ref
        if (x is None) != (y is None):
            raise InvalidArgsError("Both --x and --y must be provided together when focusing before typing.")
        if x is not None and y is not None and (x < 0 or y < 0 or width < 0 or height < 0):
            raise InvalidArgsError("Coordinates and box dimensions must be non-negative.")

        eff_fast = is_fast_mode(fast)
        await enforce_control_gate(self._control_gate, profile=profile, command="type")

        paced_wait = await self._apply_pre_pace(store, pace=pace, fast=eff_fast)
        await enforce_control_gate(self._control_gate, profile=profile, command="type")

        await self._observer.emit(
            ActionEvent(
                event_type="action.before",
                profile=profile,
                command="type",
                visibility=visibility,
                ownership=ownership,
                target_x=x,
                target_y=y,
            )
        )
        before_tabs = await self._list_page_target_ids(session)
        self._notify_action("type", f"正在输入到 {resolved_ref}" if resolved_ref else "正在输入文本")
        lease = store.acquire_suppression_lease(reason="type", ttl_seconds=120.0)
        try:
            hi = self._make_human_input(session, fast=eff_fast, profile=profile, command="type")
            clicked_coords: tuple[float, float] | None = None
            if x is not None and y is not None:
                clicked_coords = await hi.click(
                    x,
                    y,
                    width=width,
                    height=height,
                    focus=True,
                )
            typed = await hi.type_text(
                text,
                clear_first=clear_first,
                newline_mode=newline_mode,
                focus=True,
            )
            after_tabs = await self._list_page_target_ids(session)
            new_tabs = [tid for tid in after_tabs if tid not in before_tabs]
            pacing_info = self._commit_after_action(store, session, fast=eff_fast)
            await self._observer.emit(
                ActionEvent(
                    event_type="action.after",
                    profile=profile,
                    command="type",
                    visibility=visibility,
                    ownership=ownership,
                    target_x=clicked_coords[0] if clicked_coords else None,
                    target_y=clicked_coords[1] if clicked_coords else None,
                    ok=True,
                )
            )
            # Never echo typed text back in JSON output or logs (protects secrets/PII).
            data: dict[str, Any] = {
                "chars": int(typed["chars"]),
                "segments": int(typed["segments"]),
                "cleared": bool(clear_first),
                "clicked": clicked_coords is not None,
                "page_tab_count": len(after_tabs),
                "new_tabs_opened": new_tabs,
            }
            if resolved_ref is not None:
                data["ref"] = resolved_ref
            if clicked_coords is not None:
                data["x"] = clicked_coords[0]
                data["y"] = clicked_coords[1]
            return data, paced_wait, pacing_info
        except OoneBrowserError as exc:
            await self._observer.emit(
                ActionEvent(
                    event_type="action.error",
                    profile=profile,
                    command="type",
                    visibility=visibility,
                    ownership=ownership,
                    ok=False,
                    error_code=exc.code.value,
                )
            )
            raise
        finally:
            store.release_suppression_lease(lease, trailing_seconds=self._quiet_tail_seconds)

    async def press_key(
        self,
        session: RawCdpSession,
        store: ProfileStateStore,
        *,
        profile: str,
        key: str,
        modifiers: str | list[str] | None = None,
        pace: PaceMode = "auto",
        fast: bool | None = None,
        visibility: WindowVisibilityState = "unknown",
        ownership: OwnershipMode = "none",
    ) -> tuple[dict[str, Any], float, dict[str, Any]]:
        clean_key = str(key or "").strip()
        if not clean_key:
            raise InvalidArgsError("Key name must be non-empty.")
        mod_mask = parse_modifiers(modifiers)
        eff_fast = is_fast_mode(fast)
        await enforce_control_gate(self._control_gate, profile=profile, command="key")

        paced_wait = await self._apply_pre_pace(store, pace=pace, fast=eff_fast)
        await enforce_control_gate(self._control_gate, profile=profile, command="key")

        await self._observer.emit(
            ActionEvent(
                event_type="action.before",
                profile=profile,
                command="key",
                visibility=visibility,
                ownership=ownership,
            )
        )
        before_tabs = await self._list_page_target_ids(session)
        self._notify_action("key", f"正在按键 {clean_key}")
        lease = store.acquire_suppression_lease(reason="key", ttl_seconds=60.0)
        try:
            hi = self._make_human_input(session, fast=eff_fast, profile=profile, command="key")
            await hi.press_key(clean_key, modifiers=mod_mask, focus=True)
            after_tabs = await self._list_page_target_ids(session)
            new_tabs = [tid for tid in after_tabs if tid not in before_tabs]
            pacing_info = self._commit_after_action(store, session, fast=eff_fast)
            await self._observer.emit(
                ActionEvent(
                    event_type="action.after",
                    profile=profile,
                    command="key",
                    visibility=visibility,
                    ownership=ownership,
                    ok=True,
                )
            )
            return (
                {
                    "key": clean_key,
                    "modifiers": mod_mask,
                    "page_tab_count": len(after_tabs),
                    "new_tabs_opened": new_tabs,
                },
                paced_wait,
                pacing_info,
            )
        except OoneBrowserError as exc:
            await self._observer.emit(
                ActionEvent(
                    event_type="action.error",
                    profile=profile,
                    command="key",
                    visibility=visibility,
                    ownership=ownership,
                    ok=False,
                    error_code=exc.code.value,
                )
            )
            raise
        finally:
            store.release_suppression_lease(lease, trailing_seconds=self._quiet_tail_seconds)

    async def scroll(
        self,
        session: RawCdpSession,
        store: ProfileStateStore,
        *,
        profile: str,
        delta_y: float,
        x: float | None = None,
        y: float | None = None,
        ref: str | None = None,
        width: float = 0.0,
        height: float = 0.0,
        steps: int | None = None,
        pace: PaceMode = "auto",
        fast: bool | None = None,
        visibility: WindowVisibilityState = "unknown",
        ownership: OwnershipMode = "none",
    ) -> tuple[dict[str, Any], float, dict[str, Any]]:
        resolved_ref: str | None = None
        if ref is not None:
            if x is not None or y is not None:
                raise InvalidArgsError("Provide either --ref or (--x, --y), not both.")
            live_fence = await read_page_fence(session)
            elem = resolve_ref_target(
                store,
                ref,
                active_target_id=session.tab_id,
                live_fence=live_fence,
            )
            vp_w = float((live_fence or {}).get("viewport_w") or 0.0)
            vp_h = float((live_fence or {}).get("viewport_h") or 0.0)
            x, y, width, height = clamp_box_to_viewport(
                elem.bounds.center_x,
                elem.bounds.center_y,
                elem.bounds.width,
                elem.bounds.height,
                vp_w,
                vp_h,
            )
            resolved_ref = elem.ref
        if (x is None) != (y is None):
            raise InvalidArgsError("Both --x and --y must be provided together when targeting a scroll box.")
        if x is not None and y is not None and (x < 0 or y < 0 or width < 0 or height < 0):
            raise InvalidArgsError("Scroll coordinates and box dimensions must be non-negative.")

        eff_fast = is_fast_mode(fast)
        await enforce_control_gate(self._control_gate, profile=profile, command="scroll")

        paced_wait = await self._apply_pre_pace(store, pace=pace, fast=eff_fast)
        await enforce_control_gate(self._control_gate, profile=profile, command="scroll")

        await self._observer.emit(
            ActionEvent(
                event_type="action.before",
                profile=profile,
                command="scroll",
                visibility=visibility,
                ownership=ownership,
                target_x=x,
                target_y=y,
            )
        )
        lease = store.acquire_suppression_lease(reason="scroll", ttl_seconds=60.0)
        self._notify_action("scroll", "正在滚动页面")
        try:
            hi = self._make_human_input(session, fast=eff_fast, profile=profile, command="scroll")
            if x is not None and y is not None:
                scrolled = await hi.wheel_in_box(
                    x,
                    y,
                    width,
                    height,
                    delta_y,
                    steps=steps,
                    focus=True,
                )
            else:
                scrolled = await hi.wheel(delta_y, steps=steps, focus=True)
            pacing_info = self._commit_after_action(store, session, fast=eff_fast)
            await self._observer.emit(
                ActionEvent(
                    event_type="action.after",
                    profile=profile,
                    command="scroll",
                    visibility=visibility,
                    ownership=ownership,
                    ok=True,
                )
            )
            data: dict[str, Any] = {
                "delta_y": scrolled,
                "cursor": list(session.cursor_pos) if session.cursor_pos else None,
            }
            if resolved_ref is not None:
                data["ref"] = resolved_ref
            return (
                data,
                paced_wait,
                pacing_info,
            )
        except OoneBrowserError as exc:
            await self._observer.emit(
                ActionEvent(
                    event_type="action.error",
                    profile=profile,
                    command="scroll",
                    visibility=visibility,
                    ownership=ownership,
                    ok=False,
                    error_code=exc.code.value,
                )
            )
            raise
        finally:
            store.release_suppression_lease(lease, trailing_seconds=self._quiet_tail_seconds)

    async def wait(
        self,
        store: ProfileStateStore,
        *,
        profile: str,
        seconds: float | None = None,
        reading_chars: int | None = None,
        cooldown: bool = False,
        dry_run: bool = False,
        fast: bool | None = None,
    ) -> dict[str, Any]:
        """Sleep naturally (explicit seconds, reading delay, or remaining pacing cooldown)."""
        selected = int(seconds is not None) + int(reading_chars is not None) + int(bool(cooldown))
        if selected > 1:
            raise InvalidArgsError("Choose at most one of --seconds, --reading-chars, or --cooldown.")
        eff_fast = is_fast_mode(fast)
        await enforce_control_gate(self._control_gate, profile=profile, command="wait")

        state = store.load_state()
        reason = "reading_delay"
        if seconds is not None:
            if float(seconds) < 0:
                raise InvalidArgsError("--seconds must be non-negative.")
            planned = float(seconds)
            reason = "explicit_seconds"
        elif cooldown:
            now_ts = float(self._clock.now().timestamp())
            elapsed = (
                max(0.0, now_ts - state.pacing.last_action_at_utc)
                if state.pacing.last_action_at_utc > 0
                else 9999.0
            )
            planned = round(
                max(0.0, state.pacing.next_recommended_cooldown_seconds - elapsed),
                2,
            )
            reason = "pacing_cooldown"
        else:
            planned = calculate_reading_delay(
                reading_chars or 0,
                fast_mode=eff_fast,
                rng=self._rng,
            )

        slept = 0.0
        if not dry_run and not eff_fast and planned > 0:
            remaining = planned
            while remaining > 0:
                await enforce_control_gate(self._control_gate, profile=profile, command="wait")
                chunk = min(0.5, remaining)
                await self._sleep_fn(chunk)
                remaining -= chunk
                slept += chunk

        return {
            "reason": reason,
            "planned_seconds": round(planned, 3),
            "slept_seconds": round(slept, 3),
            "dry_run": bool(dry_run),
            "fast_mode": eff_fast,
        }
