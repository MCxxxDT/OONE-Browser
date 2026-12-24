"""Offline tests for Stage 2 cross-platform zero-DOM-injection overlay subsystem."""

from __future__ import annotations

import json
from pathlib import Path
import random
import socket
import subprocess
import threading
from typing import Any

from oone_browser.cli import execute_cli_args
from oone_browser.core.clock import FakeClock
from oone_browser.mcp_server import get_tool_definitions
from oone_browser.overlay import (
    LinuxNoopOverlayBackend,
    MacOSAppKitOverlayBackend,
    OverlayManager,
    css_to_physical_viewport_offset,
    get_default_overlay_backend,
    macos_swift_source_path,
    ping_overlay_udp,
    probe_overlay_udp,
    read_overlay_info,
    stop_overlay_udp,
    write_overlay_info,
)
from oone_browser.overlay.protocol import OverlayVisibilityLease
from oone_browser.paths import BrowserPaths
from oone_browser.service import BrowserService

from fake_cdp import FakeCdpBrowser, FakeCdpHub


class _FakeLoopbackOverlayServer:
    """In-process authenticated loopback UDP test double mimicking Windows/macOS overlay helpers."""

    def __init__(self, paths: BrowserPaths, profile: str = "default", token: str = "test-overlay-token") -> None:
        self.paths = paths
        self.profile = profile
        self.token = token
        self.events: list[dict[str, Any]] = []
        self.received_packets: int = 0
        self.ping_replies_sent: int = 0
        self.errors: list[str] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.settimeout(0.05)
        self.udp_port = int(self._sock.getsockname()[1])
        self._running = True
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        write_overlay_info(
            paths,
            profile,
            {
                "profile": profile,
                "pid": 424242,
                "backend": "fake_test",
                "udp_port": self.udp_port,
                "cdp_port": 9222,
                "token": token,
                "click_to_takeover": True,
            },
        )
        self._thread.start()
        self._ready.wait(timeout=1.0)

    def _serve(self) -> None:
        self._ready.set()
        while self._running:
            try:
                raw, addr = self._sock.recvfrom(8192)
            except TimeoutError:
                continue
            except OSError as exc:
                if self._running:
                    self.errors.append(f"recvfrom:{type(exc).__name__}:{exc}")
                break
            self.received_packets += 1
            try:
                msg = json.loads(raw.decode("utf-8"))
            except Exception:
                continue
            if msg.get("token") != self.token:
                continue
            kind = msg.get("type")
            if kind == "ping":
                reply = {
                    "ok": True,
                    "state": {
                        "backend": "fake_test",
                        "control_status": "running",
                        "target_visible": True,
                    },
                }
                try:
                    self._sock.sendto(json.dumps(reply).encode("utf-8"), addr)
                    self.ping_replies_sent += 1
                except OSError as exc:
                    self.errors.append(f"sendto:{type(exc).__name__}:{exc}")
            elif kind == "stop":
                self.events.append(msg)
                self._running = False
                try:
                    self._sock.close()
                except OSError:
                    pass
            else:
                self.events.append(msg)

    def close(self) -> None:
        self._running = False
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=1.0)


def test_css_to_physical_viewport_offset_handles_high_dpi_and_toolbar_heights() -> None:
    # 150% DPI Windows monitor: client=1875x1200, viewport=1250x710 @ 1.5 -> vp_phys=1875x1065
    # Exact top-chrome height = 1200 - 1065 = 135 physical px (no hardcoded magic constant!).
    sx, sy = css_to_physical_viewport_offset(
        100.0,
        200.0,
        client_left=50,
        client_top=40,
        client_width=1875,
        client_height=1200,
        viewport_width=1250.0,
        viewport_height=710.0,
        device_scale_factor=1.5,
    )
    assert sx == 200.0  # 50 + 100 * 1.5
    assert sy == 475.0  # (40 + 1200 - 1065) + 200 * 1.5 = 175 + 300

    # Clamp safely within client bounds for out-of-range coordinates.
    cx, cy = css_to_physical_viewport_offset(
        9999.0,
        9999.0,
        client_left=10,
        client_top=20,
        client_width=800,
        client_height=600,
        viewport_width=800.0,
        viewport_height=500.0,
        device_scale_factor=1.0,
    )
    assert cx == 809.0
    assert cy == 619.0


