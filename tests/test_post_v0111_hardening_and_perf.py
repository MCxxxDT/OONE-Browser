"""Regression tests for post-v0.11.1 security, correctness, performance (Issue #41), and MCP hardening."""

from __future__ import annotations

import ast
import asyncio
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from oone_browser.core.cdp_http import assert_loopback_cdp_url
from oone_browser.core.cdp_pipe import build_chrome_pipe_launch_args
from oone_browser.core.human_input import HumanInput
from oone_browser.core.process_identity import _inspect_pid_posix, verify_pid_matches_browser_profile
from oone_browser.core.redaction import compact_url_for_display, redact_mapping, redact_text, redact_url
from oone_browser.core.transport import RawCdpSession
from oone_browser.core.window_host import build_chrome_launch_args, validate_chrome_start_url
from oone_browser.daemon import ProfileDaemonServer
from oone_browser.errors import BrowserConnectionError, ControlBlockedError, ErrorCode, InvalidArgsError
from oone_browser.file_transfer import _finalize_cdp_download
from oone_browser.mcp_server import create_mcp_server, get_tool_definitions
from oone_browser.models import SnapshotPayload
from oone_browser.page_meta import _is_nav_tier_satisfied, build_url_fingerprint
from oone_browser.paths import BrowserPaths
from oone_browser.recipe_executor import execute_recipe_on_session
from oone_browser.recipes import RecipeAnchor, RecipeDefinition, RecipeStep, url_matches_pattern
from oone_browser.service import BrowserService
from oone_browser.session_manager import _normalize_cdp_http
from oone_browser.state_store import ProfileStateStore


async def test_issue41_unmocked_main_frame_id_cache_and_focus_probe_rtts(
    isolated_paths: BrowserPaths,
    fake_clock,
    cdp_hub,
    fake_browser,
) -> None:
    """Unmocked RawCdpSession must cache main_frame_id, coalesce type focus, and preserve caches across status."""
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
            assert (await svc.snapshot()).ok is True

            # Warm caches are now populated on the shared session.
            fake_browser.received_commands.clear()
            for _ in range(3):
                assert (await svc.read()).ok is True
            methods = [c["method"] for c in fake_browser.received_commands]
            assert methods.count("Page.getFrameTree") == 0
            assert methods.count("Page.createIsolatedWorld") == 0

            # `status` on the active tab must NOT re-attach or destroy warm Page.enable / isolated-world caches.
            fake_browser.received_commands.clear()
            assert (await svc.status()).ok is True
            assert (await svc.read()).ok is True
            status_and_read = [c["method"] for c in fake_browser.received_commands]
            assert "Target.attachToTarget" not in status_and_read
            assert "Page.enable" not in status_and_read
            assert "Page.getFrameTree" not in status_and_read

            # `type --ref` must coalesce click + type into ONE focus-emulation scope and 0 Page.getFrameTree RTTs.
            fake_browser.received_commands.clear()
            type_resp = await svc.type_text(text="hi", ref="@e1", pace="none", fast=True)
            assert type_resp.ok is True
            type_methods = [c["method"] for c in fake_browser.received_commands]
            assert type_methods.count("Page.getFrameTree") == 0
            emu_toggles = [
                bool(c["params"].get("enabled"))
                for c in fake_browser.received_commands
                if c["method"] == "Emulation.setFocusEmulationEnabled"
            ]
            assert len(emu_toggles) <= 2
            if emu_toggles:
                assert emu_toggles == [True, False]
        finally:
            await svc.close()


async def test_frame_navigated_event_invalidates_isolated_world_and_updates_main_frame_id(
    cdp_hub,
    fake_browser,
    fake_clock,
) -> None:
    async with cdp_hub.make_http_client() as client:
        async with RawCdpSession(
            fake_browser.http_url,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            clock=fake_clock,
        ) as session:
            await session.ensure_single_tab()
            assert await session.evaluate_isolated("document.title") is not None
            assert session._main_frame_id is not None
            assert len(session._isolated_world_ids) == 1

            session._dispatch_cdp_event(
                {
                    "method": "Page.frameNavigated",
                    "sessionId": session.sid,
                    "params": {"frame": {"id": "frame-after-nav", "url": "https://example.com/next"}},
                }
            )
            assert session._isolated_world_ids == {}
            assert session._main_frame_id == "frame-after-nav"

            # Nested HumanInput.ensure_input_focus shares a single focus scope without re-probing.
            fake_browser.received_commands.clear()
            hi = HumanInput(session, fast_mode=True, clock=fake_clock)
            async with hi.ensure_input_focus():
                async with hi.ensure_input_focus():
                    pass
            emu = [
                bool(c["params"].get("enabled"))
                for c in fake_browser.received_commands
                if c["method"] == "Emulation.setFocusEmulationEnabled"
            ]
            assert emu == [True, False]


