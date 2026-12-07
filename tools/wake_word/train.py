"""2-architecture full-power diverse ensemble training + 3-round 350h GPU HNM (v3).

Leak-free design:
  - Internal dev positives, adversarial negatives, and TV confusers come from
    speaker-disjoint raw pools split BEFORE augmentation & windowing.
  - Real-speech streams (clean + far-field TV + treadmill-noisy + SpeechCommands,
    ~350 hours / >14M windows) are split 92% train+HNM vs 8% held-out internal dev
    streams (~28 hours, never trained on and never HNM-mined).
  - Trains 2 full-capacity architecturally distinct classifiers (~110k params each):
      1. HeyTreddyNet    (branch_ch=48, mid_ch=64 — multi-scale dilated Conv1D + 4-seg pyramid)
      2. GatedResConvNet (ch=56 — WaveNet-style gated residual Conv1D + 4-seg pyramid)
    Each member undergoes 4-stage training with 3 rounds of full-corpus GPU Hard-Negative
    Mining (>14M windows, stride=2 -> stride=1 -> stride=1) + Hard-Positive Co-Mining.
  - Combines them via logit averaging inside a single < 920 KB ONNX opset 13 graph
    with leak-free Platt (scale, bias) calibrated strictly on the ~28 h internal dev streams.
"""

from __future__ import annotations

import argparse
import copy
import json
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from tools.wake_word.datasets import load_streams_npz
from tools.wake_word.features import EMBEDDING_WINDOW_FRAMES, simulate_activation_policy
from tools.wake_word.model import (
    GatedResConvNet,
    HeyTreddyEnsemble,
    HeyTreddyNet,
    export_dropin_onnx,
)


def asymmetric_focal_bce_with_logits(
    logits: torch.Tensor,
    targets: torch.Tensor,
    weights: torch.Tensor,
    gamma_pos: float = 1.2,
    gamma_neg: float = 2.8,
    pos_label_smooth: float = 0.0,
    neg_label_smooth: float = 0.0,
) -> torch.Tensor:
    smooth_targets = targets * (1.0 - pos_label_smooth) + (1.0 - targets) * neg_label_smooth
    bce = F.binary_cross_entropy_with_logits(logits, smooth_targets, reduction="none")
    probs = torch.sigmoid(logits)
    pt = targets * probs + (1.0 - targets) * (1.0 - probs)
    gamma = targets * gamma_pos + (1.0 - targets) * gamma_neg
    focal = ((1.0 - pt).clamp(min=1e-6) ** gamma) * bce
    return (focal * weights).sum() / weights.sum().clamp(min=1e-6)


def augment_feature_batch(x: torch.Tensor, y: torch.Tensor) -> torch.Tensor:
    b, t, d = x.shape
    out = x.clone()
    out.add_(torch.randn_like(out) * 0.12)
    ch_mask = (torch.rand(b, 1, d, device=x.device) > 0.08).to(out.dtype)
    out.mul_(ch_mask)
    mask_prob = torch.rand(b, device=x.device) < 0.35
    if mask_prob.any():
        idx_b = torch.nonzero(mask_prob, as_tuple=False).squeeze(1)
        idx_t = torch.randint(0, t, (idx_b.numel(),), device=x.device)
        out[idx_b, idx_t, :] = 0.0
    shift_r = torch.rand(b, device=x.device)
    left_idx = torch.nonzero(shift_r < 0.12, as_tuple=False).squeeze(1)
    if left_idx.numel() > 0:
        out[left_idx] = torch.cat([out[left_idx, 1:, :], out[left_idx, -1:, :]], dim=1)
    right_idx = torch.nonzero((shift_r >= 0.12) & (shift_r < 0.24), as_tuple=False).squeeze(1)
    if right_idx.numel() > 0:
        out[right_idx] = torch.cat([out[right_idx, :1, :], out[right_idx, :-1, :]], dim=1)
    return out


