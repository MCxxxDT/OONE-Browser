"""Offline tests for generic zero-LLM PageChangeWatcher, debounce, and cross-process self-suppression."""

from __future__ import annotations

import asyncio

import pytest

from oone_browser.core.clock import FakeClock
from oone_browser.core.transport import RawCdpSession
from oone_browser.errors import InvalidArgsError
from oone_browser.models import WatchEvent
from oone_browser.paths import BrowserPaths
from oone_browser.state_store import ProfileStateStore
from oone_browser.watcher import PageChangeWatcher, parse_exec_argv, parse_watch_modes

from fake_cdp import FakeCdpBrowser, FakeCdpHub


def test_parse_watch_modes_and_exec_argv() -> None:
    assert parse_watch_modes("nav,title,dom_digest,nav") == ("nav", "title", "dom_digest")
    with pytest.raises(InvalidArgsError):
        parse_watch_modes("unknown_mode")

    assert parse_exec_argv(exec_json='["python", "script with space.py", "--once"]') == [
        "python",
        "script with space.py",
        "--once",
    ]
    with pytest.raises(InvalidArgsError):
        parse_exec_argv(exec_cmd="echo hi", exec_json='["echo", "hi"]')
    with pytest.raises(InvalidArgsError):
        parse_exec_argv(exec_json="not-json")


async def test_watcher_debounce_merges_bursts_and_never_starves_on_short_poll(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    isolated_paths.ensure_profile_dirs("default")
    store = ProfileStateStore(isolated_paths.state_db_path("default"), profile="default", clock=fake_clock)
    events: list[WatchEvent] = []

    poll_started = asyncio.Event()

    async def _fast_sleep(sec: float) -> None:
        poll_started.set()
        fake_clock.advance(sec)
        await asyncio.sleep(min(0.2, max(0.002, float(sec))))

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
                modes=("nav", "title", "dom_digest", "network"),
                min_bytes=16,
                debounce_seconds=0.16,
                min_interval_seconds=0.0,
                poll_interval_seconds=0.05,
                quiet_tail_seconds=0.0,
                suppress_during_callback=False,
                on_event=events.append,
                clock=fake_clock,
                sleep_fn=_fast_sleep,
            )

            async def _trigger_changes() -> None:
                await poll_started.wait()
                # Mutate title + digest + send a WS control frame (ignored) + real data frame.
                fake_browser.set_tab_state(title="(1) Updated", digest="1111222233334444")
                fake_browser.push_event(
                    "Network.webSocketCreated",
                    {"requestId": "ws1", "url": "wss://example.invalid/stream"},
                    session_id=session.sid,
                )
                # Opcode 9 (ping control frame) must be ignored.
                fake_browser.push_event(
                    "Network.webSocketFrameReceived",
                    {"requestId": "ws1", "response": {"opcode": 9, "payloadData": "ping-control-frame-data"}},
                    session_id=session.sid,
                )
                # Real text frame >= 16 bytes triggers network source.
                fake_browser.push_event(
                    "Network.webSocketFrameReceived",
                    {"requestId": "ws1", "response": {"opcode": 1, "payloadData": '{"type":"update","n":1}'}},
                    session_id=session.sid,
                )

            driver_task = asyncio.create_task(_trigger_changes())
            emitted = await asyncio.wait_for(watcher.run(max_events=1), timeout=3.0)
            await driver_task

    assert emitted == 1
    assert len(events) == 1
    ev = events[0]
    assert ev.title == "(1) Updated"
    assert ev.previous_title == "Home Page"
    assert ev.digest_changed is True
    assert set(ev.sources) >= {"title", "dom_digest"}


async def test_watcher_cross_process_self_suppression_rebaselines_without_self_trigger(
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
                modes=("title", "dom_digest"),
                debounce_seconds=0.0,
                min_interval_seconds=0.0,
                quiet_tail_seconds=0.0,
                suppress_during_callback=False,
                on_event=events.append,
                clock=fake_clock,
            )
            watcher._running = True
            await watcher.refresh_baseline()

            # Another CLI process acquires suppression lease and mutates the page.
            lease = store.acquire_suppression_lease(reason="click", ttl_seconds=10.0)
            fake_browser.set_tab_state(title="Self Action Result", digest="aaaa0000bbbb1111")
            assert await watcher.poll_once() is False

            # Lease released + trailing window expires -> next poll silently re-baselines (NO event!).
            store.release_suppression_lease(lease, trailing_seconds=2.0)
            assert await watcher.poll_once() is False
            fake_clock.advance(2.5)
            assert await watcher.poll_once() is False
            await asyncio.sleep(0.02)
            assert events == []

            # Now a genuinely external change arrives -> MUST trigger cleanly!
            fake_browser.set_tab_state(title="External Incoming Update", digest="cccc2222dddd3333")
            assert await watcher.poll_once() is True
            await asyncio.sleep(0.05)
            assert len(events) == 1
            assert events[0].title == "External Incoming Update"
            watcher.stop()
