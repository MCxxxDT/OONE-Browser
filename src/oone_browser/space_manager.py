"""Single-browser multi-window TaskSpace manager: isolated windows, tab ledgers, and per-window HWND pinning."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import sys
import time
from typing import Any

from .core.window_host import validate_chrome_start_url
from .errors import BrowserConnectionError, ErrorCode, InvalidArgsError, OoneBrowserError
from .overlay.protocol import is_overlay_process_alive
from .paths import BrowserPaths, make_space_profile_name, split_space_profile_name, validate_profile_name
from .state_store import CrossProcessFileLock, ProfileStateStore


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read_spaces_doc(paths: BrowserPaths, host_profile: str) -> dict[str, dict[str, Any]]:
    meta_path = paths.spaces_meta_path(host_profile)
    if not meta_path.is_file():
        return {}
    try:
        parsed = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    spaces = parsed.get("spaces") if isinstance(parsed, dict) else None
    if not isinstance(spaces, dict):
        return {}
    return {str(k): dict(v) for k, v in spaces.items() if isinstance(v, dict)}


def _write_spaces_doc(paths: BrowserPaths, host_profile: str, spaces: dict[str, dict[str, Any]]) -> Path:
    meta_path = paths.spaces_meta_path(host_profile)
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"host_profile": host_profile, "spaces": spaces, "updated_at_utc": _utc_now_iso()}
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    tmp_path = meta_path.with_name(f".{meta_path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | int(getattr(os, "O_NOFOLLOW", 0))
    fd = os.open(str(tmp_path), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
        if os.name != "nt":
            with suppress(OSError):
                os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, meta_path)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    return meta_path


def get_space_record(paths: BrowserPaths, profile: str) -> dict[str, Any] | None:
    """Return persisted Space metadata if `profile` is a space profile (`<host>__space__<name>`)."""
    host_profile, space_name = split_space_profile_name(profile)
    if not space_name:
        return None
    return _read_spaces_doc(paths, host_profile).get(space_name)


def get_space_pinned_hwnd(paths: BrowserPaths, profile: str) -> int:
    """Return pinned OS window HWND/ID for a Space profile, or 0 for unpinned regular profiles."""
    rec = get_space_record(paths, profile)
    if not rec:
        return 0
    try:
        return max(0, int(rec.get("pinned_hwnd") or 0))
    except (TypeError, ValueError):
        return 0


def _snapshot_os_browser_hwnds(target_pids: list[int]) -> set[int]:
    if not target_pids or sys.platform != "win32":
        return set()
    from .platform.windows import enum_win32_primary_browser_hwnds

    ok, hwnds = enum_win32_primary_browser_hwnds({int(p) for p in target_pids if int(p) > 0})
    return {int(h) for h in hwnds if int(h) > 0} if ok else set()


async def _wait_for_new_os_hwnd(
    target_pids: list[int],
    before_hwnds: set[int],
    *,
    timeout: float = 1.6,
) -> int:
    if not target_pids or sys.platform != "win32":
        return 0
    deadline = time.monotonic() + max(0.2, float(timeout))
    while time.monotonic() < deadline:
        after = await asyncio.to_thread(_snapshot_os_browser_hwnds, target_pids)
        diff = sorted(after - before_hwnds)
        if diff:
            return int(diff[0])
        await asyncio.sleep(0.05)
    return 0


async def _query_window_for_target(session: Any, target_id: str) -> tuple[int | None, dict[str, Any] | None]:
    win_id: int | None = None
    bounds: dict[str, Any] | None = None
    with suppress(Exception):
        res = await session.send("Browser.getWindowForTarget", {"targetId": target_id}, timeout=2.0)
        if isinstance(res, dict) and isinstance(res.get("windowId"), int):
            win_id = int(res["windowId"])
            if isinstance(res.get("bounds"), dict):
                bounds = dict(res["bounds"])
    if win_id is not None and bounds is None:
        with suppress(Exception):
            b_res = await session.send("Browser.getWindowBounds", {"windowId": win_id}, timeout=2.0)
            if isinstance(b_res, dict) and isinstance(b_res.get("bounds"), dict):
                bounds = dict(b_res["bounds"])
    return win_id, bounds


async def collect_space_target_ids(
    session: Any,
    *,
    window_id: int | None,
    recorded_target_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Return live page targets belonging strictly to `window_id` (falling back to recorded IDs if unavailable)."""
    pages = await session.get_page_targets()
    if window_id is None:
        known = set(recorded_target_ids or ())
        return [p for p in pages if str(p.get("targetId") or "") in known]

    matched: list[dict[str, Any]] = []
    any_win_supported = False
    for page in pages:
        tid = str(page.get("targetId") or "")
        if not tid:
            continue
        wid, _ = await _query_window_for_target(session, tid)
        if wid is not None:
            any_win_supported = True
            if wid == window_id:
                matched.append(page)
    if any_win_supported:
        return matched
    known = set(recorded_target_ids or ())
    return [p for p in pages if str(p.get("targetId") or "") in known]


