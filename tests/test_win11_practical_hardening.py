"""Regression tests for practical Windows 11 & core-loop hardening fixes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from oone_browser.core.human_input import resolve_key_spec
from oone_browser.core.redaction import REDACTED, is_secret_label, redact_text
from oone_browser.core.transport import RawCdpSession
from oone_browser.daemon import ProfileDaemonServer
from oone_browser.errors import BrowserConnectionError, ErrorCode
from oone_browser.file_transfer import (
    _safe_download_leaf_name,
    configure_download_directory,
    wait_for_download_on_session,
)
from oone_browser.models import ElementBounds, SnapshotElement
from oone_browser.overlay.protocol import (
    get_pid_start_time,
    is_overlay_process_alive,
    read_overlay_info,
    write_overlay_info,
)
from oone_browser.overlay.windows_backend import WindowsWin32OverlayBackend
from oone_browser.overlay.windows_overlay import WindowsOverlayApp
from oone_browser.paths import BrowserPaths
from oone_browser.recipe_recorder import _write_recording
from oone_browser.service import BrowserService
from oone_browser.session_state_io import export_session_state, import_session_state
from oone_browser.snapshot import _node_to_ax_candidate
from oone_browser.snapshot_delta import _format_element_line
from oone_browser.watcher import PageChangeWatcher


async def test_navigate_and_reused_start_block_javascript_urls(
    isolated_paths: BrowserPaths,
    fake_clock,
    cdp_hub,
    fake_browser,
) -> None:
    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        assert (await svc.start()).ok is True
        for bad_url in ("javascript:alert(1)", "vbscript:msgbox(1)", "--remote-debugging-address=0.0.0.0"):
            nav_res = await svc.navigate(bad_url)
            assert nav_res.ok is False
            assert nav_res.error is not None
            assert nav_res.error.code == ErrorCode.INVALID_ARGS.value

            start_res = await svc.start(url=bad_url)
            assert start_res.ok is False
            assert start_res.error is not None
            assert start_res.error.code == ErrorCode.INVALID_ARGS.value


async def test_abort_then_stop_or_start_recovers_control_status(
    isolated_paths: BrowserPaths,
    fake_clock,
    cdp_hub,
    fake_browser,
) -> None:
    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        assert (await svc.start()).ok is True
        assert (await svc.abort(reason="user_cancel")).ok is True
        assert svc.get_store("default").get_control_status().status == "aborted"

        # Calling start() on an aborted profile resets control_status back to running.
        res_start = await svc.start()
        assert res_start.ok is True
        assert svc.get_store("default").get_control_status().status == "running"

        # Calling stop() after abort also clears aborted + stale flag files.
        assert (await svc.abort(reason="stop_test")).ok is True
        isolated_paths.pending_dialog_flag_path("default").touch()
        isolated_paths.downloads_configured_flag_path("default").touch()
        assert (await svc.stop()).ok is True
        assert svc.get_store("default").get_control_status().status == "running"
        assert not isolated_paths.pending_dialog_flag_path("default").exists()
        assert not isolated_paths.downloads_configured_flag_path("default").exists()


async def test_daemon_missing_profile_binds_to_daemon_profile(
    isolated_paths: BrowserPaths,
    fake_clock,
    cdp_hub,
    fake_browser,
) -> None:
    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        daemon = ProfileDaemonServer(svc, profile="work")
        reply = await daemon._dispatch_service_rpc("status", {}, "req-missing-prof")
        assert reply["ok"] is True
        assert reply["response"]["profile"] == "work"


async def test_stale_manual_dialog_flag_recovers_on_next_dismiss_and_preserves_policy(
    isolated_paths: BrowserPaths,
    fake_clock,
    cdp_hub,
    fake_browser,
) -> None:
    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
            keep_warm_sessions=True,
        )
        try:
            assert (await svc.start()).ok is True
            # Simulate previous command leaving a manual JS dialog flag on disk.
            flag = isolated_paths.pending_dialog_flag_path("default")
            flag.parent.mkdir(parents=True, exist_ok=True)
            flag.touch()

            # Read-only helper with preserve_dialog_policy=True keeps manual policy intact.
            async with svc._sessions.attached_session(profile="default", dialog_policy="manual") as (
                _st, _state, _h, sess, _o
            ):
                assert sess.dialog_policy == "manual"
                assert flag.is_file()
            async with svc._sessions.attached_session(profile="default", preserve_dialog_policy=True) as (
                _st, _state, _h, sess, _o
            ):
                assert sess.dialog_policy == "manual"

            # Next dismiss command clears the flag and proactively sends Page.handleJavaScriptDialog.
            fake_browser.received_commands.clear()
            snap_res = await svc.snapshot(dialog_policy="dismiss")
            assert snap_res.ok is True
            assert not flag.exists()
            handle_cmds = [c for c in fake_browser.received_commands if c["method"] == "Page.handleJavaScriptDialog"]
            assert len(handle_cmds) == 1
            assert handle_cmds[0]["params"]["accept"] is False
        finally:
            await svc.close()


async def test_cold_cli_stale_manual_dialog_fails_fast_with_js_dialog_open(
    isolated_paths: BrowserPaths,
    fake_clock,
    cdp_hub,
    fake_browser,
) -> None:
    from oone_browser.errors import ActionTimeoutError

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
            keep_warm_sessions=False,
        )
        assert (await svc.start()).ok is True
        flag = isolated_paths.pending_dialog_flag_path("default")
        flag.touch()

        async def _fake_recover(self: Any, **_kw: Any) -> bool:
            return False

        async def _fake_retain(self: Any, **_kw: Any) -> None:
            raise ActionTimeoutError("Page.enable timed out")

        with (
            patch.object(RawCdpSession, "recover_stale_js_dialog", _fake_recover),
            patch.object(RawCdpSession, "retain_page_domain", _fake_retain),
        ):
            res = await svc.snapshot(dialog_policy="dismiss")
        assert res.ok is False
        assert res.error is not None
        assert res.error.code == ErrorCode.JS_DIALOG_OPEN.value
        assert flag.is_file()


async def test_download_filename_sanitization_and_buffered_completion(
    isolated_paths: BrowserPaths,
    fake_clock,
    cdp_hub,
    fake_browser,
) -> None:
    # Windows reserved names, trailing dots/spaces, and traversal are neutralized.
    assert _safe_download_leaf_name("CON.txt") == "_CON.txt"
    assert _safe_download_leaf_name("nul") == "_nul"
    assert _safe_download_leaf_name("report.txt...  ") == "report.txt"
    assert _safe_download_leaf_name("../../evil.exe") == "evil.exe"

    async with cdp_hub.make_http_client() as client:
        async with RawCdpSession(
            fake_browser.http_url,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            clock=fake_clock,
        ) as session:
            await session.ensure_single_tab()
            dl_dir = await configure_download_directory(session, isolated_paths, "default")
            assert isolated_paths.downloads_configured_flag_path("default").is_file()
            # Prefers behavior='allow' so Chrome preserves original filenames directly.
            set_cmds = [c for c in fake_browser.received_commands if c["method"] == "Browser.setDownloadBehavior"]
            assert set_cmds and set_cmds[-1]["params"]["behavior"] == "allow"

            # Simulate a fast download that already completed in the ring buffer BEFORE wait() is called.
            real_file = dl_dir / "invoice.pdf"
            real_file.write_bytes(b"%PDF-1.7 test")
            session._dispatch_cdp_event(
                {
                    "method": "Browser.downloadWillBegin",
                    "params": {
                        "guid": "dl-fast-1",
                        "suggestedFilename": "invoice.pdf",
                        "url": "http://127.0.0.1:8000/invoice.pdf",
                    },
                }
            )
            session._dispatch_cdp_event(
                {
                    "method": "Browser.downloadProgress",
                    "params": {"guid": "dl-fast-1", "state": "completed", "totalBytes": 13},
                }
            )
            res = await wait_for_download_on_session(session, isolated_paths, "default", timeout=1.0, clock=fake_clock)
            assert res["completed"] is True
            assert res["suggested_filename"] == "invoice.pdf"
            assert Path(res["path"]).is_file()


async def test_state_export_redacts_keys_and_import_skips_origin_mismatch(
    tmp_path: Path,
    fake_clock,
    cdp_hub,
    fake_browser,
) -> None:
    async with cdp_hub.make_http_client() as client:
        async with RawCdpSession(
            fake_browser.http_url,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            clock=fake_clock,
        ) as session:
            await session.ensure_single_tab()

            async def _fake_eval(expr: str, **_kwargs: Any) -> Any:
                if "expected_origin" in expr:
                    # Simulate JS returning origin_mismatch when current tab origin differs.
                    return json.dumps(
                        {
                            "kind": "oone_storage_write",
                            "skipped_reason": "origin_mismatch",
                            "expected_origin": "https://app.example",
                            "current_origin": "https://other.example",
                            "local_storage_imported": 0,
                            "session_storage_imported": 0,
                        }
                    )
                return json.dumps(
                    {
                        "kind": "oone_storage_dump",
                        "origin": "https://app.example",
                        "local_storage": {"user_alice@example.com": "val1", "theme": "dark"},
                        "session_storage": {"token=sk-1234567890abcdef": "val2"},
                    }
                )

            with patch.object(session, "evaluate_isolated", side_effect=_fake_eval):
                out_file = tmp_path / "state.json"
                exported = await export_session_state(session, out_path=out_file, clock=fake_clock)
                assert "alice@example.com" not in json.dumps(exported)
                assert "sk-1234567890abcdef" not in json.dumps(exported)

                imported = await import_session_state(session, file_path=out_file)
                assert imported["storage_skipped_reason"] == "origin_mismatch"
                assert imported["local_storage_imported"] == 0
                assert imported["session_storage_imported"] == 0


async def test_watch_exits_cleanly_on_transport_disconnect(
    isolated_paths: BrowserPaths,
    fake_clock,
    cdp_hub,
    fake_browser,
) -> None:
    async with cdp_hub.make_http_client() as client:
        async with RawCdpSession(
            fake_browser.http_url,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            clock=fake_clock,
        ) as session:
            await session.ensure_single_tab()
            store = BrowserService(paths=isolated_paths, clock=fake_clock).get_store("default")
            watcher = PageChangeWatcher(
                session,
                store,
                profile="default",
                cdp_port=9222,
                modes=("nav", "title"),
                poll_interval_seconds=5.0,
                clock=fake_clock,
            )

            async def _drop_soon() -> None:
                await asyncio.sleep(0.05)
                session._fail_pending_requests("browser process closed")

            dropper = asyncio.create_task(_drop_soon())
            try:
                with pytest.raises(BrowserConnectionError) as exc_info:
                    await asyncio.wait_for(watcher.run(), timeout=2.0)
                assert exc_info.value.code == ErrorCode.CDP_CONNECTION_FAILED
            finally:
                await dropper


def test_redaction_idempotency_snapshot_secret_masking_delta_and_keys() -> None:
    # No double closing bracket and strictly idempotent.
    once = redact_text("token=sk-1234567890abcdef&api_key=mysecret")
    assert once == "token=[REDACTED]&api_key=[REDACTED]"
    assert redact_text(once) == once

    # Secret label detection without benign false positives.
    assert is_secret_label("API Key") is True
    assert is_secret_label("Password") is True
    assert is_secret_label("API 密钥") is True
    assert is_secret_label("Username") is False
    assert is_secret_label("Token usage limit") is False

    # Snapshot masks secret-labeled textbox values while leaving normal textboxes readable.
    secret_cand = _node_to_ax_candidate(
        "f1",
        {
            "backendDOMNodeId": 10,
            "role": {"value": "textbox"},
            "name": {"value": "API Key"},
            "value": {"value": "plain-custom-secret-999"},
            "properties": [{"name": "focusable", "value": {"value": True}}],
        },
        interactive_only=True,
    )
    assert secret_cand is not None
    assert secret_cand["value"] == REDACTED

    normal_cand = _node_to_ax_candidate(
        "f1",
        {
            "backendDOMNodeId": 11,
            "role": {"value": "textbox"},
            "name": {"value": "Username"},
            "value": {"value": "tester"},
            "properties": [{"name": "focusable", "value": {"value": True}}],
        },
        interactive_only=True,
    )
    assert normal_cand is not None
    assert normal_cand["value"] == "tester"

    # Delta formatting omits checked=false / expanded=false noise.
    el_false = SnapshotElement(
        ref="@e1",
        role="checkbox",
        name="Remember",
        bounds=ElementBounds(x=10, y=20, width=20, height=20, center_x=20, center_y=30),
        checked=False,
        expanded=False,
    )
    line_false = _format_element_line("+", el_false)
    assert "checked" not in line_false
    assert "expanded" not in line_false

    el_true = el_false.model_copy(update={"checked": True, "expanded": True})
    line_true = _format_element_line("~", el_true)
    assert "[checked,expanded]" in line_true

    # Case-insensitive special keys preserve single-letter case.
    assert resolve_key_spec("enter") == ("Enter", "Enter", 13, "\r", False)
    assert resolve_key_spec("escape") == ("Escape", "Escape", 27, "", False)
    assert resolve_key_spec("arrowdown") == ("ArrowDown", "ArrowDown", 40, "", False)
    assert resolve_key_spec("a") == ("a", "KeyA", 65, "a", False)
    assert resolve_key_spec("A") == ("A", "KeyA", 65, "A", True)


def test_overlay_no_cmdline_token_atomic_files_and_fast_double_esc(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = BrowserPaths(data_dir=tmp_path / "data")
    write_overlay_info(paths, "default", {"pid": 1, "udp_port": 12345, "token": "secret-tok"})
    assert read_overlay_info(paths, "default")["token"] == "secret-tok"
    assert not list(paths.profile_dir("default").glob("*.tmp"))

    _write_recording(paths, "default", {"active": True, "name": "rec1", "steps": []})
    assert paths.recording_path("default").is_file()
    assert not list(paths.profile_dir("default").glob("*.tmp"))

    # WindowsWin32OverlayBackend must NOT pass --token on command line.
    launched_cmds: list[list[str]] = []

    class _DummyProc:
        pass

    monkeypatch.setattr("oone_browser.overlay.windows_backend.os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(
        "oone_browser.overlay.windows_backend.subprocess.Popen",
        lambda cmd, **_kw: launched_cmds.append(list(cmd)) or _DummyProc(),
    )
    monkeypatch.setattr(
        "oone_browser.overlay.windows_backend.ping_overlay_udp",
        lambda _p, _prof, timeout=0.35: {"running": True, "pid": 999},
    )
    backend = WindowsWin32OverlayBackend()
    res = backend.launch(paths=paths, profile="default", cdp_port=9222, target_pids=[1234])
    assert res["running"] is True
    assert launched_cmds
    assert "--token" not in launched_cmds[0]

    # Fast <50ms Escape double-tap caught via LSB 0x0001 after foreground entry flush.
    class _EscUser32:
        def __init__(self) -> None:
            self.key_states = [0x0001, 0x0001, 0x0001]  # 1st flushed on entry, 2nd & 3rd are fast taps
            self.idx = 0

        def GetForegroundWindow(self) -> int:
            return 100

        def GetAsyncKeyState(self, _vk: int) -> int:
            val = self.key_states[min(self.idx, len(self.key_states) - 1)]
            self.idx += 1
            return val

    class _FakeApi:
        def __init__(self, u: Any) -> None:
            self.user32 = u

    fake_u = _EscUser32()
    monkeypatch.setenv("OONE_BROWSER_OVERLAY_HOLD_SECONDS", "45")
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
    assert app._default_hold_seconds == 45.0
    app._position_pill_for_frame = lambda **_kw: None  # type: ignore[method-assign]
    app._last_resume_mono = 0.0
    app._lease.on_lease(10.0, active=True, ttl_seconds=60.0)

    # Tick 1 enters foreground and flushes stale LSB bit without counting a press.
    app._poll_double_esc(100, 10.0)
    assert app._control_status == "running"
    # Tick 2 registers first fast tap (pressed & released between ticks).
    app._poll_double_esc(100, 10.1)
    assert app._control_status == "running"
    # Tick 3 registers second fast tap within 0.8s -> triggers pause!
    app._poll_double_esc(100, 10.25)
    assert app._control_status == "paused"


async def test_agent_control_auto_revives_overlay_on_already_open_browser_and_respects_no_overlay(
    isolated_paths: BrowserPaths,
    fake_clock,
    cdp_hub,
    fake_browser,
) -> None:
    import os as _os

    from oone_browser.overlay.win32_window import pick_active_browser_hwnd

    start_calls: list[dict[str, Any]] = []
    target_calls: list[list[int]] = []
    lease_calls: list[dict[str, Any]] = []

    class _FakeOverlay:
        def start(self, *, profile: str, cdp_port: int, target_pids: list[int], **_kw: Any) -> dict[str, Any]:
            start_calls.append({"profile": profile, "cdp_port": cdp_port, "target_pids": list(target_pids)})
            write_overlay_info(
                isolated_paths,
                profile,
                {
                    "profile": profile,
                    "pid": _os.getpid(),
                    "pid_start_time": get_pid_start_time(_os.getpid()),
                    "udp_port": 45678,
                    "cdp_port": cdp_port,
                    "token": "t",
                },
            )
            return {"running": True, "started_new": True}

        def stop(self, profile: str) -> dict[str, Any]:
            isolated_paths.overlay_info_path(profile).unlink(missing_ok=True)
            return {"stopped": True}

        def notify_lease(self, _p: str, **kw: Any) -> bool:
            lease_calls.append(dict(kw))
            return True

        def notify_action(self, *_a: Any, **_kw: Any) -> bool:
            return True

        def notify_viewport(self, *_a: Any, **_kw: Any) -> bool:
            return True

        def notify_cursor(self, *_a: Any, **_kw: Any) -> bool:
            return True

        def notify_target(self, _p: str, pids: list[int]) -> bool:
            target_calls.append(list(pids))
            return True

    def _fake_port_pids(port: int) -> set[int]:
        return {24012} if port == 9222 else {55555}

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            listening_pids_fn=_fake_port_pids,
            probe_ports=(9222,),
            overlay_manager=_FakeOverlay(),  # type: ignore[arg-type]
            auto_overlay=True,
        )
        # 1. Start browser, then simulate overlay having auto-exited (overlay.json absent).
        assert (await svc.start()).ok is True
        start_calls.clear()
        isolated_paths.overlay_info_path("default").unlink(missing_ok=True)

        # Controlling an already-open page via snapshot auto-revives overlay!
        assert (await svc.snapshot()).ok is True
        assert len(start_calls) == 1
        assert start_calls[0]["cdp_port"] == 9222
        assert start_calls[0]["target_pids"] == [24012]
        assert any(call.get("active") is True for call in lease_calls)

        # 2. Fast path: next command sees live overlay PID and does NOT re-spawn start().
        start_calls.clear()
        assert (await svc.read()).ok is True
        assert start_calls == []

        # 3. Cross-port target PID isolation: explicit other port does not mix stale owned_pids.
        store = svc.get_store("default")
        store.update_session(
            cdp_http="http://127.0.0.1:9222",
            cdp_port=9222,
            ownership="managed",
            owned_pids=[24012],
        )
        assert svc._resolve_overlay_target_pids("default", 9335) == [55555]

        # 4. Explicit start(overlay=False) suppresses auto-revive until re-enabled.
        assert (await svc.start(overlay=False)).ok is True
        isolated_paths.overlay_info_path("default").unlink(missing_ok=True)
        start_calls.clear()
        assert (await svc.snapshot()).ok is True
        assert start_calls == []
        assert (await svc.overlay_start()).ok is True
        assert len(start_calls) == 1

    # 5. Multi-window picker prefers visible foreground HWND over minimized first HWND.
    class _MultiWinUser32:
        def IsWindow(self, _h: int) -> bool:
            return True

        def IsWindowVisible(self, _h: int) -> bool:
            return True

        def IsIconic(self, h: int) -> bool:
            return h == 101

        def GetForegroundWindow(self) -> int:
            return 202

    with patch("oone_browser.platform.windows.enum_win32_primary_browser_hwnds", return_value=(True, [101, 202])):
        assert pick_active_browser_hwnd(_MultiWinUser32(), {24012}, 101) == 202


def test_viewport_and_notch_layout_locks_to_native_render_rect_and_ignores_fake_placeholder() -> None:
    from oone_browser.overlay.win32_window import compute_viewport_and_notch_layout

    frame = (159, 165, 1935, 1416)
    client = (161, 165, 1931, 1414)
    # Chrome window without bookmarks bar: native render child starts 97px below client top.
    render_vp = (161, 262, 1931, 1317)
    vp_in_frame, pill_rect, _ox, _oy, tb = compute_viewport_and_notch_layout(
        frame_rect=frame,
        client_rect=client,
        scale=1.5,
        toolbar_height_px=138,
        render_viewport_rect=render_vp,
        viewport_h=720.0,
        viewport_dpr=1.0,
        viewport_reported=False,
        is_paused=False,
        offset_x=0,
        offset_y=0,
    )
    assert vp_in_frame == (2, 97, 1931, 1317)
    assert tb == 97
    assert pill_rect[1] == 262  # Notch flush to exact bottom of Chrome address bar.

    # Without render_viewport_rect and before real UDP viewport arrives, fake 720.0 must NOT poison toolbar_height_px.
    vp2, _pill2, _ox2, _oy2, tb2 = compute_viewport_and_notch_layout(
        frame_rect=(0, 0, 1400, 960),
        client_rect=(0, 0, 1400, 960),
        scale=1.0,
        toolbar_height_px=None,
        render_viewport_rect=None,
        viewport_h=720.0,
        viewport_dpr=1.0,
        viewport_reported=False,
        is_paused=False,
        offset_x=0,
        offset_y=0,
    )
    assert tb2 is None
    assert vp2[1] == 87  # Clean default toolbar height, NOT 960 - 720 = 240!


async def test_issue44_reused_unrelated_pid_revives_overlay_and_cleans_stale(
    isolated_paths: BrowserPaths,
    fake_clock,
    cdp_hub,
    fake_browser,
) -> None:
    import os as _os

    cur_pid = _os.getpid()
    cur_start = get_pid_start_time(cur_pid)
    start_calls: list[dict[str, Any]] = []

    class _FakeOverlay:
        def start(self, *, profile: str, cdp_port: int, target_pids: list[int], **_kw: Any) -> dict[str, Any]:
            start_calls.append({"profile": profile, "cdp_port": cdp_port, "target_pids": list(target_pids)})
            write_overlay_info(
                isolated_paths,
                profile,
                {
                    "profile": profile,
                    "pid": cur_pid,
                    "pid_start_time": cur_start,
                    "udp_port": 45679,
                    "cdp_port": cdp_port,
                    "token": "fresh-tok",
                },
            )
            return {"running": True, "started_new": True}

        def stop(self, profile: str) -> dict[str, Any]:
            isolated_paths.overlay_info_path(profile).unlink(missing_ok=True)
            return {"stopped": True}

        def notify_lease(self, *_a: Any, **_kw: Any) -> bool:
            return True

        def notify_action(self, *_a: Any, **_kw: Any) -> bool:
            return True

        def notify_viewport(self, *_a: Any, **_kw: Any) -> bool:
            return True

        def notify_cursor(self, *_a: Any, **_kw: Any) -> bool:
            return True

        def notify_target(self, *_a: Any, **_kw: Any) -> bool:
            return True

    # 1. Stale overlay.json pointing to live unrelated PID (no pid_start_time) -> cleaned & treated as dead.
    write_overlay_info(
        isolated_paths,
        "default",
        {"profile": "default", "pid": cur_pid, "udp_port": 40001, "cdp_port": 9222, "token": "stale-1"},
    )
    assert is_overlay_process_alive(isolated_paths, "default") is None
    assert not isolated_paths.overlay_info_path("default").exists()

    # 2. Stale overlay.json with mismatched pid_start_time (PID reused) -> cleaned & triggers revive on snapshot().
    if cur_start is not None:
        write_overlay_info(
            isolated_paths,
            "default",
            {
                "profile": "default",
                "pid": cur_pid,
                "pid_start_time": cur_start + 999999,
                "udp_port": 40002,
                "cdp_port": 9222,
                "token": "stale-2",
            },
        )
        assert is_overlay_process_alive(isolated_paths, "default") is None
        assert not isolated_paths.overlay_info_path("default").exists()

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            listening_pids_fn=lambda _p: {24012},
            probe_ports=(9222,),
            overlay_manager=_FakeOverlay(),  # type: ignore[arg-type]
            auto_overlay=True,
        )
        assert (await svc.start()).ok is True
        start_calls.clear()

        # Plant stale overlay.json pointing to live unrelated PID right before a control command.
        write_overlay_info(
            isolated_paths,
            "default",
            {
                "profile": "default",
                "pid": cur_pid,
                "pid_start_time": (cur_start + 777) if cur_start is not None else None,
                "udp_port": 40003,
                "cdp_port": 9222,
                "token": "stale-3",
            },
        )
        assert (await svc.snapshot()).ok is True
        assert len(start_calls) == 1
        live = read_overlay_info(isolated_paths, "default")
        assert live is not None and live.get("token") == "fresh-tok"

        # Fast path with matching pid_start_time avoids re-spawning.
        start_calls.clear()
        if cur_start is not None:
            assert (await svc.read()).ok is True
            assert start_calls == []


async def test_issue44_concurrent_revive_and_manager_start_launch_only_once(
    isolated_paths: BrowserPaths,
    fake_clock,
    cdp_hub,
    fake_browser,
) -> None:
    import concurrent.futures
    import os as _os
    import time as _time

    from oone_browser.overlay.manager import OverlayManager

    cur_pid = _os.getpid()
    cur_start = get_pid_start_time(cur_pid)
    start_calls = 0

    class _SlowFakeOverlay:
        def start(self, *, profile: str, cdp_port: int, target_pids: list[int], **_kw: Any) -> dict[str, Any]:
            nonlocal start_calls
            start_calls += 1
            _time.sleep(0.12)
            write_overlay_info(
                isolated_paths,
                profile,
                {
                    "profile": profile,
                    "pid": cur_pid,
                    "pid_start_time": cur_start,
                    "udp_port": 45680,
                    "cdp_port": cdp_port,
                    "token": f"tok-{start_calls}",
                },
            )
            return {"running": True, "started_new": True}

        def stop(self, _p: str) -> dict[str, Any]:
            return {"stopped": True}

        def notify_lease(self, *_a: Any, **_kw: Any) -> bool:
            return True

        def notify_action(self, *_a: Any, **_kw: Any) -> bool:
            return True

        def notify_viewport(self, *_a: Any, **_kw: Any) -> bool:
            return True

        def notify_cursor(self, *_a: Any, **_kw: Any) -> bool:
            return True

        def notify_target(self, *_a: Any, **_kw: Any) -> bool:
            return True

    # 1. Two concurrent control commands on dead overlay must serialize revive and call start() once.
    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            listening_pids_fn=lambda _p: {24012},
            probe_ports=(9222,),
            overlay_manager=_SlowFakeOverlay(),  # type: ignore[arg-type]
            auto_overlay=True,
        )
        assert (await svc.start()).ok is True
        start_calls = 0
        isolated_paths.overlay_info_path("default").unlink(missing_ok=True)

        # On OSes where get_pid_start_time() is None (e.g. macOS), stub verify_pid_matches_overlay so
        # the second concurrent caller sees the freshly written PID as alive after lock release.
        with patch("oone_browser.core.window_host.verify_pid_matches_overlay", return_value=True):
            r1, r2 = await asyncio.gather(svc.snapshot(), svc.read())
        assert r1.ok is True and r2.ok is True
        assert start_calls == 1

    # 2. Direct concurrent OverlayManager.start() calls also serialize via overlay.lock.
    launch_calls = 0
    is_live = False

    class _SlowBackend:
        backend_name = "stub"

        def capabilities(self) -> dict[str, Any]:
            return {"backend": "stub", "supported": True}

        def launch(self, **_kw: Any) -> dict[str, Any]:
            nonlocal launch_calls, is_live
            launch_calls += 1
            _time.sleep(0.12)
            is_live = True
            return {"running": True, "started_new": True}

    mgr = OverlayManager(isolated_paths, backend=_SlowBackend())  # type: ignore[arg-type]
    with patch(
        "oone_browser.overlay.manager.ping_overlay_udp",
        side_effect=lambda *_a, **_kw: ({"running": True, "pid": cur_pid} if is_live else None),
    ):
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(mgr.start, profile="default", cdp_port=9222, target_pids=[24012])
            f2 = pool.submit(mgr.start, profile="default", cdp_port=9222, target_pids=[24012])
            res1, res2 = f1.result(timeout=5.0), f2.result(timeout=5.0)
    assert launch_calls == 1
    assert sorted([bool(res1["started_new"]), bool(res2["started_new"])]) == [False, True]

