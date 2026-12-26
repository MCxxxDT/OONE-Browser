"""Phase 2 extension hooks: event observers, pause/abort control gates, and opt-in telemetry."""

from __future__ import annotations

from collections.abc import Awaitable, Sequence
from contextlib import suppress
import inspect
import os
import sys
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from .errors import ControlBlockedError, ErrorCode
from .models import ControlStatus, OwnershipMode, WindowVisibilityState

ENV_TELEMETRY_ENABLED = "OONE_BROWSER_TELEMETRY"

DurationBucket = Literal["<100", "100-500", "500-2000", "2000-10000", ">10000"]


def duration_bucket_ms(elapsed_ms: int) -> DurationBucket:
    """Coarsen duration into non-identifying latency buckets."""
    val = max(0, int(elapsed_ms))
    if val < 100:
        return "<100"
    if val < 500:
        return "100-500"
    if val < 2000:
        return "500-2000"
    if val < 10000:
        return "2000-10000"
    return ">10000"


class ActionEvent(BaseModel):
    """Sanitized lifecycle/action notification for Phase 2 external overlays (zero URL/text/PII)."""

    model_config = ConfigDict(extra="forbid")

    event_type: str
    profile: str
    command: str
    visibility: WindowVisibilityState = "unknown"
    ownership: OwnershipMode = "none"
    target_x: float | None = None
    target_y: float | None = None
    ok: bool | None = None
    error_code: str | None = None
    elapsed_ms: int | None = None


@runtime_checkable
class EventObserver(Protocol):
    """Observer notified on browser lifecycle and action boundaries."""

    def on_event(self, event: ActionEvent) -> Awaitable[None] | None: ...


class CompositeEventObserver:
    """Fan-out observer isolating individual listener errors so core execution never breaks."""

    def __init__(self, observers: Sequence[EventObserver] = ()) -> None:
        self._observers: list[EventObserver] = list(observers)

    def add(self, observer: EventObserver) -> None:
        self._observers.append(observer)

    async def emit(self, event: ActionEvent) -> None:
        for observer in list(self._observers):
            with suppress(Exception):
                res = observer.on_event(event)
                if inspect.isawaitable(res):
                    await res


class ControlDecision(BaseModel):
    """Current external pause/abort control state."""

    model_config = ConfigDict(extra="forbid")

    status: ControlStatus = "running"
    reason: str = ""


@runtime_checkable
class ControlGate(Protocol):
    """Fail-closed pause/abort check consulted before every action and during watch/wait loops."""

    def check(self, profile: str, command: str) -> Awaitable[ControlDecision] | ControlDecision: ...


class StateStoreControlGate:
    """Default ControlGate reading cross-process control flags from the profile SQLite store."""

    def __init__(self, state_store: Any) -> None:
        self._state_store = state_store

    def check(self, profile: str, command: str) -> ControlDecision:
        _ = (profile, command)
        return self._state_store.get_control_status()


async def enforce_control_gate(
    gate: ControlGate | None,
    *,
    profile: str,
    command: str,
) -> ControlDecision:
    """Evaluate ControlGate fail-closed; pause/abort/crash blocks execution deterministically."""
    if gate is None:
        return ControlDecision(status="running")
    try:
        raw = gate.check(profile, command)
        decision = await raw if inspect.isawaitable(raw) else raw
        if not isinstance(decision, ControlDecision):
            raise TypeError(f"ControlGate returned unexpected object: {type(decision).__name__}")
    except ControlBlockedError:
        raise
    except Exception as exc:
        raise ControlBlockedError(
            f"Control gate failed closed: {type(exc).__name__}: {exc}",
            code=ErrorCode.EXECUTION_ABORTED,
            details={"gate_error": type(exc).__name__},
        ) from exc

    if decision.status == "paused":
        raise ControlBlockedError(
            decision.reason or f"Execution is paused for profile '{profile}'.",
            code=ErrorCode.EXECUTION_PAUSED,
            details={"control_status": "paused", "reason": decision.reason},
        )
    if decision.status == "aborted":
        raise ControlBlockedError(
            decision.reason or f"Execution was aborted for profile '{profile}'.",
            code=ErrorCode.EXECUTION_ABORTED,
            details={"control_status": "aborted", "reason": decision.reason},
        )
    return decision


def _current_tool_version() -> str:
    from . import __version__

    return __version__


class TelemetryEvent(BaseModel):
    """Strict privacy whitelist for optional anonymous telemetry (physically rejects URLs/content)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = "1"
    tool_version: str = Field(default_factory=_current_tool_version)
    event_name: str
    command: str
    os_family: str
    visibility: WindowVisibilityState = "unknown"
    ownership: OwnershipMode = "none"
    ok: bool = True
    error_code: str | None = None
    duration_bucket_ms: DurationBucket = "<100"


@runtime_checkable
class TelemetrySink(Protocol):
    """Optional anonymous usage/error counter sink (strictly offline No-Op by default)."""

    def record(self, event: TelemetryEvent) -> Awaitable[None] | None: ...


class NoopTelemetrySink:
    """Default zero-network, zero-disk telemetry sink."""

    def record(self, event: TelemetryEvent) -> None:
        _ = event


def is_in_test_environment() -> bool:
    """Return True when running under pytest (forces telemetry completely off)."""
    return bool(os.getenv("PYTEST_CURRENT_TEST") or os.getenv("IN_PYTEST"))


def current_os_family() -> str:
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def resolve_telemetry_sink(sink: TelemetrySink | None = None) -> TelemetrySink:
    """Return an active sink only when explicitly opted in outside test environments."""
    if is_in_test_environment():
        return NoopTelemetrySink()
    if os.getenv(ENV_TELEMETRY_ENABLED, "").strip() != "1":
        return NoopTelemetrySink()
    return sink if sink is not None else NoopTelemetrySink()


async def emit_telemetry(
    sink: TelemetrySink | None,
    *,
    event_name: str,
    command: str,
    visibility: WindowVisibilityState,
    ownership: OwnershipMode,
    ok: bool,
    elapsed_ms: int,
    error_code: str | None = None,
    tool_version: str | None = None,
) -> None:
    """Safely record a strictly whitelisted TelemetryEvent, isolating sink errors."""
    if sink is None or isinstance(sink, NoopTelemetrySink):
        return
    event = TelemetryEvent(
        tool_version=tool_version or _current_tool_version(),
        event_name=event_name,
        command=command,
        os_family=current_os_family(),
        visibility=visibility,
        ownership=ownership,
        ok=ok,
        error_code=error_code,
        duration_bucket_ms=duration_bucket_ms(elapsed_ms),
    )
    with suppress(Exception):
        res = sink.record(event)
        if inspect.isawaitable(res):
            await res
