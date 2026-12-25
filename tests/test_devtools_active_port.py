"""Offline tests for DevToolsActivePort fallback when `/json/version` returns HTTP 404."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import httpx

from oone_browser.core.cdp_http import discover_cdp_version, discover_devtools_active_port_ws_url


def test_discover_devtools_active_port_matches_exact_port(tmp_path: Path) -> None:
    dt = tmp_path / "DevToolsActivePort"
    dt.write_text("9222\n/devtools/browser/abc-123\n", encoding="utf-8")

    with patch("oone_browser.core.cdp_http._is_loopback_port_listening", return_value=True):
        assert (
            discover_devtools_active_port_ws_url(9222, candidate_paths=[dt])
            == "ws://127.0.0.1:9222/devtools/browser/abc-123"
        )
        assert discover_devtools_active_port_ws_url(9333, candidate_paths=[dt]) is None

    with patch("oone_browser.core.cdp_http._is_loopback_port_listening", return_value=False):
        assert discover_devtools_active_port_ws_url(9222, candidate_paths=[dt]) is None


def test_discover_devtools_active_port_rejects_bad_ws_path(tmp_path: Path) -> None:
    dt = tmp_path / "DevToolsActivePort"
    dt.write_text("9222\n/evil/path\n", encoding="utf-8")
    assert discover_devtools_active_port_ws_url(9222, candidate_paths=[dt], check_socket=False) is None


async def test_discover_cdp_version_falls_back_on_404() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, request=request)

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        with patch(
            "oone_browser.core.cdp_http.discover_devtools_active_port_ws_url",
            return_value="ws://127.0.0.1:9222/devtools/browser/xyz-999",
        ):
            ver = await discover_cdp_version("http://127.0.0.1:9222", http_client=client)
    assert ver["webSocketDebuggerUrl"] == "ws://127.0.0.1:9222/devtools/browser/xyz-999"
    assert ver["source"] == "devtools_active_port"


async def test_discover_cdp_version_does_not_fallback_for_non_loopback() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, request=request)

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        with patch(
            "oone_browser.core.cdp_http.discover_devtools_active_port_ws_url",
            return_value="ws://127.0.0.1:9222/devtools/browser/should-not-use",
        ) as mocked:
            try:
                await discover_cdp_version("http://10.0.0.5:9222", http_client=client)
                raise AssertionError("Expected BrowserConnectionError")
            except Exception as exc:
                assert "404" in str(exc)
            mocked.assert_not_called()
