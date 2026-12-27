"""Zero-Runtime.enable read-only network & page diagnostic log summary collector.

Strictly upholds `FORBIDDEN_CDP_METHODS` (never calls `Runtime.enable`, `Console.enable`,
`Log.enable`, or `Debugger.enable`) and redacts all URLs, headers, and visible alert text.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
import json
from typing import Any

from .core.clock import Clock, DEFAULT_CLOCK
from .core.redaction import redact_text, redact_url
from .core.transport import RawCdpSession
from .errors import InvalidArgsError

_PAGE_DIAGNOSTICS_JS = r"""
(() => {
  const navEntries = (performance && performance.getEntriesByType)
    ? performance.getEntriesByType('navigation').slice(0, 2).map((e) => ({
        name: String(e.name || ''),
        type: String(e.type || ''),
        status: Number(e.responseStatus || 0) > 0 ? Number(e.responseStatus) : null,
        duration_ms: Math.round(Number(e.duration || 0)),
        dom_interactive_ms: Math.round(Number(e.domInteractive || 0))
      }))
    : [];
  const resEntries = (performance && performance.getEntriesByType)
    ? performance.getEntriesByType('resource').slice(-80).map((e) => ({
        url: String(e.name || ''),
        initiator: String(e.initiatorType || ''),
        status: Number(e.responseStatus || 0) > 0 ? Number(e.responseStatus) : null,
        transfer_bytes: Number(e.transferSize || 0),
        duration_ms: Math.round(Number(e.duration || 0))
      }))
    : [];
  const alerts = [];
  const alertEls = document.querySelectorAll('[role="alert"], [role="alertdialog"], .alert-danger, .alert-error, [aria-live="assertive"]');
  const HEADING_TAGS = new Set(['H1', 'H2', 'H3', 'H4', 'H5', 'H6']);
  for (let i = 0; i < Math.min(alertEls.length, 20); i++) {
    const el = alertEls[i];
    if (HEADING_TAGS.has(el.tagName) && el.getAttribute('role') !== 'alert') continue;
    const st = window.getComputedStyle(el);
    if (!st || st.display === 'none' || st.visibility === 'hidden') continue;
    const op = parseFloat(st.opacity || '1');
    if (!Number.isNaN(op) && op < 0.05) continue;
    const txt = String(el.textContent || '').replace(/\s+/g, ' ').trim();
    if (txt) alerts.push(txt.slice(0, 160));
  }
  return JSON.stringify({
    kind: 'oone_page_diagnostics',
    current_url: String(location.href || ''),
    ready_state: String(document.readyState || ''),
    navigation: navEntries,
    resources: resEntries,
    visible_alerts: alerts
  });
})()
"""


def _parse_network_event(ev: dict[str, Any]) -> dict[str, Any] | None:
    method = str(ev.get("method") or "")
    params = ev.get("params") if isinstance(ev.get("params"), dict) else {}
    req_id = str(params.get("requestId") or "")

    if method == "Network.responseReceived":
        resp = params.get("response") if isinstance(params.get("response"), dict) else {}
        return {
            "kind": "response",
            "request_id": req_id,
            "url": redact_url(str(resp.get("url") or "")),
            "status": int(resp.get("status") or 0),
            "status_text": redact_text(str(resp.get("statusText") or ""))[:60],
            "mime_type": str(resp.get("mimeType") or ""),
            "resource_type": str(params.get("type") or ""),
        }
    if method == "Network.loadingFailed":
        return {
            "kind": "failed",
            "request_id": req_id,
            "url": "",
            "status": 0,
            "error_text": redact_text(str(params.get("errorText") or ""))[:120],
            "canceled": bool(params.get("canceled")),
            "blocked_reason": str(params.get("blockedReason") or ""),
            "resource_type": str(params.get("type") or ""),
        }
    if method == "Network.requestWillBeSent":
        req = params.get("request") if isinstance(params.get("request"), dict) else {}
        return {
            "kind": "request",
            "request_id": req_id,
            "method": str(req.get("method") or "GET"),
            "url": redact_url(str(req.get("url") or "")),
            "resource_type": str(params.get("type") or ""),
        }
    return None


def _normalize_perf_status(raw: Any) -> tuple[int | None, bool]:
    st = int(raw or 0)
    return (st, True) if st > 0 else (None, False)


def _parse_csv_tokens(raw: str) -> tuple[str, ...]:
    return tuple(tok.strip().lower() for tok in str(raw or "").split(",") if tok.strip())


def _expand_initiator_tokens(raw: str) -> tuple[str, ...]:
    """Normalize `--initiator` aliases so `xhr` matches Chrome's `xmlhttprequest` initiatorType too."""
    tokens = list(_parse_csv_tokens(raw))
    if "xhr" in tokens and "xmlhttprequest" not in tokens:
        tokens.append("xmlhttprequest")
    elif "xmlhttprequest" in tokens and "xhr" not in tokens:
        tokens.append("xhr")
    return tuple(tokens)


