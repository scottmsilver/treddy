"""Pytest verification suite for Hey Treddy v3 ONNX model, acoustics & streaming pipeline."""

from __future__ import annotations

import glob
import os
from pathlib import Path

import numpy as np
import onnx

from tools.wake_word.acoustics import (
    SAMPLE_RATE,
    apply_far_field_tv,
    float_to_int16,
    generate_treadmill_noise,
    resample_to_16k,
    rms_energy,
    scale_to_dbfs,
)
from tools.wake_word.datasets import load_clips_npz
from tools.wake_word.features import (
    HOP_SAMPLES,
    StreamingFeatureExtractor,
    WakeWordScorer,
    simulate_activation_policy,
)

MODEL_PATH = Path("kotlin/app/src/main/assets/hey_treddy.onnx")
ASSETS_DIR = Path("kotlin/app/src/main/assets")
VOICE_AUDIO_SAMPLE_RATE = 24_000  # python/tests/generate_voice_audio.py writes 24 kHz PCM16

# Exact shipped WakeWordActivationPolicy.kt presets (41bd241)
V3_PRESETS = {
    "LOW": (0.85, 3, 0.92, 0.45),
    "BALANCED": (0.82, 2, 0.92, 0.38),
    "HIGH": (0.65, 2, 0.78, 0.30),
}


def test_onnx_contract() -> None:
    assert MODEL_PATH.exists(), f"Missing model asset: {MODEL_PATH}"
    size_bytes = MODEL_PATH.stat().st_size
    assert 150_000 <= size_bytes < 1_048_576, f"Unexpected model size: {size_bytes} bytes (must be < 1 MB)"

    m = onnx.load(str(MODEL_PATH))
    onnx.checker.check_model(m)
    assert len(m.graph.input) == 1
    assert len(m.graph.output) == 1

    inp = m.graph.input[0]
    out = m.graph.output[0]
    in_dims = [d.dim_value for d in inp.type.tensor_type.shape.dim]
    out_dims = [d.dim_value for d in out.type.tensor_type.shape.dim]
    assert inp.name == "onnx::Flatten_0", f"Input name mismatch: {inp.name}"
    assert out.name == "25", f"Output name mismatch: {out.name}"
    assert in_dims == [1, 16, 96], f"Input shape mismatch: {in_dims}"
    assert out_dims == [1, 1], f"Output shape mismatch: {out_dims}"
    assert inp.type.tensor_type.elem_type == 1, "Input dtype must be float32"
    assert out.type.tensor_type.elem_type == 1, "Output dtype must be float32"
    print(f"[PASS] ONNX contract: {MODEL_PATH} ({size_bytes / 1024:.1f} KB, opset {[o.version for o in m.opset_import]})")


def test_streaming_parity() -> None:
    rng = np.random.default_rng(1234)
    pcm = rng.integers(-15000, 15000, size=SAMPLE_RATE * 3, dtype=np.int16)
    ext = StreamingFeatureExtractor(assets_dir=ASSETS_DIR, use_cuda=False)
    ext.reset()
    stream_wins = []
    for i in range(0, len(pcm), 2048):
        stream_wins.extend(ext.push_pcm_int16(pcm[i : i + 2048]))
    stream_arr = np.stack(stream_wins, axis=0)
    batch_embs = ext.extract_embeddings(pcm[: len(stream_wins) * HOP_SAMPLES], pad_end=False)
    batch_arr = ext.embeddings_to_windows(batch_embs, prepend_silence=True)
    max_diff = float(np.max(np.abs(stream_arr - batch_arr)))
    assert np.isfinite(max_diff) and max_diff < 1e-5, f"Streaming vs batched diff too large: {max_diff}"
    print(f"[PASS] Streaming (2048-sample chunks) vs batched parity: max_abs_diff={max_diff:.2e}")


