# Hey Treddy v3 — Before (`v2` `41bd241`) vs After (`v3`) ROC & Far-Field TV FA/hr Evaluation Report

All metrics below were measured apples-to-apples using the exact openWakeWord streaming feature pipeline
(`int16` float scale `[-32768, 32767]`, `1280`-sample hop + `480`-sample left context -> `mel / 10 + 2` ->
`76`-frame mel window -> `16`-frame `[1, 16, 96]` embedding window) matching Android's native `OnnxWakeWordDetector`.

## Strictly Held-Out Evaluation Sets (Zero Overlap with Training)
1. **Held-Out Unseen-Speaker Positives (`Hey Treddy` standalone + same-breath commands):** `346` clips per acoustic condition (6 unseen Kokoro voices + 24 unseen VCTK speakers + 4 unseen ARU speakers + unseen from-scratch `en_US-norman-medium`) at Clean, `+10 dB`, `+5 dB`, and `0 dB` treadmill + room RIR.
2. **Held-Out Unseen-Speaker Adversarial Phonetic Near-Misses:** `707` clips, Clean & `+8 dB` noisy.
3. **Held-Out Unseen-Speaker TV/Podcast Confuser Phrases:** `428` clips (including `"expenses are entirely covered by my dividends"`, `"flying private everywhere"`, `"are they ready"`, `"eight thirty"`, `"already"`, `"entirely"`, `"hey ready"`, `"hate reading"`, `"trade"`, `"treadmill"`, etc.), Clean & Far-Field TV (`-24 dBFS` RIR + `250–4200 Hz` bandpass).
4. **Gemini-TTS Treadmill Command Fixtures (`python/tests/voice_audio/*.pcm`, 24 kHz -> 16 kHz):** `36` resampled non-wake command fixtures.
5. **Multi-Hour Real Human Speech Negative Streams (`LibriSpeech test-clean + test-other`, CC BY 4.0):** **`11.21 h`** Clean + **`11.21 h`** Treadmill-Noisy + **`11.21 h`** Far-Field TV (`-24 dBFS` RIR `RT60=0.35–0.75 s` + `250–4200 Hz` bandpass) = **`33.62 hours`** total (73 unseen speakers, zero cross-chunk windows).

## Mandatory Acceptance Gates at `BALANCED` (`0.82f / 2 / 0.92f / 0.38f`, Beat-1 instant `>= 0.982f`)

| Gate | Shipped `v3` | **Promoted Theta-3B (`hey_treddy.onnx`)** | Status |
|---|---:|---:|---|
| Pos Clean Recall >= 96.0% | `96.24%` | **`96.53%`** (`43.1%` Beat-1 instant) | **PASS** |
| Pos +10 dB Recall >= 88.0% | `89.31%` | **`90.75%`** (`11.8%` Beat-1 instant) | **PASS** |
| Pos +5 dB Recall >= 80.0% | `79.19%` (FAIL) | **`81.79%`** (`4.2%` Beat-1 instant) | **PASS** |
| Pos 0 dB Recall (diagnostic) | `54.34%` | **`57.80%`** | — |
| 36 Gemini-TTS Cmds FP == 0/36 | `0/36` | **`0/36`** | **PASS** |
| Held-out TV-Confuser Clean FP == 0 | `0` | **`0`** | **PASS** |
| Held-out TV-Confuser Far-Field FP == 0 | `0` | **`0`** | **PASS** |
| LibriSpeech Clean FA/hr <= 0.09 | `0.09 (1)` | **`0.09 (1)`** | **PASS** |
| LibriSpeech Treadmill FA/hr <= 0.18 | `0.18 (2)` | **`0.09 (1)`** (2× fewer) | **PASS** |
| LibriSpeech TV-Far-Field FA/hr <= 0.09 | `0.09 (1)` | **`0.09 (1)`** | **PASS** |

