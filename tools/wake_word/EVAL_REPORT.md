# Hey Treddy v2 — Before vs After ROC & FA/hr Evaluation Report

All metrics below were measured apples-to-apples using the exact openWakeWord streaming feature pipeline
(`int16` float scale `[-32768, 32767]`, `1280`-sample hop + `480`-sample left context -> `mel / 10 + 2` ->
`76`-frame mel window -> `16`-frame `[1, 16, 96]` embedding window) matching the Android native `OnnxWakeWordDetector`.

## Strictly Held-Out Evaluation Sets (Zero Overlap with Training)
1. **Held-Out Unseen-Speaker Positives (`Hey Treddy` standalone + same-breath commands):** `425` clips per acoustic condition (6 unseen Kokoro voices + 48 unseen LibriTTS-R speakers + 24 unseen VCTK speakers + 3 unseen single-speaker Piper models) evaluated at Clean, `+10 dB`, `+5 dB`, and `0 dB` treadmill + room RIR.
2. **Held-Out Unseen-Speaker Adversarial Phonetic Near-Misses:** `869` clips (`hey ready`, `hey teddy`, `hey freddy`, `hey eddie`, `hey buddy`, `treadmill`, `ready`, `steady`, `already`, `thirty`, `twenty`, `heavy`, `tricky`, `pretty`, etc.), Clean & `+8 dB` noisy.
3. **Real Treadmill Command Clips (`python/tests/voice_audio/*.pcm`):** `36` real non-wake command clips.
4. **Multi-Hour Real Human Speech Negative Streams (`LibriSpeech test-clean + test-other`, CC BY 4.0):** **`11.21` hours** clean + **`11.21` hours** with treadmill noise overlay (`22.41` hours total, 73 unseen human speakers) measuring true **False Accepts per Hour (FA/hr)**.

## Score Separation Margin (BEFORE `v1` vs AFTER `v2`)

| Suite | `v1` Median (p50) | `v1` p99 | `v2` Median (p50) | `v2` p99 |
|---|---:|---:|---:|---:|
| Held-out Positives (Clean) | `0.8824` | `0.9367` | **`1.0000`** | **`1.0000`** |
| Held-out Positives (+10 dB Treadmill) | `0.7338` | `0.9053` | **`0.9995`** | **`1.0000`** |
| Held-out Positives (+5 dB Treadmill) | `0.6504` | `0.8558` | **`0.9976`** | **`1.0000`** |
| Held-out Positives (0 dB Treadmill) | `0.5612` | `0.8142` | **`0.9903`** | **`1.0000`** |
| Held-out Adversarial Near-Misses (Clean) | `0.7000` | `0.8933` | **`0.0151`** | **`0.8027`** |
| Held-out Adversarial Near-Misses (+8 dB) | `0.5838` | `0.8219` | **`0.1173`** | **`0.9675`** |
| 36 Real Treadmill Command Clips | `0.7183` | `0.8523` | **`0.0056`** | **`0.0806`** |
| LibriSpeech Test Clean (11.2h frames) | `0.4975` | `0.8148` | **`0.0005`** | **`0.0157`** |
| LibriSpeech Test + Treadmill (11.2h frames) | `0.4800` | `0.7910` | **`0.0020`** | **`0.0753`** |

## ROC Table — BEFORE: `hey_treddy.onnx` v1 (`30d1968`) (`199.3 KB`)

