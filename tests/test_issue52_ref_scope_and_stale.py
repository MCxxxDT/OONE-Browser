"""Tests for Issue #52: `snapshot --ref @eN` scoping and machine-readable stale_ref vs unknown_ref."""

from __future__ import annotations

from pathlib import Path
import random
from typing import Any

import pytest

from oone_browser.actions import ActionExecutor
from oone_browser.cli import build_parser
from oone_browser.compact_output import format_compact_response
from oone_browser.core.clock import FakeClock
from oone_browser.errors import ErrorCode, InvalidArgsError, OoneBrowserError, TargetNotFoundError
from oone_browser.models import ElementBounds, SnapshotElement, SnapshotPayload
from oone_browser.script_runner import PageHandle
from oone_browser.service import BrowserService
from oone_browser.snapshot import normalize_ref_token, resolve_ref_target
from oone_browser.state_store import ProfileStateStore
from fake_cdp import FakeCdpBrowser, FakeCdpHub


def _add_left_panel_container(fake_browser: FakeCdpBrowser) -> None:
    """Insert a focusable container wrapping elements 102 & 103 while excluding element 101 (x=600)."""
    fake_browser.ax_nodes.insert(
        0,
        {
            "nodeId": "panel-1",
            "ignored": False,
            "role": {"type": "role", "value": "group"},
            "name": {"type": "computedString", "value": "Left Filter Panel"},
            "backendDOMNodeId": 200,
            "properties": [{"name": "focusable", "value": {"type": "boolean", "value": True}}],
        },
    )
    fake_browser.node_boxes[200] = (200.0, 160.0, 320.0, 160.0)


@pytest.mark.asyncio
async def test_snapshot_ref_scope_and_selector_at_ref_and_stale_distinction(
    isolated_paths,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    fake_clock: FakeClock,
    fake_rng: random.Random,
) -> None:
    _add_left_panel_container(fake_browser)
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
            snap0 = await svc.snapshot(include_elements=True)
            assert snap0.ok is True and snap0.data is not None
            snap0_id = snap0.data["snapshot_id"]
            elements0 = snap0.data["elements"]
            panel_el = next(el for el in elements0 if el["name"] == "Left Filter Panel")
            outside_el = next(el for el in elements0 if el["backend_node_id"] == 101)
            panel_ref = panel_el["ref"]
            outside_ref = outside_el["ref"]
            assert snap0.data["element_count"] == 4

            # 1. `snapshot --ref @eN` scopes strictly to container's live bounding box and invalidates delta.
            ref_snap = await svc.snapshot(ref=panel_ref, since="last", include_elements=True)
            assert ref_snap.ok is True and ref_snap.data is not None
            assert ref_snap.data["delta_mode"] is False
            assert ref_snap.data["delta"]["fallback_reason"] == "scan_options_changed"
            assert ref_snap.data["scan_options"]["ref"] == panel_ref
            scoped_bnids = {el["backend_node_id"] for el in ref_snap.data["elements"]}
            assert 102 in scoped_bnids and 103 in scoped_bnids
            assert 101 not in scoped_bnids
            assert ref_snap.data["element_count"] == 3

            # 2. Previously valid ref outside the new scoped snapshot (`@e4`) is now STALE_TARGET (`reason=stale_ref`).
            stale_click = await svc.click(ref=outside_ref, fast=True)
            assert stale_click.ok is False and stale_click.error is not None
            assert stale_click.error.code == ErrorCode.STALE_TARGET.value
            assert stale_click.error.details["reason"] == "stale_ref"
            assert stale_click.error.details["stale_ref"] is True
            assert stale_click.error.details["previous_snapshot_id"] == snap0_id
            compact_stale = format_compact_response(stale_click.model_dump())
            assert "STALE_TARGET" in compact_stale and '"reason":"stale_ref"' in compact_stale

            # 3. Never-seen ref (`@e999`) returns INVALID_ARGS (`reason=unknown_ref`, `stale_ref=False`).
            unknown_click = await svc.click(ref="@e999", fast=True)
            assert unknown_click.ok is False and unknown_click.error is not None
            assert unknown_click.error.code == ErrorCode.INVALID_ARGS.value
            assert unknown_click.error.details["reason"] == "unknown_ref"
            assert unknown_click.error.details["stale_ref"] is False

            # 4. `--selector @eN` ergonomic alias works identically to `--ref @eN` (re-snap full first).
            full_snap = await svc.snapshot(include_elements=True)
            assert full_snap.ok is True and full_snap.data is not None
            panel_ref_2 = next(el["ref"] for el in full_snap.data["elements"] if el["name"] == "Left Filter Panel")
            sel_ref_snap = await svc.snapshot(selector=panel_ref_2, include_elements=True)
            assert sel_ref_snap.ok is True and sel_ref_snap.data is not None
            assert sel_ref_snap.data["scan_options"]["ref"] == panel_ref_2
            assert 101 not in {el["backend_node_id"] for el in sel_ref_snap.data["elements"]}

            # 5. Batch step and PageHandle.snapshot also forward `ref`.
            await svc.snapshot()
            batch_res = await svc.batch([{"op": "snapshot", "ref": panel_ref_2}], fast=True)
            assert batch_res.ok is True and batch_res.data is not None
            assert batch_res.data["results"][0]["data"]["element_count"] == 3

            await svc.snapshot()
            page = PageHandle(svc, profile="default", fast=True)
            page_snap = await page.snapshot(ref=panel_ref_2)
            assert page_snap["element_count"] == 3

            # 6. Mutual exclusivity between --ref and --region / --selector.
            conflict = await svc.snapshot(ref=panel_ref_2, region="0,0,100,100")
            assert conflict.ok is False and conflict.error is not None
            assert conflict.error.code == ErrorCode.INVALID_ARGS.value

            # 7. Removed/invisible container box on `snapshot --ref` returns STALE_TARGET (`zero_bounds`).
            await svc.snapshot()
            fake_browser.node_boxes.pop(200, None)
            gone_snap = await svc.snapshot(ref=panel_ref_2)
            assert gone_snap.ok is False and gone_snap.error is not None
            assert gone_snap.error.code == ErrorCode.STALE_TARGET.value
            assert gone_snap.error.details["stale_ref"] is True

            # Zero Runtime.enable across all commands.
            methods = {c["method"] for c in fake_browser.received_commands}
            assert "Runtime.enable" not in methods
        finally:
            await svc.close()


