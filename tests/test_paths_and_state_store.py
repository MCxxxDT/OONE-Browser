"""Offline unit tests for BrowserPaths, SQLite WAL state store, leases, and advisory file lock."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3

import pytest

from oone_browser.core.clock import FakeClock
from oone_browser.errors import InvalidArgsError, LockTimeoutError
from oone_browser.models import PacingSnapshot
from oone_browser.paths import BrowserPaths, ENV_DATA_DIR
from oone_browser.state_store import CrossProcessFileLock, ProfileStateStore


def test_browser_paths_space_compatibility_and_traversal_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "Dir With Spaces" / "oone browser"
    monkeypatch.setenv(ENV_DATA_DIR, str(root))
    paths = BrowserPaths()
    assert paths.root == root.resolve()

    pdir = paths.ensure_profile_dirs("work profile")
    assert pdir.is_dir()
    assert paths.chrome_profile_dir("work profile").is_dir()
    assert paths.screenshots_dir("work profile").is_dir()

    for bad in ("", " ", "..", ".", "a/b", "a\\b", "bad.", "bad:name"):
        with pytest.raises(InvalidArgsError):
            paths.profile_dir(bad)


def test_state_store_wal_persistence_and_crash_safe_suppression_leases(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
) -> None:
    isolated_paths.ensure_profile_dirs("default")
    db_path = isolated_paths.state_db_path("default")
    store = ProfileStateStore(db_path, profile="default", clock=fake_clock)
    store.initialize()

    # Verify WAL journal mode is enabled and connections do not leak open handles on Windows.
    with closing(sqlite3.connect(str(db_path))) as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(mode).lower() == "wal"

    store.update_session(
        cdp_http="http://127.0.0.1:9335",
        cdp_port=9335,
        ownership="managed",
        active_target_id="tab-1",
        owned_pids=[1234, 5678],
    )
    store.update_cursor(220.5, 340.0)
    store.record_pacing(
        PacingSnapshot(
            consecutive_actions=3,
            total_actions=7,
            micro_rest_count=1,
            last_action_at_utc=fake_clock.now().timestamp(),
            recent_action_timestamps=[fake_clock.now().timestamp()],
            next_recommended_cooldown_seconds=18.5,
        )
    )

    # Reload via a brand-new store instance (simulating next short-lived CLI process).
    store2 = ProfileStateStore(db_path, profile="default", clock=fake_clock)
    loaded = store2.load_state()
    assert loaded.cdp_port == 9335
    assert loaded.ownership == "managed"
    assert loaded.active_target_id == "tab-1"
    assert loaded.owned_pids == [1234, 5678]
    assert (loaded.cursor_x, loaded.cursor_y) == (220.5, 340.0)
    assert loaded.pacing.consecutive_actions == 3
    assert loaded.pacing.total_actions == 7

    # Cross-process suppression lease + trailing window + TTL crash recovery.
    assert store2.is_suppressed_now()[0] is False
    lease_id = store.acquire_suppression_lease(reason="click", ttl_seconds=10.0)
    assert store2.is_suppressed_now()[0] is True
    store.release_suppression_lease(lease_id, trailing_seconds=2.5)
    assert store2.is_suppressed_now()[0] is True
    fake_clock.advance(3.0)
    assert store2.is_suppressed_now()[0] is False

    # Simulated crashed process never releases its lease -> expires cleanly after TTL.
    store.acquire_suppression_lease(reason="crashed_cli", ttl_seconds=5.0)
    assert store2.is_suppressed_now()[0] is True
    fake_clock.advance(6.0)
    assert store2.is_suppressed_now()[0] is False

    # Control status persistence.
    store.set_control_status("paused", reason="user_handoff")
    dec = store2.get_control_status()
    assert dec.status == "paused"
    assert dec.reason == "user_handoff"


async def test_cross_process_file_lock_contention_timeout(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
) -> None:
    lock_path = isolated_paths.action_lock_path("default")
    lock1 = CrossProcessFileLock(lock_path, timeout=0.5, poll_interval=0.02, clock=fake_clock)
    lock2 = CrossProcessFileLock(lock_path, timeout=0.1, poll_interval=0.02, clock=fake_clock)

    async with lock1.acquire():
        with pytest.raises(LockTimeoutError):
            async with lock2.acquire():
                pass

    # Once released, lock2 acquires cleanly.
    async with lock2.acquire():
        pass


def test_state_store_initialize_closes_sqlite_handle_cleanly(
    tmp_path: Path,
    fake_clock: FakeClock,
) -> None:
    db_path = tmp_path / "ephemeral" / "state.sqlite"
    store = ProfileStateStore(db_path, profile="ephemeral", clock=fake_clock)
    store.initialize()
    assert db_path.exists()
    # On Windows, unlinking immediately after initialize() fails with WinError 32 if handle leaked.
    db_path.unlink()
    assert not db_path.exists()
