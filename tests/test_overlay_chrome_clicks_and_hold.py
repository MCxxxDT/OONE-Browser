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


def _make_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hit_code: int = 1
) -> tuple[WindowsOverlayApp, _HitTestUser32]:
    paths = BrowserPaths(data_dir=tmp_path / "data")
    fake_u = _HitTestUser32(hit_code=hit_code)
    monkeypatch.setattr("oone_browser.overlay.windows_overlay._Win32GdiPlusApi", lambda: _FakeApi(fake_u))
    monkeypatch.setattr("oone_browser.overlay.windows_overlay._WNDPROC", lambda fn: fn)
    monkeypatch.setattr("oone_browser.overlay.windows_overlay._HOOKPROC", lambda fn: fn)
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
    app._position_pill_for_frame = lambda **_kwargs: None  # type: ignore[method-assign]
    return app, fake_u


@pytest.mark.parametrize("hit_code", [2, 3, 8, 9, 10, 11, 17, 20, -1, -2])
def test_non_client_clicks_do_not_pause(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hit_code: int) -> None:
    app, u = _make_app(tmp_path, monkeypatch, hit_code=hit_code)
    # Center of window -> only WM_NCHITTEST decides.
    app._handle_user_clicked_browser(500, 400)
    assert u.queried is True
    assert app._control_status == "running"
    assert app._store.get_control_status().status == "running"


def test_top_right_caption_button_zone_does_not_pause_even_if_htclient(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _u = _make_app(tmp_path, monkeypatch, hit_code=1)
    # Frame is (100, 50) .. (1000, 750); top-right min/max/close strip is roughly (852..1000, 50..94).
    app._handle_user_clicked_browser(920, 68)
    assert app._control_status == "running"
    assert app._store.get_control_status().status == "running"


def test_page_client_click_still_pauses_immediately(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, u = _make_app(tmp_path, monkeypatch, hit_code=1)
    app._handle_user_clicked_browser(400, 350)
    assert u.queried is True
    assert app._control_status == "paused"
    assert app._store.get_control_status().status == "paused"


def test_resolve_overlay_hold_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OONE_BROWSER_OVERLAY_HOLD_SECONDS", raising=False)
    assert resolve_overlay_hold_seconds() == 60.0
    monkeypatch.setenv("OONE_BROWSER_OVERLAY_HOLD_SECONDS", "25")
    assert resolve_overlay_hold_seconds() == 25.0
    monkeypatch.setenv("OONE_BROWSER_OVERLAY_HOLD_SECONDS", "999")
    assert resolve_overlay_hold_seconds() == 300.0
    monkeypatch.setenv("OONE_BROWSER_OVERLAY_HOLD_SECONDS", "0.1")
    assert resolve_overlay_hold_seconds() == 1.0
    monkeypatch.setenv("OONE_BROWSER_OVERLAY_HOLD_SECONDS", "not-a-number")
    assert resolve_overlay_hold_seconds() == 60.0


async def test_watch_keeps_overlay_lease_alive_and_releases_with_hold(
    isolated_paths: Path, fake_clock, cdp_hub, fake_browser
) -> None:
    from oone_browser.service import BrowserService

    lease_calls: list[dict[str, object]] = []

    class _LeaseRecorder:
        def notify_lease(self, profile: str, *, active: bool, waiting: bool = False, ttl_seconds: float = 90.0, hold_seconds: float = 4.0) -> bool:
            lease_calls.append({"active": active, "waiting": waiting, "ttl": ttl_seconds, "hold": hold_seconds})
            return True

        def notify_control(self, *args, **kwargs) -> bool:
            return True

        def notify_action(self, *args, **kwargs) -> bool:
            return True

        def notify_cursor(self, *args, **kwargs) -> bool:
            return True

        def notify_viewport(self, *args, **kwargs) -> bool:
            return True

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            overlay_manager=_LeaseRecorder(),  # type: ignore[arg-type]
            probe_ports=(9222,),
        )
        try:
            await svc.start()
            lease_calls.clear()
            import asyncio

            done = asyncio.Event()

            async def _trigger() -> None:
                for i in range(1, 20):
                    await asyncio.sleep(0.05)
                    if done.is_set():
                        return
                    fake_browser.set_tab_state(title=f"New Message ({i})")

            t = asyncio.create_task(_trigger())
            try:
                r = await asyncio.wait_for(
                    svc.watch(
                        modes=("title",),
                        poll_interval_seconds=0.05,
                        debounce_seconds=0.05,
                        min_interval_seconds=0.0,
                        once=True,
                    ),
                    timeout=5.0,
                )
            finally:
                done.set()
                await t
            assert r.ok is True
            assert any(c["waiting"] is True and c["active"] is False for c in lease_calls)
            assert lease_calls[-1] == {"active": False, "waiting": False, "ttl": 90.0, "hold": 60.0}
        finally:
            await svc.close()