async def test_concurrent_warm_status_and_click_serialized(
    isolated_paths: BrowserPaths,
    fake_clock,
    cdp_hub,
    fake_browser,
) -> None:
    ws_opens = 0
    orig_ws_factory = cdp_hub.ws_factory

    async def _counting_ws(ws_url: str, timeout: float):
        nonlocal ws_opens
        ws_opens += 1
        return await orig_ws_factory(ws_url, timeout)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=_counting_ws,
            http_client=client,
            probe_ports=(9222,),
            keep_warm_sessions=True,
        )
        try:
            assert (await svc.start()).ok is True
            assert (await svc.snapshot()).ok is True
            res_click, res_status, res_tabs = await asyncio.gather(
                svc.click(ref="@e1", pace="none", fast=True),
                svc.status(),
                svc.tabs(),
            )
            assert res_click.ok is True
            assert res_status.ok is True
            assert res_tabs.ok is True
            assert ws_opens == 1
        finally:
            await svc.close()


async def test_warm_watch_allows_concurrent_status_read_and_callbacks(
    isolated_paths: BrowserPaths,
    fake_clock,
    cdp_hub,
    fake_browser,
) -> None:
    """Holding watch() inside attached_session() must NOT deadlock concurrent status/read/callbacks."""
    ws_opens = 0
    orig_ws_factory = cdp_hub.ws_factory

    async def _counting_ws(ws_url: str, timeout: float):
        nonlocal ws_opens
        ws_opens += 1
        return await orig_ws_factory(ws_url, timeout)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=_counting_ws,
            http_client=client,
            probe_ports=(9222,),
            keep_warm_sessions=True,
        )
        try:
            assert (await svc.start()).ok is True
            callback_checks: list[bool] = []

            async def _on_event(_ev: Any) -> None:
                # Watch callbacks run while watch() is still inside attached_session().
                cb_status = await svc.status()
                cb_read = await svc.read()
                callback_checks.append(cb_status.ok and cb_read.ok)

            watch_task = asyncio.create_task(
                svc.watch(
                    modes=("title", "dom_digest"),
                    poll_interval_seconds=0.05,
                    debounce_seconds=0.02,
                    min_interval_seconds=0.0,
                    quiet_tail_seconds=0.0,
                    suppress_during_callback=False,
                    once=True,
                    on_event=_on_event,
                )
            )
            await asyncio.sleep(0.06)

            # Concurrently run status (browser_session), read (attached_session), and a direct attached_session mutation.
            st_resp, rd_resp = await asyncio.wait_for(
                asyncio.gather(svc.status(), svc.read()),
                timeout=3.0,
            )
            assert st_resp.ok is True
            assert rd_resp.ok is True

            async with svc._sessions.attached_session(profile="default") as (_store, _state, _host, sess, _own):
                assert sess.is_connected is True
                fake_browser.set_tab_state(
                    title="Updated During Watch",
                    digest="9999888877776666",
                    text_len=888,
                )

            watch_resp = await asyncio.wait_for(watch_task, timeout=3.0)
            assert watch_resp.ok is True
            assert watch_resp.data["events_emitted"] == 1
            assert callback_checks == [True]
            assert ws_opens == 1

            # Stale expected_session invalidation must not evict a newer healthy warm session.
            current_entry = svc._sessions._warm_sessions["default"]
            stale_session = RawCdpSession("http://127.0.0.1:9222")
            await svc._sessions.invalidate_warm_session("default", expected_session=stale_session)
            assert svc._sessions._warm_sessions.get("default") is current_entry
        finally:
            await svc.close()


def test_state_store_lightweight_control_and_state_queries(tmp_path: Path, fake_clock) -> None:
    db_path = tmp_path / "profile" / "state.db"
    store = ProfileStateStore(db_path, profile="default", clock=fake_clock)
    store.initialize()
    if os.name != "nt":
        assert (db_path.stat().st_mode & 0o777) == 0o600

    # Save a sizable snapshot blob and verify load_state() / get_control_status() avoid SELECT *.
    big_snap = SnapshotPayload(
        snapshot_id="snap_big",
        target_id="tab-1",
        url="https://example.com",
        title="Big Page",
        text="x" * 120_000,
    )
    store.save_snapshot(big_snap)
    store.set_control_status("paused", reason="user_takeover")
    assert "last_snapshot_json" not in store._STATE_SELECT_SQL
    assert "snapshot_history_json" not in store._STATE_SELECT_SQL

    decision = store.get_control_status()
    assert decision.status == "paused"
    assert decision.reason == "user_takeover"
    assert store.load_state().control_status == "paused"
    assert store.load_snapshot() is not None


