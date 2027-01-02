"""Thin unified BrowserService facade shared by CLI, MCP, and Daemon entry points.

Domain operations are cleanly split into cohesive submodules under `oone_browser.services`:
- `services.session_ops`: session lifecycle, navigation, snapshot, read, screenshot
- `services.action_ops`: human-paced click/type/key/scroll, batch, wait
- `services.control_ops`: pause/resume/abort/await-resume and native overlay
- `services.recipe_ops`: recipe CRUD, semantic recording, and 0-token replay
- `services.io_ops`: file upload/downloads, 0600 state export/import, zero-Runtime logs, watch
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
import random
import time
from typing import TYPE_CHECKING, Any

from .actions import ActionExecutor
from .command_registry import AGENT_CONTROL_COMMANDS as _AGENT_CONTROL_COMMANDS
from .core.clock import Clock, DEFAULT_CLOCK
from .core.redaction import redact_mapping, redact_text
from .errors import ControlBlockedError, ErrorCode, OoneBrowserError
from .hooks import (
    CompositeEventObserver,
    ControlGate,
    EventObserver,
    StateStoreControlGate,
    TelemetrySink,
    emit_telemetry,
    resolve_telemetry_sink,
)
from .models import (
    CommandMeta,
    CommandResponse,
    ErrorPayload,
    OwnershipMode,
    PauseBehavior,
    WindowVisibilityState,
)
from .overlay import OverlayManager
from .overlay.protocol import resolve_overlay_hold_seconds
from .paths import BrowserPaths
from .platform import ProfileProcessInfo, listening_pids_on_port
from .recipes import RecipeStore
from .services import (
    ActionServiceMixin,
    ControlServiceMixin,
    IoServiceMixin,
    RecipeServiceMixin,
    SessionServiceMixin,
)
from .session_manager import DEFAULT_USER_PROBE_PORTS, SessionManager
from .state_store import CrossProcessFileLock, ProfileStateStore

if TYPE_CHECKING:
    import httpx

    from .core.transport import CdpWebSocket
    from .core.window_host import ChromeWindowHost


class BrowserService(
    SessionServiceMixin,
    ActionServiceMixin,
    ControlServiceMixin,
    RecipeServiceMixin,
    IoServiceMixin,
):
    """Single source-of-truth service facade invoked identically by CLI, MCP, and Daemon."""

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
        self._resume_waiters: dict[str, int] = {}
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

    def is_waiting_for_resume(self, profile: str = "default") -> bool:
        """Return True while at least one caller is actively awaiting human takeover handoff on `profile`."""
        return self._resume_waiters.get(profile, 0) > 0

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

    @staticmethod
    def _record_session_flags(data: dict[str, Any], session: Any) -> None:
        dialogs = session.consume_handled_dialogs()
        if dialogs:
            data["dialogs_handled"] = dialogs
            data["_dialogs_handled"] = dialogs
        if session.consume_main_world_fallback_flag():
            data["main_world_fallback"] = True
            data["_main_world_fallback"] = True

    def _build_success_meta(
        self,
        *,
        command: str,
        profile: str,
        data: Any,
        visibility: WindowVisibilityState,
        ownership: OwnershipMode,
        paced_wait: float,
        pacing_info: dict[str, Any] | None,
        elapsed_ms: int,
        resumed_from_pause: bool,
    ) -> CommandMeta:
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
        is_dict = isinstance(data, dict)
        return CommandMeta(
            visibility=visibility,
            ownership=ownership,
            paced_wait_seconds=round(float(paced_wait), 3),
            consecutive_actions=consecutive,
            next_recommended_cooldown_seconds=round(float(next_cd), 2),
            elapsed_ms=elapsed_ms,
            page_tab_count=int(data.get("page_tab_count") or 0) if is_dict else 0,
            window_count=int(data.get("window_count") or 0) if is_dict else 0,
            new_tabs_opened=[str(t) for t in data.get("new_tabs_opened") or ()] if is_dict else [],
            resumed_from_pause=resumed_from_pause,
            main_world_fallback=bool(data.pop("_main_world_fallback", False)) if is_dict else False,
            dialogs_handled=list(data.pop("_dialogs_handled", None) or ()) if is_dict else [],
            overlay=self._build_overlay_meta(command=command, profile=profile, visibility=visibility),
        )

    async def _handle_pause_wait(
        self,
        pause_exc: ControlBlockedError,
        *,
        profile: str,
        cdp_http: str | None,
        port: int | None,
        pause_wait_timeout: float,
    ) -> tuple[dict[str, Any], WindowVisibilityState, OwnershipMode, bool]:
        wait_data, visibility, ownership = await self._wait_until_resumed_unlocked(
            profile=profile,
            cdp_http=cdp_http,
            port=port,
            timeout=pause_wait_timeout,
        )
        resumed = bool(wait_data.get("resumed"))
        cur_page = wait_data.get("current_page") or {}
        data: dict[str, Any] = {
            "paused_and_resumed": resumed,
            "still_paused": bool(wait_data.get("still_paused")),
            "action_skipped_for_recheck": True,
            "pause_reason": redact_text(pause_exc.message),
            "waited_seconds": wait_data.get("waited_seconds", 0.0),
            "page_tab_count": int(cur_page.get("page_tab_count") or 0),
            "window_count": int(cur_page.get("window_count") or 0),
            "current_page": cur_page,
            "next_action": wait_data.get("next_action")
            or ("reobserve_and_continue" if resumed else "continue_await_resume"),
            "continuation_hint": wait_data.get("continuation_hint", ""),
        }
        if "completed_steps" in pause_exc.details:
            data["completed_steps"] = pause_exc.details["completed_steps"]
            data["total_steps"] = pause_exc.details.get("total_steps", 0)
            data["results"] = pause_exc.details.get("partial_results", [])
        return data, visibility, ownership, resumed

    async def _build_error_response(
        self,
        *,
        command: str,
        profile: str,
        visibility: WindowVisibilityState,
        ownership: OwnershipMode,
        elapsed_ms: int,
        code: str,
        message: str,
        recoverable: bool,
        details: dict[str, Any],
    ) -> CommandResponse:
        await emit_telemetry(
            self._telemetry_sink,
            event_name=f"command.{command}",
            command=command,
            visibility=visibility,
            ownership=ownership,
            ok=False,
            elapsed_ms=elapsed_ms,
            error_code=code,
        )
        return CommandResponse(
            ok=False,
            command=command,
            profile=profile,
            data=None,
            meta=CommandMeta(visibility=visibility, ownership=ownership, elapsed_ms=elapsed_ms),
            error=ErrorPayload(
                code=code,
                message=redact_text(message),
                recoverable=recoverable,
                details=details,
            ),
        )

    def _is_profile_paused(self, profile: str) -> bool:
        with suppress(Exception):
            return self.get_store(profile).get_control_status().status == "paused"
        return False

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
        try:
            if command != "profiles":
                self._paths.ensure_profile_dirs(profile)
            if leases_overlay and not self._is_profile_paused(profile):
                await self._ensure_overlay_for_command(profile, cdp_http=cdp_http, port=port)
                self._overlay.notify_lease(profile, active=True, waiting=False, ttl_seconds=90.0)
            try:
                if use_lock:
                    async with self._make_lock(profile).acquire():
                        data, visibility, ownership, paced_wait, pacing_info = await fn()
                else:
                    data, visibility, ownership, paced_wait, pacing_info = await fn()
            except ControlBlockedError as pause_exc:
                if pause_exc.code != ErrorCode.EXECUTION_PAUSED or on_pause != "wait":
                    raise
                data, visibility, ownership, resumed_from_pause = await self._handle_pause_wait(
                    pause_exc,
                    profile=profile,
                    cdp_http=cdp_http,
                    port=port,
                    pause_wait_timeout=pause_wait_timeout,
                )
                paced_wait, pacing_info = 0.0, None

            elapsed_ms = int((time.monotonic() - started) * 1000)
            meta = self._build_success_meta(
                command=command,
                profile=profile,
                data=data,
                visibility=visibility,
                ownership=ownership,
                paced_wait=paced_wait,
                pacing_info=pacing_info,
                elapsed_ms=elapsed_ms,
                resumed_from_pause=resumed_from_pause,
            )
            if command == "batch" and isinstance(data, dict) and data.get("all_ok") is False:
                first_err = next(
                    (
                        r["error"]
                        for r in (data.get("results") or ())
                        if isinstance(r, dict) and not r.get("ok") and isinstance(r.get("error"), dict)
                    ),
                    None,
                )
                err_code = str((first_err or {}).get("code") or data.get("nack_reason") or ErrorCode.INTERNAL_ERROR.value)
                err_msg = str((first_err or {}).get("message") or "Batch execution stopped due to a step failure.")
                err_rec = bool((first_err or {}).get("recoverable", True))
                err_det = dict((first_err or {}).get("details") or {})
                await emit_telemetry(
                    self._telemetry_sink,
                    event_name=f"command.{command}",
                    command=command,
                    visibility=visibility,
                    ownership=ownership,
                    ok=False,
                    elapsed_ms=elapsed_ms,
                    error_code=err_code,
                )
                return CommandResponse(
                    ok=False,
                    command=command,
                    profile=profile,
                    data=data,
                    meta=meta,
                    error=ErrorPayload(code=err_code, message=redact_text(err_msg), recoverable=err_rec, details=err_det),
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
            return CommandResponse(ok=True, command=command, profile=profile, data=data, meta=meta, error=None)
        except OoneBrowserError as exc:
            if exc.code == ErrorCode.JS_DIALOG_OPEN:
                with suppress(OSError):
                    self._paths.pending_dialog_flag_path(profile).touch()
            safe_details = redact_mapping(exc.details)
            err_own = (
                exc.details["ownership"]
                if ownership == "none" and exc.details.get("ownership") in {"managed", "external", "none"}
                else ownership
            )
            return await self._build_error_response(
                command=command,
                profile=profile,
                visibility=visibility,
                ownership=err_own,
                elapsed_ms=int((time.monotonic() - started) * 1000),
                code=exc.code.value,
                message=exc.message,
                recoverable=exc.recoverable,
                details=safe_details if isinstance(safe_details, dict) else {},
            )
        except Exception as exc:  # Boundary catch: convert unexpected runtime faults to INTERNAL_ERROR JSON envelope.
            return await self._build_error_response(
                command=command,
                profile=profile,
                visibility=visibility,
                ownership=ownership,
                elapsed_ms=int((time.monotonic() - started) * 1000),
                code=ErrorCode.INTERNAL_ERROR.value,
                message=f"{type(exc).__name__}: {exc}",
                recoverable=False,
                details={},
            )
        finally:
            if leases_overlay and not self._is_profile_paused(profile):
                self._overlay.notify_lease(
                    profile, active=False, waiting=False, hold_seconds=resolve_overlay_hold_seconds()
                )
