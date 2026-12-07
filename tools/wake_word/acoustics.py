"""Original, permissively-licensed acoustic augmentation & Precor treadmill simulator.

Generates realistic treadmill environments (motor whine, PWM inverter tones, belt seam slap,
runner footfall cadence, fan/HVAC broadband noise, console vibration), physical room impulse
responses (shoebox early reflections + diffuse RT60 tail), tablet mic EQ/AGC, speed/pitch
jitter, and SNR-calibrated mixing. Zero external licensed audio assets required.
"""

from __future__ import annotations

import numpy as np
from scipy import signal

SAMPLE_RATE = 16_000


def resample_to_16k(audio: np.ndarray, orig_sr: int) -> np.ndarray:
    """Resample float32 audio in [-1, 1] to 16 kHz float32."""
    audio = np.asarray(audio, dtype=np.float32)
    if audio.ndim > 1:
        audio = audio.mean(axis=-1)
    if orig_sr == SAMPLE_RATE:
        return audio
    g = int(np.gcd(SAMPLE_RATE, orig_sr))
    up = SAMPLE_RATE // g
    down = orig_sr // g
    return signal.resample_poly(audio, up, down).astype(np.float32)


def trim_silence(audio: np.ndarray, thresh_db: float = -40.0, pad_samples: int = 800) -> np.ndarray:
    """Trim leading/trailing silence from a normalized float32 clip."""
    if audio.size == 0:
        return audio
    peak = float(np.max(np.abs(audio)))
    if peak < 1e-6:
        return audio
    thresh = peak * (10.0 ** (thresh_db / 20.0))
    idx = np.flatnonzero(np.abs(audio) >= thresh)
    if idx.size == 0:
        return audio
    start = max(0, int(idx[0]) - pad_samples)
    end = min(audio.size, int(idx[-1]) + pad_samples)
    return audio[start:end].copy()


def float_to_int16(audio: np.ndarray) -> np.ndarray:
    """Convert float32 waveform in [-1, 1] to clipped int16 PCM."""
    clipped = np.clip(audio, -1.0, 1.0)
    return np.round(clipped * 32767.0).astype(np.int16)


def rms_energy(audio: np.ndarray) -> float:
    return float(np.sqrt(np.mean(audio.astype(np.float64) ** 2) + 1e-12))


def generate_shoebox_rir(
    rng: np.random.Generator,
    sr: int = SAMPLE_RATE,
    rt60_range: tuple[float, float] = (0.15, 0.85),
    drr_range: tuple[float, float] = (-2.0, 10.0),
) -> np.ndarray:
    """Synthesize a physically-inspired room impulse response (early reflections + RT60 tail).

    Models typical home gym / living room / garage acoustics: configurable RT60 and
    direct-to-reverberant ratio (DRR) for close mic (+8 dB) to far-field TV (-4 dB).
    """
    rt60 = float(rng.uniform(rt60_range[0], rt60_range[1]))
    length = int(min(sr * 1.0, max(sr * 0.12, rt60 * sr * 1.1)))
    t = np.arange(length, dtype=np.float32) / sr

    # Direct arrival + 6-14 discrete early reflections (image-source style)
    rir = np.zeros(length, dtype=np.float32)
    rir[0] = 1.0
    n_early = int(rng.integers(6, 15))
    for _ in range(n_early):
        delay_ms = float(rng.uniform(2.5, 45.0))
        idx = min(length - 1, int(delay_ms * sr / 1000.0))
        amp = float(rng.uniform(0.12, 0.55)) * np.exp(-3.0 * delay_ms / (rt60 * 1000.0))
        rir[idx] += amp * (1.0 if rng.random() < 0.5 else -1.0)

    # Diffuse late reverberation tail with high-frequency air/wall damping
    decay_rate = np.log(1000.0) / max(rt60, 0.05)
    envelope = np.exp(-decay_rate * t)
    noise = rng.standard_normal(length).astype(np.float32)
    cutoff = float(rng.uniform(2200.0, 6800.0))
    sos = signal.butter(2, cutoff, btype="low", fs=sr, output="sos")
    tail = signal.sosfilt(sos, noise).astype(np.float32) * envelope
    tail[: int(0.015 * sr)] *= np.linspace(0.0, 1.0, int(0.015 * sr), dtype=np.float32)

    # Direct-to-reverberant ratio (dB)
    drr_db = float(rng.uniform(drr_range[0], drr_range[1]))
    tail_rms = rms_energy(tail)
    if tail_rms > 1e-8:
        tail_scale = 10.0 ** (-drr_db / 20.0) / (tail_rms * np.sqrt(length))
        rir += tail * float(tail_scale) * 0.5

    # Normalize total energy so convolution preserves signal loudness
    norm = float(np.sqrt(np.sum(rir.astype(np.float64) ** 2) + 1e-12))
    return (rir / norm).astype(np.float32)


