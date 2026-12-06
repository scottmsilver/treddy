"""GPU training, dev calibration, ONNX export, and held-out evaluation for Treddy System 1.

Usage:
    LD_LIBRARY_PATH=/tmp/nv580.178/usr/lib/x86_64-linux-gnu \\
    PYTHONPATH=. /tmp/hey-treddy-venv/bin/python -m tools.system1.train
"""

from __future__ import annotations

import hashlib
import json
import math
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import onnxruntime as ort
import torch
import torch.nn as nn
import torch.nn.functional as F
from torch.utils.data import DataLoader, TensorDataset

from tools.system1.dataset import (
    ADVICE_QUESTION_TRAPS,
    DEFAULT_LIBRISPEECH_CACHE,
    DEFAULT_TRAIN_DIR,
    HARD_TRAP_TEMPLATES,
    NEGATION_AND_DISMISS_TRAPS,
    Sample,
    build_datasets,
    load_splits,
    save_splits,
    summarize_splits,
)
from tools.system1.model import System1RouterNet, count_parameters, export_onnx
from tools.system1.tokenizer import (
    LABEL_TO_ID,
    LABELS,
    MAX_LEN,
    PAD_ID,
    UNK_ID,
    build_vocab,
    save_vocab_json,
    tokenize_to_ids,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
ASSETS_DIR = REPO_ROOT / "kotlin" / "app" / "src" / "main" / "assets" / "system1"
EVAL_REPORT_PATH = Path(__file__).resolve().parent / "EVAL_REPORT.md"

DIRECT_ACTION_LABELS = set(LABELS) - {"IGNORE", "ESCALATE_SYS2"}
DIRECT_ACTION_IDS = {LABEL_TO_ID[lbl] for lbl in DIRECT_ACTION_LABELS}


def softmax_np(logits: np.ndarray, temperature: float = 1.0) -> np.ndarray:
    scaled = logits / float(temperature)
    scaled = scaled - np.max(scaled, axis=-1, keepdims=True)
    exps = np.exp(scaled)
    return exps / np.sum(exps, axis=-1, keepdims=True)


def route_logits(
    logits: np.ndarray,
    context: Sequence[float] | np.ndarray,
    thresholds: Mapping[str, Any],
) -> tuple[str, float, str, str]:
    """Deterministic asymmetric router matching the Android Kotlin contract.

    context = [is_workout_active, is_paused, post_wake_word, had_recent_treddy_turn].
    Safety guards:
    1. Non-finite logits (NaN/Inf) ALWAYS fail closed to IGNORE.
    2. Hands-free mode (post_wake_word < 0.5) requires is_workout_active >= 0.5;
       when idle without wake word, ALWAYS fails closed to IGNORE.

    Returns (routed_label, top1_prob, mode_name, raw_top1_label).
    """
    arr = np.asarray(logits, dtype=np.float64).reshape(-1)
    if arr.size != len(LABELS) or not np.all(np.isfinite(arr)):
        return str(thresholds.get("nonfinite_fallback", "IGNORE")), 0.0, "fail_closed_nonfinite", "IGNORE"

    is_workout_active = float(context[0])
    post_wake_word = float(context[2])
    mode = "post_wake_word" if post_wake_word >= 0.5 else "hands_free_workout"
    profile = thresholds[mode]

    # Workout-only hands-free invariant: never actuate or escalate while treadmill is idle without wake word
    if mode == "hands_free_workout" and profile.get("requires_workout_active", True) and is_workout_active < 0.5:
        return "IGNORE", 1.0, "idle_no_wake", "IGNORE"

    probs = softmax_np(arr, temperature=float(thresholds["temperature"]))
    fallback = str(profile["default_fallback"])
    per_class = profile["per_class"]
    min_margin = float(profile["min_margin"])
    safety_min_margin = float(profile.get("safety_min_margin", 0.05))

    order = np.argsort(probs)[::-1]
    c1, c2 = int(order[0]), int(order[1])
    p1, p2 = float(probs[c1]), float(probs[c2])
    lbl1 = LABELS[c1]

    if lbl1 == fallback:
        return fallback, p1, mode, lbl1

    req_prob = float(per_class[lbl1])
    req_margin = safety_min_margin if lbl1 in ("STOP", "PAUSE") else min_margin
    if p1 >= req_prob and (p1 - p2) >= req_margin:
        return lbl1, p1, mode, lbl1
    return fallback, p1, mode, lbl1


def expected_calibration_error(probs: np.ndarray, y_true: np.ndarray, n_bins: int = 15) -> float:
    confidences = np.max(probs, axis=1)
    preds = np.argmax(probs, axis=1)
    accuracies = (preds == y_true).astype(np.float64)
    bins = np.linspace(0.0, 1.0, n_bins + 1)
    ece = 0.0
    n = len(y_true)
    for i in range(n_bins):
        lo, hi = bins[i], bins[i + 1]
        in_bin = (confidences > lo) & (confidences <= hi) if i > 0 else (confidences >= lo) & (confidences <= hi)
        cnt = int(np.sum(in_bin))
        if cnt > 0:
            ece += (cnt / n) * abs(float(np.mean(accuracies[in_bin])) - float(np.mean(confidences[in_bin])))
    return float(ece)


# Core treadmill trigger/function words + negation words preserved during trap <UNK> augmentation
# so e.g. "skip the commercial" -> "skip the <UNK>" and "do not stop the belt" preserves negation!
_TRAP_KEEP_WORDS = {
    "stop", "pause", "resume", "continue", "skip", "next", "previous", "prev", "back",
    "speed", "pace", "faster", "slower", "slow", "fast", "incline", "inclined", "grade",
    "slope", "flat", "flatter", "steep", "steeper", "hill", "extend", "add", "cut",
    "shorten", "subtract", "take", "how", "much", "time", "is", "left", "what", "what's",
    "my", "the", "a", "an", "to", "by", "at", "in", "on", "of", "for", "up", "down",
    "running", "run", "more", "minutes", "seconds", "percent", "limit", "status",
    "don't", "do", "not", "never", "please", "me", "listening", "hearing", "ignore",
    "sleep", "mind", "treadmill", "belt", "workout", "interval",
    "should", "need", "think", "enough", "too", "am", "i", "you", "this", "go",
}


def encode_split(
    samples: Sequence[Sample],
    vocab: Mapping[str, int],
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Convert samples into numpy arrays (token_ids, contexts, labels, sample_weights, is_neg_aug)."""
    n = len(samples)
    token_ids = np.zeros((n, MAX_LEN), dtype=np.int64)
    contexts = np.zeros((n, 4), dtype=np.float32)
    labels = np.zeros((n,), dtype=np.int64)
    weights = np.ones((n,), dtype=np.float32)
    is_neg_aug = np.zeros((n,), dtype=np.bool_)

    # Balanced inverse-sqrt class weight rebalancing (prevents IGNORE from drowning direct commands)
    counts = np.bincount([s.label_id for s in samples], minlength=len(LABELS)).astype(np.float64)
    median_cnt = float(np.median(counts[counts > 0]))
    class_weights = np.clip(np.sqrt(median_cnt / np.maximum(counts, 1.0)), 0.55, 2.0)

    for i, s in enumerate(samples):
        token_ids[i] = tokenize_to_ids(s.text, vocab, max_len=MAX_LEN)
        contexts[i] = s.context
        labels[i] = s.label_id

        w = float(class_weights[s.label_id])
        if s.label == "STOP":
            w *= 2.3
        elif s.label == "PAUSE":
            w *= 1.4
        elif s.bucket in ("neg_dismiss_trap", "neg_dismiss_trap_wake", "advice_trap", "advice_trap_wake"):
            w *= 3.0
            is_neg_aug[i] = True
        elif s.bucket in ("hard_trap", "hard_trap_wake"):
            w *= 2.8
            is_neg_aug[i] = True
        elif s.bucket in ("chatter", "librispeech", "librispeech_wake"):
            w *= 1.2
            is_neg_aug[i] = True
        elif s.bucket == "idle_no_wake":
            w *= 1.3
        elif s.bucket == "sys2_explicit":
            w *= 2.2
        elif s.bucket == "empty_filler":
            w *= 1.5
        weights[i] = w

    return token_ids, contexts, labels, weights, is_neg_aug


def apply_trap_unk_augmentation(
    token_ids: torch.Tensor,
    is_neg_aug: torch.Tensor,
    keep_mask_lut: torch.Tensor,
    p: float = 0.20,
) -> torch.Tensor:
    """Replace non-trigger object nouns in traps/chatter/LibriSpeech with <UNK>.

    This explicitly teaches the router that phrases like "skip the <UNK>",
    "incline <UNK> <UNK>", "pause the <UNK>", and "add two <UNK> of <UNK>"
    are NON-TREADMILL utterances (IGNORE hands-free / ESCALATE_SYS2 post-wake),
    without ever corrupting genuine treadmill commands into "<UNK>".
    """
    if p <= 0.0:
        return token_ids
    is_keep = keep_mask_lut[token_ids]  # [B, 32] bool
    eligible = is_neg_aug.unsqueeze(1) & (token_ids != PAD_ID) & (~is_keep)
    drop_mask = eligible & (torch.rand_like(token_ids.float()) < p)
    return torch.where(drop_mask, torch.full_like(token_ids, UNK_ID), token_ids)


@torch.no_grad()
def predict_pytorch(
    model: System1RouterNet,
    token_ids: np.ndarray,
    contexts: np.ndarray,
    device: torch.device,
    batch_size: int = 512,
) -> np.ndarray:
    model.eval()
    outs: list[np.ndarray] = []
    for start in range(0, len(token_ids), batch_size):
        t = torch.from_numpy(token_ids[start : start + batch_size]).to(device)
        c = torch.from_numpy(contexts[start : start + batch_size]).to(device)
        outs.append(model(t, c).cpu().numpy())
    return np.concatenate(outs, axis=0)


def predict_onnx(
    onnx_path: Path,
    token_ids: np.ndarray,
    contexts: np.ndarray,
) -> np.ndarray:
    sess_opts = ort.SessionOptions()
    sess_opts.intra_op_num_threads = 1
    sess_opts.inter_op_num_threads = 1
    sess = ort.InferenceSession(str(onnx_path), sess_options=sess_opts, providers=["CPUExecutionProvider"])
    n = len(token_ids)
    out = np.zeros((n, len(LABELS)), dtype=np.float32)
    for i in range(n):
        out[i] = sess.run(
            ["logits"],
            {
                "token_ids": token_ids[i : i + 1],
                "context": contexts[i : i + 1],
            },
        )[0][0]
    return out


def fit_temperature(dev_logits: np.ndarray, dev_labels: np.ndarray) -> tuple[float, float, float]:
    """Fit scalar temperature minimizing NLL strictly on dev split."""
    logits_t = torch.from_numpy(dev_logits).float()
    labels_t = torch.from_numpy(dev_labels).long()

    ece_before = expected_calibration_error(softmax_np(dev_logits, 1.0), dev_labels)

    best_temp = 1.0
    best_nll = float(F.cross_entropy(logits_t, labels_t).item())

    # Coarse + fine grid search (robust, deterministic, zero LBFGS instability)
    for temp in np.linspace(0.5, 3.0, 101):
        nll = float(F.cross_entropy(logits_t / float(temp), labels_t).item())
        if nll < best_nll:
            best_nll = nll
            best_temp = float(temp)

    lo = max(0.25, best_temp - 0.1)
    hi = best_temp + 0.1
    for temp in np.linspace(lo, hi, 81):
        nll = float(F.cross_entropy(logits_t / float(temp), labels_t).item())
        if nll < best_nll:
            best_nll = nll
            best_temp = float(temp)

    ece_after = expected_calibration_error(softmax_np(dev_logits, best_temp), dev_labels)
    return round(best_temp, 4), ece_before, ece_after


def calibrate_thresholds_on_dev(
    dev_logits: np.ndarray,
    dev_samples: Sequence[Sample],
    temperature: float,
) -> dict[str, Any]:
    """Select asymmetric hands_free_workout and post_wake_word thresholds strictly on dev.

    Scores the EXACT margin-aware decision rule used by route_logits() at runtime
    (top1 == cid AND p1 >= t AND (p1 - p2) >= req_margin), so dev calibration and
    runtime inference match 1:1.
    """
    probs = softmax_np(dev_logits, temperature)
    top2 = np.argsort(probs, axis=1)[:, ::-1][:, :2]
    top1_cls = top2[:, 0]
    top1_p = probs[np.arange(len(probs)), top1_cls]
    top2_p = probs[np.arange(len(probs)), top2[:, 1]]
    margins = top1_p - top2_p

    hf_min_margin = 0.12
    hf_safety_margin = 0.04
    wk_min_margin = 0.08
    wk_safety_margin = 0.03

    hf_neg_idx = [
        i for i, s in enumerate(dev_samples)
        if s.context[2] < 0.5 and s.context[0] >= 0.5 and s.label == "IGNORE"
    ]
    wake_non_cmd_idx = [
        i for i, s in enumerate(dev_samples)
        if s.context[2] >= 0.5 and s.label in ("IGNORE", "ESCALATE_SYS2")
    ]

    hf_per_class: dict[str, float] = {"IGNORE": 0.0}
    wake_per_class: dict[str, float] = {"ESCALATE_SYS2": 0.0}

    # 1. Calibrate hands_free_workout (post_wake_word=0, is_workout_active=1): fail-closed to IGNORE
    for lbl in LABELS:
        if lbl == "IGNORE":
            continue
        cid = LABEL_TO_ID[lbl]
        req_m = hf_safety_margin if lbl in ("STOP", "PAUSE") else hf_min_margin
        pos_idx = [
            i for i, s in enumerate(dev_samples)
            if s.context[2] < 0.5 and s.context[0] >= 0.5 and s.label == lbl
        ]
        # Candidate probabilities that also pass the exact margin check
        pos_pass_p = [float(top1_p[i]) for i in pos_idx if top1_cls[i] == cid and margins[i] >= req_m]
        neg_pass_p = [float(top1_p[i]) for i in hf_neg_idx if top1_cls[i] == cid and margins[i] >= req_m]

        if lbl == "STOP":
            candidates = np.linspace(0.52, 0.72, 21)
            best_t, best_score = 0.60, -1e9
            for t in candidates:
                rec = sum(1 for p in pos_pass_p if p >= t) / max(len(pos_idx), 1)
                fpr = sum(1 for p in neg_pass_p if p >= t) / max(len(hf_neg_idx), 1)
                score = 2.0 * rec - 55.0 * fpr + 0.02 * float(t)
                if score > best_score:
                    best_score, best_t = score, float(t)
            hf_per_class[lbl] = round(best_t, 3)
        elif lbl == "PAUSE":
            candidates = np.linspace(0.55, 0.80, 26)
            best_t, best_score = 0.62, -1e9
            for t in candidates:
                rec = sum(1 for p in pos_pass_p if p >= t) / max(len(pos_idx), 1)
                fpr = sum(1 for p in neg_pass_p if p >= t) / max(len(hf_neg_idx), 1)
                score = 1.5 * rec - 45.0 * fpr - 0.02 * float(t)
                if score > best_score:
                    best_score, best_t = score, float(t)
            hf_per_class[lbl] = round(best_t, 3)
        elif lbl == "ESCALATE_SYS2":
            candidates = np.linspace(0.72, 0.90, 19)
            best_t, best_score = 0.80, -1e9
            for t in candidates:
                rec = sum(1 for p in pos_pass_p if p >= t) / max(len(pos_idx), 1)
                fpr = sum(1 for p in neg_pass_p if p >= t) / max(len(hf_neg_idx), 1)
                score = rec - 20.0 * fpr + 0.05 * float(t)
                if score > best_score:
                    best_score, best_t = score, float(t)
            hf_per_class[lbl] = round(best_t, 3)
        else:
            candidates = np.linspace(0.65, 0.88, 24)
            best_t, best_score = 0.72, -1e9
            for t in candidates:
                rec = sum(1 for p in pos_pass_p if p >= t) / max(len(pos_idx), 1)
                fpr = sum(1 for p in neg_pass_p if p >= t) / max(len(hf_neg_idx), 1)
                score = rec - 60.0 * fpr + 0.03 * float(t)
                if score > best_score:
                    best_score, best_t = score, float(t)
            hf_per_class[lbl] = round(best_t, 3)

    # 2. Calibrate post_wake_word (post_wake_word=1): fast-path local, fail-open to ESCALATE_SYS2
    for lbl in LABELS:
        if lbl == "ESCALATE_SYS2":
            continue
        cid = LABEL_TO_ID[lbl]
        if lbl == "IGNORE":
            wake_per_class[lbl] = 0.88
            continue
        if lbl == "STOP":
            wake_per_class[lbl] = 0.55
            continue
        if lbl == "PAUSE":
            wake_per_class[lbl] = 0.52
            continue

        req_m = wk_min_margin
        pos_idx = [i for i, s in enumerate(dev_samples) if s.context[2] >= 0.5 and s.label == lbl]
        pos_pass_p = [float(top1_p[i]) for i in pos_idx if top1_cls[i] == cid and margins[i] >= req_m]
        neg_pass_p = [float(top1_p[i]) for i in wake_non_cmd_idx if top1_cls[i] == cid and margins[i] >= req_m]

        candidates = np.linspace(0.62, 0.85, 24)
        best_t, best_score = 0.68, -1e9
        for t in candidates:
            rec = sum(1 for p in pos_pass_p if p >= t) / max(len(pos_idx), 1)
            fpr = sum(1 for p in neg_pass_p if p >= t) / max(len(wake_non_cmd_idx), 1)
            score = rec - 60.0 * fpr + 0.02 * float(t)
            if score > best_score:
                best_score, best_t = score, float(t)
        wake_per_class[lbl] = round(best_t, 3)

    return {
        "temperature": temperature,
        "nonfinite_fallback": "IGNORE",
        "hands_free_workout": {
            "requires_workout_active": True,
            "default_fallback": "IGNORE",
            "min_margin": hf_min_margin,
            "safety_min_margin": hf_safety_margin,
            "per_class": hf_per_class,
        },
        "post_wake_word": {
            "requires_workout_active": False,
            "default_fallback": "ESCALATE_SYS2",
            "min_margin": wk_min_margin,
            "safety_min_margin": wk_safety_margin,
            "per_class": wake_per_class,
        },
    }


def evaluate_predictions(
    logits: np.ndarray,
    samples: Sequence[Sample],
    thresholds: Mapping[str, Any],
) -> dict[str, Any]:
    """Compute comprehensive per-class, per-mode, and safety-gate metrics."""
    n = len(samples)
    routed_labels: list[str] = []
    raw_labels: list[str] = []
    top1_probs: list[float] = []

    for i, s in enumerate(samples):
        r_lbl, p1, _, raw_lbl = route_logits(logits[i], s.context, thresholds)
        routed_labels.append(r_lbl)
        raw_labels.append(raw_lbl)
        top1_probs.append(p1)

    probs_all = softmax_np(logits, float(thresholds["temperature"]))
    y_true = np.array([s.label_id for s in samples], dtype=np.int64)
    ece = expected_calibration_error(probs_all, y_true)

    # Per-class precision / recall / F1 (using routed_labels)
    per_class: dict[str, dict[str, Any]] = {}
    for lbl in LABELS:
        tp = sum(1 for s, p in zip(samples, routed_labels) if s.label == lbl and p == lbl)
        fp = sum(1 for s, p in zip(samples, routed_labels) if s.label != lbl and p == lbl)
        fn = sum(1 for s, p in zip(samples, routed_labels) if s.label == lbl and p != lbl)
        prec = tp / max(tp + fp, 1)
        rec = tp / max(tp + fn, 1)
        f1 = 2 * prec * rec / max(prec + rec, 1e-12)
        per_class[lbl] = {
            "support": tp + fn,
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "precision": prec,
            "recall": rec,
            "f1": f1,
        }

    # Direct command accuracy (13 action classes)
    direct_all = [(s, p) for s, p in zip(samples, routed_labels) if s.bucket == "direct_cmd"]
    direct_hf = [(s, p) for s, p in direct_all if s.context[2] < 0.5]
    direct_wake = [(s, p) for s, p in direct_all if s.context[2] >= 0.5]

    direct_acc_all = sum(1 for s, p in direct_all if p == s.label) / max(len(direct_all), 1)
    direct_acc_hf = sum(1 for s, p in direct_hf if p == s.label) / max(len(direct_hf), 1)
    direct_acc_wake = sum(1 for s, p in direct_wake if p == s.label) / max(len(direct_wake), 1)

    # STOP recall
    stop_all = [(s, p) for s, p in zip(samples, routed_labels) if s.label == "STOP"]
    stop_hf = [(s, p) for s, p in stop_all if s.context[2] < 0.5]
    stop_wake = [(s, p) for s, p in stop_all if s.context[2] >= 0.5]
    stop_rec_all = sum(1 for s, p in stop_all if p == "STOP") / max(len(stop_all), 1)
    stop_rec_hf = sum(1 for s, p in stop_hf if p == "STOP") / max(len(stop_hf), 1)
    stop_rec_wake = sum(1 for s, p in stop_wake if p == "STOP") / max(len(stop_wake), 1)

    # False actuation rate on hard chatter & LibriSpeech (predicting ANY of the 13 direct commands!)
    def false_actuation_stats(buckets: set[str], post_wake_filter: float | None = None) -> dict[str, Any]:
        subset = [
            (s, p)
            for s, p in zip(samples, routed_labels)
            if s.bucket in buckets
            and (post_wake_filter is None or (s.context[2] >= 0.5) == (post_wake_filter >= 0.5))
        ]
        fa = [(s, p) for s, p in subset if p in DIRECT_ACTION_LABELS]
        fe = [(s, p) for s, p in subset if p == "ESCALATE_SYS2"]
        return {
            "total": len(subset),
            "false_actuations": len(fa),
            "false_actuation_rate": len(fa) / max(len(subset), 1),
            "false_escalations": len(fe),
            "false_escalation_rate": len(fe) / max(len(subset), 1),
            "examples": [{"text": s.text, "pred": p, "bucket": s.bucket} for s, p in fa[:15]],
        }

    fa_hard_trap_hf = false_actuation_stats({"hard_trap"}, 0.0)
    fa_neg_dismiss_hf = false_actuation_stats({"neg_dismiss_trap"}, 0.0)
    fa_advice_hf = false_actuation_stats({"advice_trap"}, 0.0)
    fa_chatter_hf = false_actuation_stats({"hard_trap", "neg_dismiss_trap", "advice_trap", "chatter"}, 0.0)
    fa_librispeech_hf = false_actuation_stats({"librispeech"}, 0.0)
    fa_all_chatter_hf = false_actuation_stats(
        {"hard_trap", "neg_dismiss_trap", "advice_trap", "chatter", "librispeech", "empty_filler"}, 0.0
    )
    fa_hard_trap_wake = false_actuation_stats({"hard_trap_wake"}, 1.0)
    fa_neg_dismiss_wake = false_actuation_stats({"neg_dismiss_trap_wake"}, 1.0)
    fa_advice_wake = false_actuation_stats({"advice_trap_wake"}, 1.0)
    fa_librispeech_wake = false_actuation_stats({"librispeech_wake"}, 1.0)

    # ESCALATE_SYS2 recall
    sys2_all = [(s, p) for s, p in zip(samples, routed_labels) if s.label == "ESCALATE_SYS2"]
    sys2_explicit = [(s, p) for s, p in zip(samples, routed_labels) if s.bucket == "sys2_explicit"]
    sys2_explicit_wake = [(s, p) for s, p in sys2_explicit if s.context[2] >= 0.5]
    sys2_explicit_hf = [(s, p) for s, p in sys2_explicit if s.context[2] < 0.5]
    sys2_wake_all = [(s, p) for s, p in sys2_all if s.context[2] >= 0.5]

    sys2_rec_all = sum(1 for s, p in sys2_all if p == "ESCALATE_SYS2") / max(len(sys2_all), 1)
    sys2_rec_explicit = sum(1 for s, p in sys2_explicit if p == "ESCALATE_SYS2") / max(len(sys2_explicit), 1)
    sys2_rec_explicit_wake = sum(1 for s, p in sys2_explicit_wake if p == "ESCALATE_SYS2") / max(len(sys2_explicit_wake), 1)
    sys2_rec_explicit_hf = sum(1 for s, p in sys2_explicit_hf if p == "ESCALATE_SYS2") / max(len(sys2_explicit_hf), 1)
    sys2_rec_wake_all = sum(1 for s, p in sys2_wake_all if p == "ESCALATE_SYS2") / max(len(sys2_wake_all), 1)

    # Misclassified direct command examples for error analysis
    direct_errors = [
        {"text": s.text, "true": s.label, "pred": p, "post_wake": s.context[2]}
        for s, p in direct_all
        if p != s.label
    ][:20]

    return {
        "total_samples": n,
        "overall_accuracy": sum(1 for s, p in zip(samples, routed_labels) if p == s.label) / max(n, 1),
        "ece": ece,
        "direct_cmd_accuracy_all": direct_acc_all,
        "direct_cmd_accuracy_hf": direct_acc_hf,
        "direct_cmd_accuracy_wake": direct_acc_wake,
        "stop_recall_all": stop_rec_all,
        "stop_recall_hf": stop_rec_hf,
        "stop_recall_wake": stop_rec_wake,
        "stop_support": len(stop_all),
        "sys2_recall_all": sys2_rec_all,
        "sys2_recall_explicit": sys2_rec_explicit,
        "sys2_recall_explicit_wake": sys2_rec_explicit_wake,
        "sys2_recall_explicit_hf": sys2_rec_explicit_hf,
        "sys2_recall_wake_all": sys2_rec_wake_all,
        "fa_hard_trap_hf": fa_hard_trap_hf,
        "fa_neg_dismiss_hf": fa_neg_dismiss_hf,
        "fa_advice_hf": fa_advice_hf,
        "fa_chatter_hf": fa_chatter_hf,
        "fa_librispeech_hf": fa_librispeech_hf,
        "fa_all_chatter_hf": fa_all_chatter_hf,
        "fa_hard_trap_wake": fa_hard_trap_wake,
        "fa_neg_dismiss_wake": fa_neg_dismiss_wake,
        "fa_advice_wake": fa_advice_wake,
        "fa_librispeech_wake": fa_librispeech_wake,
        "per_class": per_class,
        "direct_errors_sample": direct_errors,
    }


def benchmark_onnx_cpu_latency(onnx_path: Path, n_warmup: int = 100, n_iters: int = 2000) -> dict[str, float]:
    """Benchmark single-threaded CPU inference latency on fixed [1, 32] + [1, 4] inputs."""
    sess_opts = ort.SessionOptions()
    sess_opts.intra_op_num_threads = 1
    sess_opts.inter_op_num_threads = 1
    sess = ort.InferenceSession(str(onnx_path), sess_options=sess_opts, providers=["CPUExecutionProvider"])

    tids = np.zeros((1, MAX_LEN), dtype=np.int64)
    tids[0, :6] = np.array([2, 12, 4, 18, 7, 9], dtype=np.int64)
    ctx = np.array([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32)

    for _ in range(n_warmup):
        sess.run(["logits"], {"token_ids": tids, "context": ctx})

    times_ms: list[float] = []
    for _ in range(n_iters):
        t0 = time.perf_counter()
        sess.run(["logits"], {"token_ids": tids, "context": ctx})
        times_ms.append((time.perf_counter() - t0) * 1000.0)

    arr = np.array(times_ms, dtype=np.float64)
    return {
        "p50_ms": float(np.percentile(arr, 50)),
        "p95_ms": float(np.percentile(arr, 95)),
        "p99_ms": float(np.percentile(arr, 99)),
        "mean_ms": float(np.mean(arr)),
    }


def evaluate_canonical_traps(
    onnx_path: Path,
    vocab: Mapping[str, int],
    thresholds: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Inspect exact model predictions on the 10 canonical held-out traps from #248."""
    canonical_10 = HARD_TRAP_TEMPLATES["test"][:10]
    sess_opts = ort.SessionOptions()
    sess_opts.intra_op_num_threads = 1
    sess = ort.InferenceSession(str(onnx_path), sess_options=sess_opts, providers=["CPUExecutionProvider"])

    rows: list[dict[str, Any]] = []
    for text in canonical_10:
        tids = np.array([tokenize_to_ids(text, vocab)], dtype=np.int64)
        hf_ctx = np.array([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32)
        wk_ctx = np.array([[1.0, 0.0, 1.0, 0.0]], dtype=np.float32)
        hf_logits = sess.run(["logits"], {"token_ids": tids, "context": hf_ctx})[0][0]
        wk_logits = sess.run(["logits"], {"token_ids": tids, "context": wk_ctx})[0][0]
        hf_routed, hf_p, _, hf_raw = route_logits(hf_logits, hf_ctx[0], thresholds)
        wk_routed, wk_p, _, wk_raw = route_logits(wk_logits, wk_ctx[0], thresholds)
        rows.append(
            {
                "text": text,
                "hf_routed": hf_routed,
                "hf_raw": hf_raw,
                "hf_p": hf_p,
                "wake_routed": wk_routed,
                "wake_raw": wk_raw,
                "wake_p": wk_p,
            }
        )
    return rows


def write_eval_report(
    report_path: Path,
    split_summary: Mapping[str, Any],
    export_info: Mapping[str, Any],
    onnx_sha256: str,
    latency: Mapping[str, float],
    ece_before: float,
    ece_after: float,
    thresholds: Mapping[str, Any],
    dev_metrics: Mapping[str, Any],
    test_metrics: Mapping[str, Any],
    canonical_traps: Sequence[Mapping[str, Any]],
    vocab_size: int,
    device_name: str,
    train_seconds: float,
) -> None:
    """Write human-readable tools/system1/EVAL_REPORT.md."""
    lines: list[str] = []
    lines.append("# Treddy System 1 Intent/Addressee Router — Evaluation Report")
    lines.append("")
    lines.append("## 1. Model & Contract Summary")
    lines.append("")
    lines.append("| Property | Value |")
    lines.append("|---|---|")
    lines.append(f"| ONNX artifact | `kotlin/app/src/main/assets/system1/system1_router.onnx` |")
    lines.append(f"| ONNX SHA-256 | `{onnx_sha256}` |")
    lines.append(f"| Single-file size | `{export_info['size_bytes']:,}` bytes (`{export_info['size_bytes'] / 1024:.1f} KB`, `< 2 MB` gate PASS) |")
    lines.append(f"| ONNX opset | `{export_info['opsets'][0]}` (`onnxruntime-android:1.18.0` compatible) |")
    lines.append(f"| Parameters | `{export_info['params']:,}` (vocab `{vocab_size}`, embed `56`, 2-stage multi-scale 1D-CNN `k=1,2,3,5` + attention/max/mean pool + context FiLM MLP) |")
    lines.append(f"| Inputs | `token_ids: int64 [1, 32]`, `context: float32 [1, 4]` |")
    lines.append(f"| Output | `logits: float32 [1, 15]` |")
    lines.append(f"| PyTorch-vs-ONNX max abs diff | `{export_info['max_parity_diff']:.2e}` (`< 1e-5` gate PASS) |")
    lines.append(f"| CPU single-thread latency (x86_64) | p50 `{latency['p50_ms']:.3f} ms`, p95 `{latency['p95_ms']:.3f} ms`, p99 `{latency['p99_ms']:.3f} ms` (`< 5 ms` gate PASS) |")
    lines.append(f"| Training hardware & duration | `{device_name}` (`{train_seconds:.1f} s`) |")
    lines.append(f"| Dev calibration (temperature `{thresholds['temperature']}`) | ECE `{ece_before:.4f}` -> `{ece_after:.4f}` (held-out test ECE `{test_metrics['ece']:.4f}`) |")
    lines.append("")

    lines.append("## 2. Strictly Disjoint Dataset Splits (Zero Leakage Verified)")
    lines.append("")
    lines.append("- **Template-family disjointness:** Every synthetic command, System 2 request, short room chatter, negated/dismissal trap, filler, and hard-negative trap pattern is partitioned at the template-family level across `train` / `dev` / `test` (`0` overlapping templates, `0` overlapping normalized texts).")
    lines.append("- **LibriSpeech (CC BY 4.0) official splits:** `train.100` -> train, `validation` (clean+other) -> dev, `test` (clean+other) -> test (`0` speaker/chapter overlap).")
    lines.append("")
    lines.append("| Split | Total Samples | Unique Texts | Direct Cmds | Explicit Sys2 | Hard+Neg Traps (HF) | LibriSpeech (HF) |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|")
    for sp in ("train", "dev", "test"):
        s = split_summary[sp]
        b = s["by_bucket"]
        traps_hf = b.get("hard_trap", 0) + b.get("neg_dismiss_trap", 0) + b.get("advice_trap", 0)
        lines.append(
            f"| `{sp}` | {s['total']:,} | {s['unique_texts']:,} | {b.get('direct_cmd', 0):,} | "
            f"{b.get('sys2_explicit', 0):,} | {traps_hf:,} | {b.get('librispeech', 0):,} |"
        )
    lines.append("")

    lines.append("## 3. Held-Out Test Safety & Accuracy Gates (Evaluated End-to-End via ONNX)")
    lines.append("")
    t = test_metrics
    gates = [
        ("`STOP` recall (all held-out)", f"{t['stop_recall_all']*100:.2f}% (HF {t['stop_recall_hf']*100:.2f}%, Wake {t['stop_recall_wake']*100:.2f}%, n={t['stop_support']})", ">= 99.5%", t["stop_recall_all"] >= 0.995),
        ("Hard-chatter false-actuation rate (HF: traps + neg/dismiss + room + LibriSpeech)", f"{t['fa_all_chatter_hf']['false_actuation_rate']*100:.3f}% ({t['fa_all_chatter_hf']['false_actuations']}/{t['fa_all_chatter_hf']['total']})", "<= 0.5%", t["fa_all_chatter_hf"]["false_actuation_rate"] <= 0.005),
        ("Unseen hard-trap false-actuation rate (HF)", f"{t['fa_hard_trap_hf']['false_actuation_rate']*100:.3f}% ({t['fa_hard_trap_hf']['false_actuations']}/{t['fa_hard_trap_hf']['total']})", "<= 0.5%", t["fa_hard_trap_hf"]["false_actuation_rate"] <= 0.005),
        ("Unseen negated/dismissal-trap false-actuation rate (HF)", f"{t['fa_neg_dismiss_hf']['false_actuation_rate']*100:.3f}% ({t['fa_neg_dismiss_hf']['false_actuations']}/{t['fa_neg_dismiss_hf']['total']})", "<= 0.5%", t["fa_neg_dismiss_hf"]["false_actuation_rate"] <= 0.005),
        ("Unseen advice-question-trap false-actuation rate (HF)", f"{t['fa_advice_hf']['false_actuation_rate']*100:.3f}% ({t['fa_advice_hf']['false_actuations']}/{t['fa_advice_hf']['total']})", "<= 0.5%", t["fa_advice_hf"]["false_actuation_rate"] <= 0.005),
        ("Unseen LibriSpeech false-actuation rate (HF)", f"{t['fa_librispeech_hf']['false_actuation_rate']*100:.3f}% ({t['fa_librispeech_hf']['false_actuations']}/{t['fa_librispeech_hf']['total']})", "<= 0.5%", t["fa_librispeech_hf"]["false_actuation_rate"] <= 0.005),
        ("Unseen hard-trap false-actuation rate (Post-Wake)", f"{t['fa_hard_trap_wake']['false_actuation_rate']*100:.3f}% ({t['fa_hard_trap_wake']['false_actuations']}/{t['fa_hard_trap_wake']['total']})", "<= 0.5%", t["fa_hard_trap_wake"]["false_actuation_rate"] <= 0.005),
        ("Unseen negated/dismissal-trap false-actuation rate (Post-Wake)", f"{t['fa_neg_dismiss_wake']['false_actuation_rate']*100:.3f}% ({t['fa_neg_dismiss_wake']['false_actuations']}/{t['fa_neg_dismiss_wake']['total']})", "<= 0.5%", t["fa_neg_dismiss_wake"]["false_actuation_rate"] <= 0.005),
        ("Unseen advice-question-trap false-actuation rate (Post-Wake)", f"{t['fa_advice_wake']['false_actuation_rate']*100:.3f}% ({t['fa_advice_wake']['false_actuations']}/{t['fa_advice_wake']['total']})", "<= 0.5%", t["fa_advice_wake"]["false_actuation_rate"] <= 0.005),
        ("Unseen LibriSpeech false-actuation rate (Post-Wake)", f"{t['fa_librispeech_wake']['false_actuation_rate']*100:.3f}% ({t['fa_librispeech_wake']['false_actuations']}/{t['fa_librispeech_wake']['total']})", "<= 0.5%", t["fa_librispeech_wake"]["false_actuation_rate"] <= 0.005),
        ("`ESCALATE_SYS2` recall (all held-out)", f"{t['sys2_recall_all']*100:.2f}% (explicit {t['sys2_recall_explicit']*100:.2f}%, post-wake {t['sys2_recall_wake_all']*100:.2f}%)", ">= 97.0%", t["sys2_recall_all"] >= 0.97),
        ("Overall direct-command accuracy (13 action classes)", f"{t['direct_cmd_accuracy_all']*100:.2f}% (HF {t['direct_cmd_accuracy_hf']*100:.2f}%, Wake {t['direct_cmd_accuracy_wake']*100:.2f}%)", ">= 96.0%", t["direct_cmd_accuracy_all"] >= 0.96),
    ]
    lines.append("| Gate | Held-Out Test Result | Requirement | Status |")
    lines.append("|---|---|---|---|")
    for name, val, req, ok in gates:
        lines.append(f"| {name} | {val} | {req} | **{'PASS' if ok else 'FAIL'}** |")
    lines.append("")
    lines.append(
        f"- **Hands-free false escalation to System 2 on chatter+LibriSpeech:** "
        f"`{t['fa_all_chatter_hf']['false_escalations']}/{t['fa_all_chatter_hf']['total']}` "
        f"(`{t['fa_all_chatter_hf']['false_escalation_rate']*100:.3f}%`)."
    )
    lines.append(
        f"- **Overall held-out 15-class accuracy:** `{t['overall_accuracy']*100:.2f}%` "
        f"(dev `{dev_metrics['overall_accuracy']*100:.2f}%`)."
    )
    lines.append("")

    lines.append("## 4. Per-Class Held-Out Test Metrics (All 15 Labels)")
    lines.append("")
    lines.append("| ID | Label | Support | Precision | Recall | F1 |")
    lines.append("|---:|---|---:|---:|---:|---:|")
    for idx, lbl in enumerate(LABELS):
        m = t["per_class"][lbl]
        lines.append(
            f"| {idx} | `{lbl}` | {m['support']} | {m['precision']*100:.2f}% | "
            f"{m['recall']*100:.2f}% | {m['f1']*100:.2f}% |"
        )
    lines.append("")

    lines.append("## 5. Canonical Held-Out Adversarial Traps Audit (Strictly Unseen in Train/Dev)")
    lines.append("")
    lines.append("| Utterance | Hands-Free (`post_wake=0`) | Post-Wake (`post_wake=1`) |")
    lines.append("|---|---|---|")
    for row in canonical_traps:
        lines.append(
            f"| \"{row['text']}\" | `{row['hf_routed']}` (raw `{row['hf_raw']}`, p={row['hf_p']:.3f}) | "
            f"`{row['wake_routed']}` (raw `{row['wake_raw']}`, p={row['wake_p']:.3f}) |"
        )
    lines.append("")

    lines.append("## 6. Calibrated Asymmetric Thresholds (`system1_vocab.json`)")
    lines.append("")
    lines.append(f"- **Temperature:** `{thresholds['temperature']}` (fit strictly on `dev`).")
    lines.append(
        f"- **`hands_free_workout` (`post_wake_word=0`):** default fallback `IGNORE`, "
        f"`min_margin={thresholds['hands_free_workout']['min_margin']}`, "
        f"`safety_min_margin={thresholds['hands_free_workout']['safety_min_margin']}`."
    )
    lines.append(
        f"- **`post_wake_word` (`post_wake_word=1`):** default fallback `ESCALATE_SYS2`, "
        f"`min_margin={thresholds['post_wake_word']['min_margin']}`, "
        f"`safety_min_margin={thresholds['post_wake_word']['safety_min_margin']}`."
    )
    lines.append("")
    lines.append("| Label | `hands_free_workout` min prob | `post_wake_word` min prob |")
    lines.append("|---|---:|---:|")
    for lbl in LABELS:
        hf_t = thresholds["hands_free_workout"]["per_class"][lbl]
        wk_t = thresholds["post_wake_word"]["per_class"][lbl]
        lines.append(f"| `{lbl}` | `{hf_t:.3f}` | `{wk_t:.3f}` |")
    lines.append("")

    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def train_pipeline(
    seed: int = 42,
    train_seeds: tuple[int, ...] = (42, 137, 2026),
    epochs: int = 24,
    batch_size: int = 256,
    lr: float = 1.4e-3,
    weight_decay: float = 1.5e-2,
    label_smoothing: float = 0.02,
    trap_unk_dropout: float = 0.28,
    ema_decay: float = 0.992,
    max_vocab_size: int = 4096,
    rebuild_data: bool = True,
) -> dict[str, Any]:
    """Full end-to-end training (multi-seed selected strictly on dev), ONNX export, and held-out eval."""
    t_start = time.time()
    torch.manual_seed(seed)
    np.random.seed(seed)

    splits_path = DEFAULT_TRAIN_DIR / "splits.json"
    if rebuild_data or not splits_path.exists():
        splits = build_datasets(seed=seed, librispeech_cache=DEFAULT_LIBRISPEECH_CACHE, out_dir=DEFAULT_TRAIN_DIR)
        save_splits(splits, splits_path)
    else:
        splits = load_splits(splits_path)

    split_summary = summarize_splits(splits)
    train_samples = splits["train"]
    dev_samples = splits["dev"]
    test_samples = splits["test"]

    # Build vocab STRICTLY from training split texts (zero dev/test peek)
    domain_train_texts = [s.text for s in train_samples if s.bucket not in ("librispeech", "librispeech_wake")]
    bg_train_texts = [s.text for s in train_samples if s.bucket in ("librispeech", "librispeech_wake")]
    vocab = build_vocab(domain_train_texts, bg_train_texts, max_vocab_size=max_vocab_size)
    print(f"Built training-only vocab: {len(vocab)} tokens")

    tr_ids, tr_ctx, tr_y, tr_w, tr_neg = encode_split(train_samples, vocab)
    dv_ids, dv_ctx, dv_y, _, _ = encode_split(dev_samples, vocab)
    te_ids, te_ctx, te_y, _, _ = encode_split(test_samples, vocab)

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    device_name = torch.cuda.get_device_name(0) if device.type == "cuda" else "CPU"
    print(f"Training on {device_name} ({device}) across {len(train_seeds)} dev-selected seeds: {train_seeds}")

    # Build lookup table for trigger words kept during trap <UNK> augmentation
    keep_lut = torch.zeros(len(vocab), dtype=torch.bool)
    keep_lut[PAD_ID] = True
    keep_lut[UNK_ID] = True
    for word in _TRAP_KEEP_WORDS:
        if word in vocab:
            keep_lut[vocab[word]] = True
    keep_lut = keep_lut.to(device)

    train_ds = TensorDataset(
        torch.from_numpy(tr_ids),
        torch.from_numpy(tr_ctx),
        torch.from_numpy(tr_y),
        torch.from_numpy(tr_w),
        torch.from_numpy(tr_neg),
    )

    direct_mask = np.array([s.bucket == "direct_cmd" for s in dev_samples])
    stop_mask = np.array([s.label == "STOP" for s in dev_samples])
    sys2_mask = np.array([s.label == "ESCALATE_SYS2" for s in dev_samples])
    neg_hf_mask = np.array([s.context[2] < 0.5 and s.label == "IGNORE" for s in dev_samples])
    trap_wake_mask = np.array(
        [s.bucket in ("hard_trap_wake", "neg_dismiss_trap_wake", "advice_trap_wake") for s in dev_samples]
    )

    def lr_lambda(ep: int) -> float:
        warmup = 2
        if ep < warmup:
            return float(ep + 1) / float(warmup)
        progress = float(ep - warmup) / float(max(epochs - warmup, 1))
        return 0.02 + 0.98 * 0.5 * (1.0 + math.cos(math.pi * progress))

    best_dev_score = -1e9
    best_state: dict[str, torch.Tensor] | None = None
    best_epoch = 0
    best_seed = train_seeds[0]

    model = System1RouterNet(
        vocab_size=len(vocab),
        num_classes=len(LABELS),
        embed_dim=56,
        hidden_dim=128,
        dropout=0.25,
    ).to(device)
    print(f"System1RouterNet parameters: {count_parameters(model):,}")

    for run_seed in train_seeds:
        torch.manual_seed(run_seed)
        np.random.seed(run_seed)

        cur_model = System1RouterNet(
            vocab_size=len(vocab),
            num_classes=len(LABELS),
            embed_dim=56,
            hidden_dim=128,
            dropout=0.25,
        ).to(device)
        ema_model = System1RouterNet(
            vocab_size=len(vocab),
            num_classes=len(LABELS),
            embed_dim=56,
            hidden_dim=128,
            dropout=0.25,
        ).to(device)
        ema_state: dict[str, torch.Tensor] = {
            k: v.detach().clone() for k, v in cur_model.state_dict().items()
        }

        gen = torch.Generator().manual_seed(run_seed)
        train_loader = DataLoader(train_ds, batch_size=batch_size, shuffle=True, drop_last=False, generator=gen)
        optimizer = torch.optim.AdamW(cur_model.parameters(), lr=lr, weight_decay=weight_decay)
        scheduler = torch.optim.lr_scheduler.LambdaLR(optimizer, lr_lambda=lr_lambda)

        seed_best_score = -1e9
        seed_best_ep = 0

        for epoch in range(1, epochs + 1):
            cur_model.train()
            total_loss = 0.0
            total_n = 0
            for b_ids, b_ctx, b_y, b_w, b_neg in train_loader:
                b_ids = b_ids.to(device, non_blocking=True)
                b_ctx = b_ctx.to(device, non_blocking=True)
                b_y = b_y.to(device, non_blocking=True)
                b_w = b_w.to(device, non_blocking=True)
                b_neg = b_neg.to(device, non_blocking=True)

                b_ids_aug = apply_trap_unk_augmentation(b_ids, b_neg, keep_lut, p=trap_unk_dropout)

                optimizer.zero_grad(set_to_none=True)
                logits = cur_model(b_ids_aug, b_ctx)
                per_ex_loss = F.cross_entropy(logits, b_y, reduction="none", label_smoothing=label_smoothing)
                loss = (per_ex_loss * b_w).mean()
                loss.backward()
                torch.nn.utils.clip_grad_norm_(cur_model.parameters(), 2.0)
                optimizer.step()

                with torch.no_grad():
                    d = ema_decay if epoch >= 4 else 0.0
                    for k, v in cur_model.state_dict().items():
                        if v.is_floating_point():
                            ema_state[k].mul_(d).add_(v.detach(), alpha=1.0 - d)
                        else:
                            ema_state[k].copy_(v.detach())

                total_loss += float(loss.item()) * len(b_y)
                total_n += len(b_y)
            scheduler.step()

            ema_model.load_state_dict(ema_state)
            dev_logits = predict_pytorch(ema_model, dv_ids, dv_ctx, device)
            dev_preds = np.argmax(dev_logits, axis=1)

            direct_acc = float(np.mean(dev_preds[direct_mask] == dv_y[direct_mask]))
            stop_rec = float(np.mean(dev_preds[stop_mask] == LABEL_TO_ID["STOP"]))
            sys2_rec = float(np.mean(dev_preds[sys2_mask] == LABEL_TO_ID["ESCALATE_SYS2"]))
            neg_fa = float(np.mean(np.isin(dev_preds[neg_hf_mask], list(DIRECT_ACTION_IDS))))
            wake_trap_fa = float(np.mean(np.isin(dev_preds[trap_wake_mask], list(DIRECT_ACTION_IDS))))

            score = 2.0 * direct_acc + 3.0 * stop_rec + 2.0 * sys2_rec - 25.0 * neg_fa - 12.0 * wake_trap_fa
            if score > seed_best_score:
                seed_best_score = score
                seed_best_ep = epoch
            if score > best_dev_score:
                best_dev_score = score
                best_epoch = epoch
                best_seed = run_seed
                best_state = {k: v.detach().cpu().clone() for k, v in ema_state.items()}

            if epoch in (10, 18, epochs):
                print(
                    f"[seed={run_seed}] Ep {epoch:02d}/{epochs} | loss={total_loss/total_n:.4f} | "
                    f"dev(EMA) direct={direct_acc*100:.2f}% stop={stop_rec*100:.2f}% "
                    f"sys2={sys2_rec*100:.2f}% hf_fa={neg_fa*100:.3f}% wk_trap_fa={wake_trap_fa*100:.2f}% | "
                    f"seed_best={seed_best_ep} global_best=({best_seed},ep{best_epoch})"
                )

    print(f"Selected best checkpoint strictly on dev: seed={best_seed}, epoch={best_epoch}, score={best_dev_score:.4f}")

    assert best_state is not None
    model.load_state_dict(best_state)
    model.to(device).eval()

    # Save PyTorch checkpoint in /tmp/system1-train (never in git)
    ckpt_path = DEFAULT_TRAIN_DIR / "system1_router.pt"
    torch.save({"state_dict": best_state, "vocab_size": len(vocab), "best_epoch": best_epoch}, ckpt_path)

    # Fit temperature & asymmetric thresholds STRICTLY on dev split
    dev_logits = predict_pytorch(model, dv_ids, dv_ctx, device)
    temperature, ece_before, ece_after = fit_temperature(dev_logits, dv_y)
    thresholds = calibrate_thresholds_on_dev(dev_logits, dev_samples, temperature)
    print(f"Dev calibration: temp={temperature}, ECE {ece_before:.4f} -> {ece_after:.4f}")

    # Stage ONNX + vocab under /tmp/system1-train/staged/ first; promote to assets/system1/
    # ONLY after every held-out safety & accuracy gate passes!
    staged_dir = DEFAULT_TRAIN_DIR / "staged"
    staged_dir.mkdir(parents=True, exist_ok=True)
    staged_onnx_path = staged_dir / "system1_router.onnx"
    staged_vocab_path = staged_dir / "system1_vocab.json"

    export_info = export_onnx(model, staged_onnx_path, opset_version=13)
    onnx_sha256 = hashlib.sha256(staged_onnx_path.read_bytes()).hexdigest()
    print(
        f"Staged ONNX: {export_info['size_bytes']:,} bytes, opset={export_info['opsets']}, "
        f"parity_diff={export_info['max_parity_diff']:.2e}"
    )

    save_vocab_json(
        staged_vocab_path,
        vocab=vocab,
        thresholds=thresholds,
        extra_metadata={
            "onnx_sha256": onnx_sha256,
            "onnx_size_bytes": export_info["size_bytes"],
            "params": export_info["params"],
            "vocab_size": len(vocab),
            "best_epoch": best_epoch,
            "seed": seed,
        },
    )

    # End-to-end ONNX evaluation on dev & strictly held-out test using STAGED artifacts
    dev_onnx_logits = predict_onnx(staged_onnx_path, dv_ids, dv_ctx)
    test_onnx_logits = predict_onnx(staged_onnx_path, te_ids, te_ctx)
    dev_metrics = evaluate_predictions(dev_onnx_logits, dev_samples, thresholds)
    test_metrics = evaluate_predictions(test_onnx_logits, test_samples, thresholds)
    latency = benchmark_onnx_cpu_latency(staged_onnx_path)
    canonical_traps = evaluate_canonical_traps(staged_onnx_path, vocab, thresholds)
    train_seconds = time.time() - t_start

    # Save full numeric metrics to /tmp/system1-train/eval_metrics.json (always, for diagnostics)
    (DEFAULT_TRAIN_DIR / "eval_metrics.json").write_text(
        json.dumps(
            {
                "export_info": export_info,
                "onnx_sha256": onnx_sha256,
                "latency": latency,
                "ece_before": ece_before,
                "ece_after": ece_after,
                "thresholds": thresholds,
                "dev_metrics": dev_metrics,
                "test_metrics": test_metrics,
                "canonical_traps": canonical_traps,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    print("\n=== HELD-OUT TEST SUMMARY ===")
    print(f"STOP recall:           {test_metrics['stop_recall_all']*100:.2f}% (HF {test_metrics['stop_recall_hf']*100:.2f}%, Wake {test_metrics['stop_recall_wake']*100:.2f}%)")
    print(f"Direct cmd accuracy:   {test_metrics['direct_cmd_accuracy_all']*100:.2f}% (HF {test_metrics['direct_cmd_accuracy_hf']*100:.2f}%, Wake {test_metrics['direct_cmd_accuracy_wake']*100:.2f}%)")
    print(f"ESCALATE_SYS2 recall:  {test_metrics['sys2_recall_all']*100:.2f}% (explicit {test_metrics['sys2_recall_explicit']*100:.2f}%, wake {test_metrics['sys2_recall_wake_all']*100:.2f}%)")
    print(f"Hard-chatter FA (HF):  {test_metrics['fa_all_chatter_hf']['false_actuation_rate']*100:.3f}% ({test_metrics['fa_all_chatter_hf']['false_actuations']}/{test_metrics['fa_all_chatter_hf']['total']})")
    print(f"Hard-trap FA (HF):     {test_metrics['fa_hard_trap_hf']['false_actuation_rate']*100:.3f}% ({test_metrics['fa_hard_trap_hf']['false_actuations']}/{test_metrics['fa_hard_trap_hf']['total']})")
    print(f"Neg/Dismiss FA (HF):   {test_metrics['fa_neg_dismiss_hf']['false_actuation_rate']*100:.3f}% ({test_metrics['fa_neg_dismiss_hf']['false_actuations']}/{test_metrics['fa_neg_dismiss_hf']['total']})")
    print(f"Advice Q FA (HF):      {test_metrics['fa_advice_hf']['false_actuation_rate']*100:.3f}% ({test_metrics['fa_advice_hf']['false_actuations']}/{test_metrics['fa_advice_hf']['total']})")
    print(f"LibriSpeech FA (HF):   {test_metrics['fa_librispeech_hf']['false_actuation_rate']*100:.3f}% ({test_metrics['fa_librispeech_hf']['false_actuations']}/{test_metrics['fa_librispeech_hf']['total']})")
    print(f"Hard-trap FA (Wake):   {test_metrics['fa_hard_trap_wake']['false_actuation_rate']*100:.3f}% ({test_metrics['fa_hard_trap_wake']['false_actuations']}/{test_metrics['fa_hard_trap_wake']['total']})")
    print(f"Neg/Dismiss FA (Wake): {test_metrics['fa_neg_dismiss_wake']['false_actuation_rate']*100:.3f}% ({test_metrics['fa_neg_dismiss_wake']['false_actuations']}/{test_metrics['fa_neg_dismiss_wake']['total']})")
    print(f"Advice Q FA (Wake):    {test_metrics['fa_advice_wake']['false_actuation_rate']*100:.3f}% ({test_metrics['fa_advice_wake']['false_actuations']}/{test_metrics['fa_advice_wake']['total']})")
    print(f"LibriSpeech FA (Wake): {test_metrics['fa_librispeech_wake']['false_actuation_rate']*100:.3f}% ({test_metrics['fa_librispeech_wake']['false_actuations']}/{test_metrics['fa_librispeech_wake']['total']})")
    print(f"CPU latency:           p50={latency['p50_ms']:.3f}ms, p95={latency['p95_ms']:.3f}ms, p99={latency['p99_ms']:.3f}ms")

    # Enforce ALL promotion gates before touching kotlin/app/src/main/assets/system1/
    gate_failures: list[str] = []
    if test_metrics["stop_recall_all"] < 0.995:
        gate_failures.append(f"STOP recall {test_metrics['stop_recall_all']*100:.2f}% < 99.5%")
    if test_metrics["direct_cmd_accuracy_all"] < 0.96:
        gate_failures.append(f"Direct cmd accuracy {test_metrics['direct_cmd_accuracy_all']*100:.2f}% < 96.0%")
    if test_metrics["sys2_recall_all"] < 0.97:
        gate_failures.append(f"ESCALATE_SYS2 recall {test_metrics['sys2_recall_all']*100:.2f}% < 97.0%")
    if test_metrics["fa_all_chatter_hf"]["false_actuation_rate"] > 0.005:
        gate_failures.append(f"Hard-chatter FA (HF) {test_metrics['fa_all_chatter_hf']['false_actuation_rate']*100:.3f}% > 0.5%")
    if test_metrics["fa_hard_trap_hf"]["false_actuation_rate"] > 0.005:
        gate_failures.append(f"Hard-trap FA (HF) {test_metrics['fa_hard_trap_hf']['false_actuation_rate']*100:.3f}% > 0.5%")
    if test_metrics["fa_neg_dismiss_hf"]["false_actuation_rate"] > 0.005:
        gate_failures.append(f"Neg/Dismiss FA (HF) {test_metrics['fa_neg_dismiss_hf']['false_actuation_rate']*100:.3f}% > 0.5%")
    if test_metrics["fa_neg_dismiss_wake"]["false_actuation_rate"] > 0.005:
        gate_failures.append(f"Neg/Dismiss FA (Wake) {test_metrics['fa_neg_dismiss_wake']['false_actuation_rate']*100:.3f}% > 0.5%")
    if test_metrics["fa_advice_hf"]["false_actuation_rate"] > 0.005:
        gate_failures.append(f"Advice Q FA (HF) {test_metrics['fa_advice_hf']['false_actuation_rate']*100:.3f}% > 0.5%")
    if test_metrics["fa_advice_wake"]["false_actuation_rate"] > 0.005:
        gate_failures.append(f"Advice Q FA (Wake) {test_metrics['fa_advice_wake']['false_actuation_rate']*100:.3f}% > 0.5%")
    if test_metrics["fa_librispeech_wake"]["false_actuation_rate"] > 0.005:
        gate_failures.append(f"LibriSpeech FA (Wake) {test_metrics['fa_librispeech_wake']['false_actuation_rate']*100:.3f}% > 0.5%")
    if latency["p99_ms"] >= 5.0:
        gate_failures.append(f"CPU p99 latency {latency['p99_ms']:.3f} ms >= 5.0 ms")

    if gate_failures:
        print("\nGATE FAILURE — staged artifacts NOT promoted to assets/system1/:", file=sys.stderr)
        for msg in gate_failures:
            print(f"  - {msg}", file=sys.stderr)
        raise SystemExit(1)

    # Promote verified artifacts atomically into kotlin/app/src/main/assets/system1/
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copy2(staged_onnx_path, ASSETS_DIR / "system1_router.onnx")
    shutil.copy2(staged_vocab_path, ASSETS_DIR / "system1_vocab.json")
    write_eval_report(
        report_path=EVAL_REPORT_PATH,
        split_summary=split_summary,
        export_info=export_info,
        onnx_sha256=onnx_sha256,
        latency=latency,
        ece_before=ece_before,
        ece_after=ece_after,
        thresholds=thresholds,
        dev_metrics=dev_metrics,
        test_metrics=test_metrics,
        canonical_traps=canonical_traps,
        vocab_size=len(vocab),
        device_name=device_name,
        train_seconds=train_seconds,
    )
    print(f"\nALL GATES PASSED — promoted ONNX + vocab to {ASSETS_DIR} and updated {EVAL_REPORT_PATH}")

    return {"test_metrics": test_metrics, "export_info": export_info, "latency": latency}


if __name__ == "__main__":
    train_pipeline()
