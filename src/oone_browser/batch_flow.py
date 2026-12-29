"""Declarative batch micro-control-flow helpers: conditional guards, auto-scroll semantic match, and virtual-list find+click."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from .errors import ErrorCode, InvalidArgsError, TargetNotFoundError
from .models import BatchStep, RecipeAnchor, SnapshotElement
from .page_read import read_page_text
from .recipes import resolve_anchor_in_snapshot, validate_anchor_has_selector
from .snapshot import capture_ax_snapshot, normalize_ref_token


def normalize_text_needles(raw: str | list[str] | None) -> list[str]:
    if isinstance(raw, str):
        return [raw] if raw else []
    if isinstance(raw, list):
        return [str(s) for s in raw if str(s)]
    return []


def text_contains_all(haystack: str, needles: list[str], *, case_sensitive: bool) -> bool:
    h = haystack if case_sensitive else haystack.lower()
    ns = needles if case_sensitive else [n.lower() for n in needles]
    if all(n in h for n in ns):
        return True
    h_compact = re.sub(r"\s+", "", h)
    return all(re.sub(r"\s+", "", n) in h_compact for n in ns)


def text_contains_any(haystack: str, needles: list[str], *, case_sensitive: bool) -> bool:
    h = haystack if case_sensitive else haystack.lower()
    ns = needles if case_sensitive else [n.lower() for n in needles]
    if any(n in h for n in ns):
        return True
    h_compact = re.sub(r"\s+", "", h)
    return any(re.sub(r"\s+", "", n) in h_compact for n in ns)


async def check_step_text_condition(ctx: Any, step: BatchStep) -> tuple[bool, str]:
    """Evaluate optional `if_text` / `if_not_text` guards before executing a batch step."""
    pos = normalize_text_needles(step.if_text)
    neg = normalize_text_needles(step.if_not_text)
    if not pos and not neg:
        return True, ""
    region = step.region if step.region is not None else step.clip
    page = await read_page_text(ctx.session, region=region, full_page=False, max_chars=step.max_chars)
    body = str(page.get("text") or "")
    if pos and not text_contains_all(body, pos, case_sensitive=step.case_sensitive):
        return False, "if_text_not_met"
    if neg and text_contains_any(body, neg, case_sensitive=step.case_sensitive):
        return False, "if_not_text_triggered"
    return True, ""


async def _scroll_offscreen_match_into_view(
    ctx: Any,
    anchor: RecipeAnchor,
    *,
    max_elements: int,
) -> SnapshotElement | None:
    """Locate an offscreen semantic anchor, smoothly scroll it into view via human wheel, and re-snapshot."""
    pages = await ctx.session.get_page_targets()
    full_snap = await capture_ax_snapshot(
        ctx.session,
        interactive_only=True,
        include_offscreen=True,
        max_elements=max(max_elements, 220),
        page_tab_count=len(pages),
        clock=ctx.clock,
    )
    elem, _reason, _cnt = resolve_anchor_in_snapshot(full_snap, anchor)
    if elem is None:
        return None
    vp_h = float(full_snap.viewport.height or 760.0)
    target_dy = elem.bounds.center_y - vp_h * 0.45
    if abs(target_dy) >= 40.0:
        # Smooth human-paced scroll toward the offscreen target (up to 4 chunks for long pages).
        remaining = target_dy
        for _ in range(4):
            chunk = max(-900.0, min(900.0, remaining))
            if abs(chunk) < 30.0:
                break
            await ctx.executor.scroll(
                ctx.session,
                ctx.store,
                profile=ctx.profile,
                delta_y=chunk,
                pace=ctx.fast and "none" or "auto",
                in_batch=True,
                fast=ctx.fast,
                visibility=ctx.visibility,
                ownership=ctx.ownership,
            )
            remaining -= chunk
    pages2 = await ctx.session.get_page_targets()
    fresh = await capture_ax_snapshot(
        ctx.session,
        interactive_only=True,
        include_offscreen=False,
        max_elements=max_elements,
        page_tab_count=len(pages2),
        clock=ctx.clock,
    )
    ctx.store.save_snapshot(fresh)
    el2, _r2, _c2 = resolve_anchor_in_snapshot(fresh, anchor)
    return el2


async def resolve_batch_match_element(
    ctx: Any,
    anchor: RecipeAnchor,
    *,
    include_offscreen: bool,
    max_elements: int,
    wait_seconds: float,
    auto_scroll: bool = True,
) -> SnapshotElement:
    """Resolve semantic `match` anchor in-batch, with optional offscreen human scroll bring-into-view."""
    validate_anchor_has_selector(anchor, context="batch step match")
    budget = max(0.0, float(wait_seconds))
    deadline = float(ctx.clock.monotonic()) + budget
    wall_elapsed = 0.0
    last_reason = "anchor_not_found"
    last_count = 0
    tried_scroll = False

    while True:
        pages = await ctx.session.get_page_targets()
        snap = await capture_ax_snapshot(
            ctx.session,
            interactive_only=True,
            include_offscreen=include_offscreen,
            max_elements=max_elements,
            page_tab_count=len(pages),
            clock=ctx.clock,
        )
        ctx.store.save_snapshot(snap)
        elem, reason, count = resolve_anchor_in_snapshot(snap, anchor)
        if elem is not None:
            return elem
        last_reason = reason
        last_count = count
        if reason in {"anchor_ambiguous", "anchor_disabled"}:
            break
        if auto_scroll and not include_offscreen and not tried_scroll:
            tried_scroll = True
            scrolled_el = await _scroll_offscreen_match_into_view(ctx, anchor, max_elements=max_elements)
            if scrolled_el is not None:
                return scrolled_el
        if budget <= 0.0 or float(ctx.clock.monotonic()) >= deadline or wall_elapsed >= budget:
            break
        before = float(ctx.clock.monotonic())
        await asyncio.sleep(0.18)
        if float(ctx.clock.monotonic()) <= before:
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


def resolve_scroll_search_region(
    store: Any,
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


def _auto_scroll_step_dy(step: BatchStep, region: Any) -> float:
    if step.delta_y is not None:
        return float(step.delta_y)
    # Inside bounded scroll containers (e.g. 180px virtual lists), step <= 72% container height so rows are never skipped.
    if isinstance(region, (list, tuple)) and len(region) == 4:
        h = float(region[3])
        if 40.0 <= h <= 600.0:
            return round(max(110.0, min(420.0, h * 0.72)), 1)
    return 440.0


async def _find_text_bbox_in_region(
    session: Any,
    needle: str,
    region: Any,
    *,
    case_sensitive: bool,
) -> tuple[float, float, float, float] | None:
    """Zero-Runtime.enable isolated-world lookup for the smallest visible element matching `needle` inside `region`."""
    reg_json = json.dumps(region if isinstance(region, (list, tuple)) and len(region) == 4 else None)
    needle_json = json.dumps(needle, ensure_ascii=False)
    cs_js = "true" if case_sensitive else "false"
    expr = (
        "(() => {"
        f"  const rawNeedle = {needle_json}; const cs = {cs_js}; const reg = {reg_json};"
        "  const norm = (s) => (cs ? s : s.toLowerCase()).replace(/\\s+/g, '');"
        "  const want = norm(rawNeedle);"
        "  let best = null; let bestArea = 1e12;"
        "  const all = document.querySelectorAll('button,a,[role=button],[role=option],[role=listitem],li,tr,div,span,label');"
        "  for (const el of all) {"
        "    const r = el.getBoundingClientRect();"
        "    if (r.width < 8 || r.height < 8 || r.bottom < 0 || r.top > window.innerHeight) continue;"
        "    const cx = r.left + r.width / 2, cy = r.top + r.height / 2;"
        "    if (reg && (cx < reg[0] - 4 || cx > reg[0] + reg[2] + 4 || cy < reg[1] - 4 || cy > reg[1] + reg[3] + 4)) continue;"
        "    const txt = (el.innerText || el.textContent || '').trim();"
        "    if (!txt || txt.length > 300 || !norm(txt).includes(want)) continue;"
        "    const area = r.width * r.height;"
        "    if (area < bestArea) { bestArea = area; best = {x: r.left, y: r.top, w: r.width, h: r.height}; }"
        "  }"
        "  return JSON.stringify(best);"
        "})()"
    )
    raw = await session.evaluate_isolated(expr, timeout=2.0)
    parsed = json.loads(raw) if isinstance(raw, str) and raw else None
    if not isinstance(parsed, dict):
        return None
    return (float(parsed["x"]), float(parsed["y"]), float(parsed["w"]), float(parsed["h"]))


async def _maybe_click_matched_text(
    ctx: Any,
    step: BatchStep,
    needles: list[str],
    region: Any,
) -> tuple[dict[str, Any] | None, float, dict[str, Any] | None]:
    if not step.click_matched:
        return None, 0.0, None
    box = await _find_text_bbox_in_region(ctx.session, needles[0], region, case_sensitive=step.case_sensitive)
    if box is None:
        raise TargetNotFoundError(
            f"scroll_to_text found {needles[0]!r} in text but could not resolve clickable element bounds.",
            code=ErrorCode.STALE_TARGET,
            details={"needle": needles[0]},
        )
    bx, by, bw, bh = box
    c_data, c_wait, c_info = await ctx.executor.click(
        ctx.session,
        ctx.store,
        profile=ctx.profile,
        x=round(bx + bw / 2.0, 1),
        y=round(by + bh / 2.0, 1),
        width=bw,
        height=bh,
        button=step.button,
        click_count=step.click_count,
        jitter=step.jitter,
        force=step.force,
        pace=step.pace,
        in_batch=True,
        fast=ctx.fast,
        visibility=ctx.visibility,
        ownership=ctx.ownership,
    )
    return c_data, float(c_wait), c_info


async def run_scroll_to_text(
    ctx: Any,
    step: BatchStep,
    idx: int,
    eff_ref: str | None,
    *,
    read_fn: Any = None,
) -> tuple[dict[str, Any], float, dict[str, Any] | None]:
    """Human-paced bounded wheel loop finding target text (with anti-overshoot auto step & optional click_matched)."""
    needles = normalize_text_needles(step.contains)
    if not needles:
        raise InvalidArgsError(f"Batch step #{idx} (scroll_to_text) requires non-empty 'contains'.")
    explicit_region = step.region if step.region is not None else step.clip
    region = resolve_scroll_search_region(ctx.store, ctx.session.tab_id, eff_ref, explicit_region)
    reader = read_fn or read_page_text

    first_read = await reader(ctx.session, region=region, full_page=False, max_chars=step.max_chars)
    if text_contains_all(str(first_read.get("text") or ""), needles, case_sensitive=step.case_sensitive):
        c_data, c_wait, c_info = await _maybe_click_matched_text(ctx, step, needles, region)
        out: dict[str, Any] = {"found": True, "scrolls": 0, "total_delta_y": 0.0, "matched": needles}
        if c_data is not None:
            out["clicked"] = c_data
        return out, round(c_wait, 3), c_info

    step_dy = _auto_scroll_step_dy(step, region)
    default_limit = 65 if (step.delta_y is None and isinstance(region, (list, tuple))) else 12
    limit = max(1, min(120, int(step.max_scrolls if step.max_scrolls != 12 else default_limit)))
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
        if use_ref is not None and ctx.session.cursor_pos is not None:
            scroll_x, scroll_y = float(ctx.session.cursor_pos[0]), float(ctx.session.cursor_pos[1])
            use_ref = None
        cur_read = await reader(ctx.session, region=region, full_page=False, max_chars=step.max_chars)
        if text_contains_all(str(cur_read.get("text") or ""), needles, case_sensitive=step.case_sensitive):
            c_data, c_wait, c_info = await _maybe_click_matched_text(ctx, step, needles, region)
            total_wait += c_wait
            out = {
                "found": True,
                "scrolls": step_num,
                "total_delta_y": round(total_dy, 1),
                "matched": needles,
                "scroll_target": s_data.get("scroll_target"),
            }
            if c_data is not None:
                out["clicked"] = c_data
            return out, round(total_wait, 3), c_info or last_info
        at_edge = (step_dy > 0 and bool(s_data.get("at_bottom"))) or (step_dy < 0 and bool(s_data.get("at_top")))
        if at_edge or s_data.get("moved") is False:
            hit_boundary = True
            break

    raise TargetNotFoundError(
        f"scroll_to_text did not find {needles!r} within {limit} scroll steps.",
        code=ErrorCode.ASSERTION_FAILED,
        details={"needles": needles, "max_scrolls": limit, "hit_boundary": hit_boundary, "total_delta_y": round(total_dy, 1)},
    )


__all__ = [
    "check_step_text_condition",
    "resolve_batch_match_element",
    "run_scroll_to_text",
]
