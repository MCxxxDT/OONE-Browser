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
    for hint in ("--with-diff", "--selector", "--region", "scroll_to_text", "contains", "hold_ms", "dialog_policy", "seconds"):
        assert hint in skill_md
