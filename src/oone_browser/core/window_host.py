"""Cross-platform Chromium launcher, visibility probe, foreground handoff, and clean shutdown."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
import os
from pathlib import Path
import shutil
import socket
import subprocess
from typing import Any
from urllib.parse import urlparse

import httpx

from ..errors import OoneBrowserError
from ..models import BrowserPreflightResult, WindowVisibilityState
from ..platform import PlatformAdapter, ProfileProcessInfo, get_platform_adapter
from ..platform.ports import listening_pids_on_port
from .clock import Clock, DEFAULT_CLOCK
from .process_identity import (
    inspect_pid_identity as inspect_pid_identity,
    is_pid_alive as _is_pid_alive,
    signal_pid_sync as _signal_pid_sync,
    verify_pid_matches_browser_profile,
    verify_pid_matches_overlay as verify_pid_matches_overlay,
)
from .transport import RawCdpSession, discover_cdp_version

# Standard non-fingerprinting background keep-alive flags so unfocused windows do not
# stall CDP input/screenshot submission. Zero webdriver/headless automation flags.
BACKGROUND_KEEPALIVE_CHROME_ARGS: tuple[str, ...] = (
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-background-timer-throttling",
)

BROWSER_EXECUTABLE_CANDIDATES: list[tuple[str, list[str]]] = [
    (
        "Google Chrome",
        [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
            "google-chrome",
            "google-chrome-stable",
            "chrome",
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            os.path.expanduser("~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            "/usr/bin/google-chrome",
        ],
    ),
    (
        "Microsoft Edge",
        [
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe"),
            "msedge",
            "microsoft-edge",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            os.path.expanduser("~/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
            "/usr/bin/microsoft-edge",
        ],
    ),
    (
        "Brave",
        [
            os.path.expandvars(r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\Application\brave.exe"),
            r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
            "brave-browser",
            "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
            os.path.expanduser("~/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
        ],
    ),
    (
        "Chromium",
        [
            "chromium",
            "chromium-browser",
            "/usr/bin/chromium-browser",
            "/usr/bin/chromium",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ],
    ),
    ("Arc", ["/Applications/Arc.app/Contents/MacOS/Arc"]),
]

_BROWSER_TITLE_TOKENS = ("chrome", "edge", "brave", "chromium", "arc")
_WINDOWS_APP_PATH_EXES: dict[str, str] = {
    "Google Chrome": "chrome.exe",
    "Microsoft Edge": "msedge.exe",
    "Brave": "brave.exe",
}


def parse_cdp_port(cdp_http: str, default: int = 9222) -> int:
    try:
        parsed = urlparse(str(cdp_http or ""))
        if parsed.port:
            return int(parsed.port)
    except (ValueError, TypeError):
        pass
    return default


def _find_windows_registry_browser_path(exe_name: str) -> Path | None:
    if os.name != "nt" or not exe_name:
        return None
    try:
        import winreg
    except ImportError:
        return None

    subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(root, subkey) as key:
                raw_default, _ = winreg.QueryValueEx(key, "")
                if isinstance(raw_default, str) and raw_default.strip():
                    candidate = Path(os.path.expandvars(raw_default.strip().strip('"')))
                    if candidate.is_file():
                        return candidate
                with suppress(OSError):
                    raw_dir, _ = winreg.QueryValueEx(key, "Path")
                    if isinstance(raw_dir, str) and raw_dir.strip():
                        for part in raw_dir.split(";"):
                            cleaned = os.path.expandvars(part.strip().strip('"'))
                            if not cleaned:
                                continue
                            candidate = Path(cleaned) / exe_name
                            if candidate.is_file():
                                return candidate
        except OSError:
            continue
    return None


def find_browser_executable_info(
    *,
    executable_override: Path | str | None = None,
) -> tuple[str, Path] | None:
    """Locate the first installed Chromium-family browser `(display_name, path)`."""
    if executable_override is not None:
        raw_override = str(executable_override).strip()
        if raw_override:
            override_path = Path(os.path.expandvars(raw_override))
            if override_path.is_file():
                return "Configured Browser", override_path
            return None
    for name, candidates in BROWSER_EXECUTABLE_CANDIDATES:
        for candidate in candidates:
            if os.path.isabs(candidate):
                p = Path(candidate)
                if p.exists():
                    return name, p
            else:
                found = shutil.which(candidate)
                if found:
                    return name, Path(found)
        reg_exe = _WINDOWS_APP_PATH_EXES.get(name)
        if reg_exe:
            reg_path = _find_windows_registry_browser_path(reg_exe)
            if reg_path is not None:
                return name, reg_path
    return None


def find_browser_executable(
    *,
    executable_override: Path | str | None = None,
) -> Path | None:
    info = find_browser_executable_info(executable_override=executable_override)
    return info[1] if info is not None else None


def find_free_loopback_port() -> int | None:
    """Bind an ephemeral loopback TCP socket briefly to allocate an available local port."""
    with suppress(OSError):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])
    return None


_ORIGINAL_LISTENING_PIDS_ON_PORT = listening_pids_on_port


def cleanup_orphan_singletons(
    profile_dir: Path,
    cdp_port: int,
    *,
    listening_pids_fn: Callable[[int], set[int]] | None = None,
) -> list[str]:
    """Remove stale Chromium Singleton lock files only when `cdp_port` has no active listener."""
    query_fn = listening_pids_fn or listening_pids_on_port
    if query_fn(cdp_port):
        return []
    removed: list[str] = []
    root = Path(profile_dir)
    for fname in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        fpath = root / fname
        if fpath.exists() or fpath.is_symlink():
            with suppress(OSError):
                fpath.unlink()
                removed.append(fname)
    return removed


_ALLOWED_LAUNCH_URL_PREFIXES: tuple[str, ...] = (
    "http://",
    "https://",
    "about:",
    "file://",
    "data:",
)


def validate_chrome_start_url(start_url: str) -> str:
    """Validate Chrome startup URL to prevent CLI flag injection (e.g. `--gpu-launcher=...`)."""
    from ..errors import InvalidArgsError

    clean = str(start_url or "").strip() or "about:blank"
    if clean.startswith("-") or any(ch in clean for ch in ("\x00", "\r", "\n")):
        raise InvalidArgsError(f"Unsafe Chrome start URL rejected: {clean!r}")
    if not clean.lower().startswith(_ALLOWED_LAUNCH_URL_PREFIXES):
        raise InvalidArgsError(
            f"Unsupported Chrome start URL scheme (expected http/https/about/file/data): {clean!r}"
        )
    return clean


def build_chrome_launch_args(
    chrome_exe: Path | str,
    *,
    cdp_port: int,
    profile_dir: Path,
    start_url: str = "about:blank",
    window_width: int = 1280,
    window_height: int = 860,
    keep_background_alive: bool = True,
) -> list[str]:
    """Build vanilla Chrome CLI args locked to 127.0.0.1 loopback without automation flags or infobars.

    Omitting both `--enable-automation` and `--disable-blink-features=AutomationControlled` keeps
    `navigator.webdriver === false` natively while avoiding Chrome 130+'s unsupported-flag infobar.
    """
    safe_url = validate_chrome_start_url(start_url)
    args = [
        str(chrome_exe),
        "--remote-debugging-address=127.0.0.1",
        f"--remote-debugging-port={int(cdp_port)}",
        f"--user-data-dir={str(Path(profile_dir))}",
        "--no-first-run",
        "--no-default-browser-check",
        "--hide-crash-restore-bubble",
        f"--window-size={max(800, int(window_width))},{max(600, int(window_height))}",
    ]
    if keep_background_alive:
        args.extend(BACKGROUND_KEEPALIVE_CHROME_ARGS)
    args.extend(["--", safe_url])
    return args


def query_win32_window_visibility(port: int) -> WindowVisibilityState:
    """Inspect OS window visibility/foreground state without stealing OS focus (cross-platform)."""
    adapter = get_platform_adapter(listening_pids_fn=listening_pids_on_port)
    return adapter.query_window_visibility(port)


_ORIGINAL_QUERY_WIN32_VISIBILITY = query_win32_window_visibility


def count_browser_windows(port: int) -> int:
    """Count primary visible/minimized browser windows belonging to the CDP port's process."""
    adapter = get_platform_adapter(listening_pids_fn=listening_pids_on_port)
    return adapter.count_visible_browser_windows(port)


