"""Read-only isolated-world pre/post-action verification probes (zero Runtime.enable, zero secret echo).

All probes execute strictly via `RawCdpSession.evaluate_isolated(...)` (defaulting to
`allow_main_world_fallback=False`) and never inject persistent DOM nodes or return input text values.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import suppress
import json
from typing import Any

from .core.cdp_http import clear_session_isolated_worlds
from .core.redaction import redact_text
from .core.transport import RawCdpSession
from .errors import ErrorCode, TargetNotFoundError
from .models import ElementBounds, SnapshotElement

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


async def wait_for_scroll_settle(
    session: RawCdpSession,
    *,
    x: float | None = None,
    y: float | None = None,
    fast: bool = False,
    sleep_fn: Callable[[float], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Wait briefly for smooth-scroll momentum to settle so subsequent `--ref` clicks do not miss."""
    state = await probe_scroll_state(session, x=x, y=y)
    if fast or sleep_fn is None or not state.get("probed"):
        return state
    for step_idx in range(2):
        await sleep_fn(0.040 if step_idx == 0 else 0.045)
        nxt = await probe_scroll_state(session, x=x, y=y)
        if not nxt.get("probed"):
            return state
        win_diff = abs(float(nxt.get("window_scroll_y") or 0.0) - float(state.get("window_scroll_y") or 0.0))
        c_diff = abs(float(nxt.get("container_scroll_y") or 0.0) - float(state.get("container_scroll_y") or 0.0))
        state = nxt
        if win_diff <= 2.0 and c_diff <= 2.0:
            break
    return state


def summarize_scroll_probe(
    before_scroll: dict[str, Any],
    after_scroll: dict[str, Any],
    *,
    requested_delta_y: float,
) -> dict[str, Any]:
    """Compute actual window/container scroll delta & boundary flags from before/after probes."""
    if not (before_scroll.get("probed") and after_scroll.get("probed")):
        return {}
    win_before = float(before_scroll.get("window_scroll_y") or 0.0)
    win_after = float(after_scroll.get("window_scroll_y") or 0.0)
    win_delta = round(win_after - win_before, 1)
    use_container = False
    actual_delta, before_y, after_y = win_delta, win_before, win_after
    at_top = bool(after_scroll.get("window_at_top"))
    at_bottom = bool(after_scroll.get("window_at_bottom"))
    if before_scroll.get("has_container") and after_scroll.get("has_container"):
        c_before = float(before_scroll.get("container_scroll_y") or 0.0)
        c_after = float(after_scroll.get("container_scroll_y") or 0.0)
        c_delta = round(c_after - c_before, 1)
        if abs(c_delta) >= abs(win_delta):
            use_container = True
            actual_delta, before_y, after_y = c_delta, c_before, c_after
            at_top = bool(after_scroll.get("container_at_top"))
            at_bottom = bool(after_scroll.get("container_at_bottom"))
    _ = requested_delta_y
    return {
        "delta_y": actual_delta,
        "actual_delta_y": actual_delta,
        "scroll_target": "container" if use_container else "window",
        "scroll_y_before": before_y,
        "scroll_y_after": after_y,
        "moved": abs(actual_delta) > 0.5,
        "at_top": at_top,
        "at_bottom": at_bottom,
    }


def clamp_box_to_viewport(
    x: float,
    y: float,
    width: float,
    height: float,
    viewport_w: float,
    viewport_h: float,
    *,
    margin: float = 4.0,
) -> tuple[float, float, float, float]:
    """Clamp a partially clipped element box strictly into the visible viewport so jitter never misses."""
    if viewport_w <= margin * 2 or viewport_h <= margin * 2 or width <= 0 or height <= 0:
        return (round(x, 1), round(y, 1), round(width, 1), round(height, 1))
    left = max(margin, x - width / 2.0)
    top = max(margin, y - height / 2.0)
    right = min(viewport_w - margin, x + width / 2.0)
    bottom = min(viewport_h - margin, y + height / 2.0)
    vis_w = right - left
    vis_h = bottom - top
    if vis_w >= 8.0 and vis_h >= 8.0:
        return (
            round(left + vis_w / 2.0, 1),
            round(top + vis_h / 2.0, 1),
            round(vis_w, 1),
            round(vis_h, 1),
        )
    return (
        round(max(margin, min(viewport_w - margin, x)), 1),
        round(max(margin, min(viewport_h - margin, y)), 1),
        0.0,
        0.0,
    )


