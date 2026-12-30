"""Phase 3 offline tests: zero-vision-token local encrypted-number & PUA decoder."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import pytest

from oone_browser.cli import execute_cli_args
from oone_browser.compact_output import format_compact_response
from oone_browser.local_decode import (
    _interpret_ocr_output,
    decode_image_bytes_sync,
    decode_pua_spans_on_session,
)
from oone_browser.local_decode_digits import decode_blocky_digits_from_png, encode_gray_to_png

# 7-segment bitmask: (A, B, C, D, E, F, G)
_SEG7 = {
    "0": (1, 1, 1, 1, 1, 1, 0),
    "1": (0, 1, 1, 0, 0, 0, 0),
    "2": (1, 1, 0, 1, 1, 0, 1),
    "3": (1, 1, 1, 1, 0, 0, 1),
    "4": (0, 1, 1, 0, 0, 1, 1),
    "5": (1, 0, 1, 1, 0, 1, 1),
    "6": (1, 0, 1, 1, 1, 1, 1),
    "7": (1, 1, 1, 0, 0, 0, 0),
    "8": (1, 1, 1, 1, 1, 1, 1),
    "9": (1, 1, 1, 1, 0, 1, 1),
}


def _fill_rect(buf: bytearray, w: int, x0: int, y0: int, x1: int, y1: int, val: int) -> None:
    for y in range(y0, y1):
        row = y * w
        for x in range(x0, x1):
            buf[row + x] = val


def _render_blocky_png(
    text: str, *, dark_bg: bool = False, outer_light_frame: bool = False, serif_one: bool = False
) -> bytes:
    """Synthesize a crisp 7-segment / blocky digit PNG using pure stdlib (cross-platform CI fixture)."""
    gw, gh, t, gap = 24, 42, 5, 10
    pad_x, pad_y = 18, 16
    card_w = pad_x * 2 + len(text) * (gw + gap)
    card_h = pad_y * 2 + gh
    frame = 22 if outer_light_frame else 0
    w, h = card_w + frame * 2, card_h + frame * 2
    bg = 248 if outer_light_frame else (18 if dark_bg else 248)
    fg = 250 if dark_bg else 16
    gray = bytearray([bg] * (w * h))
    if outer_light_frame:
        _fill_rect(gray, w, frame, frame, w - frame, h - frame, 18 if dark_bg else 248)

    ox = frame + pad_x
    oy = frame + pad_y
    for ch in text:
        if ch == ",":
            _fill_rect(gray, w, ox + 6, oy + gh - 10, ox + 11, oy + gh + 2, fg)
            ox += 18
            continue
        if ch == "1" and serif_one:
            # Serifed blocky `1`: center vertical stem + top-left hook + bottom base bar.
            _fill_rect(gray, w, ox + 10, oy, ox + 15, oy + gh, fg)
            _fill_rect(gray, w, ox + 3, oy + 4, ox + 11, oy + 9, fg)
            _fill_rect(gray, w, ox + 2, oy + gh - t, ox + gw - 2, oy + gh, fg)
            ox += gw + gap
            continue
        segs = _SEG7.get(ch)
        if segs:
            a, b, c, d, e, f, g = segs
            mid_y = oy + gh // 2 - t // 2
            if a:
                _fill_rect(gray, w, ox, oy, ox + gw, oy + t, fg)
            if d:
                _fill_rect(gray, w, ox, oy + gh - t, ox + gw, oy + gh, fg)
            if g:
                _fill_rect(gray, w, ox, mid_y, ox + gw, mid_y + t, fg)
            if f:
                _fill_rect(gray, w, ox, oy, ox + t, mid_y + t, fg)
            if e:
                _fill_rect(gray, w, ox, mid_y, ox + t, oy + gh, fg)
            if b:
                _fill_rect(gray, w, ox + gw - t, oy, ox + gw, mid_y + t, fg)
            if c:
                _fill_rect(gray, w, ox + gw - t, mid_y, ox + gw, oy + gh, fg)
        ox += gw + gap
    return encode_gray_to_png(w, h, gray)


def test_stdlib_blocky_decoder_reads_all_ten_digits_and_comma() -> None:
    png = _render_blocky_png("0123456789")
    res = decode_blocky_digits_from_png(png)
    assert res["decoded"] is True
    assert res["digits"] == "0123456789"
    assert res["confidence"] >= 0.90
    assert res["needs_vision"] is False

    png_comma = _render_blocky_png("842,251", serif_one=True)
    res_c = decode_blocky_digits_from_png(png_comma)
    assert res_c["decoded"] is True
    assert res_c["decoded_text"] == "842,251"
    assert res_c["digits"] == "842251"


def test_stdlib_blocky_decoder_handles_dark_badge_inside_light_card() -> None:
    png = _render_blocky_png("3166", dark_bg=True, outer_light_frame=True, serif_one=True)
    res = decode_blocky_digits_from_png(png)
    assert res["decoded"] is True
    assert res["digits"] == "3166"
    assert res["confidence"] >= 0.90


def test_honest_needs_vision_fallback_on_blank_or_garbled_ocr() -> None:
    blank_png = encode_gray_to_png(80, 40, bytearray([240] * (80 * 40)))
    res = decode_image_bytes_sync(blank_png, digits_only=True)
    assert res["decoded"] is False
    assert res["decoded_text"] is None
    assert res["needs_vision"] is True

    # Garbled zh-Hans WinRT output on blocky glyphs must be rejected instead of hallucinating partial digits.
    garbled = _interpret_ocr_output({"lines": ["彐 1 E 6"], "text": "彐 1 E 6"}, digits_only=True, engine_name="windows_winrt_ocr")
    assert garbled["decoded"] is False
    assert garbled["needs_vision"] is True

    # Clean numeric OCR with CJK dash normalization (`583 一 632`) must pass cleanly.
    clean = _interpret_ocr_output(
        {"lines": ["CANVAS METRIC", "583 一 632"], "text": "CANVAS METRIC\n583 一 632"},
        digits_only=True,
        engine_name="windows_winrt_ocr",
    )
    assert clean["decoded"] is True
    assert clean["digits"] == "583632"
    assert clean["formatted_text"] == "583-632"


@pytest.mark.asyncio
async def test_decode_pua_spans_uses_layer1_and_intra_call_codepoint_cache() -> None:
    png_1 = _render_blocky_png("842,251", serif_one=True)
    calls: list[dict[str, Any]] = []

    class _FakePuaSession:
        sid = "SID-PUA"
        tab_id = "TAB-PUA"

        async def send(self, method: str, params: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
            if method == "Page.getLayoutMetrics":
                return {"cssLayoutViewport": {"pageX": 0, "pageY": 0}}
            if method == "Page.captureScreenshot":
                calls.append(params or {})
                return {"data": base64.b64encode(png_1).decode("ascii")}
            return {}

    read_data: dict[str, Any] = {
        "text": "报价 ¥\uE108\uE104\uE102,\uE102\uE105\uE101\n复核 ¥\uE101\uE105\uE102,\uE108\uE104",
        "pua_spans": [
            {"raw_text": "\uE108\uE104\uE102,\uE102\uE105\uE101", "bbox": [100, 40, 140, 32]},
            # Second span reuses ONLY already-decoded codepoints -> should decode in 0ms from cache with 0 extra screenshots!
            {"raw_text": "\uE101\uE105\uE102,\uE108\uE104", "bbox": [100, 90, 120, 32]},
        ],
    }
    out = await decode_pua_spans_on_session(_FakePuaSession(), read_data)  # type: ignore[arg-type]
    assert len(calls) == 1
    assert out["pua_decoded_count"] == 2
    assert out["pua_needs_vision_count"] == 0
    assert out["pua_spans"][0]["decoded_text"] == "842,251"
    assert out["pua_spans"][1]["decoded_text"] == "152,84"
    assert out["pua_spans"][1]["engine"] == "pua_codepoint_cache"
    assert "报价 ¥842,251" in out["text"]
    assert "复核 ¥152,84" in out["text"]


@pytest.mark.asyncio
async def test_cli_decode_file_and_compact_output(tmp_path: Path) -> None:
    img_path = tmp_path / "price.png"
    img_path.write_bytes(_render_blocky_png("907,451", serif_one=True))

    resp, code = await execute_cli_args(
        ["--data-dir", str(tmp_path), "decode", "--file", str(img_path), "--digits"],
    )
    assert code == 0
    assert resp.ok is True
    assert resp.data["decoded"] is True
    assert resp.data["digits"] == "907451"
    assert resp.data["engine"] == "stdlib_blocky_digits"

    compact = format_compact_response(resp.model_dump())
    assert "OK decode '907451'" in compact
    assert "stdlib_blocky_digits" in compact


def test_linux_non_blocky_fallback_stays_zero_dep_and_honest(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify Issue #51 decision: no `[ocr]` extra / rapidocr dependency; Linux non-blocky text falls back cleanly."""
    import oone_browser.local_decode as local_decode_mod

    assert not hasattr(local_decode_mod, "_run_optional_rapidocr")
    monkeypatch.setattr(local_decode_mod.sys, "platform", "linux")

    blank_png = encode_gray_to_png(80, 40, bytearray([240] * (80 * 40)))
    res = decode_image_bytes_sync(blank_png, digits_only=False)
    assert res["decoded"] is False
    assert res["needs_vision"] is True
    assert res["engine"] == "none"

    repo_root = Path(__file__).resolve().parent.parent
    for rel in (
        "pyproject.toml",
        "README.md",
        "README.en.md",
        "src/oone_browser/local_decode.py",
        "skills/oone-browser/references/cli-reference.md",
    ):
        text = (repo_root / rel).read_text(encoding="utf-8")
        assert "rapidocr" not in text.lower(), f"stale rapidocr reference in {rel}"
        assert "[ocr]" not in text.lower(), f"stale [ocr] extra reference in {rel}"
