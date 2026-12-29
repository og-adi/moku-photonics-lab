"""Unit & integration tests for automatic input frequency detection and dynamic Lock-In tuning."""

import threading
from pathlib import Path

import numpy as np
import pytest

import final_gui_and_acquisition_avg as app


def _synth_ramp_plus_sine(
    t_s: np.ndarray,
    f_ramp_hz: float | None,
    f_mod_hz: float | None,
    ramp_vpp: float = 0.40,
    mod_amp_v: float = 0.015,
    noise_std_v: float = 0.0007,
    seed: int = 42,
) -> np.ndarray:
    rng = np.random.default_rng(seed)
    y = np.full_like(t_s, 0.80, dtype=float)
    if f_ramp_hz is not None:
        y += ramp_vpp * (((t_s * f_ramp_hz) % 1.0) - 0.5)
    if f_mod_hz is not None:
        y += mod_amp_v * np.sin(2.0 * np.pi * f_mod_hz * t_s)
    if noise_std_v > 0:
        y += rng.normal(0.0, noise_std_v, size=len(t_s))
    return y


class _SignalGenLockIn:
    """Simulated LockInAmp whose Input 1 carries a configurable ramp + carrier signal."""

    def __init__(
        self,
        f_ramp_hz: float | None,
        f_mod_hz: float | None,
        single_monitor: bool = False,
        ramp_vpp: float = 0.40,
        mod_amp_v: float = 0.015,
        noise_std_v: float = 0.0007,
    ) -> None:
        self.f_ramp_hz = f_ramp_hz
        self.f_mod_hz = f_mod_hz
        self.single_monitor = single_monitor
        self.ramp_vpp = ramp_vpp
        self.mod_amp_v = mod_amp_v
        self.noise_std_v = noise_std_v
        self.span_s = 0.1
        self.demod_freqs = []
        self.filter_hz = []
        self.timebases = []
        self.triggers = []
        self.monitors = []
        self.released = False
        self._call = 0

    def set_frontend(self, **_kw):
        return {}

    def set_demodulation(self, **kw):
        self.demod_freqs.append(float(kw["frequency"]))
        return {}

    def set_filter(self, **kw):
        self.filter_hz.append(float(kw["corner_frequency"]))
        return {"corner_frequency": float(kw["corner_frequency"])}

    def set_polar_mode(self, **_kw):
        return {}

    def set_outputs(self, **_kw):
        return {}

    def set_gain(self, **_kw):
        return {}

    def set_monitor(self, ch, src):
        if self.single_monitor and ch != 1:
            raise RuntimeError("Invalid channel. Number of available channels: 1")
        self.monitors.append((ch, src))
        return {}

    def set_timebase(self, _t1, t2):
        self.span_s = float(t2)
        self.timebases.append(self.span_s)
        return {}

    def set_trigger(self, **kw):
        self.triggers.append(kw)
        return {}

    def get_data(self, **_kw):
        self._call += 1
        t = np.linspace(0.0, self.span_s, app.SAMPLE_COUNT, endpoint=False)
        sig_in = _synth_ramp_plus_sine(
            t, self.f_ramp_hz, self.f_mod_hz,
            ramp_vpp=self.ramp_vpp, mod_amp_v=self.mod_amp_v,
            noise_std_v=self.noise_std_v, seed=100 + self._call,
        )
        sig_out = 0.03 * np.exp(-((t - 0.5 * self.span_s) / max(0.002, 0.08 * self.span_s)) ** 2)
        if self.single_monitor:
            cur_src = self.monitors[-1][1] if self.monitors else "Input1"
            return {"time": t, "ch1": sig_in if cur_src == "Input1" else sig_out}
        return {"time": t, "ch1": sig_in, "ch2": sig_out}

    def relinquish_ownership(self):
        self.released = True


@pytest.mark.parametrize(
    "f_ramp, f_mod, expected_span",
    [
        (10.0, 8_000.0, 0.10),
        (20.0, 12_000.0, 0.05),
        (50.0, 25_000.0, 0.02),
        (10.0, 120_000.0, 0.10),
        (10.0, 600.0, 0.10),     # mid-band fallback path (< 1.5 kHz)
    ],
)
def test_detect_input_signal_profile_unaliased_multi_band(
    f_ramp: float, f_mod: float, expected_span: float
) -> None:
    inst = _SignalGenLockIn(f_ramp_hz=f_ramp, f_mod_hz=f_mod)
    prof = app._detect_input_signal_profile(inst, capture_mode="single")

    assert prof["detected"] is True
    assert prof["mod_detected"] is True
    assert prof["ramp_detected"] is True
    assert np.isclose(prof["f_1f_hz"], f_mod, rtol=0.005)
    assert np.isclose(prof["f_2f_hz"], 2.0 * f_mod, rtol=0.005)
    assert np.isclose(prof["filter_hz"], f_mod / 10.0, rtol=0.005)
    assert np.isclose(prof["f_ramp_hz"], f_ramp, rtol=0.03)
    assert np.isclose(prof["capture_span_s"], expected_span, rtol=0.03)
    # Regression guard: hardware timebase MUST be restored from the 5 ms fine probe
    assert np.isclose(inst.span_s, expected_span, rtol=0.03)


