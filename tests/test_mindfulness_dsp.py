# PURPOSE: Deterministic offline/synthetic/replay tests for PR C mindfulness DSP:
#          per-channel contact quality, 4-ch + optional ACC/GYRO artifact gating,
#          2-min EO/EC baseline calibration & z-scores, IAF / frontal alpha asymmetry /
#          spectral entropy math, spectrogram & schema privacy (no raw EEG), HTTP calibration
#          API, and <200 ms per-window DSP latency.
from __future__ import annotations

import json
import math
import time
from pathlib import Path

import jsonschema
import numpy as np
import pytest
import websockets
from test_integration import _free_port, _recv_envelope, running_hub
from test_ui_guardrails import _assert_security_headers, _raw

from eeg_connection_hub.config import HubConfig
from eeg_connection_hub.lsl_discovery import (
    discover_muse_aux_streams,
    discover_muse_eeg_streams,
    muse_aux_kind,
)
from eeg_connection_hub.mindfulness_dsp import (
    DEFAULT_EYES_CLOSED_SEC,
    DEFAULT_EYES_OPEN_SEC,
    BaselineCalibrator,
    analyze_eeg_window,
    compute_contact_quality,
    compute_mindfulness_cues,
    compute_spectrogram_slice,
    detect_artifacts,
    synth_mindfulness_state,
)
from eeg_connection_hub.schemas import build_envelope, validate_envelope, validate_mindfulness
from eeg_connection_hub.synthetic import SyntheticStreamInfo
from eeg_connection_hub.ui_assets import UI_DIR


def _sine_window(
    freq_hz: float = 10.0,
    amp_uv: float = 35.0,
    sfreq: float = 256.0,
    duration_sec: float = 2.0,
) -> np.ndarray:
    t = np.arange(int(round(sfreq * duration_sec))) / sfreq
    sig = amp_uv * np.sin(2.0 * math.pi * freq_hz * t)
    return np.column_stack([sig, sig, sig, sig])


# ------------------------------------------------------------------ contact quality


def test_contact_quality_clean_and_degraded_channels() -> None:
    sfreq = 256.0
    buf = _sine_window(10.0, amp_uv=30.0, sfreq=sfreq)
    cq = compute_contact_quality(buf, sfreq)
    assert cq.overall_status == "good"
    assert cq.overall_score >= 0.85
    for ch in ("TP9", "AF7", "AF8", "TP10"):
        assert cq.channels[ch].status == "good"

    # Flatline on AF7 (col 1) -> AF7 off
    flat = buf.copy()
    flat[:, 1] = 0.0
    cq_flat = compute_contact_quality(flat, sfreq)
    assert cq_flat.channels["AF7"].status == "off"
    assert cq_flat.channels["AF7"].score == 0.0
    assert cq_flat.channels["TP9"].status == "good"
    assert cq_flat.overall_status == "fair"

    # Clipping on TP10 (col 3) -> TP10 off
    clip = buf.copy()
    clip[:, 3] = 300.0 * np.sin(2.0 * math.pi * 10.0 * np.arange(buf.shape[0]) / sfreq)
    cq_clip = compute_contact_quality(clip, sfreq)
    assert cq_clip.channels["TP10"].status == "off"

    # Strong 60 Hz line noise on TP9 (col 0) -> degraded
    t = np.arange(buf.shape[0]) / sfreq
    noisy = buf.copy()
    noisy[:, 0] = 5.0 * np.sin(2.0 * math.pi * 10.0 * t) + 45.0 * np.sin(2.0 * math.pi * 60.0 * t)
    cq_noise = compute_contact_quality(noisy, sfreq)
    assert cq_noise.channels["TP9"].line_noise_ratio > 0.65
    assert cq_noise.channels["TP9"].status == "poor"


# ------------------------------------------------------------------ artifact gating