def test_overlay_udp_protocol_auth_telemetry_and_shutdown(isolated_paths: BrowserPaths) -> None:
    srv = _FakeLoopbackOverlayServer(isolated_paths, profile="default", token="secret-tok-1")
    try:
        live, probe_err = probe_overlay_udp(isolated_paths, "default")
        assert live is not None, (
            f"UDP loopback probe failed: {probe_err} "
            f"(udp_port={srv.udp_port}, server_rx={srv.received_packets}, "
            f"ping_tx={srv.ping_replies_sent}, server_errors={srv.errors})"
        )
        assert probe_err is None
        assert ping_overlay_udp(isolated_paths, "default") is not None
        assert live["running"] is True
        assert live["backend"] == "fake_test"
        assert "token" not in live  # Never expose auth token in status payload!

        # Unauthorized UDP packet is silently ignored.
        bad_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            bad_sock.sendto(
                json.dumps({"token": "wrong-token", "type": "cursor", "x": 1, "y": 1}).encode("utf-8"),
                ("127.0.0.1", srv.udp_port),
            )
        finally:
            bad_sock.close()

        mgr = OverlayManager(isolated_paths)
        assert mgr.notify_viewport("default", width=1280, height=720, device_scale_factor=1.5) is True
        assert mgr.notify_cursor("default", 320.5, 410.0, label="正在点击目标") is True
        assert mgr.notify_control("default", "paused", reason="user_takeover") is True

        stop_res = stop_overlay_udp(isolated_paths, "default", wait_seconds=1.5)
        assert stop_res["stopped"] is True
        assert read_overlay_info(isolated_paths, "default") is None

        types = [e["type"] for e in srv.events]
        assert "viewport" in types
        assert "cursor" in types
        assert "control" in types
        assert "stop" in types
        # Confirm unauthorized packet never entered events.
        assert all(e.get("x") != 1 for e in srv.events)
    finally:
        srv.close()


def test_macos_and_linux_overlay_backends_and_swift_source(isolated_paths: BrowserPaths) -> None:
    # Verify default backend factory routes cleanly across all 3 platforms.
    assert get_default_overlay_backend("win32").backend_name == "windows_win32"
    assert get_default_overlay_backend("darwin").backend_name == "macos_appkit"
    assert get_default_overlay_backend("linux").backend_name == "linux_noop"

    # Verify bundled native macOS Swift source contains required zero-DOM AppKit primitives.
    swift_path = macos_swift_source_path()
    assert swift_path.is_file()
    swift_src = swift_path.read_text(encoding="utf-8")
    assert "ignoresMouseEvents = true" in swift_src
    assert "CGWindowListCopyWindowInfo" in swift_src
    assert "order(.above, relativeTo:" in swift_src
    assert "addGlobalMonitorForEvents" in swift_src
    assert "交回 Agent" in swift_src

    # Graceful degradation on macOS when swiftc is missing.
    mac_missing = MacOSAppKitOverlayBackend(which_fn=lambda _name: None)
    caps = mac_missing.capabilities()
    assert caps["supported"] is False
    assert caps["zero_dom_injection"] is True
    launch_deg = mac_missing.launch(
        paths=isolated_paths, profile="default", cdp_port=9222, target_pids=[1234]
    )
    assert launch_deg["running"] is False and launch_deg["degraded"] is True

    # Cached swiftc compile path creates deterministic SHA-256 binary once and skips recompile.
    compile_calls: list[list[str]] = []

    def _fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        compile_calls.append(argv)
        out_path = Path(argv[argv.index("-o") + 1])
        out_path.write_bytes(b"fake-mach-o")
        return subprocess.CompletedProcess(argv, 0, "", "")

    mac_ok = MacOSAppKitOverlayBackend(
        which_fn=lambda name: "/usr/bin/swiftc" if name == "swiftc" else None,
        run_fn=_fake_run,
    )
    bin1 = mac_ok.ensure_compiled(isolated_paths)
    bin2 = mac_ok.ensure_compiled(isolated_paths)
    assert bin1 is not None and bin1 == bin2 and bin1.is_file()
    assert len(compile_calls) == 1  # Compiled once, cached thereafter!

    # Linux backend degrades gracefully without errors.
    linux_be = LinuxNoopOverlayBackend()
    l_res = linux_be.launch(paths=isolated_paths, profile="default", cdp_port=9222, target_pids=[1234])
    assert l_res["running"] is False and l_res["degraded"] is True and l_res["zero_dom_injection"] is True


def test_overlay_visibility_lease_auto_hides_and_disarms_when_idle() -> None:
    lease = OverlayVisibilityLease(initial_hold_seconds=4.0, now_mono=100.0)
    # Brief boot visibility pulse, then auto-hides & disarms click/Esc takeover once idle!
    assert lease.is_visible(101.0) is True
    assert lease.is_takeover_armed(101.0) is True
    assert lease.is_visible(105.0) is False
    assert lease.is_takeover_armed(105.0) is False

    # Active Agent command arms & shows overlay; releasing holds briefly then auto-hides cleanly.
    lease.on_lease(110.0, active=True, ttl_seconds=60.0)
    assert lease.is_visible(120.0) is True
    assert lease.is_takeover_armed(120.0) is True

    lease.on_lease(125.0, active=False, waiting=False, hold_seconds=4.0)
    assert lease.is_visible(127.0) is True
    assert lease.is_visible(130.0) is False
    assert lease.is_takeover_armed(130.0) is False

    # Waiting for user handoff shows calm overlay without arming running-mode click-pause.
    lease.on_lease(140.0, active=False, waiting=True, ttl_seconds=12.0)
    assert lease.is_visible(145.0) is True
    assert lease.is_waiting(145.0) is True
    assert lease.is_takeover_armed(145.0) is False
    assert lease.is_visible(155.0) is False

    # Long idle (>15min) signals helper auto-exit.
    assert lease.should_auto_exit(140.0 + 905.0) is True


