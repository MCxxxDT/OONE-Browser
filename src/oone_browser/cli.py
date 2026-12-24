"""Thin JSON-first CLI wrapper over BrowserService."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Sequence
from contextlib import suppress
import json
from pathlib import Path
import sys
from typing import TYPE_CHECKING, Any

from . import __version__
from .errors import EXIT_CODE_BY_ERROR, ErrorCode, InvalidArgsError, OoneBrowserError
from .paths import BrowserPaths

if TYPE_CHECKING:
    from .models import CommandResponse
    from .service import BrowserService

# Only pure read-only metadata queries are safe to re-run locally if a daemon reply times out mid-flight.
_IDEMPOTENT_DAEMON_METHODS: frozenset[str] = frozenset(
    {
        "status",
        "tabs",
        "overlay_status",
        "recipe_list",
        "recipe_show",
    }
)


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            with suppress(Exception):
                reconf(encoding="utf-8", errors="replace")


class _JsonArgumentParser(argparse.ArgumentParser):
    """ArgumentParser raising InvalidArgsError instead of printing raw usage text to stderr."""

    def error(self, message: str) -> None:  # type: ignore[override]
        if "--ref" in message and "expected one argument" in message:
            message = (
                f"{message}. Hint: In PowerShell, bare `@e1` is expanded as a splat variable; "
                "pass `--ref e1` (without `@`) or single-quoted `--ref '@e1'`."
            )
        raise InvalidArgsError(message)


def _add_global_args(parser: argparse.ArgumentParser, *, suppress_defaults: bool = False) -> None:
    d_none = argparse.SUPPRESS if suppress_defaults else None
    d_prof = argparse.SUPPRESS if suppress_defaults else "default"
    d_false = argparse.SUPPRESS if suppress_defaults else False
    d_pause = argparse.SUPPRESS if suppress_defaults else "wait"
    d_pwait = argparse.SUPPRESS if suppress_defaults else 600.0
    parser.add_argument("--profile", default=d_prof, help="Logical profile name (default: default)")
    parser.add_argument("--port", type=int, default=d_none, help="Explicit local CDP port (e.g. 9222)")
    parser.add_argument("--cdp-http", default=d_none, help="Explicit local CDP HTTP endpoint")
    parser.add_argument("--data-dir", default=d_none, help="Override runtime data root directory")
    parser.add_argument("--fast", action="store_true", default=d_false, help="Skip natural physical delays")
    parser.add_argument("--no-daemon", action="store_true", default=d_false, help="Bypass running profile daemon")
    parser.add_argument(
        "--on-pause",
        choices=["wait", "fail"],
        default=d_pause,
        help="Wait quietly until user resumes (default: wait) or fail immediately with exit 13",
    )
    parser.add_argument(
        "--pause-wait-timeout",
        type=float,
        default=d_pwait,
        help="Max seconds to wait for user resume when --on-pause wait is active",
    )
    parser.add_argument(
        "--dialog-policy",
        choices=["dismiss", "accept", "manual"],
        default=d_none,
        help="How to handle JS alert/confirm/prompt dialogs (default: dismiss; 'manual' fast-fails with JS_DIALOG_OPEN)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = _JsonArgumentParser(
        prog="oone-browser",
        description="General-purpose human-paced raw CDP browser CLI for multimodal Coding Agents.",
    )
    parser.add_argument("--version", action="version", version=f"oone-browser {__version__}")
    _add_global_args(parser, suppress_defaults=False)

    sub_common = argparse.ArgumentParser(add_help=False)
    _add_global_args(sub_common, suppress_defaults=True)

    sub = parser.add_subparsers(dest="command", required=True)

    p_start = sub.add_parser("start", parents=[sub_common], help="Attach existing debug port or launch a managed browser")
    p_start.add_argument("--url", default=None, help="Optional URL to open")
    p_start.add_argument("--attach", action="store_true", help="Only attach to an already-running CDP port")
    p_start.add_argument("--managed", action="store_true", help="Always use an isolated managed browser")
    p_start.add_argument("--browser-exe", default=None, help="Explicit path to Chromium/Chrome/Edge binary")
    p_start.add_argument("--wait-timeout", type=float, default=10.0, help="Launch readiness timeout in seconds")
    p_start.add_argument("--new-tab", action="store_true", help="Open a dedicated background tab (guarded)")
    p_start.add_argument(
        "--allow-url-new-tab",
        action="store_true",
        help="Explicitly allow programmatic URL new-tab creation when an active page already exists",
    )
    p_start.add_argument(
        "--overlay",
        dest="overlay",
        action="store_true",
        default=None,
        help="Explicitly enable OS-native zero-DOM-injection visual overlay",
    )
    p_start.add_argument(
        "--no-overlay",
        dest="overlay",
        action="store_false",
        help="Disable OS-native visual overlay on start",
    )

    sub.add_parser("status", parents=[sub_common], help="Inspect browser connection, visibility, page info, and pacing")
    sub.add_parser("show", parents=[sub_common], help="Bring browser window & bound tab to foreground for user handoff")

    p_stop = sub.add_parser("stop", parents=[sub_common], help="Close managed browser or detach from external browser")
    p_stop.add_argument("--force", action="store_true", help="Force terminate managed browser processes")
    p_stop.add_argument(
        "--include-external",
        action="store_true",
        help="Explicitly allow closing an externally launched browser",
    )

    sub.add_parser("tabs", parents=[sub_common], help="List open page targets")

    p_tab = sub.add_parser("tab", parents=[sub_common], help="Bind to a specific page target ID")
    p_tab.add_argument("target_id", help="Target ID from `tabs`")

    p_nav = sub.add_parser("navigate", parents=[sub_common], help="Navigate bound tab or a guarded new tab to URL")
    p_nav.add_argument("url", help="Destination URL")
    p_nav.add_argument("--new-tab", action="store_true", help="Open URL in a new background tab (guarded)")
    p_nav.add_argument(
        "--allow-url-new-tab",
        action="store_true",
        help="Explicitly allow programmatic URL new-tab creation when an active page already exists",
    )
    p_nav.add_argument("--wait-seconds", type=float, default=0.0, help="Optional post-navigation wait")

    p_snap = sub.add_parser(
        "snapshot",
        parents=[sub_common],
        help="Capture compact zero-Runtime.enable AX tree snapshot with @eN refs & CSS bounds",
    )
    p_snap.add_argument("--all", dest="include_all", action="store_true", help="Include non-interactive structural nodes")
    p_snap.add_argument("--include-offscreen", action="store_true", help="Include elements outside current viewport")
    p_snap.add_argument(
        "--include-elements",
        action="store_true",
        help="Include full verbose JSON elements array in output (omitted by default to save ~90% tokens)",
    )
    p_snap.add_argument("--max-elements", type=int, default=120, help="Maximum elements to return (1-500)")

    p_read = sub.add_parser(
        "read",
        parents=[sub_common],
        help="Read clean visible text from a CSS viewport region or page without screenshots or Runtime.enable",
    )
    p_read.add_argument("--region", default=None, help="Optional CSS viewport region 'x,y,width,height'")
    p_read.add_argument("--full-page", action="store_true", help="Include offscreen text across the full document")
    p_read.add_argument("--max-chars", type=int, default=4000, help="Maximum characters to return (1-50000)")

    p_shot = sub.add_parser("screenshot", parents=[sub_common], help="Capture viewport, clipped, or full-page screenshot")
    p_shot.add_argument("--clip", default=None, help="Crop region as 'x,y,width,height' in CSS viewport pixels")
    p_shot.add_argument(
        "--document-coords",
        action="store_true",
        help="Interpret --clip x,y relative to page top-left instead of current scrolled viewport",
    )
    p_shot.add_argument("--full-page", action="store_true", help="Capture full scrollable page")
    p_shot.add_argument("--format", dest="image_format", choices=["png", "jpeg"], default="png")
    p_shot.add_argument("--quality", type=int, default=None, help="JPEG quality 1-100")
    p_shot.add_argument("--scale", type=float, default=1.0, help="Output scale factor (0, 4.0]")
    p_shot.add_argument("--out", dest="out_path", default=None, help="Explicit output image path")

    p_click = sub.add_parser("click", parents=[sub_common], help="Human-paced coordinate or @eN ref click")
    p_click.add_argument("--ref", default=None, help="Element ref from latest `snapshot` (e.g. @e1)")
    p_click.add_argument("--x", type=float, default=None, help="Target center X in CSS pixels")
    p_click.add_argument("--y", type=float, default=None, help="Target center Y in CSS pixels")
    p_click.add_argument("--width", type=float, default=0.0, help="Optional target box width for jitter")
    p_click.add_argument("--height", type=float, default=0.0, help="Optional target box height for jitter")
    p_click.add_argument("--button", choices=["left", "right", "middle"], default="left")
    p_click.add_argument("--count", type=int, default=1, help="Click count (1-3)")
    p_click.add_argument("--no-jitter", action="store_true", help="Click exact (x, y) without box jitter")
    p_click.add_argument("--pace", choices=["auto", "none"], default="auto")

    p_type = sub.add_parser("type", parents=[sub_common], help="Human-paced mixed ASCII/CJK text input")
    p_type.add_argument("--text", default=None, help="Text to type")
    p_type.add_argument("--text-file", default=None, help="Read UTF-8 text from file path")
    p_type.add_argument("--stdin", action="store_true", help="Read UTF-8 text from standard input")
    p_type.add_argument("--ref", default=None, help="Optional @eN element ref to click-to-focus before typing")
    p_type.add_argument("--x", type=float, default=None, help="Optional click-to-focus X")
    p_type.add_argument("--y", type=float, default=None, help="Optional click-to-focus Y")
    p_type.add_argument("--width", type=float, default=0.0)
    p_type.add_argument("--height", type=float, default=0.0)
    p_type.add_argument("--clear", action="store_true", help="Select-all and clear before typing")
    p_type.add_argument("--newline", choices=["shift-enter", "enter"], default="shift-enter")
    p_type.add_argument("--pace", choices=["auto", "none"], default="auto")

    p_key = sub.add_parser("key", parents=[sub_common], help="Dispatch a native key or shortcut")
    p_key.add_argument("--key", required=True, help="Key name (e.g. Enter, Tab, Escape, a)")
    p_key.add_argument("--modifiers", default=None, help="Comma-separated modifiers (ctrl,shift,alt,meta)")
    p_key.add_argument("--pace", choices=["auto", "none"], default="auto")

    p_scroll = sub.add_parser("scroll", parents=[sub_common], help="Human-paced sinusoidal wheel scroll")
    p_scroll.add_argument("--dy", type=float, required=True, help="Total vertical scroll deltaY")
    p_scroll.add_argument("--ref", default=None, help="Optional @eN scroll container ref")
    p_scroll.add_argument("--x", type=float, default=None, help="Optional scroll container X")
    p_scroll.add_argument("--y", type=float, default=None, help="Optional scroll container Y")
    p_scroll.add_argument("--width", type=float, default=0.0)
    p_scroll.add_argument("--height", type=float, default=0.0)
    p_scroll.add_argument("--steps", type=int, default=None)
    p_scroll.add_argument("--pace", choices=["auto", "none"], default="auto")

    p_batch = sub.add_parser("batch", parents=[sub_common], help="Execute multiple validated actions in one process/session")
    p_batch.add_argument("--steps", default=None, help="JSON array (or {'steps':[...]}) of batch steps")
    p_batch.add_argument("--steps-file", default=None, help="Read UTF-8 batch JSON from file")
    p_batch.add_argument("--stdin", action="store_true", help="Read UTF-8 batch JSON from standard input")
    p_batch.add_argument("--continue-on-error", action="store_true", help="Continue remaining steps if one step fails")

    p_daemon = sub.add_parser("daemon", parents=[sub_common], help="Manage per-profile local background daemon")
    p_daemon.add_argument("daemon_action", choices=["start", "status", "stop"], help="Daemon lifecycle command")
    p_daemon.add_argument("--idle-timeout", type=float, default=1800.0, help="Auto-exit idle timeout in seconds")

    p_overlay = sub.add_parser(
        "overlay",
        parents=[sub_common],
        help="Manage OS-native zero-DOM-injection visual overlay (Windows/macOS)",
    )
    p_overlay.add_argument("overlay_action", choices=["start", "status", "stop"], help="Overlay lifecycle command")
    p_overlay.add_argument(
        "--no-click-takeover",
        action="store_true",
        help="Disable physical click-on-browser auto-pause (keep bottom control pill active)",
    )

    p_recipe = sub.add_parser(
        "recipe",
        parents=[sub_common],
        help="Manage and replay Stage 3 zero-Token fixed-workflow recipes (strict explicit opt-in)",
    )
    recipe_sub = p_recipe.add_subparsers(dest="recipe_action", required=True)

    p_r_save = recipe_sub.add_parser("save", parents=[sub_common], help="Save a validated recipe JSON")
    p_r_save.add_argument("--json", dest="recipe_json", default=None, help="Inline recipe JSON string")
    p_r_save.add_argument("--file", dest="recipe_file", default=None, help="Path to recipe JSON file")
    p_r_save.add_argument("--stdin", action="store_true", help="Read recipe JSON from stdin")

    recipe_sub.add_parser("list", parents=[sub_common], help="List saved recipes")

    p_r_show = recipe_sub.add_parser("show", parents=[sub_common], help="Inspect a saved recipe")
    p_r_show.add_argument("name", help="Recipe name")

    p_r_del = recipe_sub.add_parser("delete", parents=[sub_common], help="Delete a saved recipe")
    p_r_del.add_argument("name", help="Recipe name")

    p_r_patch = recipe_sub.add_parser("patch", parents=[sub_common], help="Self-heal a single broken step in a recipe")
    p_r_patch.add_argument("name", help="Recipe name")
    p_r_patch.add_argument("--step", type=int, required=True, help="0-based step index to patch")
    p_r_patch.add_argument("--anchor-json", default=None, help="Updated anchor JSON (role/name/name_contains/nth)")
    p_r_patch.add_argument("--label", default=None, help="Updated step label")
    p_r_patch.add_argument("--text-template", default=None, help="Updated text_template")
    p_r_patch.add_argument("--url-pattern", default=None, help="Updated url_pattern")

    p_r_run = recipe_sub.add_parser("run", parents=[sub_common], help="Replay a fixed-workflow recipe with 0 LLM tokens")
    p_r_run.add_argument("name", help="Recipe name")
    p_r_run.add_argument("--var", dest="vars_kv", action="append", default=[], help="Template variable KEY=VALUE (repeatable)")
    p_r_run.add_argument("--vars-json", default=None, help="JSON object of template variables")
    p_r_run.add_argument("--start-step", type=int, default=0, help="Resume from 0-based step index")
    p_r_run.add_argument(
        "--after-takeover",
        choices=["handoff", "verify"],
        default="handoff",
        help="Safe policy after manual takeover resumes: 'handoff' to AI (default, never blindly continues) or 'verify' strict invariance",
    )
    p_r_run.add_argument(
        "--allow-irreversible",
        action="store_true",
        help="Allow executing steps marked irreversible:true without stopping first for confirmation",
    )
    p_r_run.add_argument(
        "--skip-gates",
        action="store_true",
        help="Explicitly bypass entry URL and precondition anchor gates when resuming a recipe (flagged in output)",
    )
    p_r_run.add_argument("--dry-run", action="store_true", help="Validate variables, preconditions, and first anchor with 0 clicks")

    p_pause = sub.add_parser("pause", parents=[sub_common], help="Pause Agent control gate for manual user takeover")
    p_pause.add_argument("--reason", default="user_takeover", help="Optional pause reason")

    sub.add_parser("resume", parents=[sub_common], help="Hand control back to Agent and wake waiting commands")

    p_abort = sub.add_parser("abort", parents=[sub_common], help="Abort Agent execution on this profile")
    p_abort.add_argument("--reason", default="user_aborted", help="Optional abort reason")

    p_await = sub.add_parser(
        "await-resume",
        parents=[sub_common],
        help="Wait quietly (zero LLM tokens) until user resumes or aborts",
    )
    p_await.add_argument("--timeout", type=float, default=600.0, help="Max wait timeout in seconds")

    p_wait = sub.add_parser("wait", parents=[sub_common], help="Natural reading pause, explicit wait, or pacing cooldown")
    p_wait.add_argument("--seconds", type=float, default=None)
    p_wait.add_argument("--reading-chars", type=int, default=None)
    p_wait.add_argument("--cooldown", action="store_true")
    p_wait.add_argument("--dry-run", action="store_true")

    p_watch = sub.add_parser("watch", parents=[sub_common], help="Zero-LLM generic page state change watcher")
    p_watch.add_argument("--modes", default="nav,title,dom_digest", help="Comma-separated modes")
    p_watch.add_argument("--url-contains", default="", help="Optional generic URL substring filter for network mode")
    p_watch.add_argument("--min-bytes", type=int, default=64, help="Min payload bytes for network mode")
    p_watch.add_argument("--debounce", type=float, default=1.5)
    p_watch.add_argument("--min-interval", type=float, default=5.0)
    p_watch.add_argument("--poll-interval", type=float, default=2.0)
    p_watch.add_argument("--quiet-tail", type=float, default=2.0)
    p_watch.add_argument("--exec", dest="exec_cmd", default=None, help="External callback command string")
    p_watch.add_argument("--exec-json", default=None, help="External callback JSON argv array")
    p_watch.add_argument("--callback-timeout", type=float, default=120.0)
    p_watch.add_argument("--no-suppress-during-callback", action="store_true")
    p_watch.add_argument("--once", action="store_true", help="Exit after first detected change event")
    p_watch.add_argument("--max-events", type=int, default=None, help="Stop after emitting N events")

    p_mcp = sub.add_parser("mcp", parents=[sub_common], help="Run reserved MCP Server over stdio")
    p_mcp.add_argument("--transport", choices=["stdio"], default="stdio")

    return parser


def _resolve_type_text(args: argparse.Namespace, stdin_text: str | None = None) -> str:
    sources = int(args.text is not None) + int(args.text_file is not None) + int(bool(args.stdin))
    if sources != 1:
        raise InvalidArgsError("Provide exactly one of --text, --text-file, or --stdin.")
    if args.text is not None:
        return str(args.text)
    if args.text_file is not None:
        p = Path(args.text_file).expanduser().resolve()
        if not p.is_file():
            raise InvalidArgsError(f"--text-file not found: {p}")
        return p.read_text(encoding="utf-8")
    if stdin_text is not None:
        return stdin_text
    return sys.stdin.read()


def _resolve_batch_payload(args: argparse.Namespace, stdin_text: str | None = None) -> str:
    sources = int(args.steps is not None) + int(args.steps_file is not None) + int(bool(args.stdin))
    if sources != 1:
        raise InvalidArgsError("Provide exactly one of --steps, --steps-file, or --stdin.")
    if args.steps is not None:
        return str(args.steps)
    if args.steps_file is not None:
        p = Path(args.steps_file).expanduser().resolve()
        if not p.is_file():
            raise InvalidArgsError(f"--steps-file not found: {p}")
        return p.read_text(encoding="utf-8")
    if stdin_text is not None:
        return stdin_text
    return sys.stdin.read()


def _resolve_recipe_payload(args: argparse.Namespace, stdin_text: str | None = None) -> str:
    sources = int(args.recipe_json is not None) + int(args.recipe_file is not None) + int(bool(args.stdin))
    if sources != 1:
        raise InvalidArgsError("Provide exactly one of --json, --file, or --stdin.")
    if args.recipe_json is not None:
        return str(args.recipe_json)
    if args.recipe_file is not None:
        p = Path(args.recipe_file).expanduser().resolve()
        if not p.is_file():
            raise InvalidArgsError(f"--file not found: {p}")
        return p.read_text(encoding="utf-8")
    if stdin_text is not None:
        return stdin_text
    return sys.stdin.read()


def _resolve_recipe_vars(args: argparse.Namespace) -> dict[str, str]:
    merged: dict[str, str] = {}
    if args.vars_json:
        try:
            parsed = json.loads(str(args.vars_json))
        except json.JSONDecodeError as exc:
            raise InvalidArgsError(f"Invalid --vars-json: {exc}") from exc
        if not isinstance(parsed, dict):
            raise InvalidArgsError("--vars-json must decode to a JSON object.")
        for k, v in parsed.items():
            merged[str(k)] = str(v)
    for item in args.vars_kv or ():
        text = str(item)
        if "=" not in text:
            raise InvalidArgsError(f"Invalid --var entry (expected KEY=VALUE): {text!r}")
        k, v = text.split("=", 1)
        merged[k.strip()] = v
    return merged


async def _try_daemon_forward(
    paths: BrowserPaths,
    profile: str,
    method: str,
    params: dict[str, Any],
    *,
    timeout: float = 660.0,
) -> CommandResponse | None:
    """Transparently route CLI command through a running profile daemon when present.

    Only falls back to local execution when the daemon could not be reached BEFORE the
    request was sent (or for pure read-only idempotent methods). If a non-idempotent
    command was already transmitted to the daemon and the reply timed out or dropped,
    returns an explicit error response instead of re-executing the command locally.
    """
    from .daemon import (
        DaemonDispatchUncertainError,
        DaemonNotReachableError,
        daemon_rpc_call,
        read_daemon_info,
    )
    from .models import CommandMeta, CommandResponse, ErrorPayload

    if read_daemon_info(paths, profile) is None:
        return None
    try:
        reply = await daemon_rpc_call(paths, profile, method, params, timeout=timeout)
        if reply.get("ok") and isinstance(reply.get("response"), dict):
            return CommandResponse.model_validate(reply["response"])
        # Daemon replied explicitly with a non-ok protocol error (e.g. unauthorized / unknown method).
        err_obj = reply.get("error") if isinstance(reply.get("error"), dict) else {}
        return CommandResponse(
            ok=False,
            command=method,
            profile=profile,
            meta=CommandMeta(),
            error=ErrorPayload(
                code=str(err_obj.get("code") or ErrorCode.DAEMON_UNAVAILABLE.value),
                message=str(err_obj.get("message") or f"Daemon rejected RPC call '{method}'."),
                recoverable=True,
                details={"daemon_reply_error": True, "method": method},
            ),
        )
    except DaemonNotReachableError:
        return None
    except DaemonDispatchUncertainError as exc:
        if method in _IDEMPOTENT_DAEMON_METHODS:
            return None
        return CommandResponse(
            ok=False,
            command=method,
            profile=profile,
            meta=CommandMeta(),
            error=ErrorPayload(
                code=ErrorCode.DAEMON_UNAVAILABLE.value,
                message=(
                    f"{exc.message} Refusing automatic local re-execution to prevent duplicate "
                    "non-idempotent actions; run `status`, `read`, or `snapshot` to verify state."
                ),
                recoverable=True,
                details={**exc.details, "retry_suppressed": True},
            ),
        )


def _exit_code_for_response(resp: CommandResponse) -> int:
    if resp.ok:
        return 0
    if resp.error is not None:
        with suppress(ValueError):
            return EXIT_CODE_BY_ERROR.get(ErrorCode(resp.error.code), 20)
    return 20


async def execute_cli_args(
    argv: Sequence[str],
    *,
    service: BrowserService | None = None,
    stdin_text: str | None = None,
    ndjson_writer: Any = None,
) -> tuple[CommandResponse, int]:
    """Parse argv and invoke BrowserService, returning `(CommandResponse, exit_code)`."""
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv))
    except InvalidArgsError as exc:
        from .models import CommandMeta, CommandResponse, ErrorPayload

        resp = CommandResponse(
            ok=False,
            command="cli",
            profile="default",
            meta=CommandMeta(),
            error=ErrorPayload(
                code=exc.code.value,
                message=exc.message,
                recoverable=False,
                details=exc.details,
            ),
        )
        return resp, exc.exit_code

    paths = BrowserPaths(data_dir=args.data_dir)
    use_daemon = service is None and not bool(args.no_daemon)
    _lazy_svc: BrowserService | None = service

    def _get_service() -> BrowserService:
        nonlocal _lazy_svc
        if _lazy_svc is None:
            from .service import BrowserService

            _lazy_svc = BrowserService(paths=paths)
        return _lazy_svc

    fast_flag: bool | None = True if args.fast else None
    cmd = str(args.command)
    on_pause = str(args.on_pause)
    pause_wait_timeout = float(args.pause_wait_timeout)
    dialog_policy: str | None = str(args.dialog_policy) if getattr(args, "dialog_policy", None) else None

    async def _dispatch(method: str, params: dict[str, Any]) -> CommandResponse:
        if dialog_policy is not None and method in {
            "navigate",
            "snapshot",
            "read",
            "screenshot",
            "click",
            "type_text",
            "press_key",
            "scroll",
            "batch",
            "recipe_run",
        }:
            params = {**params, "dialog_policy": dialog_policy}
        if use_daemon:
            extra_wait = float(params.get("timeout", 0.0) or 0.0)
            forwarded = await _try_daemon_forward(
                paths,
                args.profile,
                method,
                params,
                timeout=max(60.0, pause_wait_timeout + 60.0, extra_wait + 60.0),
            )
            if forwarded is not None:
                return forwarded
        fn = getattr(_get_service(), method)
        return await fn(**params)

    if cmd == "daemon":
        from .daemon import ensure_daemon_running, ping_daemon, stop_daemon
        from .models import CommandResponse, ErrorPayload

        action = str(args.daemon_action)
        try:
            if action == "start":
                d_data = await ensure_daemon_running(
                    paths,
                    args.profile,
                    idle_timeout=args.idle_timeout,
                )
            elif action == "status":
                live = await ping_daemon(paths, args.profile)
                d_data = live if live is not None else {"running": False, "profile": args.profile}
            else:
                d_data = await stop_daemon(paths, args.profile)
            resp = CommandResponse(ok=True, command="daemon", profile=args.profile, data=d_data)
        except OoneBrowserError as exc:
            resp = CommandResponse(
                ok=False,
                command="daemon",
                profile=args.profile,
                error=ErrorPayload(code=exc.code.value, message=exc.message, recoverable=exc.recoverable, details=exc.details),
            )
        return resp, _exit_code_for_response(resp)

    if cmd == "start":
        resp = await _dispatch(
            "start",
            {
                "profile": args.profile,
                "cdp_http": args.cdp_http,
                "port": args.port,
                "url": args.url,
                "attach_only": args.attach,
                "managed_only": args.managed,
                "browser_exe": args.browser_exe,
                "wait_timeout": args.wait_timeout,
                "new_tab": args.new_tab,
                "allow_url_new_tab": args.allow_url_new_tab,
                "overlay": args.overlay,
            },
        )
    elif cmd == "status":
        resp = await _dispatch(
            "status",
            {"profile": args.profile, "cdp_http": args.cdp_http, "port": args.port},
        )
    elif cmd == "show":
        resp = await _dispatch(
            "show",
            {"profile": args.profile, "cdp_http": args.cdp_http, "port": args.port},
        )
    elif cmd == "stop":
        resp = await _dispatch(
            "stop",
            {
                "profile": args.profile,
                "cdp_http": args.cdp_http,
                "port": args.port,
                "force": args.force,
                "include_external": args.include_external,
            },
        )
    elif cmd == "tabs":
        resp = await _dispatch(
            "tabs",
            {"profile": args.profile, "cdp_http": args.cdp_http, "port": args.port},
        )
    elif cmd == "tab":
        resp = await _dispatch(
            "select_tab",
            {
                "target_id": args.target_id,
                "profile": args.profile,
                "cdp_http": args.cdp_http,
                "port": args.port,
            },
        )
    elif cmd == "navigate":
        resp = await _dispatch(
            "navigate",
            {
                "url": args.url,
                "profile": args.profile,
                "cdp_http": args.cdp_http,
                "port": args.port,
                "new_tab": args.new_tab,
                "allow_url_new_tab": args.allow_url_new_tab,
                "wait_seconds": args.wait_seconds,
                "on_pause": on_pause,
                "pause_wait_timeout": pause_wait_timeout,
            },
        )
    elif cmd == "snapshot":
        resp = await _dispatch(
            "snapshot",
            {
                "profile": args.profile,
                "cdp_http": args.cdp_http,
                "port": args.port,
                "interactive_only": not bool(args.include_all),
                "include_offscreen": bool(args.include_offscreen),
                "include_elements": bool(args.include_elements),
                "max_elements": int(args.max_elements),
                "on_pause": on_pause,
                "pause_wait_timeout": pause_wait_timeout,
            },
        )
    elif cmd == "read":
        resp = await _dispatch(
            "read",
            {
                "profile": args.profile,
                "cdp_http": args.cdp_http,
                "port": args.port,
                "region": args.region,
                "full_page": bool(args.full_page),
                "max_chars": int(args.max_chars),
                "on_pause": on_pause,
                "pause_wait_timeout": pause_wait_timeout,
            },
        )
    elif cmd == "screenshot":
        resp = await _dispatch(
            "screenshot",
            {
                "profile": args.profile,
                "cdp_http": args.cdp_http,
                "port": args.port,
                "clip": args.clip,
                "document_coords": bool(args.document_coords),
                "full_page": args.full_page,
                "image_format": args.image_format,
                "quality": args.quality,
                "scale": args.scale,
                "out_path": args.out_path,
                "on_pause": on_pause,
                "pause_wait_timeout": pause_wait_timeout,
            },
        )
    elif cmd == "click":
        resp = await _dispatch(
            "click",
            {
                "x": args.x,
                "y": args.y,
                "ref": args.ref,
                "width": args.width,
                "height": args.height,
                "button": args.button,
                "click_count": args.count,
                "jitter": not args.no_jitter,
                "pace": args.pace,
                "fast": fast_flag,
                "profile": args.profile,
                "cdp_http": args.cdp_http,
                "port": args.port,
                "on_pause": on_pause,
                "pause_wait_timeout": pause_wait_timeout,
            },
        )
    elif cmd == "type":
        try:
            text_payload = _resolve_type_text(args, stdin_text=stdin_text)
        except OoneBrowserError as exc:
            from .models import CommandMeta, CommandResponse, ErrorPayload

            resp = CommandResponse(
                ok=False,
                command="type",
                profile=args.profile,
                meta=CommandMeta(),
                error=ErrorPayload(code=exc.code.value, message=exc.message, details=exc.details),
            )
            return resp, exc.exit_code
        resp = await _dispatch(
            "type_text",
            {
                "text": text_payload,
                "x": args.x,
                "y": args.y,
                "ref": args.ref,
                "width": args.width,
                "height": args.height,
                "clear_first": args.clear,
                "newline_mode": args.newline,
                "pace": args.pace,
                "fast": fast_flag,
                "profile": args.profile,
                "cdp_http": args.cdp_http,
                "port": args.port,
                "on_pause": on_pause,
                "pause_wait_timeout": pause_wait_timeout,
            },
        )
    elif cmd == "key":
        resp = await _dispatch(
            "press_key",
            {
                "key": args.key,
                "modifiers": args.modifiers,
                "pace": args.pace,
                "fast": fast_flag,
                "profile": args.profile,
                "cdp_http": args.cdp_http,
                "port": args.port,
                "on_pause": on_pause,
                "pause_wait_timeout": pause_wait_timeout,
            },
        )
    elif cmd == "scroll":
        resp = await _dispatch(
            "scroll",
            {
                "delta_y": args.dy,
                "x": args.x,
                "y": args.y,
                "ref": args.ref,
                "width": args.width,
                "height": args.height,
                "steps": args.steps,
                "pace": args.pace,
                "fast": fast_flag,
                "profile": args.profile,
                "cdp_http": args.cdp_http,
                "port": args.port,
                "on_pause": on_pause,
                "pause_wait_timeout": pause_wait_timeout,
            },
        )
    elif cmd == "batch":
        try:
            batch_raw = _resolve_batch_payload(args, stdin_text=stdin_text)
        except OoneBrowserError as exc:
            from .models import CommandMeta, CommandResponse, ErrorPayload

            resp = CommandResponse(
                ok=False,
                command="batch",
                profile=args.profile,
                meta=CommandMeta(),
                error=ErrorPayload(code=exc.code.value, message=exc.message, details=exc.details),
            )
            return resp, exc.exit_code
        resp = await _dispatch(
            "batch",
            {
                "steps": batch_raw,
                "profile": args.profile,
                "cdp_http": args.cdp_http,
                "port": args.port,
                "stop_on_error": not bool(args.continue_on_error),
                "fast": fast_flag,
                "on_pause": on_pause,
                "pause_wait_timeout": pause_wait_timeout,
            },
        )
    elif cmd == "overlay":
        ov_action = str(args.overlay_action)
        if ov_action == "start":
            resp = await _dispatch(
                "overlay_start",
                {
                    "profile": args.profile,
                    "cdp_http": args.cdp_http,
                    "port": args.port,
                    "auto_takeover_on_click": not bool(args.no_click_takeover),
                },
            )
        elif ov_action == "status":
            resp = await _dispatch("overlay_status", {"profile": args.profile})
        else:
            resp = await _dispatch("overlay_stop", {"profile": args.profile})
    elif cmd == "recipe":
        r_action = str(args.recipe_action)
        try:
            if r_action == "save":
                raw_rec = _resolve_recipe_payload(args, stdin_text=stdin_text)
                resp = await _dispatch("recipe_save", {"recipe": raw_rec, "profile": args.profile})
            elif r_action == "list":
                resp = await _dispatch("recipe_list", {"profile": args.profile})
            elif r_action == "show":
                resp = await _dispatch("recipe_show", {"name": args.name, "profile": args.profile})
            elif r_action == "delete":
                resp = await _dispatch("recipe_delete", {"name": args.name, "profile": args.profile})
            elif r_action == "patch":
                anc_obj = None
                if args.anchor_json:
                    try:
                        anc_obj = json.loads(str(args.anchor_json))
                    except json.JSONDecodeError as exc:
                        raise InvalidArgsError(f"Invalid --anchor-json: {exc}") from exc
                resp = await _dispatch(
                    "recipe_patch_step",
                    {
                        "name": args.name,
                        "step_index": int(args.step),
                        "anchor": anc_obj,
                        "label": args.label,
                        "text_template": args.text_template,
                        "url_pattern": args.url_pattern,
                        "profile": args.profile,
                    },
                )
            else:  # run
                vars_map = _resolve_recipe_vars(args)
                resp = await _dispatch(
                    "recipe_run",
                    {
                        "name": args.name,
                        "variables": vars_map,
                        "start_step": int(args.start_step),
                        "after_takeover": str(args.after_takeover),
                        "stop_before_irreversible": not bool(args.allow_irreversible),
                        "skip_gates": bool(args.skip_gates),
                        "dry_run": bool(args.dry_run),
                        "fast": fast_flag,
                        "profile": args.profile,
                        "cdp_http": args.cdp_http,
                        "port": args.port,
                        "on_pause": on_pause,
                        "pause_wait_timeout": pause_wait_timeout,
                    },
                )
        except OoneBrowserError as exc:
            from .models import CommandMeta, CommandResponse, ErrorPayload

            resp = CommandResponse(
                ok=False,
                command="recipe",
                profile=args.profile,
                meta=CommandMeta(),
                error=ErrorPayload(code=exc.code.value, message=exc.message, details=exc.details),
            )
            return resp, exc.exit_code
    elif cmd == "pause":
        resp = await _dispatch("pause", {"profile": args.profile, "reason": args.reason})
    elif cmd == "resume":
        resp = await _dispatch("resume", {"profile": args.profile})
    elif cmd == "abort":
        resp = await _dispatch("abort", {"profile": args.profile, "reason": args.reason})
    elif cmd == "await-resume":
        resp = await _dispatch(
            "await_resume",
            {
                "profile": args.profile,
                "cdp_http": args.cdp_http,
                "port": args.port,
                "timeout": float(args.timeout),
            },
        )
    elif cmd == "wait":
        resp = await _dispatch(
            "wait",
            {
                "seconds": args.seconds,
                "reading_chars": args.reading_chars,
                "cooldown": args.cooldown,
                "dry_run": args.dry_run,
                "fast": fast_flag,
                "profile": args.profile,
            },
        )
    elif cmd == "watch":
        stream = ndjson_writer or sys.stdout

        def _emit_ndjson(ev: Any) -> None:
            if not args.exec_cmd and not args.exec_json:
                stream.write(ev.model_dump_json() + "\n")
                stream.flush()

        resp = await _get_service().watch(
            profile=args.profile,
            cdp_http=args.cdp_http,
            port=args.port,
            modes=args.modes,
            url_contains=args.url_contains,
            min_bytes=args.min_bytes,
            debounce_seconds=args.debounce,
            min_interval_seconds=args.min_interval,
            poll_interval_seconds=args.poll_interval,
            quiet_tail_seconds=args.quiet_tail,
            suppress_during_callback=not args.no_suppress_during_callback,
            exec_cmd=args.exec_cmd,
            exec_json=args.exec_json,
            callback_timeout=args.callback_timeout,
            once=args.once,
            max_events=args.max_events,
            on_event=_emit_ndjson,
        )
    elif cmd == "mcp":
        from .mcp_server import run_mcp_stdio
        from .models import CommandResponse, ErrorPayload

        try:
            run_mcp_stdio(_get_service())
            resp = CommandResponse(ok=True, command="mcp", profile=args.profile, data={"stopped": True})
        except OoneBrowserError as exc:
            resp = CommandResponse(
                ok=False,
                command="mcp",
                profile=args.profile,
                error=ErrorPayload(code=exc.code.value, message=exc.message, details=exc.details),
            )
            return resp, exc.exit_code
    else:
        from .models import CommandResponse, ErrorPayload

        resp = CommandResponse(
            ok=False,
            command=cmd,
            profile=args.profile,
            error=ErrorPayload(code=ErrorCode.INVALID_ARGS.value, message=f"Unknown command: {cmd}"),
        )

    return resp, _exit_code_for_response(resp)


def main(argv: Sequence[str] | None = None) -> int:
    """Console script entry point printing a single UTF-8 JSON envelope."""
    _ensure_utf8_stdio()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        resp, code = asyncio.run(execute_cli_args(raw_argv))
    except KeyboardInterrupt:
        from .models import CommandResponse, ErrorPayload

        resp = CommandResponse(
            ok=False,
            command="cli",
            profile="default",
            error=ErrorPayload(
                code=ErrorCode.EXECUTION_ABORTED.value,
                message="Interrupted by user.",
                recoverable=True,
            ),
        )
        code = 130
    sys.stdout.write(resp.model_dump_json() + "\n")
    sys.stdout.flush()
    return code


if __name__ == "__main__":
    raise SystemExit(main())