def test_download_path_traversal_blocked(tmp_path: Path) -> None:
    downloads_dir = tmp_path / "downloads"
    downloads_dir.mkdir(parents=True, exist_ok=True)
    guid_file = downloads_dir / "guid-1234"

    for malicious in ("../escape.txt", "../../etc/passwd", r"..\..\evil.exe", "/tmp/abs.bin"):
        guid_file.write_bytes(b"payload")
        res = _finalize_cdp_download(
            downloads_dir,
            "guid-1234",
            {"suggested_filename": malicious, "url": "https://example.com/dl"},
            {"state": "completed", "totalBytes": 7},
        )
        assert res["completed"] is True
        dest = Path(str(res["path"]))
        assert dest.resolve().parent == downloads_dir.resolve()
        assert not (tmp_path / "escape.txt").exists()


def test_chrome_start_url_flag_injection_blocked(tmp_path: Path) -> None:
    for bad in (
        "--remote-debugging-address=0.0.0.0",
        "-incognito",
        "javascript:alert(1)",
        "https://example.com\n--disable-web-security",
    ):
        with pytest.raises(InvalidArgsError):
            validate_chrome_start_url(bad)

    args = build_chrome_launch_args(
        chrome_exe="chrome",
        cdp_port=9335,
        profile_dir=tmp_path / "prof",
        start_url="https://example.com/ok",
    )
    assert "--" in args
    dash_idx = args.index("--")
    assert args[dash_idx + 1] == "https://example.com/ok"

    pipe_args = build_chrome_pipe_launch_args(
        chrome_exe="chrome",
        profile_dir=tmp_path / "prof",
        start_url="https://example.com/pipe",
    )
    assert pipe_args[pipe_args.index("--") + 1] == "https://example.com/pipe"


async def test_daemon_rejects_cross_profile_rpc(isolated_paths: BrowserPaths) -> None:
    daemon = ProfileDaemonServer(isolated_paths, profile="alpha")
    reply = await daemon._dispatch_service_rpc(
        "status",
        {"profile": "beta"},
        "req-cross-1",
    )
    assert reply["ok"] is False
    assert reply["error"]["code"] in {ErrorCode.INVALID_ARGS.value, ErrorCode.EXECUTION_ABORTED.value}
    assert "alpha" in reply["error"]["message"]


async def test_remote_cdp_http_and_ws_rejected_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OONE_BROWSER_ALLOW_REMOTE_CDP", raising=False)
    with pytest.raises(BrowserConnectionError):
        _normalize_cdp_http("http://169.254.169.254:9222", None)
    with pytest.raises(BrowserConnectionError):
        assert_loopback_cdp_url("ws://10.0.0.5:9222/devtools/browser/abc")

    sess = RawCdpSession("http://127.0.0.1:9222")
    with pytest.raises(BrowserConnectionError):
        await sess.connect(ws_url="ws://10.0.0.5:9222/devtools/browser/abc")

    # Loopback IPv4, localhost, IPv6, and pipe:// remain allowed.
    assert_loopback_cdp_url("http://127.0.0.1:9222")
    assert_loopback_cdp_url("http://localhost:9222")
    assert_loopback_cdp_url("http://[::1]:9222")
    assert_loopback_cdp_url("pipe://stdio", allow_pipe=True)


def test_redaction_neutral_tokens_and_spa_hash_secrets() -> None:
    # Vendor-specific query key names must not exist in core/redaction.py.
    redaction_src = (
        Path(__file__).resolve().parents[1] / "src" / "oone_browser" / "core" / "redaction.py"
    ).read_text(encoding="utf-8")
    assert "x5secdata" not in redaction_src
    assert "_lgt_" not in redaction_src

    # Generic opaque blob redaction still protects long signed tokens in URLs.
    blob = "A" * 72
    assert "opaque=[REDACTED]" in compact_url_for_display(f"https://example.com/p?opaque={blob}&page=2")

    # SPA hash-route query secrets and uppercase scheme credentials must be redacted.
    spa = redact_url("https://app.example.com/#/callback?access_token=secret123&code=oauth999&tab=home")
    assert "secret123" not in spa
    assert "oauth999" not in spa
    assert "tab=home" in spa

    upper_creds = redact_mapping({"target_url": "HTTPS://alice:hunter2@example.com/home?jwt=abc"})
    assert "hunter2" not in str(upper_creds)
    assert "abc" not in str(upper_creds)

    # GitHub PAT, AWS key, and JWT redaction in free text.
    fake_gh = "ghp_" + ("a" * 36)
    fake_aws = "AKIA" + ("1" * 16)
    fake_jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signaturepart123456"
    cleaned = redact_text(f"gh={fake_gh} aws={fake_aws} jwt={fake_jwt}")
    assert fake_gh not in cleaned
    assert fake_aws not in cleaned
    assert fake_jwt not in cleaned


