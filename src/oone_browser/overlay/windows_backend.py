"""Windows native Win32 overlay subprocess launcher backend."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from typing import Any

from ..paths import BrowserPaths
from .protocol import is_overlay_capture_excluded, ping_overlay_udp
from .win32_gdiplus import WIN32_BREAKAWAY, WIN32_HELPER_FLAGS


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
            "capture_excluded_default": False,
            "zero_permission_pill_buttons": True,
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
        wait_timeout: float = 4.0,
    ) -> dict[str, Any]:
        if os.name != "nt":
            return {"running": False, "started_new": False, "degraded": True, **self.capabilities()}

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
        ]
        if int(target_hwnd or 0) > 0:
            cmd.extend(["--target-hwnd", str(int(target_hwnd))])
        if not auto_takeover_on_click:
            cmd.append("--no-click-takeover")
        if is_overlay_capture_excluded():
            cmd.append("--exclude-capture")

        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        try:
            subprocess.Popen(cmd, creationflags=WIN32_HELPER_FLAGS | WIN32_BREAKAWAY, **popen_kwargs)
        except OSError:
            subprocess.Popen(cmd, creationflags=WIN32_HELPER_FLAGS, **popen_kwargs)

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