def apply_rir(audio: np.ndarray, rir: np.ndarray) -> np.ndarray:
    out = signal.fftconvolve(audio, rir, mode="full")[: audio.size]
    return out.astype(np.float32)


def generate_treadmill_noise(
    n_samples: int,
    rng: np.random.Generator,
    sr: int = SAMPLE_RATE,
    profile: str | None = None,
) -> np.ndarray:
    """Synthesize realistic treadmill + home-gym background noise (float32, unit RMS).

    Profiles:
      - 'walk':     slow motor hum (1.5-3.5 mph) + gentle footsteps + fan
      - 'run':      strong motor whine + PWM inverter + belt slap + heavy footfalls (5-10 mph)
      - 'idle_fan': console fan / HVAC / room floor noise
      - 'mixed':    random blend of all treadmill mechanical + ambient components
    """
    if profile is None:
        profile = str(rng.choice(["walk", "run", "run", "idle_fan", "mixed", "mixed"]))

    t = np.arange(n_samples, dtype=np.float64) / sr
    out = np.zeros(n_samples, dtype=np.float64)

    # 1. Broadband pink/brown base (belt friction + fan + HVAC)
    white = rng.standard_normal(n_samples)
    b_pink, a_pink = signal.butter(1, float(rng.uniform(250.0, 1400.0)), btype="low", fs=sr)
    pink = signal.lfilter(b_pink, a_pink, white)
    pink /= rms_energy(pink)
    out += pink * float(rng.uniform(0.35, 0.90))

    # High-frequency belt friction hiss (bandpass 1.5 - 6 kHz)
    sos_hiss = signal.butter(2, [1500.0, 6200.0], btype="bandpass", fs=sr, output="sos")
    hiss = signal.sosfilt(sos_hiss, rng.standard_normal(n_samples))
    hiss /= rms_energy(hiss)
    out += hiss * float(rng.uniform(0.10, 0.45))

    if profile in ("walk", "run", "mixed"):
        # 2. Drive motor fundamental + harmonics (speed-dependent with gentle speed drift)
        speed_mph = float(rng.uniform(1.5, 3.8) if profile == "walk" else rng.uniform(4.5, 11.0))
        f0 = 42.0 + speed_mph * float(rng.uniform(18.0, 28.0))  # ~70 - 350 Hz
        drift = 1.0 + float(rng.uniform(-0.02, 0.02)) * np.sin(2.0 * np.pi * float(rng.uniform(0.15, 0.6)) * t)
        phase_base = 2.0 * np.pi * np.cumsum(f0 * drift) / sr
        motor = np.zeros(n_samples, dtype=np.float64)
        for h in range(1, 7):
            if f0 * h < sr * 0.45:
                amp = float(rng.uniform(0.15, 1.0)) / (h ** float(rng.uniform(0.6, 1.4)))
                motor += amp * np.sin(h * phase_base + float(rng.uniform(0, 2 * np.pi)))
        motor /= rms_energy(motor)
        out += motor * float(rng.uniform(0.35, 1.15))

        # 3. PWM / inverter whine (narrowband high-pitched hum 1.2 - 4.5 kHz)
        if rng.random() < 0.75:
            f_pwm = float(rng.uniform(1100.0, 4400.0))
            pwm = np.sin(2.0 * np.pi * f_pwm * t + float(rng.uniform(0, 2 * np.pi)))
            if f_pwm * 2 < sr * 0.45:
                pwm += 0.35 * np.sin(4.0 * np.pi * f_pwm * t)
            pwm /= rms_energy(pwm)
            out += pwm * float(rng.uniform(0.05, 0.30))

        # 4. Belt seam slap / roller impulse train (~0.6 - 3.0 Hz)
        belt_hz = 0.45 + 0.22 * speed_mph
        slap_imp = np.zeros(n_samples, dtype=np.float64)
        period = int(sr / max(belt_hz, 0.3))
        pos = int(rng.integers(0, max(1, period)))
        while pos < n_samples:
            slap_imp[pos] = float(rng.uniform(0.7, 1.3))
            pos += max(1, period + int(rng.integers(-40, 41)))
        sos_slap = signal.butter(2, [140.0, 950.0], btype="bandpass", fs=sr, output="sos")
        slap = signal.sosfilt(sos_slap, slap_imp)
        slap_rms = rms_energy(slap)
        if slap_rms > 1e-8:
            out += (slap / slap_rms) * float(rng.uniform(0.15, 0.55))

        # 5. Runner footfall impacts (2.0 - 3.6 Hz cadence: low thump + shoe scuff)
        if profile == "run" or rng.random() < 0.7:
            cadence_hz = float(rng.uniform(1.7, 2.3) if profile == "walk" else rng.uniform(2.5, 3.5))
            foot_imp = np.zeros(n_samples, dtype=np.float64)
            step_period = int(sr / cadence_hz)
            pos = int(rng.integers(0, max(1, step_period)))
            while pos < n_samples:
                # 25 ms burst for realistic shoe-on-deck thud
                burst_len = min(int(0.028 * sr), n_samples - pos)
                env = np.exp(-np.linspace(0.0, 5.0, burst_len))
                foot_imp[pos : pos + burst_len] += rng.standard_normal(burst_len) * env * float(rng.uniform(0.7, 1.3))
                pos += max(1, step_period + int(rng.integers(-int(0.03 * sr), int(0.03 * sr) + 1)))
            sos_thud = signal.butter(2, [45.0, 420.0], btype="bandpass", fs=sr, output="sos")
            thud = signal.sosfilt(sos_thud, foot_imp)
            sos_scuff = signal.butter(2, [1200.0, 4200.0], btype="bandpass", fs=sr, output="sos")
            scuff = signal.sosfilt(sos_scuff, foot_imp)
            thud_rms = rms_energy(thud)
            if thud_rms > 1e-8:
                weight = float(rng.uniform(0.45, 1.35) if profile == "run" else rng.uniform(0.2, 0.6))
                out += (thud / thud_rms) * weight
            scuff_rms = rms_energy(scuff)
            if scuff_rms > 1e-8:
                out += (scuff / scuff_rms) * float(rng.uniform(0.08, 0.30))

    # 6. Occasional low-frequency console chassis rumble (35-110 Hz)
    if rng.random() < 0.6:
        sos_rumble = signal.butter(2, [35.0, 115.0], btype="bandpass", fs=sr, output="sos")
        rumble = signal.sosfilt(sos_rumble, rng.standard_normal(n_samples))
        out += (rumble / rms_energy(rumble)) * float(rng.uniform(0.15, 0.50))

    out /= rms_energy(out)
    return out.astype(np.float32)


