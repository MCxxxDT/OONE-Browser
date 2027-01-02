"""Read-only zero-Runtime.enable page metadata, viewport metrics, and navigation commit probes."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import json
from typing import Any
from urllib.parse import urlsplit

from .core.cdp_http import clear_session_isolated_worlds
from .core.clock import Clock, DEFAULT_CLOCK
from .core.human_input import is_fast_mode
from .core.redaction import redact_text, redact_url
from .core.transport import RawCdpSession
from .errors import ActionTimeoutError, ErrorCode, OoneBrowserError
from .models import ViewportMetrics

_PAGE_META_JS = """
(() => JSON.stringify({
  url: location.href || '',
  title: document.title || '',
  is_top: window === window.top,
  dpr: window.devicePixelRatio || 1,
  ready_state: document.readyState || '',
  body_text_len: (document.body && (document.body.textContent || '').trim().length) || 0,
  interactive_count: document.querySelectorAll('a,button,input,textarea,select,[role=button]').length || 0,
  scroll_x: Math.round(window.scrollX || window.pageXOffset || 0),
  scroll_y: Math.round(window.scrollY || window.pageYOffset || 0),
  viewport_w: Math.round(window.innerWidth || document.documentElement.clientWidth || 0),
  viewport_h: Math.round(window.innerHeight || document.documentElement.clientHeight || 0)
}))()
"""

_PAGE_FENCE_JS = """
(() => JSON.stringify({
  url: location.href || '',
  is_top: window === window.top,
  scroll_x: Math.round(window.scrollX || window.pageXOffset || 0),
  scroll_y: Math.round(window.scrollY || window.pageYOffset || 0),
  viewport_w: Math.round(window.innerWidth || document.documentElement.clientWidth || 0),
  viewport_h: Math.round(window.innerHeight || document.documentElement.clientHeight || 0)
}))()
"""

_DPR_JS = "(() => JSON.stringify({dpr: Number(window.devicePixelRatio || 1)}))()"


_TRACKING_QUERY_KEYS = frozenset({"spm", "fbclid", "gclid", "msfrom", "ref_src", "_t"})


def _normalize_fingerprint_query(raw_query: str) -> str:
    if not raw_query:
        return ""
    from urllib.parse import parse_qsl, urlencode

    kept = [
        (k, v)
        for k, v in parse_qsl(raw_query, keep_blank_values=True)
        if not (k.lower() in _TRACKING_QUERY_KEYS or k.lower().startswith("utm_"))
    ]
    return urlencode(kept) if kept else ""


def build_url_fingerprint(url: str) -> str:
    """Return a sanitized origin + path + query-hash + fragment fingerprint for stale-snapshot detection."""
    import hashlib

    clean = redact_url(str(url or "").strip())
    if not clean:
        return ""
    try:
        sp = urlsplit(clean)
        path = (sp.path or "/").rstrip("/") or "/"
        norm_q = _normalize_fingerprint_query(sp.query)
        q_part = f"?qh={hashlib.sha256(norm_q.encode('utf-8')).hexdigest()[:12]}" if norm_q else ""
        frag = f"#{sp.fragment}" if sp.fragment else ""
        if sp.scheme and sp.netloc:
            return f"{sp.scheme.lower()}://{sp.netloc.lower()}{path}{q_part}{frag}"
    except ValueError:
        pass
    return clean.rstrip("/").lower()


async def read_page_fence(
    session: RawCdpSession,
    *,
    timeout: float = 1.5,
) -> dict[str, Any]:
    """Read a lightweight live page-state fence (URL fingerprint, viewport, scroll) without Runtime.enable."""
    if not session.is_connected or not session.sid:
        return {}
    for attempt in range(2):
        with suppress(Exception):
            raw = await session.evaluate_isolated(_PAGE_FENCE_JS, await_promise=False, timeout=timeout)
            if isinstance(raw, str) and raw.startswith("{"):
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    if parsed.get("is_top") is False and attempt == 0:
                        clear_session_isolated_worlds(session)
                        continue
                    raw_url = str(parsed.get("url") or "")
                    return {
                        "target_id": str(session.tab_id or ""),
                        "url": redact_url(raw_url),
                        "url_fingerprint": build_url_fingerprint(raw_url),
                        "scroll_x": float(parsed.get("scroll_x") or 0.0),
                        "scroll_y": float(parsed.get("scroll_y") or 0.0),
                        "viewport_w": float(parsed.get("viewport_w") or 0.0),
                        "viewport_h": float(parsed.get("viewport_h") or 0.0),
                    }
        break
    # Fallback when isolated world is mid-navigation: still read live tab URL via Target.getTargets (zero Runtime.enable).
    with suppress(Exception):
        for page in await session.get_page_targets():
            if str(page.get("targetId") or "") == str(session.tab_id or ""):
                raw_url = str(page.get("url") or "")
                if raw_url:
                    return {
                        "target_id": str(session.tab_id or ""),
                        "url": redact_url(raw_url),
                        "url_fingerprint": build_url_fingerprint(raw_url),
                        "scroll_x": 0.0,
                        "scroll_y": 0.0,
                        "viewport_w": 0.0,
                        "viewport_h": 0.0,
                    }
                break
    return {}


def normalize_url_for_compare(url: str) -> str:
    return str(url or "").strip().rstrip("/").lower()


def is_blank_url(url: str) -> bool:
    norm = normalize_url_for_compare(url)
    return norm in {"", "about:blank", "chrome://newtab", "edge://newtab"}


async def _eval_top_meta_once(session: RawCdpSession, timeout: float) -> dict[str, Any]:
    for attempt in range(2):
        with suppress(Exception):
            raw = await session.evaluate_isolated(_PAGE_META_JS, await_promise=False, timeout=timeout)
            candidate = json.loads(raw) if isinstance(raw, str) and raw.startswith("{") else {}
            if isinstance(candidate, dict) and candidate:
                if candidate.get("is_top") is False and attempt == 0:
                    clear_session_isolated_worlds(session)
                    continue
                return candidate
        break
    return {}


async def read_raw_page_meta(
    session: RawCdpSession,
    *,
    timeout: float = 3.0,
) -> dict[str, Any]:
    if not session.is_connected or not session.sid:
        return {}
    parsed = await _eval_top_meta_once(session, timeout)
    tinfo: dict[str, Any] = {}
    if not parsed.get("url") or is_blank_url(str(parsed.get("url") or "")):
        with suppress(Exception):
            tinfo = await session.get_target_info(timeout=min(2.0, timeout))
    # Guard against stale isolated-world context IDs reused by child iframes after site-isolation swaps.
    target_url = str(tinfo.get("url") or "").strip()
    if target_url and not is_blank_url(target_url) and is_blank_url(str(parsed.get("url") or "")):
        clear_session_isolated_worlds(session)
        retried = await _eval_top_meta_once(session, timeout)
        if retried.get("url") and not is_blank_url(str(retried.get("url") or "")):
            parsed = retried
    if not parsed.get("url"):
        if not tinfo:
            with suppress(Exception):
                tinfo = await session.get_target_info(timeout=min(2.0, timeout))
        if tinfo:
            parsed.setdefault("url", str(tinfo.get("url") or ""))
            parsed.setdefault("title", str(tinfo.get("title") or ""))
    return parsed


VALID_WAIT_UNTIL_MODES: frozenset[str] = frozenset(
    {"auto", "complete", "interactive", "domcontentloaded", "snapshot-ready"}
)


def _extract_rendered_evidence(meta: dict[str, Any]) -> dict[str, Any]:
    body_text_len = max(0, int(meta.get("body_text_len") or 0))
    interactive_count = max(0, int(meta.get("interactive_count") or 0))
    title_present = bool(str(meta.get("title") or "").strip())
    ready_state = str(meta.get("ready_state") or "").strip().lower()
    has_rendered = (
        ready_state in {"interactive", "complete"}
        or body_text_len > 0
        or interactive_count > 0
        or title_present
    )
    return {
        "has_rendered_content": has_rendered,
        "body_text_len": body_text_len,
        "interactive_count": interactive_count,
        "title_present": title_present,
    }


def _nav_commit_result(
    *,
    committed: bool,
    timed_out: bool,
    error_page: bool,
    ready_state: str,
    current_url: str,
    elapsed_seconds: float,
    partial: bool = False,
    status: str | None = None,
    rendered_evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    resolved_status = status or (
        "error_page"
        if error_page
        else "partial"
        if partial
        else "timed_out"
        if timed_out
        else (ready_state or "complete")
    )
    out: dict[str, Any] = {
        "committed": committed,
        "timed_out": timed_out,
        "error_page": error_page,
        "partial": partial,
        "status": resolved_status,
        "ready_state": ready_state,
        "current_url": current_url,
        "elapsed_seconds": elapsed_seconds,
    }
    if rendered_evidence is not None:
        out["rendered_evidence"] = rendered_evidence
    return out


def _is_nav_tier_satisfied(
    wait_until: str,
    *,
    ready_state: str,
    evidence: dict[str, Any],
    since_commit: float,
) -> bool:
    if ready_state == "complete":
        return True
    if wait_until == "complete":
        return False
    if not ready_state:
        return since_commit >= 1.5 and evidence["has_rendered_content"]
    if wait_until in {"domcontentloaded", "interactive"}:
        return ready_state == "interactive" or (since_commit >= 1.5 and evidence["has_rendered_content"])
    if wait_until == "snapshot-ready":
        return (
            ready_state == "interactive"
            or evidence["body_text_len"] >= 40
            or evidence["interactive_count"] >= 1
        )
    # Default "auto": interactive for >=2s, or DOM visibly rendered for >=1.5s.
    if since_commit >= 2.0 and ready_state == "interactive":
        return True
    return since_commit >= 1.5 and (
        evidence["body_text_len"] >= 40 or evidence["interactive_count"] >= 1
    )


def _resolve_tier_completion_status(mode: str, ready_state: str) -> str:
    if ready_state == "loading":
        return "snapshot_ready" if mode == "snapshot-ready" else "rendered"
    return ready_state or "complete"


async def wait_for_navigation_commit(
    session: RawCdpSession,
    *,
    expected_url: str,
    previous_url: str = "",
    timeout: float = 8.0,
    wait_until: str = "auto",
    clock: Clock | None = None,
) -> dict[str, Any]:
    """Wait for a requested non-blank navigation to commit with tiered readiness & partial fallback."""
    clean_expected = str(expected_url or "").strip()
    mode = str(wait_until or "auto").strip().lower()
    if mode not in VALID_WAIT_UNTIL_MODES:
        mode = "auto"
    if not clean_expected or clean_expected.lower() == "about:blank":
        return _nav_commit_result(
            committed=True, timed_out=False, error_page=False, ready_state="complete", current_url=clean_expected, elapsed_seconds=0.0
        )
    if not session.is_connected or not session.sid:
        return _nav_commit_result(
            committed=False, timed_out=True, error_page=False, ready_state="", current_url="", elapsed_seconds=0.0
        )

    clk = clock or DEFAULT_CLOCK
    start_mono = float(clk.monotonic())
    total_wait = max(0.2, float(timeout))
    deadline = start_mono + total_wait
    wall_elapsed = 0.0
    norm_prev = normalize_url_for_compare(previous_url)
    expect_url_change = bool(norm_prev) and norm_prev != normalize_url_for_compare(clean_expected)
    committed_elapsed: float | None = None
    last_url, last_ready_state, last_committed = "", "", False
    last_evidence: dict[str, Any] = _extract_rendered_evidence({})

    while float(clk.monotonic()) < deadline and wall_elapsed < total_wait:
        meta = await read_raw_page_meta(session, timeout=min(2.0, total_wait))
        cur_url = str(meta.get("url") or "").strip()
        ready_state = str(meta.get("ready_state") or "").strip().lower()
        cur_norm = normalize_url_for_compare(cur_url)
        evidence = _extract_rendered_evidence(meta)
        last_url, last_ready_state, last_evidence = cur_url, ready_state, evidence
        elapsed = round(max(wall_elapsed, float(clk.monotonic()) - start_mono), 3)

        if cur_norm.startswith(("chrome-error://", "edge-error://")):
            return _nav_commit_result(
                committed=False, timed_out=False, error_page=True, ready_state=ready_state, current_url=cur_url, elapsed_seconds=elapsed
            )

        committed = bool(cur_url) and cur_norm != "about:blank" and not (expect_url_change and cur_norm == norm_prev)
        last_committed = committed
        if committed:
            if committed_elapsed is None:
                committed_elapsed = elapsed
            if _is_nav_tier_satisfied(mode, ready_state=ready_state, evidence=evidence, since_commit=elapsed - committed_elapsed):
                clear_session_isolated_worlds(session)
                return _nav_commit_result(
                    committed=True,
                    timed_out=False,
                    error_page=False,
                    status=_resolve_tier_completion_status(mode, ready_state),
                    ready_state=ready_state or "complete",
                    current_url=cur_url,
                    elapsed_seconds=elapsed,
                    rendered_evidence=evidence,
                )

        before_mono = float(clk.monotonic())
        await asyncio.sleep(0.2)
        if float(clk.monotonic()) <= before_mono:
            wall_elapsed += 0.2

    elapsed = round(max(wall_elapsed, float(clk.monotonic()) - start_mono), 3)
    if mode != "complete" and last_committed and last_evidence["has_rendered_content"]:
        clear_session_isolated_worlds(session)
        return _nav_commit_result(
            committed=True, timed_out=True, error_page=False, partial=True, status="partial", ready_state=last_ready_state or "loading", current_url=last_url, elapsed_seconds=elapsed, rendered_evidence=last_evidence
        )
    return _nav_commit_result(
        committed=False, timed_out=True, error_page=False, ready_state=last_ready_state, current_url=last_url, elapsed_seconds=elapsed, rendered_evidence=last_evidence
    )


def infer_dpr_from_layout_metrics(res: dict[str, Any]) -> float:
    """Infer device scale factor from Page.getLayoutMetrics (fallback when isolated JS is unavailable)."""
    css_layout = res.get("cssLayoutViewport") or {}
    raw_layout = res.get("layoutViewport") or {}
    css_w = float(css_layout.get("clientWidth") or 0.0)
    raw_w = float(raw_layout.get("clientWidth") or 0.0)
    if css_w > 0.0 and raw_w > 0.0:
        ratio = raw_w / css_w
        if 0.25 <= ratio <= 8.0:
            return round(ratio, 4)
    visual = res.get("cssVisualViewport") or res.get("visualViewport") or {}
    vis_scale = float(visual.get("scale") or 1.0)
    return vis_scale if vis_scale > 0.0 else 1.0


async def read_viewport_metrics(
    session: RawCdpSession,
    *,
    timeout: float = 4.0,
    include_dpr: bool = True,
) -> ViewportMetrics:
    """Read CSS layout viewport, real devicePixelRatio, and full content dimensions."""
    if not session.is_connected or not session.sid:
        return ViewportMetrics()
    try:
        res = await session.send("Page.getLayoutMetrics", session_id=session.sid, timeout=timeout)
    except (OoneBrowserError, OSError, TimeoutError):
        return ViewportMetrics()

    layout = res.get("cssLayoutViewport") or res.get("layoutViewport") or {}
    content = res.get("cssContentSize") or res.get("contentSize") or {}
    dpr = infer_dpr_from_layout_metrics(res)
    if include_dpr:
        with suppress(Exception):
            raw_dpr = await session.evaluate_isolated(_DPR_JS, await_promise=False, timeout=min(2.0, timeout))
            if isinstance(raw_dpr, (int, float)) and float(raw_dpr) > 0:
                dpr = float(raw_dpr)
            elif isinstance(raw_dpr, str):
                parsed = json.loads(raw_dpr)
                if isinstance(parsed, dict) and float(parsed.get("dpr") or 0) > 0:
                    dpr = float(parsed["dpr"])
    return ViewportMetrics(
        width=float(layout.get("clientWidth") or 0.0),
        height=float(layout.get("clientHeight") or 0.0),
        device_scale_factor=dpr if dpr > 0 else 1.0,
        content_width=float(content.get("width") or layout.get("clientWidth") or 0.0),
        content_height=float(content.get("height") or layout.get("clientHeight") or 0.0),
    )


async def read_sanitized_page_info(
    session: RawCdpSession,
    *,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Read sanitized URL, title, viewport, and scroll position without enabling Runtime."""
    parsed, viewport = await asyncio.gather(
        read_raw_page_meta(session, timeout=timeout),
        read_viewport_metrics(session, timeout=timeout, include_dpr=False),
    )
    url = str(parsed.get("url") or "")
    title = str(parsed.get("title") or "")
    dpr = float(parsed.get("dpr") or 1.0)
    if dpr > 0:
        viewport.device_scale_factor = dpr
    if viewport.width <= 0 and float(parsed.get("viewport_w") or 0) > 0:
        viewport.width = float(parsed["viewport_w"])
    if viewport.height <= 0 and float(parsed.get("viewport_h") or 0) > 0:
        viewport.height = float(parsed["viewport_h"])
    return {
        "url": redact_url(url),
        "url_fingerprint": build_url_fingerprint(url),
        "title": redact_text(title),
        "viewport": viewport.model_dump(),
        "scroll_x": float(parsed.get("scroll_x") or 0.0),
        "scroll_y": float(parsed.get("scroll_y") or 0.0),
    }


