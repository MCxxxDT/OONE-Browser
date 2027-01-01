"""Cross-process SQLite WAL state store, suppression leases, and advisory file locking."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Any
from uuid import uuid4

from .core.clock import Clock, DEFAULT_CLOCK
from .errors import LockTimeoutError
from .hooks import ControlDecision
from .models import ControlStatus, OwnershipMode, PacingSnapshot, ProfileState, SnapshotPayload

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS profile_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    profile TEXT NOT NULL,
    cdp_http TEXT NOT NULL DEFAULT '',
    cdp_port INTEGER NOT NULL DEFAULT 0,
    ownership TEXT NOT NULL DEFAULT 'none',
    active_target_id TEXT,
    owned_pids_json TEXT NOT NULL DEFAULT '[]',
    cursor_x REAL,
    cursor_y REAL,
    cursor_updated_at REAL NOT NULL DEFAULT 0.0,
    consecutive_actions INTEGER NOT NULL DEFAULT 0,
    total_actions INTEGER NOT NULL DEFAULT 0,
    micro_rest_count INTEGER NOT NULL DEFAULT 0,
    last_action_at_utc REAL NOT NULL DEFAULT 0.0,
    recent_timestamps_json TEXT NOT NULL DEFAULT '[]',
    next_recommended_cooldown REAL NOT NULL DEFAULT 0.0,
    suppressed_until_utc REAL NOT NULL DEFAULT 0.0,
    control_status TEXT NOT NULL DEFAULT 'running',
    control_reason TEXT NOT NULL DEFAULT '',
    last_snapshot_json TEXT NOT NULL DEFAULT '',
    snapshot_history_json TEXT NOT NULL DEFAULT '[]',
    last_click_x REAL,
    last_click_y REAL,
    last_click_no_jitter INTEGER NOT NULL DEFAULT 0,
    last_url TEXT NOT NULL DEFAULT '',
    updated_at_utc REAL NOT NULL DEFAULT 0.0
);

CREATE TABLE IF NOT EXISTS suppression_leases (
    lease_id TEXT PRIMARY KEY,
    pid INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    expires_at_utc REAL NOT NULL
);
"""


class CrossProcessFileLock:
    """OS-level advisory cross-process lock for serializing CLI commands on a single profile."""

    def __init__(
        self,
        lock_path: Path,
        *,
        timeout: float = 15.0,
        poll_interval: float = 0.05,
        clock: Clock | None = None,
    ) -> None:
        self._path = Path(lock_path)
        self._timeout = max(0.05, float(timeout))
        self._poll_interval = max(0.01, float(poll_interval))
        self._clock: Clock = clock or DEFAULT_CLOCK

    @staticmethod
    def _try_acquire_fd(fd: int) -> bool:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                return False
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    @staticmethod
    def _release_fd(fd: int) -> None:
        with suppress(OSError):
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)

    def _open_lock_fd(self) -> int:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR
        fd = os.open(str(self._path), flags, 0o600)
        try:
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"0")
        except OSError:
            os.close(fd)
            raise
        return fd

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[None]:
        fd = self._open_lock_fd()
        acquired = False
        deadline = self._clock.monotonic() + self._timeout
        wall_deadline = time.monotonic() + self._timeout
        try:
            while True:
                if self._try_acquire_fd(fd):
                    acquired = True
                    break
                if self._clock.monotonic() >= deadline or time.monotonic() >= wall_deadline:
                    raise LockTimeoutError(
                        f"Timed out waiting for profile execution lock: {self._path.name}",
                        details={"lock_path": str(self._path), "timeout_seconds": self._timeout},
                    )
                await asyncio.sleep(self._poll_interval)
            yield
        finally:
            if acquired:
                self._release_fd(fd)
            with suppress(OSError):
                os.close(fd)

    @contextmanager
    def acquire_sync(self) -> Iterator[None]:
        fd = self._open_lock_fd()
        acquired = False
        deadline = self._clock.monotonic() + self._timeout
        wall_deadline = time.monotonic() + self._timeout
        try:
            while True:
                if self._try_acquire_fd(fd):
                    acquired = True
                    break
                if self._clock.monotonic() >= deadline or time.monotonic() >= wall_deadline:
                    raise LockTimeoutError(
                        f"Timed out waiting for profile execution lock: {self._path.name}",
                        details={"lock_path": str(self._path), "timeout_seconds": self._timeout},
                    )
                time.sleep(self._poll_interval)
            yield
        finally:
            if acquired:
                self._release_fd(fd)
            with suppress(OSError):
                os.close(fd)


