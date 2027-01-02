"""Native CDP screenshot capture with region clipping, full-page bounds, and retention cleanup."""

from __future__ import annotations

import asyncio
import base64
from contextlib import suppress
from pathlib import Path
import struct
from typing import Any, Literal
from uuid import uuid4

from .core.clock import Clock, DEFAULT_CLOCK, ensure_utc
from .core.transport import RawCdpSession
from .errors import ActionTimeoutError, ErrorCode, InvalidArgsError, OoneBrowserError
from .session_manager import read_viewport_metrics

ImageFormat = Literal["png", "jpeg"]


def parse_clip_spec(raw: str | dict[str, Any] | list[Any] | tuple[Any, ...] | None) -> dict[str, float] | None:
    """Parse `x,y,width,height` string, `[x,y,w,h]` sequence, or dict into validated CDP clip params."""
    if raw is None:
        return None
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        if len(parts) != 4:
            raise InvalidArgsError(
                f"Invalid --clip format {raw!r}; expected 'x,y,width,height'."
            )
        try:
            x, y, width, height = (float(p) for p in parts)
        except ValueError as exc:
            raise InvalidArgsError(f"Non-numeric --clip value: {raw!r}") from exc
    elif isinstance(raw, (list, tuple)):
        if len(raw) != 4:
            raise InvalidArgsError(f"Clip/region array must have 4 numbers [x, y, width, height], got {len(raw)}.")
        try:
            x, y, width, height = (float(v) for v in raw)
        except (TypeError, ValueError) as exc:
            raise InvalidArgsError("Clip/region array requires 4 numeric values [x, y, width, height].") from exc
    elif isinstance(raw, dict):
        try:
            x = float(raw["x"])
            y = float(raw["y"])
            width = float(raw["width"])
            height = float(raw["height"])
        except (KeyError, TypeError, ValueError) as exc:
            raise InvalidArgsError("Clip dict requires numeric x, y, width, height.") from exc
    else:
        raise InvalidArgsError(f"Unsupported clip value: {type(raw).__name__}")

    if x < 0 or y < 0 or width <= 0 or height <= 0:
        raise InvalidArgsError(
            "Clip requires x >= 0, y >= 0, width > 0, and height > 0.",
            details={"x": x, "y": y, "width": width, "height": height},
        )
    return {"x": x, "y": y, "width": width, "height": height}


def inspect_image_dimensions(data: bytes, image_format: ImageFormat) -> tuple[int, int]:
    """Read `(width, height)` directly from PNG/JPEG headers with zero third-party image deps."""
    if image_format == "png" and len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", data[16:24])
        return int(w), int(h)
    if image_format == "jpeg" and len(data) >= 4 and data[:2] == b"\xff\xd8":
        idx = 2
        n = len(data)
        while idx + 4 <= n:
            if data[idx] != 0xFF:
                idx += 1
                continue
            while idx < n and data[idx] == 0xFF:
                idx += 1
            if idx >= n:
                break
            marker = data[idx]
            idx += 1
            if marker in {0xD8, 0xD9, 0x01} or (0xD0 <= marker <= 0xD7):
                continue
            if idx + 2 > n:
                break
            seg_len = struct.unpack(">H", data[idx : idx + 2])[0]
            if seg_len < 2 or idx + seg_len > n:
                break
            if marker in {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}:
                if seg_len >= 7:
                    h, w = struct.unpack(">HH", data[idx + 3 : idx + 7])
                    return int(w), int(h)
                break
            idx += seg_len
    return 0, 0


def _prune_screenshots_sync(
    screenshots_dir: Path,
    *,
    max_files: int = 50,
    max_total_bytes: int = 100 * 1024 * 1024,
) -> int:
    if not screenshots_dir.is_dir():
        return 0
    files: list[tuple[float, int, Path]] = []
    for entry in screenshots_dir.iterdir():
        if not entry.is_file():
            continue
        if not (entry.name.startswith("shot_") and entry.suffix.lower() in {".png", ".jpg", ".jpeg"}):
            continue
        with suppress(OSError):
            st = entry.stat()
            files.append((st.st_mtime, st.st_size, entry))
    files.sort(key=lambda item: (item[0], item[2].name))

    removed = 0
    while len(files) > max(1, int(max_files)):
        _mt, _sz, path = files.pop(0)
        with suppress(OSError):
            path.unlink()
            removed += 1

    total_bytes = sum(item[1] for item in files)
    while files and total_bytes > max(1024, int(max_total_bytes)):
        _mt, sz, path = files.pop(0)
        total_bytes -= sz
        with suppress(OSError):
            path.unlink()
            removed += 1
    return removed


def _write_bytes_sync(
    target_path: Path,
    raw_bytes: bytes,
    *,
    prune_dir: Path | None,
    max_files: int,
    max_total_bytes: int,
) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_suffix(target_path.suffix + ".tmp")
    tmp_path.write_bytes(raw_bytes)
    tmp_path.replace(target_path)
    if prune_dir is not None:
        _prune_screenshots_sync(
            prune_dir,
            max_files=max_files,
            max_total_bytes=max_total_bytes,
        )


