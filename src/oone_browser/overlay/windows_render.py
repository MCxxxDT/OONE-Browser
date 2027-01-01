"""Muse-inspired GDI+ viewport ambient blue glow + top-center concave notch renderer."""

from __future__ import annotations

import ctypes
import math
from typing import Any

from .protocol import css_to_physical_viewport_offset
from .win32_gdiplus import PointF, RectF, Win32GdiPlusApi, argb, wintypes


def _fill_solid_path(api: Win32GdiPlusApi, gfx: ctypes.c_void_p, path: ctypes.c_void_p, col: int) -> None:
    brush = ctypes.c_void_p()
    if api.gdiplus.GdipCreateSolidFill(col, ctypes.byref(brush)) == 0 and brush.value:
        api.gdiplus.GdipFillPath(gfx, brush, path)
        api.gdiplus.GdipDeleteBrush(brush)


def _fill_gradient_path(
    api: Win32GdiPlusApi,
    gfx: ctypes.c_void_p,
    path: ctypes.c_void_p,
    rect: RectF,
    col1: int,
    col2: int,
    *,
    angle: float = 90.0,
) -> None:
    brush = ctypes.c_void_p()
    if (
        api.gdiplus.GdipCreateLineBrushFromRectWithAngle(
            ctypes.byref(rect), col1, col2, float(angle), False, 3, ctypes.byref(brush)
        )
        == 0
        and brush.value
    ):
        api.gdiplus.GdipFillPath(gfx, brush, path)
        api.gdiplus.GdipDeleteBrush(brush)


def _fill_radial_glow(
    api: Win32GdiPlusApi,
    gfx: ctypes.c_void_p,
    *,
    cx: float,
    cy: float,
    rx: float,
    ry: float,
    center_col: int,
    edge_col: int = 0x00000000,
) -> None:
    """Mathematically smooth radial gradient glow (zero concentric ring banding)."""
    gp = api.gdiplus
    path = ctypes.c_void_p()
    if gp.GdipCreatePath(0, ctypes.byref(path)) != 0 or not path.value:
        return
    try:
        gp.GdipAddPathEllipse(path, float(cx - rx), float(cy - ry), float(rx * 2.0), float(ry * 2.0))
        brush = ctypes.c_void_p()
        if gp.GdipCreatePathGradientFromPath(path, ctypes.byref(brush)) != 0 or not brush.value:
            return
        try:
            gp.GdipSetPathGradientCenterColor(brush, center_col)
            surround = (wintypes.DWORD * 1)(edge_col)
            cnt = ctypes.c_int(1)
            gp.GdipSetPathGradientSurroundColorsWithCount(brush, surround, ctypes.byref(cnt))
            gp.GdipFillPath(gfx, brush, path)
        finally:
            gp.GdipDeleteBrush(brush)
    finally:
        gp.GdipDeletePath(path)


def _stroke_path(api: Win32GdiPlusApi, gfx: ctypes.c_void_p, path: ctypes.c_void_p, col: int, width: float) -> None:
    pen = ctypes.c_void_p()
    if api.gdiplus.GdipCreatePen1(col, float(width), 2, ctypes.byref(pen)) == 0 and pen.value:
        api.gdiplus.GdipDrawPath(gfx, pen, path)
        api.gdiplus.GdipDeletePen(pen)


def _stroke_gradient_path(
    api: Win32GdiPlusApi,
    gfx: ctypes.c_void_p,
    path: ctypes.c_void_p,
    rect: RectF,
    col1: int,
    col2: int,
    width: float,
    *,
    angle: float = 90.0,
) -> None:
    gp = api.gdiplus
    brush = ctypes.c_void_p()
    if (
        gp.GdipCreateLineBrushFromRectWithAngle(
            ctypes.byref(rect), col1, col2, float(angle), False, 3, ctypes.byref(brush)
        )
        != 0
        or not brush.value
    ):
        return
    try:
        pen = ctypes.c_void_p()
        if gp.GdipCreatePen2(brush, float(width), 2, ctypes.byref(pen)) == 0 and pen.value:
            gp.GdipDrawPath(gfx, pen, path)
            gp.GdipDeletePen(pen)
    finally:
        gp.GdipDeleteBrush(brush)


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
        api.gdiplus.GdipFillEllipse(gfx, brush, float(x), float(y), float(w), float(h))
        api.gdiplus.GdipDeleteBrush(brush)