def test_artifact_gates_flatline_clipping_blink_jaw_and_imu() -> None:
    sfreq = 256.0
    clean = _sine_window(10.0, amp_uv=35.0, sfreq=sfreq)
    flags = detect_artifacts(clean, sfreq)
    assert not flags.any_artifact
    assert not flags.motion_available

    # Flatline
    flat = clean.copy()
    flat[:, 0] = 1.0
    f_flat = detect_artifacts(flat, sfreq)
    assert f_flat.flatline and f_flat.any_artifact

    # Clipping
    clip = clean.copy()
    clip[-10:, 2] = 280.0
    f_clip = detect_artifacts(clip, sfreq)
    assert f_clip.clipping and f_clip.any_artifact

    # AF7/AF8 correlated frontal blink (<4 Hz, ~130 uV pulse)
    t = np.arange(clean.shape[0]) / sfreq
    blink_pulse = 130.0 * np.exp(-0.5 * ((t - 1.5) / 0.12) ** 2)
    blink_buf = clean.copy()
    blink_buf[:, 1] += blink_pulse
    blink_buf[:, 2] += 0.95 * blink_pulse
    f_blink = detect_artifacts(blink_buf, sfreq)
    assert f_blink.blink and f_blink.any_artifact
    assert not f_blink.flatline and not f_blink.clipping and not f_blink.jaw_clench

    # TP9/TP10 temporal jaw clench (35-45 Hz EMG burst)
    jaw_emg = 40.0 * np.sin(2.0 * math.pi * 38.0 * t) + 35.0 * np.sin(2.0 * math.pi * 44.0 * t)
    jaw_buf = clean.copy()
    jaw_buf[:, 0] = 10.0 * np.sin(2.0 * math.pi * 10.0 * t) + jaw_emg
    jaw_buf[:, 3] = 10.0 * np.sin(2.0 * math.pi * 10.0 * t) + jaw_emg
    f_jaw = detect_artifacts(jaw_buf, sfreq)
    assert f_jaw.jaw_clench and f_jaw.any_artifact
    assert not f_jaw.blink

    # Optional ACC/GYRO motion gating: still IMU -> no motion
    acc_still = np.tile(np.array([0.0, 0.0, 1.0]), (32, 1))
    gyro_still = np.zeros((32, 3))
    f_still = detect_artifacts(clean, sfreq, acc=acc_still, gyro=gyro_still)
    assert f_still.motion_available and not f_still.motion and not f_still.any_artifact

    # ACC motion spike -> motion=True
    acc_move = acc_still.copy()
    acc_move[10] = [0.6, 0.5, 1.7]
    f_acc = detect_artifacts(clean, sfreq, acc=acc_move)
    assert f_acc.motion_available and f_acc.motion and f_acc.any_artifact

    # GYRO rotation spike -> motion=True
    gyro_move = gyro_still.copy()
    gyro_move[5] = [55.0, 10.0, 0.0]
    f_gyro = detect_artifacts(clean, sfreq, gyro=gyro_move)
    assert f_gyro.motion_available and f_gyro.motion and f_gyro.any_artifact


# ------------------------------------------------------------------ mindfulness cues math


