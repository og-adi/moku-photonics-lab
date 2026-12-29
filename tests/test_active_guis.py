import csv
import json
import threading
from pathlib import Path

import numpy as np

import final_gui_and_acquisition_avg as avg_gui
import unavg


class FakeLockIn:
    def __init__(self, sample_count: int = 1024, span_s: float = 0.01) -> None:
        self.sample_count = sample_count
        self.span_s = span_s
        self.data_calls = 0
        self.demodulation_frequencies = []
        self.released = False

    def set_frontend(self, **_kwargs):
        return {}

    def set_demodulation(self, **kwargs):
        self.demodulation_frequencies.append(kwargs["frequency"])
        return {}

    def set_filter(self, **_kwargs):
        return {"corner_frequency": 800.0}

    def set_polar_mode(self, **_kwargs):
        return {}

    def set_outputs(self, **_kwargs):
        return {}

    def set_gain(self, **_kwargs):
        return {}

    def set_monitor(self, _ch, _src):
        return {}

    def set_timebase(self, *_args):
        return {}

    def set_trigger(self, **_kwargs):
        return {}

    def get_data(self, **_kwargs):
        self.data_calls += 1
        return {
            "time": np.linspace(0.0, self.span_s, self.sample_count),
            "ch1": np.full(self.sample_count, 0.4),
            "ch2": np.full(self.sample_count, self.data_calls * 0.01),
        }

    def relinquish_ownership(self):
        self.released = True


def test_universal_lockin_only_root_normalization(tmp_path: Path) -> None:
    assert avg_gui.universal_lockin_only_root(tmp_path) == tmp_path / "lockin_only"
    already = tmp_path / "lockin_only"
    assert avg_gui.universal_lockin_only_root(already) == already
    assert unavg.universal_lockin_only_root(tmp_path) == tmp_path / "lockin_only"


def test_adaptive_ema_resets_on_timebase_mismatch() -> None:
    avg = avg_gui.AdaptiveEMATraceAverage(alpha=0.15, fast_alpha=0.65, jump_sigma=4.0)
    t_100ms = np.linspace(0.0, 0.1, 1024)
    t_10ms = np.linspace(0.0, 0.01, 1024)

    avg.add(t_100ms, np.full(1024, 1.0))
    assert avg.frame_count == 1
    avg.add(t_10ms, np.full(1024, 2.5))
    assert avg.frame_count == 1
    assert not avg.last_triggered
    np.testing.assert_allclose(avg.time_s, t_10ms)
    np.testing.assert_allclose(avg.mean, 2.5)


def test_adaptive_ema_triggers_fast_alpha_on_step_jump() -> None:
    t = np.linspace(0.0, 0.1, 64)
    avg = avg_gui.AdaptiveEMATraceAverage(
        alpha=0.15,
        fast_alpha=0.65,
        jump_sigma=4.0,
        min_var=avg_gui.EMA_MIN_VAR_V2,
        min_frames_for_jump=5,
    )
    baseline = np.full(64, 0.010)
    for _ in range(6):
        avg.add(t, baseline)
    assert not avg.last_triggered
    assert avg.last_alpha == 0.15

    # Inject a 20 mV step (> 4 * 0.705 mV) -> should accelerate to fast_alpha=0.65
    stepped = np.full(64, 0.030)
    avg.add(t, stepped)
    assert avg.last_triggered is True
    assert avg.last_alpha == 0.65
    assert avg.last_max_z > 4.0
    np.testing.assert_allclose(avg.mean, 0.010 + 0.65 * 0.020, atol=1e-6)


def test_adaptive_ema_validates_parameters() -> None:
    for kwargs in (
        {"alpha": 0.0},
        {"alpha": 1.2},
        {"alpha": 0.5, "fast_alpha": 0.3},
        {"jump_sigma": 0.0},
        {"min_var": 0.0},
    ):
        try:
            avg_gui.AdaptiveEMATraceAverage(**kwargs)
            raise AssertionError(f"Expected ValueError for {kwargs}")
        except ValueError:
            pass


def test_sync_from_existing_raw_window_skips_mismatched_span(tmp_path: Path) -> None:
    csv_path = tmp_path / "1f_100_frames.csv"
    t_old = np.linspace(0.0, 0.01, 16)  # mismatched with CAPTURE_SPAN_S=0.1
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(avg_gui.FRAME_FIELDS)
        for i, t in enumerate(t_old):
            w.writerow([5, "2026-12-18T00:00:00+05:30", "1f", 8000.0, 0.2, i, t, 0.5])

    average = avg_gui.AdaptiveEMATraceAverage()
    window = avg_gui.RollingUnaveragedWindow(10)
    last_id = avg_gui._sync_from_existing_raw_window(csv_path, average, window)

    assert last_id == 5
    assert average.frame_count == 0
    assert window.frame_count == 0


