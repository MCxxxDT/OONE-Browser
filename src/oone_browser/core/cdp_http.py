"""CDP WebSocket transport protocol, denylist constants, and HTTP `/json/version` discovery."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from contextlib import suppress
import inspect
import json
import os
from pathlib import Path
import socket
import sys
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx
import websockets

from ..errors import ActionTimeoutError, BrowserConnectionError, ErrorCode, ForbiddenCdpMethodError

FORBIDDEN_CDP_METHODS: frozenset[str] = frozenset(
    {
        "Runtime.enable",
        "Console.enable",
        "Debugger.enable",
        "Log.enable",
    }
)
FORBIDDEN_METHODS_LOWER: frozenset[str] = frozenset(m.lower() for m in FORBIDDEN_CDP_METHODS)

STALE_TARGET_SESSION_TOKENS: tuple[str, ...] = (
    "-32001",
    "session with given id",
    "no target with given id",
    "target closed",
    "inspected target navigated or closed",
)


def is_stale_target_session_error(exc: BaseException | str) -> bool:
    """Return True if an exception/message indicates an invalidated CDP target or tab session."""
    err_low = str(exc).lower()
    return any(tok in err_low for tok in STALE_TARGET_SESSION_TOKENS)


@runtime_checkable
class CdpWebSocket(Protocol):
    """Minimal async WebSocket transport interface (satisfied by websockets & offline doubles)."""

    async def send(self, data: str) -> None: ...

    async def recv(self) -> str | bytes: ...

    async def close(self) -> None: ...


_WS_CONNECT_SUPPORTS_PROXY: bool = "proxy" in inspect.signature(websockets.connect).parameters


async def default_ws_connect(ws_url: str, timeout: float) -> CdpWebSocket:
    # Connect directly without Origin or system proxy so loopback CDP never tunnels via HTTP_PROXY.
    kwargs: dict[str, Any] = {
        "origin": None,
        "open_timeout": timeout,
        "max_size": None,
    }
    if _WS_CONNECT_SUPPORTS_PROXY:
        kwargs["proxy"] = None
    return await websockets.connect(ws_url, **kwargs)


_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})


def is_remote_cdp_allowed() -> bool:
    """Opt-in escape hatch (`OONE_BROWSER_ALLOW_REMOTE_CDP=1`) for intentional remote CDP tunnels."""
    return os.environ.get("OONE_BROWSER_ALLOW_REMOTE_CDP", "").strip().lower() in {"1", "true", "yes"}


def assert_loopback_cdp_url(raw_url: str, *, allow_pipe: bool = False) -> None:
    """Reject non-loopback CDP HTTP/WS URLs by default to prevent SSRF and remote WS hijacking."""
    clean = str(raw_url or "").strip()
    if allow_pipe and clean.startswith("pipe://"):
        return
    if is_remote_cdp_allowed():
        return
    parsed = urlsplit(clean)
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        raise BrowserConnectionError(
            f"Refusing non-loopback CDP endpoint {clean!r} (set OONE_BROWSER_ALLOW_REMOTE_CDP=1 to override).",
            code=ErrorCode.CDP_CONNECTION_FAILED,
        )


def _default_devtools_active_port_paths() -> list[Path]:
    """Return standard Chromium user-data `DevToolsActivePort` paths for the current OS."""
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA") or ""
        if not local_app:
            return []
        root = Path(local_app)
        return [
            root / "Google" / "Chrome" / "User Data" / "DevToolsActivePort",
            root / "Google" / "Chrome Beta" / "User Data" / "DevToolsActivePort",
            root / "Google" / "Chrome SxS" / "User Data" / "DevToolsActivePort",
            root / "Microsoft" / "Edge" / "User Data" / "DevToolsActivePort",
            root / "BraveSoftware" / "Brave-Browser" / "User Data" / "DevToolsActivePort",
        ]
    home = Path.home()
    if sys.platform == "darwin":
        base = home / "Library" / "Application Support"
        return [
            base / "Google" / "Chrome" / "DevToolsActivePort",
            base / "Google" / "Chrome Beta" / "DevToolsActivePort",
            base / "Google" / "Chrome Canary" / "DevToolsActivePort",
            base / "Microsoft Edge" / "DevToolsActivePort",
            base / "BraveSoftware" / "Brave-Browser" / "DevToolsActivePort",
            base / "Arc" / "User Data" / "DevToolsActivePort",
        ]
    cfg = home / ".config"
    return [
        cfg / "google-chrome" / "DevToolsActivePort",
        cfg / "chromium" / "DevToolsActivePort",
        cfg / "microsoft-edge" / "DevToolsActivePort",
        cfg / "BraveSoftware" / "Brave-Browser" / "DevToolsActivePort",
    ]


def _is_loopback_port_listening(host: str, port: int, timeout: float = 0.4) -> bool:
    connect_host = "127.0.0.1" if host in {"localhost", "127.0.0.1", ""} else host
    try:
        with socket.create_connection((connect_host, port), timeout=timeout):
            return True
    except OSError:
        return False


def discover_devtools_active_port_ws_url(
    port: int,
    *,
    host: str = "127.0.0.1",
    candidate_paths: Sequence[Path] | None = None,
    check_socket: bool = True,
) -> str | None:
    """Resolve `ws://127.0.0.1:<port>/devtools/browser/...` from `DevToolsActivePort` files."""
    if port <= 0:
        return None
    paths = list(candidate_paths) if candidate_paths is not None else _default_devtools_active_port_paths()
    ws_host = "[::1]" if host == "::1" else "127.0.0.1"
    for path in paths:
        try:
            if not path.is_file():
                continue
            lines = [ln.strip() for ln in path.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]
        except OSError:
            continue
        if len(lines) < 2:
            continue
        with suppress(ValueError):
            file_port = int(lines[0])
            ws_path = lines[1]
            if (
                file_port == port
                and ws_path.startswith("/devtools/browser/")
                and ".." not in ws_path
                and not any(ch.isspace() for ch in ws_path)
            ):
                if check_socket and not _is_loopback_port_listening(host, port):
                    return None
                return f"ws://{ws_host}:{port}{ws_path}"
    return None


def _try_active_port_fallback(cdp_http: str) -> dict[str, Any] | None:
    parsed = urlsplit(cdp_http)
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        return None
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return None
    ws_url = discover_devtools_active_port_ws_url(port, host=host)
    if not ws_url:
        return None
    return {"webSocketDebuggerUrl": ws_url, "source": "devtools_active_port"}


async def discover_cdp_version(
    cdp_http: str = "http://127.0.0.1:9222",
    *,
    timeout: float = 2.0,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Query `/json/version` (bypassing proxies), falling back to `DevToolsActivePort` on HTTP 404."""
    assert_loopback_cdp_url(cdp_http)
    version_url = f"{cdp_http.rstrip('/')}/json/version"
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(trust_env=False, timeout=timeout)
    try:
        response = await client.get(version_url, timeout=timeout)
        if response.status_code == 404:
            fallback = _try_active_port_fallback(cdp_http)
            if fallback is not None:
                return fallback
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not payload.get("webSocketDebuggerUrl"):
            raise BrowserConnectionError(
                f"Invalid /json/version payload from {version_url}",
                code=ErrorCode.CDP_CONNECTION_FAILED,
            )
        assert_loopback_cdp_url(str(payload["webSocketDebuggerUrl"]))
        return payload
    except BrowserConnectionError:
        raise
    except (httpx.HTTPError, OSError, TimeoutError, ValueError) as exc:
        raise BrowserConnectionError(
            f"Failed to probe CDP endpoint {version_url}: {type(exc).__name__}: {exc}",
            code=ErrorCode.CDP_CONNECTION_FAILED,
        ) from exc
    finally:
        if owns_client:
            await client.aclose()


