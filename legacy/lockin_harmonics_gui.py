"""Acquire external Input1 and 1f/2f Lock-In traces with a Tk GUI."""

import csv
import os
import queue
import threading
import time
import tkinter as tk
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Dict, List, Optional, Tuple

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
MAX_AVERAGE_FRAMES = 100
LOCKIN_MAIN_OUTPUT = "R"
LOCKIN_AUX_OUTPUT = "Theta"
HARMONICS = (
    ("1st harmonic", SINE_FREQUENCY_HZ),
    ("2nd harmonic", 2.0 * SINE_FREQUENCY_HZ),
)
SIGNALS = ("Input1", *(label for label, _ in HARMONICS))


@dataclass(frozen=True)
class HarmonicFrame:
    time_s: np.ndarray
    r_v: np.ndarray
    acquisition_seconds: float


@dataclass(frozen=True)
class AcquisitionReady:
    filter_corner_hz: float


@dataclass(frozen=True)
class FrameAcquired:
    label: str
    frame: HarmonicFrame


@dataclass(frozen=True)
class TriggerCalibrated:
    label: str
    peak_v: float


@dataclass(frozen=True)
class StoredFrame:
    frame_id: int
    captured_at: str
    frame: HarmonicFrame


@dataclass
class FrameHistory:
    latest_frame: Optional[StoredFrame]
    total_acquisition_seconds: float
    frame_count: int
    acquisition_times: List[float]


@dataclass(frozen=True)
class AcquisitionStopped:
    pass


@dataclass(frozen=True)
class AcquisitionFailed:
    message: str


WorkerEvent = (
    AcquisitionReady
    | FrameAcquired
    | TriggerCalibrated
    | AcquisitionStopped
    | AcquisitionFailed
)
HARMONIC_CSV_FILENAMES = {
    "Input1": {
        "average": "input_average.csv",
        "frames": "input_frames.csv",
    },
    "1st harmonic": {
        "average": "1f_average.csv",
        "frames": "1f_frames.csv",
    },
    "2nd harmonic": {
        "average": "2f_average.csv",
        "frames": "2f_frames.csv",
    },
}
MINIMAL_AVERAGE_CSV_FIELDS = [
    "time_s",
    "average_voltage_v",
    "frames_averaged",
    "average_window_frames",
    "last_frame_id",
    "baseline_frame_id",
]
MINIMAL_FRAME_CSV_FIELDS = [
    "frame_id",
    "captured_at",
    "sample_index",
    "time_s",
    "voltage_v",
]
LEGACY_AVERAGE_CSV_FIELDS = [
    "time_s",
    "average_R_V",
    "frames_averaged",
]
AVERAGE_CSV_FIELDS = [
    "time_s",
    "average_R_V",
    "frames_averaged",
    "last_frame_id",
    "baseline_frame_id",
    "seed_R_V",
    "seed_frame_count",
    "seed_frame_id",
]
CURRENT_AVERAGE_CSV_FIELDS = AVERAGE_CSV_FIELDS + ["average_window_frames"]
FRAME_CSV_FIELDS = [
    "frame_id",
    "captured_at",
    "acquisition_seconds",
    "sample_index",
    "time_s",
    "r_v",
]
LEGACY_FRAME_CSV_FIELDS = FRAME_CSV_FIELDS
TRANSITIONAL_CSV_FIELDS = [
    "record_type",
    "frame_id",
    "captured_at",
    "acquisition_seconds",
    "sample_index",
    "time_s",
    "r_v",
    "frames_averaged",
]


class RunningAverage:
    def __init__(self) -> None:
        self.time_s: Optional[np.ndarray] = None
        self.mean_r_v: Optional[np.ndarray] = None
        self.frame_count = 0
        self.window_size = MAX_AVERAGE_FRAMES
        self.last_acquisition_seconds = 0.0
        self.last_frame_id = 0
        self.baseline_frame_id = 0
        self.seed_r_v: Optional[np.ndarray] = None
        self.seed_frame_id: Optional[int] = None
        self.seed_frame_count = 0
        self._seed_remaining = 0
        self._frame_values: List[np.ndarray] = []
        self._saved_time_s: Optional[np.ndarray] = None
        self._saved_mean_r_v: Optional[np.ndarray] = None
        self._saved_frame_count = 0
        self._saved_last_frame_id = 0

    def remember_snapshot(
        self,
        time_s: np.ndarray,
        mean_r_v: np.ndarray,
        frame_count: int,
        last_frame_id: int,
        baseline_frame_id: int,
    ) -> None:
        self._saved_time_s = time_s.copy()
        self._saved_mean_r_v = mean_r_v.copy()
        self._saved_frame_count = frame_count
        self._saved_last_frame_id = last_frame_id
        self.baseline_frame_id = baseline_frame_id

    def initialize_seed(
        self,
        time_s: np.ndarray,
        r_v: np.ndarray,
        frame_id: int,
        frame_count: int,
    ) -> None:
        seed_count = min(max(frame_count, 1), MAX_AVERAGE_FRAMES)
        self.time_s = time_s.copy()
        self.seed_r_v = r_v.copy()
        self.seed_frame_id = frame_id
        self.seed_frame_count = seed_count
        self._seed_remaining = seed_count
        self._frame_values.clear()
        self.last_frame_id = frame_id
        self.baseline_frame_id = frame_id
        self._recompute()

    def reset_for_frame_replay(
        self,
        first_frame_id: Optional[int] = None,
        preserve_seed: bool = False,
    ) -> None:
        self.time_s = (
            self._saved_time_s.copy() if self._saved_time_s is not None else None
        )
        self.last_acquisition_seconds = 0.0
        if first_frame_id is not None:
            self.baseline_frame_id = first_frame_id - 1
            self.last_frame_id = first_frame_id - 1
        else:
            self.last_frame_id = self.baseline_frame_id
        if not preserve_seed:
            self.seed_r_v = None
            self.seed_frame_id = None
            self.seed_frame_count = 0
            self._seed_remaining = 0
        self._frame_values.clear()
        self._recompute()

    def restore_saved_snapshot_as_seed(self) -> None:
        if self._saved_time_s is None or self._saved_mean_r_v is None:
            return
        self.initialize_seed(
            self._saved_time_s,
            self._saved_mean_r_v,
            self._saved_last_frame_id,
            self._saved_frame_count,
        )

    def set_window_size(self, window_size: int) -> None:
        if not 1 <= window_size <= MAX_AVERAGE_FRAMES:
            raise ValueError(
                f"Average window must be between 1 and {MAX_AVERAGE_FRAMES} frames."
            )
        self.window_size = window_size
        self._recompute()

    def add(self, frame: HarmonicFrame, frame_id: int) -> None:
        if frame_id != self.last_frame_id + 1:
            raise ValueError(
                f"Expected frame ID {self.last_frame_id + 1}, found {frame_id}."
            )
        if self.time_s is None:
            self.time_s = frame.time_s.copy()
            aligned_r_v = frame.r_v
        else:
            aligned_r_v = np.interp(self.time_s, frame.time_s, frame.r_v)
        self._frame_values.append(aligned_r_v.copy())
        if len(self._frame_values) > MAX_AVERAGE_FRAMES:
            self._frame_values.pop(0)
        if self._seed_remaining + len(self._frame_values) > MAX_AVERAGE_FRAMES:
            self._seed_remaining -= 1
            if self._seed_remaining == 0:
                self.seed_r_v = None
                self.seed_frame_id = None
                self.seed_frame_count = 0
        self.last_acquisition_seconds = frame.acquisition_seconds
        self.last_frame_id = frame_id
        self._recompute()

    def _recompute(self) -> None:
        actual_frames = self._frame_values[-self.window_size :]
        seed_count = min(
            self._seed_remaining,
            max(0, self.window_size - len(actual_frames)),
        )
        self.frame_count = len(actual_frames) + seed_count
        if self.frame_count == 0:
            self.mean_r_v = None
            return

        if self.seed_r_v is not None and seed_count:
            total_r_v = self.seed_r_v * seed_count
        else:
            total_r_v = np.zeros_like(actual_frames[0])
        for frame_values in actual_frames:
            total_r_v = total_r_v + frame_values
        self.mean_r_v = total_r_v / self.frame_count


