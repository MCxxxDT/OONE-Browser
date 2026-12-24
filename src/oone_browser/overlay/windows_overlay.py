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
from ctypes import wintypes
import json
import math
import os
import secrets
import socket
import subprocess
import sys
import time
from typing import Any

from ..paths import BrowserPaths
from ..platform.windows import enum_win32_primary_browser_hwnds
from ..state_store import ProfileStateStore
from .protocol import (
    DoubleEscapeDetector,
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
        pulse = 0.84 + 0.16 * math.sin(self._pulse_phase)

        if is_paused:
            r, g, b = 245, 158, 11  # Warm amber
            depth = max(10.0, 14.0 * scale)
            edge_a = 80
            rim_a = 185
        else:
            r, g, b = 28, 174, 255  # Luminous electric cyan-blue
            depth = max(20.0, 32.0 * scale)
            edge_a = int(round(138 * pulse))
            rim_a = int(round(235 * pulse))

        c_edge = _argb(edge_a, r, g, b)
        c_zero = _argb(0, r, g, b)

        # 4 smooth inward edge gradients (Top, Bottom, Left, Right)
        edges = (
            (_RectF(0.0, 0.0, float(w), depth), c_edge, c_zero, 1),  # Vertical top->down
            (_RectF(0.0, float(h) - depth, float(w), depth), c_zero, c_edge, 1),  # Vertical up->bottom
            (_RectF(0.0, 0.0, depth, float(h)), c_edge, c_zero, 0),  # Horizontal left->right
            (_RectF(float(w) - depth, 0.0, depth, float(h)), c_zero, c_edge, 0),  # Horizontal left->right
        )
        for rect_f, col1, col2, mode in edges:
            brush = ctypes.c_void_p()
            if gp.GdipCreateLineBrushFromRect(ctypes.byref(rect_f), col1, col2, mode, 3, ctypes.byref(brush)) == 0 and brush.value:
                gp.GdipFillRectangle(gfx, brush, rect_f.X, rect_f.Y, rect_f.Width, rect_f.Height)
                gp.GdipDeleteBrush(brush)

        # Crisp luminous outer rim
        rim_inset = 1.5 * scale
        rim_path = self._api.make_rounded_path(
            rim_inset,
            rim_inset,
            max(10.0, float(w) - rim_inset * 2.0),
            max(10.0, float(h) - rim_inset * 2.0),
            8.0 * scale,
        )
        pen = ctypes.c_void_p()
        if gp.GdipCreatePen1(_argb(rim_a, r, g, b), max(2.0, 2.4 * scale), 2, ctypes.byref(pen)) == 0 and pen.value:
            gp.GdipDrawPath(gfx, pen, rim_path)
            gp.GdipDeletePen(pen)
        gp.GdipDeletePath(rim_path)

        # Floating Agent cursor + frosted action pill when active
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

            # Soft concentric cyan halo behind pointer tip
            for rad_mul, alpha in ((22.0, 26), (14.0, 48), (8.0, 82)):
                rad = rad_mul * scale
                hb = ctypes.c_void_p()
                if gp.GdipCreateSolidFill(_argb(alpha, 56, 189, 248), ctypes.byref(hb)) == 0 and hb.value:
                    gp.GdipFillEllipse(gfx, hb, cx + 3.0 * scale - rad, cy + 4.0 * scale - rad, rad * 2.0, rad * 2.0)
                    gp.GdipDeleteBrush(hb)

            # Crisp vector arrow cursor polygon
            pts_arr = (_PointF * 7)(
                _PointF(cx, cy),
                _PointF(cx, cy + 20.0 * scale),
                _PointF(cx + 5.2 * scale, cy + 15.2 * scale),
                _PointF(cx + 8.8 * scale, cy + 22.5 * scale),
                _PointF(cx + 11.4 * scale, cy + 21.2 * scale),
                _PointF(cx + 7.8 * scale, cy + 14.0 * scale),
                _PointF(cx + 14.5 * scale, cy + 14.0 * scale),
            )
            fill_b = ctypes.c_void_p()
            if gp.GdipCreateSolidFill(_argb(245, 18, 22, 32), ctypes.byref(fill_b)) == 0 and fill_b.value:
                gp.GdipFillPolygon(gfx, fill_b, pts_arr, 7, 0)
                gp.GdipDeleteBrush(fill_b)
            out_p = ctypes.c_void_p()
            if gp.GdipCreatePen1(_argb(255, 255, 255, 255), max(1.4, 1.6 * scale), 2, ctypes.byref(out_p)) == 0 and out_p.value:
                gp.GdipDrawPolygon(gfx, out_p, pts_arr, 7)
                gp.GdipDeletePen(out_p)

            # Floating frosted action label pill beside cursor
            label = self._action_label or "Agent 正在操作"
            fam = self._get_font_family()
            if fam.value:
                font = ctypes.c_void_p()
                fmt = ctypes.c_void_p()
                if gp.GdipCreateFont(fam, 11.5 * scale, 0, 2, ctypes.byref(font)) == 0 and font.value:
                    gp.GdipCreateStringFormat(0, 0, ctypes.byref(fmt))
                    gp.GdipSetStringFormatAlign(fmt, 1)  # Center
                    gp.GdipSetStringFormatLineAlign(fmt, 1)  # Middle
                    layout = _RectF(0.0, 0.0, 320.0 * scale, 40.0 * scale)
                    measured = _RectF()
                    c_fit = ctypes.c_int(0)
                    l_fit = ctypes.c_int(0)
                    gp.GdipMeasureString(
                        gfx, label, len(label), font, ctypes.byref(layout), fmt,
                        ctypes.byref(measured), ctypes.byref(c_fit), ctypes.byref(l_fit),
                    )
                    pill_w = max(84.0 * scale, measured.Width + 22.0 * scale)
                    pill_h = 26.0 * scale
                    px = cx + 16.0 * scale
                    py = cy + 12.0 * scale
                    if px + pill_w > float(w) - 14.0 * scale:
                        px = max(14.0 * scale, cx - pill_w - 10.0 * scale)
                    if py + pill_h > float(h) - 82.0 * scale:
                        py = max(14.0 * scale, cy - pill_h - 8.0 * scale)

                    p_path = self._api.make_rounded_path(px, py, pill_w, pill_h, pill_h / 2.0)
                    pb = ctypes.c_void_p()
                    if gp.GdipCreateSolidFill(_argb(242, 18, 24, 38), ctypes.byref(pb)) == 0 and pb.value:
                        gp.GdipFillPath(gfx, pb, p_path)
                        gp.GdipDeleteBrush(pb)
                    pp = ctypes.c_void_p()
                    if gp.GdipCreatePen1(_argb(155, 56, 189, 248), max(1.0, 1.1 * scale), 2, ctypes.byref(pp)) == 0 and pp.value:
                        gp.GdipDrawPath(gfx, pp, p_path)
                        gp.GdipDeletePen(pp)
                    gp.GdipDeletePath(p_path)

                    tb = ctypes.c_void_p()
                    if gp.GdipCreateSolidFill(_argb(255, 248, 250, 252), ctypes.byref(tb)) == 0 and tb.value:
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

        # Dark frosted translucent rounded capsule
        bg_path = self._api.make_rounded_path(1.0, 1.0, float(w) - 2.0, float(h) - 2.0, 16.0 * scale)
        bg_b = ctypes.c_void_p()
        if gp.GdipCreateSolidFill(_argb(246, 16, 20, 32), ctypes.byref(bg_b)) == 0 and bg_b.value:
            gp.GdipFillPath(gfx, bg_b, bg_path)
            gp.GdipDeleteBrush(bg_b)
        rim_col = _argb(120, 245, 158, 11) if is_paused else _argb(72, 148, 210, 255)
        bg_p = ctypes.c_void_p()
        if gp.GdipCreatePen1(rim_col, max(1.0, 1.2 * scale), 2, ctypes.byref(bg_p)) == 0 and bg_p.value:
            gp.GdipDrawPath(gfx, bg_p, bg_path)
            gp.GdipDeletePen(bg_p)
        gp.GdipDeletePath(bg_path)

        # Left subtle grip bars + glowing status indicator dot
        grip_b = ctypes.c_void_p()
        if gp.GdipCreateSolidFill(_argb(85, 180, 195, 215), ctypes.byref(grip_b)) == 0 and grip_b.value:
            gp.GdipFillRectangle(gfx, grip_b, 12.0 * scale, 18.0 * scale, 1.8 * scale, 16.0 * scale)
            gp.GdipFillRectangle(gfx, grip_b, 16.0 * scale, 18.0 * scale, 1.8 * scale, 16.0 * scale)
            gp.GdipDeleteBrush(grip_b)

        dot_col = _argb(255, 245, 158, 11) if is_paused else _argb(255, 56, 189, 248)
        halo_col = _argb(60, 245, 158, 11) if is_paused else _argb(75, 56, 189, 248)
        dot_x, dot_y = 26.0 * scale, (float(h) - 10.0 * scale) / 2.0
        hb = ctypes.c_void_p()
        if gp.GdipCreateSolidFill(halo_col, ctypes.byref(hb)) == 0 and hb.value:
            gp.GdipFillEllipse(gfx, hb, dot_x - 4.0 * scale, dot_y - 4.0 * scale, 18.0 * scale, 18.0 * scale)
            gp.GdipDeleteBrush(hb)
        db = ctypes.c_void_p()
        if gp.GdipCreateSolidFill(dot_col, ctypes.byref(db)) == 0 and db.value:
            gp.GdipFillEllipse(gfx, db, dot_x, dot_y, 10.0 * scale, 10.0 * scale)
            gp.GdipDeleteBrush(db)

        # Compute button rectangles on right
        btn_h = 30.0 * scale
        btn_y = (float(h) - btn_h) / 2.0
        abort_w = 78.0 * scale
        prim_w = (88.0 if is_paused else 62.0) * scale
        pad_r = 12.0 * scale
        gap = 8.0 * scale
        ax = float(w) - pad_r - abort_w
        px = ax - gap - prim_w
        self._primary_btn_local = (px, btn_y, prim_w, btn_h)
        self._abort_btn_local = (ax, btn_y, abort_w, btn_h)

        # Draw primary button ([接管] / [交回 Agent])
        p_path = self._api.make_rounded_path(px, btn_y, prim_w, btn_h, 9.0 * scale)
        if is_paused:
            p_bg = _argb(255, 36, 150, 255) if self._hover_btn == "primary" else _argb(242, 22, 132, 242)
        else:
            p_bg = _argb(70, 255, 255, 255) if self._hover_btn == "primary" else _argb(38, 255, 255, 255)
        pb = ctypes.c_void_p()
        if gp.GdipCreateSolidFill(p_bg, ctypes.byref(pb)) == 0 and pb.value:
            gp.GdipFillPath(gfx, pb, p_path)
            gp.GdipDeleteBrush(pb)
        gp.GdipDeletePath(p_path)

        # Draw abort button ([终止任务])
        a_path = self._api.make_rounded_path(ax, btn_y, abort_w, btn_h, 9.0 * scale)
        a_bg = _argb(115, 220, 56, 68) if self._hover_btn == "abort" else _argb(72, 196, 52, 62)
        ab = ctypes.c_void_p()
        if gp.GdipCreateSolidFill(a_bg, ctypes.byref(ab)) == 0 and ab.value:
            gp.GdipFillPath(gfx, ab, a_path)
            gp.GdipDeleteBrush(ab)
        gp.GdipDeletePath(a_path)

        # Draw typography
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

            text_x = 44.0 * scale
            text_w = max(80.0 * scale, px - text_x - 6.0 * scale)
            _draw_text("OONE Agent", _RectF(text_x, 6.0 * scale, text_w, 20.0 * scale), 12.5, True, _argb(255, 248, 250, 252), fmt_left)
            sub_txt = "已由您接管（等待交回）" if is_paused else "Agent 正在控制"
            _draw_text(sub_txt, _RectF(text_x, 26.0 * scale, text_w, 19.0 * scale), 10.5, False, dot_col, fmt_left)

            p_label = "交回 Agent" if is_paused else "接管"
            _draw_text(p_label, _RectF(px, btn_y, prim_w, btn_h), 11.5, True, _argb(255, 255, 255, 255), fmt_center)
            _draw_text("终止任务", _RectF(ax, btn_y, abort_w, btn_h), 11.5, False, _argb(255, 252, 165, 165), fmt_center)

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
        if self._control_status == "paused":
            self._store.set_control_status("running", reason="")
            self._control_status = "running"
            self._action_label = "Agent 正在恢复"
            self._last_resume_mono = time.monotonic()
        else:
            self._store.set_control_status("paused", reason="user_takeover_button")
            self._control_status = "paused"
            self._action_label = "已由您接管（暂停中）"
        self._redraw_glow()
        self._redraw_pill()

    def _handle_abort_button(self) -> None:
        self._store.set_control_status("aborted", reason="user_aborted_button")
        self._control_status = "aborted"
        self._request_exit()

    def _handle_user_clicked_browser(self) -> None:
        if self._control_status != "running":
            return
        if (time.monotonic() - self._last_resume_mono) < 0.4:
            return
        self._store.set_control_status("paused", reason="user_clicked_browser")
        self._control_status = "paused"
        self._action_label = "已由您接管（暂停中）"
        self._redraw_glow()
        self._redraw_pill()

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
            and self._target_visible
            and self._target_hwnd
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
            except Exception:
                continue
            if not isinstance(msg, dict) or not secrets.compare_digest(str(msg.get("token") or ""), self._token):
                continue
            kind = str(msg.get("type") or "")
            if kind == "ping":
                reply = {
                    "ok": True,
                    "state": {
                        "backend": "windows_win32",
                        "control_status": self._control_status,
                        "target_visible": self._target_visible,
                        "target_hwnd": self._target_hwnd,
                        "click_to_takeover": bool(self._mouse_hook),
                        "cursor_visible": self._cursor_visible,
                        "action_label": self._action_label,
                    },
                }
                with suppress(OSError):
                    self._udp_sock.sendto(json.dumps(reply, ensure_ascii=False).encode("utf-8"), sender)
            elif kind == "stop":
                self._request_exit()
                return False
            elif kind == "cursor":
                if "x" in msg and "y" in msg:
                    self._cursor_css_x = float(msg["x"])
                    self._cursor_css_y = float(msg["y"])
                    self._cursor_visible = True
                if msg.get("label"):
                    self._action_label = str(msg["label"])[:32]
                dirty = True
            elif kind == "action":
                if msg.get("label"):
                    self._action_label = str(msg["label"])[:32]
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
        pw = min(max(240, int(round(368.0 * scale))), max(240, fw - 24))
        ph = int(round(54.0 * scale))
        base_pl = fl + max(0, (fw - pw) // 2)
        base_pt = ft + max(12, fh - ph - int(round(18.0 * scale)))
        # Clamp user drag offset strictly inside the Chrome frame
        min_pl, max_pl = fl + 12, max(fl + 12, fl + fw - pw - 12)
        min_pt, max_pt = ft + 12, max(ft + 12, ft + fh - ph - 12)
        pl = max(min_pl, min(max_pl, base_pl + self._pill_offset_x))
        pt = max(min_pt, min(max_pt, base_pt + self._pill_offset_y))
        self._pill_offset_x = pl - base_pl
        self._pill_offset_y = pt - base_pt
        self._pill_rect_screen = (pl, pt, pw, ph)

        insert_after = self._find_insert_after_above_chrome(hwnd)
        self._api.user32.SetWindowPos(
            self._pill_hwnd, insert_after, pl, pt, pw, ph, _SWP_NOACTIVATE | _SWP_SHOWWINDOW
        )
        if update_glow:
            self._api.user32.SetWindowPos(
                self._glow_hwnd, self._pill_hwnd, fl, ft, fw, fh, _SWP_NOACTIVATE | _SWP_SHOWWINDOW
            )
            if geom_changed or udp_dirty or (self._tick_count % 2 == 0):
                self._redraw_glow()
            if geom_changed or udp_dirty:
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

        chrome_hwnd = self._find_target_chrome_hwnd()
        visible = False
        geom = None
        if chrome_hwnd and self._api.user32.IsWindow(chrome_hwnd):
            if self._api.user32.IsWindowVisible(chrome_hwnd) and not self._api.user32.IsIconic(chrome_hwnd):
                geom = self._read_chrome_geometry(chrome_hwnd)
                visible = geom is not None

        if visible and geom is not None:
            self._missing_ticks = 0
            was_visible = self._target_visible
            frame_rect, client_rect = geom
            geom_changed = (frame_rect != self._frame_rect) or (client_rect != self._client_rect) or (not was_visible)
            self._frame_rect = frame_rect
            self._client_rect = client_rect
            self._target_visible = True

            fl, ft, fw, fh = frame_rect
            self._position_pill_for_frame(chrome_hwnd=chrome_hwnd, update_glow=True, geom_changed=geom_changed, udp_dirty=udp_dirty)
            # Lightweight foreground-only double-Esc emergency stop (no global keyboard hook).
            if self._control_status == "running":
                fg_hwnd = int(self._api.user32.GetForegroundWindow() or 0)
                if fg_hwnd == chrome_hwnd and (time.monotonic() - self._last_resume_mono) >= 0.4:
                    esc_down = bool(self._api.user32.GetAsyncKeyState(_VK_ESCAPE) & 0x8000)
                    if self._esc_detector.feed(esc_down, time.monotonic()):
                        self._control_status = "paused"
                        self._action_label = "已由您接管（双击 Esc 暂停）"
                        self._store.set_control_status("paused", reason="user_double_esc")
                        self._redraw_glow()
                        self._redraw_pill()
                else:
                    self._esc_detector.reset()
            else:
                self._esc_detector.reset()
        else:
            self._esc_detector.reset()
            if self._target_visible:
                self._target_visible = False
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
