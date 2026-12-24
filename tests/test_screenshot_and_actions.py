"""Offline tests for screenshots, clipping, retention cleanup, and cross-invocation actions."""

from __future__ import annotations

from pathlib import Path
import random

from oone_browser.core.clock import FakeClock
from oone_browser.errors import ErrorCode
from oone_browser.paths import BrowserPaths
from oone_browser.screenshot import capture_screenshot, parse_clip_spec
from oone_browser.service import BrowserService

from fake_cdp import FakeCdpBrowser, FakeCdpHub


async def test_screenshot_viewport_clip_fullpage_and_retention(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    tmp_path: Path,
) -> None:
    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()

        # 1. Default viewport PNG screenshot.
        res_vp = await svc.screenshot()
        assert res_vp.ok is True
        assert res_vp.data is not None
        vp_path = Path(res_vp.data["path"])
        assert vp_path.is_file()
        assert res_vp.data["image_width"] == 1280
        assert res_vp.data["image_height"] == 860

        # 2. Clipped region screenshot (saves multimodal tokens).
        res_clip = await svc.screenshot(clip="100,120,400,250", image_format="jpeg", quality=80)
        assert res_clip.ok is True
        assert res_clip.data is not None
        assert res_clip.data["clip"] == {"x": 100.0, "y": 120.0, "width": 400.0, "height": 250.0, "scale": 1.0}
        assert Path(res_clip.data["path"]).is_file()

        # 3. Full-page screenshot sends captureBeyondViewport=True and full content height.
        fake_browser.received_commands.clear()
        explicit_out = tmp_path / "custom out" / "full.png"
        res_full = await svc.screenshot(full_page=True, out_path=str(explicit_out))
        assert res_full.ok is True
        assert res_full.data is not None
        assert Path(res_full.data["path"]) == explicit_out.resolve()
        assert res_full.data["image_height"] == 2400
        shot_cmd = next(c for c in fake_browser.received_commands if c["method"] == "Page.captureScreenshot")
        assert shot_cmd["params"]["fromSurface"] is True
        assert shot_cmd["params"]["captureBeyondViewport"] is True

        # 4. Combining clip + full_page fails cleanly with INVALID_ARGS.
        bad = await svc.screenshot(clip="0,0,100,100", full_page=True)
        assert bad.ok is False
        assert bad.error is not None
        assert bad.error.code == ErrorCode.INVALID_ARGS.value

        # 5. Retention cleanup keeps only max_files inside screenshots_dir.
        shots_dir = isolated_paths.screenshots_dir("default")
        async with svc._sessions.make_session(fake_browser.http_url) as sess:
            await sess.ensure_single_tab()
            for _ in range(5):
                fake_clock.advance(1.0)
                await capture_screenshot(
                    sess,
                    shots_dir,
                    retention_max_files=2,
                    clock=fake_clock,
                )
        remaining = [p for p in shots_dir.iterdir() if p.name.startswith("shot_")]
        assert len(remaining) == 2

    assert parse_clip_spec("10, 20, 300, 150") == {"x": 10.0, "y": 20.0, "width": 300.0, "height": 150.0}


async def test_cross_invocation_cursor_pacing_and_no_secret_text_echo(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    async with cdp_hub.make_http_client() as client:
        # Process 1: start + click at (350, 220).
        svc1 = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            rng=fake_rng,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc1.start()
        click_res = await svc1.click(x=350.0, y=220.0, jitter=False, fast=True)
        assert click_res.ok is True
        assert click_res.data is not None
        assert (click_res.data["x"], click_res.data["y"]) == (350.0, 220.0)
        assert click_res.meta.consecutive_actions == 1

        # Process 2 (fresh BrowserService instance): must resume cursor from (350, 220) and increment pacing.
        fake_clock.advance(5.0)
        fake_browser.received_commands.clear()
        svc2 = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            rng=fake_rng,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        type_res = await svc2.type_text(
            text="my-private-secret-phrase 你好",
            x=420.0,
            y=280.0,
            clear_first=True,
            fast=True,
        )
        assert type_res.ok is True
        assert type_res.data is not None
        assert type_res.meta.consecutive_actions == 2
        # Never echo raw typed text in JSON response.
        serialized = type_res.model_dump_json()
        assert "my-private-secret-phrase" not in serialized
        assert type_res.data["chars"] == len("my-private-secret-phrase 你好")

        # First mouse move of Process 2 starts smoothly near Process 1's end (350, 220), not random jump.
        moves = [
            c["params"]
            for c in fake_browser.received_commands
            if c["method"] == "Input.dispatchMouseEvent" and c["params"].get("type") == "mouseMoved"
        ]
        assert len(moves) >= 2
        first_dx = abs(moves[0]["x"] - 350.0)
        first_dy = abs(moves[0]["y"] - 220.0)
        assert first_dx < 45.0 and first_dy < 45.0

        # Wait --cooldown --dry-run computes remaining cooldown without sleeping.
        wait_res = await svc2.wait(cooldown=True, dry_run=True, fast=True)
        assert wait_res.ok is True
        assert wait_res.data is not None
        assert wait_res.data["dry_run"] is True
        assert wait_res.data["reason"] == "pacing_cooldown"


async def test_screenshot_reports_true_high_dpi_device_scale_factor(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    fake_browser.device_pixel_ratio = 1.5
    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()
        res = await svc.screenshot()
        assert res.ok is True
        assert res.data is not None
        assert res.data["viewport"]["device_scale_factor"] == 1.5
