"""Read-only program directory guarantee and per-profile runtime data layout."""

from __future__ import annotations

import os
from pathlib import Path
import sys

from .errors import InvalidArgsError

_INVALID_SEGMENT_CHARS = frozenset('<>:"/\\|?*\x00')
ENV_DATA_DIR = "OONE_BROWSER_DATA_DIR"
SPACE_PROFILE_SEP = "__space__"


def validate_profile_name(profile: str) -> str:
    """Validate a single path segment profile name against path traversal and invalid chars."""
    if not isinstance(profile, str):
        raise InvalidArgsError("profile must be a string")
    if not profile or not profile.strip():
        raise InvalidArgsError("profile must be a non-empty string")
    if profile != profile.strip():
        raise InvalidArgsError("profile must not have leading or trailing whitespace")
    if profile in {".", ".."} or profile.endswith("."):
        raise InvalidArgsError(f"Invalid profile directory segment: {profile!r}")
    if any(ord(ch) < 32 or ch in _INVALID_SEGMENT_CHARS for ch in profile):
        raise InvalidArgsError(f"profile contains forbidden path characters: {profile!r}")
    return profile


def make_space_profile_name(host_profile: str, space: str) -> str:
    """Build the isolated per-space runtime profile key `<host_profile>__space__<space>`."""
    safe_host = validate_profile_name(host_profile)
    safe_space = validate_profile_name(space)
    if SPACE_PROFILE_SEP in safe_host:
        safe_host = safe_host.split(SPACE_PROFILE_SEP, 1)[0]
    if SPACE_PROFILE_SEP in safe_space:
        raise InvalidArgsError(f"space name must not contain '{SPACE_PROFILE_SEP}': {space!r}")
    return f"{safe_host}{SPACE_PROFILE_SEP}{safe_space}"


def split_space_profile_name(profile: str) -> tuple[str, str | None]:
    """Return `(host_profile, space_name)` or `(profile, None)` for regular profiles."""
    if SPACE_PROFILE_SEP in profile:
        host, space = profile.split(SPACE_PROFILE_SEP, 1)
        if host and space:
            return host, space
    return profile, None


def default_data_root() -> Path:
    """Resolve the OS user-data directory so the installation directory stays 100% read-only."""
    override = os.environ.get(ENV_DATA_DIR, "").strip()
    if override:
        return Path(os.path.expandvars(override)).expanduser().resolve()

    if sys.platform == "win32":
        local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_appdata).resolve() if local_appdata else (Path.home() / "AppData" / "Local").resolve()
        return base / "oone-browser"

    if sys.platform == "darwin":
        return (Path.home() / "Library" / "Application Support" / "oone-browser").resolve()

    xdg_data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg_data_home).resolve() if xdg_data_home else (Path.home() / ".local" / "share").resolve()
    return base / "oone-browser"


class BrowserPaths:
    """Isolated runtime storage layout under `<data_root>/profiles/<profile>/`."""

    def __init__(self, data_dir: Path | str | None = None) -> None:
        self._root = (
            Path(os.path.expandvars(str(data_dir))).expanduser().resolve()
            if data_dir is not None
            else default_data_root()
        )

    @property
    def root(self) -> Path:
        return self._root

    @property
    def profiles_dir(self) -> Path:
        return self._root / "profiles"

    def profile_dir(self, profile: str = "default") -> Path:
        safe = validate_profile_name(profile)
        profiles_root = self.profiles_dir.resolve()
        target = (profiles_root / safe).resolve()
        if not target.is_relative_to(profiles_root):
            raise InvalidArgsError(f"profile escapes profiles directory: {profile!r}")
        return target

    def chrome_profile_dir(self, profile: str = "default") -> Path:
        return self.profile_dir(profile) / "chrome-profile"

    def screenshots_dir(self, profile: str = "default") -> Path:
        return self.profile_dir(profile) / "screenshots"

    def downloads_dir(self, profile: str = "default") -> Path:
        return self.profile_dir(profile) / "downloads"

    def state_db_path(self, profile: str = "default") -> Path:
        return self.profile_dir(profile) / "state.db"

    def action_lock_path(self, profile: str = "default") -> Path:
        return self.profile_dir(profile) / "action.lock"

    def daemon_socket_path(self, profile: str = "default") -> Path:
        return self.profile_dir(profile) / "daemon.sock"

    def daemon_info_path(self, profile: str = "default") -> Path:
        return self.profile_dir(profile) / "daemon.json"

    def overlay_info_path(self, profile: str = "default") -> Path:
        return self.profile_dir(profile) / "overlay.json"

    def overlay_lock_path(self, profile: str = "default") -> Path:
        return self.profile_dir(profile) / "overlay.lock"

    def recording_path(self, profile: str = "default") -> Path:
        return self.profile_dir(profile) / "recording.json"

    def pending_dialog_flag_path(self, profile: str = "default") -> Path:
        return self.profile_dir(profile) / ".pending_js_dialog"

    def downloads_configured_flag_path(self, profile: str = "default") -> Path:
        return self.profile_dir(profile) / ".downloads_configured"

    def overlay_disabled_flag_path(self, profile: str = "default") -> Path:
        return self.profile_dir(profile) / ".overlay_disabled"

    def spaces_meta_path(self, profile: str = "default") -> Path:
        host, _ = split_space_profile_name(profile)
        return self.profile_dir(host) / "spaces.json"

    def spaces_lock_path(self, profile: str = "default") -> Path:
        host, _ = split_space_profile_name(profile)
        return self.profile_dir(host) / "spaces.lock"

    @property
    def bin_dir(self) -> Path:
        return self._root / "bin"

    @property
    def recipes_dir(self) -> Path:
        return self._root / "recipes"

    def recipe_path(self, name: str) -> Path:
        safe = validate_profile_name(name)
        recipes_root = self.recipes_dir.resolve()
        target = (recipes_root / f"{safe}.json").resolve()
        if not target.is_relative_to(recipes_root):
            raise InvalidArgsError(f"recipe name escapes recipes directory: {name!r}")
        return target

    def ensure_profile_dirs(self, profile: str = "default") -> Path:
        """Idempotently create profile, chrome-profile, and screenshots directories."""
        pdir = self.profile_dir(profile)
        for directory in (
            self._root,
            self.profiles_dir,
            pdir,
            self.chrome_profile_dir(profile),
            self.screenshots_dir(profile),
            self.downloads_dir(profile),
        ):
            directory.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                try:
                    os.chmod(directory, 0o700)
                except OSError:
                    pass
        return pdir

    def __repr__(self) -> str:
        return f"BrowserPaths(root={str(self._root)!r})"