class EmbeddingStreamPool:
    """Boundary-respecting random window sampler & full-corpus GPU HNM scanner over (T_i, 96) streams."""

    def __init__(self, streams: list[np.ndarray]) -> None:
        self.streams = [s for s in streams if s.shape[0] >= 16]
        self.counts = np.array([s.shape[0] - 15 for s in self.streams], dtype=np.int64)
        self.total_windows = int(self.counts.sum())
        self.cum = np.concatenate([[0], np.cumsum(self.counts)])

    def sample_windows(self, n: int, rng: np.random.Generator) -> np.ndarray:
        out = np.empty((n, 16, 96), dtype=np.float32)
        picks = rng.integers(0, self.total_windows, size=n)
        s_indices = np.searchsorted(self.cum[1:], picks, side="right")
        local_starts = picks - self.cum[s_indices]
        offsets = np.arange(16, dtype=np.int64)
        order = np.argsort(s_indices)
        s_sorted = s_indices[order]
        l_sorted = local_starts[order]
        uniq, first_idx, cnts = np.unique(s_sorted, return_index=True, return_counts=True)
        for s_id, fi, c in zip(uniq, first_idx, cnts):
            idx_pos = order[fi : fi + c]
            st = l_sorted[fi : fi + c]
            out[idx_pos] = self.streams[int(s_id)][st[:, None] + offsets[None, :]].astype(np.float32)
        return out

    @torch.no_grad()
    def mine_hard_negatives(
        self,
        model: nn.Module,
        device: torch.device,
        top_k: int = 135_000,
        min_score: float = 0.04,
        batch_size: int = 8192,
        stride: int = 2,
        seed: int = 777,
    ) -> tuple[np.ndarray, dict[str, float]]:
        """Scan every in-boundary sliding window across all 350h streams on GPU and harvest top FPs."""
        model.eval()
        offsets = np.arange(16, dtype=np.int64)
        scored_scores: list[np.ndarray] = []
        scored_sidx: list[np.ndarray] = []
        scored_starts: list[np.ndarray] = []
        total_scanned = 0
        above_08 = 0
        above_05 = 0
        above_01 = 0

        buf_wins: list[np.ndarray] = []
        buf_sidx: list[np.ndarray] = []
        buf_starts: list[np.ndarray] = []
        buf_len = 0

        def flush_buf() -> None:
            nonlocal buf_wins, buf_sidx, buf_starts, buf_len, above_08, above_05, above_01
            if buf_len == 0:
                return
            x = np.concatenate(buf_wins, axis=0)
            s_arr = np.concatenate(buf_sidx, axis=0)
            st_arr = np.concatenate(buf_starts, axis=0)
            probs = model(torch.from_numpy(x).to(device, non_blocking=True)).squeeze(1).cpu().numpy()
            above_08 += int(np.sum(probs >= 0.8))
            above_05 += int(np.sum(probs >= 0.5))
            above_01 += int(np.sum(probs >= 0.1))
            keep = np.flatnonzero(probs >= min_score)
            if keep.size > 0:
                scored_scores.append(probs[keep])
                scored_sidx.append(s_arr[keep])
                scored_starts.append(st_arr[keep])
            buf_wins, buf_sidx, buf_starts, buf_len = [], [], [], 0

        for s_idx, arr in enumerate(self.streams):
            n_win = arr.shape[0] - 15
            starts = np.arange(0, n_win, stride, dtype=np.int64)
            total_scanned += starts.size
            for i in range(0, starts.size, batch_size):
                st = starts[i : i + batch_size]
                w = arr[st[:, None] + offsets[None, :]].astype(np.float32)
                buf_wins.append(w)
                buf_sidx.append(np.full(st.size, s_idx, dtype=np.int32))
                buf_starts.append(st)
                buf_len += st.size
                if buf_len >= batch_size:
                    flush_buf()
        flush_buf()

        if not scored_scores:
            return np.empty((0, 16, 96), dtype=np.float16), {
                "scanned": int(total_scanned),
                "above_08": int(above_08),
                "above_05": int(above_05),
                "above_01": int(above_01),
                "mined": 0,
            }

        all_scores = np.concatenate(scored_scores)
        all_sidx = np.concatenate(scored_sidx)
        all_starts = np.concatenate(scored_starts)

        if all_scores.size > top_k:
            top_n = int(top_k * 0.80)
            order = np.argpartition(all_scores, -top_n)
            hard_idx = order[-top_n:]
            rest_idx = order[:-top_n]
            rng = np.random.default_rng(seed)
            extra = rng.choice(rest_idx, size=min(top_k - top_n, rest_idx.size), replace=False)
            chosen = np.concatenate([hard_idx, extra])
        else:
            chosen = np.arange(all_scores.size)

        mined = np.empty((chosen.size, 16, 96), dtype=np.float16)
        ch_sidx = all_sidx[chosen]
        ch_starts = all_starts[chosen]
        order_s = np.argsort(ch_sidx)
        uniq, first_idx, cnts = np.unique(ch_sidx[order_s], return_index=True, return_counts=True)
        for s_id, fi, c in zip(uniq, first_idx, cnts):
            pos = order_s[fi : fi + c]
            st = ch_starts[pos]
            mined[pos] = self.streams[int(s_id)][st[:, None] + offsets[None, :]].astype(np.float16)

        stats = {
            "scanned": int(total_scanned),
            "above_08": int(above_08),
            "above_05": int(above_05),
            "above_01": int(above_01),
            "mined": int(mined.shape[0]),
            "max_neg_score": float(all_scores.max()),
            "p99_mined_score": float(np.percentile(all_scores[chosen], 99)),
        }
        return mined, stats