def test_avg_run_capture_resets_tracker_and_saves_consistent_outputs(
    monkeypatch, tmp_path: Path
) -> None:
    lockin = FakeLockIn(span_s=avg_gui.CAPTURE_SPAN_S)
    monkeypatch.setattr(avg_gui, "LockInAmp", lambda *_a, **_kw: lockin)

    avg_gui.LATEST_TIMING_TRACKER.record("1f", 99.0, cycle_id=999)
    frames_seen = []
    stop_event = threading.Event()
    avg_gui.run_capture(
        ip_address="127.0.0.1",
        output_root=tmp_path,
        task_id="test_avg_task",
        stop_event=stop_event,
        average_window=5,
        max_valid_cycles=2,
        capture_mode="single",
        frame_callback=frames_seen.append,
    )

    assert lockin.released
    assert len(frames_seen) == 2
    assert frames_seen[-1]["1f_avg_t"] is not None
    assert frames_seen[-1]["2f_avg_t"] is not None
    assert "1f_ema_triggered" in frames_seen[-1]
    assert frames_seen[-1]["1f_ema_alpha"] == avg_gui.EMA_ALPHA

    out = tmp_path / "lockin_only"
    summary = json.loads((out / "timing_summary.json").read_text(encoding="utf-8"))
    assert summary["status"] == "completed"
    assert summary["avg_1f_acq_s"] < 10.0  # stale 99.0 s entry was cleared

    ts_folders = sorted(
        p for p in out.iterdir() if p.is_dir() and p.name != "raw_unaveraged_data"
    )
    assert len(ts_folders) == 2
    for folder in ts_folders:
        assert (folder / "1f_averaged.csv").exists()
        assert (folder / "2f_averaged.csv").exists()
        assert (folder / "1f_raw.csv").exists()
        assert (folder / "2f_raw.csv").exists()
        assert (folder / "input.csv").exists()
        assert (folder / "frame_meta.json").exists()
        assert (folder / "wms_fit.json").exists()
        assert (folder / "wms_fit_plot.png").exists()
    latest = ts_folders[-1]
    meta = json.loads((latest / "frame_meta.json").read_text(encoding="utf-8"))
    assert meta["capture_mode"] == "single"
    assert meta["1f_freq_hz"] == avg_gui.SINE_FREQUENCY_HZ
    assert meta["2f_freq_hz"] == 2.0 * avg_gui.SINE_FREQUENCY_HZ
    assert meta["trigger_note"] != ""
    with (latest / "input.csv").open(newline="", encoding="utf-8") as f:
        first_row = next(csv.DictReader(f))
    assert float(first_row["lo_frequency_hz"]) == avg_gui.SINE_FREQUENCY_HZ


def test_unavg_run_capture_creates_folder_only_outputs(
    monkeypatch, tmp_path: Path
) -> None:
    lockin = FakeLockIn(span_s=unavg.CAPTURE_SPAN_S)
    monkeypatch.setattr(unavg, "LockInAmp", lambda *_a, **_kw: lockin)

    unavg.LATEST_TIMING_TRACKER.record("2f", 88.0, cycle_id=888)
    frames_seen = []
    stop_event = threading.Event()
    unavg.run_capture(
        ip_address="127.0.0.1",
        output_root=tmp_path,
        task_id="test_unavg_task",
        stop_event=stop_event,
        max_valid_cycles=2,
        frame_callback=frames_seen.append,
    )

    assert lockin.released
    assert len(frames_seen) == 2
    out = tmp_path / "lockin_only"
    assert not (out / "raw_unaveraged_data").exists()

    summary = json.loads((out / "timing_summary.json").read_text(encoding="utf-8"))
    assert summary["status"] == "completed"
    assert summary["mode"] == "unaveraged_folders_only"
    assert summary["avg_2f_acq_s"] < 10.0

    ts_folders = sorted(p for p in out.iterdir() if p.is_dir())
    assert len(ts_folders) == 2
    latest = ts_folders[-1]
    assert (latest / "1f.csv").exists()
    assert (latest / "2f.csv").exists()
    assert (latest / "input.csv").exists()
    with (latest / "input.csv").open(newline="", encoding="utf-8") as f:
        first_row = next(csv.DictReader(f))
    assert float(first_row["lo_frequency_hz"]) == unavg.SINE_FREQUENCY_HZ


