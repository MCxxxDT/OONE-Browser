"""Offline regression tests ensuring Win32 overlay avoids redundant SetWindowPos flicker."""

from __future__ import annotations

from pathlib import Path
import time

import pytest

from oone_browser.overlay.windows_overlay import WindowsOverlayApp
from oone_browser.paths import BrowserPaths


class _FakeUser32:
    def __init__(self, *, glow_hwnd: int, pill_hwnd: int, chrome_hwnd: int) -> None:
        self.glow_hwnd = glow_hwnd
        self.pill_hwnd = pill_hwnd
        self.chrome_hwnd = chrome_hwnd
        self.visible: dict[int, bool] = {glow_hwnd: False, pill_hwnd: False, chrome_hwnd: True}
        self.prev_map: dict[int, int] = {chrome_hwnd: 0, glow_hwnd: 0}
        self.calls: list[tuple[str, int]] = []
        self.set_window_pos_count = 0

    def GetWindow(self, hwnd: int, _cmd: int) -> int:
        return self.prev_map.get(hwnd, 0)

    def IsWindowVisible(self, hwnd: int) -> bool:
        return self.visible.get(hwnd, False)

    def SetWindowPos(self, hwnd: int, insert_after: int, _x: int, _y: int, _w: int, _h: int, _flags: int) -> bool:
        self.set_window_pos_count += 1
        self.calls.append(("SetWindowPos", hwnd))
        self.visible[hwnd] = True
        if hwnd == self.glow_hwnd and insert_after == self.pill_hwnd:
            self.prev_map[self.chrome_hwnd] = self.glow_hwnd
            self.prev_map[self.glow_hwnd] = self.pill_hwnd
        return True

    def GetDpiForWindow(self, _hwnd: int) -> int:
        return 96


class _FakeApi:
    def __init__(self, user32: _FakeUser32) -> None:
        self.user32 = user32


def _make_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[WindowsOverlayApp, _FakeUser32]:
    paths = BrowserPaths(data_dir=tmp_path / "data")
    fake_u = _FakeUser32(glow_hwnd=200, pill_hwnd=300, chrome_hwnd=100)
    monkeypatch.setattr("oone_browser.overlay.windows_overlay._Win32GdiPlusApi", lambda: _FakeApi(fake_u))
    monkeypatch.setattr("oone_browser.overlay.windows_overlay._WNDPROC", lambda fn: fn)
    monkeypatch.setattr("oone_browser.overlay.windows_overlay._HOOKPROC", lambda fn: fn)
    app = WindowsOverlayApp(
        paths=paths,
        profile="default",
        cdp_port=9222,
        target_pids=[1234],
        token="tok",
        auto_takeover_on_click=False,
    )
    app._glow_hwnd = 200
    app._pill_hwnd = 300
    app._target_hwnd = 100
    app._target_visible = True
    app._frame_rect = (100, 50, 900, 700)
    app._client_rect = (100, 50, 900, 700)
    app._redraw_glow = lambda: fake_u.calls.append(("redraw_glow", 200))  # type: ignore[method-assign]
    app._redraw_pill = lambda: fake_u.calls.append(("redraw_pill", 300))  # type: ignore[method-assign]
    return app, fake_u


def test_overlay_commits_surfaces_before_showing_and_skips_redundant_set_window_pos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, u = _make_app(tmp_path, monkeypatch)

    # 1. First show commits both layered surfaces BEFORE calling SetWindowPos(SWP_SHOWWINDOW).
    app._tick_count = 1
    app._position_pill_for_frame(chrome_hwnd=100, update_glow=True, geom_changed=True, udp_dirty=False)
    first_swp_idx = next(i for i, (name, _) in enumerate(u.calls) if name == "SetWindowPos")
    assert ("redraw_glow", 200) in u.calls[:first_swp_idx]
    assert ("redraw_pill", 300) in u.calls[:first_swp_idx]
    assert u.set_window_pos_count == 2

    # 2. Steady-state ticks with aligned Z-order and unchanged geometry issue zero SetWindowPos calls.
    u.calls.clear()
    u.set_window_pos_count = 0
    for tick in (2, 3, 4, 5):
        app._tick_count = tick
        app._position_pill_for_frame(chrome_hwnd=100, update_glow=True, geom_changed=False, udp_dirty=False)
    assert u.set_window_pos_count == 0
    # Idle stationary glow throttles to tick % 20 == 0 (1 FPS) to avoid 10MB DIB churn.
    assert u.calls.count(("redraw_glow", 200)) == 0
    assert u.calls.count(("redraw_pill", 300)) == 0

    app._tick_count = 20
    app._position_pill_for_frame(chrome_hwnd=100, update_glow=True, geom_changed=False, udp_dirty=False)
    assert u.calls.count(("redraw_glow", 200)) == 1

    # Switching to paused widens the pill once; steady-state paused ticks do zero periodic DIB redraws.
    app._control_status = "paused"
    app._tick_count = 39
    app._position_pill_for_frame(chrome_hwnd=100, update_glow=True, geom_changed=False, udp_dirty=False)
    u.calls.clear()
    app._tick_count = 40
    app._position_pill_for_frame(chrome_hwnd=100, update_glow=True, geom_changed=False, udp_dirty=False)
    assert u.calls.count(("redraw_glow", 200)) == 0

    # When cursor animation is active, glow still updates smoothly at tick % 4 == 0.
    app._control_status = "running"
    app._cursor_visible = True
    u.calls.clear()
    app._tick_count = 44
    app._position_pill_for_frame(chrome_hwnd=100, update_glow=True, geom_changed=False, udp_dirty=False)
    assert u.calls.count(("redraw_glow", 200)) == 1
    app._cursor_visible = False

    # 3. Drifted Z-order triggers a single clean re-dock.
    u.prev_map[100] = 999
    u.calls.clear()
    u.set_window_pos_count = 0
    app._tick_count = 6
    app._position_pill_for_frame(chrome_hwnd=100, update_glow=True, geom_changed=False, udp_dirty=False)
    assert u.set_window_pos_count == 2

    # 4. Dragging the pill repositions immediately even while Z-order is already aligned.
    u.calls.clear()
    u.set_window_pos_count = 0
    app._pill_offset_x = 40
    app._position_pill_for_frame(chrome_hwnd=100, update_glow=False, geom_changed=False, udp_dirty=False)
    assert u.set_window_pos_count == 1
    assert ("redraw_pill", 300) in u.calls