@torch.no_grad()
def mine_hard_positives(
    model: nn.Module,
    tr_pos: np.ndarray,
    device: torch.device,
    frac: float = 0.22,
) -> np.ndarray:
    """Harvest the lowest-scoring clean-labeled (+1..+20 dB) positive windows for co-mining."""
    model.eval()
    scores = []
    for i in range(0, tr_pos.shape[0], 4096):
        b = torch.from_numpy(tr_pos[i : i + 4096].astype(np.float32)).to(device)
        scores.append(model(b).squeeze(1).cpu().numpy())
    sc = np.concatenate(scores)
    k = max(2048, int(tr_pos.shape[0] * frac))
    idx = np.argpartition(sc, k)[:k]
    return tr_pos[idx]


@torch.no_grad()
def _score_array_logits(model: nn.Module, arr: np.ndarray, device: torch.device) -> np.ndarray:
    model.eval()
    out = []
    for i in range(0, arr.shape[0], 4096):
        b = torch.from_numpy(arr[i : i + 4096].astype(np.float32)).to(device)
        out.append(model.forward_logits(b).squeeze(1).cpu().numpy())
    return np.concatenate(out) if out else np.empty(0, dtype=np.float32)


@torch.no_grad()
def _score_streams_logits(model: nn.Module, streams: list[np.ndarray], device: torch.device) -> list[np.ndarray]:
    model.eval()
    offsets = np.arange(EMBEDDING_WINDOW_FRAMES, dtype=np.int64)
    out: list[np.ndarray] = []
    for embs in streams:
        nw = embs.shape[0] - EMBEDDING_WINDOW_FRAMES + 1
        if nw <= 0:
            continue
        sc = np.empty(nw, dtype=np.float32)
        for s in range(0, nw, 4096):
            e = min(nw, s + 4096)
            st = np.arange(s, e, dtype=np.int64)
            wins = embs[st[:, None] + offsets[None, :]].astype(np.float32)
            sc[s:e] = model.forward_logits(torch.from_numpy(wins).to(device)).squeeze(1).cpu().numpy()
        out.append(sc)
    return out


def _sigmoid(x: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(x, -40.0, 40.0)))


