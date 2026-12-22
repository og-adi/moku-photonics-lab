from dataclasses import dataclass
from typing import Any, Dict, List, Optional
import numpy as np

from moku.instruments import (
    MultiInstrument,
    Oscilloscope,
    WaveformGenerator,
)


@dataclass
class TestResult:
    name: str
    passed: bool
    details: str
    metrics: Optional[Dict[str, Any]] = None


class MokuGoTester:
    """Reusable functional test helper for Liquid Instruments Moku:Go."""

    def __init__(self, ip_address: str, force_connect: bool = True) -> None:
        self.ip_address = ip_address
        self.force_connect = force_connect
        self.results: List[TestResult] = []

    def _record(
        self,
        name: str,
        passed: bool,
        details: str,
        metrics: Optional[Dict[str, Any]] = None,
    ) -> TestResult:
        res = TestResult(name=name, passed=passed, details=details, metrics=metrics)
        self.results.append(res)
        return res

    def test_instrument_deploy_and_release(self) -> TestResult:
        """Verify connection, Oscilloscope deployment, single-frame capture, and clean release."""
        osc = None
        try:
            osc = Oscilloscope(self.ip_address, force_connect=self.force_connect)
            osc.set_timebase(-1e-3, 1e-3)
            data = osc.get_data()

            has_keys = all(k in data for k in ("time", "ch1", "ch2"))
            non_empty = has_keys and len(data["time"]) > 0 and len(data["ch1"]) > 0

            if not non_empty:
                return self._record(
                    "deploy_and_release",
                    False,
                    "Oscilloscope returned missing or empty data arrays.",
                )

            return self._record(
                "deploy_and_release",
                True,
                f"Captured {len(data['time'])} samples across channels.",
                metrics={"sample_count": len(data["time"])},
            )
        except Exception as exc:
            return self._record("deploy_and_release", False, f"Exception: {exc}")
        finally:
            if osc is not None:
                try:
                    osc.relinquish_ownership()
                except Exception:
                    pass

    def test_wavegen_to_scope_loopback(
        self,
        frequency_hz: float = 10_000.0,
        amplitude_vpp: float = 2.0,
        amp_tolerance_rel: float = 0.15,
        freq_tolerance_rel: float = 0.05,
    ) -> TestResult:
        """
        Generate a sine wave on Slot 1 WG -> Output 1 and measure it on Input 1 -> Slot 2 Scope.
        Requires a physical cable connecting Output 1 to Input 1 on Moku:Go.
        """
        mim = None
        try:
            mim = MultiInstrument(
                self.ip_address,
                num_slots=2,
                force_connect=self.force_connect,
            )
            wg = mim.set_instrument(1, WaveformGenerator)
            osc = mim.set_instrument(2, Oscilloscope)

            mim.set_connections(
                connections=[
                    {"source": "Slot1OutA", "destination": "Output1"},
                    {"source": "Input1", "destination": "Slot2InA"},
                ]
            )

            wg.generate_waveform(
                channel=1,
                type="Sine",
                amplitude=amplitude_vpp,
                frequency=frequency_hz,
                offset=0.0,
            )

            period = 1.0 / frequency_hz
            span = max(5.0 * period, 2e-4)
            osc.set_timebase(-span / 2.0, span / 2.0)

            data = osc.get_data(wait_reacquire=True)
            t = np.asarray(data["time"], dtype=float)
            y = np.asarray(data["ch1"], dtype=float)

            if len(t) < 16 or np.ptp(t) <= 0:
                return self._record(
                    "wavegen_to_scope_loopback",
                    False,
                    "Insufficient timebase samples captured.",
                )

            measured_vpp = float(np.max(y) - np.min(y))
            y_centered = y - np.mean(y)

            dt = float(np.mean(np.diff(t)))
            rising = np.where((y_centered[:-1] < 0) & (y_centered[1:] >= 0))[0]
            if len(rising) >= 2:
                periods = np.diff(t[rising])
                measured_freq = float(1.0 / np.median(periods))
            else:
                freqs = np.fft.rfftfreq(len(y_centered), d=dt)
                mag = np.abs(np.fft.rfft(y_centered))
                mag[0] = 0.0
                measured_freq = float(freqs[int(np.argmax(mag))])

            amp_err = abs(measured_vpp - amplitude_vpp) / amplitude_vpp
            freq_err = abs(measured_freq - frequency_hz) / frequency_hz

            passed = (amp_err <= amp_tolerance_rel) and (freq_err <= freq_tolerance_rel)
            return self._record(
                "wavegen_to_scope_loopback",
                passed,
                (
                    f"Measured {measured_vpp:.3f} Vpp @ {measured_freq:.1f} Hz "
                    f"(target {amplitude_vpp:.3f} Vpp @ {frequency_hz:.1f} Hz)"
                ),
                metrics={
                    "measured_vpp": measured_vpp,
                    "measured_freq_hz": measured_freq,
                    "amp_rel_err": amp_err,
                    "freq_rel_err": freq_err,
                },
            )
        except Exception as exc:
            return self._record(
                "wavegen_to_scope_loopback", False, f"Exception: {exc}"
            )
        finally:
            if mim is not None:
                try:
                    mim.relinquish_ownership()
                except Exception:
                    pass

    def test_multi_instrument_mode(self) -> TestResult:
        """Verify deploying Multi-Instrument Mode with WaveformGenerator and Oscilloscope."""
        mim = None
        try:
            mim = MultiInstrument(
                self.ip_address,
                num_slots=2,
                force_connect=self.force_connect,
            )
            wg = mim.set_instrument(1, WaveformGenerator)
            osc = mim.set_instrument(2, Oscilloscope)

            connections = [
                {"source": "Input1", "destination": "Slot2InA"},
                {"source": "Slot1OutA", "destination": "Output1"},
            ]
            mim.set_connections(connections=connections)

            wg.generate_waveform(
                channel=1, type="Square", amplitude=1.5, frequency=5_000.0,duty=50
            )
            osc.set_timebase(-5e-4, 5e-4)
            frame = osc.get_data()

            ok = "ch1" in frame and len(frame["ch1"]) > 0
            return self._record(
                "multi_instrument_mode",
                ok,
                "Deployed WaveformGenerator + Oscilloscope in MIM and routed signals."
                if ok
                else "MIM Oscilloscope frame empty.",
                metrics={"samples": len(frame.get("ch1", []))},
            )
        except Exception as exc:
            return self._record(
                "multi_instrument_mode", False, f"Exception: {exc}"
            )
        finally:
            if mim is not None:
                try:
                    mim.relinquish_ownership()
                except Exception:
                    pass
