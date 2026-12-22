# Moku:Go Lock-In Harmonic Acquisition

Python acquisition and live visualization suite for **Liquid Instruments Moku:Go**. It connects to a standalone `LockInAmp`, measures an **external waveform generator connected to Input 1**, demodulates **Polar R** serially at **1f (8 kHz)** and **2f (16 kHz)**, renders live dark-themed Tkinter/Matplotlib plots in millivolts (`mV`), and logs timestamped CSV datasets with per-stage timing telemetry.

> **New to this project?** Start with [Quick Start](#quick-start-windows) below, then follow the complete step-by-step [USER_GUIDE.md](USER_GUIDE.md).

---

## Project Structure

```text
moku-photonics-lab/
├── final_gui_and_acquisition_avg.py  # Primary GUI: rolling average (1–100) + raw + 100-frame dumps
├── unavg.py                          # Lightweight GUI: unaveraged single frames per folder only
├── requirements.txt                  # Core runtime dependencies
├── requirements-dev.txt              # Runtime + pytest testing dependencies
├── pyproject.toml                    # Package metadata & pytest configuration
├── .gitignore                        # Ignores venvs, caches, temp writes, Office lock files
├── README.md                         # Project overview, flowcharts, and quick start (this file)
├── USER_GUIDE.md                     # Detailed operator manual & troubleshooting guide
├── assets/                           # Flowchart, redacted GUI screenshot & Lock-In diagrams
│   ├── acquisition_flowchart.png
│   ├── GUI.png
│   ├── Lock-in_1f.png
│   ├── Lock-In_1f_Unaveraged.png
│   └── Lock-In_2f.png
├── Test/                             # Hardware smoke tests (requires live Moku:Go)
│   ├── moku_go_tester.py
│   └── moku_run.py
├── tests/                            # Automated offline unit tests (pytest)
│   ├── test_active_guis.py
│   ├── test_lockin_harmonics_gui.py
│   └── test_lockin_only_capture.py
├── legacy/                           # Retained historical & compatibility scripts
│   ├── README.md
│   ├── lockin_harmonics_gui.py
│   ├── lockin_only_capture.py
│   ├── lockin_capture_run.py
│   ├── sin_plus_ramp_gen.py
│   └── sin_plus_ramp_run.py
└── work results/                     # Outputs, lab notes, and sweep plots
    ├── README.md
    ├── lockin_only/                  # Active CSV & timing output directory (auto-pruned to 100 folders)
    ├── reports/                      # Dated Word lab reports (Dec 15–18, 2026)
    ├── sweep_plots/                  # Ramp-frequency sweep PNG captures (1 Hz – 100 Hz)
    ├── lock-in-out.csv               # Historical single-output Lock-In log
    └── sin_plus_ramp_capture.csv     # Historical MIM oscilloscope capture CSV
```

---

## System & Acquisition Flowcharts

### End-to-End Acquisition Pipeline Flowchart

![Moku:Go Lock-In Acquisition Flowchart](assets/acquisition_flowchart.png)

### Interactive Architecture Diagram (Mermaid)

```mermaid
flowchart LR
    EXT["External Waveform Generator"] -->|"BNC Cable"| IN1["Moku:Go Input 1"]
    IN1 --> LIA["Standalone LockInAmp"]
    LIA -->|"Monitor 1: Input1"| DATA["get_data - 1024 samples"]
    LIA -->|"Monitor 2: Polar R"| DATA
    DATA -->|"LAN or USB"| PC["Python Acquisition Thread"]
    PC -->|"Frame + Timing"| GUI["Tkinter + Matplotlib GUI"]
    PC -->|"Timestamped CSVs"| DISK["work results/lockin_only"]
```

### Interactive Pipeline Flow (Mermaid)

```mermaid
flowchart TD
    A["Launch GUI and Click Start Capture"] --> B["Reset Timing Tracker and Open task_timing.csv"]
    B --> C["Connect LockInAmp and Configure Frontend, Filter, Polar R, Monitors"]
    C --> D["Capture Unsaved Calibration Frame on Input 1"]
    D --> E{"Input 1 peak in -5 V to +5 V?"}
    E -->|"No"| ERR["Raise RuntimeError and Release Moku"]
    E -->|"Yes"| F["Set Rising-Edge Trigger on ProbeA and Discard Settling Frame"]
    F --> G["Acquire 1f at 8 kHz"]
    G --> H["Switch LO to 16 kHz, Discard Settling Frame, Acquire 2f"]
    H --> I["Validate Both 1024-Sample Frames and Create Timestamp Folder"]
    I --> J{"Capture Mode?"}
    J -->|"Averaged"| K["Save 1f_averaged, 2f_averaged, input.csv and Flush Raw Buffer"]
    J -->|"Unaveraged"| L["Save 1f.csv, 2f.csv, input.csv"]
    K --> M["Prune to Latest 100 Folders and Push Frame to GUI"]
    L --> M
    M -->|"Continue"| G
    M -->|"Stop or Limit"| N["Flush Raw Windows and Release Lock-In Ownership"]
    ERR --> O["Write timing_summary.csv and timing_summary.json"]
    N --> O
```

---

## Quick Start (Windows)

### 1. Prerequisites
- **Python 3.11+** (tested on Python `3.12.10`) with **Tkinter** enabled (included by default in the Windows Python installer).
- **Liquid Instruments `mokucli`** installed and available on `PATH` (or set `$env:MOKU_CLI_PATH`).
- **Moku:Go** powered on, connected to the PC, and reachable at its IP address (set via `$env:MOKU_IP` or entered in the GUI).
- **External waveform generator** connected to **Moku:Go Input 1** (keep peak voltage within `-5 V` to `+5 V`).

### 2. Create Environment & Install Dependencies
From the project root in **PowerShell**:

```powershell
python -m venv .venv-moku
.\.venv-moku\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements-dev.txt
```

### 3. Set Moku IP
Set your device's IP address in the environment (or type it into the **Moku IP** field in the GUI):

```powershell
$env:MOKU_IP = "<MOKU_IP>"
```

### 4. Run the Application

**Option A — Primary Averaged GUI** (rolling average 1–100 + raw comparison + 100-frame dumps):
```powershell
python final_gui_and_acquisition_avg.py
```
Optional flags:
```powershell
python final_gui_and_acquisition_avg.py --ip-address <MOKU_IP> --average-frames 25 --window-write-every 5
python final_gui_and_acquisition_avg.py --help
```

**Option B — Fast Unaveraged Folder-Only GUI** (single raw `1f`, `2f`, and `input` CSV per folder):
```powershell
python unavg.py
```
Optional flags:
```powershell
python unavg.py --ip-address <MOKU_IP> --output-root "work results\lockin_only"
python unavg.py --help
```

### 5. Run Tests
**Offline unit tests (no hardware required):**
```powershell
python -m pytest
```

**Hardware smoke tests (requires connected Moku:Go; loopback cable for WaveGen→Scope check):**
```powershell
python -m Test.moku_run
```

---

## Which Script Should I Run?

| Goal | Command |
|---|---|
| Standard live capture with rolling average (`1–100` frames) | `python final_gui_and_acquisition_avg.py` |
| Lowest-overhead capture saving only raw single frames per cycle | `python unavg.py` |
| Verify Moku:Go connectivity & hardware loopback | `python -m Test.moku_run` |
| Run offline automated unit tests | `python -m pytest` |
| Reproduce earlier historical experiments | See [legacy/README.md](legacy/README.md) |

---

## Visual Walkthrough

### Dark-Themed GUI (`final_gui_and_acquisition_avg.py`)
Live view showing `Moku IP`, `Avg Window`, zoom/reset controls, dynamic timing banner, millivolt (`mV`) scaling, per-graph peak/timing/frequency headers, pointer-only peak markers, and side-by-side `1f`/`2f` averaged and raw traces.

![Current Dark-Themed Lock-In GUI](assets/GUI.png)

### Lock-In Amplifier Hardware Block Diagrams

| Configuration | Preview |
|---|---|
| **8 kHz LO (1f), 800 Hz LPF** | ![Lock-In 1f Block Diagram](assets/Lock-in_1f.png) |
| **8 kHz LO (1f), 800 Hz LPF (Unaveraged)** | ![Lock-In 1f Unaveraged](assets/Lock-In_1f_Unaveraged.png) |
| **16 kHz LO (2f), 800 Hz LPF** | ![Lock-In 2f Averaged](assets/Lock-In_2f.png) |

---

## Default Lock-In Configuration

| Setting | `final_gui_and_acquisition_avg.py` | `unavg.py` |
|---|---|---|
| Input frontend | Input 1, DC, `1 MOhm`, `14 dB` attenuation | Input 1, DC, `1 MOhm`, `14 dB` attenuation |
| Monitors | Ch1: `Input1`, Ch2: `MainOutput` (Polar `R`) | Ch1: `Input1`, Ch2: `MainOutput` (Polar `R`) |
| Polar range & main gain | `10Vpp`, `+3 dB` | `10Vpp`, `+3 dB` |
| Internal LO references | `8 kHz` (`1f`), `16 kHz` (`2f`) | `8 kHz` (`1f`), `16 kHz` (`2f`) |
| Low-pass filter | `800 Hz`, `18 dB/oct` | `800 Hz`, `18 dB/oct` |
| Capture span (`CAPTURE_SPAN_S`) | `0.01 s` (`10 ms`) | `0.1 s` (`100 ms`) |
| Samples per frame | `1,024` (fixed by Moku `get_data()`) | `1,024` (fixed by Moku `get_data()`) |
| Rolling-average window | `1–100` frames (default `100`) | None (single raw frame per cycle) |
| Retained folders | Latest `100` timestamp folders | Latest `100` timestamp folders |

> **Sample count note:** Moku's `LockInAmp.get_data()` returns a fixed **1,024 samples** per frame; `set_timebase(0.0, CAPTURE_SPAN_S)` changes the time span, not the sample count.

---

## Output Directory Layout

Both active scripts write under `work results\lockin_only\`:

**Averaged mode (`final_gui_and_acquisition_avg.py`):**
```text
work results\lockin_only\
├── <YYYY-MM-DD_HH-MM-SS_ffffff>\
│   ├── input.csv             # 1 unaveraged Input 1 frame (matched to 1f cycle)
│   ├── 1f_averaged.csv       # Current rolling average for 1f
│   └── 2f_averaged.csv       # Current rolling average for 2f
├── raw_unaveraged_data\
│   ├── 1f_100_frames.csv     # Latest raw 1f frames (up to 100; flushed every 10 cycles & stop)
│   └── 2f_100_frames.csv     # Latest raw 2f frames (up to 100; flushed every 10 cycles & stop)
├── task_timing.csv           # Per-stage timing events for every run
├── timing_summary.csv        # Appended per-task summary table
└── timing_summary.json       # Latest task summary snapshot
```

**Unaveraged folder-only mode (`unavg.py`):**
```text
work results\lockin_only\
├── <YYYY-MM-DD_HH-MM-SS_ffffff>\
│   ├── input.csv
│   ├── 1f.csv
│   └── 2f.csv
├── task_timing.csv
├── timing_summary.csv
└── timing_summary.json
```

See [USER_GUIDE.md](USER_GUIDE.md#csv-output-schemas) for full column-by-column CSV schemas.

---

## Key Improvements & Bug Fixes Applied
- **Fixed timebase clamping bug:** `RollingTraceAverage` now detects mismatched timebase spans (e.g., cached `100 ms` frames loaded into a `10 ms` session) instead of silently clamping tail points with `np.interp`, and averaged plots now use their own `1f_avg_t` / `2f_avg_t` time axes.
- **Per-run timing tracker reset:** `LATEST_TIMING_TRACKER.reset()` is now called at the start of every `run_capture()` in both active scripts so `timing_summary.csv` and `timing_summary.json` reflect that run alone.
- **Input frame consistency:** `input.csv` now saves the same `1f` cycle's Input 1 trace shown on the live GUI (recording `lo_frequency_hz = 8000.0`).
- **Cycle limit enforcement:** `max_valid_cycles` / `max_valid_frames` is now honored inside the acquisition loop in both active scripts.
- **Cleaner UI polling:** `poll_ui()` skips redundant redraws/smoothing when idle.
- **Clean project layout:** Historical scripts moved to `legacy/`, reports to `work results/reports/`, sweep plots to `work results/sweep_plots/`, and dead monkey-patch code removed.

---

## Recorded Throughput Benchmarks (December 18, 2026)

### Averaged vs. Unaveraged (10 Hz ramp, 800 Hz LPF)

| Metric | 100-Frame Avg (`200515`) | 1-Frame Avg (`201157`) | Unaveraged Folder-Only (`202056`) |
|---|---:|---:|---:|
| Completed cycles | 122 | 122 | 150 |
| Avg `input` acquisition | 391.50 ms | 384.81 ms | 419.29 ms |
| Avg `1f` acquisition | 386.13 ms | 381.25 ms | 402.64 ms |
| Avg `2f` acquisition | 391.38 ms | 384.60 ms | 419.96 ms |
| Amortized time / folder | 2.3249 s | 2.2178 s | 2.0472 s |
| Effective rate | 0.4301 cyc/s | 0.4509 cyc/s | 0.4885 cyc/s |

### Ramp Frequency & LPF Cutoff Sweep

| Configuration | Cycles | Total (s) | Amortized (s/cycle) | Rate (cyc/s) | Avg `1f` (ms) | Avg `2f` (ms) |
|---|---:|---:|---:|---:|---:|---:|
| 10 Hz · LPF 800 Hz (100-avg) | 122 | 283.64 | 2.3249 | 0.4301 | 386.13 | 391.38 |
| 50 Hz · LPF 800 Hz (100-avg) | 154 | 321.42 | 2.0872 | 0.4791 | 266.21 | 275.21 |
| 100 Hz · LPF 1.7 kHz | 116 | 204.40 | 1.7620 | 0.5675 | 268.32 | 279.10 |
| **100 Hz · LPF 800 Hz (fastest)** | **144** | **240.24** | **1.6683** | **0.5994** | **266.39** | **280.56** |

> **Historical note:** Logs written before the Dec 22 fix accumulated `LATEST_TIMING_TRACKER` across multiple runs in the same GUI process. For pre-fix historical logs, derive per-run cycle counts directly from `task_timing.csv`.

---

## Development History Summary
- **Dec 15, 2026:** Initial Moku:Go connection, standalone scope, Multi-Instrument Mode, and BNC loopback verification (`work results/reports/15th Dec 2026.docx`).
- **Dec 16, 2026:** 10 Hz ramp + 8 kHz sine composite AWG LUT and single-output Lock-In CSV logging (`work results/reports/16th Dec 2026.docx`).
- **Dec 17, 2026:** Rolling averages, auto peak-based trigger calibration, GUI monitoring, and timing telemetry (`work results/reports/17th Dec 2026.docx`).
- **Dec 18, 2026:** Consolidated dark-themed external-Input-1 GUIs (`final_gui_and_acquisition_avg.py`, `unavg.py`), mV plots, zoom/pan, unaveraged folder-only mode, and ramp/LPF sweeps (`work results/reports/18th Dec 2026.docx`).
- **Dec 22, 2026:** Project reorganization (`legacy/`, `reports/`, `sweep_plots/`), `requirements.txt`, `pyproject.toml`, `USER_GUIDE.md`, Mermaid flowcharts, timebase/timing bug fixes, and active-GUI unit tests.

## Recommended Next Optimization
A single standalone `LockInAmp` must switch its internal LO frequency serially between `1f` and `2f` (discarding settling frames each switch). The highest-impact remaining software speedup is moving CSV writes, rolling-average updates, and folder pruning to a single background writer thread fed by a bounded `queue.Queue`.
