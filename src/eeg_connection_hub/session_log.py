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
from collections import deque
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
# Short busy timeout: DB calls run on worker threads, and a locked DB should fail fast (HTTP 503)
# rather than tie up a worker for seconds.
_BUSY_TIMEOUT_SEC = 1.0
# Background writer: how often queued rollups are retried, and how many may queue while the DB is locked.
_WRITER_INTERVAL_SEC = 0.5
_MAX_PENDING_ROWS = 6 * 3600  # about 6 hours of 1 Hz rows per hub; oldest dropped beyond this
_CHECKPOINT_RETRIES = 5
_CHECKPOINT_RETRY_DELAY_SEC = 0.05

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


def _expanduser(path: str) -> Path:
    """Expand ``~`` / ``~user``; raise SessionLogError instead of RuntimeError for unknown users."""
    try:
        return Path(path).expanduser()
    except RuntimeError as exc:
        raise SessionLogError("cannot expand '~' in the session log path (unknown user or no home)") from exc


def default_log_dir() -> Path:
    """`$XDG_STATE_HOME` (POSIX) or `%LOCALAPPDATA%` (Windows), else the usual fallback.

    Per the XDG basedir spec, a relative env value is invalid and ignored, so the result never
    depends on the current working directory (which could be inside a repository).
    """
    if sys.platform == "win32":
        raw = os.environ.get("LOCALAPPDATA", "").strip()
        fallback = Path.home() / "AppData" / "Local"
        try:
            base = Path(raw).expanduser() if raw else fallback
        except RuntimeError:
            base = fallback
    else:
        raw = os.environ.get("XDG_STATE_HOME", "").strip()
        fallback = Path.home() / ".local" / "state"
        try:
            base = Path(raw).expanduser() if raw else fallback
        except RuntimeError:
            # e.g. ~unknownuser: treat as invalid and use the home default.
            base = fallback
    if not base.is_absolute():
        base = fallback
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


def _reject_symlink_ancestors(directory: Path) -> None:
    """Reject a symlink anywhere in the path, not just at the leaf log directory."""
    for ancestor in (directory, *directory.parents):
        if _is_symlink(ancestor):
            raise SessionLogError("refusing session log path with a symlinked directory component")


