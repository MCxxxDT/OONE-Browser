"""CDP WebSocket transport protocol, denylist constants, and HTTP `/json/version` discovery."""

from __future__ import annotations

import inspect
from typing import Any, Protocol, runtime_checkable

import httpx
import websockets

from ..errors import BrowserConnectionError, ErrorCode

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


async def discover_cdp_version(
    cdp_http: str = "http://127.0.0.1:9222",
    *,
    timeout: float = 2.0,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Query `/json/version` bypassing all system HTTP_PROXY/HTTPS_PROXY variables."""
    version_url = f"{cdp_http.rstrip('/')}/json/version"
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(trust_env=False, timeout=timeout)
    try:
        response = await client.get(version_url, timeout=timeout)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not payload.get("webSocketDebuggerUrl"):
            raise BrowserConnectionError(
                f"Invalid /json/version payload from {version_url}",
                code=ErrorCode.CDP_CONNECTION_FAILED,
            )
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


async def get_session_main_frame_id(session: Any, *, timeout: float = 3.0) -> str | None:
    """Read the main frame ID via Page.getFrameTree without enabling Page or Runtime domains."""
    from ..errors import OoneBrowserError

    if not session.sid:
        return None
    try:
        res = await session.send("Page.getFrameTree", session_id=session.sid, timeout=timeout)
        frame_tree = res.get("frameTree")
        if isinstance(frame_tree, dict):
            frame = frame_tree.get("frame")
            if isinstance(frame, dict) and frame.get("id"):
                return str(frame["id"])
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
    return frame_ids


async def ensure_session_isolated_context(
    session: Any,
    *,
    frame_id: str | None = None,
    timeout: float = 3.0,
) -> int | None:
    """Create or reuse a cached Page.createIsolatedWorld execution context for `frame_id`."""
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
    from ..errors import OoneBrowserError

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
            if exc.code == ErrorCode.JS_DIALOG_OPEN:
                raise
            session._isolated_world_ids.clear()
            if attempt == 0:
                continue
            break
        result_obj = reply.get("result")
        if not isinstance(result_obj, dict):
            return None
        if result_obj.get("subtype") == "error" or "exceptionDetails" in reply:
            exc_text = str(reply.get("exceptionDetails") or "").lower()
            if attempt == 0 and any(tok in exc_text for tok in ("cannot find context", "execution context")):
                session._isolated_world_ids.clear()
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

