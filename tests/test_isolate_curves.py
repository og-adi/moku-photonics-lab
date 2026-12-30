"""Tests for flyback removal & pure 1f sine / 2f Gaussian curve isolation."""

import csv
from pathlib import Path

import numpy as np

import final_gui_and_acquisition_avg as app


def test_isolate_wms_curves_removes_flyback_and_locks_real_peaks() -> None:
    n = 1024
    t = np.linspace(0.0, 0.1, n, endpoint=False)
    # Build a synthetic ramp + 1f dispersive sine + 2f Gaussian + large flyback spike at idx=277
    fb_idx = 277
    in_v = np.linspace(1.0, 1.6, n)
    f1_base = 0.045 - 0.008 * np.linspace(-1.0, 1.0, n)
    f2_base = np.full(n, 0.0007)

    # Real absorption curves centered 620 samples after flyback
    c = (fb_idx + 620) % n
    dist = (np.arange(n) - c + n // 2) % n - n // 2
    f1 = f1_base + 0.007 * (dist / 45.0) * np.exp(-0.5 * (dist / 45.0) ** 2)
    f2 = f2_base + 0.004 * np.exp(-0.5 * (dist / 30.0) ** 2)

    # Inject huge flyback spike (higher than the real 1f/2f peaks!)
    for k in range(18):
        idx = (fb_idx + k) % n
        spike = np.exp(-k / 4.0)
        f1[idx] += 0.020 * spike
        f2[idx] += 0.012 * spike

    t_c, pd_c, f1_c, f2_c, info = app._isolate_wms_curves(t, in_v, f1, f2)
    assert info["flyback_removed"] is True
    assert len(t_c) == len(f1_c) == len(f2_c) == len(pd_c)
    assert t_c[0] == 0.0
    # Flyback spike MUST be completely gone!
    assert float(np.max(f2_c)) < 0.006
    assert float(np.max(f2_c)) > 0.004
    assert float(np.max(f1_c)) < 0.056


def test_isolate_wms_curves_keeps_constant_length_across_jitter() -> None:
    n = 1024
    t = np.linspace(0.0, 0.1, n, endpoint=False)
    in_v = np.linspace(0.0, 1.0, n)
    lengths = []
    for fb_idx in (120, 277, 500):
        f1 = np.full(n, 0.04)
        f2 = np.full(n, 0.001)
        c = (fb_idx + 600) % n
        dist = (np.arange(n) - c + n // 2) % n - n // 2
        f2 += 0.004 * np.exp(-0.5 * (dist / 30.0) ** 2)
        for k in range(15):
            idx = (fb_idx + k) % n
            f1[idx] += 0.020 * np.exp(-k / 4.0)
            f2[idx] += 0.012 * np.exp(-k / 4.0)
        _t_c, _pd_c, f1_c, f2_c, info = app._isolate_wms_curves(t, in_v, f1, f2)
        assert info["flyback_removed"] is True
        lengths.append(len(f1_c))
        assert len(f1_c) == len(f2_c)
    assert len(set(lengths)) == 1


def test_isolate_wms_curves_noop_on_flat_synthetic_trace() -> None:
    n = 1024
    t = np.linspace(0.0, 0.1, n)
    flat = np.full(n, 0.02)
    t_out, _pd_out, f1_out, f2_out, info = app._isolate_wms_curves(t, flat, flat, flat)
    assert info["flyback_removed"] is False
    assert len(t_out) == n and len(f1_out) == n and len(f2_out) == n


def test_isolate_wms_curves_on_real_latest_capture_if_present() -> None:
    root = Path("work results/lockin_only")
    if not root.exists():
        return
    dirs = sorted(p for p in root.iterdir() if p.is_dir() and p.name != "raw_unaveraged_data")
    if not dirs:
        return
    latest = dirs[-1]
    r1 = list(csv.DictReader((latest / "1f_averaged.csv").open(encoding="utf-8")))
    r2 = list(csv.DictReader((latest / "2f_averaged.csv").open(encoding="utf-8")))
    t = np.array([float(r["time_s"]) for r in r1])
    v1 = np.array([float(r["average_voltage_v"]) for r in r1])
    v2 = np.array([float(r["average_voltage_v"]) for r in r2])
    if len(v1) < 1024:
        return
    t_c, _pd_c, f1_c, f2_c, info = app._isolate_wms_curves(t, v1, v1, v2)
    if info["flyback_removed"]:
        assert float(np.max(f2_c)) < 0.006  # real Gaussian ~4.74 mV, NOT 12.57 mV spike!
        assert float(np.max(f1_c)) < 0.055  # real sine ~50.5 mV, NOT 64.0 mV spike!
        assert 250 <= len(t_c) <= 420
