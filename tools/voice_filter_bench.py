#!/usr/bin/env python3
"""Offline empirical A/B benchmark for Treddy's 1.1 acoustic belt-rumble filters.

Evaluates the exact 4 VoiceAudioFilterMode candidates (`off`, `hpf_85`, `hpf_110`,
`hpf_135_gate`) identically to Kotlin's RBJ 2nd-order Butterworth HPF + soft
noise-floor expander at 16 kHz mono PCM16:

  1. Pure Precor running-belt noise (`acoustics.py:generate_treadmill_noise(profile="run")`
     scaled to RMS ~3800 matching real Galaxy Tab SM-X115 VOICE_COMMUNICATION logs):
     measures RMS reduction (dB), false `RMS >= 800` chunk rate, and `silero_vad.onnx`
     max speech probability.
  2. All `python/tests/voice_audio/*.pcm` commands clean and mixed with running-belt
     noise at +10 dB, +5 dB, and 0 dB SNR: measures `silero_vad.onnx` speech-onset
     recall and `sherpa_onnx` (`zipformer-en-20M`) non-blank rate & token recall
     against clean baseline transcripts.
  3. `--pcm <path>` mode: replays any captured raw 16 kHz PCM16 tablet recording
     (e.g. `cacheDir/voice_debug/last_session_raw.pcm`) through all 4 filters side by side.
"""

from __future__ import annotations

import argparse
import math
import os
import sys
from pathlib import Path

import numpy as np
import onnxruntime as ort

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from tools.wake_word.acoustics import SAMPLE_RATE, generate_treadmill_noise, rms_energy

SILERO_VAD_PATH = REPO_ROOT / "kotlin/app/src/main/assets/vad/silero_vad.onnx"
VOICE_AUDIO_DIR = REPO_ROOT / "python/tests/voice_audio"
DEFAULT_STT_DIR = Path.home() / ".cache/precor-treadmill/stt/streaming-zipformer-en-20M-2023-02-17"

MODES = ("off", "hpf_85", "hpf_110", "hpf_135_gate")


def rbj_butterworth_hpf_coeffs(cutoff_hz: float, fs: float = 16000.0) -> tuple[float, float, float, float, float]:
    """RBJ Audio EQ Cookbook 2nd-order Butterworth high-pass (Q = 1/sqrt(2))."""
    q = math.sqrt(0.5)
    w0 = 2.0 * math.pi * cutoff_hz / fs
    cos_w0 = math.cos(w0)
    alpha = math.sin(w0) / (2.0 * q)
    a0 = 1.0 + alpha
    b0 = ((1.0 + cos_w0) * 0.5) / a0
    b1 = (-(1.0 + cos_w0)) / a0
    b2 = ((1.0 + cos_w0) * 0.5) / a0
    a1 = (-2.0 * cos_w0) / a0
    a2 = (1.0 - alpha) / a0
    return b0, b1, b2, a1, a2


def apply_biquad_pcm16(samples: np.ndarray, cutoff_hz: float) -> np.ndarray:
    b0, b1, b2, a1, a2 = rbj_butterworth_hpf_coeffs(cutoff_hz, float(SAMPLE_RATE))
    # Direct Form I matching Kotlin VoiceAudioFilter
    from scipy import signal

    y = signal.lfilter([b0, b1, b2], [1.0, a1, a2], samples.astype(np.float64))
    return np.clip(np.round(y), -32768.0, 32767.0).astype(np.int16)


def apply_soft_noise_gate_pcm16(samples: np.ndarray) -> np.ndarray:
    """20 ms frame soft -10 dB (0.316x) noise-floor expander matching Kotlin HPF_135_GATE."""
    frame_len = 320  # 20 ms @ 16 kHz
    out = np.empty_like(samples, dtype=np.int16)
    noise_floor = 0.0
    hold_frames = 0
    gain = 1.0
    for start in range(0, samples.size, frame_len):
        end = min(start + frame_len, samples.size)
        frame = samples[start:end].astype(np.float64)
        rms = math.sqrt(float(np.mean(frame * frame)) + 1e-12)
        if noise_floor <= 0.0:
            noise_floor = max(rms, 150.0)
        elif rms < noise_floor * 1.4:
            noise_floor = 0.92 * noise_floor + 0.08 * rms
        else:
            noise_floor = 0.995 * noise_floor + 0.005 * rms

        if rms >= max(noise_floor * 1.6, 350.0):
            hold_frames = 6  # 120 ms hold
            target_gain = 1.0
        elif hold_frames > 0:
            hold_frames -= 1
            target_gain = 1.0
        else:
            target_gain = 0.316227766  # -10 dB

        alpha = 0.65 if target_gain > gain else 0.25
        gain = gain + alpha * (target_gain - gain)
        out[start:end] = np.clip(np.round(frame * gain), -32768.0, 32767.0).astype(np.int16)
    return out


