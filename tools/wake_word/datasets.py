"""Reproducible, strictly permissively-licensed dataset builder for Hey Treddy v2.

Every audio/TTS source is verified permissive (Apache 2.0, MIT, CC0, Public Domain, CC BY 4.0)
with zero NonCommercial (NC) or ShareAlike (SA) dependencies.
All generated raw data and extracted features live outside git under --work-dir
(default: /tmp/hey-treddy-train).

Strict speaker/dataset separation:
  - Train voices/speakers and LibriSpeech train/validation splits NEVER overlap with eval.
  - Eval sets (unseen positive speakers, unseen adversarial speakers, 36 repo command clips,
    and 10.5 h LibriSpeech test-clean + test-other) are strictly held out.
"""

from __future__ import annotations

import argparse
import glob
import io
import json
import multiprocessing as mp
import os
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow.parquet as pq
import soundfile as sf

from tools.wake_word.acoustics import (
    SAMPLE_RATE,
    apply_mic_eq,
    apply_rir,
    apply_speed_jitter,
    float_to_int16,
    generate_shoebox_rir,
    generate_treadmill_noise,
    mix_at_snr,
    resample_to_16k,
    scale_to_dbfs,
    trim_silence,
)
from tools.wake_word.features import (
    EMBEDDING_WINDOW_FRAMES,
    HOP_SAMPLES,
    StreamingFeatureExtractor,
)

# ---------------------------------------------------------------------------
# Strict Train vs Held-Out Eval Voice Registries (ALL verified permissive!)
# ---------------------------------------------------------------------------

# Kokoro-82M (hexgrad/Kokoro-82M): Apache 2.0
KOKORO_TRAIN_VOICES = [
    ("af_alloy", "en-us"),
    ("af_aoede", "en-us"),
    ("af_heart", "en-us"),
    ("af_jessica", "en-us"),
    ("af_kore", "en-us"),
    ("af_nicole", "en-us"),
    ("af_river", "en-us"),
    ("af_sarah", "en-us"),
    ("af_sky", "en-us"),
    ("am_adam", "en-us"),
    ("am_echo", "en-us"),
    ("am_eric", "en-us"),
    ("am_liam", "en-us"),
    ("am_onyx", "en-us"),
    ("am_puck", "en-us"),
    ("am_santa", "en-us"),
    ("bf_alice", "en-gb"),
    ("bf_isabella", "en-gb"),
    ("bf_lily", "en-gb"),
    ("bm_daniel", "en-gb"),
    ("bm_fable", "en-gb"),
    ("bm_lewis", "en-gb"),
]

# 6 strictly held-out Kokoro voices (3 US + 3 GB, 3 F + 3 M)
KOKORO_EVAL_VOICES = [
    ("af_bella", "en-us"),
    ("af_nova", "en-us"),
    ("am_michael", "en-us"),
    ("am_fenrir", "en-us"),
    ("bf_emma", "en-gb"),
    ("bm_george", "en-gb"),
]

# Piper single-speaker verified permissive voices
PIPER_SINGLE_TRAIN = [
    "en_US-joe-medium",       # CC0
    "en_US-john-medium",      # Public Domain
    "en_US-ljspeech-medium",  # Public Domain
    "en_US-kristin-medium",   # Public Domain
    "en_GB-alba-medium",      # CC BY 4.0
    "en_US-sam-medium",       # Apache 2.0
]

PIPER_SINGLE_EVAL = [
    "en_US-bryce-medium",     # Public Domain
    "en_US-norman-medium",    # Public Domain
    "en_GB-cori-medium",      # CC BY 4.0
]

# Piper multi-speaker verified CC BY 4.0 speaker ID splits (disjoint!)
LIBRITTS_TRAIN_SPK = list(range(0, 800, 3))[:240]     # 240 speakers from [0..799]
LIBRITTS_EVAL_SPK = list(range(800, 904, 2))[:48]     # 48 unseen speakers from [800..903]
VCTK_TRAIN_SPK = list(range(0, 84))                   # 84 speakers from [0..83]
VCTK_EVAL_SPK = list(range(85, 109))                  # 24 unseen speakers from [85..108]

# ---------------------------------------------------------------------------
# Phrases
# ---------------------------------------------------------------------------

POSITIVE_PHRASES = [
    "Hey Treddy",
    "Hey, Treddy",
    "Hey Treddy!",
    "Hey Treddy?",
    "Hey... Treddy",
]

# Continuation tails spliced after "Hey Treddy" for same-breath command robustness
CONTINUATION_TAILS = [
    "set speed to three",
    "set speed to five",
    "incline to four",
    "incline zero",
    "pause",
    "stop",
    "resume",
    "go faster",
    "slow down",
    "add five minutes",
    "skip interval",
    "how much time is left",
    "what is my speed",
    "start a beginner workout",
    "extend thirty seconds",
    "flatten the incline",
]

# Adversarial phonetic near-misses & conversational hard negatives
ADVERSARIAL_PHRASES = [
    # Direct 1-phoneme minimal pairs (highest priority!)
    "hey ready",
    "hey, ready",
    "hey teddy",
    "hey, teddy",
    "hey freddy",
    "hey, freddy",
    "hey eddie",
    "hey, eddie",
    "hey buddy",
    "hey, buddy",
    "hey reddy",
    "hey terry",
    "hey trevor",
    "hey travis",
    "hey tracy",
    "hey trent",
    "hey troy",
    "hey betty",
    "hey hetty",
    "hey neddy",
    "hey steady",
    # Other wake words & "hey ..." openers
    "hey siri",
    "hey google",
    "hey alexa",
    "hey there",
    "hey guys",
    "hey everybody",
    "hey stop",
    "hey pause",
    "hey wait",
    "hey let's go",
    "hey",
    # Standalone / partial target words (must NOT trigger without "Hey")
    "treddy",
    "treadmill",
    "tread",
    "tred",
    "ready",
    "steady",
    "already",
    "reddy",
    "teddy",
    "freddy",
    "eddie",
    "thirty",
    "twenty",
    "heavy",
    "tricky",
    "pretty",
    "credit",
    "shredded",
    "dreaded",
    "threaded",
    "heady",
    "bread",
    "red",
    # Conversational phrases containing near-misses
    "are you ready",
    "get ready",
    "ready steady go",
    "ready to run",
    "already set",
    "already done",
    "keep a steady pace",
    "get on the treadmill",
    "speed to thirty",
    "twenty minutes left",
    "pretty fast pace",
    "heavy breathing right now",
    "that was tricky",
    "tread lightly on the belt",
    # Non-wake treadmill commands (so commands alone never wake)
    "set speed to three",
    "set speed to five point five",
    "increase incline to six",
    "stop everything",
    "emergency stop",
    "shorten interval",
    "extend thirty seconds",
    "speed go faster",
    "slow down to walking",
    "start a five k workout",
    "start a hill workout",
    "how much time is left",
]


