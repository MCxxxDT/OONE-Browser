"""Offline tests for warm-session Page.enable reuse and foreground focus-emulation skip."""

from __future__ import annotations

from pathlib import Path

from oone_browser.core.human_input import HumanInput
from oone_browser.core.transport import RawCdpSession
from oone_browser.service import BrowserService


async def test_warm_session_enables_page_domain_once_across_commands(
    isolated_paths: Path,
    fake_clock,
    cdp_hub,
    fake_browser,
) -> None:
    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
            keep_warm_sessions=True,
        )
        try:
            assert (await svc.start()).ok is True
            fake_browser.received_commands.clear()

            for _ in range(4):
                assert (await svc.snapshot()).ok is True

            methods = [c["method"] for c in fake_browser.received_commands]
            assert methods.count("Page.enable") == 1
            assert methods.count("Page.disable") == 0
        finally:
            await svc.close()


async def test_foreground_focused_page_skips_focus_emulation(
    cdp_hub,
    fake_browser,
    fake_clock,
    monkeypatch,
) -> None:
    async with cdp_hub.make_http_client() as client:
        async with RawCdpSession(
            fake_browser.http_url,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            clock=fake_clock,
        ) as session:
            await session.ensure_single_tab()
            calls: list[str] = []

            async def _fake_eval(expr: str, **_kwargs):
                calls.append(expr)
                return "visible:1"

            monkeypatch.setattr(session, "evaluate_isolated", _fake_eval)
            fake_browser.received_commands.clear()
            hi = HumanInput(session, fast_mode=True, clock=fake_clock)
            async with hi.ensure_input_focus():
                pass

    methods = [c["method"] for c in fake_browser.received_commands]
    assert "Emulation.setFocusEmulationEnabled" not in methods
    assert "Target.activateTarget" not in methods
    assert len(calls) == 1


async def test_unfocused_page_still_enables_focus_emulation(
    cdp_hub,
    fake_browser,
    fake_clock,
    monkeypatch,
) -> None:
    async with cdp_hub.make_http_client() as client:
        async with RawCdpSession(
            fake_browser.http_url,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            clock=fake_clock,
        ) as session:
            await session.ensure_single_tab()

            async def _fake_eval(_expr: str, **_kwargs):
                return "visible:0"

            monkeypatch.setattr(session, "evaluate_isolated", _fake_eval)
            fake_browser.received_commands.clear()
            hi = HumanInput(session, fast_mode=True, clock=fake_clock)
            async with hi.ensure_input_focus():
                pass

    emu_calls = [
        bool(c["params"].get("enabled"))
        for c in fake_browser.received_commands
        if c["method"] == "Emulation.setFocusEmulationEnabled"
    ]
    assert emu_calls == [True, False]
