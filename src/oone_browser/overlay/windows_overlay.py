"""Native Windows Win32 + GDI+ zero-DOM-injection dual-window transparent overlay.

Architecture:
- Window 1 (`glow_hwnd`): `WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE`
  Click-through layered frame flush with Chrome (`DWMWA_EXTENDED_FRAME_BOUNDS`), drawing smooth
  anti-aliased GDI+ luminous cyan-blue edge glow + crisp vector Agent cursor + frosted action pill.
- Window 2 (`pill_hwnd`): `WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE`
  Interactive bottom-center dark frosted control capsule (`OONE Agent`, `[接管 / 交回 Agent]`,
  `[终止任务]`), returning `MA_NOACTIVATE` on click so Chrome focus is never stolen.
- Z-order docking: Walk `GW_HWNDPREV` above the target Chrome HWND so the overlay floats strictly
  above Chrome and strictly behind any unrelated app covering Chrome (never global `HWND_TOPMOST`).
- Instant physical click-to-takeover: Decoupled `WH_MOUSE_LL` hook checks `WindowFromPoint` ->
  `GA_ROOT == chrome_hwnd` and posts `WM_APP_CLICK_PAUSE` (<0.2ms hook time, zero mouse lag),
  writing `paused` directly to `state.db` to halt in-flight actions and enter zero-token wait.
"""

from __future__ import annotations

import argparse
from contextlib import suppress
import ctypes
import json
import math
import os
import secrets
import socket
import subprocess
import sys
import time
from typing import Any

if sys.platform == "win32":
    from ctypes import wintypes
else:  # pragma: no cover - non-Windows import safety
    wintypes = None  # type: ignore[assignment]

from ..paths import BrowserPaths
from ..platform.windows import enum_win32_primary_browser_hwnds
from ..state_store import ProfileStateStore
from .protocol import (
    DoubleEscapeDetector,
    OverlayVisibilityLease,
    css_to_physical_viewport_offset,
    is_overlay_capture_excluded,
    ping_overlay_udp,
    remove_overlay_info,
    write_overlay_info,
)

# Win32 constants
_WS_POPUP = 0x80000000
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_LAYERED = 0x00080000
_WS_EX_NOACTIVATE = 0x08000000
_WDA_EXCLUDEFROMCAPTURE = 0x00000011
_VK_ESCAPE = 0x1B

_SW_HIDE = 0
_SW_SHOWNOACTIVATE = 4
_SWP_NOACTIVATE = 0x0010
_SWP_SHOWWINDOW = 0x0040
_SWP_NOMOVE = 0x0002
_SWP_NOSIZE = 0x0001

_GW_HWNDPREV = 3
_GA_ROOT = 2
_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_ULW_ALPHA = 0x00000002
_AC_SRC_OVER = 0x00
_AC_SRC_ALPHA = 0x01

_WM_DESTROY = 0x0002
_WM_TIMER = 0x0113
_WM_MOUSEACTIVATE = 0x0021
_MA_NOACTIVATE = 3
_WM_MOUSEMOVE = 0x0200
_WM_LBUTTONDOWN = 0x0201
_WM_LBUTTONUP = 0x0202
_WM_RBUTTONDOWN = 0x0204
_WM_MOUSELEAVE = 0x02A3
_WM_APP_CLICK_PAUSE = 0x8001

_WH_MOUSE_LL = 14
_WIN32_HELPER_FLAGS = 0x08000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
_WIN32_BREAKAWAY = 0x01000000

_LRESULT = ctypes.c_ssize_t

