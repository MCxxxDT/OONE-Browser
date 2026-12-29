"""Regression tests for speed, token efficiency, auto-daemon, inline `--with-diff`, scoped snapshots, and right-skewed kinematics."""

from __future__ import annotations

import json
import math
from pathlib import Path
import random
import statistics
from unittest.mock import AsyncMock, patch

import pytest

from oone_browser.core.clock import FakeClock
from oone_browser.core.input_cadence import (
    bezier_mouse_path,
    evaluate_input_distributions,
    mouse_burst_group_size,
    sample_mouse_burst_delay,
    sigma_lognormal_progress,
)
from oone_browser.daemon import ProfileDaemonServer, maybe_ensure_daemon_for_profile
from oone_browser.errors import ErrorCode
from oone_browser.models import CommandResponse
from oone_browser.service import BrowserService
from oone_browser.state_store import ProfileStateStore

from fake_cdp import FakeCdpBrowser, FakeCdpHub


def test_sigma_lognormal_right_skewed_kinematics_keeps_rtpv_below_054() -> None:
    # 1. Pure progress curve peaks early (u in [0.22, 0.42]) rather than symmetric 0.50.
    samples = [sigma_lognormal_progress(i / 200.0, skew=0.68) for i in range(201)]
    deltas = [samples[i + 1] - samples[i] for i in range(200)]
    peak_u = (deltas.index(max(deltas)) + 0.5) / 200.0
    assert 0.22 <= peak_u <= 0.42

    # 2. Full statistical distribution check remains green.
    dist = evaluate_input_distributions(seed=2026)
    assert dist["mouse_trajectory"]["bell_curve_pass_ratio"] >= 0.90
    assert dist["typing_cadence"]["content_hierarchy_ok"] is True

    # 3. 150 random strokes with burst timing stay comfortably below rtPV < 0.54 and max_step < 55px.
    rng = random.Random(2026)
    rtpvs: list[float] = []
    max_step = 0.0
    for _ in range(150):
        start = (rng.uniform(40, 220), rng.uniform(40, 220))
        end = (rng.uniform(460, 1080), rng.uniform(360, 720))
        pts = bezier_mouse_path(start, end, rng=rng)
        prev, t, idx = start, 0.0, 0
        vel_trace: list[tuple[float, float]] = []
        while idx < len(pts):
            prog = (idx + 1) / len(pts)
            bs = min(mouse_burst_group_size(prog, len(pts), rng=rng), len(pts) - idx)
            dt = max(0.004, sample_mouse_burst_delay(prog, bs, rng=rng))
            seg = 0.0
            for j in range(bs):
                pt = pts[idx + j]
                d = math.hypot(pt[0] - prev[0], pt[1] - prev[1])
                max_step = max(max_step, d)
                seg += d
                prev = pt
            t += dt
            vel_trace.append((t, seg / dt))
            idx += bs
        peak_t = max(vel_trace, key=lambda kv: kv[1])[0]
        rtpvs.append(peak_t / max(t, 1e-6))

    assert statistics.median(rtpvs) < 0.40
    assert sum(1 for v in rtpvs if v < 0.54) / len(rtpvs) >= 0.98
    assert max_step < 55.0


