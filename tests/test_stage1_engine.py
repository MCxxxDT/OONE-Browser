"""Comprehensive offline tests for Stage 1 upgrades:
- Isolated-world anti-bot hygiene & launch flags
- Windows / macOS (first-class) / Linux platform adapters
- Profile-level single-instance guard & anti-non-click URL new-tab block
- Pure read-only status/tabs with tab & window counts
- Compact zero-Runtime.enable AX snapshot + @eN ref actions & new-tab detection
- Single-process multi-step batch execution
- Seamless pause-and-wait-for-resume (zero-token hang without aborting conversation)
- Cross-platform persistent ProfileDaemonServer RPC + auth
- Forward SQLite schema migration from Phase 1 state.db
"""

from __future__ import annotations

import asyncio
from contextlib import closing
import json
from pathlib import Path
import random
import sqlite3
from typing import Any

import pytest

from oone_browser.cli import execute_cli_args
from oone_browser.core.clock import FakeClock
from oone_browser.core.pacing import compute_soft_enforced_rest
import oone_browser.core.window_host as window_host_mod
from oone_browser.core.window_host import ChromeWindowHost, build_chrome_launch_args
from oone_browser.daemon import ProfileDaemonServer, daemon_rpc_call, ping_daemon, stop_daemon
from oone_browser.errors import ErrorCode
from oone_browser.paths import BrowserPaths
from oone_browser.platform import (
    LinuxPlatformAdapter,
    MacOSPlatformAdapter,
    ProfileProcessInfo,
    WindowsPlatformAdapter,
    get_platform_adapter,
)
from oone_browser.service import BrowserService
from oone_browser.state_store import ProfileStateStore

from fake_cdp import FakeCdpBrowser, FakeCdpHub


def test_patchright_anti_bot_launch_flags_and_platform_adapters(tmp_path: Path) -> None:
    pdir = tmp_path / "OONE Space Profile" / "chrome-profile"
    args = build_chrome_launch_args("chrome", cdp_port=9335, profile_dir=pdir)
    assert "--hide-crash-restore-bubble" in args
    assert "--enable-automation" not in args
    # Avoid Chrome 130+ unsupported-flag infobar; vanilla Chrome without --enable-automation already has webdriver=false.
    assert "--disable-blink-features=AutomationControlled" not in args

    # Factory routing across all three target OS families.
    assert get_platform_adapter("win32").os_name == "windows"
    assert get_platform_adapter("win32").default_daemon_transport() == "tcp"
    assert get_platform_adapter("darwin").os_name == "macos"
    assert get_platform_adapter("darwin").default_daemon_transport() == "uds"
    assert get_platform_adapter("linux").os_name == "linux"
    assert get_platform_adapter("linux").default_daemon_transport() == "uds"

    # Windows profile process matching (case-insensitive, ignores --type= child helpers).
    win = WindowsPlatformAdapter(
        process_list_fn=lambda: [
            {
                "ProcessId": 1001,
                "CommandLine": f'"C:\\Chrome\\chrome.exe" --remote-debugging-port=9335 --user-data-dir="{pdir}"',
            },
            {
                "ProcessId": 1002,
                "CommandLine": f'"C:\\Chrome\\chrome.exe" --type=renderer --user-data-dir="{pdir}"',
            },
        ]
    )
    win_procs = win.find_profile_browser_processes(pdir)
    assert len(win_procs) == 1
    assert win_procs[0].pid == 1001
    assert win_procs[0].cdp_port == 9335

    # macOS first-class adapter: ps scan + osascript visibility/count/bring_to_front.
    def _fake_mac_cmd(argv: list[str]) -> tuple[int, str]:
        if argv[0] == "ps":
            return (
                0,
                f" 2042 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --remote-debugging-port=9338 --user-data-dir={pdir}\n"
                f" 2043 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome Helper --type=gpu-process --user-data-dir={pdir}\n",
            )
        if argv[0] == "osascript" and "frontmost of p to true" in argv[2]:
            return 0, "ok"
        if argv[0] == "osascript" and "visible of p to true" in argv[2]:
            return 0, "ok"
        if argv[0] == "osascript":
            return 0, "visible_foreground|2"
        return 1, ""

    mac = MacOSPlatformAdapter(listening_pids_fn=lambda _p: {2042}, run_cmd_fn=_fake_mac_cmd)
    mac_procs = mac.find_profile_browser_processes(pdir)
    assert len(mac_procs) == 1
    assert mac_procs[0].pid == 2042
    assert mac_procs[0].cdp_port == 9338
    assert mac.query_window_visibility(9338) == "visible_foreground"
    assert mac.count_visible_browser_windows(9338) == 2
    assert mac.bring_to_front(9338) == (True, [2042])
    assert mac.unminimize_no_activate(9338) is True

    # Linux adapter: /proc scan matching.
    linux = LinuxPlatformAdapter(
        proc_scan_fn=lambda: [
            (3099, f"/usr/bin/google-chrome --remote-debugging-port=9340 --user-data-dir={pdir}"),
            (3100, f"/usr/bin/google-chrome --type=utility --user-data-dir={pdir}"),
        ]
    )
    linux_procs = linux.find_profile_browser_processes(pdir)
    assert len(linux_procs) == 1
    assert linux_procs[0].pid == 3099
    assert linux_procs[0].cdp_port == 9340


