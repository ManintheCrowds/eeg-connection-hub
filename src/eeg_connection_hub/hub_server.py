# PURPOSE: Multi-stream Muse feature hub — HTTP catalog/health + WebSocket fan-out.
# DEPENDENCIES: asyncio, json, websockets, config, features, registry, schemas
"""Core hub server implementation."""

from __future__ import annotations

import asyncio
import functools
import importlib
import ipaddress
import json
import logging
import math
import re
import secrets
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse, urlsplit

import numpy as np

from eeg_connection_hub.auth import secrets_compare, token_required, validate_token
from eeg_connection_hub.config import HubConfig
from eeg_connection_hub.features import features_from_buffer, synth_features, warming_features
from eeg_connection_hub.lsl_discovery import (
    DiscoveredStream,
    discover_muse_aux_streams,
    discover_muse_eeg_streams,
)
from eeg_connection_hub.mcp_state_outlet import (
    DEFAULT_MCP_MAX_CONCURRENT_CONNECTIONS,
    DEFAULT_MCP_REQUEST_TIMEOUT_S,
    DerivedStateStore,
    LoopbackMCPHTTPServer,
    PassiveBCIMCPServer,
)
from eeg_connection_hub.mindfulness_dsp import (
    ArtifactFlags,
    BaselineCalibrator,
    analyze_eeg_window,
    synth_mindfulness_state,
    warming_mindfulness_state,
)
from eeg_connection_hub.schemas import build_envelope, validate_envelope
from eeg_connection_hub.security import (
    extract_token,
    front_door_decision,
    header_values,
    is_loopback_origin,
    normalize_origin,
)
from eeg_connection_hub.session_log import (
    SessionConflict,
    SessionLogError,
    SessionLogger,
    SessionNotFound,
    is_uuid4,
)
from eeg_connection_hub.stream_mapping import (
    LiveStreamConfig,
    build_channel_mapping,
    lsl_chunk_has_backward_jitter,
    lsl_chunk_uses_wall_clock,
    next_resolve_delay,
    validate_lsl_chunk_timestamps,
)
from eeg_connection_hub.stream_registry import StreamRegistry
from eeg_connection_hub.synthetic import SyntheticInlet, make_synthetic_discovery
from eeg_connection_hub.ui_assets import BROWSER_SECURITY_HEADERS, STATIC_ROUTES, read_asset

logger = logging.getLogger(__name__)
# Rate limit for debug logs about tolerated backward LSL timestamp jitter.
TIMESTAMP_JITTER_LOG_INTERVAL_SEC: float = 30.0

MAX_HTTP_HEADER_BYTES = 16 * 1024
MAX_SESSION_BODY_BYTES = 4096
_CONTENT_LENGTH_RE = re.compile(r"[0-9]+", re.ASCII)
SESSION_SECURITY_HEADERS = BROWSER_SECURITY_HEADERS
UI_COOKIE_NAME = "eeg_hub_ui"
MAX_AUTH_BODY_BYTES = 1024
MAX_UI_SESSIONS = 32  # issued UI cookie session ids kept in memory
# RFC 6265 cookie-octets except "%" (we percent-encode, so "%" never appears raw).
_COOKIE_SAFE = "!#$&'()*+-./0123456789:<=>?@ABCDEFGHIJKLMNOPQRSTUVWXYZ[]^_`abcdefghijklmnopqrstuvwxyz{|}~"


def is_loopback_peer(peer: object) -> bool:
    """True only when the TCP peer address is a loopback IP (IPv4-mapped IPv6 included)."""
    if not isinstance(peer, tuple) or not peer:
        return False
    host = str(peer[0]).split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    return addr.is_loopback


def cookie_origin_ok(origin_values: list[str], fetch_site_values: list[str], http_port: int) -> bool:
    """Origin rule for requests that authenticate with the UI cookie.

    Cookies ignore ports, so a page served from another loopback port is same-site and the
    browser attaches the cookie. Such a request is accepted only when its Origin is a loopback
    http origin on the hub's own HTTP port (the UI's origin). With no Origin (same-origin GET
    from the UI, or a non-browser client), a browser ``Sec-Fetch-Site`` other than
    ``same-origin``/``none`` is refused. Header/query-token clients are not subject to this.
    """
    if len(origin_values) > 1 or len(fetch_site_values) > 1:
        return False
    if origin_values:
        origin = normalize_origin(origin_values[0])
        if not is_loopback_origin(origin):
            return False
        parts = urlsplit(origin)
        if parts.scheme != "http":
            return False
        port = parts.port if parts.port is not None else 80
        return port == int(http_port)
    if fetch_site_values:
        return fetch_site_values[0].strip().lower() in ("same-origin", "none")
    return True


def cookie_value(cookie_headers: list[str], name: str) -> str | None:
    """Return the single value of cookie ``name``, or None if absent, empty or repeated."""
    found: list[str] = []
    for header in cookie_headers:
        for part in header.split(";"):
            key, sep, value = part.strip().partition("=")
            if sep and key.strip() == name:
                raw = value.strip().strip('"')
                try:
                    found.append(unquote(raw, errors="strict"))
                except UnicodeDecodeError:
                    found.append("")
    if len(found) != 1 or not found[0]:
        return None
    return found[0]


def _is_sessions_path(path: str) -> bool:
    return path == "/sessions" or path.startswith("/sessions/")


def _is_calibration_path(path: str) -> bool:
    return path == "/calibration" or path.startswith("/calibration/")


def _is_mcp_gate_path(path: str) -> bool:
    return path.rstrip("/") == "/mcp/gate"


def _json_content_type(collected: dict[str, list[str]]) -> bool:
    """True only for exactly one Content-Type header whose media type is application/json."""
    ctypes = collected.get("content-type", [])
    if len(ctypes) != 1:
        return False
    return ctypes[0].split(";", 1)[0].strip().lower() == "application/json"


def _artifact_reason(flags: ArtifactFlags) -> str:
    reasons = [
        name
        for name, active in (
            ("flatline", flags.flatline),
            ("clipping", flags.clipping),
            ("blink", flags.blink),
            ("jaw_clench", flags.jaw_clench),
            ("motion", flags.motion),
        )
        if active
    ]
    return f"artifact gate: {', '.join(reasons)}" if reasons else "artifact or flatline threshold exceeded"


def _ws_path_and_query(websocket: Any) -> tuple[str, dict[str, list[str]]]:
    raw_path = ""
    if hasattr(websocket, "request") and hasattr(websocket.request, "path"):
        raw_path = websocket.request.path
    elif hasattr(websocket, "path"):
        raw_path = websocket.path
    parsed = urlparse(raw_path)
    return parsed.path, parse_qs(parsed.query)


def _ws_header_getter(websocket: Any) -> Callable[[str], str | None]:
    """Header lookup across websockets' new asyncio API and the legacy API (websockets 12)."""
    headers: Any = None
    request = getattr(websocket, "request", None)
    if request is not None and hasattr(request, "headers"):
        headers = request.headers
    elif hasattr(websocket, "request_headers"):
        headers = websocket.request_headers
    if headers is None:
        return lambda _name: None
    return lambda name: headers.get(name)


