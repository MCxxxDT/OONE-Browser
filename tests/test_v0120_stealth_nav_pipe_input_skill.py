"""Offline regression tests for Issues #25, #26, #27, #28, and #29:
- Issue #25: Tiered `navigate` completion (`--wait-until auto|complete|domcontentloaded|interactive|snapshot-ready`)
  and `partial` rendered fallback when URL commits with rendered DOM content before `load` finishes.
- Issue #26: Managed headed-stock-Chrome defaults (`no --headless`, `no --enable-automation`), `stealth_tier`
  and `fingerprint_risk_hint` on `start`, and three-tier stealth documentation.
- Issue #27: Bell-curve minimum-jerk trajectory speed, short-vs-long overshoot discipline, log-normal
  content-aware typing cadence, hover dwell, opt-in idle micro-drift, and deterministic distribution audit.
- Issue #28: Static AST `Runtime.enable`/`Console.enable`/`Log.enable`/`Debugger.enable` redline in
  `scripts/check_architecture.py`, `stop()` `port_closed_verified`, `port_exposure_hint`, and `cdp_pipe`
  zero-port launch args & framed `CdpPipeTransport` protocol round-trip.
- Issue #29: Standalone channel-agnostic `skills/human-browser-input/` skill presence and integrity.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
from pathlib import Path
import random
from typing import Any

import pytest

from oone_browser.cli import execute_cli_args
from oone_browser.core.cdp_pipe import CdpPipeTransport, build_chrome_pipe_launch_args
from oone_browser.core.clock import FakeClock
from oone_browser.core.human_input import HumanInput
from oone_browser.core.input_cadence import evaluate_input_distributions
from oone_browser.core.window_host import build_chrome_launch_args
from oone_browser.page_meta import wait_for_navigation_commit
from oone_browser.paths import BrowserPaths
from oone_browser.service import BrowserService

from fake_cdp import FakeCdpBrowser, FakeCdpHub

REPO_ROOT = Path(__file__).resolve().parents[1]


class _MetaSeqSession:
    def __init__(self, metas: list[dict[str, Any]]) -> None:
        self.sid = "sid-nav"
        self.tab_id = "tab-nav"
        self.is_connected = True
        self._isolated_world_ids: dict[tuple[str, str], int] = {("sid-nav", "f1"): 9}
        self._metas = list(metas)

    async def evaluate_isolated(self, _expression: str, **_kwargs: Any) -> str:
        item = self._metas[0] if len(self._metas) == 1 else self._metas.pop(0)
        return json.dumps(item)

    async def get_target_info(self, **_kwargs: Any) -> dict[str, Any]:
        return {"url": str(self._metas[0].get("url") or ""), "title": str(self._metas[0].get("title") or "")}


async def test_issue25_tiered_navigate_wait_until_and_partial_rendered_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Committed pages with rendered DOM never fail hard under auto/snapshot-ready; strict complete still enforces."""

    async def _fast_sleep(_sec: float) -> None:
        return None

    monkeypatch.setattr("oone_browser.page_meta.asyncio.sleep", _fast_sleep)

    # 1. Page committed with rendered DOM but stuck in readyState='loading' (long-polling / challenge script).
    # Under `wait_until="snapshot-ready"`, returns immediately as committed & usable.
    sess_ready = _MetaSeqSession(
        [
            {
                "url": "https://example.invalid/stream",
                "title": "Streaming Page",
                "is_top": True,
                "ready_state": "loading",
                "body_text_len": 180,
                "interactive_count": 4,
            }
        ]
    )
    res_snap = await wait_for_navigation_commit(
        sess_ready,  # type: ignore[arg-type]
        expected_url="https://example.invalid/stream",
        previous_url="https://example.invalid/home",
        timeout=0.6,
        wait_until="snapshot-ready",
        clock=FakeClock(),
    )
    assert res_snap["committed"] is True
    assert res_snap["timed_out"] is False
    assert res_snap["partial"] is False
    assert res_snap["rendered_evidence"]["body_text_len"] == 180

    # 2. Short timeout with rendered title only (body_text_len=10, loading): under `auto`, falls back cleanly to `partial`.
    sess_partial = _MetaSeqSession(
        [
            {
                "url": "https://example.invalid/slow-app",
                "title": "Rendered App",
                "is_top": True,
                "ready_state": "loading",
                "body_text_len": 10,
                "interactive_count": 0,
            }
        ]
    )
    res_partial = await wait_for_navigation_commit(
        sess_partial,  # type: ignore[arg-type]
        expected_url="https://example.invalid/slow-app",
        previous_url="https://example.invalid/home",
        timeout=0.4,
        wait_until="auto",
        clock=FakeClock(),
    )
    assert res_partial["committed"] is True
    assert res_partial["partial"] is True
    assert res_partial["status"] == "partial"
    assert res_partial["rendered_evidence"]["has_rendered_content"] is True

    # 3. Same page under strict `wait_until="complete"` still times out as committed=False.
    sess_strict = _MetaSeqSession(
        [
            {
                "url": "https://example.invalid/slow-app",
                "title": "Rendered App",
                "is_top": True,
                "ready_state": "loading",
                "body_text_len": 10,
                "interactive_count": 0,
            }
        ]
    )
    res_strict = await wait_for_navigation_commit(
        sess_strict,  # type: ignore[arg-type]
        expected_url="https://example.invalid/slow-app",
        previous_url="https://example.invalid/home",
        timeout=0.4,
        wait_until="complete",
        clock=FakeClock(),
    )
    assert res_strict["committed"] is False
    assert res_strict["timed_out"] is True


