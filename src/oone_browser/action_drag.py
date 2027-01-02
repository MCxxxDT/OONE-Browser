"""Drag endpoint validation, edge anchoring, HTML5 CDP drag interception, and post-drag verification."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import math
from typing import TYPE_CHECKING, Any, Literal

from .action_probes import enforce_hit_test_guard, probe_click_target
from .core.human_input import HumanInput, _mouse_payload
from .core.input_cadence import bezier_drag_path, jitter_point_in_box, mouse_button_mask, sample_hover_dwell_seconds
from .core.pacing import gauss_delay
from .core.transport import RawCdpSession
from .errors import ErrorCode, InvalidArgsError, OoneBrowserError, TargetNotFoundError
from .state_store import ProfileStateStore

if TYPE_CHECKING:
    from .actions import ActionExecutor

DragTargetPos = Literal["center", "left", "right", "top", "bottom"]
DragMode = Literal["auto", "mouse", "html5"]

_VALID_TO_POS = frozenset({"center", "left", "right", "top", "bottom"})
_VALID_DRAG_MODES = frozenset({"auto", "mouse", "html5"})

_DRAG_PROBE_JS_TPL = """(() => {
  const sig = (x, y) => {
    const el = document.elementFromPoint(x, y);
    if (!el) return {found: false};
    let explicitDraggable = false;
    let cur = el;
    for (let i = 0; i < 6 && cur; i += 1) {
      if (cur.getAttribute && cur.getAttribute('draggable') === 'true') {
        explicitDraggable = true;
        break;
      }
      cur = cur.parentElement;
    }
    const parent = el.parentElement;
    let childIdx = -1;
    let siblingOrder = '';
    if (parent && parent.children) {
      const kids = Array.from(parent.children);
      childIdx = kids.indexOf(el);
      siblingOrder = kids.slice(0, 24).map((k) => {
        const img = k.tagName === 'IMG' ? k : (k.querySelector ? k.querySelector('img') : null);
        const src = img ? String(img.getAttribute('src') || img.currentSrc || '').slice(-40) : '';
        const txt = String(k.textContent || '').trim().slice(0, 20);
        const r = k.getBoundingClientRect ? k.getBoundingClientRect() : null;
        const pos = r ? `${Math.round(r.left)},${Math.round(r.top)}` : '';
        return `${k.tagName}:${src}:${txt}:${pos}`;
      }).join('|');
    }
    const r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    const imgEl = el.tagName === 'IMG' ? el : (el.querySelector ? el.querySelector('img') : null);
    return {
      found: true,
      tag: String(el.tagName || '').toLowerCase(),
      explicit_draggable: explicitDraggable,
      is_img: String(el.tagName || '').toUpperCase() === 'IMG',
      src: imgEl ? String(imgEl.getAttribute('src') || '').slice(-48) : '',
      text: String(el.textContent || '').trim().slice(0, 40),
      child_idx: childIdx,
      rect: r ? [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)] : null,
      sibling_order: siblingOrder.slice(0, 600)
    };
  };
  const sel = window.getSelection ? window.getSelection() : null;
  const selText = sel ? String(sel.toString() || '').trim() : '';
  const ae = document.activeElement;
  const aeTag = ae ? String(ae.tagName || '').toLowerCase() : '';
  const selInEdit = Boolean(ae && (aeTag === 'input' || aeTag === 'textarea' || ae.isContentEditable));
  return JSON.stringify({
    kind: 'oone_drag_probe',
    src: sig(__SX__, __SY__),
    dst: sig(__EX__, __EY__),
    has_selection: selText.length > 0,
    selection_in_editable: selInEdit
  });
})()"""

_CLEAR_STRAY_SELECTION_JS = """(() => {
  const sel = window.getSelection ? window.getSelection() : null;
  if (sel && sel.rangeCount > 0) { sel.removeAllRanges(); return true; }
  return false;
})()"""


def validate_drag_args(
    *,
    ref: str | None = None,
    x: float | None = None,
    y: float | None = None,
    to_ref: str | None = None,
    to_x: float | None = None,
    to_y: float | None = None,
    dx: float | None = None,
    dy: float | None = None,
    to_pos: str = "center",
    hold_before_ms: int = 0,
    settle_ms: int = 0,
    mode: str = "auto",
) -> None:
    """Validate mutually-exclusive drag start, destination, anchor, and timing arguments up front."""
    if ref is not None and (x is not None or y is not None):
        raise InvalidArgsError("Drag start: provide either --ref/--from-ref or (--x, --y), not both.")
    if ref is None and (x is None or y is None):
        raise InvalidArgsError("Drag start: provide either --ref/--from-ref @eN or both --x/--from-x and --y/--from-y.")

    has_to_ref = to_ref is not None
    has_to_xy = to_x is not None or to_y is not None
    has_offset = dx is not None or dy is not None
    if has_to_xy and (to_x is None or to_y is None):
        raise InvalidArgsError("Drag destination: both --to-x and --to-y must be provided together.")
    if int(has_to_ref) + int(has_to_xy) + int(has_offset) != 1:
        raise InvalidArgsError(
            "Drag destination: provide exactly one of --to-ref @eN, (--to-x, --to-y), or (--dx / --dy)."
        )
    if to_x is not None and to_y is not None and (to_x < 0 or to_y < 0):
        raise InvalidArgsError("Drag destination coordinates (--to-x, --to-y) must be non-negative.")
    if str(to_pos or "center") not in _VALID_TO_POS:
        raise InvalidArgsError(f"Unsupported drag --to-pos {to_pos!r}; expected one of center|left|right|top|bottom.")
    if str(mode or "auto") not in _VALID_DRAG_MODES:
        raise InvalidArgsError(f"Unsupported drag --mode {mode!r}; expected one of auto|mouse|html5.")
    if int(hold_before_ms or 0) < 0 or int(hold_before_ms or 0) > 5000:
        raise InvalidArgsError("hold_before_ms must be between 0 and 5000.")
    if int(settle_ms or 0) < 0 or int(settle_ms or 0) > 5000:
        raise InvalidArgsError("settle_ms must be between 0 and 5000.")


def _apply_to_pos_anchor(
    ex: float,
    ey: float,
    ew: float,
    eh: float,
    to_pos: DragTargetPos,
) -> tuple[float, float, float, float]:
    """Shift target center to the requested inner edge anchor (disabling box jitter on edge drops)."""
    if to_pos == "center":
        return ex, ey, ew, eh
    if to_pos in {"left", "right"} and ew > 4.0:
        off = max(2.0, min(ew * 0.42, ew * 0.5 - 2.0))
        nx = max(1.0, round(ex - off, 1)) if to_pos == "left" else round(ex + off, 1)
        return nx, ey, 0.0, 0.0
    if to_pos in {"top", "bottom"} and eh > 4.0:
        off = max(2.0, min(eh * 0.42, eh * 0.5 - 2.0))
        ny = max(1.0, round(ey - off, 1)) if to_pos == "top" else round(ey + off, 1)
        return ex, ny, 0.0, 0.0
    return ex, ey, 0.0, 0.0


async def resolve_drag_endpoints(
    executor: ActionExecutor,
    session: RawCdpSession,
    store: ProfileStateStore,
    *,
    ref: str | None = None,
    x: float | None = None,
    y: float | None = None,
    width: float = 0.0,
    height: float = 0.0,
    to_ref: str | None = None,
    to_x: float | None = None,
    to_y: float | None = None,
    dx: float | None = None,
    dy: float | None = None,
    to_pos: DragTargetPos = "center",
    hold_before_ms: int = 0,
    settle_ms: int = 0,
    mode: DragMode = "auto",
    force: bool = False,
) -> dict[str, Any]:
    """Resolve drag source & destination coordinates/boxes from refs, coords, or offsets."""
    validate_drag_args(
        ref=ref, x=x, y=y, to_ref=to_ref, to_x=to_x, to_y=to_y, dx=dx, dy=dy,
        to_pos=to_pos, hold_before_ms=hold_before_ms, settle_ms=settle_ms, mode=mode,
    )
    sx, sy, sw, sh, resolved_ref, start_elem = await executor._resolve_target_box(
        session, store, x=x, y=y, ref=ref, width=width, height=height, required=True,
        partial_coords_msg="Drag start requires either --ref or both --x and --y.",
        negative_coords_msg="Drag start coordinates and box dimensions must be non-negative.",
        allow_offscreen_ref=force,
    )
    assert sx is not None and sy is not None
    if not force and start_elem is not None and start_elem.disabled:
        raise TargetNotFoundError(
            f"Drag source {start_elem.ref} ({start_elem.role} {start_elem.name!r}) is disabled; refusing drag (pass --force to override).",
            code=ErrorCode.ELEMENT_DISABLED,
            details={"ref": start_elem.ref, "role": start_elem.role, "name": start_elem.name, "reason": "snapshot_disabled"},
        )

    resolved_to_ref: str | None = None
    ew, eh = 0.0, 0.0
    if to_ref is not None:
        ex, ey, ew, eh, resolved_to_ref, _end_elem = await executor._resolve_target_box(
            session, store, x=None, y=None, ref=to_ref, width=0.0, height=0.0, required=True,
            partial_coords_msg="Drag destination requires --to-ref or (--to-x, --to-y).",
            negative_coords_msg="Drag destination coordinates must be non-negative.",
            allow_offscreen_ref=force,
        )
        assert ex is not None and ey is not None
        ex, ey, ew, eh = _apply_to_pos_anchor(ex, ey, ew, eh, to_pos)
    elif to_x is not None and to_y is not None:
        ex, ey = round(float(to_x), 1), round(float(to_y), 1)
    else:
        ex = max(1.0, round(sx + float(dx or 0.0), 1))
        ey = max(1.0, round(sy + float(dy or 0.0), 1))

    return {
        "from_x": sx, "from_y": sy, "from_width": sw, "from_height": sh,
        "to_x": ex, "to_y": ey, "to_width": ew, "to_height": eh,
        "to_pos": to_pos,
        "preserve_delta": (to_ref is None and to_x is None and to_y is None),
        "ref": resolved_ref, "to_ref": resolved_to_ref, "start_elem": start_elem,
    }


async def _probe_drag_context(session: RawCdpSession, sx: float, sy: float, ex: float, ey: float) -> dict[str, Any]:
    """Read lightweight isolated-world DOM & selection snapshot around drag endpoints (zero Runtime.enable)."""
    if not hasattr(session, "evaluate_isolated"):
        return {}
    js = (
        _DRAG_PROBE_JS_TPL.replace("__SX__", str(round(sx, 1)))
        .replace("__SY__", str(round(sy, 1)))
        .replace("__EX__", str(round(ex, 1)))
        .replace("__EY__", str(round(ey, 1)))
    )
    with suppress(OoneBrowserError, OSError, TimeoutError, ValueError, TypeError):
        raw = await session.evaluate_isolated(js, await_promise=False, timeout=1.5)
        if isinstance(raw, str) and raw.startswith("{"):
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and parsed.get("kind") == "oone_drag_probe":
                return parsed
    return {}


def _pop_intercepted_drag(queue: asyncio.Queue[dict[str, Any]]) -> dict[str, Any] | None:
    while True:
        try:
            ev = queue.get_nowait()
        except asyncio.QueueEmpty:
            return None
        if ev.get("method") == "Input.dragIntercepted":
            params = ev.get("params") if isinstance(ev.get("params"), dict) else {}
            data = params.get("data")
            if isinstance(data, dict):
                return data


async def _dispatch_html5_drag_tail(
    hi: HumanInput,
    drag_data: dict[str, Any],
    remaining_pts: list[tuple[float, float]],
    *,
    cur_x: float,
    cur_y: float,
    settle_ms: int,
) -> tuple[float, float]:
    """Drive native CDP `Input.dispatchDragEvent` (`dragEnter` -> `dragOver` -> settle -> `drop`)."""
    await hi._dispatch_input("Input.dispatchDragEvent", {"type": "dragEnter", "x": cur_x, "y": cur_y, "data": drag_data})
    for idx, (px, py) in enumerate(remaining_pts):
        if idx % 5 == 0:
            await hi._check_control()
        await hi._dispatch_input("Input.dispatchDragEvent", {"type": "dragOver", "x": px, "y": py, "data": drag_data})
        cur_x, cur_y = px, py
        hi._session.cursor_pos = (cur_x, cur_y)
        hi._emit_cursor(cur_x, cur_y, "正在拖拽排序")
        await hi._pause(0.016)
    settle_s = max(0.12, float(settle_ms) / 1000.0) if settle_ms > 0 else 0.14
    await hi._pause(settle_s * 0.5)
    await hi._dispatch_input("Input.dispatchDragEvent", {"type": "dragOver", "x": cur_x, "y": cur_y, "data": drag_data})
    await hi._pause(settle_s * 0.5)
    await hi._dispatch_input("Input.dispatchDragEvent", {"type": "drop", "x": cur_x, "y": cur_y, "data": drag_data})
    return cur_x, cur_y


async def _run_intercepted_html5_drag(
    session: RawCdpSession,
    hi: HumanInput,
    endpoints: dict[str, Any],
    *,
    button: Literal["left", "right", "middle"],
    steps: int | None,
    hold_before_ms: int,
    settle_ms: int,
    jitter: bool,
    overshoot: bool,
) -> dict[str, Any]:
    """Use native CDP `Input.setInterceptDrags` so HTML5 `draggable='true'` drags never stick or leave ghosts."""
    sx, sy = (
        jitter_point_in_box(endpoints["from_x"], endpoints["from_y"], width=endpoints["from_width"], height=endpoints["from_height"], rng=hi._rng)
        if jitter else (round(float(endpoints["from_x"]), 1), round(float(endpoints["from_y"]), 1))
    )
    ex, ey = (
        jitter_point_in_box(endpoints["to_x"], endpoints["to_y"], width=endpoints["to_width"], height=endpoints["to_height"], rng=hi._rng)
        if (jitter and endpoints["to_width"] > 4.0 and endpoints["to_height"] > 4.0)
        else (round(float(endpoints["to_x"]), 1), round(float(endpoints["to_y"]), 1))
    )
    pts = bezier_drag_path((sx, sy), (ex, ey), steps=steps, overshoot=overshoot, rng=hi._rng)
    mask = mouse_button_mask(button)
    pre_hold_s = (float(hold_before_ms) / 1000.0) if hold_before_ms > 0 else gauss_delay(0.045, 0.095, rng=hi._rng)
    queue, unsub = session.subscribe_events(maxsize=128)
    intercept_on = False
    pressed = False
    drag_data: dict[str, Any] | None = None
    dropped = False
    cur_x, cur_y = sx, sy

    try:
        with suppress(OoneBrowserError, OSError, TimeoutError):
            await session.send("Input.setInterceptDrags", {"enabled": True}, session_id=session.sid, timeout=2.0)
            intercept_on = True
        async with hi.ensure_input_focus():
            await hi.move(sx, sy)
            hi._emit_cursor(sx, sy, "正在拖拽目标")
            await hi._pause(sample_hover_dwell_seconds(rng=hi._rng))
            await hi._dispatch_input("Input.dispatchMouseEvent", _mouse_payload("mousePressed", sx, sy, button=button, buttons=mask, click_count=1, force=0.5))
            pressed = True
            await hi._pause(pre_hold_s)
            for idx, (px, py) in enumerate(pts):
                if idx % 4 == 0:
                    await hi._check_control()
                await hi._dispatch_input("Input.dispatchMouseEvent", _mouse_payload("mouseMoved", px, py, button=button, buttons=mask, force=0.5))
                cur_x, cur_y = px, py
                hi._session.cursor_pos = (cur_x, cur_y)
                await hi._pause(0.014)
                drag_data = _pop_intercepted_drag(queue)
                if drag_data is not None:
                    cur_x, cur_y = await _dispatch_html5_drag_tail(
                        hi, drag_data, pts[idx + 1 :] or [(ex, ey)], cur_x=cur_x, cur_y=cur_y, settle_ms=settle_ms,
                    )
                    dropped = True
                    break
            if drag_data is None:
                settle_s = (float(settle_ms) / 1000.0) if settle_ms > 0 else gauss_delay(0.06, 0.12, rng=hi._rng)
                await hi._pause(settle_s)
            await hi._dispatch_input("Input.dispatchMouseEvent", _mouse_payload("mouseReleased", cur_x, cur_y, button=button, buttons=0, click_count=1, force=0.0))
            pressed = False
    finally:
        if drag_data is not None and not dropped:
            with suppress(OoneBrowserError, OSError, TimeoutError):
                await hi._dispatch_input("Input.dispatchDragEvent", {"type": "dragCancel", "x": cur_x, "y": cur_y, "data": drag_data})
        if pressed:
            with suppress(OoneBrowserError, OSError, TimeoutError):
                await hi._dispatch_input("Input.dispatchMouseEvent", _mouse_payload("mouseReleased", cur_x, cur_y, button=button, buttons=0, click_count=1, force=0.0))
        if intercept_on:
            with suppress(OoneBrowserError, OSError, TimeoutError):
                await session.send("Input.setInterceptDrags", {"enabled": False}, session_id=session.sid, timeout=2.0)
        unsub()

    return {
        "from_x": sx, "from_y": sy, "to_x": cur_x, "to_y": cur_y,
        "frames": len(pts), "distance_px": round(math.hypot(cur_x - sx, cur_y - sy), 1),
        "button": button, "drag_engine": "html5_cdp_drag" if drag_data is not None else "mouse",
    }


def _did_drag_change_dom(pre: dict[str, Any], post: dict[str, Any]) -> bool:
    if not pre or not post:
        return True
    for key in ("src", "dst"):
        p0, p1 = pre.get(key) or {}, post.get(key) or {}
        if p0.get("found") != p1.get("found"):
            return True
        for field in ("tag", "src", "text", "child_idx", "rect", "sibling_order"):
            if p0.get(field) != p1.get(field):
                return True
    return False


async def run_drag_with_probe(
    session: RawCdpSession,
    hi: HumanInput,
    endpoints: dict[str, Any],
    *,
    button: Literal["left", "right", "middle"] = "left",
    steps: int | None = None,
    duration_ms: int | None = None,
    hold_before_ms: int = 0,
    settle_ms: int = 0,
    mode: DragMode = "auto",
    cancel_on_fail: bool = False,
    jitter: bool = True,
    overshoot: bool = True,
    force: bool = False,
) -> tuple[dict[str, Any], float | None, float | None]:
    """Run pre-drag hit-test & draggable probe, execute mouse or HTML5 CDP drag, verify effect & clean up."""
    sx, sy = float(endpoints["from_x"]), float(endpoints["from_y"])
    ex, ey = float(endpoints["to_x"]), float(endpoints["to_y"])
    start_elem = endpoints.get("start_elem")
    resolved_ref = endpoints.get("ref")
    hit = await probe_click_target(
        session, sx, sy,
        expected_bounds=(start_elem.bounds if start_elem is not None else None),
        expected_role=(start_elem.role if start_elem is not None else ""),
        expected_name=(start_elem.name if start_elem is not None else ""),
    )
    hit_meta = enforce_hit_test_guard(hit, x=sx, y=sy, ref=resolved_ref, force=force, action_noun="drag")
    pre_probe = await _probe_drag_context(session, sx, sy, ex, ey)
    src_explicit_html5 = bool((pre_probe.get("src") or {}).get("explicit_draggable"))
    eff_overshoot = False if endpoints.get("to_pos", "center") != "center" else overshoot
    use_html5_intercept = (
        hasattr(session, "subscribe_events")
        and (mode == "html5" or (mode == "auto" and src_explicit_html5))
    )

    if use_html5_intercept:
        dragged = await _run_intercepted_html5_drag(
            session, hi, endpoints, button=button, steps=steps,
            hold_before_ms=hold_before_ms, settle_ms=settle_ms, jitter=jitter, overshoot=eff_overshoot,
        )
    else:
        dragged = await hi.drag(
            sx, sy, ex, ey,
            from_width=float(endpoints["from_width"]), from_height=float(endpoints["from_height"]),
            to_width=float(endpoints["to_width"]), to_height=float(endpoints["to_height"]),
            button=button, steps=steps, duration_ms=duration_ms,
            hold_before_ms=hold_before_ms, settle_ms=settle_ms,
            jitter=jitter, overshoot=eff_overshoot,
            preserve_delta=bool(endpoints.get("preserve_delta")), focus=True,
        )
        dragged.setdefault("drag_engine", "mouse")

    if pre_probe:
        await hi._pause(0.08)
        post_probe = await _probe_drag_context(session, sx, sy, ex, ey)
        if post_probe:
            changed = _did_drag_change_dom(pre_probe, post_probe)
            cleared_sel = False
            if post_probe.get("has_selection") and not pre_probe.get("has_selection") and not post_probe.get("selection_in_editable"):
                with suppress(OoneBrowserError, OSError, TimeoutError):
                    cleared_sel = bool(await session.evaluate_isolated(_CLEAR_STRAY_SELECTION_JS, await_promise=False, timeout=1.0))
            cancel_sent = False
            if cancel_on_fail and not changed:
                with suppress(OoneBrowserError, OSError, TimeoutError):
                    await hi.press_key("Escape", focus=False)
                    cancel_sent = True
            dragged["drag_effect"] = {
                "probed": True, "changed": changed, "engine": dragged.get("drag_engine", "mouse"),
                "cleared_stray_selection": cleared_sel, "cancel_sent": cancel_sent,
            }
            if not changed:
                dragged["drag_warning"] = "drag_no_visible_change"

    if resolved_ref is not None:
        dragged["ref"] = resolved_ref
    if endpoints.get("to_ref") is not None:
        dragged["to_ref"] = endpoints["to_ref"]
    if endpoints.get("to_pos") and endpoints.get("to_pos") != "center":
        dragged["to_pos"] = endpoints["to_pos"]
    if hit_meta is not None:
        dragged["hit_test"] = hit_meta
    return dragged, float(dragged["to_x"]), float(dragged["to_y"])
