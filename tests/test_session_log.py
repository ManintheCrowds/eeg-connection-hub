# PURPOSE: PR A local session logger — storage privacy (0700/0600, symlinks), 1 Hz rollups, retention,
#          deletion, clean shutdown, and the loopback-only /sessions HTTP API with #4's front-door checks.
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import sqlite3
import stat
import sys
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from test_integration import _free_port

from eeg_connection_hub import cli
from eeg_connection_hub.config import HubConfig
from eeg_connection_hub.features import synth_features
from eeg_connection_hub.hub_server import EEGConnectionHub, SessionLogStartupError, is_loopback_peer
from eeg_connection_hub.session_log import (
    SessionConflict,
    SessionLogError,
    SessionLogger,
    SessionNotFound,
    default_log_dir,
    is_uuid4,
)

TOKEN = "session-log-test-token-0123456789abcdef"  # synthetic test value, not a real secret
posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")

SESSION_HEADERS = {
    "cache-control": "no-store",
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "x-frame-options": "DENY",
}


class FakeClock:
    def __init__(self, t: float = 1_800_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def _frame(t: float = 0.0, **overrides: Any) -> dict[str, Any]:
    frame = synth_features(t)
    frame.update(overrides)
    return frame


def _bands(delta: float, theta: float, alpha: float, beta: float) -> dict[str, float]:
    return {"delta": delta, "theta": theta, "alpha": alpha, "beta": beta}


# --------------------------------------------------------------------------- storage & privacy


def test_default_log_dir_is_outside_repo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    if sys.platform != "win32":
        assert default_log_dir() == tmp_path / "state" / "eeg-connection-hub" / "sessions"
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    if sys.platform != "win32":
        assert default_log_dir() == tmp_path / "home" / ".local" / "state" / "eeg-connection-hub" / "sessions"


def test_default_dir_used_when_log_dir_empty(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "state"))
    logger = SessionLogger("")
    logger.open()
    try:
        assert logger.db_path == default_log_dir() / "sessions.sqlite3"
        assert logger.db_path.exists()
    finally:
        logger.close()


@posix_only
def test_private_permissions_on_dir_db_and_sidecars(tmp_path: Path) -> None:
    old = os.umask(0o022)
    try:
        directory = tmp_path / "a" / "sessions"
        logger = SessionLogger(directory)
        logger.open()
        try:
            logger.start_session("s1")
            assert _mode(directory) == 0o700
            assert _mode(tmp_path / "a") == 0o700
            db = directory / "sessions.sqlite3"
            assert _mode(db) == 0o600
            sidecars = [directory / "sessions.sqlite3-wal", directory / "sessions.sqlite3-shm"]
            assert all(p.exists() for p in sidecars), "WAL mode should create -wal/-shm while open"
            for p in sidecars:
                assert _mode(p) == 0o600
        finally:
            logger.close()
        assert _mode(directory / "sessions.sqlite3") == 0o600
    finally:
        os.umask(old)


@posix_only
def test_existing_loose_directory_is_tightened(tmp_path: Path) -> None:
    directory = tmp_path / "sessions"
    directory.mkdir(mode=0o755)
    os.chmod(directory, 0o755)
    logger = SessionLogger(directory)
    logger.open()
    logger.close()
    assert _mode(directory) == 0o700


