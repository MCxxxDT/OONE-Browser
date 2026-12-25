"""Real headless Chromium end-to-end smoke test suite (Issue #20 #3).

Opt-in by design so default `pytest` stays 100% offline and fast:
    OONE_RUN_E2E=1 uv run --extra mcp pytest -q -s tests/e2e/
    uv run --extra mcp pytest --run-e2e -q -s tests/e2e/

Uses a local stdlib HTTP server + real Chrome/Chromium in `--headless=new` mode with
zero external network requests and zero site-specific dependencies.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request

import pytest

from oone_browser.cli import execute_cli_args
from oone_browser.daemon import ProfileDaemonServer
from oone_browser.daemon_client import try_daemon_forward_sync
from oone_browser.paths import BrowserPaths
from oone_browser.service import BrowserService

pytestmark = pytest.mark.e2e


_MAIN_PAGE_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>OONE E2E Workbench</title>
  <style>
    body { font-family: sans-serif; margin: 24px; line-height: 1.5; }
    .controls { display: flex; gap: 12px; flex-wrap: wrap; align-items: center; margin-bottom: 16px; }
    button, input[type="text"] { padding: 8px 14px; font-size: 14px; }
    .spacer-list { margin-top: 20px; display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; }
    .list-item { padding: 12px 10px; border: 1px solid #ddd; border-radius: 4px; }
    #covered-zone { margin: 20px 0; padding: 16px; border: 1px solid #ccc; }
    #modal-backdrop {
      display: none;
      position: fixed;
      inset: 0;
      background: rgba(0, 0, 0, 0.55);
      z-index: 9999;
      align-items: center;
      justify-content: center;
    }
    #modal-backdrop.open { display: flex; }
    #modal-dialog {
      background: #fff;
      padding: 24px;
      border-radius: 8px;
      min-width: 280px;
      box-shadow: 0 8px 24px rgba(0, 0, 0, 0.3);
    }
  </style>
</head>
<body>
  <h1>OONE E2E Workbench</h1>
  <div role="alert" id="visible-alert">Notice: test validation warning</div>
  <div class="controls">
    <input id="title-input" type="text" aria-label="Project Title" placeholder="Enter title" />
    <button id="save-btn" type="button">Save Draft</button>
    <button id="disabled-btn" type="button" disabled>Disabled Submit</button>
    <button id="modal-open-btn" type="button">Open Modal</button>
    <button id="alert-btn" type="button">Trigger Alert</button>
    <input id="file-input" type="file" aria-label="Attachment File" />
  </div>
  <div id="status-banner" role="status">Idle</div>
  <div id="alert-result"></div>
  <div id="file-result"></div>
  <div id="covered-zone">
    <button id="covered-btn" type="button">Covered Action</button>
  </div>
  <div class="spacer-list" id="directory-list"></div>

  <div id="modal-backdrop" role="dialog" aria-modal="true" aria-label="Confirm Dialog">
    <div id="modal-dialog">
      <h2>Confirmation Required</h2>
      <p>Modal backdrop intentionally covers background controls.</p>
      <div id="modal-actions"></div>
    </div>
  </div>

  <script>
    const listEl = document.getElementById("directory-list");
    for (let i = 1; i <= 88; i++) {
      const div = document.createElement("div");
      div.className = "list-item";
      const a = document.createElement("a");
      a.href = "#item-" + i;
      a.textContent = "Directory Entry #" + i;
      div.appendChild(a);
      listEl.appendChild(div);
    }

    document.getElementById("save-btn").addEventListener("click", () => {
      const v = document.getElementById("title-input").value || "(empty)";
      document.getElementById("status-banner").textContent = "Draft saved: " + v;
    });

    document.getElementById("modal-open-btn").addEventListener("click", () => {
      document.getElementById("save-btn").disabled = true;
      const actions = document.getElementById("modal-actions");
      actions.innerHTML = "";
      const confirmBtn = document.createElement("button");
      confirmBtn.id = "modal-confirm-btn";
      confirmBtn.type = "button";
      confirmBtn.textContent = "Confirm Action";
      confirmBtn.addEventListener("click", () => {
        document.getElementById("modal-backdrop").classList.remove("open");
        document.getElementById("save-btn").disabled = false;
        document.getElementById("status-banner").textContent = "Modal confirmed";
      });
      actions.appendChild(confirmBtn);
      document.getElementById("modal-backdrop").classList.add("open");
    });

    document.getElementById("alert-btn").addEventListener("click", () => {
      alert("E2E alert check");
      document.getElementById("alert-result").textContent = "Alert handled cleanly";
    });

    document.getElementById("file-input").addEventListener("change", (ev) => {
      const files = ev.target.files;
      document.getElementById("file-result").textContent =
        files && files.length > 0 ? "Uploaded: " + files[0].name : "No file";
    });
  </script>
</body>
</html>
"""

