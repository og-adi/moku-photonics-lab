"""Interactive Matplotlib test script comparing:
1. Standard 100-frame Moving Average (SMA / RollingTraceAverage)
2. Plain EMA (fixed alpha)
3. Adaptive EMA with change-point reset (AdaptiveEMATraceAverage)

Simulates a Lock-In 1f harmonic trace (1024 samples over 10 ms) with:
- Gaussian thermal noise + ADC quantization (step) noise
- Frames 1..30: Steady baseline
- Frames 31..60: Sudden dip shift / amplitude transient
- Frame 45: Single-frame glitch spike (to test robustness)
- Frames 61..90: New shifted steady state
"""

from collections import deque
from typing import Optional

import matplotlib.pyplot as plt
from matplotlib.animation import FuncAnimation
from matplotlib.widgets import Button, Slider
import numpy as np


SAMPLE_COUNT = 1024
CAPTURE_SPAN_MS = 10.0
TOTAL_FRAMES = 90

ADC_BITS = 10
ADC_RANGE_V = 10.0
GAUSSIAN_SIGMA_MV = 0.9


class RollingTraceAverage:
    def __init__(self, window_size: int = 100) -> None:
        self.window_size = window_size
        self.frames = deque(maxlen=window_size)

    def reset(self) -> None:
        self.frames.clear()

    @property
    def mean(self) -> Optional[np.ndarray]:
        if not self.frames:
            return None
        return np.mean(np.stack(tuple(self.frames)), axis=0)

    def add(self, values: np.ndarray) -> None:
        self.frames.append(values.copy())


class PlainEMA:
    def __init__(self, alpha: float = 0.15) -> None:
        self.alpha = alpha
        self.ema: Optional[np.ndarray] = None

    def reset(self) -> None:
        self.ema = None

    def add(self, values: np.ndarray) -> None:
        if self.ema is None:
            self.ema = values.copy()
        else:
            self.ema = self.ema + self.alpha * (values - self.ema)


class AdaptiveEMATraceAverage:
    """Real-time EMA that speeds up / resets on sudden waveform changes."""

    def __init__(
        self,
        alpha: float = 0.15,
        fast_alpha: float = 0.65,
        jump_sigma: float = 4.0,
        min_var: float = 1e-6,
    ) -> None:
        self.alpha = alpha
        self.fast_alpha = fast_alpha
        self.jump_sigma = jump_sigma
        self.min_var = min_var
        self.ema: Optional[np.ndarray] = None
        self.ema_var: Optional[np.ndarray] = None
        self.frame_count = 0
        self.last_triggered = False

    def reset(self) -> None:
        self.ema = None
        self.ema_var = None
        self.frame_count = 0
        self.last_triggered = False

    def add(self, values: np.ndarray) -> None:
        if self.ema is None or self.ema_var is None:
            self.ema = values.copy()
            self.ema_var = np.full_like(values, self.min_var, dtype=float)
            self.frame_count = 1
            self.last_triggered = False
            return

        diff = values - self.ema
        std = np.sqrt(np.maximum(self.ema_var, self.min_var))
        max_z = float(np.max(np.abs(diff) / std))

        if max_z > self.jump_sigma and self.frame_count >= 5:
            a = self.fast_alpha
            self.last_triggered = True
        else:
            a = self.alpha
            self.last_triggered = False

        self.ema = self.ema + a * diff
        self.ema_var = np.maximum(
            (1.0 - a) * (self.ema_var + a * diff * diff),
            self.min_var,
        )
        self.frame_count += 1


def apply_gaussian_and_adc_noise(
    signal_mv: np.ndarray,
    rng: np.random.Generator,
    gaussian_sigma_mv: float = GAUSSIAN_SIGMA_MV,
    adc_bits: int = ADC_BITS,
    v_range_v: float = ADC_RANGE_V,
    rounding: str = "round",
) -> np.ndarray:
    """Add Gaussian noise in mV, then quantize through an ADC step model."""
    noisy_v = signal_mv.astype(float, copy=True) * 1e-3
    if gaussian_sigma_mv > 0.0:
        noisy_v += rng.normal(0.0, gaussian_sigma_mv * 1e-3, size=noisy_v.shape)

    levels = 2**adc_bits
    lsb_v = v_range_v / levels
    half_fs_v = 0.5 * v_range_v

    clipped = np.clip(noisy_v, -half_fs_v, half_fs_v - lsb_v)
    scaled = (clipped + half_fs_v) / lsb_v
    if rounding == "floor":
        codes = np.floor(scaled)
    elif rounding == "round":
        codes = np.round(scaled)
    else:
        raise ValueError("rounding must be 'round' or 'floor'")

    quantized_v = codes * lsb_v - half_fs_v
    return quantized_v * 1e3