def test_helpers_peak_stats_and_freq_label() -> None:
    t = np.array([0.0, 2.5, 5.0])
    y = np.array([1.0, -4.2, 3.0])
    peak, t_peak = avg_gui._compute_peak_stats_mv(t, y)
    assert peak == -4.2
    assert t_peak == 2.5
    assert avg_gui._format_freq_label(8000.0) == "8.00 kHz"
    assert avg_gui._format_freq_label(50.0) == "50.0 Hz"


def test_failed_connect_preserves_existing_raw_window_csvs(
    monkeypatch, tmp_path: Path
) -> None:
    out = tmp_path / "lockin_only"
    raw_dir = out / "raw_unaveraged_data"
    raw_dir.mkdir(parents=True, exist_ok=True)
    raw_1f = raw_dir / "1f_100_frames.csv"
    raw_2f = raw_dir / "2f_100_frames.csv"

    # Existing 10 ms frames (mismatched with CAPTURE_SPAN_S=0.1)
    t_old = np.linspace(0.0, 0.01, 16)
    for p, h, fhz in ((raw_1f, "1f", 8000.0), (raw_2f, "2f", 16000.0)):
        with p.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(avg_gui.FRAME_FIELDS)
            for i, t in enumerate(t_old):
                w.writerow([42, "2026-12-18T00:00:00+05:30", h, fhz, 0.2, i, t, 0.5])

    original_1f = raw_1f.read_text(encoding="utf-8")
    original_2f = raw_2f.read_text(encoding="utf-8")

    def _boom(*_a, **_kw):
        raise ConnectionError("Device unreachable")

    monkeypatch.setattr(avg_gui, "LockInAmp", _boom)

    try:
        avg_gui.run_capture(
            ip_address="127.0.0.1",
            output_root=tmp_path,
            task_id="fail_connect_test",
            stop_event=threading.Event(),
            average_window=5,
            capture_mode="single",
        )
        raise AssertionError("Expected ConnectionError")
    except ConnectionError:
        pass

    assert raw_1f.read_text(encoding="utf-8") == original_1f
    assert raw_2f.read_text(encoding="utf-8") == original_2f


