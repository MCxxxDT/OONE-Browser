"""Regression tests for P0-P3 lab fixes (kinematics/Fitts, closed shadow DOM, wait_change) & Issues #47/#48."""

from __future__ import annotations

import math
import random
import statistics
from pathlib import Path

import pytest

from oone_browser.cli import build_parser, main
from oone_browser.compact_output import format_compact_response
from oone_browser.core.input_cadence import bezier_mouse_path, fitts_move_duration_seconds
from oone_browser.errors import InvalidArgsError
from oone_browser.mcp_server import get_tool_definitions, resolve_mcp_toolset_specs
from oone_browser.models import ElementBounds, RecipeAnchor, SnapshotElement, SnapshotPayload
from oone_browser.page_read import wait_for_page_change
from oone_browser.platform.windows import WindowsPlatformAdapter
from oone_browser.recipes import resolve_anchor_in_snapshot
from oone_browser.snapshot_audit import _AX_VISIBILITY_AUDIT_JS_TEMPLATE


def test_p0_kinematics_straightness_and_fitts_law_in_human_band() -> None:
    rng = random.Random(42)
    straightness: list[float] = []
    max_step = 0.0
    fitts_pairs: list[tuple[float, float]] = []
    for _ in range(200):
        s = (rng.uniform(40, 260), rng.uniform(40, 260))
        e = (rng.uniform(360, 1080), rng.uniform(240, 720))
        w = rng.choice([20.0, 32.0, 48.0, 90.0])
        dist = math.hypot(e[0] - s[0], e[1] - s[1])
        pts = bezier_mouse_path(s, e, rng=rng)
        chain = [s, *pts]
        segs = [math.hypot(chain[i][0] - chain[i - 1][0], chain[i][1] - chain[i - 1][1]) for i in range(1, len(chain))]
        max_step = max(max_step, max(segs))
        straightness.append(dist / sum(segs))
        dur = fitts_move_duration_seconds(dist, w, rng=rng)
        fitts_pairs.append((math.log2(dist / w + 1.0), dur + 0.052))

    assert statistics.mean(straightness) <= 0.965
    assert max_step < 52.0
    mx = statistics.mean(x for x, _ in fitts_pairs)
    my = statistics.mean(y for _, y in fitts_pairs)
    slope = sum((x - mx) * (y - my) for x, y in fitts_pairs) / sum((x - mx) ** 2 for x, _ in fitts_pairs)
    tp = statistics.mean(x / y for x, y in fitts_pairs)
    assert slope > 0.04
    assert 3.5 <= tp <= 11.0


def test_p1_windows_profile_scan_skips_powershell_on_fresh_profile_dir(tmp_path: Path) -> None:
    missing_dir = tmp_path / "never_created"
    empty_dir = tmp_path / "empty_profile"
    empty_dir.mkdir()
    adapter = WindowsPlatformAdapter()
    assert adapter.find_profile_browser_processes(missing_dir) == []
    assert adapter.find_profile_browser_processes(empty_dir) == []


def test_p2_closed_shadow_host_rule_and_compatible_anchor_roles() -> None:
    assert "isClosedShadowHost" in _AX_VISIBILITY_AUDIT_JS_TEMPLATE

    snap = SnapshotPayload(
        snapshot_id="snap_1",
        target_id="tab_1",
        elements=[
            SnapshotElement(
                ref="@e1",
                role="clickable",
                name="确认提交",
                bounds=ElementBounds(x=10, y=10, width=100, height=32, center_x=60, center_y=26),
            ),
            SnapshotElement(
                ref="@e2",
                role="checkbox",
                name="开启状态",
                bounds=ElementBounds(x=10, y=60, width=40, height=24, center_x=30, center_y=72),
            ),
        ],
    )
    el1, reason1, cnt1 = resolve_anchor_in_snapshot(snap, RecipeAnchor(role="button", name_contains="确认提交"))
    assert reason1 == "ok" and cnt1 == 1 and el1 is not None and el1.ref == "@e1"
    el2, reason2, cnt2 = resolve_anchor_in_snapshot(snap, RecipeAnchor(role="switch", name="开启状态"))
    assert reason2 == "ok" and cnt2 == 1 and el2 is not None and el2.ref == "@e2"


