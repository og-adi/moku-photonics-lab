"""Generate the configured sine-plus-ramp LUT on Moku:Go OUT1."""

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Generator, List, Tuple

import numpy as np
from moku.instruments import (
    ArbitraryWaveformGenerator,
    MultiInstrument,
    Oscilloscope,
)


SINE_FREQUENCY_HZ = 8000.0
RAMP_FREQUENCY_HZ = 10.0
SINE_AMPLITUDE_VPP = 0.3
RAMP_AMPLITUDE_VPP = 1.5
AWG_MAX_AMPLITUDE_VPP = 1.5
LUT_POINTS = 8192
SCOPE_SPAN_S = 1.0 / RAMP_FREQUENCY_HZ
SCOPE_MAX_POINTS = 4096


@dataclass(frozen=True)
class ScopeCapture:
    output_vpp: float
    amplitude_scale: float
    measured_vpp: float
    captured_at_utc: str
    time_s: List[float]
    ch1_v: List[float]
    ch2_v: List[float]


def build_composite_lut() -> Tuple[List[float], float]:
    """Return one normalized 10 Hz cycle and the Vpp needed to preserve its scale."""
    cycles_per_ramp = SINE_FREQUENCY_HZ / RAMP_FREQUENCY_HZ
    sine_cycles = int(round(cycles_per_ramp))
    if not np.isclose(cycles_per_ramp, sine_cycles):
        raise ValueError("The sine frequency must be an integer multiple of the ramp frequency.")

    phase = np.arange(LUT_POINTS, dtype=float) / LUT_POINTS
    sine_peak_v = SINE_AMPLITUDE_VPP #/ 2.0
    ramp_peak_v = RAMP_AMPLITUDE_VPP #/ 2.0
    sine = sine_peak_v * np.sin(2.0 * np.pi * sine_cycles * phase)
    ramp = ramp_peak_v * (2.0 * phase - 1.0)
    composite = sine + ramp

    peak_v = float(np.max(np.abs(composite)))
    normalized_lut = (composite / peak_v).tolist()
    return normalized_lut, 2.0 * peak_v


def generate_sin_plus_ramp(
    ip_address: str,
    force_connect: bool = True,
) -> Generator[ScopeCapture, None, None]:
    """Configure the output and yield oscilloscope frames until the caller stops."""
    mim = None
    try:
        mim = MultiInstrument(
            ip_address,
            num_slots=2,
            force_connect=force_connect,
        )
        awg = mim.set_instrument(1, ArbitraryWaveformGenerator)
        osc = mim.set_instrument(2, Oscilloscope)
        mim.set_connections(
            connections=[
                {"source": "Slot1OutA", "destination": "Output1"},
                {"source": "Input1", "destination": "Slot2InA"},
            ]
        )

        lut_data, requested_vpp = build_composite_lut()
        amplitude_vpp = min(requested_vpp, AWG_MAX_AMPLITUDE_VPP)
        amplitude_scale = amplitude_vpp / requested_vpp
        awg.generate_waveform(
            channel=1,
            sample_rate="Auto",
            frequency=RAMP_FREQUENCY_HZ,
            amplitude=amplitude_vpp,
            lut_data=lut_data,
            interpolation=True,
        )
        awg.enable_output(channel=1, enable=True)

        half_span = SCOPE_SPAN_S / 2.0
        osc.set_timebase(
            -half_span,
            half_span,
            max_length=SCOPE_MAX_POINTS,
        )
        while True:
            data = osc.get_data(wait_reacquire=True)
            time = np.asarray(data["time"], dtype=float)
            ch1 = np.asarray(data["ch1"], dtype=float)
            ch2 = np.asarray(data["ch2"], dtype=float)
            if (
                len(time) < 16
                or len(ch1) != len(time)
                or len(ch2) != len(time)
                or np.ptp(time) <= 0
            ):
                raise RuntimeError("Oscilloscope returned an empty or insufficient data frame.")

            yield ScopeCapture(
                output_vpp=amplitude_vpp,
                amplitude_scale=amplitude_scale,
                measured_vpp=float(np.ptp(ch1)),
                captured_at_utc=datetime.now(timezone.utc).isoformat(),
                time_s=time.tolist(),
                ch1_v=ch1.tolist(),
                ch2_v=ch2.tolist(),
            )
    finally:
        if mim is not None:
            mim.relinquish_ownership()