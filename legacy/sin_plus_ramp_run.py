"""CLI runner for the Moku:Go sine-plus-ramp output."""

import csv
import os
import sys
from pathlib import Path

from legacy.sin_plus_ramp_gen import (
    RAMP_AMPLITUDE_VPP,
    RAMP_FREQUENCY_HZ,
    SINE_AMPLITUDE_VPP,
    SINE_FREQUENCY_HZ,
    ScopeCapture,
    generate_sin_plus_ramp,
)


def append_scope_capture_csv(capture: ScopeCapture, csv_path: Path) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not csv_path.exists() or csv_path.stat().st_size == 0
    with csv_path.open("a", newline="", encoding="utf-8") as csv_file:
        writer = csv.writer(csv_file)
        if write_header:
            writer.writerow(["captured_at_utc", "time_s", "ch1_v", "ch2_v"])
        writer.writerows(
            (
                capture.captured_at_utc,
                time_s,
                ch1_v,
                ch2_v,
            )
            for time_s, ch1_v, ch2_v in zip(
                capture.time_s,
                capture.ch1_v,
                capture.ch2_v,
            )
        )
        csv_file.flush()


def main() -> int:
    ip_address = os.getenv("MOKU_IP", "").strip()
    if not ip_address:
        print("Error: set MOKU_IP before running (e.g. $env:MOKU_IP='<MOKU_IP>').")
        return 2
    csv_path = Path(__file__).resolve().parent.parent / "work results" / "sin_plus_ramp_capture.csv"
    captures = generate_sin_plus_ramp(ip_address)
    frame_count = 0

    print(f"Streaming Moku:Go scope data to {csv_path}")
    print(
        f"Requested sine/ramp: {SINE_AMPLITUDE_VPP:.2f} Vpp at "
        f"{SINE_FREQUENCY_HZ:.0f} Hz / {RAMP_AMPLITUDE_VPP:.1f} Vpp at "
        f"{RAMP_FREQUENCY_HZ:.0f} Hz"
    )
    print("Press Ctrl+C to pause acquisition; the next run will append to this CSV.")
    try:
        for capture in captures:
            append_scope_capture_csv(capture, csv_path)
            frame_count += 1
            if frame_count == 1 or frame_count % 10 == 0:
                print(
                    f"Saved {frame_count} frames; latest ch1 Vpp "
                    f"{capture.measured_vpp:.3f} V"
                )
    except KeyboardInterrupt:
        print(f"\nPaused after saving {frame_count} frames. CSV retained at {csv_path}")
    finally:
        captures.close()
    print(f"  CSV saved: {csv_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
