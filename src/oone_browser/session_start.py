"""Scheme A browser start workflow: reuse -> single-instance guard -> probe -> managed launch."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .core.window_host import validate_chrome_start_url
from .errors import ActionTimeoutError, BrowserConnectionError, ErrorCode, InvalidArgsError
from .models import OwnershipMode, ProfileState, WindowVisibilityState
from .page_meta import (
    is_blank_url,
    navigate_with_recovery,
    open_and_navigate_new_tab,
    read_raw_page_meta,
    read_sanitized_page_info,
    wait_for_navigation_commit,
)

if TYPE_CHECKING:
    from .core.transport import RawCdpSession
    from .core.window_host import ChromeWindowHost
    from .session_manager import SessionManager
    from .state_store import ProfileStateStore


@dataclass(slots=True)
class _StartTarget:
    cdp_http: str
    cdp_port: int
    ownership: OwnershipMode = "none"
    owned_pids: list[int] = field(default_factory=list)
    reused_existing: bool = False


async def _resolve_explicit_target(
    mgr: SessionManager,
    *,
    state: ProfileState,
    profile_dir: Path,
    explicit_http: str,
    explicit_port: int,
    attach_only: bool,
    managed_only: bool,
) -> _StartTarget:
    if not await mgr._is_cdp_reachable(explicit_http, retries=2):
        if attach_only:
            raise BrowserConnectionError(
                f"No reachable CDP browser found at {explicit_http}.",
                code=ErrorCode.BROWSER_NOT_RUNNING,
                details={"cdp_http": explicit_http, "cdp_port": explicit_port},
            )
        return _StartTarget(cdp_http=explicit_http, cdp_port=explicit_port)

    if state.ownership == "managed" and state.cdp_port == explicit_port:
        return _StartTarget(
            cdp_http=explicit_http,
            cdp_port=explicit_port,
            ownership="managed",
            owned_pids=list(state.owned_pids),
            reused_existing=True,
        )
    if managed_only:
        live_procs = await mgr._find_profile_processes(profile_dir)
        if not any(p.cdp_port == explicit_port for p in live_procs):
            raise BrowserConnectionError(
                f"Port {explicit_port} is already served by an external browser; omit --managed to attach.",
                code=ErrorCode.PORT_CONFLICT,
                details={"cdp_port": explicit_port},
            )
        return _StartTarget(
            cdp_http=explicit_http,
            cdp_port=explicit_port,
            ownership="managed",
            owned_pids=sorted({p.pid for p in live_procs}),
            reused_existing=True,
        )
    return _StartTarget(
        cdp_http=explicit_http,
        cdp_port=explicit_port,
        ownership="external",
        reused_existing=True,
    )


async def _resolve_live_profile_target(
    mgr: SessionManager,
    *,
    profile: str,
    profile_dir: Path,
) -> _StartTarget | None:
    live_procs = await mgr._find_profile_processes(profile_dir)
    if not live_procs:
        return None
    for proc_info in live_procs:
        if proc_info.cdp_port and await mgr._is_cdp_reachable(
            f"http://127.0.0.1:{proc_info.cdp_port}",
            retries=2,
        ):
            return _StartTarget(
                cdp_http=f"http://127.0.0.1:{proc_info.cdp_port}",
                cdp_port=proc_info.cdp_port,
                ownership="managed",
                owned_pids=sorted({p.pid for p in live_procs}),
                reused_existing=True,
            )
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


async def _resolve_auto_target(
    mgr: SessionManager,
    *,
    profile: str,
    state: ProfileState,
    profile_dir: Path,
    attach_only: bool,
    managed_only: bool,
) -> _StartTarget:
    # 1) Reuse previously recorded active instance for this profile if still alive.
    if state.cdp_http and state.cdp_port > 0:
        allow_saved = not (managed_only and state.ownership == "external")
        if allow_saved and await mgr._is_cdp_reachable(state.cdp_http, retries=2):
            own: OwnershipMode = state.ownership if state.ownership != "none" else "external"
            return _StartTarget(
                cdp_http=state.cdp_http,
                cdp_port=state.cdp_port,
                ownership=own,
                owned_pids=list(state.owned_pids) if own == "managed" else [],
                reused_existing=True,
            )

    # 2) Probe common user debug ports (e.g. 9222) unless --managed is forced.
    if not managed_only:
        for probe_port in mgr._probe_ports:
            candidate_http = f"http://127.0.0.1:{probe_port}"
            if await mgr._is_cdp_reachable(candidate_http, retries=1):
                return _StartTarget(
                    cdp_http=candidate_http,
                    cdp_port=probe_port,
                    ownership="external",
                    reused_existing=True,
                )

    if attach_only:
        raise BrowserConnectionError(
            "No running browser with local CDP debugging was found. Enable local debugging "
            "in Chrome (e.g. chrome://inspect/#remote-debugging or --remote-debugging-port=9222) "
            "or run `oone-browser start` without --attach to launch a managed browser.",
            code=ErrorCode.BROWSER_NOT_RUNNING,
            details={"probed_ports": list(mgr._probe_ports)},
        )

    # 3) Profile-level single-instance guard before allocating a port or launching Chrome.
    existing = await _resolve_live_profile_target(mgr, profile=profile, profile_dir=profile_dir)
    if existing is not None:
        return existing

    # 4) Fallback: allocate free loopback port for a new managed browser window.
    port = await mgr._pick_managed_port(state)
    return _StartTarget(cdp_http=f"http://127.0.0.1:{port}", cdp_port=port)


async def _ensure_no_duplicate_managed_profile(
    mgr: SessionManager,
    *,
    profile: str,
    profile_dir: Path,
    requested_port: int,
) -> None:
    live_procs = await mgr._find_profile_processes(profile_dir)
    if not live_procs:
        return
    existing_ports = [p.cdp_port for p in live_procs if p.cdp_port]
    raise BrowserConnectionError(
        f"Managed profile '{profile}' is already running (PIDs {[p.pid for p in live_procs]}, "
        f"port(s) {existing_ports or ['unknown']}). Refusing to spawn a duplicate browser window "
        f"on port {requested_port}; omit --port to reuse the active instance or run `oone-browser stop` first.",
        code=ErrorCode.PORT_CONFLICT,
        details={
            "profile": profile,
            "existing_pids": [p.pid for p in live_procs],
            "existing_ports": existing_ports,
            "requested_port": requested_port,
        },
    )


async def _launch_managed_browser(
    host: ChromeWindowHost,
    *,
    url: str | None,
    wait_timeout: float,
) -> tuple[list[int], bool, str | None]:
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
    return sorted(host.owned_pids), res.reason_code == "launched", res.browser_name


async def _attach_and_navigate_start_tab(
    mgr: SessionManager,
    session: RawCdpSession,
    host: ChromeWindowHost,
    store: ProfileStateStore,
    state: ProfileState,
    *,
    resolved_port: int,
    ownership: OwnershipMode,
    launched_new: bool,
    url: str | None,
    new_tab: bool,
    allow_url_new_tab: bool,
) -> tuple[str | None, bool, str]:
    previous_url = ""
    if new_tab:
        if url and not is_blank_url(url):
            pages_before = await session.get_page_targets()
            mgr._assert_url_new_tab_allowed(
                pages_before, allow_url_new_tab=allow_url_new_tab, command="start"
            )
        target_id, previous_url = await open_and_navigate_new_tab(session, host, url)
        return target_id, bool(url), previous_url

    if ownership == "external" and url and not state.active_target_id:
        target_id = await session.open_tab(url, background=True)
        return target_id, True, previous_url

    preferred = state.active_target_id if state.cdp_port == resolved_port else None
    await session.ensure_single_tab(
        preferred_target_id=preferred,
        fallback_url=url or "about:blank",
        background=True,
    )
    target_id = session.tab_id
    if not url:
        return target_id, False, previous_url
    if launched_new:
        return target_id, True, previous_url

    previous_url = str((await read_raw_page_meta(session, timeout=1.5)).get("url") or "")
    lease = store.acquire_suppression_lease(reason="start_navigate", ttl_seconds=30.0)
    try:
        await session.navigate(url)
    finally:
        store.release_suppression_lease(lease, trailing_seconds=1.5)
    return target_id, True, previous_url


async def _maybe_unminimize_managed_window(
    host: ChromeWindowHost,
    *,
    ownership: OwnershipMode,
    sleep_fn: Any = None,
) -> bool:
    """Restore a minimized managed window to the bottom Z-order before loading a page (prevents outerWidth=0)."""
    if ownership != "managed":
        return False
    changed = False
    with suppress(Exception):
        changed = bool(await host.async_unminimize_no_activate())
    if changed:
        if sleep_fn is not None:
            await sleep_fn(0.15)
        else:
            import asyncio

            await asyncio.sleep(0.15)
    return changed


async def execute_session_start(
    mgr: SessionManager,
    *,
    profile: str,
    explicit_http: str | None,
    explicit_port: int | None,
    url: str | None,
    resume_last_url: bool = False,
    attach_only: bool,
    managed_only: bool,
    browser_exe: str | None,
    wait_timeout: float,
    new_tab: bool,
    allow_url_new_tab: bool,
) -> tuple[dict[str, Any], WindowVisibilityState, OwnershipMode]:
    """Execute Scheme A start workflow cleanly on `SessionManager`."""
    if attach_only and managed_only:
        raise InvalidArgsError("Cannot specify both --attach and --managed.")
    if resume_last_url and url is not None and str(url).strip():
        raise InvalidArgsError("Provide either --url or --resume, not both.")
    if url is not None and str(url).strip():
        url = validate_chrome_start_url(url)

    store = mgr.make_store(profile)
    state = store.load_state()
    saved_last_url = str(state.last_url or "").strip()
    resumed_from_last_url = False
    if resume_last_url and not url and saved_last_url:
        url = validate_chrome_start_url(saved_last_url)
        resumed_from_last_url = True
    if state.control_status == "aborted":
        store.set_control_status("running", reason="")
        state = store.load_state()
    profile_dir = mgr._paths.chrome_profile_dir(profile)

    if explicit_http is not None and explicit_port is not None:
        target = await _resolve_explicit_target(
            mgr,
            state=state,
            profile_dir=profile_dir,
            explicit_http=explicit_http,
            explicit_port=explicit_port,
            attach_only=attach_only,
            managed_only=managed_only,
        )
    else:
        target = await _resolve_auto_target(
            mgr,
            profile=profile,
            state=state,
            profile_dir=profile_dir,
            attach_only=attach_only,
            managed_only=managed_only,
        )

    if not target.reused_existing and explicit_http is not None:
        await _ensure_no_duplicate_managed_profile(
            mgr, profile=profile, profile_dir=profile_dir, requested_port=target.cdp_port
        )

    host = mgr.make_window_host(
        profile=profile,
        cdp_http=target.cdp_http,
        chrome_exe=browser_exe,
        owned_pids=target.owned_pids,
        launched_by_host=(target.ownership == "managed"),
    )

    launched_new = False
    browser_name: str | None = None
    if not target.reused_existing:
        owned_pids, launched_new, browser_name = await _launch_managed_browser(
            host, url=url, wait_timeout=wait_timeout
        )
        target.ownership = "managed"
        target.owned_pids = owned_pids

    unminimized = False
    if target.reused_existing and target.ownership == "managed" and url and url.strip().lower() != "about:blank":
        unminimized = await _maybe_unminimize_managed_window(host, ownership=target.ownership)

    async with mgr.browser_session(
        profile=profile, cdp_http=target.cdp_http, cdp_port=target.cdp_port
    ) as session:
        target_id, navigated, previous_url = await _attach_and_navigate_start_tab(
            mgr,
            session,
            host,
            store,
            state,
            resolved_port=target.cdp_port,
            ownership=target.ownership,
            launched_new=launched_new,
            url=url,
            new_tab=new_tab,
            allow_url_new_tab=allow_url_new_tab,
        )
        nav_commit: dict[str, Any] | None = None
        if navigated and url and url.strip().lower() != "about:blank":
            nav_commit = await wait_for_navigation_commit(
                session,
                expected_url=url,
                previous_url=previous_url,
                timeout=min(max(1.0, float(wait_timeout)), 10.0),
                clock=mgr._clock,
            )
        page_info = await read_sanitized_page_info(session)
        visibility = await host.async_get_window_visibility_state(session=session)
        page_tab_count, window_count = await mgr.collect_runtime_counts(session, host)

    store.update_session(
        cdp_http=target.cdp_http,
        cdp_port=target.cdp_port,
        ownership=target.ownership,
        active_target_id=target_id,
        owned_pids=target.owned_pids,
    )
    store.record_last_url(str(page_info.get("url") or ""))

    data: dict[str, Any] = {
        "cdp_http": target.cdp_http,
        "cdp_port": target.cdp_port,
        "ownership": target.ownership,
        "launched_new": launched_new,
        "reused_existing": target.reused_existing,
        "resumed_last_url": resumed_from_last_url,
        "browser_name": browser_name,
        "target_id": target_id,
        "navigated": navigated,
        "visibility": visibility,
        "page_tab_count": page_tab_count,
        "window_count": window_count,
        **page_info,
    }
    if unminimized:
        data["unminimized_in_background"] = True
    _apply_start_resume_hint(data, resumed_from_last_url, navigated, saved_last_url, str(page_info.get("url") or ""))
    _apply_stealth_tier_hints(data, ownership=target.ownership, cdp_port=target.cdp_port)
    if nav_commit is not None:
        data["navigation_committed"] = bool(nav_commit["committed"])
        if nav_commit["timed_out"]:
            data["navigation_timed_out"] = True
        if nav_commit["error_page"]:
            data["navigation_error_page"] = True
    return data, visibility, target.ownership


def _apply_start_resume_hint(data: dict[str, Any], resumed: bool, navigated: bool, saved: str, cur: str) -> None:
    if not resumed and not navigated and saved and is_blank_url(cur):
        data["saved_last_url"] = saved
        data["resume_hint"] = f"Saved last page ({saved}); pass `start --resume` (or `navigate`) to reopen it."


def _apply_stealth_tier_hints(data: dict[str, Any], *, ownership: OwnershipMode, cdp_port: int) -> None:
    if ownership == "external":
        data["stealth_tier"] = "tier1_attach_daily"
        data["port_exposure_hint"] = (
            f"Attached to local loopback debugging port 127.0.0.1:{cdp_port}. "
            "Close the browser's remote-debugging port after sensitive sessions to minimize local port exposure."
        )
    elif ownership == "managed":
        data["stealth_tier"] = "tier2_managed_headed"
        data["fingerprint_risk_hint"] = (
            "Managed mode launches a fresh headed stock browser profile without daily history, cookies, or extensions. "
            "For high-sensitivity personal accounts, prefer `--attach` to your daily Chrome/Edge/Brave/Arc profile (Tier 1)."
        )
    else:
        data["stealth_tier"] = "unknown"


def _raise_if_nav_commit_failed(clean_url: str, commit_info: dict[str, Any], wait_timeout: float) -> None:
    from .core.redaction import redact_url
    from .errors import ActionTimeoutError

    cur_redacted = redact_url(str(commit_info.get("current_url") or ""))
    if commit_info["error_page"]:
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
    if commit_info["timed_out"] and not commit_info.get("committed"):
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


async def execute_session_navigate(
    mgr: SessionManager,
    *,
    url: str,
    profile: str,
    cdp_http: str | None,
    port: int | None,
    target_id: str | None = None,
    new_tab: bool,
    allow_url_new_tab: bool,
    wait_seconds: float,
    wait_timeout: float,
    wait_until: str = "auto",
    quiet_tail_seconds: float,
    dialog_policy: Any,
) -> tuple[dict[str, Any], WindowVisibilityState, OwnershipMode]:
    """Navigate bound tab (or a guarded new tab) with tiered readiness & partial rendered fallback."""
    import asyncio
    from .core.redaction import redact_url

    clean_url = str(url or "").strip()
    if not clean_url:
        raise InvalidArgsError("Navigation URL must be non-empty.")
    clean_url = validate_chrome_start_url(clean_url)

    async with mgr.attached_session(
        profile=profile, cdp_http=cdp_http, port=port, target_id=target_id, dialog_policy=dialog_policy
    ) as (store, _state, host, session, ownership):
        unminimized = await _maybe_unminimize_managed_window(host, ownership=ownership)
        lease = store.acquire_suppression_lease(reason="navigate", ttl_seconds=60.0)
        try:
            previous_url = ""
            nav_meta: dict[str, Any] = {"retried": False, "recovered_from_rpc_timeout": False}
            if new_tab:
                pages_before = await session.get_page_targets()
                mgr._assert_url_new_tab_allowed(
                    pages_before, allow_url_new_tab=allow_url_new_tab, command="navigate"
                )
                new_tid, previous_url = await open_and_navigate_new_tab(session, host, clean_url)
                store.update_session(active_target_id=new_tid)
            else:
                previous_url = str((await read_raw_page_meta(session, timeout=1.5)).get("url") or "")
                nav_meta = await navigate_with_recovery(
                    session,
                    clean_url=clean_url,
                    previous_url=previous_url,
                    wait_timeout=wait_timeout,
                )
            store.invalidate_active_snapshot(target_id=session.tab_id)
            commit_info = await wait_for_navigation_commit(
                session,
                expected_url=clean_url,
                previous_url=previous_url,
                timeout=max(0.2, float(wait_timeout)),
                wait_until=wait_until,
                clock=mgr._clock,
            )
            _raise_if_nav_commit_failed(clean_url, commit_info, wait_timeout)
            if wait_seconds > 0:
                await asyncio.sleep(float(wait_seconds))
            page_info, visibility, (page_tab_count, window_count) = await asyncio.gather(
                read_sanitized_page_info(session),
                host.async_get_window_visibility_state(session=session),
                mgr.collect_runtime_counts(session, host),
            )
            store.record_last_url(str(page_info.get("url") or ""))
            dialogs_handled = session.consume_handled_dialogs()
            mw_fallback = session.consume_main_world_fallback_flag()
            is_partial = bool(commit_info.get("partial"))
            payload_out: dict[str, Any] = {
                "target_id": session.tab_id,
                "requested_url": redact_url(clean_url),
                "new_tab": bool(new_tab),
                "committed": True,
                "partial": is_partial,
                "completion_status": str(commit_info.get("status") or "complete"),
                "wait_until": str(wait_until or "auto"),
                "ready_state": str(commit_info.get("ready_state") or "complete"),
                "navigation_elapsed_seconds": commit_info["elapsed_seconds"],
                "page_tab_count": page_tab_count,
                "window_count": window_count,
                **page_info,
            }
            if unminimized:
                payload_out["unminimized_in_background"] = True
            if nav_meta.get("retried"):
                payload_out["navigation_retried"] = True
            if nav_meta.get("recovered_from_rpc_timeout"):
                payload_out["recovered_from_rpc_timeout"] = True
            if commit_info.get("rendered_evidence"):
                payload_out["rendered_evidence"] = commit_info["rendered_evidence"]
            if dialogs_handled:
                payload_out["dialogs_handled"] = dialogs_handled
                payload_out["_dialogs_handled"] = dialogs_handled
            if mw_fallback:
                payload_out["main_world_fallback"] = True
                payload_out["_main_world_fallback"] = True
            return (payload_out, visibility, ownership)
        finally:
            store.release_suppression_lease(lease, trailing_seconds=quiet_tail_seconds)


async def execute_session_status(
    mgr: SessionManager,
    *,
    profile: str = "default",
    cdp_http: str | None = None,
    port: int | None = None,
    target_id: str | None = None,
) -> tuple[dict[str, Any], WindowVisibilityState, OwnershipMode]:
    """Pure read-only status probe: never launches browsers, opens tabs, or mutates state."""
    from contextlib import suppress

    from .models import ViewportMetrics
    from .profile_inventory import build_stopped_resume_hint, inspect_profile_persistence
    from .session_manager import _normalize_cdp_http

    store = mgr.make_store(profile)
    state = store.load_state()
    persistence = inspect_profile_persistence(mgr._paths, profile)
    explicit_http, explicit_port = _normalize_cdp_http(cdp_http, port)
    target_http = explicit_http or state.cdp_http
    target_port = explicit_port or state.cdp_port
    suppressed, supp_rem = store.is_suppressed_now()

    if not target_http or target_port <= 0 or not await mgr._is_cdp_reachable(target_http):
        stopped_payload: dict[str, Any] = {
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
            **persistence,
        }
        hint = build_stopped_resume_hint(persistence, profile=profile)
        if hint:
            stopped_payload["resume_hint"] = hint
        return stopped_payload, "unknown", state.ownership

    ownership: OwnershipMode = (
        state.ownership
        if state.cdp_port == target_port and state.ownership != "none"
        else "external"
    )
    host = mgr.make_window_host(
        profile=profile,
        cdp_http=target_http,
        owned_pids=state.owned_pids if ownership == "managed" else (),
        launched_by_host=(ownership == "managed"),
    )
    async with mgr.browser_session(
        profile=profile, cdp_http=target_http, cdp_port=target_port
    ) as session:
        pages = await session.get_page_targets()
        page_tab_count = len(pages)
        preferred = str(target_id or "").strip() or (state.active_target_id if state.cdp_port == target_port else None)
        chosen_id: str | None = None
        if preferred and any(str(t.get("targetId") or "") == preferred for t in pages):
            chosen_id = preferred
        elif target_id:
            from .errors import TargetNotFoundError

            raise TargetNotFoundError(
                f"Tab target_id '{target_id}' not found among open page targets.",
                code=ErrorCode.TARGET_NOT_FOUND,
                details={"target_id": target_id},
            )
        else:
            for t in pages:
                u = str(t.get("url") or "")
                if not u.startswith(("devtools://", "chrome-extension://")) and t.get("targetId"):
                    chosen_id = str(t["targetId"])
                    break

        if chosen_id is not None:
            if session.tab_id != chosen_id or not session.sid:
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
        **persistence,
    }
    return data, visibility, ownership


async def execute_session_close_tab(
    mgr: SessionManager,
    target_id: str | None = None,
    *,
    profile: str = "default",
    cdp_http: str | None = None,
    port: int | None = None,
) -> tuple[dict[str, Any], WindowVisibilityState, OwnershipMode]:
    """Close a specific page tab (or the active bound tab) cleanly via CDP Target.closeTarget."""
    from .errors import TargetNotFoundError

    store, state, target_http, target_port, ownership = await mgr.resolve_active_endpoint(
        profile=profile, cdp_http=cdp_http, port=port
    )
    host = mgr.make_window_host(
        profile=profile,
        cdp_http=target_http,
        owned_pids=state.owned_pids if ownership == "managed" else (),
        launched_by_host=(ownership == "managed"),
    )
    want_id = str(target_id or "").strip() or str(state.active_target_id or "").strip()
    if not want_id:
        raise InvalidArgsError("Provide a target_id to close (or bind an active tab first).")

    async with mgr.browser_session(profile=profile, cdp_http=target_http, cdp_port=target_port) as session:
        pages_before = await session.get_page_targets()
        known_ids = [str(t.get("targetId") or "") for t in pages_before if t.get("targetId")]
        if want_id not in known_ids:
            raise TargetNotFoundError(
                f"Tab target_id '{want_id}' not found among open page targets.",
                code=ErrorCode.TARGET_NOT_FOUND,
                details={"target_id": want_id, "open_tabs": len(known_ids)},
            )
        was_warm_tab = session.tab_id == want_id
        res = await session.send("Target.closeTarget", {"targetId": want_id}, timeout=4.0)
        closed_ok = bool(res.get("success", True)) if isinstance(res, dict) else True
        if was_warm_tab:
            # Detach only the closed tab session; keep the browser-level WebSocket alive (avoids re-prompting Chrome 136+ Allow).
            session.invalidate_tab_session()
        pages_after = await session.get_page_targets()
        remaining_ids = [str(t.get("targetId") or "") for t in pages_after if t.get("targetId") and str(t.get("targetId")) != want_id]
        next_active = state.active_target_id
        if state.active_target_id == want_id:
            next_active = remaining_ids[0] if remaining_ids else None
            store.update_session(
                cdp_http=target_http,
                cdp_port=target_port,
                ownership=ownership,
                active_target_id=next_active,
            )
        visibility = await host.async_get_window_visibility_state(session=session)
        window_count = await host.async_count_visible_windows(session=session)

    return (
        {
            "closed": closed_ok,
            "closed_target_id": want_id,
            "active_target_id": next_active,
            "page_tab_count": len(remaining_ids),
            "window_count": window_count,
        },
        visibility,
        ownership,
    )

