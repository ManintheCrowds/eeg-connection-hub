# PURPOSE: Verify BLE packet-boundary LSL timestamp jitter tolerance and the Unix-epoch
#          wall-clock fallback, while stale, future, gross-reversal, non-finite, and
#          count-mismatch chunks still fail closed.
"""Focused tests for BLE LSL timestamp jitter and Unix-epoch timestamp fallback."""

from __future__ import annotations

import logging
import math
import time

import numpy as np
import pytest

from eeg_connection_hub.config import HubConfig
from eeg_connection_hub.hub_server import TIMESTAMP_JITTER_LOG_INTERVAL_SEC, EEGConnectionHub, StreamWorker
from eeg_connection_hub.stream_mapping import (
    MAX_TIMESTAMP_BACKWARD_JITTER_SEC,
    build_channel_mapping,
    lsl_chunk_has_backward_jitter,
    lsl_chunk_uses_wall_clock,
    validate_lsl_chunk_timestamps,
)
from eeg_connection_hub.synthetic import SyntheticStreamInfo

LSL_NOW = 500.0
WALL_NOW = 1_798_000_000.0
STEP = 1.0 / 256.0


def _ramp(start: float, count: int) -> list[float]:
    return [start + i * STEP for i in range(count)]


def _with_boundary_step(start: float, step: float) -> list[float]:
    """Two 12-sample BLE packets where the second packet starts ``step`` seconds off."""
    first = _ramp(start, 12)
    second = _ramp(first[-1] + step, 12)
    return first + second


class TestBackwardJitterTolerance:
    def test_constant(self) -> None:
        assert MAX_TIMESTAMP_BACKWARD_JITTER_SEC == 0.05

    @pytest.mark.parametrize("step", [-0.015, -0.047, -0.05])
    def test_tolerated_ble_jitter(self, step: float) -> None:
        ts = _with_boundary_step(LSL_NOW - 0.2, step)
        assert lsl_chunk_has_backward_jitter(ts)
        latest = validate_lsl_chunk_timestamps(ts, sample_count=len(ts), now=LSL_NOW)
        assert latest == pytest.approx(max(ts))

    @pytest.mark.parametrize("step", [-0.051, -0.10])
    def test_rejected_gross_reversal(self, step: float) -> None:
        ts = _with_boundary_step(LSL_NOW - 0.2, step)
        with pytest.raises(ValueError, match="LSL sample timestamps must be ordered"):
            validate_lsl_chunk_timestamps(ts, sample_count=len(ts), now=LSL_NOW)

    def test_zero_jitter_restores_strict_ordering(self) -> None:
        ts = _with_boundary_step(LSL_NOW - 0.2, -0.001)
        with pytest.raises(ValueError, match="ordered"):
            validate_lsl_chunk_timestamps(ts, sample_count=len(ts), now=LSL_NOW, max_backward_jitter=0.0)

    @pytest.mark.parametrize("bad", [-0.01, math.nan, math.inf, -math.inf])
    def test_invalid_max_backward_jitter(self, bad: float) -> None:
        with pytest.raises(ValueError, match="max_backward_jitter"):
            validate_lsl_chunk_timestamps([LSL_NOW], sample_count=1, now=LSL_NOW, max_backward_jitter=bad)

    def test_trailing_jitter_does_not_misreport_staleness(self) -> None:
        # Last sample trails the newest by 40 ms; newest is 0.98 s old, last would be 1.02 s old.
        newest = LSL_NOW - 0.98
        ts = [newest - 0.05, newest, newest - 0.04]
        assert LSL_NOW - ts[-1] > 1.0
        assert validate_lsl_chunk_timestamps(ts, sample_count=3, now=LSL_NOW) == pytest.approx(newest)

    def test_future_bound_uses_max(self) -> None:
        ts = [LSL_NOW, LSL_NOW + 0.251, LSL_NOW + 0.24]
        with pytest.raises(ValueError, match="future LSL sample timestamps"):
            validate_lsl_chunk_timestamps(ts, sample_count=3, now=LSL_NOW)

    def test_strict_guards_preserved(self) -> None:
        with pytest.raises(ValueError, match="stale LSL sample timestamps"):
            validate_lsl_chunk_timestamps([LSL_NOW - 1.001], sample_count=1, now=LSL_NOW)
        with pytest.raises(ValueError, match="future LSL sample timestamps"):
            validate_lsl_chunk_timestamps([LSL_NOW + 0.251], sample_count=1, now=LSL_NOW)
        for bad in (math.nan, math.inf, -math.inf):
            with pytest.raises(ValueError, match="finite"):
                validate_lsl_chunk_timestamps([LSL_NOW - 0.1, bad], sample_count=2, now=LSL_NOW)
        with pytest.raises(ValueError, match="does not match sample count"):
            validate_lsl_chunk_timestamps([LSL_NOW - 0.1], sample_count=2, now=LSL_NOW)
        with pytest.raises(ValueError, match="does not match sample count"):
            validate_lsl_chunk_timestamps([], sample_count=0, now=LSL_NOW)