async def find_page_window_id(session: Any) -> int | None:
    """Resolve the Chromium Browser windowId for the bound (or first open) page target."""
    from contextlib import suppress

    if session.tab_id:
        with suppress(Exception):
            win = await session.send("Browser.getWindowForTarget", {"targetId": session.tab_id})
            win_id = win.get("windowId")
            if isinstance(win_id, int):
                return win_id
    for target in await session.get_page_targets():
        tid = target.get("targetId")
        if not tid:
            continue
        with suppress(Exception):
            win = await session.send("Browser.getWindowForTarget", {"targetId": tid})
            win_id = win.get("windowId")
            if isinstance(win_id, int):
                return win_id
    return None


async def restore_browser_window(session: Any) -> bool:
    """Restore browser window to normal state and move offscreen bounds onscreen."""
    from contextlib import suppress

    win_id = await find_page_window_id(session)
    if win_id is None:
        return False
    with suppress(Exception):
        await session.send(
            "Browser.setWindowBounds",
            {"windowId": win_id, "bounds": {"windowState": "normal"}},
        )
    with suppress(Exception):
        resp = await session.send("Browser.getWindowBounds", {"windowId": win_id})
        bounds = resp.get("bounds") if isinstance(resp.get("bounds"), dict) else {}
        left = int(bounds.get("left", 0))
        top = int(bounds.get("top", 0))
        width = int(bounds.get("width", 0)) or 1280
        height = int(bounds.get("height", 0)) or 860
        if not (-1000 < left < 20000 and -1000 < top < 20000):
            await session.send(
                "Browser.setWindowBounds",
                {
                    "windowId": win_id,
                    "bounds": {
                        "left": 100,
                        "top": 80,
                        "width": max(1024, min(width, 1920)),
                        "height": max(700, min(height, 1200)),
                        "windowState": "normal",
                    },
                },
            )
    return True