async def test_service_and_cli_overlay_lifecycle_and_live_cursor_streaming(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    srv: _FakeLoopbackOverlayServer | None = None

    class _MockOverlayBackend:
        backend_name = "mock_test"

        def capabilities(self) -> dict[str, Any]:
            return {"backend": "mock_test", "supported": True, "zero_dom_injection": True}

        def launch(self, **kwargs: Any) -> dict[str, Any]:
            nonlocal srv
            if srv is None:
                srv = _FakeLoopbackOverlayServer(kwargs["paths"], profile=kwargs["profile"])
            return {
                "running": True,
                "started_new": True,
                "backend": "mock_test",
                "udp_port": srv.udp_port,
            }

    try:
        mgr = OverlayManager(isolated_paths, backend=_MockOverlayBackend())
        async with cdp_hub.make_http_client() as client:
            svc = BrowserService(
                paths=isolated_paths,
                clock=fake_clock,
                rng=fake_rng,
                ws_factory=cdp_hub.ws_factory,
                http_client=client,
                overlay_manager=mgr,
                auto_overlay=True,
                probe_ports=(9222,),
            )

            # 1. Start auto-launches overlay & sends viewport.
            r_start, c_start = await execute_cli_args(["--fast", "start"], service=svc)
            assert r_start.ok is True and c_start == 0
            assert r_start.data is not None and r_start.data["overlay"]["running"] is True

            # 2. Overlay status reports running.
            r_ost, c_ost = await execute_cli_args(["overlay", "status"], service=svc)
            assert r_ost.ok is True and c_ost == 0
            assert r_ost.data is not None and r_ost.data["running"] is True, (
                f"overlay status reported not running: {r_ost.data!r} "
                f"(server_rx={srv.received_packets if srv else 0}, "
                f"ping_tx={srv.ping_replies_sent if srv else 0}, "
                f"server_errors={srv.errors if srv else []})"
            )

            # 3. Snapshot + click streams real Bezier cursor & Chinese action events to overlay!
            await execute_cli_args(["snapshot"], service=svc)
            r_clk, c_clk = await execute_cli_args(["--fast", "click", "--ref", "@e1"], service=svc)
            assert r_clk.ok is True and c_clk == 0

            # 4. Pause & resume sync control events to overlay.
            await execute_cli_args(["pause", "--reason", "manual"], service=svc)
            await execute_cli_args(["resume"], service=svc)

            # 5. Stop auto-closes overlay cleanly.
            r_stop, c_stop = await execute_cli_args(["stop"], service=svc)
            assert r_stop.ok is True and c_stop == 0

            assert srv is not None
            ev_types = [e["type"] for e in srv.events]
            assert "viewport" in ev_types
            assert ev_types.count("cursor") >= 5  # Multiple Bezier points streamed!
            assert any(e.get("type") == "control" and e.get("status") == "paused" for e in srv.events)
            assert any(e.get("type") == "control" and e.get("status") == "running" for e in srv.events)
            assert "stop" in ev_types

        # Verify MCP catalog includes all 3 new Stage 2 overlay tools.
        mcp_names = {t["name"] for t in get_tool_definitions()}
        assert {"browser_overlay_start", "browser_overlay_status", "browser_overlay_stop"}.issubset(mcp_names)
    finally:
        if srv is not None:
            srv.close()


def test_overlay_probe_diagnostics_surface_errors_without_leaking_token(isolated_paths: BrowserPaths) -> None:
    mgr = OverlayManager(isolated_paths, backend=LinuxNoopOverlayBackend())

    # 1. No overlay.json -> clean missing status with no noisy probe_error.
    live, err = probe_overlay_udp(isolated_paths, "default", timeout=0.1)
    assert live is None and err == "no_overlay_info"
    clean_status = mgr.status("default")
    assert clean_status["running"] is False
    assert "probe_error" not in clean_status

    # 2. Stale/unreachable overlay UDP port -> surfaces clear diagnostic without leaking auth token.
    silent_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        silent_sock.bind(("127.0.0.1", 0))
        silent_port = int(silent_sock.getsockname()[1])
        secret = "super-secret-overlay-token-xyz"
        write_overlay_info(
            isolated_paths,
            "default",
            {
                "profile": "default",
                "pid": 999999,
                "backend": "silent_test",
                "udp_port": silent_port,
                "token": secret,
            },
        )
        live2, err2 = probe_overlay_udp(isolated_paths, "default", timeout=0.15)
        assert live2 is None
        assert err2 is not None and (err2.startswith("recv_timeout:") or err2.startswith("sendto_error:") or err2.startswith("recv_error:"))
        assert secret not in err2

        status_with_diag = mgr.status("default")
        assert status_with_diag["running"] is False
        assert "probe_error" in status_with_diag
        assert secret not in json.dumps(status_with_diag)
    finally:
        silent_sock.close()