*Promoted `hey_treddy.onnx` (`795.5 KB`, opset 13) passes **9/9 BALANCED gates** via Theta-3B weight-space latent fine-tuning + leak-free dev Platt calibration (`scale=1.15, bias=-0.33`, `0` dev FAs across `26.75 h`).*

## Score Separation Margin (`v2` `41bd241` vs `v3`)

| Suite | `v2` p50 | `v2` p99 | `v3` p50 | `v3` p99 | `v3` Max |
|---|---:|---:|---:|---:|---:|
| Held-out Positives (Clean) | `0.9999` | `1.0000` | **`0.9998`** | **`1.0000`** | `1.0000` |
| Held-out Positives (+10 dB Treadmill) | `0.9972` | `1.0000` | **`0.9969`** | **`1.0000`** | `1.0000` |
| Held-out Positives (+5 dB Treadmill) | `0.9905` | `1.0000` | **`0.9877`** | **`0.9999`** | `1.0000` |
| Held-out Positives (0 dB Treadmill) | `0.9567` | `0.9998` | **`0.9293`** | **`0.9990`** | `0.9997` |
| Held-out Adversarial Near-Misses (Clean) | `0.0696` | `0.8132` | **`0.0420`** | **`0.9363`** | `0.9991` |
| Held-out TV Confusers (Clean) | `0.0141` | `0.4274` | **`0.0093`** | **`0.4465`** | `0.7328` |
| Held-out TV Confusers (Far-Field -24 dB) | `0.0414` | `0.9060` | **`0.0160`** | **`0.4849`** | `0.6745` |
| 36 Gemini-TTS Command Fixtures (24->16 kHz) | `0.0079` | `0.2009` | **`0.0074`** | **`0.2929`** | `0.4369` |
| LibriSpeech Test Clean (11.21h) | `0.0005` | `0.0154` | **`0.0011`** | **`0.0138`** | `0.9909` |
| LibriSpeech Test + Treadmill (11.21h) | `0.0020` | `0.0825` | **`0.0028`** | **`0.0373`** | `0.9316` |
| LibriSpeech Test Far-Field TV (11.21h) | `0.0022` | `0.1000` | **`0.0018`** | **`0.0296`** | `0.9852` |

## Preset Comparison Under Shipped `WakeWordActivationPolicy.kt` Presets (`41bd241`)

### AFTER: `hey_treddy.onnx` v3 (`795.5 KB`)

| Preset | `thr / streak / peak / rst` | Pos Clean | Pos +10dB | Pos +5dB | Pos 0dB | Adv Cln FP | TV Cln FP | TV Far-Field FP | 36 Cmds FP | Clean FA/hr | Noisy FA/hr | TV-FF FA/hr |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **LOW** | `0.85f / 3 / 0.92f / 0.45f` | `94.8%` | `87.3%` | `78.3%` | `53.2%` | `0.99%` | `0 (0.00%)` | `0 (0.00%)` | `0/36` | `0.09` (1) | `0.09` (1) | `0.09` (1) |
| **BALANCED** | `0.82f / 2 / 0.92f / 0.38f` | `96.2%` | `89.3%` | `79.2%` | `54.3%` | `0.99%` | `0 (0.00%)` | `0 (0.00%)` | `0/36` | `0.09` (1) | `0.18` (2) | `0.09` (1) |
| **HIGH** | `0.65f / 2 / 0.78f / 0.30f` | `98.3%` | `95.7%` | `91.0%` | `78.6%` | `1.98%` | `0 (0.00%)` | `0 (0.00%)` | `0/36` | `0.18` (2) | `0.62` (7) | `0.27` (3) |

### BEFORE: `hey_treddy.onnx` v2 (`41bd241`, `359.4 KB`)

