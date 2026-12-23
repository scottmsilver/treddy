#!/usr/bin/env bash
# The tablet's real sync code against the real sync server, both on this computer.
set -euo pipefail
cd "$(dirname "$0")/.."
(cd server && cargo build -q --bin treddy-sync --example fake_broker)
export SYNC_LIVE_SERVER="$PWD/server/target/debug"
cd kotlin
exec ./gradlew -q :app:testDebugUnitTest --rerun --tests '*SyncLiveTest' "$@"
