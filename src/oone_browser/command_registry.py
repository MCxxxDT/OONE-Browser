"""Single source of truth for all 37 service commands shared across CLI, MCP, Daemon, and BrowserService.

Kept strictly lightweight (stdlib only at import time) so importing `oone_browser` or running
`oone-browser --help` never eagerly loads `httpx`, `websockets`, `mcp`, or `BrowserService`.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from typing import Any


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


COMMAND_SPECS: tuple[CommandSpec, ...] = (
    CommandSpec(
        service_method="start",
        cli_path=("start",),
        mcp_name="browser_start",
        description="Attach to an existing CDP debug port or launch a managed browser.",
        cli_help="Attach existing debug port or launch a managed browser",
        cli_include_cdp=True,
        cli_args=(
            CliArgSpec(("--url",), param="url", default=None, has_default=True, help="Optional URL to open"),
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
        mcp_params=("profile", "url", "port", "attach_only", "managed_only", "wait_timeout", "new_tab", "allow_url_new_tab", "overlay"),
    ),
    CommandSpec(
        service_method="status",
        cli_path=("status",),
        mcp_name="browser_status",
        description="Pure read-only browser connectivity, visibility, page info, tab/window counts, and pacing.",
        cli_help="Inspect browser connection, visibility, page info, and pacing",
        idempotent=True,
        cli_include_cdp=True,
        mcp_params=("profile", "port"),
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
        cli_help="Bind to a specific page target ID",
        cli_include_cdp=True,
        cli_args=(CliArgSpec(("target_id",), param="target_id", help="Target ID from `tabs`"),),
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
            CliArgSpec(("--wait-until",), param="wait_until", choices=("auto", "complete", "interactive", "domcontentloaded", "snapshot-ready"), default="auto", has_default=True, help="Tiered completion target (default auto; allows partial rendered fallback on timeout)"),
        ),
        mcp_params=("url", "profile", "port", "new_tab", "allow_url_new_tab", "wait_seconds", "wait_timeout", "wait_until", "on_pause", "dialog_policy"),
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
                help="Include full verbose JSON elements array in output (omitted by default to save ~90%% tokens)",
            ),
            CliArgSpec(("--max-elements",), param="max_elements", arg_type=int, default=120, has_default=True, coerce=int, help="Maximum elements to return (1-500)"),
            CliArgSpec(
                ("--since",),
                param="since",
                default=None,
                has_default=True,
                help="Incremental delta snapshot relative to a prior snapshot_id (or 'last')",
            ),
        ),
        mcp_params=("profile", "port", "interactive_only", "include_offscreen", "include_elements", "max_elements", "since", "on_pause", "dialog_policy"),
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
        ),
        mcp_params=("region", "full_page", "max_chars", "on_pause", "dialog_policy", "profile", "port"),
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
            CliArgSpec(("--clip",), param="clip", default=None, has_default=True, help="Crop region as 'x,y,width,height' in CSS viewport pixels"),
            CliArgSpec(
                ("--document-coords",),
                param="document_coords",
                action="store_true",
                coerce=bool,
                help="Interpret --clip x,y relative to page top-left instead of current scrolled viewport",
            ),
            CliArgSpec(("--full-page",), param="full_page", action="store_true", help="Capture full scrollable page"),
            CliArgSpec(("--format",), param="image_format", dest="image_format", choices=("png", "jpeg"), default="png", has_default=True),
            CliArgSpec(("--quality",), param="quality", arg_type=int, default=None, has_default=True, help="JPEG quality 1-100"),
            CliArgSpec(("--scale",), param="scale", arg_type=float, default=1.0, has_default=True, help="Output scale factor (0, 4.0]"),
            CliArgSpec(("--out",), param="out_path", dest="out_path", default=None, has_default=True, help="Explicit output image path"),
        ),
        mcp_params=("profile", "port", "clip", "document_coords", "full_page", "image_format", "quality", "scale", "on_pause", "dialog_policy"),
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
            CliArgSpec(("--no-jitter",), param="jitter", action="store_true", negate=True, help="Click exact (x, y) without box jitter"),
            CliArgSpec(("--force",), param="force", action="store_true", help="Bypass pre-click disabled and hit-test occlusion guards"),
            CliArgSpec(("--pace",), param="pace", choices=("auto", "brisk", "stealth", "none"), default="auto", has_default=True),
        ),
        mcp_params=("x", "y", "ref", "width", "height", "button", "click_count", "jitter", "force", "pace", "on_pause", "dialog_policy", "profile", "port"),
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
        ),
        mcp_params=("text", "x", "y", "ref", "width", "height", "clear_first", "newline_mode", "force", "pace", "on_pause", "dialog_policy", "profile", "port"),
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
        ),
        mcp_params=("key", "modifiers", "pace", "on_pause", "dialog_policy", "profile", "port"),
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
            CliArgSpec(("--steps",), param="steps", arg_type=int, default=None, has_default=True),
            CliArgSpec(("--pace",), param="pace", choices=("auto", "brisk", "stealth", "none"), default="auto", has_default=True),
        ),
        mcp_params=("delta_y", "x", "y", "ref", "width", "height", "steps", "pace", "on_pause", "dialog_policy", "profile", "port"),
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
        ),
        mcp_params=("steps", "stop_on_error", "on_pause", "dialog_policy", "profile", "port"),
        mcp_default_overrides=(("on_pause", "wait"),),
        mcp_type_overrides=(("steps", "list_dict"),),
    ),
    CommandSpec(
        service_method="wait",
        cli_path=("wait",),
        mcp_name="browser_wait",
        description="Apply natural reading delay or pacing cooldown.",
        cli_help="Natural reading pause, explicit wait, or pacing cooldown",
        cli_include_fast=True,
        cli_args=(
            CliArgSpec(("--seconds",), param="seconds", arg_type=float, default=None, has_default=True),
            CliArgSpec(("--reading-chars",), param="reading_chars", arg_type=int, default=None, has_default=True),
            CliArgSpec(("--cooldown",), param="cooldown", action="store_true"),
            CliArgSpec(("--dry-run",), param="dry_run", action="store_true"),
        ),
        mcp_params=("seconds", "reading_chars", "cooldown", "dry_run", "profile"),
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
        description="Wait quietly (zero LLM tokens) until user resumes or aborts.",
        cli_help="Wait quietly (zero LLM tokens) until user resumes or aborts",
        cli_include_cdp=True,
        cli_args=(CliArgSpec(("--timeout",), param="timeout", arg_type=float, default=600.0, has_default=True, coerce=float, help="Max wait timeout in seconds"),),
        mcp_params=("profile", "port", "timeout"),
    ),
    CommandSpec(
        service_method="overlay_start",
        cli_path=("overlay", "start"),
        mcp_name="browser_overlay_start",
        description="Start OS-native zero-DOM-injection visual overlay (glow border, cursor, takeover pill).",
        cli_include_cdp=True,
        cli_args=(
            CliArgSpec(
                ("--no-click-takeover",),
                param="auto_takeover_on_click",
                action="store_true",
                negate=True,
                help="Disable physical click-on-browser auto-pause (keep bottom control pill active)",
            ),
        ),
        mcp_params=("profile", "port", "auto_takeover_on_click"),
    ),
    CommandSpec(
        service_method="overlay_status",
        cli_path=("overlay", "status"),
        mcp_name="browser_overlay_status",
        description="Inspect native visual overlay status and platform capabilities.",
        idempotent=True,
        mcp_params=("profile",),
    ),
    CommandSpec(
        service_method="overlay_stop",
        cli_path=("overlay", "stop"),
        mcp_name="browser_overlay_stop",
        description="Stop native visual overlay without closing the browser.",
        mcp_params=("profile",),
    ),
    CommandSpec(
        service_method="recipe_save",
        cli_path=("recipe", "save"),
        mcp_name="browser_recipe_save",
        description="Save a validated fixed-workflow Stage 3 recipe with semantic AX anchors.",
        cli_help="Save a validated recipe JSON",
        cli_args=(
            CliArgSpec(("--json",), param=None, dest="recipe_json", default=None, has_default=True, help="Inline recipe JSON string"),
            CliArgSpec(("--file",), param=None, dest="recipe_file", default=None, has_default=True, help="Path to recipe JSON file"),
            CliArgSpec(("--stdin",), param=None, action="store_true", help="Read recipe JSON from stdin"),
        ),
        mcp_params=("recipe", "profile"),
        mcp_type_overrides=(("recipe", "dict_any"),),
    ),
    CommandSpec(
        service_method="recipe_list",
        cli_path=("recipe", "list"),
        mcp_name="browser_recipe_list",
        description="List saved Stage 3 recipes.",
        cli_help="List saved recipes",
        idempotent=True,
        mcp_params=("profile",),
    ),
    CommandSpec(
        service_method="recipe_show",
        cli_path=("recipe", "show"),
        mcp_name="browser_recipe_show",
        description="Inspect a saved Stage 3 recipe definition.",
        cli_help="Inspect a saved recipe",
        idempotent=True,
        cli_args=(CliArgSpec(("name",), param="name", help="Recipe name"),),
        mcp_params=("name", "profile"),
    ),
    CommandSpec(
        service_method="recipe_delete",
        cli_path=("recipe", "delete"),
        mcp_name="browser_recipe_delete",
        description="Delete a saved Stage 3 recipe.",
        cli_help="Delete a saved recipe",
        cli_args=(CliArgSpec(("name",), param="name", help="Recipe name"),),
        mcp_params=("name", "profile"),
    ),
    CommandSpec(
        service_method="recipe_patch_step",
        cli_path=("recipe", "patch"),
        mcp_name="browser_recipe_patch_step",
        description="Self-heal a single broken step in a saved recipe.",
        cli_help="Self-heal a single broken step in a recipe",
        cli_args=(
            CliArgSpec(("name",), param="name", help="Recipe name"),
            CliArgSpec(("--step",), param="step_index", arg_type=int, required=True, coerce=int, help="0-based step index to patch"),
            CliArgSpec(("--anchor-json",), param=None, default=None, has_default=True, help="Updated anchor JSON (role/name/name_contains/nth)"),
            CliArgSpec(("--label",), param="label", default=None, has_default=True, help="Updated step label"),
            CliArgSpec(("--text-template",), param="text_template", default=None, has_default=True, help="Updated text_template"),
            CliArgSpec(("--url-pattern",), param="url_pattern", default=None, has_default=True, help="Updated url_pattern"),
        ),
        mcp_params=("name", "step_index", "anchor", "label", "text_template", "url_pattern", "irreversible", "profile"),
        mcp_type_overrides=(("anchor", "dict_or_none"),),
    ),
    CommandSpec(
        service_method="recipe_run",
        cli_path=("recipe", "run"),
        mcp_name="browser_recipe_run",
        description="Replay a fixed-workflow recipe with 0 LLM tokens, strict preconditions, and safe post-takeover handoff.",
        cli_help="Replay a fixed-workflow recipe with 0 LLM tokens",
        supports_dialog_policy=True,
        cli_include_cdp=True,
        cli_include_fast=True,
        cli_include_pause=True,
        cli_args=(
            CliArgSpec(("name",), param="name", help="Recipe name"),
            CliArgSpec(("--var",), param=None, dest="vars_kv", action="append", default=[], has_default=True, help="Template variable KEY=VALUE (repeatable)"),
            CliArgSpec(("--vars-json",), param=None, default=None, has_default=True, help="JSON object of template variables"),
            CliArgSpec(("--start-step",), param="start_step", arg_type=int, default=0, has_default=True, coerce=int, help="Resume from 0-based step index"),
            CliArgSpec(
                ("--after-takeover",),
                param="after_takeover",
                choices=("handoff", "verify"),
                default="handoff",
                has_default=True,
                coerce=str,
                help="Safe policy after manual takeover resumes: 'handoff' to AI (default, never blindly continues) or 'verify' strict invariance",
            ),
            CliArgSpec(
                ("--allow-irreversible",),
                param="stop_before_irreversible",
                action="store_true",
                negate=True,
                help="Allow executing steps marked irreversible:true without stopping first for confirmation",
            ),
            CliArgSpec(
                ("--confirm-policy",),
                param="confirmation_policy",
                choices=("ask_all", "by_risk", "allow_all"),
                default="by_risk",
                has_default=True,
                coerce=str,
                help="Confirmation policy tier: 'by_risk' (default, stops before high-risk/irreversible), 'ask_all', or 'allow_all'",
            ),
            CliArgSpec(
                ("--skip-gates",),
                param="skip_gates",
                action="store_true",
                coerce=bool,
                help="Explicitly bypass entry URL and precondition anchor gates when resuming a recipe (flagged in output)",
            ),
            CliArgSpec(("--dry-run",), param="dry_run", action="store_true", coerce=bool, help="Validate variables, preconditions, and first anchor with 0 clicks"),
        ),
        mcp_params=(
            "name",
            "variables",
            "start_step",
            "after_takeover",
            "stop_before_irreversible",
            "confirmation_policy",
            "skip_gates",
            "dry_run",
            "on_pause",
            "dialog_policy",
            "profile",
            "port",
        ),
        mcp_default_overrides=(("on_pause", "wait"),),
    ),
    CommandSpec(
        service_method="recipe_record_start",
        cli_path=("recipe", "record-start"),
        mcp_name="browser_recipe_record_start",
        description="Start semantic recipe recording from the active page (zero Runtime.enable, auto-parameterizes inputs).",
        cli_help="Start semantic recipe recording on the active page",
        cli_include_cdp=True,
        cli_args=(
            CliArgSpec(("name",), param="name", help="Draft recipe name"),
            CliArgSpec(("--url-pattern",), param="url_pattern", default=None, has_default=True, help="Optional explicit entry URL pattern"),
            CliArgSpec(("--description",), param="description", default="", has_default=True, help="Optional recipe description"),
        ),
        mcp_params=("name", "url_pattern", "description", "profile", "port"),
    ),
    CommandSpec(
        service_method="recipe_record_status",
        cli_path=("recipe", "record-status"),
        mcp_name="browser_recipe_record_status",
        description="Inspect active semantic recipe recording status and captured step count.",
        cli_help="Check active recipe recording status",
        idempotent=True,
        mcp_params=("profile",),
    ),
    CommandSpec(
        service_method="recipe_record_stop",
        cli_path=("recipe", "record-stop"),
        mcp_name="browser_recipe_record_stop",
        description="Stop semantic recipe recording and validate/save the generated recipe definition.",
        cli_help="Stop recording and save (or discard) the generated recipe",
        cli_args=(
            CliArgSpec(("--no-save",), param="save", action="store_true", negate=True, help="Return draft recipe JSON without persisting to disk"),
            CliArgSpec(("--discard",), param="discard", action="store_true", help="Discard recorded steps without saving"),
        ),
        mcp_params=("save", "discard", "profile"),
    ),
    CommandSpec(
        service_method="upload",
        cli_path=("upload",),
        mcp_name="browser_upload",
        description="Upload local file(s) to a page file input via pure CDP DOM.setFileInputFiles.",
        cli_help="Upload local file(s) to a page <input type='file'> via pure CDP",
        supports_dialog_policy=True,
        agent_control_command="upload",
        cli_include_cdp=True,
        cli_include_pause=True,
        cli_args=(
            CliArgSpec(("--file",), param="files", dest="files", action="append", required=True, help="Local file path to upload (repeatable)"),
            CliArgSpec(("--ref",), param="ref", default=None, has_default=True, help="Optional @eN ref of the file input"),
            CliArgSpec(("--selector",), param="selector", default=None, has_default=True, help="Optional CSS selector (default: input[type='file'])"),
        ),
        mcp_params=("files", "ref", "selector", "on_pause", "dialog_policy", "profile", "port"),
        mcp_default_overrides=(("on_pause", "wait"),),
        mcp_type_overrides=(("files", "list_str"),),
    ),
    CommandSpec(
        service_method="downloads",
        cli_path=("downloads",),
        mcp_name="browser_downloads",
        description="List completed downloads, configure profile download dir, or wait for a download to finish.",
        cli_help="List, configure, or wait for browser downloads in the isolated profile downloads dir",
        cli_include_cdp=True,
        cli_args=(
            CliArgSpec(("--action",), param="action", choices=("list", "wait", "configure"), default="list", has_default=True, help="Download operation: list (default), wait, or configure"),
            CliArgSpec(("--timeout",), param="timeout", arg_type=float, default=30.0, has_default=True, help="Wait timeout in seconds when --action wait"),
        ),
        mcp_params=("action", "timeout", "profile", "port"),
    ),
    CommandSpec(
        service_method="state_export",
        cli_path=("state", "export"),
        mcp_name="browser_state_export",
        description="Export browser cookies and Web Storage to a 0600 JSON file (returns redacted summary only).",
        cli_help="Export cookies & Web Storage to a 0600 JSON file (zero stdout secret echo)",
        cli_include_cdp=True,
        cli_args=(
            CliArgSpec(("--out",), param="out_path", dest="out_path", required=True, help="Output JSON file path (saved with 0600 permissions on POSIX)"),
            CliArgSpec(("--no-cookies",), param="include_cookies", action="store_true", negate=True, help="Skip exporting cookies"),
            CliArgSpec(("--no-storage",), param="include_storage", action="store_true", negate=True, help="Skip exporting localStorage/sessionStorage"),
            CliArgSpec(("--url",), param="urls", dest="urls", action="append", default=None, has_default=True, help="Optional cookie URL filter (repeatable)"),
        ),
        mcp_params=("out_path", "include_cookies", "include_storage", "urls", "profile", "port"),
        mcp_type_overrides=(("urls", "list_str_or_none"),),
    ),
    CommandSpec(
        service_method="state_import",
        cli_path=("state", "import"),
        mcp_name="browser_state_import",
        description="Import browser cookies and Web Storage from a local JSON file (zero secret echo).",
        cli_help="Import cookies & Web Storage from a JSON file",
        cli_include_cdp=True,
        cli_args=(
            CliArgSpec(("--file",), param="file_path", dest="file_path", required=True, help="Path to exported state JSON file"),
            CliArgSpec(("--no-cookies",), param="include_cookies", action="store_true", negate=True, help="Skip importing cookies"),
            CliArgSpec(("--no-storage",), param="include_storage", action="store_true", negate=True, help="Skip importing localStorage/sessionStorage"),
        ),
        mcp_params=("file_path", "include_cookies", "include_storage", "profile", "port"),
    ),
    CommandSpec(
        service_method="logs",
        cli_path=("logs",),
        mcp_name="browser_logs",
        description="Read redacted network events, failed requests, resource timings, and visible alert banners (zero Runtime.enable).",
        cli_help="Collect redacted network/resource diagnostics and visible alert banners without Runtime.enable",
        idempotent=True,
        cli_include_cdp=True,
        cli_args=(
            CliArgSpec(("--listen-seconds",), param="listen_seconds", arg_type=float, default=0.0, has_default=True, help="Optional seconds to listen for live Network events (0-60)"),
            CliArgSpec(("--url-contains",), param="url_contains", default="", has_default=True, help="Optional URL substring filter"),
            CliArgSpec(("--status-min",), param="status_min", arg_type=int, default=0, has_default=True, help="Only include responses with HTTP status >= N (e.g. 400)"),
            CliArgSpec(("--limit",), param="limit", arg_type=int, default=50, has_default=True, help="Max entries per category (1-500)"),
            CliArgSpec(("--no-resources",), param="include_resources", action="store_true", negate=True, help="Skip isolated-world performance resource timings & alerts"),
        ),
        mcp_params=("listen_seconds", "url_contains", "status_min", "limit", "include_resources", "profile", "port"),
    ),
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