async def test_cli_mcp_uses_warm_service_and_closes_on_exit(isolated_paths: BrowserPaths) -> None:
    from oone_browser.cli import execute_cli_args

    seen: dict[str, Any] = {}

    async def _fake_run(svc: Any, *, toolsets: str = "all", compact: bool = False) -> None:
        seen["keep_warm"] = svc._sessions._keep_warm_sessions
        seen["toolsets"] = toolsets
        seen["compact"] = compact
        svc._closed_marker = False
        orig_close = svc.close

        async def _wrapped_close() -> None:
            svc._closed_marker = True
            await orig_close()

        svc.close = _wrapped_close
        seen["svc"] = svc

    with patch("oone_browser.mcp_server.run_mcp_stdio_async", side_effect=_fake_run):
        resp, code = await execute_cli_args(
            ["--data-dir", str(isolated_paths.root), "mcp", "--transport", "stdio", "--toolsets", "core"]
        )
    assert code == 0
    assert resp.ok is True
    assert seen["keep_warm"] is True
    assert seen["toolsets"] == "core"
    assert seen["compact"] is False
    assert seen["svc"]._closed_marker is True

    with patch("oone_browser.mcp_server.run_mcp_stdio_async", side_effect=_fake_run):
        resp_c, code_c = await execute_cli_args(
            ["--data-dir", str(isolated_paths.root), "mcp", "-c", "--transport", "stdio", "--toolsets", "all"]
        )
    assert code_c == 0 and resp_c.ok is True
    assert seen["toolsets"] == "all" and seen["compact"] is True


async def test_mcp_toolsets_core_reduces_schema_and_populates_param_descriptions(
    isolated_paths: BrowserPaths,
    fake_clock,
    cdp_hub,
) -> None:
    pytest.importorskip("mcp")
    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        full_server = create_mcp_server(svc, toolsets="all")
        core_server = create_mcp_server(svc, toolsets="core")
        full_tools = await full_server.list_tools()
        core_tools = await core_server.list_tools()

    assert len(full_tools) == 40
    assert len(core_tools) == 22
    assert len(get_tool_definitions("core")) == 22

    full_bytes = len(json.dumps([t.model_dump() for t in full_tools], ensure_ascii=False).encode("utf-8"))
    core_bytes = len(json.dumps([t.model_dump() for t in core_tools], ensure_ascii=False).encode("utf-8"))
    assert core_bytes < full_bytes * 0.65

    # Verify parameter descriptions are populated and key parity params exist.
    by_name = {t.name: t for t in full_tools}
    core_names = {t.name for t in core_tools}
    assert {"browser_drag", "browser_show", "browser_pause", "browser_resume", "browser_await_resume"} <= core_names
    click_props = by_name["browser_click"].inputSchema["properties"]
    assert click_props["ref"].get("description")
    assert click_props["hold_ms"].get("description")
    assert click_props["dialog_policy"].get("description")
    drag_props = by_name["browser_drag"].inputSchema["properties"]
    assert drag_props["dx"].get("description")
    assert drag_props["to_ref"].get("description")
    assert "on_pause" in by_name["browser_read"].inputSchema["properties"]
    assert "dialog_policy" in by_name["browser_read"].inputSchema["properties"]
    assert "overlay" in by_name["browser_start"].inputSchema["properties"]
    assert "wait_timeout" in by_name["browser_start"].inputSchema["properties"]
    assert "irreversible" in by_name["browser_recipe_patch_step"].inputSchema["properties"]
    assert "document_coords" in by_name["browser_screenshot"].inputSchema["properties"]

    with pytest.raises(InvalidArgsError):
        get_tool_definitions("nonexistent_group")


