"""Unit tests for ramp trough detection, circular roll, FFT lag alignment, and near-peak trigger calibration."""

import numpy as np
import pytest

import final_gui_and_acquisition_avg as app


def test_find_ramp_trough_index_has_no_boxcar_bias_on_clean_and_noisy_ramps() -> None:
    n = 1024
    half_ramp = np.linspace(-1.0, 1.0, n // 2, endpoint=False)
    ramp = np.concatenate([half_ramp, half_ramp])

    for shift in (120, 260, 410):
        shifted = np.roll(ramp, shift)
        idx = app._find_ramp_trough_index(shifted)
        # Accept either identical period trough (shift or shift + n//2) within ±2 samples
        dist = min(abs(idx - shift), abs(idx - (shift + n // 2)))
        assert dist <= 2, f"shift={shift}, detected={idx}"

    rng = np.random.default_rng(7)
    noisy = np.roll(ramp, 200) + rng.normal(0.0, 0.002, size=n)
    idx_noisy = app._find_ramp_trough_index(noisy)
    assert min(abs(idx_noisy - 200), abs(idx_noisy - 712)) <= 2


def test_roll_frame_to_ramp_start_shifts_all_channels_together() -> None:
    n = 512
    t = np.linspace(0.0, app.CAPTURE_SPAN_S, n)
    ramp = np.linspace(0.0, 1.0, n)
    f1 = np.zeros(n)
    f2 = np.zeros(n)
    f1[150] = 1.0
    f2[320] = 2.0

    t_rot, in_rot, f1_rot, f2_rot, used = app._roll_frame_to_ramp_start(
        t, np.roll(ramp, 100), np.roll(f1, 100), np.roll(f2, 100), trough_idx=100
    )
    assert used == 100
    assert t_rot[0] == 0.0
    assert np.isclose(in_rot[0], 0.0)
    assert int(np.argmax(f1_rot)) == 150
    assert int(np.argmax(f2_rot)) == 320


def test_fft_xcorr_aligns_arbitrary_shift_and_gates_low_correlation() -> None:
    n = 1024
    x = np.arange(n, dtype=float)
    ref = np.exp(-((x - 450.0) / 30.0) ** 2) - 0.5 * np.exp(-((x - 510.0) / 25.0) ** 2)

    # Full-range shift (typical in dual-mode Auto trigger)
    for shift in (-340, -17, 173, 405):
        shifted = np.roll(ref, shift)
        aligned, lag = app._align_trace_to_reference(ref, shifted, max_lag=None, min_score=0.8)
        assert lag == -shift
        np.testing.assert_allclose(aligned, ref, atol=1e-12)

    # Constant (zero-variance) trace returns 0 lag safely
    aligned_const, lag_const = app._align_trace_to_reference(ref, np.full(n, 0.5))
    assert lag_const == 0
    np.testing.assert_allclose(aligned_const, 0.5)

    # Shift outside max_lag is rejected cleanly
    far = np.roll(ref, 300)
    assert app._estimate_frame_lag_samples(ref, far, max_lag=64, min_score=0.8) == 0


def test_lock_frame_pair_preserves_relative_offset() -> None:
    n = 1024
    x = np.arange(n, dtype=float)
    ref_in = np.linspace(0.0, 1.0, n)
    f1 = np.exp(-((x - 300.0) / 20.0) ** 2)
    f2 = np.exp(-((x - 620.0) / 18.0) ** 2)

    in_l, f1_l, f2_l, lag = app._lock_frame_pair_to_reference(
        ref_in, np.roll(ref_in, 24), np.roll(f1, 24), np.roll(f2, 24), trough_idx=0, max_lag=128
    )
    assert lag == -24
    np.testing.assert_allclose(in_l, ref_in, atol=1e-12)
    np.testing.assert_allclose(f1_l, f1, atol=1e-12)
    np.testing.assert_allclose(f2_l, f2, atol=1e-12)


def test_calibrate_near_peak_trigger_level_clamping_and_fallback() -> None:
    calls = []

    class DummyInst:
        def set_trigger(self, **kwargs):
            calls.append(kwargs)
            return {}

    ramp = np.linspace(-1.0, 1.05, 1024)
    lvl = app._calibrate_near_peak_trigger([ramp, ramp], [("input", DummyInst())])
    assert 1.0 < lvl <= 1.05
    assert calls[0]["mode"] == "Normal"
    assert calls[0]["source"] == "ProbeA"
    assert calls[0]["edge"] == "Rising"
    assert calls[0]["hysteresis"] == app.TRIGGER_HYSTERESIS_V

    # Clamp high peaks inside TRIGGER_CLAMP_V
    high = np.linspace(0.0, 4.95, 256)
    clamped = app._calibrate_near_peak_trigger([high], [("input", DummyInst())])
    assert clamped == app.TRIGGER_CLAMP_V

    # Out-of-range input (> 5 V) fails loudly
    with pytest.raises(RuntimeError):
        app._calibrate_near_peak_trigger([np.array([0.0, 5.5])], [("input", DummyInst())])

    # Fallback when SDK signature rejects extended kwargs
    legacy_calls = []

    class LegacyInst:
        def set_trigger(self, mode, source, level):
            legacy_calls.append((mode, source, level))

    app._calibrate_near_peak_trigger([ramp], [("input", LegacyInst())])
    assert legacy_calls and legacy_calls[0][0] == "Auto"