@torch.no_grad()
def evaluate_internal_dev(
    model: nn.Module,
    dev_pos: np.ndarray,
    dev_adv: np.ndarray,
    dev_tv: np.ndarray,
    dev_real: np.ndarray,
    device: torch.device,
) -> dict[str, float]:
    sp = _sigmoid(_score_array_logits(model, dev_pos, device))
    sa = _sigmoid(_score_array_logits(model, dev_adv, device))
    st = _sigmoid(_score_array_logits(model, dev_tv, device))
    sr = _sigmoid(_score_array_logits(model, dev_real, device))
    return {
        "pos_rec@0.82": float(np.mean(sp >= 0.82)),
        "pos_rec@0.92": float(np.mean(sp >= 0.92)),
        "adv_fp@0.82": float(np.mean(sa >= 0.82)),
        "tv_fp@0.5": float(np.mean(st >= 0.5)),
        "tv_fp@0.82": float(np.mean(st >= 0.82)),
        "real_fp@0.5": float(np.mean(sr >= 0.5)),
        "real_fp@0.82": float(np.mean(sr >= 0.82)),
        "real_p999": float(np.percentile(sr, 99.9)),
    }


def _split_streams(streams: list[np.ndarray], dev_frac: float, rng: np.random.Generator) -> tuple[list[np.ndarray], list[np.ndarray]]:
    perm = rng.permutation(len(streams))
    n_dev = max(1, int(round(len(streams) * dev_frac)))
    dev_idx = set(perm[:n_dev].tolist())
    tr = [s for i, s in enumerate(streams) if i not in dev_idx]
    dv = [s for i, s in enumerate(streams) if i in dev_idx]
    return tr, dv


def _update_ema(ema_model: nn.Module, model: nn.Module, decay: float = 0.992) -> None:
    with torch.no_grad():
        for p_ema, p in zip(ema_model.parameters(), model.parameters()):
            p_ema.mul_(decay).add_(p, alpha=1.0 - decay)
        for b_ema, b in zip(ema_model.buffers(), model.buffers()):
            b_ema.copy_(b)