def _make_concave_notch_path(
    api: Win32GdiPlusApi,
    *,
    left_x: float,
    right_x: float,
    top_y: float,
    notch_h: float,
    ear_r: float,
    bot_r: float,
) -> ctypes.c_void_p:
    """Build Muse-style top notch path with smooth concave shoulders flaring into top viewport edge."""
    gp = api.gdiplus
    path = ctypes.c_void_p()
    gp.GdipCreatePath(0, ctypes.byref(path))
    by = top_y + notch_h
    er = min(ear_r, notch_h * 0.48)
    br = min(bot_r, notch_h - er * 0.65, (right_x - left_x) * 0.25)

    # Top-left concave ear shoulder flowing down into left wall
    gp.GdipAddPathBezier(
        path,
        left_x - er, top_y,
        left_x - er * 0.28, top_y,
        left_x, top_y + er * 0.28,
        left_x, top_y + er,
    )
    if by - br > top_y + er:
        gp.GdipAddPathLine(path, left_x, top_y + er, left_x, by - br)
    # Bottom-left rounded corner
    gp.GdipAddPathBezier(
        path,
        left_x, by - br,
        left_x, by - br * 0.36,
        left_x + br * 0.36, by,
        left_x + br, by,
    )
    # Bottom straight edge
    gp.GdipAddPathLine(path, left_x + br, by, right_x - br, by)
    # Bottom-right rounded corner
    gp.GdipAddPathBezier(
        path,
        right_x - br, by,
        right_x - br * 0.36, by,
        right_x, by - br * 0.36,
        right_x, by - br,
    )
    if by - br > top_y + er:
        gp.GdipAddPathLine(path, right_x, by - br, right_x, top_y + er)
    # Top-right concave ear shoulder flaring smoothly back to top edge
    gp.GdipAddPathBezier(
        path,
        right_x, top_y + er,
        right_x, top_y + er * 0.28,
        right_x + er * 0.28, top_y,
        right_x + er, top_y,
    )
    gp.GdipClosePathFigure(path)
    return path


def _make_viewport_frame_path(
    api: Win32GdiPlusApi,
    x: float,
    y: float,
    w: float,
    h: float,
    bottom_radius: float,
) -> ctypes.c_void_p:
    """Build viewport border path: crisp 90-degree top corners flush with Chrome's bar, rounded Windows 11 bottom corners."""
    gp = api.gdiplus
    path = ctypes.c_void_p()
    gp.GdipCreatePath(0, ctypes.byref(path))
    r = max(1.0, min(float(bottom_radius), w / 2.0, h / 2.0))
    d = r * 2.0
    gp.GdipAddPathLine(path, x, y, x + w, y)
    gp.GdipAddPathLine(path, x + w, y, x + w, y + h - r)
    gp.GdipAddPathArc(path, x + w - d, y + h - d, d, d, 0.0, 90.0)
    gp.GdipAddPathLine(path, x + w - r, y + h, x + r, y + h)
    gp.GdipAddPathArc(path, x, y + h - d, d, d, 90.0, 90.0)
    gp.GdipAddPathLine(path, x, y + h - r, x, y)
    gp.GdipClosePathFigure(path)
    return path