def apply_mic_eq(audio: np.ndarray, rng: np.random.Generator, sr: int = SAMPLE_RATE) -> np.ndarray:
    """Simulate tablet microphone response (high-pass rumble cut + random spectral tilt/band)."""
    out = audio.astype(np.float64)
    # Mild high-pass (70-260 Hz) typical of MEMS tablet mics
    if rng.random() < 0.8:
        hp_hz = float(rng.uniform(70.0, 260.0))
        sos = signal.butter(2, hp_hz, btype="high", fs=sr, output="sos")
        out = signal.sosfilt(sos, out)
    # Optional low-pass (3.8-7.4 kHz) simulating off-axis muffled tablet pickup
    if rng.random() < 0.5:
        lp_hz = float(rng.uniform(3800.0, 7400.0))
        sos = signal.butter(2, lp_hz, btype="low", fs=sr, output="sos")
        out = signal.sosfilt(sos, out)
    # Random gentle spectral pre-emphasis or de-emphasis
    if rng.random() < 0.6:
        alpha = float(rng.uniform(-0.35, 0.45))
        out = np.append(out[0], out[1:] - alpha * out[:-1])
    return out.astype(np.float32)


def apply_speed_jitter(audio: np.ndarray, rate: float) -> np.ndarray:
    """Mild pitch/tempo perturbation via cubic/linear resampling."""
    if abs(rate - 1.0) < 1e-3 or audio.size < 32:
        return audio
    new_len = max(16, int(round(audio.size / rate)))
    x_old = np.linspace(0.0, 1.0, audio.size, dtype=np.float64)
    x_new = np.linspace(0.0, 1.0, new_len, dtype=np.float64)
    return np.interp(x_new, x_old, audio).astype(np.float32)


