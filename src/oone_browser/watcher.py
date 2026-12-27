"""Generic zero-LLM page state change watcher with debounce, scoping, health alerts, and callbacks."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Collection
from contextlib import suppress
import inspect
import json
import os
import shlex
import subprocess
from typing import Any
from uuid import uuid4

from .core.clock import Clock, DEFAULT_CLOCK, ensure_utc
from .core.redaction import redact_text, redact_url
from .core.transport import RawCdpSession
from .errors import BrowserConnectionError, ErrorCode, InvalidArgsError, OoneBrowserError, TargetNotFoundError
from .hooks import (
    ActionEvent,
    CompositeEventObserver,
    ControlGate,
    enforce_control_gate,
)
from .models import WatchEvent
from .state_store import ProfileStateStore
from .watcher_filters import (
    build_watch_digest_js,
    compile_title_regex,
    compute_redacted_region_diff,
    detect_generic_health_signals,
    extract_title_match,
    is_generic_auth_url,
    matches_ws_frame_filters,
    normalize_string_filters,
    parse_overflow_mode,
)

VALID_WATCH_MODES = frozenset({"nav", "title", "dom_digest", "network"})


def parse_watch_modes(raw: str | Collection[str] | None) -> tuple[str, ...]:
    if raw is None:
        return ("nav", "title", "dom_digest")
    items = [p.strip().lower() for p in (raw.split(",") if isinstance(raw, str) else raw) if p and p.strip()]
    if not items:
        raise InvalidArgsError("At least one watch mode must be specified.")
    invalid = [m for m in items if m not in VALID_WATCH_MODES]
    if invalid:
        raise InvalidArgsError(
            f"Unsupported watch modes: {invalid}; valid modes are {sorted(VALID_WATCH_MODES)}."
        )
    deduped: list[str] = []
    for m in items:
        if m not in deduped:
            deduped.append(m)
    return tuple(deduped)


def parse_exec_argv(
    *,
    exec_cmd: str | None = None,
    exec_json: str | None = None,
) -> list[str] | None:
    """Parse external callback command either from explicit JSON argv array or shell-style string."""
    if exec_cmd and exec_json:
        raise InvalidArgsError("Specify only one of --exec or --exec-json.")
    if exec_json:
        try:
            parsed = json.loads(exec_json)
        except json.JSONDecodeError as exc:
            raise InvalidArgsError(f"Invalid --exec-json array: {exc}") from exc
        if not isinstance(parsed, list) or not parsed or not all(isinstance(x, str) and x for x in parsed):
            raise InvalidArgsError("--exec-json must be a non-empty JSON array of strings.")
        return list(parsed)
    if exec_cmd:
        argv = shlex.split(exec_cmd, posix=(os.name != "nt"))
        if not argv:
            raise InvalidArgsError("--exec command must be non-empty.")
        return argv
    return None


async def run_external_callback(
    argv: list[str],
    event: WatchEvent,
    *,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Invoke external callback command cleanly via exec argv without shell injection."""
    env = dict(os.environ)
    env["OONE_BROWSER_EVENT_ID"] = event.event_id
    env["OONE_BROWSER_EVENT_KIND"] = event.event_kind
    env["OONE_BROWSER_PROFILE"] = event.profile
    env["OONE_BROWSER_CDP_PORT"] = str(event.cdp_port)
    env["OONE_BROWSER_TARGET_ID"] = event.target_id
    env["OONE_BROWSER_SOURCES"] = ",".join(event.sources)

    exec_kwargs: dict[str, Any] = {
        "stdin": asyncio.subprocess.PIPE,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "env": env,
    }
    if os.name == "nt":
        exec_kwargs["creationflags"] = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))

    proc = await asyncio.create_subprocess_exec(*argv, **exec_kwargs)
    payload_bytes = (event.model_dump_json() + "\n").encode("utf-8")
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(payload_bytes), timeout=timeout)
    except TimeoutError:
        with suppress(ProcessLookupError):
            proc.kill()
        with suppress(Exception):
            await proc.communicate()
        raise OoneBrowserError(
            ErrorCode.WATCH_CALLBACK_FAILED,
            f"Watch callback timed out after {timeout}s.",
            details={"argv0": argv[0]},
            recoverable=True,
        )
    return {
        "returncode": int(proc.returncode or 0),
        "stdout_bytes": len(stdout_b or b""),
        "stderr_preview": redact_text((stderr_b or b"").decode("utf-8", errors="replace")[:240]),
    }


