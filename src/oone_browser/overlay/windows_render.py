"""GDI+ rendering routines for Windows layered glow border, Agent cursor, and control pill."""

from __future__ import annotations

import ctypes
import math
from typing import Any

from .protocol import css_to_physical_viewport_offset
from .win32_gdiplus import PointF, RectF, Win32GdiPlusApi, argb


def _fill_solid_path(api: Win32GdiPlusApi, gfx: ctypes.c_void_p, path: ctypes.c_void_p, col: int) -> None:
    brush = ctypes.c_void_p()
    if api.gdiplus.GdipCreateSolidFill(col, ctypes.byref(brush)) == 0 and brush.value:
        api.gdiplus.GdipFillPath(gfx, brush, path)
        api.gdiplus.GdipDeleteBrush(brush)


def _stroke_path(api: Win32GdiPlusApi, gfx: ctypes.c_void_p, path: ctypes.c_void_p, col: int, width: float) -> None:
    pen = ctypes.c_void_p()
    if api.gdiplus.GdipCreatePen1(col, width, 2, ctypes.byref(pen)) == 0 and pen.value:
        api.gdiplus.GdipDrawPath(gfx, pen, path)
        api.gdiplus.GdipDeletePen(pen)


def _fill_ellipse(
    api: Win32GdiPlusApi,
    gfx: ctypes.c_void_p,
    col: int,
    x: float,
    y: float,
    w: float,
    h: float,
) -> None:
    brush = ctypes.c_void_p()
    if api.gdiplus.GdipCreateSolidFill(col, ctypes.byref(brush)) == 0 and brush.value:
        api.gdiplus.GdipFillEllipse(gfx, brush, x, y, w, h)
        api.gdiplus.GdipDeleteBrush(brush)


def _draw_edge_glow(
    api: Win32GdiPlusApi,
    gfx: ctypes.c_void_p,
    *,
    w: int,
    h: int,
    scale: float,
    is_paused: bool,
    pulse: float,
) -> None:
    gp = api.gdiplus
    if is_paused:
        r, g, b = 234, 179, 8
        depth = max(4.0, 5.5 * scale)
        edge_a, rim_a = 20, 158
    else:
        r, g, b = 86, 168, 255
        depth = max(5.0, 7.0 * scale)
        edge_a = int(round(26 * pulse))
        rim_a = int(round(178 * pulse))

    c_edge, c_zero = argb(edge_a, r, g, b), argb(0, r, g, b)
    edges = (
        (RectF(0.0, 0.0, float(w), depth), c_edge, c_zero, 1),
        (RectF(0.0, float(h) - depth, float(w), depth), c_zero, c_edge, 1),
        (RectF(0.0, 0.0, depth, float(h)), c_edge, c_zero, 0),
        (RectF(float(w) - depth, 0.0, depth, float(h)), c_zero, c_edge, 0),
    )
    for rect_f, col1, col2, mode in edges:
        brush = ctypes.c_void_p()
        if gp.GdipCreateLineBrushFromRect(ctypes.byref(rect_f), col1, col2, mode, 3, ctypes.byref(brush)) == 0 and brush.value:
            gp.GdipFillRectangle(gfx, brush, rect_f.X, rect_f.Y, rect_f.Width, rect_f.Height)
            gp.GdipDeleteBrush(brush)

    rim_inset = 1.0 * scale
    rim_path = api.make_rounded_path(
        rim_inset,
        rim_inset,
        max(10.0, float(w) - rim_inset * 2.0),
        max(10.0, float(h) - rim_inset * 2.0),
        8.5 * scale,
    )
    _stroke_path(api, gfx, rim_path, argb(rim_a, r, g, b), max(1.3, 1.5 * scale))
    gp.GdipDeletePath(rim_path)


