"""In-memory deterministic CDP HTTP + WebSocket test double (zero real sockets or browsers)."""

from __future__ import annotations

import asyncio
import base64
import json
import struct
from typing import Any
from urllib.parse import urlparse

import httpx


def make_png_bytes(width: int = 1280, height: int = 860) -> bytes:
    """Build minimal valid PNG signature + IHDR bytes for deterministic dimension tests."""
    ihdr_data = struct.pack(">IIBBBBB", int(width), int(height), 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(ihdr_data)) + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"


class FakeCdpWebSocket:
    """Async in-memory WebSocket endpoint bound to a FakeCdpBrowser instance."""

    def __init__(self, browser: FakeCdpBrowser) -> None:
        self._browser = browser
        self._incoming: asyncio.Queue[str | None] = asyncio.Queue()
        self.closed = False

    def push_message(self, payload: dict[str, Any]) -> None:
        if not self.closed:
            self._incoming.put_nowait(json.dumps(payload, ensure_ascii=False))

    async def send(self, data: str) -> None:
        if self.closed:
            raise ConnectionError("FakeCdpWebSocket is closed")
        msg = json.loads(data)
        reply = self._browser.handle_command(msg)
        if reply is not None:
            self.push_message(reply)

    async def recv(self) -> str:
        item = await self._incoming.get()
        if item is None:
            raise ConnectionError("FakeCdpWebSocket closed")
        return item

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._incoming.put_nowait(None)
            self._browser.detach_socket(self)


