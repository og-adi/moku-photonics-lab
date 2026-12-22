"""Capture Lock-In input and 1f/2f Polar R frames without using an AWG."""

import argparse
import csv
import os
import shutil
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Callable, Deque, Dict, Optional, Sequence, Tuple, TypeVar

import numpy as np
from moku.instruments import LockInAmp


SINE_FREQUENCY_HZ = 8_000.0
LOCKIN_FILTER_HZ = 800.0
LOCKIN_FILTER_SLOPE = "18dB"
LOCKIN_PHASE_DEG = 0.0
POLAR_RANGE = "10Vpp"
LOCKIN_MAIN_GAIN_DB = 3.0
INPUT_ATTENUATION = "14dB"
INPUT_COUPLING = "DC"
INPUT_IMPEDANCE = "1MOhm"
CAPTURE_SPAN_S = 0.1
SAMPLE_COUNT = 1024
MAX_AVERAGE_FRAMES = 100
MAX_WINDOW_FRAMES = 100
MAX_SAVED_TIMESTAMP_FOLDERS = 100
DEFAULT_WINDOW_WRITE_EVERY = 10
HARMONICS = (
    ("1f", SINE_FREQUENCY_HZ),
    ("2f", 2.0 * SINE_FREQUENCY_HZ),
)
FRAME_FIELDS = [
    "frame_id",
    "captured_at",
    "harmonic",
    "lo_frequency_hz",
    "acquisition_seconds",
    "sample_index",
    "time_s",
    "voltage_v",
]
AVERAGE_FIELDS = [
    "frame_id",
    "captured_at",
    "harmonic",
    "lo_frequency_hz",
    "time_s",
    "average_voltage_v",
    "frames_averaged",
    "average_window_frames",
]
MINIMAL_RAW_FIELDS = [
    "frame_id",
    "captured_at",
    "sample_index",
    "time_s",
    "voltage_v",
]
MINIMAL_AVERAGE_FIELDS = [
    "time_s",
    "average_voltage_v",
    "frames_averaged",
    "average_window_frames",
    "last_frame_id",
    "baseline_frame_id",
]
TIMING_FIELDS = [
    "task_id",
    "task_started_at",
    "event_time",
    "elapsed_seconds",
    "stage",
    "duration_seconds",
    "harmonic",
    "frame_id",
    "status",
    "details",
]
T = TypeVar("T")


class TimingLog:
    def __init__(self, path: Path, task_id: str) -> None:
        self.path = path
        self.task_id = task_id
        self.started_at = datetime.now().astimezone()
        self._started = time.perf_counter()
        write_header = not path.exists() or path.stat().st_size == 0
        self._file = path.open("a", newline="", encoding="utf-8")
        self._writer = csv.writer(self._file)
        if write_header:
            self._writer.writerow(TIMING_FIELDS)
        self._file.flush()
        self.record("timing_log_ready", 0.0, details=str(path))

    def record(
        self,
        stage: str,
        duration_seconds: float,
        harmonic: str = "",
        frame_id: int = 0,
        status: str = "ok",
        details: str = "",
    ) -> None:
        if self._file.closed:
            raise RuntimeError("Cannot write to a closed timing log.")
        self._writer.writerow(
            [
                self.task_id,
                self.started_at.isoformat(timespec="microseconds"),
                datetime.now().astimezone().isoformat(timespec="microseconds"),
                f"{time.perf_counter() - self._started:.9f}",
                stage,
                f"{duration_seconds:.9f}",
                harmonic,
                frame_id,
                status,
                details,
            ]
        )
        self._file.flush()

    def finish(self, status: str, details: str = "") -> None:
        self.record(
            "task_total",
            time.perf_counter() - self._started,
            status=status,
            details=details,
        )
        self._file.flush()
        os.fsync(self._file.fileno())
        self._file.close()


