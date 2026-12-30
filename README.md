# <img src="assets/photodetector_icon.png" width="34" align="absmiddle" alt="Photodetector Icon"/> Moku:Go Photonics Lab, IITGN

Real-time **Moku:Go Lock-In Amplifier (`1f` / `2f`)** acquisition, visualization, and **calibration-free HITRAN H₂O WMS-1f Voigt autofitting** suite for **Moku:Go Photonics Lab, IITGN**.

> **New here?** Read the 30-second overview right below, follow [Quick Start](#quick-start-windows) to launch in 2 minutes, and see [USER_GUIDE.md](USER_GUIDE.md) for the full operator manual.

---

## How It Works (30-Second Overview)

1. **Auto-Detect & Acquire:** Plug an external waveform generator (ramp + sine modulation) into **Moku:Go Input 1**. The GUI automatically detects both the modulation frequency (`250 Hz–500 kHz`) and ramp frequency (`0.5–250 Hz`), scales the timebase and low-pass filter, locks the trigger near the peak, and captures `1f` and `2f` Lock-In traces (`single` or `1.6×` faster 2-slot `dual` mode).
2. **Isolate, Smooth & Align:** Each frame automatically removes the ramp flyback spike, crops strictly to the **pure `1f` dispersive sine and `2f` Gaussian curve** (`~369` pts, `--no-isolate` to disable), aligns via FFT cross-correlation, smooths with **Adaptive EMA**, and animates smoothly at `~13 ms/frame`.
3. **Auto-Process & Save Everything:** On a background thread (`~289 ms/frame` steady-state, so live acquisition never slows down), every captured timestamp folder saves **all 8 files**: raw traces, averaged traces, frame metadata, and the fitted H₂O **pressure + mole fraction** (`wms_fit.json` + `wms_fit_plot.png`). At the end of every run, a complete **Timing Report** (`timing_report.md`, `timing_summary.json`, `timing_summary.csv`) is generated automatically.

### Which Mode Should I Use?

| Goal | Command |
| --- | --- |
| **Best accuracy & live Input 1 trace** *(default)* | `python final_gui_and_acquisition_avg.py` |
| **Fastest throughput** (`1.60×` faster, 2-slot MIM) | `python final_gui_and_acquisition_avg.py --mode dual` |
| **Capture only** (skip automatic WMS fitting) | `python final_gui_and_acquisition_avg.py --no-auto-wms-fit` |
| **Lightweight raw-only GUI** (no averaging/fitting) | `python unavg.py --ip-address <MOKU_IP>` |
| **Fit an already-saved folder offline** | `python wms_autofit.py --folder "work results\lockin_only\<timestamp>"` |

---

## Project Structure

```text
moku-photonics-lab/
├── final_gui_and_acquisition_avg.py  # Primary GUI: Photonics Lab · Photodetector (auto-freq, single/dual, Adaptive EMA, auto WMS fit)
├── wms_autofit.py                    # Calibration-free HITRAN H₂O (~7185.6 cm⁻¹) WMS-1f Voigt autofitting (pure NumPy + stdlib)
├── unavg.py                          # Lightweight GUI: unaveraged single frames per folder only
├── calibration/                      # All 4 real WMS spectroscopy calibration assets
│   ├── README.md
│   ├── HITRAN_isolated_hotline_watervapour.xlsx
│   ├── Psi_1.xlsx
│   ├── Del_nu.csv
│   └── Resonator.xlsx
├── requirements.txt                  # Core runtime dependencies
├── requirements-dev.txt              # Runtime + pytest testing dependencies
├── pyproject.toml                    # Package metadata & pytest configuration
├── .gitignore                        # Ignores venvs, caches, temp writes, raw lab data & reports
├── README.md                         # Overview, flowcharts, benchmarks, and test guide (this file)
├── USER_GUIDE.md                     # Detailed operator manual & troubleshooting guide
├── assets/                           # Icon, GUI screenshots, flowcharts, graphs & EMA demo videos
│   ├── photodetector_icon.png        # App emblem (256×256 PNG)
│   ├── photodetector_icon.ico        # Multi-resolution Windows icon (16–256 px)
│   ├── GUI_updated.png               # Current Photonics Lab · Photodetector GUI (IP redacted)
│   ├── updated_gui.mp4               # Live recording of the updated GUI & smooth transitions
│   ├── GUI.png                       # Previous GUI screenshot (retained for reference)
│   ├── acquisition_flowchart.png     # Updated dual-mode acquisition & rendering pipeline flowchart
│   ├── single_vs_dual_timing.png     # Real Moku:Go single vs. dual timing comparison chart
│   ├── adaptive_ema_demo.png         # Adaptive EMA step-response & peak-tracking comparison
│   ├── comparative_ema_test.mp4      # EMA vs. SMA comparative animation clip
│   ├── ema_test_with_adc_gaussian_noise.mp4  # EMA response with 10-bit ADC + Gaussian noise
│   ├── Lock-in_1f.png                # 1f Lock-In hardware block diagram
│   ├── Lock-In_1f_Unaveraged.png     # 1f unaveraged hardware block diagram
│   └── Lock-In_2f.png                # 2f Lock-In hardware block diagram
├── tests/                            # Automated offline pytest suite + manual dual-MIM probe
│   ├── test_adaptive_ema.py          # AdaptiveEMATraceAverage (noise, jumps, ADC floor, validation)
│   ├── test_alignment_and_trigger.py # Trough roll, FFT xcorr alignment & near-peak trigger
│   ├── test_session_and_modes.py     # Warm session reuse, single vs. dual modes & error release
│   ├── test_storage_and_timing.py    # Async writer (8-file folders w/ auto WMS), tail-only reader, pruning & timing telemetry
│   ├── test_auto_freq_detect.py      # Unaliased carrier/ramp auto-detection, mid-run shift tracking & timebase restore
│   ├── test_dual_drift_watcher.py    # Passive dual drift watcher, cycle-10 safety check & no-op recal skip
│   ├── test_isolate_curves.py        # Flyback removal & pure 1f sine / 2f Gaussian curve isolation
│   ├── test_wms_autofit.py           # Pure-NumPy HITRAN Voigt autofit, Del_nu.csv loading & JSON/plot export
│   ├── test_active_guis.py           # End-to-end integration tests for active GUIs
│   ├── test_lockin_harmonics_gui.py  # Legacy harmonics GUI tests
│   ├── test_lockin_only_capture.py   # Legacy capture tests
│   └── test_dual_lockin.py           # Manual live-hardware 2-slot MIM probe (CLI)
├── Test/                             # Hardware smoke tests (requires live Moku:Go)
│   ├── moku_go_tester.py
│   └── moku_run.py
├── legacy/                           # Retained historical & prototype scripts
│   ├── README.md
│   ├── adaptive_EMA_test.py          # Interactive EMA vs. SMA prototype sandbox
│   ├── lockin_harmonics_gui.py
│   ├── lockin_only_capture.py
│   ├── lockin_capture_run.py
│   ├── sin_plus_ramp_gen.py
│   └── sin_plus_ramp_run.py
└── work results/                     # Local runtime outputs (gitignored raw CSVs & reports)
    └── README.md
```

---

## Visual Walkthrough

### Current GUI — Photonics Lab · Photodetector (`final_gui_and_acquisition_avg.py`)

Features the custom photodiode icon, branded header with live **connection status pill** (`○ Disconnected` / `◌ Connecting` / `● Connected (warm)` / `● Acquiring`), framed control bar (`Moku IP`, `Mode`, `EMA α`, `Roll to Trough`, `Start`, `Stop`, `Disconnect`, zoom/reset), live `ACQUISITION TIMING` card, millivolt (`mV`) scaling, smooth **0.28 s ease-out cubic blit transitions (`~13.3 ms/frame`)**, gliding red peak markers, and jump-detection badges (`FAST α=0.85 | z=...`).

![Photonics Lab · Photodetector Updated GUI](assets/GUI_updated.png)

> Live screen recording showing smooth blitted transitions & real-time acquisition: [assets/updated_gui.mp4](assets/updated_gui.mp4).

### Real Moku:Go Single vs. Dual Timing Comparison

Measured directly from live Moku:Go hardware runs on December 23, 2026 (`task_timing.csv`):

![Single vs Dual Timing Comparison](assets/single_vs_dual_timing.png)

### Adaptive EMA Change-Point Response

Compares `AdaptiveEMATraceAverage` (`α=0.25` steady, `α=0.85` on `z > 4σ` jumps, calibrated to the 12-bit Moku:Go 10 Vpp ADC floor `σ ≈ 0.705 mV`) against a standard moving average on a sudden step shift and a single-frame glitch:

![Adaptive EMA Demo](assets/adaptive_ema_demo.png)

> Interactive animation recordings are also included in [assets/comparative_ema_test.mp4](assets/comparative_ema_test.mp4) and [assets/ema_test_with_adc_gaussian_noise.mp4](assets/ema_test_with_adc_gaussian_noise.mp4).

### Lock-In Amplifier Hardware Block Diagrams

| Configuration                              | Preview                                                    |
| ------------------------------------------ | ---------------------------------------------------------- |
| **8 kHz LO (1f), 800 Hz LPF**              | ![Lock-In 1f Block Diagram](assets/Lock-in_1f.png)         |
| **8 kHz LO (1f), 800 Hz LPF (Unaveraged)** | ![Lock-In 1f Unaveraged](assets/Lock-In_1f_Unaveraged.png) |
| **16 kHz LO (2f), 800 Hz LPF**             | ![Lock-In 2f Averaged](assets/Lock-In_2f.png)              |

---

## System Flowchart

![Moku:Go Photonics Lab, IITGN — Acquisition & Rendering Flowchart](assets/acquisition_flowchart.png)

---

## Speed at a Glance

See the visual chart above ([assets/single_vs_dual_timing.png](assets/single_vs_dual_timing.png)). Every live run writes its own detailed per-stage breakdown to `work results\lockin_only\timing_report.md`.

| What You Care About | `single` Mode | `dual` Mode (Recommended) | Plain-English Takeaway |
| --- | ---: | ---: | --- |
| **Acquisition (`1f + 2f`)** | `1.16 s` | **`0.55–0.83 s`** | `dual` is **`1.4–2.1×` faster** (no LO switching) |
| **Processing (`Disk + WMS & PNG`)** | `~0.67 s`* | **`0.67 s`** | `45 ms` disk (8 files) + `627 ms` WMS fit & PNG |
| **Final Total / Cycle *(Live, Overlapped)*** | **`~1.16 s`** | **`~0.83 s`** *(short: `0.55 s`)* | Processing finishes **before** the next frame arrives |
| **Final Total / Cycle *(Sequential `Acq + Proc`)*** | **`~1.83 s`** | **`1.50 s`** *(short: `1.08 s`)* | Back-to-back sum (`828 + 672 = 1,500 ms` sustained) |
| **100-frame rolling CSV flush** | `18.6 ms` | **`4.2–18.6 ms`** | Down from `559 ms` (**`30–133×` faster**, every 50 cycles) |
| **Auto Freq check (every 10 cyc)** | `—` | **`1.47 s`** *(2 probes)* | Down from `1.79 s`; skips recal when unchanged (`95%+` hit rate) |
| **Live GUI plot update** | `13 ms` | **`13 ms`** | Smooth `60 fps` blitted glide (down from `160 ms`) |
| **Startup / Stop → Start** | `9.3 s` / **`< 0.5 s`** | `~12–15 s` / **`< 0.5 s`** | Warm session stays alive until you click **Disconnect** |
| **Input 1 & Trigger** | Live every frame (`Normal` peak lock) | Cal ref (`Auto` peak lock + xcorr) | Pick `single` for live `Input 1`; `dual` for speed |

*(\*`single` acquisition is from the Dec 23 live run; `dual` sustained numbers come from the **1,050-cycle, 17.9-minute** Dec 30 live run `20261230_194722_445958` (`0.978 cyc/s` end-to-end incl. 107 auto-freq checks & 6 cal frames).)*

---

## Quick Start (Windows)

### 1. Prerequisites

- **Python 3.11+** (tested on `3.12.10`) with **Tkinter** enabled.
- **Liquid Instruments `mokucli`** on `PATH` (or set `$env:MOKU_CLI_PATH`).
- **Moku:Go** powered on and reachable at its IP address (set via `$env:MOKU_IP` or entered in the GUI).
- **External waveform generator** connected to **Moku:Go Input 1** (peak voltage within `-5 V` to `+5 V`).

### 2. Create Environment & Install Dependencies

```powershell
python -m venv .venv-moku
.\.venv-moku\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements-dev.txt
```

### 3. Set Moku IP & Run

```powershell
$env:MOKU_IP = "<MOKU_IP>"
python final_gui_and_acquisition_avg.py
```

Common CLI options:

```powershell
# Start directly in fast 2-slot dual MIM mode
python final_gui_and_acquisition_avg.py --mode dual

# Custom Adaptive EMA tuning & visual x-axis offset
python final_gui_and_acquisition_avg.py --ema-alpha 0.25 --ema-fast-alpha 0.85 --ema-jump-sigma 4.0 --display-offset-ms 0.0

# Lightweight unaveraged folder-only GUI
python unavg.py --ip-address <MOKU_IP>

# Show all options
python final_gui_and_acquisition_avg.py --help
```

---

## Testing Individual Capabilities

Run **all offline tests** at once:

```powershell
python -m pytest -v
```

Or test **any individual capability** in isolation (no Moku hardware required):

| Capability | Command | What It Verifies |
| --- | --- | --- |
| **Adaptive EMA** | `pytest tests/test_adaptive_ema.py -v` | 12-bit ADC noise floor, Gaussian suppression, `z > 4σ` jump acceleration, `min_frames_for_jump`, timebase reset, param validation |
| **Alignment & Trigger** | `pytest tests/test_alignment_and_trigger.py -v` | Bias-free raw trough detection, circular rolling, FFT cross-correlation lag lock, near-peak `Normal` trigger clamping & fallback |
| **Sessions & Modes** | `pytest tests/test_session_and_modes.py -v` | `MokuSessionHolder` warm reuse & error release, `single` ping-pong LO + `wait_reacquire=True`, `dual` MIM `Auto` trigger + zero LO switches |
| **Storage & Timing** | `pytest tests/test_storage_and_timing.py -v` | Tail-only raw CSV reader & sorting, hydration, folder pruning, `_AsyncDiskWriter` (all 8 per-frame files incl. `wms_fit.json` & `wms_fit_plot.png`), `TimingLog`, JSON/CSV reports |
| **Auto Frequency Detection** | `pytest tests/test_auto_freq_detect.py -v` | Unaliased carrier (`250 Hz–500 kHz`) & ramp (`0.5–250 Hz`) detection, mid-run shift tracking, `try...finally` timebase restore |
| **Dual Drift Watcher** | `pytest tests/test_dual_drift_watcher.py -v` | Passive `xcorr`/collapse drift trigger, cycle-10 fast safety check & no-op recalibration skip |
| **Pure Curve Isolation** | `pytest tests/test_isolate_curves.py -v` | Flyback spike removal, constant-length `1f` sine / `2f` Gaussian crop, jitter & flat-trace safety |
| **WMS-1f Voigt Autofitting** | `pytest tests/test_wms_autofit.py -v` | Real `HITRAN`/`Psi_1`/`Del_nu.csv`/`Resonator` loading, quadrature accuracy, synthetic ground-truth recovery, folder JSON/PNG output |
| **Active GUI Integration** | `pytest tests/test_active_guis.py -v` | End-to-end runs of `final_gui_and_acquisition_avg.py` and `unavg.py`, 8-file folder checks, cached payload & label formatting |
| **Legacy Compatibility** | `pytest tests/test_lockin_harmonics_gui.py tests/test_lockin_only_capture.py -v` | Historical script regression coverage |

**Live-hardware probes (requires connected Moku:Go + `$env:MOKU_IP`):**

```powershell
# Standalone connectivity, WaveGen→Scope loopback & MIM check
python -m Test.moku_run

# 2-slot MIM dual LockInAmp direct probe
python tests/test_dual_lockin.py --ip <MOKU_IP> --frames 5 --timeout 15
```

---

## WMS-1f Voigt Autofitting (`wms_autofit.py`)

Built directly from pure **NumPy + Python stdlib** (no `scipy`, `pandas`, or `openpyxl` required) with all 4 real calibration assets in [`calibration/`](calibration/README.md):

- **Automatically during acquisition:** Enabled by default (`DEFAULT_AUTO_WMS_FIT = True`). On the background `_AsyncDiskWriter` thread — using cached calibration tables, warm-started Nelder–Mead, and thread-safe `FigureCanvasAgg` rendering (**~289 ms/frame** steady-state, >2.5× faster than `dual` mode's `725 ms/cycle`) — every timestamp folder receives `wms_fit.json` and `wms_fit_plot.png` before pruning. Pass `--no-auto-wms-fit` to disable.
- **On-demand in the GUI:** Click **`Fit 1f`** on the toolbar of `final_gui_and_acquisition_avg.py` to open the dark-themed Voigt fit + residual popup.
- **From the CLI:**
  ```powershell
  # Fit a captured timestamp folder (writes wms_fit.json + wms_fit_plot.png inside the folder)
  python wms_autofit.py --folder "work results\lockin_only\<YYYY-MM-DD_HH-MM-SS_ffffff>"

  # Fit standalone CSV traces
  python wms_autofit.py --r1f R1f.csv --r2f R2f.csv --pd PD_output.csv
  ```
- **Default cell constants (`wms_autofit.py`):** `DEFAULT_PATH_LENGTH_CM = 18.5` (`18.5 cm`), `DEFAULT_TEMPERATURE_C = 23` (`23 °C`), `DEFAULT_FSR_HZ = 0.4095e9` (`0.4095 GHz`). Override on the CLI via `--path-length-cm` and `--temperature-c`.
- **Calibration assets (`calibration/`):** `HITRAN_isolated_hotline_watervapour.xlsx` (15 H₂O lines near `7185.6 cm⁻¹`), `Psi_1.xlsx` (IM–FM phase shift), `Del_nu.csv` (FM modulation amplitude, `50–250 mV` → `6.0–9.0 GHz`), and `Resonator.xlsx` (Fabry–Pérot etalon trace, `FSR = 0.4095 GHz`).
- **Fallback safety:** `fit_acquisition_folder()` automatically uses `1f_averaged.csv`/`2f_averaged.csv` when available and falls back to `1f_raw.csv`/`2f_raw.csv` otherwise.

---

## Default Lock-In Configuration

| Setting | `final_gui_and_acquisition_avg.py` | `unavg.py` |
| --- | --- | --- |
| Input frontend | Input 1, DC, `1 MOhm`, `14 dB` attenuation | Input 1, DC, `1 MOhm`, `14 dB` attenuation |
| Polar range & main gain | `10Vpp`, `+3 dB` | `10Vpp`, `+3 dB` |
| Internal LO references | `8 kHz` (`1f`), `16 kHz` (`2f`) | `8 kHz` (`1f`), `16 kHz` (`2f`) |
| Low-pass filter | `800 Hz`, `18 dB/oct` | `800 Hz`, `18 dB/oct` |
| Capture span (`CAPTURE_SPAN_S`) | `0.1 s` (`100 ms`, 2 cycles @ 20 Hz ramp) | `0.1 s` (`100 ms`) |
| Samples per frame | `1,024` (fixed by Moku `get_data()`) | `1,024` (fixed by Moku `get_data()`) |
| Averaging method | Adaptive EMA (`α=0.25`, `fast_α=0.85`, `4σ`) | None (single raw frame per cycle) |
| Retained folders | Latest `100` timestamp folders | Latest `100` timestamp folders |
| GUI animation | `0.28 s` ease-out cubic, blitted (`~13.3 ms/f`) | Exponential smoothing (`α=0.32`, `33 ms` tick) |

---

## Output Directory Layout

Both active scripts write under `work results\lockin_only\` (gitignored by default):

```text
work results\lockin_only\
├── <YYYY-MM-DD_HH-MM-SS_ffffff>\
│   ├── input.csv             # Input 1 photodetector frame (live in single mode; cal reference in dual mode)
│   ├── 1f_averaged.csv       # Adaptive EMA output for 1f (1f.csv in unavg.py)
│   ├── 2f_averaged.csv       # Adaptive EMA output for 2f (2f.csv in unavg.py)
│   ├── 1f_raw.csv            # Raw single-frame 1f trace for this cycle
│   ├── 2f_raw.csv            # Raw single-frame 2f trace for this cycle
│   ├── frame_meta.json       # Frame metadata (freqs, ramp, LPF, span, EMA state, trigger, peak metrics)
│   ├── wms_fit.json          # Auto-saved processed fit (pressure, H₂O %, R², RMSE & calibration sources)
│   └── wms_fit_plot.png      # Auto-saved dark-themed Voigt fit & residual plot
├── raw_unaveraged_data\      # (avg GUI only) rolling latest 100 raw frames per harmonic (restart hydration)
│   ├── 1f_100_frames.csv
│   └── 2f_100_frames.csv
├── task_timing.csv           # Per-stage timing events for every run
├── timing_report.md          # Auto-generated Markdown table (Acq, Disk, WMS Processing & Total Time)
├── timing_summary.csv        # Appended per-task summary table (incl. processing & total cycle metrics)
└── timing_summary.json       # Latest task summary snapshot (incl. processing_summary & stage_stats)
```

See [USER_GUIDE.md](USER_GUIDE.md#6-understanding-the-output-files--csv-schemas) for full CSV schemas.

| File in Timestamp Folder | What It Contains |
| --- | --- |
| `input.csv` | Raw `Input 1` photodetector trace (live in `single`, calibration reference in `dual`) |
| `1f_averaged.csv` / `2f_averaged.csv` | Adaptive EMA-filtered harmonic traces |
| `1f_raw.csv` / `2f_raw.csv` | Unaveraged single-frame harmonic traces for that exact cycle |
| `frame_meta.json` | Frequencies, ramp, LPF, span, EMA jump state, trigger note, and peak mV / time |
| `wms_fit.json` | Auto-fitted pressure (`atm` / `bar`), H₂O %, `R²`, `RMSE`, calibration sources & warnings |
| `wms_fit_plot.png` | Dark-themed normalized `R1f` Voigt model fit & residual plot |

---

## Recent Optimizations & Key Fixes (Dec 23, 2026)

- **Adaptive EMA engine:** Replaced static moving average with `AdaptiveEMATraceAverage` calibrated to Moku:Go's 12-bit 10 Vpp ADC floor (`σ ≈ 0.705 mV`), plus parameter validation and restart hydration from raw window CSVs.
- **2-slot MIM `dual` mode + trigger fix:** Fixed the 1-monitor-channel crash and the 60 s `Normal`-trigger timeout on `MainOutput` (`Auto` trigger + sequential HTTP `get_data()` + per-harmonic FFT circular cross-correlation).
- **Bias-free trough alignment:** Fixed a `+12`-sample boxcar smoothing shift in `_find_ramp_trough_index()` by refining the trough minimum directly on the raw ramp around the flyback drop.
- **Faster Moku connection:** Added `no_check_version=True` (cold `single` startup reduced from `13.31 s` → **`9.25 s`**), reduced calibration from 5 → 2 frames (`4` full 20 Hz ramp periods), and added `MokuSessionHolder` warm session reuse (`< 0.5 s` Stop → Start restarts).
- **Smooth blitted transitions:** Replaced stalling `160 ms` full TkAgg redraws with Matplotlib blitting (**`13.29 ms/frame`**, ~12× faster) and `0.28 s` ease-out cubic interpolation that glides both traces and peak markers.
- **Photonics Lab · Photodetector UI:** Added custom photodiode `.png`/`.ico` app icon (window + Windows taskbar), branded header, live connection pill, framed toolbar, **Disconnect** button, and cohesive dark theme.
- **Security & hygiene:** Removed hardcoded IP defaults and redacted IP text from `assets/GUI_updated.png`; raw lab data remains gitignored.

---

## Development History

- **Dec 15, 2026:** Initial Moku:Go connection, scope, Multi-Instrument Mode, and loopback verification.
- **Dec 16, 2026:** 10 Hz ramp + 8 kHz sine composite AWG LUT and single-output Lock-In CSV logging.
- **Dec 17, 2026:** Rolling averages, peak-based trigger calibration, GUI monitoring, and timing telemetry.
- **Dec 18, 2026:** Consolidated dark-themed external-Input-1 GUIs (`final_gui_and_acquisition_avg.py`, `unavg.py`), mV plots, zoom/pan, and ramp/LPF sweeps.
- **Dec 22, 2026:** Repo reorganization (`legacy/`, `tests/`), `requirements.txt`, `pyproject.toml`, `USER_GUIDE.md`, and initial Mermaid flowcharts.
- **Dec 23, 2026:** Async disk writer, ping-pong LO switching, Adaptive EMA, 2-slot MIM `dual` mode, FFT trough/phase alignment, warm session reuse, blitted animations, **Photonics Lab · Photodetector** rebrand & icon, real benchmark charts, and modular capability tests.
- **Dec 29, 2026:** Automatic unaliased carrier/ramp detection with dynamic timebase scaling & mid-run tracking, `dual`-mode near-peak `MainOutput` `Auto` trigger lock, live `RAMP`/`1f`/`2f`/`LPF`/`SPAN`/`TRIG` badges, fast disconnect & link-drop handling, merged pure-NumPy **HITRAN WMS-1f Voigt autofitting** (`wms_autofit.py` + `Fit 1f` GUI popup) with all 4 calibration files including `Del_nu.csv`, and **self-contained 8-file per-frame folders** (`1f_raw.csv`, `2f_raw.csv`, `frame_meta.json`, auto `wms_fit.json`, auto `wms_fit_plot.png`).
- **Dec 30, 2026:** Updated default WMS cell constants (`18.5 cm`, `23 °C`), added automatic **data-processing & total timing reports** (`timing_report.md`, expanded JSON/CSV, two-line live GUI HUD), added **`4.2–18.6 ms` cached-chunk rolling CSV flush** (every `50` cycles), **`0 ms` passive `dual` drift watcher**, no-op recalibration skip (`95%+` hit rate), fast 2-probe 10-cycle check (`skip_fine_if_unchanged`), **automatic flyback removal & pure `1f` sine / `2f` Gaussian curve isolation** (`369` pts, `R²` `-0.018 → +0.343`, `--no-isolate`), refreshed flowchart & timing visuals, and verified over a **1,050-cycle live run** (`0.978 cyc/s` sustained). Verified with **`84 passed`**.