async def _ensure_host_browser_ready(
    service: Any,
    *,
    clean_host: str,
    cdp_http: str | None,
    port: int | None,
    attach_only: bool,
    managed_only: bool,
    browser_exe: str | None,
    wait_timeout: float,
) -> tuple[str, int]:
    host_state = service.get_store(clean_host).load_state()
    host_http = cdp_http or host_state.cdp_http
    host_port = int(port or host_state.cdp_port or 0)
    if host_http and host_port > 0 and await service._sessions._is_cdp_reachable(host_http):
        return host_http, host_port

    st_resp = await service.start(
        profile=clean_host,
        cdp_http=cdp_http,
        port=port,
        attach_only=attach_only,
        managed_only=managed_only,
        browser_exe=browser_exe,
        wait_timeout=wait_timeout,
        overlay=False,
        persist_overlay_opt_out=False,
    )
    if not st_resp.ok or not isinstance(st_resp.data, dict):
        err = st_resp.error
        err_code = ErrorCode(err.code) if err and err.code in {e.value for e in ErrorCode} else ErrorCode.BROWSER_NOT_RUNNING
        raise BrowserConnectionError(err.message if err else f"Failed to start host browser for profile '{clean_host}'.", code=err_code)
    host_http = str(st_resp.data.get("cdp_http") or "")
    host_port = int(st_resp.data.get("cdp_port") or 0)
    if not host_http or host_port <= 0:
        raise BrowserConnectionError(f"Host profile '{clean_host}' has no active CDP endpoint.", code=ErrorCode.BROWSER_NOT_RUNNING)
    return host_http, host_port


async def _open_or_reuse_space_window(
    session: Any,
    *,
    existing: dict[str, Any] | None,
    host_port: int,
    url: str | None,
    safe_url: str,
    target_pids: list[int],
) -> tuple[str, int | None, dict[str, Any] | None, int, bool]:
    if existing and int(existing.get("cdp_port") or 0) == host_port:
        live_pages = await collect_space_target_ids(
            session,
            window_id=existing.get("window_id"),
            recorded_target_ids=list(existing.get("target_ids") or ()),
        )
        if live_pages:
            pref = str(existing.get("active_target_id") or "")
            active_tid = pref if any(str(p.get("targetId")) == pref for p in live_pages) else str(live_pages[0]["targetId"])
            window_id, window_bounds = await _query_window_for_target(session, active_tid)
            if url:
                await session.attach_target_id(active_tid)
                await session.send("Page.navigate", {"url": safe_url}, session_id=session.sid)
            return active_tid, window_id, window_bounds, int(existing.get("pinned_hwnd") or 0), True

    before_hwnds = await asyncio.to_thread(_snapshot_os_browser_hwnds, target_pids)
    created = await session.send("Target.createTarget", {"url": safe_url, "newWindow": True, "width": 1280, "height": 860})
    active_tid = str((created or {}).get("targetId") or "")
    if not active_tid:
        raise OoneBrowserError(ErrorCode.CDP_CONNECTION_FAILED, "Chrome failed to create dedicated Space window.")
    if url:
        from .page_meta import wait_for_navigation_commit

        with suppress(OoneBrowserError, OSError, TimeoutError):
            await session.attach_target_id(active_tid)
            await wait_for_navigation_commit(session, expected_url=safe_url, timeout=8.0, wait_until="auto")
    window_id, window_bounds = await _query_window_for_target(session, active_tid)
    pinned_hwnd = await _wait_for_new_os_hwnd(target_pids, before_hwnds)
    return active_tid, window_id, window_bounds, pinned_hwnd, False