def apply_filter_mode(samples: np.ndarray, mode: str) -> np.ndarray:
    if mode == "off":
        return samples.copy()
    if mode == "hpf_85":
        return apply_biquad_pcm16(samples, 85.0)
    if mode == "hpf_110":
        return apply_biquad_pcm16(samples, 110.0)
    if mode == "hpf_135_gate":
        return apply_soft_noise_gate_pcm16(apply_biquad_pcm16(samples, 135.0))
    raise ValueError(f"Unknown mode: {mode}")


class SileroVadRunner:
    def __init__(self, model_path: Path):
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        self.sess = ort.InferenceSession(str(model_path), sess_options=opts, providers=["CPUExecutionProvider"])

    def frame_probs(self, pcm16: np.ndarray) -> np.ndarray:
        audio = pcm16.astype(np.float32) / 32768.0
        state = np.zeros((2, 1, 128), dtype=np.float32)
        ctx = np.zeros((64,), dtype=np.float32)
        sr = np.array(16000, dtype=np.int64)
        probs = []
        for off in range(0, (audio.size // 512) * 512, 512):
            frame = audio[off : off + 512]
            inp = np.concatenate([ctx, frame])[None, :]
            ctx = frame[-64:].copy()
            out, state = self.sess.run(None, {"input": inp, "state": state, "sr": sr})
            probs.append(float(out[0, 0]))
        return np.array(probs, dtype=np.float32)


def normalize_for_stt(samples: np.ndarray) -> np.ndarray:
    """Matches LocalStreamingStt.kt normalizeSpeechSamplesForStt."""
    f = samples.astype(np.float32) / 32768.0
    if f.size == 0:
        return f
    active_sq = 0.0
    active_n = 0
    for i in range(0, f.size, 320):
        seg = f[i : i + 320]
        r = math.sqrt(float(np.mean(seg * seg)) + 1e-12)
        if r >= 0.0025:
            active_sq += float(np.sum(seg * seg))
            active_n += seg.size
    active_rms = math.sqrt(active_sq / active_n) if active_n > 0 else float(np.sqrt(np.mean(f * f) + 1e-12))
    if active_rms < 0.0018 or active_rms >= 0.08:
        return f
    max_abs = float(np.max(np.abs(f)))
    if max_abs <= 1e-7:
        return f
    gain = min(12.0, min(0.08 / active_rms, 0.92 / max_abs))
    if gain <= 1.05:
        return f
    return np.clip(f * gain, -0.98, 0.98).astype(np.float32)


def load_sherpa_recognizer(stt_dir: Path):
    if not stt_dir.exists():
        return None
    try:
        import sherpa_onnx
    except ImportError:
        return None
    encoder = next(stt_dir.glob("encoder-*.int8.onnx"), None) or next(stt_dir.glob("encoder-*.onnx"), None)
    decoder = next(stt_dir.glob("decoder-*.onnx"), None)
    joiner = next(stt_dir.glob("joiner-*.int8.onnx"), None) or next(stt_dir.glob("joiner-*.onnx"), None)
    tokens = stt_dir / "tokens.txt"
    if not (encoder and decoder and joiner and tokens.exists()):
        return None
    return sherpa_onnx.OnlineRecognizer.from_transducer(
        tokens=str(tokens),
        encoder=str(encoder),
        decoder=str(decoder),
        joiner=str(joiner),
        num_threads=2,
        sample_rate=16000,
        feature_dim=80,
        decoding_method="greedy_search",
    )


def transcribe_clip(recognizer, pcm16: np.ndarray) -> str:
    stream = recognizer.create_stream()
    samples = normalize_for_stt(pcm16)
    warmup = np.zeros(8000, dtype=np.float32)
    tail = np.zeros(8000, dtype=np.float32)
    stream.accept_waveform(16000, warmup)
    while recognizer.is_ready(stream):
        recognizer.decode_stream(stream)
    recognizer.reset(stream)
    stream.accept_waveform(16000, samples)
    stream.accept_waveform(16000, tail)
    stream.input_finished()
    while recognizer.is_ready(stream):
        recognizer.decode_stream(stream)
    return recognizer.get_result(stream).strip().lower()


def token_recall(ref: str, hyp: str) -> float:
    ref_toks = [t for t in ref.split() if t]
    if not ref_toks:
        return 1.0
    hyp_toks = set(t for t in hyp.split() if t)
    return sum(1 for t in ref_toks if t in hyp_toks) / len(ref_toks)


def mix_at_snr(speech_i16: np.ndarray, noise_unit: np.ndarray, snr_db: float) -> np.ndarray:
    s = speech_i16.astype(np.float64) / 32768.0
    s_rms = rms_energy(s)
    n = noise_unit[: s.size].astype(np.float64)
    n_rms = rms_energy(n)
    scale = (s_rms / (10.0 ** (snr_db / 20.0))) / max(n_rms, 1e-8)
    mixed = s + n * scale
    return np.clip(np.round(mixed * 32767.0), -32768.0, 32767.0).astype(np.int16)


def replay_recorded_pcm(path: Path, vad: SileroVadRunner, recognizer) -> None:
    raw = np.frombuffer(path.read_bytes(), dtype=np.int16)
    print(f"\n=== REPLAY: {path} ({raw.size / SAMPLE_RATE:.2f}s) ===")
    for mode in MODES:
        filt = apply_filter_mode(raw, mode)
        rms = math.sqrt(float(np.mean(filt.astype(np.float64) ** 2)) + 1e-12)
        probs = vad.frame_probs(filt)
        speech_pct = float(np.mean(probs >= 0.42)) * 100.0 if probs.size else 0.0
        tx = transcribe_clip(recognizer, filt) if recognizer else "(no stt)"
        print(f"  {mode:13s} | rms={rms:6.1f} | vad_speech={speech_pct:5.1f}% (max={probs.max() if probs.size else 0:.2f}) | stt={tx!r}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark 1.1 acoustic belt-rumble filters.")
    parser.add_argument("--pcm", type=Path, default=None, help="Optional captured raw 16 kHz PCM16 file to replay.")
    parser.add_argument("--stt-dir", type=Path, default=DEFAULT_STT_DIR, help="Path to sherpa-onnx zipformer-en-20M dir.")
    args = parser.parse_args()

    vad = SileroVadRunner(SILERO_VAD_PATH)
    recognizer = load_sherpa_recognizer(args.stt_dir)
    if args.pcm is not None:
        replay_recorded_pcm(args.pcm, vad, recognizer)
        return

    rng = np.random.default_rng(20261210)

    # 1. Pure Precor running-belt noise (30 seconds scaled to RMS ~3800 matching 06:41 log)
    belt_unit = generate_treadmill_noise(30 * SAMPLE_RATE, rng, profile="run")
    belt_raw = np.clip(np.round(belt_unit * 3800.0), -32768.0, 32767.0).astype(np.int16)
    raw_rms = math.sqrt(float(np.mean(belt_raw.astype(np.float64) ** 2)) + 1e-12)

    print("=== 1. PURE RUNNING-BELT NOISE (30s, RMS ~3800) ===")
    print(f"{'Mode':14s} | {'Post RMS':>8s} | {'Delta dB':>8s} | {'Chunks>=800':>11s} | {'VAD>=0.42':>9s} | {'VAD max':>7s}")
    print("-" * 72)
    for mode in MODES:
        filt = apply_filter_mode(belt_raw, mode)
        f_rms = math.sqrt(float(np.mean(filt.astype(np.float64) ** 2)) + 1e-12)
        delta_db = 20.0 * math.log10(max(f_rms, 1e-6) / raw_rms)
        chunks = filt[: (filt.size // 2048) * 2048].reshape(-1, 2048).astype(np.float64)
        chunk_rms = np.sqrt(np.mean(chunks * chunks, axis=1))
        pct_800 = float(np.mean(chunk_rms >= 800.0)) * 100.0
        probs = vad.frame_probs(filt)
        vad_pct = float(np.mean(probs >= 0.42)) * 100.0
        vad_max = float(probs.max()) if probs.size else 0.0
        print(f"{mode:14s} | {f_rms:8.1f} | {delta_db:+7.2f}d | {pct_800:10.1f}% | {vad_pct:8.1f}% | {vad_max:7.3f}")

    # 2. Voice commands corpus clean & mixed with running-belt noise
    pcm_files = sorted(VOICE_AUDIO_DIR.glob("*.pcm"))
    clips = [(p.stem, np.frombuffer(p.read_bytes(), dtype=np.int16)) for p in pcm_files]
    clean_refs = {name: transcribe_clip(recognizer, audio) for name, audio in clips} if recognizer else {}

    print(f"\n=== 2. COMMAND CORPUS ({len(clips)} clips) x RUNNING-BELT NOISE ===")
    print(f"{'SNR':>6s} | {'Mode':14s} | {'VAD onset':>9s} | {'STT non-blank':>13s} | {'Tok recall':>10s}")
    print("-" * 66)
    for snr_label, snr_db in [("clean", None), ("+10dB", 10.0), ("+5dB", 5.0), ("0dB", 0.0)]:
        noisy_clips = []
        for idx, (name, audio) in enumerate(clips):
            if snr_db is None:
                noisy_clips.append((name, audio))
            else:
                off = (idx * 7919) % max(1, belt_unit.size - audio.size - 1)
                noisy_clips.append((name, mix_at_snr(audio, belt_unit[off : off + audio.size], snr_db)))

        for mode in MODES:
            vad_hits = 0
            non_blank = 0
            recalls = []
            for name, audio in noisy_clips:
                filt = apply_filter_mode(audio, mode)
                probs = vad.frame_probs(filt)
                if probs.size and float(probs.max()) >= 0.35:
                    vad_hits += 1
                if recognizer:
                    hyp = transcribe_clip(recognizer, filt)
                    if hyp:
                        non_blank += 1
                    recalls.append(token_recall(clean_refs[name], hyp))
            n = len(noisy_clips)
            avg_rec = (sum(recalls) / len(recalls) * 100.0) if recalls else 0.0
            print(f"{snr_label:>6s} | {mode:14s} | {vad_hits:3d}/{n:<5d} | {non_blank:5d}/{n:<7d} | {avg_rec:9.1f}%")


if __name__ == "__main__":
    main()