def _ws_header_values(websocket: Any, name: str) -> list[str]:
    """All values of a WebSocket handshake header (duplicates kept, never raises)."""
    request = getattr(websocket, "request", None)
    if request is not None and hasattr(request, "headers"):
        return header_values(request.headers, name)
    return header_values(getattr(websocket, "request_headers", None), name)


@dataclass(eq=False)
class Subscriber:
    """One WebSocket client with optional stream filter."""

    websocket: Any
    stream_filter: set[str] | None = None  # None = all streams


@dataclass
class StreamWorker:
    """Per-stream ingestion and latest envelope."""

    stream_id: str
    lsl_name: str
    inlet: Any | None = None
    config: LiveStreamConfig | None = None
    stream_info: Any | None = None  # last resolved LSL StreamInfo (for reopen)
    buf: deque[np.ndarray] = field(default_factory=deque)
    latest: dict[str, Any] = field(default_factory=dict)
    last_sample_at: float = 0.0
    resolve_attempt: int = 0
    next_resolve_at: float = 0.0
    calibrator: BaselineCalibrator = field(default_factory=BaselineCalibrator)
    acc_inlet: Any | None = None
    acc_stream_info: Any | None = None
    acc_buf: deque[np.ndarray] = field(default_factory=deque)
    gyro_inlet: Any | None = None
    gyro_stream_info: Any | None = None
    gyro_buf: deque[np.ndarray] = field(default_factory=deque)
    # Tolerated BLE packet-boundary backward timestamp steps (counted, never an error).
    timestamp_jitter_events: int = 0
    timestamp_jitter_logged_at: float | None = None
    # Unix-epoch timestamp fallback is logged once per stream.
    unix_epoch_fallback_logged: bool = False


class SessionLogStartupError(RuntimeError):
    """The session log could not be opened safely; the hub refuses to start."""