def train_full_member(
    name: str,
    model: nn.Module,
    seed: int,
    tr_pos: np.ndarray,
    dev_pos: np.ndarray,
    tr_pre: np.ndarray,
    tr_adv: np.ndarray,
    dev_adv: np.ndarray,
    tr_tv: np.ndarray,
    dev_tv: np.ndarray,
    tr_noise: np.ndarray,
    real_pool: EmbeddingStreamPool,
    dev_real: np.ndarray,
    device: torch.device,
    stage1_epochs: int,
    stage2_epochs: int,
    stage3_epochs: int,
    stage4_epochs: int,
    batch_size: int = 1024,
    steps_per_epoch: int = 140,
) -> tuple[nn.Module, dict[str, object]]:
    torch.manual_seed(seed)
    np.random.seed(seed)
    rng = np.random.default_rng(seed)

    model = model.to(device)
    ema_model = copy.deepcopy(model).to(device)
    n_params = sum(p.numel() for p in model.parameters())
    print(f"\n================ Member [{name}] (params={n_params:,}, seed={seed}) ================")

    mined_negs = np.empty((0, 16, 96), dtype=np.float16)
    hard_pos = np.empty((0, 16, 96), dtype=np.float16)
    best_score = -1e9
    best_state = None

    def run_stage(
        stage_name: str,
        epochs: int,
        lr: float,
        mined_frac: float,
        hard_pos_frac: float,
        neg_weight: float,
        pos_weight: float,
        use_ema: bool,
        gamma_neg: float,
    ) -> None:
        nonlocal best_score, best_state
        opt = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=2.5e-4)
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=epochs, eta_min=lr * 0.03)
        if use_ema:
            ema_model.load_state_dict(model.state_dict())

        # Batch composition (1024):
        #   - 32% positives (327, with clean-labeled +1..+20 dB & 20% hard-pos co-mining)
        #   - 13% adversarial phonetic near-misses (133)
        #   - 11% synthetic TV/podcast confusers (113)
        #   - 4%  early-prefix hard negs (41)
        #   - 4%  pure treadmill/room/silence noise (41)
        #   - 36% real human speech (mined GPU HNM + fresh 350h streams)
        n_pos_total = int(batch_size * 0.32)
        n_hpos = int(n_pos_total * hard_pos_frac) if hard_pos.shape[0] > 0 else 0
        n_pos = n_pos_total - n_hpos
        n_adv = int(batch_size * 0.13)
        n_tv = int(batch_size * 0.11)
        n_pre = int(batch_size * 0.04)
        n_noi = int(batch_size * 0.04)
        n_real_total = batch_size - (n_pos_total + n_adv + n_tv + n_pre + n_noi)
        n_mined = int(n_real_total * mined_frac) if mined_negs.shape[0] > 0 else 0
        n_real = n_real_total - n_mined

        t_stage = time.time()
        for ep in range(1, epochs + 1):
            model.train()
            loss_sum = 0.0
            for _ in range(steps_per_epoch):
                pos_parts = [tr_pos[rng.integers(0, tr_pos.shape[0], size=n_pos)].astype(np.float32)]
                pos_w = [np.full(n_pos, pos_weight, dtype=np.float32)]
                if n_hpos > 0:
                    pos_parts.append(hard_pos[rng.integers(0, hard_pos.shape[0], size=n_hpos)].astype(np.float32))
                    pos_w.append(np.full(n_hpos, pos_weight * 1.15, dtype=np.float32))

                x_adv = tr_adv[rng.integers(0, tr_adv.shape[0], size=n_adv)].astype(np.float32)
                x_tv = tr_tv[rng.integers(0, tr_tv.shape[0], size=n_tv)].astype(np.float32)
                x_pre = tr_pre[rng.integers(0, tr_pre.shape[0], size=n_pre)].astype(np.float32)
                x_noi = tr_noise[rng.integers(0, tr_noise.shape[0], size=n_noi)].astype(np.float32)
                x_real = real_pool.sample_windows(n_real, rng)

                parts = pos_parts + [x_adv, x_tv, x_pre, x_noi, x_real]
                weights_p = pos_w + [
                    np.full(n_adv, neg_weight * 1.35, dtype=np.float32),
                    np.full(n_tv, neg_weight * 1.70, dtype=np.float32),
                    np.full(n_pre, neg_weight * 1.15, dtype=np.float32),
                    np.full(n_noi, neg_weight * 1.0, dtype=np.float32),
                    np.full(n_real, neg_weight * 1.15, dtype=np.float32),
                ]
                if n_mined > 0:
                    x_min = mined_negs[rng.integers(0, mined_negs.shape[0], size=n_mined)].astype(np.float32)
                    parts.append(x_min)
                    weights_p.append(np.full(n_mined, neg_weight * 2.0, dtype=np.float32))

                xb = torch.from_numpy(np.concatenate(parts, axis=0)).to(device, non_blocking=True)
                yb = torch.zeros(batch_size, dtype=torch.float32, device=device)
                yb[:n_pos_total] = 1.0
                wb = torch.from_numpy(np.concatenate(weights_p, axis=0)).to(device, non_blocking=True)

                xb = augment_feature_batch(xb, yb)
                logits = model.forward_logits(xb).squeeze(1)
                loss = asymmetric_focal_bce_with_logits(
                    logits, yb, wb, gamma_pos=1.2, gamma_neg=gamma_neg, pos_label_smooth=0.0
                )

                opt.zero_grad(set_to_none=True)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(model.parameters(), 2.0)
                opt.step()
                if use_ema:
                    _update_ema(ema_model, model, decay=0.992)
                loss_sum += float(loss.item())
            sched.step()

            if ep % 5 == 0 or ep == epochs:
                eval_net = ema_model if use_ema else model
                m = evaluate_internal_dev(eval_net, dev_pos, dev_adv, dev_tv, dev_real, device)
                score = (
                    0.45 * m["pos_rec@0.82"]
                    + 0.55 * m["pos_rec@0.92"]
                    - 1.8 * m["adv_fp@0.82"]
                    - 4.0 * m["tv_fp@0.5"]
                    - 8.0 * m["real_fp@0.5"]
                    - 25.0 * m["real_fp@0.82"]
                )
                if stage_name in ("stage3", "stage4") and score > best_score:
                    best_score = score
                    best_state = {k: v.detach().cpu().clone() for k, v in eval_net.state_dict().items()}
                print(
                    f"  [{name}:{stage_name} ep {ep:2d}/{epochs}] loss={loss_sum/steps_per_epoch:.4f} | "
                    f"devPos@0.82={100*m['pos_rec@0.82']:.2f}% @0.92={100*m['pos_rec@0.92']:.2f}% | "
                    f"adv@0.82={100*m['adv_fp@0.82']:.2f}% tv@0.5={100*m['tv_fp@0.5']:.2f}% | "
                    f"real@0.5={100*m['real_fp@0.5']:.3f}% @0.82={100*m['real_fp@0.82']:.4f}% (p99.9={m['real_p999']:.3f}) "
                    f"[{time.time()-t_stage:.1f}s]"
                )
        if use_ema:
            model.load_state_dict(ema_model.state_dict())

    run_stage("stage1", stage1_epochs, lr=1.6e-3, mined_frac=0.0, hard_pos_frac=0.0, neg_weight=1.7, pos_weight=1.4, use_ema=False, gamma_neg=2.4)

    t_m = time.time()
    mined1, stats1 = real_pool.mine_hard_negatives(model, device, top_k=135_000, min_score=0.05, stride=2, seed=seed + 11)
    hard_pos = mine_hard_positives(model, tr_pos, device, frac=0.22)
    print(f"  [{name}] HNM R1 ({time.time()-t_m:.1f}s): {stats1} | hard_pos={hard_pos.shape[0]}")
    mined_negs = mined1

    run_stage("stage2", stage2_epochs, lr=5.0e-4, mined_frac=0.55, hard_pos_frac=0.22, neg_weight=2.2, pos_weight=1.5, use_ema=True, gamma_neg=2.7)

    t_m = time.time()
    mined2, stats2 = real_pool.mine_hard_negatives(model, device, top_k=135_000, min_score=0.04, stride=1, seed=seed + 29)
    hard_pos = mine_hard_positives(model, tr_pos, device, frac=0.18)
    print(f"  [{name}] HNM R2 ({time.time()-t_m:.1f}s): {stats2} | hard_pos={hard_pos.shape[0]}")
    if mined2.shape[0] > 0:
        keep1 = mined1[:40_000] if mined1.shape[0] > 0 else np.empty((0, 16, 96), dtype=np.float16)
        mined_negs = np.concatenate([keep1, mined2], axis=0)

    run_stage("stage3", stage3_epochs, lr=2.5e-4, mined_frac=0.60, hard_pos_frac=0.18, neg_weight=2.6, pos_weight=1.6, use_ema=True, gamma_neg=2.8)

    t_m = time.time()
    mined3, stats3 = real_pool.mine_hard_negatives(model, device, top_k=135_000, min_score=0.03, stride=1, seed=seed + 53)
    print(f"  [{name}] HNM R3 ({time.time()-t_m:.1f}s): {stats3}")
    if mined3.shape[0] > 0:
        keep2 = mined2[:35_000] if mined2.shape[0] > 0 else np.empty((0, 16, 96), dtype=np.float16)
        mined_negs = np.concatenate([keep2, mined3], axis=0)

    run_stage("stage4", stage4_epochs, lr=1.2e-4, mined_frac=0.62, hard_pos_frac=0.18, neg_weight=2.8, pos_weight=1.6, use_ema=True, gamma_neg=2.9)

    if best_state is not None:
        model.load_state_dict(best_state)
        print(f"  [{name}] Loaded best dev checkpoint (score={best_score:.4f})")

    return model, {"name": name, "params": n_params, "hnm_r1": stats1, "hnm_r2": stats2, "hnm_r3": stats3, "best_score": best_score}


