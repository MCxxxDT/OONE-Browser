"""Offline regression tests for Phase 1: status persistence, profiles inventory, and multi-window Spaces."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from oone_browser.cli import execute_cli_args
from oone_browser.compact_output import format_compact_response
from oone_browser.overlay.win32_window import pick_active_browser_hwnd
from oone_browser.overlay.windows_overlay import WindowsOverlayApp
from oone_browser.paths import BrowserPaths, make_space_profile_name, split_space_profile_name
from oone_browser.profile_inventory import inspect_profile_persistence, list_local_profiles
from oone_browser.service import BrowserService


class _FakeSpaceSession:
    """In-memory multi-window CDP session stub tracking Target.createTarget(newWindow=True) & closeTarget."""

    def __init__(self, cdp_http: str) -> None:
        self.cdp_http = cdp_http
        self.is_connected = True
        self.sid = "sid_main"
        self.tab_id = "t_host"
        self.active_dialog = None
        self.dialog_policy = "dismiss"
        self._page_refcount = 1
        self._next_win = 100
        self._next_tid = 1
        self.targets: dict[str, dict[str, Any]] = {
            "t_host": {"targetId": "t_host", "type": "page", "url": "https://host.local/", "title": "Host", "windowId": 10},
        }
        self.closed: list[str] = []
        self.created_calls: list[dict[str, Any]] = []

    async def connect(self) -> None:
        self.is_connected = True

    async def close(self) -> None:
        self.is_connected = False

    async def __aenter__(self) -> _FakeSpaceSession:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def get_page_targets(self) -> list[dict[str, Any]]:
        return [dict(v) for v in self.targets.values()]

    async def attach_target_id(self, tid: str) -> None:
        self.tab_id = tid
        self.sid = f"sid_{tid}"

    async def ensure_single_tab(self, preferred_target_id: str | None = None, background: bool = True) -> None:
        _ = background
        if preferred_target_id and preferred_target_id in self.targets:
            self.tab_id = preferred_target_id
        else:
            self.tab_id = next(iter(self.targets.keys()))

    def set_dialog_policy(self, policy: str) -> None:
        self.dialog_policy = policy

    async def retain_page_domain(self, timeout: float = 2.0) -> None:
        _ = timeout

    async def release_page_domain(self) -> None:
        return None

    def consume_handled_dialogs(self) -> list[Any]:
        return []

    def consume_main_world_fallback_flag(self) -> bool:
        return False

    async def send(self, method: str, params: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
        p = dict(params or {})
        if method == "Target.createTarget":
            self.created_calls.append(p)
            tid = f"t_sp_{self._next_tid}"
            self._next_tid += 1
            wid = self._next_win if p.get("newWindow") else 10
            if p.get("newWindow"):
                self._next_win += 1
            self.targets[tid] = {
                "targetId": tid,
                "type": "page",
                "url": str(p.get("url") or "about:blank"),
                "title": f"Win{wid}",
                "windowId": wid,
            }
            return {"targetId": tid}
        if method == "Browser.getWindowForTarget":
            t = self.targets.get(str(p.get("targetId") or ""))
            if t:
                return {"windowId": t["windowId"], "bounds": {"left": 100, "top": 80, "width": 1280, "height": 860}}
            return {}
        if method == "Target.closeTarget":
            tid = str(p.get("targetId") or "")
            if tid in self.targets:
                del self.targets[tid]
                self.closed.append(tid)
            return {"success": True}
        if method == "Page.navigate":
            t = self.targets.get(self.tab_id)
            if t and p.get("url"):
                t["url"] = str(p["url"])
            return {"frameId": "f1"}
        return {}


class _FakeOverlayManager:
    def __init__(self) -> None:
        self.started: list[dict[str, Any]] = []
        self.stopped: list[str] = []

    def start(self, **kwargs: Any) -> dict[str, Any]:
        self.started.append(dict(kwargs))
        return {"running": True, "profile": kwargs.get("profile"), "pinned_hwnd": kwargs.get("target_hwnd", 0)}

    def stop(self, profile: str) -> dict[str, Any]:
        self.stopped.append(profile)
        return {"stopped": True, "was_running": True}

    def notify_action(self, *_a: Any, **_kw: Any) -> bool:
        return True

    def notify_lease(self, *_a: Any, **_kw: Any) -> bool:
        return True

    def notify_viewport(self, *_a: Any, **_kw: Any) -> bool:
        return True

    def notify_control(self, *_a: Any, **_kw: Any) -> bool:
        return True

    def notify_cursor(self, *_a: Any, **_kw: Any) -> bool:
        return True

    def notify_target(self, *_a: Any, **_kw: Any) -> bool:
        return True


def test_space_profile_name_helpers_and_persistence_inventory(tmp_path: Path) -> None:
    paths = BrowserPaths(data_dir=tmp_path / "data")
    assert make_space_profile_name("default", "boss") == "default__space__boss"
    assert split_space_profile_name("default__space__boss") == ("default", "boss")
    assert split_space_profile_name("boss") == ("boss", None)

    # Create a persistent managed profile with saved Cookies file (never reading secret bytes).
    paths.ensure_profile_dirs("boss")
    cookies = paths.chrome_profile_dir("boss") / "Default" / "Network" / "Cookies"
    cookies.parent.mkdir(parents=True, exist_ok=True)
    cookies.write_bytes(b"sqlite-placeholder")
    (paths.chrome_profile_dir("boss") / "Local State").write_text("{}", encoding="utf-8")

    # Also create an internal space dir that must NOT pollute top-level profiles list.
    paths.ensure_profile_dirs(make_space_profile_name("boss", "chat"))

    pers = inspect_profile_persistence(paths, "boss")
    assert pers["has_persistent_profile"] is True
    assert pers["has_saved_login_state"] is True
    assert pers["can_resume_managed"] is True
    assert pers["last_used_at_utc"] is not None

    inv = list_local_profiles(paths, listening_pids_fn=lambda _p: set())
    names = [p["profile"] for p in inv["profiles"]]
    assert names == ["boss"]
    assert inv["profiles"][0]["has_saved_login_state"] is True
    assert inv["profiles"][0]["running"] is False


@pytest.mark.asyncio
async def test_stopped_status_reports_persistence_and_compact_format(tmp_path: Path) -> None:
    paths = BrowserPaths(data_dir=tmp_path / "data")
    paths.ensure_profile_dirs("boss")
    cookies = paths.chrome_profile_dir("boss") / "Default" / "Network" / "Cookies"
    cookies.parent.mkdir(parents=True, exist_ok=True)
    cookies.write_bytes(b"non-empty")

    svc = BrowserService(paths=paths, auto_overlay=False, listening_pids_fn=lambda _p: set())
    resp = await svc.status(profile="boss")
    assert resp.ok is True
    assert resp.data is not None
    assert resp.data["running"] is False
    assert resp.data["has_persistent_profile"] is True
    assert resp.data["has_saved_login_state"] is True
    assert resp.data["can_resume_managed"] is True
    assert "resume_hint" in resp.data

    compact = format_compact_response(resp.model_dump())
    assert "running=False" in compact
    assert "connected=True" not in compact
    assert "saved_login=True" in compact
    assert "[HINT]" in compact

    profs = await svc.profiles()
    assert profs.ok is True
    assert profs.data is not None and profs.data["count"] == 1
    p_compact = format_compact_response(profs.model_dump())
    assert "boss" in p_compact and "login=saved" in p_compact


@pytest.mark.asyncio
async def test_multi_window_spaces_isolate_windows_tabs_pause_and_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = BrowserPaths(data_dir=tmp_path / "data")
    fake_session = _FakeSpaceSession("http://127.0.0.1:9222")
    fake_ov = _FakeOverlayManager()
    svc = BrowserService(
        paths=paths,
        overlay_manager=fake_ov,  # type: ignore[arg-type]
        auto_overlay=True,
        listening_pids_fn=lambda p: {4242} if p == 9222 else set(),
    )
    # Pre-bind host profile "default" to running Chrome on 9222.
    svc.get_store("default").update_session(
        cdp_http="http://127.0.0.1:9222", cdp_port=9222, ownership="external", active_target_id="t_host"
    )
    monkeypatch.setattr(svc._sessions, "_is_cdp_reachable", lambda *_a, **_kw: _async_val(True))
    monkeypatch.setattr(svc._sessions, "make_session", lambda _http: fake_session)
    hwnd_seq = iter([5001, 5002])
    monkeypatch.setattr("oone_browser.space_manager._wait_for_new_os_hwnd", lambda *_a, **_kw: _async_val(next(hwnd_seq)))

    # 1. Start two independent Spaces ("boss" and "pdd") on ONE Chrome browser.
    r_boss = await svc.space_start("boss", profile="default", url="https://www.zhipin.com/")
    r_pdd = await svc.space_start("pdd", profile="default", url="https://mms.pinduoduo.com/")
    assert r_boss.ok and r_pdd.ok
    assert r_boss.data is not None and r_pdd.data is not None
    assert r_boss.data["window_id"] != r_pdd.data["window_id"]
    assert r_boss.data["pinned_hwnd"] == 5001
    assert r_pdd.data["pinned_hwnd"] == 5002
    assert len(fake_session.created_calls) == 2
    assert all(c.get("newWindow") is True for c in fake_session.created_calls)
    # Each Space launched its own overlay pinned strictly to its own HWND!
    assert [s["target_hwnd"] for s in fake_ov.started] == [5001, 5002]

    # 2. Re-starting "boss" reuses its existing window without opening a duplicate window.
    r_boss_again = await svc.space_start("boss", profile="default")
    assert r_boss_again.ok and r_boss_again.data is not None
    assert r_boss_again.data["reused_existing"] is True
    assert len(fake_session.created_calls) == 2

    # 3. Pausing "boss" leaves "pdd" running independently!
    boss_prof = r_boss.data["space_profile"]
    pdd_prof = r_pdd.data["space_profile"]
    await svc.pause(profile=boss_prof, reason="user_clicked_boss")
    assert svc.get_store(boss_prof).get_control_status().status == "paused"
    assert svc.get_store(pdd_prof).get_control_status().status == "running"

    # 4. Tabs inside "boss" only show boss's window tabs, never host or pdd!
    tabs_boss = await svc.tabs(profile=boss_prof)
    assert tabs_boss.ok and tabs_boss.data is not None
    assert [t["target_id"] for t in tabs_boss.data["tabs"]] == [r_boss.data["target_id"]]

    # 5. Listing spaces reports both with independent pause states.
    sp_list = await svc.spaces(profile="default")
    assert sp_list.ok and sp_list.data is not None and sp_list.data["count"] == 2
    ctrl_by_name = {s["space"]: s["control_status"] for s in sp_list.data["spaces"]}
    assert ctrl_by_name == {"boss": "paused", "pdd": "running"}

    # 6. Finishing "boss" closes ONLY boss's tab/window, never host or pdd!
    fin = await svc.space_finish("boss", profile="default", keep=False)
    assert fin.ok and fin.data is not None
    assert fin.data["closed_tabs"] == [r_boss.data["target_id"]]
    assert r_pdd.data["target_id"] in fake_session.targets
    assert "t_host" in fake_session.targets
    assert boss_prof in fake_ov.stopped

    # 7. CLI `--space pdd` routes cleanly to `default__space__pdd`!
    cli_resp, cli_code = await execute_cli_args(["--space", "pdd", "spaces"], service=svc)
    assert cli_code == 0 and cli_resp.ok and cli_resp.data is not None
    assert [s["space"] for s in cli_resp.data["spaces"]] == ["pdd"]


async def _async_val(val: Any) -> Any:
    return val


def test_pinned_hwnd_overlay_tracks_only_assigned_window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Space overlay with pinned_hwnd must ignore other foreground Chrome windows of the same PID."""

    class _U32:
        def __init__(self) -> None:
            self.alive = {5001: True, 5002: True}

        def IsWindow(self, h: int) -> bool:
            return self.alive.get(h, False)

        def IsWindowVisible(self, _h: int) -> bool:
            return True

        def IsIconic(self, _h: int) -> bool:
            return False

        def GetForegroundWindow(self) -> int:
            return 5002  # Different Space window is foreground!

    u = _U32()
    assert pick_active_browser_hwnd(u, {4242}, 0, pinned_hwnd=5001) == 5001
    u.alive[5001] = False
    assert pick_active_browser_hwnd(u, {4242}, 5001, pinned_hwnd=5001) == 0

    class _Api:
        user32 = u

    monkeypatch.setattr("oone_browser.overlay.windows_overlay._Win32GdiPlusApi", lambda: _Api())
    monkeypatch.setattr("oone_browser.overlay.windows_overlay._WNDPROC", lambda fn: fn)
    monkeypatch.setattr("oone_browser.overlay.windows_overlay._HOOKPROC", lambda fn: fn)
    u.alive[5001] = True
    app = WindowsOverlayApp(
        paths=BrowserPaths(data_dir=tmp_path / "d"),
        profile="default__space__boss",
        cdp_port=9222,
        target_pids=[4242],
        token="tok",
        target_hwnd=5001,
        auto_takeover_on_click=False,
    )
    assert app._find_target_chrome_hwnd() == 5001
