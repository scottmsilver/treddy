# Hey Treddy v2 Wake-Word Training & ROC Evaluation Pipeline

Reproducible, strictly permissively-licensed pipeline for training and evaluating
`kotlin/app/src/main/assets/hey_treddy.onnx` (`[1, 16, 96]` -> `[1, 1]` drop-in
openWakeWord classifier).

## Pipeline Overview

- `features.py` — Bit-exact Python mirror of openWakeWord & Android `OnnxWakeWordDetector` streaming (`int16` float scale `[-32768, 32767]`, `1280`-sample hop + `480`-sample left context -> `mel / 10 + 2` -> `76`-frame mel window -> `16`-frame embedding window).
- `acoustics.py` — Original procedural Precor treadmill noise simulator (motor whine, PWM tones, belt slap, runner footfalls, fan/HVAC) + physical shoebox RIR + tablet mic EQ/AGC.
- `datasets.py` — Strict speaker/corpus train vs held-out eval split builder (Kokoro-82M Apache 2.0 + allowlisted CC0/PD/CC-BY-4.0 Piper voices + LibriSpeech CC BY 4.0 + SpeechCommands v0.02 CC BY 4.0). All raw audio/features stay outside git under `--work-dir` (`/tmp/hey-treddy-train`).
- `model.py` — Compact multi-scale temporal Conv1D + order-preserving pyramid-pooling PyTorch model (`~360 KB` single-file ONNX opset 13, exact `onnx::Flatten_0` -> `25` tensor contract).
- `train.py` — 3-stage training with feature-space SpecAugment, asymmetric focal BCE, and 2 rounds of full-corpus Hard-Negative Mining over ~45 h of real human speech.
- `evaluate.py` — Apples-to-apples BEFORE (`v1` from `30d1968`) vs AFTER (`v2`) ROC + multi-hour FA/hr evaluator and preset calibrator.
- `MODEL_LICENSES.md` — Full license audit & attribution record resolving `precor-9_3x-z1h`.
- `EVAL_REPORT.md` — Generated BEFORE vs AFTER ROC, score separation, and calibrated preset tables.

## Reproducing End-to-End

```bash
# 1. Create an isolated venv outside git
uv venv /tmp/hey-treddy-venv --python 3.12
uv pip install --python /tmp/hey-treddy-venv/bin/python \
  torch onnx onnxruntime onnxscript numpy scipy soundfile pyarrow \
  huggingface_hub piper-tts kokoro-onnx

# 2. Download verified permissive voices & corpora into /tmp/hey-treddy-train/
#    (See MODEL_LICENSES.md for the exact verified allowlist.)

# 3. Build train + strictly held-out eval datasets & streaming features
OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 PYTHONPATH=. \
  /tmp/hey-treddy-venv/bin/python -u -m tools.wake_word.datasets --workers 16

# 4. Train hey_treddy_v2.onnx (with 2-round full-corpus hard-negative mining)
PYTHONPATH=. /tmp/hey-treddy-venv/bin/python -u -m tools.wake_word.train \
  --output-onnx kotlin/app/src/main/assets/hey_treddy.onnx

# 5. Run apples-to-apples BEFORE (30d1968 v1) vs AFTER (v2) ROC + FA/hr evaluation
PYTHONPATH=. /tmp/hey-treddy-venv/bin/python -u -m tools.wake_word.evaluate \
  --v2-model kotlin/app/src/main/assets/hey_treddy.onnx \
  --report-out tools/wake_word/EVAL_REPORT.md
```
