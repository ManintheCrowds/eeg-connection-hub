# PURPOSE: Pure-NumPy non-clinical mindfulness DSP: per-channel contact quality, 4-ch EEG +
#          optional ACC/GYRO artifact gating, 2-min eyes-open/eyes-closed baseline calibration
#          with z-scores, IAF, frontal alpha asymmetry, spectral entropy, and server-side
#          spectrogram bins (never raw EEG).
# DEPENDENCIES: numpy, math, time, dataclasses
"""Non-clinical mindfulness DSP and derived-state structures for EEG Connection Hub."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Literal

import numpy as np

from eeg_connection_hub.features import BANDS, EEG_CHANNELS

ContactStatus = Literal["good", "fair", "poor", "off"]
CalibrationPhase = Literal["idle", "eyes_open", "eyes_closed", "complete"]

# Default 2-minute baseline calibration: 60 s eyes open + 60 s eyes closed.
DEFAULT_EYES_OPEN_SEC = 60.0
DEFAULT_EYES_CLOSED_SEC = 60.0

# Spectrogram configuration: 30 server-computed 1 Hz bins covering 1..30 Hz.
SPECTROGRAM_MIN_HZ = 1.0
SPECTROGRAM_MAX_HZ = 30.0
SPECTROGRAM_BIN_HZ = 1.0

# Artifact thresholds (microvolts / dimensionless ratios / IMU units).
FLATLINE_STD_UV = 0.05
CLIP_ABS_UV = 250.0
CLIP_STD_UV = 200.0
BLINK_LOWPASS_UV = 70.0
BLINK_FRONTAL_CORR = 0.50
JAW_HF_RMS_UV = 15.0
JAW_HF_RATIO = 0.45
ACC_MOTION_G = 0.35
GYRO_MOTION_DPS = 35.0

# Z-score safety bounds so constant synthetic signals never divide by zero.
ZSCORE_STD_FLOOR = 1e-3
ZSCORE_CLIP = 6.0


@dataclass(frozen=True)
class ChannelContactQuality:
    """Per-electrode contact quality derived from recent EEG signal statistics."""

    channel: str
    status: ContactStatus
    score: float
    std_uv: float
    max_abs_uv: float
    line_noise_ratio: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "status": self.status,
            "score": round(float(self.score), 4),
            "std_uv": round(float(self.std_uv), 2),
            "max_abs_uv": round(float(self.max_abs_uv), 2),
            "line_noise_ratio": round(float(self.line_noise_ratio), 4),
        }


@dataclass(frozen=True)
class ContactQualitySummary:
    """4-channel contact quality summary for TP9, AF7, AF8, TP10."""

    channels: dict[str, ChannelContactQuality]
    overall_score: float
    overall_status: ContactStatus

    def to_dict(self) -> dict[str, Any]:
        return {
            "channels": {ch: self.channels[ch].to_dict() for ch in EEG_CHANNELS},
            "overall_score": round(float(self.overall_score), 4),
            "overall_status": self.overall_status,
        }


@dataclass(frozen=True)
class ArtifactFlags:
    """Lightweight 4-channel EEG + optional ACC/GYRO artifact gating flags."""

    flatline: bool = False
    clipping: bool = False
    blink: bool = False
    jaw_clench: bool = False
    motion: bool = False
    motion_available: bool = False

    @property
    def any_artifact(self) -> bool:
        return bool(self.flatline or self.clipping or self.blink or self.jaw_clench or self.motion)

    def to_dict(self) -> dict[str, Any]:
        return {
            "flatline": self.flatline,
            "clipping": self.clipping,
            "blink": self.blink,
            "jaw_clench": self.jaw_clench,
            "motion": self.motion,
            "motion_available": self.motion_available,
            "any_artifact": self.any_artifact,
        }


@dataclass(frozen=True)
class MindfulnessCues:
    """Non-clinical mindfulness cues computed purely from derived spectral features."""

    iaf_hz: float | None
    frontal_alpha_asymmetry: float | None
    spectral_entropy: float | None
    calm_ratio: float | None
    focus_ratio: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "iaf_hz": None if self.iaf_hz is None else round(float(self.iaf_hz), 2),
            "frontal_alpha_asymmetry": (
                None
                if self.frontal_alpha_asymmetry is None
                else round(float(self.frontal_alpha_asymmetry), 4)
            ),
            "spectral_entropy": (
                None if self.spectral_entropy is None else round(float(self.spectral_entropy), 4)
            ),
            "calm_ratio": None if self.calm_ratio is None else round(float(self.calm_ratio), 4),
            "focus_ratio": None if self.focus_ratio is None else round(float(self.focus_ratio), 4),
        }


@dataclass(frozen=True)
class SpectrogramSlice:
    """Server-computed non-invertible PSD frequency bins for Canvas2D rendering."""

    freq_min_hz: float
    freq_max_hz: float
    bin_hz: float
    bins: tuple[float, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "freq_min_hz": round(float(self.freq_min_hz), 2),
            "freq_max_hz": round(float(self.freq_max_hz), 2),
            "bin_hz": round(float(self.bin_hz), 2),
            "bins": [round(float(v), 3) for v in self.bins],
        }


@dataclass(frozen=True)
class BaselineZScores:
    """Live z-scores relative to the participant's own EO/EC baseline."""

    calm: float | None = None
    focus: float | None = None
    delta: float | None = None
    theta: float | None = None
    alpha: float | None = None
    beta: float | None = None
    iaf_hz: float | None = None
    frontal_alpha_asymmetry: float | None = None
    spectral_entropy: float | None = None

    def to_dict(self) -> dict[str, float | None]:
        fields = (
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
        return {
            k: (None if getattr(self, k) is None else round(float(getattr(self, k)), 3))
            for k in fields
        }


@dataclass(frozen=True)
class CalibrationStatus:
    """Snapshot of the 2-minute eyes-open / eyes-closed baseline calibration flow."""

    phase: CalibrationPhase
    eyes_open_sec: float
    eyes_closed_sec: float
    elapsed_sec: float
    remaining_sec: float
    progress: float
    eyes_open_samples: int
    eyes_closed_samples: int
    artifact_skipped: int
    baseline_ready: bool
    eyes_open_alpha_mean: float | None = None
    eyes_closed_alpha_mean: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "eyes_open_sec": round(float(self.eyes_open_sec), 2),
            "eyes_closed_sec": round(float(self.eyes_closed_sec), 2),
            "elapsed_sec": round(float(self.elapsed_sec), 2),
            "remaining_sec": round(float(self.remaining_sec), 2),
            "progress": round(float(self.progress), 4),
            "eyes_open_samples": int(self.eyes_open_samples),
            "eyes_closed_samples": int(self.eyes_closed_samples),
            "artifact_skipped": int(self.artifact_skipped),
            "baseline_ready": bool(self.baseline_ready),
            "eyes_open_alpha_mean": (
                None if self.eyes_open_alpha_mean is None else round(float(self.eyes_open_alpha_mean), 4)
            ),
            "eyes_closed_alpha_mean": (
                None if self.eyes_closed_alpha_mean is None else round(float(self.eyes_closed_alpha_mean), 4)
            ),
        }