if sys.platform == "win32" and hasattr(ctypes, "WINFUNCTYPE") and wintypes is not None:
    _WNDPROC = ctypes.WINFUNCTYPE(_LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    _HOOKPROC = ctypes.WINFUNCTYPE(_LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

    class _WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", _WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    class _BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]

    class _BLENDFUNCTION(ctypes.Structure):
        _fields_ = [
            ("BlendOp", ctypes.c_byte),
            ("BlendFlags", ctypes.c_byte),
            ("SourceConstantAlpha", ctypes.c_byte),
            ("AlphaFormat", ctypes.c_byte),
        ]

    class _GdiplusStartupInput(ctypes.Structure):
        _fields_ = [
            ("GdiplusVersion", wintypes.UINT),
            ("DebugEventCallback", ctypes.c_void_p),
            ("SuppressBackgroundThread", wintypes.BOOL),
            ("SuppressExternalCodecs", wintypes.BOOL),
        ]

    class _RectF(ctypes.Structure):
        _fields_ = [
            ("X", ctypes.c_float),
            ("Y", ctypes.c_float),
            ("Width", ctypes.c_float),
            ("Height", ctypes.c_float),
        ]

    class _PointF(ctypes.Structure):
        _fields_ = [("X", ctypes.c_float), ("Y", ctypes.c_float)]

    class _MSLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("pt", wintypes.POINT),
            ("mouseData", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]
else:  # pragma: no cover - non-Windows import safety
    _WNDPROC = None
    _HOOKPROC = None


def _argb(a: int, r: int, g: int, b: int) -> int:
    return ((a & 0xFF) << 24) | ((r & 0xFF) << 16) | ((g & 0xFF) << 8) | (b & 0xFF)


def _is_pid_alive_win32(pid: int) -> bool:
    if pid <= 0 or os.name != "nt":
        return False
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    h = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        code = wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
            return False
        return int(code.value) == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(h)


class _Win32GdiPlusApi:
    """Strongly-typed 64-bit safe ctypes bindings for Win32 + GDI+ layered rendering."""

    def __init__(self) -> None:
        self.user32 = ctypes.windll.user32
        self.gdi32 = ctypes.windll.gdi32
        self.kernel32 = ctypes.windll.kernel32
        self.dwmapi = ctypes.windll.dwmapi
        self.gdiplus = ctypes.windll.gdiplus
        self._bind_signatures()

    def _bind_signatures(self) -> None:
        u = self.user32
        g = self.gdi32
        gp = self.gdiplus

        u.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u.DefWindowProcW.restype = _LRESULT
        u.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
        u.RegisterClassExW.restype = wintypes.ATOM
        u.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
        ]
        u.CreateWindowExW.restype = wintypes.HWND
        u.DestroyWindow.argtypes = [wintypes.HWND]
        u.DestroyWindow.restype = wintypes.BOOL
        u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u.ShowWindow.restype = wintypes.BOOL
        u.SetWindowPos.argtypes = [
            wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, wintypes.UINT,
        ]
        u.SetWindowPos.restype = wintypes.BOOL
        u.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        u.GetWindow.restype = wintypes.HWND
        u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.GetWindowRect.restype = wintypes.BOOL
        u.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.GetClientRect.restype = wintypes.BOOL
        u.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        u.ClientToScreen.restype = wintypes.BOOL
        u.IsWindow.argtypes = [wintypes.HWND]
        u.IsWindow.restype = wintypes.BOOL
        u.IsWindowVisible.argtypes = [wintypes.HWND]
        u.IsWindowVisible.restype = wintypes.BOOL
        u.IsIconic.argtypes = [wintypes.HWND]
        u.IsIconic.restype = wintypes.BOOL
        u.WindowFromPoint.argtypes = [wintypes.POINT]
        u.WindowFromPoint.restype = wintypes.HWND
        u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        u.GetAncestor.restype = wintypes.HWND
        u.GetDC.argtypes = [wintypes.HWND]
        u.GetDC.restype = wintypes.HDC
        u.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        u.ReleaseDC.restype = ctypes.c_int
        u.UpdateLayeredWindow.argtypes = [
            wintypes.HWND, wintypes.HDC, ctypes.POINTER(wintypes.POINT),
            ctypes.POINTER(wintypes.SIZE), wintypes.HDC, ctypes.POINTER(wintypes.POINT),
            wintypes.COLORREF, ctypes.POINTER(_BLENDFUNCTION), wintypes.DWORD,
        ]
        u.UpdateLayeredWindow.restype = wintypes.BOOL
        u.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
        u.SetTimer.restype = ctypes.c_size_t
        u.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
        u.KillTimer.restype = wintypes.BOOL
        u.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u.PostMessageW.restype = wintypes.BOOL
        u.PostQuitMessage.argtypes = [ctypes.c_int]
        u.PostQuitMessage.restype = None
        u.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        u.GetMessageW.restype = wintypes.BOOL
        u.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        u.TranslateMessage.restype = wintypes.BOOL
        u.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        u.DispatchMessageW.restype = _LRESULT
        u.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
        u.LoadCursorW.restype = wintypes.HANDLE
        u.SetWindowsHookExW.argtypes = [ctypes.c_int, _HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
        u.SetWindowsHookExW.restype = wintypes.HANDLE
        u.UnhookWindowsHookEx.argtypes = [wintypes.HANDLE]
        u.UnhookWindowsHookEx.restype = wintypes.BOOL
        u.CallNextHookEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
        u.CallNextHookEx.restype = _LRESULT
        u.SetCapture.argtypes = [wintypes.HWND]
        u.SetCapture.restype = wintypes.HWND
        u.ReleaseCapture.argtypes = []
        u.ReleaseCapture.restype = wintypes.BOOL
        u.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        u.GetCursorPos.restype = wintypes.BOOL
        u.GetForegroundWindow.argtypes = []
        u.GetForegroundWindow.restype = wintypes.HWND
        u.GetAsyncKeyState.argtypes = [ctypes.c_int]
        u.GetAsyncKeyState.restype = ctypes.c_short
        if hasattr(u, "SetWindowDisplayAffinity"):
            u.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
            u.SetWindowDisplayAffinity.restype = wintypes.BOOL
        if hasattr(u, "GetDpiForWindow"):
            u.GetDpiForWindow.argtypes = [wintypes.HWND]
            u.GetDpiForWindow.restype = wintypes.UINT

        self.kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        self.kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        self.dwmapi.DwmGetWindowAttribute.argtypes = [
            wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
        ]
        self.dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long

        g.CreateCompatibleDC.argtypes = [wintypes.HDC]
        g.CreateCompatibleDC.restype = wintypes.HDC
        g.DeleteDC.argtypes = [wintypes.HDC]
        g.DeleteDC.restype = wintypes.BOOL
        g.CreateDIBSection.argtypes = [
            wintypes.HDC, ctypes.POINTER(_BITMAPINFO), wintypes.UINT,
            ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
        ]
        g.CreateDIBSection.restype = wintypes.HBITMAP
        g.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        g.SelectObject.restype = wintypes.HGDIOBJ
        g.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        g.DeleteObject.restype = wintypes.BOOL

        # GDI+ flat API signatures
        gp.GdiplusStartup.argtypes = [ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(_GdiplusStartupInput), ctypes.c_void_p]
        gp.GdiplusStartup.restype = ctypes.c_int
        gp.GdiplusShutdown.argtypes = [ctypes.c_size_t]
        gp.GdiplusShutdown.restype = None
        gp.GdipCreateFromHDC.argtypes = [wintypes.HDC, ctypes.POINTER(ctypes.c_void_p)]
        gp.GdipCreateFromHDC.restype = ctypes.c_int
        gp.GdipDeleteGraphics.argtypes = [ctypes.c_void_p]
        gp.GdipDeleteGraphics.restype = ctypes.c_int
        gp.GdipGraphicsClear.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        gp.GdipGraphicsClear.restype = ctypes.c_int
        gp.GdipSetSmoothingMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
        gp.GdipSetSmoothingMode.restype = ctypes.c_int
        gp.GdipSetTextRenderingHint.argtypes = [ctypes.c_void_p, ctypes.c_int]
        gp.GdipSetTextRenderingHint.restype = ctypes.c_int
        gp.GdipCreateSolidFill.argtypes = [wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
        gp.GdipCreateSolidFill.restype = ctypes.c_int
        gp.GdipCreateLineBrushFromRect.argtypes = [
            ctypes.POINTER(_RectF), wintypes.DWORD, wintypes.DWORD, ctypes.c_int, ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        gp.GdipCreateLineBrushFromRect.restype = ctypes.c_int
        gp.GdipDeleteBrush.argtypes = [ctypes.c_void_p]
        gp.GdipDeleteBrush.restype = ctypes.c_int
        gp.GdipCreatePen1.argtypes = [wintypes.DWORD, ctypes.c_float, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
        gp.GdipCreatePen1.restype = ctypes.c_int
        gp.GdipDeletePen.argtypes = [ctypes.c_void_p]
        gp.GdipDeletePen.restype = ctypes.c_int
        gp.GdipSetPenStartCap.argtypes = [ctypes.c_void_p, ctypes.c_int]
        gp.GdipSetPenStartCap.restype = ctypes.c_int
        gp.GdipSetPenEndCap.argtypes = [ctypes.c_void_p, ctypes.c_int]
        gp.GdipSetPenEndCap.restype = ctypes.c_int
        gp.GdipDrawLine.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float,
        ]
        gp.GdipDrawLine.restype = ctypes.c_int
        gp.GdipFillRectangle.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float,
        ]
        gp.GdipFillRectangle.restype = ctypes.c_int
        gp.GdipFillEllipse.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float,
        ]
        gp.GdipFillEllipse.restype = ctypes.c_int
        gp.GdipFillPolygon.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(_PointF), ctypes.c_int, ctypes.c_int,
        ]
        gp.GdipFillPolygon.restype = ctypes.c_int
        gp.GdipDrawPolygon.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(_PointF), ctypes.c_int,
        ]
        gp.GdipDrawPolygon.restype = ctypes.c_int
        gp.GdipCreatePath.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
        gp.GdipCreatePath.restype = ctypes.c_int
        gp.GdipDeletePath.argtypes = [ctypes.c_void_p]
        gp.GdipDeletePath.restype = ctypes.c_int
        gp.GdipAddPathArc.argtypes = [
            ctypes.c_void_p, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float,
            ctypes.c_float, ctypes.c_float,
        ]
        gp.GdipAddPathArc.restype = ctypes.c_int
        gp.GdipClosePathFigure.argtypes = [ctypes.c_void_p]
        gp.GdipClosePathFigure.restype = ctypes.c_int
        gp.GdipFillPath.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        gp.GdipFillPath.restype = ctypes.c_int
        gp.GdipDrawPath.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        gp.GdipDrawPath.restype = ctypes.c_int
        gp.GdipCreateFontFamilyFromName.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        gp.GdipCreateFontFamilyFromName.restype = ctypes.c_int
        gp.GdipDeleteFontFamily.argtypes = [ctypes.c_void_p]
        gp.GdipDeleteFontFamily.restype = ctypes.c_int
        gp.GdipCreateFont.argtypes = [
            ctypes.c_void_p, ctypes.c_float, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p),
        ]
        gp.GdipCreateFont.restype = ctypes.c_int
        gp.GdipDeleteFont.argtypes = [ctypes.c_void_p]
        gp.GdipDeleteFont.restype = ctypes.c_int
        gp.GdipCreateStringFormat.argtypes = [ctypes.c_int, wintypes.WORD, ctypes.POINTER(ctypes.c_void_p)]
        gp.GdipCreateStringFormat.restype = ctypes.c_int
        gp.GdipDeleteStringFormat.argtypes = [ctypes.c_void_p]
        gp.GdipDeleteStringFormat.restype = ctypes.c_int
        gp.GdipSetStringFormatAlign.argtypes = [ctypes.c_void_p, ctypes.c_int]
        gp.GdipSetStringFormatAlign.restype = ctypes.c_int
        gp.GdipSetStringFormatLineAlign.argtypes = [ctypes.c_void_p, ctypes.c_int]
        gp.GdipSetStringFormatLineAlign.restype = ctypes.c_int
        gp.GdipDrawString.argtypes = [
            ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_int, ctypes.c_void_p,
            ctypes.POINTER(_RectF), ctypes.c_void_p, ctypes.c_void_p,
        ]
        gp.GdipDrawString.restype = ctypes.c_int
        gp.GdipMeasureString.argtypes = [
            ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_int, ctypes.c_void_p,
            ctypes.POINTER(_RectF), ctypes.c_void_p, ctypes.POINTER(_RectF),
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
        ]
        gp.GdipMeasureString.restype = ctypes.c_int

    def make_rounded_path(self, x: float, y: float, w: float, h: float, radius: float) -> ctypes.c_void_p:
        gp = self.gdiplus
        path = ctypes.c_void_p()
        gp.GdipCreatePath(0, ctypes.byref(path))
        r = max(1.0, min(float(radius), w / 2.0, h / 2.0))
        d = r * 2.0
        gp.GdipAddPathArc(path, x, y, d, d, 180.0, 90.0)
        gp.GdipAddPathArc(path, x + w - d, y, d, d, 270.0, 90.0)
        gp.GdipAddPathArc(path, x + w - d, y + h - d, d, d, 0.0, 90.0)
        gp.GdipAddPathArc(path, x, y + h - d, d, d, 90.0, 90.0)
        gp.GdipClosePathFigure(path)
        return path

    def commit_layered_surface(
        self,
        hwnd: int,
        x: int,
        y: int,
        w: int,
        h: int,
        draw_fn: Any,
    ) -> None:
        if w <= 0 or h <= 0:
            return
        screen_dc = self.user32.GetDC(0)
        mem_dc = self.gdi32.CreateCompatibleDC(screen_dc)
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = int(w)
        bmi.bmiHeader.biHeight = -int(h)  # Top-down 32-bit premultiplied ARGB DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0  # BI_RGB
        bits_ptr = ctypes.c_void_p()
        hbmp = self.gdi32.CreateDIBSection(mem_dc, ctypes.byref(bmi), 0, ctypes.byref(bits_ptr), 0, 0)
        if not hbmp:
            self.gdi32.DeleteDC(mem_dc)
            self.user32.ReleaseDC(0, screen_dc)
            return
        old_bmp = self.gdi32.SelectObject(mem_dc, hbmp)
        gfx = ctypes.c_void_p()
        try:
            if self.gdiplus.GdipCreateFromHDC(mem_dc, ctypes.byref(gfx)) == 0 and gfx.value:
                self.gdiplus.GdipSetSmoothingMode(gfx, 4)  # SmoothingModeAntiAlias
                self.gdiplus.GdipSetTextRenderingHint(gfx, 4)  # AntiAliasGridFit
                self.gdiplus.GdipGraphicsClear(gfx, 0x00000000)
                draw_fn(gfx, w, h)
                self.gdiplus.GdipDeleteGraphics(gfx)
                gfx = ctypes.c_void_p()

            pt_dst = wintypes.POINT(int(x), int(y))
            sz = wintypes.SIZE(int(w), int(h))
            pt_src = wintypes.POINT(0, 0)
            blend = _BLENDFUNCTION(_AC_SRC_OVER, 0, 255, _AC_SRC_ALPHA)
            self.user32.UpdateLayeredWindow(
                hwnd,
                screen_dc,
                ctypes.byref(pt_dst),
                ctypes.byref(sz),
                mem_dc,
                ctypes.byref(pt_src),
                0,
                ctypes.byref(blend),
                _ULW_ALPHA,
            )
        finally:
            if gfx.value:
                self.gdiplus.GdipDeleteGraphics(gfx)
            self.gdi32.SelectObject(mem_dc, old_bmp)
            self.gdi32.DeleteObject(hbmp)
            self.gdi32.DeleteDC(mem_dc)
            self.user32.ReleaseDC(0, screen_dc)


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
        auto_takeover_on_click: bool = True,
        exclude_from_capture: bool = True,
    ) -> None:
        self._paths = paths
        self._profile = profile
        self._cdp_port = int(cdp_port)
        self._target_pids: set[int] = {int(p) for p in target_pids if int(p) > 0}
        self._token = token
        self._auto_takeover_on_click = bool(auto_takeover_on_click)
        self._exclude_from_capture = bool(exclude_from_capture)
        self._capture_excluded_applied: bool = False
        self._esc_detector = DoubleEscapeDetector(window_seconds=0.8)
        self._lease = OverlayVisibilityLease(initial_hold_seconds=4.0, now_mono=time.monotonic())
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
        self._cursor_visible: bool = False
        self._cursor_css_x: float = 0.0
        self._cursor_css_y: float = 0.0
        self._viewport_w: float = 1280.0
        self._viewport_h: float = 720.0
        self._viewport_dpr: float = 1.0
        self._target_hwnd: int = 0
        self._target_visible: bool = False
        self._overlay_shown: bool = False
        self._frame_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
        self._client_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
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

    def _enable_dpi_awareness(self) -> None:
        with suppress(Exception):
            fn = getattr(self._api.user32, "SetProcessDpiAwarenessContext", None)
            if fn is not None:
                fn.argtypes = [ctypes.c_void_p]
                fn.restype = wintypes.BOOL
                if fn(ctypes.c_void_p(-4)):  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
                    return
        with suppress(Exception):
            shcore = ctypes.windll.shcore
            shcore.SetProcessDpiAwareness(2)

    def _get_scale_for_hwnd(self, hwnd: int) -> float:
        with suppress(Exception):
            if hasattr(self._api.user32, "GetDpiForWindow") and hwnd:
                dpi = int(self._api.user32.GetDpiForWindow(hwnd) or 96)
                if dpi >= 72:
                    return max(1.0, min(3.0, dpi / 96.0))
        return max(1.0, min(3.0, float(self._viewport_dpr or 1.0)))

    def _get_font_family(self) -> ctypes.c_void_p:
        gp = self._api.gdiplus
        for fname in ("Microsoft YaHei UI", "Segoe UI", "Arial"):
            fam = ctypes.c_void_p()
            if gp.GdipCreateFontFamilyFromName(fname, None, ctypes.byref(fam)) == 0 and fam.value:
                return fam
        return ctypes.c_void_p()

    def _sync_control_from_db(self) -> None:
        with suppress(Exception):
            dec = self._store.get_control_status()
            if dec.status != self._control_status:
                self._control_status = dec.status
                if dec.status == "paused":
                    self._action_label = "已由您接管（暂停中）"
                elif dec.status == "running":
                    self._action_label = "Agent 正在控制"
                    self._last_resume_mono = time.monotonic()
                elif dec.status == "aborted":
                    self._action_label = "任务已终止"
                self._redraw_pill()

    def _find_target_chrome_hwnd(self) -> int:
        if self._target_hwnd and self._api.user32.IsWindow(self._target_hwnd):
            return self._target_hwnd
        ok, hwnds = enum_win32_primary_browser_hwnds(self._target_pids)
        if ok and hwnds:
            self._target_hwnd = int(hwnds[0])
            return self._target_hwnd
        return 0

    def _read_chrome_geometry(self, hwnd: int) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]] | None:
        rect = wintypes.RECT()
        dwm_ok = (
            self._api.dwmapi.DwmGetWindowAttribute(
                hwnd, _DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect), ctypes.sizeof(rect)
            )
            == 0
        )
        if not dwm_ok:
            if not self._api.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return None
        fw = rect.right - rect.left
        fh = rect.bottom - rect.top
        if fw < 160 or fh < 120:
            return None

        crect = wintypes.RECT()
        if not self._api.user32.GetClientRect(hwnd, ctypes.byref(crect)):
            client_tuple = (rect.left, rect.top, fw, fh)
        else:
            origin = wintypes.POINT(0, 0)
            self._api.user32.ClientToScreen(hwnd, ctypes.byref(origin))
            cw = max(1, crect.right - crect.left)
            ch = max(1, crect.bottom - crect.top)
            client_tuple = (origin.x, origin.y, cw, ch)
        return (rect.left, rect.top, fw, fh), client_tuple

    def _find_insert_after_above_chrome(self, chrome_hwnd: int) -> int:
        prev = int(self._api.user32.GetWindow(chrome_hwnd, _GW_HWNDPREV) or 0)
        hops = 0
        while prev and prev in (self._glow_hwnd, self._pill_hwnd) and hops < 8:
            prev = int(self._api.user32.GetWindow(prev, _GW_HWNDPREV) or 0)
            hops += 1
        return prev  # 0 == HWND_TOP

    def _draw_glow_surface(self, gfx: ctypes.c_void_p, w: int, h: int) -> None:
        gp = self._api.gdiplus
        scale = self._get_scale_for_hwnd(self._target_hwnd)
        is_paused = self._control_status == "paused"
        pulse = 0.88 + 0.12 * math.sin(self._pulse_phase)

        # Ultra-refined minimalist hairline rim + whisper-soft inner feather (zero gaudy thick borders).
        if is_paused:
            r, g, b = 234, 179, 8  # Muted champagne gold (waiting for handoff)
            depth = max(4.0, 5.5 * scale)
            edge_a = 20
            rim_a = 158
        else:
            r, g, b = 86, 168, 255  # Refined glacier blue
            depth = max(5.0, 7.0 * scale)
            edge_a = int(round(26 * pulse))
            rim_a = int(round(178 * pulse))

        c_edge = _argb(edge_a, r, g, b)
        c_zero = _argb(0, r, g, b)

        # Whisper-thin inward feather along the 4 edges
        edges = (
            (_RectF(0.0, 0.0, float(w), depth), c_edge, c_zero, 1),
            (_RectF(0.0, float(h) - depth, float(w), depth), c_zero, c_edge, 1),
            (_RectF(0.0, 0.0, depth, float(h)), c_edge, c_zero, 0),
            (_RectF(float(w) - depth, 0.0, depth, float(h)), c_zero, c_edge, 0),
        )
        for rect_f, col1, col2, mode in edges:
            brush = ctypes.c_void_p()
            if gp.GdipCreateLineBrushFromRect(ctypes.byref(rect_f), col1, col2, mode, 3, ctypes.byref(brush)) == 0 and brush.value:
                gp.GdipFillRectangle(gfx, brush, rect_f.X, rect_f.Y, rect_f.Width, rect_f.Height)
                gp.GdipDeleteBrush(brush)

        # Delicate 1.5px hairline border flush with Windows 11 native window radius
        rim_inset = 1.0 * scale
        rim_path = self._api.make_rounded_path(
            rim_inset,
            rim_inset,
            max(10.0, float(w) - rim_inset * 2.0),
            max(10.0, float(h) - rim_inset * 2.0),
            8.5 * scale,
        )
        pen = ctypes.c_void_p()
        if gp.GdipCreatePen1(_argb(rim_a, r, g, b), max(1.3, 1.5 * scale), 2, ctypes.byref(pen)) == 0 and pen.value:
            gp.GdipDrawPath(gfx, pen, rim_path)
            gp.GdipDeletePen(pen)
        gp.GdipDeletePath(rim_path)

        # Floating sleek Agent cursor + compact micro-tag when active
        if not is_paused and self._cursor_visible:
            fl, ft, _fw, _fh = self._frame_rect
            cl, ct, cw, ch = self._client_rect
            sx, sy = css_to_physical_viewport_offset(
                self._cursor_css_x,
                self._cursor_css_y,
                client_left=cl,
                client_top=ct,
                client_width=cw,
                client_height=ch,
                viewport_width=self._viewport_w,
                viewport_height=self._viewport_h,
                device_scale_factor=self._viewport_dpr,
            )
            cx = max(4.0, min(float(w) - 4.0, sx - float(fl)))
            cy = max(4.0, min(float(h) - 4.0, sy - float(ft)))

            # Subtle soft halo behind pointer tip
            for rad_mul, alpha in ((14.0, 20), (8.0, 40)):
                rad = rad_mul * scale
                hb = ctypes.c_void_p()
                if gp.GdipCreateSolidFill(_argb(alpha, 86, 168, 255), ctypes.byref(hb)) == 0 and hb.value:
                    gp.GdipFillEllipse(gfx, hb, cx + 2.5 * scale - rad, cy + 3.0 * scale - rad, rad * 2.0, rad * 2.0)
                    gp.GdipDeleteBrush(hb)

            # Refined sleek vector cursor polygon
            pts_arr = (_PointF * 7)(
                _PointF(cx, cy),
                _PointF(cx, cy + 16.5 * scale),
                _PointF(cx + 4.3 * scale, cy + 12.6 * scale),
                _PointF(cx + 7.2 * scale, cy + 18.4 * scale),
                _PointF(cx + 9.4 * scale, cy + 17.3 * scale),
                _PointF(cx + 6.4 * scale, cy + 11.5 * scale),
                _PointF(cx + 12.0 * scale, cy + 11.5 * scale),
            )
            fill_b = ctypes.c_void_p()
            if gp.GdipCreateSolidFill(_argb(242, 15, 19, 28), ctypes.byref(fill_b)) == 0 and fill_b.value:
                gp.GdipFillPolygon(gfx, fill_b, pts_arr, 7, 0)
                gp.GdipDeleteBrush(fill_b)
            out_p = ctypes.c_void_p()
            if gp.GdipCreatePen1(_argb(255, 255, 255, 255), max(1.2, 1.4 * scale), 2, ctypes.byref(out_p)) == 0 and out_p.value:
                gp.GdipDrawPolygon(gfx, out_p, pts_arr, 7)
                gp.GdipDeletePen(out_p)

            # Slim dark glass action micro-tag beside cursor
            label = self._action_label or "控制中"
            fam = self._get_font_family()
            if fam.value:
                font = ctypes.c_void_p()
                fmt = ctypes.c_void_p()
                if gp.GdipCreateFont(fam, 10.5 * scale, 0, 2, ctypes.byref(font)) == 0 and font.value:
                    gp.GdipCreateStringFormat(0, 0, ctypes.byref(fmt))
                    gp.GdipSetStringFormatAlign(fmt, 1)
                    gp.GdipSetStringFormatLineAlign(fmt, 1)
                    layout = _RectF(0.0, 0.0, 260.0 * scale, 32.0 * scale)
                    measured = _RectF()
                    c_fit = ctypes.c_int(0)
                    l_fit = ctypes.c_int(0)
                    gp.GdipMeasureString(
                        gfx, label, len(label), font, ctypes.byref(layout), fmt,
                        ctypes.byref(measured), ctypes.byref(c_fit), ctypes.byref(l_fit),
                    )
                    pill_w = max(68.0 * scale, measured.Width + 18.0 * scale)
                    pill_h = 22.0 * scale
                    px = cx + 14.0 * scale
                    py = cy + 10.0 * scale
                    if px + pill_w > float(w) - 12.0 * scale:
                        px = max(12.0 * scale, cx - pill_w - 8.0 * scale)
                    if py + pill_h > float(h) - 64.0 * scale:
                        py = max(12.0 * scale, cy - pill_h - 6.0 * scale)

                    p_path = self._api.make_rounded_path(px, py, pill_w, pill_h, pill_h / 2.0)
                    pb = ctypes.c_void_p()
                    if gp.GdipCreateSolidFill(_argb(232, 15, 19, 28), ctypes.byref(pb)) == 0 and pb.value:
                        gp.GdipFillPath(gfx, pb, p_path)
                        gp.GdipDeleteBrush(pb)
                    pp = ctypes.c_void_p()
                    if gp.GdipCreatePen1(_argb(42, 255, 255, 255), max(1.0, 1.0 * scale), 2, ctypes.byref(pp)) == 0 and pp.value:
                        gp.GdipDrawPath(gfx, pp, p_path)
                        gp.GdipDeletePen(pp)
                    gp.GdipDeletePath(p_path)

                    tb = ctypes.c_void_p()
                    if gp.GdipCreateSolidFill(_argb(245, 241, 245, 249), ctypes.byref(tb)) == 0 and tb.value:
                        trect = _RectF(px, py, pill_w, pill_h)
                        gp.GdipDrawString(gfx, label, len(label), font, ctypes.byref(trect), fmt, tb)
                        gp.GdipDeleteBrush(tb)
                    if fmt.value:
                        gp.GdipDeleteStringFormat(fmt)
                    gp.GdipDeleteFont(font)
                gp.GdipDeleteFontFamily(fam)

    def _draw_pill_surface(self, gfx: ctypes.c_void_p, w: int, h: int) -> None:
        gp = self._api.gdiplus
        scale = self._get_scale_for_hwnd(self._target_hwnd)
        is_paused = self._control_status == "paused"
        pulse = 0.82 + 0.18 * math.sin(self._pulse_phase)

        # Compact 38px single-row liquid-glass stadium island
        radius = (float(h) - 2.0) / 2.0
        bg_path = self._api.make_rounded_path(1.0, 1.0, float(w) - 2.0, float(h) - 2.0, radius)
        bg_b = ctypes.c_void_p()
        if gp.GdipCreateSolidFill(_argb(232, 15, 19, 28), ctypes.byref(bg_b)) == 0 and bg_b.value:
            gp.GdipFillPath(gfx, bg_b, bg_path)
            gp.GdipDeleteBrush(bg_b)
        # Subtle glass perimeter highlight (neutral white-slate, never loud colored ring)
        rim_col = _argb(66, 234, 179, 8) if is_paused else _argb(38, 255, 255, 255)
        bg_p = ctypes.c_void_p()
        if gp.GdipCreatePen1(rim_col, max(1.0, 1.0 * scale), 2, ctypes.byref(bg_p)) == 0 and bg_p.value:
            gp.GdipDrawPath(gfx, bg_p, bg_path)
            gp.GdipDeletePen(bg_p)
        gp.GdipDeletePath(bg_path)

        # Delicate breathing status indicator dot (no cluttered grip bars)
        dot_size = 7.0 * scale
        dot_x = 14.0 * scale
        dot_y = (float(h) - dot_size) / 2.0
        if is_paused:
            dot_col = _argb(255, 251, 191, 36)
            halo_col = _argb(44, 251, 191, 36)
        else:
            dot_col = _argb(255, 56, 189, 248)
            halo_col = _argb(int(round(52 * pulse)), 56, 189, 248)
        hb = ctypes.c_void_p()
        if gp.GdipCreateSolidFill(halo_col, ctypes.byref(hb)) == 0 and hb.value:
            gp.GdipFillEllipse(gfx, hb, dot_x - 3.5 * scale, dot_y - 3.5 * scale, dot_size + 7.0 * scale, dot_size + 7.0 * scale)
            gp.GdipDeleteBrush(hb)
        db = ctypes.c_void_p()
        if gp.GdipCreateSolidFill(dot_col, ctypes.byref(db)) == 0 and db.value:
            gp.GdipFillEllipse(gfx, db, dot_x, dot_y, dot_size, dot_size)
            gp.GdipDeleteBrush(db)

        # Right-aligned controls: compact primary pill + circular ghost close (×) button
        btn_h = 24.0 * scale
        btn_y = (float(h) - btn_h) / 2.0
        abort_d = 24.0 * scale
        prim_w = (76.0 if is_paused else 48.0) * scale
        pad_r = 8.0 * scale
        gap = 6.0 * scale
        ax = float(w) - pad_r - abort_d
        px = ax - gap - prim_w
        div_x = px - 9.0 * scale
        self._primary_btn_local = (px, btn_y, prim_w, btn_h)
        self._abort_btn_local = (ax, btn_y, abort_d, abort_d)

        # Hairline vertical divider
        div_b = ctypes.c_void_p()
        if gp.GdipCreateSolidFill(_argb(32, 255, 255, 255), ctypes.byref(div_b)) == 0 and div_b.value:
            gp.GdipFillRectangle(gfx, div_b, div_x, (float(h) - 14.0 * scale) / 2.0, max(1.0, 1.0 * scale), 14.0 * scale)
            gp.GdipDeleteBrush(div_b)

        # Primary button ([接管] frosted chip or [交回 Agent] soft cobalt pill)
        p_path = self._api.make_rounded_path(px, btn_y, prim_w, btn_h, btn_h / 2.0)
        if is_paused:
            p_bg = _argb(245, 79, 146, 255) if self._hover_btn == "primary" else _argb(228, 59, 130, 246)
        else:
            p_bg = _argb(54, 255, 255, 255) if self._hover_btn == "primary" else _argb(26, 255, 255, 255)
        pb = ctypes.c_void_p()
        if gp.GdipCreateSolidFill(p_bg, ctypes.byref(pb)) == 0 and pb.value:
            gp.GdipFillPath(gfx, pb, p_path)
            gp.GdipDeleteBrush(pb)
        if not is_paused:
            pp = ctypes.c_void_p()
            if gp.GdipCreatePen1(_argb(38, 255, 255, 255), max(1.0, 1.0 * scale), 2, ctypes.byref(pp)) == 0 and pp.value:
                gp.GdipDrawPath(gfx, pp, p_path)
                gp.GdipDeletePen(pp)
        gp.GdipDeletePath(p_path)

        # Minimal circular ghost abort/close (×) icon button (only tints soft rose on hover!)
        a_bg = _argb(76, 239, 68, 68) if self._hover_btn == "abort" else _argb(14, 255, 255, 255)
        ab = ctypes.c_void_p()
        if gp.GdipCreateSolidFill(a_bg, ctypes.byref(ab)) == 0 and ab.value:
            gp.GdipFillEllipse(gfx, ab, ax, btn_y, abort_d, abort_d)
            gp.GdipDeleteBrush(ab)
        x_col = _argb(250, 254, 202, 202) if self._hover_btn == "abort" else _argb(185, 203, 213, 225)
        xp = ctypes.c_void_p()
        if gp.GdipCreatePen1(x_col, max(1.3, 1.5 * scale), 2, ctypes.byref(xp)) == 0 and xp.value:
            gp.GdipSetPenStartCap(xp, 2)  # LineCapRound
            gp.GdipSetPenEndCap(xp, 2)
            cx_a = ax + abort_d / 2.0
            cy_a = btn_y + abort_d / 2.0
            arm = 3.8 * scale
            gp.GdipDrawLine(gfx, xp, cx_a - arm, cy_a - arm, cx_a + arm, cy_a + arm)
            gp.GdipDrawLine(gfx, xp, cx_a + arm, cy_a - arm, cx_a - arm, cy_a + arm)
            gp.GdipDeletePen(xp)

        # Single-row clean typography
        fam = self._get_font_family()
        if fam.value:
            fmt_left = ctypes.c_void_p()
            fmt_center = ctypes.c_void_p()
            gp.GdipCreateStringFormat(0, 0, ctypes.byref(fmt_left))
            gp.GdipSetStringFormatAlign(fmt_left, 0)
            gp.GdipSetStringFormatLineAlign(fmt_left, 1)
            gp.GdipCreateStringFormat(0, 0, ctypes.byref(fmt_center))
            gp.GdipSetStringFormatAlign(fmt_center, 1)
            gp.GdipSetStringFormatLineAlign(fmt_center, 1)

            def _draw_text(text: str, rect: _RectF, size: float, bold: bool, col: int, fmt: ctypes.c_void_p) -> None:
                f = ctypes.c_void_p()
                if gp.GdipCreateFont(fam, size * scale, 1 if bold else 0, 2, ctypes.byref(f)) == 0 and f.value:
                    b = ctypes.c_void_p()
                    if gp.GdipCreateSolidFill(col, ctypes.byref(b)) == 0 and b.value:
                        gp.GdipDrawString(gfx, text, len(text), f, ctypes.byref(rect), fmt, b)
                        gp.GdipDeleteBrush(b)
                    gp.GdipDeleteFont(f)

            text_x = 27.0 * scale
            text_w = max(72.0 * scale, div_x - text_x - 6.0 * scale)
            status_txt = "已接管 · 待交回" if is_paused else "OONE · 控制中"
            status_col = _argb(255, 253, 230, 138) if is_paused else _argb(245, 241, 245, 249)
            _draw_text(status_txt, _RectF(text_x, 0.0, text_w, float(h)), 11.2, False, status_col, fmt_left)

            p_label = "交回 Agent" if is_paused else "接管"
            _draw_text(p_label, _RectF(px, btn_y, prim_w, btn_h), 10.8, is_paused, _argb(255, 255, 255, 255), fmt_center)

            if fmt_left.value:
                gp.GdipDeleteStringFormat(fmt_left)
            if fmt_center.value:
                gp.GdipDeleteStringFormat(fmt_center)
            gp.GdipDeleteFontFamily(fam)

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

    def _handle_primary_button(self) -> None:
        now = time.monotonic()
        if self._control_status == "paused":
            self._store.set_control_status("running", reason="")
            self._control_status = "running"
            self._action_label = "Agent 正在恢复"
            self._last_resume_mono = now
            self._lease.on_lease(now, active=False, waiting=False, hold_seconds=2.0)
        else:
            self._store.set_control_status("paused", reason="user_takeover_button")
            self._control_status = "paused"
            self._action_label = "已接管 · 待交回"
            self._lease.on_lease(now, active=False, waiting=True, ttl_seconds=15.0)
        self._position_pill_for_frame(update_glow=True, udp_dirty=True)

    def _handle_abort_button(self) -> None:
        self._store.set_control_status("aborted", reason="user_aborted_button")
        self._control_status = "aborted"
        self._request_exit()

    def _handle_user_clicked_browser(self) -> None:
        now = time.monotonic()
        if self._control_status != "running" or not self._lease.is_takeover_armed(now):
            return
        if (now - self._last_resume_mono) < 0.4:
            return
        self._store.set_control_status("paused", reason="user_clicked_browser")
        self._control_status = "paused"
        self._action_label = "已接管 · 待交回"
        self._lease.on_lease(now, active=False, waiting=True, ttl_seconds=15.0)
        self._position_pill_for_frame(update_glow=True, udp_dirty=True)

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
                            self._api.user32.PostMessageW(self._pill_hwnd, _WM_APP_CLICK_PAUSE, 0, 0)
        return int(self._api.user32.CallNextHookEx(self._mouse_hook, n_code, w_param, l_param))

    def _glow_wndproc(self, hwnd: int, msg: int, w_param: int, l_param: int) -> int:
        if msg == _WM_MOUSEACTIVATE:
            return _MA_NOACTIVATE
        if msg == _WM_DESTROY:
            self._api.user32.PostQuitMessage(0)
            return 0
        return int(self._api.user32.DefWindowProcW(hwnd, msg, w_param, l_param))

    def _pill_wndproc(self, hwnd: int, msg: int, w_param: int, l_param: int) -> int:
        if msg == _WM_MOUSEACTIVATE:
            return _MA_NOACTIVATE
        if msg == _WM_APP_CLICK_PAUSE:
            self._handle_user_clicked_browser()
            return 0
        if msg == _WM_MOUSEMOVE:
            if self._dragging_pill:
                pt = wintypes.POINT()
                if self._api.user32.GetCursorPos(ctypes.byref(pt)):
                    dx = int(pt.x) - self._drag_start_screen[0]
                    dy = int(pt.y) - self._drag_start_screen[1]
                    self._pill_offset_x = self._drag_start_offset[0] + dx
                    self._pill_offset_y = self._drag_start_offset[1] + dy
                    self._position_pill_for_frame()
                return 0
            lx = ctypes.c_short(l_param & 0xFFFF).value
            ly = ctypes.c_short((l_param >> 16) & 0xFFFF).value
            hit = self._hit_test_pill(lx, ly)
            if hit != self._hover_btn:
                self._hover_btn = hit
                self._redraw_pill()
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
            return 0
        if msg == _WM_TIMER:
            self._on_tick()
            return 0
        if msg == _WM_DESTROY:
            self._api.user32.PostQuitMessage(0)
            return 0
        return int(self._api.user32.DefWindowProcW(hwnd, msg, w_param, l_param))

    def _drain_udp(self) -> bool:
        """Process all pending loopback UDP packets; return True if visual redraw needed."""
        if self._udp_sock is None:
            return False
        dirty = False
        for _ in range(64):
            try:
                raw, sender = self._udp_sock.recvfrom(8192)
            except BlockingIOError:
                break
            except OSError:
                break
            try:
                msg = json.loads(raw.decode("utf-8", errors="replace"))
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(msg, dict) or not secrets.compare_digest(str(msg.get("token") or ""), self._token):
                continue
            kind = str(msg.get("type") or "")
            if kind == "ping":
                now = time.monotonic()
                reply = {
                    "ok": True,
                    "state": {
                        "backend": "windows_win32",
                        "control_status": self._control_status,
                        "target_visible": self._target_visible,
                        "overlay_shown": self._overlay_shown,
                        "lease_active": self._lease.is_active(now),
                        "lease_waiting": self._lease.is_waiting(now),
                        "target_hwnd": self._target_hwnd,
                        "click_to_takeover": bool(self._mouse_hook),
                        "capture_excluded": bool(self._capture_excluded_applied),
                        "double_esc_takeover": True,
                        "cursor_visible": self._cursor_visible,
                        "action_label": self._action_label,
                    },
                }
                with suppress(OSError):
                    self._udp_sock.sendto(json.dumps(reply, ensure_ascii=False).encode("utf-8"), sender)
            elif kind == "stop":
                self._request_exit()
                return False
            elif kind == "lease":
                now = time.monotonic()
                self._lease.on_lease(
                    now,
                    active=bool(msg.get("active")),
                    waiting=bool(msg.get("waiting")),
                    ttl_seconds=float(msg.get("ttl_seconds") or 90.0),
                    hold_seconds=float(msg.get("hold_seconds") if msg.get("hold_seconds") is not None else 4.0),
                )
                if not bool(msg.get("active")) and not bool(msg.get("waiting")):
                    self._cursor_visible = False
                dirty = True
            elif kind == "cursor":
                if "x" in msg and "y" in msg:
                    self._cursor_css_x = float(msg["x"])
                    self._cursor_css_y = float(msg["y"])
                    self._cursor_visible = True
                if msg.get("label"):
                    self._action_label = str(msg["label"])[:32]
                self._lease.on_activity(time.monotonic(), hold_seconds=5.0)
                dirty = True
            elif kind == "action":
                if msg.get("label"):
                    self._action_label = str(msg["label"])[:32]
                self._lease.on_activity(time.monotonic(), hold_seconds=5.0)
                dirty = True
            elif kind == "viewport":
                if float(msg.get("width") or 0) > 0:
                    self._viewport_w = float(msg["width"])
                if float(msg.get("height") or 0) > 0:
                    self._viewport_h = float(msg["height"])
                if float(msg.get("device_scale_factor") or 0) > 0:
                    self._viewport_dpr = float(msg["device_scale_factor"])
                dirty = True
            elif kind == "control":
                st = str(msg.get("status") or "")
                if st in {"running", "paused", "aborted"}:
                    self._control_status = st
                    if st == "paused":
                        self._action_label = "已由您接管（暂停中）"
                    elif st == "running":
                        self._action_label = "Agent 正在控制"
                        self._last_resume_mono = time.monotonic()
                    elif st == "aborted":
                        self._request_exit()
                        return False
                    dirty = True
            elif kind == "target":
                raw_pids = msg.get("pids")
                if isinstance(raw_pids, list):
                    self._target_pids = {int(p) for p in raw_pids if int(p) > 0}
                    self._target_hwnd = 0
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
        base_w = 282.0 if self._control_status == "paused" else 244.0
        pw = min(max(210, int(round(base_w * scale))), max(210, fw - 24))
        ph = int(round(38.0 * scale))
        base_pl = fl + max(0, (fw - pw) // 2)
        base_pt = ft + max(12, fh - ph - int(round(14.0 * scale)))
        # Clamp user drag offset strictly inside the Chrome frame
        min_pl, max_pl = fl + 12, max(fl + 12, fl + fw - pw - 12)
        min_pt, max_pt = ft + 12, max(ft + 12, ft + fh - ph - 12)
        pl = max(min_pl, min(max_pl, base_pl + self._pill_offset_x))
        pt = max(min_pt, min(max_pt, base_pt + self._pill_offset_y))
        self._pill_offset_x = pl - base_pl
        self._pill_offset_y = pt - base_pt
        pill_size_changed = (pw, ph) != (self._pill_rect_screen[2], self._pill_rect_screen[3])
        self._pill_rect_screen = (pl, pt, pw, ph)

        insert_after = self._find_insert_after_above_chrome(hwnd)
        self._api.user32.SetWindowPos(
            self._pill_hwnd, insert_after, pl, pt, pw, ph, _SWP_NOACTIVATE | _SWP_SHOWWINDOW
        )
        if update_glow:
            self._api.user32.SetWindowPos(
                self._glow_hwnd, self._pill_hwnd, fl, ft, fw, fh, _SWP_NOACTIVATE | _SWP_SHOWWINDOW
            )
            if geom_changed or udp_dirty or pill_size_changed or (self._tick_count % 2 == 0):
                self._redraw_glow()
            if geom_changed or udp_dirty or pill_size_changed:
                self._redraw_pill()
        else:
            self._redraw_pill()

    def _on_tick(self) -> None:
        self._tick_count += 1
        self._pulse_phase += 0.14
        udp_dirty = self._drain_udp()
        if not self._running:
            return

        if self._tick_count % 5 == 0:
            self._sync_control_from_db()

        now = time.monotonic()
        lease_visible = self._lease.is_visible(now)
        if self._lease.should_auto_exit(now):
            self._request_exit()
            return

        chrome_hwnd = self._find_target_chrome_hwnd()
        visible = False
        geom = None
        if lease_visible and chrome_hwnd and self._api.user32.IsWindow(chrome_hwnd):
            if self._api.user32.IsWindowVisible(chrome_hwnd) and not self._api.user32.IsIconic(chrome_hwnd):
                geom = self._read_chrome_geometry(chrome_hwnd)
                visible = geom is not None

        if visible and geom is not None:
            self._missing_ticks = 0
            was_shown = self._overlay_shown
            frame_rect, client_rect = geom
            geom_changed = (frame_rect != self._frame_rect) or (client_rect != self._client_rect) or (not was_shown)
            self._frame_rect = frame_rect
            self._client_rect = client_rect
            self._target_visible = True
            self._overlay_shown = True

            fl, ft, fw, fh = frame_rect
            self._position_pill_for_frame(chrome_hwnd=chrome_hwnd, update_glow=True, geom_changed=geom_changed, udp_dirty=udp_dirty)
            # Lightweight foreground-only double-Esc emergency stop (armed ONLY while Agent is active).
            if self._control_status == "running" and self._lease.is_takeover_armed(now):
                fg_hwnd = int(self._api.user32.GetForegroundWindow() or 0)
                if fg_hwnd == chrome_hwnd and (now - self._last_resume_mono) >= 0.4:
                    esc_down = bool(self._api.user32.GetAsyncKeyState(_VK_ESCAPE) & 0x8000)
                    if self._esc_detector.feed(esc_down, now):
                        self._control_status = "paused"
                        self._action_label = "已接管 · 待交回"
                        self._store.set_control_status("paused", reason="user_double_esc")
                        self._lease.on_lease(now, active=False, waiting=True, ttl_seconds=15.0)
                        self._position_pill_for_frame(chrome_hwnd=chrome_hwnd, update_glow=True, udp_dirty=True)
                else:
                    self._esc_detector.reset()
            else:
                self._esc_detector.reset()
        else:
            self._esc_detector.reset()
            if self._overlay_shown or self._target_visible:
                self._target_visible = False
                self._overlay_shown = False
                self._cursor_visible = False
                self._api.user32.ShowWindow(self._glow_hwnd, _SW_HIDE)
                self._api.user32.ShowWindow(self._pill_hwnd, _SW_HIDE)
            # Auto-exit cleanly once all tracked browser PIDs terminate
            if self._tick_count % 10 == 0:
                if self._target_pids and not any(_is_pid_alive_win32(p) for p in self._target_pids):
                    self._missing_ticks += 1
                    if self._missing_ticks >= 3:
                        self._request_exit()
                else:
                    self._missing_ticks = 0

    def _request_exit(self) -> None:
        self._running = False
        if self._pill_hwnd:
            self._api.user32.PostQuitMessage(0)

    def run(self) -> int:
        self._enable_dpi_awareness()
        gp_input = _GdiplusStartupInput(1, None, False, False)
        if self._api.gdiplus.GdiplusStartup(ctypes.byref(self._gdip_token), ctypes.byref(gp_input), None) != 0:
            return 1

        hinst = self._api.kernel32.GetModuleHandleW(None)
        cursor_arrow = self._api.user32.LoadCursorW(None, ctypes.c_void_p(32512))  # IDC_ARROW
        cursor_hand = self._api.user32.LoadCursorW(None, ctypes.c_void_p(32649))  # IDC_HAND

        cls_glow = f"OoneOverlayGlow_{os.getpid()}"
        cls_pill = f"OoneOverlayPill_{os.getpid()}"

        wc1 = _WNDCLASSEXW()
        wc1.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc1.lpfnWndProc = self._glow_wndproc_cb
        wc1.hInstance = hinst
        wc1.hCursor = cursor_arrow
        wc1.lpszClassName = cls_glow
        self._api.user32.RegisterClassExW(ctypes.byref(wc1))

        wc2 = _WNDCLASSEXW()
        wc2.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc2.lpfnWndProc = self._pill_wndproc_cb
        wc2.hInstance = hinst
        wc2.hCursor = cursor_hand
        wc2.lpszClassName = cls_pill
        self._api.user32.RegisterClassExW(ctypes.byref(wc2))

        self._glow_hwnd = int(
            self._api.user32.CreateWindowExW(
                _WS_EX_LAYERED | _WS_EX_TRANSPARENT | _WS_EX_TOOLWINDOW | _WS_EX_NOACTIVATE,
                cls_glow,
                "OONE Overlay Glow",
                _WS_POPUP,
                0, 0, 10, 10,
                0, 0, hinst, 0,
            )
            or 0
        )
        self._pill_hwnd = int(
            self._api.user32.CreateWindowExW(
                _WS_EX_LAYERED | _WS_EX_TOOLWINDOW | _WS_EX_NOACTIVATE,
                cls_pill,
                "OONE Agent Control",
                _WS_POPUP,
                0, 0, 360, 54,
                0, 0, hinst, 0,
            )
            or 0
        )
        if not self._glow_hwnd or not self._pill_hwnd:
            return 2

        # Exclude native overlay windows from OS screen-capture streams by default (prevents VLM self-capture).
        if self._exclude_from_capture and hasattr(self._api.user32, "SetWindowDisplayAffinity"):
            ok_glow = False
            ok_pill = False
            with suppress(Exception):
                ok_glow = bool(
                    self._api.user32.SetWindowDisplayAffinity(self._glow_hwnd, _WDA_EXCLUDEFROMCAPTURE)
                )
                ok_pill = bool(
                    self._api.user32.SetWindowDisplayAffinity(self._pill_hwnd, _WDA_EXCLUDEFROMCAPTURE)
                )
            self._capture_excluded_applied = ok_glow and ok_pill

        # Bind loopback UDP socket for instant telemetry
        self._udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._udp_sock.bind(("127.0.0.1", 0))
        self._udp_sock.setblocking(False)
        self._udp_port = int(self._udp_sock.getsockname()[1])

        # Read initial control state
        self._sync_control_from_db()

        # Install decoupled low-level physical mouse hook for instant click-to-takeover
        if self._auto_takeover_on_click:
            self._mouse_hook = int(
                self._api.user32.SetWindowsHookExW(_WH_MOUSE_LL, self._hook_cb, 0, 0) or 0
            )

        write_overlay_info(
            self._paths,
            self._profile,
            {
                "profile": self._profile,
                "pid": os.getpid(),
                "backend": "windows_win32",
                "udp_port": self._udp_port,
                "cdp_port": self._cdp_port,
                "token": self._token,
                "click_to_takeover": bool(self._mouse_hook),
                "capture_excluded": bool(self._capture_excluded_applied),
                "double_esc_takeover": True,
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
            self._running = False
            with suppress(Exception):
                self._api.user32.KillTimer(self._pill_hwnd, 1)
            if self._mouse_hook:
                with suppress(Exception):
                    self._api.user32.UnhookWindowsHookEx(self._mouse_hook)
                self._mouse_hook = 0
            if self._glow_hwnd:
                with suppress(Exception):
                    self._api.user32.DestroyWindow(self._glow_hwnd)
            if self._pill_hwnd:
                with suppress(Exception):
                    self._api.user32.DestroyWindow(self._pill_hwnd)
            if self._udp_sock is not None:
                with suppress(OSError):
                    self._udp_sock.close()
            remove_overlay_info(self._paths, self._profile, expected_token=self._token)
            if self._gdip_token.value:
                with suppress(Exception):
                    self._api.gdiplus.GdiplusShutdown(self._gdip_token)
        return 0


class WindowsWin32OverlayBackend:
    """Spawns the detached native Win32 + GDI+ overlay helper subprocess with zero console flash."""

    @property
    def backend_name(self) -> str:
        return "windows_win32"

    def capabilities(self) -> dict[str, Any]:
        return {
            "backend": self.backend_name,
            "supported": os.name == "nt",
            "zero_dom_injection": True,
            "click_to_takeover": os.name == "nt",
            "double_esc_takeover": os.name == "nt",
            "capture_excluded_default": True,
            "zero_permission_pill_buttons": True,
        }

    def launch(
        self,
        *,
        paths: BrowserPaths,
        profile: str,
        cdp_port: int,
        target_pids: list[int],
        auto_takeover_on_click: bool = True,
        wait_timeout: float = 4.0,
    ) -> dict[str, Any]:
        if os.name != "nt":
            return {"running": False, "started_new": False, "degraded": True, **self.capabilities()}

        token = secrets.token_hex(24)
        cmd = [
            sys.executable,
            "-m",
            "oone_browser.overlay.windows_overlay",
            "--profile",
            profile,
            "--data-dir",
            str(paths.root),
            "--cdp-port",
            str(int(cdp_port)),
            "--target-pids",
            ",".join(str(int(p)) for p in target_pids if int(p) > 0),
            "--token",
            token,
        ]
        if not auto_takeover_on_click:
            cmd.append("--no-click-takeover")
        if not is_overlay_capture_excluded():
            cmd.append("--allow-capture")

        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        try:
            subprocess.Popen(cmd, creationflags=_WIN32_HELPER_FLAGS | _WIN32_BREAKAWAY, **popen_kwargs)
        except OSError:
            subprocess.Popen(cmd, creationflags=_WIN32_HELPER_FLAGS, **popen_kwargs)

        deadline = time.monotonic() + max(0.5, float(wait_timeout))
        while time.monotonic() < deadline:
            live = ping_overlay_udp(paths, profile, timeout=0.35)
            if live is not None:
                return {**live, "started_new": True}
            time.sleep(0.1)

        return {
            "running": False,
            "started_new": False,
            "degraded": True,
            "reason": "Windows native overlay helper timed out during startup.",
            **self.capabilities(),
        }


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="oone-browser-win-overlay")
    parser.add_argument("--profile", default="default")
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--cdp-port", type=int, default=0)
    parser.add_argument("--target-pids", default="")
    parser.add_argument("--token", required=True)
    parser.add_argument("--no-click-takeover", action="store_true")
    parser.add_argument("--allow-capture", action="store_true")
    args = parser.parse_args(argv)

    pids = [int(p.strip()) for p in str(args.target_pids).split(",") if p.strip().isdigit()]
    paths = BrowserPaths(data_dir=args.data_dir)
    app = WindowsOverlayApp(
        paths=paths,
        profile=args.profile,
        cdp_port=args.cdp_port,
        target_pids=pids,
        token=args.token,
        auto_takeover_on_click=not bool(args.no_click_takeover),
        exclude_from_capture=not bool(args.allow_capture),
    )
    return app.run()


if __name__ == "__main__":
    raise SystemExit(_main())
