"""Dual-mode browser session manager: attach existing user CDP ports or launch managed windows."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
import json
from pathlib import Path
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from .core.clock import Clock, DEFAULT_CLOCK
from .core.redaction import redact_text, redact_url
from .core.transport import (
    CdpWebSocket,
    RawCdpSession,
    discover_cdp_version,
    is_stale_target_session_error,
)
from .core.window_host import (
    ChromeWindowHost,
    find_free_loopback_port,
    find_profile_browser_processes,
    listening_pids_on_port,
    parse_cdp_port,
)
from .errors import (
    ActionTimeoutError,
    BrowserConnectionError,
    ErrorCode,
    InvalidArgsError,
    OoneBrowserError,
)
from .models import (
    DialogPolicy,
    OwnershipMode,
    ProfileState,
    TabInfo,
    ViewportMetrics,
    WindowVisibilityState,
)
from .paths import BrowserPaths
from .platform import ProfileProcessInfo
from .state_store import ProfileStateStore

DEFAULT_USER_PROBE_PORTS: tuple[int, ...] = (9222,)
DEFAULT_MANAGED_PORT: int = 9335

_PAGE_META_JS = """
(() => JSON.stringify({
  url: location.href || '',
  title: document.title || '',
  dpr: window.devicePixelRatio || 1,
  ready_state: document.readyState || '',
  scroll_x: Math.round(window.scrollX || window.pageXOffset || 0),
  scroll_y: Math.round(window.scrollY || window.pageYOffset || 0),
  viewport_w: Math.round(window.innerWidth || document.documentElement.clientWidth || 0),
  viewport_h: Math.round(window.innerHeight || document.documentElement.clientHeight || 0)
}))()
"""

_PAGE_FENCE_JS = """
(() => JSON.stringify({
  url: location.href || '',
  scroll_x: Math.round(window.scrollX || window.pageXOffset || 0),
  scroll_y: Math.round(window.scrollY || window.pageYOffset || 0),
  viewport_w: Math.round(window.innerWidth || document.documentElement.clientWidth || 0),
  viewport_h: Math.round(window.innerHeight || document.documentElement.clientHeight || 0)
}))()
"""

_DPR_JS = "(() => JSON.stringify({dpr: Number(window.devicePixelRatio || 1)}))()"


def build_url_fingerprint(url: str) -> str:
    """Return a sanitized origin + path + fragment fingerprint for stale-snapshot detection."""
    clean = redact_url(str(url or "").strip())
    if not clean:
        return ""
    try:
        sp = urlsplit(clean)
        path = (sp.path or "/").rstrip("/") or "/"
        frag = f"#{sp.fragment}" if sp.fragment else ""
        if sp.scheme and sp.netloc:
            return f"{sp.scheme.lower()}://{sp.netloc.lower()}{path}{frag}"
    except ValueError:
        pass
    return clean.rstrip("/").lower()


async def read_page_fence(
    session: RawCdpSession,
    *,
    timeout: float = 1.5,
) -> dict[str, Any]:
    """Read a lightweight live page-state fence (URL fingerprint, viewport, scroll) without Runtime.enable."""
    if not session.is_connected or not session.sid:
        return {}
    with suppress(Exception):
        raw = await session.evaluate_isolated(_PAGE_FENCE_JS, await_promise=False, timeout=timeout)
        if isinstance(raw, str) and raw.startswith("{"):
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                raw_url = str(parsed.get("url") or "")
                return {
                    "target_id": str(session.tab_id or ""),
                    "url": redact_url(raw_url),
                    "url_fingerprint": build_url_fingerprint(raw_url),
                    "scroll_x": float(parsed.get("scroll_x") or 0.0),
                    "scroll_y": float(parsed.get("scroll_y") or 0.0),
                    "viewport_w": float(parsed.get("viewport_w") or 0.0),
                    "viewport_h": float(parsed.get("viewport_h") or 0.0),
                }
    return {}


def _normalize_url_for_compare(url: str) -> str:
    return str(url or "").strip().rstrip("/").lower()


def _is_blank_url(url: str) -> bool:
    norm = _normalize_url_for_compare(url)
    return norm in {"", "about:blank", "chrome://newtab", "edge://newtab"}


async def _read_raw_page_meta(
    session: RawCdpSession,
    *,
    timeout: float = 3.0,
) -> dict[str, Any]:
    if not session.is_connected or not session.sid:
        return {}
    parsed: dict[str, Any] = {}
    with suppress(Exception):
        raw = await session.evaluate_isolated(_PAGE_META_JS, await_promise=False, timeout=timeout)
        candidate = json.loads(raw) if isinstance(raw, str) else {}
        if isinstance(candidate, dict):
            parsed = candidate
    if not parsed.get("url"):
        with suppress(Exception):
            tinfo = await session.get_target_info(timeout=min(2.0, timeout))
            if tinfo:
                parsed.setdefault("url", str(tinfo.get("url") or ""))
                parsed.setdefault("title", str(tinfo.get("title") or ""))
    return parsed


async def _wait_for_navigation_commit(
    session: RawCdpSession,
    *,
    expected_url: str,
    previous_url: str = "",
    timeout: float = 8.0,
    clock: Clock | None = None,
) -> dict[str, Any]:
    """Wait for a requested non-blank navigation to commit and report structured commit status."""
    clean_expected = str(expected_url or "").strip()
    if not clean_expected or clean_expected.lower() == "about:blank":
        return {"committed": True, "timed_out": False, "error_page": False, "ready_state": "complete", "current_url": clean_expected, "elapsed_seconds": 0.0}
    if not session.is_connected or not session.sid:
        return {"committed": False, "timed_out": True, "error_page": False, "ready_state": "", "current_url": "", "elapsed_seconds": 0.0}

    clk = clock or DEFAULT_CLOCK
    start_mono = float(clk.monotonic())
    total_wait = max(0.2, float(timeout))
    deadline = start_mono + total_wait
    wall_elapsed = 0.0
    norm_prev = _normalize_url_for_compare(previous_url)
    expect_url_change = bool(norm_prev) and norm_prev != _normalize_url_for_compare(clean_expected)
    committed_wall: float | None = None
    last_url = ""
    last_ready_state = ""

    while float(clk.monotonic()) < deadline and wall_elapsed < total_wait:
        meta = await _read_raw_page_meta(session, timeout=min(2.0, total_wait))
        cur_url = str(meta.get("url") or "").strip()
        ready_state = str(meta.get("ready_state") or "").strip().lower()
        cur_norm = _normalize_url_for_compare(cur_url)
        last_url = cur_url
        last_ready_state = ready_state
        elapsed = round(max(wall_elapsed, float(clk.monotonic()) - start_mono), 3)

        if cur_norm.startswith("chrome-error://"):
            return {
                "committed": False,
                "timed_out": False,
                "error_page": True,
                "ready_state": ready_state,
                "current_url": cur_url,
                "elapsed_seconds": elapsed,
            }

        committed = bool(cur_url) and cur_norm != "about:blank"
        if committed and expect_url_change and cur_norm == norm_prev:
            committed = False

        if committed:
            if not ready_state or ready_state == "complete":
                return {
                    "committed": True,
                    "timed_out": False,
                    "error_page": False,
                    "ready_state": ready_state or "complete",
                    "current_url": cur_url,
                    "elapsed_seconds": elapsed,
                }
            if committed_wall is None:
                committed_wall = wall_elapsed
            elif (wall_elapsed - committed_wall) >= 2.0 and ready_state == "interactive":
                return {
                    "committed": True,
                    "timed_out": False,
                    "error_page": False,
                    "ready_state": ready_state,
                    "current_url": cur_url,
                    "elapsed_seconds": elapsed,
                }

        before_mono = float(clk.monotonic())
        await asyncio.sleep(0.2)
        if float(clk.monotonic()) <= before_mono:
            wall_elapsed += 0.2

    elapsed = round(max(wall_elapsed, float(clk.monotonic()) - start_mono), 3)
    return {
        "committed": False,
        "timed_out": True,
        "error_page": False,
        "ready_state": last_ready_state,
        "current_url": last_url,
        "elapsed_seconds": elapsed,
    }


async def read_viewport_metrics(
    session: RawCdpSession,
    *,
    timeout: float = 4.0,
    include_dpr: bool = True,
) -> ViewportMetrics:
    """Read CSS layout viewport, real devicePixelRatio, and full content dimensions."""
    if not session.is_connected or not session.sid:
        return ViewportMetrics()
    try:
        res = await session.send("Page.getLayoutMetrics", session_id=session.sid, timeout=timeout)
    except (OoneBrowserError, OSError, TimeoutError):
        return ViewportMetrics()

    layout = res.get("cssLayoutViewport") or res.get("layoutViewport") or {}
    content = res.get("cssContentSize") or res.get("contentSize") or {}
    visual = res.get("cssVisualViewport") or res.get("visualViewport") or {}
    dpr = float(visual.get("scale") or 1.0)
    if include_dpr:
        with suppress(Exception):
            raw_dpr = await session.evaluate_isolated(
                _DPR_JS,
                await_promise=False,
                timeout=min(2.0, timeout),
            )
            if isinstance(raw_dpr, (int, float)) and float(raw_dpr) > 0:
                dpr = float(raw_dpr)
            elif isinstance(raw_dpr, str):
                parsed = json.loads(raw_dpr)
                if isinstance(parsed, dict) and float(parsed.get("dpr") or 0) > 0:
                    dpr = float(parsed["dpr"])
    return ViewportMetrics(
        width=float(layout.get("clientWidth") or 0.0),
        height=float(layout.get("clientHeight") or 0.0),
        device_scale_factor=dpr if dpr > 0 else 1.0,
        content_width=float(content.get("width") or layout.get("clientWidth") or 0.0),
        content_height=float(content.get("height") or layout.get("clientHeight") or 0.0),
    )


async def read_sanitized_page_info(
    session: RawCdpSession,
    *,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Read sanitized URL, title, viewport, and scroll position without enabling Runtime."""
    parsed, viewport = await asyncio.gather(
        _read_raw_page_meta(session, timeout=timeout),
        read_viewport_metrics(session, timeout=timeout, include_dpr=False),
    )
    url = str(parsed.get("url") or "")
    title = str(parsed.get("title") or "")
    dpr = float(parsed.get("dpr") or 1.0)
    if dpr > 0:
        viewport.device_scale_factor = dpr
    if viewport.width <= 0 and float(parsed.get("viewport_w") or 0) > 0:
        viewport.width = float(parsed["viewport_w"])
    if viewport.height <= 0 and float(parsed.get("viewport_h") or 0) > 0:
        viewport.height = float(parsed["viewport_h"])
    return {
        "url": redact_url(url),
        "url_fingerprint": build_url_fingerprint(url),
        "title": redact_text(title),
        "viewport": viewport.model_dump(),
        "scroll_x": float(parsed.get("scroll_x") or 0.0),
        "scroll_y": float(parsed.get("scroll_y") or 0.0),
    }