def test_symlinked_directory_rejected(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "sessions"
    try:
        link.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available")
    logger = SessionLogger(link)
    with pytest.raises(SessionLogError):
        logger.open()
    assert not (real / "sessions.sqlite3").exists()


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm"])
def test_symlinked_db_or_sidecar_rejected(tmp_path: Path, suffix: str) -> None:
    directory = tmp_path / "sessions"
    directory.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("do not touch")
    link = directory / ("sessions.sqlite3" + suffix)
    try:
        link.symlink_to(victim)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available")
    logger = SessionLogger(directory)
    with pytest.raises(SessionLogError):
        logger.open()
    assert victim.read_text() == "do not touch"
    assert link.is_symlink()


def test_dangling_symlink_db_rejected(tmp_path: Path) -> None:
    directory = tmp_path / "sessions"
    directory.mkdir()
    try:
        (directory / "sessions.sqlite3").symlink_to(tmp_path / "missing.sqlite3")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available")
    with pytest.raises(SessionLogError):
        SessionLogger(directory).open()
    assert not (tmp_path / "missing.sqlite3").exists()


def test_hard_linked_db_rejected(tmp_path: Path) -> None:
    directory = tmp_path / "sessions"
    directory.mkdir()
    other = tmp_path / "other.sqlite3"
    other.write_bytes(b"")
    try:
        os.link(other, directory / "sessions.sqlite3")
    except (OSError, NotImplementedError, AttributeError):
        pytest.skip("hard links not available")
    with pytest.raises(SessionLogError):
        SessionLogger(directory).open()


def test_log_dir_that_is_a_file_rejected(tmp_path: Path) -> None:
    target = tmp_path / "notadir"
    target.write_text("x")
    with pytest.raises((SessionLogError, OSError)):
        SessionLogger(target).open()


def test_wal_mode_and_schema_allowlist(tmp_path: Path) -> None:
    logger = SessionLogger(tmp_path / "sessions")
    logger.open()
    try:
        assert logger.table_columns() == {
            "sessions": ["session_id", "stream_id", "started_at", "ended_at", "sample_count"],
            "band_samples": [
                "id",
                "session_id",
                "ts",
                "delta",
                "theta",
                "alpha",
                "beta",
                "alpha_theta_ratio",
                "focus_ratio",
                "signal_quality",
                "stale",
            ],
        }
    finally:
        logger.close()
    conn = sqlite3.connect(tmp_path / "sessions" / "sessions.sqlite3")
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    finally:
        conn.close()


def test_retention_days_must_be_positive_int(tmp_path: Path) -> None:
    for bad in (0, -1, 1.5, True, "90"):
        with pytest.raises(ValueError):
            SessionLogger(tmp_path, retention_days=bad)  # type: ignore[arg-type]
    for bad in (0, -5):
        with pytest.raises(ValueError):
            HubConfig(session_retention_days=bad)
    assert HubConfig().session_retention_days == 90
    assert HubConfig().log_sessions is False


def test_cli_flags(tmp_path: Path) -> None:
    args = cli.build_parser().parse_args([])
    assert args.log_sessions is False and args.log_dir == "" and args.session_retention_days == 90
    args = cli.build_parser().parse_args(
        ["--log-sessions", "--log-dir", str(tmp_path), "--session-retention-days", "30"]
    )
    assert args.log_sessions is True and args.log_dir == str(tmp_path) and args.session_retention_days == 30
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["--session-retention-days", "abc"])
    assert cli.main(["--synth", "1", "--session-retention-days", "0"]) == 2
    assert cli.main(["--synth", "1", "--session-retention-days", "-3"]) == 2


def test_gitignore_covers_session_artifacts() -> None:
    root = Path(__file__).resolve().parents[1]
    lines = {line.strip() for line in (root / ".gitignore").read_text().splitlines()}
    assert {"sessions/", "*.jsonl", "*.sqlite*", "*.eeg*"} <= lines


# --------------------------------------------------------------------------- rollups


def test_uuid4_strict_validation() -> None:
    good = str(uuid.uuid4())
    assert is_uuid4(good) and is_uuid4(good.upper())
    for bad in (
        "",
        "..",
        "../" + good,
        good + "/",
        good.replace("-", ""),
        "{" + good + "}",
        "urn:uuid:" + good,
        good[:-1] + "g",
        good[:14] + "1" + good[15:],  # version 1
        good[:19] + "c" + good[20:],  # bad variant
        " " + good,
    ):
        assert not is_uuid4(bad), bad


