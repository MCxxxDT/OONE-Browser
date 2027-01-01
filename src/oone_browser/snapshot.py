"""Zero-Runtime.enable read-only AX tree snapshot with exact CSS bounding boxes and @eN refs."""

from __future__ import annotations

import asyncio
import re
from typing import Any
from uuid import uuid4

from .core.clock import Clock, DEFAULT_CLOCK, ensure_utc
from .core.redaction import (
    REDACTED,
    compact_url_for_display,
    detect_pua_font_obfuscation,
    is_secret_label,
    redact_text,
    redact_url,
)
from .core.transport import RawCdpSession
from .errors import ErrorCode, InvalidArgsError, OoneBrowserError, TargetNotFoundError
from .models import ElementBounds, SnapshotElement, SnapshotPayload
from .session_manager import read_sanitized_page_info
from .snapshot_audit import audit_ax_elements_visibility_detailed
from .snapshot_delta import (
    assign_stable_refs,
    can_compute_delta,
    compute_snapshot_delta,
    filter_elements_by_scope,
    resolve_snapshot_scope_bounds,
)
from .snapshot_dom import collect_dom_supplement_full, merge_dom_supplement
from .state_store import ProfileStateStore

INTERACTIVE_AX_ROLES: frozenset[str] = frozenset(
    {
        "button",
        "link",
        "textbox",
        "searchbox",
        "combobox",
        "listbox",
        "option",
        "menuitem",
        "menuitemcheckbox",
        "menuitemradio",
        "checkbox",
        "radio",
        "switch",
        "tab",
        "slider",
        "spinbutton",
        "treeitem",
        "date",
        "time",
        "month",
        "week",
    }
)

# High-priority form/action roles preserved against truncation when long link/list menus precede forms.
FORM_PRIORITY_ROLES: frozenset[str] = frozenset(
    {
        "textbox",
        "searchbox",
        "combobox",
        "listbox",
        "checkbox",
        "radio",
        "switch",
        "slider",
        "spinbutton",
        "date",
        "time",
        "month",
        "week",
        "button",
    }
)

SECONDARY_CONTENT_ROLES: frozenset[str] = frozenset(
    {
        "heading",
        "dialog",
        "alertdialog",
        "alert",
        "status",
        "navigation",
        "main",
        "form",
        "region",
    }
)


def _ax_val(raw: Any) -> Any:
    if isinstance(raw, dict):
        return raw.get("value")
    return raw


def _extract_ax_properties(node: dict[str, Any]) -> dict[str, Any]:
    props: dict[str, Any] = {}
    raw_props = node.get("properties")
    if isinstance(raw_props, list):
        for item in raw_props:
            if not isinstance(item, dict):
                continue
            pname = str(item.get("name") or "").strip().lower()
            if pname:
                props[pname] = _ax_val(item.get("value"))
    return props


def _quad_to_bounds(quad: Any) -> ElementBounds | None:
    if not isinstance(quad, list) or len(quad) < 8:
        return None
    try:
        xs = [float(quad[i]) for i in (0, 2, 4, 6)]
        ys = [float(quad[i]) for i in (1, 3, 5, 7)]
    except (TypeError, ValueError):
        return None
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    w = max_x - min_x
    h = max_y - min_y
    if w < 2.0 or h < 2.0:
        return None
    return ElementBounds(
        x=round(min_x, 1),
        y=round(min_y, 1),
        width=round(w, 1),
        height=round(h, 1),
        center_x=round(min_x + w / 2.0, 1),
        center_y=round(min_y + h / 2.0, 1),
    )


_DETACHED_NODE_TOKENS: tuple[str, ...] = (
    "no node with given id",
    "could not find node",
    "does not belong to the document",
)
_REF_TOKEN_RE = re.compile(r"^@?e([1-9]\d*)$", re.IGNORECASE)


def _is_detached_cdp_error(exc: BaseException) -> bool:
    low = str(exc).lower()
    return any(tok in low for tok in _DETACHED_NODE_TOKENS)


