"""Zero-TCP-port Chromium `--remote-debugging-pipe` transport (Issue #28).

Launches managed stock Chromium with `--remote-debugging-pipe` instead of
`--remote-debugging-port=<N>`, communicating over null-delimited (`\\x00`) CDP JSON
on POSIX file descriptors 3 (browser read) and 4 (browser write). Because no loopback
TCP socket is opened, webpage `localhost` port-timing probes cannot detect CDP.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
import os
from pathlib import Path
import subprocess
from typing import Any

from ..errors import BrowserConnectionError, ErrorCode
from .transport import RawCdpSession
from .window_host import (
    BACKGROUND_KEEPALIVE_CHROME_ARGS,
    find_browser_executable_info,
    validate_chrome_start_url,
)


def build_chrome_pipe_launch_args(
    chrome_exe: Path | str,
    *,
    profile_dir: Path,
    start_url: str = "about:blank",
    window_width: int = 1280,
    window_height: int = 860,
    keep_background_alive: bool = True,
    headless: bool = False,
) -> list[str]:
    """Build stock Chromium args for zero-port `--remote-debugging-pipe` mode."""
    safe_url = validate_chrome_start_url(start_url)
    args = [
        str(chrome_exe),
        "--remote-debugging-pipe",
        f"--user-data-dir={str(Path(profile_dir))}",
        "--no-first-run",
        "--no-default-browser-check",
        "--hide-crash-restore-bubble",
        f"--window-size={max(800, int(window_width))},{max(600, int(window_height))}",
    ]
    if headless:
        args.extend(["--headless=new", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage"])
    if keep_background_alive:
        args.extend(BACKGROUND_KEEPALIVE_CHROME_ARGS)
    args.extend(["--", safe_url])
    return args


def _close_extra_fds(min_fd: int = 5) -> None:
    """Close all open FDs >= min_fd, handling high Linux RLIMIT_NOFILE (>65536) without leaks."""
    for fd_dir in ("/proc/self/fd", "/dev/fd"):
        if os.path.isdir(fd_dir):
            try:
                open_fds = [int(name) for name in os.listdir(fd_dir) if name.isdigit()]
                for fd in open_fds:
                    if fd >= min_fd:
                        with suppress(OSError):
                            os.close(fd)
                return
            except OSError:
                break
    try:
        max_fd = int(os.sysconf("SC_OPEN_MAX"))
        if max_fd <= 0 or max_fd > 65536:
            max_fd = 4096
    except (AttributeError, OSError, ValueError):
        max_fd = 4096
    os.closerange(min_fd, max_fd)


def _make_pipe_preexec(child_read_fd: int, child_write_fd: int) -> Callable[[], None]:
    """Build a POSIX child preexec hook mapping `(child_read_fd, child_write_fd)` to FDs `(3, 4)`."""

    def _remap() -> None:
        r_fd = child_read_fd
        w_fd = child_write_fd
        if w_fd == 3:
            w_fd = os.dup(w_fd)
        if r_fd != 3:
            os.dup2(r_fd, 3)
        if w_fd != 4:
            os.dup2(w_fd, 4)
        os.set_inheritable(3, True)
        os.set_inheritable(4, True)
        _close_extra_fds(5)

    return _remap


class CdpPipeTransport:
    """Async `CdpWebSocket`-compatible adapter over Chromium's null-delimited FD 3/4 pipe."""

    def __init__(self, read_fd: int, write_fd: int) -> None:
        self._read_fd: int | None = int(read_fd)
        self._write_fd: int | None = int(write_fd)
        self._buf = bytearray()
        self._closed = False
        self._write_lock = asyncio.Lock()

    def _write_sync(self, payload: bytes) -> None:
        fd = self._write_fd
        if fd is None or self._closed:
            raise OSError("CDP pipe transport is closed")
        view = memoryview(payload)
        written = 0
        while written < len(payload):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("Short write to CDP pipe")
            written += n

    def _recv_sync(self) -> str:
        while True:
            nul_idx = self._buf.find(b"\x00")
            if nul_idx != -1:
                frame = bytes(self._buf[:nul_idx])
                del self._buf[: nul_idx + 1]
                return frame.decode("utf-8", errors="replace")
            fd = self._read_fd
            if fd is None or self._closed:
                raise EOFError("CDP pipe closed")
            chunk = os.read(fd, 65536)
            if not chunk:
                raise EOFError("CDP pipe EOF")
            self._buf.extend(chunk)

    async def send(self, data: str) -> None:
        payload = data.encode("utf-8") + b"\x00"
        async with self._write_lock:
            await asyncio.to_thread(self._write_sync, payload)

    async def recv(self) -> str:
        return await asyncio.to_thread(self._recv_sync)

    async def close(self) -> None:
        self._closed = True
        r_fd, self._read_fd = self._read_fd, None
        w_fd, self._write_fd = self._write_fd, None
        for fd in (r_fd, w_fd):
            if fd is not None:
                with suppress(OSError):
                    os.close(fd)


