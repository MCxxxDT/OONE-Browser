"""Incremental delta snapshot matching, stable @eN ref preservation, and compact diff formatting (Issue #16)."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from .errors import ErrorCode, InvalidArgsError, TargetNotFoundError
from .models import ElementBounds, SnapshotElement, SnapshotPayload
from .screenshot import parse_clip_spec

if TYPE_CHECKING:
    from .core.clock import Clock
    from .core.transport import RawCdpSession
    from .state_store import ProfileStateStore

_REF_NUM_RE = re.compile(r"^@?e(\d+)$")
_SELECTOR_REF_SCOPE_RE = re.compile(r"^@e([1-9]\d*)$", re.IGNORECASE)


def _parse_ref_num(ref: str) -> int:
    m = _REF_NUM_RE.match(str(ref or "").strip())
    return int(m.group(1)) if m else 0


def can_compute_delta(
    *,
    target_id: str,
    url_fingerprint: str,
    previous_snapshot: SnapshotPayload | None,
    current_scan_options: dict[str, Any] | None = None,
) -> tuple[bool, str | None]:
    """Check whether `previous_snapshot` is eligible as an incremental delta baseline."""
    if previous_snapshot is None:
        return False, "snapshot_not_found"
    if target_id and previous_snapshot.target_id and target_id != previous_snapshot.target_id:
        return False, "tab_changed"
    if url_fingerprint and previous_snapshot.url_fingerprint and url_fingerprint != previous_snapshot.url_fingerprint:
        return False, "url_changed"
    prev_opts = previous_snapshot.scan_options
    if current_scan_options is not None and prev_opts is not None:
        for key in ("include_offscreen", "interactive_only"):
            if key in prev_opts and key in current_scan_options and bool(prev_opts[key]) != bool(current_scan_options[key]):
                return False, "scan_options_changed"
        for key in ("region", "selector", "ref"):
            if prev_opts.get(key) != current_scan_options.get(key):
                return False, "scan_options_changed"
    return True, None


async def _resolve_ref_scope_bounds(
    session: RawCdpSession,
    store: ProfileStateStore | None,
    ref: str,
    *,
    timeout: float = 1.5,
) -> tuple[tuple[float, float, float, float], dict[str, Any]]:
    """Resolve `@eN` scope into live CSS viewport bounds (zero Runtime.enable, stale-aware)."""
    if store is None:
        raise InvalidArgsError("Snapshot --ref scope requires an active profile state store.")
    from .page_meta import read_page_fence
    from .snapshot import probe_live_backend_node_bounds, resolve_ref_target

    live_fence = await read_page_fence(session)
    elem = resolve_ref_target(store, ref, active_target_id=session.tab_id, live_fence=live_fence)
    box = elem.bounds
    if elem.backend_node_id > 0:
        fresh_box, detached = await probe_live_backend_node_bounds(session, elem.backend_node_id, timeout=timeout)
        if detached or fresh_box is None or fresh_box.width <= 0.0 or fresh_box.height <= 0.0:
            reason = "dom_detached" if detached else "zero_bounds"
            raise TargetNotFoundError(
                f"Element {elem.ref} is no longer visible/attached in live DOM for scoped snapshot; run `oone-browser snapshot` again.",
                code=ErrorCode.STALE_TARGET,
                details={"ref": elem.ref, "reason": reason, "stale_ref": True, "backend_node_id": elem.backend_node_id},
            )
        box = fresh_box
    elif box.width <= 0.0 or box.height <= 0.0:
        raise TargetNotFoundError(
            f"Element {elem.ref} has zero visible bounds for scoped snapshot.",
            code=ErrorCode.STALE_TARGET,
            details={"ref": elem.ref, "reason": "zero_bounds", "stale_ref": True},
        )
    bounds = (float(box.x), float(box.y), float(box.width), float(box.height))
    return bounds, {"type": "ref", "ref": elem.ref, "bounds": [round(v, 1) for v in bounds]}


async def resolve_snapshot_scope_bounds(
    session: RawCdpSession,
    *,
    region: str | dict[str, Any] | list[Any] | tuple[Any, ...] | None = None,
    selector: str | None = None,
    ref: str | None = None,
    store: ProfileStateStore | None = None,
    timeout: float = 1.5,
) -> tuple[tuple[float, float, float, float] | None, dict[str, Any] | None]:
    """Resolve optional `--region`, CSS `--selector`, or `--ref @eN` scope into CSS viewport bounds (zero Runtime.enable)."""
    sel = str(selector or "").strip()
    clean_ref = str(ref or "").strip()
    if int(region is not None) + int(bool(sel)) + int(bool(clean_ref)) > 1:
        raise InvalidArgsError("Provide at most one of --region, --selector, or --ref.")
    if clean_ref:
        return await _resolve_ref_scope_bounds(session, store, clean_ref, timeout=timeout)
    if sel and _SELECTOR_REF_SCOPE_RE.match(sel):
        return await _resolve_ref_scope_bounds(session, store, sel, timeout=timeout)
    if region is not None:
        clip = parse_clip_spec(region)
        assert clip is not None
        bounds = (clip["x"], clip["y"], clip["width"], clip["height"])
        norm = [round(v, 1) for v in bounds]
        return bounds, {"type": "region", "bounds": norm}
    if not sel:
        return None, None

    sel_json = json.dumps(sel, ensure_ascii=False)
    expr = (
        "(() => {"
        "  let el;"
        f"  try {{ el = document.querySelector({sel_json}); }}"
        "  catch (e) { return JSON.stringify({invalid: true, error: String((e && e.message) || e)}); }"
        "  if (!el) return JSON.stringify({found: false});"
        "  const r = el.getBoundingClientRect();"
        "  return JSON.stringify({found: true, x: r.left, y: r.top, width: r.width, height: r.height});"
        "})()"
    )
    raw = await session.evaluate_isolated(expr, timeout=timeout)
    parsed = json.loads(raw) if isinstance(raw, str) and raw else {}
    if parsed.get("invalid"):
        raise InvalidArgsError(f"Invalid CSS selector {sel!r}: {parsed.get('error') or 'syntax error'}")
    if not parsed.get("found"):
        raise TargetNotFoundError(
            f"No element matched CSS selector {sel!r} for scoped snapshot.",
            code=ErrorCode.STALE_TARGET,
            details={"selector": sel},
        )
    w, h = float(parsed.get("width") or 0.0), float(parsed.get("height") or 0.0)
    if w <= 0.0 or h <= 0.0:
        raise TargetNotFoundError(
            f"Element matched by CSS selector {sel!r} has zero visible bounds.",
            code=ErrorCode.STALE_TARGET,
            details={"selector": sel},
        )
    bounds = (float(parsed.get("x") or 0.0), float(parsed.get("y") or 0.0), w, h)
    return bounds, {"type": "selector", "selector": sel, "bounds": [round(v, 1) for v in bounds]}


def filter_elements_by_scope(
    elements: list[SnapshotElement],
    scope_bounds: tuple[float, float, float, float],
) -> tuple[list[SnapshotElement], int]:
    """Keep elements whose center falls inside `scope_bounds` or overlaps >= 35% of the element area."""
    sx, sy, sw, sh = scope_bounds
    sx2, sy2 = sx + sw, sy + sh
    kept: list[SnapshotElement] = []
    for el in elements:
        b = el.bounds
        if (sx - 2.0) <= b.center_x <= (sx2 + 2.0) and (sy - 2.0) <= b.center_y <= (sy2 + 2.0):
            kept.append(el)
            continue
        ix = max(0.0, min(sx2, b.x + b.width) - max(sx, b.x))
        iy = max(0.0, min(sy2, b.y + b.height) - max(sy, b.y))
        el_area = max(1.0, b.width * b.height)
        if (ix * iy) / el_area >= 0.35:
            kept.append(el)
    return kept, max(0, len(elements) - len(kept))


async def capture_inline_snapshot_diff(
    session: RawCdpSession,
    store: ProfileStateStore,
    *,
    page_tab_count: int = 1,
    clock: Clock | None = None,
    max_elements: int = 120,
) -> dict[str, Any]:
    """Single-source post-action inline delta snapshot updating cached `@eN` refs in the same CDP session."""
    from .snapshot import capture_ax_snapshot, serialize_snapshot_output

    prev_snap = store.load_snapshot(target_id=session.tab_id)
    payload = await capture_ax_snapshot(
        session,
        interactive_only=True,
        include_offscreen=False,
        max_elements=max_elements,
        page_tab_count=page_tab_count,
        clock=clock,
        previous_snapshot=prev_snap,
    )
    store.save_snapshot(payload)
    serialized = serialize_snapshot_output(
        payload,
        include_elements=False,
        previous_snapshot=prev_snap,
        since_requested="last",
    )
    out: dict[str, Any] = {
        "snapshot_id": serialized["snapshot_id"],
        "delta_mode": bool(serialized.get("delta_mode")),
        "element_count": int(serialized.get("element_count") or 0),
        "text": str(serialized.get("text") or ""),
    }
    if serialized.get("base_snapshot_id"):
        out["base_snapshot_id"] = serialized["base_snapshot_id"]
    elif isinstance(serialized.get("delta"), dict) and serialized["delta"].get("fallback_reason"):
        out["fallback_reason"] = serialized["delta"]["fallback_reason"]
    if serialized.get("pua_spans"):
        out["pua_spans"] = serialized["pua_spans"]
    return out


def _center_dist(a: ElementBounds, b: ElementBounds) -> float:
    return abs(a.center_x - b.center_x) + abs(a.center_y - b.center_y)


def _match_same_column_scroll(
    el: SnapshotElement,
    prev_elements: list[SnapshotElement],
    used_prev_indices: set[int],
    by_sem: dict[tuple[str, str, str], list[int]],
) -> SnapshotElement | None:
    """Allow larger vertical reflow ONLY within the same horizontal column (never cross-pane ref drift)."""
    if not el.name:
        return None
    sem_key = (el.frame_id, el.role, el.name)
    cand_indices = [i for i in by_sem.get(sem_key, ()) if i not in used_prev_indices]
    if len(cand_indices) != 1:
        return None
    cand_idx = cand_indices[0]
    pb = prev_elements[cand_idx].bounds
    if abs(el.bounds.center_x - pb.center_x) <= 48.0 and abs(el.bounds.center_y - pb.center_y) <= 360.0:
        used_prev_indices.add(cand_idx)
        return prev_elements[cand_idx]
    return None


def _assign_nearest_spatial_refs(
    new_elements: list[SnapshotElement],
    prev_elements: list[SnapshotElement],
    assigned: list[str],
    used_prev_indices: set[int],
    by_sem: dict[tuple[str, str, str], list[int]],
) -> None:
    """Phase 2 (global nearest-first): match same `(frame_id, role, name)` within 64px spatial box."""
    near_pairs: list[tuple[float, int, int]] = []
    for i, el in enumerate(new_elements):
        if assigned[i]:
            continue
        for pidx in by_sem.get((el.frame_id, el.role, el.name), ()):
            if pidx not in used_prev_indices:
                dist = _center_dist(el.bounds, prev_elements[pidx].bounds)
                if dist <= 64.0:
                    near_pairs.append((dist, i, pidx))
    near_pairs.sort(key=lambda t: t[0])
    for _dist, i, pidx in near_pairs:
        if not assigned[i] and pidx not in used_prev_indices:
            used_prev_indices.add(pidx)
            assigned[i] = prev_elements[pidx].ref


def assign_stable_refs(
    new_elements: list[SnapshotElement],
    previous_snapshot: SnapshotPayload,
) -> list[SnapshotElement]:
    """Preserve `@eN` refs globally by backendNodeId -> nearest same-spot semantic -> same-column reflow."""
    prev_elements = list(previous_snapshot.elements)
    by_backend: dict[tuple[str, int], int] = {}
    by_sem: dict[tuple[str, str, str], list[int]] = {}
    max_ref_num = 0

    for idx, prev in enumerate(prev_elements):
        max_ref_num = max(max_ref_num, _parse_ref_num(prev.ref))
        if prev.backend_node_id > 0:
            by_backend[(prev.frame_id, prev.backend_node_id)] = idx
        by_sem.setdefault((prev.frame_id, prev.role, prev.name), []).append(idx)

    used_prev_indices: set[int] = set()
    next_ref_num = max_ref_num + 1
    assigned: list[str] = [""] * len(new_elements)

    # Phase 1 (global): exact backend_node_id matches first.
    for i, el in enumerate(new_elements):
        if el.backend_node_id > 0:
            idx = by_backend.get((el.frame_id, el.backend_node_id))
            if idx is not None and idx not in used_prev_indices:
                used_prev_indices.add(idx)
                assigned[i] = prev_elements[idx].ref

    _assign_nearest_spatial_refs(new_elements, prev_elements, assigned, used_prev_indices, by_sem)

    # Phase 3: strict same-column vertical scroll reflow only (never steal a ref from another pane).
    for i, el in enumerate(new_elements):
        if assigned[i]:
            continue
        matched = _match_same_column_scroll(el, prev_elements, used_prev_indices, by_sem)
        if matched is not None:
            assigned[i] = matched.ref
        else:
            assigned[i] = f"@e{next_ref_num}"
            next_ref_num += 1

    for el, ref in zip(new_elements, assigned):
        el.ref = ref
    return new_elements


def _element_changed(cur: SnapshotElement, prev: SnapshotElement) -> bool:
    if (
        cur.role != prev.role
        or cur.name != prev.name
        or cur.value != prev.value
        or cur.description != prev.description
        or cur.disabled != prev.disabled
        or cur.checked != prev.checked
        or cur.expanded != prev.expanded
    ):
        return True
    return (
        abs(cur.bounds.x - prev.bounds.x) >= 12.0
        or abs(cur.bounds.y - prev.bounds.y) >= 12.0
        or abs(cur.bounds.width - prev.bounds.width) >= 12.0
        or abs(cur.bounds.height - prev.bounds.height) >= 12.0
    )


def _format_element_line(prefix: str, el: SnapshotElement) -> str:
    b = el.bounds
    parts = [f"{prefix} {el.ref}", f"[{el.role}]"]
    if el.name:
        parts.append(f'"{el.name}"')
    if el.value:
        parts.append(f'val="{el.value}"')
    if el.description and el.description != el.name:
        parts.append(f"desc=\"{el.description}\"")
    parts.append(f"({int(round(b.x))},{int(round(b.y))} {int(round(b.width))}x{int(round(b.height))})")
    flags: list[str] = []
    if el.disabled:
        flags.append("disabled")
    if el.checked is True:
        flags.append("checked")
    if el.expanded is True:
        flags.append("expanded")
    if flags:
        parts.append("[" + ",".join(flags) + "]")
    return " ".join(parts)


def compute_snapshot_delta(
    current: SnapshotPayload,
    previous: SnapshotPayload,
) -> tuple[dict[str, Any], str]:
    """Compute structured delta summary and ultra-compact delta observation text."""
    prev_by_ref = {el.ref: el for el in previous.elements if el.ref}
    cur_by_ref = {el.ref: el for el in current.elements if el.ref}

    added: list[SnapshotElement] = []
    changed: list[SnapshotElement] = []
    unchanged_count = 0

    for el in current.elements:
        old = prev_by_ref.get(el.ref)
        if old is None:
            added.append(el)
        elif _element_changed(el, old):
            changed.append(el)
        else:
            unchanged_count += 1

    removed = [el for el in previous.elements if el.ref and el.ref not in cur_by_ref]
    title_changed = current.title != previous.title
    scroll_changed = (
        abs(current.scroll_x - previous.scroll_x) >= 12.0
        or abs(current.scroll_y - previous.scroll_y) >= 12.0
    )
    content_changed = bool(
        current.content_fingerprint
        and previous.content_fingerprint
        and current.content_fingerprint != previous.content_fingerprint
    )

    no_changes = (
        not added and not changed and not removed and not title_changed and not scroll_changed and not content_changed
    )
    if no_changes:
        delta_text = f"[NO CHANGES] {current.snapshot_id} (base={previous.snapshot_id}, ={unchanged_count})"
    else:
        lines = [
            f"[PAGE DELTA] {previous.snapshot_id}->{current.snapshot_id} | {current.title} | "
            f"total={current.element_count} ={unchanged_count} +{len(added)} ~{len(changed)} -{len(removed)}"
        ]
        if title_changed:
            lines.append(f'[TITLE] "{previous.title}" -> "{current.title}"')
        if scroll_changed:
            lines.append(
                f"[SCROLL] ({int(round(previous.scroll_x))},{int(round(previous.scroll_y))}) -> "
                f"({int(round(current.scroll_x))},{int(round(current.scroll_y))})"
            )
        if content_changed:
            lines.append("[CONTENT] visible page text changed (use read / read --region to inspect)")
        for el in added:
            lines.append(_format_element_line("+", el))
        for el in changed:
            lines.append(_format_element_line("~", el))
        for el in removed:
            lines.append(f'- {el.ref} [{el.role}] "{el.name}"')
        delta_text = "\n".join(lines)

    delta_meta: dict[str, Any] = {
        "mode": "delta",
        "base_snapshot_id": previous.snapshot_id,
        "added_count": len(added),
        "changed_count": len(changed),
        "removed_count": len(removed),
        "unchanged_count": unchanged_count,
        "title_changed": title_changed,
        "scroll_changed": scroll_changed,
        "content_changed": content_changed,
        "added_refs": [el.ref for el in added],
        "changed_refs": [el.ref for el in changed],
        "removed_refs": [el.ref for el in removed],
    }
    return delta_meta, delta_text


async def resolve_ax_elements_progressive(
    session: RawCdpSession,
    candidates: list[dict[str, Any]],
    *,
    priority_roles: frozenset[str],
    max_elements: int,
    include_offscreen: bool,
    vp_w: float,
    vp_h: float,
    scroll_y: float,
    scope_bounds: tuple[float, float, float, float] | None,
    resolve_one: Any,
    build_elements: Any,
    timeout: float = 2.0,
) -> tuple[list[SnapshotElement], int, bool]:
    """Resolve AX node bounds in progressive chunks so deep-scrolled/scoped views are never starved by offscreen top nodes."""
    import asyncio

    priority_cands = [c for c in candidates if c["role"] in priority_roles]
    other_cands = [c for c in candidates if c["role"] not in priority_roles]
    ordered = priority_cands + other_cands
    if not ordered:
        return [], 0, False

    first_budget = max(max_elements, 240) if scope_bounds is not None else max_elements
    chunk_size = max(first_budget * 2 + 40, 280)
    allow_deep = (not include_offscreen) and (scope_bounds is not None or scroll_y > 0.0)
    max_scan = min(len(ordered), 2400 if allow_deep else chunk_size)

    sem = asyncio.Semaphore(32)
    elements: list[SnapshotElement] = []
    offscreen_count = 0
    scanned = 0
    while scanned < max_scan:
        batch = ordered[scanned : min(scanned + chunk_size, max_scan)]
        bounds_list = await asyncio.gather(
            *[resolve_one(session, c["backend_id"], sem=sem, timeout=timeout) for c in batch]
        )
        batch_els, batch_off = build_elements(
            batch, bounds_list, include_offscreen=include_offscreen, vp_w=vp_w, vp_h=vp_h
        )
        elements.extend(batch_els)
        offscreen_count += batch_off
        scanned += len(batch)
        if not allow_deep:
            break
        if scope_bounds is not None:
            in_scope, _ = filter_elements_by_scope(elements, scope_bounds)
            if len(in_scope) >= max_elements:
                break
        elif len(elements) >= max_elements:
            break
    return elements, offscreen_count, scanned < len(ordered)


__all__ = [
    "assign_stable_refs",
    "can_compute_delta",
    "capture_inline_snapshot_diff",
    "compute_snapshot_delta",
    "filter_elements_by_scope",
    "resolve_ax_elements_progressive",
    "resolve_snapshot_scope_bounds",
]
