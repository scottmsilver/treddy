"""Compact 2-stage multi-scale 1D-CNN + attention pooling + context-FiLM router for Treddy System 1.

ONNX Contract (single-file opset 13, compatible with onnxruntime-android:1.18.0):
- Input "token_ids": int64   [1, 32]
- Input "context":   float32 [1, 4]  ([is_workout_active, is_paused, post_wake_word, had_recent_treddy_turn])
- Output "logits":   float32 [1, 15] (raw unnormalized logits over the 15 ordered labels)
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import onnx
import onnxruntime as ort
import torch
import torch.nn as nn
import torch.nn.functional as F

from tools.system1.tokenizer import CONTEXT_FEATURES, LABELS, MAX_LEN, PAD_ID, UNK_ID


class System1RouterNet(nn.Module):
    """Compact ~360K-param 2-stage multi-scale 1D-CNN + masked attention/max/mean pool + FiLM MLP.

    Deliberately avoids BatchNorm1d over padded sequence positions so short 1-3 word
    commands and long 25-word sentences have zero train/eval length distribution shift.
    """

    def __init__(
        self,
        vocab_size: int,
        num_classes: int = len(LABELS),
        context_dim: int = len(CONTEXT_FEATURES),
        embed_dim: int = 56,
        hidden_dim: int = 128,
        dropout: float = 0.25,
    ) -> None:
        super().__init__()
        self.vocab_size = int(vocab_size)
        self.num_classes = int(num_classes)
        self.context_dim = int(context_dim)
        self.embed_dim = int(embed_dim)
        self.hidden_dim = int(hidden_dim)

        self.embedding = nn.Embedding(vocab_size, embed_dim, padding_idx=PAD_ID)
        self.emb_drop = nn.Dropout(dropout * 0.6)

        # Stage 1: Multi-scale n-gram convolutions (unigram, bigram, trigram, 5-gram)
        self.conv1 = nn.Conv1d(embed_dim, 40, kernel_size=1, padding=0)
        self.conv2 = nn.Conv1d(embed_dim, 40, kernel_size=2, padding=0)
        self.conv3 = nn.Conv1d(embed_dim, 40, kernel_size=3, padding=1)
        self.conv5 = nn.Conv1d(embed_dim, 24, kernel_size=5, padding=2)
        c1_dim = 40 + 40 + 40 + 24  # 144

        # Stage 2: Contextual phrase-interaction conv (7-token receptive field)
        c2_dim = 112
        self.conv_ctx = nn.Conv1d(c1_dim, c2_dim, kernel_size=3, padding=1)

        # Learned masked attention pooling over Stage 2 features
        self.attn_proj = nn.Conv1d(c2_dim, 1, kernel_size=1)

        # Triple masked pooling (max + mean + attention) + 2 length/UNK stats
        pooled_dim = c2_dim * 3 + 2  # 338

        self.feat_drop = nn.Dropout(dropout)
        self.text_proj = nn.Linear(pooled_dim, hidden_dim)

        # Context encoder + FiLM modulation (allows context flags to gate text semantics)
        ctx_hidden = 32
        self.ctx_fc1 = nn.Linear(context_dim, ctx_hidden)
        self.ctx_fc2 = nn.Linear(ctx_hidden, ctx_hidden)
        self.film_gamma = nn.Linear(ctx_hidden, hidden_dim)
        self.film_beta = nn.Linear(ctx_hidden, hidden_dim)

        # Final fusion MLP
        self.head_fc = nn.Linear(hidden_dim + ctx_hidden + context_dim, 96)
        self.head_drop = nn.Dropout(dropout)
        self.out_proj = nn.Linear(96, num_classes)

        self._init_weights()

    def _init_weights(self) -> None:
        nn.init.normal_(self.embedding.weight, mean=0.0, std=0.08)
        with torch.no_grad():
            self.embedding.weight[PAD_ID].zero_()
        nn.init.zeros_(self.film_gamma.weight)
        nn.init.zeros_(self.film_gamma.bias)
        nn.init.zeros_(self.film_beta.weight)
        nn.init.zeros_(self.film_beta.bias)

    def forward(self, token_ids: torch.Tensor, context: torch.Tensor) -> torch.Tensor:
        # token_ids: int64 [B, 32], context: float32 [B, 4]
        mask_bool = token_ids != PAD_ID  # [B, 32]
        mask = mask_bool.to(dtype=torch.float32)
        mask_3d = mask.unsqueeze(1)  # [B, 1, 32]
        unk_mask = (token_ids == UNK_ID).to(dtype=torch.float32)

        seq_len = mask.sum(dim=1, keepdim=True)  # [B, 1]
        denom = torch.clamp(seq_len, min=1.0)
        has_tokens = (seq_len > 0.5).to(dtype=torch.float32)
        seq_len_norm = seq_len / float(MAX_LEN)
        unk_ratio = unk_mask.sum(dim=1, keepdim=True) / denom

        # Embed & strictly zero out padding positions
        emb = self.embedding(token_ids)  # [B, 32, D]
        emb = self.emb_drop(emb)
        emb = emb * mask.unsqueeze(-1)
        x = emb.transpose(1, 2)  # [B, D, 32]

        # Stage 1 multi-scale n-gram convs (zero-masked after ReLU so pads stay 0)
        h1 = self.conv1(x)
        h2 = self.conv2(F.pad(x, (0, 1)))
        h3 = self.conv3(x)
        h5 = self.conv5(x)
        h = F.relu(torch.cat([h1, h2, h3, h5], dim=1)) * mask_3d  # [B, 144, 32]

        # Stage 2 phrase-interaction conv (zero-masked after ReLU)
        h2_feat = F.relu(self.conv_ctx(h)) * mask_3d  # [B, 112, 32]

        # 1) Masked max pooling
        neg_fill = torch.full_like(h2_feat, -1e4)
        h_for_max = torch.where(mask_bool.unsqueeze(1), h2_feat, neg_fill)
        max_pool = h_for_max.max(dim=2).values * has_tokens  # [B, 112]

        # 2) Masked mean pooling
        mean_pool = h2_feat.sum(dim=2) / denom  # [B, 112]

        # 3) Masked learned attention pooling
        attn_logits = self.attn_proj(h2_feat)  # [B, 1, 32]
        attn_masked = torch.where(mask_bool.unsqueeze(1), attn_logits, torch.full_like(attn_logits, -1e4))
        attn_weights = torch.softmax(attn_masked, dim=2) * mask_3d  # [B, 1, 32]
        attn_pool = (h2_feat * attn_weights).sum(dim=2) * has_tokens  # [B, 112]

        text_feat = torch.cat([max_pool, mean_pool, attn_pool, seq_len_norm, unk_ratio], dim=1)  # [B, 338]
        text_h = F.relu(self.text_proj(self.feat_drop(text_feat)))  # [B, 128]

        # Context-conditioned FiLM modulation
        ctx_emb = F.relu(self.ctx_fc2(F.relu(self.ctx_fc1(context))))  # [B, 32]
        gamma = self.film_gamma(ctx_emb)
        beta = self.film_beta(ctx_emb)
        modulated = text_h * (1.0 + gamma) + beta

        fused = torch.cat([modulated, ctx_emb, context], dim=1)  # [B, 164]
        head = self.head_drop(F.relu(self.head_fc(fused)))
        logits = self.out_proj(head)  # [B, 15]
        return logits


def count_parameters(model: nn.Module) -> int:
    return sum(p.numel() for p in model.parameters())


def export_onnx(
    model: System1RouterNet,
    onnx_path: Path,
    opset_version: int = 13,
) -> dict[str, Any]:
    """Export single-file opset 13 ONNX model and verify strict PyTorch-to-ONNX parity."""
    model_cpu = model.to("cpu").eval()
    onnx_path.parent.mkdir(parents=True, exist_ok=True)

    data_sidecar = Path(str(onnx_path) + ".data")
    if data_sidecar.exists():
        data_sidecar.unlink()

    dummy_tokens = torch.zeros((1, MAX_LEN), dtype=torch.int64)
    dummy_tokens[0, :4] = torch.tensor([2, 3, 4, 5], dtype=torch.int64)
    dummy_ctx = torch.tensor([[1.0, 0.0, 0.0, 0.0]], dtype=torch.float32)

    with torch.no_grad():
        torch.onnx.export(
            model_cpu,
            (dummy_tokens, dummy_ctx),
            str(onnx_path),
            export_params=True,
            opset_version=opset_version,
            do_constant_folding=True,
            input_names=["token_ids", "context"],
            output_names=["logits"],
            dynamo=False,
        )

    assert not data_sidecar.exists(), f"External ONNX data sidecar created unexpectedly: {data_sidecar}"

    onnx_model = onnx.load(str(onnx_path))
    onnx.checker.check_model(onnx_model)
    opsets = [o.version for o in onnx_model.opset_import if o.domain in ("", "ai.onnx")]
    assert opsets == [opset_version], f"Expected opset [{opset_version}], got {opsets}"

    sess_opts = ort.SessionOptions()
    sess_opts.intra_op_num_threads = 1
    sess_opts.inter_op_num_threads = 1
    sess = ort.InferenceSession(str(onnx_path), sess_options=sess_opts, providers=["CPUExecutionProvider"])

    test_cases = [
        (np.zeros((1, MAX_LEN), dtype=np.int64), np.array([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32)),
        (
            np.array([[min(10, model.vocab_size - 1)] + [0] * (MAX_LEN - 1)], dtype=np.int64),
            np.array([[1.0, 0.0, 1.0, 0.0]], dtype=np.float32),
        ),
        (np.ones((1, MAX_LEN), dtype=np.int64), np.array([[1.0, 1.0, 0.0, 1.0]], dtype=np.float32)),
        (
            np.random.default_rng(123).integers(0, model.vocab_size, size=(1, MAX_LEN), dtype=np.int64),
            np.array([[0.0, 0.0, 1.0, 1.0]], dtype=np.float32),
        ),
    ]

    max_diff = 0.0
    for tids, ctx in test_cases:
        with torch.no_grad():
            pt_out = model_cpu(torch.from_numpy(tids), torch.from_numpy(ctx)).numpy()
        ort_out = sess.run(["logits"], {"token_ids": tids, "context": ctx})[0]
        assert np.all(np.isfinite(pt_out)), "Non-finite PyTorch output"
        assert np.all(np.isfinite(ort_out)), "Non-finite ONNX output"
        diff = float(np.max(np.abs(pt_out - ort_out)))
        max_diff = max(max_diff, diff)

    assert max_diff < 1e-5, f"PyTorch-to-ONNX max diff {max_diff:.2e} exceeded 1e-5"

    size_bytes = onnx_path.stat().st_size
    assert size_bytes < 2 * 1024 * 1024, f"ONNX file too large: {size_bytes} bytes (>= 2 MB)"

    return {
        "onnx_path": str(onnx_path),
        "size_bytes": size_bytes,
        "opsets": opsets,
        "params": count_parameters(model_cpu),
        "max_parity_diff": max_diff,
    }
