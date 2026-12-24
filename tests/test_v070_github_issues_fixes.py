"""Comprehensive regression tests covering GitHub Issues #1 through #6 and v0.7.0 upgrades."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
from pathlib import Path
import random
import subprocess
import sys
from typing import Any

import pytest

from oone_browser.cli import execute_cli_args
from oone_browser.core.clock import FakeClock
from oone_browser.core.transport import RawCdpSession
import oone_browser.core.window_host as window_host_mod
from oone_browser.core.window_host import (
    ChromeWindowHost,
    verify_pid_matches_browser_profile,
    verify_pid_matches_overlay,
)
from oone_browser.daemon import ProfileDaemonServer, daemon_rpc_call, resolve_uds_socket_path
from oone_browser.errors import ErrorCode, OoneBrowserError
from oone_browser.mcp_server import create_mcp_server, get_tool_definitions
from oone_browser.overlay.protocol import stop_overlay_udp, write_overlay_info
from oone_browser.paths import BrowserPaths
from oone_browser.recipes import url_matches_pattern
from oone_browser.service import BrowserService

from fake_cdp import FakeCdpBrowser, FakeCdpHub


# ---------------------------------------------------------------------------
# Issue #1: Cross-platform import safety, long UDS path, and enabled 3-OS CI
# ---------------------------------------------------------------------------


def test_issue1_cross_platform_guards_uds_shortening_and_ci_enabled(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]

    # 1. Real 3-OS GitHub Actions CI workflow is enabled under .github/workflows/ci.yml.
    ci_path = repo_root / ".github" / "workflows" / "ci.yml"
    assert ci_path.is_file()
    ci_text = ci_path.read_text(encoding="utf-8")
    assert "ubuntu-latest" in ci_text
    assert "macos-latest" in ci_text or "macos-15" in ci_text
    assert "windows-latest" in ci_text
    assert "--extra mcp" in ci_text

    # 2. windows_overlay.py guards WINFUNCTYPE behind sys.platform == "win32" so Linux/macOS import never crashes.
    win_ov_src = (repo_root / "src" / "oone_browser" / "overlay" / "windows_overlay.py").read_text(
        encoding="utf-8"
    )
    assert 'if sys.platform == "win32"' in win_ov_src
    assert 'hasattr(ctypes, "WINFUNCTYPE")' in win_ov_src

    # 3. Long data_dir paths automatically shorten AF_UNIX socket paths <= 96 UTF-8 bytes.
    deep_root = tmp_path / ("very_long_directory_segment_" * 4) / "oone_data"
    long_paths = BrowserPaths(data_dir=deep_root)
    assert len(str(long_paths.daemon_socket_path("default")).encode("utf-8")) > 96
    resolved = resolve_uds_socket_path(long_paths, "default")
    assert resolved is not None
    assert len(str(resolved).encode("utf-8")) <= 96


def test_package_lazy_import_avoids_eager_heavy_modules() -> None:
    """Importing `oone_browser` should stay lightweight without eagerly importing httpx/websockets/service."""
    code = (
        "import json, sys, oone_browser; "
        "print(json.dumps({"
        "'version': oone_browser.__version__, "
        "'service': 'oone_browser.service' in sys.modules, "
        "'httpx': 'httpx' in sys.modules, "
        "'websockets': 'websockets' in sys.modules"
        "}))"
    )
    cp = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    info = json.loads(cp.stdout.strip())
    assert info["service"] is False
    assert info["httpx"] is False
    assert info["websockets"] is False


# ---------------------------------------------------------------------------
# Issue #2: MCP missing vs incompatible errors, real server init, image return
# ---------------------------------------------------------------------------


def test_issue2_mcp_missing_vs_incompatible_error_codes(monkeypatch: pytest.MonkeyPatch) -> None:
    # Missing mcp package -> MCP_DEPENDENCY_MISSING
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None if name == "mcp" else object())
    with pytest.raises(OoneBrowserError) as missing_exc:
        create_mcp_server()
    assert missing_exc.value.code == ErrorCode.MCP_DEPENDENCY_MISSING

    # Installed mcp package with incompatible API -> MCP_DEPENDENCY_INCOMPATIBLE (with installed_version)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object() if name == "mcp" else None)
    import importlib as _imp

    real_import_module = _imp.import_module

    def _fail_mcp_server_modules(name: str, package: str | None = None) -> Any:
        if name in {"mcp.server.fastmcp", "mcp.server.mcpserver"}:
            raise ImportError(f"simulated incompatible mcp 2.x/3.x for {name}")
        return real_import_module(name, package=package)

    monkeypatch.setattr(_imp, "import_module", _fail_mcp_server_modules)
    with pytest.raises(OoneBrowserError) as incompat_exc:
        create_mcp_server()
    assert incompat_exc.value.code == ErrorCode.MCP_DEPENDENCY_INCOMPATIBLE
    assert "installed_version" in incompat_exc.value.details


async def test_issue2_mcp_real_server_instantiation_and_screenshot_returns_image_content(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    if importlib.util.find_spec("mcp") is None:
        pytest.skip("Optional [mcp] extra not installed in this environment")

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()

        server = create_mcp_server(svc)
        tools = await server.list_tools()
        registered_names = {t.name for t in tools}
        catalog_names = {t["name"] for t in get_tool_definitions()}
        assert catalog_names.issubset(registered_names)

        # Calling browser_screenshot returns both JSON metadata text AND ImageContent for vision models!
        result = await server.call_tool("browser_screenshot", {"clip": "0,0,200,150"})
        contents = result[0] if isinstance(result, tuple) else result
        assert any(getattr(item, "type", None) == "text" for item in contents)
        images = [item for item in contents if getattr(item, "type", None) == "image"]
        assert len(images) == 1
        assert images[0].mimeType == "image/png"
        decoded = base64.b64decode(images[0].data)
        assert decoded.startswith(b"\x89PNG\r\n\x1a\n")


# ---------------------------------------------------------------------------
# Issue #3: Daemon dispatch uncertainty never duplicates non-idempotent ops
# ---------------------------------------------------------------------------


async def test_issue3_daemon_uncertain_reply_suppresses_local_retry_and_deduplicates_request_id(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    # 1. Simulate a daemon that receives the RPC request line and then drops connection before replying.
    received_by_drop_server: list[dict[str, Any]] = []

    async def _drop_after_recv(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        line = await reader.readline()
        if line:
            received_by_drop_server.append(json.loads(line.decode("utf-8")))
        writer.close()
        await writer.wait_closed()

    drop_srv = await asyncio.start_server(_drop_after_recv, host="127.0.0.1", port=0)
    drop_port = int(drop_srv.sockets[0].getsockname()[1])
    try:
        isolated_paths.ensure_profile_dirs("default")
        isolated_paths.daemon_info_path("default").write_text(
            json.dumps(
                {
                    "profile": "default",
                    "pid": 99999,
                    "transport": "tcp",
                    "host": "127.0.0.1",
                    "port": drop_port,
                    "token": "drop-test-token",
                }
            ),
            encoding="utf-8",
        )
        # Non-idempotent `click` MUST NOT fall back to local execution!
        resp, code = await execute_cli_args(
            ["--data-dir", str(isolated_paths.root), "--fast", "click", "--x", "10", "--y", "20"]
        )
        assert resp.ok is False
        assert code == 10
        assert resp.error is not None
        assert resp.error.code == ErrorCode.DAEMON_UNAVAILABLE.value
        assert resp.error.details.get("request_dispatched") is True
        assert resp.error.details.get("retry_suppressed") is True
        assert len(received_by_drop_server) == 1
    finally:
        drop_srv.close()
        await drop_srv.wait_closed()
        isolated_paths.daemon_info_path("default").unlink(missing_ok=True)

    # 2. Request-ID deduplication in ProfileDaemonServer prevents double-click on same request_id.
    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            rng=fake_rng,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()
        server = ProfileDaemonServer(svc, profile="default", idle_timeout=60.0)
        await server.start()
        try:
            fake_browser.received_commands.clear()
            r1 = await daemon_rpc_call(
                isolated_paths,
                "default",
                "click",
                {"x": 120.0, "y": 140.0, "fast": True, "profile": "default"},
                request_id="idem-click-001",
            )
            r2 = await daemon_rpc_call(
                isolated_paths,
                "default",
                "click",
                {"x": 120.0, "y": 140.0, "fast": True, "profile": "default"},
                request_id="idem-click-001",
            )
            assert r1["ok"] is True and r2["ok"] is True
            mouse_presses = [
                c
                for c in fake_browser.received_commands
                if c["method"] == "Input.dispatchMouseEvent" and c["params"].get("type") == "mousePressed"
            ]
            assert len(mouse_presses) == 1
        finally:
            await server.stop()


# ---------------------------------------------------------------------------
# Issue #4: Strict recipe URL boundary matching + resume precondition gates
# ---------------------------------------------------------------------------


def test_issue4_recipe_url_matching_blocks_spoofed_domains_prefixes_and_malformed_urls() -> None:
    # Spoofed domain bypass MUST fail (both literal and wildcard).
    assert url_matches_pattern("https://example.com.evil.com/login", "https://example.com") is False
    assert url_matches_pattern("https://example.com.evil.com/login", "https://example.com/*") is False

    # Path prefix without segment boundary MUST fail.
    assert url_matches_pattern("https://example.com/administrator", "https://example.com/admin") is False
    assert url_matches_pattern("https://example.com/admin", "https://example.com/admin") is True
    assert url_matches_pattern("https://example.com/admin/", "https://example.com/admin") is True
    assert url_matches_pattern("https://example.com/admin/users", "https://example.com/admin") is True

    # Default port normalization works cleanly while different ports fail.
    assert url_matches_pattern("https://example.com:443/app", "https://example.com/app") is True
    assert url_matches_pattern("https://example.com:8443/app", "https://example.com/app") is False

    # Malformed URLs with unclosed IPv6 brackets or bad ports return False instead of raising ValueError.
    assert url_matches_pattern("https://[::1/bad", "https://example.com") is False
    assert url_matches_pattern("https://example.com/ok", "https://[::1/bad") is False
    assert url_matches_pattern("https://example.com:notaport/ok", "https://example.com") is False


async def test_issue4_recipe_resume_start_step_enforces_gates_unless_skip_gates_explicit(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            rng=fake_rng,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()
        await svc.recipe_save(
            {
                "name": "resume_gate_test",
                "start_url_pattern": "https://example.invalid/home",
                "precondition_anchors": [{"role": "textbox", "name": "项目名称"}],
                "steps": [
                    {"op": "type", "anchor": {"role": "textbox", "name": "项目名称"}, "text_template": "hi"},
                    {"op": "click", "anchor": {"role": "button", "name": "保存简历"}},
                ],
            }
        )

        # Navigate to a spoofed/unrelated site and try resuming at --start-step 1 -> MUST BE BLOCKED!
        fake_browser.set_tab_state(url="https://example.invalid.evil.com/home")
        fake_browser.received_commands.clear()
        blocked, code = await execute_cli_args(
            ["--fast", "recipe", "run", "resume_gate_test", "--start-step", "1"],
            service=svc,
        )
        assert blocked.ok is False and code == 13
        assert blocked.error is not None
        assert blocked.error.code == ErrorCode.RECIPE_PRECONDITION_MISMATCH.value
        assert blocked.error.details.get("reason") == "resume_url_mismatch"
        assert all(not c["method"].startswith("Input.") for c in fake_browser.received_commands)

        # Explicit --skip-gates bypasses entry gates and marks `gates_skipped: true` in output!
        skipped, skip_code = await execute_cli_args(
            ["--fast", "recipe", "run", "resume_gate_test", "--start-step", "1", "--skip-gates"],
            service=svc,
        )
        assert skipped.ok is True and skip_code == 0
        assert skipped.data is not None
        assert skipped.data["gates_skipped"] is True
        assert skipped.data["status"] == "completed"


# ---------------------------------------------------------------------------
# Issue #5: JS Dialog (alert/confirm) handling prevents 32s double-timeout
# ---------------------------------------------------------------------------


async def test_issue5_js_dialog_auto_dismiss_and_manual_fast_fail(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            rng=fake_rng,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            keep_warm_sessions=True,
            probe_ports=(9222,),
        )
        await svc.start()
        await svc.snapshot()

        # 1. Default policy (`dismiss`) automatically dismisses alert() in milliseconds and reports it!
        fake_browser.open_dialog_on_next_click = {
            "type": "alert",
            "message": "Contact admin@example.com for details",
            "url": "https://example.invalid/home",
        }
        r_dismiss, c_dismiss = await execute_cli_args(
            ["--fast", "click", "--ref", "@e1"],
            service=svc,
        )
        assert r_dismiss.ok is True and c_dismiss == 0
        assert len(fake_browser.handled_dialogs) == 1
        assert fake_browser.handled_dialogs[0]["accept"] is False
        assert len(r_dismiss.meta.dialogs_handled) == 1
        dlg_rec = r_dismiss.meta.dialogs_handled[0]
        assert dlg_rec["type"] == "alert"
        assert dlg_rec["policy_applied"] == "dismiss"
        assert "admin@example.com" not in dlg_rec["message"]
        assert "[REDACTED_EMAIL]" in dlg_rec["message"]

        # 2. `--dialog-policy manual` fast-fails with JS_DIALOG_OPEN instead of hanging 16.8s + 15.2s!
        fake_browser.handled_dialogs.clear()
        fake_browser.open_dialog_on_next_click = {
            "type": "confirm",
            "message": "Delete draft?",
            "url": "https://example.invalid/home",
        }
        r_manual, c_manual = await execute_cli_args(
            ["--fast", "--dialog-policy", "manual", "click", "--ref", "@e1"],
            service=svc,
        )
        assert r_manual.ok is False and c_manual == 13
        assert r_manual.error is not None
        assert r_manual.error.code == ErrorCode.JS_DIALOG_OPEN.value
        assert r_manual.error.details["dialog"]["type"] == "confirm"
        assert r_manual.error.details["dialog"]["message"] == "Delete draft?"
        assert fake_browser.handled_dialogs == []

        # Subsequent snapshot under `manual` ALSO fast-fails immediately instead of hanging 15.2s!
        r_snap_blocked, c_sb = await execute_cli_args(
            ["--dialog-policy", "manual", "snapshot"],
            service=svc,
        )
        assert r_snap_blocked.ok is False and c_sb == 13
        assert r_snap_blocked.error is not None
        assert r_snap_blocked.error.code == ErrorCode.JS_DIALOG_OPEN.value

        # Switching to `--dialog-policy accept` clears the open dialog and unblocks snapshot immediately!
        r_snap_ok, c_sok = await execute_cli_args(
            ["--dialog-policy", "accept", "snapshot"],
            service=svc,
        )
        assert r_snap_ok.ok is True and c_sok == 0
        assert len(fake_browser.handled_dialogs) == 1
        assert fake_browser.handled_dialogs[0]["accept"] is True


# ---------------------------------------------------------------------------
# Issue #6: No silent main-world fallback + PID identity check before kill
# ---------------------------------------------------------------------------


async def test_issue6_evaluate_isolated_never_silently_falls_back_by_default(
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    fake_clock: FakeClock,
) -> None:
    fake_browser.fail_isolated_world = True
    async with cdp_hub.make_http_client() as client:
        async with RawCdpSession(
            fake_browser.http_url,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            clock=fake_clock,
        ) as session:
            await session.ensure_single_tab()
            fake_browser.received_commands.clear()

            # Default allow_main_world_fallback=False returns None with ZERO main-world Runtime.evaluate!
            val = await session.evaluate_isolated("document.visibilityState")
            assert val is None
            assert session.consume_main_world_fallback_flag() is False
            assert not any(c["method"] == "Runtime.evaluate" for c in fake_browser.received_commands)

            # Explicit allow_main_world_fallback=True works AND marks main_world_fallback flag!
            val_fb = await session.evaluate_isolated(
                "document.visibilityState",
                allow_main_world_fallback=True,
            )
            assert val_fb == "visible"
            assert session.consume_main_world_fallback_flag() is True


async def test_issue6_stop_and_overlay_stop_verify_pid_identity_before_killing(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile_dir = isolated_paths.chrome_profile_dir("default")
    profile_dir.mkdir(parents=True, exist_ok=True)

    # 1. Unit verification of browser profile & overlay PID matchers.
    assert (
        verify_pid_matches_browser_profile(
            50001,
            profile_dir=profile_dir,
            identity_fn=lambda _p: ("notepad.exe", "C:\\Windows\\System32\\notepad.exe"),
        )
        is False
    )
    assert (
        verify_pid_matches_browser_profile(
            50002,
            profile_dir=profile_dir,
            identity_fn=lambda _p: (
                "chrome.exe",
                f'"C:\\Chrome\\chrome.exe" --remote-debugging-port=9335 --user-data-dir="{profile_dir}"',
            ),
        )
        is True
    )
    assert (
        verify_pid_matches_overlay(
            60001,
            "default",
            identity_fn=lambda _p: ("code.exe", "/usr/bin/code --new-window"),
        )
        is False
    )
    assert (
        verify_pid_matches_overlay(
            60002,
            "default",
            identity_fn=lambda _p: (
                "python.exe",
                "python -m oone_browser.overlay.windows_overlay --profile default --token abc",
            ),
        )
        is True
    )

    # 2. ChromeWindowHost.shutdown refuses to kill a reused unrelated PID while still killing verified Chrome PID.
    killed: list[tuple[int, bool]] = []
    monkeypatch.setattr(window_host_mod, "_is_pid_alive", lambda pid: pid in {50001, 50002})
    monkeypatch.setattr(window_host_mod, "_signal_pid_sync", lambda pid, force=False: killed.append((pid, force)))

    def _fake_ident(pid: int) -> tuple[str, str] | None:
        if pid == 50001:
            return ("notepad.exe", "C:\\Windows\\System32\\notepad.exe")
        if pid == 50002:
            return (
                "chrome.exe",
                f'"C:\\Chrome\\chrome.exe" --remote-debugging-port=9335 --user-data-dir="{profile_dir}"',
            )
        return None

    host = ChromeWindowHost(
        cdp_http="http://127.0.0.1:9335",
        profile_dir=profile_dir,
        initial_owned_pids=[50001, 50002],
        launched_by_host=True,
        pid_identity_fn=_fake_ident,
        clock=fake_clock,
    )
    res = await host.shutdown(force=True, grace_seconds=0.0)
    assert res["closed"] is True
    assert res["terminated_pids"] == [50002]
    assert res["skipped_unverified_pids"] == [50001]
    assert all(pid != 50001 for pid, _f in killed)
    assert any(pid == 50002 for pid, _f in killed)

    # 3. stop_overlay_udp refuses to os.kill a reused unrelated PID even when UDP stop does not exit.
    import oone_browser.overlay.protocol as ov_proto

    os_kill_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(ov_proto, "ping_overlay_udp", lambda *_a, **_kw: {"running": True})
    monkeypatch.setattr(ov_proto, "send_overlay_udp", lambda *_a, **_kw: True)
    monkeypatch.setattr("os.kill", lambda pid, sig: os_kill_calls.append((pid, int(sig))))

    write_overlay_info(
        isolated_paths,
        "default",
        {"profile": "default", "pid": 60001, "udp_port": 59999, "token": "tok-reused"},
    )
    ov_stop = stop_overlay_udp(
        isolated_paths,
        "default",
        wait_seconds=0.05,
        pid_identity_fn=lambda _p: ("code.exe", "/usr/bin/code"),
    )
    assert ov_stop.get("skipped_unverified_pid") == 60001
    assert ov_stop.get("forced") is False
    assert os_kill_calls == []
