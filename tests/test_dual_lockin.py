"""Minimal standalone test script to verify 2-slot Multi-Instrument Mode (MIM)
with two LockInAmp instances (1f = 8 kHz, 2f = 16 kHz) on Moku:Go.

Usage:
    python tests/test_dual_lockin.py --ip <MOKU_IP>
    python tests/test_dual_lockin.py --ip <MOKU_IP> --frames 5 --timeout 15
"""

import argparse
import os
import sys
import time
from typing import Any, Dict, Tuple

import numpy as np
from moku.instruments import LockInAmp, MultiInstrument


F1_HZ = 8_000.0
F2_HZ = 16_000.0
FILTER_HZ = 800.0
FILTER_SLOPE = "18dB"
SPAN_S = 0.1


def _summarize_frame(label: str, data: Dict[str, Any]) -> Tuple[int, float, float]:
    t = np.asarray(data.get("time", []), dtype=float)
    y = np.asarray(data.get("ch1", []), dtype=float)
    if len(t) == 0 or len(y) == 0:
        raise RuntimeError(f"{label}: empty frame returned (keys={list(data.keys())})")
    return len(y), float(np.min(y)), float(np.max(y))


def _configure_slot_lockin(lockin: LockInAmp, freq_hz: float, label: str) -> None:
    print(f"[{label}] Configuring LockInAmp (LO={freq_hz:.1f} Hz, LPF={FILTER_HZ:.1f} Hz {FILTER_SLOPE})...")
    lockin.set_demodulation(mode="Internal", frequency=freq_hz, phase=0.0)
    lockin.set_filter(corner_frequency=FILTER_HZ, slope=FILTER_SLOPE)
    lockin.set_polar_mode(range="10Vpp")
    lockin.set_outputs(main="R", aux="Theta")
    lockin.set_gain(main=3.0, aux=0.0)
    lockin.set_monitor(1, "MainOutput")
    lockin.set_timebase(0.0, SPAN_S)
    lockin.set_trigger(mode="Auto", source="ProbeA", level=0.0)


def main() -> int:
    parser = argparse.ArgumentParser(description="Test 2-slot MIM dual LockInAmp on Moku:Go.")
    parser.add_argument("--ip", default=os.getenv("MOKU_IP", ""), help="Moku IP address (or set MOKU_IP)")
    parser.add_argument("--frames", type=int, default=3, help="Number of 1f+2f pairs to fetch")
    parser.add_argument("--timeout", type=float, default=15.0, help="get_data() timeout in seconds")
    args = parser.parse_args()
    if not args.ip.strip():
        parser.error("--ip or MOKU_IP environment variable is required.")

    mim = None
    try:
        print(f"Connecting MultiInstrument(ip={args.ip}, num_slots=2)...")
        t0 = time.perf_counter()
        mim = MultiInstrument(args.ip, num_slots=2, force_connect=True)
        print(f"  OK ({time.perf_counter() - t0:.2f}s)")

        print("Deploying Slot 1 -> LockInAmp (1f)...")
        lockin_1f = mim.set_instrument(1, LockInAmp)
        print("  OK")

        print("Deploying Slot 2 -> LockInAmp (2f)...")
        lockin_2f = mim.set_instrument(2, LockInAmp)
        print("  OK")

        print("Routing Input1 -> Slot1InA & Slot2InA...")
        mim.set_connections(
            connections=[
                {"source": "Input1", "destination": "Slot1InA"},
                {"source": "Input1", "destination": "Slot2InA"},
            ]
        )
        mim.set_frontend(channel=1, coupling="DC", impedance="1MOhm", attenuation="14dB")
        print("  OK")

        _configure_slot_lockin(lockin_1f, F1_HZ, "Slot1-1f")
        _configure_slot_lockin(lockin_2f, F2_HZ, "Slot2-2f")

        print(f"\nFetching {args.frames} frame pair(s) (wait_reacquire=True, timeout={args.timeout}s)...")
        for i in range(1, args.frames + 1):
            ts1 = time.perf_counter()
            d1 = lockin_1f.get_data(wait_reacquire=True, timeout=args.timeout)
            dt1 = (time.perf_counter() - ts1) * 1000.0
            n1, lo1, hi1 = _summarize_frame("Slot1-1f", d1)

            ts2 = time.perf_counter()
            d2 = lockin_2f.get_data(wait_reacquire=True, timeout=args.timeout)
            dt2 = (time.perf_counter() - ts2) * 1000.0
            n2, lo2, hi2 = _summarize_frame("Slot2-2f", d2)

            print(
                f"  Pair {i}/{args.frames} | "
                f"1f: {n1} pts [{lo1*1e3:.2f}, {hi1*1e3:.2f}] mV ({dt1:.1f} ms) | "
                f"2f: {n2} pts [{lo2*1e3:.2f}, {hi2*1e3:.2f}] mV ({dt2:.1f} ms)"
            )

        print("\nPASS: 2-slot MIM dual LockInAmp worked cleanly.")
        return 0
    except Exception as exc:
        print(f"\nFAIL: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        if mim is not None:
            try:
                mim.relinquish_ownership()
                print("Released Moku ownership.")
            except Exception as exc:
                print(f"Warning: failed to release ownership: {exc}", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())