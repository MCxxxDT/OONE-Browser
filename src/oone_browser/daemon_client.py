"""Stdlib-only synchronous daemon RPC fast-path for low-latency CLI forwarding.

Avoids importing `asyncio`, `pydantic`, `httpx`, or `websockets` when a per-profile
local daemon is already running, while preserving Issue #3's pre-dispatch vs
post-dispatch non-idempotency safety guarantees.
"""

from __future__ import annotations

from contextlib import suppress
import json
import os
from typing import TYPE_CHECKING, Any

from .command_registry import IDEMPOTENT_DAEMON_METHODS
from .errors import EXIT_CODE_BY_ERROR, ErrorCode
from .paths import BrowserPaths

if TYPE_CHECKING:
    import socket

_MAX_RPC_LINE_BYTES = 16 * 1024 * 1024


def exit_code_for_response_dict(resp: dict[str, Any]) -> int:
    """Resolve CLI process exit code from a raw CommandResponse JSON dict."""
    if resp.get("ok"):
        return 0
    err = resp.get("error")
    if isinstance(err, dict):
        raw_code = err.get("code")
        if raw_code is not None:
            with suppress(ValueError):
                return EXIT_CODE_BY_ERROR.get(ErrorCode(str(raw_code)), 20)
    return 20


def build_error_envelope_dict(
    command: str,
    profile: str,
    *,
    code: ErrorCode,
    message: str,
    recoverable: bool = True,
    details: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], int]:
    """Build a schema-compatible CommandResponse error dict without importing pydantic."""
    payload = {
        "ok": False,
        "command": command,
        "profile": profile,
        "data": None,
        "meta": {
            "visibility": "unknown",
            "ownership": "none",
            "paced_wait_seconds": 0.0,
            "consecutive_actions": 0,
            "next_recommended_cooldown_seconds": 0.0,
            "elapsed_ms": 0,
            "page_tab_count": 0,
            "window_count": 0,
            "new_tabs_opened": [],
            "resumed_from_pause": False,
            "main_world_fallback": False,
            "dialogs_handled": [],
        },
        "error": {
            "code": code.value,
            "message": message,
            "recoverable": recoverable,
            "details": dict(details or {}),
        },
    }
    return payload, EXIT_CODE_BY_ERROR.get(code, 20)


def _read_daemon_info_sync(paths: BrowserPaths, profile: str) -> dict[str, Any] | None:
    info_path = paths.daemon_info_path(profile)
    if not info_path.is_file():
        return None
    try:
        parsed = json.loads(info_path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) and parsed.get("token") else None
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _connect_daemon_socket(info: dict[str, Any], connect_timeout: float) -> socket.socket | None:
    import socket

    transport = str(info.get("transport") or "tcp")
    if transport == "uds" and hasattr(socket, "AF_UNIX"):
        sock_path = str(info.get("socket_path") or "")
        if not sock_path:
            return None
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(connect_timeout)
            sock.connect(sock_path)
            return sock
        except OSError:
            sock.close()
            return None

    host = str(info.get("host") or "127.0.0.1").strip()
    if host.lower() not in {"127.0.0.1", "localhost", "::1"}:
        return None
    port = int(info.get("port") or 0)
    if port <= 0:
        return None
    try:
        return socket.create_connection((host, port), timeout=connect_timeout)
    except OSError:
        return None


def _readline_bounded(sock: socket.socket, max_bytes: int = _MAX_RPC_LINE_BYTES) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            break
        nl = chunk.find(b"\n")
        if nl != -1:
            chunks.append(chunk[: nl + 1])
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValueError("Daemon reply exceeded maximum line size")
        chunks.append(chunk)
    return b"".join(chunks)


def _uncertain_reply_result(
    method: str,
    profile: str,
    req_id: str,
    reason: str,
    *,
    is_timeout: bool = False,
) -> tuple[dict[str, Any], int] | None:
    if method in IDEMPOTENT_DAEMON_METHODS:
        return None
    details: dict[str, Any] = {
        "request_dispatched": True,
        "request_id": req_id,
        "method": method,
        "retry_suppressed": True,
    }
    if is_timeout:
        details["timeout"] = True
    return build_error_envelope_dict(
        method,
        profile,
        code=ErrorCode.DAEMON_UNAVAILABLE,
        message=(
            f"{reason} Refusing automatic local re-execution to prevent duplicate "
            "non-idempotent actions; run `status`, `read`, or `snapshot` to verify state."
        ),
        recoverable=True,
        details=details,
    )


def try_daemon_forward_sync(
    paths: BrowserPaths,
    profile: str,
    method: str,
    params: dict[str, Any],
    *,
    timeout: float = 660.0,
    connect_timeout: float = 2.0,
    request_id: str | None = None,
) -> tuple[dict[str, Any], int] | None:
    """Forward a CLI service call to a warm local daemon using pure stdlib sockets.

    Returns `(response_dict, exit_code)` when handled (or safely refused on post-dispatch
    uncertainty), or `None` when no reachable daemon accepted the request so the caller
    can safely fall back to local async execution.
    """
    info = _read_daemon_info_sync(paths, profile)
    if info is None:
        return None
    sock = _connect_daemon_socket(info, connect_timeout)
    if sock is None:
        return None

    req_id = request_id or os.urandom(16).hex()
    req_bytes = (
        json.dumps(
            {
                "token": str(info["token"]),
                "request_id": req_id,
                "method": str(method),
                "params": dict(params or {}),
            },
            ensure_ascii=False,
        )
        + "\n"
    ).encode("utf-8")

    try:
        try:
            sock.settimeout(connect_timeout)
            sock.sendall(req_bytes)
        except OSError:
            return None

        try:
            sock.settimeout(timeout)
            raw_line = _readline_bounded(sock)
        except TimeoutError:
            return _uncertain_reply_result(
                method,
                profile,
                req_id,
                f"Timed out waiting for daemon reply to '{method}' after request was sent.",
                is_timeout=True,
            )
        except (OSError, ValueError) as exc:
            return _uncertain_reply_result(
                method,
                profile,
                req_id,
                f"Daemon connection interrupted after sending '{method}': {type(exc).__name__}: {exc}.",
            )
    finally:
        with suppress(OSError):
            sock.close()

    if not raw_line:
        return _uncertain_reply_result(
            method,
            profile,
            req_id,
            f"Daemon closed connection before replying to '{method}' after request was sent.",
        )

    try:
        reply = json.loads(raw_line.decode("utf-8", errors="replace"))
    except (json.JSONDecodeError, ValueError):
        return _uncertain_reply_result(
            method,
            profile,
            req_id,
            f"Invalid JSON reply from daemon for '{method}' after request was sent.",
        )

    if not isinstance(reply, dict):
        return _uncertain_reply_result(
            method,
            profile,
            req_id,
            f"Malformed non-object reply from daemon for '{method}'.",
        )

    if reply.get("ok") and isinstance(reply.get("response"), dict):
        resp_dict = reply["response"]
        return resp_dict, exit_code_for_response_dict(resp_dict)

    err_obj = reply.get("error") if isinstance(reply.get("error"), dict) else {}
    raw_code = str(err_obj.get("code") or ErrorCode.DAEMON_UNAVAILABLE.value)
    try:
        err_code = ErrorCode(raw_code)
    except ValueError:
        err_code = ErrorCode.DAEMON_UNAVAILABLE
    return build_error_envelope_dict(
        method,
        profile,
        code=err_code,
        message=str(err_obj.get("message") or f"Daemon rejected RPC call '{method}'."),
        recoverable=True,
        details={"daemon_reply_error": True, "method": method},
    )
