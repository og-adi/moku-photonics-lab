"""Unit tests for MokuSessionHolder warm reuse, single vs dual acquisition modes, and error release."""

import threading
from pathlib import Path

import numpy as np
import pytest

import final_gui_and_acquisition_avg as app


class _MockSingleLockIn:
    def __init__(self, span_s: float = app.CAPTURE_SPAN_S, n: int = app.SAMPLE_COUNT) -> None:
        self.span_s = span_s
        self.n = n
        self.frontend_calls = 0
        self.demod_freqs = []
        self.triggers = []
        self.wait_reacquire_flags = []
        self.released = False
        self.calls = 0

    def set_frontend(self, **_kwargs):
        self.frontend_calls += 1
        return {}

    def set_demodulation(self, **kwargs):
        self.demod_freqs.append(kwargs["frequency"])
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

    def set_trigger(self, **kwargs):
        self.triggers.append(kwargs)
        return {}

    def get_data(self, wait_reacquire=True, **_kwargs):
        self.calls += 1
        self.wait_reacquire_flags.append(bool(wait_reacquire))
        t = np.linspace(0.0, self.span_s, self.n)
        ramp = -1.0 + 2.04 * ((t / self.span_s * 2.0) % 1.0)
        sig = 0.04 * np.sin(2.0 * np.pi * t / self.span_s)
        return {"time": t, "ch1": ramp, "ch2": sig}

    def relinquish_ownership(self):
        self.released = True


class _MockDualMIM:
    def __init__(self, _ip, num_slots=None, force_connect=False, no_check_version=False, **_kw):
        self.num_slots = num_slots
        self.force_connect = force_connect
        self.no_check_version = no_check_version
        self.slots = {}
        self.connections = None
        self.released = False

    def set_instrument(self, slot, _cls):
        inst = _MockSingleMonitorSlot()
        self.slots[slot] = inst
        return inst

    def set_connections(self, connections):
        self.connections = connections
        return connections

    def set_frontend(self, **_kwargs):
        return {}

    def relinquish_ownership(self):
        self.released = True


class _MockSingleMonitorSlot(_MockSingleLockIn):
    def __init__(self) -> None:
        super().__init__()
        self.monitor_history = []

    def set_monitor(self, ch, src):
        if ch != 1:
            raise RuntimeError("Invalid channel. Number of available channels: 1")
        self.monitor_history.append((ch, src))
        return {"source": src}

    def get_data(self, wait_reacquire=True, **_kwargs):
        self.calls += 1
        self.wait_reacquire_flags.append(bool(wait_reacquire))
        t = np.linspace(0.0, self.span_s, self.n)
        if self.monitor_history and self.monitor_history[-1][1] == "Input1":
            y = -1.0 + 2.04 * ((t / self.span_s * 2.0) % 1.0)
        else:
            y = 0.03 * np.exp(-((t - 0.05) / 0.008) ** 2)
        return {"time": t, "ch1": y}


def test_single_mode_uses_normal_peak_trigger_and_ping_pong_lo(
    monkeypatch, tmp_path: Path
) -> None:
    inst = _MockSingleLockIn()
    monkeypatch.setattr(app, "LockInAmp", lambda *_a, **_kw: inst)

    app.run_capture(
        ip_address="127.0.0.1",
        output_root=tmp_path,
        task_id="cap_single",
        stop_event=threading.Event(),
        average_window=5,
        max_valid_cycles=3,
        capture_mode="single",
        auto_detect=False,
    )

    assert inst.released
    assert inst.demod_freqs == [8000.0, 16000.0, 8000.0, 16000.0]
    assert inst.triggers[-1]["mode"] == "Normal"
    assert inst.triggers[-1]["source"] == "ProbeA"
    # First TRIGGER_CALIBRATION_FRAMES calls use wait_reacquire=False; settling + live use True
    assert inst.wait_reacquire_flags[: app.TRIGGER_CALIBRATION_FRAMES] == [False] * app.TRIGGER_CALIBRATION_FRAMES
    assert all(inst.wait_reacquire_flags[app.TRIGGER_CALIBRATION_FRAMES :])


def test_dual_mode_keeps_auto_trigger_and_skips_lo_switches(
    monkeypatch, tmp_path: Path
) -> None:
    holder = {}
    monkeypatch.setattr(app, "MultiInstrument", lambda *a, **kw: holder.setdefault("mim", _MockDualMIM(*a, **kw)))

    app.run_capture(
        ip_address="127.0.0.1",
        output_root=tmp_path,
        task_id="cap_dual",
        stop_event=threading.Event(),
        average_window=5,
        max_valid_cycles=3,
        capture_mode="dual",
    )

    mim = holder["mim"]
    assert mim.released
    assert mim.no_check_version is True
    assert mim.slots[1].demod_freqs == [8000.0]
    assert mim.slots[2].demod_freqs == [16000.0]
    assert mim.slots[1].triggers[-1]["mode"] == "Auto"
    assert mim.slots[2].triggers[-1]["mode"] == "Auto"


def test_session_holder_reuses_warm_connection_and_releases_on_error(
    monkeypatch, tmp_path: Path
) -> None:
    created = []

    def _make_inst(*_a, **_kw):
        inst = _MockSingleLockIn()
        created.append(inst)
        return inst

    monkeypatch.setattr(app, "LockInAmp", _make_inst)
    holder = app.MokuSessionHolder()

    for idx in (1, 2):
        app.run_capture(
            ip_address="127.0.0.1",
            output_root=tmp_path,
            task_id=f"warm_{idx}",
            stop_event=threading.Event(),
            average_window=5,
            max_valid_cycles=1,
            capture_mode="single",
            session_holder=holder,
        )

    assert len(created) == 1
    assert created[0].frontend_calls == 1
    assert holder.matches("127.0.0.1", "single")
    assert not created[0].released

    # Force a frame error -> session holder must release Moku ownership immediately
    created[0].get_data = lambda **_kw: {"time": np.array([0.0]), "ch1": np.array([0.0]), "ch2": np.array([0.0])}
    with pytest.raises(RuntimeError):
        app.run_capture(
            ip_address="127.0.0.1",
            output_root=tmp_path,
            task_id="warm_err",
            stop_event=threading.Event(),
            average_window=5,
            max_valid_cycles=1,
            capture_mode="single",
            session_holder=holder,
        )
    assert created[0].released
    assert not holder.matches("127.0.0.1", "single")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"capture_mode": "invalid"},
        {"window_write_every": 0},
        {"max_valid_cycles": 0},
    ],
)
def test_run_capture_validates_arguments(tmp_path: Path, kwargs: dict) -> None:
    with pytest.raises(ValueError):
        app.run_capture(
            ip_address="127.0.0.1",
            output_root=tmp_path,
            task_id="bad_args",
            stop_event=threading.Event(),
            **kwargs,
        )
