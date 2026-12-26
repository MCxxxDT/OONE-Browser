"""Regression tests covering QA handoff P0-1..P0-4, P1-1..P1-4, and selected safe P2-1..P2-3 fixes."""

from __future__ import annotations

import json
from typing import Any

import pytest

from oone_browser.batch import parse_batch_steps
from oone_browser.cli import execute_cli_args
from oone_browser.core.clock import FakeClock
from oone_browser.core.redaction import detect_pua_font_obfuscation, redact_url
from oone_browser.core.transport import RawCdpSession
from oone_browser.errors import ErrorCode, InvalidArgsError
from oone_browser.models import ElementBounds, PacingSnapshot, SnapshotElement, SnapshotPayload, ViewportMetrics
from oone_browser.page_meta import build_url_fingerprint
from oone_browser.paths import BrowserPaths
from oone_browser.screenshot import parse_clip_spec
from oone_browser.service import BrowserService
from oone_browser.snapshot import resolve_ref_target
from oone_browser.snapshot_delta import assign_stable_refs, can_compute_delta, compute_snapshot_delta
from oone_browser.snapshot_dom import audit_ax_elements_visibility

from fake_cdp import FakeCdpBrowser, FakeCdpHub


def _el(
    ref: str,
    role: str,
    name: str,
    x: float,
    y: float,
    w: float = 80.0,
    h: float = 30.0,
    backend_id: int = 0,
) -> SnapshotElement:
    return SnapshotElement(
        ref=ref,
        role=role,
        name=name,
        bounds=ElementBounds(x=x, y=y, width=w, height=h, center_x=x + w / 2, center_y=y + h / 2),
        backend_node_id=backend_id,
    )


def test_p0_3_delta_prevents_cross_pane_ref_drift_and_detects_content_and_option_changes() -> None:
    # 1. Cross-pane ref drift: left sidebar 'More' at (297, 127) must keep @e20,
    # while a new right-pane 'More' at (1131, 86) must get a fresh @e21 (NEVER steal @e20).
    prev = SnapshotPayload(
        snapshot_id="snap_prev",
        target_id="TAB1",
        url="https://example.invalid/chat",
        url_fingerprint="https://example.invalid/chat",
        title="Chat",
        content_fingerprint="hash_a",
        scan_options={"interactive_only": True, "include_offscreen": False, "max_elements": 120},
        element_count=1,
        elements=[_el("@e20", "clickable", "More", 257.0, 112.0, backend_id=0)],
    )
    # Put right-pane 'More' BEFORE left-pane 'More' in visual order (y=86 < y=112) just like real split-pane!
    new_els = [
        _el("", "clickable", "More", 1091.0, 71.0, backend_id=0),
        _el("", "clickable", "More", 257.0, 112.0, backend_id=0),
    ]
    assign_stable_refs(new_els, prev)
    assert new_els[1].ref == "@e20"  # Original left sidebar 'More' keeps @e20.
    assert new_els[0].ref == "@e21"  # New right header 'More' gets fresh @e21.

    # Even if left 'More' temporarily disappeared, right-pane 'More' (dx=834px) must NOT steal @e20!
    only_right = [_el("", "clickable", "More", 1091.0, 71.0, backend_id=0)]
    assign_stable_refs(only_right, prev)
    assert only_right[0].ref == "@e21"

    # 2. Split-pane main content change with identical interactive controls must NOT report [NO CHANGES].
    cur_same_els = prev.model_copy(
        update={"snapshot_id": "snap_cur", "content_fingerprint": "hash_b"}
    )
    delta_meta, delta_text = compute_snapshot_delta(cur_same_els, prev)
    assert delta_meta["content_changed"] is True
    assert "[NO CHANGES]" not in delta_text
    assert "[CONTENT]" in delta_text

    # 3. Mismatched include_offscreen option must cleanly fall back instead of emitting fake removals.
    ok_delta, reason = can_compute_delta(
        target_id="TAB1",
        url_fingerprint="https://example.invalid/chat",
        previous_snapshot=prev,
        current_scan_options={"interactive_only": True, "include_offscreen": True, "max_elements": 120},
    )
    assert ok_delta is False and reason == "scan_options_changed"

    # 4. Harmless tracking params normalize while entity/page params remain distinct.
    assert build_url_fingerprint("https://example.invalid/items?page=1&utm_source=nav&spm=123") == build_url_fingerprint(
        "https://example.invalid/items?page=1"
    )
    assert build_url_fingerprint("https://example.invalid/items?id=1") != build_url_fingerprint(
        "https://example.invalid/items?id=2"
    )


