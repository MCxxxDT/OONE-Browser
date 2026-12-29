"""Isolated-world DOM supplement probe & merge helpers for AX snapshots."""

from __future__ import annotations

from contextlib import suppress
import hashlib
import json
from typing import Any

from .core.redaction import redact_text
from .core.transport import RawCdpSession
from .models import ElementBounds, SnapshotElement
from .snapshot_audit import (
    _VISIBILITY_HELPERS_JS,
    audit_ax_elements_visibility,
    audit_ax_elements_visibility_detailed,
)

__all__ = [
    "audit_ax_elements_visibility",
    "audit_ax_elements_visibility_detailed",
    "bounds_contains_center",
    "bounds_overlap_ratio",
    "collect_dom_supplement_full",
    "collect_dom_supplement_info",
    "merge_dom_supplement",
]

_DOM_SUPPLEMENT_JS_TEMPLATE = (
    "(() => {\n"
    "  const INCLUDE_OFFSCREEN = __INCLUDE_OFFSCREEN__;\n"
    "  const vw = window.innerWidth || document.documentElement.clientWidth || 1280;\n"
    "  const vh = window.innerHeight || document.documentElement.clientHeight || 800;\n"
    + _VISIBILITY_HELPERS_JS
    + r"""
  const inVp = (rc) => rc.right > 0 && rc.bottom > 0 && rc.left < vw && rc.top < vh;
  const isTopmostInDoc = (doc, win, el, localRc, dvw, dvh) => {
    if (localRc.right <= 0 || localRc.bottom <= 0 || localRc.left >= dvw || localRc.top >= dvh) return true;
    const cx = Math.max(1, Math.min(dvw - 2, localRc.left + localRc.width / 2));
    const cy = Math.max(1, Math.min(dvh - 2, localRc.top + localRc.height / 2));
    const stack = collectElementsAtPoint(doc, cx, cy);
    if (!stack.length) return true;
    for (let i = 0; i < stack.length && i < 16; i++) {
      const top = stack[i];
      if (!top) continue;
      if (top === el || el.contains(top) || top.contains(el)) return true;
      if (isRealVisualBlocker(top, win, dvw, dvh)) return false;
    }
    return false;
  };
  const ICON_TOKEN_RE = /(emoji|smile|face|image|img|photo|pic|upload|attach|file|clip|close|dismiss|cancel|add|plus|new|search|find|send|more|menu|setting|gear|phrase|quick|reply|chat|msg|filter|sort|delete|trash|remove|edit|pen|refresh|reload|copy|download|export|calendar|date|help|info|bell|notify|star|heart|like|share|phone|call|wechat|resume|voice|mic|video)/i;
  const UPLOAD_TEXT_RE = /(?:上传图片|上传主图|上传视频|上传文件|添加图片|点击上传|upload\s*(?:image|photo|file))/i;
  const SECRET_FIELD_RE = /(?:password|passwd|pwd|secret|token|credential|api[\s_-]?key|密码|口令|密钥)/i;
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
  let overlayDetected = false;
  const MAX_CLICKABLES = 260;
  const NATIVE_TAGS = new Set(['A', 'BUTTON', 'INPUT', 'TEXTAREA', 'SELECT', 'OPTION']);
  const PRIORITY_SEL = '[contenteditable="true"], [role="button"], [role="tab"], [role="menuitem"], [role="option"], [role="switch"], [role="checkbox"], [role="radio"], [role="textbox"], [tabindex]:not([tabindex="-1"]), [onclick], input[type="file"], input:not([type="hidden"]), textarea, select, label, button, a, [class*="upload" i], [class*="float" i], [class*="sidebar" i], [class*="affix" i]';
  const CONTAINER_SEL = 'div, li, article, section';
  const INLINE_SEL = 'span, p, i, svg';

  const scanRoot = (rootNode, doc, win, dx, dy, isSubFrame) => {
    const dvw = win.innerWidth || (doc.documentElement && doc.documentElement.clientWidth) || vw;
    const dvh = win.innerHeight || (doc.documentElement && doc.documentElement.clientHeight) || vh;

    const pushUploadProxy = (fileEl) => {
      if (clickables.length >= MAX_CLICKABLES) return;
      const fr = fileEl.getBoundingClientRect();
      const host = fileEl.closest('label') || fileEl.parentElement;
      if (fr.width >= 24 && fr.height >= 24 && fr.width <= 420 && fr.height <= 260) {
        const screenRc = { left: fr.left + dx, top: fr.top + dy, right: fr.right + dx, bottom: fr.bottom + dy, width: fr.width, height: fr.height };
        if (INCLUDE_OFFSCREEN || inVp(screenRc)) {
          let label = host ? fastText(host, win).slice(0, 60) : '';
          if (!label) label = getIconFallbackLabel(fileEl);
          if (!label) {
            const stack = collectElementsAtPoint(doc, fr.left + fr.width / 2, fr.top + fr.height / 2);
            for (let si = 0; si < stack.length && si < 8; si++) {
              const cand = stack[si];
              if (cand && cand !== fileEl) {
                const ct = fastText(cand, win);
                if (ct && ct.length <= 60) { label = ct; break; }
              }
            }
          }
          clickables.push({
            role: 'button',
            x: Math.round(screenRc.left * 10) / 10, y: Math.round(screenRc.top * 10) / 10,
            w: Math.round(screenRc.width * 10) / 10, h: Math.round(screenRc.height * 10) / 10,
            text: (label || 'upload file').slice(0, 90),
            disabled: Boolean(fileEl.disabled),
          });
        }
      }
      if (host) {
        if (!seenEls.has(host)) inspectEl(host, true);
        const kids = host.children || [];
        for (let ci = 0; ci < Math.min(kids.length, 10); ci++) {
          const k = kids[ci];
          if (k && k !== fileEl && !seenEls.has(k)) {
            const kr = k.getBoundingClientRect();
            if (kr.width >= 24 && kr.width <= 420 && kr.height >= 24 && kr.height <= 260) {
              inspectEl(k, true);
            }
          }
        }
      }
    };

    const inspectEl = (el, priority) => {
      if (!el || seenEls.has(el) || clickables.length >= MAX_CLICKABLES) return;
      seenEls.add(el);
      const tag = el.tagName;
      if (tag === 'OPTION') return;
      const inputType = tag === 'INPUT' ? String(el.type || 'text').toLowerCase() : '';
      if (tag === 'INPUT' && inputType === 'hidden') return;
      if (tag === 'INPUT' && inputType === 'file') {
        pushUploadProxy(el);
        return;
      }
      const rawRc = el.getBoundingClientRect();
      if (rawRc.width < 14 || rawRc.height < 14) return;
      if (rawRc.width > dvw * 0.96 && rawRc.height > dvh * 0.72) return;
      if (!INCLUDE_OFFSCREEN && (rawRc.right + dx <= 0 || rawRc.bottom + dy <= 0 || rawRc.left + dx >= vw || rawRc.top + dy >= vh)) return;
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
      if (isWatermarkLike(el, st, rawRc, dvw, dvh)) return;
      const cursor = st.cursor || '';
      const roleAttr = (el.getAttribute('role') || '').toLowerCase();
      const isCE = el.getAttribute('contenteditable') === 'true' || el.isContentEditable;
      const tabIdx = el.getAttribute('tabindex');
      const isNativeControl = tag === 'A' || tag === 'BUTTON' || tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT';
      const hasFileChild = Boolean(
        (tag === 'LABEL' || tag === 'DIV' || tag === 'SPAN') &&
        rawRc.width <= 420 && rawRc.height <= 260 &&
        el.querySelector && el.querySelector('input[type="file"]')
      );
      let txt = (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') ? '' : fastText(el, win);
      const isUploadBox = Boolean(
        !isNativeControl && rawRc.width >= 48 && rawRc.width <= 360 && rawRc.height >= 48 && rawRc.height <= 260 &&
        txt && txt.length <= 40 && UPLOAD_TEXT_RE.test(txt)
      );
      const hasInteractiveHint =
        isNativeControl || cursor === 'pointer' || isCE || hasFileChild || isUploadBox ||
        ['button', 'tab', 'menuitem', 'option', 'switch', 'checkbox', 'radio', 'textbox'].includes(roleAttr) ||
        (tabIdx !== null && tabIdx !== '-1') || el.hasAttribute('onclick');

      const isCardCandidate =
        (tag === 'LI' || tag === 'ARTICLE' || (cursor === 'pointer' && tag === 'DIV')) &&
        localRc.width >= 110 && localRc.height >= 36 && localRc.height <= 280;

      if (!hasInteractiveHint && !isCardCandidate) return;

      let effectiveRole = roleAttr;
      if (!effectiveRole) {
        if (isCE || tag === 'TEXTAREA') effectiveRole = 'textbox';
        else if (tag === 'SELECT') effectiveRole = 'combobox';
        else if (tag === 'INPUT') {
          if (inputType === 'checkbox') effectiveRole = 'checkbox';
          else if (inputType === 'radio') effectiveRole = 'radio';
          else if (inputType === 'submit' || inputType === 'button' || inputType === 'reset') effectiveRole = 'button';
          else effectiveRole = 'textbox';
        } else if (hasFileChild || isUploadBox || tag === 'BUTTON') effectiveRole = 'button';
        else if (tag === 'A') effectiveRole = 'link';
        else effectiveRole = 'clickable';
      }

      if (!txt) {
        if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') {
          const fl = getIconFallbackLabel(el) || String(el.getAttribute('name') || '').trim();
          const val = (inputType === 'password' || SECRET_FIELD_RE.test(fl)) ? '' : String(el.value || '').trim().slice(0, 40);
          txt = fl || val || effectiveRole;
        } else if (isCE) {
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
        if (isTopmostInDoc(doc, win, el, localRc, dvw, dvh)) {
          cards.push({
            x: Math.round(screenRc.left * 10) / 10, y: Math.round(screenRc.top * 10) / 10,
            w: Math.round(screenRc.width * 10) / 10, h: Math.round(screenRc.height * 10) / 10,
            text: txt.slice(0, 140), clickable: hasInteractiveHint,
          });
        }
        if (cards.length >= 90 && !hasInteractiveHint) return;
      }

      if (!hasInteractiveHint) return;
      const maxH = isCE ? 360 : ((hasFileChild || isUploadBox) ? 260 : 140);
      if (localRc.height > maxH || txt.length > 100) return;
      if (!isCE && !hasFileChild && !isUploadBox && !isNativeControl && el.children.length > 0 && el.querySelectorAll('a, button, input, li').length >= 2) return;
      if (!isTopmostInDoc(doc, win, el, localRc, dvw, dvh)) return;

      clickables.push({
        role: effectiveRole,
        x: Math.round(screenRc.left * 10) / 10, y: Math.round(screenRc.top * 10) / 10,
        w: Math.round(screenRc.width * 10) / 10, h: Math.round(screenRc.height * 10) / 10,
        text: txt.slice(0, 90),
        disabled: Boolean(el.disabled) || el.getAttribute('aria-disabled') === 'true' || /\bdisabled\b/i.test(String(el.className || '')),
      });
    };

    const priNodes = rootNode.querySelectorAll(PRIORITY_SEL);
    for (let i = 0; i < Math.min(priNodes.length, 1800); i++) {
      const node = priNodes[i];
      inspectEl(node, true);
      if (node.shadowRoot) scanRoot(node.shadowRoot, doc, win, dx, dy, isSubFrame);
      const cls = typeof node.className === 'string' ? node.className : '';
      if (/(?:float|sidebar|affix|upload)/i.test(cls) && node.children && node.children.length <= 24) {
        const sub = node.querySelectorAll('div, li, a, button, span');
        for (let si = 0; si < Math.min(sub.length, 60); si++) inspectEl(sub[si], true);
      }
    }
    const boxNodes = rootNode.querySelectorAll(CONTAINER_SEL);
    const boxStep = boxNodes.length > 5000 ? Math.ceil(boxNodes.length / 5000) : 1;
    for (let i = 0; i < boxNodes.length; i += boxStep) {
      const node = boxNodes[i];
      if (node.shadowRoot) scanRoot(node.shadowRoot, doc, win, dx, dy, isSubFrame);
      inspectEl(node, false);
    }
    const inlineNodes = rootNode.querySelectorAll(INLINE_SEL);
    const inlineStep = inlineNodes.length > 2400 ? Math.ceil(inlineNodes.length / 2400) : 1;
    for (let i = 0; i < inlineNodes.length; i += inlineStep) {
      const node = inlineNodes[i];
      if (node.shadowRoot) scanRoot(node.shadowRoot, doc, win, dx, dy, isSubFrame);
      inspectEl(node, false);
    }
  };

  const closeGlyphRe = /^[×✕✖✖️xX]$/;
  const MODAL_CLASS_RE = /(?:modal|dialog|drawer|popup|popover|tour|guide|layer)/i;
  const scannedClose = new Set();
  const scannedOverlayContainers = new WeakSet();

  const probeOverlaysInDoc = (doc, win, dx, dy) => {
    const dvw = win.innerWidth || (doc.documentElement && doc.documentElement.clientWidth) || vw;
    const dvh = win.innerHeight || (doc.documentElement && doc.documentElement.clientHeight) || vh;

    const isTopOrBottomBar = (el, r) => {
      if (!el || !r) return true;
      const tag = el.tagName;
      if (tag === 'HEADER' || tag === 'NAV' || tag === 'FOOTER') return true;
      if (r.width >= dvw * 0.80 && r.height <= 120) return true;
      if (r.top <= 4 && r.height <= 96 && r.width >= dvw * 0.55) return true;
      return false;
    };

    const isRealDialogContainer = (el, r, st) => {
      if (!el || !r || isTopOrBottomBar(el, r)) return false;
      if (r.width < 160 || r.height < 90) return false;
      if (isWatermarkLike(el, st, r, dvw, dvh)) return false;
      const role = String(el.getAttribute('role') || '').toLowerCase();
      if (role === 'dialog' || role === 'alertdialog' || el.getAttribute('aria-modal') === 'true') return true;
      const cls = String(el.id || '') + ' ' + String(typeof el.className === 'string' ? el.className : '');
      if (MODAL_CLASS_RE.test(cls) && (parseBgAlpha(st.backgroundColor) >= 0.15 || hasBackdropBlur(st))) return true;
      return parseBgAlpha(st.backgroundColor) >= 0.15 && r.width <= dvw * 0.92 && r.height >= 100 && r.height <= dvh * 0.92;
    };

    const hasFullVpOverlayAncestor = (el) => {
      let anc = el ? el.parentElement : null;
      for (let k = 0; anc && anc !== doc.body && k < 4; k++) {
        const ast = win.getComputedStyle(anc);
        const ar = anc.getBoundingClientRect();
        if (isBlockingBackdrop(anc, ast, ar, dvw, dvh, win)) {
          overlayDetected = true;
          return true;
        }
        if (ast && ast.pointerEvents !== 'none' && anc.getAttribute('role') === 'presentation' &&
            ar.width >= dvw * 0.85 && ar.height >= dvh * 0.80 && !isWatermarkLike(anc, ast, ar, dvw, dvh)) {
          overlayDetected = true;
          return true;
        }
        anc = anc.parentElement;
      }
      return false;
    };

    const tryPushClose = (el, dRect) => {
      if (!el || scannedClose.has(el) || clickables.length >= MAX_CLICKABLES) return false;
      if (el.closest && el.closest('header, nav')) return false;
      const r = el.getBoundingClientRect();
      if (r.width < 16 || r.height < 16 || r.width > 56 || r.height > 56) return false;
      if (r.right < dRect.left + dRect.width * 0.65 || r.top > dRect.top + dRect.height * 0.35) return false;
      const screenR = { left: r.left + dx, top: r.top + dy, right: r.right + dx, bottom: r.bottom + dy, width: r.width, height: r.height };
      if (!inVp(screenR) || !isTopmostInDoc(doc, win, el, r, dvw, dvh)) return false;
      const st = win.getComputedStyle(el);
      if (!st || st.display === 'none' || st.visibility === 'hidden' || st.pointerEvents === 'none') return false;
      const hostBtn = el.parentElement && el.parentElement.closest ? el.parentElement.closest('button, [role="button"], a') : null;
      if (hostBtn && (scannedClose.has(hostBtn) || fastText(hostBtn, win) || String(hostBtn.getAttribute('aria-label') || hostBtn.getAttribute('title') || hostBtn.getAttribute('aria-labelledby') || '').trim())) return false;
      if (el.tagName.toLowerCase() === 'svg' && el.parentElement && fastText(el.parentElement, win)) return false;
      const txt = String(el.textContent || '').trim();
      const aria = String(el.getAttribute('aria-label') || el.getAttribute('title') || el.getAttribute('aria-labelledby') || '').trim();
      const hasSvg = el.tagName.toLowerCase() === 'svg' || Boolean(el.querySelector && el.querySelector('svg'));
      if (aria || (!hasSvg && !closeGlyphRe.test(txt))) return false;
      if (txt && !closeGlyphRe.test(txt)) return false;
      if (st.cursor !== 'pointer' && el.tagName.toLowerCase() !== 'button' && el.tagName.toLowerCase() !== 'svg') return false;
      scannedClose.add(el);
      clickables.push({
        role: 'button', x: Math.round(screenR.left * 10) / 10, y: Math.round(screenR.top * 10) / 10,
        w: Math.round(screenR.width * 10) / 10, h: Math.round(screenR.height * 10) / 10,
        text: 'close (icon)', disabled: false,
      });
      return true;
    };

    const scanOverlayButtons = (container, cr, allowCloseIcon) => {
      if (!container || scannedOverlayContainers.has(container)) return;
      scannedOverlayContainers.add(container);
      const btns = container.querySelectorAll('button, [role="button"], a, div, span, svg, [class*="close" i], [class*="btn" i]');
      let closeAdded = false;
      for (let j = 0; j < Math.min(btns.length, 100); j++) {
        const b = btns[j];
        if (allowCloseIcon && !closeAdded && tryPushClose(b, cr)) {
          closeAdded = true;
          continue;
        }
        if (seenEls.has(b) || clickables.length >= MAX_CLICKABLES) continue;
        const br = b.getBoundingClientRect();
        if (br.width < 24 || br.height < 18 || br.width > 360 || br.height > 72) continue;
        const screenBr = { left: br.left + dx, top: br.top + dy, right: br.right + dx, bottom: br.bottom + dy, width: br.width, height: br.height };
        if (!inVp(screenBr) || isHiddenTree(b, win) || !isTopmostInDoc(doc, win, b, br, dvw, dvh)) continue;
        const bst = win.getComputedStyle(b);
        if (!bst || bst.pointerEvents === 'none') continue;
        if (b.children.length > 0 && b.querySelectorAll('button, a, div, span').length >= 3) continue;
        const bt = fastText(b, win);
        if (bt && bt.length <= 32 && (bst.cursor === 'pointer' || b.tagName === 'BUTTON' || b.tagName === 'A' || b.getAttribute('role') === 'button')) {
          seenEls.add(b);
          clickables.push({
            role: 'button', x: Math.round(screenBr.left * 10) / 10, y: Math.round(screenBr.top * 10) / 10,
            w: Math.round(screenBr.width * 10) / 10, h: Math.round(screenBr.height * 10) / 10,
            text: bt, disabled: false,
          });
        }
      }
    };

    const explicitOverlays = doc.querySelectorAll(
      '[role="dialog"], [role="alertdialog"], [aria-modal="true"], [class*="tour" i], [class*="guide" i], [class*="modal" i], [class*="popover" i]'
    );
    for (let d = 0; d < Math.min(explicitOverlays.length, 40); d++) {
      const dlg = explicitOverlays[d];
      const dRect = dlg.getBoundingClientRect();
      if (dRect.width < 120 || dRect.height < 48 || isHiddenTree(dlg, win)) continue;
      const screenD = { left: dRect.left + dx, top: dRect.top + dy, right: dRect.right + dx, bottom: dRect.bottom + dy };
      if (!inVp(screenD)) continue;
      const dst = win.getComputedStyle(dlg);
      if (!dst || dst.pointerEvents === 'none') continue;
      const dz = parseInt(dst.zIndex || '', 10);
      if (isBlockingBackdrop(dlg, dst, dRect, dvw, dvh, win)) overlayDetected = true;
      if (dlg.getAttribute('aria-modal') === 'true' || dlg.getAttribute('role') === 'dialog' ||
          ((dst.position === 'fixed' || dst.position === 'absolute') && !Number.isNaN(dz) && dz >= 50 && !isWatermarkLike(dlg, dst, dRect, dvw, dvh))) {
        scanOverlayButtons(dlg, dRect, isRealDialogContainer(dlg, dRect, dst));
      }
    }

    const bodyKids = (doc.body && doc.body.children) || [];
    for (let bi = 0; bi < Math.min(bodyKids.length, 60); bi++) {
      const kid = bodyKids[bi];
      if (isHiddenTree(kid, win)) continue;
      const kst = win.getComputedStyle(kid);
      if (!kst || kst.pointerEvents === 'none' || (kst.position !== 'fixed' && kst.position !== 'absolute')) continue;
      const kz = parseInt(kst.zIndex || '0', 10);
      const kr = kid.getBoundingClientRect();
      if (isBlockingBackdrop(kid, kst, kr, dvw, dvh, win)) overlayDetected = true;
      if (!Number.isNaN(kz) && kz >= 50 && !isTopOrBottomBar(kid, kr) && !isWatermarkLike(kid, kst, kr, dvw, dvh) && kr.width >= 120 && kr.height >= 48) {
        scanOverlayButtons(kid, kr, isRealDialogContainer(kid, kr, kst));
      }
    }

    const xs = [dvw * 0.24, dvw * 0.50, dvw * 0.72];
    const ys = [dvh * 0.26, dvh * 0.50, dvh * 0.74];
    let bestCard = null, bestRect = null, bestSt = null;
    for (let xi = 0; xi < xs.length; xi++) {
      for (let yi = 0; yi < ys.length; yi++) {
        const stack = collectElementsAtPoint(doc, xs[xi], ys[yi]);
        let cur = null;
        for (let si = 0; si < stack.length && si < 12; si++) {
          const cand = stack[si];
          if (!cand || cand === doc.body || cand === doc.documentElement) break;
          const cst = win.getComputedStyle(cand);
          if (cst && !isWatermarkLike(cand, cst, cand.getBoundingClientRect(), dvw, dvh)) {
            cur = cand;
            break;
          }
        }
        for (let depth = 0; cur && cur !== doc.body && depth < 14; depth++) {
          const st = win.getComputedStyle(cur);
          const cr = cur.getBoundingClientRect();
          const az = parseInt(st ? st.zIndex : '', 10);
          const isDirectOverlay = Boolean(st && st.pointerEvents !== 'none' && (st.position === 'fixed' || st.position === 'absolute'));
          if (isBlockingBackdrop(cur, st, cr, dvw, dvh, win)) overlayDetected = true;
          if (isDirectOverlay && !Number.isNaN(az) && az >= 50 && !isTopOrBottomBar(cur, cr) && !isWatermarkLike(cur, st, cr, dvw, dvh) && cr.width >= 120 && cr.height >= 48) {
            scanOverlayButtons(cur, cr, isRealDialogContainer(cur, cr, st));
            break;
          }
          const isCardSize = cr.width >= 200 && cr.width <= dvw * 0.92 && cr.height >= 90 && cr.height <= dvh * 0.92;
          const isCentered = Math.abs((cr.left + cr.width / 2) - dvw / 2) <= dvw * 0.22 && Math.abs((cr.top + cr.height / 2) - dvh / 2) <= dvh * 0.22;
          if (isCardSize && !isTopOrBottomBar(cur, cr) && (isDirectOverlay || hasFullVpOverlayAncestor(cur)) && !isWatermarkLike(cur, st, cr, dvw, dvh)) {
            if (isCentered || cr.width * cr.height >= dvw * dvh * 0.08) {
              bestCard = cur; bestRect = cr; bestSt = st;
              scanOverlayButtons(cur, cr, isRealDialogContainer(cur, cr, st));
              if (isDirectOverlay) break;
            }
          }
          cur = cur.parentElement;
        }
      }
    }
    if (bestCard && bestRect) scanOverlayButtons(bestCard, bestRect, isRealDialogContainer(bestCard, bestRect, bestSt));
  };

  if (document.body) {
    scanRoot(document, document, window, 0, 0, false);
    probeOverlaysInDoc(document, window, 0, 0);
  }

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
        probeOverlaysInDoc(idoc, iwin, ir.left, ir.top);
      }
    } catch (_e) {}
  }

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

  const visualTargets = [];
  if (document.body) {
    const visuals = document.body.querySelectorAll('canvas, svg');
    for (let vi = 0; vi < Math.min(visuals.length, 48) && visualTargets.length < 8; vi++) {
      const v = visuals[vi];
      const tag = String(v.tagName || '').toLowerCase();
      if (tag === 'svg' && v.closest && v.closest('button, a, [role="button"], header, nav')) continue;
      if (isHiddenTree(v, window)) continue;
      const vr = clipToAncestors(v.getBoundingClientRect(), v, window);
      if (!vr || !inVp(vr) || vr.width < (tag === 'canvas' ? 40 : 64) || vr.height < (tag === 'canvas' ? 20 : 24)) continue;
      if (vr.width >= vw * 0.85 && vr.height >= vh * 0.70) continue;
      if (!isTopmostInDoc(document, window, v, vr, vw, vh)) continue;
      const lbl = String(v.getAttribute('aria-label') || v.getAttribute('data-lab-target') || v.id || '').trim().slice(0, 40);
      visualTargets.push({ kind: tag, x: Math.round(vr.left), y: Math.round(vr.top), w: Math.round(vr.width), h: Math.round(vr.height), label: lbl });
    }
  }

  return JSON.stringify({
    clickables,
    cards,
    content_sample: textParts.join('\n'),
    overlay_detected: overlayDetected,
    visual_targets: visualTargets,
  });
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
        x, y, w, h = float(item["x"]), float(item["y"]), float(item["w"]), float(item["h"])
    except (TypeError, ValueError, KeyError):
        return None
    if w < min_w or h < min_h:
        return None
    return ElementBounds(
        x=round(x, 1), y=round(y, 1), width=round(w, 1), height=round(h, 1),
        center_x=round(x + w / 2.0, 1), center_y=round(y + h / 2.0, 1),
    )


def _find_duplicate_existing(
    elements: list[SnapshotElement], cand_bounds: ElementBounds, cand_text: str,
) -> SnapshotElement | None:
    low_txt = cand_text.lower()
    for ex in elements:
        dist_center = abs(ex.bounds.center_x - cand_bounds.center_x) + abs(ex.bounds.center_y - cand_bounds.center_y)
        ov = bounds_overlap_ratio(ex.bounds, cand_bounds)
        same_size = abs(ex.bounds.width - cand_bounds.width) <= 6.0 and abs(ex.bounds.height - cand_bounds.height) <= 6.0
        if same_size and ov >= 0.85 and dist_center <= 8.0:
            return ex
        if dist_center <= 16.0 or ov >= 0.65:
            ex_txt = f"{ex.name or ''} {ex.description or ''}".strip().lower()
            if not low_txt or not ex_txt or low_txt == ex_txt or low_txt in ex_txt or ex_txt in low_txt:
                return ex
    return None


def _is_duplicate_of_existing(elements: list[SnapshotElement], cand_bounds: ElementBounds, cand_text: str) -> bool:
    return _find_duplicate_existing(elements, cand_bounds, cand_text) is not None


async def collect_dom_supplement_full(
    session: RawCdpSession,
    *,
    include_offscreen: bool,
    timeout: float = 2.5,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str, bool, list[dict[str, Any]]]:
    """Read-only isolated-world DOM scan returning `(clickables, cards, content_fp, overlay_detected, visual_targets)`."""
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
                overlay_detected = bool(parsed.get("overlay_detected"))
                visual_targets = [v for v in (parsed.get("visual_targets") or ()) if isinstance(v, dict)]
                return clickables, cards, fp, overlay_detected, visual_targets
    return [], [], "", False, []


async def collect_dom_supplement_info(
    session: RawCdpSession,
    *,
    include_offscreen: bool,
    timeout: float = 2.5,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str, bool]:
    """Read-only isolated-world DOM scan returning `(clickables, cards, content_fp, overlay_detected)`."""
    clickables, cards, fp, overlay_detected, _visuals = await collect_dom_supplement_full(
        session, include_offscreen=include_offscreen, timeout=timeout
    )
    return clickables, cards, fp, overlay_detected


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


def _is_redundant_synthetic_icon(
    elements: list[SnapshotElement],
    role: str,
    bounds: ElementBounds,
    txt: str,
) -> bool:
    if not txt.endswith(" (icon)") or role not in {"button", "clickable", "link"}:
        return False
    if bounds.width > 64.0 or bounds.height > 64.0:
        return False
    for ex in elements:
        if not ex.name or ex.role not in {"button", "link", "menuitem", "tab"}:
            continue
        if ex.bounds.width > 96.0 or ex.bounds.height > 72.0:
            continue
        dist_center = abs(ex.bounds.center_x - bounds.center_x) + abs(ex.bounds.center_y - bounds.center_y)
        if dist_center <= 20.0 and bounds_contains_center(ex.bounds, bounds) and bounds_overlap_ratio(ex.bounds, bounds) >= 0.80:
            return True
    return False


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
        if not txt:
            continue
        role = str(item.get("role") or "clickable").strip().lower()
        dup = _find_duplicate_existing(elements, ib, txt)
        if dup is not None:
            if not dup.name:
                dup.name = txt
            continue
        if _is_redundant_synthetic_icon(elements, role, ib, txt):
            continue
        if txt.isdigit() and ib.width <= 30.0 and ib.height <= 24.0:
            if any(bounds_contains_center(ex.bounds, ib) for ex in elements if ex.name):
                continue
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
        if covered or _find_duplicate_existing(elements, cb, txt) is not None:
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
    """Enrich AX elements with card summaries and append uncaptured DOM clickables/cards."""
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
