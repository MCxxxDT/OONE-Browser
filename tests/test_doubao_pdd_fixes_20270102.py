"""Regression tests for Doubao PDD field-test report (2027-01-02): overlay, drag sorting, and upload honesty."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import random
import time
from typing import Any

import pytest

from oone_browser.action_drag import _apply_to_pos_anchor, run_drag_with_probe
from oone_browser.cli import build_parser
from oone_browser.compact_output import format_compact_response
from oone_browser.core.clock import FakeClock
from oone_browser.core.human_input import HumanInput
from oone_browser.file_transfer import upload_files_on_session
from oone_browser.models import BatchStep
from oone_browser.overlay.manager import OverlayManager
from oone_browser.overlay.protocol import write_overlay_info
from oone_browser.overlay.windows_overlay import WindowsOverlayApp
from oone_browser.service import BrowserService
from oone_browser.state_store import ProfileStateStore

from fake_cdp import FakeCdpBrowser, FakeCdpHub


class _RecordingOverlay:
    """Minimal overlay test double recording start/lease/action calls."""

    def __init__(self, *, fail_start: bool = False) -> None:
        self.fail_start = fail_start
        self.starts: list[dict[str, Any]] = []
        self.leases: list[dict[str, Any]] = []
        self.actions: list[dict[str, Any]] = []
        self.targets: list[dict[str, Any]] = []

    def start(self, **kw: Any) -> dict[str, Any]:
        self.starts.append(dict(kw))
        if self.fail_start:
            raise OSError("simulated overlay launch failure")
        return {"running": True, "started_new": True}

    def stop(self, profile: str = "default") -> dict[str, Any]:
        return {"stopped": True, "profile": profile}

    def status(self, profile: str = "default") -> dict[str, Any]:
        return {"running": not self.fail_start, "profile": profile}

    def notify_lease(self, profile: str, **kw: Any) -> bool:
        self.leases.append({"profile": profile, **kw})
        return True

    def notify_action(self, profile: str, command: str, *, label: str | None = None) -> bool:
        self.actions.append({"profile": profile, "command": command, "label": label})
        return True

    def notify_viewport(self, *_a: Any, **_kw: Any) -> bool:
        return True

    def notify_target(self, profile: str, pids: list[int], *, hwnd: int | None = None) -> bool:
        self.targets.append({"profile": profile, "pids": list(pids), "hwnd": hwnd})
        return True

    def notify_cursor(self, *_a: Any, **_kw: Any) -> bool:
        return True

    def notify_control(self, *_a: Any, **_kw: Any) -> bool:
        return True


@pytest.mark.asyncio
async def test_overlay_opt_out_not_poisoned_by_space_and_meta_surfaces_warnings_and_show_wakes(
    isolated_paths,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ov = _RecordingOverlay()
    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            rng=fake_rng,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(fake_browser.port,),
            overlay_manager=ov,  # type: ignore[arg-type]
            auto_overlay=True,
            listening_pids_fn=lambda _p: [os.getpid()],
        )
        try:
            # 1. Space host start (`overlay=False, persist_overlay_opt_out=False`) MUST NOT write `.overlay_disabled`.
            r_space = await svc.start(
                attach_only=True,
                port=fake_browser.port,
                overlay=False,
                persist_overlay_opt_out=False,
            )
            assert r_space.ok is True
            assert not isolated_paths.overlay_disabled_flag_path("default").exists()

            # 2. Explicit user `start --no-overlay` writes `.overlay_disabled`, and control commands warn in meta & compact!
            r_optout = await svc.start(attach_only=True, port=fake_browser.port, overlay=False)
            assert r_optout.ok is True
            assert isolated_paths.overlay_disabled_flag_path("default").is_file()

            snap_dis = await svc.snapshot()
            assert snap_dis.ok is True
            assert snap_dis.meta.overlay is not None
            assert snap_dis.meta.overlay["disabled"] is True
            assert "overlay_disabled" in snap_dis.meta.overlay["warning"]
            compact_dis = format_compact_response(snap_dis.model_dump())
            assert "[OVERLAY_WARN] overlay_disabled" in compact_dis

            # 3. Normal `start` clears `.overlay_disabled`; simulate live overlay info on disk.
            isolated_paths.overlay_disabled_flag_path("default").unlink(missing_ok=True)
            write_overlay_info(
                isolated_paths,
                "default",
                {"profile": "default", "pid": os.getpid(), "udp_port": 55555, "cdp_port": fake_browser.port, "token": "t"},
            )
            monkeypatch.setattr(
                "oone_browser.services.control_ops.is_overlay_process_alive",
                lambda *_a, **_kw: {"pid": os.getpid(), "cdp_port": fake_browser.port},
            )

            # Minimized window surfaces warning in meta.overlay & compact output.
            monkeypatch.setattr("oone_browser.core.window_host.query_win32_window_visibility", lambda _p: "minimized")
            fake_browser.window_bounds["windowState"] = "minimized"
            snap_min = await svc.snapshot()
            assert snap_min.ok is True
            assert snap_min.meta.overlay is not None
            assert snap_min.meta.overlay["running"] is True
            assert snap_min.meta.overlay["overlay_shown"] is False
            assert "window_minimized_overlay_hidden" in snap_min.meta.overlay["warning"]
            assert "[OVERLAY_WARN] window_minimized_overlay_hidden" in format_compact_response(snap_min.model_dump())

            # 4. Calling `show()` wakes the overlay lease immediately once window becomes visible!
            ov.leases.clear()
            monkeypatch.setattr("oone_browser.core.window_host.query_win32_window_visibility", lambda _p: "visible_foreground")
            fake_browser.window_bounds["windowState"] = "normal"
            shown = await svc.show()
            assert shown.ok is True
            assert any(item["profile"] == "default" and item.get("hold_seconds", 0) > 0 for item in ov.leases)
            assert shown.meta.overlay is not None
            assert shown.meta.overlay["overlay_shown"] is True
            assert "warning" not in shown.meta.overlay
        finally:
            await svc.close()


@pytest.mark.asyncio
async def test_overlay_ensure_error_is_recorded_not_silently_swallowed(
    isolated_paths,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    fake_clock: FakeClock,
    fake_rng: random.Random,
) -> None:
    ov = _RecordingOverlay(fail_start=True)
    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            rng=fake_rng,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(fake_browser.port,),
            overlay_manager=ov,  # type: ignore[arg-type]
            auto_overlay=True,
            listening_pids_fn=lambda _p: [os.getpid()],
        )
        try:
            # Start without overlay first, then run snapshot so `_ensure_overlay_for_command` hits fail_start.
            await svc.start(attach_only=True, port=fake_browser.port, overlay=False, persist_overlay_opt_out=False)
            snap = await svc.snapshot()
            assert snap.ok is True
            assert snap.meta.overlay is not None
            assert "simulated overlay launch failure" in snap.meta.overlay.get("error", "")
            assert "[OVERLAY_WARN] overlay_start_failed" in format_compact_response(snap.model_dump())
        finally:
            await svc.close()


def test_overlay_manager_start_refreshes_lease_when_existing_helper_is_alive(
    isolated_paths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr = OverlayManager(isolated_paths)
    sent: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr("oone_browser.overlay.manager.ping_overlay_udp", lambda *_a, **_kw: {"running": True, "pid": 99})
    monkeypatch.setattr(mgr, "_emit", lambda _prof, kind, payload: sent.append((kind, payload)) or True)

    res = mgr.start(profile="default", cdp_port=9222, target_pids=[1234])
    assert res["running"] is True and res["started_new"] is False
    kinds = [k for k, _ in sent]
    assert "lease" in kinds and "action" in kinds


def test_windows_overlay_reports_real_target_visible_honestly_when_lease_expired(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from oone_browser.paths import BrowserPaths

    class _FakeUser32:
        def __init__(self) -> None:
            self.iconic = False
            self.calls: list[tuple[str, int]] = []

        def IsWindow(self, _h: int) -> bool:
            return True

        def IsWindowVisible(self, _h: int) -> bool:
            return True

        def IsIconic(self, _h: int) -> bool:
            return self.iconic

        def ShowWindow(self, h: int, _cmd: int) -> bool:
            self.calls.append(("ShowWindow", h))
            return True

        def GetDpiForWindow(self, _h: int) -> int:
            return 96

        def GetForegroundWindow(self) -> int:
            return 0

    class _FakeApi:
        def __init__(self, u: _FakeUser32) -> None:
            self.user32 = u

    u = _FakeUser32()
    monkeypatch.setattr("oone_browser.overlay.windows_overlay._Win32GdiPlusApi", lambda: _FakeApi(u))
    monkeypatch.setattr("oone_browser.overlay.windows_overlay._WNDPROC", lambda fn: fn)
    monkeypatch.setattr("oone_browser.overlay.windows_overlay._HOOKPROC", lambda fn: fn)

    app = WindowsOverlayApp(
        paths=BrowserPaths(data_dir=tmp_path / "data"),
        profile="default",
        cdp_port=9222,
        target_pids=[1234],
        token="tok",
        auto_takeover_on_click=False,
    )
    app._glow_hwnd = 200
    app._pill_hwnd = 300
    app._target_hwnd = 100
    app._running = True
    app._overlay_shown = True
    app._find_target_chrome_hwnd = lambda: 100  # type: ignore[method-assign]

    # Lease expired while Chrome IS visible in foreground -> overlay_shown=False, target_visible MUST stay True!
    now = time.monotonic()
    app._lease._hold_until = now - 5.0
    app._lease._active_until = 0.0
    app._on_tick()
    assert app._overlay_shown is False
    assert app._target_visible is True

    # When Chrome is actually minimized -> target_visible becomes False!
    u.iconic = True
    app._on_tick()
    assert app._overlay_shown is False
    assert app._target_visible is False


@pytest.mark.asyncio
async def test_drag_to_pos_anchors_html5_intercept_stray_selection_cleanup_and_cli_parsing(
    fake_clock: FakeClock,
    fake_rng: random.Random,
) -> None:
    # 1. Edge anchor computation disables target box jitter cleanly.
    assert _apply_to_pos_anchor(200.0, 100.0, 80.0, 60.0, "left") == (166.4, 100.0, 0.0, 0.0)
    assert _apply_to_pos_anchor(200.0, 100.0, 80.0, 60.0, "right") == (233.6, 100.0, 0.0, 0.0)
    assert _apply_to_pos_anchor(200.0, 100.0, 80.0, 60.0, "top") == (200.0, 74.8, 0.0, 0.0)
    assert _apply_to_pos_anchor(200.0, 100.0, 80.0, 60.0, "bottom") == (200.0, 125.2, 0.0, 0.0)

    # 2. CLI parser & BatchStep accept all new drag sorting flags.
    parser = build_parser()
    ns = parser.parse_args(
        ["drag", "--ref", "@e5", "--to-ref", "@e2", "--to-pos", "left", "--hold-before-ms", "120", "--settle-ms", "200", "--mode", "html5", "--cancel-on-fail"]
    )
    assert ns.to_pos == "left" and ns.hold_before_ms == 120 and ns.settle_ms == 200 and ns.mode == "html5" and ns.cancel_on_fail is True
    step = BatchStep.model_validate({"op": "drag", "ref": "@e5", "to_ref": "@e2", "to_pos": "left", "settle_ms": 180, "mode": "html5", "cancel_on_fail": True})
    assert step.to_pos == "left" and step.settle_ms == 180 and step.mode == "html5" and step.cancel_on_fail is True

    # 3. Native CDP HTML5 drag interception (`Input.setInterceptDrags` -> `Input.dragIntercepted` -> `dragEnter/dragOver/drop`).
    class _Html5DragSession:
        is_connected = True
        sid = "SID_D"
        tab_id = "TAB_D"
        cursor_pos = (100.0, 100.0)
        is_focus_emulation_active = True

        def __init__(self) -> None:
            self.sent: list[tuple[str, dict[str, Any]]] = []
            self.subs: list[asyncio.Queue[dict[str, Any]]] = []
            self.probe_calls = 0
            self.cleared_sel = False

        def enter_focus_emulation(self) -> int:
            return 1

        def exit_focus_emulation(self) -> int:
            return 0

        def subscribe_events(self, *, maxsize: int = 128):
            q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=maxsize)
            self.subs.append(q)
            return q, (lambda: self.subs.remove(q) if q in self.subs else None)

        async def send(self, method: str, params: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
            p = dict(params or {})
            self.sent.append((method, p))
            if method == "Input.dispatchMouseEvent" and p.get("type") == "mouseMoved" and p.get("buttons") == 1:
                if not any(m == "Input.dispatchDragEvent" for m, _ in self.sent):
                    for q in self.subs:
                        q.put_nowait({"method": "Input.dragIntercepted", "params": {"data": {"items": [], "dragOperationsMask": 1}}})
            return {}

        async def send_pipelined(self, calls: list[tuple[str, dict[str, Any]]], **_kw: Any) -> None:
            for m, p in calls:
                await self.send(m, p)

        async def evaluate_isolated(self, expr: str, **_kw: Any) -> Any:
            if "oone_hit_test" in expr:
                return json.dumps({"kind": "oone_hit_test", "probed": True, "hit_tag": "img", "occluded": False})
            if "removeAllRanges" in expr:
                self.cleared_sel = True
                return True
            if "oone_drag_probe" in expr:
                self.probe_calls += 1
                if self.probe_calls == 1:
                    return json.dumps({
                        "kind": "oone_drag_probe",
                        "src": {"found": True, "tag": "img", "explicit_draggable": True, "src": "img5.jpg", "child_idx": 4, "sibling_order": "1|2|3|4|5"},
                        "dst": {"found": True, "tag": "img", "explicit_draggable": True, "src": "img2.jpg", "child_idx": 1, "sibling_order": "1|2|3|4|5"},
                        "has_selection": False, "selection_in_editable": False,
                    })
                return json.dumps({
                    "kind": "oone_drag_probe",
                    "src": {"found": True, "tag": "img", "explicit_draggable": True, "src": "img4.jpg", "child_idx": 4, "sibling_order": "1|5|2|3|4"},
                    "dst": {"found": True, "tag": "img", "explicit_draggable": True, "src": "img5.jpg", "child_idx": 1, "sibling_order": "1|5|2|3|4"},
                    "has_selection": True, "selection_in_editable": False,
                })
            return ""

    sess = _Html5DragSession()
    hi = HumanInput(sess, fast_mode=True, rng=fake_rng, clock=fake_clock)  # type: ignore[arg-type]
    endpoints = {
        "from_x": 420.0, "from_y": 240.0, "from_width": 60.0, "from_height": 60.0,
        "to_x": 190.0, "to_y": 240.0, "to_width": 0.0, "to_height": 0.0,
        "to_pos": "left", "preserve_delta": False, "ref": "@e5", "to_ref": "@e2", "start_elem": None,
    }
    data, _, _ = await run_drag_with_probe(sess, hi, endpoints, settle_ms=150, mode="auto", jitter=False)  # type: ignore[arg-type]
    assert data["drag_engine"] == "html5_cdp_drag"
    assert data["drag_effect"]["changed"] is True
    assert data["drag_effect"]["cleared_stray_selection"] is True
    assert sess.cleared_sel is True
    assert "drag_warning" not in data
    drag_types = [p["type"] for m, p in sess.sent if m == "Input.dispatchDragEvent"]
    assert drag_types[0] == "dragEnter" and "dragOver" in drag_types and drag_types[-1] == "drop"
    intercept_calls = [p["enabled"] for m, p in sess.sent if m == "Input.setInterceptDrags"]
    assert intercept_calls == [True, False]

    # 4. Unchanged DOM + cancel_on_fail=True emits drag_no_visible_change & sends Escape cleanup!
    class _StuckDragSession(_Html5DragSession):
        async def evaluate_isolated(self, expr: str, **_kw: Any) -> Any:
            if "oone_hit_test" in expr:
                return json.dumps({"kind": "oone_hit_test", "probed": True, "hit_tag": "div", "occluded": False})
            if "oone_drag_probe" in expr:
                return json.dumps({
                    "kind": "oone_drag_probe",
                    "src": {"found": True, "tag": "div", "explicit_draggable": False, "src": "img5.jpg", "child_idx": 4, "sibling_order": "1|2|3|4|5"},
                    "dst": {"found": True, "tag": "div", "explicit_draggable": False, "src": "img2.jpg", "child_idx": 1, "sibling_order": "1|2|3|4|5"},
                    "has_selection": False, "selection_in_editable": False,
                })
            return ""

    stuck_sess = _StuckDragSession()
    stuck_hi = HumanInput(stuck_sess, fast_mode=True, rng=fake_rng, clock=fake_clock)  # type: ignore[arg-type]
    stuck_data, _, _ = await run_drag_with_probe(
        stuck_sess, stuck_hi, endpoints, mode="mouse", cancel_on_fail=True, jitter=False,  # type: ignore[arg-type]
    )
    assert stuck_data["drag_effect"]["changed"] is False
    assert stuck_data["drag_effect"]["cancel_sent"] is True
    assert stuck_data["drag_warning"] == "drag_no_visible_change"
    assert any(m == "Input.dispatchKeyEvent" and p.get("key") == "Escape" for m, p in stuck_sess.sent)
    assert "[WARN: drag_no_visible_change]" in format_compact_response({"ok": True, "command": "drag", "data": stuck_data, "meta": {"elapsed_ms": 120}})


@pytest.mark.asyncio
async def test_upload_warns_honestly_on_silent_hidden_file_input_and_stays_quiet_when_page_reacts(
    tmp_path: Path,
) -> None:
    img = tmp_path / "pic.jpg"
    img.write_bytes(b"\xff\xd8\xff\xd9")
    store = ProfileStateStore(tmp_path / "state.db", profile="default")

    class _UploadProbeSession:
        is_connected = True
        sid = "SID_U"
        tab_id = "TAB_U"

        def __init__(self, post_probe: dict[str, Any]) -> None:
            self.post_probe = post_probe
            self.calls = 0

        async def send(self, method: str, _params: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
            if method == "DOM.getDocument":
                return {"root": {"nodeId": 1}}
            if method == "DOM.querySelector":
                return {"nodeId": 42}
            return {}

        async def evaluate_isolated(self, _expr: str, **_kw: Any) -> str:
            self.calls += 1
            if self.calls == 1:
                return json.dumps({
                    "kind": "oone_upload_probe", "matched": True, "hidden": True, "disabled": False,
                    "files_len": 0, "res_count": 10, "text_sig": "100:11111",
                })
            return json.dumps(self.post_probe)

    # 1. Silent hidden input (0 new requests, identical page text) -> emits clear warning!
    silent_sess = _UploadProbeSession({
        "kind": "oone_upload_probe", "matched": True, "hidden": True, "disabled": False,
        "files_len": 1, "res_count": 10, "text_sig": "100:11111",
    })
    res_silent = await upload_files_on_session(silent_sess, store, files=[str(img)], selector="input[type='file']")  # type: ignore[arg-type]
    assert res_silent["uploaded"] is True
    assert res_silent["verification"]["input_hidden"] is True
    assert res_silent["verification_warning"] == "hidden_input_no_page_response"
    compact_warn = format_compact_response({"ok": True, "command": "upload", "data": res_silent, "meta": {"elapsed_ms": 25}})
    assert "[WARN: hidden_input_no_page_response]" in compact_warn

    # 2. Hidden input where page counter text updates `(0/10)->(1/10)` (different hash even at same length) -> no warning!
    active_sess = _UploadProbeSession({
        "kind": "oone_upload_probe", "matched": True, "hidden": True, "disabled": False,
        "files_len": 1, "res_count": 10, "text_sig": "100:22222",
    })
    res_ok = await upload_files_on_session(active_sess, store, files=[str(img)], selector="input[type='file']")  # type: ignore[arg-type]
    assert res_ok["uploaded"] is True
    assert res_ok["verification"]["page_text_changed"] is True
    assert "verification_warning" not in res_ok
