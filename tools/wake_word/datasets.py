"""Reproducible, strictly end-to-end permissively-licensed dataset builder for Hey Treddy v3.

Every audio/TTS voice AND its upstream training base model is individually audited and
cleared under permissive terms (Apache 2.0, MIT, CC0, Public Domain, CC BY 4.0) with
zero NonCommercial (NC), zero ShareAlike (SA), zero Blizzard/lessac ancestry, and zero
undocumented base models.

v3 scale-up over v2:
  - 250+ hours (~11.5M sliding windows) of real human LibriSpeech (train-clean-100 all 14
    shards + train-clean-360 shards 0000-0007 + train-other-500 shards 0000-0007 +
    dev-clean + dev-other) + SpeechCommands v0.02 across Clean, Far-Field TV/Podcast,
    and Treadmill-Noisy acoustics.
  - 2,200+ synthetic conversational/TV/podcast hard-negative clips (finance, interview,
    workout, household confusers) + speaker-disjoint dev & strictly held-out TV-confuser eval.
  - Strictly held-out 11.21 h LibriSpeech test-clean + test-other across Clean,
    Treadmill-Noisy, AND Far-Field TV (-24 dBFS RIR + 250-4200 Hz bandpass).
"""

from __future__ import annotations

import argparse
import glob
import hashlib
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
    apply_far_field_tv,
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
    MEL_BINS,
    MEL_CHUNK_SAMPLES,
    MEL_CONTEXT_SAMPLES,
    MEL_FRAMES_PER_HOP,
    MEL_WINDOW_FRAMES,
    StreamingFeatureExtractor,
)

# ---------------------------------------------------------------------------
# Strict End-to-End Cleared Train vs Held-Out Eval Voice Registries
# ---------------------------------------------------------------------------

# Kokoro-82M (hexgrad/Kokoro-82M): Apache 2.0 (trained from scratch)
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

# Piper single-speaker end-to-end cleared voices (zero lessac/bryce ancestry)
PIPER_SINGLE_TRAIN = [
    "en_US-joe-medium",       # CC0 (OHF-Voice), base rdh (CC0)
    "en_US-sam-medium",       # Apache 2.0 (Sam-Accenture), base rdh (CC0)
    "en_US-ljspeech-medium",  # Public Domain (LJ Speech), from scratch
    "en_US-kristin-medium",   # Public Domain (LibriVox), from scratch
    "en_US-john-medium",      # Public Domain (LibriVox), base kristin (PD)
    "en_GB-alba-medium",      # CC BY 4.0 (Edinburgh 10283/3270), base hifi_tts_92 (CC BY 4.0)
    "en_GB-cori-medium",      # CC BY 4.0 (Hi-Fi TTS reader 92), base hifi_tts_92 (CC BY 4.0)
]

# Strictly held-out single-speaker Piper voice (from-scratch Public Domain, zero shared base)
PIPER_SINGLE_EVAL = [
    "en_US-norman-medium",
]

# Piper multi-speaker end-to-end cleared CC BY 4.0 voices (base hifi_tts_92 CC BY 4.0)
VCTK_TRAIN_SPK = list(range(0, 85))
VCTK_EVAL_SPK = list(range(85, 109))
ARU_TRAIN_SPK = list(range(0, 8))
ARU_EVAL_SPK = list(range(8, 12))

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

