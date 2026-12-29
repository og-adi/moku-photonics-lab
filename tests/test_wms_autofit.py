"""Unit & integration tests for the merged WMS-1f HITRAN Voigt autofitting module."""

import csv
import json
from pathlib import Path

import numpy as np

import wms_autofit as wms

CAL_DIR = Path(__file__).resolve().parent.parent / "calibration"


def test_load_real_calibration_assets_via_stdlib() -> None:
    hitran = wms.load_hitran_lines(CAL_DIR / wms.HITRAN_FILENAME)
    assert len(hitran.wavenumber) == 15
    assert 7185.4 < float(hitran.wavenumber[0]) < 7186.0
    s_t = hitran.line_strength_at_temp(273.15 + 32.0)
    assert np.all(s_t > 0.0) and np.all(np.isfinite(s_t))

    psi = wms.fit_linear_calibration(CAL_DIR / wms.PSI1_FILENAME, n_out=128)
    assert len(psi) == 128
    assert 160.0 < float(np.min(psi)) < float(np.max(psi)) < 175.0

    res = wms.read_numeric_table(CAL_DIR / wms.RESONATOR_FILENAME).reshape(-1)
    assert len(res) == 10_000


def test_periodic_quadrature_matches_high_res_reference() -> None:
    hitran = wms.load_hitran_lines(CAL_DIR / wms.HITRAN_FILENAME)
    s_t = hitran.line_strength_at_temp(305.15)
    nu_bar = np.linspace(7185.45, 7185.85, 40)
    del_nu = np.full(40, 1.0e9)
    psi1 = np.full(40, 167.0)
    i_di1 = np.full(40, 12.0)

    y_32 = wms.voigt_wms_rhs(0.8, 1.5, hitran, s_t, nu_bar, del_nu, psi1, i_di1, n_quad=32)
    y_256 = wms.voigt_wms_rhs(0.8, 1.5, hitran, s_t, nu_bar, del_nu, psi1, i_di1, n_quad=256)
    np.testing.assert_allclose(y_32, y_256, rtol=1e-5, atol=1e-6)


def test_fit_recovers_ground_truth_on_1024_pt_moku_trace(tmp_path: Path) -> None:
    import shutil

    hitran = wms.load_hitran_lines(CAL_DIR / wms.HITRAN_FILENAME)
    shutil.copy2(CAL_DIR / wms.HITRAN_FILENAME, tmp_path / wms.HITRAN_FILENAME)
    shutil.copy2(CAL_DIR / wms.PSI1_FILENAME, tmp_path / wms.PSI1_FILENAME)
    temp_c = 32.0
    s_t = hitran.line_strength_at_temp(273.15 + temp_c)
    true_p_atm = 0.85
    true_mole_pct = 2.1

    n = 1024
    freqs, _, _ = wms.reference_frequency_axis(n, hitran, resonator=None, fallback_span_ghz=12.0)
    nu_bar = freqs / wms.SPEED_OF_LIGHT_CM_S
    del_nu = np.full(n, 1.0e9)
    psi1 = wms.fit_linear_calibration(CAL_DIR / wms.PSI1_FILENAME, n_out=n)
    i_di1 = np.full(n, 8.0)

    synth_lhs = wms.voigt_wms_rhs(
        true_p_atm, true_mole_pct, hitran, s_t, nu_bar, del_nu, psi1, i_di1,
        temperature_k=273.15 + temp_c, n_quad=64,
    )
    # Apply a smooth quadratic baseline so normalize_r1f_baseline() is exercised end-to-end
    idx = np.linspace(-1.0, 1.0, n)
    baseline = 0.040 + 0.005 * idx - 0.001 * idx * idx
    r1f_synthetic = synth_lhs * baseline

    fit = wms.fit_wms_1f(
        r1f=r1f_synthetic,
        hitran=hitran,
        calibration_dir=tmp_path,
        resonator=np.array([]),  # force clean linear_fallback matching synthetic axis
        del_nu_ghz_fallback=1.0,
        temperature_c=temp_c,
        i_over_di1_override=8.0,
        line_center_idx=n // 2,
    )

    assert fit.r_squared > 0.985
    assert np.isclose(fit.pressure_atm, true_p_atm, rtol=0.08)
    assert np.isclose(fit.mole_percent, true_mole_pct, rtol=0.08)
    assert fit.del_nu_source == "scalar_fallback (1 GHz)"
    assert any("Del_nu.csv" in w for w in fit.warnings)


def test_real_del_nu_csv_loads_without_warnings() -> None:
    hitran = wms.load_hitran_lines(CAL_DIR / wms.HITRAN_FILENAME)
    del_nu_vals = wms.fit_linear_calibration(CAL_DIR / wms.DEL_NU_FILENAME, n_out=64, scale=1.0e9, flip=True)
    assert len(del_nu_vals) == 64
    assert np.all(np.isfinite(del_nu_vals))
    assert 5.5e9 <= float(np.min(del_nu_vals)) <= 6.5e9
    assert 8.5e9 <= float(np.max(del_nu_vals)) <= 9.5e9

    r1f = 0.040 + 0.004 * np.exp(-((np.linspace(-1.0, 1.0, 256)) / 0.25) ** 2)
    fit = wms.fit_wms_1f(r1f=r1f, hitran=hitran, calibration_dir=CAL_DIR)
    assert fit.del_nu_source == wms.DEL_NU_FILENAME
    assert fit.psi1_source == wms.PSI1_FILENAME
    assert fit.warnings == []


def test_fit_acquisition_folder_saves_json_and_plot(tmp_path: Path) -> None:
    folder = tmp_path / "2026-12-29_18-00-00_000000"
    folder.mkdir()
    t = np.linspace(0.0, 0.1, 1024)
    r1f = 0.040 + 0.004 * np.sin(2.0 * np.pi * (t - 0.05) / 0.03) * np.exp(-((t - 0.05) / 0.01) ** 2)
    r2f = 0.001 + 0.015 * np.exp(-((t - 0.05) / 0.006) ** 2)
    pd_s = 1.0 + 0.3 * np.linspace(-0.5, 0.5, 1024)

    with (folder / "1f_averaged.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["time_s", "average_voltage_v", "frames_averaged", "average_window_frames", "last_frame_id", "baseline_frame_id"])
        for i in range(1024):
            w.writerow([t[i], r1f[i], 10 if i == 0 else "", 100 if i == 0 else "", 10 if i == 0 else "", 0 if i == 0 else ""])
    with (folder / "2f_averaged.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["time_s", "average_voltage_v", "frames_averaged", "average_window_frames", "last_frame_id", "baseline_frame_id"])
        for i in range(1024):
            w.writerow([t[i], r2f[i], 10 if i == 0 else "", 100 if i == 0 else "", 10 if i == 0 else "", 0 if i == 0 else ""])
    with (folder / "input.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["frame_id", "captured_at", "harmonic", "lo_frequency_hz", "acquisition_seconds", "sample_index", "time_s", "voltage_v"])
        for i in range(1024):
            w.writerow([10, "ts", "input", 8000.0, 0.3, i, t[i], pd_s[i]])

    res = wms.fit_acquisition_folder(folder, calibration_dir=CAL_DIR, save_outputs=True)
    assert res.n_points >= 50
    assert (folder / "wms_fit.json").exists()
    assert (folder / "wms_fit_plot.png").exists()
    payload = json.loads((folder / "wms_fit.json").read_text(encoding="utf-8"))
    assert "pressure_bar" in payload and "mole_percent" in payload and "r_squared" in payload