async def start_or_reuse_space(
    service: Any,
    *,
    name: str,
    host_profile: str = "default",
    url: str | None = None,
    cdp_http: str | None = None,
    port: int | None = None,
    attach_only: bool = False,
    managed_only: bool = False,
    browser_exe: str | None = None,
    wait_timeout: float = 10.0,
    overlay: bool | None = None,
) -> dict[str, Any]:
    """Create or reuse an isolated browser window Space on top of one shared Chrome instance."""
    clean_name = validate_profile_name(name)
    clean_host, nested = split_space_profile_name(host_profile)
    if nested is not None:
        raise InvalidArgsError("Cannot nest a space inside another space; pass the base host --profile.")
    space_prof = make_space_profile_name(clean_host, clean_name)

    host_http, host_port = await _ensure_host_browser_ready(
        service,
        clean_host=clean_host,
        cdp_http=cdp_http,
        port=port,
        attach_only=attach_only,
        managed_only=managed_only,
        browser_exe=browser_exe,
        wait_timeout=wait_timeout,
    )
    safe_url = validate_chrome_start_url(url) if url else "about:blank"
    target_pids = service._resolve_overlay_target_pids(clean_host, host_port)
    lock = CrossProcessFileLock(service.paths.spaces_lock_path(clean_host), timeout=15.0)
    async with lock.acquire():
        spaces = _read_spaces_doc(service.paths, clean_host)
        existing = spaces.get(clean_name)
        async with service._sessions.browser_session(profile=clean_host, cdp_http=host_http, cdp_port=host_port) as session:
            active_tid, window_id, window_bounds, pinned_hwnd, reused = await _open_or_reuse_space_window(
                session, existing=existing, host_port=host_port, url=url, safe_url=safe_url, target_pids=target_pids
            )
            live_after = await collect_space_target_ids(session, window_id=window_id, recorded_target_ids=[active_tid])
            tids = [str(p.get("targetId")) for p in live_after if p.get("targetId")] or [active_tid]
            spaces[clean_name] = {
                "name": clean_name, "host_profile": clean_host, "space_profile": space_prof,
                "cdp_http": host_http, "cdp_port": host_port, "window_id": window_id,
                "window_bounds": window_bounds, "pinned_hwnd": pinned_hwnd,
                "target_ids": tids, "active_target_id": active_tid,
                "created_at_utc": (existing or {}).get("created_at_utc") or _utc_now_iso(),
                "updated_at_utc": _utc_now_iso(),
            }
            _write_spaces_doc(service.paths, clean_host, spaces)

    service.paths.ensure_profile_dirs(space_prof)
    space_store = service.get_store(space_prof)
    space_store.update_session(
        cdp_http=host_http, cdp_port=host_port, ownership="external", active_target_id=active_tid, owned_pids=[]
    )
    if space_store.get_control_status().status == "aborted":
        space_store.set_control_status("running", reason="")

    from .overlay import is_auto_overlay_enabled

    want_overlay = is_auto_overlay_enabled(overlay if overlay is not None else service._auto_overlay)
    opt_out = service.paths.overlay_disabled_flag_path(space_prof)
    with suppress(OSError):
        opt_out.touch() if overlay is False else opt_out.unlink(missing_ok=True)
    ov_state: dict[str, Any] | None = None
    if want_overlay and target_pids:
        ov_state = await asyncio.to_thread(
            service._overlay.start, profile=space_prof, cdp_port=host_port, target_pids=target_pids, target_hwnd=pinned_hwnd
        )
        service._overlay.notify_action(space_prof, "start", label=f"空间 {clean_name} 已就绪")

    return {
        "space": clean_name, "host_profile": clean_host, "space_profile": space_prof,
        "cdp_http": host_http, "cdp_port": host_port, "window_id": window_id, "pinned_hwnd": pinned_hwnd,
        "target_id": active_tid, "tab_count": len(tids), "reused_existing": reused, "overlay": ov_state,
    }