def test_detect_input_signal_profile_pure_sine_and_dc_fallback() -> None:
    # Pure sine without ramp
    sine_inst = _SignalGenLockIn(f_ramp_hz=None, f_mod_hz=15_000.0, mod_amp_v=0.05)
    prof_sine = app._detect_input_signal_profile(sine_inst, capture_mode="single")
    assert prof_sine["mod_detected"] is True
    assert prof_sine["ramp_detected"] is False
    assert np.isclose(prof_sine["f_1f_hz"], 15_000.0, rtol=0.005)
    assert prof_sine["capture_span_s"] == app.CAPTURE_SPAN_S

    # Flat DC falls back cleanly instead of raising
    dc_inst = _SignalGenLockIn(f_ramp_hz=None, f_mod_hz=None, noise_std_v=0.0)
    prof_dc = app._detect_input_signal_profile(dc_inst, capture_mode="single")
    assert prof_dc["detected"] is False
    assert prof_dc["f_1f_hz"] == app.SINE_FREQUENCY_HZ
    assert prof_dc["f_2f_hz"] == 2.0 * app.SINE_FREQUENCY_HZ
    assert prof_dc["filter_hz"] == app.LOCKIN_FILTER_HZ
    assert prof_dc["capture_span_s"] == app.CAPTURE_SPAN_S


def test_run_capture_auto_tunes_single_mode_without_manual_config(
    monkeypatch, tmp_path: Path
) -> None:
    inst = _SignalGenLockIn(f_ramp_hz=20.0, f_mod_hz=12_000.0)
    monkeypatch.setattr(app, "LockInAmp", lambda *_a, **_kw: inst)
    profiles = []
    frames = []

    app.run_capture(
        ip_address="127.0.0.1",
        output_root=tmp_path,
        task_id="auto_single",
        stop_event=threading.Event(),
        average_window=5,
        max_valid_cycles=2,
        capture_mode="single",
        auto_detect=True,
        profile_callback=profiles.append,
        frame_callback=frames.append,
    )

    assert inst.released
    assert profiles and np.isclose(profiles[0]["f_1f_hz"], 12_000.0, rtol=0.005)
    assert np.isclose(inst.filter_hz[-1], 1_200.0, rtol=0.01)
    assert np.isclose(inst.timebases[-1], 0.05, rtol=0.03)
    assert np.isclose(frames[-1]["1f_freq_hz"], 12_000.0, rtol=0.005)
    assert np.isclose(frames[-1]["2f_freq_hz"], 24_000.0, rtol=0.005)


def test_run_capture_auto_tunes_dual_mim_mode(monkeypatch, tmp_path: Path) -> None:
    class FakeMIM:
        def __init__(self, *_a, **_kw):
            self.slots = {}
            self.released = False

        def set_instrument(self, slot, _cls):
            s = _SignalGenLockIn(f_ramp_hz=20.0, f_mod_hz=14_000.0, single_monitor=True)
            self.slots[slot] = s
            return s

        def set_connections(self, connections):
            return connections

        def set_frontend(self, **_kw):
            return {}

        def relinquish_ownership(self):
            self.released = True

    holder = {}
    monkeypatch.setattr(app, "MultiInstrument", lambda *a, **kw: holder.setdefault("mim", FakeMIM(*a, **kw)))
    frames = []

    app.run_capture(
        ip_address="127.0.0.1",
        output_root=tmp_path,
        task_id="auto_dual",
        stop_event=threading.Event(),
        average_window=5,
        max_valid_cycles=2,
        capture_mode="dual",
        auto_detect=True,
        frame_callback=frames.append,
    )

    mim = holder["mim"]
    assert mim.released
    assert np.isclose(mim.slots[1].demod_freqs[-1], 14_000.0, rtol=0.005)
    assert np.isclose(mim.slots[2].demod_freqs[-1], 28_000.0, rtol=0.005)
    assert np.isclose(mim.slots[1].filter_hz[-1], 1_400.0, rtol=0.01)
    assert np.isclose(mim.slots[2].filter_hz[-1], 1_400.0, rtol=0.01)
    assert mim.slots[1].triggers[-1]["mode"] == "Auto"
    assert mim.slots[2].triggers[-1]["mode"] == "Auto"
    assert np.isclose(frames[-1]["1f_freq_hz"], 14_000.0, rtol=0.005)
    assert np.isclose(frames[-1]["2f_freq_hz"], 28_000.0, rtol=0.005)


