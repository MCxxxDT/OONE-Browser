"""Linux graceful degradation overlay backend (never blocks Wayland/X11/headless automation)."""

from __future__ import annotations

from typing import Any

from ..paths import BrowserPaths


class LinuxNoopOverlayBackend:
    """Gracefully reports unavailable native overlay on Linux/headless while keeping core CLI 100% intact."""

    @property
    def backend_name(self) -> str:
        return "linux_noop"

    def capabilities(self) -> dict[str, Any]:
        return {
            "backend": self.backend_name,
            "supported": False,
            "zero_dom_injection": True,
            "click_to_takeover": False,
            "reason": "Native Linux transparent overlay is scheduled for Stage 3; core CDP automation and CLI pause/resume remain fully active.",
        }

    def launch(
        self,
        *,
        paths: BrowserPaths,
        profile: str,
        cdp_port: int,
        target_pids: list[int],
        target_hwnd: int = 0,
        auto_takeover_on_click: bool = True,
        wait_timeout: float = 3.0,
    ) -> dict[str, Any]:
        _ = (paths, profile, cdp_port, target_pids, target_hwnd, auto_takeover_on_click, wait_timeout)
        return {
            "running": False,
            "started_new": False,
            "degraded": True,
            **self.capabilities(),
        }
