"""GUI-first Lock-In capture enforcing the universal lockin_only multi-CSV format."""

import argparse
import csv
import json
import os
import shutil
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence, Tuple, TypeVar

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
CAPTURE_SPAN_S = 0.01
CAPTURE_SPAN_MS = CAPTURE_SPAN_S * 1000.0 
SAMPLE_COUNT = 1024
MAX_AVERAGE_FRAMES = 100
MAX_WINDOW_FRAMES = 100
MAX_SAVED_TIMESTAMP_FOLDERS = 100
DEFAULT_WINDOW_WRITE_EVERY = 10
UI_TICK_MS = 33
SMOOTH_TRANSITION_ALPHA = 0.32
PAN_DRAW_INTERVAL_S = 0.016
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
SUMMARY_FIELDS = [
    "task_id",
    "status",
    "completed_cycles",
    "kept_timestamp_folders",
    "avg_input_acq_s",
    "avg_1f_acq_s",
    "avg_2f_acq_s",
    "latest_harmonic",
    "latest_frame_acq_s",
    "total_elapsed_s",
    "details",
]
T = TypeVar("T")


def universal_lockin_only_root(output_root: Path) -> Path:
    """Ensure the universal lockin_only folder is always the capture root."""
    resolved = Path(output_root)
    if resolved.name == "lockin_only":
        return resolved
    return resolved / "lockin_only"


def _format_avg_timing_label(snap: Dict[str, Any]) -> str:
    def _ms(key: str) -> str:
        val = snap.get(key)
        return f"{val * 1000:.1f} ms" if val is not None else "--"

    latest_h = snap.get("latest_harmonic") or "--"
    return (
        f"Avg Acq — IN: {_ms('avg_input_s')}  |  "
        f"1f: {_ms('avg_1f_s')}  |  "
        f"2f: {_ms('avg_2f_s')}  |  "
        f"Latest ({latest_h}): {_ms('latest_frame_s')}"
    )


def _format_freq_label(freq_hz: float) -> str:
    if freq_hz >= 1_000.0:
        return f"{freq_hz / 1_000.0:.2f} kHz"
    return f"{freq_hz:.1f} Hz"


def _compute_peak_stats_mv(
    t_ms: np.ndarray, y_mv: Optional[np.ndarray]
) -> Tuple[Optional[float], Optional[float]]:
    if y_mv is None or len(y_mv) == 0 or len(t_ms) != len(y_mv):
        return None, None
    abs_idx = int(np.argmax(np.abs(y_mv)))
    return float(y_mv[abs_idx]), float(t_ms[abs_idx])


class AcquisitionTimingTracker:
    """Thread-safe tracker for 1f/2f/input average and latest acquisition timings."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sums: Dict[str, float] = {"input": 0.0, "1f": 0.0, "2f": 0.0}
        self._counts: Dict[str, int] = {"input": 0, "1f": 0, "2f": 0}
        self._latest_seconds: Dict[str, Optional[float]] = {
            "input": None,
            "1f": None,
            "2f": None,
        }
        self._latest_harmonic: str = ""
        self._latest_cycle: int = 0
        self._latest_frame_seconds: Optional[float] = None

    def reset(self) -> None:
        with self._lock:
            self._sums = {"input": 0.0, "1f": 0.0, "2f": 0.0}
            self._counts = {"input": 0, "1f": 0, "2f": 0}
            self._latest_seconds = {"input": None, "1f": None, "2f": None}
            self._latest_harmonic = ""
            self._latest_cycle = 0
            self._latest_frame_seconds = None

    def record(self, harmonic: str, duration_seconds: float, cycle_id: int = 0) -> None:
        with self._lock:
            key = harmonic if harmonic in self._sums else "input"
            self._sums[key] += duration_seconds
            self._counts[key] += 1
            self._latest_seconds[key] = duration_seconds
            self._latest_harmonic = harmonic
            self._latest_cycle = cycle_id
            self._latest_frame_seconds = duration_seconds

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            avgs = {
                k: (self._sums[k] / self._counts[k]) if self._counts[k] else None
                for k in ("input", "1f", "2f")
            }
            return {
                "avg_input_s": avgs["input"],
                "avg_1f_s": avgs["1f"],
                "avg_2f_s": avgs["2f"],
                "latest_input_s": self._latest_seconds["input"],
                "latest_1f_s": self._latest_seconds["1f"],
                "latest_2f_s": self._latest_seconds["2f"],
                "latest_harmonic": self._latest_harmonic,
                "latest_cycle": self._latest_cycle,
                "latest_frame_s": self._latest_frame_seconds,
            }

    def format_top_right_hud(self) -> str:
        return _format_avg_timing_label(self.snapshot())


LATEST_TIMING_TRACKER = AcquisitionTimingTracker()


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

    @property
    def elapsed_seconds(self) -> float:
        return time.perf_counter() - self._started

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
                f"{self.elapsed_seconds:.9f}",
                stage,
                f"{duration_seconds:.9f}",
                harmonic,
                frame_id,
                status,
                details,
            ]
        )
        self._file.flush()

    def finish(self, status: str, details: str = "") -> float:
        total_s = self.elapsed_seconds
        self.record("task_total", total_s, status=status, details=details)
        self._file.flush()
        os.fsync(self._file.fileno())
        self._file.close()
        return total_s


def _write_timing_reports(
    output_root: Path,
    task_id: str,
    status: str,
    completed_cycles: int,
    kept_folders: int,
    total_elapsed_s: float,
    details: str,
    tracker: AcquisitionTimingTracker = LATEST_TIMING_TRACKER,
) -> None:
    snap = tracker.snapshot()
    payload = {
        "task_id": task_id,
        "generated_at": datetime.now().astimezone().isoformat(timespec="microseconds"),
        "status": status,
        "completed_cycles": completed_cycles,
        "kept_timestamp_folders": kept_folders,
        "max_timestamp_folders": MAX_SAVED_TIMESTAMP_FOLDERS,
        "avg_input_acq_s": snap["avg_input_s"],
        "avg_1f_acq_s": snap["avg_1f_s"],
        "avg_2f_acq_s": snap["avg_2f_s"],
        "latest_harmonic": snap["latest_harmonic"],
        "latest_frame_acq_s": snap["latest_frame_s"],
        "total_elapsed_s": total_elapsed_s,
        "details": details,
    }
    json_path = output_root / "timing_summary.json"
    json_tmp = json_path.with_suffix(".json.tmp")
    json_tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    json_tmp.replace(json_path)

    csv_path = output_root / "timing_summary.csv"
    write_header = not csv_path.exists() or csv_path.stat().st_size == 0
    with csv_path.open("a", newline="", encoding="utf-8") as csv_file:
        writer = csv.writer(csv_file)
        if write_header:
            writer.writerow(SUMMARY_FIELDS)
        writer.writerow(
            [
                task_id,
                status,
                completed_cycles,
                kept_folders,
                "" if snap["avg_input_s"] is None else f"{snap['avg_input_s']:.9f}",
                "" if snap["avg_1f_s"] is None else f"{snap['avg_1f_s']:.9f}",
                "" if snap["avg_2f_s"] is None else f"{snap['avg_2f_s']:.9f}",
                snap["latest_harmonic"],
                "" if snap["latest_frame_s"] is None else f"{snap['latest_frame_s']:.9f}",
                f"{total_elapsed_s:.9f}",
                details,
            ]
        )
        csv_file.flush()


def _timebase_matches(
    time_s: np.ndarray, expected_span_s: float, rel_tol: float = 0.15
) -> bool:
    """Return True if a frame's time span matches the expected capture span."""
    if len(time_s) < 2 or expected_span_s <= 0:
        return False
    span = float(time_s[-1] - time_s[0])
    return span > 0 and abs(span - expected_span_s) / expected_span_s <= rel_tol