def _read_monitor_frames(
    lockin: LockInAmp,
) -> Tuple[HarmonicFrame, HarmonicFrame]:
    acquisition_started = time.perf_counter()
    data = lockin.get_data(wait_reacquire=True, timeout=60)
    acquisition_seconds = time.perf_counter() - acquisition_started
    time_s = np.asarray(data["time"], dtype=float)
    input_v = np.asarray(data["ch1"], dtype=float)
    output_v = np.asarray(data["ch2"], dtype=float)
    if (
        len(time_s) < 16
        or len(input_v) != len(time_s)
        or len(output_v) != len(time_s)
        or not np.all(np.isfinite(time_s))
        or not np.all(np.isfinite(input_v))
        or not np.all(np.isfinite(output_v))
        or np.any(np.diff(time_s) <= 0)
    ):
        raise RuntimeError("Lock-In returned an empty or invalid monitor frame.")
    return (
        HarmonicFrame(time_s, input_v, acquisition_seconds),
        HarmonicFrame(time_s, output_v, acquisition_seconds),
    )


def _run_acquisition(
    ip_address: str,
    stop_event: threading.Event,
    events: "queue.Queue[WorkerEvent]",
) -> None:
    lockin: Optional[LockInAmp] = None
    error_message = None
    try:
        lockin = LockInAmp(ip_address, force_connect=True)
        lockin.set_frontend(
            channel=1,
            coupling=INPUT_COUPLING,
            impedance=INPUT_IMPEDANCE,
            attenuation=INPUT_ATTENUATION,
        )
        lockin.set_demodulation(
            mode="Internal",
            frequency=SINE_FREQUENCY_HZ,
            phase=LOCKIN_PHASE_DEG,
        )
        filter_result = lockin.set_filter(
            corner_frequency=LOCKIN_FILTER_HZ,
            slope=LOCKIN_FILTER_SLOPE,
        )
        lockin.set_polar_mode(range=POLAR_RANGE)
        lockin.set_outputs(main=LOCKIN_MAIN_OUTPUT, aux=LOCKIN_AUX_OUTPUT)
        lockin.set_gain(main=LOCKIN_MAIN_GAIN_DB, aux=0.0)
        lockin.set_monitor(1, "Input1")
        lockin.set_monitor(2, "MainOutput")
        lockin.set_timebase(-CAPTURE_SPAN_S / 2.0, CAPTURE_SPAN_S / 2.0)
        lockin.set_trigger(mode="Auto", source="ProbeA", level=0.0)
        events.put(AcquisitionReady(filter_corner_hz=filter_result["corner_frequency"]))

        current_frequency_hz = SINE_FREQUENCY_HZ
        input_frame, _ = _read_monitor_frames(lockin)
        peak_v = float(np.max(input_frame.r_v))
        if not -5.0 <= peak_v <= 5.0:
            raise RuntimeError(
                f"Input1 peak {peak_v:.6g} V is outside the Lock-In trigger range."
            )
        lockin.set_trigger(
            type="Edge",
            source="ProbeA",
            level=peak_v,
            mode="Auto",
            edge="Rising",
        )
        events.put(TriggerCalibrated(label="Input1", peak_v=peak_v))
        lockin.get_data(wait_reacquire=True, timeout=60)

        while not stop_event.is_set():
            for label, frequency_hz in HARMONICS:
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

                input_frame, output_frame = _read_monitor_frames(lockin)
                if label == HARMONICS[0][0]:
                    events.put(FrameAcquired(label="Input1", frame=input_frame))
                events.put(FrameAcquired(label=label, frame=output_frame))

    except Exception as exc:
        error_message = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            if lockin is not None:
                lockin.relinquish_ownership()
        except Exception as exc:
            if error_message is None:
                error_message = (
                    f"Failed to release Lock-In ownership: {type(exc).__name__}: {exc}"
                )

    if error_message is None:
        events.put(AcquisitionStopped())
    else:
        events.put(AcquisitionFailed(error_message))