class FakeCdpBrowser:
    """Simulates one Chromium CDP endpoint on a specific loopback port."""

    def __init__(
        self,
        port: int = 9222,
        *,
        initial_url: str = "https://example.invalid/home",
        initial_title: str = "Home Page",
        initial_digest: str = "0123456789abcdef",
        viewport_width: int = 1280,
        viewport_height: int = 860,
        content_height: int = 2400,
        device_pixel_ratio: float = 1.0,
    ) -> None:
        self.port = int(port)
        self.http_url = f"http://127.0.0.1:{self.port}"
        self.ws_url = f"ws://127.0.0.1:{self.port}/devtools/browser/fake-{self.port}"
        self.reachable = True
        self.closed_by_cdp = False

        self.targets: list[dict[str, Any]] = [
            {
                "targetId": f"tab-{self.port}-1",
                "type": "page",
                "title": initial_title,
                "url": initial_url,
            }
        ]
        self._tab_seq = 1
        self._sid_seq = 0
        self.sessions: dict[str, str] = {}  # sid -> targetId
        self.page_digests: dict[str, str] = {f"tab-{self.port}-1": initial_digest}
        self.page_text_lens: dict[str, int] = {f"tab-{self.port}-1": 420}
        self.visibility_state: str = "visible"
        self.window_bounds: dict[str, Any] = {
            "left": 100,
            "top": 80,
            "width": viewport_width,
            "height": viewport_height,
            "windowState": "normal",
        }
        self.viewport_width = viewport_width
        self.viewport_height = viewport_height
        self.content_height = content_height
        self.device_pixel_ratio = float(device_pixel_ratio)
        self.ready_state = "complete"
        self._ctx_seq = 100
        self.ax_nodes: list[dict[str, Any]] = [
            {
                "nodeId": "1",
                "ignored": False,
                "role": {"type": "role", "value": "RootWebArea"},
                "name": {"type": "computedString", "value": initial_title},
                "backendDOMNodeId": 100,
            },
            {
                "nodeId": "2",
                "ignored": False,
                "role": {"type": "role", "value": "button"},
                "name": {"type": "computedString", "value": "保存简历"},
                "backendDOMNodeId": 101,
                "properties": [{"name": "focusable", "value": {"type": "boolean", "value": True}}],
            },
            {
                "nodeId": "3",
                "ignored": False,
                "role": {"type": "role", "value": "textbox"},
                "name": {"type": "computedString", "value": "项目名称"},
                "value": {"type": "string", "value": ""},
                "backendDOMNodeId": 102,
                "properties": [{"name": "focusable", "value": {"type": "boolean", "value": True}}],
            },
            {
                "nodeId": "4",
                "ignored": False,
                "role": {"type": "role", "value": "link"},
                "name": {"type": "computedString", "value": "联系邮箱 test@example.com"},
                "backendDOMNodeId": 103,
                "properties": [{"name": "focusable", "value": {"type": "boolean", "value": True}}],
            },
            {
                "nodeId": "5",
                "ignored": False,
                "role": {"type": "role", "value": "button"},
                "name": {"type": "computedString", "value": "Offscreen Button"},
                "backendDOMNodeId": 104,
                "properties": [{"name": "focusable", "value": {"type": "boolean", "value": True}}],
            },
        ]
        self.node_boxes: dict[int, tuple[float, float, float, float]] = {
            101: (600.0, 420.0, 96.0, 36.0),
            102: (220.0, 180.0, 280.0, 40.0),
            103: (220.0, 260.0, 180.0, 28.0),
            104: (220.0, 1500.0, 120.0, 36.0),  # offscreen below 860px viewport
        }
        self.open_new_tab_on_next_click: str | None = None
        self.open_dialog_on_next_click: dict[str, Any] | None = None
        self.fail_isolated_world: bool = False
        self._dialog_blocked_replies: list[dict[str, Any]] = []
        self.handled_dialogs: list[dict[str, Any]] = []

        self.received_commands: list[dict[str, Any]] = []
        self.fail_next_error: dict[str, dict[str, Any]] = {}
        self._sockets: list[FakeCdpWebSocket] = []

    def add_tab(self, url: str, title: str = "Extra Tab", digest: str = "fedcba9876543210") -> str:
        self._tab_seq += 1
        tid = f"tab-{self.port}-{self._tab_seq}"
        self.targets.append({"targetId": tid, "type": "page", "title": title, "url": url})
        self.page_digests[tid] = digest
        self.page_text_lens[tid] = 200
        return tid

    def set_tab_state(
        self,
        target_id: str | None = None,
        *,
        url: str | None = None,
        title: str | None = None,
        digest: str | None = None,
        text_len: int | None = None,
    ) -> None:
        tid = target_id or self.targets[0]["targetId"]
        for t in self.targets:
            if t["targetId"] == tid:
                if url is not None:
                    t["url"] = url
                if title is not None:
                    t["title"] = title
                break
        if digest is not None:
            self.page_digests[tid] = digest
        if text_len is not None:
            self.page_text_lens[tid] = text_len

    def create_socket(self) -> FakeCdpWebSocket:
        ws = FakeCdpWebSocket(self)
        self._sockets.append(ws)
        return ws

    def detach_socket(self, ws: FakeCdpWebSocket) -> None:
        if ws in self._sockets:
            self._sockets.remove(ws)

    def push_event(self, method: str, params: dict[str, Any], *, session_id: str | None = None) -> None:
        ev: dict[str, Any] = {"method": method, "params": params}
        if session_id:
            ev["sessionId"] = session_id
        for ws in list(self._sockets):
            ws.push_message(ev)

    def _target_for_session(self, sid: str | None) -> dict[str, Any] | None:
        tid = self.sessions.get(sid or "")
        for t in self.targets:
            if t["targetId"] == tid:
                return t
        return self.targets[0] if self.targets else None

    def handle_command(self, msg: dict[str, Any]) -> dict[str, Any]:
        msg_id = msg["id"]
        method = str(msg.get("method") or "")
        params = msg.get("params") or {}
        sid = msg.get("sessionId")
        self.received_commands.append({"method": method, "params": params, "sessionId": sid})

        if method in self.fail_next_error:
            err = self.fail_next_error.pop(method)
            return {"id": msg_id, "error": err}

        if method == "Target.getTargets":
            return {"id": msg_id, "result": {"targetInfos": list(self.targets)}}

        if method == "Target.attachToTarget":
            tid = str(params.get("targetId") or "")
            if not any(t["targetId"] == tid for t in self.targets):
                return {"id": msg_id, "error": {"code": -32001, "message": "No target with given id"}}
            self._sid_seq += 1
            new_sid = f"sid-{self.port}-{self._sid_seq}"
            self.sessions[new_sid] = tid
            return {"id": msg_id, "result": {"sessionId": new_sid}}

        if method == "Target.createTarget":
            url = str(params.get("url") or "about:blank")
            tid = self.add_tab(url=url, title=f"Page {url}")
            return {"id": msg_id, "result": {"targetId": tid}}

        if method == "Target.closeTarget":
            tid = str(params.get("targetId") or "")
            self.targets = [t for t in self.targets if t["targetId"] != tid]
            return {"id": msg_id, "result": {"success": True}}

        if method == "Target.activateTarget":
            return {"id": msg_id, "result": {}}

        if method == "Target.getTargetInfo":
            tid = str(params.get("targetId") or "")
            t = next((item for item in self.targets if item["targetId"] == tid), None)
            if t is None:
                return {"id": msg_id, "error": {"code": -32001, "message": "No target with given id"}}
            return {"id": msg_id, "result": {"targetInfo": dict(t)}}

        if method == "Page.getFrameTree":
            t = self._target_for_session(sid)
            return {
                "id": msg_id,
                "result": {
                    "frameTree": {
                        "frame": {"id": "main-frame-1", "url": t["url"] if t else "about:blank"},
                        "childFrames": [],
                    }
                },
            }

        if method == "Page.createIsolatedWorld":
            if self.fail_isolated_world:
                return {"id": msg_id, "error": {"code": -32000, "message": "Isolated world disabled"}}
            self._ctx_seq += 1
            return {"id": msg_id, "result": {"executionContextId": self._ctx_seq}}

        if method == "Page.handleJavaScriptDialog":
            self.handled_dialogs.append(dict(params))
            self.push_event(
                "Page.javascriptDialogClosed",
                {"result": bool(params.get("accept", False)), "userInput": str(params.get("promptText") or "")},
                session_id=sid,
            )
            blocked = list(self._dialog_blocked_replies)
            self._dialog_blocked_replies.clear()
            for pending_reply in blocked:
                for ws in list(self._sockets):
                    ws.push_message(pending_reply)
            return {"id": msg_id, "result": {}}

        if method == "Accessibility.getFullAXTree":
            return {"id": msg_id, "result": {"nodes": list(self.ax_nodes)}}

        if method == "DOM.getBoxModel":
            bnid = int(params.get("backendNodeId") or 0)
            box = self.node_boxes.get(bnid)
            if box is None:
                return {"id": msg_id, "error": {"code": -32000, "message": "Could not compute box model."}}
            x, y, w, h = box
            quad = [x, y, x + w, y, x + w, y + h, x, y + h]
            return {"id": msg_id, "result": {"model": {"border": quad, "content": quad}}}

        if method == "Page.navigate":
            t = self._target_for_session(sid)
            if t is not None:
                t["url"] = str(params.get("url") or t["url"])
            return {"id": msg_id, "result": {"frameId": "main-frame"}}

        if method in {"Page.enable", "Page.disable", "Network.enable", "Network.disable"}:
            return {"id": msg_id, "result": {}}

        if method == "Page.getLayoutMetrics":
            return {
                "id": msg_id,
                "result": {
                    "cssLayoutViewport": {
                        "clientWidth": self.viewport_width,
                        "clientHeight": self.viewport_height,
                    },
                    "cssVisualViewport": {"scale": 1.0},
                    "cssContentSize": {
                        "width": self.viewport_width,
                        "height": self.content_height,
                    },
                },
            }

        if method == "Page.captureScreenshot":
            clip = params.get("clip") if isinstance(params.get("clip"), dict) else None
            dpr = max(0.25, float(self.device_pixel_ratio or 1.0))
            clip_scale = float(clip.get("scale", 1.0)) if clip else 1.0
            base_w = float(clip["width"]) if clip else float(self.viewport_width)
            base_h = float(clip["height"]) if clip else float(self.viewport_height)
            w = max(1, int(round(base_w * dpr * clip_scale)))
            h = max(1, int(round(base_h * dpr * clip_scale)))
            raw = make_png_bytes(w, h)
            return {"id": msg_id, "result": {"data": base64.b64encode(raw).decode("ascii")}}

        if method == "Runtime.evaluate":
            expr = str(params.get("expression") or "")
            t = self._target_for_session(sid)
            url = t["url"] if t else ""
            title = t["title"] if t else ""
            tid = t["targetId"] if t else ""
            if "document.visibilityState" in expr:
                return {"id": msg_id, "result": {"result": {"type": "string", "value": self.visibility_state}}}
            if "digest" in expr:
                payload = json.dumps(
                    {
                        "url": url,
                        "title": title,
                        "text_len": self.page_text_lens.get(tid, 100),
                        "digest": self.page_digests.get(tid, "0000000000000000"),
                    }
                )
                return {"id": msg_id, "result": {"result": {"type": "string", "value": payload}}}
            if "devicePixelRatio" in expr:
                payload = json.dumps(
                    {
                        "url": url,
                        "title": title,
                        "dpr": self.device_pixel_ratio,
                        "ready_state": self.ready_state,
                    }
                )
                return {"id": msg_id, "result": {"result": {"type": "string", "value": payload}}}
            return {"id": msg_id, "result": {"result": {"type": "string", "value": ""}}}

        if method == "Browser.getWindowForTarget":
            return {"id": msg_id, "result": {"windowId": 1}}

        if method == "Browser.getWindowBounds":
            return {"id": msg_id, "result": {"bounds": dict(self.window_bounds)}}

        if method == "Browser.setWindowBounds":
            bounds = params.get("bounds") or {}
            if isinstance(bounds, dict):
                self.window_bounds.update(bounds)
            return {"id": msg_id, "result": {}}

        if method == "Browser.close":
            self.closed_by_cdp = True
            self.reachable = False
            return {"id": msg_id, "result": {}}

        if method == "Input.dispatchMouseEvent":
            if params.get("type") == "mouseReleased" and self.open_dialog_on_next_click is not None:
                dlg = dict(self.open_dialog_on_next_click)
                self.open_dialog_on_next_click = None
                self._dialog_blocked_replies.append({"id": msg_id, "result": {}})
                self.push_event("Page.javascriptDialogOpening", dlg, session_id=sid)
                return None  # Hold reply until Page.handleJavaScriptDialog arrives (just like real Chrome!)
            if params.get("type") == "mouseReleased" and self.open_new_tab_on_next_click:
                new_url = self.open_new_tab_on_next_click
                self.open_new_tab_on_next_click = None
                self.add_tab(url=new_url, title="Clicked Popup Tab")
            return {"id": msg_id, "result": {}}

        if method in {
            "Emulation.setFocusEmulationEnabled",
            "Input.dispatchKeyEvent",
            "Input.insertText",
        }:
            return {"id": msg_id, "result": {}}

        return {"id": msg_id, "result": {}}


