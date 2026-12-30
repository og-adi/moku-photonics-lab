"""Optimized GUI Lock-In capture with shared circular-roll trough alignment,
zero-based frame math, near-peak trigger (single mode), Adaptive EMA, and lockin_only CSV output."""

import argparse
import csv
import json
import os
import queue
import shutil
import sys
import threading
import time
import traceback
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence, Tuple, TypeVar

import numpy as np
from moku.instruments import LockInAmp, MultiInstrument

SINE_FREQUENCY_HZ = 8_000.0
LOCKIN_FILTER_HZ = 800.0
LOCKIN_FILTER_SLOPE = "18dB"
LOCKIN_PHASE_DEG = 0.0
POLAR_RANGE = "10Vpp"
LOCKIN_MAIN_GAIN_DB = 3.0
INPUT_ATTENUATION = "14dB"
INPUT_COUPLING = "DC"
INPUT_IMPEDANCE = "1MOhm"

# Hardware capture span (100 ms = 2 cycles of a 20 Hz ramp). Display offset is strictly visual.
CAPTURE_SPAN_S = 0.1
CAPTURE_SPAN_MS = CAPTURE_SPAN_S * 1000.0
DEFAULT_DISPLAY_OFFSET_MS = 0.0

SAMPLE_COUNT = 1024
MAX_AVERAGE_FRAMES = 100
MAX_WINDOW_FRAMES = 100
MAX_SAVED_TIMESTAMP_FOLDERS = 100
DEFAULT_WINDOW_WRITE_EVERY = 50
CAPTURE_MODES = ("single", "dual")
DEFAULT_CAPTURE_MODE = "single"
DEFAULT_ISOLATE_FEATURES = True
FEATURE_WINDOW_MS = 36.0

# GUI refresh / smooth transition animation
UI_TICK_MS = 16
SMOOTH_TRANSITION_DURATION_S = 0.28
SMOOTH_TRANSITION_ALPHA = 0.32
PAN_DRAW_INTERVAL_S = 0.016

# Adaptive EMA constants
EMA_ALPHA = 0.25
EMA_FAST_ALPHA = 0.85
EMA_JUMP_SIGMA = 4.0
EMA_MIN_FRAMES_FOR_JUMP = 5
EMA_ADC_BITS = 12
EMA_ADC_RANGE_V = 10.0
EMA_MIN_VAR_V2 = float(((EMA_ADC_RANGE_V / (2**EMA_ADC_BITS)) / np.sqrt(12.0)) ** 2)

# Near-peak trigger calibration (2 frames @ 100 ms = 4 full 20 Hz ramp periods)
TRIGGER_CALIBRATION_FRAMES = 2
TRIGGER_CLAMP_V = 4.8
TRIGGER_HYSTERESIS_V = 0.01
TRIGGER_PEAK_MARGIN_V = 0.02
GET_DATA_TIMEOUT_S = 60.0

# Automatic input signal frequency detection & dynamic Lock-In tuning
AUTO_DETECT_DEFAULT = True
DEFAULT_AUTO_WMS_FIT = True
AUTO_SLOW_PROBE_SPAN_S = 0.4        # fs=2.56 kHz, df=2.5 Hz (4 cycles @ 10 Hz ramp)
AUTO_ULTRA_SLOW_PROBE_SPAN_S = 2.0  # optional fallback for slow 0.5–2.5 Hz ramps
AUTO_FAST_PROBE_SPAN_S = 0.001      # fs=1.024 MHz, Nyq=512 kHz (unaliased carrier >= 3 kHz)
AUTO_MID_PROBE_SPAN_S = 0.02        # fs=51.2 kHz, Nyq=25.6 kHz (250 Hz-20 kHz fallback)
AUTO_MIN_MOD_HZ = 250.0
AUTO_MAX_MOD_HZ = 500_000.0
AUTO_MIN_RAMP_HZ = 0.5
AUTO_MAX_RAMP_HZ = 250.0
AUTO_MIN_SPAN_S = 0.01
AUTO_MAX_SPAN_S = 1.0
AUTO_MIN_FILTER_HZ = 10.0
AUTO_MAX_FILTER_HZ = 100_000.0
AUTO_MIN_SNR_DB = 12.0
AUTO_SHIFT_CONFIRM_FRAMES = 3
AUTO_REDETECT_COOLDOWN_CYCLES = 5
AUTO_DUAL_RAMP_CHECK_CYCLES = 10    # periodic Input1 ramp/carrier safety check in dual mode (~7 s)
AUTO_DUAL_DRIFT_CONFIRM_FRAMES = 3
AUTO_DUAL_MIN_XCORR_SCORE = 0.60

APP_TITLE = "Photonics Lab · Photodetector"
ASSETS_DIR = Path(__file__).resolve().parent / "assets"
ICON_ICO_PATH = ASSETS_DIR / "photodetector_icon.ico"
ICON_PNG_PATH = ASSETS_DIR / "photodetector_icon.png"

HARMONICS = (
    ("1f", SINE_FREQUENCY_HZ),
    ("2f", 2.0 * SINE_FREQUENCY_HZ),
)
FRAME_FIELDS = [
    "frame_id", "captured_at", "harmonic", "lo_frequency_hz",
    "acquisition_seconds", "sample_index", "time_s", "voltage_v",
]
MINIMAL_AVERAGE_FIELDS = [
    "time_s", "average_voltage_v", "frames_averaged",
    "average_window_frames", "last_frame_id", "baseline_frame_id",
]
TIMING_FIELDS = [
    "task_id", "task_started_at", "event_time", "elapsed_seconds",
    "stage", "duration_seconds", "harmonic", "frame_id", "status", "details",
]
SUMMARY_FIELDS = [
    "task_id", "status", "completed_cycles", "kept_timestamp_folders",
    "avg_input_acq_s", "avg_1f_acq_s", "avg_2f_acq_s",
    "latest_harmonic", "latest_frame_acq_s", "total_elapsed_s", "details",
    "avg_disk_write_s", "avg_wms_fit_s", "steady_wms_fit_s",
    "avg_total_processing_s", "avg_cycle_acq_s", "avg_total_cycle_with_processing_s",
    "wms_fit_count", "effective_throughput_cyc_s",
]
DISK_WRITE_STAGES = (
    "create_timestamp_folder",
    "save_averaged_frame",
    "save_raw_frame",
    "save_input_frame",
    "save_frame_meta",
    "save_unaveraged_window_csv",
)
PROCESSING_STAGES = DISK_WRITE_STAGES + ("save_wms_fit",)
T = TypeVar("T")


def _log_err(prefix: str, exc: BaseException) -> None:
    print(f"[{prefix}] {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
    traceback.print_exc(file=sys.stderr)


def _is_link_drop_error(exc: BaseException) -> bool:
    """Return True when an exception indicates the network/USB link to Moku is dead."""
    name = type(exc).__name__
    if isinstance(exc, (OSError, TimeoutError, ConnectionError)):
        return True
    if name in ("MissingApiServer", "MokuNotFound"):
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in (
        "winerror 10051", "winerror 10054", "winerror 10060", "winerror 10065",
        "unreachable network", "unreachable host", "connection aborted",
        "connection reset", "timed out", "can't connect to the api server",
    ))


def _friendly_moku_error(exc: BaseException) -> str:
    name = type(exc).__name__
    if _is_link_drop_error(exc):
        if name == "MissingApiServer":
            return "Moku API server disconnected — check USB/Ethernet/Wi-Fi cable & power, then retry."
        return f"Moku link lost ({name}) — check cable/network & IP, then retry."
    return f"{name}: {exc}"


def universal_lockin_only_root(output_root: Path) -> Path:
    resolved = Path(output_root)
    return resolved if resolved.name == "lockin_only" else resolved / "lockin_only"


def _display_root_label(output_root: Path) -> str:
    try:
        rel = output_root.resolve().relative_to(Path(__file__).resolve().parent)
        return str(rel).replace("\\", "/")
    except ValueError:
        return output_root.name or "lockin_only"


def _format_avg_timing_label(snap: Dict[str, Any]) -> str:
    def _ms(key: str) -> str:
        val = snap.get(key)
        return f"{val * 1000:.1f} ms" if val is not None else "--"

    latest_h = snap.get("latest_harmonic") or "--"
    line1 = (
        f"Acq — IN: {_ms('avg_input_s')}  |  1f: {_ms('avg_1f_s')}  |  "
        f"2f: {_ms('avg_2f_s')}  |  Latest ({latest_h}): {_ms('latest_frame_s')}"
    )
    line2 = (
        f"Proc — Disk: {_ms('avg_disk_write_s')}  |  WMS: {_ms('avg_wms_fit_s')}  |  "
        f"Total Proc: {_ms('avg_total_processing_s')}  |  Cycle+Proc: {_ms('avg_total_cycle_s')}"
    )
    return f"{line1}\n{line2}"


def _format_freq_label(freq_hz: float) -> str:
    return f"{freq_hz / 1_000.0:.2f} kHz" if freq_hz >= 1_000.0 else f"{freq_hz:.1f} Hz"


def _parabolic_peak_freq(freqs: np.ndarray, mag: np.ndarray, idx: int) -> float:
    """Sub-bin frequency estimate via quadratic interpolation on log-magnitude FFT bins."""
    if idx <= 0 or idx >= len(mag) - 1:
        return float(freqs[idx])
    y0 = float(np.log(max(mag[idx - 1], 1e-18)))
    y1 = float(np.log(max(mag[idx], 1e-18)))
    y2 = float(np.log(max(mag[idx + 1], 1e-18)))
    denom = y0 - 2.0 * y1 + y2
    if abs(denom) < 1e-12:
        return float(freqs[idx])
    delta = float(np.clip(0.5 * (y0 - y2) / denom, -0.5, 0.5))
    df = float(freqs[1] - freqs[0]) if len(freqs) > 1 else 0.0
    return float(freqs[idx] + delta * df)


def _detrend_for_mod_fft(values: np.ndarray) -> np.ndarray:
    """Extract longest flyback-free segment and remove linear ramp slope for clean carrier FFT."""
    v = np.asarray(values, dtype=float)
    n = len(v)
    if n < 32:
        return v - float(np.mean(v)) if n else v
    dv = np.abs(np.diff(v))
    med_dv = float(np.median(dv))
    # Detect sharp sawtooth flyback edges without confusing normal sine slope.
    thresh = max(6.0 * med_dv, 0.12 * float(np.ptp(v)), 1e-6)
    jumps = np.where(dv > thresh)[0]
    seg = v
    if len(jumps) > 0:
        bounds = np.concatenate(([0], jumps + 1, [n]))
        best_len = 0
        best_slice = (0, n)
        for i in range(len(bounds) - 1):
            a, b = int(bounds[i]), int(bounds[i + 1])
            if (b - a) > best_len:
                best_len = b - a
                best_slice = (a, b)
        if best_len >= 128:
            # Trim 2 boundary samples on each side of the flyback
            a, b = best_slice
            a_trim = a + 2 if a > 0 and (b - a) > 136 else a
            b_trim = b - 2 if b < n and (b - 2 - a_trim) >= 128 else b
            seg = v[a_trim:b_trim]
    x = np.arange(len(seg), dtype=float)
    slope, intercept = np.polyfit(x, seg, 1)
    return seg - (slope * x + intercept)


def _estimate_dominant_peak_hz(
    time_s: np.ndarray,
    voltage_v: np.ndarray,
    min_hz: float,
    max_hz: float,
    detrend_ramp: bool = False,
    min_snr_db: float = AUTO_MIN_SNR_DB,
    check_subharmonic: bool = False,
) -> Tuple[Optional[float], float]:
    """Find the strongest Hann-windowed FFT peak inside [min_hz, max_hz] with SNR gating."""
    t = np.asarray(time_s, dtype=float)
    v = np.asarray(voltage_v, dtype=float)
    if len(t) < 64 or len(v) != len(t):
        return None, 0.0
    dt = float(np.median(np.diff(t)))
    if dt <= 0 or not np.isfinite(dt):
        return None, 0.0
    fs = 1.0 / dt
    hi_hz = min(float(max_hz), 0.45 * fs)
    # Require at least ~1.5 full cycles in the capture window so partial-cycle ramps
    # never produce false low-frequency FFT peaks (e.g. 1 Hz ramp on a 0.4 s window).
    lo_hz = max(float(min_hz), 1.5 * (fs / len(v)))
    if hi_hz <= lo_hz:
        return None, 0.0

    sig = _detrend_for_mod_fft(v) if detrend_ramp else (v - float(np.mean(v)))
    if len(sig) < 64 or float(np.std(sig)) < 1e-9:
        return None, 0.0

    win = np.hanning(len(sig))
    # Zero-pad to at least 8192 pts for sharper low-frequency peak resolution
    n_fft = max(8192, 1 << int(np.ceil(np.log2(max(len(sig), 64)))))
    mag = np.abs(np.fft.rfft(sig * win, n=n_fft))
    freqs = np.fft.rfftfreq(n_fft, dt)
    mask = (freqs >= lo_hz) & (freqs <= hi_hz)
    idxs = np.where(mask)[0]
    if len(idxs) < 3:
        return None, 0.0

    band_mag = mag[idxs]
    local_best = int(np.argmax(band_mag))
    # Reject monotonic spectral skirts pinned at the band edge (e.g. sub-cycle leak)
    if local_best == 0 or local_best == len(idxs) - 1:
        return None, 0.0
    best_idx = int(idxs[local_best])
    peak_mag = float(mag[best_idx])
    if peak_mag < float(mag[best_idx - 1]) or peak_mag < float(mag[best_idx + 1]):
        return None, 0.0
    noise_floor = float(np.median(band_mag)) + 1e-18
    snr_db = float(20.0 * np.log10(max(peak_mag, 1e-18) / noise_floor))
    if snr_db < min_snr_db:
        return None, snr_db

    # Avoid locking onto a strong 2nd harmonic if a clear fundamental sits at f/2.
    if check_subharmonic:
        f_best = float(freqs[best_idx])
        half_f = 0.5 * f_best
        if half_f >= lo_hz:
            half_mask = (freqs >= 0.90 * half_f) & (freqs <= 1.10 * half_f)
            half_idxs = np.where(half_mask)[0]
            if len(half_idxs) > 0:
                sub_idx = int(half_idxs[int(np.argmax(mag[half_idxs]))])
                if float(mag[sub_idx]) >= 0.60 * peak_mag:
                    best_idx = sub_idx

    return _parabolic_peak_freq(freqs, mag, best_idx), snr_db


def _snap_frequency_hz(freq_hz: float) -> float:
    """Snap near-round frequencies cleanly (e.g. 8001.4 Hz -> 8000 Hz, 10.02 Hz -> 10 Hz)."""
    f = float(freq_hz)
    if f <= 0:
        return f
    if f < 250.0:
        step = 1.0 if f >= 20.0 else 0.5
        tol = max(0.25, 0.015 * f)
    elif f < 20_000.0:
        step = 10.0
        tol = max(3.0, 0.002 * f)
    else:
        step = 100.0
        tol = max(15.0, 0.002 * f)
    snapped = round(f / step) * step
    return float(snapped) if abs(f - snapped) <= tol else float(round(f, 1))


def _find_ramp_flyback_indices(
    time_s: np.ndarray, voltage_v: np.ndarray, min_sep_s: float = 0.002
) -> np.ndarray:
    """Detect clean sawtooth ramp flyback edge indices (grouped to avoid double-counting)."""
    v = np.asarray(voltage_v, dtype=float)
    t = np.asarray(time_s, dtype=float)
    if len(v) < 16 or len(t) != len(v):
        return np.array([], dtype=int)
    ptp = float(np.ptp(v))
    if ptp < 0.02:
        return np.array([], dtype=int)
    dv = np.abs(np.diff(v))
    med_dv = float(np.median(dv))
    thresh = max(6.0 * med_dv, 0.25 * ptp, 1e-4)
    raw_hits = np.where(dv > thresh)[0]
    if len(raw_hits) == 0:
        return np.array([], dtype=int)
    dt = float(np.median(np.diff(t)))
    min_sep = max(3, int(round(min_sep_s / max(dt, 1e-9))))
    # Group adjacent high-|dv| samples and keep the single sharpest sample per flyback
    clusters: List[int] = []
    cur_best = int(raw_hits[0])
    for idx_val in raw_hits[1:]:
        idx = int(idx_val)
        if idx - cur_best <= min_sep:
            if dv[idx] > dv[cur_best]:
                cur_best = idx
        else:
            clusters.append(cur_best)
            cur_best = idx
    clusters.append(cur_best)
    return np.asarray(clusters, dtype=int)


def _estimate_ramp_frequency_hz(
    time_s: np.ndarray,
    voltage_v: np.ndarray,
    min_hz: float = AUTO_MIN_RAMP_HZ,
    max_hz: float = AUTO_MAX_RAMP_HZ,
) -> Tuple[Optional[float], float, str]:
    """Estimate ramp frequency via exact flyback spacing first, then zero-padded FFT fallback."""
    t = np.asarray(time_s, dtype=float)
    v = np.asarray(voltage_v, dtype=float)
    if len(t) < 64 or len(v) != len(t):
        return None, 0.0, "none"

    # 1. Exact time-domain sawtooth flyback spacing (zero Hann window leakage!)
    flybacks = _find_ramp_flyback_indices(t, v)
    if len(flybacks) >= 2:
        periods = np.diff(t[flybacks])
        periods = periods[periods > 0.0]
        if len(periods) >= 1:
            med_p = float(np.median(periods))
            if med_p > 0.0:
                cv = float(np.std(periods) / med_p) if len(periods) >= 2 else 0.0
                f_fb = 1.0 / med_p
                if cv <= 0.15 and min_hz <= f_fb <= max_hz:
                    return f_fb, 40.0, "flyback"

    # 2. Zero-padded Hann FFT fallback (triangle wave, sine scan, or 1-cycle frame)
    f_fft, snr = _estimate_dominant_peak_hz(
        t, v, min_hz, max_hz, detrend_ramp=False, min_snr_db=14.0
    )
    if f_fft is not None:
        return f_fft, snr, "fft"
    return None, snr, "none"


def _format_signal_profile(profile: Dict[str, Any]) -> str:
    parts = [
        f"1f={_format_freq_label(profile['f_1f_hz'])}",
        f"2f={_format_freq_label(profile['f_2f_hz'])}",
        f"LPF={_format_freq_label(profile['filter_hz'])}",
    ]
    if profile.get("ramp_detected") and profile.get("f_ramp_hz"):
        method = profile.get("ramp_method", "")
        tag = f" ({method})" if method in ("flyback", "fft") else ""
        parts.append(f"Ramp={profile['f_ramp_hz']:.1f} Hz{tag}")
    parts.append(f"Span={profile['capture_span_s'] * 1000.0:.0f} ms")
    prefix = "Auto" if profile.get("mod_detected") or profile.get("ramp_detected") else "Fallback"
    return f"{prefix}: " + " · ".join(parts)


def _detect_input_signal_profile(
    inst: LockInAmp,
    capture_mode: str = "single",
    timing_log: Optional["TimingLog"] = None,
    fallback_f1_hz: float = SINE_FREQUENCY_HZ,
    fallback_span_s: float = CAPTURE_SPAN_S,
    fallback_filter_hz: float = LOCKIN_FILTER_HZ,
    skip_fine_if_unchanged: bool = False,
) -> Dict[str, Any]:
    """Automatically probe Input 1 across slow + wide + fine spans to identify ramp & carrier frequencies."""
    single_mon = capture_mode == "dual"

    def _probe_frame(span_s: float, label: str) -> Tuple[np.ndarray, np.ndarray]:
        inst.set_timebase(0.0, float(span_s))
        raw = inst.get_data(wait_reacquire=True, timeout=GET_DATA_TIMEOUT_S)
        if single_mon:
            t_p, v_p = _validate_single_monitor_frame(raw)
        else:
            t_p, v_p, _ = _validate_monitor_frame(raw)
        if timing_log is not None:
            timing_log.record(
                "auto_freq_probe", 0.0, harmonic=label,
                details=f"span_s={span_s:.6g}; pts={len(t_p)}",
            )
        return t_p, v_p

    t0 = time.perf_counter()
    try:
        inst.set_trigger(mode="Auto", source="ProbeA", level=0.0)
    except TypeError:
        pass

    # 1. Slow probe for ramp/sweep frequency (flyback-exact first, then FFT)
    capture_span_s = float(fallback_span_s)
    try:
        t_slow, v_slow = _probe_frame(AUTO_SLOW_PROBE_SPAN_S, "slow")
        ramp_hz, ramp_snr, ramp_method = _estimate_ramp_frequency_hz(t_slow, v_slow)

        # 1b. Optional ultra-slow probe ONLY when v_slow shows a true slow linear ramp
        # (high R^2 against time) — never triggered by an aliased pure high-frequency sine.
        if ramp_hz is None and float(np.ptp(v_slow)) > 0.05 and len(t_slow) >= 32:
            t_z = t_slow - float(np.mean(t_slow))
            v_z = v_slow - float(np.mean(v_slow))
            denom = float(np.linalg.norm(t_z) * np.linalg.norm(v_z))
            r2 = float((np.dot(t_z, v_z) / denom) ** 2) if denom > 1e-12 else 0.0
            if r2 >= 0.60:
                t_uslow, v_uslow = _probe_frame(AUTO_ULTRA_SLOW_PROBE_SPAN_S, "ultra_slow")
                ramp_hz, ramp_snr, ramp_method = _estimate_ramp_frequency_hz(t_uslow, v_uslow)

        ramp_detected = ramp_hz is not None
        if ramp_detected and ramp_hz is not None:
            ramp_hz = _snap_frequency_hz(ramp_hz)
            if ramp_hz > 0.0:
                capture_span_s = float(np.clip(round(1.0 / ramp_hz, 4), AUTO_MIN_SPAN_S, AUTO_MAX_SPAN_S))

        # 2. Fast unaliased probe for modulation carrier (3 kHz–500 kHz; >= 3 cycles in 1 ms)
        t_fast, v_fast = _probe_frame(AUTO_FAST_PROBE_SPAN_S, "fast")
        coarse_hz, coarse_snr = _estimate_dominant_peak_hz(
            t_fast, v_fast, 3_000.0, AUTO_MAX_MOD_HZ, detrend_ramp=True, min_snr_db=AUTO_MIN_SNR_DB, check_subharmonic=True
        )
        # 3. Mid-band fallback (250 Hz–20 kHz) when fast 1 ms probe misses lower-frequency carriers
        if coarse_hz is None:
            t_mid, v_mid = _probe_frame(AUTO_MID_PROBE_SPAN_S, "mid")
            coarse_hz, coarse_snr = _estimate_dominant_peak_hz(
                t_mid, v_mid, AUTO_MIN_MOD_HZ, 22_000.0, detrend_ramp=True, min_snr_db=AUTO_MIN_SNR_DB, check_subharmonic=True
            )
        # 4. Fine zoom probe (~40 full carrier cycles, zero aliasing, sub-bin precision).
        # During periodic mid-run re-checks, skip the 3rd hardware probe if coarse still matches fallback_f1_hz.
        raw_mod_hz: Optional[float] = None
        mod_snr = coarse_snr
        if coarse_hz is not None:
            near_current = (
                skip_fine_if_unchanged
                and fallback_f1_hz > 0.0
                and abs(coarse_hz - fallback_f1_hz) <= 0.03 * fallback_f1_hz
            )
            if near_current:
                raw_mod_hz = float(fallback_f1_hz)
                mod_snr = coarse_snr
            else:
                fine_span_s = float(np.clip(40.0 / coarse_hz, 0.0005, 0.1))
                t_fine, v_fine = _probe_frame(fine_span_s, "fine")
                fine_hz, fine_snr = _estimate_dominant_peak_hz(
                    t_fine, v_fine, max(AUTO_MIN_MOD_HZ, 0.55 * coarse_hz), min(AUTO_MAX_MOD_HZ, 1.45 * coarse_hz),
                    detrend_ramp=True, min_snr_db=max(8.0, AUTO_MIN_SNR_DB - 2.0), check_subharmonic=False,
                )
                raw_mod_hz = fine_hz if fine_hz is not None else coarse_hz
                mod_snr = fine_snr if fine_hz is not None else coarse_snr
    finally:
        # Always restore hardware timebase from the fast/fine probe back to the
        # ramp-matched capture_span_s so it can never stay stuck at e.g. 5 ms!
        inst.set_timebase(0.0, capture_span_s)

    mod_detected = raw_mod_hz is not None
    f_1f_hz = _snap_frequency_hz(raw_mod_hz) if (mod_detected and raw_mod_hz is not None) else float(fallback_f1_hz)
    f_2f_hz = 2.0 * f_1f_hz
    filter_hz = (
        float(np.clip(round(f_1f_hz / 10.0, 2), AUTO_MIN_FILTER_HZ, AUTO_MAX_FILTER_HZ))
        if mod_detected
        else float(fallback_filter_hz)
    )

    profile: Dict[str, Any] = {
        "detected": bool(mod_detected or ramp_detected),
        "mod_detected": mod_detected,
        "ramp_detected": ramp_detected,
        "ramp_method": ramp_method,
        "raw_mod_hz": raw_mod_hz,
        "f_1f_hz": f_1f_hz,
        "f_2f_hz": f_2f_hz,
        "f_ramp_hz": ramp_hz,
        "filter_hz": filter_hz,
        "capture_span_s": capture_span_s,
        "mod_snr_db": float(mod_snr),
        "ramp_snr_db": float(ramp_snr),
    }
    if timing_log is not None:
        timing_log.record(
            "auto_freq_detect",
            time.perf_counter() - t0,
            harmonic="all",
            status="ok" if profile["detected"] else "fallback",
            details=_format_signal_profile(profile),
        )
    return profile


