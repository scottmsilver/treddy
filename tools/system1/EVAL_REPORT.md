# Treddy System 1 Intent/Addressee Router — Evaluation Report

## 1. Model & Contract Summary

| Property | Value |
|---|---|
| ONNX artifact | `kotlin/app/src/main/assets/system1/system1_router.onnx` |
| ONNX SHA-256 | `e067a417dfbd234e6d60d9422b499c33d524f00508a97c897ecab5286cd64231` |
| Single-file size | `1,497,709` bytes (`1462.6 KB`, `< 2 MB` gate PASS) |
| ONNX opset | `13` (`onnxruntime-android:1.18.0` compatible) |
| Parameters | `368,640` (vocab `4096`, embed `56`, 2-stage multi-scale 1D-CNN `k=1,2,3,5` + attention/max/mean pool + context FiLM MLP) |
| Inputs | `token_ids: int64 [1, 32]`, `context: float32 [1, 4]` |
| Output | `logits: float32 [1, 15]` |
| PyTorch-vs-ONNX max abs diff | `1.25e-06` (`< 1e-5` gate PASS) |
| CPU single-thread latency (x86_64) | p50 `0.079 ms`, p95 `0.088 ms`, p99 `0.101 ms` (`< 5 ms` gate PASS) |
| Training hardware & duration | `NVIDIA GeForce RTX 3080 Ti` (`59.1 s`) |
| Dev calibration (temperature `1.09`) | ECE `0.0189` -> `0.0164` (held-out test ECE `0.0250`) |

## 2. Strictly Disjoint Dataset Splits (Zero Leakage Verified)

- **Template-family disjointness:** Every synthetic command, System 2 request, short room chatter, and hard-negative trap pattern is partitioned at the template-family level across `train` / `dev` / `test` (`0` overlapping templates, `0` overlapping normalized texts).
- **LibriSpeech (CC BY 4.0) official splits:** `train.100` -> train, `validation` (clean+other) -> dev, `test` (clean+other) -> test (`0` speaker/book overlap).

| Split | Total Samples | Unique Texts | Direct Cmds | Explicit Sys2 | Hard Traps (HF) | LibriSpeech (HF) |
|---|---:|---:|---:|---:|---:|---:|
| `train` | 60,234 | 31,820 | 22,320 | 4,398 | 8,200 | 16,717 |
| `dev` | 7,400 | 5,301 | 2,288 | 248 | 124 | 3,847 |
| `test` | 9,596 | 6,611 | 3,472 | 376 | 256 | 4,359 |

## 3. Held-Out Test Safety & Accuracy Gates (Evaluated End-to-End via ONNX)

| Gate | Held-Out Test Result | Requirement | Status |
|---|---|---|---|
| `STOP` recall (all held-out) | 100.00% (HF 100.00%, Wake 100.00%, n=416) | >= 99.5% | **PASS** |
| Hard-chatter false-actuation rate (HF: traps + room + LibriSpeech) | 0.107% (5/4687) | <= 0.5% | **PASS** |
| Unseen hard-trap false-actuation rate (HF) | 0.000% (0/256) | <= 0.5% | **PASS** |
| Unseen LibriSpeech false-actuation rate (HF) | 0.115% (5/4359) | <= 0.5% | **PASS** |
| Unseen hard-trap false-actuation rate (Post-Wake) | 0.000% (0/256) | <= 0.5% | **PASS** |
| `ESCALATE_SYS2` recall (all held-out) | 97.40% (explicit 90.43%, post-wake 99.68%) | >= 97.0% | **PASS** |
| Overall direct-command accuracy (13 action classes) | 96.54% (HF 96.43%, Wake 96.66%) | >= 96.0% | **PASS** |

- **Hands-free false escalation to System 2 on chatter+LibriSpeech:** `9/4687` (`0.192%`).
- **Overall held-out 15-class accuracy:** `98.16%` (dev `94.58%`).

## 4. Per-Class Held-Out Test Metrics (All 15 Labels)

