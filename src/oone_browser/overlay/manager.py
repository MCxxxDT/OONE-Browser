"""Unified cross-platform OverlayManager dispatching cleanly to Windows/macOS/Linux backends."""

from __future__ import annotations

import os
import sys
from typing import Any, Protocol

from ..paths import BrowserPaths
from .linux_backend import LinuxNoopOverlayBackend
from .macos_backend import MacOSAppKitOverlayBackend
from .protocol import (
    DEFAULT_ACTION_LABELS,
    acquire_overlay_start_lock,
    ping_overlay_udp,
    probe_overlay_udp,
    read_overlay_info,
    resolve_overlay_hold_seconds,
    send_overlay_udp,
    stop_overlay_udp,
)
from .windows_overlay import WindowsWin32OverlayBackend


class OverlayBackend(Protocol):
    @property
    def backend_name(self) -> str: ...

    def capabilities(self) -> dict[str, Any]: ...

    def launch(
        self,
        *,
        paths: BrowserPaths,
        profile: str,
        cdp_port: int,
        target_pids: list[int],
        target_hwnd: int = 0,
        auto_takeover_on_click: bool = True,
        wait_timeout: float = 4.0,
    ) -> dict[str, Any]: ...


def get_default_overlay_backend(platform_name: str | None = None) -> OverlayBackend:
    plat = (platform_name or sys.platform).lower()
    if plat.startswith("win"):
        return WindowsWin32OverlayBackend()
    if plat == "darwin":
        return MacOSAppKitOverlayBackend()
    return LinuxNoopOverlayBackend()


def is_auto_overlay_enabled(override: bool | None = None) -> bool:
    """Return True on interactive Windows/macOS desktops unless pytest or opt-out env disables it."""
    if override is not None:
        return bool(override)
    if os.getenv("IN_PYTEST") or os.getenv("PYTEST_CURRENT_TEST"):
        return False
    if os.getenv("OONE_BROWSER_NO_OVERLAY", "").strip().lower() in {"1", "true", "yes"}:
        return False
    return sys.platform in {"win32", "darwin"}


class OverlayManager:
    """Single source-of-truth lifecycle & zero-blocking telemetry controller for per-profile overlays."""

    def __init__(
        self,
        paths: BrowserPaths,
        *,
        backend: OverlayBackend | None = None,
    ) -> None:
        self._paths = paths
        self._backend: OverlayBackend = backend or get_default_overlay_backend()

    @property
    def backend(self) -> OverlayBackend:
        return self._backend

    def capabilities(self) -> dict[str, Any]:
        return self._backend.capabilities()

    def status(self, profile: str = "default") -> dict[str, Any]:
        live, probe_error = probe_overlay_udp(self._paths, profile, timeout=0.5)
        if live is not None:
            return live
        payload: dict[str, Any] = {
            "running": False,
            "profile": profile,
            **self._backend.capabilities(),
        }
        if probe_error and probe_error != "no_overlay_info":
            payload["probe_error"] = probe_error
        return payload

    def start(
        self,
        *,
        profile: str = "default",
        cdp_port: int,
        target_pids: list[int],
        target_hwnd: int = 0,
        auto_takeover_on_click: bool = True,
        wait_timeout: float = 4.0,
    ) -> dict[str, Any]:
        with acquire_overlay_start_lock(self._paths, profile, timeout=max(4.0, float(wait_timeout) + 2.0)):
            existing = ping_overlay_udp(self._paths, profile, timeout=0.4)
            if existing is not None:
                if target_pids or int(target_hwnd or 0) > 0:
                    self.notify_target(profile, target_pids, hwnd=int(target_hwnd or 0) or None)
                self.notify_lease(profile, active=False, waiting=False, hold_seconds=resolve_overlay_hold_seconds())
                self.notify_action(profile, "start", label="Agent 已连接")
                return {**existing, "started_new": False}

            launch_kwargs: dict[str, Any] = {
                "paths": self._paths,
                "profile": profile,
                "cdp_port": cdp_port,
                "target_pids": target_pids,
                "auto_takeover_on_click": auto_takeover_on_click,
                "wait_timeout": wait_timeout,
            }
            if int(target_hwnd or 0) > 0:
                launch_kwargs["target_hwnd"] = int(target_hwnd)
            return self._backend.launch(**launch_kwargs)

    def stop(self, profile: str = "default") -> dict[str, Any]:
        return stop_overlay_udp(self._paths, profile)

    def _emit(self, profile: str, event_type: str, payload: dict[str, Any]) -> bool:
        info = read_overlay_info(self._paths, profile)
        if not info:
            return False
        return send_overlay_udp(info, event_type, payload)

    def notify_cursor(
        self,
        profile: str,
        x: float,
        y: float,
        *,
        label: str | None = None,
    ) -> bool:
        body: dict[str, Any] = {"x": round(float(x), 1), "y": round(float(y), 1)}
        if label:
            body["label"] = label
        return self._emit(profile, "cursor", body)

    def notify_action(self, profile: str, command: str, *, label: str | None = None) -> bool:
        text = label or DEFAULT_ACTION_LABELS.get(command, f"正在执行 {command}")
        return self._emit(profile, "action", {"command": command, "label": text})

    def notify_viewport(
        self,
        profile: str,
        *,
        width: float,
        height: float,
        device_scale_factor: float = 1.0,
    ) -> bool:
        return self._emit(
            profile,
            "viewport",
            {
                "width": float(width),
                "height": float(height),
                "device_scale_factor": float(device_scale_factor or 1.0),
            },
        )

    def notify_control(self, profile: str, status: str, *, reason: str = "") -> bool:
        return self._emit(profile, "control", {"status": status, "reason": reason})

    def notify_lease(
        self,
        profile: str,
        *,
        active: bool,
        waiting: bool = False,
        ttl_seconds: float = 90.0,
        hold_seconds: float = 4.0,
    ) -> bool:
        """Signal active Agent control or handoff-wait lease so idle overlays auto-hide cleanly."""
        return self._emit(
            profile,
            "lease",
            {
                "active": bool(active),
                "waiting": bool(waiting),
                "ttl_seconds": float(ttl_seconds),
                "hold_seconds": float(hold_seconds),
            },
        )

    def notify_target(self, profile: str, pids: list[int], *, hwnd: int | None = None) -> bool:
        clean = [int(p) for p in pids if int(p) > 0]
        payload: dict[str, Any] = {"pids": clean}
        if hwnd is not None and int(hwnd) > 0:
            payload["hwnd"] = int(hwnd)
        return self._emit(profile, "target", payload)
