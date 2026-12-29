"""Pure-stdlib PNG codec and deterministic 7-segment / blocky geometric digit decoder (0 third-party deps).

Layer 1 of OONE Browser's local zero-vision-token decoding pipeline:
- Decodes 8-bit PNGs returned by Chromium CDP `Page.captureScreenshot(format='png')` using only `zlib` + `struct`.
- Applies auto-polarity foreground binarization with inner dark-badge detection (handles white-on-navy SVG/Canvas
  pills as well as dark-on-light PUA WebFont spans).
- Segments connected components and classifies crisp geometric / 7-segment / monospace digits (`0-9` plus `,.-`)
  using enclosed-hole topology + 7-segment zone densities + center-stem probe with strict anti-false-positive gates.
- Declines cleanly (`confidence < 0.85`) on non-blocky text, mixed letters, or Chinese glyphs so Layer 2 OS OCR takes over.
"""

from __future__ import annotations

from collections import deque
import struct
import zlib
from typing import Any

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

# Canonical 7-segment patterns: (A=top, B=top-right, C=bot-right, D=bot, E=bot-left, F=top-left, G=mid)
_ZERO_HOLE_TEMPLATES: dict[str, tuple[float, float, float, float, float, float, float]] = {
    "2": (1.0, 1.0, 0.0, 1.0, 1.0, 0.0, 1.0),
    "3": (1.0, 1.0, 1.0, 1.0, 0.0, 0.0, 1.0),
    "4": (0.0, 1.0, 1.0, 0.0, 0.0, 1.0, 1.0),
    "5": (1.0, 0.0, 1.0, 1.0, 0.0, 1.0, 1.0),
    "7": (1.0, 1.0, 1.0, 0.0, 0.0, 0.0, 0.0),
}


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def _unfilter_scanline(ftype: int, raw: memoryview, prev: bytearray, bpp: int, stride: int) -> bytearray:
    out = bytearray(stride)
    if ftype == 0:
        out[:] = raw
    elif ftype == 1:
        for i in range(stride):
            left = out[i - bpp] if i >= bpp else 0
            out[i] = (raw[i] + left) & 0xFF
    elif ftype == 2:
        for i in range(stride):
            out[i] = (raw[i] + prev[i]) & 0xFF
    elif ftype == 3:
        for i in range(stride):
            left = out[i - bpp] if i >= bpp else 0
            out[i] = (raw[i] + ((left + prev[i]) >> 1)) & 0xFF
    elif ftype == 4:
        for i in range(stride):
            a = out[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            out[i] = (raw[i] + _paeth(a, b, c)) & 0xFF
    else:
        raise ValueError(f"Unsupported PNG filter type: {ftype}")
    return out


def _scanline_to_gray_row(
    recon: bytearray, gray: bytearray, g_off: int, width: int, color_type: int
) -> None:
    if color_type == 0:
        gray[g_off : g_off + width] = recon
    elif color_type == 2:
        for x in range(width):
            p = x * 3
            gray[g_off + x] = (77 * recon[p] + 150 * recon[p + 1] + 29 * recon[p + 2]) >> 8
    elif color_type == 4:
        for x in range(width):
            lum, a = recon[x * 2], recon[x * 2 + 1]
            gray[g_off + x] = (lum * a + 255 * (255 - a)) // 255
    else:
        for x in range(width):
            p = x * 4
            lum = (77 * recon[p] + 150 * recon[p + 1] + 29 * recon[p + 2]) >> 8
            a = recon[p + 3]
            gray[g_off + x] = (lum * a + 255 * (255 - a)) // 255


def decode_png_to_gray(png_bytes: bytes) -> tuple[int, int, bytearray]:
    """Decode an 8-bit non-interlaced PNG into `(width, height, gray_pixels)` using pure Python stdlib."""
    if len(png_bytes) < 33 or png_bytes[:8] != PNG_MAGIC:
        raise ValueError("Not a valid PNG stream.")
    pos, n = 8, len(png_bytes)
    width = height = bit_depth = color_type = interlace = 0
    idat_parts: list[bytes] = []
    while pos + 8 <= n:
        length, ctype = struct.unpack(">I4s", png_bytes[pos : pos + 8])
        pos += 8
        chunk = png_bytes[pos : pos + length]
        pos += length + 4
        if ctype == b"IHDR" and len(chunk) >= 13:
            width, height, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(">IIBBBBB", chunk[:13])
        elif ctype == b"IDAT":
            idat_parts.append(chunk)
        elif ctype == b"IEND":
            break
    bpp = {0: 1, 2: 3, 4: 2, 6: 4}.get(color_type, 0)
    if width <= 0 or height <= 0 or bit_depth != 8 or interlace != 0 or bpp == 0:
        raise ValueError(f"Unsupported PNG ({width}x{height}, depth={bit_depth}, type={color_type}, interlace={interlace}).")
    stride = width * bpp
    raw_data = memoryview(zlib.decompress(b"".join(idat_parts)))
    if len(raw_data) < height * (stride + 1):
        raise ValueError("Truncated PNG IDAT payload.")

    gray = bytearray(width * height)
    prev = bytearray(stride)
    for y in range(height):
        row_off = y * (stride + 1)
        recon = _unfilter_scanline(raw_data[row_off], raw_data[row_off + 1 : row_off + 1 + stride], prev, bpp, stride)
        prev = recon
        _scanline_to_gray_row(recon, gray, y * width, width, color_type)
    return width, height, gray


def encode_gray_to_png(width: int, height: int, gray: bytes | bytearray) -> bytes:
    """Encode an 8-bit grayscale buffer to a valid PNG byte string using pure stdlib."""
    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    rows = bytearray()
    for y in range(height):
        rows.append(0)
        rows.extend(gray[y * width : (y + 1) * width])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return PNG_MAGIC + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(bytes(rows), 6)) + _chunk(b"IEND", b"")


