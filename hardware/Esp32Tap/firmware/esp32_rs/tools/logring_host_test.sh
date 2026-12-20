#!/usr/bin/env bash
# esp32tap/src/logring.rs is a pure module whose host tests (bounded eviction
# of whole oldest lines, the LogJson line limit, JSON escaping) live in the
# firmware crate, which only builds for the ESP32. Compile the file alone as a
# test binary and run it, so those tests are a gate.
set -euo pipefail
cd "$(dirname "$0")/.."
out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT
rustc --edition 2021 --test -o "$out/logring" esp32tap/src/logring.rs
"$out/logring"
