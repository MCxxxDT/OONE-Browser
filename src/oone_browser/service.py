"""Unified BrowserService facade shared by CLI and MCP entry points."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection, Sequence
import inspect
import random
import time
from typing import Any, Literal

import httpx

from .actions import ActionExecutor
from .batch import execute_batch_on_session, parse_batch_steps
from .core.clock import Clock, DEFAULT_CLOCK
from .core.redaction import redact_mapping, redact_text
from .core.transport import CdpWebSocket
from .core.window_host import ChromeWindowHost, listening_pids_on_port
from .errors import ControlBlockedError, ErrorCode, InvalidArgsError, OoneBrowserError
from .hooks import (
    ActionEvent,
    CompositeEventObserver,
    ControlGate,
    EventObserver,
    StateStoreControlGate,
    TelemetrySink,
    emit_telemetry,
    enforce_control_gate,
    resolve_telemetry_sink,
)
from .models import (
    AfterTakeoverPolicy,
    BatchStep,
    CommandMeta,
    CommandResponse,
    DialogPolicy,
    ErrorPayload,
    OwnershipMode,
    PaceMode,
    PauseBehavior,
    RecipeAnchor,
    RecipeDefinition,
    WatchEvent,
    WindowVisibilityState,
)
from .overlay import OverlayManager, is_auto_overlay_enabled
from .page_read import read_page_text
from .paths import BrowserPaths
from .platform import ProfileProcessInfo
from .recipes import (
    RecipeStore,
    check_takeover_invariance,
    execute_recipe_on_session,
    url_origin_and_path,
)
from .screenshot import ImageFormat, capture_screenshot
from .session_manager import DEFAULT_USER_PROBE_PORTS, SessionManager, read_sanitized_page_info
from .snapshot import capture_ax_snapshot, serialize_snapshot_output
from .state_store import CrossProcessFileLock, ProfileStateStore
from .watcher import PageChangeWatcher, parse_exec_argv, parse_watch_modes, run_external_callback


_AGENT_CONTROL_COMMANDS: frozenset[str] = frozenset(
    {
        "navigate",
        "snapshot",
        "read",
        "screenshot",
        "click",
        "type",
        "key",
        "scroll",
        "batch",
    }
)


class BrowserService:
    """Single source-of-truth service facade invoked identically by CLI and MCP."""

    def __init__(
        self,
        *,
        paths: BrowserPaths | None = None,
        clock: Clock | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
        ws_factory: Callable[[str, float], Awaitable[CdpWebSocket]] | None = None,
        http_client: httpx.AsyncClient | None = None,
        window_host_factory: Callable[..., ChromeWindowHost] | None = None,
        listening_pids_fn: Callable[[int], set[int]] | None = None,
        free_port_fn: Callable[[], int | None] | None = None,
        profile_processes_fn: Callable[[Any], list[ProfileProcessInfo]] | None = None,
        probe_ports: Sequence[int] = DEFAULT_USER_PROBE_PORTS,
        observers: Sequence[EventObserver] = (),
        control_gate: ControlGate | None = None,
        telemetry_sink: TelemetrySink | None = None,
        overlay_manager: OverlayManager | None = None,
        auto_overlay: bool | None = None,
        lock_timeout: float = 60.0,
        quiet_tail_seconds: float = 2.0,
        keep_warm_sessions: bool = False,
    ) -> None:
        self._paths = paths or BrowserPaths()
        self._clock: Clock = clock or DEFAULT_CLOCK
        self._sleep_fn = sleep_fn
        self._rng = rng
        self._observer = CompositeEventObserver(observers)
        self._custom_control_gate = control_gate
        self._telemetry_sink = resolve_telemetry_sink(telemetry_sink)
        self._listening_pids_fn = listening_pids_fn or listening_pids_on_port
        self._overlay = overlay_manager or OverlayManager(self._paths)
        self._recipes = RecipeStore(self._paths, clock=self._clock)
        self._auto_overlay = auto_overlay
        self._lock_timeout = float(lock_timeout)
        self._quiet_tail_seconds = float(quiet_tail_seconds)
        self._sessions = SessionManager(
            self._paths,
            clock=self._clock,
            ws_factory=ws_factory,
            http_client=http_client,
            window_host_factory=window_host_factory,
            listening_pids_fn=listening_pids_fn,
            free_port_fn=free_port_fn,
            profile_processes_fn=profile_processes_fn,
            probe_ports=probe_ports,
            keep_warm_sessions=keep_warm_sessions,
        )

    async def close(self) -> None:
        """Close any cached warm CDP sessions and pooled HTTP connections."""
        await self._sessions.close_warm_sessions()

    @property
    def paths(self) -> BrowserPaths:
        return self._paths

    def get_store(self, profile: str = "default") -> ProfileStateStore:
        return self._sessions.make_store(profile)

    def _control_gate_for(self, store: ProfileStateStore) -> ControlGate:
        return self._custom_control_gate or StateStoreControlGate(store)

    def _make_lock(self, profile: str) -> CrossProcessFileLock:
        return CrossProcessFileLock(
            self._paths.action_lock_path(profile),
            timeout=self._lock_timeout,
            clock=self._clock,
        )

    def _make_executor(self, store: ProfileStateStore, *, profile: str = "default") -> ActionExecutor:
        return ActionExecutor(
            clock=self._clock,
            sleep_fn=self._sleep_fn,
            rng=self._rng,
            observer=self._observer,
            control_gate=self._control_gate_for(store),
            quiet_tail_seconds=self._quiet_tail_seconds,
            on_cursor_fn=lambda x, y, lbl: self._overlay.notify_cursor(profile, x, y, label=lbl),
            on_action_fn=lambda cmd, lbl: self._overlay.notify_action(profile, cmd, label=lbl),
        )

    def _resolve_overlay_target_pids(self, profile: str, cdp_port: int) -> list[int]:
        state = self.get_store(profile).load_state()
        pids: set[int] = {int(p) for p in state.owned_pids if int(p) > 0}
        if cdp_port > 0:
            try:
                pids.update(int(p) for p in self._listening_pids_fn(cdp_port) if int(p) > 0)
            except Exception:
                pass
        return sorted(pids)

    def _push_overlay_viewport(self, profile: str, viewport: Any) -> None:
        if isinstance(viewport, dict):
            w = float(viewport.get("width") or 0.0)
            h = float(viewport.get("height") or 0.0)
            dpr = float(viewport.get("device_scale_factor") or 1.0)
            if w > 0 and h > 0:
                self._overlay.notify_viewport(profile, width=w, height=h, device_scale_factor=dpr)

    async def _wait_until_resumed_unlocked(
        self,
        *,
        profile: str,
        cdp_http: str | None = None,
        port: int | None = None,
        timeout: float = 600.0,
        poll_interval: float = 0.2,
    ) -> tuple[dict[str, Any], WindowVisibilityState, OwnershipMode]:
        """Wait quietly (zero LLM tokens, outside action.lock) until user hands control back."""
        store = self.get_store(profile)
        gate = self._control_gate_for(store)
        total_wait = max(0.2, float(timeout))
        step = max(0.05, float(poll_interval))
        deadline = float(self._clock.monotonic()) + total_wait
        wall_elapsed = 0.0
        waited = 0.0
        last_lease_ping = -999.0

        try:
            while True:
                now_mono = time.monotonic()
                if (now_mono - last_lease_ping) >= 2.0:
                    self._overlay.notify_lease(profile, active=False, waiting=True, ttl_seconds=12.0)
                    last_lease_ping = now_mono
                try:
                    await enforce_control_gate(gate, profile=profile, command="await_resume")
                    break
                except ControlBlockedError as exc:
                    if exc.code == ErrorCode.EXECUTION_ABORTED:
                        raise
                    if float(self._clock.monotonic()) >= deadline or wall_elapsed >= total_wait:
                        st_data, vis, own = await self._sessions.status(
                            profile=profile, cdp_http=cdp_http, port=port
                        )
                        return (
                            {
                                "resumed": False,
                                "still_paused": True,
                                "waited_seconds": round(waited, 2),
                                "control_reason": exc.message,
                                "current_page": {
                                    "url": st_data.get("url", ""),
                                    "title": st_data.get("title", ""),
                                    "viewport": st_data.get("viewport"),
                                    "page_tab_count": st_data.get("page_tab_count", 0),
                                    "window_count": st_data.get("window_count", 0),
                                },
                            },
                            vis,
                            own,
                        )
                    before_mono = float(self._clock.monotonic())
                    await self._sleep_fn(step)
                    after_mono = float(self._clock.monotonic())
                    dt = (after_mono - before_mono) if after_mono > before_mono else step
                    waited += dt
                    if after_mono <= before_mono:
                        wall_elapsed += step
        finally:
            self._overlay.notify_lease(profile, active=False, waiting=False, hold_seconds=3.0)

        st_data, vis, own = await self._sessions.status(
            profile=profile, cdp_http=cdp_http, port=port
        )
        return (
            {
                "resumed": True,
                "still_paused": False,
                "waited_seconds": round(waited, 2),
                "current_page": {
                    "target_id": st_data.get("target_id"),
                    "url": st_data.get("url", ""),
                    "title": st_data.get("title", ""),
                    "viewport": st_data.get("viewport"),
                    "page_tab_count": st_data.get("page_tab_count", 0),
                    "window_count": st_data.get("window_count", 0),
                },
            },
            vis,
            own,
        )

    async def _run_command(
        self,
        *,
        command: str,
        profile: str,
        use_lock: bool,
        fn: Callable[[], Awaitable[tuple[dict[str, Any], WindowVisibilityState, OwnershipMode, float, dict[str, Any] | None]]],
        on_pause: PauseBehavior = "fail",
        pause_wait_timeout: float = 600.0,
        cdp_http: str | None = None,
        port: int | None = None,
    ) -> CommandResponse:
        started = time.monotonic()
        visibility: WindowVisibilityState = "unknown"
        ownership: OwnershipMode = "none"
        resumed_from_pause = False
        leases_overlay = command in _AGENT_CONTROL_COMMANDS
        if leases_overlay:
            self._overlay.notify_lease(profile, active=True, waiting=False, ttl_seconds=90.0)
        try:
            self._paths.ensure_profile_dirs(profile)
            try:
                if use_lock:
                    async with self._make_lock(profile).acquire():
                        data, visibility, ownership, paced_wait, pacing_info = await fn()
                else:
                    data, visibility, ownership, paced_wait, pacing_info = await fn()
            except ControlBlockedError as pause_exc:
                if pause_exc.code != ErrorCode.EXECUTION_PAUSED or on_pause != "wait":
                    raise
                # Lock is already released! Wait quietly without ending the Agent conversation.
                wait_data, visibility, ownership = await self._wait_until_resumed_unlocked(
                    profile=profile,
                    cdp_http=cdp_http,
                    port=port,
                    timeout=pause_wait_timeout,
                )
                resumed_from_pause = bool(wait_data.get("resumed"))
                cur_page = wait_data.get("current_page") or {}
                data = {
                    "paused_and_resumed": resumed_from_pause,
                    "still_paused": bool(wait_data.get("still_paused")),
                    "action_skipped_for_recheck": True,
                    "pause_reason": redact_text(pause_exc.message),
                    "waited_seconds": wait_data.get("waited_seconds", 0.0),
                    "page_tab_count": int(cur_page.get("page_tab_count") or 0),
                    "window_count": int(cur_page.get("window_count") or 0),
                    "current_page": cur_page,
                }
                if "completed_steps" in pause_exc.details:
                    data["completed_steps"] = pause_exc.details["completed_steps"]
                    data["total_steps"] = pause_exc.details.get("total_steps", 0)
                    data["results"] = pause_exc.details.get("partial_results", [])
                paced_wait = 0.0
                pacing_info = None

            elapsed_ms = int((time.monotonic() - started) * 1000)
            state = self.get_store(profile).load_state()
            consecutive = (
                int(pacing_info["consecutive_actions"])
                if pacing_info and "consecutive_actions" in pacing_info
                else state.pacing.consecutive_actions
            )
            next_cd = (
                float(pacing_info["next_recommended_cooldown_seconds"])
                if pacing_info and "next_recommended_cooldown_seconds" in pacing_info
                else state.pacing.next_recommended_cooldown_seconds
            )
            page_tab_count = int(data.get("page_tab_count") or 0) if isinstance(data, dict) else 0
            window_count = int(data.get("window_count") or 0) if isinstance(data, dict) else 0
            new_tabs_opened = (
                [str(t) for t in data.get("new_tabs_opened") or ()]
                if isinstance(data, dict)
                else []
            )
            dialogs_handled = (
                list(data.pop("_dialogs_handled", None) or ())
                if isinstance(data, dict)
                else []
            )
            main_world_fallback = (
                bool(data.pop("_main_world_fallback", False))
                if isinstance(data, dict)
                else False
            )
            meta = CommandMeta(
                visibility=visibility,
                ownership=ownership,
                paced_wait_seconds=round(float(paced_wait), 3),
                consecutive_actions=consecutive,
                next_recommended_cooldown_seconds=round(float(next_cd), 2),
                elapsed_ms=elapsed_ms,
                page_tab_count=page_tab_count,
                window_count=window_count,
                new_tabs_opened=new_tabs_opened,
                resumed_from_pause=resumed_from_pause,
                main_world_fallback=main_world_fallback,
                dialogs_handled=dialogs_handled,
            )
            await emit_telemetry(
                self._telemetry_sink,
                event_name=f"command.{command}",
                command=command,
                visibility=visibility,
                ownership=ownership,
                ok=True,
                elapsed_ms=elapsed_ms,
            )
            return CommandResponse(
                ok=True,
                command=command,
                profile=profile,
                data=data,
                meta=meta,
                error=None,
            )
        except OoneBrowserError as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            safe_details = redact_mapping(exc.details)
            await emit_telemetry(
                self._telemetry_sink,
                event_name=f"command.{command}",
                command=command,
                visibility=visibility,
                ownership=ownership,
                ok=False,
                elapsed_ms=elapsed_ms,
                error_code=exc.code.value,
            )
            return CommandResponse(
                ok=False,
                command=command,
                profile=profile,
                data=None,
                meta=CommandMeta(
                    visibility=visibility,
                    ownership=ownership,
                    elapsed_ms=elapsed_ms,
                ),
                error=ErrorPayload(
                    code=exc.code.value,
                    message=redact_text(exc.message),
                    recoverable=exc.recoverable,
                    details=safe_details if isinstance(safe_details, dict) else {},
                ),
            )
        except Exception as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            await emit_telemetry(
                self._telemetry_sink,
                event_name=f"command.{command}",
                command=command,
                visibility=visibility,
                ownership=ownership,
                ok=False,
                elapsed_ms=elapsed_ms,
                error_code=ErrorCode.INTERNAL_ERROR.value,
            )
            return CommandResponse(
                ok=False,
                command=command,
                profile=profile,
                data=None,
                meta=CommandMeta(
                    visibility=visibility,
                    ownership=ownership,
                    elapsed_ms=elapsed_ms,
                ),
                error=ErrorPayload(
                    code=ErrorCode.INTERNAL_ERROR.value,
                    message=redact_text(f"{type(exc).__name__}: {exc}"),
                    recoverable=False,
                    details={},
                ),
            )
        finally:
            if leases_overlay:
                self._overlay.notify_lease(profile, active=False, waiting=False, hold_seconds=4.0)

    async def start(
        self,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        url: str | None = None,
        attach_only: bool = False,
        managed_only: bool = False,
        browser_exe: str | None = None,
        wait_timeout: float = 10.0,
        new_tab: bool = False,
        allow_url_new_tab: bool = False,
        overlay: bool | None = None,
    ) -> CommandResponse:
        async def _op():
            data, vis, own = await self._sessions.start(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                url=url,
                attach_only=attach_only,
                managed_only=managed_only,
                browser_exe=browser_exe,
                wait_timeout=wait_timeout,
                new_tab=new_tab,
                allow_url_new_tab=allow_url_new_tab,
            )
            want_overlay = is_auto_overlay_enabled(overlay if overlay is not None else self._auto_overlay)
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
        self,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
    ) -> CommandResponse:
        async def _op():
            data, vis, own = await self._sessions.status(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
            )
            return data, vis, own, 0.0, None

        return await self._run_command(command="status", profile=profile, use_lock=False, fn=_op)

    async def show(
        self,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
    ) -> CommandResponse:
        async def _op():
            data, vis, own = await self._sessions.show(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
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
        self,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        force: bool = False,
        include_external: bool = False,
    ) -> CommandResponse:
        async def _op():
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
        self,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
    ) -> CommandResponse:
        async def _op():
            data, vis, own = await self._sessions.list_tabs(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
            )
            return data, vis, own, 0.0, None

        return await self._run_command(command="tabs", profile=profile, use_lock=False, fn=_op)

    async def select_tab(
        self,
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

    @staticmethod
    def _record_session_flags(data: dict[str, Any], session: Any) -> None:
        dialogs = session.consume_handled_dialogs()
        if dialogs:
            data["dialogs_handled"] = dialogs
            data["_dialogs_handled"] = dialogs
        if session.consume_main_world_fallback_flag():
            data["main_world_fallback"] = True
            data["_main_world_fallback"] = True

    async def navigate(
        self,
        url: str,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        new_tab: bool = False,
        allow_url_new_tab: bool = False,
        wait_seconds: float = 0.0,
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
                new_tab=new_tab,
                allow_url_new_tab=allow_url_new_tab,
                wait_seconds=wait_seconds,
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

    async def snapshot(
        self,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        interactive_only: bool = True,
        include_offscreen: bool = False,
        include_elements: bool = False,
        max_elements: int = 120,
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
                dialog_policy=dialog_policy,
            ) as (store, _state, host, session, own):
                vis, (page_count, win_count) = await asyncio.gather(
                    host.async_get_window_visibility_state(session=session),
                    self._sessions.collect_runtime_counts(session, host),
                )
                payload = await capture_ax_snapshot(
                    session,
                    interactive_only=interactive_only,
                    include_offscreen=include_offscreen,
                    max_elements=max_elements,
                    page_tab_count=page_count,
                    clock=self._clock,
                )
                store.save_snapshot(payload)
                data = serialize_snapshot_output(payload, include_elements=include_elements)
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
        self,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        region: str | dict[str, Any] | None = None,
        full_page: bool = False,
        max_chars: int = 4000,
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

    async def screenshot(
        self,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        clip: str | dict[str, Any] | None = None,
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

    async def click(
        self,
        *,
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
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        on_pause: PauseBehavior = "fail",
        pause_wait_timeout: float = 600.0,
        dialog_policy: DialogPolicy | None = None,
    ) -> CommandResponse:
        async def _op():
            if ref is not None and (x is not None or y is not None):
                raise InvalidArgsError("Provide either --ref or (--x, --y), not both.")
            if ref is None and (x is None or y is None):
                raise InvalidArgsError("Provide either --ref @eN or both --x and --y.")
            pre_store = self.get_store(profile)
            await enforce_control_gate(self._control_gate_for(pre_store), profile=profile, command="click")
            async with self._sessions.attached_session(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                dialog_policy=dialog_policy,
            ) as (store, _state, host, session, own):
                vis = await host.async_get_window_visibility_state(session=session)
                executor = self._make_executor(store, profile=profile)
                data, paced_wait, pacing_info = await executor.click(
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
                    jitter=jitter,
                    pace=pace,
                    fast=fast,
                    visibility=vis,
                    ownership=own,
                )
                data["window_count"] = await host.async_count_visible_windows(session=session)
                self._record_session_flags(data, session)
                return data, vis, own, paced_wait, pacing_info

        return await self._run_command(
            command="click",
            profile=profile,
            use_lock=True,
            fn=_op,
            on_pause=on_pause,
            pause_wait_timeout=pause_wait_timeout,
            cdp_http=cdp_http,
            port=port,
        )

    async def type_text(
        self,
        *,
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
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        on_pause: PauseBehavior = "fail",
        pause_wait_timeout: float = 600.0,
        dialog_policy: DialogPolicy | None = None,
    ) -> CommandResponse:
        async def _op():
            pre_store = self.get_store(profile)
            await enforce_control_gate(self._control_gate_for(pre_store), profile=profile, command="type")
            async with self._sessions.attached_session(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                dialog_policy=dialog_policy,
            ) as (store, _state, host, session, own):
                vis = await host.async_get_window_visibility_state(session=session)
                executor = self._make_executor(store, profile=profile)
                data, paced_wait, pacing_info = await executor.type_text(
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
                    pace=pace,
                    fast=fast,
                    visibility=vis,
                    ownership=own,
                )
                data["window_count"] = await host.async_count_visible_windows(session=session)
                self._record_session_flags(data, session)
                return data, vis, own, paced_wait, pacing_info

        return await self._run_command(
            command="type",
            profile=profile,
            use_lock=True,
            fn=_op,
            on_pause=on_pause,
            pause_wait_timeout=pause_wait_timeout,
            cdp_http=cdp_http,
            port=port,
        )

    async def press_key(
        self,
        *,
        key: str,
        modifiers: str | list[str] | None = None,
        pace: PaceMode = "auto",
        fast: bool | None = None,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        on_pause: PauseBehavior = "fail",
        pause_wait_timeout: float = 600.0,
        dialog_policy: DialogPolicy | None = None,
    ) -> CommandResponse:
        async def _op():
            pre_store = self.get_store(profile)
            await enforce_control_gate(self._control_gate_for(pre_store), profile=profile, command="key")
            async with self._sessions.attached_session(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                dialog_policy=dialog_policy,
            ) as (store, _state, host, session, own):
                vis = await host.async_get_window_visibility_state(session=session)
                executor = self._make_executor(store, profile=profile)
                data, paced_wait, pacing_info = await executor.press_key(
                    session,
                    store,
                    profile=profile,
                    key=key,
                    modifiers=modifiers,
                    pace=pace,
                    fast=fast,
                    visibility=vis,
                    ownership=own,
                )
                data["window_count"] = await host.async_count_visible_windows(session=session)
                self._record_session_flags(data, session)
                return data, vis, own, paced_wait, pacing_info

        return await self._run_command(
            command="key",
            profile=profile,
            use_lock=True,
            fn=_op,
            on_pause=on_pause,
            pause_wait_timeout=pause_wait_timeout,
            cdp_http=cdp_http,
            port=port,
        )

    async def scroll(
        self,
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
        on_pause: PauseBehavior = "fail",
        pause_wait_timeout: float = 600.0,
        dialog_policy: DialogPolicy | None = None,
    ) -> CommandResponse:
        async def _op():
            pre_store = self.get_store(profile)
            await enforce_control_gate(self._control_gate_for(pre_store), profile=profile, command="scroll")
            async with self._sessions.attached_session(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                dialog_policy=dialog_policy,
            ) as (store, _state, host, session, own):
                vis = await host.async_get_window_visibility_state(session=session)
                executor = self._make_executor(store, profile=profile)
                data, paced_wait, pacing_info = await executor.scroll(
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
                )
                page_count, win_count = await self._sessions.collect_runtime_counts(session, host)
                data["page_tab_count"] = page_count
                data["window_count"] = win_count
                self._record_session_flags(data, session)
                return data, vis, own, paced_wait, pacing_info

        return await self._run_command(
            command="scroll",
            profile=profile,
            use_lock=True,
            fn=_op,
            on_pause=on_pause,
            pause_wait_timeout=pause_wait_timeout,
            cdp_http=cdp_http,
            port=port,
        )

    async def batch(
        self,
        steps: str | Sequence[dict[str, Any] | BatchStep],
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        stop_on_error: bool = True,
        fast: bool | None = None,
        on_pause: PauseBehavior = "fail",
        pause_wait_timeout: float = 600.0,
        dialog_policy: DialogPolicy | None = None,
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

    async def pause(
        self,
        *,
        profile: str = "default",
        reason: str = "user_takeover",
    ) -> CommandResponse:
        """Mark profile control gate as paused (user manual intervention)."""
        async def _op():
            store = self.get_store(profile)
            state = store.load_state()
            dec = store.set_control_status("paused", reason=reason)
            self._overlay.notify_control(profile, "paused", reason=reason)
            self._overlay.notify_lease(profile, active=False, waiting=True, ttl_seconds=30.0)
            return (
                {"control_status": dec.status, "reason": dec.reason},
                "unknown",
                state.ownership,
                0.0,
                None,
            )

        return await self._run_command(command="pause", profile=profile, use_lock=False, fn=_op)

    async def resume(
        self,
        *,
        profile: str = "default",
    ) -> CommandResponse:
        """Hand control back to Agent by restoring control gate to running."""
        async def _op():
            store = self.get_store(profile)
            state = store.load_state()
            dec = store.set_control_status("running", reason="")
            self._overlay.notify_control(profile, "running", reason="")
            self._overlay.notify_lease(profile, active=False, waiting=False, hold_seconds=4.0)
            return (
                {"control_status": dec.status, "reason": dec.reason},
                "unknown",
                state.ownership,
                0.0,
                None,
            )

        return await self._run_command(command="resume", profile=profile, use_lock=False, fn=_op)

    async def abort(
        self,
        *,
        profile: str = "default",
        reason: str = "user_aborted",
    ) -> CommandResponse:
        """Immediately abort active/waiting Agent operations on this profile."""
        async def _op():
            store = self.get_store(profile)
            state = store.load_state()
            dec = store.set_control_status("aborted", reason=reason)
            self._overlay.notify_control(profile, "aborted", reason=reason)
            return (
                {"control_status": dec.status, "reason": dec.reason},
                "unknown",
                state.ownership,
                0.0,
                None,
            )

        return await self._run_command(command="abort", profile=profile, use_lock=False, fn=_op)

    async def overlay_start(
        self,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        auto_takeover_on_click: bool = True,
    ) -> CommandResponse:
        """Start (or re-attach) the OS-native zero-DOM-injection overlay for the active browser."""
        async def _op():
            st_data, vis, own = await self._sessions.status(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
            )
            cdp_port_val = int(st_data.get("cdp_port") or 0)
            target_pids = self._resolve_overlay_target_pids(profile, cdp_port_val)
            ov = await asyncio.to_thread(
                self._overlay.start,
                profile=profile,
                cdp_port=cdp_port_val,
                target_pids=target_pids,
                auto_takeover_on_click=auto_takeover_on_click,
            )
            self._push_overlay_viewport(profile, st_data.get("viewport"))
            return ov, vis, own, 0.0, None

        return await self._run_command(command="overlay", profile=profile, use_lock=False, fn=_op)

    async def overlay_status(
        self,
        *,
        profile: str = "default",
    ) -> CommandResponse:
        """Inspect native overlay status and platform capabilities."""
        async def _op():
            state = self.get_store(profile).load_state()
            ov = await asyncio.to_thread(self._overlay.status, profile)
            return ov, "unknown", state.ownership, 0.0, None

        return await self._run_command(command="overlay", profile=profile, use_lock=False, fn=_op)

    async def overlay_stop(
        self,
        *,
        profile: str = "default",
    ) -> CommandResponse:
        """Stop the OS-native overlay helper without closing the browser."""
        async def _op():
            state = self.get_store(profile).load_state()
            ov = await asyncio.to_thread(self._overlay.stop, profile)
            return ov, "unknown", state.ownership, 0.0, None

        return await self._run_command(command="overlay", profile=profile, use_lock=False, fn=_op)

    async def recipe_save(
        self,
        recipe: RecipeDefinition | dict[str, Any] | str,
        *,
        profile: str = "default",
    ) -> CommandResponse:
        """Validate and persist a reusable fixed-workflow Stage 3 recipe."""
        async def _op():
            saved = self._recipes.save(recipe)
            return (
                {
                    "saved": True,
                    "recipe": saved.model_dump(),
                    "path": str(self._paths.recipe_path(saved.name)),
                },
                "unknown",
                "none",
                0.0,
                None,
            )

        return await self._run_command(command="recipe", profile=profile, use_lock=False, fn=_op)

    async def recipe_list(self, *, profile: str = "default") -> CommandResponse:
        """List saved Stage 3 recipes with preconditions and variable names."""
        async def _op():
            items = self._recipes.list_recipes()
            return {"count": len(items), "recipes": items}, "unknown", "none", 0.0, None

        return await self._run_command(command="recipe", profile=profile, use_lock=False, fn=_op)

    async def recipe_show(self, name: str, *, profile: str = "default") -> CommandResponse:
        """Read full definition of a saved Stage 3 recipe."""
        async def _op():
            rec = self._recipes.load(name)
            return {"recipe": rec.model_dump()}, "unknown", "none", 0.0, None

        return await self._run_command(command="recipe", profile=profile, use_lock=False, fn=_op)

    async def recipe_delete(self, name: str, *, profile: str = "default") -> CommandResponse:
        """Delete a saved Stage 3 recipe by name."""
        async def _op():
            deleted = self._recipes.delete(name)
            return {"name": name, "deleted": deleted}, "unknown", "none", 0.0, None

        return await self._run_command(command="recipe", profile=profile, use_lock=False, fn=_op)

    async def recipe_patch_step(
        self,
        name: str,
        step_index: int,
        *,
        anchor: RecipeAnchor | dict[str, Any] | None = None,
        label: str | None = None,
        text_template: str | None = None,
        url_pattern: str | None = None,
        irreversible: bool | None = None,
        profile: str = "default",
    ) -> CommandResponse:
        """Self-heal a single broken step in a saved recipe and increment version."""
        async def _op():
            patched = self._recipes.patch_step(
                name,
                step_index,
                anchor=anchor,
                label=label,
                text_template=text_template,
                url_pattern=url_pattern,
                irreversible=irreversible,
            )
            return {"patched": True, "recipe": patched.model_dump()}, "unknown", "none", 0.0, None

        return await self._run_command(command="recipe", profile=profile, use_lock=False, fn=_op)

    async def recipe_run(
        self,
        name: str,
        *,
        variables: dict[str, str] | None = None,
        start_step: int = 0,
        after_takeover: AfterTakeoverPolicy = "handoff",
        stop_before_irreversible: bool = True,
        skip_gates: bool = False,
        dry_run: bool = False,
        fast: bool | None = None,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        on_pause: PauseBehavior = "wait",
        pause_wait_timeout: float = 600.0,
        dialog_policy: DialogPolicy | None = None,
    ) -> CommandResponse:
        """Execute a validated fixed-workflow recipe with 0 LLM tokens and safe takeover handling.

        Default `after_takeover="handoff"` NEVER blindly resumes old steps after user intervention:
        it waits silently (0 tokens) until the user hands control back, then returns page diff,
        fresh compact AX snapshot, completed steps, and remaining steps for Agent reassessment.
        Opt-in `after_takeover="verify"` continues ONLY when strict 4-way invariance holds
        (same tab, same URL origin+path, next step non-irreversible, next anchor uniquely present
        and enabled) — otherwise automatically downgrades to `handoff`.
        """
        started = time.monotonic()
        visibility: WindowVisibilityState = "unknown"
        ownership: OwnershipMode = "none"
        resumed_any = False

        try:
            self._paths.ensure_profile_dirs(profile)
            recipe = self._recipes.load(name)
            current_start = int(start_step)
            prior_results: list[dict[str, Any]] = []
            total_paced = 0.0
            last_pacing: dict[str, Any] | None = None
            all_new_tabs: list[str] = []

            while True:
                try:
                    async with self._make_lock(profile).acquire():
                        pre_store = self.get_store(profile)
                        # Check if already paused before acquiring CDP session.
                        try:
                            await enforce_control_gate(
                                self._control_gate_for(pre_store),
                                profile=profile,
                                command="recipe",
                            )
                        except ControlBlockedError as pre_pause:
                            pre_pause.details.setdefault("recipe", recipe.name)
                            pre_pause.details.setdefault("interrupted_step_index", current_start)
                            pre_pause.details.setdefault("completed_steps", len(prior_results))
                            pre_pause.details.setdefault("total_steps", len(recipe.steps))
                            pre_pause.details.setdefault("partial_results", [])
                            pre_pause.details.setdefault(
                                "remaining_steps",
                                [
                                    {
                                        "index": i,
                                        "op": s.op,
                                        "label": s.label,
                                        "irreversible": s.irreversible,
                                        "anchor": s.anchor.model_dump() if s.anchor else None,
                                    }
                                    for i, s in enumerate(recipe.steps[current_start:], start=current_start)
                                ],
                            )
                            raise

                        async with self._sessions.attached_session(
                            profile=profile,
                            cdp_http=cdp_http,
                            port=port,
                            dialog_policy=dialog_policy,
                        ) as (store, _state, host, session, own):
                            self._overlay.notify_lease(profile, active=True, waiting=False, ttl_seconds=90.0)
                            try:
                                ownership = own
                                visibility = await host.async_get_window_visibility_state(session=session)
                                executor = self._make_executor(store, profile=profile)
                                data, pw, pi = await execute_recipe_on_session(
                                    session,
                                    store,
                                    host,
                                    executor,
                                    recipe,
                                    profile=profile,
                                    variables=variables,
                                    start_step=current_start,
                                    stop_before_irreversible=stop_before_irreversible,
                                    skip_gates=skip_gates,
                                    dry_run=dry_run,
                                    fast=fast,
                                    visibility=visibility,
                                    ownership=own,
                                    clock=self._clock,
                                    on_overlay_label=lambda lbl: self._overlay.notify_action(
                                        profile, "recipe", label=lbl
                                    ),
                                )
                                self._record_session_flags(data, session)
                            finally:
                                self._overlay.notify_lease(profile, active=False, waiting=False, hold_seconds=4.0)
                            total_paced += pw
                            if pi is not None:
                                last_pacing = pi
                            all_new_tabs.extend(data.get("new_tabs_opened") or ())
                            if prior_results and isinstance(data.get("results"), list):
                                merged = prior_results + list(data["results"])
                                data["results"] = merged
                                data["completed_steps"] = len(merged)
                            data["after_takeover_policy"] = after_takeover
                            data["resumed_from_pause"] = resumed_any
                            data["new_tabs_opened"] = all_new_tabs
                            final_data = data
                            break
                except ControlBlockedError as pause_exc:
                    if pause_exc.code != ErrorCode.EXECUTION_PAUSED or on_pause != "wait":
                        raise

                    # Lock and CDP session are released! Wait with 0 tokens until user clicks [交回 Agent].
                    interrupted_idx = int(pause_exc.details.get("interrupted_step_index", current_start))
                    step_partials = list(pause_exc.details.get("partial_results") or [])
                    prior_results.extend(step_partials)
                    before_page = dict(pause_exc.details.get("before_takeover_page") or {})
                    remaining_steps = list(pause_exc.details.get("remaining_steps") or [])

                    wait_data, visibility, ownership = await self._wait_until_resumed_unlocked(
                        profile=profile,
                        cdp_http=cdp_http,
                        port=port,
                        timeout=pause_wait_timeout,
                    )
                    if not wait_data.get("resumed"):
                        cur_page = wait_data.get("current_page") or {}
                        final_data = {
                            "recipe": recipe.name,
                            "status": "still_paused",
                            "after_takeover_policy": after_takeover,
                            "paused_and_resumed": False,
                            "still_paused": True,
                            "action_skipped_for_recheck": True,
                            "pause_reason": redact_text(pause_exc.message),
                            "waited_seconds": wait_data.get("waited_seconds", 0.0),
                            "interrupted_step_index": interrupted_idx,
                            "completed_steps": len(prior_results),
                            "total_steps": len(recipe.steps),
                            "results": prior_results,
                            "remaining_steps": remaining_steps,
                            "page_tab_count": int(cur_page.get("page_tab_count") or 0),
                            "window_count": int(cur_page.get("window_count") or 0),
                            "current_page": cur_page,
                        }
                        break

                    resumed_any = True
                    # Inspect fresh post-takeover page & compact AX snapshot before deciding!
                    after_page: dict[str, Any] = dict(wait_data.get("current_page") or {})
                    fresh_snap = None
                    async with self._make_lock(profile).acquire():
                        try:
                            store_post, _st_post, host_post, sess_post, own_post = (
                                await self._sessions.open_attached_session(
                                    profile=profile,
                                    cdp_http=cdp_http,
                                    port=port,
                                )
                            )
                            ownership = own_post
                            try:
                                visibility = await host_post.async_get_window_visibility_state(session=sess_post)
                                post_targets = await sess_post.get_page_targets()
                                post_info = await read_sanitized_page_info(sess_post)
                                post_wins = await host_post.async_count_visible_windows(session=sess_post)
                                after_page = {
                                    "target_id": str(sess_post.tab_id or ""),
                                    "url": str(post_info.get("url") or ""),
                                    "title": str(post_info.get("title") or ""),
                                    "viewport": post_info.get("viewport"),
                                    "page_tab_count": len(post_targets),
                                    "window_count": post_wins,
                                }
                                fresh_snap = await capture_ax_snapshot(
                                    sess_post,
                                    interactive_only=True,
                                    page_tab_count=len(post_targets),
                                    clock=self._clock,
                                )
                                store_post.save_snapshot(fresh_snap)
                            finally:
                                await sess_post.close()
                        except Exception:
                            fresh_snap = None

                    page_changed = False
                    if before_page:
                        if (
                            before_page.get("target_id")
                            and after_page.get("target_id")
                            and before_page.get("target_id") != after_page.get("target_id")
                        ):
                            page_changed = True
                        elif (
                            before_page.get("url")
                            and after_page.get("url")
                            and url_origin_and_path(str(before_page["url"]))
                            != url_origin_and_path(str(after_page["url"]))
                        ):
                            page_changed = True
                        elif (
                            int(before_page.get("page_tab_count") or 0) > 0
                            and int(after_page.get("page_tab_count") or 0)
                            != int(before_page.get("page_tab_count") or 0)
                        ):
                            page_changed = True

                    # Opt-in `verify` policy: continue ONLY if strict 4-way invariance holds!
                    next_step = (
                        recipe.steps[interrupted_idx]
                        if 0 <= interrupted_idx < len(recipe.steps)
                        else None
                    )
                    downgraded_reason = ""
                    if after_takeover == "verify":
                        inv_ok, inv_reason = check_takeover_invariance(
                            before_page=before_page,
                            after_page=after_page,
                            fresh_snapshot=fresh_snap,
                            next_step=next_step,
                        )
                        if inv_ok:
                            current_start = interrupted_idx
                            continue
                        downgraded_reason = inv_reason

                    # Default `handoff` (or auto-downgraded from `verify`): ZERO blind clicks!
                    final_data = {
                        "recipe": recipe.name,
                        "status": "interrupted_by_takeover",
                        "after_takeover_policy": after_takeover,
                        "downgraded_from_verify": bool(downgraded_reason),
                        "invariance_failure_reason": downgraded_reason,
                        "paused_and_resumed": True,
                        "still_paused": False,
                        "action_skipped_for_recheck": True,
                        "pause_reason": redact_text(pause_exc.message),
                        "waited_seconds": wait_data.get("waited_seconds", 0.0),
                        "interrupted_step_index": interrupted_idx,
                        "completed_steps": len(prior_results),
                        "total_steps": len(recipe.steps),
                        "results": prior_results,
                        "remaining_steps": remaining_steps,
                        "page_changed_during_takeover": page_changed,
                        "before_takeover_page": before_page,
                        "current_page": after_page,
                        "current_snapshot": (
                            serialize_snapshot_output(fresh_snap, include_elements=False)
                            if fresh_snap is not None
                            else None
                        ),
                        "page_tab_count": int(after_page.get("page_tab_count") or 0),
                        "window_count": int(after_page.get("window_count") or 0),
                        "recommended_action": "agent_reassess_before_continuing",
                    }
                    break

            elapsed_ms = int((time.monotonic() - started) * 1000)
            state = self.get_store(profile).load_state()
            consecutive = (
                int(last_pacing["consecutive_actions"])
                if last_pacing and "consecutive_actions" in last_pacing
                else state.pacing.consecutive_actions
            )
            next_cd = (
                float(last_pacing["next_recommended_cooldown_seconds"])
                if last_pacing and "next_recommended_cooldown_seconds" in last_pacing
                else state.pacing.next_recommended_cooldown_seconds
            )
            rec_dialogs = list(final_data.pop("_dialogs_handled", None) or ())
            rec_mw_fb = bool(final_data.pop("_main_world_fallback", False))
            meta = CommandMeta(
                visibility=visibility,
                ownership=ownership,
                paced_wait_seconds=round(float(total_paced), 3),
                consecutive_actions=consecutive,
                next_recommended_cooldown_seconds=round(float(next_cd), 2),
                elapsed_ms=elapsed_ms,
                page_tab_count=int(final_data.get("page_tab_count") or 0),
                window_count=int(final_data.get("window_count") or 0),
                new_tabs_opened=[str(t) for t in final_data.get("new_tabs_opened") or ()],
                resumed_from_pause=resumed_any,
                main_world_fallback=rec_mw_fb,
                dialogs_handled=rec_dialogs,
            )
            return CommandResponse(
                ok=True,
                command="recipe",
                profile=profile,
                data=final_data,
                meta=meta,
                error=None,
            )
        except OoneBrowserError as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            safe_details = redact_mapping(exc.details)
            return CommandResponse(
                ok=False,
                command="recipe",
                profile=profile,
                data=None,
                meta=CommandMeta(visibility=visibility, ownership=ownership, elapsed_ms=elapsed_ms),
                error=ErrorPayload(
                    code=exc.code.value,
                    message=redact_text(exc.message),
                    recoverable=exc.recoverable,
                    details=safe_details if isinstance(safe_details, dict) else {},
                ),
            )
        except Exception as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            return CommandResponse(
                ok=False,
                command="recipe",
                profile=profile,
                data=None,
                meta=CommandMeta(visibility=visibility, ownership=ownership, elapsed_ms=elapsed_ms),
                error=ErrorPayload(
                    code=ErrorCode.INTERNAL_ERROR.value,
                    message=redact_text(f"{type(exc).__name__}: {exc}"),
                    recoverable=False,
                    details={},
                ),
            )

    async def await_resume(
        self,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        timeout: float = 600.0,
    ) -> CommandResponse:
        """Wait quietly without consuming LLM tokens until user clicks resume or aborts."""
        async def _op():
            data, vis, own = await self._wait_until_resumed_unlocked(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
                timeout=timeout,
            )
            cur_page = data.get("current_page") or {}
            data["page_tab_count"] = int(cur_page.get("page_tab_count") or 0)
            data["window_count"] = int(cur_page.get("window_count") or 0)
            return data, vis, own, 0.0, None

        return await self._run_command(command="await_resume", profile=profile, use_lock=False, fn=_op)

    async def wait(
        self,
        *,
        seconds: float | None = None,
        reading_chars: int | None = None,
        cooldown: bool = False,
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
                dry_run=dry_run,
                fast=fast,
            )
            return data, "unknown", state.ownership, float(data.get("slept_seconds") or 0.0), None

        return await self._run_command(command="wait", profile=profile, use_lock=False, fn=_op)

    async def watch(
        self,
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
            store, _state, host, session, own = await self._sessions.open_attached_session(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
            )
            callback_results: list[dict[str, Any]] = []

            async def _handle_event(ev: WatchEvent) -> None:
                if argv is not None:
                    cb_res = await run_external_callback(argv, ev, timeout=callback_timeout)
                    callback_results.append({"event_id": ev.event_id, **cb_res})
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
                await session.close()

        return await self._run_command(command="watch", profile=profile, use_lock=False, fn=_op)
