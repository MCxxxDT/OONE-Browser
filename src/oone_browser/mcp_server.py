"""Reserved MCP Server thin bridge delegating 100% of operations to BrowserService."""

from __future__ import annotations

import base64
import importlib
import importlib.metadata
import importlib.util
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .errors import ErrorCode, OoneBrowserError
from .models import AfterTakeoverPolicy, DialogPolicy, PaceMode, PauseBehavior
from .screenshot import ImageFormat

if TYPE_CHECKING:
    from .service import BrowserService

MCP_TOOL_CATALOG: tuple[dict[str, str], ...] = (
    {"name": "browser_start", "description": "Attach to an existing CDP debug port or launch a managed browser."},
    {"name": "browser_status", "description": "Pure read-only browser connectivity, visibility, page info, tab/window counts, and pacing."},
    {"name": "browser_show", "description": "Bring browser window to foreground for explicit manual user handoff."},
    {"name": "browser_stop", "description": "Close managed browser or detach cleanly from external browser."},
    {"name": "browser_tabs", "description": "List open browser page targets (sanitized URLs and titles)."},
    {"name": "browser_select_tab", "description": "Switch active bound target tab without stealing focus."},
    {"name": "browser_navigate", "description": "Navigate bound tab (guarded against non-click URL new tabs)."},
    {"name": "browser_snapshot", "description": "Capture compact zero-Runtime.enable AX tree snapshot with @eN refs & CSS bounds."},
    {"name": "browser_read", "description": "Read clean visible text from a CSS viewport region or page without screenshots or Runtime.enable."},
    {"name": "browser_screenshot", "description": "Capture viewport, clipped region, or full-page screenshot."},
    {"name": "browser_click", "description": "Execute a human-paced coordinate or @eN ref click."},
    {"name": "browser_type", "description": "Execute human-paced mixed ASCII/CJK text input (optional @eN focus)."},
    {"name": "browser_key", "description": "Press a native keyboard key or modifier shortcut."},
    {"name": "browser_scroll", "description": "Execute human-paced sinusoidal wheel scroll (optional @eN container)."},
    {"name": "browser_batch", "description": "Execute multiple validated steps over one CDP session with pause-wait support."},
    {"name": "browser_wait", "description": "Apply natural reading delay or pacing cooldown."},
    {"name": "browser_pause", "description": "Pause Agent control gate for manual user takeover."},
    {"name": "browser_resume", "description": "Hand control back to Agent and wake waiting commands."},
    {"name": "browser_abort", "description": "Abort Agent execution on this profile."},
    {"name": "browser_await_resume", "description": "Wait quietly (zero LLM tokens) until user resumes or aborts."},
    {"name": "browser_overlay_start", "description": "Start OS-native zero-DOM-injection visual overlay (glow border, cursor, takeover pill)."},
    {"name": "browser_overlay_status", "description": "Inspect native visual overlay status and platform capabilities."},
    {"name": "browser_overlay_stop", "description": "Stop native visual overlay without closing the browser."},
    {"name": "browser_recipe_save", "description": "Save a validated fixed-workflow Stage 3 recipe with semantic AX anchors."},
    {"name": "browser_recipe_list", "description": "List saved Stage 3 recipes."},
    {"name": "browser_recipe_show", "description": "Inspect a saved Stage 3 recipe definition."},
    {"name": "browser_recipe_delete", "description": "Delete a saved Stage 3 recipe."},
    {"name": "browser_recipe_patch_step", "description": "Self-heal a single broken step in a saved recipe."},
    {"name": "browser_recipe_run", "description": "Replay a fixed-workflow recipe with 0 LLM tokens, strict preconditions, and safe post-takeover handoff."},
)


def get_tool_definitions() -> list[dict[str, str]]:
    """Return static MCP tool metadata for introspection and offline verification."""
    return [dict(item) for item in MCP_TOOL_CATALOG]


