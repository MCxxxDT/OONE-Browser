"""Phase 2 offline tests: local async script runner (`oone-browser run`) & offscreen `@eN` auto-scroll."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from oone_browser.actions import ActionExecutor
from oone_browser.cli import execute_cli_args
from oone_browser.errors import ErrorCode, TargetNotFoundError
from oone_browser.models import (
    CommandResponse,
    ElementBounds,
    ErrorPayload,
    SnapshotElement,
    SnapshotPayload,
)
from oone_browser.paths import BrowserPaths
from oone_browser.service import BrowserService


class _FakeScriptService:
    """Minimal warm BrowserService double exercising PageHandle & BrowserHandle end-to-end."""

    def __init__(self, *, pause_on_click: bool = False) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.pause_on_click = pause_on_click
        self.closed = False

    async def close(self) -> None:
        self.closed = True

    async def navigate(self, url: str, **kwargs: Any) -> CommandResponse:
        self.calls.append(("navigate", {"url": url, **kwargs}))
        return CommandResponse(
            ok=True,
            command="navigate",
            profile=kwargs.get("profile", "default"),
            data={"url": url, "target_id": "TAB1234567890", "status": "ok"},
        )

    async def read(self, **kwargs: Any) -> CommandResponse:
        self.calls.append(("read", kwargs))
        return CommandResponse(
            ok=True,
            command="read",
            profile=kwargs.get("profile", "default"),
            data={"url": "https://example.test/p1", "text": "Hello OONE Run"},
        )

    async def click(self, **kwargs: Any) -> CommandResponse:
        self.calls.append(("click", kwargs))
        if self.pause_on_click:
            return CommandResponse(
                ok=False,
                command="click",
                profile=kwargs.get("profile", "default"),
                error=ErrorPayload(
                    code=ErrorCode.EXECUTION_PAUSED.value,
                    message="Paused by user double-ESC",
                    recoverable=True,
                ),
            )
        return CommandResponse(
            ok=True,
            command="click",
            profile=kwargs.get("profile", "default"),
            data={"x": 120.0, "y": 240.0, "ref": kwargs.get("ref")},
        )

    async def type_text(self, **kwargs: Any) -> CommandResponse:
        self.calls.append(("type_text", kwargs))
        return CommandResponse(
            ok=True,
            command="type",
            profile=kwargs.get("profile", "default"),
            data={"chars": len(str(kwargs.get("text") or "")), "cleared": bool(kwargs.get("clear_first"))},
        )

    async def space_start(self, name: str, **kwargs: Any) -> CommandResponse:
        self.calls.append(("space_start", {"name": name, **kwargs}))
        return CommandResponse(
            ok=True,
            command="space_start",
            profile=kwargs.get("profile", "default"),
            data={
                "space": name,
                "cdp_http": "http://127.0.0.1:9333",
                "cdp_port": 9333,
                "target_id": f"TAB_{name.upper()}",
            },
        )

    async def status(self, **kwargs: Any) -> CommandResponse:
        self.calls.append(("status", kwargs))
        return CommandResponse(
            ok=True,
            command="status",
            profile=kwargs.get("profile", "default"),
            data={
                "running": True,
                "control_status": "running",
                "target_id": kwargs.get("target_id") or "TAB1234567890",
                "title": "Demo Page",
                "url": "https://example.test/p1",
                "page_tab_count": 2,
            },
        )


@pytest.mark.asyncio
async def test_run_top_level_await_buffered_output_and_trailing_status(tmp_path: Path) -> None:
    svc = _FakeScriptService()
    code = (
        'await page.goto("https://example.test/p1")\n'
        'txt = (await page.read())["text"]\n'
        'await page.fill("@e3", "42")\n'
        'await page.click("@e4")\n'
        'print("RESULT:", txt)\n'
    )
    resp, exit_code = await execute_cli_args(
        ["--data-dir", str(tmp_path), "run", "-e", code],
        service=svc,  # type: ignore[arg-type]
    )
    assert exit_code == 0
    assert resp.ok is True
    assert resp.data["stdout"] == "RESULT: Hello OONE Run"
    assert resp.data["status_line"] == '[oone profile=default ready: tab=TAB12345 "Demo Page" (tabs=2) | https://example.test/p1]'
    assert resp.data["output"].splitlines() == [
        "RESULT: Hello OONE Run",
        '[oone profile=default ready: tab=TAB12345 "Demo Page" (tabs=2) | https://example.test/p1]',
    ]
    call_names = [name for name, _ in svc.calls]
    assert call_names == ["navigate", "read", "type_text", "click", "status"]
    assert svc.calls[2][1]["clear_first"] is True
    assert svc.calls[2][1]["ref"] == "@e3"
    assert svc.calls[3][1]["ref"] == "@e4"


@pytest.mark.asyncio
async def test_run_hard_stops_on_pause_and_drops_buffered_noise(tmp_path: Path) -> None:
    svc = _FakeScriptService(pause_on_click=True)
    code = (
        'print("noisy step 1")\n'
        'await page.click("@e1")\n'
        'print("should never run")\n'
    )
    resp, exit_code = await execute_cli_args(
        ["--data-dir", str(tmp_path), "run", "-e", code],
        service=svc,  # type: ignore[arg-type]
    )
    assert exit_code == 13
    assert resp.ok is False
    assert resp.error is not None and resp.error.code == ErrorCode.EXECUTION_PAUSED.value
    assert resp.data["hard_stopped"] is True
    assert "noisy step 1" not in resp.data["output"]
    assert "should never run" not in resp.data["output"]
    assert "EXECUTION_PAUSED" in resp.data["output"]


@pytest.mark.asyncio
async def test_run_syntax_error_reports_exact_user_line_number(tmp_path: Path) -> None:
    svc = _FakeScriptService()
    script_file = tmp_path / "broken.py"
    script_file.write_text("x = 1\ny = 2\nif True print('oops')\n", encoding="utf-8")

    resp, exit_code = await execute_cli_args(
        ["--data-dir", str(tmp_path), "run", str(script_file)],
        service=svc,  # type: ignore[arg-type]
    )
    assert exit_code == 2
    assert resp.ok is False
    assert resp.data["lineno"] == 3
    assert ":3:" in resp.data["output"]


@pytest.mark.asyncio
async def test_run_supports_space_flag_and_browser_space_handle(tmp_path: Path) -> None:
    svc = _FakeScriptService()
    code = (
        'pdd = await browser.space("pdd", url="https://mms.pinduoduo.com")\n'
        'await pdd.click("@e9")\n'
        'print("PDD_PROFILE:", pdd.profile)\n'
    )
    resp, exit_code = await execute_cli_args(
        ["--data-dir", str(tmp_path), "--space", "boss", "run", "-"],
        service=svc,  # type: ignore[arg-type]
        stdin_text=code,
    )
    assert exit_code == 0
    assert "PDD_PROFILE: default__space__pdd" in resp.data["stdout"]
    assert "space=boss" in resp.data["status_line"]
    # Ensure click went to pdd space profile and space_start used host profile "default".
    space_start_kw = next(kw for name, kw in svc.calls if name == "space_start")
    assert space_start_kw["profile"] == "default"
    click_kw = next(kw for name, kw in svc.calls if name == "click")
    assert click_kw["profile"] == "default__space__pdd"
    assert click_kw["target_id"] == "TAB_PDD"


class _FakeScrollableSession:
    """Fake RawCdpSession whose viewport scroll moves realistically on CDP mouseWheel events."""

    def __init__(self, *, initial_elem_doc_y: float, max_scroll_y: float = 2000.0) -> None:
        self.sid = "SID-1"
        self.tab_id = "TAB-1"
        self.is_connected = True
        self.is_focus_emulation_active = True
        self.cursor_pos: tuple[float, float] | None = (200.0, 200.0)
        self.scroll_y = 0.0
        self.max_scroll_y = max_scroll_y
        self.elem_doc_y = initial_elem_doc_y
        self.vp_w = 1280.0
        self.vp_h = 720.0
        self.wheel_deltas: list[float] = []
        self.clicked_points: list[tuple[float, float]] = []
        self.methods_called: list[str] = []

    def consume_handled_dialogs(self) -> list[dict[str, Any]]:
        return []

    def consume_main_world_fallback_flag(self) -> bool:
        return False

    async def get_page_targets(self) -> list[dict[str, Any]]:
        return [{"targetId": self.tab_id, "type": "page", "url": "https://example.test/long"}]

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        _ = (session_id, timeout)
        params = params or {}
        self.methods_called.append(method)
        if method == "DOM.getBoxModel":
            vy = self.elem_doc_y - self.scroll_y
            x1, x2 = 400.0, 560.0
            y1, y2 = vy - 20.0, vy + 20.0
            return {"model": {"border": [x1, y1, x2, y1, x2, y2, x1, y2]}}
        if method == "Input.dispatchMouseEvent":
            ev_type = params.get("type")
            if ev_type == "mouseWheel":
                dy = float(params.get("deltaY") or 0.0)
                self.wheel_deltas.append(dy)
                self.scroll_y = max(0.0, min(self.max_scroll_y, self.scroll_y + dy))
            elif ev_type == "mousePressed":
                self.clicked_points.append((float(params.get("x") or 0.0), float(params.get("y") or 0.0)))
            return {}
        return {}

    async def send_pipelined(
        self,
        calls: list[tuple[str, dict[str, Any]]],
        *,
        session_id: str | None = None,
        timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        return [await self.send(m, p, session_id=session_id, timeout=timeout) for m, p in calls]

    async def evaluate_isolated(self, expression: str, **_kwargs: Any) -> Any:
        if "oone_hit_test" in expression:
            return json.dumps({"kind": "oone_hit_test", "probed": True, "disabled": False, "occluded": False, "hit_element": {"tag": "button", "role": "button"}})
        if "window_scroll_y" in expression or "scrollTop" in expression:
            return json.dumps({
                "probed": True,
                "window_scroll_y": self.scroll_y,
                "window_at_top": self.scroll_y <= 1.0,
                "window_at_bottom": self.scroll_y >= self.max_scroll_y - 1.0,
                "has_container": False,
            })
        return json.dumps({
            "url": "https://example.test/long",
            "title": "Long Page",
            "scroll_x": 0.0,
            "scroll_y": self.scroll_y,
            "viewport_w": self.vp_w,
            "viewport_h": self.vp_h,
            "dpr": 1.0,
        })


@pytest.mark.asyncio
async def test_offscreen_ref_click_auto_scrolls_humanly_without_js_scrollintoview(tmp_path: Path) -> None:
    paths = BrowserPaths(data_dir=tmp_path)
    paths.ensure_profile_dirs("default")
    store = BrowserService(paths=paths).get_store("default")
    elem = SnapshotElement(
        ref="@e7",
        backend_node_id=707,
        role="button",
        name="Submit Below Fold",
        bounds=ElementBounds(x=400, y=1380, width=160, height=40, center_x=480, center_y=1400),
    )
    store.save_snapshot(
        SnapshotPayload(
            snapshot_id="snap-1",
            target_id="TAB-1",
            url="https://example.test/long",
            title="Long Page",
            scroll_x=0.0,
            scroll_y=0.0,
            elements=[elem],
            text="Long Page",
        )
    )

    session = _FakeScrollableSession(initial_elem_doc_y=1400.0, max_scroll_y=2000.0)
    executor = ActionExecutor(sleep_fn=lambda _s: _noop_sleep())

    result, _, _ = await executor.click(
        session,  # type: ignore[arg-type]
        store,
        profile="default",
        ref="@e7",
        fast=True,
        pace="none",
    )

    assert len(session.wheel_deltas) > 0
    assert sum(session.wheel_deltas) > 800.0
    assert "Runtime.enable" not in session.methods_called
    assert len(session.clicked_points) == 1
    cx, cy = session.clicked_points[0]
    assert 400.0 <= cx <= 560.0
    assert 24.0 <= cy <= 696.0
    assert result["ref"] == "@e7"

    # Second click on the same ref right after auto-scroll must NOT trip STALE_TARGET!
    res2, _, _ = await executor.click(
        session,  # type: ignore[arg-type]
        store,
        profile="default",
        ref="@e7",
        fast=True,
        pace="none",
    )
    assert res2["ref"] == "@e7"
    assert len(session.clicked_points) == 2


@pytest.mark.asyncio
async def test_unscrollable_offscreen_ref_fails_cleanly_after_stall(tmp_path: Path) -> None:
    paths = BrowserPaths(data_dir=tmp_path)
    paths.ensure_profile_dirs("default")
    store = BrowserService(paths=paths).get_store("default")
    elem = SnapshotElement(
        ref="@e8",
        backend_node_id=808,
        role="button",
        name="Unreachable Button",
        bounds=ElementBounds(x=400, y=1500, width=120, height=40, center_x=460, center_y=1520),
    )
    store.save_snapshot(
        SnapshotPayload(
            snapshot_id="snap-2",
            target_id="TAB-1",
            url="https://example.test/long",
            title="Long Page",
            scroll_x=0.0,
            scroll_y=0.0,
            elements=[elem],
            text="Long Page",
        )
    )

    # max_scroll_y=0 simulates a non-scrollable page where the element stays outside viewport.
    session = _FakeScrollableSession(initial_elem_doc_y=1520.0, max_scroll_y=0.0)
    executor = ActionExecutor(sleep_fn=lambda _s: _noop_sleep())

    with pytest.raises(TargetNotFoundError) as exc_info:
        await executor.click(
            session,  # type: ignore[arg-type]
            store,
            profile="default",
            ref="@e8",
            fast=True,
            pace="none",
        )
    assert exc_info.value.code == ErrorCode.ELEMENT_OCCLUDED
    assert exc_info.value.details.get("auto_scroll_attempted") is True


async def _noop_sleep() -> None:
    return None