def test_ref_format_validation_and_cli_arg_registration(tmp_path: Path) -> None:
    parser = build_parser()
    ns = parser.parse_args(["snapshot", "--ref", "@e7"])
    assert ns.ref == "@e7"

    assert normalize_ref_token("e3") == "@e3"
    assert normalize_ref_token("@E12") == "@e12"
    for bad in ("", "@e0", "@foo", "button"):
        with pytest.raises(InvalidArgsError) as exc_info:
            normalize_ref_token(bad)
        assert exc_info.value.details.get("reason") == "invalid_ref_format"
        assert exc_info.value.details.get("stale_ref") is False

    store = ProfileStateStore(tmp_path / "state.db", profile="default")
    with pytest.raises(InvalidArgsError) as no_snap:
        resolve_ref_target(store, "@e1", active_target_id="TAB_1")
    assert no_snap.value.details.get("reason") == "no_snapshot"


@pytest.mark.asyncio
async def test_in_place_dom_detached_node_raises_stale_target_on_action_and_scoped_snapshot(tmp_path: Path) -> None:
    store = ProfileStateStore(tmp_path / "state.db", profile="default")
    elem = SnapshotElement(
        ref="@e2",
        role="button",
        name="Submit",
        backend_node_id=999,
        bounds=ElementBounds(x=100, y=100, width=120, height=40, center_x=160, center_y=120),
    )
    store.save_snapshot(
        SnapshotPayload(
            snapshot_id="snap_live",
            target_id="TAB_1",
            url="https://example.test/form",
            url_fingerprint="https://example.test/form",
            viewport={"width": 1280.0, "height": 800.0},
            scroll_x=0.0,
            scroll_y=0.0,
            element_count=1,
            elements=[elem],
            text="@e2 button Submit",
        )
    )

    class _DetachedSession:
        tab_id = "TAB_1"
        sid = "SID_1"
        is_connected = True

        async def send(self, method: str, params: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
            if method == "DOM.getBoxModel":
                raise OoneBrowserError(
                    ErrorCode.INTERNAL_ERROR,
                    'DOM.getBoxModel: {"code": -32000, "message": "No node with given id found"}',
                    recoverable=True,
                )
            if method == "Page.getLayoutMetrics":
                return {"cssLayoutViewport": {"clientWidth": 1280, "clientHeight": 800, "pageX": 0, "pageY": 0}}
            return {}

        async def evaluate_isolated(self, _expr: str, **_kw: Any) -> str:
            return '{"url":"https://example.test/form","scroll_x":0,"scroll_y":0,"viewport_w":1280,"viewport_h":800}'

    executor = ActionExecutor()
    with pytest.raises(TargetNotFoundError) as exc_act:
        await executor._refresh_drifted_elem_bounds(
            _DetachedSession(),  # type: ignore[arg-type]
            store,
            elem,
            {"url": "https://example.test/form", "url_fingerprint": "https://example.test/form", "viewport_w": 1280, "viewport_h": 800, "scroll_x": 0, "scroll_y": 0},
        )
    assert exc_act.value.code == ErrorCode.STALE_TARGET
    assert exc_act.value.details["reason"] == "dom_detached"
    assert exc_act.value.details["stale_ref"] is True

    from oone_browser.snapshot_delta import resolve_snapshot_scope_bounds

    with pytest.raises(TargetNotFoundError) as exc_scope:
        await resolve_snapshot_scope_bounds(_DetachedSession(), ref="@e2", store=store)  # type: ignore[arg-type]
    assert exc_scope.value.code == ErrorCode.STALE_TARGET
    assert exc_scope.value.details["reason"] == "dom_detached"
    assert exc_scope.value.details["stale_ref"] is True
