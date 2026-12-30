"""Unit tests for CSV storage, tail-only raw reader, folder pruning, hydration, and timing telemetry."""

import csv
import json
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

import final_gui_and_acquisition_avg as app


def test_read_latest_raw_frame_handles_tail_truncation_and_sorts(tmp_path: Path) -> None:
    p = tmp_path / "1f_100_frames.csv"
    with p.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(app.FRAME_FIELDS)
        # Write 30 frames of 64 points so tail_bytes cuts mid-file
        for fid in range(1, 31):
            indices = list(range(64))
            if fid == 30:
                indices = list(reversed(indices))  # out-of-order rows on latest frame
            for i in indices:
                w.writerow([fid, "2026-12-23T00:00:00+05:30", "1f", 8000.0, 0.3, i, i * 0.001, fid + i * 0.01])

    t, v = app._read_latest_raw_frame(p, tail_bytes=8_000)
    assert t is not None and v is not None
    assert len(t) == 64
    np.testing.assert_allclose(t, np.arange(64) * 0.001)
    np.testing.assert_allclose(v, 30.0 + np.arange(64) * 0.01)


def test_sync_from_existing_raw_window_hydrates_compatible_frames_only(tmp_path: Path) -> None:
    p = tmp_path / "1f_100_frames.csv"
    t_bad = np.linspace(0.0, 0.01, 16)
    t_ok = np.linspace(0.0, app.CAPTURE_SPAN_S, 16)
    with p.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(app.FRAME_FIELDS)
        for i in range(16):
            w.writerow([1, "ts", "1f", 8000.0, 0.3, i, t_bad[i], 9.0])
        for fid in (2, 3):
            for i in reversed(range(16)):
                w.writerow([fid, "ts", "1f", 8000.0, 0.3, i, t_ok[i], 0.5])

    avg = app.AdaptiveEMATraceAverage()
    win = app.RollingUnaveragedWindow(10)
    last_id = app._sync_from_existing_raw_window(p, avg, win)
    assert last_id == 3
    assert win.frame_count == 2
    assert avg.frame_count == 2
    np.testing.assert_allclose(avg.time_s, t_ok)
    np.testing.assert_allclose(avg.mean, 0.5)


def test_prune_folders_keeps_latest_limit(tmp_path: Path) -> None:
    base = datetime(2026, 12, 23, 12, 0, 0)
    hist = deque()
    for i in range(5):
        d = app.create_timestamp_folder(tmp_path, base + timedelta(seconds=i))
        hist.append(d)
    app._prune_folders(hist, max_folders=3)
    assert len(hist) == 3
    remaining = sorted(p.name for p in tmp_path.iterdir() if p.is_dir())
    assert remaining == [p.name for p in hist]


def test_timing_log_and_report_generation(tmp_path: Path) -> None:
    app.LATEST_TIMING_TRACKER.reset()
    app.LATEST_TIMING_TRACKER.record("1f", 0.32, cycle_id=1)
    app.LATEST_TIMING_TRACKER.record("2f", 0.33, cycle_id=1)
    app.LATEST_TIMING_TRACKER.record("input", 0.32, cycle_id=1, update_latest=False)

    log = app.TimingLog(tmp_path / "task_timing.csv", "unit_task")
    log.record("raw_frame_acquisition", 0.32, harmonic="1f", frame_id=1)
    log.record("save_averaged_frame", 0.015, harmonic="1f", frame_id=1)
    log.record("save_raw_frame", 0.010, harmonic="1f", frame_id=1)
    log.record("save_wms_fit", 0.720, harmonic="1f", frame_id=1)
    log.record("save_wms_fit", 0.290, harmonic="1f", frame_id=2)
    total_s = log.finish("completed", "ok")
    assert total_s >= 0.0

    payload = app._write_timing_reports(
        tmp_path, "unit_task", "completed", completed_cycles=2, kept_folders=2, total_elapsed_s=total_s,
        details="ok", last_frame_id=42,
    )
    summary = json.loads((tmp_path / "timing_summary.json").read_text(encoding="utf-8"))
    assert summary["task_id"] == "unit_task"
    assert summary["status"] == "completed"
    assert summary["completed_cycles"] == 2
    assert summary["last_frame_id"] == 42
    assert np.isclose(summary["avg_1f_acq_s"], 0.32)
    assert np.isclose(summary["avg_2f_acq_s"], 0.33)
    assert np.isclose(summary["avg_cycle_acq_s"], 0.65)
    assert summary["wms_fit_count"] == 2
    assert np.isclose(summary["avg_wms_fit_s"], 0.505)
    assert np.isclose(summary["steady_wms_fit_s"], 0.290)
    assert summary["avg_total_processing_s"] > 0.5
    assert np.isclose(summary["avg_total_cycle_with_processing_s"], payload["avg_cycle_acq_s"] + payload["avg_total_processing_s"])
    assert "stage_stats" in summary and "save_wms_fit" in summary["stage_stats"]
    assert (tmp_path / "timing_summary.csv").exists()
    assert (tmp_path / "task_timing.csv").exists()
    report_md = (tmp_path / "timing_report.md").read_text(encoding="utf-8")
    assert "End-to-End Summary" in report_md
    assert "WMS-1f Processing" in report_md
    assert "Per-Stage Timing Breakdown" in report_md
    lbl = app._format_avg_timing_label(app.LATEST_TIMING_TRACKER.snapshot())
    assert "Acq —" in lbl and "Proc —" in lbl


