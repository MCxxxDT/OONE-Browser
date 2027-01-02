"""Zero-Runtime.enable raw async CDP WebSocket transport with loopback proxy bypass."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
import json
from typing import Any

import httpx

from ..errors import (
    ActionTimeoutError,
    BrowserConnectionError,
    ErrorCode,
    ForbiddenCdpMethodError,
    OoneBrowserError,
    TargetNotFoundError,
)
from ..models import DialogPolicy
from .cdp_http import (
    FORBIDDEN_CDP_METHODS,
    FORBIDDEN_METHODS_LOWER as _FORBIDDEN_METHODS_LOWER,
    STALE_TARGET_SESSION_TOKENS,
    CdpWebSocket,
    assert_loopback_cdp_url as _assert_loopback_cdp_url,
    clear_session_isolated_worlds as _clear_session_isolated_worlds,
    default_ws_connect as _default_ws_connect,
    discover_cdp_version,
    ensure_session_isolated_context as _ensure_session_isolated_context,
    evaluate_session_isolated as _evaluate_session_isolated,
    find_page_window_id as _find_page_window_id,
    get_session_all_frame_ids as _get_session_all_frame_ids,
    get_session_main_frame_id as _get_session_main_frame_id,
    is_stale_target_session_error,
    restore_browser_window as _restore_browser_window,
    send_session_pipelined as _send_session_pipelined,
    try_recover_stale_js_dialog as _try_recover_stale_js_dialog,
    maybe_recover_dialog_on_timeout as _maybe_recover_dialog_on_timeout,
)
from .clock import Clock, DEFAULT_CLOCK
from .redaction import redact_text, redact_url

__all__ = [
    "CdpWebSocket",
    "FORBIDDEN_CDP_METHODS",
    "RawCdpSession",
    "STALE_TARGET_SESSION_TOKENS",
    "discover_cdp_version",
    "is_stale_target_session_error",
]


class RawCdpSession:
    """Browser-level raw async CDP session managing a reusable page tab without Runtime.enable."""

    def __init__(
        self,
        cdp_http: str = "http://127.0.0.1:9222",
        *,
        ws_factory: Callable[[str, float], Awaitable[CdpWebSocket]] | None = None,
        http_client: httpx.AsyncClient | None = None,
        command_timeout: float = 20.0,
        max_events: int = 2000,
        trim_events: int = 500,
        clock: Clock | None = None,
    ) -> None:
        self._cdp_http = cdp_http.rstrip("/")
        self._ws_factory = ws_factory or _default_ws_connect
        self._http_client = http_client
        self._command_timeout = float(command_timeout)
        self._max_events = max(100, int(max_events))
        self._trim_events = max(1, min(int(trim_events), self._max_events))
        self._clock: Clock = clock or DEFAULT_CLOCK

        self._ws: CdpWebSocket | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._pending_methods: dict[int, str] = {}
        self._mid = 0
        self._connect_lock = asyncio.Lock()
        self._network_lock = asyncio.Lock()
        self._page_lock = asyncio.Lock()
        self._dialog_lock = asyncio.Lock()
        self._isolated_world_lock = asyncio.Lock()
        self._network_refcount = 0
        self._page_refcount = 0

        self.tab_id: str | None = None
        self.sid: str | None = None
        self.is_reused_tab: bool = False
        self._events: list[dict[str, Any]] = []
        self._event_subscribers: dict[int, asyncio.Queue[dict[str, Any]]] = {}
        self._sub_seq = 0
        self._invalidation_listeners: dict[int, Callable[[str | None], None]] = {}
        self._inv_seq = 0
        self._attach_listeners: dict[int, Callable[[str | None], None]] = {}
        self._attach_seq = 0
        self._cursor_pos: tuple[float, float] | None = None
        self._focus_emulation_depth: int = 0
        self._main_frame_id: str | None = None
        self._isolated_world_ids: dict[tuple[str, str], int] = {}
        self._dialog_policy: DialogPolicy = "dismiss"
        self._active_dialog: dict[str, Any] | None = None
        self._handled_dialogs: list[dict[str, Any]] = []
        self._dialog_tasks: set[asyncio.Task[None]] = set()
        self._main_world_fallback_used: bool = False

    @property
    def cdp_http(self) -> str:
        return self._cdp_http

    @property
    def is_connected(self) -> bool:
        return self._ws is not None

    @property
    def cursor_pos(self) -> tuple[float, float] | None:
        return self._cursor_pos

    @cursor_pos.setter
    def cursor_pos(self, pos: tuple[float, float] | None) -> None:
        self._cursor_pos = pos

    @property
    def is_focus_emulation_active(self) -> bool:
        return self._focus_emulation_depth > 0

    def enter_focus_emulation(self) -> None:
        self._focus_emulation_depth += 1

    def exit_focus_emulation(self) -> int:
        self._focus_emulation_depth = max(0, self._focus_emulation_depth - 1)
        return self._focus_emulation_depth

    def clear_isolated_worlds(self) -> None:
        _clear_session_isolated_worlds(self)

    @property
    def dialog_policy(self) -> DialogPolicy:
        return self._dialog_policy

    def set_dialog_policy(self, policy: DialogPolicy | None) -> None:
        if policy in {"dismiss", "accept", "manual"}:
            self._dialog_policy = policy

    @property
    def active_dialog(self) -> dict[str, Any] | None:
        if self._active_dialog is None:
            return None
        return {k: v for k, v in self._active_dialog.items() if not k.startswith("_")}

    def consume_handled_dialogs(self) -> list[dict[str, Any]]:
        out = [dict(item) for item in self._handled_dialogs]
        self._handled_dialogs.clear()
        return out

    def consume_main_world_fallback_flag(self) -> bool:
        used = self._main_world_fallback_used
        self._main_world_fallback_used = False
        return used

    @property
    def events(self) -> list[dict[str, Any]]:
        return list(self._events)

    def subscribe_events(
        self,
        *,
        maxsize: int = 512,
    ) -> tuple[asyncio.Queue[dict[str, Any]], Callable[[], None]]:
        """Subscribe to raw CDP event dicts without draining other consumers."""
        self._sub_seq += 1
        sub_id = self._sub_seq
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=max(16, int(maxsize)))
        self._event_subscribers[sub_id] = queue

        def _unsubscribe() -> None:
            self._event_subscribers.pop(sub_id, None)

        return queue, _unsubscribe

    def add_invalidation_listener(
        self,
        callback: Callable[[str | None], None],
    ) -> Callable[[], None]:
        self._inv_seq += 1
        lid = self._inv_seq
        self._invalidation_listeners[lid] = callback

        def _remove() -> None:
            self._invalidation_listeners.pop(lid, None)

        return _remove

    def add_attach_listener(
        self,
        callback: Callable[[str | None], None],
    ) -> Callable[[], None]:
        self._attach_seq += 1
        lid = self._attach_seq
        self._attach_listeners[lid] = callback

        def _remove() -> None:
            self._attach_listeners.pop(lid, None)

        return _remove

    def _notify_attached(self, sid: str | None) -> None:
        for cb in list(self._attach_listeners.values()):
            with suppress(Exception):
                cb(sid)

    def invalidate_tab_session(self) -> str | None:
        """Clear bound tab/session handles and reset domain refcounts on target loss."""
        old_sid = self.sid
        self.tab_id = None
        self.sid = None
        self.is_reused_tab = False
        self._focus_emulation_depth = 0
        self._network_refcount = 0
        self._page_refcount = 0
        self.clear_isolated_worlds()
        self._active_dialog = None
        for cb in list(self._invalidation_listeners.values()):
            with suppress(Exception):
                cb(old_sid)
        return old_sid

    async def retain_network_domain(self) -> None:
        async with self._network_lock:
            if self._network_refcount == 0 and self.sid:
                await self.send("Network.enable", session_id=self.sid)
            self._network_refcount += 1

    async def release_network_domain(self) -> None:
        async with self._network_lock:
            if self._network_refcount <= 0:
                self._network_refcount = 0
                return
            self._network_refcount -= 1
            if self._network_refcount == 0 and self._ws is not None and self.sid:
                await self.send("Network.disable", session_id=self.sid)

    async def retain_page_domain(self, *, timeout: float | None = None) -> None:
        async with self._page_lock:
            if self._page_refcount == 0 and self.sid:
                eff_timeout = min(3.0, self._command_timeout) if timeout is None else float(timeout)
                await self.send("Page.enable", session_id=self.sid, timeout=eff_timeout)
            self._page_refcount += 1

    async def release_page_domain(self) -> None:
        async with self._page_lock:
            if self._page_refcount <= 0:
                self._page_refcount = 0
                return
            if self._active_dialog is not None:
                return
            self._page_refcount -= 1
            if self._page_refcount == 0 and self._ws is not None and self.sid:
                await self.send("Page.disable", session_id=self.sid, timeout=min(2.0, self._command_timeout))

    async def connect(
        self,
        *,
        ws_url: str | None = None,
        timeout: float = 5.0,
    ) -> None:
        """Open the browser-level WebSocket and start the background reader loop."""
        async with self._connect_lock:
            if self._ws is not None:
                return
            target_ws_url = ws_url
            if not target_ws_url and self._cdp_http.startswith("pipe://"):
                target_ws_url = self._cdp_http
            ws_timeout = timeout
            from_active_port = False
            if not target_ws_url:
                ver = await discover_cdp_version(
                    self._cdp_http,
                    timeout=timeout,
                    http_client=self._http_client,
                )
                target_ws_url = str(ver["webSocketDebuggerUrl"])
                if ver.get("source") == "devtools_active_port":
                    # Chrome's chrome://inspect/#remote-debugging toggle holds the WS handshake
                    # open until the user clicks Allow in the browser prompt.
                    from_active_port = True
                    ws_timeout = max(timeout, 60.0)
            _assert_loopback_cdp_url(target_ws_url, allow_pipe=True)

            try:
                self._ws = await self._ws_factory(target_ws_url, ws_timeout)
            except Exception as exc:
                hint = (
                    " (If Chrome shows an 'Allow remote debugging?' dialog, click Allow and retry.)"
                    if from_active_port and isinstance(exc, TimeoutError)
                    else ""
                )
                raise BrowserConnectionError(
                    f"Failed to connect CDP WebSocket: {type(exc).__name__}: {exc}{hint}",
                    code=ErrorCode.CDP_CONNECTION_FAILED,
                ) from exc

            self._network_refcount = 0
            self._page_refcount = 0
            self._reader_task = asyncio.create_task(self._reader_loop())

    def _build_dialog_error(self, dialog: dict[str, Any]) -> OoneBrowserError:
        dtype = str(dialog.get("type") or "alert")
        msg = str(dialog.get("message") or "")
        safe_dialog = {k: v for k, v in dialog.items() if k != "session_id" and not k.startswith("_")}
        return OoneBrowserError(
            ErrorCode.JS_DIALOG_OPEN,
            f"Page is blocked by an unhandled JavaScript {dtype} dialog: {msg!r}. "
            "Handle it manually or re-run with `--dialog-policy dismiss` / `--dialog-policy accept`.",
            recoverable=True,
            details={"dialog": safe_dialog},
        )

    def _on_js_dialog_opening(self, data: dict[str, Any]) -> None:
        params = data.get("params")
        p = params if isinstance(params, dict) else {}
        ev_sid = str(data.get("sessionId") or self.sid or "") or None
        dialog_info: dict[str, Any] = {
            "type": str(p.get("type") or "alert"),
            "message": redact_text(str(p.get("message") or ""))[:500],
            "url": redact_url(str(p.get("url") or "")),
            "default_prompt": redact_text(str(p.get("defaultPrompt") or ""))[:200],
            "has_browser_handler": bool(p.get("hasBrowserHandler", False)),
            "session_id": ev_sid,
        }
        self._active_dialog = dialog_info
        policy = self._dialog_policy

        if policy == "manual":
            err = self._build_dialog_error(dialog_info)
            for mid, fut in list(self._pending.items()):
                meth = self._pending_methods.get(mid, "")
                if meth.startswith(("Target.", "Browser.")) or meth in {
                    "Page.handleJavaScriptDialog",
                    "Page.disable",
                }:
                    continue
                if not fut.done():
                    self._pending.pop(mid, None)
                    self._pending_methods.pop(mid, None)
                    fut.set_exception(err)
            return

        # Auto dismiss/accept so blocked Input/Accessibility calls unblock immediately (<50ms).
        accept = policy == "accept"
        dialog_info["_recorded"] = True
        record = {
            **{k: v for k, v in dialog_info.items() if k != "session_id" and not k.startswith("_")},
            "policy_applied": policy,
            "handled": True,
        }
        self._handled_dialogs.append(record)
        if len(self._handled_dialogs) > 32:
            del self._handled_dialogs[:-32]

        async def _auto_handle() -> None:
            async with self._dialog_lock:
                if self._active_dialog is not dialog_info:
                    return
                handle_params: dict[str, Any] = {"accept": accept}
                if accept and dialog_info["type"] == "prompt" and dialog_info["default_prompt"]:
                    handle_params["promptText"] = dialog_info["default_prompt"]
                try:
                    await self.send("Page.handleJavaScriptDialog", handle_params, session_id=ev_sid, timeout=3.0)
                except Exception:
                    record["handled"] = False
                else:
                    if self._active_dialog is dialog_info:
                        self._active_dialog = None

        task = asyncio.create_task(_auto_handle())
        self._dialog_tasks.add(task)
        task.add_done_callback(self._dialog_tasks.discard)

    def _fail_pending_requests(self, message: str) -> None:
        err = BrowserConnectionError(message, code=ErrorCode.CDP_CONNECTION_FAILED)
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(err)
        self._pending.clear()
        self._pending_methods.clear()
        self._ws = None
        self.invalidate_tab_session()
        disc_ev = {"method": "__oone_transport_disconnected__", "params": {"reason": message}}
        for queue in list(self._event_subscribers.values()):
            if queue.full():
                with suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            with suppress(asyncio.QueueFull):
                queue.put_nowait(disc_ev)

    def _dispatch_cdp_event(self, data: dict[str, Any]) -> None:
        ev_method = str(data.get("method") or "")
        ev_sid = data.get("sessionId")
        if ev_method == "Page.javascriptDialogOpening":
            self._on_js_dialog_opening(data)
        elif ev_method == "Page.javascriptDialogClosed":
            if self._active_dialog is None or ev_sid in (None, self._active_dialog.get("session_id")):
                self._active_dialog = None
        elif ev_method == "Page.frameNavigated" and ev_sid in (None, self.sid):
            params = data.get("params")
            frame = params.get("frame") if isinstance(params, dict) else None
            if isinstance(frame, dict) and not frame.get("parentId"):
                self._isolated_world_ids.clear()
                self._main_frame_id = str(frame["id"]) if frame.get("id") else None
        self._events.append(data)
        if len(self._events) > self._max_events:
            del self._events[: self._trim_events]
        for queue in list(self._event_subscribers.values()):
            if queue.full():
                with suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            with suppress(asyncio.QueueFull):
                queue.put_nowait(data)

    async def _reader_loop(self) -> None:
        assert self._ws is not None
        try:
            while True:
                raw = await self._ws.recv()
                text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
                try:
                    data = json.loads(text)
                except (json.JSONDecodeError, ValueError):
                    continue
                if not isinstance(data, dict):
                    continue
                msg_id = data.get("id")
                if msg_id is not None and msg_id in self._pending:
                    fut = self._pending.pop(msg_id)
                    self._pending_methods.pop(msg_id, None)
                    if not fut.done():
                        fut.set_result(data)
                elif "method" in data:
                    self._dispatch_cdp_event(data)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._fail_pending_requests(f"CDP WebSocket disconnected: {type(exc).__name__}: {exc}")
        else:
            self._fail_pending_requests("CDP WebSocket reader stopped")

    async def _guard_active_js_dialog(self, clean_method: str, session_id: str | None) -> None:
        if (
            self._active_dialog is None
            or not session_id
            or clean_method.startswith(("Target.", "Browser."))
            or clean_method in {"Page.handleJavaScriptDialog", "Page.disable", "Page.enable"}
        ):
            return
        async with self._dialog_lock:
            if self._active_dialog is None:
                return
            active_sid = self._active_dialog.get("session_id")
            if active_sid and active_sid != session_id:
                return
            if self._dialog_policy == "manual":
                raise self._build_dialog_error(self._active_dialog)
            active_snap = self._active_dialog
            accept = self._dialog_policy == "accept"
            handle_params: dict[str, Any] = {"accept": accept}
            if accept and active_snap.get("type") == "prompt" and active_snap.get("default_prompt"):
                handle_params["promptText"] = str(active_snap["default_prompt"])
            handled_ok = False
            try:
                await self.send(
                    "Page.handleJavaScriptDialog",
                    handle_params,
                    session_id=str(active_sid or session_id),
                    timeout=3.0,
                )
                handled_ok = True
                if not active_snap.get("_recorded"):
                    active_snap["_recorded"] = True
                    self._handled_dialogs.append(
                        {
                            **{k: v for k, v in active_snap.items() if k != "session_id" and not k.startswith("_")},
                            "policy_applied": self._dialog_policy,
                            "handled": True,
                        }
                    )
            except OoneBrowserError as exc:
                if "no dialog is showing" in str(exc).lower():
                    handled_ok = True
            except (OSError, TimeoutError):
                handled_ok = False
            if handled_ok and self._active_dialog is active_snap:
                self._active_dialog = None

    def _raise_cdp_reply_error(self, clean_method: str, session_id: str | None, error_obj: Any) -> None:
        err_snippet = json.dumps(error_obj, ensure_ascii=False)[:240]
        stale = bool(session_id and is_stale_target_session_error(err_snippet))
        if stale and session_id == self.sid:
            self.invalidate_tab_session()
        if stale:
            raise TargetNotFoundError(
                f"{clean_method}: {err_snippet}",
                code=ErrorCode.STALE_TARGET,
                details={"method": clean_method, "stale_target_session": True},
            )
        raise OoneBrowserError(
            ErrorCode.INTERNAL_ERROR,
            f"{clean_method}: {err_snippet}",
            details={"method": clean_method, "cdp_error": error_obj},
            recoverable=True,
        )

    async def recover_stale_js_dialog(self, *, accept: bool = False, timeout: float = 1.5) -> bool:
        """Dismiss/accept a lingering JS dialog opened before this CDP session attached."""
        return await _try_recover_stale_js_dialog(self, accept=accept, timeout=timeout)

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float | None = None,
        _allow_dialog_retry: bool = True,
    ) -> dict[str, Any]:
        """Send a single raw CDP JSON-RPC command; physically blocks forbidden *.enable calls."""
        clean_method = method.strip()
        if clean_method.lower() in _FORBIDDEN_METHODS_LOWER:
            raise ForbiddenCdpMethodError(clean_method)

        ws = self._ws
        if ws is None:
            raise BrowserConnectionError(
                f"Cannot send {clean_method}: CDP session is not connected",
                code=ErrorCode.CDP_CONNECTION_FAILED,
            )

        await self._guard_active_js_dialog(clean_method, session_id)

        self._mid += 1
        msg_id = self._mid
        payload: dict[str, Any] = {"id": msg_id, "method": clean_method, "params": params or {}}
        if session_id:
            payload["sessionId"] = session_id

        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = fut
        self._pending_methods[msg_id] = clean_method
        eff_timeout = self._command_timeout if timeout is None else timeout

        try:
            try:
                await ws.send(json.dumps(payload, ensure_ascii=False))
            except Exception as exc:
                raise BrowserConnectionError(
                    f"CDP WebSocket send failed ({clean_method}): {type(exc).__name__}: {exc}",
                    code=ErrorCode.CDP_CONNECTION_FAILED,
                ) from exc
            reply = await asyncio.wait_for(fut, timeout=eff_timeout)
        except TimeoutError as exc:
            self._pending.pop(msg_id, None)
            self._pending_methods.pop(msg_id, None)
            if await _maybe_recover_dialog_on_timeout(
                self, clean_method, session_id, eff_timeout, allow_retry=_allow_dialog_retry
            ):
                return await self.send(clean_method, params, session_id=session_id, timeout=timeout, _allow_dialog_retry=False)
            raise ActionTimeoutError(f"CDP command timed out: {clean_method}", details={"method": clean_method}) from exc
        except BaseException:
            self._pending.pop(msg_id, None)
            self._pending_methods.pop(msg_id, None)
            raise

        if "error" in reply:
            self._raise_cdp_reply_error(clean_method, session_id, reply["error"])
        result = reply.get("result")
        return dict(result) if isinstance(result, dict) else {}

    async def send_pipelined(
        self, calls: Sequence[tuple[str, dict[str, Any]]], *, session_id: str | None = None, timeout: float | None = None
    ) -> list[dict[str, Any]]:
        return await _send_session_pipelined(self, calls, session_id=session_id, timeout=timeout)

    async def get_page_targets(self) -> list[dict[str, Any]]:
        """Return all open page-type targets."""
        res = await self.send("Target.getTargets")
        targets = res.get("targetInfos", [])
        if not isinstance(targets, list):
            return []
        return [t for t in targets if isinstance(t, dict) and t.get("type") == "page"]

    def _bind_attached_tab(self, target_id: str, attached: dict[str, Any], *, reused: bool) -> None:
        self.tab_id = target_id
        self.sid = str(attached.get("sessionId") or "") or None
        self.is_reused_tab = reused
        self._focus_emulation_depth = 0
        self._network_refcount = 0
        self._page_refcount = 0
        self._active_dialog = None
        self.clear_isolated_worlds()
        self._notify_attached(self.sid)

    async def attach_target_id(self, target_id: str) -> str:
        """Attach directly to a specific open page target by ID."""
        clean_id = str(target_id or "").strip()
        if not clean_id:
            raise TargetNotFoundError("Empty target_id")
        pages = await self.get_page_targets()
        if not any(str(t.get("targetId") or "") == clean_id for t in pages):
            raise TargetNotFoundError(f"Page target not found: {clean_id}", details={"target_id": clean_id})
        attached = await self.send("Target.attachToTarget", {"targetId": clean_id, "flatten": True})
        self._bind_attached_tab(clean_id, attached, reused=True)
        return clean_id

    async def attach_existing_tab(self, url_matcher: str | Callable[[str], bool]) -> str | None:
        """Attach to an existing matching page target so resident tabs are reused."""
        matcher = (lambda url: bool(url_matcher) and url_matcher in url) if isinstance(url_matcher, str) else url_matcher
        for target in await self.get_page_targets():
            url = str(target.get("url") or "")
            if not matcher(url):
                continue
            target_id = str(target.get("targetId") or "")
            if not target_id:
                continue
            try:
                attached = await self.send("Target.attachToTarget", {"targetId": target_id, "flatten": True})
            except OoneBrowserError:
                continue
            self._bind_attached_tab(target_id, attached, reused=True)
            return self.tab_id
        return None

    async def open_tab(self, url: str = "about:blank", *, background: bool = True) -> str:
        """Create and attach to a new tab (background by default to avoid stealing focus)."""
        params: dict[str, Any] = {"url": url}
        if background:
            params["background"] = True
        created = await self.send("Target.createTarget", params)
        target_id = str(created["targetId"])
        attached = await self.send("Target.attachToTarget", {"targetId": target_id, "flatten": True})
        self._bind_attached_tab(target_id, attached, reused=False)
        if not background:
            with suppress(Exception):
                await self.activate_tab()
                await self.restore_window()
        return target_id

    async def activate_tab(self) -> dict[str, Any] | None:
        if not self.tab_id:
            return None
        return await self.send("Target.activateTarget", {"targetId": self.tab_id})

    async def navigate(self, url: str, *, timeout: float | None = None) -> dict[str, Any]:
        self.clear_isolated_worlds()
        return await self.send("Page.navigate", {"url": url}, session_id=self.sid, timeout=timeout)

    async def get_target_info(
        self,
        target_id: str | None = None,
        *,
        timeout: float = 2.0,
    ) -> dict[str, Any]:
        """Read target URL/title purely via CDP Target.getTargetInfo without any JS evaluation."""
        tid = target_id or self.tab_id
        if not tid:
            return {}
        try:
            res = await self.send("Target.getTargetInfo", {"targetId": tid}, timeout=timeout)
            info = res.get("targetInfo")
            return dict(info) if isinstance(info, dict) else {}
        except (OoneBrowserError, OSError, TimeoutError):
            # Fallback to Target.getTargets scan if Target.getTargetInfo is unsupported.
            for t in await self.get_page_targets():
                if str(t.get("targetId") or "") == tid:
                    return dict(t)
            return {}

    async def get_main_frame_id(self, *, timeout: float = 3.0) -> str | None:
        """Read the main frame ID via Page.getFrameTree without enabling Page or Runtime domains."""
        return await _get_session_main_frame_id(self, timeout=timeout)

    async def get_all_frame_ids(self, *, timeout: float = 3.0) -> list[str]:
        """Return main frame ID followed by child frame IDs from Page.getFrameTree."""
        return await _get_session_all_frame_ids(self, timeout=timeout)

    async def _ensure_isolated_context(
        self,
        *,
        frame_id: str | None = None,
        timeout: float = 3.0,
    ) -> int | None:
        return await _ensure_session_isolated_context(self, frame_id=frame_id, timeout=timeout)

    async def evaluate_isolated(
        self,
        expression: str,
        *,
        frame_id: str | None = None,
        await_promise: bool = True,
        return_by_value: bool = True,
        timeout: float | None = None,
        allow_main_world_fallback: bool = False,
    ) -> Any:
        """Evaluate JS strictly inside a Page.createIsolatedWorld context (zero main-world footprint)."""
        return await _evaluate_session_isolated(
            self, expression, frame_id=frame_id, await_promise=await_promise,
            return_by_value=return_by_value, timeout=timeout, allow_main_world_fallback=allow_main_world_fallback,
        )

    async def ensure_single_tab(
        self,
        *,
        preferred_target_id: str | None = None,
        url_matchers: Sequence[str | Callable[[str], bool]] = (),
        fallback_url: str = "about:blank",
        background: bool = True,
    ) -> bool:
        """Attach preferred target, then matching existing page, before opening a new tab."""
        if self.sid:
            return True
        if preferred_target_id:
            with suppress(TargetNotFoundError, OoneBrowserError):
                await self.attach_target_id(preferred_target_id)
                if self.sid:
                    return True
        for matcher in url_matchers:
            if await self.attach_existing_tab(matcher):
                return True
        if await self.attach_existing_tab(
            lambda u: not str(u or "").startswith(("devtools://", "chrome-extension://"))
        ):
            return True
        await self.open_tab(fallback_url, background=background)
        return bool(self.sid)

    async def evaluate(
        self,
        expression: str,
        *,
        await_promise: bool = True,
        return_by_value: bool = True,
        timeout: float | None = None,
    ) -> Any:
        """Execute a one-shot Runtime.evaluate without ever enabling the Runtime domain."""
        params: dict[str, Any] = {
            "expression": expression,
            "returnByValue": return_by_value,
            "awaitPromise": await_promise,
        }
        reply = await self.send(
            "Runtime.evaluate",
            params,
            session_id=self.sid,
            timeout=timeout,
        )
        result_obj = reply.get("result")
        if not isinstance(result_obj, dict):
            return None
        if result_obj.get("subtype") == "error" or "exceptionDetails" in reply:
            return None
        return result_obj.get("value")

    async def find_page_window_id(self) -> int | None:
        return await _find_page_window_id(self)

    async def restore_window(self) -> bool:
        """Restore browser window to normal state and move offscreen bounds onscreen."""
        return await _restore_browser_window(self)

    async def close(self) -> None:
        """Cancel background reader loop and close the WebSocket without closing the browser."""
        for task in list(self._dialog_tasks):
            task.cancel()
        self._dialog_tasks.clear()
        if self._reader_task is not None:
            self._reader_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._reader_task
            self._reader_task = None
        if self._ws is not None:
            with suppress(Exception):
                await self._ws.close()
            self._ws = None
        for fut in self._pending.values():
            if not fut.done():
                fut.cancel()
        self._pending.clear()
        self._pending_methods.clear()
        self.invalidate_tab_session()

    async def __aenter__(self) -> RawCdpSession:
        await self.connect()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()