def _border_bg_lum(w: int, h: int, gray: bytearray) -> int:
    samples: list[int] = []
    step_x = max(1, w // 40)
    step_y = max(1, h // 40)
    for x in range(0, w, step_x):
        samples.append(gray[x])
        samples.append(gray[(h - 1) * w + x])
    for y in range(0, h, step_y):
        samples.append(gray[y * w])
        samples.append(gray[y * w + (w - 1)])
    samples.sort()
    return samples[len(samples) // 2] if samples else 255


def _binarize_auto(w: int, h: int, gray: bytearray) -> tuple[bytearray, int]:
    bg = _border_bg_lum(w, h, gray)
    diffs = [abs(px - bg) for px in gray]
    max_diff = max(diffs) if diffs else 0
    if max_diff < 40:
        return bytearray(w * h), bg
    thr = max(36, int(max_diff * 0.42))
    mask = bytearray(1 if d >= thr else 0 for d in diffs)
    return mask, bg


def _connected_components(w: int, h: int, mask: bytearray) -> list[tuple[int, int, int, int, int]]:
    visited = bytearray(w * h)
    comps: list[tuple[int, int, int, int, int]] = []
    for y in range(h):
        row = y * w
        for x in range(w):
            idx = row + x
            if not mask[idx] or visited[idx]:
                continue
            visited[idx] = 1
            q: deque[tuple[int, int]] = deque([(x, y)])
            x0 = x1 = x
            y0 = y1 = y
            area = 0
            while q:
                cx, cy = q.popleft()
                area += 1
                if cx < x0:
                    x0 = cx
                if cx > x1:
                    x1 = cx
                if cy < y0:
                    y0 = cy
                if cy > y1:
                    y1 = cy
                for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
                    if 0 <= nx < w and 0 <= ny < h:
                        nidx = ny * w + nx
                        if mask[nidx] and not visited[nidx]:
                            visited[nidx] = 1
                            q.append((nx, ny))
            comps.append((x0, y0, x1, y1, area))
    return comps


def _crop_gray(w: int, gray: bytearray, x0: int, y0: int, x1: int, y1: int) -> tuple[int, int, bytearray]:
    nw, nh = x1 - x0 + 1, y1 - y0 + 1
    out = bytearray(nw * nh)
    for y in range(nh):
        src = (y0 + y) * w + x0
        out[y * nw : (y + 1) * nw] = gray[src : src + nw]
    return nw, nh, out


def _maybe_zoom_inner_badge(
    w: int, h: int, gray: bytearray, mask: bytearray, comps: list[tuple[int, int, int, int, int]]
) -> tuple[int, int, bytearray, bytearray, list[tuple[int, int, int, int, int]]]:
    """If a loose clip frames a solid dark/contrasting pill box (like SVG/Canvas cards), zoom into its interior."""
    for x0, y0, x1, y1, area in comps:
        bw, bh = x1 - x0 + 1, y1 - y0 + 1
        if bw >= w * 0.38 and bh >= h * 0.30 and (area / max(1, bw * bh)) >= 0.52:
            inset = max(3, min(bw, bh) // 16)
            ix0, iy0, ix1, iy1 = x0 + inset, y0 + inset, x1 - inset, y1 - inset
            if ix1 - ix0 >= 16 and iy1 - iy0 >= 12:
                nw, nh, sub_gray = _crop_gray(w, gray, ix0, iy0, ix1, iy1)
                sub_mask, _ = _binarize_auto(nw, nh, sub_gray)
                sub_comps = _connected_components(nw, nh, sub_mask)
                if sub_comps:
                    return nw, nh, sub_gray, sub_mask, sub_comps
    return w, h, gray, mask, comps


def _zone_density(
    w: int, mask: bytearray, x0: int, y0: int, gw: int, gh: int, fx0: float, fy0: float, fx1: float, fy1: float
) -> float:
    ax0 = x0 + int(gw * fx0)
    ax1 = max(ax0 + 1, x0 + int(gw * fx1))
    ay0 = y0 + int(gh * fy0)
    ay1 = max(ay0 + 1, y0 + int(gh * fy1))
    ax1 = min(ax1, x0 + gw)
    ay1 = min(ay1, y0 + gh)
    hits = 0
    total = max(1, (ax1 - ax0) * (ay1 - ay0))
    for y in range(ay0, ay1):
        row = y * w
        for x in range(ax0, ax1):
            hits += mask[row + x]
    return hits / total


def _find_enclosed_holes(
    w: int, mask: bytearray, x0: int, y0: int, gw: int, gh: int
) -> list[tuple[float, float, int]]:
    """Return `(cy_norm, h_norm, area)` for each true enclosed background hole inside the glyph bbox."""
    pw, ph = gw + 2, gh + 2
    ext = bytearray(pw * ph)
    q: deque[tuple[int, int]] = deque([(0, 0)])
    ext[0] = 1
    while q:
        cx, cy = q.popleft()
        for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
            if 0 <= nx < pw and 0 <= ny < ph:
                pidx = ny * pw + nx
                if ext[pidx]:
                    continue
                is_fg = False
                if 1 <= nx <= gw and 1 <= ny <= gh:
                    is_fg = bool(mask[(y0 + ny - 1) * w + (x0 + nx - 1)])
                if not is_fg:
                    ext[pidx] = 1
                    q.append((nx, ny))

    holes: list[tuple[float, float, int]] = []
    min_area = max(4, int(gw * gh * 0.015))
    for py in range(1, gh + 1):
        for px in range(1, gw + 1):
            pidx = py * pw + px
            if ext[pidx] or mask[(y0 + py - 1) * w + (x0 + px - 1)]:
                continue
            ext[pidx] = 1
            hq: deque[tuple[int, int]] = deque([(px, py)])
            hy0 = hy1 = py
            h_area = 0
            while hq:
                hx, hy = hq.popleft()
                h_area += 1
                hy0 = min(hy0, hy)
                hy1 = max(hy1, hy)
                for nx, ny in ((hx - 1, hy), (hx + 1, hy), (hx, hy - 1), (hx, hy + 1)):
                    if 1 <= nx <= gw and 1 <= ny <= gh:
                        nidx = ny * pw + nx
                        if not ext[nidx] and not mask[(y0 + ny - 1) * w + (x0 + nx - 1)]:
                            ext[nidx] = 1
                            hq.append((nx, ny))
            if h_area >= min_area:
                cy_norm = ((hy0 + hy1) * 0.5 - 1.0) / max(1.0, float(gh))
                h_norm = (hy1 - hy0 + 1.0) / max(1.0, float(gh))
                holes.append((cy_norm, h_norm, h_area))
    return holes


def _score_zero_hole_digit(
    segs: tuple[float, float, float, float, float, float, float],
    m_vert: float,
    f_mid: float,
    c_outer: float,
    br_corner: float,
    aspect: float,
) -> tuple[str, float]:
    a, b, c, d, e, f, g = segs
    # Detect narrow bar `1` or center-stem serifed `1` (e.g. blocky SVG/PUA `1` with top-left hook & bottom base).
    if aspect < 0.36 and (b > 0.40 or c > 0.40 or m_vert > 0.45):
        return "1", 0.94
    if m_vert >= 0.62 and f_mid < 0.22 and e < 0.18 and b < 0.25 and c_outer < 0.25:
        return "1", 0.96
    # Detect slanted `7` (solid top bar A, open upper-left F, completely empty lower-right corner & right lower stem).
    if a >= 0.48 and f < 0.22 and c_outer < 0.15 and br_corner < 0.15 and (b > 0.25 or m_vert > 0.25):
        return "7", 0.96
    # Detect straight 7-segment `7` (strong top bar A, empty bottom/left/mid, ink along right side).
    if a >= 0.45 and d < 0.16 and e < 0.20 and f < 0.24 and g < 0.35 and (b > 0.30 or m_vert > 0.30):
        return "7", 0.93

    # Continuous 7-segment match against {2, 3, 4, 5, 7}.
    norm_s = [min(1.0, s / 0.45) for s in segs]
    scored: list[tuple[float, str]] = []
    for digit, tmpl in _ZERO_HOLE_TEMPLATES.items():
        err = sum(abs(ns - t) for ns, t in zip(norm_s, tmpl)) / 7.0
        scored.append((max(0.0, 1.0 - err), digit))
    scored.sort(reverse=True)
    best_score, best_digit = scored[0]
    second_score = scored[1][0]
    if best_score >= 0.78 and (best_score - second_score) >= 0.14:
        return best_digit, round(min(0.98, best_score), 3)
    return "", round(best_score * 0.6, 3)


def _classify_glyph(
    w: int, mask: bytearray, comp: tuple[int, int, int, int, int]
) -> tuple[str, float]:
    x0, y0, x1, y1, area = comp
    gw, gh = x1 - x0 + 1, y1 - y0 + 1
    if gh < 10 or gw < 2:
        return "", 0.0
    aspect = gw / float(gh)
    if aspect > 0.92 or aspect < 0.08:
        return "", 0.0
    fill = area / float(gw * gh)
    if fill < 0.12 or (fill > 0.88 and aspect >= 0.32):
        return "", 0.0

    # Strict interior horizontal probes (exclude left/right vertical stroke bands so open-top `4` has A=0).
    a = _zone_density(w, mask, x0, y0, gw, gh, 0.30, 0.00, 0.66, 0.18)
    g_hi = _zone_density(w, mask, x0, y0, gw, gh, 0.28, 0.40, 0.72, 0.56)
    g_lo = _zone_density(w, mask, x0, y0, gw, gh, 0.28, 0.52, 0.72, 0.68)
    g = max(g_hi, g_lo)
    d = _zone_density(w, mask, x0, y0, gw, gh, 0.30, 0.82, 0.66, 1.00)
    # Vertical stroke probes strictly between top/mid and mid/bottom bars (avoid horizontal bar bleed).
    f = _zone_density(w, mask, x0, y0, gw, gh, 0.00, 0.20, 0.28, 0.44)
    f_mid = _zone_density(w, mask, x0, y0, gw, gh, 0.00, 0.30, 0.26, 0.50)
    b_outer = _zone_density(w, mask, x0, y0, gw, gh, 0.74, 0.20, 1.00, 0.44)
    b = max(b_outer, _zone_density(w, mask, x0, y0, gw, gh, 0.58, 0.20, 0.86, 0.44))
    e = _zone_density(w, mask, x0, y0, gw, gh, 0.00, 0.68, 0.28, 0.86)
    c_outer = _zone_density(w, mask, x0, y0, gw, gh, 0.74, 0.68, 1.00, 0.86)
    c = max(c_outer, _zone_density(w, mask, x0, y0, gw, gh, 0.58, 0.68, 0.86, 0.86))
    br_corner = _zone_density(w, mask, x0, y0, gw, gh, 0.68, 0.72, 1.00, 1.00)
    m_vert = _zone_density(w, mask, x0, y0, gw, gh, 0.36, 0.14, 0.64, 0.86)
    holes = _find_enclosed_holes(w, mask, x0, y0, gw, gh)

    if len(holes) == 2:
        ys = sorted(h[0] for h in holes)
        if ys[0] < 0.50 and ys[1] > 0.50 and a > 0.35 and d > 0.35 and g > 0.35:
            return "8", 0.97
        return "", 0.35
    if len(holes) == 1:
        hy, hh, _ = holes[0]
        if hh >= 0.46 and 0.32 <= hy <= 0.68 and g < 0.22 and a > 0.35 and d > 0.35:
            return "0", 0.96
        if hy >= 0.52 and b_outer < 0.24 and e > 0.30 and c > 0.30:
            return "6", 0.96
        if hy <= 0.48 and e < 0.24 and f > 0.30 and b > 0.30 and d > 0.25:
            return "9", 0.95
        if d < 0.18 and e < 0.20 and c > 0.30 and g > 0.30:
            return "4", 0.93
        return "", 0.40
    if len(holes) > 2:
        return "", 0.20
    if m_vert >= 0.62 and f_mid < 0.22 and e < 0.18 and b_outer < 0.25 and c_outer < 0.25:
        return "1", 0.96
    return _score_zero_hole_digit((a, b, c, d, e, f, g), m_vert, f_mid, c_outer, br_corner, aspect)


def _group_lines(comps: list[tuple[int, int, int, int, int]]) -> list[list[tuple[int, int, int, int, int]]]:
    lines: list[list[tuple[int, int, int, int, int]]] = []
    for comp in sorted(comps, key=lambda c: (c[1] + c[3]) * 0.5):
        cy = (comp[1] + comp[3]) * 0.5
        ch = comp[3] - comp[1] + 1
        placed = False
        for line in lines:
            lcy = sum((c[1] + c[3]) * 0.5 for c in line) / len(line)
            lh = max(c[3] - c[1] + 1 for c in line)
            if abs(cy - lcy) <= 0.55 * max(ch, lh):
                line.append(comp)
                placed = True
                break
        if not placed:
            lines.append([comp])
    for line in lines:
        line.sort(key=lambda c: c[0])
    return lines


def _decode_line_components(
    w: int, mask: bytearray, line: list[tuple[int, int, int, int, int]]
) -> tuple[str, str, float, int]:
    heights = sorted(c[3] - c[1] + 1 for c in line if (c[3] - c[1] + 1) >= 12)
    if not heights:
        return "", "", 0.0, 0
    # Anchor to the prominent tall-glyph tier so smaller adjacent card labels do not pollute a wide clip.
    ref_h = heights[-1]
    tall_comps = [c for c in line if (c[3] - c[1] + 1) >= ref_h * 0.72]
    if not tall_comps:
        return "", "", 0.0, 0
    y_bot = max(c[3] for c in tall_comps)
    x_first, x_last = tall_comps[0][0], tall_comps[-1][2]

    out_chars: list[str] = []
    digits_only: list[str] = []
    scores: list[float] = []
    unknowns = 0
    for comp in line:
        x0, y0, x1, y1, _area = comp
        if x1 < x_first or x0 > x_last:
            continue
        bw, bh = x1 - x0 + 1, y1 - y0 + 1
        if bh >= ref_h * 0.72:
            ch, conf = _classify_glyph(w, mask, comp)
            if ch:
                out_chars.append(ch)
                digits_only.append(ch)
                scores.append(conf)
            else:
                unknowns += 1
        elif digits_only and bh < ref_h * 0.52 and bw < ref_h * 0.65:
            if y1 >= y_bot - max(3, int(ref_h * 0.22)):
                out_chars.append("," if bh > bw * 1.15 else ".")
            elif abs(((y0 + y1) * 0.5) - (y_bot - ref_h * 0.5)) <= ref_h * 0.22 and bw > bh * 1.4:
                out_chars.append("-")
    if not digits_only or unknowns > 0:
        return "", "", 0.0, unknowns
    avg_conf = round(sum(scores) / len(scores), 3)
    return "".join(out_chars), "".join(digits_only), avg_conf, 0


def decode_blocky_digits_from_png(png_bytes: bytes) -> dict[str, Any]:
    """Decode crisp 7-segment / blocky geometric digits from PNG bytes with 0 external dependencies."""
    try:
        w, h, gray = decode_png_to_gray(png_bytes)
    except (ValueError, zlib.error, struct.error) as exc:
        return {"decoded": False, "decoded_text": None, "digits": None, "confidence": 0.0, "engine": "stdlib_blocky_digits", "reason": str(exc)}

    mask, bg_lum = _binarize_auto(w, h, gray)
    comps = _connected_components(w, h, mask)
    w, h, gray, mask, comps = _maybe_zoom_inner_badge(w, h, gray, mask, comps)

    filtered = [
        c for c in comps
        if (c[3] - c[1] + 1) >= 7 and c[4] >= 8 and not ((c[2] - c[0] + 1) > w * 0.85 and w > h * 1.3)
    ]
    if not filtered:
        return {"decoded": False, "decoded_text": None, "digits": None, "confidence": 0.0, "engine": "stdlib_blocky_digits", "bg_lum": bg_lum}

    best: tuple[float, int, str, str] = (0.0, 0, "", "")
    for line in _group_lines(filtered):
        raw_text, digits_text, conf, unknowns = _decode_line_components(w, mask, line)
        if unknowns == 0 and conf >= 0.85 and len(digits_text) >= 1:
            cand = (conf, len(digits_text), raw_text, digits_text)
            if (cand[1], cand[0]) > (best[1], best[0]):
                best = cand

    if best[0] >= 0.85 and best[3]:
        return {
            "decoded": True,
            "decoded_text": best[2],
            "digits": best[3],
            "confidence": best[0],
            "engine": "stdlib_blocky_digits",
            "needs_vision": False,
        }
    return {
        "decoded": False,
        "decoded_text": None,
        "digits": None,
        "confidence": round(best[0], 3),
        "engine": "stdlib_blocky_digits",
        "needs_vision": True,
    }
