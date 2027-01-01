"""Cross-platform overlay IPC protocol, authenticated local UDP telemetry, and coordinate mapping."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
import json
import os
from pathlib import Path
import secrets
import socket
import sys
import threading
import time
from typing import Any, Literal

from ..paths import BrowserPaths

_OVERLAY_LOCKS_GUARD = threading.Lock()
_OVERLAY_THREAD_LOCKS: dict[str, threading.RLock] = {}
_OVERLAY_HELD_LOCKS = threading.local()

OverlayBackendKind = Literal["windows_win32", "macos_appkit", "linux_noop", "custom"]

DEFAULT_ACTION_LABELS: dict[str, str] = {
    "idle": "Agent 正在控制",
    "start": "正在连接浏览器",
    "navigate": "正在打开页面",
    "snapshot": "正在识别页面",
    "screenshot": "正在查看画面",
    "click": "正在点击目标",
    "drag": "正在拖拽目标",
    "move": "正在移动光标",
    "type": "正在输入文本",
    "key": "正在按键操作",
    "scroll": "正在滚动页面",
    "batch": "正在批量执行",
    "paused": "已由您接管（暂停中）",
    "aborted": "任务已终止",
}


@dataclass(frozen=True, slots=True)
class OverlayViewportRect:
    """Browser viewport metrics in CSS pixels plus devicePixelRatio for pixel-accurate cursor mapping."""

    width: float
    height: float
    device_scale_factor: float = 1.0


def is_overlay_capture_excluded() -> bool:
    """Default False so users can screenshot/record the overlay; CDP screenshots never see OS overlays.

    Set `OONE_BROWSER_OVERLAY_EXCLUDE_CAPTURE=1` (or `OONE_BROWSER_OVERLAY_CAPTURE_VISIBLE=0`)
    when running an external desktop-level computer-use agent that needs the overlay hidden.
    """
    opt_in = os.getenv("OONE_BROWSER_OVERLAY_EXCLUDE_CAPTURE", "").strip().lower()
    if opt_in in {"1", "true", "yes"}:
        return True
    if opt_in in {"0", "false", "no"}:
        return False
    legacy = os.getenv("OONE_BROWSER_OVERLAY_CAPTURE_VISIBLE", "").strip().lower()
    if legacy in {"0", "false", "no"}:
        return True
    return False


def resolve_overlay_hold_seconds(default: float = 15.0) -> float:
    """Post-command overlay hold window (overridable via `OONE_BROWSER_OVERLAY_HOLD_SECONDS`)."""
    raw = os.getenv("OONE_BROWSER_OVERLAY_HOLD_SECONDS", "").strip()
    if raw:
        with suppress(ValueError):
            return max(1.0, min(300.0, float(raw)))
    return max(1.0, min(300.0, float(default)))


def resolve_pause_wait_timeout(default: float = 45.0) -> float:
    """Default per-call pause-wait segment (overridable via `OONE_BROWSER_PAUSE_WAIT_TIMEOUT`).

    Defaults to 45s so external Coding Agent hosts with 60-120s shell/tool timeouts do not
    hard-kill an active wait; hosts with longer tool timeouts can pass `--pause-wait-timeout 600`
    or set `OONE_BROWSER_PAUSE_WAIT_TIMEOUT=600`.
    """
    raw = os.getenv("OONE_BROWSER_PAUSE_WAIT_TIMEOUT", "").strip()
    if raw:
        with suppress(ValueError):
            return max(1.0, min(3600.0, float(raw)))
    return max(1.0, min(3600.0, float(default)))


def resolve_cursor_hold_seconds(default: float = 6.0) -> float:
    """Post-action floating cursor hold window (overridable via `OONE_BROWSER_CURSOR_HOLD_SECONDS`)."""
    raw = os.getenv("OONE_BROWSER_CURSOR_HOLD_SECONDS", "").strip()
    if raw:
        with suppress(ValueError):
            return max(0.5, min(60.0, float(raw)))
    return max(0.5, min(60.0, float(default)))


class OverlayCursorHold:
    """Keep the floating Agent cursor visible briefly after actions with a smooth fade-out."""

    def __init__(self, *, hold_seconds: float = 6.0, fade_seconds: float = 1.5) -> None:
        self._default_hold = max(0.5, float(hold_seconds))
        self._fade_seconds = max(0.1, min(float(fade_seconds), self._default_hold * 0.5))
        self._visible: bool = False
        self._hold_until: float = 0.0

    @property
    def visible(self) -> bool:
        return self._visible

    def on_cursor(self, now_mono: float) -> None:
        """Show cursor at full opacity and refresh its post-action hold deadline."""
        self._visible = True
        self._hold_until = max(self._hold_until, now_mono + self._default_hold)

    def on_lease_release(self, now_mono: float, *, hold_seconds: float) -> None:
        """Keep the last cursor visible briefly after command completion instead of wiping immediately."""
        if not self._visible:
            return
        eff = min(max(0.0, float(hold_seconds)), self._default_hold)
        if eff <= 0.0:
            self.hide()
            return
        self._hold_until = now_mono + eff

    def hide(self) -> None:
        self._visible = False
        self._hold_until = 0.0

    def alpha(self, now_mono: float) -> float:
        """Return current cursor opacity in [0.0, 1.0], automatically hiding once the hold expires."""
        if not self._visible:
            return 0.0
        remaining = self._hold_until - now_mono
        if remaining <= 0.0:
            self._visible = False
            self._hold_until = 0.0
            return 0.0
        if remaining >= self._fade_seconds:
            return 1.0
        return max(0.0, min(1.0, remaining / self._fade_seconds))


class OverlayVisibilityLease:
    """Active-lease visibility state machine so overlays appear ONLY while an Agent controls or awaits handoff."""

    def __init__(self, *, initial_hold_seconds: float = 4.0, now_mono: float = 0.0) -> None:
        self._active_until: float = 0.0
        self._waiting_until: float = 0.0
        self._confirmed_waiting_until: float = 0.0
        self._handoff_until: float = 0.0
        self._hold_until: float = now_mono + max(0.0, float(initial_hold_seconds)) if initial_hold_seconds > 0 else 0.0
        self._last_activity_mono: float = now_mono

    def on_lease(
        self,
        now_mono: float,
        *,
        active: bool,
        waiting: bool = False,
        ttl_seconds: float = 90.0,
        hold_seconds: float = 4.0,
        confirmed: bool = True,
    ) -> None:
        self._last_activity_mono = now_mono
        if active:
            self._active_until = max(self._active_until, now_mono + max(1.0, float(ttl_seconds)))
            self._waiting_until = 0.0
            self._confirmed_waiting_until = 0.0
            self._handoff_until = 0.0
            self._hold_until = max(self._hold_until, now_mono + max(0.0, float(hold_seconds)))
        elif waiting:
            self._active_until = 0.0
            self._handoff_until = 0.0
            until = now_mono + max(1.0, float(ttl_seconds))
            self._waiting_until = max(self._waiting_until, until)
            if confirmed:
                self._confirmed_waiting_until = max(self._confirmed_waiting_until, until)
            self._hold_until = 0.0
        else:
            self._active_until = 0.0
            self._waiting_until = 0.0
            self._confirmed_waiting_until = 0.0
            self._handoff_until = 0.0
            self._hold_until = now_mono + max(0.0, float(hold_seconds)) if hold_seconds > 0 else 0.0

    def on_handoff_resume(self, now_mono: float, *, grace_seconds: float = 6.0) -> bool:
        """Transition from paused -> running honestly: short handoff grace ONLY if a live waiter was confirmed."""
        had_waiter = self.has_confirmed_waiter(now_mono)
        self._last_activity_mono = now_mono
        self._active_until = 0.0
        self._waiting_until = 0.0
        self._confirmed_waiting_until = 0.0
        self._hold_until = 0.0
        self._handoff_until = (now_mono + max(1.0, float(grace_seconds))) if had_waiter else 0.0
        return had_waiter

    def on_activity(self, now_mono: float, *, hold_seconds: float = 5.0) -> None:
        """Keep overlay visible briefly on cursor/action telemetry and auto-hide once quiet."""
        self._last_activity_mono = now_mono
        self._handoff_until = 0.0
        self._hold_until = max(self._hold_until, now_mono + max(0.5, float(hold_seconds)))

    def is_active(self, now_mono: float) -> bool:
        return now_mono < self._active_until or now_mono < self._hold_until

    def is_waiting(self, now_mono: float) -> bool:
        return now_mono < self._waiting_until

    def has_confirmed_waiter(self, now_mono: float) -> bool:
        return now_mono < self._confirmed_waiting_until

    def is_handoff(self, now_mono: float) -> bool:
        return now_mono < self._handoff_until

    def is_visible(self, now_mono: float) -> bool:
        return self.is_active(now_mono) or self.is_waiting(now_mono) or self.is_handoff(now_mono)

    def is_paused_visible(self, now_mono: float) -> bool:
        """Show paused takeover pill ONLY while a live Agent/grace heartbeat is active (no zombie frame)."""
        return self.is_waiting(now_mono)

    def is_takeover_armed(self, now_mono: float) -> bool:
        """Only intercept user clicks / double-Esc while an Agent is actually controlling the browser."""
        return self.is_active(now_mono)

    def should_auto_exit(self, now_mono: float, *, idle_exit_seconds: float = 900.0) -> bool:
        if self.is_visible(now_mono):
            return False
        return (now_mono - self._last_activity_mono) >= max(30.0, float(idle_exit_seconds))


class DoubleEscapeDetector:
    """Edge-triggered double-Escape emergency-stop detector (ignores held-key repeats and single Esc)."""

    def __init__(self, *, window_seconds: float = 0.8) -> None:
        self._window_seconds = max(0.2, float(window_seconds))
        self._was_down: bool = False
        self._first_press_mono: float | None = None

    def reset(self) -> None:
        self._was_down = False
        self._first_press_mono = None

    def feed(self, is_down: bool, now_mono: float) -> bool:
        """Feed live key state; returns True only on the second distinct press within `window_seconds`."""
        pressed = bool(is_down)
        if not pressed:
            self._was_down = False
            if self._first_press_mono is not None and (now_mono - self._first_press_mono) > self._window_seconds:
                self._first_press_mono = None
            return False

        if self._was_down:
            # Key is still held down (repeat); never count as a second tap.
            return False

        self._was_down = True
        if self._first_press_mono is not None and (now_mono - self._first_press_mono) <= self._window_seconds:
            self._first_press_mono = None
            return True
        self._first_press_mono = now_mono
        return False


def css_to_physical_viewport_offset(
    css_x: float,
    css_y: float,
    *,
    client_left: int,
    client_top: int,
    client_width: int,
    client_height: int,
    viewport_width: float,
    viewport_height: float,
    device_scale_factor: float = 1.0,
) -> tuple[float, float]:
    """Map CDP CSS viewport coordinates into OS physical screen coordinates without hardcoded toolbar heights.

    Chrome renders the web viewport flush against the bottom of the client area (below the tab bar,
    omnibox, and optional bookmarks bar), so `client_bottom - viewport_height * dpr` locates the exact
    top of the web page regardless of bookmarks-bar visibility or display scaling.
    """
    dpr = max(0.5, float(device_scale_factor or 1.0))
    vp_phys_h = max(0.0, float(viewport_height) * dpr)
    vp_phys_w = max(0.0, float(viewport_width) * dpr)

    if vp_phys_h > 0 and vp_phys_h <= float(client_height) + 4.0:
        content_top = float(client_top + client_height) - vp_phys_h
    else:
        # Fallback if viewport height was not yet reported.
        content_top = float(client_top) + min(110.0 * dpr, float(client_height) * 0.18)

    if vp_phys_w > 0 and vp_phys_w <= float(client_width) + 4.0:
        content_left = float(client_left)
    else:
        content_left = float(client_left)

    screen_x = content_left + float(css_x) * dpr
    screen_y = content_top + float(css_y) * dpr
    # Clamp strictly within the client rect so the visual cursor never escapes the browser frame.
    max_x = float(client_left + max(1, client_width) - 1)
    max_y = float(client_top + max(1, client_height) - 1)
    screen_x = max(float(client_left), min(max_x, screen_x))
    screen_y = max(float(client_top), min(max_y, screen_y))
    return (round(screen_x, 1), round(screen_y, 1))


def read_overlay_info(paths: BrowserPaths, profile: str = "default") -> dict[str, Any] | None:
    """Read persisted `<profile>/overlay.json` metadata if present and valid."""
    info_path = paths.overlay_info_path(profile)
    if not info_path.is_file():
        return None
    try:
        parsed = json.loads(info_path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        return None


def _get_pid_start_time_darwin(pid: int) -> int | None:
    """Return an O(1) microsecond process start timestamp via Darwin libproc `PROC_PIDTBSDINFO`."""
    import ctypes
    import struct

    try:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        proc_pidinfo = lib.proc_pidinfo
        proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        proc_pidinfo.restype = ctypes.c_int
        # Darwin <sys/proc_info.h>: PROC_PIDTBSDINFO == 3, sizeof(struct proc_bsdinfo) == 136;
        # pbi_status @ 4 (SZOMB == 5), pbi_pid @ 12, pbi_start_tvsec @ 120, pbi_start_tvusec @ 128.
        buf = ctypes.create_string_buffer(136)
        if proc_pidinfo(int(pid), 3, 0, buf, 136) < 136:
            return None
        pbi_status, _pbi_xstatus, pbi_pid = struct.unpack_from("=III", buf.raw, 4)
        if pbi_pid != int(pid) or pbi_status == 5:
            return None
        sec, usec = struct.unpack_from("=QQ", buf.raw, 120)
        val = int(sec) * 1_000_000 + int(usec)
        return val if val > 0 else None
    except (OSError, AttributeError, ValueError, struct.error):
        return None


def get_pid_start_time(pid: int) -> int | None:
    """Return an O(1) OS-specific process creation/start timestamp token (Windows / macOS / Linux)."""
    if pid <= 0:
        return None
    if os.name == "nt":
        from .win32_gdiplus import get_pid_start_time_win32

        return get_pid_start_time_win32(pid)
    if sys.platform == "darwin":
        return _get_pid_start_time_darwin(pid)
    stat_path = Path(f"/proc/{int(pid)}/stat")
    try:
        raw = stat_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    rparen = raw.rfind(")")
    if rparen < 0:
        return None
    fields = raw[rparen + 1 :].split()
    if len(fields) <= 19 or fields[0] in {"Z", "X"}:
        return None
    try:
        val = int(fields[19])
        return val if val > 0 else None
    except ValueError:
        return None


def _is_pid_running_os(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        from .win32_gdiplus import is_pid_alive_win32

        return is_pid_alive_win32(pid)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        # Both ProcessLookupError (dead) and PermissionError (foreign UID) mean it is not our overlay helper.
        return False


def _cleanup_stale_overlay(paths: BrowserPaths, profile: str, info: dict[str, Any], *, enabled: bool) -> None:
    if enabled:
        tok = str(info.get("token") or "")
        remove_overlay_info(paths, profile, expected_token=tok or None)


def _parse_positive_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(raw)
        return val if val > 0 else None
    except (TypeError, ValueError):
        return None


def is_overlay_process_alive(
    paths: BrowserPaths,
    profile: str = "default",
    *,
    pid_identity_fn: Any = None,
    cleanup_stale: bool = True,
) -> dict[str, Any] | None:
    """Fast (<0.1ms, zero-UDP) liveness + PID-reuse-safe identity check of the recorded overlay helper."""
    info = read_overlay_info(paths, profile)
    if not info:
        return None
    pid = _parse_positive_int(info.get("pid"))
    if pid is None:
        _cleanup_stale_overlay(paths, profile, info, enabled=cleanup_stale)
        return None

    recorded_start = _parse_positive_int(info.get("pid_start_time"))
    if recorded_start is not None:
        cur_start = get_pid_start_time(pid)
        if cur_start is not None:
            if cur_start == recorded_start:
                return info
            _cleanup_stale_overlay(paths, profile, info, enabled=cleanup_stale)
            return None
        if os.name == "nt":
            _cleanup_stale_overlay(paths, profile, info, enabled=cleanup_stale)
            return None

    if not _is_pid_running_os(pid):
        _cleanup_stale_overlay(paths, profile, info, enabled=cleanup_stale)
        return None

    from ..core.window_host import verify_pid_matches_overlay

    if not verify_pid_matches_overlay(pid, profile, identity_fn=pid_identity_fn):
        _cleanup_stale_overlay(paths, profile, info, enabled=cleanup_stale)
        return None
    return info


@contextmanager
def acquire_overlay_start_lock(
    paths: BrowserPaths,
    profile: str = "default",
    *,
    timeout: float = 6.0,
) -> Iterator[None]:
    """Re-entrant per-profile in-process + cross-process lock serializing overlay helper launches."""
    from ..state_store import CrossProcessFileLock

    lock_path = paths.overlay_lock_path(profile)
    lock_key = str(lock_path.resolve())
    held: set[str] | None = getattr(_OVERLAY_HELD_LOCKS, "keys", None)
    if held is None:
        held = set()
        _OVERLAY_HELD_LOCKS.keys = held
    if lock_key in held:
        yield
        return

    with _OVERLAY_LOCKS_GUARD:
        tlock = _OVERLAY_THREAD_LOCKS.get(lock_key)
        if tlock is None:
            tlock = threading.RLock()
            _OVERLAY_THREAD_LOCKS[lock_key] = tlock

    with tlock:
        with CrossProcessFileLock(lock_path, timeout=timeout, poll_interval=0.04).acquire_sync():
            held.add(lock_key)
            try:
                yield
            finally:
                held.discard(lock_key)


def write_overlay_info(paths: BrowserPaths, profile: str, payload: dict[str, Any]) -> Path:
    """Atomically write `<profile>/overlay.json` with 0600 permissions on creation."""
    info_path = paths.overlay_info_path(profile)
    info_path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    tmp_path = info_path.with_name(f".{info_path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | int(getattr(os, "O_NOFOLLOW", 0))
    fd = os.open(str(tmp_path), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
        if os.name != "nt":
            with suppress(OSError):
                os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, info_path)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    return info_path


def remove_overlay_info(
    paths: BrowserPaths,
    profile: str,
    *,
    expected_token: str | None = None,
) -> None:
    """Remove `<profile>/overlay.json` only if it matches `expected_token` (or unconditionally if None)."""
    info_path = paths.overlay_info_path(profile)
    if expected_token is not None:
        current = read_overlay_info(paths, profile)
        if current and current.get("token") != expected_token:
            return
    with suppress(OSError):
        info_path.unlink(missing_ok=True)


def send_overlay_udp(
    info: dict[str, Any],
    event_type: str,
    payload: dict[str, Any] | None = None,
) -> bool:
    """Fire-and-forget authenticated loopback UDP update (<0.1ms, never blocks automation)."""
    try:
        port = int(info.get("udp_port") or 0)
        token = str(info.get("token") or "")
        if port <= 0 or not token:
            return False
        packet = {
            "token": token,
            "type": str(event_type),
            "ts": time.monotonic(),
            **(payload or {}),
        }
        raw = json.dumps(packet, ensure_ascii=False).encode("utf-8")
        if len(raw) > 8192:
            return False
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.sendto(raw, ("127.0.0.1", port))
            return True
        finally:
            sock.close()
    except (OSError, ValueError, TypeError):
        return False


def probe_overlay_udp(
    paths: BrowserPaths,
    profile: str = "default",
    *,
    timeout: float = 0.6,
) -> tuple[dict[str, Any] | None, str | None]:
    """Synchronously probe the running overlay helper via loopback UDP and return `(live_state, error_reason)`."""
    info = read_overlay_info(paths, profile)
    if not info:
        return None, "no_overlay_info"
    port = int(info.get("udp_port") or 0)
    token = str(info.get("token") or "")
    if port <= 0 or not token:
        return None, "invalid_overlay_info"

    total_timeout = max(0.1, float(timeout))
    attempts = 2 if total_timeout >= 0.25 else 1
    per_attempt = total_timeout / attempts

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        try:
            sock.bind(("127.0.0.1", 0))
        except OSError as exc:
            return None, f"bind_error:{type(exc).__name__}:{exc}"

        req = json.dumps({"token": token, "type": "ping"}).encode("utf-8")
        last_error = f"recv_timeout:{total_timeout:.2f}s"

        for _ in range(attempts):
            sock.settimeout(per_attempt)
            try:
                sock.sendto(req, ("127.0.0.1", port))
            except OSError as exc:
                return None, f"sendto_error:{type(exc).__name__}:{exc}"
            try:
                data, _addr = sock.recvfrom(8192)
            except TimeoutError:
                last_error = f"recv_timeout:{total_timeout:.2f}s"
                continue
            except OSError as exc:
                return None, f"recv_error:{type(exc).__name__}:{exc}"

            try:
                reply = json.loads(data.decode("utf-8", errors="replace"))
            except (json.JSONDecodeError, ValueError) as exc:
                return None, f"invalid_reply:{type(exc).__name__}"
            if isinstance(reply, dict) and reply.get("ok"):
                merged = dict(info)
                merged.pop("token", None)
                if isinstance(reply.get("state"), dict):
                    merged.update(reply["state"])
                merged["running"] = True
                return merged, None
            return None, "invalid_reply:not_ok"

        return None, last_error
    finally:
        sock.close()


def ping_overlay_udp(
    paths: BrowserPaths,
    profile: str = "default",
    *,
    timeout: float = 0.6,
) -> dict[str, Any] | None:
    """Synchronously ping the running overlay helper via loopback UDP and return its live state."""
    live, _err = probe_overlay_udp(paths, profile, timeout=timeout)
    return live


def stop_overlay_udp(
    paths: BrowserPaths,
    profile: str = "default",
    *,
    wait_seconds: float = 1.5,
    pid_identity_fn: Any = None,
) -> dict[str, Any]:
    """Request clean shutdown of the profile's overlay helper and clean stale metadata if dead."""
    info = read_overlay_info(paths, profile)
    if not info:
        return {"stopped": False, "was_running": False}
    token = str(info.get("token") or "")
    was_alive = ping_overlay_udp(paths, profile, timeout=0.4) is not None
    if not was_alive:
        remove_overlay_info(paths, profile, expected_token=token)
        return {"stopped": False, "was_running": False, "cleaned_stale": True}

    send_overlay_udp(info, "stop", {})
    deadline = time.monotonic() + max(0.3, float(wait_seconds))
    while time.monotonic() < deadline:
        if ping_overlay_udp(paths, profile, timeout=0.15) is None:
            remove_overlay_info(paths, profile, expected_token=token)
            return {"stopped": True, "was_running": True, "pid": info.get("pid")}
        time.sleep(0.08)

    # Best-effort hard kill ONLY if PID identity still matches OONE's overlay helper (never kill reused PIDs!).
    pid = int(info.get("pid") or 0)
    forced_killed = False
    skipped_unverified = False
    if pid > 0:
        from ..core.window_host import verify_pid_matches_overlay

        if verify_pid_matches_overlay(pid, profile, identity_fn=pid_identity_fn):
            with suppress(Exception):
                import signal

                os.kill(pid, signal.SIGTERM)
                forced_killed = True
        else:
            skipped_unverified = True
    remove_overlay_info(paths, profile, expected_token=token)
    result: dict[str, Any] = {
        "stopped": forced_killed or not skipped_unverified,
        "was_running": True,
        "pid": pid,
        "forced": forced_killed,
    }
    if skipped_unverified:
        result["skipped_unverified_pid"] = pid
    return result