def mix_at_snr(clean: np.ndarray, noise: np.ndarray, snr_db: float, speech_slice: slice | None = None) -> np.ndarray:
    """Mix noise into clean audio at exact active-speech SNR (dB)."""
    assert clean.size == noise.size
    ref = clean[speech_slice] if speech_slice is not None else clean
    sig_rms = rms_energy(ref)
    noise_rms = rms_energy(noise)
    if sig_rms < 1e-7 or noise_rms < 1e-7:
        return clean.copy()
    target_noise_rms = sig_rms * (10.0 ** (-snr_db / 20.0))
    return (clean + noise * float(target_noise_rms / noise_rms)).astype(np.float32)


def scale_to_dbfs(audio: np.ndarray, target_dbfs: float) -> np.ndarray:
    """Scale float32 audio to target RMS dBFS (soft-limiting peaks near +/-0.98)."""
    rms = rms_energy(audio)
    if rms < 1e-8:
        return audio.copy()
    target_rms = 10.0 ** (target_dbfs / 20.0)
    scaled = audio * float(target_rms / rms)
    # Soft tanh limiter if peaks exceed 0.95 (simulates Android mic AGC/limiter)
    peak = float(np.max(np.abs(scaled)))
    if peak > 0.95:
        scaled = np.tanh(scaled / 0.95) * 0.95
    return scaled.astype(np.float32)


def apply_far_field_tv(
    audio: np.ndarray,
    rng: np.random.Generator,
    sr: int = SAMPLE_RATE,
    target_dbfs: float | None = None,
    add_light_hum: bool | None = None,
) -> np.ndarray:
    """Simulate far-field TV / podcast speaker playback picked up across a room by a tablet mic.

    Applies:
      1. Small TV/soundbar speaker bandpass (250-4200 Hz, with slight per-clip jitter)
      2. Shoebox room reverberation (RT60 = 0.35-0.75 s, far-field DRR = -4 to +2 dB)
      3. Optional subtle broadcast dynamic compression + optional light treadmill/room hum
      4. Quiet far-field attenuation (-20 to -36 dBFS RMS, or fixed target_dbfs)
    """
    out = audio.astype(np.float64)
    # 1. Small-speaker bandpass (250-4200 Hz nominal; slight variation unless deterministic target_dbfs)
    lo_hz = 250.0 if target_dbfs is not None else float(rng.uniform(220.0, 340.0))
    hi_hz = 4200.0 if target_dbfs is not None else float(rng.uniform(3600.0, 4600.0))
    sos_bp = signal.butter(2, [lo_hz, hi_hz], btype="bandpass", fs=sr, output="sos")
    out = signal.sosfilt(sos_bp, out)

    # Mild broadcast/TV speaker compression (reduces crest factor like TV dialogue)
    rms = rms_energy(out)
    if rms > 1e-7:
        normed = out / (rms * 3.0)
        out = np.tanh(normed * 1.4) * rms * 2.4

    # 2. Far-field shoebox room impulse response (RT60 = 0.35-0.75 s)
    rir = generate_shoebox_rir(rng, sr=sr, rt60_range=(0.35, 0.75), drr_range=(-4.0, 2.0))
    out = apply_rir(out.astype(np.float32), rir)

    # 3. Optional light treadmill / HVAC hum in background
    use_hum = (rng.random() < 0.45) if add_light_hum is None else add_light_hum
    if use_hum:
        hum_profile = str(rng.choice(["idle_fan", "walk"]))
        hum = generate_treadmill_noise(out.size, rng, sr=sr, profile=hum_profile)
        snr_db = float(rng.uniform(6.0, 18.0))
        out = mix_at_snr(out, hum, snr_db)

    # 4. Quiet far-field attenuation (-20 to -36 dBFS RMS)
    dbfs = float(rng.uniform(-36.0, -20.0)) if target_dbfs is None else float(target_dbfs)
    return scale_to_dbfs(out, dbfs)
