"""Compact 3-architecture ensemble wake-word classifier (v3).

Drop-in replacement for hey_treddy.onnx:
  - Input:  "onnx::Flatten_0"  float32 [1, 16, 96]
  - Output: "25"               float32 [1, 1]  (probability in [0, 1])
  - Size:   ~860 KB single-file ONNX (< 1 MB, opset 13, standard ONNX operators)

Ensemble members (diverse temporal inductive biases to crush unseen-speaker tail FPs):
  1. HeyTreddyNet     — Multi-scale (k=3/5) + dilated (d=1/2) Conv1D + 4-segment Avg/Max pyramid
  2. AttnSEConvNet    — Depthwise-separable Conv1D + Squeeze-and-Excitation + 4-query temporal attention
  3. GatedResConvNet  — WaveNet-style gated residual Conv1D (tanh * sigmoid, d=1/2) + 4-segment pyramid
"""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

import numpy as np
import onnx
import onnxruntime as ort
import torch
import torch.nn as nn


class HeyTreddyNet(nn.Module):
    """Multi-scale + dilated temporal Conv1D with residual projection & 4-segment pyramid pooling."""

    def __init__(self, in_dim: int = 96, branch_ch: int = 36, mid_ch: int = 48, dropout: float = 0.28) -> None:
        super().__init__()
        self.in_norm = nn.BatchNorm1d(in_dim)

        self.conv_k3 = nn.Sequential(
            nn.Conv1d(in_dim, branch_ch, kernel_size=3, padding=1, bias=False),
            nn.BatchNorm1d(branch_ch),
            nn.ReLU(inplace=True),
        )
        self.conv_k5 = nn.Sequential(
            nn.Conv1d(in_dim, branch_ch, kernel_size=5, padding=2, bias=False),
            nn.BatchNorm1d(branch_ch),
            nn.ReLU(inplace=True),
        )
        self.drop_conv1 = nn.Dropout(dropout * 0.75)

        c1_out = branch_ch * 2
        half_mid = mid_ch // 2
        self.conv2_d1 = nn.Sequential(
            nn.Conv1d(c1_out, half_mid, kernel_size=3, padding=1, dilation=1, bias=False),
            nn.BatchNorm1d(half_mid),
            nn.ReLU(inplace=True),
        )
        self.conv2_d2 = nn.Sequential(
            nn.Conv1d(c1_out, mid_ch - half_mid, kernel_size=3, padding=2, dilation=2, bias=False),
            nn.BatchNorm1d(mid_ch - half_mid),
            nn.ReLU(inplace=True),
        )
        self.skip_proj = nn.Sequential(
            nn.Conv1d(c1_out, mid_ch, kernel_size=1, bias=False),
            nn.BatchNorm1d(mid_ch),
        )
        self.act2 = nn.ReLU(inplace=True)
        self.drop_conv2 = nn.Dropout(dropout * 0.6)

        self.avg_pool = nn.AvgPool1d(kernel_size=4, stride=4)
        self.max_pool = nn.MaxPool1d(kernel_size=4, stride=4)

        pooled_dim = mid_ch * 4 * 2
        self.head = nn.Sequential(
            nn.Linear(pooled_dim, 80, bias=False),
            nn.BatchNorm1d(80),
            nn.ReLU(inplace=True),
            nn.Dropout(dropout),
            nn.Linear(80, 40, bias=False),
            nn.BatchNorm1d(40),
            nn.ReLU(inplace=True),
            nn.Dropout(dropout * 0.5),
            nn.Linear(40, 1),
        )

    def forward_logits(self, x: torch.Tensor) -> torch.Tensor:
        h = self.in_norm(x.transpose(1, 2))
        h1 = self.drop_conv1(torch.cat([self.conv_k3(h), self.conv_k5(h)], dim=1))
        h2 = torch.cat([self.conv2_d1(h1), self.conv2_d2(h1)], dim=1)
        h2 = self.drop_conv2(self.act2(h2 + self.skip_proj(h1)))
        feat = torch.cat([self.avg_pool(h2), self.max_pool(h2)], dim=1).flatten(1)
        return self.head(feat)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return torch.sigmoid(self.forward_logits(x))