def test_issue47_compact_output_real_payload_alignment_and_cli_error_flag(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. screenshot real image_width/image_height
    shot = format_compact_response(
        {
            "ok": True,
            "command": "screenshot",
            "data": {"path": "/tmp/a.png", "image_width": 1280, "image_height": 720, "format": "png", "bytes": 42000},
            "meta": {"elapsed_ms": 120},
        }
    )
    assert "1280x720" in shot and "0x0" not in shot

    # 2. navigate real partial & ready_state
    nav_partial = format_compact_response(
        {
            "ok": True,
            "command": "navigate",
            "data": {"partial": True, "completion_status": "partial", "ready_state": "interactive", "title": "Lab", "url": "https://oone.one/lab"},
            "meta": {"elapsed_ms": 950},
        }
    )
    assert "OK navigate partial(interactive)" in nav_partial

    # 3. dialogs real policy_applied
    dlg = format_compact_response(
        {
            "ok": True,
            "command": "click",
            "data": {"ref": "@e1", "x": 10, "y": 20},
            "meta": {"elapsed_ms": 50, "dialogs_handled": [{"type": "confirm", "message": "Proceed?", "policy_applied": "accept"}]},
        }
    )
    assert "[DIALOGS] confirm:Proceed?->accept" in dlg

    # 4. batch renders click/type/wait/aborted-skipped + inline diff fallback_reason
    batch_txt = format_compact_response(
        {
            "ok": False,
            "command": "batch",
            "data": {
                "total_steps": 4,
                "completed_steps": 2,
                "aborted_queue_count": 1,
                "results": [
                    {"index": 0, "op": "click", "ok": True, "skipped": False, "data": {"ref": "@e1", "x": 10, "y": 20}, "elapsed_ms": 120},
                    {"index": 1, "op": "type", "ok": True, "skipped": False, "data": {"chars": 6}, "elapsed_ms": 210},
                    {"index": 2, "op": "click", "ok": False, "skipped": False, "error": {"code": "STALE_TARGET", "message": "gone"}},
                    {"index": 3, "op": "wait", "ok": False, "skipped": True},
                ],
                "diff": {"snapshot_id": "snap_x", "delta_mode": False, "fallback_reason": "url_changed", "text": "[page] New"},
            },
            "meta": {"elapsed_ms": 400},
            "error": {"code": "STALE_TARGET", "message": "gone"},
        }
    )
    assert "step#0 click @e1 (10,20) 120ms" in batch_txt
    assert "step#1 type 6ch 210ms" in batch_txt
    assert "step#3 wait skipped(aborted)" in batch_txt
    assert "# snap=snap_x full(url_changed)" in batch_txt

    # 5. CLI InvalidArgsError honors -c
    monkeypatch.delenv("OONE_BROWSER_COMPACT", raising=False)
    code = main(["-c", "click", "--not-a-real-flag"])
    out = capsys.readouterr().out.strip()
    assert code == 2
    assert out.startswith("ERR cli INVALID_ARGS:")


def test_issue48_minimal_mcp_discoverability_and_combination_guards() -> None:
    parser = build_parser()
    mcp_help = parser._subparsers._group_actions[0].choices["mcp"].format_help()  # type: ignore[attr-defined]
    assert "minimal" in mcp_help

    assert len(get_tool_definitions("minimal")) == 5

    for combo in ("minimal,core", "all,minimal", "core,minimal"):
        with pytest.raises(InvalidArgsError) as exc_info:
            get_tool_definitions(combo)
        assert "minimal" in exc_info.value.details.get("valid_groups", [])

    with pytest.raises(InvalidArgsError) as exc_info:
        resolve_mcp_toolset_specs("bogus_group")
    assert "minimal" in exc_info.value.details.get("valid_groups", [])


async def test_p3_wait_for_page_change_emits_added_lines_immediately() -> None:
    responses = iter(
        [
            '{"found":true,"text":"Wave 0: idle"}',
            '{"found":true,"text":"Wave 0: idle"}',
            '{"found":true,"text":"Wave 0: idle\\nWave 1: reply code 4821"}',
        ]
    )

    class _FakeSession:
        async def evaluate_isolated(self, _expr: str, **_kwargs):
            return next(responses)

    async def _no_sleep(_sec: float) -> None:
        return None

    res = await wait_for_page_change(
        _FakeSession(),  # type: ignore[arg-type]
        selector="#watch-inbox",
        timeout=5.0,
        sleep_fn=_no_sleep,
    )
    assert res["changed"] is True
    assert res["added_lines"] == ["Wave 1: reply code 4821"]
    compact = format_compact_response({"ok": True, "command": "wait_change", "data": res, "meta": {"elapsed_ms": 180}})
    assert "OK wait_change changed=True" in compact
    assert "Wave 1: reply code 4821" in compact


async def test_option_a_residual_fixes_scroll_drift_refresh_and_long_soak_and_region_list(
    tmp_path: Path,
) -> None:
    from oone_browser.actions import ActionExecutor
    from oone_browser.core.clock import FakeClock
    from oone_browser.state_store import ProfileStateStore

    # 1. Ref bounds auto-refresh when window drifts by 42px (<= 48px tolerance).
    store = ProfileStateStore(tmp_path / "state.db", profile="default")
    store.save_snapshot(
        SnapshotPayload(
            snapshot_id="snap_scroll",
            target_id="tab_1",
            scroll_x=0.0,
            scroll_y=3000.0,
            viewport={"width": 1280.0, "height": 800.0},
            elements=[
                SnapshotElement(
                    ref="@e14",
                    role="button",
                    name="确认",
                    backend_node_id=77,
                    bounds=ElementBounds(x=100, y=500, width=80, height=36, center_x=140, center_y=518),
                )
            ],
        )
    )

    class _BoxSession:
        tab_id = "tab_1"
        sid = "sid_1"

        async def send(self, method: str, params: dict, **_kw):
            assert method == "DOM.getBoxModel" and params["backendNodeId"] == 77
            return {"model": {"border": [100, 458, 180, 458, 180, 494, 100, 494]}}

    executor = ActionExecutor()
    refreshed = await executor._refresh_drifted_elem_bounds(
        _BoxSession(),  # type: ignore[arg-type]
        store,
        store.load_snapshot().elements[0],  # type: ignore[union-attr]
        {"scroll_x": 0.0, "scroll_y": 3042.0},
    )
    assert refreshed.bounds.y == 458.0 and refreshed.bounds.center_y == 476.0

    # 2. Long-soak wait_change accepts timeout up to 660s and switches to 0.35s adaptive polling after 5s.
    clk = FakeClock()
    start_t = clk.monotonic()
    sleeps: list[float] = []

    async def _fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        clk.advance(sec)

    class _SoakSession:
        def __init__(self) -> None:
            self.n = 0

        async def evaluate_isolated(self, _expr: str, **_kw):
            self.n += 1
            if clk.monotonic() - start_t >= 180.0:
                return '{"found":true,"text":"idle\\nWave 1: code 9912"}'
            return '{"found":true,"text":"idle"}'

    soak_res = await wait_for_page_change(
        _SoakSession(),  # type: ignore[arg-type]
        selector="#watch-inbox",
        timeout=600.0,
        clock=clk,
        sleep_fn=_fake_sleep,
    )
    assert soak_res["changed"] is True
    assert soak_res["waited_seconds"] >= 180.0
    assert soak_res["added_lines"] == ["Wave 1: code 9912"]
    assert sleeps[0] == 0.15 and sleeps[-1] == 0.35

    # 3. minimal MCP browser_perceive schema accepts both string and [x,y,w,h] array for region/clip.
    from oone_browser.mcp_server import create_mcp_server
    from oone_browser.service import BrowserService

    svc = BrowserService()
    try:
        tools = await create_mcp_server(svc, toolsets="minimal").list_tools()
        perceive = next(t for t in tools if t.name == "browser_perceive")
        region_types = {opt.get("type") for opt in perceive.inputSchema["properties"]["region"].get("anyOf", [])}
        assert {"string", "array", "object"}.issubset(region_types)
    finally:
        await svc.close()