async def test_issue26_and_28_stealth_tier_hints_and_stop_port_verification(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    """Managed launch stays headed by default, start emits tier/exposure hints, and stop reports port_closed_verified."""
    # Headed stock Chrome launch args must never include --headless or --enable-automation by default.
    managed_args = build_chrome_launch_args("chrome", cdp_port=49152, profile_dir=Path("/tmp/oone-p"))
    assert "--headless" not in managed_args
    assert "--headless=new" not in managed_args
    assert "--enable-automation" not in managed_args

    # Pipe mode launch args have --remote-debugging-pipe and ZERO --remote-debugging-port.
    pipe_args = build_chrome_pipe_launch_args("chrome", profile_dir=Path("/tmp/oone-pipe"))
    assert "--remote-debugging-pipe" in pipe_args
    assert not any(a.startswith("--remote-debugging-port") for a in pipe_args)
    assert "--headless=new" not in pipe_args
    assert "--enable-automation" not in pipe_args

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            rng=fake_rng,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        r_start, c_start = await execute_cli_args(["start", "--attach", "--port", "9222"], service=svc)
        assert r_start.ok is True and c_start == 0 and r_start.data is not None
        assert r_start.data["stealth_tier"] == "tier1_attach_daily"
        assert "port_exposure_hint" in r_start.data

        r_stop, c_stop = await execute_cli_args(["stop"], service=svc)
        assert r_stop.ok is True and c_stop == 0 and r_stop.data is not None
        assert "port_closed_verified" in r_stop.data


async def test_issue28_pipe_transport_nul_framing_roundtrip() -> None:
    """CdpPipeTransport frames JSON messages with NUL bytes cleanly over OS pipes."""
    r_fd, w_fd = os.pipe()
    transport = CdpPipeTransport(read_fd=r_fd, write_fd=w_fd)
    try:
        msg = json.dumps({"id": 1, "method": "Browser.getVersion"})
        await transport.send(msg)
        received = await transport.recv()
        assert received == msg
    finally:
        await transport.close()


def test_issue28_static_ast_guard_catches_forbidden_cdp_calls() -> None:
    """check_architecture.py AST redline must catch Runtime.enable/Console.enable/Log.enable/Debugger.enable calls."""
    script = REPO_ROOT / "scripts" / "check_architecture.py"
    spec = importlib.util.spec_from_file_location("oone_check_arch_cdp", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Real codebase has zero violations.
    report = mod.run_architecture_audit()
    assert report["ok"] is True, f"Unexpected architecture violations: {report['violations']}"

    # Synthetic bad snippet triggers FORBIDDEN_CDP_CALL immediately.
    bad_tree = ast.parse('async def f(s):\n    await s.send("Runtime.enable")\n    await s.send(method="Debugger.enable")\n')
    hits = mod._find_forbidden_cdp_calls(bad_tree, "example_bad.py")
    assert len(hits) == 2
    assert any("Runtime.enable" in h for h in hits)
    assert any("Debugger.enable" in h for h in hits)


async def test_issue27_input_distributions_and_opt_in_features() -> None:
    """Verify bell-curve trajectories, log-normal content typing hierarchy, opt-in micro-drift, and typo correction."""
    rep = evaluate_input_distributions(seed=2026)
    assert rep["click_scatter"]["non_center_ratio"] >= 0.80
    assert rep["click_scatter"]["unique_points"] >= 195
    assert rep["click_scatter"]["all_within_safe_interior"] is True
    assert rep["mouse_trajectory"]["short_move_overshoot_count"] == 0
    assert rep["mouse_trajectory"]["long_move_overshoot_count"] > 0
    assert rep["mouse_trajectory"]["bell_curve_pass_ratio"] >= 0.90
    assert rep["typing_cadence"]["right_skewed_lognormal"] is True
    assert rep["typing_cadence"]["content_hierarchy_ok"] is True

    # Verify idle_micro_drift is strictly off by default and emits tiny moves when enabled.
    sent: list[tuple[str, dict[str, Any]]] = []

    class _FakeSess:
        sid = "s1"
        tab_id = "t1"
        cursor_pos: tuple[float, float] | None = (200.0, 200.0)
        is_focus_emulation_active = True

        async def send(self, method: str, params: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
            sent.append((method, dict(params)))
            return {}

    hi = HumanInput(_FakeSess(), fast_mode=True, rng=random.Random(7))  # type: ignore[arg-type]
    assert await hi.idle_micro_drift() == []
    assert sent == []

    pts = await hi.idle_micro_drift(enabled=True, max_radius_px=5.0, steps=3)
    assert len(pts) == 3
    assert len(sent) == 3

    # Verify opt-in typo self-correction always produces exact Backspace correction before real char.
    sent.clear()
    await hi.type_text("eeeeeeeeee", focus=False, typo_rate=0.08)
    char_keys = [p["key"] for m, p in sent if m == "Input.dispatchKeyEvent" and p.get("type") == "rawKeyDown"]
    # Simulate text buffer from rawKeyDown events: every Backspace erases preceding char -> exact intended text.
    buf: list[str] = []
    for k in char_keys:
        if k == "Backspace":
            buf.pop()
        elif len(k) == 1:
            buf.append(k)
    assert "".join(buf) == "eeeeeeeeee"


def test_issue29_standalone_human_browser_input_skill_exists_and_complete() -> None:
    """Standalone channel-agnostic human-browser-input Skill exists with spec and zero site coupling."""
    skill_md = REPO_ROOT / "skills" / "human-browser-input" / "SKILL.md"
    spec_md = REPO_ROOT / "skills" / "human-browser-input" / "references" / "distribution-spec.md"
    assert skill_md.is_file()
    assert spec_md.is_file()
    text = skill_md.read_text(encoding="utf-8")
    assert "name: human-browser-input" in text
    assert "Runtime.enable" in text
    assert "minimum-jerk" in text.lower()
    assert "log-normal" in text.lower()
    assert "OONE Browser" in text
