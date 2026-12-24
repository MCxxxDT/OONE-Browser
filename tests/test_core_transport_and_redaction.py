"""Offline unit tests for core CDP transport guardrails and secret/URL redaction."""

from __future__ import annotations

import pytest

from oone_browser.core.clock import FakeClock
from oone_browser.core.redaction import REDACTED, redact_mapping, redact_text, redact_url
from oone_browser.core.transport import (
    FORBIDDEN_CDP_METHODS,
    RawCdpSession,
    discover_cdp_version,
)
from oone_browser.errors import BrowserConnectionError, ForbiddenCdpMethodError, TargetNotFoundError

from fake_cdp import FakeCdpBrowser, FakeCdpHub


async def test_forbidden_cdp_methods_physically_blocked(
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    fake_clock: FakeClock,
) -> None:
    async with cdp_hub.make_http_client() as client:
        async with RawCdpSession(
            fake_browser.http_url,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            clock=fake_clock,
        ) as session:
            for forbidden in FORBIDDEN_CDP_METHODS:
                with pytest.raises(ForbiddenCdpMethodError):
                    await session.send(forbidden)
                with pytest.raises(ForbiddenCdpMethodError):
                    await session.send(forbidden.lower())
    sent_methods = {c["method"] for c in fake_browser.received_commands}
    assert sent_methods.isdisjoint(FORBIDDEN_CDP_METHODS)


async def test_stale_target_invalidates_session_and_resets_domain_refcounts(
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    fake_clock: FakeClock,
) -> None:
    invalidated: list[str | None] = []
    attached: list[str | None] = []

    async with cdp_hub.make_http_client() as client:
        async with RawCdpSession(
            fake_browser.http_url,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            clock=fake_clock,
        ) as session:
            session.add_invalidation_listener(invalidated.append)
            session.add_attach_listener(attached.append)

            await session.ensure_single_tab()
            assert len(attached) == 1
            first_sid = session.sid
            assert first_sid is not None

            await session.retain_network_domain()
            await session.retain_page_domain()

            fake_browser.fail_next_error["Runtime.evaluate"] = {
                "code": -32001,
                "message": "Session with given id not found",
            }
            with pytest.raises(TargetNotFoundError):
                await session.evaluate("document.title")

            assert session.sid is None
            assert invalidated == [first_sid]

            # Re-attaching must re-send Network.enable cleanly because refcount was reset to 0.
            fake_browser.received_commands.clear()
            await session.ensure_single_tab()
            await session.retain_network_domain()
            assert any(c["method"] == "Network.enable" for c in fake_browser.received_commands)


async def test_discover_cdp_version_unreachable_raises(cdp_hub: FakeCdpHub) -> None:
    async with cdp_hub.make_http_client() as client:
        with pytest.raises(BrowserConnectionError):
            await discover_cdp_version("http://127.0.0.1:9999", http_client=client)


def test_redaction_url_text_and_nested_secret_subtrees() -> None:
    dirty_url = "https://alice:topsecret@example.invalid/u/alice@example.invalid?token=abc123&page=2#access_token=xyz999"
    clean_url = redact_url(dirty_url)
    assert "topsecret" not in clean_url
    assert "abc123" not in clean_url
    assert "xyz999" not in clean_url
    assert "alice@example.invalid" not in clean_url
    assert f"token={REDACTED}" in clean_url
    assert "%5BREDACTED%5D" not in clean_url
    assert "page=2" in clean_url

    dirty_text = "Cookie: sid=123; a=b; c=d\nAuthorization: Bearer eyJhbGciOiJIUzI1NiJ9.abcdef\nPhone 13812345678"
    clean_text = redact_text(dirty_text)
    assert "sid=123" not in clean_text
    assert "c=d" not in clean_text
    assert "eyJhbGciOiJIUzI1NiJ9" not in clean_text
    assert "13812345678" not in clean_text

    nested = {
        "cookies": [{"name": "sid", "value": "plain_cookie_secret"}],
        "normal_field": "safe",
        "credentials": {"nested_list": ["secret1", "secret2"]},
    }
    clean_map = redact_mapping(nested)
    assert clean_map["normal_field"] == "safe"
    assert clean_map["cookies"][0]["value"] == REDACTED
    assert clean_map["credentials"]["nested_list"] == [REDACTED, REDACTED]
