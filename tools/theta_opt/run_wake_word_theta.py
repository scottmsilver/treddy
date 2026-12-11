"""Theta-3B weight-space latent optimization experiments on Treddy's HeyTreddyEnsemble v3.

Runs two leak-free experiments on the exact `/tmp/hey-treddy-train` features & eval suites:
  4A) From-scratch convergence benchmark on HeyTreddyNet(48, 64):
      Adam on raw weights vs Adam in Theta-3B latent space (1 single window, ~600 tokens).
  4B) Latent-prior fine-tuning + train-stream HNM & hard noisy-positive co-mining on BOTH
      v3 ensemble members (`HeyTreddyNet(48, 64)` and `GatedResConvNet(56)`), warm-started
      bit-for-bit from `/tmp/hey-treddy-train/models/hey_treddy_v3_full_ensemble.pt` with
      frozen BatchNorm1d running stats so step-0 logits match v3 identically, calibrated
      strictly on the 8% (~28h) internal dev streams, exported to opset-13 ONNX, and
      evaluated head-to-head via `tools.wake_word.evaluate` against shipped v3.

Usage:
    LD_LIBRARY_PATH=/tmp/nv580.178/usr/lib/x86_64-linux-gnu HF_HUB_DISABLE_IMPLICIT_TOKEN=1 \
    PYTHONPATH=. /tmp/hey-treddy-venv/bin/python -m tools.theta_opt.run_wake_word_theta
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

import numpy as np
import torch
import torch.nn as nn

from tools.theta_opt.lape_embed import DEFAULT_LAPE_CACHE, DEFAULT_WORK_DIR, get_model_conditioning
from tools.theta_opt.latent_trainer import ThetaBackboneManager, ThetaLatentModelWrapper
from tools.wake_word.datasets import load_streams_npz
from tools.wake_word.evaluate import (
    SHIPPED_PRESETS,
    evaluate_preset,
    precompute_eval_windows,
    score_model_all,
)
from tools.wake_word.features import EMBEDDING_WINDOW_FRAMES, simulate_activation_policy
from tools.wake_word.model import GatedResConvNet, HeyTreddyEnsemble, HeyTreddyNet, export_dropin_onnx
from tools.wake_word.train import (
    EmbeddingStreamPool,
    _score_array_logits,
    _score_streams_logits,
    _sigmoid,
    _split_streams,
    asymmetric_focal_bce_with_logits,
    augment_feature_batch,
)

WAKE_TRAIN_DIR = Path("/tmp/hey-treddy-train")
SHIPPED_ONNX_PATH = Path("kotlin/app/src/main/assets/hey_treddy.onnx")
ASSETS_DIR = Path("kotlin/app/src/main/assets")


@torch.no_grad()
def _score_member_dev(
    model: nn.Module,
    dev_pos: np.ndarray,
    dev_adv: np.ndarray,
    dev_tv: np.ndarray,
    dev_real: np.ndarray,
    device: torch.device,
) -> dict[str, float]:
    model.eval()

    def _run(arr: np.ndarray) -> np.ndarray:
        out: list[np.ndarray] = []
        for i in range(0, arr.shape[0], 4096):
            xb = torch.from_numpy(arr[i : i + 4096].astype(np.float32)).to(device)
            out.append(torch.sigmoid(model.forward_logits(xb)).squeeze(1).cpu().numpy())  # type: ignore[operator]
        return np.concatenate(out) if out else np.empty((0,), dtype=np.float32)

    p_pos = _run(dev_pos)
    p_adv = _run(dev_adv)
    p_tv = _run(dev_tv)
    p_real = _run(dev_real)

    pos_rec82 = float(np.mean(p_pos >= 0.82))
    pos_rec92 = float(np.mean(p_pos >= 0.92))
    adv_fp82 = float(np.mean(p_adv >= 0.82))
    tv_fp82 = float(np.mean(p_tv >= 0.82))
    real_fp82 = float(np.mean(p_real >= 0.82))
    real_fp50 = float(np.mean(p_real >= 0.50))
    # High-separation dev objective rewarding noisy positive recall while crushing real/TV tail FPs
    score = 1.5 * pos_rec82 + 1.0 * pos_rec92 - 40.0 * real_fp82 - 12.0 * tv_fp82 - 4.0 * adv_fp82 - 4.0 * real_fp50
    return {
        "score": score,
        "pos_rec82": pos_rec82,
        "pos_rec92": pos_rec92,
        "adv_fp82": adv_fp82,
        "tv_fp82": tv_fp82,
        "real_fp82": real_fp82,
        "real_fp50": real_fp50,
    }


def _sample_balanced_wake_batch(
    rng: np.random.Generator,
    batch_size: int,
    tr_pos: np.ndarray,
    hard_pos: np.ndarray,
    tr_pre: np.ndarray,
    tr_adv: np.ndarray,
    tr_tv: np.ndarray,
    tr_noise: np.ndarray,
    real_pool: EmbeddingStreamPool,
    hard_negs: np.ndarray,
    device: torch.device,
) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    n_pos = int(batch_size * 0.30)
    n_hard_pos = int(batch_size * 0.12) if hard_pos.shape[0] > 0 else 0
    n_hard_neg = int(batch_size * 0.24) if hard_negs.shape[0] > 0 else 0
    n_tv = int(batch_size * 0.12)
    n_adv = int(batch_size * 0.08)
    n_pre = int(batch_size * 0.04)
    n_noise = int(batch_size * 0.04)
    n_real = batch_size - (n_pos + n_hard_pos + n_hard_neg + n_tv + n_adv + n_pre + n_noise)

    xs: list[np.ndarray] = []
    ys: list[np.ndarray] = []
    ws: list[np.ndarray] = []

    def add_slice(arr: np.ndarray, count: int, y_val: float, w_val: float) -> None:
        if count <= 0 or arr.shape[0] == 0:
            return
        idx = rng.integers(0, arr.shape[0], size=count)
        xs.append(arr[idx].astype(np.float32))
        ys.append(np.full((count,), y_val, dtype=np.float32))
        ws.append(np.full((count,), w_val, dtype=np.float32))

    add_slice(tr_pos, n_pos, 1.0, 1.3)
    add_slice(hard_pos, n_hard_pos, 1.0, 2.2)
    add_slice(hard_negs, n_hard_neg, 0.0, 3.2)
    add_slice(tr_tv, n_tv, 0.0, 2.4)
    add_slice(tr_adv, n_adv, 0.0, 1.8)
    add_slice(tr_pre, n_pre, 0.0, 1.5)
    add_slice(tr_noise, n_noise, 0.0, 1.4)
    if n_real > 0:
        xs.append(real_pool.sample_windows(n_real, rng))
        ys.append(np.zeros((n_real,), dtype=np.float32))
        ws.append(np.full((n_real,), 1.5, dtype=np.float32))

    x = torch.from_numpy(np.concatenate(xs, axis=0)).to(device, non_blocking=True)
    y = torch.from_numpy(np.concatenate(ys, axis=0)).to(device, non_blocking=True)
    w = torch.from_numpy(np.concatenate(ws, axis=0)).to(device, non_blocking=True)
    return augment_feature_batch(x, y), y, w


def _run_scratch_benchmark(
    backbone: ThetaBackboneManager,
    lape_conv: dict[str, torch.Tensor],
    desc_conv: torch.Tensor,
    tr_pos: np.ndarray,
    tr_pre: np.ndarray,
    tr_adv: np.ndarray,
    tr_tv: np.ndarray,
    tr_noise: np.ndarray,
    real_pool: EmbeddingStreamPool,
    dev_pos: np.ndarray,
    dev_adv: np.ndarray,
    dev_tv: np.ndarray,
    dev_real: np.ndarray,
    device: torch.device,
    steps: int = 500,
    batch_size: int = 512,
    eval_every: int = 50,
    seed: int = 2026,
) -> dict[str, Any]:
    """Experiment 4A: From-scratch Adam vs Theta-3B latent space on HeyTreddyNet(48, 64)."""
    torch.manual_seed(seed)
    base_init = HeyTreddyNet(in_dim=96, branch_ch=48, mid_ch=64, dropout=0.22)
    w0_state = {k: v.detach().cpu().clone() for k, v in base_init.state_dict().items()}
    empty = np.empty((0, 16, 96), dtype=np.float16)

    # 1) Standard Adam on raw weights
    print(f"\n[4A] From-scratch baseline: AdamW on raw HeyTreddyNet weights ({steps} steps)...", flush=True)
    adam_net = HeyTreddyNet(in_dim=96, branch_ch=48, mid_ch=64, dropout=0.22).to(device)
    adam_net.load_state_dict(w0_state)
    adam_opt = torch.optim.AdamW(adam_net.parameters(), lr=1.5e-3, weight_decay=2e-4)
    rng = np.random.default_rng(seed)
    adam_curve: list[dict[str, float]] = []
    t0 = time.time()
    for step in range(1, steps + 1):
        adam_net.train()
        xb, yb, wb = _sample_balanced_wake_batch(
            rng, batch_size, tr_pos, empty, tr_pre, tr_adv, tr_tv, tr_noise, real_pool, empty, device
        )
        adam_opt.zero_grad(set_to_none=True)
        logits = adam_net.forward_logits(xb).squeeze(1)
        loss = asymmetric_focal_bce_with_logits(logits, yb, wb)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(adam_net.parameters(), 2.0)
        adam_opt.step()
        if step % eval_every == 0 or step == 1:
            m = _score_member_dev(adam_net, dev_pos, dev_adv, dev_tv, dev_real, device)
            m["step"] = float(step)
            m["elapsed_s"] = round(time.time() - t0, 2)
            adam_curve.append(m)
            if step in (50, 200, steps):
                print(
                    f"  Adam step {step:4d}/{steps} | pos@0.82={m['pos_rec82']*100:.2f}% "
                    f"realFP@0.82={m['real_fp82']*100:.3f}% score={m['score']:.3f} ({m['elapsed_s']:.1f}s)",
                    flush=True,
                )

    # 2) Theta-3B latent space on HeyTreddyNet
    print(f"\n[4A] From-scratch Theta-3B latent optimization on HeyTreddyNet ({steps} steps)...", flush=True)
    theta_net = HeyTreddyNet(in_dim=96, branch_ch=48, mid_ch=64, dropout=0.22).to(device)
    theta_net.load_state_dict(w0_state)
    wrapper = ThetaLatentModelWrapper(
        model=theta_net,
        backbone=backbone,
        lape=lape_conv,
        description=desc_conv,
        use_shell=True,
        residual_scale=1.0,
        use_checkpoint=False,
    )
    print(
        f"  Theta HeyTreddyNet tokenization: {wrapper.prepared.total_params:,} params -> "
        f"{wrapper.prepared.total_tokens} tokens ({len(wrapper.prepared.trimmed_windows)} window)",
        flush=True,
    )
    opt = torch.optim.Adam(wrapper.z_params, lr=0.02)
    eval_net = HeyTreddyNet(in_dim=96, branch_ch=48, mid_ch=64, dropout=0.22).to(device)
    rng = np.random.default_rng(seed)
    theta_curve: list[dict[str, float]] = []
    t1 = time.time()
    shell_steps = int(steps * 0.75)
    for step in range(1, steps + 1):
        theta_net.train()
        xb, yb, wb = _sample_balanced_wake_batch(
            rng, batch_size, tr_pos, empty, tr_pre, tr_adv, tr_tv, tr_noise, real_pool, empty, device
        )
        opt.zero_grad(set_to_none=True)
        logits = wrapper.forward_logits(xb).squeeze(1)
        loss = asymmetric_focal_bce_with_logits(logits, yb, wb)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(wrapper.z_params, 2.0)
        opt.step()
        if step <= shell_steps:
            wrapper.project_onto_shell_()
        if step % eval_every == 0 or step == 1:
            eval_net.load_state_dict(wrapper.export_state_dict())
            m = _score_member_dev(eval_net, dev_pos, dev_adv, dev_tv, dev_real, device)
            m["step"] = float(step)
            m["elapsed_s"] = round(time.time() - t1, 2)
            theta_curve.append(m)
            if step in (50, 200, steps):
                print(
                    f"  Theta-3B step {step:4d}/{steps} | pos@0.82={m['pos_rec82']*100:.2f}% "
                    f"realFP@0.82={m['real_fp82']*100:.3f}% score={m['score']:.3f} ({m['elapsed_s']:.1f}s)",
                    flush=True,
                )

    return {
        "steps": steps,
        "batch_size": batch_size,
        "tokens": wrapper.prepared.total_tokens,
        "params": wrapper.prepared.total_params,
        "adam_curve": adam_curve,
        "theta_curve": theta_curve,
        "final_dev": {
            "adam": adam_curve[-1],
            "theta_3b": theta_curve[-1],
        },
    }


def _finetune_wake_member_theta(
    member_name: str,
    member: nn.Module,
    backbone: ThetaBackboneManager,
    lape: dict[str, torch.Tensor],
    desc: torch.Tensor,
    tr_pos: np.ndarray,
    tr_pre: np.ndarray,
    tr_adv: np.ndarray,
    tr_tv: np.ndarray,
    tr_noise: np.ndarray,
    real_pool: EmbeddingStreamPool,
    dev_pos: np.ndarray,
    dev_adv: np.ndarray,
    dev_tv: np.ndarray,
    dev_real: np.ndarray,
    device: torch.device,
    steps: int = 450,
    batch_size: int = 512,
    eval_every: int = 45,
    seed: int = 101,
) -> tuple[nn.Module, dict[str, Any]]:
    """Warm-start bit-for-bit from v3 member, mine train-only hard negatives/positives, optimize in Theta-3B."""
    member = member.to(device).eval()
    base_sd = {k: v.detach().cpu().clone() for k, v in member.state_dict().items()}
    base_dev = _score_member_dev(member, dev_pos, dev_adv, dev_tv, dev_real, device)
    print(
        f"\n[4B:{member_name}] Warm-start v3 dev: pos@0.82={base_dev['pos_rec82']*100:.2f}% "
        f"pos@0.92={base_dev['pos_rec92']*100:.2f}% tvFP@0.82={base_dev['tv_fp82']*100:.3f}% "
        f"realFP@0.82={base_dev['real_fp82']*100:.3f}% score={base_dev['score']:.4f}",
        flush=True,
    )

    # Mine train-only hard negatives & hard noisy positives on current v3 member
    print(f"  Mining train-only hard negatives across {real_pool.total_windows:,} windows...", flush=True)
    hard_negs, hnm_stats = real_pool.mine_hard_negatives(
        member, device=device, top_k=120_000, min_score=0.05, batch_size=8192, stride=2, seed=seed
    )
    print(f"  Mined {hard_negs.shape[0]:,} hard negatives (stats={hnm_stats})", flush=True)

    with torch.no_grad():
        pos_scores: list[np.ndarray] = []
        for i in range(0, tr_pos.shape[0], 4096):
            xb = torch.from_numpy(tr_pos[i : i + 4096].astype(np.float32)).to(device)
            pos_scores.append(torch.sigmoid(member.forward_logits(xb)).squeeze(1).cpu().numpy())  # type: ignore[operator]
        all_pos_p = np.concatenate(pos_scores)
        hard_pos_idx = np.flatnonzero(all_pos_p < 0.90)
        hard_pos = tr_pos[hard_pos_idx] if hard_pos_idx.size > 0 else np.empty((0, 16, 96), dtype=np.float16)
    print(f"  Co-mined {hard_pos.shape[0]:,} hard noisy positives (score < 0.90)", flush=True)

    # Keep BatchNorm1d in eval() mode (frozen converged v3 running stats) while verifying step-0 parity first
    member.eval()

    wrapper = ThetaLatentModelWrapper(
        model=member,
        backbone=backbone,
        lape=lape,
        description=desc,
        use_shell=False,
        residual_scale=0.12,
        use_checkpoint=False,
    )
    print(
        f"  Theta {member_name} tokenization: {wrapper.prepared.total_params:,} params -> "
        f"{wrapper.prepared.total_tokens} tokens ({len(wrapper.prepared.trimmed_windows)} window)",
        flush=True,
    )

    eval_clone = (
        HeyTreddyNet(in_dim=96, branch_ch=48, mid_ch=64, dropout=0.22).to(device)
        if isinstance(member, HeyTreddyNet)
        else GatedResConvNet(in_dim=96, ch=56, dropout=0.22).to(device)
    )
    eval_clone.load_state_dict(wrapper.export_state_dict())
    eval_clone.eval()
    with torch.no_grad():
        probe_x = torch.from_numpy(dev_pos[:64].astype(np.float32)).to(device)
        diff0 = float((eval_clone.forward_logits(probe_x) - member.forward_logits(probe_x)).abs().max().item())
        assert diff0 < 1e-4, f"Step-0 parity failed for {member_name}: {diff0}"
    print(f"  Verified step-0 warm-start parity: max_logit_diff={diff0:.2e}", flush=True)

    # Enable Dropout only (keep BatchNorm1d frozen in eval() mode with v3 running stats)
    for m in member.modules():
        if isinstance(m, nn.Dropout):
            m.train()

    opt = torch.optim.Adam(wrapper.z_params, lr=5e-3)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=steps, eta_min=3e-4)

    ema_sd = {k: v.detach().cpu().clone() for k, v in base_sd.items()}
    best_score = base_dev["score"]
    best_sd = {k: v.detach().cpu().clone() for k, v in base_sd.items()}
    best_step = 0
    best_metrics = dict(base_dev)

    rng = np.random.default_rng(seed)
    t0 = time.time()
    for step in range(1, steps + 1):
        xb, yb, wb = _sample_balanced_wake_batch(
            rng, batch_size, tr_pos, hard_pos, tr_pre, tr_adv, tr_tv, tr_noise, real_pool, hard_negs, device
        )
        opt.zero_grad(set_to_none=True)
        logits = wrapper.forward_logits(xb).squeeze(1)
        loss = asymmetric_focal_bce_with_logits(logits, yb, wb, gamma_pos=1.2, gamma_neg=2.8)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(wrapper.z_params, 1.5)
        opt.step()
        sched.step()

        if step % 10 == 0 or step == steps:
            cur_sd = wrapper.export_state_dict()
            d = 0.90 if step >= 30 else 0.5
            for k, v in cur_sd.items():
                if v.is_floating_point() and "running_" not in k:
                    ema_sd[k].mul_(d).add_(v, alpha=1.0 - d)
                else:
                    ema_sd[k].copy_(v)

        if step % eval_every == 0 or step == steps:
            for cand_name, cand_sd in (("raw", wrapper.export_state_dict()), ("ema", ema_sd)):
                eval_clone.load_state_dict(cand_sd)
                m = _score_member_dev(eval_clone, dev_pos, dev_adv, dev_tv, dev_real, device)
                if m["score"] > best_score:
                    best_score = m["score"]
                    best_sd = {k: v.detach().cpu().clone() for k, v in cand_sd.items()}
                    best_step = step
                    best_metrics = dict(m)
                    best_metrics["variant"] = cand_name  # type: ignore[assignment]
            if step in (90, 225, steps):
                print(
                    f"  [4B:{member_name}] step {step:4d}/{steps} | best_score={best_score:.4f}@step{best_step} "
                    f"(pos82={best_metrics['pos_rec82']*100:.2f}%, realFP82={best_metrics['real_fp82']*100:.3f}%) "
                    f"({time.time()-t0:.1f}s)",
                    flush=True,
                )

    eval_clone.load_state_dict(best_sd)
    return eval_clone.cpu().eval(), {
        "tokens": wrapper.prepared.total_tokens,
        "params": wrapper.prepared.total_params,
        "steps": steps,
        "elapsed_s": round(time.time() - t0, 2),
        "baseline_dev": base_dev,
        "best_step": best_step,
        "best_dev": best_metrics,
        "hnm_stats": hnm_stats,
    }


def _calibrate_theta_platt_on_dev(
    ensemble: HeyTreddyEnsemble,
    dev_pos: np.ndarray,
    dev_tv: np.ndarray,
    dev_adv: np.ndarray,
    dev_streams: list[np.ndarray],
    device: torch.device,
) -> tuple[float, float, dict[str, float]]:
    """Leak-free Platt (scale, bias) calibration strictly on internal dev with unclamped [-0.75, +0.75] bias grid."""
    ensemble = ensemble.to(device).eval()
    dev_hours = sum(max(0, s.shape[0] - 15) for s in dev_streams) * 0.08 / 3600.0
    print(f"\n=== Leak-Free Theta Ensemble Platt Calibration on Internal Dev ({dev_hours:.2f} h unseen streams) ===", flush=True)

    pos_logits = _score_array_logits(ensemble, dev_pos, device)
    tv_logits = _score_array_logits(ensemble, dev_tv, device)
    adv_logits = _score_array_logits(ensemble, dev_adv, device)
    stream_logits = _score_streams_logits(ensemble, dev_streams, device)

    scale = 1.15

    def _eval_bias(b: float) -> tuple[float, int, int, float, float, float]:
        fas = sum(
            len(
                simulate_activation_policy(
                    _sigmoid(sl * scale + b),
                    0.82,
                    2,
                    0.92,
                    0.38,
                    instant_first_beat_score=0.982,
                )
            )
            for sl in stream_logits
        )
        tv_probs = _sigmoid(tv_logits * scale + b)
        tv_fp92 = int(np.sum(tv_probs >= 0.92))
        pos_probs = _sigmoid(pos_logits * scale + b)
        pos82 = float(np.mean(pos_probs >= 0.82))
        pos92 = float(np.mean(pos_probs >= 0.92))
        adv92 = float(np.mean(_sigmoid(adv_logits * scale + b) >= 0.92))
        return (float(b), fas, tv_fp92, pos82, pos92, adv92)

    # Fast 2-stage coarse (0.05) -> fine (0.01 around safety boundary) sweep
    coarse = [_eval_bias(float(b)) for b in np.round(np.arange(-0.75, 1.15, 0.05), 2)]
    coarse_safe = [r[0] for r in coarse if r[1] == 0 and r[2] == 0]
    if coarse_safe:
        hi = min(1.10, max(coarse_safe) + 0.05)
        lo = max(-0.75, max(coarse_safe) - 0.15)
        fine_biases = np.round(np.arange(lo, hi + 1e-9, 0.01), 2)
    else:
        fine_biases = np.round(np.arange(-0.75, 0.05, 0.02), 2)

    rows_by_bias = {r[0]: r for r in coarse}
    for b in fine_biases:
        bf = float(b)
        if bf not in rows_by_bias:
            rows_by_bias[bf] = _eval_bias(bf)
    rows = [rows_by_bias[k] for k in sorted(rows_by_bias)]
    zero_fa_biases = [r[0] for r in rows if r[1] == 0 and r[2] == 0]

    if zero_fa_biases:
        max_safe = max(zero_fa_biases)
        chosen_bias = round(max(-0.75, min(0.75, max_safe - 0.10)), 2)
    else:
        zero_stream = [r[0] for r in rows if r[1] == 0]
        chosen_bias = round(max(-0.75, max(zero_stream) - 0.15), 2) if zero_stream else 0.0

    for bias, fas, tv_fp92, pos82, pos92, adv92 in rows:
        if (abs(bias - chosen_bias) <= 0.15 and int(round(bias * 100)) % 5 == 0) or abs(bias - chosen_bias) < 1e-6:
            mark = " <-- CHOSEN" if abs(bias - chosen_bias) < 1e-6 else ""
            print(
                f"  scale={scale:.2f} bias={bias:+5.2f} | devStreams({dev_hours:.1f}h) BALANCED(1-beat) FAs={fas:2d} ({fas/max(1e-6,dev_hours):.3f}/hr) | "
                f"devTV@0.92={tv_fp92:2d} | devPos@0.82={100*pos82:.2f}% @0.92={100*pos92:.2f}% | devAdv@0.92={100*adv92:.2f}%{mark}",
                flush=True,
            )

    chosen_row = min(rows, key=lambda r: abs(r[0] - chosen_bias))
    return scale, chosen_bias, {
        "chosen_scale": scale,
        "chosen_bias": chosen_bias,
        "dev_hours": dev_hours,
        "dev_stream_fas": chosen_row[1],
        "dev_tv_fp92": chosen_row[2],
        "dev_pos_rec82": chosen_row[3],
        "dev_pos_rec92": chosen_row[4],
        "dev_adv_fp92": chosen_row[5],
    }


def run_wake_word_theta(
    work_dir: Path = DEFAULT_WORK_DIR,
    lape_cache: Path = DEFAULT_LAPE_CACHE,
    backbone_id: str = "weightspacelabs/theta-3B",
    scratch_steps: int = 500,
    finetune_steps: int = 450,
    skip_scratch: bool = False,
    recalibrate_only: bool = False,
    from_scratch: bool = False,
    promote: bool = False,
) -> dict[str, Any]:
    work_dir.mkdir(parents=True, exist_ok=True)
    staged_dir = work_dir / "staged"
    staged_dir.mkdir(parents=True, exist_ok=True)

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"Running HeyTreddy Theta-3B experiments on {device} ({backbone_id})", flush=True)
    if device.type == "cuda":
        torch.cuda.reset_peak_memory_stats()

    # Exact leak-free v3 train/dev split (seed=42, matching tools/wake_word/train.py)
    rng = np.random.default_rng(42)
    feat_dir = WAKE_TRAIN_DIR / "features"
    pos_v3 = feat_dir / "train_pos_v3_windows.npy"
    dev_pos_v3 = feat_dir / "dev_pos_v3_windows.npy"
    tr_pos = np.load(pos_v3 if pos_v3.exists() else feat_dir / "train_pos_windows.npy", allow_pickle=False)
    dev_pos = np.load(dev_pos_v3 if dev_pos_v3.exists() else feat_dir / "dev_pos_windows.npy", allow_pickle=False)
    tr_pre = np.load(feat_dir / "train_prefix_neg_windows.npy", allow_pickle=False)
    tr_adv = np.load(feat_dir / "train_adv_windows.npy", allow_pickle=False)
    dev_adv = np.load(feat_dir / "dev_adv_windows.npy", allow_pickle=False)
    tr_tv = np.load(feat_dir / "train_tv_windows.npy", allow_pickle=False)
    dev_tv = np.load(feat_dir / "dev_tv_windows.npy", allow_pickle=False)
    tr_noise = np.load(feat_dir / "train_noise_windows.npy", allow_pickle=False)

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
        p = feat_dir / name
        if p.exists():
            ts, ds = _split_streams(load_streams_npz(p), dev_frac=0.08, rng=rng)
            tr_streams.extend(ts)
            dev_streams.extend(ds)

    real_pool = EmbeddingStreamPool(tr_streams)
    dev_real_pool = EmbeddingStreamPool(dev_streams)
    dev_real = dev_real_pool.sample_windows(45_000, rng).astype(np.float16)

    staged_pt = staged_dir / "hey_treddy_theta_ensemble.pt"
    rep_m0: dict[str, Any] = {}
    rep_m1: dict[str, Any] = {}

    if recalibrate_only and staged_pt.exists():
        print(f"Recalibrating existing Theta-3B ensemble checkpoint: {staged_pt}", flush=True)
        ft_m0 = HeyTreddyNet(in_dim=96, branch_ch=48, mid_ch=64, dropout=0.22)
        ft_m1 = GatedResConvNet(in_dim=96, ch=56, dropout=0.22)
        loaded_ens = HeyTreddyEnsemble([ft_m0, ft_m1], logit_bias=0.0, logit_scale=1.0)
        loaded_sd = torch.load(staged_pt, map_location="cpu", weights_only=True)
        loaded_ens.load_state_dict(loaded_sd, strict=True)
        ft_m0 = loaded_ens.members[0].cpu().eval()
        ft_m1 = loaded_ens.members[1].cpu().eval()
    else:
        lape_conv, desc_conv = get_model_conditioning("hey_treddy_conv_pyramid", cache_path=lape_cache)
        lape_gated, desc_gated = get_model_conditioning("hey_treddy_gated_res", cache_path=lape_cache)
        backbone = ThetaBackboneManager(model_id=backbone_id, device=str(device), dtype=torch.bfloat16)

        # 4A) From-scratch convergence benchmark
        scratch_path = work_dir / "wake_word_scratch_curves.json"
        if skip_scratch and scratch_path.exists():
            print(f"Skipping 4A (--skip-scratch); reusing {scratch_path}", flush=True)
        else:
            scratch_res = _run_scratch_benchmark(
                backbone=backbone,
                lape_conv=lape_conv,
                desc_conv=desc_conv,
                tr_pos=tr_pos,
                tr_pre=tr_pre,
                tr_adv=tr_adv,
                tr_tv=tr_tv,
                tr_noise=tr_noise,
                real_pool=real_pool,
                dev_pos=dev_pos,
                dev_adv=dev_adv,
                dev_tv=dev_tv,
                dev_real=dev_real,
                device=device,
                steps=scratch_steps,
            )
            scratch_path.write_text(json.dumps(scratch_res, indent=2), encoding="utf-8")

        # 4B) Ensure base ensemble checkpoint exists (auto-train if from_scratch or missing)
        base_pt = WAKE_TRAIN_DIR / "models" / "hey_treddy_v3_full_ensemble.pt"
        if from_scratch or not base_pt.exists():
            import subprocess
            import sys

            print(f"Base ensemble checkpoint missing or --from-scratch requested -> running tools.wake_word.train...", flush=True)
            subprocess.run(
                [sys.executable, "-m", "tools.wake_word.train", "--work-dir", str(WAKE_TRAIN_DIR)],
                check=True,
            )

        v3_m0 = HeyTreddyNet(in_dim=96, branch_ch=48, mid_ch=64, dropout=0.22)
        v3_m1 = GatedResConvNet(in_dim=96, ch=56, dropout=0.22)
        v3_ens = HeyTreddyEnsemble([v3_m0, v3_m1], logit_bias=0.0, logit_scale=1.0)
        v3_sd = torch.load(base_pt, map_location="cpu", weights_only=True)
        v3_ens.load_state_dict(v3_sd, strict=True)

        ft_m0, rep_m0 = _finetune_wake_member_theta(
            member_name="ConvPyramidFull",
            member=v3_ens.members[0],
            backbone=backbone,
            lape=lape_conv,
            desc=desc_conv,
            tr_pos=tr_pos,
            tr_pre=tr_pre,
            tr_adv=tr_adv,
            tr_tv=tr_tv,
            tr_noise=tr_noise,
            real_pool=real_pool,
            dev_pos=dev_pos,
            dev_adv=dev_adv,
            dev_tv=dev_tv,
            dev_real=dev_real,
            device=device,
            steps=finetune_steps,
            seed=101,
        )
        ft_m1, rep_m1 = _finetune_wake_member_theta(
            member_name="GatedResFull",
            member=v3_ens.members[1],
            backbone=backbone,
            lape=lape_gated,
            desc=desc_gated,
            tr_pos=tr_pos,
            tr_pre=tr_pre,
            tr_adv=tr_adv,
            tr_tv=tr_tv,
            tr_noise=tr_noise,
            real_pool=real_pool,
            dev_pos=dev_pos,
            dev_adv=dev_adv,
            dev_tv=dev_tv,
            dev_real=dev_real,
            device=device,
            steps=finetune_steps,
            seed=202,
        )

    # Leak-free Platt calibration strictly on the 8% (~28h) internal dev split
    raw_ens = HeyTreddyEnsemble([ft_m0, ft_m1], logit_bias=0.0, logit_scale=1.0)
    chosen_scale, chosen_bias, cal_stats = _calibrate_theta_platt_on_dev(
        raw_ens, dev_pos, dev_tv, dev_adv, dev_streams, device
    )
    final_ens = HeyTreddyEnsemble([ft_m0, ft_m1], logit_bias=chosen_bias, logit_scale=chosen_scale).cpu().eval()
    torch.save(final_ens.state_dict(), staged_pt)

    staged_onnx = staged_dir / "hey_treddy_theta.onnx"
    export_info = export_dropin_onnx(final_ens, staged_onnx, opset_version=13)
    peak_vram_gb = round(torch.cuda.max_memory_allocated() / 1e9, 2) if device.type == "cuda" else 0.0

    # Full strictly held-out evaluation (apples-to-apples shipped v3 vs Theta-3B)
    eval_cache = precompute_eval_windows(WAKE_TRAIN_DIR, ASSETS_DIR)
    ls_clean = load_streams_npz(feat_dir / "eval_librispeech_test_clean_streams.npz")
    ls_noisy = load_streams_npz(feat_dir / "eval_librispeech_test_noisy_streams.npz")
    ls_tv = load_streams_npz(feat_dir / "eval_librispeech_test_tv_streams.npz")
    meta = json.loads((feat_dir / "eval_librispeech_meta.json").read_text(encoding="utf-8"))
    hours_clean = float(meta["hours_clean"])
    hours_noisy = float(meta["hours_noisy"])
    hours_tv = float(meta["hours_tv"])

    scored_v3 = score_model_all(
        SHIPPED_ONNX_PATH, eval_cache, ls_clean, ls_noisy, ls_tv, hours_clean, hours_noisy, hours_tv, label="v3_shipped"
    )
    scored_theta = score_model_all(
        staged_onnx, eval_cache, ls_clean, ls_noisy, ls_tv, hours_clean, hours_noisy, hours_tv, label="theta_3b"
    )

    def _presets_map(scored: dict[str, Any]) -> dict[str, Any]:
        return {
            cfg[0]: evaluate_preset(scored, hours_clean, hours_noisy, hours_tv, *cfg)
            for cfg in SHIPPED_PRESETS
        }

    presets_v3 = _presets_map(scored_v3)
    presets_theta = _presets_map(scored_theta)

    def _count_balanced_gates(bal: dict[str, Any]) -> tuple[int, dict[str, bool]]:
        gates = {
            "pos_clean>=0.96": bal["pos_clean"] >= 0.96,
            "pos_snr10>=0.88": bal["pos_snr10"] >= 0.88,
            "pos_snr5>=0.80": bal["pos_snr5"] >= 0.80,
            "cmd36==0": bal["cmd36_fp_count"] == 0,
            "tv_clean==0": bal["tv_clean_fp_count"] == 0,
            "tv_farfield==0": bal["tv_farfield_fp_count"] == 0,
            "fa_clean<=0.09": bal["fa_hr_clean"] <= 0.09,
            "fa_noisy<=0.18": bal["fa_hr_noisy"] <= 0.18,
            "fa_tv<=0.09": bal["fa_hr_tv"] <= 0.09,
        }
        return sum(1 for v in gates.values() if v), gates

    v3_passed, v3_gates = _count_balanced_gates(presets_v3["BALANCED"])
    th_passed, th_gates = _count_balanced_gates(presets_theta["BALANCED"])

    promoted = False
    if promote:
        if th_passed < 9:
            raise RuntimeError(f"Refusing to promote hey_treddy_theta.onnx: only {th_passed}/9 BALANCED gates passed: {th_gates}")
        import shutil

        shutil.copy2(staged_onnx, SHIPPED_ONNX_PATH)
        promoted = True
        print(f"Promoted verified Theta-3B wake-word model -> {SHIPPED_ONNX_PATH}", flush=True)

    out = {
        "backbone": backbone_id,
        "peak_vram_gb": peak_vram_gb,
        "export_info": export_info,
        "calibration": cal_stats,
        "members": {"ConvPyramidFull": rep_m0, "GatedResFull": rep_m1},
        "presets_v3": presets_v3,
        "presets_theta": presets_theta,
        "balanced_gates_v3": {"passed": v3_passed, "total": 9, "gates": v3_gates},
        "balanced_gates_theta": {"passed": th_passed, "total": 9, "gates": th_gates},
        "promoted": promoted,
    }
    (work_dir / "wake_word_theta_eval.json").write_text(json.dumps(out, indent=2), encoding="utf-8")

    bv = presets_v3["BALANCED"]
    bt = presets_theta["BALANCED"]
    print("\n=== HEY TREDDY HELD-OUT BALANCED (WITH 1-BEAT INSTANT): SHIPPED v3 vs THETA-3B ===", flush=True)
    print(f"Peak GPU VRAM:          {peak_vram_gb:.2f} GB", flush=True)
    print(f"Pos Clean:              {bv['pos_clean']*100:.2f}% -> {bt['pos_clean']*100:.2f}% (Beat-1 instant: {bt['beat1_instant_rate_clean']*100:.1f}%)", flush=True)
    print(f"Pos +10 dB:             {bv['pos_snr10']*100:.2f}% -> {bt['pos_snr10']*100:.2f}% (Beat-1 instant: {bt['beat1_instant_rate_snr10']*100:.1f}%)", flush=True)
    print(f"Pos +5 dB:              {bv['pos_snr5']*100:.2f}% -> {bt['pos_snr5']*100:.2f}% (Beat-1 instant: {bt['beat1_instant_rate_snr5']*100:.1f}%)", flush=True)
    print(f"Pos 0 dB:               {bv['pos_snr0']*100:.2f}% -> {bt['pos_snr0']*100:.2f}%", flush=True)
    print(
        f"Cmd36 / TV Cln / TV FF: {bv['cmd36_fp_count']}/{bv['tv_clean_fp_count']}/{bv['tv_farfield_fp_count']} -> "
        f"{bt['cmd36_fp_count']}/{bt['tv_clean_fp_count']}/{bt['tv_farfield_fp_count']}",
        flush=True,
    )
    print(
        f"LibriSpeech FA/hr (C/N/T): {bv['fa_hr_clean']:.2f}/{bv['fa_hr_noisy']:.2f}/{bv['fa_hr_tv']:.2f} -> "
        f"{bt['fa_hr_clean']:.2f}/{bt['fa_hr_noisy']:.2f}/{bt['fa_hr_tv']:.2f}",
        flush=True,
    )
    print(f"BALANCED Gates Passed:  {v3_passed}/9 -> {th_passed}/9 (promoted={promoted})", flush=True)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Theta-3B latent optimization on HeyTreddyEnsemble v3.")
    parser.add_argument("--work-dir", type=Path, default=DEFAULT_WORK_DIR)
    parser.add_argument("--lape-cache", type=Path, default=DEFAULT_LAPE_CACHE)
    parser.add_argument("--backbone", type=str, default="weightspacelabs/theta-3B")
    parser.add_argument("--scratch-steps", type=int, default=500)
    parser.add_argument("--finetune-steps", type=int, default=450)
    parser.add_argument("--skip-scratch", action="store_true")
    parser.add_argument("--recalibrate-only", action="store_true")
    parser.add_argument("--from-scratch", action="store_true")
    parser.add_argument("--promote", action="store_true")
    args = parser.parse_args()
    run_wake_word_theta(
        work_dir=args.work_dir,
        lape_cache=args.lape_cache,
        backbone_id=args.backbone,
        scratch_steps=args.scratch_steps,
        finetune_steps=args.finetune_steps,
        skip_scratch=args.skip_scratch,
        recalibrate_only=args.recalibrate_only,
        from_scratch=args.from_scratch,
        promote=args.promote,
    )


if __name__ == "__main__":
    main()
