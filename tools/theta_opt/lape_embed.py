"""Precompute official Qwen3-Embedding-8B LAPE and task description vectors for Treddy models.

Runs once on CPU in bfloat16 (0 GPU VRAM, ~16 GB RAM), saves `/tmp/theta-3b-work/lape_cache.pt`,
and can optionally purge the Qwen HF cache directory afterward to keep disk usage modest.

Usage:
    HF_HUB_DISABLE_IMPLICIT_TOKEN=1 PYTHONPATH=. \
    /tmp/hey-treddy-venv/bin/python -m tools.theta_opt.lape_embed --cleanup-qwen-cache
"""

from __future__ import annotations

import argparse
import gc
import os
import shutil
import time
from pathlib import Path
from typing import Mapping

import torch
import torch.nn as nn
import torch.nn.functional as F
from theta.lape import LAYER_PROMPT, layer_string

from tools.system1.model import System1RouterNet
from tools.theta_opt.eot_model import System1EotNet
from tools.theta_opt.quick_controls_model import QuickControlsNet
from tools.wake_word.model import GatedResConvNet, HeyTreddyNet

DEFAULT_WORK_DIR = Path("/tmp/theta-3b-work")
DEFAULT_LAPE_CACHE = DEFAULT_WORK_DIR / "lape_cache.pt"
QWEN_EMBED_MODEL = "Qwen/Qwen3-Embedding-8B"

MODEL_DESCRIPTIONS: dict[str, str] = {
    "system1_router": (
        "A compact 1D convolutional neural network with multi-scale n-gram convolutions, "
        "masked attention pooling, and context-conditioned FiLM modulation for 15-class "
        "treadmill voice command intent classification and chatter rejection."
    ),
    "system1_router_trunk": (
        "The multi-scale 1D convolutional neural trunk with masked attention pooling and "
        "context-conditioned FiLM MLP for 15-class treadmill voice command intent classification."
    ),
    "hey_treddy_conv_pyramid": (
        "A multi-scale dilated 1D convolutional neural network with residual skip projection "
        "and 4-segment average/max pyramid pooling for binary wake-word detection on 16x96 "
        "openWakeWord audio embeddings."
    ),
    "hey_treddy_gated_res": (
        "A WaveNet-style gated residual 1D convolutional neural network with dilated tanh-sigmoid "
        "blocks and 4-segment average/max pyramid pooling for binary wake-word detection on 16x96 "
        "openWakeWord audio embeddings."
    ),
    "quick_controls_net": (
        "A multi-scale dilated 1D convolutional neural network with residual skip projection "
        "and 4-segment average/max pyramid pooling for 9-class direct audio treadmill quick-control "
        "spotting (stop, pause, resume, faster, slower, steeper, flatter, skip, none) on 16x96 "
        "openWakeWord audio embeddings."
    ),
    "system1_eot_trunk": (
        "The multi-scale 1D convolutional neural trunk with masked attention pooling and "
        "context-conditioned FiLM MLP for binary command-completeness and end-of-turn detection "
        "on streaming treadmill voice command partials."
    ),
}


def learnable_param_shapes(
    model: nn.Module,
    exclude_keys: set[str] | None = None,
) -> dict[str, tuple[int, ...]]:
    """Return exact (key -> shape) for all non-empty floating-point learnable parameters."""
    excluded = exclude_keys or set()
    return {
        name: tuple(param.shape)
        for name, param in model.named_parameters()
        if name not in excluded and param.is_floating_point() and param.numel() > 0
    }


