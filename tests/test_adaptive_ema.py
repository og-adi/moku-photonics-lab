"""Unit tests dedicated to AdaptiveEMATraceAverage (noise suppression, jump detection, validation)."""

import numpy as np
import pytest

import final_gui_and_acquisition_avg as app


def test_adc_noise_floor_matches_12bit_moku_go() -> None:
    # 12-bit over 10 Vpp -> LSB = 10 / 4096 V, sigma = LSB / sqrt(12)
    expected_lsb = 10.0 / 4096.0
    expected_var = (expected_lsb / np.sqrt(12.0)) ** 2
    assert np.isclose(app.EMA_MIN_VAR_V2, expected_var, rtol=1e-12)
    assert np.isclose(np.sqrt(app.EMA_MIN_VAR_V2) * 1e3, 0.705, atol=0.01)


def test_steady_state_suppresses_gaussian_noise() -> None:
    rng = np.random.default_rng(123)
    t = np.linspace(0.0, app.CAPTURE_SPAN_S, 256)
    clean = np.full(256, 0.030)
    ema = app.AdaptiveEMATraceAverage(alpha=0.25, fast_alpha=0.85, jump_sigma=4.0)

    raw_stds = []
    for _ in range(30):
        noisy = clean + rng.normal(0.0, 0.0007, size=256)
        raw_stds.append(float(np.std(noisy - clean)))
        ema.add(t, noisy)

    assert ema.frame_count == 30
    assert ema.mean is not None
    assert float(np.std(ema.mean - clean)) < np.mean(raw_stds) * 0.65


def test_jump_detection_respects_min_frames_for_jump() -> None:
    t = np.linspace(0.0, app.CAPTURE_SPAN_S, 64)
    baseline = np.full(64, 0.010)

    # Before min_frames_for_jump: a large step must NOT trigger fast_alpha
    ema_early = app.AdaptiveEMATraceAverage(
        alpha=0.25,
        fast_alpha=0.85,
        jump_sigma=4.0,
        min_frames_for_jump=5,
    )
    for _ in range(3):
        ema_early.add(t, baseline)
    ema_early.add(t, np.full(64, 0.050))
    assert not ema_early.last_triggered
    assert ema_early.last_alpha == 0.25

    # Once frame_count >= min_frames_for_jump on a steady baseline: jump DOES trigger fast_alpha
    ema_ready = app.AdaptiveEMATraceAverage(
        alpha=0.25,
        fast_alpha=0.85,
        jump_sigma=4.0,
        min_frames_for_jump=5,
    )
    for _ in range(5):
        ema_ready.add(t, baseline)
    ema_ready.add(t, np.full(64, 0.050))
    assert ema_ready.last_triggered is True
    assert ema_ready.last_alpha == 0.85
    assert ema_ready.last_max_z > 4.0


def test_reset_clears_state_and_timebase_mismatch_reinitializes() -> None:
    ema = app.AdaptiveEMATraceAverage(alpha=0.25, fast_alpha=0.85)
    t_100 = np.linspace(0.0, 0.1, 128)
    t_10 = np.linspace(0.0, 0.01, 128)

    ema.add(t_100, np.full(128, 1.0))
    ema.add(t_100, np.full(128, 1.0))
    assert ema.frame_count == 2

    # Mismatched timebase span resets cleanly
    ema.add(t_10, np.full(128, 2.0))
    assert ema.frame_count == 1
    np.testing.assert_allclose(ema.mean, 2.0)

    # Shifted start time also resets cleanly
    ema.add(t_10 + 0.005, np.full(128, 3.0))
    assert ema.frame_count == 1
    np.testing.assert_allclose(ema.mean, 3.0)

    ema.reset()
    assert ema.frame_count == 0
    assert ema.mean is None
    assert ema.time_s is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"alpha": 0.0},
        {"alpha": -0.1},
        {"alpha": 1.01},
        {"alpha": 0.5, "fast_alpha": 0.4},
        {"alpha": 0.5, "fast_alpha": 1.2},
        {"jump_sigma": 0.0},
        {"min_var": 0.0},
        {"min_frames_for_jump": 0},
    ],
)
def test_invalid_parameters_raise_value_error(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        app.AdaptiveEMATraceAverage(**kwargs)