def calibrate_ensemble_platt_on_dev(
    ensemble: HeyTreddyEnsemble,
    dev_pos: np.ndarray,
    dev_tv: np.ndarray,
    dev_adv: np.ndarray,
    dev_streams: list[np.ndarray],
    device: torch.device,
) -> tuple[float, float, dict[str, float]]:
    """Leak-free Platt (scale, bias) calibration strictly on internal dev (~28h unseen streams + dev_pos/tv)."""
    ensemble = ensemble.to(device).eval()
    dev_hours = sum(max(0, s.shape[0] - 15) for s in dev_streams) * 0.08 / 3600.0
    print(f"\n=== Leak-Free Ensemble Platt Calibration on Internal Dev ({dev_hours:.2f} h unseen streams) ===")

    pos_logits = _score_array_logits(ensemble, dev_pos, device)
    tv_logits = _score_array_logits(ensemble, dev_tv, device)
    adv_logits = _score_array_logits(ensemble, dev_adv, device)
    stream_logits = _score_streams_logits(ensemble, dev_streams, device)

    scale = 1.15
    candidates = np.round(np.arange(-0.40, 1.15, 0.05), 2)
    zero_fa_biases: list[float] = []
    rows = []
    for bias in candidates:
        fas = sum(
            len(simulate_activation_policy(_sigmoid(sl * scale + bias), 0.82, 2, 0.92, 0.38))
            for sl in stream_logits
        )
        tv_fp92 = int(np.sum(_sigmoid(tv_logits * scale + bias) >= 0.92))
        pos82 = float(np.mean(_sigmoid(pos_logits * scale + bias) >= 0.82))
        pos92 = float(np.mean(_sigmoid(pos_logits * scale + bias) >= 0.92))
        adv92 = float(np.mean(_sigmoid(adv_logits * scale + bias) >= 0.92))
        rows.append((float(bias), fas, tv_fp92, pos82, pos92, adv92))
        if fas == 0 and tv_fp92 == 0:
            zero_fa_biases.append(float(bias))

    if zero_fa_biases:
        max_safe = max(zero_fa_biases)
        chosen_bias = round(max(-0.30, min(0.75, max_safe - 0.15)), 2)
    else:
        zero_stream = [r[0] for r in rows if r[1] == 0]
        chosen_bias = round(max(zero_stream) - 0.20, 2) if zero_stream else 0.0

    for bias, fas, tv_fp92, pos82, pos92, adv92 in rows:
        if abs(bias - chosen_bias) <= 0.25 or abs(bias) < 1e-6:
            mark = " <-- CHOSEN" if abs(bias - chosen_bias) < 1e-6 else ""
            print(
                f"  scale={scale:.2f} bias={bias:+5.2f} | devStreams({dev_hours:.1f}h) BALANCED FAs={fas:2d} ({fas/max(1e-6,dev_hours):.3f}/hr) | "
                f"devTV@0.92={tv_fp92:2d} | devPos@0.82={100*pos82:.2f}% @0.92={100*pos92:.2f}% | devAdv@0.92={100*adv92:.2f}%{mark}"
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


def train_pipeline(
    work_dir: Path,
    output_onnx: Path,
    seed: int = 42,
    stage1_epochs: int = 28,
    stage2_epochs: int = 20,
    stage3_epochs: int = 20,
    stage4_epochs: int = 14,
    batch_size: int = 1024,
    steps_per_epoch: int = 140,
) -> dict[str, object]:
    rng = np.random.default_rng(seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    if device.type == "cpu":
        torch.set_num_threads(min(16, torch.get_num_threads()))
    print(f"Training HeyTreddyEnsemble v3 (2 full-power architectures, 3-round HNM) on device={device}")

    feat_dir = work_dir / "features"
    # Prefer clean-labeled +1..+20 dB v3 positive windows (falls back to v2 if absent)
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
    stream_files = [
        "train_librispeech_clean_streams.npz",
        "train_librispeech_noisy_streams.npz",
        "train_speech_commands_streams.npz",
        "train_librispeech_v3_tv_streams.npz",
        "train_librispeech_v3_clean_streams.npz",
        "train_librispeech_v3_noisy_streams.npz",
        "train_librispeech_v3_noisy2_streams.npz",
    ]
    for name in stream_files:
        p = feat_dir / name
        if p.exists():
            st = load_streams_npz(p)
            ts, ds = _split_streams(st, dev_frac=0.08, rng=rng)
            tr_streams.extend(ts)
            dev_streams.extend(ds)

    real_pool = EmbeddingStreamPool(tr_streams)
    dev_real_pool = EmbeddingStreamPool(dev_streams)
    dev_real = dev_real_pool.sample_windows(45_000, rng).astype(np.float16)

    print(
        f"Loaded v3 leak-free tensors: tr_pos={tr_pos.shape}, dev_pos={dev_pos.shape}, "
        f"tr_adv={tr_adv.shape}, tr_tv={tr_tv.shape}, dev_tv={dev_tv.shape}, "
        f"tr_pre={tr_pre.shape}, tr_noise={tr_noise.shape}, "
        f"real_tr_windows={real_pool.total_windows:,} ({len(tr_streams)} streams), "
        f"real_dev_windows={dev_real_pool.total_windows:,} ({len(dev_streams)} streams)"
    )

    specs = [
        ("ConvPyramidFull", HeyTreddyNet(in_dim=96, branch_ch=48, mid_ch=64, dropout=0.22), seed),
        ("GatedResFull", GatedResConvNet(in_dim=96, ch=56, dropout=0.22), seed + 2026),
    ]

    trained_members: list[nn.Module] = []
    member_reports: list[dict[str, object]] = []
    for m_name, m_net, m_seed in specs:
        m_trained, m_rep = train_full_member(
            name=m_name,
            model=m_net,
            seed=m_seed,
            tr_pos=tr_pos,
            dev_pos=dev_pos,
            tr_pre=tr_pre,
            tr_adv=tr_adv,
            dev_adv=dev_adv,
            tr_tv=tr_tv,
            dev_tv=dev_tv,
            tr_noise=tr_noise,
            real_pool=real_pool,
            dev_real=dev_real,
            device=device,
            stage1_epochs=stage1_epochs,
            stage2_epochs=stage2_epochs,
            stage3_epochs=stage3_epochs,
            stage4_epochs=stage4_epochs,
            batch_size=batch_size,
            steps_per_epoch=steps_per_epoch,
        )
        trained_members.append(m_trained.cpu())
        member_reports.append(m_rep)

    raw_ens = HeyTreddyEnsemble(trained_members, logit_bias=0.0, logit_scale=1.0)
    chosen_scale, chosen_bias, cal_stats = calibrate_ensemble_platt_on_dev(
        raw_ens, dev_pos, dev_tv, dev_adv, dev_streams, device
    )

    final_ens = HeyTreddyEnsemble(trained_members, logit_bias=chosen_bias, logit_scale=chosen_scale).cpu().eval()
    ckpt_dir = work_dir / "models"
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    torch.save(final_ens.state_dict(), ckpt_dir / "hey_treddy_v3_full_ensemble.pt")

    export_info = export_dropin_onnx(final_ens, output_onnx, opset_version=13)
    print("Exported drop-in v3 ensemble ONNX:", json.dumps(export_info, indent=2))

    summary = {
        "export": export_info,
        "calibration": cal_stats,
        "members": member_reports,
    }
    (ckpt_dir / "train_summary_v3.json").write_text(json.dumps(summary, indent=2))
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Train Hey Treddy v3 2-architecture full-power ensemble with 3-round 350h GPU HNM.")
    parser.add_argument("--work-dir", type=Path, default=Path("/tmp/hey-treddy-train"))
    parser.add_argument("--output-onnx", type=Path, default=Path("kotlin/app/src/main/assets/hey_treddy.onnx"))
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--stage1-epochs", type=int, default=28)
    parser.add_argument("--stage2-epochs", type=int, default=20)
    parser.add_argument("--stage3-epochs", type=int, default=20)
    parser.add_argument("--stage4-epochs", type=int, default=14)
    args = parser.parse_args()

    train_pipeline(
        work_dir=args.work_dir,
        output_onnx=args.output_onnx,
        seed=args.seed,
        stage1_epochs=args.stage1_epochs,
        stage2_epochs=args.stage2_epochs,
        stage3_epochs=args.stage3_epochs,
        stage4_epochs=args.stage4_epochs,
    )


if __name__ == "__main__":
    main()