def _url_excluded(url: str, exclude_tokens: tuple[str, ...]) -> bool:
    if not exclude_tokens:
        return False
    low = url.lower()
    return any(tok in low for tok in exclude_tokens)


async def _collect_isolated_diagnostics(
    session: RawCdpSession,
    *,
    filter_sub: str,
    min_status: int,
    initiators: tuple[str, ...] = (),
    exclude_urls: tuple[str, ...] = (),
    timeout: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], str]:
    perf_resources: list[dict[str, Any]] = []
    navigation_timing: list[dict[str, Any]] = []
    visible_alerts: list[str] = []
    current_url = ""
    with suppress(Exception):
        raw = await session.evaluate_isolated(_PAGE_DIAGNOSTICS_JS, await_promise=False, timeout=timeout)
        if not isinstance(raw, str) or not raw.startswith("{"):
            return navigation_timing, perf_resources, visible_alerts, current_url
        diag = json.loads(raw)
        if not isinstance(diag, dict) or diag.get("kind") != "oone_page_diagnostics":
            return navigation_timing, perf_resources, visible_alerts, current_url
        current_url = redact_url(str(diag.get("current_url") or ""))
        for item in diag.get("navigation") or ():
            if not isinstance(item, dict):
                continue
            nav_status, nav_known = _normalize_perf_status(item.get("status"))
            navigation_timing.append(
                {
                    "url": redact_url(str(item.get("name") or "")),
                    "type": str(item.get("type") or ""),
                    "status": nav_status,
                    "status_known": nav_known,
                    "duration_ms": int(item.get("duration_ms") or 0),
                    "dom_interactive_ms": int(item.get("dom_interactive_ms") or 0),
                }
            )
        for item in diag.get("resources") or ():
            if not isinstance(item, dict):
                continue
            u = redact_url(str(item.get("url") or ""))
            init_type = str(item.get("initiator") or "").lower()
            res_status, res_known = _normalize_perf_status(item.get("status"))
            if (
                (filter_sub and filter_sub not in u.lower())
                or _url_excluded(u, exclude_urls)
                or (initiators and init_type not in initiators)
                or (min_status > 0 and (res_status or 0) < min_status)
            ):
                continue
            perf_resources.append(
                {
                    "url": u,
                    "initiator": str(item.get("initiator") or ""),
                    "status": res_status,
                    "status_known": res_known,
                    "transfer_bytes": int(item.get("transfer_bytes") or 0),
                    "duration_ms": int(item.get("duration_ms") or 0),
                }
            )
        visible_alerts = [
            txt[:160]
            for al in (diag.get("visible_alerts") or ())
            if (txt := redact_text(str(al or "").strip()))
        ]
    return navigation_timing, perf_resources, visible_alerts, current_url


async def _listen_network_events(
    session: RawCdpSession,
    *,
    listen_seconds: float,
    clk: Clock,
    on_event: Any,
) -> None:
    queue, unsubscribe = session.subscribe_events(maxsize=512)
    await session.retain_network_domain()
    deadline = float(clk.monotonic()) + float(listen_seconds)
    wall_elapsed = 0.0
    try:
        while float(clk.monotonic()) < deadline and wall_elapsed < float(listen_seconds):
            step = min(0.2, max(0.05, float(listen_seconds) - wall_elapsed))
            before_mono = float(clk.monotonic())
            try:
                ev = await asyncio.wait_for(queue.get(), timeout=step)
            except TimeoutError:
                if float(clk.monotonic()) <= before_mono:
                    wall_elapsed += step
                continue
            on_event(ev)
    finally:
        unsubscribe()
        with suppress(Exception):
            await session.release_network_domain()