async def test_isolated_world_prevents_main_world_runtime_eval_and_pure_readonly_status(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()
        fake_browser.received_commands.clear()

        st = await svc.status()
        assert st.ok is True
        assert st.data is not None
        assert st.data["page_tab_count"] == 1
        assert st.data["window_count"] == 1
        assert st.meta.page_tab_count == 1
        assert st.meta.window_count == 1

        # Verify ZERO Runtime.enable and ZERO main-world Runtime.evaluate (every eval carries contextId).
        methods = [c["method"] for c in fake_browser.received_commands]
        assert "Runtime.enable" not in methods
        assert "Page.createIsolatedWorld" in methods
        evals = [c for c in fake_browser.received_commands if c["method"] == "Runtime.evaluate"]
        assert evals and all(isinstance(e["params"].get("contextId"), int) for e in evals)

        # Pure read-only guarantee: even if all targets vanish, status/tabs MUST NOT call Target.createTarget.
        fake_browser.targets.clear()
        fake_browser.received_commands.clear()
        st_empty = await svc.status()
        tabs_empty = await svc.tabs()
        assert st_empty.ok is True and st_empty.data is not None and st_empty.data["page_tab_count"] == 0
        assert tabs_empty.ok is True and tabs_empty.data is not None and tabs_empty.data["page_tab_count"] == 0
        assert all(c["method"] != "Target.createTarget" for c in fake_browser.received_commands)


async def test_profile_single_instance_reuses_live_profile_and_blocks_conflicting_port(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    tmp_path: Path,
) -> None:
    # Existing managed Chrome already runs on port 9335 owning default/chrome-profile,
    # while state.db is completely empty (simulating stale/cleared state or port retry).
    live_browser = cdp_hub.register(FakeCdpBrowser(port=9335, initial_url="https://example.invalid/work"))
    spawned_count = 0

    def _forbid_spawn(_cmd: list[str]) -> tuple[int, None]:
        nonlocal spawned_count
        spawned_count += 1
        return 9999, None

    fake_exe = tmp_path / "chrome.exe"
    fake_exe.write_text("", encoding="utf-8")

    def _host_factory(**kwargs: Any) -> ChromeWindowHost:
        return ChromeWindowHost(
            cdp_http=kwargs["cdp_http"],
            profile_dir=kwargs["profile_dir"],
            initial_owned_pids=kwargs.get("initial_owned_pids", ()),
            launched_by_host=kwargs.get("launched_by_host", False),
            find_browser_fn=lambda: ("Fake Chrome", fake_exe),
            listening_pids_fn=lambda p: {7777} if p == 9335 else set(),
            spawn_fn=_forbid_spawn,
            http_client=kwargs["http_client"],
            clock=kwargs["clock"],
        )

    profile_dir = isolated_paths.chrome_profile_dir("default")
    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            window_host_factory=_host_factory,
            listening_pids_fn=lambda p: {7777} if p == 9335 else set(),
            profile_processes_fn=lambda _d: [
                ProfileProcessInfo(pid=7777, cdp_port=9335, user_data_dir=str(profile_dir))
            ],
            probe_ports=(9222,),
        )

        # 1. Explicit conflicting port 9399 MUST fail closed with PORT_CONFLICT (zero duplicate Chrome spawn!).
        conflict = await svc.start(managed_only=True, port=9399)
        assert conflict.ok is False
        assert conflict.error is not None
        assert conflict.error.code == ErrorCode.PORT_CONFLICT.value
        assert spawned_count == 0

        # 2. Normal `start --managed` discovers live PID 7777 on 9335 and reuses it cleanly.
        reused = await svc.start(managed_only=True)
        assert reused.ok is True
        assert reused.data is not None
        assert reused.data["cdp_port"] == 9335
        assert reused.data["reused_existing"] is True
        assert reused.data["launched_new"] is False
        assert spawned_count == 0
        assert len(live_browser.targets) == 1


