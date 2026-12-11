"""Compact binary command-completeness / End-of-Turn (EOT) classifier for System 1 post-wake speech.

ONNX Contract (single-file opset 13, compatible with onnxruntime-android:1.18.0):
  - Input "token_ids": int64   [1, 32]  (exact System1Tokenizer encoding using system1_vocab.json)
  - Input "context":   float32 [1, 4]   ([is_workout_active, is_paused, post_wake_word, had_recent_treddy_turn])
  - Output "logits":   float32 [1, 2]   ([logit_incomplete_or_open, logit_complete_atomic])
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tools.system1.model import System1RouterNet, export_onnx

EOT_LABELS: list[str] = ["INCOMPLETE_OR_OPEN", "COMPLETE_ATOMIC"]


class System1EotNet(System1RouterNet):
    """Binary command-completeness classifier sharing System1RouterNet's opset-13 architecture."""

    def __init__(
        self,
        vocab_size: int,
        embed_dim: int = 56,
        hidden_dim: int = 128,
        dropout: float = 0.22,
    ) -> None:
        super().__init__(
            vocab_size=vocab_size,
            num_classes=len(EOT_LABELS),
            embed_dim=embed_dim,
            hidden_dim=hidden_dim,
            dropout=dropout,
        )


def export_eot_onnx(
    model: System1EotNet,
    output_path: Path | str,
    opset_version: int = 13,
) -> dict[str, Any]:
    """Export System1EotNet to single-file opset-13 ONNX and verify PyTorch-vs-ORT parity."""
    return export_onnx(model, Path(output_path), opset_version=opset_version)
