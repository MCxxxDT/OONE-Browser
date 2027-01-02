"""Human-paced browser action executor with cursor persistence, pacing, suppression, and hooks."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import random
from typing import Any, Literal

from .action_drag import resolve_drag_endpoints, run_drag_with_probe
from .action_probes import (
    clamp_box_to_viewport,
    enforce_hit_test_guard,
    ensure_elem_in_viewport,
    probe_active_input_state,
    probe_click_target,
    probe_scroll_state,
    summarize_scroll_probe,
    summarize_type_verification,
    sync_snapshot_after_auto_scroll,
    wait_for_scroll_settle,
)
from .core.clock import Clock, DEFAULT_CLOCK
from .core.human_input import HumanInput, is_fast_mode, parse_modifiers
from .core.pacing import (
    advance_pacing_snapshot,
    calculate_reading_delay,
    compute_burst_throttle_wait,
    compute_soft_enforced_rest,
    gauss_delay,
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
from .snapshot import probe_live_backend_node_bounds, resolve_ref_target
from .state_store import ProfileStateStore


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
        in_batch: bool = False,
    ) -> float:
        """Apply pacing policy:
        - `none` / `brisk` / `fast`: 0s artificial inter-step wait (keeps micro-humanization inside actions);
        - `auto` inside a planned `batch`: crisp human inter-step beat (~0.09-0.24s) without stacking
          cross-process burst penalties between steps of the same workflow;
        - `auto` standalone: skips redundant sleep after LLM thinking pauses (>=1.5s) while throttling bursts;
        - `stealth`: full burst throttle + soft rest + subtle reading-dwell cadence.
        """
        if pace in {"none", "brisk"} or fast:
            return 0.0
        if in_batch and pace == "auto":
            beat = round(gauss_delay(0.065, 0.115, rng=self._rng), 3)
            if beat > 0:
                await self._sleep_fn(beat)
            return beat
        state = store.load_state()
        now_ts = float(self._clock.now().timestamp())
        elapsed = (
            max(0.0, now_ts - float(state.pacing.last_action_at_utc))
            if state.pacing.last_action_at_utc > 0.0
            else 999.0
        )
        # In interactive `auto` mode, an LLM turn pause (>=1.2s) already happened — never stack artificial stalls.
        if pace == "auto" and elapsed >= 1.2:
            return 0.0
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

    async def _refresh_drifted_elem_bounds(
        self,
        session: RawCdpSession,
        store: ProfileStateStore,
        elem: SnapshotElement,
        live_fence: dict[str, Any] | None,
    ) -> SnapshotElement:
        """Refresh live viewport bounds on every `@eN` action so dynamic DOM reflows or small scrolls never drift."""
        if elem.backend_node_id > 0:
            fresh_box, detached = await probe_live_backend_node_bounds(session, elem.backend_node_id)
            if detached:
                raise TargetNotFoundError(
                    f"Target {elem.ref} is no longer attached to the live DOM; run `oone-browser snapshot` to refresh.",
                    code=ErrorCode.STALE_TARGET,
                    details={"ref": elem.ref, "reason": "dom_detached", "stale_ref": True, "backend_node_id": elem.backend_node_id},
                )
            if fresh_box is not None:
                return elem.model_copy(update={"bounds": fresh_box})
        if not live_fence:
            return elem
        snap = store.load_snapshot(target_id=session.tab_id) or store.load_snapshot()
        if snap is None:
            return elem
        dsx = float(live_fence.get("scroll_x") or 0.0) - float(snap.scroll_x or 0.0)
        dsy = float(live_fence.get("scroll_y") or 0.0) - float(snap.scroll_y or 0.0)
        if abs(dsx) < 2.0 and abs(dsy) < 2.0:
            return elem
        b = elem.bounds
        shifted = b.model_copy(
            update={
                "x": round(b.x - dsx, 1),
                "y": round(b.y - dsy, 1),
                "center_x": round(b.center_x - dsx, 1),
                "center_y": round(b.center_y - dsy, 1),
            }
        )
        return elem.model_copy(update={"bounds": shifted})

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
        profile: str = "default",
        fast: bool | None = None,
    ) -> tuple[float | None, float | None, float, float, str | None, SnapshotElement | None]:
        """Validate and resolve `--ref @eN` (with page-fence + human auto-scroll + viewport clamp) or `(x, y)`."""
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
            elem = await self._refresh_drifted_elem_bounds(session, store, elem, live_fence)
            eff_fast = is_fast_mode(fast)
            elem, live_fence, scrolled = await ensure_elem_in_viewport(
                session, elem, live_fence,
                allow_offscreen_ref=allow_offscreen_ref,
                make_human_input=lambda: self._make_human_input(session, fast=eff_fast, profile=profile, command="scroll"),
                refresh_fn=lambda e, f: self._refresh_drifted_elem_bounds(session, store, e, f),
                read_fence_fn=read_page_fence,
                fast=eff_fast, sleep_fn=self._sleep_fn,
            )
            if scrolled:
                sync_snapshot_after_auto_scroll(store, session.tab_id, live_fence)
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
        in_batch: bool = False,
        before_x: float | None = None,
        before_y: float | None = None,
        run_fn: Callable[[HumanInput], Awaitable[tuple[dict[str, Any], float | None, float | None]]],
    ) -> tuple[dict[str, Any], float, dict[str, Any]]:
        """Shared control-gate, pacing, observer, tab-diff, and suppression-lease wrapper."""
        eff_fast = is_fast_mode(fast) or (pace == "none")
        await enforce_control_gate(self._control_gate, profile=profile, command=command)

        paced_wait = await self._apply_pre_pace(store, pace=pace, fast=eff_fast, in_batch=in_batch)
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
        before_tabs = await self._list_page_target_ids(session) if (track_tabs and not in_batch) else []
        self._notify_action(command, overlay_label)
        lease = None if in_batch else store.acquire_suppression_lease(reason=command, ttl_seconds=lease_ttl)
        try:
            hi = self._make_human_input(session, fast=eff_fast, profile=profile, command=command)
            result_data, after_x, after_y = await run_fn(hi)
            if track_tabs and not in_batch:
                after_tabs = await self._list_page_target_ids(session)
                result_data["page_tab_count"] = len(after_tabs)
                result_data["new_tabs_opened"] = [tid for tid in after_tabs if tid not in before_tabs]
            pacing_info = {} if in_batch else self._commit_after_action(store, session, fast=eff_fast)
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
            if lease is not None:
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
        hold_ms: int = 0,
        jitter: bool = True,
        force: bool = False,
        pace: PaceMode = "auto",
        in_batch: bool = False,
        fast: bool | None = None,
        visibility: WindowVisibilityState = "unknown",
        ownership: OwnershipMode = "none",
    ) -> tuple[dict[str, Any], float, dict[str, Any]]:
        rx, ry, width, height, resolved_ref, resolved_elem = await self._resolve_target_box(
            session, store, x=x, y=y, ref=ref, width=width, height=height, required=True,
            partial_coords_msg="Provide either --ref @eN or both --x and --y.",
            negative_coords_msg="Click coordinates and box dimensions must be non-negative.",
            allow_offscreen_ref=force, profile=profile, fast=(True if pace == "none" else fast),
        )
        assert rx is not None and ry is not None
        if click_count < 1 or click_count > 3:
            raise InvalidArgsError("click_count must be between 1 and 3.")
        hold_val = int(hold_ms or 0)
        if hold_val < 0 or hold_val > 15000:
            raise InvalidArgsError("hold_ms must be between 0 and 15000.")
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
            hit_meta = enforce_hit_test_guard(hit, x=rx, y=ry, ref=resolved_ref, force=force, action_noun="click")
            tx, ty = await hi.click(
                rx, ry, width=width, height=height, button=button, click_count=click_count,
                hold_ms=hold_val, jitter=jitter, focus=True,
            )
            repeated_zero_jitter = store.check_and_record_click_point(tx, ty, no_jitter=(not jitter))
            result_data: dict[str, Any] = {"x": tx, "y": ty, "button": button, "click_count": click_count}
            if hold_val > 0:
                result_data["hold_ms"] = hold_val
            if resolved_ref is not None:
                result_data["ref"] = resolved_ref
            if repeated_zero_jitter:
                result_data["zero_jitter_warning"] = True
            if hit_meta is not None:
                result_data["hit_test"] = hit_meta
            return result_data, tx, ty

        verb = "正在长按" if hold_val > 0 else "正在点击"
        return await self._execute_guarded_action(
            session, store, profile=profile, command="click",
            overlay_label=f"{verb} {resolved_ref}" if resolved_ref else f"{verb}目标",
            pace=pace, fast=fast, visibility=visibility, ownership=ownership,
            lease_ttl=max(60.0, 30.0 + hold_val / 1000.0),
            track_tabs=True, in_batch=in_batch, before_x=float(rx), before_y=float(ry), run_fn=_do_click,
        )

    async def drag(
        self, session: RawCdpSession, store: ProfileStateStore, *, profile: str,
        ref: str | None = None, x: float | None = None, y: float | None = None,
        width: float = 0.0, height: float = 0.0, to_ref: str | None = None,
        to_pos: Literal["center", "left", "right", "top", "bottom"] = "center",
        to_x: float | None = None, to_y: float | None = None, dx: float | None = None, dy: float | None = None,
        button: Literal["left", "right", "middle"] = "left", steps: int | None = None,
        duration_ms: int | None = None, hold_before_ms: int = 0, settle_ms: int = 0,
        mode: Literal["auto", "mouse", "html5"] = "auto", cancel_on_fail: bool = False,
        jitter: bool = True, overshoot: bool = True, force: bool = False,
        pace: PaceMode = "auto", in_batch: bool = False, fast: bool | None = None,
        visibility: WindowVisibilityState = "unknown", ownership: OwnershipMode = "none",
    ) -> tuple[dict[str, Any], float, dict[str, Any]]:
        endpoints = await resolve_drag_endpoints(
            self, session, store, ref=ref, x=x, y=y, width=width, height=height,
            to_ref=to_ref, to_pos=to_pos, to_x=to_x, to_y=to_y, dx=dx, dy=dy,
            hold_before_ms=hold_before_ms, settle_ms=settle_ms, mode=mode, force=force,
        )
        return await self._execute_guarded_action(
            session, store, profile=profile, command="drag",
            overlay_label=f"正在拖拽 {endpoints['ref']}" if endpoints.get("ref") else "正在拖拽目标",
            pace=pace, fast=fast, visibility=visibility, ownership=ownership,
            lease_ttl=max(60.0, 30.0 + float((duration_ms or 1000) + hold_before_ms + settle_ms) / 1000.0),
            track_tabs=True, in_batch=in_batch, before_x=float(endpoints["from_x"]), before_y=float(endpoints["from_y"]),
            run_fn=lambda hi: run_drag_with_probe(
                session, hi, endpoints, button=button, steps=steps, duration_ms=duration_ms,
                hold_before_ms=hold_before_ms, settle_ms=settle_ms, mode=mode,
                cancel_on_fail=cancel_on_fail, jitter=jitter, overshoot=overshoot, force=force,
            ),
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
        in_batch: bool = False,
        fast: bool | None = None,
        visibility: WindowVisibilityState = "unknown",
        ownership: OwnershipMode = "none",
    ) -> tuple[dict[str, Any], float, dict[str, Any]]:
        rx, ry, width, height, resolved_ref, resolved_elem = await self._resolve_target_box(
            session, store, x=x, y=y, ref=ref, width=width, height=height, required=False,
            partial_coords_msg="Both --x and --y must be provided together when focusing before typing.",
            negative_coords_msg="Coordinates and box dimensions must be non-negative.",
            allow_offscreen_ref=force, profile=profile, fast=(True if pace == "none" else fast),
        )
        if not force and resolved_elem is not None and resolved_elem.disabled:
            raise TargetNotFoundError(
                f"Target {resolved_elem.ref} ({resolved_elem.role} {resolved_elem.name!r}) is disabled; refusing type (pass --force to override).",
                code=ErrorCode.ELEMENT_DISABLED,
                details={"ref": resolved_elem.ref, "role": resolved_elem.role, "name": resolved_elem.name, "reason": "snapshot_disabled"},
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
            data.update(summarize_type_verification(before_input, after_input, text=text, clear_first=clear_first))
            return (data, clicked_coords[0] if clicked_coords else None, clicked_coords[1] if clicked_coords else None)

        return await self._execute_guarded_action(
            session, store, profile=profile, command="type",
            overlay_label=f"正在输入到 {resolved_ref}" if resolved_ref else "正在输入文本",
            pace=pace, fast=fast, visibility=visibility, ownership=ownership,
            lease_ttl=120.0, track_tabs=True, in_batch=in_batch, before_x=rx, before_y=ry, run_fn=_do_type,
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
        in_batch: bool = False,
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
            lease_ttl=60.0, track_tabs=True, in_batch=in_batch, run_fn=_do_key,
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
        in_batch: bool = False,
        fast: bool | None = None,
        visibility: WindowVisibilityState = "unknown",
        ownership: OwnershipMode = "none",
    ) -> tuple[dict[str, Any], float, dict[str, Any]]:
        rx, ry, width, height, resolved_ref, _resolved_elem = await self._resolve_target_box(
            session, store, x=x, y=y, ref=ref, width=width, height=height, required=False,
            partial_coords_msg="Both --x and --y must be provided together when targeting a scroll box.",
            negative_coords_msg="Scroll coordinates and box dimensions must be non-negative.",
            profile=profile, fast=fast,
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
            after_scroll = await wait_for_scroll_settle(
                session, x=probe_x, y=probe_y, fast=is_fast_mode(fast), sleep_fn=self._sleep_fn
            )
            data: dict[str, Any] = {
                "delta_y": scrolled,
                "requested_delta_y": scrolled,
                "cursor": list(session.cursor_pos) if session.cursor_pos else None,
            }
            data.update(summarize_scroll_probe(before_scroll, after_scroll, requested_delta_y=scrolled))
            if resolved_ref is not None:
                data["ref"] = resolved_ref
            return data, None, None

        return await self._execute_guarded_action(
            session, store, profile=profile, command="scroll", overlay_label="正在滚动页面",
            pace=pace, fast=fast, visibility=visibility, ownership=ownership,
            lease_ttl=60.0, track_tabs=False, in_batch=in_batch, before_x=rx, before_y=ry, run_fn=_do_scroll,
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
        in_batch: bool = False,
        fast: bool | None = None,
        visibility: WindowVisibilityState = "unknown",
        ownership: OwnershipMode = "none",
    ) -> tuple[dict[str, Any], float, dict[str, Any]]:
        """Move cursor humanly to `@eN` or `(x, y)` without clicking (reveals hover menus/tooltips)."""
        rx, ry, _w, _h, resolved_ref, _el = await self._resolve_target_box(
            session, store, x=x, y=y, ref=ref, width=width, height=height, required=True,
            partial_coords_msg="Provide either --ref @eN or both --x and --y.",
            negative_coords_msg="Hover coordinates must be non-negative.",
            profile=profile, fast=fast,
        )
        assert rx is not None and ry is not None
        dwell_clamped = max(0, min(3000, int(dwell_ms or 0)))

        async def _do_hover(hi: HumanInput) -> tuple[dict[str, Any], float | None, float | None]:
            async with hi.ensure_input_focus():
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
            lease_ttl=30.0, track_tabs=False, in_batch=in_batch, before_x=rx, before_y=ry, run_fn=_do_hover,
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
