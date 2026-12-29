"""Zero-vision-token local encrypted-number & PUA WebFont decoder (3-layer offline pipeline).

Pipeline order (strictly 0 mandatory third-party deps, 0 network calls, 0 Vision LLM tokens on hit):
  Layer 1: Pure-Python stdlib 7-segment / blocky geometric digit decoder (<15ms, Windows/macOS/Linux).
  Layer 2: Zero-install OS-native OCR (Windows `Windows.Media.Ocr` / macOS `Vision`), batched across spans.
  Layer 3: Optional `rapidocr_onnxruntime` if user installed `oone-browser[ocr]` (never mandatory).
  Fallback: Honest `decoded=False, needs_vision=True, clip=[x,y,w,h]` when confidence < 0.85.
"""

from __future__ import annotations

import asyncio
import base64
from contextlib import suppress
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any

from .core.transport import RawCdpSession
from .errors import InvalidArgsError
from .local_decode_digits import PNG_MAGIC, decode_blocky_digits_from_png
from .screenshot import parse_clip_spec
from .snapshot import resolve_live_backend_node_bounds, resolve_ref_target
from .state_store import ProfileStateStore

_CONFIDENCE_THRESHOLD = 0.85
_PUA_CHAR_RE = re.compile(r"[\uE000-\uF8FF]")

_WINRT_OCR_PS = r"""
param([string]$ManifestPath)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime]
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
function AwaitOp($op, $type) {
  $m = $asTaskGeneric.MakeGenericMethod($type)
  $t = $m.Invoke($null, @($op))
  $t.Wait()
  return $t.Result
}
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if (-not $engine) {
  $langs = [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages
  if ($langs -and $langs.Count -gt 0) {
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($langs[0])
  }
}
$paths = Get-Content -Raw -Encoding UTF8 $ManifestPath | ConvertFrom-Json
$results = @()
foreach ($p in @($paths)) {
  if (-not $engine) {
    $results += @{ path = $p; ok = $false; lines = @(); text = '' }
    continue
  }
  try {
    $sf = AwaitOp ([Windows.Storage.StorageFile]::GetFileFromPathAsync($p)) ([Windows.Storage.StorageFile])
    $st = AwaitOp ($sf.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    $dec = AwaitOp ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($st)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bmp = AwaitOp ($dec.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $res = AwaitOp ($engine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
    $st.Dispose()
    $lineTexts = @()
    foreach ($ln in $res.Lines) { $lineTexts += [string]$ln.Text }
    $results += @{ path = $p; ok = $true; lines = $lineTexts; text = [string]$res.Text }
  } catch {
    $results += @{ path = $p; ok = $false; lines = @(); text = ''; error = $_.Exception.Message }
  }
}
ConvertTo-Json -InputObject $results -Depth 4 -Compress
"""

_MACOS_VISION_SWIFT = r"""
import Foundation
import Vision
import AppKit

let args = Array(CommandLine.arguments.dropFirst())
var out: [[String: Any]] = []
for path in args {
    guard let img = NSImage(contentsOfFile: path),
          let cg = img.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
        out.append(["path": path, "ok": false, "lines": [], "text": ""])
        continue
    }
    var lines: [String] = []
    var confs: [Double] = []
    let req = VNRecognizeTextRequest { req, _ in
        guard let obs = req.results as? [VNRecognizedTextObservation] else { return }
        for o in obs {
            if let top = o.topCandidates(1).first {
                lines.append(top.string)
                confs.append(Double(top.confidence))
            }
        }
    }
    req.recognitionLevel = .accurate
    req.usesLanguageCorrection = false
    req.recognitionLanguages = ["zh-Hans", "en-US"]
    let handler = VNImageRequestHandler(cgImage: cg, options: [:])
    try? handler.perform([req])
    let avg = confs.isEmpty ? 0.0 : confs.reduce(0, +) / Double(confs.count)
    out.append(["path": path, "ok": !lines.isEmpty, "lines": lines, "text": lines.joined(separator: "\n"), "confidence": avg])
}
if let data = try? JSONSerialization.data(withJSONObject: out, options: []),
   let txt = String(data: data, encoding: .utf8) {
    print(txt)
}
"""