async def test_anti_non_click_url_new_tab_guard_blocks_by_default(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()

        # Default navigate --new-tab is blocked with NEW_TAB_BLOCKED (exit code 13).
        blocked_nav, code_nav = await execute_cli_args(
            ["navigate", "https://example.invalid/deep-page", "--new-tab"],
            service=svc,
        )
        assert blocked_nav.ok is False
        assert code_nav == 13
        assert blocked_nav.error is not None
        assert blocked_nav.error.code == ErrorCode.NEW_TAB_BLOCKED.value
        assert len(fake_browser.targets) == 1

        # Default start --new-tab --url is also blocked when active page exists.
        blocked_start, code_start = await execute_cli_args(
            ["start", "--new-tab", "--url", "https://example.invalid/other"],
            service=svc,
        )
        assert blocked_start.ok is False and code_start == 13
        assert len(fake_browser.targets) == 1

        # Explicit opt-in --allow-url-new-tab succeeds cleanly.
        allowed, code_ok = await execute_cli_args(
            ["navigate", "https://example.invalid/deep-page", "--new-tab", "--allow-url-new-tab"],
            service=svc,
        )
        assert allowed.ok is True and code_ok == 0
        assert len(fake_browser.targets) == 2


async def test_ax_snapshot_ref_actions_new_tab_detection_and_zero_jitter_warning(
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

        # 1. Capture compact AX snapshot (filters offscreen node 104, redacts email in node 103,
        #    and omits redundant `elements` JSON array by default to save ~90% tokens).
        snap_res, snap_code = await execute_cli_args(["snapshot"], service=svc)
        assert snap_res.ok is True and snap_code == 0
        assert snap_res.data is not None
        assert "elements" not in snap_res.data
        assert snap_res.data["element_count"] == 3
        assert snap_res.data["offscreen_count"] == 1
        assert "1 offscreen" in snap_res.data["text"]
        assert "test@example.com" not in snap_res.data["text"]
        assert "[REDACTED_EMAIL]" in snap_res.data["text"]
        assert '@e1 textbox "项目名称"' in snap_res.data["text"]
        assert '@e2 link "联系邮箱 [REDACTED_EMAIL]"' in snap_res.data["text"]
        assert '@e3 button "保存简历"' in snap_res.data["text"]
        assert "Offscreen Button" not in snap_res.data["text"]

        # Opt-in --include-elements returns full structured elements array when requested.
        snap_full, full_code = await execute_cli_args(["snapshot", "--include-elements"], service=svc)
        assert snap_full.ok is True and full_code == 0
        assert snap_full.data is not None and len(snap_full.data["elements"]) == 3

        # Missing --ref value (e.g. PowerShell splat on bare @e1) returns self-correcting hint.
        bad_ref, bad_ref_code = await execute_cli_args(["click", "--ref"], service=svc)
        assert bad_ref.ok is False and bad_ref_code == 2
        assert bad_ref.error is not None and "PowerShell" in bad_ref.error.message

        # 2. Click by @e3 ("保存简历") resolves exact bounds (600,420,96,36 -> center 648,438) and detects click-opened tab!
        fake_browser.open_new_tab_on_next_click = "https://example.invalid/clicked-detail"
        clk_res, clk_code = await execute_cli_args(["--fast", "click", "--ref", "@e3"], service=svc)
        assert clk_res.ok is True and clk_code == 0
        assert clk_res.data is not None
        assert clk_res.data["ref"] == "@e3"
        assert 600.0 <= clk_res.data["x"] <= 696.0
        assert 420.0 <= clk_res.data["y"] <= 456.0
        assert len(clk_res.data["new_tabs_opened"]) == 1
        assert clk_res.meta.page_tab_count == 2
        assert len(clk_res.meta.new_tabs_opened) == 1

        # 3. Type by --ref @e1 ("项目名称") focuses exact textbox and types without echoing text.
        typ_res, typ_code = await execute_cli_args(
            ["--fast", "type", "--ref", "@e1", "--text", "核心项目名称"],
            service=svc,
        )
        assert typ_res.ok is True and typ_code == 0
        assert typ_res.data is not None
        assert typ_res.data["ref"] == "@e1"
        assert typ_res.data["clicked"] is True
        assert "核心项目名称" not in typ_res.model_dump_json()

        # 4. Repeated --no-jitter click on identical (x, y) emits zero_jitter_warning.
        c1 = await svc.click(x=300.0, y=200.0, jitter=False, fast=True)
        c2 = await svc.click(x=300.0, y=200.0, jitter=False, fast=True)
        assert c1.data is not None and not c1.data.get("zero_jitter_warning")
        assert c2.data is not None and c2.data.get("zero_jitter_warning") is True


async def test_batch_execution_and_seamless_pause_wait_resume(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    async def _fast_sleep(dt: float) -> None:
        fake_clock.advance(dt)
        await asyncio.sleep(0.005)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            sleep_fn=_fast_sleep,
            rng=fake_rng,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()

        # 1. Multi-step batch executes snapshot -> ref click -> ref type -> scroll -> status in 1 call
        #    (also verifying CLI-style field aliases `clear` and `dy`).
        steps_json = json.dumps(
            [
                {"op": "snapshot"},
                {"op": "click", "ref": "@e1"},
                {"op": "type", "ref": "@e2", "text": "批执行测试", "clear": True},
                {"op": "scroll", "ref": "@e2", "dy": 240},
                {"op": "status"},
            ]
        )
        batch_res, batch_code = await execute_cli_args(
            ["--fast", "batch", "--stdin"],
            service=svc,
            stdin_text=steps_json,
        )
        assert batch_res.ok is True and batch_code == 0
        assert batch_res.data is not None
        assert batch_res.data["completed_steps"] == 5
        assert batch_res.data["all_ok"] is True

        # 2. Seamless pause -> zero-token wait (without failing!) -> user hands control back -> wakes with recheck!
        p_res, p_code = await execute_cli_args(["pause", "--reason", "user_manual_edit"], service=svc)
        assert p_res.ok is True and p_code == 0

        fake_browser.received_commands.clear()
        waiting_task = asyncio.create_task(
            execute_cli_args(
                ["--fast", "--on-pause", "wait", "--pause-wait-timeout", "30", "click", "--ref", "@e1"],
                service=svc,
            )
        )
        # Let waiting_task enter its unlocked poll loop.
        await asyncio.sleep(0.02)
        assert not waiting_task.done()

        # While waiting, action.lock MUST be free and user updates the page then clicks Resume.
        fake_browser.set_tab_state(url="https://example.invalid/after-user-edit", title="Edited By User")
        r_res, r_code = await execute_cli_args(["resume"], service=svc)
        assert r_res.ok is True and r_code == 0

        woke_resp, woke_code = await waiting_task
        assert woke_resp.ok is True and woke_code == 0
        assert woke_resp.data is not None
        assert woke_resp.data["paused_and_resumed"] is True
        assert woke_resp.data["action_skipped_for_recheck"] is True
        assert woke_resp.data["current_page"]["title"] == "Edited By User"
        assert woke_resp.meta.resumed_from_pause is True
        # Stale pre-pause click MUST NOT have been dispatched blindly!
        assert not any(
            c["method"] == "Input.dispatchMouseEvent" and c["params"].get("type") == "mousePressed"
            for c in fake_browser.received_commands
        )

        # 3. Abort while paused immediately terminates with exit code 13 (EXECUTION_ABORTED).
        await svc.pause(reason="user_takeover")
        abort_wait_task = asyncio.create_task(svc.await_resume(timeout=30.0))
        await asyncio.sleep(0.02)
        await svc.abort(reason="stop_now")
        aborted_resp = await abort_wait_task
        assert aborted_resp.ok is False
        assert aborted_resp.error is not None
        assert aborted_resp.error.code == ErrorCode.EXECUTION_ABORTED.value


async def test_cross_platform_daemon_rpc_auth_and_shutdown(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()

        server = ProfileDaemonServer(svc, profile="default", idle_timeout=60.0)
        info = await server.start()
        try:
            assert info["transport"] in {"tcp", "uds"}
            assert isolated_paths.daemon_info_path("default").is_file()

            ping = await ping_daemon(isolated_paths, "default")
            assert ping is not None and ping["running"] is True

            # Forward status & snapshot over local authenticated RPC.
            st_reply = await daemon_rpc_call(isolated_paths, "default", "status", {"profile": "default"})
            assert st_reply["ok"] is True
            assert st_reply["response"]["data"]["running"] is True

            snap_reply = await daemon_rpc_call(isolated_paths, "default", "snapshot", {"profile": "default"})
            assert snap_reply["ok"] is True
            assert snap_reply["response"]["data"]["element_count"] == 3

            stop_res = await stop_daemon(isolated_paths, "default")
            assert stop_res["stopped"] is True
        finally:
            await server.stop()

        assert not isolated_paths.daemon_info_path("default").exists()


def test_soft_enforced_rest_and_phase1_sqlite_forward_migration(
    tmp_path: Path,
    fake_clock: FakeClock,
    fake_rng: random.Random,
) -> None:
    # Soft-enforced breather triggers at multiples of 15 nonstop actions when elapsed < 8s.
    assert compute_soft_enforced_rest(14, 1000.0, 1002.0, rng=fake_rng) == 0.0
    breather = compute_soft_enforced_rest(15, 1000.0, 1002.0, rng=fake_rng)
    assert 1.5 <= breather <= 3.5
    # If caller already rested >= 8s, no redundant extra wait is added.
    assert compute_soft_enforced_rest(15, 1000.0, 1012.0, rng=fake_rng) == 0.0

    # Forward-migrate a legacy Phase 1 state.db lacking Stage 1 columns without losing state.
    legacy_db = tmp_path / "legacy" / "state.db"
    legacy_db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(legacy_db))) as conn:
        conn.executescript(
            """
            CREATE TABLE profile_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                profile TEXT NOT NULL,
                cdp_http TEXT NOT NULL DEFAULT '',
                cdp_port INTEGER NOT NULL DEFAULT 0,
                ownership TEXT NOT NULL DEFAULT 'none',
                active_target_id TEXT,
                owned_pids_json TEXT NOT NULL DEFAULT '[]',
                cursor_x REAL,
                cursor_y REAL,
                cursor_updated_at REAL NOT NULL DEFAULT 0.0,
                consecutive_actions INTEGER NOT NULL DEFAULT 0,
                total_actions INTEGER NOT NULL DEFAULT 0,
                micro_rest_count INTEGER NOT NULL DEFAULT 0,
                last_action_at_utc REAL NOT NULL DEFAULT 0.0,
                recent_timestamps_json TEXT NOT NULL DEFAULT '[]',
                next_recommended_cooldown REAL NOT NULL DEFAULT 0.0,
                suppressed_until_utc REAL NOT NULL DEFAULT 0.0,
                control_status TEXT NOT NULL DEFAULT 'running',
                control_reason TEXT NOT NULL DEFAULT '',
                updated_at_utc REAL NOT NULL DEFAULT 0.0
            );
            INSERT INTO profile_state (id, profile, cdp_http, cdp_port, ownership, active_target_id, total_actions)
            VALUES (1, 'default', 'http://127.0.0.1:9335', 9335, 'managed', 'OLD-TAB-1', 251);
            """
        )
        conn.commit()

    store = ProfileStateStore(legacy_db, profile="default", clock=fake_clock)
    loaded = store.load_state()
    assert loaded.cdp_port == 9335
    assert loaded.active_target_id == "OLD-TAB-1"
    assert loaded.pacing.total_actions == 251
    assert store.load_snapshot() is None
    assert store.check_and_record_click_point(100.0, 200.0, no_jitter=True) is False
    assert store.check_and_record_click_point(100.0, 200.0, no_jitter=True) is True
