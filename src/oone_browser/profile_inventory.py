"""Read-only local profile & persistent login-state inventory (zero secret reads, zero browser launches)."""

from __future__ import annotations

from contextlib import suppress
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from .daemon import read_daemon_info
from .overlay.protocol import is_overlay_process_alive
from .paths import BrowserPaths, split_space_profile_name
from .platform.ports import listening_pids_on_port
from .state_store import ProfileStateStore

_PROFILE_INIT_MARKERS: tuple[str, ...] = (
    "Local State",
    "Default/Preferences",
    "Default/History",
    "Default/Network/Cookies",
    "Default/Cookies",
    "Default/Local Storage/leveldb",
)

_LOGIN_STATE_MARKERS: tuple[str, ...] = (
    "Default/Network/Cookies",
    "Default/Cookies",
    "Default/Local Storage/leveldb",
    "Default/Session Storage",
    "Default/Login Data",
)


def _fmt_epoch_utc(ts: float | None) -> str | None:
    if not ts or ts <= 0:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()
    except (OSError, OverflowError, ValueError):
        return None


def _path_has_data(path: Path) -> bool:
    if path.is_file():
        with suppress(OSError):
            return path.stat().st_size > 0
    if path.is_dir():
        with suppress(OSError):
            return any(path.iterdir())
    return False


def _latest_mtime(paths: list[Path]) -> float:
    best = 0.0
    for p in paths:
        with suppress(OSError):
            if p.exists():
                mt = float(p.stat().st_mtime)
                if mt > best:
                    best = mt
    return best


def read_spaces_registry_names(paths: BrowserPaths, host_profile: str) -> list[str]:
    """Return sorted active space names recorded for `host_profile` without acquiring locks."""
    meta_path = paths.spaces_meta_path(host_profile)
    if not meta_path.is_file():
        return []
    try:
        parsed = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return []
    spaces = parsed.get("spaces") if isinstance(parsed, dict) else None
    if not isinstance(spaces, dict):
        return []
    return sorted(str(k) for k in spaces.keys() if str(k).strip())


def inspect_profile_persistence(paths: BrowserPaths, profile: str = "default") -> dict[str, Any]:
    """Pure read-only metadata probe of local managed browser persistence (never reads secrets/cookies)."""
    host_profile, space_name = split_space_profile_name(profile)
    chrome_dir = paths.chrome_profile_dir(host_profile)
    has_persistent = False
    has_saved_login = False
    mtime_candidates: list[Path] = [paths.state_db_path(profile)]

    if chrome_dir.is_dir():
        for rel in _PROFILE_INIT_MARKERS:
            cand = chrome_dir / rel
            if cand.exists():
                has_persistent = True
                mtime_candidates.append(cand)
        for rel in _LOGIN_STATE_MARKERS:
            cand = chrome_dir / rel
            if _path_has_data(cand):
                has_saved_login = True
                mtime_candidates.append(cand)

    db_updated = 0.0
    last_url = ""
    db_path = paths.state_db_path(profile)
    if db_path.is_file():
        with suppress(OSError, ValueError):
            st = ProfileStateStore(db_path, profile=profile).load_state()
            db_updated = float(st.updated_at_utc or 0.0)
            last_url = str(st.last_url or "")

    latest_ts = max(db_updated, _latest_mtime(mtime_candidates))
    active_spaces = [] if space_name else read_spaces_registry_names(paths, host_profile)
    result: dict[str, Any] = {
        "has_persistent_profile": has_persistent,
        "has_saved_login_state": has_saved_login,
        "can_resume_managed": bool(has_persistent and not space_name),
        "last_used_at_utc": _fmt_epoch_utc(latest_ts),
        "active_spaces": active_spaces,
    }
    if last_url:
        result["last_url"] = last_url
    if space_name:
        result["space"] = space_name
        result["host_profile"] = host_profile
    return result


def build_stopped_resume_hint(persistence: dict[str, Any], *, profile: str) -> str:
    """Return a concise actionable hint when a profile is stopped but has local persistent login data."""
    if not persistence.get("can_resume_managed"):
        return ""
    login_note = "saved login/cookie state detected" if persistence.get("has_saved_login_state") else "initialized profile data"
    prof_arg = f" --profile {profile}" if profile != "default" else ""
    last_url = str(persistence.get("last_url") or "")
    if last_url:
        return (
            f"Persistent managed profile found on disk ({login_note}; last_url={last_url}); "
            f"run `oone-browser start --managed --resume{prof_arg}` to reopen the last page."
        )
    return f"Persistent managed profile found on disk ({login_note}); run `oone-browser start --managed{prof_arg}` to resume."


def list_local_profiles(
    paths: BrowserPaths,
    *,
    listening_pids_fn: Any = None,
) -> dict[str, Any]:
    """Enumerate all local profiles with live-port, persistence, overlay, daemon, and space summaries."""
    root = paths.profiles_dir
    if not root.is_dir():
        return {"data_dir": str(paths.root), "count": 0, "profiles": []}

    pid_fn = listening_pids_fn or listening_pids_on_port
    items: list[dict[str, Any]] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_dir():
            continue
        name = entry.name
        _, space_name = split_space_profile_name(name)
        if space_name is not None:
            continue
        persistence = inspect_profile_persistence(paths, name)
        db_path = paths.state_db_path(name)
        cdp_port = 0
        ownership = "none"
        control_status = "running"
        active_target_id: str | None = None
        if db_path.is_file():
            with suppress(OSError, ValueError):
                st = ProfileStateStore(db_path, profile=name).load_state()
                cdp_port = int(st.cdp_port or 0)
                ownership = str(st.ownership or "none")
                control_status = str(st.control_status or "running")
                active_target_id = st.active_target_id
        running = False
        if cdp_port > 0:
            with suppress(OSError, RuntimeError, ValueError, TypeError):
                running = bool(pid_fn(cdp_port))
        overlay_alive = is_overlay_process_alive(paths, name, cleanup_stale=False) is not None
        daemon_alive = read_daemon_info(paths, name) is not None
        items.append(
            {
                "profile": name,
                "running": running,
                "ownership": ownership if running else "none",
                "cdp_port": cdp_port if running else 0,
                "active_target_id": active_target_id if running else None,
                "control_status": control_status,
                "has_persistent_profile": bool(persistence["has_persistent_profile"]),
                "has_saved_login_state": bool(persistence["has_saved_login_state"]),
                "can_resume_managed": bool(persistence["can_resume_managed"]),
                "overlay_running": overlay_alive,
                "daemon_running": daemon_alive,
                "active_spaces": list(persistence["active_spaces"]),
                "last_url": str(persistence.get("last_url") or ""),
                "last_used_at_utc": persistence["last_used_at_utc"],
            }
        )

    items.sort(
        key=lambda r: (
            0 if r["running"] else (1 if r["has_saved_login_state"] else 2),
            0 if r["profile"] == "default" else 1,
            str(r["profile"]).lower(),
        )
    )
    return {
        "data_dir": str(paths.root),
        "count": len(items),
        "profiles": items,
    }
