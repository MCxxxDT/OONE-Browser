"""OS-native TCP listening-PID probes (zero upward dependency on core/)."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
import locale
import os
import re
import socket
import subprocess


def _query_windows_listening_pids_native(port_int: int) -> tuple[bool, set[int]]:
    """Zero-subprocess Win32 `GetExtendedTcpTable` lookup (<1ms vs ~250ms for `netstat`)."""
    if os.name != "nt":
        return False, set()
    try:
        import ctypes
        from ctypes import wintypes

        iphlpapi = ctypes.windll.iphlpapi
        af_inet = 2
        tcp_table_owner_pid_listener = 3

        class _MibTcpRowOwnerPid(ctypes.Structure):
            _fields_ = [
                ("dwState", wintypes.DWORD),
                ("dwLocalAddr", wintypes.DWORD),
                ("dwLocalPort", wintypes.DWORD),
                ("dwRemoteAddr", wintypes.DWORD),
                ("dwRemotePort", wintypes.DWORD),
                ("dwOwningPid", wintypes.DWORD),
            ]

        buf_size = wintypes.DWORD(0)
        rc = iphlpapi.GetExtendedTcpTable(
            None,
            ctypes.byref(buf_size),
            False,
            af_inet,
            tcp_table_owner_pid_listener,
            0,
        )
        if rc not in (0, 122) or buf_size.value < 4:  # 122 = ERROR_INSUFFICIENT_BUFFER
            return False, set()

        buf = (ctypes.c_ubyte * buf_size.value)()
        rc = iphlpapi.GetExtendedTcpTable(
            ctypes.byref(buf),
            ctypes.byref(buf_size),
            False,
            af_inet,
            tcp_table_owner_pid_listener,
            0,
        )
        if rc != 0:
            return False, set()

        num_entries = int(ctypes.c_uint32.from_buffer(buf, 0).value)
        row_size = ctypes.sizeof(_MibTcpRowOwnerPid)
        pids: set[int] = set()
        offset = 4
        for _ in range(num_entries):
            if offset + row_size > buf_size.value:
                break
            row = _MibTcpRowOwnerPid.from_buffer(buf, offset)
            offset += row_size
            # dwLocalPort stores the 16-bit port in network byte order in the low 16 bits.
            local_port = socket.ntohs(int(row.dwLocalPort) & 0xFFFF)
            if local_port == port_int and int(row.dwOwningPid) > 0:
                pids.add(int(row.dwOwningPid))
        return True, pids
    except (AttributeError, OSError, ValueError, TypeError):
        return False, set()


def _query_windows_netstat_pids(port_int: int) -> tuple[bool, set[int]]:
    win_enc = locale.getpreferredencoding(False) or "utf-8"
    try:
        out = subprocess.check_output(
            ["netstat", "-ano", "-p", "tcp"],
            encoding=win_enc,
            errors="ignore",
            timeout=2,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return False, set()

    pids: set[int] = set()
    target = str(port_int)
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[1].rsplit(":", 1)[-1] != target:
            continue
        is_listening = "LISTENING" in line or (parts[2].endswith(":0") and parts[-1].isdigit())
        if not is_listening:
            continue
        with suppress(ValueError):
            pids.add(int(parts[-1]))
    return True, pids


def _query_posix_listening_pids(port_int: int) -> tuple[bool, set[int]]:
    pids: set[int] = set()
    try:
        out = subprocess.check_output(
            ["ss", "-ltnp"],
            encoding="utf-8",
            errors="ignore",
            timeout=2,
        )
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 4 or parts[0] != "LISTEN":
                continue
            if parts[3].rsplit(":", 1)[-1] != str(port_int):
                continue
            for match in re.finditer(r"pid=(\d+)", line):
                pids.add(int(match.group(1)))
        return True, pids
    except (OSError, subprocess.SubprocessError):
        pass

    try:
        out = subprocess.check_output(
            ["lsof", "-nP", f"-iTCP:{port_int}", "-sTCP:LISTEN", "-t"],
            encoding="utf-8",
            errors="ignore",
            timeout=2,
        )
        for tok in out.split():
            with suppress(ValueError):
                pids.add(int(tok))
        return True, pids
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1 and not (exc.output or "").strip():
            return True, set()
        return False, set()
    except (OSError, subprocess.SubprocessError):
        return False, set()


def query_listening_pids_checked(port: int) -> tuple[bool, set[int]]:
    """Query OS listening TCP PIDs for `port`, returning `(probe_succeeded, pids)`."""
    try:
        port_int = int(port)
    except (TypeError, ValueError):
        return False, set()

    if os.name == "nt":
        native_ok, native_pids = _query_windows_listening_pids_native(port_int)
        if native_ok:
            return True, native_pids
        return _query_windows_netstat_pids(port_int)
    return _query_posix_listening_pids(port_int)


def listening_pids_on_port(port: int) -> set[int]:
    """Query OS listening TCP PIDs for `port` across Windows and POSIX."""
    _, pids = query_listening_pids_checked(port)
    return pids


def resolve_port_pids(
    port: int,
    pids: set[int] | None,
    listening_pids_fn: Callable[[int], set[int]] | None = None,
) -> set[int]:
    """Shared PID resolution helper for all OS PlatformAdapter implementations."""
    if pids is not None:
        return set(pids)
    if listening_pids_fn is not None:
        return set(listening_pids_fn(port))
    return listening_pids_on_port(port)


__all__ = [
    "listening_pids_on_port",
    "query_listening_pids_checked",
    "resolve_port_pids",
]