class _InputFrequencyShiftMonitor:
    """Watches live Input 1 frames (single mode) and flags persistent carrier OR ramp shifts."""

    def __init__(
        self,
        confirm_frames: int = AUTO_SHIFT_CONFIRM_FRAMES,
        cooldown_cycles: int = AUTO_REDETECT_COOLDOWN_CYCLES,
    ) -> None:
        self.confirm_frames = max(1, int(confirm_frames))
        self.cooldown_cycles = max(0, int(cooldown_cycles))
        self.reset()

    def reset(self, f_ramp_hz: Optional[float] = None) -> None:
        self.ref_carrier_hz: Optional[float] = None
        self.ref_ramp_hz: Optional[float] = f_ramp_hz
        self.ref_flyback_count: Optional[int] = None
        self._streak = 0
        self._cooldown = self.cooldown_cycles

    def observe(self, time_s: np.ndarray, input_v: np.ndarray) -> bool:
        if self._cooldown > 0:
            self._cooldown -= 1
            return False
        if len(time_s) < 64 or len(input_v) != len(time_s):
            return False
        dt = float(np.median(np.diff(time_s)))
        if dt <= 0:
            return False
        fs = 1.0 / dt
        df = fs / len(time_s)
        lo_mod = max(300.0, 4.0 * (self.ref_ramp_hz or 25.0))
        cur_carrier, c_snr = _estimate_dominant_peak_hz(
            time_s, input_v, lo_mod, 0.45 * fs, detrend_ramp=True, min_snr_db=10.0
        )
        cur_ramp, _, ramp_method = _estimate_ramp_frequency_hz(time_s, input_v)
        flybacks = _find_ramp_flyback_indices(time_s, input_v)
        shifted = False
        if cur_carrier is not None and c_snr >= 10.0:
            if self.ref_carrier_hz is None:
                self.ref_carrier_hz = cur_carrier
            elif abs(cur_carrier - self.ref_carrier_hz) > max(120.0, 3.0 * df):
                shifted = True

        # Exact flyback-based ramp speedup detection (e.g., 10 Hz -> 20 Hz inside 100 ms frame)
        if ramp_method == "flyback" and cur_ramp is not None and self.ref_ramp_hz is not None and self.ref_ramp_hz > 0:
            if abs(cur_ramp - self.ref_ramp_hz) / self.ref_ramp_hz > 0.12:
                shifted = True
        elif cur_ramp is not None and self.ref_ramp_hz is not None and self.ref_ramp_hz > 0:
            if abs(cur_ramp - self.ref_ramp_hz) / self.ref_ramp_hz > 0.15:
                shifted = True

        # Detect ramp slowdown where expected flyback disappears from the frame (e.g. 10 Hz -> 5 Hz)
        if self.ref_flyback_count is None:
            self.ref_flyback_count = len(flybacks)
        elif self.ref_flyback_count >= 1 and len(flybacks) == 0 and float(np.ptp(input_v)) > 0.03:
            shifted = True

        if shifted:
            self._streak += 1
            if self._streak >= self.confirm_frames:
                self._streak = 0
                return True
        else:
            self._streak = 0
        return False


def _compute_peak_stats_mv(
    t_ms: np.ndarray, y_mv: Optional[np.ndarray]
) -> Tuple[Optional[float], Optional[float]]:
    if y_mv is None or len(y_mv) == 0 or len(t_ms) != len(y_mv):
        return None, None
    idx = int(np.argmax(np.abs(y_mv)))
    return float(y_mv[idx]), float(t_ms[idx])




