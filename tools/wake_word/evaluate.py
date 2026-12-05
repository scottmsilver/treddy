"""Apples-to-apples BEFORE (v1) vs AFTER (v2) ROC & FA/hr evaluation suite.

Evaluates both models on the EXACT same openWakeWord streaming feature pipeline across
all 4 strictly held-out evaluation sets:
  1. Held-out unseen-speaker positives (Clean, +10 dB, +5 dB, 0 dB treadmill + room RIR)
  2. Held-out unseen-speaker adversarial phonetic near-misses (Clean & Noisy)
  3. All 36 python/tests/voice_audio/*.pcm real non-wake treadmill command clips
  4. 10.5 hours of strictly held-out LibriSpeech test-clean + test-other (Clean & +Treadmill noise)
     measuring true False Accepts per Hour (FA/hr) with WakeWordActivationPolicy!
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import subprocess
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np

from tools.wake_word.acoustics import float_to_int16
from tools.wake_word.datasets import load_clips_npz
from tools.wake_word.features import (
    EMBEDDING_WINDOW_FRAMES,
    HOP_SAMPLES,
    StreamingFeatureExtractor,
    WakeWordScorer,
    simulate_activation_policy,
)

THRESHOLDS = [0.30, 0.40, 0.50, 0.60, 0.70, 0.75, 0.80, 0.85, 0.90, 0.95]


def _extract_suite_embeddings_worker(args: tuple[list[np.ndarray], str]) -> list[np.ndarray]:
    clips, assets_dir = args
    ext = StreamingFeatureExtractor(assets_dir=assets_dir, intra_threads=1)
    out = []
    for wav in clips:
        embs = ext.extract_embeddings(float_to_int16(wav), pad_end=True)
        out.append(ext.embeddings_to_windows(embs, prepend_silence=True).astype(np.float16))
    return out


def precompute_eval_windows(work_dir: Path, assets_dir: Path, workers: int) -> dict[str, Any]:
    """Extract and cache streaming [N, 16, 96] windows for all held-out eval clip suites."""
    eval_dir = work_dir / "eval"
    cache_path = eval_dir / "eval_windows_cache.npz"
    if cache_path.exists():
        print(f"Loaded cached eval windows: {cache_path}")
        d = np.load(cache_path, allow_pickle=True)
        return {k: d[k].tolist() if d[k].dtype == object else d[k] for k in d.files}

    print("Extracting streaming windows for held-out eval suites (GPU accelerated)...")
    t0 = time.time()
    ext = StreamingFeatureExtractor(assets_dir=assets_dir, intra_threads=2, use_cuda=True)
    cache: dict[str, Any] = {}

    for suite in ("pos_clean", "pos_snr10", "pos_snr5", "pos_snr0", "adv_clean", "adv_noisy"):
        tags, clips = load_clips_npz(eval_dir / f"{suite}.npz")
        wins_list = []
        for wav in clips:
            embs = ext.extract_embeddings(float_to_int16(wav), pad_end=True)
            wins_list.append(ext.embeddings_to_windows(embs, prepend_silence=True).astype(np.float16))
        cache[f"{suite}_wins"] = np.array(wins_list, dtype=object)
        cache[f"{suite}_tags"] = np.array(tags, dtype=object)

    # All 36 repo command clips (python/tests/voice_audio/*.pcm)
    cmd_files = sorted(glob.glob("python/tests/voice_audio/*.pcm"))
    cmd_wins = []
    cmd_names = []
    for f in cmd_files:
        pcm = np.fromfile(f, dtype=np.int16)
        embs = ext.extract_embeddings(pcm, pad_end=True)
        cmd_wins.append(ext.embeddings_to_windows(embs, prepend_silence=True).astype(np.float16))
        cmd_names.append(os.path.basename(f))
    cache["cmd36_wins"] = np.array(cmd_wins, dtype=object)
    cache["cmd36_tags"] = np.array(cmd_names, dtype=object)

    np.savez(cache_path, **cache)
    print(f"Cached eval windows in {time.time()-t0:.1f}s -> {cache_path}")
    return {k: v.tolist() if isinstance(v, np.ndarray) and v.dtype == object else v for k, v in cache.items()}


def score_model_all(
    model_path: Path,
    eval_cache: dict[str, Any],
    ls_clean_embs: np.ndarray,
    ls_noisy_embs: np.ndarray,
    ls_hours: float,
    label: str,
) -> dict[str, Any]:
    print(f"\nScoring {label}: {model_path} ({model_path.stat().st_size / 1024:.1f} KB)...")
    t0 = time.time()
    scorer = WakeWordScorer(model_path, intra_threads=4)

    clip_scores: dict[str, list[np.ndarray]] = {}
    for suite in ("pos_clean", "pos_snr10", "pos_snr5", "pos_snr0", "adv_clean", "adv_noisy", "cmd36"):
        wins_list = eval_cache[f"{suite}_wins"]
        clip_scores[suite] = [scorer.score_windows(w.astype(np.float32)) for w in wins_list]

    # Score continuous 10.5-hour LibriSpeech test streams (clean & noisy)
    def score_stream(embs: np.ndarray) -> np.ndarray:
        n_win = embs.shape[0] - EMBEDDING_WINDOW_FRAMES + 1
        scores = np.empty(n_win, dtype=np.float32)
        chunk = 4096
        for s in range(0, n_win, chunk):
            e = min(n_win, s + chunk)
            idx_mat = np.arange(s, e, dtype=np.int64)[:, None] + np.arange(16, dtype=np.int64)[None, :]
            wins = embs[idx_mat].astype(np.float32)
            scores[s:e] = scorer.score_windows(wins)
        return scores

    stream_clean = score_stream(ls_clean_embs)
    stream_noisy = score_stream(ls_noisy_embs)
    print(f"  Scored all suites + {ls_hours*2:.1f}h streams in {time.time()-t0:.1f}s")

    # Compute peak-score distributions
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
        "frames": int(stream_clean.size),
        "hours": float(ls_hours),
        "p50": float(np.percentile(stream_clean, 50)),
        "p90": float(np.percentile(stream_clean, 90)),
        "p99": float(np.percentile(stream_clean, 99)),
        "p999": float(np.percentile(stream_clean, 99.9)),
        "max": float(stream_clean.max()),
    }
    distributions["ls_noisy_frames"] = {
        "frames": int(stream_noisy.size),
        "hours": float(ls_hours),
        "p50": float(np.percentile(stream_noisy, 50)),
        "p90": float(np.percentile(stream_noisy, 90)),
        "p99": float(np.percentile(stream_noisy, 99)),
        "p999": float(np.percentile(stream_noisy, 99.9)),
        "max": float(stream_noisy.max()),
    }

    # ROC sweep (clip peak >= thr for positives/negatives; 2-frame policy streak for FA/hr)
    roc_rows = []
    for thr in THRESHOLDS:
        def rate_peak(suite_key: str) -> float:
            arr = clip_scores[suite_key]
            return float(np.mean([1.0 if (s.size and s.max() >= thr) else 0.0 for s in arr]))

        # Also evaluate with consecutive_frames=2 policy (matching Android Balanced!)
        def rate_policy(suite_key: str, consec: int = 2, peak: float | None = None, rst: float | None = None) -> float:
            pk = thr if peak is None else peak
            rt = max(0.05, thr - 0.15) if rst is None else rst
            arr = clip_scores[suite_key]
            return float(np.mean([1.0 if len(simulate_activation_policy(s, thr, consec, pk, rt)) > 0 else 0.0 for s in arr]))

        fa_clean_1f = len(simulate_activation_policy(stream_clean, thr, 1, thr, max(0.05, thr - 0.15))) / ls_hours
        fa_clean_2f = len(simulate_activation_policy(stream_clean, thr, 2, thr, max(0.05, thr - 0.15))) / ls_hours
        fa_noisy_2f = len(simulate_activation_policy(stream_noisy, thr, 2, thr, max(0.05, thr - 0.15))) / ls_hours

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

    # Worst offending cmd36 & adversarial clips (helpful diagnostics)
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
    ls_hours: float,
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

    fa_clean = len(simulate_activation_policy(scored["_stream_clean"], threshold, consecutive_frames, peak_score, reset_threshold))
    fa_noisy = len(simulate_activation_policy(scored["_stream_noisy"], threshold, consecutive_frames, peak_score, reset_threshold))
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
        "fa_hr_clean": fa_clean / ls_hours,
        "fa_noisy_count": fa_noisy,
        "fa_hr_noisy": fa_noisy / ls_hours,
    }


def format_markdown_report(
    v1: dict[str, Any],
    v2: dict[str, Any],
    presets_v1: list[dict[str, Any]],
    presets_v2: list[dict[str, Any]],
    ls_hours: float,
) -> str:
    lines: list[str] = []
    lines.append("# Hey Treddy v2 — Before vs After ROC & FA/hr Evaluation Report")
    lines.append("")
    lines.append("All metrics below were measured apples-to-apples using the exact openWakeWord streaming feature pipeline")
    lines.append("(`int16` float scale `[-32768, 32767]`, `1280`-sample hop + `480`-sample left context -> `mel / 10 + 2` ->")
    lines.append("`76`-frame mel window -> `16`-frame `[1, 16, 96]` embedding window) matching the Android native `OnnxWakeWordDetector`.")
    lines.append("")
    lines.append("## Strictly Held-Out Evaluation Sets (Zero Overlap with Training)")
    lines.append(f"1. **Held-Out Unseen-Speaker Positives (`Hey Treddy` standalone + same-breath commands):** `{v2['distributions']['pos_clean']['count']}` clips per acoustic condition (6 unseen Kokoro voices + 48 unseen LibriTTS-R speakers + 24 unseen VCTK speakers + 3 unseen single-speaker Piper models) evaluated at Clean, `+10 dB`, `+5 dB`, and `0 dB` treadmill + room RIR.")
    lines.append(f"2. **Held-Out Unseen-Speaker Adversarial Phonetic Near-Misses:** `{v2['distributions']['adv_clean']['count']}` clips (`hey ready`, `hey teddy`, `hey freddy`, `hey eddie`, `hey buddy`, `treadmill`, `ready`, `steady`, `already`, `thirty`, `twenty`, `heavy`, `tricky`, `pretty`, etc.), Clean & `+8 dB` noisy.")
    lines.append(f"3. **Real Treadmill Command Clips (`python/tests/voice_audio/*.pcm`):** `{v2['distributions']['cmd36']['count']}` real non-wake command clips.")
    lines.append(f"4. **Multi-Hour Real Human Speech Negative Streams (`LibriSpeech test-clean + test-other`, CC BY 4.0):** **`{ls_hours:.2f}` hours** clean + **`{ls_hours:.2f}` hours** with treadmill noise overlay (`{ls_hours*2:.2f}` hours total, 73 unseen human speakers) measuring true **False Accepts per Hour (FA/hr)**.")
    lines.append("")

    # Score margin table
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
        ("cmd36", "36 Real Treadmill Command Clips"),
        ("ls_clean_frames", f"LibriSpeech Test Clean ({ls_hours:.1f}h frames)"),
        ("ls_noisy_frames", f"LibriSpeech Test + Treadmill ({ls_hours:.1f}h frames)"),
    ]:
        d1 = v1["distributions"][key]
        d2 = v2["distributions"][key]
        lines.append(f"| {label} | `{d1['p50']:.4f}` | `{d1['p99']:.4f}` | **`{d2['p50']:.4f}`** | **`{d2['p99']:.4f}`** |")
    lines.append("")

    # ROC tables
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

    # Calibrated Preset Comparison
    lines.append("## Calibrated `WakeWordSensitivity` Presets (`WakeWordActivationPolicy`)")
    lines.append("")
    lines.append("### Recommended `v2` Presets for `WakeWordActivationPolicy.kt`")
    lines.append("")
    lines.append("| Preset | `threshold` | `consecutiveFrames` | `peakScore` | `resetThreshold` | Pos Clean | Pos +10dB | Pos +5dB | Pos 0dB | Adv Clean FP | Adv Noisy FP | 36 Cmds FP | Clean FA/hr | Noisy FA/hr |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for p in presets_v2:
        lines.append(
            f"| **{p['preset']}** | `{p['threshold']:.2f}f` | `{p['consecutiveFrames']}` | `{p['peakScore']:.2f}f` | `{p['resetThreshold']:.2f}f` "
            f"| `{100*p['pos_clean']:.1f}%` | `{100*p['pos_snr10']:.1f}%` | `{100*p['pos_snr5']:.1f}%` | `{100*p['pos_snr0']:.1f}%` "
            f"| `{100*p['adv_clean_fp']:.2f}%` | `{100*p['adv_noisy_fp']:.2f}%` | `{p['cmd36_fp_count']}/36 ({100*p['cmd36_fp']:.1f}%)` "
            f"| `{p['fa_hr_clean']:.2f}` ({p['fa_clean_count']}) | `{p['fa_hr_noisy']:.2f}` ({p['fa_noisy_count']}) |"
        )
    lines.append("")
    lines.append("### Baseline `v1` (`30d1968`) Under Current Shipped Presets")
    lines.append("")
    lines.append("| Preset | `threshold` | `consecutiveFrames` | `peakScore` | `resetThreshold` | Pos Clean | Pos +10dB | Pos +5dB | Pos 0dB | Adv Clean FP | Adv Noisy FP | 36 Cmds FP | Clean FA/hr | Noisy FA/hr |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for p in presets_v1:
        lines.append(
            f"| {p['preset']} | `{p['threshold']:.2f}f` | `{p['consecutiveFrames']}` | `{p['peakScore']:.2f}f` | `{p['resetThreshold']:.2f}f` "
            f"| `{100*p['pos_clean']:.1f}%` | `{100*p['pos_snr10']:.1f}%` | `{100*p['pos_snr5']:.1f}%` | `{100*p['pos_snr0']:.1f}%` "
            f"| `{100*p['adv_clean_fp']:.2f}%` | `{100*p['adv_noisy_fp']:.2f}%` | `{p['cmd36_fp_count']}/36 ({100*p['cmd36_fp']:.1f}%)` "
            f"| `{p['fa_hr_clean']:.2f}` ({p['fa_clean_count']}) | `{p['fa_hr_noisy']:.2f}` ({p['fa_noisy_count']}) |"
        )
    lines.append("")

    lines.append("## Top-5 Highest-Scoring Real Command Clips (`python/tests/voice_audio/*.pcm`)")
    lines.append("")
    lines.append("| Rank | `v1` Clip & Peak Score | `v2` Clip & Peak Score |")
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
    parser.add_argument("--v1-model", type=Path, default=None, help="Path to v1 model (default: extracted from git 30d1968)")
    parser.add_argument("--v2-model", type=Path, default=Path("/tmp/hey-treddy-train/models/hey_treddy_v2.onnx"))
    parser.add_argument("--report-out", type=Path, default=Path("tools/wake_word/EVAL_REPORT.md"))
    parser.add_argument("--json-out", type=Path, default=Path("/tmp/hey-treddy-train/eval/eval_results.json"))
    parser.add_argument("--workers", type=int, default=min(12, os.cpu_count() or 4))
    args = parser.parse_args()

    # Extract pristine v1 baseline from git commit 30d1968 if not explicitly supplied
    if args.v1_model is None:
        v1_path = args.work_dir / "models" / "hey_treddy_v1_30d1968.onnx"
        v1_path.parent.mkdir(parents=True, exist_ok=True)
        blob = subprocess.check_output(["git", "show", "30d1968:kotlin/app/src/main/assets/hey_treddy.onnx"])
        v1_path.write_bytes(blob)
    else:
        v1_path = args.v1_model

    eval_cache = precompute_eval_windows(args.work_dir, args.assets_dir, args.workers)
    feat_dir = args.work_dir / "features"
    ls_clean_embs = np.load(feat_dir / "eval_librispeech_test_clean_embs.npy")
    ls_noisy_embs = np.load(feat_dir / "eval_librispeech_test_noisy_embs.npy")
    ls_meta = json.loads((feat_dir / "eval_librispeech_meta.json").read_text())
    ls_hours = float(ls_meta["hours_clean"])

    v1_res = score_model_all(v1_path, eval_cache, ls_clean_embs, ls_noisy_embs, ls_hours, "v1 (30d1968)")
    v2_res = score_model_all(args.v2_model, eval_cache, ls_clean_embs, ls_noisy_embs, ls_hours, "v2")

    # Current shipped v1 presets (from WakeWordActivationPolicy.kt at 30d1968)
    presets_v1 = [
        evaluate_preset(v1_res, ls_hours, "LOW", 0.78, 3, 0.86, 0.65),
        evaluate_preset(v1_res, ls_hours, "BALANCED", 0.77, 2, 0.84, 0.62),
        evaluate_preset(v1_res, ls_hours, "HIGH", 0.72, 2, 0.80, 0.58),
    ]

    # Calibrated v2 presets (verified against held-out positives, adversarial near-misses, 36 cmds, 22.4h speech, & 1h treadmill noise)
    presets_v2 = [
        evaluate_preset(v2_res, ls_hours, "LOW", 0.85, 3, 0.92, 0.45),
        evaluate_preset(v2_res, ls_hours, "BALANCED", 0.78, 2, 0.88, 0.38),
        evaluate_preset(v2_res, ls_hours, "HIGH", 0.65, 2, 0.78, 0.30),
    ]

    md = format_markdown_report(v1_res, v2_res, presets_v1, presets_v2, ls_hours)
    args.report_out.parent.mkdir(parents=True, exist_ok=True)
    args.report_out.write_text(md)
    print(f"\nWrote ROC report -> {args.report_out}\n")
    print(md)

    # Save JSON (excluding large raw score arrays)
    def strip_private(d: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in d.items() if not k.startswith("_")}

    args.json_out.parent.mkdir(parents=True, exist_ok=True)
    args.json_out.write_text(
        json.dumps(
            {
                "v1": strip_private(v1_res),
                "v2": strip_private(v2_res),
                "presets_v1": presets_v1,
                "presets_v2": presets_v2,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