class ProfileStateStore:
    """SQLite WAL store persisting session binding, cursor continuity, pacing, and quiet leases."""

    def __init__(
        self,
        db_path: Path,
        *,
        profile: str = "default",
        clock: Clock | None = None,
    ) -> None:
        self._db_path = Path(db_path)
        self._profile = profile
        self._clock: Clock = clock or DEFAULT_CLOCK
        self._initialized = False

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _now_ts(self) -> float:
        return float(self._clock.now().timestamp())

    def _connect(self, *, init_wal: bool = False) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None keeps autocommit; set WAL only during initialize() to avoid per-read header locks.
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        if init_wal:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def initialize(self) -> None:
        if self._initialized and self._db_path.exists():
            return
        conn = self._connect(init_wal=True)
        try:
            conn.executescript(_SCHEMA_SQL)
            # Seamless forward migration for existing state.db files created by Phase 1.
            existing_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(profile_state)").fetchall()
            }
            migrations = (
                ("last_snapshot_json", "TEXT NOT NULL DEFAULT ''"),
                ("snapshot_history_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("last_click_x", "REAL"),
                ("last_click_y", "REAL"),
                ("last_click_no_jitter", "INTEGER NOT NULL DEFAULT 0"),
                ("last_url", "TEXT NOT NULL DEFAULT ''"),
            )
            for col_name, col_def in migrations:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE profile_state ADD COLUMN {col_name} {col_def}")
            now_ts = self._now_ts()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO profile_state (id, profile, updated_at_utc)
                    VALUES (1, ?, ?)
                    """,
                    (self._profile, now_ts),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()
        if os.name != "nt":
            with suppress(OSError):
                os.chmod(self._db_path, 0o600)
        self._initialized = True

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        self.initialize()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    _STATE_SELECT_SQL = (
        "SELECT profile, cdp_http, cdp_port, ownership, active_target_id, owned_pids_json, "
        "cursor_x, cursor_y, cursor_updated_at, consecutive_actions, total_actions, "
        "micro_rest_count, last_action_at_utc, recent_timestamps_json, next_recommended_cooldown, "
        "suppressed_until_utc, control_status, control_reason, last_url, updated_at_utc "
        "FROM profile_state WHERE id = 1"
    )

    def load_state(self) -> ProfileState:
        self.initialize()
        conn = self._connect()
        try:
            row = conn.execute(self._STATE_SELECT_SQL).fetchone()
        finally:
            conn.close()
        if row is None:
            return ProfileState(profile=self._profile)

        owned_pids: list[int] = []
        with suppress(Exception):
            parsed = json.loads(row["owned_pids_json"] or "[]")
            if isinstance(parsed, list):
                owned_pids = [int(p) for p in parsed if int(p) > 0]

        recent_ts: list[float] = []
        with suppress(Exception):
            parsed_ts = json.loads(row["recent_timestamps_json"] or "[]")
            if isinstance(parsed_ts, list):
                recent_ts = [float(x) for x in parsed_ts]

        ownership_val = str(row["ownership"] or "none")
        ownership: OwnershipMode = (
            ownership_val if ownership_val in {"managed", "external", "none"} else "none"
        )
        ctrl_val = str(row["control_status"] or "running")
        ctrl_status: ControlStatus = (
            ctrl_val if ctrl_val in {"running", "paused", "aborted"} else "running"
        )

        return ProfileState(
            profile=str(row["profile"] or self._profile),
            cdp_http=str(row["cdp_http"] or ""),
            cdp_port=int(row["cdp_port"] or 0),
            ownership=ownership,
            active_target_id=row["active_target_id"],
            owned_pids=owned_pids,
            cursor_x=row["cursor_x"],
            cursor_y=row["cursor_y"],
            cursor_updated_at=float(row["cursor_updated_at"] or 0.0),
            pacing=PacingSnapshot(
                consecutive_actions=int(row["consecutive_actions"] or 0),
                total_actions=int(row["total_actions"] or 0),
                micro_rest_count=int(row["micro_rest_count"] or 0),
                last_action_at_utc=float(row["last_action_at_utc"] or 0.0),
                recent_action_timestamps=recent_ts,
                next_recommended_cooldown_seconds=float(row["next_recommended_cooldown"] or 0.0),
            ),
            suppressed_until_utc=float(row["suppressed_until_utc"] or 0.0),
            control_status=ctrl_status,
            control_reason=str(row["control_reason"] or ""),
            last_url=str(row["last_url"] or ""),
            updated_at_utc=float(row["updated_at_utc"] or 0.0),
        )

    def update_session(
        self,
        *,
        cdp_http: str | None = None,
        cdp_port: int | None = None,
        ownership: OwnershipMode | None = None,
        active_target_id: str | None = ...,  # type: ignore[assignment]
        owned_pids: list[int] | None = None,
    ) -> ProfileState:
        now_ts = self._now_ts()
        with self._write_tx() as conn:
            updates: list[str] = ["updated_at_utc = ?"]
            params: list[Any] = [now_ts]
            if cdp_http is not None:
                updates.append("cdp_http = ?")
                params.append(cdp_http.rstrip("/"))
            if cdp_port is not None:
                updates.append("cdp_port = ?")
                params.append(int(cdp_port))
            if ownership is not None:
                updates.append("ownership = ?")
                params.append(ownership)
            if active_target_id is not ...:
                updates.append("active_target_id = ?")
                params.append(active_target_id)
            if owned_pids is not None:
                updates.append("owned_pids_json = ?")
                params.append(json.dumps(sorted({int(p) for p in owned_pids if int(p) > 0})))
            conn.execute(f"UPDATE profile_state SET {', '.join(updates)} WHERE id = 1", params)
        return self.load_state()

    def clear_session(self) -> ProfileState:
        return self.update_session(
            cdp_http="",
            cdp_port=0,
            ownership="none",
            active_target_id=None,
            owned_pids=[],
        )

    def update_cursor(self, x: float | None, y: float | None) -> None:
        now_ts = self._now_ts()
        with self._write_tx() as conn:
            conn.execute(
                """
                UPDATE profile_state
                SET cursor_x = ?, cursor_y = ?, cursor_updated_at = ?, updated_at_utc = ?
                WHERE id = 1
                """,
                (x, y, now_ts, now_ts),
            )

    def record_pacing(self, snapshot: PacingSnapshot) -> None:
        now_ts = self._now_ts()
        with self._write_tx() as conn:
            conn.execute(
                """
                UPDATE profile_state
                SET consecutive_actions = ?,
                    total_actions = ?,
                    micro_rest_count = ?,
                    last_action_at_utc = ?,
                    recent_timestamps_json = ?,
                    next_recommended_cooldown = ?,
                    updated_at_utc = ?
                WHERE id = 1
                """,
                (
                    int(snapshot.consecutive_actions),
                    int(snapshot.total_actions),
                    int(snapshot.micro_rest_count),
                    float(snapshot.last_action_at_utc),
                    json.dumps([float(t) for t in snapshot.recent_action_timestamps[-12:]]),
                    float(snapshot.next_recommended_cooldown_seconds),
                    now_ts,
                ),
            )

    def acquire_suppression_lease(
        self,
        *,
        reason: str = "action",
        ttl_seconds: float = 60.0,
        lease_id: str | None = None,
        pid: int | None = None,
    ) -> str:
        """Create a crash-safe cross-process suppression lease so `watch` ignores self-actions."""
        lid = lease_id or uuid4().hex
        now_ts = self._now_ts()
        expires_at = now_ts + max(1.0, float(ttl_seconds))
        proc_pid = os.getpid() if pid is None else int(pid)
        with self._write_tx() as conn:
            conn.execute("DELETE FROM suppression_leases WHERE expires_at_utc <= ?", (now_ts,))
            conn.execute(
                """
                INSERT OR REPLACE INTO suppression_leases (lease_id, pid, reason, expires_at_utc)
                VALUES (?, ?, ?, ?)
                """,
                (lid, proc_pid, str(reason), expires_at),
            )
        return lid

    def release_suppression_lease(
        self,
        lease_id: str,
        *,
        trailing_seconds: float = 2.0,
    ) -> float:
        """Release an active suppression lease and extend the trailing quiet window."""
        now_ts = self._now_ts()
        tail_until = now_ts + max(0.0, float(trailing_seconds))
        with self._write_tx() as conn:
            conn.execute("DELETE FROM suppression_leases WHERE lease_id = ? OR expires_at_utc <= ?", (lease_id, now_ts))
            conn.execute(
                """
                UPDATE profile_state
                SET suppressed_until_utc = MAX(suppressed_until_utc, ?),
                    updated_at_utc = ?
                WHERE id = 1
                """,
                (tail_until, now_ts),
            )
        return tail_until

    def is_suppressed_now(self) -> tuple[bool, float]:
        """Read-only check whether any cross-process lease or trailing quiet window is active."""
        self.initialize()
        now_ts = self._now_ts()
        conn = self._connect()
        try:
            lease_row = conn.execute(
                "SELECT MAX(expires_at_utc) AS max_exp FROM suppression_leases WHERE expires_at_utc > ?",
                (now_ts,),
            ).fetchone()
            state_row = conn.execute(
                "SELECT suppressed_until_utc FROM profile_state WHERE id = 1"
            ).fetchone()
        finally:
            conn.close()

        lease_exp = float(lease_row["max_exp"]) if lease_row and lease_row["max_exp"] is not None else 0.0
        tail_until = float(state_row["suppressed_until_utc"]) if state_row else 0.0
        effective_until = max(lease_exp, tail_until)
        if effective_until > now_ts:
            return True, round(effective_until - now_ts, 3)
        return False, 0.0

    def set_control_status(self, status: ControlStatus, *, reason: str = "") -> ControlDecision:
        now_ts = self._now_ts()
        with self._write_tx() as conn:
            conn.execute(
                """
                UPDATE profile_state
                SET control_status = ?, control_reason = ?, updated_at_utc = ?
                WHERE id = 1
                """,
                (status, str(reason), now_ts),
            )
        return ControlDecision(status=status, reason=str(reason))

    def get_control_status(self) -> ControlDecision:
        self.initialize()
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT control_status, control_reason FROM profile_state WHERE id = 1"
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return ControlDecision(status="running", reason="")
        ctrl_val = str(row["control_status"] or "running")
        ctrl_status: ControlStatus = (
            ctrl_val if ctrl_val in {"running", "paused", "aborted"} else "running"
        )
        return ControlDecision(status=ctrl_status, reason=str(row["control_reason"] or ""))

    def save_snapshot(self, snapshot: SnapshotPayload) -> None:
        now_ts = self._now_ts()
        encoded = snapshot.model_dump_json()
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT snapshot_history_json FROM profile_state WHERE id = 1"
            ).fetchone()
            history: list[dict[str, str]] = []
            if row and row["snapshot_history_json"]:
                with suppress(json.JSONDecodeError, ValueError, TypeError):
                    raw_hist = json.loads(str(row["snapshot_history_json"]))
                    if isinstance(raw_hist, list):
                        history = [
                            item
                            for item in raw_hist
                            if isinstance(item, dict)
                            and isinstance(item.get("id"), str)
                            and isinstance(item.get("json"), str)
                            and item["id"] != snapshot.snapshot_id
                        ]
            history.append({"id": snapshot.snapshot_id, "target_id": snapshot.target_id, "json": encoded})
            history = history[-16:]
            clean_url = str(snapshot.url or "").strip()
            if clean_url.startswith(("http://", "https://")):
                conn.execute(
                    """
                    UPDATE profile_state
                    SET last_snapshot_json = ?, snapshot_history_json = ?, last_url = ?, updated_at_utc = ?
                    WHERE id = 1
                    """,
                    (encoded, json.dumps(history, ensure_ascii=False), clean_url, now_ts),
                )
            else:
                conn.execute(
                    """
                    UPDATE profile_state
                    SET last_snapshot_json = ?, snapshot_history_json = ?, updated_at_utc = ?
                    WHERE id = 1
                    """,
                    (encoded, json.dumps(history, ensure_ascii=False), now_ts),
                )

    def load_snapshot(self, *, target_id: str | None = None) -> SnapshotPayload | None:
        self.initialize()
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT last_snapshot_json, snapshot_history_json FROM profile_state WHERE id = 1"
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        want_tab = str(target_id or "").strip()
        if row["last_snapshot_json"]:
            with suppress(ValueError):
                latest = SnapshotPayload.model_validate_json(str(row["last_snapshot_json"]))
                if not want_tab or latest.target_id == want_tab:
                    return latest
        if want_tab and row["snapshot_history_json"]:
            with suppress(json.JSONDecodeError, ValueError, TypeError):
                raw_hist = json.loads(str(row["snapshot_history_json"]))
                if isinstance(raw_hist, list):
                    for item in reversed(raw_hist):
                        if not isinstance(item, dict) or not item.get("json") or item.get("invalidated"):
                            continue
                        item_tab = str(item.get("target_id") or "")
                        if item_tab and item_tab != want_tab:
                            continue
                        with suppress(ValueError):
                            snap = SnapshotPayload.model_validate_json(str(item["json"]))
                            if snap.target_id == want_tab:
                                return snap
        return None

    def load_snapshot_by_id(
        self,
        snapshot_id: str | None,
        *,
        target_id: str | None = None,
    ) -> SnapshotPayload | None:
        """Load a cached snapshot by exact `snapshot_id`, or latest (per-tab when `target_id` given)."""
        clean = str(snapshot_id or "").strip()
        if not clean:
            return None
        if clean.lower() in {"last", "latest"}:
            return self.load_snapshot(target_id=target_id) or self.load_snapshot()
        self.initialize()
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT last_snapshot_json, snapshot_history_json FROM profile_state WHERE id = 1"
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        if row["last_snapshot_json"]:
            with suppress(ValueError):
                latest = SnapshotPayload.model_validate_json(str(row["last_snapshot_json"]))
                if latest.snapshot_id == clean:
                    return latest
        if row["snapshot_history_json"]:
            with suppress(json.JSONDecodeError, ValueError, TypeError):
                raw_hist = json.loads(str(row["snapshot_history_json"]))
                if isinstance(raw_hist, list):
                    for item in reversed(raw_hist):
                        if isinstance(item, dict) and item.get("id") == clean and item.get("json"):
                            return SnapshotPayload.model_validate_json(str(item["json"]))
        return None

    def find_historical_ref_snapshot_id(
        self,
        ref: str,
        *,
        target_id: str | None = None,
        exclude_snapshot_id: str | None = None,
    ) -> str | None:
        """Return the most recent historical snapshot_id that contained `ref` (for stale vs unknown distinction)."""
        clean_ref = str(ref or "").strip()
        if not clean_ref:
            return None
        self.initialize()
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT snapshot_history_json FROM profile_state WHERE id = 1"
            ).fetchone()
        finally:
            conn.close()
        if row is None or not row["snapshot_history_json"]:
            return None
        raw_hist: Any = None
        with suppress(json.JSONDecodeError, ValueError, TypeError):
            raw_hist = json.loads(str(row["snapshot_history_json"]))
        if not isinstance(raw_hist, list):
            return None
        want_tab = str(target_id or "").strip()
        excl = str(exclude_snapshot_id or "").strip()
        for item in reversed(raw_hist):
            if not isinstance(item, dict) or not item.get("json"):
                continue
            sid = str(item.get("id") or "")
            if excl and sid == excl:
                continue
            item_tab = str(item.get("target_id") or "")
            if want_tab and item_tab and item_tab != want_tab:
                continue
            with suppress(ValueError):
                snap = SnapshotPayload.model_validate_json(str(item["json"]))
                if any(el.ref == clean_ref for el in snap.elements):
                    return snap.snapshot_id
        return None

    def record_last_url(self, url: str) -> None:
        """Persist a sanitized non-blank HTTP(S) URL so stopped status & `start --resume` can recover it."""
        clean = str(url or "").strip()
        if not clean.startswith(("http://", "https://")):
            return
        now_ts = self._now_ts()
        with self._write_tx() as conn:
            conn.execute(
                "UPDATE profile_state SET last_url = ?, updated_at_utc = ? WHERE id = 1",
                (clean, now_ts),
            )

    def invalidate_active_snapshot(self, *, target_id: str | None = None) -> None:
        """Invalidate active snapshot for `target_id` (or all) while keeping history for STALE_TARGET reporting."""
        now_ts = self._now_ts()
        want_tab = str(target_id or "").strip()
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT last_snapshot_json, snapshot_history_json FROM profile_state WHERE id = 1"
            ).fetchone()
            new_last = str(row["last_snapshot_json"] or "") if row else ""
            if new_last:
                if not want_tab:
                    new_last = ""
                else:
                    with suppress(ValueError):
                        if SnapshotPayload.model_validate_json(new_last).target_id == want_tab:
                            new_last = ""
            new_hist_json = str(row["snapshot_history_json"] or "[]") if row else "[]"
            with suppress(json.JSONDecodeError, ValueError, TypeError):
                raw_hist = json.loads(new_hist_json)
                if isinstance(raw_hist, list):
                    for item in raw_hist:
                        if isinstance(item, dict) and (not want_tab or str(item.get("target_id") or "") == want_tab):
                            item["invalidated"] = True
                    new_hist_json = json.dumps(raw_hist, ensure_ascii=False)
            conn.execute(
                "UPDATE profile_state SET last_snapshot_json = ?, snapshot_history_json = ?, updated_at_utc = ? WHERE id = 1",
                (new_last, new_hist_json, now_ts),
            )

    def clear_snapshot(self) -> None:
        now_ts = self._now_ts()
        with self._write_tx() as conn:
            conn.execute(
                "UPDATE profile_state SET last_snapshot_json = '', snapshot_history_json = '[]', updated_at_utc = ? WHERE id = 1",
                (now_ts,),
            )

    def check_and_record_click_point(
        self,
        x: float,
        y: float,
        *,
        no_jitter: bool,
    ) -> bool:
        """Return True if this is a repeated zero-variance `--no-jitter` click on identical coords."""
        self.initialize()
        repeated = False
        now_ts = self._now_ts()
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT last_click_x, last_click_y, last_click_no_jitter FROM profile_state WHERE id = 1"
            ).fetchone()
            if (
                no_jitter
                and row is not None
                and row["last_click_x"] is not None
                and row["last_click_y"] is not None
                and int(row["last_click_no_jitter"] or 0) == 1
                and abs(float(row["last_click_x"]) - float(x)) < 0.05
                and abs(float(row["last_click_y"]) - float(y)) < 0.05
            ):
                repeated = True
            conn.execute(
                """
                UPDATE profile_state
                SET last_click_x = ?, last_click_y = ?, last_click_no_jitter = ?, updated_at_utc = ?
                WHERE id = 1
                """,
                (float(x), float(y), 1 if no_jitter else 0, now_ts),
            )
        return repeated
