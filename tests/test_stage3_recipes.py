"""Comprehensive offline tests for Stage 3 zero-Token recipes, non-fixed task guards,
self-healing patches, and safe post-takeover handoff vs invariance-verified continuation."""

from __future__ import annotations

import asyncio
import json
import random

import pytest

from oone_browser.cli import execute_cli_args
from oone_browser.core.clock import FakeClock
from oone_browser.errors import ErrorCode, InvalidArgsError
from oone_browser.mcp_server import get_tool_definitions
from oone_browser.models import ElementBounds, RecipeAnchor, SnapshotElement, SnapshotPayload
from oone_browser.paths import BrowserPaths
from oone_browser.recipes import (
    RecipeStore,
    render_recipe_template,
    resolve_anchor_in_snapshot,
    url_matches_pattern,
)
from oone_browser.service import BrowserService

from fake_cdp import FakeCdpBrowser, FakeCdpHub


def _sample_recipe_dict(
    *,
    name: str = "fill_project_form",
    start_url_pattern: str = "https://example.invalid/*",
    include_irreversible: bool = False,
) -> dict:
    steps = [
        {
            "op": "type",
            "label": "填写项目名称",
            "anchor": {"role": "textbox", "name": "项目名称"},
            "text_template": "{{project_name}}",
            "clear_first": True,
        },
        {
            "op": "click",
            "label": "点击保存",
            "anchor": {"role": "button", "name": "保存简历"},
            "irreversible": include_irreversible,
        },
    ]
    return {
        "name": name,
        "description": "Fixed project form fill workflow",
        "start_url_pattern": start_url_pattern,
        "precondition_anchors": [{"role": "textbox", "name": "项目名称"}],
        "steps": steps,
    }


def test_recipe_template_url_matching_and_anchor_disambiguation(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
) -> None:
    # 1. Template rendering enforces required variables strictly.
    assert render_recipe_template("项目：{{title}} ({{year}})", {"title": "OONE", "year": "2026"}) == "项目：OONE (2026)"
    with pytest.raises(InvalidArgsError):
        render_recipe_template("项目：{{title}} ({{missing_var}})", {"title": "OONE"})

    # 2. URL pattern supports prefix and wildcard glob matching.
    assert url_matches_pattern("https://example.invalid/forms/resume?x=1", "https://example.invalid/forms/*") is True
    assert url_matches_pattern("https://other.invalid/forms/resume", "https://example.invalid/forms/*") is False

    # 3. Semantic anchor resolution refuses to guess on ambiguous (>1) or disabled elements!
    box = ElementBounds(x=10, y=10, width=80, height=30, center_x=50, center_y=25)
    snap = SnapshotPayload(
        snapshot_id="s1",
        target_id="T1",
        elements=[
            SnapshotElement(ref="@e1", role="button", name="提交", bounds=box),
            SnapshotElement(ref="@e2", role="button", name="提交", bounds=box),
            SnapshotElement(ref="@e3", role="button", name="已禁用按钮", bounds=box, disabled=True),
        ],
    )
    el_amb, reason_amb, cnt_amb = resolve_anchor_in_snapshot(snap, RecipeAnchor(role="button", name="提交"))
    assert el_amb is None and reason_amb == "anchor_ambiguous" and cnt_amb == 2

    el_nth, reason_nth, _ = resolve_anchor_in_snapshot(snap, RecipeAnchor(role="button", name="提交", nth=1))
    assert el_nth is not None and el_nth.ref == "@e2" and reason_nth == "ok"

    el_dis, reason_dis, _ = resolve_anchor_in_snapshot(snap, RecipeAnchor(role="button", name="已禁用按钮"))
    assert el_dis is None and reason_dis == "anchor_disabled"

    el_miss, reason_miss, _ = resolve_anchor_in_snapshot(snap, RecipeAnchor(role="button", name="不存在"))
    assert el_miss is None and reason_miss == "anchor_not_found"

    # 4. Store CRUD & auto variable extraction.
    store = RecipeStore(isolated_paths, clock=fake_clock)
    saved = store.save(_sample_recipe_dict())
    assert saved.variables == ["project_name"]
    assert saved.version == 1
    assert len(store.list_recipes()) == 1
    patched = store.patch_step("fill_project_form", 1, anchor={"role": "button", "name_contains": "保存"})
    assert patched.version == 2
    assert patched.steps[1].anchor is not None and patched.steps[1].anchor.name_contains == "保存"
    assert store.delete("fill_project_form") is True
    assert store.list_recipes() == []