def _draw_cursor_micro_tag(
    api: Win32GdiPlusApi,
    gfx: ctypes.c_void_p,
    *,
    cx: float,
    cy: float,
    w: int,
    h: int,
    scale: float,
    label: str,
) -> None:
    gp = api.gdiplus
    fam = api.get_font_family()
    if not fam.value:
        return
    try:
        font = ctypes.c_void_p()
        if gp.GdipCreateFont(fam, 10.5 * scale, 0, 2, ctypes.byref(font)) != 0 or not font.value:
            return
        fmt = ctypes.c_void_p()
        try:
            gp.GdipCreateStringFormat(0, 0, ctypes.byref(fmt))
            gp.GdipSetStringFormatAlign(fmt, 1)
            gp.GdipSetStringFormatLineAlign(fmt, 1)
            layout = RectF(0.0, 0.0, 260.0 * scale, 32.0 * scale)
            measured = RectF()
            c_fit, l_fit = ctypes.c_int(0), ctypes.c_int(0)
            gp.GdipMeasureString(
                gfx, label, len(label), font, ctypes.byref(layout), fmt,
                ctypes.byref(measured), ctypes.byref(c_fit), ctypes.byref(l_fit),
            )
            pill_w = max(68.0 * scale, measured.Width + 18.0 * scale)
            pill_h = 22.0 * scale
            px = cx + 14.0 * scale
            py = cy + 10.0 * scale
            if px + pill_w > float(w) - 12.0 * scale:
                px = max(12.0 * scale, cx - pill_w - 8.0 * scale)
            if py + pill_h > float(h) - 64.0 * scale:
                py = max(12.0 * scale, cy - pill_h - 6.0 * scale)

            p_path = api.make_rounded_path(px, py, pill_w, pill_h, pill_h / 2.0)
            _fill_solid_path(api, gfx, p_path, argb(232, 15, 19, 28))
            _stroke_path(api, gfx, p_path, argb(42, 255, 255, 255), max(1.0, 1.0 * scale))
            gp.GdipDeletePath(p_path)

            tb = ctypes.c_void_p()
            if gp.GdipCreateSolidFill(argb(245, 241, 245, 249), ctypes.byref(tb)) == 0 and tb.value:
                trect = RectF(px, py, pill_w, pill_h)
                gp.GdipDrawString(gfx, label, len(label), font, ctypes.byref(trect), fmt, tb)
                gp.GdipDeleteBrush(tb)
        finally:
            if fmt.value:
                gp.GdipDeleteStringFormat(fmt)
            gp.GdipDeleteFont(font)
    finally:
        gp.GdipDeleteFontFamily(fam)


def _draw_agent_cursor(
    api: Win32GdiPlusApi,
    gfx: ctypes.c_void_p,
    *,
    w: int,
    h: int,
    scale: float,
    state: dict[str, Any],
) -> None:
    gp = api.gdiplus
    fl, ft, _fw, _fh = state["frame_rect"]
    cl, ct, cw, ch = state["client_rect"]
    sx, sy = css_to_physical_viewport_offset(
        state["cursor_css_x"],
        state["cursor_css_y"],
        client_left=cl,
        client_top=ct,
        client_width=cw,
        client_height=ch,
        viewport_width=state["viewport_w"],
        viewport_height=state["viewport_h"],
        device_scale_factor=state["viewport_dpr"],
    )
    cx = max(4.0, min(float(w) - 4.0, sx - float(fl)))
    cy = max(4.0, min(float(h) - 4.0, sy - float(ft)))

    for rad_mul, alpha in ((14.0, 20), (8.0, 40)):
        rad = rad_mul * scale
        _fill_ellipse(api, gfx, argb(alpha, 86, 168, 255), cx + 2.5 * scale - rad, cy + 3.0 * scale - rad, rad * 2.0, rad * 2.0)

    pts_arr = (PointF * 7)(
        PointF(cx, cy),
        PointF(cx, cy + 16.5 * scale),
        PointF(cx + 4.3 * scale, cy + 12.6 * scale),
        PointF(cx + 7.2 * scale, cy + 18.4 * scale),
        PointF(cx + 9.4 * scale, cy + 17.3 * scale),
        PointF(cx + 6.4 * scale, cy + 11.5 * scale),
        PointF(cx + 12.0 * scale, cy + 11.5 * scale),
    )
    fill_b = ctypes.c_void_p()
    if gp.GdipCreateSolidFill(argb(242, 15, 19, 28), ctypes.byref(fill_b)) == 0 and fill_b.value:
        gp.GdipFillPolygon(gfx, fill_b, pts_arr, 7, 0)
        gp.GdipDeleteBrush(fill_b)
    out_p = ctypes.c_void_p()
    if gp.GdipCreatePen1(argb(255, 255, 255, 255), max(1.2, 1.4 * scale), 2, ctypes.byref(out_p)) == 0 and out_p.value:
        gp.GdipDrawPolygon(gfx, out_p, pts_arr, 7)
        gp.GdipDeletePen(out_p)

    _draw_cursor_micro_tag(
        api, gfx, cx=cx, cy=cy, w=w, h=h, scale=scale, label=str(state.get("action_label") or "控制中")
    )


