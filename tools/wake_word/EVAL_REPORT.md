# Hey Treddy v2 — Before vs After ROC & FA/hr Evaluation Report

All metrics below were measured apples-to-apples using the exact openWakeWord streaming feature pipeline
(`int16` float scale `[-32768, 32767]`, `1280`-sample hop + `480`-sample left context -> `mel / 10 + 2` ->
`76`-frame mel window -> `16`-frame `[1, 16, 96]` embedding window) matching the Android native `OnnxWakeWordDetector`.

## Strictly Held-Out Evaluation Sets (Zero Overlap with Training)
1. **Held-Out Unseen-Speaker Positives (`Hey Treddy` standalone + same-breath commands):** `346` clips per acoustic condition (6 unseen Kokoro voices + 24 unseen VCTK speakers + 4 unseen ARU speakers + unseen from-scratch `en_US-norman-medium`) evaluated at Clean, `+10 dB`, `+5 dB`, and `0 dB` treadmill + room RIR.
2. **Held-Out Unseen-Speaker Adversarial Phonetic Near-Misses:** `707` clips (`hey ready`, `hey teddy`, `hey freddy`, `hey eddie`, `hey buddy`, `treadmill`, `ready`, `steady`, `already`, `thirty`, `twenty`, `heavy`, `tricky`, `pretty`, etc.), Clean & `+8 dB` noisy.
3. **Gemini-TTS Treadmill Command Fixtures (`python/tests/voice_audio/*.pcm`, 24 kHz -> 16 kHz):** `36` non-wake command fixtures properly resampled from 24 kHz to 16 kHz.
4. **Multi-Hour Real Human Speech Negative Streams (`LibriSpeech test-clean + test-other`, CC BY 4.0):** **`11.21` hours** clean + **`11.21` hours** with treadmill noise overlay (`22.41` hours total, 73 unseen human speakers, scored per 60 s stream with zero cross-boundary windows) measuring true **False Accepts per Hour (FA/hr)**.

## Score Separation Margin (BEFORE `v1` vs AFTER `v2`)

| Suite | `v1` Median (p50) | `v1` p99 | `v2` Median (p50) | `v2` p99 |
|---|---:|---:|---:|---:|
| Held-out Positives (Clean) | `0.8574` | `0.9377` | **`0.9999`** | **`1.0000`** |
| Held-out Positives (+10 dB Treadmill) | `0.7211` | `0.9061` | **`0.9972`** | **`1.0000`** |
| Held-out Positives (+5 dB Treadmill) | `0.6636` | `0.8586` | **`0.9905`** | **`1.0000`** |
| Held-out Positives (0 dB Treadmill) | `0.5789` | `0.7838` | **`0.9567`** | **`0.9998`** |
| Held-out Adversarial Near-Misses (Clean) | `0.7311` | `0.9217` | **`0.0696`** | **`0.8132`** |
| Held-out Adversarial Near-Misses (+8 dB) | `0.6039` | `0.8619` | **`0.1620`** | **`0.9767`** |
| 36 Gemini-TTS Command Fixtures (24 kHz -> 16 kHz) | `0.6599` | `0.9104` | **`0.0079`** | **`0.2009`** |
| LibriSpeech Test Clean (11.21h frames) | `0.4987` | `0.8155` | **`0.0005`** | **`0.0154`** |
| LibriSpeech Test + Treadmill (11.21h frames) | `0.4813` | `0.7916` | **`0.0020`** | **`0.0825`** |

## ROC Table — BEFORE: `hey_treddy.onnx` v1 (`30d1968`) (`199.3 KB`)

