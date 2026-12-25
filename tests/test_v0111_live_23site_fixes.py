"""Regression tests for bugs uncovered during real Chrome 23-site verification."""

from __future__ import annotations

from typing import Any

import pytest

from oone_browser.action_probes import probe_scroll_state
from oone_browser.core.cdp_http import evaluate_session_isolated
from oone_browser.core.clock import FakeClock
from oone_browser.daemon_client import build_error_envelope_dict
from oone_browser.errors import ErrorCode
from oone_browser.models import (
    CommandResponse,
    ElementBounds,
    SnapshotElement,
    SnapshotPayload,
    ViewportMetrics,
)
from oone_browser.page_meta import read_raw_page_meta, wait_for_navigation_commit
from oone_browser.page_read import read_page_text
from oone_browser.service import BrowserService
from oone_browser.snapshot import _build_ax_elements
from oone_browser.snapshot_delta import compute_snapshot_delta


def test_sync_daemon_error_envelope_validates_against_command_response() -> None:
    payload, exit_code = build_error_envelope_dict(
        "click",
        "default",
        code=ErrorCode.DAEMON_UNAVAILABLE,
        message="uncertain reply",
        details={"retry_suppressed": True},
    )
    assert exit_code > 0
    parsed = CommandResponse.model_validate(payload)
    assert parsed.ok is False
    assert parsed.meta.ownership == "none"
    assert parsed.meta.visibility == "unknown"
    assert parsed.meta.elapsed_ms == 0


def test_snapshot_delta_no_changes_is_ultra_compact() -> None:
    vp = ViewportMetrics(width=1280, height=720)
    prev = SnapshotPayload(
        snapshot_id="snap_aaa111",
        target_id="tab1",
        url="https://example.com/",
        url_fingerprint="https://example.com/",
        title="Example",
        viewport=vp,
        element_count=0,
        captured_at_utc="2026-12-25T00:00:00+00:00",
        text="[page] Example | https://example.com/ | viewport=1280x720 tabs=1 elements=0",
        elements=[],
    )
    cur = prev.model_copy(update={"snapshot_id": "snap_bbb222"})
    meta, delta_text = compute_snapshot_delta(cur, prev)
    assert "[NO CHANGES]" in delta_text
    assert meta["mode"] == "delta"
    assert meta["unchanged_count"] == 0
    assert len(delta_text.encode("utf-8")) < len(prev.text.encode("utf-8"))


def test_snapshot_filters_full_viewport_inert_generic_backdrop() -> None:
    cands = [
        {
            "backend_id": 1,
            "frame_id": "f1",
            "role": "generic",
            "name": "Modal backdrop",
            "value": "",
            "description": "",
            "focusable": True,
            "disabled": False,
            "checked": None,
            "expanded": None,
        },
        {
            "backend_id": 2,
            "frame_id": "f1",
            "role": "button",
            "name": "Close",
            "value": "",
            "description": "",
            "focusable": True,
            "disabled": False,
            "checked": None,
            "expanded": None,
        },
    ]
    bounds = [
        ElementBounds(x=0, y=0, width=1280, height=767, center_x=640, center_y=383.5),
        ElementBounds(x=900, y=150, width=32, height=32, center_x=916, center_y=166),
    ]
    els, _ = _build_ax_elements(cands, bounds, include_offscreen=False, vp_w=1280, vp_h=767)
    assert [e.name for e in els] == ["Close"]


class _SeqIsolatedSession:
    def __init__(self, responses: list[Any], *, target_url: str = "https://example.com/") -> None:
        self.sid = "sid1"
        self.tab_id = "tab1"
        self.is_connected = True
        self._isolated_world_ids: dict[tuple[str, str], int] = {("sid1", "f1"): 7}
        self._responses = list(responses)
        self._target_url = target_url
        self.eval_calls = 0

    async def evaluate_isolated(self, expression: str, **_kwargs: Any) -> Any:
        _ = expression
        self.eval_calls += 1
        return self._responses.pop(0) if self._responses else None

    async def get_target_info(self, **_kwargs: Any) -> dict[str, Any]:
        return {"url": self._target_url, "title": "Example"}


async def test_top_frame_guard_retries_and_clears_stale_isolated_world() -> None:
    import json

    s_meta = _SeqIsolatedSession(
        [
            json.dumps({"url": "https://example.com/iframe", "title": "", "is_top": False, "ready_state": "complete"}),
            json.dumps({"url": "https://example.com/", "title": "Top", "is_top": True, "ready_state": "complete"}),
        ]
    )
    meta = await read_raw_page_meta(s_meta)  # type: ignore[arg-type]
    assert meta["title"] == "Top"
    assert s_meta.eval_calls == 2
    assert s_meta._isolated_world_ids == {}

    s_read = _SeqIsolatedSession(
        [
            json.dumps({"url": "about:blank", "title": "", "is_top": False, "text": "", "truncated": False}),
            json.dumps({"url": "https://example.com/", "title": "Top", "is_top": True, "text": "Hello", "truncated": False}),
        ]
    )
    rd = await read_page_text(s_read)  # type: ignore[arg-type]
    assert rd["text"] == "Hello"
    assert s_read.eval_calls == 2

    s_scroll = _SeqIsolatedSession(
        [
            json.dumps({"kind": "oone_scroll_state", "probed": True, "is_top": False, "window_scroll_y": 0}),
            json.dumps({"kind": "oone_scroll_state", "probed": True, "is_top": True, "window_scroll_y": 400}),
        ]
    )
    sc = await probe_scroll_state(s_scroll)  # type: ignore[arg-type]
    assert sc["window_scroll_y"] == 400
    assert s_scroll.eval_calls == 2


