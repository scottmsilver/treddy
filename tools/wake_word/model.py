"""Compact temporal Conv1D + pyramid-pooling wake-word classifier for openWakeWord embeddings.

Drop-in replacement for hey_treddy.onnx:
  - Input:  "onnx::Flatten_0"  float32 [1, 16, 96]
  - Output: "25"               float32 [1, 1]  (probability in [0, 1])
  - Size:   ~360 KB single-file ONNX (opset 13, standard Conv/BN/ReLU/Pool/Gemm/Sigmoid ops)
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import onnx
import onnxruntime as ort
import torch
import torch.nn as nn


class HeyTreddyNet(nn.Module):
    """Multi-scale temporal Conv1D + order-preserving pyramid pooling + residual MLP."""

    def __init__(self, in_dim: int = 96, branch_ch: int = 48, mid_ch: int = 64, dropout: float = 0.22) -> None:
        super().__init__()
        self.in_norm = nn.BatchNorm1d(in_dim)

        # Multi-scale temporal feature extractors over 16 x 80 ms frames (1.28 s)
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
        self.drop_conv = nn.Dropout(dropout * 0.75)

        self.conv2 = nn.Sequential(
            nn.Conv1d(branch_ch * 2, mid_ch, kernel_size=3, padding=1, bias=False),
            nn.BatchNorm1d(mid_ch),
            nn.ReLU(inplace=True),
        )

        # Order-preserving 4-segment temporal pyramid (4 frames = 320 ms per segment):
        # preserves "Hey" -> "Treddy" order while remaining shift-tolerant across 2-4 frames.
        self.avg_pool = nn.AvgPool1d(kernel_size=4, stride=4)
        self.max_pool = nn.MaxPool1d(kernel_size=4, stride=4)

        pooled_dim = mid_ch * 4 * 2  # 512
        self.head = nn.Sequential(
            nn.Linear(pooled_dim, 64, bias=False),
            nn.BatchNorm1d(64),
            nn.ReLU(inplace=True),
            nn.Dropout(dropout),
            nn.Linear(64, 32, bias=False),
            nn.BatchNorm1d(32),
            nn.ReLU(inplace=True),
            nn.Dropout(dropout * 0.5),
            nn.Linear(32, 1),
        )

    def forward_logits(self, x: torch.Tensor) -> torch.Tensor:
        # x: [B, 16, 96]
        h = x.transpose(1, 2)  # [B, 96, 16]
        h = self.in_norm(h)
        h = torch.cat([self.conv_k3(h), self.conv_k5(h)], dim=1)  # [B, 96, 16]
        h = self.drop_conv(h)
        h = self.conv2(h)  # [B, 64, 16]
        p_avg = self.avg_pool(h)  # [B, 64, 4]
        p_max = self.max_pool(h)  # [B, 64, 4]
        feat = torch.cat([p_avg, p_max], dim=1).flatten(1)  # [B, 512]
        return self.head(feat)  # [B, 1]

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return torch.sigmoid(self.forward_logits(x))


def export_dropin_onnx(
    model: HeyTreddyNet,
    output_path: Path | str,
    opset_version: int = 13,
) -> dict[str, object]:
    """Export HeyTreddyNet to single-file ONNX matching v1 hey_treddy.onnx contract."""
    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    model_cpu = model.to("cpu").eval()
    dummy = torch.zeros(1, 16, 96, dtype=torch.float32)

    # Export with dynamo=False for clean, compact, single-file static ONNX opset 13.
    # TorchScript rejects purely numeric debug names ("25"), so export as "prob" then
    # rename the final graph output to "25" in the ONNX protobuf for exact v1 compatibility.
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

    # Numerical parity check against PyTorch on random inputs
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
        "bytes": out_path.stat().st_size,
        "params": sum(p.numel() for p in model_cpu.parameters()),
        "input": {"name": in_info.name, "shape": in_dims, "dtype": "float32"},
        "output": {"name": out_info.name, "shape": out_dims, "dtype": "float32"},
        "opset": [o.version for o in onnx_model.opset_import],
        "max_pt_ort_diff": max_diff,
    }


if __name__ == "__main__":
    net = HeyTreddyNet()
    info = export_dropin_onnx(net, "/tmp/hey-treddy-train/models/_smoke_export.onnx")
    print("Smoke export OK:", info)
