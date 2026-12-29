"""Windows platform adapter: Win32 filtered window management, profile scan, and loopback IPC."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
import json
import os
from pathlib import Path
import subprocess
from typing import Literal

from ..models import WindowVisibilityState
from .base import (
    DaemonTransportKind,
    ProfileProcessInfo,
    cmdline_matches_profile_dir,
    extract_cdp_port_from_cmdline,
    extract_user_data_dir_from_cmdline,
)
from .ports import resolve_port_pids

_BROWSER_TITLE_TOKENS = ("chrome", "edge", "brave", "chromium", "arc")
_CRASH_BUBBLE_TITLES = frozenset(
    {
        "restore pages?",
        "要恢复页面吗？",
        "要恢复页面吗?",
        "重新打开页面？",
    }
)
_GW_OWNER = 4
_HWND_BOTTOM = 1
_SW_SHOWNOACTIVATE = 4
_SW_RESTORE = 9
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOACTIVATE = 0x0010


def _is_primary_browser_hwnd(user32: object, hwnd: int) -> bool:
    """Accept only main top-level unowned Chromium browser frames (exclude bubbles/tooltips)."""
    import ctypes
    from ctypes import wintypes

    # Owned windows (GW_OWNER != 0) are popups, crash-restore bubbles, or tooltips.
    if int(user32.GetWindow(hwnd, _GW_OWNER) or 0) != 0:  # type: ignore[attr-defined]
        return False

    cls_buff = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, cls_buff, 256)  # type: ignore[attr-defined]
    cls_name = cls_buff.value

    length = int(user32.GetWindowTextLengthW(hwnd) or 0)  # type: ignore[attr-defined]
    title_buff = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, title_buff, length + 1)  # type: ignore[attr-defined]
    title = title_buff.value.strip()
    title_low = title.lower()

    if title_low in _CRASH_BUBBLE_TITLES:
        return False

    is_visible = bool(user32.IsWindowVisible(hwnd))  # type: ignore[attr-defined]
    is_iconic = bool(user32.IsIconic(hwnd))  # type: ignore[attr-defined]
    if not is_visible and not is_iconic:
        return False

    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))  # type: ignore[attr-defined]
    width = rect.right - rect.left
    height = rect.bottom - rect.top
    # Non-minimized tiny titleless windows (e.g. 286x23 hover status bars) are transient widgets.
    if not is_iconic and (width < 200 or height < 120):
        return False

    if cls_name == "Chrome_WidgetWin_1":
        # Require a non-empty window title for normal visible frames to skip unnamed widgets.
        return bool(title) or is_iconic
    return any(tok in title_low for tok in _BROWSER_TITLE_TOKENS)


def enum_win32_primary_browser_hwnds(
    pids: set[int],
) -> tuple[bool, list[int]]:
    """Enumerate primary visible/minimized Chromium browser HWNDs belonging to `pids`."""
    if os.name != "nt":
        return False, []
    if not pids:
        return True, []

    user32 = None
    hdesk = None
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        hdesk = user32.OpenDesktopW("Default", 0, False, 0x0040)
        hwnds: list[int] = []
        wndenumproc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _enum_cb(hwnd: int, _lparam: int) -> bool:
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in pids and _is_primary_browser_hwnd(user32, hwnd):
                hwnds.append(hwnd)
            return True

        cb_ref = wndenumproc(_enum_cb)
        if hdesk:
            user32.EnumDesktopWindows(hdesk, cb_ref, 0)
        else:
            user32.EnumWindows(cb_ref, 0)
        return True, hwnds
    except (OSError, AttributeError, ValueError, TypeError):
        return False, []
    finally:
        if user32 is not None and hdesk:
            with suppress(Exception):
                user32.CloseDesktop(hdesk)


def _query_windows_chromium_processes_sync() -> list[dict[str, object]]:
    if os.name != "nt":
        return []
    ps_cmd = (
        "Get-CimInstance Win32_Process "
        "-Filter \"Name='chrome.exe' OR Name='msedge.exe' OR Name='brave.exe' OR Name='chromium.exe'\" "
        "| Select-Object ProcessId,CommandLine | ConvertTo-Json -Depth 2 -Compress"
    )
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=4,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return []
    if not out:
        return []
    try:
        parsed = json.loads(out)
    except (json.JSONDecodeError, ValueError):
        return []
    if isinstance(parsed, dict):
        return [parsed]
    return [item for item in parsed if isinstance(item, dict)] if isinstance(parsed, list) else []


class WindowsPlatformAdapter:
    """Windows implementation of PlatformAdapter."""

    def __init__(
        self,
        *,
        listening_pids_fn: Callable[[int], set[int]] | None = None,
        process_list_fn: Callable[[], list[dict[str, object]]] | None = None,
    ) -> None:
        self._listening_pids_fn = listening_pids_fn
        self._process_list_fn = process_list_fn or _query_windows_chromium_processes_sync

    @property
    def os_name(self) -> Literal["windows", "macos", "linux"]:
        return "windows"

    def default_daemon_transport(self) -> DaemonTransportKind:
        return "tcp"

    def no_window_creationflags(self) -> int:
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def _resolve_pids(self, port: int, pids: set[int] | None) -> set[int]:
        return resolve_port_pids(port, pids, self._listening_pids_fn)

    def find_profile_browser_processes(self, profile_dir: Path) -> list[ProfileProcessInfo]:
        # Skip cold PowerShell/WMI process scan when the profile dir has never been initialized on disk.
        if self._process_list_fn is _query_windows_chromium_processes_sync:
            if not profile_dir.exists():
                return []
            has_markers = any(
                (profile_dir / name).exists()
                for name in ("SingletonLock", "Lockfile", "Local State", "Default")
            )
            if not has_markers:
                return []
        matches: list[ProfileProcessInfo] = []
        for proc in self._process_list_fn():
            cmd = str(proc.get("CommandLine") or "")
            if not cmd or not cmdline_matches_profile_dir(cmd, profile_dir, case_insensitive=True):
                continue
            try:
                pid = int(proc.get("ProcessId") or 0)
            except (TypeError, ValueError):
                continue
            if pid <= 0:
                continue
            matches.append(
                ProfileProcessInfo(
                    pid=pid,
                    cdp_port=extract_cdp_port_from_cmdline(cmd),
                    user_data_dir=extract_user_data_dir_from_cmdline(cmd) or str(profile_dir),
                    command_line=cmd,
                )
            )
        return matches

    def query_window_visibility(
        self,
        port: int,
        *,
        pids: set[int] | None = None,
    ) -> WindowVisibilityState:
        if os.name != "nt":
            return "unknown"
        resolved_pids = self._resolve_pids(port, pids)
        if not resolved_pids:
            return "unknown"
        probe_ok, target_hwnds = enum_win32_primary_browser_hwnds(resolved_pids)
        if not probe_ok:
            return "unknown"
        if not target_hwnds:
            return "hidden"
        try:
            import ctypes

            user32 = ctypes.windll.user32
            visible_hwnds = [h for h in target_hwnds if bool(user32.IsWindowVisible(h))]
            if not visible_hwnds:
                return "hidden"
            if all(bool(user32.IsIconic(h)) for h in visible_hwnds):
                return "minimized"
            fg_hwnd = int(user32.GetForegroundWindow() or 0)
            if fg_hwnd and fg_hwnd in visible_hwnds:
                return "visible_foreground"
            return "visible_unfocused"
        except (OSError, AttributeError, ValueError, TypeError):
            return "unknown"

    def count_visible_browser_windows(
        self,
        port: int,
        *,
        pids: set[int] | None = None,
    ) -> int:
        if os.name != "nt":
            return 0
        resolved_pids = self._resolve_pids(port, pids)
        if not resolved_pids:
            return 0
        probe_ok, target_hwnds = enum_win32_primary_browser_hwnds(resolved_pids)
        return len(target_hwnds) if probe_ok else 0

    def bring_to_front(
        self,
        port: int,
        *,
        pids: set[int] | None = None,
    ) -> tuple[bool, list[int]]:
        """Restore primary browser frames cleanly (SW_RESTORE before offscreen check) and focus."""
        if os.name != "nt":
            return False, []
        resolved_pids = self._resolve_pids(port, pids)
        if not resolved_pids:
            return False, []
        probe_ok, target_hwnds = enum_win32_primary_browser_hwnds(resolved_pids)
        if not probe_ok or not target_hwnds:
            return False, []
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            vx = int(user32.GetSystemMetrics(76) or 0)
            vy = int(user32.GetSystemMetrics(77) or 0)
            vw = int(user32.GetSystemMetrics(78) or 0)
            vh = int(user32.GetSystemMetrics(79) or 0)
            restored: list[int] = []
            for hwnd in target_hwnds:
                if bool(user32.IsIconic(hwnd)):
                    user32.ShowWindow(hwnd, _SW_RESTORE)
                rect = wintypes.RECT()
                user32.GetWindowRect(hwnd, ctypes.byref(rect))
                width = rect.right - rect.left
                height = rect.bottom - rect.top
                if width <= 0 or height <= 0:
                    continue
                # Only reposition if STILL genuinely outside the multi-monitor virtual desktop after SW_RESTORE.
                if vw > 0 and vh > 0:
                    offscreen = (
                        rect.right <= vx + 40
                        or rect.left >= vx + vw - 40
                        or rect.bottom <= vy + 40
                        or rect.top >= vy + vh - 40
                    )
                else:
                    offscreen = rect.left < -500 or rect.top < -500
                if offscreen:
                    user32.SetWindowPos(hwnd, 0, 100, 80, 1280, 860, 0x0040)
                with suppress(Exception):
                    user32.SetForegroundWindow(hwnd)
                restored.append(hwnd)
            return bool(restored), restored
        except (OSError, AttributeError, ValueError, TypeError):
            return False, []

    def unminimize_no_activate(
        self,
        port: int,
        *,
        pids: set[int] | None = None,
    ) -> bool:
        """Restore minimized browser windows without stealing foreground focus from the user."""
        if os.name != "nt":
            return False
        resolved_pids = self._resolve_pids(port, pids)
        if not resolved_pids:
            return False
        probe_ok, target_hwnds = enum_win32_primary_browser_hwnds(resolved_pids)
        if not probe_ok or not target_hwnds:
            return False
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            user32_local = ctypes.WinDLL("user32", use_last_error=True)
            user32_local.SetWindowPos.argtypes = [
                wintypes.HWND,
                wintypes.HWND,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint,
            ]
            user32_local.SetWindowPos.restype = wintypes.BOOL
            changed = False
            for hwnd in target_hwnds:
                if bool(user32.IsIconic(hwnd)):
                    user32.ShowWindow(hwnd, _SW_SHOWNOACTIVATE)
                    with suppress(Exception):
                        user32_local.SetWindowPos(
                            wintypes.HWND(hwnd),
                            wintypes.HWND(_HWND_BOTTOM),
                            0,
                            0,
                            0,
                            0,
                            _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE,
                        )
                    changed = True
            return changed
        except (OSError, AttributeError, ValueError, TypeError):
            return False
