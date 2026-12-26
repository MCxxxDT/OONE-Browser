"""Read-only isolated-world pre/post-action verification probes (zero Runtime.enable, zero secret echo).

All probes execute strictly via `RawCdpSession.evaluate_isolated(...)` (defaulting to
`allow_main_world_fallback=False`) and never inject persistent DOM nodes or return input text values.
"""

from __future__ import annotations

from contextlib import suppress
import json
from typing import Any

from .core.cdp_http import clear_session_isolated_worlds
from .core.redaction import redact_text
from .core.transport import RawCdpSession
from .models import ElementBounds

_CLICK_HIT_TEST_JS_TEMPLATE = r"""
(() => {
  const x = __X__;
  const y = __Y__;
  const expBox = __EXP_BOX__;
  const expRole = __EXP_ROLE__;
  const expName = __EXP_NAME__;

  const vw = window.innerWidth || document.documentElement.clientWidth || 0;
  const vh = window.innerHeight || document.documentElement.clientHeight || 0;
  if (vw > 0 && vh > 0 && (x < 0 || y < 0 || x >= vw || y >= vh)) {
    return JSON.stringify({
      kind: 'oone_hit_test',
      probed: true,
      disabled: false,
      occluded: true,
      occlusion_reason: 'point_outside_viewport',
      hit_element: null
    });
  }

  let el = document.elementFromPoint(x, y);
  let depth = 0;
  while (el && el.shadowRoot && typeof el.shadowRoot.elementFromPoint === 'function' && depth < 6) {
    const inner = el.shadowRoot.elementFromPoint(x, y);
    if (!inner || inner === el) break;
    el = inner;
    depth++;
  }

  if (!el) {
    return JSON.stringify({
      kind: 'oone_hit_test',
      probed: true,
      disabled: false,
      occluded: true,
      occlusion_reason: 'no_element_at_point',
      hit_element: null
    });
  }

  const getLabel = (node) => {
    if (!node) return '';
    return String(
      node.getAttribute('aria-label') ||
      node.getAttribute('title') ||
      node.getAttribute('placeholder') ||
      node.textContent ||
      ''
    ).replace(/\s+/g, ' ').trim().slice(0, 80);
  };

  const isNodeDisabled = (node) => {
    let cur = node;
    let steps = 0;
    while (cur && cur.nodeType === 1 && steps < 8) {
      if (cur.disabled === true || cur.hasAttribute('disabled')) return true;
      if (String(cur.getAttribute('aria-disabled') || '').toLowerCase() === 'true') return true;
      if (cur.inert === true || cur.hasAttribute('inert')) return true;
      if (cur.tagName === 'FIELDSET' && cur.disabled) return true;
      cur = cur.parentElement;
      steps++;
    }
    return false;
  };

  const interactiveAncestor = el.closest(
    'button, a, input, select, textarea, [role="button"], [role="link"], [role="menuitem"], [role="tab"], [role="option"], [role="checkbox"], [role="radio"], [role="switch"], [tabindex]'
  );
  const effectiveEl = interactiveAncestor || el;
  const hitTag = String(effectiveEl.tagName || '').toLowerCase();
  const hitRole = String(effectiveEl.getAttribute('role') || hitTag).toLowerCase();
  const hitText = getLabel(effectiveEl);
  const rc = effectiveEl.getBoundingClientRect();
  const disabled = isNodeDisabled(el) || isNodeDisabled(effectiveEl);

  let occluded = false;
  let occlusionReason = '';

  // Check if the point is intercepted by a modal/dialog/backdrop/overlay unrelated to the expected target.
  if (expBox && expBox.w > 0 && expBox.h > 0) {
    const ex1 = expBox.x, ey1 = expBox.y, ex2 = expBox.x + expBox.w, ey2 = expBox.y + expBox.h;
    const ix1 = Math.max(ex1, rc.left), iy1 = Math.max(ey1, rc.top);
    const ix2 = Math.min(ex2, rc.right), iy2 = Math.min(ey2, rc.bottom);
    const interArea = (ix2 > ix1 && iy2 > iy1) ? (ix2 - ix1) * (iy2 - iy1) : 0;
    const expArea = Math.max(1, expBox.w * expBox.h);
    const hitArea = Math.max(1, rc.width * rc.height);

    const lowExp = String(expName || '').toLowerCase();
    const lowHit = hitText.toLowerCase();
    const nameMatches = Boolean(lowExp && lowHit && (lowHit.includes(lowExp) || lowExp.includes(lowHit)));

    // 1. Fullscreen / large non-interactive mask, backdrop, or fixed/sticky top header covering target.
    const st = window.getComputedStyle(el);
    const cls = String(el.className || '').toLowerCase();
    const isIframeHit = String(el.tagName || '').toUpperCase() === 'IFRAME';
    const hasFixedStickyCover = (() => {
      if (isIframeHit) return false;
      let cur = el;
      for (let k = 0; cur && cur !== document.body && k < 7; k++) {
        const cst = window.getComputedStyle(cur);
        if (cst && (cst.position === 'fixed' || cst.position === 'sticky')) {
          const cr = cur.getBoundingClientRect();
          const cArea = Math.max(1, cr.width * cr.height);
          const ovX = Math.max(0, Math.min(ex2, cr.right) - Math.max(ex1, cr.left));
          const ovY = Math.max(0, Math.min(ey2, cr.bottom) - Math.max(ey1, cr.top));
          const crInter = ovX * ovY;
          const isMuchLargerBar = cArea > expArea * 2.5 && crInter / cArea < 0.35;
          if (isMuchLargerBar) return true;
        }
        cur = cur.parentElement;
      }
      return false;
    })();
    const isBackdropLike =
      !interactiveAncestor &&
      !isIframeHit &&
      (
        /\b(modal|backdrop|overlay|mask|curtain|dimmer|scrim|blocker|loading)\b/.test(cls) ||
        el.getAttribute('aria-modal') === 'true' ||
        ['dialog', 'alertdialog'].includes(String(el.getAttribute('role') || '').toLowerCase()) ||
        (st && (st.position === 'fixed' || st.position === 'sticky') && hitArea > expArea * 3.5)
      );

    const boxOverlap = interArea / Math.min(expArea, hitArea);
    const sizeRatio = Math.max(hitArea / expArea, expArea / hitArea);
    if (isBackdropLike && !nameMatches) {
      occluded = true;
      occlusionReason = 'covered_by_overlay_or_backdrop';
    } else if (hasFixedStickyCover && !nameMatches && (boxOverlap < 0.45 || sizeRatio > 3.5 || expBox.y < 0)) {
      occluded = true;
      occlusionReason = 'covered_by_fixed_or_sticky_header';
    } else if (interactiveAncestor && !nameMatches && lowExp && lowHit) {
      // 2. Topmost interactive control is a completely different button/link than the expected ref target.
      const boxMismatch = boxOverlap < 0.35 || sizeRatio > 4.0;
      if (boxMismatch) {
        occluded = true;
        occlusionReason = 'covered_by_other_interactive_element';
      }
    } else if (!isIframeHit && !nameMatches && (expBox.y < 0 || expBox.x < 0) && boxOverlap < 0.35) {
      occluded = true;
      occlusionReason = 'clipped_outside_viewport_or_covered';
    }
  }

  return JSON.stringify({
    kind: 'oone_hit_test',
    probed: true,
    disabled,
    occluded,
    occlusion_reason: occlusionReason,
    hit_element: {
      tag: hitTag,
      role: hitRole,
      text: hitText,
      bounds: {
        x: Math.round(rc.left * 10) / 10,
        y: Math.round(rc.top * 10) / 10,
        w: Math.round(rc.width * 10) / 10,
        h: Math.round(rc.height * 10) / 10
      }
    }
  });
})()
"""