def launch_chrome_pipe(
    *,
    profile_dir: Path,
    browser_exe: str | None = None,
    start_url: str = "about:blank",
    window_width: int = 1280,
    window_height: int = 860,
    headless: bool = False,
) -> tuple[subprocess.Popen[bytes], CdpPipeTransport, str]:
    """Launch stock Chrome/Chromium with `--remote-debugging-pipe` (zero TCP debugging port)."""
    if os.name != "posix":
        raise BrowserConnectionError(
            "Managed `--remote-debugging-pipe` zero-port mode currently requires POSIX (Linux/macOS); "
            "use ephemeral loopback port mode on Windows.",
            code=ErrorCode.LAUNCH_TIMEOUT,
            details={"platform": os.name},
        )
    if browser_exe:
        exe_path, browser_name = browser_exe, Path(browser_exe).name
    else:
        found = find_browser_executable_info()
        if found is None:
            raise BrowserConnectionError(
                "No supported Chrome/Chromium executable found for pipe-mode launch.",
                code=ErrorCode.BROWSER_MISSING,
            )
        browser_name, exe_path = found

    profile_dir.mkdir(parents=True, exist_ok=True)
    args = build_chrome_pipe_launch_args(
        exe_path,
        profile_dir=profile_dir,
        start_url=start_url,
        window_width=window_width,
        window_height=window_height,
        headless=headless,
    )
    child_r, parent_w = os.pipe()
    parent_r, child_w = os.pipe()
    try:
        proc = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            preexec_fn=_make_pipe_preexec(child_r, child_w),
            close_fds=False,
        )
    except OSError as exc:
        for fd in (child_r, parent_w, parent_r, child_w):
            with suppress(OSError):
                os.close(fd)
        raise BrowserConnectionError(
            f"Failed to launch Chrome in pipe mode: {exc}",
            code=ErrorCode.LAUNCH_TIMEOUT,
        ) from exc

    for fd in (child_r, child_w):
        with suppress(OSError):
            os.close(fd)
    return proc, CdpPipeTransport(parent_r, parent_w), browser_name


async def open_pipe_cdp_session(
    *,
    profile_dir: Path,
    browser_exe: str | None = None,
    start_url: str = "about:blank",
    headless: bool = False,
    timeout: float = 10.0,
) -> tuple[subprocess.Popen[bytes], RawCdpSession, str]:
    """Launch Chrome in zero-port pipe mode and return a connected `RawCdpSession`."""
    proc, transport, browser_name = launch_chrome_pipe(
        profile_dir=profile_dir,
        browser_exe=browser_exe,
        start_url=start_url,
        headless=headless,
    )

    async def _pipe_ws_factory(_ws_url: str, _timeout: float) -> CdpPipeTransport:
        return transport

    session = RawCdpSession(
        cdp_http="pipe://stdio",
        ws_factory=_pipe_ws_factory,
        command_timeout=max(5.0, float(timeout)),
    )
    try:
        await session.connect(ws_url="pipe://stdio", timeout=timeout)
        return proc, session, browser_name
    except BaseException:
        await session.close()
        terminate_pipe_process(proc, timeout=2.0)
        raise


def terminate_pipe_process(proc: subprocess.Popen[Any], *, timeout: float = 5.0) -> None:
    """Gracefully terminate a pipe-launched browser process and reap it."""
    if proc.poll() is not None:
        return
    with suppress(OSError):
        proc.terminate()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        with suppress(OSError):
            proc.kill()
        with suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=2.0)