def clear_session_isolated_worlds(session: Any) -> None:
    """Clear cached main frame ID and isolated-world execution contexts on a CDP session."""
    if hasattr(session, "_main_frame_id"):
        session._main_frame_id = None
    world_ids = getattr(session, "_isolated_world_ids", None)
    if isinstance(world_ids, dict):
        world_ids.clear()


async def get_session_main_frame_id(session: Any, *, timeout: float = 3.0) -> str | None:
    """Read and cache the main frame ID via Page.getFrameTree without enabling Page/Runtime."""
    from ..errors import OoneBrowserError

    if not session.sid:
        return None
    cached = getattr(session, "_main_frame_id", None)
    if isinstance(cached, str) and cached:
        return cached
    try:
        res = await session.send("Page.getFrameTree", session_id=session.sid, timeout=timeout)
        frame_tree = res.get("frameTree")
        if isinstance(frame_tree, dict):
            frame = frame_tree.get("frame")
            if isinstance(frame, dict) and frame.get("id"):
                fid = str(frame["id"])
                if hasattr(session, "_main_frame_id"):
                    session._main_frame_id = fid
                return fid
    except (OoneBrowserError, OSError, TimeoutError):
        return None
    return None


async def get_session_all_frame_ids(session: Any, *, timeout: float = 3.0) -> list[str]:
    """Return main frame ID followed by child frame IDs from Page.getFrameTree."""
    from ..errors import OoneBrowserError

    if not session.sid:
        return []
    try:
        res = await session.send("Page.getFrameTree", session_id=session.sid, timeout=timeout)
    except (OoneBrowserError, OSError, TimeoutError):
        return []
    frame_ids: list[str] = []

    def _walk(node: Any) -> None:
        if not isinstance(node, dict):
            return
        frame = node.get("frame")
        if isinstance(frame, dict) and frame.get("id"):
            frame_ids.append(str(frame["id"]))
        for child in node.get("childFrames") or ():
            _walk(child)

    _walk(res.get("frameTree"))
    if frame_ids and hasattr(session, "_main_frame_id"):
        session._main_frame_id = frame_ids[0]
    return frame_ids


async def _create_isolated_context_locked(
    session: Any,
    *,
    frame_id: str | None,
    timeout: float,
) -> int | None:
    from ..errors import OoneBrowserError

    if not session.sid:
        return None
    fid = frame_id or await session.get_main_frame_id(timeout=timeout)
    if not fid:
        return None
    cache_key = (session.sid, fid)
    cached = session._isolated_world_ids.get(cache_key)
    if cached is not None:
        return cached
    try:
        res = await session.send(
            "Page.createIsolatedWorld",
            {"frameId": fid, "worldName": ""},
            session_id=session.sid,
            timeout=timeout,
        )
        ctx_id = res.get("executionContextId")
        if isinstance(ctx_id, int) and ctx_id > 0:
            session._isolated_world_ids[cache_key] = ctx_id
            return ctx_id
    except (OoneBrowserError, OSError, TimeoutError):
        return None
    return None


