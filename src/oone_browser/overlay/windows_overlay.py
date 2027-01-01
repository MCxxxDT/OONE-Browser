"""Native Windows Win32 + GDI+ zero-DOM-injection dual-window transparent overlay.

- `glow_hwnd`: click-through layered frame flush with Chrome viewport, drawing GDI+ ambient glow & cursor.
- `pill_hwnd`: non-activating top-center concave control notch (`OONE`, `[接管 / ▶ 交回]`, `×`).
- Z-order docking walks `GW_HWNDPREV` above Chrome (never global `HWND_TOPMOST`); `WH_MOUSE_LL` posts `WM_APP_CLICK_PAUSE`.
"""

from __future__ import annotations

import argparse
from contextlib import suppress
import ctypes
import json
import os
import secrets
import socket
import sys
import time
from typing import Any

from ..paths import BrowserPaths
from ..state_store import ProfileStateStore
from .protocol import (
    DoubleEscapeDetector, OverlayCursorHold, OverlayVisibilityLease,
    get_pid_start_time, remove_overlay_info, resolve_cursor_hold_seconds,
    resolve_overlay_hold_seconds, write_overlay_info,
)
from .win32_gdiplus import (
    GA_ROOT as _GA_ROOT, GdiplusStartupInput as _GdiplusStartupInput,
    HOOKPROC as _HOOKPROC, MA_NOACTIVATE as _MA_NOACTIVATE, MSLLHOOKSTRUCT as _MSLLHOOKSTRUCT,
    SW_HIDE as _SW_HIDE, SWP_NOACTIVATE as _SWP_NOACTIVATE, SWP_SHOWWINDOW as _SWP_SHOWWINDOW,
    VK_ESCAPE as _VK_ESCAPE, WDA_EXCLUDEFROMCAPTURE as _WDA_EXCLUDEFROMCAPTURE,
    WH_MOUSE_LL as _WH_MOUSE_LL, WM_APP_CLICK_PAUSE as _WM_APP_CLICK_PAUSE,
    WM_DESTROY as _WM_DESTROY, WM_LBUTTONDOWN as _WM_LBUTTONDOWN, WM_LBUTTONUP as _WM_LBUTTONUP,
    WM_MOUSEACTIVATE as _WM_MOUSEACTIVATE, WM_MOUSELEAVE as _WM_MOUSELEAVE,
    WM_MOUSEMOVE as _WM_MOUSEMOVE, WM_RBUTTONDOWN as _WM_RBUTTONDOWN, WM_TIMER as _WM_TIMER,
    WNDCLASSEXW as _WNDCLASSEXW, WNDPROC as _WNDPROC, WS_EX_LAYERED as _WS_EX_LAYERED,
    WS_EX_NOACTIVATE as _WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW as _WS_EX_TOOLWINDOW,
    WS_EX_TRANSPARENT as _WS_EX_TRANSPARENT, WS_POPUP as _WS_POPUP,
    Win32GdiPlusApi as _Win32GdiPlusApi, is_pid_alive_win32 as _is_pid_alive_win32, wintypes,
)
from .win32_window import (
    compute_viewport_and_notch_layout as _compute_viewport_and_notch_win32,
    find_insert_after_above_chrome as _find_insert_after_above_chrome_win32,
    is_window_chrome_click as _is_window_chrome_click_win32,
    pick_active_browser_hwnd as _pick_active_browser_hwnd_win32,
    read_chrome_render_viewport_rect as _read_chrome_render_viewport_rect_win32,
    read_chrome_window_geometry as _read_chrome_window_geometry_win32,
    request_mouse_leave_tracking as _request_mouse_leave_tracking_win32,
    z_order_is_aligned as _z_order_is_aligned_win32,
)
from .windows_backend import WindowsWin32OverlayBackend as WindowsWin32OverlayBackend
from .windows_render import draw_glow_surface, draw_pill_surface

if sys.platform == "win32" and hasattr(ctypes, "WINFUNCTYPE") and wintypes is not None:
    _WIN32_NATIVE_READY = True
else:  # pragma: no cover - non-Windows import safety
    _WIN32_NATIVE_READY = False