class TestUnixEpochFallback:
    def test_fresh_epoch_chunk_validates_against_wall_clock(self) -> None:
        ts = _ramp(WALL_NOW - 0.1, 12)
        latest = validate_lsl_chunk_timestamps(ts, sample_count=12, now=LSL_NOW, wall_now=WALL_NOW)
        assert latest == pytest.approx(max(ts))
        assert lsl_chunk_uses_wall_clock(ts, now=LSL_NOW, wall_now=WALL_NOW)

    def test_epoch_chunk_without_wall_now_still_rejected(self) -> None:
        with pytest.raises(ValueError, match="future LSL sample timestamps"):
            validate_lsl_chunk_timestamps([WALL_NOW], sample_count=1, now=LSL_NOW)

    def test_stale_epoch_chunk_rejected(self) -> None:
        with pytest.raises(ValueError, match="stale LSL sample timestamps"):
            validate_lsl_chunk_timestamps([WALL_NOW - 1.001], sample_count=1, now=LSL_NOW, wall_now=WALL_NOW)

    def test_future_epoch_chunk_rejected(self) -> None:
        with pytest.raises(ValueError, match="future LSL sample timestamps"):
            validate_lsl_chunk_timestamps([WALL_NOW + 0.251], sample_count=1, now=LSL_NOW, wall_now=WALL_NOW)

    def test_epoch_boundary_limits_pass(self) -> None:
        assert validate_lsl_chunk_timestamps(
            [WALL_NOW - 1.0], sample_count=1, now=LSL_NOW, wall_now=WALL_NOW
        ) == pytest.approx(WALL_NOW - 1.0)
        assert validate_lsl_chunk_timestamps(
            [WALL_NOW + 0.25], sample_count=1, now=LSL_NOW, wall_now=WALL_NOW
        ) == pytest.approx(WALL_NOW + 0.25)

    def test_epoch_backward_jitter_tolerated_and_gross_reversal_rejected(self) -> None:
        ok = _with_boundary_step(WALL_NOW - 0.2, -0.047)
        latest = validate_lsl_chunk_timestamps(ok, sample_count=24, now=LSL_NOW, wall_now=WALL_NOW)
        assert latest == pytest.approx(max(ok))
        bad = _with_boundary_step(WALL_NOW - 0.2, -0.10)
        with pytest.raises(ValueError, match="ordered"):
            validate_lsl_chunk_timestamps(bad, sample_count=24, now=LSL_NOW, wall_now=WALL_NOW)

    def test_non_epoch_timestamps_still_validate_against_now(self) -> None:
        ts = _ramp(LSL_NOW - 0.1, 12)
        assert not lsl_chunk_uses_wall_clock(ts, now=LSL_NOW, wall_now=WALL_NOW)
        latest = validate_lsl_chunk_timestamps(ts, sample_count=12, now=LSL_NOW, wall_now=WALL_NOW)
        assert latest == pytest.approx(max(ts))
        with pytest.raises(ValueError, match="stale LSL sample timestamps"):
            validate_lsl_chunk_timestamps([LSL_NOW - 1.5], sample_count=1, now=LSL_NOW, wall_now=WALL_NOW)
        with pytest.raises(ValueError, match="future LSL sample timestamps"):
            validate_lsl_chunk_timestamps([LSL_NOW + 0.3], sample_count=1, now=LSL_NOW, wall_now=WALL_NOW)

    def test_wall_clock_reference_does_not_switch(self) -> None:
        # When the reference clock is itself wall time, no fallback decision is needed.
        assert not lsl_chunk_uses_wall_clock([WALL_NOW], now=WALL_NOW, wall_now=WALL_NOW)
        with pytest.raises(ValueError, match="stale"):
            validate_lsl_chunk_timestamps(
                [WALL_NOW - 2.0], sample_count=1, now=WALL_NOW, wall_now=WALL_NOW + 5.0
            )

    @pytest.mark.parametrize("bad", [math.nan, math.inf])
    def test_non_finite_wall_now_rejected(self, bad: float) -> None:
        with pytest.raises(ValueError, match="wall_now must be finite"):
            validate_lsl_chunk_timestamps([LSL_NOW], sample_count=1, now=LSL_NOW, wall_now=bad)


class _FakeInlet:
    def __init__(self, chunks: list[tuple[list[list[float]], list[float]]], clock: float) -> None:
        self._chunks = list(chunks)
        self._clock = clock
        self.closed = False

    def local_clock(self) -> float:
        return self._clock

    def pull_chunk(
        self, timeout: float = 0.0, max_samples: int = 64
    ) -> tuple[list[list[float]], list[float]]:
        if self._chunks:
            return self._chunks.pop(0)
        return [], []

    def close_stream(self) -> None:
        self.closed = True