def _prepare_dir(directory: Path) -> None:
    """Create missing components privately (0700) and force the log directory to 0700."""
    if not directory.is_absolute():
        raise SessionLogError("session log directory must be an absolute path")
    _reject_symlink_ancestors(directory)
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
        self.directory = _expanduser(str(log_dir)) if log_dir else default_log_dir()
        if log_dir and not self.directory.is_absolute():
            raise SessionLogError("session log directory must be an absolute path")
        self.db_path = self.directory / DB_FILENAME
        self._clock = clock
        self._conn: sqlite3.Connection | None = None
        # Guards in-memory state only (_active, pending rows, flags). It is never held while
        # waiting on SQLite, so record_frame on the event loop never waits for disk or locks.
        self._lock = threading.RLock()
        # Serializes SQLite use across worker threads (HTTP handlers, writer, shutdown).
        self._db_lock = threading.RLock()
        self._active: dict[str, _Active] = {}  # stream_id -> active session
        self._pending: deque[tuple[str, tuple[Any, ...]]] = deque()
        self._dropped_rows = 0
        self._checkpoint_pending = False
        self._writer: threading.Thread | None = None
        self._writer_wake = threading.Event()
        self._writer_stop = threading.Event()

    # ---------------------------------------------------------------- lifecycle
    def open(self) -> None:
        with self._db_lock:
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
            with self._lock:
                self._conn = conn
            self.prune_expired()
            self._start_writer()

    def close(self) -> None:
        """Flush and end active sessions, checkpoint the WAL, and close."""
        self._stop_writer()
        with self._db_lock:
            conn = self._conn
            if conn is None:
                return
            try:
                self.stop_all()
                self._drain_pending()
                self._checkpoint()
            except sqlite3.Error:
                pass  # best effort on shutdown
            finally:
                with self._lock:
                    self._conn = None
                conn.close()
                _tighten_db_files(self.directory)

    @property
    def is_open(self) -> bool:
        return self._conn is not None

    def _db(self) -> sqlite3.Connection:
        conn = self._conn
        if conn is None:
            raise SessionLogError("session log is not open")
        return conn

    # ---------------------------------------------------------------- background writer
    def _start_writer(self) -> None:
        self._writer_stop.clear()
        self._writer = threading.Thread(
            target=self._writer_loop, name="eeg-session-log-writer", daemon=True
        )
        self._writer.start()

    def _stop_writer(self) -> None:
        writer = self._writer
        self._writer = None
        if writer is None:
            return
        self._writer_stop.set()
        self._writer_wake.set()
        writer.join(timeout=_BUSY_TIMEOUT_SEC * (_CHECKPOINT_RETRIES + 1) + 2.0)

    def _writer_loop(self) -> None:
        while not self._writer_stop.is_set():
            self._writer_wake.wait(_WRITER_INTERVAL_SEC)
            self._writer_wake.clear()
            if self._writer_stop.is_set():
                break
            try:
                self._drain_pending()
                if self._checkpoint_pending:
                    with self._db_lock:
                        if self._conn is not None and self._checkpoint():
                            self._checkpoint_pending = False
            except (sqlite3.Error, SessionLogError, OSError):
                pass  # retried on the next wake

    def _drain_pending(self) -> None:
        """Write queued rollups in order. Stops (keeping the queue) if the DB is locked."""
        with self._db_lock:
            while True:
                with self._lock:
                    if not self._pending or self._conn is None:
                        return
                    item = self._pending[0]
                try:
                    # Never wait in the busy handler here: holding _db_lock through a busy wait
                    # would delay DELETE / GET requests queued behind the writer.
                    self._insert_row(*item, wait=False)
                except sqlite3.IntegrityError:
                    pass  # session was deleted meanwhile; drop the row
                except sqlite3.OperationalError:
                    return  # locked/busy: keep queued and retry later
                with self._lock:
                    if self._pending and self._pending[0] == item:
                        self._pending.popleft()

    def _insert_row(self, session_id: str, row: tuple[Any, ...], *, wait: bool = True) -> None:
        conn = self._db()
        if not wait:
            conn.execute("PRAGMA busy_timeout = 0")
        try:
            conn.execute("BEGIN IMMEDIATE")
        except BaseException:
            if not wait:
                conn.execute(f"PRAGMA busy_timeout = {int(_BUSY_TIMEOUT_SEC * 1000)}")
            raise
        try:
            cur = conn.execute(
                "INSERT OR IGNORE INTO band_samples (session_id, ts, delta, theta, alpha, beta, "
                "alpha_theta_ratio, focus_ratio, signal_quality, stale) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (session_id, *row),
            )
            if cur.rowcount:
                conn.execute(
                    "UPDATE sessions SET sample_count = sample_count + 1 WHERE session_id = ?",
                    (session_id,),
                )
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            if not wait:
                conn.execute(f"PRAGMA busy_timeout = {int(_BUSY_TIMEOUT_SEC * 1000)}")

    def _queue_bucket_locked(self, active: _Active) -> None:
        """Move the finished bucket of ``active`` to the pending queue. Caller holds ``_lock``."""
        bucket = active.bucket
        active.bucket = None
        if bucket is None or bucket.frames == 0:
            return
        self._pending.append((active.session_id, bucket.row(active.started_at)))
        while len(self._pending) > _MAX_PENDING_ROWS:
            self._pending.popleft()
            self._dropped_rows += 1
        self._writer_wake.set()

    @property
    def pending_rows(self) -> int:
        with self._lock:
            return len(self._pending)

    # ---------------------------------------------------------------- recording
    def start_session(self, stream_id: str) -> dict[str, Any]:
        with self._db_lock:
            conn = self._db()
            with self._lock:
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
            with self._lock:
                self._active[stream_id] = _Active(
                    session_id=session_id, stream_id=stream_id, started_at=now
                )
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

        Memory-only and non-blocking: finished 1-second buckets are queued and written by the
        background writer thread, so this never waits on SQLite or a database lock. All shared
        state is read only while holding ``_lock``.
        Only the allowlisted band values, quality status, and artifact flag are read; any
        ``raw_eeg`` payload on the frame is ignored and never stored.
        """
        t = float(self._clock()) if now is None else float(now)
        with self._lock:
            if self._conn is None:
                return
            active = self._active.get(stream_id)
            if active is None:
                return
            index = int(max(0.0, t - active.started_at) // ROLLUP_SEC)
            if active.bucket is not None and index > active.bucket.index:
                self._queue_bucket_locked(active)
            if active.bucket is None:
                active.bucket = _Bucket(index=index)
            active.bucket.add(features, stale)

    def _flush_session_rows(self, session_id: str) -> None:
        """Write queued rows for ``session_id`` now. Raises OperationalError if the DB is locked."""
        while True:
            with self._lock:
                item = next((p for p in self._pending if p[0] == session_id), None)
            if item is None:
                return
            try:
                self._insert_row(*item)
            except sqlite3.IntegrityError:
                pass
            with self._lock:
                try:
                    self._pending.remove(item)
                except ValueError:
                    pass

    def _end(self, active: _Active) -> None:
        """Flush ``active`` and mark it ended. Caller holds ``_db_lock``. State kept on error."""
        with self._lock:
            self._queue_bucket_locked(active)
        self._flush_session_rows(active.session_id)
        self._db().execute(
            "UPDATE sessions SET ended_at = ? WHERE session_id = ? AND ended_at IS NULL",
            (float(self._clock()), active.session_id),
        )
        with self._lock:
            if self._active.get(active.stream_id) is active:
                self._active.pop(active.stream_id, None)
        _tighten_db_files(self.directory)

    def _active_by_id_locked(self, session_id: str) -> _Active | None:
        for active in self._active.values():
            if active.session_id == session_id:
                return active
        return None

    def _active_by_id(self, session_id: str) -> _Active | None:
        with self._lock:
            return self._active_by_id_locked(session_id)

    def stop_session(self, session_id: str) -> dict[str, Any]:
        with self._db_lock:
            self._db()
            active = self._active_by_id(session_id)
            if active is not None:
                self._end(active)
            elif not self._exists(session_id):
                raise SessionNotFound(session_id)
            return self.get_session(session_id, include_samples=False)

    def stop_all(self) -> None:
        with self._db_lock:
            with self._lock:
                actives = list(self._active.values())
            for active in actives:
                self._end(active)

    def active_session_ids(self) -> list[str]:
        with self._lock:
            return sorted(a.session_id for a in self._active.values())

    # ---------------------------------------------------------------- queries
    def _exists(self, session_id: str) -> bool:
        with self._db_lock:
            row = (
                self._db()
                .execute("SELECT 1 FROM sessions WHERE session_id = ?", (session_id,))
                .fetchone()
            )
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
        with self._db_lock:
            self._drain_pending()
            rows = (
                self._db()
                .execute(f"SELECT {self._SESSION_COLS} FROM sessions ORDER BY started_at DESC, session_id")
                .fetchall()
            )
            return [self._session_dict(r) for r in rows]

    def get_session(self, session_id: str, *, include_samples: bool = True) -> dict[str, Any]:
        with self._db_lock:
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
                # Include rollups queued for the writer but not yet committed (read-your-writes).
                with self._lock:
                    queued = [r for sid, r in self._pending if sid == session_id]
                seen = {s[0] for s in samples}
                merged = [tuple(s) for s in samples] + [tuple(r) for r in queued if r[0] not in seen]
                merged.sort(key=lambda s: s[0])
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
                    for s in merged
                ]
            return out

    # ---------------------------------------------------------------- deletion
    def _checkpoint(self) -> bool:
        """TRUNCATE-checkpoint the WAL. Returns True only when the WAL was fully truncated.

        The result tuple is ``(busy, log, checkpointed)``; ``busy == 1`` means another connection
        (e.g. a reader holding a snapshot) prevented completion.
        """
        conn = self._db()
        ok = False
        # Do not sit in the busy handler: a blocked TRUNCATE would hold _db_lock for seconds and
        # stall other session-log requests. Retry briefly instead, then report wal_truncated=false.
        conn.execute("PRAGMA busy_timeout = 0")
        try:
            ok = self._checkpoint_attempts(conn)
        finally:
            conn.execute(f"PRAGMA busy_timeout = {int(_BUSY_TIMEOUT_SEC * 1000)}")
        _tighten_db_files(self.directory)
        return ok

    def _checkpoint_attempts(self, conn: sqlite3.Connection) -> bool:
        ok = False
        for attempt in range(_CHECKPOINT_RETRIES):
            try:
                row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            except sqlite3.OperationalError:
                row = None  # locked: treat as busy
            if row is not None and int(row[0]) == 0:
                ok = True
                break
            if attempt + 1 < _CHECKPOINT_RETRIES:
                time.sleep(_CHECKPOINT_RETRY_DELAY_SEC)
        return ok

    def _after_delete_checkpoint(self) -> bool:
        truncated = self._checkpoint()
        self._checkpoint_pending = not truncated
        if not truncated:
            self._writer_wake.set()
        return truncated

    def _drop_pending_locked(self, session_id: str | None) -> None:
        if session_id is None:
            self._pending.clear()
        else:
            self._pending = deque(p for p in self._pending if p[0] != session_id)

    def delete_session(self, session_id: str) -> bool:
        return self.delete_session_with_status(session_id)[0]

    def delete_session_with_status(self, session_id: str) -> tuple[bool, bool]:
        """Delete one session. Returns ``(deleted, wal_truncated)``."""
        with self._db_lock:
            conn = self._db()
            # Delete in SQLite FIRST. If it fails (e.g. database is locked), in-memory state is
            # untouched, so the active session keeps recording and its queued rollups survive.
            cur = conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
            deleted = cur.rowcount > 0
            with self._lock:
                active = self._active_by_id_locked(session_id)
                if active is not None:
                    active.bucket = None
                    self._active.pop(active.stream_id, None)
                self._drop_pending_locked(session_id)
            truncated = self._after_delete_checkpoint()
            return deleted, truncated

    def purge_all_sessions(self) -> int:
        return self.purge_all_sessions_with_status()[0]

    def purge_all_sessions_with_status(self) -> tuple[int, bool]:
        """Delete every session. Returns ``(deleted_count, wal_truncated)``."""
        with self._db_lock:
            conn = self._db()
            # Delete in SQLite FIRST (single transaction); only clear memory after it commits.
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute("DELETE FROM sessions")
                count = max(0, cur.rowcount)
                conn.execute("DELETE FROM band_samples")  # belt and braces if FK were ever off
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            with self._lock:
                self._active.clear()
                self._drop_pending_locked(None)
            truncated = self._after_delete_checkpoint()
            return count, truncated

    def prune_expired(self, *, now: float | None = None) -> int:
        """Delete sessions that started more than ``retention_days`` ago (cascades samples)."""
        with self._db_lock:
            conn = self._db()
            t = float(self._clock()) if now is None else float(now)
            cutoff = t - self.retention_days * 86400.0
            expired = {
                r[0]
                for r in conn.execute("SELECT session_id FROM sessions WHERE started_at < ?", (cutoff,))
            }
            if not expired:
                return 0
            # Delete in SQLite FIRST. If it fails (e.g. database is locked), in-memory state is
            # untouched, so an expired session that is still recording keeps recording and its
            # queued rollups survive; the prune is retried on the next start or startup.
            cur = conn.execute("DELETE FROM sessions WHERE started_at < ?", (cutoff,))
            with self._lock:
                for active in list(self._active.values()):
                    if active.session_id in expired:
                        active.bucket = None
                        self._active.pop(active.stream_id, None)
                for sid in expired:
                    self._drop_pending_locked(sid)
            self._after_delete_checkpoint()
            return max(0, cur.rowcount)

    # ---------------------------------------------------------------- inspection (tests)
    def table_columns(self) -> dict[str, list[str]]:
        with self._db_lock:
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