async def ensure_session_isolated_context(
    session: Any,
    *,
    frame_id: str | None = None,
    timeout: float = 3.0,
) -> int | None:
    """Create or reuse a cached Page.createIsolatedWorld execution context for `frame_id`."""
    if not session.sid:
        return None
    fast_fid = frame_id or getattr(session, "_main_frame_id", None)
    if isinstance(fast_fid, str) and fast_fid:
        cached = session._isolated_world_ids.get((session.sid, fast_fid))
        if cached is not None:
            return cached
    lock = getattr(session, "_isolated_world_lock", None)
    if lock is not None:
        async with lock:
            return await _create_isolated_context_locked(session, frame_id=frame_id, timeout=timeout)
    return await _create_isolated_context_locked(session, frame_id=frame_id, timeout=timeout)


async def evaluate_session_isolated(
    session: Any,
    expression: str,
    *,
    frame_id: str | None = None,
    await_promise: bool = True,
    return_by_value: bool = True,
    timeout: float | None = None,
    allow_main_world_fallback: bool = False,
) -> Any:
    """Evaluate JS strictly inside a Page.createIsolatedWorld context (zero main-world footprint)."""
    from ..errors import ActionTimeoutError, OoneBrowserError, TargetNotFoundError

    eff_timeout = timeout if timeout is not None else 4.0
    for attempt in range(2):
        ctx_id = await session._ensure_isolated_context(
            frame_id=frame_id,
            timeout=min(3.0, eff_timeout),
        )
        if ctx_id is None:
            break
        params: dict[str, Any] = {
            "expression": expression,
            "contextId": ctx_id,
            "returnByValue": return_by_value,
            "awaitPromise": await_promise,
        }
        try:
            reply = await session.send(
                "Runtime.evaluate",
                params,
                session_id=session.sid,
                timeout=timeout,
            )
        except OoneBrowserError as exc:
            if exc.code == ErrorCode.JS_DIALOG_OPEN or isinstance(
                exc, (ActionTimeoutError, TargetNotFoundError, BrowserConnectionError)
            ):
                raise
            clear_session_isolated_worlds(session)
            if attempt == 0:
                continue
            break
        result_obj = reply.get("result")
        if not isinstance(result_obj, dict):
            return None
        if result_obj.get("subtype") == "error" or "exceptionDetails" in reply:
            exc_text = str(reply.get("exceptionDetails") or "").lower()
            if attempt == 0 and any(tok in exc_text for tok in ("cannot find context", "execution context")):
                clear_session_isolated_worlds(session)
                continue
            return None
        return result_obj.get("value")

    if allow_main_world_fallback:
        session._main_world_fallback_used = True
        return await session.evaluate(
            expression,
            await_promise=await_promise,
            return_by_value=return_by_value,
            timeout=timeout,
        )
    return None


async def try_recover_stale_js_dialog(
    session: Any,
    *,
    accept: bool = False,
    timeout: float = 1.5,
) -> bool:
    """Attempt to dismiss/accept an already-open JS dialog that predated this CDP session."""
    from ..errors import OoneBrowserError

    if not session.is_connected or not session.sid:
        return False
    policy_label = "accept" if accept else "dismiss"
    lock = getattr(session, "_dialog_lock", None)
    if lock is not None:
        async with lock:
            try:
                await session.send(
                    "Page.handleJavaScriptDialog",
                    {"accept": bool(accept)},
                    session_id=session.sid,
                    timeout=timeout,
                )
            except (OoneBrowserError, OSError, TimeoutError):
                return False
            session._active_dialog = None
    else:
        try:
            await session.send(
                "Page.handleJavaScriptDialog",
                {"accept": bool(accept)},
                session_id=session.sid,
                timeout=timeout,
            )
        except (OoneBrowserError, OSError, TimeoutError):
            return False
        session._active_dialog = None
    session._handled_dialogs.append(
        {
            "type": "unknown",
            "message": "",
            "url": "",
            "default_prompt": "",
            "has_browser_handler": True,
            "policy_applied": policy_label,
            "handled": True,
            "recovered_stale_dialog": True,
        }
    )
    if len(session._handled_dialogs) > 32:
        del session._handled_dialogs[:-32]
    return True


