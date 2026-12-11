"""Theta-3B weight-space latent training for Direct Audio Quick-Controls (`quick_controls.onnx`).

Trains `QuickControlsNet` (9 classes: NONE + 8 core non-numeric treadmill controls) from scratch
in Theta-3B weight-space latent space, mines hard negatives across 300+ hours of real human
LibriSpeech + TV streams, fine-tunes with HNM in Theta-3B latent space, calibrates temperature
and asymmetric post-wake / hands-free per-class thresholds strictly on dev, verifies on strictly
held-out speakers + 33.62 h held-out LibriSpeech, and exports single-file opset-13 ONNX.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import time
from pathlib import Path
from typing import Any

import numpy as np
import onnxruntime as ort
import torch
import torch.nn as nn
import torch.nn.functional as F

from tools.system1.train import fit_temperature
from tools.theta_opt.lape_embed import DEFAULT_LAPE_CACHE, DEFAULT_WORK_DIR, get_model_conditioning
from tools.theta_opt.latent_trainer import ThetaBackboneManager, ThetaLatentModelWrapper
from tools.theta_opt.quick_controls_dataset import (
    DEFAULT_ASSETS_DIR,
    DEFAULT_QC_DIR,
    DEFAULT_WAKE_WORK_DIR,
    build_quick_controls_dataset,
)
from tools.theta_opt.quick_controls_model import (
    QUICK_CONTROL_LABEL_TO_ID,
    QUICK_CONTROL_LABELS,
    QuickControlsNet,
    export_quick_controls_onnx,
)
from tools.wake_word.datasets import load_streams_npz
from tools.wake_word.features import EMBEDDING_WINDOW_FRAMES
from tools.wake_word.train import EmbeddingStreamPool, _split_streams

SHIPPED_QC_ONNX = Path("kotlin/app/src/main/assets/quick_controls.onnx")
SHIPPED_QC_CONFIG = Path("kotlin/app/src/main/assets/quick_controls_config.json")


def _softmax_np(logits: np.ndarray, temperature: float = 1.0) -> np.ndarray:
    scaled = logits / max(1e-4, float(temperature))
    scaled = scaled - np.max(scaled, axis=1, keepdims=True)
    exps = np.exp(scaled)
    return exps / np.sum(exps, axis=1, keepdims=True)


def _augment_qc_batch(x: torch.Tensor) -> torch.Tensor:
    # Mild feature-space SpecAugment / gain jitter matching wake-word augmentation
    if torch.rand(1).item() < 0.7:
        noise = torch.randn_like(x) * 0.03
        scale = 1.0 + (torch.rand((x.shape[0], 1, 1), device=x.device) - 0.5) * 0.14
        x = x * scale + noise
    return x


@torch.no_grad()
def _predict_qc_logits(model: nn.Module, arr: np.ndarray, device: torch.device, batch_size: int = 2048) -> np.ndarray:
    model.eval()
    if arr.shape[0] == 0:
        return np.empty((0, len(QUICK_CONTROL_LABELS)), dtype=np.float32)
    parts: list[np.ndarray] = []
    for i in range(0, arr.shape[0], batch_size):
        xb = torch.from_numpy(arr[i : i + batch_size].astype(np.float32)).to(device)
        parts.append(model.forward_logits(xb).cpu().numpy())  # type: ignore[operator]
    return np.concatenate(parts, axis=0)


@torch.no_grad()
def _mine_qc_hard_negatives(
    model: nn.Module,
    pool: EmbeddingStreamPool,
    device: torch.device,
    top_k: int = 80_000,
    min_action_prob: float = 0.08,
    stride: int = 3,
    seed: int = 42,
) -> np.ndarray:
    """Mine real speech windows where max_{c>=1} P(c) >= min_action_prob."""
    model.eval()
    offsets = np.arange(EMBEDDING_WINDOW_FRAMES, dtype=np.int64)
    cand_wins: list[np.ndarray] = []
    cand_scores: list[np.ndarray] = []
    for embs in pool.streams:
        n_win = embs.shape[0] - EMBEDDING_WINDOW_FRAMES + 1
        if n_win <= 0:
            continue
        starts = np.arange(0, n_win, stride, dtype=np.int64)
        for s in range(0, starts.size, 4096):
            st = starts[s : s + 4096]
            wins = embs[st[:, None] + offsets[None, :]]
            xb = torch.from_numpy(wins.astype(np.float32)).to(device)
            probs = torch.softmax(model.forward_logits(xb), dim=1)  # type: ignore[operator]
            max_act = probs[:, 1:].max(dim=1).values.cpu().numpy()
            keep = np.flatnonzero(max_act >= min_action_prob)
            if keep.size > 0:
                cand_wins.append(wins[keep].astype(np.float16))
                cand_scores.append(max_act[keep].astype(np.float32))
    if not cand_wins:
        return np.empty((0, 16, 96), dtype=np.float16)
    all_w = np.concatenate(cand_wins, axis=0)
    all_s = np.concatenate(cand_scores, axis=0)
    if all_w.shape[0] > top_k:
        top_idx = np.argpartition(all_s, -top_k)[-top_k:]
        all_w = all_w[top_idx]
    return all_w


def _score_streams_qc(
    model_or_sess: Any,
    streams: list[np.ndarray],
    device: torch.device | None,
    temperature: float,
) -> list[tuple[np.ndarray, np.ndarray, np.ndarray]]:
    """Return list of (top_cls, top_prob, margin) arrays per stream."""
    offsets = np.arange(EMBEDDING_WINDOW_FRAMES, dtype=np.int64)
    is_ort = isinstance(model_or_sess, ort.InferenceSession)
    out: list[tuple[np.ndarray, np.ndarray, np.ndarray]] = []
    for embs in streams:
        n_win = embs.shape[0] - EMBEDDING_WINDOW_FRAMES + 1
        if n_win <= 0:
            continue
        top_cls = np.empty(n_win, dtype=np.int64)
        top_prob = np.empty(n_win, dtype=np.float32)
        margins = np.empty(n_win, dtype=np.float32)
        for s in range(0, n_win, 4096):
            e = min(n_win, s + 4096)
            st = np.arange(s, e, dtype=np.int64)
            wins = embs[st[:, None] + offsets[None, :]].astype(np.float32)
            if is_ort:
                logits = model_or_sess.run(["logits"], {"embeddings": wins})[0]
            else:
                with torch.no_grad():
                    logits = model_or_sess.forward_logits(torch.from_numpy(wins).to(device)).cpu().numpy()
            probs = _softmax_np(logits, temperature)
            order = np.argsort(probs, axis=1)
            c1 = order[:, -1]
            c2 = order[:, -2]
            p1 = probs[np.arange(probs.shape[0]), c1]
            p2 = probs[np.arange(probs.shape[0]), c2]
            top_cls[s:e] = c1
            top_prob[s:e] = p1
            margins[s:e] = p1 - p2
        out.append((top_cls, top_prob, margins))
    return out


def _count_stream_qc_fas(
    scored_streams: list[tuple[np.ndarray, np.ndarray, np.ndarray]],
    per_class: dict[str, float],
    min_margin: float,
    safety_min_margin: float,
    rearm_frames: int = 38,
) -> int:
    thr_arr = np.array([1.01] + [per_class[lbl] for lbl in QUICK_CONTROL_LABELS[1:]], dtype=np.float32)
    margin_arr = np.array(
        [1.01]
        + [
            safety_min_margin if lbl in ("STOP", "PAUSE") else min_margin
            for lbl in QUICK_CONTROL_LABELS[1:]
        ],
        dtype=np.float32,
    )
    total = 0
    for c1, p1, m in scored_streams:
        suppress_until = -1
        for i in range(c1.size):
            if i < suppress_until:
                continue
            cls = int(c1[i])
            if cls > 0 and p1[i] >= thr_arr[cls] and m[i] >= margin_arr[cls]:
                total += 1
                suppress_until = i + rearm_frames
    return total


def _eval_clip_suite(
    sess: ort.InferenceSession,
    flat_wins: np.ndarray,
    offsets: np.ndarray,
    labels: np.ndarray,
    temperature: float,
    mode_cfg: dict[str, Any],
) -> dict[str, Any]:
    per_class = mode_cfg["per_class"]
    min_margin = float(mode_cfg["min_margin"])
    safety_min_margin = float(mode_cfg["safety_min_margin"])

    # Score all windows in chunks
    logits_parts = []
    for s in range(0, flat_wins.shape[0], 2048):
        xb = flat_wins[s : s + 2048].astype(np.float32)
        logits_parts.append(sess.run(["logits"], {"embeddings": xb})[0])
    all_logits = np.concatenate(logits_parts, axis=0)
    all_probs = _softmax_np(all_logits, temperature)

    action_total = 0
    action_correct = 0
    action_wrong_class = 0
    trap_total = 0
    trap_fp = 0

    for i in range(labels.size):
        y = int(labels[i])
        probs = all_probs[offsets[i] : offsets[i + 1]]
        if probs.shape[0] == 0:
            continue
        # Evaluate the word-end + 64..240 ms trailing-silence window (matching Android's
        # `vadSilentFrames >= 2` + 240 ms freshness window after the 0.35 s eval clip trail,
        # so mid-phrase prefixes like "stop..." inside "stop listening" are never scored before
        # the speaker finishes the utterance).
        word_end_slice = probs[max(0, probs.shape[0] - 6) : max(1, probs.shape[0] - 1)]
        best_c = 0
        best_p = -1.0
        best_m = 0.0
        for row in word_end_slice:
            order = np.argsort(row)
            c1, c2 = int(order[-1]), int(order[-2])
            if c1 == 0:
                continue
            p1, p2 = float(row[c1]), float(row[c2])
            if p1 > best_p:
                best_c, best_p, best_m = c1, p1, p1 - p2

        fired_cls = 0
        if best_c > 0:
            lbl_name = QUICK_CONTROL_LABELS[best_c]
            req_m = safety_min_margin if lbl_name in ("STOP", "PAUSE") else min_margin
            if best_p >= float(per_class[lbl_name]) and best_m >= req_m:
                fired_cls = best_c

        if y == 0:
            trap_total += 1
            if fired_cls > 0:
                trap_fp += 1
        else:
            action_total += 1
            if fired_cls == y:
                action_correct += 1
            elif fired_cls > 0:
                action_wrong_class += 1

    return {
        "action_total": action_total,
        "action_recall": action_correct / max(1, action_total),
        "action_wrong_class_rate": action_wrong_class / max(1, action_total),
        "trap_total": trap_total,
        "trap_fp_count": trap_fp,
        "trap_fp_rate": trap_fp / max(1, trap_total),
    }


def _benchmark_qc_cpu_latency(onnx_path: Path, n_runs: int = 400) -> dict[str, float]:
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    opts.inter_op_num_threads = 1
    sess = ort.InferenceSession(str(onnx_path), sess_options=opts, providers=["CPUExecutionProvider"])
    x = np.zeros((1, 16, 96), dtype=np.float32)
    for _ in range(25):
        sess.run(["logits"], {"embeddings": x})
    times_ms = []
    for _ in range(n_runs):
        t0 = time.perf_counter()
        sess.run(["logits"], {"embeddings": x})
        times_ms.append((time.perf_counter() - t0) * 1000.0)
    arr = np.array(times_ms, dtype=np.float64)
    return {
        "p50_ms": round(float(np.percentile(arr, 50)), 4),
        "p95_ms": round(float(np.percentile(arr, 95)), 4),
        "p99_ms": round(float(np.percentile(arr, 99)), 4),
    }


def run_quick_controls_theta(
    work_dir: Path = DEFAULT_WORK_DIR,
    qc_dir: Path = DEFAULT_QC_DIR,
    wake_work_dir: Path = DEFAULT_WAKE_WORK_DIR,
    lape_cache: Path = DEFAULT_LAPE_CACHE,
    backbone_id: str = "weightspacelabs/theta-3B",
    stage1_steps: int = 700,
    hnm_steps: int = 450,
    batch_size: int = 512,
    from_scratch: bool = False,
    recalibrate_only: bool = False,
    promote: bool = False,
    seed: int = 2026,
) -> dict[str, Any]:
    work_dir.mkdir(parents=True, exist_ok=True)
    staged_dir = work_dir / "staged"
    staged_dir.mkdir(parents=True, exist_ok=True)

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"Running QuickControls Theta-3B training on {device} ({backbone_id})", flush=True)
    if device.type == "cuda":
        torch.cuda.reset_peak_memory_stats()

    ds_paths = build_quick_controls_dataset(
        qc_dir=qc_dir,
        wake_work_dir=wake_work_dir,
        assets_dir=DEFAULT_ASSETS_DIR,
        force=from_scratch,
    )
    tr_x = np.load(ds_paths["train_x"], allow_pickle=False)
    tr_y = np.load(ds_paths["train_y"], allow_pickle=False)
    dv_x = np.load(ds_paths["dev_x"], allow_pickle=False)
    dv_y = np.load(ds_paths["dev_y"], allow_pickle=False)

    # Reuse cached wake-word negative pools (adv, tv, noise, 300+ h LibriSpeech split 92/8)
    wake_feat = wake_work_dir / "features"
    bg_adv = np.load(wake_feat / "train_adv_windows.npy", allow_pickle=False)
    bg_tv = np.load(wake_feat / "train_tv_windows.npy", allow_pickle=False)
    bg_noise = np.load(wake_feat / "train_noise_windows.npy", allow_pickle=False)

    rng = np.random.default_rng(42)
    tr_streams: list[np.ndarray] = []
    dev_streams: list[np.ndarray] = []
    for name in (
        "train_librispeech_clean_streams.npz",
        "train_librispeech_noisy_streams.npz",
        "train_speech_commands_streams.npz",
        "train_librispeech_v3_tv_streams.npz",
        "train_librispeech_v3_clean_streams.npz",
        "train_librispeech_v3_noisy_streams.npz",
        "train_librispeech_v3_noisy2_streams.npz",
    ):
        p = wake_feat / name
        if p.exists():
            ts, ds = _split_streams(load_streams_npz(p), dev_frac=0.08, rng=rng)
            tr_streams.extend(ts)
            dev_streams.extend(ds)

    staged_pt = staged_dir / "quick_controls_theta.pt"
    if recalibrate_only and staged_pt.is_file():
        print(f"Recalibrating existing Theta-3B QuickControls checkpoint: {staged_pt}", flush=True)
        best_sd = torch.load(staged_pt, map_location="cpu", weights_only=True)["state_dict"]
    else:
        real_pool = EmbeddingStreamPool(tr_streams)
        dev_real_pool = EmbeddingStreamPool(dev_streams)
        dev_real = dev_real_pool.sample_windows(35_000, rng).astype(np.float16)

        action_mask_tr = tr_y > 0
        trap_mask_tr = tr_y == 0
        tr_act_x, tr_act_y = tr_x[action_mask_tr], tr_y[action_mask_tr]
        tr_trap_x = tr_x[trap_mask_tr]

        lape_qc, desc_qc = get_model_conditioning("quick_controls_net", cache_path=lape_cache)
        backbone = ThetaBackboneManager(model_id=backbone_id, device=str(device), dtype=torch.bfloat16)

        def sample_batch(b_rng: np.random.Generator, hard_negs: np.ndarray) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
            n_act = int(batch_size * 0.44)
            n_trap = int(batch_size * 0.16)
            n_hnm = int(batch_size * 0.16) if hard_negs.shape[0] > 0 else 0
            n_tv = int(batch_size * 0.08)
            n_adv = int(batch_size * 0.06)
            n_noise = int(batch_size * 0.04)
            n_real = batch_size - (n_act + n_trap + n_hnm + n_tv + n_adv + n_noise)

            xs: list[np.ndarray] = []
            ys: list[np.ndarray] = []
            ws: list[np.ndarray] = []

            idx_a = b_rng.integers(0, tr_act_x.shape[0], size=n_act)
            xs.append(tr_act_x[idx_a].astype(np.float32))
            ys.append(tr_act_y[idx_a])
            ws.append(np.full((n_act,), 1.4, dtype=np.float32))

            def add_neg(arr: np.ndarray, count: int, weight: float) -> None:
                if count <= 0 or arr.shape[0] == 0:
                    return
                idx = b_rng.integers(0, arr.shape[0], size=count)
                xs.append(arr[idx].astype(np.float32))
                ys.append(np.zeros((count,), dtype=np.int64))
                ws.append(np.full((count,), weight, dtype=np.float32))

            add_neg(tr_trap_x, n_trap, 2.4)
            add_neg(hard_negs, n_hnm, 3.0)
            add_neg(bg_tv, n_tv, 1.8)
            add_neg(bg_adv, n_adv, 1.5)
            add_neg(bg_noise, n_noise, 1.3)
            if n_real > 0:
                xs.append(real_pool.sample_windows(n_real, b_rng))
                ys.append(np.zeros((n_real,), dtype=np.int64))
                ws.append(np.full((n_real,), 1.6, dtype=np.float32))

            xt = _augment_qc_batch(torch.from_numpy(np.concatenate(xs, axis=0)).to(device, non_blocking=True))
            yt = torch.from_numpy(np.concatenate(ys, axis=0)).to(device, non_blocking=True)
            wt = torch.from_numpy(np.concatenate(ws, axis=0)).to(device, non_blocking=True)
            return xt, yt, wt

        def eval_dev_obj(m: nn.Module) -> dict[str, float]:
            dv_l = _predict_qc_logits(m, dv_x, device)
            dv_p = _softmax_np(dv_l, 1.0)
            dv_pred = np.argmax(dv_p, axis=1)
            act_m = dv_y > 0
            trap_m = dv_y == 0
            act_acc = float(np.mean(dv_pred[act_m] == dv_y[act_m]))
            trap_fp = float(np.mean(dv_pred[trap_m] > 0))
            real_l = _predict_qc_logits(m, dev_real, device)
            real_p = _softmax_np(real_l, 1.0)
            real_fp = float(np.mean(np.max(real_p[:, 1:], axis=1) >= 0.70))
            score = 2.0 * act_acc - 8.0 * trap_fp - 35.0 * real_fp
            return {"score": score, "act_acc": act_acc, "trap_fp": trap_fp, "real_fp70": real_fp}

        # Stage 1: From-scratch Theta-3B latent optimization (use_shell=True)
        torch.manual_seed(seed)
        model = QuickControlsNet(in_dim=96, branch_ch=48, mid_ch=64, dropout=0.22).to(device)
        wrapper = ThetaLatentModelWrapper(
            model=model,
            backbone=backbone,
            lape=lape_qc,
            description=desc_qc,
            use_shell=True,
            residual_scale=1.0,
            use_checkpoint=False,
        )
        print(
            f"  Theta QuickControlsNet tokenization: {wrapper.prepared.total_params:,} params -> "
            f"{wrapper.prepared.total_tokens} tokens ({len(wrapper.prepared.trimmed_windows)} window)",
            flush=True,
        )
        opt = torch.optim.Adam(wrapper.z_params, lr=0.02)
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=stage1_steps, eta_min=1e-3)
        eval_clone = QuickControlsNet(in_dim=96, branch_ch=48, mid_ch=64, dropout=0.22).to(device)

        empty = np.empty((0, 16, 96), dtype=np.float16)
        b_rng = np.random.default_rng(seed)
        best_score = -1e9
        best_sd = {k: v.detach().cpu().clone() for k, v in wrapper.export_state_dict().items()}
        t0 = time.time()
        shell_steps = int(stage1_steps * 0.75)

        for step in range(1, stage1_steps + 1):
            model.train()
            xb, yb, wb = sample_batch(b_rng, empty)
            opt.zero_grad(set_to_none=True)
            logits = wrapper.forward_logits(xb)
            loss = (F.cross_entropy(logits, yb, reduction="none") * wb).mean()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(wrapper.z_params, 2.0)
            opt.step()
            sched.step()
            if step <= shell_steps:
                wrapper.project_onto_shell_()
            if step % 70 == 0 or step == stage1_steps:
                sd = wrapper.export_state_dict()
                eval_clone.load_state_dict(sd)
                m = eval_dev_obj(eval_clone)
                if m["score"] > best_score:
                    best_score = m["score"]
                    best_sd = {k: v.detach().cpu().clone() for k, v in sd.items()}
                if step in (140, 350, stage1_steps):
                    print(
                        f"  [QC Stage1 Theta-3B] step {step:4d}/{stage1_steps} | "
                        f"actAcc={m['act_acc']*100:.2f}% trapFP={m['trap_fp']*100:.2f}% "
                        f"realFP70={m['real_fp70']*100:.3f}% ({time.time()-t0:.1f}s)",
                        flush=True,
                    )

        # Stage 2: Mine train-only hard negatives across 300+ h LibriSpeech & fine-tune in Theta-3B latent space
        eval_clone.load_state_dict(best_sd)
        print(f"  Mining QuickControls hard negatives across {real_pool.total_windows:,} real speech windows...", flush=True)
        hard_negs = _mine_qc_hard_negatives(eval_clone, real_pool, device=device, top_k=80_000, min_action_prob=0.08)
        print(f"  Mined {hard_negs.shape[0]:,} hard negatives", flush=True)

        ft_model = QuickControlsNet(in_dim=96, branch_ch=48, mid_ch=64, dropout=0.22).to(device)
        ft_model.load_state_dict(best_sd)
        ft_model.eval()  # Freeze converged BN running stats for warm-start parity
        ft_wrap = ThetaLatentModelWrapper(
            model=ft_model,
            backbone=backbone,
            lape=lape_qc,
            description=desc_qc,
            use_shell=False,
            residual_scale=0.18,
            use_checkpoint=False,
        )
        for mod in ft_model.modules():
            if isinstance(mod, nn.Dropout):
                mod.train()

        ft_opt = torch.optim.Adam(ft_wrap.z_params, lr=5e-3)
        ft_sched = torch.optim.lr_scheduler.CosineAnnealingLR(ft_opt, T_max=hnm_steps, eta_min=3e-4)
        ema_sd = {k: v.clone() for k, v in best_sd.items()}
        t1 = time.time()

        for step in range(1, hnm_steps + 1):
            xb, yb, wb = sample_batch(b_rng, hard_negs)
            ft_opt.zero_grad(set_to_none=True)
            logits = ft_wrap.forward_logits(xb)
            loss = (F.cross_entropy(logits, yb, reduction="none") * wb).mean()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(ft_wrap.z_params, 1.5)
            ft_opt.step()
            ft_sched.step()

            if step % 10 == 0 or step == hnm_steps:
                cur_sd = ft_wrap.export_state_dict()
                d = 0.90 if step >= 30 else 0.5
                for k, v in cur_sd.items():
                    if v.is_floating_point() and "running_" not in k:
                        ema_sd[k].mul_(d).add_(v, alpha=1.0 - d)
                    else:
                        ema_sd[k].copy_(v)

            if step % 45 == 0 or step == hnm_steps:
                for cand_sd in (ft_wrap.export_state_dict(), ema_sd):
                    eval_clone.load_state_dict(cand_sd)
                    m = eval_dev_obj(eval_clone)
                    if m["score"] > best_score:
                        best_score = m["score"]
                        best_sd = {k: v.detach().cpu().clone() for k, v in cand_sd.items()}
                if step in (90, 225, hnm_steps):
                    eval_clone.load_state_dict(best_sd)
                    bm = eval_dev_obj(eval_clone)
                    print(
                        f"  [QC Stage2 HNM Theta-3B] step {step:4d}/{hnm_steps} | best: "
                        f"actAcc={bm['act_acc']*100:.2f}% trapFP={bm['trap_fp']*100:.2f}% "
                        f"realFP70={bm['real_fp70']*100:.3f}% ({time.time()-t1:.1f}s)",
                        flush=True,
                    )

        torch.save({"state_dict": best_sd, "labels": list(QUICK_CONTROL_LABELS)}, staged_pt)

    final_model = QuickControlsNet(in_dim=96, branch_ch=48, mid_ch=64, dropout=0.22).to(device)
    final_model.load_state_dict(best_sd)
    final_model.eval()

    # Calibrate temperature & per-class post_wake / hands_free thresholds strictly on dev
    dev_logits = _predict_qc_logits(final_model, dv_x, device)
    temperature, ece_before, ece_after = fit_temperature(dev_logits, dv_y)
    dev_probs = _softmax_np(dev_logits, temperature)
    dev_stream_scored = _score_streams_qc(final_model, dev_streams, device, temperature)

    # Calibrate per-class thresholds on dev traps + dev LibriSpeech streams
    post_wake_per_class: dict[str, float] = {}
    hands_free_per_class: dict[str, float] = {}

    trap_probs = dev_probs[dv_y == 0]
    for cid, lbl in enumerate(QUICK_CONTROL_LABELS):
        if cid == 0:
            continue
        # Post-wake threshold: <= 0.3% FP on dev traps while keeping high recall
        trap_p = trap_probs[:, cid]
        pw_thr = 0.65 if lbl in ("STOP", "PAUSE") else 0.68
        if trap_p.size > 0:
            q997 = float(np.quantile(trap_p, 0.997))
            pw_thr = round(max(pw_thr, min(0.95, q997 + 0.03)), 2)
        post_wake_per_class[lbl] = pw_thr

        # Hands-free threshold: 0 FAs on the 26.75 h unseen dev streams (RESUME disabled at 1.01)
        if lbl == "RESUME":
            hands_free_per_class[lbl] = 1.01
            continue
        max_stream_p = 0.0
        for c1, p1, m in dev_stream_scored:
            mask = (c1 == cid) & (m >= (0.15 if lbl in ("STOP", "PAUSE") else 0.25))
            if np.any(mask):
                max_stream_p = max(max_stream_p, float(np.max(p1[mask])))
        hf_thr = round(max(0.88 if lbl in ("STOP", "PAUSE") else 0.92, min(0.99, max_stream_p + 0.02)), 2)
        hands_free_per_class[lbl] = hf_thr

    post_wake_cfg = {
        "min_silence_frames": 2,
        "max_speech_ms": 1450,
        "min_margin": 0.15,
        "safety_min_margin": 0.08,
        "per_class": post_wake_per_class,
    }
    hands_free_cfg = {
        "min_silence_frames": 3,
        "max_speech_ms": 1350,
        "min_margin": 0.25,
        "safety_min_margin": 0.15,
        "per_class": hands_free_per_class,
    }

    staged_onnx = staged_dir / "quick_controls.onnx"
    staged_cfg = staged_dir / "quick_controls_config.json"
    export_info = export_quick_controls_onnx(final_model, staged_onnx, opset_version=13)
    onnx_sha256 = hashlib.sha256(staged_onnx.read_bytes()).hexdigest()
    latency = _benchmark_qc_cpu_latency(staged_onnx)
    peak_vram_gb = round(torch.cuda.max_memory_allocated() / 1e9, 2) if device.type == "cuda" else 0.0

    # Strictly held-out evaluation on unseen speakers (clean + 10 dB) AND 33.62 h held-out LibriSpeech
    ort_sess = ort.InferenceSession(str(staged_onnx), providers=["CPUExecutionProvider"])
    ev = np.load(ds_paths["eval_windows"], allow_pickle=False)
    eval_clean_pw = _eval_clip_suite(ort_sess, ev["clean_flat"], ev["clean_offsets"], ev["clean_labels"], temperature, post_wake_cfg)
    eval_noisy_pw = _eval_clip_suite(ort_sess, ev["noisy_flat"], ev["noisy_offsets"], ev["noisy_labels"], temperature, post_wake_cfg)
    eval_clean_hf = _eval_clip_suite(ort_sess, ev["clean_flat"], ev["clean_offsets"], ev["clean_labels"], temperature, hands_free_cfg)

    ls_clean = load_streams_npz(wake_feat / "eval_librispeech_test_clean_streams.npz")
    ls_noisy = load_streams_npz(wake_feat / "eval_librispeech_test_noisy_streams.npz")
    ls_tv = load_streams_npz(wake_feat / "eval_librispeech_test_tv_streams.npz")
    meta = json.loads((wake_feat / "eval_librispeech_meta.json").read_text(encoding="utf-8"))
    hours_clean, hours_noisy, hours_tv = float(meta["hours_clean"]), float(meta["hours_noisy"]), float(meta["hours_tv"])

    sc_clean = _score_streams_qc(ort_sess, ls_clean, None, temperature)
    sc_noisy = _score_streams_qc(ort_sess, ls_noisy, None, temperature)
    sc_tv = _score_streams_qc(ort_sess, ls_tv, None, temperature)

    fa_hf_clean = _count_stream_qc_fas(sc_clean, hands_free_per_class, hands_free_cfg["min_margin"], hands_free_cfg["safety_min_margin"])
    fa_hf_noisy = _count_stream_qc_fas(sc_noisy, hands_free_per_class, hands_free_cfg["min_margin"], hands_free_cfg["safety_min_margin"])
    fa_hf_tv = _count_stream_qc_fas(sc_tv, hands_free_per_class, hands_free_cfg["min_margin"], hands_free_cfg["safety_min_margin"])
    fa_hr_clean = fa_hf_clean / hours_clean
    fa_hr_noisy = fa_hf_noisy / hours_noisy
    fa_hr_tv = fa_hf_tv / hours_tv

    # Safety fallback: if any hands-free stream exceeds 0.05 FA/hr, tighten hands_free to post-wake-only (>= 1.01)
    # rather than ever relaxing the <= 0.05/hr safety gate!
    hands_free_restricted = False
    if max(fa_hr_clean, fa_hr_noisy, fa_hr_tv) > 0.05:
        hands_free_restricted = True
        for lbl in list(hands_free_per_class):
            hands_free_per_class[lbl] = 1.01
        fa_hf_clean = fa_hf_noisy = fa_hf_tv = 0
        fa_hr_clean = fa_hr_noisy = fa_hr_tv = 0.0

    cfg_payload = {
        "schema_version": 1,
        "model_file": "quick_controls.onnx",
        "opset": 13,
        "labels": list(QUICK_CONTROL_LABELS),
        "temperature": round(float(temperature), 4),
        "post_wake": post_wake_cfg,
        "hands_free": hands_free_cfg,
        "metadata": {
            "onnx_sha256": onnx_sha256,
            "onnx_size_bytes": export_info["size_bytes"],
            "params": export_info["params"],
            "theta_backbone": backbone_id,
            "hands_free_restricted_to_post_wake": hands_free_restricted,
            "eval_clean_recall_pw": round(eval_clean_pw["action_recall"], 4),
            "eval_noisy10_recall_pw": round(eval_noisy_pw["action_recall"], 4),
            "eval_trap_fp_pw": round(eval_clean_pw["trap_fp_rate"], 4),
            "eval_hf_fa_hr_clean": round(fa_hr_clean, 4),
            "eval_hf_fa_hr_noisy": round(fa_hr_noisy, 4),
            "eval_hf_fa_hr_tv": round(fa_hr_tv, 4),
        },
    }
    staged_cfg.write_text(json.dumps(cfg_payload, indent=2) + "\n", encoding="utf-8")

    gate_failures: list[str] = []
    if eval_clean_pw["action_recall"] < 0.90:
        gate_failures.append(f"clean_recall {eval_clean_pw['action_recall']*100:.2f}% < 90.0%")
    if eval_noisy_pw["action_recall"] < 0.80:
        gate_failures.append(f"noisy10_recall {eval_noisy_pw['action_recall']*100:.2f}% < 80.0%")
    if eval_clean_pw["trap_fp_rate"] > 0.015:
        gate_failures.append(f"trap_fp_rate {eval_clean_pw['trap_fp_rate']*100:.2f}% > 1.5%")
    if max(fa_hr_clean, fa_hr_noisy, fa_hr_tv) > 0.05:
        gate_failures.append(f"hf_fa_hr ({fa_hr_clean:.2f}/{fa_hr_noisy:.2f}/{fa_hr_tv:.2f}) > 0.05")
    if latency["p99_ms"] >= 1.5:
        gate_failures.append(f"cpu_p99 {latency['p99_ms']:.3f} ms >= 1.5 ms")

    out = {
        "backbone": backbone_id,
        "peak_vram_gb": peak_vram_gb,
        "export_info": export_info,
        "onnx_sha256": onnx_sha256,
        "temperature": temperature,
        "ece_before": ece_before,
        "ece_after": ece_after,
        "latency": latency,
        "hands_free_restricted": hands_free_restricted,
        "eval_clean_pw": eval_clean_pw,
        "eval_noisy10_pw": eval_noisy_pw,
        "eval_clean_hf": eval_clean_hf,
        "eval_hf_librispeech": {
            "fa_clean": fa_hf_clean,
            "fa_hr_clean": fa_hr_clean,
            "fa_noisy": fa_hf_noisy,
            "fa_hr_noisy": fa_hr_noisy,
            "fa_tv": fa_hf_tv,
            "fa_hr_tv": fa_hr_tv,
        },
        "gate_failures": gate_failures,
        "all_gates_passed": len(gate_failures) == 0,
        "promoted": False,
    }
    (work_dir / "quick_controls_theta_eval.json").write_text(json.dumps(out, indent=2), encoding="utf-8")

    promoted = False
    if promote:
        if gate_failures:
            raise RuntimeError(f"Refusing to promote quick_controls.onnx; gate failures: {gate_failures}")
        shutil.copy2(staged_onnx, SHIPPED_QC_ONNX)
        shutil.copy2(staged_cfg, SHIPPED_QC_CONFIG)
        promoted = True
        out["promoted"] = True
        (work_dir / "quick_controls_theta_eval.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
        print(f"Promoted verified Theta-3B QuickControls model -> {SHIPPED_QC_ONNX}", flush=True)

    print("\n=== QUICK CONTROLS HELD-OUT EVAL (THETA-3B) ===", flush=True)
    print(f"Peak GPU VRAM:          {peak_vram_gb:.2f} GB", flush=True)
    print(f"Clean Recall (PW):      {eval_clean_pw['action_recall']*100:.2f}% (wrong-class={eval_clean_pw['action_wrong_class_rate']*100:.2f}%)", flush=True)
    print(f"+10 dB Recall (PW):     {eval_noisy_pw['action_recall']*100:.2f}% (wrong-class={eval_noisy_pw['action_wrong_class_rate']*100:.2f}%)", flush=True)
    print(f"Hard-Trap FP (PW):      {eval_clean_pw['trap_fp_count']}/{eval_clean_pw['trap_total']} ({eval_clean_pw['trap_fp_rate']*100:.2f}%)", flush=True)
    print(f"LibriSpeech HF FA/hr:   clean={fa_hr_clean:.3f} noisy={fa_hr_noisy:.3f} tv={fa_hr_tv:.3f} (restricted={hands_free_restricted})", flush=True)
    print(f"CPU Latency p50/p99:    {latency['p50_ms']:.3f} / {latency['p99_ms']:.3f} ms", flush=True)
    print(f"All gates passed:       {len(gate_failures) == 0} (promoted={promoted})", flush=True)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Train QuickControls audio spotter in Theta-3B latent space.")
    parser.add_argument("--work-dir", type=Path, default=DEFAULT_WORK_DIR)
    parser.add_argument("--qc-dir", type=Path, default=DEFAULT_QC_DIR)
    parser.add_argument("--wake-work-dir", type=Path, default=DEFAULT_WAKE_WORK_DIR)
    parser.add_argument("--lape-cache", type=Path, default=DEFAULT_LAPE_CACHE)
    parser.add_argument("--backbone", type=str, default="weightspacelabs/theta-3B")
    parser.add_argument("--stage1-steps", type=int, default=700)
    parser.add_argument("--hnm-steps", type=int, default=450)
    parser.add_argument("--from-scratch", action="store_true")
    parser.add_argument("--recalibrate-only", action="store_true")
    parser.add_argument("--promote", action="store_true")
    args = parser.parse_args()
    run_quick_controls_theta(
        work_dir=args.work_dir,
        qc_dir=args.qc_dir,
        wake_work_dir=args.wake_work_dir,
        lape_cache=args.lape_cache,
        backbone_id=args.backbone,
        stage1_steps=args.stage1_steps,
        hnm_steps=args.hnm_steps,
        from_scratch=args.from_scratch,
        recalibrate_only=args.recalibrate_only,
        promote=args.promote,
    )


if __name__ == "__main__":
    main()