_PAGE2_HTML = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8" /><title>Secondary Route</title></head>
<body>
  <h1>Secondary Route</h1>
  <p>Navigation committed successfully on route two.</p>
  <button id="done-btn" type="button">Finish Flow</button>
</body>
</html>
"""


def _find_chromium_binary() -> str | None:
    from oone_browser.core.window_host import find_browser_executable_info

    env_bin = os.environ.get("OONE_E2E_CHROME_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    info = find_browser_executable_info()
    if info is not None and info[1].is_file():
        return str(info[1])
    for candidate in (
        "google-chrome",
        "google-chrome-stable",
        "chromium",
        "chromium-browser",
        "chrome",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
    ):
        found = shutil.which(candidate) if not Path(candidate).is_absolute() else (candidate if Path(candidate).is_file() else None)
        if found:
            return found
    return None


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _E2EHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        body = _PAGE2_HTML if self.path.startswith("/page2") else _MAIN_PAGE_HTML
        raw = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


@pytest.fixture(scope="module")
def e2e_http_base_url() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _E2EHandler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(scope="module")
def live_chrome_port() -> Iterator[int]:
    chrome_bin = _find_chromium_binary()
    if not chrome_bin:
        pytest.skip("No Chrome/Chromium binary found for real E2E tests.")

    port = _pick_free_port()
    user_data_dir = Path(tempfile.mkdtemp(prefix="oone_e2e_chrome_"))
    cmd = [
        chrome_bin,
        "--headless=new",
        "--no-sandbox",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        "--window-size=1280,900",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-blink-features=AutomationControlled",
        f"--remote-debugging-port={port}",
        f"--user-data-dir={user_data_dir}",
        "about:blank",
    ]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    ready = False
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            break
        try:
            with opener.open(f"http://127.0.0.1:{port}/json/version", timeout=1.0) as resp:
                if resp.status == 200:
                    ready = True
                    break
        except OSError:
            time.sleep(0.15)

    if not ready:
        proc.kill()
        proc.wait(timeout=5)
        shutil.rmtree(user_data_dir, ignore_errors=True)
        pytest.fail(f"Real headless Chrome failed to expose CDP on 127.0.0.1:{port}")

    try:
        yield port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        shutil.rmtree(user_data_dir, ignore_errors=True)


async def test_real_chrome_full_lifecycle_snapshot_delta_and_guards(
    tmp_path: Path,
    e2e_http_base_url: str,
    live_chrome_port: int,
) -> None:
    """Exercise start, navigate, snapshot, read, type, click guards, scroll, delta snapshot, and route change on real Chrome."""
    paths = BrowserPaths(data_dir=tmp_path / "e2e_data_1")
    svc = BrowserService(paths=paths, probe_ports=(live_chrome_port,))
    try:
        r_start, c_start = await execute_cli_args(
            ["start", "--attach", "--port", str(live_chrome_port)],
            service=svc,
        )
        assert r_start.ok is True and c_start == 0 and r_start.data is not None
        assert r_start.data["ownership"] == "external"

        r_status, c_status = await execute_cli_args(["status"], service=svc)
        assert r_status.ok is True and c_status == 0 and r_status.data is not None
        assert r_status.data["running"] is True

        r_nav, c_nav = await execute_cli_args(
            ["navigate", f"{e2e_http_base_url}/"],
            service=svc,
        )
        assert r_nav.ok is True and c_nav == 0 and r_nav.data is not None
        assert r_nav.data["committed"] is True

        # 1. Full snapshot + element index verification on real Chrome AX tree
        r_snap, c_snap = await execute_cli_args(
            ["snapshot", "--include-elements"],
            service=svc,
        )
        assert r_snap.ok is True and c_snap == 0 and r_snap.data is not None
        base_snap_id = str(r_snap.data["snapshot_id"])
        by_name = {el["name"]: el["ref"] for el in r_snap.data["elements"]}
        for expected_name in ("Project Title", "Save Draft", "Disabled Submit", "Open Modal", "Covered Action"):
            assert expected_name in by_name, f"Missing '{expected_name}' in real Chrome snapshot: {list(by_name)}"

        # Compact snapshot size baseline
        r_compact, _ = await execute_cli_args(["snapshot"], service=svc)
        assert r_compact.ok is True and r_compact.data is not None
        compact_bytes = len(r_compact.model_dump_json().encode("utf-8"))

        # 2. Isolated-world text read (zero main-world fallback)
        r_read, c_read = await execute_cli_args(["read"], service=svc)
        assert r_read.ok is True and c_read == 0 and r_read.data is not None
        assert "OONE E2E Workbench" in r_read.data["text"]
        assert r_read.meta.main_world_fallback is not True

        # 3. Real typing with length verification
        r_type, c_type = await execute_cli_args(
            ["--fast", "type", "--ref", by_name["Project Title"], "--text", "Real Chrome OK"],
            service=svc,
        )
        assert r_type.ok is True and c_type == 0 and r_type.data is not None
        verification = r_type.data.get("verification") or {}
        assert verification.get("verified") is True
        assert verification.get("value_length_after") == len("Real Chrome OK")

        # 4. Disabled button guard on real DOM
        r_dis, c_dis = await execute_cli_args(
            ["--fast", "click", "--ref", by_name["Disabled Submit"]],
            service=svc,
        )
        assert r_dis.ok is False and c_dis == 11
        assert r_dis.error is not None and r_dis.error.code == "ELEMENT_DISABLED"

        # 5. Real click on enabled button -> verify DOM state mutation via `read`
        r_save, c_save = await execute_cli_args(
            ["--fast", "click", "--ref", by_name["Save Draft"]],
            service=svc,
        )
        assert r_save.ok is True and c_save == 0
        r_read_after, _ = await execute_cli_args(["read"], service=svc)
        assert r_read_after.ok is True and r_read_after.data is not None
        assert "Draft saved: Real Chrome OK" in r_read_after.data["text"]

        # 6. Real scroll delta verification
        r_scroll, c_scroll = await execute_cli_args(["--fast", "scroll", "--dy", "360"], service=svc)
        assert r_scroll.ok is True and c_scroll == 0 and r_scroll.data is not None
        assert r_scroll.data["moved"] is True
        assert r_scroll.data["actual_delta_y"] > 50
        await execute_cli_args(["--fast", "scroll", "--dy", "-400"], service=svc)

        # Refresh snapshot at scroll top before opening modal
        r_pre_modal, _ = await execute_cli_args(["snapshot", "--include-elements"], service=svc)
        assert r_pre_modal.ok is True and r_pre_modal.data is not None
        pre_modal_id = str(r_pre_modal.data["snapshot_id"])
        pre_by_name = {el["name"]: el["ref"] for el in r_pre_modal.data["elements"]}

        # 7. Open modal -> covers Covered Action, disables Save Draft, adds Confirm Action
        r_open, c_open = await execute_cli_args(
            ["--fast", "click", "--ref", pre_by_name["Open Modal"]],
            service=svc,
        )
        assert r_open.ok is True and c_open == 0

        # 8. Occlusion guard: clicking Covered Action behind modal backdrop MUST return ELEMENT_OCCLUDED
        r_occ, c_occ = await execute_cli_args(
            ["--fast", "click", "--ref", pre_by_name["Covered Action"]],
            service=svc,
        )
        assert r_occ.ok is False and c_occ == 11
        assert r_occ.error is not None and r_occ.error.code == "ELEMENT_OCCLUDED"

        # 9. Incremental delta snapshot (`--since`) on real Chrome SPA mutation
        r_delta, c_delta = await execute_cli_args(
            ["snapshot", "--since", pre_modal_id],
            service=svc,
        )
        assert r_delta.ok is True and c_delta == 0 and r_delta.data is not None
        assert r_delta.data["delta_mode"] is True
        delta = r_delta.data["delta"]
        assert delta["added_count"] >= 1
        assert delta["changed_count"] >= 1
        assert delta["unchanged_count"] >= 10
        assert "Confirm Action" in r_delta.data["text"]
        assert "Directory Entry #1" not in r_delta.data["text"]
        delta_bytes = len(r_delta.model_dump_json().encode("utf-8"))
        assert delta_bytes < compact_bytes * 0.80

        # Click newly added ref from delta snapshot to close modal
        confirm_ref = delta["added_refs"][0]
        r_confirm, c_confirm = await execute_cli_args(
            ["--fast", "click", "--ref", confirm_ref],
            service=svc,
        )
        assert r_confirm.ok is True and c_confirm == 0

        # 10. Route change causes `--since` to safely fall back to full snapshot
        r_nav2, c_nav2 = await execute_cli_args(
            ["navigate", f"{e2e_http_base_url}/page2"],
            service=svc,
        )
        assert r_nav2.ok is True and c_nav2 == 0
        r_full_fb, c_full_fb = await execute_cli_args(
            ["snapshot", "--since", base_snap_id],
            service=svc,
        )
        assert r_full_fb.ok is True and c_full_fb == 0 and r_full_fb.data is not None
        assert r_full_fb.data["delta_mode"] is False
        assert "Finish Flow" in r_full_fb.data["text"]
    finally:
        await svc.close()


async def test_real_chrome_batch_dialog_upload_screenshot_logs_and_daemon(
    tmp_path: Path,
    e2e_http_base_url: str,
    live_chrome_port: int,
) -> None:
    """Exercise batch closed-loop, JS alert auto-dismiss, file upload, screenshot PNG, logs, and warm daemon sync RPC."""
    paths = BrowserPaths(data_dir=tmp_path / "e2e_data_2")
    svc = BrowserService(paths=paths, probe_ports=(live_chrome_port,))
    try:
        r_start, _ = await execute_cli_args(
            ["start", "--attach", "--port", str(live_chrome_port)],
            service=svc,
        )
        assert r_start.ok is True
        r_nav, _ = await execute_cli_args(["navigate", f"{e2e_http_base_url}/"], service=svc)
        assert r_nav.ok is True

        # 1. Single-round batch closed loop (snapshot + semantic match click + wait_text + assert_text + read)
        steps = [
            {"op": "snapshot"},
            {"op": "click", "match": {"role": "button", "name": "Save Draft"}},
            {"op": "wait_text", "contains": "Draft saved:", "timeout": 3.0},
            {"op": "assert_text", "contains": "Draft saved:"},
            {"op": "read"},
        ]
        import json as _json

        r_batch, c_batch = await execute_cli_args(
            ["--fast", "batch", "--steps", _json.dumps(steps)],
            service=svc,
        )
        assert r_batch.ok is True and c_batch == 0 and r_batch.data is not None
        assert r_batch.data["completed_steps"] == len(steps)

        # 2. JS alert dialog auto-dismiss via --dialog-policy dismiss (zero stall!)
        r_snap, _ = await execute_cli_args(["snapshot", "--include-elements"], service=svc)
        assert r_snap.ok is True and r_snap.data is not None
        by_name = {el["name"]: el["ref"] for el in r_snap.data["elements"]}

        r_alert, c_alert = await execute_cli_args(
            ["--fast", "--dialog-policy", "dismiss", "click", "--ref", by_name["Trigger Alert"]],
            service=svc,
        )
        assert r_alert.ok is True and c_alert == 0
        r_alert_read, _ = await execute_cli_args(["read"], service=svc)
        assert r_alert_read.ok is True and r_alert_read.data is not None
        assert "Alert handled cleanly" in r_alert_read.data["text"]

        # 3. Pure CDP file upload (DOM.setFileInputFiles)
        sample_file = tmp_path / "e2e_sample_upload.txt"
        sample_file.write_text("hello oone upload", encoding="utf-8")
        r_up, c_up = await execute_cli_args(
            ["upload", "--selector", "#file-input", "--file", str(sample_file)],
            service=svc,
        )
        assert r_up.ok is True and c_up == 0
        r_up_read, _ = await execute_cli_args(["read"], service=svc)
        assert r_up_read.ok is True and r_up_read.data is not None
        assert "Uploaded: e2e_sample_upload.txt" in r_up_read.data["text"]

        # 4. Real PNG screenshot capture
        shot_path = tmp_path / "e2e_shot.png"
        r_shot, c_shot = await execute_cli_args(
            ["screenshot", "--out", str(shot_path)],
            service=svc,
        )
        assert r_shot.ok is True and c_shot == 0
        png_bytes = shot_path.read_bytes()
        assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        assert len(png_bytes) > 1024

        # 5. Zero-Runtime.enable read-only page logs
        r_logs, c_logs = await execute_cli_args(["logs"], service=svc)
        assert r_logs.ok is True and c_logs == 0 and r_logs.data is not None
        assert any("test validation warning" in str(a) for a in (r_logs.data.get("visible_alerts") or []))

        # 6. Warm ProfileDaemonServer + stdlib-only sync daemon client forwarding against real Chrome
        daemon = ProfileDaemonServer(svc, profile="default", idle_timeout=60.0)
        await daemon.start()
        try:
            fwd = await asyncio.to_thread(
                try_daemon_forward_sync,
                paths,
                "default",
                "snapshot",
                {"profile": "default"},
            )
            assert fwd is not None
            resp_dict, exit_code = fwd
            assert exit_code == 0 and resp_dict["ok"] is True
            assert "Save Draft" in resp_dict["data"]["text"]
        finally:
            await daemon.stop()

        # 7. Clean detach from external Chrome (must not kill external browser)
        r_stop, c_stop = await execute_cli_args(["stop"], service=svc)
        assert r_stop.ok is True and c_stop == 0 and r_stop.data is not None
        assert r_stop.data["detached"] is True
        assert r_stop.data["closed"] is False
    finally:
        await svc.close()


async def test_real_chrome_zero_port_pipe_mode_end_to_end(
    tmp_path: Path,
    e2e_http_base_url: str,
) -> None:
    """Launch real Chrome with `--remote-debugging-pipe` (POSIX) and verify full CDP + snapshot + read with zero TCP port (Issue #28)."""
    if os.name != "posix":
        pytest.skip("Zero-port --remote-debugging-pipe FD 3/4 transport requires POSIX.")
    chrome_bin = _find_chromium_binary()
    if not chrome_bin:
        pytest.skip("No Chrome/Chromium binary found for real E2E tests.")

    from oone_browser.core.cdp_pipe import open_pipe_cdp_session, terminate_pipe_process
    from oone_browser.page_meta import wait_for_navigation_commit
    from oone_browser.page_read import read_page_text
    from oone_browser.snapshot import capture_ax_snapshot

    proc, session, _browser_name = await open_pipe_cdp_session(
        profile_dir=tmp_path / "pipe_profile",
        browser_exe=chrome_bin,
        headless=True,
        timeout=15.0,
    )
    try:
        ver = await session.send("Browser.getVersion")
        assert "Chrome" in str(ver.get("product") or "") or "Chromium" in str(ver.get("product") or "")
        await session.ensure_single_tab()
        await session.navigate(f"{e2e_http_base_url}/")
        nav = await wait_for_navigation_commit(
            session,
            expected_url=f"{e2e_http_base_url}/",
            timeout=10.0,
            wait_until="snapshot-ready",
        )
        assert nav["committed"] is True
        snap = await capture_ax_snapshot(session)
        assert snap.element_count >= 5
        assert "Save Draft" in snap.text
        rd = await read_page_text(session)
        assert "OONE E2E Workbench" in rd["text"]
    finally:
        await session.close()
        terminate_pipe_process(proc)

