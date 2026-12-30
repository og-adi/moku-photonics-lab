"""Tests for zero-cost passive dual-mode drift watcher and no-op recalibration skip."""

import json
import threading
from pathlib import Path

import numpy as np

import final_gui_and_acquisition_avg as app


class FakeDualLockIn:
    def __init__(self, span_s: float = 0.1) -> None:
        self.span_s = span_s
        self.drift_mode = False
        self.released = False

    def set_frontend(self, **_kwargs):
        return {}

    def set_demodulation(self, **_kwargs):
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

    def set_timebase(self, start_s, stop_s):
        self.span_s = float(stop_s) - float(start_s)
        return {}

    def set_trigger(self, **_kwargs):
        return {}

    def get_data(self, **_kwargs):
        t = np.linspace(0.0, self.span_s, 1024)
        if self.drift_mode:
            ch1 = np.full(1024, 0.001)
        else:
            ch1 = 0.05 + 0.02 * np.exp(-((t - 0.5 * self.span_s) / (0.08 * self.span_s)) ** 2)
        return {"time": t, "ch1": ch1}

    def relinquish_ownership(self):
        self.released = True


class FakeDualMIM:
    def __init__(self, *_args, **_kwargs) -> None:
        self.slots = {}
        self.released = False

    def set_instrument(self, slot, _cls):
        inst = FakeDualLockIn()
        self.slots[slot] = inst
        return inst

    def set_connections(self, connections):
        return connections

    def set_frontend(self, **_kwargs):
        return {}

    def relinquish_ownership(self):
        self.released = True


def test_dual_periodic_check_runs_at_cycle_10_and_skips_between(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(app, "MultiInstrument", FakeDualMIM)
    assert app.AUTO_DUAL_RAMP_CHECK_CYCLES == 10
    app.run_capture(
        ip_address="127.0.0.1",
        output_root=tmp_path,
        task_id="dual_steady_check_10",
        stop_event=threading.Event(),
        max_valid_cycles=12,
        capture_mode="dual",
        auto_detect=True,
        auto_wms_fit=False,
    )
    summary = json.loads((tmp_path / "lockin_only" / "timing_summary.json").read_text(encoding="utf-8"))
    # Initial startup check + exactly 1 periodic safety check at cycle 10
    assert summary["stage_stats"]["auto_freq_detect"]["count"] == 2
    assert summary["completed_cycles"] == 12


def test_dual_passive_drift_triggers_redetect_on_collapse(monkeypatch, tmp_path: Path) -> None:
    created = {}
    monkeypatch.setattr(app, "MultiInstrument", lambda *a, **kw: created.setdefault("mim", FakeDualMIM(*a, **kw)))
    detect_calls = 0
    orig_detect = app._detect_input_signal_profile

    def _spy_detect(*args, **kwargs):
        nonlocal detect_calls
        detect_calls += 1
        return orig_detect(*args, **kwargs)

    monkeypatch.setattr(app, "_detect_input_signal_profile", _spy_detect)

    def _on_frame(info):
        if info["cycle"] >= 5:
            created["mim"].slots[1].drift_mode = True

    app.run_capture(
        ip_address="127.0.0.1",
        output_root=tmp_path,
        task_id="dual_drift_collapse",
        stop_event=threading.Event(),
        max_valid_cycles=9,
        capture_mode="dual",
        auto_detect=True,
        auto_wms_fit=False,
        frame_callback=_on_frame,
    )
    assert detect_calls >= 2