| Preset | `thr / streak / peak / rst` | Pos Clean | Pos +10dB | Pos +5dB | Pos 0dB | Adv Cln FP | TV Cln FP | TV Far-Field FP | 36 Cmds FP | Clean FA/hr | Noisy FA/hr | TV-FF FA/hr |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| LOW | `0.85f / 3 / 0.92f / 0.45f` | `94.2%` | `84.1%` | `75.7%` | `60.7%` | `0.57%` | `0 (0.00%)` | `4 (0.93%)` | `0/36` | `0.18` (2) | `0.80` (9) | `1.96` (22) |
| BALANCED | `0.82f / 2 / 0.92f / 0.38f` | `96.0%` | `85.8%` | `77.5%` | `62.7%` | `0.57%` | `0 (0.00%)` | `4 (0.93%)` | `0/36` | `0.18` (2) | `0.80` (9) | `2.59` (29) |
| HIGH | `0.65f / 2 / 0.78f / 0.30f` | `98.3%` | `92.2%` | `88.4%` | `80.1%` | `1.13%` | `1 (0.23%)` | `8 (1.87%)` | `0/36` | `0.27` (3) | `2.86` (32) | `5.44` (61) |

## ROC Sweep — AFTER: `hey_treddy.onnx` v3 (`795.5 KB`)

| Thr | Pos Clean (pk/2f) | Pos +10dB | Pos +5dB (pk/2f) | Pos 0dB | Adv Cln (2f) | TV Cln (2f) | TV FF (2f) | 36 Cmds (2f) | Clean FA/hr | Noisy FA/hr | TV-FF FA/hr |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `0.30` | `99.7%`/`99.7%` | `99.7%` | `99.4%`/`99.1%` | `95.1%` | `10.89%` | `0.93%` | `1.87%` | `2.8%` | `0.62` | `3.39` | `1.87` |
| `0.40` | `99.7%`/`99.7%` | `99.4%` | `98.8%`/`97.7%` | `93.4%` | `6.22%` | `0.70%` | `1.40%` | `0.0%` | `0.45` | `2.59` | `1.07` |
| `0.50` | `99.7%`/`99.4%` | `99.1%` | `97.4%`/`97.1%` | `91.0%` | `3.96%` | `0.47%` | `0.70%` | `0.0%` | `0.27` | `1.78` | `0.45` |
| `0.60` | `99.4%`/`98.8%` | `98.3%` | `95.7%`/`94.8%` | `88.4%` | `2.55%` | `0.23%` | `0.23%` | `0.0%` | `0.27` | `1.16` | `0.36` |
| `0.70` | `98.8%`/`98.6%` | `97.1%` | `93.9%`/`91.3%` | `85.0%` | `2.26%` | `0.00%` | `0.00%` | `0.0%` | `0.18` | `0.80` | `0.27` |
| `0.75` | `98.8%`/`98.3%` | `96.5%` | `92.2%`/`89.9%` | `81.8%` | `1.84%` | `0.00%` | `0.00%` | `0.0%` | `0.18` | `0.62` | `0.27` |
| `0.80` | `98.0%`/`97.7%` | `96.0%` | `90.5%`/`87.9%` | `77.5%` | `1.41%` | `0.00%` | `0.00%` | `0.0%` | `0.18` | `0.45` | `0.27` |
| `0.82` | `98.0%`/`97.4%` | `94.8%` | `89.3%`/`87.6%` | `75.1%` | `1.41%` | `0.00%` | `0.00%` | `0.0%` | `0.09` | `0.36` | `0.18` |
| `0.85` | `97.7%`/`96.8%` | `93.6%` | `87.6%`/`84.7%` | `70.8%` | `1.41%` | `0.00%` | `0.00%` | `0.0%` | `0.09` | `0.18` | `0.09` |
| `0.90` | `97.4%`/`95.4%` | `91.9%` | `83.8%`/`81.2%` | `61.3%` | `0.99%` | `0.00%` | `0.00%` | `0.0%` | `0.09` | `0.18` | `0.09` |
| `0.95` | `94.5%`/`92.8%` | `84.7%` | `73.7%`/`70.2%` | `44.8%` | `0.57%` | `0.00%` | `0.00%` | `0.0%` | `0.09` | `0.00` | `0.09` |

