"""Regression tests for v0.8.0 interaction accuracy suite:
1. Visual reading order & form-control starvation protection in `snapshot`.
2. Pre-click disabled element guard & live isolated-world hit-test occlusion detection (+ `--force`).
3. Post-action deterministic verification for `type` (zero secret echo), `scroll` (actual delta & bounds),
   and `navigate` (explicit commit timeout & browser error-page detection).
"""

from __future__ import annotations

import json
import random
from typing import Any

import pytest

from oone_browser.cli import execute_cli_args
from oone_browser.core.clock import FakeClock
from oone_browser.core.transport import RawCdpSession
from oone_browser.errors import ErrorCode
from oone_browser.paths import BrowserPaths
from oone_browser.service import BrowserService

from fake_cdp import FakeCdpBrowser, FakeCdpHub


async def test_snapshot_visual_reading_order_and_form_starvation_protection(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    """Long link lists never starve form controls; final refs follow top-to-bottom left-to-right visual order."""
    # Build 60 top/sidebar links BEFORE a bottom form textbox and submit button in AX tree order.
    nodes: list[dict[str, Any]] = [
        {"nodeId": "1", "ignored": False, "role": {"value": "RootWebArea"}, "name": {"value": "Form Page"}, "backendDOMNodeId": 100}
    ]
    boxes: dict[int, tuple[float, float, float, float]] = {}

    for i in range(60):
        bid = 200 + i
        nodes.append(
            {
                "nodeId": str(bid),
                "ignored": False,
                "role": {"value": "link"},
                "name": {"value": f"Nav Item {i + 1}"},
                "backendDOMNodeId": bid,
                "properties": [{"name": "focusable", "value": {"value": True}}],
            }
        )
        # Deliberately out of visual order in AX tree: higher indices placed higher visually.
        row_y = 60.0 + (59 - i) * 10.0
        boxes[bid] = (40.0 + (i % 3) * 120.0, row_y, 100.0, 20.0)

    # Form inputs & submit button placed at the very end of AX tree, visually at bottom of page.
    nodes.extend(
        [
            {
                "nodeId": "901",
                "ignored": False,
                "role": {"value": "button"},
                "name": {"value": "提交申请"},
                "backendDOMNodeId": 901,
                "properties": [{"name": "focusable", "value": {"value": True}}],
            },
            {
                "nodeId": "902",
                "ignored": False,
                "role": {"value": "textbox"},
                "name": {"value": "备注说明"},
                "backendDOMNodeId": 902,
                "properties": [{"name": "focusable", "value": {"value": True}}],
            },
        ]
    )
    boxes[901] = (480.0, 740.0, 120.0, 38.0)  # right of textbox on same row
    boxes[902] = (180.0, 742.0, 260.0, 36.0)  # left of button on same visual band (within 12px)

    fake_browser.ax_nodes = nodes
    fake_browser.node_boxes = boxes

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            rng=fake_rng,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()

        # Even with tight max_elements=12, form textbox & submit button MUST survive truncation!
        res, code = await execute_cli_args(
            ["snapshot", "--max-elements", "12", "--include-elements"],
            service=svc,
        )
        assert res.ok is True and code == 0
        assert res.data is not None
        assert res.data["truncated"] is True
        elems = res.data["elements"]
        assert len(elems) == 12
        names = [e["name"] for e in elems]
        assert "备注说明" in names
        assert "提交申请" in names

        # Verify visual reading order: non-decreasing 12px Y-bands, left-to-right within same band.
        keys = [
            (int(round(e["bounds"]["y"] / 12.0)), round(e["bounds"]["x"], 1))
            for e in elems
        ]
        assert keys == sorted(keys)
        # Same visual row (y=742 vs y=740): left textbox ("备注说明" x=180) precedes right button ("提交申请" x=480).
        assert names.index("备注说明") < names.index("提交申请")
        # Sequential @e1..@e12 refs.
        assert [e["ref"] for e in elems] == [f"@e{i}" for i in range(1, 13)]


async def test_click_blocks_disabled_and_occluded_targets_and_honors_force(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Click blocks snapshot-disabled, live-DOM-disabled, and occluded targets unless --force is passed."""
    fake_browser.ax_nodes.append(
        {
            "nodeId": "6",
            "ignored": False,
            "role": {"type": "role", "value": "button"},
            "name": {"type": "computedString", "value": "已禁用提交"},
            "backendDOMNodeId": 105,
            "properties": [
                {"name": "focusable", "value": {"type": "boolean", "value": True}},
                {"name": "disabled", "value": {"type": "boolean", "value": True}},
            ],
        }
    )
    fake_browser.node_boxes[105] = (600.0, 500.0, 110.0, 36.0)

    hit_mode = {"state": "ok"}
    orig_eval = RawCdpSession.evaluate_isolated

    async def _patched_eval(self: RawCdpSession, expression: str, **kwargs: Any) -> Any:
        if "oone_hit_test" in expression:
            mode = hit_mode["state"]
            if mode == "live_disabled":
                return json.dumps(
                    {
                        "kind": "oone_hit_test",
                        "probed": True,
                        "disabled": True,
                        "occluded": False,
                        "occlusion_reason": "",
                        "hit_element": {"tag": "button", "role": "button", "text": "保存简历"},
                    }
                )
            if mode == "occluded":
                return json.dumps(
                    {
                        "kind": "oone_hit_test",
                        "probed": True,
                        "disabled": False,
                        "occluded": True,
                        "occlusion_reason": "covered_by_overlay_or_backdrop",
                        "hit_element": {"tag": "div", "role": "dialog", "text": "请先关闭弹窗 secret@example.com"},
                    }
                )
            return json.dumps(
                {
                    "kind": "oone_hit_test",
                    "probed": True,
                    "disabled": False,
                    "occluded": False,
                    "occlusion_reason": "",
                    "hit_element": {"tag": "button", "role": "button", "text": "保存简历"},
                }
            )
        return await orig_eval(self, expression, **kwargs)

    monkeypatch.setattr(RawCdpSession, "evaluate_isolated", _patched_eval)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            rng=fake_rng,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()
        snap_res, _ = await execute_cli_args(["snapshot", "--include-elements"], service=svc)
        assert snap_res.ok and snap_res.data is not None
        by_name = {el["name"]: el["ref"] for el in snap_res.data["elements"]}
        disabled_ref = by_name["已禁用提交"]
        save_ref = by_name["保存简历"]

        # 1. Snapshot-disabled button is blocked immediately with ZERO mouse events.
        fake_browser.received_commands.clear()
        r_dis, c_dis = await execute_cli_args(["--fast", "click", "--ref", disabled_ref], service=svc)
        assert r_dis.ok is False and c_dis == 11
        assert r_dis.error is not None and r_dis.error.code == ErrorCode.ELEMENT_DISABLED.value
        assert not any(cmd["method"] == "Input.dispatchMouseEvent" for cmd in fake_browser.received_commands)

        # 2. Live DOM disabled button (even when snapshot said enabled) is blocked with ZERO clicks.
        hit_mode["state"] = "live_disabled"
        fake_browser.received_commands.clear()
        r_ldis, c_ldis = await execute_cli_args(["--fast", "click", "--ref", save_ref], service=svc)
        assert r_ldis.ok is False and c_ldis == 11
        assert r_ldis.error is not None and r_ldis.error.code == ErrorCode.ELEMENT_DISABLED.value
        assert not any(cmd["method"] == "Input.dispatchMouseEvent" for cmd in fake_browser.received_commands)

        # 3. Occluded target covered by modal backdrop is blocked with redacted diagnostics & ZERO clicks.
        hit_mode["state"] = "occluded"
        fake_browser.received_commands.clear()
        r_occ, c_occ = await execute_cli_args(["--fast", "click", "--ref", save_ref], service=svc)
        assert r_occ.ok is False and c_occ == 11
        assert r_occ.error is not None and r_occ.error.code == ErrorCode.ELEMENT_OCCLUDED.value
        assert "secret@example.com" not in r_occ.model_dump_json()
        assert not any(cmd["method"] == "Input.dispatchMouseEvent" for cmd in fake_browser.received_commands)

        # 4. Explicit `--force` overrides occlusion guard and marks hit_test.forced=True.
        r_force, c_force = await execute_cli_args(["--fast", "click", "--ref", save_ref, "--force"], service=svc)
        assert r_force.ok is True and c_force == 0
        assert r_force.data is not None and r_force.data["hit_test"]["forced"] is True

        # 5. Clean hit-test returns hit_test.verified=True.
        hit_mode["state"] = "ok"
        r_ok, c_ok = await execute_cli_args(["--fast", "click", "--ref", save_ref], service=svc)
        assert r_ok.ok is True and c_ok == 0
        assert r_ok.data is not None and r_ok.data["hit_test"]["verified"] is True
        assert r_ok.data["hit_test"]["tag"] == "button"


async def test_type_post_action_verification_without_leaking_secrets(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`type` reports length-based verification without ever echoing typed text, and flags non-editable targets."""
    input_state = {"editable": True, "disabled": False, "tag": "input", "input_type": "password", "len": 0}
    orig_eval = RawCdpSession.evaluate_isolated
    orig_handle = FakeCdpBrowser.handle_command

    def _patched_handle(self: FakeCdpBrowser, msg: dict[str, Any]) -> dict[str, Any]:
        params = msg.get("params") or {}
        if input_state["editable"]:
            if msg.get("method") == "Input.insertText":
                input_state["len"] += len(str(params.get("text") or ""))
            elif msg.get("method") == "Input.dispatchKeyEvent" and params.get("type") == "char":
                input_state["len"] += len(str(params.get("text") or ""))
        return orig_handle(self, msg)

    async def _patched_eval(self: RawCdpSession, expression: str, **kwargs: Any) -> Any:
        if "oone_input_state" in expression:
            return json.dumps(
                {
                    "kind": "oone_input_state",
                    "probed": True,
                    "editable": input_state["editable"],
                    "disabled": input_state["disabled"],
                    "readonly": False,
                    "tag": input_state["tag"],
                    "input_type": input_state["input_type"],
                    "value_length": input_state["len"],
                }
            )
        return await orig_eval(self, expression, **kwargs)

    monkeypatch.setattr(FakeCdpBrowser, "handle_command", _patched_handle)
    monkeypatch.setattr(RawCdpSession, "evaluate_isolated", _patched_eval)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            rng=fake_rng,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()

        # 1. Editable password input -> verified=True, exact length delta, ZERO plaintext echo!
        secret_pw = "MyTopSecretPass#2026"
        r1, c1 = await execute_cli_args(["--fast", "type", "--text", secret_pw], service=svc)
        assert r1.ok is True and c1 == 0
        assert r1.data is not None
        assert secret_pw not in r1.model_dump_json()
        ver = r1.data["verification"]
        assert ver["verified"] is True
        assert ver["editable"] is True
        assert ver["value_length_before"] == 0
        assert ver["value_length_after"] == len(secret_pw)
        assert ver["value_length_delta"] == len(secret_pw)

        # 2. Non-editable active element (<body>) -> honest verified=False + verification_warning!
        input_state.update({"editable": False, "tag": "body", "input_type": "body", "len": 0})
        r2, c2 = await execute_cli_args(["--fast", "type", "--text", "hello"], service=svc)
        assert r2.ok is True and c2 == 0
        assert r2.data is not None
        assert r2.data["verification"]["verified"] is False
        assert r2.data["verification_warning"] == "active_element_not_editable"

        # 3. Disabled active input -> fails fast with ELEMENT_DISABLED!
        input_state.update({"editable": False, "disabled": True, "tag": "input", "input_type": "text"})
        r3, c3 = await execute_cli_args(["--fast", "type", "--text", "blocked"], service=svc)
        assert r3.ok is False and c3 == 11
        assert r3.error is not None and r3.error.code == ErrorCode.ELEMENT_DISABLED.value


async def test_scroll_reports_actual_observed_displacement_and_boundaries(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`scroll` returns real observed scroll displacement and boundary flags instead of blindly echoing requested delta."""
    scroll_sim = {"win_y": 400.0, "win_max": 640.0, "has_container": False, "c_y": 0.0, "c_max": 0.0}
    orig_eval = RawCdpSession.evaluate_isolated
    orig_handle = FakeCdpBrowser.handle_command

    def _patched_handle(self: FakeCdpBrowser, msg: dict[str, Any]) -> dict[str, Any]:
        if msg.get("method") == "Input.dispatchMouseEvent" and (msg.get("params") or {}).get("type") == "mouseWheel":
            dy = float((msg.get("params") or {}).get("deltaY") or 0.0)
            if scroll_sim["has_container"]:
                scroll_sim["c_y"] = max(0.0, min(scroll_sim["c_max"], scroll_sim["c_y"] + dy))
            else:
                scroll_sim["win_y"] = max(0.0, min(scroll_sim["win_max"], scroll_sim["win_y"] + dy))
        return orig_handle(self, msg)

    async def _patched_eval(self: RawCdpSession, expression: str, **kwargs: Any) -> Any:
        if "oone_scroll_state" in expression:
            return json.dumps(
                {
                    "kind": "oone_scroll_state",
                    "probed": True,
                    "window_scroll_x": 0.0,
                    "window_scroll_y": round(scroll_sim["win_y"], 1),
                    "window_max_scroll_y": scroll_sim["win_max"],
                    "window_at_top": scroll_sim["win_y"] <= 1.0,
                    "window_at_bottom": scroll_sim["win_y"] >= scroll_sim["win_max"] - 2.0,
                    "has_container": scroll_sim["has_container"],
                    "container_scroll_y": round(scroll_sim["c_y"], 1),
                    "container_max_scroll_y": scroll_sim["c_max"],
                    "container_at_top": scroll_sim["c_y"] <= 1.0,
                    "container_at_bottom": scroll_sim["c_y"] >= scroll_sim["c_max"] - 2.0,
                }
            )
        return await orig_eval(self, expression, **kwargs)

    monkeypatch.setattr(FakeCdpBrowser, "handle_command", _patched_handle)
    monkeypatch.setattr(RawCdpSession, "evaluate_isolated", _patched_eval)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            rng=fake_rng,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()

        # 1. Request dy=500 when only 240px remain -> reports actual_delta_y=240.0, requested=500.0, at_bottom=True!
        r1, c1 = await execute_cli_args(["--fast", "scroll", "--dy", "500"], service=svc)
        assert r1.ok is True and c1 == 0
        assert r1.data is not None
        assert r1.data["requested_delta_y"] == 500.0
        assert r1.data["delta_y"] == 240.0
        assert r1.data["actual_delta_y"] == 240.0
        assert r1.data["moved"] is True
        assert r1.data["at_bottom"] is True
        assert r1.data["scroll_target"] == "window"

        # 2. Scroll again while already at bottom -> reports actual_delta_y=0.0, moved=False!
        r2, c2 = await execute_cli_args(["--fast", "scroll", "--dy", "300"], service=svc)
        assert r2.ok is True and c2 == 0
        assert r2.data is not None
        assert r2.data["delta_y"] == 0.0
        assert r2.data["moved"] is False
        assert r2.data["at_bottom"] is True

        # 3. Scrollable inner container -> tracks container displacement accurately!
        scroll_sim.update({"has_container": True, "c_y": 50.0, "c_max": 800.0})
        r3, c3 = await execute_cli_args(
            ["--fast", "scroll", "--dy", "180", "--x", "300", "--y", "300"],
            service=svc,
        )
        assert r3.ok is True and c3 == 0
        assert r3.data is not None
        assert r3.data["scroll_target"] == "container"
        assert r3.data["actual_delta_y"] == 180.0
        assert r3.data["scroll_y_before"] == 50.0
        assert r3.data["scroll_y_after"] == 230.0
        assert r3.data["moved"] is True
        assert r3.data["at_bottom"] is False


async def test_navigate_reports_commit_timeout_and_error_page_instead_of_silent_success(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`navigate` fails with ACTION_TIMEOUT on commit timeout or browser error page instead of silently returning ok."""
    nav_mode = {"mode": "normal"}
    orig_handle = FakeCdpBrowser.handle_command

    def _patched_handle(self: FakeCdpBrowser, msg: dict[str, Any]) -> dict[str, Any]:
        if msg.get("method") == "Page.navigate":
            if nav_mode["mode"] == "stuck":
                # Simulate a stalled server: URL stays at previous URL & readyState stays loading.
                self.ready_state = "loading"
                return {"id": msg["id"], "result": {"frameId": "main-frame"}}
            if nav_mode["mode"] == "error_page":
                t = self._target_for_session(msg.get("sessionId"))
                if t is not None:
                    t["url"] = "chrome-error://chromewebdata/"
                self.ready_state = "complete"
                return {"id": msg["id"], "result": {"frameId": "main-frame"}}
        return orig_handle(self, msg)

    monkeypatch.setattr(FakeCdpBrowser, "handle_command", _patched_handle)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            rng=fake_rng,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()

        # 1. Normal navigation commits cleanly and explicitly reports committed=True.
        r_ok, c_ok = await execute_cli_args(
            ["navigate", "https://example.invalid/dashboard", "--wait-timeout", "1.0"],
            service=svc,
        )
        assert r_ok.ok is True and c_ok == 0
        assert r_ok.data is not None
        assert r_ok.data["committed"] is True
        assert r_ok.data["ready_state"] == "complete"

        # 2. Stalled navigation past --wait-timeout -> fails with ACTION_TIMEOUT (exit 12), NOT silent ok!
        nav_mode["mode"] = "stuck"
        r_to, c_to = await execute_cli_args(
            ["navigate", "https://example.invalid/slow-endpoint", "--wait-timeout", "0.3"],
            service=svc,
        )
        assert r_to.ok is False and c_to == 12
        assert r_to.error is not None and r_to.error.code == ErrorCode.ACTION_TIMEOUT.value
        assert r_to.error.details["timed_out"] is True
        assert r_to.error.details["committed"] is False

        # 3. Navigation landing on chrome-error:// -> fails fast with error_page=True!
        nav_mode["mode"] = "error_page"
        r_err, c_err = await execute_cli_args(
            ["navigate", "https://unreachable.invalid/fail", "--wait-timeout", "1.0"],
            service=svc,
        )
        assert r_err.ok is False and c_err == 12
        assert r_err.error is not None and r_err.error.code == ErrorCode.ACTION_TIMEOUT.value
        assert r_err.error.details["error_page"] is True
        assert r_err.error.details["committed"] is False
