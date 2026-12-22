# Hey Treddy v3 Wake-Word Model — Training-Data Licensing & Provenance

This document establishes complete, end-to-end verifiable license provenance and
attribution for `kotlin/app/src/main/assets/hey_treddy.onnx` (v3) and its reproducible
training/evaluation pipeline in `tools/wake_word/`, resolving issue **`precor-9_3x-z1h`**.

## Summary Clearance

Every **audio dataset, TTS voice checkpoint, and upstream base-model checkpoint** used to
generate, train, or evaluate `hey_treddy.onnx` (v3) has been individually audited
(including each Piper voice's full `MODEL_CARD` `## Training` lineage) and cleared under
permissive, commercially redistributable open terms (**Apache 2.0**, **MIT**, **CC0 / Public
Domain**, or **CC BY 4.0**).

### Explicitly Excluded (ZERO usage in training, augmentation, or evaluation)
- **`davidscripka/openwakeword_features` (ACAV100M)** — excluded (`CC-BY-NC-SA-4.0`).
- **`en_US-libritts_r-medium` & `en_US-kusal-medium` & `en_US-l2arctic-medium`** — excluded because their `## Training` lineage derives from `en_US-lessac-medium` (Blizzard 2013 non-commercial research license).
- **`en_US-bryce-medium`** — excluded because its `## Training` lineage cites an undocumented unreleased base checkpoint.
- **Non-commercial / ShareAlike / custom-restricted Piper voices** (`ryan`, `hfc_female`, `hfc_male`, `alan`, `northern_english_male`, `southern_english_female`, `semaine`, `lessac`, `amy`) — excluded.
- **`MIT_environmental_impulse_responses`** — excluded (`license: unknown`).
- **AudioSet / ESC-50 / DEMAND** — excluded (`CC-BY-NC` / `CC-BY-SA` / mixed YouTube terms).

### Note on Offline Generator Tooling Licenses
Offline synthetic audio generation uses `kokoro-onnx` (**MIT** wrapper around **Apache 2.0**
`hexgrad/Kokoro-82M` weights) and `piper-tts` (`piper1-gpl`) / `phonemizer` (**GPL-3.0-or-later**
offline build tools). Neither `piper-tts` nor `phonemizer` is linked into or distributed with
the repository or Android APK; running GPL-licensed offline generator tools to produce raw
audio waveforms does not place GPL restrictions on the generated waveforms or on the
independent PyTorch/ONNX classifier weights trained from them.

---

## Complete End-to-End Component & Training-Data Provenance Inventory

### 1. Runtime Models Bundled in Repository / APK

| Asset | Upstream Source | Copyright / Attribution | License |
|---|---|---|---|
| `melspectrogram.onnx` | `dscripka/openWakeWord` | Copyright (c) 2022–2024 David Scripka | **Apache License 2.0** |
| `embedding_model.onnx` | Google `speech_embedding` / `dscripka/openWakeWord` ONNX conversion | Original model: Copyright Google LLC; ONNX conversion: Copyright (c) 2022–2024 David Scripka | **Apache License 2.0** |
| `hey_treddy.onnx` (v3) | Trained from scratch by this repository (`tools/wake_word/`) | Project authors (trained exclusively on the end-to-end cleared inputs below) | **Apache License 2.0** (with CC BY 4.0 / Apache 2.0 attributions retained below) |

### 2. Synthetic Positive & Adversarial Hard-Negative TTS Voices (Full Lineage Cleared)

| Source / Voice | Speakers | Dataset License & URL | Base-Model Training Lineage | Split |
|---|---|---|---|---|
| **Kokoro-82M** (`hexgrad/Kokoro-82M`; ONNX export via `thewh1teagle/kokoro-onnx` v1.0, **MIT** wrapper) | 28 English voices (`af_*`, `am_*`, `bf_*`, `bm_*`) | **Apache License 2.0** (upstream model card documents permissive/PD/CC-BY audio including SIWIS [CC BY 4.0] and Koniwa [CC BY 3.0]) | Trained from scratch (**Apache 2.0**) | 22 Train (+ train-only style blends strictly within train voices) / 6 Held-Out Eval |
| **Piper `en_GB-vctk-medium`** (`rhasspy/piper-voices`) | 109 | **CC BY 4.0** — CSTR VCTK Corpus 0.92 (<https://datashare.ed.ac.uk/handle/10283/3443>) | Fine-tuned from `hifi_tts_92` (**CC BY 4.0** / LibriVox PD, Cori Samuel) | 85 Train (`0..84`) / 24 Held-Out Eval (`85..108`) |
| **Piper `en_GB-aru-medium`** (`rhasspy/piper-voices`) | 12 | **CC BY 3.0** — Univ. of Liverpool ARU Speech Corpus (<https://www.liverpool.ac.uk/architecture/research/acoustics-research-unit/speech-corpus/>) | Fine-tuned from `hifi_tts_92` (**CC BY 4.0** / LibriVox PD, Cori Samuel) | 8 Train (`0..7`) / 4 Held-Out Eval (`8..11`) |
| **Piper `en_GB-alba-medium`** (`rhasspy/piper-voices`) | 1 | **CC BY 4.0** — Alba Scottish English (<https://datashare.ed.ac.uk/handle/10283/3270>) | Fine-tuned from `hifi_tts_92` (**CC BY 4.0** / LibriVox PD, Cori Samuel) | Train |
| **Piper `en_GB-cori-medium`** (`rhasspy/piper-voices`) | 1 | **CC BY 4.0** — NVIDIA Hi-Fi Multi-Speaker English TTS Dataset, reader 92 / Cori Samuel (<https://www.openslr.org/109/>; Bakhturina et al., Interspeech 2021) | Fine-tuned from `hifi_tts_92` (same recordings, **CC BY 4.0** / LibriVox PD) | Train |
| **Piper `en_US-joe-medium`** (`rhasspy/piper-voices`) | 1 | **CC0 1.0** — OHF-Voice/voice-datasets (<https://github.com/OHF-Voice/voice-datasets>) | Fine-tuned from `rdh` (**CC0 1.0**) | Train |
| **Piper `en_US-sam-medium`** (`rhasspy/piper-voices`) | 1 | **Apache License 2.0** — Sam Accenture Non-Binary Voice (<https://github.com/Sam-Accenture-Non-Binary-Voice/non-binary-voice-files>) | Fine-tuned from `rdh` (**CC0 1.0**) | Train |
| **Piper `en_US-ljspeech-medium`** (`rhasspy/piper-voices`) | 1 | **Public Domain** — LJ Speech Dataset (<https://keithito.com/LJ-Speech-Dataset/>) | Trained from scratch (**Public Domain**) | Train |
| **Piper `en_US-kristin-medium`** (`rhasspy/piper-voices`) | 1 | **Public Domain** — LibriVox (<https://librivox.org>) | Trained from scratch (**Public Domain**) | Train |
| **Piper `en_US-john-medium`** (`rhasspy/piper-voices`) | 1 | **Public Domain** — LibriVox (<https://librivox.org>) | Fine-tuned from `kristin` (**Public Domain**, trained from scratch) | Train |
| **Piper `en_US-norman-medium`** (`rhasspy/piper-voices`) | 1 | **Public Domain** — LibriVox (<https://librivox.org>) | Trained from scratch (**Public Domain**; zero shared base with train) | Strictly Held-Out Eval |

### 3. Real Human Speech Negative & Evaluation Corpora

| Corpus | Exact Splits Used | Audited License & Attribution |
|---|---|---|
| **LibriSpeech ASR Corpus** (`openslr/librispeech_asr`, OpenSLR SLR12) | **Train (~255+ h across Clean, Treadmill-Noisy, and Far-Field TV):** `clean/validation`, `other/validation`, `clean/train.100` (all 14 shards `0000–0013`), `clean/train.360` (shards `0000–0007`), `other/train.500` (shards `0000–0007`). **Strictly held-out FA/hr Eval (~33.6 h):** `clean/test` + `other/test` (~11.2 h clean + ~11.2 h treadmill-noisy + ~11.2 h far-field TV). | **CC BY 4.0** (<https://creativecommons.org/licenses/by/4.0/>) — V. Panayotov, G. Chen, D. Povey, and S. Khudanpur, "Librispeech: An ASR corpus based on public domain audio books," ICASSP 2015. |
| **Google Speech Commands v0.02** (`pollen-robotics/speech-commands-v0.02`) | **Train:** `validation` split (crowdsourced consumer microphone recordings). | **CC BY 4.0** (<https://creativecommons.org/licenses/by/4.0/>) — P. Warden, "Speech Commands: A Dataset for Limited-Vocabulary Speech Recognition," arXiv:1804.03209, 2018. |
| **Repository Gemini-TTS Command Fixtures** (`tools/voice_audio/*.pcm`) | **Strictly held-out Eval ONLY** (36 Gemini-TTS 24 kHz -> 16 kHz non-wake command fixtures; NEVER used in training). | Repository-owned test fixtures (`python/tests/generate_voice_audio.py` at tag `legacy-2026-12-22`). |

### 4. Acoustic Augmentation & Noise Generation

| Component | Source | License |
|---|---|---|
| **Precor Treadmill Acoustic Simulator** (`tools/wake_word/acoustics.py`) | Original procedural DSP synthesis (motor whine harmonics, PWM tones, belt seam slap, runner footfalls, fan/HVAC noise, console rumble) | Repository license (original code; zero third-party audio samples) |
| **Shoebox Room Impulse Response (RIR) Simulator** (`tools/wake_word/acoustics.py`) | Original procedural DSP synthesis (early reflections + damped RT60 diffuse tail) | Repository license (original code; zero third-party audio samples) |
| **Far-Field TV / Podcast Acoustic Simulator** (`tools/wake_word/acoustics.py`) | Original procedural DSP synthesis (250–4200 Hz small-speaker bandpass, broadcast soft compression, RT60 0.35–0.75 s shoebox RIR, -20 to -36 dBFS attenuation, optional light hum) | Repository license (original code; zero third-party audio samples) |

---

## Required Redistribution Notices

When distributing `hey_treddy.onnx` (v2) inside this repository or compiled Android APK:
1. Retain `kotlin/app/src/main/assets/OPENWAKEWORD-MODEL-LICENSES` (which includes the Apache 2.0 license text for `melspectrogram.onnx` and `embedding_model.onnx`, plus the complete attribution summary and CC BY 4.0 license links for `hey_treddy.onnx` v2).
2. Retain the CC BY 4.0 / CC BY 3.0 / Apache 2.0 attributions listed above.