async def maybe_recover_dialog_on_timeout(
    session: Any,
    clean_method: str,
    session_id: str | None,
    eff_timeout: float,
    *,
    allow_retry: bool,
) -> bool:
    """When a tab CDP command times out under dismiss/accept policy, try clearing a stale JS dialog once."""
    if (
        not allow_retry
        or not session_id
        or session.dialog_policy not in {"dismiss", "accept"}
        or clean_method.startswith(("Target.", "Browser."))
        or clean_method in {"Page.handleJavaScriptDialog", "Page.disable", "Page.enable"}
    ):
        return False
    return await try_recover_stale_js_dialog(
        session,
        accept=(session.dialog_policy == "accept"),
        timeout=min(1.5, eff_timeout),
    )


def _clear_pending_ids(session: Any, msg_entries: Sequence[tuple[int, str, Any]]) -> None:
    for msg_id, _, _ in msg_entries:
        session._pending.pop(msg_id, None)
        session._pending_methods.pop(msg_id, None)


async def send_session_pipelined(
    session: Any,
    calls: Sequence[tuple[str, dict[str, Any]]],
    *,
    session_id: str | None = None,
    timeout: float | None = None,
) -> list[dict[str, Any]]:
    """Pipeline ordered CDP commands on the wire before awaiting replies (enables native coalesced pointers)."""
    if not calls:
        return []
    if len(calls) == 1:
        method, params = calls[0]
        return [await session.send(method, params, session_id=session_id, timeout=timeout)]

    cleaned: list[tuple[str, dict[str, Any]]] = []
    for method, params in calls:
        clean = method.strip()
        if clean.lower() in FORBIDDEN_METHODS_LOWER:
            raise ForbiddenCdpMethodError(clean)
        cleaned.append((clean, params))

    ws = session._ws
    if ws is None:
        raise BrowserConnectionError(
            f"Cannot send {cleaned[0][0]}: CDP session is not connected",
            code=ErrorCode.CDP_CONNECTION_FAILED,
        )
    await session._guard_active_js_dialog(cleaned[0][0], session_id)

    loop = asyncio.get_running_loop()
    eff_timeout = session._command_timeout if timeout is None else timeout
    msg_entries: list[tuple[int, str, asyncio.Future[dict[str, Any]]]] = []
    try:
        for clean, params in cleaned:
            session._mid += 1
            msg_id = session._mid
            payload: dict[str, Any] = {"id": msg_id, "method": clean, "params": params or {}}
            if session_id:
                payload["sessionId"] = session_id
            fut: asyncio.Future[dict[str, Any]] = loop.create_future()
            session._pending[msg_id] = fut
            session._pending_methods[msg_id] = clean
            msg_entries.append((msg_id, clean, fut))
            try:
                await ws.send(json.dumps(payload, ensure_ascii=False))
            except (OSError, RuntimeError, ValueError, websockets.exceptions.WebSocketException) as exc:
                raise BrowserConnectionError(
                    f"CDP WebSocket send failed ({clean}): {type(exc).__name__}: {exc}",
                    code=ErrorCode.CDP_CONNECTION_FAILED,
                ) from exc

        replies = await asyncio.wait_for(
            asyncio.gather(*(fut for _, _, fut in msg_entries)),
            timeout=eff_timeout,
        )
    except TimeoutError as exc:
        _clear_pending_ids(session, msg_entries)
        raise ActionTimeoutError(
            f"Pipelined CDP command timed out: {cleaned[0][0]}",
            details={"method": cleaned[0][0], "batch_size": len(cleaned)},
        ) from exc
    except BaseException:
        _clear_pending_ids(session, msg_entries)
        raise

    results: list[dict[str, Any]] = []
    for (_, clean, _), reply in zip(msg_entries, replies, strict=True):
        if "error" in reply:
            session._raise_cdp_reply_error(clean, session_id, reply["error"])
        res = reply.get("result")
        results.append(dict(res) if isinstance(res, dict) else {})
    return results