| Thr | Pos Clean (peak / 2f) | Pos +10dB (peak) | Pos +5dB (peak / 2f) | Pos 0dB (peak) | Adv Clean FP (peak / 2f) | Adv Noisy FP (peak) | 36 Cmds FP (peak / 2f) | Val Clean FA/hr (2f) | Val Noisy FA/hr (2f) |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `0.30` | `100.0%` / `100.0%` | `100.0%` | `100.0%` / `100.0%` | `100.0%` | `100.0%` / `100.0%` | `100.0%` | `100.0%` / `100.0%` | `66.57` | `59.07` |
| `0.40` | `100.0%` / `100.0%` | `100.0%` | `100.0%` / `100.0%` | `100.0%` | `100.0%` / `100.0%` | `99.9%` | `100.0%` / `97.2%` | `226.66` | `207.18` |
| `0.50` | `100.0%` / `100.0%` | `99.1%` | `97.7%` / `90.2%` | `89.6%` | `99.9%` / `99.0%` | `91.4%` | `97.2%` / `88.9%` | `328.75` | `320.85` |
| `0.60` | `100.0%` / `99.7%` | `90.2%` | `74.9%` / `60.7%` | `37.3%` | `92.8%` / `80.6%` | `51.5%` | `75.0%` / `44.4%` | `327.14` | `305.86` |
| `0.70` | `97.7%` / `91.3%` | `59.0%` | `37.0%` / `14.5%` | `9.8%` | `61.7%` / `42.1%` | `19.4%` | `44.4%` / `16.7%` | `261.11` | `215.21` |
| `0.75` | `94.2%` / `76.0%` | `37.0%` | `18.2%` / `7.2%` | `3.2%` | `42.4%` / `23.5%` | `10.2%` | `27.8%` / `13.9%` | `187.40` | `136.25` |
| `0.80` | `81.2%` / `46.5%` | `19.7%` | `7.8%` / `2.3%` | `0.9%` | `25.0%` / `10.6%` | `4.2%` | `16.7%` / `11.1%` | `99.05` | `61.48` |
| `0.85` | `53.5%` / `18.5%` | `7.8%` | `2.0%` / `0.3%` | `0.6%` | `11.3%` / `1.8%` | `1.3%` | `8.3%` / `2.8%` | `30.25` | `15.44` |
| `0.90` | `15.6%` / `1.4%` | `1.4%` | `0.0%` / `0.0%` | `0.0%` | `3.1%` / `0.0%` | `0.0%` | `2.8%` / `2.8%` | `3.75` | `1.34` |
| `0.95` | `0.0%` / `0.0%` | `0.0%` | `0.0%` / `0.0%` | `0.0%` | `0.0%` / `0.0%` | `0.0%` | `0.0%` / `0.0%` | `0.00` | `0.00` |

## ROC Table — AFTER: `hey_treddy.onnx` v2 (`359.4 KB`)

| Thr | Pos Clean (peak / 2f) | Pos +10dB (peak) | Pos +5dB (peak / 2f) | Pos 0dB (peak) | Adv Clean FP (peak / 2f) | Adv Noisy FP (peak) | 36 Cmds FP (peak / 2f) | Val Clean FA/hr (2f) | Val Noisy FA/hr (2f) |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `0.30` | `99.4%` / `99.1%` | `98.3%` | `98.0%` / `97.1%` | `98.0%` | `8.2%` / `4.1%` | `34.5%` | `0.0%` / `0.0%` | `1.16` | `10.97` |
| `0.40` | `99.4%` / `99.1%` | `97.7%` | `95.1%` / `93.6%` | `96.2%` | `5.2%` / `3.0%` | `27.7%` | `0.0%` / `0.0%` | `0.62` | `7.32` |
| `0.50` | `99.4%` / `99.1%` | `96.5%` | `93.9%` / `92.5%` | `94.5%` | `3.1%` / `2.3%` | `22.5%` | `0.0%` / `0.0%` | `0.36` | `5.44` |
| `0.60` | `99.4%` / `98.8%` | `96.0%` | `92.5%` / `90.2%` | `90.8%` | `2.4%` / `1.8%` | `16.3%` | `0.0%` / `0.0%` | `0.36` | `3.84` |
| `0.70` | `98.8%` / `98.3%` | `94.2%` | `90.5%` / `88.7%` | `86.1%` | `1.8%` / `1.3%` | `12.9%` | `0.0%` / `0.0%` | `0.27` | `2.94` |
| `0.75` | `98.8%` / `97.7%` | `93.9%` | `89.9%` / `86.1%` | `83.5%` | `1.6%` / `1.0%` | `11.3%` | `0.0%` / `0.0%` | `0.27` | `2.50` |
| `0.80` | `98.0%` / `97.7%` | `92.5%` | `86.7%` / `84.7%` | `78.6%` | `1.3%` / `0.7%` | `9.8%` | `0.0%` / `0.0%` | `0.27` | `1.87` |
| `0.85` | `97.7%` / `96.5%` | `91.0%` | `83.2%` / `81.2%` | `74.0%` | `0.8%` / `0.7%` | `6.9%` | `0.0%` / `0.0%` | `0.18` | `1.25` |
| `0.90` | `96.5%` / `95.7%` | `87.3%` | `80.1%` / `77.2%` | `68.5%` | `0.6%` / `0.6%` | `4.8%` | `0.0%` / `0.0%` | `0.18` | `0.89` |
| `0.95` | `94.5%` / `91.9%` | `81.8%` | `72.3%` / `68.8%` | `52.0%` | `0.6%` / `0.6%` | `2.7%` | `0.0%` / `0.0%` | `0.18` | `0.45` |

