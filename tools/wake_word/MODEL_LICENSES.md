# Hey Treddy v2 Wake-Word Model — Training-Data Licensing & Provenance

This document establishes complete, verifiable license provenance and attribution for
`kotlin/app/src/main/assets/hey_treddy.onnx` (v2) and its reproducible training/evaluation
pipeline in `tools/wake_word/`, resolving issue **`precor-9_3x-z1h`**.

## Summary Clearance

Every model weight, speech corpus, TTS voice, and software library used to generate,
train, or evaluate `hey_treddy.onnx` (v2) is licensed under a **permissive,
commercially redistributable open license** (**Apache 2.0**, **MIT**, **CC0 / Public Domain**,
or **CC BY 4.0**).

Specifically excluded (ZERO usage in training, augmentation, or evaluation):
- **`davidscripka/openwakeword_features` (ACAV100M)** — excluded due to `CC-BY-NC-SA-4.0` (NonCommercial + ShareAlike).
- **Non-commercial / ShareAlike / custom-restricted Piper voices** (`ryan`, `hfc_female`, `hfc_male`, `alan`, `northern_english_male`, `lessac`, `amy`) — excluded after auditing every individual `MODEL_CARD`.
- **`MIT_environmental_impulse_responses`** — excluded due to `license: unknown` on HuggingFace.
- **AudioSet / ESC-50 / DEMAND** — excluded due to `CC-BY-NC` / `CC-BY-SA` / mixed YouTube terms.

---

## Complete Component & Training-Data Provenance Inventory

### 1. Runtime Frontend Models (Frozen, Bundled in APK)

| Asset | Upstream Source | Copyright / Attribution | License |
|---|---|---|---|
| `melspectrogram.onnx` | `dscripka/openWakeWord` | Copyright (c) 2022–2024 David Scripka | **Apache License 2.0** |
| `embedding_model.onnx` | Google `speech_embedding` / `dscripka/openWakeWord` ONNX conversion | Original model: Copyright Google LLC; ONNX conversion: Copyright (c) 2022–2024 David Scripka | **Apache License 2.0** |
| `hey_treddy.onnx` (v2) | Trained from scratch by this repository (`tools/wake_word/`) | Project authors (trained exclusively on the cleared inputs below) | **Apache License 2.0** (compatible with all CC BY 4.0 / CC0 / PD / Apache 2.0 inputs with attribution retained below) |

### 2. Synthetic Positive & Adversarial Hard-Negative TTS Engines & Voices