async def test_recipe_url_pattern_query_and_pause_during_anchor_resolution(
    isolated_paths: BrowserPaths,
    fake_clock,
    cdp_hub,
    fake_browser,
) -> None:
    from oone_browser.actions import ActionExecutor

    assert url_matches_pattern("https://example.com/list?page=2&sort=asc", "https://example.com/list?page=2") is True
    assert url_matches_pattern("https://example.com/list?page=3", "https://example.com/list?page=2") is False
    assert build_url_fingerprint("https://example.com/list?page=1") != build_url_fingerprint("https://example.com/list?page=2")

    recipe = RecipeDefinition(
        name="pause_mid_anchor",
        start_url_pattern="https://example.invalid/*",
        steps=[
            RecipeStep(op="wait", label="step0", seconds=0.0),
            RecipeStep(
                op="click",
                label="step1",
                anchor=RecipeAnchor(role="button", name="Submit"),
                wait_for_anchor_seconds=0.5,
            ),
        ],
    )
    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        assert (await svc.start()).ok is True
        async with svc._sessions.attached_session(profile="default") as (store, _st, host, session, _own):
            executor = ActionExecutor(clock=fake_clock)

            async def _pause_on_step1_anchor(*_args: Any, **_kwargs: Any) -> Any:
                raise ControlBlockedError("user_takeover", code=ErrorCode.EXECUTION_PAUSED, details={})

            with patch("oone_browser.recipe_executor._resolve_step_anchor", side_effect=_pause_on_step1_anchor):
                with pytest.raises(ControlBlockedError) as exc_info:
                    await execute_recipe_on_session(
                        session,
                        store,
                        host,
                        executor,
                        recipe,
                        profile="default",
                        variables={},
                        confirmation_policy="allow_all",
                        fast=True,
                    )

    details = exc_info.value.details
    assert details["interrupted_step_index"] == 1
    assert len(details["partial_results"]) == 1
    assert details["completed_steps"] == 1


def test_navigate_complete_rejects_empty_ready_state() -> None:
    empty_ev = {"has_rendered_content": False, "body_text_len": 0, "interactive_count": 0, "title_present": False}
    rendered_ev = {"has_rendered_content": True, "body_text_len": 50, "interactive_count": 2, "title_present": True}
    assert _is_nav_tier_satisfied("complete", ready_state="", evidence=empty_ev, since_commit=2.0) is False
    assert _is_nav_tier_satisfied("complete", ready_state="", evidence=rendered_ev, since_commit=2.0) is False
    assert _is_nav_tier_satisfied("complete", ready_state="complete", evidence=empty_ev, since_commit=0.0) is True
    assert _is_nav_tier_satisfied("auto", ready_state="", evidence=empty_ev, since_commit=2.0) is False
    assert _is_nav_tier_satisfied("auto", ready_state="", evidence=rendered_ev, since_commit=1.6) is True


def test_macos_process_identity_handles_spaces_in_app_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prof = tmp_path / "oone_prof"
    prof.mkdir()

    def _fake_check_output(argv: list[str], **_kwargs: Any) -> str:
        if "comm=" in argv:
            return "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome\n"
        return f"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --user-data-dir={prof}\n"

    monkeypatch.setattr("oone_browser.core.process_identity.subprocess.check_output", _fake_check_output)
    ident = _inspect_pid_posix(9999999)
    assert ident is not None
    name, cmd = ident
    assert name == "google chrome"
    assert f"--user-data-dir={prof}" in cmd
    assert verify_pid_matches_browser_profile(9999999, profile_dir=prof, identity_fn=lambda _p: ident) is True


def test_macos_swift_source_defines_on_lease_and_aborted_shutdown() -> None:
    swift_src = (
        Path(__file__).resolve().parents[1] / "src" / "oone_browser" / "overlay" / "macos_overlay.swift"
    ).read_text(encoding="utf-8")
    assert "func onLease(" in swift_src
    assert 'if controlStatus == "paused"' in swift_src
    assert 'if st == "aborted"' in swift_src


def test_architecture_audit_checks_cdp_http_without_blanket_skip() -> None:
    import importlib.util

    script_path = Path(__file__).resolve().parents[1] / "scripts" / "check_architecture.py"
    spec = importlib.util.spec_from_file_location("check_architecture_mod", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Denylist definition itself is allowed; an actual call in core/cdp_http.py MUST be flagged!
    synthetic = ast.parse(
        'FORBIDDEN_CDP_METHODS = frozenset({"Runtime.enable"})\n'
        'async def bad(s):\n'
        '    await s.send("Runtime.enable")\n'
    )
    hits = mod._find_forbidden_cdp_calls(synthetic, "core/cdp_http.py")
    assert len(hits) == 1
    assert "Runtime.enable" in hits[0]