def enforce_hit_test_guard(
    hit: dict[str, Any],
    *,
    x: float,
    y: float,
    ref: str | None,
    force: bool,
    action_noun: str = "click",
) -> dict[str, Any] | None:
    """Enforce live-DOM disabled/occluded guard for click/drag and return compact hit_test metadata."""
    if not hit.get("probed"):
        return None
    hit_el = hit.get("hit_element") if isinstance(hit.get("hit_element"), dict) else None
    if not force and hit.get("disabled"):
        raise TargetNotFoundError(
            f"Target at ({x}, {y}) is disabled in live DOM; refusing {action_noun} (pass --force to override).",
            code=ErrorCode.ELEMENT_DISABLED,
            details={"x": x, "y": y, "ref": ref, "reason": "live_dom_disabled", "hit_element": hit_el},
        )
    if not force and hit.get("occluded"):
        raise TargetNotFoundError(
            f"Target at ({x}, {y}) is occluded ({hit.get('occlusion_reason') or 'covered'}); refusing blind {action_noun} (pass --force to override).",
            code=ErrorCode.ELEMENT_OCCLUDED,
            details={"x": x, "y": y, "ref": ref, "reason": str(hit.get("occlusion_reason") or "occluded"), "occluding_element": hit_el},
        )
    el_dict = hit_el or {}
    return {
        "verified": not bool(hit.get("disabled") or hit.get("occluded")),
        "forced": bool(force and (hit.get("disabled") or hit.get("occluded"))),
        "tag": str(el_dict.get("tag") or ""),
        "role": str(el_dict.get("role") or ""),
    }


def summarize_type_verification(
    before_input: dict[str, Any],
    after_input: dict[str, Any],
    *,
    text: str,
    clear_first: bool,
) -> dict[str, Any]:
    """Summarize active input length delta without ever returning typed text."""
    if not (before_input.get("probed") and after_input.get("probed")):
        return {}
    before_len = int(before_input.get("value_length") or 0)
    after_len = int(after_input.get("value_length") or 0)
    delta = after_len - before_len
    editable = bool(after_input.get("editable"))
    norm_text = str(text or "").replace("\r\n", "\n")
    expected_chars = len(norm_text)
    newline_tol = norm_text.count("\n")
    if expected_chars == 0:
        verified = editable or (clear_first and after_len == 0)
    elif clear_first:
        verified = editable and after_len > 0
    else:
        verified = editable and (after_len > before_len or (after_len > 0 and delta != 0))
    actual_added = after_len if clear_first else delta
    length_mismatch = bool(
        verified and expected_chars > 0 and abs(actual_added - expected_chars) > newline_tol
    )
    ver_obj: dict[str, Any] = {
        "probed": True,
        "editable": editable,
        "active_tag": str(after_input.get("tag") or ""),
        "input_type": str(after_input.get("input_type") or ""),
        "value_length_before": before_len,
        "value_length_after": after_len,
        "value_length_delta": delta,
        "expected_chars": expected_chars,
        "length_mismatch": length_mismatch,
        "verified": verified,
    }
    if length_mismatch:
        ver_obj["length_diff"] = actual_added - expected_chars
    out: dict[str, Any] = {"verification": ver_obj}
    if not verified:
        out["verification_warning"] = "active_element_not_editable" if not editable else "value_length_unchanged"
    elif length_mismatch:
        out["verification_warning"] = (
            f"content_length_mismatch(expected={expected_chars},actual={actual_added})"
        )
    return out


async def _wheel_elem_into_view(
    session: RawCdpSession,
    elem: SnapshotElement,
    live_fence: dict[str, Any] | None,
    *,
    vp_w: float,
    vp_h: float,
    margin_y: float,
    hi: Any,
    refresh_fn: Callable[[SnapshotElement, dict[str, Any] | None], Awaitable[SnapshotElement]],
    read_fence_fn: Callable[[RawCdpSession], Awaitable[dict[str, Any] | None]],
    fast: bool,
    sleep_fn: Callable[[float], Awaitable[None]] | None,
    max_steps: int,
) -> tuple[SnapshotElement, dict[str, Any] | None, bool]:
    """Bounded human-paced mouseWheel loop moving an offscreen target near comfortable viewport center."""
    scrolled = False
    stalled = 0
    max_burst = max(280.0, vp_h * 0.78)
    gutter_x = max(12.0, min(32.0, vp_w * 0.03))
    use_gutter = False
    for _ in range(max(1, int(max_steps))):
        prev_cy = float(elem.bounds.center_y)
        need_y = prev_cy - (vp_h * 0.45)
        step_y = max(-max_burst, min(max_burst, need_y))
        if abs(step_y) < 12.0:
            break
        wx = gutter_x if use_gutter else max(40.0, min(vp_w - 40.0, vp_w * 0.5))
        wy = max(90.0, min(vp_h - 40.0, vp_h * 0.5))
        await hi.wheel(step_y, x=wx, y=wy, focus=True)
        scrolled = True
        await wait_for_scroll_settle(session, x=wx, y=wy, fast=False, sleep_fn=sleep_fn)
        live_fence = await read_fence_fn(session) or live_fence
        elem = await refresh_fn(elem, live_fence)
        cy = float(elem.bounds.center_y)
        if margin_y <= cy <= (vp_h - margin_y):
            if sleep_fn is not None:
                await sleep_fn(0.08)
                live_fence = await read_fence_fn(session) or live_fence
                elem = await refresh_fn(elem, live_fence)
            break
        if abs(cy - prev_cy) < 4.0:
            stalled += 1
            if not use_gutter:
                use_gutter = True
                stalled = 0
            elif stalled >= 2:
                break
        else:
            stalled = 0
    return elem, live_fence, scrolled


