"""Standalone Stage 3 recipe workflow orchestration extracted from BrowserService.

Owns the zero-token replay loop, manual-takeover zero-token pause/resume handoff,
post-takeover fresh AX snapshot capture, 4-way invariance verification, and envelope assembly.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from .core.redaction import redact_mapping, redact_text
from .errors import ControlBlockedError, ErrorCode, OoneBrowserError
from .hooks import enforce_control_gate
from .models import (
    AfterTakeoverPolicy,
    CommandMeta,
    CommandResponse,
    ConfirmationPolicy,
    DialogPolicy,
    ErrorPayload,
    OwnershipMode,
    PauseBehavior,
    WindowVisibilityState,
)
from .recipes import (
    check_takeover_invariance,
    execute_recipe_on_session,
    url_origin_and_path,
)
from .session_manager import read_sanitized_page_info
from .snapshot import capture_ax_snapshot, serialize_snapshot_output

if TYPE_CHECKING:
    from .service import BrowserService


async def run_recipe_workflow(
    service: BrowserService,
    name: str,
    *,
    variables: dict[str, str] | None = None,
    start_step: int = 0,
    after_takeover: AfterTakeoverPolicy = "handoff",
    stop_before_irreversible: bool = True,
    confirmation_policy: ConfirmationPolicy = "by_risk",
    skip_gates: bool = False,
    dry_run: bool = False,
    fast: bool | None = None,
    profile: str = "default",
    cdp_http: str | None = None,
    port: int | None = None,
    on_pause: PauseBehavior = "wait",
    pause_wait_timeout: float = 600.0,
    dialog_policy: DialogPolicy | None = None,
) -> CommandResponse:
    """Execute a validated fixed-workflow recipe with 0 LLM tokens and safe takeover handling.

    Default `after_takeover="handoff"` NEVER blindly resumes old steps after user intervention:
    it waits silently (0 tokens) until the user hands control back, then returns page diff,
    fresh compact AX snapshot, completed steps, and remaining steps for Agent reassessment.
    Opt-in `after_takeover="verify"` continues ONLY when strict 4-way invariance holds
    (same tab, same URL origin+path, next step non-irreversible, next anchor uniquely present
    and enabled) — otherwise automatically downgrades to `handoff`.
    """
    started = time.monotonic()
    visibility: WindowVisibilityState = "unknown"
    ownership: OwnershipMode = "none"
    resumed_any = False

    try:
        service._paths.ensure_profile_dirs(profile)
        recipe = service._recipes.load(name)
        current_start = int(start_step)
        prior_results: list[dict[str, Any]] = []
        total_paced = 0.0
        last_pacing: dict[str, Any] | None = None
        all_new_tabs: list[str] = []

        while True:
            try:
                async with service._make_lock(profile).acquire():
                    pre_store = service.get_store(profile)
                    # Check if already paused before acquiring CDP session.
                    try:
                        await enforce_control_gate(
                            service._control_gate_for(pre_store),
                            profile=profile,
                            command="recipe",
                        )
                    except ControlBlockedError as pre_pause:
                        pre_pause.details.setdefault("recipe", recipe.name)
                        pre_pause.details.setdefault("interrupted_step_index", current_start)
                        pre_pause.details.setdefault("completed_steps", len(prior_results))
                        pre_pause.details.setdefault("total_steps", len(recipe.steps))
                        pre_pause.details.setdefault("partial_results", [])
                        pre_pause.details.setdefault(
                            "remaining_steps",
                            [
                                {
                                    "index": i,
                                    "op": s.op,
                                    "label": s.label,
                                    "irreversible": s.irreversible,
                                    "anchor": s.anchor.model_dump() if s.anchor else None,
                                }
                                for i, s in enumerate(recipe.steps[current_start:], start=current_start)
                            ],
                        )
                        raise

                    async with service._sessions.attached_session(
                        profile=profile,
                        cdp_http=cdp_http,
                        port=port,
                        dialog_policy=dialog_policy,
                    ) as (store, _state, host, session, own):
                        service._overlay.notify_lease(profile, active=True, waiting=False, ttl_seconds=90.0)
                        try:
                            ownership = own
                            visibility = await host.async_get_window_visibility_state(session=session)
                            executor = service._make_executor(store, profile=profile)
                            data, pw, pi = await execute_recipe_on_session(
                                session,
                                store,
                                host,
                                executor,
                                recipe,
                                profile=profile,
                                variables=variables,
                                start_step=current_start,
                                stop_before_irreversible=stop_before_irreversible,
                                confirmation_policy=confirmation_policy,
                                skip_gates=skip_gates,
                                dry_run=dry_run,
                                fast=fast,
                                visibility=visibility,
                                ownership=own,
                                clock=service._clock,
                                on_overlay_label=lambda lbl: service._overlay.notify_action(
                                    profile, "recipe", label=lbl
                                ),
                            )
                            service._record_session_flags(data, session)
                        finally:
                            service._overlay.notify_lease(profile, active=False, waiting=False, hold_seconds=4.0)
                        total_paced += pw
                        if pi is not None:
                            last_pacing = pi
                        all_new_tabs.extend(data.get("new_tabs_opened") or ())
                        if prior_results and isinstance(data.get("results"), list):
                            merged = prior_results + list(data["results"])
                            data["results"] = merged
                            data["completed_steps"] = len(merged)
                        data["after_takeover_policy"] = after_takeover
                        data["resumed_from_pause"] = resumed_any
                        data["new_tabs_opened"] = all_new_tabs
                        final_data = data
                        break
            except ControlBlockedError as pause_exc:
                if pause_exc.code != ErrorCode.EXECUTION_PAUSED or on_pause != "wait":
                    raise

                # Lock and CDP session are released! Wait with 0 tokens until user clicks [交回 Agent].
                interrupted_idx = int(pause_exc.details.get("interrupted_step_index", current_start))
                step_partials = list(pause_exc.details.get("partial_results") or [])
                prior_results.extend(step_partials)
                before_page = dict(pause_exc.details.get("before_takeover_page") or {})
                remaining_steps = list(pause_exc.details.get("remaining_steps") or [])

                wait_data, visibility, ownership = await service._wait_until_resumed_unlocked(
                    profile=profile,
                    cdp_http=cdp_http,
                    port=port,
                    timeout=pause_wait_timeout,
                )
                if not wait_data.get("resumed"):
                    cur_page = wait_data.get("current_page") or {}
                    final_data = {
                        "recipe": recipe.name,
                        "status": "still_paused",
                        "after_takeover_policy": after_takeover,
                        "paused_and_resumed": False,
                        "still_paused": True,
                        "action_skipped_for_recheck": True,
                        "pause_reason": redact_text(pause_exc.message),
                        "waited_seconds": wait_data.get("waited_seconds", 0.0),
                        "interrupted_step_index": interrupted_idx,
                        "completed_steps": len(prior_results),
                        "total_steps": len(recipe.steps),
                        "results": prior_results,
                        "remaining_steps": remaining_steps,
                        "page_tab_count": int(cur_page.get("page_tab_count") or 0),
                        "window_count": int(cur_page.get("window_count") or 0),
                        "current_page": cur_page,
                    }
                    break

                resumed_any = True
                # Inspect fresh post-takeover page & compact AX snapshot before deciding!
                after_page: dict[str, Any] = dict(wait_data.get("current_page") or {})
                fresh_snap = None
                async with service._make_lock(profile).acquire():
                    try:
                        store_post, _st_post, host_post, sess_post, own_post = (
                            await service._sessions.open_attached_session(
                                profile=profile,
                                cdp_http=cdp_http,
                                port=port,
                            )
                        )
                        ownership = own_post
                        try:
                            visibility = await host_post.async_get_window_visibility_state(session=sess_post)
                            post_targets = await sess_post.get_page_targets()
                            post_info = await read_sanitized_page_info(sess_post)
                            post_wins = await host_post.async_count_visible_windows(session=sess_post)
                            after_page = {
                                "target_id": str(sess_post.tab_id or ""),
                                "url": str(post_info.get("url") or ""),
                                "title": str(post_info.get("title") or ""),
                                "viewport": post_info.get("viewport"),
                                "page_tab_count": len(post_targets),
                                "window_count": post_wins,
                            }
                            fresh_snap = await capture_ax_snapshot(
                                sess_post,
                                interactive_only=True,
                                page_tab_count=len(post_targets),
                                clock=service._clock,
                            )
                            store_post.save_snapshot(fresh_snap)
                        finally:
                            await sess_post.close()
                    except Exception:
                        fresh_snap = None

                page_changed = False
                if before_page:
                    if (
                        before_page.get("target_id")
                        and after_page.get("target_id")
                        and before_page.get("target_id") != after_page.get("target_id")
                    ):
                        page_changed = True
                    elif (
                        before_page.get("url")
                        and after_page.get("url")
                        and url_origin_and_path(str(before_page["url"]))
                        != url_origin_and_path(str(after_page["url"]))
                    ):
                        page_changed = True
                    elif (
                        int(before_page.get("page_tab_count") or 0) > 0
                        and int(after_page.get("page_tab_count") or 0)
                        != int(before_page.get("page_tab_count") or 0)
                    ):
                        page_changed = True

                # Opt-in `verify` policy: continue ONLY if strict 4-way invariance holds!
                next_step = (
                    recipe.steps[interrupted_idx]
                    if 0 <= interrupted_idx < len(recipe.steps)
                    else None
                )
                downgraded_reason = ""
                if after_takeover == "verify":
                    inv_ok, inv_reason = check_takeover_invariance(
                        before_page=before_page,
                        after_page=after_page,
                        fresh_snapshot=fresh_snap,
                        next_step=next_step,
                    )
                    if inv_ok:
                        current_start = interrupted_idx
                        continue
                    downgraded_reason = inv_reason

                # Default `handoff` (or auto-downgraded from `verify`): ZERO blind clicks!
                final_data = {
                    "recipe": recipe.name,
                    "status": "interrupted_by_takeover",
                    "after_takeover_policy": after_takeover,
                    "downgraded_from_verify": bool(downgraded_reason),
                    "invariance_failure_reason": downgraded_reason,
                    "paused_and_resumed": True,
                    "still_paused": False,
                    "action_skipped_for_recheck": True,
                    "pause_reason": redact_text(pause_exc.message),
                    "waited_seconds": wait_data.get("waited_seconds", 0.0),
                    "interrupted_step_index": interrupted_idx,
                    "completed_steps": len(prior_results),
                    "total_steps": len(recipe.steps),
                    "results": prior_results,
                    "remaining_steps": remaining_steps,
                    "page_changed_during_takeover": page_changed,
                    "before_takeover_page": before_page,
                    "current_page": after_page,
                    "current_snapshot": (
                        serialize_snapshot_output(fresh_snap, include_elements=False)
                        if fresh_snap is not None
                        else None
                    ),
                    "page_tab_count": int(after_page.get("page_tab_count") or 0),
                    "window_count": int(after_page.get("window_count") or 0),
                    "recommended_action": "agent_reassess_before_continuing",
                }
                break

        elapsed_ms = int((time.monotonic() - started) * 1000)
        state = service.get_store(profile).load_state()
        consecutive = (
            int(last_pacing["consecutive_actions"])
            if last_pacing and "consecutive_actions" in last_pacing
            else state.pacing.consecutive_actions
        )
        next_cd = (
            float(last_pacing["next_recommended_cooldown_seconds"])
            if last_pacing and "next_recommended_cooldown_seconds" in last_pacing
            else state.pacing.next_recommended_cooldown_seconds
        )
        rec_dialogs = list(final_data.pop("_dialogs_handled", None) or ())
        rec_mw_fb = bool(final_data.pop("_main_world_fallback", False))
        meta = CommandMeta(
            visibility=visibility,
            ownership=ownership,
            paced_wait_seconds=round(float(total_paced), 3),
            consecutive_actions=consecutive,
            next_recommended_cooldown_seconds=round(float(next_cd), 2),
            elapsed_ms=elapsed_ms,
            page_tab_count=int(final_data.get("page_tab_count") or 0),
            window_count=int(final_data.get("window_count") or 0),
            new_tabs_opened=[str(t) for t in final_data.get("new_tabs_opened") or ()],
            resumed_from_pause=resumed_any,
            main_world_fallback=rec_mw_fb,
            dialogs_handled=rec_dialogs,
        )
        return CommandResponse(
            ok=True,
            command="recipe",
            profile=profile,
            data=final_data,
            meta=meta,
            error=None,
        )
    except OoneBrowserError as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        safe_details = redact_mapping(exc.details)
        return CommandResponse(
            ok=False,
            command="recipe",
            profile=profile,
            data=None,
            meta=CommandMeta(visibility=visibility, ownership=ownership, elapsed_ms=elapsed_ms),
            error=ErrorPayload(
                code=exc.code.value,
                message=redact_text(exc.message),
                recoverable=exc.recoverable,
                details=safe_details if isinstance(safe_details, dict) else {},
            ),
        )
    except Exception as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return CommandResponse(
            ok=False,
            command="recipe",
            profile=profile,
            data=None,
            meta=CommandMeta(visibility=visibility, ownership=ownership, elapsed_ms=elapsed_ms),
            error=ErrorPayload(
                code=ErrorCode.INTERNAL_ERROR.value,
                message=redact_text(f"{type(exc).__name__}: {exc}"),
                recoverable=False,
                details={},
            ),
        )
