"""Regression tests for all 7 real-world field-feedback items (2027-01-02)."""

from __future__ import annotations

import base64
from pathlib import Path
import random
from typing import Any

import pytest

from oone_browser.action_probes import summarize_type_verification
from oone_browser.actions import ActionExecutor
from oone_browser.cli import build_parser
from oone_browser.compact_output import format_compact_response
from oone_browser.core.clock import FakeClock
from oone_browser.core.transport import RawCdpSession
from oone_browser.errors import ErrorCode
from oone_browser.page_meta import read_page_fence
from oone_browser.screenshot import capture_screenshot
from oone_browser.script_runner import PageHandle
from oone_browser.service import BrowserService
from oone_browser.state_store import ProfileStateStore
from fake_cdp import FakeCdpBrowser, FakeCdpHub, make_png_bytes


@pytest.mark.asyncio
async def test_item1_navigate_invalidates_active_ref_as_stale_and_fence_fallback_catches_url_jump(
    isolated_paths,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    fake_clock: FakeClock,
    fake_rng: random.Random,
) -> None:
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
            snap0 = await svc.snapshot()
            assert snap0.ok is True and snap0.data is not None

            # Navigate away and back to the SAME URL: old @e1 must still be flagged STALE_TARGET (stale_ref), never clicked!
            same_url = fake_browser.targets[0]["url"]
            nav1 = await svc.navigate("https://example.invalid/other")
            assert nav1.ok is True
            nav2 = await svc.navigate(same_url)
            assert nav2.ok is True

            stale = await svc.click(ref="@e1", fast=True)
            assert stale.ok is False and stale.error is not None
            assert stale.error.code == ErrorCode.STALE_TARGET.value
            assert stale.error.details["reason"] == "stale_ref"
            assert stale.error.details["stale_ref"] is True
        finally:
            await svc.close()

    # If isolated-world eval transiently fails during page transition, read_page_fence falls back to Target.getTargets.
    class _TransitionSession:
        is_connected = True
        sid = "SID_T"
        tab_id = "TAB_T"

        async def evaluate_isolated(self, _expr: str, **_kw: Any) -> str:
            raise TimeoutError("navigating")

        async def get_page_targets(self) -> list[dict[str, Any]]:
            return [{"targetId": "TAB_T", "url": "https://example.invalid/jumped"}]

    fence = await read_page_fence(_TransitionSession())  # type: ignore[arg-type]
    assert fence["url"] == "https://example.invalid/jumped"
    assert "jumped" in fence["url_fingerprint"]


