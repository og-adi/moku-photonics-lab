# User Guide — Moku:Go Lock-In Harmonic Acquisition

This guide walks you step by step from opening this project on a fresh Windows PC to capturing, inspecting, and exporting `1f`/`2f` Lock-In harmonic data.

---

## Table of Contents
1. [Hardware Setup](#1-hardware-setup)
2. [Software Installation](#2-software-installation)
3. [Verifying Connectivity](#3-verifying-connectivity)
4. [Running a Capture (GUI Walkthrough)](#4-running-a-capture-gui-walkthrough)
5. [GUI Controls & Navigation](#5-gui-controls--navigation)
6. [Understanding the Output Files & CSV Schemas](#6-understanding-the-output-files--csv-schemas)
7. [Changing Acquisition Parameters](#7-changing-acquisition-parameters)
8. [Troubleshooting](#8-troubleshooting)
9. [Running Automated Tests](#9-running-automated-tests)

---

## 1. Hardware Setup

```mermaid
flowchart LR
    GEN["External Waveform Generator"] -->|"BNC Cable (keep peak in -5 V to +5 V)"| IN1["Moku:Go Input 1"]
    MOKU["Moku:Go"] ---|"USB-C / Ethernet / Wi-Fi"| PC["Windows PC"]
```

1. **Power on the Moku:Go** and connect it to your computer via USB-C, Ethernet, or Wi-Fi.
2. **Connect your external waveform generator** to **Moku:Go Input 1** using a BNC cable.
   - Ensure the **Input 1 peak voltage is between `-5 V` and `+5 V`**. Trigger calibration will abort with a `RuntimeError` if the measured peak falls outside this range.
   - Close the **Moku desktop app** (or release device ownership from it) before starting Python acquisition; otherwise the Moku app may reclaim ownership mid-run (`Connection has been taken by Moku GUI user...`).
3. **Note the Moku IP address** — you can find it using `mokucli list`.

> **Note:** The active GUIs do **not** generate a signal internally. Only the historical scripts in `legacy/` (`sin_plus_ramp_run.py`, `lockin_capture_run.py`) and the loopback hardware check (`Test/moku_run.py`) use Output 1.

---

## 2. Software Installation

Open **PowerShell** in the project root folder (`moku-photonics-lab`):

1. **Confirm Python 3.11+ is installed:**
   ```powershell
   python --version
   ```
   (Verified with Python `3.12.10`. On Windows, ensure the "tcl/tk and IDLE" option was checked in the Python installer so Tkinter is available.)

2. **Create and activate the virtual environment:**
   ```powershell
   python -m venv .venv-moku
   .\.venv-moku\Scripts\Activate.ps1
   ```
   If PowerShell blocks script execution, run:
   ```powershell
   Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser
   ```

3. **Install dependencies:**
   ```powershell
   python -m pip install --upgrade pip
   python -m pip install -r requirements-dev.txt
   ```
   (Use `-r requirements.txt` if you do not need `pytest`.)

4. **Ensure `mokucli` is installed and accessible:**
   ```powershell
   mokucli --version
   ```
   If `mokucli` is not on your `PATH`, point to it explicitly:
   ```powershell
   $env:MOKU_CLI_PATH = "C:\path\to\mokucli.exe"
   ```

---

## 3. Verifying Connectivity

1. **Offline unit tests (fast sanity check, no Moku required):**
   ```powershell
   python -m pytest
   ```
   Expected result: all tests pass.

2. **Optional hardware check (requires live Moku:Go):**
   ```powershell
   $env:MOKU_IP = "<MOKU_IP>"
   python -m Test.moku_run
   ```
   This tests instrument deploy/release, WaveGen→Scope loopback (requires a temporary **Output 1 → Input 1** BNC cable), and Multi-Instrument Mode. Disconnect the loopback cable and reconnect your external generator to Input 1 before running the main GUI.

---

## 4. Running a Capture (GUI Walkthrough)

### Choosing the right script
- **Use `final_gui_and_acquisition_avg.py`** when you want **Adaptive EMA averaging**, automatic ramp/carrier detection, `single`/`dual` capture modes, smooth blitted plots, and **self-contained 8-file per-frame folders** (raw, averaged, metadata, and automatic `wms_fit.json` + `wms_fit_plot.png` processed output on every captured frame; pass `--no-auto-wms-fit` to skip).
- **Use `unavg.py`** when you want the **fastest disk writes** with a single unaveraged `1f.csv`, `2f.csv`, and `input.csv` inside each timestamp folder.

### Step-by-step capture
1. Activate the environment if not already active:
   ```powershell
   .\.venv-moku\Scripts\Activate.ps1
   ```
2. Start the GUI:
   ```powershell
   # Averaged mode (default 100-frame rolling average, flush raw dumps every 10 cycles)
   python final_gui_and_acquisition_avg.py

   # Or with custom CLI options:
   python final_gui_and_acquisition_avg.py --ip-address <MOKU_IP> --average-frames 25 --window-write-every 5

   # Or unaveraged folder-only mode:
   python unavg.py --ip-address <MOKU_IP>
   ```
3. Confirm the **Moku IP** field matches your device (e.g., `<MOKU_IP>`).
4. *(Averaged mode only)* Set **Avg Window** between `1` and `100` before starting.
5. Click **Start Capture**:
   - The worker thread connects to the `LockInAmp` and configures the frontend, filter, Polar R output, monitors, timebase, and initial Auto trigger.
   - It captures one unsaved calibration frame on Input 1, reads its peak voltage, sets a rising-edge trigger on `ProbeA` at that peak, and discards a settling frame.
   - It then loops serially: **8 kHz (`1f`) → 16 kHz (`2f`)**, discarding a settling frame after every LO switch.
   - Live traces appear in **millivolts (`mV`)** with red peak markers and per-graph telemetry headers (`Peak`, `t_peak`, `Freq`).
6. Watch the **top-right timing banner** for running mean acquisition times (`IN`, `1f`, `2f`, and `Latest`).
7. Click **Stop** (or close the window) to finish cleanly:
   - The current cycle completes.
   - Pending 100-frame raw CSV dumps are flushed (averaged mode).
   - Moku:Go ownership is released cleanly.
   - `timing_summary.csv` and `timing_summary.json` are written under `work results\lockin_only\`.

> **Back up important data!** Only the **100 most recent timestamp folders** are kept in `work results\lockin_only\`. Older folders are deleted automatically during capture. Copy out any folders you want to keep before starting a new long session.

---

## 5. GUI Controls & Navigation

| Control | Function |
|---|---|
| `Moku IP` | Target Moku:Go IP address (reads from `$env:MOKU_IP` if set; required before starting). |
| `Avg Window` | Rolling average length (`1–100` frames; averaged GUI only). |
| `Start Capture` | Starts background Lock-In acquisition thread and resets the timing tracker. |
| `Stop` | Signals the worker to exit after the current cycle, flush buffers, and release hardware. |
| `Zoom In` / `Zoom Out` | Zooms the X-axis (time) across all subplots simultaneously. |
| `Reset Zoom` | Restores the full capture span (`0` to `CAPTURE_SPAN_MS`). |
| Mouse wheel | Scroll up to zoom in (`0.7×`), scroll down to zoom out (`1.4×`), centered on the cursor. |
| Click & hold drag | Pans all subplots horizontally along the time axis (`fleur`/`hand2` cursor while held). |
| Cached data preview | On startup (before clicking Start), displays the latest saved frame from `work results\lockin_only\`. |

---

## 6. Understanding the Output Files & CSV Schemas

All active runs save into `work results\lockin_only\` (you can override the parent directory with `--output-root`, and the code always normalizes into a `lockin_only` subfolder).

### `input.csv`, `1f.csv`, `2f.csv`, and `raw_unaveraged_data/*_100_frames.csv`
| Column | Description |
|---|---|
| `frame_id` | Sequential cycle counter. |
| `captured_at` | Local ISO-8601 timestamp with microsecond precision. |
| `harmonic` | Signal tag: `input`, `1f`, or `2f`. |
| `lo_frequency_hz` | Local oscillator frequency during capture (`8000.0` for `1f`/`input`, `16000.0` for `2f`). |
| `acquisition_seconds` | Wall-clock duration of `lockin.get_data(wait_reacquire=True)`. |
| `sample_index` | Sample index (`0` to `1023`). |
| `time_s` | Sample time relative to trigger start (seconds). |
| `voltage_v` | Measured voltage (Volts). GUI multiplies by `1000` for `mV` display. |

### `1f_raw.csv`, `2f_raw.csv`, and `frame_meta.json` *(avg GUI, saved in every timestamp folder)*
- `1f_raw.csv` & `2f_raw.csv` use the same 8-column `FRAME_FIELDS` schema as `input.csv`, storing the single unaveraged `1f`/`2f` trace captured for that exact timestamp folder.
- `frame_meta.json` stores that frame's complete capture snapshot (`frame_id`, `session_cycle`, `captured_at`, `capture_mode`, `roll_to_trough`, `trough_idx`, `1f_freq_hz`, `2f_freq_hz`, `ramp_freq_hz`, `filter_hz`, `capture_span_s`, `1f_acq_s`, `2f_acq_s`, `ema_alpha`, `1f_ema_alpha`, `2f_ema_alpha`, `1f_ema_triggered`, `2f_ema_triggered`, `1f_max_z`, `2f_max_z`, `1f_frames_averaged`, `2f_frames_averaged`, `average_window_frames`, `1f_peak_mv`, `1f_t_peak_ms`, `2f_peak_mv`, `2f_t_peak_ms`, `input_peak_mv`, `trigger_note`).

### `wms_fit.json` and `wms_fit_plot.png` *(avg GUI, auto-generated in every timestamp folder)*
- Automatically fitted on the background writer thread (`~289 ms/frame` steady-state via calibration caching, warm-start optimization, and thread-safe `FigureCanvasAgg` rendering) before folder pruning. Disable with `--no-auto-wms-fit` if desired.
- `wms_fit.json` holds `pressure_atm`, `pressure_bar`, `mole_percent`, `r_squared`, `rmse`, `sse`, `elapsed_s`, `n_points`, calibration sources (`Del_nu.csv`, `Psi_1.xlsx`, `Resonator.xlsx`), and any warnings (or `{"status": "failed", "error": ...}` if an unexpected error occurs). Defaults use `DEFAULT_PATH_LENGTH_CM = 18.5` cm and `DEFAULT_TEMPERATURE_C = 23` °C (override via `--path-length-cm` / `--temperature-c` in `wms_autofit.py`).
- `wms_fit_plot.png` shows the dark-themed normalized `R1f` Voigt fit and residual curve.

### `1f_averaged.csv` and `2f_averaged.csv`
| Column | Description |
|---|---|
| `time_s` | Sample time axis (seconds) matching the averaged trace. |
| `average_voltage_v` | Rolling mean voltage across the window (Volts). |
| `frames_averaged` | Number of frames included in this mean (first row only). |
| `average_window_frames` | Configured window cap `1–100` (first row only). |
| `last_frame_id` | Latest cycle ID included in the average (first row only). |
| `baseline_frame_id` | Baseline frame ID (`0` in consolidated GUIs; first row only). |

### `task_timing.csv`
Records every timed operation (`connect_lockin`, `configure_*`, `trigger_calibration_acquisition`, `change_local_oscillator`, `discard_lo_settling_frame`, `raw_frame_acquisition`, `save_averaged_frame`, `save_unaveraged_window_csv`, `save_input_frame`, `release_lockin_ownership`, `task_total`) with `task_id`, `elapsed_seconds`, `stage`, `duration_seconds`, `harmonic`, `frame_id`, `status`, and `details`.

### `timing_report.md`, `timing_summary.csv` & `timing_summary.json`
Task-level timing reports automatically written at the end of every run (completed or failed) and printed concisely to the console:
- `timing_report.md` — ready-to-read Markdown tables covering **Acquisition** (`IN`, `1f`, `2f`, cycle), **Disk Write per Frame** (CSVs + `frame_meta.json`), **WMS-1f Processing** (`mean`, `median`, `min`, `max`, steady-state excl. frame 1, total), **Total Data Processing**, **Sequential Cycle+Processing Total**, **Total Run Wall-Clock Time**, **Effective Throughput**, and a full **Per-Stage Breakdown** table.
- `timing_summary.csv` & `timing_summary.json` — machine-readable summary including `avg_disk_write_s`, `avg_wms_fit_s`, `steady_wms_fit_s`, `avg_total_processing_s`, `avg_cycle_acq_s`, `avg_total_cycle_with_processing_s`, `wms_fit_count`, `effective_throughput_cyc_s`, `processing_summary`, and `stage_stats`.

---

## 7. Changing Acquisition Parameters

Configuration constants live at the top of both [final_gui_and_acquisition_avg.py](final_gui_and_acquisition_avg.py) and [unavg.py](unavg.py):

| Constant | Default | Meaning |
|---|---|---|
| `SINE_FREQUENCY_HZ` | `8_000.0` | Fundamental `1f` LO frequency (`2f` is automatically `2 × SINE_FREQUENCY_HZ`). |
| `LOCKIN_FILTER_HZ` | `800.0` | Demodulator low-pass filter corner frequency (Hz). |
| `LOCKIN_FILTER_SLOPE` | `"18dB"` | Low-pass filter roll-off slope (`dB/oct`). |
| `POLAR_RANGE` | `"10Vpp"` | Polar output range. |
| `LOCKIN_MAIN_GAIN_DB` | `3.0` | Main output (`R`) gain in dB. |
| `INPUT_ATTENUATION` | `"14dB"` | Input 1 attenuation (`0dB` / `14dB` / etc.). |
| `CAPTURE_SPAN_S` | `0.1` (`100 ms`, auto-scaled when `Auto Freq` detects ramp) | `0.1` (`100 ms`) |
| `MAX_SAVED_TIMESTAMP_FOLDERS` | `100` | `100` |
| `DEFAULT_WINDOW_WRITE_EVERY` | `50` (`4.2 ms` cached-chunk flush) | — |
| `DEFAULT_ISOLATE_FEATURES` | `True` (strips ramp flyback; crops to pure `1f` sine & `2f` Gaussian, `~369` pts; disable via `--no-isolate`) | — |
| `AUTO_DUAL_RAMP_CHECK_CYCLES` | `10` (plus `0 ms` passive drift watcher) | — |

> **Tip:** If you change `CAPTURE_SPAN_S` in `final_gui_and_acquisition_avg.py`, existing `raw_unaveraged_data/*.csv` frames with a different span are automatically skipped during hydration so averages are never corrupted or clamped across mismatched timebases.

---

## 8. Troubleshooting

| Symptom / Error | Cause | Fix |
|---|---|---|
| `MissingApiServer: Can't connect to the API server` | Moku dropped connection or lacks API server firmware. | Verify USB/network cable, wait for Moku reboot if any, or run: `mokucli feature upload <MOKU_IP> api-server`. |
| `NetworkError: Connection has been taken by Moku GUI user...` | Another client (e.g., Liquid Instruments desktop app) took ownership. | Close the Moku desktop app and restart capture. |
| `Input 1 peak ... V is outside the trigger range (-5 to 5 V)` | External generator amplitude or DC offset is too high. | Reduce generator Vpp/offset or check `INPUT_ATTENUATION` and cabling. |
| `Lock-In returned an empty or invalid monitor frame` | Invalid sample count, NaNs, or non-increasing timestamps. | Re-check Moku connection and restart capture. |
| `ModuleNotFoundError: No module named 'tkinter'` | Python installed without Tcl/Tk support. | Re-run Python installer → Modify → check **tcl/tk and IDLE**. |
| `mokucli` not found | `mokucli` is not on `PATH`. | Install Moku CLI or set `$env:MOKU_CLI_PATH` to the executable path. |
| Plot looks empty before clicking Start | No cached folders exist in `work results\lockin_only\`. | Normal on a fresh install; click **Start Capture** to acquire live frames. |
| Slow periodic writes (`avg` mode) | Old versions rewrote 200k CSV rows every 10 cycles (~559 ms). | Already fixed: cached-chunk flush runs in **`~4.2 ms`** every `50` cycles. |

---

## 9. Running Automated Tests

All tests run offline using mocked `LockInAmp` objects:

```powershell
.\.venv-moku\Scripts\Activate.ps1
python -m pytest -v
```

Coverage (**84 offline tests**):
- `tests/test_active_guis.py` — End-to-end `final_gui_and_acquisition_avg.py` and `unavg.py` tests (including 8-file per-frame folder checks & `frame_meta.json`).
- `tests/test_adaptive_ema.py` — `AdaptiveEMATraceAverage` noise floor, step jumps, and validation.
- `tests/test_alignment_and_trigger.py` — Trough rolling, FFT cross-correlation lag lock, and near-peak trigger clamping.
- `tests/test_auto_freq_detect.py` — Automatic unaliased carrier/ramp detection, mid-run shift tracking, and timebase restoration.
- `tests/test_dual_drift_watcher.py` — Passive `dual` drift watcher, cycle-10 safety check, and no-op recalibration skip.
- `tests/test_isolate_curves.py` — Flyback spike removal & pure `1f` sine / `2f` Gaussian isolation (constant length & real-capture check).
- `tests/test_session_and_modes.py` — Warm session reuse, `single` vs. `dual` MIM modes, and clean release.
- `tests/test_storage_and_timing.py` — `_AsyncDiskWriter` (8-file folders), `4 ms` cached flush, tail-only reader, pruning, and `timing_report.md` telemetry.
- `tests/test_wms_autofit.py` — Pure-NumPy HITRAN Voigt autofitting, real `calibration/Del_nu.csv` loading, and JSON/PNG export.
- `tests/test_lockin_harmonics_gui.py` & `tests/test_lockin_only_capture.py` — Legacy script regression coverage.
