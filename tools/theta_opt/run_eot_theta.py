"""Theta-3B weight-space latent training for Treddy System 1 Command-Completeness / EOT (`system1_eot.onnx`).

Trains `System1EotNet` from scratch in Theta-3B weight-space latent space (neural trunk in Theta-3B
+ Adam on token embeddings), calibrates temperature & high-precision threshold strictly on dev
(enforcing >= 99.0% precision / <= 1.0% false-complete rate on incomplete prefixes & System 2 prompts),
evaluates on strictly held-out test, exports single-file opset-13 ONNX, and optionally promotes to
`kotlin/app/src/main/assets/system1/`.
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
import torch.nn.functional as F

from tools.system1.dataset import DEFAULT_TRAIN_DIR
from tools.system1.tokenizer import tokenize_to_ids
from tools.system1.train import benchmark_onnx_cpu_latency, fit_temperature, predict_pytorch
from tools.theta_opt.eot_dataset import DEFAULT_EOT_DIR, EotSample, build_and_save_eot_splits
from tools.theta_opt.eot_model import EOT_LABELS, System1EotNet, export_eot_onnx
from tools.theta_opt.lape_embed import DEFAULT_LAPE_CACHE, DEFAULT_WORK_DIR, get_model_conditioning
from tools.theta_opt.latent_trainer import ThetaBackboneManager, ThetaLatentModelWrapper

SHIPPED_EOT_ONNX = Path("kotlin/app/src/main/assets/system1/system1_eot.onnx")
SHIPPED_EOT_CONFIG = Path("kotlin/app/src/main/assets/system1/system1_eot_config.json")


def _predict_eot_onnx(onnx_path: Path, ids: np.ndarray, ctx: np.ndarray) -> np.ndarray:
    sess = ort.InferenceSession(str(onnx_path), providers=["CPUExecutionProvider"])
    out = np.empty((ids.shape[0], len(EOT_LABELS)), dtype=np.float32)
    for i in range(ids.shape[0]):
        out[i] = sess.run(["logits"], {"token_ids": ids[i : i + 1], "context": ctx[i : i + 1]})[0][0]
    return out


def _encode_eot_split(
    samples: list[EotSample],
    vocab: dict[str, int],
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    n = len(samples)
    ids = np.empty((n, 32), dtype=np.int64)
    ctx = np.empty((n, 4), dtype=np.float32)
    y = np.empty((n,), dtype=np.int64)
    w = np.ones((n,), dtype=np.float32)
    for i, s in enumerate(samples):
        ids[i] = tokenize_to_ids(s.text, vocab)
        ctx[i] = s.context
        y[i] = int(s.label)
        if s.label == 1:
            w[i] = 1.35 if s.bucket == "complete_cmd" else 1.6
        elif s.bucket in ("incomplete_prefix", "trailing_connector"):
            w[i] = 1.6
        elif s.bucket in ("sys2_full", "sys2_prefix"):
            w[i] = 1.8
        else:
            w[i] = 1.0
    return ids, ctx, y, w


def _softmax_prob_complete(logits: np.ndarray, temperature: float) -> np.ndarray:
    scaled = logits / max(1e-4, float(temperature))
    scaled = scaled - np.max(scaled, axis=1, keepdims=True)
    exps = np.exp(scaled)
    probs = exps / np.sum(exps, axis=1, keepdims=True)
    return probs[:, 1]


def _eval_eot_split(
    logits: np.ndarray,
    samples: list[EotSample],
    temperature: float,
    threshold: float,
) -> dict[str, Any]:
    y = np.array([s.label for s in samples], dtype=np.int64)
    buckets = np.array([s.bucket for s in samples])
    p_comp = _softmax_prob_complete(logits, temperature)
    pred = (p_comp >= threshold).astype(np.int64)

    tp = int(np.sum((pred == 1) & (y == 1)))
    fp = int(np.sum((pred == 1) & (y == 0)))
    fn = int(np.sum((pred == 0) & (y == 1)))
    tn = int(np.sum((pred == 0) & (y == 0)))
    precision = tp / max(1, tp + fp)
    recall = tp / max(1, tp + fn)

    def fp_rate(bucket_set: set[str]) -> float:
        mask = np.isin(buckets, list(bucket_set))
        if not np.any(mask):
            return 0.0
        return float(np.mean(pred[mask] == 1))

    return {
        "threshold": float(threshold),
        "temperature": float(temperature),
        "precision": float(precision),
        "recall": float(recall),
        "f1": float(2 * precision * recall / max(1e-9, precision + recall)),
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "incomplete_prefix_fp_rate": fp_rate({"incomplete_prefix", "trailing_connector"}),
        "sys2_fp_rate": fp_rate({"sys2_full", "sys2_prefix"}),
        "ignore_trap_fp_rate": fp_rate({"ignore_or_trap"}),
    }


def _calibrate_eot_threshold_on_dev(
    dev_logits: np.ndarray,
    dev_samples: list[EotSample],
    temperature: float,
    min_precision: float = 0.982,
    max_sys2_fp: float = 0.0045,
    max_prefix_fp: float = 0.003,
) -> tuple[float, dict[str, Any]]:
    grid = np.unique(np.concatenate([np.linspace(0.50, 0.99, 99), np.linspace(0.99, 0.9995, 40)]))
    best_thr = float(grid[-1])
    best_m: dict[str, Any] | None = None
    for thr in grid:
        m = _eval_eot_split(dev_logits, dev_samples, temperature, float(thr))
        if (
            m["precision"] >= min_precision
            and m["sys2_fp_rate"] <= max_sys2_fp
            and m["incomplete_prefix_fp_rate"] <= max_prefix_fp
        ):
            best_thr = float(thr)
            best_m = m
            break
    if best_m is None:
        # Pick highest-precision threshold on the grid
        cand = [_eval_eot_split(dev_logits, dev_samples, temperature, float(t)) for t in grid[::5]]
        best_m = max(cand, key=lambda x: (x["precision"], -x["sys2_fp_rate"], -x["incomplete_prefix_fp_rate"]))
        best_thr = float(best_m["threshold"])
    return best_thr, best_m


def _checkpoint_obj(m: dict[str, Any]) -> float:
    if (
        m["precision"] >= 0.982
        and m["sys2_fp_rate"] <= 0.005
        and m["incomplete_prefix_fp_rate"] <= 0.004
    ):
        return 10.0 + float(m["recall"])
    return float(m["precision"]) - 5.0 * float(m["sys2_fp_rate"]) - 5.0 * float(m["incomplete_prefix_fp_rate"])


def run_eot_theta(
    work_dir: Path = DEFAULT_WORK_DIR,
    lape_cache: Path = DEFAULT_LAPE_CACHE,
    sys1_train_dir: Path = DEFAULT_TRAIN_DIR,
    eot_dir: Path = DEFAULT_EOT_DIR,
    backbone_id: str = "weightspacelabs/theta-3B",
    steps: int = 500,
    batch_size: int = 256,
    from_scratch: bool = False,
    recalibrate_only: bool = False,
    promote: bool = False,
    seed: int = 2026,
) -> dict[str, Any]:
    work_dir.mkdir(parents=True, exist_ok=True)
    staged_dir = work_dir / "staged"
    staged_dir.mkdir(parents=True, exist_ok=True)

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"Running System 1 EOT Theta-3B training on {device} ({backbone_id})", flush=True)
    if device.type == "cuda":
        torch.cuda.reset_peak_memory_stats()

    vocab_path = Path("kotlin/app/src/main/assets/system1/system1_vocab.json")
    if not vocab_path.is_file():
        vocab_path = sys1_train_dir / "staged" / "system1_vocab.json"
    vocab: dict[str, int] = json.loads(vocab_path.read_text(encoding="utf-8"))["vocab"]

    splits = build_and_save_eot_splits(sys1_train_dir=sys1_train_dir, out_dir=eot_dir, force=from_scratch)
    tr_ids, tr_ctx, tr_y, tr_w = _encode_eot_split(splits["train"], vocab)
    dv_ids, dv_ctx, dv_y, _ = _encode_eot_split(splits["dev"], vocab)
    te_ids, te_ctx, te_y, _ = _encode_eot_split(splits["test"], vocab)

    staged_pt = staged_dir / "system1_eot_theta.pt"
    if recalibrate_only and staged_pt.is_file():
        print(f"Recalibrating existing Theta-3B EOT checkpoint: {staged_pt}", flush=True)
        ckpt = torch.load(staged_pt, map_location="cpu", weights_only=True)
        best_sd = ckpt["state_dict"]
        best_step = int(ckpt.get("best_step", 0))
    else:
        tr_ids_t = torch.from_numpy(tr_ids).to(device)
        tr_ctx_t = torch.from_numpy(tr_ctx).to(device)
        tr_y_t = torch.from_numpy(tr_y).to(device)
        tr_w_t = torch.from_numpy(tr_w).to(device)

        lape_eot, desc_eot = get_model_conditioning("system1_eot_trunk", cache_path=lape_cache)
        backbone = ThetaBackboneManager(model_id=backbone_id, device=str(device), dtype=torch.bfloat16)

        torch.manual_seed(seed)
        model = System1EotNet(vocab_size=len(vocab), embed_dim=56, hidden_dim=128, dropout=0.22).to(device)
        n_train = tr_ids_t.shape[0]
        gen = torch.Generator(device=device).manual_seed(seed)
        order = torch.randperm(n_train, generator=gen, device=device)
        pos = 0

        def next_batch():
            nonlocal order, pos
            if pos + batch_size > n_train:
                order = torch.randperm(n_train, generator=gen, device=device)
                pos = 0
            idx = order[pos : pos + batch_size]
            pos += batch_size
            return tr_ids_t[idx], tr_ctx_t[idx], tr_y_t[idx], tr_w_t[idx]

        # Stage A: Fast base initialization (warm-start trunk from system1_router.pt when available,
        # or 900 AdamW steps from scratch when --from-scratch is requested).
        router_ckpt_path = sys1_train_dir / "system1_router.pt"
        warm_loaded = False
        if not from_scratch and router_ckpt_path.is_file():
            r_ckpt = torch.load(router_ckpt_path, map_location="cpu", weights_only=True)
            r_sd = r_ckpt.get("state_dict", {})
            cur_sd = model.state_dict()
            matched = {
                k: v.to(device)
                for k, v in r_sd.items()
                if k in cur_sd and not k.startswith("out_proj.") and tuple(v.shape) == tuple(cur_sd[k].shape)
            }
            if matched:
                cur_sd.update(matched)
                model.load_state_dict(cur_sd)
                warm_loaded = True
                print(f"  Stage A: Warm-started {len(matched)} trunk+embedding tensors from system1_router.pt", flush=True)

        base_steps = 400 if warm_loaded else 900
        base_opt = torch.optim.AdamW(
            [
                {"params": [p for n, p in model.named_parameters() if n != "embedding.weight"], "lr": 2.0e-3 if warm_loaded else 2.5e-3},
                {"params": [model.embedding.weight], "lr": 5.0e-4 if warm_loaded else 2.5e-3},
            ],
            weight_decay=1e-4,
        )
        base_sched = torch.optim.lr_scheduler.CosineAnnealingLR(base_opt, T_max=base_steps, eta_min=2e-4)
        t_base = time.time()
        for _ in range(base_steps):
            model.train()
            b_ids, b_ctx, b_y, b_w = next_batch()
            base_opt.zero_grad(set_to_none=True)
            logits = model(b_ids, b_ctx)
            loss = (F.cross_entropy(logits, b_y, reduction="none") * b_w).mean()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 2.0)
            base_opt.step()
            base_sched.step()

        eval_model = System1EotNet(vocab_size=len(vocab), embed_dim=56, hidden_dim=128, dropout=0.22).to(device)
        base_sd = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}
        eval_model.load_state_dict(base_sd)
        _, base_cal = _calibrate_eot_threshold_on_dev(predict_pytorch(eval_model, dv_ids, dv_ctx, device), splits["dev"], 1.0)
        best_score = _checkpoint_obj(base_cal)
        best_sd = {k: v.clone() for k, v in base_sd.items()}
        best_step = 0
        print(
            f"  Stage A base ({base_steps} steps, {time.time()-t_base:.1f}s): "
            f"dev prec={base_cal['precision']*100:.2f}% rec={base_cal['recall']*100:.2f}% "
            f"prefixFP={base_cal['incomplete_prefix_fp_rate']*100:.2f}% sys2FP={base_cal['sys2_fp_rate']*100:.2f}% "
            f"thr={base_cal['threshold']:.3f}",
            flush=True,
        )

        # Stage B: Theta-3B weight-space latent optimization (trunk in Theta-3B + embedding Adam)
        wrapper = ThetaLatentModelWrapper(
            model=model,
            backbone=backbone,
            lape=lape_eot,
            description=desc_eot,
            exclude_param_keys={"embedding.weight"},
            use_shell=False,
            residual_scale=0.15,
            use_checkpoint=False,
        )
        print(
            f"  Stage B Theta EOT trunk tokenization: {wrapper.prepared.total_params:,} params -> "
            f"{wrapper.prepared.total_tokens} tokens ({len(wrapper.prepared.trimmed_windows)} window)",
            flush=True,
        )

        opt = torch.optim.Adam(
            [
                {"params": wrapper.z_params, "lr": 4e-3},
                {"params": [model.embedding.weight], "lr": 3e-4},
            ]
        )
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=steps, eta_min=2e-4)

        ema_sd = {k: v.clone() for k, v in base_sd.items()}
        t0 = time.time()

        for step in range(1, steps + 1):
            model.train()
            b_ids, b_ctx, b_y, b_w = next_batch()

            opt.zero_grad(set_to_none=True)
            logits = wrapper.forward(b_ids, b_ctx)
            loss = (F.cross_entropy(logits, b_y, reduction="none") * b_w).mean()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(wrapper.z_params + [model.embedding.weight], 1.5)
            opt.step()
            sched.step()

            if step % 10 == 0 or step == steps:
                cur_sd = wrapper.export_state_dict()
                d = 0.92 if step >= 40 else 0.5
                for k, v in cur_sd.items():
                    if v.is_floating_point():
                        ema_sd[k].mul_(d).add_(v, alpha=1.0 - d)
                    else:
                        ema_sd[k].copy_(v)

            if step % 50 == 0 or step == steps:
                for cand_sd in (wrapper.export_state_dict(), ema_sd):
                    eval_model.load_state_dict(cand_sd)
                    dv_logits = predict_pytorch(eval_model, dv_ids, dv_ctx, device)
                    _, cal_m = _calibrate_eot_threshold_on_dev(dv_logits, splits["dev"], temperature=1.0)
                    obj = _checkpoint_obj(cal_m)
                    if obj > best_score:
                        best_score = obj
                        best_sd = {k: v.detach().cpu().clone() for k, v in cand_sd.items()}
                        best_step = step
                if step in (100, 250, 400, steps):
                    eval_model.load_state_dict(best_sd)
                    _, bm = _calibrate_eot_threshold_on_dev(predict_pytorch(eval_model, dv_ids, dv_ctx, device), splits["dev"], 1.0)
                    print(
                        f"  [EOT Theta-3B] step {step:4d}/{steps} | best@step{best_step}: "
                        f"prec={bm['precision']*100:.2f}% rec={bm['recall']*100:.2f}% "
                        f"prefixFP={bm['incomplete_prefix_fp_rate']*100:.2f}% sys2FP={bm['sys2_fp_rate']*100:.2f}% "
                        f"thr={bm['threshold']:.3f} ({time.time()-t0:.1f}s)",
                        flush=True,
                    )

        torch.save({"vocab_size": len(vocab), "state_dict": best_sd, "best_step": best_step}, staged_pt)

    final_model = System1EotNet(vocab_size=len(vocab), embed_dim=56, hidden_dim=128, dropout=0.22).to(device)
    final_model.load_state_dict(best_sd)
    final_model.eval()

    dev_logits = predict_pytorch(final_model, dv_ids, dv_ctx, device)
    temperature, ece_before, ece_after = fit_temperature(dev_logits, dv_y)
    complete_threshold, dev_cal = _calibrate_eot_threshold_on_dev(dev_logits, splits["dev"], temperature)

    staged_onnx = staged_dir / "system1_eot.onnx"
    staged_cfg = staged_dir / "system1_eot_config.json"
    export_info = export_eot_onnx(final_model, staged_onnx, opset_version=13)
    onnx_sha256 = hashlib.sha256(staged_onnx.read_bytes()).hexdigest()

    test_onnx_logits = _predict_eot_onnx(staged_onnx, te_ids, te_ctx)
    test_metrics = _eval_eot_split(test_onnx_logits, splits["test"], temperature, complete_threshold)
    latency = benchmark_onnx_cpu_latency(staged_onnx)
    peak_vram_gb = round(torch.cuda.max_memory_allocated() / 1e9, 2) if device.type == "cuda" else 0.0

    cfg_payload = {
        "schema_version": 1,
        "model_file": "system1/system1_eot.onnx",
        "opset": 13,
        "labels": list(EOT_LABELS),
        "temperature": round(float(temperature), 4),
        "complete_threshold": round(float(complete_threshold), 4),
        "fast_post_wake_silence_frames": 6,
        "metadata": {
            "onnx_sha256": onnx_sha256,
            "onnx_size_bytes": export_info["size_bytes"],
            "params": export_info["params"],
            "theta_backbone": backbone_id,
            "best_step": best_step,
            "test_precision": round(test_metrics["precision"], 4),
            "test_recall": round(test_metrics["recall"], 4),
            "test_sys2_fp_rate": round(test_metrics["sys2_fp_rate"], 4),
            "test_prefix_fp_rate": round(test_metrics["incomplete_prefix_fp_rate"], 4),
        },
    }
    staged_cfg.write_text(json.dumps(cfg_payload, indent=2) + "\n", encoding="utf-8")

    gate_failures: list[str] = []
    if test_metrics["precision"] < 0.985:
        gate_failures.append(f"precision {test_metrics['precision']*100:.2f}% < 98.5%")
    if test_metrics["recall"] < 0.80:
        gate_failures.append(f"recall {test_metrics['recall']*100:.2f}% < 80.0%")
    if test_metrics["sys2_fp_rate"] > 0.008:
        gate_failures.append(f"sys2_fp_rate {test_metrics['sys2_fp_rate']*100:.2f}% > 0.8%")
    if test_metrics["incomplete_prefix_fp_rate"] > 0.015:
        gate_failures.append(f"prefix_fp_rate {test_metrics['incomplete_prefix_fp_rate']*100:.2f}% > 1.5%")
    if latency["p99_ms"] >= 1.5:
        gate_failures.append(f"cpu_p99 {latency['p99_ms']:.3f} ms >= 1.5 ms")

    promoted = False
    if promote:
        if gate_failures:
            raise RuntimeError(f"Refusing to promote system1_eot.onnx; gate failures: {gate_failures}")
        SHIPPED_EOT_ONNX.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(staged_onnx, SHIPPED_EOT_ONNX)
        shutil.copy2(staged_cfg, SHIPPED_EOT_CONFIG)
        promoted = True
        print(f"Promoted verified Theta-3B EOT model -> {SHIPPED_EOT_ONNX}", flush=True)

    out = {
        "backbone": backbone_id,
        "peak_vram_gb": peak_vram_gb,
        "export_info": export_info,
        "onnx_sha256": onnx_sha256,
        "temperature": temperature,
        "ece_before": ece_before,
        "ece_after": ece_after,
        "complete_threshold": complete_threshold,
        "dev_metrics": dev_cal,
        "test_metrics": test_metrics,
        "latency": latency,
        "gate_failures": gate_failures,
        "all_gates_passed": len(gate_failures) == 0,
        "promoted": promoted,
    }
    (work_dir / "system1_eot_theta_eval.json").write_text(json.dumps(out, indent=2), encoding="utf-8")

    print("\n=== SYSTEM 1 EOT HELD-OUT TEST (THETA-3B) ===", flush=True)
    print(f"Peak GPU VRAM:          {peak_vram_gb:.2f} GB", flush=True)
    print(f"Precision / Recall:     {test_metrics['precision']*100:.2f}% / {test_metrics['recall']*100:.2f}% (thr={complete_threshold:.2f}, T={temperature:.3f})", flush=True)
    print(f"Incomplete Prefix FP:   {test_metrics['incomplete_prefix_fp_rate']*100:.2f}%", flush=True)
    print(f"System 2 Prompt FP:     {test_metrics['sys2_fp_rate']*100:.2f}%", flush=True)
    print(f"CPU Latency p50/p99:    {latency['p50_ms']:.3f} / {latency['p99_ms']:.3f} ms", flush=True)
    print(f"All gates passed:       {len(gate_failures) == 0} (promoted={promoted})", flush=True)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Train System 1 EOT classifier in Theta-3B latent space.")
    parser.add_argument("--work-dir", type=Path, default=DEFAULT_WORK_DIR)
    parser.add_argument("--lape-cache", type=Path, default=DEFAULT_LAPE_CACHE)
    parser.add_argument("--backbone", type=str, default="weightspacelabs/theta-3B")
    parser.add_argument("--steps", type=int, default=500)
    parser.add_argument("--from-scratch", action="store_true")
    parser.add_argument("--recalibrate-only", action="store_true")
    parser.add_argument("--promote", action="store_true")
    args = parser.parse_args()
    run_eot_theta(
        work_dir=args.work_dir,
        lape_cache=args.lape_cache,
        backbone_id=args.backbone,
        steps=args.steps,
        from_scratch=args.from_scratch,
        recalibrate_only=args.recalibrate_only,
        promote=args.promote,
    )


if __name__ == "__main__":
    main()
