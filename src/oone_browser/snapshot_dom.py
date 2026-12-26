"""Isolated-world DOM supplement probe & merge helpers for AX snapshots."""

from __future__ import annotations

from contextlib import suppress
import hashlib
import json
from typing import Any

from .core.redaction import redact_text
from .core.transport import RawCdpSession
from .models import ElementBounds, SnapshotElement

_VISIBILITY_HELPERS_JS = r"""
  const SKIP_TEXT_TAGS = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'SVG']);
  const CLIP_OVERFLOWS = new Set(['hidden', 'clip', 'scroll', 'auto']);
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
    if (/rect\(\s*0(?:px)?\s*,?\s*0(?:px)?\s*,?\s*0(?:px)?\s*,?\s*0(?:px)?\s*\)/i.test(clip)) return true;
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
    if (SKIP_TEXT_TAGS.has(el.tagName) || el.hidden || el.getAttribute('aria-hidden') === 'true') {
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
  const getClippedRect = (el, win) => {
    if (!el || el.nodeType !== 1) return null;
    if (clipCache.has(el)) return clipCache.get(el);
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
  const fastText = (el, win) => {
    if (!el) return '';
    if (el.childElementCount === 0) {
      return String(el.textContent || '').replace(/\s+/g, ' ').trim();
    }
    const parts = [];
    const stack = [el];
    let budget = 72;
    while (stack.length > 0 && budget > 0) {
      const node = stack.pop();
      if (!node) continue;
      if (node.nodeType === 3) {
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

_DOM_SUPPLEMENT_JS_TEMPLATE = (
    "(() => {\n"
    "  const INCLUDE_OFFSCREEN = __INCLUDE_OFFSCREEN__;\n"
    "  const vw = window.innerWidth || document.documentElement.clientWidth || 1280;\n"
    "  const vh = window.innerHeight || document.documentElement.clientHeight || 800;\n"
    + _VISIBILITY_HELPERS_JS
    + r"""
  const inVp = (rc) => rc.right > 0 && rc.bottom > 0 && rc.left < vw && rc.top < vh;
  const isTopmostInDoc = (doc, el, localRc, dvw, dvh) => {
    if (localRc.right <= 0 || localRc.bottom <= 0 || localRc.left >= dvw || localRc.top >= dvh) return true;
    const cx = Math.max(1, Math.min(dvw - 2, localRc.left + localRc.width / 2));
    const cy = Math.max(1, Math.min(dvh - 2, localRc.top + localRc.height / 2));
    let top = doc.elementFromPoint(cx, cy);
    let sd = 0;
    while (top && top.shadowRoot && typeof top.shadowRoot.elementFromPoint === 'function' && sd < 4) {
      const inner = top.shadowRoot.elementFromPoint(cx, cy);
      if (!inner || inner === top) break;
      top = inner;
      sd++;
    }
    if (!top) return true;
    return top === el || el.contains(top) || top.contains(el);
  };
  const ICON_TOKEN_RE = /(emoji|smile|face|image|img|photo|pic|upload|attach|file|clip|close|dismiss|cancel|add|plus|new|search|find|send|more|menu|setting|gear|phrase|quick|reply|chat|msg|filter|sort|delete|trash|remove|edit|pen|refresh|reload|copy|download|export|calendar|date|help|info|bell|notify|star|heart|like|share|phone|call|wechat|resume|voice|mic|video)/i;
  const getIconFallbackLabel = (el) => {
    const attrs = ['aria-label', 'title', 'data-tooltip', 'data-title', 'data-tip', 'placeholder', 'data-placeholder', 'aria-placeholder'];
    for (let i = 0; i < attrs.length; i++) {
      const v = String(el.getAttribute(attrs[i]) || '').replace(/\s+/g, ' ').trim();
      if (v) return v.slice(0, 60);
    }
    const img = el.querySelector && el.querySelector('img[alt]');
    if (img) {
      const alt = String(img.getAttribute('alt') || '').trim();
      if (alt) return alt.slice(0, 60);
    }
    const svgTitle = el.querySelector && el.querySelector('svg title');
    if (svgTitle) {
      const st = String(svgTitle.textContent || '').trim();
      if (st) return st.slice(0, 60);
    }
    const meta = [el.getAttribute('data-testid') || '', el.id || '', typeof el.className === 'string' ? el.className : ''].join(' ');
    const m = meta.match(ICON_TOKEN_RE);
    if (m) return m[1].toLowerCase() + ' (icon)';
    const childIcon = el.querySelector && el.querySelector('i[class], span[class*="icon"], svg[class]');
    if (childIcon) {
      const cm = String(childIcon.getAttribute('class') || '').match(ICON_TOKEN_RE);
      if (cm) return cm[1].toLowerCase() + ' (icon)';
    }
    return '';
  };

  const clickables = [];
  const cards = [];
  const seenEls = new WeakSet();
  let iconCount = 0;
  const NATIVE_TAGS = new Set(['A', 'BUTTON', 'INPUT', 'TEXTAREA', 'SELECT', 'OPTION']);
  const PRIORITY_SEL = '[contenteditable="true"], [role="button"], [role="tab"], [role="menuitem"], [role="option"], [role="switch"], [role="checkbox"], [role="radio"], [role="textbox"], [tabindex]:not([tabindex="-1"]), [onclick], input[type="file"], label, button, a';
  const GENERAL_SEL = 'li, div, span, p, article, section, i, svg';

  const scanRoot = (rootNode, doc, win, dx, dy, isSubFrame) => {
    const dvw = win.innerWidth || (doc.documentElement && doc.documentElement.clientWidth) || vw;
    const dvh = win.innerHeight || (doc.documentElement && doc.documentElement.clientHeight) || vh;

    const inspectEl = (el, priority) => {
      if (!el || seenEls.has(el) || clickables.length >= 160) return;
      seenEls.add(el);
      const tag = el.tagName;
      const isFileInput = tag === 'INPUT' && String(el.type || '').toLowerCase() === 'file';
      if (isFileInput) {
        const host = el.closest('label') || el.parentElement;
        if (host && !seenEls.has(host)) inspectEl(host, true);
        return;
      }
      if (!isSubFrame && NATIVE_TAGS.has(tag)) {
        // Still allow empty icon-only <button>/<a> when AX may omit nameless icons, plus <label> upload dropzones.
        const rawT = fastText(el, win);
        if (rawT || tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || tag === 'OPTION') return;
      }
      const rawRc = el.getBoundingClientRect();
      if (rawRc.width < 14 || rawRc.height < 14) return;
      if (rawRc.width > dvw * 0.96 && rawRc.height > dvh * 0.72) return;
      if (isHiddenTree(el, win)) return;
      const localRc = clipToAncestors(rawRc, el, win);
      if (!localRc) return;
      const screenRc = {
        left: localRc.left + dx, top: localRc.top + dy,
        right: localRc.right + dx, bottom: localRc.bottom + dy,
        width: localRc.width, height: localRc.height,
      };
      if (!INCLUDE_OFFSCREEN && !inVp(screenRc)) return;

      const st = win.getComputedStyle(el);
      if (!st || st.pointerEvents === 'none') return;
      const cursor = st.cursor || '';
      const roleAttr = (el.getAttribute('role') || '').toLowerCase();
      const isCE = el.getAttribute('contenteditable') === 'true' || el.isContentEditable;
      const tabIdx = el.getAttribute('tabindex');
      const hasFileChild = Boolean(
        (tag === 'LABEL' || tag === 'DIV' || tag === 'SPAN') &&
        rawRc.width <= 420 && rawRc.height <= 260 &&
        el.querySelector && el.querySelector('input[type="file"]')
      );
      const hasInteractiveHint =
        cursor === 'pointer' || isCE || hasFileChild || isSubFrame && NATIVE_TAGS.has(tag) ||
        ['button', 'tab', 'menuitem', 'option', 'switch', 'checkbox', 'radio', 'textbox'].includes(roleAttr) ||
        (tabIdx !== null && tabIdx !== '-1') || el.hasAttribute('onclick');

      const isCardCandidate =
        (tag === 'LI' || tag === 'ARTICLE' || (cursor === 'pointer' && tag === 'DIV')) &&
        localRc.width >= 110 && localRc.height >= 36 && localRc.height <= 280;

      if (!hasInteractiveHint && !isCardCandidate) return;

      let txt = fastText(el, win);
      let effectiveRole = isCE ? 'textbox' : (hasFileChild ? 'button' : (roleAttr || (tag === 'A' ? 'link' : (tag === 'BUTTON' ? 'button' : 'clickable'))));
      if (!txt) {
        if (isCE) {
          txt = getIconFallbackLabel(el) || 'rich textbox';
        } else if (hasFileChild) {
          txt = getIconFallbackLabel(el) || 'upload file';
        } else if (hasInteractiveHint && localRc.width <= 64 && localRc.height <= 64 && iconCount < 28) {
          const fallback = getIconFallbackLabel(el);
          if (!fallback) return;
          txt = fallback;
          iconCount++;
        } else {
          return;
        }
      }

      if (isCardCandidate && txt.length >= 4 && txt.length <= 220 && cards.length < 90) {
        if (isTopmostInDoc(doc, el, localRc, dvw, dvh)) {
          cards.push({
            x: Math.round(screenRc.left * 10) / 10, y: Math.round(screenRc.top * 10) / 10,
            w: Math.round(screenRc.width * 10) / 10, h: Math.round(screenRc.height * 10) / 10,
            text: txt.slice(0, 140), clickable: hasInteractiveHint,
          });
        }
        if (cards.length >= 90 && !hasInteractiveHint) return;
      }

      if (!hasInteractiveHint) return;
      const maxH = isCE ? 360 : (hasFileChild ? 260 : 140);
      if (localRc.height > maxH || txt.length > 100) return;
      if (!isCE && !hasFileChild && el.children.length > 0 && el.querySelectorAll('a, button, input, li').length >= 2) return;
      if (!isTopmostInDoc(doc, el, localRc, dvw, dvh)) return;

      clickables.push({
        role: effectiveRole,
        x: Math.round(screenRc.left * 10) / 10, y: Math.round(screenRc.top * 10) / 10,
        w: Math.round(screenRc.width * 10) / 10, h: Math.round(screenRc.height * 10) / 10,
        text: txt.slice(0, 90),
        disabled: el.getAttribute('aria-disabled') === 'true' || /\bdisabled\b/i.test(String(el.className || '')),
      });
    };

    // Pass 1: zero-skip scan of explicit interactive controls
    const priNodes = rootNode.querySelectorAll(PRIORITY_SEL);
    for (let i = 0; i < Math.min(priNodes.length, 1200); i++) {
      inspectEl(priNodes[i], true);
      if (priNodes[i].shadowRoot) scanRoot(priNodes[i].shadowRoot, doc, win, dx, dy, isSubFrame);
    }
    // Pass 2: general cursor:pointer & card scan + open Shadow DOM roots
    const genNodes = rootNode.querySelectorAll(GENERAL_SEL);
    const MAX_SCAN = 2600;
    const step = genNodes.length > MAX_SCAN ? Math.ceil(genNodes.length / MAX_SCAN) : 1;
    for (let i = 0; i < genNodes.length; i += step) {
      const node = genNodes[i];
      if (node.shadowRoot) scanRoot(node.shadowRoot, doc, win, dx, dy, isSubFrame);
      inspectEl(node, false);
    }
  };

  if (document.body) scanRoot(document, document, window, 0, 0, false);

  // Traverse visible same-origin iframes (e.g. embedded chat workbenches & onboarding guides).
  const iframes = document.querySelectorAll('iframe');
  let scannedIframes = 0;
  for (let i = 0; i < iframes.length && scannedIframes < 6; i++) {
    const ifr = iframes[i];
    const ir = ifr.getBoundingClientRect();
    if (ir.width < 100 || ir.height < 80 || isHiddenTree(ifr, window)) continue;
    try {
      const idoc = ifr.contentDocument;
      const iwin = ifr.contentWindow;
      if (idoc && iwin && idoc.body) {
        scannedIframes++;
        scanRoot(idoc, idoc, iwin, ir.left, ir.top, true);
      }
    } catch (_e) {}
  }

  // Detect unlabeled icon-only close buttons + primary CTAs inside visible high-z-index modals/onboarding overlays.
  const dialogRoots = document.querySelectorAll('[role="dialog"], [role="alertdialog"], [aria-modal="true"]');
  const closeGlyphRe = /^[×✕✖✖️xX]$/;
  const scannedClose = new Set();
  const tryPushClose = (el, dRect) => {
    if (!el || scannedClose.has(el) || clickables.length >= 160) return;
    const r = el.getBoundingClientRect();
    if (r.width < 16 || r.height < 16 || r.width > 56 || r.height > 56) return;
    if (r.right < dRect.left + dRect.width * 0.65 || r.top > dRect.top + dRect.height * 0.35) return;
    if (!inVp(r) || !isTopmostInDoc(document, el, r, vw, vh)) return;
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
      role: 'button', x: Math.round(r.left * 10) / 10, y: Math.round(r.top * 10) / 10,
      w: Math.round(r.width * 10) / 10, h: Math.round(r.height * 10) / 10,
      text: 'close (icon)', disabled: false,
    });
  };
  for (let d = 0; d < dialogRoots.length; d++) {
    const dlg = dialogRoots[d];
    const dRect = dlg.getBoundingClientRect();
    if (dRect.width < 180 || dRect.height < 120 || !inVp(dRect) || isHiddenTree(dlg, window)) continue;
    const iconCands = dlg.querySelectorAll('button, [role="button"], svg, div, span');
    for (let j = 0; j < Math.min(iconCands.length, 200); j++) tryPushClose(iconCands[j], dRect);
  }
  const hasFullVpOverlayAncestor = (el) => {
    let anc = el ? el.parentElement : null;
    for (let k = 0; anc && anc !== document.body && k < 3; k++) {
      const ast = window.getComputedStyle(anc);
      const ar = anc.getBoundingClientRect();
      const az = parseInt(ast ? ast.zIndex : '', 10);
      if (ast && (ast.position === 'fixed' || ast.position === 'absolute') && ar.width >= vw * 0.90 && ar.height >= vh * 0.85 && ((!Number.isNaN(az) && az >= 10) || anc.getAttribute('role') === 'presentation')) return true;
      anc = anc.parentElement;
    }
    return false;
  };
  const scanOverlayButtons = (container, cr) => {
    const btns = container.querySelectorAll('button, [role="button"], a, div, span, svg, [class*="close" i]');
    for (let j = 0; j < Math.min(btns.length, 80); j++) {
      const b = btns[j];
      tryPushClose(b, cr);
      if (seenEls.has(b) || clickables.length >= 160) continue;
      const br = b.getBoundingClientRect();
      if (br.width < 28 || br.height < 20 || br.width > 320 || br.height > 64 || !inVp(br)) continue;
      if (isHiddenTree(b, window) || !isTopmostInDoc(document, b, br, vw, vh)) continue;
      const bst = window.getComputedStyle(b);
      if (!bst || bst.pointerEvents === 'none') continue;
      if (b.children.length > 0 && b.querySelectorAll('button, a, div, span').length >= 3) continue;
      const bt = fastText(b, window);
      if (bt && bt.length <= 24 && (bst.cursor === 'pointer' || b.tagName === 'BUTTON' || b.tagName === 'A')) {
        seenEls.add(b);
        clickables.push({ role: 'button', x: Math.round(br.left * 10) / 10, y: Math.round(br.top * 10) / 10, w: Math.round(br.width * 10) / 10, h: Math.round(br.height * 10) / 10, text: bt, disabled: false });
      }
    }
  };
  const probePoints = [[vw / 2, vh / 2], [vw / 2, vh * 0.38], [vw / 2, vh * 0.62]];
  let bestCard = null, bestRect = null;
  for (let p = 0; p < probePoints.length; p++) {
    let cur = document.elementFromPoint(probePoints[p][0], probePoints[p][1]);
    for (let depth = 0; cur && cur !== document.body && depth < 14; depth++) {
      const st = window.getComputedStyle(cur);
      const cr = cur.getBoundingClientRect();
      const az = parseInt(st ? st.zIndex : '', 10);
      const isDirectOverlay = Boolean(st && (st.position === 'fixed' || st.position === 'absolute'));
      if (isDirectOverlay && !Number.isNaN(az) && az >= 50 && cr.width >= 200 && cr.height >= 120) {
        scanOverlayButtons(cur, cr);
        break;
      }
      const isCardSize = cr.width >= 260 && cr.width <= vw * 0.92 && cr.height >= 180 && cr.height <= vh * 0.92 && (cr.width * cr.height) >= (vw * vh * 0.14);
      const isCentered = Math.abs((cr.left + cr.width / 2) - vw / 2) <= vw * 0.16 && Math.abs((cr.top + cr.height / 2) - vh / 2) <= vh * 0.16;
      if (isCardSize && isCentered && (isDirectOverlay || hasFullVpOverlayAncestor(cur))) {
        bestCard = cur; bestRect = cr;
        if (isDirectOverlay) break;
      }
      cur = cur.parentElement;
    }
  }
  if (bestCard && bestRect) scanOverlayButtons(bestCard, bestRect);

  // Lightweight visible main-content sample for delta content-change detection (no TreeWalker).
  const textParts = [];
  let textLen = 0;
  if (document.body) {
    const blocks = document.body.querySelectorAll('h1, h2, h3, h4, p, td, th, li, article, main, section');
    for (let bi = 0; bi < Math.min(blocks.length, 400) && textLen < 1200; bi++) {
      const b = blocks[bi];
      if (b.childElementCount > 6 || isHiddenTree(b, window)) continue;
      const pr = clipToAncestors(b.getBoundingClientRect(), b, window);
      if (!pr || !inVp(pr)) continue;
      const s = fastText(b, window);
      if (s && s.length >= 2) {
        textParts.push(s.slice(0, 120));
        textLen += Math.min(s.length, 120) + 1;
      }
    }
  }

  return JSON.stringify({ clickables, cards, content_sample: textParts.join('\n') });
})()
"""
)

_AX_VISIBILITY_AUDIT_JS_TEMPLATE = (
    "(() => {\n"
    "  const ITEMS = __ITEMS_JSON__;\n"
    "  const vw = window.innerWidth || document.documentElement.clientWidth || 1280;\n"
    "  const vh = window.innerHeight || document.documentElement.clientHeight || 800;\n"
    + _VISIBILITY_HELPERS_JS
    + r"""
  const matchAtPoint = (px, py, item) => {
    if (px < 0 || py < 0 || px >= vw || py >= vh) return { keep: true, clean: '' };
    let el = document.elementFromPoint(px, py);
    let sd = 0;
    while (el && el.shadowRoot && typeof el.shadowRoot.elementFromPoint === 'function' && sd < 4) {
      const inner = el.shadowRoot.elementFromPoint(px, py);
      if (!inner || inner === el) break;
      el = inner;
      sd++;
    }
    if (!el) return { keep: false, clean: '' };
    if (el.tagName === 'IFRAME') return { keep: true, clean: '' };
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
        if (isHiddenTree(cur, window)) return { keep: false, clean: '' };
        const clipped = clipToAncestors(r, cur, window);
        if (!clipped) return { keep: false, clean: '' };
        const visTxt = fastText(cur, window);
        let clean = '';
        if (visTxt && item.name && item.name.length > visTxt.length + 8 && item.name.indexOf(visTxt) !== -1) {
          clean = visTxt.slice(0, 100);
        }
        return { keep: true, clean };
      }
      cur = cur.parentElement;
    }
    return { keep: false, clean: '' };
  };

  const dropped = [];
  const cleaned = {};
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
    } else if (res.clean) {
      cleaned[String(it.i)] = res.clean;
    }
  }
  return JSON.stringify({ dropped, cleaned });
})()
"""
)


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


async def collect_dom_supplement_bundle(
    session: RawCdpSession,
    *,
    include_offscreen: bool,
    timeout: float = 2.5,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """Read-only isolated-world visual DOM scan for clickables, cards, and visible content hash."""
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
                sample = str(parsed.get("content_sample") or "").strip()
                fp = hashlib.sha256(sample.encode("utf-8")).hexdigest()[:12] if sample else ""
                return clickables, cards, fp
    return [], [], ""


async def collect_dom_clickable_supplement(
    session: RawCdpSession,
    *,
    include_offscreen: bool,
    timeout: float = 2.5,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Backwards-compatible wrapper returning `(clickables, cards)`."""
    clickables, cards, _fp = await collect_dom_supplement_bundle(
        session, include_offscreen=include_offscreen, timeout=timeout
    )
    return clickables, cards