def test_iaf_frontal_alpha_asymmetry_and_spectral_entropy() -> None:
    sfreq = 256.0

    # IAF tracks alpha peak frequency accurately
    cues_9, _ = compute_mindfulness_cues(_sine_window(9.0, 40.0, sfreq), sfreq)
    cues_11, _ = compute_mindfulness_cues(_sine_window(11.0, 40.0, sfreq), sfreq)
    assert cues_9.iaf_hz is not None and 8.7 <= cues_9.iaf_hz <= 9.3
    assert cues_11.iaf_hz is not None and 10.7 <= cues_11.iaf_hz <= 11.3

    # Frontal alpha asymmetry: log alpha(AF8) - log alpha(AF7)
    t = np.arange(int(sfreq * 2.0)) / sfreq
    s10 = np.sin(2.0 * math.pi * 10.0 * t)
    sym_buf = np.column_stack([30.0 * s10, 30.0 * s10, 30.0 * s10, 30.0 * s10])
    cues_sym, _ = compute_mindfulness_cues(sym_buf, sfreq)
    assert cues_sym.frontal_alpha_asymmetry is not None
    assert abs(cues_sym.frontal_alpha_asymmetry) < 1e-3

    # AF8 = 2x AF7 amplitude => 4x power => ln(4) ~= +1.3863
    right_buf = np.column_stack([30.0 * s10, 20.0 * s10, 40.0 * s10, 30.0 * s10])
    cues_right, _ = compute_mindfulness_cues(right_buf, sfreq)
    assert cues_right.frontal_alpha_asymmetry is not None
    assert abs(cues_right.frontal_alpha_asymmetry - math.log(4.0)) < 0.05

    # AF7 = 2x AF8 amplitude => -ln(4) ~= -1.3863
    left_buf = np.column_stack([30.0 * s10, 40.0 * s10, 20.0 * s10, 30.0 * s10])
    cues_left, _ = compute_mindfulness_cues(left_buf, sfreq)
    assert cues_left.frontal_alpha_asymmetry is not None
    assert abs(cues_left.frontal_alpha_asymmetry + math.log(4.0)) < 0.05

    # Spectral entropy: narrowband sine << broadband white noise
    assert cues_sym.spectral_entropy is not None and cues_sym.spectral_entropy < 0.35
    rng = np.random.default_rng(42)
    white = rng.normal(0.0, 25.0, size=(512, 4))
    cues_white, _ = compute_mindfulness_cues(white, sfreq)
    assert cues_white.spectral_entropy is not None and cues_white.spectral_entropy > 0.85


# ------------------------------------------------------------------ 2-min EO/EC baseline calibration


def test_baseline_calibration_defaults_and_replay_zscores() -> None:
    cal_default = BaselineCalibrator()
    assert DEFAULT_EYES_OPEN_SEC == 60.0
    assert DEFAULT_EYES_CLOSED_SEC == 60.0
    assert cal_default.eyes_open_sec == 60.0
    assert cal_default.eyes_closed_sec == 60.0

    sfreq = 256.0
    t = np.arange(int(sfreq * 2.0)) / sfreq
    # Eyes open: modest alpha + moderate beta
    eo_sig = 18.0 * np.sin(2.0 * math.pi * 10.0 * t) + 18.0 * np.sin(2.0 * math.pi * 18.0 * t)
    eo_buf = np.column_stack([eo_sig, eo_sig, eo_sig, eo_sig])
    # Eyes closed: stronger alpha
    ec_sig = 42.0 * np.sin(2.0 * math.pi * 10.0 * t) + 10.0 * np.sin(2.0 * math.pi * 6.0 * t)
    ec_buf = np.column_stack([ec_sig, ec_sig, ec_sig, ec_sig])
    # Post-calibration high-alpha window
    high_alpha_sig = 55.0 * np.sin(2.0 * math.pi * 10.0 * t) + 5.0 * np.sin(2.0 * math.pi * 6.0 * t)
    high_alpha_buf = np.column_stack([high_alpha_sig] * 4)

    cal = BaselineCalibrator()
    st0 = cal.start(now=100.0, eyes_open_sec=2.0, eyes_closed_sec=2.0)
    assert st0.phase == "eyes_open"
    assert not st0.baseline_ready

    # Eyes-open frames (100.5, 101.0, plus 1 artifact frame that must be skipped)
    s1 = analyze_eeg_window(eo_buf, sfreq, calibrator=cal, now=100.5)
    assert s1.calibration.phase == "eyes_open" and s1.z_scores is None
    clip_buf = eo_buf.copy()
    clip_buf[-5:, 0] = 300.0
    s_art = analyze_eeg_window(clip_buf, sfreq, calibrator=cal, now=101.0)
    assert s_art.calibration.artifact_skipped == 1
    analyze_eeg_window(eo_buf, sfreq, calibrator=cal, now=101.5)

    # Eyes-closed frames (102.5, 103.5)
    s2 = analyze_eeg_window(ec_buf, sfreq, calibrator=cal, now=102.5)
    assert s2.calibration.phase == "eyes_closed" and s2.z_scores is None
    analyze_eeg_window(ec_buf, sfreq, calibrator=cal, now=103.5)

    # Complete at t >= 104.0 -> z-scores available
    s_done = analyze_eeg_window(high_alpha_buf, sfreq, calibrator=cal, now=104.1)
    assert s_done.calibration.phase == "complete"
    assert s_done.calibration.baseline_ready
    assert s_done.calibration.eyes_open_samples == 2
    assert s_done.calibration.eyes_closed_samples == 2
    assert s_done.calibration.eyes_closed_alpha_mean is not None
    assert s_done.calibration.eyes_open_alpha_mean is not None
    assert s_done.calibration.eyes_closed_alpha_mean > s_done.calibration.eyes_open_alpha_mean
    assert s_done.z_scores is not None
    assert s_done.z_scores.alpha is not None and s_done.z_scores.alpha > 0.0
    validate_mindfulness(s_done.to_dict())

    # Cancel resets cleanly
    cancelled = cal.cancel()
    assert cancelled.phase == "idle" and not cancelled.baseline_ready


