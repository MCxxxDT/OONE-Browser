"""Offline tests for P0-4 Layer 1 (pua_spans bboxes) and W-1..W-5 7x24 watch upgrades."""

from __future__ import annotations

import asyncio
import json

import pytest

from oone_browser.cli import build_parser
from oone_browser.core.clock import FakeClock
from oone_browser.core.transport import RawCdpSession
from oone_browser.errors import ErrorCode, InvalidArgsError, TargetNotFoundError
from oone_browser.models import ElementBounds, SnapshotElement, SnapshotPayload, ViewportMetrics, WatchEvent
from oone_browser.page_read import read_page_text
from oone_browser.paths import BrowserPaths
from oone_browser.service import BrowserService
from oone_browser.snapshot import serialize_snapshot_output
from oone_browser.state_store import ProfileStateStore
from oone_browser.watcher import PageChangeWatcher
from oone_browser.watcher_filters import (
    build_watch_digest_js,
    compute_redacted_region_diff,
    detect_generic_health_signals,
    match_url_pattern,
    parse_overflow_mode,
)

from fake_cdp import FakeCdpBrowser, FakeCdpHub


async def test_p0_4_read_and_snapshot_return_pua_spans_with_bboxes() -> None:
    class _StubSession:
        tab_id = "tab-pua-1"

        async def evaluate_isolated(self, _expr: str, *, await_promise: bool = False, timeout: float = 4.0) -> str:
            return json.dumps(
                {
                    "url": "https://example.invalid/metrics",
                    "title": "Metrics",
                    "ready_state": "complete",
                    "is_top": True,
                    "viewport_w": 1280,
                    "viewport_h": 800,
                    "scroll_x": 0,
                    "scroll_y": 0,
                    "text": "Price \ue034\ue031-\ue037\ue031K",
                    "pua_spans": [
                        {"raw_text": "\ue034\ue031-\ue037\ue031K", "bbox": [120, 340, 84, 22]},
                        {"raw_text": "zero-box", "bbox": [10, 10, 0, 12]},
                        {"raw_text": "\ue97a bearer eyJhbGciOiJIUzI1NiJ9.abcdef.ghijkl", "bbox": [-4, 18, 90, 20]},
                    ],
                    "truncated": False,
                }
            )

    res = await read_page_text(_StubSession())  # type: ignore[arg-type]
    assert res["font_obfuscation_detected"] is True
    assert len(res["pua_spans"]) == 2
    assert res["pua_spans"][0] == {"raw_text": "\ue034\ue031-\ue037\ue031K", "bbox": [120, 340, 84, 22]}
    assert res["pua_spans"][1]["bbox"] == [0, 18, 90, 20]
    assert "eyJhbGciOiJIUzI1NiJ9" not in res["pua_spans"][1]["raw_text"]

    snap = SnapshotPayload(
        snapshot_id="snap_pua01",
        target_id="tab-pua-1",
        url="https://example.invalid/metrics",
        url_fingerprint="https://example.invalid/metrics",
        title="Metrics",
        viewport=ViewportMetrics(width=1280, height=800),
        element_count=2,
        captured_at_utc="2026-01-01T00:00:00+00:00",
        font_obfuscation_detected=True,
        pua_char_count=3,
        text="[@e1] button \ue97a.\ue97a\ue97a",
        elements=[
            SnapshotElement(
                ref="@e1",
                role="button",
                name="\ue97a.\ue97a\ue97a",
                bounds=ElementBounds(x=240.2, y=180.6, width=62.4, height=21.2, center_x=271.4, center_y=191.2),
            ),
            SnapshotElement(
                ref="@e2",
                role="link",
                name="Normal Link",
                bounds=ElementBounds(x=10, y=10, width=80, height=20, center_x=50, center_y=20),
            ),
        ],
    )
    out = serialize_snapshot_output(snap, include_elements=False)
    assert out["font_obfuscation_detected"] is True
    assert out["pua_spans"] == [{"ref": "@e1", "raw_text": "\ue97a.\ue97a\ue97a", "bbox": [240, 180, 63, 22]}]