async def probe_live_backend_node_bounds(
    session: RawCdpSession,
    backend_node_id: int,
    *,
    timeout: float = 1.5,
) -> tuple[ElementBounds | None, bool]:
    """Read live CSS box for `backendNodeId`, returning `(bounds, dom_detached)` (zero Runtime.enable)."""
    if backend_node_id <= 0:
        return None, False
    for method, key_path in (
        ("DOM.getBoxModel", ("model", ("border", "padding", "content", "margin"))),
        ("DOM.getContentQuads", ("quads", ())),
    ):
        try:
            res = await session.send(method, {"backendNodeId": int(backend_node_id)}, session_id=session.sid, timeout=timeout)
        except (OoneBrowserError, OSError, TimeoutError) as exc:
            if _is_detached_cdp_error(exc):
                return None, True
            continue
        root = res.get(key_path[0])
        if key_path[1] and isinstance(root, dict):
            for k in key_path[1]:
                bounds = _quad_to_bounds(root.get(k))
                if bounds is not None:
                    return bounds, False
        elif isinstance(root, list):
            for q in root:
                bounds = _quad_to_bounds(q)
                if bounds is not None:
                    return bounds, False
    return None, False


async def resolve_live_backend_node_bounds(
    session: RawCdpSession,
    backend_node_id: int,
    *,
    timeout: float = 1.5,
) -> ElementBounds | None:
    """Read fresh CSS viewport box for a single `backendNodeId` via CDP DOM.getBoxModel / DOM.getContentQuads."""
    bounds, _ = await probe_live_backend_node_bounds(session, backend_node_id, timeout=timeout)
    return bounds


async def _resolve_backend_node_bounds(
    session: RawCdpSession,
    backend_node_id: int,
    *,
    sem: asyncio.Semaphore,
    timeout: float = 2.0,
) -> ElementBounds | None:
    """Read exact CSS viewport box via CDP DOM.getBoxModel / DOM.getContentQuads (zero JS)."""
    async with sem:
        return await resolve_live_backend_node_bounds(session, backend_node_id, timeout=timeout)


def _is_in_viewport(bounds: ElementBounds, vp_w: float, vp_h: float) -> bool:
    if vp_w <= 0 or vp_h <= 0:
        return True
    vis_w = min(bounds.x + bounds.width, vp_w) - max(bounds.x, 0.0)
    vis_h = min(bounds.y + bounds.height, vp_h) - max(bounds.y, 0.0)
    if vis_w <= 0 or vis_h <= 0:
        return False
    if bounds.width > 0 and bounds.width <= vp_w and (vis_w / bounds.width) < 0.30:
        return False
    if bounds.height > 0 and bounds.height <= vp_h and (vis_h / bounds.height) < 0.30:
        return False
    return True


def _format_compact_snapshot(
    *,
    url: str,
    title: str,
    vp_w: float,
    vp_h: float,
    page_tab_count: int,
    elements: list[SnapshotElement],
    offscreen_count: int,
    truncated: bool,
    overlay_detected: bool = False,
    occluded_count: int = 0,
) -> str:
    extra_parts: list[str] = []
    if occluded_count > 0:
        extra_parts.append(f"{occluded_count} occluded_by_overlay")
    if offscreen_count > 0 and not (overlay_detected and len(elements) == 0):
        extra_parts.append(f"{offscreen_count} offscreen; scroll or use --include-offscreen")
    if truncated:
        extra_parts.append("truncated")
    suffix = f" ({'; '.join(extra_parts)})" if extra_parts else ""
    display_url = compact_url_for_display(url) if url else "about:blank"
    header = (
        f"[page] {title or '(untitled)'} | {display_url} "
        f"| viewport={int(round(vp_w))}x{int(round(vp_h))} tabs={page_tab_count} "
        f"elements={len(elements)}{suffix}"
    )
    lines = [header]
    if overlay_detected or (occluded_count >= 6 and occluded_count >= len(elements)):
        lines.append(
            f"[OVERLAY] page covered by modal/backdrop (occluded={occluded_count}; "
            "interact with topmost dialog/guide controls or dismiss before accessing underlying page)"
        )
    for el in elements:
        b = el.bounds
        parts = [el.ref, el.role]
        if el.name:
            parts.append(f'"{el.name}"')
        if el.value and el.value != el.name:
            parts.append(f'val="{el.value}"')
        if el.description and el.description != el.name and el.description != el.value:
            parts.append(f'info="{el.description}"')
        flags: list[str] = []
        if el.disabled:
            flags.append("disabled")
        if el.checked is True:
            flags.append("checked")
        if el.expanded is True:
            flags.append("expanded")
        if flags:
            parts.append("(" + ",".join(flags) + ")")
        parts.append(f"[{int(round(b.x))},{int(round(b.y))},{int(round(b.width))},{int(round(b.height))}]")
        lines.append(" ".join(parts))
    return "\n".join(lines)


