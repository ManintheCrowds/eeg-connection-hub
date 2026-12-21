# PURPOSE: Opt-in local session logger — 1 Hz band-power rollups in a private SQLite (WAL) file.
#          Stores no raw EEG, no tokens, no labels or notes. Loopback-only access lives in hub_server.
# DEPENDENCIES: sqlite3, os, stat, uuid, math (stdlib)
"""Local, privacy-minimised session log for eeg-connection-hub."""

from __future__ import annotations

import math
import os
import re
import sqlite3
import stat
import sys
import threading
import time
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DB_FILENAME = "sessions.sqlite3"
DB_SUFFIXES = ("", "-wal", "-shm", "-journal")
BANDS = ("delta", "theta", "alpha", "beta")
DEFAULT_RETENTION_DAYS = 90
ROLLUP_SEC = 1.0
_BUSY_TIMEOUT_SEC = 5.0

_UUID4_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    re.IGNORECASE | re.ASCII,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    stream_id TEXT NOT NULL,
    started_at REAL NOT NULL,
    ended_at REAL,
    sample_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS band_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    ts REAL NOT NULL,
    delta REAL,
    theta REAL,
    alpha REAL,
    beta REAL,
    alpha_theta_ratio REAL,
    focus_ratio REAL,
    signal_quality REAL,
    stale INTEGER NOT NULL DEFAULT 0,
    UNIQUE (session_id, ts)
);
CREATE INDEX IF NOT EXISTS idx_sessions_started_at ON sessions(started_at);
"""


class SessionLogError(Exception):
    """Storage could not be opened or used safely (symlink, permissions, I/O)."""


class SessionNotFound(KeyError):
    """No stored session with that id."""


class SessionConflict(Exception):
    """A session is already recording for that stream."""


def is_uuid4(value: str) -> bool:
    """Strict canonical UUIDv4 text (8-4-4-4-12 hex, version 4, RFC 4122 variant)."""
    return bool(_UUID4_RE.match(value)) and str(uuid.UUID(value)) == value.lower()


def default_log_dir() -> Path:
    """`$XDG_STATE_HOME` (POSIX) or `%LOCALAPPDATA%` (Windows), else the usual fallback."""
    if sys.platform == "win32":
        raw = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(raw) if raw else Path.home() / "AppData" / "Local"
    else:
        raw = os.environ.get("XDG_STATE_HOME", "").strip()
        base = Path(raw).expanduser() if raw else Path.home() / ".local" / "state"
    return base / "eeg-connection-hub" / "sessions"


def utc_iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _is_symlink(path: Path) -> bool:
    try:
        return stat.S_ISLNK(os.lstat(path).st_mode)
    except FileNotFoundError:
        return False


def _reject_symlink(path: Path, what: str) -> None:
    if _is_symlink(path):
        raise SessionLogError(f"refusing symlinked {what} for the session log")


def _check_private_dir(path: Path) -> None:
    _reject_symlink(path, "directory")
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):
        raise SessionLogError("session log directory path is not a directory")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise SessionLogError("session log directory is owned by another user")


def _prepare_dir(directory: Path) -> None:
    """Create missing components privately (0700) and force the log directory to 0700."""
    missing: list[Path] = []
    probe = directory
    while not probe.exists() and not _is_symlink(probe):
        missing.append(probe)
        if probe.parent == probe:
            break
        probe = probe.parent
    for path in reversed(missing):
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
        if os.name == "posix":
            os.chmod(path, 0o700)
    _check_private_dir(directory)
    if os.name == "posix":
        os.chmod(directory, 0o700)


def _check_db_files(directory: Path) -> None:
    """Reject symlinked DB / WAL / SHM / journal files and hard links."""
    base = directory / DB_FILENAME
    for suffix in DB_SUFFIXES:
        path = directory / (DB_FILENAME + suffix)
        if _is_symlink(path):
            raise SessionLogError("refusing symlinked session log database file")
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(st.st_mode):
            raise SessionLogError("session log database path is not a regular file")
        if st.st_nlink > 1:
            raise SessionLogError("refusing hard-linked session log database file")
    if base.exists() and base.resolve().parent != directory.resolve():
        raise SessionLogError("session log database escapes its directory")


def _secure_open_db_file(directory: Path) -> None:
    """Create the DB file 0600 without following symlinks (O_NOFOLLOW where available)."""
    path = directory / DB_FILENAME
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        raise SessionLogError(f"cannot open session log database ({exc.__class__.__name__})") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SessionLogError("session log database path is not a regular file")
        if os.name == "posix":
            os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def _tighten_db_files(directory: Path) -> None:
    if os.name != "posix":
        return
    for suffix in DB_SUFFIXES:
        path = directory / (DB_FILENAME + suffix)
        try:
            if not _is_symlink(path) and path.exists():
                os.chmod(path, 0o600)
        except FileNotFoundError:
            pass


def _finite(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _ratio(num: float | None, den: float | None) -> float | None:
    if num is None or den is None or den <= 0:
        return None
    out = num / den
    return out if math.isfinite(out) else None


@dataclass
class _Bucket:
    """Running sums for the current 1-second rollup of one session."""

    index: int
    frames: int = 0
    good: int = 0
    stale: bool = False
    bands: dict[str, float] = field(default_factory=lambda: dict.fromkeys(BANDS, 0.0))
    band_counts: dict[str, int] = field(default_factory=lambda: dict.fromkeys(BANDS, 0))

    def add(self, features: Mapping[str, Any], stale: bool) -> None:
        self.frames += 1
        quality = features.get("quality")
        status = quality.get("status") if isinstance(quality, Mapping) else None
        if status == "safe" and not features.get("artifact"):
            self.good += 1
        self.stale = self.stale or bool(stale)
        bands = features.get("bands")
        if not isinstance(bands, Mapping):
            return
        for name in BANDS:
            value = _finite(bands.get(name))
            if value is not None:
                self.bands[name] += value
                self.band_counts[name] += 1

    def row(self, started_at: float) -> tuple[Any, ...]:
        means = {
            name: (self.bands[name] / self.band_counts[name]) if self.band_counts[name] else None
            for name in BANDS
        }
        quality = (self.good / self.frames) if self.frames else None
        return (
            started_at + self.index * ROLLUP_SEC,
            means["delta"],
            means["theta"],
            means["alpha"],
            means["beta"],
            _ratio(means["alpha"], means["theta"]),
            _ratio(means["beta"], means["alpha"]),
            quality,
            1 if self.stale else 0,
        )


@dataclass
class _Active:
    session_id: str
    stream_id: str
    started_at: float
    bucket: _Bucket | None = None


class SessionLogger:
    """SQLite-backed session log. One instance per hub."""

    def __init__(
        self,
        log_dir: str | os.PathLike[str] | None = None,
        *,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        clock: Any = time.time,
    ) -> None:
        if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days <= 0:
            raise ValueError("session_retention_days must be a positive integer")
        self.retention_days = retention_days
        self.directory = Path(log_dir).expanduser() if log_dir else default_log_dir()
        self.db_path = self.directory / DB_FILENAME
        self._clock = clock
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        self._active: dict[str, _Active] = {}  # stream_id -> active session

    # ---------------------------------------------------------------- lifecycle
    def open(self) -> None:
        with self._lock:
            if self._conn is not None:
                return
            _prepare_dir(self.directory)
            _check_db_files(self.directory)
            _secure_open_db_file(self.directory)
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=_BUSY_TIMEOUT_SEC,
                isolation_level=None,  # explicit transactions
                check_same_thread=False,
            )
            try:
                conn.execute("PRAGMA foreign_keys = ON")
                conn.execute("PRAGMA secure_delete = ON")
                mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()
                if not mode or str(mode[0]).lower() != "wal":
                    raise SessionLogError("session log database refused WAL mode")
                conn.execute("PRAGMA synchronous = NORMAL")
                conn.executescript(_SCHEMA)
                _check_db_files(self.directory)
                _tighten_db_files(self.directory)
                # Sessions left open by a crash are closed at their last recorded rollup.
                conn.execute(
                    "UPDATE sessions SET ended_at = COALESCE("
                    "(SELECT MAX(ts) + ? FROM band_samples "
                    "WHERE band_samples.session_id = sessions.session_id),"
                    " started_at) WHERE ended_at IS NULL",
                    (ROLLUP_SEC,),
                )
            except BaseException:
                conn.close()
                raise
            self._conn = conn
            self.prune_expired()

    def close(self) -> None:
        """Flush and end active sessions, checkpoint the WAL, and close."""
        with self._lock:
            if self._conn is None:
                return
            try:
                self.stop_all()
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                self._conn.close()
                self._conn = None
                _tighten_db_files(self.directory)

    @property
    def is_open(self) -> bool:
        return self._conn is not None

    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            raise SessionLogError("session log is not open")
        return self._conn

    # ---------------------------------------------------------------- recording
    def start_session(self, stream_id: str) -> dict[str, Any]:
        with self._lock:
            conn = self._db()
            if stream_id in self._active:
                raise SessionConflict("a session is already recording for this stream")
            self.prune_expired()
            session_id = str(uuid.uuid4())
            now = float(self._clock())
            conn.execute(
                "INSERT INTO sessions (session_id, stream_id, started_at, ended_at, sample_count) "
                "VALUES (?, ?, ?, NULL, 0)",
                (session_id, stream_id, now),
            )
            self._active[stream_id] = _Active(session_id=session_id, stream_id=stream_id, started_at=now)
            _tighten_db_files(self.directory)
            return self.get_session(session_id, include_samples=False)

    def record_frame(
        self,
        stream_id: str,
        features: Mapping[str, Any],
        *,
        stale: bool = False,
        now: float | None = None,
    ) -> None:
        """Add one feature frame to the stream's active session (no-op when none is recording).

        Only the allowlisted band values, quality status, and artifact flag are read; any
        ``raw_eeg`` payload on the frame is ignored and never stored.
        """
        active = self._active.get(stream_id)
        if active is None or self._conn is None:
            return
        t = float(self._clock()) if now is None else float(now)
        index = int(max(0.0, t - active.started_at) // ROLLUP_SEC)
        with self._lock:
            if active.bucket is not None and index > active.bucket.index:
                self._flush_bucket(active)
            if active.bucket is None:
                active.bucket = _Bucket(index=index)
            active.bucket.add(features, stale)

    def _flush_bucket(self, active: _Active) -> None:
        bucket = active.bucket
        active.bucket = None
        if bucket is None or bucket.frames == 0:
            return
        conn = self._db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                "INSERT OR IGNORE INTO band_samples (session_id, ts, delta, theta, alpha, beta, "
                "alpha_theta_ratio, focus_ratio, signal_quality, stale) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (active.session_id, *bucket.row(active.started_at)),
            )
            if cur.rowcount:
                conn.execute(
                    "UPDATE sessions SET sample_count = sample_count + 1 WHERE session_id = ?",
                    (active.session_id,),
                )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    def _end(self, active: _Active) -> None:
        self._flush_bucket(active)
        self._db().execute(
            "UPDATE sessions SET ended_at = ? WHERE session_id = ? AND ended_at IS NULL",
            (float(self._clock()), active.session_id),
        )
        self._active.pop(active.stream_id, None)
        _tighten_db_files(self.directory)

    def _active_by_id(self, session_id: str) -> _Active | None:
        for active in self._active.values():
            if active.session_id == session_id:
                return active
        return None

    def stop_session(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            self._db()
            active = self._active_by_id(session_id)
            if active is not None:
                self._end(active)
            elif not self._exists(session_id):
                raise SessionNotFound(session_id)
            return self.get_session(session_id, include_samples=False)

    def stop_all(self) -> None:
        with self._lock:
            for active in list(self._active.values()):
                self._end(active)

    def active_session_ids(self) -> list[str]:
        return sorted(a.session_id for a in self._active.values())

    # ---------------------------------------------------------------- queries
    def _exists(self, session_id: str) -> bool:
        row = self._db().execute("SELECT 1 FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        return row is not None

    def _session_dict(self, row: tuple[Any, ...]) -> dict[str, Any]:
        session_id, stream_id, started_at, ended_at, sample_count = row
        return {
            "session_id": session_id,
            "stream_id": stream_id,
            "started_at": utc_iso(started_at),
            "ended_at": utc_iso(ended_at),
            "sample_count": int(sample_count),
            "recording": self._active_by_id(session_id) is not None,
        }

    _SESSION_COLS = "session_id, stream_id, started_at, ended_at, sample_count"

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db().execute(
                f"SELECT {self._SESSION_COLS} FROM sessions ORDER BY started_at DESC, session_id"
            ).fetchall()
            return [self._session_dict(r) for r in rows]

    def get_session(self, session_id: str, *, include_samples: bool = True) -> dict[str, Any]:
        with self._lock:
            conn = self._db()
            row = conn.execute(
                f"SELECT {self._SESSION_COLS} FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if row is None:
                raise SessionNotFound(session_id)
            out = self._session_dict(row)
            if include_samples:
                samples = conn.execute(
                    "SELECT ts, delta, theta, alpha, beta, alpha_theta_ratio, focus_ratio, "
                    "signal_quality, stale FROM band_samples WHERE session_id = ? ORDER BY ts",
                    (session_id,),
                ).fetchall()
                out["samples"] = [
                    {
                        "ts": utc_iso(s[0]),
                        "delta": s[1],
                        "theta": s[2],
                        "alpha": s[3],
                        "beta": s[4],
                        "alpha_theta_ratio": s[5],
                        "focus_ratio": s[6],
                        "signal_quality": s[7],
                        "stale": bool(s[8]),
                    }
                    for s in samples
                ]
            return out

    # ---------------------------------------------------------------- deletion
    def _checkpoint(self) -> None:
        # Fold the WAL back and truncate it so deleted rows do not linger in -wal.
        self._db().execute("PRAGMA wal_checkpoint(TRUNCATE)")
        _tighten_db_files(self.directory)

    def delete_session(self, session_id: str) -> bool:
        with self._lock:
            conn = self._db()
            active = self._active_by_id(session_id)
            if active is not None:
                active.bucket = None
                self._active.pop(active.stream_id, None)
            cur = conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
            deleted = cur.rowcount > 0
            self._checkpoint()
            return deleted

    def purge_all_sessions(self) -> int:
        with self._lock:
            conn = self._db()
            self._active.clear()
            cur = conn.execute("DELETE FROM sessions")
            count = max(0, cur.rowcount)
            conn.execute("DELETE FROM band_samples")  # belt and braces if FK were ever off
            self._checkpoint()
            return count

    def prune_expired(self, *, now: float | None = None) -> int:
        """Delete sessions that started more than ``retention_days`` ago (cascades samples)."""
        with self._lock:
            conn = self._db()
            t = float(self._clock()) if now is None else float(now)
            cutoff = t - self.retention_days * 86400.0
            expired = {
                r[0] for r in conn.execute("SELECT session_id FROM sessions WHERE started_at < ?", (cutoff,))
            }
            if not expired:
                return 0
            for active in list(self._active.values()):
                if active.session_id in expired:
                    active.bucket = None
                    self._active.pop(active.stream_id, None)
            cur = conn.execute("DELETE FROM sessions WHERE started_at < ?", (cutoff,))
            self._checkpoint()
            return max(0, cur.rowcount)

    # ---------------------------------------------------------------- inspection (tests)
    def table_columns(self) -> dict[str, list[str]]:
        with self._lock:
            conn = self._db()
            return {
                table: [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
                for table in ("sessions", "band_samples")
            }


def iter_db_files(directory: Path) -> Iterable[Path]:
    for suffix in DB_SUFFIXES:
        path = directory / (DB_FILENAME + suffix)
        if path.exists() or _is_symlink(path):
            yield path
