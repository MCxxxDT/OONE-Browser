"""Linux platform adapter: /proc profile scan, UDS transport, and X11/Wayland graceful fallbacks."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
import os
from pathlib import Path
import shutil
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


def _scan_proc_cmdlines() -> list[tuple[int, str]]:
    proc_root = Path("/proc")
    results: list[tuple[int, str]] = []
    if proc_root.is_dir():
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            with suppress(OSError):
                raw = (entry / "cmdline").read_bytes()
                if not raw:
                    continue
                cmd = " ".join(part.decode("utf-8", errors="ignore") for part in raw.split(b"\x00") if part)
                if cmd:
                    results.append((int(entry.name), cmd))
        return results
    try:
        out = subprocess.check_output(
            ["ps", "-ax", "-o", "pid=,command="],
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=3,
        )
    except Exception:
        return []
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            results.append((int(parts[0]), parts[1]))
    return results


class LinuxPlatformAdapter:
    """Linux PlatformAdapter supporting X11, Wayland, and headless servers cleanly."""

    def __init__(
        self,
        *,
        listening_pids_fn: Callable[[int], set[int]] | None = None,
        proc_scan_fn: Callable[[], list[tuple[int, str]]] | None = None,
    ) -> None:
        self._listening_pids_fn = listening_pids_fn
        self._proc_scan_fn = proc_scan_fn or _scan_proc_cmdlines

    @property
    def os_name(self) -> Literal["windows", "macos", "linux"]:
        return "linux"

    def default_daemon_transport(self) -> DaemonTransportKind:
        return "uds"

    def no_window_creationflags(self) -> int:
        return 0

    def _resolve_pids(self, port: int, pids: set[int] | None) -> set[int]:
        if pids is not None:
            return set(pids)
        if self._listening_pids_fn is not None:
            return set(self._listening_pids_fn(port))
        from ..core.window_host import listening_pids_on_port

        return listening_pids_on_port(port)

    def find_profile_browser_processes(self, profile_dir: Path) -> list[ProfileProcessInfo]:
        matches: list[ProfileProcessInfo] = []
        for pid, cmd in self._proc_scan_fn():
            if not cmdline_matches_profile_dir(cmd, profile_dir, case_insensitive=False):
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

    def _x11_window_ids_for_pids(self, pids: set[int]) -> list[str]:
        if not os.environ.get("DISPLAY") or not shutil.which("wmctrl"):
            return []
        try:
            out = subprocess.check_output(
                ["wmctrl", "-lp"],
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=2,
            )
        except Exception:
            return []
        wids: list[str] = []
        for line in out.splitlines():
            parts = line.split(None, 4)
            if len(parts) >= 3 and parts[2].isdigit() and int(parts[2]) in pids:
                wids.append(parts[0])
        return wids

    def query_window_visibility(
        self,
        port: int,
        *,
        pids: set[int] | None = None,
    ) -> WindowVisibilityState:
        # Defer to CDP Browser.getWindowBounds fallback on Wayland / headless / missing X11 tools.
        resolved = self._resolve_pids(port, pids)
        if not resolved:
            return "unknown"
        wids = self._x11_window_ids_for_pids(resolved)
        if not wids:
            return "unknown"
        if shutil.which("xdotool"):
            with suppress(Exception):
                active = subprocess.check_output(
                    ["xdotool", "getactivewindow"],
                    text=True,
                    timeout=1.5,
                ).strip()
                if active.isdigit() and any(int(w, 16) == int(active) for w in wids):
                    return "visible_foreground"
        return "visible_unfocused"

    def count_visible_browser_windows(
        self,
        port: int,
        *,
        pids: set[int] | None = None,
    ) -> int:
        resolved = self._resolve_pids(port, pids)
        if not resolved:
            return 0
        return len(self._x11_window_ids_for_pids(resolved))

    def bring_to_front(
        self,
        port: int,
        *,
        pids: set[int] | None = None,
    ) -> tuple[bool, list[int]]:
        resolved = self._resolve_pids(port, pids)
        wids = self._x11_window_ids_for_pids(resolved)
        if not wids or not shutil.which("wmctrl"):
            return False, []
        activated: list[int] = []
        for wid in wids:
            with suppress(Exception):
                cp = subprocess.run(
                    ["wmctrl", "-i", "-a", wid],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=2,
                    check=False,
                )
                if cp.returncode == 0:
                    activated.append(int(wid, 16))
        return bool(activated), activated

    def unminimize_no_activate(
        self,
        port: int,
        *,
        pids: set[int] | None = None,
    ) -> bool:
        _ = (port, pids)
        return False
