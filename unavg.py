"""GUI-first Lock-In capture storing only unaveraged per-folder frames in lockin_only."""

import argparse
import csv
import json
import os
import queue
import shutil
import sys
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
CAPTURE_SPAN_S = 0.1
CAPTURE_SPAN_MS = CAPTURE_SPAN_S * 1000.0
SAMPLE_COUNT = 1024
MAX_SAVED_TIMESTAMP_FOLDERS = 100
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


def _display_root_label(output_root: Path) -> str:
    """Return a concise relative path label without leaking local directory prefixes."""
    try:
        project_root = Path(__file__).resolve().parent
        rel = output_root.resolve().relative_to(project_root)
        return str(rel).replace("\\", "/")
    except ValueError:
        return output_root.name or "lockin_only"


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

    def record(
        self,
        harmonic: str,
        duration_seconds: float,
        cycle_id: int = 0,
        update_latest: bool = True,
    ) -> None:
        with self._lock:
            key = harmonic if harmonic in self._sums else "input"
            self._sums[key] += duration_seconds
            self._counts[key] += 1
            self._latest_seconds[key] = duration_seconds
            if update_latest:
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
    FLUSH_EVERY = 20

    def __init__(self, path: Path, task_id: str) -> None:
        self.path = path
        self.task_id = task_id
        self.started_at = datetime.now().astimezone()
        self._started = time.perf_counter()
        self._lock = threading.Lock()
        self._pending_rows = 0
        write_header = not path.exists() or path.stat().st_size == 0
        self._file = path.open("a", newline="", encoding="utf-8")
        self._writer = csv.writer(self._file)
        if write_header:
            self._writer.writerow(TIMING_FIELDS)
        self._file.flush()
        self.record("timing_log_ready", 0.0, details=_display_root_label(path))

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
        with self._lock:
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
            self._pending_rows += 1
            if status != "ok" or self._pending_rows >= self.FLUSH_EVERY:
                self._file.flush()
                self._pending_rows = 0

    def finish(self, status: str, details: str = "") -> float:
        total_s = self.elapsed_seconds
        self.record("task_total", total_s, status=status, details=details)
        with self._lock:
            self._file.flush()
            os.fsync(self._file.fileno())
            self._file.close()
            self._pending_rows = 0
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
        "mode": "unaveraged_folders_only",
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


def _load_existing_timestamp_folders(output_root: Path) -> Deque[Path]:
    if not output_root.exists():
        return deque()
    folders: List[Path] = []
    for entry in output_root.iterdir():
        if not entry.is_dir():
            continue
        if (
            (entry / "1f.csv").exists()
            or (entry / "2f.csv").exists()
            or (entry / "input.csv").exists()
        ):
            folders.append(entry)
    folders.sort(key=lambda p: p.name)
    history: Deque[Path] = deque(folders)
    _prune_old_timestamp_folders(history, MAX_SAVED_TIMESTAMP_FOLDERS)
    return history


