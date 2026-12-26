"""Stage 3 deterministic recipe session execution engine extracted from recipes.py."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import suppress
import random
import time
from typing import Any

from .actions import ActionExecutor
from .core.clock import Clock
from .core.human_input import is_fast_mode
from .core.pacing import gauss_delay
from .core.transport import RawCdpSession
from .core.window_host import ChromeWindowHost
from .errors import ControlBlockedError, ErrorCode, InvalidArgsError, OoneBrowserError
from .models import (
    ConfirmationPolicy,
    OwnershipMode,
    RecipeDefinition,
    RecipeStep,
    RecipeStepOutcome,
    RiskLevel,
    SnapshotElement,
    SnapshotPayload,
    WindowVisibilityState,
)
from .recipes import (
    classify_step_risk,
    remaining_steps_summary,
    render_recipe_template,
    resolve_anchor_in_snapshot,
    url_matches_pattern,
)
from .session_manager import read_sanitized_page_info
from .snapshot import capture_ax_snapshot, serialize_snapshot_output
from .state_store import ProfileStateStore


class _RecipeRunContext:
    __slots__ = (
        "session",
        "store",
        "host",
        "executor",
        "recipe",
        "profile",
        "fast",
        "visibility",
        "ownership",
        "clock",
        "rendered_texts",
        "skip_gates",
    )

    def __init__(
        self,
        *,
        session: RawCdpSession,
        store: ProfileStateStore,
        host: ChromeWindowHost,
        executor: ActionExecutor,
        recipe: RecipeDefinition,
        profile: str,
        fast: bool | None,
        visibility: WindowVisibilityState,
        ownership: OwnershipMode,
        clock: Clock | None,
        rendered_texts: dict[int, str],
        skip_gates: bool,
    ) -> None:
        self.session = session
        self.store = store
        self.host = host
        self.executor = executor
        self.recipe = recipe
        self.profile = profile
        self.fast = fast
        self.visibility = visibility
        self.ownership = ownership
        self.clock = clock
        self.rendered_texts = rendered_texts
        self.skip_gates = skip_gates


async def _enforce_preconditions(
    ctx: _RecipeRunContext,
    *,
    start_step: int,
    cur_url: str,
    page_count: int,
) -> None:
    if ctx.skip_gates:
        return
    entry_url_pattern = (
        ctx.recipe.steps[start_step].url_pattern
        if (start_step > 0 and ctx.recipe.steps[start_step].url_pattern)
        else ctx.recipe.start_url_pattern
    )
    if entry_url_pattern and not url_matches_pattern(cur_url, entry_url_pattern):
        raise OoneBrowserError(
            ErrorCode.RECIPE_PRECONDITION_MISMATCH,
            f"Current URL does not match recipe '{ctx.recipe.name}' URL gate '{entry_url_pattern}' "
            f"(start_step={start_step}). Aborting recipe with 0 clicks so Agent can handle this task normally.",
            recoverable=True,
            details={
                "recipe": ctx.recipe.name,
                "start_step": start_step,
                "fallback_to_agent": True,
                "reason": "start_url_mismatch" if start_step == 0 else "resume_url_mismatch",
                "expected_url_pattern": entry_url_pattern,
                "current_url": cur_url,
            },
        )
    if not ctx.recipe.precondition_anchors:
        return

    pre_snap = await capture_ax_snapshot(
        ctx.session,
        interactive_only=False,
        include_offscreen=True,
        page_tab_count=page_count,
        clock=ctx.clock,
    )
    ctx.store.save_snapshot(pre_snap)
    for a_idx, anc in enumerate(ctx.recipe.precondition_anchors):
        elem, reason, cnt = resolve_anchor_in_snapshot(pre_snap, anc)
        if elem is None:
            raise OoneBrowserError(
                ErrorCode.RECIPE_PRECONDITION_MISMATCH,
                f"Recipe '{ctx.recipe.name}' precondition anchor #{a_idx} failed ({reason}, start_step={start_step}). "
                "Aborting recipe with 0 clicks so Agent can handle this task normally.",
                recoverable=True,
                details={
                    "recipe": ctx.recipe.name,
                    "start_step": start_step,
                    "fallback_to_agent": True,
                    "reason": f"precondition_{reason}",
                    "precondition_index": a_idx,
                    "candidate_count": cnt,
                    "current_url": cur_url,
                    "current_snapshot_text": pre_snap.text,
                },
            )


async def _execute_dry_run(
    ctx: _RecipeRunContext,
    *,
    start_step: int,
    page_count: int,
    win_count: int,
) -> tuple[dict[str, Any], float, dict[str, Any] | None]:
    first_step = ctx.recipe.steps[start_step]
    first_anchor_ok = True
    first_anchor_reason = "no_anchor"
    first_ref: str | None = None

    if first_step.anchor is not None:
        check_offscreen = bool(first_step.include_offscreen or first_step.op == "assert_anchor")
        snap = await capture_ax_snapshot(
            ctx.session,
            interactive_only=(first_step.op != "assert_anchor"),
            include_offscreen=check_offscreen,
            page_tab_count=page_count,
            clock=ctx.clock,
        )
        ctx.store.save_snapshot(snap)
        el, reason, _cnt = resolve_anchor_in_snapshot(snap, first_step.anchor)
        if el is None and not check_offscreen:
            snap_off = await capture_ax_snapshot(
                ctx.session,
                interactive_only=True,
                include_offscreen=True,
                page_tab_count=page_count,
                clock=ctx.clock,
            )
            el_off, reason_off, _ = resolve_anchor_in_snapshot(snap_off, first_step.anchor)
            if el_off is not None:
                el, reason = el_off, "ok_offscreen_will_scroll"
            else:
                reason = reason_off
        first_anchor_ok = el is not None
        first_anchor_reason = reason
        first_ref = el.ref if el is not None else None

    return (
        {
            "recipe": ctx.recipe.name,
            "status": "dry_run_ok" if first_anchor_ok else "dry_run_anchor_mismatch",
            "dry_run": True,
            "preconditions_ok": not ctx.skip_gates,
            "gates_skipped": bool(ctx.skip_gates),
            "start_step": start_step,
            "total_steps": len(ctx.recipe.steps),
            "first_step_anchor_ok": first_anchor_ok,
            "first_step_anchor_reason": first_anchor_reason,
            "first_step_matched_ref": first_ref,
            "page_tab_count": page_count,
            "window_count": win_count,
        },
        0.0,
        None,
    )


def _evaluate_confirmation_gate(
    eff_policy: ConfirmationPolicy,
    step: RecipeStep,
    step_risk: RiskLevel,
) -> tuple[bool, bool]:
    """Return `(needs_confirm, high_risk_auto_allowed)` for a step under the active policy."""
    is_high = bool(step.irreversible or step_risk == "high")
    if eff_policy == "ask_all" and step_risk in {"medium", "high"}:
        return True, False
    if eff_policy == "by_risk" and is_high:
        return True, False
    if eff_policy == "allow_all" and is_high:
        return False, True
    return False, False


async def _build_confirmation_pause(
    ctx: _RecipeRunContext,
    *,
    step: RecipeStep,
    idx: int,
    eff_policy: ConfirmationPolicy,
    step_risk: RiskLevel,
    risk_reason: str,
    outcomes: list[RecipeStepOutcome],
    all_new_tabs: list[str],
    total_paced_wait: float,
    last_pacing: dict[str, Any] | None,
) -> tuple[dict[str, Any], float, dict[str, Any] | None]:
    snap = await capture_ax_snapshot(
        ctx.session,
        interactive_only=True,
        include_offscreen=step.include_offscreen,
        page_tab_count=len(await ctx.session.get_page_targets()),
        clock=ctx.clock,
    )
    ctx.store.save_snapshot(snap)
    return (
        {
            "recipe": ctx.recipe.name,
            "status": "awaiting_confirmation",
            "confirmation_policy": eff_policy,
            "risk_level": step_risk,
            "risk_reason": risk_reason,
            "stopped_before_irreversible": bool(step.irreversible or step_risk == "high"),
            "gates_skipped": bool(ctx.skip_gates),
            "next_step_index": idx,
            "completed_steps": len(outcomes),
            "total_steps": len(ctx.recipe.steps),
            "results": [o.model_dump() for o in outcomes],
            "remaining_steps": remaining_steps_summary(ctx.recipe, idx),
            "current_snapshot": serialize_snapshot_output(snap, include_elements=False),
            "page_tab_count": len(await ctx.session.get_page_targets()),
            "window_count": await ctx.host.async_count_visible_windows(session=ctx.session),
            "new_tabs_opened": all_new_tabs,
        },
        round(total_paced_wait, 3),
        last_pacing,
    )


async def _try_scroll_offscreen_anchor(
    ctx: _RecipeRunContext,
    *,
    step: RecipeStep,
    interactive_only: bool,
    page_tab_count: int,
) -> bool:
    assert step.anchor is not None
    snap_off = await capture_ax_snapshot(
        ctx.session,
        interactive_only=interactive_only,
        include_offscreen=True,
        page_tab_count=page_tab_count,
        clock=ctx.clock,
    )
    off_el, _off_reason, _off_cnt = resolve_anchor_in_snapshot(snap_off, step.anchor)
    if off_el is None:
        return False
    vp_h = float(snap_off.viewport.height or 720.0)
    dy_clamped = max(-650.0, min(650.0, off_el.bounds.center_y - (vp_h * 0.45)))
    if abs(dy_clamped) < 20.0:
        return False
    await ctx.executor.scroll(
        ctx.session,
        ctx.store,
        profile=ctx.profile,
        delta_y=dy_clamped,
        pace="none",
        fast=ctx.fast,
        visibility=ctx.visibility,
        ownership=ctx.ownership,
    )
    return True


async def _resolve_step_anchor(
    ctx: _RecipeRunContext,
    *,
    step: RecipeStep,
    idx: int,
    page_tab_count: int,
    pre_url: str,
    outcomes: list[RecipeStepOutcome],
) -> SnapshotElement:
    assert step.anchor is not None
    interactive_only = step.op != "assert_anchor"
    want_offscreen = bool(step.include_offscreen or step.op == "assert_anchor")
    max_wait_s = 0.0 if is_fast_mode(ctx.fast) else max(0.0, float(step.wait_for_anchor_seconds))
    poll_deadline = time.monotonic() + max_wait_s
    scrolled_attempts = 0
    anchor_reason = "anchor_not_found"
    cand_count = 0
    last_snap: SnapshotPayload | None = None

    while True:
        last_snap = await capture_ax_snapshot(
            ctx.session,
            interactive_only=interactive_only,
            include_offscreen=want_offscreen,
            page_tab_count=page_tab_count,
            clock=ctx.clock,
        )
        ctx.store.save_snapshot(last_snap)
        matched_el, anchor_reason, cand_count = resolve_anchor_in_snapshot(last_snap, step.anchor)
        if matched_el is not None:
            return matched_el

        if not want_offscreen and anchor_reason == "anchor_not_found" and scrolled_attempts < 2:
            if await _try_scroll_offscreen_anchor(
                ctx, step=step, interactive_only=interactive_only, page_tab_count=page_tab_count
            ):
                scrolled_attempts += 1
                continue

        if anchor_reason in {"anchor_not_found", "anchor_disabled"} and time.monotonic() < poll_deadline:
            if ctx.executor._control_gate is not None:  # noqa: SLF001
                from .hooks import enforce_control_gate

                await enforce_control_gate(
                    ctx.executor._control_gate,  # noqa: SLF001
                    profile=ctx.profile,
                    command="recipe",
                )
            await asyncio.sleep(0.28)
            continue
        break

    raise OoneBrowserError(
        ErrorCode.RECIPE_STEP_FAILED,
        f"Recipe '{ctx.recipe.name}' step #{idx} ({step.label or step.op}) failed anchor lookup: "
        f"{anchor_reason} (candidates={cand_count}). Stopping safely for Agent self-healing.",
        recoverable=True,
        details={
            "recipe": ctx.recipe.name,
            "status": "needs_agent_heal",
            "failed_step_index": idx,
            "anchor_reason": anchor_reason,
            "candidate_count": cand_count,
            "expected_anchor": step.anchor.model_dump(),
            "completed_steps": len(outcomes),
            "total_steps": len(ctx.recipe.steps),
            "partial_results": [o.model_dump() for o in outcomes],
            "remaining_steps": remaining_steps_summary(ctx.recipe, idx),
            "current_url": pre_url,
            "current_snapshot_text": last_snap.text if last_snap is not None else "",
            "heal_hint": (
                f"Inspect current_snapshot_text, handle any popup or layout change, "
                f"update step #{idx} via `oone-browser recipe patch {ctx.recipe.name} --step {idx} ...`, "
                f"then resume via `--start-step {idx}` (or `{idx + 1}` if already performed)."
            ),
        },
    )


async def _dispatch_recipe_step(
    ctx: _RecipeRunContext,
    *,
    step: RecipeStep,
    idx: int,
    matched_el: SnapshotElement | None,
    outcomes: list[RecipeStepOutcome],
) -> tuple[dict[str, Any], float, dict[str, Any] | None]:
    if step.op == "assert_anchor":
        assert matched_el is not None
        return {"asserted": True, "ref": matched_el.ref, "name": matched_el.name}, 0.0, None
    if step.op == "assert_url":
        assert step.url_pattern is not None
        now_url = str((await read_sanitized_page_info(ctx.session)).get("url") or "")
        if not url_matches_pattern(now_url, step.url_pattern):
            raise OoneBrowserError(
                ErrorCode.RECIPE_STEP_FAILED,
                f"Recipe '{ctx.recipe.name}' step #{idx} assert_url mismatch: expected '{step.url_pattern}', got '{now_url}'.",
                recoverable=True,
                details={
                    "recipe": ctx.recipe.name,
                    "status": "needs_agent_heal",
                    "failed_step_index": idx,
                    "anchor_reason": "url_assertion_failed",
                    "expected_url_pattern": step.url_pattern,
                    "current_url": now_url,
                    "completed_steps": len(outcomes),
                    "total_steps": len(ctx.recipe.steps),
                    "partial_results": [o.model_dump() for o in outcomes],
                    "remaining_steps": remaining_steps_summary(ctx.recipe, idx),
                },
            )
        return {"asserted_url": now_url}, 0.0, None
    if step.op == "click":
        assert matched_el is not None
        return await ctx.executor.click(
            ctx.session,
            ctx.store,
            profile=ctx.profile,
            ref=matched_el.ref,
            button=step.button,
            click_count=step.click_count,
            jitter=True,
            pace=step.pace,
            fast=ctx.fast,
            visibility=ctx.visibility,
            ownership=ctx.ownership,
        )
    if step.op == "type":
        return await ctx.executor.type_text(
            ctx.session,
            ctx.store,
            profile=ctx.profile,
            text=ctx.rendered_texts[idx],
            ref=matched_el.ref if matched_el is not None else None,
            clear_first=step.clear_first,
            newline_mode=step.newline_mode,
            pace=step.pace,
            fast=ctx.fast,
            visibility=ctx.visibility,
            ownership=ctx.ownership,
        )
    if step.op == "key":
        assert step.key is not None
        return await ctx.executor.press_key(
            ctx.session,
            ctx.store,
            profile=ctx.profile,
            key=step.key,
            modifiers=step.modifiers,
            pace=step.pace,
            fast=ctx.fast,
            visibility=ctx.visibility,
            ownership=ctx.ownership,
        )
    if step.op == "scroll":
        assert step.delta_y is not None
        return await ctx.executor.scroll(
            ctx.session,
            ctx.store,
            profile=ctx.profile,
            delta_y=step.delta_y,
            ref=matched_el.ref if matched_el is not None else None,
            steps=step.steps,
            pace=step.pace,
            fast=ctx.fast,
            visibility=ctx.visibility,
            ownership=ctx.ownership,
        )
    if step.op == "wait":
        data = await ctx.executor.wait(ctx.store, profile=ctx.profile, seconds=step.seconds, fast=ctx.fast)
        return data, float(data.get("slept_seconds") or 0.0), None
    return {}, 0.0, None


async def execute_recipe_on_session(
    session: RawCdpSession,
    store: ProfileStateStore,
    host: ChromeWindowHost,
    executor: ActionExecutor,
    recipe: RecipeDefinition,
    *,
    profile: str,
    variables: Mapping[str, str] | None = None,
    start_step: int = 0,
    stop_before_irreversible: bool = True,
    confirmation_policy: ConfirmationPolicy = "by_risk",
    skip_gates: bool = False,
    dry_run: bool = False,
    fast: bool | None = None,
    visibility: WindowVisibilityState = "unknown",
    ownership: OwnershipMode = "none",
    clock: Clock | None = None,
    on_overlay_label: Callable[[str], None] | None = None,
) -> tuple[dict[str, Any], float, dict[str, Any] | None]:
    """Execute a validated recipe with 0 LLM tokens, strict preconditions, and safe pause/heal handoffs."""
    if start_step < 0 or start_step >= len(recipe.steps):
        raise InvalidArgsError(
            f"--start-step {start_step} out of range for recipe '{recipe.name}' ({len(recipe.steps)} steps)."
        )

    vars_map = dict(variables or {})
    rendered_texts = {
        idx: render_recipe_template(st.text_template, vars_map)
        for idx, st in enumerate(recipe.steps)
        if idx >= start_step and st.op == "type" and st.text_template is not None
    }
    ctx = _RecipeRunContext(
        session=session,
        store=store,
        host=host,
        executor=executor,
        recipe=recipe,
        profile=profile,
        fast=fast,
        visibility=visibility,
        ownership=ownership,
        clock=clock,
        rendered_texts=rendered_texts,
        skip_gates=skip_gates,
    )

    page_count = len(await session.get_page_targets())
    win_count = await host.async_count_visible_windows(session=session)
    cur_url = str((await read_sanitized_page_info(session)).get("url") or "")
    await _enforce_preconditions(ctx, start_step=start_step, cur_url=cur_url, page_count=page_count)
    if dry_run:
        return await _execute_dry_run(ctx, start_step=start_step, page_count=page_count, win_count=win_count)

    outcomes: list[RecipeStepOutcome] = []
    total_paced_wait = 0.0
    last_pacing: dict[str, Any] | None = None
    all_new_tabs: list[str] = []
    eff_policy: ConfirmationPolicy = (
        "allow_all" if (not stop_before_irreversible and confirmation_policy == "by_risk") else confirmation_policy
    )
    high_risk_auto_allowed = False
    eff_fast_replay = is_fast_mode(fast)
    jitter_rng = getattr(executor, "_rng", None) or random

    for idx in range(start_step, len(recipe.steps)):
        step = recipe.steps[idx]
        step_t0 = time.monotonic()

        if idx > start_step and not eff_fast_replay:
            step_jitter = round(gauss_delay(0.12, 0.42, rng=jitter_rng), 3)
            await asyncio.sleep(step_jitter)
            total_paced_wait += step_jitter

        step_risk, risk_reason = classify_step_risk(step)
        needs_confirm, auto_high = _evaluate_confirmation_gate(eff_policy, step, step_risk)
        high_risk_auto_allowed = high_risk_auto_allowed or auto_high
        if needs_confirm:
            return await _build_confirmation_pause(
                ctx,
                step=step,
                idx=idx,
                eff_policy=eff_policy,
                step_risk=step_risk,
                risk_reason=risk_reason,
                outcomes=outcomes,
                all_new_tabs=all_new_tabs,
                total_paced_wait=total_paced_wait,
                last_pacing=last_pacing,
            )

        if on_overlay_label is not None:
            with suppress(Exception):
                on_overlay_label(f"配方 [{idx + 1}/{len(recipe.steps)}] {step.label or step.op}")

        pre_targets = await session.get_page_targets()
        pre_info = await read_sanitized_page_info(session)
        before_page = {
            "target_id": str(session.tab_id or ""),
            "url": str(pre_info.get("url") or ""),
            "title": str(pre_info.get("title") or ""),
            "page_tab_count": len(pre_targets),
        }

        try:
            matched_el = (
                await _resolve_step_anchor(
                    ctx,
                    step=step,
                    idx=idx,
                    page_tab_count=len(pre_targets),
                    pre_url=before_page["url"],
                    outcomes=outcomes,
                )
                if step.anchor is not None
                else None
            )
            step_data, pw, pi = await _dispatch_recipe_step(
                ctx, step=step, idx=idx, matched_el=matched_el, outcomes=outcomes
            )
            total_paced_wait += pw
            if pi is not None:
                last_pacing = pi
            all_new_tabs.extend(step_data.get("new_tabs_opened") or ())
            outcomes.append(
                RecipeStepOutcome(
                    index=idx,
                    op=step.op,
                    label=step.label,
                    ok=True,
                    matched_ref=matched_el.ref if matched_el is not None else None,
                    data=step_data,
                    elapsed_ms=int((time.monotonic() - step_t0) * 1000),
                )
            )
        except ControlBlockedError as pause_exc:
            pause_exc.details.update(
                {
                    "recipe": recipe.name,
                    "interrupted_step_index": idx,
                    "completed_steps": len(outcomes),
                    "total_steps": len(recipe.steps),
                    "partial_results": [o.model_dump() for o in outcomes],
                    "remaining_steps": remaining_steps_summary(recipe, idx),
                    "before_takeover_page": before_page,
                }
            )
            raise

    return (
        {
            "recipe": recipe.name,
            "status": "completed",
            "zero_token_replay": True,
            "confirmation_policy": eff_policy,
            "high_risk_auto_allowed": high_risk_auto_allowed,
            "gates_skipped": bool(skip_gates),
            "start_step": start_step,
            "completed_steps": len(outcomes),
            "total_steps": len(recipe.steps),
            "results": [o.model_dump() for o in outcomes],
            "page_tab_count": len(await session.get_page_targets()),
            "window_count": await host.async_count_visible_windows(session=session),
            "new_tabs_opened": all_new_tabs,
        },
        round(total_paced_wait, 3),
        last_pacing,
    )
