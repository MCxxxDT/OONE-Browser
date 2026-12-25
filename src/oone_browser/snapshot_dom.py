"""Isolated-world DOM supplement probe & merge helpers for AX snapshots."""

from __future__ import annotations

from contextlib import suppress
import json
from typing import Any

from .core.redaction import redact_text
from .core.transport import RawCdpSession
from .models import ElementBounds, SnapshotElement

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

  // Detect unlabeled icon-only close buttons in the top-right corner of visible modal dialogs.
  const dialogRoots = document.querySelectorAll('[role="dialog"], [role="alertdialog"], [aria-modal="true"]');
  const closeGlyphRe = /^[×✕✖✖️xX]$/;
  const scannedClose = new Set();
  const tryPushClose = (el, dRect) => {
    if (!el || scannedClose.has(el) || clickables.length >= 120) return;
    const r = el.getBoundingClientRect();
    if (r.width < 16 || r.height < 16 || r.width > 56 || r.height > 56) return;
    if (r.right < dRect.left + dRect.width * 0.65 || r.top > dRect.top + dRect.height * 0.35) return;
    if (!inVp(r) || !isTopmost(el, r)) return;
    const st = window.getComputedStyle(el);
    if (!st || st.display === 'none' || st.visibility === 'hidden' || st.pointerEvents === 'none') return;
    const txt = String(el.textContent || '').trim();
    const aria = String(el.getAttribute('aria-label') || el.getAttribute('title') || '').trim();
    const hasSvg = el.tagName.toLowerCase() === 'svg' || Boolean(el.querySelector && el.querySelector('svg'));
    if (aria || (!hasSvg && !closeGlyphRe.test(txt))) return;
    if (txt && !closeGlyphRe.test(txt)) return;
    if (st.cursor !== 'pointer' && el.tagName.toLowerCase() !== 'button' && el.tagName.toLowerCase() !== 'svg') return;
    scannedClose.add(el);
    clickables.push({
      role: 'button',
      x: Math.round(r.left * 10) / 10,
      y: Math.round(r.top * 10) / 10,
      w: Math.round(r.width * 10) / 10,
      h: Math.round(r.height * 10) / 10,
      text: 'close (icon)',
      disabled: false,
    });
  };
  for (let d = 0; d < dialogRoots.length; d++) {
    const dlg = dialogRoots[d];
    const dRect = dlg.getBoundingClientRect();
    if (dRect.width < 180 || dRect.height < 120 || !inVp(dRect)) continue;
    const iconCands = dlg.querySelectorAll('button, [role="button"], svg, div, span');
    for (let j = 0; j < Math.min(iconCands.length, 200); j++) {
      tryPushClose(iconCands[j], dRect);
    }
  }
  // Fallback for centered modal overlays without ARIA dialog roles:
  // Pattern A: a fixed/absolute centered dialog container directly.
  // Pattern B: a relative/static centered card wrapped by a full-viewport fixed/absolute backdrop.
  const hasFullVpOverlayAncestor = (el) => {
    let anc = el ? el.parentElement : null;
    for (let k = 0; anc && anc !== document.body && k < 3; k++) {
      const ast = window.getComputedStyle(anc);
      const ar = anc.getBoundingClientRect();
      const az = parseInt(ast ? ast.zIndex : '', 10);
      if (
        ast &&
        (ast.position === 'fixed' || ast.position === 'absolute') &&
        ar.width >= vw * 0.90 && ar.height >= vh * 0.85 &&
        ((!Number.isNaN(az) && az >= 10) || anc.getAttribute('role') === 'presentation')
      ) {
        return true;
      }
      anc = anc.parentElement;
    }
    return false;
  };
  const centerTop = document.elementFromPoint(vw / 2, vh / 2);
  let cur = centerTop;
  let bestCard = null;
  let bestRect = null;
  for (let depth = 0; cur && cur !== document.body && depth < 14; depth++) {
    const st = window.getComputedStyle(cur);
    const cr = cur.getBoundingClientRect();
    const isFullVp = cr.width >= vw * 0.92 && cr.height >= vh * 0.85;
    const isDirectOverlay = Boolean(st && (st.position === 'fixed' || st.position === 'absolute'));
    if (isDirectOverlay && isFullVp) {
      break;
    }
    const isCardSize =
      cr.width >= 260 && cr.width <= vw * 0.92 &&
      cr.height >= 180 && cr.height <= vh * 0.92 &&
      (cr.width * cr.height) >= (vw * vh * 0.14);
    const isCentered =
      Math.abs((cr.left + cr.width / 2) - vw / 2) <= vw * 0.16 &&
      Math.abs((cr.top + cr.height / 2) - vh / 2) <= vh * 0.16;
    if (isCardSize && isCentered && (isDirectOverlay || hasFullVpOverlayAncestor(cur))) {
      bestCard = cur;
      bestRect = cr;
      if (isDirectOverlay) break;
    }
    cur = cur.parentElement;
  }
  if (bestCard && bestRect) {
    const iconCands = bestCard.querySelectorAll('svg, [class*="close" i], button');
    for (let j = 0; j < Math.min(iconCands.length, 60); j++) {
      tryPushClose(iconCands[j], bestRect);
    }
  }

  return JSON.stringify({ clickables, cards });
})()
"""


def bounds_overlap_ratio(a: ElementBounds, b: ElementBounds) -> float:
    ix1 = max(a.x, b.x)
    iy1 = max(a.y, b.y)
    ix2 = min(a.x + a.width, b.x + b.width)
    iy2 = min(a.y + a.height, b.y + b.height)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    min_area = max(1.0, min(a.width * a.height, b.width * b.height))
    return inter / min_area


def bounds_contains_center(container: ElementBounds, inner: ElementBounds) -> bool:
    return (
        container.x - 4.0 <= inner.center_x <= container.x + container.width + 4.0
        and container.y - 4.0 <= inner.center_y <= container.y + container.height + 4.0
    )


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


def _parse_dom_box(item: dict[str, Any], *, min_w: float, min_h: float) -> ElementBounds | None:
    try:
        x, y = float(item["x"]), float(item["y"])
        w, h = float(item["w"]), float(item["h"])
    except (TypeError, ValueError, KeyError):
        return None
    if w < min_w or h < min_h:
        return None
    return ElementBounds(
        x=round(x, 1),
        y=round(y, 1),
        width=round(w, 1),
        height=round(h, 1),
        center_x=round(x + w / 2.0, 1),
        center_y=round(y + h / 2.0, 1),
    )


def _is_duplicate_of_existing(
    elements: list[SnapshotElement],
    cand_bounds: ElementBounds,
    cand_text: str,
) -> bool:
    low_txt = cand_text.lower()
    for ex in elements:
        dist_center = abs(ex.bounds.center_x - cand_bounds.center_x) + abs(
            ex.bounds.center_y - cand_bounds.center_y
        )
        ov = bounds_overlap_ratio(ex.bounds, cand_bounds)
        if dist_center <= 16.0 or ov >= 0.65:
            ex_txt = f"{ex.name or ''} {ex.description or ''}".strip().lower()
            if not low_txt or not ex_txt or low_txt == ex_txt or low_txt in ex_txt or ex_txt in low_txt:
                return True
    return False


async def collect_dom_clickable_supplement(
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


def _parse_and_sort_cards(dom_cards: list[dict[str, Any]]) -> list[tuple[dict[str, Any], ElementBounds]]:
    parsed: list[tuple[dict[str, Any], ElementBounds]] = []
    for card in dom_cards:
        cb = _parse_dom_box(card, min_w=20.0, min_h=16.0)
        if cb is not None:
            parsed.append((card, cb))
    parsed.sort(key=lambda pair: pair[1].width * pair[1].height)
    return parsed


def _enrich_elements_from_cards(
    elements: list[SnapshotElement],
    parsed_cards: list[tuple[dict[str, Any], ElementBounds]],
) -> set[int]:
    enriched: set[int] = set()
    for el in elements:
        if el.role not in {"link", "button"} or not el.name or el.description:
            continue
        for c_idx, (card, cb) in enumerate(parsed_cards):
            if not bounds_contains_center(cb, el.bounds):
                continue
            card_txt = redact_text(str(card.get("text") or "").strip())
            if card_txt and len(card_txt) > len(el.name) + 3:
                extra = card_txt.replace(el.name, "").strip(" ·|-/\t\n")
                if extra:
                    el.description = extra[:90]
                    enriched.add(c_idx)
            break
    return enriched


def _append_dom_clickables(
    elements: list[SnapshotElement],
    dom_clickables: list[dict[str, Any]],
    *,
    include_offscreen: bool,
    vp_w: float,
    vp_h: float,
) -> int:
    offscreen = 0
    for item in dom_clickables:
        ib = _parse_dom_box(item, min_w=12.0, min_h=12.0)
        if ib is None:
            continue
        if not include_offscreen and not _is_in_viewport(ib, vp_w, vp_h):
            offscreen += 1
            continue
        txt = redact_text(str(item.get("text") or "").strip())[:100]
        if not txt or _is_duplicate_of_existing(elements, ib, txt):
            continue
        elements.append(
            SnapshotElement(
                ref="",
                role=str(item.get("role") or "clickable").strip().lower(),
                name=txt,
                bounds=ib,
                focusable=True,
                disabled=bool(item.get("disabled")),
            )
        )
    return offscreen


def _append_clickable_cards(
    elements: list[SnapshotElement],
    parsed_cards: list[tuple[dict[str, Any], ElementBounds]],
    enriched_indices: set[int],
    *,
    include_offscreen: bool,
    vp_w: float,
    vp_h: float,
) -> int:
    offscreen = 0
    for c_idx, (card, cb) in enumerate(parsed_cards):
        if c_idx in enriched_indices or not bool(card.get("clickable")):
            continue
        if not include_offscreen and not _is_in_viewport(cb, vp_w, vp_h):
            offscreen += 1
            continue
        txt = redact_text(str(card.get("text") or "").strip())[:120]
        if not txt:
            continue
        covered = any(
            bounds_contains_center(cb, ex.bounds)
            and ex.name
            and ex.name in txt
            and len(ex.name) >= len(txt) * 0.65
            for ex in elements
        )
        if covered or _is_duplicate_of_existing(elements, cb, txt):
            continue
        elements.append(
            SnapshotElement(ref="", role="card", name=txt, bounds=cb, focusable=True)
        )
    return offscreen


def merge_dom_supplement(
    elements: list[SnapshotElement],
    dom_clickables: list[dict[str, Any]],
    dom_cards: list[dict[str, Any]],
    *,
    include_offscreen: bool,
    vp_w: float,
    vp_h: float,
) -> int:
    """Enrich AX elements with card summaries and append uncaptured DOM clickables/cards.

    Returns the additional count of offscreen supplemental elements skipped.
    """
    parsed_cards = _parse_and_sort_cards(dom_cards)
    enriched_indices = _enrich_elements_from_cards(elements, parsed_cards)
    offscreen = _append_dom_clickables(
        elements, dom_clickables, include_offscreen=include_offscreen, vp_w=vp_w, vp_h=vp_h
    )
    offscreen += _append_clickable_cards(
        elements,
        parsed_cards,
        enriched_indices,
        include_offscreen=include_offscreen,
        vp_w=vp_w,
        vp_h=vp_h,
    )
    return offscreen
