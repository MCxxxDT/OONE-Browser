"""Strongly-typed 64-bit safe Win32 + GDI+ ctypes bindings for the Windows native overlay."""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import sys
from typing import Any

if sys.platform == "win32":
    from ctypes import wintypes
else:  # pragma: no cover - non-Windows import safety
    wintypes = None  # type: ignore[assignment]

# Win32 window, hook, message, and rendering constants
WS_POPUP = 0x80000000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011
VK_ESCAPE = 0x1B

SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001

GW_HWNDPREV = 3
GA_ROOT = 2
DWMWA_EXTENDED_FRAME_BOUNDS = 9
ULW_ALPHA = 0x00000002
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01
PIXEL_FORMAT_32BPP_PARGB = 0x000E200B

WM_DESTROY = 0x0002
WM_TIMER = 0x0113
WM_MOUSEACTIVATE = 0x0021
MA_NOACTIVATE = 3
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_MOUSELEAVE = 0x02A3
WM_NCHITTEST = 0x0084
WM_APP_CLICK_PAUSE = 0x8001
SMTO_ABORTIFHUNG = 0x0002
NON_CLIENT_TAKEOVER_IGNORE_CODES: frozenset[int] = frozenset(
    {-2, -1, 0, 2, 3, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 20, 21}
)

WH_MOUSE_LL = 14
WIN32_HELPER_FLAGS = 0x08000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
WIN32_BREAKAWAY = 0x01000000

LRESULT = ctypes.c_ssize_t

if sys.platform == "win32" and hasattr(ctypes, "WINFUNCTYPE") and wintypes is not None:
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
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

    class BITMAPINFOHEADER(ctypes.Structure):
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

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]

    class BLENDFUNCTION(ctypes.Structure):
        _fields_ = [
            ("BlendOp", ctypes.c_byte),
            ("BlendFlags", ctypes.c_byte),
            ("SourceConstantAlpha", ctypes.c_byte),
            ("AlphaFormat", ctypes.c_byte),
        ]

    class GdiplusStartupInput(ctypes.Structure):
        _fields_ = [
            ("GdiplusVersion", wintypes.UINT),
            ("DebugEventCallback", ctypes.c_void_p),
            ("SuppressBackgroundThread", wintypes.BOOL),
            ("SuppressExternalCodecs", wintypes.BOOL),
        ]

    class RectF(ctypes.Structure):
        _fields_ = [
            ("X", ctypes.c_float),
            ("Y", ctypes.c_float),
            ("Width", ctypes.c_float),
            ("Height", ctypes.c_float),
        ]

    class PointF(ctypes.Structure):
        _fields_ = [("X", ctypes.c_float), ("Y", ctypes.c_float)]

    class MSLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("pt", wintypes.POINT),
            ("mouseData", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]
else:  # pragma: no cover - non-Windows import safety
    WNDPROC = None
    HOOKPROC = None
    WNDENUMPROC = None
    WNDCLASSEXW = None  # type: ignore[assignment,misc]
    BITMAPINFOHEADER = None  # type: ignore[assignment,misc]
    BITMAPINFO = None  # type: ignore[assignment,misc]
    BLENDFUNCTION = None  # type: ignore[assignment,misc]
    GdiplusStartupInput = None  # type: ignore[assignment,misc]
    RectF = None  # type: ignore[assignment,misc]
    PointF = None  # type: ignore[assignment,misc]
    MSLLHOOKSTRUCT = None  # type: ignore[assignment,misc]


def argb(a: int, r: int, g: int, b: int) -> int:
    return ((a & 0xFF) << 24) | ((r & 0xFF) << 16) | ((g & 0xFF) << 8) | (b & 0xFF)


def is_pid_alive_win32(pid: int) -> bool:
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


