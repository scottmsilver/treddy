"""3-stage PyTorch training + full-corpus hard-negative mining for Hey Treddy v2.

Leak-free checkpoint selection:
  - Internal dev positives & adversarial negatives come from speaker-disjoint raw pools
    split BEFORE augmentation & windowing (zero overlapping frames with training).
  - Real-speech streams (boundary-preserved 60 s chunks) are split 90% train+HNM vs
    10% held-out internal dev streams (never trained on and never HNM-mined).
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F

from tools.wake_word.datasets import load_streams_npz
from tools.wake_word.model import HeyTreddyNet, export_dropin_onnx


def asymmetric_focal_bce_with_logits(
    logits: torch.Tensor,
    targets: torch.Tensor,
    weights: torch.Tensor,
    gamma_pos: float = 1.0,
    gamma_neg: float = 2.5,
    pos_label_smooth: float = 0.01,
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
    """Boundary-respecting random window sampler & full-corpus HNM scanner over (T_i, 96) streams."""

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
        # Group by stream for vectorized gather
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
        model: HeyTreddyNet,
        device: torch.device,
        top_k: int = 60_000,
        min_score: float = 0.05,
        batch_size: int = 4096,
        stride: int = 2,
    ) -> tuple[np.ndarray, dict[str, float]]:
        """Scan every in-boundary sliding window across all streams and harvest top false positives."""
        model.eval()
        offsets = np.arange(16, dtype=np.int64)
        # Pack stream chunks into batches of ~batch_size windows across streams for fast GPU scan
        scored_scores: list[np.ndarray] = []
        scored_sidx: list[np.ndarray] = []
        scored_starts: list[np.ndarray] = []
        total_scanned = 0
        above_05 = 0
        above_01 = 0

        buf_wins: list[np.ndarray] = []
        buf_sidx: list[np.ndarray] = []
        buf_starts: list[np.ndarray] = []
        buf_len = 0

        def flush_buf() -> None:
            nonlocal buf_wins, buf_sidx, buf_starts, buf_len, above_05, above_01
            if buf_len == 0:
                return
            x = np.concatenate(buf_wins, axis=0)
            s_arr = np.concatenate(buf_sidx, axis=0)
            st_arr = np.concatenate(buf_starts, axis=0)
            probs = model(torch.from_numpy(x).to(device)).squeeze(1).cpu().numpy()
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
                "above_05": int(above_05),
                "above_01": int(above_01),
                "mined": 0,
            }

        all_scores = np.concatenate(scored_scores)
        all_sidx = np.concatenate(scored_sidx)
        all_starts = np.concatenate(scored_starts)

        if all_scores.size > top_k:
            top_n = int(top_k * 0.75)
            order = np.argpartition(all_scores, -top_n)
            hard_idx = order[-top_n:]
            rest_idx = order[:-top_n]
            rng = np.random.default_rng(777)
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
            "above_05": int(above_05),
            "above_01": int(above_01),
            "mined": int(mined.shape[0]),
            "max_neg_score": float(all_scores.max()),
            "p99_mined_score": float(np.percentile(all_scores[chosen], 99)),
        }
        return mined, stats


@torch.no_grad()
def evaluate_internal_dev(
    model: HeyTreddyNet,
    dev_pos: np.ndarray,
    dev_adv: np.ndarray,
    dev_real: np.ndarray,
    device: torch.device,
) -> dict[str, float]:
    model.eval()

    def score_arr(arr: np.ndarray) -> np.ndarray:
        out = []
        for i in range(0, arr.shape[0], 2048):
            b = torch.from_numpy(arr[i : i + 2048].astype(np.float32)).to(device)
            out.append(model(b).squeeze(1).cpu().numpy())
        return np.concatenate(out) if out else np.empty(0, dtype=np.float32)

    sp = score_arr(dev_pos)
    sa = score_arr(dev_adv)
    sr = score_arr(dev_real)
    return {
        "pos_rec@0.5": float(np.mean(sp >= 0.5)),
        "pos_rec@0.8": float(np.mean(sp >= 0.8)),
        "pos_med": float(np.median(sp)),
        "adv_fp@0.5": float(np.mean(sa >= 0.5)),
        "adv_fp@0.8": float(np.mean(sa >= 0.8)),
        "adv_p99": float(np.percentile(sa, 99)),
        "real_fp@0.5": float(np.mean(sr >= 0.5)),
        "real_fp@0.8": float(np.mean(sr >= 0.8)),
        "real_p99": float(np.percentile(sr, 99)),
    }


def _split_streams(streams: list[np.ndarray], dev_frac: float, rng: np.random.Generator) -> tuple[list[np.ndarray], list[np.ndarray]]:
    perm = rng.permutation(len(streams))
    n_dev = max(1, int(round(len(streams) * dev_frac)))
    dev_idx = set(perm[:n_dev].tolist())
    tr = [s for i, s in enumerate(streams) if i not in dev_idx]
    dv = [s for i, s in enumerate(streams) if i in dev_idx]
    return tr, dv


def train_pipeline(
    work_dir: Path,
    output_onnx: Path,
    seed: int = 42,
    stage1_epochs: int = 36,
    stage2_epochs: int = 28,
    stage3_epochs: int = 20,
    batch_size: int = 512,
    steps_per_epoch: int = 180,
) -> dict[str, object]:
    torch.manual_seed(seed)
    np.random.seed(seed)
    rng = np.random.default_rng(seed)

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    if device.type == "cpu":
        torch.set_num_threads(min(16, torch.get_num_threads()))
    print(f"Training HeyTreddyNet on device={device} (threads={torch.get_num_threads()})")

    feat_dir = work_dir / "features"
    tr_pos = np.load(feat_dir / "train_pos_windows.npy", allow_pickle=False)
    dev_pos = np.load(feat_dir / "dev_pos_windows.npy", allow_pickle=False)
    tr_pre = np.load(feat_dir / "train_prefix_neg_windows.npy", allow_pickle=False)
    tr_adv = np.load(feat_dir / "train_adv_windows.npy", allow_pickle=False)
    dev_adv = np.load(feat_dir / "dev_adv_windows.npy", allow_pickle=False)
    tr_noise = np.load(feat_dir / "train_noise_windows.npy", allow_pickle=False)

    # Strictly disjoint stream-level split (90% train+HNM vs 10% held-out internal dev)
    tr_streams: list[np.ndarray] = []
    dev_streams: list[np.ndarray] = []
    for name in ("train_librispeech_clean_streams.npz", "train_librispeech_noisy_streams.npz", "train_speech_commands_streams.npz"):
        p = feat_dir / name
        if p.exists():
            st = load_streams_npz(p)
            ts, ds = _split_streams(st, dev_frac=0.10, rng=rng)
            tr_streams.extend(ts)
            dev_streams.extend(ds)

    real_pool = EmbeddingStreamPool(tr_streams)
    dev_real_pool = EmbeddingStreamPool(dev_streams)
    dev_real = dev_real_pool.sample_windows(20_000, rng).astype(np.float16)

    print(
        f"Loaded leak-free tensors: tr_pos={tr_pos.shape}, dev_pos={dev_pos.shape}, "
        f"tr_adv={tr_adv.shape}, dev_adv={dev_adv.shape}, tr_pre={tr_pre.shape}, tr_noise={tr_noise.shape}, "
        f"real_tr_windows={real_pool.total_windows:,} ({len(tr_streams)} streams), "
        f"real_dev_windows={dev_real_pool.total_windows:,} ({len(dev_streams)} streams)"
    )

    model = HeyTreddyNet(in_dim=96, branch_ch=48, mid_ch=64, dropout=0.22).to(device)
    print(f"Model params: {sum(p.numel() for p in model.parameters()):,}")

    mined_negs = np.empty((0, 16, 96), dtype=np.float16)
    best_score = -1e9
    best_state = None
    history: list[dict[str, object]] = []

    def run_stage(stage_name: str, epochs: int, lr: float, mined_frac: float, neg_weight: float) -> None:
        nonlocal best_score, best_state
        opt = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=2e-4)
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=epochs, eta_min=lr * 0.03)

        n_pos = int(batch_size * 0.32)
        n_adv = int(batch_size * 0.22)
        n_pre = int(batch_size * 0.06)
        n_noi = int(batch_size * 0.08)
        n_real_total = batch_size - (n_pos + n_adv + n_pre + n_noi)
        n_mined = int(n_real_total * mined_frac) if mined_negs.shape[0] > 0 else 0
        n_real = n_real_total - n_mined

        t_stage = time.time()
        for ep in range(1, epochs + 1):
            model.train()
            loss_sum = 0.0
            for _ in range(steps_per_epoch):
                x_pos = tr_pos[rng.integers(0, tr_pos.shape[0], size=n_pos)].astype(np.float32)
                x_adv = tr_adv[rng.integers(0, tr_adv.shape[0], size=n_adv)].astype(np.float32)
                x_pre = tr_pre[rng.integers(0, tr_pre.shape[0], size=n_pre)].astype(np.float32)
                x_noi = tr_noise[rng.integers(0, tr_noise.shape[0], size=n_noi)].astype(np.float32)
                x_real = real_pool.sample_windows(n_real, rng)

                parts = [x_pos, x_adv, x_pre, x_noi, x_real]
                weights_p = [
                    np.full(n_pos, 1.0, dtype=np.float32),
                    np.full(n_adv, neg_weight * 1.4, dtype=np.float32),
                    np.full(n_pre, neg_weight * 1.2, dtype=np.float32),
                    np.full(n_noi, neg_weight * 1.0, dtype=np.float32),
                    np.full(n_real, neg_weight * 1.1, dtype=np.float32),
                ]
                if n_mined > 0:
                    x_min = mined_negs[rng.integers(0, mined_negs.shape[0], size=n_mined)].astype(np.float32)
                    parts.append(x_min)
                    weights_p.append(np.full(n_mined, neg_weight * 1.8, dtype=np.float32))

                xb = torch.from_numpy(np.concatenate(parts, axis=0)).to(device)
                yb = torch.zeros(batch_size, dtype=torch.float32, device=device)
                yb[:n_pos] = 1.0
                wb = torch.from_numpy(np.concatenate(weights_p, axis=0)).to(device)

                xb = augment_feature_batch(xb, yb)
                logits = model.forward_logits(xb).squeeze(1)
                loss = asymmetric_focal_bce_with_logits(logits, yb, wb)

                opt.zero_grad(set_to_none=True)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(model.parameters(), 2.0)
                opt.step()
                loss_sum += float(loss.item())
            sched.step()

            if ep % 4 == 0 or ep == epochs:
                m = evaluate_internal_dev(model, dev_pos, dev_adv, dev_real, device)
                score = m["pos_rec@0.8"] - 2.5 * m["adv_fp@0.5"] - 4.0 * m["real_fp@0.5"]
                if stage_name != "stage1" and score > best_score:
                    best_score = score
                    best_state = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}
                history.append({"stage": stage_name, "epoch": ep, "loss": loss_sum / steps_per_epoch, **m})
                print(
                    f"  [{stage_name} ep {ep:2d}/{epochs}] loss={loss_sum/steps_per_epoch:.4f} | "
                    f"devPos@0.8={100*m['pos_rec@0.8']:.2f}% (med={m['pos_med']:.3f}) | "
                    f"devAdvFP@0.5={100*m['adv_fp@0.5']:.2f}% (p99={m['adv_p99']:.3f}) | "
                    f"devRealFP@0.5={100*m['real_fp@0.5']:.3f}% (p99={m['real_p99']:.3f}) "
                    f"[{time.time()-t_stage:.1f}s]"
                )

    print("\n=== Stage 1: Base Multi-Voice + Adversarial + Real-Speech Training ===")
    run_stage("stage1", stage1_epochs, lr=1.5e-3, mined_frac=0.0, neg_weight=1.6)

    print("\n=== Mining Hard Negatives (Round 1) over train-only real-speech streams ===")
    t_m = time.time()
    mined1, stats1 = real_pool.mine_hard_negatives(model, device, top_k=65_000, min_score=0.05, stride=2)
    print(f"  HNM Round 1 ({time.time()-t_m:.1f}s): {stats1}")
    mined_negs = mined1

    print("\n=== Stage 2: Hard-Negative Fine-Tuning (Round 1) ===")
    run_stage("stage2", stage2_epochs, lr=4.5e-4, mined_frac=0.60, neg_weight=2.2)

    print("\n=== Mining Hard Negatives (Round 2) over train-only real-speech streams ===")
    t_m = time.time()
    mined2, stats2 = real_pool.mine_hard_negatives(model, device, top_k=50_000, min_score=0.04, stride=1)
    print(f"  HNM Round 2 ({time.time()-t_m:.1f}s): {stats2}")
    if mined2.shape[0] > 0:
        mined_negs = np.concatenate([mined1[:30_000], mined2], axis=0) if mined1.shape[0] > 0 else mined2

    print("\n=== Stage 3: Final Precision & Margin Calibration ===")
    run_stage("stage3", stage3_epochs, lr=1.8e-4, mined_frac=0.65, neg_weight=2.5)

    if best_state is not None:
        model.load_state_dict(best_state)
        print(f"\nLoaded best leak-free dev checkpoint (composite score={best_score:.4f}).")

    ckpt_dir = work_dir / "models"
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    torch.save(model.state_dict(), ckpt_dir / "hey_treddy_v2.pt")
    export_info = export_dropin_onnx(model, output_onnx, opset_version=13)
    print("Exported drop-in ONNX:", json.dumps(export_info, indent=2))

    summary = {"export": export_info, "hnm_round1": stats1, "hnm_round2": stats2, "history": history}
    (ckpt_dir / "train_summary.json").write_text(json.dumps(summary, indent=2))
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Train Hey Treddy v2 wake-word classifier.")
    parser.add_argument("--work-dir", type=Path, default=Path("/tmp/hey-treddy-train"))
    parser.add_argument("--output-onnx", type=Path, default=Path("/tmp/hey-treddy-train/models/hey_treddy_v2.onnx"))
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--stage1-epochs", type=int, default=36)
    parser.add_argument("--stage2-epochs", type=int, default=28)
    parser.add_argument("--stage3-epochs", type=int, default=20)
    args = parser.parse_args()

    train_pipeline(
        work_dir=args.work_dir,
        output_onnx=args.output_onnx,
        seed=args.seed,
        stage1_epochs=args.stage1_epochs,
        stage2_epochs=args.stage2_epochs,
        stage3_epochs=args.stage3_epochs,
    )


if __name__ == "__main__":
    main()
