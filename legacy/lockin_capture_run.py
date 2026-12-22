"""Generate the Step 2 signal and continuously log Lock-In outputs to CSV."""

import argparse
import csv
import msvcrt
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Generator, List, Literal

import numpy as np
from moku.instruments import ArbitraryWaveformGenerator, LockInAmp, MultiInstrument

from legacy.sin_plus_ramp_gen import (
    AWG_MAX_AMPLITUDE_VPP,
    RAMP_AMPLITUDE_VPP,
    RAMP_FREQUENCY_HZ,
    SINE_AMPLITUDE_VPP,
    SINE_FREQUENCY_HZ,
    build_composite_lut,
)


LOCKIN_FILTER_HZ = 7000.0
LOCKIN_FILTER_SLOPE = "24dB"
LOCKIN_PHASE_DEG = 0.0
INPUT_ATTENUATION = "14dB"
CAPTURE_SPAN_S = 1.0 / RAMP_FREQUENCY_HZ
CSV_FIELDS = [
    "captured_at_utc",
    "time_s",
    "main_output",
    "main_value",
    "reference_frequency_hz",
    "reference_phase_deg",
    "filter_corner_hz",
    "filter_slope",
    "input_coupling",
    "input_impedance",
    "input_attenuation",
    "trigger_mode",
    "trigger_source",
    "time_span_s",
]


@dataclass(frozen=True)
class LockInFrame:
    captured_at_utc: str
    time_s: List[float]
    main_values: List[float]
    settings: Dict[str, str | float]
    time_span_s: float


def _read_frame(
    lockin: LockInAmp,
    settings: Dict[str, str | float],
) -> LockInFrame:
    data = lockin.get_data(wait_reacquire=True, timeout=60)
    time_s = np.asarray(data["time"], dtype=float)
    main_values = np.asarray(data["ch1"], dtype=float)
    if (
        len(time_s) < 16
        or len(main_values) != len(time_s)
        or np.ptp(time_s) <= 0
    ):
        raise RuntimeError("Lock-In returned an empty or invalid monitor frame.")

    return LockInFrame(
        captured_at_utc=datetime.now(timezone.utc).isoformat(),
        time_s=time_s.tolist(),
        main_values=main_values.tolist(),
        settings=settings,
        time_span_s=CAPTURE_SPAN_S,
    )


def iter_lockin_frames(
    ip_address: str,
    output_mode: Literal["x", "y", "r"] = "x",
    force_connect: bool = True,
) -> Generator[LockInFrame, None, None]:
    """Deploy the AWG and Lock-In in two slots, yielding monitor frames."""
    if output_mode not in ("x", "y", "r"):
        raise ValueError("output_mode must be 'x', 'y', or 'r'.")

    mim = None
    try:
        mim = MultiInstrument(
            ip_address,
            num_slots=2,
            force_connect=force_connect,
        )
        awg = mim.set_instrument(1, ArbitraryWaveformGenerator)
        lockin = mim.set_instrument(2, LockInAmp)
        mim.set_connections(
            connections=[
                {"source": "Slot1OutA", "destination": "Output1"},
                {"source": "Input1", "destination": "Slot2InA"},
            ]
        )

        lut_data, requested_vpp = build_composite_lut()
        output_vpp = min(requested_vpp, AWG_MAX_AMPLITUDE_VPP)
        awg.generate_waveform(
            channel=1,
            sample_rate="Auto",
            frequency=RAMP_FREQUENCY_HZ,
            amplitude=output_vpp,
            lut_data=lut_data,
            interpolation=True,
        )
        awg.enable_output(channel=1, enable=True)

        frontend = mim.set_frontend(
            channel=1,
            coupling="DC",
            impedance="1MOhm",
            attenuation=INPUT_ATTENUATION,
        )
        demodulation = lockin.set_demodulation(
            mode="Internal",
            frequency=SINE_FREQUENCY_HZ,
            phase=LOCKIN_PHASE_DEG,
        )
        filter_settings = lockin.set_filter(
            corner_frequency=LOCKIN_FILTER_HZ,
            slope=LOCKIN_FILTER_SLOPE,
        )

        if output_mode == "r":
            lockin.set_polar_mode(range="1Vpp")
            main_output, aux_output = "R", "Theta"
        else:
            main_output = output_mode.upper()
            aux_output = "Y" if output_mode == "x" else "X"
        lockin.set_outputs(main=main_output, aux=aux_output)

        settings: Dict[str, str | float] = {
            "main_output": main_output,
            "reference_frequency_hz": demodulation["frequency"],
            "reference_phase_deg": demodulation["phase"],
            "filter_corner_hz": filter_settings["corner_frequency"],
            "filter_slope": filter_settings["slope"],
            "input_coupling": frontend["coupling"],
            "input_impedance": frontend["impedance"],
            "input_attenuation": frontend["attenuation"],
            "trigger_mode": "Auto",
            "trigger_source": "ProbeA",
        }

        lockin.set_monitor(1, "MainOutput")
        lockin.set_timebase(-CAPTURE_SPAN_S / 2.0, CAPTURE_SPAN_S / 2.0)
        lockin.set_trigger(mode="Auto", source="ProbeA", level=0.0)
        while True:
            yield _read_frame(lockin, settings)
    finally:
        if mim is not None:
            mim.relinquish_ownership()