_ACTIVE_INPUT_PROBE_JS = r"""
(() => {
  let el = document.activeElement;
  let depth = 0;
  while (el && depth < 6) {
    if (el.shadowRoot && el.shadowRoot.activeElement && el.shadowRoot.activeElement !== el) {
      el = el.shadowRoot.activeElement;
      depth++;
      continue;
    }
    if (String(el.tagName || '').toUpperCase() === 'IFRAME') {
      try {
        const innerDoc = el.contentDocument;
        if (innerDoc && innerDoc.activeElement) {
          el = innerDoc.activeElement;
          depth++;
          continue;
        }
      } catch (_e) {
        return JSON.stringify({ kind: 'oone_input_state', probed: false });
      }
    }
    break;
  }
  if (!el) {
    return JSON.stringify({ kind: 'oone_input_state', probed: true, editable: false, disabled: false, tag: '', input_type: '', value_length: 0 });
  }
  const tag = String(el.tagName || '').toLowerCase();
  const inputType = tag === 'input' ? String(el.type || 'text').toLowerCase() : (el.isContentEditable ? 'contenteditable' : tag);
  const disabled = Boolean(el.disabled || el.hasAttribute('disabled') || String(el.getAttribute('aria-disabled') || '').toLowerCase() === 'true');
  const readOnly = Boolean(el.readOnly || el.hasAttribute('readonly'));
  const nonTextInputTypes = new Set(['button', 'submit', 'reset', 'checkbox', 'radio', 'file', 'image', 'range', 'color', 'hidden']);
  const isTextControl = (tag === 'textarea') || (tag === 'input' && !nonTextInputTypes.has(inputType));
  const editable = !disabled && !readOnly && (isTextControl || Boolean(el.isContentEditable));
  let valueLen = 0;
  if (isTextControl && typeof el.value === 'string') {
    valueLen = el.value.length;
  } else if (el.isContentEditable) {
    valueLen = String(el.textContent || '').length;
  }
  return JSON.stringify({
    kind: 'oone_input_state',
    probed: true,
    editable,
    disabled,
    readonly: readOnly,
    tag,
    input_type: inputType,
    value_length: valueLen
  });
})()
"""


