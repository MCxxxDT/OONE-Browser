"""Shared visibility/transparency helpers and isolated-world AX element visibility audit."""

from __future__ import annotations

from contextlib import suppress
import json
from typing import Any

from .core.redaction import redact_text
from .core.transport import RawCdpSession
from .models import SnapshotElement

_VISIBILITY_HELPERS_JS = r"""
  const SKIP_TEXT_TAGS = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'SVG']);
  const CLIP_OVERFLOWS = new Set(['hidden', 'clip', 'scroll', 'auto']);
  const WATERMARK_RE = /(?:water[-_]?mark|anti[-_]?leak|shuiyin|wm[-_]?layer)/i;
  const parseBgAlpha = (bg) => {
    if (!bg || bg === 'transparent' || bg === 'none') return 0;
    const rgba = bg.match(/rgba\(\s*[\d.]+\s*,\s*[\d.]+\s*,\s*[\d.]+\s*,\s*([\d.]+)\s*\)/i);
    if (rgba) return parseFloat(rgba[1]);
    if (/^rgb\(/i.test(bg)) return 1;
    const slash = bg.match(/\/\s*([\d.]+)(%?)\s*\)/);
    if (slash) {
      const v = parseFloat(slash[1]);
      return slash[2] === '%' ? v / 100 : v;
    }
    return 1;
  };
  const hasBackdropBlur = (st) => {
    const bf = (st && (st.backdropFilter || st.webkitBackdropFilter)) || '';
    return Boolean(bf && bf !== 'none');
  };
  const isScaleZero = (tr) => {
    if (!tr || tr === 'none') return false;
    const m = tr.match(/matrix\(([^)]+)\)/);
    if (m) {
      const p = m[1].split(',').map(Number);
      if (p.length >= 4 && (Math.hypot(p[0], p[1]) < 0.02 || Math.hypot(p[2], p[3]) < 0.02)) return true;
    }
    const m3 = tr.match(/matrix3d\(([^)]+)\)/);
    if (m3) {
      const p = m3[1].split(',').map(Number);
      if (p.length >= 16 && (Math.hypot(p[0], p[1], p[2]) < 0.02 || Math.hypot(p[4], p[5], p[6]) < 0.02)) return true;
    }
    return false;
  };
  const isZeroClip = (st) => {
    const clip = st.clip || '';
    const rm = clip.match(/rect\(\s*([-\d.]+)(?:px)?\s*,?\s*([-\d.]+)(?:px)?\s*,?\s*([-\d.]+)(?:px)?\s*,?\s*([-\d.]+)(?:px)?\s*\)/i);
    if (rm && (parseFloat(rm[2]) - parseFloat(rm[4]) <= 1 || parseFloat(rm[3]) - parseFloat(rm[1]) <= 1)) return true;
    const cp = st.clipPath || '';
    if (!cp || cp === 'none') return false;
    if (/inset\(\s*(?:50%|100%)/i.test(cp) || /circle\(\s*0(?:px|%)?/i.test(cp)) return true;
    if (/polygon\(\s*0(?:px|%)?\s+0(?:px|%)?(?:\s*,\s*0(?:px|%)?\s+0(?:px|%)?)*\s*\)/i.test(cp)) return true;
    return false;
  };
  const hiddenCache = new WeakMap();
  const clipCache = new WeakMap();
  const isHiddenEl = (el, win) => {
    if (!el || el.nodeType !== 1) return false;
    if (hiddenCache.has(el)) return hiddenCache.get(el);
    let hidden = false;
    if (SKIP_TEXT_TAGS.has(el.tagName) || el.hidden) {
      hidden = true;
    } else {
      const st = (win || window).getComputedStyle(el);
      if (!st || st.display === 'none' || st.visibility === 'hidden' || st.visibility === 'collapse') {
        hidden = true;
      } else {
        const op = parseFloat(st.opacity || '1');
        if ((!Number.isNaN(op) && op < 0.05) || isScaleZero(st.transform) || isZeroClip(st)) {
          hidden = true;
        } else if (st.pointerEvents === 'none' && !Number.isNaN(op) && op < 0.15) {
          hidden = true;
        } else if (CLIP_OVERFLOWS.has(st.overflow) || CLIP_OVERFLOWS.has(st.overflowX) || CLIP_OVERFLOWS.has(st.overflowY)) {
          const r = el.getBoundingClientRect();
          if (r.width <= 1 || r.height <= 1) hidden = true;
        } else {
          const fs = parseFloat(st.fontSize || '12');
          if (!Number.isNaN(fs) && fs <= 2) {
            const r = el.getBoundingClientRect();
            if (r.width <= 1 && r.height <= 1) hidden = true;
          }
        }
      }
    }
    hiddenCache.set(el, hidden);
    return hidden;
  };
  const isHiddenTree = (el, win) => {
    let cur = el;
    let d = 0;
    const doc = el && el.ownerDocument;
    while (cur && cur.nodeType === 1 && d < 14) {
      if (isHiddenEl(cur, win)) return true;
      if (doc && (cur === doc.body || cur === doc.documentElement)) break;
      cur = cur.parentElement;
      d++;
    }
    return false;
  };
  const isWatermarkLike = (el, st, r, dvw, dvh) => {
    if (!el || !st) return false;
    if (st.pointerEvents === 'none') return true;
    const tagMeta = String(el.id || '') + ' ' + String(typeof el.className === 'string' ? el.className : '');
    if (WATERMARK_RE.test(tagMeta)) return true;
    const role = String(el.getAttribute('role') || '').toLowerCase();
    if (role === 'dialog' || role === 'alertdialog' || el.getAttribute('aria-modal') === 'true') return false;
    if (r && r.width >= dvw * 0.70 && r.height >= dvh * 0.65) {
      if (parseBgAlpha(st.backgroundColor) < 0.15 && !hasBackdropBlur(st)) return true;
    }
    return false;
  };
  const isBlockingBackdrop = (el, st, r, dvw, dvh, win) => {
    if (!el || !st || !r || isHiddenEl(el, win)) return false;
    if (st.pointerEvents === 'none') return false;
    if (st.position !== 'fixed' && st.position !== 'absolute') return false;
    if (r.width < dvw * 0.80 || r.height < dvh * 0.75) return false;
    if (isWatermarkLike(el, st, r, dvw, dvh)) return false;
    return parseBgAlpha(st.backgroundColor) >= 0.15 || hasBackdropBlur(st);
  };
  const isRealVisualBlocker = (el, win, dvw, dvh) => {
    if (!el || el.nodeType !== 1 || isHiddenEl(el, win)) return false;
    const st = (win || window).getComputedStyle(el);
    if (!st || st.pointerEvents === 'none') return false;
    const op = parseFloat(st.opacity || '1');
    if (!Number.isNaN(op) && op < 0.15) return false;
    const r = el.getBoundingClientRect();
    if (isWatermarkLike(el, st, r, dvw, dvh)) return false;
    const alpha = parseBgAlpha(st.backgroundColor);
    if (alpha >= 0.15 || hasBackdropBlur(st)) return true;
    if (el.tagName === 'IMG' || el.tagName === 'VIDEO' || el.tagName === 'IFRAME') return true;
    if (el.tagName === 'CANVAS' && (r.width < dvw * 0.70 || r.height < dvh * 0.65)) return true;
    return false;
  };
  const collectElementsAtPoint = (doc, px, py) => {
    const out = [];
    const seen = new Set();
    const pushDeep = (root, depth) => {
      if (!root || depth > 4) return;
      let list = null;
      if (typeof root.elementsFromPoint === 'function') {
        list = root.elementsFromPoint(px, py);
      } else if (typeof root.elementFromPoint === 'function') {
        const one = root.elementFromPoint(px, py);
        list = one ? [one] : [];
      }
      if (!list) return;
      for (let i = 0; i < list.length && out.length < 24; i++) {
        const node = list[i];
        if (!node || seen.has(node)) continue;
        seen.add(node);
        if (node.shadowRoot) pushDeep(node.shadowRoot, depth + 1);
        out.push(node);
      }
    };
    pushDeep(doc, 0);
    return out;
  };
  const getClippedRect = (el, win) => {
    if (!el || el.nodeType !== 1) return null;
    if (clipCache.has(el)) return clipCache.get(el);
    const selfSt = (win || window).getComputedStyle(el);
    if (selfSt && selfSt.position === 'fixed') {
      clipCache.set(el, null);
      return null;
    }
    let box = null;
    let cur = el.parentElement;
    let depth = 0;
    const doc = el.ownerDocument;
    while (cur && cur.nodeType === 1 && depth < 14) {
      if (doc && (cur === doc.body || cur === doc.documentElement)) break;
      depth++;
      const st = (win || window).getComputedStyle(cur);
      if (st) {
        const cx = CLIP_OVERFLOWS.has(st.overflowX) || CLIP_OVERFLOWS.has(st.overflow);
        const cy = CLIP_OVERFLOWS.has(st.overflowY) || CLIP_OVERFLOWS.has(st.overflow);
        if (cx || cy) {
          const cr = cur.getBoundingClientRect();
          if ((cx && cr.width <= 1) || (cy && cr.height <= 1)) {
            const empty = { empty: true };
            clipCache.set(el, empty);
            return empty;
          }
          const nl = cx ? cr.left : -1e9, nr = cx ? cr.right : 1e9;
          const nt = cy ? cr.top : -1e9, nb = cy ? cr.bottom : 1e9;
          box = !box
            ? { left: nl, top: nt, right: nr, bottom: nb }
            : { left: Math.max(box.left, nl), top: Math.max(box.top, nt), right: Math.min(box.right, nr), bottom: Math.min(box.bottom, nb) };
        }
        if (st.position === 'fixed') break;
      }
      cur = cur.parentElement;
    }
    clipCache.set(el, box);
    return box;
  };
  const clipToAncestors = (rc, el, win) => {
    const cb = getClippedRect(el, win);
    if (!cb) return rc;
    if (cb.empty) return null;
    const left = Math.max(rc.left, cb.left), top = Math.max(rc.top, cb.top);
    const right = Math.min(rc.right, cb.right), bottom = Math.min(rc.bottom, cb.bottom);
    if (right - left < 4 || bottom - top < 4) return null;
    return { left, top, right, bottom, width: right - left, height: bottom - top };
  };
  const isTextVisuallyHidden = (el, win) => {
    if (!el || el.nodeType !== 1) return false;
    const st = (win || window).getComputedStyle(el);
    if (!st) return false;
    if (parseBgAlpha(st.color) < 0.05) return true;
    const fs = parseFloat(st.fontSize || '12');
    return !Number.isNaN(fs) && fs < 1;
  };
  const fastText = (el, win) => {
    if (!el) return '';
    if (el.childElementCount === 0) {
      if (isTextVisuallyHidden(el, win)) return '';
      return String(el.textContent || '').replace(/\s+/g, ' ').trim();
    }
    const parts = [];
    const stack = [el];
    let budget = 72;
    while (stack.length > 0 && budget > 0) {
      const node = stack.pop();
      if (!node) continue;
      if (node.nodeType === 3) {
        if (node.parentElement && isTextVisuallyHidden(node.parentElement, win)) continue;
        const s = String(node.nodeValue || '').trim();
        if (s) parts.push(s);
        continue;
      }
      if (node.nodeType !== 1) continue;
      if (node !== el && isHiddenEl(node, win)) continue;
      budget--;
      const kids = node.childNodes;
      for (let k = kids.length - 1; k >= 0; k--) stack.push(kids[k]);
    }
    return parts.join(' ').replace(/\s+/g, ' ').trim();
  };
"""