class RollingTraceAverage:
    def __init__(self, window_size: int) -> None:
        if not 1 <= window_size <= MAX_AVERAGE_FRAMES:
            raise ValueError(
                f"Average window must be between 1 and {MAX_AVERAGE_FRAMES}."
            )
        self.window_size = window_size
        self.time_s: Optional[np.ndarray] = None
        self.frames: Deque[np.ndarray] = deque(maxlen=window_size)

    @property
    def mean(self) -> Optional[np.ndarray]:
        if not self.frames:
            return None
        return np.mean(np.stack(tuple(self.frames)), axis=0)

    @property
    def frame_count(self) -> int:
        return len(self.frames)

    def add(self, time_s: np.ndarray, values: np.ndarray) -> None:
        if self.time_s is None:
            self.time_s = time_s.copy()
            aligned_values = values
        else:
            aligned_values = np.interp(self.time_s, time_s, values)
        self.frames.append(aligned_values.copy())


class RollingUnaveragedWindow:
    """Stores up to MAX_WINDOW_FRAMES (100) unaveraged frames from the current frame."""

    def __init__(self, max_frames: int = MAX_WINDOW_FRAMES) -> None:
        if not 1 <= max_frames <= MAX_WINDOW_FRAMES:
            raise ValueError(f"Window size must be between 1 and {MAX_WINDOW_FRAMES}.")
        self.max_frames = max_frames
        self.entries: Deque[
            Tuple[int, str, str, float, float, np.ndarray, np.ndarray]
        ] = deque(maxlen=max_frames)

    def add(
        self,
        frame_id: int,
        captured_at: str,
        harmonic: str,
        frequency_hz: float,
        acquisition_seconds: float,
        time_s: np.ndarray,
        values: np.ndarray,
    ) -> None:
        self.entries.append(
            (
                frame_id,
                captured_at,
                harmonic,
                frequency_hz,
                acquisition_seconds,
                time_s.copy(),
                values.copy(),
            )
        )

    @property
    def frame_count(self) -> int:
        return len(self.entries)


def create_timestamp_folder(output_root: Path, captured_dt: datetime) -> Path:
    base_name = captured_dt.strftime("%Y-%m-%d_%H-%M-%S_%f")
    folder = output_root / base_name
    counter = 1
    while folder.exists():
        folder = output_root / f"{base_name}_{counter}"
        counter += 1
    folder.mkdir(parents=True, exist_ok=False)
    return folder


def _prune_old_timestamp_folders(
    folder_history: Deque[Path],
    max_folders: int = MAX_SAVED_TIMESTAMP_FOLDERS,
) -> None:
    while len(folder_history) > max_folders:
        oldest_folder = folder_history.popleft()
        if oldest_folder.exists():
            shutil.rmtree(oldest_folder, ignore_errors=True)