async def test_wait_for_navigation_commit_accepts_interactive_with_real_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    class _AdvancingClock(FakeClock):
        def monotonic(self) -> float:
            val = super().monotonic()
            self.advance(0.6)
            return val

    clk = _AdvancingClock()
    s = _SeqIsolatedSession(
        [json.dumps({"url": "https://example.com/slow", "title": "Slow", "is_top": True, "ready_state": "interactive"})] * 10
    )

    async def _no_sleep(_sec: float) -> None:
        return None

    monkeypatch.setattr("oone_browser.page_meta.asyncio.sleep", _no_sleep)
    res = await wait_for_navigation_commit(
        s,  # type: ignore[arg-type]
        expected_url="https://example.com/slow",
        previous_url="https://example.com/prev",
        timeout=10.0,
        clock=clk,
    )
    assert res["committed"] is True
    assert res["timed_out"] is False
    assert res["ready_state"] == "interactive"
    assert s._isolated_world_ids == {}


async def test_evaluate_session_isolated_retries_on_stale_context_exception() -> None:
    class _CtxSession:
        sid = "s1"
        _isolated_world_ids = {("s1", "f1"): 3}
        _main_world_fallback_used = False
        attempts = 0

        async def _ensure_isolated_context(self, **_kwargs: Any) -> int:
            return 3 if self.attempts == 0 else 4

        async def send(self, _method: str, _params: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
            self.attempts += 1
            if self.attempts == 1:
                return {"result": {"type": "object", "subtype": "error"}, "exceptionDetails": {"text": "Cannot find context with specified id"}}
            return {"result": {"type": "string", "value": "ok"}}

    sess = _CtxSession()
    val = await evaluate_session_isolated(sess, "'ok'")
    assert val == "ok"
    assert sess.attempts == 2


async def test_logs_populates_page_tab_and_window_counts(tmp_path: Any) -> None:
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    from oone_browser.paths import BrowserPaths

    class _FakeHost:
        async def async_get_window_visibility_state(self, **_kwargs: Any) -> str:
            return "visible_foreground"

    class _FakeSess:
        sid = "s1"
        events: list[dict[str, Any]] = []

        async def evaluate_isolated(self, *_args: Any, **_kwargs: Any) -> str:
            return '{"navigation":[],"resources":[],"visible_alerts":[]}'

        def consume_handled_dialogs(self) -> list[dict[str, Any]]:
            return []

        def consume_main_world_fallback_flag(self) -> bool:
            return False

    svc = BrowserService(paths=BrowserPaths(data_dir=tmp_path / "data"))

    @asynccontextmanager
    async def _attached(**_kwargs: Any):
        yield svc.get_store("default"), None, _FakeHost(), _FakeSess(), "managed"

    svc._sessions.attached_session = _attached  # type: ignore[method-assign]
    svc._sessions.collect_runtime_counts = AsyncMock(return_value=(2, 1))  # type: ignore[method-assign]
    resp = await svc.logs(profile="default", include_resources=False)
    assert resp.ok is True
    assert resp.meta.page_tab_count == 2
    assert resp.meta.window_count == 1
    assert resp.data["page_tab_count"] == 2
    assert resp.data["window_count"] == 1


def test_windows_e2e_browser_discovery_finds_installed_browser() -> None:
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent / "e2e"))
    import test_real_chrome_e2e as e2e_mod

    if sys.platform == "win32":
        # On Windows machines with Chrome/Edge installed, discovery must not silently return None.
        from oone_browser.core.window_host import find_browser_executable_info

        if find_browser_executable_info() is not None:
            assert e2e_mod._find_chromium_binary() is not None


def test_snapshot_delta_element_changed_still_has_page_delta_header() -> None:
    vp = ViewportMetrics(width=1280, height=720)
    el1 = SnapshotElement(ref="@e1", role="button", name="Go", bounds=ElementBounds(x=10, y=10, width=80, height=30, center_x=50, center_y=25))
    el2 = SnapshotElement(ref="@e1", role="button", name="Go", disabled=True, bounds=ElementBounds(x=10, y=10, width=80, height=30, center_x=50, center_y=25))
    prev = SnapshotPayload(
        snapshot_id="snap_1",
        target_id="tab1",
        url="https://example.com/",
        url_fingerprint="https://example.com/",
        title="Example",
        viewport=vp,
        element_count=1,
        captured_at_utc="2026-12-25T00:00:00+00:00",
        text="x",
        elements=[el1],
    )
    cur = prev.model_copy(update={"snapshot_id": "snap_2", "elements": [el2]})
    _, delta_text = compute_snapshot_delta(cur, prev)
    assert "[PAGE DELTA]" in delta_text
    assert "disabled" in delta_text


def test_snapshot_dom_close_icon_probe_handles_backdrop_wrapped_relative_card() -> None:
    from oone_browser.snapshot_dom import _DOM_SUPPLEMENT_JS_TEMPLATE

    assert "hasFullVpOverlayAncestor" in _DOM_SUPPLEMENT_JS_TEMPLATE
    assert "role') === 'presentation'" in _DOM_SUPPLEMENT_JS_TEMPLATE
    assert "bestCard" in _DOM_SUPPLEMENT_JS_TEMPLATE