async def _read_viewport_and_scroll(
    session: RawCdpSession,
    *,
    need_scroll: bool,
    timeout: float = 4.0,
) -> tuple[Any, float, float]:
    """Read viewport metrics (and optional scroll offsets) in one Page.getLayoutMetrics round-trip."""
    from .models import ViewportMetrics

    if not need_scroll:
        return await read_viewport_metrics(session, timeout=timeout), 0.0, 0.0
    if not session.is_connected or not session.sid:
        return ViewportMetrics(), 0.0, 0.0
    try:
        res = await session.send("Page.getLayoutMetrics", session_id=session.sid, timeout=timeout)
    except (OoneBrowserError, OSError, TimeoutError):
        return ViewportMetrics(), 0.0, 0.0
    from .page_meta import _DPR_JS, infer_dpr_from_layout_metrics

    layout = res.get("cssLayoutViewport") or res.get("layoutViewport") or {}
    content = res.get("cssContentSize") or res.get("contentSize") or {}
    visual = res.get("cssVisualViewport") or res.get("visualViewport") or {}
    sx = float(layout.get("pageX") if layout.get("pageX") is not None else visual.get("pageX") or 0.0)
    sy = float(layout.get("pageY") if layout.get("pageY") is not None else visual.get("pageY") or 0.0)
    dpr = infer_dpr_from_layout_metrics(res)
    with suppress(Exception):
        import json as _json

        raw_dpr = await session.evaluate_isolated(_DPR_JS, await_promise=False, timeout=min(2.0, timeout))
        if isinstance(raw_dpr, str) and raw_dpr.startswith("{"):
            parsed_dpr = _json.loads(raw_dpr)
            if isinstance(parsed_dpr, dict) and float(parsed_dpr.get("dpr") or 0.0) > 0:
                dpr = float(parsed_dpr["dpr"])
        elif isinstance(raw_dpr, (int, float)) and float(raw_dpr) > 0:
            dpr = float(raw_dpr)
    viewport = ViewportMetrics(
        width=float(layout.get("clientWidth") or 0.0),
        height=float(layout.get("clientHeight") or 0.0),
        device_scale_factor=dpr if dpr > 0 else 1.0,
        content_width=float(content.get("width") or layout.get("clientWidth") or 0.0),
        content_height=float(content.get("height") or layout.get("clientHeight") or 0.0),
    )
    return viewport, max(0.0, sx), max(0.0, sy)


def _build_capture_params(
    *,
    image_format: ImageFormat,
    quality: int | None,
    parsed_clip: dict[str, float] | None,
    scroll_x: float,
    scroll_y: float,
    full_page: bool,
    viewport: Any,
    scale: float,
    max_full_page_height: float,
) -> tuple[dict[str, Any], dict[str, float] | None]:
    params: dict[str, Any] = {"format": image_format, "fromSurface": True}
    if image_format == "jpeg":
        params["quality"] = int(quality if quality is not None else 85)

    raw_dpr = float(getattr(viewport, "device_scale_factor", 1.0) or 1.0)
    dpr = raw_dpr if raw_dpr > 0.0 else 1.0
    # Chromium CDP multiplies `clip.scale` by devicePixelRatio, so divide requested CSS scale by DPR.
    cdp_scale = float(scale) / dpr

    effective_clip: dict[str, float] | None = None
    if parsed_clip is not None:
        effective_clip = {
            "x": round(parsed_clip["x"] + scroll_x, 2),
            "y": round(parsed_clip["y"] + scroll_y, 2),
            "width": parsed_clip["width"],
            "height": parsed_clip["height"],
            "scale": float(scale),
        }
        params["clip"] = {**effective_clip, "scale": cdp_scale}
    elif full_page:
        content_w = max(1.0, viewport.content_width or viewport.width or 1280.0)
        content_h = min(float(max_full_page_height), max(1.0, viewport.content_height or viewport.height or 860.0))
        effective_clip = {"x": 0.0, "y": 0.0, "width": content_w, "height": content_h, "scale": float(scale)}
        params["clip"] = {**effective_clip, "scale": cdp_scale}
        params["captureBeyondViewport"] = True
    elif float(viewport.width or 0.0) > 0.0 and float(viewport.height or 0.0) > 0.0:
        # Render viewport at CSS 1:1 pixels (scale=1.0 default) even on 1.5x/2x HiDPI screens so image coords == click/hover CSS coords.
        params["clip"] = {
            "x": round(scroll_x, 2),
            "y": round(scroll_y, 2),
            "width": float(viewport.width),
            "height": float(viewport.height),
            "scale": cdp_scale,
        }
    return params, effective_clip


