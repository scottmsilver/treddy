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
- **Promotion gate note:** Held back from automatic overwrite strictly because `Pos Clean` landed at `95.95%` (`332/346`), 1 clip (`0.05%`) below the `>= 96.0%` auto-promotion rule. Staged drop-in artifact is ready at `/tmp/theta-3b-work/staged/hey_treddy_theta.onnx` (`795.5 KB`, opset 13, bit-for-bit drop-in) pending user approval to ship.