def test_p0_4_pua_font_obfuscation_and_p2_1_generic_url_redaction() -> None:
    pua_res = detect_pua_font_obfuscation("Salary \ue034\ue031-\ue037\ue031K")
    assert pua_res["detected"] is True
    assert pua_res["count"] == 4
    assert len(pua_res["samples"]) >= 1
    assert detect_pua_font_obfuscation("Normal 30-60K text")["detected"] is False

    # Generic identity query parameters are redacted while keeping domain neutrality.
    redacted = redact_url("https://example.invalid/profile?username=alice_demo&user_id=98765&tab=info")
    assert "alice_demo" not in redacted
    assert "98765" not in redacted
    assert "tab=info" in redacted


async def test_p0_1_ax_visibility_audit_drops_hidden_and_strips_hidden_modal_text() -> None:
    class _FakeSession:
        async def evaluate_isolated(self, _expr: str, **_kw: Any) -> str:
            return json.dumps({"dropped": [0], "cleaned": {"1": "Swap Phone"}})

    els = [
        _el("@e1", "button", "Hidden Dropdown Item", 500.0, 200.0),
        _el("@e2", "button", "Swap Phone Confirm exchanging phone number? Cancel OK", 600.0, 400.0),
    ]
    audited = await audit_ax_elements_visibility(
        _FakeSession(),  # type: ignore[arg-type]
        els,
        include_offscreen=False,
        vp_w=1280.0,
        vp_h=800.0,
    )
    assert len(audited) == 1
    assert audited[0].name == "Swap Phone"