def test_one_hz_rollup_from_ten_hz_frames(tmp_path: Path) -> None:
    clock = FakeClock()
    logger = SessionLogger(tmp_path / "sessions", clock=clock)
    logger.open()
    try:
        t0 = clock.t
        session = logger.start_session("muse-demo-headset-1")
        assert is_uuid4(session["session_id"])
        # 10 Hz frames for 3 seconds, alternating two band sets so the mean is checkable.
        for i in range(30):
            clock.t = t0 + i * 0.1
            if i % 2 == 0:
                bands = _bands(0.1, 0.2, 0.4, 0.3)
            else:
                bands = _bands(0.3, 0.4, 0.2, 0.1)
            logger.record_frame("muse-demo-headset-1", _frame(bands=bands), now=clock.t)
        clock.t = t0 + 3.0
        logger.stop_session(session["session_id"])
        got = logger.get_session(session["session_id"])
        samples = got["samples"]
        assert len(samples) == 3
        assert got["sample_count"] == 3
        assert got["ended_at"] is not None
        for s in samples:
            assert s["delta"] == pytest.approx(0.2)
            assert s["theta"] == pytest.approx(0.3)
            assert s["alpha"] == pytest.approx(0.3)
            assert s["beta"] == pytest.approx(0.2)
            assert s["alpha_theta_ratio"] == pytest.approx(1.0)
            assert s["focus_ratio"] == pytest.approx(0.2 / 0.3)
            assert s["signal_quality"] == pytest.approx(1.0)
            assert s["stale"] is False
        assert samples[0]["ts"].endswith("Z")
    finally:
        logger.close()


def test_ratios_null_when_denominator_zero_and_quality_fraction(tmp_path: Path) -> None:
    clock = FakeClock()
    logger = SessionLogger(tmp_path / "sessions", clock=clock)
    logger.open()
    try:
        t0 = clock.t
        session = logger.start_session("s")
        for i in range(4):
            clock.t = t0 + i * 0.1
            frame = _frame(bands=_bands(0.5, 0.0, 0.0, 0.5))
            if i >= 2:
                frame["quality"] = dict(frame["quality"], status="artifact")
                frame["artifact"] = True
            logger.record_frame("s", frame, stale=(i == 3), now=clock.t)
        clock.t = t0 + 1.0
        logger.stop_session(session["session_id"])
        (sample,) = logger.get_session(session["session_id"])["samples"]
        assert sample["alpha_theta_ratio"] is None
        assert sample["focus_ratio"] is None
        assert sample["signal_quality"] == pytest.approx(0.5)
        assert sample["stale"] is True
    finally:
        logger.close()


def test_frames_ignored_without_active_session(tmp_path: Path) -> None:
    logger = SessionLogger(tmp_path / "sessions")
    logger.open()
    try:
        logger.record_frame("s", _frame())
        assert logger.list_sessions() == []
        a = logger.start_session("s")
        with pytest.raises(SessionConflict):
            logger.start_session("s")
        logger.record_frame("other-stream", _frame())
        logger.stop_session(a["session_id"])
        logger.record_frame("s", _frame())
        assert logger.get_session(a["session_id"])["samples"] == []
        with pytest.raises(SessionNotFound):
            logger.stop_session(str(uuid.uuid4()))
    finally:
        logger.close()


def _raw_scan(directory: Path) -> bytes:
    blob = b""
    for p in directory.iterdir():
        if p.is_file():
            blob += p.read_bytes()
    return blob


def test_raw_eeg_never_persisted(tmp_path: Path) -> None:
    directory = tmp_path / "sessions"
    clock = FakeClock()
    logger = SessionLogger(directory, clock=clock)
    logger.open()
    try:
        t0 = clock.t
        session = logger.start_session("s")
        marker = 123.4567
        for i in range(20):
            clock.t = t0 + i * 0.1
            frame = _frame(raw_eeg=[[marker, marker, marker, marker]] * 8)
            frame["session_label"] = "participant-secret-label"
            logger.record_frame("s", frame, now=clock.t)
        logger.stop_session(session["session_id"])
        blob = _raw_scan(directory)
        assert b"123.4567" not in blob
        assert b"raw_eeg" not in blob
        assert b"participant-secret-label" not in blob
        assert "raw_eeg" not in json.dumps(logger.get_session(session["session_id"]))
    finally:
        logger.close()


# --------------------------------------------------------------------------- retention & deletion


def _seed(logger: SessionLogger, clock: FakeClock, stream: str, frames: int = 15) -> str:
    start = clock.t
    sid = logger.start_session(stream)["session_id"]
    for i in range(frames):
        clock.t = start + i * 0.1
        logger.record_frame(stream, _frame(), now=clock.t)
    clock.t = start + frames * 0.1
    logger.stop_session(sid)
    clock.t = start
    return sid