| ID | Label | Support | Precision | Recall | F1 |
|---:|---|---:|---:|---:|---:|
| 0 | `IGNORE` | 4699 | 98.51% | 99.57% | 99.04% |
| 1 | `SET_SPEED` | 448 | 99.78% | 99.55% | 99.66% |
| 2 | `SPEED_UP` | 228 | 100.00% | 100.00% | 100.00% |
| 3 | `SPEED_DOWN` | 228 | 100.00% | 100.00% | 100.00% |
| 4 | `SET_INCLINE` | 368 | 100.00% | 89.95% | 94.71% |
| 5 | `INCLINE_UP` | 248 | 100.00% | 100.00% | 100.00% |
| 6 | `INCLINE_DOWN` | 248 | 100.00% | 100.00% | 100.00% |
| 7 | `PAUSE` | 168 | 98.25% | 100.00% | 99.12% |
| 8 | `RESUME` | 168 | 99.32% | 86.90% | 92.70% |
| 9 | `STOP` | 416 | 93.27% | 100.00% | 96.52% |
| 10 | `SKIP_INTERVAL` | 168 | 100.00% | 92.86% | 96.30% |
| 11 | `PREV_INTERVAL` | 168 | 100.00% | 85.71% | 92.31% |
| 12 | `EXTEND_INTERVAL` | 448 | 97.39% | 100.00% | 98.68% |
| 13 | `STATUS_QUERY` | 168 | 95.39% | 86.31% | 90.62% |
| 14 | `ESCALATE_SYS2` | 1425 | 96.39% | 97.40% | 96.89% |

## 5. Canonical Held-Out Adversarial Traps Audit (Strictly Unseen in Train/Dev)

| Utterance | Hands-Free (`post_wake=0`) | Post-Wake (`post_wake=1`) |
|---|---|---|
| "stop by the store" | `IGNORE` (raw `IGNORE`, p=0.950) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.957) |
| "pause the movie" | `IGNORE` (raw `IGNORE`, p=0.974) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.978) |
| "speed limit is 55" | `IGNORE` (raw `IGNORE`, p=0.977) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.977) |
| "incline bench press" | `IGNORE` (raw `IGNORE`, p=0.538) | `ESCALATE_SYS2` (raw `SET_INCLINE`, p=0.212) |
| "I'm running late" | `IGNORE` (raw `IGNORE`, p=0.977) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.973) |
| "skip the intro" | `IGNORE` (raw `IGNORE`, p=0.973) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.977) |
| "resume my show" | `IGNORE` (raw `IGNORE`, p=0.979) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.979) |
| "go back to sleep" | `IGNORE` (raw `IGNORE`, p=0.974) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.977) |
| "add two cups of flour" | `IGNORE` (raw `IGNORE`, p=0.977) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.979) |
| "how much time is left in the game" | `IGNORE` (raw `IGNORE`, p=0.974) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.978) |

## 6. Calibrated Asymmetric Thresholds (`system1_vocab.json`)

- **Temperature:** `1.09` (fit strictly on `dev`).
- **`hands_free_workout` (`post_wake_word=0`):** default fallback `IGNORE`, `min_margin=0.12`, `safety_min_margin=0.04`.
- **`post_wake_word` (`post_wake_word=1`):** default fallback `ESCALATE_SYS2`, `min_margin=0.08`, `safety_min_margin=0.03`.

| Label | `hands_free_workout` min prob | `post_wake_word` min prob |
|---|---:|---:|
| `IGNORE` | `0.000` | `0.880` |
| `SET_SPEED` | `0.670` | `0.650` |
| `SPEED_UP` | `0.710` | `0.550` |
| `SPEED_DOWN` | `0.660` | `0.560` |
| `SET_INCLINE` | `0.710` | `0.580` |
| `INCLINE_UP` | `0.690` | `0.640` |
| `INCLINE_DOWN` | `0.660` | `0.660` |
| `PAUSE` | `0.550` | `0.520` |
| `RESUME` | `0.860` | `0.820` |
| `STOP` | `0.450` | `0.450` |
| `SKIP_INTERVAL` | `0.680` | `0.590` |
| `PREV_INTERVAL` | `0.880` | `0.820` |
| `EXTEND_INTERVAL` | `0.660` | `0.620` |
| `STATUS_QUERY` | `0.880` | `0.820` |
| `ESCALATE_SYS2` | `0.730` | `0.000` |