def _validate_monitor_frame(
    data: Dict[str, Sequence[float]],
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    time_s = np.asarray(data["time"], dtype=float)
    input_v = np.asarray(data["ch1"], dtype=float)
    main_v = np.asarray(data["ch2"], dtype=float)
    if (
        len(time_s) != SAMPLE_COUNT
        or len(input_v) != SAMPLE_COUNT
        or len(main_v) != SAMPLE_COUNT
        or not np.all(np.isfinite(time_s))
        or not np.all(np.isfinite(input_v))
        or not np.all(np.isfinite(main_v))
        or np.any(np.diff(time_s) <= 0)
    ):
        raise RuntimeError("Lock-In returned an empty or invalid monitor frame.")
    return time_s, input_v, main_v


def _write_single_frame_csv(
    path: Path,
    frame_id: int,
    captured_at: str,
    harmonic: str,
    frequency_hz: float,
    acquisition_seconds: float,
    time_s: np.ndarray,
    values: np.ndarray,
) -> None:
    temporary_path = path.with_suffix(".csv.tmp")
    with temporary_path.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.writer(csv_file)
        writer.writerow(FRAME_FIELDS)
        writer.writerows(
            [
                [
                    frame_id,
                    captured_at,
                    harmonic,
                    frequency_hz,
                    f"{acquisition_seconds:.9f}",
                    index,
                    f"{sample_time:.12g}",
                    f"{values[index]:.12g}",
                ]
                for index, sample_time in enumerate(time_s)
            ]
        )
        csv_file.flush()
    temporary_path.replace(path)


def _write_frame_average_csv(
    path: Path,
    frame_id: int,
    average: RollingTraceAverage,
) -> None:
    if average.time_s is None or average.mean is None:
        return
    temporary_path = path.with_suffix(".csv.tmp")
    mean_values = average.mean
    with temporary_path.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.writer(csv_file)
        writer.writerow(MINIMAL_AVERAGE_FIELDS)
        writer.writerows(
            [
                [
                    f"{sample_time:.12g}",
                    f"{mean_values[index]:.12g}",
                    average.frame_count if index == 0 else "",
                    average.window_size if index == 0 else "",
                    frame_id if index == 0 else "",
                    0 if index == 0 else "",
                ]
                for index, sample_time in enumerate(average.time_s)
            ]
        )
        csv_file.flush()
    temporary_path.replace(path)


def _append_raw_trace_csv(
    path: Path,
    frame_id: int,
    captured_at: str,
    time_s: np.ndarray,
    values: np.ndarray,
) -> None:
    write_header = not path.exists() or path.stat().st_size == 0
    with path.open("a", newline="", encoding="utf-8") as csv_file:
        writer = csv.writer(csv_file)
        if write_header:
            writer.writerow(MINIMAL_RAW_FIELDS)
        writer.writerows(
            [
                [
                    frame_id,
                    captured_at,
                    index,
                    f"{sample_time:.12g}",
                    f"{values[index]:.12g}",
                ]
                for index, sample_time in enumerate(time_s)
            ]
        )
        csv_file.flush()
        os.fsync(csv_file.fileno())


def _write_unaveraged_window_csv(
    path: Path,
    window: RollingUnaveragedWindow,
) -> None:
    temporary_path = path.with_suffix(".csv.tmp")
    with temporary_path.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.writer(csv_file)
        writer.writerow(FRAME_FIELDS)
        rows = []
        for (
            frame_id,
            captured_at,
            harmonic,
            frequency_hz,
            acquisition_seconds,
            time_s,
            values,
        ) in window.entries:
            acq_str = f"{acquisition_seconds:.9f}"
            for index, sample_time in enumerate(time_s):
                rows.append(
                    [
                        frame_id,
                        captured_at,
                        harmonic,
                        frequency_hz,
                        acq_str,
                        index,
                        f"{sample_time:.12g}",
                        f"{values[index]:.12g}",
                    ]
                )
        writer.writerows(rows)
        csv_file.flush()
    temporary_path.replace(path)


def _timed(
    timing_log: Optional[TimingLog],
    stage: str,
    operation: Callable[[], T],
    harmonic: str = "",
    frame_id: int = 0,
    details: str = "",
) -> T:
    started = time.perf_counter()
    try:
        result = operation()
    except Exception as exc:
        if timing_log is not None:
            timing_log.record(
                stage,
                time.perf_counter() - started,
                harmonic=harmonic,
                frame_id=frame_id,
                status="failed",
                details=f"{details}; {type(exc).__name__}: {exc}".strip("; "),
            )
        raise
    if timing_log is not None:
        timing_log.record(
            stage,
            time.perf_counter() - started,
            harmonic=harmonic,
            frame_id=frame_id,
            details=details,
        )
    return result


def _configure_lockin(
    lockin: LockInAmp,
    timing_log: Optional[TimingLog] = None,
) -> None:
    _timed(
        timing_log,
        "configure_input_frontend",
        lambda: lockin.set_frontend(
            channel=1,
            coupling=INPUT_COUPLING,
            impedance=INPUT_IMPEDANCE,
            attenuation=INPUT_ATTENUATION,
        ),
        details=(
            f"coupling={INPUT_COUPLING}; impedance={INPUT_IMPEDANCE}; "
            f"attenuation={INPUT_ATTENUATION}"
        ),
    )
    _timed(
        timing_log,
        "configure_initial_demodulation",
        lambda: lockin.set_demodulation(
            mode="Internal",
            frequency=SINE_FREQUENCY_HZ,
            phase=LOCKIN_PHASE_DEG,
        ),
        details=f"frequency_hz={SINE_FREQUENCY_HZ}; phase_deg={LOCKIN_PHASE_DEG}",
    )
    filter_result = _timed(
        timing_log,
        "configure_filter",
        lambda: lockin.set_filter(
            corner_frequency=LOCKIN_FILTER_HZ,
            slope=LOCKIN_FILTER_SLOPE,
        ),
        details=f"cutoff_hz={LOCKIN_FILTER_HZ}; slope={LOCKIN_FILTER_SLOPE}",
    )
    _timed(
        timing_log,
        "configure_polar_mode",
        lambda: lockin.set_polar_mode(range=POLAR_RANGE),
        details=f"range={POLAR_RANGE}",
    )
    _timed(
        timing_log,
        "configure_output_sources",
        lambda: lockin.set_outputs(main="R", aux="Theta"),
    )
    _timed(
        timing_log,
        "configure_output_gain",
        lambda: lockin.set_gain(main=LOCKIN_MAIN_GAIN_DB, aux=0.0),
        details=f"main_gain_db={LOCKIN_MAIN_GAIN_DB}",
    )
    _timed(
        timing_log,
        "configure_input_monitor",
        lambda: lockin.set_monitor(1, "Input1"),
        details="monitor=1; source=Input1",
    )
    _timed(
        timing_log,
        "configure_demodulated_monitor",
        lambda: lockin.set_monitor(2, "MainOutput"),
        details="monitor=2; source=MainOutput (Polar R)",
    )
    _timed(
        timing_log,
        "configure_timebase",
        lambda: lockin.set_timebase(-CAPTURE_SPAN_S / 2.0, CAPTURE_SPAN_S / 2.0),
        details=f"span_s={CAPTURE_SPAN_S}; samples={SAMPLE_COUNT}",
    )
    _timed(
        timing_log,
        "configure_initial_trigger",
        lambda: lockin.set_trigger(mode="Auto", source="ProbeA", level=0.0),
        details="source=ProbeA (Input1); mode=Auto",
    )
    if timing_log is not None:
        timing_log.record(
            "configuration_complete",
            0.0,
            details=f"effective_filter_corner_hz={filter_result['corner_frequency']}",
        )


def _flush_unaveraged_windows(
    timing_log: TimingLog,
    unaveraged_windows: Dict[str, RollingUnaveragedWindow],
    unaveraged_window_paths: Dict[str, Path],
    frame_id: int,
) -> None:
    for harmonic in ("1f", "2f"):
        win_obj = unaveraged_windows[harmonic]
        win_path = unaveraged_window_paths[harmonic]
        _timed(
            timing_log,
            "save_unaveraged_window_csv",
            lambda win_path=win_path, win_obj=win_obj: _write_unaveraged_window_csv(
                win_path, win_obj
            ),
            harmonic=harmonic,
            frame_id=frame_id,
            details=(
                f"series={harmonic}; window_frames={win_obj.frame_count}/"
                f"{win_obj.max_frames}; path={win_path}"
            ),
        )


def _run_capture_legacy(
    ip_address: str,
    output_root: Path,
    task_id: str,
    stop_event: threading.Event,
    average_window: int = MAX_AVERAGE_FRAMES,
    window_write_every: int = DEFAULT_WINDOW_WRITE_EVERY,
    max_valid_cycles: Optional[int] = None,
) -> None:
    if window_write_every < 1:
        raise ValueError("window_write_every must be at least 1.")

    output_root.mkdir(parents=True, exist_ok=True)
    raw_dir = output_root / "raw_unaveraged_data"
    raw_dir.mkdir(parents=True, exist_ok=True)

    timing_log = TimingLog(output_root / "task_timing.csv", task_id)
    lockin: Optional[LockInAmp] = None
    result_status = "stopped"
    result_details = ""

    saved_folders: Deque[Path] = deque()

    harmonic_averages = {
        "1f": RollingTraceAverage(average_window),
        "2f": RollingTraceAverage(average_window),
    }
    unaveraged_windows = {
        "1f": RollingUnaveragedWindow(min(average_window, MAX_WINDOW_FRAMES)),
        "2f": RollingUnaveragedWindow(min(average_window, MAX_WINDOW_FRAMES)),
    }
    unaveraged_window_paths = {
        "1f": raw_dir / "1f_100_frames.csv",
        "2f": raw_dir / "2f_100_frames.csv",
    }

    cycle_count = 0

    try:
        lockin = _timed(
            timing_log,
            "connect_lockin",
            lambda: LockInAmp(ip_address, force_connect=True),
            details=f"ip={ip_address}; standalone Lock-In",
        )
        _configure_lockin(lockin, timing_log)

        calibration_started = time.perf_counter()
        calibration_data = lockin.get_data(wait_reacquire=True, timeout=60)
        calibration_duration = time.perf_counter() - calibration_started
        timing_log.record(
            "trigger_calibration_acquisition",
            calibration_duration,
            harmonic="input",
            details="calibration frame is not saved or averaged",
        )
        calibration_time, calibration_input, _ = _timed(
            timing_log,
            "validate_trigger_calibration",
            lambda: _validate_monitor_frame(calibration_data),
            harmonic="input",
        )
        del calibration_time
        peak_v = float(np.max(calibration_input))
        if not -5.0 <= peak_v <= 5.0:
            raise RuntimeError(
                f"Input 1 peak {peak_v:.6g} V is outside the trigger range (-5 to 5 V)."
            )
        _timed(
            timing_log,
            "set_input_peak_trigger",
            lambda: lockin.set_trigger(
                type="Edge",
                source="ProbeA",
                level=peak_v,
                mode="Auto",
                edge="Rising",
            ),
            harmonic="input",
            details=f"first_input_frame_peak_v={peak_v:.9g}",
        )
        _timed(
            timing_log,
            "discard_trigger_settling_frame",
            lambda: lockin.get_data(wait_reacquire=True, timeout=60),
            harmonic="input",
        )
        timing_log.record(
            "acquisition_started",
            0.0,
            details=(
                f"average_window={average_window}; "
                f"unaveraged_window={unaveraged_windows['1f'].max_frames}; "
                f"window_write_every={window_write_every}; "
                f"max_timestamp_folders={MAX_SAVED_TIMESTAMP_FOLDERS}"
            ),
        )

        current_frequency_hz = SINE_FREQUENCY_HZ
        while not stop_event.is_set():
            cycle_results: Dict[
                str, Tuple[float, float, str, np.ndarray, np.ndarray, np.ndarray]
            ] = {}

            for harmonic, frequency_hz in HARMONICS:
                if stop_event.is_set():
                    break
                if frequency_hz != current_frequency_hz:
                    _timed(
                        timing_log,
                        "change_local_oscillator",
                        lambda: lockin.set_demodulation(
                            mode="Internal",
                            frequency=frequency_hz,
                            phase=LOCKIN_PHASE_DEG,
                        ),
                        harmonic=harmonic,
                        details=f"frequency_hz={frequency_hz}",
                    )
                    current_frequency_hz = frequency_hz
                    _timed(
                        timing_log,
                        "discard_lo_settling_frame",
                        lambda: lockin.get_data(wait_reacquire=True, timeout=60),
                        harmonic=harmonic,
                    )

                acquisition_started = time.perf_counter()
                try:
                    data = lockin.get_data(wait_reacquire=True, timeout=60)
                except Exception as exc:
                    timing_log.record(
                        "raw_frame_acquisition",
                        time.perf_counter() - acquisition_started,
                        harmonic=harmonic,
                        status="failed",
                        details=f"{type(exc).__name__}: {exc}",
                    )
                    raise
                acquisition_seconds = time.perf_counter() - acquisition_started
                captured_at = datetime.now().astimezone().isoformat(
                    timespec="microseconds"
                )
                time_s, input_v, main_v = _timed(
                    timing_log,
                    "validate_raw_frame",
                    lambda: _validate_monitor_frame(data),
                    harmonic=harmonic,
                    frame_id=cycle_count + 1,
                )
                timing_log.record(
                    "raw_frame_acquisition",
                    acquisition_seconds,
                    harmonic=harmonic,
                    frame_id=cycle_count + 1,
                    details=f"lo_hz={frequency_hz}",
                )
                cycle_results[harmonic] = (
                    frequency_hz,
                    acquisition_seconds,
                    captured_at,
                    time_s,
                    input_v,
                    main_v,
                )

            if stop_event.is_set() or len(cycle_results) < len(HARMONICS):
                break

            cycle_count += 1
            cycle_dt = datetime.now().astimezone()
            timestamp_dir = _timed(
                timing_log,
                "create_timestamp_folder",
                lambda: create_timestamp_folder(output_root, cycle_dt),
                frame_id=cycle_count,
            )

            # Save 1f_averaged.csv and 2f_averaged.csv (1 frame each) and update raw windows in memory.
            for harmonic, _ in HARMONICS:
                (
                    frequency_hz,
                    _,
                    captured_at,
                    time_s,
                    _,
                    main_v,
                ) = cycle_results[harmonic]

                avg_obj = harmonic_averages[harmonic]
                _timed(
                    timing_log,
                    "compute_rolling_average",
                    lambda avg_obj=avg_obj, time_s=time_s, main_v=main_v: avg_obj.add(
                        time_s, main_v
                    ),
                    harmonic=harmonic,
                    frame_id=cycle_count,
                    details=f"series={harmonic}; window={avg_obj.window_size}",
                )
                avg_path = timestamp_dir / f"{harmonic}_averaged.csv"
                _timed(
                    timing_log,
                    "save_averaged_frame",
                    lambda avg_path=avg_path, avg_obj=avg_obj: _write_frame_average_csv(
                        avg_path, cycle_count, avg_obj
                    ),
                    harmonic=harmonic,
                    frame_id=cycle_count,
                    details=(
                        f"series={harmonic}; frames_averaged={avg_obj.frame_count}; "
                        f"path={avg_path}"
                    ),
                )

                win_obj = unaveraged_windows[harmonic]
                _timed(
                    timing_log,
                    "update_unaveraged_window",
                    lambda win_obj=win_obj, captured_at=captured_at, harmonic=harmonic, frequency_hz=frequency_hz, acquisition_seconds=acquisition_seconds, time_s=time_s, main_v=main_v: win_obj.add(
                        cycle_count,
                        captured_at,
                        harmonic,
                        frequency_hz,
                        acquisition_seconds,
                        time_s,
                        main_v,
                    ),
                    harmonic=harmonic,
                    frame_id=cycle_count,
                    details=(
                        f"series={harmonic}; window_frames={win_obj.frame_count}/"
                        f"{win_obj.max_frames}"
                    ),
                )

            if cycle_count % window_write_every == 0:
                _flush_unaveraged_windows(
                    timing_log,
                    unaveraged_windows,
                    unaveraged_window_paths,
                    cycle_count,
                )

            # Save 1 unaveraged input frame inside the same timestamp folder.
            (
                in_freq_hz,
                in_acq_s,
                in_captured_at,
                in_time_s,
                in_values,
                _in_main_v,
            ) = cycle_results["2f"]
            input_path = timestamp_dir / "input.csv"
            _timed(
                timing_log,
                "save_input_frame",
                lambda: _write_single_frame_csv(
                    input_path,
                    cycle_count,
                    in_captured_at,
                    "input",
                    in_freq_hz,
                    in_acq_s,
                    in_time_s,
                    in_values,
                ),
                harmonic="input",
                frame_id=cycle_count,
                details=f"path={input_path}",
            )

            # Enforce max 100 timestamp folders in lockin_only.
            saved_folders.append(timestamp_dir)
            _prune_old_timestamp_folders(saved_folders, MAX_SAVED_TIMESTAMP_FOLDERS)

            print(
                f"Cycle {cycle_count}: saved {timestamp_dir.name} "
                f"(kept_folders={len(saved_folders)}/{MAX_SAVED_TIMESTAMP_FOLDERS}, "
                f"1f_avg={harmonic_averages['1f'].frame_count}, "
                f"2f_avg={harmonic_averages['2f'].frame_count})."
            )
            if max_valid_cycles is not None and cycle_count >= max_valid_cycles:
                stop_event.set()
                break
    except Exception as exc:
        result_status = "failed"
        result_details = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        if cycle_count > 0:
            try:
                _flush_unaveraged_windows(
                    timing_log,
                    unaveraged_windows,
                    unaveraged_window_paths,
                    cycle_count,
                )
            except Exception:
                pass
        if lockin is not None:
            try:
                _timed(
                    timing_log,
                    "release_lockin_ownership",
                    lockin.relinquish_ownership,
                )
            except Exception as exc:
                if result_status != "failed":
                    result_status = "failed"
                    result_details = (
                        f"Failed to release Lock-In ownership: "
                        f"{type(exc).__name__}: {exc}"
                    )
                if result_status == "failed" and not result_details:
                    result_details = f"{type(exc).__name__}: {exc}"
        timing_log.finish(
            result_status,
            result_details or f"valid_cycles={cycle_count}",
        )
    if result_status == "failed":
        raise RuntimeError(result_details)


def run_capture(
    ip_address: str,
    output_root: Path,
    task_id: str,
    stop_event: threading.Event,
    average_window: int = MAX_AVERAGE_FRAMES,
    max_valid_cycles: Optional[int] = None,
    max_valid_frames: Optional[int] = None,
) -> None:
    if max_valid_cycles is not None and max_valid_frames is not None:
        raise ValueError("Specify only one maximum frame count.")
    if max_valid_frames is not None:
        max_valid_cycles = max_valid_frames
    if max_valid_cycles is not None and max_valid_cycles < 1:
        raise ValueError("The maximum frame count must be at least 1.")

    if not task_id or Path(task_id).name != task_id:
        raise ValueError("task_id must be a non-empty folder name.")
    output_root.mkdir(parents=True, exist_ok=True)
    run_directory = output_root / task_id
    run_directory.mkdir(parents=True, exist_ok=False)
    paths = {
        signal: {
            "frames": run_directory / f"{signal}_frames.csv",
            "average": run_directory / f"{signal}_average.csv",
        }
        for signal in ("input", "1f", "2f")
    }
    averages = {
        signal: RollingTraceAverage(average_window)
        for signal in ("input", "1f", "2f")
    }
    lockin: Optional[LockInAmp] = None
    cycle_count = 0
    try:
        lockin = LockInAmp(ip_address, force_connect=True)
        _configure_lockin(lockin)

        calibration_data = lockin.get_data(wait_reacquire=True, timeout=60)
        _, calibration_input, _ = _validate_monitor_frame(calibration_data)
        peak_v = float(np.max(calibration_input))
        if not -5.0 <= peak_v <= 5.0:
            raise RuntimeError(
                f"Input 1 peak {peak_v:.6g} V is outside the trigger range (-5 to 5 V)."
            )
        lockin.set_trigger(
            type="Edge",
            source="ProbeA",
            level=peak_v,
            mode="Auto",
            edge="Rising",
        )
        lockin.get_data(wait_reacquire=True, timeout=60)

        current_frequency_hz = SINE_FREQUENCY_HZ
        while not stop_event.is_set():
            cycle_results = {}
            for harmonic, frequency_hz in HARMONICS:
                if stop_event.is_set():
                    break
                if frequency_hz != current_frequency_hz:
                    lockin.set_demodulation(
                        mode="Internal",
                        frequency=frequency_hz,
                        phase=LOCKIN_PHASE_DEG,
                    )
                    current_frequency_hz = frequency_hz
                    lockin.get_data(wait_reacquire=True, timeout=60)

                acquisition_started = time.perf_counter()
                data = lockin.get_data(wait_reacquire=True, timeout=60)
                acquisition_seconds = time.perf_counter() - acquisition_started
                captured_at = datetime.now().astimezone().isoformat(
                    timespec="microseconds"
                )
                time_s, input_v, main_v = _validate_monitor_frame(data)
                cycle_results[harmonic] = (
                    frequency_hz,
                    acquisition_seconds,
                    captured_at,
                    time_s,
                    input_v,
                    main_v,
                )

            if stop_event.is_set() or len(cycle_results) != len(HARMONICS):
                break

            cycle_count += 1
            for harmonic, signal in (("1f", "1f"), ("2f", "2f")):
                (
                    frequency_hz,
                    acquisition_seconds,
                    captured_at,
                    time_s,
                    _,
                    main_v,
                ) = cycle_results[harmonic]
                _append_raw_trace_csv(
                    paths[signal]["frames"],
                    cycle_count,
                    captured_at,
                    time_s,
                    main_v,
                )
                average = averages[signal]
                average.add(time_s, main_v)
                _write_frame_average_csv(
                    paths[signal]["average"],
                    cycle_count,
                    average,
                )

            (
                _,
                _,
                captured_at,
                time_s,
                input_v,
                _,
            ) = cycle_results["1f"]
            _append_raw_trace_csv(
                paths["input"]["frames"],
                cycle_count,
                captured_at,
                time_s,
                input_v,
            )
            input_average = averages["input"]
            input_average.add(time_s, input_v)
            _write_frame_average_csv(
                paths["input"]["average"],
                cycle_count,
                input_average,
            )

            print(
                f"Saved cycle {cycle_count}: Input1, 1f, 2f "
                f"({input_average.frame_count}/{input_average.window_size} averaged)."
            )
            if max_valid_cycles is not None and cycle_count >= max_valid_cycles:
                stop_event.set()
    finally:
        if lockin is not None:
            lockin.relinquish_ownership()
    print(f"Capture data saved in: {run_directory}")


def _watch_for_quit(stop_event: threading.Event) -> None:
    try:
        import msvcrt
    except ImportError as exc:
        raise RuntimeError("Press-q input is only supported from a Windows console.") from exc

    print("Press q to stop after the current frame pair and release Lock-In ownership.")
    while not stop_event.is_set():
        if msvcrt.kbhit():
            key = msvcrt.getwch()
            if key.lower() == "q":
                stop_event.set()
                print("Stopping after the current frame pair...")
                return
        time.sleep(0.05)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Show the external-input Lock-In GUI or capture from the console."
    )
    parser.add_argument(
        "--cli",
        action="store_true",
        help="use console capture instead of the GUI",
    )
    parser.add_argument(
        "--ip-address",
        default=os.getenv("MOKU_IP", ""),
        help="Moku IP address (or set MOKU_IP environment variable)",
    )
    parser.add_argument(
        "--average-frames",
        type=int,
        default=MAX_AVERAGE_FRAMES,
        help=f"Rolling average size (1-{MAX_AVERAGE_FRAMES}; default: {MAX_AVERAGE_FRAMES})",
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "work results" / "lockin_only",
        help="Root directory for a run folder or the GUI's daily CSV folders",
    )
    args = parser.parse_args(argv)
    if not 1 <= args.average_frames <= MAX_AVERAGE_FRAMES:
        parser.error(f"--average-frames must be between 1 and {MAX_AVERAGE_FRAMES}.")
    if not args.cli:
        from legacy.lockin_harmonics_gui import main as gui_main

        gui_main(
            ip_address=args.ip_address,
            average_window=args.average_frames,
            output_root=args.output_root,
        )
        return 0

    if args.cli and not args.ip_address.strip():
        parser.error("Provide --ip-address or set the MOKU_IP environment variable.")
    task_id = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S_%f")
    stop_event = threading.Event()
    key_thread = threading.Thread(
        target=_watch_for_quit,
        args=(stop_event,),
        daemon=True,
    )
    key_thread.start()
    print(f"Saving directly under: {args.output_root}")
    try:
        run_capture(
            args.ip_address,
            args.output_root,
            task_id,
            stop_event,
            average_window=args.average_frames,
        )
    except Exception as exc:
        print(f"Lock-In capture failed: {type(exc).__name__}: {exc}")
        return 1
    print(f"Capture stopped. Data files are in: {args.output_root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
