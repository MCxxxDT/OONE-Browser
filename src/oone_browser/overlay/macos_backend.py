"""First-class macOS native AppKit/CoreGraphics overlay compiler cache & detached launcher."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
import hashlib
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import time
from typing import Any

from ..paths import BrowserPaths
from .protocol import is_overlay_capture_excluded, ping_overlay_udp

_SWIFT_SOURCE = Path(__file__).resolve().with_name("macos_overlay.swift")


def macos_swift_source_path() -> Path:
    return _SWIFT_SOURCE


def _compiled_binary_path(paths: BrowserPaths, source_bytes: bytes) -> Path:
    digest = hashlib.sha256(source_bytes).hexdigest()[:12]
    return paths.bin_dir / f"oone-overlay-macos-{digest}"


class MacOSAppKitOverlayBackend:
    """Compiles (cached by SHA-256) and launches the native Swift AppKit overlay helper on macOS."""

    def __init__(
        self,
        *,
        which_fn: Callable[[str], str | None] = shutil.which,
        run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        popen_fn: Callable[..., Any] = subprocess.Popen,
    ) -> None:
        self._which = which_fn
        self._run = run_fn
        self._popen = popen_fn

    @property
    def backend_name(self) -> str:
        return "macos_appkit"

    def capabilities(self) -> dict[str, Any]:
        swiftc = self._which("swiftc")
        return {
            "backend": self.backend_name,
            "supported": bool(swiftc and _SWIFT_SOURCE.is_file()),
            "swiftc": swiftc or "",
            "zero_dom_injection": True,
            "click_to_takeover": True,
            "double_esc_takeover": True,
            "capture_excluded_default": False,
            "zero_permission_pill_buttons": True,
        }

    def ensure_compiled(self, paths: BrowserPaths) -> Path | None:
        self._last_compile_error: str = ""
        swiftc = self._which("swiftc")
        if not swiftc or not _SWIFT_SOURCE.is_file():
            self._last_compile_error = ""
            return None
        src_bytes = _SWIFT_SOURCE.read_bytes()
        out_bin = _compiled_binary_path(paths, src_bytes)
        if out_bin.is_file():
            return out_bin
        paths.bin_dir.mkdir(parents=True, exist_ok=True)
        tmp_bin = out_bin.with_name(f"{out_bin.name}.{os.getpid()}.tmp")
        cp = self._run(
            [
                swiftc,
                "-O",
                "-framework",
                "AppKit",
                "-framework",
                "CoreGraphics",
                str(_SWIFT_SOURCE),
                "-o",
                str(tmp_bin),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if cp.returncode != 0 or not tmp_bin.is_file():
            stderr_preview = str(getattr(cp, "stderr", "") or "").strip()[:300]
            self._last_compile_error = stderr_preview or f"swiftc exited with code {cp.returncode}"
            with suppress(OSError):
                tmp_bin.unlink(missing_ok=True)
            return None
        tmp_bin.replace(out_bin)
        return out_bin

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
        _ = target_hwnd
        binary = self.ensure_compiled(paths)
        if binary is None:
            compile_err = getattr(self, "_last_compile_error", "")
            reason = (
                f"Failed to compile native macOS overlay helper (`swiftc`): {compile_err}"
                if compile_err
                else "Apple Command Line Tools (`swiftc`) not found; install via `xcode-select --install` to enable native macOS overlay."
            )
            return {
                "running": False,
                "started_new": False,
                "degraded": True,
                "reason": reason,
                **self.capabilities(),
            }

        token = secrets.token_hex(24)
        info_path = paths.overlay_info_path(profile)
        cmd = [
            str(binary),
            "--profile",
            profile,
            "--data-dir",
            str(paths.root),
            "--cdp-port",
            str(int(cdp_port)),
            "--target-pids",
            ",".join(str(int(p)) for p in target_pids if int(p) > 0),
            "--python",
            sys.executable,
            "--info-path",
            str(info_path),
            "--token",
            token,
        ]
        if not auto_takeover_on_click:
            cmd.append("--no-click-takeover")
        if is_overlay_capture_excluded():
            cmd.append("--exclude-capture")

        self._popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )

        deadline = time.monotonic() + max(0.5, float(wait_timeout))
        while time.monotonic() < deadline:
            live = ping_overlay_udp(paths, profile, timeout=0.3)
            if live is not None:
                return {**live, "started_new": True}
            time.sleep(0.12)

        return {
            "running": False,
            "started_new": False,
            "degraded": True,
            "reason": "macOS native overlay helper timed out during startup.",
            **self.capabilities(),
        }
