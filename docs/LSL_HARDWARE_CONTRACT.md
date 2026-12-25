# DIY Headband & Muse LSL Hardware Contract

This document defines the Lab Streaming Layer (LSL) wire contract consumed by `eeg-connection-hub`.
Any publisher that satisfies this contract — commercial Muse bridges (`BlueMuse`, `muselsl`) or a
custom DIY 4-channel ADS1299 headband — drops into `eeg-connection-hub` with zero hub code changes.

> **Non-clinical, local-only scope:** `eeg-connection-hub` computes personal mindfulness and
> passive-BCI research cues on loopback/LAN hardware you control. It is **not** a medical device,
> is not cleared for clinical or diagnostic use, and never phones home. See
> [PRIVACY.md](../PRIVACY.md) and [SECURITY.md](../SECURITY.md).

## 1. LSL Outlets, Names, Types, and Sampling Rates

| Outlet | Required? | LSL `name` match rule | LSL `type` | Channels & Labels | Nominal Rate | Units |
|--------|-----------|----------------------|------------|-------------------|--------------|-------|
| **EEG** | **Required** | Contains `muse` (case-insensitive) and `name` or `type` contains `eeg` (e.g. `Muse-DIY-ADS1299-EEG`) | `EEG` | 4 required: `TP9`, `AF7`, `AF8`, `TP10` (optional 5th `Right AUX` ignored) | **`256 Hz`** | microvolts (`µV`) |
| **ACC** | Optional | Contains `muse` and `name` or `type` contains `acc` (e.g. `Muse-DIY-ADS1299-ACC`) | `ACC` | 3: `X`, `Y`, `Z` | **`52 Hz`** | gravity (`g`) |
| **GYRO** | Optional | Contains `muse` and `name` or `type` contains `gyro` (e.g. `Muse-DIY-ADS1299-GYRO`) | `GYRO` | 3: `X`, `Y`, `Z` | **`52 Hz`** | degrees/sec (`deg/s`) |
| **PPG** | Optional | Contains `muse` and `name` or `type` contains `ppg` (e.g. `Muse-DIY-ADS1299-PPG`) | `PPG` | 3: `ambient`, `IR`, `red` | **`64 Hz`** | raw ADC counts |

### Discovery and Multi-Stream Pairing

The hub's discovery rules live in `src/eeg_connection_hub/lsl_discovery.py`:

- **Stable `stream_id`:** Derived from `source_id` when non-empty (`muse-<slug>`), otherwise a
  SHA-256 prefix of `name|type`. Always set a unique, stable `source_id` per headset.
- **Auxiliary IMU/PPG pairing:** `_device_key()` normalizes `source_id` (or `name`) by stripping a
  trailing `-eeg`, `-acc`, `-gyro`, or `-ppg` suffix (also accepts `_` or spaces). Use matching
  prefixes so multi-headset setups pair deterministically, for example:
  - EEG: `source_id="muse-diy-ads1299-01-eeg"`
  - ACC: `source_id="muse-diy-ads1299-01-acc"`
  - GYRO: `source_id="muse-diy-ads1299-01-gyro"`
  - PPG: `source_id="muse-diy-ads1299-01-ppg"`
- **When optional outlets are absent:**
  - If neither `ACC` nor `GYRO` is present, the hub runs cleanly with
    `artifacts.motion_available = false` and `artifacts.motion = false`.
  - `PPG` (`64 Hz`) is reserved for future optional HRV/pulse cues and is safely ignored when absent.

### EEG Channel Label Validation

`build_channel_mapping()` in `src/eeg_connection_hub/stream_mapping.py` enforces:

1. Finite `nominal_srate > 60.0 Hz` (strictly above Nyquist for the 1–30 Hz EEG bands; **`256 Hz`**
   is the canonical contract rate so 50/60 Hz line-noise ratios and 30–50 Hz jaw-clench EMG ratios
   match the thresholds calibrated in `mindfulness_dsp.py`).
2. Channel metadata labels under `<desc><channels><channel><label>` must match `channel_count`
   with no duplicate labels.