# ------------------------------------------------------------------ spectrogram, schema & privacy


def test_spectrogram_and_schema_reject_raw_eeg() -> None:
    sfreq = 256.0
    buf = _sine_window(10.0, amp_uv=40.0, sfreq=sfreq)
    spec = compute_spectrogram_slice(buf, sfreq)
    assert len(spec.bins) == 30
    assert all(0.0 <= b <= 1.0 for b in spec.bins)
    # 10 Hz bin (index 9 for 1..30 Hz) should be at or near the peak.
    assert spec.bins[9] >= 0.9

    state = analyze_eeg_window(buf, sfreq).to_dict()
    validate_mindfulness(state)
    assert "raw_eeg" not in state

    tampered = dict(state)
    tampered["raw_eeg"] = [[1.0, 2.0, 3.0, 4.0]]
    with pytest.raises(jsonschema.ValidationError):
        validate_mindfulness(tampered)


def test_aux_lsl_discovery_optional_acc_gyro() -> None:
    eeg = SyntheticStreamInfo(name="MuseS-A1B2-EEG", stype="EEG", source_id="muses-a1b2-eeg")
    acc = SyntheticStreamInfo(name="MuseS-A1B2-ACC", stype="ACC", source_id="muses-a1b2-acc", n_channels=3)
    gyro = SyntheticStreamInfo(
        name="MuseS-A1B2-GYRO", stype="GYRO", source_id="muses-a1b2-gyro", n_channels=3
    )
    other = SyntheticStreamInfo(name="Markers", stype="Markers", source_id="markers-1", n_channels=1)

    assert muse_aux_kind(acc) == "acc"
    assert muse_aux_kind(gyro) == "gyro"
    assert muse_aux_kind(eeg) is None
    assert muse_aux_kind(other) is None

    eegs = discover_muse_eeg_streams([eeg, acc, gyro, other])
    assert len(eegs) == 1
    aux = discover_muse_aux_streams([eeg, acc, gyro, other], eegs)
    assert [(a.kind, a.parent_stream_id) for a in aux] == [
        ("acc", eegs[0].stream_id),
        ("gyro", eegs[0].stream_id),
    ]
    # EEG-only case returns empty aux list cleanly
    assert discover_muse_aux_streams([eeg], eegs) == []


# ------------------------------------------------------------------ DSP latency budget (<200 ms)


def test_dsp_per_window_latency_well_under_200ms() -> None:
    sfreq = 256.0
    buf = _sine_window(10.0, amp_uv=35.0, sfreq=sfreq, duration_sec=2.0)
    acc = np.tile(np.array([0.0, 0.0, 1.0]), (52, 1))
    gyro = np.zeros((52, 3))
    cal = BaselineCalibrator()
    cal.start(now=0.0, eyes_open_sec=1.0, eyes_closed_sec=1.0)

    # Warmup one call, then measure 20 consecutive windows.
    analyze_eeg_window(buf, sfreq, acc=acc, gyro=gyro, calibrator=cal, now=0.1)
    times_ms: list[float] = []
    for i in range(20):
        t0 = time.perf_counter()
        analyze_eeg_window(buf, sfreq, acc=acc, gyro=gyro, calibrator=cal, now=0.2 + i * 0.15)
        times_ms.append((time.perf_counter() - t0) * 1000.0)

    max_ms = max(times_ms)
    assert max_ms < 200.0, f"DSP window exceeded 200 ms budget: max={max_ms:.2f} ms"


