# Treddy System 1 Intent/Addressee Router — Evaluation Report

## 1. Model & Contract Summary

| Property | Value |
|---|---|
| ONNX artifact | `kotlin/app/src/main/assets/system1/system1_router.onnx` |
| ONNX SHA-256 | `8c81bc69c316cceb1eb2ce8802d7df4925b88a110cc5f14b5af886f172cc3f96` |
| Single-file size | `1,497,709` bytes (`1462.6 KB`, `< 2 MB` gate PASS) |
| ONNX opset | `13` (`onnxruntime-android:1.18.0` compatible) |
| Parameters | `368,640` (vocab `4096`, embed `56`, 2-stage multi-scale 1D-CNN `k=1,2,3,5` + attention/max/mean pool + context FiLM MLP) |
| Inputs | `token_ids: int64 [1, 32]`, `context: float32 [1, 4]` |
| Output | `logits: float32 [1, 15]` |
| PyTorch-vs-ONNX max abs diff | `1.79e-06` (`< 1e-5` gate PASS) |
| CPU single-thread latency (x86_64) | p50 `0.080 ms`, p95 `0.098 ms`, p99 `0.113 ms` (`< 5 ms` gate PASS) |
| Training hardware & duration | `NVIDIA GeForce RTX 3080 Ti` (`63.4 s`) |
| Dev calibration (temperature `1.085`) | ECE `0.0149` -> `0.0236` (held-out test ECE `0.0215`) |

## 2. Strictly Disjoint Dataset Splits (Zero Leakage Verified)

- **Template-family disjointness:** Every synthetic command, System 2 request, short room chatter, negated/dismissal trap, filler, and hard-negative trap pattern is partitioned at the template-family level across `train` / `dev` / `test` (`0` overlapping templates, `0` overlapping normalized texts).
- **LibriSpeech (CC BY 4.0) official splits:** `train.100` -> train, `validation` (clean+other) -> dev, `test` (clean+other) -> test (`0` speaker/chapter overlap).

| Split | Total Samples | Unique Texts | Direct Cmds | Explicit Sys2 | Hard+Neg Traps (HF) | LibriSpeech (HF) |
|---|---:|---:|---:|---:|---:|---:|
| `train` | 65,312 | 32,721 | 22,496 | 4,398 | 11,472 | 16,712 |
| `dev` | 7,500 | 5,344 | 2,288 | 248 | 184 | 3,831 |
| `test` | 9,781 | 6,701 | 3,472 | 376 | 356 | 4,351 |

## 3. Held-Out Test Safety & Accuracy Gates (Evaluated End-to-End via ONNX)

| Gate | Held-Out Test Result | Requirement | Status |
|---|---|---|---|
| `STOP` recall (all held-out) | 100.00% (HF 100.00%, Wake 100.00%, n=416) | >= 99.5% | **PASS** |
| Hard-chatter false-actuation rate (HF: traps + neg/dismiss + room + LibriSpeech) | 0.167% (8/4777) | <= 0.5% | **PASS** |
| Unseen hard-trap false-actuation rate (HF) | 0.391% (1/256) | <= 0.5% | **PASS** |
| Unseen negated/dismissal-trap false-actuation rate (HF) | 0.000% (0/100) | <= 0.5% | **PASS** |
| Unseen LibriSpeech false-actuation rate (HF) | 0.161% (7/4351) | <= 0.5% | **PASS** |
| Unseen hard-trap false-actuation rate (Post-Wake) | 0.391% (1/256) | <= 0.5% | **PASS** |
| Unseen negated/dismissal-trap false-actuation rate (Post-Wake) | 0.000% (0/100) | <= 0.5% | **PASS** |
| Unseen LibriSpeech false-actuation rate (Post-Wake) | 0.000% (0/726) | <= 0.5% | **PASS** |
| `ESCALATE_SYS2` recall (all held-out) | 98.75% (explicit 95.48%, post-wake 99.85%) | >= 97.0% | **PASS** |
| Overall direct-command accuracy (13 action classes) | 96.14% (HF 96.08%, Wake 96.20%) | >= 96.0% | **PASS** |

- **Hands-free false escalation to System 2 on chatter+LibriSpeech:** `4/4777` (`0.084%`).
- **Overall held-out 15-class accuracy:** `98.23%` (dev `94.76%`).

## 4. Per-Class Held-Out Test Metrics (All 15 Labels)