def collect_all_target_layer_strings(vocab_size: int = 4096) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
    """Collect layer_string(key, shape) maps for all Treddy target models."""
    sys1 = System1RouterNet(vocab_size=vocab_size)
    conv_pyr = HeyTreddyNet(in_dim=96, branch_ch=48, mid_ch=64, dropout=0.22)
    gated_res = GatedResConvNet(in_dim=96, ch=56, dropout=0.22)
    quick_ctrl = QuickControlsNet(in_dim=96, branch_ch=48, mid_ch=64, dropout=0.22)
    sys1_eot = System1EotNet(vocab_size=vocab_size)

    specs = {
        "system1_router": learnable_param_shapes(sys1),
        "system1_router_trunk": learnable_param_shapes(sys1, exclude_keys={"embedding.weight"}),
        "hey_treddy_conv_pyramid": learnable_param_shapes(conv_pyr),
        "hey_treddy_gated_res": learnable_param_shapes(gated_res),
        "quick_controls_net": learnable_param_shapes(quick_ctrl),
        "system1_eot_trunk": learnable_param_shapes(sys1_eot, exclude_keys={"embedding.weight"}),
    }
    model_layer_strings: dict[str, dict[str, str]] = {}
    unique_strings: dict[str, str] = {}
    for model_key, shapes in specs.items():
        mapping: dict[str, str] = {}
        for param_name, shape in shapes.items():
            lstr = layer_string(param_name, shape)
            mapping[param_name] = lstr
            unique_strings[lstr] = LAYER_PROMPT + lstr
        model_layer_strings[model_key] = mapping
    return model_layer_strings, unique_strings


def last_token_pool(last_hidden_states: torch.Tensor, attention_mask: torch.Tensor) -> torch.Tensor:
    left_padding = bool(attention_mask[:, -1].sum().item() == attention_mask.shape[0])
    if left_padding:
        return last_hidden_states[:, -1]
    sequence_lengths = attention_mask.sum(dim=1) - 1
    batch_size = last_hidden_states.shape[0]
    return last_hidden_states[torch.arange(batch_size, device=last_hidden_states.device), sequence_lengths]


def compute_and_save_lape_cache(
    cache_path: Path = DEFAULT_LAPE_CACHE,
    vocab_size: int = 4096,
    batch_size: int = 16,
    cleanup_qwen_cache: bool = False,
    force_recompute: bool = False,
) -> dict[str, object]:
    """Compute official Qwen3-Embedding-8B LAPE and description vectors on CPU and cache to disk.

    When `cache_path` already exists and `force_recompute=False`, reuses cached vectors and only
    loads Qwen3-Embedding-8B to embed any missing layer strings or model descriptions.
    """
    os.environ["HF_HUB_DISABLE_IMPLICIT_TOKEN"] = "1"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    model_layer_strings, unique_layer_prompts = collect_all_target_layer_strings(vocab_size=vocab_size)

    layer_vecs: dict[str, torch.Tensor] = {}
    desc_vecs: dict[str, torch.Tensor] = {}
    if not force_recompute and cache_path.is_file():
        existing = torch.load(cache_path, map_location="cpu", weights_only=True)
        layer_vecs = dict(existing.get("layer_strings_to_vec", {}))
        desc_vecs = dict(existing.get("descriptions", {}))

    missing_layer_keys = sorted(k for k in unique_layer_prompts if k not in layer_vecs)
    missing_desc_keys = sorted(k for k in MODEL_DESCRIPTIONS if k not in desc_vecs)

    if missing_layer_keys or missing_desc_keys:
        from transformers import AutoModel, AutoTokenizer

        all_texts = [unique_layer_prompts[k] for k in missing_layer_keys] + [
            MODEL_DESCRIPTIONS[k] for k in missing_desc_keys
        ]
        print(
            f"Loading {QWEN_EMBED_MODEL} on CPU (bfloat16) to embed {len(missing_layer_keys)} layer strings "
            f"+ {len(missing_desc_keys)} model descriptions...",
            flush=True,
        )
        t0 = time.time()
        tokenizer = AutoTokenizer.from_pretrained(QWEN_EMBED_MODEL, padding_side="left", token=False)
        model = AutoModel.from_pretrained(QWEN_EMBED_MODEL, dtype=torch.bfloat16, token=False)
        model.eval()
        print(f"Loaded {QWEN_EMBED_MODEL} in {time.time() - t0:.1f}s", flush=True)

        t1 = time.time()
        all_vecs: list[torch.Tensor] = []
        with torch.inference_mode():
            for start in range(0, len(all_texts), batch_size):
                batch_texts = all_texts[start : start + batch_size]
                batch = tokenizer(
                    batch_texts,
                    padding=True,
                    truncation=True,
                    max_length=512,
                    return_tensors="pt",
                )
                outputs = model(**batch)
                pooled = last_token_pool(outputs.last_hidden_state, batch["attention_mask"]).float()
                # Keep raw 4096-dim finite vectors (Theta's prepare_lape/prepare_description normalizes first 512)
                assert torch.isfinite(pooled).all(), "Non-finite embedding produced by Qwen3-Embedding-8B"
                all_vecs.append(pooled.cpu())
                print(f"  Embedded {min(start + batch_size, len(all_texts))}/{len(all_texts)}", flush=True)

        embeddings = torch.cat(all_vecs, dim=0)
        for i, k in enumerate(missing_layer_keys):
            layer_vecs[k] = embeddings[i]
        for i, k in enumerate(missing_desc_keys):
            desc_vecs[k] = embeddings[len(missing_layer_keys) + i]
        print(f"Embedded {len(all_texts)} vectors (dim={embeddings.shape[1]}) in {time.time() - t1:.1f}s", flush=True)

        del model, tokenizer
        gc.collect()

        if cleanup_qwen_cache:
            qwen_cache_dir = Path.home() / ".cache" / "huggingface" / "hub" / "models--Qwen--Qwen3-Embedding-8B"
            if qwen_cache_dir.exists():
                shutil.rmtree(qwen_cache_dir, ignore_errors=True)
                print(f"Cleaned up Qwen HF cache directory: {qwen_cache_dir}", flush=True)
    else:
        print(f"LAPE cache already up to date ({len(layer_vecs)} layers, {len(desc_vecs)} descriptions): {cache_path}", flush=True)

    per_model_lape: dict[str, dict[str, torch.Tensor]] = {}
    for model_key, mapping in model_layer_strings.items():
        per_model_lape[model_key] = {param_name: layer_vecs[lstr] for param_name, lstr in mapping.items()}

    payload = {
        "producer": QWEN_EMBED_MODEL,
        "vocab_size": vocab_size,
        "layer_strings_to_vec": layer_vecs,
        "per_model_lape": per_model_lape,
        "descriptions": desc_vecs,
        "description_texts": dict(MODEL_DESCRIPTIONS),
    }
    torch.save(payload, cache_path)
    print(f"Saved LAPE cache ({cache_path.stat().st_size / 1024:.1f} KB) -> {cache_path}", flush=True)
    return payload