def test_shift_monitor_detects_live_frequency_change() -> None:
    t = np.linspace(0.0, 0.1, 1024, endpoint=False)
    mon = app._InputFrequencyShiftMonitor(confirm_frames=3, cooldown_cycles=0)

    f_8k = _synth_ramp_plus_sine(t, 10.0, 8_000.0, seed=1)
    f_12k = _synth_ramp_plus_sine(t, 10.0, 12_000.0, seed=2)

    assert not mon.observe(t, f_8k)
    assert not mon.observe(t, f_8k)
    assert not mon.observe(t, f_12k)
    assert not mon.observe(t, f_12k)
    assert mon.observe(t, f_12k) is True


@pytest.mark.parametrize("ramp_hz", [10.0, 20.0, 50.0, 100.0])
def test_estimate_ramp_frequency_exact_flyback_method(ramp_hz: float) -> None:
    t = np.linspace(0.0, 0.4, 1024, endpoint=False)
    y = _synth_ramp_plus_sine(t, ramp_hz, 8_000.0, seed=11)
    f_det, snr, method = app._estimate_ramp_frequency_hz(t, y)
    assert method == "flyback"
    assert f_det is not None
    assert snr >= 30.0
    assert np.isclose(f_det, ramp_hz, rtol=0.02)


def test_detect_ultra_slow_ramp_via_2s_fallback() -> None:
    inst = _SignalGenLockIn(f_ramp_hz=1.0, f_mod_hz=8_000.0)
    prof = app._detect_input_signal_profile(inst, capture_mode="single")
    assert prof["ramp_detected"] is True
    assert np.isclose(prof["f_ramp_hz"], 1.0, rtol=0.05)
    assert np.isclose(prof["capture_span_s"], 1.0, rtol=0.05)
    assert 2.0 in inst.timebases


def test_shift_monitor_detects_ramp_speedup_and_slowdown() -> None:
    t = np.linspace(0.0, 0.1, 1024, endpoint=False)
    base_10 = _synth_ramp_plus_sine(t, 10.0, 8_000.0, seed=3)

    # Speedup: 10 Hz -> 25 Hz (multiple flybacks in 100 ms frame)
    mon_fast = app._InputFrequencyShiftMonitor(confirm_frames=2, cooldown_cycles=0)
    mon_fast.reset(f_ramp_hz=10.0)
    assert not mon_fast.observe(t, base_10)
    fast_25 = _synth_ramp_plus_sine(t, 25.0, 8_000.0, seed=4)
    assert not mon_fast.observe(t, fast_25)
    assert mon_fast.observe(t, fast_25) is True

    # Slowdown: 10 Hz -> 4 Hz (expected flyback disappears from 100 ms frame)
    mon_slow = app._InputFrequencyShiftMonitor(confirm_frames=2, cooldown_cycles=0)
    mon_slow.reset(f_ramp_hz=10.0)
    # Shift phase slightly so a 10 Hz flyback sits clearly inside (0, 100 ms)
    base_10_mid = _synth_ramp_plus_sine(t + 0.03, 10.0, 8_000.0, seed=5)
    assert not mon_slow.observe(t, base_10_mid)
    slow_4 = _synth_ramp_plus_sine(t + 0.01, 4.0, 8_000.0, seed=6)
    assert not mon_slow.observe(t, slow_4)
    assert mon_slow.observe(t, slow_4) is True


