"""Human-paced interaction, batch execution, and pacing wait domain service mixin."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal

from ..action_drag import validate_drag_args
from ..actions import ActionExecutor
from ..batch import execute_batch_on_session, parse_batch_steps
from ..errors import InvalidArgsError
from ..hooks import enforce_control_gate
from ..models import (
    BatchStep,
    CommandResponse,
    DialogPolicy,
    OwnershipMode,
    PaceMode,
    PauseBehavior,
    WindowVisibilityState,
)
from ..recipe_recorder import append_recorded_step, is_recording_active
from ..snapshot import normalize_ref_token
from ..snapshot_delta import capture_inline_snapshot_diff
from ..state_store import ProfileStateStore


class ActionServiceMixin:
    """Human-paced `click`, `type_text`, `press_key`, `scroll`, `batch`, and `wait` operations."""

    def _maybe_record_action(
        self: Any,
        profile: str,
        store: ProfileStateStore,
        *,
        op: str,
        ref: str | None = None,
        clear_first: bool = False,
        newline_mode: str = "shift-enter",
        key: str | None = None,
        modifiers: str | list[str] | None = None,
        delta_y: float | None = None,
    ) -> None:
        if not is_recording_active(self._paths, profile):
            return
        matched_el = None
        if ref is not None:
            snap = store.load_snapshot()
            if snap is not None:
                norm = normalize_ref_token(ref)
                matched_el = next((el for el in snap.elements if el.ref == norm), None)
        append_recorded_step(
            self._paths,
            profile,
            op=op,
            element=matched_el,
            clear_first=clear_first,
            newline_mode=newline_mode,
            key=key,
            modifiers=modifiers,
            delta_y=delta_y,
        )

    async def _run_attached_action(
        self: Any,
        *,
        command: str,
        profile: str,
        cdp_http: str | None,
        port: int | None,
        target_id: str | None = None,
        on_pause: PauseBehavior,
        pause_wait_timeout: float,
        dialog_policy: DialogPolicy | None,
        action_fn: Callable[
            [Any, ProfileStateStore, WindowVisibilityState, OwnershipMode, ActionExecutor],
            Awaitable[tuple[dict[str, Any], float, dict[str, Any]]],
        ],
        pre_validate: Callable[[], None] | None = None,
        include_page_count: bool = False,
        with_diff: bool = False,
        record_meta: dict[str, Any] | None = None,
    ) -> CommandResponse:
        async def _op():
            if pre_validate is not None:
                pre_validate()
            pre_store = self.get_store(profile)
            await enforce_control_gate(self._control_gate_for(pre_store), profile=profile, command=command)
            async with self._sessions.attached_session(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                target_id=target_id,
                dialog_policy=dialog_policy,
            ) as (store, _state, host, session, own):
                vis = await host.async_get_window_visibility_state(session=session)
                executor = self._make_executor(store, profile=profile)
                data, paced_wait, pacing_info = await action_fn(session, store, vis, own, executor)
                if record_meta is not None:
                    self._maybe_record_action(profile, store, **record_meta)
                if include_page_count:
                    page_count, win_count = await self._sessions.collect_runtime_counts(session, host)
                    data["page_tab_count"] = page_count
                    data["window_count"] = win_count
                else:
                    page_count = 1
                    data["window_count"] = await host.async_count_visible_windows(session=session)
                if with_diff:
                    if not include_page_count:
                        page_count = len(await session.get_page_targets())
                    data["diff"] = await capture_inline_snapshot_diff(
                        session,
                        store,
                        page_tab_count=page_count,
                        clock=self._clock,
                    )
                self._record_session_flags(data, session)
                return data, vis, own, paced_wait, pacing_info

        return await self._run_command(
            command=command,
            profile=profile,
            use_lock=True,
            fn=_op,
            on_pause=on_pause,
            pause_wait_timeout=pause_wait_timeout,
            cdp_http=cdp_http,
            port=port,
        )

    async def click(
        self: Any,
        *,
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
        fast: bool | None = None,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        target_id: str | None = None,
        on_pause: PauseBehavior = "fail",
        pause_wait_timeout: float = 600.0,
        dialog_policy: DialogPolicy | None = None,
        with_diff: bool = False,
    ) -> CommandResponse:
        def _validate_click_args() -> None:
            if ref is not None and (x is not None or y is not None):
                raise InvalidArgsError("Provide either --ref or (--x, --y), not both.")
            if ref is None and (x is None or y is None):
                raise InvalidArgsError("Provide either --ref @eN or both --x and --y.")

        return await self._run_attached_action(
            command="click",
            profile=profile,
            cdp_http=cdp_http,
            port=port,
            target_id=target_id,
            on_pause=on_pause,
            pause_wait_timeout=pause_wait_timeout,
            dialog_policy=dialog_policy,
            pre_validate=_validate_click_args,
            with_diff=with_diff,
            record_meta={"op": "click", "ref": ref},
            action_fn=lambda session, store, vis, own, executor: executor.click(
                session,
                store,
                profile=profile,
                x=x,
                y=y,
                ref=ref,
                width=width,
                height=height,
                button=button,
                click_count=click_count,
                hold_ms=hold_ms,
                jitter=jitter,
                force=force,
                pace=pace,
                fast=fast,
                visibility=vis,
                ownership=own,
            ),
        )

    async def drag(
        self: Any,
        *,
        ref: str | None = None,
        x: float | None = None,
        y: float | None = None,
        to_ref: str | None = None,
        to_pos: Literal["center", "left", "right", "top", "bottom"] = "center",
        to_x: float | None = None,
        to_y: float | None = None,
        dx: float | None = None,
        dy: float | None = None,
        width: float = 0.0,
        height: float = 0.0,
        button: Literal["left", "right", "middle"] = "left",
        steps: int | None = None,
        duration_ms: int | None = None,
        hold_before_ms: int = 0,
        settle_ms: int = 0,
        mode: Literal["auto", "mouse", "html5"] = "auto",
        cancel_on_fail: bool = False,
        jitter: bool = True,
        overshoot: bool = True,
        force: bool = False,
        pace: PaceMode = "auto",
        fast: bool | None = None,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        target_id: str | None = None,
        on_pause: PauseBehavior = "fail",
        pause_wait_timeout: float = 600.0,
        dialog_policy: DialogPolicy | None = None,
        with_diff: bool = False,
    ) -> CommandResponse:
        return await self._run_attached_action(
            command="drag",
            profile=profile,
            cdp_http=cdp_http,
            port=port,
            target_id=target_id,
            on_pause=on_pause,
            pause_wait_timeout=pause_wait_timeout,
            dialog_policy=dialog_policy,
            with_diff=with_diff,
            pre_validate=lambda: validate_drag_args(
                ref=ref, x=x, y=y, to_ref=to_ref, to_x=to_x, to_y=to_y, dx=dx, dy=dy,
                to_pos=to_pos, hold_before_ms=hold_before_ms, settle_ms=settle_ms, mode=mode,
            ),
            action_fn=lambda session, store, vis, own, executor: executor.drag(
                session,
                store,
                profile=profile,
                ref=ref,
                x=x,
                y=y,
                width=width,
                height=height,
                to_ref=to_ref,
                to_pos=to_pos,
                to_x=to_x,
                to_y=to_y,
                dx=dx,
                dy=dy,
                button=button,
                steps=steps,
                duration_ms=duration_ms,
                hold_before_ms=hold_before_ms,
                settle_ms=settle_ms,
                mode=mode,
                cancel_on_fail=cancel_on_fail,
                jitter=jitter,
                overshoot=overshoot,
                force=force,
                pace=pace,
                fast=fast,
                visibility=vis,
                ownership=own,
            ),
        )

    async def hover(
        self: Any,
        *,
        x: float | None = None,
        y: float | None = None,
        ref: str | None = None,
        width: float = 0.0,
        height: float = 0.0,
        dwell_ms: int = 0,
        pace: PaceMode = "auto",
        fast: bool | None = None,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        target_id: str | None = None,
        on_pause: PauseBehavior = "fail",
        pause_wait_timeout: float = 600.0,
        dialog_policy: DialogPolicy | None = None,
    ) -> CommandResponse:
        def _validate_hover_args() -> None:
            if ref is not None and (x is not None or y is not None):
                raise InvalidArgsError("Provide either --ref or (--x, --y), not both.")
            if ref is None and (x is None or y is None):
                raise InvalidArgsError("Provide either --ref @eN or both --x and --y.")

        return await self._run_attached_action(
            command="hover",
            profile=profile,
            cdp_http=cdp_http,
            port=port,
            target_id=target_id,
            on_pause=on_pause,
            pause_wait_timeout=pause_wait_timeout,
            dialog_policy=dialog_policy,
            pre_validate=_validate_hover_args,
            action_fn=lambda session, store, vis, own, executor: executor.hover(
                session, store, profile=profile, x=x, y=y, ref=ref, width=width, height=height,
                dwell_ms=dwell_ms, pace=pace, fast=fast, visibility=vis, ownership=own,
            ),
        )

    async def type_text(
        self: Any,
        *,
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
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        target_id: str | None = None,
        on_pause: PauseBehavior = "fail",
        pause_wait_timeout: float = 600.0,
        dialog_policy: DialogPolicy | None = None,
        with_diff: bool = False,
    ) -> CommandResponse:
        return await self._run_attached_action(
            command="type",
            profile=profile,
            cdp_http=cdp_http,
            port=port,
            target_id=target_id,
            on_pause=on_pause,
            pause_wait_timeout=pause_wait_timeout,
            dialog_policy=dialog_policy,
            with_diff=with_diff,
            record_meta={"op": "type", "ref": ref, "clear_first": clear_first, "newline_mode": newline_mode},
            action_fn=lambda session, store, vis, own, executor: executor.type_text(
                session,
                store,
                profile=profile,
                text=text,
                x=x,
                y=y,
                ref=ref,
                width=width,
                height=height,
                clear_first=clear_first,
                newline_mode=newline_mode,
                force=force,
                pace=pace,
                fast=fast,
                visibility=vis,
                ownership=own,
            ),
        )

    async def press_key(
        self: Any,
        *,
        key: str,
        modifiers: str | list[str] | None = None,
        pace: PaceMode = "auto",
        fast: bool | None = None,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        target_id: str | None = None,
        on_pause: PauseBehavior = "fail",
        pause_wait_timeout: float = 600.0,
        dialog_policy: DialogPolicy | None = None,
        with_diff: bool = False,
    ) -> CommandResponse:
        return await self._run_attached_action(
            command="key",
            profile=profile,
            cdp_http=cdp_http,
            port=port,
            target_id=target_id,
            on_pause=on_pause,
            pause_wait_timeout=pause_wait_timeout,
            dialog_policy=dialog_policy,
            with_diff=with_diff,
            record_meta={"op": "key", "key": key, "modifiers": modifiers},
            action_fn=lambda session, store, vis, own, executor: executor.press_key(
                session,
                store,
                profile=profile,
                key=key,
                modifiers=modifiers,
                pace=pace,
                fast=fast,
                visibility=vis,
                ownership=own,
            ),
        )

    async def scroll(
        self: Any,
        *,
        delta_y: float,
        x: float | None = None,
        y: float | None = None,
        ref: str | None = None,
        width: float = 0.0,
        height: float = 0.0,
        steps: int | None = None,
        pace: PaceMode = "auto",
        fast: bool | None = None,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        target_id: str | None = None,
        on_pause: PauseBehavior = "fail",
        pause_wait_timeout: float = 600.0,
        dialog_policy: DialogPolicy | None = None,
        with_diff: bool = False,
    ) -> CommandResponse:
        return await self._run_attached_action(
            command="scroll",
            profile=profile,
            cdp_http=cdp_http,
            port=port,
            target_id=target_id,
            on_pause=on_pause,
            pause_wait_timeout=pause_wait_timeout,
            dialog_policy=dialog_policy,
            include_page_count=True,
            with_diff=with_diff,
            record_meta={"op": "scroll", "ref": ref, "delta_y": delta_y},
            action_fn=lambda session, store, vis, own, executor: executor.scroll(
                session,
                store,
                profile=profile,
                delta_y=delta_y,
                x=x,
                y=y,
                ref=ref,
                width=width,
                height=height,
                steps=steps,
                pace=pace,
                fast=fast,
                visibility=vis,
                ownership=own,
            ),
        )

    async def batch(
        self: Any,
        steps: str | Sequence[dict[str, Any] | BatchStep],
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        target_id: str | None = None,
        stop_on_error: bool = True,
        fast: bool | None = None,
        on_pause: PauseBehavior = "fail",
        pause_wait_timeout: float = 600.0,
        dialog_policy: DialogPolicy | None = None,
        with_diff: bool = False,
    ) -> CommandResponse:
        """Execute multiple validated steps over one CDP session and one profile lock."""
        async def _op():
            parsed = parse_batch_steps(steps)
            pre_store = self.get_store(profile)
            await enforce_control_gate(self._control_gate_for(pre_store), profile=profile, command="batch")
            async with self._sessions.attached_session(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                target_id=target_id,
                dialog_policy=dialog_policy,
            ) as (store, _state, host, session, own):
                vis = await host.async_get_window_visibility_state(session=session)
                self._overlay.notify_action(profile, "batch", label="正在批量执行")
                executor = self._make_executor(store, profile=profile)
                data, paced_wait, pacing_info = await execute_batch_on_session(
                    session,
                    store,
                    host,
                    executor,
                    self._paths.screenshots_dir(profile),
                    parsed,
                    profile=profile,
                    fast=fast,
                    visibility=vis,
                    ownership=own,
                    stop_on_error=stop_on_error,
                    clock=self._clock,
                )
                if with_diff:
                    data["diff"] = await capture_inline_snapshot_diff(
                        session,
                        store,
                        page_tab_count=int(data.get("page_tab_count") or 1),
                        clock=self._clock,
                    )
                self._record_session_flags(data, session)
                return data, vis, own, paced_wait, pacing_info

        return await self._run_command(
            command="batch",
            profile=profile,
            use_lock=True,
            fn=_op,
            on_pause=on_pause,
            pause_wait_timeout=pause_wait_timeout,
            cdp_http=cdp_http,
            port=port,
        )

    async def wait(
        self: Any,
        *,
        seconds: float | None = None,
        reading_chars: int | None = None,
        cooldown: bool = False,
        reset_pacing: bool = False,
        dry_run: bool = False,
        fast: bool | None = None,
        profile: str = "default",
    ) -> CommandResponse:
        async def _op():
            store = self.get_store(profile)
            state = store.load_state()
            executor = self._make_executor(store)
            data = await executor.wait(
                store,
                profile=profile,
                seconds=seconds,
                reading_chars=reading_chars,
                cooldown=cooldown,
                reset_pacing=reset_pacing,
                dry_run=dry_run,
                fast=fast,
            )
            return data, "unknown", state.ownership, float(data.get("slept_seconds") or 0.0), None

        return await self._run_command(command="wait", profile=profile, use_lock=False, fn=_op)