def _count_samples(directory: Path, sid: str) -> int:
    conn = sqlite3.connect(directory / "sessions.sqlite3")
    try:
        row = conn.execute("SELECT COUNT(*) FROM band_samples WHERE session_id = ?", (sid,)).fetchone()
        return int(row[0])
    finally:
        conn.close()


def test_auto_prune_removes_old_sessions_and_cascades(tmp_path: Path) -> None:
    directory = tmp_path / "sessions"
    clock = FakeClock()
    logger = SessionLogger(directory, clock=clock)
    logger.open()
    old = _seed(logger, clock, "s")
    clock.t += 80 * 86400
    recent = _seed(logger, clock, "s")
    logger.close()
    assert _count_samples(directory, old) > 0

    clock.t += 11 * 86400  # old is now 91 days old, recent is 11 days old
    logger = SessionLogger(directory, clock=clock)
    logger.open()  # prune on startup
    try:
        ids = [s["session_id"] for s in logger.list_sessions()]
        assert ids == [recent]
        assert _count_samples(directory, old) == 0
        assert _count_samples(directory, recent) > 0
    finally:
        logger.close()


def test_prune_on_new_session_and_custom_retention(tmp_path: Path) -> None:
    clock = FakeClock()
    logger = SessionLogger(tmp_path / "sessions", retention_days=2, clock=clock)
    logger.open()
    try:
        first = _seed(logger, clock, "a")
        clock.t += 3 * 86400
        second = logger.start_session("b")["session_id"]
        ids = [s["session_id"] for s in logger.list_sessions()]
        assert first not in ids and second in ids
    finally:
        logger.close()


def test_delete_one_and_purge_all_truncate_wal(tmp_path: Path) -> None:
    directory = tmp_path / "sessions"
    clock = FakeClock()
    logger = SessionLogger(directory, clock=clock)
    logger.open()
    try:
        a = _seed(logger, clock, "a")
        b = _seed(logger, clock, "b")
        c = _seed(logger, clock, "c")
        assert logger.delete_session(a) is True
        assert logger.delete_session(a) is False
        assert _count_samples(directory, a) == 0
        wal = directory / "sessions.sqlite3-wal"
        assert (not wal.exists()) or wal.stat().st_size == 0
        assert a.encode() not in _raw_scan(directory)
        assert sorted(s["session_id"] for s in logger.list_sessions()) == sorted([b, c])
        assert logger.purge_all_sessions() == 2
        assert logger.list_sessions() == []
        assert (not wal.exists()) or wal.stat().st_size == 0
        for sid in (b, c):
            assert sid.encode() not in _raw_scan(directory)
            assert _count_samples(directory, sid) == 0
    finally:
        logger.close()


def test_delete_active_session_stops_recording(tmp_path: Path) -> None:
    logger = SessionLogger(tmp_path / "sessions")
    logger.open()
    try:
        sid = logger.start_session("s")["session_id"]
        assert logger.delete_session(sid) is True
        logger.record_frame("s", _frame())
        assert logger.active_session_ids() == []
        assert logger.list_sessions() == []
    finally:
        logger.close()


def test_close_flushes_active_session(tmp_path: Path) -> None:
    directory = tmp_path / "sessions"
    clock = FakeClock()
    logger = SessionLogger(directory, clock=clock)
    logger.open()
    t0 = clock.t
    sid = logger.start_session("s")["session_id"]
    for i in range(5):  # half a second: bucket not yet rolled over
        clock.t = t0 + i * 0.1
        logger.record_frame("s", _frame(), now=clock.t)
    clock.t = t0 + 0.5
    logger.close()
    logger = SessionLogger(directory, clock=clock)
    logger.open()
    try:
        got = logger.get_session(sid)
        assert got["ended_at"] is not None
        assert len(got["samples"]) == 1  # partial bucket flushed
        assert got["recording"] is False
    finally:
        logger.close()


