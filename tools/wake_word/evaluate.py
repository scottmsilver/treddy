"""Apples-to-apples BEFORE (v1) vs AFTER (v2) ROC & FA/hr evaluation suite.

Evaluates both models on the EXACT same openWakeWord streaming feature pipeline across
all 4 strictly held-out evaluation sets:
  1. Held-out unseen-speaker positives (Clean, +10 dB, +5 dB, 0 dB treadmill + room RIR)
  2. Held-out unseen-speaker adversarial phonetic near-misses (Clean & +8 dB noisy)
  3. All 36 python/tests/voice_audio/*.pcm Gemini-TTS treadmill command fixtures (24 kHz -> 16 kHz)
  4. Multi-hour strictly held-out LibriSpeech test-clean + test-other streams (Clean & +Treadmill noise,
     boundary-preserved with zero cross-chunk 16-frame windows) measuring true FA/hr!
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

THRESHOLDS = [0.30, 0.40, 0.50, 0.60, 0.70, 0.75, 0.80, 0.85, 0.90, 0.95]
VOICE_AUDIO_SAMPLE_RATE = 24_000  # python/tests/generate_voice_audio.py writes 24 kHz PCM16!


def _save_ragged_windows(path: Path, suites: dict[str, tuple[list[str], list[np.ndarray]]]) -> None:
    """Save variable-length (N_i, 16, 96) float16 window arrays without object/pickle."""
    payload: dict[str, np.ndarray] = {}
    for name, (tags, wins_list) in suites.items():
        offsets = np.zeros(len(wins_list) + 1, dtype=np.int64)
        for i, w in enumerate(wins_list):
            offsets[i + 1] = offsets[i] + w.shape[0]
        flat = np.concatenate(wins_list, axis=0).astype(np.float16) if wins_list else np.empty((0, 16, 96), dtype=np.float16)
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


SUITE_NAMES = ("pos_clean", "pos_snr10", "pos_snr5", "pos_snr0", "adv_clean", "adv_noisy", "cmd36")


def precompute_eval_windows(work_dir: Path, assets_dir: Path) -> dict[str, Any]:
    eval_dir = work_dir / "eval"
    cache_path = eval_dir / "eval_windows_cache_v2.npz"
    if cache_path.exists():
        print(f"Loaded cached eval windows: {cache_path}")
        return _load_ragged_windows(cache_path, SUITE_NAMES)

    print("Extracting streaming windows for held-out eval suites (GPU accelerated)...")
    t0 = time.time()
    ext = StreamingFeatureExtractor(assets_dir=assets_dir, intra_threads=2, use_cuda=True)
    suites_data: dict[str, tuple[list[str], list[np.ndarray]]] = {}

    for suite in ("pos_clean", "pos_snr10", "pos_snr5", "pos_snr0", "adv_clean", "adv_noisy"):
        tags, clips = load_clips_npz(eval_dir / f"{suite}.npz")
        wins_list = []
        for wav in clips:
            embs = ext.extract_embeddings(float_to_int16(wav), pad_end=True)
            wins_list.append(ext.embeddings_to_windows(embs, prepend_silence=True).astype(np.float16))
        suites_data[suite] = (tags, wins_list)

    # All 36 Gemini-TTS treadmill command fixtures (24 kHz PCM16 -> properly resampled to 16 kHz!)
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
    print(f"Cached eval windows in {time.time()-t0:.1f}s -> {cache_path}")
    return _load_ragged_windows(cache_path, SUITE_NAMES)


def _score_streams(scorer: WakeWordScorer, streams: list[np.ndarray]) -> list[np.ndarray]:
    """Score each 60 s embedding stream independently (ZERO cross-boundary 16-frame windows)."""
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
) -> int:
    return sum(
        len(simulate_activation_policy(sc, threshold, consecutive_frames, peak_score, reset_threshold))
        for sc in stream_scores
    )


def score_model_all(
    model_path: Path,
    eval_cache: dict[str, Any],
    ls_clean_streams: list[np.ndarray],
    ls_noisy_streams: list[np.ndarray],
    hours_clean: float,
    hours_noisy: float,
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
    flat_clean = np.concatenate(stream_clean)
    flat_noisy = np.concatenate(stream_noisy)
    print(f"  Scored all suites + {hours_clean + hours_noisy:.2f}h streams in {time.time()-t0:.1f}s")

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
            "mean": float(peaks.mean()),
        }

    distributions = {k: clip_stats(v) for k, v in clip_scores.items()}
    distributions["ls_clean_frames"] = {
        "frames": int(flat_clean.size),
        "hours": float(hours_clean),
        "p50": float(np.percentile(flat_clean, 50)),
        "p90": float(np.percentile(flat_clean, 90)),
        "p99": float(np.percentile(flat_clean, 99)),
        "p999": float(np.percentile(flat_clean, 99.9)),
        "max": float(flat_clean.max()),
    }
    distributions["ls_noisy_frames"] = {
        "frames": int(flat_noisy.size),
        "hours": float(hours_noisy),
        "p50": float(np.percentile(flat_noisy, 50)),
        "p90": float(np.percentile(flat_noisy, 90)),
        "p99": float(np.percentile(flat_noisy, 99)),
        "p999": float(np.percentile(flat_noisy, 99.9)),
        "max": float(flat_noisy.max()),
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
        fa_clean_1f = _count_stream_activations(stream_clean, thr, 1, thr, rt) / hours_clean
        fa_clean_2f = _count_stream_activations(stream_clean, thr, 2, thr, rt) / hours_clean
        fa_noisy_2f = _count_stream_activations(stream_noisy, thr, 2, thr, rt) / hours_noisy

        roc_rows.append({
            "threshold": thr,
            "pos_clean_peak": rate_peak("pos_clean"),
            "pos_snr10_peak": rate_peak("pos_snr10"),
            "pos_snr5_peak": rate_peak("pos_snr5"),
            "pos_snr0_peak": rate_peak("pos_snr0"),
            "pos_clean_2f": rate_policy("pos_clean", 2),
            "pos_snr5_2f": rate_policy("pos_snr5", 2),
            "adv_clean_peak": rate_peak("adv_clean"),
            "adv_noisy_peak": rate_peak("adv_noisy"),
            "adv_clean_2f": rate_policy("adv_clean", 2),
            "cmd36_peak": rate_peak("cmd36"),
            "cmd36_2f": rate_policy("cmd36", 2),
            "fa_hr_clean_1f": fa_clean_1f,
            "fa_hr_clean_2f": fa_clean_2f,
            "fa_hr_noisy_2f": fa_noisy_2f,
        })

    cmd_tags = eval_cache["cmd36_tags"]
    cmd_top = sorted(
        [(cmd_tags[i], float(clip_scores["cmd36"][i].max())) for i in range(len(cmd_tags))],
        key=lambda x: -x[1],
    )[:10]

    adv_tags = eval_cache["adv_clean_tags"]
    adv_top = sorted(
        [(adv_tags[i], float(clip_scores["adv_clean"][i].max())) for i in range(len(adv_tags))],
        key=lambda x: -x[1],
    )[:10]

    return {
        "label": label,
        "model_path": str(model_path),
        "bytes": int(model_path.stat().st_size),
        "distributions": distributions,
        "roc": roc_rows,
        "cmd36_top10": cmd_top,
        "adv_clean_top10": adv_top,
        "_clip_scores": clip_scores,
        "_stream_clean": stream_clean,
        "_stream_noisy": stream_noisy,
    }


def evaluate_preset(
    scored: dict[str, Any],
    hours_clean: float,
    hours_noisy: float,
    name: str,
    threshold: float,
    consecutive_frames: int,
    peak_score: float,
    reset_threshold: float,
) -> dict[str, Any]:
    cs = scored["_clip_scores"]

    def rate(key: str) -> float:
        return float(
            np.mean(
                [
                    1.0 if len(simulate_activation_policy(s, threshold, consecutive_frames, peak_score, reset_threshold)) > 0 else 0.0
                    for s in cs[key]
                ]
            )
        )

    fa_clean = _count_stream_activations(scored["_stream_clean"], threshold, consecutive_frames, peak_score, reset_threshold)
    fa_noisy = _count_stream_activations(scored["_stream_noisy"], threshold, consecutive_frames, peak_score, reset_threshold)
    return {
        "preset": name,
        "threshold": threshold,
        "consecutiveFrames": consecutive_frames,
        "peakScore": peak_score,
        "resetThreshold": reset_threshold,
        "pos_clean": rate("pos_clean"),
        "pos_snr10": rate("pos_snr10"),
        "pos_snr5": rate("pos_snr5"),
        "pos_snr0": rate("pos_snr0"),
        "adv_clean_fp": rate("adv_clean"),
        "adv_noisy_fp": rate("adv_noisy"),
        "cmd36_fp": rate("cmd36"),
        "cmd36_fp_count": int(round(rate("cmd36") * len(cs["cmd36"]))),
        "fa_clean_count": fa_clean,
        "fa_hr_clean": fa_clean / hours_clean,
        "fa_noisy_count": fa_noisy,
        "fa_hr_noisy": fa_noisy / hours_noisy,
    }


def _preset_table_lines(rows: list[dict[str, Any]], bold_name: bool = False) -> list[str]:
    out = [
        "| Preset | `threshold` | `consecutiveFrames` | `peakScore` | `resetThreshold` | Pos Clean | Pos +10dB | Pos +5dB | Pos 0dB | Adv Clean FP | Adv Noisy FP | 36 Cmds FP | Clean FA/hr | Noisy FA/hr |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for p in rows:
        nm = f"**{p['preset']}**" if bold_name else p["preset"]
        out.append(
            f"| {nm} | `{p['threshold']:.2f}f` | `{p['consecutiveFrames']}` | `{p['peakScore']:.2f}f` | `{p['resetThreshold']:.2f}f` "
            f"| `{100*p['pos_clean']:.1f}%` | `{100*p['pos_snr10']:.1f}%` | `{100*p['pos_snr5']:.1f}%` | `{100*p['pos_snr0']:.1f}%` "
            f"| `{100*p['adv_clean_fp']:.2f}%` | `{100*p['adv_noisy_fp']:.2f}%` | `{p['cmd36_fp_count']}/36 ({100*p['cmd36_fp']:.1f}%)` "
            f"| `{p['fa_hr_clean']:.2f}` ({p['fa_clean_count']}) | `{p['fa_hr_noisy']:.2f}` ({p['fa_noisy_count']}) |"
        )
    return out


def format_markdown_report(
    v1: dict[str, Any],
    v2: dict[str, Any],
    presets_v1_shipped: list[dict[str, Any]],
    presets_v2_shipped: list[dict[str, Any]],
    presets_v2_recommended: list[dict[str, Any]],
    hours_clean: float,
    hours_noisy: float,
) -> str:
    lines: list[str] = []
    lines.append("# Hey Treddy v2 — Before vs After ROC & FA/hr Evaluation Report")
    lines.append("")
    lines.append("All metrics below were measured apples-to-apples using the exact openWakeWord streaming feature pipeline")
    lines.append("(`int16` float scale `[-32768, 32767]`, `1280`-sample hop + `480`-sample left context -> `mel / 10 + 2` ->")
    lines.append("`76`-frame mel window -> `16`-frame `[1, 16, 96]` embedding window) matching the Android native `OnnxWakeWordDetector`.")
    lines.append("")
    lines.append("## Strictly Held-Out Evaluation Sets (Zero Overlap with Training)")
    lines.append(f"1. **Held-Out Unseen-Speaker Positives (`Hey Treddy` standalone + same-breath commands):** `{v2['distributions']['pos_clean']['count']}` clips per acoustic condition (6 unseen Kokoro voices + 24 unseen VCTK speakers + 4 unseen ARU speakers + unseen from-scratch `en_US-norman-medium`) evaluated at Clean, `+10 dB`, `+5 dB`, and `0 dB` treadmill + room RIR.")
    lines.append(f"2. **Held-Out Unseen-Speaker Adversarial Phonetic Near-Misses:** `{v2['distributions']['adv_clean']['count']}` clips (`hey ready`, `hey teddy`, `hey freddy`, `hey eddie`, `hey buddy`, `treadmill`, `ready`, `steady`, `already`, `thirty`, `twenty`, `heavy`, `tricky`, `pretty`, etc.), Clean & `+8 dB` noisy.")
    lines.append(f"3. **Gemini-TTS Treadmill Command Fixtures (`python/tests/voice_audio/*.pcm`, 24 kHz -> 16 kHz):** `{v2['distributions']['cmd36']['count']}` non-wake command fixtures properly resampled from 24 kHz to 16 kHz.")
    lines.append(f"4. **Multi-Hour Real Human Speech Negative Streams (`LibriSpeech test-clean + test-other`, CC BY 4.0):** **`{hours_clean:.2f}` hours** clean + **`{hours_noisy:.2f}` hours** with treadmill noise overlay (`{hours_clean + hours_noisy:.2f}` hours total, 73 unseen human speakers, scored per 60 s stream with zero cross-boundary windows) measuring true **False Accepts per Hour (FA/hr)**.")
    lines.append("")

    lines.append("## Score Separation Margin (BEFORE `v1` vs AFTER `v2`)")
    lines.append("")
    lines.append("| Suite | `v1` Median (p50) | `v1` p99 | `v2` Median (p50) | `v2` p99 |")
    lines.append("|---|---:|---:|---:|---:|")
    for key, label in [
        ("pos_clean", "Held-out Positives (Clean)"),
        ("pos_snr10", "Held-out Positives (+10 dB Treadmill)"),
        ("pos_snr5", "Held-out Positives (+5 dB Treadmill)"),
        ("pos_snr0", "Held-out Positives (0 dB Treadmill)"),
        ("adv_clean", "Held-out Adversarial Near-Misses (Clean)"),
        ("adv_noisy", "Held-out Adversarial Near-Misses (+8 dB)"),
        ("cmd36", "36 Gemini-TTS Command Fixtures (24 kHz -> 16 kHz)"),
        ("ls_clean_frames", f"LibriSpeech Test Clean ({hours_clean:.2f}h frames)"),
        ("ls_noisy_frames", f"LibriSpeech Test + Treadmill ({hours_noisy:.2f}h frames)"),
    ]:
        d1 = v1["distributions"][key]
        d2 = v2["distributions"][key]
        lines.append(f"| {label} | `{d1['p50']:.4f}` | `{d1['p99']:.4f}` | **`{d2['p50']:.4f}`** | **`{d2['p99']:.4f}`** |")
    lines.append("")

    for title, data in [("BEFORE: `hey_treddy.onnx` v1 (`30d1968`)", v1), ("AFTER: `hey_treddy.onnx` v2", v2)]:
        lines.append(f"## ROC Table — {title} (`{data['bytes']/1024:.1f} KB`)")
        lines.append("")
        lines.append("| Thr | Pos Clean (peak / 2f) | Pos +10dB (peak) | Pos +5dB (peak / 2f) | Pos 0dB (peak) | Adv Clean FP (peak / 2f) | Adv Noisy FP (peak) | 36 Cmds FP (peak / 2f) | Val Clean FA/hr (2f) | Val Noisy FA/hr (2f) |")
        lines.append("|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for r in data["roc"]:
            lines.append(
                f"| `{r['threshold']:.2f}` "
                f"| `{100*r['pos_clean_peak']:.1f}%` / `{100*r['pos_clean_2f']:.1f}%` "
                f"| `{100*r['pos_snr10_peak']:.1f}%` "
                f"| `{100*r['pos_snr5_peak']:.1f}%` / `{100*r['pos_snr5_2f']:.1f}%` "
                f"| `{100*r['pos_snr0_peak']:.1f}%` "
                f"| `{100*r['adv_clean_peak']:.1f}%` / `{100*r['adv_clean_2f']:.1f}%` "
                f"| `{100*r['adv_noisy_peak']:.1f}%` "
                f"| `{100*r['cmd36_peak']:.1f}%` / `{100*r['cmd36_2f']:.1f}%` "
                f"| `{r['fa_hr_clean_2f']:.2f}` "
                f"| `{r['fa_hr_noisy_2f']:.2f}` |"
            )
        lines.append("")

    lines.append("## Calibrated `WakeWordSensitivity` Presets (`WakeWordActivationPolicy`)")
    lines.append("")
    lines.append("### Recommended `v2` Presets for `WakeWordActivationPolicy.kt`")
    lines.append("")
    lines.extend(_preset_table_lines(presets_v2_recommended, bold_name=True))
    lines.append("")
    lines.append("### `v2` Drop-In Compatibility Under Current Shipped Presets (`30d1968`)")
    lines.append("")
    lines.extend(_preset_table_lines(presets_v2_shipped, bold_name=False))
    lines.append("")
    lines.append("### Baseline `v1` (`30d1968`) Under Current Shipped Presets")
    lines.append("")
    lines.extend(_preset_table_lines(presets_v1_shipped, bold_name=False))
    lines.append("")

    lines.append("## Top-5 Highest-Scoring Gemini-TTS Command Fixtures (`python/tests/voice_audio/*.pcm`, 24 kHz -> 16 kHz)")
    lines.append("")
    lines.append("| Rank | `v1` Fixture & Peak Score | `v2` Fixture & Peak Score |")
    lines.append("|---:|---|---|")
    for i in range(5):
        c1 = v1["cmd36_top10"][i]
        c2 = v2["cmd36_top10"][i]
        lines.append(f"| {i+1} | `{c1[0]}` (`{c1[1]:.4f}`) | `{c2[0]}` (`{c2[1]:.4f}`) |")
    lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate BEFORE (v1) vs AFTER (v2) Hey Treddy ONNX models.")
    parser.add_argument("--work-dir", type=Path, default=Path("/tmp/hey-treddy-train"))
    parser.add_argument("--assets-dir", type=Path, default=Path("kotlin/app/src/main/assets"))
    parser.add_argument("--v1-model", type=Path, default=None)
    parser.add_argument("--v2-model", type=Path, default=Path("/tmp/hey-treddy-train/models/hey_treddy_v2.onnx"))
    parser.add_argument("--report-out", type=Path, default=Path("tools/wake_word/EVAL_REPORT.md"))
    parser.add_argument("--json-out", type=Path, default=Path("/tmp/hey-treddy-train/eval/eval_results.json"))
    args = parser.parse_args()

    if args.v1_model is None:
        v1_path = args.work_dir / "models" / "hey_treddy_v1_30d1968.onnx"
        v1_path.parent.mkdir(parents=True, exist_ok=True)
        blob = subprocess.check_output(["git", "show", "30d1968:kotlin/app/src/main/assets/hey_treddy.onnx"])
        v1_path.write_bytes(blob)
    else:
        v1_path = args.v1_model

    eval_cache = precompute_eval_windows(args.work_dir, args.assets_dir)
    feat_dir = args.work_dir / "features"
    ls_clean_streams = load_streams_npz(feat_dir / "eval_librispeech_test_clean_streams.npz")
    ls_noisy_streams = load_streams_npz(feat_dir / "eval_librispeech_test_noisy_streams.npz")
    ls_meta = json.loads((feat_dir / "eval_librispeech_meta.json").read_text())
    hours_clean = float(ls_meta["hours_clean"])
    hours_noisy = float(ls_meta["hours_noisy"])

    v1_res = score_model_all(v1_path, eval_cache, ls_clean_streams, ls_noisy_streams, hours_clean, hours_noisy, "v1 (30d1968)")
    v2_res = score_model_all(args.v2_model, eval_cache, ls_clean_streams, ls_noisy_streams, hours_clean, hours_noisy, "v2")

    shipped_cfg = [
        ("LOW", 0.78, 3, 0.86, 0.65),
        ("BALANCED", 0.77, 2, 0.84, 0.62),
        ("HIGH", 0.72, 2, 0.80, 0.58),
    ]
    rec_cfg = [
        ("LOW", 0.85, 3, 0.92, 0.45),
        ("BALANCED", 0.78, 2, 0.88, 0.38),
        ("HIGH", 0.65, 2, 0.78, 0.30),
    ]

    presets_v1_shipped = [evaluate_preset(v1_res, hours_clean, hours_noisy, *c) for c in shipped_cfg]
    presets_v2_shipped = [evaluate_preset(v2_res, hours_clean, hours_noisy, *c) for c in shipped_cfg]
    presets_v2_rec = [evaluate_preset(v2_res, hours_clean, hours_noisy, *c) for c in rec_cfg]

    md = format_markdown_report(
        v1_res, v2_res, presets_v1_shipped, presets_v2_shipped, presets_v2_rec, hours_clean, hours_noisy
    )
    args.report_out.parent.mkdir(parents=True, exist_ok=True)
    args.report_out.write_text(md)
    print(f"\nWrote ROC report -> {args.report_out}\n")
    print(md)

    def strip_private(d: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in d.items() if not k.startswith("_")}

    args.json_out.parent.mkdir(parents=True, exist_ok=True)
    args.json_out.write_text(
        json.dumps(
            {
                "v1": strip_private(v1_res),
                "v2": strip_private(v2_res),
                "presets_v1_shipped": presets_v1_shipped,
                "presets_v2_shipped": presets_v2_shipped,
                "presets_v2_recommended": presets_v2_rec,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