def test_z_order_alignment_ignores_hidden_system_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Invisible helper/IME/DWM HWNDs between Chrome and overlay must not trigger re-dock flicker (PR #40)."""
    app, u = _make_app(tmp_path, monkeypatch)
    app._tick_count = 1
    app._position_pill_for_frame(chrome_hwnd=100, update_glow=True, geom_changed=True, udp_dirty=False)

    # Inject two invisible system windows between Chrome (100) -> Glow (200) -> Pill (300).
    u.visible[801] = False
    u.visible[802] = False
    u.prev_map[100] = 801
    u.prev_map[801] = 200
    u.prev_map[200] = 802
    u.prev_map[802] = 300

    u.calls.clear()
    u.set_window_pos_count = 0
    app._tick_count = 2
    app._position_pill_for_frame(chrome_hwnd=100, update_glow=True, geom_changed=False, udp_dirty=False)
    assert u.set_window_pos_count == 0

    # A visible third-party window between Chrome and Glow MUST still trigger re-dock.
    u.visible[801] = True
    app._tick_count = 3
    app._position_pill_for_frame(chrome_hwnd=100, update_glow=True, geom_changed=False, udp_dirty=False)
    assert u.set_window_pos_count == 2


def test_paused_overlay_tracks_waiting_heartbeat_and_hides_when_expired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Paused overlay stays visible while live waiting heartbeat is active, and auto-hides once expired (no zombie)."""
    app, u = _make_app(tmp_path, monkeypatch)
    u.IsWindow = lambda _h: True  # type: ignore[attr-defined]
    u.IsIconic = lambda _h: False  # type: ignore[attr-defined]
    u.ShowWindow = lambda hwnd, cmd: u.calls.append(("ShowWindow", hwnd))  # type: ignore[attr-defined]
    u.PostQuitMessage = lambda _c: u.calls.append(("PostQuitMessage", 0))  # type: ignore[attr-defined]
    u.GetForegroundWindow = lambda: 0  # type: ignore[attr-defined]
    app._find_target_chrome_hwnd = lambda: 100  # type: ignore[method-assign]
    app._read_chrome_geometry = lambda _h: ((100, 50, 900, 700), (100, 50, 900, 700))  # type: ignore[method-assign]

    now = time.monotonic()
    app._running = True
    app._control_status = "paused"
    app._lease.on_lease(now, active=False, waiting=True, ttl_seconds=12.0, confirmed=True)
    app._on_tick()

    assert app._running is True
    assert app._overlay_shown is True
    assert ("PostQuitMessage", 0) not in u.calls
    assert ("ShowWindow", 300) not in u.calls

    # Once waiting heartbeat expires (Agent stopped / died), zombie paused overlay auto-hides cleanly.
    app._lease._waiting_until = now - 5.0
    app._lease._confirmed_waiting_until = now - 5.0
    app._on_tick()
    assert app._overlay_shown is False
    assert ("ShowWindow", 300) in u.calls


def test_cursor_hold_preserves_visibility_then_fades_smoothly() -> None:
    """Post-action cursor hold must keep cursor solid briefly, fade out, and hide immediately on 0s/hide."""
    from oone_browser.overlay.protocol import OverlayCursorHold

    hold = OverlayCursorHold(hold_seconds=6.0, fade_seconds=1.5)
    assert hold.visible is False
    assert hold.alpha(10.0) == 0.0

    hold.on_cursor(10.0)
    assert hold.visible is True
    assert hold.alpha(10.0) == 1.0

    # Command finishes 0.3s later with 60s overlay hold -> cursor keeps capped 6.0s post-action hold.
    hold.on_lease_release(10.3, hold_seconds=60.0)
    assert hold.visible is True
    assert hold.alpha(14.5) == 1.0  # Solid hold phase (1.8s left >= 1.5s fade window)
    mid_alpha = hold.alpha(15.55)  # 0.75s remaining -> 50% smooth fade
    assert 0.45 <= mid_alpha <= 0.55
    assert hold.visible is True

    # Past deadline -> hides automatically.
    assert hold.alpha(16.4) == 0.0
    assert hold.visible is False

    # Zero-second lease release hides immediately.
    hold.on_cursor(20.0)
    hold.on_lease_release(20.1, hold_seconds=0.0)
    assert hold.visible is False
    assert hold.alpha(20.1) == 0.0


def test_overlay_cursor_survives_lease_release_and_hides_on_wait_pause_or_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fast click/hover lease release must not wipe the floating Agent cursor instantly."""
    app, u = _make_app(tmp_path, monkeypatch)
    u.IsWindow = lambda _h: True  # type: ignore[attr-defined]
    u.IsIconic = lambda _h: False  # type: ignore[attr-defined]
    u.ShowWindow = lambda hwnd, cmd: u.calls.append(("ShowWindow", hwnd))  # type: ignore[attr-defined]
    u.PostQuitMessage = lambda _c: u.calls.append(("PostQuitMessage", 0))  # type: ignore[attr-defined]
    u.GetForegroundWindow = lambda: 0  # type: ignore[attr-defined]
    app._find_target_chrome_hwnd = lambda: 100  # type: ignore[method-assign]
    app._read_chrome_geometry = lambda _h: ((100, 50, 900, 700), (100, 50, 900, 700))  # type: ignore[method-assign]
    app._running = True

    # 1. Cursor arrives during action, then lease releases immediately (hold=60s).
    app._apply_udp_message({"type": "cursor", "x": 220.0, "y": 180.0, "label": "正在点击目标"}, ("127.0.0.1", 1))
    app._apply_udp_message({"type": "lease", "active": False, "waiting": False, "hold_seconds": 60.0}, ("127.0.0.1", 1))
    assert app._cursor_visible is True
    assert app._cursor_alpha == 1.0

    # 2. Entering takeover wait hides cursor immediately.
    app._apply_udp_message({"type": "lease", "active": False, "waiting": True, "ttl_seconds": 12.0}, ("127.0.0.1", 1))
    assert app._cursor_visible is False
    assert app._cursor_alpha == 0.0

    # 3. Entering paused control state hides cursor immediately.
    app._apply_udp_message({"type": "cursor", "x": 300.0, "y": 200.0}, ("127.0.0.1", 1))
    assert app._cursor_visible is True
    app._apply_udp_message({"type": "control", "status": "paused"}, ("127.0.0.1", 1))
    assert app._cursor_visible is False

    # 4. Expired cursor triggers one clean glow redraw on tick to clear the last frame.
    app._control_status = "running"
    app._apply_udp_message({"type": "cursor", "x": 300.0, "y": 200.0}, ("127.0.0.1", 1))
    app._cursor_hold._hold_until = 0.0  # Force expired
    app._tick_count = 1
    u.calls.clear()
    app._on_tick()
    assert app._cursor_visible is False
    assert ("redraw_glow", 200) in u.calls


def test_windows_ports_netstat_and_native_merge_ipv4_and_ipv6(monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows listening-PID probes must support both IPv4 (127.0.0.1) and IPv6 ([::1]) listeners."""
    import os
    import socket

    from oone_browser.platform import ports as ports_mod

    sample_netstat = (
        "  Proto  Local Address          Foreign Address        State           PID\n"
        "  TCP    127.0.0.1:9222         0.0.0.0:0              LISTENING       1111\n"
        "  TCP    [::1]:9222             [::]:0                 LISTENING       2222\n"
        "  UDP    [::1]:9222             *:*                                    3333\n"
    )
    monkeypatch.setattr(ports_mod.subprocess, "check_output", lambda *a, **kw: sample_netstat)
    ok, pids = ports_mod._query_windows_netstat_pids(9222)
    assert ok is True
    assert pids == {1111, 2222}

    if os.name == "nt":
        # Live kernel verification: real IPv6 loopback listener MUST resolve to os.getpid() via AF_INET6 table.
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as srv:
            srv.bind(("::1", 0))
            srv.listen(1)
            v6_port = int(srv.getsockname()[1])
            ok_live, live_pids = ports_mod._query_windows_listening_pids_native(v6_port)
            assert ok_live is True
            assert os.getpid() in live_pids

        seen_families: list[int] = []

        def _fake_family(_iphlpapi: object, af_family: int, _row_cls: type, _port: int) -> tuple[bool, set[int]]:
            seen_families.append(af_family)
            return True, ({1111} if af_family == 2 else {2222})

        monkeypatch.setattr(ports_mod, "_query_windows_tcp_table_family", _fake_family)
        ok_native, pids_native = ports_mod._query_windows_listening_pids_native(9222)
        assert ok_native is True
        assert seen_families == [2, 23]
        assert pids_native == {1111, 2222}
