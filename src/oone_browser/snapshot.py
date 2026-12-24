"""Zero-Runtime.enable read-only AX tree snapshot with exact CSS bounding boxes and @eN refs."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import json
from typing import Any
from uuid import uuid4

from .core.clock import Clock, DEFAULT_CLOCK, ensure_utc
from .core.redaction import redact_text, redact_url
from .core.transport import RawCdpSession
from .errors import ErrorCode, InvalidArgsError, OoneBrowserError, TargetNotFoundError
from .models import ElementBounds, SnapshotElement, SnapshotPayload
from .session_manager import read_sanitized_page_info
from .snapshot_delta import assign_stable_refs, can_compute_delta, compute_snapshot_delta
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


_DOM_SUPPLEMENT_JS_TEMPLATE = r"""
(() => {
  const INCLUDE_OFFSCREEN = __INCLUDE_OFFSCREEN__;
  const vw = window.innerWidth || document.documentElement.clientWidth || 1280;
  const vh = window.innerHeight || document.documentElement.clientHeight || 800;
  const SKIP_TEXT_TAGS = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'SVG']);
  const fastText = (el) => {
    // Avoid el.innerText inside large loops because it forces full synchronous layout reflow.
    if (!el) return '';
    if (el.childElementCount === 0) {
      return String(el.textContent || '').replace(/\s+/g, ' ').trim();
    }
    const parts = [];
    const stack = [el];
    let budget = 64;
    while (stack.length > 0 && budget > 0) {
      const node = stack.pop();
      if (!node) continue;
      if (node.nodeType === 3) {
        const s = String(node.nodeValue || '').trim();
        if (s) parts.push(s);
        continue;
      }
      if (node.nodeType !== 1) continue;
      if (node !== el) {
        if (SKIP_TEXT_TAGS.has(node.tagName) || node.hidden || node.getAttribute('aria-hidden') === 'true') {
          continue;
        }
      }
      budget--;
      const kids = node.childNodes;
      for (let k = kids.length - 1; k >= 0; k--) {
        stack.push(kids[k]);
      }
    }
    return parts.join(' ').replace(/\s+/g, ' ').trim();
  };
  const inVp = (rc) => rc.right > 0 && rc.bottom > 0 && rc.left < vw && rc.top < vh;
  const isTopmost = (el, rc) => {
    if (!inVp(rc)) return true;
    const cx = Math.max(1, Math.min(vw - 2, rc.left + rc.width / 2));
    const cy = Math.max(1, Math.min(vh - 2, rc.top + rc.height / 2));
    const top = document.elementFromPoint(cx, cy);
    if (!top) return true;
    return top === el || el.contains(top) || top.contains(el);
  };

  const clickables = [];
  const cards = [];
  const nodes = document.querySelectorAll(
    'li, div, span, label, p, article, section, [role="button"], [role="tab"], [role="menuitem"], [role="option"], [contenteditable="true"], [tabindex]'
  );
  const NATIVE_TAGS = new Set(['A', 'BUTTON', 'INPUT', 'TEXTAREA', 'SELECT', 'OPTION']);
  const MAX_SCAN = 2500;
  const step = nodes.length > MAX_SCAN ? Math.ceil(nodes.length / MAX_SCAN) : 1;

  for (let i = 0; i < nodes.length; i += step) {
    const el = nodes[i];
    if (NATIVE_TAGS.has(el.tagName)) continue;
    const rc = el.getBoundingClientRect();
    if (rc.width < 16 || rc.height < 14) continue;
    if (rc.width > vw * 0.96 && rc.height > vh * 0.72) continue;
    if (!INCLUDE_OFFSCREEN && !inVp(rc)) continue;

    // Single computed-style read per candidate element (never double-read).
    const st = window.getComputedStyle(el);
    if (!st || st.display === 'none' || st.visibility === 'hidden') continue;
    const op = parseFloat(st.opacity || '1');
    if (!Number.isNaN(op) && op < 0.05) continue;

    const cursor = st.cursor || '';
    const roleAttr = (el.getAttribute('role') || '').toLowerCase();
    const isCE = el.getAttribute('contenteditable') === 'true' || el.isContentEditable;
    const tabIdx = el.getAttribute('tabindex');
    const hasInteractiveHint =
      cursor === 'pointer' ||
      isCE ||
      ['button', 'tab', 'menuitem', 'option', 'switch', 'checkbox', 'radio'].includes(roleAttr) ||
      (tabIdx !== null && tabIdx !== '-1') ||
      el.hasAttribute('onclick');

    const isCardCandidate =
      (el.tagName === 'LI' || el.tagName === 'ARTICLE' || (cursor === 'pointer' && el.tagName === 'DIV')) &&
      rc.width >= 110 &&
      rc.height >= 36 &&
      rc.height <= 280;

    if (!hasInteractiveHint && !isCardCandidate) continue;

    const txt = fastText(el);
    if (!txt) continue;

    // 1. Capture visible list/card containers (enriches AX links with card summary or captures SPA list items)
    if (isCardCandidate && txt.length >= 4 && txt.length <= 220 && cards.length < 90) {
      if (isTopmost(el, rc)) {
        cards.push({
          x: Math.round(rc.left * 10) / 10,
          y: Math.round(rc.top * 10) / 10,
          w: Math.round(rc.width * 10) / 10,
          h: Math.round(rc.height * 10) / 10,
          text: txt.slice(0, 140),
          clickable: hasInteractiveHint,
        });
      }
      if (cards.length >= 90 && !hasInteractiveHint) continue;
    }

    if (!hasInteractiveHint) continue;
    if (rc.height > 120 || txt.length > 90) continue;
    // Skip wrapper elements that contain multiple distinct child clickables unless this is a compact leaf control
    if (el.children.length > 0 && el.querySelectorAll('a, button, input, li').length >= 2) continue;
    if (!isTopmost(el, rc)) continue;

    clickables.push({
      role: isCE ? 'textbox' : (roleAttr || 'clickable'),
      x: Math.round(rc.left * 10) / 10,
      y: Math.round(rc.top * 10) / 10,
      w: Math.round(rc.width * 10) / 10,
      h: Math.round(rc.height * 10) / 10,
      text: txt.slice(0, 90),
      disabled: el.getAttribute('aria-disabled') === 'true' || /\bdisabled\b/i.test(String(el.className || '')),
    });
    if (clickables.length >= 120) break;
  }

  return JSON.stringify({ clickables, cards });
})()
"""


def _bounds_overlap_ratio(a: ElementBounds, b: ElementBounds) -> float:
    ix1 = max(a.x, b.x)
    iy1 = max(a.y, b.y)
    ix2 = min(a.x + a.width, b.x + b.width)
    iy2 = min(a.y + a.height, b.y + b.height)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    min_area = max(1.0, min(a.width * a.height, b.width * b.height))
    return inter / min_area


def _bounds_contains_center(container: ElementBounds, inner: ElementBounds) -> bool:
    return (
        container.x - 4.0 <= inner.center_x <= container.x + container.width + 4.0
        and container.y - 4.0 <= inner.center_y <= container.y + container.height + 4.0
    )


async def _collect_dom_clickable_supplement(
    session: RawCdpSession,
    *,
    include_offscreen: bool,
    timeout: float = 2.5,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read-only isolated-world visual DOM scan for Vue/React `cursor:pointer` items & card metadata."""
    expr = _DOM_SUPPLEMENT_JS_TEMPLATE.replace(
        "__INCLUDE_OFFSCREEN__", "true" if include_offscreen else "false"
    )
    with suppress(Exception):
        raw = await session.evaluate_isolated(expr, timeout=timeout)
        if isinstance(raw, str) and raw.startswith("{"):
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                clickables = [c for c in (parsed.get("clickables") or ()) if isinstance(c, dict)]
                cards = [c for c in (parsed.get("cards") or ()) if isinstance(c, dict)]
                return clickables, cards
    return [], []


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
) -> SnapshotPayload:
    """Build a compact zero-Runtime.enable AX snapshot with exact CSS bounds for `@eN` actions."""
    if max_elements <= 0 or max_elements > 500:
        raise InvalidArgsError(f"max_elements must be between 1 and 500, got {max_elements}")

    clk = clock or DEFAULT_CLOCK
    # Run independent read-only probes concurrently over the single CDP WebSocket.
    page_info, frame_ids, (dom_clickables, dom_cards) = await asyncio.gather(
        read_sanitized_page_info(session, timeout=min(4.0, timeout)),
        session.get_all_frame_ids(timeout=min(3.0, timeout)),
        _collect_dom_clickable_supplement(
            session,
            include_offscreen=include_offscreen,
            timeout=min(2.5, timeout),
        ),
    )
    vp = page_info.get("viewport") or {}
    vp_w = float(vp.get("width") or 0.0)
    vp_h = float(vp.get("height") or 0.0)

    # Collect AX nodes across main frame and any same-target child frames concurrently.
    raw_entries: list[tuple[str, dict[str, Any]]] = []
    if not frame_ids:
        res = await session.send("Accessibility.getFullAXTree", {}, session_id=session.sid, timeout=timeout)
        for node in res.get("nodes") or ():
            if isinstance(node, dict):
                raw_entries.append(("", node))
    else:
        async def _fetch_frame_ax(idx: int, fid: str) -> tuple[str, list[dict[str, Any]]]:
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
        for fid, nodes in frame_results:
            for node in nodes:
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

    # Cap backend DOM lookups before resolving geometry so giant DOMs remain fast,
    # while ALWAYS preserving high-priority form/action controls ahead of long link/list menus.
    lookup_cap = min(len(candidates), max_elements * 2 + 40)
    truncated = len(candidates) > lookup_cap
    if len(candidates) > lookup_cap:
        priority_cands = [c for c in candidates if c["role"] in FORM_PRIORITY_ROLES]
        other_cands = [c for c in candidates if c["role"] not in FORM_PRIORITY_ROLES]
        selected_candidates = priority_cands[:lookup_cap] + other_cands[: max(0, lookup_cap - len(priority_cands))]
    else:
        selected_candidates = candidates

    sem = asyncio.Semaphore(32)
    bounds_list = await asyncio.gather(
        *[
            _resolve_backend_node_bounds(session, c["backend_id"], sem=sem, timeout=min(2.0, timeout))
            for c in selected_candidates
        ]
    )

    elements: list[SnapshotElement] = []
    offscreen_count = 0
    for cand, bounds in zip(selected_candidates, bounds_list):
        if bounds is None:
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

    # 1. Enrich AX link/button elements that sit inside a richer card container with summary metadata.
    parsed_cards: list[tuple[dict[str, Any], ElementBounds]] = []
    for card in dom_cards:
        try:
            cx, cy = float(card["x"]), float(card["y"])
            cw, ch = float(card["w"]), float(card["h"])
            if cw < 20.0 or ch < 16.0:
                continue
            cb = ElementBounds(
                x=round(cx, 1),
                y=round(cy, 1),
                width=round(cw, 1),
                height=round(ch, 1),
                center_x=round(cx + cw / 2.0, 1),
                center_y=round(cy + ch / 2.0, 1),
            )
            parsed_cards.append((card, cb))
        except (TypeError, ValueError, KeyError):
            continue

    # Match innermost containing card to AX links/buttons lacking summary descriptions.
    parsed_cards.sort(key=lambda pair: pair[1].width * pair[1].height)
    enriched_card_indices: set[int] = set()
    for el in elements:
        if el.role not in {"link", "button"} or not el.name or el.description:
            continue
        for c_idx, (card, cb) in enumerate(parsed_cards):
            if not _bounds_contains_center(cb, el.bounds):
                continue
            card_txt = redact_text(str(card.get("text") or "").strip())
            if not card_txt or len(card_txt) <= len(el.name) + 3:
                continue
            extra = card_txt.replace(el.name, "").strip(" ·|-/\t\n")
            if extra:
                el.description = extra[:90]
                enriched_card_indices.add(c_idx)
            break

    def _is_duplicate_of_existing(cand_bounds: ElementBounds, cand_text: str) -> bool:
        low_txt = cand_text.lower()
        for ex in elements:
            dist_center = abs(ex.bounds.center_x - cand_bounds.center_x) + abs(
                ex.bounds.center_y - cand_bounds.center_y
            )
            ov = _bounds_overlap_ratio(ex.bounds, cand_bounds)
            if dist_center <= 16.0 or ov >= 0.65:
                ex_txt = (ex.name or "").lower()
                if not low_txt or not ex_txt or low_txt == ex_txt or low_txt in ex_txt or ex_txt in low_txt:
                    return True
        return False

    # 2. Append uncaptured clickable Vue/React controls (filter pills, icon buttons, custom tabs).
    for item in dom_clickables:
        try:
            ix, iy = float(item["x"]), float(item["y"])
            iw, ih = float(item["w"]), float(item["h"])
            if iw < 12.0 or ih < 12.0:
                continue
            ib = ElementBounds(
                x=round(ix, 1),
                y=round(iy, 1),
                width=round(iw, 1),
                height=round(ih, 1),
                center_x=round(ix + iw / 2.0, 1),
                center_y=round(iy + ih / 2.0, 1),
            )
        except (TypeError, ValueError, KeyError):
            continue
        if not include_offscreen and not _is_in_viewport(ib, vp_w, vp_h):
            offscreen_count += 1
            continue
        txt = redact_text(str(item.get("text") or "").strip())[:100]
        if not txt or _is_duplicate_of_existing(ib, txt):
            continue
        role = str(item.get("role") or "clickable").strip().lower()
        elements.append(
            SnapshotElement(
                ref="",
                role=role,
                name=txt,
                bounds=ib,
                focusable=True,
                disabled=bool(item.get("disabled")),
            )
        )

    # 3. Append clickable list/card items that had NO AX link/button inside them (common in SPA frameworks).
    for c_idx, (card, cb) in enumerate(parsed_cards):
        if c_idx in enriched_card_indices or not bool(card.get("clickable")):
            continue
        if not include_offscreen and not _is_in_viewport(cb, vp_w, vp_h):
            offscreen_count += 1
            continue
        txt = redact_text(str(card.get("text") or "").strip())[:120]
        if not txt:
            continue
        # Skip card if any existing AX/clickable element inside it already covers nearly the same text.
        if any(
            _bounds_contains_center(cb, ex.bounds)
            and ex.name
            and (ex.name in txt and len(ex.name) >= len(txt) * 0.65)
            for ex in elements
        ):
            continue
        if _is_duplicate_of_existing(cb, txt):
            continue
        elements.append(
            SnapshotElement(
                ref="",
                role="card",
                name=txt,
                bounds=cb,
                focusable=True,
            )
        )

    # 4. Sort in natural visual reading order (top-to-bottom 12px bands, left-to-right) and
    #    preserve form/action controls ahead of long link/card lists when truncating to `max_elements`.
    def _visual_order_key(el: SnapshotElement) -> tuple[int, float, float]:
        return (int(round(el.bounds.y / 12.0)), round(el.bounds.x, 1), round(el.bounds.y, 1))

    if len(elements) > max_elements:
        truncated = True
        form_els = sorted((el for el in elements if el.role in FORM_PRIORITY_ROLES), key=_visual_order_key)
        other_els = sorted((el for el in elements if el.role not in FORM_PRIORITY_ROLES), key=_visual_order_key)
        kept = form_els[:max_elements] + other_els[: max(0, max_elements - len(form_els))]
        elements = sorted(kept, key=_visual_order_key)
    else:
        elements.sort(key=_visual_order_key)

    now_utc = ensure_utc(clk.now()).isoformat()
    target_id = str(session.tab_id or "")
    url_clean = redact_url(str(page_info.get("url") or ""))
    url_fp = str(page_info.get("url_fingerprint") or "")
    title_clean = redact_text(str(page_info.get("title") or ""))
    scroll_x = float(page_info.get("scroll_x") or 0.0)
    scroll_y = float(page_info.get("scroll_y") or 0.0)

    delta_eligible, _ = can_compute_delta(
        target_id=target_id,
        url_fingerprint=url_fp,
        previous_snapshot=previous_snapshot,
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
    )
    return SnapshotPayload(
        snapshot_id=f"snap_{uuid4().hex[:10]}",
        target_id=target_id,
        url=url_clean,
        url_fingerprint=url_fp,
        title=title_clean,
        viewport=page_info["viewport"],
        scroll_x=scroll_x,
        scroll_y=scroll_y,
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
    previous_snapshot: SnapshotPayload | None = None,
    since_requested: str | None = None,
) -> dict[str, Any]:
    """Return token-efficient snapshot dict (full compact or incremental `--since` delta)."""
    out = payload.model_dump() if include_elements else payload.model_dump(exclude={"elements"})
    if not since_requested:
        return out

    eligible, fallback_reason = can_compute_delta(
        target_id=payload.target_id,
        url_fingerprint=payload.url_fingerprint,
        previous_snapshot=previous_snapshot,
    )
    if eligible and previous_snapshot is not None:
        delta_meta, delta_text = compute_snapshot_delta(payload, previous_snapshot)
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
        raise InvalidArgsError("Empty --ref value.")
    if not clean.startswith("@"):
        clean = f"@{clean}"
    return clean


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
            details={
                "ref": ref,
                "reason": "tab_changed",
                "snapshot_target_id": snap.target_id,
                "active_target_id": active_target_id,
            },
        )
    if not live_fence:
        return

    live_fp = str(live_fence.get("url_fingerprint") or "")
    snap_fp = str(snap.url_fingerprint or "")
    if live_fp and snap_fp and live_fp != snap_fp:
        raise TargetNotFoundError(
            f"Page URL changed since snapshot {snap.snapshot_id}; run `oone-browser snapshot` before acting on {ref or 'cached ref'}.",
            code=ErrorCode.STALE_TARGET,
            details={
                "ref": ref,
                "reason": "url_changed",
                "snapshot_url": snap.url,
                "live_url": str(live_fence.get("url") or ""),
            },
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
            details={
                "ref": ref,
                "reason": "viewport_resized",
                "snapshot_viewport": [snap.viewport.width, snap.viewport.height],
                "live_viewport": [live_vw, live_vh],
            },
        )

    if live_vw > 0 and live_vh > 0:
        live_sx = float(live_fence.get("scroll_x") or 0.0)
        live_sy = float(live_fence.get("scroll_y") or 0.0)
        if abs(live_sx - snap.scroll_x) > scroll_tolerance_px or abs(live_sy - snap.scroll_y) > scroll_tolerance_px:
            raise TargetNotFoundError(
                f"Page scrolled since snapshot {snap.snapshot_id}; run `oone-browser snapshot` to refresh coordinates.",
                code=ErrorCode.STALE_TARGET,
                details={
                    "ref": ref,
                    "reason": "page_scrolled",
                    "snapshot_scroll": [snap.scroll_x, snap.scroll_y],
                    "live_scroll": [live_sx, live_sy],
                },
            )


def resolve_ref_target(
    store: ProfileStateStore,
    ref: str,
    *,
    active_target_id: str | None,
    live_fence: dict[str, Any] | None = None,
) -> SnapshotElement:
    """Resolve `@eN` against the profile's latest cached AX snapshot, guarding against stale pages."""
    norm_ref = normalize_ref_token(ref)
    snap = store.load_snapshot()
    if snap is None or not snap.elements:
        raise InvalidArgsError(
            f"No cached snapshot available to resolve {norm_ref}. Run `oone-browser snapshot` first.",
            details={"ref": norm_ref},
        )
    verify_snapshot_freshness(
        snap,
        active_target_id=active_target_id,
        live_fence=live_fence,
        ref=norm_ref,
    )
    for elem in snap.elements:
        if elem.ref == norm_ref:
            return elem
    raise InvalidArgsError(
        f"Reference {norm_ref} not found in latest snapshot ({snap.snapshot_id}, {snap.element_count} elements). "
        "Run `oone-browser snapshot` to refresh.",
        details={"ref": norm_ref, "snapshot_id": snap.snapshot_id, "element_count": snap.element_count},
    )
