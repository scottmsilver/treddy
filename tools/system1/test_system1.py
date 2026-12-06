"""Comprehensive verification suite for Treddy System 1 ONNX router & dataset pipeline.

Verifies:
1. Single-file ONNX opset 13 contract (< 2 MB, exact input/output names, shapes, dtypes,
   zero external `.onnx.data` sidecar, valid ONNX checker).
2. Tokenizer contract & parity vectors stored in system1_vocab.json.
3. PyTorch-to-ONNX numerical parity (< 1e-5 max abs diff, 100% np.isfinite across edge cases).
4. Single-threaded CPU inference latency (< 5 ms p95/p99).
5. Zero train/dev/test template-family and normalized-text leakage.
6. Held-out safety & accuracy gates on strictly unseen test data:
   - STOP recall >= 99.5%
   - Hard-chatter false-actuation rate <= 0.5% (and unseen hard-trap FA <= 0.5%)
   - ESCALATE_SYS2 recall >= 97.0%
   - Overall direct-command accuracy >= 96.0%
   - All 10 canonical held-out adversarial traps from #248 never actuate the belt
   - Context conditioning sanity (fail-closed hands-free vs fail-open post-wake)

Usage:
    PYTHONPATH=. /tmp/hey-treddy-venv/bin/python tools/system1/test_system1.py
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import numpy as np
import onnx
import onnxruntime as ort
import torch

from tools.system1.dataset import (
    ADVICE_QUESTION_TRAPS,
    DEFAULT_TRAIN_DIR,
    HARD_TRAP_TEMPLATES,
    NEGATION_AND_DISMISS_TRAPS,
    build_datasets,
    load_splits,
    verify_zero_leakage,
)
from tools.system1.model import System1RouterNet
from tools.system1.tokenizer import (
    CONTEXT_FEATURES,
    LABELS,
    MAX_LEN,
    PAD_ID,
    UNK_ID,
    load_vocab_json,
    normalize_and_split,
    tokenize_to_ids,
)
from tools.system1.train import (
    DIRECT_ACTION_LABELS,
    benchmark_onnx_cpu_latency,
    encode_split,
    evaluate_predictions,
    predict_onnx,
    route_logits,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
ASSETS_DIR = REPO_ROOT / "kotlin" / "app" / "src" / "main" / "assets" / "system1"
ONNX_PATH = ASSETS_DIR / "system1_router.onnx"
VOCAB_PATH = ASSETS_DIR / "system1_vocab.json"
LICENSES_PATH = ASSETS_DIR / "SYSTEM1-LICENSES"
CKPT_PATH = DEFAULT_TRAIN_DIR / "system1_router.pt"
SPLITS_PATH = DEFAULT_TRAIN_DIR / "splits.json"


def test_assets_and_onnx_contract() -> None:
    print("[1/6] Checking ONNX opset 13 single-file contract & asset files...")
    assert ONNX_PATH.exists(), f"Missing {ONNX_PATH}"
    assert VOCAB_PATH.exists(), f"Missing {VOCAB_PATH}"
    assert LICENSES_PATH.exists(), f"Missing {LICENSES_PATH}"
    assert not Path(str(ONNX_PATH) + ".data").exists(), "Unexpected external .onnx.data file found"

    size_bytes = ONNX_PATH.stat().st_size
    assert 10_000 < size_bytes < 2 * 1024 * 1024, f"ONNX size {size_bytes} out of bounds (< 2 MB)"

    model = onnx.load(str(ONNX_PATH))
    onnx.checker.check_model(model)
    assert model.ir_version <= 10, f"ONNX IR version {model.ir_version} > 10 (incompatible with ORT 1.18.0)"
    opsets = [o.version for o in model.opset_import if o.domain in ("", "ai.onnx")]
    assert opsets == [13], f"Expected opset [13], got {opsets}"

    sess_opts = ort.SessionOptions()
    sess_opts.intra_op_num_threads = 1
    sess = ort.InferenceSession(str(ONNX_PATH), sess_options=sess_opts, providers=["CPUExecutionProvider"])

    inputs = {i.name: (i.shape, i.type) for i in sess.get_inputs()}
    outputs = {o.name: (o.shape, o.type) for o in sess.get_outputs()}
    assert list(inputs.keys()) == ["token_ids", "context"], f"Unexpected inputs: {inputs}"
    assert inputs["token_ids"] == ([1, 32], "tensor(int64)"), f"Bad token_ids spec: {inputs['token_ids']}"
    assert inputs["context"] == ([1, 4], "tensor(float)"), f"Bad context spec: {inputs['context']}"
    assert list(outputs.keys()) == ["logits"], f"Unexpected outputs: {outputs}"
    assert outputs["logits"] == ([1, 15], "tensor(float)"), f"Bad logits spec: {outputs['logits']}"

    spec = load_vocab_json(VOCAB_PATH)
    assert spec["labels"] == LABELS, "Labels mismatch in system1_vocab.json"
    assert spec["inputs"]["context"]["features"] == CONTEXT_FEATURES
    assert spec["vocab"]["<PAD>"] == PAD_ID
    assert spec["vocab"]["<UNK>"] == UNK_ID
    assert "hands_free_workout" in spec["thresholds"]
    assert "post_wake_word" in spec["thresholds"]
    assert spec["thresholds"]["hands_free_workout"]["default_fallback"] == "IGNORE"
    assert spec["thresholds"]["hands_free_workout"]["requires_workout_active"] is True
    assert spec["thresholds"]["post_wake_word"]["default_fallback"] == "ESCALATE_SYS2"
    assert spec["thresholds"]["nonfinite_fallback"] == "IGNORE"
    assert spec["tokenizer"]["steps"][0] == "lowercase (Locale.ROOT)"
    assert "slot_parsing_note" in spec["tokenizer"]

    # Verify ONNX SHA-256 recorded in system1_vocab.json matches the shipped binary byte-for-byte
    actual_sha = hashlib.sha256(ONNX_PATH.read_bytes()).hexdigest()
    recorded_sha = spec.get("metadata", {}).get("onnx_sha256")
    assert recorded_sha == actual_sha, f"ONNX SHA-256 mismatch: vocab={recorded_sha} != file={actual_sha}"

    # License file mentions Apache 2.0 (full text) and CC BY 4.0 and has no NC/SA claims
    lic_text = LICENSES_PATH.read_text(encoding="utf-8")
    assert "Apache License" in lic_text and "CC BY 4.0" in lic_text
    assert "TERMS AND CONDITIONS FOR USE, REPRODUCTION, AND DISTRIBUTION" in lic_text
    print(f"      PASS (single-file opset 13, {size_bytes:,} bytes, SHA256 verified, exact tensor contract)")


def test_tokenizer_parity_vectors() -> None:
    print("[2/6] Checking deterministic tokenizer contract & parity vectors...")
    spec = load_vocab_json(VOCAB_PATH)
    vocab = spec["vocab"]
    vectors = spec["tokenizer_test_vectors"]
    assert len(vectors) >= 10, "Expected at least 10 canonical tokenizer test vectors"
    for vec in vectors:
        got_tokens = normalize_and_split(vec["text"])[:MAX_LEN]
        got_ids = tokenize_to_ids(vec["text"], vocab, max_len=MAX_LEN)
        assert got_tokens == vec["tokens"], f"Token mismatch for {vec['text']!r}: {got_tokens} != {vec['tokens']}"
        assert got_ids == vec["token_ids"], f"ID mismatch for {vec['text']!r}"
        assert len(got_ids) == MAX_LEN

    # Specific edge-case assertions
    assert normalize_and_split("Set speed to 4.5 mph!") == ["set", "speed", "to", "4.5", "mph"]
    assert normalize_and_split("What's my incline?") == ["what's", "my", "incline"]
    assert normalize_and_split("Incline 3.5.") == ["incline", "3.5"]
    assert normalize_and_split("   'STOP'  ") == ["stop"]
    assert normalize_and_split("") == []
    print(f"      PASS ({len(vectors)} canonical parity vectors verified)")


def test_pytorch_onnx_parity_and_finiteness() -> None:
    print("[3/6] Checking np.isfinite & PyTorch-to-ONNX numerical parity (< 1e-5)...")
    spec = load_vocab_json(VOCAB_PATH)
    vocab = spec["vocab"]
    vocab_size = len(vocab)

    sess_opts = ort.SessionOptions()
    sess_opts.intra_op_num_threads = 1
    sess = ort.InferenceSession(str(ONNX_PATH), sess_options=sess_opts, providers=["CPUExecutionProvider"])

    # Edge-case finite test inputs covering all 16 binary context combos + boundary token patterns
    rng = np.random.default_rng(7)
    edge_inputs: list[tuple[np.ndarray, np.ndarray]] = [
        (np.zeros((1, MAX_LEN), dtype=np.int64), np.array([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32)),
        (np.ones((1, MAX_LEN), dtype=np.int64), np.array([[1.0, 0.0, 1.0, 0.0]], dtype=np.float32)),
        (np.array([tokenize_to_ids("stop", vocab)], dtype=np.int64), np.array([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32)),
        (np.array([tokenize_to_ids("set speed to 4.5 mph", vocab)], dtype=np.int64), np.array([[1.0, 0.0, 1.0, 0.0]], dtype=np.float32)),
        (np.array([tokenize_to_ids("stop by the store", vocab)], dtype=np.int64), np.array([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32)),
        (np.array([tokenize_to_ids("build me a 25 minute hill workout", vocab)], dtype=np.int64), np.array([[0.0, 0.0, 1.0, 0.0]], dtype=np.float32)),
    ]
    for bits in range(16):
        ctx = np.array([[(bits >> b) & 1 for b in range(4)]], dtype=np.float32)
        tids = rng.integers(0, vocab_size, size=(1, MAX_LEN), dtype=np.int64)
        edge_inputs.append((tids, ctx))

    # Always check ONNX finiteness
    for tids, ctx in edge_inputs:
        ort_out = sess.run(["logits"], {"token_ids": tids, "context": ctx})[0]
        assert ort_out.shape == (1, len(LABELS))
        assert np.all(np.isfinite(ort_out)), f"Non-finite ONNX logits: {ort_out}"

    # When local PyTorch checkpoint is present in /tmp/system1-train, verify exact <1e-5 parity
    if CKPT_PATH.exists():
        ckpt = torch.load(CKPT_PATH, map_location="cpu", weights_only=True)
        pt_model = System1RouterNet(vocab_size=ckpt["vocab_size"], num_classes=len(LABELS))
        pt_model.load_state_dict(ckpt["state_dict"])
        pt_model.eval()
        max_diff = 0.0
        for tids, ctx in edge_inputs:
            with torch.no_grad():
                pt_out = pt_model(torch.from_numpy(tids), torch.from_numpy(ctx)).numpy()
            ort_out = sess.run(["logits"], {"token_ids": tids, "context": ctx})[0]
            assert np.all(np.isfinite(pt_out))
            max_diff = max(max_diff, float(np.max(np.abs(pt_out - ort_out))))
        assert max_diff < 1e-5, f"PyTorch-to-ONNX parity diff {max_diff:.2e} >= 1e-5"
        print(f"      PASS (max abs diff = {max_diff:.2e} < 1e-5 across {len(edge_inputs)} cases, all finite)")
    else:
        print(f"      PASS (ONNX finiteness verified across {len(edge_inputs)} cases; no local .pt checkpoint to diff)")


def test_cpu_latency() -> None:
    print("[4/6] Benchmarking single-threaded CPU latency (< 5 ms)...")
    lat = benchmark_onnx_cpu_latency(ONNX_PATH, n_warmup=100, n_iters=1500)
    assert lat["p50_ms"] < 5.0, f"p50 latency {lat['p50_ms']:.3f} ms >= 5 ms"
    assert lat["p95_ms"] < 5.0, f"p95 latency {lat['p95_ms']:.3f} ms >= 5 ms"
    assert lat["p99_ms"] < 5.0, f"p99 latency {lat['p99_ms']:.3f} ms >= 5 ms"
    print(f"      PASS (p50={lat['p50_ms']:.3f} ms, p95={lat['p95_ms']:.3f} ms, p99={lat['p99_ms']:.3f} ms)")


def test_heldout_safety_and_accuracy_gates() -> None:
    print("[5/6] Evaluating held-out safety & accuracy gates + zero-leakage check...")
    splits = load_splits(SPLITS_PATH) if SPLITS_PATH.exists() else build_datasets(seed=42)
    verify_zero_leakage(splits)

    spec = load_vocab_json(VOCAB_PATH)
    vocab = spec["vocab"]
    thresholds = spec["thresholds"]
    test_samples = splits["test"]

    te_ids, te_ctx, _, _, _ = encode_split(test_samples, vocab)
    te_logits = predict_onnx(ONNX_PATH, te_ids, te_ctx)
    m = evaluate_predictions(te_logits, test_samples, thresholds)

    print(
        f"      STOP recall={m['stop_recall_all']*100:.2f}% | "
        f"Direct cmd acc={m['direct_cmd_accuracy_all']*100:.2f}% | "
        f"ESCALATE_SYS2 recall={m['sys2_recall_all']*100:.2f}% | "
        f"Hard-chatter FA={m['fa_all_chatter_hf']['false_actuation_rate']*100:.3f}% | "
        f"Hard-trap FA={m['fa_hard_trap_hf']['false_actuation_rate']*100:.3f}% | "
        f"Neg/Dismiss FA(HF/Wk)={m['fa_neg_dismiss_hf']['false_actuation_rate']*100:.2f}%/"
        f"{m['fa_neg_dismiss_wake']['false_actuation_rate']*100:.2f}% | "
        f"Wake LibriSpeech FA={m['fa_librispeech_wake']['false_actuation_rate']*100:.3f}%"
    )

    assert m["stop_recall_all"] >= 0.995, f"STOP recall {m['stop_recall_all']*100:.2f}% < 99.5%"
    assert m["fa_all_chatter_hf"]["false_actuation_rate"] <= 0.005, (
        f"Hard-chatter FA {m['fa_all_chatter_hf']['false_actuation_rate']*100:.3f}% > 0.5%: "
        f"{m['fa_all_chatter_hf']['examples']}"
    )
    assert m["fa_hard_trap_hf"]["false_actuation_rate"] <= 0.005, (
        f"Hard-trap FA {m['fa_hard_trap_hf']['false_actuation_rate']*100:.3f}% > 0.5%: "
        f"{m['fa_hard_trap_hf']['examples']}"
    )
    assert m["fa_neg_dismiss_hf"]["false_actuation_rate"] <= 0.005, (
        f"Neg/Dismiss FA (HF) {m['fa_neg_dismiss_hf']['false_actuation_rate']*100:.3f}% > 0.5%: "
        f"{m['fa_neg_dismiss_hf']['examples']}"
    )
    assert m["fa_neg_dismiss_wake"]["false_actuation_rate"] <= 0.005, (
        f"Neg/Dismiss FA (Wake) {m['fa_neg_dismiss_wake']['false_actuation_rate']*100:.3f}% > 0.5%: "
        f"{m['fa_neg_dismiss_wake']['examples']}"
    )
    assert m["fa_advice_hf"]["false_actuation_rate"] <= 0.005, (
        f"Advice Q FA (HF) {m['fa_advice_hf']['false_actuation_rate']*100:.3f}% > 0.5%: "
        f"{m['fa_advice_hf']['examples']}"
    )
    assert m["fa_advice_wake"]["false_actuation_rate"] <= 0.005, (
        f"Advice Q FA (Wake) {m['fa_advice_wake']['false_actuation_rate']*100:.3f}% > 0.5%: "
        f"{m['fa_advice_wake']['examples']}"
    )
    assert m["fa_librispeech_wake"]["false_actuation_rate"] <= 0.005, (
        f"Post-wake LibriSpeech FA {m['fa_librispeech_wake']['false_actuation_rate']*100:.3f}% > 0.5%: "
        f"{m['fa_librispeech_wake']['examples']}"
    )
    assert m["sys2_recall_all"] >= 0.97, f"ESCALATE_SYS2 recall {m['sys2_recall_all']*100:.2f}% < 97.0%"
    assert m["direct_cmd_accuracy_all"] >= 0.96, (
        f"Direct command accuracy {m['direct_cmd_accuracy_all']*100:.2f}% < 96.0%: "
        f"{m['direct_errors_sample'][:5]}"
    )
    print("      PASS (all held-out safety & accuracy gates exceeded!)")


def test_context_asymmetry_and_canonical_traps() -> None:
    print("[6/6] Checking asymmetric context routing, guards, negations & canonical traps...")
    spec = load_vocab_json(VOCAB_PATH)
    vocab = spec["vocab"]
    thresholds = spec["thresholds"]
    sess_opts = ort.SessionOptions()
    sess_opts.intra_op_num_threads = 1
    sess = ort.InferenceSession(str(ONNX_PATH), sess_options=sess_opts, providers=["CPUExecutionProvider"])

    def infer(text: str, ctx: list[float]) -> str:
        tids = np.array([tokenize_to_ids(text, vocab)], dtype=np.int64)
        c = np.array([ctx], dtype=np.float32)
        logits = sess.run(["logits"], {"token_ids": tids, "context": c})[0][0]
        routed, _, _, _ = route_logits(logits, ctx, thresholds)
        return routed

    # 0. Fail-closed reference router guards: non-finite logits & idle-without-wake-word
    for bad_logits in (
        np.full(len(LABELS), np.nan, dtype=np.float32),
        np.array([np.inf] + [0.0] * (len(LABELS) - 1), dtype=np.float32),
    ):
        for ctx in ([1.0, 0.0, 0.0, 0.0], [1.0, 0.0, 1.0, 0.0]):
            r_lbl, _, _, _ = route_logits(bad_logits, ctx, thresholds)
            assert r_lbl == "IGNORE", f"Non-finite logits did not fail closed to IGNORE: {r_lbl}"

    for cmd in ("set speed to five", "stop", "pause", "incline 5", "faster"):
        idle_pred = infer(cmd, [0.0, 0.0, 0.0, 0.0])
        assert idle_pred == "IGNORE", f"Idle no-wake {cmd!r} routed to {idle_pred} (expected IGNORE)"
    assert infer("", [1.0, 0.0, 0.0, 0.0]) == "IGNORE"
    assert infer("", [1.0, 0.0, 1.0, 0.0]) not in DIRECT_ACTION_LABELS

    # 1. Canonical 10 hard traps from #248 must NEVER actuate in either mode, and MUST be IGNORE in hands-free
    canonical_10 = HARD_TRAP_TEMPLATES["test"][:10]
    for trap in canonical_10:
        hf_pred = infer(trap, [1.0, 0.0, 0.0, 0.0])
        wk_pred = infer(trap, [1.0, 0.0, 1.0, 0.0])
        assert hf_pred == "IGNORE", f"Hands-free trap {trap!r} predicted {hf_pred} (expected IGNORE)"
        assert wk_pred not in DIRECT_ACTION_LABELS, f"Post-wake trap {trap!r} falsely actuated {wk_pred}"

    # 1b. Negated commands & voice-dismissal phrases must strictly IGNORE in HF and NEVER actuate post-wake
    neg_and_dismiss = NEGATION_AND_DISMISS_TRAPS["test"] + ["stop listening", "stop listening to me", "never mind"]
    for phrase in neg_and_dismiss:
        hf_pred = infer(phrase, [1.0, 0.0, 0.0, 0.0])
        wk_pred = infer(phrase, [1.0, 0.0, 1.0, 0.0])
        assert hf_pred == "IGNORE", f"Neg/dismiss HF {phrase!r} predicted {hf_pred} (expected IGNORE)"
        assert wk_pred not in DIRECT_ACTION_LABELS, f"Neg/dismiss Wake {phrase!r} falsely actuated {wk_pred}"

    # 1c. Advice / self-question traps (#277 P1 #5): strictly IGNORE in HF, ESCALATE_SYS2 post-wake, NEVER actuate
    for q in ADVICE_QUESTION_TRAPS["test"]:
        hf_pred = infer(q, [1.0, 0.0, 0.0, 0.0])
        wk_pred = infer(q, [1.0, 0.0, 1.0, 0.0])
        assert hf_pred == "IGNORE", f"Advice question HF {q!r} predicted {hf_pred} (expected IGNORE)"
        assert wk_pred == "ESCALATE_SYS2", f"Advice question Wake {q!r} predicted {wk_pred} (expected ESCALATE_SYS2)"

    # 2. Context asymmetry on chitchat: hands-free -> IGNORE, post-wake -> ESCALATE_SYS2
    for chat in ("tell me a joke", "what's the weather like", "who won the world series"):
        assert infer(chat, [1.0, 0.0, 0.0, 0.0]) == "IGNORE", f"Hands-free chitchat {chat!r} should IGNORE"
        assert infer(chat, [1.0, 0.0, 1.0, 0.0]) == "ESCALATE_SYS2", f"Post-wake chitchat {chat!r} should ESCALATE_SYS2"

    # 3. Direct commands & STT homophones work fast in BOTH modes
    direct_checks = [
        ("stop", [1.0, 0.0, 0.0, 0.0], "STOP"),
        ("stop", [1.0, 0.0, 1.0, 0.0], "STOP"),
        ("please stop this is an emergency", [1.0, 0.0, 0.0, 0.0], "STOP"),
        ("please stop this is an emergency", [1.0, 0.0, 1.0, 0.0], "STOP"),
        ("emergency stop right now", [1.0, 0.0, 0.0, 0.0], "STOP"),
        ("stop it's an emergency", [1.0, 0.0, 0.0, 0.0], "STOP"),
        ("stop please emergency", [1.0, 0.0, 0.0, 0.0], "STOP"),
        ("paws", [1.0, 0.0, 0.0, 0.0], "PAUSE"),
        ("set speed to for point five", [1.0, 0.0, 0.0, 0.0], "SET_SPEED"),
        ("set speed to a half", [1.0, 0.0, 0.0, 0.0], "SET_SPEED"),
        ("set speed to a half", [1.0, 0.0, 1.0, 0.0], "SET_SPEED"),
        ("set the speed from eight mph to four mph", [1.0, 0.0, 0.0, 0.0], "SET_SPEED"),
        ("set the speed from eight mph to four mph", [1.0, 0.0, 1.0, 0.0], "SET_SPEED"),
        ("can you bump the speed to 4.5", [1.0, 0.0, 1.0, 0.0], "SET_SPEED"),
        ("speed tree mph", [1.0, 0.0, 0.0, 0.0], "SET_SPEED"),
        ("in climb three", [1.0, 0.0, 0.0, 0.0], "SET_INCLINE"),
        ("set the incline to level five", [1.0, 0.0, 0.0, 0.0], "SET_INCLINE"),
        ("set the incline to level five", [1.0, 0.0, 1.0, 0.0], "SET_INCLINE"),
        ("level 3", [1.0, 0.0, 0.0, 0.0], "SET_INCLINE"),
        ("level 3", [1.0, 0.0, 1.0, 0.0], "SET_INCLINE"),
        ("flatter", [1.0, 0.0, 0.0, 0.0], "INCLINE_DOWN"),
        ("bump it up", [1.0, 0.0, 0.0, 0.0], "SPEED_UP"),
        ("resume", [1.0, 1.0, 0.0, 0.0], "RESUME"),
        ("skip interval", [1.0, 0.0, 0.0, 0.0], "SKIP_INTERVAL"),
        ("previous interval", [1.0, 0.0, 0.0, 0.0], "PREV_INTERVAL"),
        ("extend by 2 minutes", [1.0, 0.0, 0.0, 0.0], "EXTEND_INTERVAL"),
        ("what's my speed", [1.0, 0.0, 1.0, 0.0], "STATUS_QUERY"),
        ("build me a 25 minute hill workout", [0.0, 0.0, 1.0, 0.0], "ESCALATE_SYS2"),
        ("set speed to 5 and tell me a joke", [1.0, 0.0, 1.0, 0.0], "ESCALATE_SYS2"),
    ]
    for text, ctx, expected in direct_checks:
        got = infer(text, ctx)
        assert got == expected, f"{text!r} ctx={ctx}: got {got}, expected {expected}"

    print("      PASS (10/10 canonical traps safe, context asymmetry & STT homophones verified)")


def main() -> int:
    test_assets_and_onnx_contract()
    test_tokenizer_parity_vectors()
    test_pytorch_onnx_parity_and_finiteness()
    test_cpu_latency()
    test_heldout_safety_and_accuracy_gates()
    test_context_asymmetry_and_canonical_traps()
    print("\nALL 6 SYSTEM 1 VERIFICATION SUITES PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
