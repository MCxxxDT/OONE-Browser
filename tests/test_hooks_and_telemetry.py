"""Offline tests for Phase 2 hooks: EventObserver, Fail-Closed ControlGate, and privacy telemetry."""

from __future__ import annotations

from pydantic import ValidationError
import pytest

from oone_browser.core.clock import FakeClock
from oone_browser.errors import ErrorCode
from oone_browser.hooks import (
    ActionEvent,
    ControlDecision,
    ENV_TELEMETRY_ENABLED,
    NoopTelemetrySink,
    TelemetryEvent,
    resolve_telemetry_sink,
)
from oone_browser.paths import BrowserPaths
from oone_browser.service import BrowserService

from fake_cdp import FakeCdpBrowser, FakeCdpHub


def test_telemetry_and_action_event_strict_privacy_whitelist(monkeypatch: pytest.MonkeyPatch) -> None:
    # TelemetryEvent must physically forbid URL, title, text, or screenshot fields.
    with pytest.raises(ValidationError):
        TelemetryEvent(
            event_name="command.click",
            command="click",
            os_family="windows",
            url="https://example.invalid",  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        ActionEvent(
            event_type="action.after",
            profile="default",
            command="type",
            text="secret",  # type: ignore[call-arg]
        )

    # Inside pytest, telemetry MUST always stay NoopTelemetrySink even if env var is set.
    class _SpySink:
        def __init__(self) -> None:
            self.recorded: list[TelemetryEvent] = []

        def record(self, event: TelemetryEvent) -> None:
            self.recorded.append(event)

    monkeypatch.setenv(ENV_TELEMETRY_ENABLED, "1")
    resolved = resolve_telemetry_sink(_SpySink())
    assert isinstance(resolved, NoopTelemetrySink)


async def test_control_gate_fail_closed_blocks_paused_aborted_and_crashing_gates(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()

        # 1. Cross-process paused flag in state.db blocks click before any mouse input is sent.
        svc.get_store("default").set_control_status("paused", reason="manual_review")
        fake_browser.received_commands.clear()
        paused_res = await svc.click(x=100.0, y=100.0, fast=True)
        assert paused_res.ok is False
        assert paused_res.error is not None
        assert paused_res.error.code == ErrorCode.EXECUTION_PAUSED.value
        assert not any(c["method"] == "Input.dispatchMouseEvent" for c in fake_browser.received_commands)

        # 2. Aborted flag blocks screenshot.
        svc.get_store("default").set_control_status("aborted", reason="user_stop")
        aborted_res = await svc.screenshot()
        assert aborted_res.ok is False
        assert aborted_res.error is not None
        assert aborted_res.error.code == ErrorCode.EXECUTION_ABORTED.value

        # 3. Crashing custom ControlGate MUST fail closed (never silently allow).
        class _CrashingGate:
            def check(self, _profile: str, _command: str) -> ControlDecision:
                raise RuntimeError("gate crash")

        svc_crash = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            control_gate=_CrashingGate(),
            probe_ports=(9222,),
        )
        crash_res = await svc_crash.click(x=100.0, y=100.0, fast=True)
        assert crash_res.ok is False
        assert crash_res.error is not None
        assert crash_res.error.code == ErrorCode.EXECUTION_ABORTED.value


async def test_event_observer_receives_events_and_isolates_listener_errors(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    seen: list[ActionEvent] = []

    class _GoodObserver:
        def on_event(self, event: ActionEvent) -> None:
            seen.append(event)

    class _BrokenObserver:
        def on_event(self, _event: ActionEvent) -> None:
            raise RuntimeError("overlay crashed")

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            observers=(_BrokenObserver(), _GoodObserver()),
            probe_ports=(9222,),
        )
        assert (await svc.start()).ok is True
        assert (await svc.click(x=120.0, y=140.0, jitter=False, fast=True)).ok is True
        assert (await svc.show()).ok is True

    types = [e.event_type for e in seen]
    assert "session.started" in types
    assert "action.before" in types
    assert "action.after" in types
    assert "visibility.changed" in types
