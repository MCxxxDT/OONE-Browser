"""Regression tests for declarative batch micro-control-flow (optional/if_text/click_matched/auto_scroll) and 5-tool minimal MCP."""

from __future__ import annotations

import json
import random

import pytest

from oone_browser.core.clock import FakeClock
from oone_browser.core.transport import RawCdpSession
from oone_browser.errors import ErrorCode
from oone_browser.mcp_server import create_mcp_server, get_tool_definitions
from oone_browser.service import BrowserService

from fake_cdp import FakeCdpBrowser, FakeCdpHub


async def test_batch_optional_and_if_text_guards_skip_without_aborting_and_still_respect_pause(
    isolated_paths,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import oone_browser.batch_flow as bf_mod

    async def _fake_read(_session, **_kw):
        return {"text": "Ready to submit order #42"}

    monkeypatch.setattr(bf_mod, "read_page_text", _fake_read)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            rng=fake_rng,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(fake_browser.port,),
        )
        try:
            assert (await svc.start(attach_only=True, port=fake_browser.port)).ok is True
            assert (await svc.snapshot()).ok is True

            resp = await svc.batch(
                [
                    # 1. `if_text` not met -> cleanly skipped, batch continues.
                    {"op": "key", "key": "Escape", "if_text": "NonExistentModal"},
                    # 2. `if_not_text` triggered -> cleanly skipped, batch continues.
                    {"op": "key", "key": "Escape", "if_not_text": "order #42"},
                    # 3. `optional: true` step failing with STALE_TARGET -> cleanly skipped, batch continues.
                    {"op": "click", "match": {"role": "button", "name": "DoesNotExistBtn"}, "timeout": 0, "optional": True},
                    # 4. `if_text` met -> executes normally!
                    {"op": "key", "key": "Tab", "if_text": "Ready to submit"},
                ],
                fast=True,
            )
            assert resp.ok is True and resp.data is not None
            assert resp.data["all_ok"] is True
            assert resp.data["completed_steps"] == 4
            r0, r1, r2, r3 = resp.data["results"]
            assert r0["skipped"] is True and r0["data"]["skipped_reason"] == "if_text_not_met"
            assert r1["skipped"] is True and r1["data"]["skipped_reason"] == "if_not_text_triggered"
            assert r2["skipped"] is True and r2["data"]["skipped_reason"] == ErrorCode.STALE_TARGET.value
            assert r3["skipped"] is False and r3["ok"] is True

            # ControlBlockedError (user pause) MUST NEVER be swallowed even when `optional: true`!
            await svc.pause(reason="human_check")
            paused = await svc.batch(
                [{"op": "key", "key": "Tab", "optional": True}],
                fast=True,
                on_pause="fail",
            )
            assert paused.ok is False and paused.error is not None
            assert paused.error.code == ErrorCode.EXECUTION_PAUSED.value
            await svc.resume()
        finally:
            await svc.close()


async def test_batch_scroll_to_text_auto_step_and_click_matched_in_one_step(
    isolated_paths,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import oone_browser.batch as batch_mod

    reads = iter(
        [
            {"text": "ROW # 001\nROW # 002"},
            {"text": "ROW # 010\nROW # 011"},
            {"text": "ROW # 170 Target Item\nROW # 171"},
        ]
    )

    async def _fake_read(_session, **_kw):
        return next(reads)

    monkeypatch.setattr(batch_mod, "read_page_text", _fake_read)

    real_eval = RawCdpSession.evaluate_isolated

    async def _fake_eval(self, expr: str, *, await_promise: bool = False, timeout: float = 4.0):
        if "ROW # 170" in expr and "querySelectorAll" in expr:
            return json.dumps({"x": 200.0, "y": 140.0, "w": 220.0, "h": 34.0})
        return await real_eval(self, expr, await_promise=await_promise, timeout=timeout)

    monkeypatch.setattr(RawCdpSession, "evaluate_isolated", _fake_eval)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            rng=fake_rng,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(fake_browser.port,),
        )
        try:
            assert (await svc.start(attach_only=True, port=fake_browser.port)).ok is True
            assert (await svc.snapshot()).ok is True

            resp = await svc.batch(
                [
                    {
                        "op": "scroll_to_text",
                        "region": [150, 80, 400, 180],
                        "contains": "ROW # 170",
                        "click_matched": True,
                    }
                ],
                fast=True,
            )
            assert resp.ok is True and resp.data is not None
            step0 = resp.data["results"][0]["data"]
            assert step0["found"] is True
            assert step0["scrolls"] == 2
            assert isinstance(step0.get("clicked"), dict)
            # Container height=180 -> auto step_dy = 180*0.72 = 129.6 (never overshoots container!)
            assert 200.0 <= abs(step0["total_delta_y"]) <= 350.0
            methods = {c["method"] for c in fake_browser.received_commands}
            assert "Runtime.enable" not in methods
        finally:
            await svc.close()


async def test_minimal_5_tool_mcp_cuts_schema_drastically_and_returns_compact_text(
    isolated_paths,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    fake_clock: FakeClock,
    fake_rng: random.Random,
) -> None:
    pytest.importorskip("mcp")
    assert len(get_tool_definitions("minimal")) == 5

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            rng=fake_rng,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(fake_browser.port,),
        )
        try:
            core_server = create_mcp_server(svc, toolsets="core")
            min_server = create_mcp_server(svc, toolsets="minimal")
            core_tools = await core_server.list_tools()
            min_tools = await min_server.list_tools()

            assert len(min_tools) == 5
            core_bytes = len(json.dumps([t.model_dump() for t in core_tools], ensure_ascii=False).encode("utf-8"))
            min_bytes = len(json.dumps([t.model_dump() for t in min_tools], ensure_ascii=False).encode("utf-8"))
            assert min_bytes < core_bytes * 0.35, f"minimal={min_bytes}B should be <35% of core={core_bytes}B"

            # Exercise live tool calls through minimal MCP server (session -> perceive -> act -> control).
            r_start = await min_server.call_tool("browser_session", {"action": "start", "attach_only": True, "port": fake_browser.port})
            start_txt = str(r_start)
            assert "OK start" in start_txt

            r_snap = await min_server.call_tool("browser_perceive", {"action": "snapshot"})
            assert "# snap=" in str(r_snap)

            r_act = await min_server.call_tool("browser_act", {"action": "click", "ref": "e1", "with_diff": True})
            assert "OK click" in str(r_act)

            r_ctrl = await min_server.call_tool("browser_control", {"action": "pause", "reason": "audit"})
            assert "OK pause" in str(r_ctrl)
            await min_server.call_tool("browser_control", {"action": "resume"})

            methods = {c["method"] for c in fake_browser.received_commands}
            assert "Runtime.enable" not in methods
        finally:
            await svc.close()
