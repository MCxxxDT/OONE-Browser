"""Cross-platform OS adapter contracts for Windows, macOS, and Linux."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Literal, Protocol, runtime_checkable

from ..models import WindowVisibilityState

DaemonTransportKind = Literal["uds", "tcp"]

_DEBUG_PORT_RE = re.compile(r"--remote-debugging-port=(\d+)")
_USER_DATA_DIR_QUOTED_RE = re.compile(r'--user-data-dir=(?:"([^"]+)"|\'([^\']+)\'|(\S+))')


@dataclass(frozen=True, slots=True)
class ProfileProcessInfo:
    """Running browser main process discovered by matching its `--user-data-dir`."""

    pid: int
    cdp_port: int | None
    user_data_dir: str
    command_line: str = ""


def extract_cdp_port_from_cmdline(cmdline: str) -> int | None:
    """Parse `--remote-debugging-port=<N>` from a Chromium command line."""
    match = _DEBUG_PORT_RE.search(str(cmdline or ""))
    if not match:
        return None
    try:
        port = int(match.group(1))
        return port if 0 < port <= 65535 else None
    except ValueError:
        return None


def extract_user_data_dir_from_cmdline(cmdline: str) -> str:
    """Extract the `--user-data-dir=...` path from a Chromium command line."""
    raw = str(cmdline or "")
    match = _USER_DATA_DIR_QUOTED_RE.search(raw)
    if not match:
        return ""
    for grp in match.groups():
        if grp:
            return grp.strip().strip('"').strip("'")
    return ""


def normalize_profile_path(path: Path | str, *, case_insensitive: bool = False) -> str:
    """Normalize a profile directory path for cross-platform single-instance comparison."""
    text = str(path or "").strip().strip('"').strip("'")
    if not text:
        return ""
    try:
        resolved = str(Path(text).expanduser().resolve())
    except (OSError, RuntimeError, ValueError):
        resolved = text
    cleaned = resolved.replace("\\", "/").rstrip("/")
    return cleaned.lower() if case_insensitive else cleaned


def cmdline_matches_profile_dir(
    cmdline: str,
    profile_dir: Path,
    *,
    case_insensitive: bool = False,
) -> bool:
    """Return True if a browser main process command line owns `profile_dir`."""
    raw = str(cmdline or "")
    if "--type=" in raw:
        return False
    target_norm = normalize_profile_path(profile_dir, case_insensitive=case_insensitive)
    if not target_norm:
        return False
    extracted = extract_user_data_dir_from_cmdline(raw)
    if extracted:
        ext_norm = normalize_profile_path(extracted, case_insensitive=case_insensitive)
        if ext_norm == target_norm:
            return True
    # Fallback substring match for unquoted paths containing spaces on Windows/POSIX.
    raw_norm = raw.replace("\\", "/")
    if case_insensitive:
        raw_norm = raw_norm.lower()
    needle = f"--user-data-dir={target_norm}"
    needle_quoted = f'--user-data-dir="{target_norm}"'
    return needle in raw_norm or needle_quoted in raw_norm


@runtime_checkable
class PlatformAdapter(Protocol):
    """OS-specific window, process-singleton, and daemon transport primitives."""

    @property
    def os_name(self) -> Literal["windows", "macos", "linux"]: ...

    def default_daemon_transport(self) -> DaemonTransportKind: ...

    def no_window_creationflags(self) -> int: ...

    def find_profile_browser_processes(self, profile_dir: Path) -> list[ProfileProcessInfo]: ...

    def query_window_visibility(
        self,
        port: int,
        *,
        pids: set[int] | None = None,
    ) -> WindowVisibilityState: ...

    def count_visible_browser_windows(
        self,
        port: int,
        *,
        pids: set[int] | None = None,
    ) -> int: ...

    def bring_to_front(
        self,
        port: int,
        *,
        pids: set[int] | None = None,
    ) -> tuple[bool, list[int]]: ...

    def unminimize_no_activate(
        self,
        port: int,
        *,
        pids: set[int] | None = None,
    ) -> bool: ...
