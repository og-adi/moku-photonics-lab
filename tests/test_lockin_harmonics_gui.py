import csv
import queue
import threading
from pathlib import Path

import numpy as np

from legacy import lockin_harmonics_gui as gui


def _frame(value: float) -> gui.HarmonicFrame:
    return gui.HarmonicFrame(
        time_s=np.array([-1.0, 0.0, 1.0]),
        r_v=np.full(3, value),
        acquisition_seconds=0.01,
    )


def test_running_average_keeps_only_configured_maximum() -> None:
    average = gui.RunningAverage()
    frame_limit = gui.MAX_AVERAGE_FRAMES

    for frame_id in range(1, frame_limit + 11):
        average.add(_frame(float(frame_id)), frame_id)

    assert average.frame_count == frame_limit
    np.testing.assert_allclose(
        average.mean_r_v,
        (frame_limit + 21) / 2,
    )
    average.set_window_size(10)
    assert average.frame_count == 10
    np.testing.assert_allclose(average.mean_r_v, frame_limit + 5.5)
    average.set_window_size(1)
    np.testing.assert_allclose(average.mean_r_v, frame_limit + 10.0)


def test_initial_slider_callback_is_safe_before_plots_exist() -> None:
    class Value:
        def __init__(self) -> None:
            self.value = None

        def set(self, value) -> None:
            self.value = value

    app = gui.LockInHarmonicsApp.__new__(gui.LockInHarmonicsApp)
    app.average_window_size = Value()
    app.average_window_label = Value()
    app.averages = {"1st harmonic": gui.RunningAverage()}
    app.average_plots = {}

    app._on_average_window_changed("12")

    assert app.averages["1st harmonic"].window_size == 12
    assert app.average_window_size.value == 12
    assert "12" in app.average_window_label.value


def test_saved_average_rebuilds_from_retained_frame_log(tmp_path: Path) -> None:
    average_path = tmp_path / "average.csv"
    frames_path = tmp_path / "frames.csv"
    average = gui.RunningAverage()

    frame_limit = gui.MAX_AVERAGE_FRAMES
    for frame_id in range(1, frame_limit + 11):
        frame = _frame(float(frame_id))
        average.add(frame, frame_id)
        gui.append_daily_frame(frames_path, frame, frame_id)
    average.set_window_size(10)
    gui._save_daily_average(average_path, average)

    restored = gui.load_daily_average(average_path)
    history = gui.load_daily_frame_history(frames_path, restored)

    assert restored.window_size == 10
    assert restored.frame_count == 10
    assert restored.last_frame_id == frame_limit + 10
    assert history.frame_count == frame_limit
    np.testing.assert_allclose(restored.mean_r_v, frame_limit + 5.5)
    assert history.latest_frame is not None
    assert history.latest_frame.frame_id == frame_limit + 10

    with frames_path.open(newline="", encoding="utf-8") as csv_file:
        stored_rows = list(csv.DictReader(csv_file))
    assert len(stored_rows) == frame_limit * 3
    assert {int(row["frame_id"]) for row in stored_rows} == set(
        range(11, frame_limit + 11)
    )


def test_legacy_average_seed_rolls_out_after_retained_window(tmp_path: Path) -> None:
    average_path = tmp_path / "average.csv"
    frames_path = tmp_path / "frames.csv"
    with average_path.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.writer(csv_file)
        writer.writerow(gui.LEGACY_AVERAGE_CSV_FIELDS)
        for index, sample_time in enumerate([-1.0, 0.0, 1.0]):
            writer.writerow(
                [sample_time, 100.0, 50 if index == 0 else ""]
            )

    average = gui.load_daily_average(average_path)
    frame_limit = gui.MAX_AVERAGE_FRAMES
    for frame_id in range(51, 51 + frame_limit + 50):
        frame = _frame(float(frame_id - 50))
        average.add(frame, frame_id)
        gui.append_daily_frame(frames_path, frame, frame_id)
    gui._save_daily_average(average_path, average)

    restored = gui.load_daily_average(average_path)
    gui.load_daily_frame_history(frames_path, restored)

    assert restored.seed_frame_id is None
    assert restored.frame_count == frame_limit
    assert restored.last_frame_id == 50 + frame_limit + 50
    np.testing.assert_allclose(restored.mean_r_v, (51 + frame_limit + 50) / 2)


def test_transitional_average_migration_does_not_double_count(tmp_path: Path) -> None:
    average_path = tmp_path / "average.csv"
    frames_path = tmp_path / "frames.csv"
    with average_path.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.writer(csv_file)
        writer.writerow(gui.TRANSITIONAL_CSV_FIELDS)
        for index, sample_time in enumerate([-1.0, 0.0, 1.0]):
            writer.writerow(
                [
                    "average_seed",
                    "",
                    "",
                    "",
                    index,
                    sample_time,
                    100.0,
                    50 if index == 0 else "",
                ]
            )
        for frame_id, value in ((51, 1.0), (52, 2.0)):
            for index, sample_time in enumerate([-1.0, 0.0, 1.0]):
                writer.writerow(
                    [
                        "frame",
                        frame_id,
                        f"2026-01-01T00:00:0{frame_id - 50}+00:00",
                        0.01,
                        index,
                        sample_time,
                        value,
                        "",
                    ]
                )

    average = gui.load_daily_average(average_path)
    assert gui._migrate_transitional_average_file(
        average_path,
        frames_path,
        average,
    )
    restored = gui.load_daily_average(average_path)
    history = gui.load_daily_frame_history(frames_path, restored)

    assert history.frame_count == 2
    assert restored.last_frame_id == 52
    assert restored.frame_count == min(gui.MAX_AVERAGE_FRAMES, 52)
    frame_count = min(gui.MAX_AVERAGE_FRAMES, 52)
    retained_seed_count = min(50, frame_count - 2)
    expected_mean = (retained_seed_count * 100.0 + 1.0 + 2.0) / frame_count
    np.testing.assert_allclose(restored.mean_r_v, expected_mean)


