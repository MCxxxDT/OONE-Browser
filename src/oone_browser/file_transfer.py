"""Zero-Runtime.enable file upload (`DOM.setFileInputFiles`) and download capture/listing."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from pathlib import Path
from typing import Any

from .core.clock import Clock, DEFAULT_CLOCK
from .core.redaction import redact_url
from .core.transport import RawCdpSession
from .errors import ActionTimeoutError, ErrorCode, InvalidArgsError, OoneBrowserError, TargetNotFoundError
from .paths import BrowserPaths
from .session_manager import read_page_fence
from .snapshot import resolve_ref_target
from .state_store import ProfileStateStore


def _validate_upload_files(files: list[str]) -> list[Path]:
    if not files:
        raise InvalidArgsError("Provide at least one local file path to upload.")
    resolved: list[Path] = []
    for raw in files:
        text = str(raw or "").strip()
        if not text:
            raise InvalidArgsError("Upload file path must be non-empty.")
        p = Path(text).expanduser().resolve()
        if not p.is_file():
            raise InvalidArgsError(
                f"Upload file does not exist or is not a regular file: {p}",
                details={"path": str(p)},
            )
        resolved.append(p)
    return resolved


async def upload_files_on_session(
    session: RawCdpSession,
    store: ProfileStateStore,
    *,
    files: list[str],
    ref: str | None = None,
    selector: str | None = None,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Attach local files to a page `<input type='file'>` via pure CDP `DOM.setFileInputFiles`."""
    resolved_files = _validate_upload_files(files)
    abs_paths = [str(p) for p in resolved_files]

    if ref is not None and selector is not None:
        raise InvalidArgsError("Provide either --ref or --selector for upload, not both.")

    target_node_id: int | None = None
    target_backend_id: int | None = None
    resolved_ref: str | None = None
    used_selector = str(selector or "input[type='file']").strip()

    if ref is not None:
        live_fence = await read_page_fence(session)
        elem = resolve_ref_target(
            store,
            ref,
            active_target_id=session.tab_id,
            live_fence=live_fence,
        )
        resolved_ref = elem.ref
        if elem.backend_node_id > 0:
            target_backend_id = elem.backend_node_id
        else:
            # Locate node at element's center via pure CDP DOM.getNodeForLocation (zero JS!).
            with suppress(Exception):
                loc_res = await session.send(
                    "DOM.getNodeForLocation",
                    {
                        "x": int(round(elem.bounds.center_x)),
                        "y": int(round(elem.bounds.center_y)),
                        "includeUserAgentShadowDOM": True,
                    },
                    session_id=session.sid,
                    timeout=min(3.0, timeout),
                )
                bnid = loc_res.get("backendNodeId")
                nid = loc_res.get("nodeId")
                if isinstance(bnid, int) and bnid > 0:
                    target_backend_id = bnid
                elif isinstance(nid, int) and nid > 0:
                    target_node_id = nid

    if target_node_id is None and target_backend_id is None:
        doc = await session.send(
            "DOM.getDocument",
            {"depth": 0, "pierce": True},
            session_id=session.sid,
            timeout=min(4.0, timeout),
        )
        root = doc.get("root") if isinstance(doc.get("root"), dict) else {}
        root_id = int(root.get("nodeId") or 0)
        if root_id <= 0:
            raise TargetNotFoundError(
                "Unable to obtain DOM document root for file upload.",
                code=ErrorCode.STALE_TARGET,
            )
        q_res = await session.send(
            "DOM.querySelector",
            {"nodeId": root_id, "selector": used_selector},
            session_id=session.sid,
            timeout=min(4.0, timeout),
        )
        nid = int(q_res.get("nodeId") or 0)
        if nid <= 0:
            raise TargetNotFoundError(
                f"No file input matched selector {used_selector!r} on the active page.",
                code=ErrorCode.STALE_TARGET,
                details={"selector": used_selector, "ref": resolved_ref},
            )
        target_node_id = nid

    cdp_params: dict[str, Any] = {"files": abs_paths}
    if target_backend_id is not None:
        cdp_params["backendNodeId"] = target_backend_id
    else:
        cdp_params["nodeId"] = target_node_id

    await session.send(
        "DOM.setFileInputFiles",
        cdp_params,
        session_id=session.sid,
        timeout=timeout,
    )
    out: dict[str, Any] = {
        "uploaded": True,
        "file_count": len(resolved_files),
        "file_names": [p.name for p in resolved_files],
        "selector": used_selector if resolved_ref is None else None,
    }
    if resolved_ref is not None:
        out["ref"] = resolved_ref
    return out


