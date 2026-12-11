"""Pure-GPU differentiable Theta-3B weight-space encoder/decoder & latent optimizer.

Key engineering features for 12 GB GPUs (e.g. RTX 3080 Ti with ~9 GB free):
1. Tower split in bfloat16: moves ONLY `encoder` to CUDA during one-shot `z0` encoding,
   then offloads `encoder` to CPU and keeps ONLY frozen `decoder` (~3.3 GB BF16) on CUDA.
2. Exact pure-GPU `GpuDetokenizer`: precomputes the exact flat index map from Theta's
   stitched `[TotalValidTokens, 256]` token buffer to every target `nn.Parameter` shape
   and asserts 0.0 max-abs-diff against `theta.windowing.to_state_dict` at startup.
   Eliminates per-step CPU<->GPU syncs while preserving 100% differentiability.
3. Multi-window support + optional per-window gradient checkpointing for >1 window models.
4. Supports both:
   - From-scratch latent optimization (`w0 + decode(shell(z)) - decode(shell(z0))`)
   - Exact bit-for-bit checkpoint warm-start (`w_trained + scale * (decode(z) - decode(z_init))`)
"""

from __future__ import annotations

import gc
import os
from dataclasses import dataclass
from typing import Any, Callable, Mapping

import torch
import torch.nn as nn
import torch.nn.functional as F
from torch.func import functional_call
from torch.utils.checkpoint import checkpoint as grad_checkpoint
from theta import WeightSpacePipeline
from theta.tokenizer import ThetaTokenizer
from theta.windowing import Window, to_state_dict


def _trim_window(window: Window) -> Window:
    """Trim trailing padded all-False token rows from a Theta Window."""
    valid_rows = window.mask.any(dim=-1)
    n_valid = int(valid_rows.sum().item())
    if n_valid <= 0:
        raise ValueError("Window contains zero valid tokens")
    if n_valid == window.tokens.shape[0]:
        return window
    return Window(
        tokens=window.tokens[:n_valid],
        mask=window.mask[:n_valid],
        pos=window.pos[:n_valid],
        signals={k: v[:n_valid] for k, v in window.signals.items()},
    )


class GpuDetokenizer:
    """Exact pure-GPU gather detokenizer matching `theta.windowing.to_state_dict` bit-for-bit."""

    def __init__(
        self,
        trimmed_windows: list[Window],
        reference_state_dict: Mapping[str, torch.Tensor],
        tokenizer: ThetaTokenizer,
        device: torch.device,
    ) -> None:
        self.device = device
        self.param_names: list[str] = []
        self.param_shapes: dict[str, tuple[int, ...]] = {}
        self.param_dtypes: dict[str, torch.dtype] = {}
        self.param_indices: dict[str, torch.Tensor] = {}

        # Build float64 exact integer index probe across all trimmed windows
        total_tokens = sum(w.tokens.shape[0] for w in trimmed_windows)
        token_width = trimmed_windows[0].tokens.shape[1]
        total_elems = total_tokens * token_width
        assert total_elems < (1 << 50), "Index probe exceeds exact float64 integer precision"

        probe_flat = torch.arange(total_elems, dtype=torch.float64).view(total_tokens, token_width)
        probe_windows: list[Window] = []
        offset = 0
        for w in trimmed_windows:
            n = w.tokens.shape[0]
            probe_windows.append(Window(tokens=probe_flat[offset : offset + n], mask=w.mask, pos=w.pos))
            offset += n

        ref_float64 = {
            k: v.detach().cpu().to(torch.float64)
            for k, v in reference_state_dict.items()
            if torch.is_tensor(v) and v.is_floating_point() and v.numel() > 0
        }
        # Temporarily run detokenize in float64 to recover exact 1-to-1 flat gather indices
        rebuilt = to_state_dict(probe_windows, ref_float64, tokenizer)
        for name, ref_tensor in reference_state_dict.items():
            if not (torch.is_tensor(ref_tensor) and ref_tensor.is_floating_point() and ref_tensor.numel() > 0):
                continue
            idx_tensor = rebuilt[name].to(torch.long).reshape(-1)
            self.param_names.append(name)
            self.param_shapes[name] = tuple(ref_tensor.shape)
            self.param_dtypes[name] = ref_tensor.dtype
            self.param_indices[name] = idx_tensor.to(device=device)

        # Mandatory startup parity assertion against official `to_state_dict`
        self._verify_parity(trimmed_windows, reference_state_dict, tokenizer)

    def _verify_parity(
        self,
        trimmed_windows: list[Window],
        reference_state_dict: Mapping[str, torch.Tensor],
        tokenizer: ThetaTokenizer,
    ) -> None:
        gen = torch.Generator().manual_seed(12345)
        rand_windows: list[Window] = []
        gpu_tokens: list[torch.Tensor] = []
        for w in trimmed_windows:
            t = torch.randn(w.tokens.shape, generator=gen, dtype=torch.float32)
            rand_windows.append(Window(tokens=t, mask=w.mask, pos=w.pos))
            gpu_tokens.append(t.to(self.device))

        ref_cpu = {k: v.detach().cpu().float() for k, v in reference_state_dict.items()}
        expected = to_state_dict(rand_windows, ref_cpu, tokenizer)
        actual = self.detokenize(gpu_tokens)
        max_diff = 0.0
        for name in self.param_names:
            diff = float((actual[name].detach().cpu().float() - expected[name].float()).abs().max().item())
            if diff > max_diff:
                max_diff = diff
        if max_diff != 0.0:
            raise RuntimeError(f"GpuDetokenizer parity check failed: max_abs_diff={max_diff} != 0.0")

    def detokenize(self, decoded_windows: list[torch.Tensor]) -> dict[str, torch.Tensor]:
        """Reconstruct `{param_name: tensor}` on GPU with full autograd support."""
        stitched = torch.cat(decoded_windows, dim=0).reshape(-1)
        out: dict[str, torch.Tensor] = {}
        for name in self.param_names:
            out[name] = stitched.index_select(0, self.param_indices[name]).view(self.param_shapes[name])
        return out


