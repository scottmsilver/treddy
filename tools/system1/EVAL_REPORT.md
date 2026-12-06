# Treddy System 1 Intent/Addressee Router — Evaluation Report

## 1. Model & Contract Summary

| Property | Value |
|---|---|
| ONNX artifact | `kotlin/app/src/main/assets/system1/system1_router.onnx` |
| ONNX SHA-256 | `35424a259b08a51a92b2542a70340cca20b6c04c8748294d13a74a94fb2a32c1` |
| Single-file size | `1,497,709` bytes (`1462.6 KB`, `< 2 MB` gate PASS) |
| ONNX opset | `13` (`onnxruntime-android:1.18.0` compatible) |
| Parameters | `368,640` (vocab `4096`, embed `56`, 2-stage multi-scale 1D-CNN `k=1,2,3,5` + attention/max/mean pool + context FiLM MLP) |
| Inputs | `token_ids: int64 [1, 32]`, `context: float32 [1, 4]` |
| Output | `logits: float32 [1, 15]` |
| PyTorch-vs-ONNX max abs diff | `8.34e-07` (`< 1e-5` gate PASS) |
| CPU single-thread latency (x86_64) | p50 `0.079 ms`, p95 `0.086 ms`, p99 `0.101 ms` (`< 5 ms` gate PASS) |
| Training hardware & duration | `NVIDIA GeForce RTX 3080 Ti` (`217.4 s`) |
| Dev calibration (temperature `1.04`) | ECE `0.0118` -> `0.0105` (held-out test ECE `0.0153`) |

## 2. Strictly Disjoint Dataset Splits (Zero Leakage Verified)

- **Template-family disjointness:** Every synthetic command, System 2 request, short room chatter, negated/dismissal trap, filler, and hard-negative trap pattern is partitioned at the template-family level across `train` / `dev` / `test` (`0` overlapping templates, `0` overlapping normalized texts).
- **LibriSpeech (CC BY 4.0) official splits:** `train.100` -> train, `validation` (clean+other) -> dev, `test` (clean+other) -> test (`0` speaker/chapter overlap).

| Split | Total Samples | Unique Texts | Direct Cmds | Explicit Sys2 | Hard+Neg Traps (HF) | LibriSpeech (HF) |
|---|---:|---:|---:|---:|---:|---:|
| `train` | 69,970 | 34,022 | 23,994 | 4,398 | 13,552 | 16,746 |
| `dev` | 7,722 | 5,443 | 2,448 | 248 | 232 | 3,802 |
| `test` | 10,115 | 6,876 | 3,664 | 376 | 416 | 4,370 |

## 3. Held-Out Test Safety & Accuracy Gates (Evaluated End-to-End via ONNX)

| Gate | Held-Out Test Result | Requirement | Status |
|---|---|---|---|
| `STOP` recall (all held-out) | 100.00% (HF 100.00%, Wake 100.00%, n=480) | >= 99.5% | **PASS** |
| Hard-chatter false-actuation rate (HF: traps + neg/dismiss + room + LibriSpeech) | 0.227% (11/4856) | <= 0.5% | **PASS** |
| Unseen hard-trap false-actuation rate (HF) | 0.000% (0/256) | <= 0.5% | **PASS** |
| Unseen negated/dismissal-trap false-actuation rate (HF) | 0.000% (0/100) | <= 0.5% | **PASS** |
| Unseen advice-question-trap false-actuation rate (HF) | 0.000% (0/60) | <= 0.5% | **PASS** |
| Unseen LibriSpeech false-actuation rate (HF) | 0.252% (11/4370) | <= 0.5% | **PASS** |
| Unseen hard-trap false-actuation rate (Post-Wake) | 0.000% (0/256) | <= 0.5% | **PASS** |
| Unseen negated/dismissal-trap false-actuation rate (Post-Wake) | 0.000% (0/100) | <= 0.5% | **PASS** |
| Unseen advice-question-trap false-actuation rate (Post-Wake) | 0.000% (0/60) | <= 0.5% | **PASS** |
| Unseen LibriSpeech false-actuation rate (Post-Wake) | 0.137% (1/729) | <= 0.5% | **PASS** |
| `ESCALATE_SYS2` recall (all held-out) | 98.42% (explicit 93.62%, post-wake 99.93%) | >= 97.0% | **PASS** |
| Overall direct-command accuracy (13 action classes) | 96.53% (HF 96.51%, Wake 96.56%) | >= 96.0% | **PASS** |

- **Hands-free false escalation to System 2 on chatter+LibriSpeech:** `4/4856` (`0.082%`).
- **Overall held-out 15-class accuracy:** `98.27%` (dev `94.91%`).