class WindowsOverlayApp:
    """Live Win32 dual-window overlay runtime for one OONE Browser profile."""

    def __init__(
        self,
        *,
        paths: BrowserPaths,
        profile: str,
        cdp_port: int,
        target_pids: list[int],
        token: str,
        target_hwnd: int = 0,
        auto_takeover_on_click: bool = True,
        exclude_from_capture: bool = False,
    ) -> None:
        self._paths = paths
        self._profile = profile
        self._cdp_port = int(cdp_port)
        self._target_pids: set[int] = {int(p) for p in target_pids if int(p) > 0}
        self._pinned_hwnd: int = max(0, int(target_hwnd or 0))
        self._token = token
        self._auto_takeover_on_click = bool(auto_takeover_on_click)
        self._exclude_from_capture = bool(exclude_from_capture)
        self._capture_excluded_applied: bool = False
        self._esc_detector = DoubleEscapeDetector(window_seconds=0.8)
        self._default_hold_seconds = resolve_overlay_hold_seconds()
        self._lease = OverlayVisibilityLease(initial_hold_seconds=self._default_hold_seconds, now_mono=time.monotonic())
        self._last_esc_fg_hwnd: int = 0
        self._store = ProfileStateStore(paths.state_db_path(profile), profile=profile)

        self._api = _Win32GdiPlusApi()
        self._gdip_token = ctypes.c_size_t(0)
        self._glow_hwnd: int = 0
        self._pill_hwnd: int = 0
        self._mouse_hook: int = 0
        self._udp_sock: socket.socket | None = None
        self._udp_port: int = 0

        # Live runtime state
        self._control_status: str = "running"
        self._action_label: str = "Agent 正在控制"
        self._cursor_hold = OverlayCursorHold(hold_seconds=resolve_cursor_hold_seconds())
        self._cursor_alpha: float = 0.0
        self._cursor_css_x: float = 0.0
        self._cursor_css_y: float = 0.0
        self._viewport_w: float = 1280.0
        self._viewport_h: float = 720.0
        self._viewport_dpr: float = 1.0
        self._viewport_reported: bool = False
        self._target_hwnd: int = 0
        self._target_visible: bool = False
        self._overlay_shown: bool = False
        self._frame_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
        self._client_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
        self._render_viewport_rect: tuple[int, int, int, int] | None = None
        self._viewport_rect_in_frame: tuple[int, int, int, int] = (0, 0, 0, 0)
        self._toolbar_height_px: int | None = None
        self._pill_rect_screen: tuple[int, int, int, int] = (0, 0, 0, 0)
        self._primary_btn_local: tuple[float, float, float, float] = (0, 0, 0, 0)
        self._abort_btn_local: tuple[float, float, float, float] = (0, 0, 0, 0)
        self._hover_btn: str = ""
        self._pill_offset_x: int = 0
        self._pill_offset_y: int = 0
        self._dragging_pill: bool = False
        self._drag_start_screen: tuple[int, int] = (0, 0)
        self._drag_start_offset: tuple[int, int] = (0, 0)
        self._pulse_phase: float = 0.0
        self._tick_count: int = 0
        self._missing_ticks: int = 0
        self._last_resume_mono: float = 0.0
        self._running: bool = False

        # Keep ctypes callbacks referenced to prevent garbage collection.
        self._glow_wndproc_cb = _WNDPROC(self._glow_wndproc)
        self._pill_wndproc_cb = _WNDPROC(self._pill_wndproc)
        self._hook_cb = _HOOKPROC(self._low_level_mouse_proc)

    @property
    def _cursor_visible(self) -> bool:
        return self._cursor_hold.visible

    @_cursor_visible.setter
    def _cursor_visible(self, value: bool) -> None:
        if value:
            self._cursor_hold.on_cursor(time.monotonic())
            self._cursor_alpha = 1.0
        else:
            self._cursor_hold.hide()
            self._cursor_alpha = 0.0

    def _enable_dpi_awareness(self) -> None:
        with suppress(Exception):
            fn = getattr(self._api.user32, "SetProcessDpiAwarenessContext", None)
            if fn is not None:
                fn.argtypes = [ctypes.c_void_p]
                fn.restype = wintypes.BOOL
                if fn(ctypes.c_void_p(-4)):  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
                    return
        with suppress(Exception):
            ctypes.windll.shcore.SetProcessDpiAwareness(2)

    def _get_scale_for_hwnd(self, hwnd: int) -> float:
        with suppress(Exception):
            if hasattr(self._api.user32, "GetDpiForWindow") and hwnd:
                dpi = int(self._api.user32.GetDpiForWindow(hwnd) or 96)
                if dpi >= 72:
                    return max(1.0, min(3.0, dpi / 96.0))
        return max(1.0, min(3.0, float(self._viewport_dpr or 1.0)))

    def _sync_control_from_db(self) -> None:
        with suppress(Exception):
            dec = self._store.get_control_status()
            if dec.status != self._control_status:
                prev = self._control_status
                self._control_status = dec.status
                if dec.status == "paused":
                    self._action_label, self._cursor_alpha = "已由您接管（暂停中）", 0.0
                    self._cursor_hold.hide()
                elif dec.status == "running":
                    now = time.monotonic()
                    self._last_resume_mono = now
                    if prev == "paused":
                        self._action_label = "唤醒中" if self._lease.on_handoff_resume(now, grace_seconds=6.0) else ""
                    else:
                        self._action_label = "工作中"
                elif dec.status == "aborted":
                    self._action_label = "任务已终止"
                self._redraw_pill()

    def _find_target_chrome_hwnd(self) -> int:
        if self._pinned_hwnd > 0:
            picked = _pick_active_browser_hwnd_win32(
                self._api.user32, self._target_pids, self._target_hwnd, pinned_hwnd=self._pinned_hwnd
            )
            self._target_hwnd = picked
            return picked
        cur = self._target_hwnd
        if (
            cur
            and self._api.user32.IsWindow(cur)
            and self._api.user32.IsWindowVisible(cur)
            and not self._api.user32.IsIconic(cur)
            and (self._tick_count % 10 != 0)
        ):
            return cur
        picked = _pick_active_browser_hwnd_win32(self._api.user32, self._target_pids, cur)
        self._target_hwnd = picked
        return picked

    def _read_chrome_geometry(self, hwnd: int) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]] | None:
        return _read_chrome_window_geometry_win32(self._api, hwnd)

    def _find_insert_after_above_chrome(self, chrome_hwnd: int) -> int:
        return _find_insert_after_above_chrome_win32(
            self._api.user32, chrome_hwnd, glow_hwnd=self._glow_hwnd, pill_hwnd=self._pill_hwnd
        )

    def _z_order_is_aligned(self, chrome_hwnd: int) -> bool:
        return _z_order_is_aligned_win32(
            self._api.user32, chrome_hwnd, glow_hwnd=self._glow_hwnd, pill_hwnd=self._pill_hwnd
        )

    def _draw_glow_surface(self, gfx: ctypes.c_void_p, w: int, h: int) -> None:
        draw_glow_surface(
            self._api,
            gfx,
            w=w,
            h=h,
            scale=self._get_scale_for_hwnd(self._target_hwnd),
            state={
                "control_status": self._control_status,
                "pulse_phase": self._pulse_phase,
                "cursor_visible": self._cursor_visible,
                "cursor_alpha": self._cursor_alpha,
                "cursor_css_x": self._cursor_css_x,
                "cursor_css_y": self._cursor_css_y,
                "frame_rect": self._frame_rect,
                "client_rect": self._client_rect,
                "viewport_rect_in_frame": self._viewport_rect_in_frame,
                "viewport_w": self._viewport_w,
                "viewport_h": self._viewport_h,
                "viewport_dpr": self._viewport_dpr,
                "action_label": self._action_label,
            },
        )

    def _draw_pill_surface(self, gfx: ctypes.c_void_p, w: int, h: int) -> None:
        self._primary_btn_local, self._abort_btn_local = draw_pill_surface(
            self._api, gfx, w=w, h=h, scale=self._get_scale_for_hwnd(self._target_hwnd),
            is_paused=(self._control_status == "paused"), pulse_phase=self._pulse_phase,
            hover_btn=self._hover_btn, action_label=self._action_label,
        )

    def _redraw_glow(self) -> None:
        if not self._glow_hwnd or not self._target_visible:
            return
        fl, ft, fw, fh = self._frame_rect
        self._api.commit_layered_surface(self._glow_hwnd, fl, ft, fw, fh, self._draw_glow_surface)

    def _redraw_pill(self) -> None:
        if not self._pill_hwnd or not self._target_visible:
            return
        pl, pt, pw, ph = self._pill_rect_screen
        self._api.commit_layered_surface(self._pill_hwnd, pl, pt, pw, ph, self._draw_pill_surface)

    def _enter_paused_state(self, now: float, *, reason: str, chrome_hwnd: int | None = None) -> None:
        self._store.set_control_status("paused", reason=reason)
        self._control_status, self._action_label, self._cursor_alpha = "paused", "已接管 · 待交回", 0.0
        self._cursor_hold.hide()
        self._lease.on_lease(now, active=False, waiting=True, ttl_seconds=25.0, confirmed=False)
        self._position_pill_for_frame(chrome_hwnd=chrome_hwnd, update_glow=True, udp_dirty=True)

    def _handle_primary_button(self) -> None:
        now = time.monotonic()
        if self._control_status == "paused":
            self._store.set_control_status("running", reason="")
            self._control_status, self._last_resume_mono = "running", now
            if self._lease.on_handoff_resume(now, grace_seconds=6.0):
                self._action_label = "唤醒中"
                self._position_pill_for_frame(update_glow=True, udp_dirty=True)
            else:
                self._action_label = ""
                self._hide_overlay_windows()
        else:
            self._enter_paused_state(now, reason="user_takeover_button")

    def _handle_abort_button(self) -> None:
        self._store.set_control_status("aborted", reason="user_aborted_button")
        self._control_status = "aborted"
        self._request_exit()

    def _is_window_chrome_click(self, screen_x: int, screen_y: int) -> bool:
        """Return True for min/max/close/caption/border clicks so backgrounding never pauses the Agent."""
        return _is_window_chrome_click_win32(
            self._api.user32, self._target_hwnd, frame_rect=self._frame_rect,
            scale=self._get_scale_for_hwnd(self._target_hwnd), screen_x=screen_x, screen_y=screen_y,
        )

    def _handle_user_clicked_browser(self, screen_x: int | None = None, screen_y: int | None = None) -> None:
        now = time.monotonic()
        if self._control_status != "running" or not self._lease.is_takeover_armed(now):
            return
        if (now - self._last_resume_mono) < 0.4:
            return
        if screen_x is not None and screen_y is not None and self._is_window_chrome_click(screen_x, screen_y):
            return
        self._enter_paused_state(now, reason="user_clicked_browser")

    def _hit_test_pill(self, lx: int, ly: int) -> str:
        px, py, pw, ph = self._primary_btn_local
        if px <= lx <= px + pw and py <= ly <= py + ph:
            return "primary"
        ax, ay, aw, ah = self._abort_btn_local
        if ax <= lx <= ax + aw and ay <= ly <= ay + ah:
            return "abort"
        return ""

    def _low_level_mouse_proc(self, n_code: int, w_param: int, l_param: int) -> int:
        if (
            n_code >= 0
            and self._auto_takeover_on_click
            and self._control_status == "running"
            and self._overlay_shown
            and self._target_visible
            and self._target_hwnd
            and self._lease.is_takeover_armed(time.monotonic())
            and w_param in (_WM_LBUTTONDOWN, _WM_RBUTTONDOWN)
        ):
            with suppress(Exception):
                if (time.monotonic() - self._last_resume_mono) >= 0.4:
                    info = ctypes.cast(l_param, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                    hit_hwnd = int(self._api.user32.WindowFromPoint(info.pt) or 0)
                    if hit_hwnd:
                        root_hwnd = int(self._api.user32.GetAncestor(hit_hwnd, _GA_ROOT) or hit_hwnd)
                        if root_hwnd == self._target_hwnd and root_hwnd != self._pill_hwnd:
                            lp_xy = ((int(info.pt.y) & 0xFFFF) << 16) | (int(info.pt.x) & 0xFFFF)
                            self._api.user32.PostMessageW(self._pill_hwnd, _WM_APP_CLICK_PAUSE, 0, lp_xy)
        return int(self._api.user32.CallNextHookEx(self._mouse_hook, n_code, w_param, l_param))

    def _glow_wndproc(self, hwnd: int, msg: int, w_param: int, l_param: int) -> int:
        if msg == _WM_MOUSEACTIVATE:
            return _MA_NOACTIVATE
        if msg == _WM_DESTROY:
            self._api.user32.PostQuitMessage(0)
            return 0
        return int(self._api.user32.DefWindowProcW(hwnd, msg, w_param, l_param))

    def _on_pill_mousemove(self, hwnd: int, l_param: int) -> None:
        if self._dragging_pill:
            pt = wintypes.POINT()
            if self._api.user32.GetCursorPos(ctypes.byref(pt)):
                self._pill_offset_x = self._drag_start_offset[0] + (int(pt.x) - self._drag_start_screen[0])
                self._pill_offset_y = self._drag_start_offset[1] + (int(pt.y) - self._drag_start_screen[1])
                self._position_pill_for_frame()
            return
        _request_mouse_leave_tracking_win32(self._api.user32, hwnd)
        lx = ctypes.c_short(l_param & 0xFFFF).value
        ly = ctypes.c_short((l_param >> 16) & 0xFFFF).value
        hit = self._hit_test_pill(lx, ly)
        if hit != self._hover_btn:
            self._hover_btn = hit
            self._redraw_pill()

    def _on_pill_lbuttondown(self, hwnd: int, l_param: int) -> None:
        lx = ctypes.c_short(l_param & 0xFFFF).value
        ly = ctypes.c_short((l_param >> 16) & 0xFFFF).value
        hit = self._hit_test_pill(lx, ly)
        if hit == "primary":
            self._handle_primary_button()
        elif hit == "abort":
            self._handle_abort_button()
        else:
            pt = wintypes.POINT()
            if self._api.user32.GetCursorPos(ctypes.byref(pt)):
                self._dragging_pill = True
                self._drag_start_screen = (int(pt.x), int(pt.y))
                self._drag_start_offset = (self._pill_offset_x, self._pill_offset_y)
                self._api.user32.SetCapture(hwnd)

    def _pill_wndproc(self, hwnd: int, msg: int, w_param: int, l_param: int) -> int:
        if msg == _WM_MOUSEACTIVATE:
            return _MA_NOACTIVATE
        if msg == _WM_APP_CLICK_PAUSE:
            sx = ctypes.c_short(l_param & 0xFFFF).value
            sy = ctypes.c_short((l_param >> 16) & 0xFFFF).value
            self._handle_user_clicked_browser(int(sx), int(sy))
            return 0
        if msg == _WM_MOUSEMOVE:
            self._on_pill_mousemove(hwnd, l_param)
            return 0
        if msg == _WM_LBUTTONUP:
            if self._dragging_pill:
                self._dragging_pill = False
                self._api.user32.ReleaseCapture()
            return 0
        if msg == _WM_MOUSELEAVE:
            if self._hover_btn:
                self._hover_btn = ""
                self._redraw_pill()
            return 0
        if msg == _WM_LBUTTONDOWN:
            self._on_pill_lbuttondown(hwnd, l_param)
            return 0
        if msg == _WM_TIMER:
            self._on_tick()
            return 0
        if msg == _WM_DESTROY:
            self._api.user32.PostQuitMessage(0)
            return 0
        return int(self._api.user32.DefWindowProcW(hwnd, msg, w_param, l_param))

    def _reply_udp_ping(self, sender: Any) -> None:
        if self._udp_sock is None:
            return
        now = time.monotonic()
        reply = {
            "ok": True,
            "state": {
                "backend": "windows_win32", "control_status": self._control_status,
                "target_visible": self._target_visible, "overlay_shown": self._overlay_shown,
                "lease_active": self._lease.is_active(now), "lease_waiting": self._lease.is_waiting(now),
                "lease_confirmed_waiter": self._lease.has_confirmed_waiter(now), "lease_handoff": self._lease.is_handoff(now),
                "target_hwnd": self._target_hwnd, "pinned_hwnd": self._pinned_hwnd,
                "click_to_takeover": bool(self._mouse_hook), "capture_excluded": bool(self._capture_excluded_applied),
                "double_esc_takeover": True, "cursor_visible": self._cursor_visible,
                "action_label": self._action_label,
            },
        }
        with suppress(OSError):
            self._udp_sock.sendto(json.dumps(reply, ensure_ascii=False).encode("utf-8"), sender)

    def _apply_udp_lease(self, msg: dict[str, Any]) -> None:
        now = time.monotonic()
        active, waiting = bool(msg.get("active")), bool(msg.get("waiting"))
        hold_s = float(msg.get("hold_seconds") if msg.get("hold_seconds") is not None else self._default_hold_seconds)
        self._lease.on_lease(
            now, active=active, waiting=waiting,
            ttl_seconds=float(msg.get("ttl_seconds") or 90.0), hold_seconds=hold_s, confirmed=True,
        )
        if active and self._action_label in {"", "唤醒中", "Agent 正在恢复", "已接管 · 待交回", "已由您接管（暂停中）"}:
            self._action_label = "工作中"
        if waiting:
            self._cursor_hold.hide()
            self._cursor_alpha = 0.0
        elif not active:
            self._cursor_hold.on_lease_release(now, hold_seconds=hold_s)

    def _apply_udp_message(self, msg: dict[str, Any], sender: Any) -> tuple[bool, bool]:
        """Apply one authenticated UDP message; return `(dirty, should_exit)`."""
        kind = str(msg.get("type") or "")
        if kind == "ping":
            self._reply_udp_ping(sender)
            return False, False
        if kind == "stop":
            self._request_exit()
            return False, True
        if kind == "lease":
            self._apply_udp_lease(msg)
            return True, False
        if kind in {"cursor", "action"}:
            now = time.monotonic()
            if kind == "cursor" and "x" in msg and "y" in msg:
                self._cursor_css_x = float(msg["x"])
                self._cursor_css_y = float(msg["y"])
                self._cursor_hold.on_cursor(now)
                self._cursor_alpha = 1.0
            if msg.get("label"):
                self._action_label = str(msg["label"])[:32]
            self._lease.on_activity(now, hold_seconds=self._default_hold_seconds)
            return True, False
        if kind == "viewport":
            self._apply_udp_viewport(msg)
            return True, False
        if kind == "control":
            return self._apply_udp_control(str(msg.get("status") or ""))
        if kind == "target" and isinstance(msg.get("pids"), list):
            self._target_pids = {int(p) for p in msg["pids"] if int(p) > 0}
            if msg.get("hwnd") is not None:
                self._pinned_hwnd = max(0, int(msg["hwnd"] or 0))
            self._target_hwnd = 0
        return False, False

    def _apply_udp_viewport(self, msg: dict[str, Any]) -> None:
        if float(msg.get("width") or 0) > 0:
            self._viewport_w = float(msg["width"])
        if float(msg.get("height") or 0) > 0:
            self._viewport_h = float(msg["height"])
            self._viewport_reported = True
        if float(msg.get("device_scale_factor") or 0) > 0:
            self._viewport_dpr = float(msg["device_scale_factor"])

    def _apply_udp_control(self, status: str) -> tuple[bool, bool]:
        if status not in {"running", "paused", "aborted"}:
            return False, False
        prev = self._control_status
        self._control_status = status
        if status == "paused":
            self._action_label, self._cursor_alpha = "已由您接管（暂停中）", 0.0
            self._cursor_hold.hide()
        elif status == "running":
            now = time.monotonic()
            self._last_resume_mono = now
            self._action_label = (
                ("唤醒中" if self._lease.on_handoff_resume(now, grace_seconds=6.0) else "")
                if prev == "paused" else "工作中"
            )
        elif status == "aborted":
            self._request_exit()
            return False, True
        return True, False

    def _drain_udp(self) -> bool:
        """Process all pending loopback UDP packets; return True if visual redraw needed."""
        if self._udp_sock is None:
            return False
        dirty = False
        for _ in range(64):
            try:
                raw, sender = self._udp_sock.recvfrom(8192)
            except OSError:
                break
            try:
                msg = json.loads(raw.decode("utf-8", errors="replace"))
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(msg, dict) or not secrets.compare_digest(str(msg.get("token") or ""), self._token):
                continue
            msg_dirty, should_exit = self._apply_udp_message(msg, sender)
            if should_exit:
                return False
            dirty = dirty or msg_dirty
        return dirty

    def _position_pill_for_frame(
        self,
        *,
        chrome_hwnd: int | None = None,
        update_glow: bool = False,
        geom_changed: bool = False,
        udp_dirty: bool = False,
    ) -> None:
        hwnd = chrome_hwnd or self._target_hwnd
        if not hwnd or not self._target_visible:
            return
        fl, ft, fw, fh = self._frame_rect
        scale = self._get_scale_for_hwnd(hwnd)
        vp_in_frame, (pl, pt, pw, ph), ox, oy, self._toolbar_height_px = _compute_viewport_and_notch_win32(
            frame_rect=self._frame_rect, client_rect=self._client_rect, scale=scale,
            toolbar_height_px=self._toolbar_height_px, render_viewport_rect=self._render_viewport_rect,
            viewport_h=self._viewport_h, viewport_dpr=self._viewport_dpr, viewport_reported=self._viewport_reported,
            is_paused=(self._control_status == "paused"), offset_x=self._pill_offset_x, offset_y=self._pill_offset_y,
        )
        self._viewport_rect_in_frame = vp_in_frame
        self._pill_offset_x, self._pill_offset_y = ox, oy
        pill_rect_changed = (pl, pt, pw, ph) != self._pill_rect_screen
        pill_size_changed = (pw, ph) != (self._pill_rect_screen[2], self._pill_rect_screen[3])
        self._pill_rect_screen = (pl, pt, pw, ph)

        periodic_glow = (
            (self._tick_count % 4 == 0)
            if self._cursor_visible
            else (self._control_status != "paused" and self._tick_count % 20 == 0)
        )
        redraw_glow = update_glow and (geom_changed or udp_dirty or pill_size_changed or periodic_glow)
        redraw_pill = (not update_glow) or geom_changed or udp_dirty or pill_size_changed
        need_reposition = geom_changed or pill_rect_changed or not self._z_order_is_aligned(hwnd)
        # Commit layered bitmaps before showing hidden/resized surfaces to prevent blank-frame flashes.
        showing_fresh = need_reposition and (geom_changed or not self._api.user32.IsWindowVisible(self._glow_hwnd))
        if showing_fresh:
            if redraw_glow:
                self._redraw_glow()
            if redraw_pill:
                self._redraw_pill()

        if need_reposition:
            insert_after = self._find_insert_after_above_chrome(hwnd)
            self._api.user32.SetWindowPos(
                self._pill_hwnd, insert_after, pl, pt, pw, ph, _SWP_NOACTIVATE | _SWP_SHOWWINDOW
            )
            if update_glow:
                self._api.user32.SetWindowPos(
                    self._glow_hwnd, self._pill_hwnd, fl, ft, fw, fh, _SWP_NOACTIVATE | _SWP_SHOWWINDOW
                )

        if not showing_fresh:
            if redraw_glow:
                self._redraw_glow()
            if redraw_pill:
                self._redraw_pill()

    def _poll_double_esc(self, chrome_hwnd: int, now: float) -> None:
        if self._control_status == "running" and self._lease.is_takeover_armed(now):
            fg_hwnd = int(self._api.user32.GetForegroundWindow() or 0)
            if fg_hwnd == chrome_hwnd and (now - self._last_resume_mono) >= 0.4:
                raw_state = int(self._api.user32.GetAsyncKeyState(_VK_ESCAPE) or 0)
                if self._last_esc_fg_hwnd != chrome_hwnd:
                    self._last_esc_fg_hwnd = chrome_hwnd
                    self._esc_detector.reset()
                    return
                esc_down = bool(raw_state & 0x8000)
                triggered = self._esc_detector.feed(esc_down, now)
                if not triggered and not esc_down and bool(raw_state & 0x0001):
                    triggered = self._esc_detector.feed(True, now)
                    self._esc_detector.feed(False, now)
                if triggered:
                    self._enter_paused_state(now, reason="user_double_esc", chrome_hwnd=chrome_hwnd)
                return
        self._last_esc_fg_hwnd = 0
        self._esc_detector.reset()

    def _on_tick(self) -> None:
        self._tick_count += 1
        self._pulse_phase += 0.14
        udp_dirty = self._drain_udp()
        if not self._running:
            return

        if self._tick_count % 5 == 0:
            self._sync_control_from_db()

        now = time.monotonic()
        paused = self._control_status == "paused"
        was_cursor_vis = self._cursor_hold.visible
        if paused:
            self._cursor_hold.hide()
            self._cursor_alpha = 0.0
        else:
            self._cursor_alpha = self._cursor_hold.alpha(now)
        if was_cursor_vis and not self._cursor_hold.visible:
            udp_dirty = True
        lease_visible = self._lease.is_paused_visible(now) if paused else self._lease.is_visible(now)
        if not lease_visible and self._lease.should_auto_exit(now):
            self._request_exit()
            return

        prev_hwnd = self._target_hwnd
        chrome_hwnd = self._find_target_chrome_hwnd()
        geom = None
        if lease_visible and chrome_hwnd and self._api.user32.IsWindow(chrome_hwnd):
            if self._api.user32.IsWindowVisible(chrome_hwnd) and not self._api.user32.IsIconic(chrome_hwnd):
                geom = self._read_chrome_geometry(chrome_hwnd)

        if geom is not None:
            self._missing_ticks = 0
            frame_rect, client_rect = geom
            render_vp = _read_chrome_render_viewport_rect_win32(self._api, chrome_hwnd, client_rect)
            geom_changed = (
                (chrome_hwnd != prev_hwnd)
                or (frame_rect != self._frame_rect)
                or (client_rect != self._client_rect)
                or (render_vp != self._render_viewport_rect)
                or (not self._overlay_shown)
            )
            self._frame_rect, self._client_rect, self._render_viewport_rect = frame_rect, client_rect, render_vp
            self._target_visible = True
            self._overlay_shown = True
            self._position_pill_for_frame(
                chrome_hwnd=chrome_hwnd, update_glow=True, geom_changed=geom_changed, udp_dirty=udp_dirty
            )
            self._poll_double_esc(chrome_hwnd, now)
            return

        self._esc_detector.reset()
        self._hide_overlay_windows()
        if self._tick_count % 10 == 0:
            pinned_dead = self._pinned_hwnd > 0 and not self._api.user32.IsWindow(self._pinned_hwnd)
            if pinned_dead or (self._target_pids and not any(_is_pid_alive_win32(p) for p in self._target_pids)):
                self._missing_ticks += 1
                if self._missing_ticks >= 3:
                    self._request_exit()
            else:
                self._missing_ticks = 0

    def _hide_overlay_windows(self) -> None:
        if self._overlay_shown or self._target_visible:
            self._target_visible = self._overlay_shown = self._cursor_visible = False
            self._api.user32.ShowWindow(self._glow_hwnd, _SW_HIDE)
            self._api.user32.ShowWindow(self._pill_hwnd, _SW_HIDE)

    def _request_exit(self) -> None:
        self._running = False
        if self._pill_hwnd:
            self._api.user32.PostQuitMessage(0)

    def _create_overlay_windows(self) -> bool:
        hinst = self._api.kernel32.GetModuleHandleW(None)
        cls_glow = f"OoneOverlayGlow_{os.getpid()}"
        cls_pill = f"OoneOverlayPill_{os.getpid()}"

        for cls_name, wndproc_cb, cursor_id in (
            (cls_glow, self._glow_wndproc_cb, 32512), (cls_pill, self._pill_wndproc_cb, 32649),
        ):
            wc = _WNDCLASSEXW(
                cbSize=ctypes.sizeof(_WNDCLASSEXW), lpfnWndProc=wndproc_cb, hInstance=hinst,
                hCursor=self._api.user32.LoadCursorW(None, ctypes.c_void_p(cursor_id)), lpszClassName=cls_name,
            )
            self._api.user32.RegisterClassExW(ctypes.byref(wc))

        self._glow_hwnd = int(
            self._api.user32.CreateWindowExW(
                _WS_EX_LAYERED | _WS_EX_TRANSPARENT | _WS_EX_TOOLWINDOW | _WS_EX_NOACTIVATE,
                cls_glow, "OONE Overlay Glow", _WS_POPUP, 0, 0, 10, 10, 0, 0, hinst, 0,
            ) or 0
        )
        self._pill_hwnd = int(
            self._api.user32.CreateWindowExW(
                _WS_EX_LAYERED | _WS_EX_TOOLWINDOW | _WS_EX_NOACTIVATE,
                cls_pill, "OONE Agent Control", _WS_POPUP, 0, 0, 360, 54, 0, 0, hinst, 0,
            ) or 0
        )
        return bool(self._glow_hwnd and self._pill_hwnd)

    def _cleanup_resources(self) -> None:
        self._running = False
        with suppress(Exception):
            self._api.user32.KillTimer(self._pill_hwnd, 1)
        if self._mouse_hook:
            with suppress(Exception):
                self._api.user32.UnhookWindowsHookEx(self._mouse_hook)
            self._mouse_hook = 0
        for hwnd in (self._glow_hwnd, self._pill_hwnd):
            if hwnd:
                with suppress(Exception):
                    self._api.user32.DestroyWindow(hwnd)
        if self._udp_sock is not None:
            with suppress(OSError):
                self._udp_sock.close()
        remove_overlay_info(self._paths, self._profile, expected_token=self._token)
        if self._gdip_token.value:
            with suppress(Exception):
                self._api.dispose_cached_images()
                self._api.gdiplus.GdiplusShutdown(self._gdip_token)

    def run(self) -> int:
        self._enable_dpi_awareness()
        gp_input = _GdiplusStartupInput(1, None, False, False)
        if self._api.gdiplus.GdiplusStartup(ctypes.byref(self._gdip_token), ctypes.byref(gp_input), None) != 0:
            return 1
        if not self._create_overlay_windows():
            return 2
        if self._exclude_from_capture and hasattr(self._api.user32, "SetWindowDisplayAffinity"):
            ok_glow = ok_pill = False
            with suppress(Exception):
                ok_glow = bool(self._api.user32.SetWindowDisplayAffinity(self._glow_hwnd, _WDA_EXCLUDEFROMCAPTURE))
                ok_pill = bool(self._api.user32.SetWindowDisplayAffinity(self._pill_hwnd, _WDA_EXCLUDEFROMCAPTURE))
            self._capture_excluded_applied = ok_glow and ok_pill
        self._udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._udp_sock.bind(("127.0.0.1", 0))
        self._udp_sock.setblocking(False)
        self._udp_port = int(self._udp_sock.getsockname()[1])
        self._sync_control_from_db()
        if self._auto_takeover_on_click:
            self._mouse_hook = int(self._api.user32.SetWindowsHookExW(_WH_MOUSE_LL, self._hook_cb, 0, 0) or 0)
        write_overlay_info(
            self._paths, self._profile,
            {
                "profile": self._profile, "pid": os.getpid(), "pid_start_time": get_pid_start_time(os.getpid()),
                "backend": "windows_win32", "udp_port": self._udp_port, "cdp_port": self._cdp_port,
                "token": self._token, "click_to_takeover": bool(self._mouse_hook),
                "capture_excluded": bool(self._capture_excluded_applied), "double_esc_takeover": True,
            },
        )
        self._running = True
        self._api.user32.SetTimer(self._pill_hwnd, 1, 50, None)
        self._on_tick()
        msg = wintypes.MSG()
        try:
            while self._running and self._api.user32.GetMessageW(ctypes.byref(msg), 0, 0, 0) > 0:
                self._api.user32.TranslateMessage(ctypes.byref(msg))
                self._api.user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            self._cleanup_resources()
        return 0


def _main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="oone-browser-win-overlay")
    for flag, kw in (
        ("--profile", {"default": "default"}), ("--data-dir", {"default": None}),
        ("--cdp-port", {"type": int, "default": 0}), ("--target-pids", {"default": ""}),
        ("--target-hwnd", {"type": int, "default": 0}), ("--token", {"default": None}),
        ("--no-click-takeover", {"action": "store_true"}), ("--exclude-capture", {"action": "store_true"}),
        ("--allow-capture", {"action": "store_true"}),
    ):
        p.add_argument(flag, **kw)
    args = p.parse_args(argv)
    pids = [int(x.strip()) for x in str(args.target_pids).split(",") if x.strip().isdigit()]
    return WindowsOverlayApp(
        paths=BrowserPaths(data_dir=args.data_dir), profile=args.profile, cdp_port=args.cdp_port,
        target_pids=pids, token=str(args.token or secrets.token_hex(24)), target_hwnd=int(args.target_hwnd or 0),
        auto_takeover_on_click=not bool(args.no_click_takeover),
        exclude_from_capture=bool(args.exclude_capture) and not bool(args.allow_capture),
    ).run()


if __name__ == "__main__":
    raise SystemExit(_main())
