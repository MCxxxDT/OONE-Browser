"""Zero-Runtime.enable read-only AX tree snapshot with exact CSS bounding boxes and @eN refs."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Any
from uuid import uuid4

from .core.clock import Clock, DEFAULT_CLOCK, ensure_utc
from .core.redaction import redact_text, redact_url
from .core.transport import RawCdpSession
from .errors import ErrorCode, InvalidArgsError, TargetNotFoundError
from .models import ElementBounds, SnapshotElement, SnapshotPayload
from .session_manager import read_sanitized_page_info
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


async def _resolve_backend_node_bounds(
    session: RawCdpSession,
    backend_node_id: int,
    *,
    sem: asyncio.Semaphore,
    timeout: float = 2.0,
) -> ElementBounds | None:
    """Read exact CSS viewport box via CDP DOM.getBoxModel / DOM.getContentQuads (zero JS)."""
    async with sem:
        with suppress(Exception):
            res = await session.send(
                "DOM.getBoxModel",
                {"backendNodeId": int(backend_node_id)},
                session_id=session.sid,
                timeout=timeout,
            )
            model = res.get("model")
            if isinstance(model, dict):
                for key in ("border", "padding", "content", "margin"):
                    bounds = _quad_to_bounds(model.get(key))
                    if bounds is not None:
                        return bounds
        with suppress(Exception):
            res = await session.send(
                "DOM.getContentQuads",
                {"backendNodeId": int(backend_node_id)},
                session_id=session.sid,
                timeout=timeout,
            )
            quads = res.get("quads")
            if isinstance(quads, list):
                for q in quads:
                    bounds = _quad_to_bounds(q)
                    if bounds is not None:
                        return bounds
        return None


def _is_in_viewport(bounds: ElementBounds, vp_w: float, vp_h: float) -> bool:
    if vp_w <= 0 or vp_h <= 0:
        return True
    if bounds.x + bounds.width <= 0 or bounds.y + bounds.height <= 0:
        return False
    if bounds.x >= vp_w or bounds.y >= vp_h:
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
) -> str:
    extra_parts: list[str] = []
    if offscreen_count > 0:
        extra_parts.append(f"{offscreen_count} offscreen; scroll or use --include-offscreen")
    if truncated:
        extra_parts.append("truncated")
    suffix = f" ({'; '.join(extra_parts)})" if extra_parts else ""
    header = (
        f"[page] {title or '(untitled)'} | {url or 'about:blank'} "
        f"| viewport={int(round(vp_w))}x{int(round(vp_h))} tabs={page_tab_count} "
        f"elements={len(elements)}{suffix}"
    )
    lines = [header]
    for el in elements:
        b = el.bounds
        parts = [el.ref, el.role]
        if el.name:
            parts.append(f'"{el.name}"')
        if el.value and el.value != el.name:
            parts.append(f'val="{el.value}"')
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


async def capture_ax_snapshot(
    session: RawCdpSession,
    *,
    interactive_only: bool = True,
    include_offscreen: bool = False,
    max_elements: int = 120,
    page_tab_count: int = 1,
    timeout: float = 8.0,
    clock: Clock | None = None,
) -> SnapshotPayload:
    """Build a compact zero-Runtime.enable AX snapshot with exact CSS bounds for `@eN` actions."""
    if max_elements <= 0 or max_elements > 500:
        raise InvalidArgsError(f"max_elements must be between 1 and 500, got {max_elements}")

    clk = clock or DEFAULT_CLOCK
    page_info = await read_sanitized_page_info(session, timeout=min(4.0, timeout))
    vp = page_info.get("viewport") or {}
    vp_w = float(vp.get("width") or 0.0)
    vp_h = float(vp.get("height") or 0.0)

    # Collect AX nodes across main frame and any same-target child frames cleanly.
    raw_entries: list[tuple[str, dict[str, Any]]] = []
    frame_ids = await session.get_all_frame_ids(timeout=min(3.0, timeout))
    if not frame_ids:
        res = await session.send("Accessibility.getFullAXTree", {}, session_id=session.sid, timeout=timeout)
        for node in res.get("nodes") or ():
            if isinstance(node, dict):
                raw_entries.append(("", node))
    else:
        for idx, fid in enumerate(frame_ids):
            params: dict[str, Any] = {} if idx == 0 else {"frameId": fid}
            try:
                res = await session.send(
                    "Accessibility.getFullAXTree",
                    params,
                    session_id=session.sid,
                    timeout=min(4.0, timeout),
                )
            except Exception:
                if idx == 0:
                    raise
                continue
            for node in res.get("nodes") or ():
                if isinstance(node, dict):
                    raw_entries.append((fid, node))

    candidates: list[dict[str, Any]] = []
    seen_backend_ids: set[int] = set()
    for fid, node in raw_entries:
        if bool(node.get("ignored")):
            continue
        backend_id = node.get("backendDOMNodeId")
        if not isinstance(backend_id, int) or backend_id <= 0 or backend_id in seen_backend_ids:
            continue

        role = str(_ax_val(node.get("role")) or "").strip().lower()
        if not role or role in {"none", "presentation", "inlinetextbox", "linebreak"}:
            continue

        props = _extract_ax_properties(node)
        focusable = bool(props.get("focusable"))
        disabled = bool(props.get("disabled"))
        if bool(props.get("hidden")):
            continue

        name = redact_text(str(_ax_val(node.get("name")) or "").strip())[:100]
        value = redact_text(str(_ax_val(node.get("value")) or "").strip())[:80]
        description = redact_text(str(_ax_val(node.get("description")) or "").strip())[:80]

        is_interactive = (
            role in INTERACTIVE_AX_ROLES
            or (focusable and role in {"generic", "gridcell", "row", "listitem", "cell", "img", "group"} and bool(name or value))
        )
        if interactive_only and not is_interactive:
            continue
        if not interactive_only and not is_interactive and role not in SECONDARY_CONTENT_ROLES:
            continue

        checked_raw = props.get("checked")
        checked: bool | None = (
            True if checked_raw in {True, "true"} else False if checked_raw in {False, "false"} else None
        )
        expanded_raw = props.get("expanded")
        expanded: bool | None = (
            True if expanded_raw in {True, "true"} else False if expanded_raw in {False, "false"} else None
        )

        seen_backend_ids.add(backend_id)
        candidates.append(
            {
                "backend_id": backend_id,
                "frame_id": fid,
                "role": role,
                "name": name,
                "value": value,
                "description": description,
                "focusable": focusable,
                "disabled": disabled,
                "checked": checked,
                "expanded": expanded,
            }
        )

    # Cap backend DOM lookups before resolving geometry so giant DOMs remain fast.
    lookup_cap = min(len(candidates), max_elements * 2 + 40)
    sem = asyncio.Semaphore(16)
    bounds_list = await asyncio.gather(
        *[
            _resolve_backend_node_bounds(session, c["backend_id"], sem=sem, timeout=min(2.0, timeout))
            for c in candidates[:lookup_cap]
        ]
    )

    elements: list[SnapshotElement] = []
    offscreen_count = 0
    truncated = len(candidates) > lookup_cap
    for cand, bounds in zip(candidates[:lookup_cap], bounds_list):
        if bounds is None:
            continue
        if not include_offscreen and not _is_in_viewport(bounds, vp_w, vp_h):
            offscreen_count += 1
            continue
        if len(elements) >= max_elements:
            truncated = True
            break
        ref = f"@e{len(elements) + 1}"
        elements.append(
            SnapshotElement(
                ref=ref,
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
            )
        )

    now_utc = ensure_utc(clk.now()).isoformat()
    url_clean = redact_url(str(page_info.get("url") or ""))
    title_clean = redact_text(str(page_info.get("title") or ""))
    compact_text = _format_compact_snapshot(
        url=url_clean,
        title=title_clean,
        vp_w=vp_w,
        vp_h=vp_h,
        page_tab_count=page_tab_count,
        elements=elements,
        offscreen_count=offscreen_count,
        truncated=truncated,
    )
    return SnapshotPayload(
        snapshot_id=f"snap_{uuid4().hex[:10]}",
        target_id=str(session.tab_id or ""),
        url=url_clean,
        title=title_clean,
        viewport=page_info["viewport"],
        element_count=len(elements),
        offscreen_count=offscreen_count,
        truncated=truncated,
        captured_at_utc=now_utc,
        text=compact_text,
        elements=elements,
    )


def serialize_snapshot_output(
    payload: SnapshotPayload,
    *,
    include_elements: bool = False,
) -> dict[str, Any]:
    """Return token-efficient snapshot dict (omitting redundant `elements` array by default)."""
    if include_elements:
        return payload.model_dump()
    return payload.model_dump(exclude={"elements"})


def normalize_ref_token(ref: str) -> str:
    clean = str(ref or "").strip()
    if not clean:
        raise InvalidArgsError("Empty --ref value.")
    if not clean.startswith("@"):
        clean = f"@{clean}"
    return clean


def resolve_ref_target(
    store: ProfileStateStore,
    ref: str,
    *,
    active_target_id: str | None,
) -> SnapshotElement:
    """Resolve `@eN` against the profile's latest cached AX snapshot, guarding against stale tabs."""
    norm_ref = normalize_ref_token(ref)
    snap = store.load_snapshot()
    if snap is None or not snap.elements:
        raise InvalidArgsError(
            f"No cached snapshot available to resolve {norm_ref}. Run `oone-browser snapshot` first.",
            details={"ref": norm_ref},
        )
    if active_target_id and snap.target_id and snap.target_id != active_target_id:
        raise TargetNotFoundError(
            f"Cached snapshot ({snap.snapshot_id}) belongs to a different tab; run `oone-browser snapshot` again.",
            code=ErrorCode.STALE_TARGET,
            details={"ref": norm_ref, "snapshot_target_id": snap.target_id, "active_target_id": active_target_id},
        )
    for elem in snap.elements:
        if elem.ref == norm_ref:
            return elem
    raise InvalidArgsError(
        f"Reference {norm_ref} not found in latest snapshot ({snap.snapshot_id}, {snap.element_count} elements). "
        "Run `oone-browser snapshot` to refresh.",
        details={"ref": norm_ref, "snapshot_id": snap.snapshot_id, "element_count": snap.element_count},
    )