async def _send_capture_with_retry(
    session: RawCdpSession,
    params: dict[str, Any],
    *,
    timeout: float,
) -> dict[str, Any]:
    probe_timeout = min(4.0, float(timeout)) if float(timeout) > 5.0 else float(timeout)
    try:
        try:
            return await session.send("Page.captureScreenshot", params, session_id=session.sid, timeout=probe_timeout)
        except ActionTimeoutError:
            if float(timeout) <= probe_timeout:
                raise
            with suppress(Exception):
                await session.activate_tab()
            await asyncio.sleep(0.15)
            retry_timeout = max(2.0, min(4.0, float(timeout) - probe_timeout))
            return await session.send("Page.captureScreenshot", params, session_id=session.sid, timeout=retry_timeout)
    except ActionTimeoutError as exc:
        raise ActionTimeoutError(
            "Page.captureScreenshot timed out (browser window may be minimized or occluded; "
            "run `oone-browser show` to wake the compositor or use `oone-browser read` for text).",
            details={**exc.details, "hint": "window_occluded_or_inactive"},
        ) from exc
    except OoneBrowserError as exc:
        raise OoneBrowserError(
            ErrorCode.SCREENSHOT_FAILED,
            f"Page.captureScreenshot failed: {exc.message}",
            details=exc.details,
            recoverable=True,
        ) from exc


async def capture_screenshot(
    session: RawCdpSession,
    screenshots_dir: Path,
    *,
    clip: str | dict[str, Any] | None = None,
    document_coords: bool = False,
    full_page: bool = False,
    image_format: ImageFormat = "png",
    quality: int | None = None,
    scale: float = 1.0,
    out_path: Path | str | None = None,
    timeout: float = 12.0,
    max_full_page_height: float = 16384.0,
    retention_max_files: int = 50,
    retention_max_bytes: int = 100 * 1024 * 1024,
    clock: Clock | None = None,
) -> dict[str, Any]:
    """Capture a viewport, clipped, or full-page screenshot via native CDP fromSurface rendering."""
    if image_format not in {"png", "jpeg"}:
        raise InvalidArgsError(f"Unsupported screenshot format: {image_format!r}")
    if scale <= 0 or scale > 4.0:
        raise InvalidArgsError(f"Screenshot scale must be in (0, 4.0], got {scale}")
    if quality is not None and not (1 <= int(quality) <= 100):
        raise InvalidArgsError(f"JPEG quality must be between 1 and 100, got {quality}")

    parsed_clip = parse_clip_spec(clip)
    if parsed_clip is not None and full_page:
        raise InvalidArgsError("Cannot combine --clip and --full-page in the same screenshot.")

    clk = clock or DEFAULT_CLOCK
    viewport, scroll_x, scroll_y = await _read_viewport_and_scroll(
        session,
        need_scroll=(not full_page and not document_coords),
        timeout=min(4.0, timeout),
    )
    params, effective_clip = _build_capture_params(
        image_format=image_format,
        quality=quality,
        parsed_clip=parsed_clip,
        scroll_x=scroll_x,
        scroll_y=scroll_y,
        full_page=full_page,
        viewport=viewport,
        scale=scale,
        max_full_page_height=max_full_page_height,
    )
    reply = await _send_capture_with_retry(session, params, timeout=timeout)

    b64_data = reply.get("data")
    if not isinstance(b64_data, str) or not b64_data:
        raise OoneBrowserError(
            ErrorCode.SCREENSHOT_FAILED, "Page.captureScreenshot returned empty image data.", recoverable=True
        )
    try:
        raw_bytes = base64.b64decode(b64_data)
    except (ValueError, TypeError) as exc:
        raise OoneBrowserError(
            ErrorCode.SCREENSHOT_FAILED, f"Failed to decode screenshot base64 payload: {exc}", recoverable=True
        ) from exc

    now_utc = ensure_utc(clk.now())
    ext = "jpg" if image_format == "jpeg" else "png"
    if out_path is not None:
        dest = Path(out_path).expanduser().resolve()
        prune_dir = None
    else:
        dest = Path(screenshots_dir).resolve() / f"shot_{now_utc.strftime('%Y%m%dT%H%M%SZ')}_{uuid4().hex[:8]}.{ext}"
        prune_dir = Path(screenshots_dir).resolve()

    await asyncio.to_thread(
        _write_bytes_sync, dest, raw_bytes, prune_dir=prune_dir, max_files=retention_max_files, max_total_bytes=retention_max_bytes
    )

    img_w, img_h = inspect_image_dimensions(raw_bytes, image_format)
    if parsed_clip is not None:
        css_w, css_h = float(parsed_clip["width"]), float(parsed_clip["height"])
    elif full_page and effective_clip is not None:
        css_w, css_h = float(effective_clip["width"]), float(effective_clip["height"])
    else:
        css_w, css_h = float(viewport.width or 0.0), float(viewport.height or 0.0)
    coord_scale = round(img_w / css_w, 3) if (img_w > 0 and css_w > 0.0) else round(float(scale), 3)
    coord_space = "css_1to1" if abs(coord_scale - 1.0) <= 0.03 else "scaled_pixels"
    return {
        "path": str(dest),
        "format": image_format,
        "bytes": len(raw_bytes),
        "image_width": img_w,
        "image_height": img_h,
        "css_width": round(css_w, 1),
        "css_height": round(css_h, 1),
        "coord_scale": coord_scale,
        "coord_space": coord_space,
        "viewport": viewport.model_dump(),
        "clip": effective_clip,
        "full_page": bool(full_page),
        "captured_at_utc": now_utc.isoformat(),
    }
