"""Ultra-thin 5-tool aggregated MCP toolset (`--toolsets minimal`) with ~69% smaller schema & compact output."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import Field

from .compact_output import format_compact_response
from .errors import ErrorCode, InvalidArgsError
from .overlay.protocol import resolve_pause_wait_timeout

if TYPE_CHECKING:
    from .service import BrowserService


MINIMAL_TOOL_CATALOG: tuple[dict[str, str], ...] = (
    {"name": "browser_session", "description": "Lifecycle, Spaces & tabs: start, status, profiles, space_start/finish, spaces, stop, tabs, select/close_tab, navigate."},
    {"name": "browser_perceive", "description": "Zero-Runtime perceive: snapshot, read (decode_pua), screenshot, wait_change, local decode."},
    {"name": "browser_act", "description": "Human actions: click, drag, hover, type, key, scroll, batch, wait."},
    {"name": "browser_control", "description": "Takeover & overlay: show, pause, resume, abort, await_resume, overlay_start/status/stop."},
    {"name": "browser_tools", "description": "Utilities: upload, downloads, logs, state_export/import, recipe_run/list."},
)


def _format_mcp_reply(resp: Any, *, compact: bool) -> Any:
    payload = resp.model_dump()
    return format_compact_response(payload) if compact else payload


def _err_reply(command: str, profile: str, exc: InvalidArgsError, *, compact: bool) -> Any:
    payload = {
        "ok": False,
        "command": command,
        "profile": profile,
        "data": None,
        "meta": {},
        "error": {"code": ErrorCode.INVALID_ARGS.value, "message": exc.message, "details": exc.details},
    }
    return format_compact_response(payload) if compact else payload


async def _dispatch_space_session(svc: BrowserService, action: str, kw: dict[str, Any]) -> Any:
    prof, port = kw["profile"], kw["port"]
    if action == "profiles":
        return await svc.profiles()
    if action == "spaces":
        return await svc.spaces(profile=prof)
    if not kw["space"]:
        raise InvalidArgsError(f"{action} requires space.")
    if action == "space_start":
        return await svc.space_start(
            name=kw["space"],
            profile=prof,
            url=kw["url"],
            port=port,
            attach_only=bool(kw["attach_only"]),
            managed_only=bool(kw["managed_only"]),
            overlay=kw["overlay"],
        )
    return await svc.space_finish(name=kw["space"], profile=prof, keep=bool(kw["keep"]))


async def _dispatch_session(svc: BrowserService, action: str, kw: dict[str, Any]) -> Any:
    prof, port, tid = kw["profile"], kw["port"], kw["target_id"]
    if action in {"profiles", "space_start", "spaces", "space_finish"}:
        return await _dispatch_space_session(svc, action, kw)
    if action == "start":
        return await svc.start(
            url=kw["url"],
            resume_last_url=bool(kw.get("resume_last_url")),
            profile=prof,
            port=port,
            attach_only=bool(kw["attach_only"]),
            managed_only=bool(kw["managed_only"]),
            overlay=kw["overlay"],
        )
    if action == "status":
        return await svc.status(profile=prof, port=port, target_id=tid)
    if action == "stop":
        return await svc.stop(profile=prof, port=port, force=bool(kw["force"]))
    if action == "tabs":
        return await svc.tabs(profile=prof, port=port)
    if action == "select_tab":
        if not tid:
            raise InvalidArgsError("select_tab requires target_id.")
        return await svc.select_tab(tid, profile=prof, port=port)
    if action == "close_tab":
        return await svc.close_tab(tid, profile=prof, port=port)
    if action == "navigate":
        if not kw["url"]:
            raise InvalidArgsError("navigate requires url.")
        return await svc.navigate(kw["url"], profile=prof, port=port, target_id=tid, on_pause="wait", pause_wait_timeout=resolve_pause_wait_timeout())
    if action == "back":
        return await svc.back(profile=prof, port=port, target_id=tid, on_pause="wait", pause_wait_timeout=resolve_pause_wait_timeout())
    if action == "forward":
        return await svc.forward(profile=prof, port=port, target_id=tid, on_pause="wait", pause_wait_timeout=resolve_pause_wait_timeout())
    raise InvalidArgsError(f"Unsupported browser_session action: {action!r}")


async def _dispatch_act(svc: BrowserService, action: str, kw: dict[str, Any]) -> Any:
    common = {
        "profile": kw["profile"],
        "port": kw["port"],
        "target_id": kw["target_id"],
        "on_pause": "wait",
        "pause_wait_timeout": resolve_pause_wait_timeout(),
        "dialog_policy": kw["dialog_policy"],
    }
    eff_diff = bool(kw["with_diff"]) if kw["with_diff"] is not None else (action not in {"scroll", "hover", "wait"})
    if action == "click":
        return await svc.click(
            ref=kw["ref"], x=kw["x"], y=kw["y"], hold_ms=int(kw["hold_ms"] or 0),
            force=bool(kw["force"]), pace=kw["pace"], with_diff=eff_diff, **common,
        )
    if action == "drag":
        return await svc.drag(
            ref=kw["ref"], x=kw["x"], y=kw["y"], to_ref=kw["to_ref"], dx=kw["dx"], dy=kw["dy"],
            force=bool(kw["force"]), pace=kw["pace"], with_diff=eff_diff, **common,
        )
    if action == "hover":
        return await svc.hover(ref=kw["ref"], x=kw["x"], y=kw["y"], pace=kw["pace"], **common)
    if action == "type":
        if kw["text"] is None:
            raise InvalidArgsError("type requires text.")
        return await svc.type_text(
            text=kw["text"], ref=kw["ref"], x=kw["x"], y=kw["y"], clear_first=bool(kw["clear_first"]),
            force=bool(kw["force"]), pace=kw["pace"], with_diff=eff_diff, **common,
        )
    if action == "key":
        if not kw["key"]:
            raise InvalidArgsError("key requires key.")
        return await svc.press_key(
            key=kw["key"], modifiers=kw["modifiers"], pace=kw["pace"], with_diff=eff_diff, **common,
        )
    if action == "scroll":
        if kw["dy"] is None:
            raise InvalidArgsError("scroll requires dy.")
        return await svc.scroll(
            delta_y=float(kw["dy"]), ref=kw["ref"], x=kw["x"], y=kw["y"],
            pace=kw["pace"], with_diff=eff_diff, **common,
        )
    if action == "batch":
        if not kw["steps"]:
            raise InvalidArgsError("batch requires non-empty steps list.")
        return await svc.batch(kw["steps"], with_diff=eff_diff, **common)
    if action == "wait":
        return await svc.wait(
            seconds=kw["seconds"], reset_pacing=bool(kw["reset_pacing"]), profile=kw["profile"],
        )
    raise InvalidArgsError(f"Unsupported browser_act action: {action!r}")


async def _dispatch_control(svc: BrowserService, action: str, kw: dict[str, Any]) -> Any:
    prof, port = kw["profile"], kw["port"]
    if action == "show":
        return await svc.show(profile=prof, port=port)
    if action == "pause":
        return await svc.pause(profile=prof, reason=kw["reason"] or "user_takeover")
    if action == "resume":
        return await svc.resume(profile=prof)
    if action == "abort":
        return await svc.abort(profile=prof, reason=kw["reason"] or "user_aborted")
    if action == "await_resume":
        return await svc.await_resume(profile=prof, port=port, timeout=kw["timeout"])
    if action == "overlay_start":
        return await svc.overlay_start(profile=prof)
    if action == "overlay_status":
        return await svc.overlay_status(profile=prof)
    if action == "overlay_stop":
        return await svc.overlay_stop(profile=prof)
    raise InvalidArgsError(f"Unsupported browser_control action: {action!r}")


async def _dispatch_tools(svc: BrowserService, action: str, kw: dict[str, Any]) -> Any:
    prof, port, tid = kw["profile"], kw["port"], kw["target_id"]
    if action == "upload":
        if not kw["files"]:
            raise InvalidArgsError("upload requires files list.")
        return await svc.upload(files=kw["files"], ref=kw["ref"], selector=kw["selector"], target_id=tid, profile=prof, port=port)
    if action == "downloads":
        return await svc.downloads(action=kw["sub_action"] or "list", profile=prof, port=port)
    if action == "logs":
        return await svc.logs(
            initiator=kw["initiator"], exclude_url=kw["exclude_url"], limit=int(kw["limit"] or 30),
            target_id=tid, profile=prof, port=port,
        )
    if action == "state_export":
        if not kw["file_path"]:
            raise InvalidArgsError("state_export requires file_path.")
        return await svc.state_export(out_path=kw["file_path"], profile=prof, port=port)
    if action == "state_import":
        if not kw["file_path"]:
            raise InvalidArgsError("state_import requires file_path.")
        return await svc.state_import(
            file_path=kw["file_path"],
            allow_external=bool(kw["allow_external"]),
            dry_run=bool(kw["dry_run"]),
            profile=prof,
            port=port,
        )
    if action == "recipe_list":
        return await svc.recipe_list(profile=prof)
    if action == "recipe_run":
        if not kw["recipe_name"]:
            raise InvalidArgsError("recipe_run requires recipe_name.")
        return await svc.recipe_run(
            kw["recipe_name"],
            variables=kw["variables"],
            dry_run=bool(kw["dry_run"]),
            profile=prof,
            port=port,
        )
    raise InvalidArgsError(f"Unsupported browser_tools action: {action!r}")


async def _format_minimal_screenshot(
    resp: Any,
    *,
    include_image: bool,
    image_format: str,
    compact: bool,
    text_content_cls: Any,
    image_content_cls: Any,
) -> Any:
    payload = resp.model_dump()
    text_body = format_compact_response(payload) if compact else payload
    if (
        resp.ok
        and include_image
        and text_content_cls is not None
        and image_content_cls is not None
        and isinstance(resp.data, dict)
        and resp.data.get("path")
    ):
        img_path = Path(str(resp.data["path"]))
        if img_path.is_file():
            raw = await asyncio.to_thread(img_path.read_bytes)
            fmt = str(resp.data.get("format") or image_format).lower()
            mime = "image/jpeg" if fmt in {"jpg", "jpeg"} else "image/png"
            txt = text_body if isinstance(text_body, str) else format_compact_response(payload)
            return [
                text_content_cls(type="text", text=txt),
                image_content_cls(type="image", data=base64.b64encode(raw).decode("ascii"), mimeType=mime),
            ]
    return text_body


def register_minimal_mcp_tools(
    mcp: Any,
    svc: BrowserService,
    *,
    text_content_cls: Any,
    image_content_cls: Any,
) -> None:
    """Register the 5 ultra-thin aggregated tools on an MCP server instance."""

    @mcp.tool(name="browser_session")
    async def browser_session(
        action: Annotated[Literal["start", "status", "profiles", "space_start", "spaces", "space_finish", "stop", "tabs", "select_tab", "close_tab", "navigate", "back", "forward"], Field(description="Op")],
        url: Annotated[str | None, Field(description="URL")] = None,
        resume_last_url: Annotated[bool, Field(description="Reopen last URL on start")] = False,
        target_id: Annotated[str | None, Field(description="Tab ID")] = None,
        space: Annotated[str | None, Field(description="Space name")] = None,
        keep: Annotated[bool, Field(description="Keep Space tabs")] = False,
        managed_only: Annotated[bool, Field(description="Managed browser")] = False,
        attach_only: Annotated[bool, Field(description="Attach CDP only")] = False,
        overlay: Annotated[bool | None, Field(description="OS overlay")] = None,
        force: Annotated[bool, Field(description="Force stop")] = False,
        port: Annotated[int | None, Field(description="CDP port")] = None,
        profile: Annotated[str, Field(description="Profile")] = "default",
        compact: Annotated[bool, Field(description="Compact text")] = True,
    ) -> Any:
        """Lifecycle, Spaces & tabs: start, status, profiles, space_start/finish, spaces, stop, tabs, select/close_tab, navigate."""
        try:
            resp = await _dispatch_session(svc, action, locals())
            return _format_mcp_reply(resp, compact=compact)
        except InvalidArgsError as exc:
            return _err_reply(action, profile, exc, compact=compact)

    @mcp.tool(name="browser_perceive")
    async def browser_perceive(
        action: Annotated[Literal["snapshot", "read", "screenshot", "wait_change", "decode"], Field(description="Op")],
        since: Annotated[str | None, Field(description="Delta baseline")] = None,
        region: Annotated[str | list[float] | dict[str, Any] | None, Field(description="Region x,y,w,h")] = None,
        selector: Annotated[str | None, Field(description="CSS selector")] = None,
        clip: Annotated[str | list[float] | dict[str, Any] | None, Field(description="Crop x,y,w,h")] = None,
        ref: Annotated[str | None, Field(description="Ref @eN")] = None,
        full_page: Annotated[bool, Field(description="Full page")] = False,
        decode_pua: Annotated[bool, Field(description="Local PUA decode")] = False,
        digits: Annotated[bool, Field(description="Digits only")] = False,
        max_elements: Annotated[int, Field(description="Max elements")] = 120,
        max_chars: Annotated[int, Field(description="Max chars")] = 4000,
        baseline_text: Annotated[str | None, Field(description="Prior text")] = None,
        timeout: Annotated[float, Field(description="Wait timeout s")] = 15.0,
        image_format: Annotated[Literal["png", "jpeg"], Field(description="Image fmt")] = "jpeg",
        include_image: Annotated[bool, Field(description="Inline image")] = True,
        target_id: Annotated[str | None, Field(description="Tab ID")] = None,
        port: Annotated[int | None, Field(description="CDP port")] = None,
        profile: Annotated[str, Field(description="Profile")] = "default",
        compact: Annotated[bool, Field(description="Compact text")] = True,
    ) -> Any:
        """Zero-Runtime perceive: snapshot, read (decode_pua), screenshot, wait_change, local decode."""
        if action == "snapshot":
            resp = await svc.snapshot(
                since=since, region=region, selector=selector, ref=ref, max_elements=max_elements,
                target_id=target_id, port=port, profile=profile, on_pause="wait",
            )
            return _format_mcp_reply(resp, compact=compact)
        if action == "read":
            resp = await svc.read(
                region=region, full_page=full_page, max_chars=max_chars, decode_pua=decode_pua,
                target_id=target_id, port=port, profile=profile, on_pause="wait",
            )
            return _format_mcp_reply(resp, compact=compact)
        if action == "decode":
            resp = await svc.decode(
                clip=clip or region, ref=ref, selector=selector, digits=digits,
                target_id=target_id, port=port, profile=profile, on_pause="wait",
            )
            return _format_mcp_reply(resp, compact=compact)
        if action == "wait_change":
            resp = await svc.wait_change(
                selector=selector, region=region, baseline_text=baseline_text, timeout=timeout, max_chars=max_chars,
                target_id=target_id, port=port, profile=profile, on_pause="wait",
            )
            return _format_mcp_reply(resp, compact=compact)
        resp = await svc.screenshot(
            clip=clip or region, full_page=full_page, image_format=image_format, quality=85,
            target_id=target_id, port=port, profile=profile, on_pause="wait",
        )
        return await _format_minimal_screenshot(
            resp, include_image=include_image, image_format=image_format, compact=compact,
            text_content_cls=text_content_cls, image_content_cls=image_content_cls,
        )

    @mcp.tool(name="browser_act")
    async def browser_act(
        action: Annotated[Literal["click", "drag", "hover", "type", "key", "scroll", "batch", "wait"], Field(description="Action op")],
        ref: Annotated[str | None, Field(description="Target @eN ref")] = None,
        x: Annotated[float | None, Field(description="X (CSS px)")] = None,
        y: Annotated[float | None, Field(description="Y (CSS px)")] = None,
        to_ref: Annotated[str | None, Field(description="Drag target @eN")] = None,
        dx: Annotated[float | None, Field(description="Horizontal drag px")] = None,
        dy: Annotated[float | None, Field(description="Scroll/drag vertical px")] = None,
        text: Annotated[str | None, Field(description="Text to type")] = None,
        key: Annotated[str | None, Field(description="Key name")] = None,
        modifiers: Annotated[str | None, Field(description="Comma modifiers")] = None,
        hold_ms: Annotated[int, Field(description="Hold click ms")] = 0,
        clear_first: Annotated[bool, Field(description="Clear before typing")] = False,
        steps: Annotated[list[dict[str, Any]] | None, Field(description="Batch steps (supports optional/if_text/click_matched/match)")] = None,
        with_diff: Annotated[bool | None, Field(description="Post-action AX delta (default true for click/type/batch, false for scroll)")] = None,
        force: Annotated[bool, Field(description="Bypass occlusion/disabled guard")] = False,
        pace: Annotated[Literal["auto", "brisk", "stealth", "none"], Field(description="Cadence")] = "auto",
        dialog_policy: Annotated[Literal["dismiss", "accept", "manual"] | None, Field(description="JS dialog policy")] = None,
        seconds: Annotated[float | None, Field(description="Wait seconds")] = None,
        reset_pacing: Annotated[bool, Field(description="Reset pacing counters")] = False,
        target_id: Annotated[str | None, Field(description="Tab ID")] = None,
        port: Annotated[int | None, Field(description="Local CDP port")] = None,
        profile: Annotated[str, Field(description="Profile name")] = "default",
        compact: Annotated[bool, Field(description="Return compact text")] = True,
    ) -> Any:
        """Human-paced 100%-stealth actions: click, drag, hover, type, key, scroll, batch, or wait."""
        try:
            resp = await _dispatch_act(svc, action, locals())
            return _format_mcp_reply(resp, compact=compact)
        except InvalidArgsError as exc:
            return _err_reply(action, profile, exc, compact=compact)

    @mcp.tool(name="browser_control")
    async def browser_control(
        action: Annotated[Literal["show", "pause", "resume", "abort", "await_resume", "overlay_start", "overlay_status", "overlay_stop"], Field(description="Control op")],
        reason: Annotated[str | None, Field(description="Pause/abort reason")] = None,
        timeout: Annotated[float | None, Field(description="Wait timeout s (default 45; env OONE_BROWSER_PAUSE_WAIT_TIMEOUT)")] = None,
        port: Annotated[int | None, Field(description="Local CDP port")] = None,
        profile: Annotated[str, Field(description="Profile name")] = "default",
        compact: Annotated[bool, Field(description="Return compact text")] = True,
    ) -> Any:
        """Human takeover & native overlay: show, pause, resume, abort, await_resume, overlay_start/status/stop."""
        try:
            resp = await _dispatch_control(svc, action, locals())
            return _format_mcp_reply(resp, compact=compact)
        except InvalidArgsError as exc:
            return _err_reply(action, profile, exc, compact=compact)

    @mcp.tool(name="browser_tools")
    async def browser_tools(
        action: Annotated[Literal["upload", "downloads", "logs", "state_export", "state_import", "recipe_list", "recipe_run"], Field(description="Utility op")],
        files: Annotated[list[str] | None, Field(description="Local files to upload")] = None,
        ref: Annotated[str | None, Field(description="Upload @eN ref")] = None,
        selector: Annotated[str | None, Field(description="CSS selector")] = None,
        file_path: Annotated[str | None, Field(description="State JSON path")] = None,
        allow_external: Annotated[bool, Field(description="Allow external state_import")] = False,
        dry_run: Annotated[bool, Field(description="Preview without writing")] = False,
        sub_action: Annotated[str | None, Field(description="Downloads sub-action")] = None,
        initiator: Annotated[str | None, Field(description="Logs initiator csv")] = None,
        exclude_url: Annotated[str | None, Field(description="Logs exclude csv")] = None,
        limit: Annotated[int, Field(description="Max log entries")] = 30,
        recipe_name: Annotated[str | None, Field(description="Recipe name")] = None,
        variables: Annotated[dict[str, Any] | None, Field(description="Recipe vars")] = None,
        target_id: Annotated[str | None, Field(description="Tab ID")] = None,
        port: Annotated[int | None, Field(description="Local CDP port")] = None,
        profile: Annotated[str, Field(description="Profile name")] = "default",
        compact: Annotated[bool, Field(description="Return compact text")] = True,
    ) -> Any:
        """Utilities: upload, downloads, logs (zero Runtime.enable), state_export/import, recipe_run/list."""
        try:
            resp = await _dispatch_tools(svc, action, locals())
            return _format_mcp_reply(resp, compact=compact)
        except InvalidArgsError as exc:
            return _err_reply(action, profile, exc, compact=compact)


__all__ = [
    "MINIMAL_TOOL_CATALOG",
    "register_minimal_mcp_tools",
]