| Thr | Pos Clean (peak / 2f) | Pos +10dB (peak) | Pos +5dB (peak / 2f) | Pos 0dB (peak) | Adv Clean FP (peak / 2f) | Adv Noisy FP (peak) | 36 Cmds FP (peak / 2f) | Val Clean FA/hr (2f) | Val Noisy FA/hr (2f) |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `0.30` | `100.0%` / `100.0%` | `100.0%` | `100.0%` / `100.0%` | `100.0%` | `100.0%` / `100.0%` | `100.0%` | `100.0%` / `100.0%` | `12.76` | `3.93` |
| `0.40` | `100.0%` / `100.0%` | `100.0%` | `100.0%` / `99.8%` | `99.5%` | `100.0%` / `100.0%` | `100.0%` | `100.0%` / `100.0%` | `199.35` | `177.13` |
| `0.50` | `100.0%` / `100.0%` | `99.5%` | `97.4%` / `90.8%` | `80.5%` | `99.8%` / `98.5%` | `89.8%` | `100.0%` / `97.2%` | `307.69` | `301.00` |
| `0.60` | `100.0%` / `99.3%` | `92.0%` | `70.8%` / `57.4%` | `33.2%` | `92.1%` / `75.5%` | `40.3%` | `91.7%` / `69.4%` | `309.38` | `290.29` |
| `0.70` | `95.8%` / `92.5%` | `64.9%` | `32.7%` / `18.6%` | `7.5%` | `49.9%` / `31.8%` | `9.9%` | `52.8%` / `22.2%` | `251.02` | `207.30` |
| `0.75` | `92.2%` / `85.6%` | `43.5%` | `19.3%` / `5.4%` | `3.3%` | `30.1%` / `17.1%` | `4.6%` | `27.8%` / `13.9%` | `181.78` | `133.14` |
| `0.80` | `87.1%` / `72.0%` | `25.9%` | `9.9%` / `1.6%` | `1.6%` | `17.7%` / `6.6%` | `1.5%` | `13.9%` / `8.3%` | `97.18` | `60.86` |
| `0.85` | `73.9%` / `39.5%` | `11.3%` | `1.9%` / `0.0%` | `0.2%` | `6.4%` / `0.8%` | `0.3%` | `2.8%` / `0.0%` | `30.16` | `15.44` |
| `0.90` | `31.5%` / `5.4%` | `1.6%` | `0.0%` / `0.0%` | `0.0%` | `0.8%` / `0.0%` | `0.0%` | `0.0%` / `0.0%` | `3.75` | `1.34` |
| `0.95` | `0.2%` / `0.0%` | `0.0%` | `0.0%` / `0.0%` | `0.0%` | `0.0%` / `0.0%` | `0.0%` | `0.0%` / `0.0%` | `0.00` | `0.00` |

## ROC Table — AFTER: `hey_treddy.onnx` v2 (`359.4 KB`)

| Thr | Pos Clean (peak / 2f) | Pos +10dB (peak) | Pos +5dB (peak / 2f) | Pos 0dB (peak) | Adv Clean FP (peak / 2f) | Adv Noisy FP (peak) | 36 Cmds FP (peak / 2f) | Val Clean FA/hr (2f) | Val Noisy FA/hr (2f) |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `0.30` | `100.0%` / `100.0%` | `99.1%` | `98.8%` / `98.8%` | `99.5%` | `12.1%` / `5.1%` | `28.5%` | `0.0%` / `0.0%` | `0.89` | `10.35` |
| `0.40` | `100.0%` / `100.0%` | `98.8%` | `98.1%` / `97.6%` | `98.6%` | `8.1%` / `3.0%` | `22.0%` | `0.0%` / `0.0%` | `0.45` | `7.32` |
| `0.50` | `100.0%` / `99.8%` | `98.1%` | `97.4%` / `96.9%` | `96.7%` | `5.3%` / `2.0%` | `17.0%` | `0.0%` / `0.0%` | `0.18` | `4.73` |
| `0.60` | `99.8%` / `99.5%` | `97.6%` | `96.7%` / `95.5%` | `94.8%` | `4.3%` / `1.3%` | `14.4%` | `0.0%` / `0.0%` | `0.18` | `2.86` |
| `0.70` | `99.8%` / `99.3%` | `96.5%` | `96.2%` / `94.4%` | `92.0%` | `2.4%` / `0.3%` | `11.5%` | `0.0%` / `0.0%` | `0.18` | `1.96` |
| `0.75` | `99.3%` / `99.3%` | `96.0%` | `95.8%` / `93.4%` | `91.5%` | `2.0%` / `0.3%` | `9.9%` | `0.0%` / `0.0%` | `0.18` | `1.43` |
| `0.80` | `99.1%` / `99.1%` | `95.5%` | `94.1%` / `92.2%` | `88.9%` | `1.0%` / `0.2%` | `8.4%` | `0.0%` / `0.0%` | `0.09` | `0.98` |
| `0.85` | `99.1%` / `99.1%` | `94.6%` | `93.2%` / `91.1%` | `87.5%` | `0.8%` / `0.1%` | `6.3%` | `0.0%` / `0.0%` | `0.09` | `0.80` |
| `0.90` | `99.1%` / `99.1%` | `93.9%` | `91.5%` / `88.9%` | `82.8%` | `0.3%` / `0.1%` | `4.0%` | `0.0%` / `0.0%` | `0.09` | `0.62` |
| `0.95` | `98.6%` / `98.1%` | `92.2%` | `85.6%` / `83.5%` | `74.4%` | `0.2%` / `0.1%` | `2.0%` | `0.0%` / `0.0%` | `0.09` | `0.36` |

