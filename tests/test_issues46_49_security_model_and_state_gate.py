"""Regression tests for Issue #46 (`state import` external-browser gate), Issue #49 (`SECURITY_MODEL.md`),
and macOS O(1) `get_pid_start_time` (`PROC_PIDTBSDINFO`) overlay liveness parity.
"""

from __future__ import annotations

import ctypes
import json
from pathlib import Path
import random
import struct
from typing import Any
from unittest.mock import patch

import pytest

from oone_browser.cli import execute_cli_args
from oone_browser.compact_output import format_compact_response
from oone_browser.core.clock import FakeClock
from oone_browser.core.transport import RawCdpSession
from oone_browser.errors import EXIT_CODE_BY_ERROR, ErrorCode
from oone_browser.mcp_server import create_mcp_server
from oone_browser.overlay.protocol import _get_pid_start_time_darwin
from oone_browser.paths import BrowserPaths
from oone_browser.service import BrowserService

from fake_cdp import FakeCdpBrowser, FakeCdpHub

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_sample_state_file(tmp_path: Path, *, cookie_secret: str, ls_secret: str) -> Path:
    state_file = tmp_path / "sample_state.json"
    state_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "origin": "https://portal.example.invalid",
                "cookies": [
                    {
                        "name": "session_id",
                        "value": cookie_secret,
                        "domain": ".portal.example.invalid",
                        "path": "/",
                        "secure": True,
                    },
                    {
                        "name": "prefs",
                        "value": "dark",
                        "url": "https://cdn.example.invalid/assets",
                    },
                ],
                "local_storage": {
                    "auth_token": ls_secret,
                    "user_alice@example.invalid": "profile",
                },
                "session_storage": {
                    "draft_id": "d-42",
                },
            }
        ),
        encoding="utf-8",
    )
    return state_file


