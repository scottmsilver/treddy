"""Verification test suite for Hey Treddy v2 ONNX model & streaming pipeline."""

from __future__ import annotations

import glob
import os
from pathlib import Path

import numpy as np
import onnx

from tools.wake_word.acoustics import SAMPLE_RATE, float_to_int16, generate_treadmill_noise, scale_to_dbfs
from tools.wake_word.features import (
    HOP_SAMPLES,
    StreamingFeatureExtractor,
    WakeWordScorer,
    simulate_activation_policy,
)

MODEL_PATH = Path("kotlin/app/src/main/assets/hey_treddy.onnx")
ASSETS_DIR = Path("kotlin/app/src/main/assets")

V2_PRESETS = {
    "LOW": (0.85, 3, 0.92, 0.45),
    "BALANCED": (0.78, 2, 0.88, 0.38),
    "HIGH": (0.65, 2, 0.78, 0.30),
}


def test_onnx_contract() -> None:
    assert MODEL_PATH.exists(), f"Missing model asset: {MODEL_PATH}"
    size_bytes = MODEL_PATH.stat().st_size
    assert 150_000 <= size_bytes <= 550_000, f"Unexpected model size: {size_bytes} bytes"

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
    assert max_diff < 1e-5, f"Streaming vs batched diff too large: {max_diff}"
    print(f"[PASS] Streaming (2048-sample chunks) vs batched parity: max_abs_diff={max_diff:.2e}")


def test_36_command_clips_zero_fp() -> None:
    files = sorted(glob.glob("python/tests/voice_audio/*.pcm"))
    assert len(files) == 36, f"Expected 36 voice_audio clips, found {len(files)}"
    ext = StreamingFeatureExtractor(assets_dir=ASSETS_DIR, use_cuda=False)
    scorer = WakeWordScorer(MODEL_PATH, extractor=ext, intra_threads=2)

    max_peak = 0.0
    worst_name = ""
    for f in files:
        pcm = np.fromfile(f, dtype=np.int16)
        scores = scorer.score_pcm(pcm)
        assert scores.size > 0 and np.all(np.isfinite(scores))
        assert float(scores.min()) >= 0.0 and float(scores.max()) <= 1.0
        pk = float(scores.max())
        if pk > max_peak:
            max_peak = pk
            worst_name = os.path.basename(f)
        for preset_name, (thr, consec, peak, rst) in V2_PRESETS.items():
            acts = simulate_activation_policy(scores, thr, consec, peak, rst)
            assert len(acts) == 0, f"False positive on {f} under {preset_name}: peak={pk:.4f}"

    assert max_peak < 0.25, f"Expected wide margin on 36 commands, got max_peak={max_peak:.4f} ({worst_name})"
    print(f"[PASS] 36 real command clips: 0/36 FP across all presets (max_peak={max_peak:.4f} on {worst_name})")


def test_silence_and_treadmill_noise_zero_fp() -> None:
    ext = StreamingFeatureExtractor(assets_dir=ASSETS_DIR, use_cuda=False)
    scorer = WakeWordScorer(MODEL_PATH, extractor=ext, intra_threads=2)
    rng = np.random.default_rng(5678)

    # Pure silence
    sil_scores = scorer.score_pcm(np.zeros(SAMPLE_RATE * 5, dtype=np.int16))
    assert float(sil_scores.max()) < 0.05, f"Silence score too high: {sil_scores.max():.4f}"

    # 30 seconds each of walk / run / idle_fan / mixed treadmill mechanical noise
    max_tm = 0.0
    for prof in ("walk", "run", "idle_fan", "mixed"):
        wav = scale_to_dbfs(generate_treadmill_noise(SAMPLE_RATE * 30, rng, profile=prof), -12.0)
        sc = scorer.score_pcm(float_to_int16(wav))
        max_tm = max(max_tm, float(sc.max()))
        for preset_name, (thr, consec, peak, rst) in V2_PRESETS.items():
            acts = simulate_activation_policy(sc, thr, consec, peak, rst)
            assert len(acts) == 0, f"False accept on treadmill noise ({prof}) under {preset_name}: max={sc.max():.4f}"

    print(f"[PASS] Silence (max={sil_scores.max():.5f}) & 2 min treadmill noise (max={max_tm:.4f}): 0 FAs across all presets")


if __name__ == "__main__":
    test_onnx_contract()
    test_streaming_parity()
    test_36_command_clips_zero_fp()
    test_silence_and_treadmill_noise_zero_fp()
    print("ALL VERIFICATION TESTS PASSED!")