async def configure_download_directory(
    session: RawCdpSession,
    paths: BrowserPaths,
    profile: str = "default",
    *,
    timeout: float = 4.0,
) -> Path:
    """Direct browser downloads into the profile's isolated downloads directory (program dir stays read-only)."""
    dl_dir = paths.downloads_dir(profile)
    dl_dir.mkdir(parents=True, exist_ok=True)
    try:
        await session.send(
            "Browser.setDownloadBehavior",
            {
                "behavior": "allowAndName",
                "downloadPath": str(dl_dir),
                "eventsEnabled": True,
            },
            timeout=timeout,
        )
    except (OoneBrowserError, OSError, TimeoutError):
        await session.send(
            "Browser.setDownloadBehavior",
            {
                "behavior": "allow",
                "downloadPath": str(dl_dir),
                "eventsEnabled": True,
            },
            timeout=timeout,
        )
    return dl_dir


def list_profile_downloads(paths: BrowserPaths, profile: str = "default") -> dict[str, Any]:
    """List completed files inside the profile's isolated downloads directory."""
    dl_dir = paths.downloads_dir(profile)
    if not dl_dir.is_dir():
        return {"download_dir": str(dl_dir), "count": 0, "files": []}
    rows: list[tuple[float, dict[str, Any]]] = []
    for child in dl_dir.iterdir():
        if child.name.endswith((".crdownload", ".tmp")):
            continue
        try:
            if not child.is_file():
                continue
            st = child.stat()
        except OSError:
            continue
        rows.append(
            (
                float(st.st_mtime),
                {
                    "name": child.name,
                    "path": str(child),
                    "size_bytes": int(st.st_size),
                    "modified_at": round(float(st.st_mtime), 3),
                },
            )
        )
    rows.sort(key=lambda item: item[0], reverse=True)
    entries = [item[1] for item in rows]
    return {"download_dir": str(dl_dir), "count": len(entries), "files": entries}


def _safe_download_leaf_name(raw: str) -> str:
    """Extract a single safe leaf filename stripped of path traversal, drive/slash prefixes, and control chars."""
    text = str(raw or "").replace("\x00", "").strip()
    if not text:
        return ""
    # Split on both POSIX and Windows separators regardless of host OS.
    leaf = text.replace("\\", "/").rsplit("/", 1)[-1].strip()
    leaf = "".join(ch for ch in leaf if ord(ch) >= 32 and ch not in '<>:"|?*')
    if leaf in {"", ".", ".."}:
        return ""
    return leaf[:200]


def _resolve_contained_path(dl_dir: Path, leaf_name: str) -> Path | None:
    if not leaf_name:
        return None
    root = dl_dir.resolve()
    candidate = (root / leaf_name).resolve()
    if candidate.parent != root or not candidate.is_relative_to(root):
        return None
    return candidate


def _find_new_download_file(dl_dir: Path, before_files: set[str]) -> dict[str, Any] | None:
    current_files: list[tuple[float, int, Path]] = []
    for p in dl_dir.iterdir():
        if p.name.endswith((".crdownload", ".tmp")) or p.name in before_files:
            continue
        try:
            if not p.is_file():
                continue
            st = p.stat()
        except OSError:
            continue
        current_files.append((float(st.st_mtime), int(st.st_size), p))
    if not current_files:
        return None
    _mt, size_bytes, newest = max(current_files, key=lambda item: item[0])
    return {
        "completed": True,
        "download_dir": str(dl_dir),
        "path": str(newest),
        "suggested_filename": newest.name,
        "size_bytes": size_bytes,
        "source": "filesystem",
    }