def test_crash_leftover_open_session_closed_on_reopen(tmp_path: Path) -> None:
    directory = tmp_path / "sessions"
    logger = SessionLogger(directory)
    logger.open()
    sid = logger.start_session("s")["session_id"]
    assert logger._conn is not None
    logger._conn.close()  # simulate a crash without clean close
    logger._conn = None
    logger = SessionLogger(directory)
    logger.open()
    try:
        assert logger.get_session(sid)["ended_at"] is not None
    finally:
        logger.close()


# --------------------------------------------------------------------------- HTTP API


@asynccontextmanager
async def running(config: HubConfig) -> AsyncIterator[EEGConnectionHub]:
    hub = EEGConnectionHub(config)
    task = asyncio.create_task(hub.run())
    for _ in range(100):
        if hub.workers:
            break
        await asyncio.sleep(0.05)
    try:
        yield hub
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, SessionLogStartupError):
            await task


def _cfg(tmp_path: Path, **kw: Any) -> HubConfig:
    base: dict[str, Any] = dict(
        host="127.0.0.1",
        ws_port=_free_port(),
        http_port=_free_port(),
        synth_streams=1,
        log_sessions=True,
        log_dir=str(tmp_path / "sessions"),
    )
    base.update(kw)
    return HubConfig(**base)


async def _http(
    port: int,
    method: str,
    path: str,
    *,
    host: str | None = "localhost",
    origin: str | None = None,
    token: str | None = None,
    body: str | None = None,
    content_type: str | None = "application/json",
    connect_host: str = "127.0.0.1",
    extra: str = "",
) -> tuple[int, dict[str, str], Any]:
    reader, writer = await asyncio.open_connection(connect_host, port)
    req = f"{method} {path} HTTP/1.1\r\n"
    if host is not None:
        req += f"Host: {host}\r\n"
    if origin is not None:
        req += f"Origin: {origin}\r\n"
    if token is not None:
        req += f"Authorization: Bearer {token}\r\n"
    if body is not None:
        if content_type is not None:
            req += f"Content-Type: {content_type}\r\n"
        req += f"Content-Length: {len(body.encode())}\r\n"
    req += extra + "\r\n" + (body or "")
    writer.write(req.encode("latin-1"))
    await writer.drain()
    data = await asyncio.wait_for(reader.read(1 << 20), timeout=5.0)
    writer.close()
    head, _, payload = data.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ")[1])
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return status, headers, json.loads(payload) if payload else None


def _assert_secure(headers: dict[str, str]) -> None:
    for name, value in SESSION_HEADERS.items():
        assert headers.get(name) == value, (name, headers)


async def _start(port: int, body: str = "{}", **kw: Any) -> str:
    status, headers, payload = await _http(port, "POST", "/sessions/start", body=body, **kw)
    assert status == 201, (status, payload)
    _assert_secure(headers)
    return str(payload["session_id"])


