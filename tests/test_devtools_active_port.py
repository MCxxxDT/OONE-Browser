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


async def test_discover_cdp_version_does_not_fallback_for_non_loopback(monkeypatch) -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, request=request)

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        with patch(
            "oone_browser.core.cdp_http.discover_devtools_active_port_ws_url",
            return_value="ws://127.0.0.1:9222/devtools/browser/should-not-use",
        ) as mocked:
            # Default: non-loopback CDP endpoints are blocked before any HTTP request or local fallback.
            try:
                await discover_cdp_version("http://10.0.0.5:9222", http_client=client)
                raise AssertionError("Expected BrowserConnectionError")
            except Exception as exc:
                assert "non-loopback" in str(exc)
            mocked.assert_not_called()

            # Explicit opt-in still refuses falling back to local DevToolsActivePort on remote 404.
            monkeypatch.setenv("OONE_BROWSER_ALLOW_REMOTE_CDP", "1")
            try:
                await discover_cdp_version("http://10.0.0.5:9222", http_client=client)
                raise AssertionError("Expected BrowserConnectionError")
            except Exception as exc:
                assert "404" in str(exc)
            mocked.assert_not_called()


async def test_warm_attach_lifecycle_opens_single_websocket(
    isolated_paths: Path,
    fake_clock,
    cdp_hub,
    fake_browser,
) -> None:
    from oone_browser.service import BrowserService

    ws_open_count = 0
    orig_ws_factory = cdp_hub.ws_factory

    async def counting_ws_factory(ws_url: str, timeout: float):
        nonlocal ws_open_count
        ws_open_count += 1
        return await orig_ws_factory(ws_url, timeout)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=counting_ws_factory,
            http_client=client,
            probe_ports=(9222,),
            keep_warm_sessions=True,
        )
        try:
            r_start = await svc.start(attach_only=True, port=9222)
            assert r_start.ok is True
            assert ws_open_count == 1

            r_status = await svc.status()
            r_tabs = await svc.tabs()
            assert r_status.ok is True and r_tabs.ok is True
            first_tid = r_tabs.data["tabs"][0]["target_id"]
            r_sel = await svc.select_tab(first_tid)
            r_nav = await svc.navigate("https://example.invalid/after")
            r_snap = await svc.snapshot()
            r_show = await svc.show()
            assert all(r.ok for r in (r_sel, r_nav, r_snap, r_show))
            assert ws_open_count == 1

            # Detaching an external browser must not open a second WebSocket.
            r_stop = await svc.stop()
            assert r_stop.ok is True
            assert r_stop.data["closed"] is False
            assert r_stop.data["detached"] is True
            assert ws_open_count == 1
        finally:
            await svc.close()


async def test_warm_stop_external_without_cached_session_skips_connect(
    isolated_paths: Path,
    fake_clock,
    cdp_hub,
) -> None:
    from oone_browser.service import BrowserService

    ws_open_count = 0
    orig_ws_factory = cdp_hub.ws_factory

    async def counting_ws_factory(ws_url: str, timeout: float):
        nonlocal ws_open_count
        ws_open_count += 1
        return await orig_ws_factory(ws_url, timeout)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=counting_ws_factory,
            http_client=client,
            probe_ports=(9222,),
            keep_warm_sessions=True,
        )
        try:
            store = svc._sessions.make_store("default")
            store.update_session(cdp_http="http://127.0.0.1:9222", cdp_port=9222, ownership="external")
            r_stop = await svc.stop()
            assert r_stop.ok is True
            assert r_stop.data["closed"] is False
            assert r_stop.data["detached"] is True
            assert ws_open_count == 0
        finally:
            await svc.close()


async def test_warm_status_before_snapshot_reuses_transport(
    isolated_paths: Path,
    fake_clock,
    cdp_hub,
    fake_browser,
) -> None:
    from oone_browser.service import BrowserService

    ws_open_count = 0
    orig_ws_factory = cdp_hub.ws_factory

    async def counting_ws_factory(ws_url: str, timeout: float):
        nonlocal ws_open_count
        ws_open_count += 1
        return await orig_ws_factory(ws_url, timeout)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=counting_ws_factory,
            http_client=client,
            probe_ports=(9222,),
            keep_warm_sessions=True,
        )
        try:
            r_status = await svc.status(port=9222)
            assert r_status.ok is True
            assert r_status.data["running"] is True
            assert ws_open_count == 1
            store = svc._sessions.make_store("default")
            store.update_session(cdp_http="http://127.0.0.1:9222", cdp_port=9222, ownership="external")
            r_snap = await svc.snapshot()
            assert r_snap.ok is True
            assert ws_open_count == 1
        finally:
            await svc.close()