@dataclass(frozen=True)
class MindfulnessState:
    """Derived non-clinical mindfulness state attached to a hub envelope (never raw EEG)."""

    schema: str
    contact_quality: ContactQualitySummary
    artifacts: ArtifactFlags
    cues: MindfulnessCues
    spectrogram: SpectrogramSlice
    calibration: CalibrationStatus
    z_scores: BaselineZScores | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "contact_quality": self.contact_quality.to_dict(),
            "artifacts": self.artifacts.to_dict(),
            "cues": self.cues.to_dict(),
            "spectrogram": self.spectrogram.to_dict(),
            "calibration": self.calibration.to_dict(),
            "z_scores": None if self.z_scores is None else self.z_scores.to_dict(),
        }


# ------------------------------------------------------------------ spectral helpers


def compute_welch_psd(x: np.ndarray, sfreq: float) -> tuple[np.ndarray, np.ndarray]:
    """Compute one-sided Hann-windowed Welch PSD (pure NumPy, 50% overlap)."""
    arr = np.asarray(x, dtype=np.float64)
    n = arr.size
    if n < 32 or sfreq <= 0:
        return np.empty(0, dtype=np.float64), np.empty(0, dtype=np.float64)

    # Use 256-sample segments (~1 s at 256 Hz) when available; else full window.
    seg_len = min(n, max(64, int(round(sfreq))))
    if seg_len > n:
        seg_len = n
    step = max(1, seg_len // 2)
    window = np.hanning(seg_len)
    win_norm = float(np.sum(window**2)) + 1e-12

    starts = range(0, n - seg_len + 1, step)
    acc: np.ndarray | None = None
    count = 0
    for start in starts:
        seg = arr[start : start + seg_len]
        seg = (seg - np.mean(seg)) * window
        power = (np.abs(np.fft.rfft(seg)) ** 2) / (sfreq * win_norm)
        if acc is None:
            acc = power
        else:
            acc = acc + power
        count += 1
    assert acc is not None and count > 0
    psd = acc / count
    freqs = np.fft.rfftfreq(seg_len, d=1.0 / sfreq)
    return freqs, psd


def _band_power_from_psd(freqs: np.ndarray, psd: np.ndarray, fmin: float, fmax: float) -> float:
    if freqs.size == 0 or psd.size == 0:
        return 0.0
    mask = (freqs >= fmin) & (freqs <= fmax)
    if not np.any(mask):
        return 0.0
    return float(np.mean(psd[mask]))


def _band_integral_from_psd(freqs: np.ndarray, psd: np.ndarray, fmin: float, fmax: float) -> float:
    if freqs.size < 2 or psd.size < 2:
        return 0.0
    mask = (freqs >= fmin) & (freqs <= fmax)
    if not np.any(mask):
        return 0.0
    df = float(freqs[1] - freqs[0])
    return float(np.sum(psd[mask]) * df)


# ------------------------------------------------------------------ contact quality


def _overall_contact_status(statuses: list[ContactStatus]) -> ContactStatus:
    good_count = sum(1 for s in statuses if s == "good")
    usable_count = sum(1 for s in statuses if s in ("good", "fair"))
    if good_count >= 3 and usable_count == 4:
        return "good"
    if usable_count >= 2:
        return "fair"
    if usable_count >= 1:
        return "poor"
    return "off"


def compute_contact_quality(buf: np.ndarray, sfreq: float) -> ContactQualitySummary:
    """Estimate per-channel contact quality for TP9, AF7, AF8, TP10."""
    if buf.ndim != 2 or buf.shape[1] != len(EEG_CHANNELS):
        raise ValueError("EEG buffer must have shape (n_samples, 4)")

    n = buf.shape[0]
    recent = buf[-min(max(64, int(round(sfreq))), n) :, :] if n > 0 else buf
    per_ch: dict[str, ChannelContactQuality] = {}
    scores: list[float] = []
    statuses: list[ContactStatus] = []

    for idx, ch in enumerate(EEG_CHANNELS):
        if n < 32:
            q = ChannelContactQuality(
                channel=ch,
                status="off",
                score=0.0,
                std_uv=0.0,
                max_abs_uv=0.0,
                line_noise_ratio=0.0,
            )
        else:
            col = recent[:, idx]
            std_uv = float(np.std(col))
            max_abs_uv = float(np.max(np.abs(col)))
            freqs, psd = compute_welch_psd(col, sfreq)
            total_p = _band_integral_from_psd(freqs, psd, 1.0, min(65.0, sfreq * 0.49)) + 1e-12
            line_50 = _band_integral_from_psd(freqs, psd, 48.0, 52.0)
            line_60 = _band_integral_from_psd(freqs, psd, 58.0, 62.0)
            line_ratio = float(np.clip((line_50 + line_60) / total_p, 0.0, 1.0))

            if std_uv < FLATLINE_STD_UV or std_uv > CLIP_STD_UV or max_abs_uv > CLIP_ABS_UV:
                status: ContactStatus = "off"
                score = 0.0
            elif std_uv > 100.0 or max_abs_uv > 175.0 or line_ratio > 0.65:
                status = "poor"
                score = 0.25
            elif std_uv > 60.0 or max_abs_uv > 120.0 or line_ratio > 0.45:
                status = "fair"
                score = 0.65
            else:
                status = "good"
                # Smoothly reward lower line-noise within the clean range [0.85..1.0].
                score = float(np.clip(1.0 - 0.3 * line_ratio, 0.85, 1.0))

            q = ChannelContactQuality(
                channel=ch,
                status=status,
                score=score,
                std_uv=std_uv,
                max_abs_uv=max_abs_uv,
                line_noise_ratio=line_ratio,
            )

        per_ch[ch] = q
        scores.append(q.score)
        statuses.append(q.status)

    overall_score = float(np.mean(scores)) if scores else 0.0
    return ContactQualitySummary(
        channels=per_ch,
        overall_score=overall_score,
        overall_status=_overall_contact_status(statuses),
    )


# ------------------------------------------------------------------ artifact gating


def _lowpass_fft(x: np.ndarray, sfreq: float, cutoff_hz: float) -> np.ndarray:
    """Zero-phase brick-wall FFT low-pass filter on a demeaned 1D segment."""
    xm = x - np.mean(x)
    spec = np.fft.rfft(xm)
    freqs = np.fft.rfftfreq(xm.size, d=1.0 / sfreq)
    spec[freqs > cutoff_hz] = 0.0
    return np.fft.irfft(spec, n=xm.size)


def _detect_blink(buf: np.ndarray, sfreq: float) -> bool:
    """Detect AF7/AF8 frontal ocular blink deflections (correlated <4 Hz spikes)."""
    if buf.shape[0] < 32 or sfreq <= 0:
        return False
    win = buf[-min(buf.shape[0], int(round(sfreq * 1.5))) :, :]
    af7 = win[:, 1]
    af8 = win[:, 2]
    lp7 = _lowpass_fft(af7, sfreq, 4.0)
    lp8 = _lowpass_fft(af8, sfreq, 4.0)
    peak7 = float(np.max(np.abs(lp7 - np.median(lp7))))
    peak8 = float(np.max(np.abs(lp8 - np.median(lp8))))
    if peak7 < BLINK_LOWPASS_UV or peak8 < BLINK_LOWPASS_UV:
        return False
    std7 = float(np.std(lp7))
    std8 = float(np.std(lp8))
    if std7 < 1e-6 or std8 < 1e-6:
        return False
    corr = float(np.corrcoef(lp7, lp8)[0, 1])
    return bool(np.isfinite(corr) and corr >= BLINK_FRONTAL_CORR)


def _detect_jaw_clench(buf: np.ndarray, sfreq: float) -> bool:
    """Detect TP9/TP10 temporal high-frequency EMG bursts (25-55 Hz)."""
    if buf.shape[0] < 32 or sfreq <= 55.0:
        return False
    win = buf[-min(buf.shape[0], int(round(sfreq))) :, :]
    hf_hi = min(55.0, sfreq * 0.48)
    for ch_idx in (0, 3):  # TP9, TP10
        col = win[:, ch_idx]
        freqs, psd = compute_welch_psd(col, sfreq)
        if freqs.size == 0:
            continue
        hf_power = _band_integral_from_psd(freqs, psd, 25.0, hf_hi)
        total_power = _band_integral_from_psd(freqs, psd, 1.0, hf_hi) + 1e-12
        hf_rms = math.sqrt(max(0.0, hf_power))
        hf_ratio = hf_power / total_power
        if hf_rms >= JAW_HF_RMS_UV and hf_ratio >= JAW_HF_RATIO:
            return True
    return False


def _detect_imu_motion(
    acc: np.ndarray | None,
    gyro: np.ndarray | None,
) -> tuple[bool, bool]:
    """Optional ACC/GYRO motion gating; returns (motion_detected, motion_available)."""
    available = False
    detected = False

    if acc is not None:
        arr = np.asarray(acc, dtype=np.float64)
        if arr.ndim == 2 and arr.shape[1] >= 3 and arr.shape[0] >= 1 and np.all(np.isfinite(arr[:, :3])):
            available = True
            mag = np.linalg.norm(arr[:, :3], axis=1)
            med = float(np.median(mag))
            # Support both Muse g-units (~1.0 g at rest) and m/s^2 (~9.81 m/s^2 at rest).
            scale = 9.81 if med > 4.0 else 1.0
            dev_from_med = float(np.max(np.abs(mag - med))) / scale
            dev_from_g = float(np.max(np.abs(mag / scale - 1.0)))
            if dev_from_med > ACC_MOTION_G or dev_from_g > ACC_MOTION_G:
                detected = True

    if gyro is not None:
        arr = np.asarray(gyro, dtype=np.float64)
        if arr.ndim == 2 and arr.shape[1] >= 3 and arr.shape[0] >= 1 and np.all(np.isfinite(arr[:, :3])):
            available = True
            rate = np.linalg.norm(arr[:, :3], axis=1)
            if float(np.max(rate)) > GYRO_MOTION_DPS:
                detected = True

    return detected, available


def detect_artifacts(
    buf: np.ndarray,
    sfreq: float,
    *,
    acc: np.ndarray | None = None,
    gyro: np.ndarray | None = None,
) -> ArtifactFlags:
    """Run lightweight 4-channel EEG + optional ACC/GYRO artifact gating."""
    if buf.ndim != 2 or buf.shape[1] != len(EEG_CHANNELS):
        raise ValueError("EEG buffer must have shape (n_samples, 4)")
    if buf.shape[0] == 0:
        motion, motion_available = _detect_imu_motion(acc, gyro)
        return ArtifactFlags(motion=motion, motion_available=motion_available)
    if not np.all(np.isfinite(buf)):
        raise ValueError("EEG buffer must be finite")

    recent = buf[-min(64, buf.shape[0]) :, :]
    ch_std = np.std(recent, axis=0)
    flatline = bool(np.any(ch_std < FLATLINE_STD_UV))
    clipping = bool(np.max(ch_std) > CLIP_STD_UV or np.max(np.abs(recent)) > CLIP_ABS_UV)
    blink = False if (flatline or clipping) else _detect_blink(buf, sfreq)
    jaw_clench = False if (flatline or clipping) else _detect_jaw_clench(buf, sfreq)
    motion, motion_available = _detect_imu_motion(acc, gyro)
    return ArtifactFlags(
        flatline=flatline,
        clipping=clipping,
        blink=blink,
        jaw_clench=jaw_clench,
        motion=motion,
        motion_available=motion_available,
    )


# ------------------------------------------------------------------ mindfulness cues + spectrogram


def compute_mindfulness_cues(buf: np.ndarray, sfreq: float) -> tuple[MindfulnessCues, dict[str, float]]:
    """Compute IAF, frontal alpha asymmetry, spectral entropy, and relative bands."""
    if buf.ndim != 2 or buf.shape[1] != len(EEG_CHANNELS):
        raise ValueError("EEG buffer must have shape (n_samples, 4)")
    if buf.shape[0] < 32 or sfreq <= 0:
        empty_bands = {name: 0.0 for name in BANDS}
        return (
            MindfulnessCues(
                iaf_hz=None,
                frontal_alpha_asymmetry=None,
                spectral_entropy=None,
                calm_ratio=None,
                focus_ratio=None,
            ),
            empty_bands,
        )

    psds: list[np.ndarray] = []
    freqs: np.ndarray | None = None
    for ch in range(buf.shape[1]):
        f, p = compute_welch_psd(buf[:, ch], sfreq)
        if freqs is None:
            freqs = f
        psds.append(p)
    assert freqs is not None and freqs.size > 0

    mean_psd = np.mean(np.vstack(psds), axis=0)

    # Relative band powers (same 4 bands as features.py).
    per_band = {name: _band_power_from_psd(freqs, mean_psd, lo, hi) for name, (lo, hi) in BANDS.items()}
    total_band = sum(per_band.values()) + 1e-12
    rel = {name: val / total_band for name, val in per_band.items()}

    # 1. Individual Alpha Frequency (IAF): spectral center of gravity in [7.5, 13.0] Hz.
    alpha_mask = (freqs >= 7.5) & (freqs <= 13.0)
    iaf_hz: float | None = None
    if np.any(alpha_mask):
        alpha_f = freqs[alpha_mask]
        alpha_p = mean_psd[alpha_mask]
        p_sum = float(np.sum(alpha_p))
        if p_sum > 1e-12:
            iaf_hz = float(np.sum(alpha_f * alpha_p) / p_sum)

    # 2. Frontal alpha asymmetry: log(alpha_AF8) - log(alpha_AF7) (natural log).
    alpha_af7 = _band_power_from_psd(freqs, psds[1], 8.0, 12.0)
    alpha_af8 = _band_power_from_psd(freqs, psds[2], 8.0, 12.0)
    faa: float | None = None
    if alpha_af7 > 1e-12 or alpha_af8 > 1e-12:
        faa = float(math.log(max(alpha_af8, 1e-12)) - math.log(max(alpha_af7, 1e-12)))

    # 3. Spectral entropy: normalized Shannon entropy over [1.0, 30.0] Hz in [0, 1].
    se_mask = (freqs >= 1.0) & (freqs <= 30.0)
    spectral_entropy: float | None = None
    if np.count_nonzero(se_mask) >= 2:
        se_p = np.maximum(mean_psd[se_mask], 0.0)
        se_sum = float(np.sum(se_p))
        if se_sum > 1e-12:
            probs = se_p / se_sum
            nz = probs[probs > 0.0]
            h = -float(np.sum(nz * np.log(nz)))
            spectral_entropy = float(np.clip(h / math.log(probs.size), 0.0, 1.0))

    calm_ratio = float(rel["alpha"] / rel["theta"]) if rel["theta"] > 1e-9 else None
    focus_ratio = float(rel["beta"] / rel["alpha"]) if rel["alpha"] > 1e-9 else None

    return (
        MindfulnessCues(
            iaf_hz=iaf_hz,
            frontal_alpha_asymmetry=faa,
            spectral_entropy=spectral_entropy,
            calm_ratio=calm_ratio,
            focus_ratio=focus_ratio,
        ),
        rel,
    )


def compute_spectrogram_slice(
    buf: np.ndarray,
    sfreq: float,
    *,
    freq_min_hz: float = SPECTROGRAM_MIN_HZ,
    freq_max_hz: float = SPECTROGRAM_MAX_HZ,
    bin_hz: float = SPECTROGRAM_BIN_HZ,
) -> SpectrogramSlice:
    """Compute normalized [0..1] log-power spectrogram bins (channel-averaged, non-invertible)."""
    n_bins = max(1, int(round((freq_max_hz - freq_min_hz) / bin_hz)) + 1)
    if buf.ndim != 2 or buf.shape[1] != len(EEG_CHANNELS) or buf.shape[0] < 32 or sfreq <= 0:
        return SpectrogramSlice(
            freq_min_hz=freq_min_hz,
            freq_max_hz=freq_max_hz,
            bin_hz=bin_hz,
            bins=tuple(0.0 for _ in range(n_bins)),
        )

    psds: list[np.ndarray] = []
    freqs: np.ndarray | None = None
    for ch in range(buf.shape[1]):
        f, p = compute_welch_psd(buf[:, ch], sfreq)
        if freqs is None:
            freqs = f
        psds.append(p)
    assert freqs is not None and freqs.size > 0
    mean_psd = np.mean(np.vstack(psds), axis=0)

    raw_bins: list[float] = []
    half = bin_hz * 0.5
    for i in range(n_bins):
        center = freq_min_hz + i * bin_hz
        mask = (freqs >= center - half) & (freqs <= center + half)
        if np.any(mask):
            val = float(np.mean(mean_psd[mask]))
        else:
            idx = int(np.argmin(np.abs(freqs - center)))
            val = float(mean_psd[idx])
        raw_bins.append(max(0.0, val))

    # Convert to relative log-scaled [0..1] over a 40 dB dynamic range relative to slice peak.
    peak = max(raw_bins) if raw_bins else 0.0
    if peak <= 1e-12:
        norm_bins = tuple(0.0 for _ in range(n_bins))
    else:
        floor_db = -40.0
        scaled: list[float] = []
        for v in raw_bins:
            db = 10.0 * math.log10(max(v / peak, 1e-6))
            scaled.append(float(np.clip((db - floor_db) / (-floor_db), 0.0, 1.0)))
        norm_bins = tuple(scaled)

    return SpectrogramSlice(
        freq_min_hz=freq_min_hz,
        freq_max_hz=freq_max_hz,
        bin_hz=bin_hz,
        bins=norm_bins,
    )


# ------------------------------------------------------------------ baseline calibration


_METRIC_KEYS = (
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


@dataclass
class BaselineCalibrator:
    """Per-stream 2-minute eyes-open / eyes-closed baseline calibration state machine."""

    eyes_open_sec: float = DEFAULT_EYES_OPEN_SEC
    eyes_closed_sec: float = DEFAULT_EYES_CLOSED_SEC
    phase: CalibrationPhase = "idle"
    _started_at: float | None = None
    _eo_samples: dict[str, list[float]] = field(
        default_factory=lambda: {k: [] for k in _METRIC_KEYS}
    )
    _ec_samples: dict[str, list[float]] = field(
        default_factory=lambda: {k: [] for k in _METRIC_KEYS}
    )
    _eo_count: int = 0
    _ec_count: int = 0
    _artifact_skipped: int = 0
    _baseline_stats: dict[str, tuple[float, float]] = field(default_factory=dict)
    _eo_alpha_mean: float | None = None
    _ec_alpha_mean: float | None = None

    def start(
        self,
        *,
        now: float | None = None,
        eyes_open_sec: float | None = None,
        eyes_closed_sec: float | None = None,
    ) -> CalibrationStatus:
        """Start a fresh eyes-open -> eyes-closed baseline calibration."""
        if eyes_open_sec is not None:
            if eyes_open_sec <= 0 or eyes_open_sec > 600:
                raise ValueError("eyes_open_sec must be in (0, 600]")
            self.eyes_open_sec = float(eyes_open_sec)
        if eyes_closed_sec is not None:
            if eyes_closed_sec <= 0 or eyes_closed_sec > 600:
                raise ValueError("eyes_closed_sec must be in (0, 600]")
            self.eyes_closed_sec = float(eyes_closed_sec)

        t = time.monotonic() if now is None else float(now)
        self.phase = "eyes_open"
        self._started_at = t
        self._eo_samples = {k: [] for k in _METRIC_KEYS}
        self._ec_samples = {k: [] for k in _METRIC_KEYS}
        self._eo_count = 0
        self._ec_count = 0
        self._artifact_skipped = 0
        self._baseline_stats = {}
        self._eo_alpha_mean = None
        self._ec_alpha_mean = None
        return self.status(now=t)

    def cancel(self) -> CalibrationStatus:
        """Reset calibration to idle and discard any incomplete/completed baseline."""
        self.phase = "idle"
        self._started_at = None
        self._eo_samples = {k: [] for k in _METRIC_KEYS}
        self._ec_samples = {k: [] for k in _METRIC_KEYS}
        self._eo_count = 0
        self._ec_count = 0
        self._artifact_skipped = 0
        self._baseline_stats = {}
        self._eo_alpha_mean = None
        self._ec_alpha_mean = None
        return self.status()

    def _advance_phase(self, now: float) -> None:
        if self.phase in ("idle", "complete") or self._started_at is None:
            return
        elapsed = max(0.0, now - self._started_at)
        total = self.eyes_open_sec + self.eyes_closed_sec
        if elapsed >= total:
            self._finalize()
            self.phase = "complete"
        elif elapsed >= self.eyes_open_sec:
            self.phase = "eyes_closed"
        else:
            self.phase = "eyes_open"

    def _finalize(self) -> None:
        stats: dict[str, tuple[float, float]] = {}
        for key in _METRIC_KEYS:
            combined = self._eo_samples[key] + self._ec_samples[key]
            if combined:
                arr = np.asarray(combined, dtype=np.float64)
                mean = float(np.mean(arr))
                std = float(np.std(arr))
                stats[key] = (mean, max(std, ZSCORE_STD_FLOOR))
        self._baseline_stats = stats
        if self._eo_samples["alpha"]:
            self._eo_alpha_mean = float(np.mean(self._eo_samples["alpha"]))
        if self._ec_samples["alpha"]:
            self._ec_alpha_mean = float(np.mean(self._ec_samples["alpha"]))

    def observe(
        self,
        *,
        bands: dict[str, float],
        cues: MindfulnessCues,
        artifact: bool,
        now: float | None = None,
    ) -> tuple[CalibrationStatus, BaselineZScores | None]:
        """Advance calibration with one frame and return (status, z_scores)."""
        t = time.monotonic() if now is None else float(now)
        self._advance_phase(t)

        values: dict[str, float | None] = {
            "calm": cues.calm_ratio,
            "focus": cues.focus_ratio,
            "delta": bands.get("delta"),
            "theta": bands.get("theta"),
            "alpha": bands.get("alpha"),
            "beta": bands.get("beta"),
            "iaf_hz": cues.iaf_hz,
            "frontal_alpha_asymmetry": cues.frontal_alpha_asymmetry,
            "spectral_entropy": cues.spectral_entropy,
        }

        if self.phase in ("eyes_open", "eyes_closed"):
            if artifact:
                self._artifact_skipped += 1
            else:
                bucket = self._eo_samples if self.phase == "eyes_open" else self._ec_samples
                for key, val in values.items():
                    if val is not None and math.isfinite(val):
                        bucket[key].append(float(val))
                if self.phase == "eyes_open":
                    self._eo_count += 1
                else:
                    self._ec_count += 1

        z_scores = self.compute_z_scores(values) if self.phase == "complete" else None
        return self.status(now=t), z_scores

    def compute_z_scores(self, values: dict[str, float | None]) -> BaselineZScores | None:
        if not self._baseline_stats:
            return None
        out: dict[str, float | None] = {}
        for key in _METRIC_KEYS:
            val = values.get(key)
            stat = self._baseline_stats.get(key)
            if val is None or stat is None or not math.isfinite(val):
                out[key] = None
            else:
                mean, std = stat
                z = (float(val) - mean) / max(std, ZSCORE_STD_FLOOR)
                out[key] = float(np.clip(z, -ZSCORE_CLIP, ZSCORE_CLIP))
        return BaselineZScores(**out)

    def status(self, *, now: float | None = None) -> CalibrationStatus:
        t = time.monotonic() if now is None else float(now)
        self._advance_phase(t)
        total = self.eyes_open_sec + self.eyes_closed_sec
        if self.phase == "idle" or self._started_at is None:
            elapsed = 0.0
            remaining = total
            progress = 0.0
        elif self.phase == "complete":
            elapsed = total
            remaining = 0.0
            progress = 1.0
        else:
            elapsed = min(total, max(0.0, t - self._started_at))
            remaining = max(0.0, total - elapsed)
            progress = float(np.clip(elapsed / total, 0.0, 1.0)) if total > 0 else 1.0

        return CalibrationStatus(
            phase=self.phase,
            eyes_open_sec=self.eyes_open_sec,
            eyes_closed_sec=self.eyes_closed_sec,
            elapsed_sec=elapsed,
            remaining_sec=remaining,
            progress=progress,
            eyes_open_samples=self._eo_count,
            eyes_closed_samples=self._ec_count,
            artifact_skipped=self._artifact_skipped,
            baseline_ready=bool(self.phase == "complete" and self._baseline_stats),
            eyes_open_alpha_mean=self._eo_alpha_mean,
            eyes_closed_alpha_mean=self._ec_alpha_mean,
        )


# ------------------------------------------------------------------ top-level analysis


def analyze_eeg_window(
    buf: np.ndarray,
    sfreq: float,
    *,
    acc: np.ndarray | None = None,
    gyro: np.ndarray | None = None,
    calibrator: BaselineCalibrator | None = None,
    now: float | None = None,
) -> MindfulnessState:
    """Compute full derived mindfulness state for a 4-channel EEG window (never raw EEG)."""
    contact = compute_contact_quality(buf, sfreq)
    artifacts = detect_artifacts(buf, sfreq, acc=acc, gyro=gyro)
    cues, rel_bands = compute_mindfulness_cues(buf, sfreq)
    spectrogram = compute_spectrogram_slice(buf, sfreq)

    if calibrator is not None:
        cal_status, z_scores = calibrator.observe(
            bands=rel_bands,
            cues=cues,
            artifact=artifacts.any_artifact,
            now=now,
        )
    else:
        cal_status = BaselineCalibrator().status(now=now)
        z_scores = None

    return MindfulnessState(
        schema="eeg-connection-hub.mindfulness/v1",
        contact_quality=contact,
        artifacts=artifacts,
        cues=cues,
        spectrogram=spectrogram,
        calibration=cal_status,
        z_scores=z_scores,
    )


def warming_mindfulness_state(
    *,
    calibrator: BaselineCalibrator | None = None,
    now: float | None = None,
) -> MindfulnessState:
    """Non-driving mindfulness state while a live stream is warming or offline."""
    empty_buf = np.empty((0, len(EEG_CHANNELS)), dtype=np.float64)
    contact = compute_contact_quality(empty_buf, 256.0)
    artifacts = ArtifactFlags()
    cues = MindfulnessCues(
        iaf_hz=None,
        frontal_alpha_asymmetry=None,
        spectral_entropy=None,
        calm_ratio=None,
        focus_ratio=None,
    )
    spectrogram = compute_spectrogram_slice(empty_buf, 256.0)
    cal_status = (calibrator or BaselineCalibrator()).status(now=now)
    return MindfulnessState(
        schema="eeg-connection-hub.mindfulness/v1",
        contact_quality=contact,
        artifacts=artifacts,
        cues=cues,
        spectrogram=spectrogram,
        calibration=cal_status,
        z_scores=None,
    )


def synth_mindfulness_state(
    t: float,
    *,
    stream_index: int = 0,
    bands: dict[str, float] | None = None,
    calibrator: BaselineCalibrator | None = None,
    now: float | None = None,
) -> MindfulnessState:
    """Deterministic non-clinical synthetic mindfulness state for --synth dry-run mode."""
    phase = stream_index * 1.7
    if bands is None:
        alpha = 0.35 + 0.25 * (0.5 + 0.5 * math.sin(t * 0.4 + phase))
        theta = 0.20 + 0.10 * (0.5 + 0.5 * math.sin(t * 0.15 + 1.0 + phase))
        beta = 0.15 + 0.08 * (0.5 + 0.5 * math.sin(t * 0.9 + phase))
        delta = max(0.05, 1.0 - alpha - theta - beta)
        total = alpha + theta + beta + delta
        bands = {
            "delta": delta / total,
            "theta": theta / total,
            "alpha": alpha / total,
            "beta": beta / total,
        }

    channels = {
        ch: ChannelContactQuality(
            channel=ch,
            status="good",
            score=round(0.92 + 0.05 * math.sin(t * 0.2 + i + phase), 4),
            std_uv=round(24.0 + 3.0 * math.sin(t * 0.3 + i), 2),
            max_abs_uv=round(68.0 + 8.0 * math.sin(t * 0.3 + i), 2),
            line_noise_ratio=0.04,
        )
        for i, ch in enumerate(EEG_CHANNELS)
    }
    contact = ContactQualitySummary(
        channels=channels,
        overall_score=float(np.mean([c.score for c in channels.values()])),
        overall_status="good",
    )
    artifacts = ArtifactFlags(motion_available=False)

    iaf = 10.0 + 0.5 * math.sin(t * 0.25 + phase)
    faa = 0.08 * math.sin(t * 0.3 + phase)
    se = float(np.clip(0.62 - 0.12 * math.sin(t * 0.4 + phase), 0.1, 0.95))
    calm = float(bands["alpha"] / bands["theta"]) if bands["theta"] > 1e-9 else None
    focus = float(bands["beta"] / bands["alpha"]) if bands["alpha"] > 1e-9 else None
    cues = MindfulnessCues(
        iaf_hz=iaf,
        frontal_alpha_asymmetry=faa,
        spectral_entropy=se,
        calm_ratio=calm,
        focus_ratio=focus,
    )

    # Synthetic 1..30 Hz spectrogram slice with a gentle alpha peak around IAF.
    n_bins = int(round((SPECTROGRAM_MAX_HZ - SPECTROGRAM_MIN_HZ) / SPECTROGRAM_BIN_HZ)) + 1
    bins: list[float] = []
    for i in range(n_bins):
        f = SPECTROGRAM_MIN_HZ + i * SPECTROGRAM_BIN_HZ
        alpha_bump = 0.75 * math.exp(-0.5 * ((f - iaf) / 1.8) ** 2) * (0.6 + 0.8 * bands["alpha"])
        theta_bump = 0.45 * math.exp(-0.5 * ((f - 6.0) / 1.6) ** 2) * (0.6 + 0.8 * bands["theta"])
        beta_bump = 0.35 * math.exp(-0.5 * ((f - 18.0) / 4.5) ** 2) * (0.5 + 0.9 * bands["beta"])
        pink = 0.22 / (1.0 + 0.08 * f)
        bins.append(float(np.clip(pink + alpha_bump + theta_bump + beta_bump, 0.0, 1.0)))

    spectrogram = SpectrogramSlice(
        freq_min_hz=SPECTROGRAM_MIN_HZ,
        freq_max_hz=SPECTROGRAM_MAX_HZ,
        bin_hz=SPECTROGRAM_BIN_HZ,
        bins=tuple(bins),
    )

    if calibrator is not None:
        cal_status, z_scores = calibrator.observe(
            bands=bands,
            cues=cues,
            artifact=False,
            now=now,
        )
    else:
        cal_status = BaselineCalibrator().status(now=now)
        z_scores = None

    return MindfulnessState(
        schema="eeg-connection-hub.mindfulness/v1",
        contact_quality=contact,
        artifacts=artifacts,
        cues=cues,
        spectrogram=spectrogram,
        calibration=cal_status,
        z_scores=z_scores,
    )