3. All four canonical electrodes — **`TP9`**, **`AF7`**, **`AF8`**, **`TP10`** (case-insensitive) —
   must be present. Any channel ordering is accepted; the hub remaps columns to
   `("TP9", "AF7", "AF8", "TP10")`.

## 2. LSL Monotonic-Clock Timestamps (Critical)

All sample timestamps **must** be stamped on the **LSL monotonic clock** (`pylsl.local_clock()` /
`lsl_local_clock()`), **never** Unix epoch wall time (`time.time()`).

- **`muselsl` requirement:** Always pass `--lsltime`:
  ```bash
  muselsl stream --lsltime
  ```
  Without `--lsltime`, `muselsl` emits Unix epoch timestamps (~1.7×10⁹ s), which are far ahead of
  `pylsl.local_clock()` (local monotonic uptime seconds) and are immediately rejected by the hub.
- **Hub enforcement (`validate_lsl_chunk_timestamps()` in `src/eeg_connection_hub/stream_mapping.py`
  and `hub_server.py`):**
  - `len(timestamps) == sample_count` and `sample_count > 0`
  - All timestamps finite (`np.isfinite`)
  - Ordered within a `50 ms` backward-jitter tolerance (`np.diff(timestamps) >= -0.05`,
    `MAX_TIMESTAMP_BACKWARD_JITTER_SEC = 0.05`). BLE bridges such as BlueMuse deliver
    `12`-sample packets (`~46.9 ms` at `256 Hz`) and back-calculate per-packet timestamps, which
    can step backward by a few ms up to about one packet at packet boundaries. Those small
    backward steps are tolerated and counted (rate-limited debug log), not treated as errors.
    A backward step larger than `50 ms` is still rejected (`ValueError("LSL sample timestamps must be ordered")`).
  - Staleness and future skew use the newest timestamp in the chunk (`max(timestamps)`), so a
    tiny trailing backward jitter does not misreport staleness.
  - **Unix-epoch fallback:** If the reference LSL clock is monotonic uptime (`now < 1e9`) and the
    chunk timestamps look like Unix epoch seconds (`latest > 1e9` and closer to `time.time()`
    than to `now`), the hub checks the `1.0 s` stale and `0.25 s` future limits against
    `time.time()` instead. This lets sources that stamp wall-clock time (for example BlueMuse's
    default) work without reconfiguration. Genuinely stale or future wall-clock chunks, backward
    steps `> 50 ms`, non-finite values, and count mismatches are still rejected. The fallback is
    logged once per stream. Without a wall-clock reference, Unix-epoch timestamps against an LSL
    monotonic clock are still rejected as future.
  - **Future-skew rejection (`> 0.25 s`):** Chunks with `latest - local_clock() > 0.25`
    (`MAX_TIMESTAMP_FUTURE_SKEW_SEC = 0.25`) are rejected (`ValueError("future LSL sample timestamps")`).
  - **Stale-sample rejection (`> 1.0 s`):** Chunks with `local_clock() - latest > 1.0`
    (`MAX_TIMESTAMP_AGE_SEC = 1.0`) are rejected (`ValueError("stale LSL sample timestamps")`).
  - A rejected chunk closes and re-queues the inlet with bounded exponential backoff
    (`next_resolve_delay`, 0.5 s to 5.0 s) and marks the stream `error` / stale until valid
    monotonic timestamps resume.

## 3. Packet / Chunk Cadence & Latency Budget

- **Recommended EEG chunk size:** `12–32` samples per LSL chunk (`~47–125 ms` at `256 Hz`).
  The hub drains `pull_chunk(timeout=0.0, max_samples=64)` until empty on each broadcast tick.
- **Warming & analysis window:**
  - Warming threshold: `max(32, ceil(sample_rate * 0.25))` = `64` samples (`0.25 s` at `256 Hz`).
  - Rolling DSP window: `2.0 s` default (`512` samples at `256 Hz`), configurable via `--window-sec`.
  - Feature broadcast cadence: `10 Hz` default (`--feature-hz 10.0`).
- **Deterministic local DSP latency budget:** Strictly `< 200 ms` per window (pure NumPy DSP runs
  in `~1.5–2 ms` per window on typical hardware). Passive-BCI MCP consumers read from a
  non-blocking derived-state snapshot outside the DSP loop so agent I/O never adds DSP jitter.