class RollingTraceAverage:
    def __init__(self, window_size: int) -> None:
        if not 1 <= window_size <= MAX_AVERAGE_FRAMES:
            raise ValueError(
                f"Average window must be between 1 and {MAX_AVERAGE_FRAMES}."
            )
        self.window_size = window_size
        self.time_s: Optional[np.ndarray] = None
        self.frames: Deque[np.ndarray] = deque(maxlen=window_size)

    def reset(self) -> None:
        self.time_s = None
        self.frames.clear()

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
            ref_span = float(self.time_s[-1] - self.time_s[0])
            if not _timebase_matches(time_s, ref_span) or (
                abs(float(time_s[0] - self.time_s[0])) > 0.15 * ref_span
            ):
                # Timebase changed (e.g., CAPTURE_SPAN_S updated); reset rather than clamping.
                self.time_s = time_s.copy()
                self.frames.clear()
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


def _load_existing_timestamp_folders(output_root: Path) -> Deque[Path]:
    if not output_root.exists():
        return deque()
    folders: List[Path] = []
    for entry in output_root.iterdir():
        if not entry.is_dir():
            continue
        if entry.name == "raw_unaveraged_data":
            continue
        if (entry / "1f_averaged.csv").exists() or (entry / "2f_averaged.csv").exists():
            folders.append(entry)
    folders.sort(key=lambda p: p.name)
    history: Deque[Path] = deque(folders)
    _prune_old_timestamp_folders(history, MAX_SAVED_TIMESTAMP_FOLDERS)
    return history


def _prune_old_timestamp_folders(
    folder_history: Deque[Path],
    max_folders: int = MAX_SAVED_TIMESTAMP_FOLDERS,
) -> None:
    while len(folder_history) > max_folders:
        oldest_folder = folder_history.popleft()
        if oldest_folder.exists():
            shutil.rmtree(oldest_folder, ignore_errors=True)


