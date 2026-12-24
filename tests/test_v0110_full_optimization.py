"""Offline regression tests for full optimization work:
- Issue #17: Recursive `--help` formatting across EVERY CLI subparser (no argparse `%` crash).
- `daemon.py` F821 fix: Unreachable daemon & stale `daemon.json` cleanup raise/return cleanly without NameError.
- CLI cold-start & stdlib-only sync daemon fast-path (`daemon_client.py`):
  * Importing `oone_browser.cli` and `oone_browser.daemon_client` skips `asyncio`/`pydantic`/`httpx`/`websockets`/`mcp`/`service`.
  * Live sync RPC forwarding to `ProfileDaemonServer` over loopback TCP/UDS.
  * Issue #3 post-dispatch non-idempotency safety preserved in sync client.
- Tightened architecture gates: `complex_over_15 == 0`, `max_file_lines <= 800`, `broad_except <= 18`.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
from pathlib import Path
import random
import socket
import subprocess
import sys
from typing import Any

import pytest

from oone_browser import __version__
from oone_browser.cli import build_parser
from oone_browser.core.clock import FakeClock
from oone_browser.daemon import (
    DaemonNotReachableError,
    ProfileDaemonServer,
    daemon_rpc_call,
    ping_daemon,
    stop_daemon,
)
from oone_browser.daemon_client import try_daemon_forward_sync
from oone_browser.paths import BrowserPaths
from oone_browser.service import BrowserService

from fake_cdp import FakeCdpBrowser, FakeCdpHub

REPO_ROOT = Path(__file__).resolve().parents[1]


def _collect_all_parsers(parser: argparse.ArgumentParser, prefix: str = "") -> list[tuple[str, argparse.ArgumentParser]]:
    collected: list[tuple[str, argparse.ArgumentParser]] = [(prefix or "root", parser)]
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            seen_ids: set[int] = set()
            for name, sub in action.choices.items():
                if id(sub) in seen_ids:
                    continue
                seen_ids.add(id(sub))
                label = f"{prefix} {name}".strip()
                collected.extend(_collect_all_parsers(sub, label))
    return collected


def test_issue17_all_cli_subparsers_help_renders_cleanly() -> None:
    """Every root, command, and nested subcommand `--help` MUST format without ValueError (Issue #17)."""
    parser = build_parser()
    all_parsers = _collect_all_parsers(parser)
    assert len(all_parsers) >= 35

    for label, sub in all_parsers:
        help_text = sub.format_help()
        assert help_text.strip(), f"Empty help output for parser '{label}'"

    cp = subprocess.run(
        [sys.executable, "-m", "oone_browser", "snapshot", "--help"],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    assert "~90% tokens" in cp.stdout
    assert "usage:" in cp.stdout.lower()


def test_cli_and_daemon_client_cold_import_avoids_heavy_modules() -> None:
    """Importing `oone_browser.cli` and `daemon_client` must skip asyncio/pydantic/httpx/websockets/mcp/service."""
    code = (
        "import json, sys, oone_browser.cli, oone_browser.daemon_client; "
        "heavy = ['asyncio', 'pydantic', 'httpx', 'websockets', 'mcp', 'oone_browser.service', 'oone_browser.daemon']; "
        "print(json.dumps({m: (m in sys.modules) for m in heavy}))"
    )
    cp = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    loaded = json.loads(cp.stdout.strip())
    assert loaded == {
        "asyncio": False,
        "pydantic": False,
        "httpx": False,
        "websockets": False,
        "mcp": False,
        "oone_browser.service": False,
        "oone_browser.daemon": False,
    }, f"Unexpected heavy modules imported on CLI cold start: {loaded}"

    ver = subprocess.run(
        [sys.executable, "-m", "oone_browser", "--version"],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    assert __version__ in ver.stdout


def _get_closed_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def test_daemon_unreachable_and_stale_cleanup_no_name_error(isolated_paths: BrowserPaths) -> None:
    """Regression test for daemon.py OoneBrowserError F821 fix on unreachable port & stale daemon.json."""
    closed_port = _get_closed_loopback_port()
    isolated_paths.ensure_profile_dirs("default")
    info_path = isolated_paths.daemon_info_path("default")
    info_path.write_text(
        json.dumps(
            {
                "profile": "default",
                "pid": 999999,
                "transport": "tcp",
                "host": "127.0.0.1",
                "port": closed_port,
                "token": "stale-test-token",
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(DaemonNotReachableError):
        await daemon_rpc_call(isolated_paths, "default", "status", connect_timeout=0.5)

    assert await ping_daemon(isolated_paths, "default", timeout=0.5) is None

    stop_res = await stop_daemon(isolated_paths, "default", timeout=0.5)
    assert stop_res["stopped"] is False
    assert stop_res.get("cleaned_stale") is True
    assert not info_path.exists()


async def test_sync_daemon_client_live_forwarding_and_issue3_safety(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    """Verify stdlib-only sync daemon forwarding works live and preserves Issue #3 non-idempotent safety."""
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

        daemon = ProfileDaemonServer(svc, profile="default", idle_timeout=60.0)
        await daemon.start()
        try:
            forwarded = await asyncio.to_thread(
                try_daemon_forward_sync,
                isolated_paths,
                "default",
                "status",
                {"profile": "default"},
            )
            assert forwarded is not None
            resp_dict, exit_code = forwarded
            assert exit_code == 0
            assert resp_dict["ok"] is True
            assert resp_dict["command"] == "status"
            assert resp_dict["data"]["running"] is True
        finally:
            await daemon.stop()

    # Issue #3 safety in sync client: server reads request line and immediately drops connection.
    received: list[dict[str, Any]] = []

    async def _drop_after_read(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        line = await reader.readline()
        if line:
            received.append(json.loads(line.decode("utf-8")))
        writer.close()
        await writer.wait_closed()

    drop_srv = await asyncio.start_server(_drop_after_read, host="127.0.0.1", port=0)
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
                    "token": "sync-drop-token",
                }
            ),
            encoding="utf-8",
        )

        # Non-idempotent `click`: MUST return DAEMON_UNAVAILABLE with retry_suppressed=True (never None).
        click_res = await asyncio.to_thread(
            try_daemon_forward_sync,
            isolated_paths,
            "default",
            "click",
            {"profile": "default", "ref": "@e1"},
            timeout=2.0,
        )
        assert click_res is not None
        err_dict, err_code = click_res
        assert err_code != 0
        assert err_dict["ok"] is False
        assert err_dict["error"]["code"] == "DAEMON_UNAVAILABLE"
        assert err_dict["error"]["details"]["retry_suppressed"] is True
        assert err_dict["error"]["details"]["request_dispatched"] is True

        # Idempotent `status`: safe to return None so CLI falls back locally.
        status_res = await asyncio.to_thread(
            try_daemon_forward_sync,
            isolated_paths,
            "default",
            "status",
            {"profile": "default"},
            timeout=2.0,
        )
        assert status_res is None
        assert len(received) == 2
    finally:
        drop_srv.close()
        await drop_srv.wait_closed()


def test_tightened_architecture_zero_c901_and_800_line_ceiling() -> None:
    """All modules <= 800 lines, all functions C901 <= 15, broad except <= 18, zero stale ratchets."""
    script = REPO_ROOT / "scripts" / "check_architecture.py"
    spec = importlib.util.spec_from_file_location("oone_check_architecture_strict", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    report = mod.run_architecture_audit()
    assert report["ok"] is True, f"Architecture audit violations: {report['violations']}"
    assert report["complex_functions_over_15"] == 0
    assert report["max_complexity"] <= 15
    assert report["max_file_lines"] <= 800
    assert report["broad_except_count"] <= 18
    assert mod.LEGACY_FILE_LINE_CAPS == {}
    assert mod.LEGACY_COMPLEXITY_CAPS == {}
