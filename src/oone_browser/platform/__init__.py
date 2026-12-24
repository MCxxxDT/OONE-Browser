"""Cross-platform OS adapter factory (Windows, macOS first-class, Linux)."""

from __future__ import annotations

from collections.abc import Callable
import sys

from .base import (
    DaemonTransportKind,
    PlatformAdapter,
    ProfileProcessInfo,
    cmdline_matches_profile_dir,
    extract_cdp_port_from_cmdline,
    extract_user_data_dir_from_cmdline,
    normalize_profile_path,
)
from .linux import LinuxPlatformAdapter
from .macos import MacOSPlatformAdapter
from .ports import listening_pids_on_port, query_listening_pids_checked, resolve_port_pids
from .windows import WindowsPlatformAdapter


def get_platform_adapter(
    platform_name: str | None = None,
    *,
    listening_pids_fn: Callable[[int], set[int]] | None = None,
) -> PlatformAdapter:
    """Return the active OS PlatformAdapter for Windows, macOS, or Linux."""
    plat = (platform_name or sys.platform).strip().lower()
    if plat.startswith("win"):
        return WindowsPlatformAdapter(listening_pids_fn=listening_pids_fn)
    if plat == "darwin" or plat.startswith("mac"):
        return MacOSPlatformAdapter(listening_pids_fn=listening_pids_fn)
    return LinuxPlatformAdapter(listening_pids_fn=listening_pids_fn)


__all__ = [
    "DaemonTransportKind",
    "LinuxPlatformAdapter",
    "MacOSPlatformAdapter",
    "PlatformAdapter",
    "ProfileProcessInfo",
    "WindowsPlatformAdapter",
    "cmdline_matches_profile_dir",
    "extract_cdp_port_from_cmdline",
    "extract_user_data_dir_from_cmdline",
    "get_platform_adapter",
    "listening_pids_on_port",
    "normalize_profile_path",
    "query_listening_pids_checked",
    "resolve_port_pids",
]
