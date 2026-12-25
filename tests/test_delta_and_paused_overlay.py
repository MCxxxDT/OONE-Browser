"""Regression tests for `--since` delta size-guard fallback and paused overlay lease preservation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from oone_browser.errors import ErrorCode
from oone_browser.models import ElementBounds, SnapshotElement, SnapshotPayload, ViewportMetrics
from oone_browser.service import BrowserService
from oone_browser.snapshot import serialize_snapshot_output


def _make_snapshot(snap_id: str, scroll_y: float, start_idx: int, count: int = 20) -> SnapshotPayload:
    elements: list[SnapshotElement] = []
    lines = [f"[PAGE] {snap_id}"]
    for i in range(start_idx, start_idx + count):
        ref = f"@e{i}"
        name = f"Catalog Item Entry Number {i} With Description"
        elements.append(
            SnapshotElement(
                ref=ref,
                role="link",
                name=name,
                bounds=ElementBounds(x=20, y=float((i - start_idx) * 40), width=280, height=32, center_x=160, center_y=16),
            )
        )
        lines.append(f'{ref} [link] "{name}"')
    return SnapshotPayload(
        snapshot_id=snap_id,
        target_id="TAB_1",
        url="https://example.invalid/search",
        url_fingerprint="https://example.invalid/search",
        title="Search Results",
        viewport=ViewportMetrics(width=1280, height=800, device_scale_factor=1.0),
        scroll_x=0.0,
        scroll_y=scroll_y,
        element_count=len(elements),
        text="\n".join(lines),
        elements=elements,
    )


def test_delta_falls_back_to_full_when_larger_than_compact_snapshot() -> None:
    prev = _make_snapshot("snap_a", scroll_y=0.0, start_idx=1, count=20)
    cur = _make_snapshot("snap_b", scroll_y=560.0, start_idx=21, count=20)

    out = serialize_snapshot_output(cur, include_elements=False, previous_snapshot=prev, since_requested="snap_a")
    assert out["delta_mode"] is False
    assert out["text"] == cur.text
    assert out["delta"]["mode"] == "full_fallback"
    assert out["delta"]["fallback_reason"] == "delta_larger_than_full"
    assert out["delta"]["delta_chars"] >= out["delta"]["full_chars"]


def test_delta_stays_active_when_strictly_smaller_than_full() -> None:
    prev = _make_snapshot("snap_a", scroll_y=0.0, start_idx=1, count=20)
    cur_els = list(prev.elements)
    cur_els[0] = cur_els[0].model_copy(update={"name": "Updated Item Title"})
    cur = prev.model_copy(update={"snapshot_id": "snap_b", "elements": cur_els})

    out = serialize_snapshot_output(cur, include_elements=False, previous_snapshot=prev, since_requested="snap_a")
    assert out["delta_mode"] is True
    assert out["delta"]["mode"] == "delta"
    assert len(out["text"]) < len(cur.text)


class _RecordingOverlay:
    def __init__(self) -> None:
        self.lease_calls: list[dict[str, Any]] = []

    def notify_lease(self, profile: str, *, active: bool, waiting: bool = False, ttl_seconds: float = 90.0, hold_seconds: float = 4.0) -> bool:
        self.lease_calls.append({"profile": profile, "active": active, "waiting": waiting, "hold_seconds": hold_seconds})
        return True

    def notify_control(self, *args: Any, **kwargs: Any) -> bool:
        return True

    def notify_action(self, *args: Any, **kwargs: Any) -> bool:
        return True

    def notify_cursor(self, *args: Any, **kwargs: Any) -> bool:
        return True

    def notify_viewport(self, *args: Any, **kwargs: Any) -> bool:
        return True


async def test_paused_command_does_not_clear_waiting_overlay_lease(isolated_paths: Path, fake_clock, cdp_hub, fake_browser) -> None:
    overlay = _RecordingOverlay()
    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            overlay_manager=overlay,  # type: ignore[arg-type]
            probe_ports=(9222,),
        )
        try:
            await svc.start()
            await svc.pause(reason="user_clicked_browser")
            overlay.lease_calls.clear()

            r_blk = await svc.snapshot()
            assert r_blk.ok is False
            assert r_blk.error is not None and r_blk.error.code == ErrorCode.EXECUTION_PAUSED.value
            # Must not wipe the paused waiting lease with active=True or active=False,waiting=False!
            assert overlay.lease_calls == []

            await svc.resume()
            overlay.lease_calls.clear()
            r_ok = await svc.snapshot()
            assert r_ok.ok is True
            assert overlay.lease_calls[0]["active"] is True
            assert overlay.lease_calls[-1]["active"] is False
            assert overlay.lease_calls[-1]["waiting"] is False
        finally:
            await svc.close()
