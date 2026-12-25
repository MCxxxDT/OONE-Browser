"""Regression tests for v0.11.1 live-verified bugs: MCP stdio loop, manual JS dialog teardown, download GUID metadata."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from oone_browser.core.clock import FakeClock
from oone_browser.core.transport import RawCdpSession
from oone_browser.file_transfer import wait_for_download_on_session
from oone_browser.paths import BrowserPaths


async def test_cli_mcp_uses_async_stdio_without_nested_event_loop() -> None:
    """`oone-browser mcp --transport stdio` must await `run_mcp_stdio_async`, never call sync `server.run()`."""
    from oone_browser.cli import execute_cli_args

    called = AsyncMock(return_value=None)
    with patch("oone_browser.mcp_server.run_mcp_stdio_async", called):
        resp, code = await execute_cli_args(["mcp", "--transport", "stdio"])
    assert code == 0
    assert resp.ok is True
    assert resp.command == "mcp"
    called.assert_awaited_once()


async def test_release_page_domain_skips_disable_while_js_dialog_open() -> None:
    sess = RawCdpSession("http://127.0.0.1:9999")
    sess._ws = object()  # type: ignore[assignment]
    sess.sid = "s1"
    sess._page_refcount = 1
    sess._active_dialog = {"type": "alert", "message": "hi", "session_id": "s1"}
    sent: list[str] = []

    async def _fake_send(method: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        sent.append(method)
        return {}

    sess.send = _fake_send  # type: ignore[method-assign]
    await sess.release_page_domain()
    assert sent == []
    assert sess._page_refcount == 1


async def test_guard_active_js_dialog_keeps_state_on_timeout() -> None:
    sess = RawCdpSession("http://127.0.0.1:9999")
    sess._dialog_policy = "dismiss"
    dialog = {"type": "alert", "message": "blocked", "session_id": "s1"}
    sess._active_dialog = dialog

    async def _timeout_send(method: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        raise TimeoutError("timed out")

    sess.send = _timeout_send  # type: ignore[method-assign]
    await sess._guard_active_js_dialog("Accessibility.getFullAXTree", "s1")
    assert sess._active_dialog is dialog


async def test_wait_for_download_preseeds_filename_from_prior_events(tmp_path: Path) -> None:
    paths = BrowserPaths(data_dir=tmp_path / "data")
    dl_dir = paths.downloads_dir("rt")
    dl_dir.mkdir(parents=True, exist_ok=True)
    guid = "11112222-3333-4444-5555-666677778888"
    (dl_dir / guid).write_bytes(b"png-bytes")

    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    await queue.put({"method": "Browser.downloadProgress", "params": {"guid": guid, "state": "completed", "receivedBytes": 9}})

    class _FakeSess:
        events = [
            {
                "method": "Browser.downloadWillBegin",
                "params": {
                    "guid": guid,
                    "suggestedFilename": "sample_image.png",
                    "url": "https://example.com/files/sample_image.png",
                },
            }
        ]

        async def send(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            return {}

        def subscribe_events(self, **_kwargs: Any):
            return queue, lambda: None

    res = await wait_for_download_on_session(_FakeSess(), paths, "rt", timeout=2.0, clock=FakeClock())
    assert res["completed"] is True
    assert res["suggested_filename"] == "sample_image.png"
    assert res["path"].endswith("sample_image.png")
    assert res["url"] == "https://example.com/files/sample_image.png"
    assert (dl_dir / "sample_image.png").is_file()
