"""Theta-3B weight-space latent optimization experiments on Treddy's System1RouterNet.

Runs two experiments on the exact leak-free splits from `/tmp/system1-train/splits.json`:
  3A) From-scratch convergence benchmark: Adam on raw weights vs Adam in Theta-3B latent space
      (trunk-latents + raw token embeddings, from identical random initialization w0).
  3B) Latent-prior fine-tuning warm-started bit-for-bit from `/tmp/system1-train/system1_router.pt`,
      selecting strictly on dev composite score, calibrating temperature/thresholds on dev,
      exporting staged opset-13 ONNX, and evaluating head-to-head on the 10,115 held-out test split.

Usage:
    LD_LIBRARY_PATH=/tmp/nv580.178/usr/lib/x86_64-linux-gnu HF_HUB_DISABLE_IMPLICIT_TOKEN=1 \
    PYTHONPATH=. /tmp/hey-treddy-venv/bin/python -m tools.theta_opt.run_system1_theta
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import time
from pathlib import Path
from typing import Any

import numpy as np
import torch
import torch.nn.functional as F

from tools.system1.dataset import DEFAULT_TRAIN_DIR, load_splits
from tools.system1.model import System1RouterNet, count_parameters, export_onnx
from tools.system1.tokenizer import LABEL_TO_ID, LABELS, build_vocab, save_vocab_json
from tools.system1.train import (
    DIRECT_ACTION_IDS,
    _TRAP_KEEP_WORDS,
    apply_trap_unk_augmentation,
    benchmark_onnx_cpu_latency,
    calibrate_thresholds_on_dev,
    encode_split,
    evaluate_canonical_traps,
    evaluate_predictions,
    fit_temperature,
    predict_onnx,
    predict_pytorch,
)


def _build_keep_token_lut(vocab: dict[str, int]) -> torch.Tensor:
    lut = torch.zeros((len(vocab),), dtype=torch.bool)
    for tok, idx in vocab.items():
        if tok in _TRAP_KEEP_WORDS:
            lut[idx] = True
    return lut
from tools.theta_opt.lape_embed import DEFAULT_LAPE_CACHE, DEFAULT_WORK_DIR, get_model_conditioning
from tools.theta_opt.latent_trainer import ThetaBackboneManager, ThetaLatentModelWrapper


def _dev_composite_metrics(
    logits: np.ndarray,
    dv_y: np.ndarray,
    direct_mask: np.ndarray,
    stop_mask: np.ndarray,
    sys2_mask: np.ndarray,
    neg_hf_mask: np.ndarray,
    trap_wake_mask: np.ndarray,
) -> dict[str, float]:
    preds = np.argmax(logits, axis=1)
    direct_acc = float(np.mean(preds[direct_mask] == dv_y[direct_mask]))
    stop_rec = float(np.mean(preds[stop_mask] == LABEL_TO_ID["STOP"]))
    sys2_rec = float(np.mean(preds[sys2_mask] == LABEL_TO_ID["ESCALATE_SYS2"]))
    neg_fa = float(np.mean(np.isin(preds[neg_hf_mask], list(DIRECT_ACTION_IDS))))
    wake_trap_fa = float(np.mean(np.isin(preds[trap_wake_mask], list(DIRECT_ACTION_IDS))))
    overall_acc = float(np.mean(preds == dv_y))
    score = 2.0 * direct_acc + 3.0 * stop_rec + 2.0 * sys2_rec - 25.0 * neg_fa - 12.0 * wake_trap_fa
    return {
        "score": score,
        "overall_acc": overall_acc,
        "direct_acc": direct_acc,
        "stop_rec": stop_rec,
        "sys2_rec": sys2_rec,
        "neg_fa": neg_fa,
        "wake_trap_fa": wake_trap_fa,
    }


def _run_scratch_benchmark(
    backbone: ThetaBackboneManager,
    lape_trunk: dict[str, torch.Tensor],
    desc_trunk: torch.Tensor,
    tr_tensors: tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor],
    dv_ids: np.ndarray,
    dv_ctx: np.ndarray,
    dv_y: np.ndarray,
    dev_masks: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    keep_lut: torch.Tensor,
    vocab_size: int,
    device: torch.device,
    steps: int = 800,
    batch_size: int = 256,
    eval_every: int = 50,
    seed: int = 2026,
) -> dict[str, Any]:
    """Experiment 3A: From-scratch Adam on raw weights vs Adam in Theta-3B latent space."""
    tr_ids, tr_ctx, tr_y, tr_w, tr_neg = tr_tensors
    n_train = tr_ids.shape[0]

    torch.manual_seed(seed)
    base_init = System1RouterNet(vocab_size=vocab_size, num_classes=len(LABELS), embed_dim=56, hidden_dim=128, dropout=0.25)
    w0_state = {k: v.detach().cpu().clone() for k, v in base_init.state_dict().items()}

    def make_batch_iter(run_seed: int):
        gen = torch.Generator(device=device).manual_seed(run_seed)
        order = torch.randperm(n_train, generator=gen, device=device)
        pos = 0
        while True:
            if pos + batch_size > n_train:
                order = torch.randperm(n_train, generator=gen, device=device)
                pos = 0
            idx = order[pos : pos + batch_size]
            pos += batch_size
            yield (
                apply_trap_unk_augmentation(tr_ids[idx], tr_neg[idx], keep_lut, p=0.35),
                tr_ctx[idx],
                tr_y[idx],
                tr_w[idx],
            )

    # 1) Baseline: standard AdamW on raw weights
    print(f"\n[3A] From-scratch baseline: AdamW on raw System1RouterNet weights ({steps} steps)...", flush=True)
    adam_model = System1RouterNet(vocab_size=vocab_size, num_classes=len(LABELS), embed_dim=56, hidden_dim=128, dropout=0.25).to(device)
    adam_model.load_state_dict(w0_state)
    adam_opt = torch.optim.AdamW(adam_model.parameters(), lr=2.5e-3, weight_decay=1e-4)
    adam_curve: list[dict[str, float]] = []
    batch_it = make_batch_iter(seed)
    t0 = time.time()
    for step in range(1, steps + 1):
        adam_model.train()
        b_ids, b_ctx, b_y, b_w = next(batch_it)
        adam_opt.zero_grad(set_to_none=True)
        logits = adam_model(b_ids, b_ctx)
        loss = (F.cross_entropy(logits, b_y, reduction="none", label_smoothing=0.02) * b_w).mean()
        loss.backward()
        torch.nn.utils.clip_grad_norm_(adam_model.parameters(), 2.0)
        adam_opt.step()
        if step % eval_every == 0 or step == 1:
            dev_logits = predict_pytorch(adam_model, dv_ids, dv_ctx, device)
            m = _dev_composite_metrics(dev_logits, dv_y, *dev_masks)
            m["step"] = float(step)
            m["elapsed_s"] = round(time.time() - t0, 2)
            adam_curve.append(m)
            if step in (50, 200, 400, steps):
                print(
                    f"  Adam step {step:4d}/{steps} | dev overall={m['overall_acc']*100:.2f}% "
                    f"direct={m['direct_acc']*100:.2f}% score={m['score']:.3f} ({m['elapsed_s']:.1f}s)",
                    flush=True,
                )

    # 2) Theta-3B latent optimization on neural trunk (1 window) + Adam on token embeddings
    print(f"\n[3A] From-scratch Theta-3B latent optimization (trunk in Theta-3B + embedding Adam, {steps} steps)...", flush=True)
    theta_model = System1RouterNet(vocab_size=vocab_size, num_classes=len(LABELS), embed_dim=56, hidden_dim=128, dropout=0.25).to(device)
    theta_model.load_state_dict(w0_state)
    wrapper = ThetaLatentModelWrapper(
        model=theta_model,
        backbone=backbone,
        lape=lape_trunk,
        description=desc_trunk,
        exclude_param_keys={"embedding.weight"},
        use_shell=True,
        residual_scale=1.0,
        use_checkpoint=False,
    )
    print(
        f"  Theta trunk tokenization: {wrapper.prepared.total_params:,} params -> "
        f"{wrapper.prepared.total_tokens} tokens ({len(wrapper.prepared.trimmed_windows)} window)",
        flush=True,
    )
    opt = torch.optim.Adam(
        [
            {"params": wrapper.z_params, "lr": 0.02},
            {"params": [theta_model.embedding.weight], "lr": 2.5e-3},
        ]
    )
    eval_model = System1RouterNet(vocab_size=vocab_size, num_classes=len(LABELS), embed_dim=56, hidden_dim=128, dropout=0.25).to(device)
    theta_curve: list[dict[str, float]] = []
    batch_it = make_batch_iter(seed)
    t1 = time.time()
    shell_steps = int(steps * 0.75)
    for step in range(1, steps + 1):
        theta_model.train()
        b_ids, b_ctx, b_y, b_w = next(batch_it)
        opt.zero_grad(set_to_none=True)
        logits = wrapper.forward(b_ids, b_ctx)
        loss = (F.cross_entropy(logits, b_y, reduction="none", label_smoothing=0.02) * b_w).mean()
        loss.backward()
        torch.nn.utils.clip_grad_norm_(wrapper.z_params + [theta_model.embedding.weight], 2.0)
        opt.step()
        if step <= shell_steps:
            wrapper.project_onto_shell_()
        if step % eval_every == 0 or step == 1:
            eval_model.load_state_dict(wrapper.export_state_dict())
            dev_logits = predict_pytorch(eval_model, dv_ids, dv_ctx, device)
            m = _dev_composite_metrics(dev_logits, dv_y, *dev_masks)
            m["step"] = float(step)
            m["elapsed_s"] = round(time.time() - t1, 2)
            theta_curve.append(m)
            if step in (50, 200, 400, steps):
                print(
                    f"  Theta-3B step {step:4d}/{steps} | dev overall={m['overall_acc']*100:.2f}% "
                    f"direct={m['direct_acc']*100:.2f}% score={m['score']:.3f} ({m['elapsed_s']:.1f}s)",
                    flush=True,
                )

    def steps_to_reach(curve: list[dict[str, float]], target_acc: float) -> int | None:
        for row in curve:
            if row["overall_acc"] >= target_acc:
                return int(row["step"])
        return None

    return {
        "steps": steps,
        "batch_size": batch_size,
        "trunk_tokens": wrapper.prepared.total_tokens,
        "trunk_params": wrapper.prepared.total_params,
        "adam_curve": adam_curve,
        "theta_curve": theta_curve,
        "steps_to_90pct": {
            "adam": steps_to_reach(adam_curve, 0.90),
            "theta_3b": steps_to_reach(theta_curve, 0.90),
        },
        "steps_to_93pct": {
            "adam": steps_to_reach(adam_curve, 0.93),
            "theta_3b": steps_to_reach(theta_curve, 0.93),
        },
        "final_dev": {
            "adam": adam_curve[-1],
            "theta_3b": theta_curve[-1],
        },
    }


def _run_checkpoint_finetune(
    backbone: ThetaBackboneManager,
    lape_trunk: dict[str, torch.Tensor],
    desc_trunk: torch.Tensor,
    ckpt_state: dict[str, torch.Tensor],
    tr_tensors: tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor],
    dv_ids: np.ndarray,
    dv_ctx: np.ndarray,
    dv_y: np.ndarray,
    dev_masks: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    keep_lut: torch.Tensor,
    vocab_size: int,
    device: torch.device,
    steps: int = 700,
    batch_size: int = 256,
    eval_every: int = 50,
    seed: int = 77,
) -> tuple[dict[str, torch.Tensor], dict[str, Any]]:
    """Experiment 3B: Warm-start bit-for-bit from system1_router.pt and fine-tune in Theta-3B latent space."""
    tr_ids, tr_ctx, tr_y, tr_w, tr_neg = tr_tensors
    n_train = tr_ids.shape[0]

    model = System1RouterNet(vocab_size=vocab_size, num_classes=len(LABELS), embed_dim=56, hidden_dim=128, dropout=0.25).to(device)
    model.load_state_dict(ckpt_state)

    # Measure exact step-0 dev baseline
    base_dev_logits = predict_pytorch(model, dv_ids, dv_ctx, device)
    base_dev = _dev_composite_metrics(base_dev_logits, dv_y, *dev_masks)
    print(
        f"\n[3B] Warm-start baseline dev: overall={base_dev['overall_acc']*100:.2f}% "
        f"direct={base_dev['direct_acc']*100:.2f}% stop={base_dev['stop_rec']*100:.2f}% "
        f"hf_fa={base_dev['neg_fa']*100:.3f}% score={base_dev['score']:.4f}",
        flush=True,
    )

    wrapper = ThetaLatentModelWrapper(
        model=model,
        backbone=backbone,
        lape=lape_trunk,
        description=desc_trunk,
        exclude_param_keys={"embedding.weight"},
        use_shell=False,
        residual_scale=0.15,
        use_checkpoint=False,
    )
    # Verify step-0 exact logit parity
    eval_model = System1RouterNet(vocab_size=vocab_size, num_classes=len(LABELS), embed_dim=56, hidden_dim=128, dropout=0.25).to(device)
    eval_model.load_state_dict(wrapper.export_state_dict())
    step0_logits = predict_pytorch(eval_model, dv_ids[:64], dv_ctx[:64], device)
    step0_diff = float(np.max(np.abs(step0_logits - base_dev_logits[:64])))
    assert step0_diff < 1e-4, f"Step-0 warm-start logit drift: {step0_diff}"
    print(f"  Verified step-0 warm-start parity: max_logit_diff={step0_diff:.2e}", flush=True)

    opt = torch.optim.Adam(
        [
            {"params": wrapper.z_params, "lr": 4e-3},
            {"params": [model.embedding.weight], "lr": 3e-4},
        ]
    )
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=steps, eta_min=2e-4)

    ema_state = {k: v.detach().cpu().clone() for k, v in ckpt_state.items()}
    best_dev_score = base_dev["score"]
    best_state = {k: v.detach().cpu().clone() for k, v in ckpt_state.items()}
    best_step = 0
    best_metrics = dict(base_dev)

    gen = torch.Generator(device=device).manual_seed(seed)
    order = torch.randperm(n_train, generator=gen, device=device)
    pos = 0
    t0 = time.time()
    trace: list[dict[str, float]] = []

    for step in range(1, steps + 1):
        model.train()
        if pos + batch_size > n_train:
            order = torch.randperm(n_train, generator=gen, device=device)
            pos = 0
        idx = order[pos : pos + batch_size]
        pos += batch_size

        b_ids = apply_trap_unk_augmentation(tr_ids[idx], tr_neg[idx], keep_lut, p=0.35)
        b_ctx, b_y, b_w = tr_ctx[idx], tr_y[idx], tr_w[idx]

        opt.zero_grad(set_to_none=True)
        logits = wrapper.forward(b_ids, b_ctx)
        loss = (F.cross_entropy(logits, b_y, reduction="none", label_smoothing=0.02) * b_w).mean()
        loss.backward()
        torch.nn.utils.clip_grad_norm_(wrapper.z_params + [model.embedding.weight], 1.5)
        opt.step()
        sched.step()

        if step % 10 == 0 or step == steps:
            cur_sd = wrapper.export_state_dict()
            d = 0.92 if step >= 40 else 0.5
            for k, v in cur_sd.items():
                if v.is_floating_point():
                    ema_state[k].mul_(d).add_(v, alpha=1.0 - d)
                else:
                    ema_state[k].copy_(v)

        if step % eval_every == 0 or step == steps:
            for cand_name, cand_sd in (("raw", wrapper.export_state_dict()), ("ema", ema_state)):
                eval_model.load_state_dict(cand_sd)
                dev_logits = predict_pytorch(eval_model, dv_ids, dv_ctx, device)
                m = _dev_composite_metrics(dev_logits, dv_y, *dev_masks)
                if m["score"] > best_dev_score:
                    best_dev_score = m["score"]
                    best_state = {k: v.detach().cpu().clone() for k, v in cand_sd.items()}
                    best_step = step
                    best_metrics = dict(m)
                    best_metrics["variant"] = cand_name  # type: ignore[assignment]
            m_ema = _dev_composite_metrics(predict_pytorch(eval_model, dv_ids, dv_ctx, device), dv_y, *dev_masks)
            m_ema["step"] = float(step)
            trace.append(m_ema)
            if step in (100, 300, 500, steps):
                print(
                    f"  [3B] step {step:4d}/{steps} | ema dev direct={m_ema['direct_acc']*100:.2f}% "
                    f"stop={m_ema['stop_rec']*100:.2f}% hf_fa={m_ema['neg_fa']*100:.3f}% "
                    f"score={m_ema['score']:.4f} | best={best_dev_score:.4f}@step{best_step} ({time.time()-t0:.1f}s)",
                    flush=True,
                )

    return best_state, {
        "steps": steps,
        "elapsed_s": round(time.time() - t0, 2),
        "baseline_dev": base_dev,
        "best_step": best_step,
        "best_dev": best_metrics,
        "trace": trace,
    }


def run_system1_theta(
    work_dir: Path = DEFAULT_WORK_DIR,
    lape_cache: Path = DEFAULT_LAPE_CACHE,
    backbone_id: str = "weightspacelabs/theta-3B",
    scratch_steps: int = 800,
    finetune_steps: int = 700,
) -> dict[str, Any]:
    work_dir.mkdir(parents=True, exist_ok=True)
    staged_dir = work_dir / "staged"
    staged_dir.mkdir(parents=True, exist_ok=True)

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"Running System1 Theta-3B experiments on {device} ({backbone_id})", flush=True)
    if device.type == "cuda":
        torch.cuda.reset_peak_memory_stats()

    # Load cached leak-free splits & exact vocab matching shipped baseline checkpoint
    splits = load_splits(DEFAULT_TRAIN_DIR / "splits.json")
    train_samples, dev_samples, test_samples = splits["train"], splits["dev"], splits["test"]
    vocab_json_path = DEFAULT_TRAIN_DIR / "staged" / "system1_vocab.json"
    if not vocab_json_path.exists():
        vocab_json_path = Path("kotlin/app/src/main/assets/system1/system1_vocab.json")
    vocab: dict[str, int] = json.loads(vocab_json_path.read_text(encoding="utf-8"))["vocab"]
    ckpt = torch.load(DEFAULT_TRAIN_DIR / "system1_router.pt", map_location="cpu", weights_only=True)
    assert int(ckpt["vocab_size"]) == len(vocab), f"Vocab mismatch: ckpt={ckpt['vocab_size']} vs splits={len(vocab)}"
    ckpt_state: dict[str, torch.Tensor] = ckpt["state_dict"]
    baseline_eval = json.loads((DEFAULT_TRAIN_DIR / "eval_metrics.json").read_text(encoding="utf-8"))

    tr_ids, tr_ctx, tr_y, tr_w, tr_neg = encode_split(train_samples, vocab)
    dv_ids, dv_ctx, dv_y, _, _ = encode_split(dev_samples, vocab)
    te_ids, te_ctx, te_y, _, _ = encode_split(test_samples, vocab)

    tr_tensors = (
        torch.from_numpy(tr_ids).to(device),
        torch.from_numpy(tr_ctx).to(device),
        torch.from_numpy(tr_y).to(device),
        torch.from_numpy(tr_w).to(device),
        torch.from_numpy(tr_neg).to(device),
    )
    keep_lut = _build_keep_token_lut(vocab).to(device)

    direct_mask = np.isin(dv_y, list(DIRECT_ACTION_IDS))
    stop_mask = dv_y == LABEL_TO_ID["STOP"]
    sys2_mask = dv_y == LABEL_TO_ID["ESCALATE_SYS2"]
    neg_hf_mask = np.array(
        [s.bucket in ("hard_trap", "neg_dismiss_trap", "advice_trap", "chatter", "librispeech") for s in dev_samples],
        dtype=np.bool_,
    )
    trap_wake_mask = np.array(
        [s.bucket in ("hard_trap_wake", "neg_dismiss_trap_wake", "advice_trap_wake") for s in dev_samples],
        dtype=np.bool_,
    )
    dev_masks = (direct_mask, stop_mask, sys2_mask, neg_hf_mask, trap_wake_mask)

    lape_trunk, desc_trunk = get_model_conditioning("system1_router_trunk", cache_path=lape_cache)
    backbone = ThetaBackboneManager(model_id=backbone_id, device=str(device), dtype=torch.bfloat16)

    scratch_res = _run_scratch_benchmark(
        backbone=backbone,
        lape_trunk=lape_trunk,
        desc_trunk=desc_trunk,
        tr_tensors=tr_tensors,
        dv_ids=dv_ids,
        dv_ctx=dv_ctx,
        dv_y=dv_y,
        dev_masks=dev_masks,
        keep_lut=keep_lut,
        vocab_size=len(vocab),
        device=device,
        steps=scratch_steps,
    )
    (work_dir / "system1_scratch_curves.json").write_text(json.dumps(scratch_res, indent=2), encoding="utf-8")

    best_state, ft_summary = _run_checkpoint_finetune(
        backbone=backbone,
        lape_trunk=lape_trunk,
        desc_trunk=desc_trunk,
        ckpt_state=ckpt_state,
        tr_tensors=tr_tensors,
        dv_ids=dv_ids,
        dv_ctx=dv_ctx,
        dv_y=dv_y,
        dev_masks=dev_masks,
        keep_lut=keep_lut,
        vocab_size=len(vocab),
        device=device,
        steps=finetune_steps,
    )

    # Calibrate temperature & thresholds STRICTLY on dev, stage ONNX, evaluate on held-out test
    final_model = System1RouterNet(vocab_size=len(vocab), num_classes=len(LABELS), embed_dim=56, hidden_dim=128, dropout=0.25).to(device)
    final_model.load_state_dict(best_state)
    final_model.eval()

    dev_logits = predict_pytorch(final_model, dv_ids, dv_ctx, device)
    temperature, ece_before, ece_after = fit_temperature(dev_logits, dv_y)
    thresholds = calibrate_thresholds_on_dev(dev_logits, dev_samples, temperature)

    staged_onnx = staged_dir / "system1_router_theta.onnx"
    staged_vocab = staged_dir / "system1_vocab_theta.json"
    export_info = export_onnx(final_model, staged_onnx, opset_version=13)
    onnx_sha256 = hashlib.sha256(staged_onnx.read_bytes()).hexdigest()
    save_vocab_json(
        staged_vocab,
        vocab=vocab,
        thresholds=thresholds,
        extra_metadata={
            "onnx_sha256": onnx_sha256,
            "onnx_size_bytes": export_info["size_bytes"],
            "params": export_info["params"],
            "vocab_size": len(vocab),
            "theta_backbone": backbone_id,
            "best_step": ft_summary["best_step"],
        },
    )

    dev_onnx_logits = predict_onnx(staged_onnx, dv_ids, dv_ctx)
    test_onnx_logits = predict_onnx(staged_onnx, te_ids, te_ctx)
    dev_metrics = evaluate_predictions(dev_onnx_logits, dev_samples, thresholds)
    test_metrics = evaluate_predictions(test_onnx_logits, test_samples, thresholds)
    latency = benchmark_onnx_cpu_latency(staged_onnx)
    canonical_traps = evaluate_canonical_traps(staged_onnx, vocab, thresholds)

    peak_vram_gb = round(torch.cuda.max_memory_allocated() / 1e9, 2) if device.type == "cuda" else 0.0

    # Check all 11 mandatory gates
    gate_failures: list[str] = []
    if test_metrics["stop_recall_all"] < 0.995:
        gate_failures.append(f"STOP recall {test_metrics['stop_recall_all']*100:.2f}% < 99.5%")
    if test_metrics["direct_cmd_accuracy_all"] < 0.96:
        gate_failures.append(f"Direct cmd accuracy {test_metrics['direct_cmd_accuracy_all']*100:.2f}% < 96.0%")
    if test_metrics["sys2_recall_all"] < 0.97:
        gate_failures.append(f"ESCALATE_SYS2 recall {test_metrics['sys2_recall_all']*100:.2f}% < 97.0%")
    for key, label in (
        ("fa_all_chatter_hf", "Hard-chatter FA (HF)"),
        ("fa_hard_trap_hf", "Hard-trap FA (HF)"),
        ("fa_neg_dismiss_hf", "Neg/Dismiss FA (HF)"),
        ("fa_neg_dismiss_wake", "Neg/Dismiss FA (Wake)"),
        ("fa_advice_hf", "Advice Q FA (HF)"),
        ("fa_advice_wake", "Advice Q FA (Wake)"),
        ("fa_librispeech_wake", "LibriSpeech FA (Wake)"),
    ):
        if test_metrics[key]["false_actuation_rate"] > 0.005:
            gate_failures.append(f"{label} {test_metrics[key]['false_actuation_rate']*100:.3f}% > 0.5%")
    if latency["p99_ms"] >= 5.0:
        gate_failures.append(f"CPU p99 latency {latency['p99_ms']:.3f} ms >= 5.0 ms")

    out = {
        "backbone": backbone_id,
        "peak_vram_gb": peak_vram_gb,
        "export_info": export_info,
        "onnx_sha256": onnx_sha256,
        "latency": latency,
        "ece_before": ece_before,
        "ece_after": ece_after,
        "temperature": temperature,
        "finetune_summary": ft_summary,
        "dev_metrics": dev_metrics,
        "test_metrics": test_metrics,
        "baseline_test_metrics": baseline_eval["test_metrics"],
        "canonical_traps": canonical_traps,
        "gate_failures": gate_failures,
        "all_gates_passed": len(gate_failures) == 0,
    }
    (work_dir / "system1_theta_eval.json").write_text(json.dumps(out, indent=2), encoding="utf-8")

    b = baseline_eval["test_metrics"]
    t = test_metrics
    print("\n=== SYSTEM 1 HELD-OUT TEST: SHIPPED vs THETA-3B ===", flush=True)
    print(f"Peak GPU VRAM:          {peak_vram_gb:.2f} GB", flush=True)
    print(f"Overall 15-class acc:   {b['overall_accuracy']*100:.2f}% -> {t['overall_accuracy']*100:.2f}%", flush=True)
    print(f"Direct cmd accuracy:    {b['direct_cmd_accuracy_all']*100:.2f}% -> {t['direct_cmd_accuracy_all']*100:.2f}%", flush=True)
    print(f"STOP recall:            {b['stop_recall_all']*100:.2f}% -> {t['stop_recall_all']*100:.2f}%", flush=True)
    print(f"ESCALATE_SYS2 recall:   {b['sys2_recall_all']*100:.2f}% -> {t['sys2_recall_all']*100:.2f}%", flush=True)
    print(
        f"Hard-chatter FA (HF):   {b['fa_all_chatter_hf']['false_actuation_rate']*100:.3f}% -> "
        f"{t['fa_all_chatter_hf']['false_actuation_rate']*100:.3f}%",
        flush=True,
    )
    print(f"All 11 gates passed:    {len(gate_failures) == 0} (failures={gate_failures})", flush=True)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Theta-3B latent optimization on System1RouterNet.")
    parser.add_argument("--work-dir", type=Path, default=DEFAULT_WORK_DIR)
    parser.add_argument("--lape-cache", type=Path, default=DEFAULT_LAPE_CACHE)
    parser.add_argument("--backbone", type=str, default="weightspacelabs/theta-3B")
    parser.add_argument("--scratch-steps", type=int, default=800)
    parser.add_argument("--finetune-steps", type=int, default=700)
    args = parser.parse_args()
    run_system1_theta(
        work_dir=args.work_dir,
        lape_cache=args.lape_cache,
        backbone_id=args.backbone,
        scratch_steps=args.scratch_steps,
        finetune_steps=args.finetune_steps,
    )


if __name__ == "__main__":
    main()
