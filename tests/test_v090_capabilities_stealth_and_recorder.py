"""Comprehensive offline tests for v0.9.0:
- Issue #10: File upload/download, safe cookie/Web Storage export/import (zero stdout secret echo),
  and zero-Runtime.enable read-only network/diagnostic logs.
- Issue #14: Skewed non-center click distribution, trajectory entropy/overshoot, punctuation cadence,
  brisk/auto/stealth pacing profiles, and non-fixed managed port allocation.
- Issue #11: Zero-Runtime.enable semantic `recipe record` (auto-parameterized inputs, zero secret storage)
  and tiered confirmation policies (`ask_all` | `by_risk` | `allow_all`).
- Issue #12: Reproducible 5-metric offline benchmark runner smoke test.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import random
from typing import Any

import pytest

from oone_browser.cli import execute_cli_args
from oone_browser.core.clock import FakeClock
from oone_browser.core.human_input import bezier_mouse_path, jitter_point_in_box
from oone_browser.core.transport import FORBIDDEN_CDP_METHODS, RawCdpSession
from oone_browser.paths import BrowserPaths
from oone_browser.service import BrowserService

from fake_cdp import FakeCdpBrowser, FakeCdpHub


async def test_issue10_file_upload_and_download_capture(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`upload` attaches local files via pure CDP DOM.setFileInputFiles; `downloads` captures completed files."""
    sample_file = tmp_path / "resume_demo.pdf"
    sample_file.write_bytes(b"%PDF-1.4 demo")

    uploaded_cdp_calls: list[dict[str, Any]] = []
    orig_handle = FakeCdpBrowser.handle_command

    def _patched_handle(self: FakeCdpBrowser, msg: dict[str, Any]) -> dict[str, Any]:
        method = str(msg.get("method") or "")
        params = msg.get("params") or {}
        if method == "DOM.getDocument":
            return {"id": msg["id"], "result": {"root": {"nodeId": 1}}}
        if method == "DOM.querySelector":
            return {"id": msg["id"], "result": {"nodeId": 42}}
        if method == "DOM.setFileInputFiles":
            uploaded_cdp_calls.append(dict(params))
            return {"id": msg["id"], "result": {}}
        if method == "Browser.setDownloadBehavior":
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

        # 1. File upload via pure CDP DOM.setFileInputFiles
        r_up, c_up = await execute_cli_args(
            ["upload", "--file", str(sample_file), "--selector", "input[type='file']"],
            service=svc,
        )
        assert r_up.ok is True and c_up == 0
        assert r_up.data is not None
        assert r_up.data["uploaded"] is True
        assert r_up.data["file_names"] == ["resume_demo.pdf"]
        assert len(uploaded_cdp_calls) == 1
        assert uploaded_cdp_calls[0]["files"] == [str(sample_file.resolve())]

        # 2. Missing local file rejected before touching CDP.
        r_bad, c_bad = await execute_cli_args(
            ["upload", "--file", str(tmp_path / "missing.pdf")],
            service=svc,
        )
        assert r_bad.ok is False and c_bad == 2

        # 3. Download wait captures Browser.downloadWillBegin + Browser.downloadProgress(completed).
        dl_dir = isolated_paths.downloads_dir("default")
        dl_dir.mkdir(parents=True, exist_ok=True)
        out_dl = dl_dir / "report.csv"

        async def _emit_dl() -> None:
            await asyncio.sleep(0.05)
            out_dl.write_text("col1,col2\n1,2\n", encoding="utf-8")
            fake_browser.push_event(
                "Browser.downloadWillBegin",
                {"guid": "dl-1", "suggestedFilename": "report.csv", "url": "https://example.invalid/export?token=secret999"},
            )
            fake_browser.push_event(
                "Browser.downloadProgress",
                {"guid": "dl-1", "state": "completed", "receivedBytes": 14},
            )

        wait_task = asyncio.create_task(
            execute_cli_args(["downloads", "--action", "wait", "--timeout", "2.0"], service=svc)
        )
        emit_task = asyncio.create_task(_emit_dl())
        (r_dl, c_dl), _ = await asyncio.gather(wait_task, emit_task)
        assert r_dl.ok is True and c_dl == 0
        assert r_dl.data is not None
        assert r_dl.data["completed"] is True
        assert r_dl.data["suggested_filename"] == "report.csv"
        assert "secret999" not in r_dl.model_dump_json()

        # 4. List downloads finds the saved file cleanly.
        r_ls, c_ls = await execute_cli_args(["downloads", "--action", "list"], service=svc)
        assert r_ls.ok is True and c_ls == 0
        assert r_ls.data is not None and r_ls.data["count"] == 1