@pytest.mark.asyncio
async def test_item2_deep_scroll_scoped_all_snapshot_not_starved_by_offscreen_nodes(
    isolated_paths,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Populate 650 offscreen heading/text nodes above the fold, followed by visible buttons at scroll_y=1700.
    fake_browser.ax_nodes = []
    fake_browser.node_boxes = {}
    for i in range(1, 651):
        bnid = 1000 + i
        fake_browser.ax_nodes.append(
            {
                "nodeId": f"top-{i}",
                "ignored": False,
                "role": {"type": "role", "value": "heading"},
                "name": {"type": "computedString", "value": f"Above Fold Heading {i}"},
                "backendDOMNodeId": bnid,
                "properties": [],
            }
        )
        fake_browser.node_boxes[bnid] = (180.0, -1700.0 + i * 2.0, 260.0, 24.0)

    for j, label in enumerate(("编辑", "删除", "保存"), start=1):
        bnid = 5000 + j
        fake_browser.ax_nodes.append(
            {
                "nodeId": f"vis-{j}",
                "ignored": False,
                "role": {"type": "role", "value": "button"},
                "name": {"type": "computedString", "value": label},
                "backendDOMNodeId": bnid,
                "properties": [{"name": "focusable", "value": {"type": "boolean", "value": True}}],
            }
        )
        fake_browser.node_boxes[bnid] = (200.0 + j * 90.0, 240.0, 72.0, 32.0)

    # Simulate scrolled page (scroll_y=1700) in isolated page metadata.
    real_eval = RawCdpSession.evaluate_isolated

    async def _scrolled_eval(self, expr: str, *, await_promise: bool = False, timeout: float = 4.0):
        res = await real_eval(self, expr, await_promise=await_promise, timeout=timeout)
        if isinstance(res, str) and '"scroll_y"' in res:
            return res.replace('"scroll_y": 0', '"scroll_y": 1700').replace('"scroll_y":0', '"scroll_y":1700')
        return res

    monkeypatch.setattr(RawCdpSession, "evaluate_isolated", _scrolled_eval)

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
            snap = await svc.snapshot(region="150,100,720,650", interactive_only=False, include_elements=True)
            assert snap.ok is True and snap.data is not None
            names = {el["name"] for el in snap.data["elements"]}
            assert {"编辑", "删除", "保存"} <= names

            # An actually empty region includes an actionable [INFO] hint.
            empty_snap = await svc.snapshot(region="950,650,100,80")
            assert empty_snap.ok is True and empty_snap.data is not None
            assert empty_snap.data["element_count"] == 0
            assert "scoped snapshot returned 0 elements" in empty_snap.data["text"]
        finally:
            await svc.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dpr", "css_w", "css_h"),
    [
        (1.0, 1280, 800),
        (1.5, 1250, 766),
        (2.0, 1280, 800),
    ],
)
async def test_item3_hidpi_screenshot_defaults_to_css_1to1_and_reports_coord_scale(
    isolated_paths,
    fake_clock: FakeClock,
    dpr: float,
    css_w: int,
    css_h: int,
) -> None:
    captured_params: list[dict[str, Any]] = []

    class _HiDpiSession:
        is_connected = True
        sid = "SID_DPI"
        tab_id = "TAB_DPI"

        async def send(self, method: str, params: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
            if method == "Page.getLayoutMetrics":
                return {
                    "layoutViewport": {"clientWidth": int(round(css_w * dpr)), "clientHeight": int(round(css_h * dpr)), "pageX": 0, "pageY": 320},
                    "cssLayoutViewport": {"clientWidth": css_w, "clientHeight": css_h, "pageX": 0, "pageY": 320},
                    "cssContentSize": {"width": css_w, "height": 2800},
                    "cssVisualViewport": {"scale": 1.0, "pageX": 0, "pageY": 320},
                }
            if method == "Page.captureScreenshot":
                captured_params.append(dict(params or {}))
                clip = (params or {}).get("clip") or {}
                # Faithful Chromium CDP behavior: output_px = css_size * DPR * clip.scale.
                clip_scale = float(clip.get("scale", 1.0))
                base_w = float(clip.get("width", css_w))
                base_h = float(clip.get("height", css_h))
                w = int(round(base_w * dpr * clip_scale))
                h = int(round(base_h * dpr * clip_scale))
                return {"data": base64.b64encode(make_png_bytes(w, h)).decode("ascii")}
            return {}

        async def evaluate_isolated(self, _expr: str, **_kw: Any) -> Any:
            return f'{{"dpr": {dpr}}}'

    shots_dir = isolated_paths.screenshots_dir("default")
    sess = _HiDpiSession()

    # 1. Default viewport (scale=1.0) normalizes CDP clip.scale by DPR -> exact 1:1 CSS pixels at any DSF.
    out_1x = await capture_screenshot(sess, shots_dir, clock=fake_clock)  # type: ignore[arg-type]
    assert captured_params[-1]["clip"]["x"] == 0.0
    assert captured_params[-1]["clip"]["y"] == 320.0
    assert captured_params[-1]["clip"]["width"] == float(css_w)
    assert captured_params[-1]["clip"]["height"] == float(css_h)
    assert captured_params[-1]["clip"]["scale"] == pytest.approx(1.0 / dpr)
    assert out_1x["clip"] is None
    assert out_1x["image_width"] == css_w and out_1x["image_height"] == css_h
    assert out_1x["css_width"] == float(css_w) and out_1x["css_height"] == float(css_h)
    assert out_1x["coord_scale"] == 1.0 and out_1x["coord_space"] == "css_1to1"
    compact_1x = format_compact_response({"ok": True, "command": "screenshot", "data": out_1x, "meta": {"elapsed_ms": 40}})
    assert f"(css={css_w}x{css_h} 1:1)" in compact_1x

    # 2. Clipped region (default scale=1.0) also normalizes by DPR and keeps logical CSS scale in metadata.
    out_clip = await capture_screenshot(sess, shots_dir, clip="100,80,400,250", clock=fake_clock)  # type: ignore[arg-type]
    assert captured_params[-1]["clip"]["scale"] == pytest.approx(1.0 / dpr)
    assert out_clip["clip"] == {"x": 100.0, "y": 400.0, "width": 400.0, "height": 250.0, "scale": 1.0}
    assert out_clip["image_width"] == 400 and out_clip["image_height"] == 250
    assert out_clip["coord_scale"] == 1.0 and out_clip["coord_space"] == "css_1to1"

    # 3. Full-page screenshot (default scale=1.0) also normalizes by DPR.
    out_full = await capture_screenshot(sess, shots_dir, full_page=True, clock=fake_clock)  # type: ignore[arg-type]
    assert captured_params[-1]["captureBeyondViewport"] is True
    assert captured_params[-1]["clip"]["scale"] == pytest.approx(1.0 / dpr)
    assert out_full["image_width"] == css_w and out_full["image_height"] == 2800
    assert out_full["coord_scale"] == 1.0 and out_full["coord_space"] == "css_1to1"

    # 4. Explicit scale=1.5 outputs 1.5x CSS pixels regardless of screen DPR and reports conversion formula.
    out_15x = await capture_screenshot(sess, shots_dir, scale=1.5, clock=fake_clock)  # type: ignore[arg-type]
    assert captured_params[-1]["clip"]["scale"] == pytest.approx(1.5 / dpr)
    assert out_15x["image_width"] == int(round(css_w * 1.5))
    assert out_15x["coord_scale"] == 1.5 and out_15x["coord_space"] == "scaled_pixels"
    compact_15x = format_compact_response({"ok": True, "command": "screenshot", "data": out_15x, "meta": {"elapsed_ms": 50}})
    assert "scale=1.5" in compact_15x and "css_xy=img_xy/1.5" in compact_15x


@pytest.mark.asyncio
async def test_hidpi_screenshot_falls_back_to_layout_metrics_dpr_when_js_unavailable(
    isolated_paths,
    fake_clock: FakeClock,
) -> None:
    captured_clips: list[dict[str, Any]] = []

    class _NoJsHiDpiSession:
        is_connected = True
        sid = "SID_NOJS"
        tab_id = "TAB_NOJS"

        async def send(self, method: str, params: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
            if method == "Page.getLayoutMetrics":
                return {
                    "layoutViewport": {"clientWidth": 2560, "clientHeight": 1600, "pageX": 0, "pageY": 0},
                    "cssLayoutViewport": {"clientWidth": 1280, "clientHeight": 800, "pageX": 0, "pageY": 0},
                    "cssContentSize": {"width": 1280, "height": 1600},
                    "cssVisualViewport": {"scale": 1.0, "pageX": 0, "pageY": 0},
                }
            if method == "Page.captureScreenshot":
                clip = dict((params or {}).get("clip") or {})
                captured_clips.append(clip)
                w = int(round(float(clip.get("width", 1280)) * 2.0 * float(clip.get("scale", 1.0))))
                h = int(round(float(clip.get("height", 800)) * 2.0 * float(clip.get("scale", 1.0))))
                return {"data": base64.b64encode(make_png_bytes(w, h)).decode("ascii")}
            return {}

        async def evaluate_isolated(self, _expr: str, **_kw: Any) -> Any:
            raise TimeoutError("restricted page")

    out = await capture_screenshot(_NoJsHiDpiSession(), isolated_paths.screenshots_dir("default"), clock=fake_clock)  # type: ignore[arg-type]
    assert captured_clips[0]["scale"] == pytest.approx(0.5)
    assert out["viewport"]["device_scale_factor"] == pytest.approx(2.0)
    assert out["image_width"] == 1280 and out["image_height"] == 800
    assert out["coord_scale"] == 1.0 and out["coord_space"] == "css_1to1"


def test_item4_type_verification_warns_on_rich_text_length_mismatch_without_echoing_text() -> None:
    text_118 = "2022.09-2023.06 负责平台核心架构\n" + ("开发任务推进" * 15) + "完成!"
    assert len(text_118) == 118
    res = summarize_type_verification(
        {"probed": True, "editable": True, "value_length": 0},
        {"probed": True, "editable": True, "tag": "div", "value_length": 128},
        text=text_118,
        clear_first=True,
    )
    assert res["verification"]["length_mismatch"] is True
    assert res["verification"]["length_diff"] == 10
    assert res["verification_warning"] == "content_length_mismatch(expected=118,actual=128)"
    compact = format_compact_response(
        {"ok": True, "command": "type", "data": {"chars": 118, **res}, "meta": {"elapsed_ms": 95}}
    )
    assert "[WARN: content_length_mismatch(expected=118,actual=128)]" in compact
    assert "负责平台" not in compact

    # Clean match with 0 or benign 1-newline delta emits no warning.
    ok_res = summarize_type_verification(
        {"probed": True, "editable": True, "value_length": 0},
        {"probed": True, "editable": True, "tag": "textarea", "value_length": 118},
        text=text_118,
        clear_first=True,
    )
    assert ok_res["verification"]["length_mismatch"] is False
    assert "verification_warning" not in ok_res


@pytest.mark.asyncio
async def test_item5_pace_none_skips_intra_action_sleeps_while_brisk_keeps_human_typing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OONE_BROWSER_FAST_MODE", raising=False)
    store = ProfileStateStore(tmp_path / "state.db", profile="default")

    class _TypingSession:
        is_connected = True
        sid = "SID_TYPE"
        tab_id = "TAB_TYPE"
        cursor_pos = (100.0, 100.0)
        is_focus_emulation_active = True

        def __init__(self) -> None:
            self.inserts: list[str] = []

        async def send(self, method: str, params: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
            if method == "Input.insertText" and isinstance(params, dict):
                self.inserts.append(str(params.get("text") or ""))
            return {}

        async def evaluate_isolated(self, _expr: str, **_kw: Any) -> str:
            return '{"kind":"oone_input_state","probed":true,"editable":true,"disabled":false,"tag":"textarea","value_length":60}'

        async def get_page_targets(self) -> list[dict[str, Any]]:
            return [{"targetId": "TAB_TYPE", "url": "https://example.test/edit"}]

    long_cjk = "这是一段用于测试长文本输入速度的中文简历描述内容" * 3  # 69 CJK chars

    sleeps_none: list[float] = []

    async def _rec_none(sec: float) -> None:
        sleeps_none.append(sec)

    sess_none = _TypingSession()
    exec_none = ActionExecutor(sleep_fn=_rec_none)
    await exec_none.type_text(sess_none, store, profile="default", text=long_cjk, pace="none", fast=False)  # type: ignore[arg-type]
    assert sleeps_none == []
    assert "".join(sess_none.inserts) == long_cjk
    assert len(sess_none.inserts) <= 4  # fast 24-char IME chunks instead of 20+ tiny chunks

    sleeps_brisk: list[float] = []

    async def _rec_brisk(sec: float) -> None:
        sleeps_brisk.append(sec)

    sess_brisk = _TypingSession()
    exec_brisk = ActionExecutor(sleep_fn=_rec_brisk)
    await exec_brisk.type_text(sess_brisk, store, profile="default", text=long_cjk, pace="brisk", fast=False)  # type: ignore[arg-type]
    assert len(sleeps_brisk) > 10  # brisk preserves intra-action humanized cadence


@pytest.mark.asyncio
async def test_item6_and_item7_history_back_forward_and_stopped_last_url_resume(
    isolated_paths,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = build_parser()
    ns_b = parser.parse_args(["back", "--steps", "2"])
    assert ns_b.command == "back" and ns_b.steps == 2
    ns_f = parser.parse_args(["forward"])
    assert ns_f.command == "forward" and ns_f.steps == 1
    ns_r = parser.parse_args(["start", "--managed", "--resume"])
    assert ns_r.command == "start" and ns_r.resume_last_url is True

    # Wire CDP navigation history onto fake_browser for back/forward testing.
    hist_state: dict[str, Any] = {
        "index": 1,
        "entries": [
            {"id": 10, "url": "https://example.invalid/resume", "title": "Resume"},
            {"id": 11, "url": "https://example.invalid/edit-resume", "title": "Edit Resume"},
        ],
    }
    orig_send = RawCdpSession.send

    async def _hist_send(self, method: str, params: dict[str, Any] | None = None, *, session_id: str | None = None, timeout: float | None = None):
        if method == "Page.getNavigationHistory":
            return {"currentIndex": hist_state["index"], "entries": list(hist_state["entries"])}
        if method == "Page.navigateToHistoryEntry":
            eid = int((params or {}).get("entryId") or 0)
            for idx, entry in enumerate(hist_state["entries"]):
                if entry["id"] == eid:
                    hist_state["index"] = idx
                    fake_browser.set_tab_state(url=entry["url"], title=entry["title"])
                    break
            return {}
        return await orig_send(self, method, params, session_id=session_id, timeout=timeout)

    monkeypatch.setattr(RawCdpSession, "send", _hist_send)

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

            # Back returns to index 0 (`resume`), invalidates old snapshot, and records last_url.
            b_resp = await svc.back()
            assert b_resp.ok is True and b_resp.data is not None
            assert b_resp.data["navigated"] is True and b_resp.data["direction"] == "back"
            assert b_resp.data["url"] == "https://example.invalid/resume"
            assert "OK back" in format_compact_response(b_resp.model_dump())

            # Clicking old @e1 after back reports STALE_TARGET (stale_ref).
            after_back_click = await svc.click(ref="@e1", fast=True)
            assert after_back_click.ok is False and after_back_click.error is not None
            assert after_back_click.error.code == ErrorCode.STALE_TARGET.value

            # Second back at index 0 returns clean navigated=False (at_history_start).
            b2 = await svc.back()
            assert b2.ok is True and b2.data is not None
            assert b2.data["navigated"] is False and b2.data["reason"] == "at_history_start"

            # Forward via PageHandle advances back to index 1 (`edit-resume`).
            page = PageHandle(svc, profile="default", fast=True)
            fwd_data = await page.forward()
            assert fwd_data["navigated"] is True and fwd_data["url"] == "https://example.invalid/edit-resume"

            # Zero Runtime.enable across all history calls.
            assert "Runtime.enable" not in {c["method"] for c in fake_browser.received_commands}

            # Item #7: simulate persistent managed profile on disk, stop, inspect status last_url, and validate --resume.
            chrome_dir = isolated_paths.chrome_profile_dir("default") / "Default"
            chrome_dir.mkdir(parents=True, exist_ok=True)
            (chrome_dir / "Cookies").write_bytes(b"sqlite-cookie-marker")
            await svc.stop()

            st = await svc.status()
            assert st.ok is True and st.data is not None
            assert st.data["running"] is False
            assert st.data["last_url"] == "https://example.invalid/edit-resume"
            assert "--resume" in st.data["resume_hint"]
            compact_st = format_compact_response(st.model_dump())
            assert "last_url=https://example.invalid/edit-resume" in compact_st

            # Combining --url and --resume fails cleanly with INVALID_ARGS.
            bad_start = await svc.start(url="https://example.invalid/a", resume_last_url=True)
            assert bad_start.ok is False and bad_start.error is not None
            assert bad_start.error.code == ErrorCode.INVALID_ARGS.value

            # Re-starting with resume_last_url=True restores last_url cleanly.
            resumed = await svc.start(attach_only=True, port=fake_browser.port, resume_last_url=True)
            assert resumed.ok is True and resumed.data is not None
            assert resumed.data["resumed_last_url"] is True
            assert resumed.data["url"] == "https://example.invalid/edit-resume"

            # Re-starting WITHOUT --resume on about:blank preserves last_url and surfaces saved_last_url + resume_hint.
            await svc.stop()
            fake_browser.set_tab_state(url="about:blank", title="")
            bare_start = await svc.start(attach_only=True, port=fake_browser.port)
            assert bare_start.ok is True and bare_start.data is not None
            assert bare_start.data["resumed_last_url"] is False
            assert bare_start.data["url"] == "about:blank"
            assert bare_start.data["saved_last_url"] == "https://example.invalid/edit-resume"
            assert "--resume" in bare_start.data["resume_hint"]
            assert "[HINT] Saved last page" in format_compact_response(bare_start.model_dump())
        finally:
            await svc.close()


@pytest.mark.asyncio
async def test_navigate_with_recovery_aligns_timeout_and_recovers_transient_rpc_timeout_or_error() -> None:
    from oone_browser.errors import ActionTimeoutError
    from oone_browser.page_meta import navigate_with_recovery

    # 1. Transient Page.navigate RPC timeout landing on chrome-error:// -> retries once and succeeds; passes aligned timeout.
    class _RetryNavSession:
        is_connected = True
        sid = "SID_N"
        tab_id = "TAB_N"

        def __init__(self) -> None:
            self.timeouts: list[float | None] = []
            self.calls = 0

        def clear_isolated_worlds(self) -> None:
            pass

        async def navigate(self, _url: str, *, timeout: float | None = None) -> dict[str, Any]:
            self.timeouts.append(timeout)
            self.calls += 1
            if self.calls == 1:
                raise ActionTimeoutError("CDP command timed out: Page.navigate")
            return {"frameId": "F1"}

        async def evaluate_isolated(self, _expr: str, **_kw: Any) -> str:
            return '{"url":"chrome-error://chromewebdata/","title":"err","is_top":true,"ready_state":"complete"}'

        async def get_target_info(self, **_kw: Any) -> dict[str, Any]:
            return {"url": "chrome-error://chromewebdata/"}

    s1 = _RetryNavSession()
    meta1 = await navigate_with_recovery(s1, clean_url="https://www.zhipin.com/web/geek/resume", previous_url="about:blank", wait_timeout=20.0)  # type: ignore[arg-type]
    assert meta1 == {"retried": True, "recovered_from_rpc_timeout": False}
    assert s1.timeouts == [24.0, 24.0]

    # 2. RPC timeout after page ALREADY progressed to target URL -> recovers immediately without redundant second navigate.
    class _ProgressedSession(_RetryNavSession):
        async def evaluate_isolated(self, _expr: str, **_kw: Any) -> str:
            return '{"url":"https://www.zhipin.com/web/geek/resume","title":"BOSS","is_top":true,"ready_state":"interactive"}'

    s2 = _ProgressedSession()
    meta2 = await navigate_with_recovery(s2, clean_url="https://www.zhipin.com/web/geek/resume", previous_url="about:blank", wait_timeout=8.0)  # type: ignore[arg-type]
    assert meta2 == {"retried": False, "recovered_from_rpc_timeout": True}
    assert s2.calls == 1 and s2.timeouts == [12.0]

    # 3. Transient net::ERR_CONNECTION_RESET -> retries once and succeeds.
    class _TransientErrSession(_RetryNavSession):
        async def navigate(self, _url: str, *, timeout: float | None = None) -> dict[str, Any]:
            self.calls += 1
            return {"errorText": "net::ERR_CONNECTION_RESET"} if self.calls == 1 else {"frameId": "F1"}

    s3 = _TransientErrSession()
    meta3 = await navigate_with_recovery(s3, clean_url="https://www.zhipin.com/web/geek/resume", previous_url="about:blank")  # type: ignore[arg-type]
    assert meta3["retried"] is True and s3.calls == 2

    # 4. Persistent timeout on both attempts raises rich ACTION_TIMEOUT with error_page=True & retried=True.
    class _AlwaysTimeoutSession(_RetryNavSession):
        async def navigate(self, _url: str, *, timeout: float | None = None) -> dict[str, Any]:
            self.calls += 1
            raise ActionTimeoutError("CDP command timed out: Page.navigate")

    s4 = _AlwaysTimeoutSession()
    with pytest.raises(ActionTimeoutError) as exc_info:
        await navigate_with_recovery(s4, clean_url="https://www.zhipin.com/web/geek/resume", previous_url="about:blank")  # type: ignore[arg-type]
    assert s4.calls == 2
    assert exc_info.value.details["error_page"] is True
    assert exc_info.value.details["retried"] is True