_AX_VISIBILITY_AUDIT_JS_TEMPLATE = (
    "(() => {\n"
    "  const ITEMS = __ITEMS_JSON__;\n"
    "  const vw = window.innerWidth || document.documentElement.clientWidth || 1280;\n"
    "  const vh = window.innerHeight || document.documentElement.clientHeight || 800;\n"
    + _VISIBILITY_HELPERS_JS
    + r"""
  const FORM_LABEL_ROLES = new Set([
    'textbox', 'searchbox', 'combobox', 'checkbox', 'radio', 'switch', 'slider', 'spinbutton'
  ]);
  const INPUT_TAGS = new Set(['INPUT', 'TEXTAREA', 'SELECT']);
  const NORM_STRIP_RE = /[\s.,:;!?()[\]{}<>'"/\\|·•\-–—_+%￥$¥@#*&^~`，。！？；：“”‘’（）【】《》、]/g;
  const normText = (s) => String(s || '').toLowerCase().replace(NORM_STRIP_RE, '');

  const collectVisibleLabel = (el, visTxt) => {
    const parts = [];
    if (visTxt) parts.push(visTxt);
    const attrs = ['aria-label', 'title', 'placeholder', 'alt'];
    for (let i = 0; i < attrs.length; i++) {
      const v = String(el.getAttribute(attrs[i]) || '').trim();
      if (v) parts.push(v);
    }
    if (typeof el.value === 'string' && el.value.trim()) parts.push(el.value.trim());
    const img = el.querySelector && el.querySelector('img[alt]');
    if (img) {
      const alt = String(img.getAttribute('alt') || '').trim();
      if (alt) parts.push(alt);
    }
    return parts.join(' ').trim();
  };

  const isNameCoherent = (item, cur, visTxt) => {
    if (!item.name || FORM_LABEL_ROLES.has(item.role) || INPUT_TAGS.has(cur.tagName)) return true;
    const expected = normText(item.name);
    if (expected.length < 2) return true;
    const actual = normText(collectVisibleLabel(cur, visTxt));
    if (!actual) return true;
    if (actual.indexOf(expected) !== -1 || expected.indexOf(actual) !== -1) return true;
    const shorter = expected.length <= actual.length ? expected : actual;
    const longer = expected.length <= actual.length ? actual : expected;
    let hits = 0;
    for (let i = 0; i < shorter.length; i++) {
      if (longer.indexOf(shorter[i]) !== -1) hits++;
    }
    return (hits / shorter.length) >= 0.30;
  };

  const isCoveringOverlay = (el) => {
    let cur = el;
    for (let k = 0; cur && cur !== document.body && k < 7; k++) {
      const role = String(cur.getAttribute('role') || '').toLowerCase();
      const st = window.getComputedStyle(cur);
      if (!st || st.pointerEvents === 'none') {
        cur = cur.parentElement;
        continue;
      }
      const r = cur.getBoundingClientRect();
      if (role === 'dialog' || role === 'alertdialog' || cur.getAttribute('aria-modal') === 'true') {
        if (parseBgAlpha(st.backgroundColor) >= 0.15 || hasBackdropBlur(st)) return true;
      }
      if (isBlockingBackdrop(cur, st, r, vw, vh)) return true;
      if ((st.position === 'fixed' || st.position === 'absolute') && !isWatermarkLike(cur, st, r, vw, vh)) {
        const z = parseInt(st.zIndex || '0', 10);
        if (!Number.isNaN(z) && z >= 10 && r.width >= vw * 0.45 && r.height >= vh * 0.45 &&
            (parseBgAlpha(st.backgroundColor) >= 0.15 || hasBackdropBlur(st))) {
          return true;
        }
      }
      cur = cur.parentElement;
    }
    return false;
  };

  const matchSingleLayer = (el, item) => {
    if (!el || el === document.body || el === document.documentElement) return null;
    if (el.tagName === 'IFRAME') return { keep: true, clean: '', overlay: false };
    const ix1 = item.x, iy1 = item.y, ix2 = item.x + item.w, iy2 = item.y + item.h;
    const itemArea = Math.max(1, item.w * item.h);
    let cur = el;
    for (let d = 0; cur && cur !== document.body && d < 7; d++) {
      const r = cur.getBoundingClientRect();
      const ox = Math.max(0, Math.min(ix2, r.right) - Math.max(ix1, r.left));
      const oy = Math.max(0, Math.min(iy2, r.bottom) - Math.max(iy1, r.top));
      const inter = ox * oy;
      const rArea = Math.max(1, r.width * r.height);
      const ov = inter / Math.min(itemArea, rArea);
      const sizeRatio = Math.max(rArea / itemArea, itemArea / rArea);
      if (ov >= 0.45 && sizeRatio <= 3.5) {
        if (isHiddenTree(cur, window)) return null;
        const clipped = clipToAncestors(r, cur, window);
        if (!clipped) return null;
        const visTxt = fastText(cur, window);
        if (!isNameCoherent(item, cur, visTxt)) {
          cur = cur.parentElement;
          continue;
        }
        let clean = '';
        if (visTxt && item.name && item.name.length > visTxt.length + 8 && item.name.indexOf(visTxt) !== -1) {
          clean = visTxt.slice(0, 100);
        }
        return { keep: true, clean, overlay: false };
      }
      cur = cur.parentElement;
    }
    return null;
  };

  const isClosedShadowHost = (el, item) => {
    if (!el || el === document.body || el === document.documentElement) return false;
    if (el.shadowRoot) return false;
    if (el.childElementCount > 0 || String(el.textContent || '').trim()) return false;
    if (isHiddenTree(el, window) || isCoveringOverlay(el)) return false;
    const r = el.getBoundingClientRect();
    const rArea = Math.max(1, r.width * r.height);
    if (rArea >= vw * vh * 0.45) return false;
    const ix1 = item.x, iy1 = item.y, ix2 = item.x + item.w, iy2 = item.y + item.h;
    const itemArea = Math.max(1, item.w * item.h);
    const ox = Math.max(0, Math.min(ix2, r.right) - Math.max(ix1, r.left));
    const oy = Math.max(0, Math.min(iy2, r.bottom) - Math.max(iy1, r.top));
    return (ox * oy) / itemArea >= 0.85;
  };

  const matchAtPoint = (px, py, item) => {
    if (px < 0 || py < 0 || px >= vw || py >= vh) return { keep: true, clean: '', overlay: false };
    const stack = collectElementsAtPoint(document, px, py);
    if (!stack.length) return { keep: false, clean: '', overlay: false };
    for (let si = 0; si < stack.length && si < 16; si++) {
      const el = stack[si];
      if (!el || el === document.body || el === document.documentElement) break;
      const hit = matchSingleLayer(el, item);
      if (hit) return hit;
      if (isClosedShadowHost(el, item)) {
        return { keep: true, clean: '', overlay: false };
      }
      if (isRealVisualBlocker(el, window, vw, vh)) {
        return { keep: false, clean: '', overlay: isCoveringOverlay(el) };
      }
    }
    return { keep: false, clean: '', overlay: false };
  };

  const dropped = [];
  const cleaned = {};
  let overlayOccluded = 0;
  for (let k = 0; k < ITEMS.length; k++) {
    const it = ITEMS[k];
    const cx = Math.max(1, Math.min(vw - 2, it.x + it.w / 2));
    const cy = Math.max(1, Math.min(vh - 2, it.y + it.h / 2));
    let res = matchAtPoint(cx, cy, it);
    if (!res.keep && it.w >= 16) {
      const ax = Math.max(1, Math.min(vw - 2, it.x + Math.min(it.w * 0.25, 16)));
      res = matchAtPoint(ax, cy, it);
    }
    if (!res.keep) {
      dropped.push(it.i);
      if (res.overlay) overlayOccluded++;
    } else if (res.clean) {
      cleaned[String(it.i)] = res.clean;
    }
  }
  return JSON.stringify({ dropped, cleaned, overlay_occluded: overlayOccluded });
})()
"""
)


