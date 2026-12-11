"""Unit tests for pure-GPU Theta detokenizer, step-0 anchor identity, and gradient flow."""

from __future__ import annotations

import torch
import torch.nn as nn
from theta.tokenizer import ThetaTokenizer
from theta.windowing import Window, make_windows, to_state_dict

from tools.system1.model import System1RouterNet
from tools.theta_opt.lape_embed import collect_all_target_layer_strings, learnable_param_shapes
from tools.theta_opt.latent_trainer import GpuDetokenizer, _trim_window, project_shell
from tools.wake_word.model import GatedResConvNet, HeyTreddyNet


def _device() -> torch.device:
    return torch.device("cuda" if torch.cuda.is_available() else "cpu")


def test_gpu_detokenizer_matches_official_to_state_dict_bit_for_bit_single_and_multi_window() -> None:
    dev = _device()
    tok = ThetaTokenizer()

    # 1) Single-window wake-word model (Conv1d + BatchNorm1d learnable params + Linear, excluding BN running buffers)
    wake_net = HeyTreddyNet(in_dim=96, branch_ch=48, mid_ch=64, dropout=0.22)
    wake_params = {k: v.detach().cpu().clone() for k, v in wake_net.named_parameters()}
    wake_windows = [_trim_window(w) for w in make_windows(wake_params, tok, window_size=2048)]
    assert len(wake_windows) == 1, f"Expected 1 window for HeyTreddyNet, got {len(wake_windows)}"
    detok_wake = GpuDetokenizer(wake_windows, wake_params, tok, device=dev)
    rebuilt_wake = detok_wake.detokenize([w.tokens.to(dev) for w in wake_windows])
    for name, orig in wake_params.items():
        assert torch.equal(rebuilt_wake[name].cpu(), orig), f"Mismatch in {name}"

    # 2) Multi-window System1RouterNet (4096-vocab Embedding + Conv1d + Linear -> 3 windows > 2048 tokens)
    sys1_net = System1RouterNet(vocab_size=4096)
    sys1_params = {k: v.detach().cpu().clone() for k, v in sys1_net.named_parameters()}
    sys1_windows = [_trim_window(w) for w in make_windows(sys1_params, tok, window_size=2048)]
    assert len(sys1_windows) >= 2, f"Expected multi-window for full System1RouterNet, got {len(sys1_windows)}"
    detok_sys1 = GpuDetokenizer(sys1_windows, sys1_params, tok, device=dev)
    rebuilt_sys1 = detok_sys1.detokenize([w.tokens.to(dev) for w in sys1_windows])
    for name, orig in sys1_params.items():
        assert torch.equal(rebuilt_sys1[name].cpu(), orig), f"Mismatch in {name}"


def test_gpu_detokenizer_preserves_gradients_and_step0_identity() -> None:
    dev = _device()
    tok = ThetaTokenizer()
    net = GatedResConvNet(in_dim=96, ch=56, dropout=0.0).to(dev).eval()
    params = {k: v.detach().cpu().clone() for k, v in net.named_parameters()}
    windows = [_trim_window(w) for w in make_windows(params, tok, window_size=2048)]
    detok = GpuDetokenizer(windows, params, tok, device=dev)

    # Synthetic differentiable decoder (linear projection from latent z -> tokens)
    z0 = torch.randn(windows[0].tokens.shape[0], 128, device=dev)
    proj = nn.Linear(128, 256, bias=False).to(dev)
    proj.requires_grad_(False)

    z = nn.Parameter(project_shell(z0))
    with torch.no_grad():
        dec0 = detok.detokenize([proj(project_shell(z0))])
        anchor = {k: v.to(dev) for k, v in params.items()}
        base = {k: anchor[k] - dec0[k] for k in anchor}

    x = torch.randn(4, 16, 96, device=dev)
    with torch.no_grad():
        expected_out = net.forward_logits(x)

    # Step-0 identity check + backward flow into z while frozen proj has grad is None
    dec = detok.detokenize([proj(project_shell(z))])
    live_w = {k: base[k] + dec[k] for k in anchor}
    from tools.theta_opt.latent_trainer import _functional_call_method

    combined = {**dict(net.named_buffers()), **live_w}
    actual_out = _functional_call_method(net, "forward_logits", combined, x)
    max_diff = float((actual_out.detach() - expected_out).abs().max().item())
    assert max_diff < 1e-5, f"Step-0 functional_call mismatch: {max_diff}"

    loss = actual_out.pow(2).mean()
    loss.backward()
    assert z.grad is not None and torch.isfinite(z.grad).all() and z.grad.abs().sum().item() > 0.0
    assert proj.weight.grad is None


def test_learnable_param_shapes_exclude_batchnorm_running_stats() -> None:
    net = HeyTreddyNet(in_dim=96, branch_ch=48, mid_ch=64)
    shapes = learnable_param_shapes(net)
    assert all("running_mean" not in k and "running_var" not in k and "num_batches_tracked" not in k for k in shapes)
    model_strings, unique_prompts = collect_all_target_layer_strings(vocab_size=4096)
    assert set(model_strings.keys()) == {
        "system1_router",
        "system1_router_trunk",
        "hey_treddy_conv_pyramid",
        "hey_treddy_gated_res",
        "quick_controls_net",
        "system1_eot_trunk",
    }
    assert len(unique_prompts) > 20


def test_quick_controls_and_eot_onnx_exports(tmp_path) -> None:
    from tools.theta_opt.eot_model import System1EotNet, export_eot_onnx
    from tools.theta_opt.quick_controls_model import QuickControlsNet, export_quick_controls_onnx

    qc = QuickControlsNet(in_dim=96, branch_ch=48, mid_ch=64)
    qc_info = export_quick_controls_onnx(qc, tmp_path / "quick_controls.onnx", opset_version=13)
    assert qc_info["opset"] == 13
    assert qc_info["max_parity_diff"] < 1e-4

    eot = System1EotNet(vocab_size=128)
    eot_info = export_eot_onnx(eot, tmp_path / "system1_eot.onnx", opset_version=13)
    assert 13 in eot_info["opsets"]
    assert eot_info.get("max_abs_diff", eot_info.get("max_parity_diff", 0.0)) < 1e-4


def test_simulate_activation_policy_instant_first_beat() -> None:
    from tools.wake_word.features import simulate_activation_policy

    # 0.96 single-frame spike must STILL be rejected on BALANCED (instant_first_beat_score=0.982)
    assert simulate_activation_policy([0.1, 0.96, 0.1], 0.82, 2, 0.92, 0.38, instant_first_beat_score=0.982) == []
    # >= 0.982 after quiet baseline fires immediately on Beat 1
    assert simulate_activation_policy([0.1, 0.985, 0.995], 0.82, 2, 0.92, 0.38, instant_first_beat_score=0.982) == [1]
    # LOW (instant_first_beat_score=inf) still requires 3 consecutive frames even at 0.995
    assert simulate_activation_policy([0.1, 0.995, 0.995, 0.1], 0.85, 3, 0.92, 0.45, instant_first_beat_score=float("inf")) == []
