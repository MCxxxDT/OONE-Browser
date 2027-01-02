"""Single source of truth for all service commands shared across CLI, MCP, Daemon, and BrowserService.

Kept strictly lightweight (stdlib only at import time) so importing `oone_browser` or running
`oone-browser --help` never eagerly loads `httpx`, `websockets`, `mcp`, or `BrowserService`.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from typing import Any

from .command_registry_extra import build_extra_command_specs


@dataclass(frozen=True, slots=True)
class CliArgSpec:
    """Declarative argparse option/positional specification plus mapping to a BrowserService kwarg."""

    flags: tuple[str, ...]
    param: str | None = None  # Target service kwarg; None when handled by a custom payload resolver
    dest: str | None = None
    arg_type: Any = None
    action: str | None = None
    choices: tuple[str, ...] | None = None
    default: Any = None
    has_default: bool = False
    required: bool = False
    help: str = ""
    negate: bool = False  # True -> service param receives `not bool(getattr(args, attr))`
    coerce: Any = None  # Optional converter applied to getattr(args, attr) before dispatch

    @property
    def attr_name(self) -> str:
        if self.dest:
            return self.dest
        first = self.flags[0]
        return first.lstrip("-").replace("-", "_")

    def register(self, parser: argparse.ArgumentParser) -> None:
        kwargs: dict[str, Any] = {}
        if self.dest is not None:
            kwargs["dest"] = self.dest
        if self.action is not None:
            kwargs["action"] = self.action
        if self.arg_type is not None:
            kwargs["type"] = self.arg_type
        if self.choices is not None:
            kwargs["choices"] = list(self.choices)
        if self.has_default:
            kwargs["default"] = self.default
        if self.required:
            kwargs["required"] = True
        if self.help:
            kwargs["help"] = self.help
        parser.add_argument(*self.flags, **kwargs)


@dataclass(frozen=True, slots=True)
class CommandSpec:
    """Unified command contract driving CLI parsing/dispatch, MCP tool registration, and daemon allowlists."""

    service_method: str
    cli_path: tuple[str, ...]
    mcp_name: str
    description: str
    cli_help: str = ""
    idempotent: bool = False
    supports_dialog_policy: bool = False
    daemon_dispatchable: bool = True
    agent_control_command: str | None = None
    cli_include_profile: bool = True
    cli_include_cdp: bool = False
    cli_include_fast: bool = False
    cli_include_pause: bool = False
    cli_args: tuple[CliArgSpec, ...] = ()
    mcp_params: tuple[str, ...] = ()
    mcp_default_overrides: tuple[tuple[str, Any], ...] = ()
    mcp_type_overrides: tuple[tuple[str, str], ...] = ()
    mcp_extra_params: tuple[tuple[str, str, Any], ...] = ()


_TAB_ARG = CliArgSpec(
    ("--tab",),
    param="target_id",
    default=None,
    has_default=True,
    help="Target tab ID from `tabs`",
)
_WITH_DIFF_ARG = CliArgSpec(
    ("--with-diff",),
    param="with_diff",
    action="store_true",
    help="Return post-action AX delta & refresh @eN refs",
)

_CORE_COMMAND_SPECS: tuple[CommandSpec, ...] = (
    CommandSpec(
        service_method="start",
        cli_path=("start",),
        mcp_name="browser_start",
        description="Attach to an existing CDP debug port or launch a managed browser.",
        cli_help="Attach existing debug port or launch a managed browser",
        cli_include_cdp=True,
        cli_args=(
            CliArgSpec(("--url",), param="url", default=None, has_default=True, help="Optional URL to open"),
            CliArgSpec(("--resume",), param="resume_last_url", dest="resume_last_url", action="store_true", help="Reopen the last recorded URL for this profile"),
            CliArgSpec(("--attach",), param="attach_only", action="store_true", help="Only attach to an already-running CDP port"),
            CliArgSpec(("--managed",), param="managed_only", action="store_true", help="Always use an isolated managed browser"),
            CliArgSpec(("--browser-exe",), param="browser_exe", default=None, has_default=True, help="Explicit path to Chromium/Chrome/Edge binary"),
            CliArgSpec(("--wait-timeout",), param="wait_timeout", arg_type=float, default=10.0, has_default=True, help="Launch readiness timeout in seconds"),
            CliArgSpec(("--new-tab",), param="new_tab", action="store_true", help="Open a dedicated background tab (guarded)"),
            CliArgSpec(
                ("--allow-url-new-tab",),
                param="allow_url_new_tab",
                action="store_true",
                help="Explicitly allow programmatic URL new-tab creation when an active page already exists",
            ),
            CliArgSpec(
                ("--overlay",),
                param="overlay",
                dest="overlay",
                action="store_true",
                default=None,
                has_default=True,
                help="Explicitly enable OS-native zero-DOM-injection visual overlay",
            ),
            CliArgSpec(
                ("--no-overlay",),
                param=None,
                dest="overlay",
                action="store_false",
                help="Disable OS-native visual overlay on start",
            ),
        ),
        mcp_params=("profile", "url", "resume_last_url", "port", "attach_only", "managed_only", "wait_timeout", "new_tab", "allow_url_new_tab", "overlay"),
    ),
    CommandSpec(
        service_method="status",
        cli_path=("status",),
        mcp_name="browser_status",
        description="Pure read-only browser connectivity, visibility, page info, tab/window counts, and pacing.",
        cli_help="Inspect browser connection, visibility, page info, and pacing",
        idempotent=True,
        cli_include_cdp=True,
        cli_args=(_TAB_ARG,),
        mcp_params=("profile", "port", "target_id"),
    ),
    CommandSpec(
        service_method="show",
        cli_path=("show",),
        mcp_name="browser_show",
        description="Bring browser window to foreground for explicit manual user handoff.",
        cli_help="Bring browser window & bound tab to foreground for user handoff",
        cli_include_cdp=True,
        mcp_params=("profile", "port"),
    ),
    CommandSpec(
        service_method="stop",
        cli_path=("stop",),
        mcp_name="browser_stop",
        description="Close managed browser or detach cleanly from external browser.",
        cli_help="Close managed browser or detach from external browser",
        cli_include_cdp=True,
        cli_args=(
            CliArgSpec(("--force",), param="force", action="store_true", help="Force terminate managed browser processes"),
            CliArgSpec(
                ("--include-external",),
                param="include_external",
                action="store_true",
                help="Explicitly allow closing an externally launched browser",
            ),
        ),
        mcp_params=("profile", "port", "force", "include_external"),
    ),
    CommandSpec(
        service_method="tabs",
        cli_path=("tabs",),
        mcp_name="browser_tabs",
        description="List open browser page targets (sanitized URLs and titles).",
        cli_help="List open page targets",
        idempotent=True,
        cli_include_cdp=True,
        mcp_params=("profile", "port"),
    ),
    CommandSpec(
        service_method="select_tab",
        cli_path=("tab",),
        mcp_name="browser_select_tab",
        description="Switch active bound target tab without stealing focus.",
        cli_help="Bind to a specific page target ID (or `tab close <target_id>` to close a tab)",
        cli_include_cdp=True,
        cli_args=(CliArgSpec(("target_id",), param="target_id", help="Target ID from `tabs` (or 'close')"),),
        mcp_params=("target_id", "profile", "port"),
    ),
    CommandSpec(
        service_method="close_tab",
        cli_path=("tab", "close"),
        mcp_name="browser_close_tab",
        description="Close a specific page tab (or active bound tab) via CDP without affecting other tabs.",
        cli_help="Close a specific page target ID",
        cli_include_cdp=True,
        cli_args=(CliArgSpec(("target_id",), param="target_id", default=None, has_default=True, help="Target ID from `tabs`"),),
        mcp_params=("target_id", "profile", "port"),
    ),
    CommandSpec(
        service_method="navigate",
        cli_path=("navigate",),
        mcp_name="browser_navigate",
        description="Navigate bound tab (guarded against non-click URL new tabs).",
        cli_help="Navigate bound tab or a guarded new tab to URL",
        supports_dialog_policy=True,
        agent_control_command="navigate",
        cli_include_cdp=True,
        cli_include_pause=True,
        cli_args=(
            CliArgSpec(("url",), param="url", help="Destination URL"),
            CliArgSpec(("--new-tab",), param="new_tab", action="store_true", help="Open URL in a new background tab (guarded)"),
            CliArgSpec(
                ("--allow-url-new-tab",),
                param="allow_url_new_tab",
                action="store_true",
                help="Explicitly allow programmatic URL new-tab creation when an active page already exists",
            ),
            CliArgSpec(("--wait-seconds",), param="wait_seconds", arg_type=float, default=0.0, has_default=True, help="Optional post-navigation wait"),
            CliArgSpec(("--wait-timeout",), param="wait_timeout", arg_type=float, default=8.0, has_default=True, help="Max seconds to wait for navigation commit"),
            CliArgSpec(("--wait-until",), param="wait_until", choices=("auto", "complete", "interactive", "domcontentloaded", "snapshot-ready"), default="auto", has_default=True, help="Load target (default auto)"),
            _TAB_ARG,
        ),
        mcp_params=("url", "profile", "port", "target_id", "new_tab", "allow_url_new_tab", "wait_seconds", "wait_timeout", "wait_until", "on_pause", "dialog_policy"),
        mcp_default_overrides=(("on_pause", "wait"),),
    ),
    CommandSpec(
        service_method="back",
        cli_path=("back",),
        mcp_name="browser_back",
        description="Navigate bound tab backward in browser history (zero Runtime.enable).",
        cli_help="Go back in browser tab history",
        supports_dialog_policy=True,
        agent_control_command="back",
        cli_include_cdp=True,
        cli_include_pause=True,
        cli_args=(
            CliArgSpec(("--steps",), param="steps", arg_type=int, default=1, has_default=True, coerce=int, help="History steps back (default 1)"),
            CliArgSpec(("--wait-timeout",), param="wait_timeout", arg_type=float, default=8.0, has_default=True, help="Max seconds to wait for commit"),
            CliArgSpec(("--wait-until",), param="wait_until", choices=("auto", "complete", "interactive", "domcontentloaded", "snapshot-ready"), default="auto", has_default=True, help="Load target (default auto)"),
            _TAB_ARG,
        ),
        mcp_params=("steps", "profile", "port", "target_id", "wait_timeout", "wait_until", "on_pause", "dialog_policy"),
        mcp_default_overrides=(("on_pause", "wait"),),
    ),
    CommandSpec(
        service_method="forward",
        cli_path=("forward",),
        mcp_name="browser_forward",
        description="Navigate bound tab forward in browser history (zero Runtime.enable).",
        cli_help="Go forward in browser tab history",
        supports_dialog_policy=True,
        agent_control_command="forward",
        cli_include_cdp=True,
        cli_include_pause=True,
        cli_args=(
            CliArgSpec(("--steps",), param="steps", arg_type=int, default=1, has_default=True, coerce=int, help="History steps forward (default 1)"),
            CliArgSpec(("--wait-timeout",), param="wait_timeout", arg_type=float, default=8.0, has_default=True, help="Max seconds to wait for commit"),
            CliArgSpec(("--wait-until",), param="wait_until", choices=("auto", "complete", "interactive", "domcontentloaded", "snapshot-ready"), default="auto", has_default=True, help="Load target (default auto)"),
            _TAB_ARG,
        ),
        mcp_params=("steps", "profile", "port", "target_id", "wait_timeout", "wait_until", "on_pause", "dialog_policy"),
        mcp_default_overrides=(("on_pause", "wait"),),
    ),
    CommandSpec(
        service_method="snapshot",
        cli_path=("snapshot",),
        mcp_name="browser_snapshot",
        description="Capture compact zero-Runtime.enable AX tree snapshot with @eN refs & CSS bounds.",
        cli_help="Capture compact zero-Runtime.enable AX tree snapshot with @eN refs & CSS bounds",
        supports_dialog_policy=True,
        agent_control_command="snapshot",
        cli_include_cdp=True,
        cli_include_pause=True,
        cli_args=(
            CliArgSpec(("--all",), param="interactive_only", dest="include_all", action="store_true", negate=True, help="Include non-interactive structural nodes"),
            CliArgSpec(("--include-offscreen",), param="include_offscreen", action="store_true", coerce=bool, help="Include elements outside current viewport"),
            CliArgSpec(
                ("--include-elements",),
                param="include_elements",
                action="store_true",
                coerce=bool,
                help="Include JSON elements (saves ~90%% tokens omitted)",
            ),
            CliArgSpec(("--max-elements",), param="max_elements", arg_type=int, default=120, has_default=True, coerce=int, help="Max elements (1-500)"),
            CliArgSpec(
                ("--since",),
                param="since",
                default=None,
                has_default=True,
                help="Delta vs prior snapshot_id or 'last'",
            ),
            CliArgSpec(("--region",), param="region", default=None, has_default=True, help="CSS viewport region 'x,y,w,h'"),
            CliArgSpec(("--selector",), param="selector", default=None, has_default=True, help="CSS selector or @eN ref scope"),
            CliArgSpec(("--ref",), param="ref", default=None, has_default=True, help="Element ref @eN scope from latest snapshot"),
            _TAB_ARG,
        ),
        mcp_params=("profile", "port", "target_id", "interactive_only", "include_offscreen", "include_elements", "max_elements", "since", "region", "selector", "ref", "on_pause", "dialog_policy"),
        mcp_default_overrides=(("on_pause", "wait"),),
    ),
    CommandSpec(
        service_method="read",
        cli_path=("read",),
        mcp_name="browser_read",
        description="Read clean visible text from a CSS viewport region or page without screenshots or Runtime.enable.",
        cli_help="Read clean visible text from a CSS viewport region or page without screenshots or Runtime.enable",
        supports_dialog_policy=True,
        agent_control_command="read",
        cli_include_cdp=True,
        cli_include_pause=True,
        cli_args=(
            CliArgSpec(("--region",), param="region", default=None, has_default=True, help="Optional CSS viewport region 'x,y,width,height'"),
            CliArgSpec(("--full-page",), param="full_page", action="store_true", coerce=bool, help="Include offscreen text across the full document"),
            CliArgSpec(("--max-chars",), param="max_chars", arg_type=int, default=4000, has_default=True, coerce=int, help="Maximum characters to return (1-50000)"),
            CliArgSpec(("--decode-pua",), param="decode_pua", action="store_true", coerce=bool, help="Locally decode WebFont PUA glyphs with 0 Vision LLM tokens"),
            _TAB_ARG,
        ),
        mcp_params=("region", "full_page", "max_chars", "decode_pua", "target_id", "on_pause", "dialog_policy", "profile", "port"),
        mcp_default_overrides=(("on_pause", "wait"),),
    ),
    CommandSpec(
        service_method="screenshot",
        cli_path=("screenshot",),
        mcp_name="browser_screenshot",
        description="Capture viewport, clipped region, or full-page screenshot.",
        cli_help="Capture viewport, clipped, or full-page screenshot",
        supports_dialog_policy=True,
        agent_control_command="screenshot",
        cli_include_cdp=True,
        cli_include_pause=True,
        cli_args=(
            CliArgSpec(("--clip",), param="clip", default=None, has_default=True, help="Viewport crop 'x,y,w,h'"),
            CliArgSpec(
                ("--document-coords",),
                param="document_coords",
                action="store_true",
                coerce=bool,
                help="Treat clip x,y as document coords",
            ),
            CliArgSpec(("--full-page",), param="full_page", action="store_true", help="Capture full scrollable page"),
            CliArgSpec(("--format",), param="image_format", dest="image_format", choices=("png", "jpeg"), default="png", has_default=True),
            CliArgSpec(("--quality",), param="quality", arg_type=int, default=None, has_default=True, help="JPEG quality 1-100"),
            CliArgSpec(("--scale",), param="scale", arg_type=float, default=1.0, has_default=True, help="Output scale factor (0, 4.0]"),
            CliArgSpec(("--out",), param="out_path", dest="out_path", default=None, has_default=True, help="Explicit output image path"),
            _TAB_ARG,
        ),
        mcp_params=("profile", "port", "target_id", "clip", "document_coords", "full_page", "image_format", "quality", "scale", "out_path", "on_pause", "dialog_policy"),
        mcp_default_overrides=(("on_pause", "wait"),),
        mcp_extra_params=(("include_image", "bool", True),),
    ),
    CommandSpec(
        service_method="click",
        cli_path=("click",),
        mcp_name="browser_click",
        description="Execute a human-paced coordinate or @eN ref click.",
        cli_help="Human-paced coordinate or @eN ref click",
        supports_dialog_policy=True,
        agent_control_command="click",
        cli_include_cdp=True,
        cli_include_fast=True,
        cli_include_pause=True,
        cli_args=(
            CliArgSpec(("--ref",), param="ref", default=None, has_default=True, help="Element ref from latest `snapshot` (e.g. @e1)"),
            CliArgSpec(("--x",), param="x", arg_type=float, default=None, has_default=True, help="Target center X in CSS pixels"),
            CliArgSpec(("--y",), param="y", arg_type=float, default=None, has_default=True, help="Target center Y in CSS pixels"),
            CliArgSpec(("--width",), param="width", arg_type=float, default=0.0, has_default=True, help="Optional target box width for jitter"),
            CliArgSpec(("--height",), param="height", arg_type=float, default=0.0, has_default=True, help="Optional target box height for jitter"),
            CliArgSpec(("--button",), param="button", choices=("left", "right", "middle"), default="left", has_default=True),
            CliArgSpec(("--count",), param="click_count", arg_type=int, default=1, has_default=True, help="Click count (1-3)"),
            CliArgSpec(("--hold-ms",), param="hold_ms", arg_type=int, default=0, has_default=True, help="Press-and-hold duration ms (0-15000)"),
            CliArgSpec(("--no-jitter",), param="jitter", action="store_true", negate=True, help="Exact coords without jitter"),
            CliArgSpec(("--force",), param="force", action="store_true", help="Bypass disabled/occlusion guards"),
            CliArgSpec(("--pace",), param="pace", choices=("auto", "brisk", "stealth", "none"), default="auto", has_default=True),
            _WITH_DIFF_ARG,
            _TAB_ARG,
        ),
        mcp_params=("x", "y", "ref", "width", "height", "button", "click_count", "hold_ms", "jitter", "force", "pace", "with_diff", "target_id", "on_pause", "dialog_policy", "profile", "port"),
        mcp_default_overrides=(("on_pause", "wait"),),
    ),
    CommandSpec(
        service_method="drag",
        cli_path=("drag",),
        mcp_name="browser_drag",
        description="Execute a human-paced drag (sliders, drag-and-drop) from @eN/(x,y) to @eN, (to_x,to_y), or (dx,dy).",
        cli_help="Human-paced drag (sliders or drag-and-drop) with Bezier ease-in/out",
        supports_dialog_policy=True,
        agent_control_command="drag",
        cli_include_cdp=True,
        cli_include_fast=True,
        cli_include_pause=True,
        cli_args=(
            CliArgSpec(("--ref", "--from-ref"), param="ref", dest="ref", default=None, has_default=True, help="Source @eN ref"),
            CliArgSpec(("--x", "--from-x"), param="x", dest="x", arg_type=float, default=None, has_default=True, help="Source X (CSS px)"),
            CliArgSpec(("--y", "--from-y"), param="y", dest="y", arg_type=float, default=None, has_default=True, help="Source Y (CSS px)"),
            CliArgSpec(("--to-ref",), param="to_ref", default=None, has_default=True, help="Target @eN ref"),
            CliArgSpec(("--to-pos",), param="to_pos", choices=("center", "left", "right", "top", "bottom"), default="center", has_default=True, help="Anchor inside --to-ref (center|left|right|top|bottom)"),
            CliArgSpec(("--to-x",), param="to_x", arg_type=float, default=None, has_default=True, help="Target X (CSS px)"),
            CliArgSpec(("--to-y",), param="to_y", arg_type=float, default=None, has_default=True, help="Target Y (CSS px)"),
            CliArgSpec(("--dx",), param="dx", arg_type=float, default=None, has_default=True, help="Horizontal offset (CSS px)"),
            CliArgSpec(("--dy",), param="dy", arg_type=float, default=None, has_default=True, help="Vertical offset (CSS px)"),
            CliArgSpec(("--width",), param="width", arg_type=float, default=0.0, has_default=True, help="Source box width"),
            CliArgSpec(("--height",), param="height", arg_type=float, default=0.0, has_default=True, help="Source box height"),
            CliArgSpec(("--button",), param="button", choices=("left", "right", "middle"), default="left", has_default=True),
            CliArgSpec(("--steps",), param="steps", arg_type=int, default=None, has_default=True, help="Drag frame count (2-120)"),
            CliArgSpec(("--duration-ms",), param="duration_ms", arg_type=int, default=None, has_default=True, help="Drag duration ms (50-15000)"),
            CliArgSpec(("--hold-before-ms",), param="hold_before_ms", arg_type=int, default=0, has_default=True, help="Hold after press before moving (0-5000)"),
            CliArgSpec(("--settle-ms",), param="settle_ms", arg_type=int, default=0, has_default=True, help="Hover-settle before release (0-5000)"),
            CliArgSpec(("--mode",), param="mode", choices=("auto", "mouse", "html5"), default="auto", has_default=True, help="Drag engine (auto|mouse|html5)"),
            CliArgSpec(("--cancel-on-fail",), param="cancel_on_fail", action="store_true", help="Send Esc cleanup if DOM unchanged"),
            CliArgSpec(("--no-jitter",), param="jitter", action="store_true", negate=True, help="Exact endpoints without jitter"),
            CliArgSpec(("--no-overshoot",), param="overshoot", action="store_true", negate=True, help="Disable end overshoot"),
            CliArgSpec(("--force",), param="force", action="store_true", help="Bypass disabled/occlusion guards"),
            CliArgSpec(("--pace",), param="pace", choices=("auto", "brisk", "stealth", "none"), default="auto", has_default=True),
            _WITH_DIFF_ARG,
            _TAB_ARG,
        ),
        mcp_params=("ref", "x", "y", "to_ref", "to_pos", "to_x", "to_y", "dx", "dy", "button", "duration_ms", "hold_before_ms", "settle_ms", "mode", "cancel_on_fail", "jitter", "overshoot", "force", "pace", "with_diff", "target_id", "on_pause", "dialog_policy", "profile", "port"),
        mcp_default_overrides=(("on_pause", "wait"),),
    ),
    CommandSpec(
        service_method="hover",
        cli_path=("hover",),
        mcp_name="browser_hover",
        description="Move mouse cursor humanly onto @eN or (x, y) without clicking to reveal hover menus or tooltips.",
        cli_help="Human-paced hover onto @eN or (x, y) without clicking",
        supports_dialog_policy=True,
        agent_control_command="hover",
        cli_include_cdp=True,
        cli_include_fast=True,
        cli_include_pause=True,
        cli_args=(
            CliArgSpec(("--ref",), param="ref", default=None, has_default=True, help="Element ref from latest `snapshot` (e.g. @e1)"),
            CliArgSpec(("--x",), param="x", arg_type=float, default=None, has_default=True, help="Target center X in CSS pixels"),
            CliArgSpec(("--y",), param="y", arg_type=float, default=None, has_default=True, help="Target center Y in CSS pixels"),
            CliArgSpec(("--width",), param="width", arg_type=float, default=0.0, has_default=True),
            CliArgSpec(("--height",), param="height", arg_type=float, default=0.0, has_default=True),
            CliArgSpec(("--dwell-ms",), param="dwell_ms", arg_type=int, default=0, has_default=True, help="Optional dwell duration in ms after hover (0-3000)"),
            CliArgSpec(("--pace",), param="pace", choices=("auto", "brisk", "stealth", "none"), default="auto", has_default=True),
            _TAB_ARG,
        ),
        mcp_params=("x", "y", "ref", "width", "height", "dwell_ms", "pace", "target_id", "on_pause", "dialog_policy", "profile", "port"),
        mcp_default_overrides=(("on_pause", "wait"),),
    ),
    CommandSpec(
        service_method="type_text",
        cli_path=("type",),
        mcp_name="browser_type",
        description="Execute human-paced mixed ASCII/CJK text input (optional @eN focus).",
        cli_help="Human-paced mixed ASCII/CJK text input",
        supports_dialog_policy=True,
        agent_control_command="type",
        cli_include_cdp=True,
        cli_include_fast=True,
        cli_include_pause=True,
        cli_args=(
            CliArgSpec(("--text",), param=None, default=None, has_default=True, help="Text to type"),
            CliArgSpec(("--text-file",), param=None, default=None, has_default=True, help="Read UTF-8 text from file path"),
            CliArgSpec(("--stdin",), param=None, action="store_true", help="Read UTF-8 text from standard input"),
            CliArgSpec(("--ref",), param="ref", default=None, has_default=True, help="Optional @eN element ref to click-to-focus before typing"),
            CliArgSpec(("--x",), param="x", arg_type=float, default=None, has_default=True, help="Optional click-to-focus X"),
            CliArgSpec(("--y",), param="y", arg_type=float, default=None, has_default=True, help="Optional click-to-focus Y"),
            CliArgSpec(("--width",), param="width", arg_type=float, default=0.0, has_default=True),
            CliArgSpec(("--height",), param="height", arg_type=float, default=0.0, has_default=True),
            CliArgSpec(("--clear",), param="clear_first", action="store_true", help="Select-all and clear before typing"),
            CliArgSpec(("--newline",), param="newline_mode", choices=("shift-enter", "enter"), default="shift-enter", has_default=True),
            CliArgSpec(("--force",), param="force", action="store_true", help="Bypass pre-type disabled element guard"),
            CliArgSpec(("--pace",), param="pace", choices=("auto", "brisk", "stealth", "none"), default="auto", has_default=True),
            _WITH_DIFF_ARG,
            _TAB_ARG,
        ),
        mcp_params=("text", "x", "y", "ref", "width", "height", "clear_first", "newline_mode", "force", "pace", "with_diff", "target_id", "on_pause", "dialog_policy", "profile", "port"),
        mcp_default_overrides=(("on_pause", "wait"),),
    ),
    CommandSpec(
        service_method="press_key",
        cli_path=("key",),
        mcp_name="browser_key",
        description="Press a native keyboard key or modifier shortcut.",
        cli_help="Dispatch a native key or shortcut",
        supports_dialog_policy=True,
        agent_control_command="key",
        cli_include_cdp=True,
        cli_include_fast=True,
        cli_include_pause=True,
        cli_args=(
            CliArgSpec(("--key",), param="key", required=True, help="Key name (e.g. Enter, Tab, Escape, a)"),
            CliArgSpec(("--modifiers",), param="modifiers", default=None, has_default=True, help="Comma-separated modifiers (ctrl,shift,alt,meta)"),
            CliArgSpec(("--pace",), param="pace", choices=("auto", "brisk", "stealth", "none"), default="auto", has_default=True),
            _WITH_DIFF_ARG,
            _TAB_ARG,
        ),
        mcp_params=("key", "modifiers", "pace", "with_diff", "target_id", "on_pause", "dialog_policy", "profile", "port"),
        mcp_default_overrides=(("on_pause", "wait"),),
        mcp_type_overrides=(("modifiers", "str_or_none"),),
    ),
    CommandSpec(
        service_method="scroll",
        cli_path=("scroll",),
        mcp_name="browser_scroll",
        description="Execute human-paced sinusoidal wheel scroll (optional @eN container).",
        cli_help="Human-paced sinusoidal wheel scroll",
        supports_dialog_policy=True,
        agent_control_command="scroll",
        cli_include_cdp=True,
        cli_include_fast=True,
        cli_include_pause=True,
        cli_args=(
            CliArgSpec(("--dy",), param="delta_y", arg_type=float, required=True, help="Total vertical scroll deltaY"),
            CliArgSpec(("--ref",), param="ref", default=None, has_default=True, help="Optional @eN scroll container ref"),
            CliArgSpec(("--x",), param="x", arg_type=float, default=None, has_default=True, help="Optional scroll container X"),
            CliArgSpec(("--y",), param="y", arg_type=float, default=None, has_default=True, help="Optional scroll container Y"),
            CliArgSpec(("--width",), param="width", arg_type=float, default=0.0, has_default=True),
            CliArgSpec(("--height",), param="height", arg_type=float, default=0.0, has_default=True),
            CliArgSpec(("--steps",), param="steps", arg_type=int, default=None, has_default=True, help="Wheel step chunks (default: 3-5)"),
            CliArgSpec(("--pace",), param="pace", choices=("auto", "brisk", "stealth", "none"), default="auto", has_default=True),
            _WITH_DIFF_ARG,
            _TAB_ARG,
        ),
        mcp_params=("delta_y", "x", "y", "ref", "width", "height", "steps", "pace", "with_diff", "target_id", "on_pause", "dialog_policy", "profile", "port"),
        mcp_default_overrides=(("on_pause", "wait"),),
    ),
    CommandSpec(
        service_method="batch",
        cli_path=("batch",),
        mcp_name="browser_batch",
        description="Execute multiple validated steps over one CDP session with pause-wait support.",
        cli_help="Execute multiple validated actions in one process/session",
        supports_dialog_policy=True,
        agent_control_command="batch",
        cli_include_cdp=True,
        cli_include_fast=True,
        cli_include_pause=True,
        cli_args=(
            CliArgSpec(("--steps",), param=None, default=None, has_default=True, help="JSON array (or {'steps':[...]}) of batch steps"),
            CliArgSpec(("--steps-file",), param=None, default=None, has_default=True, help="Read UTF-8 batch JSON from file"),
            CliArgSpec(("--stdin",), param=None, action="store_true", help="Read UTF-8 batch JSON from standard input"),
            CliArgSpec(("--continue-on-error",), param="stop_on_error", action="store_true", negate=True, help="Continue remaining steps if one step fails"),
            _WITH_DIFF_ARG,
            _TAB_ARG,
        ),
        mcp_params=("steps", "stop_on_error", "with_diff", "target_id", "on_pause", "dialog_policy", "profile", "port"),
        mcp_default_overrides=(("on_pause", "wait"),),
        mcp_type_overrides=(("steps", "list_dict"),),
    ),
    CommandSpec(
        service_method="wait",
        cli_path=("wait",),
        mcp_name="browser_wait",
        description="Apply natural reading delay, pacing cooldown, or reset pacing counters.",
        cli_help="Natural reading pause, explicit wait, pacing cooldown, or pacing reset",
        cli_include_fast=True,
        cli_args=(
            CliArgSpec(("--seconds",), param="seconds", arg_type=float, default=None, has_default=True),
            CliArgSpec(("--reading-chars",), param="reading_chars", arg_type=int, default=None, has_default=True),
            CliArgSpec(("--cooldown",), param="cooldown", action="store_true"),
            CliArgSpec(("--reset-pacing",), param="reset_pacing", action="store_true", help="Reset consecutive action & cooldown counters for a fresh task"),
            CliArgSpec(("--dry-run",), param="dry_run", action="store_true"),
        ),
        mcp_params=("seconds", "reading_chars", "cooldown", "reset_pacing", "dry_run", "profile"),
    ),
    CommandSpec(
        service_method="pause",
        cli_path=("pause",),
        mcp_name="browser_pause",
        description="Pause Agent control gate for manual user takeover.",
        cli_help="Pause Agent control gate for manual user takeover",
        cli_args=(CliArgSpec(("--reason",), param="reason", default="user_takeover", has_default=True, help="Optional pause reason"),),
        mcp_params=("profile", "reason"),
    ),
    CommandSpec(
        service_method="resume",
        cli_path=("resume",),
        mcp_name="browser_resume",
        description="Hand control back to Agent and wake waiting commands.",
        cli_help="Hand control back to Agent and wake waiting commands",
        mcp_params=("profile",),
    ),
    CommandSpec(
        service_method="abort",
        cli_path=("abort",),
        mcp_name="browser_abort",
        description="Abort Agent execution on this profile.",
        cli_help="Abort Agent execution on this profile",
        cli_args=(CliArgSpec(("--reason",), param="reason", default="user_aborted", has_default=True, help="Optional abort reason"),),
        mcp_params=("profile", "reason"),
    ),
    CommandSpec(
        service_method="await_resume",
        cli_path=("await-resume",),
        mcp_name="browser_await_resume",
        description="Wait quietly (zero LLM tokens) until user resumes or aborts; loops cleanly on still_paused.",
        cli_help="Wait quietly (zero LLM tokens) until user resumes or aborts",
        cli_include_cdp=True,
        cli_args=(CliArgSpec(("--timeout",), param="timeout", arg_type=float, default=None, has_default=True, help="Per-segment wait timeout in seconds (default 45; env OONE_BROWSER_PAUSE_WAIT_TIMEOUT)"),),
        mcp_params=("profile", "port", "timeout"),
    ),
)

COMMAND_SPECS: tuple[CommandSpec, ...] = _CORE_COMMAND_SPECS + build_extra_command_specs(
    CliArgSpec, CommandSpec, _TAB_ARG
)

COMMAND_BY_METHOD: dict[str, CommandSpec] = {spec.service_method: spec for spec in COMMAND_SPECS}
COMMAND_BY_CLI_PATH: dict[tuple[str, ...], CommandSpec] = {spec.cli_path: spec for spec in COMMAND_SPECS}
COMMAND_BY_MCP_NAME: dict[str, CommandSpec] = {spec.mcp_name: spec for spec in COMMAND_SPECS}

DAEMON_DISPATCHABLE_METHODS: frozenset[str] = frozenset(
    spec.service_method for spec in COMMAND_SPECS if spec.daemon_dispatchable
)
IDEMPOTENT_DAEMON_METHODS: frozenset[str] = frozenset(
    spec.service_method for spec in COMMAND_SPECS if spec.idempotent
)
DIALOG_POLICY_METHODS: frozenset[str] = frozenset(
    spec.service_method for spec in COMMAND_SPECS if spec.supports_dialog_policy
)
AGENT_CONTROL_COMMANDS: frozenset[str] = frozenset(
    spec.agent_control_command for spec in COMMAND_SPECS if spec.agent_control_command is not None
)
MCP_TOOL_CATALOG: tuple[dict[str, str], ...] = tuple(
    {"name": spec.mcp_name, "description": spec.description} for spec in COMMAND_SPECS
)


def extract_cli_dispatch_params(
    spec: CommandSpec,
    args: argparse.Namespace,
    *,
    fast_flag: bool | None,
    on_pause: str,
    pause_wait_timeout: float,
) -> dict[str, Any]:
    """Build standard BrowserService kwargs from parsed CLI Namespace according to `spec`."""
    params: dict[str, Any] = {}
    if spec.cli_include_profile:
        params["profile"] = args.profile
    if spec.cli_include_cdp:
        params["cdp_http"] = args.cdp_http
        params["port"] = args.port
    if spec.cli_include_fast:
        params["fast"] = fast_flag
    if spec.cli_include_pause:
        params["on_pause"] = on_pause
        params["pause_wait_timeout"] = pause_wait_timeout

    for arg_spec in spec.cli_args:
        if arg_spec.param is None:
            continue
        raw_val = getattr(args, arg_spec.attr_name)
        if arg_spec.negate:
            params[arg_spec.param] = not bool(raw_val)
        elif arg_spec.coerce is not None:
            params[arg_spec.param] = arg_spec.coerce(raw_val)
        else:
            params[arg_spec.param] = raw_val
    return params


__all__ = [
    "AGENT_CONTROL_COMMANDS",
    "COMMAND_BY_CLI_PATH",
    "COMMAND_BY_MCP_NAME",
    "COMMAND_BY_METHOD",
    "COMMAND_SPECS",
    "CliArgSpec",
    "CommandSpec",
    "DAEMON_DISPATCHABLE_METHODS",
    "DIALOG_POLICY_METHODS",
    "IDEMPOTENT_DAEMON_METHODS",
    "MCP_TOOL_CATALOG",
    "extract_cli_dispatch_params",
]