ADVERSARIAL_PHRASES = [
    # Direct 1-phoneme minimal pairs & "-ay tr-" phonetic neighbors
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
    "hey training",
    "hey trainer",
    "hey trading",
    "okay training",
    "okay treadmill",
    "okay ready",
    "day trading",
    "stay training",
    "great training",
    "today training",
    "training run",
    "five k training",
    "ten k training",
    "training program",
    "personal trainer",
    "say ready",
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
    # Standalone / partial target words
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
    # Non-wake treadmill commands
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

# Conversational / TV / Podcast / Finance / Interview / Household confuser phrases (v3)
TV_CONFUSER_PHRASES = [
    # Exact live-observed & mandated confusers
    "expenses are entirely covered by my dividends",
    "my expenses are entirely covered by my dividends",
    "flying private everywhere",
    "we are flying private everywhere",
    "are they ready",
    "eight thirty",
    "it is already eight thirty",
    "already",
    "entirely",
    "hey ready",
    "hate reading",
    "I hate reading the fine print",
    "trade",
    "treadmill",
    # Finance / podcast / interview dialogue with phonetic traps
    "they already traded before the opening bell",
    "dividend income covers all my monthly expenses",
    "she traded equities for twenty or thirty years",
    "the quarterly credit report came out today",
    "pretty much everything is entirely automated now",
    "they dreaded the federal reserve rate decision",
    "he tried to explain the trading strategy clearly",
    "eight thirty eastern time every weekday morning",
    "by the way trade volume is already pretty heavy",
    "stay tuned right after this brief commercial break",
    "today's podcast episode is brought to you by",
    "welcome back everybody are you ready to dive in",
    "hey did you read that article about interest rates",
    "hey they already said the deal is completely ready",
    "that's a really tricky question to answer directly",
    "we have a steady stream of recurring revenue",
    "they made a great trade in the tech sector",
    "private aviation expenses are entirely deductible",
    "her credit score improved dramatically this year",
    "thirty percent of investors are already positioned",
    "he paid a heavy price for day trading options",
    "let's take a quick break and get ready for part two",
    "the commentary on the broadcast was pretty heated",
    "they tread carefully whenever inflation rises",
    # Household / news / sports / workout banter
    "is everybody ready to head out the door",
    "dinner will be ready in about twenty minutes",
    "hey grab the bread before we leave the store",
    "did you already finish reading that chapter",
    "the weather forecast calls for heavy rain today",
    "we should probably head straight to the airport",
    "the runners are getting ready at the starting line",
    "keep a steady rhythm and breathe through the hills",
    "I'm already sweating just walking on the treadmill",
    "they played a great game in the third quarter",
    "thirty seconds left on the shot clock right now",
    "what a terrific play right down the sideline",
    "she shredded her personal record by twenty seconds",
    "the trail ahead gets pretty steep and rocky",
    "hey freddy did you see the highlights last night",
    "hey teddy pass me the remote control please",
    "hey eddie are we still meeting at eight thirty",
    "okay ready or not here comes the final round",
    "I'm entirely convinced this strategy works long term",
    "people hate reading long terms and conditions",
    "they are flying private all across the country",
    "all living expenses are completely covered",
]


def registry_cache_key() -> str:
    """Hash of base cleared v2 TTS voice & phrase registry."""
    payload = json.dumps(
        {
            "version": 3,
            "kokoro_train": KOKORO_TRAIN_VOICES,
            "kokoro_eval": KOKORO_EVAL_VOICES,
            "kokoro_blends": True,
            "piper_single_train": PIPER_SINGLE_TRAIN,
            "piper_single_eval": PIPER_SINGLE_EVAL,
            "vctk_train": VCTK_TRAIN_SPK,
            "vctk_eval": VCTK_EVAL_SPK,
            "aru_train": ARU_TRAIN_SPK,
            "aru_eval": ARU_EVAL_SPK,
            "pos_phrases": POSITIVE_PHRASES,
            "adv_phrases": ADVERSARIAL_PHRASES,
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def tv_cache_key() -> str:
    """Separate hash for v3 TV-confuser pools so adding TV phrases preserves warm base caches."""
    payload = json.dumps(
        {
            "version": 1,
            "kokoro_train": KOKORO_TRAIN_VOICES,
            "kokoro_eval": KOKORO_EVAL_VOICES,
            "piper_single_train": PIPER_SINGLE_TRAIN,
            "piper_single_eval": PIPER_SINGLE_EVAL,
            "vctk_train": VCTK_TRAIN_SPK,
            "vctk_eval": VCTK_EVAL_SPK,
            "aru_train": ARU_TRAIN_SPK,
            "aru_eval": ARU_EVAL_SPK,
            "tv_phrases": TV_CONFUSER_PHRASES,
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _ensure_cache_manifest(work_dir: Path) -> None:
    """Auto-invalidate stale TTS caches when registries change without wiping unaffected caches."""
    key = registry_cache_key()
    manifest_path = work_dir / "cache_manifest.json"
    old_key = None
    if manifest_path.exists():
        try:
            old_key = json.loads(manifest_path.read_text()).get("registry_key")
        except Exception:
            old_key = None
    if old_key != key:
        print(f"Base registry cache key changed ({old_key} -> {key}) -> clearing base TTS caches")
        for sub in ("raw", "eval"):
            d = work_dir / sub
            if d.exists():
                for p in d.glob("*"):
                    if p.is_file():
                        p.unlink()
            d.mkdir(parents=True, exist_ok=True)
        feat_dir = work_dir / "features"
        feat_dir.mkdir(parents=True, exist_ok=True)
        for fname in (
            "train_pos_windows.npy",
            "dev_pos_windows.npy",
            "train_pos_v3_windows.npy",
            "dev_pos_v3_windows.npy",
            "train_prefix_neg_windows.npy",
            "train_adv_windows.npy",
            "dev_adv_windows.npy",
        ):
            p = feat_dir / fname
            if p.exists():
                p.unlink()
        manifest_path.write_text(json.dumps({"registry_key": key}, indent=2))

    # Separate v3 TV-confuser cache manifest
    tkey = tv_cache_key()
    tv_manifest = work_dir / "tv_cache_manifest.json"
    old_tkey = None
    if tv_manifest.exists():
        try:
            old_tkey = json.loads(tv_manifest.read_text()).get("tv_key")
        except Exception:
            old_tkey = None
    if old_tkey != tkey:
        print(f"TV-confuser cache key changed ({old_tkey} -> {tkey}) -> clearing TV-confuser caches")
        for p in [
            work_dir / "raw" / "train_tv_clips.npz",
            work_dir / "raw" / "dev_tv_clips.npz",
            work_dir / "raw" / "eval_tv_clips.npz",
            work_dir / "features" / "train_tv_windows.npy",
            work_dir / "features" / "dev_tv_windows.npy",
            work_dir / "eval" / "tv_clean.npz",
            work_dir / "eval" / "tv_farfield.npz",
            work_dir / "eval" / "eval_windows_cache_v3.npz",
        ]:
            if p.exists():
                p.unlink()
        tv_manifest.write_text(json.dumps({"tv_key": tkey}, indent=2))


# ---------------------------------------------------------------------------
# Worker helpers
# ---------------------------------------------------------------------------

def _force_single_thread_ort() -> None:
    import onnxruntime as ort

    if getattr(ort, "_wake_single_thread_patched", False):
        return
    _orig_init = ort.InferenceSession.__init__

    def _patched_init(self, path_or_bytes, sess_options=None, providers=None, **kwargs):
        if sess_options is None:
            sess_options = ort.SessionOptions()
        sess_options.intra_op_num_threads = 1
        sess_options.inter_op_num_threads = 1
        providers = ["CPUExecutionProvider"]
        return _orig_init(self, path_or_bytes, sess_options=sess_options, providers=providers, **kwargs)

    ort.InferenceSession.__init__ = _patched_init
    ort._wake_single_thread_patched = True


def _synth_kokoro_batch(args: tuple[str, list[tuple[str, str]], list[str], list[float], int]) -> list[tuple[str, np.ndarray]]:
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
                    if wav.size >= 3200:
                        results.append((f"kokoro:{voice}:{phrase}", wav.astype(np.float32)))
                except Exception:
                    continue
    return results


def _synth_kokoro_blend_batch(
    args: tuple[str, list[tuple[str, str, float, str]], list[str], list[float], int]
) -> list[tuple[str, np.ndarray]]:
    work_dir, blends, phrases, speeds, seed = args
    _force_single_thread_ort()
    from kokoro_onnx import Kokoro

    kokoro_dir = Path(work_dir) / "voices" / "kokoro"
    k = Kokoro(str(kokoro_dir / "kokoro-v1.0.onnx"), str(kokoro_dir / "voices-v1.0.bin"))
    rng = np.random.default_rng(seed)
    results: list[tuple[str, np.ndarray]] = []
    for va, vb, alpha, lang in blends:
        style = (alpha * k.get_voice_style(va) + (1.0 - alpha) * k.get_voice_style(vb)).astype(np.float32)
        tag_spk = f"kokoro_blend:{va}+{vb}+{int(round(alpha*100))}"
        for phrase in phrases:
            for spd in speeds:
                try:
                    jitter = float(rng.uniform(-0.03, 0.03))
                    samples, sr = k.create(phrase, voice=style, speed=max(0.75, spd + jitter), lang=lang)
                    wav = resample_to_16k(samples, sr)
                    wav = trim_silence(wav, thresh_db=-38.0, pad_samples=640)
                    if wav.size >= 3200:
                        results.append((f"{tag_spk}:{phrase}", wav.astype(np.float32)))
                except Exception:
                    continue
    return results


def _synth_piper_multi_batch(
    args: tuple[str, str, list[int], list[str], list[float], int]
) -> list[tuple[str, np.ndarray]]:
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
    offsets = np.zeros(len(clips) + 1, dtype=np.int64)
    chunks = []
    tags = []
    for i, (tag, wav) in enumerate(clips):
        i16 = float_to_int16(wav)
        chunks.append(i16)
        offsets[i + 1] = offsets[i] + i16.size
        tags.append(str(tag))
    flat = np.concatenate(chunks) if chunks else np.empty(0, dtype=np.int16)
    np.savez(path, pcm=flat, offsets=offsets, tags=np.array(tags, dtype=str))


def load_clips_npz(path: Path) -> tuple[list[str], list[np.ndarray]]:
    d = np.load(path, allow_pickle=False)
    pcm = d["pcm"]
    offsets = d["offsets"]
    tags = [str(t) for t in d["tags"].tolist()]
    clips = [pcm[offsets[i] : offsets[i + 1]].astype(np.float32) / 32767.0 for i in range(len(tags))]
    return tags, clips


def _speaker_key_from_tag(tag: str) -> str:
    parts = tag.split(":")
    if len(parts) >= 3 and parts[0] == "piper" and parts[2].startswith("s"):
        return f"{parts[0]}:{parts[1]}:{parts[2]}"
    return ":".join(parts[:2])


def _split_train_dev_by_speaker(
    clips: list[tuple[str, np.ndarray]], dev_frac: float = 0.10, seed: int = 123
) -> tuple[list[tuple[str, np.ndarray]], list[tuple[str, np.ndarray]]]:
    speakers = sorted({_speaker_key_from_tag(tag) for tag, _ in clips})
    rng = np.random.default_rng(seed)
    perm = rng.permutation(len(speakers))
    n_dev = max(2, int(round(len(speakers) * dev_frac)))
    dev_spks = {speakers[i] for i in perm[:n_dev]}
    tr = [(t, w) for t, w in clips if _speaker_key_from_tag(t) not in dev_spks]
    dv = [(t, w) for t, w in clips if _speaker_key_from_tag(t) in dev_spks]
    return tr, dv


def _save_streams_npz(path: Path, streams: list[np.ndarray]) -> None:
    valid = [s.astype(np.float16) for s in streams if s.shape[0] >= EMBEDDING_WINDOW_FRAMES]
    offsets = np.zeros(len(valid) + 1, dtype=np.int64)
    for i, s in enumerate(valid):
        offsets[i + 1] = offsets[i] + s.shape[0]
    flat = np.concatenate(valid, axis=0) if valid else np.empty((0, 96), dtype=np.float16)
    np.savez(path, embs=flat, offsets=offsets)


def load_streams_npz(path: Path) -> list[np.ndarray]:
    d = np.load(path, allow_pickle=False)
    flat = d["embs"]
    offsets = d["offsets"]
    return [flat[offsets[i] : offsets[i + 1]] for i in range(offsets.size - 1)]


def _run_synth_tasks(tasks: list[tuple[str, tuple]], workers: int) -> list[tuple[str, np.ndarray]]:
    fn_map = {
        "kokoro": _synth_kokoro_batch,
        "kokoro_blend": _synth_kokoro_blend_batch,
        "piper_multi": _synth_piper_multi_batch,
        "piper_single": _synth_piper_single_batch,
    }
    all_clips: list[tuple[str, np.ndarray]] = []
    with ProcessPoolExecutor(max_workers=workers, mp_context=mp.get_context("spawn")) as ex:
        futs = [ex.submit(fn_map[kind], arg) for kind, arg in tasks]
        for fut in as_completed(futs):
            all_clips.extend(fut.result())
    return all_clips


# ---------------------------------------------------------------------------
# Stage 1: Raw TTS Pools (Base Cleared + v3 TV/Podcast Conversational Confusers)
# ---------------------------------------------------------------------------

def build_raw_tts_pools(work_dir: Path, workers: int) -> None:
    raw_dir = work_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    print("[1/4] Synthesizing end-to-end cleared raw TTS pools (base + v3 TV/podcast confusers)...")

    # --- Base Train + Dev Positives ---
    pos_train_path = raw_dir / "train_pos_clips.npz"
    pos_dev_path = raw_dir / "dev_pos_clips.npz"
    if not (pos_train_path.exists() and pos_dev_path.exists()):
        tasks = []
        for idx, v in enumerate(KOKORO_TRAIN_VOICES):
            tasks.append(("kokoro", (str(work_dir), [v], POSITIVE_PHRASES, [0.88, 1.00, 1.14], 100 + idx)))
        us_tr = [v for v, l in KOKORO_TRAIN_VOICES if l == "en-us"]
        gb_tr = [v for v, l in KOKORO_TRAIN_VOICES if l == "en-gb"]
        rng_b = np.random.default_rng(777)
        blends: list[tuple[str, str, float, str]] = []
        for _ in range(78):
            a, b = rng_b.choice(len(us_tr), size=2, replace=False)
            blends.append((us_tr[int(a)], us_tr[int(b)], float(rng_b.uniform(0.25, 0.75)), "en-us"))
        for _ in range(18):
            a, b = rng_b.choice(len(gb_tr), size=2, replace=False)
            blends.append((gb_tr[int(a)], gb_tr[int(b)], float(rng_b.uniform(0.25, 0.75)), "en-gb"))
        for idx in range(0, len(blends), 6):
            tasks.append(("kokoro_blend", (str(work_dir), blends[idx : idx + 6], POSITIVE_PHRASES[:3], [0.95, 1.05], 150 + idx)))
        for idx in range(0, len(VCTK_TRAIN_SPK), 17):
            tasks.append(("piper_multi", (str(work_dir), "en_GB-vctk-medium", VCTK_TRAIN_SPK[idx : idx + 17], POSITIVE_PHRASES[:4], [0.90, 1.10], 200 + idx)))
        tasks.append(("piper_multi", (str(work_dir), "en_GB-aru-medium", ARU_TRAIN_SPK, POSITIVE_PHRASES[:4], [0.90, 1.10], 280)))
        for idx, m in enumerate(PIPER_SINGLE_TRAIN):
            tasks.append(("piper_single", (str(work_dir), [m], POSITIVE_PHRASES, [0.84, 0.92, 1.00, 1.08, 1.18], 300 + idx)))

        clips = _run_synth_tasks(tasks, workers)
        base_clips = [(t, w) for t, w in clips if not t.startswith("kokoro_blend:")]
        blend_clips = [(t, w) for t, w in clips if t.startswith("kokoro_blend:")]
        tr_base, dv_clips = _split_train_dev_by_speaker(base_clips, dev_frac=0.10, seed=101)
        dev_spks = {_speaker_key_from_tag(t) for t, _ in dv_clips}
        clean_blends = [
            (t, w) for t, w in blend_clips
            if not any(f"kokoro:{p}" in dev_spks for p in t.split(":")[1].split("+")[:2])
        ]
        tr_clips = tr_base + clean_blends
        _save_clips_npz(pos_train_path, tr_clips)
        _save_clips_npz(pos_dev_path, dv_clips)
        print(f"  Saved raw positives: train={len(tr_clips)}, speaker-disjoint dev={len(dv_clips)} ({time.time()-t0:.1f}s)")
    else:
        print(f"  Cached: {pos_train_path} & {pos_dev_path}")

    # --- Train Continuation Tails ---
    tails_path = raw_dir / "train_continuation_tails.npz"
    if not tails_path.exists():
        tasks = [
            ("kokoro", (str(work_dir), KOKORO_TRAIN_VOICES[0:4], CONTINUATION_TAILS[:8], [1.0], 500)),
            ("kokoro", (str(work_dir), KOKORO_TRAIN_VOICES[4:8], CONTINUATION_TAILS[8:], [1.0], 501)),
            ("piper_multi", (str(work_dir), "en_GB-vctk-medium", VCTK_TRAIN_SPK[:20], CONTINUATION_TAILS[:8], [1.0], 502)),
            ("piper_single", (str(work_dir), PIPER_SINGLE_TRAIN, CONTINUATION_TAILS, [1.0], 503)),
        ]
        clips = _run_synth_tasks(tasks, workers)
        _save_clips_npz(tails_path, clips)
        print(f"  Saved {len(clips)} raw continuation tails ({time.time()-t0:.1f}s)")
    else:
        print(f"  Cached: {tails_path}")

    # --- Base Train + Dev Adversarial Hard Negatives ---
    adv_train_path = raw_dir / "train_adv_clips.npz"
    adv_dev_path = raw_dir / "dev_adv_clips.npz"
    if not (adv_train_path.exists() and adv_dev_path.exists()):
        tasks = []
        for idx, v in enumerate(KOKORO_TRAIN_VOICES):
            ph = [ADVERSARIAL_PHRASES[(idx * 5 + j) % len(ADVERSARIAL_PHRASES)] for j in range(18)]
            tasks.append(("kokoro", (str(work_dir), [v], ph, [1.0], 600 + idx)))
        for b in range(5):
            spks = VCTK_TRAIN_SPK[b * 17 : (b + 1) * 17]
            ph = [ADVERSARIAL_PHRASES[(b * 14 + j) % len(ADVERSARIAL_PHRASES)] for j in range(18)]
            tasks.append(("piper_multi", (str(work_dir), "en_GB-vctk-medium", spks, ph, [1.0], 700 + b)))
        tasks.append(("piper_multi", (str(work_dir), "en_GB-aru-medium", ARU_TRAIN_SPK, ADVERSARIAL_PHRASES[:24], [1.0], 740)))
        for idx, m in enumerate(PIPER_SINGLE_TRAIN):
            tasks.append(("piper_single", (str(work_dir), [m], ADVERSARIAL_PHRASES, [1.0], 760 + idx)))

        clips = _run_synth_tasks(tasks, workers)
        tr_clips, dv_clips = _split_train_dev_by_speaker(clips, dev_frac=0.10, seed=101)
        _save_clips_npz(adv_train_path, tr_clips)
        _save_clips_npz(adv_dev_path, dv_clips)
        print(f"  Saved raw adversarial negs: train={len(tr_clips)}, speaker-disjoint dev={len(dv_clips)} ({time.time()-t0:.1f}s)")
    else:
        print(f"  Cached: {adv_train_path} & {adv_dev_path}")

    # --- NEW v3: 2,200+ Synthetic Conversational / TV / Podcast Hard Negatives (Train + Disjoint Dev) ---
    tv_train_path = raw_dir / "train_tv_clips.npz"
    tv_dev_path = raw_dir / "dev_tv_clips.npz"
    if not (tv_train_path.exists() and tv_dev_path.exists()):
        t_tv = time.time()
        tasks = []
        # Kokoro train voices: 22 voices x 12 rotating TV/podcast phrases = 264 clips
        for idx, v in enumerate(KOKORO_TRAIN_VOICES):
            ph = [TV_CONFUSER_PHRASES[(idx * 5 + j) % len(TV_CONFUSER_PHRASES)] for j in range(12)]
            tasks.append(("kokoro", (str(work_dir), [v], ph, [1.0], 1100 + idx)))
        # Piper VCTK train speakers: 85 speakers x 18 rotating TV phrases = 1,530 clips
        for b in range(5):
            spks = VCTK_TRAIN_SPK[b * 17 : (b + 1) * 17]
            ph = [TV_CONFUSER_PHRASES[(b * 11 + j) % len(TV_CONFUSER_PHRASES)] for j in range(18)]
            tasks.append(("piper_multi", (str(work_dir), "en_GB-vctk-medium", spks, ph, [1.0], 1200 + b)))
        # Piper ARU train speakers: 8 speakers x 24 TV phrases = 192 clips
        tasks.append(("piper_multi", (str(work_dir), "en_GB-aru-medium", ARU_TRAIN_SPK, TV_CONFUSER_PHRASES[:24], [1.0], 1250)))
        # Piper single-speaker cleared train voices: 7 voices x ALL 60 TV phrases = 420 clips
        for idx, m in enumerate(PIPER_SINGLE_TRAIN):
            tasks.append(("piper_single", (str(work_dir), [m], TV_CONFUSER_PHRASES, [1.0], 1260 + idx)))

        clips = _run_synth_tasks(tasks, workers)
        tr_clips, dv_clips = _split_train_dev_by_speaker(clips, dev_frac=0.10, seed=101)
        _save_clips_npz(tv_train_path, tr_clips)
        _save_clips_npz(tv_dev_path, dv_clips)
        print(f"  Saved v3 TV/podcast confuser clips: train={len(tr_clips)}, speaker-disjoint dev={len(dv_clips)} ({time.time()-t_tv:.1f}s)")
    else:
        print(f"  Cached: {tv_train_path} & {tv_dev_path}")

    # --- STRICTLY HELD-OUT Eval Positives (35 UNSEEN speakers ONLY) ---
    pos_eval_path = raw_dir / "eval_pos_clips.npz"
    if not pos_eval_path.exists():
        tasks = [
            ("kokoro", (str(work_dir), KOKORO_EVAL_VOICES[0:2], POSITIVE_PHRASES[:4], [0.90, 1.00, 1.12], 800)),
            ("kokoro", (str(work_dir), KOKORO_EVAL_VOICES[2:4], POSITIVE_PHRASES[:4], [0.90, 1.00, 1.12], 801)),
            ("kokoro", (str(work_dir), KOKORO_EVAL_VOICES[4:6], POSITIVE_PHRASES[:4], [0.90, 1.00, 1.12], 802)),
            ("piper_multi", (str(work_dir), "en_GB-vctk-medium", VCTK_EVAL_SPK, POSITIVE_PHRASES[:3], [0.92, 1.08], 803)),
            ("piper_multi", (str(work_dir), "en_GB-aru-medium", ARU_EVAL_SPK, POSITIVE_PHRASES[:3], [0.92, 1.08], 804)),
            ("piper_single", (str(work_dir), PIPER_SINGLE_EVAL, POSITIVE_PHRASES[:4], [0.88, 1.00, 1.12], 805)),
        ]
        clips = _run_synth_tasks(tasks, workers)
        _save_clips_npz(pos_eval_path, clips)
        print(f"  Saved {len(clips)} STRICTLY HELD-OUT eval positive clips ({time.time()-t0:.1f}s)")
    else:
        print(f"  Cached: {pos_eval_path}")

    # --- STRICTLY HELD-OUT Eval Same-Breath Positives ---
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
            ("piper_multi", (str(work_dir), "en_GB-vctk-medium", VCTK_EVAL_SPK[:12], sb_phrases[:4], [1.0], 852)),
            ("piper_multi", (str(work_dir), "en_GB-aru-medium", ARU_EVAL_SPK, sb_phrases[:4], [1.0], 853)),
            ("piper_single", (str(work_dir), PIPER_SINGLE_EVAL, sb_phrases, [1.0], 854)),
        ]
        clips = _run_synth_tasks(tasks, workers)
        _save_clips_npz(pos_sb_eval_path, clips)
        print(f"  Saved {len(clips)} STRICTLY HELD-OUT same-breath eval positive clips ({time.time()-t0:.1f}s)")
    else:
        print(f"  Cached: {pos_sb_eval_path}")

    # --- STRICTLY HELD-OUT Eval Adversarial Near-Misses ---
    adv_eval_path = raw_dir / "eval_adv_clips.npz"
    if not adv_eval_path.exists():
        eval_adv_phrases = ADVERSARIAL_PHRASES[:55]
        tasks = []
        for idx, v in enumerate(KOKORO_EVAL_VOICES):
            tasks.append(("kokoro", (str(work_dir), [v], eval_adv_phrases[:22], [1.0], 900 + idx)))
        tasks.append(("piper_multi", (str(work_dir), "en_GB-vctk-medium", VCTK_EVAL_SPK[:16], eval_adv_phrases[:26], [1.0], 910)))
        tasks.append(("piper_multi", (str(work_dir), "en_GB-aru-medium", ARU_EVAL_SPK, eval_adv_phrases[:26], [1.0], 911)))
        tasks.append(("piper_single", (str(work_dir), PIPER_SINGLE_EVAL, eval_adv_phrases, [1.0], 912)))
        clips = _run_synth_tasks(tasks, workers)
        _save_clips_npz(adv_eval_path, clips)
        print(f"  Saved {len(clips)} STRICTLY HELD-OUT eval adversarial clips ({time.time()-t0:.1f}s)")
    else:
        print(f"  Cached: {adv_eval_path}")

    # --- NEW v3: STRICTLY HELD-OUT Eval TV-Confuser Clips (35 UNSEEN speakers ONLY!) ---
    tv_eval_path = raw_dir / "eval_tv_clips.npz"
    if not tv_eval_path.exists():
        t_tv = time.time()
        # Includes ALL required phrases from #401 plus broader TV/podcast confusers across unseen eval voices
        eval_tv_phrases = TV_CONFUSER_PHRASES[:32]
        tasks = []
        for idx, v in enumerate(KOKORO_EVAL_VOICES):
            tasks.append(("kokoro", (str(work_dir), [v], eval_tv_phrases[:18], [1.0], 1300 + idx)))
        tasks.append(("piper_multi", (str(work_dir), "en_GB-vctk-medium", VCTK_EVAL_SPK[:12], eval_tv_phrases[:18], [1.0], 1310)))
        tasks.append(("piper_multi", (str(work_dir), "en_GB-aru-medium", ARU_EVAL_SPK, eval_tv_phrases[:18], [1.0], 1311)))
        tasks.append(("piper_single", (str(work_dir), PIPER_SINGLE_EVAL, eval_tv_phrases, [1.0], 1312)))
        clips = _run_synth_tasks(tasks, workers)
        _save_clips_npz(tv_eval_path, clips)
        print(f"  Saved {len(clips)} STRICTLY HELD-OUT eval TV-confuser clips ({time.time()-t_tv:.1f}s)")
    else:
        print(f"  Cached: {tv_eval_path}")


# ---------------------------------------------------------------------------
# Stage 2: 250+ Hours Real Human Speech Streams (Clean + Treadmill + Far-Field TV)
# ---------------------------------------------------------------------------

def _mel_from_pcm_cpu(ext: StreamingFeatureExtractor, pcm_int16: np.ndarray, pad_end: bool = False) -> np.ndarray:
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


def _extract_parquet_mels_worker(
    args: tuple[list[tuple[str, int, int]], str, str, int]
) -> tuple[list[np.ndarray], float, int]:
    """Decode & augment parquet rows into compact float16 mel streams on CPU.

    acoustic_mode:
      - 'clean':      clean speech scaled to -24..-10 dBFS
      - 'treadmill':  speech + optional RIR/mic EQ + treadmill motor/footfall/fan noise (+2..+18 dB SNR)
      - 'tv_train':   far-field TV/podcast (250-4200 Hz bandpass + RT60 0.35-0.75s RIR + -20..-36 dBFS + optional light hum)
      - 'tv_eval':    deterministic held-out far-field TV (-24 dBFS, 250-4200 Hz bandpass + RT60 0.35-0.75s RIR, no treadmill hum)
    """
    shards, assets_dir, acoustic_mode, seed = args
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
        if acoustic_mode == "treadmill":
            if rng.random() < 0.55:
                pcm_f = apply_rir(pcm_f, generate_shoebox_rir(rng))
            if rng.random() < 0.65:
                pcm_f = apply_mic_eq(pcm_f, rng)
            noise = generate_treadmill_noise(pcm_f.size, rng)
            snr = float(rng.uniform(0.0, 18.0))
            pcm_f = mix_at_snr(pcm_f, noise, snr)
            pcm_f = scale_to_dbfs(pcm_f, float(rng.uniform(-26.0, -7.0)))
        elif acoustic_mode == "tv_train":
            pcm_f = apply_far_field_tv(pcm_f, rng, target_dbfs=None, add_light_hum=None)
        elif acoustic_mode == "tv_eval":
            pcm_f = apply_far_field_tv(pcm_f, rng, target_dbfs=-24.0, add_light_hum=False)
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


def _shard_parquets(parquet_files: list[str], n_shards: int) -> list[list[tuple[str, int, int]]]:
    slices: list[tuple[str, int, int]] = []
    for pf in parquet_files:
        n_rows = pq.read_metadata(pf).num_rows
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


def _run_sharded_extract_streams(
    parquet_files: list[str],
    assets_dir: Path,
    gpu_ext: StreamingFeatureExtractor,
    workers: int,
    acoustic_mode: str,
    seed_base: int,
) -> tuple[list[np.ndarray], float, int]:
    buckets = _shard_parquets(parquet_files, workers)
    streams_out: list[np.ndarray] = []
    hrs, utts = 0.0, 0
    with ProcessPoolExecutor(max_workers=len(buckets), mp_context=mp.get_context("spawn")) as ex:
        futs = [
            ex.submit(_extract_parquet_mels_worker, (b, str(assets_dir), acoustic_mode, seed_base + i))
            for i, b in enumerate(buckets)
        ]
        for fut in as_completed(futs):
            mel_streams, h, u = fut.result()
            hrs += h
            utts += u
            if mel_streams:
                embs_list = _embed_mel_streams_gpu(gpu_ext, mel_streams)
                for e in embs_list:
                    if e.shape[0] >= EMBEDDING_WINDOW_FRAMES:
                        streams_out.append(e.astype(np.float16))
    return streams_out, hrs, utts


def build_real_speech_negatives(work_dir: Path, assets_dir: Path, gpu_ext: StreamingFeatureExtractor, workers: int) -> None:
    feat_dir = work_dir / "features"
    feat_dir.mkdir(parents=True, exist_ok=True)
    ls_root = work_dir / "datasets" / "librispeech_hf"
    sc_root = work_dir / "datasets" / "speech_commands_hf"

    print(f"[2/4] Extracting 250+ h boundary-preserved real human speech streams (GPU={gpu_ext.use_cuda})...")

    # --- Cached v2 base streams (~63 h) ---
    base_specs = [
        (
            "train_librispeech_clean_streams.npz",
            sorted(
                glob.glob(str(ls_root / "clean" / "validation" / "*.parquet"))
                + glob.glob(str(ls_root / "other" / "validation" / "*.parquet"))
                + glob.glob(str(ls_root / "clean" / "train.100" / "000[0-3].parquet"))
            ),
            "clean",
            1000,
        ),
        (
            "train_librispeech_noisy_streams.npz",
            sorted(
                glob.glob(str(ls_root / "clean" / "validation" / "*.parquet"))
                + glob.glob(str(ls_root / "other" / "validation" / "*.parquet"))
                + glob.glob(str(ls_root / "clean" / "train.100" / "0004.parquet"))
            ),
            "treadmill",
            2000,
        ),
        (
            "train_speech_commands_streams.npz",
            sorted(glob.glob(str(sc_root / "data" / "validation" / "*.parquet"))),
            "clean",
            2500,
        ),
    ]

    # --- NEW v3 200+ h expansion streams across train-clean-100, train-clean-360, train-other-500 ---
    # (~115 h Far-Field TV/Podcast + ~48 h Clean + ~35 h Treadmill-Noisy w/ RIR = ~198 h NEW -> ~261 h TOTAL!)
    v3_specs = [
        (
            "train_librispeech_v3_tv_streams.npz",
            sorted(
                glob.glob(str(ls_root / "clean" / "train.100" / "000[5-9].parquet"))
                + glob.glob(str(ls_root / "clean" / "train.100" / "001[0-3].parquet"))
                + glob.glob(str(ls_root / "clean" / "train.360" / "000[0-3].parquet"))
                + glob.glob(str(ls_root / "other" / "train.500" / "000[0-3].parquet"))
            ),
            "tv_train",
            4000,
        ),
        (
            "train_librispeech_v3_clean_streams.npz",
            sorted(
                glob.glob(str(ls_root / "clean" / "train.360" / "000[4-7].parquet"))
                + glob.glob(str(ls_root / "other" / "train.500" / "000[4-5].parquet"))
            ),
            "clean",
            5000,
        ),
        (
            "train_librispeech_v3_noisy_streams.npz",
            sorted(
                glob.glob(str(ls_root / "other" / "train.500" / "000[6-7].parquet"))
                + glob.glob(str(ls_root / "clean" / "train.100" / "000[5-7].parquet"))
            ),
            "treadmill",
            6000,
        ),
        (
            "train_librispeech_v3_noisy2_streams.npz",
            sorted(
                glob.glob(str(ls_root / "clean" / "train.360" / "000[0-3].parquet"))
                + glob.glob(str(ls_root / "other" / "train.500" / "000[0-3].parquet"))
            ),
            "treadmill",
            6500,
        ),
    ]

    train_meta_path = feat_dir / "train_streams_meta.json"
    train_meta: dict[str, Any] = json.loads(train_meta_path.read_text()) if train_meta_path.exists() else {}

    for fname, parquets, mode, seed_base in base_specs + v3_specs:
        out_path = feat_dir / fname
        if not parquets:
            print(f"  WARN: no parquets found for {fname}, skipping")
            continue
        if out_path.exists():
            print(f"  Cached: {out_path}")
            continue
        t0 = time.time()
        streams, hrs, utts = _run_sharded_extract_streams(parquets, assets_dir, gpu_ext, workers, mode, seed_base)
        _save_streams_npz(out_path, streams)
        n_frames = sum(s.shape[0] for s in streams)
        train_meta[fname] = {
            "mode": mode,
            "parquets": len(parquets),
            "streams": len(streams),
            "frames": int(n_frames),
            "hours": round(hrs, 3),
            "utterances": int(utts),
        }
        train_meta_path.write_text(json.dumps(train_meta, indent=2))
        print(f"  {fname} ({mode}): {len(streams)} streams, {n_frames:,} frames ({hrs:.2f} h, {utts} utts) in {time.time()-t0:.1f}s")

    # --- STRICTLY HELD-OUT Multi-Hour Eval: LibriSpeech test-clean + test-other (Clean, Treadmill, & TV-Far-Field!) ---
    eval_parquets = sorted(
        glob.glob(str(ls_root / "clean" / "test" / "*.parquet"))
        + glob.glob(str(ls_root / "other" / "test" / "*.parquet"))
    )
    eval_meta_path = feat_dir / "eval_librispeech_meta.json"
    meta: dict[str, Any] = json.loads(eval_meta_path.read_text()) if eval_meta_path.exists() else {}

    eval_specs = [
        ("eval_librispeech_test_clean_streams.npz", "clean", "clean", 3000),
        ("eval_librispeech_test_noisy_streams.npz", "treadmill", "noisy", 3500),
        ("eval_librispeech_test_tv_streams.npz", "tv_eval", "tv", 3800),
    ]
    for fname, mode, tag, seed_base in eval_specs:
        out_path = feat_dir / fname
        if out_path.exists() and f"hours_{tag}" in meta:
            print(f"  Cached: {out_path}")
            continue
        t0 = time.time()
        streams, hrs, utts = _run_sharded_extract_streams(eval_parquets, assets_dir, gpu_ext, workers, mode, seed_base)
        _save_streams_npz(out_path, streams)
        n_frames = sum(s.shape[0] for s in streams)
        meta.update({f"hours_{tag}": hrs, f"utterances_{tag}": utts, f"frames_{tag}": int(n_frames), f"streams_{tag}": len(streams)})
        eval_meta_path.write_text(json.dumps(meta, indent=2))
        print(f"  HELD-OUT Eval LibriSpeech test ({tag}): {len(streams)} streams, {n_frames:,} frames ({hrs:.2f} h) in {time.time()-t0:.1f}s")


# ---------------------------------------------------------------------------
# Stage 3: Augmented Positives, Adversarial, TV-Confuser, & Noise Windows
# ---------------------------------------------------------------------------

def _weighted_clip_probs(tags: list[str]) -> np.ndarray:
    w = np.ones(len(tags), dtype=np.float64)
    for i, t in enumerate(tags):
        if t.startswith("kokoro:"):
            w[i] = 2.0
        elif "en_US-" in t:
            w[i] = 2.2
        elif "en_GB-vctk" in t:
            w[i] = 0.8
    return w / w.sum()


def _augment_positives_mels_worker(args: tuple[str, str, str, int, int, float, float]) -> list[tuple[np.ndarray, int, int]]:
    work_dir, assets_dir, pos_file, n_clips, seed, snr_low, snr_high = args
    raw_dir = Path(work_dir) / "raw"
    pos_tags, pos_clips = load_clips_npz(raw_dir / pos_file)
    _, tail_clips = load_clips_npz(raw_dir / "train_continuation_tails.npz")
    _, adv_clips = load_clips_npz(raw_dir / "train_adv_clips.npz")

    probs = _weighted_clip_probs(pos_tags)
    ext = StreamingFeatureExtractor(assets_dir=assets_dir, intra_threads=1, use_cuda=False)
    rng = np.random.default_rng(seed)
    results: list[tuple[np.ndarray, int, int]] = []

    picks = rng.choice(len(pos_clips), size=n_clips, p=probs)
    for pick in picks:
        base = pos_clips[int(pick)]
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

        if rng.random() < 0.78:
            noise = generate_treadmill_noise(clean.size, rng)
            snr_db = float(rng.uniform(snr_low, snr_high))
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


def _augment_adversarial_mels_worker(args: tuple[str, str, str, int, int, bool]) -> list[tuple[np.ndarray, int]]:
    work_dir, assets_dir, adv_file, n_clips, seed, tv_domain = args
    raw_dir = Path(work_dir) / "raw"
    adv_tags, adv_clips = load_clips_npz(raw_dir / adv_file)
    probs = _weighted_clip_probs(adv_tags)

    ext = StreamingFeatureExtractor(assets_dir=assets_dir, intra_threads=1, use_cuda=False)
    rng = np.random.default_rng(seed)
    results: list[tuple[np.ndarray, int]] = []

    picks = rng.choice(len(adv_clips), size=n_clips, p=probs)
    for pick in picks:
        base = adv_clips[int(pick)]
        if rng.random() < 0.45:
            base = apply_speed_jitter(base, float(rng.uniform(0.92, 1.08)))

        lead = np.zeros(int(rng.uniform(0.35, 0.90) * SAMPLE_RATE), dtype=np.float32)
        trail = np.zeros(int(rng.uniform(0.45, 0.85) * SAMPLE_RATE), dtype=np.float32)
        s0 = lead.size
        s1 = s0 + base.size
        clean = np.concatenate([lead, base, trail]).astype(np.float32)

        if tv_domain:
            # 60% Far-Field TV/Podcast, 20% Clean/RIR, 20% Treadmill-Noisy
            r = rng.random()
            if r < 0.60:
                mixed = apply_far_field_tv(clean, rng, target_dbfs=None, add_light_hum=None)
            elif r < 0.80:
                if rng.random() < 0.5:
                    clean = apply_rir(clean, generate_shoebox_rir(rng))
                if rng.random() < 0.6:
                    clean = apply_mic_eq(clean, rng)
                mixed = scale_to_dbfs(clean, float(rng.uniform(-28.0, -7.0)))
            else:
                if rng.random() < 0.6:
                    clean = apply_rir(clean, generate_shoebox_rir(rng))
                noise = generate_treadmill_noise(clean.size, rng)
                mixed = mix_at_snr(clean, noise, float(rng.uniform(0.0, 20.0)), speech_slice=slice(s0, s1))
                mixed = scale_to_dbfs(mixed, float(rng.uniform(-26.0, -7.0)))
        else:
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


def _build_pos_split(
    work_dir: Path,
    assets_dir: Path,
    gpu_ext: StreamingFeatureExtractor,
    workers: int,
    pos_file: str,
    n_clips: int,
    seed_base: int,
    snr_low: float = 1.0,
    snr_high: float = 20.0,
) -> tuple[np.ndarray, np.ndarray]:
    n_tasks = max(workers * 2, n_clips // 250)
    per_t = max(1, (n_clips + n_tasks - 1) // n_tasks)
    pos_windows: list[np.ndarray] = []
    pre_windows: list[np.ndarray] = []
    with ProcessPoolExecutor(max_workers=workers, mp_context=mp.get_context("spawn")) as ex:
        futs = [
            ex.submit(
                _augment_positives_mels_worker,
                (str(work_dir), str(assets_dir), pos_file, per_t, seed_base + i, snr_low, snr_high),
            )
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
    return np.stack(pos_windows, axis=0), np.stack(pre_windows, axis=0)


def _build_neg_clips_split(
    work_dir: Path,
    assets_dir: Path,
    gpu_ext: StreamingFeatureExtractor,
    workers: int,
    clip_file: str,
    n_clips: int,
    seed_base: int,
    tv_domain: bool,
) -> np.ndarray:
    n_tasks = max(workers * 2, n_clips // 250)
    per_t = max(1, (n_clips + n_tasks - 1) // n_tasks)
    windows: list[np.ndarray] = []
    with ProcessPoolExecutor(max_workers=workers, mp_context=mp.get_context("spawn")) as ex:
        futs = [
            ex.submit(
                _augment_adversarial_mels_worker,
                (str(work_dir), str(assets_dir), clip_file, per_t, seed_base + i, tv_domain),
            )
            for i in range(n_tasks)
        ]
        for fut in as_completed(futs):
            items = fut.result()
            embs_list = _embed_mel_streams_gpu(gpu_ext, [it[0] for it in items])
            for embs, (_, end_frame) in zip(embs_list, items):
                wins = gpu_ext.embeddings_to_windows(embs, prepend_silence=True)
                if wins.shape[0] == 0:
                    continue
                if tv_domain:
                    # Conversational sentences are longer (~2-4 s): sample across the full phrase!
                    step = max(2, wins.shape[0] // 5)
                    for idx in range(min(4, wins.shape[0] - 1), wins.shape[0], step):
                        windows.append(wins[idx].astype(np.float16))
                else:
                    for off in (-1, 0, 1, 2):
                        idx = end_frame + off
                        if 0 <= idx < wins.shape[0]:
                            windows.append(wins[idx].astype(np.float16))
    return np.stack(windows, axis=0)


def build_training_windows(
    work_dir: Path,
    assets_dir: Path,
    gpu_ext: StreamingFeatureExtractor,
    workers: int,
    n_pos_clips: int = 24_000,
    n_adv_clips: int = 18_000,
    n_tv_clips: int = 14_000,
    n_noise_clips: int = 1_800,
) -> None:
    feat_dir = work_dir / "features"
    feat_dir.mkdir(parents=True, exist_ok=True)
    print("[3/4] Building augmented train + leak-free speaker-disjoint dev windows on GPU...")

    pos_path = feat_dir / "train_pos_windows.npy"
    pre_path = feat_dir / "train_prefix_neg_windows.npy"
    dev_pos_path = feat_dir / "dev_pos_windows.npy"
    if not (pos_path.exists() and dev_pos_path.exists()):
        t0 = time.time()
        pos_arr, pre_arr = _build_pos_split(work_dir, assets_dir, gpu_ext, workers, "train_pos_clips.npz", n_pos_clips, 4000)
        dev_pos_arr, _ = _build_pos_split(work_dir, assets_dir, gpu_ext, workers, "dev_pos_clips.npz", max(1200, n_pos_clips // 12), 4500)
        np.save(pos_path, pos_arr)
        np.save(pre_path, pre_arr)
        np.save(dev_pos_path, dev_pos_arr)
        print(f"  Train pos: {pos_arr.shape}, Prefix neg: {pre_arr.shape}, Disjoint dev pos: {dev_pos_arr.shape} ({time.time()-t0:.1f}s)")
    else:
        print(f"  Cached: {pos_path} & {dev_pos_path}")

    # NEW v3: Clean-labeled +1..+20 dB positive windows (no -5 dB pure-noise label corruption)
    pos_v3_path = feat_dir / "train_pos_v3_windows.npy"
    dev_pos_v3_path = feat_dir / "dev_pos_v3_windows.npy"
    if not (pos_v3_path.exists() and dev_pos_v3_path.exists()):
        t0 = time.time()
        pos_v3, _ = _build_pos_split(
            work_dir, assets_dir, gpu_ext, workers, "train_pos_clips.npz", 30_000, 9000, snr_low=1.0, snr_high=20.0
        )
        dev_pos_v3, _ = _build_pos_split(
            work_dir, assets_dir, gpu_ext, workers, "dev_pos_clips.npz", 2_500, 9500, snr_low=2.0, snr_high=20.0
        )
        np.save(pos_v3_path, pos_v3)
        np.save(dev_pos_v3_path, dev_pos_v3)
        print(f"  Train pos v3 (+1..+20 dB): {pos_v3.shape}, Dev pos v3: {dev_pos_v3.shape} ({time.time()-t0:.1f}s)")
    else:
        print(f"  Cached: {pos_v3_path} & {dev_pos_v3_path}")

    adv_path = feat_dir / "train_adv_windows.npy"
    dev_adv_path = feat_dir / "dev_adv_windows.npy"
    if not (adv_path.exists() and dev_adv_path.exists()):
        t0 = time.time()
        adv_arr = _build_neg_clips_split(work_dir, assets_dir, gpu_ext, workers, "train_adv_clips.npz", n_adv_clips, 5000, tv_domain=False)
        dev_adv_arr = _build_neg_clips_split(work_dir, assets_dir, gpu_ext, workers, "dev_adv_clips.npz", max(1200, n_adv_clips // 12), 5500, tv_domain=False)
        np.save(adv_path, adv_arr)
        np.save(dev_adv_path, dev_adv_arr)
        print(f"  Train adv: {adv_arr.shape}, Disjoint dev adv: {dev_adv_arr.shape} ({time.time()-t0:.1f}s)")
    else:
        print(f"  Cached: {adv_path} & {dev_adv_path}")

    # NEW v3: TV/podcast conversational hard negatives (clean + far-field TV + treadmill-noisy!)
    tv_path = feat_dir / "train_tv_windows.npy"
    dev_tv_path = feat_dir / "dev_tv_windows.npy"
    if not (tv_path.exists() and dev_tv_path.exists()):
        t0 = time.time()
        tv_arr = _build_neg_clips_split(work_dir, assets_dir, gpu_ext, workers, "train_tv_clips.npz", n_tv_clips, 7000, tv_domain=True)
        dev_tv_arr = _build_neg_clips_split(work_dir, assets_dir, gpu_ext, workers, "dev_tv_clips.npz", max(1000, n_tv_clips // 12), 7500, tv_domain=True)
        np.save(tv_path, tv_arr)
        np.save(dev_tv_path, dev_tv_arr)
        print(f"  Train TV confusers: {tv_arr.shape}, Disjoint dev TV: {dev_tv_arr.shape} ({time.time()-t0:.1f}s)")
    else:
        print(f"  Cached: {tv_path} & {dev_tv_path}")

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
        print(f"  Treadmill/room/silence negs: {noise_arr.shape} ({time.time()-t0:.1f}s)")
    else:
        print(f"  Cached: {noise_path}")


# ---------------------------------------------------------------------------
# Stage 4: Materialize Deterministic Strictly Held-Out Eval Audio Suites
# ---------------------------------------------------------------------------

def build_heldout_eval_suites(work_dir: Path) -> None:
    raw_dir = work_dir / "raw"
    eval_dir = work_dir / "eval"
    eval_dir.mkdir(parents=True, exist_ok=True)

    meta_path = eval_dir / "manifest.json"
    manifest: dict[str, Any] = json.loads(meta_path.read_text()) if meta_path.exists() else {}

    print("[4/4] Materializing deterministic strictly held-out eval audio suites...")
    rng = np.random.default_rng(20261205)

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

    # Preserve existing base eval suites if already built
    base_suites_needed = any(not (eval_dir / f"{s}.npz").exists() for s in ("pos_clean", "pos_snr10", "pos_snr5", "pos_snr0", "adv_clean", "adv_noisy"))
    if base_suites_needed:
        pos_tags, pos_clips = load_clips_npz(raw_dir / "eval_pos_clips.npz")
        sb_tags, sb_clips = load_clips_npz(raw_dir / "eval_pos_same_breath_clips.npz")
        adv_tags, adv_clips = load_clips_npz(raw_dir / "eval_adv_clips.npz")
        all_pos = list(zip(pos_tags, pos_clips)) + list(zip(sb_tags, sb_clips))
        suites = {
            "pos_clean": pack_condition(all_pos, snr_db=None, add_rir=False),
            "pos_snr10": pack_condition(all_pos, snr_db=10.0, add_rir=True),
            "pos_snr5": pack_condition(all_pos, snr_db=5.0, add_rir=True),
            "pos_snr0": pack_condition(all_pos, snr_db=0.0, add_rir=True),
            "adv_clean": pack_condition(list(zip(adv_tags, adv_clips)), snr_db=None, add_rir=False),
            "adv_noisy": pack_condition(list(zip(adv_tags, adv_clips)), snr_db=8.0, add_rir=True),
        }
        for name, items in suites.items():
            p = eval_dir / f"{name}.npz"
            _save_clips_npz(p, items)
            manifest[name] = len(items)
            print(f"  Eval suite '{name}': {len(items)} clips -> {p}")
    else:
        print("  Cached base eval suites (pos_* & adv_*)")

    # NEW v3: Held-out TV-confuser eval suites (Clean & Far-Field TV -24 dB RIR + bandpass)
    if not ((eval_dir / "tv_clean.npz").exists() and (eval_dir / "tv_farfield.npz").exists()):
        rng_tv = np.random.default_rng(20261206)
        tv_tags, tv_clips = load_clips_npz(raw_dir / "eval_tv_clips.npz")
        tv_clean: list[tuple[str, np.ndarray]] = []
        tv_ff: list[tuple[str, np.ndarray]] = []
        for tag, wav in zip(tv_tags, tv_clips):
            lead = np.zeros(int(rng_tv.uniform(0.4, 0.8) * SAMPLE_RATE), dtype=np.float32)
            trail = np.zeros(int(rng_tv.uniform(0.5, 0.8) * SAMPLE_RATE), dtype=np.float32)
            sig = np.concatenate([lead, wav, trail]).astype(np.float32)
            tv_clean.append((tag, scale_to_dbfs(sig, float(rng_tv.uniform(-22.0, -10.0)))))
            tv_ff.append((tag, apply_far_field_tv(sig, rng_tv, target_dbfs=-24.0, add_light_hum=False)))
        _save_clips_npz(eval_dir / "tv_clean.npz", tv_clean)
        _save_clips_npz(eval_dir / "tv_farfield.npz", tv_ff)
        manifest["tv_clean"] = len(tv_clean)
        manifest["tv_farfield"] = len(tv_ff)
        print(f"  Eval suites 'tv_clean' & 'tv_farfield': {len(tv_clean)} clips each")
    else:
        print("  Cached TV eval suites (tv_clean & tv_farfield)")

    manifest["registry_key"] = registry_cache_key()
    manifest["tv_key"] = tv_cache_key()
    meta_path.write_text(json.dumps(manifest, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description="Build end-to-end cleared Hey Treddy v3 train & eval datasets.")
    parser.add_argument("--work-dir", type=Path, default=Path("/tmp/hey-treddy-train"))
    parser.add_argument("--assets-dir", type=Path, default=Path("kotlin/app/src/main/assets"))
    parser.add_argument("--workers", type=int, default=min(16, os.cpu_count() or 4))
    parser.add_argument("--pos-clips", type=int, default=24_000)
    parser.add_argument("--adv-clips", type=int, default=18_000)
    parser.add_argument("--tv-clips", type=int, default=14_000)
    parser.add_argument("--noise-clips", type=int, default=1_800)
    args = parser.parse_args()

    _ensure_cache_manifest(args.work_dir)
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
        n_tv_clips=args.tv_clips,
        n_noise_clips=args.noise_clips,
    )
    build_heldout_eval_suites(args.work_dir)
    print("Dataset v3 build complete!")


if __name__ == "__main__":
    main()