def append_frame_to_csv(frame: LockInFrame, csv_path: Path) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not csv_path.exists() or csv_path.stat().st_size == 0
    with csv_path.open("a", newline="", encoding="utf-8") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=CSV_FIELDS)
        if write_header:
            writer.writeheader()
        for index, time_s in enumerate(frame.time_s):
            writer.writerow(
                {
                    "captured_at_utc": frame.captured_at_utc,
                    "time_s": time_s,
                    "main_value": frame.main_values[index],
                    **frame.settings,
                    "time_span_s": frame.time_span_s,
                }
            )
        csv_file.flush()


def _quit_requested() -> bool:
    quit_requested = False
    while msvcrt.kbhit():
        if msvcrt.getwch().lower() == "q":
            quit_requested = True
    return quit_requested


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-mode",
        choices=("x", "y", "r"),
        default="x",
        help="select the single Main output to log (default: X)",
    )
    args = parser.parse_args()

    ip_address = os.getenv("MOKU_IP", "").strip()
    if not ip_address:
        print("Error: set MOKU_IP before running (e.g. $env:MOKU_IP='<MOKU_IP>').")
        return 2
    csv_path = Path(__file__).resolve().parent.parent / "work results" / "lock-in-out.csv"
    frames = iter_lockin_frames(ip_address, output_mode=args.output_mode)
    frame_count = 0
    _, requested_vpp = build_composite_lut()
    amplitude_scale = min(requested_vpp, AWG_MAX_AMPLITUDE_VPP) / requested_vpp

    print(f"Streaming Lock-In output to {csv_path}")
    print(
        f"Requested AWG: {SINE_AMPLITUDE_VPP:.3g} Vpp sine at "
        f"{SINE_FREQUENCY_HZ:.0f} Hz + {RAMP_AMPLITUDE_VPP:.3g} Vpp ramp at "
        f"{RAMP_FREQUENCY_HZ:.0f} Hz"
    )
    print(
        f"AWG output after {AWG_MAX_AMPLITUDE_VPP:.3g} Vpp total limit: "
        f"{SINE_AMPLITUDE_VPP * amplitude_scale:.3g} Vpp sine + "
        f"{RAMP_AMPLITUDE_VPP * amplitude_scale:.3g} Vpp ramp"
    )
    print(
        f"Lock-In reference: {SINE_FREQUENCY_HZ:.0f} Hz; "
        f"LPF: {LOCKIN_FILTER_HZ:.0f} Hz, {LOCKIN_FILTER_SLOPE}; "
        f"Main output: {args.output_mode.upper()}"
    )
    print("Press q to stop after the current frame and release Moku ownership.")
    try:
        for frame in frames:
            append_frame_to_csv(frame, csv_path)
            frame_count += 1
            if frame_count == 1 or frame_count % 10 == 0:
                print(
                    f"Saved {frame_count} frames; latest Main-output range="
                    f"{np.ptp(frame.main_values):.4g}"
                )
            if _quit_requested():
                print(f"Stopped after {frame_count} frames. CSV retained at {csv_path}")
                break
    finally:
        frames.close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