async def test_w1_watch_tab_lock_and_url_pattern_concurrent_background_tabs(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    assert match_url_pattern("https://example.invalid/inbox/room-7", "*inbox*") is True
    assert match_url_pattern("https://example.invalid/inbox/room-7", "ROOM-7") is True
    assert match_url_pattern("https://example.invalid/dashboard", "*inbox*") is False

    tab1 = fake_browser.targets[0]["targetId"]
    tab2 = fake_browser.add_tab(url="https://example.invalid/inbox/room-7", title="Inbox")
    fake_browser.set_tab_state(target_id=tab2, digest="2222000022220000", text_len=50)

    sleep_hits = 0
    both_baselined = asyncio.Event()

    async def _fast_sleep(sec: float) -> None:
        nonlocal sleep_hits
        sleep_hits += 1
        if sleep_hits >= 2:
            both_baselined.set()
        fake_clock.advance(sec)
        await asyncio.sleep(min(0.03, max(0.002, float(sec))))

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            http_client=client,
            ws_factory=cdp_hub.ws_factory,
            clock=fake_clock,
            sleep_fn=_fast_sleep,
            keep_warm_sessions=True,
        )
        try:
            assert (await svc.start()).ok is True
            # Reject mutually exclusive --tab and --url-pattern.
            bad = await svc.watch(target_id=tab1, url_pattern="*inbox*", once=True)
            assert bad.ok is False
            assert bad.error is not None and bad.error.code == ErrorCode.INVALID_ARGS.value

            # Unmatched url_pattern fails cleanly with TAB_NOT_FOUND.
            missing = await svc.watch(url_pattern="*nonexistent-route*", once=True)
            assert missing.ok is False
            assert missing.error is not None and missing.error.code == ErrorCode.TAB_NOT_FOUND.value

            events_t1: list[WatchEvent] = []
            events_t2: list[WatchEvent] = []

            t1_task = asyncio.create_task(
                svc.watch(
                    target_id=tab1,
                    modes=("title", "dom_digest"),
                    poll_interval_seconds=0.05,
                    debounce_seconds=0.01,
                    min_interval_seconds=0.0,
                    quiet_tail_seconds=0.0,
                    suppress_during_callback=False,
                    once=True,
                    on_event=events_t1.append,
                )
            )
            t2_task = asyncio.create_task(
                svc.watch(
                    url_pattern="*inbox*",
                    modes=("title", "dom_digest"),
                    poll_interval_seconds=0.05,
                    debounce_seconds=0.01,
                    min_interval_seconds=0.0,
                    quiet_tail_seconds=0.0,
                    suppress_during_callback=False,
                    once=True,
                    on_event=events_t2.append,
                )
            )
            await asyncio.wait_for(both_baselined.wait(), timeout=2.0)

            # Mutate ONLY background tab2 first -> tab2 watcher triggers, tab1 stays quiet.
            fake_browser.set_tab_state(target_id=tab2, title="(1) Inbox", digest="2222999922229999")
            r2 = await asyncio.wait_for(t2_task, timeout=3.0)
            assert r2.ok is True
            assert r2.data is not None and r2.data["target_id"] == tab2
            assert len(events_t2) == 1 and events_t2[0].target_id == tab2
            assert events_t1 == []

            # Active tab in profile state was NOT hijacked to tab2, and Target.activateTarget was NOT called.
            assert svc.get_store("default").load_state().active_target_id == tab1
            assert not any(c["method"] == "Target.activateTarget" for c in fake_browser.received_commands)

            # Now mutate tab1 -> tab1 watcher completes cleanly.
            fake_browser.set_tab_state(target_id=tab1, title="Dashboard Updated", digest="1111999911119999")
            r1 = await asyncio.wait_for(t1_task, timeout=3.0)
            assert r1.ok is True
            assert len(events_t1) == 1 and events_t1[0].target_id == tab1
        finally:
            await svc.close()


