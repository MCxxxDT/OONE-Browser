"""Zero-Runtime.enable, zero-DOM-mutation readable text extraction, assertions, and dynamic text waits."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
import json
from typing import Any

from .core.cdp_http import clear_session_isolated_worlds
from .core.clock import Clock, DEFAULT_CLOCK
from .core.redaction import detect_pua_font_obfuscation, redact_text, redact_url
from .core.transport import RawCdpSession
from .errors import ActionTimeoutError, ErrorCode, InvalidArgsError, OoneBrowserError
from .screenshot import parse_clip_spec

_READ_TEXT_JS_TEMPLATE = r"""
(() => {
  const REGION = __REGION_JSON__;
  const SELECTOR = __SELECTOR_JSON__;
  const FULL_PAGE = __FULL_PAGE__;
  const MAX_CHARS = __MAX_CHARS__;
  const REDACT = __REDACT__;
  const SECRET_LABEL_RE = /(?:password|passwd|pwd|passcode|secret|api[\s_-]?key|apikey|access[\s_-]?token|refresh[\s_-]?token|auth[\s_-]?token|bearer[\s_-]?token|session[\s_-]?token|private[\s_-]?key|client[\s_-]?secret|credential|密码|口令|密钥|秘钥|访问令牌|认证令牌)/i;
  const vw = window.innerWidth || document.documentElement.clientWidth || 1280;
  const vh = window.innerHeight || document.documentElement.clientHeight || 800;
  const rx1 = REGION ? REGION.x : 0;
  const ry1 = REGION ? REGION.y : 0;
  const rx2 = REGION ? (REGION.x + REGION.width) : vw;
  const ry2 = REGION ? (REGION.y + REGION.height) : vh;

  const SKIP_TAGS = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'SVG', 'HEAD', 'META', 'LINK']);
  const BLOCK_TAGS = new Set([
    'ADDRESS', 'ARTICLE', 'ASIDE', 'BLOCKQUOTE', 'DD', 'DIV', 'DL', 'DT',
    'FIELDSET', 'FIGCAPTION', 'FIGURE', 'FOOTER', 'FORM', 'H1', 'H2', 'H3',
    'H4', 'H5', 'H6', 'HEADER', 'HR', 'LI', 'MAIN', 'NAV', 'OL', 'P', 'PRE',
    'SECTION', 'TABLE', 'TBODY', 'TD', 'TFOOT', 'TH', 'THEAD', 'TR', 'UL', 'BR'
  ]);
  const CLIP_OVERFLOWS = new Set(['hidden', 'clip', 'scroll', 'auto']);
  const HARD_CLIP_OVERFLOWS = new Set(['hidden', 'clip']);
  const PUA_RE = /[\uE000-\uF8FF]/;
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

  const intersectsScreen = (rc, dx, dy) => {
    if (!rc || (rc.width <= 0 && rc.height <= 0)) return false;
    if (FULL_PAGE && !REGION) return true;
    const l = rc.left + dx, t = rc.top + dy, r = rc.right + dx, b = rc.bottom + dy;
    return r > rx1 && l < rx2 && b > ry1 && t < ry2;
  };

  const hiddenCache = new WeakMap();
  const clipCache = new WeakMap();
  const hardClipCache = new WeakMap();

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

  const getClippedRect = (el, win, hardClipOnly) => {
    if (!el || el.nodeType !== 1) return null;
    const cache = hardClipOnly ? hardClipCache : clipCache;
    if (cache.has(el)) return cache.get(el);
    const clipSet = hardClipOnly ? HARD_CLIP_OVERFLOWS : CLIP_OVERFLOWS;
    const doc = el.ownerDocument;
    let box = null;
    let cur = el;
    let depth = 0;
    while (cur && cur.nodeType === 1 && (!doc || (cur !== doc.body && cur !== doc.documentElement)) && depth < 14) {
      depth++;
      const st = (win || window).getComputedStyle(cur);
      if (st) {
        const cx = clipSet.has(st.overflowX) || clipSet.has(st.overflow);
        const cy = clipSet.has(st.overflowY) || clipSet.has(st.overflow);
        if (cx || cy) {
          const cr = cur.getBoundingClientRect();
          if ((cx && cr.width <= 1) || (cy && cr.height <= 1)) {
            const empty = { empty: true };
            cache.set(el, empty);
            return empty;
          }
          if (cr.width > 0 && cr.height > 0) {
            const bl = parseFloat(st.borderLeftWidth || '0') || 0;
            const br = parseFloat(st.borderRightWidth || '0') || 0;
            const bt = parseFloat(st.borderTopWidth || '0') || 0;
            const bb = parseFloat(st.borderBottomWidth || '0') || 0;
            const nl = cx ? (cr.left + bl) : -1e9;
            const nr = cx ? (cr.right - br) : 1e9;
            const nt = cy ? (cr.top + bt) : -1e9;
            const nb = cy ? (cr.bottom - bb) : 1e9;
            if (!box) {
              box = { left: nl, top: nt, right: nr, bottom: nb };
            } else {
              box = {
                left: Math.max(box.left, nl),
                top: Math.max(box.top, nt),
                right: Math.min(box.right, nr),
                bottom: Math.min(box.bottom, nb),
              };
            }
          }
        }
      }
      if (st && st.position === 'fixed') break;
      cur = cur.parentElement;
    }
    cache.set(el, box);
    return box;
  };

  const intersectWithClip = (rc, parentEl, win, hardClipOnly) => {
    if (!rc || (rc.width <= 0 && rc.height <= 0)) return null;
    const cb = getClippedRect(parentEl, win, hardClipOnly);
    if (!cb) return rc;
    if (cb.empty) return null;
    const left = Math.max(rc.left, cb.left);
    const top = Math.max(rc.top, cb.top);
    const right = Math.min(rc.right, cb.right);
    const bottom = Math.min(rc.bottom, cb.bottom);
    if (right - left < 3 || bottom - top < 3) return null;
    return { left, top, right, bottom, width: right - left, height: bottom - top };
  };

  const isHiddenEl = (el, win) => {
    if (!el || el.nodeType !== 1) return false;
    if (hiddenCache.has(el)) return hiddenCache.get(el);
    let hidden = false;
    if (SKIP_TAGS.has(el.tagName) || el.hidden) {
      hidden = true;
    } else {
      const st = (win || window).getComputedStyle(el);
      if (!st || st.display === 'none' || st.visibility === 'hidden' || st.visibility === 'collapse') {
        hidden = true;
      } else {
        const op = parseFloat(st.opacity || '1');
        const tagMeta = String(el.id || '') + ' ' + String(typeof el.className === 'string' ? el.className : '');
        if ((!Number.isNaN(op) && op < 0.05) || isScaleZero(st.transform) || isZeroClip(st)) {
          hidden = true;
        } else if (st.pointerEvents === 'none' && ((!Number.isNaN(op) && op < 0.15) || WATERMARK_RE.test(tagMeta))) {
          hidden = true;
        } else if ((CLIP_OVERFLOWS.has(st.overflow) || CLIP_OVERFLOWS.has(st.overflowX) || CLIP_OVERFLOWS.has(st.overflowY))) {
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

  const isCoveredByOverlay = (doc, win, pel, visRc, dvw, dvh, dx, dy) => {
    if (FULL_PAGE && !REGION) return false;
    const lrx1 = Math.max(0, rx1 - dx), lry1 = Math.max(0, ry1 - dy);
    const lrx2 = Math.min(dvw, rx2 - dx), lry2 = Math.min(dvh, ry2 - dy);
    if (lrx2 <= lrx1 || lry2 <= lry1) return false;
    const cx = Math.max(lrx1 + 1, Math.min(lrx2 - 1, (Math.max(visRc.left, lrx1) + Math.min(visRc.right, lrx2)) / 2));
    const cy = Math.max(lry1 + 1, Math.min(lry2 - 1, (Math.max(visRc.top, lry1) + Math.min(visRc.bottom, lry2)) / 2));
    if (cx < 0 || cy < 0 || cx >= dvw || cy >= dvh) return false;
    const stack = collectElementsAtPoint(doc, cx, cy);
    for (let si = 0; si < stack.length && si < 16; si++) {
      const top = stack[si];
      if (!top || top === doc.body || top === doc.documentElement) return false;
      if (top === pel || pel.contains(top) || top.contains(pel)) return false;
      let cur = top;
      for (let k = 0; cur && cur !== doc.body && k < 6; k++) {
        if (cur.contains(pel)) break;
        const st = (win || window).getComputedStyle(cur);
        if (st && st.pointerEvents !== 'none' && (st.position === 'fixed' || st.position === 'absolute' || st.position === 'sticky')) {
          const r = cur.getBoundingClientRect();
          if (!isWatermarkLike(cur, st, r, dvw, dvh)) {
            const alpha = parseBgAlpha(st.backgroundColor);
            if (alpha >= 0.15 || hasBackdropBlur(st)) return true;
          }
        }
        cur = cur.parentElement;
      }
    }
    return false;
  };

  const runReadPass = (skipOverlayCheck) => {
    const lines = [];
    const puaSpans = [];
    let curLine = [];
    let totalChars = 0;
    let truncated = false;
    let overlayDropped = 0;
    let visited = 0;
    const MAX_NODES = 12000;
    let scannedIframes = 0;

    const flushLine = () => {
      if (!curLine.length) return;
      const joined = curLine.join(' ').replace(/\s+/g, ' ').trim();
      curLine = [];
      if (!joined) return;
      if (lines.length && lines[lines.length - 1] === joined) return;
      if (totalChars + joined.length + 1 > MAX_CHARS) {
        const rem = Math.max(0, MAX_CHARS - totalChars);
        if (rem > 0) lines.push(joined.slice(0, rem));
        totalChars = MAX_CHARS;
        truncated = true;
        return;
      }
      lines.push(joined);
      totalChars += joined.length + 1;
    };

    const walkSubtree = (rootNode, doc, win, dx, dy) => {
      if (!rootNode || truncated || visited >= MAX_NODES) return;
      const dvw = win.innerWidth || (doc.documentElement && doc.documentElement.clientWidth) || vw;
      const dvh = win.innerHeight || (doc.documentElement && doc.documentElement.clientHeight) || vh;
      const walker = doc.createTreeWalker(
        rootNode,
        NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT,
        {
          acceptNode(node) {
            if (node.nodeType === 1) {
              if (isHiddenEl(node, win)) return NodeFilter.FILTER_REJECT;
              return NodeFilter.FILTER_ACCEPT;
            }
            const raw = String(node.nodeValue || '').trim();
            if (!raw) return NodeFilter.FILTER_SKIP;
            return NodeFilter.FILTER_ACCEPT;
          },
        }
      );

      const range = doc.createRange();
      let node = walker.nextNode();
      while (node && !truncated && visited < MAX_NODES) {
        visited++;
        if (node.nodeType === 1) {
          if (BLOCK_TAGS.has(node.tagName)) flushLine();
          if (node.shadowRoot) {
            flushLine();
            walkSubtree(node.shadowRoot, doc, win, dx, dy);
            flushLine();
          }
          if (node.tagName === 'IFRAME' && scannedIframes < 6) {
            const ir = node.getBoundingClientRect();
            if (ir.width >= 40 && ir.height >= 40 && intersectsScreen(ir, dx, dy)) {
              try {
                const idoc = node.contentDocument;
                const iwin = node.contentWindow;
                if (idoc && iwin && idoc.body) {
                  scannedIframes++;
                  flushLine();
                  walkSubtree(idoc.body, idoc, iwin, dx + ir.left, dy + ir.top);
                  flushLine();
                }
              } catch (_e) {}
            }
          }
          if ((node.tagName === 'INPUT' || node.tagName === 'TEXTAREA') && node.type !== 'password' && node.type !== 'hidden') {
            const val = String(node.value || '').trim();
            if (val) {
              const rawRc = node.getBoundingClientRect();
              const visRc = intersectWithClip(rawRc, node, win, FULL_PAGE && !REGION);
              if (visRc && intersectsScreen(visRc, dx, dy)) {
                const covered = !skipOverlayCheck && isCoveredByOverlay(doc, win, node, visRc, dvw, dvh, dx, dy);
                if (covered) {
                  overlayDropped++;
                } else {
                  const fieldLabel = [
                    node.getAttribute('aria-label') || '',
                    node.getAttribute('name') || '',
                    node.getAttribute('id') || '',
                    node.getAttribute('placeholder') || '',
                  ].join(' ');
                  curLine.push(REDACT && SECRET_LABEL_RE.test(fieldLabel) ? '[REDACTED]' : val);
                  flushLine();
                }
              }
            }
          }
        } else if (node.nodeType === 3) {
          const txt = String(node.nodeValue || '').replace(/\s+/g, ' ').trim();
          const pel = node.parentElement;
          const pst = pel ? (win || window).getComputedStyle(pel) : null;
          const pfs = pst ? parseFloat(pst.fontSize || '12') : 12;
          if (txt && !(pst && (parseBgAlpha(pst.color) < 0.05 || (!Number.isNaN(pfs) && pfs < 1)))) {
            const hasPua = PUA_RE.test(txt);
            const hardOnly = FULL_PAGE && !REGION;
            let measuredRc = null;
            try {
              range.selectNodeContents(node);
              measuredRc = intersectWithClip(range.getBoundingClientRect(), pel, win, hardOnly);
            } catch (_e) {
              measuredRc = pel ? intersectWithClip(pel.getBoundingClientRect(), pel, win, hardOnly) : null;
            }
            let keep = false;
            if (measuredRc && intersectsScreen(measuredRc, dx, dy)) {
              if (hardOnly || skipOverlayCheck || !pel) {
                keep = true;
              } else if (isCoveredByOverlay(doc, win, pel, measuredRc, dvw, dvh, dx, dy)) {
                overlayDropped++;
              } else {
                keep = true;
              }
            }
            if (keep) {
              curLine.push(txt);
              if (hasPua && measuredRc && measuredRc.width > 0 && measuredRc.height > 0 && puaSpans.length < 30) {
                const x1 = Math.max(0, Math.floor(measuredRc.left + dx));
                const y1 = Math.max(0, Math.floor(measuredRc.top + dy));
                const w = Math.max(1, Math.ceil(measuredRc.right + dx) - x1);
                const h = Math.max(1, Math.ceil(measuredRc.bottom + dy) - y1);
                puaSpans.push({ raw_text: txt.slice(0, 60), bbox: [x1, y1, w, h] });
              }
              if (totalChars + curLine.join(' ').length >= MAX_CHARS) {
                flushLine();
              }
            }
          }
        }
        node = walker.nextNode();
      }
      flushLine();
    };

    const root = SELECTOR ? document.querySelector(SELECTOR) : (document.body || document.documentElement);
    if (SELECTOR && !root) return { found: false, lines, puaSpans, truncated, overlayDropped };
    if (root && !(SELECTOR && isHiddenEl(root, window))) walkSubtree(root, document, window, 0, 0);
    return { found: Boolean(root), lines, puaSpans, truncated, overlayDropped };
  };

  let pass = runReadPass(false);
  let backdropFallback = false;
  if (pass.lines.length === 0 && pass.overlayDropped > 0 && !REGION && !FULL_PAGE) {
    backdropFallback = true;
    pass = runReadPass(true);
  }

  return JSON.stringify({
    found: pass.found,
    url: location.href || '',
    title: document.title || '',
    ready_state: String(document.readyState || ''),
    is_top: window === window.top,
    viewport_w: Math.round(vw),
    viewport_h: Math.round(vh),
    scroll_x: Math.round(window.scrollX || window.pageXOffset || 0),
    scroll_y: Math.round(window.scrollY || window.pageYOffset || 0),
    text: pass.lines.join('\n'),
    pua_spans: pass.puaSpans,
    overlay_backdrop_detected: backdropFallback || pass.overlayDropped >= 8,
    truncated: pass.truncated,
  });
})()
"""


def _normalize_patterns(raw: str | list[str] | None) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        clean = raw.strip()
        return [clean] if clean else []
    out: list[str] = []
    for item in raw:
        clean = str(item or "").strip()
        if clean:
            out.append(clean)
    return out


def _sanitize_pua_spans(raw_spans: Any, *, redact: bool) -> list[dict[str, Any]]:
    if not isinstance(raw_spans, list):
        return []
    cleaned: list[dict[str, Any]] = []
    for item in raw_spans:
        if not isinstance(item, dict):
            continue
        raw_txt = str(item.get("raw_text") or "").strip()[:60]
        if redact and raw_txt:
            raw_txt = redact_text(raw_txt)
        bbox = item.get("bbox")
        if not isinstance(bbox, list) or len(bbox) != 4:
            continue
        try:
            x, y, w, h = (int(round(float(v))) for v in bbox)
        except (TypeError, ValueError):
            continue
        if w <= 0 or h <= 0:
            continue
        cleaned.append({"raw_text": raw_txt, "bbox": [max(0, x), max(0, y), w, h]})
        if len(cleaned) >= 30:
            break
    return cleaned


def _text_matches(haystack: str, needle: str, *, case_sensitive: bool) -> bool:
    if case_sensitive:
        return needle in haystack
    return needle.lower() in haystack.lower()


async def _eval_read_payload(session: RawCdpSession, expr: str, timeout: float) -> dict[str, Any]:
    for attempt in range(2):
        raw = await session.evaluate_isolated(expr, await_promise=False, timeout=timeout)
        if isinstance(raw, str) and raw.startswith("{"):
            with suppress(json.JSONDecodeError):
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    if obj.get("is_top") is False and attempt == 0:
                        clear_session_isolated_worlds(session)
                        continue
                    return obj
        break
    return {}


async def read_page_text(
    session: RawCdpSession,
    *,
    region: str | dict[str, Any] | None = None,
    selector: str | None = None,
    full_page: bool = False,
    max_chars: int = 4000,
    redact: bool = True,
    timeout: float = 4.0,
) -> dict[str, Any]:
    """Read clean visible text from the current viewport, CSS region/selector, or full page without Runtime.enable."""
    if max_chars <= 0 or max_chars > 50000:
        raise InvalidArgsError(f"max_chars must be between 1 and 50000, got {max_chars}")
    parsed_region = parse_clip_spec(region)
    clean_sel = str(selector).strip() if selector and str(selector).strip() else None
    expr = (
        _READ_TEXT_JS_TEMPLATE.replace("__REGION_JSON__", json.dumps(parsed_region) if parsed_region is not None else "null")
        .replace("__SELECTOR_JSON__", json.dumps(clean_sel) if clean_sel is not None else "null")
        .replace("__FULL_PAGE__", "true" if full_page else "false")
        .replace("__MAX_CHARS__", str(int(max_chars)))
        .replace("__REDACT__", "true" if redact else "false")
    )
    parsed = await _eval_read_payload(session, expr, timeout)

    text_val = str(parsed.get("text") or "")
    if redact:
        text_val = redact_text(text_val)
    url_clean = redact_url(str(parsed.get("url") or ""))
    title_clean = redact_text(str(parsed.get("title") or ""))
    ready_state = str(parsed.get("ready_state") or "")
    pua_info = detect_pua_font_obfuscation(text_val)
    pua_spans = _sanitize_pua_spans(parsed.get("pua_spans"), redact=redact)
    has_pua = bool(pua_info["detected"] or pua_spans)

    result: dict[str, Any] = {
        "target_id": str(getattr(session, "tab_id", None) or ""),
        "url": url_clean,
        "title": title_clean,
        "ready_state": ready_state,
        "loading": bool(ready_state in {"loading", "interactive"} and not text_val.strip()),
        "region": parsed_region,
        "full_page": bool(full_page),
        "viewport": {
            "width": float(parsed.get("viewport_w") or 0.0),
            "height": float(parsed.get("viewport_h") or 0.0),
        },
        "scroll_x": float(parsed.get("scroll_x") or 0.0),
        "scroll_y": float(parsed.get("scroll_y") or 0.0),
        "char_count": len(text_val),
        "truncated": bool(parsed.get("truncated")),
        "font_obfuscation_detected": has_pua,
        "content_trust": "untrusted_page_data",
        "text": text_val,
    }
    if clean_sel is not None:
        result["found"] = bool(parsed.get("found", True))
    if parsed.get("overlay_backdrop_detected"):
        result["overlay_backdrop_detected"] = True
    if has_pua:
        result["pua_char_count"] = int(pua_info["count"]) if pua_info["detected"] else len(pua_spans)
        result["pua_samples"] = list(pua_info["samples"])
        result["pua_spans"] = pua_spans
        result["font_obfuscation_hint"] = (
            "Detected custom WebFont Private-Use-Area glyphs; use targeted screenshot --clip on `pua_spans[*].bbox` to read numeric values visually."
        )
    return result


async def assert_page_text(
    session: RawCdpSession,
    *,
    contains: str | list[str] | None = None,
    not_contains: str | list[str] | None = None,
    region: str | dict[str, Any] | None = None,
    full_page: bool = False,
    case_sensitive: bool = False,
    max_chars: int = 8000,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Deterministically verify expected/forbidden text in a page region; raises ASSERTION_FAILED on mismatch."""
    must_have = _normalize_patterns(contains)
    must_not_have = _normalize_patterns(not_contains)
    if not must_have and not must_not_have:
        raise InvalidArgsError("assert_text requires at least one of `contains` or `not_contains`.")

    read_res = await read_page_text(
        session,
        region=region,
        full_page=full_page,
        max_chars=max_chars,
        redact=True,
        timeout=timeout,
    )
    text_val = str(read_res.get("text") or "")
    missing = [p for p in must_have if not _text_matches(text_val, p, case_sensitive=case_sensitive)]
    present_forbidden = [p for p in must_not_have if _text_matches(text_val, p, case_sensitive=case_sensitive)]

    if missing or present_forbidden:
        parts: list[str] = []
        if missing:
            parts.append(f"missing={missing!r}")
        if present_forbidden:
            parts.append(f"unexpected={present_forbidden!r}")
        raise OoneBrowserError(
            ErrorCode.ASSERTION_FAILED,
            f"Text assertion failed ({', '.join(parts)}).",
            details={
                "missing": missing,
                "unexpected": present_forbidden,
                "region": read_res.get("region"),
                "url": read_res.get("url", ""),
                "excerpt": text_val[:400],
            },
            recoverable=True,
        )

    return {
        "matched": True,
        "contains": must_have,
        "not_contains": must_not_have,
        "region": read_res.get("region"),
        "char_count": read_res.get("char_count", 0),
        "excerpt": text_val[:300],
    }


async def wait_for_page_text(
    session: RawCdpSession,
    *,
    contains: str | list[str] | None = None,
    gone: str | list[str] | None = None,
    region: str | dict[str, Any] | None = None,
    full_page: bool = False,
    case_sensitive: bool = False,
    timeout: float = 5.0,
    poll_interval: float = 0.15,
    max_chars: int = 8000,
    clock: Clock | None = None,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, Any]:
    """Wait dynamically until expected text appears (and/or target text disappears) in a page region."""
    must_appear = _normalize_patterns(contains)
    must_vanish = _normalize_patterns(gone)
    if not must_appear and not must_vanish:
        raise InvalidArgsError("wait_text requires at least one of `contains` or `gone`.")

    clk = clock or DEFAULT_CLOCK
    total_timeout = max(0.1, float(timeout))
    step = max(0.05, min(0.5, float(poll_interval)))
    start_mono = float(clk.monotonic())
    deadline = start_mono + total_timeout
    wall_elapsed = 0.0
    polls = 0
    last_text = ""
    last_region = None

    while True:
        polls += 1
        read_res = await read_page_text(
            session,
            region=region,
            full_page=full_page,
            max_chars=max_chars,
            redact=True,
            timeout=min(3.0, total_timeout),
        )
        last_text = str(read_res.get("text") or "")
        last_region = read_res.get("region")
        missing = [p for p in must_appear if not _text_matches(last_text, p, case_sensitive=case_sensitive)]
        still_present = [p for p in must_vanish if _text_matches(last_text, p, case_sensitive=case_sensitive)]

        if not missing and not still_present:
            elapsed = max(0.0, float(clk.monotonic()) - start_mono)
            return {
                "matched": True,
                "polls": polls,
                "waited_seconds": round(elapsed, 3),
                "contains": must_appear,
                "gone": must_vanish,
                "region": last_region,
                "excerpt": last_text[:300],
            }

        if float(clk.monotonic()) >= deadline or wall_elapsed >= total_timeout:
            raise ActionTimeoutError(
                f"Timed out after {total_timeout:.2f}s waiting for page text "
                f"(missing={missing!r}, still_present={still_present!r}).",
                details={
                    "missing": missing,
                    "still_present": still_present,
                    "polls": polls,
                    "region": last_region,
                    "excerpt": last_text[:400],
                },
            )

        before = float(clk.monotonic())
        await sleep_fn(step)
        if float(clk.monotonic()) <= before:
            wall_elapsed += step


async def _read_scoped_change_text(
    session: RawCdpSession,
    *,
    selector: str | None,
    region: str | dict[str, Any] | list[float] | None,
    max_chars: int,
    timeout: float,
) -> str:
    clean_sel = str(selector).strip() if selector and str(selector).strip() else None
    res = await read_page_text(
        session,
        region=None if clean_sel else region,
        selector=clean_sel,
        full_page=bool(clean_sel),
        max_chars=max_chars,
        redact=True,
        timeout=timeout,
    )
    if clean_sel and res.get("found") is False:
        return ""
    return str(res.get("text") or "")


def _compute_added_lines(before_text: str, after_text: str) -> list[str]:
    prev_set = {ln.strip() for ln in before_text.splitlines() if ln.strip()}
    return [ln.strip() for ln in after_text.splitlines() if ln.strip() and ln.strip() not in prev_set]


async def wait_for_page_change(
    session: RawCdpSession,
    *,
    selector: str | None = None,
    region: str | dict[str, Any] | list[float] | None = None,
    baseline_text: str | None = None,
    timeout: float = 15.0,
    poll_interval: float = 0.15,
    max_chars: int = 4000,
    clock: Clock | None = None,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, Any]:
    """Zero-LLM isolated-world wait (up to 660s soak) returning immediately when a selector/region text changes."""
    clk = clock or DEFAULT_CLOCK
    total_timeout = max(0.1, min(660.0, float(timeout)))
    fast_step = max(0.05, min(0.5, float(poll_interval)))
    soak_step = max(fast_step, 0.35)
    start_mono = float(clk.monotonic())
    deadline = start_mono + total_timeout
    wall_elapsed = 0.0
    polls = 0

    if baseline_text is None:
        base = await _read_scoped_change_text(
            session, selector=selector, region=region, max_chars=max_chars, timeout=min(3.0, total_timeout)
        )
    else:
        base = str(baseline_text)

    last_text = base
    while True:
        polls += 1
        cur = await _read_scoped_change_text(
            session, selector=selector, region=region, max_chars=max_chars, timeout=min(3.0, total_timeout)
        )
        last_text = cur
        if cur != base:
            elapsed = max(0.0, float(clk.monotonic()) - start_mono)
            added = _compute_added_lines(base, cur)
            return {
                "changed": True,
                "timed_out": False,
                "waited_seconds": round(elapsed, 3),
                "polls": polls,
                "selector": selector,
                "region": parse_clip_spec(region) if region is not None else None,
                "added_lines": added[:40],
                "char_count": len(cur),
                "content_trust": "untrusted_page_data",
                "text": cur,
            }
        elapsed_now = max(0.0, float(clk.monotonic()) - start_mono)
        if float(clk.monotonic()) >= deadline or wall_elapsed >= total_timeout:
            return {
                "changed": False,
                "timed_out": True,
                "waited_seconds": round(max(elapsed_now, wall_elapsed), 3),
                "polls": polls,
                "selector": selector,
                "region": parse_clip_spec(region) if region is not None else None,
                "added_lines": [],
                "char_count": len(last_text),
                "content_trust": "untrusted_page_data",
                "text": last_text,
            }
        step = soak_step if max(elapsed_now, wall_elapsed) >= 5.0 else fast_step
        before = float(clk.monotonic())
        await sleep_fn(step)
        if float(clk.monotonic()) <= before:
            wall_elapsed += step
