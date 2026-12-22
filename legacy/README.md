# Legacy & Historical Scripts

These scripts are preserved for reference, automated test coverage, and historical reproduction. **Do not use them for the active external-Input-1 workflow** — use `final_gui_and_acquisition_avg.py` or `unavg.py` from the project root instead.

| Script | Purpose | How to run (from project root) |
|---|---|---|
| `lockin_harmonics_gui.py` | Earlier pure-Tkinter 3-column GUI with daily CSVs and migration logic (covered by `tests/test_lockin_harmonics_gui.py`). | `python -m legacy.lockin_harmonics_gui` |
| `lockin_only_capture.py` | Earlier launcher / CLI capture tool with minimal CSV output (covered by `tests/test_lockin_only_capture.py`). | `python -m legacy.lockin_only_capture --cli` |
| `sin_plus_ramp_gen.py` | Builds the 8,192-point LUT combining a 10 Hz ramp and 8 kHz sine on the Moku AWG. | Imported by `sin_plus_ramp_run.py` and `lockin_capture_run.py` |
| `sin_plus_ramp_run.py` | Multi-Instrument Mode (AWG + Oscilloscope) loopback runner writing `work results/sin_plus_ramp_capture.csv`. | `python -m legacy.sin_plus_ramp_run` |
| `lockin_capture_run.py` | Multi-Instrument Mode (AWG + Lock-In) single-output CSV logger (`X`, `Y`, or `R`) writing `work results/lock-in-out.csv`. | `python -m legacy.lockin_capture_run --output-mode r` |

> **Hardware note:** `sin_plus_ramp_run.py` and `lockin_capture_run.py` require a physical BNC loopback cable connecting **Output 1 → Input 1** on the Moku:Go.
> Also note that `sin_plus_ramp_gen.py` currently leaves `#/ 2.0` commented out on lines 44–45, so its requested composite peak-to-peak amplitude (3.6 Vpp) is scaled down to `AWG_MAX_AMPLITUDE_VPP = 1.5 Vpp`.