def _average_from_legacy_rows(rows: List[Dict[str, str]]) -> RunningAverage:
    average = RunningAverage()
    if not rows:
        return average

    time_s = np.asarray([float(row["time_s"]) for row in rows], dtype=float)
    if not np.all(np.isfinite(time_s)) or np.any(np.diff(time_s) <= 0):
        raise ValueError("Daily result time values must be finite and increasing.")
    counts = [row["frames_averaged"] for row in rows if row["frames_averaged"]]
    if len(counts) != 1:
        raise ValueError("Expected one frames_averaged value in daily result file.")
    frame_count = int(counts[0])
    values = np.asarray([float(row["average_R_V"]) for row in rows], dtype=float)
    if frame_count <= 0:
        raise ValueError("frames_averaged must be greater than zero.")
    if not np.all(np.isfinite(values)):
        raise ValueError("Daily average R values must be finite.")

    average.remember_snapshot(
        time_s,
        values,
        min(frame_count, MAX_AVERAGE_FRAMES),
        frame_count,
        frame_count,
    )
    average.initialize_seed(
        time_s,
        values,
        frame_id=frame_count,
        frame_count=frame_count,
    )
    return average


def _average_from_current_rows(rows: List[Dict[str, str]]) -> RunningAverage:
    average = RunningAverage()
    if not rows:
        return average

    time_s = np.asarray([float(row["time_s"]) for row in rows], dtype=float)
    mean_r_v = np.asarray([float(row["average_R_V"]) for row in rows], dtype=float)
    if (
        not np.all(np.isfinite(time_s))
        or np.any(np.diff(time_s) <= 0)
        or not np.all(np.isfinite(mean_r_v))
    ):
        raise ValueError("Daily average times must increase and all values must be finite.")

    frame_count = int(_single_csv_value(rows, "frames_averaged"))
    last_frame_id = int(_single_csv_value(rows, "last_frame_id"))
    baseline_frame_id = int(_single_csv_value(rows, "baseline_frame_id"))
    window_value = rows[0].get("average_window_frames", "")
    window_size = int(window_value) if window_value else MAX_AVERAGE_FRAMES
    if not 0 < frame_count <= MAX_AVERAGE_FRAMES:
        raise ValueError(f"frames_averaged must be between 1 and {MAX_AVERAGE_FRAMES}.")
    if not 1 <= window_size <= MAX_AVERAGE_FRAMES:
        raise ValueError(
            f"average_window_frames must be between 1 and {MAX_AVERAGE_FRAMES}."
        )
    if baseline_frame_id < 0 or last_frame_id < baseline_frame_id:
        raise ValueError("Daily average frame IDs are invalid.")
    average.window_size = window_size

    seed_frame_counts = [row["seed_frame_count"] for row in rows if row["seed_frame_count"]]
    seed_frame_ids = [row["seed_frame_id"] for row in rows if row["seed_frame_id"]]
    seed_values = [row["seed_R_V"] for row in rows if row["seed_R_V"]]
    if not seed_frame_counts and not seed_frame_ids and not seed_values:
        average.remember_snapshot(
            time_s,
            mean_r_v,
            frame_count,
            last_frame_id,
            baseline_frame_id,
        )
        average.reset_for_frame_replay()
        return average
    if len(seed_frame_counts) != 1 or len(seed_frame_ids) != 1 or len(seed_values) != len(rows):
        raise ValueError("Daily average seed metadata is incomplete.")

    seed_frame_count = int(seed_frame_counts[0])
    seed_frame_id = int(seed_frame_ids[0])
    seed_r_v = np.asarray(seed_values, dtype=float)
    if (
        not 0 < seed_frame_count <= MAX_AVERAGE_FRAMES
        or seed_frame_id != baseline_frame_id
        or not np.all(np.isfinite(seed_r_v))
    ):
        raise ValueError("Daily average seed data is invalid.")

    average.remember_snapshot(
        time_s,
        mean_r_v,
        frame_count,
        last_frame_id,
        baseline_frame_id,
    )
    average.initialize_seed(
        time_s,
        seed_r_v,
        frame_id=seed_frame_id,
        frame_count=seed_frame_count,
    )
    average.baseline_frame_id = baseline_frame_id
    return average


def _single_csv_value(rows: List[Dict[str, str]], field: str) -> str:
    values = [row[field] for row in rows if row[field]]
    if len(values) != 1:
        raise ValueError(f"Expected one {field} value in average CSV.")
    return values[0]


def _trace_from_rows(
    rows: List[Dict[str, str]],
) -> Tuple[np.ndarray, np.ndarray]:
    ordered_rows = sorted(rows, key=lambda row: int(row["sample_index"]))
    sample_indexes = [int(row["sample_index"]) for row in ordered_rows]
    if sample_indexes != list(range(len(ordered_rows))):
        raise ValueError("Frame sample indexes must be contiguous and start at zero.")

    time_s = np.asarray([float(row["time_s"]) for row in ordered_rows], dtype=float)
    value_key = "voltage_v" if "voltage_v" in ordered_rows[0] else "r_v"
    r_v = np.asarray([float(row[value_key]) for row in ordered_rows], dtype=float)
    if (
        not np.all(np.isfinite(time_s))
        or not np.all(np.isfinite(r_v))
        or np.any(np.diff(time_s) <= 0)
    ):
        raise ValueError("Frame times must be increasing and all values must be finite.")
    return time_s, r_v


def _stored_frame_from_rows(rows: List[Dict[str, str]]) -> StoredFrame:
    if not rows:
        raise ValueError("Frame record is empty.")
    first_row = rows[0]
    required_fields = (
        "frame_id",
        "captured_at",
        "sample_index",
        "time_s",
    )
    if any(
        None in row or any(row.get(field) is None for field in required_fields)
        for row in rows
    ) or any(
        row.get("r_v") is None and row.get("voltage_v") is None for row in rows
    ):
        raise ValueError("Frame CSV contains a malformed row.")

    frame_id = int(first_row["frame_id"])
    captured_at = first_row["captured_at"]
    acquisition_seconds = float(first_row.get("acquisition_seconds") or 0.0)
    if (
        frame_id <= 0
        or not captured_at
        or not np.isfinite(acquisition_seconds)
        or acquisition_seconds < 0
        or any(
            int(row["frame_id"]) != frame_id
            or row["captured_at"] != captured_at
            or float(row.get("acquisition_seconds") or 0.0) != acquisition_seconds
            or row.get("frames_averaged", "")
            for row in rows
        )
    ):
        raise ValueError(f"Frame {frame_id} has inconsistent metadata.")

    time_s, r_v = _trace_from_rows(rows)
    return StoredFrame(
        frame_id=frame_id,
        captured_at=captured_at,
        frame=HarmonicFrame(
            time_s=time_s,
            r_v=r_v,
            acquisition_seconds=acquisition_seconds,
        ),
    )