_SELECTOR_BBOX_JS = r"""
(() => {
  const el = document.querySelector(__SEL_JSON__);
  if (!el) return JSON.stringify({ found: false });
  const r = el.getBoundingClientRect();
  return JSON.stringify({
    found: true,
    x: Math.max(0, r.left),
    y: Math.max(0, r.top),
    width: Math.max(0, r.width),
    height: Math.max(0, r.height),
    scroll_x: window.scrollX || 0,
    scroll_y: window.scrollY || 0
  });
})()
"""


def _convert_image_file_to_png_bytes_windows(file_path: Path) -> bytes | None:
    """Convert local JPEG/WebP/BMP to lossless PNG bytes via built-in .NET System.Drawing (Windows only)."""
    if sys.platform != "win32":
        return None
    ps_script = (
        "& { param($p) "
        "Add-Type -AssemblyName System.Drawing; "
        "$img = [System.Drawing.Image]::FromFile($p); "
        "$ms = New-Object System.IO.MemoryStream; "
        "$img.Save($ms, [System.Drawing.Imaging.ImageFormat]::Png); "
        "$img.Dispose(); "
        "[Convert]::ToBase64String($ms.ToArray()) "
        "} " + json.dumps(str(file_path))
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_script],
            capture_output=True, text=True, timeout=10,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return base64.b64decode(proc.stdout.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return None


def _run_windows_winrt_ocr_batch(paths: list[Path]) -> list[dict[str, Any]]:
    if not paths:
        return []
    with tempfile.TemporaryDirectory(prefix="oone_winocr_") as td:
        td_path = Path(td)
        manifest = td_path / "files.json"
        script_file = td_path / "ocr.ps1"
        manifest.write_text(json.dumps([str(p) for p in paths], ensure_ascii=False), encoding="utf-8")
        script_file.write_text(_WINRT_OCR_PS, encoding="utf-8")
        try:
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script_file), str(manifest)],
                capture_output=True, text=True, encoding="utf-8", timeout=20,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                parsed = json.loads(proc.stdout.strip())
                return parsed if isinstance(parsed, list) else [parsed]
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            pass
    return [{"path": str(p), "ok": False, "lines": [], "text": ""} for p in paths]