## Calibrated `WakeWordSensitivity` Presets (`WakeWordActivationPolicy`)

### Recommended `v2` Presets for `WakeWordActivationPolicy.kt`

| Preset | `threshold` | `consecutiveFrames` | `peakScore` | `resetThreshold` | Pos Clean | Pos +10dB | Pos +5dB | Pos 0dB | Adv Clean FP | Adv Noisy FP | 36 Cmds FP | Clean FA/hr | Noisy FA/hr |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **LOW** | `0.85f` | `3` | `0.92f` | `0.45f` | `94.2%` | `84.1%` | `75.7%` | `60.7%` | `0.57%` | `2.83%` | `0/36 (0.0%)` | `0.18` (2) | `0.80` (9) |
| **BALANCED** | `0.78f` | `2` | `0.88f` | `0.38f` | `96.8%` | `89.0%` | `81.5%` | `71.4%` | `0.57%` | `5.37%` | `0/36 (0.0%)` | `0.18` (2) | `1.43` (16) |
| **HIGH** | `0.65f` | `2` | `0.78f` | `0.30f` | `98.3%` | `92.2%` | `88.4%` | `80.1%` | `1.13%` | `9.62%` | `0/36 (0.0%)` | `0.27` (3) | `2.86` (32) |

### `v2` Drop-In Compatibility Under Current Shipped Presets (`30d1968`)

| Preset | `threshold` | `consecutiveFrames` | `peakScore` | `resetThreshold` | Pos Clean | Pos +10dB | Pos +5dB | Pos 0dB | Adv Clean FP | Adv Noisy FP | 36 Cmds FP | Clean FA/hr | Noisy FA/hr |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| LOW | `0.78f` | `3` | `0.86f` | `0.65f` | `96.2%` | `87.0%` | `81.8%` | `72.0%` | `0.71%` | `5.52%` | `0/36 (0.0%)` | `0.18` (2) | `1.25` (14) |
| BALANCED | `0.77f` | `2` | `0.84f` | `0.62f` | `97.7%` | `90.5%` | `83.5%` | `74.6%` | `0.71%` | `7.36%` | `0/36 (0.0%)` | `0.27` (3) | `1.78` (20) |
| HIGH | `0.72f` | `2` | `0.80f` | `0.58f` | `97.7%` | `91.6%` | `86.7%` | `77.5%` | `0.85%` | `8.91%` | `0/36 (0.0%)` | `0.27` (3) | `2.59` (29) |

### Baseline `v1` (`30d1968`) Under Current Shipped Presets

| Preset | `threshold` | `consecutiveFrames` | `peakScore` | `resetThreshold` | Pos Clean | Pos +10dB | Pos +5dB | Pos 0dB | Adv Clean FP | Adv Noisy FP | 36 Cmds FP | Clean FA/hr | Noisy FA/hr |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| LOW | `0.78f` | `3` | `0.86f` | `0.65f` | `14.2%` | `1.2%` | `0.0%` | `0.0%` | `1.70%` | `0.00%` | `1/36 (2.8%)` | `32.75` (367) | `16.95` (190) |
| BALANCED | `0.77f` | `2` | `0.84f` | `0.62f` | `54.6%` | `8.1%` | `2.0%` | `0.6%` | `10.89%` | `1.98%` | `4/36 (11.1%)` | `98.07` (1099) | `58.00` (650) |
| HIGH | `0.72f` | `2` | `0.80f` | `0.58f` | `76.6%` | `17.9%` | `6.1%` | `0.9%` | `22.21%` | `3.54%` | `4/36 (11.1%)` | `177.05` (1984) | `123.75` (1387) |

## Top-5 Highest-Scoring Gemini-TTS Command Fixtures (`python/tests/voice_audio/*.pcm`, 24 kHz -> 16 kHz)

| Rank | `v1` Fixture & Peak Score | `v2` Fixture & Peak Score |
|---:|---|---|
| 1 | `speed_slow_down.pcm` (`0.9333`) | `workout_5k.pcm` (`0.2966`) |
| 2 | `speed_go_faster.pcm` (`0.8679`) | `stop_everything.pcm` (`0.0232`) |
| 3 | `edge_incline_zero.pcm` (`0.8664`) | `query_greeting.pcm` (`0.0220`) |
| 4 | `shorten_interval.pcm` (`0.8424`) | `workout_hill.pcm` (`0.0140`) |
| 5 | `extend_30s.pcm` (`0.8049`) | `speed_zero.pcm` (`0.0140`) |