class EEGConnectionHub:
    """LAN-first broker for multiple Muse LSL streams and WS subscribers."""

    def __init__(
        self,
        config: HubConfig,
        *,
        resolve_streams: Callable[[], list[object]] | None = None,
        local_clock: Callable[[], float] | None = None,
    ) -> None:
        self.config = config
        self.registry = StreamRegistry(label_prefix=config.session_label_prefix)
        self.subscribers: list[Subscriber] = []
        self.workers: dict[str, StreamWorker] = {}
        self._started_at = time.time()
        self._query_token_warned = False
        # Random UI session ids issued by POST /auth (insertion-ordered, oldest evicted first).
        # In memory only: a hub restart revokes every UI cookie.
        self._ui_sessions: dict[str, None] = {}
        self._resolve_streams = resolve_streams
        self._clock_injected = local_clock is not None
        self._local_clock = local_clock or time.time
        self._t0 = time.time()
        self._next_resolve_at = 0.0  # resolve immediately on first live tick
        self._resolve_task: asyncio.Task[None] | None = None
        self.session_logger: SessionLogger | None = None
        self._recorded_frames: dict[str, dict[str, Any]] = {}
        self.derived_state_store = DerivedStateStore()
        # Set while the loopback MCP HTTP outlet is serving; used for read-only UI status.
        self._mcp_http: LoopbackMCPHTTPServer | None = None
        if config.log_sessions:
            self.session_logger = SessionLogger(
                config.log_dir or None,
                retention_days=config.session_retention_days,
            )

    def health_payload(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "uptime_sec": round(time.time() - self._started_at, 2),
            "streams_active": len(self.workers),
            "subscribers": len(self.subscribers),
            "bind": self.config.host,
            "allow_lan": self.config.allow_lan,
            "raw_eeg_enabled": self.config.enable_raw_eeg,
            "auth_required": token_required(self.config),
            "mcp": self.mcp_status(),
        }

    def catalog_payload(self) -> dict[str, Any]:
        return {"streams": self.registry.catalog()}

    def mcp_status(self) -> dict[str, Any]:
        """Read-only status of the passive-BCI agent (MCP) outlet for the local UI."""
        enabled = self.config.mcp_port > 0
        gate = self.derived_state_store.gate_status()
        active = 0
        server = self._mcp_http
        if enabled and server is not None:
            try:
                active = int(server.active_connections)
            except (AttributeError, RuntimeError):
                active = 0
        return {
            "enabled": enabled,
            "bind": "127.0.0.1" if enabled else None,
            "port": self.config.mcp_port if enabled else None,
            "read_only": True,
            "active_connections": active,
            "last_read_at": gate["last_read_at"],
            "read_count": gate["read_count"],
            "paused": gate["paused"],
            "gated": gate["gated"],
            "paused_since": gate["paused_since"],
        }

    def _attach_raw_if_enabled(self, features: dict[str, Any], buf: np.ndarray | None) -> dict[str, Any]:
        if not self.config.enable_raw_eeg or buf is None or buf.size == 0:
            return features
        # Loopback-only raw export; never log samples.
        clipped = np.clip(buf[-min(8, buf.shape[0]) :, :], -250.0, 250.0)
        out = dict(features)
        out["raw_eeg"] = clipped.round(4).tolist()
        return out

    def _wrap(
        self,
        stream_id: str,
        features: dict[str, Any],
        *,
        mindfulness: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        state = self.registry.get(stream_id)
        if state is None:
            raise KeyError(stream_id)
        envelope = build_envelope(
            stream_id=stream_id,
            session_id=state.session_id,
            session_label=state.session_label,
            features=features,
            mindfulness=mindfulness,
        )
        validate_envelope(envelope, allow_raw=self.config.enable_raw_eeg)
        derived_features = (
            {k: v for k, v in features.items() if k != "raw_eeg"}
            if "raw_eeg" in features
            else features
        )
        derived_envelope = (
            {**envelope, "features": derived_features}
            if derived_features is not features
            else envelope
        )
        self.derived_state_store.update_from_envelope(derived_envelope)
        return envelope

    async def _ensure_workers_from_discovery(self, discovered: list[DiscoveredStream]) -> None:
        active_ids = {d.stream_id for d in discovered}
        for item in discovered:
            self.registry.register(item.stream_id, item.lsl_name)
            if item.stream_id not in self.workers:
                self.workers[item.stream_id] = StreamWorker(
                    stream_id=item.stream_id,
                    lsl_name=item.lsl_name,
                    stream_info=item.stream_info,
                    latest=self._wrap(
                        item.stream_id,
                        warming_features(message="collecting live samples"),
                    ),
                )
            else:
                self.workers[item.stream_id].stream_info = item.stream_info
        for sid in list(self.workers):
            if sid not in active_ids and self.config.synth_streams <= 0:
                self.registry.mark_stale(sid, "LSL stream removed from network")
                self.workers[sid].latest = self._wrap(
                    sid,
                    warming_features(status="error", message="stream offline"),
                )

    async def _init_synthetic_workers(self) -> None:
        infos = make_synthetic_discovery(self.config.synth_streams)
        discovered = [
            DiscoveredStream(
                stream_id=f"muse-demo-headset-{i + 1}",
                lsl_name=info.name,
                lsl_type="EEG",
                source_id=info.source_id,
                stream_info=info,
            )
            for i, info in enumerate(infos)
        ]
        await self._ensure_workers_from_discovery(discovered)
        for i, item in enumerate(discovered):
            worker = self.workers[item.stream_id]
            worker.inlet = SyntheticInlet(item.stream_info, stream_index=i)
            worker.config = build_channel_mapping(item.stream_info)
            worker.last_sample_at = time.monotonic()

    def _open_live_inlet_sync(self, stream_info: object, pylsl: Any) -> tuple[Any, LiveStreamConfig]:
        """Blocking: open inlet and build mapping from inlet.info() (full XML)."""
        inlet = pylsl.StreamInlet(stream_info)
        try:
            # Resolved StreamInfo often lacks XML channel labels; inlet.info() is complete.
            full_info = inlet.info(timeout=2.0)
            cfg = build_channel_mapping(full_info)
        except Exception:
            try:
                inlet.close_stream()
            except (AttributeError, RuntimeError):
                pass
            raise
        return inlet, cfg

    async def _open_live_inlet(self, worker: StreamWorker, pylsl: Any, now: float) -> None:
        """Open StreamInlet then map channels from the resolved inlet.info()."""
        if worker.stream_info is None:
            return
        try:
            inlet, cfg = await asyncio.to_thread(
                self._open_live_inlet_sync, worker.stream_info, pylsl
            )
            worker.inlet = inlet
            worker.config = cfg
            worker.buf.clear()
            worker.last_sample_at = now
            worker.resolve_attempt = 0
            worker.latest = self._wrap(
                worker.stream_id,
                warming_features(
                    required_samples=max(32, int(cfg.sample_rate * 0.25)),
                    message="collecting live samples",
                ),
            )
        except (OSError, RuntimeError, TypeError, ValueError, TimeoutError) as exc:
            worker.resolve_attempt += 1
            worker.next_resolve_at = now + next_resolve_delay(worker.resolve_attempt - 1)
            worker.inlet = None
            worker.config = None
            worker.latest = self._wrap(
                worker.stream_id,
                warming_features(status="error", message=str(exc)[:160]),
            )

    async def _discover_live_streams(self, pylsl: Any) -> None:
        """Blocking resolve (in a thread) + register workers. Does not open inlets."""
        wait = float(self.config.resolve_wait_sec)
        if self._resolve_streams is not None:
            streams = await asyncio.to_thread(self._resolve_streams)
        else:
            streams = await asyncio.to_thread(pylsl.resolve_streams, wait_time=wait)
        stream_list = list(streams)
        discovered = discover_muse_eeg_streams(stream_list)
        await self._ensure_workers_from_discovery(discovered)
        for aux in discover_muse_aux_streams(stream_list, discovered):
            worker = self.workers.get(aux.parent_stream_id)
            if worker is None:
                continue
            if aux.kind == "acc":
                worker.acc_stream_info = aux.stream_info
            elif aux.kind == "gyro":
                worker.gyro_stream_info = aux.stream_info

    async def _open_aux_inlet(self, stream_info: object, pylsl: Any) -> Any | None:
        try:
            return await asyncio.to_thread(pylsl.StreamInlet, stream_info)
        except Exception:
            return None

    async def _open_pending_inlets(self, pylsl: Any) -> None:
        now = time.monotonic()
        for worker in list(self.workers.values()):
            if worker.inlet is None and now >= worker.next_resolve_at:
                await self._open_live_inlet(worker, pylsl, now)
            if worker.acc_inlet is None and worker.acc_stream_info is not None and pylsl is not None:
                worker.acc_inlet = await self._open_aux_inlet(worker.acc_stream_info, pylsl)
            if worker.gyro_inlet is None and worker.gyro_stream_info is not None and pylsl is not None:
                worker.gyro_inlet = await self._open_aux_inlet(worker.gyro_stream_info, pylsl)

    def _poll_aux_inlet(
        self,
        inlet: Any | None,
        buf: deque[np.ndarray],
        *,
        max_samples: int = 64,
    ) -> np.ndarray | None:
        if inlet is None:
            return None
        try:
            for _ in range(4):
                chunk, _ = inlet.pull_chunk(timeout=0.0, max_samples=32)
                if not chunk:
                    break
                arr = np.asarray(chunk, dtype=np.float64)
                if arr.ndim == 1:
                    arr = arr.reshape(1, -1)
                if arr.shape[1] < 3:
                    break
                for row in arr[:, :3]:
                    buf.append(row)
                while len(buf) > max_samples:
                    buf.popleft()
        except Exception:
            return None
        return np.vstack(buf) if buf else None

    async def _resolve_live_streams(self, pylsl: Any) -> None:
        """Full resolve pass: discover then open pending inlets (safe to run as a task)."""
        await self._discover_live_streams(pylsl)
        await self._open_pending_inlets(pylsl)

    async def _poll_worker(self, worker: StreamWorker, *, synth: bool, stream_index: int) -> None:
        now = time.monotonic()
        if synth:
            t = time.time() - self._t0
            features = synth_features(t, stream_index=stream_index)
            mind = synth_mindfulness_state(
                t,
                stream_index=stream_index,
                bands=features["bands"],
                calibrator=worker.calibrator,
                now=now,
            ).to_dict()
            worker.latest = self._wrap(worker.stream_id, features, mindfulness=mind)
            self.registry.update_frame(
                worker.stream_id,
                status=features["quality"]["status"],
                frame_ts=features["ts"],
            )
            return

        if worker.inlet is None or worker.config is None:
            return

        cfg = worker.config
        max_samples = max(1, int(math.ceil(cfg.sample_rate * self.config.window_sec)))
        required_samples = max(32, int(math.ceil(cfg.sample_rate * 0.25)))

        try:
            got_samples = False
            # Drain the inlet fully; a single pull_chunk leaves backlog and under-rates.
            # Cap pulls so synthetic inlets used in tests cannot spin forever.
            max_pulls = max(8, int(math.ceil(cfg.sample_rate * self.config.window_sec / 64.0)) + 4)
            clock_fn = getattr(worker.inlet, "local_clock", None) or self._local_clock
            for _ in range(max_pulls):
                chunk, timestamps = worker.inlet.pull_chunk(timeout=0.0, max_samples=64)
                if not chunk:
                    break
                got_samples = True
                arr = np.asarray(chunk, dtype=np.float64)
                if arr.ndim == 1:
                    arr = arr.reshape(1, -1)
                if arr.shape[1] != cfg.channel_count:
                    raise ValueError("LSL chunk width changed after connection")
                clock_now = float(clock_fn() if callable(clock_fn) else self._local_clock())
                chunk_timestamps = list(timestamps)
                wall_now = time.time()
                validate_lsl_chunk_timestamps(
                    chunk_timestamps,
                    sample_count=arr.shape[0],
                    now=clock_now,
                    wall_now=wall_now,
                )
                if lsl_chunk_uses_wall_clock(chunk_timestamps, now=clock_now, wall_now=wall_now):
                    if not worker.unix_epoch_fallback_logged:
                        worker.unix_epoch_fallback_logged = True
                        logger.info(
                            "LSL chunk timestamps look like Unix epoch; checking age against wall clock"
                        )
                if lsl_chunk_has_backward_jitter(chunk_timestamps):
                    worker.timestamp_jitter_events += 1
                    if (
                        worker.timestamp_jitter_logged_at is None
                        or now - worker.timestamp_jitter_logged_at >= TIMESTAMP_JITTER_LOG_INTERVAL_SEC
                    ):
                        worker.timestamp_jitter_logged_at = now
                        logger.debug(
                            "tolerated small backward LSL timestamp jitter (%d chunk(s) so far)",
                            worker.timestamp_jitter_events,
                        )
                mapped = arr[:, cfg.indices]
                for row in mapped:
                    worker.buf.append(row)
                while len(worker.buf) > max_samples:
                    worker.buf.popleft()
            if got_samples:
                worker.last_sample_at = now
            elif now - worker.last_sample_at > max(2.0, self.config.window_sec):
                raise RuntimeError("LSL stream stopped delivering samples")

            if len(worker.buf) >= required_samples:
                stacked = np.vstack(worker.buf)
                acc_arr = self._poll_aux_inlet(worker.acc_inlet, worker.acc_buf)
                gyro_arr = self._poll_aux_inlet(worker.gyro_inlet, worker.gyro_buf)
                mind_state = analyze_eeg_window(
                    stacked,
                    cfg.sample_rate,
                    acc=acc_arr,
                    gyro=gyro_arr,
                    calibrator=worker.calibrator,
                    now=now,
                )
                features = features_from_buffer(stacked, cfg.sample_rate)
                features["quality"]["required_samples"] = required_samples
                if mind_state.artifacts.any_artifact:
                    features["artifact"] = True
                    features["drive_safe"] = False
                    features["quality"]["status"] = "artifact"
                    features["quality"]["message"] = _artifact_reason(mind_state.artifacts)[:160]
                features = self._attach_raw_if_enabled(features, stacked)
                worker.latest = self._wrap(
                    worker.stream_id,
                    features,
                    mindfulness=mind_state.to_dict(),
                )
                self.registry.update_frame(
                    worker.stream_id,
                    status=features["quality"]["status"],
                    frame_ts=features["ts"],
                    message=features["quality"]["message"],
                )
            else:
                warming = warming_features(
                    sample_count=len(worker.buf),
                    required_samples=required_samples,
                    message="collecting live samples",
                )
                mind = warming_mindfulness_state(calibrator=worker.calibrator, now=now).to_dict()
                worker.latest = self._wrap(worker.stream_id, warming, mindfulness=mind)
                self.registry.update_frame(
                    worker.stream_id,
                    status=warming["quality"]["status"],
                    frame_ts=warming["ts"],
                )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            try:
                worker.inlet.close_stream()
            except (AttributeError, RuntimeError):
                pass
            worker.inlet = None
            worker.config = None
            worker.buf.clear()
            worker.resolve_attempt += 1
            worker.next_resolve_at = now + next_resolve_delay(worker.resolve_attempt - 1)
            err = warming_features(status="error", message=str(exc)[:160])
            worker.latest = self._wrap(worker.stream_id, err)
            self.registry.mark_stale(worker.stream_id, str(exc)[:160])

    async def broadcast_loop(self) -> None:
        pylsl = None
        synth_count = self.config.synth_streams
        synth = synth_count > 0
        if not synth:
            try:
                pylsl = importlib.import_module("pylsl")
                # LSL sample stamps are on pylsl.local_clock, not wall time.time.
                if not self._clock_injected:
                    self._local_clock = pylsl.local_clock
            except ImportError:
                logger.warning("pylsl not installed; falling back to synthetic mode")
                synth = True
                synth_count = max(1, synth_count)

        if synth:
            if self.config.synth_streams != synth_count:
                # Ephemeral fallback when pylsl absent; does not mutate frozen config.
                infos = make_synthetic_discovery(synth_count)
                discovered = [
                    DiscoveredStream(
                        stream_id=f"muse-demo-headset-{i + 1}",
                        lsl_name=info.name,
                        lsl_type="EEG",
                        source_id=info.source_id,
                        stream_info=info,
                    )
                    for i, info in enumerate(infos)
                ]
                await self._ensure_workers_from_discovery(discovered)
                for i, item in enumerate(discovered):
                    worker = self.workers[item.stream_id]
                    worker.inlet = SyntheticInlet(item.stream_info, stream_index=i)
                    worker.config = build_channel_mapping(item.stream_info)
                    worker.last_sample_at = time.monotonic()
            else:
                await self._init_synthetic_workers()

        period = 1.0 / self.config.feature_hz
        stream_order = sorted(self.workers.keys())

        while True:
            loop_start = time.time()
            if not synth and pylsl is not None:
                now = time.monotonic()
                # Keep resolve off the broadcast tick so feature_hz stays near target.
                task = self._resolve_task
                if now >= self._next_resolve_at and (task is None or task.done()):
                    self._next_resolve_at = now + float(self.config.resolve_interval_sec)
                    self._resolve_task = asyncio.create_task(self._resolve_live_streams(pylsl))
                elif task is None or task.done():
                    # Between resolves, still retry failed inlet opens without re-resolving.
                    await self._open_pending_inlets(pylsl)

            for idx, sid in enumerate(stream_order):
                worker = self.workers.get(sid)
                if worker is None:
                    continue
                await self._poll_worker(worker, synth=synth, stream_index=idx)

            stream_order = sorted(self.workers.keys())
            self._record_sessions()
            await self._fanout()
            elapsed = time.time() - loop_start
            await asyncio.sleep(max(0.0, period - elapsed))

    def _record_sessions(self) -> None:
        """Feed each stream's latest feature frame to its active logged session (if any)."""
        session_logger = self.session_logger
        if session_logger is None or not session_logger.is_open:
            return
        now = time.time()
        for sid, worker in self.workers.items():
            envelope = worker.latest
            features = envelope.get("features") if isinstance(envelope, dict) else None
            if not isinstance(features, dict):
                continue
            state = self.registry.get(sid)
            stale = bool(state.stale) if state is not None else False
            # Count each computed frame once, even if the broadcast tick repeats it.
            if self._recorded_frames.get(sid) is features:
                continue
            self._recorded_frames[sid] = features
            try:
                session_logger.record_frame(sid, features, stale=stale, now=now)
            except (SessionLogError, sqlite3.Error, OSError) as exc:
                # Never log frame contents; only the error class.
                logger.warning("session log write failed (%s)", exc.__class__.__name__)

    async def _fanout(self) -> None:
        dead: list[Subscriber] = []
        for sub in list(self.subscribers):
            targets = self._messages_for(sub)
            for msg in targets:
                try:
                    await sub.websocket.send(msg)
                except Exception:
                    dead.append(sub)
                    break
        for sub in dead:
            if sub in self.subscribers:
                self.subscribers.remove(sub)

    def _messages_for(self, sub: Subscriber) -> list[str]:
        messages: list[str] = []
        for sid, worker in sorted(self.workers.items()):
            if sub.stream_filter is not None and sid not in sub.stream_filter:
                continue
            messages.append(json.dumps(worker.latest))
        return messages

    def _warn_query_token(self, where: str) -> None:
        if not self._query_token_warned:
            self._query_token_warned = True
            logger.warning(
                "%s client sent the access token in the URL query (?token=); this is deprecated "
                "and will be removed in 0.2.0. It leaks into logs and history — "
                "use the 'Authorization: Bearer <token>' header",
                where,
            )

    def _front_door(self, headers: Any) -> tuple[HTTPStatus, str] | None:
        return front_door_decision(
            self.config,
            header_values(headers, "Host"),
            header_values(headers, "Origin"),
        )

    def process_request_new(self, connection: Any, request: Any) -> Any:
        """websockets>=13 asyncio hook: duplicate Host/Origin is 400, disallowed is 403."""
        decision = self._front_door(request.headers)
        if decision is None:
            return None
        status, reason = decision
        logger.info("rejected WebSocket handshake: %s", reason)
        return connection.respond(status, f"{reason}\n")

    def process_request_legacy(self, path: str, request_headers: Any) -> Any:
        """websockets 12 hook: same 400/403 decisions as :meth:`process_request_new`."""
        decision = self._front_door(request_headers)
        if decision is None:
            return None
        status, reason = decision
        logger.info("rejected WebSocket handshake: %s", reason)
        return (status, [("Content-Type", "text/plain")], f"{reason}\n".encode())

    async def ws_handler(self, websocket: Any) -> None:
        _, query = _ws_path_and_query(websocket)
        token, via_query = extract_token(_ws_header_getter(websocket), query)
        if via_query and token_required(self.config):
            self._warn_query_token("WebSocket")
        if token is None and token_required(self.config):
            cookies = _ws_header_values(websocket, "Cookie")
            if self._cookie_authenticated(
                getattr(websocket, "remote_address", None),
                cookies,
                _ws_header_values(websocket, "Origin"),
                _ws_header_values(websocket, "Sec-Fetch-Site"),
            ):
                token = self.config.access_token
        if not validate_token(self.config, token):
            await websocket.close(code=4401, reason="unauthorized")
            return

        stream_param = (query.get("stream_id") or query.get("streams") or [None])[0]
        stream_filter: set[str] | None = None
        if stream_param:
            stream_filter = {part.strip() for part in stream_param.split(",") if part.strip()}

        sub = Subscriber(websocket=websocket, stream_filter=stream_filter)
        self.subscribers.append(sub)
        try:
            for msg in self._messages_for(sub):
                await websocket.send(msg)
            await websocket.wait_closed()
        finally:
            if sub in self.subscribers:
                self.subscribers.remove(sub)

    @staticmethod
    async def _send_json(
        writer: asyncio.StreamWriter,
        status: HTTPStatus,
        payload: dict[str, Any],
        *,
        sessions: bool = False,
        extra_headers: tuple[tuple[str, str], ...] = (),
    ) -> None:
        body = json.dumps(payload).encode("utf-8")
        head = f"HTTP/1.1 {int(status)} {status.phrase}\r\nContent-Type: application/json\r\n"
        sent = set()
        for name, value in BROWSER_SECURITY_HEADERS:
            head += f"{name}: {value}\r\n"
            sent.add(name.lower())
        for name, value in extra_headers:
            if name.lower() in sent:
                continue
            head += f"{name}: {value}\r\n"
        head += f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
        writer.write(head.encode("latin-1"))
        writer.write(body)
        await writer.drain()

    async def http_handler(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            request_line = (await reader.readline()).decode("utf-8", errors="ignore").strip()
            if not request_line:
                writer.close()
                return
            parts = request_line.split()
            method = parts[0] if parts else "GET"
            path = parts[1] if len(parts) > 1 else "/"
            raw_path = path.split("?", 1)[0]
            is_sessions = _is_sessions_path(unquote(raw_path)) or _is_sessions_path(raw_path)
            collected: dict[str, list[str]] = {}
            header_bytes = 0
            for _ in range(100):
                line = await reader.readline()
                if line in (b"\r\n", b"\n", b""):
                    break
                header_bytes += len(line)
                if header_bytes > MAX_HTTP_HEADER_BYTES:
                    await self._send_json(
                        writer,
                        HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE,
                        {"error": "request headers too large"},
                        sessions=is_sessions,
                    )
                    return
                name, sep, value = line.decode("latin-1").partition(":")
                if sep:
                    collected.setdefault(name.strip().lower(), []).append(value.strip())

            decision = front_door_decision(
                self.config,
                collected.get("host", []),
                collected.get("origin", []),
            )
            if decision is not None:
                status, reason = decision
                logger.info("rejected HTTP request: %s", reason)
                await self._send_json(writer, status, {"error": reason}, sessions=is_sessions)
                return

            headers = {name: values[0] for name, values in collected.items() if values}

            # The UI shell carries no data and no token, so it loads without credentials;
            # Host/Origin checks above still apply. Data stays behind the token/cookie checks.
            if raw_path in STATIC_ROUTES or raw_path == "/ui/config.json":
                await self._handle_ui_static(writer, method, raw_path)
                return
            if raw_path == "/auth":
                await self._handle_auth(reader, writer, method, collected)
                return

            parsed = urlparse(path)
            query = parse_qs(parsed.query)
            token, via_query = extract_token(lambda name: headers.get(name.lower()), query)
            if (
                token is None
                and token_required(self.config)
                and self._cookie_authenticated(
                    writer.get_extra_info("peername"),
                    collected.get("cookie", []),
                    collected.get("origin", []),
                    collected.get("sec-fetch-site", []),
                )
            ):
                token = self.config.access_token
            if via_query and token_required(self.config):
                self._warn_query_token("HTTP")
            if not validate_token(self.config, token):
                await self._send_json(
                    writer, HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"}, sessions=is_sessions
                )
                return

            if is_sessions:
                await self._handle_sessions(reader, writer, method, raw_path, collected)
                return

            if _is_calibration_path(unquote(raw_path)) or _is_calibration_path(raw_path):
                await self._handle_calibration(reader, writer, method, raw_path, query, collected)
                return

            if _is_mcp_gate_path(unquote(raw_path)) or _is_mcp_gate_path(raw_path):
                await self._handle_mcp_gate(reader, writer, method, raw_path, collected)
                return

            if method != "GET":
                await self._send_json(
                    writer, HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method not allowed"}
                )
                return

            route = parsed.path.rstrip("/") or "/"
            if route == "/health":
                payload = self.health_payload()
            elif route == "/streams":
                payload = self.catalog_payload()
            else:
                await self._send_json(writer, HTTPStatus.NOT_FOUND, {"error": "not found"})
                return

            await self._send_json(writer, HTTPStatus.OK, payload)
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _handle_calibration(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        method: str,
        raw_path: str,
        query: dict[str, list[str]],
        collected: dict[str, list[str]],
    ) -> None:
        if not is_loopback_peer(writer.get_extra_info("peername")):
            await self._send_json(
                writer, HTTPStatus.FORBIDDEN, {"error": "calibration is loopback-only"}
            )
            return

        route = unquote(raw_path).rstrip("/") or "/"
        if method == "GET" and route == "/calibration":
            stream_vals = query.get("stream_id", [])
            if stream_vals:
                sid = stream_vals[0]
                worker = self.workers.get(sid)
                if worker is None:
                    await self._send_json(writer, HTTPStatus.NOT_FOUND, {"error": "unknown stream_id"})
                    return
                await self._send_json(
                    writer,
                    HTTPStatus.OK,
                    {"stream_id": sid, "calibration": worker.calibrator.status().to_dict()},
                )
                return
            await self._send_json(
                writer,
                HTTPStatus.OK,
                {
                    "streams": {
                        sid: w.calibrator.status().to_dict()
                        for sid, w in sorted(self.workers.items())
                    }
                },
            )
            return

        if method == "POST" and route in ("/calibration/start", "/calibration/cancel"):
            body, err = await self._read_body(reader, collected)
            if err is not None:
                await self._send_json(writer, err[0], {"error": err[1]})
                return
            # Browser "simple" cross-site POSTs cannot set application/json, so requiring it
            # blocks form-based cross-site calibration changes.
            if not _json_content_type(collected):
                await self._send_json(
                    writer,
                    HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                    {"error": "Content-Type: application/json required"},
                )
                return
            data: dict[str, Any] = {}
            if body:
                try:
                    parsed = json.loads(body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    await self._send_json(writer, HTTPStatus.BAD_REQUEST, {"error": "invalid JSON"})
                    return
                if not isinstance(parsed, dict):
                    await self._send_json(
                        writer, HTTPStatus.BAD_REQUEST, {"error": "JSON object required"}
                    )
                    return
                data = parsed

            sid = data.get("stream_id")
            if sid is None:
                sids = sorted(self.workers.keys())
                if not sids:
                    await self._send_json(writer, HTTPStatus.NOT_FOUND, {"error": "no active streams"})
                    return
                sid = sids[0]
            if not isinstance(sid, str) or sid not in self.workers:
                await self._send_json(writer, HTTPStatus.NOT_FOUND, {"error": "unknown stream_id"})
                return
            worker = self.workers[sid]

            if route == "/calibration/cancel":
                status = worker.calibrator.cancel()
                await self._send_json(
                    writer,
                    HTTPStatus.OK,
                    {"stream_id": sid, "calibration": status.to_dict()},
                )
                return

            eo = data.get("eyes_open_sec")
            ec = data.get("eyes_closed_sec")
            try:
                eo_val = None if eo is None else float(eo)
                ec_val = None if ec is None else float(ec)
                if eo_val is not None and not math.isfinite(eo_val):
                    raise ValueError("eyes_open_sec must be finite")
                if ec_val is not None and not math.isfinite(ec_val):
                    raise ValueError("eyes_closed_sec must be finite")
                status = worker.calibrator.start(eyes_open_sec=eo_val, eyes_closed_sec=ec_val)
            except (TypeError, ValueError) as exc:
                await self._send_json(writer, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            await self._send_json(
                writer,
                HTTPStatus.OK,
                {"stream_id": sid, "calibration": status.to_dict()},
            )
            return

        await self._send_json(writer, HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method not allowed"})

    async def _handle_mcp_gate(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        method: str,
        raw_path: str,
        collected: dict[str, list[str]],
    ) -> None:
        """GET /mcp/gate: outlet status. POST /mcp/gate {"paused": bool}: pause/resume outlet.

        Same guards as /calibration/*: token or UI cookie (checked by the caller), loopback
        peer only, and JSON Content-Type on POST. The MCP outlet itself stays read-only.
        """
        if not is_loopback_peer(writer.get_extra_info("peername")):
            await self._send_json(
                writer, HTTPStatus.FORBIDDEN, {"error": "agent outlet controls are loopback-only"}
            )
            return
        route = unquote(raw_path).rstrip("/") or "/"
        if route != "/mcp/gate" or method not in ("GET", "POST"):
            await self._send_json(
                writer,
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"error": "method not allowed"},
                extra_headers=(("Allow", "GET, POST"),),
            )
            return
        if method == "GET":
            await self._send_json(writer, HTTPStatus.OK, {"mcp": self.mcp_status()})
            return

        body, err = await self._read_body(reader, collected)
        if err is not None:
            await self._send_json(writer, err[0], {"error": err[1]})
            return
        if not _json_content_type(collected):
            await self._send_json(
                writer,
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                {"error": "Content-Type: application/json required"},
            )
            return
        try:
            data = json.loads(body.decode("utf-8")) if body else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("paused"), bool):
            await self._send_json(
                writer, HTTPStatus.BAD_REQUEST, {"error": "JSON object with boolean 'paused' required"}
            )
            return
        if set(data) - {"paused"}:
            await self._send_json(writer, HTTPStatus.BAD_REQUEST, {"error": "unexpected field(s)"})
            return
        self.derived_state_store.set_paused(data["paused"])
        await self._send_json(writer, HTTPStatus.OK, {"mcp": self.mcp_status()})

    async def _read_body(
        self,
        reader: asyncio.StreamReader,
        collected: dict[str, list[str]],
    ) -> tuple[bytes | None, tuple[HTTPStatus, str] | None]:
        """Read a Content-Length body (bounded). Returns (body, error)."""
        if collected.get("transfer-encoding"):
            return None, (HTTPStatus.BAD_REQUEST, "transfer-encoding not supported")
        lengths = collected.get("content-length", [])
        if len(lengths) > 1:
            return None, (HTTPStatus.BAD_REQUEST, "duplicate content-length")
        if not lengths:
            return b"", None
        if not _CONTENT_LENGTH_RE.fullmatch(lengths[0]):
            return None, (HTTPStatus.BAD_REQUEST, "invalid content-length")
        length = int(lengths[0])
        if length > MAX_SESSION_BODY_BYTES:
            return None, (HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "request body too large")
        if length == 0:
            return b"", None
        try:
            body = await asyncio.wait_for(reader.readexactly(length), timeout=5.0)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError):
            return None, (HTTPStatus.BAD_REQUEST, "incomplete request body")
        return body, None

    async def _handle_sessions(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        method: str,
        raw_path: str,
        collected: dict[str, list[str]],
    ) -> None:
        """Loopback-only historical session API. Host/Origin and token checks already ran."""

        async def reply(
            status: HTTPStatus,
            payload: dict[str, Any],
            extra: tuple[tuple[str, str], ...] = (),
        ) -> None:
            await self._send_json(writer, status, payload, sessions=True, extra_headers=extra)

        # Peer check is independent of --allow-lan: history never leaves this machine.
        if not is_loopback_peer(writer.get_extra_info("peername")):
            logger.info("rejected /sessions request from non-loopback peer")
            await reply(HTTPStatus.FORBIDDEN, {"error": "session history is loopback-only"})
            return

        # Route on the raw (still percent-encoded) path so %2F / %2E cannot reshape it.
        segments = raw_path.split("/")
        if segments[:2] != ["", "sessions"]:
            await reply(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        rest = segments[2:]
        if any(unquote(seg) in (".", "..") for seg in rest):
            await reply(HTTPStatus.BAD_REQUEST, {"error": "invalid session id"})
            return
        if rest and rest[-1] == "":
            rest = rest[:-1]  # tolerate one trailing slash

        route: str
        session_id = ""
        if rest == []:
            route = "collection"
        elif rest == ["start"]:
            route = "start"
        elif len(rest) == 1 and is_uuid4(rest[0]):
            route, session_id = "item", rest[0].lower()
        elif len(rest) == 2 and rest[1] == "stop" and is_uuid4(rest[0]):
            route, session_id = "stop", rest[0].lower()
        elif len(rest) in (1, 2) and (len(rest) == 1 or rest[1] == "stop"):
            await reply(HTTPStatus.BAD_REQUEST, {"error": "invalid session id"})
            return
        else:
            await reply(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return

        allowed = {
            "collection": ("GET", "DELETE"),
            "start": ("POST",),
            "item": ("GET", "DELETE"),
            "stop": ("POST",),
        }[route]
        if method not in allowed:
            await reply(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"error": "method not allowed"},
                (("Allow", ", ".join(allowed)),),
            )
            return

        body, body_error = await self._read_body(reader, collected)
        if body_error is not None:
            await reply(body_error[0], {"error": body_error[1]})
            return

        if method == "POST":
            ctypes = collected.get("content-type", [])
            media = ctypes[0].split(";", 1)[0].strip().lower() if len(ctypes) == 1 else ""
            if media != "application/json":
                await reply(
                    HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                    {"error": "Content-Type: application/json required"},
                )
                return

        session_logger = self.session_logger
        if session_logger is None or not session_logger.is_open:
            await reply(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"error": "session logging disabled", "hint": "start the hub with --log-sessions"},
            )
            return

        loop = asyncio.get_running_loop()

        async def db(fn: Callable[..., Any], *args: Any) -> Any:
            # Every SQLite call runs on a worker thread so a slow or locked database never
            # stalls the event loop, live streaming, WebSocket fan-out, or /health.
            return await loop.run_in_executor(None, functools.partial(fn, *args))

        try:
            if route == "collection" and method == "GET":
                await reply(HTTPStatus.OK, {"sessions": await db(session_logger.list_sessions)})
            elif route == "collection":
                deleted, truncated = await db(session_logger.purge_all_sessions_with_status)
                await reply(HTTPStatus.OK, {"deleted": deleted, "wal_truncated": truncated})
            elif route == "item" and method == "GET":
                await reply(HTTPStatus.OK, await db(session_logger.get_session, session_id))
            elif route == "item":
                deleted, truncated = await db(session_logger.delete_session_with_status, session_id)
                if not deleted:
                    raise SessionNotFound(session_id)
                await reply(HTTPStatus.OK, {"deleted": session_id, "wal_truncated": truncated})
            elif route == "stop":
                await reply(HTTPStatus.OK, await db(session_logger.stop_session, session_id))
            else:  # start
                stream_id, error = self._start_stream_id(body or b"")
                if error is not None:
                    await reply(error[0], {"error": error[1]})
                    return
                assert stream_id is not None
                await reply(HTTPStatus.CREATED, await db(session_logger.start_session, stream_id))
        except SessionNotFound:
            await reply(HTTPStatus.NOT_FOUND, {"error": "session not found"})
        except SessionConflict as exc:
            await reply(HTTPStatus.CONFLICT, {"error": str(exc)})
        except sqlite3.OperationalError as exc:
            message = str(exc).lower()
            if "locked" in message or "busy" in message:
                # "database is locked" / "database is busy": retryable, not a server bug.
                logger.warning("session log busy (%s)", exc.__class__.__name__)
                await reply(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"error": "session log busy", "hint": "retry shortly"},
                    (("Retry-After", "1"),),
                )
            else:
                # e.g. disk I/O error or database disk image malformed: not retryable-as-busy.
                logger.warning("session log request failed (%s)", exc.__class__.__name__)
                await reply(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "session log unavailable"})
        except (SessionLogError, sqlite3.Error, OSError) as exc:
            logger.warning("session log request failed (%s)", exc.__class__.__name__)
            await reply(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "session log unavailable"})

    def _cookie_authenticated(
        self,
        peer: object,
        cookie_headers: list[str],
        origin_values: list[str],
        fetch_site_values: list[str],
    ) -> bool:
        """True when a loopback browser presents the UI cookie set by POST /auth.

        The request must also come from the UI's own origin (see :func:`cookie_origin_ok`).
        """
        if not self.config.access_token or not is_loopback_peer(peer):
            return False
        if not cookie_origin_ok(origin_values, fetch_site_values, self.config.http_port):
            return False
        value = cookie_value(cookie_headers, UI_COOKIE_NAME)
        return value is not None and self._ui_session_known(value)

    def _ui_session_known(self, value: str) -> bool:
        """Constant-time membership check of a cookie value against the issued UI session ids."""
        found = False
        for sid in self._ui_sessions:
            if secrets_compare(value, sid):
                found = True
        return found

    def _issue_ui_session(self) -> str:
        sid = secrets.token_urlsafe(32)
        self._ui_sessions[sid] = None
        while len(self._ui_sessions) > MAX_UI_SESSIONS:
            self._ui_sessions.pop(next(iter(self._ui_sessions)))
        return sid

    def _revoke_ui_session(self, cookie_headers: list[str]) -> None:
        value = cookie_value(cookie_headers, UI_COOKIE_NAME)
        if value is None:
            return
        for sid in list(self._ui_sessions):
            if secrets_compare(value, sid):
                self._ui_sessions.pop(sid, None)

    @staticmethod
    async def _send_bytes(
        writer: asyncio.StreamWriter,
        status: HTTPStatus,
        body: bytes,
        content_type: str,
        extra_headers: tuple[tuple[str, str], ...] = (),
    ) -> None:
        head = f"HTTP/1.1 {int(status)} {status.phrase}\r\nContent-Type: {content_type}\r\n"
        for name, value in BROWSER_SECURITY_HEADERS:
            head += f"{name}: {value}\r\n"
        for name, value in extra_headers:
            head += f"{name}: {value}\r\n"
        head += f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
        writer.write(head.encode("latin-1"))
        writer.write(body)
        await writer.drain()

    async def _handle_ui_static(self, writer: asyncio.StreamWriter, method: str, raw_path: str) -> None:
        if method not in ("GET", "HEAD"):
            await self._send_json(
                writer,
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"error": "method not allowed"},
                extra_headers=(("Allow", "GET, HEAD"),),
            )
            return
        if raw_path == "/ui/config.json":
            # Only what the page needs to find the WebSocket. Never the token.
            payload = {
                "ws_port": self.config.ws_port,
                "auth_required": token_required(self.config),
                "session_logging": self.session_logger is not None,
                # Static outlet facts only; live read receipts and pause state come from
                # the authenticated GET /mcp/gate.
                "mcp": {
                    "enabled": self.config.mcp_port > 0,
                    "bind": "127.0.0.1" if self.config.mcp_port > 0 else None,
                    "port": self.config.mcp_port if self.config.mcp_port > 0 else None,
                },
            }
            body = json.dumps(payload).encode("utf-8")
            ctype = "application/json"
        else:
            name, ctype = STATIC_ROUTES[raw_path]
            try:
                body = read_asset(name)
            except (FileNotFoundError, OSError):
                await self._send_json(writer, HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
        if method == "HEAD":
            # Report the real length without a body.
            head = f"HTTP/1.1 200 OK\r\nContent-Type: {ctype}\r\n"
            for hname, hvalue in BROWSER_SECURITY_HEADERS:
                head += f"{hname}: {hvalue}\r\n"
            head += f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
            writer.write(head.encode("latin-1"))
            await writer.drain()
            return
        await self._send_bytes(writer, HTTPStatus.OK, body, ctype)

    async def _handle_auth(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        method: str,
        collected: dict[str, list[str]],
    ) -> None:
        """POST /auth: exchange the access token for an HttpOnly SameSite=Strict cookie.

        Loopback peers only. The token travels in a JSON body, never in the URL, and the
        cookie is unreadable by page scripts. The cookie carries a random UI session id that
        is mapped server-side, never the access token itself. DELETE /auth revokes the
        presented session id and clears the cookie.
        """

        async def reply(
            status: HTTPStatus,
            payload: dict[str, Any],
            extra: tuple[tuple[str, str], ...] = (),
        ) -> None:
            await self._send_json(writer, status, payload, extra_headers=extra)

        if not is_loopback_peer(writer.get_extra_info("peername")):
            logger.info("rejected /auth request from non-loopback peer")
            await reply(HTTPStatus.FORBIDDEN, {"error": "auth is loopback-only"})
            return
        if method not in ("POST", "DELETE"):
            await reply(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"error": "method not allowed"},
                (("Allow", "POST, DELETE"),),
            )
            return
        clear_cookie = f"{UI_COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"
        if method == "DELETE":
            self._revoke_ui_session(collected.get("cookie", []))
            await reply(HTTPStatus.OK, {"authenticated": False}, (("Set-Cookie", clear_cookie),))
            return
        body, body_error = await self._read_body(reader, collected)
        if body_error is not None:
            await reply(body_error[0], {"error": body_error[1]})
            return
        if body is not None and len(body) > MAX_AUTH_BODY_BYTES:
            await reply(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "request body too large"})
            return
        ctypes = collected.get("content-type", [])
        media = ctypes[0].split(";", 1)[0].strip().lower() if len(ctypes) == 1 else ""
        if media != "application/json":
            await reply(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                {"error": "Content-Type: application/json required"},
            )
            return
        try:
            data = json.loads((body or b"").decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            await reply(HTTPStatus.BAD_REQUEST, {"error": "invalid JSON body"})
            return
        if not isinstance(data, dict) or set(data) != {"token"} or not isinstance(data["token"], str):
            await reply(HTTPStatus.BAD_REQUEST, {"error": "body must be an object with a string token"})
            return
        if not token_required(self.config):
            await reply(HTTPStatus.OK, {"authenticated": True, "auth_required": False})
            return
        expected = self.config.access_token
        if not expected or not secrets_compare(data["token"], expected):
            await reply(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"}, (("Set-Cookie", clear_cookie),))
            return
        session_id = self._issue_ui_session()
        cookie = f"{UI_COOKIE_NAME}={quote(session_id, safe=_COOKIE_SAFE)}; Path=/; HttpOnly; SameSite=Strict"
        await reply(HTTPStatus.OK, {"authenticated": True, "auth_required": True}, (("Set-Cookie", cookie),))

    def _start_stream_id(
        self, body: bytes
    ) -> tuple[str | None, tuple[HTTPStatus, str] | None]:
        """Resolve the stream for POST /sessions/start from an optional JSON body."""
        data: Any = {}
        if body.strip():
            try:
                data = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return None, (HTTPStatus.BAD_REQUEST, "invalid JSON body")
        if not isinstance(data, dict):
            return None, (HTTPStatus.BAD_REQUEST, "JSON body must be an object")
        if set(data) - {"stream_id"}:
            return None, (HTTPStatus.BAD_REQUEST, "unknown field in body")
        stream_id = data.get("stream_id")
        known = sorted(self.workers)
        if stream_id is None:
            if len(known) == 1:
                return known[0], None
            return None, (HTTPStatus.BAD_REQUEST, "stream_id required")
        if not isinstance(stream_id, str) or stream_id not in self.workers:
            return None, (HTTPStatus.NOT_FOUND, "unknown stream_id")
        return stream_id, None

    async def run(self) -> None:
        if self.session_logger is not None:
            try:
                await asyncio.to_thread(self.session_logger.open)
            except (SessionLogError, sqlite3.Error, OSError) as exc:
                detail = str(exc) if isinstance(exc, SessionLogError) else exc.__class__.__name__
                logger.error("cannot open session log: %s", detail)
                await asyncio.to_thread(self.session_logger.close)
                self.session_logger = None
                raise SessionLogStartupError(detail) from None
            logger.info(
                "session log enabled (loopback-only /sessions API, retention %s days)",
                self.config.session_retention_days,
            )
        try:
            await self._serve()
        finally:
            if self.session_logger is not None:
                try:
                    await asyncio.to_thread(self.session_logger.close)
                except (SessionLogError, sqlite3.Error, OSError) as exc:
                    logger.warning("session log close failed (%s)", exc.__class__.__name__)

    async def _serve(self) -> None:
        try:
            serve = importlib.import_module("websockets.asyncio.server").serve
            process_request: Callable[..., Any] = self.process_request_new
        except ImportError:
            serve = importlib.import_module("websockets.server").serve
            process_request = self.process_request_legacy

        mcp_http: LoopbackMCPHTTPServer | None = None
        mcp_thread: threading.Thread | None = None
        if self.config.mcp_port > 0:
            # Always loopback-only (127.0.0.1), even when --allow-lan is enabled.
            mcp_http = LoopbackMCPHTTPServer(
                PassiveBCIMCPServer(self.derived_state_store),
                host="127.0.0.1",
                port=self.config.mcp_port,
                request_timeout=DEFAULT_MCP_REQUEST_TIMEOUT_S,
                max_concurrent_connections=DEFAULT_MCP_MAX_CONCURRENT_CONNECTIONS,
            )
            mcp_thread = threading.Thread(
                target=mcp_http.serve_forever,
                name="eeg-hub-mcp-http",
                daemon=True,
            )
            mcp_thread.start()
            self._mcp_http = mcp_http
            logger.info(
                "passive-BCI MCP outlet enabled (read-only, loopback-only) http://127.0.0.1:%s/mcp",
                self.config.mcp_port,
            )

        http_server = await asyncio.start_server(
            self.http_handler,
            self.config.host,
            self.config.http_port,
        )
        try:
            async with serve(
                self.ws_handler,
                self.config.host,
                self.config.ws_port,
                process_request=process_request,
            ):
                async with http_server:
                    logger.info(
                        "eeg-connection-hub ws://%s:%s http://%s:%s synth=%s",
                        self.config.host,
                        self.config.ws_port,
                        self.config.host,
                        self.config.http_port,
                        self.config.synth_streams,
                    )
                    await self.broadcast_loop()
        finally:
            self._mcp_http = None
            if mcp_http is not None:
                mcp_http.shutdown()
                mcp_http.server_close()
            if mcp_thread is not None:
                mcp_thread.join(timeout=2.0)
