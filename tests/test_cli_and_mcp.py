"""Offline end-to-end tests for CLI JSON contract, exit codes, and reserved MCP definitions."""

from __future__ import annotations

import builtins
from pathlib import Path
from typing import Any

import pytest

from oone_browser.cli import execute_cli_args
from oone_browser.core.clock import FakeClock
from oone_browser.errors import ErrorCode, OoneBrowserError
from oone_browser.mcp_server import create_mcp_server, get_tool_definitions
from oone_browser.paths import BrowserPaths
from oone_browser.service import BrowserService

from fake_cdp import FakeCdpBrowser, FakeCdpHub


async def test_cli_full_workflow_and_exit_codes(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    tmp_path: Path,
) -> None:
    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )

        # Invalid args -> exit code 2.
        resp_bad, code_bad = await execute_cli_args(["click"], service=svc)
        assert resp_bad.ok is False
        assert code_bad == 2
        assert resp_bad.error is not None
        assert resp_bad.error.code == ErrorCode.INVALID_ARGS.value

        # Start -> exit code 0.
        resp_start, code_start = await execute_cli_args(["--fast", "start"], service=svc)
        assert resp_start.ok is True and code_start == 0
        assert resp_start.data is not None
        assert resp_start.data["cdp_port"] == 9222

        # Status -> running True.
        resp_st, code_st = await execute_cli_args(["status"], service=svc)
        assert resp_st.ok is True and code_st == 0
        assert resp_st.data is not None and resp_st.data["running"] is True

        # Screenshot -> valid file on disk.
        resp_shot, code_shot = await execute_cli_args(["screenshot", "--clip", "0,0,200,150"], service=svc)
        assert resp_shot.ok is True and code_shot == 0
        assert resp_shot.data is not None and Path(resp_shot.data["path"]).is_file()

        # Type via --stdin (never echoes text) and via --text-file.
        resp_type_stdin, code_ts = await execute_cli_args(
            ["--fast", "type", "--stdin", "--clear"],
            service=svc,
            stdin_text="stdin-secret-value",
        )
        assert resp_type_stdin.ok is True and code_ts == 0
        assert "stdin-secret-value" not in resp_type_stdin.model_dump_json()

        txt_file = tmp_path / "note with space.txt"
        txt_file.write_text("file content 中文", encoding="utf-8")
        resp_type_file, code_tf = await execute_cli_args(
            ["--fast", "type", "--text-file", str(txt_file)],
            service=svc,
        )
        assert resp_type_file.ok is True and code_tf == 0

        # Key, scroll (testing post-subcommand --fast too), wait --dry-run, show, stop.
        for argv in (
            ["--fast", "key", "--key", "Enter"],
            ["scroll", "--dy", "300", "--fast"],
            ["--fast", "wait", "--reading-chars", "120", "--dry-run"],
            ["show"],
            ["stop"],
        ):
            r, c = await execute_cli_args(argv, service=svc)
            assert r.ok is True and c == 0

        # After stop, clicking returns exit code 10 (BROWSER_NOT_RUNNING).
        resp_after_stop, code_after = await execute_cli_args(
            ["--fast", "click", "--x", "10", "--y", "10"],
            service=svc,
        )
        assert resp_after_stop.ok is False and code_after == 10
        assert resp_after_stop.error is not None
        assert resp_after_stop.error.code == ErrorCode.BROWSER_NOT_RUNNING.value


def test_mcp_tool_catalog_and_missing_optional_dependency(monkeypatch: pytest.MonkeyPatch) -> None:
    tools = get_tool_definitions()
    names = {t["name"] for t in tools}
    assert {
        "browser_start",
        "browser_status",
        "browser_show",
        "browser_stop",
        "browser_tabs",
        "browser_select_tab",
        "browser_navigate",
        "browser_snapshot",
        "browser_screenshot",
        "browser_click",
        "browser_type",
        "browser_key",
        "browser_scroll",
        "browser_batch",
        "browser_wait",
        "browser_pause",
        "browser_resume",
        "browser_abort",
        "browser_await_resume",
    }.issubset(names)

    real_import = builtins.__import__

    def _block_mcp(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "mcp" or name.startswith("mcp."):
            raise ImportError("simulated missing mcp extra")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _block_mcp)
    with pytest.raises(OoneBrowserError) as exc_info:
        create_mcp_server()
    assert exc_info.value.code == ErrorCode.MCP_DEPENDENCY_MISSING