def test_far_field_tv_acoustics() -> None:
    rng = np.random.default_rng(42)
    tone = np.sin(2.0 * np.pi * 1000.0 * np.arange(SAMPLE_RATE * 2) / SAMPLE_RATE).astype(np.float32) * 0.5
    out = apply_far_field_tv(tone, rng, target_dbfs=-24.0, add_light_hum=False)
    assert out.shape == tone.shape and np.all(np.isfinite(out))
    out_dbfs = 20.0 * np.log10(max(rms_energy(out), 1e-9))
    assert -26.0 <= out_dbfs <= -22.0, f"Expected ~-24 dBFS far-field TV output, got {out_dbfs:.2f} dBFS"
    print(f"[PASS] Far-Field TV augmenter: shape={out.shape}, rms={out_dbfs:.2f} dBFS")


def test_positive_wake_word_activation() -> None:
    """Non-vacuous positive wake test: guarantees a constant-zero model fails."""
    ext = StreamingFeatureExtractor(assets_dir=ASSETS_DIR, use_cuda=False)
    scorer = WakeWordScorer(MODEL_PATH, extractor=ext, intra_threads=2)

    eval_pos_path = Path("/tmp/hey-treddy-train/eval/pos_clean.npz")
    clips: list[np.ndarray] = []
    if eval_pos_path.exists():
        _, all_clips = load_clips_npz(eval_pos_path)
        step = max(1, len(all_clips) // 24)
        clips = all_clips[::step][:24]
    else:
        norman = Path("/tmp/hey-treddy-train/voices/piper/en_US-norman-medium.onnx")
        assert norman.exists(), "No held-out positive clips or cleared voice available to verify positive recall!"
        from piper_tts.voice import PiperVoice

        pv = PiperVoice.load(str(norman))
        for phrase in ("Hey Treddy", "Hey, Treddy!", "Hey Treddy, set speed to three"):
            chunks = list(pv.synthesize(phrase))
            wav = resample_to_16k(np.concatenate([c.audio_float_array for c in chunks]), chunks[0].sample_rate)
            wav = np.concatenate([np.zeros(8000, dtype=np.float32), wav, np.zeros(9600, dtype=np.float32)])
            clips.append(scale_to_dbfs(wav, -14.0))

    assert len(clips) > 0
    hits_bal = 0
    peaks = []
    thr, consec, peak, rst = V3_PRESETS["BALANCED"]
    for wav in clips:
        scores = scorer.score_pcm(float_to_int16(wav))
        assert scores.size > 0 and np.all(np.isfinite(scores))
        peaks.append(float(scores.max()))
        if len(simulate_activation_policy(scores, thr, consec, peak, rst)) > 0:
            hits_bal += 1
    recall = hits_bal / len(clips)
    assert recall >= 0.90, f"Held-out positive recall too low: {hits_bal}/{len(clips)} ({100*recall:.1f}%)"
    print(f"[PASS] Held-out unseen-speaker positive recall (BALANCED): {hits_bal}/{len(clips)} ({100*recall:.1f}%, median peak={np.median(peaks):.4f})")


def test_36_command_fixtures_zero_fp() -> None:
    files = sorted(glob.glob("python/tests/voice_audio/*.pcm"))
    assert len(files) == 36, f"Expected 36 voice_audio fixtures, found {len(files)}"
    ext = StreamingFeatureExtractor(assets_dir=ASSETS_DIR, use_cuda=False)
    scorer = WakeWordScorer(MODEL_PATH, extractor=ext, intra_threads=2)

    max_peak = 0.0
    worst_name = ""
    fp_counts = {k: 0 for k in V3_PRESETS}
    for f in files:
        pcm_24k = np.fromfile(f, dtype=np.int16).astype(np.float32) / 32768.0
        pcm_16k = float_to_int16(resample_to_16k(pcm_24k, VOICE_AUDIO_SAMPLE_RATE))
        scores = scorer.score_pcm(pcm_16k)
        assert scores.size > 0 and np.all(np.isfinite(scores))
        assert float(scores.min()) >= 0.0 and float(scores.max()) <= 1.0
        pk = float(scores.max())
        if pk > max_peak:
            max_peak = pk
            worst_name = os.path.basename(f)
        for preset_name, (thr, consec, peak, rst) in V3_PRESETS.items():
            if len(simulate_activation_policy(scores, thr, consec, peak, rst)) > 0:
                fp_counts[preset_name] += 1

    assert fp_counts["LOW"] == 0, f"LOW preset had {fp_counts['LOW']}/36 FPs (worst={worst_name} {max_peak:.4f})"
    assert fp_counts["BALANCED"] == 0, f"BALANCED preset had {fp_counts['BALANCED']}/36 FPs (worst={worst_name} {max_peak:.4f})"
    assert fp_counts["HIGH"] == 0, f"HIGH preset had {fp_counts['HIGH']}/36 FPs (worst={worst_name} {max_peak:.4f})"
    print(f"[PASS] 36 Gemini-TTS command fixtures (24 kHz -> 16 kHz): 0/36 FP across all presets (max_peak={max_peak:.4f} on {worst_name})")


def test_heldout_tv_confusers_zero_fp() -> None:
    """Verify 0 FPs on held-out unseen-speaker TV/podcast confuser clips (clean & far-field)."""
    tv_clean_path = Path("/tmp/hey-treddy-train/eval/tv_clean.npz")
    tv_ff_path = Path("/tmp/hey-treddy-train/eval/tv_farfield.npz")
    if not (tv_clean_path.exists() and tv_ff_path.exists()):
        print("[SKIP] Held-out TV eval cache not present on disk")
        return
    ext = StreamingFeatureExtractor(assets_dir=ASSETS_DIR, use_cuda=False)
    scorer = WakeWordScorer(MODEL_PATH, extractor=ext, intra_threads=2)
    thr, consec, peak, rst = V3_PRESETS["BALANCED"]

    for label, path in (("tv_clean", tv_clean_path), ("tv_farfield", tv_ff_path)):
        tags, clips = load_clips_npz(path)
        fps = []
        max_pk = 0.0
        for tag, wav in zip(tags, clips):
            sc = scorer.score_pcm(float_to_int16(wav))
            pk = float(sc.max()) if sc.size else 0.0
            max_pk = max(max_pk, pk)
            if len(simulate_activation_policy(sc, thr, consec, peak, rst)) > 0:
                fps.append((tag, pk))
        assert len(fps) == 0, f"TV confuser {label} had {len(fps)}/{len(clips)} FPs at BALANCED: {fps[:5]}"
        print(f"[PASS] Held-out {label} ({len(clips)} unseen-speaker clips): 0 FPs at BALANCED (max_peak={max_pk:.4f})")


def test_silence_and_treadmill_noise_zero_fp() -> None:
    ext = StreamingFeatureExtractor(assets_dir=ASSETS_DIR, use_cuda=False)
    scorer = WakeWordScorer(MODEL_PATH, extractor=ext, intra_threads=2)
    rng = np.random.default_rng(5678)

    sil_scores = scorer.score_pcm(np.zeros(SAMPLE_RATE * 5, dtype=np.int16))
    assert float(sil_scores.max()) < 0.05, f"Silence score too high: {sil_scores.max():.4f}"

    max_tm = 0.0
    for prof in ("walk", "run", "idle_fan", "mixed"):
        wav = scale_to_dbfs(generate_treadmill_noise(SAMPLE_RATE * 30, rng, profile=prof), -12.0)
        sc = scorer.score_pcm(float_to_int16(wav))
        max_tm = max(max_tm, float(sc.max()))
        for preset_name, (thr, consec, peak, rst) in V3_PRESETS.items():
            acts = simulate_activation_policy(sc, thr, consec, peak, rst)
            assert len(acts) == 0, f"False accept on treadmill noise ({prof}) under {preset_name}: max={sc.max():.4f}"

    print(f"[PASS] Silence (max={sil_scores.max():.5f}) & 2 min treadmill noise (max={max_tm:.4f}): 0 FAs across all presets")


if __name__ == "__main__":
    test_onnx_contract()
    test_streaming_parity()
    test_far_field_tv_acoustics()
    test_positive_wake_word_activation()
    test_36_command_fixtures_zero_fp()
    test_heldout_tv_confusers_zero_fp()
    test_silence_and_treadmill_noise_zero_fp()
    print("ALL VERIFICATION TESTS PASSED!")