def draw_glow_surface(
    api: Win32GdiPlusApi,
    gfx: ctypes.c_void_p,
    *,
    w: int,
    h: int,
    scale: float,
    state: dict[str, Any],
) -> None:
    """Render minimalist hairline edge glow plus floating vector cursor & micro-tag."""
    is_paused = state["control_status"] == "paused"
    pulse = 0.88 + 0.12 * math.sin(float(state["pulse_phase"]))
    _draw_edge_glow(api, gfx, w=w, h=h, scale=scale, is_paused=is_paused, pulse=pulse)
    if not is_paused and state["cursor_visible"]:
        _draw_agent_cursor(api, gfx, w=w, h=h, scale=scale, state=state)


def _draw_pill_controls(
    api: Win32GdiPlusApi,
    gfx: ctypes.c_void_p,
    *,
    w: int,
    h: int,
    scale: float,
    is_paused: bool,
    hover_btn: str,
) -> tuple[tuple[float, float, float, float], tuple[float, float, float, float], float]:
    gp = api.gdiplus
    btn_h = 24.0 * scale
    btn_y = (float(h) - btn_h) / 2.0
    abort_d = 24.0 * scale
    prim_w = (76.0 if is_paused else 48.0) * scale
    ax = float(w) - 8.0 * scale - abort_d
    px = ax - 6.0 * scale - prim_w
    div_x = px - 9.0 * scale

    div_b = ctypes.c_void_p()
    if gp.GdipCreateSolidFill(argb(32, 255, 255, 255), ctypes.byref(div_b)) == 0 and div_b.value:
        gp.GdipFillRectangle(gfx, div_b, div_x, (float(h) - 14.0 * scale) / 2.0, max(1.0, 1.0 * scale), 14.0 * scale)
        gp.GdipDeleteBrush(div_b)

    p_path = api.make_rounded_path(px, btn_y, prim_w, btn_h, btn_h / 2.0)
    if is_paused:
        p_bg = argb(245, 79, 146, 255) if hover_btn == "primary" else argb(228, 59, 130, 246)
    else:
        p_bg = argb(54, 255, 255, 255) if hover_btn == "primary" else argb(26, 255, 255, 255)
    _fill_solid_path(api, gfx, p_path, p_bg)
    if not is_paused:
        _stroke_path(api, gfx, p_path, argb(38, 255, 255, 255), max(1.0, 1.0 * scale))
    gp.GdipDeletePath(p_path)

    a_bg = argb(76, 239, 68, 68) if hover_btn == "abort" else argb(14, 255, 255, 255)
    _fill_ellipse(api, gfx, a_bg, ax, btn_y, abort_d, abort_d)
    x_col = argb(250, 254, 202, 202) if hover_btn == "abort" else argb(185, 203, 213, 225)
    xp = ctypes.c_void_p()
    if gp.GdipCreatePen1(x_col, max(1.3, 1.5 * scale), 2, ctypes.byref(xp)) == 0 and xp.value:
        gp.GdipSetPenStartCap(xp, 2)
        gp.GdipSetPenEndCap(xp, 2)
        cx_a, cy_a, arm = ax + abort_d / 2.0, btn_y + abort_d / 2.0, 3.8 * scale
        gp.GdipDrawLine(gfx, xp, cx_a - arm, cy_a - arm, cx_a + arm, cy_a + arm)
        gp.GdipDrawLine(gfx, xp, cx_a + arm, cy_a - arm, cx_a - arm, cy_a + arm)
        gp.GdipDeletePen(xp)

    return (px, btn_y, prim_w, btn_h), (ax, btn_y, abort_d, abort_d), div_x