@dataclass
class PreparedThetaTarget:
    """Prepared multi-window metadata, initial latents z0, and pure-GPU detokenizer for a target model."""

    param_names: list[str]
    trimmed_windows: list[Window]
    z0_list: list[torch.Tensor]
    pos_gpu: list[torch.Tensor]
    dec_signals_gpu: list[dict[str, torch.Tensor]]
    detokenizer: GpuDetokenizer
    total_tokens: int
    total_params: int


class ThetaBackboneManager:
    """Loads Theta-3B once and manages tower-split BF16 CUDA placement to fit <5 GB VRAM."""

    def __init__(
        self,
        model_id: str = "weightspacelabs/theta-3B",
        device: str = "cuda",
        dtype: torch.dtype = torch.bfloat16,
    ) -> None:
        os.environ["HF_HUB_DISABLE_IMPLICIT_TOKEN"] = "1"
        self.model_id = model_id
        self.device = torch.device(device)
        self.dtype = dtype
        self._active_tower: str = "cpu"

        print(f"Loading {model_id} onto CPU (will cast to {dtype}, tower-split on {device})...", flush=True)
        self.pipeline = WeightSpacePipeline.from_pretrained(model_id, token=False)
        self.pipeline.model.to(dtype=dtype)
        self.pipeline.model.eval()
        self.pipeline.model.requires_grad_(False)
        self.ae = self.pipeline.model.autoencoder

    def _activate_encoder(self) -> None:
        if self._active_tower == "encoder":
            return
        self.ae.decoder.to("cpu")
        if "decoder" in self.ae.signal_modules:
            self.ae.signal_modules["decoder"].to("cpu")
        if self.device.type == "cuda":
            torch.cuda.empty_cache()
        self.ae.encoder.to(self.device)
        if self.ae.sampler is not None:
            self.ae.sampler.to(self.device)
        self.ae.conditioning_dropout.to(self.device)
        if "encoder" in self.ae.signal_modules:
            self.ae.signal_modules["encoder"].to(self.device)
        self._active_tower = "encoder"

    def _activate_decoder(self) -> None:
        if self._active_tower == "decoder":
            return
        self.ae.encoder.to("cpu")
        if self.ae.sampler is not None:
            self.ae.sampler.to("cpu")
        if "encoder" in self.ae.signal_modules:
            self.ae.signal_modules["encoder"].to("cpu")
        if self.device.type == "cuda":
            torch.cuda.empty_cache()
        self.ae.decoder.to(self.device)
        self.ae.conditioning_dropout.to(self.device)
        if "decoder" in self.ae.signal_modules:
            self.ae.signal_modules["decoder"].to(self.device)
        self._active_tower = "decoder"

    def prepare_target(
        self,
        param_state_dict: Mapping[str, torch.Tensor],
        lape: dict[str, torch.Tensor],
        description: torch.Tensor | None = None,
    ) -> PreparedThetaTarget:
        """Tokenize `param_state_dict`, encode `z0` using encoder tower, and prepare GPU decoder state."""
        cpu_params = {
            k: v.detach().cpu().float()
            for k, v in param_state_dict.items()
            if torch.is_tensor(v) and v.is_floating_point() and v.numel() > 0
        }
        raw_windows = self.pipeline.prepare_state(cpu_params, lape=lape, description=description)
        trimmed = [_trim_window(w) for w in raw_windows]
        total_tokens = sum(w.tokens.shape[0] for w in trimmed)
        total_params = sum(v.numel() for v in cpu_params.values())

        # Encode z0 with ONLY encoder tower on GPU
        self._activate_encoder()
        enc_names = self.ae._signal_names("encoder")
        z0_list: list[torch.Tensor] = []
        with torch.no_grad():
            for w in trimmed:
                tok = w.tokens.unsqueeze(0).to(device=self.device, dtype=self.dtype)
                pos = w.pos.unsqueeze(0).to(device=self.device)
                sigs = {
                    name: w.signals[name].unsqueeze(0).to(device=self.device, dtype=self.dtype)
                    for name in enc_names
                }
                prepared = self.ae._prepare_signals(sigs, "encoder", batch_size=1)
                conds = self.ae._conditions("encoder", prepared)
                z = self.ae.encoder(tok, pos, conds)
                if self.ae.sampler is not None:
                    z = self.ae.sampler(z)
                z0_list.append(z[0].detach().float())

        # Offload encoder and activate decoder tower on GPU
        self._activate_decoder()
        dec_names = self.ae._signal_names("decoder")
        pos_gpu = [w.pos.unsqueeze(0).to(device=self.device) for w in trimmed]
        dec_signals_gpu = [
            {
                name: w.signals[name].unsqueeze(0).to(device=self.device, dtype=self.dtype)
                for name in dec_names
            }
            for w in trimmed
        ]
        detokenizer = GpuDetokenizer(trimmed, cpu_params, self.pipeline.tokenizer, device=self.device)
        return PreparedThetaTarget(
            param_names=list(detokenizer.param_names),
            trimmed_windows=trimmed,
            z0_list=z0_list,
            pos_gpu=pos_gpu,
            dec_signals_gpu=dec_signals_gpu,
            detokenizer=detokenizer,
            total_tokens=total_tokens,
            total_params=total_params,
        )

    def decode_window_gpu(
        self,
        z_win: torch.Tensor,
        pos: torch.Tensor,
        dec_signals: dict[str, torch.Tensor],
        use_checkpoint: bool = False,
    ) -> torch.Tensor:
        """Differentiable decode of a single `[N_tokens, D_latent]` window on GPU -> `[N_tokens, 256]` float32."""
        self._activate_decoder()

        def _run_decoder(z_in: torch.Tensor) -> torch.Tensor:
            prepared = self.ae._prepare_signals(dec_signals, "decoder", batch_size=1)
            conds = self.ae._conditions("decoder", prepared)
            out = self.ae.decoder(z_in.unsqueeze(0).to(dtype=self.dtype), pos, conds)
            return out[0].float()

        if use_checkpoint and z_win.requires_grad:
            return grad_checkpoint(_run_decoder, z_win, use_reentrant=False)
        return _run_decoder(z_win)

    def decode_target_gpu(
        self,
        prepared: PreparedThetaTarget,
        z_list: list[torch.Tensor],
        use_checkpoint: bool | None = None,
    ) -> dict[str, torch.Tensor]:
        """Differentiable multi-window decode -> `{param_name: tensor}` strictly on GPU."""
        ckpt = (prepared.total_tokens > 1600 or len(z_list) > 1) if use_checkpoint is None else use_checkpoint
        decoded_windows = [
            self.decode_window_gpu(z_win, pos, sigs, use_checkpoint=ckpt)
            for z_win, pos, sigs in zip(z_list, prepared.pos_gpu, prepared.dec_signals_gpu, strict=True)
        ]
        return prepared.detokenizer.detokenize(decoded_windows)