async def collect_page_logs(
    session: RawCdpSession,
    *,
    listen_seconds: float = 0.0,
    url_contains: str = "",
    exclude_url: str = "",
    initiator: str = "",
    status_min: int = 0,
    limit: int = 50,
    include_resources: bool = True,
    timeout: float = 5.0,
    clock: Clock | None = None,
) -> dict[str, Any]:
    """Collect redacted network events, failed requests, resource timings, and visible error banners."""
    if limit <= 0 or limit > 500:
        raise InvalidArgsError(f"limit must be between 1 and 500, got {limit}")
    if listen_seconds < 0 or listen_seconds > 60:
        raise InvalidArgsError(f"listen_seconds must be between 0 and 60, got {listen_seconds}")

    clk = clock or DEFAULT_CLOCK
    filter_sub = str(url_contains or "").strip().lower()
    exclude_tokens = _parse_csv_tokens(exclude_url)
    initiator_tokens = _expand_initiator_tokens(initiator)
    min_status = max(0, int(status_min))

    req_urls: dict[str, str] = {}
    network_events: list[dict[str, Any]] = []
    failed_requests: list[dict[str, Any]] = []

    def _ingest_raw(ev: dict[str, Any]) -> None:
        parsed = _parse_network_event(ev)
        if parsed is None:
            return
        rid = parsed.get("request_id") or ""
        if parsed["kind"] == "request":
            if rid and parsed.get("url"):
                req_urls[rid] = str(parsed["url"])
            return
        if parsed["kind"] == "failed":
            if not parsed.get("url") and rid in req_urls:
                parsed["url"] = req_urls[rid]
            u_fail = str(parsed.get("url") or "")
            if (not filter_sub or filter_sub in u_fail.lower()) and not _url_excluded(u_fail, exclude_tokens):
                failed_requests.append(parsed)
            return
        u_resp = str(parsed.get("url") or "")
        rtype = str(parsed.get("resource_type") or "").lower()
        if (
            (filter_sub and filter_sub not in u_resp.lower())
            or _url_excluded(u_resp, exclude_tokens)
            or (initiator_tokens and rtype not in initiator_tokens)
            or (min_status > 0 and int(parsed.get("status") or 0) < min_status)
        ):
            return
        network_events.append(parsed)

    for buffered_ev in session.events:
        _ingest_raw(buffered_ev)

    if listen_seconds > 0:
        await _listen_network_events(session, listen_seconds=listen_seconds, clk=clk, on_event=_ingest_raw)

    navigation_timing: list[dict[str, Any]] = []
    perf_resources: list[dict[str, Any]] = []
    visible_alerts: list[str] = []
    current_url = ""
    if include_resources:
        navigation_timing, perf_resources, visible_alerts, current_url = await _collect_isolated_diagnostics(
            session,
            filter_sub=filter_sub,
            min_status=min_status,
            initiators=initiator_tokens,
            exclude_urls=exclude_tokens,
            timeout=min(3.0, timeout),
        )

    nav_url = str(navigation_timing[0].get("url") or "") if navigation_timing else ""
    spa_route_changed = bool(current_url and nav_url and current_url != nav_url)
    truncated = len(network_events) > limit or len(perf_resources) > limit or len(failed_requests) > limit
    return {
        "zero_runtime_enable": True,
        "current_url": current_url,
        "spa_route_changed": spa_route_changed,
        "console_capture_note": "Console.enable/Log.enable/Runtime.enable are strictly blocked by anti-detection guardrails; surfacing HTTP/network failures, performance resources, and visible alert banners.",
        "network_events": network_events[-limit:],
        "failed_requests": failed_requests[-limit:],
        "performance_resources": perf_resources[-limit:],
        "navigation_timing": navigation_timing,
        "visible_alerts": visible_alerts[:20],
        "counts": {
            "network_events": len(network_events),
            "failed_requests": len(failed_requests),
            "performance_resources": len(perf_resources),
            "visible_alerts": len(visible_alerts),
        },
        "truncated": truncated,
    }