def load_lape_cache(cache_path: Path = DEFAULT_LAPE_CACHE) -> dict[str, object]:
    if not cache_path.is_file():
        raise FileNotFoundError(f"LAPE cache not found at {cache_path}. Run `python -m tools.theta_opt.lape_embed` first.")
    return torch.load(cache_path, map_location="cpu", weights_only=True)


def get_model_conditioning(
    model_key: str,
    cache_path: Path = DEFAULT_LAPE_CACHE,
) -> tuple[dict[str, torch.Tensor], torch.Tensor]:
    """Return (lape_dict, description_vector) for a named Treddy target model."""
    cache = load_lape_cache(cache_path)
    per_model_lape: Mapping[str, dict[str, torch.Tensor]] = cache["per_model_lape"]  # type: ignore[assignment]
    descriptions: Mapping[str, torch.Tensor] = cache["descriptions"]  # type: ignore[assignment]
    return dict(per_model_lape[model_key]), descriptions[model_key]


def main() -> None:
    parser = argparse.ArgumentParser(description="Precompute Qwen3-Embedding-8B LAPE and description vectors.")
    parser.add_argument("--cache-path", type=Path, default=DEFAULT_LAPE_CACHE)
    parser.add_argument("--vocab-size", type=int, default=4096)
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument("--cleanup-qwen-cache", action="store_true")
    parser.add_argument("--force", action="store_true", help="Recompute all vectors even if cached.")
    args = parser.parse_args()
    compute_and_save_lape_cache(
        cache_path=args.cache_path,
        vocab_size=args.vocab_size,
        batch_size=args.batch_size,
        cleanup_qwen_cache=args.cleanup_qwen_cache,
        force_recompute=args.force,
    )


if __name__ == "__main__":
    main()
