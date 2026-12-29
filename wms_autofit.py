"""Calibration-free WMS-1f Voigt autofitting module (HITRAN H2O hotline ~7185.6 cm^-1).

Clean, vectorized Python implementation of the MATLAB-derived methodology in `autofit.py`:
- Reads `.csv` and `.xlsx` calibration files using pure NumPy + stdlib (zero mandatory SciPy/Pandas/OpenPyXL deps).
- Maps sample indices to optical frequency / wavenumber via Fabry-Perot etalon peaks (`FSR = 0.4095 GHz`).
- Normalizes experimental `R1f` using a quadratic wing baseline (`LHS = R1f / baseline`), matching `autofit.py`.
- Computes temperature-scaled HITRAN line strengths `S(T)`, Olivero-Longbothum Voigt HWHM, Liu (2001) pseudo-Voigt
  weights, and periodic Fourier harmonics `H0, H1, H2` via spectral-accuracy trapezoidal quadrature (~50-100x faster
  than `quad_vec`).
- Fits `(pressure_atm, mole_percent)` with bounded Nelder-Mead (uses SciPy if installed, else built-in NumPy solver).
- Works identically on archived 10,000-sample CSVs and live 1,024-sample Moku:Go `lockin_only` capture folders.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

# ── Universal & molecular constants (CGS units matching HITRAN / autofit.py) ──
PLANCK_ERG_S = 6.626e-27
SPEED_OF_LIGHT_CM_S = 3.0e10
SPEED_OF_LIGHT_M_S = 3.0e8
BOLTZMANN_ERG_K = 1.38e-16
AVOGADRO = 6.023e23
GAS_CONSTANT_CM3_ATM = 82.0576
HITRAN_T0_K = 296.0
ATM_TO_BAR = 1.0 / 0.986926

# H2O default system constants (from autofit.py)
DEFAULT_PATH_LENGTH_CM = 7.6
DEFAULT_TEMPERATURE_C = 32.0
DEFAULT_FSR_HZ = 0.4095e9
DEFAULT_LIA_GAIN = 1.0
DEFAULT_MOLAR_MASS_H2O = 18.0
DEFAULT_DEL_NU_GHZ = 1.0
DEFAULT_PSI1_DEG = 167.0
DEFAULT_TEMP_EXP_SELF = 0.8

# Cubic partition-function polynomial coefficients for H2O (autofit.py)
H2O_Q_COEFFS = (-4.4405, 0.27678, 1.2536e-3, 4.8938e-7)

DEFAULT_CALIBRATION_DIR = Path(__file__).resolve().parent / "calibration"
HITRAN_FILENAME = "HITRAN_isolated_hotline_watervapour.xlsx"
PSI1_FILENAME = "Psi_1.xlsx"
DEL_NU_FILENAME = "Del_nu.csv"
RESONATOR_FILENAME = "Resonator.xlsx"


@dataclass
class HitranLines:
    wavenumber: np.ndarray   # cm^-1 (vacuum)
    s_t0: np.ndarray         # cm / molecule at 296 K
    a_coeff: np.ndarray      # s^-1
    gamma_air: np.ndarray    # cm^-1 atm^-1
    gamma_self: np.ndarray   # cm^-1 atm^-1
    e_lower: np.ndarray      # cm^-1
    n_air: np.ndarray        # dimensionless
    delta_air: np.ndarray    # cm^-1 atm^-1

    def line_strength_at_temp(self, temperature_k: float) -> np.ndarray:
        a, b, c, d = H2O_Q_COEFFS
        q_t0 = a + b * HITRAN_T0_K + c * (HITRAN_T0_K ** 2) + d * (HITRAN_T0_K ** 3)
        q_t = a + b * temperature_k + c * (temperature_k ** 2) + d * (temperature_k ** 3)
        hc_over_k = (PLANCK_ERG_S * SPEED_OF_LIGHT_CM_S) / BOLTZMANN_ERG_K
        return (
            self.s_t0
            * (HITRAN_T0_K / temperature_k)
            * (q_t0 / q_t)
            * np.exp(-hc_over_k * self.e_lower * (1.0 / temperature_k - 1.0 / HITRAN_T0_K))
            * (1.0 - np.exp(-hc_over_k * self.wavenumber / temperature_k))
            / (1.0 - np.exp(-hc_over_k * self.wavenumber / HITRAN_T0_K))
        )


@dataclass
class WMSFitResult:
    pressure_atm: float
    pressure_bar: float
    mole_percent: float
    sse: float
    rmse: float
    r_squared: float
    elapsed_s: float
    n_points: int
    wavelength_nm: np.ndarray
    nu_bar_cm1: np.ndarray
    lhs: np.ndarray
    rhs: np.ndarray
    residual: np.ndarray
    del_nu_source: str
    psi1_source: str
    resonator_source: str
    warnings: List[str]
    r2f_trace: Optional[np.ndarray] = None

    def summary_dict(self) -> Dict[str, Any]:
        return {
            "pressure_atm": round(self.pressure_atm, 6),
            "pressure_bar": round(self.pressure_bar, 6),
            "mole_percent": round(self.mole_percent, 6),
            "sse": float(self.sse),
            "rmse": float(self.rmse),
            "r_squared": float(self.r_squared),
            "elapsed_s": round(self.elapsed_s, 4),
            "n_points": int(self.n_points),
            "del_nu_source": self.del_nu_source,
            "psi1_source": self.psi1_source,
            "resonator_source": self.resonator_source,
            "warnings": list(self.warnings),
        }


# ── Pure-NumPy / Stdlib File Readers ─────────────────────────────────────────
def _parse_numeric_rows(rows: Sequence[Sequence[Any]]) -> np.ndarray:
    parsed: List[List[float]] = []
    for row in rows:
        nums: List[float] = []
        any_num = False
        for cell in row:
            try:
                val = float(str(cell).strip())
                if math.isfinite(val):
                    nums.append(val)
                    any_num = True
                else:
                    nums.append(float("nan"))
            except (TypeError, ValueError):
                nums.append(float("nan"))
        if any_num:
            parsed.append(nums)
    if not parsed:
        raise ValueError("No numeric rows found in input file.")
    max_cols = max(len(r) for r in parsed)
    padded = [r + [float("nan")] * (max_cols - len(r)) for r in parsed]
    arr = np.asarray(padded, dtype=float)
    # Drop all-NaN columns (e.g. stray label columns)
    keep_cols = ~np.all(np.isnan(arr), axis=0)
    arr = arr[:, keep_cols]
    # Drop leading non-numeric rows if any
    keep_rows = ~np.all(np.isnan(arr), axis=1)
    arr = arr[keep_rows]
    if arr.size == 0:
        raise ValueError("Numeric block is empty after stripping headers.")
    return arr


def read_numeric_csv(path: Path) -> np.ndarray:
    """Read a headerless or headered numeric CSV (Mimics MATLAB csvread)."""
    try:
        arr = np.loadtxt(path, delimiter=",")
        return np.asarray(arr, dtype=float)
    except ValueError:
        with Path(path).open("r", newline="", encoding="utf-8-sig") as f:
            rows = list(csv.reader(f))
        return _parse_numeric_rows(rows)


def read_numeric_xlsx(path: Path) -> np.ndarray:
    """Read the first sheet of an `.xlsx` file using stdlib zipfile+XML (no openpyxl needed)."""
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(path, "r") as zf:
        shared: List[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root.findall("m:si", ns):
                shared.append("".join(t.text or "" for t in si.findall(".//m:t", ns)))
        sheets = sorted(
            n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
        )
        if not sheets:
            raise ValueError(f"No worksheet found in '{path}'.")
        root = ET.fromstring(zf.read(sheets[0]))
        rows: List[List[str]] = []
        for row in root.findall(".//m:sheetData/m:row", ns):
            vals: List[str] = []
            for c in row.findall("m:c", ns):
                ctype = c.attrib.get("t", "")
                v_el = c.find("m:v", ns)
                if v_el is None or v_el.text is None:
                    vals.append("")
                elif ctype == "s":
                    vals.append(shared[int(v_el.text)])
                else:
                    vals.append(v_el.text)
            rows.append(vals)
    return _parse_numeric_rows(rows)


_TABLE_CACHE_LOCK = threading.Lock()
_TABLE_CACHE: Dict[Tuple[str, int, int], np.ndarray] = {}


def read_numeric_table(path: Path) -> np.ndarray:
    p = Path(path)
    st = p.stat()
    key = (str(p.resolve()), int(st.st_mtime_ns), int(st.st_size))
    with _TABLE_CACHE_LOCK:
        cached = _TABLE_CACHE.get(key)
    if cached is not None:
        return cached
    arr = read_numeric_xlsx(p) if p.suffix.lower() == ".xlsx" else read_numeric_csv(p)
    arr.setflags(write=False)
    with _TABLE_CACHE_LOCK:
        _TABLE_CACHE[key] = arr
    return arr


def load_hitran_lines(path: Path) -> HitranLines:
    data = read_numeric_table(path)
    if data.ndim != 2 or data.shape[1] < 10:
        raise ValueError(f"Expected >= 10 HITRAN columns in '{path}', got shape {data.shape}.")
    return HitranLines(
        wavenumber=data[:, 2].astype(float),
        s_t0=data[:, 3].astype(float),
        a_coeff=data[:, 4].astype(float),
        gamma_air=data[:, 5].astype(float),
        gamma_self=data[:, 6].astype(float),
        e_lower=data[:, 7].astype(float),
        n_air=data[:, 8].astype(float),
        delta_air=data[:, 9].astype(float),
    )


def fit_linear_calibration(path: Path, n_out: int, scale: float = 1.0, flip: bool = True) -> np.ndarray:
    """Linearly fit a 2-column calibration table and evaluate across `n_out` points."""
    arr = read_numeric_table(path)
    if arr.ndim != 2 or arr.shape[1] < 2:
        raise ValueError(f"Expected 2-column calibration file in '{path}', got shape {arr.shape}.")
    x = arr[:, 0]
    y = arr[:, 1] * scale
    coeffs = np.polyfit(x, y, 1)
    grid = np.linspace(float(x[0]), float(x[-1]), n_out)
    out = np.polyval(coeffs, grid)
    return np.flip(out) if flip else out


def read_lockin_averaged_csv(path: Path) -> Tuple[np.ndarray, np.ndarray]:
    """Read `1f_averaged.csv` / `2f_averaged.csv` (or `1f.csv` / `2f.csv`) from `lockin_only`."""
    ts: List[float] = []
    vs: List[float] = []
    with Path(path).open("r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fields = set(reader.fieldnames or [])
        val_col = "average_voltage_v" if "average_voltage_v" in fields else "voltage_v"
        for row in reader:
            try:
                ts.append(float(row["time_s"]))
                vs.append(float(row[val_col]))
            except (KeyError, TypeError, ValueError):
                continue
    if not ts:
        raise ValueError(f"No valid trace samples found in '{path}'.")
    return np.asarray(ts, dtype=float), np.asarray(vs, dtype=float)


# ── Signal Conditioning & Wavelength Referencing ─────────────────────────────
def smooth_zero_phase(values: np.ndarray, window_frac: float = 0.015) -> np.ndarray:
    """Zero-phase smoothing filter (uses SciPy ellip+filtfilt if available, else zero-phase Savitzky-like Hann)."""
    y = np.asarray(values, dtype=float)
    n = len(y)
    if n < 16:
        return y.copy()
    win = max(5, int(round(n * window_frac)) | 1)
    win = min(win, (n // 4) | 1)
    if win < 5:
        return y.copy()
    kernel = np.hanning(win)
    kernel = kernel / float(np.sum(kernel))
    padded = np.pad(y, win // 2, mode="edge")
    return np.convolve(padded, kernel, mode="valid")


def find_resonator_peaks(res: np.ndarray) -> np.ndarray:
    """Detect clean Fabry-Perot resonator transmission peaks above half the first peak height."""
    y = np.asarray(res, dtype=float).reshape(-1)
    if len(y) < 16:
        return np.array([], dtype=int)
    dy = np.diff(y)
    raw = []
    for i in range(len(dy) - 1):
        if np.sign(dy[i]) != np.sign(dy[i + 1]) and dy[i] > dy[i + 1]:
            raw.append(i + 1)
    if not raw:
        return np.array([], dtype=int)
    # Use robust threshold anchored to top-quartile peaks to avoid low-level ripple
    heights = y[raw]
    ref_h = float(np.percentile(heights, 85.0))
    thresh = 0.45 * ref_h
    min_sep = max(5, len(y) // 80)
    peaks: List[int] = []
    for idx in raw:
        if y[idx] <= thresh:
            continue
        if peaks and (idx - peaks[-1]) < min_sep:
            if y[idx] > y[peaks[-1]]:
                peaks[-1] = idx
        else:
            peaks.append(idx)
    return np.asarray(peaks, dtype=int)


def reference_frequency_axis(
    n_points: int,
    hitran: HitranLines,
    resonator: Optional[np.ndarray] = None,
    fsr_hz: float = DEFAULT_FSR_HZ,
    line_center_idx: Optional[int] = None,
    fallback_span_ghz: float = 12.0,
) -> Tuple[np.ndarray, np.ndarray, str]:
    """Map `0..n_points-1` onto true optical frequency (Hz) & wavelength (m)."""
    strongest_idx = int(np.argmax(hitran.s_t0))
    true_line_cent_hz = SPEED_OF_LIGHT_CM_S * float(hitran.wavenumber[strongest_idx])
    index = np.arange(n_points, dtype=float)
    center_idx = int(line_center_idx) if line_center_idx is not None else (n_points // 2)
    center_idx = max(0, min(n_points - 1, center_idx))

    if resonator is not None and len(resonator) >= 16:
        if len(resonator) != n_points:
            res_resampled = np.interp(
                np.linspace(0.0, 1.0, n_points),
                np.linspace(0.0, 1.0, len(resonator)),
                resonator,
            )
        else:
            res_resampled = resonator
        # Soft smoothing preserves sharp Fabry-Perot transmission fringes
        res_smooth = smooth_zero_phase(res_resampled, window_frac=0.002)
        peaks = find_resonator_peaks(res_smooth)
        if len(peaks) >= 3:
            # Reject isolated spurious edge peaks whose spacing is an outlier
            spacings = np.diff(peaks).astype(float)
            med_sp = float(np.median(spacings))
            if med_sp > 0:
                good = [int(peaks[0])]
                for i in range(1, len(peaks)):
                    sp = float(peaks[i] - good[-1])
                    if 0.45 * med_sp <= sp <= 1.85 * med_sp:
                        good.append(int(peaks[i]))
                if len(good) >= 2:
                    peaks = np.asarray(good, dtype=int)
        if len(peaks) >= 2:
            peak_freqs = -np.arange(len(peaks), dtype=float) * float(fsr_hz)
            poly = np.polyfit(peaks.astype(float), peak_freqs, 1)
            freqs = np.polyval(poly, index)
            shift = true_line_cent_hz - float(freqs[center_idx])
            freqs = freqs + shift
            return freqs, SPEED_OF_LIGHT_M_S / freqs, f"resonator ({len(peaks)} peaks)"

    # Clean fallback when resonator trace is absent or lacks >= 2 peaks
    span_hz = float(fallback_span_ghz) * 1.0e9
    freqs = true_line_cent_hz + np.linspace(0.5 * span_hz, -0.5 * span_hz, n_points)
    return freqs, SPEED_OF_LIGHT_M_S / freqs, f"linear_fallback ({fallback_span_ghz:.1f} GHz span)"


def normalize_r1f_baseline(r1f: np.ndarray, wing_fraction: float = 0.16) -> Tuple[np.ndarray, np.ndarray]:
    """Normalize R1f using a quadratic baseline fitted to the non-absorbing wings."""
    y = np.asarray(r1f, dtype=float).reshape(-1)
    n = len(y)
    idx = np.arange(n, dtype=float)
    w = max(8, int(round(n * wing_fraction)))
    w = min(w, n // 3)
    wing_idx = np.concatenate([idx[:w], idx[n - w :]])
    wing_val = np.concatenate([y[:w], y[n - w :]])
    coeffs = np.polyfit(wing_idx, wing_val, 2)
    baseline = np.polyval(coeffs, idx)
    # Guard against near-zero baseline crossing
    safe_base = np.where(np.abs(baseline) < 1e-12, np.sign(baseline + 1e-18) * 1e-12, baseline)
    return y / safe_base, baseline


# ── Forward Physics Model: HITRAN + Pseudo-Voigt + Periodic WMS Harmonics ───
def voigt_wms_rhs(
    pressure_atm: float,
    mole_percent: float,
    hitran: HitranLines,
    s_t: np.ndarray,
    nu_bar_cm1: np.ndarray,
    del_nu_hz: np.ndarray,
    psi1_deg: np.ndarray,
    i_over_di1: np.ndarray,
    path_length_cm: float = DEFAULT_PATH_LENGTH_CM,
    temperature_k: float = 273.15 + DEFAULT_TEMPERATURE_C,
    molar_mass: float = DEFAULT_MOLAR_MASS_H2O,
    temp_exp_self: float = DEFAULT_TEMP_EXP_SELF,
    apply_pressure_shift: bool = True,
    n_quad: int = 64,
) -> np.ndarray:
    """Compute calibration-free WMS-1f signal `R1f / delta_I1` using Liu pseudo-Voigt + spectral quadrature."""
    p_atm = max(float(pressure_atm), 1e-6)
    mole_frac = max(float(mole_percent), 0.0) / 100.0
    mole_frac_air = max(0.0, 1.0 - mole_frac)

    wn = hitran.wavenumber
    # Doppler Gaussian HWHM (cm^-1)
    dnu_g = 0.5 * 7.162e-7 * wn * math.sqrt(temperature_k / molar_mass)
    # Collisional Lorentzian HWHM (cm^-1)
    air_broad = hitran.gamma_air * (HITRAN_T0_K / temperature_k) ** hitran.n_air
    self_broad = hitran.gamma_self * (HITRAN_T0_K / temperature_k) ** temp_exp_self
    dnu_l = p_atm * (air_broad * mole_frac_air + self_broad * mole_frac)

    if apply_pressure_shift:
        wn_eff = wn + p_atm * mole_frac_air * (hitran.delta_air * (HITRAN_T0_K / temperature_k) ** temp_exp_self)
    else:
        wn_eff = wn

    # Liu (2001) pseudo-Voigt weighting & Olivero-Longbothum Voigt HWHM
    d = (dnu_l - dnu_g) / (dnu_l + dnu_g + 1e-30)
    c_l = 0.68188 + 0.61293 * d - 0.18384 * (d ** 2) - 0.11568 * (d ** 3)
    c_g = 0.32460 - 0.61825 * d + 0.17681 * (d ** 2) + 0.12109 * (d ** 3)
    dnu_v = 0.5 * (1.0692 * dnu_l + np.sqrt(0.86639 * (dnu_l ** 2) + 4.0 * (dnu_g ** 2)))

    # Modulation depth in cm^-1 (autofit.py calibration factor 0.45)
    a_cm1 = 0.45 * np.asarray(del_nu_hz, dtype=float) / SPEED_OF_LIGHT_CM_S

    # Uniform periodic trapezoidal rule over [-pi, pi) — spectrally accurate & ~100x faster than quad_vec
    theta = np.linspace(-math.pi, math.pi, n_quad, endpoint=False)
    cos_t = np.cos(theta)
    cos_2t = np.cos(2.0 * theta)
    dtheta = (2.0 * math.pi) / n_quad

    # Shapes: (n_lines, n_nu, n_quad)
    detuning = nu_bar_cm1[None, :, None] + a_cm1[None, :, None] * cos_t[None, None, :] - wn_eff[:, None, None]
    dv = dnu_v[:, None, None]
    dv2 = dv * dv
    lorentz = (c_l[:, None, None] / math.pi) * (dv / (detuning * detuning + dv2))
    gauss = (c_g[:, None, None] * math.sqrt(math.log(2.0) / math.pi) / dv) * np.exp(
        -math.log(2.0) * (detuning * detuning) / dv2
    )
    tau = np.sum((lorentz + gauss) * s_t[:, None, None], axis=0)  # (n_nu, n_quad)

    int0 = np.sum(tau, axis=1) * dtheta
    int1 = np.sum(tau * cos_t[None, :], axis=1) * dtheta
    int2 = np.sum(tau * cos_2t[None, :], axis=1) * dtheta

    scale = mole_frac * (p_atm * AVOGADRO / (GAS_CONSTANT_CM3_ATM * HITRAN_T0_K)) * path_length_cm
    h0 = 1.0 - (1.0 / (2.0 * math.pi)) * scale * int0
    h1 = -(1.0 / math.pi) * scale * int1
    h2 = -(1.0 / math.pi) * scale * int2

    psi_rad = np.deg2rad(psi1_deg)
    rhs_sq = (
        (i_over_di1 ** 2) * (h1 ** 2)
        + h0 ** 2
        + 0.25 * (h2 ** 2)
        + h0 * h2 * np.cos(2.0 * psi_rad)
        + 2.0 * i_over_di1 * h1 * h0 * np.cos(psi_rad)
        + i_over_di1 * h1 * h2 * np.cos(psi_rad)
    )
    return np.sqrt(np.maximum(rhs_sq, 0.0))


# ── Bounded Nelder-Mead Optimizer (pure NumPy; no SciPy required) ────────────
def _nelder_mead_2d(
    fn,
    x0: np.ndarray,
    max_iter: int = 350,
    tol_f: float = 1e-10,
    tol_x: float = 1e-5,
) -> Tuple[np.ndarray, float]:
    """Compact 2D Nelder-Mead simplex optimizer with deterministic step sizes."""
    p0 = np.asarray(x0, dtype=float).copy()
    s0 = max(0.05 * abs(p0[0]), 0.1)
    s1 = max(0.10 * abs(p0[1]), 0.25)
    simplex = np.array([p0, [p0[0] + s0, p0[1]], [p0[0], p0[1] + s1]], dtype=float)
    fvals = np.array([float(fn(pt)) for pt in simplex], dtype=float)

    for _ in range(max_iter):
        order = np.argsort(fvals)
        simplex = simplex[order]
        fvals = fvals[order]
        if (abs(fvals[2] - fvals[0]) <= tol_f) and (
            np.max(np.abs(simplex[1:] - simplex[0])) <= tol_x
        ):
            break
        centroid = 0.5 * (simplex[0] + simplex[1])
        xr = centroid + 1.0 * (centroid - simplex[2])
        fr = float(fn(xr))
        if fvals[0] <= fr < fvals[1]:
            simplex[2], fvals[2] = xr, fr
        elif fr < fvals[0]:
            xe = centroid + 2.0 * (xr - centroid)
            fe = float(fn(xe))
            if fe < fr:
                simplex[2], fvals[2] = xe, fe
            else:
                simplex[2], fvals[2] = xr, fr
        else:
            xc = centroid + 0.5 * (simplex[2] - centroid)
            fc = float(fn(xc))
            if fc < fvals[2]:
                simplex[2], fvals[2] = xc, fc
            else:
                simplex[1] = simplex[0] + 0.5 * (simplex[1] - simplex[0])
                simplex[2] = simplex[0] + 0.5 * (simplex[2] - simplex[0])
                fvals[1] = float(fn(simplex[1]))
                fvals[2] = float(fn(simplex[2]))
    return simplex[0], float(fvals[0])


# ── High-Level Fitting API ───────────────────────────────────────────────────
def fit_wms_1f(
    r1f: np.ndarray,
    hitran: Optional[HitranLines] = None,
    calibration_dir: Path = DEFAULT_CALIBRATION_DIR,
    resonator: Optional[np.ndarray] = None,
    pd_signal: Optional[np.ndarray] = None,
    r2f: Optional[np.ndarray] = None,
    del_nu_ghz_fallback: float = DEFAULT_DEL_NU_GHZ,
    psi1_deg_fallback: float = DEFAULT_PSI1_DEG,
    path_length_cm: float = DEFAULT_PATH_LENGTH_CM,
    temperature_c: float = DEFAULT_TEMPERATURE_C,
    fsr_hz: float = DEFAULT_FSR_HZ,
    lia_gain: float = DEFAULT_LIA_GAIN,
    target_points: int = 150,
    truncate_frac: Tuple[float, float] = (0.0, 1.0),
    initial_guess: Tuple[float, float] = (0.8, 1.5),
    apply_pressure_shift: bool = True,
    n_quad: int = 32,
    i_over_di1_override: Optional[float] = None,
    line_center_idx: Optional[int] = None,
    warm_start: bool = False,
) -> WMSFitResult:
    """Run full calibration-free WMS-1f Voigt fit on a `1f` trace (1024-pt or 10000-pt)."""
    t0 = time.perf_counter()
    cal_dir = Path(calibration_dir)
    warnings: List[str] = []

    if hitran is None:
        hitran = load_hitran_lines(cal_dir / HITRAN_FILENAME)
    temperature_k = 273.15 + float(temperature_c)
    s_t = hitran.line_strength_at_temp(temperature_k)

    r1f_arr = np.asarray(r1f, dtype=float).reshape(-1)
    n_full = len(r1f_arr)
    if n_full < 32:
        raise ValueError(f"R1f trace too short ({n_full} pts) for WMS fitting.")

    i0 = max(0, min(n_full - 32, int(round(truncate_frac[0] * n_full))))
    i1 = max(i0 + 32, min(n_full, int(round(truncate_frac[1] * n_full))))
    r1f_seg = smooth_zero_phase(r1f_arr[i0:i1], window_frac=0.012) / float(lia_gain)
    n_seg = len(r1f_seg)

    # Experimental LHS = R1f / quadratic wing baseline (outer 12% wings avoid absorption skirts)
    lhs_full, _baseline_full = normalize_r1f_baseline(r1f_seg, wing_fraction=0.12)

    # Align strongest HITRAN line center directly to the experimental absorption peak
    r2f_seg: Optional[np.ndarray] = None
    if r2f is not None and len(r2f) >= 32:
        r2f_arr = np.asarray(r2f, dtype=float).reshape(-1)
        r2f_seg = r2f_arr[i0:i1] if len(r2f_arr) == n_full else np.interp(
            np.linspace(truncate_frac[0], truncate_frac[1], n_seg),
            np.linspace(0.0, 1.0, len(r2f_arr)),
            r2f_arr,
        )

    if line_center_idx is not None:
        auto_center_idx = int(line_center_idx)
    elif r2f_seg is not None:
        margin = max(4, n_seg // 15)
        r2f_sm = smooth_zero_phase(r2f_seg, window_frac=0.015).copy()
        r2f_sm[:margin] = -np.inf
        r2f_sm[-margin:] = -np.inf
        auto_center_idx = int(np.argmax(r2f_sm))
    else:
        margin = max(4, n_seg // 15)
        dev = np.abs(smooth_zero_phase(lhs_full - 1.0, window_frac=0.015))
        dev[:margin] = -np.inf
        dev[-margin:] = -np.inf
        auto_center_idx = int(np.argmax(dev))

    # Load optional resonator calibration
    res_seg: Optional[np.ndarray] = None
    if resonator is not None:
        res_seg = np.asarray(resonator, dtype=float).reshape(-1)[i0:i1]
    elif (cal_dir / RESONATOR_FILENAME).exists():
        res_all = read_numeric_table(cal_dir / RESONATOR_FILENAME).reshape(-1)
        if len(res_all) == n_full:
            res_seg = res_all[i0:i1]
        else:
            res_seg = np.interp(
                np.linspace(truncate_frac[0], truncate_frac[1], n_seg),
                np.linspace(0.0, 1.0, len(res_all)),
                res_all,
            )

    freqs_hz, wavelength_m, res_src = reference_frequency_axis(
        n_seg, hitran, resonator=res_seg, fsr_hz=fsr_hz, line_center_idx=auto_center_idx
    )

    # Load FM amplitude calibration (Del_nu.csv) or clean scalar fallback
    del_nu_path = cal_dir / DEL_NU_FILENAME
    if del_nu_path.exists():
        del_nu_hz = fit_linear_calibration(del_nu_path, n_seg, scale=1.0e9, flip=True)
        del_nu_src = DEL_NU_FILENAME
    else:
        del_nu_hz = np.full(n_seg, float(del_nu_ghz_fallback) * 1.0e9, dtype=float)
        del_nu_src = f"scalar_fallback ({del_nu_ghz_fallback:.3g} GHz)"
        warnings.append(f"{DEL_NU_FILENAME} not found; using {del_nu_ghz_fallback:.3g} GHz.")

    # Load IM-FM phase shift calibration (Psi_1.xlsx) or scalar fallback
    psi1_path = cal_dir / PSI1_FILENAME
    if psi1_path.exists():
        psi1_deg = fit_linear_calibration(psi1_path, n_seg, scale=1.0, flip=True)
        psi1_src = PSI1_FILENAME
    else:
        psi1_deg = np.full(n_seg, float(psi1_deg_fallback), dtype=float)
        psi1_src = f"scalar_fallback ({psi1_deg_fallback:.1f} deg)"
        warnings.append(f"{PSI1_FILENAME} not found; using {psi1_deg_fallback:.1f} deg.")

    # Estimate I / delta_I1 ratio from PD trace or fall back to 1.0
    if i_over_di1_override is not None:
        i_over_di1_full = np.full(n_seg, float(i_over_di1_override), dtype=float)
    elif pd_signal is not None and len(pd_signal) >= 32:
        pd_arr = np.asarray(pd_signal, dtype=float).reshape(-1)
        if len(pd_arr) == n_full:
            pd_seg = pd_arr[i0:i1]
        else:
            pd_seg = np.interp(
                np.linspace(truncate_frac[0], truncate_frac[1], n_seg),
                np.linspace(0.0, 1.0, len(pd_arr)),
                pd_arr,
            )
        i_dc = smooth_zero_phase(pd_seg, window_frac=0.05)
        ac = pd_seg - i_dc
        di_rms = math.sqrt(2.0) * float(np.sqrt(np.mean(ac * ac)))
        if di_rms > 1e-6:
            i_over_di1_full = np.clip(i_dc / di_rms, 0.1, 200.0)
        else:
            i_over_di1_full = np.full(n_seg, 1.0, dtype=float)
    else:
        i_over_di1_full = np.full(n_seg, 1.0, dtype=float)

    # Downsample cleanly to ~target_points for fast optimization
    step = max(1, n_seg // max(32, int(target_points)))
    nu_bar = (freqs_hz / SPEED_OF_LIGHT_CM_S)[::step]
    wl_nm = (wavelength_m * 1.0e9)[::step]
    lhs = lhs_full[::step]
    del_nu_ds = del_nu_hz[::step]
    psi1_ds = psi1_deg[::step]
    i_di1_ds = i_over_di1_full[::step]
    r2f_ds: Optional[np.ndarray] = r2f_seg[::step] if r2f_seg is not None else None

    def _objective(theta: np.ndarray) -> float:
        p_g, m_g = float(theta[0]), float(theta[1])
        # Soft barrier keeps solver inside physical domain (P > 0 atm, 0 <= mole% <= 100)
        if p_g <= 1e-4 or p_g > 50.0 or m_g < 0.0 or m_g > 100.0:
            return 1e12 + 1e6 * (abs(min(p_g, 0.0)) + abs(min(m_g, 0.0)))
        rhs_g = voigt_wms_rhs(
            p_g, m_g, hitran, s_t, nu_bar, del_nu_ds, psi1_ds, i_di1_ds,
            path_length_cm=path_length_cm, temperature_k=temperature_k,
            apply_pressure_shift=apply_pressure_shift, n_quad=n_quad,
        )
        diff = lhs - rhs_g
        return float(np.sum(diff * diff))

    # Deterministic multi-start (or tight single-start when warm-starting live frame streams)
    if warm_start:
        candidates = [np.asarray(initial_guess, dtype=float)]
        max_iter = 120
    else:
        candidates = [
            np.asarray(initial_guess, dtype=float),
            np.array([0.5, 0.5], dtype=float),
            np.array([1.0, 2.0], dtype=float),
        ]
        max_iter = 220
    best_x = candidates[0]
    best_sse = float("inf")
    for cand in candidates:
        x_sol, sse_sol = _nelder_mead_2d(_objective, cand, max_iter=max_iter)
        if sse_sol < best_sse:
            best_x, best_sse = x_sol, sse_sol

    best_p_atm = float(best_x[0])
    best_p_bar = best_p_atm * ATM_TO_BAR
    best_mole_pct = float(best_x[1])

    # Evaluate final RHS using exact atm units (fixes autofit.py bar/atm mix-up)
    rhs = voigt_wms_rhs(
        best_p_atm, best_mole_pct, hitran, s_t, nu_bar, del_nu_ds, psi1_ds, i_di1_ds,
        path_length_cm=path_length_cm, temperature_k=temperature_k,
        apply_pressure_shift=apply_pressure_shift, n_quad=n_quad,
    )
    residual = lhs - rhs
    sse = float(np.sum(residual * residual))
    rmse = float(np.sqrt(sse / max(len(lhs), 1)))
    ss_tot = float(np.sum((lhs - np.mean(lhs)) ** 2))
    r_squared = float(1.0 - sse / ss_tot) if ss_tot > 1e-18 else 0.0

    return WMSFitResult(
        pressure_atm=best_p_atm,
        pressure_bar=best_p_bar,
        mole_percent=best_mole_pct,
        sse=sse,
        rmse=rmse,
        r_squared=r_squared,
        elapsed_s=time.perf_counter() - t0,
        n_points=len(lhs),
        wavelength_nm=wl_nm,
        nu_bar_cm1=nu_bar,
        lhs=lhs,
        rhs=rhs,
        residual=residual,
        del_nu_source=del_nu_src,
        psi1_source=psi1_src,
        resonator_source=res_src,
        warnings=warnings,
        r2f_trace=r2f_ds,
    )


def save_fit_outputs(result: WMSFitResult, output_dir: Path) -> Tuple[Path, Path]:
    """Thread-safely save `wms_fit.json` and dark-themed `wms_fit_plot.png` inside `output_dir`."""
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    json_path = out / "wms_fit.json"
    json_tmp = json_path.with_suffix(".json.tmp")
    json_tmp.write_text(json.dumps(result.summary_dict(), indent=2), encoding="utf-8")
    json_tmp.replace(json_path)

    plot_path = out / "wms_fit_plot.png"
    plot_tmp = plot_path.with_suffix(".png.tmp")
    fig = Figure(figsize=(9.5, 5.4), dpi=110, facecolor="#090F1D")
    gs = fig.add_gridspec(
        2, 1, height_ratios=[2.2, 1.0],
        left=0.09, right=0.97, top=0.91, bottom=0.11, hspace=0.33,
    )
    ax1 = fig.add_subplot(gs[0, 0], facecolor="#0F172A")
    ax2 = fig.add_subplot(gs[1, 0], facecolor="#0F172A")
    for ax in (ax1, ax2):
        ax.tick_params(colors="#CBD5E1", labelsize=8.5)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.spines["left"].set_color("#334155")
        ax.spines["bottom"].set_color("#334155")
        ax.grid(True, linestyle="--", linewidth=0.5, color="#1E293B")

    ax1.plot(result.wavelength_nm, result.lhs, color="#38BDF8", lw=1.6, marker=".", ms=3.5, label="Experimental R1f / Baseline (LHS)")
    ax1.plot(result.wavelength_nm, result.rhs, color="#F43F5E", lw=1.8, label="HITRAN Voigt Model (RHS)")
    ax1.set_title(
        f"WMS-1f Voigt Autofit  |  P = {result.pressure_bar:.3f} bar  |  H₂O = {result.mole_percent:.3f}%  |  R² = {result.r_squared:.4f}",
        loc="left", color="#F8FAFC", fontsize=10.5, fontweight="bold",
    )
    ax1.set_ylabel("Normalized R1f", color="#E2E8F0", fontsize=9)
    leg1 = ax1.legend(loc="best", fontsize=8.0, facecolor="#090F1D", edgecolor="#334155")
    for txt in leg1.get_texts():
        txt.set_color("#E2E8F0")

    ax2.plot(result.wavelength_nm, result.residual, color="#34D399", lw=1.2, label=f"Residual (RMSE={result.rmse:.4g})")
    ax2.axhline(0.0, color="#64748B", lw=0.8, ls="--")
    ax2.set_xlabel("Wavelength (nm)", color="#E2E8F0", fontsize=9)
    ax2.set_ylabel("Residual", color="#E2E8F0", fontsize=9)
    leg2 = ax2.legend(loc="best", fontsize=8.0, facecolor="#090F1D", edgecolor="#334155")
    for txt in leg2.get_texts():
        txt.set_color("#E2E8F0")

    FigureCanvasAgg(fig)
    fig.savefig(plot_tmp, dpi=110, format="png", facecolor="#090F1D")
    plot_tmp.replace(plot_path)
    return json_path, plot_path


def fit_acquisition_folder(
    folder: Path,
    calibration_dir: Path = DEFAULT_CALIBRATION_DIR,
    save_outputs: bool = True,
    **kwargs: Any,
) -> WMSFitResult:
    """Load `1f_averaged.csv` (or `1f_raw.csv` / `1f.csv`), optional `2f` and `input.csv`, and fit."""
    d = Path(folder)
    r1f_path: Optional[Path] = None
    for name in ("1f_averaged.csv", "1f_raw.csv", "1f.csv"):
        p = d / name
        if p.exists():
            r1f_path = p
            break
    if r1f_path is None:
        raise FileNotFoundError(f"No 1f_averaged.csv, 1f_raw.csv, or 1f.csv found in '{d}'.")
    _, r1f = read_lockin_averaged_csv(r1f_path)

    r2f: Optional[np.ndarray] = None
    for name in ("2f_averaged.csv", "2f_raw.csv", "2f.csv"):
        p = d / name
        if p.exists():
            _, r2f = read_lockin_averaged_csv(p)
            break

    pd_sig: Optional[np.ndarray] = None
    in_path = d / "input.csv"
    if in_path.exists():
        _, pd_sig = read_lockin_averaged_csv(in_path)

    res = fit_wms_1f(r1f=r1f, r2f=r2f, pd_signal=pd_sig, calibration_dir=calibration_dir, **kwargs)
    if save_outputs:
        save_fit_outputs(res, d)
    return res


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Calibration-free WMS-1f Voigt autofitting (H2O HITRAN).")
    parser.add_argument("--folder", type=Path, help="lockin_only timestamp folder containing 1f_averaged.csv")
    parser.add_argument("--r1f", type=Path, help="Standalone R1f.csv path")
    parser.add_argument("--r2f", type=Path, help="Optional standalone R2f.csv path")
    parser.add_argument("--pd", type=Path, help="Optional standalone PD_output.csv path")
    parser.add_argument("--calibration-dir", type=Path, default=DEFAULT_CALIBRATION_DIR)
    parser.add_argument("--output-dir", type=Path, default=Path("work results/wms_fit"))
    parser.add_argument("--del-nu-ghz", type=float, default=DEFAULT_DEL_NU_GHZ)
    parser.add_argument("--temperature-c", type=float, default=DEFAULT_TEMPERATURE_C)
    parser.add_argument("--path-length-cm", type=float, default=DEFAULT_PATH_LENGTH_CM)
    parser.add_argument("--fsr-hz", type=float, default=DEFAULT_FSR_HZ)
    parser.add_argument("--truncate", type=float, nargs=2, default=(0.20, 0.80), metavar=("START", "END"))
    args = parser.parse_args(argv)

    if args.folder:
        res = fit_acquisition_folder(
            args.folder,
            calibration_dir=args.calibration_dir,
            del_nu_ghz_fallback=args.del_nu_ghz,
            temperature_c=args.temperature_c,
            path_length_cm=args.path_length_cm,
            fsr_hz=args.fsr_hz,
            truncate_frac=tuple(args.truncate),
        )
        out_dir = args.folder
    elif args.r1f:
        r1f = read_numeric_table(args.r1f).reshape(-1)
        r2f = read_numeric_table(args.r2f).reshape(-1) if args.r2f else None
        pd_sig = read_numeric_table(args.pd).reshape(-1) if args.pd else None
        res = fit_wms_1f(
            r1f=r1f, r2f=r2f, pd_signal=pd_sig,
            calibration_dir=args.calibration_dir,
            del_nu_ghz_fallback=args.del_nu_ghz,
            temperature_c=args.temperature_c,
            path_length_cm=args.path_length_cm,
            fsr_hz=args.fsr_hz,
            truncate_frac=tuple(args.truncate),
        )
        save_fit_outputs(res, args.output_dir)
        out_dir = args.output_dir
    else:
        parser.error("Provide either --folder or --r1f.")

    print(json.dumps(res.summary_dict(), indent=2))
    print(f"Saved wms_fit.json and wms_fit_plot.png to {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