async def audit_ax_elements_visibility_detailed(
    session: RawCdpSession,
    elements: list[SnapshotElement],
    *,
    include_offscreen: bool,
    vp_w: float,
    vp_h: float,
    timeout: float = 2.0,
) -> tuple[list[SnapshotElement], int]:
    """Filter CSS-hidden/occluded/incoherent AX controls and return `(kept, overlay_occluded_count)`."""
    if include_offscreen or not elements or vp_w <= 0 or vp_h <= 0:
        return elements, 0
    probe_items: list[dict[str, Any]] = []
    for idx, el in enumerate(elements):
        if el.bounds.x + el.bounds.width <= 0 or el.bounds.y + el.bounds.height <= 0:
            continue
        if el.bounds.x >= vp_w or el.bounds.y >= vp_h:
            continue
        probe_items.append(
            {
                "i": idx,
                "x": el.bounds.x,
                "y": el.bounds.y,
                "w": el.bounds.width,
                "h": el.bounds.height,
                "role": el.role,
                "name": el.name,
            }
        )
    if not probe_items:
        return elements, 0
    expr = _AX_VISIBILITY_AUDIT_JS_TEMPLATE.replace("__ITEMS_JSON__", json.dumps(probe_items, ensure_ascii=False))
    with suppress(Exception):
        raw = await session.evaluate_isolated(expr, timeout=timeout)
        if isinstance(raw, str) and raw.startswith("{"):
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and isinstance(parsed.get("dropped"), list):
                dropped_set = {int(i) for i in parsed["dropped"] if isinstance(i, int)}
                cleaned = parsed.get("cleaned") if isinstance(parsed.get("cleaned"), dict) else {}
                overlay_occluded = max(0, int(parsed.get("overlay_occluded") or 0))
                kept: list[SnapshotElement] = []
                for idx, el in enumerate(elements):
                    if idx in dropped_set:
                        continue
                    clean_name = cleaned.get(str(idx))
                    if isinstance(clean_name, str) and clean_name.strip():
                        el.name = redact_text(clean_name.strip())[:100]
                    kept.append(el)
                return kept, overlay_occluded
    return elements, 0


async def audit_ax_elements_visibility(
    session: RawCdpSession,
    elements: list[SnapshotElement],
    *,
    include_offscreen: bool,
    vp_w: float,
    vp_h: float,
    timeout: float = 2.0,
) -> list[SnapshotElement]:
    """Backwards-compatible wrapper returning only the kept AX elements."""
    kept, _occluded = await audit_ax_elements_visibility_detailed(
        session,
        elements,
        include_offscreen=include_offscreen,
        vp_w=vp_w,
        vp_h=vp_h,
        timeout=timeout,
    )
    return kept