async def ensure_elem_in_viewport(
    session: RawCdpSession,
    elem: SnapshotElement,
    live_fence: dict[str, Any] | None,
    *,
    allow_offscreen_ref: bool,
    make_human_input: Callable[[], Any],
    refresh_fn: Callable[[SnapshotElement, dict[str, Any] | None], Awaitable[SnapshotElement]],
    read_fence_fn: Callable[[RawCdpSession], Awaitable[dict[str, Any] | None]],
    fast: bool = False,
    sleep_fn: Callable[[float], Awaitable[None]] | None = None,
    max_steps: int = 16,
) -> tuple[SnapshotElement, dict[str, Any] | None, bool]:
    """Human-paced wheel auto-scroll when an `@eN` target lies outside the current viewport.

    Uses ONLY real CDP `mouseWheel` bursts via `HumanInput.wheel(...)` (never JS `scrollIntoView()`).
    Raises `ELEMENT_OCCLUDED` (`center_outside_viewport`) if still unreachably offscreen after retries.
    """
    if allow_offscreen_ref:
        return elem, live_fence, False

    vp_w = float((live_fence or {}).get("viewport_w") or 0.0)
    vp_h = float((live_fence or {}).get("viewport_h") or 0.0)
    cx, cy = float(elem.bounds.center_x), float(elem.bounds.center_y)

    if vp_h <= 40.0 or vp_w <= 40.0:
        if cx < 0 or cy < 0:
            raise TargetNotFoundError(
                f"Target {elem.ref} center ({cx}, {cy}) is outside the viewport; scroll into view or pass --force.",
                code=ErrorCode.ELEMENT_OCCLUDED,
                details={"ref": elem.ref, "reason": "center_outside_viewport", "bounds": elem.bounds.model_dump()},
            )
        return elem, live_fence, False

    margin_y = min(24.0, vp_h * 0.1)
    if margin_y <= cy <= (vp_h - margin_y) and 0.0 <= cx <= vp_w:
        return elem, live_fence, False

    scrolled = False
    if cy < margin_y or cy > (vp_h - margin_y):
        elem, live_fence, scrolled = await _wheel_elem_into_view(
            session, elem, live_fence,
            vp_w=vp_w, vp_h=vp_h, margin_y=margin_y,
            hi=make_human_input(), refresh_fn=refresh_fn, read_fence_fn=read_fence_fn,
            fast=fast, sleep_fn=sleep_fn, max_steps=max_steps,
        )
        cx, cy = float(elem.bounds.center_x), float(elem.bounds.center_y)

    if cx < 0.0 or cy < 0.0 or cx > vp_w or cy > vp_h:
        raise TargetNotFoundError(
            f"Target {elem.ref} center ({cx}, {cy}) is outside the viewport after auto-scroll; scroll manually or pass --force.",
            code=ErrorCode.ELEMENT_OCCLUDED,
            details={
                "ref": elem.ref,
                "reason": "center_outside_viewport",
                "auto_scroll_attempted": scrolled,
                "bounds": elem.bounds.model_dump(),
            },
        )
    return elem, live_fence, scrolled


def sync_snapshot_after_auto_scroll(
    store: Any,
    target_id: str | None,
    live_fence: dict[str, Any] | None,
) -> None:
    """Keep cached snapshot scroll & viewport bounds aligned after OONE's own auto-scroll."""
    if not live_fence:
        return
    snap = store.load_snapshot(target_id=target_id) or store.load_snapshot()
    if snap is None:
        return
    new_sx = float(live_fence.get("scroll_x") or 0.0)
    new_sy = float(live_fence.get("scroll_y") or 0.0)
    dsx = new_sx - float(snap.scroll_x or 0.0)
    dsy = new_sy - float(snap.scroll_y or 0.0)
    if abs(dsx) < 1.0 and abs(dsy) < 1.0:
        return
    shifted_els = [
        el.model_copy(
            update={
                "bounds": el.bounds.model_copy(
                    update={
                        "x": round(el.bounds.x - dsx, 1),
                        "y": round(el.bounds.y - dsy, 1),
                        "center_x": round(el.bounds.center_x - dsx, 1),
                        "center_y": round(el.bounds.center_y - dsy, 1),
                    }
                )
            }
        )
        for el in snap.elements
    ]
    store.save_snapshot(snap.model_copy(update={"scroll_x": new_sx, "scroll_y": new_sy, "elements": shifted_els}))