# ---------------------------------------------------------------------------
# Worker helpers (each worker initializes its own ONNX sessions cleanly)
# ---------------------------------------------------------------------------

def _force_single_thread_ort() -> None:
    """Prevent ONNX Runtime inside Kokoro/Piper workers from oversubscribing CPU cores."""
    import onnxruntime as ort

    if getattr(ort, "_wake_single_thread_patched", False):
        return
    _orig_init = ort.InferenceSession.__init__

    def _patched_init(self, path_or_bytes, sess_options=None, providers=None, **kwargs):
        if sess_options is None:
            sess_options = ort.SessionOptions()
        sess_options.intra_op_num_threads = 1
        sess_options.inter_op_num_threads = 1
        if providers is None:
            providers = ["CPUExecutionProvider"]
        return _orig_init(self, path_or_bytes, sess_options=sess_options, providers=providers, **kwargs)

    ort.InferenceSession.__init__ = _patched_init
    ort._wake_single_thread_patched = True


def _synth_kokoro_batch(args: tuple[str, list[tuple[str, str]], list[str], list[float], int]) -> list[tuple[str, np.ndarray]]:
    """Synthesize (tag, float32_16k) clips for a subset of Kokoro voices."""
    work_dir, voices, phrases, speeds, seed = args
    _force_single_thread_ort()
    from kokoro_onnx import Kokoro

    kokoro_dir = Path(work_dir) / "voices" / "kokoro"
    k = Kokoro(str(kokoro_dir / "kokoro-v1.0.onnx"), str(kokoro_dir / "voices-v1.0.bin"))
    rng = np.random.default_rng(seed)
    results: list[tuple[str, np.ndarray]] = []
    for voice, lang in voices:
        for phrase in phrases:
            for spd in speeds:
                try:
                    jitter = float(rng.uniform(-0.03, 0.03))
                    samples, sr = k.create(phrase, voice=voice, speed=max(0.7, spd + jitter), lang=lang)
                    wav = resample_to_16k(samples, sr)
                    wav = trim_silence(wav, thresh_db=-38.0, pad_samples=640)
                    if wav.size >= 3200:  # >= 0.2 s
                        results.append((f"kokoro:{voice}:{phrase}", wav.astype(np.float32)))
                except Exception:
                    continue
    return results


def _synth_piper_multi_batch(
    args: tuple[str, str, list[int], list[str], list[float], int]
) -> list[tuple[str, np.ndarray]]:
    """Synthesize (tag, float32_16k) clips for a multi-speaker Piper model."""
    work_dir, model_name, speaker_ids, phrases, length_scales, seed = args
    _force_single_thread_ort()
    from piper_tts.config import SynthesisConfig
    from piper_tts.voice import PiperVoice

    model_path = Path(work_dir) / "voices" / "piper" / f"{model_name}.onnx"
    pv = PiperVoice.load(str(model_path))
    rng = np.random.default_rng(seed)
    results: list[tuple[str, np.ndarray]] = []
    for spk in speaker_ids:
        for phrase in phrases:
            for ls in length_scales:
                cfg = SynthesisConfig(
                    speaker_id=spk,
                    length_scale=float(max(0.7, ls + rng.uniform(-0.04, 0.04))),
                    noise_scale=float(rng.uniform(0.55, 0.78)),
                    noise_w_scale=float(rng.uniform(0.65, 0.92)),
                )
                chunks = list(pv.synthesize(phrase, syn_config=cfg))
                if not chunks:
                    continue
                audio = np.concatenate([c.audio_float_array for c in chunks]).astype(np.float32)
                wav = resample_to_16k(audio, chunks[0].sample_rate)
                wav = trim_silence(wav, thresh_db=-38.0, pad_samples=640)
                if wav.size >= 3200:
                    results.append((f"piper:{model_name}:s{spk}:{phrase}", wav.astype(np.float32)))
    return results


def _synth_piper_single_batch(
    args: tuple[str, list[str], list[str], list[float], int]
) -> list[tuple[str, np.ndarray]]:
    """Synthesize (tag, float32_16k) clips for single-speaker Piper models."""
    work_dir, model_names, phrases, length_scales, seed = args
    _force_single_thread_ort()
    from piper_tts.config import SynthesisConfig
    from piper_tts.voice import PiperVoice

    rng = np.random.default_rng(seed)
    results: list[tuple[str, np.ndarray]] = []
    for model_name in model_names:
        model_path = Path(work_dir) / "voices" / "piper" / f"{model_name}.onnx"
        pv = PiperVoice.load(str(model_path))
        for phrase in phrases:
            for ls in length_scales:
                cfg = SynthesisConfig(
                    length_scale=float(max(0.7, ls + rng.uniform(-0.04, 0.04))),
                    noise_scale=float(rng.uniform(0.55, 0.78)),
                    noise_w_scale=float(rng.uniform(0.65, 0.92)),
                )
                chunks = list(pv.synthesize(phrase, syn_config=cfg))
                if not chunks:
                    continue
                audio = np.concatenate([c.audio_float_array for c in chunks]).astype(np.float32)
                wav = resample_to_16k(audio, chunks[0].sample_rate)
                wav = trim_silence(wav, thresh_db=-38.0, pad_samples=640)
                if wav.size >= 3200:
                    results.append((f"piper:{model_name}:{phrase}", wav.astype(np.float32)))
    return results


def _save_clips_npz(path: Path, clips: list[tuple[str, np.ndarray]]) -> None:
    """Save variable-length float32 clips compactly as int16 + offsets in .npz."""
    offsets = np.zeros(len(clips) + 1, dtype=np.int64)
    chunks = []
    tags = []
    for i, (tag, wav) in enumerate(clips):
        i16 = float_to_int16(wav)
        chunks.append(i16)
        offsets[i + 1] = offsets[i] + i16.size
        tags.append(tag)
    flat = np.concatenate(chunks) if chunks else np.empty(0, dtype=np.int16)
    np.savez(path, pcm=flat, offsets=offsets, tags=np.array(tags, dtype=object))


def load_clips_npz(path: Path) -> tuple[list[str], list[np.ndarray]]:
    d = np.load(path, allow_pickle=True)
    pcm = d["pcm"]
    offsets = d["offsets"]
    tags = d["tags"].tolist()
    clips = [pcm[offsets[i] : offsets[i + 1]].astype(np.float32) / 32767.0 for i in range(len(tags))]
    return tags, clips


# ---------------------------------------------------------------------------
# Stage 1: Synthesize Raw TTS Pools (Train & Strictly Held-Out Eval)
# ---------------------------------------------------------------------------