## 4. Units, Contact Quality, and Artifact Gating Expectations

All EEG values must be scaled to **microvolts (`µV`)** before pushing to LSL. The hub's
non-clinical contact-quality and artifact thresholds (`src/eeg_connection_hub/mindfulness_dsp.py`)
assume microvolt-scaled EEG and SI/g IMU streams:

| Check | Constant | Threshold | Notes for DIY ADS1299 Builders |
|-------|----------|-----------|--------------------------------|
| Flatline / rail-dead | `FLATLINE_STD_UV` | `std < 0.05 µV` | Indicates shorted, unplugged, or powered-down channel |
| Clipping / saturation | `CLIP_ABS_UV` / `CLIP_STD_UV` | `max_abs >= 250 µV` or `std >= 200 µV` | Apply a 0.5–1 Hz DC-blocking high-pass filter before LSL so electrode DC offset does not trip clipping |
| Frontal blink | `BLINK_LOWPASS_UV` / `BLINK_FRONTAL_CORR` | `>= 70 µV` low-pass peak on AF7 & AF8, `corr >= 0.50` | Requires proper polarity & gain calibration across AF7/AF8 |
| Temporal jaw clench | `JAW_HF_RMS_UV` / `JAW_HF_RATIO` | 30–50 Hz RMS `>= 15 µV` & HF ratio `>= 0.45` on TP9/TP10 | Requires `>= 128 Hz` (canonical `256 Hz`) and anti-aliasing cutoff `>= 55 Hz` |
| ACC motion | `ACC_MOTION_G` | `>= 0.35 g` peak deviation | 3-axis accelerometer in `g` at `52 Hz` |
| GYRO motion | `GYRO_MOTION_DPS` | `>= 35.0 deg/s` peak | 3-axis gyroscope in `deg/s` at `52 Hz` |

**Impedance / contact-quality target:** Aim for `< 50 kΩ` electrode-skin impedance (dry or saline
electrodes), resting peak-to-peak amplitude `< 150 µV`, and mains hum `line_noise_ratio < 0.25`
(50/60 Hz notch or driven-right-leg / bias electrode recommended).

## 5. DIY ADS1299 Headband Drop-In Checklist

1. **Analog front end:** Configure ADS1299 at **`256 SPS`** (`DR = 0b110`), convert 24-bit signed
   codes to `µV` via `code * (Vref / (gain * (2**23 - 1))) * 1e6`, and remove DC offset with a
   high-pass filter (`~0.5 Hz`) before publishing.
2. **Electrode mapping:** Wire and label channels `TP9`, `AF7`, `AF8`, `TP10` in LSL `<desc>`:
   ```python
   from pylsl import StreamInfo, StreamOutlet, local_clock

   info = StreamInfo(
       name="Muse-DIY-ADS1299-EEG",
       type="EEG",
       channel_count=4,
       nominal_srate=256.0,
       channel_format="float32",
       source_id="muse-diy-ads1299-01-eeg",
   )
   chns = info.desc().append_child("channels")
   for label in ("TP9", "AF7", "AF8", "TP10"):
       ch = chns.append_child("channel")
       ch.append_child_value("label", label)
       ch.append_child_value("unit", "microvolts")
       ch.append_child_value("type", "EEG")
   outlet = StreamOutlet(info, chunk_size=16)
   # Always stamp chunks on LSL monotonic clock:
   # outlet.push_chunk(samples_uv, timestamp=local_clock())
   ```
3. **Optional IMU outlet:** Publish 3-channel `ACC` (`52 Hz`, `g`) and `GYRO` (`52 Hz`, `deg/s`)
   with `source_id="muse-diy-ads1299-01-acc"` / `"muse-diy-ads1299-01-gyro"` and `local_clock()`
   timestamps.
4. **Local verification:**
   ```bash
   eeg-hub --host 127.0.0.1
   curl -s http://127.0.0.1:8766/streams
   ```
   Confirm the stream appears with `status: "safe"`, 4 green/fair electrodes in the local UI at
   `http://127.0.0.1:8766/`, and zero timestamp errors in hub logs.