def make_1f_trace(t_ms: np.ndarray, center_ms: float, amp_mv: float) -> np.ndarray:
    """Derivative-like Lorentzian 1f Lock-In envelope (in mV)."""
    width = 0.9
    x = (t_ms - center_ms) / width
    return 30.0 - 0.5 * t_ms + amp_mv * (-2.0 * x / (1.0 + x * x) ** 2)


def generate_stream(rng: np.random.Generator, t_ms: np.ndarray) -> np.ndarray:
    frames = np.empty((TOTAL_FRAMES, len(t_ms)), dtype=float)
    for i in range(TOTAL_FRAMES):
        if i < 30:
            clean = make_1f_trace(t_ms, center_ms=5.0, amp_mv=14.0)
        elif i < 60:
            clean = make_1f_trace(t_ms, center_ms=6.6, amp_mv=20.0)
        else:
            clean = make_1f_trace(t_ms, center_ms=5.8, amp_mv=17.0)

        frame = apply_gaussian_and_adc_noise(
            clean,
            rng=rng,
            gaussian_sigma_mv=GAUSSIAN_SIGMA_MV,
            adc_bits=ADC_BITS,
            v_range_v=ADC_RANGE_V,
            rounding="round",
        )

        # Inject a single-frame glitch spike at frame 45
        if i == 44:
            frame[200:215] += 18.0

        frames[i] = frame
    return frames