class FakeCdpHub:
    """Routes multiple simulated loopback CDP ports over an offline httpx.MockTransport."""

    def __init__(self) -> None:
        self.browsers: dict[int, FakeCdpBrowser] = {}

    def register(self, browser: FakeCdpBrowser) -> FakeCdpBrowser:
        self.browsers[browser.port] = browser
        return browser

    def make_http_client(self) -> httpx.AsyncClient:
        def _handler(request: httpx.Request) -> httpx.Response:
            port = request.url.port or 80
            browser = self.browsers.get(port)
            if browser is None or not browser.reachable:
                raise httpx.ConnectError(f"Connection refused on port {port}")
            if request.url.path == "/json/version":
                return httpx.Response(
                    200,
                    json={
                        "Browser": "Chrome/136.0.0.0",
                        "webSocketDebuggerUrl": browser.ws_url,
                    },
                )
            return httpx.Response(404, text="not found")

        return httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    async def ws_factory(self, ws_url: str, _timeout: float) -> FakeCdpWebSocket:
        parsed = urlparse(ws_url)
        port = int(parsed.port or 0)
        browser = self.browsers.get(port)
        if browser is None or not browser.reachable:
            raise ConnectionError(f"Cannot connect fake WS {ws_url}")
        return browser.create_socket()
