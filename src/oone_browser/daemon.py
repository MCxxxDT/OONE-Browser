"""Cross-platform persistent local daemon (macOS/Linux UDS 0600, Windows loopback + token)."""

from __future__ import annotations

import argparse
import asyncio
from collections import OrderedDict
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
from typing import TYPE_CHECKING, Any
import uuid

from .command_registry import DAEMON_DISPATCHABLE_METHODS
from .core.clock import DEFAULT_CLOCK, ensure_utc
from .errors import BrowserConnectionError, ErrorCode, OoneBrowserError
from .models import CommandResponse, ErrorPayload
from .paths import BrowserPaths
from .platform import DaemonTransportKind, get_platform_adapter

if TYPE_CHECKING:
    from .service import BrowserService

_MAX_RPC_LINE_BYTES = 16 * 1024 * 1024  # 16 MB cap for large batch/snapshot payloads
_MAX_UDS_PATH_BYTES = 96  # Conservative cross-platform AF_UNIX limit (104B macOS / 108B Linux)
_WIN32_DAEMON_FLAGS = 0x08000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
_WIN32_BREAKAWAY = 0x01000000


class DaemonNotReachableError(BrowserConnectionError):
    """Raised before any RPC request leaves the client (safe for local fallback)."""


class DaemonDispatchUncertainError(BrowserConnectionError):
    """Raised after RPC request bytes were written to the daemon but no valid reply arrived.

    Callers MUST NOT automatically re-run non-idempotent commands locally because the daemon
    may have already executed or be executing the action.
    """


def resolve_uds_socket_path(paths: BrowserPaths, profile: str) -> Path | None:
    """Return a valid AF_UNIX socket path <= 96 UTF-8 bytes, shortening via tempdir if needed."""
    primary = paths.daemon_socket_path(profile)
    if len(str(primary).encode("utf-8")) <= _MAX_UDS_PATH_BYTES:
        return primary
    digest = hashlib.sha256(str(primary).encode("utf-8")).hexdigest()[:16]
    short_path = Path(tempfile.gettempdir()) / f"oone-d-{digest}.sock"
    if len(str(short_path).encode("utf-8")) <= _MAX_UDS_PATH_BYTES:
        return short_path
    return None


def _chmod_0600(path: Path) -> None:
    if os.name != "nt":
        with suppress(OSError):
            os.chmod(path, 0o600)


