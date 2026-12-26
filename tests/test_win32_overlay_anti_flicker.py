"""Offline regression tests ensuring Win32 overlay avoids redundant SetWindowPos flicker."""

from __future__ import annotations

from pathlib import Path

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


def test_paused_overlay_stays_visible_after_lease_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While control_status == 'paused', the takeover pill must never hide or auto-exit after TTL."""
    app, u = _make_app(tmp_path, monkeypatch)
    u.IsWindow = lambda _h: True  # type: ignore[attr-defined]
    u.IsIconic = lambda _h: False  # type: ignore[attr-defined]
    u.ShowWindow = lambda hwnd, cmd: u.calls.append(("ShowWindow", hwnd))  # type: ignore[attr-defined]
    u.PostQuitMessage = lambda _c: u.calls.append(("PostQuitMessage", 0))  # type: ignore[attr-defined]
    u.GetForegroundWindow = lambda: 0  # type: ignore[attr-defined]
    app._find_target_chrome_hwnd = lambda: 100  # type: ignore[method-assign]
    app._read_chrome_geometry = lambda _h: ((100, 50, 900, 700), (100, 50, 900, 700))  # type: ignore[method-assign]

    app._running = True
    app._control_status = "paused"
    app._lease.on_lease(0.0, active=False, waiting=True, ttl_seconds=1.0)
    app._lease._last_activity_mono = -9999.0  # Well past both visibility TTL and auto-exit TTL.
    app._on_tick()

    assert app._running is True
    assert app._overlay_shown is True
    assert ("PostQuitMessage", 0) not in u.calls
    assert ("ShowWindow", 300) not in u.calls
