"""Offline tests for v0.12.0 residual QA fixes: overlay/tour detection, AX coherence, read clipping, logs XHR/redaction, and docs."""

from __future__ import annotations

import json
from pathlib import Path

from oone_browser import __version__
from oone_browser.core.redaction import REDACTED, redact_url
from oone_browser.diagnostics import _expand_initiator_tokens, collect_page_logs
from oone_browser.models import ElementBounds, SnapshotElement
from oone_browser.page_read import _READ_TEXT_JS_TEMPLATE, read_page_text
from oone_browser.snapshot import _format_compact_snapshot
from oone_browser.snapshot_audit import _AX_VISIBILITY_AUDIT_JS_TEMPLATE, audit_ax_elements_visibility_detailed
from oone_browser.snapshot_dom import _DOM_SUPPLEMENT_JS_TEMPLATE, merge_dom_supplement


def test_residual_4_initiator_xhr_maps_to_xmlhttprequest_and_redacts_identity_keys() -> None:
    assert "xmlhttprequest" in _expand_initiator_tokens("fetch,xhr")
    assert "xhr" in _expand_initiator_tokens("xmlhttprequest")

    dirty = (
        "https://example.invalid/api/thread?"
        "bossId=c7ceb2727deadbeef&encryptBossId=enc123456&openId=op_999&seller_id=s_88&page=2&item_id=42"
    )
    clean = redact_url(dirty)
    assert "c7ceb2727deadbeef" not in clean
    assert "enc123456" not in clean
    assert "op_999" not in clean
    assert "s_88" not in clean
    assert f"bossId={REDACTED}" in clean
    assert f"encryptBossId={REDACTED}" in clean
    assert "page=2" in clean
    assert "item_id=42" in clean


async def test_residual_4_collect_page_logs_matches_xmlhttprequest_with_xhr_flag() -> None:
    class _StubDiagSession:
        tab_id = "tab-xhr-1"
        events: list[dict[str, object]] = []

        async def evaluate_isolated(self, _expr: str, *, await_promise: bool = False, timeout: float = 5.0) -> str:
            return json.dumps(
                {
                    "kind": "oone_page_diagnostics",
                    "current_url": "https://example.invalid/inbox",
                    "ready_state": "complete",
                    "navigation": [],
                    "resources": [
                        {
                            "url": "https://example.invalid/api/messages?bossId=secret123&page=1",
                            "initiator": "xmlhttprequest",
                            "status": 200,
                            "transfer_bytes": 512,
                            "duration_ms": 34,
                        },
                        {
                            "url": "https://example.invalid/static/track.gif",
                            "initiator": "img",
                            "status": 200,
                            "transfer_bytes": 43,
                            "duration_ms": 5,
                        },
                    ],
                    "visible_alerts": [],
                }
            )

    res = await collect_page_logs(
        _StubDiagSession(),  # type: ignore[arg-type]
        initiator="fetch,xhr",
        exclude_url="track.gif",
    )
    perf = res["performance_resources"]
    assert len(perf) == 1
    assert perf[0]["initiator"] == "xmlhttprequest"
    assert "secret123" not in perf[0]["url"]
    assert f"bossId={REDACTED}" in perf[0]["url"]
    assert "page=1" in perf[0]["url"]


async def test_residual_1_and_3_overlay_audit_coherence_and_banner() -> None:
    assert "isNameCoherent" in _AX_VISIBILITY_AUDIT_JS_TEMPLATE
    assert "overlay_occluded" in _AX_VISIBILITY_AUDIT_JS_TEMPLATE
    assert "collectElementsAtPoint" in _AX_VISIBILITY_AUDIT_JS_TEMPLATE
    assert "isWatermarkLike" in _AX_VISIBILITY_AUDIT_JS_TEMPLATE
    assert "isBlockingBackdrop" in _AX_VISIBILITY_AUDIT_JS_TEMPLATE
    assert "dvw * 0.72" in _DOM_SUPPLEMENT_JS_TEMPLATE
    assert "overlay_detected" in _DOM_SUPPLEMENT_JS_TEMPLATE
    assert "isTopOrBottomBar" in _DOM_SUPPLEMENT_JS_TEMPLATE
    assert "pushUploadProxy" in _DOM_SUPPLEMENT_JS_TEMPLATE
    assert "HARD_CLIP_OVERFLOWS" in _READ_TEXT_JS_TEMPLATE
    assert "walkSubtree" in _READ_TEXT_JS_TEMPLATE
    assert "overlay_backdrop_detected" in _READ_TEXT_JS_TEMPLATE
    assert "collectElementsAtPoint" in _READ_TEXT_JS_TEMPLATE
    assert "aria-hidden" not in _AX_VISIBILITY_AUDIT_JS_TEMPLATE
    assert "aria-hidden" not in _READ_TEXT_JS_TEMPLATE

    class _StubAuditSession:
        async def evaluate_isolated(self, _expr: str, *, timeout: float = 2.0) -> str:
            return json.dumps({"dropped": [0], "cleaned": {}, "overlay_occluded": 12})

    els = [
        SnapshotElement(
            ref="@e1",
            role="button",
            name="Hidden Menu Button",
            bounds=ElementBounds(x=600, y=280, width=90, height=32, center_x=645, center_y=296),
        ),
        SnapshotElement(
            ref="@e2",
            role="button",
            name="Got It",
            bounds=ElementBounds(x=820, y=540, width=84, height=32, center_x=862, center_y=556),
        ),
    ]
    kept, occluded = await audit_ax_elements_visibility_detailed(
        _StubAuditSession(),  # type: ignore[arg-type]
        els,
        include_offscreen=False,
        vp_w=1280,
        vp_h=800,
    )
    assert [e.name for e in kept] == ["Got It"]
    assert occluded == 12

    banner_txt = _format_compact_snapshot(
        url="https://example.invalid/chat",
        title="Chat",
        vp_w=1280,
        vp_h=800,
        page_tab_count=1,
        elements=[],
        offscreen_count=40,
        truncated=False,
        overlay_detected=True,
        occluded_count=12,
    )
    assert "[OVERLAY]" in banner_txt
    assert "12 occluded_by_overlay" in banner_txt
    assert "offscreen" not in banner_txt


