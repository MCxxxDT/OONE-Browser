"""Control gate (pause/resume/abort/await-resume) and native overlay domain service mixin."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import time
from typing import Any

from ..core.window_host import parse_cdp_port
from ..errors import ControlBlockedError, ErrorCode, OoneBrowserError
from ..hooks import enforce_control_gate
from ..models import CommandResponse, OwnershipMode, WindowVisibilityState
from ..overlay import is_auto_overlay_enabled
from ..overlay.protocol import (
    acquire_overlay_start_lock,
    is_overlay_process_alive,
    ping_overlay_udp,
    read_overlay_info,
    remove_overlay_info,
    resolve_pause_wait_timeout,
)


class ControlServiceMixin:
    """Manual takeover gate (`pause`/`resume`/`abort`/`await_resume`) and zero-DOM overlay control."""

    def _resolve_overlay_target_pids(self: Any, profile: str, cdp_port: int) -> list[int]:
        state = self.get_store(profile).load_state()
        pids: set[int] = set()
        if cdp_port <= 0 or state.cdp_port == cdp_port:
            pids.update(int(p) for p in state.owned_pids if int(p) > 0)
        if cdp_port > 0:
            try:
                pids.update(int(p) for p in self._listening_pids_fn(cdp_port) if int(p) > 0)
            except (OSError, RuntimeError, ValueError, TypeError):
                pass
        return sorted(pids)

    def _set_overlay_last_error(self: Any, profile: str, message: str | None) -> None:
        errs = getattr(self, "_overlay_last_errors", None)
        if not isinstance(errs, dict):
            errs = {}
            self._overlay_last_errors = errs
        if message:
            errs[profile] = str(message)[:160]
        else:
            errs.pop(profile, None)

    def _build_overlay_meta(
        self: Any,
        *,
        command: str,
        profile: str,
        visibility: WindowVisibilityState,
    ) -> dict[str, Any] | None:
        from ..command_registry import AGENT_CONTROL_COMMANDS

        if command not in AGENT_CONTROL_COMMANDS and command not in {"start", "show"}:
            return None
        target_vis = visibility in {"visible_foreground", "visible_unfocused"}
        if self._paths.overlay_disabled_flag_path(profile).is_file():
            return {
                "running": False,
                "disabled": True,
                "overlay_shown": False,
                "target_visible": target_vis,
                "warning": "overlay_disabled: profile has .overlay_disabled flag; run `oone-browser overlay start` to restore",
            }
        if not is_auto_overlay_enabled(self._auto_overlay):
            return None
        running = is_overlay_process_alive(self._paths, profile, cleanup_stale=False) is not None
        last_err = str(getattr(self, "_overlay_last_errors", {}).get(profile) or "")
        out: dict[str, Any] = {
            "running": running,
            "disabled": False,
            "overlay_shown": bool(running and target_vis),
            "target_visible": target_vis,
        }
        if last_err:
            out["error"] = last_err
            out["warning"] = f"overlay_start_failed: {last_err}"
        elif running and visibility in {"minimized", "hidden"}:
            out["warning"] = "window_minimized_overlay_hidden: run `oone-browser show` to restore window & overlay"
        elif not running and visibility != "unknown":
            out["warning"] = "overlay_not_running: run `oone-browser overlay start` to attach"
        return out

    async def _ensure_overlay_for_command(
        self: Any,
        profile: str,
        *,
        cdp_http: str | None = None,
        port: int | None = None,
    ) -> None:
        """Auto-start or retarget the native overlay when Agent controls an already-open browser."""
        if not is_auto_overlay_enabled(self._auto_overlay):
            return
        if self._paths.overlay_disabled_flag_path(profile).is_file():
            return
        if not hasattr(self._overlay, "start"):
            return
        state = self.get_store(profile).load_state()
        cdp_port_val = int(port or 0)
        if cdp_port_val <= 0 and cdp_http:
            cdp_port_val = parse_cdp_port(cdp_http, 0)
        if cdp_port_val <= 0:
            cdp_port_val = int(state.cdp_port or 0)
        if cdp_port_val <= 0:
            return

        live_info = is_overlay_process_alive(self._paths, profile, cleanup_stale=False)
        if live_info is not None:
            self._set_overlay_last_error(profile, None)
            if int(live_info.get("cdp_port") or 0) != cdp_port_val:
                target_pids = self._resolve_overlay_target_pids(profile, cdp_port_val)
                if target_pids:
                    self._overlay.notify_target(profile, target_pids)
            return

        def _retarget_if_needed(info: dict[str, Any]) -> None:
            if int(info.get("cdp_port") or 0) != cdp_port_val:
                retarget_pids = self._resolve_overlay_target_pids(profile, cdp_port_val)
                if retarget_pids:
                    self._overlay.notify_target(profile, retarget_pids)

        def _revive_under_lock() -> None:
            with acquire_overlay_start_lock(self._paths, profile, timeout=5.0):
                rechecked = is_overlay_process_alive(self._paths, profile, cleanup_stale=False)
                if rechecked is not None:
                    self._set_overlay_last_error(profile, None)
                    _retarget_if_needed(rechecked)
                    return
                stale = read_overlay_info(self._paths, profile)
                if stale is not None:
                    live_udp = ping_overlay_udp(self._paths, profile, timeout=0.15)
                    if live_udp is not None:
                        self._set_overlay_last_error(profile, None)
                        _retarget_if_needed(live_udp)
                        return
                    tok = str(stale.get("token") or "")
                    remove_overlay_info(self._paths, profile, expected_token=tok or None)
                target_pids = self._resolve_overlay_target_pids(profile, cdp_port_val)
                if not target_pids:
                    self._set_overlay_last_error(profile, "no_target_pids_for_cdp_port")
                    return
                from ..space_manager import get_space_pinned_hwnd

                pinned = get_space_pinned_hwnd(self._paths, profile)
                start_kw: dict[str, Any] = {
                    "profile": profile,
                    "cdp_port": cdp_port_val,
                    "target_pids": target_pids,
                    "wait_timeout": 2.5,
                }
                if pinned > 0:
                    start_kw["target_hwnd"] = pinned
                ov_res = self._overlay.start(**start_kw)
                if isinstance(ov_res, dict) and not ov_res.get("running"):
                    self._set_overlay_last_error(profile, str(ov_res.get("reason") or "overlay_start_failed"))
                else:
                    self._set_overlay_last_error(profile, None)

        try:
            await asyncio.to_thread(_revive_under_lock)
        except (OoneBrowserError, OSError, RuntimeError, ValueError, TypeError) as exc:
            self._set_overlay_last_error(profile, f"{type(exc).__name__}: {exc}")

    def _push_overlay_viewport(self: Any, profile: str, viewport: Any) -> None:
        if isinstance(viewport, dict):
            w = float(viewport.get("width") or 0.0)
            h = float(viewport.get("height") or 0.0)
            dpr = float(viewport.get("device_scale_factor") or 1.0)
            if w > 0 and h > 0:
                self._overlay.notify_viewport(profile, width=w, height=h, device_scale_factor=dpr)

    def _finish_wait_lease(self: Any, profile: str, store: Any, outcome: str) -> None:
        waiters = getattr(self, "_resume_waiters", None)
        remaining = 0
        if isinstance(waiters, dict):
            remaining = max(0, waiters.get(profile, 1) - 1)
            if remaining > 0:
                waiters[profile] = remaining
            else:
                waiters.pop(profile, None)
        if outcome == "still_paused":
            self._overlay.notify_lease(profile, active=False, waiting=True, ttl_seconds=15.0)
        elif outcome in {"cancelled", "aborted"}:
            if remaining == 0:
                self._overlay.notify_lease(profile, active=False, waiting=False, hold_seconds=0.0)
        elif store.get_control_status().status != "paused":
            self._overlay.notify_lease(profile, active=False, waiting=False, hold_seconds=6.0)

    async def _wait_until_resumed_unlocked(
        self: Any,
        *,
        profile: str,
        cdp_http: str | None = None,
        port: int | None = None,
        timeout: float | None = None,
        poll_interval: float = 0.2,
    ) -> tuple[dict[str, Any], WindowVisibilityState, OwnershipMode]:
        """Wait quietly (zero LLM tokens, outside action.lock) until user hands control back."""
        store = self.get_store(profile)
        gate = self._control_gate_for(store)
        eff_timeout = resolve_pause_wait_timeout() if timeout is None else float(timeout)
        total_wait = max(0.2, eff_timeout)
        step = max(0.05, float(poll_interval))
        deadline = float(self._clock.monotonic()) + total_wait
        wall_elapsed = 0.0
        waited = 0.0
        last_lease_ping = -999.0
        outcome = "cancelled"
        waiters = getattr(self, "_resume_waiters", None)
        if isinstance(waiters, dict):
            waiters[profile] = waiters.get(profile, 0) + 1

        try:
            while True:
                now_mono = time.monotonic()
                if (now_mono - last_lease_ping) >= 2.0:
                    self._overlay.notify_lease(profile, active=False, waiting=True, ttl_seconds=12.0)
                    last_lease_ping = now_mono
                try:
                    await enforce_control_gate(gate, profile=profile, command="await_resume")
                    outcome = "resumed"
                    break
                except ControlBlockedError as exc:
                    if exc.code == ErrorCode.EXECUTION_ABORTED:
                        outcome = "aborted"
                        raise
                    if float(self._clock.monotonic()) >= deadline or wall_elapsed >= total_wait:
                        outcome = "still_paused"
                        st_data, vis, own = await self._sessions.status(
                            profile=profile, cdp_http=cdp_http, port=port
                        )
                        return (
                            {
                                "resumed": False,
                                "still_paused": True,
                                "waited_seconds": round(waited, 2),
                                "control_reason": exc.message,
                                "next_action": "continue_await_resume",
                                "continuation_hint": (
                                    "Human is still operating the browser. Do NOT end your turn or ask the user; "
                                    "immediately call await-resume again until resumed or aborted."
                                ),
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
            self._finish_wait_lease(profile, store, outcome)

        st_data, vis, own = await self._sessions.status(
            profile=profile, cdp_http=cdp_http, port=port
        )
        return (
            {
                "resumed": True,
                "still_paused": False,
                "waited_seconds": round(waited, 2),
                "next_action": "reobserve_and_continue",
                "continuation_hint": (
                    "Human handed control back. Do NOT stop or ask the user; immediately re-observe the page "
                    "(snapshot/read) and continue unfinished task steps."
                ),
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

    async def pause(
        self: Any,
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
        self: Any,
        *,
        profile: str = "default",
    ) -> CommandResponse:
        """Hand control back to Agent by restoring control gate to running."""
        async def _op():
            store = self.get_store(profile)
            state = store.load_state()
            dec = store.set_control_status("running", reason="")
            self._overlay.notify_control(profile, "running", reason="")
            return (
                {"control_status": dec.status, "reason": dec.reason},
                "unknown",
                state.ownership,
                0.0,
                None,
            )

        return await self._run_command(command="resume", profile=profile, use_lock=False, fn=_op)

    async def abort(
        self: Any,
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

    async def await_resume(
        self: Any,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        timeout: float | None = None,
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

    async def overlay_start(
        self: Any,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        auto_takeover_on_click: bool = True,
    ) -> CommandResponse:
        """Start (or re-attach) the OS-native zero-DOM-injection overlay for the active browser."""
        async def _op():
            with suppress(OSError):
                self._paths.overlay_disabled_flag_path(profile).unlink(missing_ok=True)
            st_data, vis, own = await self._sessions.status(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
            )
            cdp_port_val = int(st_data.get("cdp_port") or 0)
            target_pids = self._resolve_overlay_target_pids(profile, cdp_port_val)
            from ..space_manager import get_space_pinned_hwnd

            pinned = get_space_pinned_hwnd(self._paths, profile)
            ov_kw: dict[str, Any] = {
                "profile": profile,
                "cdp_port": cdp_port_val,
                "target_pids": target_pids,
                "auto_takeover_on_click": auto_takeover_on_click,
            }
            if pinned > 0:
                ov_kw["target_hwnd"] = pinned
            ov = await asyncio.to_thread(self._overlay.start, **ov_kw)
            self._push_overlay_viewport(profile, st_data.get("viewport"))
            return ov, vis, own, 0.0, None

        return await self._run_command(command="overlay", profile=profile, use_lock=False, fn=_op)

    async def overlay_status(
        self: Any,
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
        self: Any,
        *,
        profile: str = "default",
    ) -> CommandResponse:
        """Stop the OS-native overlay helper without closing the browser."""
        async def _op():
            state = self.get_store(profile).load_state()
            ov = await asyncio.to_thread(self._overlay.stop, profile)
            return ov, "unknown", state.ownership, 0.0, None

        return await self._run_command(command="overlay", profile=profile, use_lock=False, fn=_op)