def _load_transitional_csv_rows(rows: List[Dict[str, str]]) -> RunningAverage:
    average = RunningAverage()
    if not rows:
        return average

    seed_rows: List[Dict[str, str]] = []
    frames: Dict[int, List[Dict[str, str]]] = {}
    seen_frame = False
    for row in rows:
        if None in row or any(
            row.get(field) is None for field in TRANSITIONAL_CSV_FIELDS
        ):
            raise ValueError("Daily frame CSV contains a malformed row.")
        record_type = row["record_type"]
        if record_type == "average_seed":
            if seen_frame:
                raise ValueError("Average seed must appear before acquired frames.")
            seed_rows.append(row)
        elif record_type == "frame":
            seen_frame = True
            frame_id = int(row["frame_id"])
            if frame_id <= 0:
                raise ValueError("Frame IDs must be positive.")
            frames.setdefault(frame_id, []).append(row)
        else:
            raise ValueError(f"Unknown daily CSV record type: {record_type}")

    if seed_rows:
        seed_counts = [
            row["frames_averaged"]
            for row in seed_rows
            if row["frames_averaged"]
        ]
        if len(seed_counts) != 1:
            raise ValueError("Average seed must contain one frame count.")
        seed_frame_count = int(seed_counts[0])
        if seed_frame_count <= 0:
            raise ValueError("Average seed frame count must be greater than zero.")
        seed_time_s, seed_r_v = _trace_from_rows(seed_rows)
        seed_frame_id = seed_frame_count
        average.initialize_seed(
            seed_time_s,
            seed_r_v,
            frame_id=seed_frame_id,
            frame_count=seed_frame_count,
        )

    for frame_id in sorted(frames):
        expected_id = average.last_frame_id + 1
        if frame_id != expected_id:
            raise ValueError(f"Expected frame ID {expected_id}, found {frame_id}.")
        stored_frame = _stored_frame_from_rows(frames[frame_id])
        average.add(stored_frame.frame, frame_id)

    return average


def load_daily_average(path: Path) -> RunningAverage:
    average = RunningAverage()
    if not path.exists():
        return average

    with path.open(newline="", encoding="utf-8") as csv_file:
        reader = csv.DictReader(csv_file)
        fieldnames = reader.fieldnames
        rows = list(reader)

    try:
        if fieldnames == MINIMAL_AVERAGE_CSV_FIELDS:
            if not rows:
                return average
            time_s = np.asarray([float(row["time_s"]) for row in rows], dtype=float)
            mean_r_v = np.asarray(
                [float(row["average_voltage_v"]) for row in rows],
                dtype=float,
            )
            frame_counts = {
                int(row["frames_averaged"])
                for row in rows
                if row["frames_averaged"]
            }
            window_sizes = {
                int(row["average_window_frames"])
                for row in rows
                if row["average_window_frames"]
            }
            last_frame_ids = {
                int(row["last_frame_id"])
                for row in rows
                if row["last_frame_id"]
            }
            baseline_frame_ids = {
                int(row["baseline_frame_id"])
                for row in rows
                if row["baseline_frame_id"]
            }
            if (
                len(time_s) != len(mean_r_v)
                or not len(time_s)
                or len(frame_counts) != 1
                or len(window_sizes) != 1
                or len(last_frame_ids) != 1
                or len(baseline_frame_ids) != 1
                or not np.all(np.isfinite(time_s))
                or not np.all(np.isfinite(mean_r_v))
                or np.any(np.diff(time_s) <= 0)
            ):
                raise ValueError("Saved average trace is malformed.")
            frame_count = frame_counts.pop()
            window_size = window_sizes.pop()
            last_frame_id = last_frame_ids.pop()
            baseline_frame_id = baseline_frame_ids.pop()
            if not 1 <= frame_count <= MAX_AVERAGE_FRAMES:
                raise ValueError("Saved average frame count is invalid.")
            if not 1 <= window_size <= MAX_AVERAGE_FRAMES:
                raise ValueError("Saved average window size is invalid.")
            if last_frame_id < 0 or baseline_frame_id < 0:
                raise ValueError("Saved average frame IDs are invalid.")
            average.window_size = window_size
            average.remember_snapshot(
                time_s,
                mean_r_v,
                frame_count,
                last_frame_id,
                baseline_frame_id,
            )
            return average
        if fieldnames == LEGACY_AVERAGE_CSV_FIELDS:
            return _average_from_legacy_rows(rows)
        if fieldnames in (AVERAGE_CSV_FIELDS, CURRENT_AVERAGE_CSV_FIELDS):
            return _average_from_current_rows(rows)
        if fieldnames == TRANSITIONAL_CSV_FIELDS:
            return _load_transitional_csv_rows(rows)
        raise ValueError(f"Unexpected columns in daily result file: {fieldnames}")
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Could not load daily harmonic data: {exc}") from exc


def load_daily_frames(path: Path) -> Dict[int, StoredFrame]:
    if not path.exists() or path.stat().st_size == 0:
        return {}

    with path.open(newline="", encoding="utf-8") as csv_file:
        reader = csv.DictReader(csv_file)
        if reader.fieldnames not in (MINIMAL_FRAME_CSV_FIELDS, LEGACY_FRAME_CSV_FIELDS):
            raise ValueError(f"Unexpected columns in frame file: {reader.fieldnames}")
        frame_fields = reader.fieldnames
        rows = list(reader)

    frames: Dict[int, List[Dict[str, str]]] = {}
    for row in rows:
        if None in row or any(row.get(field) is None for field in frame_fields):
            raise ValueError("Frame CSV contains a malformed row.")
        frame_id = int(row["frame_id"])
        frames.setdefault(frame_id, []).append(row)
    return {
        frame_id: _stored_frame_from_rows(frame_rows)
        for frame_id, frame_rows in frames.items()
    }