def get_pid_start_time_win32(pid: int) -> int | None:
    """Return a live Windows process's 64-bit FILETIME creation timestamp via GetProcessTimes (O(1))."""
    if pid <= 0 or os.name != "nt" or wintypes is None:
        return None
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    h = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        code = wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(h, ctypes.byref(code)) or int(code.value) != 259:
            return None
        ct = wintypes.FILETIME()
        et = wintypes.FILETIME()
        kt = wintypes.FILETIME()
        ut = wintypes.FILETIME()
        if not kernel32.GetProcessTimes(h, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
            return None
        val = (int(ct.dwHighDateTime) << 32) | int(ct.dwLowDateTime)
        return val if val > 0 else None
    finally:
        kernel32.CloseHandle(h)


class Win32GdiPlusApi:
    """Strongly-typed 64-bit safe ctypes bindings for Win32 + GDI+ layered rendering."""

    def __init__(self) -> None:
        self.user32 = ctypes.windll.user32
        self.gdi32 = ctypes.windll.gdi32
        self.kernel32 = ctypes.windll.kernel32
        self.dwmapi = ctypes.windll.dwmapi
        self.gdiplus = ctypes.windll.gdiplus
        self._logo_image: ctypes.c_void_p | None = None
        self._bind_user32_and_gdi32()
        self._bind_gdiplus()

    def _bind_user32_and_gdi32(self) -> None:
        u = self.user32
        g = self.gdi32

        u.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u.DefWindowProcW.restype = LRESULT
        u.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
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
        u.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u.GetClassNameW.restype = ctypes.c_int
        u.EnumChildWindows.argtypes = [wintypes.HWND, WNDENUMPROC, wintypes.LPARAM]
        u.EnumChildWindows.restype = wintypes.BOOL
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
            wintypes.COLORREF, ctypes.POINTER(BLENDFUNCTION), wintypes.DWORD,
        ]
        u.UpdateLayeredWindow.restype = wintypes.BOOL
        u.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
        u.SetTimer.restype = ctypes.c_size_t
        u.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
        u.KillTimer.restype = wintypes.BOOL
        u.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u.PostMessageW.restype = wintypes.BOOL
        u.SendMessageTimeoutW.argtypes = [
            wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
            wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t),
        ]
        u.SendMessageTimeoutW.restype = LRESULT
        u.PostQuitMessage.argtypes = [ctypes.c_int]
        u.PostQuitMessage.restype = None
        u.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        u.GetMessageW.restype = wintypes.BOOL
        u.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        u.TranslateMessage.restype = wintypes.BOOL
        u.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        u.DispatchMessageW.restype = LRESULT
        u.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
        u.LoadCursorW.restype = wintypes.HANDLE
        u.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
        u.SetWindowsHookExW.restype = wintypes.HANDLE
        u.UnhookWindowsHookEx.argtypes = [wintypes.HANDLE]
        u.UnhookWindowsHookEx.restype = wintypes.BOOL
        u.CallNextHookEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
        u.CallNextHookEx.restype = LRESULT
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
            wintypes.HDC, ctypes.POINTER(BITMAPINFO), wintypes.UINT,
            ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
        ]
        g.CreateDIBSection.restype = wintypes.HBITMAP
        g.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        g.SelectObject.restype = wintypes.HGDIOBJ
        g.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        g.DeleteObject.restype = wintypes.BOOL

    def _bind_gdiplus(self) -> None:
        gp = self.gdiplus
        gp.GdiplusStartup.argtypes = [ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(GdiplusStartupInput), ctypes.c_void_p]
        gp.GdiplusStartup.restype = ctypes.c_int
        gp.GdiplusShutdown.argtypes = [ctypes.c_size_t]
        gp.GdiplusShutdown.restype = None
        gp.GdipCreateFromHDC.argtypes = [wintypes.HDC, ctypes.POINTER(ctypes.c_void_p)]
        gp.GdipCreateFromHDC.restype = ctypes.c_int
        gp.GdipCreateBitmapFromScan0.argtypes = [
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        ]
        gp.GdipCreateBitmapFromScan0.restype = ctypes.c_int
        gp.GdipGetImageGraphicsContext.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        gp.GdipGetImageGraphicsContext.restype = ctypes.c_int
        gp.GdipDeleteGraphics.argtypes = [ctypes.c_void_p]
        gp.GdipDeleteGraphics.restype = ctypes.c_int
        gp.GdipGraphicsClear.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        gp.GdipGraphicsClear.restype = ctypes.c_int
        gp.GdipSetSmoothingMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
        gp.GdipSetSmoothingMode.restype = ctypes.c_int
        gp.GdipSetPixelOffsetMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
        gp.GdipSetPixelOffsetMode.restype = ctypes.c_int
        gp.GdipSetCompositingQuality.argtypes = [ctypes.c_void_p, ctypes.c_int]
        gp.GdipSetCompositingQuality.restype = ctypes.c_int
        gp.GdipSetInterpolationMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
        gp.GdipSetInterpolationMode.restype = ctypes.c_int
        gp.GdipLoadImageFromFile.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
        gp.GdipLoadImageFromFile.restype = ctypes.c_int
        gp.GdipDisposeImage.argtypes = [ctypes.c_void_p]
        gp.GdipDisposeImage.restype = ctypes.c_int
        gp.GdipDrawImageRect.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float,
        ]
        gp.GdipDrawImageRect.restype = ctypes.c_int
        gp.GdipSetTextRenderingHint.argtypes = [ctypes.c_void_p, ctypes.c_int]
        gp.GdipSetTextRenderingHint.restype = ctypes.c_int
        gp.GdipSetClipPath.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
        gp.GdipSetClipPath.restype = ctypes.c_int
        gp.GdipResetClip.argtypes = [ctypes.c_void_p]
        gp.GdipResetClip.restype = ctypes.c_int
        gp.GdipCreateSolidFill.argtypes = [wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
        gp.GdipCreateSolidFill.restype = ctypes.c_int
        gp.GdipCreateLineBrushFromRect.argtypes = [
            ctypes.POINTER(RectF), wintypes.DWORD, wintypes.DWORD, ctypes.c_int, ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        gp.GdipCreateLineBrushFromRect.restype = ctypes.c_int
        gp.GdipCreateLineBrushFromRectWithAngle.argtypes = [
            ctypes.POINTER(RectF), wintypes.DWORD, wintypes.DWORD, ctypes.c_float, wintypes.BOOL,
            ctypes.c_int, ctypes.POINTER(ctypes.c_void_p),
        ]
        gp.GdipCreateLineBrushFromRectWithAngle.restype = ctypes.c_int
        gp.GdipCreatePathGradientFromPath.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        gp.GdipCreatePathGradientFromPath.restype = ctypes.c_int
        gp.GdipSetPathGradientCenterColor.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        gp.GdipSetPathGradientCenterColor.restype = ctypes.c_int
        gp.GdipSetPathGradientSurroundColorsWithCount.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(ctypes.c_int),
        ]
        gp.GdipSetPathGradientSurroundColorsWithCount.restype = ctypes.c_int
        gp.GdipAddPathEllipse.argtypes = [
            ctypes.c_void_p, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float,
        ]
        gp.GdipAddPathEllipse.restype = ctypes.c_int
        gp.GdipAddPathLine.argtypes = [
            ctypes.c_void_p, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float,
        ]
        gp.GdipAddPathLine.restype = ctypes.c_int
        gp.GdipAddPathBezier.argtypes = [
            ctypes.c_void_p,
            ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float,
            ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float,
        ]
        gp.GdipAddPathBezier.restype = ctypes.c_int
        gp.GdipDeleteBrush.argtypes = [ctypes.c_void_p]
        gp.GdipDeleteBrush.restype = ctypes.c_int
        gp.GdipCreatePen1.argtypes = [wintypes.DWORD, ctypes.c_float, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
        gp.GdipCreatePen1.restype = ctypes.c_int
        gp.GdipCreatePen2.argtypes = [ctypes.c_void_p, ctypes.c_float, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
        gp.GdipCreatePen2.restype = ctypes.c_int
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
            ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(PointF), ctypes.c_int, ctypes.c_int,
        ]
        gp.GdipFillPolygon.restype = ctypes.c_int
        gp.GdipDrawPolygon.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(PointF), ctypes.c_int,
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
            ctypes.POINTER(RectF), ctypes.c_void_p, ctypes.c_void_p,
        ]
        gp.GdipDrawString.restype = ctypes.c_int
        gp.GdipMeasureString.argtypes = [
            ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_int, ctypes.c_void_p,
            ctypes.POINTER(RectF), ctypes.c_void_p, ctypes.POINTER(RectF),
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

    def get_font_family(self) -> ctypes.c_void_p:
        gp = self.gdiplus
        for fname in ("Microsoft YaHei UI", "Segoe UI", "Arial"):
            fam = ctypes.c_void_p()
            if gp.GdipCreateFontFamilyFromName(fname, None, ctypes.byref(fam)) == 0 and fam.value:
                return fam
        return ctypes.c_void_p()

    def get_oone_logo_image(self) -> ctypes.c_void_p | None:
        """Lazily load and cache the bundled transparent white Gothic OONE logo PNG."""
        if self._logo_image is not None:
            return self._logo_image if self._logo_image.value else None
        asset = Path(__file__).resolve().parent / "assets" / "oone_logo_white.png"
        holder = ctypes.c_void_p()
        if asset.is_file() and self.gdiplus.GdipLoadImageFromFile(str(asset), ctypes.byref(holder)) == 0 and holder.value:
            self._logo_image = holder
            return holder
        self._logo_image = ctypes.c_void_p(0)
        return None

    def dispose_cached_images(self) -> None:
        if self._logo_image is not None and self._logo_image.value:
            self.gdiplus.GdipDisposeImage(self._logo_image)
        self._logo_image = None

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
        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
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
        pargb_bmp = ctypes.c_void_p()
        gfx = ctypes.c_void_p()
        try:
            # Wrap DIB bits as true PixelFormat32bppPARGB so UpdateLayeredWindow gets exact premultiplied alpha
            # with zero RGB>Alpha overflow, and use CompositingQualityDefault (0) to avoid gamma-2.2 washout.
            created = (
                bool(bits_ptr.value)
                and self.gdiplus.GdipCreateBitmapFromScan0(
                    int(w), int(h), int(w) * 4, PIXEL_FORMAT_32BPP_PARGB, bits_ptr.value, ctypes.byref(pargb_bmp)
                ) == 0
                and bool(pargb_bmp.value)
                and self.gdiplus.GdipGetImageGraphicsContext(pargb_bmp, ctypes.byref(gfx)) == 0
                and bool(gfx.value)
            )
            if not created:
                created = self.gdiplus.GdipCreateFromHDC(mem_dc, ctypes.byref(gfx)) == 0 and bool(gfx.value)
            if created:
                self.gdiplus.GdipSetSmoothingMode(gfx, 4)  # SmoothingModeAntiAlias
                self.gdiplus.GdipSetPixelOffsetMode(gfx, 4)  # PixelOffsetModeHighQuality
                self.gdiplus.GdipSetCompositingQuality(gfx, 0)  # CompositingQualityDefault (true sRGB alpha)
                self.gdiplus.GdipSetInterpolationMode(gfx, 7)  # InterpolationModeHighQualityBicubic
                self.gdiplus.GdipSetTextRenderingHint(gfx, 4)  # AntiAliasGridFit
                self.gdiplus.GdipGraphicsClear(gfx, 0x00000000)
                draw_fn(gfx, w, h)
                self.gdiplus.GdipDeleteGraphics(gfx)
                gfx = ctypes.c_void_p()
            if pargb_bmp.value:
                self.gdiplus.GdipDisposeImage(pargb_bmp)
                pargb_bmp = ctypes.c_void_p()

            pt_dst = wintypes.POINT(int(x), int(y))
            sz = wintypes.SIZE(int(w), int(h))
            pt_src = wintypes.POINT(0, 0)
            blend = BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
            self.user32.UpdateLayeredWindow(
                hwnd,
                screen_dc,
                ctypes.byref(pt_dst),
                ctypes.byref(sz),
                mem_dc,
                ctypes.byref(pt_src),
                0,
                ctypes.byref(blend),
                ULW_ALPHA,
            )
        finally:
            if gfx.value:
                self.gdiplus.GdipDeleteGraphics(gfx)
            if pargb_bmp.value:
                self.gdiplus.GdipDisposeImage(pargb_bmp)
            self.gdi32.SelectObject(mem_dc, old_bmp)
            self.gdi32.DeleteObject(hbmp)
            self.gdi32.DeleteDC(mem_dc)
            self.user32.ReleaseDC(0, screen_dc)