class AttnSEConvNet(nn.Module):
    """Depthwise-separable Conv1D + Squeeze-and-Excitation + 4-query temporal attention pooling."""

    def __init__(self, in_dim: int = 96, hidden_ch: int = 72, n_queries: int = 4, dropout: float = 0.28) -> None:
        super().__init__()
        self.in_norm = nn.BatchNorm1d(in_dim)
        self.stem = nn.Sequential(
            nn.Conv1d(in_dim, hidden_ch, kernel_size=1, bias=False),
            nn.BatchNorm1d(hidden_ch),
            nn.ReLU(inplace=True),
        )
        # Depthwise-separable temporal block 1 (k=3 & k=5)
        self.dw1_k3 = nn.Conv1d(hidden_ch, hidden_ch, kernel_size=3, padding=1, groups=hidden_ch, bias=False)
        self.dw1_k5 = nn.Conv1d(hidden_ch, hidden_ch, kernel_size=5, padding=2, groups=hidden_ch, bias=False)
        self.pw1 = nn.Sequential(
            nn.Conv1d(hidden_ch * 2, hidden_ch, kernel_size=1, bias=False),
            nn.BatchNorm1d(hidden_ch),
            nn.ReLU(inplace=True),
            nn.Dropout(dropout * 0.7),
        )
        # Squeeze-and-Excitation channel gating
        se_ch = max(16, hidden_ch // 4)
        self.se = nn.Sequential(
            nn.Linear(hidden_ch, se_ch),
            nn.ReLU(inplace=True),
            nn.Linear(se_ch, hidden_ch),
            nn.Sigmoid(),
        )
        # Depthwise-separable dilated block 2 (d=2) + residual
        self.dw2 = nn.Conv1d(hidden_ch, hidden_ch, kernel_size=3, padding=2, dilation=2, groups=hidden_ch, bias=False)
        self.pw2 = nn.Sequential(
            nn.Conv1d(hidden_ch, hidden_ch, kernel_size=1, bias=False),
            nn.BatchNorm1d(hidden_ch),
            nn.ReLU(inplace=True),
            nn.Dropout(dropout * 0.6),
        )
        # Position-aware 4-query temporal attention pooling over the 16 frames
        self.pos_emb = nn.Parameter(torch.randn(1, hidden_ch, 16) * 0.02)
        self.attn_proj = nn.Conv1d(hidden_ch, n_queries, kernel_size=1)
        self.max_pool_2 = nn.MaxPool1d(kernel_size=8, stride=8)  # 2 coarse halves (Hey / Treddy)

        feat_dim = hidden_ch * (n_queries + 2)
        self.head = nn.Sequential(
            nn.Linear(feat_dim, 80, bias=False),
            nn.BatchNorm1d(80),
            nn.ReLU(inplace=True),
            nn.Dropout(dropout),
            nn.Linear(80, 40, bias=False),
            nn.BatchNorm1d(40),
            nn.ReLU(inplace=True),
            nn.Dropout(dropout * 0.5),
            nn.Linear(40, 1),
        )

    def forward_logits(self, x: torch.Tensor) -> torch.Tensor:
        h = self.stem(self.in_norm(x.transpose(1, 2)))
        h1 = self.pw1(torch.cat([self.dw1_k3(h), self.dw1_k5(h)], dim=1))
        se_w = self.se(h1.mean(dim=2)).unsqueeze(2)
        h1 = h + h1 * se_w
        h2 = h1 + self.pw2(self.dw2(h1))

        # 4-query temporal attention: [B, Q, 16] x [B, 16, C] -> [B, Q, C]
        h_pos = h2 + self.pos_emb
        attn_w = torch.softmax(self.attn_proj(h_pos), dim=2)
        attn_out = torch.bmm(attn_w, h2.transpose(1, 2)).flatten(1)
        coarse_max = self.max_pool_2(h2).flatten(1)
        return self.head(torch.cat([attn_out, coarse_max], dim=1))

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return torch.sigmoid(self.forward_logits(x))


class GatedResConvNet(nn.Module):
    """WaveNet-style gated residual Conv1D (tanh * sigmoid, d=1/2) + 4-segment pyramid."""

    def __init__(self, in_dim: int = 96, ch: int = 48, dropout: float = 0.28) -> None:
        super().__init__()
        self.in_norm = nn.BatchNorm1d(in_dim)
        self.stem = nn.Sequential(
            nn.Conv1d(in_dim, ch, kernel_size=3, padding=1, bias=False),
            nn.BatchNorm1d(ch),
            nn.ReLU(inplace=True),
        )
        # Gated residual block 1 (d=1, k=3)
        self.g1_filter = nn.Conv1d(ch, ch, kernel_size=3, padding=1, bias=False)
        self.g1_gate = nn.Conv1d(ch, ch, kernel_size=3, padding=1, bias=False)
        self.g1_bn = nn.BatchNorm1d(ch)
        self.drop1 = nn.Dropout(dropout * 0.7)

        # Gated residual block 2 (d=2, k=3)
        self.g2_filter = nn.Conv1d(ch, ch, kernel_size=3, padding=2, dilation=2, bias=False)
        self.g2_gate = nn.Conv1d(ch, ch, kernel_size=3, padding=2, dilation=2, bias=False)
        self.g2_bn = nn.BatchNorm1d(ch)
        self.drop2 = nn.Dropout(dropout * 0.6)

        self.avg_pool = nn.AvgPool1d(kernel_size=4, stride=4)
        self.max_pool = nn.MaxPool1d(kernel_size=4, stride=4)

        pooled_dim = ch * 4 * 2
        self.head = nn.Sequential(
            nn.Linear(pooled_dim, 80, bias=False),
            nn.BatchNorm1d(80),
            nn.ReLU(inplace=True),
            nn.Dropout(dropout),
            nn.Linear(80, 40, bias=False),
            nn.BatchNorm1d(40),
            nn.ReLU(inplace=True),
            nn.Dropout(dropout * 0.5),
            nn.Linear(40, 1),
        )

    def forward_logits(self, x: torch.Tensor) -> torch.Tensor:
        h = self.stem(self.in_norm(x.transpose(1, 2)))
        z1 = torch.tanh(self.g1_filter(h)) * torch.sigmoid(self.g1_gate(h))
        h = h + self.drop1(self.g1_bn(z1))
        z2 = torch.tanh(self.g2_filter(h)) * torch.sigmoid(self.g2_gate(h))
        h = h + self.drop2(self.g2_bn(z2))
        feat = torch.cat([self.avg_pool(h), self.max_pool(h)], dim=1).flatten(1)
        return self.head(feat)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return torch.sigmoid(self.forward_logits(x))


class HeyTreddyEnsemble(nn.Module):
    """Calibrated logit-averaged ensemble of diverse compact wake-word networks."""

    def __init__(self, members: Sequence[nn.Module], logit_bias: float = 0.0, logit_scale: float = 1.0) -> None:
        super().__init__()
        self.members = nn.ModuleList(members)
        self.register_buffer("logit_bias", torch.tensor(float(logit_bias), dtype=torch.float32))
        self.register_buffer("logit_scale", torch.tensor(float(logit_scale), dtype=torch.float32))

    def forward_logits(self, x: torch.Tensor) -> torch.Tensor:
        logits = [m.forward_logits(x) for m in self.members]
        mean_logit = torch.stack(logits, dim=0).mean(dim=0)
        return mean_logit * self.logit_scale + self.logit_bias

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return torch.sigmoid(self.forward_logits(x))


def export_dropin_onnx(
    model: nn.Module,
    output_path: Path | str,
    opset_version: int = 13,
) -> dict[str, object]:
    """Export wake-word model or ensemble to single-file ONNX matching hey_treddy.onnx contract."""
    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    model_cpu = model.to("cpu").eval()
    dummy = torch.zeros(1, 16, 96, dtype=torch.float32)

    torch.onnx.export(
        model_cpu,
        (dummy,),
        str(out_path),
        input_names=["onnx::Flatten_0"],
        output_names=["prob"],
        opset_version=opset_version,
        do_constant_folding=True,
        dynamo=False,
    )

    onnx_model = onnx.load(str(out_path))
    old_out = onnx_model.graph.output[0].name
    onnx_model.graph.output[0].name = "25"
    for node in onnx_model.graph.node:
        for i, o in enumerate(node.output):
            if o == old_out:
                node.output[i] = "25"
    onnx.checker.check_model(onnx_model)
    onnx.save(onnx_model, str(out_path))

    in_info = onnx_model.graph.input[0]
    out_info = onnx_model.graph.output[0]
    in_dims = [d.dim_value for d in in_info.type.tensor_type.shape.dim]
    out_dims = [d.dim_value for d in out_info.type.tensor_type.shape.dim]
    assert in_info.name == "onnx::Flatten_0", f"Unexpected input name: {in_info.name}"
    assert out_info.name == "25", f"Unexpected output name: {out_info.name}"
    assert in_dims == [1, 16, 96], f"Unexpected input shape: {in_dims}"
    assert out_dims == [1, 1], f"Unexpected output shape: {out_dims}"
    assert in_info.type.tensor_type.elem_type == 1, "Input dtype must be float32"
    assert out_info.type.tensor_type.elem_type == 1, "Output dtype must be float32"
    size_bytes = out_path.stat().st_size
    assert size_bytes < 1_048_576, f"ONNX model exceeds 1 MB cap: {size_bytes} bytes"

    sess = ort.InferenceSession(str(out_path), providers=["CPUExecutionProvider"])
    rng = np.random.default_rng(123)
    max_diff = 0.0
    for _ in range(16):
        sample = rng.normal(0.0, 8.0, size=(1, 16, 96)).astype(np.float32)
        with torch.no_grad():
            pt_val = float(model_cpu(torch.from_numpy(sample))[0, 0])
        ort_val = float(sess.run(["25"], {"onnx::Flatten_0": sample})[0][0, 0])
        assert np.isfinite(pt_val) and np.isfinite(ort_val), f"Non-finite output: pt={pt_val}, ort={ort_val}"
        assert 0.0 <= ort_val <= 1.0, f"Probability out of [0, 1]: {ort_val}"
        max_diff = max(max_diff, abs(pt_val - ort_val))
    assert np.isfinite(max_diff) and max_diff < 1e-5, f"ONNX vs PyTorch parity error: {max_diff}"

    return {
        "path": str(out_path),
        "bytes": size_bytes,
        "params": sum(p.numel() for p in model_cpu.parameters()),
        "input": {"name": in_info.name, "shape": in_dims, "dtype": "float32"},
        "output": {"name": out_info.name, "shape": out_dims, "dtype": "float32"},
        "opset": [o.version for o in onnx_model.opset_import],
        "max_pt_ort_diff": max_diff,
    }


if __name__ == "__main__":
    ens = HeyTreddyEnsemble([HeyTreddyNet(), AttnSEConvNet(), GatedResConvNet()])
    for m in ens.members:
        print(f"  {m.__class__.__name__:16s}: {sum(p.numel() for p in m.parameters()):,} params")
    info = export_dropin_onnx(ens, "/tmp/hey-treddy-train/models/_smoke_export_ens_v3.onnx")
    print("Smoke export ensemble v3 OK:", info)