def _load_mcp_server_class() -> tuple[Any, Any, Any]:
    """Load FastMCP (mcp 1.x) or MCPServer (mcp 2.x), distinguishing missing vs incompatible installs."""
    if importlib.util.find_spec("mcp") is None:
        raise OoneBrowserError(
            ErrorCode.MCP_DEPENDENCY_MISSING,
            "Optional MCP dependency is not installed. Run `uv sync --extra mcp` and launch with `uv run --extra mcp oone-browser mcp`.",
            recoverable=False,
        )

    installed_ver = "unknown"
    try:
        installed_ver = importlib.metadata.version("mcp")
    except Exception:
        pass

    server_cls = None
    last_err: Exception | None = None
    for mod_name, attr_name in (
        ("mcp.server.fastmcp", "FastMCP"),
        ("mcp.server.mcpserver", "MCPServer"),
    ):
        try:
            mod = importlib.import_module(mod_name)
            candidate = getattr(mod, attr_name, None)
            if candidate is not None:
                server_cls = candidate
                break
        except Exception as exc:
            last_err = exc

    if server_cls is None:
        raise OoneBrowserError(
            ErrorCode.MCP_DEPENDENCY_INCOMPATIBLE,
            f"Installed `mcp` package (version {installed_ver}) is incompatible with OONE Browser's MCP bridge. "
            "Install a supported version (`mcp>=1.0,<2`) via `uv sync --extra mcp`.",
            details={
                "installed_version": installed_ver,
                "error": f"{type(last_err).__name__}: {last_err}" if last_err else "server class not found",
            },
            recoverable=False,
        ) from last_err

    text_content_cls = None
    image_content_cls = None
    try:
        types_mod = importlib.import_module("mcp.types")
        text_content_cls = getattr(types_mod, "TextContent", None)
        image_content_cls = getattr(types_mod, "ImageContent", None)
    except Exception:
        pass
    return server_cls, text_content_cls, image_content_cls


