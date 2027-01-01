"""Dual-mode browser session manager: attach existing user CDP ports or launch managed windows."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
import time
from typing import Any

import httpx

from .core.cdp_http import assert_loopback_cdp_url
from .core.clock import Clock, DEFAULT_CLOCK
from .core.redaction import redact_text, redact_url
from .core.transport import CdpWebSocket, RawCdpSession, discover_cdp_version, is_stale_target_session_error
from .core.window_host import (
    ChromeWindowHost,
    find_free_loopback_port,
    find_profile_browser_processes,
    listening_pids_on_port,
    parse_cdp_port,
)
from .errors import BrowserConnectionError, ErrorCode, InvalidArgsError, OoneBrowserError
from .models import DialogPolicy, OwnershipMode, ProfileState, TabInfo, WindowVisibilityState
from .page_meta import (
    build_url_fingerprint,
    is_blank_url as _is_blank_url,
    read_page_fence,
    read_sanitized_page_info,
    read_viewport_metrics,
)
from .paths import BrowserPaths
from .platform import ProfileProcessInfo
from .state_store import ProfileStateStore

__all__ = [
    "DEFAULT_MANAGED_PORT",
    "DEFAULT_USER_PROBE_PORTS",
    "SessionManager",
    "build_url_fingerprint",
    "read_page_fence",
    "read_sanitized_page_info",
    "read_viewport_metrics",
]

DEFAULT_USER_PROBE_PORTS: tuple[int, ...] = (9222,)
DEFAULT_MANAGED_PORT: int = 9335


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
        assert_loopback_cdp_url(clean)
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
        self._warm_locks: dict[str, asyncio.Lock] = {}
        self._stores: dict[str, ProfileStateStore] = {}
        self._probe_ports: tuple[int, ...] = tuple(int(p) for p in probe_ports if int(p) > 0)
        self._command_timeout = float(command_timeout)

    def _get_warm_lock(self, profile: str) -> asyncio.Lock:
        lock = self._warm_locks.get(profile)
        if lock is None:
            lock = asyncio.Lock()
            self._warm_locks[profile] = lock
        return lock

    def make_store(self, profile: str) -> ProfileStateStore:
        cached = self._stores.get(profile)
        if cached is not None:
            return cached
        self._paths.ensure_profile_dirs(profile)
        store = ProfileStateStore(
            self._paths.state_db_path(profile),
            profile=profile,
            clock=self._clock,
        )
        self._stores[profile] = store
        return store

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
        self, *, profile: str = "default", cdp_http: str | None = None, port: int | None = None,
        url: str | None = None, resume_last_url: bool = False, attach_only: bool = False, managed_only: bool = False,
        browser_exe: str | None = None, wait_timeout: float = 10.0, new_tab: bool = False,
        allow_url_new_tab: bool = False,
    ) -> tuple[dict[str, Any], WindowVisibilityState, OwnershipMode]:
        """Scheme A start: reuse profile instance -> profile single-instance guard -> probe -> launch managed."""
        from .session_start import execute_session_start

        explicit_http, explicit_port = _normalize_cdp_http(cdp_http, port)
        return await execute_session_start(
            self, profile=profile, explicit_http=explicit_http, explicit_port=explicit_port,
            url=url, resume_last_url=resume_last_url, attach_only=attach_only, managed_only=managed_only, browser_exe=browser_exe,
            wait_timeout=wait_timeout, new_tab=new_tab, allow_url_new_tab=allow_url_new_tab,
        )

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
        target_id: str | None = None,
    ) -> tuple[ProfileStateStore, ProfileState, ChromeWindowHost, RawCdpSession, OwnershipMode]:
        """Connect to the active browser, attach the bound (or explicit) tab, and restore cursor state."""
        store, state, target_http, target_port, ownership = await self.resolve_active_endpoint(
            profile=profile, cdp_http=cdp_http, port=port
        )
        host = self.make_window_host(
            profile=profile, cdp_http=target_http,
            owned_pids=state.owned_pids if ownership == "managed" else (),
            launched_by_host=(ownership == "managed"),
        )
        session = self.make_session(target_http)
        await session.connect()
        try:
            explicit_tab = str(target_id or "").strip()
            if explicit_tab:
                await session.attach_target_id(explicit_tab)
            else:
                preferred = state.active_target_id if state.cdp_port == target_port else None
                await session.ensure_single_tab(preferred_target_id=preferred, background=True)
            if state.cursor_x is not None and state.cursor_y is not None:
                session.cursor_pos = (float(state.cursor_x), float(state.cursor_y))
            if not explicit_tab and session.tab_id and session.tab_id != state.active_target_id:
                store.update_session(
                    cdp_http=target_http, cdp_port=target_port, ownership=ownership, active_target_id=session.tab_id
                )
        except BaseException:
            await session.close()
            raise
        return store, state, host, session, ownership

    async def _evict_warm_locked(
        self,
        profile: str,
        *,
        expected_session: RawCdpSession | None = None,
    ) -> None:
        entry = self._warm_sessions.get(profile)
        if entry is None:
            return
        if expected_session is not None and entry.session is not expected_session:
            return
        self._warm_sessions.pop(profile, None)
        with suppress(Exception):
            await entry.session.close()

    async def invalidate_warm_session(
        self,
        profile: str,
        *,
        expected_session: RawCdpSession | None = None,
    ) -> None:
        """Close and evict any cached warm CDP session for `profile`."""
        async with self._get_warm_lock(profile):
            await self._evict_warm_locked(profile, expected_session=expected_session)

    async def close_warm_sessions(self) -> None:
        """Close all cached warm CDP sessions and owned HTTP client cleanly."""
        for profile in list(self._warm_sessions.keys()):
            await self.invalidate_warm_session(profile)
        if self._owns_http_client and self._http_client is not None:
            with suppress(Exception):
                await self._http_client.aclose()
            self._http_client = None

    @staticmethod
    def _is_warm_transport_alive(session: RawCdpSession) -> bool:
        if not session.is_connected:
            return False
        reader = getattr(session, "_reader_task", None)
        return not (reader is not None and reader.done())

    @asynccontextmanager
    async def browser_session(
        self, *, profile: str, cdp_http: str, cdp_port: int
    ) -> AsyncIterator[RawCdpSession]:
        """Acquire a warm reusable CDP transport without requiring or mutating tab state."""
        if not self._keep_warm_sessions:
            async with self.make_session(cdp_http) as session:
                yield session
            return
        async with self._get_warm_lock(profile):
            entry = self._warm_sessions.get(profile)
            if (
                entry is not None
                and entry.cdp_http == cdp_http
                and entry.cdp_port == cdp_port
                and self._is_warm_transport_alive(entry.session)
            ):
                session = entry.session
            else:
                if entry is not None:
                    await self._evict_warm_locked(profile)
                session = self.make_session(cdp_http)
                await session.connect()
                self._warm_sessions[profile] = _WarmSessionEntry(cdp_http, cdp_port, session, time.monotonic())
        try:
            yield session
        except BaseException as exc:
            if isinstance(exc, BrowserConnectionError) or not self._is_warm_transport_alive(session):
                await self.invalidate_warm_session(profile, expected_session=session)
            raise
        else:
            cur = self._warm_sessions.get(profile)
            if cur is not None and cur.session is session and self._is_warm_transport_alive(session):
                cur.last_used_mono = time.monotonic()
            elif not self._is_warm_transport_alive(session):
                await self.invalidate_warm_session(profile, expected_session=session)

    async def _try_acquire_warm_session(
        self,
        *,
        profile: str,
        cdp_http: str | None,
        port: int | None,
        target_id: str | None = None,
    ) -> tuple[ProfileStateStore, ProfileState, ChromeWindowHost, RawCdpSession, OwnershipMode] | None:
        store = self.make_store(profile)
        state = store.load_state()
        explicit_http, explicit_port = _normalize_cdp_http(cdp_http, port)
        desired_http = explicit_http or state.cdp_http
        desired_port = explicit_port or state.cdp_port

        entry = self._warm_sessions.get(profile)
        if not (
            entry is not None
            and desired_http
            and entry.cdp_http == desired_http
            and entry.cdp_port == desired_port
            and self._is_warm_transport_alive(entry.session)
        ):
            if entry is not None:
                await self._evict_warm_locked(profile)
            return None

        warm_session = entry.session
        ownership: OwnershipMode = (
            state.ownership if state.cdp_port == desired_port and state.ownership != "none" else "external"
        )
        explicit_tab = str(target_id or "").strip()
        preferred = explicit_tab or (state.active_target_id if state.cdp_port == desired_port else None)
        try:
            await self._bind_warm_tab(
                warm_session, store, state, desired_http, desired_port, ownership, preferred, explicit_tab
            )
        except (OoneBrowserError, OSError, TimeoutError):
            if explicit_tab:
                raise
            await self._evict_warm_locked(profile, expected_session=warm_session)
            return None

        host = self.make_window_host(
            profile=profile, cdp_http=desired_http,
            owned_pids=state.owned_pids if ownership == "managed" else (),
            launched_by_host=(ownership == "managed"),
        )
        if warm_session.cursor_pos is None and state.cursor_x is not None and state.cursor_y is not None:
            warm_session.cursor_pos = (float(state.cursor_x), float(state.cursor_y))
        return store, state, host, warm_session, ownership

    async def _bind_warm_tab(
        self, warm_session: RawCdpSession, store: ProfileStateStore, state: ProfileState,
        desired_http: str, desired_port: int, ownership: OwnershipMode,
        preferred: str | None, explicit_tab: str,
    ) -> None:
        if preferred and (warm_session.tab_id != preferred or not warm_session.sid):
            try:
                await warm_session.attach_target_id(preferred)
                return
            except OoneBrowserError as exc:
                if explicit_tab or not (exc.code == ErrorCode.TAB_NOT_FOUND or is_stale_target_session_error(exc)):
                    raise
                warm_session.invalidate_tab_session()
                await warm_session.ensure_single_tab(preferred_target_id=None, background=True)
        elif not warm_session.sid:
            await warm_session.ensure_single_tab(preferred_target_id=preferred, background=True)
        if not explicit_tab and warm_session.tab_id and warm_session.tab_id != state.active_target_id:
            store.update_session(
                cdp_http=desired_http, cdp_port=desired_port, ownership=ownership, active_target_id=warm_session.tab_id
            )

    @asynccontextmanager
    async def _lease_warm_session(
        self,
        profile: str,
        bundle: tuple[ProfileStateStore, ProfileState, ChromeWindowHost, RawCdpSession, OwnershipMode],
    ) -> AsyncIterator[tuple[ProfileStateStore, ProfileState, ChromeWindowHost, RawCdpSession, OwnershipMode]]:
        session = bundle[3]
        try:
            yield bundle
        except BaseException as exc:
            if isinstance(exc, BrowserConnectionError) or not self._is_warm_transport_alive(session):
                await self.invalidate_warm_session(profile, expected_session=session)
            elif isinstance(exc, Exception) and is_stale_target_session_error(exc):
                session.invalidate_tab_session()
            raise
        else:
            if self._is_warm_transport_alive(session):
                entry_cur = self._warm_sessions.get(profile)
                if entry_cur is not None and entry_cur.session is session:
                    entry_cur.last_used_mono = time.monotonic()
            else:
                await self.invalidate_warm_session(profile, expected_session=session)

    async def _prepare_attached_session(
        self,
        profile: str,
        session: RawCdpSession,
        *,
        dialog_policy: DialogPolicy | None,
        preserve_dialog_policy: bool,
    ) -> bool:
        if not preserve_dialog_policy or dialog_policy is not None:
            session.set_dialog_policy(dialog_policy or "dismiss")
        pending_flag = self._paths.pending_dialog_flag_path(profile)
        page_retained = False
        if session.dialog_policy in {"dismiss", "accept"} and pending_flag.is_file():
            if await session.recover_stale_js_dialog(accept=(session.dialog_policy == "accept")):
                with suppress(OSError):
                    pending_flag.unlink(missing_ok=True)
            else:
                try:
                    await session.retain_page_domain(timeout=1.5)
                    page_retained = True
                    with suppress(OSError):
                        pending_flag.unlink(missing_ok=True)
                except OoneBrowserError as exc:
                    raise OoneBrowserError(
                        ErrorCode.JS_DIALOG_OPEN,
                        "A native JavaScript dialog from a previous `--dialog-policy manual` CLI command is still "
                        "blocking this tab. Close it in the browser window, or start `oone-browser daemon start` "
                        "to resolve manual dialogs programmatically across commands.",
                        recoverable=True,
                    ) from exc
        if not self._keep_warm_sessions and self._paths.downloads_configured_flag_path(profile).is_file():
            from .file_transfer import configure_download_directory

            with suppress(OoneBrowserError, OSError, TimeoutError):
                await configure_download_directory(session, self._paths, profile, record_baseline=False)
        return page_retained

    def _reset_stopped_profile_flags(self, profile: str, store: ProfileStateStore) -> None:
        store.clear_session()
        if store.get_control_status().status == "aborted":
            store.set_control_status("running", reason="")
        with suppress(OSError):
            self._paths.pending_dialog_flag_path(profile).unlink(missing_ok=True)
            self._paths.downloads_configured_flag_path(profile).unlink(missing_ok=True)

    @asynccontextmanager
    async def attached_session(
        self,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        target_id: str | None = None,
        dialog_policy: DialogPolicy | None = None,
        preserve_dialog_policy: bool = False,
    ) -> AsyncIterator[tuple[ProfileStateStore, ProfileState, ChromeWindowHost, RawCdpSession, OwnershipMode]]:
        """Acquire a warm reusable CDP session (when enabled) with automatic self-healing on disconnect."""
        if not self._keep_warm_sessions:
            opened = await self.open_attached_session(profile=profile, cdp_http=cdp_http, port=port, target_id=target_id)
            session = opened[3]
            page_retained = False
            try:
                page_retained = await self._prepare_attached_session(
                    profile, session, dialog_policy=dialog_policy, preserve_dialog_policy=preserve_dialog_policy
                )
                if not page_retained:
                    with suppress(Exception):
                        await session.retain_page_domain(timeout=2.0)
                        page_retained = True
                yield opened
            finally:
                if page_retained and session.is_connected and session.sid and session.active_dialog is None:
                    with suppress(Exception):
                        await session.release_page_domain()
                await session.close()
            return

        async with self._get_warm_lock(profile):
            bundle = await self._try_acquire_warm_session(profile=profile, cdp_http=cdp_http, port=port, target_id=target_id)
            if bundle is None:
                bundle = await self.open_attached_session(profile=profile, cdp_http=cdp_http, port=port, target_id=target_id)
                self._warm_sessions[profile] = _WarmSessionEntry(
                    cdp_http=bundle[3].cdp_http,
                    cdp_port=bundle[2].cdp_port,
                    session=bundle[3],
                    last_used_mono=time.monotonic(),
                )
            session = bundle[3]
            page_retained = await self._prepare_attached_session(
                profile, session, dialog_policy=dialog_policy, preserve_dialog_policy=preserve_dialog_policy
            )
            if not page_retained and getattr(session, "_page_refcount", 0) == 0:
                with suppress(Exception):
                    await session.retain_page_domain(timeout=2.0)
        async with self._lease_warm_session(profile, bundle) as leased:
            yield leased

    async def status(
        self, *, profile: str = "default", cdp_http: str | None = None, port: int | None = None, target_id: str | None = None
    ) -> tuple[dict[str, Any], WindowVisibilityState, OwnershipMode]:
        """Pure read-only status probe: never launches browsers, opens tabs, or mutates state."""
        from .session_start import execute_session_status

        return await execute_session_status(self, profile=profile, cdp_http=cdp_http, port=port, target_id=target_id)

    async def show(
        self, *, profile: str = "default", cdp_http: str | None = None, port: int | None = None
    ) -> tuple[dict[str, Any], WindowVisibilityState, OwnershipMode]:
        """Explicitly bring the browser window & bound tab to foreground for user handoff."""
        async with self.attached_session(
            profile=profile, cdp_http=cdp_http, port=port, preserve_dialog_policy=True
        ) as (
            _store, _state, host, session, ownership
        ):
            res = await host.bring_to_front(session=session)
            visibility = await host.async_get_window_visibility_state(session=session)
            if visibility == "unknown" and res.get("ok"):
                visibility = "visible_foreground"
            return ({"shown": bool(res.get("ok")), "target_id": session.tab_id, "visibility": visibility}, visibility, ownership)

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
            self._reset_stopped_profile_flags(profile, store)
            return ({"closed": False, "detached": True, "reason": "not_running", "terminated_pids": []}, "unknown", "none")

        ownership: OwnershipMode = state.ownership if state.cdp_port == target_port and state.ownership != "none" else "external"
        host = self.make_window_host(
            profile=profile, cdp_http=target_http,
            owned_pids=state.owned_pids if ownership == "managed" else (),
            launched_by_host=(ownership == "managed"),
        )
        session: RawCdpSession | None = None
        owns_temp = False
        warm = self._warm_sessions.get(profile)
        if ownership == "managed" or include_external:
            if warm is not None and warm.cdp_http == target_http and warm.cdp_port == target_port and self._is_warm_transport_alive(warm.session):
                session = warm.session
            elif await self._is_cdp_reachable(target_http):
                session = self.make_session(target_http)
                owns_temp = True
                with suppress(Exception):
                    await session.connect(timeout=2.0)

        try:
            if session is not None and session.is_connected:
                with suppress(Exception):
                    pages = await session.get_page_targets()
                    chosen = next((p for p in pages if p.get("targetId") == state.active_target_id), None) or (pages[0] if pages else None)
                    if chosen and chosen.get("url"):
                        store.record_last_url(redact_url(str(chosen["url"])))
            shutdown_res = await host.shutdown(session=session, force=force, include_external=include_external)
        finally:
            if owns_temp and session is not None:
                with suppress(Exception):
                    await session.close()

        await self.invalidate_warm_session(profile)
        self._reset_stopped_profile_flags(profile, store)
        closed_flag = bool(shutdown_res.get("closed"))
        port_closed_verified = (not await self._is_cdp_reachable(target_http, retries=1)) if closed_flag else False
        return (
            {
                "closed": closed_flag,
                "detached": True,
                "port_closed_verified": port_closed_verified,
                "previous_ownership": ownership,
                "reason": str(shutdown_res.get("reason") or ""),
                "terminated_pids": list(shutdown_res.get("terminated_pids") or []),
                "skipped_unverified_pids": list(shutdown_res.get("skipped_unverified_pids") or []),
            },
            "unknown",
            "none",
        )

    async def list_tabs(
        self, *, profile: str = "default", cdp_http: str | None = None, port: int | None = None
    ) -> tuple[dict[str, Any], WindowVisibilityState, OwnershipMode]:
        """Pure read-only list of open page targets without opening fallback tabs or mutating state."""
        _store, state, target_http, target_port, ownership = await self.resolve_active_endpoint(
            profile=profile, cdp_http=cdp_http, port=port
        )
        host = self.make_window_host(
            profile=profile, cdp_http=target_http,
            owned_pids=state.owned_pids if ownership == "managed" else (),
            launched_by_host=(ownership == "managed"),
        )
        async with self.browser_session(profile=profile, cdp_http=target_http, cdp_port=target_port) as session:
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
                {"active_target_id": active_id, "page_tab_count": len(tabs), "window_count": window_count, "tabs": tabs},
                visibility,
                ownership,
            )

    async def select_tab(
        self, target_id: str, *, profile: str = "default", cdp_http: str | None = None, port: int | None = None
    ) -> tuple[dict[str, Any], WindowVisibilityState, OwnershipMode]:
        """Switch bound target tab in state store without forcing OS window focus or un-minimizing."""
        store, _state, target_http, target_port, ownership = await self.resolve_active_endpoint(
            profile=profile, cdp_http=cdp_http, port=port
        )
        host = self.make_window_host(profile=profile, cdp_http=target_http, launched_by_host=(ownership == "managed"))
        activation_skipped = False
        async with self.browser_session(profile=profile, cdp_http=target_http, cdp_port=target_port) as session:
            attached_id = await session.attach_target_id(target_id)
            vis_before = await host.async_get_window_visibility_state(session=session)
            # Skip Target.activateTarget when minimized because Windows un-minimizes and steals foreground focus.
            if vis_before == "minimized":
                activation_skipped = True
            else:
                with suppress(Exception):
                    await session.activate_tab()
            page_info, visibility, (page_tab_count, window_count) = await asyncio.gather(
                read_sanitized_page_info(session),
                host.async_get_window_visibility_state(session=session),
                self.collect_runtime_counts(session, host),
            )

        store.update_session(cdp_http=target_http, cdp_port=target_port, ownership=ownership, active_target_id=attached_id)
        out = {"target_id": attached_id, "page_tab_count": page_tab_count, "window_count": window_count, **page_info}
        if activation_skipped:
            out["activation_skipped_minimized"] = True
        return out, visibility, ownership

    async def close_tab(
        self, target_id: str | None = None, *, profile: str = "default", cdp_http: str | None = None, port: int | None = None
    ) -> tuple[dict[str, Any], WindowVisibilityState, OwnershipMode]:
        """Close a specific tab (or active bound tab) via CDP Target.closeTarget."""
        from .session_start import execute_session_close_tab

        return await execute_session_close_tab(self, target_id, profile=profile, cdp_http=cdp_http, port=port)

    async def navigate(
        self, url: str, *, profile: str = "default", cdp_http: str | None = None, port: int | None = None,
        target_id: str | None = None, new_tab: bool = False, allow_url_new_tab: bool = False,
        wait_seconds: float = 0.0, wait_timeout: float = 8.0, wait_until: str = "auto",
        quiet_tail_seconds: float = 2.0, dialog_policy: DialogPolicy | None = None,
    ) -> tuple[dict[str, Any], WindowVisibilityState, OwnershipMode]:
        """Navigate bound tab (or a guarded new tab) with tiered commit verification."""
        from .session_start import execute_session_navigate

        return await execute_session_navigate(
            self, url=url, profile=profile, cdp_http=cdp_http, port=port, target_id=target_id, new_tab=new_tab,
            allow_url_new_tab=allow_url_new_tab, wait_seconds=wait_seconds, wait_timeout=wait_timeout,
            wait_until=wait_until, quiet_tail_seconds=quiet_tail_seconds, dialog_policy=dialog_policy,
        )
