"""Compact 9-class direct audio quick-controls classifier consuming [1, 16, 96] embeddings.

ONNX Contract (single-file opset 13, compatible with onnxruntime-android:1.18.0):
  - Input:  "embeddings"  float32 [1, 16, 96]  (exact WakeWordFeaturePipeline output)
  - Output: "logits"      float32 [1, 9]       (raw unnormalized logits over QUICK_CONTROL_LABELS)
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import onnx
import onnxruntime as ort
import torch
import torch.nn as nn

QUICK_CONTROL_LABELS: list[str] = [
    "NONE",
    "STOP",
    "PAUSE",
    "RESUME",
    "SPEED_UP",
    "SPEED_DOWN",
    "INCLINE_UP",
    "INCLINE_DOWN",
    "SKIP_INTERVAL",
]

QUICK_CONTROL_LABEL_TO_ID: dict[str, int] = {lbl: i for i, lbl in enumerate(QUICK_CONTROL_LABELS)}


class QuickControlsNet(nn.Module):
    """Multi-scale dilated 1D ConvPyramid + 4-segment Avg/Max pyramid pooling for 9-class audio spotting."""

    def __init__(
        self,
        in_dim: int = 96,
        branch_ch: int = 48,
        mid_ch: int = 64,
        num_classes: int = len(QUICK_CONTROL_LABELS),
        dropout: float = 0.22,
    ) -> None:
        super().__init__()
        self.in_dim = int(in_dim)
        self.branch_ch = int(branch_ch)
        self.mid_ch = int(mid_ch)
        self.num_classes = int(num_classes)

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
            nn.Linear(40, num_classes),
        )

    def forward_logits(self, x: torch.Tensor) -> torch.Tensor:
        h = self.in_norm(x.transpose(1, 2))
        h1 = self.drop_conv1(torch.cat([self.conv_k3(h), self.conv_k5(h)], dim=1))
        h2 = torch.cat([self.conv2_d1(h1), self.conv2_d2(h1)], dim=1)
        h2 = self.drop_conv2(self.act2(h2 + self.skip_proj(h1)))
        feat = torch.cat([self.avg_pool(h2), self.max_pool(h2)], dim=1).flatten(1)
        return self.head(feat)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.forward_logits(x)


def export_quick_controls_onnx(
    model: nn.Module,
    output_path: Path | str,
    opset_version: int = 13,
) -> dict[str, Any]:
    """Export QuickControlsNet to single-file opset-13 ONNX and verify PyTorch-vs-ORT parity."""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    model_cpu = model.to("cpu").eval()

    dummy = torch.zeros(1, 16, 96, dtype=torch.float32)
    export_kwargs: dict[str, Any] = {
        "input_names": ["embeddings"],
        "output_names": ["logits"],
        "opset_version": opset_version,
        "do_constant_folding": True,
        "dynamic_axes": {"embeddings": {0: "batch"}, "logits": {0: "batch"}},
    }
    try:
        torch.onnx.export(model_cpu, (dummy,), str(out), dynamo=False, **export_kwargs)
    except TypeError:
        torch.onnx.export(model_cpu, (dummy,), str(out), **export_kwargs)

    proto = onnx.load(str(out))
    onnx.checker.check_model(proto)
    assert not out.with_suffix(out.suffix + ".data").exists(), "External .data file must not be generated"

    sess = ort.InferenceSession(str(out), providers=["CPUExecutionProvider"])
    rng = np.random.default_rng(2026)
    test_x = rng.standard_normal((8, 16, 96)).astype(np.float32)
    with torch.no_grad():
        pt_out = model_cpu(torch.from_numpy(test_x)).numpy()
    ort_out = sess.run(["logits"], {"embeddings": test_x})[0]
    max_diff = float(np.max(np.abs(pt_out - ort_out)))
    assert max_diff < 1e-4, f"QuickControls ONNX parity drift: {max_diff}"

    return {
        "path": str(out),
        "size_bytes": int(out.stat().st_size),
        "opset": int(opset_version),
        "params": int(sum(p.numel() for p in model_cpu.parameters())),
        "max_parity_diff": max_diff,
    }
