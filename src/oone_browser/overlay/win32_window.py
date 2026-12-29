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
    WNDENUMPROC,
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
    *,
    pinned_hwnd: int = 0,
) -> int:
    """Select the best visible/foreground primary browser HWND (or strictly track `pinned_hwnd` for Spaces)."""
    if pinned_hwnd > 0:
        return int(pinned_hwnd) if user32.IsWindow(pinned_hwnd) else 0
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


def read_chrome_render_viewport_rect(
    api: Any,
    chrome_hwnd: int,
    client_rect: tuple[int, int, int, int],
) -> tuple[int, int, int, int] | None:
    """Read Chrome's native `Chrome_RenderWidgetHostHWND` bounds clipped strictly to `client_rect`."""
    if wintypes is None or WNDENUMPROC is None or not chrome_hwnd:
        return None
    u = api.user32
    if not hasattr(u, "EnumChildWindows") or not hasattr(u, "GetClassNameW"):
        return None
    cl, ct, cw, ch = client_rect
    if cw < 160 or ch < 120:
        return None
    c_right, c_bottom = cl + cw, ct + ch
    best_rect: tuple[int, int, int, int] | None = None
    best_area = 0
    cls_buf = ctypes.create_unicode_buffer(64)
    rc = wintypes.RECT()

    def _cb(child_hwnd: int, _lp: int) -> bool:
        nonlocal best_rect, best_area
        if not u.IsWindowVisible(child_hwnd):
            return True
        if u.GetClassNameW(child_hwnd, cls_buf, 64) <= 0 or cls_buf.value != "Chrome_RenderWidgetHostHWND":
            return True
        if not u.GetWindowRect(child_hwnd, ctypes.byref(rc)):
            return True
        rl = max(cl, int(rc.left))
        rt = max(ct, int(rc.top))
        rr = min(c_right, int(rc.right))
        rb = min(c_bottom, int(rc.bottom))
        rw, rh = rr - rl, rb - rt
        if rw >= 160 and rh >= 120 and (rw * rh) > best_area:
            best_area = rw * rh
            best_rect = (rl, rt, rw, rh)
        return True

    cb = WNDENUMPROC(_cb)
    try:
        u.EnumChildWindows(chrome_hwnd, cb, 0)
    except OSError:
        return None
    return best_rect


def compute_viewport_and_notch_layout(
    *,
    frame_rect: tuple[int, int, int, int],
    client_rect: tuple[int, int, int, int],
    scale: float,
    toolbar_height_px: int | None,
    render_viewport_rect: tuple[int, int, int, int] | None = None,
    viewport_h: float = 0.0,
    viewport_dpr: float = 1.0,
    viewport_reported: bool = False,
    is_paused: bool,
    offset_x: int,
    offset_y: int,
) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int], int, int, int | None]:
    """Compute `(viewport_rect_in_frame, notch_screen_rect, clamped_ox, clamped_oy, updated_tb)`.

    Prefers Chrome's native `Chrome_RenderWidgetHostHWND` rect (0px drift across bookmarks-bar
    toggles, side panels, and zoom), falling back cleanly to reported CDP viewport or toolbar cache.
    """
    fl, ft, fw, fh = frame_rect
    cl, ct, cw, ch = client_rect
    if cw < 160 or ch < 120:
        cl, ct, cw, ch = fl, ft, fw, fh

    updated_tb = toolbar_height_px
    if render_viewport_rect is not None and render_viewport_rect[2] >= 160 and render_viewport_rect[3] >= 120:
        rl, rt, rw, rh = render_viewport_rect
        vl = max(0, rl - fl)
        vt = max(0, rt - ft)
        vw = max(120, min(fw - vl, rw))
        vh = max(100, min(fh - vt, rh))
        updated_tb = max(0, rt - ct)
    else:
        if viewport_reported and ch > 120 and viewport_h > 0:
            cand_tb = int(round(ch - viewport_h * max(0.5, viewport_dpr)))
            if 0 <= cand_tb <= int(round(260.0 * max(1.0, viewport_dpr))):
                updated_tb = cand_tb
        default_tb = int(round(min(87.0 * scale, ch * 0.16)))
        tb = default_tb if updated_tb is None else max(0, min(int(updated_tb), max(0, ch - 120)))
        vl = max(0, cl - fl)
        vt = max(0, (ct - ft) + tb)
        vw = max(120, min(fw - vl, cw))
        vh = max(100, min(fh - vt, ch - tb))
    vp_in_frame = (vl, vt, vw, vh)

    body_w = 266.0 if is_paused else 258.0
    ear_pad = 30.0  # concave ear flare + zero-clip radial glow margin on each side
    pw = min(max(220, int(round((body_w + ear_pad * 2.0) * scale))), max(220, vw - 16))
    ph = int(round((34.0 + 26.0) * scale))  # 34px notch body + 26px zero-clip under-glow pad

    vp_screen_l = fl + vl
    vp_screen_t = ft + vt
    base_pl = vp_screen_l + max(0, (vw - pw) // 2)
    base_pt = vp_screen_t
    min_pl = vp_screen_l + 8
    max_pl = max(min_pl, vp_screen_l + vw - pw - 8)
    min_pt = vp_screen_t
    max_pt = max(min_pt, vp_screen_t + vh - ph - 8)
    pl = max(min_pl, min(max_pl, base_pl + offset_x))
    pt = max(min_pt, min(max_pt, base_pt + offset_y))
    return vp_in_frame, (pl, pt, pw, ph), pl - base_pl, pt - base_pt, updated_tb