def _samples(count: int) -> list[list[float]]:
    t = np.arange(count) / 256.0
    row = 20.0 * np.sin(2.0 * np.pi * 10.0 * t)
    return [[float(v)] * 4 for v in row]


def _worker(inlet: _FakeInlet) -> StreamWorker:
    info = SyntheticStreamInfo(name="MuseS-TEST", source_id="test-1")
    worker = StreamWorker(stream_id="muse-test-1", lsl_name="MuseS-TEST", inlet=inlet)
    worker.config = build_channel_mapping(info)
    worker.last_sample_at = time.monotonic()
    return worker


def _hub(worker: StreamWorker) -> EEGConnectionHub:
    hub = EEGConnectionHub(HubConfig(host="127.0.0.1", ws_port=0, http_port=0, synth_streams=0))
    hub.workers[worker.stream_id] = worker
    hub.registry.register(worker.stream_id, worker.lsl_name)
    return hub


class TestWorkerJitterAndEpochLogging:
    @pytest.mark.asyncio
    async def test_jitter_counted_not_error_and_debug_rate_limited(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        clock = 500.0
        chunks = [
            (_samples(24), _with_boundary_step(clock - 0.2, -0.015)),
            (_samples(24), _with_boundary_step(clock - 0.1, -0.047)),
        ]
        worker = _worker(_FakeInlet(chunks, clock))
        hub = _hub(worker)
        with caplog.at_level(logging.DEBUG, logger="eeg_connection_hub.hub_server"):
            await hub._poll_worker(worker, synth=False, stream_index=0)
        assert worker.inlet is not None
        assert worker.timestamp_jitter_events == 2
        assert worker.latest["features"]["quality"]["status"] != "error"
        jitter_logs = [r for r in caplog.records if "backward LSL timestamp jitter" in r.getMessage()]
        assert len(jitter_logs) == 1
        assert jitter_logs[0].levelno == logging.DEBUG
        assert "MuseS" not in jitter_logs[0].getMessage()

    @pytest.mark.asyncio
    async def test_jitter_debug_log_repeats_after_interval(self, caplog: pytest.LogCaptureFixture) -> None:
        clock = 500.0
        worker = _worker(_FakeInlet([(_samples(24), _with_boundary_step(clock - 0.2, -0.02))], clock))
        hub = _hub(worker)
        with caplog.at_level(logging.DEBUG, logger="eeg_connection_hub.hub_server"):
            await hub._poll_worker(worker, synth=False, stream_index=0)
            worker.timestamp_jitter_logged_at = time.monotonic() - TIMESTAMP_JITTER_LOG_INTERVAL_SEC - 1.0
            assert isinstance(worker.inlet, _FakeInlet)
            worker.inlet._chunks.append((_samples(24), _with_boundary_step(clock - 0.2, -0.02)))
            await hub._poll_worker(worker, synth=False, stream_index=0)
        assert worker.timestamp_jitter_events == 2
        assert len([r for r in caplog.records if "backward LSL timestamp jitter" in r.getMessage()]) == 2

    @pytest.mark.asyncio
    async def test_gross_reversal_still_marks_error(self) -> None:
        clock = 500.0
        worker = _worker(_FakeInlet([(_samples(24), _with_boundary_step(clock - 0.2, -0.10))], clock))
        hub = _hub(worker)
        await hub._poll_worker(worker, synth=False, stream_index=0)
        assert worker.inlet is None
        assert worker.latest["features"]["quality"]["status"] == "error"
        assert worker.timestamp_jitter_events == 0

    @pytest.mark.asyncio
    async def test_unix_epoch_chunks_accepted_and_logged_once(self, caplog: pytest.LogCaptureFixture) -> None:
        clock = 500.0
        wall = time.time()
        chunks = [
            (_samples(24), _with_boundary_step(wall - 0.3, -0.015)),
            (_samples(24), _ramp(wall - 0.15, 24)),
        ]
        worker = _worker(_FakeInlet(chunks, clock))
        hub = _hub(worker)
        with caplog.at_level(logging.DEBUG, logger="eeg_connection_hub.hub_server"):
            await hub._poll_worker(worker, synth=False, stream_index=0)
        assert worker.inlet is not None
        assert worker.latest["features"]["quality"]["status"] != "error"
        assert worker.unix_epoch_fallback_logged
        assert worker.timestamp_jitter_events == 1
        epoch_logs = [r for r in caplog.records if "Unix epoch" in r.getMessage()]
        assert len(epoch_logs) == 1
        assert "MuseS" not in epoch_logs[0].getMessage()

    @pytest.mark.asyncio
    async def test_stale_unix_epoch_chunk_still_errors(self) -> None:
        clock = 500.0
        wall = time.time()
        worker = _worker(_FakeInlet([(_samples(24), _ramp(wall - 5.0, 24))], clock))
        hub = _hub(worker)
        await hub._poll_worker(worker, synth=False, stream_index=0)
        assert worker.inlet is None
        assert worker.latest["features"]["quality"]["status"] == "error"
