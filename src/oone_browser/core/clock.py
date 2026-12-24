"""Injectable UTC wall-clock and monotonic clock primitives for deterministic testing."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import time
from typing import Protocol, runtime_checkable


def ensure_utc(dt: datetime) -> datetime:
    """Normalize any datetime to timezone-aware UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@runtime_checkable
class Clock(Protocol):
    """Clock interface supporting deterministic offline unit tests."""

    def now(self) -> datetime: ...

    def monotonic(self) -> float: ...


class SystemClock:
    """Default system UTC and monotonic clock."""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def monotonic(self) -> float:
        return time.monotonic()


class FakeClock:
    """Deterministic controllable clock for offline tests."""

    def __init__(
        self,
        start: datetime | None = None,
        *,
        monotonic_start: float = 1000.0,
    ) -> None:
        self._now = ensure_utc(start) if start is not None else datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        self._mono = float(monotonic_start)

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._mono

    def advance(self, seconds: float) -> None:
        delta = float(seconds)
        self._now = self._now + timedelta(seconds=delta)
        self._mono += delta

    def set_now(self, dt: datetime) -> None:
        self._now = ensure_utc(dt)


DEFAULT_CLOCK: Clock = SystemClock()
