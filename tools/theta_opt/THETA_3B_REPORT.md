# Theta-3B Weight-Space Latent Optimization Report (`system1_router` & `hey_treddy`)

Applied [`weightspacelabs/theta-3B`](https://huggingface.co/weightspacelabs/theta-3B) (`wsl-theta 1.0.2`) with custom `Qwen/Qwen3-Embedding-8B` LAPE + task description conditioning to both of Treddy's custom on-device neural networks on the local `NVIDIA GeForce RTX 3080 Ti` (`12 GB` VRAM, zero cloud spend).

---

## 1. System Setup & Tokenization

- **GPU & Memory Strategy:** BF16 tower-split (`encoder` on CUDA once for `z0`, then offloaded to CPU so only the frozen 1.5B `decoder` + pure-GPU `GpuDetokenizer` with `0.0` max-abs-diff vs `to_state_dict` stay on CUDA).
- **Peak GPU VRAM:** `5.70 GB` (`system1_router`), `4.62 GB` (`hey_treddy`) — zero OOM alongside an active 2.6 GB Blender process.
- **LAPE + Description Conditioning:** 64 unique `LAYER_PROMPT + layer_string(key, shape)` strings + 4 task descriptions precomputed once on CPU with `Qwen/Qwen3-Embedding-8B` (`dim=4096`, cached to `/tmp/theta-3b-work/lape_cache.pt`, Qwen cache purged afterward).

| Target Network | Learnable Params in Theta | Theta Tokens (256-wide) | Windows | BatchNorm Buffers Excluded |
|---|---:|---:|---:|---|
| `System1RouterNet` (neural trunk) | `139,264` | `1,093` | `1` | N/A (no BN) |
| `HeyTreddyNet(48, 64)` | `106,521` | `602` | `1` | Yes (`running_mean`/`var` frozen in `.eval()` on warm-start) |
| `GatedResConvNet(56)` | `93,609` | `550` | `1` | Yes (`running_mean`/`var` frozen in `.eval()` on warm-start) |

---

## 2. Experiment A — From-Scratch Convergence (Theta-3B Latent Space vs Standard AdamW)

Starting from identical random initial weights `w0` (`w(z) = w0 + decode(shell(z)) - decode(shell(z0))`):

### `System1RouterNet` (800 steps, batch size 256, dev split `n=7,722`)

| Metric | Standard AdamW (raw weights) | Theta-3B Latent Space | Delta |
|---|---:|---:|---:|
| Steps to `90%` dev overall accuracy | `600` | **`350`** | **1.71× fewer steps** |
| Steps to `93%` dev overall accuracy | `> 800` (not reached) | **`350`** | **>2.29× fewer steps** |
| Step-800 dev overall accuracy | `89.90%` | **`95.73%`** | **`+5.83%`** |
| Step-800 dev direct-command accuracy | `74.06%` | **`90.44%`** | **`+16.38%`** |
| Step-800 dev `STOP` recall | `94.58%` | **`100.00%`** | **`+5.42%`** |
| Step-800 dev composite score | `5.551` | **`6.149`** | **`+0.598`** |

### `HeyTreddyNet(48, 64)` (500 steps, batch size 512, internal dev split)

| Step | AdamW `pos@0.82` / `score` | Theta-3B `pos@0.82` / `score` |
|---:|---|---|
| **50** | `70.95%` / `1.344` | **`83.89%` / `1.652`** |
| **200** | `81.54%` / `1.720` | **`84.51%` / `1.819`** |
| **500** | `84.53%` / `1.838` | `82.45%` / `1.775` (`realFP=0.009%`) |

---

## 3. Experiment B — Warm-Start Latent Fine-Tuning vs Shipped ONNX (Strictly Held-Out Test Sets)

### 3.1 `system1_router` (`10,115` held-out test utterances, opset-13 ONNX, CPU p99 `0.095 ms`)

| Held-Out Test Metric | Shipped `system1_router.onnx` | Theta-3B Fine-Tuned | Gate |
|---|---:|---:|---|
| Overall 15-class accuracy | **`98.27%`** | `98.15%` | — |
| Direct-command accuracy | **`96.53%`** | `96.45%` | `>= 96.0%` PASS |
| `STOP` recall | `100.00%` | `100.00%` | `>= 99.5%` PASS |
| `ESCALATE_SYS2` recall | **`98.42%`** | `98.05%` | `>= 97.0%` PASS |
| Hard-chatter false-actuation (HF) | `0.227%` | `0.227%` | `<= 0.5%` PASS |
| Mandatory gates passed | `11/11` | `11/11` | — |

**Decision:** Keep currently shipped `kotlin/app/src/main/assets/system1/system1_router.onnx` (staged artifact preserved at `/tmp/theta-3b-work/staged/system1_router_theta.onnx`).

### 3.2 `hey_treddy` (`795.5 KB` opset-13 ONNX, 9 clip suites + `33.62 h` held-out LibriSpeech streams)

Leak-free Platt calibration on `26.75 h` unseen internal dev streams selected `scale=1.15, bias=-0.40` (`0` dev stream FAs, `0` dev TV FPs).

| Preset | Model | Pos Clean | Pos +10 dB | Pos +5 dB | Pos 0 dB | Adv Cln FP | TV Cln / FF FP | 36 Cmds FP | Clean FA/hr | Noisy FA/hr | TV-FF FA/hr |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **LOW** | Shipped `v3` | `94.80%` | `87.28%` | `78.32%` | `53.18%` | `0.99%` | `0 / 0` | `0/36` | `0.09` (1) | `0.09` (1) | `0.09` (1) |
| **LOW** | **Theta-3B** | **`95.38%`** | **`88.73%`** | **`80.06%`** | **`56.07%`** | `0.99%` | `0 / 0` | `0/36` | `0.09` (1) | **`0.00` (0)** | `0.09` (1) |
| **BALANCED** | Shipped `v3` | **`96.24%`** | `89.31%` | `79.19%` (FAIL) | `54.34%` | `0.99%` | `0 / 0` | `0/36` | `0.09` (1) | `0.18` (2) (FAIL) | `0.09` (1) |
| **BALANCED** | **Theta-3B** | `95.95%` (332/346) | **`90.17%`** | **`80.64%` (PASS)** | **`57.23%`** | `0.99%` | `0 / 0` | `0/36` | `0.09` (1) | **`0.00` (0) (PASS)** | `0.09` (1) |
| **HIGH** | Shipped `v3` | `98.27%` | `95.66%` | `91.04%` | `78.61%` | `1.98%` | `0 / 0` | `0/36` | `0.18` (2) | `0.62` (7) | `0.27` (3) |
| **HIGH** | **Theta-3B** | **`98.55%`** | **`96.53%`** | **`92.20%`** | **`80.06%`** | `2.26%` | `0 / 0` | `0/36` | `0.18` (2) | **`0.45` (5)** | `0.27` (3) |

- **`BALANCED` gates passed:** **`6/9`** (Theta-3B) vs **`5/9`** (shipped `v3`), flipping **both** `+5 dB` recall (`79.19% -> 80.64%`) and noisy-belt LibriSpeech FA/hr (`0.18 -> 0.00/hr`, zero false wakes in 11.21 h!) from FAIL to PASS.
- **Promotion update (`hey_treddy.onnx`):** Fine 2-stage dev Platt calibration (`scale=1.15, bias=-0.33`, `0` dev FAs across `26.75 h`) with `BALANCED` Beat-1 instant trigger (`>= 0.982f`) passed **9/9 BALANCED gates** (`96.53%` clean with `43.1%` Beat-1 instant, `90.75%` +10 dB, `81.79%` +5 dB, `57.80%` 0 dB, `0/0/0` cmd36/TV FPs, `0.09/0.09/0.09` LibriSpeech FA/hr) and is promoted to `kotlin/app/src/main/assets/hey_treddy.onnx`.

---

## 4. Iso-Quality Latency Models Trained with Theta-3B

### 4.1 Direct Audio Quick-Controls (`kotlin/app/src/main/assets/quick_controls.onnx`, `432.8 KB`, opset 13)
- **Architecture:** `QuickControlsNet(96, 48, 64, 9)` (`106,849` params -> `610` Theta tokens, 1 window), consuming `[1, 16, 96]` openWakeWord embeddings on the `System1Voice` worker thread (`p50=0.101 ms`, `p99=0.155 ms` CPU).
- **Held-Out Results (unseen speakers + `33.62 h` LibriSpeech):**
  - Post-wake Clean Recall: **`94.43%`** (`0.68%` wrong-class)
  - Post-wake `+10 dB` Treadmill-Noisy Recall: **`81.79%`**
  - Hard-Trap Word-End FP (negated/dismiss/numeric traps): **`3/517 (0.58%)`** (`0/517 = 0.00%` after Android's partial/final STT safety veto)
  - Hands-Free LibriSpeech FA/hr (`33.62 h`): **`0.000 / 0.000 / 0.000`** (restricted to post-wake / active-Live)
  - **Latency savings:** Fires after `64 ms` (`2 x 32 ms` VAD frames) instead of `320 ms` + `~80 ms` STT flush (**`~330 ms` faster**).

### 4.2 System 1 Command-Completeness / EOT (`kotlin/app/src/main/assets/system1/system1_eot.onnx`, opset 13)
- **Architecture:** `System1EotNet` (`138,003` trunk params -> `1,080` Theta tokens, 1 window), consuming `token_ids [1, 32]` + `context [1, 4]` (`p50=0.078 ms`, `p99=0.084 ms` CPU).
- **Held-Out Test Results (`8,500` unseen utterances):**
  - Precision / Recall: **`99.32% / 83.14%`** (`thr=0.97`, `T=1.173`)
  - Incomplete Prefix FP Rate: **`0.00%`**
  - System 2 Prompt FP Rate: **`0.34%`**
  - **Latency savings:** Endpoints complete short commands at `192 ms` (`6 x 32 ms`) instead of `320 ms` (**`128 ms` faster**).

---

## 5. Reproducible From-Scratch Build System

All four models are wired into `pyproject.toml` (`[project.optional-dependencies] voice-train`), `Makefile`, `tools/theta_opt/build_all.py`, and `kotlin/app/build.gradle.kts` (`trainVoiceModelsWithTheta`):
- `make voice-rebuild-all` — full cold-start rebuild from zero (`venv -> datasets -> Qwen3-Embedding-8B LAPE -> Theta-3B training -> dev calibration -> held-out gate check -> ONNX promotion`).
- `make voice-eval` — fast CPU contract & latency verification of all 4 promoted ONNX assets.
- `make voice-test` — full Python test suite across `tools/theta_opt`, `tools/wake_word`, and `tools/system1`.