async def test_issue46_state_import_blocks_external_and_supports_dry_run_and_override(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Attached external browser blocks `state import` by default, previews via `--dry-run`, allows via `--allow-external`."""
    cookie_secret = "COOKIE_SECRET_EXTERNAL_GATE_9911"
    ls_secret = "LS_SECRET_EXTERNAL_GATE_8822"
    state_file = _write_sample_state_file(tmp_path, cookie_secret=cookie_secret, ls_secret=ls_secret)

    set_cookies_calls: list[list[dict[str, Any]]] = []
    storage_writes: list[str] = []
    orig_handle = FakeCdpBrowser.handle_command
    orig_eval = RawCdpSession.evaluate_isolated

    def _patched_handle(self: FakeCdpBrowser, msg: dict[str, Any]) -> dict[str, Any]:
        if msg.get("method") == "Network.setCookies":
            set_cookies_calls.append(list((msg.get("params") or {}).get("cookies") or []))
            return {"id": msg["id"], "result": {}}
        return orig_handle(self, msg)

    async def _patched_eval(self: RawCdpSession, expression: str, **kwargs: Any) -> Any:
        if "oone_storage_write" in expression:
            storage_writes.append(expression)
            return json.dumps(
                {
                    "kind": "oone_storage_write",
                    "local_storage_imported": 2,
                    "session_storage_imported": 1,
                }
            )
        return await orig_eval(self, expression, **kwargs)

    monkeypatch.setattr(FakeCdpBrowser, "handle_command", _patched_handle)
    monkeypatch.setattr(RawCdpSession, "evaluate_isolated", _patched_eval)

    assert EXIT_CODE_BY_ERROR[ErrorCode.EXTERNAL_STATE_IMPORT_BLOCKED] == 13

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            rng=fake_rng,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        start_resp = await svc.start()
        assert start_resp.ok is True and start_resp.meta.ownership == "external"

        # 1. Default call on external browser fails closed with redacted preview and zero writes.
        r_blk, code_blk = await execute_cli_args(["state", "import", "--file", str(state_file)], service=svc)
        assert r_blk.ok is False and code_blk == 13
        assert r_blk.meta.ownership == "external"
        assert r_blk.error is not None
        assert r_blk.error.code == ErrorCode.EXTERNAL_STATE_IMPORT_BLOCKED.value
        assert r_blk.error.recoverable is True
        assert r_blk.error.details["ownership"] == "external"
        assert r_blk.error.details["cdp_port"] == 9222
        assert r_blk.error.details["allow_external_required"] is True
        assert r_blk.error.details["cookie_count"] == 2
        assert r_blk.error.details["cookie_domains"] == [".portal.example.invalid", "cdn.example.invalid"]
        assert r_blk.error.details["local_storage_count"] == 2
        assert r_blk.error.details["session_storage_count"] == 1
        assert r_blk.error.details["secrets_redacted_from_stdout"] is True
        blk_json = r_blk.model_dump_json()
        blk_compact = format_compact_response(r_blk.model_dump())
        assert cookie_secret not in blk_json and ls_secret not in blk_json
        assert cookie_secret not in blk_compact and ls_secret not in blk_compact
        assert "EXTERNAL_STATE_IMPORT_BLOCKED" in blk_compact
        assert ".portal.example.invalid" in blk_compact
        assert set_cookies_calls == [] and storage_writes == []

        # 2. `--dry-run` succeeds without writing cookies or storage and redacts sensitive storage keys.
        r_dry, code_dry = await execute_cli_args(
            ["state", "import", "--file", str(state_file), "--dry-run"],
            service=svc,
        )
        assert r_dry.ok is True and code_dry == 0
        assert r_dry.data is not None
        assert r_dry.data["dry_run"] is True
        assert r_dry.data["imported"] is False
        assert r_dry.data["ownership"] == "external"
        assert r_dry.data["requires_allow_external"] is True
        assert r_dry.data["would_be_blocked"] is True
        assert r_dry.data["cookie_domains"] == [".portal.example.invalid", "cdn.example.invalid"]
        dry_json = r_dry.model_dump_json()
        assert cookie_secret not in dry_json and ls_secret not in dry_json
        assert "alice@example.invalid" not in dry_json
        assert set_cookies_calls == [] and storage_writes == []

        # 3. `--allow-external` performs the import and marks `allow_external_used=True`.
        r_ok, code_ok = await execute_cli_args(
            ["state", "import", "--file", str(state_file), "--allow-external"],
            service=svc,
        )
        assert r_ok.ok is True and code_ok == 0
        assert r_ok.data is not None
        assert r_ok.data["imported"] is True
        assert r_ok.data["dry_run"] is False
        assert r_ok.data["ownership"] == "external"
        assert r_ok.data["allow_external_used"] is True
        assert r_ok.data["cookies_imported"] == 2
        assert r_ok.data["cookie_domains"] == [".portal.example.invalid", "cdn.example.invalid"]
        assert r_ok.data["local_storage_imported"] == 2
        assert r_ok.data["session_storage_imported"] == 1
        assert cookie_secret not in r_ok.model_dump_json() and ls_secret not in r_ok.model_dump_json()
        assert len(set_cookies_calls) == 1 and len(set_cookies_calls[0]) == 2
        assert len(storage_writes) == 1


async def test_issue46_state_import_managed_browser_allowed_without_flag(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Managed isolated browsers (`ownership == 'managed'`) allow `state import` directly without `--allow-external`."""
    cookie_secret = "MANAGED_COOKIE_SECRET_5544"
    ls_secret = "MANAGED_LS_SECRET_6633"
    state_file = _write_sample_state_file(tmp_path, cookie_secret=cookie_secret, ls_secret=ls_secret)

    set_cookies_calls: list[list[dict[str, Any]]] = []
    orig_handle = FakeCdpBrowser.handle_command
    orig_eval = RawCdpSession.evaluate_isolated

    def _patched_handle(self: FakeCdpBrowser, msg: dict[str, Any]) -> dict[str, Any]:
        if msg.get("method") == "Network.setCookies":
            set_cookies_calls.append(list((msg.get("params") or {}).get("cookies") or []))
            return {"id": msg["id"], "result": {}}
        return orig_handle(self, msg)

    async def _patched_eval(self: RawCdpSession, expression: str, **kwargs: Any) -> Any:
        if "oone_storage_write" in expression:
            return json.dumps({"kind": "oone_storage_write", "local_storage_imported": 2, "session_storage_imported": 1})
        return await orig_eval(self, expression, **kwargs)

    monkeypatch.setattr(FakeCdpBrowser, "handle_command", _patched_handle)
    monkeypatch.setattr(RawCdpSession, "evaluate_isolated", _patched_eval)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            rng=fake_rng,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()
        svc.get_store("default").update_session(
            cdp_http=fake_browser.http_url,
            cdp_port=9222,
            ownership="managed",
        )

        # Dry-run on managed reports `requires_allow_external=False` and `would_be_blocked=False`.
        r_dry = await svc.state_import(str(state_file), dry_run=True)
        assert r_dry.ok is True and r_dry.data is not None
        assert r_dry.data["requires_allow_external"] is False
        assert r_dry.data["would_be_blocked"] is False
        assert set_cookies_calls == []

        # Real import on managed succeeds directly without `allow_external=True`.
        r_imp = await svc.state_import(str(state_file))
        assert r_imp.ok is True and r_imp.data is not None
        assert r_imp.data["imported"] is True
        assert r_imp.data["ownership"] == "managed"
        assert r_imp.data["allow_external_used"] is False
        assert r_imp.data["cookies_imported"] == 2
        assert cookie_secret not in r_imp.model_dump_json()
        assert len(set_cookies_calls) == 1


async def test_issue46_mcp_full_and_minimal_enforce_external_gate_and_keep_schema_slim(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both full MCP (`browser_state_import`) and minimal MCP (`browser_tools`) enforce the external gate."""
    state_file = _write_sample_state_file(tmp_path, cookie_secret="MCP_COOKIE_11", ls_secret="MCP_LS_22")
    set_cookies_calls: list[list[dict[str, Any]]] = []
    orig_handle = FakeCdpBrowser.handle_command

    def _patched_handle(self: FakeCdpBrowser, msg: dict[str, Any]) -> dict[str, Any]:
        if msg.get("method") == "Network.setCookies":
            set_cookies_calls.append(list((msg.get("params") or {}).get("cookies") or []))
            return {"id": msg["id"], "result": {}}
        return orig_handle(self, msg)

    monkeypatch.setattr(FakeCdpBrowser, "handle_command", _patched_handle)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            rng=fake_rng,
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()

        # 1. Full MCP (`state` toolset) exposes `allow_external` and `dry_run` and blocks by default.
        mcp_state = create_mcp_server(svc, toolsets="state")
        state_tools = {t.name: t for t in await mcp_state.list_tools()}
        imp_schema = state_tools["browser_state_import"].inputSchema["properties"]
        assert "allow_external" in imp_schema and "dry_run" in imp_schema

        full_blk_res = await mcp_state.call_tool("browser_state_import", {"file_path": str(state_file)})
        full_blk_text = json.dumps([getattr(c, "text", str(c)) for c in (full_blk_res[0] if isinstance(full_blk_res, tuple) else full_blk_res)])
        assert "EXTERNAL_STATE_IMPORT_BLOCKED" in full_blk_text
        assert "MCP_COOKIE_11" not in full_blk_text
        assert set_cookies_calls == []

        # 2. Minimal 5-tool MCP exposes `allow_external` & `dry_run`, enforces gate, and stays < 35% of `core`.
        mcp_min = create_mcp_server(svc, toolsets="minimal")
        mcp_core = create_mcp_server(svc, toolsets="core")
        min_tools = await mcp_min.list_tools()
        core_tools = await mcp_core.list_tools()
        min_bytes = len(json.dumps([t.model_dump() for t in min_tools]))
        core_bytes = len(json.dumps([t.model_dump() for t in core_tools]))
        assert min_bytes / core_bytes < 0.35

        bt_schema = {t.name: t for t in min_tools}["browser_tools"].inputSchema["properties"]
        assert "allow_external" in bt_schema and "dry_run" in bt_schema

        min_blk_res = await mcp_min.call_tool(
            "browser_tools",
            {"action": "state_import", "file_path": str(state_file)},
        )
        min_blk_text = json.dumps([getattr(c, "text", str(c)) for c in (min_blk_res[0] if isinstance(min_blk_res, tuple) else min_blk_res)])
        assert "EXTERNAL_STATE_IMPORT_BLOCKED" in min_blk_text
        assert set_cookies_calls == []

        min_dry_res = await mcp_min.call_tool(
            "browser_tools",
            {"action": "state_import", "file_path": str(state_file), "dry_run": True},
        )
        min_dry_text = json.dumps([getattr(c, "text", str(c)) for c in (min_dry_res[0] if isinstance(min_dry_res, tuple) else min_dry_res)])
        assert "dry_run" in min_dry_text and ".portal.example.invalid" in min_dry_text
        assert set_cookies_calls == []

        min_ok_res = await mcp_min.call_tool(
            "browser_tools",
            {"action": "state_import", "file_path": str(state_file), "allow_external": True},
        )
        min_ok_text = json.dumps([getattr(c, "text", str(c)) for c in (min_ok_res[0] if isinstance(min_ok_res, tuple) else min_ok_res)])
        assert "MCP_COOKIE_11" not in min_ok_text
        assert len(set_cookies_calls) == 1


def test_issue49_security_policy_and_model_docs_match_real_code_contracts() -> None:
    """`SECURITY.md` and `docs/SECURITY_MODEL.md` exist, are linked from both READMEs, and track live switches/codes."""
    sec_policy = REPO_ROOT / "SECURITY.md"
    sec_model = REPO_ROOT / "docs" / "SECURITY_MODEL.md"
    assert sec_policy.is_file()
    assert sec_model.is_file()

    policy_txt = sec_policy.read_text(encoding="utf-8")
    model_txt = sec_model.read_text(encoding="utf-8")
    readme_zh = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    readme_en = (REPO_ROOT / "README.en.md").read_text(encoding="utf-8")

    assert "docs/SECURITY_MODEL.md" in policy_txt
    assert "docs/CDP_EXPOSURE_AND_STEALTH.md" in policy_txt
    assert "docs/SECURITY_MODEL.md" in readme_zh and "SECURITY.md" in readme_zh
    assert "docs/SECURITY_MODEL.md" in readme_en and "SECURITY.md" in readme_en

    required_tokens = (
        "EXTERNAL_STATE_IMPORT_BLOCKED",
        "--allow-external",
        "--dry-run",
        "FORBIDDEN_CDP_METHOD",
        "RECIPE_PRECONDITION_MISMATCH",
        "NEW_TAB_BLOCKED",
        "OONE_BROWSER_ALLOW_REMOTE_CDP",
        "OONE_BROWSER_OVERLAY_EXCLUDE_CAPTURE",
        "--after-takeover",
        "--confirm-policy",
        "--remote-debugging-pipe",
        "Non-Goals",
    )
    for tok in required_tokens:
        assert tok in model_txt, f"Missing security contract token in docs/SECURITY_MODEL.md: {tok}"


def test_darwin_get_pid_start_time_parses_proc_bsdinfo_and_rejects_zombie() -> None:
    """Darwin `PROC_PIDTBSDINFO` start-time reader decodes live timestamps and fails closed on zombies/mismatches."""
    pid = 42424

    def _make_fake_cdll(*, status: int, returned_pid: int, sec: int, usec: int, rc: int = 136) -> Any:
        payload = bytearray(136)
        struct.pack_into("=III", payload, 4, status, 0, returned_pid)
        struct.pack_into("=QQ", payload, 120, sec, usec)

        class _FakeFn:
            argtypes: Any = None
            restype: Any = None

            def __call__(self, _p: int, flavor: int, arg: int, buf: Any, size: int) -> int:
                assert flavor == 3 and arg == 0 and size == 136
                ctypes.memmove(buf, bytes(payload), 136)
                return rc

        class _FakeLib:
            proc_pidinfo = _FakeFn()

        return lambda _path: _FakeLib()

    with patch("ctypes.CDLL", side_effect=_make_fake_cdll(status=2, returned_pid=pid, sec=1700000123, usec=456789)):
        assert _get_pid_start_time_darwin(pid) == 1700000123 * 1_000_000 + 456789

    # SZOMB == 5 must return None so dead zombie overlay processes do not pass fast-path liveness.
    with patch("ctypes.CDLL", side_effect=_make_fake_cdll(status=5, returned_pid=pid, sec=1700000123, usec=456789)):
        assert _get_pid_start_time_darwin(pid) is None

    # Mismatched PID or short read must fail closed.
    with patch("ctypes.CDLL", side_effect=_make_fake_cdll(status=2, returned_pid=pid + 1, sec=1700000123, usec=1)):
        assert _get_pid_start_time_darwin(pid) is None
    with patch("ctypes.CDLL", side_effect=_make_fake_cdll(status=2, returned_pid=pid, sec=1700000123, usec=1, rc=0)):
        assert _get_pid_start_time_darwin(pid) is None