async def test_issue10_cookie_and_storage_export_import_never_leaks_secrets_to_stdout(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`state export` / `state import` round-trips cookies & Web Storage while zero secrets appear in CLI output."""
    secret_cookie = "SESSION_SUPER_SECRET_COOKIE_8888"
    secret_token = "LS_SUPER_SECRET_JWT_7777"
    imported_cookies: list[dict[str, Any]] = []
    written_storage: dict[str, Any] = {}

    orig_handle = FakeCdpBrowser.handle_command
    orig_eval = RawCdpSession.evaluate_isolated

    def _patched_handle(self: FakeCdpBrowser, msg: dict[str, Any]) -> dict[str, Any]:
        method = str(msg.get("method") or "")
        params = msg.get("params") or {}
        if method == "Network.getCookies":
            return {
                "id": msg["id"],
                "result": {
                    "cookies": [
                        {"name": "sid", "value": secret_cookie, "domain": ".example.invalid", "path": "/", "secure": True}
                    ]
                },
            }
        if method == "Network.setCookies":
            imported_cookies.extend(params.get("cookies") or [])
            return {"id": msg["id"], "result": {}}
        return orig_handle(self, msg)

    async def _patched_eval(self: RawCdpSession, expression: str, **kwargs: Any) -> Any:
        if "oone_storage_dump" in expression:
            return json.dumps(
                {
                    "kind": "oone_storage_dump",
                    "origin": "https://example.invalid",
                    "local_storage": {"auth_jwt": secret_token, "theme": "dark"},
                    "session_storage": {"tab_state": "open"},
                }
            )
        if "oone_storage_write" in expression:
            written_storage["called"] = True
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

    state_file = tmp_path / "auth_state.json"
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

        r_exp, c_exp = await execute_cli_args(["state", "export", "--out", str(state_file)], service=svc)
        assert r_exp.ok is True and c_exp == 0
        assert r_exp.data is not None
        assert r_exp.data["cookie_count"] == 1
        assert r_exp.data["local_storage_count"] == 2
        assert r_exp.data["secrets_redacted_from_stdout"] is True
        # CRITICAL: neither cookie nor localStorage token leaks to JSON stdout!
        exp_json = r_exp.model_dump_json()
        assert secret_cookie not in exp_json
        assert secret_token not in exp_json
        assert state_file.is_file()

        # Attached external browser blocks state import by default (#46) with redacted domain preview.
        r_blk, c_blk = await execute_cli_args(["state", "import", "--file", str(state_file)], service=svc)
        assert r_blk.ok is False and c_blk == 13
        assert r_blk.error is not None and r_blk.error.code == "EXTERNAL_STATE_IMPORT_BLOCKED"
        assert ".example.invalid" in (r_blk.error.details.get("cookie_domains") or [])
        assert secret_cookie not in r_blk.model_dump_json()
        assert secret_token not in r_blk.model_dump_json()
        assert imported_cookies == [] and not written_storage

        r_imp, c_imp = await execute_cli_args(
            ["state", "import", "--file", str(state_file), "--allow-external"],
            service=svc,
        )
        assert r_imp.ok is True and c_imp == 0
        assert r_imp.data is not None
        assert r_imp.data["cookies_imported"] == 1
        assert r_imp.data["local_storage_imported"] == 2
        assert r_imp.data["session_storage_imported"] == 1
        assert r_imp.data["allow_external_used"] is True
        assert secret_cookie not in r_imp.model_dump_json()
        assert len(imported_cookies) == 1 and imported_cookies[0]["value"] == secret_cookie
        assert written_storage.get("called") is True


async def test_issue10_logs_collects_redacted_network_and_diagnostics_without_runtime_enable(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`logs` captures HTTP errors, failed requests, and visible alerts with ZERO Runtime/Console/Log.enable."""
    orig_eval = RawCdpSession.evaluate_isolated

    async def _patched_eval(self: RawCdpSession, expression: str, **kwargs: Any) -> Any:
        if "oone_page_diagnostics" in expression:
            return json.dumps(
                {
                    "kind": "oone_page_diagnostics",
                    "ready_state": "complete",
                    "navigation": [{"name": "https://example.invalid/app?token=abc123", "type": "navigate", "status": 200, "duration_ms": 140, "dom_interactive_ms": 90}],
                    "resources": [
                        {"url": "https://api.example.invalid/v1/submit?api_key=zzz", "initiator": "fetch", "status": 500, "transfer_bytes": 320, "duration_ms": 88}
                    ],
                    "visible_alerts": ["请求失败，请联系 admin@example.com"],
                }
            )
        return await orig_eval(self, expression, **kwargs)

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
        fake_browser.received_commands.clear()

        r_log, c_log = await execute_cli_args(["logs", "--status-min", "400"], service=svc)
        assert r_log.ok is True and c_log == 0
        assert r_log.data is not None
        assert r_log.data["zero_runtime_enable"] is True
        assert len(r_log.data["performance_resources"]) == 1
        assert r_log.data["performance_resources"][0]["status"] == 500
        assert len(r_log.data["visible_alerts"]) == 1
        # Credentials & emails strictly redacted!
        raw_out = r_log.model_dump_json()
        assert "abc123" not in raw_out
        assert "zzz" not in raw_out
        assert "admin@example.com" not in raw_out
        # Forbidden domains NEVER sent!
        sent_methods = {c["method"] for c in fake_browser.received_commands}
        assert sent_methods.isdisjoint(FORBIDDEN_CDP_METHODS)


async def test_issue14_behavioral_distribution_and_brisk_vs_stealth_pacing(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    """Upgraded humanization produces non-center scatter & trajectory entropy; brisk skips inter-step sleep while stealth adds dwell."""
    rng = random.Random(123)
    pts = [jitter_point_in_box(200.0, 100.0, 120.0, 40.0, rng=rng) for _ in range(100)]
    non_center = sum(1 for x, _y in pts if abs(x - 200.0) >= 3.0)
    assert non_center >= 65  # Majority of clicks land naturally off dead-center
    assert all(160.0 <= x <= 240.0 and 80.0 <= y <= 120.0 for x, y in pts)

    # Trajectory entropy: varied step counts and endpoints always land strictly at target.
    paths = [bezier_mouse_path((20.0, 20.0), (500.0, 400.0), rng=rng) for _ in range(30)]
    assert len({len(p) for p in paths}) >= 3
    assert all(p[-1] == (500.0, 400.0) for p in paths)

    # Pacing modes: brisk=0s inter-step wait vs stealth>0s dwell (non-fast mode).
    sleeps: list[float] = []

    async def _fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        fake_clock.advance(sec)

    async with cdp_hub.make_http_client() as client:
        svc = BrowserService(
            paths=isolated_paths,
            clock=fake_clock,
            sleep_fn=_fake_sleep,
            rng=random.Random(99),
            ws_factory=cdp_hub.ws_factory,
            http_client=client,
            probe_ports=(9222,),
        )
        await svc.start()

        r_brisk = await svc.click(x=300.0, y=200.0, pace="brisk", fast=False)
        assert r_brisk.ok is True
        assert r_brisk.meta.paced_wait_seconds == 0.0

        r_stealth = await svc.click(x=300.0, y=200.0, pace="stealth", fast=False)
        assert r_stealth.ok is True
        assert r_stealth.meta.paced_wait_seconds > 0.5


async def test_issue11_recipe_record_auto_parameterizes_and_confirmation_tiers(
    isolated_paths: BrowserPaths,
    fake_clock: FakeClock,
    fake_rng: random.Random,
    cdp_hub: FakeCdpHub,
    fake_browser: FakeCdpBrowser,
) -> None:
    """`recipe record` captures semantic AX steps without storing secrets; `--confirm-policy` enforces ask_all/by_risk/allow_all."""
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

        # 1. Start semantic recording on active page.
        r_start, c_start = await execute_cli_args(
            ["recipe", "record-start", "recorded_flow", "--description", "Auto-recorded form flow"],
            service=svc,
        )
        assert r_start.ok is True and c_start == 0
        assert r_start.data is not None and r_start.data["recording"] is True

        # 2. Execute normal semantic actions (snapshot -> type secret -> click submit button).
        snap_res, _ = await execute_cli_args(["snapshot", "--include-elements"], service=svc)
        by_name = {el["name"]: el["ref"] for el in snap_res.data["elements"]}
        secret_input = "ConfidentialValue_999"
        await execute_cli_args(["--fast", "type", "--ref", by_name["项目名称"], "--text", secret_input], service=svc)
        await execute_cli_args(["--fast", "click", "--ref", by_name["保存简历"]], service=svc)

        # 3. Check recording status & stop (auto-saves validated RecipeDefinition).
        r_st, _ = await execute_cli_args(["recipe", "record-status"], service=svc)
        assert r_st.ok and r_st.data is not None and r_st.data["step_count"] == 2

        r_stop, c_stop = await execute_cli_args(["recipe", "record-stop"], service=svc)
        assert r_stop.ok is True and c_stop == 0
        assert r_stop.data is not None and r_stop.data["saved"] is True
        # Secret typed during recording MUST NOT be stored in recipe JSON; parameterized as {{input_1}}!
        assert secret_input not in r_stop.model_dump_json()
        rec_def = r_stop.data["recipe"]
        assert rec_def["variables"] == ["input_1"]
        assert rec_def["steps"][0]["text_template"] == "{{input_1}}"

        # 4. Replay under `--confirm-policy ask_all` stops BEFORE step 0 (medium-risk type)!
        r_ask, c_ask = await execute_cli_args(
            ["--fast", "recipe", "run", "recorded_flow", "--var", "input_1=NewVal", "--confirm-policy", "ask_all"],
            service=svc,
        )
        assert r_ask.ok is True and c_ask == 0
        assert r_ask.data is not None
        assert r_ask.data["status"] == "awaiting_confirmation"
        assert r_ask.data["confirmation_policy"] == "ask_all"
        assert r_ask.data["next_step_index"] == 0
        assert r_ask.data["risk_level"] == "medium"

        # 5. Replay under `--confirm-policy allow_all` completes all steps and flags confirmation_policy!
        r_all, c_all = await execute_cli_args(
            ["--fast", "recipe", "run", "recorded_flow", "--var", "input_1=NewVal", "--confirm-policy", "allow_all"],
            service=svc,
        )
        assert r_all.ok is True and c_all == 0
        assert r_all.data is not None
        assert r_all.data["status"] == "completed"
        assert r_all.data["confirmation_policy"] == "allow_all"


def test_issue12_benchmark_runner_produces_five_hard_metrics() -> None:
    """Reproducible offline benchmark script executes cleanly and outputs all 5 hard metrics."""
    import importlib.util

    bench_path = Path(__file__).resolve().parents[1] / "benchmarks" / "run_benchmark.py"
    assert bench_path.is_file()
    spec = importlib.util.spec_from_file_location("oone_bench_mod", bench_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    report = mod.run_benchmark(runs=2)
    assert report["anti_detection"]["zero_runtime_enable"] is True
    assert report["anti_detection"]["main_world_fallback_off_by_default"] is True
    assert report["accuracy"]["form_preserved_in_72_elements"] is True
    assert report["accuracy"]["disabled_click_blocked"] is True
    assert report["token_cost"]["recipe_replay_llm_tokens"] == 0
    assert report["token_cost"]["compact_savings_pct"] > 50.0