async def list_spaces(service: Any, *, host_profile: str = "default") -> dict[str, Any]:
    """List recorded multi-window Spaces on `host_profile` with live tab count and pause/overlay status."""
    clean_host, _ = split_space_profile_name(host_profile)
    spaces = _read_spaces_doc(service.paths, clean_host)
    items: list[dict[str, Any]] = []
    for sname, rec in sorted(spaces.items()):
        space_prof = str(rec.get("space_profile") or make_space_profile_name(clean_host, sname))
        ctrl = "running"
        db_path = service.paths.state_db_path(space_prof)
        if db_path.is_file():
            with suppress(OSError, ValueError):
                ctrl = ProfileStateStore(db_path, profile=space_prof).get_control_status().status
        ov_alive = is_overlay_process_alive(service.paths, space_prof, cleanup_stale=False) is not None
        items.append(
            {
                "space": sname,
                "space_profile": space_prof,
                "host_profile": clean_host,
                "cdp_port": int(rec.get("cdp_port") or 0),
                "window_id": rec.get("window_id"),
                "pinned_hwnd": int(rec.get("pinned_hwnd") or 0),
                "active_target_id": rec.get("active_target_id"),
                "tab_count": len(rec.get("target_ids") or ()),
                "control_status": ctrl,
                "overlay_running": ov_alive,
                "updated_at_utc": rec.get("updated_at_utc"),
            }
        )
    return {"host_profile": clean_host, "count": len(items), "spaces": items}


async def finish_space(
    service: Any,
    *,
    name: str,
    host_profile: str = "default",
    keep: bool = False,
) -> dict[str, Any]:
    """Close only this Space's window/tabs (unless `keep=True`) and stop its overlay without touching other windows."""
    clean_name = validate_profile_name(name)
    clean_host, _ = split_space_profile_name(host_profile)
    space_prof = make_space_profile_name(clean_host, clean_name)

    await asyncio.to_thread(service._overlay.stop, space_prof)
    with suppress(OSError):
        service.paths.overlay_disabled_flag_path(space_prof).unlink(missing_ok=True)

    closed_targets: list[str] = []
    lock = CrossProcessFileLock(service.paths.spaces_lock_path(clean_host), timeout=15.0)
    async with lock.acquire():
        spaces = _read_spaces_doc(service.paths, clean_host)
        rec = spaces.get(clean_name)
        if rec and not keep:
            cdp_http = str(rec.get("cdp_http") or "")
            cdp_port = int(rec.get("cdp_port") or 0)
            if cdp_http and cdp_port > 0 and await service._sessions._is_cdp_reachable(cdp_http):
                with suppress(OoneBrowserError, OSError, TimeoutError):
                    async with service._sessions.browser_session(
                        profile=clean_host, cdp_http=cdp_http, cdp_port=cdp_port
                    ) as session:
                        live_pages = await collect_space_target_ids(
                            session,
                            window_id=rec.get("window_id"),
                            recorded_target_ids=list(rec.get("target_ids") or ()),
                        )
                        for p in live_pages:
                            tid = str(p.get("targetId") or "")
                            if not tid:
                                continue
                            with suppress(Exception):
                                await session.send("Target.closeTarget", {"targetId": tid}, timeout=2.0)
                                closed_targets.append(tid)
        if clean_name in spaces:
            spaces.pop(clean_name, None)
            _write_spaces_doc(service.paths, clean_host, spaces)

    await service._sessions.invalidate_warm_session(space_prof)
    if service.paths.state_db_path(space_prof).is_file():
        with suppress(OSError, ValueError):
            service.get_store(space_prof).clear_session()

    return {
        "space": clean_name,
        "host_profile": clean_host,
        "space_profile": space_prof,
        "kept": bool(keep),
        "closed_tabs": closed_targets,
        "closed_count": len(closed_targets),
        "host_browser_untouched": True,
    }
