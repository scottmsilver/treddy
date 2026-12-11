# Reproducible Theta-3B Voice Model Build System

All four on-device voice models bundled in Treddy can be rebuilt from scratch using
[`weightspacelabs/theta-3B`](https://huggingface.co/weightspacelabs/theta-3B) (`wsl-theta`):

| Model Asset | Purpose | Input -> Output (Opset 13) | Typical CPU Latency |
|---|---|---|---|
| `kotlin/app/src/main/assets/hey_treddy.onnx` | `"Hey Treddy"` wake-word ensemble | `[1, 16, 96] -> [1, 1]` | `~0.08 ms` |
| `kotlin/app/src/main/assets/quick_controls.onnx` | Direct audio quick controls (`stop`, `pause`, `resume`, `faster`, `slower`, `steeper`, `flatter`, `skip`) | `[1, 16, 96] -> [1, 9]` | `~0.06 ms` |
| `kotlin/app/src/main/assets/system1/system1_router.onnx` | 15-class local command router | `token_ids [1, 32], context [1, 4] -> [1, 15]` | `~0.08 ms` |
| `kotlin/app/src/main/assets/system1/system1_eot.onnx` | Command-completeness / end-of-turn detector (`192 ms` fast silence) | `token_ids [1, 32], context [1, 4] -> [1, 2]` | `~0.08 ms` |

## Hardware Requirements

- **GPU:** Any CUDA GPU with `>= 8 GB` VRAM (`< 6 GB` peak VRAM via BF16 tower-split Theta-3B).
- **RAM:** `>= 20 GB` system RAM for the one-time CPU `Qwen/Qwen3-Embedding-8B` layer-embedding step.
- **Disk:** `~25 GB` free for temporary datasets + HuggingFace cache (use `--cleanup-qwen-cache` to free 15 GB automatically).

## Build Commands

```bash
# 1. Create/update the training virtualenv with Theta-3B + ONNX + TTS dependencies
make voice-venv

# 2. Complete cold-start rebuild from scratch (datasets -> LAPE -> Theta-3B train -> calibrate -> gate -> promote)
make voice-rebuild-all

# Or incremental train + gate-check + promote (reuses cached datasets & LAPE)
make voice-train-theta

# Or invoke explicitly from Gradle (not attached to preBuild so normal APK builds stay fast & offline)
cd kotlin && ./gradlew :app:trainVoiceModelsWithTheta
cd kotlin && ./gradlew :app:trainVoiceModelsWithTheta -PvoiceFromScratch=true

# Fast verification of promoted ONNX & JSON assets (< 5 seconds, CPU only)
make voice-eval

# Run Python unit tests for Theta-3B, wake-word, and System 1
make voice-test
```

## Individual Stages

```bash
make voice-datasets   # Build/verify all 4 permissively-licensed datasets
make voice-lape       # Precompute/update Qwen3-Embedding-8B LAPE + task description vectors
```
