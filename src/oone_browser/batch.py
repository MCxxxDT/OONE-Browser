"""Single-process multi-step batch executor reusing one CDP session and one profile lock."""

from __future__ import annotations

from collections.abc import Sequence
import json
from pathlib import Path
import time
from typing import Any

from pydantic import ValidationError

from .actions import ActionExecutor
from .core.clock import Clock, DEFAULT_CLOCK
from .core.redaction import redact_mapping, redact_text
from .core.transport import RawCdpSession
from .core.window_host import ChromeWindowHost
from .errors import ControlBlockedError, ErrorCode, InvalidArgsError, OoneBrowserError
from .models import (
    BatchStep,
    BatchStepResult,
    ErrorPayload,
    OwnershipMode,
    WindowVisibilityState,
)
from .screenshot import capture_screenshot
from .session_manager import read_sanitized_page_info
from .snapshot import capture_ax_snapshot, serialize_snapshot_output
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
            raise InvalidArgsError(
                f"Invalid batch step #{idx}: {exc.errors()[0].get('msg', str(exc))}",
                details={"step_index": idx},
            ) from exc
    return validated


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
    clk = clock or DEFAULT_CLOCK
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
            step_data: dict[str, Any]
            paced_wait = 0.0
            pacing_info: dict[str, Any] | None = None

            if step.op == "snapshot":
                pages = await session.get_page_targets()
                snap = await capture_ax_snapshot(
                    session,
                    interactive_only=step.interactive_only,
                    include_offscreen=step.include_offscreen,
                    max_elements=step.max_elements,
                    page_tab_count=len(pages),
                    clock=clk,
                )
                store.save_snapshot(snap)
                step_data = serialize_snapshot_output(snap, include_elements=step.include_elements)
            elif step.op == "click":
                step_data, paced_wait, pacing_info = await executor.click(
                    session,
                    store,
                    profile=profile,
                    x=step.x,
                    y=step.y,
                    ref=step.ref,
                    width=step.width,
                    height=step.height,
                    button=step.button,
                    click_count=step.click_count,
                    jitter=step.jitter,
                    pace=step.pace,
                    fast=fast,
                    visibility=visibility,
                    ownership=ownership,
                )
            elif step.op == "type":
                if step.text is None:
                    raise InvalidArgsError(f"Batch step #{idx} (type) requires 'text'.")
                step_data, paced_wait, pacing_info = await executor.type_text(
                    session,
                    store,
                    profile=profile,
                    text=step.text,
                    x=step.x,
                    y=step.y,
                    ref=step.ref,
                    width=step.width,
                    height=step.height,
                    clear_first=step.clear_first,
                    newline_mode=step.newline_mode,
                    pace=step.pace,
                    fast=fast,
                    visibility=visibility,
                    ownership=ownership,
                )
            elif step.op == "key":
                if not step.key:
                    raise InvalidArgsError(f"Batch step #{idx} (key) requires 'key'.")
                step_data, paced_wait, pacing_info = await executor.press_key(
                    session,
                    store,
                    profile=profile,
                    key=step.key,
                    modifiers=step.modifiers,
                    pace=step.pace,
                    fast=fast,
                    visibility=visibility,
                    ownership=ownership,
                )
            elif step.op == "scroll":
                if step.delta_y is None:
                    raise InvalidArgsError(f"Batch step #{idx} (scroll) requires 'delta_y'.")
                step_data, paced_wait, pacing_info = await executor.scroll(
                    session,
                    store,
                    profile=profile,
                    delta_y=step.delta_y,
                    x=step.x,
                    y=step.y,
                    ref=step.ref,
                    width=step.width,
                    height=step.height,
                    steps=step.steps,
                    pace=step.pace,
                    fast=fast,
                    visibility=visibility,
                    ownership=ownership,
                )
            elif step.op == "wait":
                step_data = await executor.wait(
                    store,
                    profile=profile,
                    seconds=step.seconds,
                    reading_chars=step.reading_chars,
                    cooldown=step.cooldown,
                    dry_run=step.dry_run,
                    fast=fast,
                )
                paced_wait = float(step_data.get("slept_seconds") or 0.0)
            elif step.op == "screenshot":
                step_data = await capture_screenshot(
                    session,
                    screenshots_dir,
                    clip=step.clip,
                    full_page=step.full_page,
                    image_format=step.image_format,
                    quality=step.quality,
                    scale=step.scale,
                    out_path=step.out_path,
                    clock=clk,
                )
            elif step.op == "status":
                pages = await session.get_page_targets()
                page_info = await read_sanitized_page_info(session)
                win_count = await host.async_count_visible_windows(session=session)
                step_data = {
                    "target_id": session.tab_id,
                    "page_tab_count": len(pages),
                    "window_count": win_count,
                    **page_info,
                }
            else:
                raise InvalidArgsError(f"Unsupported batch op: {step.op}")

            total_paced_wait += float(paced_wait)
            if pacing_info is not None:
                last_pacing_info = pacing_info
            for tid in step_data.get("new_tabs_opened") or ():
                if tid not in all_new_tabs:
                    all_new_tabs.append(str(tid))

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
            rem_count = max(0, len(steps) - idx)
            exc.details["completed_steps"] = completed
            exc.details["total_steps"] = len(steps)
            exc.details["failed_step_index"] = idx
            exc.details["aborted_queue_count"] = rem_count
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
            # Always flush remaining steps on stop_on_error OR stale-page fence breach (never fire blind clicks).
            if stop_on_error or exc.code == ErrorCode.STALE_TARGET:
                nack_reason = exc.code.value
                for rem_idx in range(idx + 1, len(steps)):
                    aborted_queue_count += 1
                    results.append(
                        BatchStepResult(
                            index=rem_idx,
                            op=steps[rem_idx].op,
                            ok=False,
                            skipped=True,
                        )
                    )
                break

    pages_final = await session.get_page_targets()
    win_count = await host.async_count_visible_windows(session=session)
    all_ok = all(r.ok for r in results) and len(results) == len(steps)
    payload: dict[str, Any] = {
        "total_steps": len(steps),
        "completed_steps": completed,
        "aborted_queue_count": aborted_queue_count,
        "all_ok": all_ok,
        "page_tab_count": len(pages_final),
        "window_count": win_count,
        "new_tabs_opened": all_new_tabs,
        "results": [r.model_dump() for r in results],
    }
    if nack_reason:
        payload["nack_reason"] = nack_reason
    return payload, round(total_paced_wait, 3), last_pacing_info
