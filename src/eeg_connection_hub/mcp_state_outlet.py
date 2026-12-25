# PURPOSE: Read-only, loopback-only passive-BCI MCP state outlet exposing only derived,
#          non-raw EEG/IMU state (calm/focus z-scores, contact quality, high-SNR cue flags).
# DEPENDENCIES: stdlib only (json, threading, http.server, ipaddress, argparse, copy, math, time)
"""Read-only loopback passive-BCI MCP state outlet for eeg-connection-hub."""

from __future__ import annotations

import argparse
import copy
import ipaddress
import json
import logging
import math
import sys
import threading
import time
from collections.abc import Mapping
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, TextIO

from eeg_connection_hub.config import is_loopback_host
from eeg_connection_hub.features import BANDS, EEG_CHANNELS, synth_features
from eeg_connection_hub.mindfulness_dsp import BaselineCalibrator, synth_mindfulness_state
from eeg_connection_hub.schemas import build_envelope
from eeg_connection_hub.security import is_loopback_origin, parse_host_header

logger = logging.getLogger("eeg_connection_hub.mcp")

MCP_PROTOCOL_VERSION = "2024-11-05"
PASSIVE_BCI_SCHEMA = "eeg-connection-hub.passive-bci-state/v1"
GATED_MESSAGE = (
    "The agent outlet is paused from the local page. Derived cue state is withheld until it is resumed."
)
NON_CLINICAL_NOTICE = (
    "Personal mindfulness and passive-BCI cues only; not for clinical or diagnostic use."
)
MAX_HTTP_BODY_BYTES = 65_536

_FORBIDDEN_RAW_KEYS = frozenset({"raw_eeg", "raw_samples", "raw_waveforms"})
_GOOD_CONTACT_STATUSES = frozenset({"good", "fair"})

_READ_ONLY_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

_TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "list_streams",
        "description": (
            "List active derived-state EEG streams and summary quality status "
            "(read-only; never exposes raw EEG)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "get_passive_bci_state",
        "description": (
            "Read the latest derived passive-BCI state (calm/focus baseline z-scores, "
            "mindfulness cues, per-channel TP9/AF7/AF8/TP10 contact quality, and "
            "high-SNR blink/jaw/IMU cue flags). Strictly read-only and non-raw."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "stream_id": {
                    "type": "string",
                    "description": "Optional stream_id; omit to return all active streams.",
                }
            },
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "get_contact_quality",
        "description": (
            "Read per-channel contact quality (TP9, AF7, AF8, TP10) and overall "
            "contact status (read-only)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "stream_id": {
                    "type": "string",
                    "description": "Optional stream_id; omit to return all active streams.",
                }
            },
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "get_cue_flags",
        "description": (
            "Read high-SNR blink, jaw-clench, and IMU motion cue flags derived from "
            "artifact gating and contact quality (read-only)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "stream_id": {
                    "type": "string",
                    "description": "Optional stream_id; omit to return all active streams.",
                }
            },
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
]

_TOOL_NAMES = frozenset(tool["name"] for tool in _TOOLS_SPEC)


class RawEEGForbiddenError(ValueError):
    """Raised fail-closed when raw EEG data is encountered in MCP state or output."""