def main() -> None:
    rng = np.random.default_rng(42)
    t_ms = np.linspace(0.0, CAPTURE_SPAN_MS, SAMPLE_COUNT)
    stream = generate_stream(rng, t_ms)

    lsb_mv = (ADC_RANGE_V / (2**ADC_BITS)) * 1e3
    adc_var_floor_mv2 = (lsb_mv / np.sqrt(12.0)) ** 2

    sma = RollingTraceAverage(window_size=100)
    plain = PlainEMA(alpha=0.15)
    adaptive = AdaptiveEMATraceAverage(
        alpha=0.15,
        fast_alpha=0.65,
        jump_sigma=4.0,
        min_var=max(1e-6, adc_var_floor_mv2),
    )

    peak_raw, peak_sma, peak_plain, peak_adapt = [], [], [], []
    trig_frames = []
    history = []

    for i in range(TOTAL_FRAMES):
        f = stream[i]
        sma.add(f)
        plain.add(f)
        adaptive.add(f)

        y_sma = sma.mean.copy()
        y_plain = plain.ema.copy()
        y_adapt = adaptive.ema.copy()

        peak_raw.append(t_ms[int(np.argmax(f))])
        peak_sma.append(t_ms[int(np.argmax(y_sma))])
        peak_plain.append(t_ms[int(np.argmax(y_plain))])
        peak_adapt.append(t_ms[int(np.argmax(y_adapt))])
        if adaptive.last_triggered:
            trig_frames.append(i + 1)
        history.append((f, y_sma, y_plain, y_adapt, adaptive.last_triggered))

    plt.style.use("dark_background")
    fig = plt.figure(figsize=(12.4, 7.6), facecolor="#0B1120")
    gs = fig.add_gridspec(2, 1, left=0.07, right=0.97, top=0.91, bottom=0.17, hspace=0.34)

    ax_wave = fig.add_subplot(gs[0, 0], facecolor="#111827")
    ax_track = fig.add_subplot(gs[1, 0], facecolor="#111827")

    line_raw, = ax_wave.plot(t_ms, stream[0], color="#64748B", lw=0.9, alpha=0.65, label="Raw frame")
    line_sma, = ax_wave.plot(t_ms, stream[0], color="#F97316", lw=1.8, label="100-frame Moving Avg (SMA)")
    line_plain, = ax_wave.plot(t_ms, stream[0], color="#FBBF24", lw=1.6, ls="--", label="Plain EMA (alpha=0.15)")
    line_adapt, = ax_wave.plot(t_ms, stream[0], color="#34D399", lw=2.0, label="Adaptive EMA (change-reset)")
    title_wave = ax_wave.set_title("Frame 1 / 90", loc="left", color="#F8FAFC", fontsize=11)
    ax_wave.set_ylabel("Amplitude (mV)")
    ax_wave.set_xlabel("Time (ms)")
    ax_wave.set_xlim(0.0, CAPTURE_SPAN_MS)
    ax_wave.set_ylim(5.0, 52.0)
    ax_wave.grid(True, linestyle="--", alpha=0.25)
    ax_wave.legend(loc="upper right", ncol=2, fontsize=8.5)

    x_idx = np.arange(1, TOTAL_FRAMES + 1)
    ax_track.plot(x_idx, peak_raw, color="#64748B", lw=0.9, alpha=0.6, label="Raw peak time")
    ax_track.plot(x_idx, peak_sma, color="#F97316", lw=1.8, label="SMA-100 peak time")
    ax_track.plot(x_idx, peak_plain, color="#FBBF24", lw=1.6, ls="--", label="Plain EMA peak time")
    ax_track.plot(x_idx, peak_adapt, color="#34D399", lw=2.0, label="Adaptive EMA peak time")
    if trig_frames:
        ax_track.scatter(
            trig_frames,
            [peak_adapt[k - 1] for k in trig_frames],
            color="#F43F5E",
            s=28,
            zorder=5,
            label="Change-reset triggered",
        )
    vline = ax_track.axvline(1, color="#38BDF8", lw=1.2, ls=":")
    ax_track.set_title(
        f"Peak Position Tracking ({ADC_BITS}-bit ADC @ {ADC_RANGE_V:.0f} Vpp, Gaussian={GAUSSIAN_SIGMA_MV} mV)",
        loc="left",
        color="#F8FAFC",
        fontsize=10.5,
    )
    ax_track.set_ylabel("t_peak (ms)")
    ax_track.set_xlabel("Frame #")
    ax_track.set_xlim(1, TOTAL_FRAMES)
    ax_track.grid(True, linestyle="--", alpha=0.25)
    ax_track.legend(loc="upper right", ncol=3, fontsize=8.0)

    ax_slider = fig.add_axes([0.14, 0.06, 0.66, 0.035], facecolor="#1E293B")
    frame_slider = Slider(ax_slider, "Frame", 1, TOTAL_FRAMES, valinit=1, valstep=1, color="#38BDF8")
    ax_btn = fig.add_axes([0.84, 0.055, 0.10, 0.045])
    btn = Button(ax_btn, "Play", color="#0284C7", hovercolor="#0369A1")

    def update_frame(frame_num: int) -> None:
        idx = int(frame_num) - 1
        raw, y_sma, y_plain, y_adapt, triggered = history[idx]
        line_raw.set_ydata(raw)
        line_sma.set_ydata(y_sma)
        line_plain.set_ydata(y_plain)
        line_adapt.set_ydata(y_adapt)
        vline.set_xdata([frame_num, frame_num])
        flag = "  [CHANGE DETECTED -> FAST ALPHA]" if triggered else ""
        title_wave.set_text(f"Frame {frame_num} / {TOTAL_FRAMES}{flag}")
        fig.canvas.draw_idle()

    frame_slider.on_changed(update_frame)

    playing = {"state": False}

    def animate(_):
        if playing["state"]:
            nxt = (int(frame_slider.val) % TOTAL_FRAMES) + 1
            frame_slider.set_val(nxt)

    def toggle_play(_event):
        playing["state"] = not playing["state"]
        btn.label.set_text("Pause" if playing["state"] else "Play")

    btn.on_clicked(toggle_play)
    _anim = FuncAnimation(fig, animate, interval=140, cache_frame_data=False)
    update_frame(1)
    plt.show()


if __name__ == "__main__":
    main()
