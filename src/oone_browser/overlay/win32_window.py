"""Win32 window geometry, Z-order alignment, non-client hit-testing, and hover tracking helpers."""

from __future__ import annotations

import ctypes
from typing import Any

from .win32_gdiplus import (
    DWMWA_EXTENDED_FRAME_BOUNDS,
    GW_HWNDPREV,
    NON_CLIENT_TAKEOVER_IGNORE_CODES,
    SMTO_ABORTIFHUNG,
    WM_NCHITTEST,
    wintypes,
)

TME_LEAVE = 0x00000002


def read_chrome_window_geometry(
    api: Any,
    hwnd: int,
) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]] | None:
    """Read `(frame_rect, client_rect)` in screen pixels using DWM extended frame bounds."""
    if wintypes is None:
        return None
    rect = wintypes.RECT()
    hr = api.dwmapi.DwmGetWindowAttribute(
        hwnd,
        DWMWA_EXTENDED_FRAME_BOUNDS,
        ctypes.byref(rect),
        ctypes.sizeof(rect),
    )
    if hr != 0:
        if not api.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
    fw, fh = rect.right - rect.left, rect.bottom - rect.top
    if fw < 160 or fh < 120:
        return None

    crect = wintypes.RECT()
    if not api.user32.GetClientRect(hwnd, ctypes.byref(crect)):
        client_tuple = (rect.left, rect.top, fw, fh)
    else:
        origin = wintypes.POINT(0, 0)
        api.user32.ClientToScreen(hwnd, ctypes.byref(origin))
        client_tuple = (
            origin.x,
            origin.y,
            max(1, crect.right - crect.left),
            max(1, crect.bottom - crect.top),
        )
    return (rect.left, rect.top, fw, fh), client_tuple


def find_insert_after_above_chrome(
    user32: Any,
    chrome_hwnd: int,
    *,
    glow_hwnd: int,
    pill_hwnd: int,
) -> int:
    """Walk `GW_HWNDPREV` past our own overlay HWNDs to find the window directly above Chrome."""
    prev = int(user32.GetWindow(chrome_hwnd, GW_HWNDPREV) or 0)
    for _ in range(8):
        if not prev or prev not in (glow_hwnd, pill_hwnd):
            return prev
        prev = int(user32.GetWindow(prev, GW_HWNDPREV) or 0)
    return prev  # 0 == HWND_TOP


def _next_visible_prev_hwnd(user32: Any, hwnd: int, *, max_hops: int = 16) -> int:
    """Walk `GW_HWNDPREV`, skipping hidden/invisible Windows helper HWNDs (IME/GDI+/DWM)."""
    cur = int(user32.GetWindow(hwnd, GW_HWNDPREV) or 0)
    for _ in range(max_hops):
        if not cur or user32.IsWindowVisible(cur):
            return cur
        cur = int(user32.GetWindow(cur, GW_HWNDPREV) or 0)
    return 0


def z_order_is_aligned(
    user32: Any,
    chrome_hwnd: int,
    *,
    glow_hwnd: int,
    pill_hwnd: int,
) -> bool:
    """Return True when pill -> glow -> chrome are visible and adjacent in visible Z-order."""
    return (
        bool(user32.IsWindowVisible(glow_hwnd))
        and bool(user32.IsWindowVisible(pill_hwnd))
        and _next_visible_prev_hwnd(user32, chrome_hwnd) == glow_hwnd
        and _next_visible_prev_hwnd(user32, glow_hwnd) == pill_hwnd
    )


def is_window_chrome_click(
    user32: Any,
    hwnd: int,
    *,
    frame_rect: tuple[int, int, int, int],
    scale: float,
    screen_x: int,
    screen_y: int,
) -> bool:
    """Return True for min/max/close/caption/border clicks so backgrounding never pauses the Agent."""
    if not hwnd:
        return False
    fl, ft, fw, fh = frame_rect
    if fw > 0 and fh > 0:
        cap_left = fl + fw - int(round(148.0 * scale))
        cap_bottom = ft + int(round(44.0 * scale))
        if cap_left <= screen_x <= (fl + fw) and ft <= screen_y <= cap_bottom:
            return True
    if hasattr(user32, "SendMessageTimeoutW"):
        hit_res = ctypes.c_size_t(0)
        lp = ((int(screen_y) & 0xFFFF) << 16) | (int(screen_x) & 0xFFFF)
        ok = user32.SendMessageTimeoutW(
            hwnd,
            WM_NCHITTEST,
            0,
            lp,
            SMTO_ABORTIFHUNG,
            50,
            ctypes.byref(hit_res),
        )
        if ok:
            hit_code = ctypes.c_ssize_t(hit_res.value).value
            if hit_code in NON_CLIENT_TAKEOVER_IGNORE_CODES:
                return True
    return False


def request_mouse_leave_tracking(user32: Any, hwnd: int) -> None:
    """Ask Win32 to emit `WM_MOUSELEAVE` when the pointer exits `hwnd` so hover highlights clear."""
    if wintypes is None or not hwnd or not hasattr(user32, "TrackMouseEvent"):
        return

    class _TRACKMOUSEEVENT(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("hwndTrack", wintypes.HWND),
            ("dwHoverTime", wintypes.DWORD),
        ]

    tme = _TRACKMOUSEEVENT(ctypes.sizeof(_TRACKMOUSEEVENT), TME_LEAVE, hwnd, 0)
    try:
        user32.TrackMouseEvent(ctypes.byref(tme))
    except OSError:
        pass


def pick_active_browser_hwnd(
    user32: Any,
    target_pids: set[int],
    current_hwnd: int,
) -> int:
    """Select the best visible/foreground primary browser HWND across multi-window sessions."""
    from ..platform.windows import enum_win32_primary_browser_hwnds

    ok, hwnds = enum_win32_primary_browser_hwnds(target_pids)
    if not ok or not hwnds:
        if current_hwnd and user32.IsWindow(current_hwnd):
            return current_hwnd
        return 0
    fg = int(user32.GetForegroundWindow() or 0)
    if fg in hwnds and user32.IsWindowVisible(fg) and not user32.IsIconic(fg):
        return fg
    if current_hwnd in hwnds and user32.IsWindowVisible(current_hwnd) and not user32.IsIconic(current_hwnd):
        return current_hwnd
    for h in hwnds:
        if user32.IsWindowVisible(h) and not user32.IsIconic(h):
            return int(h)
    return int(hwnds[0])