def test_async_disk_writer_writes_all_outputs_and_flushes(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw_unaveraged_data"
    raw_dir.mkdir()
    tlog = app.TimingLog(tmp_path / "task_timing.csv", "writer_test")
    saved = deque()
    wins = {h: app.RollingUnaveragedWindow(10) for h in ("1f", "2f")}
    paths = {h: raw_dir / f"{h}_100_frames.csv" for h in ("1f", "2f")}
    writer = app._AsyncDiskWriter(tmp_path, tlog, saved, wins, paths, write_every=10)

    t = np.linspace(0.0, app.CAPTURE_SPAN_S, 32)
    y = np.linspace(0.0, 0.1, 32)
    writer.submit({
        "cycle_count": 1,
        "session_cycles": 1,
        "cycle_dt": datetime(2026, 12, 23, 19, 0, 0),
        "cycle_results": {
            "1f": (8000.0, 0.3, "2026-12-23T19:00:00+05:30", t, y, y),
            "2f": (16000.0, 0.3, "2026-12-23T19:00:00+05:30", t, y, y * 0.5),
        },
        "avg_snapshots": {"1f": (t, y), "2f": (t, y * 0.5)},
        "avg_meta": {"1f": (1, 7), "2f": (1, 7)},
    })
    assert writer.close(flush_windows=True) is None
    tlog.finish("completed", "ok")

    assert len(saved) == 1
    assert (saved[0] / "1f_averaged.csv").exists()
    assert (saved[0] / "2f_averaged.csv").exists()
    assert (saved[0] / "1f_raw.csv").exists()
    assert (saved[0] / "2f_raw.csv").exists()
    assert (saved[0] / "input.csv").exists()
    assert (saved[0] / "frame_meta.json").exists()
    assert (saved[0] / "wms_fit.json").exists()
    assert (saved[0] / "wms_fit_plot.png").exists()
    wms_payload = json.loads((saved[0] / "wms_fit.json").read_text(encoding="utf-8"))
    assert "pressure_bar" in wms_payload and "mole_percent" in wms_payload and "r_squared" in wms_payload
    fmeta = json.loads((saved[0] / "frame_meta.json").read_text(encoding="utf-8"))
    assert fmeta["frame_id"] == 1
    assert fmeta["1f_freq_hz"] == 8000.0
    assert fmeta["2f_freq_hz"] == 16000.0
    assert np.isclose(fmeta["1f_peak_mv"], 100.0)
    assert np.isclose(fmeta["2f_peak_mv"], 50.0)
    with (saved[0] / "1f_raw.csv").open(newline="", encoding="utf-8") as f:
        rows_1f = list(csv.DictReader(f))
    assert len(rows_1f) == 32
    assert rows_1f[0]["harmonic"] == "1f"
    assert paths["1f"].exists() and paths["2f"].exists()