## 4. Per-Class Held-Out Test Metrics (All 15 Labels)

| ID | Label | Support | Precision | Recall | F1 |
|---:|---|---:|---:|---:|---:|
| 0 | `IGNORE` | 4864 | 98.31% | 99.53% | 98.92% |
| 1 | `SET_SPEED` | 512 | 100.00% | 94.53% | 97.19% |
| 2 | `SPEED_UP` | 228 | 100.00% | 94.74% | 97.30% |
| 3 | `SPEED_DOWN` | 228 | 100.00% | 100.00% | 100.00% |
| 4 | `SET_INCLINE` | 432 | 99.75% | 93.06% | 96.29% |
| 5 | `INCLINE_UP` | 248 | 100.00% | 100.00% | 100.00% |
| 6 | `INCLINE_DOWN` | 248 | 100.00% | 97.58% | 98.78% |
| 7 | `PAUSE` | 168 | 98.25% | 100.00% | 99.12% |
| 8 | `RESUME` | 168 | 94.15% | 95.83% | 94.99% |
| 9 | `STOP` | 480 | 100.00% | 100.00% | 100.00% |
| 10 | `SKIP_INTERVAL` | 168 | 100.00% | 92.86% | 96.30% |
| 11 | `PREV_INTERVAL` | 168 | 99.33% | 88.10% | 93.38% |
| 12 | `EXTEND_INTERVAL` | 448 | 99.12% | 100.00% | 99.56% |
| 13 | `STATUS_QUERY` | 168 | 98.73% | 92.86% | 95.71% |
| 14 | `ESCALATE_SYS2` | 1587 | 95.65% | 98.42% | 97.02% |

## 5. Canonical Held-Out Adversarial Traps Audit (Strictly Unseen in Train/Dev)

| Utterance | Hands-Free (`post_wake=0`) | Post-Wake (`post_wake=1`) |
|---|---|---|
| "stop by the store" | `IGNORE` (raw `IGNORE`, p=0.964) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.944) |
| "pause the movie" | `IGNORE` (raw `IGNORE`, p=0.979) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.979) |
| "speed limit is 55" | `IGNORE` (raw `IGNORE`, p=0.982) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.981) |
| "incline bench press" | `IGNORE` (raw `IGNORE`, p=0.980) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.980) |
| "I'm running late" | `IGNORE` (raw `IGNORE`, p=0.940) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.928) |
| "skip the intro" | `IGNORE` (raw `IGNORE`, p=0.979) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.979) |
| "resume my show" | `IGNORE` (raw `IGNORE`, p=0.889) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.808) |
| "go back to sleep" | `IGNORE` (raw `IGNORE`, p=0.981) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.980) |
| "add two cups of flour" | `IGNORE` (raw `IGNORE`, p=0.981) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.981) |
| "how much time is left in the game" | `IGNORE` (raw `IGNORE`, p=0.980) | `ESCALATE_SYS2` (raw `ESCALATE_SYS2`, p=0.979) |

## 6. Calibrated Asymmetric Thresholds (`system1_vocab.json`)

- **Temperature:** `1.04` (fit strictly on `dev`).
- **`hands_free_workout` (`post_wake_word=0`):** default fallback `IGNORE`, `min_margin=0.12`, `safety_min_margin=0.04`.
- **`post_wake_word` (`post_wake_word=1`):** default fallback `ESCALATE_SYS2`, `min_margin=0.08`, `safety_min_margin=0.03`.

| Label | `hands_free_workout` min prob | `post_wake_word` min prob |
|---|---:|---:|
| `IGNORE` | `0.000` | `0.880` |
| `SET_SPEED` | `0.880` | `0.680` |
| `SPEED_UP` | `0.670` | `0.680` |
| `SPEED_DOWN` | `0.830` | `0.830` |
| `SET_INCLINE` | `0.670` | `0.630` |
| `INCLINE_UP` | `0.770` | `0.740` |
| `INCLINE_DOWN` | `0.880` | `0.850` |
| `PAUSE` | `0.550` | `0.520` |
| `RESUME` | `0.740` | `0.800` |
| `STOP` | `0.720` | `0.550` |
| `SKIP_INTERVAL` | `0.700` | `0.650` |
| `PREV_INTERVAL` | `0.690` | `0.670` |
| `EXTEND_INTERVAL` | `0.770` | `0.770` |
| `STATUS_QUERY` | `0.720` | `0.760` |
| `ESCALATE_SYS2` | `0.720` | `0.000` |