def load_daily_frame_history(
    path: Path,
    average: RunningAverage,
) -> FrameHistory:
    history = FrameHistory(
        latest_frame=None,
        total_acquisition_seconds=0.0,
        frame_count=0,
        acquisition_times=[],
    )
    if not path.exists() or path.stat().st_size == 0:
        average.restore_saved_snapshot_as_seed()
        return history

    _trim_frame_csv_to_latest(path)
    frames = load_daily_frames(path)
    ordered_frames = [frames[frame_id] for frame_id in sorted(frames)]
    if not ordered_frames:
        average.restore_saved_snapshot_as_seed()
        return history

    history.latest_frame = ordered_frames[-1]
    history.frame_count = len(ordered_frames)
    history.total_acquisition_seconds = sum(
        stored.frame.acquisition_seconds for stored in ordered_frames
    )
    history.acquisition_times = [
        stored.frame.acquisition_seconds for stored in ordered_frames
    ]

    has_seed = average.seed_frame_id is not None
    first_frame_id = ordered_frames[0].frame_id
    if (
        average._saved_mean_r_v is not None
        and ordered_frames[-1].frame_id < average._saved_last_frame_id
    ):
        average.restore_saved_snapshot_as_seed()
        replay_frames = [
            stored
            for stored in ordered_frames
            if stored.frame_id > average.last_frame_id
        ]
    elif (
        average._saved_mean_r_v is not None
        and len(ordered_frames) < average._saved_frame_count
        and ordered_frames[-1].frame_id == average._saved_last_frame_id
    ):
        average.restore_saved_snapshot_as_seed()
        replay_frames = []
    elif len(ordered_frames) == MAX_AVERAGE_FRAMES:
        average.reset_for_frame_replay(first_frame_id=first_frame_id)
        replay_frames = ordered_frames
    elif (
        has_seed
        and first_frame_id == average.baseline_frame_id + 1
        and ordered_frames[-1].frame_id >= average._saved_last_frame_id
    ):
        average.reset_for_frame_replay(preserve_seed=True)
        replay_frames = ordered_frames
    elif (
        not has_seed
        and first_frame_id == average.baseline_frame_id + 1
        and ordered_frames[-1].frame_id >= average._saved_last_frame_id
    ):
        average.reset_for_frame_replay(first_frame_id=first_frame_id)
        replay_frames = ordered_frames
    elif average._saved_mean_r_v is not None:
        average.restore_saved_snapshot_as_seed()
        replay_frames = [
            stored
            for stored in ordered_frames
            if stored.frame_id > average.last_frame_id
        ]
    else:
        average.reset_for_frame_replay(first_frame_id=first_frame_id)
        replay_frames = ordered_frames

    for stored_frame in replay_frames:
        average.add(stored_frame.frame, stored_frame.frame_id)

    return history


def _frame_csv_rows(stored_frame: StoredFrame) -> List[List[float | int | str]]:
    return [
        [
            stored_frame.frame_id,
            stored_frame.captured_at,
            index,
            float(sample_time),
            float(stored_frame.frame.r_v[index]),
        ]
        for index, sample_time in enumerate(stored_frame.frame.time_s)
    ]


def _append_stored_frame(path: Path, stored_frame: StoredFrame) -> None:
    _append_frame_csv(path, stored_frame)
    _trim_frame_csv_to_latest(path)


def _append_frame_csv(path: Path, stored_frame: StoredFrame) -> None:
    existing_fields = None
    if path.exists() and path.stat().st_size:
        with path.open(newline="", encoding="utf-8") as csv_file:
            existing_fields = csv.DictReader(csv_file).fieldnames

    if existing_fields not in (None, MINIMAL_FRAME_CSV_FIELDS):
        raise ValueError(f"Unexpected columns in frame file: {existing_fields}")

    with path.open("a", newline="", encoding="utf-8") as csv_file:
        writer = csv.writer(csv_file)
        if existing_fields is None:
            writer.writerow(MINIMAL_FRAME_CSV_FIELDS)
        writer.writerows(_frame_csv_rows(stored_frame))
        csv_file.flush()
        os.fsync(csv_file.fileno())


def _trim_frame_csv_to_latest(path: Path) -> None:
    if not path.exists() or path.stat().st_size == 0:
        return

    latest_frames = deque(maxlen=MAX_AVERAGE_FRAMES)
    current_frame_id: Optional[int] = None
    current_rows: List[Dict[str, str]] = []
    frames_seen = 0
    with path.open(newline="", encoding="utf-8") as csv_file:
        reader = csv.DictReader(csv_file)
        if reader.fieldnames not in (MINIMAL_FRAME_CSV_FIELDS, LEGACY_FRAME_CSV_FIELDS):
            raise ValueError(f"Unexpected columns in frame file: {reader.fieldnames}")
        frame_fields = reader.fieldnames
        for row in reader:
            if None in row or any(row.get(field) is None for field in frame_fields):
                raise ValueError("Frame CSV contains a malformed row.")
            frame_id = int(row["frame_id"])
            if current_frame_id is None:
                current_frame_id = frame_id
            elif frame_id != current_frame_id:
                if frame_id <= current_frame_id:
                    raise ValueError("Frame IDs must increase in the frame CSV.")
                latest_frames.append(current_rows)
                frames_seen += 1
                current_frame_id = frame_id
                current_rows = []
            current_rows.append(row)

    if current_frame_id is not None:
        latest_frames.append(current_rows)
        frames_seen += 1
    if frames_seen <= MAX_AVERAGE_FRAMES:
        return

    temporary_path = path.with_suffix(".csv.tmp")
    with temporary_path.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.writer(csv_file)
        writer.writerow(MINIMAL_FRAME_CSV_FIELDS)
        for frame_rows in latest_frames:
            writer.writerows(
                [
                    [
                        row["frame_id"],
                        row["captured_at"],
                        row["sample_index"],
                        row["time_s"],
                        row["voltage_v"] if "voltage_v" in row else row["r_v"],
                    ]
                    for row in frame_rows
                ]
            )
        csv_file.flush()
        os.fsync(csv_file.fileno())
    temporary_path.replace(path)


def append_daily_frame(path: Path, frame: HarmonicFrame, frame_id: int) -> None:
    stored_frame = StoredFrame(
        frame_id=frame_id,
        captured_at=datetime.now().astimezone().isoformat(timespec="microseconds"),
        frame=frame,
    )
    _append_stored_frame(path, stored_frame)