@pytest.mark.asyncio
async def test_http_session_lifecycle(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    async with running(cfg) as hub:
        port = cfg.http_port
        status, headers, payload = await _http(port, "GET", "/sessions")
        assert status == 200 and payload == {"sessions": []}
        _assert_secure(headers)

        sid = await _start(port)
        assert is_uuid4(sid)
        await asyncio.sleep(2.3)

        status, headers, payload = await _http(port, "GET", f"/sessions/{sid}")
        assert status == 200
        _assert_secure(headers)
        assert payload["recording"] is True
        assert payload["stream_id"] == "muse-demo-headset-1"
        assert len(payload["samples"]) >= 1
        ts = [s["ts"] for s in payload["samples"]]
        assert ts == sorted(ts)
        for s in payload["samples"]:
            assert set(s) == {
                "ts",
                "delta",
                "theta",
                "alpha",
                "beta",
                "alpha_theta_ratio",
                "focus_ratio",
                "signal_quality",
                "stale",
            }
        # ~1 row per second, not 10 Hz.
        assert len(payload["samples"]) <= 4

        status, _, payload = await _http(port, "GET", "/sessions")
        assert [s["session_id"] for s in payload["sessions"]] == [sid]

        status, headers, payload = await _http(port, "POST", f"/sessions/{sid}/stop", body="")
        assert status == 200 and payload["recording"] is False and payload["ended_at"] is not None
        _assert_secure(headers)
        count = payload["sample_count"]
        assert count >= 2
        await asyncio.sleep(1.2)
        status, _, payload = await _http(port, "GET", f"/sessions/{sid}")
        assert payload["sample_count"] == count  # stopped sessions record nothing

        status, headers, payload = await _http(port, "DELETE", f"/sessions/{sid}")
        assert status == 200 and payload == {"deleted": sid}
        _assert_secure(headers)
        status, _, _ = await _http(port, "GET", f"/sessions/{sid}")
        assert status == 404
        status, _, _ = await _http(port, "DELETE", f"/sessions/{sid}")
        assert status == 404

        await _start(port)
        await _http(port, "POST", "/sessions/start", body="{}")  # 409 below; ignore
        status, headers, payload = await _http(port, "DELETE", "/sessions")
        assert status == 200 and payload["deleted"] >= 1
        _assert_secure(headers)
        status, _, payload = await _http(port, "GET", "/sessions")
        assert payload == {"sessions": []}
        assert hub.session_logger is not None and hub.session_logger.active_session_ids() == []


@pytest.mark.asyncio
async def test_http_start_validation(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, synth_streams=2)
    async with running(cfg):
        port = cfg.http_port
        status, _, _ = await _http(port, "POST", "/sessions/start", body="{}")
        assert status == 400  # two streams: stream_id required
        status, _, payload = await _http(
            port, "POST", "/sessions/start", body=json.dumps({"stream_id": "muse-demo-headset-2"})
        )
        assert status == 201 and payload["stream_id"] == "muse-demo-headset-2"
        status, _, _ = await _http(
            port, "POST", "/sessions/start", body=json.dumps({"stream_id": "muse-demo-headset-2"})
        )
        assert status == 409
        status, _, _ = await _http(port, "POST", "/sessions/start", body=json.dumps({"stream_id": "nope"}))
        assert status == 404
        status, _, _ = await _http(port, "POST", "/sessions/start", body="{bad json")
        assert status == 400
        status, _, _ = await _http(port, "POST", "/sessions/start", body=json.dumps({"note": "mood"}))
        assert status == 400
        status, _, _ = await _http(port, "POST", "/sessions/start", body="{}", content_type="text/plain")
        assert status == 415
        status, _, _ = await _http(port, "POST", "/sessions/start", body="{}", content_type=None)
        assert status == 415
        status, _, _ = await _http(port, "POST", "/sessions/start", body="x" * 5000)
        assert status == 413


@pytest.mark.asyncio
async def test_http_disabled_logging_returns_503(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, log_sessions=False)
    async with running(cfg):
        for method, path in (
            ("GET", "/sessions"),
            ("POST", "/sessions/start"),
            ("DELETE", "/sessions"),
            ("GET", f"/sessions/{uuid.uuid4()}"),
        ):
            body = "{}" if method == "POST" else None
            status, headers, payload = await _http(cfg.http_port, method, path, body=body)
            assert status == 503, (method, path, status)
            assert payload["error"] == "session logging disabled"
            _assert_secure(headers)
    assert not (tmp_path / "sessions").exists()


@pytest.mark.asyncio
async def test_http_front_door_checks_on_sessions(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    async with running(cfg):
        port = cfg.http_port
        for method, path in (("GET", "/sessions"), ("DELETE", "/sessions"), ("POST", "/sessions/start")):
            body = "{}" if method == "POST" else None
            status, headers, _ = await _http(port, method, path, host="evil.example", body=body)
            assert status == 403
            _assert_secure(headers)
            status, _, _ = await _http(port, method, path, host=None, body=body)
            assert status == 403
            status, _, _ = await _http(port, method, path, origin="https://evil.example", body=body)
            assert status == 403
            status, _, _ = await _http(port, method, path, origin="null", body=body)
            assert status == 403
            status, _, _ = await _http(
                port, method, path, body=body, extra="Host: localhost\r\n"
            )
            assert status == 400  # duplicate Host
        status, _, _ = await _http(port, "GET", "/sessions", origin="http://localhost:3000")
        assert status == 200


@pytest.mark.asyncio
async def test_http_bearer_required_in_lan_mode(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, host="0.0.0.0", allow_lan=True, access_token=TOKEN)
    async with running(cfg):
        port = cfg.http_port
        status, headers, _ = await _http(port, "GET", "/sessions")
        assert status == 401
        _assert_secure(headers)
        status, _, _ = await _http(port, "GET", "/sessions", token="wrong-token")
        assert status == 401
        status, _, payload = await _http(port, "GET", "/sessions", token=TOKEN)
        assert status == 200 and payload == {"sessions": []}
        sid = await _start(port, token=TOKEN)
        status, _, _ = await _http(port, "DELETE", f"/sessions/{sid}")
        assert status == 401
        status, _, _ = await _http(port, "GET", f"/sessions?token={TOKEN}")
        assert status == 200  # deprecated query token still accepted, as on /health


@pytest.mark.asyncio
async def test_http_non_loopback_peer_rejected_even_with_allow_lan(tmp_path: Path) -> None:
    lan_ip = _lan_ip()
    if lan_ip is None:
        pytest.skip("no non-loopback local address to connect from")
    cfg = _cfg(tmp_path, host="0.0.0.0", allow_lan=True, access_token=TOKEN)
    async with running(cfg):
        port = cfg.http_port
        sid = await _start(port, token=TOKEN)
        # Live endpoints stay reachable from the LAN with a token...
        status, _, _ = await _http(port, "GET", "/health", host=lan_ip, token=TOKEN, connect_host=lan_ip)
        assert status == 200
        # ...but history never leaves the machine, even with a valid token and allowed Host.
        for method, path in (
            ("GET", "/sessions"),
            ("DELETE", "/sessions"),
            ("POST", "/sessions/start"),
            ("GET", f"/sessions/{sid}"),
            ("DELETE", f"/sessions/{sid}"),
            ("POST", f"/sessions/{sid}/stop"),
        ):
            status, headers, payload = await _http(
                port,
                method,
                path,
                host=lan_ip,
                token=TOKEN,
                connect_host=lan_ip,
                body="{}" if method == "POST" else None,
            )
            assert status == 403, (method, path, status)
            assert "loopback" in payload["error"]
            _assert_secure(headers)
        status, _, payload = await _http(port, "GET", "/sessions", token=TOKEN)
        assert status == 200 and [s["session_id"] for s in payload["sessions"]] == [sid]


def _lan_ip() -> str | None:
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = str(info[4][0])
            if not ip.startswith("127."):
                return ip
    except socket.gaierror:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # TEST-NET-1; no packet is sent for UDP connect
            ip = s.getsockname()[0]
            return None if ip.startswith("127.") else str(ip)
    except OSError:
        return None


def test_loopback_peer_helper() -> None:
    assert is_loopback_peer(("127.0.0.1", 1))
    assert is_loopback_peer(("127.8.9.10", 1))
    assert is_loopback_peer(("::1", 1, 0, 0))
    assert is_loopback_peer(("::ffff:127.0.0.1", 1, 0, 0))
    assert not is_loopback_peer(("192.0.2.10", 1))
    assert not is_loopback_peer(("::ffff:192.0.2.10", 1, 0, 0))
    assert not is_loopback_peer(("fe80::1%eth0", 1, 0, 0))
    assert not is_loopback_peer(None)
    assert not is_loopback_peer(())
    assert not is_loopback_peer(("not-an-ip", 1))


@pytest.mark.asyncio
async def test_http_strict_uuid_and_path_traversal(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    async with running(cfg):
        port = cfg.http_port
        good = str(uuid.uuid4())
        bad_paths = [
            "/sessions/..",
            "/sessions/../health",
            "/sessions/%2e%2e",
            "/sessions/%2e%2e/health",
            "/sessions/..%2fhealth",
            "/sessions/%2e%2e%2f%2e%2e%2fetc%2fpasswd",
            "/sessions/not-a-uuid",
            "/sessions/" + good.replace("-", ""),
            "/sessions/" + good[:14] + "1" + good[15:],
            "/sessions/" + good + "/stop/extra",
        ]
        for path in bad_paths:
            for method in ("GET", "DELETE"):
                status, headers, _ = await _http(port, method, path)
                assert status in (400, 404), (method, path, status)
                assert status != 200
                _assert_secure(headers)
        for path in ("/sessions/..", "/sessions/%2e%2e", "/sessions/not-a-uuid", "/sessions/../health"):
            status, _, payload = await _http(port, "GET", path)
            assert status == 400 and payload["error"] == "invalid session id", path
        status, _, _ = await _http(port, "GET", f"/sessions/{good}")
        assert status == 404  # valid UUID, unknown session
        status, _, _ = await _http(port, "GET", "/health")
        assert status == 200  # traversal attempts did not reach or break other routes


@pytest.mark.asyncio
async def test_http_no_mutations_on_get(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    async with running(cfg) as hub:
        port = cfg.http_port
        sid = await _start(port)
        status, headers, _ = await _http(port, "GET", "/sessions/start")
        assert status == 405 and headers.get("allow") == "POST"
        status, _, _ = await _http(port, "GET", f"/sessions/{sid}/stop")
        assert status == 405
        status, _, _ = await _http(port, "PUT", f"/sessions/{sid}")
        assert status == 405
        status, _, _ = await _http(port, "POST", "/sessions", body="{}")
        assert status == 405
        status, _, _ = await _http(port, "POST", f"/sessions/{sid}", body="{}")
        assert status == 405
        for _ in range(3):
            assert (await _http(port, "GET", "/sessions"))[0] == 200
            assert (await _http(port, "GET", f"/sessions/{sid}"))[0] == 200
        assert hub.session_logger is not None
        sessions = hub.session_logger.list_sessions()
        assert [s["session_id"] for s in sessions] == [sid]
        assert sessions[0]["recording"] is True


@pytest.mark.asyncio
async def test_server_shutdown_flushes_active_session(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    async with running(cfg):
        sid = await _start(cfg.http_port)
        await asyncio.sleep(1.5)
    conn = sqlite3.connect(tmp_path / "sessions" / "sessions.sqlite3")
    try:
        ended_at, count = conn.execute(
            "SELECT ended_at, sample_count FROM sessions WHERE session_id = ?", (sid,)
        ).fetchone()
    finally:
        conn.close()
    assert ended_at is not None
    assert count >= 1


@pytest.mark.asyncio
async def test_raw_eeg_enabled_still_not_persisted(tmp_path: Path) -> None:
    directory = tmp_path / "sessions"
    cfg = _cfg(tmp_path, enable_raw_eeg=True)
    async with running(cfg) as hub:
        worker = hub.workers["muse-demo-headset-1"]
        sid = await _start(cfg.http_port)
        # Feed frames that carry a raw window straight into the recorder path.
        assert hub.session_logger is not None
        for i in range(15):
            frame = _frame(i * 0.1, raw_eeg=[[98.7654, 98.7654, 98.7654, 98.7654]])
            hub.session_logger.record_frame(worker.stream_id, frame, now=time.time())
            await asyncio.sleep(0.05)
        status, _, payload = await _http(cfg.http_port, "GET", f"/sessions/{sid}")
        assert status == 200
        assert "98.7654" not in json.dumps(payload)
    blob = b"".join(p.read_bytes() for p in directory.iterdir() if p.is_file())
    assert b"raw_eeg" not in blob and b"98.7654" not in blob


@pytest.mark.asyncio
async def test_unsafe_log_dir_fails_startup(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "sessions"
    try:
        link.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available")
    cfg = _cfg(tmp_path)
    hub = EEGConnectionHub(cfg)
    with pytest.raises(SessionLogStartupError):
        await asyncio.wait_for(hub.run(), timeout=5)
    assert not (real / "sessions.sqlite3").exists()


@pytest.mark.asyncio
async def test_session_metrics_and_tokens_not_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    caplog.set_level(logging.DEBUG)
    cfg = _cfg(tmp_path, host="0.0.0.0", allow_lan=True, access_token=TOKEN)
    async with running(cfg):
        sid = await _start(cfg.http_port, token=TOKEN)
        await asyncio.sleep(1.2)
        await _http(cfg.http_port, "GET", f"/sessions/{sid}", token=TOKEN)
    text = caplog.text
    assert TOKEN not in text
    assert sid not in text
    assert "alpha_theta_ratio" not in text