async def _fetch_ax_nodes_across_frames(
    session: RawCdpSession,
    frame_ids: list[str],
    *,
    timeout: float,
    main_frame_nodes: list[dict[str, Any]] | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    if not frame_ids:
        if main_frame_nodes is not None:
            return [("", node) for node in main_frame_nodes]
        res = await session.send("Accessibility.getFullAXTree", {}, session_id=session.sid, timeout=timeout)
        return [("", node) for node in (res.get("nodes") or ()) if isinstance(node, dict)]

    async def _fetch_frame_ax(idx: int, fid: str) -> tuple[str, list[dict[str, Any]]]:
        if idx == 0 and main_frame_nodes is not None:
            return fid, main_frame_nodes
        params: dict[str, Any] = {} if idx == 0 else {"frameId": fid}
        try:
            res = await session.send(
                "Accessibility.getFullAXTree",
                params,
                session_id=session.sid,
                timeout=min(4.0, timeout),
            )
            return fid, [n for n in (res.get("nodes") or ()) if isinstance(n, dict)]
        except (OoneBrowserError, OSError, TimeoutError):
            if idx == 0:
                raise
            return fid, []

    frame_results = await asyncio.gather(
        *[_fetch_frame_ax(idx, fid) for idx, fid in enumerate(frame_ids)]
    )
    return [(fid, node) for fid, nodes in frame_results for node in nodes]


def _parse_tri_bool(raw: Any) -> bool | None:
    if raw in {True, "true"}:
        return True
    if raw in {False, "false"}:
        return False
    return None


def _node_to_ax_candidate(
    fid: str,
    node: dict[str, Any],
    *,
    interactive_only: bool,
) -> dict[str, Any] | None:
    if bool(node.get("ignored")):
        return None
    backend_id = node.get("backendDOMNodeId")
    if not isinstance(backend_id, int) or backend_id <= 0:
        return None
    role = str(_ax_val(node.get("role")) or "").strip().lower()
    if not role or role in {"none", "presentation", "inlinetextbox", "linebreak"}:
        return None
    props = _extract_ax_properties(node)
    if bool(props.get("hidden")):
        return None

    focusable = bool(props.get("focusable"))
    name = redact_text(str(_ax_val(node.get("name")) or "").strip())[:100]
    value = redact_text(str(_ax_val(node.get("value")) or "").strip())[:80]
    if value and role in {"textbox", "searchbox"} and is_secret_label(name):
        value = REDACTED
    is_interactive = role in INTERACTIVE_AX_ROLES or (
        focusable
        and role in {"generic", "gridcell", "row", "listitem", "cell", "img", "group"}
        and bool(name or value)
    )
    if interactive_only and not is_interactive:
        return None
    if not interactive_only and not is_interactive and role not in SECONDARY_CONTENT_ROLES:
        return None

    return {
        "backend_id": backend_id,
        "frame_id": fid,
        "role": role,
        "name": name,
        "value": value,
        "description": redact_text(str(_ax_val(node.get("description")) or "").strip())[:80],
        "focusable": focusable,
        "disabled": bool(props.get("disabled")),
        "checked": _parse_tri_bool(props.get("checked")),
        "expanded": _parse_tri_bool(props.get("expanded")),
    }


def _extract_ax_candidates(
    raw_entries: list[tuple[str, dict[str, Any]]],
    *,
    interactive_only: bool,
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    seen_backend_ids: set[int] = set()
    for fid, node in raw_entries:
        cand = _node_to_ax_candidate(fid, node, interactive_only=interactive_only)
        if cand is None or cand["backend_id"] in seen_backend_ids:
            continue
        seen_backend_ids.add(cand["backend_id"])
        candidates.append(cand)
    return candidates


def _select_candidates_for_lookup(
    candidates: list[dict[str, Any]],
    max_elements: int,
) -> tuple[list[dict[str, Any]], bool]:
    # Cap backend DOM lookups before resolving geometry while preserving form/action controls.
    lookup_cap = min(len(candidates), max_elements * 2 + 40)
    if len(candidates) <= lookup_cap:
        return candidates, False
    priority_cands = [c for c in candidates if c["role"] in FORM_PRIORITY_ROLES]
    other_cands = [c for c in candidates if c["role"] not in FORM_PRIORITY_ROLES]
    selected = priority_cands[:lookup_cap] + other_cands[: max(0, lookup_cap - len(priority_cands))]
    return selected, True


def _build_ax_elements(
    selected_candidates: list[dict[str, Any]],
    bounds_list: list[ElementBounds | None],
    *,
    include_offscreen: bool,
    vp_w: float,
    vp_h: float,
) -> tuple[list[SnapshotElement], int]:
    elements: list[SnapshotElement] = []
    offscreen_count = 0
    for cand, bounds in zip(selected_candidates, bounds_list):
        if bounds is None:
            continue
        # Skip full-viewport inert generic backdrop masks so they never consume @e1.
        if (
            cand["role"] == "generic"
            and vp_w > 0
            and vp_h > 0
            and bounds.width >= vp_w * 0.90
            and bounds.height >= vp_h * 0.85
        ):
            continue
        if not include_offscreen and not _is_in_viewport(bounds, vp_w, vp_h):
            offscreen_count += 1
            continue
        elements.append(
            SnapshotElement(
                ref="",
                role=cand["role"],
                name=cand["name"],
                value=cand["value"],
                description=cand["description"],
                bounds=bounds,
                focusable=cand["focusable"],
                disabled=cand["disabled"],
                checked=cand["checked"],
                expanded=cand["expanded"],
                frame_id=cand["frame_id"],
                backend_node_id=int(cand["backend_id"]),
            )
        )
    return elements, offscreen_count


def _visual_order_key(el: SnapshotElement) -> tuple[int, float, float]:
    return (round(el.bounds.y / 12.0), round(el.bounds.x, 1), round(el.bounds.y, 1))


def _sort_and_truncate_elements(
    elements: list[SnapshotElement],
    max_elements: int,
    *,
    truncated: bool,
) -> tuple[list[SnapshotElement], bool]:
    if len(elements) <= max_elements:
        elements.sort(key=_visual_order_key)
        return elements, truncated
    form_els = sorted((el for el in elements if el.role in FORM_PRIORITY_ROLES), key=_visual_order_key)
    other_els = sorted((el for el in elements if el.role not in FORM_PRIORITY_ROLES), key=_visual_order_key)
    kept = form_els[:max_elements] + other_els[: max(0, max_elements - len(form_els))]
    return sorted(kept, key=_visual_order_key), True


async def _fetch_stage1_parallel(
    session: RawCdpSession, *, include_offscreen: bool, timeout: float
) -> tuple[dict[str, Any], list[str], tuple[Any, ...], list[dict[str, Any]]]:
    tasks = [
        asyncio.create_task(read_sanitized_page_info(session, timeout=min(4.0, timeout))),
        asyncio.create_task(session.get_all_frame_ids(timeout=min(3.0, timeout))),
        asyncio.create_task(collect_dom_supplement_full(session, include_offscreen=include_offscreen, timeout=min(2.5, timeout))),
        asyncio.create_task(session.send("Accessibility.getFullAXTree", {}, session_id=session.sid, timeout=timeout)),
    ]
    try:
        page_info, frame_ids, dom_res, main_ax_res = await asyncio.gather(*tasks)
    except BaseException:
        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    return page_info, frame_ids, dom_res, [n for n in (main_ax_res.get("nodes") or ()) if isinstance(n, dict)]


async def capture_ax_snapshot(
    session: RawCdpSession,
    *,
    interactive_only: bool = True,
    include_offscreen: bool = False,
    max_elements: int = 120,
    page_tab_count: int = 1,
    timeout: float = 8.0,
    clock: Clock | None = None,
    previous_snapshot: SnapshotPayload | None = None,
    region: str | dict[str, Any] | list[Any] | tuple[Any, ...] | None = None,
    selector: str | None = None,
    ref: str | None = None,
    store: ProfileStateStore | None = None,
) -> SnapshotPayload:
    """Build a compact zero-Runtime.enable AX snapshot with exact CSS bounds for `@eN` actions."""
    if max_elements <= 0 or max_elements > 500:
        raise InvalidArgsError(f"max_elements must be between 1 and 500, got {max_elements}")

    scope_bounds, scope_meta = await resolve_snapshot_scope_bounds(
        session, region=region, selector=selector, ref=ref, store=store, timeout=min(2.0, timeout)
    )
    clk = clock or DEFAULT_CLOCK
    page_info, frame_ids, (dom_clickables, dom_cards, content_fp, dom_overlay_detected, visual_targets), main_ax_nodes = (
        await _fetch_stage1_parallel(session, include_offscreen=include_offscreen, timeout=timeout)
    )
    vp = page_info.get("viewport") or {}
    vp_w, vp_h = float(vp.get("width") or 0.0), float(vp.get("height") or 0.0)
    raw_entries = await _fetch_ax_nodes_across_frames(
        session, frame_ids, timeout=timeout, main_frame_nodes=main_ax_nodes
    )
    candidates = _extract_ax_candidates(raw_entries, interactive_only=interactive_only)
    lookup_budget = max(max_elements, 240) if scope_bounds is not None else max_elements
    selected_candidates, truncated = _select_candidates_for_lookup(candidates, lookup_budget)
    sem = asyncio.Semaphore(32)
    bounds_list = await asyncio.gather(
        *[_resolve_backend_node_bounds(session, c["backend_id"], sem=sem, timeout=min(2.0, timeout)) for c in selected_candidates]
    )
    elements, offscreen_count = _build_ax_elements(
        selected_candidates, bounds_list, include_offscreen=include_offscreen, vp_w=vp_w, vp_h=vp_h
    )
    elements, occluded_count = await audit_ax_elements_visibility_detailed(
        session, elements, include_offscreen=include_offscreen, vp_w=vp_w, vp_h=vp_h, timeout=min(2.0, timeout)
    )
    offscreen_count += merge_dom_supplement(
        elements,
        dom_clickables,
        dom_cards,
        include_offscreen=include_offscreen,
        vp_w=vp_w,
        vp_h=vp_h,
    )
    if scope_bounds is not None:
        elements, _ = filter_elements_by_scope(elements, scope_bounds)
        truncated = False
    elements, truncated = _sort_and_truncate_elements(elements, max_elements, truncated=truncated)
    overlay_detected = bool(dom_overlay_detected or (occluded_count >= 6 and occluded_count >= len(elements)))

    now_utc = ensure_utc(clk.now()).isoformat()
    target_id = str(session.tab_id or "")
    url_clean = redact_url(str(page_info.get("url") or ""))
    url_fp = str(page_info.get("url_fingerprint") or "")
    title_clean = redact_text(str(page_info.get("title") or ""))
    scan_options: dict[str, Any] = {
        "interactive_only": bool(interactive_only),
        "include_offscreen": bool(include_offscreen),
        "max_elements": int(max_elements),
    }
    if scope_meta is not None:
        scan_options["region"] = scope_meta["bounds"] if scope_meta.get("type") == "region" else None
        scan_options["selector"] = scope_meta.get("selector")
        scan_options["ref"] = scope_meta.get("ref")

    delta_eligible, _ = can_compute_delta(
        target_id=target_id,
        url_fingerprint=url_fp,
        previous_snapshot=previous_snapshot,
        current_scan_options=scan_options,
    )
    if delta_eligible and previous_snapshot is not None:
        assign_stable_refs(elements, previous_snapshot)
    else:
        for idx, el in enumerate(elements, start=1):
            el.ref = f"@e{idx}"

    compact_text = _format_compact_snapshot(
        url=url_clean,
        title=title_clean,
        vp_w=vp_w,
        vp_h=vp_h,
        page_tab_count=page_tab_count,
        elements=elements,
        offscreen_count=offscreen_count,
        truncated=truncated,
        overlay_detected=overlay_detected,
        occluded_count=occluded_count,
    )
    if visual_targets:
        vis_parts = []
        for vt in visual_targets:
            kind = str(vt.get("kind") or "visual")
            lbl = f' "{vt["label"]}"' if vt.get("label") else ""
            vis_parts.append(f"{kind}{lbl} [{vt.get('x', 0)},{vt.get('y', 0)},{vt.get('w', 0)},{vt.get('h', 0)}]")
        compact_text = f"{compact_text}\n[VISUAL] " + "; ".join(vis_parts)
    pua_info = detect_pua_font_obfuscation(compact_text)
    if pua_info["detected"]:
        compact_text = (
            f"{compact_text}\n[WARN] font_obfuscation_detected "
            f"(pua_chars={pua_info['count']}; use screenshot --clip to read numeric values visually)"
        )
    return SnapshotPayload(
        snapshot_id=f"snap_{uuid4().hex[:10]}",
        target_id=target_id,
        url=url_clean,
        url_fingerprint=url_fp,
        title=title_clean,
        viewport=page_info["viewport"],
        scroll_x=float(page_info.get("scroll_x") or 0.0),
        scroll_y=float(page_info.get("scroll_y") or 0.0),
        element_count=len(elements),
        offscreen_count=offscreen_count,
        overlay_detected=overlay_detected,
        occluded_count=occluded_count,
        truncated=truncated,
        captured_at_utc=now_utc,
        content_fingerprint=content_fp,
        scan_options=scan_options,
        font_obfuscation_detected=bool(pua_info["detected"]),
        pua_char_count=int(pua_info["count"]),
        text=compact_text,
        elements=elements,
    )


def _collect_snapshot_pua_spans(elements: list[SnapshotElement]) -> list[dict[str, Any]]:
    """Extract exact CSS viewport bboxes for snapshot elements containing Private-Use-Area glyphs."""
    spans: list[dict[str, Any]] = []
    for el in elements:
        sample = next(
            (txt for txt in (el.name, el.value, el.description) if txt and detect_pua_font_obfuscation(txt)["detected"]),
            "",
        )
        if not sample:
            continue
        b = el.bounds
        x1 = max(0, int(b.x))
        y1 = max(0, int(b.y))
        w = max(1, int(b.x + b.width + 0.999) - x1)
        h = max(1, int(b.y + b.height + 0.999) - y1)
        spans.append({"ref": el.ref, "raw_text": sample[:60], "bbox": [x1, y1, w, h]})
        if len(spans) >= 30:
            break
    return spans


def serialize_snapshot_output(
    payload: SnapshotPayload,
    *,
    include_elements: bool = False,
    previous_snapshot: SnapshotPayload | None = None,
    since_requested: str | None = None,
) -> dict[str, Any]:
    """Return token-efficient snapshot dict (full compact or incremental `--since` delta)."""
    out = payload.model_dump() if include_elements else payload.model_dump(exclude={"elements"})
    if payload.font_obfuscation_detected:
        out["pua_spans"] = _collect_snapshot_pua_spans(payload.elements)
        out["font_obfuscation_hint"] = (
            "Detected custom WebFont Private-Use-Area glyphs; use targeted screenshot --clip on `pua_spans[*].bbox` to read numeric values visually."
        )
    if not since_requested:
        return out

    eligible, fallback_reason = can_compute_delta(
        target_id=payload.target_id,
        url_fingerprint=payload.url_fingerprint,
        previous_snapshot=previous_snapshot,
        current_scan_options=payload.scan_options or None,
    )
    if eligible and previous_snapshot is not None:
        delta_meta, delta_text = compute_snapshot_delta(payload, previous_snapshot)
        full_text = payload.text or ""
        if full_text and len(delta_text) >= len(full_text):
            out["delta_mode"] = False
            out["delta"] = {
                **delta_meta,
                "mode": "full_fallback",
                "requested_since": str(since_requested),
                "fallback_reason": "delta_larger_than_full",
                "delta_chars": len(delta_text),
                "full_chars": len(full_text),
            }
            return out
        out["text"] = delta_text
        out["delta_mode"] = True
        out["base_snapshot_id"] = previous_snapshot.snapshot_id
        out["delta"] = delta_meta
        return out

    out["delta_mode"] = False
    out["delta"] = {
        "mode": "full_fallback",
        "requested_since": str(since_requested),
        "fallback_reason": fallback_reason or "snapshot_not_found",
    }
    return out


def normalize_ref_token(ref: str) -> str:
    clean = str(ref or "").strip()
    if not clean:
        raise InvalidArgsError("Empty --ref value.", details={"ref": "", "reason": "invalid_ref_format", "stale_ref": False})
    m = _REF_TOKEN_RE.match(clean)
    if not m:
        raise InvalidArgsError(
            f"Invalid --ref value {clean!r} (expected @e1, @e2, ...).",
            details={"ref": clean, "reason": "invalid_ref_format", "stale_ref": False},
        )
    return f"@e{m.group(1)}"


def verify_snapshot_freshness(
    snap: SnapshotPayload,
    *,
    active_target_id: str | None,
    live_fence: dict[str, Any] | None = None,
    ref: str = "",
    scroll_tolerance_px: float = 48.0,
    viewport_tolerance_px: float = 40.0,
) -> None:
    """Guard against clicking stale `@eN` bounds after tab switch, navigation, resize, or scroll."""
    if active_target_id and snap.target_id and snap.target_id != active_target_id:
        raise TargetNotFoundError(
            f"Cached snapshot ({snap.snapshot_id}) belongs to a different tab; run `oone-browser snapshot` again.",
            code=ErrorCode.STALE_TARGET,
            details={"ref": ref, "reason": "tab_changed", "stale_ref": bool(ref), "snapshot_target_id": snap.target_id, "active_target_id": active_target_id},
        )
    if not live_fence:
        return

    live_fp = str(live_fence.get("url_fingerprint") or "")
    snap_fp = str(snap.url_fingerprint or "")
    if live_fp and snap_fp and live_fp != snap_fp:
        raise TargetNotFoundError(
            f"Page URL changed since snapshot {snap.snapshot_id}; run `oone-browser snapshot` before acting on {ref or 'cached ref'}.",
            code=ErrorCode.STALE_TARGET,
            details={"ref": ref, "reason": "url_changed", "stale_ref": bool(ref), "snapshot_url": snap.url, "live_url": str(live_fence.get("url") or "")},
        )

    live_vw = float(live_fence.get("viewport_w") or 0.0)
    live_vh = float(live_fence.get("viewport_h") or 0.0)
    if (
        live_vw > 0
        and live_vh > 0
        and snap.viewport.width > 0
        and snap.viewport.height > 0
        and (
            abs(live_vw - snap.viewport.width) > viewport_tolerance_px
            or abs(live_vh - snap.viewport.height) > viewport_tolerance_px
        )
    ):
        raise TargetNotFoundError(
            f"Viewport resized since snapshot {snap.snapshot_id}; run `oone-browser snapshot` again.",
            code=ErrorCode.STALE_TARGET,
            details={"ref": ref, "reason": "viewport_resized", "stale_ref": bool(ref), "snapshot_viewport": [snap.viewport.width, snap.viewport.height], "live_viewport": [live_vw, live_vh]},
        )

    if live_vw > 0 and live_vh > 0:
        live_sx = float(live_fence.get("scroll_x") or 0.0)
        live_sy = float(live_fence.get("scroll_y") or 0.0)
        if abs(live_sx - snap.scroll_x) > scroll_tolerance_px or abs(live_sy - snap.scroll_y) > scroll_tolerance_px:
            raise TargetNotFoundError(
                f"Page scrolled since snapshot {snap.snapshot_id}; run `oone-browser snapshot` to refresh coordinates.",
                code=ErrorCode.STALE_TARGET,
                details={"ref": ref, "reason": "page_scrolled", "stale_ref": bool(ref), "snapshot_scroll": [snap.scroll_x, snap.scroll_y], "live_scroll": [live_sx, live_sy]},
            )


def resolve_ref_target(
    store: ProfileStateStore,
    ref: str,
    *,
    active_target_id: str | None,
    live_fence: dict[str, Any] | None = None,
) -> SnapshotElement:
    """Resolve `@eN` against the active tab's latest cached AX snapshot, distinguishing stale vs unknown refs."""
    norm_ref = normalize_ref_token(ref)
    snap = store.load_snapshot(target_id=active_target_id) or store.load_snapshot()
    if snap is None or not snap.elements:
        prev_id = store.find_historical_ref_snapshot_id(norm_ref, target_id=active_target_id)
        if prev_id:
            raise TargetNotFoundError(
                f"Reference {norm_ref} is stale (prior snapshot {prev_id} superseded). Run `oone-browser snapshot` to refresh.",
                code=ErrorCode.STALE_TARGET,
                details={"ref": norm_ref, "reason": "stale_ref", "stale_ref": True, "previous_snapshot_id": prev_id},
            )
        raise InvalidArgsError(
            f"No cached snapshot available to resolve {norm_ref}. Run `oone-browser snapshot` first.",
            details={"ref": norm_ref, "reason": "no_snapshot", "stale_ref": False},
        )
    verify_snapshot_freshness(snap, active_target_id=active_target_id, live_fence=live_fence, ref=norm_ref)
    for elem in snap.elements:
        if elem.ref == norm_ref:
            return elem
    prev_id = store.find_historical_ref_snapshot_id(norm_ref, target_id=active_target_id, exclude_snapshot_id=snap.snapshot_id)
    if prev_id:
        raise TargetNotFoundError(
            f"Reference {norm_ref} is stale (existed in prior snapshot {prev_id}, missing from latest snapshot {snap.snapshot_id}). Run `oone-browser snapshot` to refresh.",
            code=ErrorCode.STALE_TARGET,
            details={"ref": norm_ref, "reason": "stale_ref", "stale_ref": True, "snapshot_id": snap.snapshot_id, "element_count": snap.element_count, "previous_snapshot_id": prev_id},
        )
    raise InvalidArgsError(
        f"Reference {norm_ref} not found in latest snapshot ({snap.snapshot_id}, {snap.element_count} elements). Run `oone-browser snapshot` to refresh.",
        details={"ref": norm_ref, "reason": "unknown_ref", "stale_ref": False, "snapshot_id": snap.snapshot_id, "element_count": snap.element_count},
    )
