"""Shared deterministic offline pytest fixtures."""

from __future__ import annotations

import os
from pathlib import Path
import random

import pytest

from oone_browser.core.clock import FakeClock
import oone_browser.core.window_host as window_host_mod
from oone_browser.paths import BrowserPaths

from fake_cdp import FakeCdpBrowser, FakeCdpHub


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-e2e",
        action="store_true",
        default=False,
        help="Run real headless Chromium E2E tests (also enabled by OONE_RUN_E2E=1).",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    env_flag = os.environ.get("OONE_RUN_E2E", "").strip().lower() in {"1", "true", "yes", "on"}
    if config.getoption("--run-e2e") or env_flag:
        return
    skip_e2e = pytest.mark.skip(reason="real Chrome E2E test skipped by default (pass --run-e2e or OONE_RUN_E2E=1)")
    for item in items:
        if "e2e" in item.keywords:
            item.add_marker(skip_e2e)


@pytest.fixture(autouse=True)
def _stub_os_window_probes(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep all unit tests 100% offline with zero OS netstat/Win32/ps window probes."""
    if request.node.get_closest_marker("e2e") is not None:
        return
    monkeypatch.setattr(window_host_mod, "query_win32_window_visibility", lambda _port: "visible_unfocused")
    monkeypatch.setattr(window_host_mod, "count_browser_windows", lambda _port: 1)
    monkeypatch.setattr(window_host_mod, "bring_win32_browser_to_front", lambda _port: (True, [1001]))
    monkeypatch.setattr(window_host_mod, "find_profile_browser_processes", lambda _dir: [])
    monkeypatch.setattr(window_host_mod, "listening_pids_on_port", lambda _port: set())
    monkeypatch.setattr(window_host_mod, "_is_pid_alive", lambda _pid: False)
    monkeypatch.setattr(window_host_mod, "_signal_pid_sync", lambda _pid, force=False: None)


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def isolated_paths(tmp_path: Path) -> BrowserPaths:
    # Include spaces in runtime directory path to verify space-path compatibility everywhere.
    return BrowserPaths(data_dir=tmp_path / "OONE Browser Test Data")


@pytest.fixture
def fake_rng() -> random.Random:
    return random.Random(42)


@pytest.fixture
def cdp_hub() -> FakeCdpHub:
    return FakeCdpHub()


@pytest.fixture
def fake_browser(cdp_hub: FakeCdpHub) -> FakeCdpBrowser:
    return cdp_hub.register(FakeCdpBrowser(port=9222))