def build_raw_tts_pools(work_dir: Path, workers: int) -> None:
    raw_dir = work_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    print("[1/4] Synthesizing raw TTS pools (train + strictly held-out eval)...")

    # --- Train Positives ---
    pos_train_path = raw_dir / "train_pos_clips.npz"
    if not pos_train_path.exists():
        tasks = []
        # Kokoro train voices (22 voices x 3 phrases x 2 speeds = 132 clips, 1-2 voices/task for max parallelism)
        for idx in range(0, len(KOKORO_TRAIN_VOICES), 2):
            tasks.append(("kokoro", (str(work_dir), KOKORO_TRAIN_VOICES[idx : idx + 2], POSITIVE_PHRASES[:3], [0.92, 1.08], 100 + idx)))
        # Piper LibriTTS-R train speakers (240 speakers x 3 phrases x 2 speeds = 1440 clips)
        for idx in range(0, len(LIBRITTS_TRAIN_SPK), 30):
            tasks.append(("piper_multi", (str(work_dir), "en_US-libritts_r-medium", LIBRITTS_TRAIN_SPK[idx : idx + 30], POSITIVE_PHRASES[:3], [0.90, 1.08], 200 + idx)))
        # Piper VCTK train speakers (84 speakers x 3 phrases x 2 speeds = 504 clips)
        for idx in range(0, len(VCTK_TRAIN_SPK), 21):
            tasks.append(("piper_multi", (str(work_dir), "en_GB-vctk-medium", VCTK_TRAIN_SPK[idx : idx + 21], POSITIVE_PHRASES[:3], [0.92, 1.08], 300 + idx)))
        # Piper single-speaker train (6 voices x 5 phrases x 4 speeds = 120 clips)
        tasks.append(("piper_single", (str(work_dir), PIPER_SINGLE_TRAIN, POSITIVE_PHRASES, [0.85, 0.95, 1.05, 1.18], 400)))

        clips = _run_synth_tasks(tasks, workers)
        _save_clips_npz(pos_train_path, clips)
        print(f"  Saved {len(clips)} raw train positive clips -> {pos_train_path} ({time.time()-t0:.1f}s)")
    else:
        print(f"  Cached: {pos_train_path}")

    # --- Train Continuation Tails (for same-breath splicing) ---
    tails_path = raw_dir / "train_continuation_tails.npz"
    if not tails_path.exists():
        tasks = [
            ("kokoro", (str(work_dir), KOKORO_TRAIN_VOICES[0:4], CONTINUATION_TAILS[:8], [1.0], 500)),
            ("kokoro", (str(work_dir), KOKORO_TRAIN_VOICES[4:8], CONTINUATION_TAILS[8:], [1.0], 501)),
            ("piper_multi", (str(work_dir), "en_US-libritts_r-medium", LIBRITTS_TRAIN_SPK[:30], CONTINUATION_TAILS[:8], [1.0], 502)),
            ("piper_single", (str(work_dir), PIPER_SINGLE_TRAIN, CONTINUATION_TAILS, [1.0], 503)),
        ]
        clips = _run_synth_tasks(tasks, workers)
        _save_clips_npz(tails_path, clips)
        print(f"  Saved {len(clips)} raw continuation tails -> {tails_path} ({time.time()-t0:.1f}s)")
    else:
        print(f"  Cached: {tails_path}")

    # --- Train Adversarial Hard Negatives ---
    adv_train_path = raw_dir / "train_adv_clips.npz"
    if not adv_train_path.exists():
        tasks = []
        # Kokoro train voices: every voice gets 16 rotating adversarial phrases (covering all 80+ phrases, 352 clips total)
        for idx, v in enumerate(KOKORO_TRAIN_VOICES):
            ph = [ADVERSARIAL_PHRASES[(idx * 5 + j) % len(ADVERSARIAL_PHRASES)] for j in range(16)]
            tasks.append(("kokoro", (str(work_dir), [v], ph, [1.0], 600 + idx)))
        # Piper LibriTTS-R train speakers: 120 speakers x 16 rotating phrases = 1920 clips
        for b in range(8):
            spks = LIBRITTS_TRAIN_SPK[b * 15 : (b + 1) * 15]
            ph = [ADVERSARIAL_PHRASES[(b * 10 + j) % len(ADVERSARIAL_PHRASES)] for j in range(16)]
            tasks.append(("piper_multi", (str(work_dir), "en_US-libritts_r-medium", spks, ph, [1.0], 700 + b)))
        # Piper VCTK train speakers: 48 speakers x 16 rotating phrases = 768 clips
        for b in range(4):
            spks = VCTK_TRAIN_SPK[b * 12 : (b + 1) * 12]
            ph = [ADVERSARIAL_PHRASES[(b * 12 + j) % len(ADVERSARIAL_PHRASES)] for j in range(16)]
            tasks.append(("piper_multi", (str(work_dir), "en_GB-vctk-medium", spks, ph, [1.0], 750 + b)))
        # Piper single-speaker train: 6 voices x ALL adversarial phrases = ~480 clips
        for idx, m in enumerate(PIPER_SINGLE_TRAIN):
            tasks.append(("piper_single", (str(work_dir), [m], ADVERSARIAL_PHRASES, [1.0], 780 + idx)))

        clips = _run_synth_tasks(tasks, workers)
        _save_clips_npz(adv_train_path, clips)
        print(f"  Saved {len(clips)} raw train adversarial clips -> {adv_train_path} ({time.time()-t0:.1f}s)")
    else:
        print(f"  Cached: {adv_train_path}")

    # --- STRICTLY HELD-OUT Eval Positives (UNSEEN speakers ONLY!) ---
    pos_eval_path = raw_dir / "eval_pos_clips.npz"
    if not pos_eval_path.exists():
        tasks = [
            ("kokoro", (str(work_dir), KOKORO_EVAL_VOICES[0:2], POSITIVE_PHRASES[:3], [0.92, 1.08], 800)),
            ("kokoro", (str(work_dir), KOKORO_EVAL_VOICES[2:4], POSITIVE_PHRASES[:3], [0.92, 1.08], 801)),
            ("kokoro", (str(work_dir), KOKORO_EVAL_VOICES[4:6], POSITIVE_PHRASES[:3], [0.92, 1.08], 802)),
            ("piper_multi", (str(work_dir), "en_US-libritts_r-medium", LIBRITTS_EVAL_SPK[:24], POSITIVE_PHRASES[:2], [0.95, 1.05], 803)),
            ("piper_multi", (str(work_dir), "en_US-libritts_r-medium", LIBRITTS_EVAL_SPK[24:], POSITIVE_PHRASES[:2], [0.95, 1.05], 804)),
            ("piper_multi", (str(work_dir), "en_GB-vctk-medium", VCTK_EVAL_SPK, POSITIVE_PHRASES[:2], [1.0], 805)),
            ("piper_single", (str(work_dir), PIPER_SINGLE_EVAL, POSITIVE_PHRASES[:3], [0.90, 1.0, 1.10], 806)),
        ]
        clips = _run_synth_tasks(tasks, workers)
        _save_clips_npz(pos_eval_path, clips)
        print(f"  Saved {len(clips)} STRICTLY HELD-OUT eval positive clips -> {pos_eval_path} ({time.time()-t0:.1f}s)")
    else:
        print(f"  Cached: {pos_eval_path}")

    # --- STRICTLY HELD-OUT Eval Same-Breath Positives (UNSEEN speakers ONLY!) ---
    pos_sb_eval_path = raw_dir / "eval_pos_same_breath_clips.npz"
    if not pos_sb_eval_path.exists():
        sb_phrases = [
            "Hey Treddy, set speed to three",
            "Hey Treddy, pause",
            "Hey Treddy, incline five",
            "Hey Treddy, go faster",
            "Hey Treddy, stop",
            "Hey Treddy, how much time is left",
        ]
        tasks = [
            ("kokoro", (str(work_dir), KOKORO_EVAL_VOICES[0:3], sb_phrases[:4], [1.0], 850)),
            ("kokoro", (str(work_dir), KOKORO_EVAL_VOICES[3:6], sb_phrases[2:], [1.0], 851)),
            ("piper_multi", (str(work_dir), "en_US-libritts_r-medium", LIBRITTS_EVAL_SPK[:20], sb_phrases[:4], [1.0], 852)),
            ("piper_single", (str(work_dir), PIPER_SINGLE_EVAL, sb_phrases, [1.0], 853)),
        ]
        clips = _run_synth_tasks(tasks, workers)
        _save_clips_npz(pos_sb_eval_path, clips)
        print(f"  Saved {len(clips)} STRICTLY HELD-OUT same-breath eval positive clips -> {pos_sb_eval_path} ({time.time()-t0:.1f}s)")
    else:
        print(f"  Cached: {pos_sb_eval_path}")

    # --- STRICTLY HELD-OUT Eval Adversarial Near-Misses (UNSEEN speakers ONLY!) ---
    adv_eval_path = raw_dir / "eval_adv_clips.npz"
    if not adv_eval_path.exists():
        eval_adv_phrases = ADVERSARIAL_PHRASES[:55]  # All core minimal pairs & conversational near-misses
        tasks = []
        for idx, v in enumerate(KOKORO_EVAL_VOICES):
            tasks.append(("kokoro", (str(work_dir), [v], eval_adv_phrases[:22], [1.0], 900 + idx)))
        tasks.append(("piper_multi", (str(work_dir), "en_US-libritts_r-medium", LIBRITTS_EVAL_SPK[:16], eval_adv_phrases[:22], [1.0], 910)))
        tasks.append(("piper_multi", (str(work_dir), "en_GB-vctk-medium", VCTK_EVAL_SPK[:10], eval_adv_phrases[:22], [1.0], 911)))
        tasks.append(("piper_single", (str(work_dir), PIPER_SINGLE_EVAL, eval_adv_phrases, [1.0], 912)))
        clips = _run_synth_tasks(tasks, workers)
        _save_clips_npz(adv_eval_path, clips)
        print(f"  Saved {len(clips)} STRICTLY HELD-OUT eval adversarial clips -> {adv_eval_path} ({time.time()-t0:.1f}s)")
    else:
        print(f"  Cached: {adv_eval_path}")


