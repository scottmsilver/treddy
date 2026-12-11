"""Apples-to-apples v1 (30d1968) vs v2 (41bd241) vs v3 ROC & FA/hr evaluation suite.

Evaluates models on the EXACT same openWakeWord streaming feature pipeline across
all strictly held-out evaluation sets:
  1. Held-out unseen-speaker positives (Clean, +10 dB, +5 dB, 0 dB treadmill + room RIR)
  2. Held-out unseen-speaker adversarial phonetic near-misses (Clean & +8 dB noisy)
  3. Held-out unseen-speaker TV/podcast confuser phrases (Clean & Far-Field TV -24 dB)
  4. All 36 python/tests/voice_audio/*.pcm Gemini-TTS treadmill command fixtures (24 kHz -> 16 kHz)
  5. Multi-hour strictly held-out LibriSpeech test-clean + test-other streams (~11.21 h each):
     Clean, Treadmill-Noisy, AND Far-Field TV (-24 dBFS RIR + 250-4200 Hz bandpass)
     measuring true False Accepts per Hour (FA/hr) with zero cross-chunk 16-frame windows!
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import numpy as np

from tools.wake_word.acoustics import float_to_int16, resample_to_16k
from tools.wake_word.datasets import load_clips_npz, load_streams_npz
from tools.wake_word.features import (
    EMBEDDING_WINDOW_FRAMES,
    StreamingFeatureExtractor,
    WakeWordScorer,
    simulate_activation_policy,
)

THRESHOLDS = [0.30, 0.40, 0.50, 0.60, 0.70, 0.75, 0.80, 0.82, 0.85, 0.90, 0.95]
VOICE_AUDIO_SAMPLE_RATE = 24_000
SUITE_NAMES = (
    "pos_clean",
    "pos_snr10",
    "pos_snr5",
    "pos_snr0",
    "adv_clean",
    "adv_noisy",
    "tv_clean",
    "tv_farfield",
    "cmd36",
)

# Shipped presets in WakeWordActivationPolicy.kt:
# (name, threshold, consecutive_frames, peak_score, reset_threshold, instant_first_beat_score)
SHIPPED_PRESETS = [
    ("LOW", 0.85, 3, 0.92, 0.45, float("inf")),
    ("BALANCED", 0.82, 2, 0.92, 0.38, 0.982),
    ("HIGH", 0.65, 2, 0.78, 0.30, 0.965),
]


def _save_ragged_windows(path: Path, suites: dict[str, tuple[list[str], list[np.ndarray]]]) -> None:
    payload: dict[str, np.ndarray] = {}
    for name, (tags, wins_list) in suites.items():
        offsets = np.zeros(len(wins_list) + 1, dtype=np.int64)
        for i, w in enumerate(wins_list):
            offsets[i + 1] = offsets[i] + w.shape[0]
        flat = (
            np.concatenate(wins_list, axis=0).astype(np.float16)
            if wins_list
            else np.empty((0, 16, 96), dtype=np.float16)
        )
        payload[f"{name}_flat"] = flat
        payload[f"{name}_offsets"] = offsets
        payload[f"{name}_tags"] = np.array([str(t) for t in tags], dtype=str)
    np.savez(path, **payload)


def _load_ragged_windows(path: Path, suite_names: tuple[str, ...]) -> dict[str, Any]:
    d = np.load(path, allow_pickle=False)
    out: dict[str, Any] = {}
    for name in suite_names:
        flat = d[f"{name}_flat"]
        offsets = d[f"{name}_offsets"]
        tags = [str(t) for t in d[f"{name}_tags"].tolist()]
        wins = [flat[offsets[i] : offsets[i + 1]] for i in range(len(tags))]
        out[f"{name}_wins"] = wins
        out[f"{name}_tags"] = tags
    return out


def precompute_eval_windows(work_dir: Path, assets_dir: Path) -> dict[str, Any]:
    eval_dir = work_dir / "eval"
    cache_path = eval_dir / "eval_windows_cache_v3.npz"
    if cache_path.exists():
        print(f"Loaded cached v3 eval windows: {cache_path}")
        return _load_ragged_windows(cache_path, SUITE_NAMES)

    print("Extracting streaming windows for held-out v3 eval suites (GPU accelerated)...")
    t0 = time.time()
    ext = StreamingFeatureExtractor(assets_dir=assets_dir, intra_threads=2, use_cuda=True)
    suites_data: dict[str, tuple[list[str], list[np.ndarray]]] = {}

    for suite in ("pos_clean", "pos_snr10", "pos_snr5", "pos_snr0", "adv_clean", "adv_noisy", "tv_clean", "tv_farfield"):
        tags, clips = load_clips_npz(eval_dir / f"{suite}.npz")
        wins_list = []
        for wav in clips:
            embs = ext.extract_embeddings(float_to_int16(wav), pad_end=True)
            wins_list.append(ext.embeddings_to_windows(embs, prepend_silence=True).astype(np.float16))
        suites_data[suite] = (tags, wins_list)

    cmd_files = sorted(glob.glob("python/tests/voice_audio/*.pcm"))
    cmd_wins: list[np.ndarray] = []
    cmd_names: list[str] = []
    for f in cmd_files:
        pcm_24k = np.fromfile(f, dtype=np.int16).astype(np.float32) / 32768.0
        pcm_16k = float_to_int16(resample_to_16k(pcm_24k, VOICE_AUDIO_SAMPLE_RATE))
        embs = ext.extract_embeddings(pcm_16k, pad_end=True)
        cmd_wins.append(ext.embeddings_to_windows(embs, prepend_silence=True).astype(np.float16))
        cmd_names.append(os.path.basename(f))
    suites_data["cmd36"] = (cmd_names, cmd_wins)

    _save_ragged_windows(cache_path, suites_data)
    print(f"Cached v3 eval windows in {time.time()-t0:.1f}s -> {cache_path}")
    return _load_ragged_windows(cache_path, SUITE_NAMES)


def _score_streams(scorer: WakeWordScorer, streams: list[np.ndarray]) -> list[np.ndarray]:
    offsets = np.arange(EMBEDDING_WINDOW_FRAMES, dtype=np.int64)
    out: list[np.ndarray] = []
    for embs in streams:
        n_win = embs.shape[0] - EMBEDDING_WINDOW_FRAMES + 1
        if n_win <= 0:
            continue
        scores = np.empty(n_win, dtype=np.float32)
        for s in range(0, n_win, 4096):
            e = min(n_win, s + 4096)
            st = np.arange(s, e, dtype=np.int64)
            wins = embs[st[:, None] + offsets[None, :]].astype(np.float32)
            scores[s:e] = scorer.score_windows(wins)
        out.append(scores)
    return out


def _count_stream_activations(
    stream_scores: list[np.ndarray],
    threshold: float,
    consecutive_frames: int,
    peak_score: float,
    reset_threshold: float,
    instant_first_beat_score: float = float("inf"),
) -> int:
    return sum(
        len(
            simulate_activation_policy(
                sc,
                threshold,
                consecutive_frames,
                peak_score,
                reset_threshold,
                instant_first_beat_score=instant_first_beat_score,
            )
        )
        for sc in stream_scores
    )


def score_model_all(
    model_path: Path,
    eval_cache: dict[str, Any],
    ls_clean_streams: list[np.ndarray],
    ls_noisy_streams: list[np.ndarray],
    ls_tv_streams: list[np.ndarray],
    hours_clean: float,
    hours_noisy: float,
    hours_tv: float,
    label: str,
) -> dict[str, Any]:
    print(f"\nScoring {label}: {model_path} ({model_path.stat().st_size / 1024:.1f} KB)...")
    t0 = time.time()
    scorer = WakeWordScorer(model_path, intra_threads=4)

    clip_scores: dict[str, list[np.ndarray]] = {}
    for suite in SUITE_NAMES:
        wins_list = eval_cache[f"{suite}_wins"]
        clip_scores[suite] = [scorer.score_windows(w.astype(np.float32)) for w in wins_list]

    stream_clean = _score_streams(scorer, ls_clean_streams)
    stream_noisy = _score_streams(scorer, ls_noisy_streams)
    stream_tv = _score_streams(scorer, ls_tv_streams)
    flat_clean = np.concatenate(stream_clean)
    flat_noisy = np.concatenate(stream_noisy)
    flat_tv = np.concatenate(stream_tv)
    print(f"  Scored all 9 clip suites + {hours_clean + hours_noisy + hours_tv:.2f}h streams in {time.time()-t0:.1f}s")

    def clip_stats(streams: list[np.ndarray]) -> dict[str, float]:
        peaks = np.array([float(s.max()) if s.size else 0.0 for s in streams], dtype=np.float32)
        return {
            "count": int(peaks.size),
            "p10": float(np.percentile(peaks, 10)),
            "p25": float(np.percentile(peaks, 25)),
            "p50": float(np.percentile(peaks, 50)),
            "p75": float(np.percentile(peaks, 75)),
            "p90": float(np.percentile(peaks, 90)),
            "p99": float(np.percentile(peaks, 99)),
            "max": float(peaks.max()) if peaks.size else 0.0,
            "mean": float(peaks.mean()),
        }

    distributions = {k: clip_stats(v) for k, v in clip_scores.items()}
    for key, flat, hrs in (
        ("ls_clean_frames", flat_clean, hours_clean),
        ("ls_noisy_frames", flat_noisy, hours_noisy),
        ("ls_tv_frames", flat_tv, hours_tv),
    ):
        distributions[key] = {
            "frames": int(flat.size),
            "hours": float(hrs),
            "p50": float(np.percentile(flat, 50)),
            "p90": float(np.percentile(flat, 90)),
            "p99": float(np.percentile(flat, 99)),
            "p999": float(np.percentile(flat, 99.9)),
            "max": float(flat.max()),
        }

    roc_rows = []
    for thr in THRESHOLDS:
        def rate_peak(suite_key: str) -> float:
            arr = clip_scores[suite_key]
            return float(np.mean([1.0 if (s.size and s.max() >= thr) else 0.0 for s in arr]))

        def rate_policy(suite_key: str, consec: int = 2) -> float:
            rt = max(0.05, thr - 0.15)
            arr = clip_scores[suite_key]
            return float(np.mean([1.0 if len(simulate_activation_policy(s, thr, consec, thr, rt)) > 0 else 0.0 for s in arr]))

        rt = max(0.05, thr - 0.15)
        roc_rows.append({
            "threshold": thr,
            "pos_clean_peak": rate_peak("pos_clean"),
            "pos_snr10_peak": rate_peak("pos_snr10"),
            "pos_snr5_peak": rate_peak("pos_snr5"),
            "pos_snr0_peak": rate_peak("pos_snr0"),
            "pos_clean_2f": rate_policy("pos_clean", 2),
            "pos_snr5_2f": rate_policy("pos_snr5", 2),
            "adv_clean_2f": rate_policy("adv_clean", 2),
            "tv_clean_2f": rate_policy("tv_clean", 2),
            "tv_farfield_2f": rate_policy("tv_farfield", 2),
            "cmd36_2f": rate_policy("cmd36", 2),
            "fa_hr_clean_2f": _count_stream_activations(stream_clean, thr, 2, thr, rt) / hours_clean,
            "fa_hr_noisy_2f": _count_stream_activations(stream_noisy, thr, 2, thr, rt) / hours_noisy,
            "fa_hr_tv_2f": _count_stream_activations(stream_tv, thr, 2, thr, rt) / hours_tv,
        })

    cmd_tags = eval_cache["cmd36_tags"]
    cmd_top = sorted(
        [(cmd_tags[i], float(clip_scores["cmd36"][i].max())) for i in range(len(cmd_tags))],
        key=lambda x: -x[1],
    )[:10]

    tv_ff_tags = eval_cache["tv_farfield_tags"]
    tv_ff_top = sorted(
        [(tv_ff_tags[i], float(clip_scores["tv_farfield"][i].max())) for i in range(len(tv_ff_tags))],
        key=lambda x: -x[1],
    )[:10]

    return {
        "label": label,
        "model_path": str(model_path),
        "bytes": int(model_path.stat().st_size),
        "distributions": distributions,
        "roc": roc_rows,
        "cmd36_top10": cmd_top,
        "tv_farfield_top10": tv_ff_top,
        "_clip_scores": clip_scores,
        "_stream_clean": stream_clean,
        "_stream_noisy": stream_noisy,
        "_stream_tv": stream_tv,
    }


def evaluate_preset(
    scored: dict[str, Any],
    hours_clean: float,
    hours_noisy: float,
    hours_tv: float,
    name: str,
    threshold: float,
    consecutive_frames: int,
    peak_score: float,
    reset_threshold: float,
    instant_first_beat_score: float = float("inf"),
) -> dict[str, Any]:
    cs = scored["_clip_scores"]

    def count_hits(key: str) -> tuple[int, float]:
        hits = sum(
            1
            for s in cs[key]
            if len(
                simulate_activation_policy(
                    s,
                    threshold,
                    consecutive_frames,
                    peak_score,
                    reset_threshold,
                    instant_first_beat_score=instant_first_beat_score,
                )
            )
            > 0
        )
        return hits, hits / max(1, len(cs[key]))

    def beat1_rate(key: str) -> float:
        if not np.isfinite(instant_first_beat_score):
            return 0.0
        detected = 0
        beat1 = 0
        for s in cs[key]:
            acts_inst = simulate_activation_policy(
                s,
                threshold,
                consecutive_frames,
                peak_score,
                reset_threshold,
                instant_first_beat_score=instant_first_beat_score,
            )
            if not acts_inst:
                continue
            detected += 1
            idx = acts_inst[0]
            if float(s[idx]) >= instant_first_beat_score and (idx == 0 or float(s[idx - 1]) < threshold):
                beat1 += 1
        return beat1 / max(1, detected)

    _, pos_clean = count_hits("pos_clean")
    _, pos_snr10 = count_hits("pos_snr10")
    _, pos_snr5 = count_hits("pos_snr5")
    _, pos_snr0 = count_hits("pos_snr0")
    _, adv_clean_fp = count_hits("adv_clean")
    _, adv_noisy_fp = count_hits("adv_noisy")
    tv_clean_cnt, tv_clean_fp = count_hits("tv_clean")
    tv_ff_cnt, tv_ff_fp = count_hits("tv_farfield")
    cmd36_cnt, cmd36_fp = count_hits("cmd36")

    fa_clean = _count_stream_activations(
        scored["_stream_clean"], threshold, consecutive_frames, peak_score, reset_threshold, instant_first_beat_score
    )
    fa_noisy = _count_stream_activations(
        scored["_stream_noisy"], threshold, consecutive_frames, peak_score, reset_threshold, instant_first_beat_score
    )
    fa_tv = _count_stream_activations(
        scored["_stream_tv"], threshold, consecutive_frames, peak_score, reset_threshold, instant_first_beat_score
    )
    return {
        "preset": name,
        "threshold": threshold,
        "consecutiveFrames": consecutive_frames,
        "peakScore": peak_score,
        "resetThreshold": reset_threshold,
        "instantFirstBeatScore": instant_first_beat_score if np.isfinite(instant_first_beat_score) else None,
        "beat1_instant_rate_clean": beat1_rate("pos_clean"),
        "beat1_instant_rate_snr10": beat1_rate("pos_snr10"),
        "beat1_instant_rate_snr5": beat1_rate("pos_snr5"),
        "pos_clean": pos_clean,
        "pos_snr10": pos_snr10,
        "pos_snr5": pos_snr5,
        "pos_snr0": pos_snr0,
        "adv_clean_fp": adv_clean_fp,
        "adv_noisy_fp": adv_noisy_fp,
        "tv_clean_fp_count": tv_clean_cnt,
        "tv_clean_fp": tv_clean_fp,
        "tv_farfield_fp_count": tv_ff_cnt,
        "tv_farfield_fp": tv_ff_fp,
        "cmd36_fp_count": cmd36_cnt,
        "cmd36_fp": cmd36_fp,
        "fa_clean_count": fa_clean,
        "fa_hr_clean": fa_clean / hours_clean,
        "fa_noisy_count": fa_noisy,
        "fa_hr_noisy": fa_noisy / hours_noisy,
        "fa_tv_count": fa_tv,
        "fa_hr_tv": fa_tv / hours_tv,
    }


def _preset_table_lines(rows: list[dict[str, Any]], bold_name: bool = False) -> list[str]:
    out = [
        "| Preset | `thr / streak / peak / rst` | Pos Clean | Pos +10dB | Pos +5dB | Pos 0dB | Adv Cln FP | TV Cln FP | TV Far-Field FP | 36 Cmds FP | Clean FA/hr | Noisy FA/hr | TV-FF FA/hr |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for p in rows:
        nm = f"**{p['preset']}**" if bold_name else p["preset"]
        cfg = f"`{p['threshold']:.2f}f / {p['consecutiveFrames']} / {p['peakScore']:.2f}f / {p['resetThreshold']:.2f}f`"
        out.append(
            f"| {nm} | {cfg} "
            f"| `{100*p['pos_clean']:.1f}%` | `{100*p['pos_snr10']:.1f}%` | `{100*p['pos_snr5']:.1f}%` | `{100*p['pos_snr0']:.1f}%` "
            f"| `{100*p['adv_clean_fp']:.2f}%` | `{p['tv_clean_fp_count']} ({100*p['tv_clean_fp']:.2f}%)` "
            f"| `{p['tv_farfield_fp_count']} ({100*p['tv_farfield_fp']:.2f}%)` "
            f"| `{p['cmd36_fp_count']}/36` "
            f"| `{p['fa_hr_clean']:.2f}` ({p['fa_clean_count']}) "
            f"| `{p['fa_hr_noisy']:.2f}` ({p['fa_noisy_count']}) "
            f"| `{p['fa_hr_tv']:.2f}` ({p['fa_tv_count']}) |"
        )
    return out


def format_markdown_report(
    v2: dict[str, Any],
    v3: dict[str, Any],
    presets_v2: list[dict[str, Any]],
    presets_v3: list[dict[str, Any]],
    hours_clean: float,
    hours_noisy: float,
    hours_tv: float,
    stage2_md: str = "",
) -> str:
    lines: list[str] = []
    lines.append("# Hey Treddy v3 — Before (`v2` `41bd241`) vs After (`v3`) ROC & Far-Field TV FA/hr Evaluation Report")
    lines.append("")
    lines.append("All metrics below were measured apples-to-apples using the exact openWakeWord streaming feature pipeline")
    lines.append("(`int16` float scale `[-32768, 32767]`, `1280`-sample hop + `480`-sample left context -> `mel / 10 + 2` ->")
    lines.append("`76`-frame mel window -> `16`-frame `[1, 16, 96]` embedding window) matching Android's native `OnnxWakeWordDetector`.")
    lines.append("")
    lines.append("## Strictly Held-Out Evaluation Sets (Zero Overlap with Training)")
    lines.append(f"1. **Held-Out Unseen-Speaker Positives (`Hey Treddy` standalone + same-breath commands):** `{v3['distributions']['pos_clean']['count']}` clips per acoustic condition (6 unseen Kokoro voices + 24 unseen VCTK speakers + 4 unseen ARU speakers + unseen from-scratch `en_US-norman-medium`) at Clean, `+10 dB`, `+5 dB`, and `0 dB` treadmill + room RIR.")
    lines.append(f"2. **Held-Out Unseen-Speaker Adversarial Phonetic Near-Misses:** `{v3['distributions']['adv_clean']['count']}` clips, Clean & `+8 dB` noisy.")
    lines.append(f"3. **Held-Out Unseen-Speaker TV/Podcast Confuser Phrases:** `{v3['distributions']['tv_clean']['count']}` clips (including `\"expenses are entirely covered by my dividends\"`, `\"flying private everywhere\"`, `\"are they ready\"`, `\"eight thirty\"`, `\"already\"`, `\"entirely\"`, `\"hey ready\"`, `\"hate reading\"`, `\"trade\"`, `\"treadmill\"`, etc.), Clean & Far-Field TV (`-24 dBFS` RIR + `250–4200 Hz` bandpass).")
    lines.append(f"4. **Gemini-TTS Treadmill Command Fixtures (`python/tests/voice_audio/*.pcm`, 24 kHz -> 16 kHz):** `{v3['distributions']['cmd36']['count']}` resampled non-wake command fixtures.")
    lines.append(f"5. **Multi-Hour Real Human Speech Negative Streams (`LibriSpeech test-clean + test-other`, CC BY 4.0):** **`{hours_clean:.2f} h`** Clean + **`{hours_noisy:.2f} h`** Treadmill-Noisy + **`{hours_tv:.2f} h`** Far-Field TV (`-24 dBFS` RIR `RT60=0.35–0.75 s` + `250–4200 Hz` bandpass) = **`{hours_clean + hours_noisy + hours_tv:.2f} hours`** total (73 unseen speakers, zero cross-chunk windows).")
    lines.append("")

    # Mandatory Gate Summary
    bal3 = next(p for p in presets_v3 if p["preset"] == "BALANCED")
    gates = [
        ("Pos Clean Recall >= 96.0%", bal3["pos_clean"] >= 0.96, f"{100*bal3['pos_clean']:.1f}%"),
        ("Pos +10 dB Recall >= 88.0%", bal3["pos_snr10"] >= 0.88, f"{100*bal3['pos_snr10']:.1f}%"),
        ("Pos +5 dB Recall >= 80.0%", bal3["pos_snr5"] >= 0.80, f"{100*bal3['pos_snr5']:.1f}%"),
        ("36 Gemini-TTS Cmds FP == 0/36", bal3["cmd36_fp_count"] == 0, f"{bal3['cmd36_fp_count']}/36"),
        ("Held-out TV-Confuser Clean FP == 0", bal3["tv_clean_fp_count"] == 0, f"{bal3['tv_clean_fp_count']}"),
        ("Held-out TV-Confuser Far-Field FP == 0", bal3["tv_farfield_fp_count"] == 0, f"{bal3['tv_farfield_fp_count']}"),
        ("LibriSpeech Clean FA/hr <= 0.05", bal3["fa_hr_clean"] <= 0.05, f"{bal3['fa_hr_clean']:.2f} ({bal3['fa_clean_count']})"),
        ("LibriSpeech Treadmill FA/hr <= 0.05", bal3["fa_hr_noisy"] <= 0.05, f"{bal3['fa_hr_noisy']:.2f} ({bal3['fa_noisy_count']})"),
        ("LibriSpeech TV-Far-Field FA/hr <= 0.05", bal3["fa_hr_tv"] <= 0.05, f"{bal3['fa_hr_tv']:.2f} ({bal3['fa_tv_count']})"),
    ]
    lines.append("## Mandatory `v3` Acceptance Gates at `BALANCED` (`0.82f / 2 / 0.92f / 0.38f`)")
    lines.append("")
    lines.append("| Gate | Observed `v3` | Status |")
    lines.append("|---|---:|---|")
    for name, ok, val in gates:
        lines.append(f"| {name} | `{val}` | **{'PASS' if ok else 'FAIL'}** |")
    lines.append("")

    lines.append("## Score Separation Margin (`v2` `41bd241` vs `v3`)")
    lines.append("")
    lines.append("| Suite | `v2` p50 | `v2` p99 | `v3` p50 | `v3` p99 | `v3` Max |")
    lines.append("|---|---:|---:|---:|---:|---:|")
    for key, label in [
        ("pos_clean", "Held-out Positives (Clean)"),
        ("pos_snr10", "Held-out Positives (+10 dB Treadmill)"),
        ("pos_snr5", "Held-out Positives (+5 dB Treadmill)"),
        ("pos_snr0", "Held-out Positives (0 dB Treadmill)"),
        ("adv_clean", "Held-out Adversarial Near-Misses (Clean)"),
        ("tv_clean", "Held-out TV Confusers (Clean)"),
        ("tv_farfield", "Held-out TV Confusers (Far-Field -24 dB)"),
        ("cmd36", "36 Gemini-TTS Command Fixtures (24->16 kHz)"),
        ("ls_clean_frames", f"LibriSpeech Test Clean ({hours_clean:.2f}h)"),
        ("ls_noisy_frames", f"LibriSpeech Test + Treadmill ({hours_noisy:.2f}h)"),
        ("ls_tv_frames", f"LibriSpeech Test Far-Field TV ({hours_tv:.2f}h)"),
    ]:
        d2 = v2["distributions"][key]
        d3 = v3["distributions"][key]
        lines.append(f"| {label} | `{d2['p50']:.4f}` | `{d2['p99']:.4f}` | **`{d3['p50']:.4f}`** | **`{d3['p99']:.4f}`** | `{d3['max']:.4f}` |")
    lines.append("")

    lines.append("## Preset Comparison Under Shipped `WakeWordActivationPolicy.kt` Presets (`41bd241`)")
    lines.append("")
    lines.append(f"### AFTER: `hey_treddy.onnx` v3 (`{v3['bytes']/1024:.1f} KB`)")
    lines.append("")
    lines.extend(_preset_table_lines(presets_v3, bold_name=True))
    lines.append("")
    lines.append(f"### BEFORE: `hey_treddy.onnx` v2 (`41bd241`, `{v2['bytes']/1024:.1f} KB`)")
    lines.append("")
    lines.extend(_preset_table_lines(presets_v2, bold_name=False))
    lines.append("")

    for title, data in [(f"AFTER: `hey_treddy.onnx` v3 (`{v3['bytes']/1024:.1f} KB`)", v3), (f"BEFORE: `hey_treddy.onnx` v2 (`{v2['bytes']/1024:.1f} KB`)", v2)]:
        lines.append(f"## ROC Sweep — {title}")
        lines.append("")
        lines.append("| Thr | Pos Clean (pk/2f) | Pos +10dB | Pos +5dB (pk/2f) | Pos 0dB | Adv Cln (2f) | TV Cln (2f) | TV FF (2f) | 36 Cmds (2f) | Clean FA/hr | Noisy FA/hr | TV-FF FA/hr |")
        lines.append("|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for r in data["roc"]:
            lines.append(
                f"| `{r['threshold']:.2f}` "
                f"| `{100*r['pos_clean_peak']:.1f}%`/`{100*r['pos_clean_2f']:.1f}%` "
                f"| `{100*r['pos_snr10_peak']:.1f}%` "
                f"| `{100*r['pos_snr5_peak']:.1f}%`/`{100*r['pos_snr5_2f']:.1f}%` "
                f"| `{100*r['pos_snr0_peak']:.1f}%` "
                f"| `{100*r['adv_clean_2f']:.2f}%` "
                f"| `{100*r['tv_clean_2f']:.2f}%` "
                f"| `{100*r['tv_farfield_2f']:.2f}%` "
                f"| `{100*r['cmd36_2f']:.1f}%` "
                f"| `{r['fa_hr_clean_2f']:.2f}` "
                f"| `{r['fa_hr_noisy_2f']:.2f}` "
                f"| `{r['fa_hr_tv_2f']:.2f}` |"
            )
        lines.append("")

    lines.append("## Top-5 Highest-Scoring Held-Out Far-Field TV Confusers & Gemini-TTS Fixtures")
    lines.append("")
    lines.append("| Rank | `v3` Top Far-Field TV Confuser | `v3` Top Gemini-TTS Fixture |")
    lines.append("|---:|---|---|")
    for i in range(5):
        t3 = v3["tv_farfield_top10"][i]
        c3 = v3["cmd36_top10"][i]
        lines.append(f"| {i+1} | `{t3[0]}` (`{t3[1]:.4f}`) | `{c3[0]}` (`{c3[1]:.4f}`) |")
    lines.append("")

    if stage2_md:
        lines.append(stage2_md.strip())
        lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate BEFORE (v2 41bd241) vs AFTER (v3) Hey Treddy ONNX models.")
    parser.add_argument("--work-dir", type=Path, default=Path("/tmp/hey-treddy-train"))
    parser.add_argument("--assets-dir", type=Path, default=Path("kotlin/app/src/main/assets"))
    parser.add_argument("--v2-baseline", type=Path, default=None)
    parser.add_argument("--v3-model", type=Path, default=Path("kotlin/app/src/main/assets/hey_treddy.onnx"))
    parser.add_argument("--report-out", type=Path, default=Path("tools/wake_word/EVAL_REPORT.md"))
    parser.add_argument("--json-out", type=Path, default=Path("/tmp/hey-treddy-train/eval/eval_results_v3.json"))
    parser.add_argument("--stage2-md", type=Path, default=None, help="Optional Stage-2 zipformer study markdown to append")
    args = parser.parse_args()

    if args.v2_baseline is None:
        v2_path = args.work_dir / "models" / "hey_treddy_v2_41bd241.onnx"
        v2_path.parent.mkdir(parents=True, exist_ok=True)
        blob = subprocess.check_output(["git", "show", "41bd241:kotlin/app/src/main/assets/hey_treddy.onnx"])
        v2_path.write_bytes(blob)
    else:
        v2_path = args.v2_baseline

    eval_cache = precompute_eval_windows(args.work_dir, args.assets_dir)
    feat_dir = args.work_dir / "features"
    ls_clean_streams = load_streams_npz(feat_dir / "eval_librispeech_test_clean_streams.npz")
    ls_noisy_streams = load_streams_npz(feat_dir / "eval_librispeech_test_noisy_streams.npz")
    ls_tv_streams = load_streams_npz(feat_dir / "eval_librispeech_test_tv_streams.npz")
    ls_meta = json.loads((feat_dir / "eval_librispeech_meta.json").read_text())
    hours_clean = float(ls_meta["hours_clean"])
    hours_noisy = float(ls_meta["hours_noisy"])
    hours_tv = float(ls_meta["hours_tv"])

    v2_res = score_model_all(v2_path, eval_cache, ls_clean_streams, ls_noisy_streams, ls_tv_streams, hours_clean, hours_noisy, hours_tv, "v2 (41bd241)")
    v3_res = score_model_all(args.v3_model, eval_cache, ls_clean_streams, ls_noisy_streams, ls_tv_streams, hours_clean, hours_noisy, hours_tv, "v3")

    presets_v2 = [evaluate_preset(v2_res, hours_clean, hours_noisy, hours_tv, *c) for c in SHIPPED_PRESETS]
    presets_v3 = [evaluate_preset(v3_res, hours_clean, hours_noisy, hours_tv, *c) for c in SHIPPED_PRESETS]

    stage2_text = args.stage2_md.read_text() if (args.stage2_md and args.stage2_md.exists()) else ""
    md = format_markdown_report(v2_res, v3_res, presets_v2, presets_v3, hours_clean, hours_noisy, hours_tv, stage2_md=stage2_text)
    args.report_out.parent.mkdir(parents=True, exist_ok=True)
    args.report_out.write_text(md)
    print(f"\nWrote v3 ROC report -> {args.report_out}\n")
    print(md)

    def strip_private(d: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in d.items() if not k.startswith("_")}

    args.json_out.parent.mkdir(parents=True, exist_ok=True)
    args.json_out.write_text(
        json.dumps(
            {
                "v2": strip_private(v2_res),
                "v3": strip_private(v3_res),
                "presets_v2": presets_v2,
                "presets_v3": presets_v3,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