_SCROLL_STATE_JS_TEMPLATE = r"""
(() => {
  const x = __X__;
  const y = __Y__;
  const docEl = document.scrollingElement || document.documentElement || document.body;
  const winX = Math.round((window.scrollX || window.pageXOffset || (docEl ? docEl.scrollLeft : 0) || 0) * 10) / 10;
  const winY = Math.round((window.scrollY || window.pageYOffset || (docEl ? docEl.scrollTop : 0) || 0) * 10) / 10;
  const winMaxY = docEl ? Math.max(0, Math.round((docEl.scrollHeight - (window.innerHeight || docEl.clientHeight || 0)) * 10) / 10) : 0;

  let hasContainer = false;
  let cScrollY = 0;
  let cMaxY = 0;
  if (x !== null && y !== null) {
    let cur = document.elementFromPoint(x, y);
    let steps = 0;
    while (cur && cur !== document.body && cur !== document.documentElement && steps < 12) {
      const st = window.getComputedStyle(cur);
      const ovY = st ? String(st.overflowY || '').toLowerCase() : '';
      if ((ovY === 'auto' || ovY === 'scroll' || ovY === 'overlay') && cur.scrollHeight > cur.clientHeight + 2) {
        hasContainer = true;
        cScrollY = Math.round((cur.scrollTop || 0) * 10) / 10;
        cMaxY = Math.max(0, Math.round((cur.scrollHeight - cur.clientHeight) * 10) / 10);
        break;
      }
      cur = cur.parentElement;
      steps++;
    }
  }

  return JSON.stringify({
    kind: 'oone_scroll_state',
    probed: true,
    is_top: window === window.top,
    window_scroll_x: winX,
    window_scroll_y: winY,
    window_max_scroll_y: winMaxY,
    window_at_top: winY <= 1,
    window_at_bottom: winMaxY <= 1 || winY >= winMaxY - 2,
    has_container: hasContainer,
    container_scroll_y: cScrollY,
    container_max_scroll_y: cMaxY,
    container_at_top: hasContainer ? cScrollY <= 1 : true,
    container_at_bottom: hasContainer ? (cMaxY <= 1 || cScrollY >= cMaxY - 2) : true
  });
})()
"""


async def probe_click_target(
    session: RawCdpSession,
    x: float,
    y: float,
    *,
    expected_bounds: ElementBounds | None = None,
    expected_role: str = "",
    expected_name: str = "",
    timeout: float = 1.5,
) -> dict[str, Any]:
    """Run a read-only isolated-world disabled & hit-test occlusion check at CSS point `(x, y)`."""
    exp_box_json = (
        json.dumps(
            {
                "x": expected_bounds.x,
                "y": expected_bounds.y,
                "w": expected_bounds.width,
                "h": expected_bounds.height,
            }
        )
        if expected_bounds is not None
        else "null"
    )
    expr = (
        _CLICK_HIT_TEST_JS_TEMPLATE.replace("__X__", str(round(float(x), 1)))
        .replace("__Y__", str(round(float(y), 1)))
        .replace("__EXP_BOX__", exp_box_json)
        .replace("__EXP_ROLE__", json.dumps(str(expected_role or "")))
        .replace("__EXP_NAME__", json.dumps(str(expected_name or "")))
    )
    with suppress(Exception):
        raw = await session.evaluate_isolated(expr, await_promise=False, timeout=timeout)
        if isinstance(raw, str) and raw.startswith("{"):
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and parsed.get("kind") == "oone_hit_test" and parsed.get("probed"):
                hit_el = parsed.get("hit_element")
                if isinstance(hit_el, dict) and hit_el.get("text"):
                    hit_el["text"] = redact_text(str(hit_el["text"]))[:80]
                return parsed
    return {"probed": False, "disabled": False, "occluded": False}


async def probe_active_input_state(
    session: RawCdpSession,
    *,
    timeout: float = 1.5,
) -> dict[str, Any]:
    """Read non-sensitive active-element metadata & value length (NEVER returns input text!)."""
    with suppress(Exception):
        raw = await session.evaluate_isolated(_ACTIVE_INPUT_PROBE_JS, await_promise=False, timeout=timeout)
        if isinstance(raw, str) and raw.startswith("{"):
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and parsed.get("kind") == "oone_input_state" and parsed.get("probed"):
                return parsed
    return {"probed": False}


async def probe_scroll_state(
    session: RawCdpSession,
    *,
    x: float | None = None,
    y: float | None = None,
    timeout: float = 1.5,
) -> dict[str, Any]:
    """Read live window & optional scrollable-container scroll offsets without Runtime.enable."""
    expr = _SCROLL_STATE_JS_TEMPLATE.replace(
        "__X__", "null" if x is None else str(round(float(x), 1))
    ).replace(
        "__Y__", "null" if y is None else str(round(float(y), 1))
    )
    for attempt in range(2):
        with suppress(Exception):
            raw = await session.evaluate_isolated(expr, await_promise=False, timeout=timeout)
            if isinstance(raw, str) and raw.startswith("{"):
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and parsed.get("kind") == "oone_scroll_state" and parsed.get("probed"):
                    if parsed.get("is_top") is False and attempt == 0:
                        clear_session_isolated_worlds(session)
                        continue
                    return parsed
        break
    return {"probed": False}
