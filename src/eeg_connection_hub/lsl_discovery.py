# PURPOSE: Detect Muse EEG LSL streams and optional ACC/GYRO auxiliary streams.
# DEPENDENCIES: lsl_metadata
"""LSL stream discovery for Muse EEG and optional ACC/GYRO motion outlets."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Literal

from eeg_connection_hub.lsl_metadata import (
    stream_name,
    stream_source_id,
    stream_type,
)

AuxKind = Literal["acc", "gyro"]


def is_muse_eeg_stream(stream_info: object) -> bool:
    """Return True when stream metadata looks like Muse EEG (publisher-agnostic)."""
    name = stream_name(stream_info).lower()
    stype = stream_type(stream_info).lower()
    return "muse" in name and ("eeg" in name or "eeg" in stype)


def muse_aux_kind(stream_info: object) -> AuxKind | None:
    """Return 'acc' or 'gyro' when stream metadata looks like a Muse IMU outlet."""
    name = stream_name(stream_info).lower()
    stype = stream_type(stream_info).lower()
    if "muse" not in name:
        return None
    if "acc" in stype or "acc" in name:
        return "acc"
    if "gyro" in stype or "gyro" in name:
        return "gyro"
    return None


def stable_stream_id(stream_info: object) -> str:
    """
    Derive a stable, filesystem-safe stream id from LSL metadata.

    Uses source_id when present, otherwise hashes name+type.
    """
    source = stream_source_id(stream_info).strip()
    if source:
        slug = _slugify(source)
        return f"muse-{slug[:48]}" if slug else _hash_id(stream_info)
    return _hash_id(stream_info)


def _hash_id(stream_info: object) -> str:
    key = f"{stream_name(stream_info)}|{stream_type(stream_info)}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    return f"muse-{digest}"


def _slugify(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", value.strip()).strip("-").lower()
    return cleaned


def _device_key(stream_info: object) -> str:
    """Extract a normalized device prefix for pairing ACC/GYRO outlets with an EEG stream."""
    raw = stream_source_id(stream_info).strip() or stream_name(stream_info).strip()
    cleaned = re.sub(r"[-_ ]+(eeg|acc|gyro|ppg)$", "", raw, flags=re.IGNORECASE)
    return _slugify(cleaned)


@dataclass(frozen=True)
class DiscoveredStream:
    """One Muse EEG stream candidate from LSL resolve."""

    stream_id: str
    lsl_name: str
    lsl_type: str
    source_id: str
    stream_info: object


@dataclass(frozen=True)
class DiscoveredAuxStream:
    """One optional Muse ACC or GYRO stream paired to a parent EEG stream_id."""

    kind: AuxKind
    parent_stream_id: str
    lsl_name: str
    lsl_type: str
    source_id: str
    stream_info: object


def discover_muse_eeg_streams(streams: list[object]) -> list[DiscoveredStream]:
    """
    Return all Muse EEG streams (multi-stream; never rejects >1).

    Stable ordering by stream_id for deterministic catalog.
    """
    found: list[DiscoveredStream] = []
    seen: set[str] = set()
    for info in streams:
        if not is_muse_eeg_stream(info):
            continue
        sid = stable_stream_id(info)
        if sid in seen:
            suffix = hashlib.sha256(stream_name(info).encode()).hexdigest()[:6]
            sid = f"{sid}-{suffix}"
        seen.add(sid)
        found.append(
            DiscoveredStream(
                stream_id=sid,
                lsl_name=stream_name(info),
                lsl_type=stream_type(info),
                source_id=stream_source_id(info),
                stream_info=info,
            )
        )
    found.sort(key=lambda item: item.stream_id)
    return found


def discover_muse_aux_streams(
    streams: list[object],
    eeg_streams: list[DiscoveredStream],
) -> list[DiscoveredAuxStream]:
    """Pair optional Muse ACC/GYRO outlets to their discovered EEG streams."""
    if not eeg_streams:
        return []
    by_device: dict[str, str] = {}
    for item in eeg_streams:
        key = _device_key(item.stream_info)
        if key and key not in by_device:
            by_device[key] = item.stream_id

    found: list[DiscoveredAuxStream] = []
    seen: set[tuple[str, AuxKind]] = set()
    for info in streams:
        kind = muse_aux_kind(info)
        if kind is None:
            continue
        parent = by_device.get(_device_key(info))
        if parent is None and len(eeg_streams) == 1:
            parent = eeg_streams[0].stream_id
        if parent is None or (parent, kind) in seen:
            continue
        seen.add((parent, kind))
        found.append(
            DiscoveredAuxStream(
                kind=kind,
                parent_stream_id=parent,
                lsl_name=stream_name(info),
                lsl_type=stream_type(info),
                source_id=stream_source_id(info),
                stream_info=info,
            )
        )
    found.sort(key=lambda item: (item.parent_stream_id, item.kind))
    return found