_ORIGINAL_COUNT_BROWSER_WINDOWS = count_browser_windows


def bring_win32_browser_to_front(port: int) -> tuple[bool, list[int]]:
    """Explicitly restore and bring primary browser windows bound to `port` to the foreground."""
    adapter = get_platform_adapter(listening_pids_fn=listening_pids_on_port)
    return adapter.bring_to_front(port)


_ORIGINAL_BRING_WIN32_TO_FRONT = bring_win32_browser_to_front


def find_profile_browser_processes(profile_dir: Path) -> list[ProfileProcessInfo]:
    """Discover live Chromium main processes currently holding `profile_dir` across Win/macOS/Linux."""
    adapter = get_platform_adapter(listening_pids_fn=listening_pids_on_port)
    return adapter.find_profile_browser_processes(profile_dir)


_WIN32_DETACHED_BASE_FLAGS = 0x00000208  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
_WIN32_CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def _spawn_detached_browser(
    cmd: list[str],
) -> tuple[int | None, subprocess.Popen[Any] | None]:
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        # Break away from short-lived parent shell Job Objects so managed Chrome survives
        # across separate CLI invocations; fall back cleanly if breakaway is disallowed.
        try:
            proc = subprocess.Popen(
                cmd,
                creationflags=_WIN32_DETACHED_BASE_FLAGS | _WIN32_CREATE_BREAKAWAY_FROM_JOB,
                **popen_kwargs,
            )
        except OSError:
            proc = subprocess.Popen(
                cmd,
                creationflags=_WIN32_DETACHED_BASE_FLAGS,
                **popen_kwargs,
            )
    else:
        proc = subprocess.Popen(cmd, start_new_session=True, **popen_kwargs)
    return getattr(proc, "pid", None), proc


