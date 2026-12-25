"""Offline tests for ignoring Win32 window-chrome clicks and configurable overlay hold window."""

from __future__ import annotations

from pathlib import Path
import time

import pytest

from oone_browser.overlay.protocol import resolve_overlay_hold_seconds
from oone_browser.overlay.windows_overlay import WindowsOverlayApp
from oone_browser.paths import BrowserPaths


class _HitTestUser32:
    def __init__(self, hit_code: int = 1) -> None:
        self.hit_code = hit_code
        self.queried = False

    def GetDpiForWindow(self, _hwnd: int) -> int:
        return 96

    def SendMessageTimeoutW(self, _hwnd, _msg, _wp, _lp, _flags, _timeout, res_ptr) -> int:
        self.queried = True
        import ctypes

        ctypes.cast(res_ptr, ctypes.POINTER(ctypes.c_size_t))[0] = ctypes.c_size_t(self.hit_code & ((1 << 64) - 1))
        return 1


class _FakeApi:
    def __init__(self, user32: _HitTestUser32) -> None:
        self.user32 = user32


def _make_app(tmp_path: Path, hit_code: int = 1) -> tuple[WindowsOverlayApp, _HitTestUser32]:
    paths = BrowserPaths(data_dir=tmp_path / "data")
    app = WindowsOverlayApp(
        paths=paths,
        profile="default",
        cdp_port=9222,
        target_pids=[1234],
        token="tok",
        auto_takeover_on_click=True,
    )
    app._target_hwnd = 100
    app._frame_rect = (100, 50, 900, 700)
    app._control_status = "running"
    app._last_resume_mono = 0.0
    app._lease.on_lease(time.monotonic(), active=True, ttl_seconds=60.0)
    fake_u = _HitTestUser32(hit_code=hit_code)
    app._api = _FakeApi(fake_u)  # type: ignore[assignment]
    app._position_pill_for_frame = lambda **_kwargs: None  # type: ignore[method-assign]
    return app, fake_u


@pytest.mark.parametrize("hit_code", [2, 3, 8, 9, 10, 11, 17, 20, -1, -2])
def test_non_client_clicks_do_not_pause(tmp_path: Path, hit_code: int) -> None:
    app, u = _make_app(tmp_path, hit_code=hit_code)
    # Center of window -> only WM_NCHITTEST decides.
    app._handle_user_clicked_browser(500, 400)
    assert u.queried is True
    assert app._control_status == "running"
    assert app._store.get_control_status().status == "running"


def test_top_right_caption_button_zone_does_not_pause_even_if_htclient(tmp_path: Path) -> None:
    app, _u = _make_app(tmp_path, hit_code=1)
    # Frame is (100, 50) .. (1000, 750); top-right min/max/close strip is roughly (852..1000, 50..94).
    app._handle_user_clicked_browser(920, 68)
    assert app._control_status == "running"
    assert app._store.get_control_status().status == "running"


def test_page_client_click_still_pauses_immediately(tmp_path: Path) -> None:
    app, u = _make_app(tmp_path, hit_code=1)
    app._handle_user_clicked_browser(400, 350)
    assert u.queried is True
    assert app._control_status == "paused"
    assert app._store.get_control_status().status == "paused"


def test_resolve_overlay_hold_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OONE_BROWSER_OVERLAY_HOLD_SECONDS", raising=False)
    assert resolve_overlay_hold_seconds() == 12.0
    monkeypatch.setenv("OONE_BROWSER_OVERLAY_HOLD_SECONDS", "25")
    assert resolve_overlay_hold_seconds() == 25.0
    monkeypatch.setenv("OONE_BROWSER_OVERLAY_HOLD_SECONDS", "999")
    assert resolve_overlay_hold_seconds() == 120.0
    monkeypatch.setenv("OONE_BROWSER_OVERLAY_HOLD_SECONDS", "0.1")
    assert resolve_overlay_hold_seconds() == 1.0
    monkeypatch.setenv("OONE_BROWSER_OVERLAY_HOLD_SECONDS", "not-a-number")
    assert resolve_overlay_hold_seconds() == 12.0