async def audit_ax_elements_visibility(
    session: RawCdpSession,
    elements: list[SnapshotElement],
    *,
    include_offscreen: bool,
    vp_w: float,
    vp_h: float,
    timeout: float = 2.0,
) -> list[SnapshotElement]:
    """Batched isolated-world check filtering CSS-hidden/occluded AX controls & cleaning polluted names."""
    if include_offscreen or not elements or vp_w <= 0 or vp_h <= 0:
        return elements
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
        return elements
    expr = _AX_VISIBILITY_AUDIT_JS_TEMPLATE.replace("__ITEMS_JSON__", json.dumps(probe_items, ensure_ascii=False))
    with suppress(Exception):
        raw = await session.evaluate_isolated(expr, timeout=timeout)
        if isinstance(raw, str) and raw.startswith("{"):
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and isinstance(parsed.get("dropped"), list):
                dropped_set = {int(i) for i in parsed["dropped"] if isinstance(i, int)}
                cleaned = parsed.get("cleaned") if isinstance(parsed.get("cleaned"), dict) else {}
                kept: list[SnapshotElement] = []
                for idx, el in enumerate(elements):
                    if idx in dropped_set:
                        continue
                    clean_name = cleaned.get(str(idx))
                    if isinstance(clean_name, str) and clean_name.strip():
                        el.name = redact_text(clean_name.strip())[:100]
                    kept.append(el)
                return kept
    return elements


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
        # Skip standalone tiny numeric badge counters (e.g. "91") sitting inside/next to an already captured control.
        if txt.isdigit() and ib.width <= 30.0 and ib.height <= 24.0:
            if any(bounds_contains_center(ex.bounds, ib) for ex in elements if ex.name):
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
