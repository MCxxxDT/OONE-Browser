"""File transfer, cookie/storage IO, zero-Runtime diagnostics, and page watcher domain mixin."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection
from contextlib import suppress
import inspect
from typing import Any, Literal

from ..diagnostics import collect_page_logs
from ..overlay.protocol import resolve_overlay_hold_seconds
from ..file_transfer import (
    configure_download_directory,
    list_profile_downloads,
    upload_files_on_session,
    wait_for_download_on_session,
)
from ..hooks import enforce_control_gate
from ..models import CommandResponse, DialogPolicy, PauseBehavior, WatchEvent
from ..session_state_io import export_session_state, import_session_state
from ..watcher import PageChangeWatcher, parse_exec_argv, parse_watch_modes, run_external_callback


class IoServiceMixin:
    """File `upload`/`downloads`, `state_export`/`state_import`, zero-Runtime `logs`, and `watch`."""

    async def upload(
        self: Any,
        files: list[str],
        *,
        ref: str | None = None,
        selector: str | None = None,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        target_id: str | None = None,
        on_pause: PauseBehavior = "fail",
        pause_wait_timeout: float = 600.0,
        dialog_policy: DialogPolicy | None = None,
    ) -> CommandResponse:
        """Upload one or more local files into a page `<input type='file'>` via pure CDP."""
        async def _op():
            pre_store = self.get_store(profile)
            await enforce_control_gate(self._control_gate_for(pre_store), profile=profile, command="upload")
            async with self._sessions.attached_session(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                target_id=target_id,
                dialog_policy=dialog_policy,
            ) as (store, _state, host, session, own):
                vis = await host.async_get_window_visibility_state(session=session)
                data = await upload_files_on_session(
                    session,
                    store,
                    files=list(files),
                    ref=ref,
                    selector=selector,
                )
                page_count, win_count = await self._sessions.collect_runtime_counts(session, host)
                data["page_tab_count"] = page_count
                data["window_count"] = win_count
                self._record_session_flags(data, session)
                return data, vis, own, 0.0, None

        return await self._run_command(
            command="upload",
            profile=profile,
            use_lock=True,
            fn=_op,
            on_pause=on_pause,
            pause_wait_timeout=pause_wait_timeout,
            cdp_http=cdp_http,
            port=port,
        )

    async def downloads(
        self: Any,
        *,
        action: Literal["list", "wait", "configure"] = "list",
        timeout: float = 30.0,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
    ) -> CommandResponse:
        """List profile downloads, configure download dir, or wait for a browser download to finish."""
        if action == "list":
            async def _op_list():
                return list_profile_downloads(self._paths, profile), "unknown", "none", 0.0, None

            return await self._run_command(command="downloads", profile=profile, use_lock=False, fn=_op_list)

        async def _op():
            async with self._sessions.attached_session(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                preserve_dialog_policy=True,
            ) as (_store, _state, host, session, own):
                vis = await host.async_get_window_visibility_state(session=session)
                if action == "configure":
                    dl_dir = await configure_download_directory(session, self._paths, profile)
                    data = {"configured": True, "download_dir": str(dl_dir)}
                else:
                    data = await wait_for_download_on_session(
                        session,
                        self._paths,
                        profile,
                        timeout=timeout,
                        clock=self._clock,
                    )
                return data, vis, own, 0.0, None

        return await self._run_command(command="downloads", profile=profile, use_lock=False, fn=_op)

    async def state_export(
        self: Any,
        out_path: str,
        *,
        include_cookies: bool = True,
        include_storage: bool = True,
        urls: list[str] | None = None,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
    ) -> CommandResponse:
        """Export cookies & Web Storage to a 0600 JSON file (returns redacted summary only)."""
        async def _op():
            async with self._sessions.attached_session(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                preserve_dialog_policy=True,
            ) as (_store, _state, host, session, own):
                vis = await host.async_get_window_visibility_state(session=session)
                data = await export_session_state(
                    session,
                    out_path=out_path,
                    include_cookies=include_cookies,
                    include_storage=include_storage,
                    urls=urls,
                    clock=self._clock,
                )
                return data, vis, own, 0.0, None

        return await self._run_command(command="state", profile=profile, use_lock=False, fn=_op)

    async def state_import(
        self: Any,
        file_path: str,
        *,
        include_cookies: bool = True,
        include_storage: bool = True,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
    ) -> CommandResponse:
        """Import cookies & Web Storage from a JSON file without echoing secrets."""
        async def _op():
            async with self._sessions.attached_session(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                preserve_dialog_policy=True,
            ) as (_store, _state, host, session, own):
                vis = await host.async_get_window_visibility_state(session=session)
                data = await import_session_state(
                    session,
                    file_path=file_path,
                    include_cookies=include_cookies,
                    include_storage=include_storage,
                )
                return data, vis, own, 0.0, None

        return await self._run_command(command="state", profile=profile, use_lock=True, fn=_op)

    async def logs(
        self: Any,
        *,
        listen_seconds: float = 0.0,
        url_contains: str = "",
        exclude_url: str = "",
        initiator: str = "",
        status_min: int = 0,
        limit: int = 50,
        include_resources: bool = True,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        target_id: str | None = None,
    ) -> CommandResponse:
        """Read redacted network events, failed requests, resource timings, and visible error banners (zero Runtime.enable)."""
        async def _op():
            async with self._sessions.attached_session(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                target_id=target_id,
                preserve_dialog_policy=True,
            ) as (_store, _state, host, session, own):
                vis, (page_count, win_count), data = await asyncio.gather(
                    host.async_get_window_visibility_state(session=session),
                    self._sessions.collect_runtime_counts(session, host),
                    collect_page_logs(
                        session,
                        listen_seconds=listen_seconds,
                        url_contains=url_contains,
                        exclude_url=exclude_url,
                        initiator=initiator,
                        status_min=status_min,
                        limit=limit,
                        include_resources=include_resources,
                        clock=self._clock,
                    ),
                )
                data["page_tab_count"] = page_count
                data["window_count"] = win_count
                self._record_session_flags(data, session)
                return data, vis, own, 0.0, None

        return await self._run_command(command="logs", profile=profile, use_lock=False, fn=_op)

    async def watch(
        self: Any,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        modes: str | Collection[str] = ("nav", "title", "dom_digest"),
        url_contains: str = "",
        min_bytes: int = 64,
        debounce_seconds: float = 1.5,
        min_interval_seconds: float = 5.0,
        poll_interval_seconds: float = 2.0,
        quiet_tail_seconds: float | None = None,
        suppress_during_callback: bool = True,
        exec_cmd: str | None = None,
        exec_json: str | None = None,
        callback_timeout: float = 120.0,
        once: bool = False,
        max_events: int | None = None,
        on_event: Callable[[WatchEvent], Awaitable[Any] | Any] | None = None,
    ) -> CommandResponse:
        """Run generic zero-LLM change watcher without holding action.lock."""
        async def _op():
            parsed_modes = parse_watch_modes(modes)
            argv = parse_exec_argv(exec_cmd=exec_cmd, exec_json=exec_json)
            effective_max = 1 if once else max_events
            async with self._sessions.attached_session(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                preserve_dialog_policy=True,
            ) as (store, _state, host, session, own):
                callback_results: list[dict[str, Any]] = []

                async def _handle_event(ev: WatchEvent) -> None:
                    if argv is not None:
                        cb_res = await run_external_callback(argv, ev, timeout=callback_timeout)
                        callback_results.append({"event_id": ev.event_id, **cb_res})
                        if len(callback_results) > 200:
                            del callback_results[:-200]
                    if on_event is not None:
                        res = on_event(ev)
                        if inspect.isawaitable(res):
                            await res

                watcher = PageChangeWatcher(
                    session,
                    store,
                    profile=profile,
                    cdp_port=host.cdp_port,
                    modes=parsed_modes,
                    url_contains=url_contains,
                    min_bytes=min_bytes,
                    debounce_seconds=debounce_seconds,
                    min_interval_seconds=min_interval_seconds,
                    poll_interval_seconds=poll_interval_seconds,
                    quiet_tail_seconds=(
                        self._quiet_tail_seconds if quiet_tail_seconds is None else float(quiet_tail_seconds)
                    ),
                    suppress_during_callback=suppress_during_callback,
                    on_event=_handle_event,
                    observer=self._observer,
                    control_gate=self._control_gate_for(store),
                    clock=self._clock,
                    sleep_fn=self._sleep_fn,
                )
                stop_lease = asyncio.Event()

                async def _keep_watch_overlay_alive() -> None:
                    while not stop_lease.is_set():
                        self._overlay.notify_lease(profile, active=False, waiting=True, ttl_seconds=12.0)
                        try:
                            await asyncio.wait_for(stop_lease.wait(), timeout=4.0)
                        except TimeoutError:
                            continue

                lease_task = asyncio.create_task(_keep_watch_overlay_alive())
                try:
                    vis = await host.async_get_window_visibility_state(session=session)
                    emitted = await watcher.run(max_events=effective_max)
                    return (
                        {
                            "modes": list(parsed_modes),
                            "events_emitted": emitted,
                            "callbacks": callback_results,
                        },
                        vis,
                        own,
                        0.0,
                        None,
                    )
                finally:
                    stop_lease.set()
                    lease_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await lease_task
                    if store.get_control_status().status != "paused":
                        self._overlay.notify_lease(
                            profile, active=False, waiting=False, hold_seconds=resolve_overlay_hold_seconds()
                        )

        return await self._run_command(command="watch", profile=profile, use_lock=False, fn=_op)