| Source | Specific Voices / Speakers Used | Audited Upstream License | Usage |
|---|---|---|---|
| **Kokoro-82M** (`hexgrad/Kokoro-82M`, ONNX via `thewh1teagle/kokoro-onnx` v1.0) | 22 train English voices (`af_*`, `am_*`, `bf_*`, `bm_*`) + 6 held-out eval voices (`af_bella`, `af_nova`, `am_michael`, `am_fenrir`, `bf_emma`, `bm_george`) | **Apache License 2.0** (model weights, inference code, and permissive/non-copyrighted training audio per upstream model card) | Positive wake phrases, same-breath continuations, adversarial phonetic near-misses |
| **Piper `en_US-libritts_r-medium`** (`rhasspy/piper-voices`) | 240 train speakers (`0..799`) + 48 held-out eval speakers (`800..903`); dataset: LibriTTS-R (Koizumi et al.) | **CC BY 4.0** (audited from `MODEL_CARD`; Piper runtime code is MIT) | Multi-speaker positives & adversarial near-misses |
| **Piper `en_GB-vctk-medium`** (`rhasspy/piper-voices`) | 84 train speakers (`0..83`) + 24 held-out eval speakers (`85..108`); dataset: CSTR VCTK Corpus | **CC BY 4.0** (audited from `MODEL_CARD`) | UK/Commonwealth-accent positives & adversarial near-misses |
| **Piper `en_US-joe-medium`** (`rhasspy/piper-voices`) | Single speaker (OHF-Voice/voice-datasets) | **CC0 1.0** (audited from `MODEL_CARD`) | Train positives & adversarial near-misses |
| **Piper `en_US-ljspeech-medium`** (`rhasspy/piper-voices`) | Single speaker (LJ Speech Dataset, Keith Ito) | **Public Domain** (audited from `MODEL_CARD`) | Train positives & adversarial near-misses |
| **Piper `en_US-kristin-medium`** (`rhasspy/piper-voices`) | Single speaker (LibriVox) | **Public Domain** (audited from `MODEL_CARD`) | Train positives & adversarial near-misses |
| **Piper `en_US-john-medium`** (`rhasspy/piper-voices`) | Single speaker (LibriVox) | **Public Domain** (audited from `MODEL_CARD`) | Train positives & adversarial near-misses |
| **Piper `en_US-bryce-medium`** (`rhasspy/piper-voices`) | Single speaker | **Public Domain** (audited from `MODEL_CARD`) | Strictly held-out eval only |
| **Piper `en_US-norman-medium`** (`rhasspy/piper-voices`) | Single speaker (LibriVox) | **Public Domain** (audited from `MODEL_CARD`) | Strictly held-out eval only |
| **Piper `en_US-sam-medium`** (`rhasspy/piper-voices`) | Single speaker | **Apache License 2.0** (audited from `MODEL_CARD`) | Train positives & adversarial near-misses |
| **Piper `en_GB-alba-medium`** (`rhasspy/piper-voices`) | Single speaker | **CC BY 4.0** (audited from `MODEL_CARD`) | Train positives & adversarial near-misses |
| **Piper `en_GB-cori-medium`** (`rhasspy/piper-voices`) | Single speaker (NVIDIA Hi-Fi Multi-Speaker English TTS Dataset) | **CC BY 4.0** (audited from `MODEL_CARD`) | Strictly held-out eval only |

### 3. Real Human Speech Negative & Multi-Hour Validation Corpora

| Corpus | Splits Used | Audited License & Attribution |
|---|---|---|
| **LibriSpeech ASR Corpus** (`openslr/librispeech_asr`, OpenSLR SLR12) | **Train:** `dev-clean`, `dev-other`, `train-clean-100` (shards `0000–0005`). **Strictly held-out FA/hr Eval:** `test-clean` + `test-other` (~10.5 h). | **CC BY 4.0** — V. Panayotov, G. Chen, D. Povey, and S. Khudanpur, "Librispeech: An ASR corpus based on public domain audio books," ICASSP 2015. |
| **Google Speech Commands v0.02** (`pollen-robotics/speech-commands-v0.02`) | **Train:** `validation` split (real crowdsourced microphone recordings). | **CC BY 4.0** — P. Warden, "Speech Commands: A Dataset for Limited-Vocabulary Speech Recognition," arXiv:1804.03209, 2018. |
| **Repository Voice Test Clips** (`python/tests/voice_audio/*.pcm`) | **Strictly held-out Eval ONLY** (36 real treadmill command clips; NEVER used for training). | Repository-owned test fixtures. |

### 4. Acoustic Augmentation & Noise Generation

| Component | Source | License |
|---|---|---|
| **Precor Treadmill Acoustic Simulator** (`tools/wake_word/acoustics.py`) | Original procedural DSP synthesis (motor whine harmonics, PWM tones, belt seam slap, runner footfalls, fan/HVAC noise, console rumble) | Repository license (original code; zero third-party audio samples) |
| **Shoebox Room Impulse Response (RIR) Simulator** (`tools/wake_word/acoustics.py`) | Original procedural DSP synthesis (early reflections + damped RT60 diffuse tail) | Repository license (original code; zero third-party audio samples) |

---

## Required Redistribution Notices

When distributing `hey_treddy.onnx` (v2) inside this repository or compiled Android APK:
1. Retain `kotlin/app/src/main/assets/OPENWAKEWORD-MODEL-LICENSES` (which includes the Apache 2.0 license text for `melspectrogram.onnx` and `embedding_model.onnx`, plus the attribution summary for `hey_treddy.onnx` v2).
2. Retain the CC BY 4.0 & Apache 2.0 attributions listed above (Kokoro-82M, LibriSpeech SLR12, LibriTTS-R, CSTR VCTK, Hi-Fi TTS, Speech Commands v0.02).