def test_dual_mode_periodically_adapts_to_changed_ramp_frequency(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(app, "AUTO_DUAL_RAMP_CHECK_CYCLES", 2)

    class ChangingRampMIM:
        def __init__(self, *_a, **_kw):
            self.slots = {}
            self.released = False

        def set_instrument(self, slot, _cls):
            s = _SignalGenLockIn(f_ramp_hz=10.0, f_mod_hz=8_000.0, single_monitor=True)
            self.slots[slot] = s
            return s

        def set_connections(self, connections):
            return connections

        def set_frontend(self, **_kw):
            return {}

        def relinquish_ownership(self):
            self.released = True

    holder = {}
    monkeypatch.setattr(app, "MultiInstrument", lambda *a, **kw: holder.setdefault("mim", ChangingRampMIM(*a, **kw)))
    frames = []

    def _on_frame(data):
        frames.append(data)
        if len(frames) == 2:
            # Simulate turning the external ramp knob from 10 Hz -> 25 Hz mid-run
            holder["mim"].slots[1].f_ramp_hz = 25.0
            holder["mim"].slots[2].f_ramp_hz = 25.0

    app.run_capture(
        ip_address="127.0.0.1",
        output_root=tmp_path,
        task_id="dual_ramp_adapt",
        stop_event=threading.Event(),
        average_window=5,
        max_valid_cycles=3,
        capture_mode="dual",
        auto_detect=True,
        frame_callback=_on_frame,
    )

    assert np.isclose(frames[0]["ramp_freq_hz"], 10.0, rtol=0.03)
    assert np.isclose(frames[-1]["ramp_freq_hz"], 25.0, rtol=0.03)
    assert np.isclose(frames[-1]["span_ms"], 40.0, rtol=0.03)
    assert np.isclose(holder["mim"].slots[1].span_s, 0.04, rtol=0.03)
    assert np.isclose(holder["mim"].slots[2].span_s, 0.04, rtol=0.03)


def test_dual_periodic_check_restores_timebase_when_ramp_unchanged(
    monkeypatch, tmp_path: Path
) -> None:
    """Regression test for Dec 29 live bug where unchanged re-check left Slot1 stuck at 5.11 ms."""
    monkeypatch.setattr(app, "AUTO_DUAL_RAMP_CHECK_CYCLES", 2)

    class SteadyMIM:
        def __init__(self, *_a, **_kw):
            self.slots = {}
            self.released = False

        def set_instrument(self, slot, _cls):
            s = _SignalGenLockIn(f_ramp_hz=10.0, f_mod_hz=8_000.0, single_monitor=True)
            self.slots[slot] = s
            return s

        def set_connections(self, connections):
            return connections

        def set_frontend(self, **_kw):
            return {}

        def relinquish_ownership(self):
            self.released = True

    holder = {}
    monkeypatch.setattr(app, "MultiInstrument", lambda *a, **kw: holder.setdefault("mim", SteadyMIM(*a, **kw)))
    frames = []

    app.run_capture(
        ip_address="127.0.0.1",
        output_root=tmp_path,
        task_id="dual_unchanged_span",
        stop_event=threading.Event(),
        average_window=5,
        max_valid_cycles=3,
        capture_mode="dual",
        auto_detect=True,
        frame_callback=frames.append,
    )

    assert np.isclose(holder["mim"].slots[1].span_s, 0.10, rtol=0.03)
    assert np.isclose(holder["mim"].slots[2].span_s, 0.10, rtol=0.03)
    assert np.isclose(frames[-1]["span_ms"], 100.0, rtol=0.03)


def test_calibrate_dual_output_triggers_locks_near_real_1f_and_2f_peaks() -> None:
    t = np.linspace(0.0, 0.0625, app.SAMPLE_COUNT, endpoint=False)
    # Match real Dec 29 Moku:Go dual-mode MainOutput swings: 1f 36..66 mV, 2f 0.23..15.8 mV
    y_1f = 0.036 + 0.030 * np.exp(-((t - 0.035) / 0.004) ** 2)
    y_2f = 0.00023 + 0.01557 * np.exp(-((t - 0.035) / 0.003) ** 2)

    class _Slot:
        def __init__(self, y):
            self.y = y
            self.triggers = []

        def get_data(self, **_kw):
            return {"time": t, "ch1": self.y}

        def set_trigger(self, **kw):
            self.triggers.append(kw)
            return kw

    s1, s2 = _Slot(y_1f), _Slot(y_2f)
    lvls = app._calibrate_dual_output_triggers(s1, s2)
    assert 0.055 < lvls["1f"] < 0.066
    assert 0.011 < lvls["2f"] < 0.0158
    assert s1.triggers[-1]["mode"] == "Auto"
    assert s1.triggers[-1]["edge"] == "Rising"
    assert s2.triggers[-1]["mode"] == "Auto"
    assert s2.triggers[-1]["edge"] == "Rising"
    assert s1.triggers[-1]["hysteresis"] >= 0.0005
    assert s2.triggers[-1]["hysteresis"] >= 0.0005