async def test_recipe_never_hijacks_unrelated_pages_and_supports_dry_run(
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

        # Save a recipe restricted to a DIFFERENT site -> MUST fail closed with 0 clicks!
        wrong_site = _sample_recipe_dict(name="other_site_job", start_url_pattern="https://strict-portal.invalid/admin/*")
        r_save, c_save = await execute_cli_args(
            ["recipe", "save", "--stdin"], service=svc, stdin_text=json.dumps(wrong_site)
        )
        assert r_save.ok is True and c_save == 0

        fake_browser.received_commands.clear()
        r_mis, c_mis = await execute_cli_args(
            ["--fast", "recipe", "run", "other_site_job", "--var", "project_name=SecretProj"],
            service=svc,
        )
        assert r_mis.ok is False and c_mis == 13
        assert r_mis.error is not None
        assert r_mis.error.code == ErrorCode.RECIPE_PRECONDITION_MISMATCH.value
        assert r_mis.error.details.get("fallback_to_agent") is True
        # ZERO mouse/keyboard input events dispatched!
        assert all(not c["method"].startswith("Input.") for c in fake_browser.received_commands)

        # Save a recipe whose precondition anchor doesn't exist on the page -> 0 clicks!
        bad_anchor = _sample_recipe_dict(name="bad_precondition")
        bad_anchor["precondition_anchors"] = [{"role": "button", "name": "完全不存在的按钮"}]
        await svc.recipe_save(bad_anchor)
        fake_browser.received_commands.clear()
        r_mis2, c_mis2 = await execute_cli_args(
            ["--fast", "recipe", "run", "bad_precondition", "--var", "project_name=Test"],
            service=svc,
        )
        assert r_mis2.ok is False and c_mis2 == 13
        assert r_mis2.error is not None and r_mis2.error.code == ErrorCode.RECIPE_PRECONDITION_MISMATCH.value
        assert all(not c["method"].startswith("Input.") for c in fake_browser.received_commands)

        # Matching recipe with --dry-run validates everything with 0 clicks!
        await svc.recipe_save(_sample_recipe_dict(name="matching_recipe"))
        fake_browser.received_commands.clear()
        r_dry, c_dry = await execute_cli_args(
            ["--fast", "recipe", "run", "matching_recipe", "--var", "project_name=Test", "--dry-run"],
            service=svc,
        )
        assert r_dry.ok is True and c_dry == 0
        assert r_dry.data is not None and r_dry.data["preconditions_ok"] is True
        assert r_dry.data["first_step_anchor_ok"] is True
        assert all(not c["method"].startswith("Input.") for c in fake_browser.received_commands)


async def test_recipe_zero_token_replay_irreversible_guard_and_self_healing(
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

        # 1. Irreversible step guardrail stops BEFORE clicking final submit button by default.
        await svc.recipe_save(_sample_recipe_dict(name="safe_submit", include_irreversible=True))
        r_stop, c_stop = await execute_cli_args(
            ["--fast", "recipe", "run", "safe_submit", "--var", "project_name=TopSecret-9988"],
            service=svc,
        )
        assert r_stop.ok is True and c_stop == 0
        assert r_stop.data is not None
        assert r_stop.data["status"] == "awaiting_confirmation"
        assert r_stop.data["stopped_before_irreversible"] is True
        assert r_stop.data["completed_steps"] == 1
        assert r_stop.data["next_step_index"] == 1
        # Secret variable value MUST NEVER be echoed in JSON response!
        assert "TopSecret-9988" not in r_stop.model_dump_json()

        # Resuming explicitly with --start-step 1 --allow-irreversible finishes step 1 cleanly.
        r_fin, c_fin = await execute_cli_args(
            ["--fast", "recipe", "run", "safe_submit", "--start-step", "1", "--allow-irreversible"],
            service=svc,
        )
        assert r_fin.ok is True and c_fin == 0
        assert r_fin.data is not None and r_fin.data["status"] == "completed"

        # 2. Website redesign (broken button name on step 1) -> halts with needs_agent_heal -> patch -> resume!
        redesigned = _sample_recipe_dict(name="heal_demo")
        redesigned["steps"][1]["anchor"] = {"role": "button", "name": "旧版保存按钮"}
        await svc.recipe_save(redesigned)

        r_fail, c_fail = await execute_cli_args(
            ["--fast", "recipe", "run", "heal_demo", "--var", "project_name=HealTest"],
            service=svc,
        )
        assert r_fail.ok is False and c_fail == 11
        assert r_fail.error is not None
        assert r_fail.error.code == ErrorCode.RECIPE_STEP_FAILED.value
        assert r_fail.error.details["status"] == "needs_agent_heal"
        assert r_fail.error.details["failed_step_index"] == 1
        assert '@e1 button "保存简历"' in r_fail.error.details["current_snapshot_text"]

        # Patch broken step #1 and resume cleanly from step #1!
        r_patch, c_patch = await execute_cli_args(
            [
                "recipe",
                "patch",
                "heal_demo",
                "--step",
                "1",
                "--anchor-json",
                '{"role":"button","name":"保存简历"}',
            ],
            service=svc,
        )
        assert r_patch.ok is True and c_patch == 0

        r_resumed, c_resumed = await execute_cli_args(
            ["--fast", "recipe", "run", "heal_demo", "--start-step", "1"],
            service=svc,
        )
        assert r_resumed.ok is True and c_resumed == 0
        assert r_resumed.data is not None and r_resumed.data["status"] == "completed"


async def test_recipe_takeover_default_handoff_and_verify_auto_downgrade(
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
        await svc.recipe_save(_sample_recipe_dict(name="takeover_demo"))

        # --- Case A: Default `--after-takeover handoff` NEVER blindly continues after user resume ---
        await svc.pause(reason="user_clicked_browser")
        fake_browser.received_commands.clear()
        task_a = asyncio.create_task(
            execute_cli_args(
                [
                    "--fast",
                    "--on-pause",
                    "wait",
                    "--pause-wait-timeout",
                    "30",
                    "recipe",
                    "run",
                    "takeover_demo",
                    "--var",
                    "project_name=Alpha",
                ],
                service=svc,
            )
        )
        await asyncio.sleep(0.04)
        assert not task_a.done()
        await svc.resume()
        res_a, code_a = await task_a
        assert res_a.ok is True and code_a == 0
        assert res_a.meta.resumed_from_pause is True
        assert res_a.data is not None
        assert res_a.data["status"] == "interrupted_by_takeover"
        assert res_a.data["after_takeover_policy"] == "handoff"
        assert res_a.data["action_skipped_for_recheck"] is True
        assert res_a.data["current_snapshot"] is not None
        # ZERO blind Input events executed after user handed control back!
        assert all(not c["method"].startswith("Input.") for c in fake_browser.received_commands)

        # --- Case B: Opt-in `--after-takeover verify` with intact page continues 0-Token replay ---
        await svc.pause(reason="captcha_solved_in_place")
        task_b = asyncio.create_task(
            execute_cli_args(
                [
                    "--fast",
                    "--on-pause",
                    "wait",
                    "--pause-wait-timeout",
                    "30",
                    "recipe",
                    "run",
                    "takeover_demo",
                    "--var",
                    "project_name=Beta",
                    "--after-takeover",
                    "verify",
                ],
                service=svc,
            )
        )
        await asyncio.sleep(0.04)
        assert not task_b.done()
        await svc.resume()
        res_b, code_b = await task_b
        assert res_b.ok is True and code_b == 0
        assert res_b.meta.resumed_from_pause is True
        assert res_b.data is not None
        assert res_b.data["status"] == "completed"
        assert res_b.data["completed_steps"] == 2

        # --- Case C: Opt-in `--after-takeover verify` AUTO-DOWNGRADES to handoff when user disrupted page ---
        # Pause right before step 1 by simulating mid-run pause: first pause while active, then user navigates!
        await svc.pause(reason="user_changed_plan")
        task_c = asyncio.create_task(
            svc.recipe_run(
                "takeover_demo",
                variables={"project_name": "Gamma"},
                after_takeover="verify",
                fast=True,
                on_pause="wait",
                pause_wait_timeout=30.0,
            )
        )
        await asyncio.sleep(0.04)
        assert not task_c.done()
        # Simulate user navigating away to a totally different page & removing the form anchor!
        fake_browser.targets[0]["url"] = "https://example.invalid/totally-different-page"
        fake_browser.ax_nodes = [
            {"nodeId": "1", "ignored": False, "role": {"type": "role", "value": "RootWebArea"}, "name": {"type": "computedString", "value": "Other"}},
        ]
        fake_browser.received_commands.clear()
        await svc.resume()
        res_c = await task_c
        assert res_c.ok is True
        assert res_c.data is not None
        assert res_c.data["status"] == "interrupted_by_takeover"
        assert res_c.data["downgraded_from_verify"] is True
        assert res_c.data["action_skipped_for_recheck"] is True
        assert all(not c["method"].startswith("Input.") for c in fake_browser.received_commands)

        # Verify all 6 Stage 3 MCP recipe tools are registered.
        mcp_names = {t["name"] for t in get_tool_definitions()}
        assert {
            "browser_recipe_save",
            "browser_recipe_list",
            "browser_recipe_show",
            "browser_recipe_delete",
            "browser_recipe_patch_step",
            "browser_recipe_run",
        }.issubset(mcp_names)