async def test_p1_1_per_tab_snapshot_cache_tab_close_and_explicit_tab_option(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    # Add a second open tab in the fake browser.
    tab_a = fake_browser.targets[0]["targetId"]
    tab_b = fake_browser.add_tab("https://example.invalid/second", "Second Tab")

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()

        # 1. Snapshot tab A, then snapshot tab B using explicit --tab without changing active tab.
        s_a, code_a = await execute_cli_args(["snapshot", "--tab", tab_a], service=svc)
        assert s_a.ok is True and code_a == 0 and s_a.data["target_id"] == tab_a
        s_b, code_b = await execute_cli_args(["snapshot", "--tab", tab_b], service=svc)
        assert s_b.ok is True and code_b == 0 and s_b.data["target_id"] == tab_b

        # 2. Resolving @e1 on tab A still finds tab A's cached snapshot (no STALE_TARGET)!
        store = svc.get_store("default")
        resolved_a = resolve_ref_target(store, "@e1", active_target_id=tab_a, live_fence=None)
        assert resolved_a.ref == "@e1"

        # 3. Close tab B via `oone-browser tab close <tab_b>`.
        c_res, c_code = await execute_cli_args(["tab", "close", tab_b], service=svc)
        assert c_res.ok is True and c_code == 0
        assert c_res.data["closed"] is True
        assert c_res.data["closed_target_id"] == tab_b
        assert any(c["method"] == "Target.closeTarget" for c in fake_browser.received_commands)


async def test_p1_2_select_tab_skips_activate_when_minimized(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tab_b = fake_browser.add_tab("https://example.invalid/bg", "BG")
    fake_browser.window_bounds["windowState"] = "minimized"
    monkeypatch.setattr("oone_browser.core.window_host.query_win32_window_visibility", lambda _p: "unknown")

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            listening_pids_fn=lambda _p: set(),
            probe_ports=(9222,),
        )
        await svc.start()
        fake_browser.received_commands.clear()

        res, code = await execute_cli_args(["tab", tab_b], service=svc)
        assert res.ok is True and code == 0
        assert res.data.get("activation_skipped_minimized") is True
        assert not any(c["method"] == "Target.activateTarget" for c in fake_browser.received_commands)


async def test_p1_3_negative_center_occluded_and_p1_4_array_region_and_field_errors(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    # P1-4: array clip/region & field-name validation error.
    assert parse_clip_spec([0, 0, 1266, 160]) == {"x": 0.0, "y": 0.0, "width": 1266.0, "height": 160.0}
    steps = parse_batch_steps([{"op": "read", "region": [0, 0, 1266, 160]}])
    assert steps[0].region == [0.0, 0.0, 1266.0, 160.0]
    with pytest.raises(InvalidArgsError) as ei:
        parse_batch_steps([{"op": "read", "region": 12345}])
    assert "region" in ei.value.message

    # P1-3: negative-center element rejected as ELEMENT_OCCLUDED unless --force.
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
        tab_url = fake_browser.targets[0]["url"]
        store = svc.get_store("default")
        store.save_snapshot(
            SnapshotPayload(
                snapshot_id="snap_neg",
                target_id=tab_id,
                url=tab_url,
                url_fingerprint=build_url_fingerprint(tab_url),
                viewport=ViewportMetrics(width=1280, height=800),
                element_count=1,
                elements=[
                    SnapshotElement(
                        ref="@e1",
                        role="link",
                        name="Clipped Top Link",
                        bounds=ElementBounds(x=16.0, y=-25.0, width=48.0, height=30.0, center_x=40.0, center_y=-10.0),
                    )
                ],
            )
        )
        res, code = await execute_cli_args(["--fast", "click", "--ref", "@e1"], service=svc)
        assert res.ok is False and code != 0
        assert res.error is not None and res.error.code == ErrorCode.ELEMENT_OCCLUDED.value


async def test_p2_1_logs_filters_and_p2_3_hover_and_pacing_reset(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_eval = RawCdpSession.evaluate_isolated

    async def _diag_eval(self: RawCdpSession, expr: str, *, await_promise: bool = False, timeout: float = 5.0) -> Any:
        if "oone_page_diagnostics" in expr:
            return json.dumps(
                {
                    "kind": "oone_page_diagnostics",
                    "current_url": "https://example.invalid/spa/route-2",
                    "ready_state": "complete",
                    "navigation": [{"name": "https://example.invalid/spa/route-1", "type": "navigate", "status": 200, "duration_ms": 120, "dom_interactive_ms": 80}],
                    "resources": [
                        {"url": "https://example.invalid/t.gif?apm=1", "initiator": "img", "status": 200, "transfer_bytes": 42, "duration_ms": 5},
                        {"url": "https://example.invalid/api/orders", "initiator": "fetch", "status": 200, "transfer_bytes": 800, "duration_ms": 40},
                    ],
                    "visible_alerts": [],
                }
            )
        return await orig_eval(self, expr, await_promise=await_promise, timeout=timeout)

    monkeypatch.setattr(RawCdpSession, "evaluate_isolated", _diag_eval)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()

        # P2-1: logs --initiator fetch --exclude-url t.gif + spa_route_changed
        l_res, l_code = await execute_cli_args(
            ["logs", "--initiator", "fetch,xhr", "--exclude-url", "t.gif,apm"],
            service=svc,
        )
        assert l_res.ok is True and l_code == 0
        assert l_res.data["spa_route_changed"] is True
        urls = [r["url"] for r in l_res.data["performance_resources"]]
        assert urls == ["https://example.invalid/api/orders"]

        # P2-3: hover CLI command & wait --reset-pacing
        h_res, h_code = await execute_cli_args(["--fast", "hover", "--x", "300", "--y", "240", "--dwell-ms", "150"], service=svc)
        assert h_res.ok is True and h_code == 0
        assert h_res.data["dwell_ms"] == 150

        store = svc.get_store("default")
        store.record_pacing(PacingSnapshot(consecutive_actions=14, total_actions=20, next_recommended_cooldown_seconds=65.0))
        w_res, w_code = await execute_cli_args(["wait", "--reset-pacing"], service=svc)
        assert w_res.ok is True and w_code == 0
        assert w_res.data["pacing_reset"] is True
        assert store.load_state().pacing.consecutive_actions == 0
        assert store.load_state().pacing.next_recommended_cooldown_seconds == 0.0