def test_external_input_is_monitored_and_emitted_once_per_harmonic_cycle(
    monkeypatch,
) -> None:
    class FakeLockIn:
        def __init__(self) -> None:
            self.trigger_settings = []
            self.demodulation_frequencies = []
            self.monitors = []
            self.data_calls = 0
            self.released = False

        def set_frontend(self, **_kwargs) -> None:
            pass

        def set_demodulation(self, **kwargs) -> None:
            self.demodulation_frequencies.append(kwargs["frequency"])

        def set_filter(self, **_kwargs):
            return {"corner_frequency": 800.0}

        def set_polar_mode(self, **_kwargs) -> None:
            pass

        def set_outputs(self, **_kwargs) -> None:
            pass

        def set_gain(self, **_kwargs) -> None:
            pass

        def set_monitor(self, channel: int, source: str) -> None:
            self.monitors.append((channel, source))

        def set_timebase(self, *_args) -> None:
            pass

        def set_trigger(self, **kwargs) -> None:
            self.trigger_settings.append(kwargs)

        def get_data(self, **_kwargs):
            self.data_calls += 1
            input_v = np.linspace(-0.5, 0.5, 16)
            output_v = np.full(16, self.data_calls / 100.0)
            return {
                "time": np.linspace(-0.05, 0.05, 16),
                "ch1": input_v,
                "ch2": output_v,
            }

        def relinquish_ownership(self) -> None:
            self.released = True

    lockin = FakeLockIn()
    monkeypatch.setattr(gui, "LockInAmp", lambda *_args, **_kwargs: lockin)
    stop_event = threading.Event()
    captured_events = []

    class StopAfterCycle:
        def put(self, event) -> None:
            captured_events.append(event)
            if isinstance(event, gui.FrameAcquired) and event.label == "2nd harmonic":
                stop_event.set()

    gui._run_acquisition("127.0.0.1", stop_event, StopAfterCycle())

    assert lockin.monitors == [(1, "Input1"), (2, "MainOutput")]
    assert lockin.demodulation_frequencies == [
        gui.SINE_FREQUENCY_HZ,
        2 * gui.SINE_FREQUENCY_HZ,
    ]
    assert [event.label for event in captured_events if isinstance(event, gui.FrameAcquired)] == [
        "Input1",
        "1st harmonic",
        "2nd harmonic",
    ]
    input_event = next(
        event
        for event in captured_events
        if isinstance(event, gui.FrameAcquired) and event.label == "Input1"
    )
    np.testing.assert_allclose(input_event.frame.r_v, np.linspace(-0.5, 0.5, 16))
    calibration = next(
        event for event in captured_events if isinstance(event, gui.TriggerCalibrated)
    )
    assert calibration.label == "Input1"
    assert calibration.peak_v == 0.5
    assert lockin.trigger_settings[-1]["level"] == 0.5
    assert lockin.released


def test_gui_saves_minimal_raw_and_average_csv_for_signals(
    tmp_path: Path,
) -> None:
    class Variable:
        def __init__(self) -> None:
            self.value = ""

        def set(self, value) -> None:
            self.value = value

    class Plot:
        def update_average(self, _average) -> None:
            pass

        def update_live_frame(self, _frame, _frame_id) -> None:
            pass

    class Button:
        def configure(self, **_kwargs) -> None:
            pass

    class Root:
        def after(self, _delay, _callback) -> None:
            pass

    app = gui.LockInHarmonicsApp.__new__(gui.LockInHarmonicsApp)
    app.events = queue.Queue()
    app.events.put(gui.FrameAcquired("Input1", _frame(-0.5)))
    app.events.put(gui.FrameAcquired("1st harmonic", _frame(2.0)))
    app.worker = None
    app.closing = False
    app.root = Root()
    app.status = Variable()
    app.save_error = None
    app.averages = {signal: gui.RunningAverage() for signal in gui.SIGNALS}
    app.average_plots = {signal: Plot() for signal in gui.SIGNALS}
    app.live_plots = {signal: Plot() for signal in gui.SIGNALS}
    app.output_files = {
        signal: {
            "average": tmp_path / f"{signal}_average.csv",
            "frames": tmp_path / f"{signal}_frames.csv",
        }
        for signal in gui.SIGNALS
    }
    app.start_button = Button()
    app.stop_button = Button()

    app._poll_events()
    for signal in ("Input1", "1st harmonic"):
        average_path = app.output_files[signal]["average"]
        frames_path = app.output_files[signal]["frames"]
        with average_path.open(newline="", encoding="utf-8") as csv_file:
            average_rows = list(csv.DictReader(csv_file))
        with frames_path.open(newline="", encoding="utf-8") as csv_file:
            frame_rows = list(csv.DictReader(csv_file))
        assert list(average_rows[0]) == gui.MINIMAL_AVERAGE_CSV_FIELDS
        assert list(frame_rows[0]) == gui.MINIMAL_FRAME_CSV_FIELDS
        assert len(average_rows) == len(frame_rows) == 3
    assert not list(tmp_path.glob("*timing*.csv"))