async def wait_tab_bounds_ready(session: RawCdpSession, *, max_wait: float = 0.25) -> None:
    """Briefly wait on `about:blank` until Chrome propagates non-zero outerWidth/Height to the tab."""
    steps = max(1, int(max_wait / 0.05))
    for _ in range(steps):
        raw = None
        with suppress(Exception):
            raw = await session.evaluate_isolated(
                "Number(window.outerWidth > 0 && window.outerHeight > 0)",
                await_promise=False,
                timeout=0.5,
            )
        if raw in (1, True, "1", "true") or raw == "":
            return
        await asyncio.sleep(0.05)


_TRANSIENT_NAV_ERRORS: frozenset[str] = frozenset(
    {
        "net::ERR_TIMED_OUT",
        "net::ERR_CONNECTION_TIMED_OUT",
        "net::ERR_CONNECTION_RESET",
        "net::ERR_CONNECTION_CLOSED",
        "net::ERR_EMPTY_RESPONSE",
        "net::ERR_NETWORK_CHANGED",
        "net::ERR_SOCKET_NOT_CONNECTED",
        "net::ERR_SSL_PROTOCOL_ERROR",
    }
)


async def _probe_after_nav_rpc_timeout(
    session: RawCdpSession,
    *,
    previous_url: str,
) -> tuple[str, bool, bool]:
    """Return `(cur_url, is_error_page, already_progressed)` right after a `Page.navigate` RPC timeout."""
    meta = await read_raw_page_meta(session, timeout=2.0)
    cur_url = str(meta.get("url") or "").strip()
    cur_norm = normalize_url_for_compare(cur_url)
    is_err = cur_norm.startswith(("chrome-error://", "edge-error://"))
    prev_norm = normalize_url_for_compare(previous_url)
    progressed = bool(cur_url) and not is_blank_url(cur_url) and not is_err and (not prev_norm or cur_norm != prev_norm)
    return cur_url, is_err, progressed