def _finalize_cdp_download(dl_dir: Path, guid: str, meta: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    safe_suggested = _safe_download_leaf_name(str(meta.get("suggested_filename") or ""))
    safe_guid = _safe_download_leaf_name(str(guid or ""))
    suggested_path = _resolve_contained_path(dl_dir, safe_suggested)
    guid_path = _resolve_contained_path(dl_dir, safe_guid)

    final_path = suggested_path if (suggested_path is not None and suggested_path.is_file()) else None
    if final_path is None and guid_path is not None and guid_path.is_file():
        if suggested_path is not None and suggested_path != guid_path:
            with suppress(OSError):
                guid_path.replace(suggested_path)
                final_path = suggested_path
        if final_path is None:
            final_path = guid_path
    if final_path is None:
        final_path = suggested_path or guid_path or (dl_dir.resolve() / "download")
    size = int(final_path.stat().st_size) if final_path.is_file() else int(params.get("receivedBytes") or 0)
    return {
        "completed": True,
        "download_dir": str(dl_dir),
        "path": str(final_path),
        "suggested_filename": safe_suggested or final_path.name,
        "url": meta.get("url", ""),
        "size_bytes": size,
        "source": "cdp_event",
    }


async def wait_for_download_on_session(
    session: RawCdpSession,
    paths: BrowserPaths,
    profile: str = "default",
    *,
    timeout: float = 30.0,
    clock: Clock | None = None,
) -> dict[str, Any]:
    """Configure download directory and wait for a browser download to complete via CDP events."""
    clk = clock or DEFAULT_CLOCK
    dl_dir = await configure_download_directory(session, paths, profile)
    before_files = {p.name for p in dl_dir.iterdir() if p.is_file() and not p.name.endswith((".crdownload", ".tmp"))}

    queue, unsubscribe = session.subscribe_events(maxsize=256)
    seen_guid: dict[str, dict[str, Any]] = {}
    for prev_ev in session.events:
        if str(prev_ev.get("method") or "") != "Browser.downloadWillBegin":
            continue
        prev_p = prev_ev.get("params") if isinstance(prev_ev.get("params"), dict) else {}
        prev_guid = str(prev_p.get("guid") or "")
        if prev_guid:
            seen_guid[prev_guid] = {
                "guid": prev_guid,
                "suggested_filename": str(prev_p.get("suggestedFilename") or ""),
                "url": redact_url(str(prev_p.get("url") or "")),
            }
    total_wait = max(0.2, float(timeout))
    deadline = float(clk.monotonic()) + total_wait
    wall_elapsed = 0.0

    try:
        while float(clk.monotonic()) < deadline and wall_elapsed < total_wait:
            step = min(0.25, max(0.05, total_wait - wall_elapsed))
            before_mono = float(clk.monotonic())
            try:
                ev = await asyncio.wait_for(queue.get(), timeout=step)
            except TimeoutError:
                if float(clk.monotonic()) <= before_mono:
                    wall_elapsed += step
                found = _find_new_download_file(dl_dir, before_files)
                if found is not None:
                    return found
                continue

            method = str(ev.get("method") or "")
            params = ev.get("params") if isinstance(ev.get("params"), dict) else {}
            if method == "Browser.downloadWillBegin":
                guid = str(params.get("guid") or "")
                seen_guid[guid] = {
                    "guid": guid,
                    "suggested_filename": str(params.get("suggestedFilename") or ""),
                    "url": redact_url(str(params.get("url") or "")),
                }
            elif method == "Browser.downloadProgress":
                guid = str(params.get("guid") or "")
                state = str(params.get("state") or "").lower()
                meta = seen_guid.get(guid, {"guid": guid, "suggested_filename": "", "url": ""})
                if state == "canceled":
                    raise ActionTimeoutError(
                        f"Browser download was canceled ({meta.get('suggested_filename') or guid}).",
                        code=ErrorCode.ACTION_TIMEOUT,
                        details={"state": "canceled", **meta},
                    )
                if state == "completed":
                    return _finalize_cdp_download(dl_dir, guid, meta, params)
        raise ActionTimeoutError(
            f"Timed out after {total_wait:.1f}s waiting for browser download in {dl_dir}.",
            code=ErrorCode.ACTION_TIMEOUT,
            details={"download_dir": str(dl_dir), "timeout_seconds": total_wait},
        )
    finally:
        unsubscribe()
