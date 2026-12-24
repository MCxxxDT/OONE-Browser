"""Offline tests for Scheme A dual-mode session management (attach existing vs launch managed)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from oone_browser.core.clock import FakeClock
import oone_browser.core.window_host as window_host_mod
from oone_browser.core.window_host import (
    BACKGROUND_KEEPALIVE_CHROME_ARGS,
    ChromeWindowHost,
    build_chrome_launch_args,
)
from oone_browser.errors import ErrorCode
from oone_browser.paths import BrowserPaths
from oone_browser.service import BrowserService

from fake_cdp import FakeCdpBrowser, FakeCdpHub


def test_build_chrome_launch_args_is_normal_visible_loopback_and_keepalive(tmp_path: Path) -> None:
    profile_dir = tmp_path / "profile with spaces"
    args = build_chrome_launch_args(
        r"C:\Program Files\Chrome\chrome.exe",
        cdp_port=9335,
        profile_dir=profile_dir,
        start_url="https://example.invalid/",
    )
    assert "--remote-debugging-address=127.0.0.1" in args
    assert "--remote-debugging-port=9335" in args
    assert f"--user-data-dir={profile_dir}" in args
    assert "--window-size=1280,860" in args
    for flag in BACKGROUND_KEEPALIVE_CHROME_ARGS:
        assert flag in args
    # Phase 1 uses normal visible window and strictly zero webdriver/headless/allow-origins flags.
    assert "--start-minimized" not in args
    assert all("--remote-allow-origins" not in a for a in args)
    assert all("--enable-automation" not in a for a in args)
    assert all("--headless" not in a for a in args)


async def test_scheme_a_auto_attaches_existing_user_port_and_stop_preserves_it(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    # Port 9222 already has a user browser with an open tab.
    existing_tab_id = fake_browser.targets[0]["targetId"]

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            listening_pids_fn=lambda port: {8888} if port == 9222 else set(),
            probe_ports=(9222,),
        )
        # First attach with --url must open a dedicated background tab rather than hijacking user's tab.
        res = await svc.start(url="https://example.invalid/workspace")
        assert res.ok is True
        assert res.data is not None
        assert res.data["cdp_port"] == 9222
        assert res.data["ownership"] == "external"
        assert res.data["reused_existing"] is True
        assert res.data["target_id"] != existing_tab_id

        # Second start reuses the exact same profile session & bound tab.
        res2 = await svc.start()
        assert res2.ok is True
        assert res2.data is not None
        assert res2.data["target_id"] == res.data["target_id"]

        # `stop` on an external browser MUST NOT send Browser.close or kill user's browser.
        stop_res = await svc.stop()
        assert stop_res.ok is True
        assert stop_res.data is not None
        assert stop_res.data["closed"] is False
        assert stop_res.data["detached"] is True
        assert stop_res.data["reason"] == "external_browser_preserved"
        assert fake_browser.closed_by_cdp is False


async def test_scheme_a_falls_back_to_managed_launch_when_no_user_debug_port(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_exe = tmp_path / "Fake Browser" / "chrome.exe"
    fake_exe.parent.mkdir(parents=True, exist_ok=True)
    fake_exe.write_text("", encoding="utf-8")

    spawned_cmds: list[list[str]] = []
    managed_browser: FakeCdpBrowser | None = None

    def _spawn(cmd: list[str]) -> tuple[int, None]:
        nonlocal managed_browser
        spawned_cmds.append(cmd)
        port_arg = next(a for a in cmd if a.startswith("--remote-debugging-port="))
        port = int(port_arg.split("=", 1)[1])
        managed_browser = cdp_hub.register(FakeCdpBrowser(port=port, initial_url="https://example.invalid/new"))
        return 4242, None

    def _host_factory(**kwargs: Any) -> ChromeWindowHost:
        return ChromeWindowHost(
            cdp_http=kwargs["cdp_http"],
            profile_dir=kwargs["profile_dir"],
            initial_owned_pids=kwargs.get("initial_owned_pids", ()),
            launched_by_host=kwargs.get("launched_by_host", False),
            find_browser_fn=lambda: ("Fake Chrome", fake_exe),
            listening_pids_fn=lambda p: {4242} if (managed_browser and p == managed_browser.port and managed_browser.reachable) else set(),
            free_port_fn=lambda: 9444,
            spawn_fn=_spawn,
            bring_to_front_fn=lambda _p: (True, [777]),
            visibility_probe_fn=lambda _p: "visible_unfocused",
            http_client=kwargs["http_client"],
            clock=kwargs["clock"],
        )

    # Never invoke real OS pid inspection/termination on synthetic pid 4242.
    monkeypatch.setattr(window_host_mod, "_is_pid_alive", lambda _pid: False)
    monkeypatch.setattr(window_host_mod, "_signal_pid_sync", lambda _pid, force=False: None)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            window_host_factory=_host_factory,
            listening_pids_fn=lambda _p: set(),
            free_port_fn=lambda: 9444,
            probe_ports=(9222,),
        )
        # --attach fails cleanly when no debug port is open.
        attach_fail = await svc.start(attach_only=True)
        assert attach_fail.ok is False
        assert attach_fail.error is not None
        assert attach_fail.error.code == ErrorCode.BROWSER_NOT_RUNNING.value

        # Default start falls back cleanly to managed normal-window launch.
        res = await svc.start(url="https://example.invalid/new")
        assert res.ok is True
        assert res.data is not None
        assert res.data["ownership"] == "managed"
        assert res.data["launched_new"] is True
        assert len(spawned_cmds) == 1
        assert managed_browser is not None

        # `show` explicitly brings window to foreground and activates bound tab.
        show_res = await svc.show()
        assert show_res.ok is True
        assert show_res.data is not None
        assert show_res.data["shown"] is True
        assert any(c["method"] == "Target.activateTarget" for c in managed_browser.received_commands)

        # `stop` gracefully closes the managed browser via Browser.close.
        stop_res = await svc.stop()
        assert stop_res.ok is True
        assert stop_res.data is not None
        assert stop_res.data["closed"] is True
        assert managed_browser.closed_by_cdp is True


async def test_tabs_select_tab_and_navigate_redact_sensitive_urls(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    second_tid = fake_browser.add_tab(
        url="https://example.invalid/doc?token=supersecret123&tab=2",
        title="Secret Doc",
    )
    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()

        tabs_res = await svc.tabs()
        assert tabs_res.ok is True
        assert tabs_res.data is not None
        urls = [t["url"] for t in tabs_res.data["tabs"]]
        assert all("supersecret123" not in u for u in urls)

        sel_res = await svc.select_tab(second_tid)
        assert sel_res.ok is True
        assert sel_res.data is not None
        assert sel_res.data["target_id"] == second_tid
        assert "supersecret123" not in sel_res.data["url"]

        nav_res = await svc.navigate("https://example.invalid/next?api_key=sk-123456789012345")
        assert nav_res.ok is True
        assert nav_res.data is not None
        assert "sk-123456789012345" not in nav_res.data["requested_url"]
        # Navigate must extend cross-process suppression trailing window.
        assert svc.get_store("default").is_suppressed_now()[0] is True


def test_spawn_detached_browser_uses_breakaway_and_falls_back_on_win32(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    class _DummyProc:
        pid = 9001

    def _fake_popen_ok(cmd: list[str], **kwargs: Any) -> _DummyProc:
        calls.append({"cmd": cmd, "kwargs": kwargs})
        return _DummyProc()

    monkeypatch.setattr(window_host_mod.os, "name", "nt")
    monkeypatch.setattr(window_host_mod.subprocess, "Popen", _fake_popen_ok)
    pid, _proc = window_host_mod._spawn_detached_browser(["chrome.exe"])
    assert pid == 9001
    assert len(calls) == 1
    assert calls[0]["kwargs"]["creationflags"] == (
        window_host_mod._WIN32_DETACHED_BASE_FLAGS | window_host_mod._WIN32_CREATE_BREAKAWAY_FROM_JOB
    )
    assert calls[0]["kwargs"]["close_fds"] is True

    # If host Job Object rejects breakaway with PermissionError, fall back to base detached flags.
    calls.clear()

    def _fake_popen_fallback(cmd: list[str], **kwargs: Any) -> _DummyProc:
        calls.append({"cmd": cmd, "kwargs": kwargs})
        if len(calls) == 1:
            raise PermissionError("Access is denied")
        return _DummyProc()

    monkeypatch.setattr(window_host_mod.subprocess, "Popen", _fake_popen_fallback)
    pid2, _proc2 = window_host_mod._spawn_detached_browser(["chrome.exe"])
    assert pid2 == 9001
    assert len(calls) == 2
    assert calls[1]["kwargs"]["creationflags"] == window_host_mod._WIN32_DETACHED_BASE_FLAGS


async def test_managed_start_waits_for_initial_url_commit_and_sets_navigated(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_exe = tmp_path / "chrome.exe"
    fake_exe.write_text("", encoding="utf-8")
    managed_browser: FakeCdpBrowser | None = None
    eval_polls = 0

    def _spawn(cmd: list[str]) -> tuple[int, None]:
        nonlocal managed_browser
        port_arg = next(a for a in cmd if a.startswith("--remote-debugging-port="))
        port = int(port_arg.split("=", 1)[1])
        # Simulate real Chrome answering /json/version while initial tab is still about:blank.
        managed_browser = cdp_hub.register(
            FakeCdpBrowser(port=port, initial_url="about:blank", initial_title="")
        )
        orig_handle = managed_browser.handle_command

        def _delayed_commit(msg: dict[str, Any]) -> dict[str, Any]:
            nonlocal eval_polls
            if msg.get("method") == "Runtime.evaluate":
                eval_polls += 1
                if eval_polls >= 2 and managed_browser is not None:
                    managed_browser.set_tab_state(
                        url="https://example.invalid/landed",
                        title="Landed Title",
                    )
            return orig_handle(msg)

        managed_browser.handle_command = _delayed_commit  # type: ignore[method-assign]
        return 5151, None

    def _host_factory(**kwargs: Any) -> ChromeWindowHost:
        return ChromeWindowHost(
            cdp_http=kwargs["cdp_http"],
            profile_dir=kwargs["profile_dir"],
            initial_owned_pids=kwargs.get("initial_owned_pids", ()),
            launched_by_host=kwargs.get("launched_by_host", False),
            find_browser_fn=lambda: ("Fake Chrome", fake_exe),
            listening_pids_fn=lambda p: {5151} if (managed_browser and p == managed_browser.port and managed_browser.reachable) else set(),
            free_port_fn=lambda: 9445,
            spawn_fn=_spawn,
            bring_to_front_fn=lambda _p: (True, [888]),
            visibility_probe_fn=lambda _p: "visible_foreground",
            http_client=kwargs["http_client"],
            clock=kwargs["clock"],
        )

    monkeypatch.setattr(window_host_mod, "_is_pid_alive", lambda _pid: False)
    monkeypatch.setattr(window_host_mod, "_signal_pid_sync", lambda _pid, force=False: None)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            window_host_factory=_host_factory,
            listening_pids_fn=lambda _p: set(),
            probe_ports=(9222,),
        )
        res = await svc.start(url="https://example.invalid/landed", wait_timeout=3.0)
        assert res.ok is True
        assert res.data is not None
        assert res.data["launched_new"] is True
        assert res.data["navigated"] is True
        assert res.data["url"] == "https://example.invalid/landed"
        assert res.data["title"] == "Landed Title"