def _estimate_frame_lag_samples(
    reference: np.ndarray,
    current: np.ndarray,
    max_lag: Optional[int] = 128,
    min_score: float = 0.80,
) -> int:
    """Estimate circular sample shift to align current frame to reference phase via FFT cross-correlation."""
    ref = np.asarray(reference, dtype=float)
    cur = np.asarray(current, dtype=float)
    n = min(len(ref), len(cur))
    if n < 32:
        return 0
    ref_z = ref[:n] - float(np.mean(ref[:n]))
    cur_z = cur[:n] - float(np.mean(cur[:n]))
    ref_norm = float(np.linalg.norm(ref_z))
    cur_norm = float(np.linalg.norm(cur_z))
    if ref_norm < 1e-12 or cur_norm < 1e-12:
        return 0

    cc = np.fft.irfft(np.fft.rfft(ref_z) * np.conj(np.fft.rfft(cur_z)), n=n)
    scores = cc / (ref_norm * cur_norm)
    if max_lag is not None:
        limit = min(int(max_lag), n // 2)
        allowed = np.zeros(n, dtype=bool)
        allowed[: limit + 1] = True
        if limit > 0:
            allowed[n - limit :] = True
        scores = np.where(allowed, scores, -np.inf)

    best_idx = int(np.argmax(scores))
    best_score = float(scores[best_idx])
    if best_score < min_score:
        return 0
    return best_idx if best_idx <= n // 2 else best_idx - n


def _estimate_frame_lag_and_score(
    reference: Optional[np.ndarray],
    current: np.ndarray,
    max_lag: Optional[int] = None,
    min_score: float = 0.75,
) -> Tuple[int, float]:
    """Return `(lag_samples, best_xcorr_score)` for circular FFT phase alignment."""
    if reference is None:
        return 0, 1.0
    ref = np.asarray(reference, dtype=float)
    cur = np.asarray(current, dtype=float)
    n = min(len(ref), len(cur))
    if n < 32 or len(ref) != len(cur):
        return 0, 1.0
    ref_z = ref[:n] - float(np.mean(ref[:n]))
    cur_z = cur[:n] - float(np.mean(cur[:n]))
    ref_norm = float(np.linalg.norm(ref_z))
    cur_norm = float(np.linalg.norm(cur_z))
    if ref_norm < 1e-12 or cur_norm < 1e-12:
        return 0, 1.0

    cc = np.fft.irfft(np.fft.rfft(ref_z) * np.conj(np.fft.rfft(cur_z)), n=n)
    scores = cc / (ref_norm * cur_norm)
    if max_lag is not None:
        limit = min(int(max_lag), n // 2)
        allowed = np.zeros(n, dtype=bool)
        allowed[: limit + 1] = True
        if limit > 0:
            allowed[n - limit :] = True
        scores = np.where(allowed, scores, -np.inf)

    best_idx = int(np.argmax(scores))
    best_score = float(scores[best_idx])
    if best_score < min_score:
        return 0, best_score
    return (best_idx if best_idx <= n // 2 else best_idx - n), best_score


def _align_trace_to_reference(
    reference: Optional[np.ndarray],
    current: np.ndarray,
    max_lag: Optional[int] = None,
    min_score: float = 0.75,
) -> Tuple[np.ndarray, int]:
    """Circularly shift a single trace to match a reference trace phase."""
    cur = np.asarray(current, dtype=float)
    lag, _score = _estimate_frame_lag_and_score(reference, cur, max_lag=max_lag, min_score=min_score)
    return (np.roll(cur, lag) if lag != 0 else cur), lag


def _lock_frame_pair_to_reference(
    ref_input: Optional[np.ndarray],
    in_v: np.ndarray,
    v_1f: np.ndarray,
    v_2f: np.ndarray,
    trough_idx: int,
    max_lag: int = 128,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, int]:
    """Rotate by trough_idx and apply gated lag lock so raw and EMA stay phase-locked."""
    shift = -int(trough_idx) % max(1, len(in_v))
    in_rot = np.roll(in_v, shift)
    f1_rot = np.roll(v_1f, shift)
    f2_rot = np.roll(v_2f, shift)

    lag = 0
    if ref_input is not None and len(ref_input) == len(in_rot):
        lag = _estimate_frame_lag_samples(ref_input, in_rot, max_lag=max_lag)
        if lag != 0:
            in_rot = np.roll(in_rot, lag)
            f1_rot = np.roll(f1_rot, lag)
            f2_rot = np.roll(f2_rot, lag)
    return in_rot, f1_rot, f2_rot, lag

def _find_ramp_trough_index(input_v: np.ndarray) -> int:
    """Locate the exact ramp trough immediately following the sharpest flyback drop."""
    n = len(input_v)
    if n < 8:
        return 0
    arr = np.asarray(input_v, dtype=float)
    win = max(5, min(25, (n // 40) | 1))
    s_in = np.convolve(
        np.pad(arr, win // 2, mode="edge"),
        np.ones(win, dtype=float) / win,
        mode="valid",
    )
    drop_idx = int(np.argmin(np.diff(s_in)))
    # Boxcar smoothing smears a sharp flyback edge across +/- win//2 samples;
    # refine the exact trough index on the raw signal around drop_idx.
    lo = max(0, drop_idx - win)
    hi = min(n, drop_idx + win + 1)
    if hi > lo:
        return lo + int(np.argmin(arr[lo:hi]))
    return int(np.argmin(arr))




def _find_flyback_edge_index(values: np.ndarray, min_ratio: float = 5.0) -> Optional[int]:
    """Return index of a sharp ramp flyback discontinuity, or None if no spike exists."""
    arr = np.asarray(values, dtype=float)
    n = len(arr)
    if n < 128 or float(np.ptp(arr)) < 1e-4:
        return None
    dv = np.abs(np.diff(arr))
    med_dv = float(np.median(dv))
    max_idx = int(np.argmax(dv))
    max_dv = float(dv[max_idx])
    if max_dv <= max(min_ratio * max(med_dv, 1e-9), 0.12 * float(np.ptp(arr))):
        return None
    return max_idx


def _isolate_wms_curves(
    time_s: np.ndarray,
    input_v: np.ndarray,
    v_1f: np.ndarray,
    v_2f: np.ndarray,
    guard_start_frac: float = 0.06,
    guard_end_frac: float = 0.03,
    half_window_frac: float = 0.18,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, Dict[str, Any]]:
    """Roll flyback spikes to index 0 independently per harmonic and crop strictly to the
    pure `1f` dispersive sine + `2f` Gaussian absorption curve (fixed length across frames).

    Returns `(t_crop, pd_crop, f1_crop, f2_crop, info)`. When no clear flyback spike exists
    (e.g. flat or pure synthetic waveforms), returns the inputs untouched.
    """
    t = np.asarray(time_s, dtype=float)
    in_arr = np.asarray(input_v, dtype=float)
    f1 = np.asarray(v_1f, dtype=float)
    f2 = np.asarray(v_2f, dtype=float)
    n = len(f1)
    if n < 128 or len(f2) != n or len(t) != n:
        return t, in_arr, f1, f2, {"flyback_removed": False}

    fb_1f = _find_flyback_edge_index(f1)
    fb_2f = _find_flyback_edge_index(f2)
    if fb_1f is None and fb_2f is None:
        return t, in_arr, f1, f2, {"flyback_removed": False}

    shift_1f = fb_1f if fb_1f is not None else int(fb_2f)  # type: ignore[arg-type]
    shift_2f = fb_2f if fb_2f is not None else int(fb_1f)  # type: ignore[arg-type]
    f1_rot = np.roll(f1, -shift_1f)
    f2_rot = np.roll(f2, -shift_2f)
    in_rot = np.roll(in_arr, -shift_1f) if len(in_arr) == n else in_arr

    g0 = max(32, int(round(guard_start_frac * n)))
    g1 = max(16, int(round(guard_end_frac * n)))
    if n - g0 - g1 < 64:
        return t, in_arr, f1_rot, f2_rot, {
            "flyback_removed": False,
            "flyback_idx_1f": fb_1f,
            "flyback_idx_2f": fb_2f,
        }

    # Locate the real 2f Gaussian lobe strictly inside the flyback-free interior
    interior_2f = f2_rot[g0 : n - g1]
    win = max(5, min(21, (len(interior_2f) // 25) | 1))
    sm_2f = np.convolve(
        np.pad(interior_2f, win // 2, mode="edge"),
        np.ones(win, dtype=float) / win,
        mode="valid",
    )
    center = g0 + int(np.argmax(sm_2f))

    # Keep a constant frame length so AdaptiveEMA never resets on 1-sample peak jitter
    max_avail = n - g0 - g1
    win_len = min(max(64, int(round(2.0 * half_window_frac * n))), max_avail)
    lo = max(g0, min(center - win_len // 2, n - g1 - win_len))
    hi = lo + win_len

    dt = float(np.median(np.diff(t))) if len(t) > 1 else 0.0
    t_crop = np.arange(win_len, dtype=float) * dt
    f1_crop = f1_rot[lo:hi]
    f2_crop = f2_rot[lo:hi]
    pd_crop = in_rot[lo:hi] if len(in_rot) == n else in_arr
    return t_crop, pd_crop, f1_crop, f2_crop, {
        "flyback_removed": True,
        "flyback_idx_1f": fb_1f,
        "flyback_idx_2f": fb_2f,
        "crop_start_idx": int(lo),
        "crop_end_idx": int(hi),
        "curve_points": int(win_len),
    }


def _extract_feature_window(
    time_s: np.ndarray,
    values: np.ndarray,
    mode: str = "1f_sine",
    window_ms: float = FEATURE_WINDOW_MS,
) -> Tuple[np.ndarray, np.ndarray]:
    """Isolate the primary 1f sine/dispersive feature or 2f Gaussian lobe onto [0, span]."""
    t = np.asarray(time_s, dtype=float)
    y = np.asarray(values, dtype=float)
    n = len(y)
    if n < 16 or len(t) != n:
        return t, y

    dt_s = float(np.median(np.diff(t)))
    if dt_s <= 0:
        return t, y

    win = max(5, min(25, (n // 40) | 1))
    kernel = np.ones(win, dtype=float) / win
    smooth = np.convolve(np.pad(y, win // 2, mode="edge"), kernel, mode="valid")
    baseline = float(np.median(smooth))

    if mode == "2f_gaussian":
        # Ignore sharp flyback spikes (~1-3 samples wide) by comparing against a slightly wider boxcar
        wide = max(11, min(41, (n // 20) | 1))
        wide_smooth = np.convolve(np.pad(y, wide // 2, mode="edge"), np.ones(wide, dtype=float) / wide, mode="valid")
        score = np.maximum(0.0, wide_smooth - baseline)
        # Prefer the main Gaussian envelope in the interior rather than edge flyback spikes
        margin = max(4, n // 20)
        interior_score = score.copy()
        interior_score[:margin] = 0.0
        interior_score[-margin:] = 0.0
        center_idx = int(np.argmax(interior_score)) if float(np.max(interior_score)) > 0 else int(np.argmax(score))
    else:
        # 1f: center on the strongest excursion (peak-to-trough / dispersive sine feature)
        centered = np.abs(smooth - baseline)
        margin = max(4, n // 25)
        centered[:margin] = 0.0
        centered[-margin:] = 0.0
        center_idx = int(np.argmax(centered)) if float(np.max(centered)) > 0 else int(np.argmax(np.abs(y - baseline)))

    half_samples = max(16, int(round((0.5 * window_ms * 1e-3) / dt_s)))
    i0 = max(0, center_idx - half_samples)
    i1 = min(n, center_idx + half_samples + 1)
    if i1 - i0 < 16:
        i0, i1 = 0, n

    y_seg = y[i0:i1]
    t_seg = np.arange(len(y_seg), dtype=float) * dt_s
    return t_seg, y_seg

def _roll_frame_to_ramp_start(
    time_s: np.ndarray,
    input_v: np.ndarray,
    v_1f: np.ndarray,
    v_2f: np.ndarray,
    trough_idx: Optional[int] = None,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, int]:
    """Rotate input, 1f, and 2f together so sample 0 starts at the ramp trough."""
    if trough_idx is None:
        trough_idx = _find_ramp_trough_index(input_v)
    trough_idx = int(trough_idx) % max(1, len(input_v))
    shift = -trough_idx
    in_rot = np.roll(input_v, shift)
    f1_rot = np.roll(v_1f, shift)
    f2_rot = np.roll(v_2f, shift)
    dt = float(np.median(np.diff(time_s))) if len(time_s) > 1 else 0.0
    t_rot = np.arange(len(time_s), dtype=float) * dt
    return t_rot, in_rot, f1_rot, f2_rot, trough_idx


class AcquisitionTimingTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._sums = {"input": 0.0, "1f": 0.0, "2f": 0.0}
            self._counts = {"input": 0, "1f": 0, "2f": 0}
            self._latest: Dict[str, Optional[float]] = {"input": None, "1f": None, "2f": None}
            self._proc_sums = {"disk_write": 0.0, "wms_fit": 0.0, "processing_total": 0.0}
            self._proc_counts = {"disk_write": 0, "wms_fit": 0, "processing_total": 0}
            self._proc_latest: Dict[str, Optional[float]] = {
                "disk_write": None, "wms_fit": None, "processing_total": None,
            }
            self._latest_h = ""
            self._latest_cycle = 0
            self._latest_frame_s: Optional[float] = None

    def record(
        self, harmonic: str, duration_seconds: float, cycle_id: int = 0, update_latest: bool = True
    ) -> None:
        with self._lock:
            key = harmonic if harmonic in self._sums else "input"
            self._sums[key] += duration_seconds
            self._counts[key] += 1
            self._latest[key] = duration_seconds
            if update_latest:
                self._latest_h = harmonic
                self._latest_cycle = cycle_id
                self._latest_frame_s = duration_seconds

    def record_processing(self, kind: str, duration_seconds: float) -> None:
        with self._lock:
            if kind in self._proc_sums:
                self._proc_sums[kind] += duration_seconds
                self._proc_counts[kind] += 1
                self._proc_latest[kind] = duration_seconds

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            avg_1f = (self._sums["1f"] / self._counts["1f"]) if self._counts["1f"] else None
            avg_2f = (self._sums["2f"] / self._counts["2f"]) if self._counts["2f"] else None
            avg_disk = (self._proc_sums["disk_write"] / self._proc_counts["disk_write"]) if self._proc_counts["disk_write"] else None
            avg_wms = (self._proc_sums["wms_fit"] / self._proc_counts["wms_fit"]) if self._proc_counts["wms_fit"] else None
            avg_proc = (
                self._proc_sums["processing_total"] / self._proc_counts["processing_total"]
            ) if self._proc_counts["processing_total"] else None
            avg_cycle_acq = (avg_1f + avg_2f) if (avg_1f is not None and avg_2f is not None) else None
            avg_total_cycle = (
                avg_cycle_acq + avg_proc
                if (avg_cycle_acq is not None and avg_proc is not None)
                else (avg_cycle_acq if avg_cycle_acq is not None else avg_proc)
            )
            return {
                "avg_input_s": (self._sums["input"] / self._counts["input"]) if self._counts["input"] else None,
                "avg_1f_s": avg_1f,
                "avg_2f_s": avg_2f,
                "latest_input_s": self._latest["input"],
                "latest_1f_s": self._latest["1f"],
                "latest_2f_s": self._latest["2f"],
                "latest_harmonic": self._latest_h,
                "latest_cycle": self._latest_cycle,
                "latest_frame_s": self._latest_frame_s,
                "avg_disk_write_s": avg_disk,
                "avg_wms_fit_s": avg_wms,
                "avg_total_processing_s": avg_proc,
                "latest_disk_write_s": self._proc_latest["disk_write"],
                "latest_wms_fit_s": self._proc_latest["wms_fit"],
                "latest_total_processing_s": self._proc_latest["processing_total"],
                "avg_total_cycle_s": avg_total_cycle,
            }


LATEST_TIMING_TRACKER = AcquisitionTimingTracker()


class TimingLog:
    FLUSH_EVERY = 20

    def __init__(self, path: Path, task_id: str) -> None:
        self.path = path
        self.task_id = task_id
        self.started_at = datetime.now().astimezone()
        self._started = time.perf_counter()
        self._lock = threading.Lock()
        self._pending = 0
        write_header = not path.exists() or path.stat().st_size == 0
        self._file = path.open("a", newline="", encoding="utf-8")
        self._writer = csv.writer(self._file)
        if write_header:
            self._writer.writerow(TIMING_FIELDS)
        self._file.flush()
        self.record("timing_log_ready", 0.0, details=_display_root_label(path))

    def record(
        self, stage: str, duration_s: float, harmonic: str = "", frame_id: int = 0,
        status: str = "ok", details: str = "",
    ) -> None:
        with self._lock:
            if self._file.closed:
                return
            self._writer.writerow([
                self.task_id,
                self.started_at.isoformat(timespec="microseconds"),
                datetime.now().astimezone().isoformat(timespec="microseconds"),
                f"{time.perf_counter() - self._started:.9f}",
                stage, f"{duration_s:.9f}", harmonic, frame_id, status, details,
            ])
            self._pending += 1
            if status != "ok" or self._pending >= self.FLUSH_EVERY:
                self._file.flush()
                self._pending = 0

    def finish(self, status: str, details: str = "") -> float:
        total_s = time.perf_counter() - self._started
        self.record("task_total", total_s, status=status, details=details)
        with self._lock:
            if not self._file.closed:
                self._file.flush()
                os.fsync(self._file.fileno())
                self._file.close()
        return total_s


def _summarize_task_timings(timing_csv_path: Path, task_id: str) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """Aggregate real per-stage and per-frame processing timing stats for `task_id`."""
    stage_vals: Dict[str, List[float]] = {}
    disk_by_frame: Dict[int, float] = {}
    proc_by_frame: Dict[int, float] = {}

    if timing_csv_path.exists():
        with timing_csv_path.open("r", newline="", encoding="utf-8") as cf:
            for row in csv.DictReader(cf):
                if row.get("task_id") != task_id:
                    continue
                stage = row.get("stage", "")
                if not stage:
                    continue
                try:
                    dur = float(row.get("duration_seconds", "0"))
                except ValueError:
                    continue
                stage_vals.setdefault(stage, []).append(dur)
                try:
                    fid = int(row.get("frame_id", "0") or 0)
                except ValueError:
                    fid = 0
                if fid > 0:
                    if stage in DISK_WRITE_STAGES:
                        disk_by_frame[fid] = disk_by_frame.get(fid, 0.0) + dur
                    if stage in PROCESSING_STAGES:
                        proc_by_frame[fid] = proc_by_frame.get(fid, 0.0) + dur

    def _stats(vals: List[float]) -> Dict[str, Any]:
        arr = np.asarray(vals, dtype=float)
        return {
            "count": int(len(arr)),
            "mean_s": float(np.mean(arr)),
            "median_s": float(np.median(arr)),
            "min_s": float(np.min(arr)),
            "max_s": float(np.max(arr)),
            "total_s": float(np.sum(arr)),
        }

    stage_stats = {s: _stats(vs) for s, vs in sorted(stage_vals.items()) if vs}
    wms_vals = stage_vals.get("save_wms_fit", [])
    disk_vals = list(disk_by_frame.values())
    proc_vals = list(proc_by_frame.values())

    processing_summary: Dict[str, Any] = {
        "disk_write_frames": len(disk_vals),
        "avg_disk_write_s": float(np.mean(disk_vals)) if disk_vals else None,
        "median_disk_write_s": float(np.median(disk_vals)) if disk_vals else None,
        "total_disk_write_s": float(np.sum(disk_vals)) if disk_vals else 0.0,
        "wms_fit_count": len(wms_vals),
        "avg_wms_fit_s": float(np.mean(wms_vals)) if wms_vals else None,
        "median_wms_fit_s": float(np.median(wms_vals)) if wms_vals else None,
        "min_wms_fit_s": float(np.min(wms_vals)) if wms_vals else None,
        "max_wms_fit_s": float(np.max(wms_vals)) if wms_vals else None,
        "steady_wms_fit_s": float(np.mean(wms_vals[1:])) if len(wms_vals) >= 2 else (float(wms_vals[0]) if wms_vals else None),
        "total_wms_fit_s": float(np.sum(wms_vals)) if wms_vals else 0.0,
        "avg_total_processing_s": float(np.mean(proc_vals)) if proc_vals else None,
        "median_total_processing_s": float(np.median(proc_vals)) if proc_vals else None,
        "total_processing_s": float(np.sum(proc_vals)) if proc_vals else 0.0,
    }
    return stage_stats, processing_summary


def _fmt_opt_ms(val: Optional[float]) -> str:
    return f"{val * 1000.0:.2f} ms" if val is not None else "--"


def _fmt_opt_s(val: Optional[float]) -> str:
    return f"{val:.3f} s" if val is not None else "--"


def _build_timing_report_md(
    task_id: str,
    status: str,
    completed_cycles: int,
    kept_folders: int,
    total_elapsed_s: float,
    details: str,
    summary_metrics: Dict[str, Any],
    processing_summary: Dict[str, Any],
    stage_stats: Dict[str, Dict[str, Any]],
) -> str:
    lines = [
        f"# Timing Report — `{task_id}`",
        "",
        f"- **Status:** `{status}`  |  **Completed Cycles:** `{completed_cycles}`  |  **Kept Folders:** `{kept_folders}/{MAX_SAVED_TIMESTAMP_FOLDERS}`",
        f"- **Details:** `{details}`",
        "",
        "## End-to-End Summary (Acquisition, Data Processing & Total Time)",
        "",
        "| Metric | Mean | Median (p50) | Min | Max | Total |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
        f"| **Input 1 Acquisition** | {_fmt_opt_ms(summary_metrics.get('avg_input_acq_s'))} | -- | -- | -- | -- |",
        f"| **1f Frame Acquisition** | {_fmt_opt_ms(summary_metrics.get('avg_1f_acq_s'))} | -- | -- | -- | -- |",
        f"| **2f Frame Acquisition** | {_fmt_opt_ms(summary_metrics.get('avg_2f_acq_s'))} | -- | -- | -- | -- |",
        f"| **Acquisition Cycle (1f + 2f)** | {_fmt_opt_ms(summary_metrics.get('avg_cycle_acq_s'))} | -- | -- | -- | -- |",
        f"| **Disk Write per Frame (CSVs + Meta)** | {_fmt_opt_ms(processing_summary.get('avg_disk_write_s'))} | {_fmt_opt_ms(processing_summary.get('median_disk_write_s'))} | -- | -- | {_fmt_opt_s(processing_summary.get('total_disk_write_s'))} |",
        f"| **WMS-1f Processing (Fit + JSON + PNG)** | {_fmt_opt_ms(processing_summary.get('avg_wms_fit_s'))} | {_fmt_opt_ms(processing_summary.get('median_wms_fit_s'))} | {_fmt_opt_ms(processing_summary.get('min_wms_fit_s'))} | {_fmt_opt_ms(processing_summary.get('max_wms_fit_s'))} | {_fmt_opt_s(processing_summary.get('total_wms_fit_s'))} |",
        f"| **WMS-1f Steady-State (Excl. Frame 1)** | {_fmt_opt_ms(processing_summary.get('steady_wms_fit_s'))} | -- | -- | -- | -- |",
        f"| **Total Data Processing (Disk + WMS)** | {_fmt_opt_ms(processing_summary.get('avg_total_processing_s'))} | {_fmt_opt_ms(processing_summary.get('median_total_processing_s'))} | -- | -- | {_fmt_opt_s(processing_summary.get('total_processing_s'))} |",
        f"| **Sequential Total (Acq + Processing / Cycle)** | {_fmt_opt_ms(summary_metrics.get('avg_total_cycle_with_processing_s'))} | -- | -- | -- | -- |",
        f"| **Total Run Wall-Clock Time** | -- | -- | -- | -- | {_fmt_opt_s(total_elapsed_s)} |",
        "",
    ]
    thr = summary_metrics.get("effective_throughput_cyc_s")
    if thr is not None:
        lines.append(f"- **Effective Throughput:** `{thr:.3f} cyc/s` (background thread overlaps processing with acquisition)")
        lines.append("")

    if stage_stats:
        lines.extend([
            "## Per-Stage Timing Breakdown",
            "",
            "| Stage | Count | Mean (ms) | Median (ms) | Min (ms) | Max (ms) | Total (s) |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        for stage, st in stage_stats.items():
            lines.append(
                f"| `{stage}` | {st['count']} | {st['mean_s']*1000.0:.2f} | {st['median_s']*1000.0:.2f} | "
                f"{st['min_s']*1000.0:.2f} | {st['max_s']*1000.0:.2f} | {st['total_s']:.3f} |"
            )
        lines.append("")
    return "\n".join(lines)


def _write_timing_reports(
    output_root: Path, task_id: str, status: str, completed_cycles: int,
    kept_folders: int, total_elapsed_s: float, details: str, print_summary: bool = False,
    last_frame_id: Optional[int] = None,
) -> Dict[str, Any]:
    snap = LATEST_TIMING_TRACKER.snapshot()
    stage_stats, proc = _summarize_task_timings(output_root / "task_timing.csv", task_id)

    avg_cycle_acq_s: Optional[float] = None
    if "cycle_parallel_acquisition" in stage_stats:
        avg_cycle_acq_s = stage_stats["cycle_parallel_acquisition"]["mean_s"]
    elif snap["avg_1f_s"] is not None and snap["avg_2f_s"] is not None:
        avg_cycle_acq_s = snap["avg_1f_s"] + snap["avg_2f_s"]

    avg_disk_write_s = proc["avg_disk_write_s"] if proc["avg_disk_write_s"] is not None else snap["avg_disk_write_s"]
    avg_wms_fit_s = proc["avg_wms_fit_s"] if proc["avg_wms_fit_s"] is not None else snap["avg_wms_fit_s"]
    avg_total_proc_s = (
        proc["avg_total_processing_s"] if proc["avg_total_processing_s"] is not None else snap["avg_total_processing_s"]
    )
    avg_total_cycle_with_proc_s = (
        (avg_cycle_acq_s or 0.0) + (avg_total_proc_s or 0.0)
        if (avg_cycle_acq_s is not None or avg_total_proc_s is not None)
        else None
    )
    effective_throughput = (completed_cycles / total_elapsed_s) if (completed_cycles > 0 and total_elapsed_s > 0) else None

    payload: Dict[str, Any] = {
        "task_id": task_id,
        "generated_at": datetime.now().astimezone().isoformat(timespec="microseconds"),
        "status": status,
        "completed_cycles": completed_cycles,
        "last_frame_id": last_frame_id if last_frame_id is not None else completed_cycles,
        "kept_timestamp_folders": kept_folders,
        "max_timestamp_folders": MAX_SAVED_TIMESTAMP_FOLDERS,
        "avg_input_acq_s": snap["avg_input_s"],
        "avg_1f_acq_s": snap["avg_1f_s"],
        "avg_2f_acq_s": snap["avg_2f_s"],
        "avg_cycle_acq_s": avg_cycle_acq_s,
        "latest_harmonic": snap["latest_harmonic"],
        "latest_frame_acq_s": snap["latest_frame_s"],
        "avg_disk_write_s": avg_disk_write_s,
        "avg_wms_fit_s": avg_wms_fit_s,
        "steady_wms_fit_s": proc["steady_wms_fit_s"],
        "avg_total_processing_s": avg_total_proc_s,
        "avg_total_cycle_with_processing_s": avg_total_cycle_with_proc_s,
        "wms_fit_count": proc["wms_fit_count"],
        "effective_throughput_cyc_s": effective_throughput,
        "total_elapsed_s": total_elapsed_s,
        "details": details,
        "processing_summary": proc,
        "stage_stats": stage_stats,
    }
    json_path = output_root / "timing_summary.json"
    json_tmp = json_path.with_suffix(".json.tmp")
    json_tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    json_tmp.replace(json_path)

    csv_path = output_root / "timing_summary.csv"
    needs_rewrite_header = not csv_path.exists() or csv_path.stat().st_size == 0
    if not needs_rewrite_header:
        with csv_path.open("r", newline="", encoding="utf-8") as cf_chk:
            existing_hdr = next(csv.reader(cf_chk), [])
        if existing_hdr != SUMMARY_FIELDS:
            needs_rewrite_header = True
    mode = "w" if needs_rewrite_header else "a"
    with csv_path.open(mode, newline="", encoding="utf-8") as cf:
        w = csv.writer(cf)
        if needs_rewrite_header:
            w.writerow(SUMMARY_FIELDS)
        w.writerow([
            task_id, status, completed_cycles, kept_folders,
            "" if snap["avg_input_s"] is None else f"{snap['avg_input_s']:.9f}",
            "" if snap["avg_1f_s"] is None else f"{snap['avg_1f_s']:.9f}",
            "" if snap["avg_2f_s"] is None else f"{snap['avg_2f_s']:.9f}",
            snap["latest_harmonic"],
            "" if snap["latest_frame_s"] is None else f"{snap['latest_frame_s']:.9f}",
            f"{total_elapsed_s:.9f}", details,
            "" if avg_disk_write_s is None else f"{avg_disk_write_s:.9f}",
            "" if avg_wms_fit_s is None else f"{avg_wms_fit_s:.9f}",
            "" if proc["steady_wms_fit_s"] is None else f"{proc['steady_wms_fit_s']:.9f}",
            "" if avg_total_proc_s is None else f"{avg_total_proc_s:.9f}",
            "" if avg_cycle_acq_s is None else f"{avg_cycle_acq_s:.9f}",
            "" if avg_total_cycle_with_proc_s is None else f"{avg_total_cycle_with_proc_s:.9f}",
            proc["wms_fit_count"],
            "" if effective_throughput is None else f"{effective_throughput:.6f}",
        ])

    report_md = _build_timing_report_md(
        task_id, status, completed_cycles, kept_folders, total_elapsed_s, details,
        payload, proc, stage_stats,
    )
    md_path = output_root / "timing_report.md"
    md_tmp = md_path.with_suffix(".md.tmp")
    md_tmp.write_text(report_md, encoding="utf-8")
    md_tmp.replace(md_path)

    if print_summary:
        print("\n" + report_md, flush=True)
    return payload


def _timebase_matches(time_s: np.ndarray, expected_span_s: float, rel_tol: float = 0.15) -> bool:
    if len(time_s) < 2 or expected_span_s <= 0:
        return False
    span = float(time_s[-1] - time_s[0])
    return span > 0 and abs(span - expected_span_s) / expected_span_s <= rel_tol


class AdaptiveEMATraceAverage:
    def __init__(
        self,
        alpha: float = EMA_ALPHA,
        fast_alpha: float = EMA_FAST_ALPHA,
        jump_sigma: float = EMA_JUMP_SIGMA,
        min_var: float = EMA_MIN_VAR_V2,
        min_frames_for_jump: int = EMA_MIN_FRAMES_FOR_JUMP,
    ) -> None:
        alpha_f = float(alpha)
        fast_alpha_f = float(fast_alpha)
        jump_sigma_f = float(jump_sigma)
        min_var_f = float(min_var)
        min_frames_i = int(min_frames_for_jump)
        if not 0.0 < alpha_f <= 1.0:
            raise ValueError(f"alpha must be in (0, 1], got {alpha_f}.")
        if not alpha_f <= fast_alpha_f <= 1.0:
            raise ValueError(f"fast_alpha must be in [alpha, 1], got {fast_alpha_f}.")
        if jump_sigma_f <= 0.0:
            raise ValueError(f"jump_sigma must be > 0, got {jump_sigma_f}.")
        if min_var_f <= 0.0:
            raise ValueError(f"min_var must be > 0, got {min_var_f}.")
        if min_frames_i < 1:
            raise ValueError(f"min_frames_for_jump must be >= 1, got {min_frames_i}.")

        self.alpha = alpha_f
        self.fast_alpha = fast_alpha_f
        self.jump_sigma = jump_sigma_f
        self.min_var = min_var_f
        self.min_frames_for_jump = min_frames_i
        self.window_size = max(1, int(round((2.0 - self.alpha) / self.alpha)))
        self.reset()

    def reset(self) -> None:
        self.time_s: Optional[np.ndarray] = None
        self.ema: Optional[np.ndarray] = None
        self.ema_var: Optional[np.ndarray] = None
        self.frame_count = 0
        self.last_triggered = False
        self.last_alpha = self.alpha
        self.last_max_z = 0.0

    @property
    def mean(self) -> Optional[np.ndarray]:
        return self.ema

    def add(self, time_s: np.ndarray, values: np.ndarray) -> None:
        t_arr = np.asarray(time_s, dtype=float)
        v_arr = np.asarray(values, dtype=float)
        if len(t_arr) < 2 or len(v_arr) != len(t_arr):
            return
        if self.time_s is None or self.ema is None or self.ema_var is None:
            self.time_s, self.ema = t_arr.copy(), v_arr.copy()
            self.ema_var = np.full_like(v_arr, self.min_var, dtype=float)
            self.frame_count = 1
            self.last_triggered, self.last_alpha, self.last_max_z = False, self.alpha, 0.0
            return
        ref_span = float(self.time_s[-1] - self.time_s[0])
        if not _timebase_matches(t_arr, ref_span) or abs(float(t_arr[0] - self.time_s[0])) > 0.15 * max(ref_span, 1e-6):
            self.time_s, self.ema = t_arr.copy(), v_arr.copy()
            self.ema_var = np.full_like(v_arr, self.min_var, dtype=float)
            self.frame_count = 1
            self.last_triggered, self.last_alpha, self.last_max_z = False, self.alpha, 0.0
            return

        aligned = np.interp(self.time_s, t_arr, v_arr)
        diff = aligned - self.ema
        std = np.sqrt(np.maximum(self.ema_var, self.min_var))
        max_z = float(np.max(np.abs(diff) / std))
        triggered = max_z > self.jump_sigma and self.frame_count >= self.min_frames_for_jump
        a = self.fast_alpha if triggered else self.alpha
        self.ema = self.ema + a * diff
        self.ema_var = np.maximum((1.0 - a) * (self.ema_var + a * diff * diff), self.min_var)
        self.last_triggered, self.last_alpha, self.last_max_z = triggered, a, max_z
        self.frame_count += 1


def _format_frame_csv_chunk(
    frame_id: int, captured_at: str, harmonic: str, freq_hz: float,
    acq_s: float, time_s: np.ndarray, values: np.ndarray,
) -> str:
    prefix = f"{frame_id},{captured_at},{harmonic},{freq_hz},{acq_s:.9f},"
    return "".join(
        f"{prefix}{i},{time_s[i]:.12g},{values[i]:.12g}\n"
        for i in range(len(time_s))
    )


class RollingUnaveragedWindow:
    def __init__(self, max_frames: int = MAX_WINDOW_FRAMES) -> None:
        self.max_frames = min(max(1, max_frames), MAX_WINDOW_FRAMES)
        self.entries: Deque[Tuple[int, str, str, float, float, np.ndarray, np.ndarray]] = deque(
            maxlen=self.max_frames
        )
        self.csv_chunks: Deque[str] = deque(maxlen=self.max_frames)

    def add(
        self, frame_id: int, captured_at: str, harmonic: str, frequency_hz: float,
        acq_s: float, time_s: np.ndarray, values: np.ndarray,
        csv_chunk: Optional[str] = None,
    ) -> None:
        ts_c = time_s.copy()
        val_c = values.copy()
        self.entries.append((frame_id, captured_at, harmonic, frequency_hz, acq_s, ts_c, val_c))
        self.csv_chunks.append(
            csv_chunk if csv_chunk is not None else _format_frame_csv_chunk(
                frame_id, captured_at, harmonic, frequency_hz, acq_s, ts_c, val_c
            )
        )

    def clear(self) -> None:
        self.entries.clear()
        self.csv_chunks.clear()

    @property
    def frame_count(self) -> int:
        return len(self.entries)


def create_timestamp_folder(output_root: Path, captured_dt: datetime) -> Path:
    base = captured_dt.strftime("%Y-%m-%d_%H-%M-%S_%f")
    folder = output_root / base
    i = 1
    while folder.exists():
        folder = output_root / f"{base}_{i}"
        i += 1
    folder.mkdir(parents=True, exist_ok=False)
    return folder


def _prune_folders(history: Deque[Path], max_folders: int = MAX_SAVED_TIMESTAMP_FOLDERS) -> None:
    while len(history) > max_folders:
        oldest = history.popleft()
        if oldest.exists():
            shutil.rmtree(oldest, ignore_errors=True)


def _load_existing_timestamp_folders(output_root: Path) -> Deque[Path]:
    if not output_root.exists():
        return deque()
    folders = [
        p for p in output_root.iterdir()
        if p.is_dir() and p.name != "raw_unaveraged_data"
        and ((p / "1f_averaged.csv").exists() or (p / "2f_averaged.csv").exists())
    ]
    folders.sort(key=lambda p: p.name)
    hist: Deque[Path] = deque(folders)
    _prune_folders(hist)
    return hist


def _sync_from_existing_raw_window(
    csv_path: Path,
    average: AdaptiveEMATraceAverage,
    window: RollingUnaveragedWindow,
    expected_span_s: float = CAPTURE_SPAN_S,
) -> int:
    """Hydrate rolling EMA average and unaveraged window from prior CSV frames on disk."""
    if not csv_path.exists() or csv_path.stat().st_size == 0:
        return 0

    grouped: Dict[int, List[Tuple[int, str, str, float, float, float, float]]] = {}
    order: List[int] = []

    with csv_path.open("r", newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            try:
                fid = int(row["frame_id"])
                captured_at = row.get("captured_at", "")
                harmonic = row.get("harmonic", "")
                freq = float(row.get("lo_frequency_hz", "0") or 0.0)
                acq_s = float(row.get("acquisition_seconds", "0") or 0.0)
                sample_idx = int(row.get("sample_index", 0) or 0)
                t_val = float(row["time_s"])
                v_val = float(row["voltage_v"])
            except (KeyError, TypeError, ValueError):
                continue
            if fid not in grouped:
                grouped[fid] = []
                order.append(fid)
            grouped[fid].append((sample_idx, captured_at, harmonic, freq, acq_s, t_val, v_val))

    if not order:
        return 0

    order.sort()
    keep_ids = order[-window.max_frames :]
    compatible: List[Tuple[np.ndarray, np.ndarray]] = []
    for fid in keep_ids:
        samples = sorted(grouped[fid], key=lambda s: s[0])
        t_arr = np.asarray([s[5] for s in samples], dtype=float)
        if not _timebase_matches(t_arr, expected_span_s):
            continue
        _, captured_at, harmonic, freq, acq_s, _, _ = samples[0]
        v_arr = np.asarray([s[6] for s in samples], dtype=float)
        window.add(fid, captured_at, harmonic, freq, acq_s, t_arr, v_arr)
        compatible.append((t_arr, v_arr))

    for t_arr, v_arr in compatible[-average.window_size :]:
        average.add(t_arr, v_arr)

    return max(order)


def _read_latest_raw_frame(
    path: Path, tail_bytes: int = 512_000
) -> Tuple[Optional[np.ndarray], Optional[np.ndarray]]:
    """Read only the latest frame from the tail of a raw CSV, sorted by sample_index."""
    if not path.exists() or path.stat().st_size == 0:
        return None, None
    size = path.stat().st_size
    with path.open("rb") as fb:
        header_line = fb.readline().decode("utf-8", errors="ignore").strip()
        if not header_line:
            return None, None
        header_end = fb.tell()
        start_pos = max(header_end, size - tail_bytes)
        fb.seek(start_pos)
        if start_pos > header_end:
            fb.readline()  # discard partial first line
        chunk = fb.read().decode("utf-8", errors="ignore")
    if not chunk.strip():
        return None, None

    reader = csv.DictReader([header_line, *chunk.splitlines()])
    last_fid: Optional[int] = None
    grouped: Dict[int, List[Tuple[int, float, float]]] = {}
    for row in reader:
        try:
            fid = int(row["frame_id"])
            sample_idx = int(row.get("sample_index", len(grouped.get(fid, []))))
            t_val = float(row["time_s"])
            v_val = float(row["voltage_v"])
        except (KeyError, TypeError, ValueError):
            continue
        if last_fid is None or fid >= last_fid:
            last_fid = fid
        grouped.setdefault(fid, []).append((sample_idx, t_val, v_val))

    if last_fid is None or last_fid not in grouped:
        return None, None
    samples = sorted(grouped[last_fid], key=lambda s: s[0])
    return (
        np.asarray([s[1] for s in samples], dtype=float),
        np.asarray([s[2] for s in samples], dtype=float),
    )


def _read_two_col_csv(
    path: Path, val_col: str
) -> Tuple[Optional[np.ndarray], Optional[np.ndarray], int, Optional[int]]:
    if not path.exists() or path.stat().st_size == 0:
        return None, None, 0, None
    ts, vs = [], []
    frames_avg, last_fid = 0, None
    with path.open("r", newline="", encoding="utf-8") as f:
        for idx, row in enumerate(csv.DictReader(f)):
            try:
                ts.append(float(row["time_s"]))
                vs.append(float(row[val_col]))
                if idx == 0:
                    if row.get("frames_averaged"):
                        frames_avg = int(float(row["frames_averaged"]))
                    if row.get("last_frame_id"):
                        last_fid = int(float(row["last_frame_id"]))
            except (KeyError, TypeError, ValueError):
                continue
    return (
        (np.asarray(ts, dtype=float), np.asarray(vs, dtype=float), frames_avg, last_fid)
        if ts else (None, None, 0, last_fid)
    )


def _load_latest_cached_payload(output_root: Path) -> Optional[Dict[str, Any]]:
    folders = _load_existing_timestamp_folders(output_root)
    if not folders:
        return None
    latest = folders[-1]
    t_1f, y_1f, f_1f, lid_1f = _read_two_col_csv(latest / "1f_averaged.csv", "average_voltage_v")
    t_2f, y_2f, f_2f, lid_2f = _read_two_col_csv(latest / "2f_averaged.csv", "average_voltage_v")
    t_in, y_in, in_fid = None, None, None
    in_path = latest / "input.csv"
    if in_path.exists() and in_path.stat().st_size > 0:
        samples = []
        with in_path.open("r", newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                try:
                    if in_fid is None and row.get("frame_id"):
                        in_fid = int(float(row["frame_id"]))
                    samples.append(
                        (int(row.get("sample_index", len(samples))), float(row["time_s"]), float(row["voltage_v"]))
                    )
                except (KeyError, TypeError, ValueError):
                    continue
        if samples:
            samples.sort(key=lambda s: s[0])
            t_in = np.asarray([s[1] for s in samples], dtype=float)
            y_in = np.asarray([s[2] for s in samples], dtype=float)
    raw_dir = output_root / "raw_unaveraged_data"
    t_r1, y_r1 = _read_latest_raw_frame(raw_dir / "1f_100_frames.csv")
    t_r2, y_r2 = _read_latest_raw_frame(raw_dir / "2f_100_frames.csv")
    ref_span_1f = float(t_1f[-1] - t_1f[0]) if (t_1f is not None and len(t_1f) >= 2) else CAPTURE_SPAN_S
    ref_span_2f = float(t_2f[-1] - t_2f[0]) if (t_2f is not None and len(t_2f) >= 2) else CAPTURE_SPAN_S
    if t_r1 is not None and not _timebase_matches(t_r1, ref_span_1f):
        t_r1, y_r1 = None, None
    if t_r2 is not None and not _timebase_matches(t_r2, ref_span_2f):
        t_r2, y_r2 = None, None

    time_s = t_in if t_in is not None else (t_1f if t_1f is not None else t_2f)
    if time_s is None:
        return None
    cycle_num = max([c for c in (lid_1f, lid_2f, in_fid) if c and c > 0] or [len(folders)])
    return {
        "cycle": cycle_num, "kept_folders": len(folders), "folder": latest.name,
        "time_s": time_s, "input_v": y_in,
        "1f_avg_t": t_1f if t_1f is not None else time_s, "1f_avg": y_1f,
        "2f_avg_t": t_2f if t_2f is not None else time_s, "2f_avg": y_2f,
        "1f_raw_t": t_r1 if t_r1 is not None else (t_1f if t_1f is not None else time_s), "1f_raw": y_r1,
        "2f_raw_t": t_r2 if t_r2 is not None else (t_2f if t_2f is not None else time_s), "2f_raw": y_r2,
        "1f_frames": f_1f, "2f_frames": f_2f,
        "1f_freq_hz": SINE_FREQUENCY_HZ, "2f_freq_hz": 2.0 * SINE_FREQUENCY_HZ,
        "avg_window": MAX_AVERAGE_FRAMES, "source": "cached",
    }


def _validate_single_monitor_frame(data: Dict[str, Sequence[float]]) -> Tuple[np.ndarray, np.ndarray]:
    t = np.asarray(data["time"], dtype=float)
    y = np.asarray(data["ch1"], dtype=float)
    if len(t) != SAMPLE_COUNT or len(y) != SAMPLE_COUNT or not (np.all(np.isfinite(t)) and np.all(np.isfinite(y))) or np.any(np.diff(t) <= 0):
        raise RuntimeError("Lock-In returned an empty or invalid monitor frame.")
    return t, y


def _validate_monitor_frame(data: Dict[str, Sequence[float]]) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    t = np.asarray(data["time"], dtype=float)
    ch1 = np.asarray(data["ch1"], dtype=float)
    ch2 = np.asarray(data["ch2"], dtype=float)
    if (
        len(t) != SAMPLE_COUNT or len(ch1) != SAMPLE_COUNT or len(ch2) != SAMPLE_COUNT
        or not (np.all(np.isfinite(t)) and np.all(np.isfinite(ch1)) and np.all(np.isfinite(ch2)))
        or np.any(np.diff(t) <= 0)
    ):
        raise RuntimeError("Lock-In returned an empty or invalid monitor frame.")
    return t, ch1, ch2


def _write_single_frame_csv(
    path: Path, frame_id: int, captured_at: str, harmonic: str, freq_hz: float,
    acq_s: float, time_s: np.ndarray, values: np.ndarray,
) -> str:
    chunk = _format_frame_csv_chunk(frame_id, captured_at, harmonic, freq_hz, acq_s, time_s, values)
    tmp = path.with_suffix(".csv.tmp")
    with tmp.open("w", newline="", encoding="utf-8") as cf:
        cf.write(",".join(FRAME_FIELDS) + "\n")
        cf.write(chunk)
    tmp.replace(path)
    return chunk


def _write_unaveraged_window_csv(path: Path, window: RollingUnaveragedWindow) -> None:
    tmp = path.with_suffix(".csv.tmp")
    chunks = (
        window.csv_chunks
        if len(window.csv_chunks) == len(window.entries)
        else [
            _format_frame_csv_chunk(fid, ca, h, fhz, acq, ts, vals)
            for fid, ca, h, fhz, acq, ts, vals in window.entries
        ]
    )
    with tmp.open("w", newline="", encoding="utf-8") as cf:
        cf.write(",".join(FRAME_FIELDS) + "\n")
        cf.writelines(chunks)
    tmp.replace(path)


def _timed(
    timing_log: Optional[TimingLog], stage: str, op: Callable[[], T],
    harmonic: str = "", frame_id: int = 0, details: str = "",
) -> T:
    t0 = time.perf_counter()
    try:
        res = op()
    except Exception as exc:
        if timing_log:
            timing_log.record(
                stage, time.perf_counter() - t0, harmonic=harmonic, frame_id=frame_id,
                status="failed", details=f"{details}; {type(exc).__name__}: {exc}".strip("; "),
            )
        raise
    if timing_log:
        timing_log.record(stage, time.perf_counter() - t0, harmonic=harmonic, frame_id=frame_id, details=details)
    return res


def _configure_lockin(
    lockin: LockInAmp, timing_log: Optional[TimingLog] = None,
    lo_frequency_hz: float = SINE_FREQUENCY_HZ, configure_frontend: bool = True,
    harmonic_label: str = "", monitor_channels: int = 2, monitor1_source: str = "Input1",
    filter_hz: float = LOCKIN_FILTER_HZ, capture_span_s: float = CAPTURE_SPAN_S,
) -> None:
    if configure_frontend:
        _timed(
            timing_log, "configure_input_frontend",
            lambda: lockin.set_frontend(channel=1, coupling=INPUT_COUPLING, impedance=INPUT_IMPEDANCE, attenuation=INPUT_ATTENUATION),
            harmonic=harmonic_label,
        )
    _timed(
        timing_log, "configure_demodulation",
        lambda: lockin.set_demodulation(mode="Internal", frequency=lo_frequency_hz, phase=LOCKIN_PHASE_DEG),
        harmonic=harmonic_label,
    )
    flt = _timed(timing_log, "configure_filter", lambda: lockin.set_filter(corner_frequency=filter_hz, slope=LOCKIN_FILTER_SLOPE), harmonic=harmonic_label)
    _timed(timing_log, "configure_polar_mode", lambda: lockin.set_polar_mode(range=POLAR_RANGE), harmonic=harmonic_label)
    _timed(timing_log, "configure_outputs", lambda: lockin.set_outputs(main="R", aux="Theta"), harmonic=harmonic_label)
    _timed(timing_log, "configure_gain", lambda: lockin.set_gain(main=LOCKIN_MAIN_GAIN_DB, aux=0.0), harmonic=harmonic_label)
    _timed(timing_log, "configure_monitor_1", lambda: lockin.set_monitor(1, monitor1_source), harmonic=harmonic_label)
    if monitor_channels >= 2:
        _timed(timing_log, "configure_monitor_2", lambda: lockin.set_monitor(2, "MainOutput"), harmonic=harmonic_label)
    _timed(
        timing_log, "configure_timebase",
        lambda: lockin.set_timebase(0.0, capture_span_s),
        harmonic=harmonic_label,
        details=f"start_s=0.0; stop_s={capture_span_s}; span_s={capture_span_s}",
    )
    _timed(timing_log, "configure_trigger", lambda: lockin.set_trigger(mode="Auto", source="ProbeA", level=0.0), harmonic=harmonic_label)
    if timing_log:
        timing_log.record("configuration_complete", 0.0, harmonic=harmonic_label, details=f"corner_hz={flt['corner_frequency']}")


def _calibrate_near_peak_trigger(
    calibration_frames: Sequence[np.ndarray],
    targets: Sequence[Tuple[str, LockInAmp]],
    timing_log: Optional[TimingLog] = None,
    margin_v: float = TRIGGER_PEAK_MARGIN_V,
) -> float:
    stacked = np.concatenate([np.asarray(a, dtype=float) for a in calibration_frames])
    max_v = float(np.max(stacked))
    if not (-5.0 <= max_v <= 5.0):
        raise RuntimeError(f"Input 1 peak {max_v:.6g} V outside trigger range (-5 to 5 V).")
    p90 = float(np.percentile(stacked, 90.0))
    level_v = float(np.clip(max(p90, max_v - margin_v), -TRIGGER_CLAMP_V, TRIGGER_CLAMP_V))
    for label, inst in targets:
        def _apply(i: LockInAmp = inst, lvl: float = level_v) -> None:
            for kwargs in (
                {"type": "Edge", "source": "ProbeA", "level": lvl, "mode": "Normal", "edge": "Rising", "hysteresis": TRIGGER_HYSTERESIS_V},
                {"type": "Edge", "source": "ProbeA", "level": lvl, "mode": "Auto", "edge": "Rising", "hysteresis": TRIGGER_HYSTERESIS_V},
                {"type": "Edge", "source": "ProbeA", "level": lvl, "mode": "Auto", "edge": "Rising"},
                {"mode": "Auto", "source": "ProbeA", "level": lvl},
            ):
                try:
                    i.set_trigger(**kwargs)
                    return
                except TypeError:
                    continue
        _timed(timing_log, "set_near_peak_trigger", _apply, harmonic=label, details=f"level_v={level_v:.6g}; p90={p90:.6g}; max_v={max_v:.6g}")
    return level_v


def _calibrate_dual_output_triggers(
    lockin_1f: LockInAmp,
    lockin_2f: LockInAmp,
    timing_log: Optional[TimingLog] = None,
    peak_fraction: float = 0.78,
) -> Dict[str, float]:
    """Hardware-lock each dual-mode slot near its own MainOutput peak rising edge.

    Uses mode='Auto' so Moku:Go freezes cleanly on the peak when present, yet never
    hangs for 60 s if the optical signal temporarily unlocks or drops flat.
    """
    levels: Dict[str, float] = {}
    for label, inst in (("1f", lockin_1f), ("2f", lockin_2f)):
        try:
            raw = inst.get_data(wait_reacquire=True, timeout=GET_DATA_TIMEOUT_S)
            _, y = _validate_single_monitor_frame(raw)
            v_min = float(np.min(y))
            v_max = float(np.max(y))
            ptp = v_max - v_min
        except Exception:
            v_min, v_max, ptp = 0.0, 0.0, 0.0

        if ptp >= 0.002 and -5.0 <= v_min and v_max <= 5.0:
            lvl = float(np.clip(v_min + peak_fraction * ptp, -TRIGGER_CLAMP_V, TRIGGER_CLAMP_V))
            hyst = float(np.clip(0.08 * ptp, 0.0005, 0.01))
            details = f"level_v={lvl:.6g}; min_v={v_min:.6g}; max_v={v_max:.6g}; ptp_v={ptp:.6g}; mode=Auto"
        else:
            lvl = 0.0
            hyst = 0.001
            details = f"level_v=0.0; ptp_v={ptp:.6g}; fallback=flat_signal; mode=Auto"

        def _apply(i: LockInAmp = inst, level_val: float = lvl, hyst_val: float = hyst, has_sig: bool = (ptp >= 0.002)) -> None:
            if not has_sig:
                i.set_trigger(mode="Auto", source="ProbeA", level=0.0)
                return
            for kwargs in (
                {"type": "Edge", "source": "ProbeA", "level": level_val, "mode": "Auto", "edge": "Rising", "hysteresis": hyst_val},
                {"type": "Edge", "source": "ProbeA", "level": level_val, "mode": "Auto", "edge": "Rising"},
                {"mode": "Auto", "source": "ProbeA", "level": level_val},
            ):
                try:
                    i.set_trigger(**kwargs)
                    return
                except TypeError:
                    continue

        _timed(timing_log, "set_dual_output_peak_trigger", _apply, harmonic=label, details=details)
        levels[label] = lvl
    return levels


class _AsyncDiskWriter:
    def __init__(
        self, universal_root: Path, timing_log: TimingLog, saved_folders: Deque[Path],
        windows: Dict[str, RollingUnaveragedWindow], win_paths: Dict[str, Path], write_every: int,
        auto_wms_fit: bool = DEFAULT_AUTO_WMS_FIT,
    ) -> None:
        self.universal_root, self.timing_log, self.saved_folders = universal_root, timing_log, saved_folders
        self.windows, self.win_paths, self.write_every = windows, win_paths, write_every
        self.auto_wms_fit = bool(auto_wms_fit)
        self._wms_warm_guess: Optional[Tuple[float, float]] = None
        self._q: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue(maxsize=16)
        self._error: Optional[BaseException] = None
        self._last_cycle = 0
        self._t = threading.Thread(target=self._run, name="lockin-writer", daemon=True)
        self._t.start()

    def submit(self, job: Dict[str, Any]) -> None:
        if self._error is not None:
            raise self._error
        self._q.put(job)

    def _run(self) -> None:
        try:
            while True:
                job = self._q.get()
                if job is None:
                    self._q.task_done()
                    break
                try:
                    self._process(job)
                finally:
                    self._q.task_done()
        except BaseException as exc:
            self._error = exc
            _log_err("writer", exc)

    def _process(self, job: Dict[str, Any]) -> None:
        t_proc_start = time.perf_counter()
        cid, scid, dt = job["cycle_count"], job["session_cycles"], job["cycle_dt"]
        results, snaps, meta = job["cycle_results"], job["avg_snapshots"], job["avg_meta"]
        tdir = _timed(self.timing_log, "create_timestamp_folder", lambda: create_timestamp_folder(self.universal_root, dt), frame_id=cid)
        for h, _ in HARMONICS:
            fhz, acq, ca, ts, _inv, mv = results[h]
            at, am = snaps[h]
            fc, ws = meta[h]
            avg_path = tdir / f"{h}_averaged.csv"

            def _save_avg(p: Path = avg_path, t: np.ndarray = at, m: np.ndarray = am, c: int = fc, w_sz: int = ws, k: int = cid) -> None:
                tmp = p.with_suffix(".csv.tmp")
                with tmp.open("w", newline="", encoding="utf-8") as cf:
                    w = csv.writer(cf)
                    w.writerow(MINIMAL_AVERAGE_FIELDS)
                    w.writerows(
                        [[f"{t[i]:.12g}", f"{m[i]:.12g}", c if i == 0 else "", w_sz if i == 0 else "", k if i == 0 else "", 0 if i == 0 else ""] for i in range(len(t))]
                    )
                tmp.replace(p)

            _timed(self.timing_log, "save_averaged_frame", _save_avg, harmonic=h, frame_id=cid)
            raw_chunk = _timed(
                self.timing_log,
                "save_raw_frame",
                lambda h=h, fhz=fhz, acq=acq, ca=ca, ts=ts, mv=mv: _write_single_frame_csv(
                    tdir / f"{h}_raw.csv", cid, ca, h, fhz, acq, ts, mv
                ),
                harmonic=h,
                frame_id=cid,
            )
            self.windows[h].add(cid, ca, h, fhz, acq, ts, mv, csv_chunk=raw_chunk)
        if scid % self.write_every == 0:
            for h in ("1f", "2f"):
                _timed(self.timing_log, "save_unaveraged_window_csv", lambda h=h: _write_unaveraged_window_csv(self.win_paths[h], self.windows[h]), harmonic=h, frame_id=cid)
        fhz, acq, ca, ts, inv, _ = results["1f"]
        _timed(self.timing_log, "save_input_frame", lambda: _write_single_frame_csv(tdir / "input.csv", cid, ca, "input", fhz, acq, ts, inv), harmonic="input", frame_id=cid)
        frame_meta = job.get("frame_meta")
        if frame_meta is None:
            f1, acq1, ca1, t1, in1, mv1 = results["1f"]
            f2, acq2, _ca2, t2, _in2, mv2 = results["2f"]
            frame_meta = {
                "frame_id": cid,
                "session_cycle": scid,
                "captured_at": ca1,
                "1f_freq_hz": float(f1),
                "2f_freq_hz": float(f2),
                "1f_acq_s": float(acq1),
                "2f_acq_s": float(acq2),
                "1f_frames_averaged": int(meta["1f"][0]),
                "2f_frames_averaged": int(meta["2f"][0]),
                "average_window_frames": int(meta["1f"][1]),
                "1f_peak_mv": float(np.max(mv1) * 1e3),
                "1f_t_peak_ms": float(t1[int(np.argmax(mv1))] * 1e3),
                "2f_peak_mv": float(np.max(mv2) * 1e3),
                "2f_t_peak_ms": float(t2[int(np.argmax(mv2))] * 1e3),
                "input_peak_mv": float(np.max(in1) * 1e3),
            }

        def _save_meta(p: Path = tdir / "frame_meta.json", payload: Dict[str, Any] = frame_meta) -> None:
            tmp = p.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp.replace(p)

        _timed(self.timing_log, "save_frame_meta", _save_meta, harmonic="all", frame_id=cid)
        disk_write_s = time.perf_counter() - t_proc_start
        LATEST_TIMING_TRACKER.record_processing("disk_write", disk_write_s)
        wms_fit_s = 0.0
        if self.auto_wms_fit:
            t_wms0 = time.perf_counter()
            def _save_wms_processed() -> None:
                try:
                    import wms_autofit as wms
                    r1f_avg = np.asarray(snaps["1f"][1], dtype=float)
                    r2f_avg = np.asarray(snaps["2f"][1], dtype=float)
                    pd_trace = np.asarray(job.get("pd_crop", inv), dtype=float)
                    use_warm = self._wms_warm_guess is not None
                    guess = self._wms_warm_guess if use_warm else (0.8, 1.5)
                    res = wms.fit_wms_1f(
                        r1f=r1f_avg,
                        r2f=r2f_avg,
                        pd_signal=pd_trace,
                        initial_guess=guess,
                        target_points=100,
                        warm_start=use_warm,
                    )
                    wms.save_fit_outputs(res, tdir)
                    if (
                        np.isfinite(res.pressure_atm)
                        and np.isfinite(res.mole_percent)
                        and 1e-4 < res.pressure_atm < 50.0
                        and 0.0 <= res.mole_percent <= 100.0
                    ):
                        self._wms_warm_guess = (float(res.pressure_atm), float(res.mole_percent))
                except Exception as exc:
                    err_path = tdir / "wms_fit.json"
                    err_tmp = err_path.with_suffix(".json.tmp")
                    err_tmp.write_text(
                        json.dumps({"status": "failed", "error": f"{type(exc).__name__}: {exc}"}, indent=2),
                        encoding="utf-8",
                    )
                    err_tmp.replace(err_path)
                    _log_err("auto-wms-fit", exc)

            _timed(self.timing_log, "save_wms_fit", _save_wms_processed, harmonic="1f", frame_id=cid)
            wms_fit_s = time.perf_counter() - t_wms0
            LATEST_TIMING_TRACKER.record_processing("wms_fit", wms_fit_s)
        LATEST_TIMING_TRACKER.record_processing("processing_total", time.perf_counter() - t_proc_start)
        self.saved_folders.append(tdir)
        _prune_folders(self.saved_folders)
        self._last_cycle = cid

    def close(self, flush_windows: bool) -> Optional[BaseException]:
        self._q.put(None)
        self._t.join(timeout=30.0)
        if flush_windows and self._last_cycle > 0 and self._error is None:
            try:
                for h in ("1f", "2f"):
                    _timed(
                        self.timing_log,
                        "save_unaveraged_window_csv",
                        lambda h=h: _write_unaveraged_window_csv(self.win_paths[h], self.windows[h]),
                        harmonic=h,
                        frame_id=self._last_cycle,
                    )
            except Exception as exc:
                self._error = exc
                _log_err("writer-flush", exc)
        return self._error


class MokuSessionHolder:
    """Keeps the configured Moku connection warm across Stop/Start cycles inside the GUI."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.owner: Any = None
        self.lockin_1f: Any = None
        self.lockin_2f: Any = None
        self.ip_address: str = ""
        self.capture_mode: str = ""
        self.cal_input_t: Optional[np.ndarray] = None
        self.cal_input_v: Optional[np.ndarray] = None
        self.cal_trough_idx: int = 0
        self.ref_input_rolled: Optional[np.ndarray] = None
        self.cur_freq: float = SINE_FREQUENCY_HZ
        self.f_1f_hz: float = SINE_FREQUENCY_HZ
        self.f_2f_hz: float = 2.0 * SINE_FREQUENCY_HZ
        self.f_ramp_hz: Optional[float] = None
        self.filter_hz: float = LOCKIN_FILTER_HZ
        self.capture_span_s: float = CAPTURE_SPAN_S

    def matches(self, ip_address: str, capture_mode: str) -> bool:
        with self._lock:
            return (
                self.owner is not None
                and self.lockin_1f is not None
                and self.ip_address == ip_address
                and self.capture_mode == capture_mode
            )

    def info(self) -> Tuple[bool, str, str]:
        with self._lock:
            return (self.owner is not None, self.ip_address, self.capture_mode)

    def store(
        self,
        owner: Any,
        lockin_1f: Any,
        lockin_2f: Any,
        ip_address: str,
        capture_mode: str,
        cal_input_t: Optional[np.ndarray],
        cal_input_v: Optional[np.ndarray],
        cal_trough_idx: int,
        ref_input_rolled: Optional[np.ndarray],
        cur_freq: float,
        f_1f_hz: float = SINE_FREQUENCY_HZ,
        f_2f_hz: float = 2.0 * SINE_FREQUENCY_HZ,
        f_ramp_hz: Optional[float] = None,
        filter_hz: float = LOCKIN_FILTER_HZ,
        capture_span_s: float = CAPTURE_SPAN_S,
    ) -> None:
        with self._lock:
            self.owner = owner
            self.lockin_1f = lockin_1f
            self.lockin_2f = lockin_2f
            self.ip_address = ip_address
            self.capture_mode = capture_mode
            self.cal_input_t = cal_input_t
            self.cal_input_v = cal_input_v
            self.cal_trough_idx = cal_trough_idx
            self.ref_input_rolled = ref_input_rolled
            self.cur_freq = cur_freq
            self.f_1f_hz = f_1f_hz
            self.f_2f_hz = f_2f_hz
            self.f_ramp_hz = f_ramp_hz
            self.filter_hz = filter_hz
            self.capture_span_s = capture_span_s

    def update_freq(self, cur_freq: float) -> None:
        with self._lock:
            self.cur_freq = cur_freq

    def update_profile(
        self,
        f_1f_hz: float,
        f_2f_hz: float,
        f_ramp_hz: Optional[float],
        filter_hz: float,
        capture_span_s: float,
        cur_freq: float,
        cal_input_t: Optional[np.ndarray] = None,
        cal_input_v: Optional[np.ndarray] = None,
        cal_trough_idx: Optional[int] = None,
        ref_input_rolled: Optional[np.ndarray] = None,
    ) -> None:
        with self._lock:
            self.f_1f_hz = f_1f_hz
            self.f_2f_hz = f_2f_hz
            self.f_ramp_hz = f_ramp_hz
            self.filter_hz = filter_hz
            self.capture_span_s = capture_span_s
            self.cur_freq = cur_freq
            if cal_input_t is not None:
                self.cal_input_t = cal_input_t
            if cal_input_v is not None:
                self.cal_input_v = cal_input_v
            if cal_trough_idx is not None:
                self.cal_trough_idx = cal_trough_idx
            if ref_input_rolled is not None:
                self.ref_input_rolled = ref_input_rolled

    def release(
        self, timing_log: Optional[TimingLog] = None, skip_rpc: bool = False
    ) -> Optional[BaseException]:
        with self._lock:
            owner = self.owner
            self.owner = None
            self.lockin_1f = None
            self.lockin_2f = None
            self.ip_address = ""
            self.capture_mode = ""
            self.cal_input_t = None
            self.cal_input_v = None
            self.cal_trough_idx = 0
            self.ref_input_rolled = None
            self.cur_freq = SINE_FREQUENCY_HZ
            self.f_1f_hz = SINE_FREQUENCY_HZ
            self.f_2f_hz = 2.0 * SINE_FREQUENCY_HZ
            self.f_ramp_hz = None
            self.filter_hz = LOCKIN_FILTER_HZ
            self.capture_span_s = CAPTURE_SPAN_S
        if owner is None or skip_rpc:
            return None
        try:
            # Cap release socket timeout so closing the GUI never hangs 15 s on a dead cable.
            if hasattr(owner, "set_connect_timeout"):
                owner.set_connect_timeout(2.0)
            if hasattr(owner, "set_read_timeout"):
                owner.set_read_timeout(2.0)
        except Exception:
            pass
        try:
            if timing_log is not None:
                _timed(timing_log, "release_lockin_ownership", owner.relinquish_ownership)
            else:
                owner.relinquish_ownership()
            return None
        except Exception as exc:
            if _is_link_drop_error(exc):
                print(f"[relinquish] {_friendly_moku_error(exc)}", file=sys.stderr, flush=True)
            else:
                _log_err("relinquish", exc)
            return exc


def run_capture(
    ip_address: str,
    output_root: Path,
    task_id: str,
    stop_event: threading.Event,
    average_window: int = MAX_AVERAGE_FRAMES,
    max_valid_cycles: Optional[int] = None,
    window_write_every: int = DEFAULT_WINDOW_WRITE_EVERY,
    ema_alpha: float = EMA_ALPHA,
    ema_fast_alpha: float = EMA_FAST_ALPHA,
    ema_jump_sigma: float = EMA_JUMP_SIGMA,
    capture_mode: str = DEFAULT_CAPTURE_MODE,
    roll_to_trough: bool = True,
    auto_detect: bool = AUTO_DETECT_DEFAULT,
    auto_wms_fit: bool = DEFAULT_AUTO_WMS_FIT,
    isolate_features: bool = DEFAULT_ISOLATE_FEATURES,
    timing_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    frame_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    session_holder: Optional[MokuSessionHolder] = None,
    state_callback: Optional[Callable[[str, str], None]] = None,
    profile_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> None:
    if capture_mode not in CAPTURE_MODES:
        raise ValueError(f"capture_mode must be one of {CAPTURE_MODES}.")
    if window_write_every < 1:
        raise ValueError("window_write_every must be at least 1.")
    if max_valid_cycles is not None and max_valid_cycles < 1:
        raise ValueError("max_valid_cycles must be at least 1 when specified.")
    universal_root = universal_lockin_only_root(output_root)
    universal_root.mkdir(parents=True, exist_ok=True)
    raw_dir = universal_root / "raw_unaveraged_data"
    raw_dir.mkdir(parents=True, exist_ok=True)
    LATEST_TIMING_TRACKER.reset()
    timing_log = TimingLog(universal_root / "task_timing.csv", task_id)
    owner: Any = None
    lockin_1f: Any = None
    lockin_2f: Any = None
    reused_session = False
    status, details = "stopped", ""
    saved_folders = _load_existing_timestamp_folders(universal_root)
    avgs = {h: AdaptiveEMATraceAverage(ema_alpha, ema_fast_alpha, ema_jump_sigma) for h in ("1f", "2f")}
    win_cap = min(max(1, average_window), MAX_WINDOW_FRAMES)
    windows = {h: RollingUnaveragedWindow(win_cap) for h in ("1f", "2f")}
    win_paths = {h: raw_dir / f"{h}_100_frames.csv" for h in ("1f", "2f")}
    active_f1_hz = SINE_FREQUENCY_HZ
    active_f2_hz = 2.0 * SINE_FREQUENCY_HZ
    active_ramp_hz: Optional[float] = None
    active_filter_hz = LOCKIN_FILTER_HZ
    active_span_s = CAPTURE_SPAN_S
    active_trigger_note = ""
    active_harmonics: Tuple[Tuple[str, float], ...] = (("1f", active_f1_hz), ("2f", active_f2_hz))
    last_ids = [
        _sync_from_existing_raw_window(win_paths[h], avgs[h], windows[h], expected_span_s=active_span_s)
        for h in ("1f", "2f")
    ]
    writer = _AsyncDiskWriter(
        universal_root, timing_log, saved_folders, windows, win_paths, window_write_every,
        auto_wms_fit=auto_wms_fit,
    )
    cycle_count = max(len(saved_folders), *last_ids)
    session_cycles = 0
    cal_input_t: Optional[np.ndarray] = None
    cal_input_v: Optional[np.ndarray] = None
    cal_trough_idx: int = 0
    ref_input_rolled: Optional[np.ndarray] = None
    cur_freq = active_f1_hz
    shift_monitor = _InputFrequencyShiftMonitor()
    dual_drift_streak = 0
    cached_dual_trig_lvls: Dict[str, float] = {}

    def _emit_state(kind: str, text: str) -> None:
        if state_callback is not None:
            state_callback(kind, text)

    def _emit_profile(prof: Dict[str, Any]) -> None:
        nonlocal active_trigger_note
        if prof.get("trigger_note"):
            active_trigger_note = str(prof["trigger_note"])
        if profile_callback is not None:
            profile_callback(prof)

    def _apply_detected_profile(
        prof: Dict[str, Any],
        reconfigure_hw: bool,
        recalibrate_trigger: bool,
        reset_avgs: bool,
    ) -> None:
        nonlocal active_f1_hz, active_f2_hz, active_ramp_hz, active_filter_hz, active_span_s
        nonlocal active_harmonics, cur_freq, cal_input_t, cal_input_v, cal_trough_idx, ref_input_rolled

        new_f1 = float(prof["f_1f_hz"])
        new_f2 = float(prof["f_2f_hz"])
        new_ramp = prof.get("f_ramp_hz")
        new_flt = float(prof["filter_hz"])
        new_span = float(prof["capture_span_s"])

        changed_f1 = abs(new_f1 - active_f1_hz) > max(1.0, 0.002 * active_f1_hz)
        changed_flt = abs(new_flt - active_filter_hz) > max(1.0, 0.01 * active_filter_hz)
        changed_span = abs(new_span - active_span_s) > max(0.0005, 0.02 * active_span_s)

        active_f1_hz = new_f1
        active_f2_hz = new_f2
        active_ramp_hz = new_ramp
        active_filter_hz = new_flt
        active_span_s = new_span
        active_harmonics = (("1f", active_f1_hz), ("2f", active_f2_hz))

        if reconfigure_hw and lockin_1f is not None:
            if capture_mode == "dual" and lockin_2f is not None:
                if changed_f1 or cur_freq != active_f1_hz:
                    lockin_1f.set_demodulation(mode="Internal", frequency=active_f1_hz, phase=LOCKIN_PHASE_DEG)
                    lockin_2f.set_demodulation(mode="Internal", frequency=active_f2_hz, phase=LOCKIN_PHASE_DEG)
                    cur_freq = active_f1_hz
                if changed_flt:
                    lockin_1f.set_filter(corner_frequency=active_filter_hz, slope=LOCKIN_FILTER_SLOPE)
                    lockin_2f.set_filter(corner_frequency=active_filter_hz, slope=LOCKIN_FILTER_SLOPE)
                if changed_span or recalibrate_trigger:
                    lockin_1f.set_timebase(0.0, active_span_s)
                    lockin_2f.set_timebase(0.0, active_span_s)
            else:
                if changed_f1 or cur_freq != active_f1_hz:
                    lockin_1f.set_demodulation(mode="Internal", frequency=active_f1_hz, phase=LOCKIN_PHASE_DEG)
                    cur_freq = active_f1_hz
                if changed_flt:
                    lockin_1f.set_filter(corner_frequency=active_filter_hz, slope=LOCKIN_FILTER_SLOPE)
                if changed_span or recalibrate_trigger:
                    lockin_1f.set_timebase(0.0, active_span_s)

        if recalibrate_trigger and lockin_1f is not None:
            cal_frames = []
            cal_times = []
            for idx in range(TRIGGER_CALIBRATION_FRAMES):
                t_cal0 = time.perf_counter()
                raw_cal = lockin_1f.get_data(wait_reacquire=True, timeout=GET_DATA_TIMEOUT_S)
                cal_dur = time.perf_counter() - t_cal0
                t_cal, v_cal = _validate_single_monitor_frame(raw_cal) if capture_mode == "dual" else _validate_monitor_frame(raw_cal)[:2]
                cal_times.append(t_cal)
                cal_frames.append(v_cal)
                timing_log.record("trigger_calibration_acquisition", cal_dur, harmonic="calibration", frame_id=idx + 1)
            cal_input_t = cal_times[-1].copy()
            cal_input_v = cal_frames[-1].copy()
            cal_trough_idx = _find_ramp_trough_index(cal_input_v)
            ref_input_rolled = np.roll(cal_input_v, -cal_trough_idx)
            if capture_mode == "dual" and lockin_2f is not None:
                lockin_1f.set_monitor(1, "MainOutput")
                lockin_1f.set_trigger(mode="Auto", source="ProbeA", level=0.0)
                lockin_2f.set_trigger(mode="Auto", source="ProbeA", level=0.0)
                trig_lvls = _calibrate_dual_output_triggers(lockin_1f, lockin_2f, timing_log)
                cached_dual_trig_lvls.update(trig_lvls)
                prof["trigger_note"] = f"1f {trig_lvls['1f']*1e3:.1f} mV · 2f {trig_lvls['2f']*1e3:.1f} mV"
            else:
                in_lvl = _calibrate_near_peak_trigger(cal_frames, [("input", lockin_1f)], timing_log)
                lockin_1f.get_data(wait_reacquire=True, timeout=GET_DATA_TIMEOUT_S)
                prof["trigger_note"] = f"Input1 {in_lvl:.2f} V (Normal)"

        if reset_avgs or changed_f1 or changed_span:
            for h in ("1f", "2f"):
                avgs[h].reset()
        shift_monitor.reset(f_ramp_hz=active_ramp_hz)
        if session_holder is not None:
            session_holder.update_profile(
                f_1f_hz=active_f1_hz,
                f_2f_hz=active_f2_hz,
                f_ramp_hz=active_ramp_hz,
                filter_hz=active_filter_hz,
                capture_span_s=active_span_s,
                cur_freq=cur_freq,
                cal_input_t=cal_input_t,
                cal_input_v=cal_input_v,
                cal_trough_idx=cal_trough_idx,
                ref_input_rolled=ref_input_rolled,
            )
        _emit_profile(prof)

    def _acquire_one(
        inst: LockInAmp, h: str, fhz: float, wait_reacquire: bool = True
    ) -> Tuple[float, float, str, np.ndarray, np.ndarray, np.ndarray]:
        t0 = time.perf_counter()
        raw = inst.get_data(wait_reacquire=wait_reacquire, timeout=GET_DATA_TIMEOUT_S)
        acq = time.perf_counter() - t0
        ca = datetime.now().astimezone().isoformat(timespec="microseconds")
        if capture_mode == "dual":
            ts, mv = _validate_single_monitor_frame(raw)
            inv = cal_input_v if cal_input_v is not None else np.zeros_like(mv)
            ref_t = cal_input_t if (cal_input_t is not None and len(cal_input_t) == len(inv)) else ts
        else:
            ts, inv, mv = _validate_monitor_frame(raw)
            ref_t = ts

        LATEST_TIMING_TRACKER.record(h, acq, cycle_id=cycle_count + 1)
        if capture_mode == "single" and h == "1f":
            LATEST_TIMING_TRACKER.record("input", acq, cycle_id=cycle_count + 1, update_latest=False)
        if timing_callback:
            timing_callback(LATEST_TIMING_TRACKER.snapshot())
        timing_log.record(
            "raw_frame_acquisition", acq, harmonic=h, frame_id=cycle_count + 1,
            details=f"mode={capture_mode}; roll={roll_to_trough}; pts={len(ts)}",
        )
        return fhz, acq, ca, ref_t, inv, mv

    link_dropped = False
    try:
        if session_holder is not None and session_holder.matches(ip_address, capture_mode):
            owner = session_holder.owner
            lockin_1f = session_holder.lockin_1f
            lockin_2f = session_holder.lockin_2f
            cal_input_t = session_holder.cal_input_t
            cal_input_v = session_holder.cal_input_v
            cal_trough_idx = session_holder.cal_trough_idx
            ref_input_rolled = session_holder.ref_input_rolled
            cur_freq = session_holder.cur_freq
            active_f1_hz = session_holder.f_1f_hz
            active_f2_hz = session_holder.f_2f_hz
            active_ramp_hz = session_holder.f_ramp_hz
            active_filter_hz = session_holder.filter_hz
            active_span_s = session_holder.capture_span_s
            active_harmonics = (("1f", active_f1_hz), ("2f", active_f2_hz))
            reused_session = True
            timing_log.record("reuse_warm_session", 0.0, details=f"mode={capture_mode}")
            if auto_detect:
                if capture_mode == "dual" and lockin_2f is not None:
                    lockin_1f.set_monitor(1, "Input1")
                prof = _detect_input_signal_profile(
                    lockin_1f, capture_mode=capture_mode, timing_log=timing_log,
                    fallback_f1_hz=active_f1_hz, fallback_span_s=active_span_s, fallback_filter_hz=active_filter_hz,
                )
                need_recal = (
                    abs(float(prof["capture_span_s"]) - active_span_s) > max(0.0005, 0.02 * active_span_s)
                    or (capture_mode == "dual")
                )
                _apply_detected_profile(prof, reconfigure_hw=True, recalibrate_trigger=need_recal, reset_avgs=False)
            shift_monitor.reset(f_ramp_hz=active_ramp_hz)
            _emit_state("acquiring", f"Acquiring · {capture_mode} (warm session)")
        else:
            if session_holder is not None:
                session_holder.release(timing_log)
            _emit_state("connecting", f"Connecting · {capture_mode}")
            if capture_mode == "dual":
                mim = _timed(
                    timing_log,
                    "connect_multi_instrument",
                    lambda: MultiInstrument(ip_address, num_slots=2, force_connect=True, no_check_version=True),
                )
                owner = mim
                lockin_1f = _timed(timing_log, "deploy_lockin_1f", lambda: mim.set_instrument(1, LockInAmp), harmonic="1f")
                lockin_2f = _timed(timing_log, "deploy_lockin_2f", lambda: mim.set_instrument(2, LockInAmp), harmonic="2f")
                _timed(timing_log, "configure_mim_connections", lambda: mim.set_connections(connections=[{"source": "Input1", "destination": "Slot1InA"}, {"source": "Input1", "destination": "Slot2InA"}]))
                _timed(timing_log, "configure_frontend", lambda: mim.set_frontend(channel=1, coupling=INPUT_COUPLING, impedance=INPUT_IMPEDANCE, attenuation=INPUT_ATTENUATION))
                if auto_detect:
                    # Route Slot 1 monitor to Input 1 first so we can auto-detect true unaliased carrier & ramp
                    lockin_1f.set_monitor(1, "Input1")
                    prof = _detect_input_signal_profile(lockin_1f, capture_mode="dual", timing_log=timing_log)
                    active_f1_hz = float(prof["f_1f_hz"])
                    active_f2_hz = float(prof["f_2f_hz"])
                    active_ramp_hz = prof.get("f_ramp_hz")
                    active_filter_hz = float(prof["filter_hz"])
                    active_span_s = float(prof["capture_span_s"])
                    active_harmonics = (("1f", active_f1_hz), ("2f", active_f2_hz))
                    cur_freq = active_f1_hz
                    _emit_profile(prof)
                _configure_lockin(lockin_1f, timing_log, active_f1_hz, False, "1f", 1, "Input1", active_filter_hz, active_span_s)
                _configure_lockin(lockin_2f, timing_log, active_f2_hz, False, "2f", 1, "MainOutput", active_filter_hz, active_span_s)
            else:
                lockin_1f = _timed(
                    timing_log,
                    "connect_lockin",
                    lambda: LockInAmp(ip_address, force_connect=True, no_check_version=True),
                )
                lockin_2f = None
                owner = lockin_1f
                if auto_detect:
                    # Configure frontend & monitor first so Input 1 probes reflect real coupling/attenuation
                    _timed(
                        timing_log, "configure_input_frontend",
                        lambda: lockin_1f.set_frontend(channel=1, coupling=INPUT_COUPLING, impedance=INPUT_IMPEDANCE, attenuation=INPUT_ATTENUATION),
                    )
                    lockin_1f.set_monitor(1, "Input1")
                    lockin_1f.set_monitor(2, "MainOutput")
                    prof = _detect_input_signal_profile(lockin_1f, capture_mode="single", timing_log=timing_log)
                    active_f1_hz = float(prof["f_1f_hz"])
                    active_f2_hz = float(prof["f_2f_hz"])
                    active_ramp_hz = prof.get("f_ramp_hz")
                    active_filter_hz = float(prof["filter_hz"])
                    active_span_s = float(prof["capture_span_s"])
                    active_harmonics = (("1f", active_f1_hz), ("2f", active_f2_hz))
                    cur_freq = active_f1_hz
                    _emit_profile(prof)
                    _configure_lockin(lockin_1f, timing_log, active_f1_hz, False, "", 2, "Input1", active_filter_hz, active_span_s)
                else:
                    _configure_lockin(lockin_1f, timing_log, active_f1_hz, True, "", 2, "Input1", active_filter_hz, active_span_s)

            # Re-hydrate EMA/window only if active_span_s differs from the default pre-loaded span
            if abs(active_span_s - CAPTURE_SPAN_S) > max(0.0005, 0.02 * CAPTURE_SPAN_S):
                for h in ("1f", "2f"):
                    avgs[h].reset()
                    windows[h].clear()
                    _sync_from_existing_raw_window(win_paths[h], avgs[h], windows[h], expected_span_s=active_span_s)

            cal_frames = []
            cal_times = []
            for idx in range(TRIGGER_CALIBRATION_FRAMES):
                t_cal0 = time.perf_counter()
                raw_cal = lockin_1f.get_data(wait_reacquire=False, timeout=GET_DATA_TIMEOUT_S)
                cal_dur = time.perf_counter() - t_cal0
                t_cal, v_cal = _validate_single_monitor_frame(raw_cal) if capture_mode == "dual" else _validate_monitor_frame(raw_cal)[:2]
                cal_times.append(t_cal)
                cal_frames.append(v_cal)
                timing_log.record("trigger_calibration_acquisition", cal_dur, harmonic="calibration", frame_id=idx + 1)
            cal_input_t = cal_times[-1].copy()
            cal_input_v = cal_frames[-1].copy()
            cal_trough_idx = _find_ramp_trough_index(cal_input_v)
            ref_input_rolled = np.roll(cal_input_v, -cal_trough_idx)

            if capture_mode == "dual" and lockin_2f is not None:
                # MIM slots expose only 1 monitor channel (ProbeA). Once switched to MainOutput,
                # calibrate an Auto rising-edge trigger near each slot's own MainOutput peak so
                # the waveform stays hardware-locked without ever risking a 60 s Normal timeout.
                _timed(
                    timing_log,
                    "configure_dual_auto_trigger",
                    lambda: (
                        lockin_1f.set_monitor(1, "MainOutput"),
                        lockin_1f.set_trigger(mode="Auto", source="ProbeA", level=0.0),
                        lockin_2f.set_trigger(mode="Auto", source="ProbeA", level=0.0),
                    ),
                    harmonic="all",
                    details=f"cal_input_peak_v={float(np.max(np.concatenate(cal_frames))):.6g}; reason=single_monitor_slot",
                )
                trig_lvls = _calibrate_dual_output_triggers(lockin_1f, lockin_2f, timing_log)
                cached_dual_trig_lvls.update(trig_lvls)
                _emit_profile({
                    "detected": True, "mod_detected": True, "ramp_detected": active_ramp_hz is not None,
                    "f_1f_hz": active_f1_hz, "f_2f_hz": active_f2_hz, "f_ramp_hz": active_ramp_hz,
                    "filter_hz": active_filter_hz, "capture_span_s": active_span_s,
                    "trigger_note": f"1f {trig_lvls['1f']*1e3:.1f} mV · 2f {trig_lvls['2f']*1e3:.1f} mV",
                })
            else:
                in_lvl = _calibrate_near_peak_trigger(cal_frames, [("input", lockin_1f)], timing_log)
                lockin_1f.get_data(wait_reacquire=True, timeout=GET_DATA_TIMEOUT_S)
                _emit_profile({
                    "detected": True, "mod_detected": True, "ramp_detected": active_ramp_hz is not None,
                    "f_1f_hz": active_f1_hz, "f_2f_hz": active_f2_hz, "f_ramp_hz": active_ramp_hz,
                    "filter_hz": active_filter_hz, "capture_span_s": active_span_s,
                    "trigger_note": f"Input1 {in_lvl:.2f} V (Normal)",
                })

            shift_monitor.reset(f_ramp_hz=active_ramp_hz)
            if session_holder is not None:
                session_holder.store(
                    owner=owner,
                    lockin_1f=lockin_1f,
                    lockin_2f=lockin_2f,
                    ip_address=ip_address,
                    capture_mode=capture_mode,
                    cal_input_t=cal_input_t,
                    cal_input_v=cal_input_v,
                    cal_trough_idx=cal_trough_idx,
                    ref_input_rolled=ref_input_rolled,
                    cur_freq=cur_freq,
                    f_1f_hz=active_f1_hz,
                    f_2f_hz=active_f2_hz,
                    f_ramp_hz=active_ramp_hz,
                    filter_hz=active_filter_hz,
                    capture_span_s=active_span_s,
                )
            _emit_state("acquiring", f"Acquiring · {capture_mode}")

        while not stop_event.is_set():
            results: Dict[str, Tuple[float, float, str, np.ndarray, np.ndarray, np.ndarray]] = {}
            if capture_mode == "dual" and lockin_2f is not None:
                def _fetch_dual_pair() -> None:
                    results["1f"] = _acquire_one(lockin_1f, active_harmonics[0][0], active_harmonics[0][1], wait_reacquire=True)
                    if stop_event.is_set():
                        return
                    results["2f"] = _acquire_one(lockin_2f, active_harmonics[1][0], active_harmonics[1][1], wait_reacquire=True)

                _timed(timing_log, "cycle_parallel_acquisition", _fetch_dual_pair, harmonic="all", frame_id=cycle_count + 1)
            else:
                order = active_harmonics if session_cycles % 2 == 0 else tuple(reversed(active_harmonics))
                for h, fhz in order:
                    if stop_event.is_set():
                        break
                    if fhz != cur_freq:
                        _timed(
                            timing_log,
                            "change_local_oscillator",
                            lambda fhz=fhz: lockin_1f.set_demodulation(mode="Internal", frequency=fhz, phase=LOCKIN_PHASE_DEG),
                            harmonic=h,
                            frame_id=cycle_count + 1,
                        )
                        cur_freq = fhz
                        if session_holder is not None:
                            session_holder.update_freq(cur_freq)
                        _timed(
                            timing_log,
                            "discard_lo_settling_frame",
                            lambda: lockin_1f.get_data(wait_reacquire=True, timeout=GET_DATA_TIMEOUT_S),
                            harmonic=h,
                            frame_id=cycle_count + 1,
                        )
                    results[h] = _acquire_one(lockin_1f, h, fhz, wait_reacquire=True)
            if stop_event.is_set() or len(results) != len(active_harmonics):
                break

            f1, acq1, ca1, t1, in1, mv1 = results["1f"]
            f2, acq2, ca2, t2, in2, mv2 = results["2f"]

            # Live automatic re-detection when external ramp/carrier changes mid-run
            if auto_detect and capture_mode == "single" and shift_monitor.observe(t1, in1):
                new_prof = _detect_input_signal_profile(
                    lockin_1f, capture_mode="single", timing_log=timing_log,
                    fallback_f1_hz=active_f1_hz, fallback_span_s=active_span_s, fallback_filter_hz=active_filter_hz,
                )
                changed = (
                    abs(float(new_prof["f_1f_hz"]) - active_f1_hz) > max(1.0, 0.002 * active_f1_hz)
                    or abs(float(new_prof["capture_span_s"]) - active_span_s) > max(0.0005, 0.02 * active_span_s)
                )
                if changed:
                    _apply_detected_profile(new_prof, reconfigure_hw=True, recalibrate_trigger=True, reset_avgs=True)
                    continue
                # Restore trigger after probe even when nothing changed (timebase already restored)
                _apply_detected_profile(new_prof, reconfigure_hw=False, recalibrate_trigger=True, reset_avgs=False)
                shift_monitor.reset(f_ramp_hz=active_ramp_hz)
            elif (
                auto_detect
                and capture_mode == "dual"
                and lockin_2f is not None
            ):
                should_recheck = False
                if avgs["1f"].frame_count >= 5:
                    # Zero-cost passive drift watcher: only peek at Input 1 when the live 1f
                    # trace stops correlating with its EMA reference or collapses in amplitude.
                    _lag_probe, corr_1f = _estimate_frame_lag_and_score(
                        avgs["1f"].mean, mv1, max_lag=None, min_score=AUTO_DUAL_MIN_XCORR_SCORE
                    )
                    ref_ptp = float(np.ptp(avgs["1f"].mean)) if avgs["1f"].mean is not None else 0.0
                    cur_ptp = float(np.ptp(mv1))
                    collapsed = ref_ptp > 1e-3 and cur_ptp < 0.30 * ref_ptp
                    if corr_1f < AUTO_DUAL_MIN_XCORR_SCORE or collapsed:
                        dual_drift_streak += 1
                    else:
                        dual_drift_streak = 0
                    if dual_drift_streak >= AUTO_DUAL_DRIFT_CONFIRM_FRAMES:
                        dual_drift_streak = 0
                        should_recheck = True
                # Periodic safety check every AUTO_DUAL_RAMP_CHECK_CYCLES (default 10)
                periodic_only = False
                if (
                    not should_recheck
                    and session_cycles > 0
                    and AUTO_DUAL_RAMP_CHECK_CYCLES > 0
                    and session_cycles % AUTO_DUAL_RAMP_CHECK_CYCLES == 0
                ):
                    should_recheck = True
                    periodic_only = True
                if should_recheck:
                    lockin_1f.set_monitor(1, "Input1")
                    new_prof = _detect_input_signal_profile(
                        lockin_1f, capture_mode="dual", timing_log=timing_log,
                        fallback_f1_hz=active_f1_hz, fallback_span_s=active_span_s, fallback_filter_hz=active_filter_hz,
                        skip_fine_if_unchanged=periodic_only,
                    )
                    changed = (
                        abs(float(new_prof["f_1f_hz"]) - active_f1_hz) > max(1.0, 0.002 * active_f1_hz)
                        or abs(float(new_prof["capture_span_s"]) - active_span_s) > max(0.0005, 0.02 * active_span_s)
                    )
                    if changed:
                        _apply_detected_profile(
                            new_prof, reconfigure_hw=True, recalibrate_trigger=True, reset_avgs=True
                        )
                        continue
                    # Nothing actually changed: restore MainOutput + cached trigger with ZERO extra get_data frames!
                    lockin_1f.set_monitor(1, "MainOutput")
                    if "1f" in cached_dual_trig_lvls:
                        lockin_1f.set_trigger(mode="Auto", source="ProbeA", level=cached_dual_trig_lvls["1f"])
            used_trough = 0
            crop_info: Dict[str, Any] = {"flyback_removed": False}
            pd_crop_out: Optional[np.ndarray] = None
            in_plot_t: np.ndarray = np.asarray(t1, dtype=float)
            in_plot_v: np.ndarray = np.asarray(in1, dtype=float)
            if roll_to_trough:
                if capture_mode == "dual":
                    used_trough = cal_trough_idx
                    t_rot, in_rot, mv1_rot, mv2_rot, _ = _roll_frame_to_ramp_start(
                        t1, in1, mv1, mv2, trough_idx=cal_trough_idx
                    )
                    in_plot_t, in_plot_v = t_rot, in_rot
                    if isolate_features:
                        t_c, pd_c, mv1_c, mv2_c, crop_info = _isolate_wms_curves(t_rot, in_rot, mv1_rot, mv2_rot)
                        if crop_info.get("flyback_removed"):
                            mv1_locked, lag_1f = _align_trace_to_reference(avgs["1f"].mean, mv1_c, max_lag=24, min_score=0.75)
                            mv2_locked, lag_2f = _align_trace_to_reference(avgs["2f"].mean, mv2_c, max_lag=24, min_score=0.75)
                            pd_crop_out = pd_c
                            results["1f"] = (f1, acq1, ca1, t_c, in_rot, mv1_locked)
                            results["2f"] = (f2, acq2, ca2, t_c, in_rot, mv2_locked)
                        else:
                            mv1_locked, lag_1f = _align_trace_to_reference(avgs["1f"].mean, mv1_rot, max_lag=None, min_score=0.75)
                            mv2_locked, lag_2f = _align_trace_to_reference(avgs["2f"].mean, mv2_rot, max_lag=None, min_score=0.75)
                            results["1f"] = (f1, acq1, ca1, t_rot, in_rot, mv1_locked)
                            results["2f"] = (f2, acq2, ca2, t_rot, in_rot, mv2_locked)
                    else:
                        mv1_locked, lag_1f = _align_trace_to_reference(avgs["1f"].mean, mv1_rot, max_lag=None, min_score=0.75)
                        mv2_locked, lag_2f = _align_trace_to_reference(avgs["2f"].mean, mv2_rot, max_lag=None, min_score=0.75)
                        results["1f"] = (f1, acq1, ca1, t_rot, in_rot, mv1_locked)
                        results["2f"] = (f2, acq2, ca2, t_rot, in_rot, mv2_locked)
                    timing_log.record(
                        "trigger_lock_align", 0.0, harmonic="all", frame_id=cycle_count + 1,
                        details=f"trough={used_trough}; lag_1f={lag_1f}; lag_2f={lag_2f}; mode=dual_xcorr; isolated={crop_info.get('flyback_removed', False)}",
                    )
                else:
                    shared_trough = _find_ramp_trough_index(in1)
                    t_rot, in_rot, mv1_rot, mv2_rot, used_trough = _roll_frame_to_ramp_start(
                        t1, in1, mv1, mv2, trough_idx=shared_trough
                    )
                    in_locked, mv1_locked, mv2_locked, lag_applied = _lock_frame_pair_to_reference(
                        ref_input_rolled, in_rot, mv1_rot, mv2_rot, trough_idx=0, max_lag=128
                    )
                    in_plot_t, in_plot_v = t_rot, in_locked
                    if isolate_features:
                        t_c, pd_c, mv1_c, mv2_c, crop_info = _isolate_wms_curves(t_rot, in_locked, mv1_locked, mv2_locked)
                        if crop_info.get("flyback_removed"):
                            pd_crop_out = pd_c
                            results["1f"] = (f1, acq1, ca1, t_c, in_locked, mv1_c)
                            results["2f"] = (f2, acq2, ca2, t_c, in_locked, mv2_c)
                        else:
                            results["1f"] = (f1, acq1, ca1, t_rot, in_locked, mv1_locked)
                            results["2f"] = (f2, acq2, ca2, t_rot, in_locked, mv2_locked)
                    else:
                        results["1f"] = (f1, acq1, ca1, t_rot, in_locked, mv1_locked)
                        results["2f"] = (f2, acq2, ca2, t_rot, in_locked, mv2_locked)
                    timing_log.record(
                        "trigger_lock_align", 0.0, harmonic="all", frame_id=cycle_count + 1,
                        details=f"trough={used_trough}; lag_samples={lag_applied}; mode=single_input_ref; isolated={crop_info.get('flyback_removed', False)}",
                    )
            else:
                t_zero = np.asarray(t1, dtype=float) - float(t1[0])
                in_plot_t, in_plot_v = t_zero, in1
                results["1f"] = (f1, acq1, ca1, t_zero, in1, mv1)
                results["2f"] = (f2, acq2, ca2, t_zero, in2, mv2)

            cycle_count += 1
            session_cycles += 1
            dt = datetime.now().astimezone()
            snaps, meta = {}, {}
            for h, _ in HARMONICS:
                _, _, _, ts, _, mv = results[h]
                avgs[h].add(ts, mv)
                snaps[h] = (avgs[h].time_s.copy(), avgs[h].mean.copy())
                meta[h] = (avgs[h].frame_count, avgs[h].window_size)
            timing_log.record(
                "circular_roll_align", 0.0, harmonic="all", frame_id=cycle_count,
                details=f"roll={roll_to_trough}; trough_idx={used_trough}",
            )
            frame_meta = {
                "frame_id": cycle_count,
                "session_cycle": session_cycles,
                "captured_at": results["1f"][2],
                "capture_mode": capture_mode,
                "roll_to_trough": bool(roll_to_trough),
                "trough_idx": int(used_trough),
                "1f_freq_hz": float(results["1f"][0]),
                "2f_freq_hz": float(results["2f"][0]),
                "ramp_freq_hz": float(active_ramp_hz) if active_ramp_hz is not None else None,
                "filter_hz": float(active_filter_hz),
                "capture_span_s": float(active_span_s),
                "1f_acq_s": float(results["1f"][1]),
                "2f_acq_s": float(results["2f"][1]),
                "ema_alpha": float(ema_alpha),
                "1f_ema_alpha": float(avgs["1f"].last_alpha),
                "2f_ema_alpha": float(avgs["2f"].last_alpha),
                "1f_ema_triggered": bool(avgs["1f"].last_triggered),
                "2f_ema_triggered": bool(avgs["2f"].last_triggered),
                "1f_max_z": float(avgs["1f"].last_max_z),
                "2f_max_z": float(avgs["2f"].last_max_z),
                "1f_frames_averaged": int(meta["1f"][0]),
                "2f_frames_averaged": int(meta["2f"][0]),
                "average_window_frames": int(meta["1f"][1]),
                "1f_peak_mv": float(np.max(results["1f"][5]) * 1e3),
                "1f_t_peak_ms": float(results["1f"][3][int(np.argmax(results["1f"][5]))] * 1e3),
                "2f_peak_mv": float(np.max(results["2f"][5]) * 1e3),
                "2f_t_peak_ms": float(results["2f"][3][int(np.argmax(results["2f"][5]))] * 1e3),
                "input_peak_mv": float(np.max(results["1f"][4]) * 1e3),
                "trigger_note": active_trigger_note,
                "flyback_removed": bool(crop_info.get("flyback_removed", False)),
                "flyback_idx_1f": crop_info.get("flyback_idx_1f"),
                "flyback_idx_2f": crop_info.get("flyback_idx_2f"),
                "crop_start_idx": crop_info.get("crop_start_idx"),
                "crop_end_idx": crop_info.get("crop_end_idx"),
                "curve_points": int(len(results["1f"][5])),
            }
            writer.submit({
                "cycle_count": cycle_count, "session_cycles": session_cycles,
                "cycle_dt": dt, "cycle_results": results, "avg_snapshots": snaps, "avg_meta": meta,
                "frame_meta": frame_meta,
                "pd_crop": (pd_crop_out if pd_crop_out is not None else results["1f"][4]),
            })
            if frame_callback:
                frame_callback({
                    "cycle": cycle_count, "kept_folders": min(len(saved_folders) + 1, MAX_SAVED_TIMESTAMP_FOLDERS),
                    "folder": dt.strftime("%Y-%m-%d_%H-%M-%S_%f"),
                    "time_s": in_plot_t, "input_v": in_plot_v,
                    "1f_avg_t": snaps["1f"][0], "1f_avg": snaps["1f"][1],
                    "2f_avg_t": snaps["2f"][0], "2f_avg": snaps["2f"][1],
                    "1f_raw_t": results["1f"][3], "1f_raw": results["1f"][5],
                    "2f_raw_t": results["2f"][3], "2f_raw": results["2f"][5],
                    "1f_frames": meta["1f"][0], "2f_frames": meta["2f"][0],
                    "1f_ema_alpha": avgs["1f"].last_alpha, "2f_ema_alpha": avgs["2f"].last_alpha,
                    "1f_max_z": avgs["1f"].last_max_z, "2f_max_z": avgs["2f"].last_max_z,
                    "1f_ema_triggered": avgs["1f"].last_triggered, "2f_ema_triggered": avgs["2f"].last_triggered,
                    "ema_alpha": ema_alpha, "capture_mode": capture_mode,
                    "1f_freq_hz": results["1f"][0], "2f_freq_hz": results["2f"][0],
                    "ramp_freq_hz": active_ramp_hz, "span_ms": active_span_s * 1000.0,
                    "avg_window": meta["1f"][1], "trough_idx": used_trough, "source": "live",
                })
            if max_valid_cycles is not None and session_cycles >= max_valid_cycles:
                stop_event.set()
                break
        status = "completed"
    except Exception as exc:
        status, details = "failed", f"{type(exc).__name__}: {exc}"
        link_dropped = _is_link_drop_error(exc)
        if link_dropped:
            print(f"[capture] {_friendly_moku_error(exc)}", file=sys.stderr, flush=True)
        else:
            _log_err("capture", exc)
        raise
    finally:
        werr = writer.close(flush_windows=session_cycles > 0)
        if werr is not None and status != "failed":
            status, details = "failed", f"Writer error: {type(werr).__name__}: {werr}"
        keep_alive = session_holder is not None and status == "completed" and werr is None
        if keep_alive and session_holder is not None:
            session_holder.update_freq(cur_freq)
            _emit_state("connected", f"Connected · {capture_mode} (warm)")
        elif session_holder is not None:
            r_err = session_holder.release(timing_log, skip_rpc=link_dropped)
            if r_err is not None and status != "failed":
                status, details = "failed", f"Failed to release Lock-In ownership: {type(r_err).__name__}: {r_err}"
            _emit_state("disconnected", "Disconnected")
        elif owner is not None and not link_dropped:
            try:
                _timed(timing_log, "release_lockin_ownership", owner.relinquish_ownership)
            except Exception as exc:
                _log_err("relinquish", exc)
                if status != "failed":
                    status, details = "failed", f"Failed to release Lock-In ownership: {type(exc).__name__}: {exc}"
        final_details = details or f"mode={capture_mode}; roll={roll_to_trough}; warm={reused_session}; valid_cycles={session_cycles}"
        total_s = timing_log.finish(status, final_details)
        try:
            _write_timing_reports(
                universal_root, task_id, status, session_cycles, len(saved_folders), total_s, final_details,
                print_summary=True, last_frame_id=cycle_count,
            )
        except Exception as exc:
            _log_err("timing-report", exc)
    if status == "failed":
        raise RuntimeError(details)


def launch_gui(
    ip_address: str,
    average_window: int,
    output_root: Path,
    window_write_every: int = DEFAULT_WINDOW_WRITE_EVERY,
    ema_alpha: float = EMA_ALPHA,
    ema_fast_alpha: float = EMA_FAST_ALPHA,
    ema_jump_sigma: float = EMA_JUMP_SIGMA,
    capture_mode: str = DEFAULT_CAPTURE_MODE,
    roll_to_trough: bool = True,
    display_offset_ms: float = DEFAULT_DISPLAY_OFFSET_MS,
    auto_detect: bool = AUTO_DETECT_DEFAULT,
    auto_wms_fit: bool = DEFAULT_AUTO_WMS_FIT,
    isolate_features: bool = DEFAULT_ISOLATE_FEATURES,
) -> None:
    import tkinter as tk
    from tkinter import ttk
    from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
    from matplotlib.figure import Figure

    universal_root = universal_lockin_only_root(output_root)
    display_root = _display_root_label(universal_root)
    disp_offset_ms = float(display_offset_ms)

    root = tk.Tk()
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("photonicslab.photodetector.moku")
        except Exception:
            pass
    root.title(APP_TITLE)
    root.geometry("1460x850")
    root.minsize(1200, 660)
    root.configure(bg="#090F1D")

    header_icon_img = None
    try:
        if ICON_ICO_PATH.exists():
            root.iconbitmap(default=str(ICON_ICO_PATH))
    except Exception:
        pass
    try:
        if ICON_PNG_PATH.exists():
            from PIL import Image, ImageTk
            _pil_icon = Image.open(ICON_PNG_PATH).convert("RGBA")
            _win_icon = ImageTk.PhotoImage(_pil_icon.resize((64, 64), Image.Resampling.LANCZOS))
            root.iconphoto(True, _win_icon)
            header_icon_img = ImageTk.PhotoImage(_pil_icon.resize((36, 36), Image.Resampling.LANCZOS))
            # Keep strong references on root so Tk never garbage-collects the icons
            root._app_icons = (_win_icon, header_icon_img)  # type: ignore[attr-defined]
    except Exception:
        header_icon_img = None

    style = ttk.Style(root)
    style.theme_use("clam")
    for name, opts in [
        ("Dark.TFrame", {"background": "#090F1D"}),
        ("Bar.TFrame", {"background": "#0F172A"}),
        ("Dark.TLabel", {"background": "#0F172A", "foreground": "#CBD5E1", "font": ("Segoe UI", 9)}),
        ("Dark.TCheckbutton", {"background": "#0F172A", "foreground": "#E2E8F0", "font": ("Segoe UI", 9)}),
        ("Dark.TEntry", {"fieldbackground": "#1E293B", "foreground": "#F8FAFC", "insertcolor": "#38BDF8", "bordercolor": "#334155"}),
        ("Dark.TSpinbox", {"fieldbackground": "#1E293B", "foreground": "#F8FAFC", "insertcolor": "#38BDF8", "bordercolor": "#334155", "arrowcolor": "#94A3B8"}),
        ("Dark.TCombobox", {"fieldbackground": "#1E293B", "foreground": "#F8FAFC", "background": "#1E293B", "bordercolor": "#334155", "arrowcolor": "#94A3B8"}),
        ("Badge.TLabel", {"background": "#1E293B", "foreground": "#38BDF8", "padding": (10, 4), "font": ("Segoe UI Semibold", 9)}),
        ("Accent.TButton", {"background": "#0284C7", "foreground": "#FFFFFF", "padding": (12, 5), "font": ("Segoe UI Semibold", 9), "borderwidth": 0}),
        ("Stop.TButton", {"background": "#DC2626", "foreground": "#FFFFFF", "padding": (10, 5), "font": ("Segoe UI Semibold", 9), "borderwidth": 0}),
        ("Ghost.TButton", {"background": "#1E293B", "foreground": "#E2E8F0", "padding": (9, 5), "font": ("Segoe UI", 9), "borderwidth": 0}),
        ("Tool.TButton", {"background": "#1E293B", "foreground": "#CBD5E1", "padding": (8, 4), "font": ("Segoe UI", 9), "borderwidth": 0}),
    ]:
        style.configure(name, **opts)
    style.map("Accent.TButton", background=[("active", "#0369A1"), ("disabled", "#1E3A5F")], foreground=[("disabled", "#64748B")])
    style.map("Stop.TButton", background=[("active", "#B91C1C"), ("disabled", "#3F1D24")], foreground=[("disabled", "#7F4750")])
    style.map("Ghost.TButton", background=[("active", "#334155"), ("disabled", "#0F172A")], foreground=[("disabled", "#475569")])
    style.map("Tool.TButton", background=[("active", "#334155")])
    style.map("Dark.TCheckbutton", background=[("active", "#0F172A")])
    style.map("Dark.TCombobox", fieldbackground=[("readonly", "#1E293B")], foreground=[("readonly", "#F8FAFC")])

    stop_event = threading.Event()
    session_holder = MokuSessionHolder()
    worker_thread: Optional[threading.Thread] = None
    ui_events: "queue.Queue[Tuple[str, Any]]" = queue.Queue()
    closing_deadline: Optional[float] = None
    latest_payload: Dict[str, Any] = _load_latest_cached_payload(universal_root) or {}
    payload_lock = threading.Lock()
    payload_version, rendered_version = 0, -1
    active_bounds = {"xmin": disp_offset_ms, "xmax": disp_offset_ms + CAPTURE_SPAN_MS}
    zoom_state = {"xmin": disp_offset_ms, "xmax": disp_offset_ms + CAPTURE_SPAN_MS}
    drag_state: Dict[str, Any] = {
        "active": False, "ax": None, "anchor_x": None,
        "anchor_xmin": disp_offset_ms, "anchor_xmax": disp_offset_ms + CAPTURE_SPAN_MS, "last_draw_ts": 0.0,
    }
    smooth_buffers: Dict[str, Tuple[np.ndarray, np.ndarray]] = {}
    anim_state: Dict[str, Any] = {
        "active": False,
        "start_ts": 0.0,
        "starts": {},
        "targets": {},
        "t_arrays": {},
    }
    blit_state: Dict[str, Any] = {"bg": None, "in_draw": False, "ready": False}
    last_draw_ts = 0.0

    # ── Row 1: Branded Header Banner ─────────────────────────────────────────
    banner = tk.Frame(root, bg="#0F172A", highlightthickness=1, highlightbackground="#1E293B")
    banner.pack(fill=tk.X)

    brand = tk.Frame(banner, bg="#0F172A", padx=14, pady=9)
    brand.pack(side=tk.LEFT)
    if header_icon_img is not None:
        tk.Label(brand, image=header_icon_img, bg="#0F172A", bd=0).pack(side=tk.LEFT, padx=(0, 10))
    title_col = tk.Frame(brand, bg="#0F172A")
    title_col.pack(side=tk.LEFT)
    tk.Label(title_col, text="Photonics Lab", font=("Segoe UI", 14, "bold"), bg="#0F172A", fg="#F8FAFC").pack(anchor="w")
    tk.Label(title_col, text="Photodetector  ·  Moku Lock-In 1f / 2f", font=("Segoe UI", 9), bg="#0F172A", fg="#38BDF8").pack(anchor="w")

    conn_pill_var = tk.StringVar(value="○ Disconnected")
    conn_pill = tk.Label(
        brand, textvariable=conn_pill_var, font=("Segoe UI Semibold", 8),
        bg="#1E293B", fg="#94A3B8", padx=10, pady=4,
    )
    conn_pill.pack(side=tk.LEFT, padx=(16, 0))

    avg_timing_var = tk.StringVar(value=_format_avg_timing_label(LATEST_TIMING_TRACKER.snapshot()))
    hud_frame = tk.Frame(banner, bg="#090F1D", highlightthickness=1, highlightbackground="#0284C7", padx=12, pady=6)
    hud_frame.pack(side=tk.RIGHT, padx=14, pady=8)
    tk.Label(hud_frame, text="ACQUISITION TIMING", font=("Segoe UI Semibold", 7), bg="#090F1D", fg="#38BDF8").pack(anchor="e")
    tk.Label(hud_frame, textvariable=avg_timing_var, justify=tk.RIGHT, font=("Consolas", 9, "bold"), bg="#090F1D", fg="#E2E8F0").pack(anchor="e")

    # ── Row 2: Control Toolbar ───────────────────────────────────────────────
    toolbar = tk.Frame(root, bg="#090F1D", padx=10, pady=7)
    toolbar.pack(fill=tk.X)

    ctrl_card = tk.Frame(toolbar, bg="#0F172A", highlightthickness=1, highlightbackground="#1E293B", padx=10, pady=5)
    ctrl_card.pack(side=tk.LEFT)

    ttk.Label(ctrl_card, text="Moku IP", style="Dark.TLabel").pack(side=tk.LEFT)
    ip_var = tk.StringVar(value=ip_address)
    ttk.Entry(ctrl_card, textvariable=ip_var, width=13, style="Dark.TEntry").pack(side=tk.LEFT, padx=(4, 8))

    ttk.Label(ctrl_card, text="Mode", style="Dark.TLabel").pack(side=tk.LEFT)
    mode_var = tk.StringVar(value=capture_mode if capture_mode in CAPTURE_MODES else DEFAULT_CAPTURE_MODE)
    ttk.Combobox(ctrl_card, textvariable=mode_var, values=list(CAPTURE_MODES), state="readonly", width=6, style="Dark.TCombobox").pack(side=tk.LEFT, padx=(4, 8))

    ttk.Label(ctrl_card, text="EMA α", style="Dark.TLabel").pack(side=tk.LEFT)
    ema_alpha_var = tk.StringVar(value=f"{ema_alpha:.2f}")
    ttk.Spinbox(ctrl_card, from_=0.01, to=1.00, increment=0.01, textvariable=ema_alpha_var, width=5, style="Dark.TSpinbox").pack(side=tk.LEFT, padx=(4, 8))

    roll_var = tk.BooleanVar(value=roll_to_trough)
    ttk.Checkbutton(ctrl_card, text="Roll to Trough", variable=roll_var, style="Dark.TCheckbutton").pack(side=tk.LEFT, padx=(0, 6))

    auto_var = tk.BooleanVar(value=auto_detect)
    ttk.Checkbutton(ctrl_card, text="Auto Freq", variable=auto_var, style="Dark.TCheckbutton").pack(side=tk.LEFT, padx=(0, 2))

    actions = tk.Frame(toolbar, bg="#090F1D")
    actions.pack(side=tk.LEFT, padx=(10, 0))
    start_btn = ttk.Button(actions, text="▶ Start Capture", style="Accent.TButton")
    stop_btn = ttk.Button(actions, text="■ Stop", style="Stop.TButton", state=tk.DISABLED)
    disconnect_btn = ttk.Button(actions, text="Disconnect", style="Ghost.TButton", state=tk.DISABLED)
    start_btn.pack(side=tk.LEFT, padx=(0, 6))
    stop_btn.pack(side=tk.LEFT, padx=(0, 6))
    disconnect_btn.pack(side=tk.LEFT, padx=(0, 10))

    zoom_in_btn = ttk.Button(actions, text="＋ Zoom", style="Tool.TButton")
    zoom_out_btn = ttk.Button(actions, text="－ Zoom", style="Tool.TButton")
    reset_zoom_btn = ttk.Button(actions, text="⟲ Reset", style="Tool.TButton")
    fit_btn = ttk.Button(actions, text="Fit 1f", style="Ghost.TButton")
    zoom_in_btn.pack(side=tk.LEFT, padx=(0, 3))
    zoom_out_btn.pack(side=tk.LEFT, padx=(0, 3))
    reset_zoom_btn.pack(side=tk.LEFT, padx=(0, 6))
    fit_btn.pack(side=tk.LEFT)

    cycle_badge_var = tk.StringVar(
        value=f"Cycles: {latest_payload.get('cycle', 0)}  |  Saved: {latest_payload.get('kept_folders', 0)}/{MAX_SAVED_TIMESTAMP_FOLDERS}"
    )
    ttk.Label(toolbar, textvariable=cycle_badge_var, style="Badge.TLabel").pack(side=tk.RIGHT)

    # ── Row 3: Live Signal Telemetry & Status Strip ──────────────────────────
    status_bar = tk.Frame(root, bg="#0F172A", highlightthickness=1, highlightbackground="#1E293B")
    status_bar.pack(fill=tk.X, padx=10, pady=(0, 6))
    status_dot = tk.Label(status_bar, text="●", bg="#0F172A", fg="#38BDF8", font=("Segoe UI", 9))
    status_dot.pack(side=tk.LEFT, padx=(10, 4), pady=4)
    status_var = tk.StringVar(
        value=(
            f"Cached ({latest_payload.get('folder')}) · {display_root}"
            if latest_payload else f"Ready · Auto Freq active · {display_root}"
        )
    )
    tk.Label(status_bar, textvariable=status_var, anchor="w", bg="#0F172A", fg="#94A3B8", font=("Consolas", 9), pady=4).pack(side=tk.LEFT, fill=tk.X, expand=True)

    # Always-visible live auto-detected frequency & trigger badges (flash green on change)
    sig_strip = tk.Frame(status_bar, bg="#0F172A", padx=6, pady=2)
    sig_strip.pack(side=tk.RIGHT)
    sig_vars = {
        "ramp": tk.StringVar(value="RAMP --"),
        "f1": tk.StringVar(value=f"1f {_format_freq_label(SINE_FREQUENCY_HZ)}"),
        "f2": tk.StringVar(value=f"2f {_format_freq_label(2.0 * SINE_FREQUENCY_HZ)}"),
        "lpf": tk.StringVar(value=f"LPF {_format_freq_label(LOCKIN_FILTER_HZ)}"),
        "span": tk.StringVar(value=f"SPAN {CAPTURE_SPAN_MS:.0f} ms"),
        "trig": tk.StringVar(value="TRIG --"),
    }
    sig_labels: Dict[str, tk.Label] = {}
    sig_colors = {
        "ramp": "#38BDF8", "f1": "#34D399", "f2": "#FBBF24",
        "lpf": "#CBD5E1", "span": "#CBD5E1", "trig": "#F472B6",
    }
    for k in ("ramp", "f1", "f2", "lpf", "span", "trig"):
        lbl_w = tk.Label(
            sig_strip, textvariable=sig_vars[k], font=("Consolas", 8, "bold"),
            bg="#090F1D", fg=sig_colors[k], highlightthickness=1, highlightbackground="#334155",
            padx=7, pady=2,
        )
        lbl_w.pack(side=tk.LEFT, padx=(4, 0))
        sig_labels[k] = lbl_w
    prev_profile_vals: Dict[str, str] = {}
    flash_until: Dict[str, float] = {}

    fig = Figure(figsize=(12.6, 6.8), dpi=100, facecolor="#090F1D")
    gs = fig.add_gridspec(3, 2, left=0.075, right=0.982, top=0.935, bottom=0.08, hspace=0.50, wspace=0.16)
    axes_map = {
        "input": fig.add_subplot(gs[0, :], facecolor="#0F172A"),
        "1f_avg": fig.add_subplot(gs[1, 0], facecolor="#0F172A"),
        "1f_raw": fig.add_subplot(gs[1, 1], facecolor="#0F172A"),
        "2f_avg": fig.add_subplot(gs[2, 0], facecolor="#0F172A"),
        "2f_raw": fig.add_subplot(gs[2, 1], facecolor="#0F172A"),
    }
    all_axes = list(axes_map.values())
    panel_cfg = [
        ("input", "input", "#38BDF8", "Input 1 (mV)", SINE_FREQUENCY_HZ, False),
        ("1f_avg", "1f", "#34D399", "1f EMA (mV)", SINE_FREQUENCY_HZ, True),
        ("1f_raw", "1f", "#6EE7B7", "1f Raw (mV)", SINE_FREQUENCY_HZ, False),
        ("2f_avg", "2f", "#FBBF24", "2f EMA (mV)", 2.0 * SINE_FREQUENCY_HZ, True),
        ("2f_raw", "2f", "#FDE68A", "2f Raw (mV)", 2.0 * SINE_FREQUENCY_HZ, False),
    ]
    panel_objs: Dict[str, Dict[str, Any]] = {}
    for key, h, col, ylabel, dfreq, has_badge in panel_cfg:
        ax = axes_map[key]
        ax.tick_params(colors="#CBD5E1", labelsize=8.5)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.spines["left"].set_color("#334155")
        ax.spines["bottom"].set_color("#334155")
        ax.grid(True, linestyle="--", linewidth=0.5, color="#1E293B")
        ax.set_ylabel(ylabel, color="#E2E8F0", fontsize=8.5)
        ax.set_xlim(active_bounds["xmin"], active_bounds["xmax"])
        line, = ax.plot([], [], color=col, lw=1.25, animated=True)
        pt, = ax.plot([], [], marker="o", markersize=7.0, color="#F43F5E", markeredgecolor="#FFFFFF", linestyle="None", zorder=15, animated=True)
        hdr = ax.set_title(
            f"{key.replace('_', ' ').upper()}  |  Peak: -- mV  |  t_peak: -- ms  |  Freq: {_format_freq_label(dfreq)}",
            loc="left", color="#E2E8F0", fontsize=8.2, pad=4,
        )
        badge = (
            ax.text(
                0.99, 0.90, f"EMA α={ema_alpha:.2f} | n=0",
                transform=ax.transAxes, ha="right", va="top", fontsize=8.0,
                family="monospace", color=col,
                bbox=dict(boxstyle="round,pad=0.22", facecolor="#0F172A", edgecolor="#334155", alpha=0.88),
            )
            if has_badge else None
        )
        panel_objs[key] = {
            "harmonic": h, "default_freq": dfreq, "ax": ax, "line": line, "peak_pt": pt,
            "title": hdr, "badge": badge, "last_title": "", "last_badge": "",
        }
    axes_map["2f_avg"].set_xlabel("Time (ms)", color="#E2E8F0", fontsize=8.5)
    axes_map["2f_raw"].set_xlabel("Time (ms)", color="#E2E8F0", fontsize=8.5)

    canvas = FigureCanvasTkAgg(fig, master=root)
    canvas_widget = canvas.get_tk_widget()
    canvas_widget.configure(bg="#090F1D", highlightthickness=0)
    canvas_widget.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))

    def _draw_animated_artists() -> None:
        for p in panel_objs.values():
            p["ax"].draw_artist(p["line"])
            p["ax"].draw_artist(p["peak_pt"])

    def _on_mpl_draw(_event) -> None:
        if blit_state["in_draw"]:
            return
        blit_state["in_draw"] = True
        try:
            blit_state["bg"] = canvas.copy_from_bbox(fig.bbox)
            _draw_animated_artists()
        finally:
            blit_state["in_draw"] = False

    def _full_draw() -> None:
        blit_state["ready"] = True
        canvas.draw()
        # _on_mpl_draw captures clean bg and draws animated artists on top.
        if blit_state["bg"] is None:
            blit_state["bg"] = canvas.copy_from_bbox(fig.bbox)
            _draw_animated_artists()
        canvas.blit(fig.bbox)

    def _blit_draw() -> None:
        if not blit_state["ready"] or blit_state["bg"] is None:
            _full_draw()
            return
        canvas.restore_region(blit_state["bg"])
        _draw_animated_artists()
        canvas.blit(fig.bbox)

    def _on_resize(_event) -> None:
        blit_state["bg"] = None

    canvas.mpl_connect("draw_event", _on_mpl_draw)
    canvas.mpl_connect("resize_event", _on_resize)

    def _set_hold_cursor(active: bool) -> None:
        if not active:
            canvas_widget.configure(cursor="")
            return
        try:
            canvas_widget.configure(cursor="fleur")
        except tk.TclError:
            canvas_widget.configure(cursor="hand2")

    def _set_xlim(xmin: float, xmax: float) -> None:
        bmin, bmax = active_bounds["xmin"], active_bounds["xmax"]
        span = max(0.5, min(max(0.5, bmax - bmin), xmax - xmin))
        cmin = max(bmin, min(xmin, bmax - span))
        zoom_state["xmin"], zoom_state["xmax"] = cmin, cmin + span
        for ax in all_axes:
            ax.set_xlim(zoom_state["xmin"], zoom_state["xmax"])

    def _apply_zoom(factor: float, center_ms: Optional[float] = None) -> None:
        cur_xmin, cur_xmax = zoom_state["xmin"], zoom_state["xmax"]
        max_span = max(0.5, active_bounds["xmax"] - active_bounds["xmin"])
        span = max(0.5, min(max_span, (cur_xmax - cur_xmin) * factor))
        if center_ms is None:
            center_ms = 0.5 * (cur_xmin + cur_xmax)
        _set_xlim(center_ms - 0.5 * span, center_ms + 0.5 * span)
        _full_draw()

    def _on_press(event) -> None:
        if event.inaxes not in all_axes or event.button not in (1, 2) or event.xdata is None:
            return
        drag_state.update({
            "active": True, "ax": event.inaxes, "anchor_x": float(event.xdata),
            "anchor_xmin": zoom_state["xmin"], "anchor_xmax": zoom_state["xmax"],
        })
        _set_hold_cursor(True)

    def _on_motion(event) -> None:
        if not drag_state["active"] or drag_state["anchor_x"] is None or event.inaxes != drag_state["ax"] or event.xdata is None:
            return
        delta = float(event.xdata) - drag_state["anchor_x"]
        span = drag_state["anchor_xmax"] - drag_state["anchor_xmin"]
        bmin, bmax = active_bounds["xmin"], active_bounds["xmax"]
        new_xmin = max(bmin, min(drag_state["anchor_xmin"] - delta, bmax - span))
        if abs(new_xmin - zoom_state["xmin"]) < 1e-4:
            return
        _set_xlim(new_xmin, new_xmin + span)
        now = time.perf_counter()
        if (now - drag_state["last_draw_ts"]) >= PAN_DRAW_INTERVAL_S:
            drag_state["last_draw_ts"] = now
            _full_draw()

    def _on_release(event) -> None:
        if event.button in (1, 2) and drag_state["active"]:
            drag_state.update({"active": False, "ax": None, "anchor_x": None})
            _set_hold_cursor(False)
            _full_draw()

    def _on_leave(_event) -> None:
        if drag_state["active"]:
            drag_state.update({"active": False, "ax": None, "anchor_x": None})
            _set_hold_cursor(False)

    def _on_scroll(event) -> None:
        if event.inaxes not in all_axes:
            return
        center = float(event.xdata) if event.xdata is not None else 0.5 * (zoom_state["xmin"] + zoom_state["xmax"])
        _apply_zoom(0.7 if (event.step > 0 or getattr(event, "button", None) == "up") else 1.4, center_ms=center)

    canvas.mpl_connect("button_press_event", _on_press)
    canvas.mpl_connect("motion_notify_event", _on_motion)
    canvas.mpl_connect("button_release_event", _on_release)
    canvas.mpl_connect("figure_leave_event", _on_leave)
    canvas.mpl_connect("scroll_event", _on_scroll)
    zoom_in_btn.config(command=lambda: _apply_zoom(0.7))
    zoom_out_btn.config(command=lambda: _apply_zoom(1.4))
    reset_zoom_btn.config(command=lambda: (_set_xlim(active_bounds["xmin"], active_bounds["xmax"]), _full_draw()))

    def on_frame(data: Dict[str, Any]) -> None:
        nonlocal payload_version
        with payload_lock:
            latest_payload.clear()
            latest_payload.update(data)
            payload_version += 1

    def _apply_conn_pill(kind: str, text: str) -> None:
        palette = {
            "disconnected": ("○ " + text, "#1E293B", "#94A3B8", "#38BDF8"),
            "connecting": ("◌ " + text, "#451A03", "#FBBF24", "#F59E0B"),
            "connected": ("● " + text, "#064E3B", "#34D399", "#10B981"),
            "acquiring": ("● " + text, "#0C4A6E", "#38BDF8", "#38BDF8"),
            "error": ("● " + text, "#450A0A", "#F87171", "#EF4444"),
        }
        label, bg, fg, dot = palette.get(kind, palette["disconnected"])
        conn_pill_var.set(label)
        conn_pill.configure(bg=bg, fg=fg)
        status_dot.configure(fg=dot)

    def _refresh_disconnect_btn() -> None:
        alive = worker_thread is not None and worker_thread.is_alive()
        has_conn, _, _ = session_holder.info()
        disconnect_btn.config(state=(tk.NORMAL if (has_conn and not alive) else tk.DISABLED))

    def disconnect_moku() -> None:
        if worker_thread is not None and worker_thread.is_alive():
            return
        disconnect_btn.config(state=tk.DISABLED)
        status_var.set("Releasing Moku connection...")
        def _rel() -> None:
            err = session_holder.release()
            if err is not None:
                ui_events.put(("status", f"Disconnect error · {type(err).__name__}: {err}"))
                ui_events.put(("conn", ("error", "Disconnect error")))
            else:
                ui_events.put(("status", f"Disconnected · Moku released · {display_root}"))
                ui_events.put(("conn", ("disconnected", "Disconnected")))
            ui_events.put(("refresh_btns", None))
        threading.Thread(target=_rel, daemon=True).start()

    def start_capture() -> None:
        nonlocal worker_thread
        if worker_thread and worker_thread.is_alive():
            return
        addr = ip_var.get().strip()
        if not addr:
            status_var.set("Enter Moku IP address.")
            return
        try:
            alpha = float(ema_alpha_var.get().strip())
            if not 0.0 < alpha <= 1.0:
                raise ValueError
        except ValueError:
            status_var.set("EMA α must be in (0, 1].")
            return
        mode = mode_var.get().strip() or DEFAULT_CAPTURE_MODE
        if mode not in CAPTURE_MODES:
            status_var.set(f"Mode must be one of {CAPTURE_MODES}.")
            return
        use_roll = bool(roll_var.get())
        use_auto = bool(auto_var.get())
        stop_event.clear()
        start_btn.config(state=tk.DISABLED)
        stop_btn.config(state=tk.NORMAL)
        disconnect_btn.config(state=tk.DISABLED)
        task_id = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S_%f")
        trigger_note = "Auto Freq" if use_auto else ("Input1 peak trigger" if mode == "single" else "Auto trigger + xcorr align")
        warm = session_holder.matches(addr, mode)
        _apply_conn_pill("acquiring" if warm else "connecting", f"{'Acquiring' if warm else 'Connecting'} · {mode}")
        status_var.set(
            f"{'Warm start' if warm else 'Connecting'} · {mode} ({trigger_note}) · EMA α={alpha:.2f} · roll={use_roll} · {task_id}"
        )

        def _worker() -> None:
            try:
                run_capture(
                    ip_address=addr,
                    output_root=universal_root,
                    task_id=task_id,
                    stop_event=stop_event,
                    average_window=average_window,
                    window_write_every=window_write_every,
                    ema_alpha=alpha,
                    ema_fast_alpha=max(alpha, ema_fast_alpha),
                    ema_jump_sigma=ema_jump_sigma,
                    capture_mode=mode,
                    roll_to_trough=use_roll,
                    auto_detect=use_auto,
                    auto_wms_fit=auto_wms_fit,
                    isolate_features=isolate_features,
                    frame_callback=on_frame,
                    session_holder=session_holder,
                    state_callback=lambda k, t: ui_events.put(("conn", (k, t))),
                    profile_callback=lambda prof: ui_events.put(("profile", (prof, mode))),
                )
                ui_events.put(("status", f"Stopped (session warm for instant restart) · {display_root}"))
            except Exception as exc:
                friendly = _friendly_moku_error(exc)
                if _is_link_drop_error(exc):
                    ui_events.put(("conn", ("error", "Link lost")))
                    ui_events.put(("status", f"Error · {friendly}"))
                else:
                    _log_err("gui-worker", exc)
                    ui_events.put(("conn", ("error", "Error")))
                    ui_events.put(("status", f"Error · {friendly}"))
            finally:
                ui_events.put(("finished", None))

        worker_thread = threading.Thread(target=_worker, daemon=True)
        worker_thread.start()

    start_btn.config(command=start_capture)
    stop_btn.config(command=lambda: (stop_event.set(), status_var.set("Stopping after current cycle...")))
    disconnect_btn.config(command=disconnect_moku)

    def _show_wms_fit_window(fit_res: Any, out_dir: Path) -> None:
        win = tk.Toplevel(root)
        win.title("WMS-1f Voigt Autofit Result")
        win.geometry("860x560")
        win.configure(bg="#090F1D")
        try:
            if ICON_ICO_PATH.exists():
                win.iconbitmap(default=str(ICON_ICO_PATH))
        except Exception:
            pass
        warn_txt = f"  |  {'; '.join(fit_res.warnings)}" if fit_res.warnings else ""
        tk.Label(
            win,
            text=(
                f"P = {fit_res.pressure_bar:.3f} bar  |  H₂O = {fit_res.mole_percent:.3f}%  |  "
                f"R² = {fit_res.r_squared:.4f}  |  RMSE = {fit_res.rmse:.4g}  |  "
                f"{fit_res.elapsed_s * 1000:.0f} ms{warn_txt}"
            ),
            bg="#0F172A", fg="#38BDF8", font=("Consolas", 9, "bold"),
            padx=12, pady=8, anchor="w",
        ).pack(fill=tk.X, padx=10, pady=(10, 4))
        fit_fig = Figure(figsize=(8.2, 4.4), dpi=100, facecolor="#090F1D")
        fgs = fit_fig.add_gridspec(2, 1, height_ratios=[2.2, 1.0], left=0.09, right=0.97, top=0.92, bottom=0.11, hspace=0.35)
        ax1 = fit_fig.add_subplot(fgs[0, 0], facecolor="#0F172A")
        ax2 = fit_fig.add_subplot(fgs[1, 0], facecolor="#0F172A")
        for a in (ax1, ax2):
            a.tick_params(colors="#CBD5E1", labelsize=8)
            a.spines["top"].set_visible(False)
            a.spines["right"].set_visible(False)
            a.spines["left"].set_color("#334155")
            a.spines["bottom"].set_color("#334155")
            a.grid(True, linestyle="--", linewidth=0.5, color="#1E293B")
        ax1.plot(fit_res.wavelength_nm, fit_res.lhs, color="#38BDF8", lw=1.5, marker=".", ms=3.0, label="LHS (R1f / baseline)")
        ax1.plot(fit_res.wavelength_nm, fit_res.rhs, color="#F43F5E", lw=1.7, label="RHS (HITRAN Voigt fit)")
        ax1.set_ylabel("Normalized R1f", color="#E2E8F0", fontsize=8.5)
        ax1.set_title(f"Saved: {_display_root_label(out_dir)}/wms_fit.json & wms_fit_plot.png", loc="left", color="#94A3B8", fontsize=8.5)
        ax1.legend(loc="best", fontsize=8, facecolor="#090F1D", edgecolor="#334155")
        ax2.plot(fit_res.wavelength_nm, fit_res.residual, color="#34D399", lw=1.2)
        ax2.axhline(0.0, color="#64748B", lw=0.8, ls="--")
        ax2.set_xlabel("Wavelength (nm)", color="#E2E8F0", fontsize=8.5)
        ax2.set_ylabel("Residual", color="#E2E8F0", fontsize=8.5)
        fit_canvas = FigureCanvasTkAgg(fit_fig, master=win)
        fit_canvas.get_tk_widget().configure(bg="#090F1D", highlightthickness=0)
        fit_canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True, padx=10, pady=(4, 10))
        fit_canvas.draw()

    def run_wms_fit_async() -> None:
        with payload_lock:
            snap = dict(latest_payload)
        r1f_data = snap.get("1f_avg") if snap.get("1f_avg") is not None else snap.get("1f_raw")
        if r1f_data is None:
            status_var.set("No 1f trace available to fit yet — capture or load data first.")
            return
        r2f_data = snap.get("2f_avg") if snap.get("2f_avg") is not None else snap.get("2f_raw")
        pd_data = snap.get("input_v")
        folder_name = snap.get("folder")
        out_dir = (universal_root / folder_name) if (folder_name and (universal_root / folder_name).is_dir()) else (universal_root.parent / "wms_fit")
        fit_btn.config(state=tk.DISABLED)
        status_var.set("Running WMS-1f Voigt autofit...")

        def _fit_worker() -> None:
            try:
                import wms_autofit as wms
                res = wms.fit_wms_1f(
                    r1f=np.asarray(r1f_data, dtype=float),
                    r2f=(None if r2f_data is None else np.asarray(r2f_data, dtype=float)),
                    pd_signal=(None if pd_data is None else np.asarray(pd_data, dtype=float)),
                )
                wms.save_fit_outputs(res, out_dir)
                ui_events.put(("wms_fit", (res, out_dir)))
            except Exception as exc:
                _log_err("wms-fit", exc)
                ui_events.put(("status", f"WMS Fit error · {type(exc).__name__}: {exc}"))
            finally:
                ui_events.put(("fit_done", None))

        threading.Thread(target=_fit_worker, daemon=True).start()

    fit_btn.config(command=run_wms_fit_async)

    def _begin_transition(snap: Dict[str, Any], instant: bool = False) -> None:
        if not snap or snap.get("time_s") is None:
            return
        t_base_ms = np.asarray(snap["time_s"], dtype=float) * 1000.0
        targets = {
            "input": (t_base_ms + disp_offset_ms, None if snap.get("input_v") is None else np.asarray(snap["input_v"], dtype=float) * 1000.0),
            "1f_avg": (np.asarray(snap.get("1f_avg_t", snap["time_s"]), dtype=float) * 1000.0 + disp_offset_ms, None if snap.get("1f_avg") is None else np.asarray(snap["1f_avg"], dtype=float) * 1000.0),
            "1f_raw": (np.asarray(snap.get("1f_raw_t", snap["time_s"]), dtype=float) * 1000.0 + disp_offset_ms, None if snap.get("1f_raw") is None else np.asarray(snap["1f_raw"], dtype=float) * 1000.0),
            "2f_avg": (np.asarray(snap.get("2f_avg_t", snap["time_s"]), dtype=float) * 1000.0 + disp_offset_ms, None if snap.get("2f_avg") is None else np.asarray(snap["2f_avg"], dtype=float) * 1000.0),
            "2f_raw": (np.asarray(snap.get("2f_raw_t", snap["time_s"]), dtype=float) * 1000.0 + disp_offset_ms, None if snap.get("2f_raw") is None else np.asarray(snap["2f_raw"], dtype=float) * 1000.0),
        }
        for k, (tk, yk) in targets.items():
            if yk is not None and len(tk) != len(yk):
                targets[k] = (np.linspace(tk[0] if len(tk) else 0.0, tk[-1] if len(tk) else CAPTURE_SPAN_MS, len(yk)), yk)

        need_full = not blit_state["ready"] or blit_state["bg"] is None
        t_harm_ms = targets["1f_avg"][0]
        if len(t_harm_ms) >= 2:
            new_bmin = float(t_harm_ms[0])
            new_bmax = float(t_harm_ms[-1])
            was_full = abs(zoom_state["xmin"] - active_bounds["xmin"]) < 0.05 and abs(zoom_state["xmax"] - active_bounds["xmax"]) < 0.05
            if abs(new_bmin - active_bounds["xmin"]) > 1e-4 or abs(new_bmax - active_bounds["xmax"]) > 1e-4:
                need_full = True
            active_bounds["xmin"], active_bounds["xmax"] = new_bmin, new_bmax
            if instant or was_full:
                if abs(zoom_state["xmin"] - new_bmin) > 1e-4 or abs(zoom_state["xmax"] - new_bmax) > 1e-4:
                    need_full = True
                zoom_state["xmin"], zoom_state["xmax"] = new_bmin, new_bmax

        starts: Dict[str, np.ndarray] = {}
        new_targets: Dict[str, np.ndarray] = {}
        t_arrays: Dict[str, np.ndarray] = {}
        any_delta = False

        for key, p in panel_objs.items():
            t_arr, y_mv = targets[key]
            if y_mv is not None and len(y_mv) == len(t_arr):
                prev = smooth_buffers.get(key)
                if instant or prev is None or prev[1].shape != y_mv.shape:
                    y_start = y_mv.copy()
                else:
                    y_start = prev[1].copy()
                    if float(np.max(np.abs(y_mv - y_start))) > 0.02:
                        any_delta = True
                starts[key] = y_start
                new_targets[key] = y_mv
                t_arrays[key] = t_arr
                smooth_buffers[key] = (t_arr, y_start)
                p["line"].set_data(t_arr, y_start)

                # Fit ylim comfortably around BOTH start and target so mid-glide frames
                # only need fast blit() without expensive full axis redraws.
                ymin = min(float(np.min(y_start)), float(np.min(y_mv)))
                ymax = max(float(np.max(y_start)), float(np.max(y_mv)))
                pad = max(0.5, 0.12 * (ymax - ymin if ymax > ymin else 1.0))
                new_lo, new_hi = ymin - pad, ymax + pad
                cur_lo, cur_hi = p["ax"].get_ylim()
                if (
                    instant
                    or cur_lo > ymin
                    or cur_hi < ymax
                    or (cur_hi - cur_lo) > 1.8 * max(1.0, new_hi - new_lo)
                ):
                    p["ax"].set_ylim(new_lo, new_hi)
                    need_full = True
                if key == "input" and len(t_arr) >= 2:
                    p["ax"].set_xlim(float(t_arr[0]), float(t_arr[-1]))
                else:
                    p["ax"].set_xlim(zoom_state["xmin"], zoom_state["xmax"])

                pk_disp, tpk_disp = _compute_peak_stats_mv(t_arr, y_start)
                p["peak_pt"].set_data([tpk_disp] if tpk_disp is not None else [], [pk_disp] if pk_disp is not None else [])
                # Title always reports exact true target telemetry (and avoids title redraw flicker).
                pk, tpk = _compute_peak_stats_mv(t_arr, y_mv)
                fhz = float(snap.get(f"{p['harmonic']}_freq_hz", p["default_freq"]))
                lbl = "INPUT (CAL REF)" if (key == "input" and snap.get("capture_mode") == "dual") else key.replace("_", " ").upper()
                if key == "input":
                    r_hz = snap.get("ramp_freq_hz")
                    r_str = f"{float(r_hz):.1f} Hz" if r_hz else "--"
                    freq_part = f"Ramp: {r_str}  |  Mod: {_format_freq_label(fhz)}"
                else:
                    freq_part = f"Freq: {_format_freq_label(fhz)}"
                title = (
                    f"{lbl}  |  Peak: {pk:.2f} mV  |  t_peak: {tpk:.2f} ms  |  {freq_part}"
                    if pk is not None else f"{lbl}  |  Peak: -- mV  |  t_peak: -- ms  |  {freq_part}"
                )
                if title != p["last_title"]:
                    p["title"].set_text(title)
                    p["last_title"] = title
                    need_full = True
            if p["badge"] is not None:
                h = p["harmonic"]
                trig = bool(snap.get(f"{h}_ema_triggered", False))
                badge_str = (
                    f"FAST α={snap.get(f'{h}_ema_alpha', ema_alpha):.2f} | z={snap.get(f'{h}_max_z', 0.0):.1f} | n={snap.get(f'{h}_frames', 0)}"
                    if trig else f"EMA α={snap.get(f'{h}_ema_alpha', ema_alpha):.2f} | n={snap.get(f'{h}_frames', 0)}"
                )
                if badge_str != p["last_badge"]:
                    p["badge"].set_text(badge_str)
                    p["badge"].get_bbox_patch().set_edgecolor("#F43F5E" if trig else "#334155")
                    p["last_badge"] = badge_str
                    need_full = True

        cycle_badge_var.set(f"Cycles: {snap.get('cycle', 0)}  |  Saved: {snap.get('kept_folders', 0)}/{MAX_SAVED_TIMESTAMP_FOLDERS}")

        if need_full:
            _full_draw()
        else:
            _blit_draw()

        if instant or not any_delta:
            anim_state.update({"active": False, "starts": {}, "targets": {}, "t_arrays": {}})
        else:
            # Anchor start_ts AFTER _full_draw() so a 100+ ms title/ylim redraw
            # never consumes the beginning of the eased glide animation.
            anim_state.update({
                "active": True,
                "start_ts": time.perf_counter(),
                "starts": starts,
                "targets": new_targets,
                "t_arrays": t_arrays,
            })

    def _step_transition(now: float) -> None:
        if not anim_state["active"]:
            return
        u = min(1.0, max(0.0, (now - anim_state["start_ts"]) / SMOOTH_TRANSITION_DURATION_S))
        # Ease-out cubic: zero pop on frame 1, silky deceleration into exact target.
        eased = 1.0 - (1.0 - u) ** 3
        for key, y_target in anim_state["targets"].items():
            p = panel_objs[key]
            y_start = anim_state["starts"][key]
            t_arr = anim_state["t_arrays"][key]
            y_plot = y_target.copy() if u >= 1.0 else (y_start + eased * (y_target - y_start))
            smooth_buffers[key] = (t_arr, y_plot)
            p["line"].set_data(t_arr, y_plot)
            pk_disp, tpk_disp = _compute_peak_stats_mv(t_arr, y_plot)
            p["peak_pt"].set_data([tpk_disp] if tpk_disp is not None else [], [pk_disp] if pk_disp is not None else [])
        _blit_draw()
        if u >= 1.0:
            anim_state["active"] = False
            anim_state["starts"] = {}
            anim_state["targets"] = {}
            anim_state["t_arrays"] = {}

    def poll_ui() -> None:
        nonlocal rendered_version, last_draw_ts
        while True:
            try:
                kind, val = ui_events.get_nowait()
            except queue.Empty:
                break
            if kind == "status":
                status_var.set(str(val))
            elif kind == "profile":
                prof, p_mode = val
                now_p = time.perf_counter()
                r_hz = prof.get("f_ramp_hz")
                new_vals = {
                    "ramp": f"RAMP {float(r_hz):.1f} Hz" if r_hz else "RAMP --",
                    "f1": f"1f {_format_freq_label(float(prof['f_1f_hz']))}",
                    "f2": f"2f {_format_freq_label(float(prof['f_2f_hz']))}",
                    "lpf": f"LPF {_format_freq_label(float(prof['filter_hz']))}",
                    "span": f"SPAN {float(prof['capture_span_s']) * 1000.0:.1f} ms",
                }
                if prof.get("trigger_note"):
                    new_vals["trig"] = f"TRIG {prof['trigger_note']}"
                changed_parts = []
                for pk, ptxt in new_vals.items():
                    old_txt = prev_profile_vals.get(pk)
                    if old_txt is not None and old_txt != ptxt and pk in ("ramp", "f1", "f2", "span"):
                        changed_parts.append(f"{old_txt} → {ptxt}")
                        sig_labels[pk].configure(highlightbackground="#34D399", bg="#064E3B")
                        flash_until[pk] = now_p + 2.5
                    sig_vars[pk].set(ptxt)
                    prev_profile_vals[pk] = ptxt
                if changed_parts:
                    status_var.set("⚡ Updated: " + "  |  ".join(changed_parts))
                else:
                    status_var.set(f"{_format_signal_profile(prof)} · {p_mode}")
            elif kind == "conn":
                _apply_conn_pill(val[0], val[1])
            elif kind == "refresh_btns":
                _refresh_disconnect_btn()
            elif kind == "wms_fit":
                fit_res, out_dir = val
                status_var.set(
                    f"WMS Fit: P={fit_res.pressure_bar:.3f} bar · H₂O={fit_res.mole_percent:.3f}% · R²={fit_res.r_squared:.4f}"
                )
                _show_wms_fit_window(fit_res, out_dir)
            elif kind == "fit_done":
                fit_btn.config(state=tk.NORMAL)
            elif kind == "finished":
                start_btn.config(state=tk.NORMAL)
                stop_btn.config(state=tk.DISABLED)
                _refresh_disconnect_btn()

        # Clear temporary highlight flash on updated frequency badges
        now_f = time.perf_counter()
        for fk in list(flash_until):
            if now_f >= flash_until[fk]:
                sig_labels[fk].configure(highlightbackground="#334155", bg="#090F1D")
                del flash_until[fk]

        if closing_deadline is not None and (
            worker_thread is None or not worker_thread.is_alive() or time.perf_counter() >= closing_deadline
        ):
            session_holder.release()
            root.destroy()
            return

        avg_timing_var.set(_format_avg_timing_label(LATEST_TIMING_TRACKER.snapshot()))
        with payload_lock:
            snap, ver = dict(latest_payload), payload_version
        now = time.perf_counter()
        if ver != rendered_version:
            _begin_transition(snap, instant=(rendered_version == -1))
            last_draw_ts = now
            rendered_version = ver
        elif anim_state["active"] and (now - last_draw_ts) >= 0.015:
            _step_transition(now)
            last_draw_ts = now
        root.after(UI_TICK_MS, poll_ui)

    def on_close() -> None:
        nonlocal closing_deadline
        stop_event.set()
        if worker_thread is not None and worker_thread.is_alive():
            closing_deadline = time.perf_counter() + 6.0
            status_var.set("Stopping acquisition & releasing Moku before closing...")
        else:
            session_holder.release()
            root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    _begin_transition(latest_payload, instant=True)
    rendered_version = payload_version
    root.after(UI_TICK_MS, poll_ui)
    root.mainloop()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Optimized Lock-In GUI capture (lockin_only format).")
    parser.add_argument(
        "--ip-address",
        default=os.getenv("MOKU_IP", ""),
        help="Moku IP address (or set MOKU_IP environment variable)",
    )
    parser.add_argument("--mode", choices=CAPTURE_MODES, default=DEFAULT_CAPTURE_MODE)
    parser.add_argument("--ema-alpha", type=float, default=EMA_ALPHA)
    parser.add_argument("--ema-fast-alpha", type=float, default=EMA_FAST_ALPHA)
    parser.add_argument("--ema-jump-sigma", type=float, default=EMA_JUMP_SIGMA)
    parser.add_argument("--display-offset-ms", type=float, default=DEFAULT_DISPLAY_OFFSET_MS, help="Visual-only x-axis offset in ms (default: 0.0)")
    parser.add_argument("--average-frames", type=int, default=MAX_AVERAGE_FRAMES)
    parser.add_argument("--window-write-every", type=int, default=DEFAULT_WINDOW_WRITE_EVERY)
    parser.add_argument("--no-roll", action="store_true", help="Disable circular trough roll alignment")
    parser.add_argument("--no-auto-detect", action="store_true", help="Disable automatic input frequency detection and tuning")
    parser.add_argument("--no-auto-wms-fit", action="store_true", help="Disable automatic per-frame WMS-1f Voigt processing")
    parser.add_argument("--no-isolate", action="store_true", help="Keep full raw frame including ramp flyback spikes")
    parser.add_argument(
        "--output-root",
        type=Path,
        default=Path(__file__).resolve().parent / "work results" / "lockin_only",
    )
    args = parser.parse_args(argv)
    if not 1 <= args.average_frames <= MAX_AVERAGE_FRAMES:
        parser.error(f"--average-frames must be between 1 and {MAX_AVERAGE_FRAMES}.")
    if args.window_write_every < 1:
        parser.error("--window-write-every must be at least 1.")
    if not 0.0 < args.ema_alpha <= 1.0:
        parser.error("--ema-alpha must be in (0, 1].")
    if not args.ema_alpha <= args.ema_fast_alpha <= 1.0:
        parser.error("--ema-fast-alpha must be in [--ema-alpha, 1].")
    if args.ema_jump_sigma <= 0.0:
        parser.error("--ema-jump-sigma must be > 0.")
    launch_gui(
        ip_address=args.ip_address,
        average_window=args.average_frames,
        output_root=args.output_root,
        window_write_every=args.window_write_every,
        ema_alpha=args.ema_alpha,
        ema_fast_alpha=args.ema_fast_alpha,
        ema_jump_sigma=args.ema_jump_sigma,
        capture_mode=args.mode,
        roll_to_trough=not args.no_roll,
        display_offset_ms=args.display_offset_ms,
        auto_detect=not args.no_auto_detect,
        auto_wms_fit=not args.no_auto_wms_fit,
        isolate_features=not args.no_isolate,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