class PageChangeWatcher:
    """Generic zero-LLM page state change watcher with scoping, WS filtering, queueing, and health alerts."""

    def __init__(
        self,
        session: RawCdpSession,
        store: ProfileStateStore,
        *,
        profile: str = "default",
        cdp_port: int = 0,
        modes: Collection[str] = ("nav", "title", "dom_digest"),
        url_contains: str = "",
        ws_url_contains: str = "",
        payload_contains: str | Collection[str] | None = None,
        payload_exclude: str | Collection[str] | None = None,
        min_bytes: int = 64,
        region: str | list[float] | dict[str, Any] | None = None,
        selector: str = "",
        title_regex: str | None = None,
        include_region_diff: bool = False,
        overflow: str = "coalesce",
        max_queue_size: int = 32,
        keep_alive: bool = False,
        keep_alive_interval_seconds: float = 45.0,
        detect_health: bool | None = None,
        debounce_seconds: float = 1.5,
        min_interval_seconds: float = 5.0,
        poll_interval_seconds: float = 2.0,
        quiet_tail_seconds: float = 2.0,
        suppress_during_callback: bool = True,
        on_event: Callable[[WatchEvent], Awaitable[Any] | Any] | None = None,
        on_health_event: Callable[[WatchEvent], Awaitable[Any] | Any] | None = None,
        observer: CompositeEventObserver | None = None,
        control_gate: ControlGate | None = None,
        clock: Clock | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._session = session
        self._store = store
        self._profile = profile
        self._cdp_port = int(cdp_port)
        self._modes = parse_watch_modes(modes)
        self._url_contains = str(url_contains or "")
        self._ws_url_contains = str(ws_url_contains or "")
        self._payload_contains = normalize_string_filters(payload_contains)
        self._payload_exclude = normalize_string_filters(payload_exclude)
        self._min_bytes = max(0, int(min_bytes))
        self._title_regex = compile_title_regex(title_regex)
        self._include_region_diff = bool(include_region_diff)
        self._overflow = parse_overflow_mode(overflow)
        self._max_queue_size = max(1, min(500, int(max_queue_size)))
        self._keep_alive = bool(keep_alive)
        self._keep_alive_interval_seconds = max(0.5, float(keep_alive_interval_seconds))
        self._detect_health = (
            bool(detect_health) if detect_health is not None else bool(on_health_event is not None or keep_alive)
        )
        self._digest_js, self._region, self._selector = build_watch_digest_js(
            region=region,
            selector=selector,
            include_excerpt=self._include_region_diff,
            detect_health=self._detect_health,
        )

        self._debounce_seconds = max(0.0, float(debounce_seconds))
        self._min_interval_seconds = max(0.0, float(min_interval_seconds))
        self._poll_interval_seconds = max(0.05, float(poll_interval_seconds))
        self._quiet_tail_seconds = max(0.0, float(quiet_tail_seconds))
        self._suppress_during_callback = bool(suppress_during_callback)
        self._on_event = on_event
        self._on_health_event = on_health_event
        self._observer = observer or CompositeEventObserver()
        self._control_gate = control_gate
        self._clock: Clock = clock or DEFAULT_CLOCK
        self._sleep_fn = sleep_fn

        self._running = False
        self._stop_event = asyncio.Event()
        self._events_emitted = 0
        self._health_events_emitted = 0
        self._last_emitted_mono: float | None = None
        self._last_keepalive_mono: float = float(self._clock.monotonic())
        self._was_suppressed = False

        self._baseline_url = ""
        self._baseline_title = ""
        self._baseline_digest = ""
        self._baseline_excerpt = ""
        self._baseline_is_auth = False
        self._observed_title = ""
        self._observed_title_match: str | None = None
        self._observed_digest = ""
        self._active_health_states: set[str] = set()
        self._disconnect_notified = False

        self._pending_sources: set[str] = set()
        self._pending_details: dict[str, Any] = {}
        self._event_queue: deque[tuple[list[str], dict[str, Any]]] = deque()
        self._dropped_queued_events = 0
        self._debounce_task: asyncio.Task[None] | None = None
        self._dispatch_task: asyncio.Task[None] | None = None
        self._dispatch_error: BaseException | None = None
        self._recheck_needed = False

        self._ws_urls: dict[str, str] = {}
        self._http_urls: dict[str, str] = {}
        self._unsub_events: Callable[[], None] | None = None
        self._unsub_inv: Callable[[], None] | None = None
        self._unsub_attach: Callable[[], None] | None = None
        self._reattach_tasks: set[asyncio.Task[None]] = set()
        self._max_events: int | None = None

    @property
    def events_emitted(self) -> int:
        return self._events_emitted

    @property
    def health_events_emitted(self) -> int:
        return self._health_events_emitted

    @property
    def disconnect_notified(self) -> bool:
        return self._disconnect_notified

    async def _sample_page_digest(self) -> dict[str, Any] | None:
        if not self._session.is_connected or not self._session.sid:
            return None
        try:
            raw = await self._session.evaluate_isolated(self._digest_js, await_promise=False, timeout=3.0)
            parsed = json.loads(raw) if isinstance(raw, str) else None
            if isinstance(parsed, dict):
                return parsed
        except (OoneBrowserError, OSError, TimeoutError, json.JSONDecodeError, ValueError, TypeError):
            return None
        return None

    async def refresh_baseline(self) -> None:
        """Silently refresh URL/title/digest baseline without firing any event."""
        snap = await self._sample_page_digest()
        if snap is None:
            return
        if snap.get("selector_invalid"):
            raise InvalidArgsError(f"Invalid CSS --selector expression: {self._selector!r}")
        self._baseline_url = str(snap.get("url") or "")
        self._baseline_title = str(snap.get("title") or "")
        self._baseline_digest = str(snap.get("digest") or "")
        self._baseline_excerpt = redact_text(str(snap.get("excerpt") or "")) if self._include_region_diff else ""
        self._baseline_is_auth = is_generic_auth_url(self._baseline_url)
        self._observed_title = self._baseline_title
        self._observed_title_match = extract_title_match(self._title_regex, self._baseline_title)
        self._observed_digest = self._baseline_digest

    def _is_suppressed(self) -> bool:
        suppressed, _ = self._store.is_suppressed_now()
        return suppressed

    def _build_health_event(self, health_kind: str, details: dict[str, Any] | None = None) -> WatchEvent:
        return WatchEvent(
            event_id=uuid4().hex[:12],
            event_kind="health",
            profile=self._profile,
            cdp_port=self._cdp_port,
            target_id=str(self._session.tab_id or ""),
            sources=[health_kind],
            url=redact_url(self._baseline_url),
            title=redact_text(self._baseline_title),
            previous_title=redact_text(self._baseline_title),
            digest_changed=False,
            occurred_at_utc=ensure_utc(self._clock.now()).isoformat(),
            details=dict(details or {}),
        )

    async def _emit_health_event(self, health_kind: str, details: dict[str, Any] | None = None) -> None:
        if health_kind == "cdp_disconnected":
            self._disconnect_notified = True
        ev = self._build_health_event(health_kind, details)
        self._health_events_emitted += 1
        await self._observer.emit(
            ActionEvent(event_type=f"watch.health.{health_kind}", profile=self._profile, command="watch", ok=True)
        )
        if self._on_health_event is not None:
            res = self._on_health_event(ev)
            if inspect.isawaitable(res):
                await res

    def _schedule_signal(self, source: str, details: dict[str, Any] | None = None) -> None:
        """Queue a change source and reset the debounce timer WITHOUT cancelling active dispatch."""
        if not self._running:
            return
        if self._is_suppressed():
            self._was_suppressed = True
            return

        self._pending_sources.add(source)
        if details:
            self._pending_details.update(details)

        if self._debounce_task is not None and not self._debounce_task.done():
            self._debounce_task.cancel()
        self._debounce_task = asyncio.create_task(self._debounce_fire())

    def _on_dispatch_done(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self._dispatch_error = exc
            self._running = False
            self._stop_event.set()

    def _enqueue_pending_for_queue_mode(self) -> None:
        if not self._pending_sources:
            return
        item = (sorted(self._pending_sources), dict(self._pending_details))
        self._pending_sources.clear()
        self._pending_details.clear()
        if len(self._event_queue) >= self._max_queue_size:
            self._event_queue.popleft()
            self._dropped_queued_events += 1
        self._event_queue.append(item)

    async def _debounce_fire(self) -> None:
        try:
            if self._debounce_seconds > 0:
                await self._sleep_fn(self._debounce_seconds)
            if not self._running:
                return
            if self._overflow == "queue":
                self._enqueue_pending_for_queue_mode()
            if self._dispatch_task is not None and not self._dispatch_task.done():
                self._recheck_needed = True
                return
            self._dispatch_task = asyncio.create_task(self._drain_dispatch())
            self._dispatch_task.add_done_callback(self._on_dispatch_done)
        except asyncio.CancelledError:
            return

    def _clear_pending_suppressed(self) -> None:
        self._pending_sources.clear()
        self._pending_details.clear()
        self._event_queue.clear()
        self._was_suppressed = True

    async def _wait_dispatch_window(self) -> bool:
        """Wait for min_interval if needed; return False if stopped or suppressed."""
        if self._is_suppressed():
            self._clear_pending_suppressed()
            return False
        now_mono = float(self._clock.monotonic())
        if self._last_emitted_mono is not None and self._min_interval_seconds > 0:
            wait_left = self._min_interval_seconds - (now_mono - self._last_emitted_mono)
            if wait_left > 0:
                await self._sleep_fn(wait_left)
                if not self._running:
                    return False
                if self._is_suppressed():
                    self._clear_pending_suppressed()
                    return False
        return True

    async def _invoke_event_callback(self, event: WatchEvent) -> None:
        lease_id: str | None = None
        if self._suppress_during_callback:
            lease_id = self._store.acquire_suppression_lease(reason="watch_callback", ttl_seconds=180.0)
        try:
            if self._on_event is not None:
                res = self._on_event(event)
                if inspect.isawaitable(res):
                    await res
        finally:
            if lease_id is not None:
                self._store.release_suppression_lease(lease_id, trailing_seconds=self._quiet_tail_seconds)
                self._was_suppressed = True

    def _pop_next_dispatch_item(self) -> tuple[list[str], dict[str, Any]] | None:
        if self._overflow == "queue":
            if self._event_queue:
                sources, details = self._event_queue.popleft()
                if self._dropped_queued_events > 0:
                    details["dropped_queued_events"] = self._dropped_queued_events
                    self._dropped_queued_events = 0
                return sources, details
            if self._pending_sources:
                self._enqueue_pending_for_queue_mode()
                return self._pop_next_dispatch_item()
            return None
        if not self._pending_sources:
            return None
        sources = sorted(self._pending_sources)
        details = dict(self._pending_details)
        self._pending_sources.clear()
        self._pending_details.clear()
        return sources, details

    async def _build_change_event(self, sources: list[str], details: dict[str, Any]) -> WatchEvent:
        prev_title, prev_digest, prev_excerpt = self._baseline_title, self._baseline_digest, self._baseline_excerpt
        snap = await self._sample_page_digest()
        cur_url = str(snap.get("url") or self._baseline_url) if snap else self._baseline_url
        cur_title = str(snap.get("title") or self._baseline_title) if snap else self._baseline_title
        cur_digest = str(snap.get("digest") or self._baseline_digest) if snap else self._baseline_digest
        cur_excerpt = (
            redact_text(str(snap.get("excerpt") or ""))
            if (snap and self._include_region_diff)
            else self._baseline_excerpt
        )
        if self._include_region_diff:
            diff_summary = compute_redacted_region_diff(prev_excerpt, cur_excerpt)
            if diff_summary is not None:
                details["region_diff"] = diff_summary

        self._baseline_url, self._baseline_title, self._baseline_digest = cur_url, cur_title, cur_digest
        self._baseline_excerpt = cur_excerpt
        self._observed_title, self._observed_digest = cur_title, cur_digest
        self._observed_title_match = extract_title_match(self._title_regex, cur_title)

        return WatchEvent(
            event_id=uuid4().hex[:12],
            event_kind="change",
            profile=self._profile,
            cdp_port=self._cdp_port,
            target_id=str(self._session.tab_id or ""),
            sources=sources,
            url=redact_url(cur_url),
            title=redact_text(cur_title),
            previous_title=redact_text(prev_title),
            digest_changed=(bool(prev_digest) and cur_digest != prev_digest) or ("dom_digest" in sources),
            occurred_at_utc=ensure_utc(self._clock.now()).isoformat(),
            details=details,
        )

    async def _drain_dispatch(self) -> None:
        while self._running:
            next_item = self._pop_next_dispatch_item()
            if next_item is None:
                if not self._recheck_needed:
                    return
                self._recheck_needed = False
                continue

            if not await self._wait_dispatch_window():
                return

            await enforce_control_gate(self._control_gate, profile=self._profile, command="watch")
            self._recheck_needed = False
            event = await self._build_change_event(*next_item)

            self._last_emitted_mono = float(self._clock.monotonic())
            self._events_emitted += 1
            await self._observer.emit(
                ActionEvent(event_type="watch.triggered", profile=self._profile, command="watch", ok=True)
            )
            await self._invoke_event_callback(event)

            if self._max_events is not None and self._events_emitted >= self._max_events:
                self._running = False
                self._stop_event.set()
                return

    @staticmethod
    def _put_bounded(mapping: dict[str, str], key: str, value: str, *, limit: int = 1000) -> None:
        mapping[key] = value
        if len(mapping) > limit:
            mapping.pop(next(iter(mapping)), None)

    def _handle_ws_frame_event(self, params: dict[str, Any]) -> None:
        rid = str(params.get("requestId") or "")
        url = self._ws_urls.get(rid, "")
        resp = params.get("response") if isinstance(params.get("response"), dict) else {}
        opcode = resp.get("opcode")
        if opcode is not None and opcode not in {1, 2}:
            return
        payload_data = resp.get("payloadData")
        payload_text = payload_data if isinstance(payload_data, str) else ""
        byte_len = len(payload_text.encode("utf-8", errors="ignore"))
        if self._min_bytes > 0 and byte_len < self._min_bytes:
            return
        if not matches_ws_frame_filters(
            url=url,
            url_contains=self._url_contains,
            ws_url_contains=self._ws_url_contains,
            payload_text=payload_text,
            payload_contains=self._payload_contains,
            payload_exclude=self._payload_exclude,
        ):
            return
        # Security invariant: NEVER emit raw WebSocket payload text into WatchEvent or logs.
        self._schedule_signal("network", {"kind": "ws_frame", "bytes": byte_len})

    def _handle_http_finished_event(self, params: dict[str, Any]) -> None:
        rid = str(params.get("requestId") or "")
        url = self._http_urls.pop(rid, "")
        if self._url_contains and self._url_contains not in url:
            return
        encoded_len = params.get("encodedDataLength")
        if self._min_bytes > 0 and isinstance(encoded_len, (int, float)) and int(encoded_len) < self._min_bytes:
            return
        self._schedule_signal("network", {"kind": "http_response", "bytes": int(encoded_len or 0)})

    def _handle_network_cdp_event(self, method: str, params: dict[str, Any]) -> None:
        if method == "Network.webSocketCreated":
            rid, url = str(params.get("requestId") or ""), str(params.get("url") or "")
            if rid and url:
                self._put_bounded(self._ws_urls, rid, url)
        elif method == "Network.webSocketClosed":
            self._ws_urls.pop(str(params.get("requestId") or ""), None)
        elif method == "Network.webSocketFrameReceived":
            self._handle_ws_frame_event(params)
        elif method == "Network.requestWillBeSent":
            rid = str(params.get("requestId") or "")
            req = params.get("request") if isinstance(params.get("request"), dict) else {}
            url = str(req.get("url") or "")
            if rid and url:
                self._put_bounded(self._http_urls, rid, url)
        elif method == "Network.loadingFinished":
            self._handle_http_finished_event(params)
        elif method == "Network.loadingFailed":
            self._http_urls.pop(str(params.get("requestId") or ""), None)

    async def process_cdp_event(self, ev: dict[str, Any]) -> None:
        """Inspect a single raw CDP event for `nav`, `network`, or tab/transport health changes."""
        method = str(ev.get("method") or "")
        params = ev.get("params") or {}
        if method == "__oone_transport_disconnected__":
            reason = str(params.get("reason") if isinstance(params, dict) else "") or "CDP WebSocket disconnected"
            await self._emit_health_event("cdp_disconnected", {"reason": redact_text(reason[:160])})
            raise BrowserConnectionError(reason, code=ErrorCode.CDP_CONNECTION_FAILED)
        if method == "Target.targetDestroyed" and isinstance(params, dict):
            destroyed_id = str(params.get("targetId") or "")
            if destroyed_id and destroyed_id == str(self._session.tab_id or ""):
                await self._emit_health_event("tab_closed", {"target_id": destroyed_id})
                raise TargetNotFoundError(f"Watched tab was closed: {destroyed_id}", details={"target_id": destroyed_id})
            return
        if not self._session.sid or ev.get("sessionId") != self._session.sid:
            return
        if not isinstance(params, dict):
            return

        if "nav" in self._modes and method in {"Page.frameNavigated", "Page.navigatedWithinDocument"}:
            frame = params.get("frame")
            if method == "Page.frameNavigated" and isinstance(frame, dict) and frame.get("parentId"):
                return
            nav_url = str(params.get("url") or (frame.get("url") if isinstance(frame, dict) else "") or "")
            self._schedule_signal("nav", {"nav_url": redact_url(nav_url)})
            return

        if "network" in self._modes:
            self._handle_network_cdp_event(method, params)

    async def _maybe_send_keep_alive(self) -> None:
        if not self._keep_alive or not self._session.tab_id:
            return
        now_mono = float(self._clock.monotonic())
        if (now_mono - self._last_keepalive_mono) < self._keep_alive_interval_seconds:
            return
        self._last_keepalive_mono = now_mono
        try:
            await self._session.send("Target.getTargetInfo", {"targetId": self._session.tab_id}, timeout=2.0)
        except OoneBrowserError as exc:
            msg = str(exc).lower()
            if "no target" in msg or exc.code == ErrorCode.TAB_NOT_FOUND:
                await self._emit_health_event("tab_closed", {"target_id": str(self._session.tab_id or "")})
                raise TargetNotFoundError(
                    f"Watched tab no longer exists: {self._session.tab_id}",
                    details={"target_id": str(self._session.tab_id or "")},
                ) from exc
            if exc.code == ErrorCode.CDP_CONNECTION_FAILED:
                await self._emit_health_event("cdp_disconnected", {"reason": redact_text(str(exc)[:160])})
                raise

    async def _check_health_signals(self, snap: dict[str, Any]) -> None:
        if not self._detect_health:
            return
        issues = detect_generic_health_signals(snap, baseline_was_auth=self._baseline_is_auth)
        active_now = {kind for kind, _ in issues}
        for kind, info in issues:
            if kind not in self._active_health_states:
                self._active_health_states.add(kind)
                await self._emit_health_event(kind, info)
        self._active_health_states.intersection_update(active_now)

    def _check_title_signal(self, cur_title: str) -> bool:
        if "title" not in self._modes:
            return False
        if self._title_regex is not None:
            cur_match = extract_title_match(self._title_regex, cur_title)
            if cur_match != self._observed_title_match:
                prev_match = self._observed_title_match
                self._observed_title_match = cur_match
                self._observed_title = cur_title
                if cur_match is not None:
                    self._schedule_signal(
                        "title",
                        {
                            "title_match": redact_text(cur_match[:80]),
                            "previous_title_match": redact_text((prev_match or "")[:80]),
                        },
                    )
                    return True
            return False
        if cur_title != self._observed_title:
            self._observed_title = cur_title
            self._schedule_signal("title")
            return True
        return False

    async def poll_once(self) -> bool:
        """Run one lightweight digest/title/health check, auto-rebaselining right after quiet windows."""
        await enforce_control_gate(self._control_gate, profile=self._profile, command="watch")
        if not self._session.is_connected:
            await self._emit_health_event("cdp_disconnected", {"reason": "CDP session disconnected"})
            raise BrowserConnectionError("CDP session disconnected while watching.", code=ErrorCode.CDP_CONNECTION_FAILED)
        await self._maybe_send_keep_alive()
        if self._is_suppressed():
            self._was_suppressed = True
            return False
        if self._was_suppressed:
            self._was_suppressed = False
            await self.refresh_baseline()
            return False
        if "title" not in self._modes and "dom_digest" not in self._modes and not self._detect_health:
            return False

        snap = await self._sample_page_digest()
        if snap is None:
            return False

        await self._check_health_signals(snap)
        cur_title = str(snap.get("title") or "")
        cur_digest = str(snap.get("digest") or "")
        triggered = self._check_title_signal(cur_title)

        if "dom_digest" in self._modes and self._observed_digest and cur_digest != self._observed_digest:
            self._observed_digest = cur_digest
            self._schedule_signal("dom_digest", {"text_len": int(snap.get("text_len") or 0)})
            triggered = True
        if not self._observed_digest and cur_digest:
            self._observed_digest = cur_digest
            self._baseline_digest = cur_digest
        return triggered

    def _on_invalidated(self, _old_sid: str | None) -> None:
        self._ws_urls.clear()
        self._http_urls.clear()

    async def _re_enable_domains(self) -> None:
        if not self._running or not self._session.sid:
            return
        if "nav" in self._modes:
            with suppress(Exception):
                await self._session.retain_page_domain()
        if "network" in self._modes:
            with suppress(Exception):
                await self._session.retain_network_domain()

    def _on_attached(self, sid: str | None) -> None:
        if not self._running or not sid:
            return
        task = asyncio.create_task(self._re_enable_domains())
        self._reattach_tasks.add(task)
        task.add_done_callback(self._reattach_tasks.discard)

    def stop(self) -> None:
        self._running = False
        self._stop_event.set()

    async def _teardown_run_resources(self, loop_tasks: tuple[asyncio.Task[Any], ...]) -> None:
        self._running = False
        for t in loop_tasks:
            if not t.done():
                t.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await t
        if self._debounce_task is not None and not self._debounce_task.done():
            self._debounce_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._debounce_task
        if self._dispatch_task is not None and not self._dispatch_task.done():
            if self._dispatch_task is not asyncio.current_task():
                with suppress(asyncio.CancelledError, Exception):
                    await self._dispatch_task
        for rt in list(self._reattach_tasks):
            rt.cancel()
        if self._reattach_tasks:
            await asyncio.gather(*list(self._reattach_tasks), return_exceptions=True)
        self._reattach_tasks.clear()

        for unsub in (self._unsub_events, self._unsub_inv, self._unsub_attach):
            if unsub:
                unsub()
        if "nav" in self._modes:
            with suppress(Exception):
                await self._session.release_page_domain()
        if "network" in self._modes:
            with suppress(Exception):
                await self._session.release_network_domain()

    async def run(self, *, max_events: int | None = None) -> int:
        """Run watcher until stopped, max_events reached, or ControlGate aborts."""
        self._max_events = max_events
        self._running = True
        self._dispatch_error = None
        self._disconnect_notified = False
        self._stop_event.clear()

        queue, unsub = self._session.subscribe_events()
        self._unsub_events = unsub
        self._unsub_inv = self._session.add_invalidation_listener(self._on_invalidated)
        self._unsub_attach = self._session.add_attach_listener(self._on_attached)

        if "nav" in self._modes and self._session.sid:
            await self._session.retain_page_domain()
        if "network" in self._modes and self._session.sid:
            await self._session.retain_network_domain()
        await self.refresh_baseline()

        async def _cdp_loop() -> None:
            while self._running:
                await self.process_cdp_event(await queue.get())

        async def _poll_loop() -> None:
            while self._running:
                await self._sleep_fn(self._poll_interval_seconds)
                if not self._running:
                    break
                await self.poll_once()

        cdp_task = asyncio.create_task(_cdp_loop())
        poll_task = asyncio.create_task(_poll_loop())
        stop_wait = asyncio.create_task(self._stop_event.wait())
        try:
            done, _pending = await asyncio.wait(
                {cdp_task, poll_task, stop_wait},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in done:
                if t is not stop_wait and not t.cancelled():
                    exc = t.exception()
                    if exc is not None:
                        raise exc
            if self._dispatch_error is not None:
                raise self._dispatch_error
        finally:
            await self._teardown_run_resources((cdp_task, poll_task, stop_wait))
        return self._events_emitted