def _save_daily_average(path: Path, average: RunningAverage) -> None:
    if average.time_s is None or average.mean_r_v is None:
        return
    if len(average.time_s) != len(average.mean_r_v):
        raise ValueError("Average time and voltage arrays must have matching lengths.")

    temporary_path = path.with_suffix(".csv.tmp")
    with temporary_path.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.writer(csv_file)
        writer.writerow(MINIMAL_AVERAGE_CSV_FIELDS)
        for index, sample_time in enumerate(average.time_s):
            writer.writerow(
                [
                    float(sample_time),
                    float(average.mean_r_v[index]),
                    average.frame_count if index == 0 else "",
                    average.window_size if index == 0 else "",
                    average.last_frame_id if index == 0 else "",
                    average.baseline_frame_id if index == 0 else "",
                ]
            )
        csv_file.flush()
        os.fsync(csv_file.fileno())
    temporary_path.replace(path)


def _migrate_transitional_average_file(
    average_path: Path,
    frame_path: Path,
    average: RunningAverage,
) -> bool:
    if not average_path.exists():
        return False
    with average_path.open(newline="", encoding="utf-8") as csv_file:
        reader = csv.DictReader(csv_file)
        if reader.fieldnames != TRANSITIONAL_CSV_FIELDS:
            return False
        rows = list(reader)

    frames: Dict[int, List[Dict[str, str]]] = {}
    for row in rows:
        if row["record_type"] == "frame":
            frame_id = int(row["frame_id"])
            frames.setdefault(frame_id, []).append(row)

    saved_frames = load_daily_frames(frame_path)
    for frame_id, frame_rows in frames.items():
        stored_frame = _stored_frame_from_rows(frame_rows)
        saved_frame = saved_frames.get(frame_id)
        if saved_frame is not None:
            if (
                saved_frame.captured_at != stored_frame.captured_at
                or saved_frame.frame.acquisition_seconds
                != stored_frame.frame.acquisition_seconds
                or not np.array_equal(
                    saved_frame.frame.time_s,
                    stored_frame.frame.time_s,
                )
                or not np.array_equal(saved_frame.frame.r_v, stored_frame.frame.r_v)
            ):
                raise ValueError(f"Conflicting data for frame {frame_id}.")
            continue
        _append_frame_csv(frame_path, stored_frame)

    _trim_frame_csv_to_latest(frame_path)
    _save_daily_average(average_path, average)
    return True


def build_settings_text() -> str:
    first_harmonic_hz = HARMONICS[0][1]
    second_harmonic_hz = HARMONICS[1][1]
    return (
        f"Lock-In: Polar {LOCKIN_MAIN_OUTPUT}, {POLAR_RANGE}, "
        f"{LOCKIN_FILTER_HZ:g} Hz LPF / {LOCKIN_FILTER_SLOPE}/oct, "
        f"{LOCKIN_MAIN_GAIN_DB:+g} dB; input {INPUT_COUPLING}, "
        f"{INPUT_IMPEDANCE}, {INPUT_ATTENUATION}; LO: {first_harmonic_hz / 1000:g} "
        f"and {second_harmonic_hz / 1000:g} kHz"
        f"\nExternal waveform generator -> Input1; monitor Input1 and MainOutput. "
        f"Average window: 1-{MAX_AVERAGE_FRAMES} latest frames per signal."
    )


class HarmonicPlot(tk.Canvas):
    def __init__(
        self,
        master: tk.Misc,
        title: str,
        trace_color: str,
        y_axis_label: str = "R (V)",
    ) -> None:
        super().__init__(master, background="#101820", highlightthickness=0)
        self.title = title
        self.trace_color = trace_color
        self.y_axis_label = y_axis_label
        self.time_s: Optional[np.ndarray] = None
        self.r_v: Optional[np.ndarray] = None
        self.info_text = "Waiting for acquisition..."
        self.bind("<Configure>", self._on_configure)

    def _on_configure(self, event: tk.Event) -> None:
        if event.width > 0 and event.height > 0:
            self.redraw()

    def update_average(self, average: RunningAverage) -> None:
        self.time_s = average.time_s
        self.r_v = average.mean_r_v
        self.info_text = (
            f"Frames averaged: {average.frame_count}/{average.window_size}"
        )
        self.redraw()

    def update_live_frame(self, frame: HarmonicFrame, frame_id: int) -> None:
        self.time_s = frame.time_s
        self.r_v = frame.r_v
        if self.y_axis_label == "Input1 (V)":
            self.info_text = (
                f"Latest frame: {frame_id} | "
                f"Vpp: {np.ptp(frame.r_v):.6g} V"
            )
        else:
            self.info_text = f"Latest frame: {frame_id}"
        self.redraw()

    def redraw(self) -> None:
        self.delete("all")
        width = max(self.winfo_width(), 320)
        height = max(self.winfo_height(), 240)
        left, right, top, bottom = 62, width - 18, 54, height - 46

        self.create_text(
            width / 2,
            20,
            text=self.title,
            fill="#f3f6f8",
            font=("Segoe UI", 13, "bold"),
        )
        self.create_text(
            width / 2,
            40,
            text=self.info_text,
            fill="#b9c5ce",
            font=("Segoe UI", 9),
        )

        for index in range(5):
            fraction = index / 4
            x = left + fraction * (right - left)
            y = top + fraction * (bottom - top)
            self.create_line(x, top, x, bottom, fill="#293944")
            self.create_line(left, y, right, y, fill="#293944")
            self.create_text(
                x,
                bottom + 16,
                text=f"{(fraction - 0.5) * CAPTURE_SPAN_S * 1000:.0f}",
                fill="#b9c5ce",
                font=("Segoe UI", 8),
            )

        self.create_line(left, top, left, bottom, fill="#9eacb6")
        self.create_line(left, bottom, right, bottom, fill="#9eacb6")
        self.create_text(
            14,
            (top + bottom) / 2,
            text=self.y_axis_label,
            angle=90,
            fill="#d6e0e6",
            font=("Segoe UI", 9),
        )
        self.create_text(
            (left + right) / 2,
            height - 12,
            text="Time from trigger (ms)",
            fill="#d6e0e6",
            font=("Segoe UI", 9),
        )

        if self.time_s is None or self.r_v is None or not len(self.r_v):
            self.create_text(
                (left + right) / 2,
                (top + bottom) / 2,
                text="Waiting for acquisition...",
                fill="#b9c5ce",
            )
            return

        value_min = min(float(np.min(self.r_v)), 0.0)
        value_max = max(float(np.max(self.r_v)), 0.0)
        value_span = max(value_max - value_min, 1e-6)
        y_min = value_min - 0.1 * value_span
        y_max = value_max + 0.1 * value_span
        for index in range(5):
            fraction = index / 4
            y = bottom - fraction * (bottom - top)
            self.create_text(
                left - 8,
                y,
                text=f"{y_min + fraction * (y_max - y_min):.3g}",
                anchor="e",
                fill="#b9c5ce",
                font=("Segoe UI", 8),
            )

        points = []
        time_min = -CAPTURE_SPAN_S / 2.0
        time_max = CAPTURE_SPAN_S / 2.0
        for sample_time, value in zip(self.time_s, self.r_v):
            x = left + (sample_time - time_min) / (time_max - time_min) * (right - left)
            y = bottom - (value - y_min) / (y_max - y_min) * (bottom - top)
            points.extend((x, y))
        if len(points) >= 4:
            self.create_line(*points, fill=self.trace_color, width=2)