def project_shell(z: torch.Tensor) -> torch.Tensor:
    """Rescale each latent token onto Theta's prior shell (norm = sqrt(D_latent))."""
    radius = float(z.shape[-1] ** 0.5)
    return radius * F.normalize(z, dim=-1)


class ThetaLatentModelWrapper:
    """Wraps a PyTorch target `nn.Module` so Adam optimizes Theta-3B latents `z` instead of raw weights.

    Parameterization:
        w(z) = base + residual_scale * decode(proj(z))
    where `base = w_anchor - residual_scale * decode(proj(z_init)).detach()` so at step 0,
    `w(z_init) == w_anchor` bit-for-bit (0.0 diff).
    """

    def __init__(
        self,
        model: nn.Module,
        backbone: ThetaBackboneManager,
        lape: dict[str, torch.Tensor],
        description: torch.Tensor | None = None,
        exclude_param_keys: set[str] | None = None,
        use_shell: bool = True,
        residual_scale: float = 1.0,
        use_checkpoint: bool | None = None,
    ) -> None:
        self.model = model
        self.backbone = backbone
        self.device = backbone.device
        self.use_shell = use_shell
        self.residual_scale = float(residual_scale)
        self.use_checkpoint = use_checkpoint
        self.excluded = exclude_param_keys or set()

        all_params = dict(model.named_parameters())
        self.anchor_params: dict[str, torch.Tensor] = {
            name: p.detach().to(device=self.device, dtype=torch.float32).clone()
            for name, p in all_params.items()
            if name not in self.excluded and p.is_floating_point() and p.numel() > 0
        }
        self.fixed_params: dict[str, nn.Parameter] = {
            name: p for name, p in all_params.items() if name in self.excluded
        }

        self.prepared = backbone.prepare_target(self.anchor_params, lape=lape, description=description)
        init_z_list = [project_shell(z0) if use_shell else z0.clone() for z0 in self.prepared.z0_list]
        self.z_params: list[nn.Parameter] = [nn.Parameter(z.to(self.device)) for z in init_z_list]

        # Anchor residual base so step 0 reproduces `anchor_params` identically
        with torch.no_grad():
            dec0 = self._decode_current(no_grad_checkpoint=True)
            self.base: dict[str, torch.Tensor] = {
                name: self.anchor_params[name] - self.residual_scale * dec0[name]
                for name in self.anchor_params
            }
            w_step0 = {name: self.base[name] + self.residual_scale * dec0[name] for name in self.anchor_params}
            max_err = max(float((w_step0[k] - self.anchor_params[k]).abs().max().item()) for k in self.anchor_params)
            assert max_err < 1e-6, f"Step-0 anchor identity violated: max_err={max_err}"

    def _decode_current(self, no_grad_checkpoint: bool = False) -> dict[str, torch.Tensor]:
        z_in = [project_shell(z) if self.use_shell else z for z in self.z_params]
        ckpt = False if no_grad_checkpoint else self.use_checkpoint
        return self.backbone.decode_target_gpu(self.prepared, z_in, use_checkpoint=ckpt)

    def current_weights(self) -> dict[str, torch.Tensor]:
        dec = self._decode_current()
        return {name: self.base[name] + self.residual_scale * dec[name] for name in self.anchor_params}

    def forward(self, *args: Any, **kwargs: Any) -> torch.Tensor:
        """Run `model(*args, **kwargs)` via `functional_call` with live decoded Theta weights."""
        weights = self.current_weights()
        combined: dict[str, torch.Tensor] = {}
        for name, buf in self.model.named_buffers():
            combined[name] = buf
        for name, p in self.fixed_params.items():
            combined[name] = p
        combined.update(weights)
        return functional_call(self.model, combined, args, kwargs)

    def forward_logits(self, x: torch.Tensor) -> torch.Tensor:
        """Run `model.forward_logits(x)` via `functional_call` (for wake-word models)."""
        weights = self.current_weights()
        combined: dict[str, torch.Tensor] = {}
        for name, buf in self.model.named_buffers():
            combined[name] = buf
        for name, p in self.fixed_params.items():
            combined[name] = p
        combined.update(weights)
        return functional_call(self.model, combined, (x,), tie_weights=True, strict=False) if not hasattr(
            self.model, "forward_logits"
        ) else _functional_call_method(self.model, "forward_logits", combined, x)

    @torch.no_grad()
    def project_onto_shell_(self) -> None:
        if not self.use_shell:
            return
        for z in self.z_params:
            z.copy_(project_shell(z))

    @torch.no_grad()
    def export_state_dict(self) -> dict[str, torch.Tensor]:
        """Materialize full CPU state_dict (decoded params + fixed params + buffers)."""
        dec = self._decode_current(no_grad_checkpoint=True)
        out = {k: v.detach().cpu().clone() for k, v in self.model.state_dict().items()}
        for name in self.anchor_params:
            out[name] = (self.base[name] + self.residual_scale * dec[name]).detach().cpu().clone()
        return out


def _functional_call_method(
    model: nn.Module,
    method_name: str,
    params_and_buffers: dict[str, torch.Tensor],
    x: torch.Tensor,
) -> torch.Tensor:
    """Invoke a named method (e.g. `forward_logits`) with functional parameter substitution."""
    orig_forward = model.forward

    class _MethodShim(nn.Module):
        def __init__(self, inner: nn.Module) -> None:
            super().__init__()
            self.inner = inner

        def forward(self, inp: torch.Tensor) -> torch.Tensor:
            return getattr(self.inner, method_name)(inp)

    prefixed = {f"inner.{k}": v for k, v in params_and_buffers.items()}
    return functional_call(_MethodShim(model), prefixed, (x,))
