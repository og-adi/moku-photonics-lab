# WMS Spectroscopy Calibration Files

Reference calibration assets extracted from the autofitting package (`autofit.py`) for H₂O isolated-hotline WMS-1f Voigt fitting (`~7185.6 cm⁻¹`, ~1391.7 nm):

| File | Description | Layout |
| --- | --- | --- |
| `HITRAN_isolated_hotline_watervapour.xlsx` | 15 H₂O spectral lines (`wavenumber`, `S_T0`, `A_coeff`, `gamma_air`, `gamma_self`, `E2`, `n_air`, `delta_air`) | Headerless, 10 numeric columns |
| `Psi_1.xlsx` | Laser IM–FM phase shift $\psi_1$ (deg) vs. injection-current offset (mV) | 1 header row, 2 columns |
| `Resonator.xlsx` | Fabry–Pérot etalon transmission trace (`FSR = 0.4095 GHz`, 10,000 samples) | Headerless, 1 numeric column |
| `Del_nu.csv` | Laser FM modulation amplitude $\Delta\nu$ (GHz) vs. injection-current offset (mV) (`50–250 mV` → `6.0–9.0 GHz`) | 1 header row, 2 columns |

All four core calibration files (`HITRAN_isolated_hotline_watervapour.xlsx`, `Psi_1.xlsx`, `Del_nu.csv`, `Resonator.xlsx`) are now present. If `Del_nu.csv` is removed, `wms_autofit.py` automatically falls back to a configurable scalar `--del-nu-ghz` (default `1.0 GHz`) and marks `del_nu_source="scalar_fallback"` in the fit report.
