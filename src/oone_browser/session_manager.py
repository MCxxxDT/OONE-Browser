"""Dual-mode browser session manager: attach existing user CDP ports or launch managed windows."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
import json
from pathlib import Path
from typing import Any

import httpx

from .core.clock import Clock, DEFAULT_CLOCK
from .core.redaction import redact_text, redact_url
from .core.transport import CdpWebSocket, RawCdpSession, discover_cdp_version
from .core.window_host import (
    ChromeWindowHost,
    find_free_loopback_port,
    find_profile_browser_processes,
    listening_pids_on_port,
    parse_cdp_port,
)
from .errors import (
    BrowserConnectionError,
    ErrorCode,
    InvalidArgsError,
    OoneBrowserError,
    TargetNotFoundError,
)
from .models import (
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
  ready_state: document.readyState || ''
}))()
"""

_DPR_JS = "(() => JSON.stringify({dpr: Number(window.devicePixelRatio || 1)}))()"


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
) -> None:
    """Wait briefly for a requested non-blank navigation to commit without enabling Runtime."""
    clean_expected = str(expected_url or "").strip()
    if not clean_expected or clean_expected.lower() == "about:blank":
        return
    if not session.is_connected or not session.sid:
        return

    clk = clock or DEFAULT_CLOCK
    total_wait = max(0.2, float(timeout))
    deadline = float(clk.monotonic()) + total_wait
    wall_elapsed = 0.0
    norm_prev = _normalize_url_for_compare(previous_url)
    expect_url_change = bool(norm_prev) and norm_prev != _normalize_url_for_compare(clean_expected)
    committed_wall: float | None = None

    while float(clk.monotonic()) < deadline and wall_elapsed < total_wait:
        meta = await _read_raw_page_meta(session, timeout=min(2.0, total_wait))
        cur_url = str(meta.get("url") or "").strip()
        ready_state = str(meta.get("ready_state") or "").strip().lower()
        cur_norm = _normalize_url_for_compare(cur_url)

        committed = bool(cur_url) and cur_norm != "about:blank"
        if committed and expect_url_change and cur_norm == norm_prev:
            committed = False

        if committed:
            if not ready_state or ready_state == "complete" or cur_norm.startswith("chrome-error://"):
                return
            if committed_wall is None:
                committed_wall = wall_elapsed
            elif (wall_elapsed - committed_wall) >= 2.0 and ready_state == "interactive":
                return

        before_mono = float(clk.monotonic())
        await asyncio.sleep(0.2)
        if float(clk.monotonic()) <= before_mono:
            wall_elapsed += 0.2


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
    except Exception:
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
    """Read sanitized URL, title, and viewport without enabling Runtime."""
    parsed = await _read_raw_page_meta(session, timeout=timeout)
    url = str(parsed.get("url") or "")
    title = str(parsed.get("title") or "")
    dpr = float(parsed.get("dpr") or 1.0)
    viewport = await read_viewport_metrics(session, timeout=timeout, include_dpr=False)
    if dpr > 0:
        viewport.device_scale_factor = dpr
    return {
        "url": redact_url(url),
        "title": redact_text(title),
        "viewport": viewport.model_dump(),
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
    ) -> None:
        self._paths = paths
        self._clock: Clock = clock or DEFAULT_CLOCK
        self._ws_factory = ws_factory
        self._http_client = http_client
        self._window_host_factory = window_host_factory
        self._listening_pids_fn = listening_pids_fn
        self._free_port_fn = free_port_fn
        self._profile_processes_fn = profile_processes_fn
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
            except Exception:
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
        candidates: list[int] = []
        if state.ownership == "managed" and state.cdp_port > 0:
            candidates.append(state.cdp_port)
        if DEFAULT_MANAGED_PORT not in candidates:
            candidates.append(DEFAULT_MANAGED_PORT)
        for port in candidates:
            if not await self._query_listening_pids(port):
                return port
        allocated = self._allocate_free_port()
        if allocated is None:
            raise BrowserConnectionError(
                "Could not allocate a free local loopback port for managed browser.",
                code=ErrorCode.PORT_CONFLICT,
            )
        return allocated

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

            if navigated and url and url.strip().lower() != "about:blank":
                await _wait_for_navigation_commit(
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

        store.clear_session()
        return (
            {
                "closed": bool(shutdown_res.get("closed")),
                "detached": True,
                "previous_ownership": ownership,
                "reason": str(shutdown_res.get("reason") or ""),
                "terminated_pids": list(shutdown_res.get("terminated_pids") or []),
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
            page_info = await read_sanitized_page_info(session)
            visibility = await host.async_get_window_visibility_state(session=session)

        store.update_session(
            cdp_http=target_http,
            cdp_port=target_port,
            ownership=ownership,
            active_target_id=attached_id,
        )
        return {"target_id": attached_id, **page_info}, visibility, ownership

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
        quiet_tail_seconds: float = 2.0,
    ) -> tuple[dict[str, Any], WindowVisibilityState, OwnershipMode]:
        """Navigate bound tab (or a guarded new tab) while suppressing watch self-triggers."""
        clean_url = str(url or "").strip()
        if not clean_url:
            raise InvalidArgsError("Navigation URL must be non-empty.")

        store, _state, host, session, ownership = await self.open_attached_session(
            profile=profile,
            cdp_http=cdp_http,
            port=port,
        )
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
            await _wait_for_navigation_commit(
                session,
                expected_url=clean_url,
                previous_url=previous_url,
                timeout=8.0,
                clock=self._clock,
            )
            if wait_seconds > 0:
                await asyncio.sleep(float(wait_seconds))
            page_info = await read_sanitized_page_info(session)
            visibility = await host.async_get_window_visibility_state(session=session)
            page_tab_count, window_count = await self.collect_runtime_counts(session, host)
            return (
                {
                    "target_id": session.tab_id,
                    "requested_url": redact_url(clean_url),
                    "new_tab": bool(new_tab),
                    "page_tab_count": page_tab_count,
                    "window_count": window_count,
                    **page_info,
                },
                visibility,
                ownership,
            )
        finally:
            store.release_suppression_lease(lease, trailing_seconds=quiet_tail_seconds)
            await session.close()