## ROC Sweep — BEFORE: `hey_treddy.onnx` v2 (`359.4 KB`)

| Thr | Pos Clean (pk/2f) | Pos +10dB | Pos +5dB (pk/2f) | Pos 0dB | Adv Cln (2f) | TV Cln (2f) | TV FF (2f) | 36 Cmds (2f) | Clean FA/hr | Noisy FA/hr | TV-FF FA/hr |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `0.30` | `99.4%`/`99.1%` | `98.3%` | `98.0%`/`97.1%` | `98.0%` | `4.10%` | `0.93%` | `3.74%` | `0.0%` | `1.16` | `10.97` | `18.02` |
| `0.40` | `99.4%`/`99.1%` | `97.7%` | `95.1%`/`93.6%` | `96.2%` | `2.97%` | `0.70%` | `3.04%` | `0.0%` | `0.62` | `7.32` | `12.22` |
| `0.50` | `99.4%`/`99.1%` | `96.5%` | `93.9%`/`92.5%` | `94.5%` | `2.26%` | `0.70%` | `2.80%` | `0.0%` | `0.36` | `5.44` | `9.99` |
| `0.60` | `99.4%`/`98.8%` | `96.0%` | `92.5%`/`90.2%` | `90.8%` | `1.84%` | `0.47%` | `2.57%` | `0.0%` | `0.36` | `3.84` | `7.31` |
| `0.70` | `98.8%`/`98.3%` | `94.2%` | `90.5%`/`88.7%` | `86.1%` | `1.27%` | `0.23%` | `1.64%` | `0.0%` | `0.27` | `2.94` | `5.80` |
| `0.75` | `98.8%`/`97.7%` | `93.9%` | `89.9%`/`86.1%` | `83.5%` | `0.99%` | `0.23%` | `1.64%` | `0.0%` | `0.27` | `2.50` | `4.73` |
| `0.80` | `98.0%`/`97.7%` | `92.5%` | `86.7%`/`84.7%` | `78.6%` | `0.71%` | `0.23%` | `1.64%` | `0.0%` | `0.27` | `1.87` | `4.01` |
| `0.82` | `98.0%`/`97.7%` | `91.6%` | `85.5%`/`83.2%` | `76.6%` | `0.71%` | `0.23%` | `1.40%` | `0.0%` | `0.27` | `1.52` | `3.75` |
| `0.85` | `97.7%`/`96.5%` | `91.0%` | `83.2%`/`81.2%` | `74.0%` | `0.71%` | `0.23%` | `1.17%` | `0.0%` | `0.18` | `1.25` | `3.03` |
| `0.90` | `96.5%`/`95.7%` | `87.3%` | `80.1%`/`77.2%` | `68.5%` | `0.57%` | `0.00%` | `0.93%` | `0.0%` | `0.18` | `0.89` | `2.14` |
| `0.95` | `94.5%`/`91.9%` | `81.8%` | `72.3%`/`68.8%` | `52.0%` | `0.57%` | `0.00%` | `0.70%` | `0.0%` | `0.18` | `0.45` | `0.89` |

## Top-5 Highest-Scoring Held-Out Far-Field TV Confusers & Gemini-TTS Fixtures

| Rank | `v3` Top Far-Field TV Confuser | `v3` Top Gemini-TTS Fixture |
|---:|---|---|
| 1 | `piper:en_GB-vctk-medium:s94:trade` (`0.6745`) | `workout_5k.pcm` (`0.4369`) |
| 2 | `piper:en_GB-vctk-medium:s91:she traded equities for twenty or thirty years` (`0.6607`) | `stop_everything.pcm` (`0.0253`) |
| 3 | `kokoro:bf_emma:she traded equities for twenty or thirty years` (`0.6098`) | `query_greeting.pcm` (`0.0184`) |
| 4 | `piper:en_GB-aru-medium:s9:eight thirty` (`0.5222`) | `incline_set_6.pcm` (`0.0164`) |
| 5 | `kokoro:bf_emma:it is already eight thirty` (`0.4937`) | `edge_speed_over_max.pcm` (`0.0146`) |