def _draw_viewport_ambient_glow(
    api: Win32GdiPlusApi,
    gfx: ctypes.c_void_p,
    *,
    vp_rect: tuple[int, int, int, int],
    scale: float,
    is_paused: bool,
    pulse_phase: float,
) -> None:
    """Muse-style soft atmospheric blue inner edge glow while running; 100% clean unobstructed page when paused."""
    if is_paused:
        return
    gp = api.gdiplus
    vx, vy, vw, vh = (float(vp_rect[0]), float(vp_rect[1]), float(vp_rect[2]), float(vp_rect[3]))
    if vw < 60.0 or vh < 60.0:
        return
    pulse = 0.88 + 0.12 * math.sin(pulse_phase)
    angle = 25.0 + 16.0 * math.sin(pulse_phase * 0.3)
    bot_r = 8.0 * scale

    clip_path = _make_viewport_frame_path(api, vx, vy, vw, vh, bot_r)
    rim_path = _make_viewport_frame_path(
        api, vx + 0.75 * scale, vy + 0.75 * scale, vw - 1.5 * scale, vh - 1.5 * scale, max(2.0, bot_r - 0.75 * scale)
    )
    grad_rect = RectF(vx, vy, vw, vh)

    # Calibrated for true sRGB premultiplied alpha (no gamma-2.2 washout): velvety cobalt-sky inner aura
    c1_rgb, c2_rgb = (59, 130, 246), (112, 168, 255)
    layers = (
        (30.0, int(round(10 * pulse))),
        (21.0, int(round(16 * pulse))),
        (14.0, int(round(26 * pulse))),
        (8.6, int(round(42 * pulse))),
        (4.6, int(round(72 * pulse))),
        (2.2, int(round(125 * pulse))),
        (1.2, int(round(215 * pulse))),
    )

    try:
        gp.GdipSetClipPath(gfx, clip_path, 0)
        for stroke_w, alpha in layers:
            _stroke_gradient_path(
                api, gfx, rim_path, grad_rect, argb(alpha, *c1_rgb), argb(alpha, *c2_rgb), stroke_w * scale, angle=angle
            )
    finally:
        gp.GdipResetClip(gfx)
        gp.GdipDeletePath(rim_path)
        gp.GdipDeletePath(clip_path)


