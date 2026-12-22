VENV_DIR ?= .venv
VOICE_VENV ?= $(if $(wildcard /tmp/hey-treddy-venv/bin/python),/tmp/hey-treddy-venv,$(VENV_DIR))
VOICE_PY ?= $(VOICE_VENV)/bin/python
FW = hardware/Esp32Tap/firmware
CRATES = safety_core difftest program_core ble_core bringup_core

.PHONY: test board-test app-test firmware esp32tap-qemu-behavior \
        voice-venv voice-datasets voice-lape voice-train-theta \
        voice-rebuild-all voice-eval voice-test

# Firmware host tests: the C++ reference core, then every host-testable Rust crate.
test:
	$(MAKE) -C $(FW)/esp32/host test
	set -e; for c in $(CRATES); do (cd $(FW)/esp32_rs/$$c && cargo test); done

# Board design, fabrication, enclosure and tool tests.
board-test:
	$(MAKE) -C hardware/Esp32Tap test

app-test:
	cd kotlin && ./gradlew :app:testDebugUnitTest

# Hardware firmware image, built in the pinned Docker toolchain.
firmware:
	cd $(FW)/esp32_rs && ONLY=hw tools/build.sh

# QEMU behavioral harness for the C++ reference firmware (docker + pytest; ~10 min).
esp32tap-qemu-behavior:
	bash $(FW)/esp32/tools/qemu_harness/run.sh

# ---------------------------------------------------------------------------
# On-device voice models (Theta-3B reproducible training & verification)
# ---------------------------------------------------------------------------

# Create/update the Python voice-training venv with Theta-3B (`wsl-theta`) + ONNX stack.
voice-venv:
	@if command -v uv >/dev/null 2>&1; then \
		test -x "$(VOICE_PY)" || uv venv "$(VOICE_VENV)"; \
		uv pip install --python "$(VOICE_PY)" -e ".[voice-train]"; \
	else \
		test -x "$(VOICE_PY)" || python3 -m venv "$(VOICE_VENV)"; \
		"$(VOICE_PY)" -m pip install -e ".[voice-train]"; \
	fi

# Build all 4 permissively-licensed datasets (wake word, quick controls, System 1 router, EOT).
voice-datasets:
	PYTHONPATH=. "$(VOICE_PY)" -m tools.theta_opt.build_all --stage datasets

# Compute/update Qwen3-Embedding-8B LAPE and task description vectors for Theta-3B.
voice-lape:
	PYTHONPATH=. "$(VOICE_PY)" -m tools.theta_opt.build_all --stage lape --cleanup-qwen-cache

# Incremental Theta-3B train, calibrate, gate-check, and promote all 4 on-device ONNX models.
voice-train-theta:
	PYTHONPATH=. "$(VOICE_PY)" -m tools.theta_opt.build_all --promote --cleanup-qwen-cache

# Full cold-start from-scratch rebuild (venv -> datasets -> LAPE -> Theta-3B train -> gate -> promote).
voice-rebuild-all: voice-venv
	PYTHONPATH=. "$(VOICE_PY)" -m tools.theta_opt.build_all --from-scratch --promote --cleanup-qwen-cache

# Fast contract + latency verification of all 4 promoted ONNX voice assets in Android assets/.
voice-eval:
	PYTHONPATH=. "$(VOICE_PY)" -m tools.theta_opt.build_all --verify-only

# Run all Python voice training / Theta-3B unit tests.
voice-test:
	PYTHONPATH=. "$(VOICE_PY)" -m pytest -q tools/theta_opt tools/wake_word tools/system1
