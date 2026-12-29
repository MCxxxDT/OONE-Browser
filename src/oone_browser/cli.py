"""Thin JSON-first CLI wrapper over BrowserService driven by the unified command registry."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from contextlib import suppress
import json
from pathlib import Path
import sys
from typing import TYPE_CHECKING, Any

from . import __version__
from .command_registry import (
    COMMAND_BY_CLI_PATH,
    COMMAND_SPECS,
    DIALOG_POLICY_METHODS,
    IDEMPOTENT_DAEMON_METHODS,
    extract_cli_dispatch_params,
)
from .compact_output import format_compact_response, is_compact_output_enabled
from .daemon_client import build_error_envelope_dict, try_daemon_forward_sync
from .errors import EXIT_CODE_BY_ERROR, ErrorCode, InvalidArgsError, OoneBrowserError
from .paths import BrowserPaths, make_space_profile_name

if TYPE_CHECKING:
    from .models import CommandResponse
    from .service import BrowserService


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
    parser.add_argument("--space", default=d_none, help="Isolated window Space name on the host browser (e.g. boss, pdd)")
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
    parser.add_argument(
        "-c",
        "--compact",
        dest="output_compact",
        action="store_true",
        default=d_none,
        help="Ultra-compact LLM-friendly text output (or set OONE_BROWSER_COMPACT=1)",
    )
    parser.add_argument(
        "--no-compact",
        dest="output_compact",
        action="store_false",
        default=d_none,
        help="Force standard JSON output envelope (overrides OONE_BROWSER_COMPACT)",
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

    # 1. Auto-register all top-level single-segment service commands from COMMAND_SPECS.
    for spec in COMMAND_SPECS:
        if len(spec.cli_path) == 1:
            sub_p = sub.add_parser(
                spec.cli_path[0],
                parents=[sub_common],
                help=spec.cli_help or spec.description,
            )
            for arg_spec in spec.cli_args:
                arg_spec.register(sub_p)
            if spec.cli_path == ("tab",):
                sub_p.add_argument(
                    "close_target_id",
                    nargs="?",
                    default=None,
                    help="Target ID to close when first argument is 'close'",
                )

    # 2. `overlay <start|status|stop>` group (preserves positional action + optional flag order).
    p_overlay = sub.add_parser(
        "overlay",
        parents=[sub_common],
        help="Manage OS-native zero-DOM-injection visual overlay (Windows/macOS)",
    )
    p_overlay.add_argument("overlay_action", choices=["start", "status", "stop"], help="Overlay lifecycle command")
    for arg_spec in COMMAND_BY_CLI_PATH[("overlay", "start")].cli_args:
        arg_spec.register(p_overlay)

    # 3. `recipe` and `state` two-segment subcommand groups auto-registered from COMMAND_SPECS.
    p_recipe = sub.add_parser(
        "recipe",
        parents=[sub_common],
        help="Manage, record, and replay Stage 3 zero-Token fixed-workflow recipes (strict explicit opt-in)",
    )
    recipe_sub = p_recipe.add_subparsers(dest="recipe_action", required=True)
    for spec in COMMAND_SPECS:
        if len(spec.cli_path) == 2 and spec.cli_path[0] == "recipe":
            sub_p = recipe_sub.add_parser(
                spec.cli_path[1],
                parents=[sub_common],
                help=spec.cli_help or spec.description,
            )
            for arg_spec in spec.cli_args:
                arg_spec.register(sub_p)

    p_state = sub.add_parser(
        "state",
        parents=[sub_common],
        help="Export or import browser cookies and Web Storage securely via 0600 local files",
    )
    state_sub = p_state.add_subparsers(dest="state_action", required=True)
    for spec in COMMAND_SPECS:
        if len(spec.cli_path) == 2 and spec.cli_path[0] == "state":
            sub_p = state_sub.add_parser(
                spec.cli_path[1],
                parents=[sub_common],
                help=spec.cli_help or spec.description,
            )
            for arg_spec in spec.cli_args:
                arg_spec.register(sub_p)

    p_space = sub.add_parser(
        "space",
        parents=[sub_common],
        help="Manage isolated multi-window Spaces on one shared browser (start, list, finish)",
    )
    space_sub = p_space.add_subparsers(dest="space_action", required=True)
    for spec in COMMAND_SPECS:
        if len(spec.cli_path) == 2 and spec.cli_path[0] == "space":
            sub_p = space_sub.add_parser(
                spec.cli_path[1],
                parents=[sub_common],
                help=spec.cli_help or spec.description,
            )
            for arg_spec in spec.cli_args:
                arg_spec.register(sub_p)
    space_sub.add_parser("list", parents=[sub_common], help="List active Spaces on the host profile")

    # 4. CLI-only lifecycle / streaming commands (`daemon`, `watch`, `mcp`).
    p_daemon = sub.add_parser("daemon", parents=[sub_common], help="Manage per-profile local background daemon")
    p_daemon.add_argument("daemon_action", choices=["start", "status", "stop"], help="Daemon lifecycle command")
    p_daemon.add_argument("--idle-timeout", type=float, default=1800.0, help="Auto-exit idle timeout in seconds")

    p_watch = sub.add_parser("watch", parents=[sub_common], help="Zero-LLM generic page state change watcher")
    p_watch.add_argument("--modes", default="nav,title,dom_digest", help="Comma-separated modes")
    p_watch.add_argument("--tab", dest="target_id", default=None, help="Lock watcher to a specific tab target_id")
    p_watch.add_argument("--url-pattern", default=None, help="Lock watcher to first open tab matching URL substring/glob")
    p_watch.add_argument("--region", default=None, help="Scoped CSS viewport clip x,y,w,h for dom_digest")
    p_watch.add_argument("--selector", default="", help="Scoped CSS selector for dom_digest")
    p_watch.add_argument("--title-regex", default=None, help="Only trigger title events when regex match changes")
    p_watch.add_argument("--url-contains", default="", help="Optional generic URL substring filter for network mode")
    p_watch.add_argument("--ws-url-contains", default="", help="Optional WebSocket URL substring filter for network mode")
    p_watch.add_argument("--payload-contains", action="append", default=None, help="Repeatable WS payload inclusion filter (matched in memory only)")
    p_watch.add_argument("--payload-exclude", action="append", default=None, help="Repeatable WS payload exclusion filter (e.g. heartbeat)")
    p_watch.add_argument("--min-bytes", type=int, default=64, help="Min payload bytes for network mode")
    p_watch.add_argument("--include-region-diff", action="store_true", help="Include redacted diff excerpt (requires --region or --selector)")
    p_watch.add_argument("--overflow", choices=["coalesce", "queue"], default="coalesce", help="Callback overflow strategy")
    p_watch.add_argument("--max-queue-size", type=int, default=32, help="Bounded queue size when --overflow queue")
    p_watch.add_argument("--keep-alive", action="store_true", help="Enable periodic gentle tab liveness probes")
    p_watch.add_argument("--keep-alive-interval", type=float, default=45.0, help="Keep-alive probe interval in seconds")
    p_watch.add_argument("--auto-reconnect", action="store_true", help="Automatically reconnect after CDP disconnects")
    p_watch.add_argument("--reconnect-backoff", type=float, default=2.0, help="Base reconnect backoff seconds")
    p_watch.add_argument("--max-reconnect-attempts", type=int, default=0, help="Max reconnect attempts (0=unlimited)")
    p_watch.add_argument("--debounce", type=float, default=1.5)
    p_watch.add_argument("--min-interval", type=float, default=5.0)
    p_watch.add_argument("--poll-interval", type=float, default=2.0)
    p_watch.add_argument("--quiet-tail", type=float, default=2.0)
    p_watch.add_argument("--exec", dest="exec_cmd", default=None, help="External callback command string")
    p_watch.add_argument("--exec-json", default=None, help="External callback JSON argv array")
    p_watch.add_argument("--on-health-exec", dest="on_health_exec_cmd", default=None, help="External callback command for health events")
    p_watch.add_argument("--on-health-exec-json", default=None, help="External callback JSON argv array for health events")
    p_watch.add_argument("--callback-timeout", type=float, default=120.0)
    p_watch.add_argument("--no-suppress-during-callback", action="store_true")
    p_watch.add_argument("--once", action="store_true", help="Exit after first detected change event")
    p_watch.add_argument("--max-events", type=int, default=None, help="Stop after emitting N events")

    p_mcp = sub.add_parser("mcp", parents=[sub_common], help="Run reserved MCP Server over stdio")
    p_mcp.add_argument("--transport", choices=["stdio"], default="stdio")
    p_mcp.add_argument(
        "--toolsets",
        default="all",
        help="MCP toolset preset or comma-separated groups (all, minimal [standalone 5-tool preset], core, files, control, overlay, recipes, state)",
    )

    return parser


def _resolve_text_source(
    inline_val: str | None,
    file_path: str | None,
    use_stdin: bool,
    *,
    inline_flag: str,
    file_flag: str,
    stdin_text: str | None = None,
) -> str:
    """Resolve mutually-exclusive inline / file / --stdin UTF-8 text payload."""
    sources = int(inline_val is not None) + int(file_path is not None) + int(bool(use_stdin))
    if sources != 1:
        raise InvalidArgsError(f"Provide exactly one of {inline_flag}, {file_flag}, or --stdin.")
    if inline_val is not None:
        return str(inline_val)
    if file_path is not None:
        p = Path(file_path).expanduser().resolve()
        if not p.is_file():
            raise InvalidArgsError(f"{file_flag} not found: {p}")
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


def _error_response(command: str, profile: str, exc: OoneBrowserError) -> tuple[CommandResponse, int]:
    from .models import CommandMeta, CommandResponse, ErrorPayload

    resp = CommandResponse(
        ok=False,
        command=command,
        profile=profile,
        meta=CommandMeta(),
        error=ErrorPayload(
            code=exc.code.value,
            message=exc.message,
            recoverable=exc.recoverable,
            details=exc.details,
        ),
    )
    return resp, exc.exit_code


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
        if method in IDEMPOTENT_DAEMON_METHODS:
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


def _resolve_cli_spec_path(args: argparse.Namespace) -> tuple[str, ...]:
    cmd = str(args.command)
    if cmd == "start" and getattr(args, "space", None):
        return ("space", "start")
    if cmd == "tab" and str(getattr(args, "target_id", "") or "").lower() == "close":
        return ("tab", "close")
    if cmd == "overlay":
        return ("overlay", str(args.overlay_action))
    if cmd == "recipe":
        return ("recipe", str(args.recipe_action))
    if cmd == "state":
        return ("state", str(args.state_action))
    if cmd == "space":
        act = str(args.space_action)
        return ("spaces",) if act == "list" else ("space", act)
    return (cmd,)


def _normalize_space_args(args: argparse.Namespace) -> None:
    space = getattr(args, "space", None)
    if not space:
        return
    cmd = str(getattr(args, "command", ""))
    if cmd == "start":
        args.name = str(space)
        return
    if cmd not in {"profiles", "spaces", "space", "mcp"}:
        args.profile = make_space_profile_name(str(args.profile), str(space))


def _apply_custom_cli_params(
    cli_path: tuple[str, ...],
    args: argparse.Namespace,
    params: dict[str, Any],
    *,
    stdin_text: str | None,
) -> None:
    """Resolve special input payloads (file/stdin/JSON vars) for commands that accept multiple sources."""
    if cli_path == ("tab", "close"):
        params["target_id"] = getattr(args, "close_target_id", None)
    elif cli_path == ("type",):
        params["text"] = _resolve_text_source(
            args.text,
            args.text_file,
            bool(args.stdin),
            inline_flag="--text",
            file_flag="--text-file",
            stdin_text=stdin_text,
        )
    elif cli_path == ("batch",):
        params["steps"] = _resolve_text_source(
            args.steps,
            args.steps_file,
            bool(args.stdin),
            inline_flag="--steps",
            file_flag="--steps-file",
            stdin_text=stdin_text,
        )
    elif cli_path == ("recipe", "save"):
        params["recipe"] = _resolve_text_source(
            args.recipe_json,
            args.recipe_file,
            bool(args.stdin),
            inline_flag="--json",
            file_flag="--file",
            stdin_text=stdin_text,
        )
    elif cli_path == ("recipe", "patch"):
        anc_obj = None
        if args.anchor_json:
            try:
                anc_obj = json.loads(str(args.anchor_json))
            except json.JSONDecodeError as exc:
                raise InvalidArgsError(f"Invalid --anchor-json: {exc}") from exc
        params["anchor"] = anc_obj
    elif cli_path == ("recipe", "run"):
        params["variables"] = _resolve_recipe_vars(args)


def _prepare_registry_call(
    args: argparse.Namespace,
    *,
    stdin_text: str | None = None,
) -> tuple[str, dict[str, Any]] | None:
    cli_path = _resolve_cli_spec_path(args)
    spec = COMMAND_BY_CLI_PATH.get(cli_path)
    if spec is None:
        return None
    fast_flag: bool | None = True if args.fast else None
    params = extract_cli_dispatch_params(
        spec,
        args,
        fast_flag=fast_flag,
        on_pause=str(args.on_pause),
        pause_wait_timeout=float(args.pause_wait_timeout),
    )
    _apply_custom_cli_params(cli_path, args, params, stdin_text=stdin_text)
    dialog_policy: str | None = str(args.dialog_policy) if getattr(args, "dialog_policy", None) else None
    if dialog_policy is not None and spec.service_method in DIALOG_POLICY_METHODS:
        params["dialog_policy"] = dialog_policy
    return spec.service_method, params


def _daemon_rpc_timeout(args: argparse.Namespace, params: dict[str, Any]) -> float:
    extra_wait = float(params.get("timeout", 0.0) or 0.0)
    return max(60.0, float(args.pause_wait_timeout) + 60.0, extra_wait + 60.0)


async def _execute_cli_only_command(
    cmd: str,
    args: argparse.Namespace,
    paths: BrowserPaths,
    get_service: Any,
    ndjson_writer: Any,
    *,
    injected_service: BrowserService | None = None,
) -> tuple[CommandResponse, int]:
    if cmd == "daemon":
        from .daemon import ensure_daemon_running, ping_daemon, stop_daemon
        from .models import CommandResponse

        action = str(args.daemon_action)
        try:
            if action == "start":
                d_data = await ensure_daemon_running(paths, args.profile, idle_timeout=args.idle_timeout)
            elif action == "status":
                live = await ping_daemon(paths, args.profile)
                d_data = live if live is not None else {"running": False, "profile": args.profile}
            else:
                d_data = await stop_daemon(paths, args.profile)
            resp = CommandResponse(ok=True, command="daemon", profile=args.profile, data=d_data)
            return resp, _exit_code_for_response(resp)
        except OoneBrowserError as exc:
            return _error_response("daemon", args.profile, exc)

    if cmd == "watch":
        stream = ndjson_writer or sys.stdout

        def _emit_ndjson(ev: Any) -> None:
            if not args.exec_cmd and not args.exec_json:
                stream.write(ev.model_dump_json() + "\n")
                stream.flush()

        def _emit_health_ndjson(ev: Any) -> None:
            if not args.on_health_exec_cmd and not args.on_health_exec_json:
                stream.write(ev.model_dump_json() + "\n")
                stream.flush()

        resp = await get_service().watch(
            profile=args.profile,
            cdp_http=args.cdp_http,
            port=args.port,
            target_id=args.target_id,
            url_pattern=args.url_pattern,
            modes=args.modes,
            region=args.region,
            selector=args.selector,
            title_regex=args.title_regex,
            url_contains=args.url_contains,
            ws_url_contains=args.ws_url_contains,
            payload_contains=args.payload_contains,
            payload_exclude=args.payload_exclude,
            min_bytes=args.min_bytes,
            include_region_diff=args.include_region_diff,
            overflow=args.overflow,
            max_queue_size=args.max_queue_size,
            keep_alive=args.keep_alive,
            keep_alive_interval_seconds=args.keep_alive_interval,
            auto_reconnect=args.auto_reconnect,
            reconnect_backoff_seconds=args.reconnect_backoff,
            max_reconnect_attempts=args.max_reconnect_attempts,
            debounce_seconds=args.debounce,
            min_interval_seconds=args.min_interval,
            poll_interval_seconds=args.poll_interval,
            quiet_tail_seconds=args.quiet_tail,
            suppress_during_callback=not args.no_suppress_during_callback,
            exec_cmd=args.exec_cmd,
            exec_json=args.exec_json,
            on_health_exec_cmd=args.on_health_exec_cmd,
            on_health_exec_json=args.on_health_exec_json,
            callback_timeout=args.callback_timeout,
            once=args.once,
            max_events=args.max_events,
            on_event=_emit_ndjson,
            on_health_event=_emit_health_ndjson,
        )
        return resp, _exit_code_for_response(resp)

    if cmd == "mcp":
        from .mcp_server import run_mcp_stdio_async
        from .models import CommandResponse

        owns_svc = injected_service is None
        mcp_svc = injected_service
        if mcp_svc is None:
            from .service import BrowserService

            mcp_svc = BrowserService(paths=paths, keep_warm_sessions=True)
        try:
            mcp_compact = is_compact_output_enabled(getattr(args, "output_compact", None))
            await run_mcp_stdio_async(
                mcp_svc,
                toolsets=str(getattr(args, "toolsets", "all")),
                compact=mcp_compact,
            )
            resp = CommandResponse(ok=True, command="mcp", profile=args.profile, data={"stopped": True})
            return resp, _exit_code_for_response(resp)
        except OoneBrowserError as exc:
            return _error_response("mcp", args.profile, exc)
        finally:
            if owns_svc:
                await mcp_svc.close()

    from .models import CommandResponse, ErrorPayload

    resp = CommandResponse(
        ok=False,
        command=cmd,
        profile=args.profile,
        error=ErrorPayload(code=ErrorCode.INVALID_ARGS.value, message=f"Unknown command: {cmd}"),
    )
    return resp, _exit_code_for_response(resp)


async def _execute_parsed_args(
    args: argparse.Namespace,
    *,
    service: BrowserService | None = None,
    stdin_text: str | None = None,
    ndjson_writer: Any = None,
    prepared_registry: tuple[str, dict[str, Any]] | None = None,
    skip_daemon: bool = False,
) -> tuple[CommandResponse, int]:
    paths = BrowserPaths(data_dir=args.data_dir)
    allow_daemon = service is None and not bool(args.no_daemon)
    _lazy_svc: BrowserService | None = service

    def _get_service() -> BrowserService:
        nonlocal _lazy_svc
        if _lazy_svc is None:
            from .service import BrowserService

            _lazy_svc = BrowserService(paths=paths)
        return _lazy_svc

    cmd = str(args.command)
    reg = prepared_registry
    if reg is None:
        try:
            reg = _prepare_registry_call(args, stdin_text=stdin_text)
        except OoneBrowserError as exc:
            return _error_response(cmd, args.profile, exc)

    if reg is not None:
        method, params = reg
        if allow_daemon:
            rpc_timeout = _daemon_rpc_timeout(args, params)
            forwarded = (
                None
                if skip_daemon
                else await _try_daemon_forward(paths, args.profile, method, params, timeout=rpc_timeout)
            )
            if forwarded is None:
                from .daemon import maybe_ensure_daemon_for_active_port, maybe_ensure_daemon_for_profile

                ensured = await maybe_ensure_daemon_for_active_port(paths, args.profile, method=method, params=params)
                if not ensured:
                    ensured = await maybe_ensure_daemon_for_profile(paths, args.profile, method=method, params=params)
                if ensured:
                    forwarded = await _try_daemon_forward(paths, args.profile, method, params, timeout=rpc_timeout)
            if forwarded is not None:
                return forwarded, _exit_code_for_response(forwarded)
        fn = getattr(_get_service(), method)
        resp = await fn(**params)
        return resp, _exit_code_for_response(resp)

    return await _execute_cli_only_command(
        cmd,
        args,
        paths,
        _get_service,
        ndjson_writer,
        injected_service=service,
    )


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
        _normalize_space_args(args)
    except InvalidArgsError as exc:
        return _error_response("cli", "default", exc)
    return await _execute_parsed_args(args, service=service, stdin_text=stdin_text, ndjson_writer=ndjson_writer)


def _sniff_compact_flag(raw_argv: Sequence[str]) -> bool | None:
    """Scan raw CLI tokens for `-c`/`--compact`/`--no-compact` so parse errors still honor compact output."""
    explicit: bool | None = None
    for tok in raw_argv:
        if tok == "--":
            break
        if tok in {"-c", "--compact"}:
            explicit = True
        elif tok == "--no-compact":
            explicit = False
    return explicit


def _write_cli_output(payload: dict[str, Any], *, compact: bool) -> None:
    if compact:
        sys.stdout.write(format_compact_response(payload) + "\n")
    else:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main(argv: Sequence[str] | None = None) -> int:
    """Console script entry point printing a single UTF-8 JSON envelope (or `--compact` text)."""
    _ensure_utf8_stdio()
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    # Ultra-fast path for `--version`: skips argparse construction, asyncio, and pydantic.
    if len(raw_argv) == 1 and raw_argv[0] == "--version":
        sys.stdout.write(f"oone-browser {__version__}\n")
        sys.stdout.flush()
        return 0

    try:
        args = build_parser().parse_args(raw_argv)
        _normalize_space_args(args)
    except InvalidArgsError as exc:
        err_dict, code = build_error_envelope_dict(
            "cli",
            "default",
            code=exc.code,
            message=exc.message,
            recoverable=exc.recoverable,
            details=exc.details,
        )
        _write_cli_output(err_dict, compact=is_compact_output_enabled(_sniff_compact_flag(raw_argv)))
        return code

    compact = is_compact_output_enabled(getattr(args, "output_compact", None))

    # Stdlib-only sync fast-path when a profile daemon is running (skips asyncio + pydantic).
    prepared: tuple[str, dict[str, Any]] | None = None
    skip_daemon_async = False
    try:
        prepared = _prepare_registry_call(args)
    except OoneBrowserError as exc:
        err_dict, code = build_error_envelope_dict(
            str(args.command),
            str(args.profile),
            code=exc.code,
            message=exc.message,
            recoverable=exc.recoverable,
            details=exc.details,
        )
        _write_cli_output(err_dict, compact=compact)
        return code

    if prepared is not None and not bool(args.no_daemon):
        method, params = prepared
        paths = BrowserPaths(data_dir=args.data_dir)
        sync_hit = try_daemon_forward_sync(
            paths,
            str(args.profile),
            method,
            params,
            timeout=_daemon_rpc_timeout(args, params),
        )
        if sync_hit is not None:
            resp_dict, code = sync_hit
            _write_cli_output(resp_dict, compact=compact)
            return code
        skip_daemon_async = True

    import asyncio

    try:
        resp, code = asyncio.run(
            _execute_parsed_args(
                args,
                prepared_registry=prepared,
                skip_daemon=skip_daemon_async,
            )
        )
    except KeyboardInterrupt:
        err_dict, code = build_error_envelope_dict(
            "cli",
            "default",
            code=ErrorCode.EXECUTION_ABORTED,
            message="Interrupted by user.",
            recoverable=True,
        )
        _write_cli_output(err_dict, compact=compact)
        return 130
    if resp.command == "mcp":
        if not resp.ok:
            sys.stderr.write(resp.model_dump_json() + "\n")
            sys.stderr.flush()
    elif compact:
        _write_cli_output(resp.model_dump(), compact=True)
    else:
        sys.stdout.write(resp.model_dump_json() + "\n")
        sys.stdout.flush()
    return code


if __name__ == "__main__":
    raise SystemExit(main())