class ChromeWindowHost:
    """Manages normal-window isolated Chrome lifecycle, foreground handoff, and clean shutdown."""

    def __init__(
        self,
        *,
        cdp_http: str = "http://127.0.0.1:9335",
        profile_dir: Path,
        chrome_exe: Path | str | None = None,
        keep_background_alive: bool = True,
        initial_owned_pids: Iterable[int] = (),
        launched_by_host: bool = False,
        bring_to_front_fn: Callable[[int], tuple[bool, list[int]]] | None = None,
        visibility_probe_fn: Callable[[int], WindowVisibilityState] | None = None,
        window_count_fn: Callable[[int], int] | None = None,
        platform_adapter: PlatformAdapter | None = None,
        find_browser_fn: Callable[[], tuple[str, Path] | None] | None = None,
        listening_pids_fn: Callable[[int], set[int]] | None = None,
        free_port_fn: Callable[[], int | None] | None = None,
        spawn_fn: Callable[[list[str]], tuple[int | None, subprocess.Popen[Any] | None]] | None = None,
        pid_identity_fn: Callable[[int], tuple[str, str] | None] | None = None,
        http_client: httpx.AsyncClient | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Clock | None = None,
    ) -> None:
        self._cdp_http = cdp_http.rstrip("/")
        self._cdp_port = parse_cdp_port(self._cdp_http, 9335)
        self._profile_dir = Path(profile_dir).resolve()
        self._chrome_exe = Path(chrome_exe) if chrome_exe is not None else None
        self._keep_background_alive = bool(keep_background_alive)
        self._bring_to_front_fn = bring_to_front_fn or bring_win32_browser_to_front
        self._visibility_probe_fn = visibility_probe_fn or query_win32_window_visibility
        self._window_count_fn = window_count_fn or count_browser_windows
        self._platform_adapter = platform_adapter
        self._uses_default_front_fn = (
            self._bring_to_front_fn is _ORIGINAL_BRING_WIN32_TO_FRONT
        )
        self._uses_default_vis_probe = (
            self._visibility_probe_fn is _ORIGINAL_QUERY_WIN32_VISIBILITY
        )
        self._uses_default_win_count = (
            self._window_count_fn is _ORIGINAL_COUNT_BROWSER_WINDOWS
        )
        self._find_browser_fn = find_browser_fn
        self._listening_pids_fn = listening_pids_fn
        self._free_port_fn = free_port_fn
        self._spawn_fn = spawn_fn or _spawn_detached_browser
        self._pid_identity_fn = pid_identity_fn
        self._http_client = http_client
        self._sleep_fn = sleep_fn
        self._clock: Clock = clock or DEFAULT_CLOCK

        self._owned_pids: set[int] = {int(p) for p in initial_owned_pids if int(p) > 0}
        self._owned_procs: list[subprocess.Popen[Any]] = []
        self._launched_by_host: bool = bool(launched_by_host or self._owned_pids)
        self._launch_lock = asyncio.Lock()

    @property
    def cdp_http(self) -> str:
        return self._cdp_http

    @property
    def cdp_port(self) -> int:
        return self._cdp_port

    @property
    def profile_dir(self) -> Path:
        return self._profile_dir

    @property
    def owned_pids(self) -> set[int]:
        return set(self._owned_pids)

    def _resolve_browser_info(self) -> tuple[str, Path] | None:
        if self._find_browser_fn is not None:
            return self._find_browser_fn()
        return find_browser_executable_info(executable_override=self._chrome_exe)

    async def _async_query_listening_pids(self) -> set[int]:
        if self._listening_pids_fn is not None:
            return set(self._listening_pids_fn(self._cdp_port))
        return await asyncio.to_thread(listening_pids_on_port, self._cdp_port)

    def _suggest_free_port(self) -> int | None:
        if self._free_port_fn is not None:
            return self._free_port_fn()
        return find_free_loopback_port()

    async def async_get_window_visibility_state(
        self,
        *,
        session: RawCdpSession | None = None,
    ) -> WindowVisibilityState:
        """Non-blocking OS window visibility probe with CDP bounds fallback on non-Windows."""
        if self._uses_default_vis_probe:
            state = await asyncio.to_thread(self._visibility_probe_fn, self._cdp_port)
        else:
            state = self._visibility_probe_fn(self._cdp_port)
        if state != "unknown" or session is None or not session.is_connected:
            return state
        try:
            win_id = await session.find_page_window_id()
            if win_id is None:
                return "unknown"
            resp = await session.send("Browser.getWindowBounds", {"windowId": win_id})
            bounds = resp.get("bounds") if isinstance(resp.get("bounds"), dict) else {}
            win_state = str(bounds.get("windowState") or "").lower()
            if win_state == "minimized":
                return "minimized"
            if win_state in {"normal", "maximized", "fullscreen"}:
                return "visible_unfocused"
        except (OoneBrowserError, OSError, TimeoutError):
            pass
        return "unknown"

    async def async_count_visible_windows(
        self,
        *,
        session: RawCdpSession | None = None,
    ) -> int:
        """Count primary visible/minimized browser windows with CDP fallback when OS probe returns 0."""
        if self._platform_adapter is not None:
            count = await asyncio.to_thread(
                self._platform_adapter.count_visible_browser_windows, self._cdp_port
            )
        elif self._uses_default_win_count:
            count = await asyncio.to_thread(self._window_count_fn, self._cdp_port)
        else:
            count = int(self._window_count_fn(self._cdp_port))
        if count > 0 or session is None or not session.is_connected:
            return max(0, int(count))
        with suppress(Exception):
            win_ids: set[int] = set()
            for t in await session.get_page_targets():
                tid = t.get("targetId")
                if not tid:
                    continue
                res = await session.send("Browser.getWindowForTarget", {"targetId": tid}, timeout=1.5)
                wid = res.get("windowId")
                if isinstance(wid, int):
                    win_ids.add(wid)
            if win_ids:
                return len(win_ids)
        return 0

    async def async_unminimize_no_activate(self) -> bool:
        """Quietly unminimize managed browser windows behind current apps without stealing focus."""
        if self._platform_adapter is None and self._listening_pids_fn is None and not self._uses_default_vis_probe:
            return False
        adapter = self._platform_adapter or get_platform_adapter(
            listening_pids_fn=self._listening_pids_fn or listening_pids_on_port
        )
        owned = self._owned_pids or None
        return bool(await asyncio.to_thread(adapter.unminimize_no_activate, self._cdp_port, pids=owned))

    async def bring_to_front(
        self,
        *,
        session: RawCdpSession | None = None,
    ) -> dict[str, Any]:
        """Bring the browser window and bound tab to foreground for explicit manual handoff."""
        if self._uses_default_front_fn:
            win_ok, hwnds = await asyncio.to_thread(self._bring_to_front_fn, self._cdp_port)
        else:
            win_ok, hwnds = self._bring_to_front_fn(self._cdp_port)
        cdp_ok = False
        if session is not None and session.is_connected:
            cdp_ok = await session.restore_window()
            with suppress(Exception):
                await session.activate_tab()
        return {
            "ok": bool(win_ok or cdp_ok),
            "visible": True,
            "hwnds": hwnds,
        }

    async def preflight(self) -> BrowserPreflightResult:
        """Inspect CDP endpoint reachability, port conflicts, and browser binary availability."""
        try:
            await discover_cdp_version(
                self._cdp_http,
                timeout=1.5,
                http_client=self._http_client,
            )
            info = self._resolve_browser_info()
            pids = sorted(await self._async_query_listening_pids())
            return BrowserPreflightResult(
                status="ready",
                cdp_http=self._cdp_http,
                cdp_port=self._cdp_port,
                browser_name=info[0] if info else None,
                executable_path=str(info[1]) if info else None,
                listening_pids=pids,
                reason_code="cdp_ready",
            )
        except (OoneBrowserError, OSError, TimeoutError):
            pass

        pids = sorted(await self._async_query_listening_pids())
        if pids:
            return BrowserPreflightResult(
                status="port_conflict",
                cdp_http=self._cdp_http,
                cdp_port=self._cdp_port,
                listening_pids=pids,
                suggested_free_port=self._suggest_free_port(),
                reason_code="port_in_use",
            )

        info = self._resolve_browser_info()
        if info is None:
            return BrowserPreflightResult(
                status="browser_missing",
                cdp_http=self._cdp_http,
                cdp_port=self._cdp_port,
                reason_code="browser_executable_not_found",
            )

        return BrowserPreflightResult(
            status="launchable",
            cdp_http=self._cdp_http,
            cdp_port=self._cdp_port,
            browser_name=info[0],
            executable_path=str(info[1]),
            reason_code="ready_to_launch",
        )

    async def ensure_running_detailed(
        self,
        *,
        start_url: str = "about:blank",
        allow_launch: bool = True,
        wait_timeout: float = 10.0,
    ) -> BrowserPreflightResult:
        """Probe or launch an isolated detached normal-window browser under a serialized lock."""
        async with self._launch_lock:
            pre = await self.preflight()
            if pre.status == "ready":
                return pre
            if pre.status in {"port_conflict", "browser_missing"} or not allow_launch:
                return pre

            assert pre.executable_path is not None
            exe = Path(pre.executable_path)
            self._profile_dir.mkdir(parents=True, exist_ok=True)
            if self._listening_pids_fn is not None:
                cleanup_orphan_singletons(
                    self._profile_dir,
                    self._cdp_port,
                    listening_pids_fn=self._listening_pids_fn,
                )
            else:
                await asyncio.to_thread(
                    cleanup_orphan_singletons, self._profile_dir, self._cdp_port
                )

            pre_pids = await self._async_query_listening_pids()
            cmd = build_chrome_launch_args(
                exe,
                cdp_port=self._cdp_port,
                profile_dir=self._profile_dir,
                start_url=start_url,
                keep_background_alive=self._keep_background_alive,
            )
            spawned = self._spawn_fn(cmd)
            self._launched_by_host = True
            if isinstance(spawned, tuple):
                pid, proc = spawned
                if isinstance(pid, int) and pid > 0:
                    self._owned_pids.add(pid)
                if proc is not None:
                    self._owned_procs.append(proc)

            total_wait = max(0.5, float(wait_timeout))
            deadline = float(self._clock.monotonic()) + total_wait
            wall_elapsed = 0.0
            while float(self._clock.monotonic()) < deadline and wall_elapsed < total_wait:
                try:
                    await discover_cdp_version(
                        self._cdp_http,
                        timeout=1.0,
                        http_client=self._http_client,
                    )
                    post_pids = await self._async_query_listening_pids()
                    self._owned_pids.update(post_pids - pre_pids)
                    return BrowserPreflightResult(
                        status="ready",
                        cdp_http=self._cdp_http,
                        cdp_port=self._cdp_port,
                        browser_name=pre.browser_name,
                        executable_path=pre.executable_path,
                        listening_pids=sorted(post_pids),
                        reason_code="launched",
                    )
                except (OoneBrowserError, OSError, TimeoutError):
                    before_mono = float(self._clock.monotonic())
                    await self._sleep_fn(0.25)
                    if float(self._clock.monotonic()) <= before_mono:
                        wall_elapsed += 0.25

            return BrowserPreflightResult(
                status="launch_timeout",
                cdp_http=self._cdp_http,
                cdp_port=self._cdp_port,
                browser_name=pre.browser_name,
                executable_path=pre.executable_path,
                reason_code="cdp_launch_timeout",
            )

    def _reap_owned_procs(self) -> None:
        still_running: list[subprocess.Popen[Any]] = []
        for proc in self._owned_procs:
            with suppress(Exception):
                if proc.poll() is None:
                    still_running.append(proc)
                    continue
                proc.wait(timeout=0)
        self._owned_procs = still_running

    async def _graceful_browser_close(
        self,
        session: RawCdpSession,
        target_pids: set[int],
        grace: float,
    ) -> None:
        with suppress(Exception):
            await session.send("Browser.close", timeout=min(1.5, grace) if grace > 0 else 0.5)
        with suppress(Exception):
            await session.close()

        deadline = float(self._clock.monotonic()) + grace
        wall_elapsed = 0.0
        while grace > 0 and float(self._clock.monotonic()) < deadline and wall_elapsed < grace:
            self._reap_owned_procs()
            alive_owned = [pid for pid in target_pids if await asyncio.to_thread(_is_pid_alive, pid)]
            if not alive_owned and not self._owned_procs:
                break
            before_mono = float(self._clock.monotonic())
            await self._sleep_fn(0.1)
            if float(self._clock.monotonic()) <= before_mono:
                wall_elapsed += 0.1

    async def _verify_shutdown_pids(
        self,
        target_pids: set[int],
        *,
        include_external: bool,
    ) -> tuple[set[int], set[int]]:
        in_memory_pids = {int(proc.pid) for proc in self._owned_procs if proc.pid}
        verified: set[int] = set()
        skipped: set[int] = set()
        for pid in sorted(target_pids):
            if pid in in_memory_pids:
                verified.add(pid)
                continue
            if not await asyncio.to_thread(_is_pid_alive, pid):
                continue
            matches = await asyncio.to_thread(
                verify_pid_matches_browser_profile,
                pid,
                profile_dir=self._profile_dir,
                cdp_port=self._cdp_port,
                allow_port_only=include_external,
                identity_fn=self._pid_identity_fn,
            )
            (verified if matches else skipped).add(pid)
        return verified, skipped

    async def _terminate_verified_pids(
        self,
        verified_pids: set[int],
        *,
        force: bool,
        grace: float,
    ) -> set[int]:
        terminated: set[int] = set()
        if not force:
            for proc in list(self._owned_procs):
                with suppress(Exception):
                    proc.terminate()
                    if proc.pid:
                        terminated.add(int(proc.pid))
            for pid in sorted(verified_pids):
                if await asyncio.to_thread(_is_pid_alive, pid):
                    await asyncio.to_thread(_signal_pid_sync, pid, force=False)
                    terminated.add(pid)
            term_wait = min(1.0, grace)
            if term_wait > 0 and (self._owned_procs or verified_pids):
                await self._sleep_fn(term_wait)
                self._reap_owned_procs()

        for proc in list(self._owned_procs):
            with suppress(Exception):
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=1.0)
                if proc.pid:
                    terminated.add(int(proc.pid))
        for pid in sorted(verified_pids):
            if await asyncio.to_thread(_is_pid_alive, pid):
                await asyncio.to_thread(_signal_pid_sync, pid, force=True)
                terminated.add(pid)
        return terminated

    async def shutdown(
        self,
        *,
        session: RawCdpSession | None = None,
        force: bool = False,
        include_external: bool = False,
        grace_seconds: float = 3.0,
    ) -> dict[str, Any]:
        """Gracefully shut down host-owned browser instances while preserving external browsers."""
        if not self._launched_by_host and not include_external:
            return {"closed": False, "reason": "external_browser_preserved", "terminated_pids": []}

        target_pids = set(self._owned_pids)
        if include_external:
            target_pids.update(await self._async_query_listening_pids())

        grace = max(0.0, float(grace_seconds))
        if not force and session is not None and session.is_connected:
            await self._graceful_browser_close(session, target_pids, grace)

        self._reap_owned_procs()
        verified_pids, skipped_unverified = await self._verify_shutdown_pids(
            target_pids, include_external=include_external
        )
        terminated = await self._terminate_verified_pids(verified_pids, force=force, grace=grace)

        self._owned_procs.clear()
        self._owned_pids.clear()
        self._launched_by_host = False

        if self._listening_pids_fn is not None:
            cleanup_orphan_singletons(
                self._profile_dir, self._cdp_port, listening_pids_fn=self._listening_pids_fn
            )
        else:
            await asyncio.to_thread(cleanup_orphan_singletons, self._profile_dir, self._cdp_port)

        return {
            "closed": True,
            "reason": "shutdown_complete",
            "terminated_pids": sorted(terminated),
            "skipped_unverified_pids": sorted(skipped_unverified),
        }
