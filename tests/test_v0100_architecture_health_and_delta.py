"""Offline regression tests for v0.10.0:
- Issue #15 & #7(#5): Architecture health gate (service facade size < 800, acyclic platform/core
  boundaries, broad `except Exception` <= 35, McCabe complexity ratchet, zero reverse window_host imports).
- Issue #16: Incremental delta snapshot (`snapshot --since <snapshot_id|last>`), stable `@eN` refs
  across same-URL SPA mutations, clean full fallback on URL change / unknown snapshot ID, batch
  incremental snapshot support, and delta token savings verification.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import random
from typing import Any

from oone_browser.cli import execute_cli_args
from oone_browser.core import window_host as window_host_mod
from oone_browser.core.clock import FakeClock
from oone_browser.paths import BrowserPaths
from oone_browser.platform import get_platform_adapter, listening_pids_on_port, resolve_port_pids
from oone_browser.service import BrowserService

from fake_cdp import FakeCdpBrowser, FakeCdpHub

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_arch_checker():
    script = REPO_ROOT / "scripts" / "check_architecture.py"
    spec = importlib.util.spec_from_file_location("oone_check_architecture", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_issue15_architecture_health_boundaries_and_budgets() -> None:
    """Enforce acyclic layer boundaries, thin service facade (<800L), broad-except cap, and C901 ratchet."""
    checker = _load_arch_checker()
    report = checker.run_architecture_audit()
    assert report["ok"] is True, f"Architecture audit violations: {report['violations']}"
    assert report["broad_except_count"] <= 35
    service_lines = len((REPO_ROOT / "src" / "oone_browser" / "service.py").read_text(encoding="utf-8").splitlines())
    assert service_lines < 800


def test_issue7_platform_ports_boundary_and_compat_reexport() -> None:
    """`platform/` owns listening-PID probes cleanly with zero imports from `core/window_host.py`."""
    for py_file in (REPO_ROOT / "src" / "oone_browser" / "platform").glob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        assert "window_host" not in src, f"Reverse window_host import found in {py_file.name}"

    assert callable(listening_pids_on_port)
    assert callable(window_host_mod.listening_pids_on_port)
    assert resolve_port_pids(9222, {101, 102}, None) == {101, 102}
    assert resolve_port_pids(9222, None, lambda p: {p + 1}) == {9223}
    adapter = get_platform_adapter("linux", listening_pids_fn=lambda p: {777})
    assert adapter.os_name == "linux"


def _populate_spa_page(browser: FakeCdpBrowser) -> tuple[list[dict[str, Any]], dict[int, tuple[float, float, float, float]]]:
    nodes: list[dict[str, Any]] = [
        {"nodeId": "1", "ignored": False, "role": {"value": "RootWebArea"}, "name": {"value": "Workspace"}, "backendDOMNodeId": 100}
    ]
    boxes: dict[int, tuple[float, float, float, float]] = {}
    for i in range(40):
        bid = 200 + i
        nodes.append(
            {
                "nodeId": str(bid),
                "ignored": False,
                "role": {"value": "link"},
                "name": {"value": f"Record #{i + 1}"},
                "backendDOMNodeId": bid,
                "properties": [{"name": "focusable", "value": {"value": True}}],
            }
        )
        boxes[bid] = (40.0 + (i % 4) * 250.0, 50.0 + (i // 4) * 34.0, 210.0, 26.0)
    controls = [
        (501, "textbox", "Title", (120.0, 520.0, 300.0, 36.0), False),
        (502, "button", "Save Draft", (460.0, 520.0, 120.0, 36.0), False),
        (503, "button", "Archive", (600.0, 520.0, 110.0, 36.0), False),
    ]
    for bid, role, name, box, disabled in controls:
        props = [{"name": "focusable", "value": {"value": True}}]
        if disabled:
            props.append({"name": "disabled", "value": {"value": True}})
        nodes.append(
            {
                "nodeId": str(bid),
                "ignored": False,
                "role": {"value": role},
                "name": {"value": name},
                "backendDOMNodeId": bid,
                "properties": props,
            }
        )
        boxes[bid] = box
    browser.ax_nodes = nodes
    browser.node_boxes = boxes
    return nodes, boxes


async def test_issue16_incremental_delta_snapshot_preserves_stable_refs_and_cuts_tokens(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    """`snapshot --since <id|last>` keeps stable `@eN` refs, omits unchanged nodes, and supports clicking new & old refs."""
    base_nodes, base_boxes = _populate_spa_page(fake_browser)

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

        # Baseline full compact snapshot
        r0, c0 = await execute_cli_args(["snapshot"], service=svc)
        assert r0.ok is True and c0 == 0 and r0.data is not None
        snap0_id = str(r0.data["snapshot_id"])
        full_bytes = len(r0.model_dump_json().encode("utf-8"))

        r0_full, _ = await execute_cli_args(["snapshot", "--include-elements"], service=svc)
        assert r0_full.data is not None
        snap0_full_id = str(r0_full.data["snapshot_id"])
        orig_refs = {el["name"]: el["ref"] for el in r0_full.data["elements"]}
        save_ref = orig_refs["Save Draft"]
        title_ref = orig_refs["Title"]
        archive_ref = orig_refs["Archive"]

        # Same-URL SPA mutation: Save Draft becomes disabled, Archive removed, Confirm Modal added.
        mutated_nodes = [dict(n) for n in base_nodes if n.get("backendDOMNodeId") != 503]
        for n in mutated_nodes:
            if n.get("backendDOMNodeId") == 502:
                n["properties"] = [
                    {"name": "focusable", "value": {"value": True}},
                    {"name": "disabled", "value": {"value": True}},
                ]
        mutated_nodes.append(
            {
                "nodeId": "999",
                "ignored": False,
                "role": {"value": "button"},
                "name": {"value": "Confirm Modal"},
                "backendDOMNodeId": 999,
                "properties": [{"name": "focusable", "value": {"value": True}}],
            }
        )
        fake_browser.ax_nodes = mutated_nodes
        fake_browser.node_boxes = {**base_boxes, 999: (420.0, 260.0, 140.0, 38.0)}

        # Incremental delta relative to explicit snapshot_id
        r_delta, c_delta = await execute_cli_args(["snapshot", "--since", snap0_full_id], service=svc)
        assert r_delta.ok is True and c_delta == 0 and r_delta.data is not None
        assert r_delta.data["delta_mode"] is True
        assert r_delta.data["base_snapshot_id"] == snap0_full_id
        delta = r_delta.data["delta"]
        assert delta["mode"] == "delta"
        assert delta["added_count"] == 1
        assert delta["changed_count"] == 1
        assert delta["removed_count"] == 1
        assert delta["unchanged_count"] == 41
        assert save_ref in delta["changed_refs"]
        assert archive_ref in delta["removed_refs"]
        added_ref = delta["added_refs"][0]
        assert added_ref not in orig_refs.values()
        assert "[PAGE DELTA]" in r_delta.data["text"]
        assert "Confirm Modal" in r_delta.data["text"]
        assert "Record #1" not in r_delta.data["text"]  # unchanged elements omitted!

        # Verify substantial token/byte savings vs full compact snapshot
        delta_bytes = len(r_delta.model_dump_json().encode("utf-8"))
        assert delta_bytes < full_bytes * 0.55

        # Both unchanged ref (`Title`) and newly added ref (`Confirm Modal`) remain clickable against fresh snapshot
        r_click_new, c_click_new = await execute_cli_args(["--fast", "click", "--ref", added_ref], service=svc)
        assert r_click_new.ok is True and c_click_new == 0
        r_click_old, c_click_old = await execute_cli_args(["--fast", "click", "--ref", title_ref], service=svc)
        assert r_click_old.ok is True and c_click_old == 0

        # Repeated `--since last` with no further changes emits concise NO CHANGES delta
        r_same, c_same = await execute_cli_args(["snapshot", "--since", "last"], service=svc)
        assert r_same.ok is True and c_same == 0 and r_same.data is not None
        assert r_same.data["delta_mode"] is True
        assert r_same.data["delta"]["added_count"] == 0
        assert r_same.data["delta"]["changed_count"] == 0
        assert r_same.data["delta"]["removed_count"] == 0
        assert "[NO CHANGES]" in r_same.data["text"]

        # History lookup against earlier snap0_id still works
        r_old_base, c_old_base = await execute_cli_args(["snapshot", "--since", snap0_id], service=svc)
        assert r_old_base.ok is True and c_old_base == 0 and r_old_base.data is not None
        assert r_old_base.data["delta_mode"] is True


async def test_issue16_delta_snapshot_fallback_and_batch_integration(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    """Delta mode falls back cleanly on URL change or unknown ID, and works inside `batch`."""
    _populate_spa_page(fake_browser)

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

        r0, _ = await execute_cli_args(["snapshot"], service=svc)
        assert r0.data is not None
        snap0_id = str(r0.data["snapshot_id"])

        # 1. Unknown snapshot ID -> clean full fallback
        r_miss, c_miss = await execute_cli_args(["snapshot", "--since", "snap_missing999"], service=svc)
        assert r_miss.ok is True and c_miss == 0 and r_miss.data is not None
        assert r_miss.data["delta_mode"] is False
        assert r_miss.data["delta"]["mode"] == "full_fallback"
        assert r_miss.data["delta"]["fallback_reason"] == "snapshot_not_found"

        # 2. Batch step with `{"op": "snapshot", "since": "last"}`
        steps = json.dumps(
            [
                {"op": "snapshot", "since": "last"},
                {"op": "read", "max_chars": 200},
            ]
        )
        r_batch, c_batch = await execute_cli_args(["--fast", "batch", "--steps", steps], service=svc)
        assert r_batch.ok is True and c_batch == 0 and r_batch.data is not None
        step0_data = r_batch.data["results"][0]["data"]
        assert step0_data["delta_mode"] is True

        # 3. URL navigation -> delta relative to snap0_id cleanly falls back to full snapshot
        fake_browser.set_tab_state(url="https://example.invalid/different-page", title="Other Page")
        r_nav, c_nav = await execute_cli_args(["snapshot", "--since", snap0_id], service=svc)
        assert r_nav.ok is True and c_nav == 0 and r_nav.data is not None
        assert r_nav.data["delta_mode"] is False
        assert r_nav.data["delta"]["mode"] == "full_fallback"
        assert r_nav.data["delta"]["fallback_reason"] == "url_changed"
