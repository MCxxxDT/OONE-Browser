"""Offline unit tests for v0.6.0 upgrades:
- Zero-Runtime.enable `read` region/page text extraction with PII redaction
- Single-round `batch` combining semantic `match`, dynamic `wait_text`, deterministic `assert_text` (NACK flush), and `read`
- Real-world bug fixes: scrolled viewport `--clip` alignment, occluded screenshot tab-activation recovery,
  `select_tab` compositor activation, and viewport-edge click clamping
"""

from __future__ import annotations

import base64
import json
from typing import Any

import pytest

from oone_browser import __version__
from oone_browser.actions import clamp_box_to_viewport
from oone_browser.cli import execute_cli_args
from oone_browser.core.clock import FakeClock
from oone_browser.core.transport import RawCdpSession
from oone_browser.errors import ActionTimeoutError, ErrorCode
from oone_browser.paths import BrowserPaths
from oone_browser.screenshot import capture_screenshot
from oone_browser.service import BrowserService

from fake_cdp import FakeCdpBrowser, FakeCdpHub

_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


async def test_read_command_extracts_region_text_with_redaction_and_zero_runtime_enable(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_eval = RawCdpSession.evaluate_isolated

    async def _fake_read_eval(
        self: RawCdpSession,
        expression: str,
        *,
        await_promise: bool = False,
        timeout: float = 5.0,
    ) -> Any:
        if "createTreeWalker" in expression:
            return json.dumps(
                {
                    "url": "https://example.invalid/inbox?token=secret_abc",
                    "title": "Workspace Inbox",
                    "viewport_w": 1280,
                    "viewport_h": 800,
                    "scroll_x": 0,
                    "scroll_y": 120,
                    "text": "Header Line\nMessage body contact user@example.com\nStatus: Sent",
                    "truncated": False,
                }
            )
        return await orig_eval(self, expression, await_promise=await_promise, timeout=timeout)

    monkeypatch.setattr(RawCdpSession, "evaluate_isolated", _fake_read_eval)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()

        res, code = await execute_cli_args(
            ["read", "--region", "400,60,800,650", "--max-chars", "2000"],
            service=svc,
        )
        assert res.ok is True and code == 0
        assert res.data is not None
        assert "Header Line" in res.data["text"]
        assert "user@example.com" not in res.data["text"]
        assert "secret_abc" not in res.data["url"]
        assert res.data["region"] == {"x": 400.0, "y": 60.0, "width": 800.0, "height": 650.0}
        assert not any(c["method"] == "Runtime.enable" for c in fake_browser.received_commands)


async def test_batch_single_round_match_wait_text_assert_text_and_read(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_calls = 0
    orig_eval = RawCdpSession.evaluate_isolated

    async def _dynamic_eval(
        self: RawCdpSession,
        expression: str,
        *,
        await_promise: bool = False,
        timeout: float = 5.0,
    ) -> Any:
        nonlocal read_calls
        if "createTreeWalker" in expression:
            read_calls += 1
            body = "Loading..." if read_calls == 1 else "Recipient Alice\nSaved successfully"
            return json.dumps(
                {
                    "url": "https://example.invalid/panel",
                    "title": "Panel",
                    "viewport_w": 1280,
                    "viewport_h": 800,
                    "scroll_x": 0,
                    "scroll_y": 0,
                    "text": body,
                    "truncated": False,
                }
            )
        return await orig_eval(self, expression, await_promise=await_promise, timeout=timeout)

    monkeypatch.setattr(RawCdpSession, "evaluate_isolated", _dynamic_eval)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()

        steps = [
            {"op": "click", "match": {"role": "button", "name": "保存简历"}},
            {"op": "wait_text", "contains": "Saved successfully", "region": "400,60,800,600", "timeout": 2.0},
            {"op": "assert_text", "contains": "Recipient Alice", "not_contains": "Error", "region": "400,60,800,600"},
            {"op": "read", "region": "400,60,800,600"},
        ]
        res, code = await execute_cli_args(["--fast", "batch", "--steps", json.dumps(steps)], service=svc)
        assert res.ok is True and code == 0
        assert res.data is not None
        assert res.data["all_ok"] is True
        assert res.data["completed_steps"] == 4
        assert res.data["results"][0]["data"]["matched_name"] == "保存简历"
        assert res.data["results"][1]["data"]["polls"] == 2
        assert res.data["results"][2]["data"]["matched"] is True
        assert "Saved successfully" in res.data["results"][3]["data"]["text"]


async def test_batch_assert_text_failure_nack_flushes_remaining_queue(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_eval = RawCdpSession.evaluate_isolated

    async def _mismatch_eval(
        self: RawCdpSession,
        expression: str,
        *,
        await_promise: bool = False,
        timeout: float = 5.0,
    ) -> Any:
        if "createTreeWalker" in expression:
            return json.dumps(
                {
                    "url": "https://example.invalid/panel",
                    "title": "Panel",
                    "viewport_w": 1280,
                    "viewport_h": 800,
                    "scroll_x": 0,
                    "scroll_y": 0,
                    "text": "Recipient Bob\nWrong conversation",
                    "truncated": False,
                }
            )
        return await orig_eval(self, expression, await_promise=await_promise, timeout=timeout)

    monkeypatch.setattr(RawCdpSession, "evaluate_isolated", _mismatch_eval)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()

        # Even with --continue-on-error, failed assert_text MUST immediately flush downstream actions!
        steps = [
            {"op": "assert_text", "contains": "Recipient Alice", "region": "400,60,800,200"},
            {"op": "type", "x": 500, "y": 500, "text": "must_not_be_typed"},
            {"op": "key", "key": "Enter"},
        ]
        res, code = await execute_cli_args(
            ["--fast", "batch", "--continue-on-error", "--steps", json.dumps(steps)],
            service=svc,
        )
        assert res.ok is False and code != 0
        assert res.error is not None and res.error.code == ErrorCode.ASSERTION_FAILED.value
        assert res.data is not None
        assert res.data["all_ok"] is False
        assert res.data["aborted_queue_count"] == 2
        assert res.data["nack_reason"] == ErrorCode.ASSERTION_FAILED.value
        assert res.data["results"][0]["error"]["code"] == ErrorCode.ASSERTION_FAILED.value
        assert res.data["results"][1]["skipped"] is True
        assert res.data["results"][2]["skipped"] is True


async def test_screenshot_clip_aligns_scrolled_viewport_and_recovers_from_timeout(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shot_attempts = 0
    captured_clips: list[dict[str, Any]] = []
    orig_send = RawCdpSession.send

    async def _patched_send(
        self: RawCdpSession,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        nonlocal shot_attempts
        if method == "Page.getLayoutMetrics":
            return {
                "cssLayoutViewport": {"clientWidth": 1250, "clientHeight": 766, "pageX": 20, "pageY": 520},
                "cssContentSize": {"width": 1250, "height": 4000},
                "cssVisualViewport": {"scale": 1.0, "pageX": 20, "pageY": 520},
            }
        if method == "Page.captureScreenshot":
            shot_attempts += 1
            if shot_attempts == 1:
                raise ActionTimeoutError("simulated occluded stall")
            captured_clips.append(dict((params or {}).get("clip") or {}))
            return {"data": base64.b64encode(_TINY_PNG).decode("ascii")}
        return await orig_send(self, method, params, session_id=session_id, timeout=timeout)

    monkeypatch.setattr(RawCdpSession, "send", _patched_send)

    async with cdp_hub.make_http_client() as client:
        async with RawCdpSession(
            fake_browser.http_url,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            clock=fake_clock,
        ) as session:
            await session.ensure_single_tab()

            # Attempt 1 stalls -> auto-activates target -> attempt 2 succeeds with scroll offset applied!
            out = await capture_screenshot(
                session,
                isolated_paths.screenshots_dir("default"),
                clip="100,60,700,500",
                image_format="png",
                timeout=10.0,
                clock=fake_clock,
            )
            assert shot_attempts == 2
            assert captured_clips[0]["x"] == 120.0  # 100 + scroll_x(20)
            assert captured_clips[0]["y"] == 580.0  # 60 + scroll_y(520)
            assert out["clip"]["y"] == 580.0
            assert any(c["method"] == "Target.activateTarget" for c in fake_browser.received_commands)

            # Explicit document_coords=True preserves raw document coordinates without scroll offset.
            await capture_screenshot(
                session,
                isolated_paths.screenshots_dir("default"),
                clip="100,60,700,500",
                document_coords=True,
                image_format="png",
                timeout=10.0,
                clock=fake_clock,
            )
            assert captured_clips[1]["x"] == 100.0
            assert captured_clips[1]["y"] == 60.0


async def test_select_tab_activates_target_and_viewport_click_clamping(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    # Bottom-clipped card [49, 715, 348, 75] on 1266x766 viewport (bottom 790 > 766)
    cx, cy, w, h = clamp_box_to_viewport(49 + 348 / 2, 715 + 75 / 2, 348, 75, 1266, 766)
    assert cy + h / 2 <= 762.5
    assert cy == pytest.approx(738.5, abs=0.2)
    assert h == pytest.approx(47.0, abs=0.2)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()
        tab_id = fake_browser.targets[0]["targetId"]
        res = await svc.select_tab(tab_id)
        assert res.ok is True
        assert res.meta.page_tab_count >= 1
        assert res.meta.window_count >= 1
        assert any(c["method"] == "Target.activateTarget" for c in fake_browser.received_commands)
        assert tuple(int(p) for p in __version__.split(".")[:2]) >= (0, 6)