class LockInHarmonicsApp:
    def __init__(
        self,
        root: tk.Tk,
        ip_address: Optional[str] = None,
        average_window: int = MAX_AVERAGE_FRAMES,
        output_root: Optional[Path] = None,
    ) -> None:
        self.root = root
        self.root.title("Moku:Go Lock-In Harmonics")
        self.root.geometry("1560x900")
        self.root.minsize(1200, 720)
        self.events: "queue.Queue[WorkerEvent]" = queue.Queue()
        self.stop_event: Optional[threading.Event] = None
        self.worker: Optional[threading.Thread] = None
        self.output_files: Dict[str, Dict[str, Path]] = {}
        self.averages = {label: RunningAverage() for label in SIGNALS}
        self.average_plots: Dict[str, HarmonicPlot] = {}
        self.live_plots: Dict[str, HarmonicPlot] = {}
        self.average_window_size = tk.IntVar(value=average_window)
        self.average_window_label = tk.StringVar()
        self.status = tk.StringVar(value="Ready")
        self.closing = False
        self.save_error: Optional[str] = None
        self.initial_ip_address = ip_address or os.getenv("MOKU_IP", "")
        self.output_root = output_root or (
            Path(__file__).resolve().parent.parent / "work results" / "lockin_only"
        )

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._close)
        self.root.after(100, self._poll_events)

    def _build_ui(self) -> None:
        self.root.configure(background="#e9eef2")
        container = ttk.Frame(self.root, padding=12)
        container.pack(fill="both", expand=True)

        header = ttk.Frame(container)
        header.pack(fill="x", pady=(0, 8))
        ttk.Label(
            header,
            text="Moku:Go Lock-In Harmonic Acquisition",
            font=("Segoe UI", 17, "bold"),
        ).pack(side="left", anchor="w")
        trace_colors = {
            "Input1": "#81C784",
            "1st harmonic": "#4FC3F7",
            "2nd harmonic": "#FFB74D",
        }

        average_controls = ttk.Frame(container)
        average_controls.pack(fill="x", pady=(0, 6))
        ttk.Label(
            average_controls,
            text="Frames to average:",
            font=("Segoe UI", 10, "bold"),
        ).pack(side="left", padx=(0, 8))
        self.average_window_scale = tk.Scale(
            average_controls,
            from_=1,
            to=MAX_AVERAGE_FRAMES,
            orient="horizontal",
            resolution=1,
            showvalue=True,
            variable=self.average_window_size,
            length=260,
            command=self._on_average_window_changed,
            background="#e9eef2",
            highlightthickness=0,
            bd=0,
        )
        self.average_window_scale.pack(side="left")
        self.average_window_scale.bind(
            "<ButtonRelease-1>",
            self._save_average_window,
        )
        ttk.Label(
            average_controls,
            textvariable=self.average_window_label,
        ).pack(side="left", padx=(10, 0))
        self._on_average_window_changed(str(self.average_window_size.get()))

        connection = ttk.Frame(container)
        connection.pack(fill="x", pady=(0, 8))
        ttk.Label(connection, text="Moku IP:").pack(side="left")
        self.ip_address = tk.StringVar(value=self.initial_ip_address)
        ttk.Entry(connection, textvariable=self.ip_address, width=20).pack(
            side="left", padx=(6, 14)
        )
        self.start_button = ttk.Button(
            connection,
            text="Start acquisition",
            command=self._start,
        )
        self.start_button.pack(side="left", padx=(0, 6))
        self.stop_button = ttk.Button(
            connection,
            text="Stop",
            command=self._stop,
            state="disabled",
        )
        self.stop_button.pack(side="left")
        ttk.Label(connection, textvariable=self.status).pack(
            side="right",
            padx=(12, 0),
        )

        ttk.Label(
            container,
            text=build_settings_text(),
            wraplength=1050,
            justify="left",
        ).pack(anchor="w", pady=(0, 8))

        plots_frame = ttk.Frame(container)
        plots_frame.pack(fill="both", expand=True)
        for index, label in enumerate(SIGNALS):
            if label == "Input1":
                panel_title = "Input1 | External waveform"
                y_axis_label = "Input1 (V)"
            else:
                frequency_hz = dict(HARMONICS)[label]
                panel_title = f"{label} | LO = {frequency_hz / 1000:.0f} kHz"
                y_axis_label = "R (V)"
            harmonic_panel = ttk.LabelFrame(
                plots_frame,
                text=panel_title,
                padding=6,
            )
            harmonic_panel.grid(row=0, column=index, sticky="nsew", padx=5)
            average_plot = HarmonicPlot(
                harmonic_panel,
                "Running average",
                trace_colors[label],
                y_axis_label,
            )
            average_plot.grid(row=0, column=0, sticky="nsew", pady=(0, 5))
            live_plot = HarmonicPlot(
                harmonic_panel,
                "Latest frame",
                trace_colors[label],
                y_axis_label,
            )
            live_plot.grid(row=1, column=0, sticky="nsew")
            self.average_plots[label] = average_plot
            self.live_plots[label] = live_plot
            harmonic_panel.columnconfigure(0, weight=1)
            harmonic_panel.rowconfigure(0, weight=1)
            harmonic_panel.rowconfigure(1, weight=1)
        for index in range(len(SIGNALS)):
            plots_frame.columnconfigure(index, weight=1)
        plots_frame.rowconfigure(0, weight=1)

    def _on_average_window_changed(self, value: str) -> None:
        window_size = int(round(float(value)))
        self.average_window_size.set(window_size)
        self.average_window_label.set(
            f"Using the latest {window_size} frame(s) per signal"
        )
        for label, average in self.averages.items():
            average.set_window_size(window_size)
            plot = self.average_plots.get(label)
            if plot is not None:
                plot.update_average(average)

    def _save_average_window(self, event: tk.Event) -> None:
        if event.widget is not self.average_window_scale:
            return
        for label, average in self.averages.items():
            try:
                output_files = self.output_files.get(label)
                if output_files is not None:
                    _save_daily_average(output_files["average"], average)
            except (OSError, ValueError) as exc:
                self.save_error = str(exc)
                self._stop()
                messagebox.showerror("Could not save average window", self.save_error)
                return

    def _start(self) -> None:
        if self.worker is not None and self.worker.is_alive():
            return
        address = self.ip_address.get().strip()
        if not address:
            messagebox.showerror("Missing Moku IP", "Enter a valid Moku IP address.")
            return

        date_directory = (
            self.output_root / datetime.now().strftime("%Y-%m-%d")
        )
        try:
            date_directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            messagebox.showerror("Could not create output directory", str(exc))
            return

        try:
            output_files = {
                label: {
                    kind: date_directory / filename
                    for kind, filename in file_names.items()
                }
                for label, file_names in HARMONIC_CSV_FILENAMES.items()
            }
            averages: Dict[str, RunningAverage] = {}
            frame_histories: Dict[str, FrameHistory] = {}
            window_size = self.average_window_size.get()
            for index, (label, paths) in enumerate(output_files.items()):
                average = load_daily_average(paths["average"])
                if index == 0:
                    if paths["average"].exists() and paths["average"].stat().st_size:
                        window_size = average.window_size
                    else:
                        average.set_window_size(window_size)
                else:
                    average.set_window_size(window_size)
                history = load_daily_frame_history(paths["frames"], average)
                averages[label] = average
                frame_histories[label] = history
        except (OSError, ValueError) as exc:
            messagebox.showerror("Could not prepare daily results", str(exc))
            return
        self.averages = averages
        self.average_window_size.set(window_size)
        self._on_average_window_changed(str(window_size))
        self.output_files = output_files
        self.save_error = None
        for label, average in self.averages.items():
            latest_frame = frame_histories[label].latest_frame

            def refresh_plots() -> None:
                self.average_plots[label].update_average(average)
                if latest_frame is not None:
                    self.live_plots[label].update_live_frame(
                        latest_frame.frame,
                        latest_frame.frame_id,
                    )

            refresh_plots()

        self.stop_event = threading.Event()
        self.worker = threading.Thread(
            target=_run_acquisition,
            args=(address, self.stop_event, self.events),
            daemon=True,
        )
        self.worker.start()
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.status.set("Connecting to Lock-In; external signal expected on Input1.")

    def _stop(self) -> None:
        if self.stop_event is not None:
            self.stop_event.set()
            self.stop_button.configure(state="disabled")
            self.status.set("Stopping after the current acquisition frame...")

    def _poll_events(self) -> None:
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break

            if isinstance(event, AcquisitionReady):
                self.status.set(
                    f"Acquiring external Input1 with "
                    f"{event.filter_corner_hz:.1f} Hz LPF."
                )
            elif isinstance(event, TriggerCalibrated):
                self.status.set(
                    f"{event.label} trigger calibrated at first-frame max "
                    f"{event.peak_v:.6g} V."
                )
            elif isinstance(event, FrameAcquired):
                average = self.averages[event.label]
                frame_id = average.last_frame_id + 1
                average.add(event.frame, frame_id)
                self.average_plots[event.label].update_average(average)
                self.live_plots[event.label].update_live_frame(event.frame, frame_id)
                output_files = self.output_files.get(event.label)
                if output_files is None:
                    self.save_error = f"No output files configured for {event.label}."
                    self._stop()
                elif self.save_error is None:
                    try:
                        append_daily_frame(
                            output_files["frames"],
                            event.frame,
                            frame_id,
                        )
                        _save_daily_average(
                            output_files["average"],
                            average,
                        )
                    except (OSError, ValueError) as exc:
                        self.save_error = str(exc)
                        self._stop()
                        messagebox.showerror(
                            "Could not save frame and average CSVs",
                            self.save_error,
                        )
                if self.save_error is None:
                    self.status.set(
                        f"{event.label}: frame {frame_id} saved; "
                        f"{average.frame_count}/{average.window_size} "
                        "frame(s) averaged."
                    )
                else:
                    self.status.set(
                        f"Saving failed; stopping acquisition. {self.save_error}"
                    )
            elif isinstance(event, AcquisitionFailed):
                self.status.set(f"Acquisition failed: {event.message}")
                messagebox.showerror("Lock-In acquisition failed", event.message)
                self._worker_finished()
            elif isinstance(event, AcquisitionStopped):
                self.status.set("Stopped; Moku ownership released.")
                self._worker_finished()

        if self.worker is not None and not self.worker.is_alive():
            self._worker_finished()
        if self.closing and (self.worker is None or not self.worker.is_alive()):
            self.root.destroy()
            return
        self.root.after(100, self._poll_events)

    def _worker_finished(self) -> None:
        self.start_button.configure(state="normal")
        self.stop_button.configure(state="disabled")
        self.stop_event = None
        self.worker = None

    def _close(self) -> None:
        if self.worker is not None and self.worker.is_alive():
            self.closing = True
            self._stop()
        else:
            self.root.destroy()


def main(
    ip_address: Optional[str] = None,
    average_window: int = MAX_AVERAGE_FRAMES,
    output_root: Optional[Path] = None,
) -> None:
    root = tk.Tk()
    LockInHarmonicsApp(
        root,
        ip_address=ip_address,
        average_window=average_window,
        output_root=output_root,
    )
    root.mainloop()


if __name__ == "__main__":
    main()