def assert_no_raw_eeg(obj: Any, *, _path: str = "$") -> None:
    """Recursively reject any forbidden raw-EEG key fail-closed."""
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            if isinstance(key, str) and key.strip().lower() in _FORBIDDEN_RAW_KEYS:
                raise RawEEGForbiddenError(
                    f"raw EEG key {key!r} at {_path} is forbidden in the passive-BCI MCP outlet"
                )
            assert_no_raw_eeg(value, _path=f"{_path}.{key}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            assert_no_raw_eeg(item, _path=f"{_path}[{idx}]")


def require_loopback_host(host: str) -> str:
    """Validate that a bind host is strictly loopback; fail closed otherwise."""
    cleaned = host.strip()
    if not cleaned or not is_loopback_host(cleaned):
        raise ValueError(
            f"passive-BCI MCP outlet is strictly loopback-only; refusing non-loopback host {host!r}"
        )
    return cleaned


def is_loopback_peer(peer_ip: str) -> bool:
    """Return True only when the remote peer IP is a loopback address."""
    try:
        addr = ipaddress.ip_address(peer_ip.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped.is_loopback
    return addr.is_loopback


def _finite_float(value: Any, *, digits: int | None = None) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    if not math.isfinite(f):
        return None
    return round(f, digits) if digits is not None else f


def _extract_contact_quality(mindfulness: Mapping[str, Any] | None) -> dict[str, Any]:
    default_channels = {
        ch: {"status": "off", "score": 0.0, "line_noise_ratio": 0.0} for ch in EEG_CHANNELS
    }
    if not isinstance(mindfulness, Mapping):
        return {
            "overall_score": 0.0,
            "overall_status": "off",
            "channels": default_channels,
        }
    cq = mindfulness.get("contact_quality")
    if not isinstance(cq, Mapping):
        return {
            "overall_score": 0.0,
            "overall_status": "off",
            "channels": default_channels,
        }
    raw_channels = cq.get("channels")
    channels: dict[str, dict[str, Any]] = {}
    for ch in EEG_CHANNELS:
        entry = raw_channels.get(ch) if isinstance(raw_channels, Mapping) else None
        if isinstance(entry, Mapping):
            status = str(entry.get("status", "off"))
            channels[ch] = {
                "status": status if status in ("good", "fair", "poor", "off") else "off",
                "score": _finite_float(entry.get("score"), digits=4) or 0.0,
                "line_noise_ratio": _finite_float(entry.get("line_noise_ratio"), digits=4) or 0.0,
            }
        else:
            channels[ch] = dict(default_channels[ch])
    overall_status = str(cq.get("overall_status", "off"))
    return {
        "overall_score": _finite_float(cq.get("overall_score"), digits=4) or 0.0,
        "overall_status": overall_status if overall_status in ("good", "fair", "poor", "off") else "off",
        "channels": channels,
    }


def _extract_cue_flags(
    mindfulness: Mapping[str, Any] | None,
    contact_quality: Mapping[str, Any],
) -> dict[str, bool]:
    artifacts = mindfulness.get("artifacts") if isinstance(mindfulness, Mapping) else None
    if not isinstance(artifacts, Mapping):
        artifacts = {}
    flatline = bool(artifacts.get("flatline", False))
    clipping = bool(artifacts.get("clipping", False))
    blink = bool(artifacts.get("blink", False))
    jaw_clench = bool(artifacts.get("jaw_clench", False))
    imu_motion = bool(artifacts.get("motion", False))
    imu_available = bool(artifacts.get("motion_available", False))
    any_artifact = bool(
        artifacts.get("any_artifact", flatline or clipping or blink or jaw_clench or imu_motion)
    )

    channels = contact_quality.get("channels", {})
    af7_ok = channels.get("AF7", {}).get("status") in _GOOD_CONTACT_STATUSES
    af8_ok = channels.get("AF8", {}).get("status") in _GOOD_CONTACT_STATUSES
    tp9_ok = channels.get("TP9", {}).get("status") in _GOOD_CONTACT_STATUSES
    tp10_ok = channels.get("TP10", {}).get("status") in _GOOD_CONTACT_STATUSES

    clean_signal = not flatline and not clipping
    return {
        "blink": blink,
        "jaw_clench": jaw_clench,
        "imu_motion": imu_motion,
        "imu_available": imu_available,
        "flatline": flatline,
        "clipping": clipping,
        "any_artifact": any_artifact,
        "high_snr_blink": bool(blink and clean_signal and af7_ok and af8_ok),
        "high_snr_jaw_clench": bool(jaw_clench and clean_signal and tp9_ok and tp10_ok),
        "high_snr_imu_motion": bool(imu_motion and imu_available),
    }


def extract_passive_bci_state(envelope: Mapping[str, Any]) -> dict[str, Any]:
    """
    Project a hub envelope into a strictly derived, non-raw passive-BCI state snapshot.

    Fails closed (raises RawEEGForbiddenError) if any raw_eeg key is present anywhere
    in the input envelope.
    """
    if not isinstance(envelope, Mapping):
        raise ValueError("envelope must be a mapping")
    assert_no_raw_eeg(envelope)

    stream_id = str(envelope.get("stream_id", "")).strip()
    if not stream_id:
        raise ValueError("envelope missing stream_id")

    features = envelope.get("features")
    if not isinstance(features, Mapping):
        raise ValueError("envelope missing features")
    mindfulness = envelope.get("mindfulness")
    if mindfulness is not None and not isinstance(mindfulness, Mapping):
        raise ValueError("envelope mindfulness must be a mapping when present")

    quality_in = features.get("quality") if isinstance(features.get("quality"), Mapping) else {}
    bands_in = features.get("bands") if isinstance(features.get("bands"), Mapping) else {}
    bands = {name: _finite_float(bands_in.get(name), digits=4) or 0.0 for name in BANDS}

    contact_quality = _extract_contact_quality(mindfulness)
    cue_flags = _extract_cue_flags(mindfulness, contact_quality)

    cues_in = mindfulness.get("cues") if isinstance(mindfulness, Mapping) else None
    if not isinstance(cues_in, Mapping):
        cues_in = {}
    cues = {
        "calm_ratio": _finite_float(cues_in.get("calm_ratio"), digits=4),
        "focus_ratio": _finite_float(cues_in.get("focus_ratio"), digits=4),
        "iaf_hz": _finite_float(cues_in.get("iaf_hz"), digits=2),
        "frontal_alpha_asymmetry": _finite_float(cues_in.get("frontal_alpha_asymmetry"), digits=4),
        "spectral_entropy": _finite_float(cues_in.get("spectral_entropy"), digits=4),
    }

    z_in = mindfulness.get("z_scores") if isinstance(mindfulness, Mapping) else None
    z_scores: dict[str, float | None] | None
    if isinstance(z_in, Mapping):
        z_keys = (
            "calm",
            "focus",
            "delta",
            "theta",
            "alpha",
            "beta",
            "iaf_hz",
            "frontal_alpha_asymmetry",
            "spectral_entropy",
        )
        z_scores = {k: _finite_float(z_in.get(k), digits=3) for k in z_keys}
    else:
        z_scores = None

    cal_in = mindfulness.get("calibration") if isinstance(mindfulness, Mapping) else None
    if not isinstance(cal_in, Mapping):
        cal_in = {}
    calibration = {
        "phase": str(cal_in.get("phase", "idle")),
        "baseline_ready": bool(cal_in.get("baseline_ready", False)),
        "progress": _finite_float(cal_in.get("progress"), digits=4) or 0.0,
    }

    state: dict[str, Any] = {
        "schema": PASSIVE_BCI_SCHEMA,
        "stream_id": stream_id,
        "session_id": str(envelope.get("session_id", "")),
        "session_label": str(envelope.get("session_label", "")),
        "ts": _finite_float(features.get("ts"), digits=4) or round(time.time(), 4),
        "non_clinical_notice": NON_CLINICAL_NOTICE,
        "quality": {
            "status": str(quality_in.get("status", "warming")),
            "drive_safe": bool(features.get("drive_safe", False)),
            "artifact": bool(features.get("artifact", False)),
        },
        "bands": bands,
        "contact_quality": contact_quality,
        "cues": cues,
        "z_scores": z_scores,
        "calibration": calibration,
        "cue_flags": cue_flags,
    }
    assert_no_raw_eeg(state)
    return state


class DerivedStateStore:
    """Thread-safe, non-blocking store of latest derived passive-BCI snapshots."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._states: dict[str, dict[str, Any]] = {}
        # Outlet gate: when paused, every read returns an explicit gated/paused status and
        # no derived cue values, so local agents never act on muted or stale organic state.
        self._paused = False
        self._paused_since: float | None = None
        self._last_read_at: float | None = None
        self._read_count = 0

    # -------------------------------------------------------------- outlet gate

    def set_paused(self, paused: bool) -> bool:
        """Pause (mute) or resume the outlet. Returns the new paused state."""
        if not isinstance(paused, bool):
            raise TypeError("paused must be a boolean")
        with self._lock:
            if paused != self._paused:
                self._paused = paused
                self._paused_since = time.time() if paused else None
            return self._paused

    def is_paused(self) -> bool:
        with self._lock:
            return self._paused

    def _note_read_locked(self) -> None:
        self._last_read_at = time.time()
        self._read_count += 1

    def gate_status(self) -> dict[str, Any]:
        """Read-only outlet status for the local UI (does not count as an agent read)."""
        with self._lock:
            return {
                "paused": self._paused,
                "gated": self._paused,
                "paused_since": None if self._paused_since is None else round(self._paused_since, 3),
                "last_read_at": None if self._last_read_at is None else round(self._last_read_at, 3),
                "read_count": self._read_count,
                "streams": len(self._states),
            }

    def _gated_state_locked(self, stream_id: str) -> dict[str, Any]:
        return {
            "schema": PASSIVE_BCI_SCHEMA,
            "stream_id": stream_id,
            "gated": True,
            "paused": True,
            "status": "paused",
            "quality": {"status": "paused", "drive_safe": False},
            "non_clinical_notice": NON_CLINICAL_NOTICE,
            "message": GATED_MESSAGE,
        }

    def update_from_envelope(self, envelope: Mapping[str, Any]) -> dict[str, Any]:
        """Validate, project, and atomically store a derived snapshot (never blocks DSP)."""
        state = extract_passive_bci_state(envelope)
        stream_id = state["stream_id"]
        with self._lock:
            self._states[stream_id] = state
        return copy.deepcopy(state)

    def stream_ids(self) -> list[str]:
        with self._lock:
            return sorted(self._states)

    def list_streams(self) -> list[dict[str, Any]]:
        with self._lock:
            self._note_read_locked()
            items = [self._states[sid] for sid in sorted(self._states)]
            if self._paused:
                return [
                    {"stream_id": s["stream_id"], "gated": True, "paused": True, "status": "paused"}
                    for s in items
                ]
        return [
            {
                "stream_id": s["stream_id"],
                "session_label": s["session_label"],
                "ts": s["ts"],
                "status": s["quality"]["status"],
                "contact_status": s["contact_quality"]["overall_status"],
                "baseline_ready": s["calibration"]["baseline_ready"],
            }
            for s in items
        ]

    def get_state(self, stream_id: str) -> dict[str, Any] | None:
        with self._lock:
            self._note_read_locked()
            state = self._states.get(stream_id)
            if state is None:
                return None
            if self._paused:
                return self._gated_state_locked(stream_id)
            return copy.deepcopy(state)

    def get_all_states(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            self._note_read_locked()
            if self._paused:
                return {sid: self._gated_state_locked(sid) for sid in sorted(self._states)}
            snapshot = list(self._states.items())
        return {sid: copy.deepcopy(state) for sid, state in sorted(snapshot)}


class PassiveBCIMCPServer:
    """Pure-stdlib, strictly read-only JSON-RPC 2.0 MCP server for passive-BCI state."""

    def __init__(self, store: DerivedStateStore) -> None:
        self.store = store

    def _json_text(self, payload: Any) -> str:
        assert_no_raw_eeg(payload)
        return json.dumps(payload, allow_nan=False, separators=(",", ":"))

    def _error(self, req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        }

    def _ok(self, req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        assert_no_raw_eeg(result)
        response = {"jsonrpc": "2.0", "id": req_id, "result": result}
        # Verify strict JSON (no NaN/Infinity) before returning.
        json.dumps(response, allow_nan=False)
        return response

    def _mark_gated(self, payload: dict[str, Any]) -> None:
        streams = payload.get("streams")
        if isinstance(streams, list):
            gated = bool(streams) and all(isinstance(x, Mapping) and x.get("gated") for x in streams)
            gated = gated or (not streams and self.store.is_paused())
        elif isinstance(streams, Mapping):
            gated = any(isinstance(x, Mapping) and x.get("gated") for x in streams.values())
            gated = gated or (not streams and self.store.is_paused())
        else:
            gated = self.store.is_paused()
        if gated:
            payload["gated"] = True
            payload["paused"] = True
            payload["status"] = "paused"
            payload["message"] = GATED_MESSAGE

    def _select_states(self, stream_id: str | None) -> tuple[dict[str, dict[str, Any]] | None, str | None]:
        if stream_id is None:
            return self.store.get_all_states(), None
        state = self.store.get_state(stream_id)
        if state is None:
            return None, f"unknown stream_id: {stream_id}"
        return {stream_id: state}, None

    def _call_tool(self, req_id: Any, params: Any) -> dict[str, Any]:
        if not isinstance(params, Mapping):
            return self._error(req_id, -32602, "params must be an object")
        name = params.get("name")
        if not isinstance(name, str) or name not in _TOOL_NAMES:
            return self._error(req_id, -32602, f"unknown or non-read-only tool: {name!r}")
        raw_args = params.get("arguments")
        if raw_args is None:
            args: Mapping[str, Any] = {}
        elif isinstance(raw_args, Mapping):
            args = raw_args
        else:
            return self._error(req_id, -32602, "tool arguments must be an object")

        if name == "list_streams":
            if args:
                return self._error(req_id, -32602, "list_streams accepts no arguments")
            payload = {
                "streams": self.store.list_streams(),
                "non_clinical_notice": NON_CLINICAL_NOTICE,
            }
            self._mark_gated(payload)
        else:
            unexpected = set(args) - {"stream_id"}
            if unexpected:
                return self._error(
                    req_id, -32602, f"unexpected argument(s): {', '.join(sorted(unexpected))}"
                )
            stream_id = args.get("stream_id")
            if stream_id is not None and (not isinstance(stream_id, str) or not stream_id.strip()):
                return self._error(req_id, -32602, "stream_id must be a non-empty string")
            selected, err = self._select_states(stream_id.strip() if isinstance(stream_id, str) else None)
            if err is not None or selected is None:
                return self._error(req_id, -32602, err or "stream not found")
            # Decide from the snapshot itself so a concurrent pause/resume cannot mix states.
            paused = any(bool(s.get("gated")) for s in selected.values())

            if name == "get_passive_bci_state":
                payload = {
                    "schema": PASSIVE_BCI_SCHEMA,
                    "streams": selected,
                    "non_clinical_notice": NON_CLINICAL_NOTICE,
                }
            elif paused:
                # Fail closed: while the outlet is paused, serve only the gated status.
                payload = {
                    "streams": {sid: dict(s) for sid, s in selected.items()},
                    "non_clinical_notice": NON_CLINICAL_NOTICE,
                }
            elif name == "get_contact_quality":
                payload = {
                    "streams": {
                        sid: {
                            "ts": s["ts"],
                            "contact_quality": s["contact_quality"],
                        }
                        for sid, s in selected.items()
                    },
                    "non_clinical_notice": NON_CLINICAL_NOTICE,
                }
            else:  # get_cue_flags
                payload = {
                    "streams": {
                        sid: {
                            "ts": s["ts"],
                            "cue_flags": s["cue_flags"],
                        }
                        for sid, s in selected.items()
                    },
                    "non_clinical_notice": NON_CLINICAL_NOTICE,
                }
            self._mark_gated(payload)

        text = self._json_text(payload)
        return self._ok(
            req_id,
            {
                "content": [{"type": "text", "text": text}],
                "structuredContent": payload,
                "isError": False,
            },
        )

    def _list_resources(self, req_id: Any) -> dict[str, Any]:
        resources: list[dict[str, Any]] = [
            {
                "uri": "eeg://streams",
                "name": "Active EEG Streams",
                "description": "Catalog of active derived-state EEG streams (read-only).",
                "mimeType": "application/json",
            },
            {
                "uri": "eeg://state/latest",
                "name": "Latest Passive-BCI State",
                "description": (
                    "Latest derived passive-BCI state across all streams "
                    "(calm/focus z-scores, contact quality, high-SNR cue flags; no raw EEG)."
                ),
                "mimeType": "application/json",
            },
        ]
        for sid in self.store.stream_ids():
            resources.append(
                {
                    "uri": f"eeg://streams/{sid}/state",
                    "name": f"Passive-BCI State ({sid})",
                    "description": f"Latest derived passive-BCI state for stream {sid} (read-only).",
                    "mimeType": "application/json",
                }
            )
        return self._ok(req_id, {"resources": resources})

    def _read_resource(self, req_id: Any, params: Any) -> dict[str, Any]:
        if not isinstance(params, Mapping) or not isinstance(params.get("uri"), str):
            return self._error(req_id, -32602, "params.uri must be a string")
        uri = params["uri"]
        payload: dict[str, Any]
        if uri == "eeg://streams":
            payload = {
                "streams": self.store.list_streams(),
                "non_clinical_notice": NON_CLINICAL_NOTICE,
            }
            self._mark_gated(payload)
        elif uri == "eeg://state/latest":
            payload = {
                "schema": PASSIVE_BCI_SCHEMA,
                "streams": self.store.get_all_states(),
                "non_clinical_notice": NON_CLINICAL_NOTICE,
            }
            self._mark_gated(payload)
        elif uri.startswith("eeg://streams/") and uri.endswith("/state"):
            sid = uri[len("eeg://streams/") : -len("/state")]
            if not sid or "/" in sid:
                return self._error(req_id, -32602, f"unknown resource uri: {uri}")
            state = self.store.get_state(sid)
            if state is None:
                return self._error(req_id, -32602, f"unknown stream_id in uri: {uri}")
            payload = state
        else:
            return self._error(req_id, -32602, f"unknown resource uri: {uri}")

        return self._ok(
            req_id,
            {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": self._json_text(payload),
                    }
                ]
            },
        )

    def handle_message(self, message: Any) -> dict[str, Any] | None:
        """Handle one decoded JSON-RPC 2.0 MCP message; return None for notifications."""
        if not isinstance(message, Mapping):
            return self._error(None, -32600, "invalid JSON-RPC request")
        if message.get("jsonrpc") != "2.0":
            return self._error(message.get("id"), -32600, "jsonrpc must be '2.0'")
        method = message.get("method")
        req_id = message.get("id")
        if not isinstance(method, str) or not method:
            return self._error(req_id, -32600, "method must be a non-empty string")

        is_notification = "id" not in message
        try:
            if method == "notifications/initialized":
                return None
            if method == "initialize":
                return self._ok(
                    req_id,
                    {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {
                            "tools": {"listChanged": False},
                            "resources": {"subscribe": False, "listChanged": False},
                        },
                        "serverInfo": {
                            "name": "eeg-connection-hub-passive-bci",
                            "version": "0.1.0-beta",
                        },
                        "instructions": (
                            "Strictly read-only passive-BCI derived-state outlet. "
                            "Exposes calm/focus z-scores, TP9/AF7/AF8/TP10 contact quality, "
                            "and high-SNR blink/jaw/IMU cue flags. Never exposes raw EEG."
                        ),
                    },
                )
            if method == "ping":
                return None if is_notification else self._ok(req_id, {})
            if method == "tools/list":
                return self._ok(req_id, {"tools": copy.deepcopy(_TOOLS_SPEC)})
            if method == "tools/call":
                return self._call_tool(req_id, message.get("params"))
            if method == "resources/list":
                return self._list_resources(req_id)
            if method == "resources/read":
                return self._read_resource(req_id, message.get("params"))
            if is_notification:
                return None
            return self._error(req_id, -32601, f"method not found or not permitted: {method}")
        except RawEEGForbiddenError:
            logger.error("fail-closed privacy guardrail tripped in MCP response")
            return self._error(req_id, -32603, "internal privacy guardrail violation")
        except (TypeError, ValueError) as exc:
            return self._error(req_id, -32603, f"internal serialization error: {exc}")


def serve_stdio(
    server: PassiveBCIMCPServer,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> int:
    """Serve newline-delimited JSON-RPC 2.0 MCP messages over stdio (zero network ports)."""
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    for raw_line in in_stream:
        line = raw_line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            resp: dict[str, Any] | None = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "parse error"},
            }
        else:
            resp = server.handle_message(message)
        if resp is not None:
            out_stream.write(json.dumps(resp, allow_nan=False, separators=(",", ":")) + "\n")
            out_stream.flush()
    return 0


DEFAULT_MCP_REQUEST_TIMEOUT_S = 5.0
DEFAULT_MCP_MAX_CONCURRENT_CONNECTIONS = 32

_OVER_CAPACITY_BODY = b'{"error":"too many concurrent connections"}'
_OVER_CAPACITY_RESPONSE = (
    b"HTTP/1.1 503 Service Unavailable\r\n"
    b"Connection: close\r\n"
    b"Cache-Control: no-store\r\n"
    b"X-Content-Type-Options: nosniff\r\n"
    b"X-Frame-Options: DENY\r\n"
    b"Referrer-Policy: no-referrer\r\n"
    b"Retry-After: 1\r\n"
    b"Content-Type: application/json\r\n"
    b"Content-Length: " + str(len(_OVER_CAPACITY_BODY)).encode("ascii") + b"\r\n"
    b"\r\n" + _OVER_CAPACITY_BODY
)


def _validate_request_timeout(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("request_timeout must be a positive number of seconds")
    timeout = float(value)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("request_timeout must be a positive number of seconds")
    return timeout


def _validate_max_concurrent_connections(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("max_concurrent_connections must be an integer >= 1")
    return value


class LoopbackMCPHTTPServer(ThreadingHTTPServer):
    """Loopback-only HTTP JSON-RPC MCP server with strict Host/Origin/Content-Type guards.

    Resource limits: every accepted client socket gets ``request_timeout`` seconds
    (default 5.0) so slow or stalled local clients cannot hold a worker thread or
    file descriptor open indefinitely, and at most ``max_concurrent_connections``
    (default 32) connections are served at once. The cap is enforced with a
    non-blocking semaphore in :meth:`process_request` before any worker thread is
    spawned; connections beyond the cap get an immediate ``503 Service
    Unavailable`` and are closed.
    """

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        mcp_server: PassiveBCIMCPServer,
        *,
        host: str = "127.0.0.1",
        port: int = 8767,
        request_timeout: float = DEFAULT_MCP_REQUEST_TIMEOUT_S,
        max_concurrent_connections: int = DEFAULT_MCP_MAX_CONCURRENT_CONNECTIONS,
    ) -> None:
        bound_host = require_loopback_host(host)
        self.request_timeout = _validate_request_timeout(request_timeout)
        self.max_concurrent_connections = _validate_max_concurrent_connections(
            max_concurrent_connections
        )
        self._connection_slots = threading.BoundedSemaphore(self.max_concurrent_connections)
        self._active_lock = threading.Lock()
        self._active_connections = 0
        self.mcp_server = mcp_server
        super().__init__((bound_host, port), _LoopbackMCPRequestHandler)

    @property
    def active_connections(self) -> int:
        """Number of accepted connections currently holding a connection slot."""
        with self._active_lock:
            return self._active_connections

    def get_request(self) -> tuple[Any, Any]:
        request, client_address = super().get_request()
        request.settimeout(self.request_timeout)
        return request, client_address

    def process_request(self, request: Any, client_address: Any) -> None:
        # Runs on the accept loop: never block here and never spawn a thread
        # for a connection beyond the cap.
        if not self._connection_slots.acquire(blocking=False):
            self._reject_over_capacity(request)
            return
        with self._active_lock:
            self._active_connections += 1
        try:
            worker = threading.Thread(
                target=self._process_request_limited,
                args=(request, client_address),
                name="mcp-http-client",
                daemon=self.daemon_threads,
            )
            worker.start()
        except Exception:
            self._release_slot()
            self.shutdown_request(request)
            raise

    def _process_request_limited(self, request: Any, client_address: Any) -> None:
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            try:
                self.shutdown_request(request)
            finally:
                self._release_slot()

    def _release_slot(self) -> None:
        with self._active_lock:
            self._active_connections -= 1
        self._connection_slots.release()

    def _reject_over_capacity(self, request: Any) -> None:
        try:
            # Short timeout so a non-reading client cannot stall the accept loop.
            request.settimeout(min(self.request_timeout, 1.0))
            request.sendall(_OVER_CAPACITY_RESPONSE)
        except OSError:
            pass
        finally:
            self.shutdown_request(request)

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (TimeoutError, ConnectionError)):
            logger.debug("mcp http client timed out or disconnected")
            return
        super().handle_error(request, client_address)


class _LoopbackMCPRequestHandler(BaseHTTPRequestHandler):
    server: LoopbackMCPHTTPServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:
        logger.debug("mcp http %s - " + format, self.address_string(), *args)

    def _send_json(
        self,
        status: HTTPStatus,
        payload: dict[str, Any] | None,
        extra_headers: tuple[tuple[str, str], ...] = (),
    ) -> None:
        body = (
            json.dumps(payload, allow_nan=False, separators=(",", ":")).encode("utf-8")
            if payload is not None
            else b""
        )
        self.send_response(int(status))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in extra_headers:
            self.send_header(k, v)
        if payload is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _check_front_door(self) -> tuple[HTTPStatus, str] | None:
        peer_ip = self.client_address[0] if self.client_address else ""
        if not is_loopback_peer(peer_ip):
            return HTTPStatus.FORBIDDEN, "loopback peers only"

        host_vals = self.headers.get_all("Host") or []
        if len(host_vals) > 1:
            return HTTPStatus.BAD_REQUEST, "duplicate Host header"
        host_val = host_vals[0] if host_vals else None
        parsed_host = parse_host_header(host_val)
        if parsed_host is None or not is_loopback_host(parsed_host):
            return HTTPStatus.FORBIDDEN, "loopback Host header required"

        origin_vals = self.headers.get_all("Origin") or []
        if len(origin_vals) > 1:
            return HTTPStatus.BAD_REQUEST, "duplicate Origin header"
        if origin_vals and not is_loopback_origin(origin_vals[0]):
            return HTTPStatus.FORBIDDEN, "loopback Origin required"
        return None

    def do_GET(self) -> None:  # noqa: N802
        err = self._check_front_door()
        if err is not None:
            self._send_json(err[0], {"error": err[1]})
            return
        if self.path == "/health":
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "read_only": True,
                    "loopback_only": True,
                    "streams": len(self.server.mcp_server.store.stream_ids()),
                },
            )
            return
        if self.path == "/mcp":
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"error": "POST required for /mcp"},
                extra_headers=(("Allow", "POST"),),
            )
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        err = self._check_front_door()
        if err is not None:
            self._send_json(err[0], {"error": err[1]})
            return
        if self.path != "/mcp":
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return

        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            self._send_json(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                {"error": "Content-Type must be application/json"},
            )
            return

        raw_len = self.headers.get("Content-Length")
        try:
            length = int(raw_len) if raw_len is not None else -1
        except ValueError:
            length = -1
        if length < 0:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "valid Content-Length required"})
            return
        if length > MAX_HTTP_BODY_BYTES:
            self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "request body too large"})
            return

        body = self.rfile.read(length)
        try:
            decoded = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "parse error"},
                },
            )
            return

        response = self.server.mcp_server.handle_message(decoded)
        if response is None:
            self._send_json(HTTPStatus.NO_CONTENT, None)
            return
        self._send_json(HTTPStatus.OK, response)

    def do_PUT(self) -> None:  # noqa: N802
        self._reject_unsupported_method()

    def do_DELETE(self) -> None:  # noqa: N802
        self._reject_unsupported_method()

    def do_PATCH(self) -> None:  # noqa: N802
        self._reject_unsupported_method()

    def _reject_unsupported_method(self) -> None:
        err = self._check_front_door()
        if err is not None:
            self._send_json(err[0], {"error": err[1]})
            return
        if self.path == "/mcp":
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"error": "POST required for /mcp"},
                extra_headers=(("Allow", "POST"),),
            )
            return
        self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method not allowed"})


def _start_synth_publisher(
    store: DerivedStateStore,
    *,
    streams: int,
    feature_hz: float,
    stop_event: threading.Event,
) -> threading.Thread:
    calibrators = {i: BaselineCalibrator() for i in range(1, streams + 1)}
    t0 = time.time()
    interval = max(0.05, 1.0 / max(feature_hz, 0.1))

    def _publish_once() -> None:
        now = time.monotonic()
        elapsed = time.time() - t0
        for idx in range(1, streams + 1):
            feats = synth_features(elapsed, stream_index=idx)
            mind = synth_mindfulness_state(
                elapsed,
                stream_index=idx,
                bands=feats["bands"],
                calibrator=calibrators[idx],
                now=now,
            ).to_dict()
            env = build_envelope(
                stream_id=f"muse-synth-{idx}",
                session_id=f"synth-{idx:04d}",
                session_label=f"participant-{idx:03d}",
                features=feats,
                mindfulness=mind,
            )
            store.update_from_envelope(env)

    # Seed immediately so initial MCP reads see populated synthetic state.
    _publish_once()

    def _loop() -> None:
        while not stop_event.wait(interval):
            _publish_once()

    thread = threading.Thread(target=_loop, name="mcp-synth-publisher", daemon=True)
    thread.start()
    return thread


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="eeg-hub-mcp",
        description="Read-only loopback passive-BCI MCP state outlet for eeg-connection-hub.",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "http"),
        default="stdio",
        help="MCP transport: stdio (default, zero ports) or loopback-only http",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="HTTP bind host (strictly loopback-only: 127.0.0.1, localhost, ::1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8767,
        help="HTTP bind port when --transport http (default: 8767)",
    )
    parser.add_argument(
        "--synth",
        type=int,
        default=1,
        help="Synthetic Muse streams to publish into the derived-state store (default: 1)",
    )
    parser.add_argument(
        "--feature-hz",
        type=float,
        default=10.0,
        help="Synthetic derived-state update rate in Hz (default: 10.0)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.synth < 0:
        print("Config error: --synth must be >= 0", file=sys.stderr)
        return 2
    if args.transport == "http":
        try:
            require_loopback_host(args.host)
        except ValueError as exc:
            print(f"Config error: {exc}", file=sys.stderr)
            return 2

    store = DerivedStateStore()
    stop_event = threading.Event()
    if args.synth > 0:
        _start_synth_publisher(
            store,
            streams=args.synth,
            feature_hz=args.feature_hz,
            stop_event=stop_event,
        )

    mcp_server = PassiveBCIMCPServer(store)
    try:
        if args.transport == "stdio":
            return serve_stdio(mcp_server)
        http_server = LoopbackMCPHTTPServer(mcp_server, host=args.host, port=args.port)
        try:
            http_server.serve_forever()
        finally:
            http_server.server_close()
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        stop_event.set()


if __name__ == "__main__":
    raise SystemExit(main())