def _scale_alpha(alpha: int, factor: float) -> int:
    return max(0, min(255, int(round(alpha * factor))))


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
    alpha_scale: float = 1.0,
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
            gp.GdipSetStringFormatAlign(fmt, 0)
            gp.GdipSetStringFormatLineAlign(fmt, 1)
            layout = RectF(0.0, 0.0, 240.0 * scale, 30.0 * scale)
            measured = RectF()
            c_fit, l_fit = ctypes.c_int(0), ctypes.c_int(0)
            gp.GdipMeasureString(
                gfx, label, len(label), font, ctypes.byref(layout), fmt,
                ctypes.byref(measured), ctypes.byref(c_fit), ctypes.byref(l_fit),
            )
            pill_w = max(76.0 * scale, measured.Width + 26.0 * scale)
            pill_h = 24.0 * scale
            px = cx + 15.0 * scale
            py = cy + 12.0 * scale
            if px + pill_w > float(w) - 16.0 * scale:
                px = max(14.0 * scale, cx - pill_w - 10.0 * scale)
            if py + pill_h > float(h) - 24.0 * scale:
                py = max(44.0 * scale, cy - pill_h - 8.0 * scale)

            rad = pill_h / 2.0
            for spread, dy, alpha in ((5.0, 3.8, 7), (3.2, 2.4, 14), (1.6, 1.2, 22)):
                sp = spread * scale
                sh = api.make_rounded_path(px - sp, py + dy * scale - sp * 0.4, pill_w + sp * 2.0, pill_h + sp * 1.4, rad + sp * 0.8)
                _fill_solid_path(api, gfx, sh, argb(_scale_alpha(alpha, alpha_scale), 10, 20, 48))
                gp.GdipDeletePath(sh)

            p_path = api.make_rounded_path(px, py, pill_w, pill_h, rad)
            p_rect = RectF(px, py, pill_w, pill_h)
            _fill_gradient_path(
                api, gfx, p_path, p_rect,
                argb(_scale_alpha(244, alpha_scale), 18, 22, 32),
                argb(_scale_alpha(252, alpha_scale), 9, 12, 18),
                angle=90.0,
            )
            _stroke_path(api, gfx, p_path, argb(_scale_alpha(70, alpha_scale), 120, 175, 255), max(1.0, 1.0 * scale))
            gp.GdipDeletePath(p_path)

            dot_d = 5.2 * scale
            _fill_ellipse(
                api, gfx, argb(_scale_alpha(255, alpha_scale), 96, 165, 250),
                px + 9.0 * scale, py + (pill_h - dot_d) / 2.0, dot_d, dot_d,
            )

            tb = ctypes.c_void_p()
            if gp.GdipCreateSolidFill(argb(_scale_alpha(248, alpha_scale), 244, 248, 255), ctypes.byref(tb)) == 0 and tb.value:
                trect = RectF(px + 18.0 * scale, py - 0.3 * scale, pill_w - 22.0 * scale, pill_h)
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
    alpha_scale = max(0.0, min(1.0, float(state.get("cursor_alpha", 1.0))))
    if alpha_scale <= 0.01:
        return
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

    _fill_radial_glow(
        api, gfx, cx=cx + 2.0 * scale, cy=cy + 3.0 * scale, rx=19.0 * scale, ry=19.0 * scale,
        center_col=argb(_scale_alpha(72, alpha_scale), 96, 165, 250), edge_col=argb(0, 96, 165, 250),
    )

    def _cursor_pts(ox: float, oy: float) -> Any:
        return (PointF * 7)(
            PointF(cx + ox, cy + oy),
            PointF(cx + ox, cy + oy + 17.0 * scale),
            PointF(cx + ox + 4.3 * scale, cy + oy + 13.0 * scale),
            PointF(cx + ox + 7.2 * scale, cy + oy + 18.8 * scale),
            PointF(cx + ox + 9.5 * scale, cy + oy + 17.6 * scale),
            PointF(cx + ox + 6.6 * scale, cy + oy + 11.8 * scale),
            PointF(cx + ox + 12.5 * scale, cy + oy + 11.7 * scale),
        )

    for ox, oy, a in ((1.8 * scale, 2.8 * scale, 24), (0.9 * scale, 1.5 * scale, 40)):
        sb = ctypes.c_void_p()
        if gp.GdipCreateSolidFill(argb(_scale_alpha(a, alpha_scale), 6, 12, 26), ctypes.byref(sb)) == 0 and sb.value:
            gp.GdipFillPolygon(gfx, sb, _cursor_pts(ox, oy), 7, 0)
            gp.GdipDeleteBrush(sb)

    pts = _cursor_pts(0.0, 0.0)
    fill_b = ctypes.c_void_p()
    if gp.GdipCreateSolidFill(argb(_scale_alpha(248, alpha_scale), 12, 16, 26), ctypes.byref(fill_b)) == 0 and fill_b.value:
        gp.GdipFillPolygon(gfx, fill_b, pts, 7, 0)
        gp.GdipDeleteBrush(fill_b)
    out_p = ctypes.c_void_p()
    if gp.GdipCreatePen1(argb(_scale_alpha(255, alpha_scale), 255, 255, 255), max(1.3, 1.5 * scale), 2, ctypes.byref(out_p)) == 0 and out_p.value:
        gp.GdipDrawPolygon(gfx, out_p, pts, 7)
        gp.GdipDeletePen(out_p)

    _draw_cursor_micro_tag(
        api, gfx, cx=cx, cy=cy, w=w, h=h, scale=scale,
        label=str(state.get("action_label") or "工作中..."), alpha_scale=alpha_scale,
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
    """Render Muse-style viewport-fitted ambient blue glow + floating Agent cursor."""
    is_paused = state["control_status"] == "paused"
    vp_rect = state.get("viewport_rect_in_frame") or (0, 0, w, h)
    _draw_viewport_ambient_glow(
        api, gfx, vp_rect=vp_rect, scale=scale, is_paused=is_paused, pulse_phase=float(state["pulse_phase"])
    )
    if not is_paused and state["cursor_visible"]:
        _draw_agent_cursor(api, gfx, w=w, h=h, scale=scale, state=state)


def _format_notch_status(is_paused: bool, action_label: str, *, has_logo: bool) -> str:
    if is_paused:
        return "已接管" if has_logo else "OONE · 已接管"
    raw = str(action_label or "").strip()
    if raw.startswith("Agent "):
        raw = raw[6:].strip()
    if raw in {"正在恢复", "唤醒中"}:
        return "唤醒中..." if has_logo else "OONE 唤醒中..."
    if not raw or raw in {"控制中", "正在控制", "已连接", "工作中"}:
        return "工作中..." if has_logo else "OONE 工作中..."
    short = raw.replace("正在", "").strip()
    if len(short) > 6:
        short = short[:6]
    return f"{short}..." if has_logo else f"OONE {short}..."


def _draw_oone_brand_mark(
    api: Win32GdiPlusApi,
    gfx: ctypes.c_void_p,
    *,
    body_l: float,
    top_y: float,
    notch_h: float,
    scale: float,
    is_paused: bool,
    pulse: float,
) -> tuple[bool, float]:
    """Draw refined status LED dot + razor-sharp official Gothic OONE logo PNG; return `(has_logo, text_x)`."""
    dot_d = 5.4 * scale
    dot_cx = body_l + 15.0 * scale
    dot_cy = top_y + notch_h / 2.0
    if is_paused:
        _fill_ellipse(api, gfx, argb(190, 148, 163, 184), dot_cx - dot_d / 2.0, dot_cy - dot_d / 2.0, dot_d, dot_d)
    else:
        dot_rgb = (96, 165, 250)
        _fill_radial_glow(
            api, gfx, cx=dot_cx, cy=dot_cy, rx=7.8 * scale, ry=7.8 * scale,
            center_col=argb(int(round(92 * pulse)), *dot_rgb), edge_col=argb(0, *dot_rgb),
        )
        _fill_ellipse(api, gfx, argb(255, *dot_rgb), dot_cx - dot_d / 2.0, dot_cy - dot_d / 2.0, dot_d, dot_d)

    logo_img = api.get_oone_logo_image()
    if logo_img is not None:
        logo_h = 14.4 * scale
        logo_w = logo_h * 3.61  # exact 256x71 wordmark aspect ratio
        lx = body_l + 24.5 * scale
        ly = top_y + (notch_h - logo_h) / 2.0 + 0.3 * scale
        api.gdiplus.GdipDrawImageRect(gfx, logo_img, float(lx), float(ly), float(logo_w), float(logo_h))
        return True, lx + logo_w + 8.5 * scale
    return False, body_l + 26.0 * scale


def _draw_notch_controls(
    api: Win32GdiPlusApi,
    gfx: ctypes.c_void_p,
    *,
    body_l: float,
    body_r: float,
    top_y: float,
    notch_h: float,
    scale: float,
    is_paused: bool,
    hover_btn: str,
) -> tuple[tuple[float, float, float, float], tuple[float, float, float, float]]:
    gp = api.gdiplus
    btn_h = 22.0 * scale
    btn_y = top_y + (notch_h - btn_h) / 2.0
    abort_d = 22.0 * scale
    prim_w = (62.0 if is_paused else 44.0) * scale
    ax = body_r - 10.5 * scale - abort_d
    px = ax - 5.0 * scale - prim_w

    p_rect = RectF(px, btn_y, prim_w, btn_h)
    p_path = api.make_rounded_path(px, btn_y, prim_w, btn_h, btn_h / 2.0)
    if is_paused:
        # Monochrome luxury crisp white pill button with obsidian ink (Apple / Linear / Vercel aesthetic)
        c1 = argb(255, 255, 255, 255) if hover_btn == "primary" else argb(250, 246, 248, 252)
        c2 = argb(255, 240, 244, 250) if hover_btn == "primary" else argb(248, 230, 235, 244)
        _fill_gradient_path(api, gfx, p_path, p_rect, c1, c2, angle=90.0)
        ix, iy = px + 11.0 * scale, btn_y + btn_h / 2.0
        tri = (PointF * 3)(PointF(ix, iy - 3.1 * scale), PointF(ix, iy + 3.1 * scale), PointF(ix + 4.8 * scale, iy))
        tb = ctypes.c_void_p()
        if gp.GdipCreateSolidFill(argb(248, 11, 15, 24), ctypes.byref(tb)) == 0 and tb.value:
            gp.GdipFillPolygon(gfx, tb, tri, 3, 0)
            gp.GdipDeleteBrush(tb)
    else:
        # True-sRGB subtle translucent dark glass button (clean & understated, never muddy gray)
        bg = argb(46, 255, 255, 255) if hover_btn == "primary" else argb(22, 255, 255, 255)
        _fill_solid_path(api, gfx, p_path, bg)
        _stroke_path(
            api, gfx, p_path, argb(76 if hover_btn == "primary" else 36, 255, 255, 255), max(0.9, 0.9 * scale)
        )
    gp.GdipDeletePath(p_path)

    if hover_btn == "abort":
        _fill_ellipse(api, gfx, argb(190, 239, 68, 68), ax, btn_y, abort_d, abort_d)
    x_col = argb(255, 255, 255, 255) if hover_btn == "abort" else argb(165, 203, 213, 225)
    xp = ctypes.c_void_p()
    if gp.GdipCreatePen1(x_col, max(1.2, 1.35 * scale), 2, ctypes.byref(xp)) == 0 and xp.value:
        gp.GdipSetPenStartCap(xp, 2)
        gp.GdipSetPenEndCap(xp, 2)
        cx_a, cy_a, arm = ax + abort_d / 2.0, btn_y + abort_d / 2.0, 3.2 * scale
        gp.GdipDrawLine(gfx, xp, cx_a - arm, cy_a - arm, cx_a + arm, cy_a + arm)
        gp.GdipDrawLine(gfx, xp, cx_a + arm, cy_a - arm, cx_a - arm, cy_a + arm)
        gp.GdipDeletePen(xp)

    return (px, btn_y, prim_w, btn_h), (ax, btn_y, abort_d, abort_d)


def _draw_notch_typography(
    api: Win32GdiPlusApi,
    gfx: ctypes.c_void_p,
    *,
    text_x: float,
    has_logo: bool,
    top_y: float,
    notch_h: float,
    scale: float,
    is_paused: bool,
    action_label: str,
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

        px, btn_y, prim_w, btn_h = primary_rect
        text_w = max(48.0 * scale, px - text_x - 6.0 * scale)
        status_txt = _format_notch_status(is_paused, action_label, has_logo=has_logo)
        status_col = argb(205, 198, 208, 224) if is_paused else argb(226, 218, 228, 244)
        _draw_text(status_txt, RectF(text_x, top_y - 0.4 * scale, text_w, notch_h), 11.1, False, status_col, fmt_left)

        if is_paused:
            _draw_text(
                "交回",
                RectF(px + 16.5 * scale, btn_y - 0.3 * scale, prim_w - 20.5 * scale, btn_h),
                10.5, True, argb(250, 11, 15, 24), fmt_center,
            )
        else:
            _draw_text(
                "接管",
                RectF(px, btn_y - 0.3 * scale, prim_w, btn_h),
                10.3, False, argb(228, 226, 234, 246), fmt_center,
            )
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
    action_label: str = "",
) -> tuple[tuple[float, float, float, float], tuple[float, float, float, float]]:
    """Render Muse-style obsidian top-center concave notch with soft cobalt-blue under-glow."""
    gp = api.gdiplus
    pulse = 0.84 + 0.16 * math.sin(pulse_phase)
    notch_h = max(28.0 * scale, float(h) - 26.0 * scale)
    ear_r = 12.5 * scale
    side_margin = 30.0 * scale
    body_l = side_margin
    body_r = max(body_l + 140.0 * scale, float(w) - side_margin)
    body_w = body_r - body_l
    top_y = 0.0

    # 1. Soft cobalt-blue halo ONLY while Agent is actively working; paused mode stays ultra-clean neutral shadow
    if not is_paused:
        glow_rgb = (78, 148, 255)
        glow_cy = notch_h * 0.56
        glow_rx = min(body_w * 0.53 + 13.0 * scale, float(w) * 0.5 - 2.0)
        glow_ry = min(notch_h * 0.64 + 13.0 * scale, float(h) - glow_cy - 2.0)
        _fill_radial_glow(
            api, gfx, cx=(body_l + body_r) / 2.0, cy=glow_cy,
            rx=max(10.0, glow_rx), ry=max(10.0, glow_ry),
            center_col=argb(int(round(120 * pulse)), *glow_rgb), edge_col=argb(0, *glow_rgb),
        )
    # Soft ambient grounding shadow directly beneath the obsidian curve
    shadow_passes = ((7.5, 5.5, 10), (4.8, 3.6, 18), (2.4, 2.0, 28), (1.1, 0.9, 38)) if is_paused else ((5.5, 4.5, 14), (3.0, 2.5, 24), (1.3, 1.1, 36))
    for dy, spread, alpha in shadow_passes:
        sh_path = _make_concave_notch_path(
            api,
            left_x=body_l - spread * scale,
            right_x=body_r + spread * scale,
            top_y=top_y,
            notch_h=notch_h + dy * scale,
            ear_r=ear_r,
            bot_r=17.0 * scale,
        )
        _fill_solid_path(api, gfx, sh_path, argb(alpha, 8, 12, 22))
        gp.GdipDeletePath(sh_path)

    # 2. Pure obsidian-black concave notch body (uniform luxury monochrome in both states)
    notch_path = _make_concave_notch_path(
        api, left_x=body_l, right_x=body_r, top_y=top_y, notch_h=notch_h, ear_r=ear_r, bot_r=16.5 * scale
    )
    notch_rect = RectF(body_l - ear_r, top_y, body_w + ear_r * 2.0, notch_h)
    try:
        _fill_gradient_path(api, gfx, notch_path, notch_rect, argb(248, 13, 16, 23), argb(252, 7, 9, 14), angle=90.0)
        rim_col = argb(42, 255, 255, 255) if is_paused else argb(64, 138, 188, 255)
        _stroke_gradient_path(
            api, gfx, notch_path, notch_rect, argb(0, 0, 0, 0), rim_col, max(0.9, 1.0 * scale), angle=90.0
        )
    finally:
        gp.GdipDeletePath(notch_path)

    # 3. Real Gothic OONE brand mark + minimalist controls + crisp typography
    has_logo, text_x = _draw_oone_brand_mark(
        api, gfx, body_l=body_l, top_y=top_y, notch_h=notch_h, scale=scale, is_paused=is_paused, pulse=pulse
    )
    primary_rect, abort_rect = _draw_notch_controls(
        api, gfx, body_l=body_l, body_r=body_r, top_y=top_y, notch_h=notch_h,
        scale=scale, is_paused=is_paused, hover_btn=hover_btn,
    )
    _draw_notch_typography(
        api, gfx, text_x=text_x, has_logo=has_logo, top_y=top_y, notch_h=notch_h,
        scale=scale, is_paused=is_paused, action_label=action_label, primary_rect=primary_rect,
    )
    return primary_rect, abort_rect
