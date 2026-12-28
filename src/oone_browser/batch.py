"""Single-process multi-step batch executor reusing one CDP session and one profile lock."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
import json
from pathlib import Path
import re
import time
from typing import Any

from pydantic import ValidationError

from .actions import ActionExecutor
from .core.clock import Clock, DEFAULT_CLOCK
from .core.redaction import redact_mapping, redact_text
from .core.transport import RawCdpSession
from .core.window_host import ChromeWindowHost
from .errors import ControlBlockedError, ErrorCode, InvalidArgsError, OoneBrowserError, TargetNotFoundError
from .file_transfer import upload_files_on_session
from .models import (
    BatchStep,
    BatchStepResult,
    ErrorPayload,
    OwnershipMode,
    RecipeAnchor,
    SnapshotElement,
    WindowVisibilityState,
)
from .page_read import assert_page_text, read_page_text, wait_for_page_text
from .recipes import resolve_anchor_in_snapshot, validate_anchor_has_selector
from .screenshot import capture_screenshot
from .session_manager import read_sanitized_page_info
from .snapshot import capture_ax_snapshot, normalize_ref_token, serialize_snapshot_output
from .state_store import ProfileStateStore


def parse_batch_steps(
    raw: str | Sequence[dict[str, Any] | BatchStep],
) -> list[BatchStep]:
    """Parse and validate a JSON string or sequence of batch step dicts into `BatchStep` objects."""
    items: Any = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise InvalidArgsError("Batch payload must be a non-empty JSON array or object with 'steps'.")
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise InvalidArgsError(f"Invalid batch JSON: {exc}") from exc
        if isinstance(parsed, dict) and isinstance(parsed.get("steps"), list):
            items = parsed["steps"]
        elif isinstance(parsed, list):
            items = parsed
        else:
            raise InvalidArgsError("Batch JSON must be a list of step objects or {'steps': [...]}.")

    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)) or len(items) == 0:
        raise InvalidArgsError("Batch must contain at least one step.")
    if len(items) > 100:
        raise InvalidArgsError(f"Batch exceeds maximum of 100 steps (got {len(items)}).")

    validated: list[BatchStep] = []
    for idx, entry in enumerate(items):
        if isinstance(entry, BatchStep):
            validated.append(entry)
            continue
        if not isinstance(entry, dict):
            raise InvalidArgsError(f"Batch step #{idx} must be a JSON object.")
        try:
            validated.append(BatchStep.model_validate(entry))
        except ValidationError as exc:
            first_err = exc.errors()[0]
            loc_str = ".".join(str(p) for p in (first_err.get("loc") or ()))
            field_note = f" field '{loc_str}'" if loc_str else ""
            raise InvalidArgsError(
                f"Invalid batch step #{idx}{field_note}: {first_err.get('msg', str(exc))}",
                details={"step_index": idx, "field": loc_str},
            ) from exc
    return validated


async def _resolve_batch_match_element(
    session: RawCdpSession,
    store: ProfileStateStore,
    anchor: RecipeAnchor,
    *,
    include_offscreen: bool,
    max_elements: int,
    wait_seconds: float,
    clock: Clock,
) -> SnapshotElement:
    """Resolve a semantic `match` anchor in-batch, polling briefly for newly revealed controls."""
    validate_anchor_has_selector(anchor, context="batch step match")
    budget = max(0.0, float(wait_seconds))
    deadline = float(clock.monotonic()) + budget
    wall_elapsed = 0.0
    last_reason = "anchor_not_found"
    last_count = 0

    while True:
        pages = await session.get_page_targets()
        snap = await capture_ax_snapshot(
            session,
            interactive_only=True,
            include_offscreen=include_offscreen,
            max_elements=max_elements,
            page_tab_count=len(pages),
            clock=clock,
        )
        store.save_snapshot(snap)
        elem, reason, count = resolve_anchor_in_snapshot(snap, anchor)
        if elem is not None:
            return elem
        last_reason = reason
        last_count = count
        if reason in {"anchor_ambiguous", "anchor_disabled"} or budget <= 0.0:
            break
        if float(clock.monotonic()) >= deadline or wall_elapsed >= budget:
            break
        before = float(clock.monotonic())
        await asyncio.sleep(0.18)
        if float(clock.monotonic()) <= before:
            wall_elapsed += 0.18

    raise TargetNotFoundError(
        f"Semantic match failed ({last_reason}, matches={last_count}) for {anchor.model_dump(exclude_defaults=True)}.",
        code=ErrorCode.STALE_TARGET,
        details={
            "reason": last_reason,
            "match_count": last_count,
            "match": anchor.model_dump(exclude_defaults=True),
        },
    )


async def _resolve_step_match(
    step: BatchStep,
    session: RawCdpSession,
    store: ProfileStateStore,
    clock: Clock,
) -> tuple[str | None, str]:
    if step.match is None:
        return step.ref, ""
    if step.ref is not None or step.x is not None or step.y is not None:
        raise InvalidArgsError(f"Batch {step.op}: provide only one of `match`, `ref`, or `(x, y)`.")
    matched = await _resolve_batch_match_element(
        session,
        store,
        step.match,
        include_offscreen=step.include_offscreen,
        max_elements=step.max_elements,
        wait_seconds=float(step.timeout if step.timeout is not None else 2.0),
        clock=clock,
    )
    return matched.ref, matched.name


class _BatchRunContext:
    """Shared execution context passed to per-operation batch step handlers."""

    __slots__ = (
        "session",
        "store",
        "host",
        "executor",
        "screenshots_dir",
        "profile",
        "fast",
        "visibility",
        "ownership",
        "clock",
    )

    def __init__(
        self,
        *,
        session: RawCdpSession,
        store: ProfileStateStore,
        host: ChromeWindowHost,
        executor: ActionExecutor,
        screenshots_dir: Path,
        profile: str,
        fast: bool | None,
        visibility: WindowVisibilityState,
        ownership: OwnershipMode,
        clock: Clock,
    ) -> None:
        self.session = session
        self.store = store
        self.host = host
        self.executor = executor
        self.screenshots_dir = screenshots_dir
        self.profile = profile
        self.fast = fast
        self.visibility = visibility
        self.ownership = ownership
        self.clock = clock


_StepOutcome = tuple[dict[str, Any], float, dict[str, Any] | None]


async def _op_snapshot(ctx: _BatchRunContext, step: BatchStep, _idx: int) -> _StepOutcome:
    pages = await ctx.session.get_page_targets()
    prev_snap = ctx.store.load_snapshot_by_id(step.since, target_id=ctx.session.tab_id) if step.since else None
    snap = await capture_ax_snapshot(
        ctx.session,
        interactive_only=step.interactive_only,
        include_offscreen=step.include_offscreen,
        max_elements=step.max_elements,
        page_tab_count=len(pages),
        clock=ctx.clock,
        previous_snapshot=prev_snap,
        region=step.region if step.region is not None else step.clip,
        selector=step.selector,
    )
    ctx.store.save_snapshot(snap)
    data = serialize_snapshot_output(
        snap,
        include_elements=step.include_elements,
        previous_snapshot=prev_snap,
        since_requested=step.since,
    )
    return data, 0.0, None


async def _op_read(ctx: _BatchRunContext, step: BatchStep, _idx: int) -> _StepOutcome:
    data = await read_page_text(
        ctx.session,
        region=step.region if step.region is not None else step.clip,
        full_page=step.full_page,
        max_chars=step.max_chars,
    )
    return data, 0.0, None


async def _op_assert_text(ctx: _BatchRunContext, step: BatchStep, _idx: int) -> _StepOutcome:
    data = await assert_page_text(
        ctx.session,
        contains=step.contains,
        not_contains=step.not_contains,
        region=step.region if step.region is not None else step.clip,
        full_page=step.full_page,
        case_sensitive=step.case_sensitive,
    )
    return data, 0.0, None


async def _op_wait_text(ctx: _BatchRunContext, step: BatchStep, _idx: int) -> _StepOutcome:
    wait_to = (
        float(step.timeout)
        if step.timeout is not None
        else float(step.seconds)
        if step.seconds is not None
        else 5.0
    )
    data = await wait_for_page_text(
        ctx.session,
        contains=step.contains,
        gone=step.gone,
        region=step.region if step.region is not None else step.clip,
        full_page=step.full_page,
        case_sensitive=step.case_sensitive,
        timeout=wait_to,
        clock=ctx.clock,
    )
    return data, 0.0, None


async def _op_click(ctx: _BatchRunContext, step: BatchStep, _idx: int) -> _StepOutcome:
    eff_ref, matched_name = await _resolve_step_match(step, ctx.session, ctx.store, ctx.clock)
    data, paced_wait, pacing_info = await ctx.executor.click(
        ctx.session,
        ctx.store,
        profile=ctx.profile,
        x=step.x,
        y=step.y,
        ref=eff_ref,
        width=step.width,
        height=step.height,
        button=step.button,
        click_count=step.click_count,
        hold_ms=step.hold_ms,
        jitter=step.jitter,
        force=step.force,
        pace=step.pace,
        in_batch=True,
        fast=ctx.fast,
        visibility=ctx.visibility,
        ownership=ctx.ownership,
    )
    if matched_name:
        data["matched_name"] = matched_name
    return data, paced_wait, pacing_info


async def _op_drag(ctx: _BatchRunContext, step: BatchStep, _idx: int) -> _StepOutcome:
    eff_ref, matched_name = await _resolve_step_match(step, ctx.session, ctx.store, ctx.clock)
    data, paced_wait, pacing_info = await ctx.executor.drag(
        ctx.session,
        ctx.store,
        profile=ctx.profile,
        ref=eff_ref,
        x=step.x,
        y=step.y,
        width=step.width,
        height=step.height,
        to_ref=step.to_ref,
        to_x=step.to_x,
        to_y=step.to_y,
        dx=step.dx,
        dy=step.delta_y,
        button=step.button,
        steps=step.steps,
        duration_ms=step.duration_ms,
        jitter=step.jitter,
        overshoot=step.overshoot,
        force=step.force,
        pace=step.pace,
        in_batch=True,
        fast=ctx.fast,
        visibility=ctx.visibility,
        ownership=ctx.ownership,
    )
    if matched_name:
        data["matched_name"] = matched_name
    return data, paced_wait, pacing_info


async def _op_hover(ctx: _BatchRunContext, step: BatchStep, _idx: int) -> _StepOutcome:
    eff_ref, matched_name = await _resolve_step_match(step, ctx.session, ctx.store, ctx.clock)
    data, paced_wait, pacing_info = await ctx.executor.hover(
        ctx.session,
        ctx.store,
        profile=ctx.profile,
        x=step.x,
        y=step.y,
        ref=eff_ref,
        width=step.width,
        height=step.height,
        dwell_ms=step.dwell_ms,
        pace=step.pace,
        in_batch=True,
        fast=ctx.fast,
        visibility=ctx.visibility,
        ownership=ctx.ownership,
    )
    if matched_name:
        data["matched_name"] = matched_name
    return data, paced_wait, pacing_info


async def _op_type(ctx: _BatchRunContext, step: BatchStep, idx: int) -> _StepOutcome:
    if step.text is None:
        raise InvalidArgsError(f"Batch step #{idx} (type) requires 'text'.")
    eff_ref, matched_name = await _resolve_step_match(step, ctx.session, ctx.store, ctx.clock)
    data, paced_wait, pacing_info = await ctx.executor.type_text(
        ctx.session,
        ctx.store,
        profile=ctx.profile,
        text=step.text,
        x=step.x,
        y=step.y,
        ref=eff_ref,
        width=step.width,
        height=step.height,
        clear_first=step.clear_first,
        newline_mode=step.newline_mode,
        force=step.force,
        pace=step.pace,
        in_batch=True,
        fast=ctx.fast,
        visibility=ctx.visibility,
        ownership=ctx.ownership,
    )
    if matched_name:
        data["matched_name"] = matched_name
    return data, paced_wait, pacing_info


async def _op_key(ctx: _BatchRunContext, step: BatchStep, idx: int) -> _StepOutcome:
    if not step.key:
        raise InvalidArgsError(f"Batch step #{idx} (key) requires 'key'.")
    return await ctx.executor.press_key(
        ctx.session,
        ctx.store,
        profile=ctx.profile,
        key=step.key,
        modifiers=step.modifiers,
        pace=step.pace,
        in_batch=True,
        fast=ctx.fast,
        visibility=ctx.visibility,
        ownership=ctx.ownership,
    )


async def _op_scroll(ctx: _BatchRunContext, step: BatchStep, idx: int) -> _StepOutcome:
    if step.delta_y is None:
        raise InvalidArgsError(f"Batch step #{idx} (scroll) requires 'delta_y'.")
    eff_ref, _ = await _resolve_step_match(step, ctx.session, ctx.store, ctx.clock)
    return await ctx.executor.scroll(
        ctx.session,
        ctx.store,
        profile=ctx.profile,
        delta_y=step.delta_y,
        x=step.x,
        y=step.y,
        ref=eff_ref,
        width=step.width,
        height=step.height,
        steps=step.steps,
        pace=step.pace,
        in_batch=True,
        fast=ctx.fast,
        visibility=ctx.visibility,
        ownership=ctx.ownership,
    )


def _normalize_search_needles(raw: str | list[str] | None, idx: int) -> list[str]:
    if isinstance(raw, str):
        needles = [raw] if raw else []
    elif isinstance(raw, list):
        needles = [str(s) for s in raw if str(s)]
    else:
        needles = []
    if not needles:
        raise InvalidArgsError(f"Batch step #{idx} (scroll_to_text) requires non-empty 'contains'.")
    return needles


def _text_contains_all(haystack: str, needles: list[str], *, case_sensitive: bool) -> bool:
    h = haystack if case_sensitive else haystack.lower()
    ns = needles if case_sensitive else [n.lower() for n in needles]
    if all(n in h for n in ns):
        return True
    h_compact = re.sub(r"\s+", "", h)
    return all(re.sub(r"\s+", "", n) in h_compact for n in ns)


def _resolve_scroll_search_region(
    store: ProfileStateStore,
    target_id: str | None,
    eff_ref: str | None,
    explicit_region: Any,
) -> Any:
    if explicit_region is not None or eff_ref is None:
        return explicit_region
    snap = store.load_snapshot(target_id=target_id)
    if snap is None:
        return None
    norm = normalize_ref_token(eff_ref)
    for elem in snap.elements:
        if elem.ref == norm and elem.bounds.width >= 20.0 and elem.bounds.height >= 20.0:
            return [elem.bounds.x, elem.bounds.y, elem.bounds.width, elem.bounds.height]
    return None


async def _op_scroll_to_text(ctx: _BatchRunContext, step: BatchStep, idx: int) -> _StepOutcome:
    needles = _normalize_search_needles(step.contains, idx)
    eff_ref, _ = await _resolve_step_match(step, ctx.session, ctx.store, ctx.clock)
    explicit_region = step.region if step.region is not None else step.clip
    region = _resolve_scroll_search_region(ctx.store, ctx.session.tab_id, eff_ref, explicit_region)
    first_read = await read_page_text(ctx.session, region=region, full_page=False, max_chars=step.max_chars)
    if _text_contains_all(str(first_read.get("text") or ""), needles, case_sensitive=step.case_sensitive):
        return {"found": True, "scrolls": 0, "total_delta_y": 0.0, "matched": needles}, 0.0, None

    step_dy = float(step.delta_y if step.delta_y is not None else 480.0)
    limit = max(1, min(50, int(step.max_scrolls or 12)))
    total_wait = 0.0
    total_dy = 0.0
    last_info: dict[str, Any] | None = None
    scroll_x, scroll_y = step.x, step.y
    use_ref = eff_ref
    hit_boundary = False

    for step_num in range(1, limit + 1):
        s_data, paced_wait, p_info = await ctx.executor.scroll(
            ctx.session,
            ctx.store,
            profile=ctx.profile,
            delta_y=step_dy,
            x=scroll_x,
            y=scroll_y,
            ref=use_ref,
            width=step.width if use_ref or scroll_x is not None else 0.0,
            height=step.height if use_ref or scroll_x is not None else 0.0,
            steps=step.steps,
            pace=step.pace,
            in_batch=True,
            fast=ctx.fast,
            visibility=ctx.visibility,
            ownership=ctx.ownership,
        )
        total_wait += float(paced_wait)
        total_dy += float(s_data.get("actual_delta_y") if "actual_delta_y" in s_data else step_dy)
        last_info = p_info
        # Reuse container cursor coords on subsequent scrolls so stale refs never interrupt looping.
        if use_ref is not None and ctx.session.cursor_pos is not None:
            scroll_x, scroll_y = float(ctx.session.cursor_pos[0]), float(ctx.session.cursor_pos[1])
            use_ref = None
        cur_read = await read_page_text(ctx.session, region=region, full_page=False, max_chars=step.max_chars)
        if _text_contains_all(str(cur_read.get("text") or ""), needles, case_sensitive=step.case_sensitive):
            return {
                "found": True,
                "scrolls": step_num,
                "total_delta_y": round(total_dy, 1),
                "matched": needles,
                "scroll_target": s_data.get("scroll_target"),
            }, round(total_wait, 3), last_info
        at_edge = (step_dy > 0 and bool(s_data.get("at_bottom"))) or (step_dy < 0 and bool(s_data.get("at_top")))
        if at_edge or s_data.get("moved") is False:
            hit_boundary = True
            break

    raise TargetNotFoundError(
        f"scroll_to_text did not find {needles!r} within {limit} scroll steps.",
        code=ErrorCode.ASSERTION_FAILED,
        details={"needles": needles, "max_scrolls": limit, "hit_boundary": hit_boundary, "total_delta_y": round(total_dy, 1)},
    )


async def _op_upload(ctx: _BatchRunContext, step: BatchStep, idx: int) -> _StepOutcome:
    raw_files = step.files
    if isinstance(raw_files, str):
        file_list = [raw_files]
    elif isinstance(raw_files, list):
        file_list = [str(f) for f in raw_files]
    else:
        file_list = []
    if not file_list:
        raise InvalidArgsError(f"Batch step #{idx} (upload) requires non-empty 'files' or 'file'.")
    eff_ref, _ = await _resolve_step_match(step, ctx.session, ctx.store, ctx.clock)
    data = await upload_files_on_session(
        ctx.session,
        ctx.store,
        files=file_list,
        ref=eff_ref,
        selector=step.selector,
    )
    return data, 0.0, None


async def _op_wait(ctx: _BatchRunContext, step: BatchStep, _idx: int) -> _StepOutcome:
    data = await ctx.executor.wait(
        ctx.store,
        profile=ctx.profile,
        seconds=step.seconds,
        reading_chars=step.reading_chars,
        cooldown=step.cooldown,
        dry_run=step.dry_run,
        fast=ctx.fast,
    )
    return data, float(data.get("slept_seconds") or 0.0), None


async def _op_screenshot(ctx: _BatchRunContext, step: BatchStep, _idx: int) -> _StepOutcome:
    data = await capture_screenshot(
        ctx.session,
        ctx.screenshots_dir,
        clip=step.clip,
        document_coords=step.document_coords,
        full_page=step.full_page,
        image_format=step.image_format,
        quality=step.quality,
        scale=step.scale,
        out_path=step.out_path,
        clock=ctx.clock,
    )
    return data, 0.0, None


async def _op_status(ctx: _BatchRunContext, _step: BatchStep, _idx: int) -> _StepOutcome:
    pages = await ctx.session.get_page_targets()
    page_info = await read_sanitized_page_info(ctx.session)
    win_count = await ctx.host.async_count_visible_windows(session=ctx.session)
    return {
        "target_id": ctx.session.tab_id,
        "page_tab_count": len(pages),
        "window_count": win_count,
        **page_info,
    }, 0.0, None


_BATCH_OP_HANDLERS: dict[str, Any] = {
    "snapshot": _op_snapshot,
    "read": _op_read,
    "assert_text": _op_assert_text,
    "wait_text": _op_wait_text,
    "click": _op_click,
    "drag": _op_drag,
    "hover": _op_hover,
    "type": _op_type,
    "key": _op_key,
    "scroll": _op_scroll,
    "scroll_to_text": _op_scroll_to_text,
    "upload": _op_upload,
    "wait": _op_wait,
    "screenshot": _op_screenshot,
    "status": _op_status,
}


async def _invoke_step_with_policy(
    ctx: _BatchRunContext,
    handler: Any,
    step: BatchStep,
    idx: int,
) -> _StepOutcome:
    if step.dialog_policy is None:
        return await handler(ctx, step, idx)
    prev_policy = ctx.session.dialog_policy
    ctx.session.set_dialog_policy(step.dialog_policy)
    try:
        return await handler(ctx, step, idx)
    finally:
        await asyncio.sleep(0)
        ctx.session.set_dialog_policy(prev_policy)


async def execute_batch_on_session(
    session: RawCdpSession,
    store: ProfileStateStore,
    host: ChromeWindowHost,
    executor: ActionExecutor,
    screenshots_dir: Path,
    steps: list[BatchStep],
    *,
    profile: str,
    fast: bool | None = None,
    visibility: WindowVisibilityState = "unknown",
    ownership: OwnershipMode = "none",
    stop_on_error: bool = True,
    clock: Clock | None = None,
) -> tuple[dict[str, Any], float, dict[str, Any] | None]:
    """Execute a multi-step batch over one open CDP session, halting immediately on pause/abort."""
    ctx = _BatchRunContext(
        session=session,
        store=store,
        host=host,
        executor=executor,
        screenshots_dir=screenshots_dir,
        profile=profile,
        fast=fast,
        visibility=visibility,
        ownership=ownership,
        clock=clock or DEFAULT_CLOCK,
    )
    results: list[BatchStepResult] = []
    total_paced_wait = 0.0
    last_pacing_info: dict[str, Any] | None = None
    all_new_tabs: list[str] = []
    completed = 0
    aborted_queue_count = 0
    nack_reason = ""

    for idx, step in enumerate(steps):
        step_t0 = time.monotonic()
        try:
            handler = _BATCH_OP_HANDLERS.get(step.op)
            if handler is None:
                raise InvalidArgsError(f"Unsupported batch op: {step.op}")
            step_data, paced_wait, pacing_info = await _invoke_step_with_policy(ctx, handler, step, idx)
            total_paced_wait += float(paced_wait)
            if pacing_info is not None:
                last_pacing_info = pacing_info
            opened_this_step = [str(tid) for tid in (step_data.get("new_tabs_opened") or ()) if tid]
            for tid in opened_this_step:
                if tid not in all_new_tabs:
                    all_new_tabs.append(tid)
            if step.follow_new_tab and opened_this_step:
                follow_tid = opened_this_step[-1]
                await session.attach_target_id(follow_tid)
                step_data["followed_tab_id"] = follow_tid
            completed += 1
            results.append(
                BatchStepResult(
                    index=idx,
                    op=step.op,
                    ok=True,
                    data=step_data,
                    elapsed_ms=int((time.monotonic() - step_t0) * 1000),
                )
            )
        except ControlBlockedError as exc:
            # Flush remaining queued steps (NACK) and attach partial progress for zero-token wait-for-resume.
            exc.details["completed_steps"] = completed
            exc.details["total_steps"] = len(steps)
            exc.details["failed_step_index"] = idx
            exc.details["aborted_queue_count"] = max(0, len(steps) - idx)
            exc.details["nack_reason"] = exc.code.value
            exc.details["partial_results"] = [r.model_dump() for r in results]
            raise
        except OoneBrowserError as exc:
            safe_details = redact_mapping(exc.details)
            results.append(
                BatchStepResult(
                    index=idx,
                    op=step.op,
                    ok=False,
                    error=ErrorPayload(
                        code=exc.code.value,
                        message=redact_text(exc.message),
                        recoverable=exc.recoverable,
                        details=safe_details if isinstance(safe_details, dict) else {},
                    ),
                    elapsed_ms=int((time.monotonic() - step_t0) * 1000),
                )
            )
            if stop_on_error or exc.code in {ErrorCode.STALE_TARGET, ErrorCode.ASSERTION_FAILED}:
                nack_reason = exc.code.value
                for rem_idx in range(idx + 1, len(steps)):
                    aborted_queue_count += 1
                    results.append(
                        BatchStepResult(index=rem_idx, op=steps[rem_idx].op, ok=False, skipped=True)
                    )
                break

    pages_final = await session.get_page_targets()
    win_count = await host.async_count_visible_windows(session=session)
    payload: dict[str, Any] = {
        "total_steps": len(steps),
        "completed_steps": completed,
        "aborted_queue_count": aborted_queue_count,
        "all_ok": all(r.ok for r in results) and len(results) == len(steps),
        "page_tab_count": len(pages_final),
        "window_count": win_count,
        "new_tabs_opened": all_new_tabs,
        "results": [r.model_dump() for r in results],
    }
    if nack_reason:
        payload["nack_reason"] = nack_reason
    return payload, round(total_paced_wait, 3), last_pacing_info