def _run_synth_tasks(tasks: list[tuple[str, tuple]], workers: int) -> list[tuple[str, np.ndarray]]:
    fn_map = {
        "kokoro": _synth_kokoro_batch,
        "piper_multi": _synth_piper_multi_batch,
        "piper_single": _synth_piper_single_batch,
    }
    all_clips: list[tuple[str, np.ndarray]] = []
    with ProcessPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(fn_map[kind], arg) for kind, arg in tasks]
        for fut in as_completed(futs):
            all_clips.extend(fut.result())
    return all_clips


# ---------------------------------------------------------------------------
# Stage 2: Extract Streaming Embeddings for Real Speech Corpora (CPU mel -> GPU emb)
# ---------------------------------------------------------------------------

def _mel_from_pcm_cpu(ext: StreamingFeatureExtractor, pcm_int16: np.ndarray, pad_end: bool = False) -> np.ndarray:
    """Fast CPU-only streaming melspectrogram -> compact (n_hops*8, 32) float32 array."""
    from tools.wake_word.features import MEL_BINS, MEL_CHUNK_SAMPLES, MEL_CONTEXT_SAMPLES, MEL_FRAMES_PER_HOP

    pcm = np.asarray(pcm_int16, dtype=np.int16)
    if pcm.size == 0:
        return np.empty((0, MEL_BINS), dtype=np.float32)
    if pad_end:
        rem = pcm.size % HOP_SAMPLES
        if rem != 0:
            pcm = np.concatenate([pcm, np.zeros(HOP_SAMPLES - rem, dtype=np.int16)])
    n_hops = pcm.size // HOP_SAMPLES
    if n_hops == 0:
        return np.empty((0, MEL_BINS), dtype=np.float32)
    full = np.concatenate([np.zeros(MEL_CONTEXT_SAMPLES, dtype=np.float32), pcm[: n_hops * HOP_SAMPLES].astype(np.float32)])
    chunks = np.ascontiguousarray(
        np.lib.stride_tricks.sliding_window_view(full, MEL_CHUNK_SAMPLES)[::HOP_SAMPLES],
        dtype=np.float32,
    )
    mels = np.empty((n_hops, MEL_FRAMES_PER_HOP, MEL_BINS), dtype=np.float32)
    for i in range(n_hops):
        out = ext.melspec_sess.run(None, {ext.mel_input_name: chunks[i : i + 1]})[0]
        mels[i] = out[0, 0, :, :] / 10.0 + 2.0
    return mels.reshape(n_hops * MEL_FRAMES_PER_HOP, MEL_BINS)


def _embed_mel_streams_gpu(gpu_ext: StreamingFeatureExtractor, mel_streams: list[np.ndarray]) -> list[np.ndarray]:
    """Batch-run embedding_model.onnx on GPU over a list of (n_hops*8, 32) mel streams."""
    from tools.wake_word.features import MEL_FRAMES_PER_HOP, MEL_WINDOW_FRAMES

    sil_prefix = np.tile(gpu_ext.silence_mel_frame[None, :], (MEL_WINDOW_FRAMES - MEL_FRAMES_PER_HOP, 1))
    all_wins: list[np.ndarray] = []
    lengths: list[int] = []
    for m in mel_streams:
        n_hops = m.shape[0] // MEL_FRAMES_PER_HOP
        if n_hops == 0:
            lengths.append(0)
            continue
        padded = np.concatenate([sil_prefix, m.astype(np.float32)], axis=0)
        wins = np.stack(
            [padded[i * MEL_FRAMES_PER_HOP : i * MEL_FRAMES_PER_HOP + MEL_WINDOW_FRAMES] for i in range(n_hops)],
            axis=0,
        )[..., None]
        all_wins.append(wins)
        lengths.append(n_hops)

    if not all_wins:
        return [np.empty((0, 96), dtype=np.float32) for _ in mel_streams]

    big_wins = np.concatenate(all_wins, axis=0)
    big_embs = gpu_ext.embed_mel_windows(big_wins)
    out: list[np.ndarray] = []
    pos = 0
    for n in lengths:
        out.append(big_embs[pos : pos + n])
        pos += n
    return out


