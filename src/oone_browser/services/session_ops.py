"""Session lifecycle, navigation, and page-perception domain service mixin."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Any

from ..hooks import ActionEvent, enforce_control_gate
from ..models import CommandResponse, DialogPolicy, PauseBehavior
from ..overlay import is_auto_overlay_enabled
from ..page_read import read_page_text, wait_for_page_change
from ..screenshot import ImageFormat, capture_screenshot
from ..snapshot import capture_ax_snapshot, serialize_snapshot_output


class SessionServiceMixin:
    """Session lifecycle (`start`/`status`/`show`/`stop`/`tabs`/`tab`/`navigate`) & perception (`snapshot`/`read`/`screenshot`)."""

    async def start(
        self: Any,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        url: str | None = None,
        resume_last_url: bool = False,
        attach_only: bool = False,
        managed_only: bool = False,
        browser_exe: str | None = None,
        wait_timeout: float = 10.0,
        new_tab: bool = False,
        allow_url_new_tab: bool = False,
        overlay: bool | None = None,
        persist_overlay_opt_out: bool = True,
    ) -> CommandResponse:
        async def _op():
            data, vis, own = await self._sessions.start(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                url=url,
                resume_last_url=resume_last_url,
                attach_only=attach_only,
                managed_only=managed_only,
                browser_exe=browser_exe,
                wait_timeout=wait_timeout,
                new_tab=new_tab,
                allow_url_new_tab=allow_url_new_tab,
            )
            want_overlay = is_auto_overlay_enabled(overlay if overlay is not None else self._auto_overlay)
            opt_out_flag = self._paths.overlay_disabled_flag_path(profile)
            if overlay is False:
                if persist_overlay_opt_out:
                    with suppress(OSError):
                        opt_out_flag.touch()
            else:
                with suppress(OSError):
                    opt_out_flag.unlink(missing_ok=True)
            if want_overlay:
                cdp_port_val = int(data.get("cdp_port") or 0)
                target_pids = self._resolve_overlay_target_pids(profile, cdp_port_val)
                ov_state = await asyncio.to_thread(
                    self._overlay.start,
                    profile=profile,
                    cdp_port=cdp_port_val,
                    target_pids=target_pids,
                )
                data["overlay"] = ov_state
                self._push_overlay_viewport(profile, data.get("viewport"))
                self._overlay.notify_action(profile, "start", label="Agent 已连接")
            await self._observer.emit(
                ActionEvent(
                    event_type="session.started",
                    profile=profile,
                    command="start",
                    visibility=vis,
                    ownership=own,
                    ok=True,
                )
            )
            return data, vis, own, 0.0, None

        return await self._run_command(command="start", profile=profile, use_lock=True, fn=_op)

    async def status(
        self: Any,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        target_id: str | None = None,
    ) -> CommandResponse:
        async def _op():
            data, vis, own = await self._sessions.status(
                profile=profile, cdp_http=cdp_http, port=port, target_id=target_id
            )
            return data, vis, own, 0.0, None

        return await self._run_command(command="status", profile=profile, use_lock=False, fn=_op)

    async def show(
        self: Any,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
    ) -> CommandResponse:
        async def _op():
            data, vis, own = await self._sessions.show(profile=profile, cdp_http=cdp_http, port=port)
            if vis in {"visible_foreground", "visible_unfocused"} and not self._paths.overlay_disabled_flag_path(profile).is_file():
                from ..overlay.protocol import resolve_overlay_hold_seconds

                await self._ensure_overlay_for_command(profile, cdp_http=cdp_http, port=port)
                self._overlay.notify_lease(
                    profile, active=False, waiting=False, hold_seconds=resolve_overlay_hold_seconds()
                )
            await self._observer.emit(
                ActionEvent(
                    event_type="visibility.changed",
                    profile=profile,
                    command="show",
                    visibility=vis,
                    ownership=own,
                    ok=bool(data.get("shown")),
                )
            )
            return data, vis, own, 0.0, None

        return await self._run_command(command="show", profile=profile, use_lock=True, fn=_op)

    async def stop(
        self: Any,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        force: bool = False,
        include_external: bool = False,
    ) -> CommandResponse:
        async def _op():
            with suppress(OSError):
                self._paths.overlay_disabled_flag_path(profile).unlink(missing_ok=True)
            await asyncio.to_thread(self._overlay.stop, profile)
            data, vis, own = await self._sessions.stop(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                force=force,
                include_external=include_external,
            )
            await self._observer.emit(
                ActionEvent(
                    event_type="session.stopped",
                    profile=profile,
                    command="stop",
                    visibility=vis,
                    ownership=own,
                    ok=True,
                )
            )
            return data, vis, own, 0.0, None

        return await self._run_command(command="stop", profile=profile, use_lock=True, fn=_op)

    async def tabs(
        self: Any,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
    ) -> CommandResponse:
        async def _op():
            from ..paths import split_space_profile_name
            from ..space_manager import collect_space_target_ids, get_space_record

            data, vis, own = await self._sessions.list_tabs(profile=profile, cdp_http=cdp_http, port=port)
            _, space_name = split_space_profile_name(profile)
            rec = get_space_record(self._paths, profile) if space_name else None
            if rec and isinstance(data.get("tabs"), list):
                win_id = rec.get("window_id")
                cdp_h = str(rec.get("cdp_http") or "")
                cdp_p = int(rec.get("cdp_port") or 0)
                if cdp_h and cdp_p > 0:
                    async with self._sessions.browser_session(profile=profile, cdp_http=cdp_h, cdp_port=cdp_p) as sess:
                        allowed = await collect_space_target_ids(
                            sess, window_id=win_id, recorded_target_ids=list(rec.get("target_ids") or ())
                        )
                    allowed_ids = {str(p.get("targetId") or "") for p in allowed}
                    if allowed_ids:
                        filtered = [t for t in data["tabs"] if str(t.get("target_id") or "") in allowed_ids]
                        data["tabs"] = filtered
                        data["count"] = len(filtered)
                data["space"] = space_name
                data["window_id"] = win_id
            return data, vis, own, 0.0, None

        return await self._run_command(command="tabs", profile=profile, use_lock=False, fn=_op)

    async def profiles(self: Any, *, profile: str = "default") -> CommandResponse:
        """Pure read-only inventory of local profiles, live ports, persistent login state, and active spaces."""
        async def _op():
            from ..profile_inventory import list_local_profiles

            data = await asyncio.to_thread(
                list_local_profiles, self._paths, listening_pids_fn=self._listening_pids_fn
            )
            return data, "unknown", "none", 0.0, None

        return await self._run_command(command="profiles", profile=profile, use_lock=False, fn=_op)

    async def space_start(
        self: Any,
        name: str,
        *,
        profile: str = "default",
        url: str | None = None,
        cdp_http: str | None = None,
        port: int | None = None,
        attach_only: bool = False,
        managed_only: bool = False,
        browser_exe: str | None = None,
        wait_timeout: float = 10.0,
        overlay: bool | None = None,
    ) -> CommandResponse:
        """Create or reuse an isolated browser window Space on one shared Chrome instance."""
        async def _op():
            from ..space_manager import start_or_reuse_space

            data = await start_or_reuse_space(
                self,
                name=name,
                host_profile=profile,
                url=url,
                cdp_http=cdp_http,
                port=port,
                attach_only=attach_only,
                managed_only=managed_only,
                browser_exe=browser_exe,
                wait_timeout=wait_timeout,
                overlay=overlay,
            )
            return data, "visible_foreground", "external", 0.0, None

        return await self._run_command(command="space_start", profile=profile, use_lock=False, fn=_op)

    async def spaces(self: Any, *, profile: str = "default") -> CommandResponse:
        """List active multi-window Spaces under the host profile."""
        async def _op():
            from ..space_manager import list_spaces

            data = await list_spaces(self, host_profile=profile)
            return data, "unknown", "none", 0.0, None

        return await self._run_command(command="spaces", profile=profile, use_lock=False, fn=_op)

    async def space_finish(
        self: Any,
        name: str,
        *,
        profile: str = "default",
        keep: bool = False,
    ) -> CommandResponse:
        """Close only this Space's window/tabs (unless keep=True) and stop its overlay."""
        async def _op():
            from ..space_manager import finish_space

            data = await finish_space(self, name=name, host_profile=profile, keep=keep)
            return data, "unknown", "none", 0.0, None

        return await self._run_command(command="space_finish", profile=profile, use_lock=False, fn=_op)

    async def select_tab(
        self: Any,
        target_id: str,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
    ) -> CommandResponse:
        async def _op():
            data, vis, own = await self._sessions.select_tab(
                target_id,
                profile=profile,
                cdp_http=cdp_http,
                port=port,
            )
            return data, vis, own, 0.0, None

        return await self._run_command(command="tab", profile=profile, use_lock=True, fn=_op)

    async def close_tab(
        self: Any,
        target_id: str | None = None,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
    ) -> CommandResponse:
        async def _op():
            data, vis, own = await self._sessions.close_tab(
                target_id,
                profile=profile,
                cdp_http=cdp_http,
                port=port,
            )
            return data, vis, own, 0.0, None

        return await self._run_command(command="close_tab", profile=profile, use_lock=True, fn=_op)

    async def navigate(
        self: Any,
        url: str,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        target_id: str | None = None,
        new_tab: bool = False,
        allow_url_new_tab: bool = False,
        wait_seconds: float = 0.0,
        wait_timeout: float = 8.0,
        wait_until: str = "auto",
        on_pause: PauseBehavior = "fail",
        pause_wait_timeout: float = 600.0,
        dialog_policy: DialogPolicy | None = None,
    ) -> CommandResponse:
        async def _op():
            store = self.get_store(profile)
            await enforce_control_gate(self._control_gate_for(store), profile=profile, command="navigate")
            self._overlay.notify_action(profile, "navigate", label="正在打开页面")
            data, vis, own = await self._sessions.navigate(
                url,
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                target_id=target_id,
                new_tab=new_tab,
                allow_url_new_tab=allow_url_new_tab,
                wait_seconds=wait_seconds,
                wait_timeout=wait_timeout,
                wait_until=wait_until,
                quiet_tail_seconds=self._quiet_tail_seconds,
                dialog_policy=dialog_policy,
            )
            return data, vis, own, 0.0, None

        return await self._run_command(
            command="navigate",
            profile=profile,
            use_lock=True,
            fn=_op,
            on_pause=on_pause,
            pause_wait_timeout=pause_wait_timeout,
            cdp_http=cdp_http,
            port=port,
        )

    async def back(
        self: Any,
        *,
        steps: int = 1,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        target_id: str | None = None,
        wait_timeout: float = 8.0,
        wait_until: str = "auto",
        on_pause: PauseBehavior = "fail",
        pause_wait_timeout: float = 600.0,
        dialog_policy: DialogPolicy | None = None,
    ) -> CommandResponse:
        """Navigate browser tab history backward using CDP Page.navigateToHistoryEntry."""
        return await self._history_nav(
            direction="back", steps=steps, profile=profile, cdp_http=cdp_http, port=port, target_id=target_id,
            wait_timeout=wait_timeout, wait_until=wait_until, on_pause=on_pause,
            pause_wait_timeout=pause_wait_timeout, dialog_policy=dialog_policy,
        )

    async def forward(
        self: Any,
        *,
        steps: int = 1,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        target_id: str | None = None,
        wait_timeout: float = 8.0,
        wait_until: str = "auto",
        on_pause: PauseBehavior = "fail",
        pause_wait_timeout: float = 600.0,
        dialog_policy: DialogPolicy | None = None,
    ) -> CommandResponse:
        """Navigate browser tab history forward using CDP Page.navigateToHistoryEntry."""
        return await self._history_nav(
            direction="forward", steps=steps, profile=profile, cdp_http=cdp_http, port=port, target_id=target_id,
            wait_timeout=wait_timeout, wait_until=wait_until, on_pause=on_pause,
            pause_wait_timeout=pause_wait_timeout, dialog_policy=dialog_policy,
        )

    async def _history_nav(
        self: Any,
        *,
        direction: Any,
        steps: int,
        profile: str,
        cdp_http: str | None,
        port: int | None,
        target_id: str | None,
        wait_timeout: float,
        wait_until: str,
        on_pause: PauseBehavior,
        pause_wait_timeout: float,
        dialog_policy: DialogPolicy | None,
    ) -> CommandResponse:
        async def _op():
            from ..session_history import execute_session_history_nav

            store = self.get_store(profile)
            await enforce_control_gate(self._control_gate_for(store), profile=profile, command=str(direction))
            lbl = "正在后退页面" if direction == "back" else "正在前进页面"
            self._overlay.notify_action(profile, str(direction), label=lbl)
            data, vis, own = await execute_session_history_nav(
                self._sessions,
                direction=direction,
                steps=steps,
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                target_id=target_id,
                wait_timeout=wait_timeout,
                wait_until=wait_until,
                quiet_tail_seconds=self._quiet_tail_seconds,
                dialog_policy=dialog_policy,
            )
            return data, vis, own, 0.0, None

        return await self._run_command(
            command=str(direction),
            profile=profile,
            use_lock=True,
            fn=_op,
            on_pause=on_pause,
            pause_wait_timeout=pause_wait_timeout,
            cdp_http=cdp_http,
            port=port,
        )

    async def snapshot(
        self: Any,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        target_id: str | None = None,
        interactive_only: bool = True,
        include_offscreen: bool = False,
        include_elements: bool = False,
        max_elements: int = 120,
        since: str | None = None,
        region: str | dict[str, Any] | list[Any] | tuple[Any, ...] | None = None,
        selector: str | None = None,
        ref: str | None = None,
        on_pause: PauseBehavior = "fail",
        pause_wait_timeout: float = 600.0,
        dialog_policy: DialogPolicy | None = None,
    ) -> CommandResponse:
        async def _op():
            store = self.get_store(profile)
            await enforce_control_gate(self._control_gate_for(store), profile=profile, command="snapshot")
            async with self._sessions.attached_session(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                target_id=target_id,
                dialog_policy=dialog_policy,
            ) as (store, _state, host, session, own):
                vis, (page_count, win_count) = await asyncio.gather(
                    host.async_get_window_visibility_state(session=session),
                    self._sessions.collect_runtime_counts(session, host),
                )
                previous_snap = store.load_snapshot_by_id(since, target_id=session.tab_id) if since else None
                payload = await capture_ax_snapshot(
                    session,
                    interactive_only=interactive_only,
                    include_offscreen=include_offscreen,
                    max_elements=max_elements,
                    page_tab_count=page_count,
                    clock=self._clock,
                    previous_snapshot=previous_snap,
                    region=region,
                    selector=selector,
                    ref=ref,
                    store=store,
                )
                store.save_snapshot(payload)
                data = serialize_snapshot_output(
                    payload,
                    include_elements=include_elements,
                    previous_snapshot=previous_snap,
                    since_requested=since,
                )
                self._push_overlay_viewport(profile, data.get("viewport"))
                self._overlay.notify_action(profile, "snapshot", label="正在识别页面")
                data["page_tab_count"] = page_count
                data["window_count"] = win_count
                self._record_session_flags(data, session)
                return data, vis, own, 0.0, None

        return await self._run_command(
            command="snapshot",
            profile=profile,
            use_lock=True,
            fn=_op,
            on_pause=on_pause,
            pause_wait_timeout=pause_wait_timeout,
            cdp_http=cdp_http,
            port=port,
        )

    async def read(
        self: Any,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        target_id: str | None = None,
        region: str | dict[str, Any] | list[float] | None = None,
        full_page: bool = False,
        max_chars: int = 4000,
        decode_pua: bool = False,
        on_pause: PauseBehavior = "fail",
        pause_wait_timeout: float = 600.0,
        dialog_policy: DialogPolicy | None = None,
    ) -> CommandResponse:
        """Read clean visible text from a CSS viewport region or page without Runtime.enable or screenshots."""
        async def _op():
            store = self.get_store(profile)
            await enforce_control_gate(self._control_gate_for(store), profile=profile, command="read")
            async with self._sessions.attached_session(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                target_id=target_id,
                dialog_policy=dialog_policy,
            ) as (_store, _state, host, session, own):
                vis, (page_count, win_count), data = await asyncio.gather(
                    host.async_get_window_visibility_state(session=session),
                    self._sessions.collect_runtime_counts(session, host),
                    read_page_text(
                        session,
                        region=region,
                        full_page=full_page,
                        max_chars=max_chars,
                    ),
                )
                if decode_pua and data.get("pua_spans"):
                    from ..local_decode import decode_pua_spans_on_session

                    await decode_pua_spans_on_session(session, data)
                data["page_tab_count"] = page_count
                data["window_count"] = win_count
                self._record_session_flags(data, session)
                return data, vis, own, 0.0, None

        return await self._run_command(
            command="read",
            profile=profile,
            use_lock=True,
            fn=_op,
            on_pause=on_pause,
            pause_wait_timeout=pause_wait_timeout,
            cdp_http=cdp_http,
            port=port,
        )

    async def decode(
        self: Any,
        *,
        clip: str | dict[str, Any] | list[float] | None = None,
        ref: str | None = None,
        selector: str | None = None,
        file_path: str | None = None,
        digits: bool = False,
        document_coords: bool = False,
        scale: float = 2.0,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        target_id: str | None = None,
        on_pause: PauseBehavior = "fail",
        pause_wait_timeout: float = 600.0,
        dialog_policy: DialogPolicy | None = None,
    ) -> CommandResponse:
        """Locally decode encrypted numbers/PUA/Canvas/SVG regions with 0 Vision LLM tokens."""
        from pathlib import Path
        from ..errors import InvalidArgsError
        from ..local_decode import decode_image_bytes_sync, decode_page_region

        if file_path is not None:
            async def _op_file():
                p = Path(str(file_path)).expanduser().resolve()
                if not p.is_file():
                    raise InvalidArgsError(f"Image file not found: {p}")
                ext = p.suffix.lower().lstrip(".") or "png"
                data = await asyncio.to_thread(
                    decode_image_bytes_sync, p.read_bytes(), image_format=ext, digits_only=bool(digits), file_path=p
                )
                data["file"] = str(p)
                return data, "unknown", "none", 0.0, None

            return await self._run_command(command="decode", profile=profile, use_lock=False, fn=_op_file)

        async def _op():
            store = self.get_store(profile)
            await enforce_control_gate(self._control_gate_for(store), profile=profile, command="decode")
            async with self._sessions.attached_session(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                target_id=target_id,
                dialog_policy=dialog_policy,
            ) as (store_s, _state, host, session, own):
                vis = await host.async_get_window_visibility_state(session=session)
                data = await decode_page_region(
                    session,
                    store_s,
                    clip=clip,
                    ref=ref,
                    selector=selector,
                    digits=bool(digits),
                    document_coords=bool(document_coords),
                    scale=float(scale),
                )
                self._record_session_flags(data, session)
                return data, vis, own, 0.0, None

        return await self._run_command(
            command="decode",
            profile=profile,
            use_lock=True,
            fn=_op,
            on_pause=on_pause,
            pause_wait_timeout=pause_wait_timeout,
            cdp_http=cdp_http,
            port=port,
        )

    async def wait_change(
        self: Any,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        target_id: str | None = None,
        selector: str | None = None,
        region: str | dict[str, Any] | list[float] | None = None,
        baseline_text: str | None = None,
        timeout: float = 15.0,
        max_chars: int = 4000,
        on_pause: PauseBehavior = "fail",
        pause_wait_timeout: float = 600.0,
        dialog_policy: DialogPolicy | None = None,
    ) -> CommandResponse:
        """Zero-LLM isolated-world wait returning immediately when a selector/region text changes."""
        async def _op():
            store = self.get_store(profile)
            await enforce_control_gate(self._control_gate_for(store), profile=profile, command="wait_change")
            async with self._sessions.attached_session(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                target_id=target_id,
                dialog_policy=dialog_policy,
            ) as (_store, _state, host, session, own):
                vis = await host.async_get_window_visibility_state(session=session)
                data = await wait_for_page_change(
                    session,
                    selector=selector,
                    region=region,
                    baseline_text=baseline_text,
                    timeout=timeout,
                    max_chars=max_chars,
                    clock=self._clock,
                )
                self._record_session_flags(data, session)
                return data, vis, own, 0.0, None

        return await self._run_command(
            command="wait_change",
            profile=profile,
            use_lock=True,
            fn=_op,
            on_pause=on_pause,
            pause_wait_timeout=pause_wait_timeout,
            cdp_http=cdp_http,
            port=port,
        )

    async def screenshot(
        self: Any,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        target_id: str | None = None,
        clip: str | dict[str, Any] | list[float] | None = None,
        document_coords: bool = False,
        full_page: bool = False,
        image_format: ImageFormat = "png",
        quality: int | None = None,
        scale: float = 1.0,
        out_path: str | None = None,
        on_pause: PauseBehavior = "fail",
        pause_wait_timeout: float = 600.0,
        dialog_policy: DialogPolicy | None = None,
    ) -> CommandResponse:
        async def _op():
            store = self.get_store(profile)
            await enforce_control_gate(self._control_gate_for(store), profile=profile, command="screenshot")
            async with self._sessions.attached_session(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                target_id=target_id,
                dialog_policy=dialog_policy,
            ) as (_store, _state, host, session, own):
                vis, (page_count, win_count) = await asyncio.gather(
                    host.async_get_window_visibility_state(session=session),
                    self._sessions.collect_runtime_counts(session, host),
                )
                data = await capture_screenshot(
                    session,
                    self._paths.screenshots_dir(profile),
                    clip=clip,
                    document_coords=document_coords,
                    full_page=full_page,
                    image_format=image_format,
                    quality=quality,
                    scale=scale,
                    out_path=out_path,
                    clock=self._clock,
                )
                data["page_tab_count"] = page_count
                data["window_count"] = win_count
                self._record_session_flags(data, session)
                return data, vis, own, 0.0, None

        return await self._run_command(
            command="screenshot",
            profile=profile,
            use_lock=True,
            fn=_op,
            on_pause=on_pause,
            pause_wait_timeout=pause_wait_timeout,
            cdp_http=cdp_http,
            port=port,
        )
