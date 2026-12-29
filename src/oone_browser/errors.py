"""Structured error codes, exception hierarchy, and deterministic CLI exit codes."""

from __future__ import annotations

from enum import Enum
from typing import Any


class ErrorCode(str, Enum):
    """Canonical machine-readable error codes returned by CLI and MCP interfaces."""

    INVALID_ARGS = "INVALID_ARGS"
    BROWSER_MISSING = "BROWSER_MISSING"
    PORT_CONFLICT = "PORT_CONFLICT"
    LAUNCH_TIMEOUT = "LAUNCH_TIMEOUT"
    BROWSER_NOT_RUNNING = "BROWSER_NOT_RUNNING"
    CDP_CONNECTION_FAILED = "CDP_CONNECTION_FAILED"
    TAB_NOT_FOUND = "TAB_NOT_FOUND"
    STALE_TARGET = "STALE_TARGET"
    ELEMENT_DISABLED = "ELEMENT_DISABLED"
    ELEMENT_OCCLUDED = "ELEMENT_OCCLUDED"
    ASSERTION_FAILED = "ASSERTION_FAILED"
    ACTION_TIMEOUT = "ACTION_TIMEOUT"
    SCREENSHOT_FAILED = "SCREENSHOT_FAILED"
    FORBIDDEN_CDP_METHOD = "FORBIDDEN_CDP_METHOD"
    NEW_TAB_BLOCKED = "NEW_TAB_BLOCKED"
    EXTERNAL_STATE_IMPORT_BLOCKED = "EXTERNAL_STATE_IMPORT_BLOCKED"
    JS_DIALOG_OPEN = "JS_DIALOG_OPEN"
    EXECUTION_PAUSED = "EXECUTION_PAUSED"
    EXECUTION_ABORTED = "EXECUTION_ABORTED"
    LOCK_TIMEOUT = "LOCK_TIMEOUT"
    DAEMON_UNAVAILABLE = "DAEMON_UNAVAILABLE"
    RECIPE_NOT_FOUND = "RECIPE_NOT_FOUND"
    RECIPE_PRECONDITION_MISMATCH = "RECIPE_PRECONDITION_MISMATCH"
    RECIPE_STEP_FAILED = "RECIPE_STEP_FAILED"
    WATCH_CALLBACK_FAILED = "WATCH_CALLBACK_FAILED"
    MCP_DEPENDENCY_MISSING = "MCP_DEPENDENCY_MISSING"
    MCP_DEPENDENCY_INCOMPATIBLE = "MCP_DEPENDENCY_INCOMPATIBLE"
    INTERNAL_ERROR = "INTERNAL_ERROR"


EXIT_CODE_BY_ERROR: dict[ErrorCode, int] = {
    ErrorCode.INVALID_ARGS: 2,
    ErrorCode.BROWSER_MISSING: 10,
    ErrorCode.PORT_CONFLICT: 10,
    ErrorCode.LAUNCH_TIMEOUT: 10,
    ErrorCode.BROWSER_NOT_RUNNING: 10,
    ErrorCode.CDP_CONNECTION_FAILED: 10,
    ErrorCode.TAB_NOT_FOUND: 11,
    ErrorCode.STALE_TARGET: 11,
    ErrorCode.ELEMENT_DISABLED: 11,
    ErrorCode.ELEMENT_OCCLUDED: 11,
    ErrorCode.ASSERTION_FAILED: 11,
    ErrorCode.ACTION_TIMEOUT: 12,
    ErrorCode.SCREENSHOT_FAILED: 12,
    ErrorCode.FORBIDDEN_CDP_METHOD: 13,
    ErrorCode.NEW_TAB_BLOCKED: 13,
    ErrorCode.EXTERNAL_STATE_IMPORT_BLOCKED: 13,
    ErrorCode.JS_DIALOG_OPEN: 13,
    ErrorCode.EXECUTION_PAUSED: 13,
    ErrorCode.EXECUTION_ABORTED: 13,
    ErrorCode.LOCK_TIMEOUT: 14,
    ErrorCode.DAEMON_UNAVAILABLE: 10,
    ErrorCode.RECIPE_NOT_FOUND: 11,
    ErrorCode.RECIPE_PRECONDITION_MISMATCH: 13,
    ErrorCode.RECIPE_STEP_FAILED: 11,
    ErrorCode.WATCH_CALLBACK_FAILED: 20,
    ErrorCode.MCP_DEPENDENCY_MISSING: 20,
    ErrorCode.MCP_DEPENDENCY_INCOMPATIBLE: 20,
    ErrorCode.INTERNAL_ERROR: 20,
}


class OoneBrowserError(Exception):
    """Base exception carrying a stable ErrorCode, exit code, and safe diagnostics."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        recoverable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details: dict[str, Any] = dict(details) if details is not None else {}
        self.recoverable = bool(recoverable)

    @property
    def exit_code(self) -> int:
        return EXIT_CODE_BY_ERROR.get(self.code, 20)

    def __str__(self) -> str:
        return f"[{self.code.value}] {self.message}"


class InvalidArgsError(OoneBrowserError):
    """Raised when CLI or service parameters fail validation."""

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(ErrorCode.INVALID_ARGS, message, details=details, recoverable=False)


class BrowserConnectionError(OoneBrowserError):
    """Raised when a CDP browser endpoint cannot be found, launched, or reached."""

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode = ErrorCode.CDP_CONNECTION_FAILED,
        details: dict[str, Any] | None = None,
        recoverable: bool = True,
    ) -> None:
        super().__init__(code, message, details=details, recoverable=recoverable)


class ForbiddenCdpMethodError(OoneBrowserError):
    """Raised when caller attempts to invoke a blocked CDP event-enabling domain."""

    def __init__(self, method: str) -> None:
        super().__init__(
            ErrorCode.FORBIDDEN_CDP_METHOD,
            f"Forbidden CDP method blocked by zero-Runtime.enable guardrail: {method}",
            details={"method": method},
            recoverable=False,
        )


class TargetNotFoundError(OoneBrowserError):
    """Raised when a requested page target/tab cannot be found or has closed."""

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode = ErrorCode.TAB_NOT_FOUND,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, details=details, recoverable=True)


class ActionTimeoutError(OoneBrowserError):
    """Raised when a CDP input, navigation, or screenshot command times out."""

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode = ErrorCode.ACTION_TIMEOUT,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, details=details, recoverable=True)


class ControlBlockedError(OoneBrowserError):
    """Raised when a Phase 2 ControlGate pauses, aborts, or fails closed."""

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode = ErrorCode.EXECUTION_PAUSED,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, details=details, recoverable=(code == ErrorCode.EXECUTION_PAUSED))


class LockTimeoutError(OoneBrowserError):
    """Raised when another process holds the profile execution lock beyond timeout."""

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(ErrorCode.LOCK_TIMEOUT, message, details=details, recoverable=True)