async def test_residual_1_read_reports_overlay_backdrop_flag() -> None:
    class _StubReadSession:
        tab_id = "tab-rd-1"

        async def evaluate_isolated(self, _expr: str, *, await_promise: bool = False, timeout: float = 4.0) -> str:
            return json.dumps(
                {
                    "url": "https://example.invalid/chat",
                    "title": "Chat",
                    "ready_state": "complete",
                    "is_top": True,
                    "viewport_w": 1280,
                    "viewport_h": 800,
                    "scroll_x": 0,
                    "scroll_y": 0,
                    "text": "Onboarding Guide\nGot it",
                    "pua_spans": [],
                    "overlay_backdrop_detected": True,
                    "truncated": False,
                }
            )

    res = await read_page_text(_StubReadSession())  # type: ignore[arg-type]
    assert res["overlay_backdrop_detected"] is True
    assert "Onboarding Guide" in res["text"]


def test_residual_2_version_and_skill_docs_synchronized() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    assert __version__ == "0.12.1"
    pyproject = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    assert f'version = "{__version__}"' in pyproject

    skill_md = (repo_root / "skills" / "oone-browser" / "SKILL.md").read_text(encoding="utf-8")
    cli_ref = (repo_root / "skills" / "oone-browser" / "references" / "cli-reference.md").read_text(encoding="utf-8")
    watch_ref = (repo_root / "skills" / "oone-browser" / "references" / "watch-recipes.md").read_text(encoding="utf-8")

    assert f'version: "{__version__}"' in skill_md
    for token in ("tab close", "hover", "--reset-pacing", "pua_spans", "follow_new_tab", "--initiator fetch,xhr"):
        assert token in skill_md
        assert token in cli_ref
    for token in ("--url-pattern", "--selector", "--title-regex", "--ws-url-contains", "--payload-exclude", "--include-region-diff", "--overflow", "--keep-alive", "--auto-reconnect", "--on-health-exec"):
        assert token in watch_ref


def test_issue45_modal_close_button_with_aria_label_and_inner_svg_not_duplicated() -> None:
    # 1. DOM tryPushClose checks interactive ancestor aria-label/title/aria-labelledby/text before emitting close (icon).
    assert "el.parentElement.closest('button, [role=\"button\"], a')" in _DOM_SUPPLEMENT_JS_TEMPLATE
    assert "aria-labelledby" in _DOM_SUPPLEMENT_JS_TEMPLATE

    # 2. Merge-layer containment dedup drops synthetic `close (icon)` nested inside AX named close button.
    elements = [
        SnapshotElement(
            ref="",
            role="button",
            name="关闭",
            bounds=ElementBounds(x=776.0, y=328.0, width=56.0, height=43.0, center_x=804.0, center_y=349.5),
            focusable=True,
        ),
        SnapshotElement(
            ref="",
            role="link",
            name="Promo Banner Card",
            bounds=ElementBounds(x=100.0, y=100.0, width=320.0, height=200.0, center_x=260.0, center_y=200.0),
            focusable=True,
        ),
    ]
    dom_clickables = [
        # Duplicate inner <svg> inside AX button "关闭" -> MUST be dropped.
        {"role": "button", "x": 796.0, "y": 340.0, "w": 16.0, "h": 16.0, "text": "close (icon)", "disabled": False},
        # Independent close icon inside a large promo card corner -> MUST be kept!
        {"role": "button", "x": 392.0, "y": 108.0, "w": 20.0, "h": 20.0, "text": "close (icon)", "disabled": False},
        # Standalone unlabeled modal close icon (no AX button covering it) -> MUST be kept!
        {"role": "button", "x": 920.0, "y": 210.0, "w": 24.0, "h": 24.0, "text": "close (icon)", "disabled": False},
    ]
    merge_dom_supplement(
        elements,
        dom_clickables,
        [],
        include_offscreen=False,
        vp_w=1280.0,
        vp_h=800.0,
    )
    close_buttons = [(el.name, el.bounds.x, el.bounds.y) for el in elements if el.role == "button"]
    assert ("关闭", 776.0, 328.0) in close_buttons
    assert ("close (icon)", 796.0, 340.0) not in close_buttons
    assert ("close (icon)", 392.0, 108.0) in close_buttons
    assert ("close (icon)", 920.0, 210.0) in close_buttons