async def test_auto_daemon_for_profile_triggers_and_auto_exits_on_stop(
    isolated_paths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("IN_PYTEST", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("OONE_BROWSER_NO_AUTO_DAEMON", raising=False)

    mock_ensure = AsyncMock(return_value={"running": True, "started_new": True})
    with patch("oone_browser.daemon.ensure_daemon_running", mock_ensure):
        # Empty profile `status` must NOT spawn an orphan daemon.
        assert await maybe_ensure_daemon_for_profile(isolated_paths, "default", method="status", params={}) is False
        mock_ensure.assert_not_awaited()

        # `start` auto-spawns warm daemon with `auto_exit_on_stop=True`.
        assert await maybe_ensure_daemon_for_profile(isolated_paths, "default", method="start", params={"managed_only": True}) is True
        assert mock_ensure.await_count == 1
        assert mock_ensure.await_args.kwargs.get("auto_exit_on_stop") is True

        # Active saved profile state (`cdp_port > 0`) auto-warms daemon on subsequent commands.
        store = ProfileStateStore(isolated_paths.state_db_path("default"), profile="default")
        store.update_session(cdp_port=9222, cdp_http="http://127.0.0.1:9222", ownership="managed")
        assert await maybe_ensure_daemon_for_profile(isolated_paths, "default", method="snapshot", params={}) is True
        assert mock_ensure.await_count == 2

        # Env opt-out disables auto-daemon immediately.
        monkeypatch.setenv("OONE_BROWSER_NO_AUTO_DAEMON", "1")
        assert await maybe_ensure_daemon_for_profile(isolated_paths, "default", method="start", params={}) is False

    # Auto-started daemon exits cleanly when `stop` succeeds; manual daemon stays alive.
    class _DummySvc:
        paths = isolated_paths

    auto_srv = ProfileDaemonServer(_DummySvc(), profile="default", auto_exit_on_stop=True)  # type: ignore[arg-type]
    manual_srv = ProfileDaemonServer(_DummySvc(), profile="default", auto_exit_on_stop=False)  # type: ignore[arg-type]
    ok_stop_reply = {"ok": True, "response": CommandResponse(ok=True, command="stop", profile="default").model_dump()}
    auto_srv._maybe_trigger_auto_exit("stop", ok_stop_reply)
    manual_srv._maybe_trigger_auto_exit("stop", ok_stop_reply)
    assert auto_srv._stop_event.is_set() is True
    assert manual_srv._stop_event.is_set() is False


async def test_inline_with_diff_and_scoped_snapshot_end_to_end(
    isolated_paths,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    monkeypatch: pytest.MonkeyPatch,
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
            first_snap_id = snap0.data["snapshot_id"]
            assert snap0.data["element_count"] >= 2

            # 1. `click --with-diff` attaches compact delta & updates cached snapshot in same CDP session.
            c_resp = await svc.click(ref="e1", fast=True, with_diff=True)
            assert c_resp.ok is True and c_resp.data is not None
            diff = c_resp.data.get("diff")
            assert isinstance(diff, dict)
            assert diff["snapshot_id"] != first_snap_id
            assert diff["delta_mode"] is True
            assert diff.get("base_snapshot_id") == first_snap_id
            assert isinstance(diff["text"], str) and diff["text"]

            # 2. `batch --with-diff` attaches post-batch inline diff.
            b_resp = await svc.batch([{"op": "key", "key": "Tab"}], fast=True, with_diff=True)
            assert b_resp.ok is True and b_resp.data is not None
            assert isinstance(b_resp.data.get("diff"), dict)
            assert b_resp.data["diff"]["delta_mode"] is True

            # 3. `snapshot --region` filters strictly to elements inside the CSS box and invalidates `--since` on scope switch.
            reg_snap = await svc.snapshot(region="0,0,260,260", since="last")
            assert reg_snap.ok is True and reg_snap.data is not None
            assert reg_snap.data["delta_mode"] is False
            assert reg_snap.data["delta"]["fallback_reason"] == "scan_options_changed"
            assert reg_snap.data["element_count"] < snap0.data["element_count"]

            # 4. `snapshot --selector` resolves bounds via isolated evaluation (zero Runtime.enable).
            from oone_browser.core.transport import RawCdpSession

            real_eval = RawCdpSession.evaluate_isolated

            async def _fake_eval(self, expr: str, *, await_promise: bool = False, timeout: float = 4.0):
                if "document.querySelector(" in expr and "#missing" in expr:
                    return json.dumps({"found": False})
                if "document.querySelector(" in expr and "#left-card" in expr:
                    return json.dumps({"found": True, "x": 0.0, "y": 0.0, "width": 260.0, "height": 260.0})
                return await real_eval(self, expr, await_promise=await_promise, timeout=timeout)

            monkeypatch.setattr(RawCdpSession, "evaluate_isolated", _fake_eval)
            sel_snap = await svc.snapshot(selector="#left-card")
            assert sel_snap.ok is True and sel_snap.data is not None
            assert sel_snap.data["element_count"] == reg_snap.data["element_count"]

            miss_snap = await svc.snapshot(selector="#missing")
            assert miss_snap.ok is False and miss_snap.error is not None
            assert miss_snap.error.code == ErrorCode.STALE_TARGET.value

            both_snap = await svc.snapshot(region="0,0,200,200", selector="#left-card")
            assert both_snap.ok is False and both_snap.error is not None
            assert both_snap.error.code == ErrorCode.INVALID_ARGS.value

            # Zero Runtime.enable across all commands above!
            methods = {c["method"] for c in fake_browser.received_commands}
            assert "Runtime.enable" not in methods
        finally:
            await svc.close()


def test_skill_md_slim_token_budget_and_essential_schema_hints() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    skill_md = (repo_root / "skills" / "oone-browser" / "SKILL.md").read_text(encoding="utf-8")
    assert len(skill_md) < 5800
    for hint in ("-c", "--compact", "--with-diff", "--selector", "--region", "scroll_to_text", "contains", "hold_ms", "dialog_policy", "seconds"):
        assert hint in skill_md


def test_compact_output_slims_payloads_and_preserves_all_safety_signals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from oone_browser.cli import build_parser
    from oone_browser.compact_output import format_compact_response, is_compact_output_enabled

    # 1. Flag & env precedence: explicit --no-compact overrides OONE_BROWSER_COMPACT=1; -c works before or after subcommand.
    parser = build_parser()
    monkeypatch.setenv("OONE_BROWSER_COMPACT", "1")
    assert is_compact_output_enabled(parser.parse_args(["status"]).output_compact) is True
    assert is_compact_output_enabled(parser.parse_args(["--no-compact", "status"]).output_compact) is False
    assert is_compact_output_enabled(parser.parse_args(["status", "--no-compact"]).output_compact) is False
    monkeypatch.delenv("OONE_BROWSER_COMPACT", raising=False)
    assert is_compact_output_enabled(parser.parse_args(["status"]).output_compact) is False
    assert is_compact_output_enabled(parser.parse_args(["-c", "click", "--ref", "e1"]).output_compact) is True
    assert is_compact_output_enabled(parser.parse_args(["click", "--ref", "e1", "-c"]).output_compact) is True

    # 2. Compact snapshot drops JSON wrapper & escaping while keeping raw text and PUA bboxes.
    snap_resp = {
        "ok": True,
        "command": "snapshot",
        "profile": "default",
        "data": {
            "snapshot_id": "snap_abc123",
            "delta_mode": True,
            "base_snapshot_id": "snap_prev",
            "url_fingerprint": "f" * 64,
            "content_fingerprint": "c" * 64,
            "text": '[PAGE DELTA] snap_prev->snap_abc123\n+ @e9 [button] "提交" (100,200 80x32)',
            "pua_spans": [{"ref": "@e5", "raw_text": "\ue001", "bbox": [10, 20, 40, 18]}],
        },
        "meta": {"elapsed_ms": 88, "visibility": "visible_foreground", "ownership": "managed"},
        "error": None,
    }
    raw_json_len = len(json.dumps(snap_resp, ensure_ascii=False, separators=(",", ":")))
    compact_snap = format_compact_response(snap_resp)
    assert len(compact_snap) < raw_json_len * 0.65
    assert "# snap=snap_abc123 delta=snap_prev" in compact_snap
    assert '+ @e9 [button] "提交"' in compact_snap
    assert "[PUA]" in compact_snap and "[10,20,40,18]" in compact_snap

    # 3. Safety alerts (paused_and_resumed, dialogs, new_tabs, main_world_fallback) are never dropped.
    takeover_resp = {
        "ok": True,
        "command": "click",
        "profile": "default",
        "data": {
            "paused_and_resumed": True,
            "action_skipped_for_recheck": True,
            "pause_reason": "user_takeover",
            "waited_seconds": 12.5,
            "current_page": {"url": "https://example.invalid/after"},
        },
        "meta": {
            "dialogs_handled": [{"type": "confirm", "message": "Sure?", "policy_applied": "accept"}],
            "new_tabs_opened": ["TAB-99"],
            "main_world_fallback": True,
        },
        "error": None,
    }
    compact_takeover = format_compact_response(takeover_resp)
    assert "[PAUSED_AND_RESUMED]" in compact_takeover
    assert "action_skipped_for_recheck=true" in compact_takeover
    assert "[DIALOGS]" in compact_takeover and "confirm:Sure?->accept" in compact_takeover
    assert "[NEW_TABS] TAB-99" in compact_takeover
    assert "[WARN] main_world_fallback=true" in compact_takeover

    # 4. Batch error preserves failed step, code, message, and inline diff text.
    batch_err = {
        "ok": False,
        "command": "batch",
        "profile": "default",
        "data": {
            "total_steps": 4,
            "completed_steps": 2,
            "aborted_queue_count": 1,
            "results": [
                {"index": 0, "op": "click", "ok": True, "skipped": False, "data": {"x": 10, "y": 20}},
                {"index": 1, "op": "type", "ok": True, "skipped": False, "data": {"chars": 5}},
                {"index": 2, "op": "scroll_to_text", "ok": False, "skipped": False, "error": {"code": "ASSERTION_FAILED", "message": "not found"}},
                {"index": 3, "op": "click", "ok": False, "skipped": True},
            ],
            "diff": {"snapshot_id": "snap_z", "delta_mode": False, "text": "[page] Latest\n@e1 button \"Retry\" [1,2,3,4]"},
        },
        "meta": {"elapsed_ms": 950},
        "error": {"code": "ASSERTION_FAILED", "message": "not found", "details": {"needles": ["ROW #133"]}},
    }
    compact_err = format_compact_response(batch_err)
    assert "ERR batch ASSERTION_FAILED: not found" in compact_err
    assert "step#2 scroll_to_text ERR ASSERTION_FAILED" in compact_err
    assert '@e1 button "Retry"' in compact_err