# ------------------------------------------------------------------ live hub WS + HTTP calibration + UI


async def test_hub_emits_mindfulness_without_raw_eeg_and_calibration_http() -> None:
    cfg = HubConfig(
        host="127.0.0.1",
        ws_port=_free_port(),
        http_port=_free_port(),
        synth_streams=1,
    )
    async with running_hub(cfg):
        async with websockets.connect(f"ws://127.0.0.1:{cfg.ws_port}") as ws:
            env = await _recv_envelope(ws)
        validate_envelope(env, allow_raw=False)
        assert "raw_eeg" not in env["features"]
        assert "mindfulness" in env
        assert "raw_eeg" not in env["mindfulness"]
        assert len(env["mindfulness"]["spectrogram"]["bins"]) == 30

        # GET /calibration
        status, hdrs, body = await _raw(cfg.http_port, "GET", "/calibration")
        assert status == 200
        _assert_security_headers(hdrs, "/calibration")
        data = json.loads(body)
        assert env["stream_id"] in data["streams"]
        assert data["streams"][env["stream_id"]]["phase"] == "idle"

        # POST /calibration/start with invalid bounds -> 400
        status, hdrs, _ = await _raw(
            cfg.http_port,
            "POST",
            "/calibration/start",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"stream_id": env["stream_id"], "eyes_open_sec": -5}),
        )
        assert status == 400
        _assert_security_headers(hdrs, "/calibration/start 400")

        # POST /calibration/start valid -> 200
        status, hdrs, body = await _raw(
            cfg.http_port,
            "POST",
            "/calibration/start",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"stream_id": env["stream_id"], "eyes_open_sec": 5, "eyes_closed_sec": 5}),
        )
        assert status == 200
        _assert_security_headers(hdrs, "/calibration/start")
        started = json.loads(body)
        assert started["calibration"]["phase"] == "eyes_open"

        # POST /calibration/cancel -> 200 idle
        status, hdrs, body = await _raw(
            cfg.http_port,
            "POST",
            "/calibration/cancel",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"stream_id": env["stream_id"]}),
        )
        assert status == 200
        _assert_security_headers(hdrs, "/calibration/cancel")
        assert json.loads(body)["calibration"]["phase"] == "idle"


def test_ui_html_contains_head_ring_spectrogram_and_calibration_controls() -> None:
    html = (Path(str(UI_DIR)) / "index.html").read_text(encoding="utf-8")
    assert 'id="head-ring"' in html
    for ch in ("ch-TP9", "ch-AF7", "ch-AF8", "ch-TP10"):
        assert f'id="{ch}"' in html
    assert '<canvas id="spectrogram"' in html
    assert 'id="cal-start"' in html
    assert 'id="cal-cancel"' in html
    assert 'id="m-iaf"' in html
    assert 'id="m-faa"' in html
    assert 'id="m-entropy"' in html
    assert 'id="m-zscores"' in html


def test_synth_mindfulness_envelope_validates() -> None:
    state = synth_mindfulness_state(1.25, stream_index=0).to_dict()
    env = build_envelope(
        stream_id="muse-demo-headset-1",
        session_id="0123456789abcdef",
        session_label="participant-001",
        features={
            "schema": "enthea.muse.features/v1",
            "ts": 1.0,
            "source": "synth",
            "artifact": False,
            "drive_safe": True,
            "quality": {
                "status": "safe",
                "sample_count": 1,
                "required_samples": 1,
                "message": "synthetic dry-run features",
            },
            "bands": {"delta": 0.25, "theta": 0.25, "alpha": 0.3, "beta": 0.2},
            "controls": {"dose": 0.5, "speed": 0.6, "cplx": 0.5, "pulse": 0.4},
        },
        mindfulness=state,
    )
    validate_envelope(env, allow_raw=False)
