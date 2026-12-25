"""OONE Browser: general-purpose, human-paced raw CDP browser tool for multimodal Coding Agents."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

__version__ = "0.11.1"

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    # errors
    "ActionTimeoutError": (".errors", "ActionTimeoutError"),
    "BrowserConnectionError": (".errors", "BrowserConnectionError"),
    "ControlBlockedError": (".errors", "ControlBlockedError"),
    "ErrorCode": (".errors", "ErrorCode"),
    "ForbiddenCdpMethodError": (".errors", "ForbiddenCdpMethodError"),
    "InvalidArgsError": (".errors", "InvalidArgsError"),
    "LockTimeoutError": (".errors", "LockTimeoutError"),
    "OoneBrowserError": (".errors", "OoneBrowserError"),
    "TargetNotFoundError": (".errors", "TargetNotFoundError"),
    # hooks
    "ActionEvent": (".hooks", "ActionEvent"),
    "CompositeEventObserver": (".hooks", "CompositeEventObserver"),
    "ControlDecision": (".hooks", "ControlDecision"),
    "ControlGate": (".hooks", "ControlGate"),
    "EventObserver": (".hooks", "EventObserver"),
    "NoopTelemetrySink": (".hooks", "NoopTelemetrySink"),
    "StateStoreControlGate": (".hooks", "StateStoreControlGate"),
    "TelemetryEvent": (".hooks", "TelemetryEvent"),
    "TelemetrySink": (".hooks", "TelemetrySink"),
    "resolve_telemetry_sink": (".hooks", "resolve_telemetry_sink"),
    # models
    "AfterTakeoverPolicy": (".models", "AfterTakeoverPolicy"),
    "BatchStep": (".models", "BatchStep"),
    "BatchStepResult": (".models", "BatchStepResult"),
    "BrowserPreflightResult": (".models", "BrowserPreflightResult"),
    "CommandMeta": (".models", "CommandMeta"),
    "CommandResponse": (".models", "CommandResponse"),
    "ControlStatus": (".models", "ControlStatus"),
    "DialogPolicy": (".models", "DialogPolicy"),
    "ElementBounds": (".models", "ElementBounds"),
    "ErrorPayload": (".models", "ErrorPayload"),
    "OwnershipMode": (".models", "OwnershipMode"),
    "PaceMode": (".models", "PaceMode"),
    "PacingSnapshot": (".models", "PacingSnapshot"),
    "PauseBehavior": (".models", "PauseBehavior"),
    "ProfileState": (".models", "ProfileState"),
    "RecipeAnchor": (".models", "RecipeAnchor"),
    "RecipeDefinition": (".models", "RecipeDefinition"),
    "RecipeStep": (".models", "RecipeStep"),
    "RecipeStepOutcome": (".models", "RecipeStepOutcome"),
    "SnapshotElement": (".models", "SnapshotElement"),
    "SnapshotPayload": (".models", "SnapshotPayload"),
    "TabInfo": (".models", "TabInfo"),
    "ViewportMetrics": (".models", "ViewportMetrics"),
    "WatchEvent": (".models", "WatchEvent"),
    "WindowVisibilityState": (".models", "WindowVisibilityState"),
    # high-level facades
    "OverlayManager": (".overlay", "OverlayManager"),
    "BrowserPaths": (".paths", "BrowserPaths"),
    "RecipeStore": (".recipes", "RecipeStore"),
    "BrowserService": (".service", "BrowserService"),
}

if TYPE_CHECKING:
    from .errors import (
        ActionTimeoutError,
        BrowserConnectionError,
        ControlBlockedError,
        ErrorCode,
        ForbiddenCdpMethodError,
        InvalidArgsError,
        LockTimeoutError,
        OoneBrowserError,
        TargetNotFoundError,
    )
    from .hooks import (
        ActionEvent,
        CompositeEventObserver,
        ControlDecision,
        ControlGate,
        EventObserver,
        NoopTelemetrySink,
        StateStoreControlGate,
        TelemetryEvent,
        TelemetrySink,
        resolve_telemetry_sink,
    )
    from .models import (
        AfterTakeoverPolicy,
        BatchStep,
        BatchStepResult,
        BrowserPreflightResult,
        CommandMeta,
        CommandResponse,
        ControlStatus,
        DialogPolicy,
        ElementBounds,
        ErrorPayload,
        OwnershipMode,
        PaceMode,
        PacingSnapshot,
        PauseBehavior,
        ProfileState,
        RecipeAnchor,
        RecipeDefinition,
        RecipeStep,
        RecipeStepOutcome,
        SnapshotElement,
        SnapshotPayload,
        TabInfo,
        ViewportMetrics,
        WatchEvent,
        WindowVisibilityState,
    )
    from .overlay import OverlayManager
    from .paths import BrowserPaths
    from .recipes import RecipeStore
    from .service import BrowserService

__all__ = [
    "ActionEvent",
    "ActionTimeoutError",
    "AfterTakeoverPolicy",
    "BatchStep",
    "BatchStepResult",
    "BrowserConnectionError",
    "BrowserPaths",
    "BrowserPreflightResult",
    "BrowserService",
    "CommandMeta",
    "CommandResponse",
    "CompositeEventObserver",
    "ControlBlockedError",
    "ControlDecision",
    "ControlGate",
    "ControlStatus",
    "DialogPolicy",
    "ElementBounds",
    "ErrorCode",
    "ErrorPayload",
    "EventObserver",
    "ForbiddenCdpMethodError",
    "InvalidArgsError",
    "LockTimeoutError",
    "NoopTelemetrySink",
    "OoneBrowserError",
    "OverlayManager",
    "OwnershipMode",
    "PaceMode",
    "PacingSnapshot",
    "PauseBehavior",
    "ProfileState",
    "RecipeAnchor",
    "RecipeDefinition",
    "RecipeStep",
    "RecipeStepOutcome",
    "RecipeStore",
    "SnapshotElement",
    "SnapshotPayload",
    "StateStoreControlGate",
    "TabInfo",
    "TargetNotFoundError",
    "TelemetryEvent",
    "TelemetrySink",
    "ViewportMetrics",
    "WatchEvent",
    "WindowVisibilityState",
    "__version__",
    "resolve_telemetry_sink",
]


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    module = importlib.import_module(mod_name, __name__)
    value = getattr(module, attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return __all__