def _run_macos_vision_ocr_batch(paths: list[Path]) -> list[dict[str, Any]]:
    if not paths:
        return []
    with tempfile.TemporaryDirectory(prefix="oone_macocr_") as td:
        swift_file = Path(td) / "ocr.swift"
        swift_file.write_text(_MACOS_VISION_SWIFT, encoding="utf-8")
        try:
            proc = subprocess.run(
                ["swift", str(swift_file), *(str(p) for p in paths)],
                capture_output=True, text=True, encoding="utf-8", timeout=25,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                parsed = json.loads(proc.stdout.strip())
                return parsed if isinstance(parsed, list) else [parsed]
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            pass
    return [{"path": str(p), "ok": False, "lines": [], "text": ""} for p in paths]


def _run_optional_rapidocr(image_bytes: bytes) -> dict[str, Any] | None:
    """Layer 3 optional fallback when user explicitly installs `oone-browser[ocr]` (`rapidocr-onnxruntime`)."""
    try:
        from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        engine = RapidOCR()
        result, _ = engine(image_bytes)
        if not result:
            return None
        lines = [str(item[1]).strip() for item in result if len(item) >= 3 and str(item[1]).strip()]
        confs = [float(item[2]) for item in result if len(item) >= 3]
        if not lines:
            return None
        return {
            "ok": True,
            "lines": lines,
            "text": "\n".join(lines),
            "confidence": round(sum(confs) / max(1, len(confs)), 3),
            "engine": "rapidocr_onnxruntime",
        }
    except (OSError, RuntimeError, ValueError, TypeError):
        return None


def _score_ocr_digit_line(line: str) -> tuple[str, str, float]:
    """Extract clean numeric value from one OCR line while rejecting garbled kanji/letter hallucinations."""
    compact = re.sub(r"\s+", "", str(line or ""))
    if not compact:
        return "", "", 0.0
    # Normalize CJK horizontal dash `一` between digits back to `-` (common in zh-Hans WinRT OCR).
    norm = re.sub(r"(?<=\d)一(?=\d)", "-", compact)
    # Remove standard numeric separators when checking purity.
    digits = "".join(ch for ch in norm if ch.isdigit())
    non_sep = [ch for ch in norm if ch not in {",", ".", "-", "—", "–", ":", "¥", "￥", "$", "%", "K", "k", "万", "元", "~"}]
    if not digits or not non_sep:
        return "", "", 0.0
    ratio = len(digits) / len(non_sep)
    if ratio < 0.80:
        return "", "", round(ratio * 0.65, 3)
    # Preserve clean numeric formatting (`583-632`, `842,251`, `638213`).
    cleaned = re.sub(r"[^\d,.\-:¥￥$%Kk万~]", "", norm).strip(",.-~")
    conf = 0.94 if ratio >= 0.99 else 0.88
    return cleaned or digits, digits, conf


def _interpret_ocr_output(
    raw_entry: dict[str, Any], *, digits_only: bool, engine_name: str
) -> dict[str, Any]:
    lines = [str(ln).strip() for ln in (raw_entry.get("lines") or []) if str(ln).strip()]
    full_text = str(raw_entry.get("text") or "").strip()
    if not lines and full_text:
        lines = [full_text]
    if not lines:
        return {"decoded": False, "decoded_text": None, "digits": None, "confidence": 0.0, "engine": engine_name, "needs_vision": True}

    if digits_only:
        best: tuple[float, int, str, str] = (0.0, 0, "", "")
        for ln in lines:
            cleaned, digits, conf = _score_ocr_digit_line(ln)
            if conf > best[0] or (conf == best[0] and len(digits) > best[1]):
                best = (conf, len(digits), cleaned, digits)
        if best[0] >= _CONFIDENCE_THRESHOLD and best[3]:
            return {
                "decoded": True,
                "decoded_text": best[3],
                "formatted_text": best[2],
                "digits": best[3],
                "confidence": round(best[0], 3),
                "engine": engine_name,
                "needs_vision": False,
            }
        return {
            "decoded": False,
            "decoded_text": None,
            "digits": None,
            "confidence": round(best[0], 3),
            "engine": engine_name,
            "raw_ocr_preview": full_text[:80],
            "needs_vision": True,
        }

    # General text mode (e.g. PUA salary `15-25K` or mixed currency/Chinese).
    base_conf = float(raw_entry.get("confidence") or 0.90)
    compact_text = " ".join(lines)
    # Collapse single-space gaps between adjacent digits inserted by WinRT zh-Hans OCR (`6 3 8 213` -> `638213`).
    compact_text = re.sub(r"(?<=\d)\s+(?=\d)", "", compact_text)
    compact_text = re.sub(r"(?<=\d)\s*一\s*(?=\d)", "-", compact_text)
    digits = "".join(ch for ch in compact_text if ch.isdigit())
    ok = bool(compact_text) and base_conf >= _CONFIDENCE_THRESHOLD
    return {
        "decoded": ok,
        "decoded_text": compact_text if ok else None,
        "digits": digits or None,
        "confidence": round(base_conf, 3),
        "engine": engine_name,
        "needs_vision": not ok,
    }


def _run_os_ocr_batch_sync(image_entries: list[tuple[bytes, str]]) -> tuple[str, list[dict[str, Any]]]:
    """Run one batched OS-native OCR call for multiple images (`(bytes, ext)` pairs)."""
    if not image_entries:
        return "none", []
    with tempfile.TemporaryDirectory(prefix="oone_decode_imgs_") as td:
        paths: list[Path] = []
        for idx, (raw, ext) in enumerate(image_entries):
            p = Path(td) / f"crop_{idx}.{ext}"
            p.write_bytes(raw)
            paths.append(p)
        if sys.platform == "win32":
            return "windows_winrt_ocr", _run_windows_winrt_ocr_batch(paths)
        if sys.platform == "darwin":
            return "macos_vision_ocr", _run_macos_vision_ocr_batch(paths)
        return "none", [{"path": str(p), "ok": False, "lines": [], "text": ""} for p in paths]


def decode_image_bytes_sync(
    raw_bytes: bytes,
    *,
    image_format: str = "png",
    digits_only: bool = False,
    file_path: Path | None = None,
) -> dict[str, Any]:
    """Run the 3-layer offline local decoder synchronously on raw PNG/JPEG bytes."""
    t0 = time.monotonic()
    png_bytes = raw_bytes if raw_bytes[:8] == PNG_MAGIC else None
    if png_bytes is None and file_path is not None and sys.platform == "win32":
        png_bytes = _convert_image_file_to_png_bytes_windows(file_path)

    # Layer 1: Pure-stdlib blocky / 7-segment digit classifier (<15ms, 0 deps, cross-platform).
    if png_bytes is not None:
        l1 = decode_blocky_digits_from_png(png_bytes)
        if l1.get("decoded") and float(l1.get("confidence") or 0.0) >= _CONFIDENCE_THRESHOLD:
            out_txt = l1["digits"] if digits_only else l1["decoded_text"]
            return {
                "decoded": True,
                "decoded_text": out_txt,
                "formatted_text": l1["decoded_text"],
                "digits": l1["digits"],
                "confidence": l1["confidence"],
                "engine": "stdlib_blocky_digits",
                "needs_vision": False,
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            }

    # Layer 2: Zero-install OS-native OCR (Windows WinRT / macOS Vision).
    ext = "png" if raw_bytes[:8] == PNG_MAGIC else ("jpg" if image_format in {"jpg", "jpeg"} else "png")
    engine_name, batch_res = _run_os_ocr_batch_sync([(raw_bytes, ext)])
    best_fail: dict[str, Any] = {
        "decoded": False, "decoded_text": None, "digits": None, "confidence": 0.0,
        "engine": engine_name, "needs_vision": True,
    }
    if batch_res:
        l2 = _interpret_ocr_output(batch_res[0], digits_only=digits_only, engine_name=engine_name)
        if l2.get("decoded"):
            l2["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
            return l2
        best_fail = l2

    # Layer 3: Optional rapidocr_onnxruntime if user installed `oone-browser[ocr]`.
    rapid = _run_optional_rapidocr(raw_bytes)
    if rapid is not None:
        l3 = _interpret_ocr_output(rapid, digits_only=digits_only, engine_name="rapidocr_onnxruntime")
        if l3.get("decoded"):
            l3["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
            return l3
        if float(l3.get("confidence") or 0.0) > float(best_fail.get("confidence") or 0.0):
            best_fail = l3

    best_fail["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
    best_fail["hint"] = "Local confidence below 0.85; fall back to targeted `screenshot --clip` for visual reading."
    return best_fail


async def _capture_png_clip_bytes(
    session: RawCdpSession,
    *,
    clip: dict[str, float],
    scale: float = 2.0,
    document_coords: bool = False,
    timeout: float = 6.0,
) -> bytes:
    sx = sy = 0.0
    if not document_coords:
        with suppress(Exception):
            metrics = await session.send("Page.getLayoutMetrics", session_id=session.sid, timeout=2.0)
            layout = metrics.get("cssLayoutViewport") or metrics.get("layoutViewport") or {}
            sx = max(0.0, float(layout.get("pageX") or 0.0))
            sy = max(0.0, float(layout.get("pageY") or 0.0))
    cdp_clip = {
        "x": round(clip["x"] + sx, 2),
        "y": round(clip["y"] + sy, 2),
        "width": max(1.0, round(clip["width"], 2)),
        "height": max(1.0, round(clip["height"], 2)),
        "scale": max(1.0, min(4.0, float(scale))),
    }
    res = await session.send(
        "Page.captureScreenshot",
        {"format": "png", "fromSurface": True, "clip": cdp_clip},
        session_id=session.sid,
        timeout=timeout,
    )
    b64 = str(res.get("data") or "")
    if not b64:
        raise InvalidArgsError("CDP Page.captureScreenshot returned empty image payload.")
    return base64.b64decode(b64)


async def _resolve_decode_clip(
    session: RawCdpSession,
    store: ProfileStateStore,
    *,
    clip: str | dict[str, Any] | list[float] | None,
    ref: str | None,
    selector: str | None,
) -> tuple[dict[str, float], bool]:
    sources = int(clip is not None) + int(ref is not None) + int(bool(selector))
    if sources != 1:
        raise InvalidArgsError("Provide exactly one of --clip, --ref, --selector, or --file for `decode`.")
    if clip is not None:
        parsed = parse_clip_spec(clip)
        assert parsed is not None
        return parsed, False
    if ref is not None:
        elem = resolve_ref_target(store, ref, active_target_id=session.tab_id)
        box = elem.bounds
        if elem.backend_node_id > 0:
            fresh = await resolve_live_backend_node_bounds(session, elem.backend_node_id)
            if fresh is not None:
                box = fresh
        return {"x": max(0.0, box.x - 3.0), "y": max(0.0, box.y - 3.0), "width": box.width + 6.0, "height": box.height + 6.0}, False

    expr = _SELECTOR_BBOX_JS.replace("__SEL_JSON__", json.dumps(str(selector)))
    raw = await session.evaluate_isolated(expr, await_promise=False, timeout=3.0)
    obj = json.loads(raw) if isinstance(raw, str) and raw.startswith("{") else {}
    if not obj.get("found") or float(obj.get("width") or 0.0) <= 0 or float(obj.get("height") or 0.0) <= 0:
        raise InvalidArgsError(f"Selector {selector!r} did not match a visible element.")
    return {
        "x": max(0.0, float(obj["x"]) - 2.0),
        "y": max(0.0, float(obj["y"]) - 2.0),
        "width": float(obj["width"]) + 4.0,
        "height": float(obj["height"]) + 4.0,
    }, False


async def decode_page_region(
    session: RawCdpSession,
    store: ProfileStateStore,
    *,
    clip: str | dict[str, Any] | list[float] | None = None,
    ref: str | None = None,
    selector: str | None = None,
    digits: bool = False,
    document_coords: bool = False,
    scale: float = 2.0,
) -> dict[str, Any]:
    """Capture a tight in-memory PNG crop via CDP and decode locally with 0 Vision LLM tokens."""
    parsed_clip, _ = await _resolve_decode_clip(session, store, clip=clip, ref=ref, selector=selector)
    png_bytes = await _capture_png_clip_bytes(
        session, clip=parsed_clip, scale=scale, document_coords=document_coords
    )
    res = await asyncio.to_thread(
        decode_image_bytes_sync, png_bytes, image_format="png", digits_only=bool(digits)
    )
    res["clip"] = [
        round(parsed_clip["x"], 1),
        round(parsed_clip["y"], 1),
        round(parsed_clip["width"], 1),
        round(parsed_clip["height"], 1),
    ]
    res["target_id"] = str(session.tab_id or "")
    return res


def _try_decode_from_pua_cache(raw_text: str, pua_map: dict[str, str]) -> str | None:
    if not raw_text or not pua_map:
        return None
    out: list[str] = []
    for ch in raw_text:
        if _PUA_CHAR_RE.match(ch):
            if ch not in pua_map:
                return None
            out.append(pua_map[ch])
        else:
            out.append(ch)
    return "".join(out)


def _update_pua_cache(raw_text: str, decoded_text: str, pua_map: dict[str, str]) -> None:
    raw_c = re.sub(r"\s+", "", raw_text)
    dec_c = re.sub(r"\s+", "", decoded_text)
    if len(raw_c) != len(dec_c):
        return
    for rc, dc in zip(raw_c, dec_c):
        if _PUA_CHAR_RE.match(rc) and not _PUA_CHAR_RE.match(dc):
            pua_map.setdefault(rc, dc)


async def _run_pua_layer2_batch(
    target_spans: list[dict[str, Any]],
    pending_l2: list[tuple[int, bytes]],
    pua_map: dict[str, str],
) -> None:
    if not pending_l2:
        return
    engine_name, batch_res = await asyncio.to_thread(
        _run_os_ocr_batch_sync, [(png, "png") for _, png in pending_l2]
    )
    for (idx, png_bytes), raw_entry in zip(pending_l2, batch_res):
        span = target_spans[idx]
        raw_txt = str(span.get("raw_text") or "")
        l2 = _interpret_ocr_output(raw_entry, digits_only=False, engine_name=engine_name)
        if not l2.get("decoded"):
            rapid = await asyncio.to_thread(_run_optional_rapidocr, png_bytes)
            if rapid is not None:
                l2 = _interpret_ocr_output(rapid, digits_only=False, engine_name="rapidocr_onnxruntime")
        if l2.get("decoded") and l2.get("decoded_text"):
            dec_val = str(l2["decoded_text"])
            span.update({"decoded_text": dec_val, "digits": l2.get("digits"), "confidence": l2["confidence"], "engine": l2["engine"], "needs_vision": False})
            _update_pua_cache(raw_txt, dec_val, pua_map)
        else:
            span.update({"decoded_text": None, "confidence": l2.get("confidence", 0.0), "engine": l2.get("engine", engine_name), "needs_vision": True})


def _apply_pua_results(read_result: dict[str, Any], target_spans: list[dict[str, Any]]) -> dict[str, Any]:
    text_val = str(read_result.get("text") or "")
    decoded_count = 0
    needs_vision_count = 0
    for span in target_spans:
        raw_txt = str(span.get("raw_text") or "")
        dec_txt = span.get("decoded_text")
        if dec_txt:
            decoded_count += 1
            if raw_txt and raw_txt in text_val:
                text_val = text_val.replace(raw_txt, str(dec_txt), 1)
        elif span.get("needs_vision"):
            needs_vision_count += 1
    read_result["text"] = text_val
    read_result["pua_decoded_count"] = decoded_count
    read_result["pua_needs_vision_count"] = needs_vision_count
    if decoded_count > 0 and needs_vision_count == 0:
        read_result["font_obfuscation_hint"] = f"Locally decoded {decoded_count}/{len(target_spans)} PUA span(s) with 0 Vision LLM tokens."
    return read_result


async def decode_pua_spans_on_session(
    session: RawCdpSession,
    read_result: dict[str, Any],
    *,
    scale: float = 2.0,
    max_spans: int = 12,
) -> dict[str, Any]:
    """Decode `pua_spans` in-place on a `read` payload using intra-call PUA cache + Layer 1 + batched Layer 2."""
    spans = read_result.get("pua_spans")
    if not isinstance(spans, list) or not spans:
        return read_result

    pua_map: dict[str, str] = {}
    pending_l2: list[tuple[int, bytes]] = []
    target_spans = spans[: max(1, int(max_spans))]

    for idx, span in enumerate(target_spans):
        raw_txt = str(span.get("raw_text") or "")
        cached = _try_decode_from_pua_cache(raw_txt, pua_map)
        if cached is not None:
            span.update({"decoded_text": cached, "confidence": 0.96, "engine": "pua_codepoint_cache", "needs_vision": False})
            continue
        bbox = span.get("bbox")
        if not isinstance(bbox, list) or len(bbox) != 4:
            span["needs_vision"] = True
            continue
        clip = {
            "x": max(0.0, float(bbox[0]) - 4.0),
            "y": max(0.0, float(bbox[1]) - 4.0),
            "width": float(bbox[2]) + 8.0,
            "height": float(bbox[3]) + 8.0,
        }
        try:
            png_bytes = await _capture_png_clip_bytes(session, clip=clip, scale=scale)
        except Exception:
            span["needs_vision"] = True
            continue
        l1 = await asyncio.to_thread(decode_blocky_digits_from_png, png_bytes)
        if l1.get("decoded") and float(l1.get("confidence") or 0.0) >= _CONFIDENCE_THRESHOLD:
            dec_val = str(l1["decoded_text"])
            span.update({"decoded_text": dec_val, "digits": l1["digits"], "confidence": l1["confidence"], "engine": "stdlib_blocky_digits", "needs_vision": False})
            _update_pua_cache(raw_txt, dec_val, pua_map)
        else:
            pending_l2.append((idx, png_bytes))

    await _run_pua_layer2_batch(target_spans, pending_l2, pua_map)
    return _apply_pua_results(read_result, target_spans)
