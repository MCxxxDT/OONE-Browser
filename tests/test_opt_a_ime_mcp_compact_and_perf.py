"""Regression tests for Option A hardening:
- Chinese/IME `Input.insertText` chunks are always paired with trusted `Process` (vk=229) keyDown/keyUp;
- Bezier right-skew peak velocity stays well below strict `< 0.54` margin;
- `hover` enables focus emulation on unfocused background windows;
- `mcp -c` enables compact plain-text replies on `all`/`core`/group presets;
- `browser_screenshot` exposes and writes `out_path` on disk in MCP;
- No negated CLI flags leak inverted descriptions into MCP schemas, and `browser_scroll.steps` is accurate.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import random
from typing import Any

from oone_browser.core.clock import FakeClock
from oone_browser.core.human_input import HumanInput
from oone_browser.core.input_cadence import bezier_mouse_path
from oone_browser.core.transport import RawCdpSession
from oone_browser.mcp_server import create_mcp_server
from oone_browser.paths import BrowserPaths
from oone_browser.service import BrowserService

from fake_cdp import FakeCdpBrowser, FakeCdpHub


def _extract_mcp_text(res: Any) -> str:
    items = res[0] if isinstance(res, tuple) else res
    parts = [getattr(c, "text", str(c)) for c in items if getattr(c, "type", "text") == "text"]
    return "\n".join(parts)


async def test_ime_chunks_always_preceded_by_process_keydown_and_paired_keyup(
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    """Every CJK/IME `Input.insertText` chunk is wrapped by matching Process(vk=229) keyDown/keyUp."""
    input_events: list[tuple[str, dict[str, Any]]] = []
    orig_handle = FakeCdpBrowser.handle_command

    def _recording_handle(self: FakeCdpBrowser, msg: dict[str, Any]) -> dict[str, Any]:
        method = str(msg.get("method") or "")
        if method in {"Input.dispatchKeyEvent", "Input.insertText", "Input.imeSetComposition"}:
            input_events.append((method, dict(msg.get("params") or {})))
        return orig_handle(self, msg)

    fake_browser.handle_command = _recording_handle.__get__(fake_browser, FakeCdpBrowser)  # type: ignore[method-assign]

    async with cdp_hub.make_http_client() as client:
        async with RawCdpSession(
            fake_browser.http_url,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            clock=fake_clock,
        ) as session:
            await session.ensure_single_tab()
            hi = HumanInput(session, fast_mode=True, rng=random.Random(42), clock=fake_clock)
            # Test BOTH pure Chinese (no leading ASCII!) and mixed ASCII+CJK multi-chunk text.
            await hi.type_text("你好世界测试文本", focus=False)
            await hi.type_text("Hello OONE 2026! 你好测试再次验证", focus=False)

    # Zero untrusted composition calls; every insertText immediately follows a Process(vk=229) rawKeyDown
    # and is followed by a matching Process(vk=229) keyUp.
    assert not any(m == "Input.imeSetComposition" for m, _ in input_events)
    insert_indices = [i for i, (m, _) in enumerate(input_events) if m == "Input.insertText"]
    assert len(insert_indices) >= 3
    reconstructed = "".join(str(input_events[i][1].get("text") or "") for i in insert_indices)
    assert reconstructed == "你好世界测试文本你好测试再次验证"

    for idx in insert_indices:
        assert idx > 0 and idx + 1 < len(input_events)
        prev_m, prev_p = input_events[idx - 1]
        next_m, next_p = input_events[idx + 1]
        assert prev_m == "Input.dispatchKeyEvent"
        assert prev_p["type"] == "rawKeyDown"
        assert prev_p["key"] == "Process" and prev_p["windowsVirtualKeyCode"] == 229
        assert next_m == "Input.dispatchKeyEvent"
        assert next_p["type"] == "keyUp"
        assert next_p["key"] == "Process" and next_p["windowsVirtualKeyCode"] == 229
        assert next_p["code"] == prev_p["code"]


def test_bezier_mouse_path_peak_velocity_margin_below_strict_threshold() -> None:
    """Spatial peak velocity tau stays solidly right-skewed (< 0.44 mean) across 200 trajectories."""
    rng = random.Random(20261229)
    peak_taus: list[float] = []
    for _ in range(200):
        start = (rng.uniform(50, 300), rng.uniform(50, 300))
        end = (rng.uniform(450, 1100), rng.uniform(350, 750))
        pts = bezier_mouse_path(start, end, rng=rng)
        full = [start, *pts]
        speeds = [math.hypot(full[i][0] - full[i - 1][0], full[i][1] - full[i - 1][1]) for i in range(1, len(full))]
        peak_idx = max(range(len(speeds)), key=lambda i: speeds[i])
        peak_taus.append((peak_idx + 0.5) / len(speeds))
    mean_tau = sum(peak_taus) / len(peak_taus)
    assert 0.24 <= mean_tau <= 0.44, f"Expected mean peak tau in [0.24, 0.44], got {mean_tau:.3f}"


async def test_hover_enables_focus_emulation_on_unfocused_window(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    """`hover` wraps movement in `ensure_input_focus` so background/unfocused windows still trigger hover."""
    focus_calls: list[bool] = []
    orig_handle = FakeCdpBrowser.handle_command

    def _recording_handle(self: FakeCdpBrowser, msg: dict[str, Any]) -> dict[str, Any]:
        if msg.get("method") == "Emulation.setFocusEmulationEnabled":
            focus_calls.append(bool((msg.get("params") or {}).get("enabled")))
        return orig_handle(self, msg)

    fake_browser.handle_command = _recording_handle.__get__(fake_browser, FakeCdpBrowser)  # type: ignore[method-assign]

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
        resp = await svc.hover(x=240.0, y=180.0, dwell_ms=100, fast=True)
        assert resp.ok is True
        assert focus_calls == [True, False]


async def test_mcp_compact_mode_screenshot_out_path_and_non_inverted_schemas(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    tmp_path: Path,
) -> None:
    """Non-minimal MCP honors `compact=True`, writes `out_path` on screenshot, and fixes all inverted param docs."""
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

        # 1. Inspect ALL 40 tool schemas for non-inverted negated descriptions & fixed scroll.steps / screenshot.out_path.
        mcp_all_compact = create_mcp_server(svc, toolsets="all", compact=True)
        tools_by_name = {t.name: t for t in await mcp_all_compact.list_tools()}

        scroll_steps_desc = tools_by_name["browser_scroll"].inputSchema["properties"]["steps"].get("description", "")
        assert "Wheel" in scroll_steps_desc and "Ordered step dicts" not in scroll_steps_desc

        batch_stop_desc = tools_by_name["browser_batch"].inputSchema["properties"]["stop_on_error"].get("description", "")
        assert "Abort" in batch_stop_desc and "Continue" not in batch_stop_desc

        snap_inter_desc = tools_by_name["browser_snapshot"].inputSchema["properties"]["interactive_only"].get("description", "")
        assert "only interactive" in snap_inter_desc

        click_jitter_desc = tools_by_name["browser_click"].inputSchema["properties"]["jitter"].get("description", "")
        assert "scatter" in click_jitter_desc and "without jitter" not in click_jitter_desc

        state_exp_props = tools_by_name["browser_state_export"].inputSchema["properties"]
        assert "Skip" not in state_exp_props["include_cookies"].get("description", "")
        assert "Skip" not in state_exp_props["include_storage"].get("description", "")

        recipe_run_props = tools_by_name["browser_recipe_run"].inputSchema["properties"]
        assert "Pause" in recipe_run_props["stop_before_irreversible"].get("description", "")

        shot_props = tools_by_name["browser_screenshot"].inputSchema["properties"]
        assert "out_path" in shot_props

        # 2. Compact mode on `all` returns ultra-compact plain text (no JSON envelope!) for snapshot & delta.
        r1 = await mcp_all_compact.call_tool("browser_snapshot", {"profile": "default"})
        txt1 = _extract_mcp_text(r1)
        assert txt1.startswith("# snap=") and not txt1.lstrip().startswith("{")

        r2 = await mcp_all_compact.call_tool("browser_snapshot", {"profile": "default", "since": "last"})
        txt2 = _extract_mcp_text(r2)
        assert txt2.startswith("# snap=") and "delta=" in txt2
        assert len(txt2.encode("utf-8")) < 260

        # 3. `browser_screenshot` writes to explicit `out_path` AND returns compact text + inline image.
        out_img = tmp_path / "mcp_saved_shot.png"
        r_shot = await mcp_all_compact.call_tool(
            "browser_screenshot",
            {"profile": "default", "image_format": "png", "out_path": str(out_img)},
        )
        assert out_img.is_file() and out_img.stat().st_size > 0
        shot_txt = _extract_mcp_text(r_shot)
        assert shot_txt.startswith("OK screenshot ") and not shot_txt.lstrip().startswith("{")

        # 4. Default (`compact=False`) keeps backward-compatible JSON response.
        mcp_default = create_mcp_server(svc, toolsets="core", compact=False)
        r_json = await mcp_default.call_tool("browser_status", {"profile": "default"})
        parsed = json.loads(_extract_mcp_text(r_json))
        assert parsed["ok"] is True and parsed["command"] == "status"