def test_cached_payload_reads_real_cycle_id_and_skips_mismatched_raw(
    tmp_path: Path,
) -> None:
    out = tmp_path / "lockin_only"
    folder = out / "2026-12-21_17-09-13_967500"
    raw_dir = out / "raw_unaveraged_data"
    folder.mkdir(parents=True, exist_ok=True)
    raw_dir.mkdir(parents=True, exist_ok=True)

    t_10ms = np.linspace(0.0, 0.01, 16)
    with (folder / "1f_averaged.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(avg_gui.MINIMAL_AVERAGE_FIELDS)
        for i, t in enumerate(t_10ms):
            w.writerow([t, 0.25, 10 if i == 0 else "", 100 if i == 0 else "", 1934 if i == 0 else "", 0 if i == 0 else ""])

    # Put mismatched 100 ms raw frame
    t_100ms = np.linspace(0.0, 0.1, 16)
    with (raw_dir / "1f_100_frames.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(avg_gui.FRAME_FIELDS)
        for i, t in enumerate(t_100ms):
            w.writerow([1934, "2026-12-21T17:09:13+05:30", "1f", 8000.0, 0.2, i, t, 0.9])

    payload = avg_gui._load_latest_cached_payload(out)
    assert payload is not None
    assert payload["cycle"] == 1934  # NOT 967500 microseconds
    assert payload["1f_raw"] is None  # mismatched 100 ms raw dropped


def test_read_latest_raw_frame_sorts_by_sample_index(tmp_path: Path) -> None:
    p = tmp_path / "1f_100_frames.csv"
    with p.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(avg_gui.FRAME_FIELDS)
        # Write frame 1 (ignored), then frame 2 out of order
        w.writerow([1, "ts", "1f", 8000.0, 0.1, 0, 0.0, 9.9])
        w.writerow([2, "ts", "1f", 8000.0, 0.1, 2, 0.002, 2.0])
        w.writerow([2, "ts", "1f", 8000.0, 0.1, 0, 0.0, 0.0])
        w.writerow([2, "ts", "1f", 8000.0, 0.1, 1, 0.001, 1.0])

    t, v = avg_gui._read_latest_raw_frame(p)
    assert t is not None and v is not None
    np.testing.assert_allclose(t, [0.0, 0.001, 0.002])
    np.testing.assert_allclose(v, [0.0, 1.0, 2.0])


def test_ping_pong_lo_switching_and_latest_harmonic_tracking(
    monkeypatch, tmp_path: Path
) -> None:
    lockin = FakeLockIn(span_s=avg_gui.CAPTURE_SPAN_S)
    monkeypatch.setattr(avg_gui, "LockInAmp", lambda *_a, **_kw: lockin)

    avg_gui.run_capture(
        ip_address="127.0.0.1",
        output_root=tmp_path,
        task_id="ping_pong_test",
        stop_event=threading.Event(),
        average_window=5,
        max_valid_cycles=3,
        capture_mode="single",
    )

    # Initial LO is 8 kHz (1f): cycle 1 (1f->2f) switches to 16k;
    # cycle 2 (2f->1f) stays at 16k then switches to 8k;
    # cycle 3 (1f->2f) stays at 8k then switches to 16k.
    assert lockin.demodulation_frequencies == [8000.0, 16000.0, 8000.0, 16000.0]

    snap = avg_gui.LATEST_TIMING_TRACKER.snapshot()
    assert snap["latest_harmonic"] in ("1f", "2f")
    assert snap["avg_input_s"] is not None


def test_invalid_frame_not_recorded_in_timing_tracker(
    monkeypatch, tmp_path: Path
) -> None:
    class BadFrameLockIn(FakeLockIn):
        def get_data(self, **_kwargs):
            self.data_calls += 1
            if self.data_calls <= 2:
                return super().get_data(**_kwargs)
            return {"time": np.array([0.0]), "ch1": np.array([0.0]), "ch2": np.array([0.0])}

    lockin = BadFrameLockIn(span_s=avg_gui.CAPTURE_SPAN_S)
    monkeypatch.setattr(avg_gui, "LockInAmp", lambda *_a, **_kw: lockin)

    try:
        avg_gui.run_capture(
            ip_address="127.0.0.1",
            output_root=tmp_path,
            task_id="bad_frame_test",
            stop_event=threading.Event(),
            average_window=5,
            max_valid_cycles=1,
            capture_mode="single",
        )
        raise AssertionError("Expected RuntimeError")
    except RuntimeError:
        pass

    snap = avg_gui.LATEST_TIMING_TRACKER.snapshot()
    assert snap["avg_1f_s"] is None
    assert snap["avg_2f_s"] is None
    assert snap["avg_input_s"] is None


def test_display_root_label_hides_absolute_prefix() -> None:
    p = Path(avg_gui.__file__).resolve().parent / "work results" / "lockin_only"
    assert avg_gui._display_root_label(p) == "work results/lockin_only"
    assert avg_gui._display_root_label(Path("/some/external/custom_out")) == "custom_out"


def test_unavg_ping_pong_lo_switching(monkeypatch, tmp_path: Path) -> None:
    lockin = FakeLockIn(span_s=unavg.CAPTURE_SPAN_S)
    monkeypatch.setattr(unavg, "LockInAmp", lambda *_a, **_kw: lockin)

    unavg.run_capture(
        ip_address="127.0.0.1",
        output_root=tmp_path,
        task_id="unavg_ping_pong",
        stop_event=threading.Event(),
        max_valid_cycles=3,
    )
    assert lockin.demodulation_frequencies == [8000.0, 16000.0, 8000.0, 16000.0]
    snap = unavg.LATEST_TIMING_TRACKER.snapshot()
    assert snap["latest_harmonic"] in ("1f", "2f")


def test_dual_mim_parallel_capture(monkeypatch, tmp_path: Path) -> None:
    class SingleMonitorLockIn(FakeLockIn):
        """Simulates Moku:Go 2-slot MIM where each slot exposes only 1 monitor channel."""

        def __init__(self, span_s: float) -> None:
            super().__init__(span_s=span_s)
            self.frontend_called = False
            self.triggers = []
            self.monitor_history = []

        def set_frontend(self, **_kwargs):
            self.frontend_called = True
            return {}

        def set_monitor(self, ch, src):
            if ch != 1:
                raise RuntimeError("Invalid channel. Number of available channels: 1")
            self.monitor_history.append((ch, src))
            return {"source": src}

        def set_trigger(self, **kwargs):
            self.triggers.append(kwargs)
            return {}

        def get_data(self, **_kwargs):
            self.data_calls += 1
            # Return ONLY time + ch1 (no ch2) like a 1-monitor MIM slot
            val = 0.4 if (self.monitor_history and self.monitor_history[-1][1] == "Input1") else (self.data_calls * 0.01)
            return {
                "time": np.linspace(0.0, self.span_s, self.sample_count),
                "ch1": np.full(self.sample_count, val),
            }

    class FakeMIM:
        def __init__(self, _ip, num_slots=None, force_connect=False, no_check_version=False, **_kwargs):
            self.num_slots = num_slots
            self.force_connect = force_connect
            self.no_check_version = no_check_version
            self.slots = {}
            self.connections = None
            self.frontend_kwargs = None
            self.released = False

        def set_instrument(self, slot, _cls):
            inst = SingleMonitorLockIn(span_s=avg_gui.CAPTURE_SPAN_S)
            self.slots[slot] = inst
            return inst

        def set_connections(self, connections):
            self.connections = connections
            return connections

        def set_frontend(self, **kwargs):
            self.frontend_kwargs = kwargs
            return kwargs

        def relinquish_ownership(self):
            self.released = True

    mim_holder = {}

    def _make_mim(*args, **kwargs):
        mim = FakeMIM(*args, **kwargs)
        mim_holder["mim"] = mim
        return mim

    monkeypatch.setattr(avg_gui, "MultiInstrument", _make_mim)

    frames_seen = []
    avg_gui.run_capture(
        ip_address="127.0.0.1",
        output_root=tmp_path,
        task_id="dual_mim_test",
        stop_event=threading.Event(),
        average_window=5,
        max_valid_cycles=3,
        capture_mode="dual",
        auto_detect=False,
        frame_callback=frames_seen.append,
    )

    mim = mim_holder["mim"]
    assert mim.num_slots == 2
    assert mim.released
    assert mim.frontend_kwargs["channel"] == 1
    assert mim.connections == [
        {"source": "Input1", "destination": "Slot1InA"},
        {"source": "Input1", "destination": "Slot2InA"},
    ]

    s1, s2 = mim.slots[1], mim.slots[2]
    assert not s1.frontend_called and not s2.frontend_called
    # Zero LO switches during the loop: each slot stays locked permanently!
    assert s1.demodulation_frequencies == [8000.0]
    assert s2.demodulation_frequencies == [16000.0]
    # Dual MIM slots expose only 1 monitor channel (ProbeA -> MainOutput).
    # Trigger MUST remain Auto so an Input1 threshold never causes a 60 s timeout.
    assert s1.triggers[-1]["mode"] == "Auto"
    assert s2.triggers[-1]["mode"] == "Auto"
    assert s1.triggers[-1]["level"] == 0.0
    assert s2.triggers[-1]["level"] == 0.0

    assert s1.monitor_history == [(1, "Input1"), (1, "MainOutput")]
    assert s2.monitor_history == [(1, "MainOutput")]
    assert len(frames_seen) == 3
    assert frames_seen[-1]["capture_mode"] == "dual"
    np.testing.assert_allclose(frames_seen[-1]["input_v"], 0.4)

    out = tmp_path / "lockin_only"
    summary = json.loads((out / "timing_summary.json").read_text(encoding="utf-8"))
    assert summary["status"] == "completed"
    assert "mode=dual" in summary["details"]

    timing_text = (out / "task_timing.csv").read_text(encoding="utf-8")
    assert "configure_dual_auto_trigger" in timing_text
    assert "cycle_parallel_acquisition" in timing_text
    assert "change_local_oscillator" not in timing_text
    assert "discard_lo_settling_frame" not in timing_text


def test_single_mode_applies_near_peak_normal_trigger(
    monkeypatch, tmp_path: Path
) -> None:
    class TriggerRecordingLockIn(FakeLockIn):
        def __init__(self, span_s: float) -> None:
            super().__init__(span_s=span_s)
            self.triggers = []

        def set_trigger(self, **kwargs):
            self.triggers.append(kwargs)
            return {}

        def get_data(self, **_kwargs):
            self.data_calls += 1
            t = np.linspace(0.0, self.span_s, self.sample_count)
            # Ramp rising from -1.0 V to +1.05 V with sharp flyback
            ramp = -1.0 + 2.05 * ((t / self.span_s * 2.0) % 1.0)
            return {"time": t, "ch1": ramp, "ch2": np.sin(2.0 * np.pi * t / self.span_s) * 0.05}

    lockin = TriggerRecordingLockIn(span_s=avg_gui.CAPTURE_SPAN_S)
    monkeypatch.setattr(avg_gui, "LockInAmp", lambda *_a, **_kw: lockin)

    avg_gui.run_capture(
        ip_address="127.0.0.1",
        output_root=tmp_path,
        task_id="single_trigger_test",
        stop_event=threading.Event(),
        average_window=5,
        max_valid_cycles=2,
        capture_mode="single",
    )

    last_trig = lockin.triggers[-1]
    assert last_trig["mode"] == "Normal"
    assert last_trig["source"] == "ProbeA"
    assert last_trig["edge"] == "Rising"
    assert 1.0 < last_trig["level"] <= 1.05


def test_trough_roll_and_fft_xcorr_alignment() -> None:
    n = 1024
    t = np.linspace(0.0, avg_gui.CAPTURE_SPAN_S, n)
    # 20 Hz ramp (2 periods over 100 ms), shifted by 200 samples
    base_ramp = np.linspace(0.0, 1.0, n // 2)
    full_ramp = np.concatenate([base_ramp, base_ramp])
    shifted_ramp = np.roll(full_ramp, 200)
    trough = avg_gui._find_ramp_trough_index(shifted_ramp)
    assert abs(trough - 200) <= 2

    sig_1f = np.exp(-((np.arange(n) - 300) / 40.0) ** 2)
    sig_2f = np.exp(-((np.arange(n) - 700) / 25.0) ** 2)
    t_rot, in_rot, f1_rot, f2_rot, used = avg_gui._roll_frame_to_ramp_start(
        t, shifted_ramp, sig_1f, sig_2f, trough_idx=trough
    )
    assert used == trough
    assert t_rot[0] == 0.0
    assert in_rot[0] < 0.05

    # Verify FFT circular cross-correlation aligns a shifted pulse back to its reference
    shifted_f1 = np.roll(f1_rot, 173)
    aligned_f1, lag = avg_gui._align_trace_to_reference(f1_rot, shifted_f1, max_lag=None, min_score=0.8)
    assert lag == -173
    np.testing.assert_allclose(aligned_f1, f1_rot, atol=1e-12)

    # Also test dual-mode-style pair lock keeps f1 and f2 locked with input reference
    _, _, _, lag_pair = avg_gui._lock_frame_pair_to_reference(
        in_rot, np.roll(in_rot, 30), np.roll(f1_rot, 30), np.roll(f2_rot, 30), trough_idx=0, max_lag=128
    )
    assert lag_pair == -30


def test_warm_session_holder_reuses_connection_and_releases(
    monkeypatch, tmp_path: Path
) -> None:
    created = []

    class CountingLockIn(FakeLockIn):
        def __init__(self, span_s: float) -> None:
            super().__init__(span_s=span_s)
            self.frontend_calls = 0

        def set_frontend(self, **_kwargs):
            self.frontend_calls += 1
            return {}

    def _make_lockin(*_a, **_kw):
        inst = CountingLockIn(span_s=avg_gui.CAPTURE_SPAN_S)
        created.append(inst)
        return inst

    monkeypatch.setattr(avg_gui, "LockInAmp", _make_lockin)
    holder = avg_gui.MokuSessionHolder()
    states = []

    # Run 1: cold connect + configure
    avg_gui.run_capture(
        ip_address="127.0.0.1",
        output_root=tmp_path,
        task_id="warm_run_1",
        stop_event=threading.Event(),
        average_window=5,
        max_valid_cycles=1,
        capture_mode="single",
        session_holder=holder,
        state_callback=lambda k, _t: states.append(k),
    )
    assert len(created) == 1
    assert created[0].frontend_calls == 1
    assert not created[0].released
    assert holder.matches("127.0.0.1", "single")
    assert states[-1] == "connected"

    # Run 2: warm restart reuses same LockInAmp without reconnecting or reconfiguring
    avg_gui.run_capture(
        ip_address="127.0.0.1",
        output_root=tmp_path,
        task_id="warm_run_2",
        stop_event=threading.Event(),
        average_window=5,
        max_valid_cycles=1,
        capture_mode="single",
        session_holder=holder,
        state_callback=lambda k, _t: states.append(k),
    )
    assert len(created) == 1
    assert created[0].frontend_calls == 1
    assert not created[0].released

    timing_text = (tmp_path / "lockin_only" / "task_timing.csv").read_text(encoding="utf-8")
    assert "reuse_warm_session" in timing_text

    # Explicit release disconnects cleanly
    assert holder.release() is None
    assert created[0].released
    assert not holder.matches("127.0.0.1", "single")
