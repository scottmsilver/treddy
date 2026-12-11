"""Speaker-disjoint audio dataset builder for Direct Audio Quick-Controls (`quick_controls.onnx`).

Reuses the exact end-to-end permissively licensed Kokoro-82M & Piper TTS voice pools and
openWakeWord StreamingFeatureExtractor (`melspectrogram.onnx` + `embedding_model.onnx`) from
`tools/wake_word/datasets.py` so zero new voice downloads are needed and train/dev/eval speakers
are 100% strictly disjoint.
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import numpy as np

from tools.theta_opt.quick_controls_model import QUICK_CONTROL_LABEL_TO_ID, QUICK_CONTROL_LABELS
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
from tools.wake_word.datasets import (
    ARU_EVAL_SPK,
    ARU_TRAIN_SPK,
    KOKORO_EVAL_VOICES,
    KOKORO_TRAIN_VOICES,
    PIPER_SINGLE_EVAL,
    PIPER_SINGLE_TRAIN,
    VCTK_EVAL_SPK,
    VCTK_TRAIN_SPK,
    _embed_mel_streams_gpu,
    _force_single_thread_ort,
    _save_clips_npz,
    build_raw_tts_pools,
    load_clips_npz,
)
from tools.wake_word.features import HOP_SAMPLES, StreamingFeatureExtractor

DEFAULT_QC_DIR = Path("/tmp/theta-3b-work/quick_controls")
DEFAULT_WAKE_WORK_DIR = Path("/tmp/hey-treddy-train")
DEFAULT_ASSETS_DIR = Path("kotlin/app/src/main/assets")

# Core non-numeric quick controls (classes 1..8)
QUICK_CONTROL_PHRASES: dict[str, list[str]] = {
    "STOP": ["stop", "stop now", "halt", "stop treadmill", "stop the belt", "emergency stop"],
    "PAUSE": ["pause", "pause now", "pause workout", "hold on"],
    "RESUME": ["resume", "continue", "unpause", "keep going"],
    "SPEED_UP": ["faster", "go faster", "speed up", "quicker"],
    "SPEED_DOWN": ["slower", "slow down", "go slower"],
    "INCLINE_UP": ["steeper", "incline up", "raise incline", "more incline"],
    "INCLINE_DOWN": ["flatter", "incline down", "lower incline", "less incline"],
    "SKIP_INTERVAL": ["skip", "skip interval", "next interval"],
}

# Hard-negative traps mapped strictly to class 0 (NONE):
# negated commands, dismiss/media phrases, parameterized numeric commands, and questions/System 2.
HARD_TRAP_PHRASES: list[str] = [
    # Negated traps
    "don't stop", "do not stop", "never stop", "don't pause", "do not pause",
    "never pause", "don't speed up", "don't slow down", "don't go faster",
    "don't skip", "never resume", "do not stop the belt",
    # Dismiss / non-belt / media traps
    "stop listening", "stop talking", "stop the music", "pause the music",
    "pause the movie", "skip this song", "next song", "never mind", "cancel",
    "close the mic", "go to sleep",
    # Parameterized numeric commands (must go to STT slot parser, never fire default step!)
    "speed five", "speed four point five", "set speed to six", "set speed to three",
    "speed up by two", "speed up to six", "faster by one", "slow down by one",
    "slow down to three", "incline ten", "incline zero", "set incline to four",
    "incline up two", "incline down two", "extend two minutes", "add thirty seconds",
    # Questions & System 2 openings
    "what's my speed", "how fast am I going", "what is my incline",
    "should I go faster", "do I need to slow down", "how am I doing",
    "give me a hill workout", "build a twenty minute run",
]


def _synth_qc_kokoro_worker(
    args: tuple[str, list[tuple[str, str]], list[tuple[str, str]], list[float], int]
) -> list[tuple[str, np.ndarray]]:
    wake_work_dir, voices, label_phrases, speeds, seed = args
    _force_single_thread_ort()
    from kokoro_onnx import Kokoro

    kokoro_dir = Path(wake_work_dir) / "voices" / "kokoro"
    k = Kokoro(str(kokoro_dir / "kokoro-v1.0.onnx"), str(kokoro_dir / "voices-v1.0.bin"))
    rng = np.random.default_rng(seed)
    out: list[tuple[str, np.ndarray]] = []
    for voice, lang in voices:
        for label, phrase in label_phrases:
            for spd in speeds:
                try:
                    jitter = float(rng.uniform(-0.04, 0.04))
                    samples, sr = k.create(phrase, voice=voice, speed=max(0.72, spd + jitter), lang=lang)
                    wav = trim_silence(resample_to_16k(samples, sr), thresh_db=-38.0, pad_samples=480)
                    if wav.size >= 2400:
                        out.append((f"{label}|kokoro:{voice}:{phrase}", wav.astype(np.float32)))
                except Exception:
                    continue
    return out


def _synth_qc_piper_worker(
    args: tuple[str, str, list[int | None], list[tuple[str, str]], list[float], int]
) -> list[tuple[str, np.ndarray]]:
    wake_work_dir, model_name, speaker_ids, label_phrases, length_scales, seed = args
    _force_single_thread_ort()
    from piper import PiperVoice
    from piper.config import SynthesisConfig

    piper_dir = Path(wake_work_dir) / "voices" / "piper"
    model_path = piper_dir / f"{model_name}.onnx"
    if not model_path.is_file():
        return []
    voice = PiperVoice.load(str(model_path), use_cuda=False)
    rng = np.random.default_rng(seed)
    out: list[tuple[str, np.ndarray]] = []
    for spk in speaker_ids:
        for label, phrase in label_phrases:
            for ls in length_scales:
                try:
                    cfg = SynthesisConfig(
                        speaker_id=spk,
                        length_scale=max(0.68, ls + float(rng.uniform(-0.04, 0.04))),
                        noise_scale=float(rng.uniform(0.55, 0.78)),
                        noise_w_scale=float(rng.uniform(0.7, 0.9)),
                    )
                    chunks = [ch.audio_float_array for ch in voice.synthesize(phrase, syn_config=cfg)]
                    if not chunks:
                        continue
                    wav = np.concatenate(chunks)
                    wav = trim_silence(resample_to_16k(wav, voice.config.sample_rate), thresh_db=-38.0, pad_samples=480)
                    if wav.size >= 2400:
                        spk_tag = f"{model_name}:s{spk}" if spk is not None else model_name
                        out.append((f"{label}|piper:{spk_tag}:{phrase}", wav.astype(np.float32)))
                except Exception:
                    continue
    return out


def _augment_qc_mels_worker(
    args: tuple[str, str, str, int, int, float, float]
) -> list[tuple[np.ndarray, int, int]]:
    qc_dir, assets_dir, clip_file, n_samples, seed, snr_low, snr_high = args
    rng = np.random.default_rng(seed)
    tags, clips = load_clips_npz(Path(qc_dir) / "raw" / clip_file)
    labels = [QUICK_CONTROL_LABEL_TO_ID[t.split("|", 1)[0]] for t in tags]
    ext = StreamingFeatureExtractor(assets_dir=assets_dir, intra_threads=1, use_cuda=False)

    items: list[tuple[np.ndarray, int, int]] = []
    for _ in range(n_samples):
        idx = int(rng.integers(0, len(clips)))
        wav = clips[idx].copy()
        lbl = labels[idx]
        if rng.random() < 0.55:
            wav = apply_speed_jitter(wav, float(rng.uniform(0.90, 1.12)))
        # Match Android System1UtteranceEngine's 4 x 128 ms = 512 ms rawOnsetPad lead-in
        lead = np.zeros(int(rng.uniform(0.35, 0.65) * SAMPLE_RATE), dtype=np.float32)
        trail = np.zeros(int(rng.uniform(0.25, 0.55) * SAMPLE_RATE), dtype=np.float32)
        s0, s1 = lead.size, lead.size + wav.size
        sig = np.concatenate([lead, wav, trail]).astype(np.float32)

        if rng.random() < 0.72:
            sig = apply_rir(sig, generate_shoebox_rir(rng))
        if rng.random() < 0.55:
            sig = apply_mic_eq(sig, rng)
        if rng.random() < 0.75:
            noise = generate_treadmill_noise(sig.size, rng)
            snr = float(rng.uniform(snr_low, snr_high))
            sig = mix_at_snr(sig, noise, snr, speech_slice=slice(s0, s1))
        sig = scale_to_dbfs(sig, float(rng.uniform(-24.0, -7.0)))
        mel_wins = ext.extract_mel_windows(float_to_int16(sig), pad_end=True)
        end_frame = min(mel_wins.shape[0] - 1, max(0, int(round(s1 / HOP_SAMPLES)) - 1))
        items.append((mel_wins, end_frame, lbl))
    return items


def _build_qc_windows(
    qc_dir: Path,
    assets_dir: Path,
    gpu_ext: StreamingFeatureExtractor,
    clip_file: str,
    n_samples: int,
    workers: int,
    seed_base: int,
    snr_low: float = 2.0,
    snr_high: float = 20.0,
) -> tuple[np.ndarray, np.ndarray]:
    n_tasks = max(workers * 2, n_samples // 300)
    per_t = max(1, (n_samples + n_tasks - 1) // n_tasks)
    xs: list[np.ndarray] = []
    ys: list[int] = []
    with ProcessPoolExecutor(max_workers=workers, mp_context=mp.get_context("spawn")) as ex:
        futs = [
            ex.submit(_augment_qc_mels_worker, (str(qc_dir), str(assets_dir), clip_file, per_t, seed_base + i, snr_low, snr_high))
            for i in range(n_tasks)
        ]
        for fut in as_completed(futs):
            items = fut.result()
            valid = [it for it in items if it[0].shape[0] > 0]
            if not valid:
                continue
            lens = [it[0].shape[0] for it in valid]
            cat_mels = np.concatenate([it[0] for it in valid], axis=0)
            cat_embs = gpu_ext.embed_mel_windows(cat_mels)
            pos = 0
            for n_hops, (_, end_frame, lbl) in zip(lens, valid):
                embs = cat_embs[pos : pos + n_hops]
                pos += n_hops
                wins = gpu_ext.embeddings_to_windows(embs, prepend_silence=True)
                if wins.shape[0] == 0:
                    continue
                if lbl == 0:
                    # Sample across trap phrases so every word boundary is suppressed
                    for off in (-2, -1, 0, 1):
                        idx = end_frame + off
                        if 0 <= idx < wins.shape[0]:
                            xs.append(wins[idx].astype(np.float16))
                            ys.append(0)
                else:
                    # Sample right at phrase end (-1, 0, +1 -> covers exact word completion + 1 hop trailing silence!)
                    for off in (-1, 0, 1):
                        idx = end_frame + off
                        if 0 <= idx < wins.shape[0]:
                            xs.append(wins[idx].astype(np.float16))
                            ys.append(lbl)
    return np.stack(xs, axis=0), np.array(ys, dtype=np.int64)


def build_quick_controls_dataset(
    qc_dir: Path = DEFAULT_QC_DIR,
    wake_work_dir: Path = DEFAULT_WAKE_WORK_DIR,
    assets_dir: Path = DEFAULT_ASSETS_DIR,
    workers: int = min(16, os.cpu_count() or 4),
    n_train_clips: int = 16_000,
    n_dev_clips: int = 2_400,
    force: bool = False,
) -> dict[str, Path]:
    """Synthesize speaker-disjoint quick-controls TTS pools, augmented windows, and held-out eval suites."""
    raw_dir = qc_dir / "raw"
    feat_dir = qc_dir / "features"
    eval_dir = qc_dir / "eval"
    for d in (raw_dir, feat_dir, eval_dir):
        d.mkdir(parents=True, exist_ok=True)

    # Ensure Kokoro/Piper voice binaries exist in wake_work_dir/voices
    if not (wake_work_dir / "voices" / "kokoro" / "kokoro-v1.0.onnx").is_file():
        build_raw_tts_pools(wake_work_dir, workers)

    action_pairs = [(lbl, p) for lbl, phrases in QUICK_CONTROL_PHRASES.items() for p in phrases]
    trap_pairs = [("NONE", p) for p in HARD_TRAP_PHRASES]
    all_pairs = action_pairs + trap_pairs

    # 1. Synthesize strictly speaker-disjoint raw clips
    train_raw = raw_dir / "qc_train_clips.npz"
    dev_raw = raw_dir / "qc_dev_clips.npz"
    eval_raw = raw_dir / "qc_eval_clips.npz"

    if force or not (train_raw.is_file() and dev_raw.is_file() and eval_raw.is_file()):
        print("[QuickControls 1/3] Synthesizing speaker-disjoint train/dev/eval TTS clips...", flush=True)
        t0 = time.time()
        with ProcessPoolExecutor(max_workers=workers, mp_context=mp.get_context("spawn")) as ex:
            # Train: Kokoro train (22 voices) + Piper single train (7 voices) + VCTK[0..74] + ARU[0..5]
            tr_futs = [
                ex.submit(_synth_qc_kokoro_worker, (str(wake_work_dir), KOKORO_TRAIN_VOICES[i : i + 4], all_pairs, [0.92, 1.04], 100 + i))
                for i in range(0, len(KOKORO_TRAIN_VOICES), 4)
            ]
            for j, pm in enumerate(PIPER_SINGLE_TRAIN):
                tr_futs.append(ex.submit(_synth_qc_piper_worker, (str(wake_work_dir), pm, [None], all_pairs, [0.95, 1.05], 200 + j)))
            for j in range(0, 75, 15):
                tr_futs.append(ex.submit(_synth_qc_piper_worker, (str(wake_work_dir), "en_GB-vctk-medium", VCTK_TRAIN_SPK[j : j + 15], action_pairs, [1.0], 300 + j)))
            tr_futs.append(ex.submit(_synth_qc_piper_worker, (str(wake_work_dir), "en_GB-aru-medium", ARU_TRAIN_SPK[:6], all_pairs, [1.0], 390)))

            # Dev: VCTK[75..84] + ARU[6..7] (strictly disjoint from train & eval)
            dv_futs = [
                ex.submit(_synth_qc_piper_worker, (str(wake_work_dir), "en_GB-vctk-medium", VCTK_TRAIN_SPK[75:85], all_pairs, [1.0], 400)),
                ex.submit(_synth_qc_piper_worker, (str(wake_work_dir), "en_GB-aru-medium", ARU_TRAIN_SPK[6:8], all_pairs, [0.95, 1.05], 401)),
            ]

            # Eval: KOKORO_EVAL_VOICES (6) + PIPER_SINGLE_EVAL (1) + VCTK_EVAL_SPK[:12] + ARU_EVAL_SPK (4)
            ev_futs = [
                ex.submit(_synth_qc_kokoro_worker, (str(wake_work_dir), KOKORO_EVAL_VOICES, all_pairs, [1.0], 500)),
                ex.submit(_synth_qc_piper_worker, (str(wake_work_dir), PIPER_SINGLE_EVAL[0], [None], all_pairs, [1.0], 501)),
                ex.submit(_synth_qc_piper_worker, (str(wake_work_dir), "en_GB-vctk-medium", VCTK_EVAL_SPK[:12], action_pairs, [1.0], 502)),
                ex.submit(_synth_qc_piper_worker, (str(wake_work_dir), "en_GB-aru-medium", ARU_EVAL_SPK, all_pairs, [1.0], 503)),
            ]

            tr_items = [it for f in tr_futs for it in f.result()]
            dv_items = [it for f in dv_futs for it in f.result()]
            ev_items = [it for f in ev_futs for it in f.result()]

        _save_clips_npz(train_raw, tr_items)
        _save_clips_npz(dev_raw, dv_items)
        _save_clips_npz(eval_raw, ev_items)
        print(
            f"  Synthesized train={len(tr_items):,}, dev={len(dv_items):,}, eval={len(ev_items):,} clips in {time.time()-t0:.1f}s",
            flush=True,
        )
    else:
        print("  Cached raw quick-controls TTS pools", flush=True)

    # 2. Extract augmented [16, 96] training & dev windows on GPU
    tr_x_path, tr_y_path = feat_dir / "train_x.npy", feat_dir / "train_y.npy"
    dv_x_path, dv_y_path = feat_dir / "dev_x.npy", feat_dir / "dev_y.npy"
    gpu_ext: StreamingFeatureExtractor | None = None

    if force or not (tr_x_path.is_file() and tr_y_path.is_file() and dv_x_path.is_file() and dv_y_path.is_file()):
        print("[QuickControls 2/3] Extracting augmented train & dev [16, 96] windows on GPU...", flush=True)
        t0 = time.time()
        gpu_ext = StreamingFeatureExtractor(assets_dir=assets_dir, intra_threads=2, use_cuda=True)
        tr_x, tr_y = _build_qc_windows(qc_dir, assets_dir, gpu_ext, "qc_train_clips.npz", n_train_clips, workers, 6000)
        dv_x, dv_y = _build_qc_windows(qc_dir, assets_dir, gpu_ext, "qc_dev_clips.npz", n_dev_clips, workers, 7000)
        np.save(tr_x_path, tr_x)
        np.save(tr_y_path, tr_y)
        np.save(dv_x_path, dv_x)
        np.save(dv_y_path, dv_y)
        print(f"  Train windows: {tr_x.shape}, Dev windows: {dv_x.shape} ({time.time()-t0:.1f}s)", flush=True)
    else:
        print("  Cached quick-controls train & dev windows", flush=True)

    # 3. Materialize deterministic held-out eval clip windows (clean & +10 dB treadmill noisy)
    eval_cache_path = eval_dir / "qc_eval_windows.npz"
    if force or not eval_cache_path.is_file():
        print("[QuickControls 3/3] Extracting deterministic held-out eval clip windows (clean & +10 dB)...", flush=True)
        t0 = time.time()
        if gpu_ext is None:
            gpu_ext = StreamingFeatureExtractor(assets_dir=assets_dir, intra_threads=2, use_cuda=True)
        tags, clips = load_clips_npz(eval_raw)
        rng = np.random.default_rng(20261211)

        def pack_eval(snr_db: float | None) -> tuple[np.ndarray, np.ndarray, np.ndarray, list[str]]:
            wins_all: list[np.ndarray] = []
            offsets = [0]
            lbls: list[int] = []
            for tag, wav in zip(tags, clips):
                lbl = QUICK_CONTROL_LABEL_TO_ID[tag.split("|", 1)[0]]
                lead = np.zeros(int(0.50 * SAMPLE_RATE), dtype=np.float32)
                trail = np.zeros(int(0.35 * SAMPLE_RATE), dtype=np.float32)
                s0, s1 = lead.size, lead.size + wav.size
                sig = np.concatenate([lead, wav, trail]).astype(np.float32)
                if snr_db is not None:
                    sig = apply_rir(sig, generate_shoebox_rir(rng))
                    sig = apply_mic_eq(sig, rng)
                    sig = mix_at_snr(sig, generate_treadmill_noise(sig.size, rng), snr_db, speech_slice=slice(s0, s1))
                sig = scale_to_dbfs(sig, -14.0)
                embs = gpu_ext.extract_embeddings(float_to_int16(sig), pad_end=True)
                wins = gpu_ext.embeddings_to_windows(embs, prepend_silence=True).astype(np.float16)
                wins_all.append(wins)
                offsets.append(offsets[-1] + wins.shape[0])
                lbls.append(lbl)
            return np.concatenate(wins_all, axis=0), np.array(offsets, dtype=np.int64), np.array(lbls, dtype=np.int64), list(tags)

        c_flat, c_off, c_lbl, c_tags = pack_eval(None)
        n_flat, n_off, n_lbl, _ = pack_eval(10.0)
        np.savez(
            eval_cache_path,
            clean_flat=c_flat,
            clean_offsets=c_off,
            clean_labels=c_lbl,
            noisy_flat=n_flat,
            noisy_offsets=n_off,
            noisy_labels=n_lbl,
            tags=np.array(c_tags, dtype=str),
        )
        print(f"  Saved held-out eval clip windows ({len(tags)} clips x 2 conditions) in {time.time()-t0:.1f}s", flush=True)
    else:
        print("  Cached quick-controls held-out eval windows", flush=True)

    return {
        "train_x": tr_x_path,
        "train_y": tr_y_path,
        "dev_x": dv_x_path,
        "dev_y": dv_y_path,
        "eval_windows": eval_cache_path,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Build speaker-disjoint direct audio quick-controls dataset.")
    parser.add_argument("--qc-dir", type=Path, default=DEFAULT_QC_DIR)
    parser.add_argument("--wake-work-dir", type=Path, default=DEFAULT_WAKE_WORK_DIR)
    parser.add_argument("--assets-dir", type=Path, default=DEFAULT_ASSETS_DIR)
    parser.add_argument("--workers", type=int, default=min(16, os.cpu_count() or 4))
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    build_quick_controls_dataset(
        qc_dir=args.qc_dir,
        wake_work_dir=args.wake_work_dir,
        assets_dir=args.assets_dir,
        workers=args.workers,
        force=args.force,
    )


if __name__ == "__main__":
    main()
