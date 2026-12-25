# PURPOSE: Validate Muse channel mapping and LSL chunk timestamps per stream.
# DEPENDENCIES: numpy, lsl_metadata, features
"""Live stream mapping, LSL hardware contract constants, and timestamp validation."""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from eeg_connection_hub.features import BANDS, EEG_CHANNELS
from eeg_connection_hub.lsl_metadata import (
    stream_channel_count,
    stream_channel_names,
    stream_sample_rate,
)

# Canonical LSL hardware contract constants (see docs/LSL_HARDWARE_CONTRACT.md).
REQUIRED_EEG_CHANNELS: tuple[str, str, str, str] = EEG_CHANNELS
EEG_SAMPLE_RATE_HZ: float = 256.0
IMU_SAMPLE_RATE_HZ: float = 52.0
PPG_SAMPLE_RATE_HZ: float = 64.0
MAX_TIMESTAMP_AGE_SEC: float = 1.0
MAX_TIMESTAMP_FUTURE_SKEW_SEC: float = 0.25
MAX_TIMESTAMP_BACKWARD_JITTER_SEC: float = 0.05
# Timestamps above this floor look like Unix epoch seconds rather than LSL monotonic uptime.
UNIX_EPOCH_TIMESTAMP_FLOOR: float = 1e9
# Absorbs float64 rounding so a step of exactly -50 ms is still tolerated.
TIMESTAMP_JITTER_EPSILON_SEC: float = 1e-9


@dataclass(frozen=True)
class LiveStreamConfig:
    """Validated live stream sampling and Muse channel mapping."""

    sample_rate: float
    indices: tuple[int, int, int, int]
    channel_count: int


def build_channel_mapping(stream_info: object) -> LiveStreamConfig:
    """Validate stream metadata and map advertised labels to Muse EEG order."""
    sample_rate = stream_sample_rate(stream_info)
    highest_band_edge = max(hi for _, hi in BANDS.values())
    if not math.isfinite(sample_rate) or sample_rate <= 2.0 * highest_band_edge:
        raise ValueError("invalid LSL sample rate for EEG band extraction")
    channel_count = stream_channel_count(stream_info)
    names = stream_channel_names(stream_info)
    if channel_count <= 0 or len(names) != channel_count:
        raise ValueError("LSL channel labels do not match advertised channel count")
    normalized = [name.strip().upper() for name in names]
    if len(set(normalized)) != len(normalized):
        raise ValueError("duplicate LSL channel labels")
    missing = [name for name in EEG_CHANNELS if name not in normalized]
    if missing:
        raise ValueError(f"missing Muse EEG channels: {', '.join(missing)}")
    return LiveStreamConfig(
        sample_rate=sample_rate,
        indices=tuple(normalized.index(name) for name in EEG_CHANNELS),  # type: ignore[arg-type]
        channel_count=channel_count,
    )


def next_resolve_delay(attempt: int, base: float = 0.5, cap: float = 5.0) -> float:
    """Return bounded exponential delay between LSL resolve attempts."""
    return min(cap, base * (2 ** max(0, attempt)))


def lsl_chunk_has_backward_jitter(timestamps: list[float]) -> bool:
    """Return True when consecutive sample timestamps step backward at all."""
    values = np.asarray(timestamps, dtype=np.float64)
    if values.ndim != 1 or values.size < 2 or not np.all(np.isfinite(values)):
        return False
    return bool(np.any(np.diff(values) < 0))


def lsl_chunk_uses_wall_clock(
    timestamps: list[float],
    *,
    now: float,
    wall_now: float | None,
) -> bool:
    """Return True when chunk timestamps are Unix epoch and should be aged against wall_now.

    Active only when the reference clock ``now`` is LSL monotonic uptime (< 1e9), a finite
    ``wall_now`` is supplied, the newest chunk timestamp is above 1e9, and that timestamp is
    closer to ``wall_now`` than to ``now``.
    """
    if wall_now is None or not math.isfinite(wall_now) or not math.isfinite(now):
        return False
    if not (now < UNIX_EPOCH_TIMESTAMP_FLOOR):
        return False
    values = np.asarray(timestamps, dtype=np.float64)
    if values.ndim != 1 or values.size == 0 or not np.all(np.isfinite(values)):
        return False
    latest = float(np.max(values))
    return latest > UNIX_EPOCH_TIMESTAMP_FLOOR and abs(latest - wall_now) < abs(latest - now)


def validate_lsl_chunk_timestamps(
    timestamps: list[float],
    *,
    sample_count: int,
    now: float,
    max_age: float = MAX_TIMESTAMP_AGE_SEC,
    max_future: float = MAX_TIMESTAMP_FUTURE_SKEW_SEC,
    max_backward_jitter: float = MAX_TIMESTAMP_BACKWARD_JITTER_SEC,
    wall_now: float | None = None,
) -> float:
    """Reject empty, stale, future, mismatched, or grossly reversed LSL sample times.

    Small backward steps of at most ``max_backward_jitter`` seconds (BLE packet-boundary
    jitter, e.g. BlueMuse) are tolerated. When ``wall_now`` is given and the chunk carries
    Unix epoch timestamps while ``now`` is LSL monotonic uptime, staleness and future skew
    are checked against ``wall_now`` instead of ``now``.
    """
    if not math.isfinite(max_backward_jitter) or max_backward_jitter < 0.0:
        raise ValueError("max_backward_jitter must be finite and non-negative")
    if wall_now is not None and not math.isfinite(wall_now):
        raise ValueError("wall_now must be finite")
    if sample_count <= 0 or len(timestamps) != sample_count:
        raise ValueError("LSL timestamp count does not match sample count")
    values = np.asarray(timestamps, dtype=np.float64)
    if values.ndim != 1 or not np.all(np.isfinite(values)):
        raise ValueError("LSL sample timestamps must be finite")
    if np.any(np.diff(values) < -(max_backward_jitter + TIMESTAMP_JITTER_EPSILON_SEC)):
        raise ValueError("LSL sample timestamps must be ordered")
    # Use the newest sample so a tiny trailing backward jitter cannot misreport staleness,
    # and so any sample beyond the future bound is caught.
    latest = float(np.max(values))
    reference = now
    if lsl_chunk_uses_wall_clock(timestamps, now=now, wall_now=wall_now):
        assert wall_now is not None
        reference = float(wall_now)
    if reference - latest > max_age:
        raise ValueError("stale LSL sample timestamps")
    if latest - reference > max_future:
        raise ValueError("future LSL sample timestamps")
    return latest
