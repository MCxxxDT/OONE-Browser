"""File transfer, cookie/storage IO, zero-Runtime diagnostics, and page watcher domain mixin."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from contextlib import asynccontextmanager, suppress
import inspect
from typing import Any, Literal
from uuid import uuid4

from ..core.clock import ensure_utc
from ..core.redaction import redact_text
from ..diagnostics import collect_page_logs
from ..errors import (
    BrowserConnectionError,
    ControlBlockedError,
    ErrorCode,
    InvalidArgsError,
    OoneBrowserError,
    TargetNotFoundError,
)
from ..file_transfer import (
    configure_download_directory,
    list_profile_downloads,
    upload_files_on_session,
    wait_for_download_on_session,
)
from ..hooks import enforce_control_gate
from ..models import CommandResponse, DialogPolicy, PauseBehavior, WatchEvent
from ..session_state_io import export_session_state, import_session_state, preview_session_state_import
from ..watch_wake import WatchWakeBridge
from ..watcher import PageChangeWatcher, parse_exec_argv, parse_watch_modes, run_external_callback
from ..watcher_filters import pick_target_id_by_url_pattern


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
        allow_external: bool = False,
        dry_run: bool = False,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
    ) -> CommandResponse:
        """Import cookies & Web Storage from a JSON file without echoing secrets.

        Safety gate (#46): blocks writes into externally attached (`ownership != 'managed'`)
        browsers by default so a misaddressed command cannot silently overwrite daily login state.
        Pass `dry_run=True` to preview affected domains or `allow_external=True` to override.
        """
        async def _op():
            preview = preview_session_state_import(
                file_path,
                include_cookies=include_cookies,
                include_storage=include_storage,
            )
            async with self._sessions.attached_session(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                preserve_dialog_policy=True,
            ) as (_store, state, host, session, own):
                vis = await host.async_get_window_visibility_state(session=session)
                cdp_port = int(state.cdp_port or port or 0)
                is_external = own != "managed"
                if dry_run:
                    data = {
                        **preview,
                        "dry_run": True,
                        "imported": False,
                        "ownership": own,
                        "cdp_port": cdp_port,
                        "requires_allow_external": is_external,
                        "would_be_blocked": bool(is_external and not allow_external),
                    }
                    return data, vis, own, 0.0, None
                if is_external and not allow_external:
                    domains_preview = ", ".join(preview["cookie_domains"][:10]) or "(none)"
                    raise OoneBrowserError(
                        ErrorCode.EXTERNAL_STATE_IMPORT_BLOCKED,
                        (
                            f"Refused to import session state into externally attached browser "
                            f"(ownership={own}, port={cdp_port}) to protect existing login sessions "
                            f"(would write {preview['cookie_count']} cookies across [{domains_preview}] "
                            f"and {preview['local_storage_count']}+{preview['session_storage_count']} "
                            f"Web Storage entries). Inspect with --dry-run, target a --managed profile, "
                            f"or re-run with --allow-external."
                        ),
                        recoverable=True,
                        details={
                            "ownership": own,
                            "cdp_port": cdp_port,
                            "allow_external_required": True,
                            "cookie_count": preview["cookie_count"],
                            "cookie_domains": preview["cookie_domains"],
                            "origin": preview["origin"],
                            "local_storage_count": preview["local_storage_count"],
                            "session_storage_count": preview["session_storage_count"],
                            "secrets_redacted_from_stdout": True,
                        },
                    )
                data = await import_session_state(
                    session,
                    file_path=file_path,
                    include_cookies=include_cookies,
                    include_storage=include_storage,
                )
                data["dry_run"] = False
                data["ownership"] = own
                data["allow_external_used"] = bool(is_external and allow_external)
                return data, vis, own, 0.0, None

        return await self._run_command(command="state", profile=profile, use_lock=(not dry_run), fn=_op)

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

    @asynccontextmanager
    async def _open_watch_session(
        self: Any,
        *,
        profile: str,
        cdp_http: str | None,
        port: int | None,
        target_id: str | None,
        url_pattern: str | None,
    ) -> AsyncIterator[tuple[Any, Any, Any, Any, Any]]:
        clean_tid = str(target_id or "").strip()
        clean_pat = str(url_pattern or "").strip()
        if not clean_tid and not clean_pat:
            async with self._sessions.attached_session(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                preserve_dialog_policy=True,
            ) as bundle:
                yield bundle
            return

        resolved_tid = clean_tid
        if clean_pat:
            _, _, ep_http, ep_port, _ = await self._sessions.resolve_active_endpoint(
                profile=profile, cdp_http=cdp_http, port=port
            )
            async with self._sessions.browser_session(profile=profile, cdp_http=ep_http, cdp_port=ep_port) as probe:
                pages = await probe.get_page_targets()
            resolved_tid = pick_target_id_by_url_pattern(pages, clean_pat)

        opened = await self._sessions.open_attached_session(
            profile=profile, cdp_http=cdp_http, port=port, target_id=resolved_tid
        )
        session = opened[3]
        try:
            yield opened
        finally:
            with suppress(Exception):
                await session.close()

    async def _emit_service_health_event(
        self: Any,
        handler: Callable[[WatchEvent], Awaitable[None]],
        *,
        profile: str,
        cdp_port: int,
        target_id: str,
        kind: str,
        details: dict[str, Any],
    ) -> None:
        ev = WatchEvent(
            event_id=uuid4().hex[:12],
            event_kind="health",
            profile=profile,
            cdp_port=int(cdp_port),
            target_id=target_id,
            sources=[kind],
            occurred_at_utc=ensure_utc(self._clock.now()).isoformat(),
            details=details,
        )
        await handler(ev)

    def _build_watch_wake_bridge(
        self: Any,
        *,
        wake_exec_cmd: str | None,
        wake_exec_json: str | None,
        wake_router_cmd: str | None,
        wake_router_json: str | None,
        wake_cooldown_seconds: float,
        wake_prompt_template: str | None,
        wake_timeout_seconds: float,
    ) -> WatchWakeBridge | None:
        wake_argv = parse_exec_argv(exec_cmd=wake_exec_cmd, exec_json=wake_exec_json)
        router_argv = parse_exec_argv(exec_cmd=wake_router_cmd, exec_json=wake_router_json)
        if router_argv and not wake_argv:
            raise InvalidArgsError("--wake-router/--wake-router-json requires --wake-exec or --wake-exec-json.")
        if not wake_argv:
            return None
        return WatchWakeBridge(
            wake_argv=wake_argv,
            router_argv=router_argv,
            cooldown_seconds=wake_cooldown_seconds,
            prompt_template=wake_prompt_template,
            timeout_seconds=wake_timeout_seconds,
            clock=self._clock,
        )

    async def _wait_watch_pause_resume(
        self: Any,
        *,
        profile: str,
        cdp_http: str | None,
        port: int | None,
        pause_wait_timeout: float | None,
    ) -> None:
        """Hold 7x24 watcher calmly across human takeover (0 tokens) and release cleanly on handoff."""
        store = self.get_store(profile)
        seg = max(60.0, float(pause_wait_timeout or 3600.0))
        while store.get_control_status().status == "paused":
            await self._wait_until_resumed_unlocked(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                timeout=seg,
            )
        self._overlay.notify_lease(profile, active=False, waiting=False, hold_seconds=0.0)

    async def watch(
        self: Any,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        target_id: str | None = None,
        url_pattern: str | None = None,
        modes: str | Collection[str] = ("nav", "title", "dom_digest"),
        region: str | list[float] | dict[str, Any] | None = None,
        selector: str = "",
        title_regex: str | None = None,
        url_contains: str = "",
        ws_url_contains: str = "",
        payload_contains: str | Collection[str] | None = None,
        payload_exclude: str | Collection[str] | None = None,
        min_bytes: int = 64,
        include_region_diff: bool = False,
        overflow: str = "coalesce",
        max_queue_size: int = 32,
        keep_alive: bool = False,
        keep_alive_interval_seconds: float = 45.0,
        auto_reconnect: bool = False,
        reconnect_backoff_seconds: float = 2.0,
        max_reconnect_attempts: int = 0,
        debounce_seconds: float = 1.5,
        min_interval_seconds: float = 5.0,
        poll_interval_seconds: float = 2.0,
        quiet_tail_seconds: float | None = None,
        suppress_during_callback: bool = True,
        exec_cmd: str | None = None,
        exec_json: str | None = None,
        on_health_exec_cmd: str | None = None,
        on_health_exec_json: str | None = None,
        wake_exec_cmd: str | None = None,
        wake_exec_json: str | None = None,
        wake_router_cmd: str | None = None,
        wake_router_json: str | None = None,
        wake_cooldown_seconds: float = 15.0,
        wake_prompt_template: str | None = None,
        wake_timeout_seconds: float = 180.0,
        wake_on_health: bool = False,
        callback_timeout: float = 120.0,
        on_pause: PauseBehavior = "wait",
        pause_wait_timeout: float | None = None,
        once: bool = False,
        max_events: int | None = None,
        on_event: Callable[[WatchEvent], Awaitable[Any] | Any] | None = None,
        on_health_event: Callable[[WatchEvent], Awaitable[Any] | Any] | None = None,
    ) -> CommandResponse:
        """Run generic zero-LLM change watcher without holding action.lock (pause-resilient + optional wake bridge)."""
        async def _op():
            if target_id and url_pattern:
                raise InvalidArgsError("Specify only one of --tab or --url-pattern.")
            parsed_modes = parse_watch_modes(modes)
            argv = parse_exec_argv(exec_cmd=exec_cmd, exec_json=exec_json)
            health_argv = parse_exec_argv(exec_cmd=on_health_exec_cmd, exec_json=on_health_exec_json)
            wake_bridge = self._build_watch_wake_bridge(
                wake_exec_cmd=wake_exec_cmd,
                wake_exec_json=wake_exec_json,
                wake_router_cmd=wake_router_cmd,
                wake_router_json=wake_router_json,
                wake_cooldown_seconds=wake_cooldown_seconds,
                wake_prompt_template=wake_prompt_template,
                wake_timeout_seconds=wake_timeout_seconds,
            )
            effective_max = 1 if once else max_events
            callback_results: list[dict[str, Any]] = []
            wake_results: list[dict[str, Any]] = []
            health_count = 0
            pause_resumes = 0

            async def _handle_event(ev: WatchEvent) -> None:
                if argv is not None:
                    cb_res = await run_external_callback(argv, ev, timeout=callback_timeout)
                    callback_results.append({"event_id": ev.event_id, **cb_res})
                    del callback_results[:-200]
                if wake_bridge is not None:
                    wake_results.append(await wake_bridge.handle_event(ev))
                    del wake_results[:-200]
                if on_event is not None:
                    res = on_event(ev)
                    if inspect.isawaitable(res):
                        await res

            async def _handle_health(ev: WatchEvent) -> None:
                nonlocal health_count
                health_count += 1
                if health_argv is not None:
                    cb_res = await run_external_callback(health_argv, ev, timeout=callback_timeout)
                    callback_results.append({"event_id": ev.event_id, "event_kind": "health", **cb_res})
                    del callback_results[:-200]
                if wake_bridge is not None and wake_on_health:
                    wake_results.append(await wake_bridge.handle_event(ev))
                    del wake_results[:-200]
                if on_health_event is not None:
                    res = on_health_event(ev)
                    if inspect.isawaitable(res):
                        await res

            has_health_consumer = bool(
                health_argv is not None
                or (wake_bridge is not None and wake_on_health)
                or on_health_event is not None
                or keep_alive
                or auto_reconnect
            )
            total_emitted = 0
            reconnects = 0
            reconnect_attempts = 0
            pending_reconnected_notice = False
            last_target_id = str(target_id or "")
            last_port = int(port or 0)
            last_vis = "unknown"
            last_own = "none"

            while True:
                remaining = None if effective_max is None else max(0, effective_max - total_emitted)
                if remaining == 0:
                    break
                watcher: PageChangeWatcher | None = None
                try:
                    async with self._open_watch_session(
                        profile=profile,
                        cdp_http=cdp_http,
                        port=port,
                        target_id=target_id,
                        url_pattern=url_pattern,
                    ) as (store, _state, host, session, own):
                        last_target_id = str(session.tab_id or last_target_id)
                        last_port = host.cdp_port
                        last_own = own
                        if pending_reconnected_notice:
                            reconnects += 1
                            pending_reconnected_notice = False
                            if has_health_consumer:
                                await self._emit_service_health_event(
                                    _handle_health,
                                    profile=profile,
                                    cdp_port=host.cdp_port,
                                    target_id=last_target_id,
                                    kind="reconnected",
                                    details={"attempt": reconnect_attempts},
                                )
                            reconnect_attempts = 0

                        watcher = PageChangeWatcher(
                            session,
                            store,
                            profile=profile,
                            cdp_port=host.cdp_port,
                            modes=parsed_modes,
                            region=region,
                            selector=selector,
                            title_regex=title_regex,
                            url_contains=url_contains,
                            ws_url_contains=ws_url_contains,
                            payload_contains=payload_contains,
                            payload_exclude=payload_exclude,
                            min_bytes=min_bytes,
                            include_region_diff=include_region_diff,
                            overflow=overflow,
                            max_queue_size=max_queue_size,
                            keep_alive=keep_alive,
                            keep_alive_interval_seconds=keep_alive_interval_seconds,
                            detect_health=has_health_consumer,
                            debounce_seconds=debounce_seconds,
                            min_interval_seconds=min_interval_seconds,
                            poll_interval_seconds=poll_interval_seconds,
                            quiet_tail_seconds=(
                                self._quiet_tail_seconds if quiet_tail_seconds is None else float(quiet_tail_seconds)
                            ),
                            suppress_during_callback=suppress_during_callback,
                            on_event=_handle_event,
                            on_health_event=_handle_health if has_health_consumer else None,
                            observer=self._observer,
                            control_gate=self._control_gate_for(store),
                            clock=self._clock,
                            sleep_fn=self._sleep_fn,
                        )
                        last_vis = await host.async_get_window_visibility_state(session=session)
                        total_emitted += await watcher.run(max_events=remaining)
                    break
                except ControlBlockedError as pause_exc:
                    if watcher is not None:
                        total_emitted += watcher.events_emitted
                    if pause_exc.code != ErrorCode.EXECUTION_PAUSED or on_pause != "wait":
                        raise
                    pause_resumes += 1
                    await self._wait_watch_pause_resume(
                        profile=profile,
                        cdp_http=cdp_http,
                        port=port,
                        pause_wait_timeout=pause_wait_timeout,
                    )
                except (BrowserConnectionError, TargetNotFoundError) as exc:
                    if watcher is not None:
                        total_emitted += watcher.events_emitted
                    can_retry = auto_reconnect and (
                        isinstance(exc, BrowserConnectionError) or bool(str(url_pattern or "").strip())
                    )
                    if not can_retry:
                        raise
                    if has_health_consumer and not (watcher and watcher.disconnect_notified):
                        kind = "tab_closed" if isinstance(exc, TargetNotFoundError) else "cdp_disconnected"
                        await self._emit_service_health_event(
                            _handle_health,
                            profile=profile,
                            cdp_port=last_port,
                            target_id=last_target_id,
                            kind=kind,
                            details={"reason": redact_text(str(exc)[:160])},
                        )
                    reconnect_attempts += 1
                    if max_reconnect_attempts > 0 and reconnect_attempts > max_reconnect_attempts:
                        raise
                    try:
                        await enforce_control_gate(
                            self._control_gate_for(self.get_store(profile)), profile=profile, command="watch"
                        )
                    except ControlBlockedError as pause_exc:
                        if pause_exc.code != ErrorCode.EXECUTION_PAUSED or on_pause != "wait":
                            raise
                        pause_resumes += 1
                        await self._wait_watch_pause_resume(
                            profile=profile,
                            cdp_http=cdp_http,
                            port=port,
                            pause_wait_timeout=pause_wait_timeout,
                        )
                    delay = min(30.0, max(0.05, float(reconnect_backoff_seconds)) * (2 ** min(reconnect_attempts - 1, 4)))
                    await self._sleep_fn(delay)
                    pending_reconnected_notice = True

            result_payload: dict[str, Any] = {
                "modes": list(parsed_modes),
                "target_id": last_target_id,
                "events_emitted": total_emitted,
                "health_events_emitted": health_count,
                "reconnects": reconnects,
                "pause_resumes": pause_resumes,
                "callbacks": callback_results,
            }
            if wake_bridge is not None:
                result_payload["wake_results"] = wake_results
            return result_payload, last_vis, last_own, 0.0, None

        return await self._run_command(command="watch", profile=profile, use_lock=False, fn=_op, on_pause="fail")