def _extract_parquet_mels_worker(args: tuple[list[tuple[str, int, int]], str, bool, int]) -> tuple[list[np.ndarray], float, int]:
    """Decode & augment parquet rows into compact float16 mel streams on CPU."""
    shards, assets_dir, add_treadmill_noise, seed = args
    ext = StreamingFeatureExtractor(assets_dir=assets_dir, intra_threads=1, use_cuda=False)
    rng = np.random.default_rng(seed)

    stream_buf: list[np.ndarray] = []
    stream_samples = 0
    total_samples = 0
    utt_count = 0
    mel_streams: list[np.ndarray] = []

    def flush_stream() -> None:
        nonlocal stream_buf, stream_samples
        if not stream_buf:
            return
        pcm_f = np.concatenate(stream_buf).astype(np.float32)
        if add_treadmill_noise:
            noise = generate_treadmill_noise(pcm_f.size, rng)
            snr = float(rng.uniform(2.0, 18.0))
            pcm_f = mix_at_snr(pcm_f, noise, snr)
            if rng.random() < 0.5:
                pcm_f = apply_mic_eq(pcm_f, rng)
            pcm_f = scale_to_dbfs(pcm_f, float(rng.uniform(-24.0, -8.0)))
        else:
            pcm_f = scale_to_dbfs(pcm_f, float(rng.uniform(-24.0, -10.0)))
        m = _mel_from_pcm_cpu(ext, float_to_int16(pcm_f), pad_end=False)
        if m.shape[0] >= EMBEDDING_WINDOW_FRAMES * 8:
            mel_streams.append(m.astype(np.float16))
        stream_buf = []
        stream_samples = 0

    for pf, row_start, row_end in shards:
        schema_names = pq.read_schema(pf).names
        cols = ["audio"] + (["text"] if "text" in schema_names else [])
        table = pq.read_table(pf, columns=cols).slice(row_start, row_end - row_start)
        has_text = "text" in table.column_names
        audio_col = table["audio"].to_pylist()
        text_col = table["text"].to_pylist() if has_text else None
        for idx, item in enumerate(audio_col):
            if text_col is not None and "treddy" in str(text_col[idx]).lower():
                continue
            wav, sr = sf.read(io.BytesIO(item["bytes"]), dtype="float32")
            if wav.ndim > 1:
                wav = wav.mean(axis=-1)
            if sr != SAMPLE_RATE:
                wav = resample_to_16k(wav, sr)
            if wav.size < 1600:
                continue
            pause = np.zeros(int(rng.uniform(0.15, 0.45) * SAMPLE_RATE), dtype=np.float32)
            stream_buf.append(wav)
            stream_buf.append(pause)
            stream_samples += wav.size + pause.size
            total_samples += wav.size + pause.size
            utt_count += 1
            if stream_samples >= SAMPLE_RATE * 60:
                flush_stream()
    flush_stream()
    return mel_streams, total_samples / SAMPLE_RATE / 3600.0, utt_count


