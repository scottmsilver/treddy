# Hey Treddy v3 Wake-Word Training & ROC Evaluation Pipeline

Reproducible, strictly permissively-licensed pipeline for training and evaluating
`kotlin/app/src/main/assets/hey_treddy.onnx` (`[1, 16, 96]` -> `[1, 1]` drop-in
openWakeWord classifier, `< 1 MB` single-file ONNX opset 13).

## Pipeline Overview

- `features.py` — Bit-exact Python mirror of openWakeWord & Android `OnnxWakeWordDetector` streaming (`int16` float scale `[-32768, 32767]`, `1280`-sample hop + `480`-sample left context -> `mel / 10 + 2` -> `76`-frame mel window -> `16`-frame embedding window).
- `acoustics.py` — Original procedural Precor treadmill noise simulator (motor whine, PWM tones, belt slap, runner footfalls, fan/HVAC), physical shoebox RIR, tablet mic EQ/AGC, and Far-Field TV/Podcast speaker acoustics (`250–4200 Hz` bandpass + broadcast compression + `RT60 0.35–0.75 s` room RIR + `-20..-36 dBFS` gain).
- `datasets.py` — Strict speaker/corpus train vs held-out eval split builder: Kokoro-82M (Apache 2.0) + allowlisted CC0/PD/CC-BY-4.0 Piper voices + 339+ hours of LibriSpeech CC BY 4.0 (`train.100`, `train.360`, `train.500`, `validation`, strictly held-out `test-clean` + `test-other`) + SpeechCommands v0.02 CC BY 4.0 + synthetic TV/podcast conversational confusers + clean-labeled `+1..+20 dB` positives. All raw audio/features stay outside git under `--work-dir` (`/tmp/hey-treddy-train`).
- `model.py` — Compact 2-architecture full-capacity diverse ensemble (`HeyTreddyNet` multi-scale dilated Conv1D + `GatedResConvNet` WaveNet-style gated residual Conv1D; also includes `AttnSEConvNet`) exported as a single `< 1 MB` (`795.5 KB`) ONNX opset 13 file with exact `onnx::Flatten_0` -> `25` tensor contract.
- `train.py` — 4-stage GPU training with feature-space SpecAugment, asymmetric focal BCE, 3-round full-corpus Hard-Negative Mining over 339+ h (`13.78M` windows) + Hard-Positive Co-Mining, and leak-free Platt calibration on `26.75 h` of unseen internal dev streams.
- `evaluate.py` — Apples-to-apples BEFORE (`v2` from `41bd241`) vs AFTER (`v3`) ROC + 33.6 h FA/hr evaluator across Clean, Treadmill-Noisy, and Far-Field TV streams.
- `stage2_study.py` — Empirical Stage-2 `zipformer-en-20M` + RMS normalization acceptance study mirroring `LocalStreamingStt.transcribeOneShot` & `WakeWordSecondStageVerifier.matchesWakePhrase`.
- `test_pipeline.py` — Pytest regression suite verifying streaming parity, ONNX contract (`< 1 MB`), far-field TV acoustics, `0/36` Gemini-TTS command FP, and `0` held-out TV-confuser FP.
- `MODEL_LICENSES.md` — Full license audit & attribution record (`precor-9_3x-z1h`).
- `EVAL_REPORT.md` — Generated BEFORE vs AFTER ROC, mandatory gate checklist, score separation, and Stage-2 study report.

## Reproducing End-to-End

```bash
# 1. Create an isolated venv outside git
uv venv /tmp/hey-treddy-venv --python 3.12
uv pip install --python /tmp/hey-treddy-venv/bin/python \
  torch onnx onnxruntime-gpu onnxscript numpy scipy soundfile pyarrow \
  huggingface_hub piper-tts kokoro-onnx pytest sherpa-onnx

# 2. Build train (276+ h) + strictly held-out eval datasets & streaming features
OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 PYTHONPATH=. \
  /tmp/hey-treddy-venv/bin/python -u -m tools.wake_word.datasets --workers 16

# 3. Train hey_treddy.onnx v3 (3-architecture ensemble + 250h GPU HNM)
PYTHONPATH=. /tmp/hey-treddy-venv/bin/python -u -m tools.wake_word.train \
  --output-onnx kotlin/app/src/main/assets/hey_treddy.onnx

# 4. Run empirical Stage-2 zipformer-en-20M + RMS normalization study
PYTHONPATH=. /tmp/hey-treddy-venv/bin/python -u -m tools.wake_word.stage2_study \
  --max-clips 200 --out-md /tmp/hey-treddy-train/eval/stage2_study.md

# 5. Run apples-to-apples BEFORE (41bd241 v2) vs AFTER (v3) ROC + 33.6h FA/hr evaluation
PYTHONPATH=. /tmp/hey-treddy-venv/bin/python -u -m tools.wake_word.evaluate \
  --v3-model kotlin/app/src/main/assets/hey_treddy.onnx \
  --stage2-md /tmp/hey-treddy-train/eval/stage2_study.md \
  --report-out tools/wake_word/EVAL_REPORT.md

# 6. Run pytest verification suite
PYTHONPATH=. /tmp/hey-treddy-venv/bin/python -m pytest -v tools/wake_word/test_pipeline.py
```