async def test_warm_tab_close_and_vanished_tab_preserve_single_browser_websocket(
    isolated_paths: Path,
    fake_clock,
    cdp_hub,
    fake_browser,
) -> None:
    """Closing tabs, vanished active tabs, or mid-command stale-tab errors must NOT reconnect the browser WS."""
    from oone_browser.errors import ErrorCode, OoneBrowserError
    from oone_browser.service import BrowserService

    ws_open_count = 0
    orig_ws_factory = cdp_hub.ws_factory

    async def counting_ws_factory(ws_url: str, timeout: float):
        nonlocal ws_open_count
        ws_open_count += 1
        return await orig_ws_factory(ws_url, timeout)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=counting_ws_factory,
            http_client=client,
            probe_ports=(9222,),
            keep_warm_sessions=True,
        )
        try:
            assert (await svc.start(attach_only=True, port=9222)).ok is True
            assert ws_open_count == 1

            # 1. Open a 2nd tab, close it while it is the active warm tab -> WS stays open, next snapshot reuses it!
            r_nav2 = await svc.navigate("https://example.invalid/tab2", new_tab=True, allow_url_new_tab=True)
            assert r_nav2.ok is True
            tab2_id = str(r_nav2.data["target_id"])
            r_close = await svc.close_tab(tab2_id)
            assert r_close.ok is True and r_close.data["closed"] is True
            assert ws_open_count == 1

            r_snap1 = await svc.snapshot()
            assert r_snap1.ok is True
            assert ws_open_count == 1

            # 2. Simulate user closing the bound tab directly in Chrome (active_target_id no longer exists).
            store = svc._sessions.make_store("default")
            store.update_session(
                cdp_http="http://127.0.0.1:9222",
                cdp_port=9222,
                ownership="external",
                active_target_id="vanished-tab-999",
            )
            r_snap2 = await svc.snapshot()
            assert r_snap2.ok is True
            assert ws_open_count == 1

            # 3. Mid-command stale target session error keeps the live browser WS intact and only resets tab binding.
            try:
                async with svc._sessions.attached_session(profile="default"):
                    raise OoneBrowserError(ErrorCode.CDP_CONNECTION_FAILED, "Session with given id not found")
            except OoneBrowserError:
                pass
            assert "default" in svc._sessions._warm_sessions
            r_snap3 = await svc.snapshot()
            assert r_snap3.ok is True
            assert ws_open_count == 1
        finally:
            await svc.close()


async def test_devtools_active_port_auto_starts_daemon_and_respects_opt_out(
    isolated_paths: Path,
    monkeypatch,
) -> None:
    """CLI auto-starts warm daemon for Chrome 136+ DevToolsActivePort (even with skip_daemon=True) unless --no-daemon."""
    from oone_browser.cli import _execute_parsed_args, build_parser
    from oone_browser.daemon import target_uses_devtools_active_port
    from oone_browser.models import CommandResponse

    # 1. Detection precision: only Chrome 136+ DevToolsActivePort triggers True; managed / classic HTTP / non-CDP stay False.
    async def _fake_discover_active(cdp_http: str, **_kw):
        return {"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/abc", "source": "devtools_active_port"}

    async def _fake_discover_http(cdp_http: str, **_kw):
        return {"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/abc"}

    with (
        patch("oone_browser.core.cdp_http.discover_devtools_active_port_ws_url", return_value="ws://127.0.0.1:9222/devtools/browser/abc"),
        patch("oone_browser.core.cdp_http.discover_cdp_version", side_effect=_fake_discover_active),
    ):
        assert await target_uses_devtools_active_port(isolated_paths, "default", method="start", params={"attach_only": True}) is True
        assert await target_uses_devtools_active_port(isolated_paths, "default", method="start", params={"managed_only": True}) is False
        assert await target_uses_devtools_active_port(isolated_paths, "default", method="stop", params={}) is False
        assert await target_uses_devtools_active_port(isolated_paths, "default", method="status", params={}) is False
        assert await target_uses_devtools_active_port(isolated_paths, "default", method="status", params={"port": 9222}) is True

    with (
        patch("oone_browser.core.cdp_http.discover_devtools_active_port_ws_url", return_value="ws://127.0.0.1:9222/devtools/browser/abc"),
        patch("oone_browser.core.cdp_http.discover_cdp_version", side_effect=_fake_discover_http),
    ):
        assert await target_uses_devtools_active_port(isolated_paths, "default", method="start", params={"attach_only": True}) is False

    # 2. CLI path (with skip_daemon=True, matching main() after initial sync miss) auto-ensures daemon & forwards.
    parser = build_parser()
    args = parser.parse_args(["--data-dir", str(isolated_paths.root), "start", "--attach"])
    forward_calls: list[str] = []

    async def _fake_forward(_paths, _prof, method, _params, *, timeout):
        forward_calls.append(method)
        return CommandResponse(ok=True, command="start", profile="default", data={"via": "auto_daemon"})

    with (
        patch("oone_browser.daemon.maybe_ensure_daemon_for_active_port", return_value=True) as mocked_auto,
        patch("oone_browser.cli._try_daemon_forward", side_effect=_fake_forward),
    ):
        resp, code = await _execute_parsed_args(args, skip_daemon=True)
    assert code == 0 and resp.ok is True
    assert resp.data == {"via": "auto_daemon"}
    mocked_auto.assert_awaited_once()
    assert forward_calls == ["start"]

    # 3. Explicit --no-daemon bypasses auto-daemon completely.
    args_no_daemon = parser.parse_args(["--data-dir", str(isolated_paths.root), "--no-daemon", "status"])
    with patch("oone_browser.daemon.maybe_ensure_daemon_for_active_port") as mocked_no_daemon:
        resp2, code2 = await _execute_parsed_args(args_no_daemon, skip_daemon=True)
    assert code2 == 0 and resp2.ok is True
    mocked_no_daemon.assert_not_called()
