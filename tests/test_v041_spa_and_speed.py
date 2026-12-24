"""Offline unit tests for v0.4.1 upgrades:
- Isolated-world generic visual-DOM supplement (Vue/React cursor:pointer clickables, cards, card info enrichment)
- Brisk natural Fitts's-Law pacing & sticky-header scroll avoidance
- Stage 3 recipe offscreen consistency, auto-scroll-into-view, and non-idempotent type takeover guard
"""

from __future__ import annotations

import json
import random
from typing import Any

from oone_browser.cli import execute_cli_args
from oone_browser.core.clock import FakeClock
from oone_browser.core.human_input import HumanInput
from oone_browser.core.pacing import compute_burst_throttle_wait
from oone_browser.core.transport import RawCdpSession
from oone_browser.models import ElementBounds, RecipeStep, SnapshotElement, SnapshotPayload
from oone_browser.paths import BrowserPaths
from oone_browser.recipes import check_takeover_invariance
from oone_browser.service import BrowserService

from fake_cdp import FakeCdpBrowser, FakeCdpHub


async def test_snapshot_isolated_world_dom_supplement_captures_vue_chat_cards_and_job_salary(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    monkeypatch: Any,
) -> None:
    # Simulate a Vue/React Chinese SPA where AX only exposes top links & one job title link,
    # while filter pills, chat rows, and salary/experience metadata live in <div>/<li> elements.
    dom_payload = json.dumps(
        {
            "clickables": [
                {"role": "clickable", "x": 48, "y": 80, "w": 72, "h": 28, "text": "未读(99+)", "disabled": False},
                {"role": "clickable", "x": 132, "y": 80, "w": 64, "h": 28, "text": "新招呼", "disabled": False},
                # Duplicate overlapping existing AX button @e1 "保存简历" [600,420,96,36] -> must be deduplicated!
                {"role": "clickable", "x": 602, "y": 421, "w": 92, "h": 34, "text": "保存简历", "disabled": False},
            ],
            "cards": [
                # Enriches existing AX link @e3 [220,260,180,28] with card salary & company info!
                {
                    "x": 200,
                    "y": 250,
                    "w": 360,
                    "h": 92,
                    "text": "联系邮箱 test@example.com 35-60K · 5-10年 · 本科",
                    "clickable": True,
                },
                # Pure Vue clickable chat row (no AX element inside it!) -> becomes `@eN card`!
                {
                    "x": 44,
                    "y": 140,
                    "w": 310,
                    "h": 72,
                    "text": "王先生 我爱我家 · 租赁店长 昨天 你好再次联系你",
                    "clickable": True,
                },
            ],
        },
        ensure_ascii=False,
    )

    orig_eval = RawCdpSession.evaluate_isolated

    async def _patched_eval(self: RawCdpSession, expression: str, *, timeout: float = 5.0) -> Any:
        if "elementFromPoint" in expression:
            return dom_payload
        return await orig_eval(self, expression, timeout=timeout)

    monkeypatch.setattr(RawCdpSession, "evaluate_isolated", _patched_eval)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()

        snap_res, code = await execute_cli_args(["snapshot"], service=svc)
        assert snap_res.ok is True and code == 0
        assert snap_res.data is not None
        txt = snap_res.data["text"]
        # Captures Vue clickable filter pills!
        assert 'clickable "未读(99+)"' in txt
        assert 'clickable "新招呼"' in txt
        # Captures Vue clickable chat list card!
        assert 'card "王先生 我爱我家 · 租赁店长 昨天 你好再次联系你"' in txt
        # Enriches existing AX link inside card with salary/experience metadata & PII redacted!
        assert 'info="35-60K · 5-10年 · 本科"' in txt
        assert "test@example.com" not in txt
        # Deduplicates overlapping "保存简历" (only appears once as @e1 button).
        assert txt.count("保存简历") == 1


async def test_brisk_pacing_and_scroll_avoids_sticky_top_navbar(
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    fake_clock: FakeClock,
    fake_rng: random.Random,
) -> None:
    # Brisk normal pacing: single quick follow-up action waits <= 0.8s (not 2.3s sluggish freeze!).
    normal_wait = compute_burst_throttle_wait(
        now_utc_ts=2000.0,
        last_action_at_utc=1999.8,
        recent_timestamps_utc=[1999.8],
        rng=fake_rng,
    )
    assert 0.0 <= normal_wait <= 0.9

    # Scroll without explicit coordinates avoids sticky top navbar (y < 85) and scrolls near viewport center.
    async with cdp_hub.make_http_client() as client:
        async with RawCdpSession(
            fake_browser.http_url,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            clock=fake_clock,
        ) as session:
            await session.ensure_single_tab()
            session.cursor_pos = (220.0, 20.0)  # Previous click was inside sticky top navbar!
            hi = HumanInput(session, fast_mode=True, rng=fake_rng, clock=fake_clock)
            await hi.wheel(300.0)

    wheel_events = [
        c["params"]
        for c in fake_browser.received_commands
        if c["method"] == "Input.dispatchMouseEvent" and c["params"].get("type") == "mouseWheel"
    ]
    assert wheel_events
    assert all(float(ev["y"]) >= 200.0 for ev in wheel_events)


async def test_recipe_offscreen_consistency_and_non_idempotent_type_takeover_guard(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    # 1. check_takeover_invariance refuses verify-continuation on non-clearing `type` steps!
    box = ElementBounds(x=10, y=10, width=100, height=30, center_x=60, center_y=25)
    snap = SnapshotPayload(
        snapshot_id="s1",
        target_id="T1",
        elements=[SnapshotElement(ref="@e1", role="textbox", name="简介", bounds=box)],
    )
    ok_inv, reason_inv = check_takeover_invariance(
        before_page={"target_id": "T1", "url": "https://example.invalid/a", "page_tab_count": 1},
        after_page={"target_id": "T1", "url": "https://example.invalid/a", "page_tab_count": 1},
        fresh_snapshot=snap,
        next_step=RecipeStep(op="type", anchor={"role": "textbox", "name": "简介"}, text_template="abc", clear_first=False),
    )
    assert ok_inv is False and reason_inv == "type_step_not_idempotent_without_clear"

    # 2. Dry-run & assert_anchor consistently find offscreen node 104 ("Offscreen Button" at y=1620)
    #    matching precondition_anchors without contradictory failure!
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
        rec = {
            "name": "offscreen_check",
            "start_url_pattern": "https://example.invalid/*",
            "precondition_anchors": [{"role": "button", "name": "Offscreen Button"}],
            "steps": [
                {"op": "assert_anchor", "label": "确认屏外按钮", "anchor": {"role": "button", "name": "Offscreen Button"}}
            ],
        }
        await svc.recipe_save(rec)
        r_dry, c_dry = await execute_cli_args(["--fast", "recipe", "run", "offscreen_check", "--dry-run"], service=svc)
        assert r_dry.ok is True and c_dry == 0
        assert r_dry.data is not None
        assert r_dry.data["status"] == "dry_run_ok"
        assert r_dry.data["preconditions_ok"] is True
        assert r_dry.data["first_step_anchor_ok"] is True
