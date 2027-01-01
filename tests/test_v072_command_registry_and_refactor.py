"""Regression tests for v0.7.2 command registry SSOT, module decoupling, and dead-code cleanup."""

from __future__ import annotations

import inspect
import json
import random
import subprocess
import sys

import pytest

from oone_browser.cli import build_parser
from oone_browser.command_registry import (
    AGENT_CONTROL_COMMANDS,
    COMMAND_BY_CLI_PATH,
    COMMAND_BY_MCP_NAME,
    COMMAND_BY_METHOD,
    COMMAND_SPECS,
    DAEMON_DISPATCHABLE_METHODS,
    DIALOG_POLICY_METHODS,
    IDEMPOTENT_DAEMON_METHODS,
    MCP_TOOL_CATALOG,
)
from oone_browser.core.clock import FakeClock
from oone_browser.daemon import ProfileDaemonServer
from oone_browser.mcp_server import create_mcp_server, get_tool_definitions
from oone_browser.paths import BrowserPaths
from oone_browser.service import BrowserService

from fake_cdp import FakeCdpBrowser, FakeCdpHub


def test_command_registry_single_source_of_truth_parity() -> None:
    """All 47 service commands stay 1:1 aligned across registry, service, daemon, CLI, and MCP catalog."""
    assert len(COMMAND_SPECS) == 47
    assert len(COMMAND_BY_METHOD) == 47
    assert len(COMMAND_BY_CLI_PATH) == 47
    assert len(COMMAND_BY_MCP_NAME) == 47

    # Daemon dispatchable set derives directly from registry.
    assert ProfileDaemonServer._DISPATCHABLE_METHODS == DAEMON_DISPATCHABLE_METHODS
    assert len(DAEMON_DISPATCHABLE_METHODS) == 43

    # Safety allowlists remain strictly intact.
    assert IDEMPOTENT_DAEMON_METHODS == frozenset(
        {"status", "tabs", "overlay_status", "recipe_list", "recipe_show", "recipe_record_status", "logs", "profiles", "spaces", "decode"}
    )
    assert DIALOG_POLICY_METHODS == frozenset(
        {
            "navigate",
            "back",
            "forward",
            "snapshot",
            "read",
            "screenshot",
            "decode",
            "click",
            "drag",
            "hover",
            "type_text",
            "press_key",
            "scroll",
            "batch",
            "recipe_run",
            "upload",
        }
    )
    assert AGENT_CONTROL_COMMANDS == frozenset(
        {"navigate", "back", "forward", "snapshot", "read", "screenshot", "click", "drag", "hover", "type", "key", "scroll", "batch", "upload"}
    )

    # Every registered command maps to a real BrowserService method and valid MCP parameter names.
    for spec in COMMAND_SPECS:
        method = getattr(BrowserService, spec.service_method, None)
        assert callable(method), f"Missing BrowserService.{spec.service_method}"
        sig = inspect.signature(method)
        for pname in spec.mcp_params:
            assert pname in sig.parameters, (
                f"MCP param {pname!r} not found on BrowserService.{spec.service_method}"
            )

    # MCP static catalog matches registry 1:1.
    catalog_names = [item["name"] for item in get_tool_definitions()]
    assert catalog_names == [spec.mcp_name for spec in COMMAND_SPECS]
    assert len(MCP_TOOL_CATALOG) == 47

    # CLI parser accepts representative forms across top-level, overlay, recipe, and CLI-only commands.
    parser = build_parser()
    ns_click = parser.parse_args(["click", "--ref", "e1", "--no-jitter", "--count", "2", "--hold-ms", "1500"])
    assert ns_click.command == "click" and ns_click.ref == "e1" and ns_click.no_jitter is True and ns_click.hold_ms == 1500
    ns_drag = parser.parse_args(["drag", "--from-ref", "e2", "--dx", "180", "--duration-ms", "650", "--no-overshoot"])
    assert ns_drag.command == "drag" and ns_drag.ref == "e2" and ns_drag.dx == 180.0 and ns_drag.duration_ms == 650 and ns_drag.no_overshoot is True
    ns_ov = parser.parse_args(["overlay", "start", "--no-click-takeover"])
    assert ns_ov.command == "overlay" and ns_ov.overlay_action == "start" and ns_ov.no_click_takeover is True
    ns_rec = parser.parse_args(["recipe", "run", "demo", "--var", "k=v", "--skip-gates", "--allow-irreversible"])
    assert ns_rec.command == "recipe" and ns_rec.recipe_action == "run" and ns_rec.skip_gates is True


def test_command_registry_import_stays_zero_heavy_deps() -> None:
    """Importing `oone_browser.command_registry` must never eagerly load service/httpx/websockets/mcp."""
    code = (
        "import json, sys, oone_browser.command_registry; "
        "print(json.dumps({"
        "'count': len(oone_browser.command_registry.COMMAND_SPECS), "
        "'service': 'oone_browser.service' in sys.modules, "
        "'httpx': 'httpx' in sys.modules, "
        "'websockets': 'websockets' in sys.modules, "
        "'mcp': 'mcp' in sys.modules"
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
    assert info["count"] == 47
    assert info["service"] is False
    assert info["httpx"] is False
    assert info["websockets"] is False
    assert info["mcp"] is False


async def test_generated_mcp_tools_preserve_schemas_and_execute_live(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    """Dynamically generated MCP tools keep accurate JSON schemas and work end-to-end."""
    pytest.importorskip("mcp")

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            rng=fake_rng,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        server = create_mcp_server(svc)
        tools = await server.list_tools()
        by_name = {t.name: t for t in tools}
        assert set(by_name.keys()) == set(COMMAND_BY_MCP_NAME.keys())

        # Verify required vs optional schema parameters on key tools.
        assert "url" in (by_name["browser_navigate"].inputSchema.get("required") or [])
        assert "text" in (by_name["browser_type"].inputSchema.get("required") or [])
        assert "delta_y" in (by_name["browser_scroll"].inputSchema.get("required") or [])
        assert "include_image" in (by_name["browser_screenshot"].inputSchema.get("properties") or {})
        assert (by_name["browser_click"].inputSchema["properties"]["on_pause"].get("default")) == "wait"

        # Invoke generated tools end-to-end against FakeCdpHub.
        await server.call_tool("browser_start", {"profile": "default"})
        read_res = await server.call_tool("browser_read", {"profile": "default"})
        rec_res = await server.call_tool("browser_recipe_list", {"profile": "default"})
        assert read_res is not None
        assert rec_res is not None

        # Verify `browser_recipe_list` returned ok=True envelope.
        blocks = rec_res[0] if isinstance(rec_res, tuple) else rec_res
        first_text = blocks[0].text if isinstance(blocks, list) and hasattr(blocks[0], "text") else json.dumps(blocks)
        parsed = json.loads(first_text)
        assert parsed["ok"] is True
        assert parsed["data"]["count"] == 0