async def test_w2_scoped_digest_js_and_title_regex_filters_noise(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    expr, parsed_region, clean_sel = build_watch_digest_js(
        region="10,20,300,400",
        selector="#unread-list",
        include_excerpt=True,
        detect_health=True,
    )
    assert parsed_region == {"x": 10.0, "y": 20.0, "width": 300.0, "height": 400.0}
    assert clean_sel == "#unread-list"
    assert '"#unread-list"' in expr and "true" in expr

    with pytest.raises(InvalidArgsError):
        build_watch_digest_js(include_excerpt=True)
    with pytest.raises(InvalidArgsError):
        parse_overflow_mode("invalid")

    isolated_paths.ensure_profile_dirs("default")
    store = ProfileStateStore(isolated_paths.state_db_path("default"), profile="default", clock=fake_clock)
    events: list[WatchEvent] = []

    async with cdp_hub.make_http_client() as client:
        async with RawCdpSession(
            fake_browser.http_url,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            clock=fake_clock,
        ) as session:
            await session.ensure_single_tab()
            with pytest.raises(InvalidArgsError):
                PageChangeWatcher(session, store, title_regex="[unclosed")

            watcher = PageChangeWatcher(
                session,
                store,
                profile="default",
                cdp_port=fake_browser.port,
                modes=("title",),
                title_regex=r"\((\d+)\)",
                debounce_seconds=0.0,
                min_interval_seconds=0.0,
                quiet_tail_seconds=0.0,
                suppress_during_callback=False,
                on_event=events.append,
                clock=fake_clock,
            )
            watcher._running = True
            await watcher.refresh_baseline()

            # Noise title without unread count -> ignored.
            fake_browser.set_tab_state(title="Inbox - Online")
            assert await watcher.poll_once() is False

            # First unread count (1) -> triggers!
            fake_browser.set_tab_state(title="(1) Inbox - Online")
            assert await watcher.poll_once() is True
            assert watcher._debounce_task is not None
            await asyncio.wait_for(watcher._debounce_task, timeout=2.0)
            assert watcher._dispatch_task is not None
            await asyncio.wait_for(watcher._dispatch_task, timeout=2.0)
            assert len(events) == 1
            assert events[0].details["title_match"] == "1"

            # Same unread count with status noise -> ignored!
            fake_browser.set_tab_state(title="(1) Inbox - Typing...")
            assert await watcher.poll_once() is False

            # Unread count increments to (2) -> triggers!
            fake_browser.set_tab_state(title="(2) Inbox - Online")
            assert await watcher.poll_once() is True
            assert watcher._debounce_task is not None
            await asyncio.wait_for(watcher._debounce_task, timeout=2.0)
            assert watcher._dispatch_task is not None
            await asyncio.wait_for(watcher._dispatch_task, timeout=2.0)
            assert len(events) == 2
            assert events[1].details["title_match"] == "2"
            assert events[1].details["previous_title_match"] == "1"
            watcher.stop()


async def test_w3_ws_frame_filtering_blocks_heartbeats_and_never_leaks_payload(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    isolated_paths.ensure_profile_dirs("default")
    store = ProfileStateStore(isolated_paths.state_db_path("default"), profile="default", clock=fake_clock)
    events: list[WatchEvent] = []

    async with cdp_hub.make_http_client() as client:
        async with RawCdpSession(
            fake_browser.http_url,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            clock=fake_clock,
        ) as session:
            await session.ensure_single_tab()
            watcher = PageChangeWatcher(
                session,
                store,
                profile="default",
                cdp_port=fake_browser.port,
                modes=("network",),
                ws_url_contains="push-stream",
                payload_contains=['"type":"msg"'],
                payload_exclude=['"type":"pong"', "heartbeat"],
                min_bytes=8,
                debounce_seconds=0.0,
                min_interval_seconds=0.0,
                quiet_tail_seconds=0.0,
                suppress_during_callback=False,
                on_event=events.append,
                clock=fake_clock,
            )
            watcher._running = True
            await watcher.refresh_baseline()

            sid = session.sid
            await watcher.process_cdp_event(
                {"method": "Network.webSocketCreated", "sessionId": sid, "params": {"requestId": "ws-a", "url": "wss://example.invalid/metrics"}}
            )
            await watcher.process_cdp_event(
                {"method": "Network.webSocketCreated", "sessionId": sid, "params": {"requestId": "ws-b", "url": "wss://example.invalid/push-stream?v=2"}}
            )

            # 1. Wrong WS URL -> ignored.
            await watcher.process_cdp_event(
                {"method": "Network.webSocketFrameReceived", "sessionId": sid, "params": {"requestId": "ws-a", "response": {"opcode": 1, "payloadData": '{"type":"msg","body":"wrong-ws"}'}}}
            )
            # 2. Heartbeat excluded -> ignored.
            await watcher.process_cdp_event(
                {"method": "Network.webSocketFrameReceived", "sessionId": sid, "params": {"requestId": "ws-b", "response": {"opcode": 1, "payloadData": '{"type":"msg","heartbeat":true}'}}}
            )
            # 3. Missing required payload_contains -> ignored.
            await watcher.process_cdp_event(
                {"method": "Network.webSocketFrameReceived", "sessionId": sid, "params": {"requestId": "ws-b", "response": {"opcode": 1, "payloadData": '{"type":"ack","id":42}'}}}
            )
            await asyncio.sleep(0.03)
            assert events == []

            # 4. Matching WS message -> triggers WITHOUT echoing raw payload text!
            secret_marker = "SUPER_SECRET_WS_BODY_998877"
            await watcher.process_cdp_event(
                {
                    "method": "Network.webSocketFrameReceived",
                    "sessionId": sid,
                    "params": {
                        "requestId": "ws-b",
                        "response": {"opcode": 1, "payloadData": f'{{"type":"msg","text":"{secret_marker}"}}'},
                    },
                }
            )
            assert watcher._debounce_task is not None
            await asyncio.wait_for(watcher._debounce_task, timeout=2.0)
            assert watcher._dispatch_task is not None
            await asyncio.wait_for(watcher._dispatch_task, timeout=2.0)
            assert len(events) == 1
            serialized = events[0].model_dump_json()
            assert secret_marker not in serialized
            assert events[0].details["kind"] == "ws_frame"
            watcher.stop()


async def test_w4_include_region_diff_and_overflow_queue_serial_delivery(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    diff = compute_redacted_region_diff(
        "Unread 0",
        "Unread 2 bearer eyJhbGciOiJIUzI1NiJ9.payload123.sig456",
    )
    assert diff is not None
    assert diff["before"] == "Unread 0"
    assert "eyJhbGciOiJIUzI1NiJ9" not in diff["after"]
    assert "2" in diff["added"]

    isolated_paths.ensure_profile_dirs("default")
    store = ProfileStateStore(isolated_paths.state_db_path("default"), profile="default", clock=fake_clock)
    excerpts = iter(["Unread 0", "Unread 1 hello", "Unread 2 world"])

    events: list[WatchEvent] = []
    first_entered = asyncio.Event()
    all_done = asyncio.Event()
    cb_gate = asyncio.Event()
    in_flight = 0
    max_concurrent = 0

    async def _slow_cb(ev: WatchEvent) -> None:
        nonlocal in_flight, max_concurrent
        in_flight += 1
        max_concurrent = max(max_concurrent, in_flight)
        events.append(ev)
        if len(events) == 1:
            first_entered.set()
            await cb_gate.wait()
        elif len(events) >= 3:
            all_done.set()
        in_flight -= 1

    async with cdp_hub.make_http_client() as client:
        async with RawCdpSession(
            fake_browser.http_url,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            clock=fake_clock,
        ) as session:
            await session.ensure_single_tab()

            async def _stub_eval(_expr: str, *, await_promise: bool = False, timeout: float = 3.0) -> str:
                txt = next(excerpts, "Unread 2 world")
                return json.dumps({"url": "https://example.invalid/inbox", "title": "Inbox", "text_len": len(txt), "digest": f"dig_{len(txt)}_{txt[-3:]}", "excerpt": txt})

            session.evaluate_isolated = _stub_eval  # type: ignore[method-assign]
            watcher = PageChangeWatcher(
                session,
                store,
                profile="default",
                cdp_port=fake_browser.port,
                modes=("dom_digest", "network"),
                selector="#unread-badge",
                include_region_diff=True,
                overflow="queue",
                debounce_seconds=0.01,
                min_interval_seconds=0.0,
                quiet_tail_seconds=0.0,
                suppress_during_callback=False,
                on_event=_slow_cb,
                clock=fake_clock,
            )
            watcher._running = True
            await watcher.refresh_baseline()

            # Trigger event 1 and wait deterministically until it blocks in _slow_cb.
            watcher._schedule_signal("dom_digest", {"seq": 1})
            await asyncio.wait_for(first_entered.wait(), timeout=2.0)
            assert len(events) == 1
            assert events[0].details["region_diff"]["before"] == "Unread 0"
            assert "hello" in events[0].details["region_diff"]["added"]

            # While event 1 is still in flight, enqueue two distinct debounced batches deterministically.
            watcher._schedule_signal("network", {"seq": 2})
            assert watcher._debounce_task is not None
            await asyncio.wait_for(watcher._debounce_task, timeout=2.0)
            watcher._schedule_signal("network", {"seq": 3})
            assert watcher._debounce_task is not None
            await asyncio.wait_for(watcher._debounce_task, timeout=2.0)

            cb_gate.set()
            await asyncio.wait_for(all_done.wait(), timeout=2.0)
            assert len(events) == 3
            assert max_concurrent == 1
            assert [e.details["seq"] for e in events] == [1, 2, 3]
            watcher.stop()


async def test_w5_health_events_keep_alive_and_auto_reconnect(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    issues_auth = detect_generic_health_signals(
        {"url": "https://example.invalid/auth/login", "title": "Sign In", "has_password_input": True, "captcha_signal": ""},
        baseline_was_auth=False,
    )
    assert [k for k, _ in issues_auth] == ["session_expired"]

    issues_cap = detect_generic_health_signals(
        {"url": "https://example.invalid/inbox", "title": "Verify you are human", "has_password_input": False, "captcha_signal": "iframe:turnstile"},
        baseline_was_auth=False,
    )
    assert [k for k, _ in issues_cap] == ["captcha_detected"]

    # Test Target.targetDestroyed + keep-alive + auto_reconnect through BrowserService.watch.
    health_events: list[WatchEvent] = []
    change_events: list[WatchEvent] = []

    async def _fast_sleep(sec: float) -> None:
        fake_clock.advance(sec)
        await asyncio.sleep(min(0.02, max(0.002, float(sec))))

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            http_client=client,
            ws_factory=cdp_hub.ws_factory,
            clock=fake_clock,
            sleep_fn=_fast_sleep,
            keep_warm_sessions=False,
        )
        try:
            assert (await svc.start()).ok is True
            watch_task = asyncio.create_task(
                svc.watch(
                    modes=("title", "dom_digest"),
                    keep_alive=True,
                    keep_alive_interval_seconds=0.5,
                    auto_reconnect=True,
                    reconnect_backoff_seconds=0.05,
                    max_reconnect_attempts=5,
                    poll_interval_seconds=0.05,
                    debounce_seconds=0.01,
                    min_interval_seconds=0.0,
                    quiet_tail_seconds=0.0,
                    suppress_during_callback=False,
                    once=True,
                    on_event=change_events.append,
                    on_health_event=health_events.append,
                )
            )
            await asyncio.sleep(0.08)

            # Simulate transient CDP disconnect, wait briefly, then restore and trigger a page change.
            fake_browser.reachable = False
            for ws in list(fake_browser._sockets):
                ws.push_message({"method": "__oone_transport_disconnected__", "params": {"reason": "simulated drop"}})
            await asyncio.sleep(0.05)
            fake_browser.reachable = True
            await asyncio.sleep(0.12)

            fake_browser.set_tab_state(title="Recovered Update", digest="abcd1234ef567890")
            resp = await asyncio.wait_for(watch_task, timeout=4.0)
            assert resp.ok is True
            assert resp.data is not None
            assert resp.data["events_emitted"] == 1
            assert resp.data["reconnects"] == 1
            assert len(change_events) == 1 and change_events[0].title == "Recovered Update"
            health_kinds = [ev.sources[0] for ev in health_events]
            assert "cdp_disconnected" in health_kinds
            assert "reconnected" in health_kinds
            assert all(ev.event_kind == "health" for ev in health_events)
        finally:
            await svc.close()


async def test_w5_tab_closed_health_event_on_target_destroyed(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    isolated_paths.ensure_profile_dirs("default")
    store = ProfileStateStore(isolated_paths.state_db_path("default"), profile="default", clock=fake_clock)
    health_events: list[WatchEvent] = []

    async with cdp_hub.make_http_client() as client:
        async with RawCdpSession(
            fake_browser.http_url,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            clock=fake_clock,
        ) as session:
            await session.ensure_single_tab()
            watcher = PageChangeWatcher(
                session,
                store,
                profile="default",
                cdp_port=fake_browser.port,
                modes=("title",),
                keep_alive=True,
                on_health_event=health_events.append,
                clock=fake_clock,
            )
            watcher._running = True
            with pytest.raises(TargetNotFoundError):
                await watcher.process_cdp_event(
                    {"method": "Target.targetDestroyed", "params": {"targetId": session.tab_id}}
                )
            assert len(health_events) == 1
            assert health_events[0].event_kind == "health"
            assert health_events[0].sources == ["tab_closed"]


def test_watch_cli_parses_all_7x24_flags() -> None:
    parser = build_parser()
    args = parser.parse_args(
        [
            "watch",
            "--tab",
            "TAB_123",
            "--region",
            "0,0,300,600",
            "--selector",
            ".unread",
            "--title-regex",
            r"\(\d+\)",
            "--ws-url-contains",
            "push",
            "--payload-contains",
            "new_msg",
            "--payload-exclude",
            "pong",
            "--include-region-diff",
            "--overflow",
            "queue",
            "--max-queue-size",
            "16",
            "--keep-alive",
            "--keep-alive-interval",
            "30",
            "--auto-reconnect",
            "--reconnect-backoff",
            "1.5",
            "--max-reconnect-attempts",
            "10",
            "--on-health-exec-json",
            '["echo","alert"]',
            "--once",
        ]
    )
    assert args.target_id == "TAB_123"
    assert args.region == "0,0,300,600"
    assert args.selector == ".unread"
    assert args.title_regex == r"\(\d+\)"
    assert args.ws_url_contains == "push"
    assert args.payload_contains == ["new_msg"]
    assert args.payload_exclude == ["pong"]
    assert args.include_region_diff is True
    assert args.overflow == "queue"
    assert args.max_queue_size == 16
    assert args.keep_alive is True
    assert args.keep_alive_interval == 30.0
    assert args.auto_reconnect is True
    assert args.reconnect_backoff == 1.5
    assert args.max_reconnect_attempts == 10
    assert args.on_health_exec_json == '["echo","alert"]'
    assert args.once is True