def _draw_pill_typography(
    api: Win32GdiPlusApi,
    gfx: ctypes.c_void_p,
    *,
    h: int,
    scale: float,
    is_paused: bool,
    div_x: float,
    primary_rect: tuple[float, float, float, float],
) -> None:
    gp = api.gdiplus
    fam = api.get_font_family()
    if not fam.value:
        return
    fmt_left, fmt_center = ctypes.c_void_p(), ctypes.c_void_p()
    try:
        gp.GdipCreateStringFormat(0, 0, ctypes.byref(fmt_left))
        gp.GdipSetStringFormatAlign(fmt_left, 0)
        gp.GdipSetStringFormatLineAlign(fmt_left, 1)
        gp.GdipCreateStringFormat(0, 0, ctypes.byref(fmt_center))
        gp.GdipSetStringFormatAlign(fmt_center, 1)
        gp.GdipSetStringFormatLineAlign(fmt_center, 1)

        def _draw_text(text: str, rect: RectF, size: float, bold: bool, col: int, fmt: ctypes.c_void_p) -> None:
            f = ctypes.c_void_p()
            if gp.GdipCreateFont(fam, size * scale, 1 if bold else 0, 2, ctypes.byref(f)) == 0 and f.value:
                b = ctypes.c_void_p()
                if gp.GdipCreateSolidFill(col, ctypes.byref(b)) == 0 and b.value:
                    gp.GdipDrawString(gfx, text, len(text), f, ctypes.byref(rect), fmt, b)
                    gp.GdipDeleteBrush(b)
                gp.GdipDeleteFont(f)

        text_x = 27.0 * scale
        text_w = max(72.0 * scale, div_x - text_x - 6.0 * scale)
        status_txt = "已接管 · 待交回" if is_paused else "OONE · 控制中"
        status_col = argb(255, 253, 230, 138) if is_paused else argb(245, 241, 245, 249)
        _draw_text(status_txt, RectF(text_x, 0.0, text_w, float(h)), 11.2, False, status_col, fmt_left)

        px, btn_y, prim_w, btn_h = primary_rect
        p_label = "交回 Agent" if is_paused else "接管"
        _draw_text(p_label, RectF(px, btn_y, prim_w, btn_h), 10.8, is_paused, argb(255, 255, 255, 255), fmt_center)
    finally:
        if fmt_left.value:
            gp.GdipDeleteStringFormat(fmt_left)
        if fmt_center.value:
            gp.GdipDeleteStringFormat(fmt_center)
        gp.GdipDeleteFontFamily(fam)


def draw_pill_surface(
    api: Win32GdiPlusApi,
    gfx: ctypes.c_void_p,
    *,
    w: int,
    h: int,
    scale: float,
    is_paused: bool,
    pulse_phase: float,
    hover_btn: str,
) -> tuple[tuple[float, float, float, float], tuple[float, float, float, float]]:
    """Render 38px liquid-glass stadium control pill and return `(primary_rect, abort_rect)`."""
    pulse = 0.82 + 0.18 * math.sin(pulse_phase)
    radius = (float(h) - 2.0) / 2.0
    bg_path = api.make_rounded_path(1.0, 1.0, float(w) - 2.0, float(h) - 2.0, radius)
    _fill_solid_path(api, gfx, bg_path, argb(232, 15, 19, 28))
    rim_col = argb(66, 234, 179, 8) if is_paused else argb(38, 255, 255, 255)
    _stroke_path(api, gfx, bg_path, rim_col, max(1.0, 1.0 * scale))
    api.gdiplus.GdipDeletePath(bg_path)

    dot_size = 7.0 * scale
    dot_x, dot_y = 14.0 * scale, (float(h) - dot_size) / 2.0
    if is_paused:
        dot_col, halo_col = argb(255, 251, 191, 36), argb(44, 251, 191, 36)
    else:
        dot_col, halo_col = argb(255, 56, 189, 248), argb(int(round(52 * pulse)), 56, 189, 248)
    _fill_ellipse(api, gfx, halo_col, dot_x - 3.5 * scale, dot_y - 3.5 * scale, dot_size + 7.0 * scale, dot_size + 7.0 * scale)
    _fill_ellipse(api, gfx, dot_col, dot_x, dot_y, dot_size, dot_size)

    primary_rect, abort_rect, div_x = _draw_pill_controls(
        api, gfx, w=w, h=h, scale=scale, is_paused=is_paused, hover_btn=hover_btn
    )
    _draw_pill_typography(
        api, gfx, h=h, scale=scale, is_paused=is_paused, div_x=div_x, primary_rect=primary_rect
    )
    return primary_rect, abort_rect
