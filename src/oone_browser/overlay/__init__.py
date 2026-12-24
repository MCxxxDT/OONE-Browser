"""Cross-platform zero-DOM-injection native overlay subsystem (Windows Win32 + macOS AppKit)."""

from .linux_backend import LinuxNoopOverlayBackend
from .macos_backend import MacOSAppKitOverlayBackend, macos_swift_source_path
from .manager import OverlayBackend, OverlayManager, get_default_overlay_backend, is_auto_overlay_enabled
from .protocol import (
    DEFAULT_ACTION_LABELS,
    OverlayBackendKind,
    OverlayViewportRect,
    css_to_physical_viewport_offset,
    ping_overlay_udp,
    probe_overlay_udp,
    read_overlay_info,
    remove_overlay_info,
    send_overlay_udp,
    stop_overlay_udp,
    write_overlay_info,
)
from .windows_overlay import WindowsWin32OverlayBackend

__all__ = [
    "DEFAULT_ACTION_LABELS",
    "LinuxNoopOverlayBackend",
    "MacOSAppKitOverlayBackend",
    "OverlayBackend",
    "OverlayBackendKind",
    "OverlayManager",
    "OverlayViewportRect",
    "WindowsWin32OverlayBackend",
    "css_to_physical_viewport_offset",
    "get_default_overlay_backend",
    "is_auto_overlay_enabled",
    "macos_swift_source_path",
    "ping_overlay_udp",
    "probe_overlay_udp",
    "read_overlay_info",
    "remove_overlay_info",
    "send_overlay_udp",
    "stop_overlay_udp",
    "write_overlay_info",
]