def _read_single_frame_csv(
    path: Path,
) -> Tuple[Optional[np.ndarray], Optional[np.ndarray], Optional[int]]:
    if not path.exists() or path.stat().st_size == 0:
        return None, None, None
    samples: List[Tuple[int, float, float]] = []
    frame_id: Optional[int] = None
    with path.open("r", newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            try:
                if frame_id is None and row.get("frame_id"):
                    frame_id = int(float(row["frame_id"]))
                s_idx = int(row.get("sample_index", len(samples)))
                samples.append((s_idx, float(row["time_s"]), float(row["voltage_v"])))
            except (KeyError, TypeError, ValueError):
                continue
    if not samples:
        return None, None, frame_id
    samples.sort(key=lambda s: s[0])
    return (
        np.asarray([s[1] for s in samples], dtype=float),
        np.asarray([s[2] for s in samples], dtype=float),
        frame_id,
    )


def _load_latest_cached_payload(output_root: Path) -> Optional[Dict[str, Any]]:
    """Fallback to previously acquired unaveraged folder frames on disk."""
    folders = _load_existing_timestamp_folders(output_root)
    if not folders:
        return None
    latest_dir = folders[-1]
    t_1f, y_1f, fid_1f = _read_single_frame_csv(latest_dir / "1f.csv")
    t_2f, y_2f, fid_2f = _read_single_frame_csv(latest_dir / "2f.csv")
    t_in, y_in, fid_in = _read_single_frame_csv(latest_dir / "input.csv")

    time_s = t_1f if t_1f is not None else (t_2f if t_2f is not None else t_in)
    if time_s is None:
        return None

    last_fid = max([x for x in (fid_1f, fid_2f, fid_in) if x is not None] or [len(folders)])
    return {
        "cycle": last_fid,
        "kept_folders": len(folders),
        "folder": latest_dir.name,
        "time_s": time_s,
        "input_v": y_in,
        "1f_t": t_1f if t_1f is not None else time_s,
        "1f_v": y_1f,
        "2f_t": t_2f if t_2f is not None else time_s,
        "2f_v": y_2f,
        "1f_freq_hz": SINE_FREQUENCY_HZ,
        "2f_freq_hz": 2.0 * SINE_FREQUENCY_HZ,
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


def run_capture(
    ip_address: str,
    output_root: Path,
    task_id: str,
    stop_event: threading.Event,
    max_valid_cycles: Optional[int] = None,
    max_valid_frames: Optional[int] = None,
    timing_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    frame_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> None:
    if max_valid_cycles is not None and max_valid_frames is not None:
        raise ValueError("Specify only one maximum frame count.")
    if max_valid_frames is not None:
        max_valid_cycles = max_valid_frames
    if max_valid_cycles is not None and max_valid_cycles < 1:
        raise ValueError("The maximum frame count must be at least 1.")

    universal_root = universal_lockin_only_root(output_root)
    universal_root.mkdir(parents=True, exist_ok=True)

    LATEST_TIMING_TRACKER.reset()
    timing_log = TimingLog(universal_root / "task_timing.csv", task_id)
    lockin: Optional[LockInAmp] = None
    result_status = "stopped"
    result_details = ""

    saved_folders: Deque[Path] = _load_existing_timestamp_folders(universal_root)
    cycle_count = 0
    session_cycles = 0
    if saved_folders:
        latest_cached = _load_latest_cached_payload(universal_root)
        if latest_cached is not None:
            cycle_count = int(latest_cached.get("cycle", len(saved_folders)))

    try:
        lockin = _timed(
            timing_log,
            "connect_lockin",
            lambda: LockInAmp(ip_address, force_connect=True),
            details="standalone Lock-In",
        )
        _configure_lockin(lockin, timing_log)

        calibration_started = time.perf_counter()
        calibration_data = lockin.get_data(wait_reacquire=True, timeout=60)
        calibration_duration = time.perf_counter() - calibration_started
        timing_log.record(
            "trigger_calibration_acquisition",
            calibration_duration,
            harmonic="calibration",
            details="calibration frame is not saved",
        )
        _, calibration_input, _ = _timed(
            timing_log,
            "validate_trigger_calibration",
            lambda: _validate_monitor_frame(calibration_data),
            harmonic="calibration",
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
        while not stop_event.is_set():
            cycle_results: Dict[
                str, Tuple[float, float, str, np.ndarray, np.ndarray, np.ndarray]
            ] = {}

            # Ping-pong order cuts LO switches and settling discards from 2/cycle to 1/cycle.
            cycle_harmonics = HARMONICS if session_cycles % 2 == 0 else tuple(reversed(HARMONICS))
            for harmonic, frequency_hz in cycle_harmonics:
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
                # Record timing only after frame validation succeeds.
                LATEST_TIMING_TRACKER.record(
                    harmonic, acquisition_seconds, cycle_id=cycle_count + 1
                )
                if harmonic == "1f":
                    LATEST_TIMING_TRACKER.record(
                        "input",
                        acquisition_seconds,
                        cycle_id=cycle_count + 1,
                        update_latest=False,
                    )
                if timing_callback is not None:
                    timing_callback(LATEST_TIMING_TRACKER.snapshot())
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

                raw_path = timestamp_dir / f"{harmonic}.csv"
                _timed(
                    timing_log,
                    "save_unaveraged_frame",
                    lambda raw_path=raw_path, harmonic=harmonic, frequency_hz=frequency_hz, acquisition_seconds=acquisition_seconds, time_s=time_s, main_v=main_v: _write_single_frame_csv(
                        raw_path,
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
                    details=f"path={raw_path}",
                )

            (
                in_freq_hz,
                in_acq_s,
                in_captured_at,
                in_time_s,
                in_values,
                _in_main_v,
            ) = cycle_results["1f"]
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
                        "1f_t": cycle_results["1f"][3],
                        "1f_v": cycle_results["1f"][5],
                        "2f_t": cycle_results["2f"][3],
                        "2f_v": cycle_results["2f"][5],
                        "1f_freq_hz": cycle_results["1f"][0],
                        "2f_freq_hz": cycle_results["2f"][0],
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
        final_details = result_details or f"valid_cycles={session_cycles}"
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
        except Exception as exc:
            print(
                f"[timing] failed to write timing summary: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
    if result_status == "failed":
        raise RuntimeError(result_details)


def launch_gui(
    ip_address: str,
    output_root: Path,
) -> None:
    import tkinter as tk
    from tkinter import ttk
    from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
    from matplotlib.figure import Figure

    universal_root = universal_lockin_only_root(output_root)
    display_root = _display_root_label(universal_root)

    root = tk.Tk()
    root.title("Moku Lock-In Capture · lockin_only (Unaveraged)")
    root.geometry("1280x820")
    root.minsize(1060, 640)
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
    style.configure("Badge.TLabel", background="#1E293B", foreground="#38BDF8", padding=(8, 3))
    style.configure("Accent.TButton", background="#0284C7", foreground="#FFFFFF", padding=(10, 4))
    style.map("Accent.TButton", background=[("active", "#0369A1")])
    style.configure("Stop.TButton", background="#B91C1C", foreground="#FFFFFF", padding=(10, 4))
    style.map("Stop.TButton", background=[("active", "#991B1B")])
    style.configure("Tool.TButton", background="#1E293B", foreground="#E2E8F0", padding=(8, 3))
    style.map("Tool.TButton", background=[("active", "#334155")])

    stop_event = threading.Event()
    worker_thread: Optional[threading.Thread] = None
    ui_events: "queue.Queue[Tuple[str, Any]]" = queue.Queue()
    closing_deadline: Optional[float] = None
    latest_payload: Dict[str, Any] = _load_latest_cached_payload(universal_root) or {}
    payload_lock = threading.Lock()
    payload_version = 0
    rendered_version = -1

    active_bounds = {"xmin": 0.0, "xmax": CAPTURE_SPAN_MS}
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
        f"Showing cached unaveraged data ({latest_payload.get('folder')}) · Hold & drag to pan · {display_root}"
        if latest_payload
        else f"Ready (unaveraged folders only) · Hold & drag to pan · {display_root}"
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
    gs = fig.add_gridspec(3, 1, left=0.08, right=0.98, top=0.94, bottom=0.09, hspace=0.44)

    ax_in = fig.add_subplot(gs[0, 0], facecolor="#111827")
    ax_1f = fig.add_subplot(gs[1, 0], facecolor="#111827")
    ax_2f = fig.add_subplot(gs[2, 0], facecolor="#111827")

    panels_cfg = [
        ("input", "input", "#38BDF8", "Input 1 (mV)", SINE_FREQUENCY_HZ, ax_in),
        ("1f", "1f", "#34D399", "1f Frame (mV)", SINE_FREQUENCY_HZ, ax_1f),
        ("2f", "2f", "#FBBF24", "2f Frame (mV)", 2.0 * SINE_FREQUENCY_HZ, ax_2f),
    ]

    panel_objs: Dict[str, Dict[str, Any]] = {}
    all_axes: List[Any] = []
    for key, harmonic, color, ylabel, default_freq, ax in panels_cfg:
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
            f"{key.upper()}  |  Peak: -- mV  |  t_peak: -- ms  |  Freq: {_format_freq_label(default_freq)}",
            loc="left",
            color="#E2E8F0",
            fontsize=8.2,
            pad=4,
        )
        panel_objs[key] = {
            "harmonic": harmonic,
            "default_freq": default_freq,
            "ax": ax,
            "line": line,
            "peak_pt": peak_pt,
            "title": t_hdr,
            "last_title": "",
        }

    ax_2f.set_xlabel("Time (ms)", color="#E2E8F0", fontsize=8.5)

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
        bmin, bmax = active_bounds["xmin"], active_bounds["xmax"]
        max_span = max(0.5, bmax - bmin)
        span = max(0.5, min(max_span, new_xmax - new_xmin))
        clamped_min = max(bmin, min(new_xmin, bmax - span))
        clamped_max = clamped_min + span
        zoom_state["xmin"] = clamped_min
        zoom_state["xmax"] = clamped_max
        for ax in all_axes:
            ax.set_xlim(clamped_min, clamped_max)

    def _apply_zoom(factor: float, center_ms: Optional[float] = None) -> None:
        cur_xmin, cur_xmax = zoom_state["xmin"], zoom_state["xmax"]
        max_span = max(0.5, active_bounds["xmax"] - active_bounds["xmin"])
        span = max(0.5, min(max_span, (cur_xmax - cur_xmin) * factor))
        if center_ms is None:
            center_ms = 0.5 * (cur_xmin + cur_xmax)
        _set_axes_xlim(center_ms - 0.5 * span, center_ms + 0.5 * span)
        canvas.draw_idle()

    def _reset_zoom() -> None:
        _set_axes_xlim(active_bounds["xmin"], active_bounds["xmax"])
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
        bmin, bmax = active_bounds["xmin"], active_bounds["xmax"]
        new_xmin = max(bmin, min(drag_state["anchor_xmin"] - delta, bmax - span))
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
        status_var.set(f"Capturing unaveraged ({task_id}) · {display_root}")

        def _worker() -> None:
            try:
                run_capture(
                    ip_address=address,
                    output_root=universal_root,
                    task_id=task_id,
                    stop_event=stop_event,
                    frame_callback=on_frame,
                )
                ui_events.put(("status", f"Completed · {display_root}"))
            except Exception as exc:
                ui_events.put(("status", f"Error · {exc}"))
            finally:
                ui_events.put(("finished", None))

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
        t_1f_ms = (
            np.asarray(snap["1f_t"], dtype=float) * 1000.0
            if snap.get("1f_t") is not None
            else t_ms
        )
        t_2f_ms = (
            np.asarray(snap["2f_t"], dtype=float) * 1000.0
            if snap.get("2f_t") is not None
            else t_ms
        )

        raw_targets = {
            "input": (t_ms, None if snap.get("input_v") is None else np.asarray(snap["input_v"], dtype=float) * 1000.0),
            "1f": (t_1f_ms, None if snap.get("1f_v") is None else np.asarray(snap["1f_v"], dtype=float) * 1000.0),
            "2f": (t_2f_ms, None if snap.get("2f_v") is None else np.asarray(snap["2f_v"], dtype=float) * 1000.0),
        }
        freqs = {
            "1f": float(snap.get("1f_freq_hz", SINE_FREQUENCY_HZ)),
            "2f": float(snap.get("2f_freq_hz", 2.0 * SINE_FREQUENCY_HZ)),
        }

        if len(t_ms) >= 2:
            new_bmin, new_bmax = float(t_ms[0]), float(t_ms[-1])
            bounds_changed = (
                abs(new_bmin - active_bounds["xmin"]) > 0.05
                or abs(new_bmax - active_bounds["xmax"]) > 0.05
            )
            if bounds_changed:
                was_full = (
                    abs(zoom_state["xmin"] - active_bounds["xmin"]) < 0.05
                    and abs(zoom_state["xmax"] - active_bounds["xmax"]) < 0.05
                )
                active_bounds["xmin"] = new_bmin
                active_bounds["xmax"] = new_bmax
                if force_instant or was_full:
                    zoom_state["xmin"] = new_bmin
                    zoom_state["xmax"] = new_bmax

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

                # Compute peak telemetry from the actual acquired trace, not the smoothed glide.
                peak_mv, t_peak_ms = _compute_peak_stats_mv(t_arr, target_mv)
                if peak_mv is not None and t_peak_ms is not None:
                    p["peak_pt"].set_data([t_peak_ms], [peak_mv])
                    peak_str = f"{peak_mv:.2f} mV"
                    t_peak_str = f"{t_peak_ms:.2f} ms"
                else:
                    p["peak_pt"].set_data([], [])
                    peak_str, t_peak_str = "-- mV", "-- ms"

                freq_hz = freqs.get(p["harmonic"], p["default_freq"])
                title_str = (
                    f"{key.upper()}  |  Peak: {peak_str}  |  "
                    f"t_peak: {t_peak_str}  |  Freq: {_format_freq_label(freq_hz)}"
                )
                if title_str != p["last_title"]:
                    p["title"].set_text(title_str)
                    p["last_title"] = title_str
                any_change = True

        cycle_badge_var.set(
            f"Cycles: {snap.get('cycle', 0)}  |  "
            f"Folders: {snap.get('kept_folders', 0)}/{MAX_SAVED_TIMESTAMP_FOLDERS}"
        )
        return any_change

    def poll_ui() -> None:
        nonlocal payload_version, rendered_version, last_draw_ts
        while True:
            try:
                kind, value = ui_events.get_nowait()
            except queue.Empty:
                break
            if kind == "status":
                status_var.set(str(value))
            elif kind == "finished":
                start_btn.config(state=tk.NORMAL)
                stop_btn.config(state=tk.DISABLED)

        if closing_deadline is not None and (
            worker_thread is None
            or not worker_thread.is_alive()
            or time.perf_counter() >= closing_deadline
        ):
            root.destroy()
            return

        snap_timing = LATEST_TIMING_TRACKER.snapshot()
        avg_timing_var.set(_format_avg_timing_label(snap_timing))

        with payload_lock:
            snap = dict(latest_payload)
            cur_ver = payload_version

        is_new_frame = cur_ver != rendered_version
        force_instant = snap.get("source") == "cached" and rendered_version == -1

        needs_motion_glide = False
        if snap and snap.get("time_s") is not None:
            key_to_src = {
                "input": "input_v",
                "1f": "1f_v",
                "2f": "2f_v",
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
        nonlocal closing_deadline
        stop_event.set()
        if worker_thread is not None and worker_thread.is_alive():
            closing_deadline = time.perf_counter() + 6.0
            status_var.set("Stopping acquisition before closing...")
        else:
            root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    _render_payload(latest_payload, force_instant=True)
    canvas.draw_idle()
    root.after(UI_TICK_MS, poll_ui)
    root.mainloop()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Lock-In GUI capture (unaveraged folder-only lockin_only format)."
    )
    parser.add_argument(
        "--ip-address",
        default=os.getenv("MOKU_IP", ""),
        help="Moku IP address (or set MOKU_IP environment variable)",
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        default=Path(__file__).resolve().parent / "work results" / "lockin_only",
        help="Root directory normalized to lockin_only",
    )
    args = parser.parse_args(argv)

    launch_gui(
        ip_address=args.ip_address,
        output_root=args.output_root,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
