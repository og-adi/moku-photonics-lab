import csv
import threading
from pathlib import Path

import numpy as np

from legacy import lockin_only_capture as capture


class FakeLockIn:
    def __init__(self) -> None:
        self.data_calls = 0
        self.demodulation_frequencies = []
        self.trigger_levels = []
        self.monitors = []
        self.released = False

    def set_frontend(self, **kwargs) -> None:
        self.frontend = kwargs

    def set_demodulation(self, **kwargs) -> None:
        self.demodulation_frequencies.append(kwargs["frequency"])

    def set_filter(self, **_kwargs):
        return {"corner_frequency": capture.LOCKIN_FILTER_HZ}

    def set_polar_mode(self, **kwargs) -> None:
        self.polar = kwargs

    def set_outputs(self, **kwargs) -> None:
        self.outputs = kwargs

    def set_gain(self, **kwargs) -> None:
        self.gain = kwargs

    def set_monitor(self, channel: int, source: str) -> None:
        self.monitors.append((channel, source))

    def set_timebase(self, *_args) -> None:
        pass

    def set_trigger(self, **kwargs) -> None:
        self.trigger_levels.append(kwargs)

    def get_data(self, **_kwargs):
        self.data_calls += 1
        return {
            "time": np.linspace(-0.05, 0.05, capture.SAMPLE_COUNT),
            "ch1": np.full(capture.SAMPLE_COUNT, 0.25),
            "ch2": np.full(capture.SAMPLE_COUNT, self.data_calls / 100.0),
        }

    def relinquish_ownership(self) -> None:
        self.released = True


def test_standalone_capture_saves_minimal_input_and_harmonic_csvs(
    monkeypatch,
    tmp_path: Path,
) -> None:
    lockin = FakeLockIn()
    monkeypatch.setattr(capture, "LockInAmp", lambda *_args, **_kwargs: lockin)
    stop_event = threading.Event()
    output_root = tmp_path / "capture"

    capture.run_capture(
        "127.0.0.1",
        output_root,
        "unit-test-task",
        stop_event,
        average_window=2,
        max_valid_frames=2,
    )

    assert lockin.monitors == [(1, "Input1"), (2, "MainOutput")]
    assert lockin.demodulation_frequencies == [
        capture.SINE_FREQUENCY_HZ,
        2 * capture.SINE_FREQUENCY_HZ,
        capture.SINE_FREQUENCY_HZ,
        2 * capture.SINE_FREQUENCY_HZ,
    ]
    assert len(lockin.trigger_levels) == 2
    assert lockin.trigger_levels[1]["level"] == 0.25
    assert lockin.released

    run_directory = output_root / "unit-test-task"
    for series in ("input", "1f", "2f"):
        raw_path = run_directory / f"{series}_frames.csv"
        average_path = run_directory / f"{series}_average.csv"
        assert raw_path.exists()
        assert average_path.exists()
        with raw_path.open(newline="", encoding="utf-8") as file:
            raw_reader = csv.DictReader(file)
            raw_rows = list(raw_reader)
            assert raw_reader.fieldnames == capture.MINIMAL_RAW_FIELDS
        with average_path.open(newline="", encoding="utf-8") as file:
            average_reader = csv.DictReader(file)
            average_rows = list(average_reader)
            assert average_reader.fieldnames == capture.MINIMAL_AVERAGE_FIELDS
        assert len(raw_rows) == capture.SAMPLE_COUNT * 2
        assert len(average_rows) == capture.SAMPLE_COUNT
        assert average_rows[0]["frames_averaged"] == "2"
        assert average_rows[0]["average_window_frames"] == "2"
        assert all(not row["frames_averaged"] for row in average_rows[1:])
    assert not (output_root / "task_timing.csv").exists()
    assert not (output_root / "raw_unaveraged_data").exists()