def _shard_parquets(parquet_files: list[str], n_shards: int, max_rows_per_file: int = 0) -> list[list[tuple[str, int, int]]]:
    """Split rows across parquet files into n_shards balanced worker assignments."""
    slices: list[tuple[str, int, int]] = []
    for pf in parquet_files:
        n_rows = pq.read_metadata(pf).num_rows
        if max_rows_per_file > 0:
            n_rows = min(n_rows, max_rows_per_file)
        chunks = max(1, (n_shards + len(parquet_files) - 1) // len(parquet_files))
        step = max(1, (n_rows + chunks - 1) // chunks)
        for s in range(0, n_rows, step):
            e = min(n_rows, s + step)
            if e > s:
                slices.append((pf, s, e))
    buckets: list[list[tuple[str, int, int]]] = [[] for _ in range(min(n_shards, len(slices)))]
    for i, sl in enumerate(slices):
        buckets[i % len(buckets)].append(sl)
    return buckets


def _run_sharded_extract(
    parquet_files: list[str],
    assets_dir: Path,
    gpu_ext: StreamingFeatureExtractor,
    workers: int,
    add_treadmill_noise: bool,
    seed_base: int,
) -> tuple[np.ndarray, float, int]:
    buckets = _shard_parquets(parquet_files, workers)
    parts: list[np.ndarray] = []
    hrs, utts = 0.0, 0
    with ProcessPoolExecutor(max_workers=len(buckets), mp_context=mp.get_context("spawn")) as ex:
        futs = [
            ex.submit(_extract_parquet_mels_worker, (b, str(assets_dir), add_treadmill_noise, seed_base + i))
            for i, b in enumerate(buckets)
        ]
        for fut in as_completed(futs):
            mel_streams, h, u = fut.result()
            hrs += h
            utts += u
            if mel_streams:
                # Immediately embed on GPU & free mel memory
                embs_list = _embed_mel_streams_gpu(gpu_ext, mel_streams)
                for e in embs_list:
                    if e.shape[0] >= EMBEDDING_WINDOW_FRAMES:
                        parts.append(e.astype(np.float16))
    embs = np.concatenate(parts, axis=0) if parts else np.empty((0, 96), dtype=np.float16)
    return embs, hrs, utts


def build_real_speech_negatives(work_dir: Path, assets_dir: Path, gpu_ext: StreamingFeatureExtractor, workers: int) -> None:
    feat_dir = work_dir / "features"
    feat_dir.mkdir(parents=True, exist_ok=True)
    ls_root = work_dir / "datasets" / "librispeech_hf"
    sc_root = work_dir / "datasets" / "speech_commands_hf"

    print(f"[2/4] Extracting streaming embeddings for real human speech corpora (GPU={gpu_ext.use_cuda})...")

    # --- Train LibriSpeech (~40 h clean: dev-clean + dev-other + train.100 shards 0..3!) ---
    train_ls_clean_path = feat_dir / "train_librispeech_clean_embs.npy"
    train_ls_noisy_path = feat_dir / "train_librispeech_noisy_embs.npy"
    train_clean_parquets = sorted(
        glob.glob(str(ls_root / "clean" / "validation" / "*.parquet"))
        + glob.glob(str(ls_root / "other" / "validation" / "*.parquet"))
        + glob.glob(str(ls_root / "clean" / "train.100" / "000[0-3].parquet"))
    )
    if not train_ls_clean_path.exists():
        t0 = time.time()
        embs, hrs, utts = _run_sharded_extract(train_clean_parquets, assets_dir, gpu_ext, workers, False, 1000)
        np.save(train_ls_clean_path, embs)
        print(f"  Train LibriSpeech clean: {embs.shape} ({hrs:.2f} h, {utts} utts) in {time.time()-t0:.1f}s")
    else:
        print(f"  Cached: {train_ls_clean_path}")

    if not train_ls_noisy_path.exists():
        t0 = time.time()
        noisy_parquets = sorted(
            glob.glob(str(ls_root / "clean" / "validation" / "*.parquet"))
            + glob.glob(str(ls_root / "other" / "validation" / "*.parquet"))
            + glob.glob(str(ls_root / "clean" / "train.100" / "0004.parquet"))
        )
        embs, hrs, utts = _run_sharded_extract(noisy_parquets, assets_dir, gpu_ext, workers, True, 2000)
        np.save(train_ls_noisy_path, embs)
        print(f"  Train LibriSpeech + treadmill noise: {embs.shape} ({hrs:.2f} h, {utts} utts) in {time.time()-t0:.1f}s")
    else:
        print(f"  Cached: {train_ls_noisy_path}")

    # --- Train SpeechCommands (validation split: real crowdsourced phone/tablet mics!) ---
    train_sc_path = feat_dir / "train_speech_commands_embs.npy"
    sc_val_parquets = sorted(glob.glob(str(sc_root / "data" / "validation" / "*.parquet")))
    if sc_val_parquets and not train_sc_path.exists():
        t0 = time.time()
        embs, hrs, utts = _run_sharded_extract(sc_val_parquets, assets_dir, gpu_ext, workers, False, 2500)
        np.save(train_sc_path, embs)
        print(f"  Train SpeechCommands v0.02: {embs.shape} ({hrs:.2f} h, {utts} utts) in {time.time()-t0:.1f}s")
    else:
        print(f"  Cached: {train_sc_path}")

    # --- STRICTLY HELD-OUT Multi-Hour Eval: LibriSpeech test-clean + test-other (~10.5 h!) ---
    eval_ls_clean_path = feat_dir / "eval_librispeech_test_clean_embs.npy"
    eval_ls_noisy_path = feat_dir / "eval_librispeech_test_noisy_embs.npy"
    eval_parquets = sorted(
        glob.glob(str(ls_root / "clean" / "test" / "*.parquet"))
        + glob.glob(str(ls_root / "other" / "test" / "*.parquet"))
    )
    if not eval_ls_clean_path.exists():
        t0 = time.time()
        embs, hrs, utts = _run_sharded_extract(eval_parquets, assets_dir, gpu_ext, workers, False, 3000)
        np.save(eval_ls_clean_path, embs)
        (feat_dir / "eval_librispeech_meta.json").write_text(
            json.dumps({"hours_clean": hrs, "utterances": utts, "frames": int(embs.shape[0])}, indent=2)
        )
        print(f"  HELD-OUT Eval LibriSpeech test (clean): {embs.shape} ({hrs:.2f} h, {utts} utts) in {time.time()-t0:.1f}s")
    else:
        print(f"  Cached: {eval_ls_clean_path}")

    if not eval_ls_noisy_path.exists():
        t0 = time.time()
        embs, hrs, utts = _run_sharded_extract(eval_parquets, assets_dir, gpu_ext, workers, True, 3500)
        np.save(eval_ls_noisy_path, embs)
        print(f"  HELD-OUT Eval LibriSpeech test (+treadmill noise): {embs.shape} ({hrs:.2f} h) in {time.time()-t0:.1f}s")
    else:
        print(f"  Cached: {eval_ls_noisy_path}")


# ---------------------------------------------------------------------------
# Stage 3: Augment & Extract Training Positive + Adversarial + Noise Windows (CPU mel -> GPU emb)
# ---------------------------------------------------------------------------

def _augment_positives_mels_worker(args: tuple[str, str, int, int]) -> list[tuple[np.ndarray, int, int]]:
    """Augment positive clips on CPU and return (mel_stream_fp16, end_frame, mid_frame)."""
    work_dir, assets_dir, n_clips, seed = args
    raw_dir = Path(work_dir) / "raw"
    _, pos_clips = load_clips_npz(raw_dir / "train_pos_clips.npz")
    _, tail_clips = load_clips_npz(raw_dir / "train_continuation_tails.npz")
    _, adv_clips = load_clips_npz(raw_dir / "train_adv_clips.npz")

    ext = StreamingFeatureExtractor(assets_dir=assets_dir, intra_threads=1, use_cuda=False)
    rng = np.random.default_rng(seed)
    results: list[tuple[np.ndarray, int, int]] = []

    for _ in range(n_clips):
        base = pos_clips[int(rng.integers(0, len(pos_clips)))]
        if rng.random() < 0.5:
            base = apply_speed_jitter(base, float(rng.uniform(0.92, 1.08)))

        lead_len = int(rng.uniform(0.45, 1.10) * SAMPLE_RATE)
        lead = np.zeros(lead_len, dtype=np.float32)
        if rng.random() < 0.25:
            pre = adv_clips[int(rng.integers(0, len(adv_clips)))]
            pre_len = min(pre.size, max(0, lead_len - int(0.12 * SAMPLE_RATE)))
            if pre_len > 1600:
                gap = int(rng.uniform(0.08, 0.25) * SAMPLE_RATE)
                start_pre = max(0, lead_len - gap - pre_len)
                lead[start_pre : start_pre + pre_len] = pre[-pre_len:] * float(rng.uniform(0.5, 1.1))

        trail_len = int(rng.uniform(0.55, 0.90) * SAMPLE_RATE)
        trail = np.zeros(trail_len, dtype=np.float32)
        if rng.random() < 0.50:
            tail = tail_clips[int(rng.integers(0, len(tail_clips)))]
            pause = int(rng.uniform(0.0, 0.18) * SAMPLE_RATE)
            avail = trail_len - pause
            if avail > 1600:
                take = min(avail, tail.size)
                trail[pause : pause + take] = tail[:take] * float(rng.uniform(0.75, 1.15))

        speech_start = lead_len
        speech_end = lead_len + base.size
        clean = np.concatenate([lead, base, trail]).astype(np.float32)

        if rng.random() < 0.65:
            clean = apply_rir(clean, generate_shoebox_rir(rng))
        if rng.random() < 0.75:
            clean = apply_mic_eq(clean, rng)

        if rng.random() < 0.85:
            noise = generate_treadmill_noise(clean.size, rng)
            snr_db = float(rng.uniform(-5.0, 25.0))
            mixed = mix_at_snr(clean, noise, snr_db, speech_slice=slice(speech_start, speech_end))
        else:
            mixed = clean

        if rng.random() < 0.15:
            bab = adv_clips[int(rng.integers(0, len(adv_clips)))]
            bab_full = np.tile(bab, int(np.ceil(mixed.size / max(1, bab.size))))[: mixed.size]
            mixed = mix_at_snr(mixed, bab_full, float(rng.uniform(6.0, 18.0)), speech_slice=slice(speech_start, speech_end))

        mixed = scale_to_dbfs(mixed, float(rng.uniform(-26.0, -5.0)))
        m = _mel_from_pcm_cpu(ext, float_to_int16(mixed), pad_end=True)
        if m.shape[0] == 0:
            continue
        end_frame = int(round(speech_end / HOP_SAMPLES))
        mid_frame = int(round((speech_start + 0.35 * base.size) / HOP_SAMPLES))
        results.append((m.astype(np.float16), end_frame, mid_frame))
    return results


def _augment_adversarial_mels_worker(args: tuple[str, str, int, int]) -> list[tuple[np.ndarray, int]]:
    """Augment adversarial near-miss clips on CPU and return (mel_stream_fp16, end_frame)."""
    work_dir, assets_dir, n_clips, seed = args
    raw_dir = Path(work_dir) / "raw"
    _, adv_clips = load_clips_npz(raw_dir / "train_adv_clips.npz")

    ext = StreamingFeatureExtractor(assets_dir=assets_dir, intra_threads=1, use_cuda=False)
    rng = np.random.default_rng(seed)
    results: list[tuple[np.ndarray, int]] = []

    for _ in range(n_clips):
        base = adv_clips[int(rng.integers(0, len(adv_clips)))]
        if rng.random() < 0.45:
            base = apply_speed_jitter(base, float(rng.uniform(0.92, 1.08)))

        lead = np.zeros(int(rng.uniform(0.35, 0.90) * SAMPLE_RATE), dtype=np.float32)
        trail = np.zeros(int(rng.uniform(0.45, 0.85) * SAMPLE_RATE), dtype=np.float32)
        s0 = lead.size
        s1 = s0 + base.size
        clean = np.concatenate([lead, base, trail]).astype(np.float32)

        if rng.random() < 0.60:
            clean = apply_rir(clean, generate_shoebox_rir(rng))
        if rng.random() < 0.70:
            clean = apply_mic_eq(clean, rng)
        if rng.random() < 0.80:
            noise = generate_treadmill_noise(clean.size, rng)
            mixed = mix_at_snr(clean, noise, float(rng.uniform(-3.0, 25.0)), speech_slice=slice(s0, s1))
        else:
            mixed = clean
        mixed = scale_to_dbfs(mixed, float(rng.uniform(-26.0, -5.0)))
        m = _mel_from_pcm_cpu(ext, float_to_int16(mixed), pad_end=True)
        if m.shape[0] == 0:
            continue
        results.append((m.astype(np.float16), int(round(s1 / HOP_SAMPLES))))
    return results


def _generate_noise_mels_worker(args: tuple[str, int, int]) -> list[np.ndarray]:
    """Generate pure treadmill / room / fan / footfall / silence mel streams on CPU."""
    assets_dir, n_clips, seed = args
    ext = StreamingFeatureExtractor(assets_dir=assets_dir, intra_threads=1, use_cuda=False)
    rng = np.random.default_rng(seed)
    results: list[np.ndarray] = []

    for i in range(n_clips):
        dur_s = float(rng.uniform(2.5, 5.0))
        n = int(dur_s * SAMPLE_RATE)
        if i % 15 == 0:
            audio = rng.standard_normal(n).astype(np.float32) * float(rng.uniform(0.0, 0.002))
        else:
            audio = generate_treadmill_noise(n, rng)
            if rng.random() < 0.5:
                audio = apply_mic_eq(audio, rng)
            audio = scale_to_dbfs(audio, float(rng.uniform(-38.0, -6.0)))
        m = _mel_from_pcm_cpu(ext, float_to_int16(audio), pad_end=False)
        if m.shape[0] >= 8 * 8:
            results.append(m.astype(np.float16))
    return results


def build_training_windows(
    work_dir: Path,
    assets_dir: Path,
    gpu_ext: StreamingFeatureExtractor,
    workers: int,
    n_pos_clips: int = 24_000,
    n_adv_clips: int = 18_000,
    n_noise_clips: int = 1_800,
) -> None:
    feat_dir = work_dir / "features"
    feat_dir.mkdir(parents=True, exist_ok=True)
    print(f"[3/4] Building augmented training feature windows on GPU ({n_pos_clips} pos, {n_adv_clips} adv, {n_noise_clips} noise)...")

    pos_path = feat_dir / "train_pos_windows.npy"
    pre_path = feat_dir / "train_prefix_neg_windows.npy"
    if not pos_path.exists():
        t0 = time.time()
        # Process in chunks of ~240 clips per worker task so memory stays low & GPU pipelines cleanly
        n_tasks = max(workers * 4, n_pos_clips // 250)
        per_t = max(1, (n_pos_clips + n_tasks - 1) // n_tasks)
        pos_windows: list[np.ndarray] = []
        pre_windows: list[np.ndarray] = []
        with ProcessPoolExecutor(max_workers=workers, mp_context=mp.get_context("spawn")) as ex:
            futs = [
                ex.submit(_augment_positives_mels_worker, (str(work_dir), str(assets_dir), per_t, 4000 + i))
                for i in range(n_tasks)
            ]
            for fut in as_completed(futs):
                items = fut.result()
                embs_list = _embed_mel_streams_gpu(gpu_ext, [it[0] for it in items])
                for embs, (_, end_frame, mid_frame) in zip(embs_list, items):
                    wins = gpu_ext.embeddings_to_windows(embs, prepend_silence=True)
                    if wins.shape[0] == 0:
                        continue
                    for off in (0, 1, 2):
                        idx = end_frame + off
                        if 0 <= idx < wins.shape[0]:
                            pos_windows.append(wins[idx].astype(np.float16))
                    if 0 <= mid_frame < wins.shape[0] and mid_frame <= end_frame - 4:
                        pre_windows.append(wins[mid_frame].astype(np.float16))
        pos_arr = np.stack(pos_windows, axis=0)
        pre_arr = np.stack(pre_windows, axis=0)
        np.save(pos_path, pos_arr)
        np.save(pre_path, pre_arr)
        print(f"  Positives: {pos_arr.shape}, Prefix hard-negs: {pre_arr.shape} in {time.time()-t0:.1f}s")
    else:
        print(f"  Cached: {pos_path}")

    adv_path = feat_dir / "train_adv_windows.npy"
    if not adv_path.exists():
        t0 = time.time()
        n_tasks = max(workers * 4, n_adv_clips // 250)
        per_t = max(1, (n_adv_clips + n_tasks - 1) // n_tasks)
        adv_windows: list[np.ndarray] = []
        with ProcessPoolExecutor(max_workers=workers, mp_context=mp.get_context("spawn")) as ex:
            futs = [
                ex.submit(_augment_adversarial_mels_worker, (str(work_dir), str(assets_dir), per_t, 5000 + i))
                for i in range(n_tasks)
            ]
            for fut in as_completed(futs):
                items = fut.result()
                embs_list = _embed_mel_streams_gpu(gpu_ext, [it[0] for it in items])
                for embs, (_, end_frame) in zip(embs_list, items):
                    wins = gpu_ext.embeddings_to_windows(embs, prepend_silence=True)
                    if wins.shape[0] == 0:
                        continue
                    for off in (-1, 0, 1, 2):
                        idx = end_frame + off
                        if 0 <= idx < wins.shape[0]:
                            adv_windows.append(wins[idx].astype(np.float16))
        adv_arr = np.stack(adv_windows, axis=0)
        np.save(adv_path, adv_arr)
        print(f"  Adversarial hard-negs: {adv_arr.shape} in {time.time()-t0:.1f}s")
    else:
        print(f"  Cached: {adv_path}")

    noise_path = feat_dir / "train_noise_windows.npy"
    if not noise_path.exists():
        t0 = time.time()
        n_tasks = max(workers * 2, n_noise_clips // 80)
        per_t = max(1, (n_noise_clips + n_tasks - 1) // n_tasks)
        noise_windows: list[np.ndarray] = []
        with ProcessPoolExecutor(max_workers=workers, mp_context=mp.get_context("spawn")) as ex:
            futs = [
                ex.submit(_generate_noise_mels_worker, (str(assets_dir), per_t, 6000 + i))
                for i in range(n_tasks)
            ]
            for fut in as_completed(futs):
                mels_list = fut.result()
                embs_list = _embed_mel_streams_gpu(gpu_ext, mels_list)
                for embs in embs_list:
                    wins = gpu_ext.embeddings_to_windows(embs, prepend_silence=True)
                    for j in range(4, wins.shape[0], 3):
                        noise_windows.append(wins[j].astype(np.float16))
        noise_arr = np.stack(noise_windows, axis=0)
        np.save(noise_path, noise_arr)
        print(f"  Treadmill/room/silence negs: {noise_arr.shape} in {time.time()-t0:.1f}s")
    else:
        print(f"  Cached: {noise_path}")


# ---------------------------------------------------------------------------
# Stage 4: Materialize Deterministic Strictly Held-Out Eval Audio Suites
# ---------------------------------------------------------------------------

def build_heldout_eval_suites(work_dir: Path) -> None:
    """Create fixed, deterministic PCM16 eval suites (so BEFORE vs AFTER ROC is 100% apples-to-apples)."""
    raw_dir = work_dir / "raw"
    eval_dir = work_dir / "eval"
    eval_dir.mkdir(parents=True, exist_ok=True)

    meta_path = eval_dir / "manifest.json"
    if meta_path.exists():
        print(f"[4/4] Cached held-out eval suites: {eval_dir}")
        return

    print("[4/4] Materializing deterministic strictly held-out eval audio suites...")
    rng = np.random.default_rng(20261205)

    pos_tags, pos_clips = load_clips_npz(raw_dir / "eval_pos_clips.npz")
    sb_tags, sb_clips = load_clips_npz(raw_dir / "eval_pos_same_breath_clips.npz")
    adv_tags, adv_clips = load_clips_npz(raw_dir / "eval_adv_clips.npz")

    # Combine standalone + same-breath unseen-speaker positives
    all_pos = list(zip(pos_tags, pos_clips)) + list(zip(sb_tags, sb_clips))

    def pack_condition(items: list[tuple[str, np.ndarray]], snr_db: float | None, add_rir: bool) -> list[tuple[str, np.ndarray]]:
        out: list[tuple[str, np.ndarray]] = []
        for tag, wav in items:
            lead = np.zeros(int(rng.uniform(0.5, 0.9) * SAMPLE_RATE), dtype=np.float32)
            trail = np.zeros(int(rng.uniform(0.6, 0.9) * SAMPLE_RATE), dtype=np.float32)
            s0, s1 = lead.size, lead.size + wav.size
            sig = np.concatenate([lead, wav, trail]).astype(np.float32)
            if add_rir:
                sig = apply_rir(sig, generate_shoebox_rir(rng))
                sig = apply_mic_eq(sig, rng)
            if snr_db is not None:
                noise = generate_treadmill_noise(sig.size, rng)
                sig = mix_at_snr(sig, noise, snr_db, speech_slice=slice(s0, s1))
            sig = scale_to_dbfs(sig, float(rng.uniform(-22.0, -8.0)))
            out.append((tag, sig))
        return out

    suites = {
        "pos_clean": pack_condition(all_pos, snr_db=None, add_rir=False),
        "pos_snr10": pack_condition(all_pos, snr_db=10.0, add_rir=True),
        "pos_snr5": pack_condition(all_pos, snr_db=5.0, add_rir=True),
        "pos_snr0": pack_condition(all_pos, snr_db=0.0, add_rir=True),
        "adv_clean": pack_condition(list(zip(adv_tags, adv_clips)), snr_db=None, add_rir=False),
        "adv_noisy": pack_condition(list(zip(adv_tags, adv_clips)), snr_db=8.0, add_rir=True),
    }

    manifest: dict[str, Any] = {}
    for name, items in suites.items():
        p = eval_dir / f"{name}.npz"
        _save_clips_npz(p, items)
        manifest[name] = len(items)
        print(f"  Eval suite '{name}': {len(items)} clips -> {p}")
    meta_path.write_text(json.dumps(manifest, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description="Build Hey Treddy v2 permissively-licensed train & eval datasets.")
    parser.add_argument("--work-dir", type=Path, default=Path("/tmp/hey-treddy-train"))
    parser.add_argument("--assets-dir", type=Path, default=Path("kotlin/app/src/main/assets"))
    parser.add_argument("--workers", type=int, default=min(16, os.cpu_count() or 4))
    parser.add_argument("--pos-clips", type=int, default=20_000)
    parser.add_argument("--adv-clips", type=int, default=16_000)
    parser.add_argument("--noise-clips", type=int, default=1_600)
    args = parser.parse_args()

    build_raw_tts_pools(args.work_dir, args.workers)
    gpu_ext = StreamingFeatureExtractor(assets_dir=args.assets_dir, intra_threads=2, use_cuda=True)
    build_real_speech_negatives(args.work_dir, args.assets_dir, gpu_ext, args.workers)
    build_training_windows(
        args.work_dir,
        args.assets_dir,
        gpu_ext,
        args.workers,
        n_pos_clips=args.pos_clips,
        n_adv_clips=args.adv_clips,
        n_noise_clips=args.noise_clips,
    )
    build_heldout_eval_suites(args.work_dir)
    print("Dataset build complete!")


if __name__ == "__main__":
    main()
