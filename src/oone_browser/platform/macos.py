"""First-class macOS platform adapter: ps profile scan, AppleScript/AppKit window ops, and UDS."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import subprocess
import sys
from typing import Literal

from ..models import WindowVisibilityState
from .base import (
    DaemonTransportKind,
    ProfileProcessInfo,
    cmdline_matches_profile_dir,
    extract_cdp_port_from_cmdline,
    extract_user_data_dir_from_cmdline,
)


def _run_cmd_text(argv: list[str], *, timeout: float = 3.0) -> tuple[int, str]:
    try:
        cp = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=timeout,
            check=False,
        )
        return int(cp.returncode), (cp.stdout or "").strip()
    except Exception:
        return -1, ""


class MacOSPlatformAdapter:
    """First-class macOS (`darwin`) PlatformAdapter using native POSIX `ps`, UDS, and AppKit/osascript."""

    def __init__(
        self,
        *,
        listening_pids_fn: Callable[[int], set[int]] | None = None,
        run_cmd_fn: Callable[[list[str]], tuple[int, str]] | None = None,
    ) -> None:
        self._listening_pids_fn = listening_pids_fn
        self._run_cmd_fn = run_cmd_fn or (lambda argv: _run_cmd_text(argv))

    @property
    def os_name(self) -> Literal["windows", "macos", "linux"]:
        return "macos"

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
        rc, out = self._run_cmd_fn(["ps", "-ax", "-o", "pid=,command="])
        if rc != 0 or not out:
            return []
        matches: list[ProfileProcessInfo] = []
        for line in out.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            parts = stripped.split(None, 1)
            if len(parts) != 2 or not parts[0].isdigit():
                continue
            pid = int(parts[0])
            cmd = parts[1]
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

    def _inspect_osascript_state(self, pid: int) -> tuple[str, int]:
        """Return `(visibility_state, window_count)` via System Events; gracefully degrades on TCC denial."""
        if sys.platform != "darwin" and self._run_cmd_fn is _run_cmd_text:
            return "unknown", 0
        script = (
            'tell application "System Events"\n'
            f'  set matches to (every application process whose unix id is {int(pid)})\n'
            '  if (count of matches) is 0 then return "missing|0"\n'
            '  set p to item 1 of matches\n'
            '  set isFront to frontmost of p\n'
            '  set isVis to visible of p\n'
            '  set wCount to 0\n'
            '  try\n'
            '    set wCount to count of windows of p\n'
            '  end try\n'
            '  if isVis is false then return "hidden|" & wCount\n'
            '  if isFront is true then return "visible_foreground|" & wCount\n'
            '  return "visible_unfocused|" & wCount\n'
            'end tell'
        )
        rc, out = self._run_cmd_fn(["osascript", "-e", script])
        if rc != 0 or "|" not in out:
            return "unknown", 0
        state_str, _, count_str = out.partition("|")
        try:
            win_count = max(0, int(count_str.strip()))
        except ValueError:
            win_count = 0
        clean = state_str.strip()
        if clean in {"visible_foreground", "visible_unfocused", "minimized", "hidden"}:
            return clean, win_count
        return "unknown", win_count

    def query_window_visibility(
        self,
        port: int,
        *,
        pids: set[int] | None = None,
    ) -> WindowVisibilityState:
        resolved = sorted(self._resolve_pids(port, pids))
        if not resolved:
            return "unknown"
        state, _count = self._inspect_osascript_state(resolved[0])
        if state in {"visible_foreground", "visible_unfocused", "minimized", "hidden"}:
            return state  # type: ignore[return-value]
        return "unknown"

    def count_visible_browser_windows(
        self,
        port: int,
        *,
        pids: set[int] | None = None,
    ) -> int:
        resolved = sorted(self._resolve_pids(port, pids))
        if not resolved:
            return 0
        _state, count = self._inspect_osascript_state(resolved[0])
        return count

    def bring_to_front(
        self,
        port: int,
        *,
        pids: set[int] | None = None,
    ) -> tuple[bool, list[int]]:
        resolved = sorted(self._resolve_pids(port, pids))
        if not resolved:
            return False, []
        pid = resolved[0]
        script = (
            'tell application "System Events"\n'
            f'  set matches to (every application process whose unix id is {int(pid)})\n'
            '  if (count of matches) is 0 then return "missing"\n'
            '  set p to item 1 of matches\n'
            '  set visible of p to true\n'
            '  set frontmost of p to true\n'
            '  return "ok"\n'
            'end tell'
        )
        rc, out = self._run_cmd_fn(["osascript", "-e", script])
        if rc == 0 and out.strip() == "ok":
            return True, [pid]
        return False, []

    def unminimize_no_activate(
        self,
        port: int,
        *,
        pids: set[int] | None = None,
    ) -> bool:
        resolved = sorted(self._resolve_pids(port, pids))
        if not resolved:
            return False
        pid = resolved[0]
        script = (
            'tell application "System Events"\n'
            f'  set matches to (every application process whose unix id is {int(pid)})\n'
            '  if (count of matches) is 0 then return "missing"\n'
            '  set p to item 1 of matches\n'
            '  set visible of p to true\n'
            '  return "ok"\n'
            'end tell'
        )
        rc, out = self._run_cmd_fn(["osascript", "-e", script])
        return rc == 0 and out.strip() == "ok"