## Empirical Stage-2 `zipformer-en-20M` + RMS Normalization Study

Evaluated on `200` held-out `+10 dB` positives, `200` clean positives (normal & quiet `-36 dBFS`), and `200` far-field TV confusers (`-24 dBFS` RIR + bandpass) using exact `LocalStreamingStt.transcribeOneShot` + `WakeWordSecondStageVerifier.matchesWakePhrase`.

| Preprocessing | `blank_or_short` Policy | Pos Clean Accept | Pos Quiet (-36dB) Accept | Pos +10 dB Accept | Pos +10 dB Blank% | Far-Field TV Accept (FP%) | Far-Field TV Blank% |
|---|---|---:|---:|---:|---:|---:|---:|
| Raw (no RMS norm) | OPEN (`fail_open`) | `92.0%` | `94.5%` | `95.0%` | `91.5%` | `57.00%` | `50.0%` |
| Raw (no RMS norm) | **CLOSED (reject blank)** | `51.5%` | `46.0%` | `3.5%` | `91.5%` | `7.00%` | `50.0%` |
| RMS norm (t=0.08, g=12, f=0.0018) | OPEN (`fail_open`) | `94.0%` | `94.5%` | `96.5%` | `93.0%` | `57.00%` | `50.5%` |
| RMS norm (t=0.08, g=12, f=0.0018) | **CLOSED (reject blank)** | `49.5%` | `52.5%` | `3.5%` | `93.0%` | `6.50%` | `50.5%` |
| RMS norm (t=0.12, g=16, f=0.0018) | OPEN (`fail_open`) | `93.0%` | `93.0%` | `97.5%` | `94.0%` | `56.00%` | `50.0%` |
| RMS norm (t=0.12, g=16, f=0.0018) | **CLOSED (reject blank)** | `53.0%` | `53.0%` | `3.5%` | `94.0%` | `6.00%` | `50.0%` |
| RMS norm (t=0.16, g=20, f=0.0018) | OPEN (`fail_open`) | `92.0%` | `92.5%` | `95.0%` | `92.0%` | `56.50%` | `50.5%` |
| RMS norm (t=0.16, g=20, f=0.0018) | **CLOSED (reject blank)** | `53.0%` | `54.5%` | `3.0%` | `92.0%` | `6.00%` | `50.5%` |

> **Key Finding (Critical Recall Warning):** On short isolated `"Hey Treddy"` clips (~0.6–1.2 s), `zipformer-en-20M`'s causal streaming transducer emits blank or `<= 2 char` transcripts on **`91.5%–94.0%` of `+10 dB` treadmill-noisy positives** (and `~47%` of clean positives) across EVERY RMS normalization setting (`t=0.08..0.16`, `g=12..20`). Closing `blank_or_short_fail_open` blindly drops Stage-2 `+10 dB` positive recall from **`96.5%` -> `3.5%`** (and clean recall from **`94.0%` -> `49.5%`**). Conversely, RMS normalization DOES recover quiet `-36 dBFS` clean positives (lifting CLOSED recall from quiet mic levels back to normal clean levels) while Stage-1 `hey_treddy.onnx` v3 eliminates far-field TV triggers *before* Stage 2 is ever invoked (`0` FPs on all `428` held-out far-field TV confusers). Recommendation: keep `blank_or_short_fail_open` **OPEN** (or gate closed rejection strictly to low-confidence Stage-1 spikes / non-blank confuser transcripts) so real `+10 dB` treadmill wake recall is preserved.
