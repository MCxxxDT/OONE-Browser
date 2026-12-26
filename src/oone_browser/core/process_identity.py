"""Cross-platform OS PID inspection, identity verification, and process signaling."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
import json
import os
from pathlib import Path
import signal
import subprocess

from ..platform import cmdline_matches_profile_dir, extract_cdp_port_from_cmdline

_BROWSER_PROCESS_NAME_TOKENS: tuple[str, ...] = (
    "chrome",
    "msedge",
    "edge",
    "brave",
    "chromium",
    "arc",
)


def is_pid_alive(pid: int) -> bool:
    """Return True if OS PID appears alive across Windows, Linux, and macOS."""
    pid_int = int(pid)
    if pid_int <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            access = 0x00100000 | 0x1000  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
            handle = kernel32.OpenProcess(access, False, pid_int)
            if not handle:
                return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED
            try:
                code = wintypes.DWORD(0)
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return False
                return int(code.value) == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except (OSError, AttributeError, ValueError, TypeError):
            return False
    try:
        os.kill(pid_int, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _query_win32_exe_name(pid_int: int) -> str:
    handle = None
    kernel32 = None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(0x1000, False, pid_int)
        if handle:
            size = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(1024)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return Path(buf.value).name.lower()
    except (OSError, AttributeError, ValueError, TypeError):
        return ""
    finally:
        if kernel32 is not None and handle:
            with suppress(Exception):
                kernel32.CloseHandle(handle)
    return ""


def _inspect_pid_win32(pid_int: int) -> tuple[str, str] | None:
    exe_name = _query_win32_exe_name(pid_int)
    ps_cmd = (
        f'Get-CimInstance Win32_Process -Filter "ProcessId={pid_int}" '
        "| Select-Object Name,CommandLine | ConvertTo-Json -Depth 2 -Compress"
    )
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=3,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).strip()
        if out:
            parsed = json.loads(out)
            if isinstance(parsed, list) and parsed:
                parsed = parsed[0]
            if isinstance(parsed, dict):
                name = str(parsed.get("Name") or exe_name).strip().lower()
                cmdline = str(parsed.get("CommandLine") or "").strip()
                if name or cmdline:
                    return name, cmdline
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        pass
    return (exe_name, "") if exe_name else None


def _inspect_pid_posix(pid_int: int) -> tuple[str, str] | None:
    proc_dir = Path("/proc") / str(pid_int)
    if proc_dir.is_dir():
        try:
            comm = (proc_dir / "comm").read_text(encoding="utf-8", errors="ignore").strip().lower()
            raw_cmd = (proc_dir / "cmdline").read_bytes()
            cmdline = " ".join(part.decode("utf-8", errors="ignore") for part in raw_cmd.split(b"\x00") if part)
            return (comm, cmdline) if (comm or cmdline) else None
        except OSError:
            return None

    try:
        comm_out = subprocess.check_output(
            ["ps", "-p", str(pid_int), "-o", "comm="],
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=2,
        ).strip()
        cmd_out = subprocess.check_output(
            ["ps", "-p", str(pid_int), "-o", "command="],
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=2,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if not comm_out and not cmd_out:
        return None
    first_comm = comm_out.splitlines()[0].strip() if comm_out else ""
    first_cmd = cmd_out.splitlines()[0].strip() if cmd_out else first_comm
    proc_name = Path(first_comm).name.lower() if first_comm else Path(first_cmd.split()[0]).name.lower()
    return proc_name, first_cmd


def _matches_browser_process_name(name_low: str, exe_from_cmd: str) -> bool:
    for candidate in (name_low, exe_from_cmd):
        if not candidate:
            continue
        stem = candidate[:-4] if candidate.endswith(".exe") else candidate
        if stem == "arc" or stem.endswith(" arc"):
            return True
        if any(tok in candidate for tok in ("chrome", "msedge", "microsoft edge", "brave", "chromium")):
            return True
        if stem == "edge":
            return True
    return False


def inspect_pid_identity(pid: int) -> tuple[str, str] | None:
    """Inspect a live OS PID's `(process_name_lower, full_command_line)` across Linux/macOS/Windows.

    Returns None when the process does not exist or cannot be verified (callers must fail closed).
    """
    pid_int = int(pid)
    if pid_int <= 0:
        return None
    if os.name == "nt":
        return _inspect_pid_win32(pid_int)
    return _inspect_pid_posix(pid_int)


def verify_pid_matches_browser_profile(
    pid: int,
    *,
    profile_dir: Path | None = None,
    cdp_port: int | None = None,
    allow_port_only: bool = False,
    identity_fn: Callable[[int], tuple[str, str] | None] | None = None,
) -> bool:
    """Verify a persisted PID still belongs to the expected Chromium browser/profile before killing."""
    ident = (identity_fn or inspect_pid_identity)(int(pid))
    if ident is None:
        return False
    name, cmdline = ident
    name_low = str(name or "").lower()
    cmd_str = str(cmdline or "")
    exe_from_cmd = Path(cmd_str.split()[0].strip('"').strip("'")).name.lower() if cmd_str.split() else ""
    if not _matches_browser_process_name(name_low, exe_from_cmd):
        return False
    if not cmd_str:
        return False
    if profile_dir is not None and cmdline_matches_profile_dir(
        cmd_str, profile_dir, case_insensitive=(os.name == "nt")
    ):
        return True
    return bool(
        allow_port_only
        and cdp_port is not None
        and int(cdp_port) > 0
        and extract_cdp_port_from_cmdline(cmd_str) == int(cdp_port)
    )


def verify_pid_matches_overlay(
    pid: int,
    profile: str,
    *,
    identity_fn: Callable[[int], tuple[str, str] | None] | None = None,
) -> bool:
    """Verify a persisted overlay helper PID still belongs to OONE Browser's overlay helper before killing."""
    ident = (identity_fn or inspect_pid_identity)(int(pid))
    if ident is None:
        return False
    name, cmdline = ident
    combined = f"{name} {cmdline}".lower()
    if not any(tok in combined for tok in ("oone_browser.overlay", "oone-overlay-", "windows_overlay")):
        return False
    if "--profile" in cmdline and profile:
        tokens = cmdline.split()
        for idx, tok in enumerate(tokens):
            if tok == "--profile" and idx + 1 < len(tokens):
                if tokens[idx + 1].strip('"').strip("'") != profile:
                    return False
            elif tok.startswith("--profile="):
                if tok.split("=", 1)[1].strip('"').strip("'") != profile:
                    return False
    return True


def signal_pid_sync(pid: int, *, force: bool) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        args = ["taskkill", "/PID", str(pid), "/T"]
        if force:
            args.append("/F")
        with suppress(Exception):
            subprocess.run(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        return
    with suppress(OSError):
        os.kill(pid, signal.SIGKILL if force else signal.SIGTERM)