def _normalize_cdp_http(cdp_http: str | None, port: int | None) -> tuple[str | None, int | None]:
    if cdp_http and port is not None:
        parsed_port = parse_cdp_port(cdp_http, -1)
        if parsed_port != int(port):
            raise InvalidArgsError(
                f"Conflicting --cdp-http ({cdp_http}) and --port ({port})",
                details={"cdp_http": cdp_http, "port": port},
            )
    if cdp_http:
        clean = cdp_http.strip().rstrip("/")
        if not clean.startswith(("http://", "https://")):
            raise InvalidArgsError(f"Invalid --cdp-http URL: {cdp_http!r}")
        return clean, parse_cdp_port(clean, 9222)
    if port is not None:
        p = int(port)
        if p <= 0 or p > 65535:
            raise InvalidArgsError(f"Port must be between 1 and 65535, got {p}")
        return f"http://127.0.0.1:{p}", p
    return None, None


@dataclass(slots=True)
class _WarmSessionEntry:
    cdp_http: str
    cdp_port: int
    session: RawCdpSession
    last_used_mono: float


class SessionManager:
    """Manages Scheme A browser resolution (reuse -> attach user port -> launch managed)."""

    def __init__(
        self,
        paths: BrowserPaths,
        *,
        clock: Clock | None = None,
        ws_factory: Callable[[str, float], Awaitable[CdpWebSocket]] | None = None,
        http_client: httpx.AsyncClient | None = None,
        window_host_factory: Callable[..., ChromeWindowHost] | None = None,
        listening_pids_fn: Callable[[int], set[int]] | None = None,
        free_port_fn: Callable[[], int | None] | None = None,
        profile_processes_fn: Callable[[Path], list[ProfileProcessInfo]] | None = None,
        probe_ports: Sequence[int] = DEFAULT_USER_PROBE_PORTS,
        command_timeout: float = 20.0,
        keep_warm_sessions: bool = False,
    ) -> None:
        self._paths = paths
        self._clock: Clock = clock or DEFAULT_CLOCK
        self._ws_factory = ws_factory
        self._owns_http_client = http_client is None and bool(keep_warm_sessions)
        self._http_client = (
            http_client
            if http_client is not None
            else (httpx.AsyncClient(trust_env=False, timeout=4.0) if keep_warm_sessions else None)
        )
        self._window_host_factory = window_host_factory
        self._listening_pids_fn = listening_pids_fn
        self._free_port_fn = free_port_fn
        self._profile_processes_fn = profile_processes_fn
        self._keep_warm_sessions = bool(keep_warm_sessions)
        self._warm_sessions: dict[str, _WarmSessionEntry] = {}
        self._probe_ports: tuple[int, ...] = tuple(int(p) for p in probe_ports if int(p) > 0)
        self._command_timeout = float(command_timeout)

    def make_store(self, profile: str) -> ProfileStateStore:
        self._paths.ensure_profile_dirs(profile)
        return ProfileStateStore(
            self._paths.state_db_path(profile),
            profile=profile,
            clock=self._clock,
        )

    def make_session(self, cdp_http: str) -> RawCdpSession:
        return RawCdpSession(
            cdp_http,
            ws_factory=self._ws_factory,
            http_client=self._http_client,
            command_timeout=self._command_timeout,
            clock=self._clock,
        )

    def make_window_host(
        self,
        *,
        profile: str,
        cdp_http: str,
        chrome_exe: Path | str | None = None,
        owned_pids: Sequence[int] = (),
        launched_by_host: bool = False,
    ) -> ChromeWindowHost:
        profile_dir = self._paths.chrome_profile_dir(profile)
        if self._window_host_factory is not None:
            return self._window_host_factory(
                cdp_http=cdp_http,
                profile_dir=profile_dir,
                chrome_exe=chrome_exe,
                initial_owned_pids=owned_pids,
                launched_by_host=launched_by_host,
                http_client=self._http_client,
                clock=self._clock,
            )
        return ChromeWindowHost(
            cdp_http=cdp_http,
            profile_dir=profile_dir,
            chrome_exe=chrome_exe,
            initial_owned_pids=owned_pids,
            launched_by_host=launched_by_host,
            listening_pids_fn=self._listening_pids_fn,
            free_port_fn=self._free_port_fn,
            http_client=self._http_client,
            clock=self._clock,
        )

    async def _is_cdp_reachable(
        self,
        cdp_http: str,
        *,
        timeout: float = 1.2,
        retries: int = 1,
    ) -> bool:
        attempts = max(1, int(retries))
        for idx in range(attempts):
            try:
                await discover_cdp_version(cdp_http, timeout=timeout, http_client=self._http_client)
                return True
            except (OoneBrowserError, OSError, TimeoutError):
                if idx + 1 < attempts:
                    await asyncio.sleep(0.35)
        return False

    async def _find_profile_processes(self, profile_dir: Path) -> list[ProfileProcessInfo]:
        if self._profile_processes_fn is not None:
            return list(self._profile_processes_fn(profile_dir))
        return await asyncio.to_thread(find_profile_browser_processes, profile_dir)

    async def collect_runtime_counts(
        self,
        session: RawCdpSession,
        host: ChromeWindowHost,
    ) -> tuple[int, int]:
        """Return `(page_tab_count, window_count)` for observability and tab guardrails."""
        page_count = 0
        with suppress(Exception):
            page_count = len(await session.get_page_targets())
        win_count = 0
        with suppress(Exception):
            win_count = await host.async_count_visible_windows(session=session)
        return page_count, win_count

    @staticmethod
    def _assert_url_new_tab_allowed(
        pages: list[dict[str, Any]],
        *,
        allow_url_new_tab: bool,
        command: str,
    ) -> None:
        """Guard against non-human programmatic URL new-tab creation while an active page exists."""
        if allow_url_new_tab:
            return
        non_blank_pages = [p for p in pages if not _is_blank_url(str(p.get("url") or ""))]
        if non_blank_pages:
            raise OoneBrowserError(
                ErrorCode.NEW_TAB_BLOCKED,
                "Blocked programmatic URL new-tab creation while an active page is already open. "
                "Navigate naturally by clicking links in-page, or explicitly pass --allow-url-new-tab.",
                details={"command": command, "existing_page_tabs": len(pages)},
                recoverable=False,
            )

    async def _query_listening_pids(self, port: int) -> set[int]:
        if self._listening_pids_fn is not None:
            return set(self._listening_pids_fn(port))
        return await asyncio.to_thread(listening_pids_on_port, port)

    def _allocate_free_port(self) -> int | None:
        if self._free_port_fn is not None:
            return self._free_port_fn()
        return find_free_loopback_port()

    async def _pick_managed_port(self, state: ProfileState) -> int:
        # 1. Reuse existing managed profile port if it is free.
        if state.ownership == "managed" and state.cdp_port > 0:
            if not await self._query_listening_pids(state.cdp_port):
                return state.cdp_port
        # 2. Prefer an unpredictable high free loopback port over well-known fixed ports (9222/9335).
        allocated = self._allocate_free_port()
        if allocated is not None and not await self._query_listening_pids(allocated):
            return allocated
        if not await self._query_listening_pids(DEFAULT_MANAGED_PORT):
            return DEFAULT_MANAGED_PORT
        raise BrowserConnectionError(
            "Could not allocate a free local loopback port for managed browser.",
            code=ErrorCode.PORT_CONFLICT,
        )

    async def start(
        self,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        url: str | None = None,
        attach_only: bool = False,
        managed_only: bool = False,
        browser_exe: str | None = None,
        wait_timeout: float = 10.0,
        new_tab: bool = False,
        allow_url_new_tab: bool = False,
    ) -> tuple[dict[str, Any], WindowVisibilityState, OwnershipMode]:
        """Scheme A start: reuse profile instance -> profile single-instance guard -> probe -> launch managed."""
        if attach_only and managed_only:
            raise InvalidArgsError("Cannot specify both --attach and --managed.")

        store = self.make_store(profile)
        state = store.load_state()
        explicit_http, explicit_port = _normalize_cdp_http(cdp_http, port)
        profile_dir = self._paths.chrome_profile_dir(profile)

        resolved_http: str | None = None
        resolved_port: int = 0
        ownership: OwnershipMode = "none"
        owned_pids: list[int] = []
        launched_new = False
        reused_existing = False
        browser_name: str | None = None

        if explicit_http is not None and explicit_port is not None:
            if await self._is_cdp_reachable(explicit_http, retries=2):
                if managed_only and not (
                    state.ownership == "managed" and state.cdp_port == explicit_port
                ):
                    # Also allow if this port belongs to a live Chrome holding our own profile_dir.
                    live_procs = await self._find_profile_processes(profile_dir)
                    owns_port = any(p.cdp_port == explicit_port for p in live_procs)
                    if not owns_port:
                        raise BrowserConnectionError(
                            f"Port {explicit_port} is already served by an external browser; omit --managed to attach.",
                            code=ErrorCode.PORT_CONFLICT,
                            details={"cdp_port": explicit_port},
                        )
                    ownership = "managed"
                    owned_pids = sorted({p.pid for p in live_procs})
                elif state.ownership == "managed" and state.cdp_port == explicit_port:
                    ownership = "managed"
                    owned_pids = list(state.owned_pids)
                else:
                    ownership = "external"
                    owned_pids = []
                resolved_http = explicit_http
                resolved_port = explicit_port
                reused_existing = True
            else:
                if attach_only:
                    raise BrowserConnectionError(
                        f"No reachable CDP browser found at {explicit_http}.",
                        code=ErrorCode.BROWSER_NOT_RUNNING,
                        details={"cdp_http": explicit_http, "cdp_port": explicit_port},
                    )
                resolved_http = explicit_http
                resolved_port = explicit_port
        else:
            # 1) Reuse this profile's previously recorded active instance if still alive (with brief retry).
            if state.cdp_http and state.cdp_port > 0:
                allow_saved = not (managed_only and state.ownership == "external")
                if allow_saved and await self._is_cdp_reachable(state.cdp_http, retries=2):
                    resolved_http = state.cdp_http
                    resolved_port = state.cdp_port
                    ownership = state.ownership if state.ownership != "none" else "external"
                    owned_pids = list(state.owned_pids) if ownership == "managed" else []
                    reused_existing = True

            # 2) Scheme A: probe common local user debug ports (e.g. 9222) unless --managed is forced.
            if resolved_http is None and not managed_only:
                for probe_port in self._probe_ports:
                    candidate_http = f"http://127.0.0.1:{probe_port}"
                    if await self._is_cdp_reachable(candidate_http, retries=1):
                        resolved_http = candidate_http
                        resolved_port = probe_port
                        ownership = "external"
                        owned_pids = []
                        reused_existing = True
                        break

            if resolved_http is None and attach_only:
                raise BrowserConnectionError(
                    "No running browser with local CDP debugging was found. Enable local debugging "
                    "in Chrome (e.g. chrome://inspect/#remote-debugging or --remote-debugging-port=9222) "
                    "or run `oone-browser start` without --attach to launch a managed browser.",
                    code=ErrorCode.BROWSER_NOT_RUNNING,
                    details={"probed_ports": list(self._probe_ports)},
                )

            # 3) Profile-level single-instance check BEFORE allocating any port or launching Chrome.
            if resolved_http is None:
                live_procs = await self._find_profile_processes(profile_dir)
                if live_procs:
                    for proc_info in live_procs:
                        if proc_info.cdp_port and await self._is_cdp_reachable(
                            f"http://127.0.0.1:{proc_info.cdp_port}",
                            retries=2,
                        ):
                            resolved_port = proc_info.cdp_port
                            resolved_http = f"http://127.0.0.1:{resolved_port}"
                            ownership = "managed"
                            owned_pids = sorted({p.pid for p in live_procs})
                            reused_existing = True
                            break
                    if not reused_existing:
                        raise BrowserConnectionError(
                            f"Profile '{profile}' chrome-profile is already locked by running browser PID(s) "
                            f"{[p.pid for p in live_procs]} without a reachable CDP port. "
                            "Close that window or run `oone-browser stop --force` before relaunching.",
                            code=ErrorCode.PORT_CONFLICT,
                            details={
                                "profile": profile,
                                "existing_pids": [p.pid for p in live_procs],
                                "existing_ports": [p.cdp_port for p in live_procs if p.cdp_port],
                            },
                        )

            # 4) Fallback: allocate free local port and launch a normal-window managed browser.
            if resolved_http is None:
                resolved_port = await self._pick_managed_port(state)
                resolved_http = f"http://127.0.0.1:{resolved_port}"

        # Final single-instance safeguard for explicit --port when launching a managed browser:
        # never spawn a 2nd Chrome process against an already-locked `--user-data-dir` (prevents ProcessSingleton extra tab/window!).
        if not reused_existing:
            live_procs = await self._find_profile_processes(profile_dir)
            if live_procs:
                existing_ports = [p.cdp_port for p in live_procs if p.cdp_port]
                raise BrowserConnectionError(
                    f"Managed profile '{profile}' is already running (PIDs {[p.pid for p in live_procs]}, "
                    f"port(s) {existing_ports or ['unknown']}). Refusing to spawn a duplicate browser window "
                    f"on port {resolved_port}; omit --port to reuse the active instance or run `oone-browser stop` first.",
                    code=ErrorCode.PORT_CONFLICT,
                    details={
                        "profile": profile,
                        "existing_pids": [p.pid for p in live_procs],
                        "existing_ports": existing_ports,
                        "requested_port": resolved_port,
                    },
                )

        host = self.make_window_host(
            profile=profile,
            cdp_http=resolved_http,
            chrome_exe=browser_exe,
            owned_pids=owned_pids,
            launched_by_host=(ownership == "managed"),
        )

        if not reused_existing:
            res = await host.ensure_running_detailed(
                start_url=url or "about:blank",
                allow_launch=True,
                wait_timeout=wait_timeout,
            )
            if res.status == "browser_missing":
                raise BrowserConnectionError(
                    "No Chromium-family browser (Chrome, Edge, Brave, Chromium) was found.",
                    code=ErrorCode.BROWSER_MISSING,
                    details=res.model_dump(),
                    recoverable=False,
                )
            if res.status == "port_conflict":
                raise BrowserConnectionError(
                    f"Port {res.cdp_port} is already occupied by a non-CDP process.",
                    code=ErrorCode.PORT_CONFLICT,
                    details=res.model_dump(),
                )
            if res.status != "ready":
                raise BrowserConnectionError(
                    f"Browser failed to become ready on {res.cdp_http} ({res.reason_code}).",
                    code=ErrorCode.LAUNCH_TIMEOUT,
                    details=res.model_dump(),
                )
            ownership = "managed"
            owned_pids = sorted(host.owned_pids)
            launched_new = res.reason_code == "launched"
            browser_name = res.browser_name

        # Attach to an appropriate tab and record sanitized page metadata.
        async with self.make_session(resolved_http) as session:
            target_id: str | None = None
            navigated = False
            previous_url = ""
            if new_tab:
                if url and not _is_blank_url(url):
                    pages_before = await session.get_page_targets()
                    self._assert_url_new_tab_allowed(
                        pages_before,
                        allow_url_new_tab=allow_url_new_tab,
                        command="start",
                    )
                target_id = await session.open_tab(url or "about:blank", background=True)
                navigated = bool(url)
            elif ownership == "external" and url and not state.active_target_id:
                # Preserve user's active tabs when first attaching to an external browser with --url.
                target_id = await session.open_tab(url, background=True)
                navigated = True
            else:
                preferred = state.active_target_id if state.cdp_port == resolved_port else None
                await session.ensure_single_tab(
                    preferred_target_id=preferred,
                    fallback_url=url or "about:blank",
                    background=True,
                )
                target_id = session.tab_id
                if url:
                    if launched_new:
                        navigated = True
                    else:
                        previous_url = str((await _read_raw_page_meta(session, timeout=1.5)).get("url") or "")
                        lease = store.acquire_suppression_lease(reason="start_navigate", ttl_seconds=30.0)
                        try:
                            await session.navigate(url)
                            navigated = True
                        finally:
                            store.release_suppression_lease(lease, trailing_seconds=1.5)

            nav_commit: dict[str, Any] | None = None
            if navigated and url and url.strip().lower() != "about:blank":
                nav_commit = await _wait_for_navigation_commit(
                    session,
                    expected_url=url,
                    previous_url=previous_url,
                    timeout=min(max(1.0, float(wait_timeout)), 10.0),
                    clock=self._clock,
                )

            page_info = await read_sanitized_page_info(session)
            visibility = await host.async_get_window_visibility_state(session=session)
            page_tab_count, window_count = await self.collect_runtime_counts(session, host)

        store.update_session(
            cdp_http=resolved_http,
            cdp_port=resolved_port,
            ownership=ownership,
            active_target_id=target_id,
            owned_pids=owned_pids,
        )

        data: dict[str, Any] = {
            "cdp_http": resolved_http,
            "cdp_port": resolved_port,
            "ownership": ownership,
            "launched_new": launched_new,
            "reused_existing": reused_existing,
            "browser_name": browser_name,
            "target_id": target_id,
            "navigated": navigated,
            "visibility": visibility,
            "page_tab_count": page_tab_count,
            "window_count": window_count,
            **page_info,
        }
        if nav_commit is not None:
            data["navigation_committed"] = bool(nav_commit["committed"])
            if nav_commit["timed_out"]:
                data["navigation_timed_out"] = True
            if nav_commit["error_page"]:
                data["navigation_error_page"] = True
        return data, visibility, ownership

    async def resolve_active_endpoint(
        self,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
    ) -> tuple[ProfileStateStore, ProfileState, str, int, OwnershipMode]:
        """Resolve an already-running browser endpoint from explicit args or persisted state."""
        store = self.make_store(profile)
        state = store.load_state()
        explicit_http, explicit_port = _normalize_cdp_http(cdp_http, port)
        target_http = explicit_http or state.cdp_http
        target_port = explicit_port or state.cdp_port

        if not target_http or target_port <= 0:
            raise BrowserConnectionError(
                f"Profile '{profile}' is not attached to any browser. Run `oone-browser start` first.",
                code=ErrorCode.BROWSER_NOT_RUNNING,
                details={"profile": profile},
            )
        if not await self._is_cdp_reachable(target_http):
            raise BrowserConnectionError(
                f"Browser CDP endpoint {target_http} is not reachable. Run `oone-browser start`.",
                code=ErrorCode.BROWSER_NOT_RUNNING,
                details={"profile": profile, "cdp_http": target_http, "cdp_port": target_port},
            )
        ownership: OwnershipMode = (
            state.ownership
            if state.cdp_port == target_port and state.ownership != "none"
            else "external"
        )
        return store, state, target_http, target_port, ownership

    async def open_attached_session(
        self,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
    ) -> tuple[ProfileStateStore, ProfileState, ChromeWindowHost, RawCdpSession, OwnershipMode]:
        """Connect to the active browser, attach the bound tab, and restore cursor state."""
        store, state, target_http, target_port, ownership = await self.resolve_active_endpoint(
            profile=profile,
            cdp_http=cdp_http,
            port=port,
        )
        host = self.make_window_host(
            profile=profile,
            cdp_http=target_http,
            owned_pids=state.owned_pids if ownership == "managed" else (),
            launched_by_host=(ownership == "managed"),
        )
        session = self.make_session(target_http)
        await session.connect()
        try:
            preferred = state.active_target_id if state.cdp_port == target_port else None
            await session.ensure_single_tab(preferred_target_id=preferred, background=True)
            if state.cursor_x is not None and state.cursor_y is not None:
                session.cursor_pos = (float(state.cursor_x), float(state.cursor_y))
            if session.tab_id and session.tab_id != state.active_target_id:
                store.update_session(
                    cdp_http=target_http,
                    cdp_port=target_port,
                    ownership=ownership,
                    active_target_id=session.tab_id,
                )
        except Exception:
            await session.close()
            raise
        return store, state, host, session, ownership

    async def invalidate_warm_session(self, profile: str) -> None:
        """Close and evict any cached warm CDP session for `profile`."""
        entry = self._warm_sessions.pop(profile, None)
        if entry is not None:
            with suppress(Exception):
                await entry.session.close()

    async def close_warm_sessions(self) -> None:
        """Close all cached warm CDP sessions and owned HTTP client cleanly."""
        for profile in list(self._warm_sessions.keys()):
            await self.invalidate_warm_session(profile)
        if self._owns_http_client and self._http_client is not None:
            with suppress(Exception):
                await self._http_client.aclose()
            self._http_client = None

    def _is_warm_session_healthy(self, session: RawCdpSession) -> bool:
        if not session.is_connected or not session.sid:
            return False
        reader = getattr(session, "_reader_task", None)
        if reader is not None and reader.done():
            return False
        return True

    @asynccontextmanager
    async def attached_session(
        self,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        dialog_policy: DialogPolicy | None = None,
    ) -> AsyncIterator[tuple[ProfileStateStore, ProfileState, ChromeWindowHost, RawCdpSession, OwnershipMode]]:
        """Acquire a warm reusable CDP session (when enabled) with automatic self-healing on disconnect."""
        if not self._keep_warm_sessions:
            opened = await self.open_attached_session(
                profile=profile,
                cdp_http=cdp_http,
                port=port,
            )
            session = opened[3]
            session.set_dialog_policy(dialog_policy or "dismiss")
            page_retained = False
            with suppress(Exception):
                await session.retain_page_domain()
                page_retained = True
            try:
                yield opened
            finally:
                if page_retained and session.is_connected and session.sid:
                    with suppress(Exception):
                        await session.release_page_domain()
                await session.close()
            return

        store = self.make_store(profile)
        state = store.load_state()
        explicit_http, explicit_port = _normalize_cdp_http(cdp_http, port)
        desired_http = explicit_http or state.cdp_http
        desired_port = explicit_port or state.cdp_port

        entry = self._warm_sessions.get(profile)
        warm_session: RawCdpSession | None = None
        if (
            entry is not None
            and desired_http
            and entry.cdp_http == desired_http
            and entry.cdp_port == desired_port
            and self._is_warm_session_healthy(entry.session)
        ):
            warm_session = entry.session
            preferred = state.active_target_id if state.cdp_port == desired_port else None
            if preferred and warm_session.tab_id != preferred:
                try:
                    await warm_session.attach_target_id(preferred)
                except Exception:
                    await self.invalidate_warm_session(profile)
                    warm_session = None

        if warm_session is not None:
            ownership: OwnershipMode = (
                state.ownership
                if state.cdp_port == desired_port and state.ownership != "none"
                else "external"
            )
            host = self.make_window_host(
                profile=profile,
                cdp_http=desired_http,
                owned_pids=state.owned_pids if ownership == "managed" else (),
                launched_by_host=(ownership == "managed"),
            )
            if warm_session.cursor_pos is None and state.cursor_x is not None and state.cursor_y is not None:
                warm_session.cursor_pos = (float(state.cursor_x), float(state.cursor_y))
            warm_session.set_dialog_policy(dialog_policy or "dismiss")
            page_retained = False
            with suppress(Exception):
                await warm_session.retain_page_domain()
                page_retained = True
            try:
                yield (store, state, host, warm_session, ownership)
            except Exception as exc:
                if (
                    isinstance(exc, BrowserConnectionError)
                    or is_stale_target_session_error(exc)
                    or not self._is_warm_session_healthy(warm_session)
                ):
                    await self.invalidate_warm_session(profile)
                raise
            else:
                if self._is_warm_session_healthy(warm_session):
                    entry_cur = self._warm_sessions.get(profile)
                    if entry_cur is not None and entry_cur.session is warm_session:
                        entry_cur.last_used_mono = time.monotonic()
                else:
                    await self.invalidate_warm_session(profile)
            finally:
                if page_retained and warm_session.is_connected and warm_session.sid:
                    with suppress(Exception):
                        await warm_session.release_page_domain()
            return

        if entry is not None:
            await self.invalidate_warm_session(profile)

        store, state, host, fresh_session, ownership = await self.open_attached_session(
            profile=profile,
            cdp_http=cdp_http,
            port=port,
        )
        self._warm_sessions[profile] = _WarmSessionEntry(
            cdp_http=fresh_session.cdp_http,
            cdp_port=host.cdp_port,
            session=fresh_session,
            last_used_mono=time.monotonic(),
        )
        fresh_session.set_dialog_policy(dialog_policy or "dismiss")
        page_retained = False
        with suppress(Exception):
            await fresh_session.retain_page_domain()
            page_retained = True
        try:
            yield (store, state, host, fresh_session, ownership)
        except Exception as exc:
            if (
                isinstance(exc, BrowserConnectionError)
                or is_stale_target_session_error(exc)
                or not self._is_warm_session_healthy(fresh_session)
            ):
                await self.invalidate_warm_session(profile)
            raise
        else:
            if self._is_warm_session_healthy(fresh_session):
                entry_cur = self._warm_sessions.get(profile)
                if entry_cur is not None and entry_cur.session is fresh_session:
                    entry_cur.last_used_mono = time.monotonic()
            else:
                await self.invalidate_warm_session(profile)
        finally:
            if page_retained and fresh_session.is_connected and fresh_session.sid:
                with suppress(Exception):
                    await fresh_session.release_page_domain()

    async def status(
        self,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
    ) -> tuple[dict[str, Any], WindowVisibilityState, OwnershipMode]:
        """Pure read-only status probe: never launches browsers, opens tabs, or mutates state."""
        store = self.make_store(profile)
        state = store.load_state()
        explicit_http, explicit_port = _normalize_cdp_http(cdp_http, port)
        target_http = explicit_http or state.cdp_http
        target_port = explicit_port or state.cdp_port
        suppressed, supp_rem = store.is_suppressed_now()

        if not target_http or target_port <= 0 or not await self._is_cdp_reachable(target_http):
            return (
                {
                    "running": False,
                    "cdp_http": target_http,
                    "cdp_port": target_port,
                    "ownership": state.ownership,
                    "visibility": "unknown",
                    "target_id": state.active_target_id,
                    "url": "",
                    "title": "",
                    "viewport": ViewportMetrics().model_dump(),
                    "page_tab_count": 0,
                    "window_count": 0,
                    "suppressed": suppressed,
                    "suppression_remaining_seconds": supp_rem,
                    "control_status": state.control_status,
                    "control_reason": state.control_reason,
                    "pacing": state.pacing.model_dump(),
                },
                "unknown",
                state.ownership,
            )

        ownership: OwnershipMode = (
            state.ownership
            if state.cdp_port == target_port and state.ownership != "none"
            else "external"
        )
        host = self.make_window_host(
            profile=profile,
            cdp_http=target_http,
            owned_pids=state.owned_pids if ownership == "managed" else (),
            launched_by_host=(ownership == "managed"),
        )
        async with self.make_session(target_http) as session:
            pages = await session.get_page_targets()
            page_tab_count = len(pages)
            preferred = state.active_target_id if state.cdp_port == target_port else None
            chosen_id: str | None = None
            if preferred and any(str(t.get("targetId") or "") == preferred for t in pages):
                chosen_id = preferred
            else:
                for t in pages:
                    u = str(t.get("url") or "")
                    if not u.startswith(("devtools://", "chrome-extension://")) and t.get("targetId"):
                        chosen_id = str(t["targetId"])
                        break

            if chosen_id is not None:
                with suppress(Exception):
                    await session.attach_target_id(chosen_id)
                page_info = await read_sanitized_page_info(session)
            else:
                page_info = {"url": "", "title": "", "viewport": ViewportMetrics().model_dump()}

            visibility = await host.async_get_window_visibility_state(session=session)
            window_count = await host.async_count_visible_windows(session=session)
            target_id = session.tab_id or chosen_id

        data: dict[str, Any] = {
            "running": True,
            "cdp_http": target_http,
            "cdp_port": target_port,
            "ownership": ownership,
            "visibility": visibility,
            "target_id": target_id,
            **page_info,
            "page_tab_count": page_tab_count,
            "window_count": window_count,
            "suppressed": suppressed,
            "suppression_remaining_seconds": supp_rem,
            "control_status": state.control_status,
            "control_reason": state.control_reason,
            "pacing": state.pacing.model_dump(),
        }
        return data, visibility, ownership

    async def show(
        self,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
    ) -> tuple[dict[str, Any], WindowVisibilityState, OwnershipMode]:
        """Explicitly bring the browser window & bound tab to foreground for user handoff."""
        _store, _state, host, session, ownership = await self.open_attached_session(
            profile=profile,
            cdp_http=cdp_http,
            port=port,
        )
        try:
            res = await host.bring_to_front(session=session)
            visibility = await host.async_get_window_visibility_state(session=session)
            if visibility == "unknown" and res.get("ok"):
                visibility = "visible_foreground"
            return (
                {
                    "shown": bool(res.get("ok")),
                    "target_id": session.tab_id,
                    "visibility": visibility,
                },
                visibility,
                ownership,
            )
        finally:
            await session.close()

    async def stop(
        self,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        force: bool = False,
        include_external: bool = False,
    ) -> tuple[dict[str, Any], WindowVisibilityState, OwnershipMode]:
        """Gracefully close managed browser instances; disconnect safely from external browsers."""
        store = self.make_store(profile)
        state = store.load_state()
        explicit_http, explicit_port = _normalize_cdp_http(cdp_http, port)
        target_http = explicit_http or state.cdp_http
        target_port = explicit_port or state.cdp_port

        if not target_http or target_port <= 0:
            await self.invalidate_warm_session(profile)
            store.clear_session()
            return (
                {"closed": False, "detached": True, "reason": "not_running", "terminated_pids": []},
                "unknown",
                "none",
            )

        ownership: OwnershipMode = (
            state.ownership
            if state.cdp_port == target_port and state.ownership != "none"
            else "external"
        )
        host = self.make_window_host(
            profile=profile,
            cdp_http=target_http,
            owned_pids=state.owned_pids if ownership == "managed" else (),
            launched_by_host=(ownership == "managed"),
        )
        session: RawCdpSession | None = None
        if await self._is_cdp_reachable(target_http):
            session = self.make_session(target_http)
            with suppress(Exception):
                await session.connect(timeout=2.0)

        try:
            shutdown_res = await host.shutdown(
                session=session,
                force=force,
                include_external=include_external,
            )
        finally:
            if session is not None:
                with suppress(Exception):
                    await session.close()

        await self.invalidate_warm_session(profile)
        store.clear_session()
        return (
            {
                "closed": bool(shutdown_res.get("closed")),
                "detached": True,
                "previous_ownership": ownership,
                "reason": str(shutdown_res.get("reason") or ""),
                "terminated_pids": list(shutdown_res.get("terminated_pids") or []),
                "skipped_unverified_pids": list(shutdown_res.get("skipped_unverified_pids") or []),
            },
            "unknown",
            "none",
        )

    async def list_tabs(
        self,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
    ) -> tuple[dict[str, Any], WindowVisibilityState, OwnershipMode]:
        """Pure read-only list of open page targets without opening fallback tabs or mutating state."""
        _store, state, target_http, target_port, ownership = await self.resolve_active_endpoint(
            profile=profile,
            cdp_http=cdp_http,
            port=port,
        )
        host = self.make_window_host(
            profile=profile,
            cdp_http=target_http,
            owned_pids=state.owned_pids if ownership == "managed" else (),
            launched_by_host=(ownership == "managed"),
        )
        async with self.make_session(target_http) as session:
            targets = await session.get_page_targets()
            active_id = state.active_target_id if state.cdp_port == target_port else None
            tabs = [
                TabInfo(
                    target_id=str(t.get("targetId") or ""),
                    title=redact_text(str(t.get("title") or "")),
                    url=redact_url(str(t.get("url") or "")),
                    is_active=(str(t.get("targetId") or "") == active_id),
                ).model_dump()
                for t in targets
                if t.get("targetId")
            ]
            visibility = await host.async_get_window_visibility_state(session=session)
            window_count = await host.async_count_visible_windows(session=session)
            return (
                {
                    "active_target_id": active_id,
                    "page_tab_count": len(tabs),
                    "window_count": window_count,
                    "tabs": tabs,
                },
                visibility,
                ownership,
            )

    async def select_tab(
        self,
        target_id: str,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
    ) -> tuple[dict[str, Any], WindowVisibilityState, OwnershipMode]:
        """Switch bound target tab in state store without forcing OS window focus."""
        store, _state, target_http, target_port, ownership = await self.resolve_active_endpoint(
            profile=profile,
            cdp_http=cdp_http,
            port=port,
        )
        host = self.make_window_host(
            profile=profile,
            cdp_http=target_http,
            launched_by_host=(ownership == "managed"),
        )
        async with self.make_session(target_http) as session:
            attached_id = await session.attach_target_id(target_id)
            # Wake Chrome's tab compositor inside the tab strip so subsequent screenshots/reads never stall.
            with suppress(Exception):
                await session.activate_tab()
            page_info, visibility, (page_tab_count, window_count) = await asyncio.gather(
                read_sanitized_page_info(session),
                host.async_get_window_visibility_state(session=session),
                self.collect_runtime_counts(session, host),
            )

        store.update_session(
            cdp_http=target_http,
            cdp_port=target_port,
            ownership=ownership,
            active_target_id=attached_id,
        )
        return (
            {
                "target_id": attached_id,
                "page_tab_count": page_tab_count,
                "window_count": window_count,
                **page_info,
            },
            visibility,
            ownership,
        )

    async def navigate(
        self,
        url: str,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        new_tab: bool = False,
        allow_url_new_tab: bool = False,
        wait_seconds: float = 0.0,
        wait_timeout: float = 8.0,
        quiet_tail_seconds: float = 2.0,
        dialog_policy: DialogPolicy | None = None,
    ) -> tuple[dict[str, Any], WindowVisibilityState, OwnershipMode]:
        """Navigate bound tab (or a guarded new tab) and verify commit instead of silently succeeding on timeout."""
        clean_url = str(url or "").strip()
        if not clean_url:
            raise InvalidArgsError("Navigation URL must be non-empty.")

        store, _state, host, session, ownership = await self.open_attached_session(
            profile=profile,
            cdp_http=cdp_http,
            port=port,
        )
        session.set_dialog_policy(dialog_policy or "dismiss")
        with suppress(Exception):
            await session.retain_page_domain()
        lease = store.acquire_suppression_lease(reason="navigate", ttl_seconds=60.0)
        try:
            previous_url = ""
            if new_tab:
                pages_before = await session.get_page_targets()
                self._assert_url_new_tab_allowed(
                    pages_before,
                    allow_url_new_tab=allow_url_new_tab,
                    command="navigate",
                )
                new_tid = await session.open_tab(clean_url, background=True)
                store.update_session(active_target_id=new_tid)
            else:
                previous_url = str((await _read_raw_page_meta(session, timeout=1.5)).get("url") or "")
                await session.navigate(clean_url)
            store.clear_snapshot()
            commit_info = await _wait_for_navigation_commit(
                session,
                expected_url=clean_url,
                previous_url=previous_url,
                timeout=max(0.2, float(wait_timeout)),
                clock=self._clock,
            )
            if commit_info["error_page"]:
                cur_redacted = redact_url(str(commit_info.get("current_url") or ""))
                raise ActionTimeoutError(
                    f"Navigation to {redact_url(clean_url)} landed on a browser error page ({cur_redacted}).",
                    code=ErrorCode.ACTION_TIMEOUT,
                    details={
                        "requested_url": redact_url(clean_url),
                        "current_url": cur_redacted,
                        "committed": False,
                        "timed_out": False,
                        "error_page": True,
                        "elapsed_seconds": commit_info["elapsed_seconds"],
                    },
                )
            if commit_info["timed_out"]:
                cur_redacted = redact_url(str(commit_info.get("current_url") or ""))
                raise ActionTimeoutError(
                    f"Navigation to {redact_url(clean_url)} timed out after {float(wait_timeout):.1f}s without committing "
                    f"(current: {cur_redacted or 'unknown'}, ready_state={commit_info['ready_state'] or 'unknown'}).",
                    code=ErrorCode.ACTION_TIMEOUT,
                    details={
                        "requested_url": redact_url(clean_url),
                        "current_url": cur_redacted,
                        "ready_state": str(commit_info.get("ready_state") or ""),
                        "committed": False,
                        "timed_out": True,
                        "error_page": False,
                        "elapsed_seconds": commit_info["elapsed_seconds"],
                    },
                )
            if wait_seconds > 0:
                await asyncio.sleep(float(wait_seconds))
            page_info = await read_sanitized_page_info(session)
            visibility = await host.async_get_window_visibility_state(session=session)
            page_tab_count, window_count = await self.collect_runtime_counts(session, host)
            dialogs_handled = session.consume_handled_dialogs()
            mw_fallback = session.consume_main_world_fallback_flag()
            payload_out: dict[str, Any] = {
                "target_id": session.tab_id,
                "requested_url": redact_url(clean_url),
                "new_tab": bool(new_tab),
                "committed": True,
                "ready_state": str(commit_info.get("ready_state") or "complete"),
                "navigation_elapsed_seconds": commit_info["elapsed_seconds"],
                "page_tab_count": page_tab_count,
                "window_count": window_count,
                **page_info,
            }
            if dialogs_handled:
                payload_out["dialogs_handled"] = dialogs_handled
                payload_out["_dialogs_handled"] = dialogs_handled
            if mw_fallback:
                payload_out["main_world_fallback"] = True
                payload_out["_main_world_fallback"] = True
            return (payload_out, visibility, ownership)
        finally:
            store.release_suppression_lease(lease, trailing_seconds=quiet_tail_seconds)
            await session.close()