def create_mcp_server(service: BrowserService | None = None) -> Any:
    """Create a FastMCP/MCPServer exposing BrowserService methods (requires optional `[mcp]` extra)."""
    server_cls, text_content_cls, image_content_cls = _load_mcp_server_class()

    if service is None:
        from .service import BrowserService

        svc = BrowserService(keep_warm_sessions=True)
    else:
        svc = service
    mcp = server_cls("oone-browser")

    @mcp.tool(name="browser_start")
    async def browser_start(
        profile: str = "default",
        url: str | None = None,
        port: int | None = None,
        attach_only: bool = False,
        managed_only: bool = False,
        new_tab: bool = False,
        allow_url_new_tab: bool = False,
    ) -> dict[str, Any]:
        """Attach to an existing CDP debug port or launch a managed browser."""
        return (
            await svc.start(
                profile=profile,
                port=port,
                url=url,
                attach_only=attach_only,
                managed_only=managed_only,
                new_tab=new_tab,
                allow_url_new_tab=allow_url_new_tab,
            )
        ).model_dump()

    @mcp.tool(name="browser_status")
    async def browser_status(profile: str = "default", port: int | None = None) -> dict[str, Any]:
        """Inspect browser connectivity, visibility, page info, and pacing."""
        return (await svc.status(profile=profile, port=port)).model_dump()

    @mcp.tool(name="browser_show")
    async def browser_show(profile: str = "default", port: int | None = None) -> dict[str, Any]:
        """Bring browser window to foreground for explicit manual user handoff."""
        return (await svc.show(profile=profile, port=port)).model_dump()

    @mcp.tool(name="browser_stop")
    async def browser_stop(
        profile: str = "default",
        port: int | None = None,
        force: bool = False,
        include_external: bool = False,
    ) -> dict[str, Any]:
        """Close managed browser or detach cleanly from external browser."""
        return (
            await svc.stop(
                profile=profile,
                port=port,
                force=force,
                include_external=include_external,
            )
        ).model_dump()

    @mcp.tool(name="browser_tabs")
    async def browser_tabs(profile: str = "default", port: int | None = None) -> dict[str, Any]:
        """List open browser page targets (sanitized URLs and titles)."""
        return (await svc.tabs(profile=profile, port=port)).model_dump()

    @mcp.tool(name="browser_select_tab")
    async def browser_select_tab(
        target_id: str,
        profile: str = "default",
        port: int | None = None,
    ) -> dict[str, Any]:
        """Switch active bound target tab without stealing focus."""
        return (await svc.select_tab(target_id, profile=profile, port=port)).model_dump()

    @mcp.tool(name="browser_navigate")
    async def browser_navigate(
        url: str,
        profile: str = "default",
        port: int | None = None,
        new_tab: bool = False,
        allow_url_new_tab: bool = False,
        wait_seconds: float = 0.0,
        on_pause: PauseBehavior = "wait",
    ) -> dict[str, Any]:
        """Navigate bound tab (guarded against non-click URL new tabs)."""
        return (
            await svc.navigate(
                url,
                profile=profile,
                port=port,
                new_tab=new_tab,
                allow_url_new_tab=allow_url_new_tab,
                wait_seconds=wait_seconds,
                on_pause=on_pause,
            )
        ).model_dump()

    @mcp.tool(name="browser_snapshot")
    async def browser_snapshot(
        profile: str = "default",
        port: int | None = None,
        interactive_only: bool = True,
        include_offscreen: bool = False,
        include_elements: bool = False,
        max_elements: int = 120,
        on_pause: PauseBehavior = "wait",
    ) -> dict[str, Any]:
        """Capture compact zero-Runtime.enable AX tree snapshot with @eN refs & CSS bounds."""
        return (
            await svc.snapshot(
                profile=profile,
                port=port,
                interactive_only=interactive_only,
                include_offscreen=include_offscreen,
                include_elements=include_elements,
                max_elements=max_elements,
                on_pause=on_pause,
            )
        ).model_dump()

    @mcp.tool(name="browser_read")
    async def browser_read(
        region: str | None = None,
        full_page: bool = False,
        max_chars: int = 4000,
        profile: str = "default",
        port: int | None = None,
    ) -> dict[str, Any]:
        """Read clean visible text from a CSS viewport region or page without screenshots."""
        return (
            await svc.read(
                profile=profile,
                port=port,
                region=region,
                full_page=full_page,
                max_chars=max_chars,
            )
        ).model_dump()

    @mcp.tool(name="browser_screenshot")
    async def browser_screenshot(
        profile: str = "default",
        port: int | None = None,
        clip: str | None = None,
        full_page: bool = False,
        image_format: ImageFormat = "png",
        quality: int | None = None,
        scale: float = 1.0,
        include_image: bool = True,
        on_pause: PauseBehavior = "wait",
    ) -> Any:
        """Capture viewport, clipped region, or full-page screenshot (returns image content + metadata)."""
        resp = await svc.screenshot(
            profile=profile,
            port=port,
            clip=clip,
            full_page=full_page,
            image_format=image_format,
            quality=quality,
            scale=scale,
            on_pause=on_pause,
        )
        payload = resp.model_dump()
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
                raw_bytes = img_path.read_bytes()
                fmt = str(resp.data.get("format") or image_format).lower()
                mime = "image/jpeg" if fmt in {"jpg", "jpeg"} else "image/png"
                return [
                    text_content_cls(type="text", text=json.dumps(payload, ensure_ascii=False)),
                    image_content_cls(
                        type="image",
                        data=base64.b64encode(raw_bytes).decode("ascii"),
                        mimeType=mime,
                    ),
                ]
        return payload

    @mcp.tool(name="browser_click")
    async def browser_click(
        x: float | None = None,
        y: float | None = None,
        ref: str | None = None,
        width: float = 0.0,
        height: float = 0.0,
        button: Literal["left", "right", "middle"] = "left",
        click_count: int = 1,
        jitter: bool = True,
        pace: PaceMode = "auto",
        on_pause: PauseBehavior = "wait",
        profile: str = "default",
        port: int | None = None,
    ) -> dict[str, Any]:
        """Execute a human-paced coordinate or @eN ref click."""
        return (
            await svc.click(
                x=x,
                y=y,
                ref=ref,
                width=width,
                height=height,
                button=button,
                click_count=click_count,
                jitter=jitter,
                pace=pace,
                on_pause=on_pause,
                profile=profile,
                port=port,
            )
        ).model_dump()

    @mcp.tool(name="browser_type")
    async def browser_type(
        text: str,
        x: float | None = None,
        y: float | None = None,
        ref: str | None = None,
        width: float = 0.0,
        height: float = 0.0,
        clear_first: bool = False,
        newline_mode: Literal["shift-enter", "enter"] = "shift-enter",
        pace: PaceMode = "auto",
        on_pause: PauseBehavior = "wait",
        profile: str = "default",
        port: int | None = None,
    ) -> dict[str, Any]:
        """Execute human-paced mixed ASCII/CJK text input (optional @eN focus)."""
        return (
            await svc.type_text(
                text=text,
                x=x,
                y=y,
                ref=ref,
                width=width,
                height=height,
                clear_first=clear_first,
                newline_mode=newline_mode,
                pace=pace,
                on_pause=on_pause,
                profile=profile,
                port=port,
            )
        ).model_dump()

    @mcp.tool(name="browser_key")
    async def browser_key(
        key: str,
        modifiers: str | None = None,
        pace: PaceMode = "auto",
        on_pause: PauseBehavior = "wait",
        profile: str = "default",
        port: int | None = None,
    ) -> dict[str, Any]:
        """Press a native keyboard key or modifier shortcut."""
        return (
            await svc.press_key(
                key=key,
                modifiers=modifiers,
                pace=pace,
                on_pause=on_pause,
                profile=profile,
                port=port,
            )
        ).model_dump()

    @mcp.tool(name="browser_scroll")
    async def browser_scroll(
        delta_y: float,
        x: float | None = None,
        y: float | None = None,
        ref: str | None = None,
        width: float = 0.0,
        height: float = 0.0,
        steps: int | None = None,
        pace: PaceMode = "auto",
        on_pause: PauseBehavior = "wait",
        profile: str = "default",
        port: int | None = None,
    ) -> dict[str, Any]:
        """Execute human-paced sinusoidal wheel scroll (optional @eN container)."""
        return (
            await svc.scroll(
                delta_y=delta_y,
                x=x,
                y=y,
                ref=ref,
                width=width,
                height=height,
                steps=steps,
                pace=pace,
                on_pause=on_pause,
                profile=profile,
                port=port,
            )
        ).model_dump()

    @mcp.tool(name="browser_batch")
    async def browser_batch(
        steps: list[dict[str, Any]],
        stop_on_error: bool = True,
        on_pause: PauseBehavior = "wait",
        profile: str = "default",
        port: int | None = None,
    ) -> dict[str, Any]:
        """Execute multiple validated steps over one CDP session with pause-wait support."""
        return (
            await svc.batch(
                steps,
                stop_on_error=stop_on_error,
                on_pause=on_pause,
                profile=profile,
                port=port,
            )
        ).model_dump()

    @mcp.tool(name="browser_wait")
    async def browser_wait(
        seconds: float | None = None,
        reading_chars: int | None = None,
        cooldown: bool = False,
        dry_run: bool = False,
        profile: str = "default",
    ) -> dict[str, Any]:
        """Apply natural reading delay or pacing cooldown."""
        return (
            await svc.wait(
                seconds=seconds,
                reading_chars=reading_chars,
                cooldown=cooldown,
                dry_run=dry_run,
                profile=profile,
            )
        ).model_dump()

    @mcp.tool(name="browser_pause")
    async def browser_pause(profile: str = "default", reason: str = "user_takeover") -> dict[str, Any]:
        """Pause Agent control gate for manual user takeover."""
        return (await svc.pause(profile=profile, reason=reason)).model_dump()

    @mcp.tool(name="browser_resume")
    async def browser_resume(profile: str = "default") -> dict[str, Any]:
        """Hand control back to Agent and wake waiting commands."""
        return (await svc.resume(profile=profile)).model_dump()

    @mcp.tool(name="browser_abort")
    async def browser_abort(profile: str = "default", reason: str = "user_aborted") -> dict[str, Any]:
        """Abort Agent execution on this profile."""
        return (await svc.abort(profile=profile, reason=reason)).model_dump()

    @mcp.tool(name="browser_await_resume")
    async def browser_await_resume(
        profile: str = "default",
        port: int | None = None,
        timeout: float = 600.0,
    ) -> dict[str, Any]:
        """Wait quietly (zero LLM tokens) until user resumes or aborts."""
        return (await svc.await_resume(profile=profile, port=port, timeout=timeout)).model_dump()

    @mcp.tool(name="browser_overlay_start")
    async def browser_overlay_start(
        profile: str = "default",
        port: int | None = None,
        auto_takeover_on_click: bool = True,
    ) -> dict[str, Any]:
        """Start OS-native zero-DOM-injection visual overlay (glow border, cursor, takeover pill)."""
        return (
            await svc.overlay_start(
                profile=profile,
                port=port,
                auto_takeover_on_click=auto_takeover_on_click,
            )
        ).model_dump()

    @mcp.tool(name="browser_overlay_status")
    async def browser_overlay_status(profile: str = "default") -> dict[str, Any]:
        """Inspect native visual overlay status and platform capabilities."""
        return (await svc.overlay_status(profile=profile)).model_dump()

    @mcp.tool(name="browser_overlay_stop")
    async def browser_overlay_stop(profile: str = "default") -> dict[str, Any]:
        """Stop native visual overlay without closing the browser."""
        return (await svc.overlay_stop(profile=profile)).model_dump()

    @mcp.tool(name="browser_recipe_save")
    async def browser_recipe_save(
        recipe: dict[str, Any],
        profile: str = "default",
    ) -> dict[str, Any]:
        """Save a validated fixed-workflow Stage 3 recipe with semantic AX anchors."""
        return (await svc.recipe_save(recipe, profile=profile)).model_dump()

    @mcp.tool(name="browser_recipe_list")
    async def browser_recipe_list(profile: str = "default") -> dict[str, Any]:
        """List saved Stage 3 recipes."""
        return (await svc.recipe_list(profile=profile)).model_dump()

    @mcp.tool(name="browser_recipe_show")
    async def browser_recipe_show(name: str, profile: str = "default") -> dict[str, Any]:
        """Inspect a saved Stage 3 recipe definition."""
        return (await svc.recipe_show(name, profile=profile)).model_dump()

    @mcp.tool(name="browser_recipe_delete")
    async def browser_recipe_delete(name: str, profile: str = "default") -> dict[str, Any]:
        """Delete a saved Stage 3 recipe."""
        return (await svc.recipe_delete(name, profile=profile)).model_dump()

    @mcp.tool(name="browser_recipe_patch_step")
    async def browser_recipe_patch_step(
        name: str,
        step_index: int,
        anchor: dict[str, Any] | None = None,
        label: str | None = None,
        text_template: str | None = None,
        url_pattern: str | None = None,
        profile: str = "default",
    ) -> dict[str, Any]:
        """Self-heal a single broken step in a saved recipe."""
        return (
            await svc.recipe_patch_step(
                name,
                step_index,
                anchor=anchor,
                label=label,
                text_template=text_template,
                url_pattern=url_pattern,
                profile=profile,
            )
        ).model_dump()

    @mcp.tool(name="browser_recipe_run")
    async def browser_recipe_run(
        name: str,
        variables: dict[str, str] | None = None,
        start_step: int = 0,
        after_takeover: AfterTakeoverPolicy = "handoff",
        stop_before_irreversible: bool = True,
        skip_gates: bool = False,
        dry_run: bool = False,
        on_pause: PauseBehavior = "wait",
        dialog_policy: DialogPolicy | None = None,
        profile: str = "default",
        port: int | None = None,
    ) -> dict[str, Any]:
        """Replay a fixed-workflow recipe with 0 LLM tokens, strict preconditions, and safe post-takeover handoff."""
        return (
            await svc.recipe_run(
                name,
                variables=variables,
                start_step=start_step,
                after_takeover=after_takeover,
                stop_before_irreversible=stop_before_irreversible,
                skip_gates=skip_gates,
                dry_run=dry_run,
                on_pause=on_pause,
                dialog_policy=dialog_policy,
                profile=profile,
                port=port,
            )
        ).model_dump()

    return mcp


def run_mcp_stdio(service: BrowserService | None = None) -> None:
    """Start the MCP server over stdio."""
    server = create_mcp_server(service)
    server.run(transport="stdio")
