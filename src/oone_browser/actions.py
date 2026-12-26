"""Human-paced browser action executor with cursor persistence, pacing, suppression, and hooks."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import random
from typing import Any, Literal

from .action_probes import probe_active_input_state, probe_click_target, probe_scroll_state
from .core.clock import Clock, DEFAULT_CLOCK
from .core.human_input import HumanInput, is_fast_mode, parse_modifiers
from .core.pacing import (
    advance_pacing_snapshot,
    calculate_reading_delay,
    compute_burst_throttle_wait,
    compute_soft_enforced_rest,
)
from .core.transport import RawCdpSession
from .errors import ErrorCode, InvalidArgsError, OoneBrowserError, TargetNotFoundError
from .hooks import (
    ActionEvent,
    CompositeEventObserver,
    ControlGate,
    enforce_control_gate,
)
from .models import OwnershipMode, PaceMode, PacingSnapshot, SnapshotElement, WindowVisibilityState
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
        except (OoneBrowserError, OSError, TimeoutError):
            return []

    async def _apply_pre_pace(
        self,
        store: ProfileStateStore,
        *,
        pace: PaceMode,
        fast: bool,
    ) -> float:
        """Apply pacing policy:
        - `none` / `brisk` / `fast`: 0s artificial inter-step wait (keeps micro-humanization inside actions);
        - `auto`: skips artificial inter-step sleep when macro LLM thinking pause (>=1.5s) already occurred,
          while still throttling rapid non-stop bursts;
        - `stealth`: full burst throttle + soft rest + subtle reading-dwell cadence.
        """
        if pace in {"none", "brisk"} or fast:
            return 0.0
        state = store.load_state()
        now_ts = float(self._clock.now().timestamp())
        elapsed = (
            max(0.0, now_ts - float(state.pacing.last_action_at_utc))
            if state.pacing.last_action_at_utc > 0.0
            else 999.0
        )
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
        stealth_dwell = 0.0
        if pace == "stealth":
            r = self._rng or random
            # Reading-scaled dwell when operating in explicit stealth mode.
            snap = store.load_snapshot()
            char_hint = len(snap.text) if snap is not None else 240
            stealth_dwell = round(
                min(4.5, calculate_reading_delay(char_hint, fast_mode=False, rng=r) * 0.45),
                3,
            )
        elif pace == "auto" and elapsed >= 1.5:
            # Macro Agent thinking gap already happened — avoid stacking artificial fixed sleep on top.
            wait_s = 0.0 if wait_s < 0.8 else wait_s

        total_wait = round(wait_s + soft_rest + stealth_dwell, 3)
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

    async def _resolve_target_box(
        self,
        session: RawCdpSession,
        store: ProfileStateStore,
        *,
        x: float | None,
        y: float | None,
        ref: str | None,
        width: float,
        height: float,
        required: bool,
        partial_coords_msg: str,
        negative_coords_msg: str,
        allow_offscreen_ref: bool = False,
    ) -> tuple[float | None, float | None, float, float, str | None, SnapshotElement | None]:
        """Validate and resolve `--ref @eN` (with page-fence + viewport clamp) or explicit `(x, y)`."""
        resolved_ref: str | None = None
        resolved_elem: SnapshotElement | None = None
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
            if not allow_offscreen_ref and (elem.bounds.center_x < 0 or elem.bounds.center_y < 0):
                raise TargetNotFoundError(
                    f"Target {elem.ref} center ({elem.bounds.center_x}, {elem.bounds.center_y}) is outside the viewport; scroll into view or pass --force.",
                    code=ErrorCode.ELEMENT_OCCLUDED,
                    details={"ref": elem.ref, "reason": "center_outside_viewport", "bounds": elem.bounds.model_dump()},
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
            resolved_elem = elem
        elif required and (x is None or y is None):
            raise InvalidArgsError("Provide either --ref @eN or both --x and --y.")
        elif (x is None) != (y is None):
            raise InvalidArgsError(partial_coords_msg)

        if x is not None and y is not None and (x < 0 or y < 0 or width < 0 or height < 0):
            raise InvalidArgsError(negative_coords_msg)
        return x, y, width, height, resolved_ref, resolved_elem

    async def _execute_guarded_action(
        self,
        session: RawCdpSession,
        store: ProfileStateStore,
        *,
        profile: str,
        command: str,
        overlay_label: str,
        pace: PaceMode,
        fast: bool | None,
        visibility: WindowVisibilityState,
        ownership: OwnershipMode,
        lease_ttl: float,
        track_tabs: bool,
        before_x: float | None = None,
        before_y: float | None = None,
        run_fn: Callable[[HumanInput], Awaitable[tuple[dict[str, Any], float | None, float | None]]],
    ) -> tuple[dict[str, Any], float, dict[str, Any]]:
        """Shared control-gate, pacing, observer, tab-diff, and suppression-lease wrapper."""
        eff_fast = is_fast_mode(fast)
        await enforce_control_gate(self._control_gate, profile=profile, command=command)

        paced_wait = await self._apply_pre_pace(store, pace=pace, fast=eff_fast)
        await enforce_control_gate(self._control_gate, profile=profile, command=command)

        await self._observer.emit(
            ActionEvent(
                event_type="action.before",
                profile=profile,
                command=command,
                visibility=visibility,
                ownership=ownership,
                target_x=before_x,
                target_y=before_y,
            )
        )
        before_tabs = await self._list_page_target_ids(session) if track_tabs else []
        self._notify_action(command, overlay_label)
        lease = store.acquire_suppression_lease(reason=command, ttl_seconds=lease_ttl)
        try:
            hi = self._make_human_input(session, fast=eff_fast, profile=profile, command=command)
            result_data, after_x, after_y = await run_fn(hi)
            if track_tabs:
                after_tabs = await self._list_page_target_ids(session)
                result_data["page_tab_count"] = len(after_tabs)
                result_data["new_tabs_opened"] = [tid for tid in after_tabs if tid not in before_tabs]
            pacing_info = self._commit_after_action(store, session, fast=eff_fast)
            await self._observer.emit(
                ActionEvent(
                    event_type="action.after",
                    profile=profile,
                    command=command,
                    visibility=visibility,
                    ownership=ownership,
                    target_x=after_x,
                    target_y=after_y,
                    ok=True,
                )
            )
            return result_data, paced_wait, pacing_info
        except OoneBrowserError as exc:
            await self._observer.emit(
                ActionEvent(
                    event_type="action.error",
                    profile=profile,
                    command=command,
                    visibility=visibility,
                    ownership=ownership,
                    ok=False,
                    error_code=exc.code.value,
                )
            )
            raise
        finally:
            store.release_suppression_lease(lease, trailing_seconds=self._quiet_tail_seconds)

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
        force: bool = False,
        pace: PaceMode = "auto",
        fast: bool | None = None,
        visibility: WindowVisibilityState = "unknown",
        ownership: OwnershipMode = "none",
    ) -> tuple[dict[str, Any], float, dict[str, Any]]:
        rx, ry, width, height, resolved_ref, resolved_elem = await self._resolve_target_box(
            session, store, x=x, y=y, ref=ref, width=width, height=height, required=True,
            partial_coords_msg="Provide either --ref @eN or both --x and --y.",
            negative_coords_msg="Click coordinates and box dimensions must be non-negative.",
            allow_offscreen_ref=force,
        )
        assert rx is not None and ry is not None
        if click_count < 1 or click_count > 3:
            raise InvalidArgsError("click_count must be between 1 and 3.")
        if not force and resolved_elem is not None and resolved_elem.disabled:
            raise TargetNotFoundError(
                f"Target {resolved_elem.ref} ({resolved_elem.role} {resolved_elem.name!r}) is disabled; refusing click (pass --force to override).",
                code=ErrorCode.ELEMENT_DISABLED,
                details={"ref": resolved_elem.ref, "role": resolved_elem.role, "name": resolved_elem.name, "reason": "snapshot_disabled"},
            )

        async def _do_click(hi: HumanInput) -> tuple[dict[str, Any], float | None, float | None]:
            hit = await probe_click_target(
                session, rx, ry,
                expected_bounds=(resolved_elem.bounds if resolved_elem is not None else None),
                expected_role=(resolved_elem.role if resolved_elem is not None else ""),
                expected_name=(resolved_elem.name if resolved_elem is not None else ""),
            )
            if hit.get("probed"):
                hit_el = hit.get("hit_element") if isinstance(hit.get("hit_element"), dict) else None
                if not force and hit.get("disabled"):
                    raise TargetNotFoundError(
                        f"Target at ({rx}, {ry}) is disabled in live DOM; refusing click (pass --force to override).",
                        code=ErrorCode.ELEMENT_DISABLED,
                        details={"x": rx, "y": ry, "ref": resolved_ref, "reason": "live_dom_disabled", "hit_element": hit_el},
                    )
                if not force and hit.get("occluded"):
                    raise TargetNotFoundError(
                        f"Target at ({rx}, {ry}) is occluded ({hit.get('occlusion_reason') or 'covered'}); refusing blind click (pass --force to override).",
                        code=ErrorCode.ELEMENT_OCCLUDED,
                        details={"x": rx, "y": ry, "ref": resolved_ref, "reason": str(hit.get("occlusion_reason") or "occluded"), "occluding_element": hit_el},
                    )

            tx, ty = await hi.click(
                rx, ry, width=width, height=height, button=button, click_count=click_count, jitter=jitter, focus=True
            )
            repeated_zero_jitter = store.check_and_record_click_point(tx, ty, no_jitter=(not jitter))
            result_data: dict[str, Any] = {"x": tx, "y": ty, "button": button, "click_count": click_count}
            if resolved_ref is not None:
                result_data["ref"] = resolved_ref
            if repeated_zero_jitter:
                result_data["zero_jitter_warning"] = True
            if hit.get("probed"):
                hit_el = hit.get("hit_element") if isinstance(hit.get("hit_element"), dict) else {}
                result_data["hit_test"] = {
                    "verified": not bool(hit.get("disabled") or hit.get("occluded")),
                    "forced": bool(force and (hit.get("disabled") or hit.get("occluded"))),
                    "tag": str(hit_el.get("tag") or ""),
                    "role": str(hit_el.get("role") or ""),
                }
            return result_data, tx, ty

        return await self._execute_guarded_action(
            session,
            store,
            profile=profile,
            command="click",
            overlay_label=f"正在点击 {resolved_ref}" if resolved_ref else "正在点击目标",
            pace=pace,
            fast=fast,
            visibility=visibility,
            ownership=ownership,
            lease_ttl=60.0,
            track_tabs=True,
            before_x=float(rx),
            before_y=float(ry),
            run_fn=_do_click,
        )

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
        force: bool = False,
        pace: PaceMode = "auto",
        fast: bool | None = None,
        visibility: WindowVisibilityState = "unknown",
        ownership: OwnershipMode = "none",
    ) -> tuple[dict[str, Any], float, dict[str, Any]]:
        rx, ry, width, height, resolved_ref, resolved_elem = await self._resolve_target_box(
            session,
            store,
            x=x,
            y=y,
            ref=ref,
            width=width,
            height=height,
            required=False,
            partial_coords_msg="Both --x and --y must be provided together when focusing before typing.",
            negative_coords_msg="Coordinates and box dimensions must be non-negative.",
        )
        if not force and resolved_elem is not None and resolved_elem.disabled:
            raise TargetNotFoundError(
                f"Target {resolved_elem.ref} ({resolved_elem.role} {resolved_elem.name!r}) is disabled; refusing type (pass --force to override).",
                code=ErrorCode.ELEMENT_DISABLED,
                details={
                    "ref": resolved_elem.ref,
                    "role": resolved_elem.role,
                    "name": resolved_elem.name,
                    "reason": "snapshot_disabled",
                },
            )

        async def _do_type(hi: HumanInput) -> tuple[dict[str, Any], float | None, float | None]:
            clicked_coords: tuple[float, float] | None = None
            async with hi.ensure_input_focus():
                if rx is not None and ry is not None:
                    clicked_coords = await hi.click(rx, ry, width=width, height=height, focus=False)
                before_input = await probe_active_input_state(session)
                if not force and before_input.get("probed") and before_input.get("disabled"):
                    raise TargetNotFoundError(
                        "Focused input element is disabled in live DOM; refusing type (pass --force to override).",
                        code=ErrorCode.ELEMENT_DISABLED,
                        details={
                            "ref": resolved_ref,
                            "reason": "live_dom_disabled",
                            "active_tag": str(before_input.get("tag") or ""),
                        },
                    )
                typed = await hi.type_text(text, clear_first=clear_first, newline_mode=newline_mode, focus=False)
            after_input = await probe_active_input_state(session)
            # Never echo typed text back in JSON output or logs (protects secrets/PII).
            data: dict[str, Any] = {
                "chars": int(typed["chars"]),
                "segments": int(typed["segments"]),
                "cleared": bool(clear_first),
                "clicked": clicked_coords is not None,
            }
            if resolved_ref is not None:
                data["ref"] = resolved_ref
            if clicked_coords is not None:
                data["x"] = clicked_coords[0]
                data["y"] = clicked_coords[1]
            if before_input.get("probed") and after_input.get("probed"):
                before_len = int(before_input.get("value_length") or 0)
                after_len = int(after_input.get("value_length") or 0)
                delta = after_len - before_len
                editable = bool(after_input.get("editable"))
                if len(text) == 0:
                    verified = editable or (clear_first and after_len == 0)
                elif clear_first:
                    verified = editable and after_len > 0
                else:
                    verified = editable and (after_len > before_len or (after_len > 0 and delta != 0))
                data["verification"] = {
                    "probed": True,
                    "editable": editable,
                    "active_tag": str(after_input.get("tag") or ""),
                    "input_type": str(after_input.get("input_type") or ""),
                    "value_length_before": before_len,
                    "value_length_after": after_len,
                    "value_length_delta": delta,
                    "verified": verified,
                }
                if not verified:
                    data["verification_warning"] = (
                        "active_element_not_editable" if not editable else "value_length_unchanged"
                    )
            return (data, clicked_coords[0] if clicked_coords else None, clicked_coords[1] if clicked_coords else None)

        return await self._execute_guarded_action(
            session, store, profile=profile, command="type",
            overlay_label=f"正在输入到 {resolved_ref}" if resolved_ref else "正在输入文本",
            pace=pace, fast=fast, visibility=visibility, ownership=ownership,
            lease_ttl=120.0, track_tabs=True, before_x=rx, before_y=ry, run_fn=_do_type,
        )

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

        async def _do_key(hi: HumanInput) -> tuple[dict[str, Any], float | None, float | None]:
            await hi.press_key(clean_key, modifiers=mod_mask, focus=True)
            return {"key": clean_key, "modifiers": mod_mask}, None, None

        return await self._execute_guarded_action(
            session, store, profile=profile, command="key",
            overlay_label=f"正在按键 {clean_key}",
            pace=pace, fast=fast, visibility=visibility, ownership=ownership,
            lease_ttl=60.0, track_tabs=True, run_fn=_do_key,
        )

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
        rx, ry, width, height, resolved_ref, _resolved_elem = await self._resolve_target_box(
            session, store, x=x, y=y, ref=ref, width=width, height=height, required=False,
            partial_coords_msg="Both --x and --y must be provided together when targeting a scroll box.",
            negative_coords_msg="Scroll coordinates and box dimensions must be non-negative.",
        )

        async def _do_scroll(hi: HumanInput) -> tuple[dict[str, Any], float | None, float | None]:
            probe_x, probe_y = rx, ry
            if probe_x is None or probe_y is None:
                cur = session.cursor_pos
                if cur is not None and float(cur[1]) >= 85.0:
                    probe_x, probe_y = float(cur[0]), float(cur[1])
            before_scroll = await probe_scroll_state(session, x=probe_x, y=probe_y)
            if rx is not None and ry is not None:
                scrolled = await hi.wheel_in_box(rx, ry, width, height, delta_y, steps=steps, focus=True)
            else:
                scrolled = await hi.wheel(delta_y, x=probe_x, y=probe_y, steps=steps, focus=True)
            if probe_x is None and session.cursor_pos is not None:
                probe_x, probe_y = float(session.cursor_pos[0]), float(session.cursor_pos[1])
            after_scroll = await probe_scroll_state(session, x=probe_x, y=probe_y)
            data: dict[str, Any] = {
                "delta_y": scrolled,
                "requested_delta_y": scrolled,
                "cursor": list(session.cursor_pos) if session.cursor_pos else None,
            }
            if before_scroll.get("probed") and after_scroll.get("probed"):
                win_before = float(before_scroll.get("window_scroll_y") or 0.0)
                win_after = float(after_scroll.get("window_scroll_y") or 0.0)
                win_delta = round(win_after - win_before, 1)
                use_container = False
                if before_scroll.get("has_container") and after_scroll.get("has_container"):
                    c_before = float(before_scroll.get("container_scroll_y") or 0.0)
                    c_after = float(after_scroll.get("container_scroll_y") or 0.0)
                    c_delta = round(c_after - c_before, 1)
                    if abs(c_delta) >= abs(win_delta):
                        use_container = True
                        actual_delta = c_delta
                        before_y = c_before
                        after_y = c_after
                        at_top = bool(after_scroll.get("container_at_top"))
                        at_bottom = bool(after_scroll.get("container_at_bottom"))
                if not use_container:
                    actual_delta = win_delta
                    before_y = win_before
                    after_y = win_after
                    at_top = bool(after_scroll.get("window_at_top"))
                    at_bottom = bool(after_scroll.get("window_at_bottom"))
                data["delta_y"] = actual_delta
                data["actual_delta_y"] = actual_delta
                data["scroll_target"] = "container" if use_container else "window"
                data["scroll_y_before"] = before_y
                data["scroll_y_after"] = after_y
                data["moved"] = abs(actual_delta) > 0.5
                data["at_top"] = at_top
                data["at_bottom"] = at_bottom
            if resolved_ref is not None:
                data["ref"] = resolved_ref
            return data, None, None

        return await self._execute_guarded_action(
            session, store, profile=profile, command="scroll", overlay_label="正在滚动页面",
            pace=pace, fast=fast, visibility=visibility, ownership=ownership,
            lease_ttl=60.0, track_tabs=False, before_x=rx, before_y=ry, run_fn=_do_scroll,
        )

    async def hover(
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
        dwell_ms: int = 0,
        pace: PaceMode = "auto",
        fast: bool | None = None,
        visibility: WindowVisibilityState = "unknown",
        ownership: OwnershipMode = "none",
    ) -> tuple[dict[str, Any], float, dict[str, Any]]:
        """Move cursor humanly to `@eN` or `(x, y)` without clicking (reveals hover menus/tooltips)."""
        rx, ry, _w, _h, resolved_ref, _el = await self._resolve_target_box(
            session, store, x=x, y=y, ref=ref, width=width, height=height, required=True,
            partial_coords_msg="Provide either --ref @eN or both --x and --y.",
            negative_coords_msg="Hover coordinates must be non-negative.",
        )
        assert rx is not None and ry is not None
        dwell_clamped = max(0, min(3000, int(dwell_ms or 0)))

        async def _do_hover(hi: HumanInput) -> tuple[dict[str, Any], float | None, float | None]:
            hx, hy = await hi.move(rx, ry)
            if dwell_clamped > 0 and not is_fast_mode(fast):
                await self._sleep_fn(dwell_clamped / 1000.0)
            out: dict[str, Any] = {"x": hx, "y": hy, "dwell_ms": dwell_clamped}
            if resolved_ref is not None:
                out["ref"] = resolved_ref
            return out, hx, hy

        return await self._execute_guarded_action(
            session, store, profile=profile, command="hover", overlay_label="正在悬停查看",
            pace=pace, fast=fast, visibility=visibility, ownership=ownership,
            lease_ttl=30.0, track_tabs=False, before_x=rx, before_y=ry, run_fn=_do_hover,
        )

    async def wait(
        self,
        store: ProfileStateStore,
        *,
        profile: str,
        seconds: float | None = None,
        reading_chars: int | None = None,
        cooldown: bool = False,
        reset_pacing: bool = False,
        dry_run: bool = False,
        fast: bool | None = None,
    ) -> dict[str, Any]:
        """Sleep naturally (explicit seconds, reading delay, cooldown) or reset pacing counters."""
        selected = int(seconds is not None) + int(reading_chars is not None) + int(bool(cooldown)) + int(bool(reset_pacing))
        if selected > 1:
            raise InvalidArgsError("Choose at most one of --seconds, --reading-chars, --cooldown, or --reset-pacing.")
        eff_fast = is_fast_mode(fast)
        await enforce_control_gate(self._control_gate, profile=profile, command="wait")

        state = store.load_state()
        if reset_pacing:
            if not dry_run:
                store.record_pacing(
                    PacingSnapshot(
                        consecutive_actions=0,
                        total_actions=state.pacing.total_actions,
                        micro_rest_count=state.pacing.micro_rest_count,
                        last_action_at_utc=0.0,
                        recent_action_timestamps=[],
                        next_recommended_cooldown_seconds=0.0,
                    )
                )
            return {
                "reason": "pacing_reset",
                "pacing_reset": not bool(dry_run),
                "previous_consecutive_actions": state.pacing.consecutive_actions,
                "planned_seconds": 0.0,
                "slept_seconds": 0.0,
                "dry_run": bool(dry_run),
                "fast_mode": eff_fast,
            }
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