async def navigate_with_recovery(
    session: RawCdpSession,
    *,
    clean_url: str,
    previous_url: str = "",
    wait_timeout: float = 8.0,
) -> dict[str, Any]:
    """Send `Page.navigate` with `wait_timeout`-aligned RPC deadline and single transient stall/error recovery."""
    rpc_timeout = max(12.0, min(60.0, float(wait_timeout) + 4.0))
    redacted_req = redact_url(clean_url)
    for attempt in range(2):
        retried = attempt > 0
        try:
            reply = await session.navigate(clean_url, timeout=rpc_timeout)
        except ActionTimeoutError as exc:
            cur_url, is_err, progressed = await _probe_after_nav_rpc_timeout(session, previous_url=previous_url)
            if progressed:
                return {"retried": retried, "recovered_from_rpc_timeout": True}
            if attempt == 0:
                clear_session_isolated_worlds(session)
                if not is_fast_mode(None):
                    await asyncio.sleep(0.35)
                continue
            raise ActionTimeoutError(
                f"Navigation to {redacted_req} timed out on Page.navigate"
                + (f" (landed on {redact_url(cur_url)})" if is_err else ""),
                code=ErrorCode.ACTION_TIMEOUT,
                details={
                    "requested_url": redacted_req,
                    "current_url": redact_url(cur_url),
                    "error_page": is_err,
                    "timed_out": True,
                    "committed": False,
                    "retried": True,
                },
            ) from exc

        nav_err = str(reply.get("errorText") or "").strip() if isinstance(reply, dict) else ""
        if not nav_err or nav_err == "net::ERR_ABORTED":
            return {"retried": retried, "recovered_from_rpc_timeout": False}
        if attempt == 0 and nav_err in _TRANSIENT_NAV_ERRORS:
            clear_session_isolated_worlds(session)
            if not is_fast_mode(None):
                await asyncio.sleep(0.35)
            continue
        raise ActionTimeoutError(
            f"Navigation to {redacted_req} failed: {nav_err}",
            code=ErrorCode.ACTION_TIMEOUT,
            details={
                "requested_url": redacted_req,
                "error_text": nav_err,
                "error_page": True,
                "timed_out": False,
                "retried": retried,
            },
        )
    return {"retried": True, "recovered_from_rpc_timeout": False}


async def open_and_navigate_new_tab(
    session: RawCdpSession,
    host: Any,
    url: str | None,
) -> tuple[str, str]:
    """Open a new tab and give it active-tab window bounds when unminimized (avoids outerWidth=0 without stealing focus)."""
    clean_url = str(url or "").strip()
    if not clean_url or is_blank_url(clean_url):
        tid = await session.open_tab(clean_url or "about:blank", background=True)
        return tid, ""
    vis = await host.async_get_window_visibility_state(session=session)
    if vis == "minimized":
        tid = await session.open_tab(clean_url, background=True)
        return tid, ""
    tid = await session.open_tab("about:blank", background=True)
    with suppress(Exception):
        await session.activate_tab()
    await wait_tab_bounds_ready(session)
    await session.navigate(clean_url)
    return tid, "about:blank"
