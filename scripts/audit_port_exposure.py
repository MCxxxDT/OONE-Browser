"""Self-test script auditing local CDP debugging port exposure and zero-port pipe mode (Issue #28).

Usage:
    uv run python scripts/audit_port_exposure.py [--port 9222] [--check-pipe]
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import socket
import sys
import tempfile
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def probe_loopback_port_open(port: int, *, timeout: float = 0.25) -> bool:
    """Return True if 127.0.0.1:<port> accepts TCP connections."""
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def audit_common_cdp_ports(ports: tuple[int, ...] = (9222, 9223, 9335)) -> dict[str, Any]:
    """Check whether well-known default CDP ports are currently exposed on 127.0.0.1."""
    open_ports = [p for p in ports if probe_loopback_port_open(p)]
    return {
        "checked_ports": list(ports),
        "open_ports": open_ports,
        "exposed": bool(open_ports),
    }


async def audit_pipe_mode_zero_ports() -> dict[str, Any]:
    """Launch real headless Chrome in `--remote-debugging-pipe` mode and verify zero listening TCP ports."""
    from oone_browser.core.cdp_pipe import open_pipe_cdp_session, terminate_pipe_process
    from oone_browser.platform.ports import listening_pids_on_port

    with tempfile.TemporaryDirectory(prefix="oone_pipe_audit_") as tmp_dir:
        proc, session, browser_name = await open_pipe_cdp_session(
            profile_dir=Path(tmp_dir) / "profile",
            headless=True,
            timeout=15.0,
        )
        try:
            ver = await session.send("Browser.getVersion")
            targets = await session.get_page_targets()
            common_open = [p for p in (9222, 9223, 9335) if proc.pid in listening_pids_on_port(p)]
            return {
                "ok": True,
                "browser_name": browser_name,
                "product": str(ver.get("product") or ""),
                "page_targets": len(targets),
                "pid_listening_on_common_cdp_ports": common_open,
                "zero_tcp_cdp_port": len(common_open) == 0,
            }
        finally:
            await session.close()
            terminate_pipe_process(proc)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit local CDP debugging port exposure and pipe mode")
    parser.add_argument("--port", type=int, default=None, help="Specific loopback port to check")
    parser.add_argument("--check-pipe", action="store_true", help="Launch real headless Chrome in pipe mode and verify zero TCP CDP port")
    args = parser.parse_args(argv)

    report: dict[str, Any] = {}
    if args.port is not None:
        report["port_check"] = {"port": args.port, "open": probe_loopback_port_open(args.port)}
    else:
        report["common_cdp_ports"] = audit_common_cdp_ports()
    if args.check_pipe:
        report["pipe_mode"] = asyncio.run(audit_pipe_mode_zero_ports())
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