def _sync_from_existing_raw_window(
    csv_path: Path,
    average: RollingTraceAverage,
    window: RollingUnaveragedWindow,
) -> int:
    """Hydrate rolling average and unaveraged window from prior CSV frames on disk."""
    if not csv_path.exists() or csv_path.stat().st_size == 0:
        return 0

    grouped: Dict[int, List[Tuple[str, str, float, float, float, float]]] = {}
    order: List[int] = []

    with csv_path.open("r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            try:
                fid = int(row["frame_id"])
                captured_at = row.get("captured_at", "")
                harmonic = row.get("harmonic", "")
                freq = float(row.get("lo_frequency_hz", "0") or 0.0)
                acq_s = float(row.get("acquisition_seconds", "0") or 0.0)
                t_val = float(row["time_s"])
                v_val = float(row["voltage_v"])
            except (KeyError, TypeError, ValueError):
                continue
            if fid not in grouped:
                grouped[fid] = []
                order.append(fid)
            grouped[fid].append((captured_at, harmonic, freq, acq_s, t_val, v_val))

    if not order:
        return 0

    keep_ids = order[-window.max_frames :]
    compatible_ids: List[int] = []
    for fid in keep_ids:
        samples = grouped[fid]
        t_arr = np.array([s[4] for s in samples], dtype=float)
        if not _timebase_matches(t_arr, CAPTURE_SPAN_S):
            continue
        captured_at, harmonic, freq, acq_s, _, _ = samples[0]
        v_arr = np.array([s[5] for s in samples], dtype=float)
        window.add(fid, captured_at, harmonic, freq, acq_s, t_arr, v_arr)
        compatible_ids.append(fid)

    for fid in compatible_ids[-average.window_size :]:
        samples = grouped[fid]
        t_arr = np.array([s[4] for s in samples], dtype=float)
        v_arr = np.array([s[5] for s in samples], dtype=float)
        average.add(t_arr, v_arr)

    return max(order)


def _read_two_col_csv(
    path: Path, val_col: str
) -> Tuple[Optional[np.ndarray], Optional[np.ndarray], int]:
    if not path.exists() or path.stat().st_size == 0:
        return None, None, 0
    ts: List[float] = []
    vs: List[float] = []
    frames_avg = 0
    with path.open("r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for idx, row in enumerate(reader):
            try:
                ts.append(float(row["time_s"]))
                vs.append(float(row[val_col]))
                if idx == 0 and row.get("frames_averaged"):
                    frames_avg = int(float(row["frames_averaged"]))
            except (KeyError, TypeError, ValueError):
                continue
    if not ts:
        return None, None, 0
    return np.asarray(ts, dtype=float), np.asarray(vs, dtype=float), frames_avg


def _read_latest_raw_frame(
    path: Path,
) -> Tuple[Optional[np.ndarray], Optional[np.ndarray]]:
    if not path.exists() or path.stat().st_size == 0:
        return None, None
    last_fid: Optional[int] = None
    grouped: Dict[int, List[Tuple[float, float]]] = {}
    with path.open("r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            try:
                fid = int(row["frame_id"])
                t_val = float(row["time_s"])
                v_val = float(row["voltage_v"])
            except (KeyError, TypeError, ValueError):
                continue
            last_fid = fid
            grouped.setdefault(fid, []).append((t_val, v_val))
    if last_fid is None or last_fid not in grouped:
        return None, None
    samples = grouped[last_fid]
    return (
        np.array([s[0] for s in samples], dtype=float),
        np.array([s[1] for s in samples], dtype=float),
    )


def _load_latest_cached_payload(output_root: Path) -> Optional[Dict[str, Any]]:
    """Fallback to previously acquired data on disk when no live frame is available."""
    folders = _load_existing_timestamp_folders(output_root)
    if not folders:
        return None
    latest_dir = folders[-1]
    t_1f, y_1f_avg, f_1f = _read_two_col_csv(
        latest_dir / "1f_averaged.csv", "average_voltage_v"
    )
    t_2f, y_2f_avg, f_2f = _read_two_col_csv(
        latest_dir / "2f_averaged.csv", "average_voltage_v"
    )

    t_in: Optional[np.ndarray] = None
    y_in: Optional[np.ndarray] = None
    in_path = latest_dir / "input.csv"
    if in_path.exists() and in_path.stat().st_size > 0:
        ts, vs = [], []
        with in_path.open("r", newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                try:
                    ts.append(float(row["time_s"]))
                    vs.append(float(row["voltage_v"]))
                except (KeyError, TypeError, ValueError):
                    continue
        if ts:
            t_in = np.asarray(ts, dtype=float)
            y_in = np.asarray(vs, dtype=float)

    raw_dir = output_root / "raw_unaveraged_data"
    t_r1, y_r1 = _read_latest_raw_frame(raw_dir / "1f_100_frames.csv")
    t_r2, y_r2 = _read_latest_raw_frame(raw_dir / "2f_100_frames.csv")

    time_s = t_1f if t_1f is not None else (t_2f if t_2f is not None else t_in)
    if time_s is None:
        return None

    try:
        cycle_num = int(latest_dir.name.split("_")[-1]) if "_" in latest_dir.name else len(folders)
    except ValueError:
        cycle_num = len(folders)

    return {
        "cycle": cycle_num,
        "kept_folders": len(folders),
        "folder": latest_dir.name,
        "time_s": time_s,
        "input_v": y_in,
        "1f_avg_t": t_1f if t_1f is not None else time_s,
        "1f_avg": y_1f_avg,
        "2f_avg_t": t_2f if t_2f is not None else time_s,
        "2f_avg": y_2f_avg,
        "1f_raw_t": t_r1 if t_r1 is not None else time_s,
        "1f_raw": y_r1,
        "2f_raw_t": t_r2 if t_r2 is not None else time_s,
        "2f_raw": y_r2,
        "1f_frames": f_1f,
        "2f_frames": f_2f,
        "1f_freq_hz": SINE_FREQUENCY_HZ,
        "2f_freq_hz": 2.0 * SINE_FREQUENCY_HZ,
        "avg_window": MAX_AVERAGE_FRAMES,
        "source": "cached",
    }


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
        details=f"LO frequency_hz={SINE_FREQUENCY_HZ}; phase_deg={LOCKIN_PHASE_DEG}",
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
        lambda: lockin.set_timebase(0.0, CAPTURE_SPAN_S),
        details=f"start_s=0.0; stop_s={CAPTURE_SPAN_S}; span_s={CAPTURE_SPAN_S}; samples={SAMPLE_COUNT}",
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


def run_capture(
    ip_address: str,
    output_root: Path,
    task_id: str,
    stop_event: threading.Event,
    average_window: int = MAX_AVERAGE_FRAMES,
    max_valid_cycles: Optional[int] = None,
    max_valid_frames: Optional[int] = None,
    window_write_every: int = DEFAULT_WINDOW_WRITE_EVERY,
    timing_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    frame_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> None:
    if max_valid_cycles is not None and max_valid_frames is not None:
        raise ValueError("Specify only one maximum frame count.")
    if max_valid_frames is not None:
        max_valid_cycles = max_valid_frames
    if max_valid_cycles is not None and max_valid_cycles < 1:
        raise ValueError("The maximum frame count must be at least 1.")
    if window_write_every < 1:
        raise ValueError("window_write_every must be at least 1.")

    universal_root = universal_lockin_only_root(output_root)
    effective_window = min(max(1, average_window), MAX_AVERAGE_FRAMES)
    universal_root.mkdir(parents=True, exist_ok=True)
    raw_dir = universal_root / "raw_unaveraged_data"
    raw_dir.mkdir(parents=True, exist_ok=True)

    LATEST_TIMING_TRACKER.reset()
    timing_log = TimingLog(universal_root / "task_timing.csv", task_id)
    lockin: Optional[LockInAmp] = None
    result_status = "stopped"
    result_details = ""

    saved_folders: Deque[Path] = _load_existing_timestamp_folders(universal_root)
    harmonic_averages = {
        "1f": RollingTraceAverage(effective_window),
        "2f": RollingTraceAverage(effective_window),
    }
    unaveraged_windows = {
        "1f": RollingUnaveragedWindow(min(effective_window, MAX_WINDOW_FRAMES)),
        "2f": RollingUnaveragedWindow(min(effective_window, MAX_WINDOW_FRAMES)),
    }
    unaveraged_window_paths = {
        "1f": raw_dir / "1f_100_frames.csv",
        "2f": raw_dir / "2f_100_frames.csv",
    }

    last_1f_id = _sync_from_existing_raw_window(
        unaveraged_window_paths["1f"],
        harmonic_averages["1f"],
        unaveraged_windows["1f"],
    )
    last_2f_id = _sync_from_existing_raw_window(
        unaveraged_window_paths["2f"],
        harmonic_averages["2f"],
        unaveraged_windows["2f"],
    )
    cycle_count = max(last_1f_id, last_2f_id)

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
        LATEST_TIMING_TRACKER.record("input", calibration_duration, cycle_id=cycle_count)
        if timing_callback is not None:
            timing_callback(LATEST_TIMING_TRACKER.snapshot())
        timing_log.record(
            "trigger_calibration_acquisition",
            calibration_duration,
            harmonic="input",
            details="calibration frame is not saved or averaged",
        )
        _, calibration_input, _ = _timed(
            timing_log,
            "validate_trigger_calibration",
            lambda: _validate_monitor_frame(calibration_data),
            harmonic="input",
        )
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

        current_frequency_hz = SINE_FREQUENCY_HZ
        session_cycles = 0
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
                        details=f"LO frequency_hz={frequency_hz}",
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
                LATEST_TIMING_TRACKER.record(
                    harmonic, acquisition_seconds, cycle_id=cycle_count + 1
                )
                if timing_callback is not None:
                    timing_callback(LATEST_TIMING_TRACKER.snapshot())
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
                    details=f"LO frequency_hz={frequency_hz}",
                )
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
            session_cycles += 1
            cycle_dt = datetime.now().astimezone()
            timestamp_dir = _timed(
                timing_log,
                "create_timestamp_folder",
                lambda: create_timestamp_folder(universal_root, cycle_dt),
                frame_id=cycle_count,
            )

            for harmonic, _ in HARMONICS:
                (
                    frequency_hz,
                    acquisition_seconds,
                    captured_at,
                    time_s,
                    _input_v,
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

            if session_cycles % window_write_every == 0:
                _flush_unaveraged_windows(
                    timing_log,
                    unaveraged_windows,
                    unaveraged_window_paths,
                    cycle_count,
                )

            (
                in_freq_hz,
                in_acq_s,
                in_captured_at,
                in_time_s,
                in_values,
                _in_main_v,
            ) = cycle_results["1f"]
            LATEST_TIMING_TRACKER.record("input", in_acq_s, cycle_id=cycle_count)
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

            saved_folders.append(timestamp_dir)
            _prune_old_timestamp_folders(saved_folders, MAX_SAVED_TIMESTAMP_FOLDERS)

            snap = LATEST_TIMING_TRACKER.snapshot()
            if timing_callback is not None:
                timing_callback(snap)
            if frame_callback is not None:
                frame_callback(
                    {
                        "cycle": cycle_count,
                        "kept_folders": len(saved_folders),
                        "folder": timestamp_dir.name,
                        "time_s": cycle_results["1f"][3],
                        "input_v": cycle_results["1f"][4],
                        "1f_avg_t": harmonic_averages["1f"].time_s,
                        "1f_avg": harmonic_averages["1f"].mean,
                        "2f_avg_t": harmonic_averages["2f"].time_s,
                        "2f_avg": harmonic_averages["2f"].mean,
                        "1f_raw_t": cycle_results["1f"][3],
                        "1f_raw": cycle_results["1f"][5],
                        "2f_raw_t": cycle_results["2f"][3],
                        "2f_raw": cycle_results["2f"][5],
                        "1f_frames": harmonic_averages["1f"].frame_count,
                        "2f_frames": harmonic_averages["2f"].frame_count,
                        "1f_freq_hz": cycle_results["1f"][0],
                        "2f_freq_hz": cycle_results["2f"][0],
                        "avg_window": effective_window,
                        "timing": snap,
                        "source": "live",
                    }
                )
            if max_valid_cycles is not None and session_cycles >= max_valid_cycles:
                stop_event.set()
                break
        result_status = "completed"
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
        final_details = result_details or f"valid_cycles={cycle_count}"
        total_elapsed_s = timing_log.finish(result_status, final_details)
        try:
            _write_timing_reports(
                output_root=universal_root,
                task_id=task_id,
                status=result_status,
                completed_cycles=cycle_count,
                kept_folders=len(saved_folders),
                total_elapsed_s=total_elapsed_s,
                details=final_details,
            )
        except Exception:
            pass
    if result_status == "failed":
        raise RuntimeError(result_details)


def launch_gui(
    ip_address: str,
    average_window: int,
    output_root: Path,
    window_write_every: int = DEFAULT_WINDOW_WRITE_EVERY,
) -> None:
    import tkinter as tk
    from tkinter import ttk
    from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
    from matplotlib.figure import Figure

    universal_root = universal_lockin_only_root(output_root)

    root = tk.Tk()
    root.title("Moku Lock-In Capture · lockin_only")
    root.geometry("1280x820")
    root.configure(bg="#0B1120")

    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure("Dark.TFrame", background="#0B1120")
    style.configure("Dark.TLabel", background="#0B1120", foreground="#E2E8F0", font=("Segoe UI", 9))
    style.configure(
        "Dark.TEntry",
        fieldbackground="#111827",
        foreground="#F8FAFC",
        insertcolor="#38BDF8",
        bordercolor="#334155",
        padding=(6, 3),
    )
    style.configure(
        "Dark.TSpinbox",
        fieldbackground="#111827",
        foreground="#F8FAFC",
        arrowcolor="#38BDF8",
        bordercolor="#334155",
        padding=(4, 3),
    )
    style.configure("Badge.TLabel", background="#1E293B", foreground="#38BDF8", padding=(8, 3))
    style.configure("Accent.TButton", background="#0284C7", foreground="#FFFFFF", padding=(10, 4))
    style.map("Accent.TButton", background=[("active", "#0369A1")])
    style.configure("Stop.TButton", background="#B91C1C", foreground="#FFFFFF", padding=(10, 4))
    style.map("Stop.TButton", background=[("active", "#991B1B")])
    style.configure("Tool.TButton", background="#1E293B", foreground="#E2E8F0", padding=(8, 3))
    style.map("Tool.TButton", background=[("active", "#334155")])

    stop_event = threading.Event()
    worker_thread: Optional[threading.Thread] = None
    latest_payload: Dict[str, Any] = _load_latest_cached_payload(universal_root) or {}
    payload_lock = threading.Lock()
    payload_version = 0
    rendered_version = -1

    zoom_state = {"xmin": 0.0, "xmax": CAPTURE_SPAN_MS}
    drag_state: Dict[str, Any] = {
        "active": False,
        "ax": None,
        "anchor_x": None,
        "anchor_xmin": 0.0,
        "anchor_xmax": CAPTURE_SPAN_MS,
        "last_draw_ts": 0.0,
    }
    smooth_buffers: Dict[str, Tuple[np.ndarray, np.ndarray]] = {}
    last_draw_ts = 0.0

    header = ttk.Frame(root, style="Dark.TFrame", padding=(10, 8))
    header.pack(fill=tk.X)

    controls_left = ttk.Frame(header, style="Dark.TFrame")
    controls_left.pack(side=tk.LEFT, fill=tk.X, expand=True)

    ttk.Label(controls_left, text="Moku IP", style="Dark.TLabel").pack(side=tk.LEFT)
    ip_var = tk.StringVar(value=ip_address)
    ttk.Entry(controls_left, textvariable=ip_var, width=16, style="Dark.TEntry").pack(
        side=tk.LEFT, padx=(4, 12)
    )

    ttk.Label(controls_left, text="Avg Window", style="Dark.TLabel").pack(side=tk.LEFT)
    avg_var = tk.IntVar(value=min(max(1, average_window), MAX_AVERAGE_FRAMES))
    ttk.Spinbox(
        controls_left,
        from_=1,
        to=MAX_AVERAGE_FRAMES,
        textvariable=avg_var,
        width=6,
        style="Dark.TSpinbox",
    ).pack(side=tk.LEFT, padx=(4, 12))

    start_btn = ttk.Button(controls_left, text="Start Capture", style="Accent.TButton")
    stop_btn = ttk.Button(controls_left, text="Stop", style="Stop.TButton", state=tk.DISABLED)
    start_btn.pack(side=tk.LEFT, padx=(0, 6))
    stop_btn.pack(side=tk.LEFT, padx=(0, 12))

    zoom_in_btn = ttk.Button(controls_left, text="Zoom In", style="Tool.TButton")
    zoom_out_btn = ttk.Button(controls_left, text="Zoom Out", style="Tool.TButton")
    reset_zoom_btn = ttk.Button(controls_left, text="Reset Zoom", style="Tool.TButton")
    zoom_in_btn.pack(side=tk.LEFT, padx=(0, 4))
    zoom_out_btn.pack(side=tk.LEFT, padx=(0, 4))
    reset_zoom_btn.pack(side=tk.LEFT, padx=(0, 12))

    cycle_badge_var = tk.StringVar(
        value=(
            f"Cycles: {latest_payload.get('cycle', 0)}  |  "
            f"Folders: {latest_payload.get('kept_folders', 0)}/{MAX_SAVED_TIMESTAMP_FOLDERS}"
        )
    )
    ttk.Label(controls_left, textvariable=cycle_badge_var, style="Badge.TLabel").pack(side=tk.LEFT)

    avg_timing_var = tk.StringVar(
        value=_format_avg_timing_label(LATEST_TIMING_TRACKER.snapshot())
    )
    avg_timing_banner = tk.Label(
        header,
        textvariable=avg_timing_var,
        justify=tk.RIGHT,
        font=("Consolas", 9, "bold"),
        bg="#0F172A",
        fg="#38BDF8",
        highlightbackground="#38BDF8",
        highlightthickness=1,
        padx=12,
        pady=6,
    )
    avg_timing_banner.pack(side=tk.RIGHT)

    status_init = (
        f"Showing cached data ({latest_payload.get('folder')}) · Hold & drag to pan · {universal_root}"
        if latest_payload
        else f"Ready · Hold & drag to pan · {universal_root}"
    )
    status_var = tk.StringVar(value=status_init)
    tk.Label(
        root,
        textvariable=status_var,
        anchor="w",
        bg="#111827",
        fg="#94A3B8",
        font=("Consolas", 9),
        padx=12,
        pady=4,
    ).pack(fill=tk.X, padx=10, pady=(0, 6))

    fig = Figure(figsize=(12.2, 6.6), dpi=100, facecolor="#0B1120")
    gs = fig.add_gridspec(3, 2, left=0.08, right=0.98, top=0.94, bottom=0.09, hspace=0.46, wspace=0.18)

    ax_in = fig.add_subplot(gs[0, :], facecolor="#111827")
    ax_1f_avg = fig.add_subplot(gs[1, 0], facecolor="#111827")
    ax_1f_raw = fig.add_subplot(gs[1, 1], facecolor="#111827")
    ax_2f_avg = fig.add_subplot(gs[2, 0], facecolor="#111827")
    ax_2f_raw = fig.add_subplot(gs[2, 1], facecolor="#111827")

    panels_cfg = [
        ("input", "input", "#38BDF8", "Input 1 (mV)", SINE_FREQUENCY_HZ, False, ax_in),
        ("1f_avg", "1f", "#34D399", "1f Avg (mV)", SINE_FREQUENCY_HZ, True, ax_1f_avg),
        ("1f_raw", "1f", "#6EE7B7", "1f Raw (mV)", SINE_FREQUENCY_HZ, False, ax_1f_raw),
        ("2f_avg", "2f", "#FBBF24", "2f Avg (mV)", 2.0 * SINE_FREQUENCY_HZ, True, ax_2f_avg),
        ("2f_raw", "2f", "#FDE68A", "2f Raw (mV)", 2.0 * SINE_FREQUENCY_HZ, False, ax_2f_raw),
    ]

    panel_objs: Dict[str, Dict[str, Any]] = {}
    all_axes: List[Any] = []
    for key, harmonic, color, ylabel, default_freq, show_frames, ax in panels_cfg:
        all_axes.append(ax)
        ax.tick_params(colors="#CBD5E1", labelsize=8.5)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.spines["left"].set_color("#334155")
        ax.spines["bottom"].set_color("#334155")
        ax.grid(True, linestyle="--", linewidth=0.5, color="#1E293B")
        ax.set_ylabel(ylabel, color="#E2E8F0", fontsize=8.5)
        ax.set_xlim(0.0, CAPTURE_SPAN_MS)
        line, = ax.plot([], [], color=color, lw=1.25, animated=False)
        peak_pt, = ax.plot(
            [],
            [],
            marker="o",
            markersize=7.0,
            color="#F43F5E",
            markeredgecolor="#FFFFFF",
            markeredgewidth=1.0,
            linestyle="None",
            zorder=15,
        )
        t_hdr = ax.set_title(
            f"{key.replace('_', ' ').upper()}  |  Peak: -- mV  |  t_peak: -- ms  |  Freq: {_format_freq_label(default_freq)}",
            loc="left",
            color="#E2E8F0",
            fontsize=8.2,
            pad=4,
        )
        badge = None
        if show_frames:
            badge = ax.text(
                0.99,
                0.90,
                f"Frames: 0/{MAX_AVERAGE_FRAMES}",
                transform=ax.transAxes,
                ha="right",
                va="top",
                fontsize=8.0,
                family="monospace",
                color=color,
                bbox=dict(
                    boxstyle="round,pad=0.22",
                    facecolor="#0F172A",
                    edgecolor="#334155",
                    alpha=0.88,
                ),
            )
        panel_objs[key] = {
            "harmonic": harmonic,
            "default_freq": default_freq,
            "ax": ax,
            "line": line,
            "peak_pt": peak_pt,
            "title": t_hdr,
            "badge": badge,
            "last_title": "",
            "last_badge": "",
        }

    ax_2f_avg.set_xlabel("Time (ms)", color="#E2E8F0", fontsize=8.5)
    ax_2f_raw.set_xlabel("Time (ms)", color="#E2E8F0", fontsize=8.5)

    canvas = FigureCanvasTkAgg(fig, master=root)
    canvas_widget = canvas.get_tk_widget()
    canvas_widget.configure(bg="#0B1120", highlightthickness=0)
    canvas_widget.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))

    def _set_hold_cursor(active: bool) -> None:
        if not active:
            canvas_widget.configure(cursor="")
            return
        try:
            canvas_widget.configure(cursor="fleur")
        except tk.TclError:
            canvas_widget.configure(cursor="hand2")

    def _set_axes_xlim(new_xmin: float, new_xmax: float) -> None:
        span = max(0.5, min(CAPTURE_SPAN_MS, new_xmax - new_xmin))
        clamped_min = max(0.0, min(new_xmin, CAPTURE_SPAN_MS - span))
        clamped_max = clamped_min + span
        zoom_state["xmin"] = clamped_min
        zoom_state["xmax"] = clamped_max
        for ax in all_axes:
            ax.set_xlim(clamped_min, clamped_max)

    def _apply_zoom(factor: float, center_ms: Optional[float] = None) -> None:
        cur_xmin, cur_xmax = zoom_state["xmin"], zoom_state["xmax"]
        span = max(0.5, min(CAPTURE_SPAN_MS, (cur_xmax - cur_xmin) * factor))
        if center_ms is None:
            center_ms = 0.5 * (cur_xmin + cur_xmax)
        _set_axes_xlim(center_ms - 0.5 * span, center_ms + 0.5 * span)
        canvas.draw_idle()

    def _reset_zoom() -> None:
        _set_axes_xlim(0.0, CAPTURE_SPAN_MS)
        canvas.draw_idle()

    def _on_press(event) -> None:
        if event.inaxes not in all_axes or event.button not in (1, 2):
            return
        if event.xdata is None:
            return
        drag_state["active"] = True
        drag_state["ax"] = event.inaxes
        drag_state["anchor_x"] = float(event.xdata)
        drag_state["anchor_xmin"] = zoom_state["xmin"]
        drag_state["anchor_xmax"] = zoom_state["xmax"]
        _set_hold_cursor(True)

    def _on_motion(event) -> None:
        if not drag_state["active"] or drag_state["anchor_x"] is None:
            return
        if event.inaxes != drag_state["ax"] or event.xdata is None:
            return
        delta = float(event.xdata) - drag_state["anchor_x"]
        span = drag_state["anchor_xmax"] - drag_state["anchor_xmin"]
        new_xmin = max(0.0, min(drag_state["anchor_xmin"] - delta, CAPTURE_SPAN_MS - span))
        if abs(new_xmin - zoom_state["xmin"]) < 1e-4:
            return
        _set_axes_xlim(new_xmin, new_xmin + span)
        now = time.perf_counter()
        if (now - drag_state["last_draw_ts"]) >= PAN_DRAW_INTERVAL_S:
            drag_state["last_draw_ts"] = now
            canvas.draw_idle()

    def _on_release(event) -> None:
        if event.button in (1, 2) and drag_state["active"]:
            drag_state["active"] = False
            drag_state["ax"] = None
            drag_state["anchor_x"] = None
            _set_hold_cursor(False)
            canvas.draw_idle()

    def _on_figure_leave(_event) -> None:
        if drag_state["active"]:
            drag_state["active"] = False
            drag_state["ax"] = None
            drag_state["anchor_x"] = None
            _set_hold_cursor(False)

    def _on_scroll(event) -> None:
        if event.inaxes not in all_axes:
            return
        center = (
            float(event.xdata)
            if event.xdata is not None
            else 0.5 * (zoom_state["xmin"] + zoom_state["xmax"])
        )
        if event.step > 0 or getattr(event, "button", None) == "up":
            _apply_zoom(0.7, center_ms=center)
        else:
            _apply_zoom(1.4, center_ms=center)

    canvas.mpl_connect("button_press_event", _on_press)
    canvas.mpl_connect("motion_notify_event", _on_motion)
    canvas.mpl_connect("button_release_event", _on_release)
    canvas.mpl_connect("figure_leave_event", _on_figure_leave)
    canvas.mpl_connect("scroll_event", _on_scroll)
    zoom_in_btn.config(command=lambda: _apply_zoom(0.7))
    zoom_out_btn.config(command=lambda: _apply_zoom(1.4))
    reset_zoom_btn.config(command=_reset_zoom)

    def on_timing(snap: Dict[str, Any]) -> None:
        text = _format_avg_timing_label(snap)
        root.after(0, lambda t=text: avg_timing_var.set(t))

    def on_frame(data: Dict[str, Any]) -> None:
        nonlocal payload_version
        with payload_lock:
            latest_payload.clear()
            latest_payload.update(data)
            payload_version += 1

    def start_capture() -> None:
        nonlocal worker_thread
        if worker_thread is not None and worker_thread.is_alive():
            return
        address = ip_var.get().strip()
        if not address:
            status_var.set("Enter your Moku IP address (or set MOKU_IP env var).")
            return
        stop_event.clear()
        start_btn.config(state=tk.DISABLED)
        stop_btn.config(state=tk.NORMAL)
        task_id = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S_%f")
        status_var.set(f"Capturing (resuming sync · {task_id}) · {universal_root}")

        def _worker() -> None:
            try:
                run_capture(
                    ip_address=address,
                    output_root=universal_root,
                    task_id=task_id,
                    stop_event=stop_event,
                    average_window=int(avg_var.get()),
                    window_write_every=window_write_every,
                    timing_callback=on_timing,
                    frame_callback=on_frame,
                )
                root.after(0, lambda: status_var.set(f"Completed · {universal_root}"))
            except Exception as exc:
                root.after(0, lambda e=exc: status_var.set(f"Error · {e}"))
            finally:
                root.after(0, lambda: start_btn.config(state=tk.NORMAL))
                root.after(0, lambda: stop_btn.config(state=tk.DISABLED))

        worker_thread = threading.Thread(target=_worker, daemon=True)
        worker_thread.start()

    def stop_capture() -> None:
        stop_event.set()
        status_var.set("Stopping after current cycle...")

    start_btn.config(command=start_capture)
    stop_btn.config(command=stop_capture)

    def _smooth_series(
        key: str, t_ms: np.ndarray, target_mv: np.ndarray, instant: bool = False
    ) -> np.ndarray:
        prev = smooth_buffers.get(key)
        if instant or prev is None or prev[0].shape != t_ms.shape or prev[1].shape != target_mv.shape:
            blended = target_mv.copy()
        else:
            blended = prev[1] + SMOOTH_TRANSITION_ALPHA * (target_mv - prev[1])
        smooth_buffers[key] = (t_ms, blended)
        return blended

    def _render_payload(snap: Dict[str, Any], force_instant: bool = False) -> bool:
        if not snap or snap.get("time_s") is None:
            return False
        t_ms = np.asarray(snap["time_s"], dtype=float) * 1000.0
        t_a1_ms = (
            np.asarray(snap["1f_avg_t"], dtype=float) * 1000.0
            if snap.get("1f_avg_t") is not None
            else t_ms
        )
        t_a2_ms = (
            np.asarray(snap["2f_avg_t"], dtype=float) * 1000.0
            if snap.get("2f_avg_t") is not None
            else t_ms
        )
        t_r1_ms = (
            np.asarray(snap["1f_raw_t"], dtype=float) * 1000.0
            if snap.get("1f_raw_t") is not None
            else t_ms
        )
        t_r2_ms = (
            np.asarray(snap["2f_raw_t"], dtype=float) * 1000.0
            if snap.get("2f_raw_t") is not None
            else t_ms
        )

        raw_targets = {
            "input": (t_ms, None if snap.get("input_v") is None else np.asarray(snap["input_v"], dtype=float) * 1000.0),
            "1f_avg": (t_a1_ms, None if snap.get("1f_avg") is None else np.asarray(snap["1f_avg"], dtype=float) * 1000.0),
            "1f_raw": (t_r1_ms, None if snap.get("1f_raw") is None else np.asarray(snap["1f_raw"], dtype=float) * 1000.0),
            "2f_avg": (t_a2_ms, None if snap.get("2f_avg") is None else np.asarray(snap["2f_avg"], dtype=float) * 1000.0),
            "2f_raw": (t_r2_ms, None if snap.get("2f_raw") is None else np.asarray(snap["2f_raw"], dtype=float) * 1000.0),
        }
        freqs = {
            "1f": float(snap.get("1f_freq_hz", SINE_FREQUENCY_HZ)),
            "2f": float(snap.get("2f_freq_hz", 2.0 * SINE_FREQUENCY_HZ)),
        }

        any_change = False
        for key, p in panel_objs.items():
            t_arr, target_mv = raw_targets[key]
            ax = p["ax"]
            if target_mv is not None and len(target_mv) == len(t_arr):
                y_mv = _smooth_series(key, t_arr, target_mv, instant=force_instant)
                p["line"].set_data(t_arr, y_mv)

                ymin, ymax = float(np.min(y_mv)), float(np.max(y_mv))
                pad = max(0.5, 0.12 * (ymax - ymin if ymax > ymin else 1.0))
                ax.set_ylim(ymin - pad, ymax + pad)
                ax.set_xlim(zoom_state["xmin"], zoom_state["xmax"])

                peak_mv, t_peak_ms = _compute_peak_stats_mv(t_arr, y_mv)
                if peak_mv is not None and t_peak_ms is not None:
                    p["peak_pt"].set_data([t_peak_ms], [peak_mv])
                    peak_str = f"{peak_mv:.2f} mV"
                    t_peak_str = f"{t_peak_ms:.2f} ms"
                else:
                    p["peak_pt"].set_data([], [])
                    peak_str, t_peak_str = "-- mV", "-- ms"

                freq_hz = freqs.get(p["harmonic"], p["default_freq"])
                title_str = (
                    f"{key.replace('_', ' ').upper()}  |  Peak: {peak_str}  |  "
                    f"t_peak: {t_peak_str}  |  Freq: {_format_freq_label(freq_hz)}"
                )
                if title_str != p["last_title"]:
                    p["title"].set_text(title_str)
                    p["last_title"] = title_str
                any_change = True

            if p["badge"] is not None:
                window_cap = snap.get("avg_window", MAX_AVERAGE_FRAMES)
                count = snap.get(f"{p['harmonic']}_frames", 0)
                badge_str = f"Frames: {count}/{window_cap}"
                if badge_str != p["last_badge"]:
                    p["badge"].set_text(badge_str)
                    p["last_badge"] = badge_str

        cycle_badge_var.set(
            f"Cycles: {snap.get('cycle', 0)}  |  "
            f"Folders: {snap.get('kept_folders', 0)}/{MAX_SAVED_TIMESTAMP_FOLDERS}"
        )
        return any_change

    def poll_ui() -> None:
        nonlocal payload_version, rendered_version, last_draw_ts
        snap_timing = LATEST_TIMING_TRACKER.snapshot()
        avg_timing_var.set(_format_avg_timing_label(snap_timing))

        with payload_lock:
            snap = dict(latest_payload)
            cur_ver = payload_version

        if not snap:
            cached = _load_latest_cached_payload(universal_root)
            if cached:
                with payload_lock:
                    latest_payload.update(cached)
                    payload_version += 1
                    snap = dict(latest_payload)
                    cur_ver = payload_version

        is_new_frame = cur_ver != rendered_version
        force_instant = snap.get("source") == "cached" and rendered_version == -1

        needs_motion_glide = False
        if snap and snap.get("time_s") is not None:
            key_to_src = {
                "input": "input_v",
                "1f_avg": "1f_avg",
                "1f_raw": "1f_raw",
                "2f_avg": "2f_avg",
                "2f_raw": "2f_raw",
            }
            for key, buf in smooth_buffers.items():
                target = snap.get(key_to_src[key])
                if target is not None:
                    t_arr = np.asarray(target, dtype=float) * 1000.0
                    if buf[1].shape == t_arr.shape and float(np.max(np.abs(buf[1] - t_arr))) > 0.05:
                        needs_motion_glide = True
                        break

        now = time.perf_counter()
        if (is_new_frame or force_instant or needs_motion_glide) and (now - last_draw_ts) >= 0.028:
            _render_payload(snap, force_instant=force_instant)
            canvas.draw_idle()
            last_draw_ts = now
            rendered_version = cur_ver

        root.after(UI_TICK_MS, poll_ui)

    def on_close() -> None:
        stop_event.set()
        if worker_thread is not None and worker_thread.is_alive():
            worker_thread.join(timeout=5.0)
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    _render_payload(latest_payload, force_instant=True)
    canvas.draw_idle()
    root.after(UI_TICK_MS, poll_ui)
    root.mainloop()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Lock-In GUI capture (universal lockin_only format only)."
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
        "--window-write-every",
        type=int,
        default=DEFAULT_WINDOW_WRITE_EVERY,
        help=f"Flush raw_unaveraged_data CSVs every N cycles (default: {DEFAULT_WINDOW_WRITE_EVERY})",
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        default=Path(__file__).resolve().parent / "work results" / "lockin_only",
        help="Root directory normalized to lockin_only",
    )
    args = parser.parse_args(argv)
    if not 1 <= args.average_frames <= MAX_AVERAGE_FRAMES:
        parser.error(f"--average-frames must be between 1 and {MAX_AVERAGE_FRAMES}.")
    if args.window_write_every < 1:
        parser.error("--window-write-every must be at least 1.")

    launch_gui(
        ip_address=args.ip_address,
        average_window=args.average_frames,
        output_root=args.output_root,
        window_write_every=args.window_write_every,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