| ID | Label | Support | Precision | Recall | F1 |
|---:|---|---:|---:|---:|---:|
| 0 | `IGNORE` | 4785 | 98.47% | 99.58% | 99.02% |
| 1 | `SET_SPEED` | 448 | 100.00% | 98.66% | 99.33% |
| 2 | `SPEED_UP` | 228 | 100.00% | 100.00% | 100.00% |
| 3 | `SPEED_DOWN` | 228 | 100.00% | 100.00% | 100.00% |
| 4 | `SET_INCLINE` | 368 | 93.73% | 97.55% | 95.61% |
| 5 | `INCLINE_UP` | 248 | 100.00% | 95.16% | 97.52% |
| 6 | `INCLINE_DOWN` | 248 | 100.00% | 87.10% | 93.10% |
| 7 | `PAUSE` | 168 | 98.25% | 100.00% | 99.12% |
| 8 | `RESUME` | 168 | 98.77% | 95.24% | 96.97% |
| 9 | `STOP` | 416 | 100.00% | 100.00% | 100.00% |
| 10 | `SKIP_INTERVAL` | 168 | 100.00% | 92.86% | 96.30% |
| 11 | `PREV_INTERVAL` | 168 | 100.00% | 92.86% | 96.30% |
| 12 | `EXTEND_INTERVAL` | 448 | 99.77% | 97.77% | 98.76% |
| 13 | `STATUS_QUERY` | 168 | 97.83% | 80.36% | 88.24% |
| 14 | `ESCALATE_SYS2` | 1524 | 95.80% | 98.75% | 97.25% |

## 5. Canonical Held-Out Adversarial Traps Audit (Strictly Unseen in Train/Dev)

| Utterance | Hands-Free (`post_wake=0`) | Post-Wake (`post_wake=1`) |
|---|---|---|
| "stop by the store" | `IGNORE` (raw `IGNORE`, p=0.978) | `ESCALATE_SYS2` (raw `IGNORE`, p=0.528) |
| "pause the movie" | `IGNORE` (raw `IGNORE`, p=0.976) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.974) |
| "speed limit is 55" | `IGNORE` (raw `IGNORE`, p=0.977) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.973) |
| "incline bench press" | `IGNORE` (raw `IGNORE`, p=0.980) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.970) |
| "I'm running late" | `IGNORE` (raw `IGNORE`, p=0.981) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.949) |
| "skip the intro" | `IGNORE` (raw `IGNORE`, p=0.979) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.971) |
| "resume my show" | `IGNORE` (raw `IGNORE`, p=0.978) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.765) |
| "go back to sleep" | `IGNORE` (raw `IGNORE`, p=0.978) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.971) |
| "add two cups of flour" | `IGNORE` (raw `IGNORE`, p=0.978) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.973) |
| "how much time is left in the game" | `IGNORE` (raw `IGNORE`, p=0.975) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.973) |

## 6. Calibrated Asymmetric Thresholds (`system1_vocab.json`)

- **Temperature:** `1.085` (fit strictly on `dev`).
- **`hands_free_workout` (`post_wake_word=0`):** default fallback `IGNORE`, `min_margin=0.12`, `safety_min_margin=0.04`.
- **`post_wake_word` (`post_wake_word=1`):** default fallback `ESCALATE_SYS2`, `min_margin=0.08`, `safety_min_margin=0.03`.

| Label | `hands_free_workout` min prob | `post_wake_word` min prob |
|---|---:|---:|
| `IGNORE` | `0.000` | `0.880` |
| `SET_SPEED` | `0.850` | `0.740` |
| `SPEED_UP` | `0.660` | `0.680` |
| `SPEED_DOWN` | `0.710` | `0.660` |
| `SET_INCLINE` | `0.750` | `0.740` |
| `INCLINE_UP` | `0.710` | `0.620` |
| `INCLINE_DOWN` | `0.850` | `0.850` |
| `PAUSE` | `0.550` | `0.520` |
| `RESUME` | `0.690` | `0.710` |
| `STOP` | `0.700` | `0.450` |
| `SKIP_INTERVAL` | `0.650` | `0.640` |
| `PREV_INTERVAL` | `0.880` | `0.650` |
| `EXTEND_INTERVAL` | `0.720` | `0.680` |
| `STATUS_QUERY` | `0.860` | `0.670` |
| `ESCALATE_SYS2` | `0.740` | `0.000` |

