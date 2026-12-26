"""Offline unit tests for v0.5.0 generic speed, stability, safety, and domain-neutrality upgrades."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from oone_browser import __version__
from oone_browser.cli import execute_cli_args
from oone_browser.core.clock import FakeClock
from oone_browser.core.transport import RawCdpSession
from oone_browser.errors import ErrorCode, TargetNotFoundError
from oone_browser.models import ElementBounds, SnapshotElement, SnapshotPayload, ViewportMetrics
from oone_browser.overlay.macos_backend import MacOSAppKitOverlayBackend
from oone_browser.overlay.protocol import DoubleEscapeDetector, is_overlay_capture_excluded
from oone_browser.overlay.windows_overlay import WindowsWin32OverlayBackend
from oone_browser.paths import BrowserPaths
from oone_browser.service import BrowserService
from oone_browser.snapshot import verify_snapshot_freshness

from fake_cdp import FakeCdpBrowser, FakeCdpHub


async def test_warm_cdp_session_reuses_websocket_and_heals_on_disconnect(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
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
            start_res = await svc.start()
            assert start_res.ok is True
            before_warm = ws_open_count
            assert before_warm == 1

            # Three sequential commands over warm service reuse the single WebSocket opened by start().
            r1 = await svc.snapshot()
            r2 = await svc.click(ref="@e1", fast=True)
            r3 = await svc.snapshot()
            assert r1.ok and r2.ok and r3.ok
            assert ws_open_count == before_warm

            # Simulate unexpected connection loss -> next command auto-heals seamlessly.
            warm_entry = svc._sessions._warm_sessions.get("default")
            assert warm_entry is not None
            await warm_entry.session.close()

            r4 = await svc.snapshot()
            assert r4.ok is True
            assert ws_open_count == before_warm + 1
        finally:
            await svc.close()


def test_verify_snapshot_freshness_rejects_url_viewport_and_scroll_drift() -> None:
    box = ElementBounds(x=10, y=10, width=80, height=30, center_x=50, center_y=25)
    snap = SnapshotPayload(
        snapshot_id="snap_fence_1",
        target_id="TAB_1",
        url="https://example.invalid/inbox",
        url_fingerprint="https://example.invalid/inbox",
        viewport=ViewportMetrics(width=1280, height=800, device_scale_factor=1.0),
        scroll_x=0.0,
        scroll_y=100.0,
        elements=[SnapshotElement(ref="@e1", role="button", name="Submit", bounds=box)],
    )

    # Identical page state & minor jitter (<48px scroll) passes cleanly.
    verify_snapshot_freshness(
        snap,
        active_target_id="TAB_1",
        live_fence={
            "url": "https://example.invalid/inbox",
            "url_fingerprint": "https://example.invalid/inbox",
            "viewport_w": 1280,
            "viewport_h": 800,
            "scroll_x": 0,
            "scroll_y": 112,
        },
        ref="@e1",
    )

    # URL navigation in the same tab -> STALE_TARGET (url_changed).
    with pytest.raises(TargetNotFoundError) as exc_url:
        verify_snapshot_freshness(
            snap,
            active_target_id="TAB_1",
            live_fence={
                "url": "https://example.invalid/settings",
                "url_fingerprint": "https://example.invalid/settings",
                "viewport_w": 1280,
                "viewport_h": 800,
                "scroll_x": 0,
                "scroll_y": 100,
            },
            ref="@e1",
        )
    assert exc_url.value.code == ErrorCode.STALE_TARGET
    assert exc_url.value.details.get("reason") == "url_changed"

    # Viewport resize -> STALE_TARGET (viewport_resized).
    with pytest.raises(TargetNotFoundError) as exc_vp:
        verify_snapshot_freshness(
            snap,
            active_target_id="TAB_1",
            live_fence={
                "url": "https://example.invalid/inbox",
                "url_fingerprint": "https://example.invalid/inbox",
                "viewport_w": 900,
                "viewport_h": 700,
                "scroll_x": 0,
                "scroll_y": 100,
            },
            ref="@e1",
        )
    assert exc_vp.value.code == ErrorCode.STALE_TARGET
    assert exc_vp.value.details.get("reason") == "viewport_resized"

    # Major scroll drift -> STALE_TARGET (page_scrolled).
    with pytest.raises(TargetNotFoundError) as exc_sc:
        verify_snapshot_freshness(
            snap,
            active_target_id="TAB_1",
            live_fence={
                "url": "https://example.invalid/inbox",
                "url_fingerprint": "https://example.invalid/inbox",
                "viewport_w": 1280,
                "viewport_h": 800,
                "scroll_x": 0,
                "scroll_y": 320,
            },
            ref="@e1",
        )
    assert exc_sc.value.code == ErrorCode.STALE_TARGET
    assert exc_sc.value.details.get("reason") == "page_scrolled"


async def test_batch_flushes_remaining_queue_on_stale_page_fence(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live_url = "https://example.invalid/list"
    orig_eval = RawCdpSession.evaluate_isolated

    async def _fence_eval(
        self: RawCdpSession,
        expression: str,
        *,
        await_promise: bool = False,
        timeout: float = 5.0,
    ) -> Any:
        if "scroll_y" in expression and "ready_state" in expression:
            return json.dumps(
                {
                    "url": live_url,
                    "title": "List",
                    "dpr": 1,
                    "ready_state": "complete",
                    "scroll_x": 0,
                    "scroll_y": 0,
                    "viewport_w": 1280,
                    "viewport_h": 800,
                }
            )
        if "scroll_y" in expression and "viewport_w" in expression:
            return json.dumps(
                {
                    "url": live_url,
                    "scroll_x": 0,
                    "scroll_y": 0,
                    "viewport_w": 1280,
                    "viewport_h": 800,
                }
            )
        return await orig_eval(self, expression, await_promise=await_promise, timeout=timeout)

    monkeypatch.setattr(RawCdpSession, "evaluate_isolated", _fence_eval)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()
        snap_res = await svc.snapshot()
        assert snap_res.ok is True

        # Page navigates asynchronously before queued ref actions run!
        live_url = "https://example.invalid/detail/42"

        batch_res, code = await execute_cli_args(
            [
                "--fast",
                "batch",
                "--continue-on-error",
                "--steps",
                json.dumps(
                    [
                        {"op": "click", "ref": "@e1"},
                        {"op": "type", "ref": "@e2", "text": "must_never_run"},
                        {"op": "key", "key": "Enter"},
                    ]
                ),
            ],
            service=svc,
        )
        assert batch_res.ok is False and code != 0
        assert batch_res.error is not None and batch_res.error.code == ErrorCode.STALE_TARGET.value
        assert batch_res.data is not None
        assert batch_res.data["all_ok"] is False
        assert batch_res.data["completed_steps"] == 0
        assert batch_res.data["aborted_queue_count"] == 2
        assert batch_res.data["nack_reason"] == ErrorCode.STALE_TARGET.value
        assert batch_res.data["results"][0]["error"]["code"] == ErrorCode.STALE_TARGET.value
        assert batch_res.data["results"][1]["skipped"] is True
        assert batch_res.data["results"][2]["skipped"] is True


def test_double_escape_detector_and_capture_exclusion_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    det = DoubleEscapeDetector(window_seconds=0.8)

    # Single press + release does not fire.
    assert det.feed(True, 10.0) is False
    assert det.feed(True, 10.1) is False  # Held key repeat ignored!
    assert det.feed(False, 10.2) is False

    # Second press outside 0.8s window does not fire (starts a fresh window).
    assert det.feed(True, 11.2) is False
    assert det.feed(False, 11.3) is False

    # Rapid second press within 0.8s fires once and resets.
    assert det.feed(True, 11.6) is True
    assert det.feed(True, 11.65) is False
    assert det.feed(False, 11.7) is False
    assert det.feed(True, 11.8) is False  # Fresh single press after trigger must not fire.

    # Focus-loss reset clears any pending first tap.
    det.reset()
    assert det.feed(True, 12.0) is False

    # Overlay is screenshot-visible by default (CDP screenshots never see OS overlays), with explicit opt-in exclusion.
    monkeypatch.delenv("OONE_BROWSER_OVERLAY_EXCLUDE_CAPTURE", raising=False)
    monkeypatch.delenv("OONE_BROWSER_OVERLAY_CAPTURE_VISIBLE", raising=False)
    assert is_overlay_capture_excluded() is False
    monkeypatch.setenv("OONE_BROWSER_OVERLAY_EXCLUDE_CAPTURE", "1")
    assert is_overlay_capture_excluded() is True
    monkeypatch.setenv("OONE_BROWSER_OVERLAY_EXCLUDE_CAPTURE", "0")
    assert is_overlay_capture_excluded() is False
    monkeypatch.delenv("OONE_BROWSER_OVERLAY_EXCLUDE_CAPTURE", raising=False)
    monkeypatch.setenv("OONE_BROWSER_OVERLAY_CAPTURE_VISIBLE", "0")
    assert is_overlay_capture_excluded() is True
    monkeypatch.setenv("OONE_BROWSER_OVERLAY_CAPTURE_VISIBLE", "1")
    assert is_overlay_capture_excluded() is False

    win_caps = WindowsWin32OverlayBackend().capabilities()
    mac_caps = MacOSAppKitOverlayBackend().capabilities()
    assert win_caps["capture_excluded_default"] is False
    assert mac_caps["capture_excluded_default"] is False
    assert mac_caps["double_esc_takeover"] is True
    assert tuple(int(p) for p in __version__.split(".")[:2]) >= (0, 5)


def test_repo_is_strictly_domain_neutral() -> None:
    """Anti-contamination CI guard: OONE Browser must remain 100% general-purpose across websites."""
    repo_root = Path(__file__).resolve().parent.parent
    # Assemble forbidden tokens dynamically so this guard catches accidental site coupling cleanly.
    forbidden_tokens = [
        "".join(["zhi", "pin"]),
        "".join(["boss", "直聘"]),
        "".join(["lie", "pin"]),
        "".join(["51", "job"]),
        "".join(["lag", "ou"]),
        "".join(["tao", "bao.com"]),
        "".join(["jd.", "com"]),
        "".join(["xiao", "hongshu"]),
    ]

    scan_targets: list[Path] = []
    for folder in (repo_root / "src", repo_root / "skills"):
        if folder.is_dir():
            for path in folder.rglob("*"):
                if path.is_file() and "__pycache__" not in path.parts:
                    scan_targets.append(path)
    for top_doc in (repo_root / "README.md", repo_root / "docs" / "ROADMAP.md", repo_root / "LICENSE"):
        if top_doc.is_file():
            scan_targets.append(top_doc)

    violations: list[str] = []
    for file_path in scan_targets:
        content = file_path.read_text(encoding="utf-8", errors="ignore").lower()
        for tok in forbidden_tokens:
            if tok in content:
                violations.append(f"{file_path.relative_to(repo_root)} contains forbidden site token {tok!r}")

    assert not violations, "Domain-neutrality guard failed:\n" + "\n".join(violations)
