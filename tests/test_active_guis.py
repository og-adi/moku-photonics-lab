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


def test_rolling_trace_average_resets_on_timebase_mismatch() -> None:
    avg = avg_gui.RollingTraceAverage(window_size=10)
    t_100ms = np.linspace(0.0, 0.1, 1024)
    t_10ms = np.linspace(0.0, 0.01, 1024)

    avg.add(t_100ms, np.full(1024, 1.0))
    assert avg.frame_count == 1
    avg.add(t_10ms, np.full(1024, 2.5))
    assert avg.frame_count == 1
    np.testing.assert_allclose(avg.time_s, t_10ms)
    np.testing.assert_allclose(avg.mean, 2.5)


def test_sync_from_existing_raw_window_skips_mismatched_span(tmp_path: Path) -> None:
    csv_path = tmp_path / "1f_100_frames.csv"
    t_old = np.linspace(0.0, 0.1, 16)
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(avg_gui.FRAME_FIELDS)
        for i, t in enumerate(t_old):
            w.writerow([5, "2026-12-18T00:00:00+05:30", "1f", 8000.0, 0.2, i, t, 0.5])

    average = avg_gui.RollingTraceAverage(10)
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
        frame_callback=frames_seen.append,
    )

    assert lockin.released
    assert len(frames_seen) == 2
    assert frames_seen[-1]["1f_avg_t"] is not None
    assert frames_seen[-1]["2f_avg_t"] is not None

    out = tmp_path / "lockin_only"
    summary = json.loads((out / "timing_summary.json").read_text(encoding="utf-8"))
    assert summary["status"] == "completed"
    assert summary["avg_1f_acq_s"] < 10.0  # stale 99.0 s entry was cleared

    ts_folders = sorted(
        p for p in out.iterdir() if p.is_dir() and p.name != "raw_unaveraged_data"
    )
    assert len(ts_folders) == 2
    latest = ts_folders[-1]
    assert (latest / "1f_averaged.csv").exists()
    assert (latest / "2f_averaged.csv").exists()
    assert (latest / "input.csv").exists()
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