## Calibrated `WakeWordSensitivity` Presets (`WakeWordActivationPolicy`)

### Recommended `v2` Presets for `WakeWordActivationPolicy.kt`

| Preset | `threshold` | `consecutiveFrames` | `peakScore` | `resetThreshold` | Pos Clean | Pos +10dB | Pos +5dB | Pos 0dB | Adv Clean FP | Adv Noisy FP | 36 Cmds FP | Clean FA/hr | Noisy FA/hr |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **LOW** | `0.85f` | `3` | `0.92f` | `0.45f` | `98.8%` | `92.9%` | `88.9%` | `78.8%` | `0.12%` | `2.65%` | `0/36 (0.0%)` | `0.09` (1) | `0.45` (5) |
| **BALANCED** | `0.78f` | `2` | `0.88f` | `0.38f` | `99.1%` | `93.9%` | `91.8%` | `84.0%` | `0.35%` | `4.83%` | `0/36 (0.0%)` | `0.09` (1) | `0.89` (10) |
| **HIGH** | `0.65f` | `2` | `0.78f` | `0.30f` | `99.1%` | `95.8%` | `94.1%` | `89.9%` | `0.35%` | `8.52%` | `0/36 (0.0%)` | `0.18` (2) | `1.87` (21) |

### Baseline `v1` (`30d1968`) Under Current Shipped Presets

| Preset | `threshold` | `consecutiveFrames` | `peakScore` | `resetThreshold` | Pos Clean | Pos +10dB | Pos +5dB | Pos 0dB | Adv Clean FP | Adv Noisy FP | 36 Cmds FP | Clean FA/hr | Noisy FA/hr |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| LOW | `0.78f` | `3` | `0.86f` | `0.65f` | `44.2%` | `1.4%` | `0.0%` | `0.0%` | `1.38%` | `0.00%` | `0/36 (0.0%)` | `32.21` (361) | `16.87` (189) |
| BALANCED | `0.77f` | `2` | `0.84f` | `0.62f` | `76.2%` | `10.6%` | `1.4%` | `0.2%` | `6.56%` | `0.23%` | `3/36 (8.3%)` | `97.09` (1088) | `57.56` (645) |
| HIGH | `0.72f` | `2` | `0.80f` | `0.58f` | `85.6%` | `23.5%` | `6.8%` | `1.2%` | `16.57%` | `1.38%` | `5/36 (13.9%)` | `171.60` (1923) | `120.83` (1354) |

## Top-5 Highest-Scoring Real Command Clips (`python/tests/voice_audio/*.pcm`)

| Rank | `v1` Clip & Peak Score | `v2` Clip & Peak Score |
|---:|---|---|
| 1 | `stop_everything.pcm` (`0.8572`) | `query_program.pcm` (`0.0903`) |
| 2 | `extend_30s.pcm` (`0.8430`) | `stop_everything.pcm` (`0.0625`) |
| 3 | `shorten_interval.pcm` (`0.8414`) | `workout_5k.pcm` (`0.0553`) |
| 4 | `speed_go_faster.pcm` (`0.8119`) | `shorten_interval.pcm` (`0.0446`) |
| 5 | `workout_beginner.pcm` (`0.8104`) | `workout_hiit.pcm` (`0.0282`) |