def read_daemon_info(paths: BrowserPaths, profile: str = "default") -> dict[str, Any] | None:
    info_path = paths.daemon_info_path(profile)
    if not info_path.is_file():
        return None
    try:
        parsed = json.loads(info_path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _write_daemon_info(paths: BrowserPaths, profile: str, payload: dict[str, Any]) -> Path:
    info_path = paths.daemon_info_path(profile)
    info_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = info_path.with_name(f".{info_path.name}.{secrets.token_hex(6)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(tmp_path), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        _chmod_0600(tmp_path)
        tmp_path.replace(info_path)
        _chmod_0600(info_path)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    return info_path


def _remove_daemon_files(paths: BrowserPaths, profile: str, *, expected_token: str | None = None) -> None:
    info_path = paths.daemon_info_path(profile)
    current = read_daemon_info(paths, profile)
    if expected_token is not None and current and current.get("token") != expected_token:
        return
    if current and current.get("socket_path"):
        with suppress(OSError):
            Path(str(current["socket_path"])).unlink(missing_ok=True)
    with suppress(OSError):
        info_path.unlink(missing_ok=True)
    sock_path = paths.daemon_socket_path(profile)
    with suppress(OSError):
        sock_path.unlink(missing_ok=True)


async def _open_daemon_connection(
    info: dict[str, Any],
    *,
    timeout: float = 3.0,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    transport = str(info.get("transport") or "tcp")
    if transport == "uds" and hasattr(asyncio, "open_unix_connection"):
        sock_path = str(info.get("socket_path") or "")
        if not sock_path:
            raise BrowserConnectionError("Daemon info missing socket_path", code=ErrorCode.DAEMON_UNAVAILABLE)
        return await asyncio.wait_for(
            asyncio.open_unix_connection(sock_path, limit=_MAX_RPC_LINE_BYTES),
            timeout=timeout,
        )
    host = str(info.get("host") or "127.0.0.1").strip()
    if host.lower() not in {"127.0.0.1", "localhost", "::1"}:
        raise BrowserConnectionError(
            f"Refusing non-loopback daemon host: {host!r}",
            code=ErrorCode.DAEMON_UNAVAILABLE,
        )
    port = int(info.get("port") or 0)
    if port <= 0:
        raise BrowserConnectionError("Daemon info missing valid loopback port", code=ErrorCode.DAEMON_UNAVAILABLE)
    return await asyncio.wait_for(
        asyncio.open_connection(host, port, limit=_MAX_RPC_LINE_BYTES),
        timeout=timeout,
    )


async def daemon_rpc_call(
    paths: BrowserPaths,
    profile: str,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    timeout: float = 660.0,
    connect_timeout: float = 2.0,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Send a single authenticated JSON-line RPC call to a profile's running daemon.

    Raises `DaemonNotReachableError` if connection failed BEFORE sending request bytes (safe
    to fall back locally), and `DaemonDispatchUncertainError` if request bytes were already
    sent to the daemon but the reply timed out or connection dropped (NEVER auto-retry
    non-idempotent actions).
    """
    info = read_daemon_info(paths, profile)
    if not info or not info.get("token"):
        raise DaemonNotReachableError(
            f"No active daemon found for profile '{profile}'.",
            code=ErrorCode.DAEMON_UNAVAILABLE,
        )
    try:
        reader, writer = await _open_daemon_connection(info, timeout=connect_timeout)
    except (OoneBrowserError, OSError, TimeoutError, ValueError) as exc:
        raise DaemonNotReachableError(
            f"Daemon for profile '{profile}' is unreachable: {type(exc).__name__}: {exc}",
            code=ErrorCode.DAEMON_UNAVAILABLE,
        ) from exc

    req_id = request_id or uuid.uuid4().hex
    dispatched = False
    try:
        req = {
            "token": str(info["token"]),
            "request_id": req_id,
            "method": str(method),
            "params": dict(params or {}),
        }
        try:
            writer.write((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
            await writer.drain()
            dispatched = True
        except (OSError, TimeoutError, ValueError, TypeError) as exc:
            raise DaemonNotReachableError(
                f"Failed to send '{method}' to daemon before dispatch completed: {type(exc).__name__}: {exc}",
                code=ErrorCode.DAEMON_UNAVAILABLE,
                details={"request_dispatched": False, "request_id": req_id, "method": method},
            ) from exc

        try:
            raw_line = await asyncio.wait_for(reader.readline(), timeout=timeout)
        except TimeoutError as exc:
            raise DaemonDispatchUncertainError(
                f"Timed out waiting for daemon reply to '{method}' after request was sent.",
                code=ErrorCode.DAEMON_UNAVAILABLE,
                details={"request_dispatched": True, "request_id": req_id, "method": method, "timeout": True},
            ) from exc
        except (OSError, ValueError) as exc:
            raise DaemonDispatchUncertainError(
                f"Daemon connection interrupted after sending '{method}': {type(exc).__name__}: {exc}",
                code=ErrorCode.DAEMON_UNAVAILABLE,
                details={"request_dispatched": True, "request_id": req_id, "method": method},
            ) from exc

        if not raw_line:
            raise DaemonDispatchUncertainError(
                f"Daemon closed connection before replying to '{method}' after request was sent.",
                code=ErrorCode.DAEMON_UNAVAILABLE,
                details={"request_dispatched": True, "request_id": req_id, "method": method},
            )
        try:
            parsed = json.loads(raw_line.decode("utf-8", errors="replace"))
        except (json.JSONDecodeError, ValueError) as exc:
            raise DaemonDispatchUncertainError(
                f"Invalid JSON reply from daemon for '{method}' after request was sent.",
                code=ErrorCode.DAEMON_UNAVAILABLE,
                details={"request_dispatched": True, "request_id": req_id, "method": method},
            ) from exc
        if not isinstance(parsed, dict):
            raise DaemonDispatchUncertainError(
                f"Malformed non-object reply from daemon for '{method}'.",
                code=ErrorCode.DAEMON_UNAVAILABLE,
                details={"request_dispatched": True, "request_id": req_id, "method": method},
            )
        return parsed
    except (DaemonNotReachableError, DaemonDispatchUncertainError):
        raise
    except Exception as exc:
        if dispatched:
            raise DaemonDispatchUncertainError(
                f"Unexpected error waiting for daemon reply to '{method}': {type(exc).__name__}: {exc}",
                code=ErrorCode.DAEMON_UNAVAILABLE,
                details={"request_dispatched": True, "request_id": req_id, "method": method},
            ) from exc
        raise DaemonNotReachableError(
            f"Unexpected daemon connection error before dispatch: {type(exc).__name__}: {exc}",
            code=ErrorCode.DAEMON_UNAVAILABLE,
        ) from exc
    finally:
        writer.close()
        with suppress(Exception):
            await writer.wait_closed()


async def ping_daemon(
    paths: BrowserPaths,
    profile: str = "default",
    *,
    timeout: float = 1.5,
) -> dict[str, Any] | None:
    """Return daemon status metadata if alive, else None."""
    try:
        reply = await daemon_rpc_call(
            paths,
            profile,
            "ping",
            {},
            timeout=timeout,
            connect_timeout=timeout,
        )
        if reply.get("ok"):
            return dict(reply.get("data") or {})
        return None
    except (OoneBrowserError, OSError, TimeoutError):
        return None


async def stop_daemon(
    paths: BrowserPaths,
    profile: str = "default",
    *,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Gracefully stop a running profile daemon (never closes the managed browser itself)."""
    info = read_daemon_info(paths, profile)
    if not info:
        return {"stopped": False, "was_running": False}
    try:
        await daemon_rpc_call(paths, profile, "daemon_shutdown", {}, timeout=timeout, connect_timeout=1.5)
        return {"stopped": True, "was_running": True, "pid": info.get("pid")}
    except (OoneBrowserError, OSError, TimeoutError):
        # Stale daemon.json left behind by an already-dead daemon -> clean up safely.
        _remove_daemon_files(paths, profile, expected_token=str(info.get("token") or ""))
        return {"stopped": False, "was_running": False, "cleaned_stale": True}


class ProfileDaemonServer:
    """Warm per-profile asyncio RPC server dispatching cleanly into one BrowserService instance."""

    _DISPATCHABLE_METHODS: frozenset[str] = DAEMON_DISPATCHABLE_METHODS

    def __init__(
        self,
        service: BrowserService,
        *,
        profile: str = "default",
        idle_timeout: float = 1800.0,
        transport: DaemonTransportKind | None = None,
        auto_exit_on_stop: bool = False,
    ) -> None:
        self._service = service
        self._profile = profile
        self._idle_timeout = max(5.0, float(idle_timeout))
        self._auto_exit_on_stop = bool(auto_exit_on_stop)
        self._transport: DaemonTransportKind = transport or get_platform_adapter().default_daemon_transport()
        if self._transport == "uds" and not hasattr(asyncio, "start_unix_server"):
            self._transport = "tcp"
        self._token = secrets.token_hex(32)
        self._server: asyncio.AbstractServer | None = None
        self._stop_event = asyncio.Event()
        self._last_activity = time.monotonic()
        self._started_at_utc = ensure_utc(DEFAULT_CLOCK.now()).isoformat()
        self._bound_info: dict[str, Any] = {}
        self._idle_task: asyncio.Task[None] | None = None
        self._active_requests: int = 0
        self._recent_replies: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._inflight_replies: dict[str, asyncio.Future[dict[str, Any]]] = {}

    @property
    def info(self) -> dict[str, Any]:
        return dict(self._bound_info)

    async def start(self) -> dict[str, Any]:
        self._service.paths.ensure_profile_dirs(self._profile)
        uds_bound = False
        if self._transport == "uds":
            sock_path = resolve_uds_socket_path(self._service.paths, self._profile)
            if sock_path is not None:
                with suppress(OSError):
                    sock_path.unlink(missing_ok=True)
                try:
                    self._server = await asyncio.start_unix_server(
                        self._handle_client,
                        path=str(sock_path),
                        limit=_MAX_RPC_LINE_BYTES,
                    )
                    _chmod_0600(sock_path)
                    self._bound_info = {
                        "profile": self._profile,
                        "pid": os.getpid(),
                        "transport": "uds",
                        "socket_path": str(sock_path),
                        "token": self._token,
                        "started_at_utc": self._started_at_utc,
                    }
                    uds_bound = True
                except OSError:
                    # Fall back cleanly to authenticated loopback TCP if AF_UNIX path/perms fail.
                    self._transport = "tcp"
            else:
                self._transport = "tcp"

        if not uds_bound:
            self._server = await asyncio.start_server(
                self._handle_client,
                host="127.0.0.1",
                port=0,
                limit=_MAX_RPC_LINE_BYTES,
            )
            sock = self._server.sockets[0]
            port = int(sock.getsockname()[1])
            self._bound_info = {
                "profile": self._profile,
                "pid": os.getpid(),
                "transport": "tcp",
                "host": "127.0.0.1",
                "port": port,
                "token": self._token,
                "started_at_utc": self._started_at_utc,
            }

        _write_daemon_info(self._service.paths, self._profile, self._bound_info)
        self._last_activity = time.monotonic()
        self._stop_event.clear()
        self._idle_task = asyncio.create_task(self._idle_watchdog())
        return dict(self._bound_info)

    async def _idle_watchdog(self) -> None:
        try:
            while not self._stop_event.is_set():
                await asyncio.sleep(min(5.0, max(0.5, self._idle_timeout / 4.0)))
                if self._active_requests == 0 and (time.monotonic() - self._last_activity) >= self._idle_timeout:
                    self._stop_event.set()
                    return
        except asyncio.CancelledError:
            return

    async def _dispatch_service_rpc(
        self,
        method: str,
        params: dict[str, Any],
        req_id: str,
    ) -> dict[str, Any]:
        req_profile = params.get("profile")
        if req_profile is not None and str(req_profile) != self._profile:
            return {
                "ok": False,
                "error": {
                    "code": ErrorCode.EXECUTION_ABORTED.value,
                    "message": f"Profile mismatch: daemon serves '{self._profile}', refusing '{req_profile}'.",
                },
            }
        safe_params = dict(params)
        safe_params["profile"] = self._profile

        inflight = self._inflight_replies.get(req_id) if req_id else None
        if inflight is not None:
            return await asyncio.shield(inflight)

        fut: asyncio.Future[dict[str, Any]] | None = None
        if req_id:
            fut = asyncio.get_running_loop().create_future()
            self._inflight_replies[req_id] = fut

        try:
            fn = getattr(self._service, method)
            try:
                resp: CommandResponse = await fn(**safe_params)
                reply: dict[str, Any] = {"ok": True, "response": resp.model_dump()}
            except TypeError as exc:
                err_resp = CommandResponse(
                    ok=False,
                    command=method,
                    profile=self._profile,
                    error=ErrorPayload(code=ErrorCode.INVALID_ARGS.value, message=str(exc)),
                )
                reply = {"ok": True, "response": err_resp.model_dump()}
            if req_id:
                self._recent_replies[req_id] = reply
                while len(self._recent_replies) > 64:
                    self._recent_replies.popitem(last=False)
            if fut is not None and not fut.done():
                fut.set_result(reply)
            return reply
        except BaseException as exc:
            if fut is not None and not fut.done():
                if isinstance(exc, asyncio.CancelledError):
                    fut.cancel()
                else:
                    fut.set_exception(exc)
            raise
        finally:
            if req_id:
                self._inflight_replies.pop(req_id, None)

    def _maybe_trigger_auto_exit(self, method: str, reply: dict[str, Any]) -> None:
        if self._auto_exit_on_stop and method == "stop":
            resp_obj = reply.get("response") if isinstance(reply, dict) else None
            if isinstance(resp_obj, dict) and resp_obj.get("ok"):
                self._stop_event.set()

    async def _await_rpc_with_disconnect(
        self, reader: asyncio.StreamReader, method: str, params: dict[str, Any], req_id: str
    ) -> dict[str, Any] | None:
        rpc_task = asyncio.create_task(self._dispatch_service_rpc(method, params, req_id))
        eof_task = asyncio.create_task(reader.read(1))
        try:
            done, _ = await asyncio.wait({rpc_task, eof_task}, return_when=asyncio.FIRST_COMPLETED)
            if rpc_task in done:
                return rpc_task.result()
            cancellable = method in {"await_resume", "wait_change"} or self._service.is_waiting_for_resume(self._profile)
            if cancellable:
                rpc_task.cancel()
                with suppress(asyncio.CancelledError):
                    await rpc_task
                return None
            return await rpc_task
        finally:
            if not eof_task.done():
                eof_task.cancel()
                with suppress(asyncio.CancelledError, OSError):
                    await eof_task

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self._active_requests += 1
        self._last_activity = time.monotonic()
        try:
            raw_line = await asyncio.wait_for(reader.readline(), timeout=10.0)
            if not raw_line:
                return
            try:
                req = json.loads(raw_line.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                reply = {"ok": False, "error": {"code": ErrorCode.INVALID_ARGS.value, "message": "Invalid JSON"}}
                writer.write((json.dumps(reply) + "\n").encode("utf-8"))
                await writer.drain()
                return

            if not isinstance(req, dict) or not secrets.compare_digest(
                str(req.get("token") or ""), self._token
            ):
                reply = {"ok": False, "error": {"code": ErrorCode.EXECUTION_ABORTED.value, "message": "Unauthorized"}}
                writer.write((json.dumps(reply) + "\n").encode("utf-8"))
                await writer.drain()
                return

            method = str(req.get("method") or "").strip()
            params = req.get("params") if isinstance(req.get("params"), dict) else {}
            req_id = str(req.get("request_id") or "").strip()

            if req_id and req_id in self._recent_replies:
                cached = self._recent_replies[req_id]
                writer.write((json.dumps(cached, ensure_ascii=False) + "\n").encode("utf-8"))
                await writer.drain()
                return

            if method == "ping":
                reply = {
                    "ok": True,
                    "data": {
                        "running": True,
                        "profile": self._profile,
                        "pid": os.getpid(),
                        "transport": self._transport,
                        "port": self._bound_info.get("port"),
                        "socket_path": self._bound_info.get("socket_path"),
                        "started_at_utc": self._started_at_utc,
                    },
                }
            elif method == "daemon_shutdown":
                reply = {"ok": True, "data": {"stopping": True, "pid": os.getpid()}}
                writer.write((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
                await writer.drain()
                self._stop_event.set()
                return
            elif method in self._DISPATCHABLE_METHODS:
                reply = await self._await_rpc_with_disconnect(reader, method, params, req_id)
                if reply is None:
                    return
            else:
                reply = {"ok": False, "error": {"code": ErrorCode.INVALID_ARGS.value, "message": f"Unknown RPC method: {method}"}}

            self._last_activity = time.monotonic()
            writer.write((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
            await writer.drain()
            self._maybe_trigger_auto_exit(method, reply)
        except Exception:
            with suppress(Exception):
                err = {"ok": False, "error": {"code": ErrorCode.INTERNAL_ERROR.value, "message": "Daemon handler error"}}
                writer.write((json.dumps(err) + "\n").encode("utf-8"))
                await writer.drain()
        finally:
            self._active_requests = max(0, self._active_requests - 1)
            self._last_activity = time.monotonic()
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()

    async def serve_forever(self) -> None:
        if self._server is None:
            await self.start()
        if os.name != "nt":
            import signal

            loop = asyncio.get_running_loop()
            with suppress(NotImplementedError, ValueError, RuntimeError):
                loop.add_signal_handler(signal.SIGTERM, self._stop_event.set)
        try:
            await self._stop_event.wait()
        finally:
            await self.stop()

    async def stop(self) -> None:
        self._stop_event.set()
        if self._idle_task is not None and not self._idle_task.done():
            self._idle_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._idle_task
        self._idle_task = None
        if self._server is not None:
            self._server.close()
            with suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        with suppress(Exception):
            await self._service.close()
        _remove_daemon_files(self._service.paths, self._profile, expected_token=self._token)


async def ensure_daemon_running(
    paths: BrowserPaths,
    profile: str = "default",
    *,
    idle_timeout: float = 1800.0,
    wait_timeout: float = 5.0,
    auto_exit_on_stop: bool = False,
) -> dict[str, Any]:
    """Return existing live daemon metadata or spawn a detached background daemon process."""
    existing = await ping_daemon(paths, profile)
    if existing is not None:
        return {**existing, "started_new": False}

    cmd = [
        sys.executable,
        "-m",
        "oone_browser.daemon",
        "--profile",
        profile,
        "--data-dir",
        str(paths.root),
        "--idle-timeout",
        str(float(idle_timeout)),
    ]
    if auto_exit_on_stop:
        cmd.append("--auto-exit-on-stop")
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        try:
            subprocess.Popen(
                cmd,
                creationflags=_WIN32_DAEMON_FLAGS | _WIN32_BREAKAWAY,
                **popen_kwargs,
            )
        except OSError:
            subprocess.Popen(cmd, creationflags=_WIN32_DAEMON_FLAGS, **popen_kwargs)
    else:
        subprocess.Popen(cmd, start_new_session=True, **popen_kwargs)

    deadline = time.monotonic() + max(1.0, float(wait_timeout))
    while time.monotonic() < deadline:
        live = await ping_daemon(paths, profile, timeout=0.6)
        if live is not None:
            return {**live, "started_new": True}
        await asyncio.sleep(0.15)

    raise BrowserConnectionError(
        f"Timed out waiting for daemon startup for profile '{profile}'.",
        code=ErrorCode.DAEMON_UNAVAILABLE,
    )


_AUTO_DAEMON_CDP_METHODS: frozenset[str] = frozenset(
    {
        "start", "status", "show", "tabs", "select_tab", "close_tab",
        "navigate", "snapshot", "read", "screenshot",
        "click", "drag", "hover", "type_text", "press_key", "scroll", "batch",
        "upload", "downloads", "state_export", "state_import", "logs", "recipe_run",
    }
)


def is_auto_daemon_for_active_port_enabled(override: bool | None = None) -> bool:
    """Return True unless pytest or `OONE_BROWSER_NO_AUTO_DAEMON=1` disables DevToolsActivePort auto-daemon."""
    if override is not None:
        return bool(override)
    if os.getenv("IN_PYTEST") or os.getenv("PYTEST_CURRENT_TEST"):
        return False
    if os.getenv("OONE_BROWSER_NO_AUTO_DAEMON", "").strip().lower() in {"1", "true", "yes"}:
        return False
    return True


def _collect_active_port_candidates(
    paths: BrowserPaths, profile: str, *, method: str, params: dict[str, Any]
) -> list[tuple[str, int]]:
    from .session_manager import DEFAULT_USER_PROBE_PORTS, _normalize_cdp_http
    from .state_store import ProfileStateStore

    candidates: list[tuple[str, int]] = []
    seen_ports: set[int] = set()

    def _add(http_url: str, port_val: int) -> None:
        if port_val > 0 and port_val not in seen_ports:
            seen_ports.add(port_val)
            candidates.append((http_url, port_val))

    try:
        explicit_http, explicit_port = _normalize_cdp_http(params.get("cdp_http"), params.get("port"))
    except OoneBrowserError:
        return []
    if explicit_http and explicit_port:
        _add(explicit_http, explicit_port)
        return candidates
    db_path = paths.state_db_path(profile)
    if db_path.is_file():
        with suppress(OSError, ValueError):
            state = ProfileStateStore(db_path, profile=profile).load_state()
            if state.cdp_http and state.cdp_port > 0 and state.ownership != "managed":
                _add(state.cdp_http, state.cdp_port)
    if method == "start":
        for probe_port in DEFAULT_USER_PROBE_PORTS:
            _add(f"http://127.0.0.1:{probe_port}", probe_port)
    return candidates


async def target_uses_devtools_active_port(
    paths: BrowserPaths, profile: str, *, method: str, params: dict[str, Any]
) -> bool:
    """Zero-WS check for Chrome 136+ `chrome://inspect/#remote-debugging` (`DevToolsActivePort`) endpoints."""
    if method not in _AUTO_DAEMON_CDP_METHODS or bool(params.get("managed_only")):
        return False
    from urllib.parse import urlsplit

    from .core.cdp_http import discover_cdp_version, discover_devtools_active_port_ws_url

    for cand_http, cand_port in _collect_active_port_candidates(paths, profile, method=method, params=params):
        host = (urlsplit(cand_http).hostname or "127.0.0.1").lower()
        if host not in {"127.0.0.1", "localhost", "::1"} or not discover_devtools_active_port_ws_url(cand_port, host=host):
            continue
        with suppress(OoneBrowserError, OSError, TimeoutError):
            if (await discover_cdp_version(cand_http, timeout=0.8)).get("source") == "devtools_active_port":
                return True
    return False


def _profile_has_active_cdp_state(paths: BrowserPaths, profile: str) -> bool:
    db_path = paths.state_db_path(profile)
    if not db_path.is_file():
        return False
    from .state_store import ProfileStateStore

    with suppress(OSError, ValueError):
        state = ProfileStateStore(db_path, profile=profile).load_state()
        return bool(state.cdp_port > 0 or state.cdp_http)
    return False


async def maybe_ensure_daemon_for_profile(
    paths: BrowserPaths, profile: str, *, method: str, params: dict[str, Any], idle_timeout: float = 600.0
) -> bool:
    """Auto-start per-profile warm daemon on `start` or active CDP sessions for ~10x faster CLI calls."""
    if not is_auto_daemon_for_active_port_enabled() or method not in _AUTO_DAEMON_CDP_METHODS:
        return False
    if not (
        method == "start" or bool(params.get("port")) or bool(params.get("cdp_http")) or _profile_has_active_cdp_state(paths, profile)
    ):
        return False
    try:
        await ensure_daemon_running(paths, profile, idle_timeout=idle_timeout, auto_exit_on_stop=True)
        return True
    except (OoneBrowserError, OSError, TimeoutError):
        return False


async def maybe_ensure_daemon_for_active_port(
    paths: BrowserPaths, profile: str, *, method: str, params: dict[str, Any], idle_timeout: float = 1800.0
) -> bool:
    """Auto-start the per-profile warm daemon for Chrome 136+ one-click remote debugging so Allow is clicked once."""
    if not is_auto_daemon_for_active_port_enabled():
        return False
    if not await target_uses_devtools_active_port(paths, profile, method=method, params=params):
        return False
    try:
        await ensure_daemon_running(paths, profile, idle_timeout=idle_timeout, auto_exit_on_stop=True)
        return True
    except (OoneBrowserError, OSError, TimeoutError):
        return False


def _main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="oone-browser-daemon")
    p.add_argument("--profile", default="default")
    p.add_argument("--data-dir", default=None)
    p.add_argument("--idle-timeout", type=float, default=1800.0)
    p.add_argument("--auto-exit-on-stop", action="store_true")
    args = p.parse_args(argv)
    from .service import BrowserService

    svc = BrowserService(paths=BrowserPaths(data_dir=args.data_dir), keep_warm_sessions=True)
    srv = ProfileDaemonServer(svc, profile=args.profile, idle_timeout=args.idle_timeout, auto_exit_on_stop=bool(args.auto_exit_on_stop))
    with suppress(KeyboardInterrupt):
        asyncio.run(srv.serve_forever())
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
